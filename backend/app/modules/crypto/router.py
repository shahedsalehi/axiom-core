"""Crypto market endpoints (new /crypto dashboard, sibling of Market).

Included directly from app/main.py next to the other direct router includes.
All handlers are never-raise: failures degrade to ``ok: False`` payloads with
HTTP 200 so the page can render an empty state instead of an error screen.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Query

from .summary import crypto_summary

log = logging.getLogger("axiom.crypto")

router = APIRouter(prefix="/api")


@router.get("/crypto/summary")
def api_crypto_summary(top: int = Query(20, ge=5, le=50)):
    """Quick crypto market summary over the top-N coins (default 20).
    Per coin: symbol/name/rank/price/24h+7d change/volume/last cached bar;
    market block: breadth, BTC+ETH 24h, BTC volume share, top movers.
    Degrades to {ok: false} (HTTP 200) when no data is available."""
    return crypto_summary(top_n=top)
