"""The CLI is a client, so these tests use a stubbed transport.

Pinning `--json` key sets matters more than it looks: the CLI's value is composability
(`axiom ask ... --json | jq`), which makes the JSON a public contract. A renamed key is a breaking
change, and this file is where that shows up.
"""

from __future__ import annotations

import json

import pytest

from axiom_cli import client as cli_client
from axiom_cli.cli import EXIT_FAILED, EXIT_OK, EXIT_USAGE, main
from axiom_cli.render import json_safe

HEALTH = {
    "ok": True,
    "status": "ok",
    "version": "1.1.0",
    "git_sha": "abc1234",
    "uptime_s": 12.5,
}


class StubClient:
    """A client that answers from a dict of path -> payload, and records what was asked."""

    def __init__(self, routes: dict | None = None, *, fail: str = ""):
        self.routes = routes or {}
        self.calls: list[tuple[str, str, dict]] = []
        self.fail = fail
        self.base_url = "http://stub"
        self.token = ""

    def archive_status(self):
        return self.routes.get(
            "/api/data/documents/backfill",
            {"ok": True, "running": False, "symbols_done": 5, "symbols_total": 5, "calls": 20, "saved": 900},
        )

    def archive_backfill(self, symbols, *, start="", end="", chunk_days=90, yahoo_fallback=True):
        self.calls.append(("POST", "/api/data/documents/backfill", {"symbols": list(symbols), "yahoo_fallback": yahoo_fallback}))
        return {"ok": True, "running": True, "symbols_total": len(symbols), "symbols_done": 0, "calls": 0, "saved": 0}

    def archive_search(self, *, as_of="", symbol="", limit=50):
        return self.routes.get("/api/data/documents", {"count": 1, "documents": [{"published_at": "2026-03-14", "source": "finnhub", "title": "a headline"}]})

    def health(self):
        return self.routes.get("/api/health", HEALTH)

    def check_version(self, *, strict: bool = False):
        return {
            "client_version": "1.0.0",
            "server_version": "1.1.0",
            "server_git_sha": "abc1234",
            "local_git_sha": "abc1234",
            "base_url": self.base_url,
            "skew": False,
        }

    def request(self, method, path, *, json_body=None, timeout=None):
        self.calls.append((method, path, json_body or {}))
        if self.fail and self.fail in path:
            raise cli_client.AxiomError(f"stubbed failure for {path}", status=500)
        for key, value in self.routes.items():
            if path.startswith(key):
                return value
        raise cli_client.AxiomError(f"no stub for {path}", status=404)

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, json_body=None, **kw):
        return self.request("POST", path, json_body=json_body, **kw)

    # the named helpers the commands use
    def chat(self, message, *, session_id="", **kw):
        body = {"message": message, "session_id": session_id}
        body.update({k: v for k, v in kw.items() if v is not None})
        return self.request("POST", "/api/agent/chat", json_body=body)

    def sessions(self, limit=50):
        return (self.get(f"/api/agent/sessions?limit={limit}") or {}).get("sessions") or []

    def config(self):
        return self.get("/api/agent/config")

    def econ_state(self, *, refresh=False):
        return self.get("/api/econ/state")

    def econ_counts(self):
        return self.get("/api/econ/counts")

    def econ_forks(self, limit=20):
        return (self.get(f"/api/econ/forks?limit={limit}") or {}).get("forks") or []

    def econ_report(self, *, focus="", deterministic_only=False, **kw):
        return self.post(
            "/api/econ/report",
            {"focus": focus, "deterministic_only": deterministic_only, **kw},
        )

    def tools(self):
        return (self.get("/api/agent/tools") or {}).get("tools") or []

    def econ_reports(self, limit=25):
        return (self.get(f"/api/econ/reports?limit={limit}") or {}).get("reports") or []

    def morning_brief(self, payload=None):
        return self.post("/api/agent/morning-brief", payload or {})

    def weekly_brief(self, payload=None):
        return self.post("/api/agent/weekly-brief", payload or {})

    def portfolio_review(self, payload=None):
        return self.post("/api/agent/portfolio-review", payload or {})

    def crypto_brief(self, payload=None):
        return self.post("/api/agent/crypto-brief", payload or {})

    # --- the desk (plan P3-5) -------------------------------------------------
    def today(self, *, fx=1.0):
        return self.get(f"/api/today?fx_cad_usd={float(fx or 1.0)}")

    def positions(self, *, status="open", limit=50):
        return self.get(f"/api/portfolio/positions?status={status}&limit={int(limit)}")

    def approve(self, token, *, dry_run=False):
        return self.post(f"/api/execution/approve/{token}", {"dry_run": bool(dry_run)})

    def queue(self):
        return self.get("/api/execution/queue")

    def stance(self):
        return self.get("/api/portfolio/stance")

    def weekly_review(self):
        return self.get("/api/portfolio/weekly-review")

    def readiness(self):
        return self.get("/api/portfolio/readiness")


