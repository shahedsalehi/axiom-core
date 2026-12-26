"""The execution service (plan P2-5): sizing, gating, ordering, trims and the kill switch."""

from .oms import (
    close_position,
    execute_idea,
    execute_intent,
    modify_stop,
    open_risk_pct,
    order_key,
    submit,
    trades_this_week,
    trim,
)

__all__ = [
    "close_position",
    "execute_idea",
    "execute_intent",
    "modify_stop",
    "open_risk_pct",
    "order_key",
    "submit",
    "trades_this_week",
    "trim",
]
