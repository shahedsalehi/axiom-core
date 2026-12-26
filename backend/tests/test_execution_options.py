"""Single-leg long option selection and execution (plan P2-9).

The rule under test: the model supplies the view, the code supplies the contract. A contract with
a wide spread or a delta outside the band must never reach the order service, and the order must
go to the **OCC symbol**, not to the underlying.
"""

from __future__ import annotations

from datetime import date, timedelta

from app.execution import oms
from app.execution.options import apply_contract, pick_contract, rank_contracts, resolve_option_idea
from app.portfolio.ledger import LedgerStore
from app.portfolio.policy import normalize


def _contract(strike, dte, kind="call", occ=None):
    expiry = (date.today() + timedelta(days=dte)).isoformat()
    return {
        "occ": occ or f"XLE{expiry.replace('-', '')[2:8]}{'C' if kind == 'call' else 'P'}{int(strike * 1000):08d}",
        "underlying": "XLE",
        "strike": strike,
        "expiry": expiry,
        "type": kind,
        "tradable": True,
    }


def _snap(mid, delta=0.55, spread=3.0):
    return {"mid": mid, "delta": delta, "spread_pct": spread, "bid": mid - 0.05, "ask": mid + 0.05}


# --- ranking / selection -----------------------------------------------------------


def test_rank_filters_type_and_the_dte_window():
    contracts = [
        _contract(100, 10),   # too short
        _contract(100, 45),   # in window
        _contract(100, 120),  # too long
        _contract(100, 45, kind="put"),  # wrong type
    ]
    ranked = rank_contracts(contracts, kind="call", spot=100, min_dte=21, max_dte=75)
    assert len(ranked) == 1 and ranked[0]["dte"] == 45


def test_rank_prefers_the_strike_nearest_the_offset_target():
    contracts = [_contract(80, 45), _contract(102, 45), _contract(130, 45)]
    ranked = rank_contracts(contracts, kind="call", spot=100, min_dte=21, max_dte=75)
    # a call target is 2% above spot, so the 102 strike wins
    assert ranked[0]["strike"] == 102


def test_put_target_is_below_spot():
    contracts = [_contract(90, 45, kind="put"), _contract(110, 45, kind="put")]
    ranked = rank_contracts(contracts, kind="put", spot=100, min_dte=21, max_dte=75)
    assert ranked[0]["strike"] == 90


def test_pick_rejects_a_wide_spread_and_takes_the_next_contract():
    contracts = [_contract(102, 45, occ="GOOD"), _contract(105, 45, occ="WIDE")]
    snaps = {"WIDE": _snap(2.0, spread=25.0), "GOOD": _snap(2.5, spread=4.0)}
    picked = pick_contract(contracts, snaps, kind="call", spot=100, policy=normalize(None))
    assert picked["ok"] is True
    assert picked["occ"] == "GOOD" and picked["premium"] == 2.5


def test_pick_rejects_a_delta_outside_the_band():
    contracts = [_contract(102, 45, occ="DEEP")]
    picked = pick_contract(contracts, {"DEEP": _snap(1.2, delta=0.95)}, kind="call", spot=100, policy=normalize(None))
    assert picked["ok"] is False and "delta" in picked["reject_reason"]


def test_pick_says_so_when_no_contract_is_in_the_window():
    picked = pick_contract([_contract(100, 5)], {}, kind="call", spot=100, policy=normalize(None))
    assert picked["ok"] is False and "DTE" in picked["reject_reason"]


# --- resolution + execution --------------------------------------------------------


class OptionBroker:
    configured = True

    def __init__(self):
        self.placed: list[dict] = []
        self.contracts = [_contract(102, 45, occ="XLE-C-102"), _contract(96, 45, kind="put", occ="XLE-P-96")]

    def account(self):
        return {"equity": 50_000.0, "cash": 50_000.0, "buying_power": 50_000.0}

    def positions(self):
        return []

    def orders(self, status="all", limit=100):
        return []

    def clock(self):
        return {"is_open": True}

    def quote(self, symbol):
        return {"symbol": symbol, "last": 100.0}

    def place_order(self, **kw):
        self.placed.append(kw)
        return {"id": "opt-1", "status": "accepted"}

    def options_contracts(self, underlying, *, contract_type="", exp_from="", exp_to="", limit=200):
        return [c for c in self.contracts if c["type"] == (contract_type or c["type"])]

    def option_snapshot(self, occ):
        return _snap(2.4, delta=0.52, spread=3.0)


def test_resolve_fills_the_contract_from_the_chain():
    broker = OptionBroker()
    resolved = resolve_option_idea({"symbol": "XLE", "instrument": "call"}, broker, normalize(None))
    assert resolved["ok"] is True
    contract = resolved["contract"]
    assert contract["occ"] == "XLE-C-102" and contract["premium"] == 2.4 and contract["dte"] == 45
    filled = apply_contract({"symbol": "XLE", "instrument": "call"}, contract)
    assert filled["occ"] == "XLE-C-102" and filled["premium"] == 2.4


def test_a_put_view_selects_a_put():
    broker = OptionBroker()
    resolved = resolve_option_idea({"symbol": "XLE", "instrument": "put"}, broker, normalize(None))
    assert resolved["ok"] is True and resolved["contract"]["occ"] == "XLE-P-96"


def test_submit_places_the_order_on_the_contract_not_the_underlying(tmp_path):
    ledger = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    broker = OptionBroker()
    idea = {
        "symbol": "XLE",
        "instrument": "call",
        "side": "long",
        "stop": 95.0,
        "bucket": "speculative",
    }
    result = oms.submit(idea, client=broker, ledger=ledger)
    assert result["status"] == "placed"
    sent = broker.placed[0]
    assert sent["symbol"] == "XLE-C-102"
    assert sent["qty"] == 1 and sent["limit_price"] == 2.4
    assert sent.get("order_class") is None  # options never get bracket legs
    row = ledger.get(result["ledger_id"])
    assert row["symbol"] == "XLE-C-102"


def test_submit_refuses_when_the_chain_has_nothing_usable(tmp_path):
    ledger = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    broker = OptionBroker()
    broker.contracts = []

    result = oms.submit(
        {"symbol": "XLE", "instrument": "call", "side": "long", "stop": 95.0, "bucket": "speculative"},
        client=broker,
        ledger=ledger,
    )
    assert result["status"] == "refused" and result["stage"] == "option_chain"
