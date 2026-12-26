"""The pre-built reports must be reachable from the agent — the bug that prompted this file.

The user asked the chat to "run the morning brief" and got a brief the model had written itself: no
`kind="morning"` session, nothing on the Plans page, no scheduled re-run. The cause was that no tool
existed for the product's reports, so the model did the only thing it could.

WHY THE HANDLER IS STUBBED HERE. The route handlers fetch live market data and spawn a real agent
run; driving them from a unit test means network calls and a 90-second suite. So these tests assert
the CONTRACT (delegation, the kind each report files under, the response shape, error handling) with
a stub, and `test_each_handler_declares_the_expected_kind` separately proves statically that the real
handlers file under the kinds this module claims. Together that closes the gap without making the
suite slow or flaky.
"""

from __future__ import annotations

import inspect
import pathlib
import re

import pytest

from app.agent import reports
from app.agent import store as store_mod
from app.agent.tools import TOOLS, invoke_tool

REPORT_TOOLS = {
    "run_morning_brief": "morning",
    "run_weekly_brief": "weekly",
    "run_portfolio_review": "portfolio_review",
    "run_crypto_brief": "crypto",
    # The economy report is its own loop, but from the caller's side it is one of the desk's
    # pre-built reports and must be started the same way.
    "run_economy_report": "economy",
    "run_stock_research": "stock",
}


@pytest.fixture(autouse=True)
def _schema():
    from app.core import db

    db.init_db(None)
    yield


@pytest.fixture
def stub_handler(monkeypatch):
    """Replace the route handlers with one that files a session the way a real report does.

    `create(brief)` is what the real handlers do, so the stub reproduces the part the regression is
    about: a session exists, under the right kind. It records the payload it was handed so the
    delegation can be asserted.
    """
    seen: list[tuple[str, dict]] = []

    def install():
        def fake_for(kind: str):
            def bound(payload: dict) -> dict:
                payload = dict(payload or {})
                seen.append((kind, dict(payload)))
                sid = store_mod.session_store().create(
                    {"title": f"{kind} brief", "kind": kind, "objective": "stub"}
                )
                return store_mod.session_store().get_summary(sid)

            return bound

        monkeypatch.setattr(reports, "_handler_for", fake_for)
        return seen

    return install


# ------------------------------------------------------------------ the gap is closed


def test_the_report_tools_are_registered():
    names = {t["name"] for t in TOOLS}
    for tool in list(REPORT_TOOLS) + ["report_status"]:
        assert tool in names, f"{tool} is not in the tool registry"


def test_each_report_tool_starts_a_session_of_the_right_kind(stub_handler):
    """The assertion that would have caught the original bug.

    Before the tools existed the model produced a plausible brief with NO session, so nothing landed
    on Research or Plans. Checking the session kind is what separates the real report from prose.
    """
    stub_handler()
    for tool, kind in REPORT_TOOLS.items():
        out = invoke_tool(tool, {})
        assert out.get("ok") is True, f"{tool} failed: {out}"
        sid = out.get("session_id")
        assert sid, f"{tool} returned no session_id"
        doc = store_mod.session_store().get(sid)
        assert doc is not None, f"{tool} created no session"
        assert doc.get("kind") == kind, f"{tool} created kind={doc.get('kind')!r}, want {kind!r}"


def test_the_tool_reports_which_report_it_started(stub_handler):
    stub_handler()
    out = invoke_tool("run_weekly_brief", {})
    # `report_kind`, not `report`: the earlier name read like a report body and was misread as one.
    assert out.get("report_kind") == "weekly"
    assert out.get("session_kind") == "weekly"


def test_a_started_report_says_where_to_watch_it(stub_handler):
    stub_handler()
    out = invoke_tool("run_morning_brief", {})
    assert out.get("runs_in_background") is True
    assert "Research" in str(out.get("where_to_watch"))
    assert "Plans" in str(out.get("where_to_watch"))


def test_the_response_does_not_pretend_a_report_exists(stub_handler):
    """The brief has not been written yet, so no report body may be returned."""
    stub_handler()
    out = invoke_tool("run_weekly_brief", {})
    assert out.get("ok") is True
    assert "report" not in out, "the tool must not return a report body it has not produced"


def test_the_tools_pass_their_options_through(stub_handler):
    seen = stub_handler()
    invoke_tool("run_morning_brief", {"watchlist": ["aapl", "msft"], "strategies": ["rsi"]})
    assert seen, "the handler was never called"
    _, payload = seen[-1]
    assert payload.get("watchlist") == ["AAPL", "MSFT"], payload
    assert payload.get("strategies") == ["rsi"], payload
    assert payload.get("run") is True, "a requested report must actually run"


def test_the_economy_tool_passes_its_focus_through(stub_handler):
    seen = stub_handler()
    invoke_tool("run_economy_report", {"focus": "the Canadian consumer", "max_tool_calls": 12})
    kind, payload = seen[-1]
    assert kind == "economy"
    assert payload.get("focus") == "the Canadian consumer"
    assert payload.get("max_tool_calls") == 12


def test_the_stock_tool_passes_the_symbol_and_question(stub_handler):
    seen = stub_handler()
    invoke_tool("run_stock_research", {"symbol": "googl", "question": "why did it fall?"})
    kind, payload = seen[-1]
    assert kind == "stock"
    assert payload.get("symbol") == "GOOGL"
    assert payload.get("question") == "why did it fall?"


# ------------------------------------------------- the two paths cannot drift apart


