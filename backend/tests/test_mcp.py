"""The MCP surface: curation, read-only default, provenance, and a real handshake.

The handshake test matters most. A server that starts but cannot complete `initialize` ->
`tools/list` -> `tools/call` is not a working server, and every unit test of its helpers would
still pass. This drives the protocol through a real stdio pipe.
"""

from __future__ import annotations

import io
import json

from axiom_cli.client import AxiomError
from axiom_mcp import curation
from axiom_mcp.server import handle_request, serve, tool_result_payload


class StubClient:
    base_url = "http://stub"
    token = ""

    def __init__(self, payloads=None, *, fail: str = ""):
        self.payloads = payloads or {}
        self.fail = fail
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method, path, *, json_body=None, timeout=None):
        self.calls.append((method, path, json_body or {}))
        if self.fail and self.fail in path:
            raise AxiomError("stubbed failure", status=500)
        for key, value in self.payloads.items():
            if key in path:
                return value
        return {"ok": True, "path": path}


# ------------------------------------------------------------------ curation


def test_the_surface_is_curated_not_the_whole_registry():
    """26 216 chars of schemas would crowd a foreign agent's context and make it choose badly."""
    assert 8 <= len(curation.TOOLS) <= 16, f"curation drifted to {len(curation.TOOLS)} tools"


def test_the_exported_surface_is_read_only():
    """Nothing exposed over MCP may change state: a foreign agent must not be able to trade."""
    assert not [t.name for t in curation.TOOLS if t.mutates]
    exported = {t.name for t in curation.TOOLS}
    # No exported tool name may collide with a known mutating registry tool.
    for mutation in curation.MUTATING:
        assert mutation not in exported


def test_the_mutating_set_matches_the_registry():
    """The read-only guarantee is only as good as this list being right."""
    hidden = curation.MUTATING
    assert {"alpaca_place_order", "alpaca_close_position", "alpaca_execute_ideas"} <= hidden
    assert {"remember", "option_snapshot"} <= hidden


def test_every_simulated_tool_says_so_in_its_description():
    """A foreign agent has no concept of `calibrated: false`; the description is where it reads it.

    The check is on the *idea* rather than one exact phrase: a description may say "model output"
    or "simulated", as long as it labels itself not-observed and points at the calibrated flag.
    Pinning a literal phrase would make the test an obstacle to better wording.
    """
    for tool in curation.TOOLS:
        if not tool.path.startswith("/api/econ"):
            continue
        desc = tool.description.lower()
        labelled = any(w in desc for w in ("model output", "simulated", "synthetic"))
        assert labelled, f"{tool.name} does not state that it returns model output"
        assert "calibrated" in desc, f"{tool.name} does not mention the calibrated flag"


def test_tool_names_are_unique():
    names = curation.curated_tool_names()
    assert len(names) == len(set(names))


# ------------------------------------------------------------------ provenance


def test_a_simulated_payload_carries_provenance_as_text():
    tool = next(t for t in curation.TOOLS if t.name == "economy_state")
    out = tool_result_payload(
        tool, {"model_metadata": {"calibrated": False, "model_version": "econsim-1.0.0"}}
    )
    assert "_provenance" in out
    assert "calibrated=false" in out["_provenance"].lower()
    assert "simulated" in out["_provenance"].lower()


def test_an_uncalibrated_model_is_flagged_as_illustrative():
    tool = next(t for t in curation.TOOLS if t.name == "economy_state")
    out = tool_result_payload(tool, {"model_metadata": {"calibrated": False}})
    assert "illustrative" in out["_provenance"].lower()


def test_observed_market_data_is_labelled_differently():
    tool = next(t for t in curation.TOOLS if t.name == "market_context")
    out = tool_result_payload(tool, {"indices": {}})
    assert "observed" in out["_provenance"].lower()


def test_the_payload_keeps_its_original_keys():
    tool = next(t for t in curation.TOOLS if t.name == "economy_state")
    out = tool_result_payload(tool, {"model_metadata": {"calibrated": True}, "blocs": {"US": {}}})
    assert out["blocs"] == {"US": {}}


# ------------------------------------------------------------------ protocol


def _req(method: str, params: dict | None = None, req_id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}}


def test_initialize_returns_a_protocol_version_and_capabilities():
    out = handle_request(StubClient(), _req("initialize"))
    assert out["result"]["protocolVersion"]
    assert "tools" in out["result"]["capabilities"]
    assert out["result"]["serverInfo"]["name"] == "axiom"


def test_tools_list_returns_every_curated_tool_with_a_schema():
    out = handle_request(StubClient(), _req("tools/list"))
    tools = out["result"]["tools"]
    assert len(tools) == len(curation.TOOLS)
    for t in tools:
        assert t["name"] and t["description"]
        assert t["inputSchema"]["type"] == "object"


def test_tools_call_routes_to_the_api():
    stub = StubClient({"/api/econ/state": {"model_metadata": {"calibrated": True}}})
    out = handle_request(stub, _req("tools/call", {"name": "economy_state", "arguments": {}}))
    assert out["result"]["isError"] is False
    text = out["result"]["content"][0]["text"]
    assert "_provenance" in text
    assert stub.calls[0][1].startswith("/api/econ/state")


