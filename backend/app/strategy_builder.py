"""Natural-language strategy builder (Feature #1).

Turns a plain-English description of a trading rule into a machine-readable
spec and a declarative rule object that the existing backtest engine can
consume.

This is a constrained, documented parser — NOT a full compiler. It recognises
a small grammar of indicator + operator patterns and maps them onto the
engine's Strategy contract (a `generate_signals(df) -> pd.Series` of
positions in {-1, 0, 1}, indexed like `df.index`).

Engine input shape (see `app/engine/engine.py` and `app/engine/strategies.py`):

    BacktestConfig(
        strategy="builder_rules",        # a Strategy subclass resolved by name
        strategy_params={ "entry": [...], "exit": [...] },
        risk_params={ "stop_loss_pct": 0.05, "take_profit_pct": 0.10 },
        ...
    )

`build_rules(spec)` returns that declarative shape: a strategy name plus
`strategy_params` (the parsed entry/exit conditions) and optional `risk_params`
for any stated target/stop. `run_backtest(df, cfg)` resolves the strategy by
name and calls `generate_signals`, which evaluates the conditions bar-by-bar
with no look-ahead (each condition uses only the current bar's data).

Supported grammar (indicator + operator patterns):

    RSI(n) < 30 / > 70 / <= / >= / =          indicator threshold
    SMA(n) / EMA(n) < value  (price-vs-level) any threshold on a MA
    price / close above/below SMA(n)          close vs a moving average
    price / close above/below <number>        price vs an absolute level
    SMA(n)/EMA(n) crosses (above/below) SMA(m)/EMA(m)
        OR  SMA(n) above/below SMA(m)         fast/slow MA cross
    volume above/below <number>               absolute volume
    volume above/below Nx / N times average   volume vs its rolling mean
    AND / OR grouping                          conditions joined in a section
    buy when ... / sell when ... / enter / exit
    target N% / take profit N% / stop N% / stop loss N%   -> risk_params

Long entries only (position takes value 1 when all entry conditions hold and
no exit condition is true, otherwise 0).
"""

from __future__ import annotations

import re
from typing import Any

from .engine import indicators as ta
from .engine.strategies import Strategy, register_strategy

__all__ = [
    "parse_strategy",
    "validate",
    "build_rules",
    "RuleStrategy",
]

DEFAULT_RSI_PERIOD = 14
DEFAULT_SMA_PERIOD = 200

_INDICATORS = {"rsi": "rsi", "sma": "sma", "ema": "ema"}

# Pattern order matters: specific (cross / "above the 200-day SMA") first.
_MA_WORDS = r"(sma|ema)"
_PERIOD = r"\(\s*(\d+)\s*\)"


