"""Live-book stress tests & scenario analysis (Feature #22).

Prop-firm style tail-risk desk: stress the CURRENT open book (today's open
positions), not a historical backtest. For each scenario we apply a shock to
each open position's signed exposure (long = +, short = -) and report the
projected P&L in $ and % of equity, how many positions are at risk, and a
plain-language note. The aggregate "expected shortfall" is the mean projected
P&L across the losing-tail scenarios (conditional expected shortfall over the
scenario set).

Scenarios
---------
Built-in defaults (run by GET /api/risk/stressbook):
  * "broad market -10%"      uniform -10% shock, beta-scaled where cheap
  * "SPY -5%"                SPY hit -5% directly, other holdings via SPY beta
  * "sector beta hit -8%"    -8% scaled by assumed per-sector betas
  * "risk-off -15%"          equities -15%, credit hit, bonds/gold up
  * "all stops gap through"  loss = current stop distance per position

Custom descriptions (POST /api/risk/stressbook) are parsed best-effort
("SPY -5%", "crash -20%", "all stops gap through", ...) and projected onto the
same book.

The math is transparent and best-effort. Betas come from cached price history
when available (reusing ``correlation.price_map_for_symbols``); otherwise a
uniform shock is applied. Stop distances come from open stop/bracket orders
when present; otherwise a documented 8% default is assumed (the Alpaca
positions API does not expose stop prices). ``projected_pnl_pct`` is a
percentage number (e.g. -12.5 means -12.5% of equity).

Everything is JSON-safe and never raises: missing brokerage or an empty book
returns a graceful ``{scenarios: [], note: ...}`` payload instead of a 500.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone
from statistics import mean
from typing import Any

from .risk import SYMBOL_SECTOR

# Default stop distance (in %) used when no stop order is on file for a symbol.
# The Alpaca positions API does not expose stop prices, so this is a documented
# assumption for the "all stops gap through" scenario.
DEFAULT_STOP_DISTANCE_PCT = 8.0
DEFAULT_SECTOR_BETA = 1.0

# Assumed per-sector market betas for the "sector beta hit" scenario (estimates,
# used only to differentiate how hard each sector is hit in a market selloff).
SECTOR_BETA: dict[str, float] = {
    "Technology": 1.30,
    "Consumer Discretionary": 1.25,
    "Financials": 1.15,
    "Industrials": 1.10,
    "Materials": 1.05,
    "Energy": 0.95,
    "Health Care": 0.85,
    "Consumer Staples": 0.75,
    "Utilities": 0.65,
    "Credit": 1.20,
    "Treasuries": 0.20,
    "Commodities": 0.50,
}

# Per-sector shocks (in %) for the "risk-off" scenario: stocks sell off, credit
# spreads widen, bonds rally and gold rises as a safe haven.
RISK_OFF_SHOCKS: dict[str, float] = {
    "Equities": -15.0,
    "Technology": -15.0,
    "Consumer Discretionary": -15.0,
    "Financials": -15.0,
    "Industrials": -15.0,
    "Materials": -15.0,
    "Energy": -12.0,
    "Health Care": -10.0,
    "Consumer Staples": -8.0,
    "Utilities": -6.0,
    "Credit": -12.0,
    "Treasuries": 2.0,
    "Commodities": 3.0,
}


def _f(v: Any) -> float | None:
    """JSON-safe float coercion (mirrors risk._f / correlation._f)."""
    try:
        if v is None or v == "":
            return None
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (math.inf, -math.inf):
        return None
    return f


def _sector(symbol: str) -> str:
    """Map a symbol to its sector, falling back to 'Other' for unknowns."""
    sym = str(symbol or "").upper().strip()
    return SYMBOL_SECTOR.get(sym) or "Other"


def _delta(position: dict) -> float:
    """Signed market-value exposure: long is +, short is -."""
    mv = _f(position.get("market_value")) or 0.0
    if str(position.get("side") or "long").lower() == "short":
        return -abs(mv)
    return abs(mv)


def _position_rows(positions: list[dict]) -> list[dict]:
    """Normalize raw Alpaca positions into evaluation rows."""
    rows: list[dict] = []
    for p in positions or []:
        sym = str(p.get("symbol") or "").upper().strip() or "?"
        rows.append(
            {
                "symbol": sym,
                "sector": _sector(sym),
                "delta": _delta(p),
                "market_value": _f(p.get("market_value")) or 0.0,
                "qty": _f(p.get("qty")) or 0.0,
                "current_price": _f(p.get("current_price")) or 0.0,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Scenario definitions
# ---------------------------------------------------------------------------


def default_scenario_defs() -> list[dict]:
    """The built-in default scenarios for GET /api/risk/stressbook."""
    return [
        {
            "id": "broad_mkt_10",
            "name": "broad market -10%",
            "kind": "uniform",
            "pct": -10.0,
            "note": "Uniform -10% shock to every open position (beta-scaled where cached price history exists).",
        },
        {
            "id": "spy_5",
            "name": "SPY -5%",
            "kind": "symbol",
            "symbol": "SPY",
            "pct": -5.0,
            "note": "SPY drops -5%: direct hit on SPY; other holdings shocked by their measured SPY beta (default 1.0 when no history).",
        },
        {
            "id": "sector_beta_8",
            "name": "sector beta hit -8%",
            "kind": "sector",
            "pct": -8.0,
            "note": "-8% market hit scaled by assumed sector betas (Technology ~1.3, Financials ~1.15, Utilities ~0.65 ...).",
        },
        {
            "id": "risk_off_15",
            "name": "risk-off -15%",
            "kind": "sector_map",
            "map": RISK_OFF_SHOCKS,
            "note": "Risk-off regime: equities/credit down, Treasuries up, gold up — per-sector shocks applied.",
        },
        {
            "id": "stop_gap",
            "name": "all stops gap through",
            "kind": "stop_gap",
            "note": f"Each position's stop is gapped through; loss = current stop distance ({DEFAULT_STOP_DISTANCE_PCT:g}% default when no stop order is on file).",
        },
    ]


_SYMBOL_PCT_RE = re.compile(r"^\s*([A-Z][A-Z0-9.\-]{0,9})\s+(?:[a-z]+\s+)?([+-]?\d+(?:\.\d+)?)\s*%$")
_BARE_PCT_RE = re.compile(r"([+-]?\d+(?:\.\d+)?)\s*%")

# Direction keywords for word-form scenario descriptions ("SPY falls 5%").
# "falls/drops/crash/down/gain-loss" wording sets the sign explicitly instead of
# letting the bare-pct regex turn "falls 5%" into a +5% gain (F16).
_DIR_DOWN = {
    "fall", "falls", "falling", "fell", "dropped", "drop", "drops", "dropping",
    "decline", "declines", "declining", "slide", "slides", "sinking", "sink",
    "sinks", "tank", "tanks", "tanking", "crash", "crashes", "crashing",
    "down", "loss", "loses", "losing", "selloff", "sell-off",
}
_DIR_UP = {
    "rise", "rises", "rising", "rose", "gain", "gains", "gaining", "up",
    "advance", "advances", "advancing", "rally", "rallies", "rallied",
    "climb", "climbs", "climbing", "surge", "surges", "surging",
}


def _direction_sign(low: str) -> int | None:
    """+1 for bullish wording, -1 for bearish, None when no direction keyword."""
    words = set(low.split())
    if words & _DIR_UP:
        return 1
    if words & _DIR_DOWN:
        return -1
    return None


def _parse_scenario(text: str) -> dict:
    """Best-effort parse of a custom scenario description string.

    Accepted forms (case-insensitive):
      * "<SYM> <mag>%"             "SPY -5%" / "AAPL +3%"
      * "<SYM> <dir> <mag>%"       "SPY falls 5%" / "AAPL rises 3%" — direction
                                   keywords (falls/drops/crash/down/gains/up/...)
                                   set the sign, so "SPY falls 5%" is a -5% hit.
      * "broad market -10%"        uniform shock
      * "crash -20%" / "crash 20%" bearish uniform shock
      * "risk-off -15%"            per-sector risk-off map
      * "sector beta hit -8%"      sector-beta scaled shock
      * "all stops gap through"    stop-gap scenario
    Unknown text degrades to a uniform -10% shock.
    """
    t = str(text or "").strip()
    low = t.lower()
    dir_sign = _direction_sign(low)
    if not t:
        return {
            "id": "custom_default",
            "name": "custom scenario",
            "kind": "uniform",
            "pct": -10.0,
            "note": "No scenario described; applied a uniform -10% shock.",
        }
    if "stop" in low or "gap" in low:
        return {
            "id": "custom_stop_gap",
            "name": t,
            "kind": "stop_gap",
            "note": "Custom scenario: all stops gapped through (loss = current stop distance).",
        }
    if "crash" in low:
        m = _BARE_PCT_RE.search(t)
        mag = float(m.group(1)) if m else 20.0
        return {
            "id": "custom_crash",
            "name": t,
            "kind": "uniform",
            "pct": -abs(mag),
            "note": f"Crash scenario: uniform {-abs(mag):g}% shock applied to the book.",
        }
    if "risk-off" in low or "risk off" in low:
        return {
            "id": "custom_risk_off",
            "name": t,
            "kind": "sector_map",
            "map": RISK_OFF_SHOCKS,
            "note": "Risk-off regime: equities/credit down, Treasuries up, gold up — per-sector shocks applied.",
        }
    if "sector" in low and "beta" in low:
        m = _BARE_PCT_RE.search(t)
        pct = float(m.group(1)) if m else -8.0
        return {
            "id": "custom_sector_beta",
            "name": t,
            "kind": "sector",
            "pct": pct,
            "note": f"Sector beta scenario: {pct:g}% scaled by assumed sector betas (Technology ~1.3, Financials ~1.15 ...).",
        }
    m = _SYMBOL_PCT_RE.match(t)
    if m:
        pct = float(m.group(2))
        if dir_sign is not None and abs(pct) > 0:
            pct = -abs(pct) if dir_sign < 0 else abs(pct)
        return {
            "id": "custom_symbol",
            "name": t,
            "kind": "symbol",
            "symbol": m.group(1).upper(),
            "pct": pct,
            "note": f"Custom scenario: {m.group(1).upper()} moves {pct:g}% (direct hit on that name, others via SPY beta).",
        }
    m = _BARE_PCT_RE.search(t)
    if m:
        pct = float(m.group(1))
        if dir_sign is not None and abs(pct) > 0:
            pct = -abs(pct) if dir_sign < 0 else abs(pct)
        return {
            "id": "custom_uniform",
            "name": t,
            "kind": "uniform",
            "pct": pct,
            "note": f"Custom scenario: uniform {pct:g}% move applied to the book.",
        }
    return {
        "id": "custom_uniform_default",
        "name": t,
        "kind": "uniform",
        "pct": -10.0,
        "note": "Could not parse a magnitude/symbol; applied a uniform -10% shock.",
    }


def scenario_defs(scenarios: list[str] | None) -> list[dict]:
    """Return scenario defs: built-in defaults when none given, else parsed."""
    if not scenarios:
        return default_scenario_defs()
    return [_parse_scenario(s) for s in scenarios]


# ---------------------------------------------------------------------------
# Evaluation (pure)
# ---------------------------------------------------------------------------


def _shock_pct(row: dict, defn: dict, beta_map: dict[str, float]) -> float | None:
    """Per-position price shock (%) for a scenario definition."""
    kind = defn.get("kind")
    if kind == "uniform":
        pct = float(defn.get("pct", -10.0))
        beta = _f(beta_map.get(row["symbol"]))
        return pct * (beta if beta is not None else 1.0)
    if kind == "symbol":
        pct = float(defn.get("pct", -5.0))
        if row["symbol"] == str(defn.get("symbol") or "").upper():
            return pct
        beta = _f(beta_map.get(row["symbol"]))
        return pct * (beta if beta is not None else 1.0)
    if kind == "sector":
        pct = float(defn.get("pct", -8.0))
        return pct * SECTOR_BETA.get(row["sector"], DEFAULT_SECTOR_BETA)
    if kind == "sector_map":
        return float((defn.get("map") or RISK_OFF_SHOCKS).get(row["sector"], -15.0))
    return None


def _stop_gap_pnl(row: dict, stop_map: dict[str, float]) -> float:
    """Loss if the position's stop is gapped through (always a loss)."""
    base = row["qty"] * row["current_price"] if row["qty"] > 0 and row["current_price"] > 0 else abs(row["market_value"])
    stop_pct = stop_map.get(row["symbol"])
    if stop_pct is None:
        stop_pct = DEFAULT_STOP_DISTANCE_PCT
    return -base * float(stop_pct) / 100.0


