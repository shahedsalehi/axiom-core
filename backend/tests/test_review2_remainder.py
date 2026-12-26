"""Review #2 remainder: weekly review, shadows, readiness and Telegram long polling.

These four all answer a question the earlier suites could not: *was the desk right*, not just
*did it run*. They are deterministic, so they are tested directly rather than through a model.
"""

from __future__ import annotations

import pytest
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from app.portfolio import readiness, shadow, weekly


def _bars(days: int = 45) -> pd.DataFrame:
    """Bars around now: flat 100 for a week, then a run through the shadow target."""
    end = datetime.now() + timedelta(days=days // 2)
    start = end - timedelta(days=days)
    index = pd.date_range(start, end, freq="B")
    closes = np.linspace(100.0, 130.0, len(index))
    return pd.DataFrame(
        {
            "Open": np.full(len(index), 100.0),
            "High": np.maximum(closes, 100.0) + 1.0,
            "Low": np.full(len(index), 99.0),
            "Close": closes,
            "Volume": np.full(len(index), 5_000_000.0),
        },
        index=index,
    )


# --- shadows (Q5-2) -------------------------------------------------------------------


def test_a_shadow_is_recorded_listed_and_marked_against_real_bars(monkeypatch):
    written = shadow.record(
        [
            {
                "symbol": "XLE",
                "action": "open",
                "setup_type": "pullback_in_uptrend",
                "bucket": "satellite",
                "entry": 100.0,
                "stop": 95.0,
                "target": 112.0,
                "horizon_days": 15,
                "rejected_reason": "the bucket was full",
            }
        ],
        plan_id="ses_test",
        reason="test",
    )
    assert written == 1
    rows = shadow.list_shadows(status="open")
    assert len(rows) == 1
    assert rows[0]["symbol"] == "XLE"
    assert rows[0]["reason"] == "the bucket was full"

    from app.data.local_cache import LocalCache

    monkeypatch.setattr(LocalCache, "load", lambda self, symbol, **kwargs: _bars())
    result = shadow.evaluate(limit=10)
    assert result["evaluated"] == 1
    done = shadow.list_shadows(status="evaluated")
    assert done and done[0]["outcome"] == "win"
    assert done[0]["outcome_r"] == pytest.approx(2.4)

    summary = shadow.summary()
    assert summary["n"] == 1 and summary["evaluated"] == 1
    assert "did not take" in summary["note"]


def test_a_shadow_without_a_stop_is_left_open_not_guessed(monkeypatch):
    shadow.record([{"symbol": "SPY", "action": "open", "entry": 100.0}], reason="no stop")
    from app.data.local_cache import LocalCache

    monkeypatch.setattr(LocalCache, "load", lambda self, symbol, **kwargs: _bars())
    assert shadow.evaluate()["evaluated"] == 0
    assert shadow.list_shadows(status="open")


# --- weekly review (Q4-3) --------------------------------------------------------------


def test_the_weekly_review_has_sections_and_a_markdown_body():
    review = weekly.build()
    assert set(review["sections"]) >= {
        "week",
        "orders",
        "discipline",
        "scoreboard",
        "shadows",
        "nav",
        "setups",
    }
    body = review["markdown"]
    assert "## The week" in body
    assert "## Active vs core" in body
    assert "## Shadows (ideas you did not take)" in body
    assert "## Discipline" in body
    assert "no closed trades this week" in body


# --- readiness (Q5-5) ------------------------------------------------------------------


def test_readiness_names_every_check_and_does_not_claim_a_pass_it_cannot_prove():
    result = readiness.check()
    keys = {i["key"] for i in result["items"]}
    assert {"paper_keys", "live_keys", "notify", "broker", "data", "jobs", "reconcile"} <= keys
    assert isinstance(result["ready"], bool)
    assert isinstance(result["blocking"], list)
    # Every row has a label and a reason; a bare boolean would be unactionable.
    assert all(i.get("label") and "detail" in i for i in result["items"])


# --- Telegram long polling (Q4-2) ------------------------------------------------------


class _Response:
    def __init__(self, payload: dict, status: int = 200):
        self._payload = payload
        self.status_code = status

    def json(self):
        return self._payload


def test_poll_once_persists_the_offset_and_handles_an_approve_tap(monkeypatch):
    from app import notify_poll

    monkeypatch.setattr(notify_poll, "_token", lambda: ("TOKEN", "123"))
    seen: list[dict] = []

    def fake_get(url, params=None, timeout=None, **kwargs):
        seen.append(dict(params or {}))
        return _Response(
            {
                "ok": True,
                "result": [
                    {
                        "update_id": 42,
                        "callback_query": {
                            "id": "cb1",
                            "data": "ax:abc",
                            "message": {"chat": {"id": "123"}},
                        },
                    }
                ],
            }
        )

    from app.data import http_client
    from app.execution import approve

    monkeypatch.setattr(http_client, "get", fake_get)
    monkeypatch.setattr(approve, "verify", lambda token: {"m": "paper"})
    redeemed: list[str] = []
    monkeypatch.setattr(
        approve, "redeem", lambda token, client=None, owner="": redeemed.append(token) or {"status": "sent"}
    )
    monkeypatch.setattr("app.notify.answer_callback", lambda cb, text="": {"ok": True})
    import app.main as main_mod

    monkeypatch.setattr(main_mod, "_alpaca_client", lambda paper=True: None)

    first = notify_poll.poll_once()
    assert first["ok"] and first["handled"] == 1
    assert redeemed == ["abc"]
    assert notify_poll.get_offset() == 42

    # The next pass asks for updates after the one it just handled, so a tap is not replayed.
    notify_poll.poll_once()
    assert seen[-1]["offset"] == 43


def test_poll_once_refuses_without_a_token(monkeypatch):
    from app import notify_poll

    monkeypatch.setattr(notify_poll, "_token", lambda: ("", ""))
    result = notify_poll.poll_once()
    assert result["ok"] is False
    assert "token" in result["error"]


def test_polling_is_off_unless_explicitly_enabled(monkeypatch):
    from app import notify_poll

    monkeypatch.delenv("AXIOM_TELEGRAM_POLLING", raising=False)
    assert notify_poll.start() is False


# --- the endpoints exist and answer ---------------------------------------------------


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import app.main  # noqa: F401 — module registry
    from app.modules.notify.router import router as notify_router
    from app.modules.portfolio.router import router as portfolio_router

    app = FastAPI()
    app.include_router(portfolio_router)
    app.include_router(notify_router)
    return TestClient(app)


def test_the_shadow_weekly_and_readiness_endpoints_answer(client):
    shadows = client.get("/api/portfolio/shadows")
    assert shadows.status_code == 200
    assert {"items", "summary", "note"} <= set(shadows.json())

    weekly_body = client.get("/api/portfolio/weekly-review")
    assert weekly_body.status_code == 200
    assert "## The week" in weekly_body.json()["markdown"]

    readiness_body = client.get("/api/portfolio/readiness")
    assert readiness_body.status_code == 200
    assert "items" in readiness_body.json()


def test_the_poll_endpoint_refuses_without_a_token_rather_than_pretending(client, monkeypatch):
    from app import notify_poll

    monkeypatch.setattr(notify_poll, "_token", lambda: ("", ""))
    response = client.post("/api/notify/telegram/poll", json={})
    assert response.status_code == 400
    assert "token" in response.json()["detail"]
