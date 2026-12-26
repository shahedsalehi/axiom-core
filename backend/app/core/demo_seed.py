"""Auto-seed a fresh Axiom Core database with showcase research reports.

When a user clones or runs ``docker compose up`` without configuring an LLM,
Axiom Core seeds four real, grounded showcase reports (Economy Brief, NVDA
Stock Research, Morning Brief, Weekly Brief) from ``examples/demo_showcase.json``
so every screen in the UI immediately has real data to inspect.

Safety guarantees:
  - Runs ONLY when both ``agent_sessions`` and ``plans`` are empty.
  - Never runs under pytest (``PYTEST_CURRENT_TEST`` guard).
  - Controlled via ``AXIOM_SEED_DEMO`` (default ``1``; set ``0`` to disable).
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any

from . import db

log = logging.getLogger("axiom.core.demo_seed")

_DEFAULT_FIXTURE = Path(__file__).resolve().parents[3] / "examples" / "demo_showcase.json"


def _enabled() -> bool:
    if "PYTEST_CURRENT_TEST" in os.environ:
        return False
    raw = os.environ.get("AXIOM_SEED_DEMO", "1").strip().lower()
    return raw not in ("0", "false", "no", "off")


def seed_demo_showcase(
    db_path: Path | None = None,
    *,
    fixture_path: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Seed showcase sessions, plans, and economy briefing into an empty database."""
    if not force and not _enabled():
        return {"seeded": False, "reason": "disabled"}

    fpath = fixture_path or _DEFAULT_FIXTURE
    if not fpath.exists():
        return {"seeded": False, "reason": f"fixture not found: {fpath}"}

    data = json.loads(fpath.read_text(encoding="utf-8"))
    sessions = list(data.get("sessions") or [])
    plans = list(data.get("plans") or [])
    briefings = list(data.get("econ_briefings") or [])

    if db_path is not None:
        conn_ctx = db.connect(db_path, write=True)
    else:
        conn_ctx = db.connect_ready()

    counts = {"sessions": 0, "plans": 0, "econ_briefings": 0}
    with conn_ctx as conn:
        if db_path is not None:
            db.init_schema(conn)
        n_sess = conn.execute("SELECT COUNT(*) FROM agent_sessions").fetchone()[0]
        n_plan = conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0]
        if (n_sess > 0 or n_plan > 0) and not force:
            return {"seeded": False, "reason": "database not empty", "existing": {"sessions": n_sess, "plans": n_plan}}

        now = time.time()
        sess_cols = {r[1] for r in conn.execute("PRAGMA table_info(agent_sessions)").fetchall()}
        for idx, s in enumerate(sessions, start=1):
            sid = str(s["id"])
            doc = dict(s.get("doc") or {})
            if "report" not in doc and s.get("report"):
                doc["report"] = s["report"]
            rep_msg = str(doc.get("report") or doc.get("report_core") or "").strip()
            cols = [
                "id", "seq", "created_at", "updated_at", "status", "kind", "parent",
                "provider", "plan_id", "runs", "title", "objective", "symbols",
                "strategies", "schedule", "report_preview", "doc",
            ]
            vals: list[Any] = [
                sid,
                idx,
                float(s.get("created_at") or now),
                float(s.get("updated_at") or now),
                str(s.get("status") or "done"),
                str(s.get("kind") or "research"),
                str(s.get("parent") or ""),
                str(s.get("provider") or "demo-showcase"),
                str(s.get("plan_id") or ""),
                int(s.get("runs") or 1),
                str(s.get("title") or sid),
                str(s.get("objective") or ""),
                json.dumps(list(s.get("symbols") or [])),
                json.dumps(list(s.get("strategies") or [])),
                json.dumps(dict(s.get("schedule") or {})),
                str(s.get("report_preview") or rep_msg[:280]),
                json.dumps(doc),
            ]
            if "report" in sess_cols:
                cols.append("report")
                vals.append(rep_msg)
            placeholders = ", ".join("?" for _ in cols)
            conn.execute(
                f"INSERT OR IGNORE INTO agent_sessions ({', '.join(cols)}) VALUES ({placeholders})",
                tuple(vals),
            )
            if rep_msg:
                conn.execute(
                    "INSERT OR IGNORE INTO agent_session_events "
                    "(session_id, seq, ts, type, message) VALUES (?, ?, ?, ?, ?)",
                    (sid, 1, float(s.get("updated_at") or now), "report", rep_msg),
                )
            counts["sessions"] += 1

        for idx, p in enumerate(plans, start=1):
            pid = str(p["id"])
            doc = dict(p.get("doc") or {})
            if "report" not in doc and p.get("report"):
                doc["report"] = p["report"]
            conn.execute(
                "INSERT OR IGNORE INTO plans "
                "(id, seq, updated_at, ts, date, kind, title, symbol, session_id, "
                "run_started_at, run_finished_at, n_ideas, report_preview, latest_evaluation, doc) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    pid,
                    idx,
                    float(p.get("updated_at") or now),
                    float(p.get("ts") or now),
                    str(p.get("date") or ""),
                    str(p.get("kind") or "manual"),
                    str(p.get("title") or pid),
                    str(p.get("symbol") or ""),
                    str(p.get("session_id") or ""),
                    p.get("run_started_at"),
                    p.get("run_finished_at"),
                    int(p.get("n_ideas") or 0),
                    str(p.get("report_preview") or str(doc.get("report") or "")[:280]),
                    str(p.get("latest_evaluation") or ""),
                    json.dumps(doc),
                ),
            )
            counts["plans"] += 1

        # Seed econ_briefings if present in schema.
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "econ_briefings" in tables:
            for b in briefings:
                bid = str(b["briefing_id"])
                conn.execute(
                    "INSERT OR IGNORE INTO econ_briefings "
                    "(briefing_id, sim_date, created_at, snapshot_id, headline_title, narrative_md, "
                    "regime, conviction, prompt_id, prompt_version, call_id, payload) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        bid,
                        str(b.get("sim_date") or ""),
                        float(b.get("created_at") or now),
                        str(b.get("snapshot_id") or ""),
                        str(b.get("headline_title") or ""),
                        str(b.get("narrative_md") or ""),
                        str(b.get("regime") or ""),
                        float(b.get("conviction") or 0.0),
                        str(b.get("prompt_id") or ""),
                        int(b.get("prompt_version") or 0),
                        str(b.get("call_id") or ""),
                        json.dumps(dict(b.get("payload") or {})),
                    ),
                )
                counts["econ_briefings"] += 1

    log.info("demo showcase seeded: %s", counts)
    return {"seeded": True, "counts": counts}


__all__ = ["seed_demo_showcase"]