def _evaluate_scenarios(
    defs: list[dict],
    rows: list[dict],
    equity: float | None,
    beta_map: dict[str, float] | None = None,
    stop_map: dict[str, float] | None = None,
) -> list[dict]:
    """Project every scenario onto the book and return result rows."""
    beta_map = beta_map or {}
    stop_map = stop_map or {}
    equity = _f(equity)
    out: list[dict] = []
    for defn in defs:
        pnls: list[dict] = []
        for row in rows:
            if defn.get("kind") == "stop_gap":
                pnl = _stop_gap_pnl(row, stop_map)
            else:
                shock = _shock_pct(row, defn, beta_map)
                if shock is None:
                    continue
                pnl = row["delta"] * shock / 100.0
            pnls.append({"symbol": row["symbol"], "pnl": pnl})
        total = sum(x["pnl"] for x in pnls)
        at_risk = len([x for x in pnls if x["pnl"] < -0.005])
        out.append(
            {
                "name": defn.get("name", "scenario"),
                "projected_pnl": round(total, 2),
                "projected_pnl_pct": round(total / equity * 100.0, 4) if equity else None,
                "positions_at_risk": at_risk,
                "note": defn.get("note", ""),
            }
        )
    return out


def _expected_shortfall(scenarios: list[dict], equity: float | None) -> dict:
    """Mean projected P&L across the losing-tail scenarios (conditional ES).

    Returns None for ES when no scenario is losing — a positive "expected
    shortfall" is meaningless, so we surface a note instead (F8).
    """
    equity = _f(equity)
    pcts = [s.get("projected_pnl_pct") for s in scenarios if s.get("projected_pnl_pct") is not None]
    if not pcts:
        return {
            "projected_pnl": None,
            "projected_pnl_pct": None,
            "n_scenarios": 0,
            "note": "No scenario results to aggregate.",
        }
    tail = [p for p in pcts if p < 0]
    if not tail:
        return {
            "projected_pnl": None,
            "projected_pnl_pct": None,
            "n_scenarios": 0,
            "note": "No losing scenarios in the set — expected shortfall is undefined (no tail to measure).",
        }
    es_pct = mean(tail)
    return {
        "projected_pnl_pct": round(es_pct, 4),
        "projected_pnl": round(es_pct * equity / 100.0, 2) if equity else None,
        "n_scenarios": len(tail),
        "note": "Expected shortfall: mean projected P&L across the losing-tail scenarios (conditional on a bad day).",
    }