@pytest.fixture
def stub(monkeypatch):
    """Replace the client the CLI builds, and capture stdout."""

    def install(routes=None, *, fail="", capsys=None):
        instance = StubClient(routes, fail=fail)
        _INJECTED.clear()
        _INJECTED.append(instance)
        return instance

    return install


_INJECTED: list[StubClient] = []


def _run(argv: list[str]) -> int:
    """Run the CLI with the most recently installed stub."""
    return main(argv, client=_INJECTED[-1])


# ------------------------------------------------------------------ the doctor


def test_doctor_reports_ok(stub, capsys):
    stub({"/api/agent/config": {"provider": "custom", "model": "m", "api_key_set": True},
          "/api/econ/counts": {"model_version": "econsim-1.0.0"}})
    code = _run(["--json", "doctor"])
    out = json.loads(capsys.readouterr().out)
    assert code == EXIT_OK
    assert out["ok"] is True
    assert {c["check"] for c in out["checks"]} >= {"server reachable", "version match"}


def test_doctor_fails_loudly_when_the_server_is_unreachable(stub, capsys, monkeypatch):
    def boom(*a, **k):
        raise cli_client.AxiomError("cannot reach Axiom at http://x")

    instance = stub({})
    instance.check_version = boom  # type: ignore[method-assign]
    code = _run(["--json", "doctor"])
    out = json.loads(capsys.readouterr().out)
    assert code == EXIT_FAILED
    assert out["ok"] is False


# ------------------------------------------------------------------ ask


def test_ask_prints_the_reply(stub, capsys):
    stub({"/api/agent/chat": {"ok": True, "session_id": "s1", "reply": "GOLDILOCKS.",
                              "tool_calls": [], "tool_call_count": 0, "elapsed_ms": 10}})
    code = _run(["ask", "what is the regime?"])
    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "GOLDILOCKS" in out


def test_ask_json_has_the_pinned_keys(stub, capsys):
    stub({"/api/agent/chat": {"ok": True, "session_id": "s1", "reply": "x",
                              "tool_calls": [], "tool_call_count": 0, "elapsed_ms": 1}})
    _run(["--json", "ask", "q"])
    out = json.loads(capsys.readouterr().out)
    # The composability contract.
    assert {"ok", "session_id", "reply", "tool_calls"} <= set(out)


def test_ask_returns_failed_when_the_turn_errors(stub, capsys):
    stub({"/api/agent/chat": {"ok": False, "error": "budget spent", "reply": "",
                              "session_id": "", "tool_calls": []}})
    code = _run(["ask", "q"])
    assert code == EXIT_FAILED


def test_ask_with_no_question_is_a_usage_error(stub, capsys):
    stub({})
    code = _run(["ask"])
    assert code != EXIT_OK


def test_ask_passes_the_session_through(stub, capsys):
    instance = stub({"/api/agent/chat": {"ok": True, "reply": "x", "session_id": "s2",
                                         "tool_calls": []}})
    _run(["ask", "follow up", "--session", "s2"])
    body = instance.calls[0][2]
    assert body["session_id"] == "s2"


# ------------------------------------------------------------------ state


