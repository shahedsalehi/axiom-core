"""Small-sample estimation of the two equations a reader can actually audit.

The simulator's coefficients are calibrated priors, not estimated on Axiom's own data. This module
extracts the cached FRED series (FEDFUNDS, CPIAUCSL, UNRATE) and estimates:

* a Taylor rule with inertia: ``i_t = c + rho i_{t-1} + phi_pi (pi_t - 2) + phi_y (4.5 - u_t)``
* a reduced-form Phillips curve: ``pi_t = c + beta pi_{t-1} + kappa (4.5 - u_t)``

The purpose is not to replace the structural parameters. It is to show a reader whether the model's
priors are in the same neighbourhood as the last ~20 years of monthly data, and to make the
difference visible rather than hidden in a docstring.

No network call is made here. If the FRED CSVs are not in the cache, the endpoint says so and tells
the operator to refresh the state; a macro fit should never make a page hang for 75 seconds.
"""

from __future__ import annotations

import csv
import time
from pathlib import Path

import numpy as np

from .params import PhillipsParams, TaylorParams


def _cache_dir() -> Path:
    from ..data.fred import CACHE_DIR

    return CACHE_DIR


def _read_csv(series_id: str) -> list[tuple[str, float]]:
    path = _cache_dir() / f"fred_{series_id}.csv"
    if not path.exists():
        return []
    rows: list[tuple[str, float]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        reader = csv.DictReader(text.splitlines())
        for row in reader:
            date = str(row.get("DATE") or row.get("date") or "").strip()[:10]
            raw = str(row.get("VALUE") or row.get("value") or "").strip()
            if not date or raw in ("", "."):
                continue
            try:
                rows.append((date, float(raw)))
            except ValueError:
                continue
    except Exception:  # noqa: BLE001
        return []
    return rows


def _monthly(rows: list[tuple[str, float]]) -> dict[str, float]:
    out: dict[str, float] = {}
    for date, value in rows:
        if len(date) >= 7:
            out[date[:7]] = value
    return out


def _yoy(index: dict[str, float]) -> dict[str, float]:
    keys = sorted(index)
    out: dict[str, float] = {}
    for i in range(12, len(keys)):
        prev = index.get(keys[i - 12])
        if prev:
            out[keys[i]] = (index[keys[i]] / prev - 1.0) * 100.0
    return out


def _ols(x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, float]:
    beta, *_ = np.linalg.lstsq(x, y, rcond=None)
    pred = x @ beta
    ss_res = float(((y - pred) ** 2).sum())
    ss_tot = float(((y - y.mean()) ** 2).sum()) or 1e-9
    return beta, max(0.0, min(1.0, 1.0 - ss_res / ss_tot))


def estimate_from_series(
    fedfunds: dict[str, float],
    cpi: dict[str, float],
    unemployment: dict[str, float],
) -> dict:
    """Estimate both equations from monthly maps. Pure, so it is testable without FRED."""
    dates = sorted(set(fedfunds) & set(cpi) & set(unemployment))
    if len(dates) < 36:
        return {"available": False, "note": "fewer than 36 common monthly observations"}
    i = np.array([fedfunds[d] for d in dates])
    pi = np.array([cpi[d] for d in dates])
    u = np.array([unemployment[d] for d in dates])

    # Taylor: use the previous policy rate and the current inflation/unemployment gaps.
    x_t = np.column_stack([np.ones(len(dates) - 1), i[:-1], pi[1:] - 2.0, 4.5 - u[1:]])
    y_t = i[1:]
    beta_t, r2_t = _ols(x_t, y_t)
    # Phillips: previous inflation and the unemployment gap.
    x_p = np.column_stack([np.ones(len(dates) - 1), pi[:-1], 4.5 - u[1:]])
    y_p = pi[1:]
    beta_p, r2_p = _ols(x_p, y_p)

    model_t = TaylorParams()
    model_p = PhillipsParams()
    return {
        "available": True,
        "observations": len(dates),
        "first": dates[0],
        "last": dates[-1],
        "taylor": {
            "intercept": round(float(beta_t[0]), 4),
            "rho": round(float(beta_t[1]), 4),
            "phi_pi": round(float(beta_t[2]), 4),
            "phi_y": round(float(beta_t[3]), 4),
            "r2": round(float(r2_t), 4),
            "model": {"rho": model_t.rho, "phi_pi": model_t.phi_pi, "phi_y": model_t.phi_y},
            "difference": {
                "rho": round(float(beta_t[1] - model_t.rho), 4),
                "phi_pi": round(float(beta_t[2] - model_t.phi_pi), 4),
                "phi_y": round(float(beta_t[3] - model_t.phi_y), 4),
            },
        },
        "phillips": {
            "intercept": round(float(beta_p[0]), 4),
            "beta": round(float(beta_p[1]), 4),
            "kappa": round(float(beta_p[2]), 4),
            "r2": round(float(r2_p), 4),
            "model": {"beta": model_p.beta, "kappa": model_p.kappa},
            "difference": {
                "beta": round(float(beta_p[1] - model_p.beta), 4),
                "kappa": round(float(beta_p[2] - model_p.kappa), 4),
            },
        },
        "note": (
            "OLS on cached monthly FRED data. This is a diagnostic, not an estimated DSGE: "
            "the equations are reduced forms and the coefficients are not causal."
        ),
        "model_metadata": {"epistemic": "derived", "source": "FRED cache"},
        "generated_at": time.time(),
    }


def estimate(*, refresh: bool = False) -> dict:
    """Read the FRED cache and estimate; a refresh is an explicit, audited network act."""
    if refresh:
        try:
            from ..data.fred import fetch_fred_series

            for series_id in ("FEDFUNDS", "CPIAUCSL", "UNRATE"):
                fetch_fred_series(series_id, observations=240)
        except Exception:  # noqa: BLE001 — the cache path below reports what is missing
            pass
    ff = _monthly(_read_csv("FEDFUNDS"))
    cpi_index = _monthly(_read_csv("CPIAUCSL"))
    u = _monthly(_read_csv("UNRATE"))
    if not (ff and cpi_index and u):
        missing = [name for name, data in (("FEDFUNDS", ff), ("CPIAUCSL", cpi_index), ("UNRATE", u)) if not data]
        return {
            "available": False,
            "note": (
                "No cached FRED series for " + ", ".join(missing)
                + ". Use Re-derive state on /economy (or refresh the calibration), then retry."
            ),
            "model_metadata": {"epistemic": "derived", "source": "unavailable"},
        }
    return estimate_from_series(ff, _yoy(cpi_index), u)
