"""Trading-Journal AI Coach (feature #18).

Reads the user's journal trade history and reports behavioral leaks (e.g.
"you cut winners early after 10am losses", revenge trading after red days)
with concrete evidence, then (when an LLM is available) narrates the top
findings in plain supportive language.

The meta-skill: improving the trader, not just the strategies.

Everything here is stdlib-only except the existing journal / LLM modules.
The coach never raises on empty/malformed input and never lets an LLM
failure bubble up.
"""

from __future__ import annotations

import concurrent.futures
import time
from datetime import datetime, timezone
from typing import Any

from .agent.llm import make_client

# Behavioural thresholds (tuned for a solo day-trader journal).
REVENGE_WINDOW_S = 30 * 60        # 30 minutes after a loss = revenge proxy
OVERTRADE_DAILY_CAP = 5           # more round-trips than this in a day
EARLY_EXIT_R_CAP = 1.0            # winners closed below this R are "early exits"
EARLY_EXIT_MIN = 4                # min early-exit winners to report the leak
EARLY_EXIT_MIN_FRAC = 0.30        # min fraction of all winners to report
REVENGE_MIN = 3                   # min revenge trades to report the leak
HOUR_MIN_N = 3                    # min trades in an hour to compare win rates
WORST_HOUR_DELTA_PP = 20          # worst-hour win rate gap (percentage points)
RED_DAY_MIN = 2                   # min red-day recurrences to report the leak
COACH_TIMEOUT_S = 25              # hard cap on the live coaching call


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _f(x: Any, default: float = 0.0) -> float:
    """Coerce to float, tolerating None / junk / numpy / pandas scalars."""
    try:
        if x is None:
            return default
        v = float(x)
        if v != v:  # NaN
            return default
        return v
    except (TypeError, ValueError):
        return default


def _ts(t: dict) -> float:
    """Best-effort timestamp for a trade: ts (epoch) else parse date."""
    ts = t.get("ts")
    if ts:
        try:
            v = float(ts)
            if v and v == v:
                return v
        except (TypeError, ValueError):
            pass
    d = str(t.get("date") or "")
    try:
        return datetime.strptime(d, "%Y-%m-%d").timestamp()
    except ValueError:
        return 0.0


def _safe(trades: Any) -> list[dict]:
    if not isinstance(trades, list):
        return []
    out = []
    for t in trades:
        if isinstance(t, dict):
            out.append(t)
    return out


# ---------------------------------------------------------------------------
# rule-based stats + findings
# ---------------------------------------------------------------------------

