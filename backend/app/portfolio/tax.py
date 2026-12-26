"""US FIFO/Wash-Sale and Canadian CRA Adjusted Cost Base (ACB) / Superficial-Loss accounting."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any


def _parse_date(raw: Any) -> date:
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(float(raw), tz=timezone.utc).date()
    s = str(raw or "").strip()[:10]
    if not s:
        return datetime.now(timezone.utc).date()
    return date.fromisoformat(s)


def _fx_for(trade: dict, default_fx: float) -> float:
    explicit = trade.get("fx_rate")
    if explicit is not None and float(explicit) > 0:
        return float(explicit)
    currency = str(trade.get("currency") or "USD").upper().strip()
    if currency == "CAD":
        return 1.0
    return float(default_fx)


def _normalize_trades(trades: list[dict]) -> list[dict]:
    out: list[dict] = []
    for idx, t in enumerate(trades or []):
        sym = str(t.get("symbol") or "").upper().strip()
        side = str(t.get("side") or "").lower().strip()
        qty = abs(float(t.get("qty") or 0.0))
        price = float(t.get("price") or 0.0)
        if not sym or side not in ("buy", "sell") or qty <= 0:
            continue
        dt = _parse_date(t.get("date") or t.get("ts"))
        out.append(
            {
                **t,
                "symbol": sym,
                "side": side,
                "qty": qty,
                "price": price,
                "commission": float(t.get("commission") or 0.0),
                "_date": dt,
                "_order": idx,
            }
        )
    out.sort(key=lambda x: (x["_date"], 0 if x["side"] == "buy" else 1, x["_order"]))
    return out


def compute_us_fifo_wash_sales(trades: list[dict], *, year: int | None = None) -> dict[str, Any]:
    """Match sells FIFO and apply the IRS 30-day wash-sale rule ([-30, +30] days)."""
    norm = _normalize_trades(trades)
    lots_by_sym: dict[str, list[dict]] = {}
    buys_by_sym: dict[str, list[dict]] = {}
    for t in norm:
        if t["side"] == "buy":
            buys_by_sym.setdefault(t["symbol"], []).append(
                {"date": t["_date"], "qty": t["qty"], "order": t["_order"]}
            )

    dispositions: list[dict[str, Any]] = []
    total_realized = 0.0
    total_disallowed = 0.0
    basis_adjustments = 0.0

    for t in norm:
        sym = t["symbol"]
        if t["side"] == "buy":
            per_share_cost = t["price"] + (t["commission"] / t["qty"])
            lots_by_sym.setdefault(sym, []).append(
                {
                    "date": t["_date"],
                    "qty": t["qty"],
                    "cost": per_share_cost,
                    "order": t["_order"],
                }
            )
            continue

        remaining = t["qty"]
        proceeds_per_share = t["price"] - (t["commission"] / t["qty"])
        cost_basis = 0.0
        matched = 0.0
        sym_lots = lots_by_sym.get(sym, [])
        while remaining > 1e-9 and sym_lots:
            lot = sym_lots[0]
            take = min(remaining, lot["qty"])
            cost_basis += take * lot["cost"]
            matched += take
            lot["qty"] -= take
            remaining -= take
            if lot["qty"] <= 1e-9:
                sym_lots.pop(0)

        proceeds = matched * proceeds_per_share
        realized = proceeds - cost_basis
        wash_disallowed = 0.0
        wash_sale = False
        if realized < 0:
            sell_dt = t["_date"]
            replacement_qty = sum(
                b["qty"]
                for b in buys_by_sym.get(sym, [])
                if abs((b["date"] - sell_dt).days) <= 30 and b["order"] != t["_order"]
            )
            if replacement_qty > 0 and matched > 0:
                wash_sale = True
                wash_ratio = min(1.0, replacement_qty / matched)
                wash_disallowed = round(abs(realized) * wash_ratio, 2)
                basis_adjustments += wash_disallowed

        if year is None or t["_date"].year == year:
            total_realized += realized
            total_disallowed += wash_disallowed
            dispositions.append(
                {
                    "symbol": sym,
                    "date": t["_date"].isoformat(),
                    "qty": round(matched, 6),
                    "proceeds": round(proceeds, 2),
                    "cost_basis": round(cost_basis, 2),
                    "realized_gain_loss": round(realized, 2),
                    "wash_sale": wash_sale,
                    "disallowed_loss": wash_disallowed,
                    "taxable_gain_loss": round(realized + wash_disallowed, 2),
                }
            )

    return {
        "jurisdiction": "us",
        "method": "FIFO",
        "year": year,
        "dispositions": dispositions,
        "realized_gain_loss": round(total_realized, 2),
        "disallowed_loss": round(total_disallowed, 2),
        "adjusted_basis_delta": round(basis_adjustments, 2),
        "net_taxable_gain_loss": round(total_realized + total_disallowed, 2),
    }


def compute_ca_acb_superficial_losses(
    trades: list[dict],
    *,
    default_fx_cad_per_usd: float = 1.38,
    year: int | None = None,
) -> dict[str, Any]:
    """Compute Canadian CRA weighted-average ACB in CAD and 30-day superficial losses."""
    norm = _normalize_trades(trades)
    pools: dict[str, dict[str, float]] = {}
    buys_by_sym: dict[str, list[dict]] = {}
    for t in norm:
        if t["side"] == "buy":
            buys_by_sym.setdefault(t["symbol"], []).append({"date": t["_date"], "qty": t["qty"], "order": t["_order"]})

    dispositions: list[dict[str, Any]] = []
    total_gain_cad = 0.0
    total_denied_cad = 0.0

    for idx, t in enumerate(norm):
        sym = t["symbol"]
        fx = _fx_for(t, default_fx_cad_per_usd)
        pool = pools.setdefault(sym, {"qty": 0.0, "acb_total": 0.0})

        if t["side"] == "buy":
            total_cost_cad = (t["qty"] * t["price"] + t["commission"]) * fx
            pool["qty"] += t["qty"]
            pool["acb_total"] += total_cost_cad
            continue

        held_qty = pool["qty"]
        if held_qty <= 1e-9:
            continue
        sold_qty = min(t["qty"], held_qty)
        acb_per_unit = pool["acb_total"] / held_qty
        cost_cad = sold_qty * acb_per_unit
        proceeds_cad = (sold_qty * t["price"] - t["commission"]) * fx
        gain_cad = proceeds_cad - cost_cad
        pool["qty"] -= sold_qty
        pool["acb_total"] = max(0.0, pool["acb_total"] - cost_cad)

        superficial = False
        denied_cad = 0.0
        if gain_cad < 0:
            sell_dt = t["_date"]
            window_buys = sum(
                b["qty"]
                for b in buys_by_sym.get(sym, [])
                if abs((b["date"] - sell_dt).days) <= 30 and b["order"] != t["_order"]
            )
            # Check remaining shares held at day +30 by scanning subsequent transactions within 30 days
            qty_at_end = pool["qty"]
            for fut in norm[idx + 1 :]:
                if fut["symbol"] != sym:
                    continue
                if (fut["_date"] - sell_dt).days > 30:
                    break
                qty_at_end += fut["qty"] if fut["side"] == "buy" else -fut["qty"]
            if window_buys > 0 or qty_at_end > 1e-9:
                superficial = True
                # CRA formula: S_denied = |Loss| * min(S, B_window, Q_end) / S
                affecting = min(sold_qty, max(window_buys, qty_at_end)) if window_buys > 0 else min(sold_qty, qty_at_end)
                ratio = max(0.0, min(1.0, affecting / sold_qty)) if sold_qty > 0 else 0.0
                denied_cad = round(abs(gain_cad) * ratio, 2)
                pool["acb_total"] += denied_cad

        if year is None or t["_date"].year == year:
            total_gain_cad += gain_cad
            total_denied_cad += denied_cad
            dispositions.append(
                {
                    "symbol": sym,
                    "date": t["_date"].isoformat(),
                    "qty": round(sold_qty, 6),
                    "fx_rate": fx,
                    "proceeds_cad": round(proceeds_cad, 2),
                    "acb_cad": round(cost_cad, 2),
                    "capital_gain_cad": round(gain_cad, 2),
                    "superficial_loss": superficial,
                    "superficial_loss_denied_cad": denied_cad,
                    "net_capital_gain_cad": round(gain_cad + denied_cad, 2),
                }
            )

    net_capital_gain = total_gain_cad + total_denied_cad
    return {
        "jurisdiction": "ca",
        "method": "ACB",
        "year": year,
        "default_fx_cad_per_usd": float(default_fx_cad_per_usd),
        "dispositions": dispositions,
        "total_capital_gain_cad": round(total_gain_cad, 2),
        "superficial_loss_denied_cad": round(total_denied_cad, 2),
        "net_capital_gain_cad": round(net_capital_gain, 2),
        "taxable_capital_gain_cad": round(net_capital_gain * 0.5, 2),
    }


def build_trades_from_ledger(ledger_store: Any, *, owner: str = "") -> list[dict]:
    """Extract chronological buy/sell trade events from ``positions_ledger`` rows."""
    rows = ledger_store.list(status=None, owner=owner or None, limit=5000)
    trades: list[dict] = []
    for row in rows:
        if not row.get("tradable", True):
            continue
        sym = str(row.get("symbol") or "").upper()
        if not sym:
            continue
        extra = row.get("extra") if isinstance(row.get("extra"), dict) else {}
        currency = str(extra.get("currency") or "USD")
        opened_at = row.get("opened_at")
        closed_at = row.get("closed_at")
        qty = abs(float(row.get("qty") or 0.0))
        entry = row.get("avg_entry")
        if qty > 0 and entry is not None:
            trades.append(
                {
                    "symbol": sym,
                    "side": "buy",
                    "qty": qty,
                    "price": float(entry),
                    "date": opened_at,
                    "currency": currency,
                }
            )
        if str(row.get("status")) == "closed" and row.get("avg_exit") is not None and closed_at:
            # Closed rows keep historical qty/lots or realized_pl; reconstruct sold qty from lots if qty == 0
            sold_qty = qty
            if sold_qty <= 0:
                lots = ledger_store.lots(row["id"])
                sold_qty = sum(float(lot.get("closed_qty") or lot.get("qty") or 0.0) for lot in lots)
            if sold_qty > 0:
                trades.append(
                    {
                        "symbol": sym,
                        "side": "sell",
                        "qty": sold_qty,
                        "price": float(row["avg_exit"]),
                        "date": closed_at,
                        "currency": currency,
                    }
                )
    return trades
