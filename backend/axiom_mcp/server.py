"""A stdio MCP server for Axiom.

WHY A HAND-ROLLED SERVER. The `mcp` Python SDK is not a dependency of this project, and adding a
heavyweight one for a single transport would be a poor trade. MCP over stdio is a small,
well-specified protocol -- newline-or-Length-delimited JSON-RPC 2.0 on stdin/stdout -- so this
implements the subset a host actually uses, with no new dependency. `tests/test_mcp.py` drives a
real `initialize` -> `tools/list` -> `tools/call` handshake rather than just unit-testing helpers,
because a server that starts but cannot complete a handshake is not a working server.

Every tool call goes to the Axiom HTTP API through `axiom_cli.client`, so the MCP surface shares
one dispatcher with the CLI and neither can drift from the backend.

PROVENANCE AT THE BOUNDARY. Each response is wrapped so the epistemic status travels as TEXT in the
payload (`_provenance`), not only as a structured field. A foreign agent has no concept of
`calibrated: false`, and its context compression can drop a field while keeping the number.
"""

from __future__ import annotations

import json
import sys
from typing import Any

from axiom_cli.client import AxiomClient, AxiomError

from .curation import TOOLS, McpTool, dynamic_tools

__all__ = ["handle_request", "serve", "tool_result_payload"]

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "axiom"
SERVER_VERSION = "1.0.0"

#: Prepended to every simulated payload. Kept short so it survives a summariser.
_SIM = "SIMULATED (model output, not observed data)"


def _log(msg: str) -> None:
    """Logs go to stderr: stdout is the protocol channel and must stay pure."""
    print(f"[axiom-mcp] {msg}", file=sys.stderr, flush=True)


def _provenance_for(tool: McpTool, payload: Any) -> str:
    """A one-line, unignorable statement of what kind of data this is."""
    if isinstance(payload, dict):
        meta = payload.get("model_metadata")
        if isinstance(meta, dict):
            calibrated = bool(meta.get("calibrated"))
            version = meta.get("model_version") or "?"
            return (
                f"{_SIM}; model {version}; calibrated={str(calibrated).lower()}. "
                "Levels are illustrative unless calibrated; only relative changes carry signal."
            )
    if tool.path.startswith("/api/econ"):
        return f"{_SIM}. Levels are illustrative; only relative changes carry signal."
    if tool.path.startswith("/api/agent/market"):
        return "OBSERVED data from the desk's data layer. May be stale; check timestamps."
    if tool.path.startswith("/api/plugins/") and "/commands/" in tool.path:
        if isinstance(payload, dict):
            src = payload.get("_plugin_source") or "plugin"
            cal = payload.get("_epistemic_calibrated", True)
            digests = payload.get("_sha256")
            digest_note = f"; sha256={digests[0][:12]}" if isinstance(digests, list) and digests else ""
            if cal is False:
                return f"HEURISTIC/SIMULATED ({src}, calibrated=false{digest_note}). Not observed market data."
            return f"PLUGIN OUTPUT ({src}, calibrated=true{digest_note}). Check source timestamps."
        return "PLUGIN OUTPUT. Check source timestamps."
    return ""


def tool_result_payload(tool: McpTool, payload: Any) -> dict:
    """Wrap a tool response so provenance travels with it as text."""
    out: dict[str, Any] = {}
    prov = _provenance_for(tool, payload)
    if prov:
        out["_provenance"] = prov
    if isinstance(payload, dict):
        out.update(payload)
    else:
        out["result"] = payload
    return out


