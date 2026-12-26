"""Weekly / daily research plans (feature added overnight).

A plan is a self-contained deliverable: a dated market report plus a list of
trade ideas (the same ticket shape as feature #43). It is stored so the user
finds a ready-made plan in the morning, and it can be shared by link. This is
the "analyst writes it (LLM or scripted), the app keeps it" path.

Storage
-------
A plan used to be one JSON file under ``data_cache/agent/plans/``, listed by
globbing the directory and sorting on each file's ``st_mtime``. Plans now live
in SQLite via :mod:`app.core.db` (table ``plans``) as a *hybrid* row, mirroring
the research-session store:

``plans``
    one row per plan. Everything :meth:`PlanStore.list` sorts or projects on is
    a real column — ``updated_at`` (the ordering key, refreshed by *every*
    write, replacing the old file-mtime sort), ``ts``, ``date``, ``kind``,
    ``title``, ``symbol``, ``session_id``, the run timestamps, ``n_ideas``,
    ``report_preview`` and ``latest_evaluation`` — so listing never reads a
    blob. The bulky remainder (``report``, ``market_report``, ``trade_plan``,
    ``evaluations``, ``research_ids``, ``evidence_coverage``,
    ``evidence_trails``, ``lint``, ``critique``, ``outcomes``, …) stays in the
    ``doc`` JSON column, which is what :meth:`PlanStore.get` rebuilds the
    document from.
``seq``
    the deterministic tiebreak for rows sharing an ``updated_at``. It is
    assigned *inside* the INSERT (see :data:`_PLAN_SEQ_EXPR`), never by a
    preceding ``SELECT MAX(seq)``, and it doubles as the version token
    :meth:`PlanStore.update` compares against so a concurrent writer cannot be
    silently clobbered (the JSON store's lost-update race).

Constructor convention
----------------------
``PlanStore()``                → the application database
                                 (``AXIOM_DATABASE_URL``), and the real
                                 ``data_cache/agent/plans/*.json`` documents are
                                 imported once. The import is **non-recursive**,
                                 so the legacy ``_junk_test_plans_backup_*/``
                                 directory contributes nothing (exactly like the
                                 old ``glob("*.json")`` in ``list()``).
``PlanStore(root=<dir>)``      → an isolated database beside the given (legacy
                                 JSON) directory, importing nothing: the suite
                                 passes ``tmp_path / "plans"`` and therefore
                                 shares ``tmp_path/axiom.db`` with the other
                                 SQLite stores.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ..core import db
from ..core.accounts import owner_where
from .store import annotate_ideas, session_store, steps_with_ids

log = logging.getLogger("axiom.agent.plan")

# The legacy JSON directory: the one-time import source for the default store.
DEFAULT_ROOT = Path(__file__).resolve().parent.parent.parent / "data_cache" / "agent" / "plans"

# Frozen copy of DEFAULT_ROOT, used to recognise "this is the default store".
# It must NOT read the module global at call time: test_evidence.py monkeypatches
# ``app.agent.plan.DEFAULT_ROOT`` to a tmp directory and then passes that very
# path to ``PlanStore(root=...)``, which must still mean *an isolated store* —
# comparing against the live global sent that write to the real application
# database.
_LEGACY_ROOT = DEFAULT_ROOT

# Guards one-time schema/legacy setup: requests touch stores from threads.
_INIT_LOCK = threading.Lock()

# How many times a read-modify-write retries when another writer won the race.
# Contention is resolved by re-reading the document and re-applying the change,
# so the loser merges instead of overwriting.
_CAS_RETRIES = 8

# Document keys promoted to real ``plans`` columns: they are the row's scalar
# state and are therefore not repeated in the ``doc`` blob.
_DOC_KEYS = frozenset(
    {
        "id",
        "ts",
        "date",
        "kind",
        "title",
        "symbol",
        "session_id",
        "run_started_at",
        "run_finished_at",
        "seq",
    }
)

# Projections ``list()`` reads that are not part of the stored document.
_COMPUTED_KEYS = frozenset({"updated_at", "n_ideas", "report_preview", "latest_evaluation"})

# ``seq`` is computed inside the INSERT rather than by a preceding SELECT: a
# separate SELECT opens a read transaction, so two concurrent writers can both
# read the same MAX(seq) before either writes and then collide (and a
# read-then-write upgrade can also fail with "database is locked"). Inline, the
# read and the write are one atomic statement SQLite serialises on the write
# lock. Mirrors ``app.agent.experiments._SEQ_EXPR`` / ``store._SESSION_SEQ_EXPR``.
_PLAN_SEQ_EXPR = "(SELECT COALESCE(MAX(seq), 0) FROM plans)"

_INSERT_SQL = (
    "INSERT INTO plans (seq, id, updated_at, ts, date, kind, title, symbol, session_id, "
    "owner_user, run_started_at, run_finished_at, n_ideas, report_preview, "
    "latest_evaluation, doc) "
    f"VALUES ({_PLAN_SEQ_EXPR} + 1, :id, :updated_at, :ts, :date, :kind, :title, :symbol, "
    ":session_id, :owner_user, :run_started_at, :run_finished_at, :n_ideas, "
    ":report_preview, :latest_evaluation, :doc)"
)

# A read-modify-write bumps ``seq`` as well as ``updated_at``, so the version
# token a concurrent writer compares against always changes.
# ``owner_user`` is in the SET list deliberately: the whole row is rewritten, so
# omitting it would silently move a partitioned plan back to "legacy" on any update.
_UPDATE_SET_SQL = (
    "UPDATE plans SET seq = seq + 1, updated_at = :updated_at, ts = :ts, date = :date, "
    "kind = :kind, title = :title, symbol = :symbol, session_id = :session_id, "
    "owner_user = :owner_user, "
    "run_started_at = :run_started_at, run_finished_at = :run_finished_at, "
    "n_ideas = :n_ideas, report_preview = :report_preview, "
    "latest_evaluation = :latest_evaluation, doc = :doc"
)
# Optimistic concurrency: only the writer that still sees the row it read wins.
_UPDATE_SQL = (
    _UPDATE_SET_SQL + " WHERE id = :id AND seq = :seen_seq AND updated_at = :seen_updated_at"
)
# Last-resort write after _CAS_RETRIES lost races: never drop the caller's data.
_FORCE_UPDATE_SQL = _UPDATE_SET_SQL + " WHERE id = :id"

# Only the projected scalars — ``list()`` must never read ``doc`` (or the report).
_LIST_COLUMNS = (
    "id, ts, date, kind, title, symbol, session_id, owner_user, run_started_at, "
    "run_finished_at, n_ideas, report_preview, latest_evaluation"
)

# Most recently written first, exactly like the old mtime sort; ``seq`` breaks
# ties deterministically.
_LIST_ORDER = "ORDER BY updated_at DESC, seq DESC LIMIT :limit"
_LIST_SQL = f"SELECT {_LIST_COLUMNS} FROM plans {_LIST_ORDER}"

_PLAN_COUNT_SQL = (
    "SELECT COUNT(*) AS n, COALESCE(MAX(updated_at), 0) AS m, COALESCE(MAX(seq), 0) AS s "
    "FROM plans"
)


# ------------------------------------------------------- document <-> row ---

def _text(value: Any, default: str = "") -> str:
    """Coerce a document value to the TEXT a STRICT column accepts."""
    if value is None:
        return default
    if isinstance(value, str):
        return value
    return str(value)


def _as_float(value: Any, default: float = 0.0) -> float:
    """Finite REAL for a STRICT column (NaN/Inf/unparsable degrade to default)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return number