def _compute_stats(trades: list[dict]) -> dict[str, Any]:
    n = len(trades)
    r_mult = [_f(t.get("r_multiple")) for t in trades if t.get("r_multiple") is not None]
    r_mult = [r for r in r_mult if r == r]
    winners = [t for t in trades if _f(t.get("pnl")) > 0]
    losers = [t for t in trades if _f(t.get("pnl")) < 0]
    avg_r = (sum(r_mult) / len(r_mult)) if r_mult else None
    overall_win_rate = (len(winners) / n) if n else None
    avg_win_r = (
        sum(_f(t.get("r_multiple")) for t in winners if t.get("r_multiple") is not None)
        / len(winners)
        if winners
        else None
    )
    avg_loss_r = (
        sum(_f(t.get("r_multiple")) for t in losers if t.get("r_multiple") is not None)
        / len(losers)
        if losers
        else None
    )

    # hour-of-day win rate (from best-available timestamp)
    hours: dict[int, list[dict]] = {}
    for t in trades:
        ts = _ts(t)
        if not ts:
            continue
        dt = datetime.fromtimestamp(ts)
        hours.setdefault(dt.hour, []).append(t)
    hour_stats = []
    for h in sorted(hours):
        ht = hours[h]
        w = [x for x in ht if _f(x.get("pnl")) > 0]
        hour_stats.append(
            {
                "hour": h,
                "n": len(ht),
                "win_rate": (len(w) / len(ht)) if ht else None,
            }
        )
    best_hour = None
    worst_hour = None
    eligible = [h for h in hour_stats if h["n"] >= HOUR_MIN_N]
    if eligible:
        best_hour = max(eligible, key=lambda h: (h["win_rate"] or 0, h["n"]))
        worst_hour = min(eligible, key=lambda h: (h["win_rate"] or 1, -h["n"]))

    # revenge proxy: trades opened within REVENGE_WINDOW_S of a prior loss
    ordered = sorted(trades, key=_ts)
    revenge_count = 0
    revenge_trades: list[dict] = []
    for i, t in enumerate(ordered):
        ts = _ts(t)
        if not ts:
            continue
        for j in range(i - 1, -1, -1):
            prior = ordered[j]
            if _f(prior.get("pnl")) >= 0:
                continue
            p_ts = _ts(prior)
            if p_ts and 0 < (ts - p_ts) <= REVENGE_WINDOW_S:
                revenge_count += 1
                revenge_trades.append(t)
                break
            if p_ts and (ts - p_ts) > REVENGE_WINDOW_S:
                break

    # early-exit winners: closed at 0 < r < EARLY_EXIT_R_CAP
    early_exits = [t for t in winners if 0 < _f(t.get("r_multiple")) < EARLY_EXIT_R_CAP]

    # overtrading: round-trips per day
    by_day: dict[str, int] = {}
    for t in trades:
        d = str(t.get("date") or "")
        if d:
            by_day[d] = by_day.get(d, 0) + 1
    overtrade_days = [d for d, c in by_day.items() if c > OVERTRADE_DAILY_CAP]

    # losses after red days (revenge after a losing day)
    day_pnl: dict[str, float] = {}
    for t in trades:
        d = str(t.get("date") or "")
        if d:
            day_pnl[d] = day_pnl.get(d, 0.0) + _f(t.get("pnl"))
    red_days = {d for d, p in day_pnl.items() if p < 0}
    sorted_days = sorted(day_pnl.keys())
    red_after_count = 0
    red_after_trades: list[dict] = []
    for i, d in enumerate(sorted_days):
        if d in red_days and i > 0 and sorted_days[i - 1] in red_days:
            red_after_count += 1
            red_after_trades.extend([t for t in trades if t.get("date") == d])

    return {
        "n_trades": n,
        "overall_win_rate": overall_win_rate,
        "avg_r": avg_r,
        "avg_win_r": avg_win_r,
        "avg_loss_r": avg_loss_r,
        "early_exit_count": len(early_exits),
        "revenge_count": revenge_count,
        "overtrade_days": overtrade_days,
        "best_hour": best_hour,
        "worst_hour": worst_hour,
        "hour_stats": hour_stats,
        "by_day": {d: {"trades": c, "pnl": round(day_pnl.get(d, 0.0), 2)} for d, c in by_day.items()},
        "red_day_loss_streak": red_after_count,
    }