def test_state_json_is_returned_verbatim(stub, capsys):
    payload = {
        "model_metadata": {"calibrated": False, "model_version": "econsim-1.0.0"},
        "blocs": {"US": {"policy_rate": 0.04}},
    }
    stub({"/api/econ/state": payload})
    _run(["--json", "state"])
    out = json.loads(capsys.readouterr().out)
    assert out["model_metadata"]["calibrated"] is False
    assert out["blocs"]["US"]["policy_rate"] == 0.04


def test_state_human_mode_says_it_is_simulated(stub, capsys):
    """The cardinal rule: a simulated number must never be presented as an observation."""
    stub({"/api/econ/state": {"model_metadata": {"calibrated": False}, "blocs": {"US": {}}}})
    _run(["state"])
    out = capsys.readouterr().out
    assert "simulated" in out.lower()
    assert "calibrated" in out.lower()


def test_state_annotates_an_uncalibrated_model(stub, capsys):
    stub({"/api/econ/state": {"model_metadata": {"calibrated": False}, "blocs": {"US": {}}}})
    _run(["state"])
    out = capsys.readouterr().out
    assert "illustrative" in out.lower()


# ------------------------------------------------------------------ sessions / forks


def test_sessions_json_lists_rows(stub, capsys):
    stub({"/api/agent/sessions": {"sessions": [{"id": "a", "kind": "chat", "title": "t"}]}})
    _run(["--json", "sessions"])
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1
    assert out["sessions"][0]["id"] == "a"


def test_sessions_kind_filter_applies(stub, capsys):
    stub({"/api/agent/sessions": {"sessions": [
        {"id": "a", "kind": "chat"}, {"id": "b", "kind": "research"}]}})
    _run(["--json", "sessions", "--kind", "chat"])
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1
    assert out["sessions"][0]["id"] == "a"


def test_forks_json_wraps_the_list(stub, capsys):
    stub({"/api/econ/forks": {"forks": [{"fork_id": "f1", "scenario_name": "s"}]}})
    _run(["--json", "forks"])
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 1


# ------------------------------------------------------------------ report


def test_unknown_report_kind_is_a_usage_error(stub, capsys):
    stub({})
    code = _run(["report", "nonsense"])
    assert code == EXIT_USAGE
    assert "unknown report" in capsys.readouterr().err


def test_economy_report_prints_the_markdown(stub, capsys):
    stub({"/api/econ/report": {"ok": True, "report_md": "# Headline\n\nBody.", "tool_call_count": 3,
                               "tool_call_budget": 30, "session_id": "x"}})
    code = _run(["report", "economy"])
    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "Headline" in out


def test_briefing_sets_deterministic_only(stub, capsys):
    instance = stub({"/api/econ/report": {"ok": True, "report_md": "b", "mode": "deterministic"}})
    _run(["report", "economy", "--briefing"])
    assert instance.calls[0][2]["deterministic_only"] is True


# ------------------------------------------------------------------ transport errors


def test_a_transport_error_exits_failed(stub, capsys):
    stub({"/api/agent/sessions": {}}, fail="/api/agent/sessions")
    code = _run(["sessions"])
    assert code == EXIT_FAILED
    assert "stubbed failure" in capsys.readouterr().err


# ------------------------------------------------------------------ render helpers


def test_json_safe_removes_nan_and_infinity():
    """NaN is not valid JSON; a value that cannot round-trip is worse than a missing one."""
    out = json_safe({"a": float("nan"), "b": float("inf"), "c": [1.0, float("-inf")]})
    assert out["a"] is None
    assert out["b"] is None
    assert out["c"][0] == 1.0
    assert out["c"][1] is None
    json.dumps(out)  # must not raise


def test_json_safe_handles_nested_and_odd_types():
    class Thing:
        def __str__(self):
            return "thing"

    out = json_safe({"t": Thing(), "n": {"deep": [1, 2]}})
    assert out["t"] == "thing"
    assert out["n"]["deep"] == [1, 2]

# ------------------------------------------------------------------ archive


def test_archive_status_json(stub, capsys):
    stub({})
    code = _run(["--json", "archive", "--status"])
    assert code == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["calls"] == 20
    assert out["saved"] == 900