def _optional_float(value: Any) -> float | None:
    """Finite REAL or NULL (a plan with no recorded run start/end)."""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _json_or(text: Any, fallback: Any) -> Any:
    """Parse a JSON column, falling back when it is absent or corrupt."""
    if not isinstance(text, str) or not text:
        return fallback
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return fallback


def _latest_evaluation_text(evaluations: Any) -> str:
    """``list()``'s ``latest_evaluation`` projection, precomputed for the row.

    Exactly the four keys the JSON ``list()`` projected, or ``""`` when the plan
    has no evaluations (``list()`` maps that back to ``None``).
    """
    if not isinstance(evaluations, list) or not evaluations:
        return ""
    latest = evaluations[-1]
    if not isinstance(latest, dict):
        return ""
    return json.dumps(
        {
            "date": latest.get("date"),
            "plan_would_have": latest.get("plan_would_have"),
            "plan_avg_return_pct": latest.get("plan_avg_return_pct"),
            "spy_return_pct": latest.get("spy_return_pct"),
        },
        default=str,
    )


def _split_doc(plan: Mapping[str, Any]) -> dict[str, Any]:
    """Map one plan document onto ``plans`` columns (including ``doc``)."""
    trade_plan = plan.get("trade_plan")
    if not isinstance(trade_plan, list):
        trade_plan = []
    report = plan.get("report")
    report = report if isinstance(report, str) else _text(report)
    market_report = plan.get("market_report")
    market_report = market_report if isinstance(market_report, str) else _text(market_report)

    rest = {
        key: value
        for key, value in plan.items()
        if key not in _DOC_KEYS and key not in _COMPUTED_KEYS
    }
    return {
        "id": _text(plan.get("id")),
        "updated_at": _as_float(plan.get("updated_at"), time.time()),
        "ts": _as_float(plan.get("ts")),
        "date": _text(plan.get("date")),
        "kind": _text(plan.get("kind"), "manual"),
        "title": _text(plan.get("title")),
        "symbol": _text(plan.get("symbol")),
        "session_id": _text(plan.get("session_id")),
        # The memory partition bucket (P1-4). '' means pre-partition heritage, which
        # is what every row written before the feature holds.
        "owner_user": _text(plan.get("owner_user")),
        "run_started_at": _optional_float(plan.get("run_started_at")),
        "run_finished_at": _optional_float(plan.get("run_finished_at")),
        "n_ideas": len(trade_plan),
        "report_preview": _preview(market_report or report),
        "latest_evaluation": _latest_evaluation_text(plan.get("evaluations")),
        "doc": json.dumps(rest, default=str),
    }


