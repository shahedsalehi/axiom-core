"""Fundamentals, insider filings and retail sentiment tools.

Three sources the research agent could not reach before the TradingAgents study:

* ``social_sentiment`` - StockTwits cashtags + Reddit search, honest about being live-only.
* ``company_facts`` - EDGAR XBRL **as filed**, so a historical run sees the vintage that was
  public then rather than a later restatement.
* ``insider_transactions`` - the Form 4 roster, with a cluster-buy flag.

Each handler is thin: the data logic lives in ``app/data/social.py`` and
``app/data/edgar.py``, which record every attempt in the fetch log.
"""

from __future__ import annotations

from ._base import _first


def t_social_sentiment(params: dict) -> dict:
    """Retail tone for a symbol from StockTwits and Reddit (live-only; withheld historically)."""
    from ...data.social import social_sentiment

    symbol = str(_first(params, "symbol", default="")).strip()
    if not symbol:
        return {"ok": False, "error": "'symbol' is required"}
    as_of = str(_first(params, "as_of", default="") or "").strip() or None
    try:
        return social_sentiment(
            symbol,
            days=int(_first(params, "days", default=7) or 7),
            as_of=as_of,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "symbol": symbol.upper(), "error": str(exc)[:300]}


def t_company_facts(params: dict) -> dict:
    """SEC XBRL fundamentals as filed, filtered to what was public by `as_of`."""
    from ...data.edgar import company_facts

    symbol = str(_first(params, "symbol", default="")).strip()
    if not symbol:
        return {"ok": False, "error": "'symbol' is required"}
    as_of = str(_first(params, "as_of", default="") or "").strip() or None
    try:
        return company_facts(symbol, as_of=as_of, limit=int(_first(params, "limit", default=8) or 8))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "symbol": symbol.upper(), "error": str(exc)[:300]}


def t_insider_transactions(params: dict) -> dict:
    """Insider transactions with a cluster-buy flag; withheld for a historical date."""
    from ...data.edgar import insider_transactions

    symbol = str(_first(params, "symbol", default="")).strip()
    if not symbol:
        return {"ok": False, "error": "'symbol' is required"}
    as_of = str(_first(params, "as_of", default="") or "").strip() or None
    try:
        return insider_transactions(symbol, as_of=as_of, limit=int(_first(params, "limit", default=20) or 20))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "symbol": symbol.upper(), "error": str(exc)[:300]}


__all__ = ["t_company_facts", "t_insider_transactions", "t_social_sentiment"]
