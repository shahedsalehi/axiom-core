"""The private ticker workspace keeps links to the intended saved decision."""

from app import memo
from app.agent import plan as plans
from app.portfolio.ticker_context import ticker_context


def test_pinned_idea_and_memos_keep_owner_and_symbol_boundaries():
    store = plans.plan_store()
    decision = store.create(
        "Desk evidence", "", kind="desk", owner="alice", account_mode="paper", date="2026-11-27",
        trade_plan=[
            {"symbol": "SPY", "action": "hold", "thesis": "Existing position thesis."},
            {"symbol": "SPY", "action": "open", "thesis": "New setup thesis.", "rejected_reason": "Risk cap",
             "screen_evidence": {"invalidation": "Daily close below ninety-five", "bar_date": "2026-11-26"},
             "entry": float("nan")},
            {"symbol": "XLE", "action": "hold", "thesis": "Unrelated instrument."},
        ],
    )
    private = store.create("Private plan", "", kind="desk", owner="bob",
                           trade_plan=[{"symbol": "SPY", "thesis": "Other owner private thesis."}])
    memos = memo.memo_store()
    memos.save({"symbol": "SPY", "thesis": "My follow-up thesis", "catalysts": "Awaiting the next filing."}, owner="alice")
    memos.save({"symbol": "SPY", "thesis": "Other owner memo"}, owner="bob")
    memos.save({"symbol": "XLE", "thesis": "Unrelated memo"}, owner="alice")
    target = decision["trade_plan"][1]["idea_id"]
    result = ticker_context("SPY", owner="alice", plan_id=decision["id"], idea_id=target)

    assert result["selected"]["thesis"] == "New setup thesis."
    assert result["selected"]["refusal"] == "Risk cap"
    assert result["selected"]["invalidation"] == "Daily close below ninety-five"
    assert result["selected"]["date"] == "2026-11-27"
    assert result["selected"]["entry"] is None
    assert {event["thesis"] for event in result["events"]} == {
        "Existing position thesis.", "New setup thesis.", "My follow-up thesis",
    }
    assert "Awaiting the next filing." in str(result)
    assert ticker_context("SPY", owner="alice", plan_id=private["id"], idea_id=None)["selected"] is None
    assert ticker_context("SPY", owner="alice", plan_id=decision["id"], idea_id=None)["selected"] is None
    assert ticker_context("SPY", owner="alice", plan_id=decision["id"], idea_id="unknown")["selected"] is None
    assert ticker_context("XLE", owner="alice", plan_id=decision["id"], idea_id=target)["selected"] is None
    legacy = [{key: value for key, value in idea.items() if key != "idea_id"} for idea in decision["trade_plan"]]
    store.update(decision["id"], trade_plan=legacy)
    assert ticker_context("SPY", owner="alice", plan_id=decision["id"], idea_id=target)["selected"]["refusal"] == "Risk cap"