def _json_rpc_ok(req_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _json_rpc_error(req_id: Any, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_by_name(name: str, client: AxiomClient | None = None) -> McpTool | None:
    for t in TOOLS:
        if t.name == name:
            return t
    for t in dynamic_tools(client):
        if t.name == name:
            return t
    return None


def _call_tool(client: AxiomClient, tool: McpTool, args: dict) -> dict:
    """Dispatch one curated tool at the API.

    Arguments are restricted to the declared schema. Without that, a foreign agent could add a
    field the tool never advertised — `read_only: false` on `ask_axiom` is the one that would
    re-open the mutating tool registry over MCP. Path parameters are URL-quoted so an id cannot
    traverse to a different endpoint.
    """
    from urllib.parse import quote

    declared = set(((tool.schema or {}).get("properties") or {}).keys())
    if declared:
        args = {k: v for k, v in args.items() if k in declared}
    path = tool.path
    body: dict | None = None
    query: list[str] = []

    for key in list(args.keys()):
        token = "{" + key + "}"
        if token in path:
            path = path.replace(token, quote(str(args[key]), safe=""))
    if tool.method == "POST":
        body = {k: v for k, v in args.items() if "{" + k + "}" not in tool.path}
        if tool.path == "/api/agent/chat":
            # `ask_axiom` is an investigation, never a trade. The backend also enforces this,
            # but the bridge states it so a future refactor cannot quietly drop it.
            body["read_only"] = True
    else:
        for k, v in args.items():
            if "{" + k + "}" in tool.path:
                continue
            if v is None:
                continue
            query.append(f"{k}={v}")
    if query:
        path = path + ("&" if "?" in path else "?") + "&".join(query)

    payload = client.request(tool.method, path, json_body=body)
    return tool_result_payload(tool, payload)


def handle_request(client: AxiomClient, req: dict) -> dict | None:
    """Handle one JSON-RPC request. Returns None for a notification (no id)."""
    method = str(req.get("method") or "")
    req_id = req.get("id")
    params = req.get("params") or {}
    is_notification = "id" not in req or req_id is None

    if method == "initialize":
        return _json_rpc_ok(
            req_id,
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}, "resources": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            },
        )

    if method in ("notifications/initialized", "initialized"):
        return None  # notification: no reply

    if method == "ping":
        return _json_rpc_ok(req_id, {})

    if method == "tools/list":
        tools_now = dynamic_tools(client)
        return _json_rpc_ok(
            req_id,
            {
                "tools": [
                    {
                        "name": t.name,
                        "description": t.description,
                        "inputSchema": t.schema
                        or {"type": "object", "properties": {}, "additionalProperties": False},
                    }
                    for t in tools_now
                ]
            },
        )

    if method == "tools/call":
        name = str(params.get("name") or "")
        args = params.get("arguments") or {}
        tool = _tool_by_name(name, client)
        if tool is None:
            return _json_rpc_error(req_id, -32602, f"unknown tool '{name}'")
        if tool.mutates:  # defensive: nothing in TOOLS sets this today
            return _json_rpc_error(req_id, -32601, f"'{name}' is not enabled for MCP")
        try:
            result = _call_tool(client, tool, args if isinstance(args, dict) else {})
        except AxiomError as exc:
            # A tool failure is a result, not a protocol error: the agent should see it and adapt.
            return _json_rpc_ok(
                req_id,
                {
                    "content": [{"type": "text", "text": f"Axiom error: {exc}"}],
                    "isError": True,
                },
            )
        return _json_rpc_ok(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False),
                    }
                ],
                "isError": False,
            },
        )

    if method == "resources/list":
        return _json_rpc_ok(
            req_id,
            {
                "resources": [
                    {
                        "uri": "axiom://economy/state",
                        "name": "Economy state",
                        "description": f"The simulator's current state. {_SIM}.",
                        "mimeType": "application/json",
                    },
                    {
                        "uri": "axiom://economy/targets",
                        "name": "Economy shock targets",
                        "description": "The 86 variables a scenario can shock.",
                        "mimeType": "application/json",
                    },
                    {
                        "uri": "axiom://sessions/recent",
                        "name": "Recent sessions",
                        "description": "Recent research runs, conversations and reports.",
                        "mimeType": "application/json",
                    },
                ]
            },
        )

    if method == "resources/read":
        uri = str(params.get("uri") or "")
        try:
            if uri == "axiom://economy/state":
                payload = client.request("GET", "/api/econ/state")
                note = f"{_SIM}; calibrated={str((payload.get('model_metadata') or {}).get('calibrated')).lower()}"
            elif uri == "axiom://economy/targets":
                payload = client.request("GET", "/api/econ/targets")
                note = _SIM
            elif uri == "axiom://sessions/recent":
                payload = client.request("GET", "/api/agent/sessions?limit=20")
                note = "Session metadata; reports inside may contain simulated figures."
            else:
                return _json_rpc_error(req_id, -32602, f"unknown resource '{uri}'")
        except AxiomError as exc:
            return _json_rpc_error(req_id, -32603, str(exc))
        return _json_rpc_ok(
            req_id,
            {
                "contents": [
                    {
                        "uri": uri,
                        "mimeType": "application/json",
                        "text": json.dumps(
                            {"_provenance": note, **payload},
                            indent=2,
                            sort_keys=True,
                            ensure_ascii=False,
                        ),
                    }
                ]
            },
        )

    if method == "prompts/list":
        return _json_rpc_ok(
            req_id,
            {
                "prompts": [
                    {
                        "name": "daily_review",
                        "description": "Review the desk's state and name what matters today.",
                    },
                    {
                        "name": "economy_check",
                        "description": "Summarise the economy simulator's state and its caveats.",
                    },
                ]
            },
        )

    if method == "prompts/get":
        name = str(params.get("name") or "")
        if name not in ("daily_review", "economy_check"):
            return _json_rpc_error(req_id, -32602, f"unknown prompt '{name}'")
        return _json_rpc_ok(
            req_id,
            {
                "description": name,
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": f"Run {name} using the Axiom tools. Call economy_state first "
                            "and state whether the model is calibrated before quoting any level.",
                        },
                    }
                ],
            },
        )

    if is_notification:
        return None
    return _json_rpc_error(req_id, -32601, f"method '{method}' not supported")


