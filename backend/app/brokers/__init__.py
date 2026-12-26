"""Multi-broker aggregation layer (feature #27).

One normalized dashboard across brokers — positions, orders, cash and account
status — with per-broker source tags and a unified portfolio view. Every
adapter follows a never-raise contract; the registry enforces it.
"""

from .base import BrokerAdapter, normalize_order, normalize_position
from .registry import (
    account_summary,
    aggregate_cash,
    aggregate_orders,
    aggregate_positions,
    get_adapters,
    list_brokers,
)

__all__ = [
    "BrokerAdapter",
    "normalize_order",
    "normalize_position",
    "account_summary",
    "aggregate_cash",
    "aggregate_orders",
    "aggregate_positions",
    "get_adapters",
    "list_brokers",
]