def _clean(s: str) -> str:
    """Lowercase, collapse whitespace, drop filler words."""
    s = re.sub(r"\s+", " ", s or "").strip().lower()
    s = s.replace("200-day", "200 day")
    s = re.sub(r"\b(the|a|an)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _first_float(text: str) -> float | None:
    m = re.search(r"[-+]?\d*\.?\d+", text)
    return float(m.group(0)) if m else None


def _parse_period(text: str) -> int | None:
    m = re.search(_PERIOD, text)
    if m:
        return int(m.group(1))
    m = re.search(r"(\d+)\s*day", text)
    if m:
        return int(m.group(1))
    return None


def _norm_operator(text: str) -> str | None:
    if re.search(r"\b(above|over|greater\s*than|exceeds?)\b", text):
        return ">"
    if re.search(r"\b(below|under|less\s*than)\b", text):
        return "<"
    if re.search(r">\s*=|>=", text):
        return ">="
    if re.search(r"<\s*=|>=", text):
        return "<="
    if re.search(r"<", text):
        return "<"
    if re.search(r">", text):
        return ">"
    return None


def _parse_ma_cross(text: str) -> dict | None:
    """fast MA crosses above/below slow MA (e.g. 'sma(20) crosses above sma(50)')."""
    m = re.search(
        r"(?P<fast>" + _MA_WORDS + _PERIOD + r")\s*(?:cross(?:es)?|above|below)"
        r"(?:\s*(?:above|below))?\s*(?P<slow>" + _MA_WORDS + _PERIOD + r")",
        text,
    )
    if not m:
        return None
    f, fp = m.group(2), int(m.group(3))
    s, sp = m.group(5), int(m.group(6))
    op = _norm_operator(text) or ">"
    return {
        "type": "ma_cross",
        "fast": f,
        "fast_period": fp,
        "slow": s,
        "slow_period": sp,
        "operator": op,
    }


def _parse_price_vs_ma(text: str) -> dict | None:
    """price/close above/below SMA(n)/EMA(n)."""
    m = re.search(
        r"(?:price|close)\b.*?\b(above|over|below|under)\b.*?" + _MA_WORDS + _PERIOD,
        text,
    )
    if m:
        op = ">" if m.group(1) in ("above", "over") else "<"
        return {
            "type": "price_vs_ma",
            "indicator": m.group(2),
            "period": int(m.group(3)),
            "operator": op,
        }
    # 'price above the 200 day sma' (period before the indicator word)
    m = re.search(
        r"(?:price|close)\b.*?\b(above|over|below|under)\b.*?(\d+)\s*day\s*(" + _MA_WORDS + r")",
        text,
    )
    if m:
        op = ">" if m.group(1) in ("above", "over") else "<"
        return {
            "type": "price_vs_ma",
            "indicator": m.group(3),
            "period": int(m.group(2)),
            "operator": op,
        }
    return None


def _parse_indicator_threshold(text: str) -> dict | None:
    """RSI(n) < 30 | SMA(n) > value | EMA(n) < value."""
    m = re.search(
        r"(rsi|sma|ema)(?:\(\s*(\d+)\s*\))?\s*(>=|<=|>|<|=)?\s*(\d+\.?\d*)",
        text,
    )
    if not m:
        return None
    ind = m.group(1)
    period = int(m.group(2)) if m.group(2) else (DEFAULT_RSI_PERIOD if ind == "rsi" else None)
    raw_op = m.group(3) or ">"
    value = float(m.group(4))
    op = {"<": "<", ">": ">", "<=": "<=", ">=": ">=", "=": "="}.get(raw_op, ">")
    cond: dict[str, Any] = {"type": "indicator", "indicator": ind, "operator": op, "value": value}
    if period:
        cond["period"] = period
    return cond


def _parse_volume(text: str) -> dict | None:
    """volume above/below N  OR  volume Nx / N times the average."""
    m = re.search(r"\bvolume\b.*?\b(above|over|below|under|>|<)\b.*?(\d+\.?\d*)", text)
    if m:
        op = ">" if m.group(1) in ("above", "over", ">") else "<"
        val = float(m.group(2))
        if re.search(r"x\b|\btimes\b|\baverage\b|\bavg\b", text):
            return {"type": "volume", "operator": op, "value": val, "relative": True}
        return {"type": "volume", "operator": op, "value": val, "relative": False}
    m = re.search(r"\bvolume\b.*?(\d+\.?\d*)\s*(x|times)", text)
    if m:
        return {"type": "volume", "operator": ">", "value": float(m.group(1)), "relative": True}
    return None


def _parse_price_level(text: str) -> dict | None:
    """price/close above/below <number> (absolute level)."""
    m = re.search(r"(?:price|close)\b.*?\b(above|over|below|under)\b.*?(\d+\.?\d*)", text)
    if m:
        op = ">" if m.group(1) in ("above", "over") else "<"
        return {"type": "price_level", "operator": op, "value": float(m.group(2))}
    return None


def _parse_condition(chunk: str) -> dict | None:
    chunk = _clean(chunk)
    if not chunk:
        return None
    for fn in (_parse_ma_cross, _parse_price_vs_ma, _parse_indicator_threshold, _parse_volume, _parse_price_level):
        c = fn(chunk)
        if c:
            return c
    return None


def _split_conditions(section: str) -> list[tuple[str, str]]:
    """Split a section into (operator_group, condition_text) chunks.

    Returns list of (raw_chunk, cleaned_chunk). AND/OR are preserved so callers
    can honour grouping; for the rule engine all entry conditions are AND-ed and
    exit conditions are OR-ed, which matches the common pattern.
    """
    section = _clean(section)
    parts = re.split(r"\b(?:and|or|then|,)\b", section)
    return [(p, p) for p in parts if p.strip()]


def _extract_target_stop(text: str) -> tuple[dict | None, dict | None, list[str]]:
    """Pull target/take-profit and stop/stop-loss percentages out of the text."""
    target = None
    stop = None
    notes: list[str] = []
    m = re.search(
        r"\b(?:take\s*profit|target|tp)\b[^0-9]*(\d+\.?\d*)\s*%?",
        text,
        re.IGNORECASE,
    )
    if m:
        target = {"pct": float(m.group(1)) / 100.0}
        notes.append(f"target / take profit {float(m.group(1))}%")
    m = re.search(
        r"\b(?:stop\s*loss|stop)\b[^0-9]*(\d+\.?\d*)\s*%?",
        text,
        re.IGNORECASE,
    )
    if m:
        stop = {"pct": float(m.group(1)) / 100.0}
        notes.append(f"stop / stop loss {float(m.group(1))}%")
    return target, stop, notes


def parse_strategy(text: str) -> dict:
    """Parse a plain-English strategy description into a normalized spec.

    Returns {"ok": bool, "spec": {...} | None, "error": str | None, "notes": [...]}.
    """
    if not text or not text.strip():
        return {"ok": False, "error": "No strategy text provided.", "spec": None, "notes": []}

    target, stop, tp_notes = _extract_target_stop(text)

    entry: list[dict] = []
    exit_: list[dict] = []
    notes: list[str] = list(tp_notes)

    # Split into an entry section and an exit section based on buy/sell framing.
    lower = text.lower()
    exit_marker = re.search(r"\b(?:sell\s*when|exit\s*when|sell\s*if|exit\s*if|when\s*to\s*sell)\b", lower)
    buy_marker = re.search(r"\b(?:buy\s*when|buy\s*if|enter\s*when|enter\s*if|when\s*to\s*buy|go\s*long)\b", lower)

    entry_text = ""
    exit_text = ""

    if exit_marker:
        exit_text = text[exit_marker.end():]
        # Everything before the exit marker that follows a buy marker is entry.
        if buy_marker:
            entry_text = text[buy_marker.end(): exit_marker.start()]
        else:
            entry_text = text[: exit_marker.start()]
    else:
        # No explicit exit section: use everything after the buy marker as entry.
        if buy_marker:
            entry_text = text[buy_marker.end():]
        else:
            # No framing at all — treat whole text as entry and warn.
            entry_text = text
            notes.append("no explicit 'sell when ...' clause found; treated the whole text as entry conditions")

    for raw, _clean_chunk in _split_conditions(entry_text):
        c = _parse_condition(raw)
        if c:
            entry.append(c)
            notes.append(f"entry: {_humanize(c)}")
        elif _meaningful(raw):
            notes.append(f"entry (unparsed): '{raw.strip()}'")

    for raw, _clean_chunk in _split_conditions(exit_text):
        c = _parse_condition(raw)
        if c:
            exit_.append(c)
            notes.append(f"exit: {_humanize(c)}")
        elif _meaningful(raw):
            notes.append(f"exit (unparsed): '{raw.strip()}'")

    spec = {
        "entry": entry,
        "exit": exit_,
        "target": target,
        "stop": stop,
        "notes": notes,
    }
    if not entry:
        return {
            "ok": False,
            "error": "Could not parse any entry condition from the text.",
            "spec": spec,
            "notes": notes,
        }
    return {"ok": True, "error": None, "spec": spec, "notes": notes}


def _meaningful(s: str) -> bool:
    s = _clean(s)
    if not s:
        return False
    tokens = re.findall(r"[a-z0-9.]+", s)
    return len(tokens) >= 2


def _humanize(c: dict) -> str:
    if c["type"] == "indicator":
        period = f"({c.get('period', DEFAULT_RSI_PERIOD if c['indicator'] == 'rsi' else 200)})"
        return f"{c['indicator'].upper()}{period} {c['operator']} {c['value']}"
    if c["type"] == "price_vs_ma":
        return f"price {c['operator']} {c['indicator'].upper()}({c['period']})"
    if c["type"] == "ma_cross":
        return f"{c['fast'].upper()}({c['fast_period']}) {c['operator']} {c['slow'].upper()}({c['slow_period']})"
    if c["type"] == "volume":
        if c.get("relative"):
            return f"volume {c['operator']} {c['value']}x average"
        return f"volume {c['operator']} {c['value']}"
    if c["type"] == "price_level":
        return f"price {c['operator']} {c['value']}"
    return str(c)


def validate(spec: dict) -> dict:
    """Check a parsed spec is complete enough to backtest.

    Returns {"ok": bool, "warnings": [...]}. Missing exit is a warning, not a
    failure; an empty entry list (nothing to trade) is not ok.
    """
    warnings: list[str] = []
    if not isinstance(spec, dict):
        return {"ok": False, "warnings": ["spec is not a mapping"]}
    entry = spec.get("entry") or []
    exit_ = spec.get("exit") or []
    if not entry:
        return {"ok": False, "warnings": ["No entry conditions — nothing to backtest."]}
    if not exit_:
        warnings.append("No exit conditions detected — position exits only when entry conditions stop holding.")
    if not (spec.get("target") or spec.get("stop")):
        warnings.append("No target/stop detected — the rule holds while entry conditions hold.")
    return {"ok": True, "warnings": warnings}


def _eval_cond(cond: dict, df, close, vol) -> "object":
    """Evaluate a single condition across all bars -> boolean Series."""
    import pandas as pd

    t = cond.get("type")
    op = cond.get("operator", ">")

    if t == "indicator":
        ind = cond.get("indicator")
        period = int(cond.get("period") or (DEFAULT_RSI_PERIOD if ind == "rsi" else DEFAULT_SMA_PERIOD))
        if ind == "rsi":
            series = ta.rsi(close, period)
        elif ind == "ema":
            series = ta.ema(close, period)
        else:
            series = ta.sma(close, period)
        val = float(cond.get("value", 0))
        return _apply_op(series, op, val)

    if t == "price_vs_ma":
        ind = cond.get("indicator")
        period = int(cond.get("period") or DEFAULT_SMA_PERIOD)
        series = ta.ema(close, period) if ind == "ema" else ta.sma(close, period)
        return _apply_op(close, op, series)

    if t == "ma_cross":
        f = cond.get("fast")
        fp = int(cond.get("fast_period"))
        s = cond.get("slow")
        sp = int(cond.get("slow_period"))
        fs = ta.ema(close, fp) if f == "ema" else ta.sma(close, fp)
        ss = ta.ema(close, sp) if s == "ema" else ta.sma(close, sp)
        return _apply_op(fs, op, ss)

    if t == "volume":
        val = float(cond.get("value", 0))
        if cond.get("relative"):
            avg = vol.rolling(20, min_periods=1).mean()
            return _apply_op(vol, op, avg * val)
        return _apply_op(vol, op, val)

    if t == "price_level":
        val = float(cond.get("value", 0))
        return _apply_op(close, op, val)

    return pd.Series(False, index=close.index)


def _apply_op(lhs, op, rhs):
    if op == "<":
        return lhs < rhs
    if op == "<=":
        return lhs <= rhs
    if op == ">=":
        return lhs >= rhs
    if op == "=":
        return lhs == rhs
    return lhs > rhs


class RuleStrategy(Strategy):
    """A Strategy subclass that evaluates parsed entry/exit rules.

    Consumes `strategy_params` of the shape produced by `build_rules`:
    {"entry": [...], "exit": [...]}. Returns a +1/0 signal series: long when
    all entry conditions hold and no exit condition is true.
    """

    name = "builder_rules"
    label = "Natural-language rule"

    def _validate_params(self) -> None:
        if not isinstance(self.params.get("entry"), list):
            raise ValueError("RuleStrategy requires strategy_params['entry'] as a list of conditions.")

    def generate_signals(self, df):
        import pandas as pd

        entry = self.params.get("entry") or []
        exit_ = self.params.get("exit") or []
        close = df["Close"]
        vol = df["Volume"] if "Volume" in df else pd.Series(0, index=df.index)

        long_mask = None
        for cond in entry:
            m = _eval_cond(cond, df, close, vol).fillna(False)
            long_mask = m if long_mask is None else (long_mask & m)

        exit_mask = None
        for cond in exit_:
            m = _eval_cond(cond, df, close, vol).fillna(False)
            exit_mask = m if exit_mask is None else (exit_mask | m)

        out = pd.Series(0.0, index=df.index)
        if long_mask is not None:
            active = long_mask
            if exit_mask is not None:
                active = long_mask & ~exit_mask
            out[active] = 1.0
        out.iloc[0] = 0.0
        return out


_registered = False


def _ensure_registered() -> None:
    global _registered
    if not _registered:
        register_strategy(RuleStrategy)
        _registered = True


def build_rules(spec: dict) -> dict:
    """Produce the declarative rule object the backtest engine consumes.

    Returns a dict with "strategy" (a registered Strategy name), plus the
    "strategy_params" and "risk_params" fields expected by BacktestConfig.
    """
    entry = [dict(c) for c in (spec.get("entry") or [])]
    exit_ = [dict(c) for c in (spec.get("exit") or [])]
    params: dict[str, Any] = {"entry": entry, "exit": exit_}

    risk: dict[str, Any] = {}
    stop = spec.get("stop")
    target = spec.get("target")
    if stop and stop.get("pct"):
        risk["stop_loss_pct"] = float(stop["pct"])
    if target and target.get("pct"):
        risk["take_profit_pct"] = float(target["pct"])
    risk["enabled"] = bool(risk)

    _ensure_registered()

    return {
        "strategy": RuleStrategy.name,
        "strategy_params": params,
        "risk_params": risk,
    }