def _read_message(stream) -> dict | None:
    """Read one JSON-RPC message.

    Supports both framings in the spec: `Content-Length:` headers (LSP-style) and bare
    newline-delimited JSON. Hosts differ, and a server that only understands one looks broken to
    the other half.
    """
    headers: dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        if isinstance(line, bytes):
            line = line.decode("utf-8", "replace")
        stripped = line.strip()
        if not stripped:
            if headers:
                break
            continue
        if ":" in stripped and not stripped.startswith("{"):
            key, _, value = stripped.partition(":")
            headers[key.strip().lower()] = value.strip()
            continue
        # A bare JSON line.
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            _log(f"ignoring unparseable line: {stripped[:120]}")
            continue

    length = headers.get("content-length")
    if not length:
        return None
    try:
        body = stream.read(int(length))
    except Exception:  # noqa: BLE001
        return None
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    try:
        return json.loads(body)
    except json.JSONDecodeError as exc:
        _log(f"bad JSON body: {exc}")
        return None


def _write_message(payload: dict) -> None:
    """Write one JSON-RPC message with `Content-Length` framing."""
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n")
    sys.stdout.buffer.write(body)
    sys.stdout.buffer.flush()


def serve(
    client: AxiomClient | None = None,
    *,
    stdin=None,
    stdout=None,
) -> int:
    """The stdio loop. Returns 0 on clean EOF."""
    client = client or AxiomClient()
    stream_in = stdin or sys.stdin.buffer
    _log(f"serving Axiom at {client.base_url}")

    while True:
        try:
            req = _read_message(stream_in)
        except KeyboardInterrupt:
            return 0
        if req is None:
            return 0
        if not isinstance(req, dict):
            continue
        try:
            reply = handle_request(client, req)
        except Exception as exc:  # noqa: BLE001 - a request must never kill the server
            _log(f"request failed: {exc}")
            reply = _json_rpc_error(req.get("id"), -32603, f"internal error: {exc}")
        if reply is not None:
            _write_message(reply)
