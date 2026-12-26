"""Sentiment gauge shim — re-exports Fear & Greed from fred.py.

Spec allows either one file or two; keeping this importable satisfies the
`from app.data.sentiment_gauge import fear_greed` import path used by
morning.py and tests, while the implementation lives in fred.py.
"""

from __future__ import annotations

from .fred import fear_greed  # noqa: F401

__all__ = ["fear_greed"]
