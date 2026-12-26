"""Regression tests for Axiom v1.0 & v0.85 Day Trading, PATs, Compliance, Metrics & OpenCode Go."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.agent import llm as llm_mod
from app.agent.config import PROVIDERS, AgentConfig
from app.core import accounts, db, pat
from app.engine.intraday_setups import (
    scan_gap_and_go,
    scan_orb,
    scan_vwap_pullback,
    simulate_gap_through_stop,
)
from app.execution.day_risk import check_day_entry, check_pdt_guard, positions_requiring_flat
from app.main import app


ADMIN_PW = "admin-password-123"
MEMBER_PW = "member-password-123"


def test_opencode_go_preset_and_session_header(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert "opencode_go" in PROVIDERS
    preset = PROVIDERS["opencode_go"]
    assert preset["base_url"] == "https://opencode.ai/zen/go/v1"
    assert preset["model"] == "deepseek-v4.1-flash"

    cfg_path = tmp_path / "agent.json"
    cfg_path.write_text(
        '{"provider": "opencode_go", "api_key": "oc_sk_dummy", "model": "deepseek-v4.1-flash"}',
        encoding="utf-8",
    )
    cfg = AgentConfig(cfg_path)
    client = llm_mod.OpenAIClient(cfg)

    seen_headers: dict[str, str] = {}

    def _fake_post(url, payload, headers, params=None, meta=None, timeout=None):
        seen_headers.update(headers)
        return SimpleNamespace(
            status_code=200,
            text="{}",
            json=lambda: {
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "OK"}}]
            },
        )

    monkeypatch.setattr(llm_mod, "_post", _fake_post)
    out = client.chat([{"role": "user", "content": "hi"}], tools=[])
    assert out["report"] == "OK"
    assert seen_headers.get("x-opencode-session", "").startswith("ses_")
    assert seen_headers.get("Authorization") == "Bearer oc_sk_dummy"


def test_schema_v36_and_pat_auth_lifecycle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert db.CURRENT_SCHEMA_VERSION >= 36
    with db.connect(tmp_path / "pat.db") as conn:
        db.init_schema(conn)
        tables = {
            r["name"]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
    assert "personal_access_tokens" in tables

    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")
    monkeypatch.setattr(accounts.USERS, "path", tmp_path / "users.json")
    monkeypatch.setattr(accounts.SESSIONS, "path", tmp_path / "users.json")
    accounts.SESSIONS.clear()
    assert accounts.USERS.create("admin1", ADMIN_PW, role="admin", display_name="Admin")

    admin = TestClient(app)
    assert admin.post("/api/auth/login", json={"username": "admin1", "password": ADMIN_PW}).status_code == 200

    created = admin.post("/api/auth/tokens", json={"name": "axiom-cli", "scopes": "read,trade", "ttl_days": 30})
    assert created.status_code == 200
    tok = created.json()["token"]
    pat_id = created.json()["id"]
    assert tok.startswith(pat.PAT_PREFIX)

    # PAT authenticates without browser session cookie
    cli = TestClient(app)
    assert cli.get("/api/admin/users").status_code == 401
    ok = cli.get("/api/admin/users", headers={"Authorization": f"Bearer {tok}"})
    assert ok.status_code == 200

    # Revoke PAT -> immediately rejected
    rev = admin.delete(f"/api/auth/tokens/{pat_id}")
    assert rev.status_code == 200
    assert cli.get("/api/admin/users", headers={"Authorization": f"Bearer {tok}"}).status_code == 401
    accounts.SESSIONS.clear()


def test_day_trading_risk_guardian_and_routes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # PDT hard block below $25k margin after 3 day trades
    pdt_blocked = check_pdt_guard(18000.0, 3, is_margin=True)
    assert pdt_blocked["blocked"] is True
    assert check_pdt_guard(30000.0, 10, is_margin=True)["blocked"] is False

    # Clean midday entry allowed
    clean = check_day_entry(
        equity=30000.0,
        intraday_pnl_pct=0.002,
        consecutive_losers=1,
        open_day_positions=1,
        day_trades_5d=0,
        now_et_hhmm="10:30",
    )
    assert clean["allowed"] is True

    # Circuit breakers: daily loss, 3 consecutive losers, and 15:50 ET cutoff
    tripped = check_day_entry(
        equity=30000.0,
        intraday_pnl_pct=-0.015,
        consecutive_losers=3,
        open_day_positions=3,
        now_et_hhmm="15:51",
    )
    assert tripped["allowed"] is False
    assert len(tripped["blocks"]) >= 4

    flagged = positions_requiring_flat(
        [{"id": "p1", "symbol": "NVDA", "sleeve": "day", "qty": 10}, {"id": "p2", "symbol": "SPY", "sleeve": "swing", "qty": 5}],
        now_et_hhmm="15:50",
    )
    assert [p["symbol"] for p in flagged] == ["NVDA"]

    # Admin route checks
    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")
    monkeypatch.setattr(accounts.USERS, "path", tmp_path / "u2.json")
    monkeypatch.setattr(accounts.SESSIONS, "path", tmp_path / "u2.json")
    accounts.SESSIONS.clear()
    assert accounts.USERS.create("admin1", ADMIN_PW, role="admin", display_name="Admin")
    assert accounts.USERS.create("member1", MEMBER_PW, role="member", display_name="Member")

    admin = TestClient(app)
    member = TestClient(app)
    assert admin.post("/api/auth/login", json={"username": "admin1", "password": ADMIN_PW}).status_code == 200
    assert member.post("/api/auth/login", json={"username": "member1", "password": MEMBER_PW}).status_code == 200

    assert member.get("/api/execution/day-guard").status_code == 403
    assert admin.get("/api/execution/day-guard").status_code == 200
    chk = admin.post(
        "/api/execution/day-guard/check",
        json={"equity": 15000, "day_trades_5d": 3, "now_et_hhmm": "11:00"},
    )
    assert chk.status_code == 200
    assert chk.json()["allowed"] is False
    accounts.SESSIONS.clear()


def test_day_sleeve_cannot_bypass_oms_and_early_close_flags_existing_rows(monkeypatch):
    from datetime import datetime

    from app.execution import day_risk, oms

    class EarlyCloseClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 27, 12, 51, tzinfo=tz)

    monkeypatch.setattr(day_risk, "datetime", EarlyCloseClock)
    rows = [{"id": "day", "symbol": "SPY", "bucket": "day"}]
    assert day_risk.positions_requiring_flat(rows)[0]["ledger_id"] == "day"
    for field in ("sleeve", "bucket"):
        result = oms.submit({"symbol": "SPY", field: "day"}, client=object(), dry_run=True)
        assert result["status"] == "refused" and result["stage"] == "day_risk"


def test_intraday_scanners_and_gap_through_stop():
    bars_orb = [
        {"open": 100.0, "high": 101.0, "low": 99.5, "close": 100.5, "volume": 1000},
        {"open": 100.5, "high": 101.2, "low": 100.0, "close": 101.0, "volume": 1100},
        {"open": 101.0, "high": 101.5, "low": 100.4, "close": 101.1, "volume": 900},
        {"open": 101.2, "high": 103.0, "low": 101.1, "close": 102.6, "volume": 2800},
    ]
    orb = scan_orb(bars_orb, opening_bars=3, min_rvol=2.0)
    assert orb["triggered"] is True
    assert orb["signal"] == "orb_long"

    bars_vwap = [
        {"open": 100.0, "high": 102.0, "low": 99.5, "close": 101.0, "volume": 1000},
        {"open": 101.0, "high": 101.2, "low": 99.0, "close": 99.4, "volume": 1000},
        {"open": 99.5, "high": 101.8, "low": 99.4, "close": 101.5, "volume": 1500},
    ]
    vw = scan_vwap_pullback(bars_vwap)
    assert vw["triggered"] is True
    assert vw["signal"] == "vwap_reclaim"

    gap = scan_gap_and_go(
        [
            {"open": 104.0, "high": 105.0, "low": 103.2, "close": 104.5, "volume": 5000},
            {"open": 104.6, "high": 106.2, "low": 104.4, "close": 106.0, "volume": 6000},
        ],
        prev_close=100.0,
        min_gap_pct=2.0,
    )
    assert gap["triggered"] is True
    assert gap["gap_pct"] == 4.0

    # Gap-through-stop fills below stop at open - slippage, not exact stop
    gap_fill = simulate_gap_through_stop(open_price=94.0, low_price=93.0, stop_price=98.0, slippage_bps=10.0)
    assert gap_fill["stopped"] is True
    assert gap_fill["gapped_through"] is True
    assert gap_fill["fill_price"] < 94.0


def test_prometheus_metrics():
    client = TestClient(app)
    metrics = client.get("/metrics")
    assert metrics.status_code == 200
    assert "axiom_module_count" in metrics.text