def _detect_findings(trades: list[dict], stats: dict[str, Any]) -> list[dict]:
    findings: list[dict] = []

    # 1. Revenge trading (loss then immediate larger/larger-volume trade)
    ordered = sorted(trades, key=_ts)
    revenge_chain: list[dict] = []
    straight_losses = 0
    larger_after_loss = 0
    for i, t in enumerate(ordered):
        ts = _ts(t)
        if not ts:
            continue
        prior = None
        for j in range(i - 1, -1, -1):
            if _f(ordered[j].get("pnl")) < 0 and _ts(ordered[j]) and 0 < (ts - _ts(ordered[j])) <= REVENGE_WINDOW_S:
                prior = ordered[j]
                break
            if _ts(ordered[j]) and (ts - _ts(ordered[j])) > REVENGE_WINDOW_S:
                break
        if prior is None:
            if _f(t.get("pnl")) < 0:
                straight_losses += 1
            else:
                straight_losses = 0
            continue
        # count consecutive losses before this revenge entry
        straight_losses = 0
        for j in range(i - 1, -1, -1):
            if _f(ordered[j].get("pnl")) < 0:
                straight_losses += 1
            else:
                break
        prior_risk = _f(prior.get("risk"))
        cur_risk = _f(t.get("risk"))
        if cur_risk and prior_risk and cur_risk > prior_risk:
            larger_after_loss += 1
        revenge_chain.append({"trade": t, "prior": prior, "prior_losses": straight_losses, "larger": larger_after_loss >= 0})

    refs = []
    for rc in revenge_chain:
        refs.append({"id": rc["trade"].get("id"), "symbol": rc["trade"].get("symbol"), "date": rc["trade"].get("date")})
    if stats["revenge_count"] >= REVENGE_MIN:
        findings.append(
            {
                "title": "Revenge trading detected",
                "severity": "high",
                "evidence": (
                    f"{stats['revenge_count']} trade(s) were opened within 30 minutes of a prior losing trade "
                    f"(larger size after loss in {larger_after_loss} case(s)). Revenge entries tend to be impulsive "
                    "and lower quality."
                ),
                "trades": refs,
            }
        )

    # 2. Early exits (winners cut at <1R)
    wins = [t for t in trades if _f(t.get("pnl")) > 0]
    early = [t for t in wins if 0 < _f(t.get("r_multiple")) < EARLY_EXIT_R_CAP]
    if wins and len(early) >= EARLY_EXIT_MIN and (len(early) / len(wins)) >= EARLY_EXIT_MIN_FRAC:
        findings.append(
            {
                "title": "Winners cut early",
                "severity": "medium",
                "evidence": (
                    f"{len(early)} of {len(wins)} winning trades were closed below +{EARLY_EXIT_R_CAP}R "
                    f"({len(early) / len(wins) * 100:.0f}% of winners). Trimming winners too early caps your "
                    "average winner and makes it hard to overcome losers."
                ),
                "trades": [
                    {"id": t.get("id"), "symbol": t.get("symbol"), "date": t.get("date"), "r": _f(t.get("r_multiple"))}
                    for t in early
                ],
            }
        )

    # 3. Overtrading (too many round-trips in a day)
    if stats["overtrade_days"]:
        findings.append(
            {
                "title": "Overtrading days",
                "severity": "medium",
                "evidence": (
                    f"{len(stats['overtrade_days'])} day(s) had more than {OVERTRADE_DAILY_CAP} round-trips: "
                    + ", ".join(stats["overtrade_days"])
                    + ". High trade counts often mean chasing / re-entering losers."
                ),
                "trades": [
                    {"id": t.get("id"), "symbol": t.get("symbol"), "date": t.get("date")}
                    for t in trades
                    if t.get("date") in stats["overtrade_days"]
                ],
            }
        )

    # 4. Worst-hour leak (win rate collapses in a specific hour)
    worst = stats.get("worst_hour")
    overall = stats.get("overall_win_rate")
    if worst and worst.get("n") >= HOUR_MIN_N and overall:
        gap = (overall - (worst.get("win_rate") or 0.0)) * 100
        if gap >= WORST_HOUR_DELTA_PP:
            hour_trades = [t for t in trades if datetime.fromtimestamp(_ts(t)).hour == worst["hour"]]
            findings.append(
                {
                    "title": f"Weak performance around {worst['hour']}:00",
                    "severity": "low",
                    "evidence": (
                        f"Win rate in the {worst['hour']}:00 hour is {(worst.get('win_rate') or 0) * 100:.0f}% "
                        f"vs {overall * 100:.0f}% overall (gap of {gap:.0f} pp across {worst['n']} trades). "
                        "Consider sizing down or stopping during this window."
                    ),
                    "trades": [
                        {"id": t.get("id"), "symbol": t.get("symbol"), "date": t.get("date")}
                        for t in hour_trades
                    ],
                }
            )

    # 5. Revenge after red days (losses compounding on consecutive losing days)
    if stats["red_day_loss_streak"] >= RED_DAY_MIN:
        findings.append(
            {
                "title": "Losses pile up after red days",
                "severity": "medium",
                "evidence": (
                    f"{stats['red_day_loss_streak']} consecutive losing day(s) followed another losing day. "
                    "Trading the day after a loss often chases the prior day's damage rather than taking fresh setups."
                ),
                "trades": [
                    {"id": t.get("id"), "symbol": t.get("symbol"), "date": t.get("date")}
                    for t in trades
                    if _f(t.get("pnl")) < 0
                ],
            }
        )

    return findings