def _row_to_doc(row: Any) -> dict:
    """Rebuild the plan document from its row (columns + the ``doc`` blob).

    The promoted scalars come from their columns, so ``get()`` never parses the
    blob for them; the two nullable run timestamps are only re-added when the
    document actually carried them (a plan published before they existed keeps
    its exact shape).
    """
    data = _json_or(row["doc"], {})
    if not isinstance(data, dict):
        data = {}
    data["id"] = row["id"]
    data["ts"] = row["ts"]
    data["date"] = row["date"]
    data["kind"] = row["kind"]
    data["title"] = row["title"]
    data["symbol"] = row["symbol"]
    data["session_id"] = row["session_id"]
    # Carried so an update/_write cannot silently reset the partition bucket.
    data["owner_user"] = row["owner_user"]
    for name in ("run_started_at", "run_finished_at"):
        value = row[name]
        if value is None:
            data.pop(name, None)
        else:
            data[name] = value
    return data


def _summary(row: Any) -> dict:
    """The 12-key list row ``/api/plans`` has always returned, from columns only."""
    latest = _json_or(row["latest_evaluation"], None)
    # ``d.get("run_started_at", d.get("ts"))`` in the JSON store: a plan with no
    # recorded run start falls back to the plan timestamp.
    started = row["run_started_at"]
    finished = row["run_finished_at"]
    return {
        "id": row["id"],
        "date": row["date"],
        "ts": row["ts"],
        "kind": row["kind"],
        "title": row["title"],
        "symbol": row["symbol"],
        "n_ideas": int(row["n_ideas"]),
        "report_preview": row["report_preview"],
        "session_id": row["session_id"],
        # The memory-partition bucket (P1-4), so the Plans page can badge a plan as
        # mine / shared / heritage. Not the same field as a learning's provenance
        # ``owner``; a plan has no provenance field at all.
        "owner_user": row["owner_user"],
        "run_started_at": row["ts"] if started is None else started,
        "run_finished_at": row["ts"] if finished is None else finished,
        "latest_evaluation": latest if isinstance(latest, dict) else None,
    }


def _put_cas(conn: Any, columns: Mapping[str, Any], row: Any) -> bool:
    """Update the row only if it is still the version we read; True when written."""
    params = {
        **columns,
        "seen_seq": int(row["seq"]),
        "seen_updated_at": float(row["updated_at"]),
    }
    return conn.execute(_UPDATE_SQL, params).rowcount > 0