def test_the_tool_calls_the_same_handler_the_button_calls():
    """The whole point of `start_report`: one implementation, so the chat cannot diverge."""
    for kind in REPORT_TOOLS.values():
        handler = reports._handler_for(kind)
        assert callable(handler), f"no handler for {kind}"
        # The four briefs are route handlers; the economy report is its own loop, so its
        # "handler" is that loop's background starter.
        if kind == "economy":
            assert handler.__name__ == "start_report"
        else:
            assert handler.__name__.startswith("api_"), handler.__name__


def test_the_desk_handler_can_run_without_an_http_request():
    """The scheduler calls this route handler as a plain function.

    A required `Request` parameter made every scheduled/queued Desk Run fail instantly with
    `api_agent_desk_run() missing 1 required positional argument: 'request'`.
    """
    from app.modules.agent.router import api_agent_desk_run

    request = inspect.signature(api_agent_desk_run).parameters["request"]
    assert request.default is None


def test_one_missing_handler_does_not_break_the_others(monkeypatch):
    """The eager dict was why a missing desk endpoint killed the Morning brief.

    A stale process or a partial deploy can leave one route handler absent. Resolving only the
    requested kind keeps the rest working and names the actual mismatch for the broken one.
    """
    from app.modules.agent import router as agent_router

    monkeypatch.delattr(agent_router, "api_agent_desk_run", raising=False)
    assert reports._handler_for("morning").__name__ == "api_morning_brief"
    with pytest.raises(AttributeError, match="restart the backend"):
        reports._handler_for("desk")


def test_each_handler_declares_the_expected_kind():
    """Static proof that the real handlers file under the kinds we claim.

    Cheap and deterministic, and it catches the actual regression: a handler filing under a
    different `kind` would never appear on Plans, because publishing keys off exactly that string.
    """
    root = pathlib.Path(__file__).resolve().parent.parent / "app"
    router = (root / "modules" / "agent" / "router.py").read_text(encoding="utf-8")
    econ = (root / "econ" / "report.py").read_text(encoding="utf-8")
    for kind in REPORT_TOOLS.values():
        if kind == "economy":
            assert re.search(r'SESSION_KIND\s*=\s*"economy"', econ), (
                "the economy report does not declare its session kind"
            )
            continue
        pattern = re.compile(r'"kind":\s*"' + re.escape(kind) + r'"')
        if kind == "stock":
            stock = (root / "agent" / "stock.py").read_text(encoding="utf-8")
            assert pattern.search(stock), 'stock.py does not declare "kind": "stock"'
            continue
        assert pattern.search(router), f'no handler in router.py declares "kind": "{kind}"'


def test_the_publish_list_covers_these_kinds():
    """`runner.py` publishes a plan for these session kinds, so a brief must be in that set."""
    runner = (
        pathlib.Path(__file__).resolve().parent.parent / "app" / "agent" / "runner.py"
    ).read_text(encoding="utf-8")
    for kind in ("morning", "weekly", "portfolio_review"):
        assert f'"{kind}"' in runner, f"{kind} is not in the publish list"


# ------------------------------------------------------------------ naming


def test_kind_aliases_resolve():
    for raw, want in (
        ("morning", "morning"),
        ("Morning Brief", "morning"),
        ("weekly-brief", "weekly"),
        ("portfolio", "portfolio_review"),
        ("crypto", "crypto"),
    ):
        assert reports.normalise_kind(raw) == want, raw


def test_an_unknown_report_name_is_refused_not_invented():
    out = reports.start_report("horoscope", {})
    assert out.get("ok") is False
    assert "unknown report" in str(out.get("error")).lower()
    assert "morning" in str(out.get("error")), "the error should list what IS available"


def test_a_failing_handler_is_reported_not_raised(monkeypatch):
    def boom(payload):
        raise RuntimeError("handler exploded")

    monkeypatch.setattr(reports, "_handler_for", lambda kind: boom)
    out = reports.start_report("morning", {})
    assert out.get("ok") is False
    assert "handler exploded" in str(out.get("error"))


# ------------------------------------------------------------------ status


@pytest.fixture
def started_session():
    return store_mod.session_store().create(
        {"title": "Morning Brief — test", "kind": "morning", "objective": "stub"}
    )


def test_report_status_reads_back_a_started_report(started_session):
    st = invoke_tool("report_status", {"session_id": started_session})
    assert st.get("ok") is True
    assert st.get("kind") == "morning"
    assert st.get("done") is False, "a just-started report cannot be done"
    # The human title lives in the brief, not in a column, until the run finishes.
    assert "Morning Brief" in str(st.get("title")), st.get("title")


def test_report_status_handles_a_typo_without_raising():
    """`get_summary` raises KeyError for an unknown id; the model must not receive that."""
    st = invoke_tool("report_status", {"session_id": "no-such-session"})
    assert st.get("ok") is False
    assert "no such session" in str(st.get("error")).lower()
    assert "KeyError" not in str(st.get("error"))


def test_report_status_requires_an_id():
    st = invoke_tool("report_status", {})
    assert st.get("ok") is False
    assert "session_id" in str(st.get("error"))


# ------------------------------------------------------------------ the prompt


def test_the_chat_prompt_tells_the_model_to_call_the_tool():
    """Without this the model still improvises, even though the tool exists."""
    from app.agent.chat import CHAT_SUFFIX

    for tool in list(REPORT_TOOLS) + ["report_status"]:
        assert tool in CHAT_SUFFIX, f"CHAT_SUFFIX does not mention {tool}"
    lowered = CHAT_SUFFIX.lower()
    assert "never write the report" in lowered or "call the tool" in lowered
