"""The allocation stance: the 70 → 90% core dial, decided by evidence (review #2 Q2-7).

Your philosophy is "70% core, often 90%". A fixed target cannot express that; a stance can. Three
labelled stances set the core target, the satellite/speculative ceilings and a risk multiplier:

| stance | core | satellite | speculative | risk |
|---|---|---|---|---|
| offense | 70% | 20% | 10% | 1.0× |
| neutral | 80% | 15% | 5% | 0.75× |
| defense | 90% | 8% | 2% | 0.5× |

Rules:

* **defense** when the regime is risk-off, the book is in a drawdown, the opportunity set is thin,
  or the active sleeve has trailed core for six months;
* **offense** when the regime is risk-on, there is no drawdown and there are candidates;
* **neutral** otherwise.
* **Hysteresis**: a new stance needs three consecutive sessions of agreement, so the dial does not
  flip on one print.

The stance scales the **risk budget**, not just the label: a defense stance halves risk per trade
and mutes speculative ideas. That is the difference between saying "be careful" and being careful.
"""

from __future__ import annotations

import json
import logging
import time

log = logging.getLogger("axiom.portfolio.stance")

STANCES: dict[str, dict] = {
    "offense": {"core": 0.70, "satellite": 0.20, "speculative": 0.10, "risk_multiplier": 1.0},
    # Neutral is the default and must not silently rescale the policy's stated risk budget, so
    # its multiplier is 1.0; only Defense halves risk.
    "neutral": {"core": 0.80, "satellite": 0.15, "speculative": 0.05, "risk_multiplier": 1.0},
    "defense": {"core": 0.90, "satellite": 0.08, "speculative": 0.02, "risk_multiplier": 0.5},
}
CONFIRM_SESSIONS = 3


def _conn():
    from ..core import db

    return db.connect_ready()


def _state(owner: str = "") -> dict:
    with _conn() as conn:
        row = conn.execute(
            "SELECT stance, streak, updated_at, doc FROM stance_state WHERE owner_user = :owner",
            {"owner": owner or ""},
        ).fetchone()
    if row is None:
        return {"stance": "neutral", "streak": 0, "pending": "", "updated_at": 0.0}
    try:
        doc = json.loads(row["doc"] or "{}")
    except Exception:  # noqa: BLE001
        doc = {}
    return {
        "stance": row["stance"],
        "streak": int(row["streak"] or 0),
        "pending": str(doc.get("pending") or ""),
        "updated_at": row["updated_at"],
    }


def _save(owner: str, stance: str, streak: int, pending: str = "") -> None:
    with _conn() as conn:
        conn.execute(
            "INSERT INTO stance_state (owner_user, stance, streak, updated_at, doc) "
            "VALUES (:o, :s, :n, :at, :doc) "
            "ON CONFLICT(owner_user) DO UPDATE SET stance = :s, streak = :n, updated_at = :at, doc = :doc",
            {
                "o": owner or "",
                "s": stance,
                "n": int(streak),
                "at": time.time(),
                "doc": json.dumps({"pending": pending}, sort_keys=True),
            },
        )


def propose(
    *,
    regime: str = "unknown",
    drawdown_pct: float | None = None,
    opportunity_count: int = 0,
    active_vs_core_6m: float | None = None,
) -> tuple[str, list[str]]:
    """The stance the evidence points at today, with the reasons."""
    reasons: list[str] = []
    score = 0  # >0 offense, <0 defense
    reg = str(regime or "unknown").lower()
    if reg == "risk_on":
        score += 1
        reasons.append("index above its 200-day (risk-on)")
    elif reg == "risk_off":
        score -= 2
        reasons.append("index below its 200-day (risk-off)")
    elif reg == "volatile":
        score -= 1
        reasons.append("VIX is elevated (volatile)")
    if drawdown_pct is not None:
        dd = abs(float(drawdown_pct))
        if dd >= 6:
            score -= 2
            reasons.append(f"book is {dd:.1f}% below its peak")
        elif dd >= 3:
            score -= 1
            reasons.append(f"book is {dd:.1f}% below its peak")
    if opportunity_count >= 5:
        score += 1
        reasons.append(f"{opportunity_count} candidates clear the bar")
    elif opportunity_count == 0:
        score -= 1
        reasons.append("no candidate clears the bar today")
    if active_vs_core_6m is not None and active_vs_core_6m < 0:
        score -= 1
        reasons.append(f"the active sleeve trails core by {abs(active_vs_core_6m):.1f}pp over six months")
    if score >= 2:
        return "offense", reasons or ["risk-on with opportunities"]
    if score <= -2:
        return "defense", reasons or ["risk-off"]
    return "neutral", reasons or ["mixed evidence"]