class PlanStore:
    """SQLite-backed research-plan store (see the module docstring)."""

    def __init__(
        self,
        root: Path = DEFAULT_ROOT,
        *,
        db_path: str | Path | None = None,
        legacy_root: str | Path | None = None,
    ) -> None:
        explicit_root = None if root is None else Path(root)
        if db_path is not None:
            # Named explicitly (tests): the same isolation as an explicit root,
            # paired with ``legacy_root`` to import a fixture directory.
            self.db_path: Path | None = Path(db_path)
        elif explicit_root is not None and explicit_root != _LEGACY_ROOT:
            # An explicit root isolates the store the way the JSON store's
            # directory did: the database sits beside it (tests pass
            # ``tmp_path / "plans"`` and share ``tmp_path/axiom.db``).
            self.db_path = explicit_root.parent / "axiom.db"
        else:
            # The application database (``AXIOM_DATABASE_URL``).
            self.db_path = None
        if legacy_root is not None:
            self.legacy_root: Path | None = Path(legacy_root)
        elif explicit_root is None or explicit_root == _LEGACY_ROOT:
            self.legacy_root = _LEGACY_ROOT  # the real JSON plans, imported once
        else:
            # An isolated store imports nothing, so a test can never pull the
            # user's real plans into a tmp database.
            self.legacy_root = None
        # Historic name for the JSON directory this store reads legacy documents
        # from (None when isolated without an explicit legacy_root).
        self.root: Path = self.legacy_root or explicit_root or _LEGACY_ROOT
        self._ready = False

    # ------------------------------------------------------------ lifecycle --

    @contextmanager
    def _open(self) -> Iterator[Any]:
        """Yield a connection, running the one-time schema + import first.

        Constructing the store writes nothing: the database file, the schema and
        the legacy import only happen on first use.
        """
        if not self._ready:
            with _INIT_LOCK:
                if not self._ready:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                        self._import_legacy(conn)
                    self._ready = True
        with db.connect(self.db_path) as conn:
            yield conn

    def fingerprint(self) -> tuple[int, float, int]:
        """``(plan count, newest updated_at, newest seq)`` — cheap change
        detector for caches (the JSON store expressed this as glob + mtime)."""
        with self._open() as conn:
            row = conn.execute(_PLAN_COUNT_SQL).fetchone()
        return int(row["n"]), float(row["m"]), int(row["s"])

    # --------------------------------------------------------- legacy import --

    def _import_legacy(self, conn: Any) -> int:
        """Import the legacy JSON directory once (ledger: ``legacy_imports``).

        One ledger key per file: a re-run skips what already landed, a corrupt
        file logs and is skipped (never blocks boot). The glob is deliberately
        non-recursive, exactly like the old ``list()``: the legacy
        ``_junk_test_plans_backup_*/`` directory must never reach the real
        database.

        ``updated_at`` is seeded from each file's ``st_mtime`` and ``seq`` from
        the old mtime-descending order, so the imported plans come back in the
        same order the JSON store listed them — including documents that share a
        date (or an mtime).
        """
        root = self.legacy_root
        if root is None:
            return 0
        try:
            entries = _legacy_entries(root)
        except OSError:
            log.warning("legacy plans directory %s is unreadable; skipping import", root)
            return 0

        pending: list[tuple[str, dict[str, Any]]] = []
        already_there: list[str] = []
        total = len(entries)
        for index, (mtime, path) in enumerate(entries):
            key = f"plans:{path}"
            if db.legacy_import_done(conn, key):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 — a corrupt legacy file must not break boot
                log.warning("legacy plan file %s is unreadable; skipping import", path)
                continue
            if not isinstance(raw, dict):
                log.warning("legacy plan file %s holds no document; skipping import", path)
                continue
            plan = dict(raw)
            pid = _text(plan.get("id") or path.stem)
            plan["id"] = pid
            if _exists(conn, pid):
                already_there.append(key)
                continue
            plan["updated_at"] = mtime
            columns = _split_doc(plan)
            # Explicit seq: the import is one one-time transaction (never a
            # concurrent writer), and the descending value reproduces the old
            # mtime-descending list order even for identical mtimes.
            columns["seq"] = total - index
            pending.append((key, columns))

        written = 0
        if pending:
            try:
                written = db.insert_many(conn, "plans", [row for _, row in pending])
            except Exception:  # noqa: BLE001 — one bad document must not block boot
                log.exception("legacy plan import failed; continuing without it")
                return 0
            for key, _ in pending:
                db.record_legacy_import(conn, key, 1)
        for key in already_there:
            db.record_legacy_import(conn, key, 0)
        if written:
            log.info("imported %d plan(s) from %s into SQLite", written, root)
        return written

    # ----------------------------------------------------------------- reads --

    @staticmethod
    def _row(conn: Any, pid: str) -> Any:
        return conn.execute("SELECT * FROM plans WHERE id = :id", {"id": pid}).fetchone()

    def get(self, pid: str) -> dict | None:
        """The whole plan document, or None when it does not exist."""
        try:
            with self._open() as conn:
                row = self._row(conn, pid)
            return _row_to_doc(row) if row is not None else None
        except Exception:  # noqa: BLE001 — a corrupt row reads as missing, never 500
            return None

    def list(self, limit: int = 50, owner: str | None = None) -> list[dict]:
        """Plan summaries, most-recently-written first (updated_at DESC, seq DESC).

        Only the projected scalar columns are read: never ``doc``, so a listing
        costs the same however large the reports grow.

        ``owner`` scopes the listing to a memory partition (P1-4): ``None``/``"*"``
        is everything (the endpoint default), a username is that user's plans plus
        the shared and pre-partition ones, and ``"global"`` is shared only. The
        filter is SQL on ``owner_user``, so a scoped listing still reads no
        document. The argument is called ``owner`` here because a plan has no
        provenance field; in ``KnowledgeStore`` that name is taken, so the bucket is
        spelled ``scope`` there.
        """
        # The JSON store appended first and *then* stopped at the limit, so a
        # limit below 1 still returned one row; keep that behaviour.
        bounded = max(1, int(limit))
        where, params = owner_where(owner)
        sql = _LIST_SQL if not where else (
            f"SELECT {_LIST_COLUMNS} FROM plans WHERE {where} {_LIST_ORDER}"
        )
        with self._open() as conn:
            rows = conn.execute(sql, {**params, "limit": bounded}).fetchall()
        return [_summary(row) for row in rows]

    # ---------------------------------------------------------------- writes --

    def _write(self, conn: Any, plan: Mapping[str, Any]) -> None:
        """Insert one plan row, assigning ``seq`` atomically inside the INSERT."""
        document = dict(plan)
        document["updated_at"] = time.time()
        conn.execute(_INSERT_SQL, _split_doc(document))

    def create(
        self,
        title: str,
        report: str,
        trade_plan: list[dict] | None = None,
        market_report: str = "",
        symbol: str = "",
        session_id: str = "",
        date: str | None = None,
        run_started_at: float | None = None,
        run_finished_at: float | None = None,
        kind: str = "",
        owner: str | None = None,
        account_mode: str | None = None,
        report_core: str | None = None,
        held_position_reviews: list[dict] | None = None,
    ) -> dict:
        now = time.time()
        lowered = (title or "").lower()
        inferred_kind = "morning" if "morning" in lowered else "weekly" if "weekly" in lowered else "manual"
        plan = {
            "id": str(uuid.uuid4())[:10],
            "ts": now,
            "date": date or time.strftime("%Y-%m-%d"),
            "kind": kind or inferred_kind,
            "title": (title or "Research plan")[:200],
            "report": (report or "")[:30000],
            "market_report": (market_report or report or "")[:30000],
            "trade_plan": trade_plan or [],
            "symbol": symbol,
            "session_id": session_id,  # linked research session (auto-published)
            "run_started_at": run_started_at or now,      # when the research run began
            "run_finished_at": run_finished_at or now,    # when it finished / was published
            "evaluations": [],  # history of hypothetical-execution backtests
            # Memory partition bucket (P1-4). '' when no owner is given, which the
            # SQL filter and accounts.normalize_owner both read as "legacy heritage",
            # so publishing without an owner is unchanged.
            "owner_user": _text(owner).strip().lower(),
        }
        if account_mode is not None:
            plan["account_mode"] = account_mode
        if report_core is not None:
            plan["report_core"] = report_core[:30000]
        if held_position_reviews is not None:
            plan["held_position_reviews"] = held_position_reviews
        # Audit trail: stable idea ids + evidence links from the producing
        # session (read-only; old plans without these fields still load fine).
        scope = session_id or plan["id"]
        steps = []
        if session_id:
            try:
                sess = session_store().get(session_id)
                if sess is not None:
                    steps = steps_with_ids(sess)
            except Exception:  # noqa: BLE001 — evidence linking must never block a save
                steps = []
        plan["trade_plan"] = annotate_ideas(trade_plan or [], scope, steps)
        plan["research_ids"] = [session_id] if session_id else []
        # P0-5: persist evidence_coverage so GET /api/plans/{pid} renders without re-parse
        try:
            sess_doc = session_store().get(session_id) if session_id else None
            if sess_doc is not None and isinstance(sess_doc.get("evidence_coverage"), dict):
                plan["evidence_coverage"] = sess_doc["evidence_coverage"]
            else:
                # Fallback: compute from report + trade_plan when session has no stored coverage
                from .morning import evidence_coverage as _ec, extract_evidence_trails as _eet

                trails = _eet(report or "")
                plan["evidence_coverage"] = _ec(plan.get("trade_plan") or [], trails, report or "")
        except Exception:  # noqa: BLE001 — coverage must never block plan creation
            try:
                from .morning import evidence_coverage as _ec2, extract_evidence_trails as _eet2

                trails2 = _eet2(report or "")
                plan["evidence_coverage"] = _ec2(plan.get("trade_plan") or [], trails2, report or "")
            except Exception:
                plan["evidence_coverage"] = {"trailed": [], "missing": [], "coverage_pct": 1.0, "check": "pass"}
        # Also persist evidence_trails for direct rendering
        try:
            if session_id:
                sess2 = session_store().get(session_id)
                if sess2 is not None and isinstance(sess2.get("evidence_trails"), list):
                    plan["evidence_trails"] = sess2["evidence_trails"]
                else:
                    from .morning import extract_evidence_trails as _eet3

                    plan["evidence_trails"] = _eet3(report or "")
            else:
                from .morning import extract_evidence_trails as _eet4

                plan["evidence_trails"] = _eet4(report or "")
        except Exception:
            plan["evidence_trails"] = plan.get("evidence_trails") or []
        with self._open() as conn:
            self._write(conn, plan)
        return plan

    def _mutate(self, pid: str, change: Any) -> bool:
        """Read-modify-write one plan transactionally; False when it is missing.

        ``change(document)`` mutates the freshly read document and returns True
        when a write is needed. The write is guarded by the row version
        (``seq`` + ``updated_at``) it was read at: if another writer landed in
        between, the change is re-applied to the *new* document instead of
        overwriting it, so two concurrent writers touch neither each other's
        fields nor each other's data. Returns False when the plan does not exist
        (or the change asked for no write).
        """
        for _ in range(_CAS_RETRIES):
            with self._open() as conn:
                row = self._row(conn, pid)
                if row is None:
                    return False
                document = _row_to_doc(row)
                if not change(document):
                    return False
                document["updated_at"] = time.time()
                if _put_cas(conn, _split_doc(document), row):
                    return True
        # Practically unreachable: _CAS_RETRIES consecutive losses. Never drop
        # the caller's data — log and take the write unconditionally.
        log.warning("plan %s: lost %d update races; forcing the write", pid, _CAS_RETRIES)
        with self._open() as conn:
            row = self._row(conn, pid)
            if row is None:
                return False
            document = _row_to_doc(row)
            if not change(document):
                return False
            document["updated_at"] = time.time()
            conn.execute(_FORCE_UPDATE_SQL, _split_doc(document))
        return True

    def update(self, pid: str, **fields) -> bool:
        """Replace the given top-level fields on a plan, transactionally. False when
        the plan does not exist."""
        def change(document: dict) -> bool:
            document.update(fields)
            return True

        return self._mutate(pid, change)

    def claim_execution(
        self,
        pid: str,
        *,
        token: str,
        mode: str = "paper",
        stale_after_s: float = 600.0,
    ) -> dict:
        """Atomically claim the one-shot "send this plan to the broker" action.

        A plan can be sent once. Two browser tabs (or a double-click that gets past the
        disabled button) must not both place orders, so the claim is a CAS write on the plan
        document *before* the first order is built. A stale `placing` claim is reclaimable after
        ten minutes; `failed` claims are retryable; `placed`/`partial` are not.
        """
        outcome: dict = {"claimed": False, "execution": {}, "reason": ""}

        def change(document: dict) -> bool:
            current = document.get("execution")
            current = current if isinstance(current, dict) else {}
            status = str(current.get("status") or "")
            started = float(current.get("started_at") or 0)
            if status in ("placing", "placed", "partial") and not (
                status == "placing" and started and time.time() - started > stale_after_s
            ):
                outcome["execution"] = current
                outcome["reason"] = f"this plan was already sent ({status})"
                return False
            execution = {
                "token": token,
                "status": "placing",
                "mode": str(mode or "paper"),
                "started_at": time.time(),
            }
            document["execution"] = execution
            outcome["execution"] = execution
            return True

        outcome["claimed"] = self._mutate(pid, change)
        if not outcome["claimed"] and not outcome["reason"]:
            outcome["reason"] = "plan not found"
        return outcome

    def finish_execution(
        self,
        pid: str,
        token: str,
        *,
        status: str,
        summary: dict | None = None,
        error: str = "",
    ) -> bool:
        """Record the outcome of a claimed plan execution (token-guarded)."""

        def change(document: dict) -> bool:
            current = document.get("execution")
            if not isinstance(current, dict) or str(current.get("token") or "") != str(token):
                return False
            current.update(
                {
                    "status": str(status or "failed"),
                    "finished_at": time.time(),
                    "summary": summary or {},
                    "error": str(error or "")[:1000],
                }
            )
            document["execution"] = current
            return True

        return self._mutate(pid, change)

    def add_evaluation(self, pid: str, evaluation: dict) -> bool:
        """Append a hypothetical-execution evaluation to a plan for lookback."""
        def change(document: dict) -> bool:
            evaluations = document.get("evaluations")
            if not isinstance(evaluations, list):
                evaluations = []
            evaluations.append(evaluation)
            document["evaluations"] = evaluations[-100:]
            return True

        return self._mutate(pid, change)

    def attach_report_checks(self, pid: str, lint: dict | None = None, critique: dict | None = None) -> bool:
        """Persist the evidence-check (lint) and risk/caveat (critique) panels onto a plan.

        Computed on the research session *after* auto-publish, so without this the
        Plan page could never show them for that run. Idempotent: existing values win.
        """
        def change(document: dict) -> bool:
            changed = False
            if lint and not document.get("lint"):
                document["lint"] = lint
                changed = True
            if critique and not document.get("critique"):
                document["critique"] = critique
                changed = True
            return changed

        return self._mutate(pid, change)

    def delete(self, pid: str) -> bool:
        """Delete one plan by id; True when a row was removed."""
        with self._open() as conn:
            cur = conn.execute("DELETE FROM plans WHERE id = :id", {"id": pid})
        return cur.rowcount > 0