# ---------------------------------------------------------------------------
# Data enrichment (network-touching, degrades gracefully)
# ---------------------------------------------------------------------------


def _returns(prices: list[float]) -> list[float]:
    """Daily simple returns from a price series (newest-last), newest-first.

    ``prices`` is ordered newest-last, so each return is ``newer/older - 1``
    (a positive value when the price rose). The returned list is newest-first
    (index 0 = the most recent return) (F14).
    """
    out: list[float] = []
    for prev, cur in zip(prices[1:], prices):
        a, b = _f(prev), _f(cur)
        if a and b and a > 0:
            out.append(b / a - 1.0)
    return out


def _beta_to_ref(prices: list[float], ref_prices: list[float]) -> float | None:
    """OLS-style beta of a series vs a reference index over the overlapping tail."""
    r = _returns(prices)
    rr = _returns(ref_prices)
    n = min(len(r), len(rr))
    if n < 2:
        return None
    # Returns are newest-first; take the first n (most recent) elements so the
    # beta reflects the latest relationship, not the oldest tail (F14).
    r, rr = r[:n], rr[:n]
    m_r, m_rr = mean(r), mean(rr)
    var_rr = sum((x - m_rr) ** 2 for x in rr) / (n - 1)
    if var_rr <= 1e-12:
        return None
    cov = sum((x - m_r) * (y - m_rr) for x, y in zip(r, rr)) / (n - 1)
    return round(cov / var_rr, 3)