def test_tools_call_substitutes_path_parameters():
    stub = StubClient({"/api/econ/forks/": {"ok": True}})
    handle_request(stub, _req("tools/call", {"name": "economy_fork", "arguments": {"fork_id": "abc"}}))
    assert "/api/econ/forks/abc" in stub.calls[0][1]


def test_tools_call_passes_a_post_body():
    stub = StubClient({"/api/econ/scenario": {"ok": True}})
    body = {"shocks": [{"target_variable": "US.policy_rate", "magnitude": 200}]}
    handle_request(stub, _req("tools/call", {"name": "economy_scenario", "arguments": body}))
    assert stub.calls[0][2]["shocks"][0]["magnitude"] == 200


def test_an_unknown_tool_is_a_protocol_error():
    out = handle_request(StubClient(), _req("tools/call", {"name": "nope", "arguments": {}}))
    assert out["error"]["code"] == -32602


def test_a_tool_failure_is_a_result_not_a_protocol_error():
    """The agent should see the failure and adapt, not have the session torn down."""
    stub = StubClient(fail="/api/econ/state")
    out = handle_request(stub, _req("tools/call", {"name": "economy_state", "arguments": {}}))
    assert out["result"]["isError"] is True
    assert "stubbed failure" in out["result"]["content"][0]["text"]


def test_an_unknown_method_is_an_error():
    out = handle_request(StubClient(), _req("nonsense/method"))
    assert out["error"]["code"] == -32601


def test_a_notification_gets_no_reply():
    """JSON-RPC notifications must not be answered, or the host sees a protocol violation."""
    out = handle_request(
        StubClient(), {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
    )
    assert out is None


def test_resources_are_listed_and_readable():
    stub = StubClient({"/api/econ/state": {"model_metadata": {"calibrated": False}}})
    listed = handle_request(stub, _req("resources/list"))["result"]["resources"]
    assert {r["uri"] for r in listed} >= {"axiom://economy/state", "axiom://economy/targets"}
    read = handle_request(stub, _req("resources/read", {"uri": "axiom://economy/state"}))
    text = read["result"]["contents"][0]["text"]
    assert "_provenance" in text


def test_prompts_are_listed_and_returned():
    listed = handle_request(StubClient(), _req("prompts/list"))["result"]["prompts"]
    assert listed
    got = handle_request(StubClient(), _req("prompts/get", {"name": listed[0]["name"]}))
    assert got["result"]["messages"][0]["content"]["text"]


# ------------------------------------------------------------------ the real handshake


def _frame(payload: dict) -> bytes:
    body = json.dumps(payload).encode()
    return b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body


def test_a_full_stdio_handshake():
    """initialize -> tools/list -> tools/call through a real pipe.

    A server that starts but cannot complete a handshake is not a working server, and helper-level
    unit tests would not notice.
    """
    stub = StubClient({"/api/econ/state": {"model_metadata": {"calibrated": False}}})
    requests = (
        _frame(_req("initialize", {"protocolVersion": "2024-11-05"}, 1))
        + _frame({"jsonrpc": "2.0", "method": "notifications/initialized"})
        + _frame(_req("tools/list", req_id=2))
        + _frame(_req("tools/call", {"name": "economy_state", "arguments": {}}, 3))
    )
    stdin = io.BytesIO(requests)

    # Capture stdout frames.
    import sys as _sys

    real_stdout = _sys.stdout
    buf = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)

    class _Out:
        buffer = buf.buffer

        def write(self, s):  # noqa: D401 - protocol uses buffer only
            return len(s)

        def flush(self):
            return None

    _sys.stdout = _Out()
    try:
        code = serve(stub, stdin=stdin)
    finally:
        _sys.stdout = real_stdout

    assert code == 0
    raw = buf.buffer.getvalue().decode("utf-8", "replace")
    # Split the framed replies.
    replies = []
    for chunk in raw.split("Content-Length: ")[1:]:
        _, _, body = chunk.partition("\r\n\r\n")
        replies.append(json.loads(body))
    assert len(replies) == 3, f"expected 3 replies (notification is silent), got {len(replies)}"
    assert replies[0]["result"]["serverInfo"]["name"] == "axiom"
    assert len(replies[1]["result"]["tools"]) == len(curation.TOOLS)
    assert replies[2]["result"]["isError"] is False


def test_the_server_survives_an_unparseable_line():
    """A host bug must not kill the server: stderr note, keep serving."""
    stdin = io.BytesIO(b"not json at all\n" + _frame(_req("ping", req_id=9)))
    real = __import__("sys").stdout
    buf = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", write_through=True)

    class _Out:
        buffer = buf.buffer

        def write(self, s):
            return len(s)

        def flush(self):
            return None

    __import__("sys").stdout = _Out()
    try:
        code = serve(StubClient(), stdin=stdin)
    finally:
        __import__("sys").stdout = real
    assert code == 0
    raw = buf.buffer.getvalue().decode("utf-8", "replace")
    assert '"id": 9' in raw or '"id":9' in raw
