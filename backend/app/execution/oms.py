"""The execution service (OMS): the only place an order is created.

Before this module, four paths built orders (`execute-plan`, `buy-morning-brief`, the agent's
broker tools, the portfolio page) with different sizing, no shared gate and no idempotency.
They disagreed, and the cheapest one won.

The rules here are the plan's (§3.7), in order:

1. fail closed — no equity, no order (never a guessed NAV);
2. refuse a short sale or anything beyond single-leg long options (§8.3);
3. size from the **risk budget** (deterministic, never the model);
4. `policy.check` + the pre-trade risk gate;
5. the weekly count is a **soft** pace signal — it warns and asks for a reason, never blocks;
6. cash accounts: read buying power before every send and never assume unsettled proceeds;
7. market hours, tradability, quote sanity, option spread;
8. build the order (gtc, client_order_id, bracket/oto);
9. write the ledger row + order row *before* sending, so a crash cannot orphan a fill.

Every refusal returns a machine-readable `reason` plus the checks that produced it, because
"why would it not place" is the question a trader asks at 09:31.
"""

from __future__ import annotations

import hashlib
import logging
import time
from typing import Any

from ..portfolio import policy as policy_mod
from ..portfolio.ledger import LedgerStore, ledger_store
from ..portfolio.allocation import snapshot
from . import state as exec_state

log = logging.getLogger("axiom.execution.oms")

BUY, SELL = "buy", "sell"


