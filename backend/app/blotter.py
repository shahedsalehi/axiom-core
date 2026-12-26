"""Live trade blotter + order log (feature #7).

Normalizes the order sources into one running table — the Alpaca REST order
feed (paper + live accounts) and the PaperBook strategy fills — with fill
price, filled-vs-ordered quantity, partial-fill flags and working-order
status, plus a plan-vs-execution comparison that surfaces slippage per idea
(inspired by Bloomberg EMSX).

Pure logic: every public function is defensive, never raises, and returns a
graceful empty structure (with a ``note``) when there is nothing to show or a
brokerage is not configured.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import json
from typing import Any, Callable

_TERMINAL = {
    "filled",
    "cancelled",
    "canceled",
    "expired",
    "replaced",
    "done_for_day",
    "done_for_day_replaced",
    "rejected",
    "stopped",
    "suspended",
    "pending_cancel",
    "pending_replace",
}


def _num(v: Any) -> float | None:
    try:
        if v is None or v == "":
            return None
        f = float(v)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _norm_symbol(v: Any) -> str:
    """Single normalization for every symbol across all sources."""
    return str(v or "").strip().upper()


def _iso_ts(v: Any) -> float | None:
    """ISO-8601 timestamp (or epoch seconds) -> epoch float, else None.

    Naive (no tz) timestamps are interpreted as UTC so they sort consistently
    with Z-suffixed ones."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:  # noqa: PERF203
        try:
            return float(s)
        except (TypeError, ValueError):
            return None


def _is_working(status: str) -> bool:
    return bool(status) and status not in _TERMINAL


def _default_client_factory(mode: bool) -> Any:
    """The configured Alpaca client for one mode (settings file, then env fallback)."""
    from .agent.config import AgentConfig
    from .data.alpaca import AlpacaClient

    cfg = AgentConfig()
    return AlpacaClient(
        api_key=cfg.alpaca_key_for(bool(mode)),
        secret=cfg.alpaca_secret_for(bool(mode)),
        paper=bool(mode),
    )


def _normalize_alpaca(o: dict, account: str) -> dict:
    status = str(o.get("status") or "")
    qty = _num(o.get("qty")) or 0.0
    filled_qty = _num(o.get("filled_qty")) or 0.0
    if qty <= 0:
        qty = filled_qty
    created = o.get("submitted_at") or o.get("created_at") or o.get("filled_at")
    return {
        "id": str(o.get("id") or ""),
        "client_order_id": str(o.get("client_order_id") or ""),
        "symbol": _norm_symbol(o.get("symbol")) or "?",
        "side": o.get("side") or "",
        "type": o.get("type") or "",
        "order_class": o.get("order_class"),
        "qty": qty,
        "filled_qty": filled_qty,
        "avg_fill_price": _num(o.get("filled_avg_price")),
        "limit_price": _num(o.get("limit_price")),
        "stop_price": _num(o.get("stop_price")),
        "status": status or "new",
        "commission": None,
        "created": created,
        "created_ts": _iso_ts(created),
        "working": _is_working(status),
        "partial": bool(filled_qty > 0 and qty > 0 and filled_qty < qty),
        "source": "alpaca",
        "account": account,
    }


def _normalize_paper(entry: dict) -> dict:
    qty = _num(entry.get("qty")) or 0.0
    avg = _num(entry.get("avg_cost"))
    symbol = _norm_symbol(entry.get("symbol")) or "?"
    failed = bool(entry.get("error"))
    if failed:
        status = "failed"
    elif abs(qty) > 1e-9:
        status = "filled"
    else:
        status = "flat"
    return {
        "id": "paper-" + str(entry.get("id") or ""),
        "symbol": symbol,
        "side": "buy" if qty >= 0 else "sell",
        "type": "market",
        "order_class": None,
        "qty": abs(qty),
        "filled_qty": abs(qty),
        "avg_fill_price": avg,
        "limit_price": None,
        "stop_price": None,
        "status": status,
        "commission": None,
        "created": entry.get("created_at"),
        "created_ts": _num(entry.get("created_at")),
        "working": False,
        "partial": False,
        "source": "paper",
        "account": "paper-book",
        "strategy": entry.get("strategy"),
    }


def _modes(paper: bool | None) -> list[bool]:
    if paper is None:
        return [True, False]
    return [bool(paper)]