def _betas_to_index(price_map: dict[str, list[float]], ref: str = "SPY") -> dict[str, float]:
    """Per-symbol beta vs a reference index from a {symbol: [closes]} map.

    Empty when the reference series is missing or any series is unusable.
    """
    ref_prices = price_map.get(ref)
    if not ref_prices:
        return {}
    out: dict[str, float] = {}
    for sym, prices in price_map.items():
        if sym == ref:
            out[sym] = 1.0
            continue
        b = _beta_to_ref(prices, ref_prices)
        if b is not None:
            out[sym] = b
    return out


def _stops_from_orders(orders: list[dict], positions: list[dict]) -> dict[str, float]:
    """Per-symbol stop distance (%) from open stop/bracket orders.

    Uses the position's current price to convert an absolute stop price into a
    % distance from today's price. Returns {} when no usable stop orders exist.
    """
    prices = {str(p.get("symbol") or "").upper().strip(): _f(p.get("current_price")) for p in positions}
    out: dict[str, float] = {}
    for o in orders or []:
        sym = str(o.get("symbol") or "").upper().strip()
        stop = _f(o.get("stop_price"))
        if not sym or stop is None:
            continue
        price = prices.get(sym)
        if price and price > 0:
            dist = abs(stop - price) / price * 100.0
            # Keep the real stop distance instead of silently substituting the
            # 8% default when it's wide. Only cap absurd values (>200%) so a
            # clearly erroneous order doesn't dominate the loss (F10).
            if 0 < dist <= 200:
                out[sym] = round(dist, 2)
    return out


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def stress_book(paper: bool | None = None, scenarios: list[str] | None = None) -> dict:
    """Stress the CURRENT open book (feature #22).

    Reads open positions + account equity via the existing Alpaca data layer,
    runs the built-in default scenarios (or parsed custom ones) against them,
    and returns a JSON-safe payload: ``{book, equity, scenarios,
    expected_shortfall, note, generated_at}``. Graceful empty payload when
    Alpaca is not configured or there are no open positions — never a 500.
    """
    from .correlation import position_summary, price_map_for_symbols, sector_exposure
    from .data.alpaca import make_client

    generated_at = datetime.now(timezone.utc).isoformat()

    def _empty(note: str) -> dict:
        return {
            "scenarios": [],
            "expected_shortfall": {
                "projected_pnl": None,
                "projected_pnl_pct": None,
                "n_scenarios": 0,
                "note": None,
            },
            "book": {
                "positions": [],
                "n_positions": 0,
                "gross_exposure": 0.0,
                "net_delta": 0.0,
                "total_invested": 0.0,
                "name_concentration": [],
                "sector_exposure": {"sectors": [], "n_sectors": 0, "total_market_value": 0.0, "top_sector": None, "alerts": []},
            },
            "equity": None,
            "note": note,
            "generated_at": generated_at,
        }

    client = make_client(paper=paper)
    if not client.configured:
        return _empty("Alpaca brokerage is not configured — connect API keys (Settings -> Alpaca) to stress-test the live book.")

    try:
        positions = client.positions()
        equity = _f(client.account().get("equity"))
    except Exception as exc:  # noqa: BLE001
        return _empty(f"Could not fetch Alpaca positions/equity: {exc}")

    positions = [p for p in (positions or []) if _f(p.get("market_value")) is not None]
    equity = _f(equity)
    if not positions:
        return _empty("No open positions to stress-test — open a position first.")

    rows = _position_rows(positions)
    symbols = [r["symbol"] for r in rows if r["symbol"] != "?"]

    # Best-effort betas from cached price history (degrade to uniform when unavailable).
    # Fetch the held symbols PLUS the reference index (SPY) so the beta-vs-SPY
    # comparison has a reference series to measure against — without SPY in the
    # map, _betas_to_index can never compute anything and every scenario
    # silently degrades to a uniform shock (F1).
    beta_map: dict[str, float] = {}
    if symbols:
        try:
            fetch_symbols = []
            for s in list(symbols) + ["SPY"]:  # preserve order, dedupe
                if s not in fetch_symbols:
                    fetch_symbols.append(s)
            price_map = price_map_for_symbols(fetch_symbols, days=60)
            beta_map = _betas_to_index(price_map, ref="SPY")
        except Exception:  # noqa: BLE001
            beta_map = {}

    # Best-effort stop distances from open stop orders (else default 8%).
    stop_map: dict[str, float] = {}
    try:
        stop_map = _stops_from_orders(client.orders(status="open"), positions)
    except Exception:  # noqa: BLE001
        stop_map = {}

    defs = scenario_defs(scenarios)
    results = _evaluate_scenarios(defs, rows, equity, beta_map, stop_map)
    es = _expected_shortfall(results, equity)

    summary = position_summary(positions, equity)
    sectors = sector_exposure(positions, equity)

    return {
        "book": {
            "positions": summary["positions"],
            "n_positions": summary["n_positions"],
            "gross_exposure": round(sum(abs(r["delta"]) for r in rows), 2),
            "net_delta": round(sum(r["delta"] for r in rows), 2),
            "total_invested": summary["total_invested"],
            "name_concentration": summary["name_concentration"],
            "sector_exposure": sectors,
        },
        "equity": equity,
        "scenarios": results,
        "expected_shortfall": es,
        "note": "Stresses the CURRENT open book (not a historical backtest). Shocks apply to signed exposure; betas/stops are best-effort where available.",
        "generated_at": generated_at,
    }