def evaluate(
    *,
    owner: str = "",
    regime: str = "unknown",
    drawdown_pct: float | None = None,
    opportunity_count: int = 0,
    active_vs_core_6m: float | None = None,
    advance: bool = True,
) -> dict:
    """Compute today's stance, applying the three-session confirmation.

    ``advance=False`` answers "what would today say" without touching the streak (used by tests
    and by the allocation endpoint, which must be read-only).
    """
    candidate, reasons = propose(
        regime=regime,
        drawdown_pct=drawdown_pct,
        opportunity_count=opportunity_count,
        active_vs_core_6m=active_vs_core_6m,
    )
    current = _state(owner)
    stance = current["stance"]
    streak = current["streak"]
    pending = current["pending"]
    changed = False
    if advance:
        if candidate == stance:
            streak = 0
            pending = ""
        else:
            streak = streak + 1 if candidate == pending else 1
            pending = candidate
            if streak >= CONFIRM_SESSIONS:
                stance = candidate
                streak = 0
                pending = ""
                changed = True
        _save(owner, stance, streak, pending)
    return {
        "stance": stance,
        "proposed": candidate,
        "streak": streak,
        "changed": changed,
        "needs": CONFIRM_SESSIONS,
        "reasons": reasons,
        "targets": STANCES.get(stance, STANCES["neutral"]),
        "risk_multiplier": STANCES.get(stance, STANCES["neutral"])["risk_multiplier"],
        "note": "the stance scales the risk budget and the bucket targets; it never forces a trade",
    }


def current(owner: str = "") -> dict:
    """The stored stance without advancing it (read-only, safe for a page load)."""
    st = _state(owner)
    label = st["stance"] if st["stance"] in STANCES else "neutral"
    return {
        "stance": label,
        "streak": st["streak"],
        "pending": st.get("pending", ""),
        "targets": STANCES[label],
        "risk_multiplier": STANCES[label]["risk_multiplier"],
    }


def current_multiplier(owner: str = "") -> float:
    return float(current(owner).get("risk_multiplier") or 1.0)


def apply_to_policy(policy: dict, owner: str = "") -> dict:
    """A copy of the policy whose bucket targets/maxima follow the stance.

    The bands in the policy are the *defaults*; the stance is today's expression of them. Sizing
    and the bucket-band check both read the patched copy, so "Defense" is enforced, not suggested.
    """
    from .policy import normalize

    pol = normalize(policy)
    st = current(owner)
    targets = st.get("targets") or STANCES["neutral"]
    pol["buckets"]["core"]["target"] = targets["core"]
    pol["buckets"]["core"]["min"] = min(float(pol["buckets"]["core"].get("min", 0.0)), targets["core"])
    pol["buckets"]["satellite"]["max"] = targets["satellite"]
    pol["buckets"]["speculative"]["max"] = targets["speculative"]
    pol["_stance"] = {"stance": st["stance"], "risk_multiplier": st["risk_multiplier"]}
    return pol


def describe(result: dict) -> str:
    """One-line stance block for the desk brief."""
    targets = result.get("targets") or STANCES["neutral"]
    return (
        "Stance: {s} (proposed {p}, {k}/{n} sessions) — core target {c:.0%}, satellite <= {sa:.0%}, "
        "speculative <= {sp:.0%}, risk x{m:g}. {why}".format(
            s=result.get("stance"),
            p=result.get("proposed"),
            k=result.get("streak"),
            n=result.get("needs"),
            c=targets["core"],
            sa=targets["satellite"],
            sp=targets["speculative"],
            m=result.get("risk_multiplier", 1.0),
            why=("; ".join(result.get("reasons") or []))[:220],
        )
    )