def blotter(limit: int = 100, paper: bool | None = None, client_factory: Callable[[bool], Any] | None = None) -> dict:
    """Normalized order log across Alpaca (paper/live) and the PaperBook.

    ``limit`` caps the rows per source (and the combined result). ``paper``
    selects the Alpaca account mode: True = paper only, False = live only,
    None = both. The PaperBook snapshot is included whenever the live-only
    mode was not explicitly requested. Never raises — a failing source is
    reported in ``note`` and the other sources still render.
    """
    factory = client_factory or _default_client_factory
    rows: list[dict] = []
    notes: list[str] = []
    sources: list[str] = []
    skipped = 0

    for mode in _modes(paper):
        try:
            client = factory(mode)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"Alpaca client unavailable: {exc}")
            continue
        if not client.configured:
            notes.append(f"Alpaca {'paper' if mode else 'live'} account not configured")
            continue
        account = "paper" if mode else "live"
        try:
            fetched = client.orders(status="all", limit=limit)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"Alpaca {account} orders unavailable: {exc}")
            continue
        for o in fetched or []:
            try:
                rows.append(_normalize_alpaca(o, account))
            except Exception:  # noqa: BLE001 — skip one bad row, keep the blotter alive
                skipped += 1
        if fetched:
            sources.append(f"alpaca-{account}")

    if paper is not False:
        try:
            from .data.paper import paper_book

            entries = paper_book().list()
        except Exception as exc:  # noqa: BLE001
            notes.append(f"paper book unavailable: {exc}")
            entries = []
        for e in (entries or [])[:limit]:
            try:
                norm = _normalize_paper(e)
            except Exception:  # noqa: BLE001 — skip one bad row, keep the blotter alive
                skipped += 1
                continue
            if norm.get("status") == "flat":
                continue
            rows.append(norm)
        if entries:
            sources.append("paper-book")

    if skipped:
        notes.append(f"{skipped} invalid order/paper-book row(s) skipped")

    rows.sort(key=lambda r: (not r["working"], -(r["created_ts"] or 0)))
    rows = rows[:limit]
    working = [r for r in rows if r["working"]]
    filled = [r for r in rows if r["status"] == "filled"]
    partial = [r for r in rows if r["partial"]]

    note = None
    if not rows:
        if notes:
            note = "; ".join(notes)
        elif not sources:
            note = "No orders yet — connect Alpaca in Settings or track a paper strategy to populate the blotter."
        else:
            note = "No orders yet in the connected accounts."
    elif notes:
        note = "; ".join(notes)

    return {
        "orders": rows,
        "count": len(rows),
        "working_count": len(working),
        "filled_count": len(filled),
        "partial_count": len(partial),
        "sources": sources,
        "note": note,
    }