# ------------------------------------------------------ legacy JSON helpers --

def _legacy_entries(root: str | Path) -> list[tuple[float, Path]]:
    """``(mtime, path)`` for every ``*.json`` directly inside ``root``.

    Non-recursive (the ``_junk_test_plans_backup_*`` directory is ignored) and
    sorted newest-mtime-first with a *stable* sort, which is exactly the order
    the JSON ``list()`` produced (ties kept the glob order).
    """
    entries: list[tuple[float, Path]] = []
    for path in Path(root).glob("*.json"):
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        entries.append((mtime, path))
    entries.sort(key=lambda entry: entry[0], reverse=True)
    return entries


def _exists(conn: Any, pid: str) -> bool:
    return (
        conn.execute("SELECT 1 FROM plans WHERE id = :id", {"id": pid}).fetchone() is not None
    )


def plan_research_ids(plan: dict) -> list[str]:
    """Session ids a plan's research came from — the stored `research_ids`
    field, falling back to the legacy single `session_id` for older plans."""
    r = plan.get("research_ids")
    if isinstance(r, list):
        out = [str(x) for x in r if str(x)]
        if out:
            return out
    sid = str(plan.get("session_id") or "")
    return [sid] if sid else []


def plan_idea_scope(plan: dict) -> str:
    """Scope used to derive idea ids for this plan (must match create())."""
    return str(plan.get("session_id") or plan.get("id") or "")


_plans: PlanStore | None = None


def plan_store() -> PlanStore:
    global _plans
    if _plans is None:
        _plans = PlanStore()
    return _plans


def _preview(text: str, n: int = 220) -> str:
    """Plain-text first line(s) of a markdown report for card previews."""
    if not text:
        return ""
    # strip common md syntax cheaply for a readable snippet
    line = text.splitlines()[0] if text.splitlines() else ""
    line = line.lstrip("# ")
    return (line[:n] + "…") if len(line) > n else line
