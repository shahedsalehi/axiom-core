"""SEC EDGAR: fundamentals **as filed**, and insider transactions.

The distinction that matters is publication date, not period. Apple's FY2008 total assets
were filed as $39.6B and restated to $36.2B in 2010; a run dated 2009 must see $39.6B. EDGAR
records the filing date of every fact, so a historical run can be honest. Yahoo cannot: it
dates a statement by the period it covers, so for a historical date this module returns
``withheld`` rather than a number that may not have been public yet.

Free and keyless. The SEC asks callers to identify themselves, so set
``SEC_EDGAR_USER_AGENT`` to a real contact; the default is deliberately generic.
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import date, datetime
from typing import Any

from . import http_client, telemetry

log = logging.getLogger("axiom.data.edgar")

CIK_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik:010d}.json"
DEFAULT_UA = "AxiomTradingDesk/1.0 (self-hosted research; set SEC_EDGAR_USER_AGENT with your email)"
_TIMEOUT = 20.0
_CIK_TTL = 86400.0
_CIK_CACHE: dict[str, Any] = {"at": 0.0, "map": {}}

#: The line items worth reading, in the order a fundamentals analyst wants them. EDGAR's
#: concept names change over the years, so each entry is a list of acceptable tags.
CONCEPTS: dict[str, tuple[str, ...]] = {
    "revenue": (
        "RevenueFromContractWithCustomerExcludingAssessedTax",
        "Revenues",
        "RevenueFromContractWithCustomerIncludingAssessedTax",
        "SalesRevenueNet",
        "SalesRevenueGoodsNet",
    ),
    "cost_of_revenue": ("CostOfRevenue", "CostOfGoodsAndServicesSold"),
    "gross_profit": ("GrossProfit",),
    "operating_income": ("OperatingIncomeLoss",),
    "net_income": ("NetIncomeLoss",),
    "eps_diluted": ("EarningsPerShareDiluted",),
    "assets": ("Assets",),
    "liabilities": ("Liabilities",),
    "equity": ("StockholdersEquity",),
    "cash_and_equivalents": ("CashAndCashEquivalentsAtCarryingValue",),
    "operating_cash_flow": ("NetCashProvidedByUsedInOperatingActivities",),
    "shares_outstanding": ("CommonStockSharesOutstanding", "EntityCommonStockSharesOutstanding"),
}


def _headers() -> dict[str, str]:
    return {"User-Agent": (os.environ.get("SEC_EDGAR_USER_AGENT") or "").strip() or DEFAULT_UA}


def _record(provider: str, operation: str, symbol: str, ok: bool, status: int | None, rows: int, started: float, error: str = "") -> None:
    telemetry.fetch_log().record(
        provider=provider,
        operation=operation,
        symbol=symbol,
        ok=ok,
        status=status,
        rows=rows,
        duration_ms=(time.perf_counter() - started) * 1000.0,
        error=error,
        error_class=telemetry.classify_error(error or None),
        rate_limited=telemetry.looks_rate_limited(status, error),
    )


def _cik_map() -> dict[str, int]:
    now = time.time()
    if _CIK_CACHE["map"] and now - _CIK_CACHE["at"] < _CIK_TTL:
        return _CIK_CACHE["map"]
    started = time.perf_counter()
    try:
        resp = http_client.get(CIK_MAP_URL, timeout=_TIMEOUT, headers=_headers())
        resp.raise_for_status()
        payload = resp.json()
        mapping = {
            str(row.get("ticker") or "").upper(): int(row.get("cik_str") or 0)
            for row in payload.values()
            if row.get("ticker") and row.get("cik_str")
        }
        if not mapping:
            raise ValueError("SEC ticker index returned no mappings.")
        _CIK_CACHE.update({"at": now, "map": mapping})
        _record("sec-edgar", "cik-map", "", True, resp.status_code, len(mapping), started)
        return mapping
    except Exception as exc:  # noqa: BLE001
        _record("sec-edgar", "cik-map", "", False, None, 0, started, str(exc))
        log.warning("EDGAR CIK map failed: %s", exc)
        return {}


def _issuer(symbol: str) -> tuple[int | None, bool]:
    """Return the CIK and whether the lookup was conclusive."""
    base = (symbol or "").strip().upper()
    if not base or base.endswith((".TO", ".V", ".CN")) or base.endswith("=F") or "-USD" in base:
        return None, True
    # Class shares use a dash on Yahoo and a dot on EDGAR (BRK-B -> BRK.B).
    mapping = _cik_map()
    if not mapping:
        return None, False
    for candidate in (base, base.replace("-", "."), base.replace(".", "-")):
        if candidate in mapping:
            return mapping[candidate], True
    return None, True


def cik_for(symbol: str) -> int | None:
    """Return the CIK when the SEC ticker index can identify the issuer."""
    return _issuer(symbol)[0]


_EDGAR_FACTS_TTL = 86400.0


def _cache_get(key: str, *, ttl: float = _EDGAR_FACTS_TTL) -> dict | None:
    try:
        from ..core import db

        with db.connect_ready() as conn:
            row = conn.execute(
                "SELECT fetched_at, payload FROM edgar_cache WHERE cache_key = :k",
                {"k": key},
            ).fetchone()
        if row is None:
            return None
        if time.time() - float(row["fetched_at"] or 0.0) > ttl:
            return None
        parsed = json.loads(row["payload"])
        return parsed if isinstance(parsed, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _cache_put(key: str, payload: dict) -> None:
    try:
        from ..core import db

        with db.connect_ready() as conn:
            conn.execute(
                "INSERT INTO edgar_cache (cache_key, fetched_at, payload) VALUES (:k, :at, :p) "
                "ON CONFLICT(cache_key) DO UPDATE SET fetched_at = excluded.fetched_at, payload = excluded.payload",
                {"k": key, "at": time.time(), "p": json.dumps(payload)},
            )
    except Exception:  # noqa: BLE001
        pass


def _facts(symbol: str, as_of: str | None, *, use_cache: bool = True) -> dict[str, Any]:
    cik, conclusive = _issuer(symbol)
    if not conclusive:
        return {"ok": False, "reason": "SEC ticker index is unavailable; issuer status is unknown.", "withheld": True}
    if cik is None:
        return {"ok": False, "reason": "not an SEC filer", "withheld": False}
    cache_key = f"companyfacts:{cik:010d}"
    if use_cache:
        cached = _cache_get(cache_key)
        if cached is not None:
            return {"ok": True, "payload": cached, "cik": cik, "from_cache": True}
    started = time.perf_counter()
    url = FACTS_URL.format(cik=cik)
    try:
        resp = http_client.get(url, timeout=_TIMEOUT, headers=_headers())
        status = int(getattr(resp, "status_code", 0) or 0)
        if status == 404:
            _record("sec-edgar", "companyfacts", symbol, True, status, 0, started)
            return {"ok": False, "reason": "no companyfacts for this CIK", "withheld": False}
        resp.raise_for_status()
        payload = resp.json()
        if use_cache and isinstance(payload, dict):
            _cache_put(cache_key, payload)
        _record("sec-edgar", "companyfacts", symbol, True, status, 1, started)
        return {"ok": True, "payload": payload, "cik": cik}
    except Exception as exc:  # noqa: BLE001
        _record("sec-edgar", "companyfacts", symbol, False, None, 0, started, str(exc))
        return {"ok": False, "reason": str(exc)[:200], "withheld": False}


def company_facts(symbol: str, as_of: str | None = None, limit: int = 8) -> dict[str, Any]:
    """As-filed fundamentals. A historical ``as_of`` sees only facts filed by then."""
    sym = (symbol or "").strip().upper()
    if not sym:
        raise ValueError("'symbol' is required")
    cutoff = None
    intraday = False
    if as_of:
        try:
            cutoff = date.fromisoformat(as_of).isoformat()
        except ValueError:
            from .market_hours import EASTERN

            instant = datetime.fromisoformat(as_of)
            if instant.utcoffset() is None:
                raise ValueError("An intraday EDGAR cutoff requires an explicit timezone.")
            cutoff = instant.astimezone(EASTERN).date().isoformat()
            intraday = True
    got = _facts(sym, cutoff)
    if not got.get("ok"):
        return {
            "ok": False,
            "symbol": sym,
            "as_of": cutoff or date.today().isoformat(),
            "withheld": bool(got.get("withheld")),
            "reason": got.get("reason", "unavailable"),
        }

    facts_root = got["payload"].get("facts") or {}
    gaap = facts_root.get("us-gaap") or {}
    dei = facts_root.get("dei") or {}
    series: dict[str, list[dict]] = {}
    for label, tags in CONCEPTS.items():
        # Merge across ALL candidate tags (e.g., NVDA has stale 2018 rows under
        # RevenueFromContractWithCustomerExcludingAssessedTax and current filings under Revenues).
        picked: dict[tuple[str, str], dict] = {}
        for tag in tags:
            for ns in (gaap, dei) if label == "shares_outstanding" else (gaap,):
                facts = ns.get(tag)
                if not facts:
                    continue
                units = facts.get("units") or {}
                unit = next((name for name in ("USD", "USD/shares", "shares") if units.get(name)), None)
                if not unit:
                    continue
                rows = units.get(unit, [])
                for row in rows:
                    filed = str(row.get("filed") or "")
                    if not filed:
                        continue
                    if cutoff and (filed > cutoff or (intraday and filed == cutoff)):
                        continue
                    end = str(row.get("end") or "")
                    if not end:
                        continue
                    start = str(row.get("start") or "")
                    key = (start, end)
                    previous = picked.get(key)
                    # Restatements: the LAST filing by the cutoff is what was known then.
                    if previous is None or filed >= str(previous.get("filed") or ""):
                        picked[key] = {
                            "end": end,
                            "start": start or None,
                            "value": row.get("val"),
                            "form": row.get("form"),
                            "fy": row.get("fy"),
                            "fp": row.get("fp"),
                            "filed": filed,
                            "accession": row.get("accn"),
                            "unit": unit,
                            "concept": tag,
                            "frame": row.get("frame"),
                        }
        if picked:
            ordered = sorted(picked.values(), key=lambda r: (r["end"], r["filed"]), reverse=True)
            series[label] = ordered[:limit]

    if not series:
        return {
            "ok": True,
            "symbol": sym,
            "as_of": cutoff or date.today().isoformat(),
            "withheld": bool(cutoff),
            "reason": (
                "no facts were filed by this date"
                if cutoff
                else "no matching XBRL concepts for this company"
            ),
            "facts": {},
        }
    return {
        "ok": True,
        "symbol": sym,
        "cik": got.get("cik"),
        "source_url": FACTS_URL.format(cik=got["cik"]) if got.get("cik") else None,
        "as_of": cutoff or date.today().isoformat(),
        "as_of_timestamp": as_of if intraday else None,
        "withheld": False,
        "facts": series,
        "note": (
            "Each row is the value as filed by `filed`; `end` is the period it covers. A "
            "historical date includes filings dated that day. Intraday cutoffs exclude same-day filings "
            "because companyfacts does not provide acceptance times."
        ),
    }


def insider_transactions(symbol: str, as_of: str | None = None, limit: int = 20) -> dict[str, Any]:
    """Insider transactions (Form 4 data via Yahoo). Withheld for a historical date.

    EDGAR's Form 4 documents carry their own filing dates, but Yahoo's aggregated roster is
    dated by transaction, not by publication, so it cannot honestly answer "what was known
    on this date". Return ``withheld`` instead of leaking today's roster into a past run.
    """
    sym = (symbol or "").strip().upper()
    if not sym:
        raise ValueError("'symbol' is required")
    cutoff = str(as_of)[:10] if as_of else None
    if cutoff and cutoff < date.today().isoformat():
        return {
            "ok": True,
            "symbol": sym,
            "as_of": cutoff,
            "withheld": True,
            "transactions": [],
            "reason": "insider data is dated by transaction, not publication; withheld for a historical date",
        }
    started = time.perf_counter()
    try:
        import yfinance as yf

        frame = yf.Ticker(sym).insider_transactions
        if frame is None or frame.empty:
            _record("sec-edgar", "insider", sym, True, None, 0, started)
            return {"ok": True, "symbol": sym, "withheld": False, "transactions": [], "reason": "no rows"}
        rows = []
        for _, row in frame.head(max(1, min(int(limit), 100))).iterrows():
            rows.append(
                {
                    "insider": str(row.get("Insider") or "")[:80],
                    "position": str(row.get("Position") or "")[:60],
                    "transaction": str(row.get("Transaction") or "")[:60],
                    "shares": _num(row.get("Shares")),
                    "value": _num(row.get("Value")),
                    "start_date": str(row.get("Start Date") or "")[:10],
                    "url": str(row.get("URL") or "")[:200],
                }
            )
        # Cluster buying is the signal worth naming: several insiders, same direction.
        buys = [r for r in rows if "buy" in r["transaction"].lower() or "purchase" in r["transaction"].lower()]
        _record("sec-edgar", "insider", sym, True, None, len(rows), started)
        return {
            "ok": True,
            "symbol": sym,
            "withheld": False,
            "transactions": rows,
            "cluster_buy": len(buys) >= 3,
            "buy_count": len(buys),
            "note": "cluster_buy flags three or more purchases in the roster; read the sizes, not the count alone.",
        }
    except Exception as exc:  # noqa: BLE001
        _record("sec-edgar", "insider", sym, False, None, 0, started, str(exc))
        return {"ok": False, "symbol": sym, "withheld": False, "error": str(exc)[:200]}


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


__all__ = ["cik_for", "company_facts", "insider_transactions"]