def plan_vs_execution(
    client_factory: Callable[[bool], Any] | None = None,
    paper: bool | None = None,
    *,
    owner: str | None = None,
) -> dict:
    """Compare intended plan orders (plan_to_orders) vs what actually filled.

    Use the execution ledger's plan/idea and broker order links for measurable
    fills. Old ideas without an idea ID can show a uniquely attributable historical
    estimate, and those estimates are excluded from summary statistics.
    Report the fill price, slippage in dollars and bps
    (entry vs fill), and the filled share. Ideas with no fill are surfaced as
    ``no_fill`` so partial / missed execution is visible. ``paper`` selects the
    Alpaca account mode: True = paper, False = live, None = both (merged).
    Market orders (no reference entry price) are reported as filled with a
    ``reason`` and counted separately in ``summary.n_market_order``. Never
    raises — missing brokerage or plans yield a graceful empty result.
    """
    from .data.alpaca import plan_to_orders

    factory = client_factory or _default_client_factory
    note = None

    try:
        from .agent.plan import plan_store

        store = plan_store()
        summaries = store.list(limit=8, owner=owner) if owner else store.list(limit=8)
        ideas: list[dict] = []
        for s in summaries:
            d = store.get(s["id"]) or {}
            for idea in (d.get("trade_plan") or []):
                ideas.append(
                    {
                        **idea,
                        "plan_id": s.get("id"),
                        "plan_date": s.get("date"),
                        "plan_title": s.get("title"),
                    }
                )
    except Exception as exc:  # noqa: BLE001
        note = f"Plans unavailable: {exc}"
        ideas = []

    intended = plan_to_orders(ideas or [], equity=100_000.0)
    meta_by_idx = {i: idea for i, idea in enumerate(ideas)}
    links = defaultdict(list)
    allowed_accounts = {"paper" if m else "live" for m in _modes(paper)}
    if any(idea.get("idea_id") for idea in ideas):
        try:
            from .portfolio.ledger import ledger_store

            for pid in {str(idea["plan_id"]) for idea in ideas if idea.get("plan_id")}:
                for linked in ledger_store().plan_orders(pid, owner=owner):
                    if linked["account_mode"] in allowed_accounts:
                        links[(pid, linked["idea_id"])].append(linked)
        except Exception as exc:  # noqa: BLE001
            links.clear()
            note = f"Execution ledger unavailable: {exc}"
    for order in intended:
        idea = meta_by_idx.get(order.get("index"))
        if idea:
            order.setdefault("plan_id", idea.get("plan_id"))
            order.setdefault("plan_date", idea.get("plan_date"))
            order.setdefault("plan_title", idea.get("plan_title"))
    rows: list[dict] = []
    summary: dict[str, Any] = {
        "ideas": len(intended),
        "filled": 0,
        "partial": 0,
        "no_fill": 0,
        "n_market_order": 0,
        "estimated": 0,
        "avg_slippage_bps": None,
    }

    fills_by_sym: dict[str, list[dict]] = {}
    broker_orders: dict[tuple[str, str, str], dict] = {}
    for mode in _modes(paper):
        try:
            client = factory(mode)
            if not client.configured:
                continue
            for o in client.orders(status="all", limit=500) or []:
                try:
                    norm = _normalize_alpaca(o, "paper" if mode else "live")
                except Exception:  # noqa: BLE001 — skip a malformed order
                    continue
                for field in ("id", "client_order_id"):
                    if norm[field]:
                        broker_orders[(norm["account"], field, norm[field])] = norm
                if (norm.get("filled_qty") or 0.0) > 0:
                    fills_by_sym.setdefault(norm["symbol"] or "?", []).append(norm)
        except Exception as exc:  # noqa: BLE001
            note = f"Fills unavailable: {exc}"

    candidates_by_order = defaultdict(dict)
    for key, order_links in links.items():
        for linked in order_links:
            account = linked["account_mode"]
            fill = (broker_orders.get((account, "id", linked["broker_order_id"]))
                    or broker_orders.get((account, "client_order_id", linked["client_order_id"])))
            if fill is None:
                try:
                    raw = json.loads(linked["raw"] or "{}")
                    if raw.get("id") and raw["id"] == linked["broker_order_id"]:
                        fill = _normalize_alpaca(raw, account)
                except (TypeError, ValueError, AttributeError):
                    pass
            if fill:
                token = (account, fill["id"] or fill["client_order_id"])
                candidates_by_order[token][key] = fill

    exact = defaultdict(lambda: defaultdict(list))
    for (account, _), candidates in candidates_by_order.items():
        if len(candidates) == 1:
            key, fill = next(iter(candidates.items()))
            exact[key][account].append(fill)

    # A legacy estimate is useful only if both sides of the pairing are unique.
    legacy_candidates = {}
    counts = Counter()
    for order in intended:
        idea = meta_by_idx.get(order.get("index")) or {}
        if owner or order.get("action") == "skip":
            continue
        sym = _norm_symbol(order.get("symbol"))
        side = str(order.get("side") or "buy").lower()
        plan_ts = _iso_ts(order.get("plan_date"))
        matches = {(f["account"], f["id"] or f["client_order_id"]): f for f in fills_by_sym.get(sym, [])
                   if (f.get("side") or "").lower() == side
                   and (plan_ts is None or (f.get("created_ts") or 0) >= plan_ts)
                   and (f["id"] or f["client_order_id"])
                   and (f["account"], f["id"] or f["client_order_id"]) not in candidates_by_order}
        counts.update(matches.keys())
        if not idea.get("idea_id") and len(matches) == 1:
            legacy_candidates[order["index"]] = next(iter(matches.items()))

    slippage_bps: list[float] = []
    comparisons = []
    compared = set()
    for order in intended:
        idea = meta_by_idx.get(order.get("index")) or {}
        key = (order.get("plan_id"), idea.get("idea_id"))
        by_account = exact.get(key) if key not in compared else None
        if by_account:
            compared.add(key)
        for actual in (list(by_account.values()) if by_account else [[]]):
            comparisons.append((order, actual))

    for order, actual in comparisons:
        entry = _num(order.get("limit_price") or (order.get("idea") or {}).get("entry"))
        sym = _norm_symbol(order.get("symbol"))
        side = str(order.get("side") or "buy")
        qty = _num(order.get("qty")) or 0.0
        idea = meta_by_idx.get(order.get("index")) or {}
        fill = None
        attribution = None
        if actual:
            filled = sum(f["filled_qty"] for f in actual)
            qty = sum(f["qty"] for f in actual)
            priced = [(f["filled_qty"], f["avg_fill_price"]) for f in actual if f["filled_qty"] > 0]
            average = (sum(q * p for q, p in priced) / filled
                       if filled and all(p is not None for _, p in priced) else None)
            if filled:
                fill = {"filled_qty": filled, "avg_fill_price": average, "account": actual[0]["account"]}
                attribution = "ledger"
                side = actual[0]["side"] or side
        elif not idea.get("idea_id") and order.get("index") in legacy_candidates:
            token, candidate = legacy_candidates[order["index"]]
            if counts[token] == 1:
                fill = candidate
                attribution = "estimated"
        if fill is None:
            rows.append(
                {
                    "symbol": sym,
                    "side": side,
                    "plan_id": order.get("plan_id"),
                    "idea_id": idea.get("idea_id"),
                    "plan_date": order.get("plan_date"),
                    "plan_title": order.get("plan_title"),
                    "idea_entry": entry,
                    "account": actual[0]["account"] if actual else None,
                    "fill_price": None,
                    "slippage": None,
                    "slippage_bps": None,
                    "filled_pct": None,
                    "status": "no_fill",
                }
            )
            summary["no_fill"] += 1
            continue

        fill_price = _num(fill.get("avg_fill_price"))
        filled_qty = _num(fill.get("filled_qty")) or 0.0
        estimated = attribution == "estimated"
        filled_pct = filled_qty / qty if qty > 0 else None
        is_partial = bool(filled_pct is not None and 0 < filled_pct < 1)
        if entry is None:
            rows.append(
                {
                    "symbol": sym,
                    "side": side,
                    "plan_id": order.get("plan_id"),
                    "idea_id": idea.get("idea_id"),
                    "plan_date": order.get("plan_date"),
                    "plan_title": order.get("plan_title"),
                    "idea_entry": None,
                    "fill_price": fill_price,
                    "slippage": None,
                    "slippage_bps": None,
                    "filled_pct": filled_pct,
                    "status": "partial" if is_partial else "filled",
                    "attribution": attribution,
                    "account": fill["account"],
                    "reason": "market order — no reference price",
                }
            )
            summary["estimated" if estimated else "filled"] += 1
            if not estimated:
                summary["n_market_order"] += 1
                summary["partial"] += int(is_partial)
            continue

        if fill_price is None:
            slip = None
            slip_bps = None
        elif side.lower() in ("buy", "long"):
            slip = fill_price - entry
            slip_bps = slip / entry * 10000.0 if entry > 0 else None
        else:
            slip = entry - fill_price
            slip_bps = slip / entry * 10000.0 if entry > 0 else None
        rows.append(
            {
                "symbol": sym,
                "side": side,
                "plan_id": order.get("plan_id"),
                "idea_id": idea.get("idea_id"),
                "plan_date": order.get("plan_date"),
                "plan_title": order.get("plan_title"),
                "idea_entry": entry,
                "fill_price": fill_price,
                "slippage": slip,
                "slippage_bps": slip_bps,
                "filled_pct": filled_pct,
                "status": "partial" if is_partial else "filled",
                "attribution": attribution,
                "account": fill["account"],
            }
        )
        summary["estimated" if estimated else "filled"] += 1
        if is_partial and not estimated:
            summary["partial"] += 1
        if slip_bps is not None and not estimated:
            slippage_bps.append(slip_bps)

    if slippage_bps:
        summary["avg_slippage_bps"] = round(sum(slippage_bps) / len(slippage_bps), 2)

    rows.sort(key=lambda r: (r["status"] == "no_fill", -(r["slippage_bps"] or 0)))
    if not rows and note is None:
        note = "No plans with trade ideas yet — run a research session / morning brief to populate plan-vs-execution."

    return {"rows": rows, "summary": summary, "note": note}