def test_archive_search_json(stub, capsys):
    stub({})
    code = _run(["--json", "archive", "--search", "2026-03-14", "--symbol", "SPY"])
    assert code == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["documents"][0]["title"] == "a headline"


def test_archive_without_a_target_is_a_usage_error(stub, capsys):
    stub({})
    code = _run(["archive"])
    assert code == EXIT_USAGE
    assert "symbols" in capsys.readouterr().err


def test_archive_backfill_starts(stub, capsys):
    stub({})
    code = _run(["archive", "--symbols", "SPY,QQQ"])
    assert code == EXIT_OK
    assert "backfill" in capsys.readouterr().out.lower()


# --- the desk commands (plan P3-5) -------------------------------------------------


def test_today_json_reports_the_desk(stub, capsys):
    stub(
        {
            "/api/today": {
                "mode": {"paper": True, "halted": False, "armed": False},
                "equity": 50000.0,
                "pace": {"trades_this_week": 3, "max_trades_per_week": 10, "soft": True},
                "allocation": {"open_risk_pct": 1.2, "buckets": {"core": {"pct": 62.0, "target": 70.0, "status": "under"}}},
                "flags": [{"severity": "critical", "symbol": "XLE", "message": "no live stop"}],
            }
        }
    )
    assert _run(["--json", "today"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["pace"]["trades_this_week"] == 3
    assert out["allocation"]["buckets"]["core"]["status"] == "under"


def test_today_human_mode_names_the_missing_stop(stub, capsys):
    stub(
        {
            "/api/today": {
                "mode": {"paper": True, "halted": False, "armed": False},
                "equity": 50000.0,
                "pace": {"trades_this_week": 0, "max_trades_per_week": 10, "soft": True},
                "allocation": {"open_risk_pct": 0.0, "buckets": {}},
                "flags": [{"severity": "critical", "symbol": "XLE", "message": "no live stop at the broker"}],
            }
        }
    )
    assert _run(["today"]) == 0
    text = capsys.readouterr().out
    assert "PAPER" in text and "no live stop" in text


def test_positions_json_is_the_pinned_shape(stub, capsys):
    stub({"/api/portfolio/positions": {"positions": [{"symbol": "XLE", "qty": 35, "bucket": "satellite"}], "count": 1}})
    assert _run(["--json", "positions"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert set(out) == {"positions", "count"}
    assert out["count"] == 1


def test_approve_json_returns_the_oms_result(stub, capsys):
    stub({"/api/execution/approve/": {"status": "placed", "action": "open", "symbol": "XLE", "qty": 35}})
    assert _run(["--json", "approve", "tok123"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "placed" and out["qty"] == 35


def test_approve_refusal_exits_three(stub, capsys):
    stub({"/api/execution/approve/": {"status": "refused", "reason": "this link is invalid or already used"}})
    assert _run(["approve", "bad"]) == 3
    assert "invalid" in capsys.readouterr().err


def test_queue_and_stance_are_read_only_commands(stub, capsys):
    stub(
        {
            "/api/execution/queue": {"intents": [{"id": "abc", "action": "open", "mode": "paper", "status": "queued", "expires_at": 1e9}]},
            "/api/portfolio/stance": {
                "current": {"stance": "defense", "targets": {"core": 0.9, "satellite": 0.08, "speculative": 0.02}, "risk_multiplier": 0.5},
                "description": "Stance: defense",
            },
        }
    )
    assert _run(["queue"]) == 0
    assert "abc" in capsys.readouterr().out
    assert _run(["--json", "stance"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["current"]["stance"] == "defense"


def test_review_prints_the_computed_week_and_json_keeps_the_sections(stub, capsys):
    stub(
        {
            "/api/portfolio/weekly-review": {
                "sections": {"week": {"trades": 3, "budget": 10, "avg_r": 0.4, "wins": 2, "n": 3}},
                "markdown": "## The week\n\n- 3 trades",
                "generated_at": 1.0,
            }
        }
    )
    assert _run(["review"]) == 0
    out = capsys.readouterr().out
    assert "trades 3/10" in out and "## The week" in out
    assert _run(["--json", "review"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert set(payload) == {"sections", "markdown", "generated_at"}
