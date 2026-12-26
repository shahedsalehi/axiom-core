"""RiskGuardPlugin: pre-trade/post-fill risk-rule plugin (task W5-B).

Dogfoods the marketplace's "risk rules" category via the ``trade.recorded``
event and exposes ``risk.report`` / ``risk.reset`` commands.
"""

from __future__ import annotations

from app.ext.sdk import Plugin, PluginContext, command, hook


class RiskGuardPlugin(Plugin):
    """Post-fill risk guard enforcing position, exposure and loss limits."""

    slug = "risk_guard"
    version = "1.0.0"
    description = "Post-fill risk guard: position limits, daily loss cap, concentration checks"
    permissions = ["data.read"]
    tier = "core"

    def __init__(self) -> None:
        self.ctx: PluginContext | None = None
        self._positions: dict[str, float] = {}
        self._avg_prices: dict[str, float] = {}
        self._last_prices: dict[str, float] = {}
        self._daily_pnl: float = 0.0
        self._violations: list[dict] = []

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        self._load_state()
        ctx.log.info(
            "risk_guard ready: equity=%s max_pos=%.2f max_exp=%.2f daily_loss=%.2f max_positions=%s",
            self._equity(),
            self._cfg_float("max_position_pct", 0.10),
            self._cfg_float("max_total_exposure_pct", 0.80),
            self._cfg_float("daily_loss_limit_pct", 0.03),
            self._cfg_int("max_positions", 8),
        )

    def teardown(self) -> None:
        # no-op safe: nothing to unsubscribe beyond loader-managed hooks
        self.ctx = None

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #

    def _cfg_float(self, key: str, default: float) -> float:
        try:
            if self.ctx and key in self.ctx.config:
                return float(self.ctx.config[key])
        except Exception:
            pass
        return float(default)

    def _cfg_int(self, key: str, default: int) -> int:
        try:
            if self.ctx and key in self.ctx.config:
                return int(self.ctx.config[key])
        except Exception:
            pass
        return int(default)

    def _equity(self) -> float:
        try:
            if self.ctx and "equity" in self.ctx.config:
                v = float(self.ctx.config["equity"])
                if v > 0:
                    return v
        except Exception:
            pass
        return 100_000.0

    def _state_path(self):  # type: ignore[no-untyped-def]
        assert self.ctx is not None
        return self.ctx.ensure_data_dir() / "state.json"

    def _load_state(self) -> None:
        import json

        if self.ctx is None:
            return
        path = self._state_path()
        if not path.exists():
            return
        try:
            raw = path.read_text(encoding="utf-8")
            data = json.loads(raw)
            self._positions = {str(k): float(v) for k, v in data.get("positions", {}).items()}
            self._avg_prices = {str(k): float(v) for k, v in data.get("avg_prices", {}).items()}
            self._last_prices = {str(k): float(v) for k, v in data.get("last_prices", {}).items()}
            self._daily_pnl = float(data.get("daily_pnl", 0.0))
            vr = data.get("violations_recent", [])
            if isinstance(vr, list):
                self._violations = list(vr)[-20:]
            else:
                self._violations = []
            # drop zero-quantity ghosts
            self._positions = {k: v for k, v in self._positions.items() if v != 0}
        except Exception:
            # corrupt JSON: reset with a log line and overwrite with clean state
            try:
                self.ctx.log.warning("risk_guard: corrupt state.json, resetting")
            except Exception:
                pass
            self._positions = {}
            self._avg_prices = {}
            self._last_prices = {}
            self._daily_pnl = 0.0
            self._violations = []
            try:
                path.write_text(
                    json.dumps(
                        {
                            "positions": {},
                            "avg_prices": {},
                            "last_prices": {},
                            "daily_pnl": 0.0,
                            "violations_recent": [],
                        }
                    ),
                    encoding="utf-8",
                )
            except Exception:
                pass

    def _save_state(self) -> None:
        import json

        if self.ctx is None:
            return
        try:
            path = self._state_path()
            data = {
                "positions": self._positions,
                "avg_prices": self._avg_prices,
                "last_prices": self._last_prices,
                "daily_pnl": self._daily_pnl,
                "violations_recent": self._violations[-20:],
            }
            path.write_text(json.dumps(data), encoding="utf-8")
        except Exception:
            try:
                self.ctx.log.exception("risk_guard: failed to persist state")
            except Exception:
                pass

    def _add_violation(self, rule: str, symbol: str, detail: str, severity: str = "medium") -> None:
        entry = {"rule": rule, "symbol": symbol, "detail": detail, "severity": severity}
        self._violations.append(entry)
        if len(self._violations) > 20:
            self._violations = self._violations[-20:]
        if self.ctx is None:
            return
        try:
            self.ctx.log.warning("risk violation %s symbol=%s detail=%s severity=%s", rule, symbol, detail, severity)
        except Exception:
            pass
        try:
            self.ctx.emit("risk.violation", entry)
        except Exception:
            try:
                self.ctx.log.exception("risk_guard: emit risk.violation failed for %s", rule)
            except Exception:
                pass

    def _check_rules(self, current_symbol: str) -> None:
        equity = self._equity()
        max_pos_pct = self._cfg_float("max_position_pct", 0.10)
        max_exp_pct = self._cfg_float("max_total_exposure_pct", 0.80)
        daily_limit = self._cfg_float("daily_loss_limit_pct", 0.03)
        max_pos = self._cfg_int("max_positions", 8)

        # notionals per symbol
        notionals: dict[str, float] = {}
        for sym, qty in self._positions.items():
            lp = self._last_prices.get(sym)
            if lp is None:
                lp = self._avg_prices.get(sym, 0.0)
            try:
                notionals[sym] = abs(float(qty) * float(lp))
            except Exception:
                notionals[sym] = 0.0

        total_exp = sum(notionals.values())

        for sym, notional in notionals.items():
            if notional > max_pos_pct * equity:
                self._add_violation(
                    "position_limit",
                    sym,
                    f"position {sym} notional {notional:.2f} > {max_pos_pct*100:.1f}% of equity {equity:.0f}",
                    "medium",
                )

        if total_exp > max_exp_pct * equity:
            self._add_violation(
                "exposure_limit",
                current_symbol,
                f"total exposure {total_exp:.2f} > {max_exp_pct*100:.1f}% of equity {equity:.0f}",
                "medium",
            )

        if self._daily_pnl < -daily_limit * equity:
            self._add_violation(
                "daily_loss",
                current_symbol,
                f"daily loss {self._daily_pnl:.2f} beyond {daily_limit*100:.1f}% of equity {equity:.0f}",
                "high",
            )

        distinct = len([k for k, v in self._positions.items() if v != 0])
        if distinct > max_pos:
            self._add_violation(
                "max_positions",
                current_symbol,
                f"distinct positions {distinct} > max {max_pos}",
                "medium",
            )

    # ------------------------------------------------------------------ #
    # hooks & commands
    # ------------------------------------------------------------------ #

    @hook("trade.recorded")
    def on_trade(self, payload: dict) -> None:
        try:
            symbol = str(payload.get("symbol", "")).strip() or "UNKNOWN"
            side_raw = str(payload.get("side", "")).strip().lower()
            try:
                qty = float(payload.get("qty", 0))
            except Exception:
                qty = 0.0
            try:
                price = float(payload.get("price", 0))
            except Exception:
                price = 0.0
            if qty <= 0 or price <= 0:
                # still persist state so restarts keep counting
                self._save_state()
                return

            if side_raw in ("buy", "long", "b", "bid", "buy_to_cover"):
                delta = abs(qty)
            elif side_raw in ("sell", "short", "s", "ask", "sell_short", "sell to close"):
                delta = -abs(qty)
            else:
                # unknown side: treat qty sign as delta
                delta = float(qty) if side_raw == "" else abs(qty)

            existing = float(self._positions.get(symbol, 0.0))
            avg = float(self._avg_prices.get(symbol, price))

            if existing == 0:
                new_qty = delta
                if new_qty != 0:
                    self._positions[symbol] = new_qty
                    self._avg_prices[symbol] = price
            else:
                same_dir = (existing > 0 and delta > 0) or (existing < 0 and delta < 0)
                if same_dir:
                    total_qty = existing + delta
                    # weighted average
                    try:
                        new_avg = (abs(existing) * avg + abs(delta) * price) / abs(total_qty) if total_qty != 0 else price
                    except Exception:
                        new_avg = price
                    self._positions[symbol] = total_qty
                    self._avg_prices[symbol] = new_avg
                else:
                    close_qty = min(abs(existing), abs(delta))
                    realized = 0.0
                    if existing > 0:
                        realized = close_qty * (price - avg)
                    else:
                        realized = close_qty * (avg - price)
                    self._daily_pnl += realized
                    new_qty = existing + delta
                    if new_qty == 0:
                        self._positions.pop(symbol, None)
                        self._avg_prices.pop(symbol, None)
                    elif (existing > 0 and new_qty < 0) or (existing < 0 and new_qty > 0):
                        self._positions[symbol] = new_qty
                        self._avg_prices[symbol] = price
                    else:
                        self._positions[symbol] = new_qty
                        # avg stays for remaining portion

            self._last_prices[symbol] = price
            # drop zero entries
            if symbol in self._positions and self._positions[symbol] == 0:
                self._positions.pop(symbol, None)
                self._avg_prices.pop(symbol, None)

            self._check_rules(symbol)
            self._save_state()
        except Exception as exc:  # noqa: BLE001
            try:
                if self.ctx:
                    self.ctx.log.exception("risk_guard on_trade failed: %s", exc)
            except Exception:
                pass
            try:
                self._save_state()
            except Exception:
                pass

    @command("risk.report")
    def risk_report(self, ctx: PluginContext, payload: dict) -> dict:  # noqa: ARG002
        equity = self._equity()
        positions_notionals: dict[str, float] = {}
        for sym, qty in self._positions.items():
            lp = self._last_prices.get(sym)
            if lp is None:
                lp = self._avg_prices.get(sym, 0.0)
            try:
                positions_notionals[sym] = float(abs(float(qty) * float(lp)))
            except Exception:
                positions_notionals[sym] = 0.0
        total_exp = sum(positions_notionals.values())
        total_exp_pct = float(total_exp / equity) if equity else 0.0
        config = {
            "max_position_pct": self._cfg_float("max_position_pct", 0.10),
            "max_total_exposure_pct": self._cfg_float("max_total_exposure_pct", 0.80),
            "daily_loss_limit_pct": self._cfg_float("daily_loss_limit_pct", 0.03),
            "max_positions": self._cfg_int("max_positions", 8),
            "equity": equity,
        }
        return {
            "equity_assumed": equity,
            "positions": positions_notionals,
            "total_exposure_pct": total_exp_pct,
            "daily_pnl_approx": float(self._daily_pnl),
            "violations_recent": list(self._violations[-20:]),
            "config": config,
        }

    @command("risk.reset")
    def risk_reset(self, ctx: PluginContext, payload: dict) -> dict:  # noqa: ARG002
        self._positions.clear()
        self._avg_prices.clear()
        self._last_prices.clear()
        self._daily_pnl = 0.0
        self._violations.clear()
        if self.ctx is not None:
            try:
                path = self._state_path()
                if path.exists():
                    path.unlink()
            except Exception:
                pass
        return {"ok": True}


# Alias to satisfy task's class-name mention while entrypoint uses RiskGuardPlugin
RiskGuard = RiskGuardPlugin
