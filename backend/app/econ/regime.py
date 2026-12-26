"""Regime layer: Axiom's existing GaussianHMM, given economic meaning.

The spec (§2.3) asks for a hidden Markov model over four regimes with *endogenous*
transition probabilities. Axiom already has a working HMM in ``app/engine/regimes.py``
(Baum-Welch + Viterbi, numpy-only). Writing a second one would mean two models
disagreeing about what regime the market is in, which is worse than either alone.

So this module does the two things Axiom's HMM does *not* do:

**1. Gives the latent states economic names.** The HMM emits integers 0..k-1 with no
meaning attached — it will happily label a state "0" whether it is a boom or a crash. A
state is classified by its own statistics: a state with high mean return and low
volatility is GOLDILOCKS; positive returns with high/rising volatility is OVERHEATING;
negative returns with high volatility is LIQUIDITY_CRISIS; the rest, where price action
is poor while inflation pressure is high, is STAGFLATION. The mapping is derived from
the fitted means and covariances, never hand-assigned to a state index, because the
indices are arbitrary and change with the random seed.

**2. Makes the transitions endogenous.** The prior matrix in ``params`` is a baseline;
the actual transition is modulated by observable stress — an inverted curve, a widening
HY spread, a deeply negative Taylor gap. That is what lets the model say "this regime is
normally persistent, but *today* the exit probability is elevated", which is the useful
statement. A fixed matrix cannot.

**Volatility scaling is the output that matters most downstream**: the multiplier is what
makes Monte Carlo paths fan out in a crisis and stay tight in a boom, so the tail an
agent is shown is regime-conditional rather than unconditional.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np

from ..engine.regimes import GaussianHMM
from .params import REGIME_TRANSITION_PRIOR, REGIME_VOL_MULTIPLIER, REGIMES

#: Feature layout used to fit the HMM. Two features is deliberate: return and realized
#: volatility are the two dimensions that separate the four regimes, and adding more
#: (skew, correlation) makes the fit unstable on the sample sizes Axiom holds.
FEATURE_NAMES = ("return", "volatility")


def fit_regime_model(
    returns: np.ndarray,
    *,
    n_states: int = 4,
    seed: int = 0,
    n_iter: int = 60,
) -> dict[str, Any]:
    """Fit the HMM on (return, realized vol) and label its states economically.

    Returns a dict with the fitted model, the per-state statistics, and the
    state-index -> economic-regime mapping. Never raises on insufficient data: a
    simulator that cannot be constructed is worse than one running on a weak prior, so
    a short sample falls back to the prior transition matrix with a note.
    """
    r = np.asarray(returns, dtype=float).ravel()
    r = r[np.isfinite(r)]
    if r.size < 60:
        return {
            "fitted": False,
            "reason": f"need >=60 observations for a 4-state fit, got {r.size}",
            "transition": REGIME_TRANSITION_PRIOR.copy(),
            "state_to_regime": {i: REGIMES[i] for i in range(len(REGIMES))},
            "state_stats": {},
            "vol_multipliers": dict(REGIME_VOL_MULTIPLIER),
        }

    vol = _realized_vol(r, window=21)
    mask = np.isfinite(vol)
    features = np.column_stack([r[mask], vol[mask]])
    if features.shape[0] < 60:
        features = np.column_stack([r[21:], _realized_vol(r, window=5)[21:]])

    model = GaussianHMM(n_states=n_states, n_iter=n_iter, seed=seed)
    try:
        model.fit(features)
        states = model.predict(features)
    except Exception as exc:  # noqa: BLE001 - a failed fit must not break the sim
        return {
            "fitted": False,
            "reason": f"HMM fit failed: {exc}",
            "transition": REGIME_TRANSITION_PRIOR.copy(),
            "state_to_regime": {i: REGIMES[i] for i in range(len(REGIMES))},
            "state_stats": {},
            "vol_multipliers": dict(REGIME_VOL_MULTIPLIER),
        }

    stats: dict[int, dict[str, float]] = {}
    for s in range(n_states):
        sel = features[states == s]
        if sel.size == 0:
            stats[s] = {"mean_return": 0.0, "mean_vol": float(np.nanmedian(vol)), "share": 0.0}
            continue
        stats[s] = {
            "mean_return": float(sel[:, 0].mean()),
            "mean_vol": float(sel[:, 1].mean()),
            "share": float(sel.shape[0] / features.shape[0]),
        }

    state_to_regime = assign_regimes(stats)
    return {
        "fitted": True,
        "reason": "",
        "transition": model.transition_matrix(),
        "state_to_regime": state_to_regime,
        "state_stats": stats,
        "vol_multipliers": _vol_multipliers_from_stats(stats, state_to_regime),
    }


def _realized_vol(returns: np.ndarray, window: int = 21) -> np.ndarray:
    """Rolling standard deviation, aligned to the END of each window."""
    out = np.full(returns.shape, np.nan)
    for i in range(window, returns.shape[0] + 1):
        out[i - 1] = float(np.std(returns[i - window : i]))
    return out


def assign_regimes(stats: dict[int, dict[str, float]]) -> dict[int, str]:
    """Map latent states onto the four economic regimes from their statistics.

    The assignment is by **rank**, never by state index — the EM fit's labelling of
    states is arbitrary and seed-dependent, so index 0 means nothing. It is also not
    assigned by the *sign* of the mean return, which was the first attempt and produced
    a state labelled OVERHEATING with a mean return of -0.4%: a sample with no genuinely
    bullish state has no positive-return state to find, and a sign test then fails
    silently and labels a losing regime as an overheating boom.

    The rules, in order:

      1. **GOLDILOCKS** — best risk-adjusted: highest ``mean_return - 0.6*vol``.
      2. **LIQUIDITY_CRISIS** — highest volatility of the remainder. Volatility is the
         defining property of a crisis, and it is robust to the sample's drift.
      3. **OVERHEATING** — highest return of what is left. Late-cycle is the
         *best-performing* of the non-benign states.
      4. **STAGFLATION** — whatever remains, which is by construction the
         worst-return / middling-volatility state.

    Every regime receives exactly one state, so downstream code never needs a
    "missing state" branch.
    """
    if not stats:
        return {i: REGIMES[i] for i in range(len(REGIMES))}

    scores = {s: st["mean_return"] - 0.6 * st["mean_vol"] for s, st in stats.items()}
    mapping: dict[int, str] = {}

    ordered = sorted(scores, key=lambda s: scores[s], reverse=True)
    mapping[ordered[0]] = "GOLDILOCKS"
    remaining = ordered[1:]

    if remaining:
        crisis = max(remaining, key=lambda s: stats[s]["mean_vol"])
        mapping[crisis] = "LIQUIDITY_CRISIS"
        remaining = [s for s in remaining if s != crisis]

    if remaining:
        hot = max(remaining, key=lambda s: stats[s]["mean_return"])
        mapping[hot] = "OVERHEATING"
        remaining = [s for s in remaining if s != hot]

    for s in remaining:
        mapping[s] = "STAGFLATION"

    # With more states than regimes, collapse the extras onto the least-bad label; with
    # fewer, fill the gaps so the mapping always covers every regime.
    for i, reg in enumerate(REGIMES):
        if reg not in mapping.values():
            spare = [s for s in stats if s not in mapping]
            if spare:
                mapping[spare[0]] = reg
    return mapping


def _vol_multipliers_from_stats(
    stats: dict[int, dict[str, float]], mapping: dict[int, str]
) -> dict[str, float]:
    """Scale each regime's dispersion by its *fitted* volatility rather than a constant.

    The constants in ``params`` are the fallback when no fit exists. When a fit does
    exist, using the sample's own volatility ratios means the Monte Carlo fan width
    reflects the instrument actually being modelled instead of a textbook number.
    """
    vols = [st["mean_vol"] for st in stats.values() if st["mean_vol"] > 0]
    if not vols:
        return dict(REGIME_VOL_MULTIPLIER)
    baseline = float(np.median(vols)) or 1.0
    out: dict[str, float] = {}
    for s, reg in mapping.items():
        ratio = stats[s]["mean_vol"] / baseline if baseline else 1.0
        out[reg] = float(np.clip(ratio, 0.35, 4.0))
    for reg in REGIMES:
        out.setdefault(reg, REGIME_VOL_MULTIPLIER.get(reg, 1.0))
    return out


# --------------------------------------------------------------------------- #
# Endogenous transitions
# --------------------------------------------------------------------------- #


def stress_transition_matrix(
    base: np.ndarray,
    *,
    spread_10y_2y: float,
    hy_spread_bps: float,
    hy_spread_baseline_bps: float,
    implied_rate_gap: float,
    liquidity_index: float,
) -> tuple[np.ndarray, dict[str, float]]:
    """Tilt the prior transition matrix by observable stress.

    Four channels, each with an economic reading:

      * **Curve inversion** — the deepest and most reliable recession predictor there is,
        so it raises the probability of leaving GOLDILOCKS/OVERHEATING.
      * **HY spread widening vs its baseline** — credit is the transmission mechanism;
        widening spreads mean the crisis state is getting closer.
      * **A deeply negative implied-rate gap** — policy is far below neutral with no room,
        which is the ZLB trap: it makes LIQUIDITY_CRISIS sticky.
      * **Liquidity index** — funding stress amplifies all of the above.

    Returns ``(matrix, diagnostics)`` and never mutates the input. The result is always a
    valid stochastic matrix: rows are renormalised and clipped so no state can become
    absorbing or unreachable.
    """
    A = np.array(base, dtype=float, copy=True)
    k = A.shape[0]
    if k != len(REGIMES):
        raise ValueError(f"expected a {len(REGIMES)}x{len(REGIMES)} matrix, got {A.shape}")

    inversion = max(-float(spread_10y_2y), 0.0) / 2.0            # 0 at flat, 1 at -2pp
    # Scale so that only a genuine blow-out registers. The first build divided by the
    # baseline (380), so a routine drift to 420bp produced a credit component of 1.0 and
    # tipped the regime model into a permanent false crisis. What matters for regime risk
    # is the widening BEYOND roughly 600bp, which is where the market is actually pricing
    # widespread default.
    credit = max((float(hy_spread_bps) - 600.0) / 600.0, 0.0)
    zlb_gap = max(-float(implied_rate_gap), 0.0) / 5.0
    liquidity = max(float(liquidity_index) - 1.0, 0.0)

    stress = float(np.clip(0.55 * inversion + 0.85 * min(credit, 2.0) + 0.35 * min(zlb_gap, 1.0)
                           + 0.40 * min(liquidity, 3.0), 0.0, 2.5))

    gi, oi, si, ci = (REGIMES.index(r) for r in REGIMES)
    # Stress drains the benign states and fills the crisis state.
    A[gi, gi] -= 0.12 * inversion + 0.10 * credit
    A[oi, oi] -= 0.14 * inversion + 0.12 * credit
    A[si, si] -= 0.05 * credit + 0.04 * liquidity
    A[ci, ci] += 0.10 * credit + 0.06 * min(zlb_gap, 1.0)   # crises are sticky

    for src in (gi, oi, si):
        A[src, ci] += 0.10 * stress / 2.5
    A[gi, si] += 0.02 * credit
    A[oi, si] += 0.03 * inversion + 0.02 * liquidity

    A = np.clip(A, 1e-4, 1.0)
    A = A / A.sum(axis=1, keepdims=True)
    return A, {
        "stress": stress,
        "inversion_component": float(inversion),
        "credit_component": float(credit),
        "zlb_component": float(zlb_gap),
        "liquidity_component": float(liquidity),
    }


def blend_regime_probabilities(
    prior_regime: str,
    transition: np.ndarray,
    confidence: float,
) -> dict[str, float]:
    """One-step-ahead regime distribution: the transition row, nerved up by confidence.

    The transition matrix already encodes what usually follows each regime, so the new
    distribution is that row, sharpened toward the incumbent when the current
    classification is confident and left alone when it is not.

    An earlier version blended toward *uniform* instead, scaled by the current
    confidence. That is a feedback loop with no fixed point short of 0.25 everywhere:
    low confidence flattened the distribution, flattening made the next confidence
    lower, and over 500 calm days the model went from 0.85 to 0.38 confident about a
    world in which nothing had happened. Blending toward the prior *regime* instead
    converges on the transition row's stationary behaviour and keeps confidence
    meaningful.
    """
    idx = REGIMES.index(prior_regime)
    probs = np.array(transition[idx], dtype=float)
    # Sharpen toward the incumbent in proportion to how sure we are.
    sharpen = float(np.clip(confidence, 0.0, 1.0)) * 0.55
    prior = np.zeros(len(REGIMES))
    prior[idx] = 1.0
    probs = (1.0 - sharpen) * probs + sharpen * prior
    probs = np.clip(probs, 0.0, 1.0)
    total = probs.sum() or 1.0
    probs = probs / total
    return {reg: float(p) for reg, p in zip(REGIMES, probs)}


#: How much more probable a challenger must be before the regime label actually changes.
#:
#: Without hysteresis the label flips on the merest probability wobble, and because the
#: regime drives risk appetite and volatility, the flapping feeds straight back into the
#: simulation: the first build oscillated GOLDILOCKS/CRISIS repeatedly in the first thirty
#: days of a calm path. A real regime is a persistent state, so the bar to leave one is
#: deliberately higher than the bar to stay.
REGIME_SWITCH_MARGIN: float = 0.06


def next_regime(
    current: str,
    probs: dict[str, float],
    *,
    margin: float = REGIME_SWITCH_MARGIN,
) -> str:
    """The regime label for the next step, with hysteresis.

    Stays on ``current`` unless a challenger beats it by ``margin``. This is what makes
    the regime a *state* rather than a daily argmax of a noisy vector.
    """
    challenger = max(probs, key=lambda k: probs[k])
    if challenger == current:
        return current
    if probs.get(challenger, 0.0) - probs.get(current, 0.0) >= margin:
        return challenger
    return current


def regime_risk_appetite(regime: str) -> float:
    """Daily price drift attributable to risk appetite alone, in fraction (%/100).

    Positive in GOLDILOCKS (multiple expansion beyond fundamentals), negative in a
    crisis (indiscriminate de-risking). This is the term that makes prices overshoot fair
    value in both directions, which is why valuation gaps exist at all.
    """
    return {
        "GOLDILOCKS": 0.0004,
        "OVERHEATING": 0.0001,
        "STAGFLATION": -0.0005,
        "LIQUIDITY_CRISIS": -0.0022,
    }.get(regime, 0.0)


def regime_volatility(regime: str, multipliers: dict[str, float], base_vol: float) -> float:
    """Regime-conditional daily volatility in percent."""
    mult = float(multipliers.get(regime, REGIME_VOL_MULTIPLIER.get(regime, 1.0)))
    return float(max(base_vol * mult, 1e-4))


def classify_from_macro(
    *,
    output_gap: float,
    cpi_core_yoy: float,
    vix: float,
    hy_spread_bps: float,
    liquidity_index: float,
) -> str:
    """Classify a regime from macro state alone, for when no return history exists.

    Used by ``calibrate.py`` to seed a snapshot before any HMM fit is possible.

    The ordering and thresholds both matter, and the first version got them wrong in a
    way that mattered: it classified a *recession* (VIX 30, gap -3%) as
    LIQUIDITY_CRISIS, which then persisted for 148 of 250 days in a simulation that was
    otherwise calm. A liquidity crisis needs genuine systemic stress — funding markets
    seizing, credit gapping — not merely weak growth. So:

      1. Crisis requires high volatility **and** a credit blow-out **or** acute funding
         stress. VIX alone does not make a crisis.
      2. Stagflation is the worst combination in the taxonomy: a negative gap with
         above-target inflation.
      3. A negative gap with *contained* inflation is a demand recession, which this
         taxonomy has no separate label for and which is closest to STAGFLATION in its
         market consequences for a long-only book (poor growth, no policy offset).
    """
    crisis = vix > 35.0 and (hy_spread_bps > 700.0 or liquidity_index > 1.9)
    if crisis:
        return "LIQUIDITY_CRISIS"
    if output_gap < -0.5 and cpi_core_yoy > 3.0:
        return "STAGFLATION"
    if output_gap > 0.5 and cpi_core_yoy > 2.75:
        return "OVERHEATING"
    if output_gap < -1.5:
        return "STAGFLATION"
    return "GOLDILOCKS"


def confidence_from_margin(probabilities: dict[str, float]) -> float:
    """How decisive a distribution is: top probability minus the runner-up.

    A more honest confidence measure than the top probability alone, which reads 0.6 as
    confident even when second place is 0.4.
    """
    vals = sorted((float(v) for v in probabilities.values()), reverse=True)
    if not vals:
        return 0.0
    top = vals[0]
    second = vals[1] if len(vals) > 1 else 0.0
    return float(np.clip(0.5 * top + 0.5 * (top - second), 0.0, 1.0))


def kl_divergence(p: dict[str, float], q: dict[str, float], *, eps: float = 1e-9) -> float:
    """KL(p || q) over regimes — the "regime drift" statistic the spec §6.1 asks for.

    Nats, not bits, and clipped at the low end so a zero-probability regime does not
    produce an infinity that then reaches a prompt.
    """
    total = 0.0
    for reg in REGIMES:
        pi = max(float(p.get(reg, 0.0)), eps)
        qi = max(float(q.get(reg, 0.0)), eps)
        total += pi * math.log(pi / qi)
    return float(max(total, 0.0))


__all__ = [
    "FEATURE_NAMES",
    "assign_regimes",
    "blend_regime_probabilities",
    "classify_from_macro",
    "confidence_from_margin",
    "fit_regime_model",
    "kl_divergence",
    "regime_risk_appetite",
    "regime_volatility",
    "stress_transition_matrix",
]
