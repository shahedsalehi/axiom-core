"""Paper trade is a two-layer operation: validate the whole plan, then send it once."""

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.agent import plan as plan_mod
from app.modules.alpaca import router as alpaca_router
from app.portfolio import ledger as ledger_mod
from tests.fakes.fake_alpaca import FakeAlpaca


@pytest.fixture
def broker(monkeypatch):
    fake = FakeAlpaca(equity=100_000.0, cash=100_000.0)
    monkeypatch.setattr("app.main._alpaca_client", lambda *a, **k: fake)
    return fake


def test_a_stale_exit_blocks_the_whole_plan_before_any_order(monkeypatch, broker):
    """No broker position means no SELL — even if the ledger row says otherwise."""
    row = ledger_mod.ledger_store().open(symbol="XLE", qty=100, avg_entry=90.0, stop_plan=85.0)
    plan = plan_mod.plan_store().create(
        title="Desk",
        report="",
        trade_plan=[{"symbol": "XLE", "action": "trim", "ledger_id": row["id"], "fraction": 0.5}],
    )

    with pytest.raises(HTTPException) as exc:
        alpaca_router.api_alpaca_execute_plan({"plan_id": plan["id"]}, None, paper=True)

    assert exc.value.status_code == 400
    assert "blocked before sending" in str(exc.value.detail)
    assert "holds no position" in str(exc.value.detail)
    assert broker.orders(status="all") == []
    # A blocked preflight releases the claim: the owner can fix the book and retry.
    assert plan_mod.plan_store().get(plan["id"])["execution"]["status"] == "failed"


def test_a_plan_is_claimed_once_even_if_the_route_is_called_twice(monkeypatch, broker):
    plan = plan_mod.plan_store().create(
        title="Desk",
        report="",
        trade_plan=[{"symbol": "XLE", "action": "open", "entry": 100.0, "stop": 95.0}],
    )
    seen = {"dry": 0, "real": 0}

    def fake_execute(idea, **kwargs):
        kind = "dry" if kwargs.get("dry_run") else "real"
        seen[kind] += 1
        return {
            "status": "dry_run" if kwargs.get("dry_run") else "placed",
            "symbol": idea.get("symbol"),
            "qty": 10,
            "order_id": "ord-1",
        }

    monkeypatch.setattr("app.execution.oms.execute_idea", fake_execute)

    first = alpaca_router.api_alpaca_execute_plan({"plan_id": plan["id"]}, None, paper=True)
    assert first["summary"]["placed"] == 1
    assert seen == {"dry": 1, "real": 1}

    with pytest.raises(HTTPException) as exc:
        alpaca_router.api_alpaca_execute_plan({"plan_id": plan["id"]}, None, paper=True)
    assert exc.value.status_code == 409
    assert "already sent" in str(exc.value.detail)
    assert seen == {"dry": 1, "real": 1}


def test_an_invalid_new_idea_is_skipped_and_the_valid_one_is_placed(monkeypatch, broker):
    """IEF's R:R is below policy; that skips the idea, not the whole morning plan."""
    plan = plan_mod.plan_store().create(
        title="Desk",
        report="",
        trade_plan=[
            {"symbol": "IEF", "action": "open", "entry": 100.0, "stop": 97.0},
            {"symbol": "USO", "action": "open", "entry": 100.0, "stop": 95.0},
        ],
    )
    calls: list[tuple[str, bool]] = []

    def fake_execute(idea, **kwargs):
        calls.append((idea["symbol"], bool(kwargs.get("dry_run"))))
        if idea["symbol"] == "IEF":
            return {
                "status": "refused",
                "symbol": "IEF",
                "reason": "R:R 1.64 is below the 2 minimum",
            }
        return {
            "status": "dry_run" if kwargs.get("dry_run") else "placed",
            "symbol": "USO",
            "qty": 10,
            "order_id": "ord-uso",
        }

    monkeypatch.setattr("app.execution.oms.execute_idea", fake_execute)

    out = alpaca_router.api_alpaca_execute_plan({"plan_id": plan["id"]}, None, paper=True)

    assert out["summary"] == {"total": 2, "placed": 1, "skipped": 1}
    ief = next(o for o in out["orders"] if o["symbol"] == "IEF")
    uso = next(o for o in out["orders"] if o["symbol"] == "USO")
    assert ief["status"] == "refused" and "R:R" in ief["error"]
    assert uso["placed"] is True
    # Only the valid idea is sent for real.
    assert calls == [("IEF", True), ("USO", True), ("USO", False)]
    assert plan_mod.plan_store().get(plan["id"])["execution"]["status"] == "partial"


def test_only_invalid_new_ideas_still_block_and_release_the_claim(monkeypatch, broker):
    plan = plan_mod.plan_store().create(
        title="Desk",
        report="",
        trade_plan=[
            {"symbol": "IEF", "action": "open", "entry": 100.0, "stop": 97.0},
            {"symbol": "GLD", "action": "open", "entry": 400.0, "stop": 390.0},
        ],
    )

    def fake_execute(idea, **kwargs):
        return {
            "status": "refused",
            "symbol": idea.get("symbol"),
            "reason": "R:R 1.64 is below the 2 minimum",
        }

    monkeypatch.setattr("app.execution.oms.execute_idea", fake_execute)

    with pytest.raises(HTTPException) as exc:
        alpaca_router.api_alpaca_execute_plan({"plan_id": plan["id"]}, None, paper=True)

    assert exc.value.status_code == 400
    assert "blocked before sending" in str(exc.value.detail)
    assert "R:R" in str(exc.value.detail)
    assert broker.orders(status="all") == []
    assert plan_mod.plan_store().get(plan["id"])["execution"]["status"] == "failed"


def test_an_invalid_exit_blocks_the_batch_even_when_a_new_idea_is_valid(monkeypatch, broker):
    """A stale close/trim is a book-integrity failure; do not send the rest of the plan."""
    row = ledger_mod.ledger_store().open(symbol="XLE", qty=100, avg_entry=90.0, stop_plan=85.0)
    plan = plan_mod.plan_store().create(
        title="Desk",
        report="",
        trade_plan=[
            {"symbol": "XLE", "action": "trim", "ledger_id": row["id"], "fraction": 0.5},
            {"symbol": "USO", "action": "open", "entry": 100.0, "stop": 95.0},
        ],
    )
    calls: list[tuple[str, bool]] = []

    def fake_execute(idea, **kwargs):
        calls.append((idea["symbol"], bool(kwargs.get("dry_run"))))
        if idea["symbol"] == "XLE":
            return {"status": "refused", "symbol": "XLE", "reason": "holds no position"}
        return {"status": "dry_run", "symbol": "USO", "qty": 10}

    monkeypatch.setattr("app.execution.oms.execute_idea", fake_execute)

    with pytest.raises(HTTPException) as exc:
        alpaca_router.api_alpaca_execute_plan({"plan_id": plan["id"]}, None, paper=True)

    assert exc.value.status_code == 400
    assert "holds no position" in str(exc.value.detail)
    # USO was validated, never sent.
    assert calls == [("XLE", True), ("USO", True)]
    assert broker.orders(status="all") == []
    assert plan_mod.plan_store().get(plan["id"])["execution"]["status"] == "failed"
