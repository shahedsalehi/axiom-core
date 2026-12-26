"""Notifications, the default job set and the Today aggregate (plan P3-1/P3-3/P2-7).

Telegram is the default channel, so the tests pin the exact request it sends and the rule that a
failure is returned rather than raised. The job defaults are pinned as **disabled**, because a
fresh install must not start spending model runs.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import notify
from app.data import http_client
from app.jobs.defaults import DEFAULT_JOBS, ensure_default_jobs
from app.jobs.store import JobStore


class _Resp:
    status_code = 200
    text = "ok"

    def json(self):
        return {"ok": True}


@pytest.fixture
def sent(monkeypatch):
    calls = []

    def fake_post(url, **kwargs):
        calls.append({"url": url, **kwargs})
        return _Resp()

    monkeypatch.setattr(http_client, "post", fake_post)
    return calls


def _configure(monkeypatch, **values):
    from app.agent.config import AgentConfig

    cfg = AgentConfig()
    cfg.update(values)
    return cfg


# --- notify ------------------------------------------------------------------------


def test_no_channel_is_a_clean_refusal(sent):
    result = notify.send("hello")
    assert result["ok"] is False and result["channel"] == "none"
    assert sent == []


class _ErrResp:
    status_code = 400
    text = '{"ok":false,"error_code":400,"description":"Bad Request: chat not found"}'

    def json(self):
        return {"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}


def test_a_failed_telegram_send_returns_telegrams_own_reason(monkeypatch):
    """The generic "could not send" hid the actionable cause (a bot cannot message you first)."""
    from app.data import http_client

    monkeypatch.setattr(http_client, "post", lambda url, **kwargs: _ErrResp())
    _configure(monkeypatch, notify_channel="telegram", telegram_bot_token="T0K", telegram_chat_id="42")
    result = notify.send_test()
    assert result["ok"] is False
    assert result["status"] == 400
    assert "chat not found" in result["error"]


class _JsonResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = str(payload)

    def json(self):
        return self._payload


def test_the_chat_id_can_be_read_from_the_bots_recent_messages(monkeypatch, client):
    from app.data import http_client

    def fake_get(url, **kwargs):
        if "/getMe" in url:
            return _JsonResp({"ok": True, "result": {"username": "PontifAxiomBot"}})
        return _JsonResp(
            {
                "ok": True,
                "result": [
                    {"update_id": 1, "message": {"text": "start", "chat": {"id": 8671459968, "type": "private", "first_name": "Owner"}}}
                ],
            }
        )

    monkeypatch.setattr(http_client, "get", fake_get)
    _configure(monkeypatch, telegram_bot_token="T0K")
    response = client.get("/api/notify/telegram/chat")
    assert response.status_code == 200
    body = response.json()
    assert body["chat_id"] == "8671459968"
    assert body["bot_username"] == "PontifAxiomBot"
    # Chat metadata only: the message text must never ride along.
    assert "start" not in response.text


def test_finding_the_chat_id_says_to_press_start_when_there_are_no_messages(monkeypatch, client):
    from app.data import http_client

    def fake_get(url, **kwargs):
        if "/getMe" in url:
            return _JsonResp({"ok": True, "result": {"username": "PontifAxiomBot"}})
        return _JsonResp({"ok": True, "result": []})

    monkeypatch.setattr(http_client, "get", fake_get)
    _configure(monkeypatch, telegram_bot_token="T0K")
    response = client.get("/api/notify/telegram/chat")
    assert response.status_code == 400
    assert "press Start" in response.json()["detail"]


def test_a_telegram_digest_is_also_in_the_transport_ledger(monkeypatch, sent):
    """A test message or desk digest is a Telegram message too, even without a chat session."""
    from app import telegram_bot

    _configure(monkeypatch, notify_channel="telegram", telegram_bot_token="T0K", telegram_chat_id="42")
    assert notify.send("Desk Run", "one idea").get("ok") is True
    rows = telegram_bot.recent_messages(chat_id="42")
    assert rows and rows[0]["direction"] == "out"
    assert "Desk Run" in rows[0]["text"] and rows[0]["status"] == "sent"


def test_telegram_sends_one_message_with_buttons(monkeypatch, sent):
    _configure(monkeypatch, notify_channel="telegram", telegram_bot_token="T0K", telegram_chat_id="42")
    result = notify.send(
        "Desk Run",
        "1 idea: XLE",
        actions=[{"label": "Approve", "data": "approve:abc"}, {"label": "Skip", "data": "skip:abc"}],
    )
    assert result["ok"] is True
    call = sent[0]
    assert "/botT0K/sendMessage" in call["url"]
    assert call["json"]["chat_id"] == "42"
    assert "Desk Run" in call["json"]["text"]
    buttons = call["json"]["reply_markup"]["inline_keyboard"][0]
    assert [b["text"] for b in buttons] == ["Approve", "Skip"]
    assert buttons[0]["callback_data"] == "approve:abc"


def test_telegram_without_a_token_refuses_before_any_request(monkeypatch, sent):
    _configure(monkeypatch, notify_channel="telegram", telegram_bot_token="", telegram_chat_id="42")
    result = notify.send("x")
    assert result["ok"] is False and "not set" in result["error"]
    assert sent == []


def test_a_network_error_is_reported_not_raised(monkeypatch):
    _configure(monkeypatch, notify_channel="telegram", telegram_bot_token="T", telegram_chat_id="1")

    def boom(*a, **k):
        raise RuntimeError("connection reset")

    monkeypatch.setattr(http_client, "post", boom)
    result = notify.send("x")
    assert result["ok"] is False and "connection reset" in result["error"]


def test_discord_webhook_payload(monkeypatch, sent):
    _configure(monkeypatch, notify_channel="discord", notify_webhook_url="https://discord.com/api/webhooks/1/abc")
    assert notify.send("Axiom", "hi")["ok"] is True
    assert sent[0]["json"]["content"].startswith("Axiom")


def test_ntfy_posts_the_topic(monkeypatch, sent):
    _configure(monkeypatch, notify_channel="ntfy", notify_ntfy_topic="my-desk")
    assert notify.send("Axiom", "hi", level="critical")["ok"] is True
    assert sent[0]["url"].endswith("/my-desk")


# --- default jobs ------------------------------------------------------------------


def test_default_jobs_are_created_disabled(tmp_path):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    result = ensure_default_jobs(store)
    assert len(result["created"]) == len(DEFAULT_JOBS)
    jobs = store.list()
    assert jobs and all(not j["enabled"] for j in jobs)
    names = {j["name"] for j in jobs}
    assert "Desk Run (07:30)" in names and "Guard check (15:45)" in names


def test_default_jobs_are_idempotent(tmp_path):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    ensure_default_jobs(store)
    again = ensure_default_jobs(store)
    assert again["created"] == [] and len(again["skipped"]) == len(DEFAULT_JOBS)
    assert len(store.list()) == len(DEFAULT_JOBS)


def test_desk_and_guard_jobs_skip_holidays(tmp_path):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    ensure_default_jobs(store)
    by_name = {j["name"]: j for j in store.list()}
    assert by_name["Desk Run (07:30)"]["payload"]["trading_days_only"] is True
    assert by_name["Guard check (15:45)"]["payload"]["trading_days_only"] is True
    assert by_name["Weekly review"]["schedule_expr"] == "week_end+30m"
    assert by_name["Evening Brief"]["schedule_expr"] == "earlier_sessions+30m"


def test_seed_respects_legacy_close_jobs(tmp_path):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    existing = store.create({"name": "Weekly review (Fri 16:30)", "schedule_kind": "cron",
                             "schedule_expr": "30 16 * * 5", "enabled": False, "payload": {"kind": "weekly"}})
    seeded = ensure_default_jobs(store)
    assert "Weekly review" not in seeded["created"]
    assert store.get(existing["id"]) == existing


# --- Today -------------------------------------------------------------------------


@pytest.fixture
def client():
    import app.main  # noqa: F401 — the module registry must have run
    from app.modules.execution.router import router as execution_router
    from app.modules.notify.router import router as notify_router
    from app.modules.plans.router import router as plans_router
    from app.modules.portfolio.today import router as today_router

    app = FastAPI()
    app.include_router(today_router)
    app.include_router(execution_router)
    app.include_router(notify_router)
    app.include_router(plans_router)
    return TestClient(app)


def test_today_shape_and_an_empty_book(client):
    r = client.get("/api/today")
    assert r.status_code == 200
    body = r.json()
    assert set(body) >= {"mode", "allocation", "positions", "flags", "pace", "latest_desk_plan", "notes"}
    assert body["mode"]["paper"] is True
    assert body["pace"]["max_trades_per_week"] == 10
    assert body["pace"]["soft"] is True
    assert body["positions"] == []
    assert "owner_trial" not in body


def test_today_reports_a_missing_broker_as_a_note_not_an_error(client, monkeypatch):
    monkeypatch.setattr("app.portfolio.context.broker_context", lambda mode: {"stop_symbols": None})
    body = client.get("/api/today").json()
    assert isinstance(body["notes"], list)
    assert body["review"]["stop_check"] == "unavailable"
    assert body["review"]["unpriced_symbols"] == []

    monkeypatch.setattr("app.portfolio.context.broker_context", lambda mode: {"stop_symbols": set()})
    assert client.get("/api/today").json()["review"]["stop_check"] == "checked"


def test_today_only_shows_desk_ideas_for_the_account_and_owner(client, monkeypatch):
    from app.agent.plan import plan_store

    monkeypatch.setattr("app.modules.portfolio.today._scope", lambda request: "alice")
    monkeypatch.setattr("app.modules.plans.router.current_owner", lambda request: "alice")
    store = plan_store()
    paper = store.create(
        "Alice paper", "", kind="desk", owner="alice", account_mode="paper",
        trade_plan=[
            {"symbol": "XLE", "screen_evidence": {"bar_date": "2026-11-27", "rank": 1}},
            {"symbol": "GLD", "action": "hold"},
            {"symbol": "SPY", "rejected_reason": "Fixture refusal"},
            {"symbol": "QQQ", "sizing": "skip"},
        ],
        held_position_reviews=[{"ledger_id": "lot1", "symbol": "GLD", "status": "missing_verdict"}],
    )
    store.create("Alice live", "", kind="desk", owner="alice", account_mode="live")
    store.create("Bob paper", "", kind="desk", owner="bob", account_mode="paper")

    response = client.get("/api/today").json()
    desk = response["latest_desk_plan"]
    assert desk["id"] == paper["id"]
    detail = client.get(f"/api/plans/{paper['id']}")
    assert detail.status_code == 200
    assert desk["n_for_order_review"] == detail.json()["n_for_order_review"] == 1
    assert [idea["skip_reason"] for idea in desk["ideas"]] == [
        "", "verdict: hold", "rejected: Fixture refusal", "the risk desk said skip",
    ]
    assert desk["ideas"][0]["screen_evidence"] == {"bar_date": "2026-11-27", "rank": 1}
    assert desk["held_position_reviews"][0]["status"] == "missing_verdict"
    assert any("open-position verdict for GLD" in note for note in response["notes"])


def test_desk_and_today_value_same_mode_external_holdings(client, monkeypatch):
    from app.modules.agent.router import api_agent_desk_run
    from app.portfolio.ledger import ledger_store

    monkeypatch.setattr("app.portfolio.context.broker_context", lambda mode: {
        "configured": False, "equity": 1000, "stop_symbols": None,
    })
    monkeypatch.setattr("app.portfolio.context.earnings_map", lambda symbols: {})
    monkeypatch.setattr("app.data.fetcher.get_quotes", lambda symbols: [])
    store = ledger_store()
    for broker_mode, symbol in (("paper", "COREP"), ("live", "COREL")):
        store.open(symbol=symbol, qty=2, avg_entry=50, bucket="core", broker="questrade",
                   tradable=False, account_mode=broker_mode)

    today = client.get("/api/today").json()
    desk = api_agent_desk_run({"run": False, "watchlist": ["XLE"]})
    assert today["nav"]["household_nav"] == desk["nav"]["household_nav"] == 1100
    assert today["allocation"]["buckets"]["core"]["value"] == 100


def test_execution_submit_passes_requested_risk_reduction_to_oms(client, monkeypatch):
    seen = {}

    def submit(idea, **kwargs):
        seen.update(kwargs)
        return {"status": "dry_run"}

    monkeypatch.setattr("app.execution.oms.submit", submit)
    monkeypatch.setattr("app.modules.execution.router._client", lambda mode: object())
    body = {"idea": {"symbol": "SPY"}, "size_multiplier": 0.5, "mode": "paper", "dry_run": True}
    assert client.post("/api/execution/submit", json=body).status_code == 200
    assert seen["size_multiplier"] == 0.5 and seen["account_mode"] == "paper" and seen["dry_run"]
    for invalid in (0, -0.5, 2, True, "0.5"):
        assert client.post("/api/execution/submit", json={**body, "size_multiplier": invalid}).status_code == 400


def test_today_trim_attributes_only_the_matching_verdict(client, monkeypatch):
    from app.agent.plan import plan_store

    monkeypatch.setattr("app.modules.execution.router._client", lambda mode: object())
    calls = []

    def trim(ledger_id, fraction, **kwargs):
        calls.append((ledger_id, fraction, kwargs))
        return {"status": "dry_run"}

    monkeypatch.setattr("app.execution.oms.trim", trim)
    plan = plan_store().create("Trim verdict", "", kind="desk", account_mode="paper", trade_plan=[
        {"action": "trim", "symbol": "XLE", "ledger_id": "position-a"},
    ])
    body = {"ledger_id": "position-a", "fraction": 0.25, "mode": "paper", "dry_run": True,
            "plan_id": plan["id"], "idea_id": plan["trade_plan"][0]["idea_id"]}
    assert client.post("/api/execution/trim", json=body).status_code == 200
    assert calls[0][2]["plan_id"] == body["plan_id"] and calls[0][2]["idea_id"] == body["idea_id"]
    assert client.post("/api/execution/trim", json={**body, "ledger_id": "position-b"}).status_code == 400
    assert len(calls) == 1


# --- signed approve links (plan P3-4) ----------------------------------------------


def test_a_token_roundtrips_and_expires(monkeypatch):
    from app.execution import approve

    token = approve.mint("open", {"idea": {"symbol": "XLE"}}, owner="", ttl=60)
    body = approve.verify(token)
    assert body and body["a"] == "open" and body["p"]["idea"]["symbol"] == "XLE"

    monkeypatch.setattr(approve.time, "time", lambda: 10**10)  # far past the expiry
    assert approve.verify(token) is None


def test_a_tampered_token_is_refused():
    from app.execution import approve

    token = approve.mint("close", {"ledger_id": "L1"}, owner="")
    raw, sig = token.split(".", 1)
    assert approve.verify(f"{raw}.{'0' * 32}") is None
    assert approve.verify("not-a-token") is None


def test_a_token_is_single_use():
    from app.execution import approve, intents

    token = approve.mint("close", {"ledger_id": "L1"}, owner="")
    body = approve.verify(token)
    assert body is not None
    iid = body["id"]
    assert intents.claim(iid) is True
    assert intents.claim(iid) is False  # a double tap loses the race


def test_approve_preview_has_no_side_effects(client):
    from app.execution import approve

    token = approve.mint("open", {"idea": {"symbol": "XLE", "entry": 100.0, "stop": 95.0}}, owner="")
    r = client.get(f"/api/execution/approve/{token}")
    assert r.status_code == 200
    assert r.json()["action"] == "open"
    assert r.json()["payload"]["idea"]["symbol"] == "XLE"


def test_verify_never_creates_a_signing_secret():
    """`verify()` is reached by a GET preview: it must not write.

    It used to call `_secret()`, which minted and persisted a secret on first use, so
    an unauthenticated page load created an `execution_state` row. A missing secret
    also proves no token was ever signed for that owner, so refusing is correct.
    """
    from app.core import db
    from app.execution import approve, intents

    # An intent exists, but nothing has been signed for this owner yet.
    intent = intents.create("open", {"idea": {"symbol": "XLE"}}, owner="", ttl=600)
    with db.connect_ready() as conn:
        before = conn.execute("SELECT COUNT(*) AS n FROM execution_state").fetchone()["n"]

    assert approve.verify(f"{intent['id']}.{'0' * 16}") is None

    with db.connect_ready() as conn:
        after = conn.execute("SELECT COUNT(*) AS n FROM execution_state").fetchone()["n"]
    assert after == before, "verify() must not create an execution_state row"


def test_the_signing_secret_and_telegram_offset_do_not_clobber_each_other():
    """Both live in `execution_state.doc`.

    The secret used to be written by read-modify-write of the whole document, which
    dropped a concurrently saved Telegram offset (and vice versa, before
    `notify_poll.set_offset` switched to `json_set`). Each writer now touches only its
    own JSON path.

    The row starts with a NULL `doc` here on purpose: `execution_state.halt()` inserts
    one that way, so the secret claim's NULL/empty branch is exercised, not just the
    "row already has a JSON object" branch.
    """
    from app import notify_poll
    from app.execution import approve
    from app.execution import state as exec_state

    exec_state.halt("test halt", "")
    notify_poll.set_offset("", 4242)
    first = approve._secret("")
    assert notify_poll.get_offset("") == 4242, "minting the secret dropped the offset"
    assert approve._secret("") == first

    notify_poll.set_offset("", 4243)
    assert approve._secret_for_read("") == first, "saving the offset dropped the secret"
    assert notify_poll.get_offset("") == 4243


def test_approve_post_refuses_a_bad_token(client):
    r = client.post("/api/execution/approve/garbage", json={})
    assert r.status_code == 200
    assert r.json()["status"] == "refused"


def test_telegram_webhook_fails_closed_without_a_secret(client):
    r = client.post("/api/notify/telegram/webhook", json={"callback_query": {"id": "1", "data": "approve:x"}})
    assert r.status_code == 403


def test_telegram_webhook_redeems_with_the_right_secret(monkeypatch, client):
    from app.agent.config import AgentConfig
    from app.execution import approve

    AgentConfig().update({"telegram_webhook_secret": "s3cret", "telegram_chat_id": "42"})
    token = approve.mint("close", {"ledger_id": "missing"}, owner="")
    r = client.post(
        "/api/notify/telegram/webhook",
        json={
            "callback_query": {
                "id": "cb1",
                "data": f"approve:{token}",
                "message": {"chat": {"id": 42}},
            }
        },
        headers={"X-Telegram-Bot-Api-Secret-Token": "s3cret"},
    )
    assert r.status_code == 200
    assert r.json()["handled"] is True
    # the ledger row does not exist, so the redeem refuses — but the button was answered
    assert "refused" in r.json()["result"]


def test_plan_digest_dry_run_renders_buttons(tmp_path, monkeypatch):
    from app.agent.plan import PlanStore
    import app.agent.plan as plan_mod

    store = PlanStore(root=tmp_path / "plans")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: store)
    import app.modules.notify.router as nr

    monkeypatch.setattr("app.agent.plan.plan_store", lambda: store)
    plan = store.create(
        title="Desk Run test",
        report="r",
        market_report="r",
        trade_plan=[{"symbol": "XLE", "action": "open", "entry": 100.0, "stop": 95.0, "target": 112.0}],
        kind="desk",
    )
    r = nr.api_notify_plan(plan["id"], {"dry_run": True})
    assert r["dry_run"] is True
    assert r["actions"] and r["actions"][0]["label"] == "Approve XLE"
    assert r["actions"][0]["data"].startswith("ax:")
    # Telegram's limit: the button payload must fit in 64 bytes
    assert len(r["actions"][0]["data"].encode()) <= 64


def test_backup_job_writes_and_prunes(tmp_path, monkeypatch):
    """P4-4: the nightly backup keeps the newest N archives."""
    import time as _time

    from app.jobs import maintenance

    src = tmp_path / "tmp-archive.tar.gz"
    src.write_bytes(b"archive")

    def fake_build(roots=None):
        p = tmp_path / f"src-{_time.time_ns()}.tar.gz"
        p.write_bytes(b"archive")
        return p, {"file_count": 42}

    monkeypatch.setattr("app.backup.build_archive_file", fake_build)
    # three older archives, one of which must be pruned when keep=2
    for i in range(3):
        old = tmp_path / f"axiom-backup-2026010{i}-000000.tar.gz"
        old.write_bytes(b"old")
        _time.sleep(0.01)

    result = maintenance.backup(keep=2, directory=str(tmp_path))
    assert result["ok"] is True and result["bytes"] > 0 and result["files"] == 42
    kept = sorted(tmp_path.glob("axiom-backup-*.tar.gz"))
    assert len(kept) == 2
    assert result.get("pruned")


def test_default_jobs_include_the_nightly_backup(tmp_path):
    store = JobStore(db_path=str(tmp_path / "jobs.db"))
    ensure_default_jobs(store)
    names = {j["name"] for j in store.list()}
    assert "Nightly backup (02:00)" in names
