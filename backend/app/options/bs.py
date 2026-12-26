"""Black-Scholes pricer, greeks and implied-vol solver (feature #38).

Dependency-free (uses math.erf for the normal CDF). All prices are per-share.

Conventions:
  S      underlying spot price
  K      strike
  T      time to expiry in YEARS (fractional)
  r      continuously-compounded risk-free rate (annual, e.g. 0.05)
  sigma  annualized volatility (e.g. 0.25)
  kind   "call" | "put"

Greeks returned on standard market scales:
  delta  per $1 underlying move
  gamma  per $1 underlying move (change in delta)
  theta  per calendar DAY (annual theta / 365)
  vega   per 1 vol-point (0.01) change in sigma
  rho    per 1 rate-point (0.01) change in r
"""

from __future__ import annotations

import math
from typing import Any

_SQRT_2PI = math.sqrt(2.0 * math.pi)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / _SQRT_2PI


def _d1_d2(S: float, K: float, T: float, r: float, sigma: float, q: float = 0.0) -> tuple[float, float]:
    vol_t = sigma * math.sqrt(T)
    if vol_t <= 0:
        return 0.0, 0.0
    d1 = (math.log(S / K) + (r - q + 0.5 * sigma * sigma) * T) / vol_t
    return d1, d1 - vol_t


def intrinsic(S: float, K: float, kind: str) -> float:
    """Payoff at expiry (no time value)."""
    if kind == "call":
        return max(S - K, 0.0)
    return max(K - S, 0.0)


def bs_price(
    S: float, K: float, T: float, r: float, sigma: float, kind: str = "call", q: float = 0.0
) -> float:
    """European Black-Scholes price. Falls back to intrinsic at/after expiry.

    ``q`` is the continuous dividend yield (default 0, the old behaviour).
    """
    if T <= 0 or sigma <= 0:
        return intrinsic(S, K, kind)
    d1, d2 = _d1_d2(S, K, T, r, sigma, q)
    disc_r = math.exp(-r * T)
    disc_q = math.exp(-q * T)
    if kind == "call":
        return S * disc_q * _norm_cdf(d1) - K * disc_r * _norm_cdf(d2)
    return K * disc_r * _norm_cdf(-d2) - S * disc_q * _norm_cdf(-d1)


def bs_greeks(
    S: float, K: float, T: float, r: float, sigma: float, kind: str = "call", q: float = 0.0
) -> dict[str, float]:
    """Price + greeks on market scales (theta/day, vega & rho per point)."""
    price = bs_price(S, K, T, r, sigma, kind, q)
    if T <= 0 or sigma <= 0:
        delta = 1.0 if (kind == "call" and S > K) else (-1.0 if (kind == "put" and S < K) else 0.0)
        return {"price": price, "delta": delta, "gamma": 0.0, "theta": 0.0, "vega": 0.0, "rho": 0.0}

    d1, d2 = _d1_d2(S, K, T, r, sigma, q)
    disc_r = math.exp(-r * T)
    disc_q = math.exp(-q * T)
    pdf_d1 = _norm_pdf(d1)
    sqrt_t = math.sqrt(T)

    if kind == "call":
        delta = disc_q * _norm_cdf(d1)
        theta_annual = (
            -S * disc_q * pdf_d1 * sigma / (2 * sqrt_t)
            - r * K * disc_r * _norm_cdf(d2)
            + q * S * disc_q * _norm_cdf(d1)
        )
        rho = K * T * disc_r * _norm_cdf(d2)
    else:
        delta = disc_q * (_norm_cdf(d1) - 1.0)
        theta_annual = (
            -S * disc_q * pdf_d1 * sigma / (2 * sqrt_t)
            + r * K * disc_r * _norm_cdf(-d2)
            - q * S * disc_q * _norm_cdf(-d1)
        )
        rho = -K * T * disc_r * _norm_cdf(-d2)

    gamma = disc_q * pdf_d1 / (S * sigma * sqrt_t)
    vega = S * disc_q * pdf_d1 * sqrt_t

    return {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "theta": theta_annual / 365.0,  # per calendar day
        "vega": vega / 100.0,           # per 1 vol point
        "rho": rho / 100.0,             # per 1 rate point
    }


def implied_vol(
    price: float,
    S: float,
    K: float,
    T: float,
    r: float,
    kind: str = "call",
    lo: float = 1e-4,
    hi: float = 5.0,
    tol: float = 1e-6,
    max_iter: int = 100,
    q: float = 0.0,
) -> float | None:
    """Solve for sigma via bisection. Returns None if the price is outside the
    no-arbitrage band (e.g. below intrinsic or above the forward bound)."""
    if T <= 0 or price <= 0:
        return None
    disc_r = math.exp(-r * T)
    disc_q = math.exp(-q * T)
    if kind == "call":
        lower = max(S * disc_q - K * disc_r, 0.0)
        upper = S * disc_q
    else:
        lower = max(K * disc_r - S * disc_q, 0.0)
        upper = K * disc_r
    if price < lower - 1e-9:
        return None
    if price > upper + 1e-9:
        return None

    f_lo = bs_price(S, K, T, r, lo, kind, q) - price
    f_hi = bs_price(S, K, T, r, hi, kind, q) - price
    if f_lo * f_hi > 0:
        return None
    for _ in range(max_iter):
        mid = 0.5 * (lo + hi)
        f_mid = bs_price(S, K, T, r, mid, kind, q) - price
        if abs(f_mid) < tol or (hi - lo) < tol:
            return mid
        if f_lo * f_mid <= 0:
            hi = mid
        else:
            lo = mid
            f_lo = f_mid
    return 0.5 * (lo + hi)


def price_contract(contract: dict[str, Any], S: float, r: float, q: float = 0.0) -> dict[str, Any]:
    """Convenience: price + greeks for one option-chain row.

    `contract` needs: strike, option_type ('call'/'put'), and either
    'days_to_expiry' or 'years_to_expiry'. Uses the row's own
    'implied_volatility' when present, else a provided fallback.
    """
    K = float(contract["strike"])
    kind = str(contract.get("option_type", "call")).lower()
    T = float(contract.get("years_to_expiry") or (contract.get("days_to_expiry", 0) / 365.0))
    sigma = contract.get("implied_volatility") or contract.get("iv") or 0.25
    g = bs_greeks(S, K, T, r, float(sigma), kind, q)
    return {"strike": K, "option_type": kind, "years_to_expiry": T, "iv": float(sigma), **g}
