"""Personal trade-journal behavior heuristics.

Deterministic, rule-based review of personal trading-behavior patterns from the
trade journal: revenge trading (a new trade opened right after a loss),
overtrading after a losing day, and cutting winners early (small-R exits).
This is a self-review aid, not regulatory or institutional surveillance.

No LLM is needed for the core metrics — every signal is a pure function of the
journal trades with concrete evidence rows (dates, symbols, R multiples).
Reuses the journal trade reader (agent.journal.trade_journal) and the
parse/normalization helpers from journal_coach. Never raises on empty/malformed
input.
"""

from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from typing import Any

from .journal_coach import _f, _safe

# Surveillance thresholds (deterministic defaults).
REVENGE_WINDOW_MIN = 60          # a new trade within 60 min of a loss = revenge proxy
OVERTRADE_DAILY_CAP = 5          # trades on a losing day at/above this = overtrading
OVERTRADE_MULTIPLE = 2.0         # ... or > 2x the trailing average trades/day
CUT_MIN_R = 0.30                 # winners closed below +0.30R = cut early


def _ts(t: dict) -> float:
    """Best-effort UTC timestamp for a trade: epoch ``ts`` if present, else a
    date-only value parsed at UTC midnight (local-time anchoring misattributes
    trades near the window boundary — D7). Returns 0.0 for unparseable input,
    which callers treat as outside any window."""
    ts = t.get("ts")
    if ts:
        try:
            v = float(ts)
            if v and v == v:
                return v
        except (TypeError, ValueError):
            pass
    d = str(t.get("date") or "")
    if not d:
        return 0.0
    try:
        return datetime.strptime(d, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return 0.0


def _pnl(t: dict) -> float | None:
    """Parsed trade PnL, or None when missing/unparseable — such trades count
    as neither a win nor a loss and don't feed day PnL sums (D14)."""
    raw = t.get("pnl")
    if raw is None or raw == "":
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v != v or not math.isfinite(v):
        return None
    return v


def _r_multiple(t: dict) -> float | None:
    """Parsed R multiple for the avg_r stat; None for missing, zero, non-finite
    or <= 0 values — a "nan" coerced to 0.0 must never pollute the average
    (D14)."""
    raw = t.get("r_multiple")
    if raw is None:
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if v != v or not math.isfinite(v) or v <= 0:
        return None
    return v


def _round(v: float | None, n: int = 2) -> float | None:
    if v is None:
        return None
    try:
        return round(float(v), n)
    except (TypeError, ValueError):
        return None


def _ref(t: dict) -> dict:
    """JSON-safe trade reference for evidence rows."""
    return {
        "id": t.get("id"),
        "symbol": t.get("symbol"),
        "date": t.get("date"),
        "side": t.get("side"),
        "pnl": _round(_f(t.get("pnl"))),
    }


def _compute_stats(trades: list[dict]) -> dict[str, Any]:
    n = len(trades)
    if not n:
        return {}
    pnls = [_pnl(t) for t in trades]
    wins = [t for t, p in zip(trades, pnls) if p is not None and p > 0]
    losses = [t for t, p in zip(trades, pnls) if p is not None and p < 0]
    rs = []
    for t in trades:
        r = _r_multiple(t)
        if r is not None:
            rs.append(r)
    avg_r = (sum(rs) / len(rs)) if rs else None

    by_day: dict[str, float] = {}
    for t in trades:
        d = str(t.get("date") or "")
        if d:
            p = _pnl(t)
            if p is not None:
                by_day[d] = by_day.get(d, 0.0) + p

    best_day = None
    worst_day = None
    if by_day:
        best = max(by_day, key=lambda d: by_day[d])
        worst = min(by_day, key=lambda d: by_day[d])
        best_day = {"date": best, "pnl": _round(by_day[best])}
        worst_day = {"date": worst, "pnl": _round(by_day[worst])}

    return {
        "trades": n,
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": _round(len(wins) / n, 4) if n else None,
        "avg_r": _round(avg_r),
        "best_day": best_day,
        "worst_day": worst_day,
    }


def _detect_revenge(trades: list[dict]) -> list[dict]:
    """New trade opened within REVENGE_WINDOW_MIN of a prior losing trade.

    Deterministic and linear: trades are sorted by (ts, id) so identical batch
    timestamps still flag (D15), and a consecutive-loss streak collapses onto
    its first loss (D12) — only the streak's first loss triggers, and each loss
    streak flags at most one subsequent trade (dedupe by trigger)."""
    ordered = sorted(trades, key=lambda t: (_ts(t), str(t.get("id") or "")))
    window_s = REVENGE_WINDOW_MIN * 60
    rows: list[dict] = []
    streak_ts: float | None = None
    streak_trade: dict | None = None
    for t in ordered:
        ts = _ts(t)
        if not ts:
            continue
        if streak_ts is not None and ts - streak_ts > window_s:
            # the candidate loss fell out of the window
            streak_ts = None
            streak_trade = None
        pnl = _pnl(t)
        if pnl is not None and pnl < 0:
            if streak_trade is None:
                # first loss of a streak becomes the trigger; later losses in
                # the same streak collapse into it
                streak_ts = ts
                streak_trade = t
            continue
        if streak_trade is not None and streak_ts is not None:
            rows.append(
                {
                    "trigger_trade": _ref(streak_trade),
                    "revenge_trade": _ref(t),
                    "minutes_after": _round((ts - streak_ts) / 60.0, 1),
                }
            )
            # dedupe by trigger: this loss streak has now flagged
            streak_ts = None
            streak_trade = None
    return rows


def _detect_overtrading(trades: list[dict]) -> list[dict]:
    """Losing days whose trade count exceeds the cap or the trailing baseline.
    The baseline is averaged over the days STRICTLY BEFORE the evaluated day,
    so a heavy losing day can't dilute its own baseline (D13)."""
    count_by_day: dict[str, int] = {}
    pnl_by_day: dict[str, float] = {}
    for t in trades:
        d = str(t.get("date") or "")
        if not d:
            continue
        count_by_day[d] = count_by_day.get(d, 0) + 1
        p = _pnl(t)
        if p is not None:
            pnl_by_day[d] = pnl_by_day.get(d, 0.0) + p

    if not count_by_day:
        return []

    days = sorted(count_by_day)
    rows: list[dict] = []
    for i, d in enumerate(days):
        count = count_by_day[d]
        pnl = pnl_by_day.get(d, 0.0)
        if pnl >= 0:
            continue
        prev = [count_by_day[pd] for pd in days[:i]]
        baseline = (sum(prev) / len(prev)) if prev else 0.0
        reasons: list[str] = []
        if count >= OVERTRADE_DAILY_CAP:
            reasons.append(f"{count} trades on a losing day (cap {OVERTRADE_DAILY_CAP})")
        if baseline > 0 and count > OVERTRADE_MULTIPLE * baseline:
            reasons.append(f"{count / baseline:.1f}x the {baseline:.1f}-trade/day baseline")
        if not reasons:
            continue
        rows.append(
            {
                "date": d,
                "trades": count,
                "pnl": _round(pnl),
                "baseline": _round(baseline),
                "flag": "; ".join(reasons),
            }
        )
    return rows


def _r_of(t: dict) -> float | None:
    """Best-effort R multiple for a trade (r_multiple, else pnl/risk)."""
    r = _f(t.get("r_multiple"))
    if r and r == r and r != 0:
        return r
    risk = _f(t.get("risk"))
    pnl = _f(t.get("pnl"))
    if risk and risk > 0:
        return pnl / risk
    return None


def _detect_cutting_winners(trades: list[dict]) -> list[dict]:
    """Winners closed at 0 < R < CUT_MIN_R (small-R exits, cut before target)."""
    rows: list[dict] = []
    for t in trades:
        pnl = _f(t.get("pnl"))
        if pnl <= 0:
            continue
        r = _r_of(t)
        if r is None or not (0 < r < CUT_MIN_R):
            continue
        rows.append(
            {
                "symbol": t.get("symbol"),
                "date": t.get("date"),
                "entry": _round(_f(t.get("entry")), 4),
                "exit": _round(_f(t.get("exit")), 4),
                "r_multiple": _round(r, 3),
                "flag": f"closed at +{r:.2f}R — below the {CUT_MIN_R:.2f}R cutting-winners threshold",
            }
        )
    return rows


def _summary(days: int, stats: dict[str, Any], revenge: list, overtrading: list, cutting: list) -> str:
    if not stats:
        return "No trades in window."
    parts: list[str] = []
    if revenge:
        parts.append(f"{len(revenge)} revenge trade(s)")
    if overtrading:
        parts.append(f"{len(overtrading)} overtrading day(s)")
    if cutting:
        parts.append(f"{len(cutting)} winner(s) cut early")
    if parts:
        return f"Behavioral surveillance over the last {days} days flagged: " + ", ".join(parts) + "."
    return "Behavioral surveillance over the last {days} days found no behavioral leaks — nice discipline.".format(
        days=days
    )


def surveillance_report(days: int = 30, paper: bool | None = None, trades: list[dict] | None = None) -> dict:
    """Produce a deterministic behavioral-surveillance report.

    trades: optional list of journal trade dicts (keys: id, ts, date, symbol,
            side, entry, exit, qty, risk, pnl, r_multiple, ...). When omitted,
            reads them from the trade journal (agent.journal.trade_journal).
    days:   recent-window in days; trades older than this are excluded.
    paper:  accepted for endpoint symmetry (the journal is real trades).

    Returns a JSON-safe dict: {generated_at, window_days, stats, signals,
    summary, note}. Never raises on empty/malformed input.
    """
    if trades is None:
        try:
            from .agent.journal import trade_journal

            trades = trade_journal().list() or []
        except Exception:  # noqa: BLE001
            trades = []

    trades = _safe(trades)
    if days and days > 0:
        cutoff = time.time() - float(days) * 86400
        # compute ts once per trade; unparseable (0.0) trades are OUTSIDE the
        # window — they must not leak in next to legitimately-dated ones (D7)
        kept = []
        for t in trades:
            ts = _ts(t)
            if ts and ts >= cutoff:
                kept.append(t)
        trades = kept

    stats = _compute_stats(trades)
    signals: dict[str, list[dict]] = {
        "revenge": _detect_revenge(trades),
        "overtrading": _detect_overtrading(trades),
        "cutting_winners": _detect_cutting_winners(trades),
    }

    result: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window_days": days,
        "stats": stats,
        "signals": signals,
        "summary": _summary(days, stats, signals["revenge"], signals["overtrading"], signals["cutting_winners"]),
    }
    if not stats:
        result["note"] = "No trades in window."
    return result