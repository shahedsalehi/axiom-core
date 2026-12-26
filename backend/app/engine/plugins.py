"""Strategy plugin loader (feature #47).

Loads drop-in strategy files from `backend/strategies_plugins/*.py`. Each file
defines one or more `Strategy` subclasses (see app.engine.strategies.Strategy);
they are auto-registered into the global registry so the UI, engine, and agent
tools can use them with zero changes to core code.

This is the primary extension point for overnight LLM edits: drop a new
strategy file, restart (or call load_strategy_plugins()), and it is usable
immediately.

A minimal plugin file:
    from app.engine.strategies import Strategy
    class WeeklyMomentum(Strategy):
        name = "weekly_momentum"
        label = "Weekly Momentum"
        params_schema = [{"key": "lookback", "type": "int", "default": 10, "min": 2, "label": "Lookback"}]
        def generate_signals(self, df):
            import pandas as pd
            mom = df["Close"].pct_change(int(self.params.get("lookback", 10)))
            return mom.rolling(3).mean().fillna(0.0).clip(-1, 1)
"""

from __future__ import annotations

import importlib.util
import logging
import os
from pathlib import Path
from typing import Any

from ..core.io_utils import atomic_write_text
from .strategies import Strategy, register_strategy

log = logging.getLogger("axiom.strategies.plugins")

PLUGIN_DIR = Path(__file__).resolve().parent.parent.parent / "strategies_plugins"
_DEPRECATION_WARNED = False


def load_strategy_plugins(directory: Path | None = None) -> list[str]:
    """Import every *.py in the legacy strategies_plugins dir and register Strategy subclasses.

    Deprecated in favor of unified ``app.ext`` ``@strategy`` plugins verified by
    ``app.ext.verifier``. Set ``AXIOM_LEGACY_STRATEGY_PLUGINS=0`` to skip scanning.
    """
    global _DEPRECATION_WARNED
    if directory is None and os.environ.get("AXIOM_LEGACY_STRATEGY_PLUGINS", "1").strip() == "0":
        return []
    directory = Path(directory) if directory else PLUGIN_DIR
    directory.mkdir(parents=True, exist_ok=True)
    loaded: list[str] = []
    files = [p for p in sorted(directory.glob("*.py")) if not p.name.startswith("_")]
    if files and not _DEPRECATION_WARNED:
        _DEPRECATION_WARNED = True
        log.warning(
            "DEPRECATION: backend/strategies_plugins/ is legacy; migrate strategies to "
            "plugins/<slug>/ using app.ext @strategy and `axiom plugin new --template strategy`."
        )
    for path in files:
        try:
            spec = importlib.util.spec_from_file_location(f"strategies_plugins.{path.stem}", path)
            if spec is None or spec.loader is None:
                log.warning("Could not build import spec for %s", path)
                continue
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            found = 0
            for attr in vars(module).values():
                if isinstance(attr, type) and issubclass(attr, Strategy) and attr is not Strategy:
                    register_strategy(attr)
                    found += 1
                    log.info("Registered strategy plugin '%s' from %s", attr.name, path.name)
            if found:
                loaded.append(path.stem)
        except Exception:  # noqa: BLE001
            log.exception("Failed to load strategy plugin %s", path)
    return loaded


def create_plugin(symbol: str, name: str, lookback: int = 20, label: str = "") -> str:
    """Generate a strategy plugin file from a simple template (used by the
    "new strategy from symbol" scaffold, feature #50). Returns the file name."""
    import re

    symbol = str(symbol or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9.\-]{1,12}", symbol):
        raise ValueError("symbol must be letters, digits, '.' or '-' (max 12 chars)")
    name = (name or f"{symbol}_mom").strip().lower().replace(" ", "_").replace("-", "_")
    if not name:
        name = f"{symbol}_mom".lower()
    # The name becomes a filename and a class name. A slash or `..` here wrote outside
    # `strategies_plugins/`, and a quote in the label could break out of the generated
    # string literal and run as code on the next reload.
    if not re.fullmatch(r"[a-z0-9_]{1,64}", name):
        raise ValueError("plugin name must be 1-64 chars of a-z, 0-9 or _")
    label = str(label or f"{symbol} momentum").replace('"', "'").replace("\n", " ")[:120]
    plugin_path = PLUGIN_DIR / f"{name}.py"
    if plugin_path.exists():
        raise FileExistsError(f"Plugin '{name}' already exists at {plugin_path.name}")
    template = (
        '"""Auto-generated strategy plugin for {symbol} (feature #47/#50)."""\n'
        "\n"
        "from app.engine.strategies import Strategy\n"
        "\n"
        "\n"
        "class {cls}(Strategy):\n"
        '    name = "{name}"\n'
        '    label = "{label}"\n'
        '    params_schema = [\n'
        '        {{"key": "lookback", "type": "int", "default": {lookback}, "min": 2, "label": "Lookback"}},\n'
        '        {{"key": "fast", "type": "int", "default": 10, "min": 2, "label": "Fast MA"}},\n'
        '        {{"key": "slow", "type": "int", "default": 30, "min": 3, "label": "Slow MA"}},\n'
        "    ]\n"
        "\n"
        "    def generate_signals(self, df):\n"
        '        """{symbol} trend/momentum: sign of fast/slow MA cross with a\n'
        "        momentum tilt. Returns +1/-1/0 series on df.index.\"\"\"\n"
        '        fast = int(self.params.get("fast", 10))\n'
        '        slow = int(self.params.get("slow", 30))\n'
        '        lb = int(self.params.get("lookback", {lookback}))\n'
        '        fast_ma = df["Close"].rolling(fast).mean()\n'
        '        slow_ma = df["Close"].rolling(slow).mean()\n'
        '        cross = (fast_ma - slow_ma)\n'
        '        mom = df["Close"].pct_change(lb)\n'
        "        signal = cross / (slow_ma.replace(0, float(\"nan\")))\n"
        '        signal = signal.fillna(0.0) + 0.3 * mom.fillna(0.0)\n'
        "        return signal.clip(-1, 1)\n"
    ).format(symbol=symbol.upper(), name=name, label=label, cls=_camel(name), lookback=int(lookback))
    atomic_write_text(plugin_path, template)
    return plugin_path.name


def _camel(s: str) -> str:
    parts = [p for p in s.replace("_", " ").split() if p]
    return "".join(p.title() for p in parts) or "Strategy"


def list_plugins() -> list[dict[str, Any]]:
    loaded = load_strategy_plugins()
    files = [p.name for p in sorted(PLUGIN_DIR.glob("*.py")) if not p.name.startswith("_")]
    return {"plugins": files, "loaded": loaded, "dir": str(PLUGIN_DIR)}
