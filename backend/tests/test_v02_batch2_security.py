"""Regression tests for Axiom v0.2 Batch 2 & 3 — Security, SSRF, Scoping, Perimeter & Backlog."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.agent import chat as chat_mod, news as news_mod, plan as plan_mod
from app.agent.idea_schema import normalize_idea, validate_for_publication
from app.agent.shares import ShareStore
from app.core import accounts
from app.execution import state as execution_state
from app.jobs import runner as job_runner
from app.main import _client_ip, app

ADMIN_PW = "admin-password-123"
MEMBER_PW = "member-password-123"


@pytest.fixture()
def auth_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")
    monkeypatch.setattr(accounts.USERS, "path", tmp_path / "users.json")
    monkeypatch.setattr(accounts.SESSIONS, "path", tmp_path / "users.json")
    accounts.SESSIONS.clear()
    assert accounts.USERS.create("admin1", ADMIN_PW, role="admin", display_name="Admin")
    assert accounts.USERS.create("member1", MEMBER_PW, role="member", display_name="Member")

    admin_client = TestClient(app)
    r1 = admin_client.post("/api/auth/login", json={"username": "admin1", "password": ADMIN_PW})
    assert r1.status_code == 200

    member_client = TestClient(app)
    r2 = member_client.post("/api/auth/login", json={"username": "member1", "password": MEMBER_PW})
    assert r2.status_code == 200

    yield admin_client, member_client
    accounts.SESSIONS.clear()


def test_member_chat_forced_read_only(auth_env, monkeypatch):
    _, member = auth_env
    captured: dict = {}

    class _FakeTurn:
        def to_dict(self):
            return {"session_id": "s1", "reply": "ok", "tool_calls": []}

    monkeypatch.setattr(chat_mod, "open_chat_session", lambda **kw: "s1")

    def _fake_turn(sid, msg, **kw):
        captured["read_only"] = kw.get("read_only")
        return _FakeTurn()

    monkeypatch.setattr(chat_mod, "chat_turn", _fake_turn)
    res = member.post("/api/agent/chat", json={"message": "buy SPY", "read_only": False})
    assert res.status_code == 200
    assert captured["read_only"] is True


def test_member_blocked_from_admin_execution_skills_alpaca_audit_logs(auth_env):
    admin, member = auth_env
    plan = plan_mod.plan_store().create(
        title="Test plan",
        report="Report",
        trade_plan=[{"symbol": "SPY", "action": "open", "entry": 500, "stop": 490, "target": 525}],
    )

    assert member.post(f"/api/notify/plan/{plan['id']}", json={"dry_run": True}).status_code == 403
    assert member.post("/api/execution/approve/fake.token").status_code == 403
    assert member.post("/api/skills/test_skill", json={"text": "hello"}).status_code == 403
    assert member.get("/api/alpaca/account").status_code == 403
    assert member.get("/api/alpaca/positions").status_code == 403
    assert member.get("/api/alpaca/orders").status_code == 403
    assert member.get("/api/system/logs").status_code == 403
    assert member.get("/api/audit/stats").status_code == 403

    # Admin still succeeds on dry-run notify / logs / audit
    assert admin.get("/api/system/logs").status_code == 200
    assert admin.get("/api/audit/stats").status_code == 200
    n = admin.post(f"/api/notify/plan/{plan['id']}", json={"dry_run": True})
    assert n.status_code == 200, n.text


def test_halt_cancels_only_unprotected_entries(auth_env, monkeypatch):
    admin, member = auth_env
    cancelled = []
    order_queries = []

    def orders(**query):
        order_queries.append(query)
        return [
            {"id": "entry", "side": "buy", "status": "accepted"},
            {"id": "stop", "side": "sell", "type": "stop", "stop_price": "95"},
            {
                "id": "bracket",
                "side": "buy",
                "status": "partially_filled",
                "order_class": "bracket",
                "legs": [{"id": "held-stop", "side": "sell", "status": "held"}],
            },
            {"id": "oto", "side": "buy", "order_class": "oto"},
        ]

    broker = SimpleNamespace(configured=True, orders=orders, cancel_order=cancelled.append)
    monkeypatch.setattr("app.main._alpaca_client", lambda paper: broker)

    route = "/api/execution/halt"
    assert member.post(route, json={"reason": "member request"}).status_code == 403
    assert not execution_state.halted("member1")
    assert not order_queries

    response = admin.post(route, json={"reason": "rehearsal"})
    assert response.status_code == 200, response.text
    assert response.json()["cancelled_entry_orders"] == 1
    assert response.json()["modes"] == ["paper"]
    assert "cancel_error" not in response.json()
    assert execution_state.state("admin1")["halt_reason"] == "rehearsal"
    assert execution_state.halted("admin1")
    assert order_queries == [{"status": "open", "limit": 500, "nested": True}]
    assert cancelled == ["entry"]


def test_read_article_blocks_ssrf_targets():
    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8000/api/health",
        "http://10.0.0.5/internal",
        "http://localhost:11434/api/tags",
    ):
        res = news_mod.read_article(bad_url)
        assert res["extracted"] is False
        assert "SSRF" in res["error"]


def test_share_store_high_entropy_and_ttl(tmp_path: Path):
    store = ShareStore(db_path=str(tmp_path / "axiom.db"))
    s1 = store.create("Brief 1", "Body 1")
    assert len(s1["id"]) >= 32
    assert store.get(s1["id"]) is not None

    s2 = store.create("Expiring", "Body 2", ttl_seconds=60)
    assert store.get(s2["id"]) is not None
    # Backdate expires_at directly via doc update check
    with store._open() as conn:
        conn.execute(
            "UPDATE shares SET doc = json_set(doc, '$.expires_at', 1.0) WHERE id = :id",
            {"id": s2["id"]},
        )
    assert store.get(s2["id"]) is None


def test_client_ip_and_password_change_revokes_other_sessions(auth_env):
    _, member1 = auth_env
    # Trusted local proxy honors X-Forwarded-For
    req_proxy = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"x-forwarded-for": "203.0.113.42, 10.0.0.1"},
    )
    assert _client_ip(req_proxy) == "203.0.113.42"
    # Untrusted public peer ignores X-Forwarded-For
    req_public = SimpleNamespace(
        client=SimpleNamespace(host="198.51.100.7"),
        headers={"x-forwarded-for": "1.2.3.4"},
    )
    assert _client_ip(req_public) == "198.51.100.7"

    # Second session for member1 on another device
    other_device = TestClient(app)
    assert other_device.post(
        "/api/auth/login", json={"username": "member1", "password": MEMBER_PW}
    ).status_code == 200
    assert other_device.get("/api/plans").status_code == 200

    # Changing password keeps caller's session and revokes other_device
    r_pw = member1.post(
        "/api/auth/password",
        json={"current_password": MEMBER_PW, "new_password": "new-member-password-456"},
    )
    assert r_pw.status_code == 200
    assert member1.get("/api/plans").status_code == 200
    assert other_device.get("/api/plans").status_code == 401


def test_backlog_validation_and_maintenance_skipped_status(monkeypatch):
    low_rr = normalize_idea({"symbol": "IEF", "action": "open", "entry": 100.0, "stop": 90.0, "target": 115.0})
    ok_rr = normalize_idea({"symbol": "USO", "action": "open", "entry": 100.0, "stop": 95.0, "target": 112.0})
    checked = validate_for_publication([low_rr, ok_rr], {"risk": {"min_reward_risk": 2.0}})
    assert len(checked) == 2
    assert "R:R 1.50 is below the 2 minimum" in checked[0]["rejected_reason"]
    assert checked[1]["rejected_reason"] == ""

    monkeypatch.setattr(
        "app.jobs.maintenance.run",
        lambda task, payload=None: {"ok": False, "note": "market closed"},
    )
    out = job_runner.run_job(
        {"id": "j1", "job_kind": "maintenance", "payload": {"task": "guard_check"}},
        "run_1",
    )
    assert out["status"] == "skipped"