# ---------------------------------------------------------------------------
# LLM coach note (fully resilient)
# ---------------------------------------------------------------------------

def _llm_coach_note(stats: dict[str, Any], findings: list[dict]) -> str | None:
    """Ask the live LLM to narrate the top findings in supportive language.

    Runs under a hard timeout and swallows every error. Returns None when the
    model is unavailable, so the caller falls back to rule-based output.
    """
    if not findings:
        return None

    top = sorted(findings, key=lambda f: {"high": 0, "medium": 1, "low": 2}.get(f.get("severity"), 3))[:3]
    digest = []
    for f in top:
        digest.append(f"- [{f.get('severity')}] {f.get('title')}: {f.get('evidence')}")
    digest_text = "\n".join(digest)

    system = (
        "You are a supportive trading coach for a solo trader. You help them "
        "notice behavioral leaks (impulsive revenge entries, cutting winners "
        "early, overtrading) without shaming them. You give plain, concrete, "
        "encouraging advice grounded ONLY in the evidence provided. Do not "
        "invent any numbers. Keep your reply to 2-3 short paragraphs, "
        "addressing the top 2-3 findings in a warm, actionable tone."
    )
    user = (
        "Here are the behavioral findings from my trading journal:\n\n"
        f"{digest_text}\n\n"
        f"(For context: {stats.get('n_trades', 0)} trades, "
        f"overall win rate {stats.get('overall_win_rate') or 0:.2f}, "
        f"avg R {stats.get('avg_r')}.)\n\n"
        "Please write a short coaching note (2-3 paragraphs) covering the top "
        "2-3 findings, with one concrete suggestion each. Reply with the note only."
    )

    cfg = _get_agent_config()
    client = make_client(cfg)
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]

    def _call():
        return client.chat(messages, tools=[])

    # Run under a hard timeout so a slow/hung provider can never block the
    # request. On timeout we abandon the worker (shutdown(wait=False)) rather
    # than waiting for it — the HTTP response falls back immediately and the
    # stray thread finishes on its own (bounded by the client's 240s cap).
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = pool.submit(_call)
    reply: Any = None
    try:
        reply = future.result(timeout=COACH_TIMEOUT_S)
    except Exception:  # noqa: BLE001  (timeout, network, LLM error, ...)
        return None
    finally:
        pool.shutdown(wait=False)
    if not isinstance(reply, dict):
        return None
    text = str(reply.get("report") or reply.get("content") or reply.get("raw") or "").strip()
    return text or None


_agent_config = None


def _get_agent_config():
    global _agent_config
    if _agent_config is None:
        from .agent.config import AgentConfig

        _agent_config = AgentConfig()
    return _agent_config


# ---------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------

def coach_report(trades: list[dict], notes: list[dict] | None = None, days: int = 30) -> dict:
    """Produce a coaching report from the trade journal history.

    trades: list of journal entries (keys include id, ts, date, symbol, side,
            entry, exit, qty, risk, pnl, r_multiple, setup, notes).
    notes:  optional list of free-text memo dicts (ignored by rule-based stats
            but accepted for forward-compatibility).
    days:   recent-window in days; trades older than this are excluded.

    Returns a JSON-safe dict: {stats, findings, coach_note, note, generated_at}.
    Never raises on empty/malformed input.
    """
    trades = _safe(trades)
    if days and days > 0:
        cutoff = time.time() - float(days) * 86400
        trades = [t for t in trades if not _ts(t) or _ts(t) >= cutoff]

    stats = _compute_stats(trades)
    findings = _detect_findings(trades, stats)

    result: dict[str, Any] = {
        "stats": stats,
        "findings": findings,
        "coach_note": None,
        "note": None,
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }

    # Live coaching note — fully resilient.
    if findings:
        try:
            result["coach_note"] = _llm_coach_note(stats, findings)
        except Exception:  # noqa: BLE001
            result["coach_note"] = None
        if not result["coach_note"]:
            result["note"] = "Live coaching model unavailable; showing rule-based report."
    else:
        result["note"] = "No behavioral leaks found in this window — nice discipline."

    return result