def _f(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        f = float(value)
        return f if f == f and f not in (float("inf"), float("-inf")) else None
    except (TypeError, ValueError):
        return None


def _week_start(now: float | None = None) -> float:
    """Monday 00:00 local time — the pace window the owner thinks in."""
    t = time.localtime(now or time.time())
    monday = time.mktime(
        (t.tm_year, t.tm_mon, t.tm_mday - (t.tm_wday % 7), 0, 0, 0, 0, 0, -1)
    )
    return monday


def trades_this_week(ledger: LedgerStore, owner: str = "", policy: dict | None = None) -> int:
    """Trades actually transacted this week (Mon-Sun), not rows that happen to exist.

    Review #2 F21: the old count included pending and broker-rejected rows and ignored
    discretionary exits, which `cadence` says count. Entries are counted when they **fill**; a
    trim/close counts once when it fills. With no order rows at all (a legacy book) it falls back
    to positions opened this week so the pace signal is never silently zero.
    """
    start = _week_start()
    pol = policy_mod.normalize(policy) if policy else policy_mod.normalize(None)
    count_exits = bool((pol.get("cadence") or {}).get("count_discretionary_exits", True))
    rows = ledger.orders_since(start, owner=owner)
    entries = 0
    exits = 0
    for order in rows:
        role = str(order.get("role") or "")
        status = str(order.get("status") or "")
        filled = float(order.get("filled_qty") or 0) > 0 or status in ("filled", "partially_filled")
        if not filled:
            continue
        at = float(order.get("filled_at") or order.get("submitted_at") or 0)
        if at < start:
            continue
        if role == "entry":
            entries += 1
        elif role in ("exit", "trim", "close"):
            exits += 1
    if entries == 0 and exits == 0:
        for row in ledger.list(status="all", owner=owner or None, limit=1000):
            if not row.get("tradable", True) or row.get("broker") != "alpaca":
                continue
            if (_f(row.get("opened_at")) or 0.0) >= start:
                entries += 1
    return entries + (exits if count_exits else 0)


def open_risk_pct(ledger: LedgerStore, equity: float, owner: str = "") -> float:
    """Sum of (entry − stop) × qty over open tradable rows, as % of NAV."""
    if not equity:
        return 0.0
    risk = 0.0
    for row in ledger.list(status="open", owner=owner or None, limit=1000):
        if not row.get("tradable", True):
            continue
        entry = _f(row.get("avg_entry")) or _f(row.get("entry_plan"))
        stop = _f(row.get("stop_plan"))
        qty = abs(_f(row.get("qty")) or 0.0)
        if entry and stop and qty:
            risk += abs(entry - stop) * qty
    return round(risk / equity * 100.0, 3)


def _atr14(symbol: str) -> float | None:
    """ATR(14) from the bar cache. None when unavailable — never invented (Q2-5)."""
    try:
        from ..data.local_cache import LocalCache

        df = LocalCache().load(symbol)
        if df is None or len(df) < 15:
            return None
        high = df["High"] if "High" in df else df["Close"]
        low = df["Low"] if "Low" in df else df["Close"]
        close = df["Close"]
        prev = close.shift(1)
        tr = (high - low).to_frame("a").join((high - prev).abs().to_frame("b")).join((low - prev).abs().to_frame("c")).max(axis=1)
        atr = tr.rolling(14).mean().iloc[-1]
        return float(atr) if atr == atr and atr > 0 else None
    except Exception:  # noqa: BLE001
        return None


_EARNINGS_CACHE: dict[str, tuple[float, int | None]] = {}
_EARNINGS_TTL = 6 * 3600


def _earnings_days(symbol: str) -> int | None:
    """Days to earnings, cached for 6 h; skipped entirely under AXIOM_SKIP_EARNINGS_LOOKUP."""
    import os

    if str(os.environ.get("AXIOM_SKIP_EARNINGS_LOOKUP") or "") == "1":
        return None
    now = time.time()
    cached = _EARNINGS_CACHE.get(symbol)
    if cached and now - cached[0] < _EARNINGS_TTL:
        return cached[1]
    try:
        from ..portfolio.context import earnings_map

        value = earnings_map([symbol]).get(str(symbol).upper())
    except Exception:  # noqa: BLE001
        value = None
    _EARNINGS_CACHE[symbol] = (now, value)
    return value


def _facts(symbol: str, entry: float | None, stop: float | None, *, want_earnings: bool = True) -> dict:
    """The two deterministic inputs the policy gate must not take from the model."""
    facts: dict = {"stop_atr": None, "earnings_in_days": None, "atr": None}
    try:
        facts["atr"] = _atr14(symbol)
    except Exception:  # noqa: BLE001
        facts["atr"] = None
    if facts["atr"] and entry and stop and entry != stop:
        facts["stop_atr"] = round(abs(float(entry) - float(stop)) / facts["atr"], 3)
    if want_earnings:
        try:
            facts["earnings_in_days"] = _earnings_days(symbol)
        except Exception:  # noqa: BLE001
            facts["earnings_in_days"] = None
    return facts


def order_key(*parts: Any) -> str:
    """Deterministic idempotency key. Same idea + same plan ⇒ same broker order id."""
    raw = "|".join(str(p) for p in parts)
    return "axm-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def _entry_order(idea: dict, sized: dict, symbol: str, *, stop: float | None, target: float | None) -> dict:
    """The order instruction for a stock/ETF entry (never a bare stop_price on a market buy)."""
    instrument = sized.get("instrument") or "stock"
    entry = _f(idea.get("entry"))
    if instrument.startswith("option"):
        premium = _f(idea.get("premium")) or _f(idea.get("entry"))
        return {
            "symbol": symbol,
            "qty": sized["contracts"],
            "order_type": "limit",
            "limit_price": premium,
            "time_in_force": "gtc",
        }
    qty = sized["qty"]
    if entry is not None:
        order = {"symbol": symbol, "qty": qty, "order_type": "limit", "limit_price": entry}
        if stop is not None and target is not None:
            order.update({"order_class": "bracket", "stop_loss": stop, "take_profit": target})
        elif stop is not None:
            order.update({"order_class": "oto", "stop_loss": stop})
        elif target is not None:
            order.update({"order_class": "oto", "take_profit": target})
        return order
    order = {"symbol": symbol, "qty": qty, "order_type": "market"}
    if stop is not None:
        order.update({"order_class": "oto", "stop_loss": stop})
    elif target is not None:
        order.update({"order_class": "oto", "take_profit": target})
    return order


def _refuse(reason: str, *, stage: str, checks: list | None = None, **extra) -> dict:
    return {"status": "refused", "reason": reason, "stage": stage, "checks": checks or [], **extra}


def submit(
    idea: dict,
    *,
    client=None,
    ledger: LedgerStore | None = None,
    policy: dict | None = None,
    account_mode: str = "paper",
    equity: float | None = None,
    owner: str = "",
    actor: str = "user",
    reason: str = "",
    dry_run: bool = False,
    size_multiplier: float = 1.0,
    queue_if_closed: bool = False,
    risk_nav: float | None = None,
    account_equity: float | None = None,
    intent_id: str = "",
) -> dict:
    """Size, gate and (unless ``dry_run``) place one idea. Never raises for a refusal."""
    store = ledger or ledger_store()
    pol = policy or policy_mod.load(owner)
    # The stance is today's expression of the policy: Defense tightens the bands and halves the
    # risk budget (review #2 Q2-7), so it is applied here rather than merely displayed.
    from ..portfolio import stance as stance_mod

    pol = stance_mod.apply_to_policy(pol, owner)
    size_multiplier = float(size_multiplier or 1.0) * stance_mod.current_multiplier(owner)
    symbol = str(idea.get("symbol") or "").upper().strip()
    if not symbol:
        return _refuse("an idea needs a symbol", stage="validate")

    from .day_risk import is_day_sleeve

    if is_day_sleeve(idea):
        return _refuse("Day entries require verified session risk and remain in simulation.", stage="day_risk")

    if client is None:
        from ..data.alpaca import make_client

        client = make_client(paper=(account_mode != "live"))

    # --- 1. halt / live arming -----------------------------------------------------
    st = exec_state.state(owner)
    if st["halted"]:
        return _refuse(
            f"trading is halted: {st.get('halt_reason') or 'kill switch'}",
            stage="halt",
            halt=st,
        )
    if account_mode == "live":
        try:
            from ..agent.config import AgentConfig

            if not AgentConfig().alpaca_live_enabled():
                return _refuse(
                    "live trading is disabled in settings (alpaca_live_enabled)",
                    stage="live_gate",
                )
        except Exception:  # noqa: BLE001 — fail closed
            return _refuse("could not confirm that live trading is enabled", stage="live_gate")
        is_armed, why = exec_state.armed(owner)
        if not is_armed:
            return _refuse(f"live trading is not armed: {why}", stage="live_gate")

    # --- 2. instrument rules ------------------------------------------------------
    instrument = policy_mod.instrument_of(idea, pol)
    allowed, why = policy_mod.instrument_allowed(pol, instrument)
    if not allowed:
        return _refuse(why, stage="instrument")
    if str(idea.get("side") or "long").lower() in ("short", "sell"):
        return _refuse(
            "short selling is disabled — express a bearish view as an inverse ETF or a long put",
            stage="instrument",
        )

    # --- 2b. options: deterministic contract selection ---------------------------
    order_symbol = symbol
    if instrument.startswith("option"):
        option = idea.get("option") if isinstance(idea.get("option"), dict) else {}
        occ = str(idea.get("occ") or option.get("occ") or "").upper()
        premium = _f(idea.get("premium")) or _f(option.get("premium"))
        if not occ or not premium:
            from .options import apply_contract, resolve_option_idea

            resolved = resolve_option_idea(idea, client, pol)
            if not resolved.get("ok"):
                return _refuse(
                    resolved.get("reject_reason") or "no usable option contract",
                    stage="option_chain",
                )
            idea = apply_contract(idea, resolved["contract"])
            occ = str(idea.get("occ") or "").upper()
            premium = _f(idea.get("premium"))
        if not occ:
            return _refuse("an option idea needs an OCC contract symbol", stage="instrument")
        # The order goes to the CONTRACT, never to the underlying.
        order_symbol = occ
        symbol_for_quote = str(idea.get("underlying") or symbol).upper()
    else:
        symbol_for_quote = symbol

    # --- 3. equity, fail closed ---------------------------------------------------
    if equity is None:
        try:
            account = client.account()
            equity = _f(account.get("equity"))
        except Exception as exc:  # noqa: BLE001
            return _refuse(f"cannot read the broker account: {exc}", stage="account")
    if not equity or equity <= 0:
        return _refuse("the broker returned no positive account equity", stage="account")

    # A live quote is needed for a market-entry idea (sizing) and for the sanity check.
    last = None
    try:
        q = client.quote(symbol_for_quote) or {}
        last = _f(q.get("last")) or _f(q.get("ask")) or _f(q.get("bid"))
    except Exception:  # noqa: BLE001
        last = None

    rows = store.list(status="open", owner=owner or None, limit=1000)
    # Two NAVs (review #2 §4.1): the household NAV the risk budget is measured against, and the
    # tradable account that must fund the position. Defaulting to Alpaca equity made core rows
    # read as hundreds of percent of NAV.
    from ..portfolio.nav import nav_for_sizing

    account_equity = float(account_equity if account_equity is not None else equity)
    if risk_nav is None:
        nav = nav_for_sizing(rows, account_equity=account_equity, policy=pol, marks={symbol: last} if last else None)
        risk_nav = float(nav["risk_nav"] or account_equity)
    else:
        risk_nav = float(risk_nav)
    # --- 4. size from the risk budget ---------------------------------------------
    premium = _f(idea.get("premium"))
    if premium is None and isinstance(idea.get("option"), dict):
        premium = _f(idea["option"].get("premium"))
    sized = policy_mod.size_position(
        pol,
        idea,
        risk_nav,
        price=last,
        premium=premium,
        account_equity=account_equity,
        risk_multiplier=float(size_multiplier or 1.0),
    )
    if sized.get("reject_reason"):
        return _refuse(sized["reject_reason"], stage="size", size=sized)
    if float(size_multiplier or 1.0) != 1.0 and (sized.get("qty") or sized.get("contracts") or 0) < 1:
        return _refuse(
            "a fractional size multiplier leaves less than one share/contract",
            stage="size",
            size=sized,
        )

    stop = _f(idea.get("stop"))
    target = _f(idea.get("target"))
    if target is None and isinstance(idea.get("targets"), list) and idea["targets"]:
        first = idea["targets"][0]
        target = _f(first.get("price") if isinstance(first, dict) else first)

    # --- 5. context for the gate --------------------------------------------------
    snap = snapshot(rows, equity=risk_nav, policy=pol)
    bucket_after = float(snap["buckets"].get(sized["bucket"], {}).get("pct") or 0.0) + float(
        sized.get("position_pct_nav") or 0.0
    )
    # Q2-5: compute the facts the gate uses from data, not from the idea's text. A model that moves
    # a stop cannot move the ATR with it, and an invented earnings date is replaced.
    require = set(((pol.get("risk") or {}).get("require_verified_facts_for") or []))
    facts = _facts(
        symbol_for_quote,
        _f(idea.get("entry")),
        stop,
        want_earnings=(sized.get("bucket") in require or idea.get("earnings_in_days") is None),
    )
    idea.setdefault("computed", {})
    idea["computed"].update({"atr": facts.get("atr"), "stop_atr": facts.get("stop_atr"), "earnings_in_days": facts.get("earnings_in_days")})
    rr = None
    if _f(idea.get("entry")) and stop and target:
        try:
            rr = abs(float(target) - float(idea["entry"])) / abs(float(idea["entry"]) - float(stop))
        except (TypeError, ValueError, ZeroDivisionError):
            rr = None
    proposal = {
        **sized,
        "symbol": symbol,
        "side": "long",
        "rr": rr if rr is not None else _f(idea.get("rr")),
        "stop_atr": facts.get("stop_atr") if facts.get("stop_atr") is not None else _f(idea.get("stop_atr")),
        "earnings_in_days": (
            facts.get("earnings_in_days")
            if facts.get("earnings_in_days") is not None
            else _f(idea.get("earnings_in_days"))
        ),
        "facts_verified": (
            True
            if instrument.startswith("option")
            else bool(facts.get("stop_atr") is not None or facts.get("earnings_in_days") is not None)
        ),
        "bucket_after_pct": bucket_after,
        "open_risk_after_pct": open_risk_pct(store, risk_nav, owner) + float(sized.get("risk_pct_nav") or 0.0),
        "trades_this_week": trades_this_week(store, owner),
        "earnings_idea": bool(idea.get("earnings_idea")),
    }
    verdict = policy_mod.check(pol, proposal, {"equity": risk_nav, "trades_this_week": proposal["trades_this_week"]})
    if not verdict["pass"]:
        blocking = [c for c in verdict["checks"] if c["severity"] == "block" and c["status"] == "fail"]
        return _refuse(
            "; ".join(c["message"] for c in blocking) or "blocked by the portfolio policy",
            stage="policy",
            checks=verdict["checks"],
            size=sized,
        )

    # --- 6. cash + market hours + quote sanity ------------------------------------
    if str((pol.get("account") or {}).get("type")) == "cash":
        same_session = int((pol.get("account") or {}).get("max_open_entries_same_session", 2))
        # Count *entry orders* submitted today, not ledger rows: `broker_order_id` is not a
        # ledger column (review #2 F10), and same-session entries are still `pending`.
        placed_today = store.entry_orders_today(owner)
        if placed_today >= same_session:
            return _refuse(
                f"a cash account has already opened {placed_today} entries in the last session "
                f"(limit {same_session}); the next entry waits for settlement",
                stage="cash",
            )
        # Cash buying power does not recycle within the session, so read it *now* rather than
        # reusing the equity fetched earlier (plan P2-10).
        try:
            buying_power = _f((client.account() or {}).get("buying_power"))
        except Exception:  # noqa: BLE001
            buying_power = None
        notional = _f(sized.get("position_dollars")) or 0.0
        if buying_power is not None and notional > buying_power:
            return _refuse(
                f"waiting for settlement: this order needs ${notional:,.0f} but buying power is "
                f"${buying_power:,.0f}",
                stage="cash",
                buying_power=buying_power,
            )
    try:
        clock = client.clock() or {}
        if clock and clock.get("is_open") is False and not idea.get("allow_closed"):
            if queue_if_closed:
                return {
                    "status": "queued",
                    "reason": "the market is closed — queued for the 09:35 order window",
                    "symbol": order_symbol,
                    "size": sized,
                    "checks": verdict["checks"],
                    "paper": account_mode != "live",
                }
            return _refuse("the market is closed — the order will be queued at the next open", stage="hours")
    except Exception:  # noqa: BLE001 — clock unavailable is not a hard stop
        pass

    entry = _f(idea.get("entry"))
    if last and entry and not instrument.startswith("option") and abs(entry - last) / last > 0.10:
        return _refuse(
            f"the idea's entry {entry:.2f} is more than 10% from the last trade {last:.2f} — refresh the idea",
            stage="quote",
        )
    if instrument.startswith("option"):
        spread = _f(idea.get("spread_pct"))
        max_spread = float((pol.get("instruments") or {}).get("options_max_spread_pct", 8.0))
        if spread is not None and spread > max_spread:
            return _refuse(f"the option spread is {spread:g}% (limit {max_spread:g}%)", stage="quote")
        dte = _f(idea.get("dte"))
        lo = float((pol.get("instruments") or {}).get("options_min_dte", 21))
        hi = float((pol.get("instruments") or {}).get("options_max_dte", 75))
        if dte is None:
            # A manually supplied OCC symbol carries its expiry; do not let `dte` being
            # absent skip the 21-75 day rule.
            try:
                from ..portfolio.context import dte_from_occ

                dte = dte_from_occ(str(order_symbol or symbol))
            except Exception:  # noqa: BLE001
                dte = None
        if dte is not None and not (lo <= dte <= hi):
            return _refuse(f"{int(dte)} DTE is outside the {lo:g}-{hi:g} day window", stage="quote")

    order = _entry_order(idea, sized, order_symbol, stop=stop, target=target)
    cid = order_key(idea.get("plan_id") or "", idea.get("idea_id") or "", symbol, "open", sized.get("qty") or sized.get("contracts"))

    preview = {
        "symbol": symbol,
        "instrument": instrument,
        "bucket": sized["bucket"],
        "qty": sized.get("qty"),
        "contracts": sized.get("contracts"),
        "risk_dollars": sized.get("risk_dollars"),
        "risk_pct_nav": sized.get("risk_pct_nav"),
        "position_pct_nav": sized.get("position_pct_nav"),
        "binding_cap": sized.get("binding_cap"),
        "size": sized,
        "rr": proposal.get("rr"),
        "order": order,
        "client_order_id": cid,
        "checks": verdict["checks"],
        "warnings": verdict["warnings"],
        "equity": float(equity),
        "account_mode": account_mode,
        "paper": account_mode != "live",
    }
    if dry_run:
        return {"status": "dry_run", **preview}

    # --- 7. live notional/order limits -------------------------------------------
    if account_mode == "live":
        max_notional = _f(st.get("live_max_order_notional"))
        notional = (sized.get("position_dollars") or 0.0)
        if max_notional and notional > max_notional:
            return _refuse(
                f"the order is ${notional:,.0f}, above the live notional limit ${max_notional:,.0f}",
                stage="live_limit",
            )
        max_orders = st.get("live_max_orders_per_day")
        if max_orders and exec_state.orders_today(owner) >= int(max_orders):
            return _refuse(f"the live daily order limit ({max_orders}) is used up", stage="live_limit")

    # --- 8. ledger row BEFORE the send -------------------------------------------
    # `reuse=True` attaches an *add* to the held position; the quantity changes only when the
    # order fills (`add_fill`), never on submit (review #2 F5). A new position starts at qty 0
    # and `pending`, so open risk cannot count an order that has not filled.
    row = store.open(
        symbol=order_symbol,
        qty=0.0,
        avg_entry=None,
        bucket=sized["bucket"],
        broker="alpaca",
        account_mode=account_mode,
        tradable=True,
        plan_id=str(idea.get("plan_id") or ""),
        session_id=str(idea.get("session_id") or ""),
        idea_id=str(idea.get("idea_id") or ""),
        setup_type=str(idea.get("setup_type") or ""),
        thesis=str(idea.get("thesis") or "")[:2000],
        invalidation=str(idea.get("invalidation") or "")[:1000],
        entry_plan=entry,
        stop_plan=stop,
        target_plan=target,
        horizon_days=int(_f(idea.get("horizon_days"))) if _f(idea.get("horizon_days")) else None,
        owner_user=owner,
        status="pending",
        reuse=True,
        extra={
            "instrument": instrument,
            "contracts": sized.get("contracts"),
            "premium": premium,
            "occ": str(idea.get("occ") or ""),
            "targets": idea.get("targets") or [],
            "approval_reason": reason,
            "approved_by": actor,
        },
    )
    store.add_order(
        row["id"], cid, role="entry", qty=float(sized.get("qty") or sized.get("contracts") or 0),
        price=order.get("limit_price"), plan_id=str(idea.get("plan_id") or ""),
        idea_id=str(idea.get("idea_id") or ""),
    )
    store.record_event(row["id"], "submitted", {"order": order, "cid": cid, "actor": actor})
    is_new_pending = str(row.get("status") or "") == "pending" and float(row.get("qty") or 0) <= 0

    try:
        placed = client.place_order(
            symbol=order["symbol"],
            qty=order["qty"],
            side=BUY,
            order_type=order.get("order_type", "market"),
            time_in_force=order.get("time_in_force", "gtc"),
            limit_price=order.get("limit_price"),
            take_profit=order.get("take_profit"),
            stop_loss=order.get("stop_loss"),
            order_class=order.get("order_class"),
            client_order_id=cid,
        )
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if is_new_pending:
            store.update(row["id"], status="cancelled")
        store.record_event(row["id"], "error", {"error": text[:1000]})
        if "422" in text and "client_order_id" in text:
            return {
                "status": "already_submitted",
                "reason": "this exact order was already sent (duplicate client_order_id)",
                "ledger_id": row["id"],
                **preview,
            }
        return _refuse(f"the broker rejected the order: {text}", stage="broker", ledger_id=row["id"], size=sized)

    filled = str(placed.get("status") or "") == "filled"
    store.add_order(
        row["id"],
        cid,
        role="entry",
        qty=float(order["qty"]),
        price=order.get("limit_price"),
        status=str(placed.get("status") or "accepted"),
        broker_order_id=str(placed.get("id") or ""),
        raw=placed,
    )
    if filled:
        store.add_fill(row["id"], float(order["qty"]), placed.get("filled_avg_price") or order.get("limit_price"))
        store.mark_filled(cid, filled_qty=float(order["qty"]), price=placed.get("filled_avg_price"))
    # Record the broker's child legs (stop/target) by their REAL ids. Bracket legs get
    # broker-generated ids, so without this row a stop-out can never be attributed back (F6).
    _record_legs(store, row["id"], placed, float(order["qty"]))
    # Q3-2: more than one target needs one OCO per tranche; a bracket has a single TP leg.
    # Run after the bracket legs are recorded, or the cancelled legs look live in the ledger.
    if filled and len(idea.get("targets") or []) > 1:
        try:
            from .scaleouts import arm

            arm(store.get(row["id"]) or row, idea.get("targets") or [], client=client, ledger=store, intent_id=intent_id)
        except Exception as exc:  # noqa: BLE001 — scale-outs are an enhancement, not a precondition
            log.warning("could not arm scale-outs for %s: %s", row["id"], exc)
    store.record_event(row["id"], "placed", {"order_id": placed.get("id"), "status": placed.get("status")})
    if account_mode == "live":
        exec_state.note_order(owner)

    return {
        "status": "placed",
        "ledger_id": row["id"],
        "order_id": placed.get("id"),
        "order_status": placed.get("status"),
        **preview,
    }


def _broker_position_qty(client, symbol: str) -> float | None:
    """Broker-held quantity for a symbol; None when the broker cannot answer.

    The ledger is a record of intent and fills, not proof that the broker still holds the
    position. A stale row (a deleted paper position, a manual close at the broker) used to let
    a trim/close send a SELL into an empty account — which Alpaca paper accepted as a short.
    """
    reader = getattr(client, "positions", None)
    if reader is None:
        return None
    rows = reader() or []
    wanted = str(symbol or "").upper()
    for position in rows:
        if str(position.get("symbol") or "").upper() == wanted:
            return abs(_f(position.get("qty")) or 0.0)
    return 0.0


def _position_check(client, symbol: str, needed: float, action: str) -> str:
    """'' when the broker holds enough, otherwise a refusal reason. Never guesses."""
    try:
        held = _broker_position_qty(client, symbol)
    except Exception as exc:  # noqa: BLE001
        return f"could not read the broker's positions, refusing to {action} blind: {exc}"
    if held is None:
        return f"the broker did not expose positions, refusing to {action} blind"
    if held <= 0:
        return (
            f"the broker holds no position in {symbol}; the ledger row is stale. "
            "Run a portfolio sync before sending an exit."
        )
    if needed > 0 and held + 1e-9 < needed:
        return (
            f"the broker holds {held:g} {symbol} but this exit is for {needed:g}; "
            "run a portfolio sync before sending it"
        )
    return ""


_DEAD_ORDER_STATUSES = {
    "canceled",
    "cancelled",
    "done_for_day",
    "expired",
    "filled",
    "rejected",
    "replaced",
}


def _live_orders(client, symbol: str = "") -> list[dict]:
    """Open orders for a symbol with bracket/OCO children flattened.

    ``GET /v2/orders`` (and the fake broker) hide a bracket's stop/target inside the
    parent's ``legs`` array unless ``nested=true`` is requested. Reading only the top
    level therefore concluded "this position has no protection" on the desk's default
    order shape, and the guard would place a second stop. Children are also returned
    as top-level rows by some brokers, so results are de-duplicated by order id.

    Raises when the order book cannot be read. An unreadable book is **unknown**, never
    "no legs": callers must refuse a money operation rather than act blind.
    """
    wanted = str(symbol or "").upper()
    attempts = [{"status": "open", "limit": 500, "nested": True}]
    if wanted:
        attempts.append({"status": "all", "limit": 500, "symbol": wanted, "nested": True})
    errors: list[Exception] = []
    rows: list[dict] = []
    for kwargs in attempts:
        try:
            try:
                batch = client.orders(**kwargs) or []
            except TypeError:  # an adapter that predates the `nested` argument
                fallback = dict(kwargs)
                fallback.pop("nested", None)
                batch = client.orders(**fallback) or []
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
            continue
        rows.extend(batch)
    if errors and len(errors) == len(attempts):
        raise errors[-1]

    out: list[dict] = []
    seen: set[str] = set()
    for parent in rows:
        parent_symbol = str(parent.get("symbol") or "").upper()
        children = parent.get("legs") or []
        for order in children or [parent]:
            oid = str(order.get("id") or "")
            if oid and oid in seen:
                continue
            if str(order.get("status") or "open").lower() in _DEAD_ORDER_STATUSES:
                continue
            sym = str(order.get("symbol") or parent_symbol).upper()
            if wanted and sym != wanted:
                continue
            if oid:
                seen.add(oid)
            out.append(
                {
                    **order,
                    "symbol": sym,
                    "order_class": order.get("order_class") or parent.get("order_class") or "",
                    "parent_id": parent.get("id"),
                }
            )
    return out


def _protective_legs(client, symbol: str) -> list[dict]:
    """Open SELL-side protective orders for a symbol (stop or target legs).

    ``_live_orders`` raises when the broker cannot be read; do not swallow that here.
    """
    out: list[dict] = []
    for order in _live_orders(client, symbol):
        if str(order.get("side") or "").lower() != SELL:
            continue
        order_type = str(order.get("type") or "").lower()
        if order.get("stop_price") or order.get("limit_price") or order_type.startswith(("stop", "limit")):
            out.append(order)
    return out


def _record_legs(store: LedgerStore, ledger_id: str, placed: dict, qty: float) -> None:
    """Persist the broker's child legs so their fills can be attributed later (F6)."""
    legs = placed.get("legs") if isinstance(placed, dict) else None
    if not legs:
        return
    for index, leg in enumerate(legs or []):
        role = "stop" if leg.get("stop_price") or str(leg.get("type")).startswith("stop") else "target"
        cid = str(leg.get("client_order_id") or f"leg-{placed.get('id')}-{index}")
        try:
            store.add_order(
                ledger_id,
                cid,
                role=role,
                qty=float(leg.get("qty") or qty),
                price=leg.get("stop_price") or leg.get("limit_price"),
                status=str(leg.get("status") or "new"),
                broker_order_id=str(leg.get("id") or ""),
                raw=leg,
            )
        except Exception:  # noqa: BLE001
            pass


def _rearm_protection(
    store: LedgerStore,
    row: dict,
    qty: float,
    *,
    client,
    intent_id: str = "",
    include_target: bool = True,
) -> dict:
    """Re-place the stop (and target, when planned) for ``qty`` shares.

    Used after a cancelled leg and a failed sell: cancelling protection is the first step of a
    trim/close, so the failure path must put it back or the position sits naked. Returns
    ``{ok, role, order, error}`` and never raises — the caller reports the failure.
    """
    ledger_id = str(row.get("id") or "")
    symbol = str(row.get("symbol") or "").upper()
    stop = _f(row.get("stop_plan"))
    target = _f(row.get("target_plan")) if include_target else None
    if not ledger_id or not symbol or qty <= 0:
        return {"ok": False, "role": "", "order": None, "error": "nothing to protect"}
    if stop is None:
        return {"ok": False, "role": "", "order": None, "error": "the ledger row has no planned stop"}

    attempts: list[tuple[str, float | None]] = []
    if target is not None:
        attempts.append(("oco", target))
    attempts.append(("stop", None))
    last_error = ""
    for kind, level in attempts:
        cid = order_key(ledger_id, f"restore_{kind}", qty, intent_id or "")
        kwargs: dict[str, Any] = {
            "symbol": symbol,
            "qty": qty,
            "side": SELL,
            "time_in_force": "gtc",
            "client_order_id": cid,
        }
        if kind == "oco" and level is not None:
            kwargs.update(
                order_type="limit",
                limit_price=level,
                stop_loss=stop,
                take_profit=level,
                order_class="oco",
            )
        else:
            kwargs.update(order_type="stop", stop_price=stop)
        role = "target" if kind == "oco" else "stop"
        # Record before sending (the same rule as the entry path) so a crash cannot orphan a fill.
        store.add_order(
            ledger_id,
            cid,
            role=role,
            qty=qty,
            price=level if level is not None else stop,
            status="submitting",
        )
        try:
            placed = client.place_order(**kwargs) or {}
        except Exception as exc:  # noqa: BLE001 - try the simpler shape next
            last_error = str(exc)
            store.add_order(ledger_id, cid, role=role, qty=qty, status="rejected", raw={"error": str(exc)})
            continue
        store.add_order(
            ledger_id,
            cid,
            role=role,
            qty=qty,
            price=level if level is not None else stop,
            status=str(placed.get("status") or "new"),
            broker_order_id=str(placed.get("id") or ""),
            raw=placed,
        )
        _record_legs(store, ledger_id, placed, qty)
        store.record_event(ledger_id, "protection_restored", {"role": role, "qty": qty, "stop": stop})
        return {"ok": True, "role": role, "order": placed, "error": ""}
    return {"ok": False, "role": "", "order": None, "error": last_error or "no protective order was accepted"}


def _last_fill_price(client, symbol: str, side: str = "sell") -> float | None:
    """The most recent fill price for a symbol/side, if the broker exposes activities."""
    try:
        fills = client.activities("FILL", limit=50) or []
    except Exception:  # noqa: BLE001
        return None
    for fill in fills:
        if str(fill.get("symbol") or "").upper() != symbol.upper():
            continue
        if str(fill.get("side") or "").lower() != side:
            continue
        price = _f(fill.get("price"))
        if price:
            return price
    return None


def close_position(
    ledger_id: str,
    *,
    client,
    ledger: LedgerStore | None = None,
    owner: str = "",
    reason: str = "manual close",
    dry_run: bool = False,
    intent_id: str = "",
    account_mode: str = "",
    plan_id: str = "",
    idea_id: str = "",
) -> dict:
    """Liquidate a position: cancel its protective legs, then market-close.

    Legs are cancelled first because they reserve the quantity at the broker (F7). The row is
    closed through ``store.close()`` with the real fill price when it can be read, so realised P&L,
    R and the journal entry exist; if the fill is asynchronous the row moves to ``closing`` and
    the next sync completes it.
    """
    store = ledger or ledger_store()
    row = store.get(ledger_id)
    if row is None:
        return _refuse(f"ledger row {ledger_id} not found", stage="ledger")
    if not row.get("tradable", True):
        return _refuse("this is an imported external holding — close it at that broker", stage="not_tradable")
    row_mode = str(row.get("account_mode") or "paper")
    if account_mode and row_mode != account_mode:
        return _refuse(
            f"this position belongs to the {row_mode} account, not {account_mode}",
            stage="mode",
        )
    symbol = str(row.get("symbol") or "").upper()
    qty = abs(_f(row.get("qty")) or 0.0)
    cid = order_key(ledger_id, "close", intent_id or "")
    preview = {"symbol": symbol, "qty": qty, "client_order_id": cid}
    if qty <= 0:
        return _refuse("the position has no shares to close", stage="size")
    # The ledger is not proof the broker still holds the position. Refuse a stale row before
    # even a dry-run says "would close" — an empty paper account used to accept the SELL as a
    # short.
    position_error = _position_check(client, symbol, qty, "close")
    if position_error:
        return _refuse(position_error, stage="broker_position", **preview)
    if dry_run:
        return {"status": "dry_run", "action": "close", "ledger_id": ledger_id, **preview}
    try:
        legs = _protective_legs(client, symbol)
    except Exception as exc:  # noqa: BLE001
        return _refuse(
            f"could not read the broker's open orders, so protection could not be restored if the "
            f"close failed: {exc}",
            stage="broker",
        )

    cancelled: list[str] = []
    cancel_errors: list[str] = []
    for leg in legs:
        try:
            client.cancel_order(str(leg.get("id")))
            cancelled.append(str(leg.get("id")))
        except Exception as exc:  # noqa: BLE001
            cancel_errors.append(f"{leg.get('id')}: {exc}")
    if cancel_errors:
        # Do not sell while a leg may still reserve the shares: the broker would reject the
        # close at best, and a partially cancelled OCO can leave the target unprotected.
        try:
            still_open = _protective_legs(client, symbol)
        except Exception:  # noqa: BLE001
            still_open = []
        restored = None
        if not still_open:
            restored = _rearm_protection(store, row, qty, client=client, intent_id=intent_id)
        return _refuse(
            "could not cancel every protective leg: " + "; ".join(cancel_errors),
            stage="broker",
            cancelled_legs=cancelled,
            protection_restored=bool(restored and restored.get("ok")),
            **preview,
        )

    # Sell exactly this ledger row's quantity, not `DELETE /positions/{symbol}`. Two ledger
    # rows can share a symbol (a core sleeve plus a swing tranche, or two swing entries), and
    # the position endpoint would liquidate the whole broker position and orphan the other row.
    store.add_order(ledger_id, cid, role="close", qty=qty, status="submitting", plan_id=plan_id, idea_id=idea_id)
    try:
        placed = client.place_order(
            symbol=symbol,
            qty=qty,
            side=SELL,
            order_type="market",
            time_in_force="gtc",
            client_order_id=cid,
        ) or {}
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "422" in text and "client_order_id" in text:
            # A retry of the same close: the original order is already at the broker. Do NOT
            # restore protection — that would reserve the shares twice.
            return {
                "status": "already_submitted",
                "reason": "this exact close was already sent (duplicate client_order_id)",
                "ledger_id": ledger_id,
                "cancelled_legs": cancelled,
                **preview,
            }
        store.add_order(ledger_id, cid, role="close", qty=qty, status="rejected", raw={"error": text})
        restored = _rearm_protection(store, row, qty, client=client, intent_id=intent_id)
        return _refuse(
            f"the broker rejected the close: {exc}",
            stage="broker",
            cancelled_legs=cancelled,
            protection_restored=bool(restored.get("ok")),
            protection_error="" if restored.get("ok") else restored.get("error", ""),
            **preview,
        )

    store.add_order(
        ledger_id,
        cid,
        role="close",
        qty=qty,
        status=str(placed.get("status") or "submitted"),
        broker_order_id=str(placed.get("id") or ""),
        raw=placed,
    )
    # Only a *filled* order can close the row here. Falling back to "the last sell fill for this
    # symbol" could book a days-old trim price as the exit and mark a still-working close done;
    # sync (which matches the fill to this client id) completes an asynchronous close instead.
    price = _f(placed.get("filled_avg_price"))
    if str(placed.get("status") or "").lower() == "filled" and price:
        store.close(ledger_id, avg_exit=price, exit_reason=reason)
        store.record_event(ledger_id, "closed", {"reason": reason, "price": price, "cancelled_legs": cancelled})
        status = "closed"
    else:
        store.update(ledger_id, status="closing")
        store.record_event(ledger_id, "closing", {"reason": reason, "cancelled_legs": cancelled})
        status = "closing"
    return {"status": status, "ledger_id": ledger_id, "cancelled_legs": cancelled, **preview}


def trim(
    ledger_id: str,
    fraction: float,
    *,
    client,
    ledger: LedgerStore | None = None,
    owner: str = "",
    dry_run: bool = False,
    intent_id: str = "",
    account_mode: str = "",
    plan_id: str = "",
    idea_id: str = "",
) -> dict:
    """Sell a fraction of a long and re-arm protection for the remainder.

    Order of operations matters (F7): protective legs are cancelled **first** (they reserve the
    quantity, so a sell would be rejected), the sell is sent, and a new stop/OCO is placed for the
    remainder. Both legs are re-created, not just the stop. The idempotency key carries the intent
    id and no timestamp, so a double tap is one order.
    """
    store = ledger or ledger_store()
    row = store.get(ledger_id)
    if row is None:
        return _refuse(f"ledger row {ledger_id} not found", stage="ledger")
    if not row.get("tradable", True):
        return _refuse("this is an imported external holding — trim it at that broker", stage="not_tradable")
    row_mode = str(row.get("account_mode") or "paper")
    if account_mode and row_mode != account_mode:
        return _refuse(
            f"this position belongs to the {row_mode} account, not {account_mode}",
            stage="mode",
        )
    frac = _f(fraction)
    if frac is None or frac <= 0:
        return _refuse("fraction must be between 0 and 1", stage="validate")
    frac = min(frac, 1.0)
    held = abs(_f(row.get("qty")) or 0.0)
    qty = int(held * frac) if frac < 1.0 else int(held)
    if qty < 1:
        return _refuse(f"{frac:.0%} of {held:g} shares is less than one share", stage="size")
    remaining = held - qty
    if remaining >= 1 and abs(remaining - round(remaining)) > 1e-9:
        # Alpaca refuses fractional quantities on orders that carry a stop leg, so a fractional
        # remainder could only be left unprotected. Refuse before cancelling anything.
        return _refuse(
            f"a {frac:.0%} trim leaves {remaining:g} shares; a protective stop needs a whole share "
            "quantity — close the position or choose a fraction that leaves a whole number",
            stage="size",
        )
    symbol = str(row.get("symbol") or "").upper()
    cid = order_key(ledger_id, "trim", qty, frac, intent_id or "")
    preview = {"symbol": symbol, "qty": qty, "remaining": remaining, "client_order_id": cid}
    position_error = _position_check(client, symbol, qty, "trim")
    if position_error:
        return _refuse(position_error, stage="broker_position", **preview)
    if dry_run:
        return {"status": "dry_run", "action": "trim", "ledger_id": ledger_id, **preview}

    try:
        legs = _protective_legs(client, symbol)
    except Exception as exc:  # noqa: BLE001
        return _refuse(
            f"could not read the broker's open orders, so protection could not be restored if the "
            f"trim failed: {exc}",
            stage="broker",
        )
    cancelled: list[str] = []
    cancel_errors: list[str] = []
    for leg in legs:
        try:
            client.cancel_order(str(leg.get("id")))
            cancelled.append(str(leg.get("id")))
        except Exception as exc:  # noqa: BLE001
            cancel_errors.append(f"{leg.get('id')}: {exc}")
    if cancel_errors:
        try:
            still_open = _protective_legs(client, symbol)
        except Exception:  # noqa: BLE001
            still_open = []
        restored = None
        if not still_open:
            restored = _rearm_protection(store, row, held, client=client, intent_id=intent_id)
        return _refuse(
            "could not cancel every protective leg: " + "; ".join(cancel_errors),
            stage="broker",
            cancelled_legs=cancelled,
            protection_restored=bool(restored and restored.get("ok")),
            **preview,
        )

    store.add_order(ledger_id, cid, role="trim", qty=qty, status="submitting", plan_id=plan_id, idea_id=idea_id)
    try:
        placed = client.place_order(
            symbol=symbol,
            qty=qty,
            side=SELL,
            order_type="market",
            time_in_force="gtc",
            client_order_id=cid,
        )
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        if "422" in text and "client_order_id" in text:
            return {
                "status": "already_submitted",
                "reason": "this exact trim was already sent (duplicate client_order_id)",
                "ledger_id": ledger_id,
                "cancelled_legs": cancelled,
                **preview,
            }
        store.add_order(ledger_id, cid, role="trim", qty=qty, status="rejected", raw={"error": text})
        restored = _rearm_protection(store, row, held, client=client, intent_id=intent_id)
        return _refuse(
            f"the broker rejected the trim: {exc}",
            stage="broker",
            cancelled_legs=cancelled,
            protection_restored=bool(restored.get("ok")),
            protection_error="" if restored.get("ok") else restored.get("error", ""),
            **preview,
        )
    store.add_order(
        ledger_id,
        cid,
        role="trim",
        qty=qty,
        status=str(placed.get("status") or "submitted"),
        broker_order_id=str(placed.get("id") or ""),
        raw=placed,
    )
    # Realise P&L on the trimmed lot only when this order actually filled. Using "the last sell
    # fill for the symbol" could book an old trim's price against today's quantity; an
    # asynchronous fill is applied by sync (matched on this client order id).
    fill_price = _f(placed.get("filled_avg_price"))
    note = ""
    if str(placed.get("status") or "").lower() == "filled" and fill_price:
        realized = store.realize_fifo(ledger_id, qty, fill_price)
        store.record_event(ledger_id, "realized", {"qty": qty, "price": fill_price, "realized_pl": realized})
    else:
        note = "trim submitted; its fill and realized P&L are applied by the next sync."

    if remaining < 1:
        price = fill_price if str(placed.get("status") or "").lower() == "filled" else None
        if price:
            store.close(ledger_id, avg_exit=price, exit_reason="trim to zero")
            return {"status": "closed", "ledger_id": ledger_id, "cancelled_legs": cancelled, **preview}
        store.update(ledger_id, status="closing")
        return {"status": "closing", "ledger_id": ledger_id, "cancelled_legs": cancelled, **preview}

    # Re-arm protection for what is left: an OCO when both levels exist, otherwise a stop.
    stop = _f(row.get("stop_plan"))
    restored = _rearm_protection(store, row, remaining, client=client, intent_id=intent_id)
    rearmed = bool(restored.get("ok"))
    if not rearmed and stop is not None:
        unprotected = f"the position is now UNPROTECTED: {restored.get('error') or 're-place a stop'}"
        note = f"{note} {unprotected}".strip()

    store.update(ledger_id, qty=remaining)
    store.record_event(
        ledger_id,
        "trimmed",
        {"qty": qty, "remaining": remaining, "rearmed": rearmed, "cancelled_legs": cancelled},
    )
    return {
        "status": "trimmed",
        "ledger_id": ledger_id,
        "legs_resized": rearmed,
        "cancelled_legs": cancelled,
        "note": note,
        **preview,
    }


def modify_stop(
    ledger_id: str,
    stop: float,
    *,
    client,
    ledger: LedgerStore | None = None,
    owner: str = "",
    dry_run: bool = False,
    allow_widen: bool = False,
    intent_id: str = "",
    account_mode: str = "",
) -> dict:
    """Move a stop up (or place a missing one).

    Rules (F20): only **sell** stop legs of this position, never a buy-stop; a long's stop may only
    move up unless ``allow_widen`` and the resulting risk still fits the budget; the new level must
    be below the last price; and if no stop exists one is **placed** — that is the
    "restore stop" remedy.
    """
    store = ledger or ledger_store()
    row = store.get(ledger_id)
    if row is None:
        return _refuse(f"ledger row {ledger_id} not found", stage="ledger")
    stop = _f(stop)
    if not stop or stop <= 0:
        return _refuse("a positive stop price is required", stage="validate")
    if not row.get("tradable", True):
        return _refuse("this is an imported external holding — manage it at that broker", stage="not_tradable")
    row_mode = str(row.get("account_mode") or "paper")
    if account_mode and row_mode != account_mode:
        return _refuse(
            f"this position belongs to the {row_mode} account, not {account_mode}",
            stage="mode",
        )
    symbol = str(row.get("symbol") or "").upper()
    position_error = _position_check(client, symbol, 0, "move the stop")
    if position_error:
        return _refuse(position_error, stage="broker_position")
    current = _f(row.get("stop_plan"))

    last = None
    try:
        q = client.quote(symbol) or {}
        last = _f(q.get("last")) or _f(q.get("ask"))
    except Exception:  # noqa: BLE001
        last = None
    if last and stop >= last:
        return _refuse(
            f"a stop at {stop:.2f} is at/above the last price {last:.2f}; that would fire immediately",
            stage="validate",
        )
    if current is not None and stop < current and not allow_widen:
        return _refuse(
            f"moving the stop down ({current:.2f} → {stop:.2f}) increases risk; tightening only",
            stage="validate",
        )
    if current is not None and stop < current and allow_widen:
        from ..portfolio.nav import nav_for_sizing

        entry = _f(row.get("avg_entry")) or 0.0
        qty = abs(_f(row.get("qty")) or 0.0)
        rows = store.list(status="open", owner=owner or None, limit=1000)
        pol = policy_mod.normalize(policy_mod.load(owner))
        account_equity = 0.0
        try:
            account_equity = _f((client.account() or {}).get("equity")) or 0.0
        except Exception:  # noqa: BLE001
            account_equity = 0.0
        nav_info = nav_for_sizing(
            rows,
            account_equity=account_equity,
            policy=pol,
            marks={symbol: last} if last else None,
        )
        nav = float(nav_info.get("risk_nav") or 0.0)
        if nav <= 0:
            nav = sum(
                (abs(_f(r.get("qty")) or 0.0) * (_f(r.get("avg_entry")) or 0.0))
                for r in rows
                if r.get("tradable", True)
            )
        bucket = str(row.get("bucket") or "satellite")
        budget = policy_mod.risk_budget_pct(pol, bucket)
        if nav:
            new_risk_pct = abs(entry - stop) * qty / nav * 100.0
            if new_risk_pct > budget:
                return _refuse(
                    f"widening to {stop:.2f} risks {new_risk_pct:.2f}% of NAV, above the {budget:g}% budget",
                    stage="policy",
                )

    preview = {"symbol": symbol, "stop": stop, "previous_stop": current}
    if dry_run:
        return {"status": "dry_run", "action": "modify_stop", "ledger_id": ledger_id, **preview}

    try:
        legs = [leg for leg in _protective_legs(client, symbol) if _f(leg.get("stop_price"))]
    except Exception as exc:  # noqa: BLE001
        # Unknown is not "none": placing a stop without knowing whether one exists would
        # double the protective quantity and reserve shares the position does not have.
        return _refuse(
            f"could not read the broker's open orders; refusing to place a duplicate stop: {exc}",
            stage="broker",
        )
    replaced = False
    moved: list[str] = []
    if legs:
        # A scale-out position has one stop per tranche; move every stop leg, not just the first.
        for leg in legs:
            leg_id = str(leg.get("id") or "")
            try:
                client.replace_order(leg_id, stop_price=stop)
                moved.append(leg_id)
            except Exception as exc:  # noqa: BLE001
                return _refuse(
                    f"could not move stop leg {leg_id or '(no id)'}: {exc}",
                    stage="broker",
                    stop_moved=moved,
                )
        replaced = True
    else:
        # No live stop: place one (the remedy the monitor's critical flag points at).
        qty = abs(_f(row.get("qty")) or 0.0)
        cid = order_key(ledger_id, "stop", stop, intent_id or "")
        store.add_order(ledger_id, cid, role="stop", qty=qty, price=stop, status="submitting")
        try:
            placed = client.place_order(
                symbol=symbol,
                qty=qty,
                side=SELL,
                order_type="stop",
                stop_price=stop,
                time_in_force="gtc",
                client_order_id=cid,
            )
            store.add_order(ledger_id, cid, role="stop", qty=qty, price=stop, status=str(placed.get("status") or "new"), broker_order_id=str(placed.get("id") or ""), raw=placed)
            _record_legs(store, ledger_id, placed, qty)
            replaced = True
        except Exception as exc:  # noqa: BLE001
            return _refuse(f"could not place a stop: {exc}", stage="broker")

    store.update(ledger_id, stop_plan=stop)
    store.record_event(ledger_id, "stop_moved", {"stop": stop, "previous": current, "replaced": replaced})
    return {"status": "stop_moved", "ledger_id": ledger_id, **preview}


# --------------------------------------------------------------------------- dispatch


def _idea_fraction(idea: dict) -> float | None:
    from ..data.alpaca import _parse_fraction

    return _parse_fraction(idea.get("fraction")) or _parse_fraction(idea.get("size"))


def recorded_idea_skip_reason(idea: dict) -> str:
    """Explain a saved decision that does not enter order validation."""
    if idea.get("rejected_reason"):
        return f"rejected: {idea['rejected_reason']}"
    if str(idea.get("sizing") or "").lower() == "skip":
        return "the risk desk said skip"
    action = str(idea.get("action") or "open").lower()
    return f"verdict: {action}" if action in ("hold", "none", "no_trade") else ""


def execute_idea(
    idea: dict,
    *,
    client,
    ledger: LedgerStore | None = None,
    policy: dict | None = None,
    account_mode: str = "paper",
    owner: str = "",
    actor: str = "user",
    reason: str = "",
    dry_run: bool = False,
    queue_if_closed: bool = False,
    risk_nav: float | None = None,
    account_equity: float | None = None,
    intent_id: str = "",
) -> dict:
    """Route one idea/verdict to the right OMS operation (F4).

    ``submit`` only knows how to *open*. A plan also carries trims, closes and stop changes, plus
    ideas the risk desk said to skip and ideas the schema rejected; sending all of them to
    ``submit`` turned verdicts into buys. This dispatcher is the one place that reads ``action``.
    """
    store = ledger or ledger_store()
    action = str(idea.get("action") or "open").lower()
    symbol = str(idea.get("symbol") or "").upper()

    if skip_reason := recorded_idea_skip_reason(idea):
        return {
            "status": "skipped",
            "action": action,
            "symbol": symbol,
            "reason": skip_reason,
        }

    ledger_id = str(idea.get("ledger_id") or "")
    plan_id = str(idea.get("plan_id") or "")
    idea_id = str(idea.get("idea_id") or "")
    if action == "trim":
        if not ledger_id:
            return _refuse("a trim needs the ledger_id of the position", stage="validate")
        frac = _idea_fraction(idea)
        if not frac:
            return _refuse("a trim needs a fraction of the position (e.g. 0.5)", stage="validate")
        return trim(
            ledger_id,
            frac,
            client=client,
            ledger=store,
            owner=owner,
            dry_run=dry_run,
            intent_id=intent_id,
            account_mode=account_mode,
            plan_id=plan_id,
            idea_id=idea_id,
        )
    if action == "close":
        if not ledger_id:
            return _refuse("a close needs the ledger_id of the position", stage="validate")
        return close_position(
            ledger_id,
            client=client,
            ledger=store,
            owner=owner,
            reason=reason or "desk verdict",
            dry_run=dry_run,
            intent_id=intent_id,
            account_mode=account_mode,
            plan_id=plan_id,
            idea_id=idea_id,
        )
    if action in ("tighten_stop", "stop"):
        new_stop = _f(idea.get("new_stop")) or _f(idea.get("stop"))
        if not ledger_id or not new_stop:
            return _refuse("a stop change needs a ledger_id and new_stop", stage="validate")
        return modify_stop(
            ledger_id,
            new_stop,
            client=client,
            ledger=store,
            owner=owner,
            dry_run=dry_run,
            intent_id=intent_id,
            account_mode=account_mode,
        )

    multiplier = 1.0
    sizing = str(idea.get("sizing") or "").lower()
    if sizing == "half":
        multiplier = 0.5
    elif sizing == "quarter":
        multiplier = 0.25
    return submit(
        idea,
        client=client,
        ledger=store,
        policy=policy,
        account_mode=account_mode,
        owner=owner,
        actor=actor,
        reason=reason,
        dry_run=dry_run,
        size_multiplier=multiplier,
        queue_if_closed=queue_if_closed,
        risk_nav=risk_nav,
        account_equity=account_equity,
        intent_id=intent_id,
    )


def execute_intent(intent: dict, *, client, ledger: LedgerStore | None = None, policy: dict | None = None) -> dict:
    """Run a stored order intent through the dispatcher (the order window and Telegram use this)."""
    payload = dict(intent.get("payload") or {})
    store = ledger or ledger_store()
    owner = str(intent.get("owner_user") or "")
    mode = str(intent.get("mode") or "paper")
    action = str(intent.get("action") or "open")
    idea = dict(payload.get("idea") or {})
    if not idea and action in ("open", "add"):
        return _refuse("the intent carries no idea", stage="validate")
    if action == "close":
        return close_position(
            str(payload.get("ledger_id") or ""),
            client=client,
            ledger=store,
            owner=owner,
            reason=str(intent.get("reason") or "approved"),
            intent_id=str(intent.get("id") or ""),
            account_mode=mode,
        )
    if action == "trim":
        return trim(
            str(payload.get("ledger_id") or ""),
            payload.get("fraction"),
            client=client,
            ledger=store,
            owner=owner,
            intent_id=str(intent.get("id") or ""),
            account_mode=mode,
        )
    if action == "stop":
        return modify_stop(
            str(payload.get("ledger_id") or ""),
            payload.get("new_stop") or payload.get("stop"),
            client=client,
            ledger=store,
            owner=owner,
            intent_id=str(intent.get("id") or ""),
            account_mode=mode,
        )
    idea.setdefault("action", action)
    return execute_idea(
        idea,
        client=client,
        ledger=store,
        policy=policy,
        account_mode=mode,
        owner=owner,
        actor=str(intent.get("actor") or "approval"),
        reason=str(intent.get("reason") or "approved"),
        queue_if_closed=True,
        intent_id=str(intent.get("id") or ""),
    )
