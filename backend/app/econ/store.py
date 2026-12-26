"""Persistence for the economic simulator: states, fork lineage, scenarios, briefings.

Axiom's rules for a store, applied here:

* **``app/core/db.py`` owns the schema**, and this module never creates a table. v13
  added the four tables; this is the only code that reads and writes them.
* **Portable SQL with named parameters.** No ``?``, no interpolation.
* **A list query never reads the big blob.** ``list_snapshots`` and ``list_forks``
  project explicit columns and never touch ``payload``/``result`` — the same rule the
  audit ledger follows, and for the same reason: a listing that drags a 40 KB JSON
  document across the wire is what makes a page slow, and it is invisible until the
  store is large.
* **A store class is the seam**, so the storage underneath can change without touching
  the engine or the tools.

Everything here is **fail-soft on write**: a simulator that cannot record its own output
must still return the output. A failed insert logs and returns the id it would have
used, so the caller (an LLM tool) is never left without a result because the ledger had
a bad day.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any

from ..core import db
from .schemas import DailyEconomySnapshot, DailyMacroBriefing, json_safe

log = logging.getLogger("axiom.econ.store")

#: Columns projected by a listing. Deliberately excludes `payload`/`result`.
SNAPSHOT_COLUMNS = (
    "snapshot_id, sim_date, created_at, regime, regime_confidence, model_version, "
    "seed, calibrated, calibration_as_of, parent_snapshot_id, is_sandbox_fork"
)
FORK_COLUMNS = (
    "fork_id, created_at, label, parent_snapshot_id, parent_fork_id, depth, seed, "
    "horizon_days, n_paths, shocks, actor, session_id, elapsed_ms, model_version"
)
BRIEFING_COLUMNS = (
    "briefing_id, sim_date, created_at, snapshot_id, headline_title, regime, "
    "conviction, prompt_id, prompt_version, call_id"
)


def _now() -> float:
    return time.time()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def _safe_json(value: Any) -> str:
    return json.dumps(json_safe(value), separators=(",", ":"), default=str)


def _loads(text: Any, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


class EconStore:
    """SQLite persistence for the simulator.

    The constructor takes an explicit ``db_path`` so the test suite can point it at a
    temporary database; the module-level :func:`econ_store` resolves the application
    default.
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = db_path

    def _open(self):
        return db.connect(self.db_path)

    # ------------------------------------------------------------------ #
    # Snapshots
    # ------------------------------------------------------------------ #

    def save_snapshot(self, snap: DailyEconomySnapshot) -> str:
        """Persist a canonical state. Returns its id.

        Re-saving the same ``snapshot_id`` replaces the row: a canonical state is
        deterministic given its calibration, so re-deriving it must not create a
        second, competing record of the same day.
        """
        try:
            payload = _safe_json(snap.model_dump())
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: could not serialise snapshot %s: %s", snap.snapshot_id, exc)
            return snap.snapshot_id

        try:
            with self._open() as conn:
                conn.execute(
                    """
                    INSERT INTO econ_snapshots (
                        snapshot_id, sim_date, created_at, regime, regime_confidence,
                        model_version, seed, calibrated, calibration_as_of,
                        parent_snapshot_id, is_sandbox_fork, payload
                    ) VALUES (
                        :snapshot_id, :sim_date, :created_at, :regime, :regime_confidence,
                        :model_version, :seed, :calibrated, :calibration_as_of,
                        :parent_snapshot_id, :is_sandbox_fork, :payload
                    )
                    ON CONFLICT(snapshot_id) DO UPDATE SET
                        regime = excluded.regime,
                        regime_confidence = excluded.regime_confidence,
                        calibrated = excluded.calibrated,
                        calibration_as_of = excluded.calibration_as_of,
                        payload = excluded.payload
                    """,
                    {
                        "snapshot_id": snap.snapshot_id,
                        "sim_date": snap.sim_date.isoformat(),
                        "created_at": _now(),
                        "regime": snap.current_regime,
                        "regime_confidence": float(snap.regime_confidence),
                        "model_version": snap.meta.model_version,
                        "seed": int(snap.meta.seed),
                        "calibrated": 1 if snap.provenance.calibrated else 0,
                        "calibration_as_of": snap.provenance.as_of or "",
                        "parent_snapshot_id": snap.parent_snapshot_id or "",
                        "is_sandbox_fork": 1 if snap.is_sandbox_fork else 0,
                        "payload": payload,
                    },
                )
        except Exception as exc:  # noqa: BLE001 - a broken ledger must not fail a run
            log.warning("econ: snapshot write failed (%s): %s", snap.snapshot_id, exc)
        return snap.snapshot_id

    def get_snapshot(self, snapshot_id: str) -> DailyEconomySnapshot | None:
        """The full state, or ``None``. This is the one call that reads the blob."""
        try:
            with self._open() as conn:
                row = conn.execute(
                    "SELECT payload FROM econ_snapshots WHERE snapshot_id = :sid",
                    {"sid": snapshot_id},
                ).fetchone()
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: snapshot read failed (%s): %s", snapshot_id, exc)
            return None
        if not row:
            return None
        data = _loads(row["payload"], None)
        if not isinstance(data, dict):
            return None
        try:
            return DailyEconomySnapshot(**data)
        except Exception as exc:  # noqa: BLE001 - a corrupt row must not 500 a page
            log.warning("econ: snapshot %s did not validate: %s", snapshot_id, exc)
            return None

    def latest_snapshot(self) -> DailyEconomySnapshot | None:
        """The newest canonical state by sim_date then creation order."""
        try:
            with self._open() as conn:
                row = conn.execute(
                    "SELECT snapshot_id FROM econ_snapshots "
                    "WHERE is_sandbox_fork = 0 ORDER BY sim_date DESC, created_at DESC, "
                    "snapshot_id DESC LIMIT 1"
                ).fetchone()
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: latest-snapshot lookup failed: %s", exc)
            return None
        return self.get_snapshot(row["snapshot_id"]) if row else None

    def list_snapshots(self, *, limit: int = 50, regime: str = "") -> list[dict[str, Any]]:
        """Metadata only — never the payload."""
        clauses, params = [], {"limit": max(1, min(int(limit), 500))}
        if regime:
            clauses.append("regime = :regime")
            params["regime"] = regime.upper()
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            with self._open() as conn:
                rows = conn.execute(
                    f"SELECT {SNAPSHOT_COLUMNS} FROM econ_snapshots {where} "
                    "ORDER BY sim_date DESC, created_at DESC, snapshot_id DESC LIMIT :limit",
                    params,
                ).fetchall()
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: snapshot listing failed: %s", exc)
            return []
        return [dict(r) for r in rows]

    def snapshot_count(self) -> int:
        try:
            with self._open() as conn:
                return int(conn.execute("SELECT COUNT(*) AS n FROM econ_snapshots").fetchone()["n"])
        except Exception:  # noqa: BLE001
            return 0

    # ------------------------------------------------------------------ #
    # Forks
    # ------------------------------------------------------------------ #

    def record_fork(
        self,
        *,
        fork_id: str,
        parent_snapshot_id: str,
        shocks: list[dict[str, Any]],
        result: dict[str, Any],
        label: str = "",
        parent_fork_id: str = "",
        depth: int = 0,
        seed: int = 0,
        horizon_days: int = 0,
        n_paths: int = 0,
        actor: str = "",
        session_id: str = "",
        elapsed_ms: float = 0.0,
        model_version: str = "",
    ) -> str:
        """Record a scenario run and its full result.

        This is the audit trail for the sandbox: which state was forked, with what
        shocks, by whom, and what came out. Fail-soft, because a scenario that could not
        be recorded is still a scenario the agent should see.
        """
        try:
            with self._open() as conn:
                conn.execute(
                    """
                    INSERT INTO econ_forks (
                        fork_id, created_at, label, parent_snapshot_id, parent_fork_id,
                        depth, seed, horizon_days, n_paths, shocks, result, actor,
                        session_id, elapsed_ms, model_version
                    ) VALUES (
                        :fork_id, :created_at, :label, :parent_snapshot_id, :parent_fork_id,
                        :depth, :seed, :horizon_days, :n_paths, :shocks, :result, :actor,
                        :session_id, :elapsed_ms, :model_version
                    )
                    ON CONFLICT(fork_id) DO UPDATE SET
                        result = excluded.result, elapsed_ms = excluded.elapsed_ms
                    """,
                    {
                        "fork_id": fork_id or _new_id("fork"),
                        "created_at": _now(),
                        "label": label[:200],
                        "parent_snapshot_id": parent_snapshot_id,
                        "parent_fork_id": parent_fork_id,
                        "depth": int(depth),
                        "seed": int(seed),
                        "horizon_days": int(horizon_days),
                        "n_paths": int(n_paths),
                        "shocks": _safe_json(shocks),
                        "result": _safe_json(result),
                        "actor": actor,
                        "session_id": session_id,
                        "elapsed_ms": float(elapsed_ms),
                        "model_version": model_version,
                    },
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: fork write failed (%s): %s", fork_id, exc)
        return fork_id

    def get_fork(self, fork_id: str) -> dict[str, Any] | None:
        try:
            with self._open() as conn:
                row = conn.execute(
                    "SELECT * FROM econ_forks WHERE fork_id = :fid", {"fid": fork_id}
                ).fetchone()
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: fork read failed (%s): %s", fork_id, exc)
            return None
        if not row:
            return None
        out = dict(row)
        out["shocks"] = _loads(out.get("shocks"), [])
        out["result"] = _loads(out.get("result"), {})
        return out

    def list_forks(self, *, limit: int = 50, session_id: str = "") -> list[dict[str, Any]]:
        """Metadata only — never the result blob.

        The result of a scenario is large (percentiles across 11 sectors at 3 horizons)
        and a listing that fetched it would be an order of magnitude slower for no gain.
        """
        clauses, params = [], {"limit": max(1, min(int(limit), 500))}
        if session_id:
            clauses.append("session_id = :session_id")
            params["session_id"] = session_id
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            with self._open() as conn:
                rows = conn.execute(
                    f"SELECT {FORK_COLUMNS} FROM econ_forks {where} "
                    "ORDER BY created_at DESC, fork_id DESC LIMIT :limit",
                    params,
                ).fetchall()
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: fork listing failed: %s", exc)
            return []
        out = []
        for r in rows:
            d = dict(r)
            d["shocks"] = _loads(d.get("shocks"), [])
            out.append(d)
        return out

    def fork_lineage(self, fork_id: str, *, max_depth: int = 8) -> list[dict[str, Any]]:
        """Walk a fork back to its canonical root, newest first.

        Bounded rather than recursive: depth is capped in application code, and a walk
        of <= 8 single-row lookups is cheaper and far easier to reason about than a
        recursive CTE.
        """
        chain: list[dict[str, Any]] = []
        seen: set[str] = set()
        current = fork_id
        while current and len(chain) < max_depth and current not in seen:
            seen.add(current)
            row = self.get_fork(current)
            if row is None:
                break
            chain.append(row)
            current = row.get("parent_fork_id") or ""
        return chain

    # ------------------------------------------------------------------ #
    # Scenario library
    # ------------------------------------------------------------------ #

    def save_scenario(
        self,
        *,
        name: str,
        shocks: list[dict[str, Any]],
        description: str = "",
        horizon_days: int = 30,
        n_paths: int = 200,
        seed: int = 0,
        kind: str = "custom",
        owner_user: str = "",
        is_template: bool = False,
        scenario_id: str = "",
    ) -> str:
        """Create or update a named scenario definition."""
        sid = scenario_id or _new_id("scen")
        now = _now()
        try:
            with self._open() as conn:
                conn.execute(
                    """
                    INSERT INTO econ_scenarios (
                        id, name, created_at, updated_at, description, horizon_days,
                        n_paths, seed, shocks, kind, owner_user, is_template, runs
                    ) VALUES (
                        :id, :name, :created_at, :updated_at, :description, :horizon_days,
                        :n_paths, :seed, :shocks, :kind, :owner_user, :is_template, 0
                    )
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        updated_at = excluded.updated_at,
                        description = excluded.description,
                        horizon_days = excluded.horizon_days,
                        n_paths = excluded.n_paths,
                        seed = excluded.seed,
                        shocks = excluded.shocks
                    """,
                    {
                        "id": sid,
                        "name": name[:200],
                        "created_at": now,
                        "updated_at": now,
                        "description": description[:2000],
                        "horizon_days": int(horizon_days),
                        "n_paths": int(n_paths),
                        "seed": int(seed),
                        "shocks": _safe_json(shocks),
                        "kind": kind,
                        "owner_user": owner_user,
                        "is_template": 1 if is_template else 0,
                    },
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: scenario write failed (%s): %s", sid, exc)
        return sid

    def get_scenario(self, scenario_id: str) -> dict[str, Any] | None:
        try:
            with self._open() as conn:
                row = conn.execute(
                    "SELECT * FROM econ_scenarios WHERE id = :id", {"id": scenario_id}
                ).fetchone()
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: scenario read failed: %s", exc)
            return None
        if not row:
            return None
        out = dict(row)
        out["shocks"] = _loads(out.get("shocks"), [])
        return out

    def list_scenarios(
        self, *, kind: str = "", scope: str = "", limit: int = 100
    ) -> list[dict[str, Any]]:
        """List scenario definitions, optionally filtered by kind and owner bucket.

        ``scope`` follows Axiom's memory-partition convention: empty means unfiltered,
        and the caller passes an ``owner_user`` bucket to narrow it.
        """
        clauses, params = [], {"limit": max(1, min(int(limit), 500))}
        if kind:
            clauses.append("kind = :kind")
            params["kind"] = kind
        if scope:
            clauses.append("(owner_user = :scope OR owner_user = '' OR owner_user = 'global')")
            params["scope"] = scope
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        try:
            with self._open() as conn:
                rows = conn.execute(
                    f"SELECT * FROM econ_scenarios {where} "
                    "ORDER BY is_template DESC, name LIMIT :limit",
                    params,
                ).fetchall()
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: scenario listing failed: %s", exc)
            return []
        out = []
        for r in rows:
            d = dict(r)
            d["shocks"] = _loads(d.get("shocks"), [])
            out.append(d)
        return out

    def note_scenario_run(self, scenario_id: str) -> None:
        try:
            with self._open() as conn:
                conn.execute(
                    "UPDATE econ_scenarios SET runs = runs + 1, updated_at = :now WHERE id = :id",
                    {"now": _now(), "id": scenario_id},
                )
        except Exception:  # noqa: BLE001 - a counter is not worth failing a run over
            pass

    def delete_scenario(self, scenario_id: str) -> bool:
        try:
            with self._open() as conn:
                cur = conn.execute(
                    "DELETE FROM econ_scenarios WHERE id = :id", {"id": scenario_id}
                )
                return cur.rowcount > 0
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: scenario delete failed: %s", exc)
            return False

    # ------------------------------------------------------------------ #
    # Briefings
    # ------------------------------------------------------------------ #

    def save_briefing(
        self,
        briefing: DailyMacroBriefing,
        *,
        snapshot_id: str = "",
        regime: str = "",
        call_id: str = "",
    ) -> str:
        """Persist a generated briefing together with the prompt version that made it.

        Storing ``prompt_id``/``prompt_version``/``call_id`` is what makes a briefing
        reproducible and auditable rather than an anonymous piece of prose: the exactly
        prompt is recoverable from the registry, and the LLM call is in the ledger.
        """
        bid = _new_id("brief")
        try:
            with self._open() as conn:
                conn.execute(
                    """
                    INSERT INTO econ_briefings (
                        briefing_id, sim_date, created_at, snapshot_id, headline_title,
                        narrative_md, regime, conviction, prompt_id, prompt_version,
                        call_id, payload
                    ) VALUES (
                        :briefing_id, :sim_date, :created_at, :snapshot_id, :headline_title,
                        :narrative_md, :regime, :conviction, :prompt_id, :prompt_version,
                        :call_id, :payload
                    )
                    """,
                    {
                        "briefing_id": bid,
                        "sim_date": briefing.sim_date.isoformat(),
                        "created_at": _now(),
                        "snapshot_id": snapshot_id,
                        "headline_title": briefing.headline_title[:300],
                        "narrative_md": briefing.executive_summary_md,
                        "regime": regime or "",
                        "conviction": float(briefing.conviction_score_macro_clarity),
                        "prompt_id": briefing.prompt_id,
                        "prompt_version": int(briefing.prompt_version or 0),
                        "call_id": call_id,
                        "payload": _safe_json(briefing.model_dump()),
                    },
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: briefing write failed: %s", exc)
        return bid

    def list_briefings(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Metadata only — never the narrative or payload."""
        try:
            with self._open() as conn:
                rows = conn.execute(
                    f"SELECT {BRIEFING_COLUMNS} FROM econ_briefings "
                    "ORDER BY sim_date DESC, created_at DESC LIMIT :limit",
                    {"limit": max(1, min(int(limit), 500))},
                ).fetchall()
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: briefing listing failed: %s", exc)
            return []
        return [dict(r) for r in rows]

    def get_briefing(self, briefing_id: str) -> dict[str, Any] | None:
        try:
            with self._open() as conn:
                row = conn.execute(
                    "SELECT * FROM econ_briefings WHERE briefing_id = :bid",
                    {"bid": briefing_id},
                ).fetchone()
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: briefing read failed: %s", exc)
            return None
        if not row:
            return None
        out = dict(row)
        out["payload"] = _loads(out.get("payload"), {})
        return out

    # ------------------------------------------------------------------ #
    # Diagnostics
    # ------------------------------------------------------------------ #

    def counts(self) -> dict[str, int]:
        """Row counts, for the UI and the health endpoint."""
        out: dict[str, int] = {}
        try:
            with self._open() as conn:
                for table in (
                    "econ_snapshots",
                    "econ_forks",
                    "econ_scenarios",
                    "econ_briefings",
                ):
                    out[table] = int(
                        conn.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
                    )
        except Exception as exc:  # noqa: BLE001
            log.warning("econ: counts failed: %s", exc)
        return out


_STORE: EconStore | None = None


def econ_store() -> EconStore:
    """The application store (module-level singleton).

    Late-bound via :func:`current_store` where a by-value import would freeze a
    pointer, mirroring the audit ledger's pattern.
    """
    global _STORE
    if _STORE is None:
        _STORE = EconStore()
    return _STORE


def current_store() -> EconStore:
    """Resolve the store at call time.

    A module-level ``from .store import econ_store`` binds the function *object*, so a
    later ``monkeypatch.setattr`` on this module would be ignored and the caller would
    silently use the real database. Callers that need to be patchable go through here.
    """
    return econ_store()


def reset_store() -> None:
    """Drop the singleton (tests)."""
    global _STORE
    _STORE = None


__all__ = [
    "BRIEFING_COLUMNS",
    "FORK_COLUMNS",
    "SNAPSHOT_COLUMNS",
    "EconStore",
    "current_store",
    "econ_store",
    "reset_store",
]
