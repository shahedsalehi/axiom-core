"""Shadow ideas: the trades the desk proposed and you did not take (review #2 Q5-2).

A scoreboard over executed trades only answers "how did the trades do". It cannot answer whether the
**filters** were right, or whether the ideas you skipped would have made money. Every desk idea that
is skipped, refused, expired or never approved is recorded here and later marked against real
subsequent bars with the same stop/target/horizon rules (`engine/setup_stats.simulate_signal`).

That comparison is the honest test of the funnel: if the shadows outperform the taken trades, the
gate is too tight; if they lose more, it is earning its keep.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time

log = logging.getLogger("axiom.portfolio.shadow")


def _conn():
    from ..core import db

    return db.connect_ready()


def record(
    ideas: list[dict],
    *,
    plan_id: str = "",
    owner: str = "",
    reason: str = "not executed",
    source: str = "",
) -> int:
    """Store one shadow row per idea that will not be executed. Returns the number written."""
    written = 0
    with _conn() as conn:
        for idea in ideas or []:
            if str(idea.get("action") or "open") not in ("open", "add"):
                continue
            symbol = str(idea.get("symbol") or "").upper()
            if not symbol:
                continue
            # Deterministic id: desk post-processing can run twice for one plan (a retry, a
            # resumed run), and a random id wrote the same skipped idea twice.
            key = "|".join(
                [
                    str(owner or ""),
                    str(plan_id or ""),
                    symbol,
                    str(idea.get("action") or "open"),
                    str(idea.get("entry") or ""),
                    str(idea.get("stop") or ""),
                ]
            )
            doc_payload: dict[str, str] = {"thesis": str(idea.get("thesis") or "")[:500]}
            if source:
                doc_payload["source"] = str(source)
            conn.execute(
                "INSERT INTO shadow_ideas (id, owner_user, created_at, plan_id, symbol, action, "
                "setup_type, bucket, entry, stop, target, horizon_days, status, reason, doc) "
                "VALUES (:id, :owner, :at, :plan, :sym, :action, :setup, :bucket, :entry, :stop, "
                ":target, :horizon, 'open', :reason, :doc) "
                "ON CONFLICT(id) DO NOTHING",
                {
                    "id": hashlib.sha1(key.encode("utf-8")).hexdigest()[:16],
                    "owner": owner or "",
                    "at": time.time(),
                    "plan": plan_id or "",
                    "sym": symbol,
                    "action": str(idea.get("action") or "open"),
                    "setup": str(idea.get("setup_type") or ""),
                    "bucket": str(idea.get("bucket") or "satellite"),
                    "entry": idea.get("entry"),
                    "stop": idea.get("stop"),
                    "target": idea.get("target"),
                    "horizon": int(idea.get("horizon_days") or 15),
                    "reason": str(idea.get("rejected_reason") or reason)[:500],
                    "doc": json.dumps(doc_payload),
                },
            )
            written += 1
    return written


def list_shadows(*, owner: str = "", status: str | None = None, limit: int = 200) -> list[dict]:
    clauses = []
    params: dict = {"limit": int(limit)}
    if owner:
        clauses.append("owner_user = :owner")
        params["owner"] = owner
    if status:
        clauses.append("status = :status")
        params["status"] = status
    sql = "SELECT * FROM shadow_ideas"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at DESC LIMIT :limit"
    with _conn() as conn:
        rows = conn.execute(sql, params).fetchall()
    out = []
    for row in rows:
        item = {k: row[k] for k in row.keys()}
        try:
            item["doc"] = json.loads(item.get("doc") or "{}")
        except Exception:  # noqa: BLE001
            item["doc"] = {}
        out.append(item)
    return out


def evaluate(*, owner: str = "", limit: int = 50) -> dict:
    """Mark open shadow ideas against cached bars with the OMS's exit rules."""
    from ..data.local_cache import LocalCache
    from ..engine.setup_stats import simulate_signal

    cache = LocalCache()
    evaluated = 0
    for idea in list_shadows(owner=owner, status="open", limit=limit):
        entry = idea.get("entry")
        stop = idea.get("stop")
        target = idea.get("target")
        horizon = int(idea.get("horizon_days") or 15)
        if not entry or not stop or not target:
            continue
        try:
            df = cache.load(str(idea["symbol"]))
        except Exception:  # noqa: BLE001
            df = None
        if df is None or len(df) < 2:
            continue
        try:
            created = str(time.strftime("%Y-%m-%d", time.localtime(float(idea["created_at"]))))
            idx = [i for i, d in enumerate([str(x)[:10] for x in df.index]) if d >= created]
            if not idx:
                continue
            at = idx[0] - 1
            if at < 0:
                continue
            sim = simulate_signal(df, stop=float(stop), target=float(target), horizon=horizon, at=at, entry_price=float(entry))
        except Exception:  # noqa: BLE001
            sim = None
        if sim is None:
            continue
        with _conn() as conn:
            conn.execute(
                "UPDATE shadow_ideas SET status = 'evaluated', outcome_r = :r, outcome = :o, "
                "evaluated_at = :at WHERE id = :id",
                {"r": round(float(sim["r"]), 3), "o": str(sim.get("outcome") or ""), "at": time.time(), "id": idea["id"]},
            )
        evaluated += 1
    return {"evaluated": evaluated}


def public_summary(since: float, through: float) -> dict:
    """Aggregate the dated shadow cohort without exporting individual desk decisions."""
    with _conn() as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n, COUNT(outcome_r) AS evaluated, "
            "SUM(CASE WHEN outcome_r > 0 THEN 1 ELSE 0 END) AS wins, AVG(outcome_r) AS avg_r "
            "FROM (SELECT CASE WHEN status = 'evaluated' AND evaluated_at <= :through "
            "THEN outcome_r END AS outcome_r FROM shadow_ideas "
            "WHERE created_at BETWEEN :since AND :through) AS cohort",
            {"since": since, "through": through},
        ).fetchone()
    evaluated = row["evaluated"]
    wins = row["wins"] or 0
    return {"n": row["n"], "evaluated": evaluated, "wins": wins, "avg_r": row["avg_r"],
            "win_rate": wins / evaluated if evaluated else None}


def summary(*, owner: str = "") -> dict:
    rows = list_shadows(owner=owner, limit=1000)
    done = [r for r in rows if r.get("status") == "evaluated"]
    rs = [float(r["outcome_r"]) for r in done if r.get("outcome_r") is not None]
    wins = sum(1 for r in rs if r > 0)
    return {
        "n": len(rows),
        "evaluated": len(done),
        "avg_r": round(sum(rs) / len(rs), 3) if rs else None,
        "win_rate": round(wins / len(rs), 3) if rs else None,
        "note": (
            "shadows are ideas the desk proposed and you did not take; compare with the scoreboard"
            if rows
            else "no shadow ideas yet"
        ),
        "recent": rows[:20],
    }
