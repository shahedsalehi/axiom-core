"""Provider-agnostic LLM client.

All providers expose one method: `chat(messages, tools, context)` where
  messages: OpenAI-style [{role: system|user|assistant, content}]
  tools:    [{name, description, parameters(json-schema), required?}]
  context:  string to inject as the trailing user/system instruction

Tool calls travel as *text JSON* (a single parseable JSON object), so it works
identically across Anthropic, OpenAI, Gemini, and local OpenAI-compatible
servers (Ollama / LM Studio / llama.cpp) regardless of their native
function-calling support. The runner converts the model's reply into either
a tool request or the final report.

Returns:
  {"content": str, "tool_calls": [{"name", "args"(dict)}]}
"""

from __future__ import annotations

import inspect
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import requests

from .config import AgentConfig

TOOL_PROTOCOL = """\
You act as a quantitative research agent for a trading desk.

You can call tools by replying with JSON (no markdown, no commentary):
  - single call: {"tool": {"name": "<tool>", "args": { ... }}}
  - batched calls: {"tool_calls": [{"name": "<tool>", "args": {...}}, ...]}

Available tools:
{tools}

Rules:
- Conserve your tool-round budget: when several calls are INDEPENDENT (none
  needs another's result), issue them TOGETHER in one reply using the
  "tool_calls" list — e.g. fetch news + sentiment + indicators for the same
  symbol, or run backtests for multiple symbols, in a single turn. Only call
  ONE tool at a time when the next call depends on the previous result.
- After every tool result you will see {"result": ...} and must reason about
  it before deciding what to call next.
- Use the tools to run real backtests, parameter sweeps, walk-forward,
  train/test, Monte Carlo, and portfolio simulations. Ground every claim in
  observed metrics.
- Do NOT invent numbers. Only report metrics you actually obtained.
- When you have enough evidence, reply with the final research report as
  plain markdown (no JSON wrapper):
  {"report": "..."}
"""


class LLMError(RuntimeError):
    pass


MAX_LLM_ATTEMPTS = 3

#: Per-request read timeout. 240s was too short for a local 27B model answering a
#: ~46k-token prompt: the call is still generating, but the client had already given
#: up, and three retries failed the run. 15 minutes leaves room for a 16k-token
#: completion. `AgentConfig.llm_request_timeout_s()` makes it configurable.
DEFAULT_LLM_TIMEOUT_S = 900.0


def _request_timeout(cfg: Any) -> float:
    """The configured per-request timeout, tolerating configs without the seam."""
    try:
        return float(cfg.llm_request_timeout_s())
    except Exception:  # noqa: BLE001 — a panel MemberConfig has no settings file
        return DEFAULT_LLM_TIMEOUT_S

#: Inter-request pacing floor, applied per *provider identity* rather than
#: process-wide. It used to be a single module global, which meant one Gemini 429
#: made a local LM Studio call wait 12 s too — and made the panel's parallel
#: members serialise against each other through the same counter. Keyed by
#: ``(api, base_url, model)`` the backoff stays where it belongs.
_PACING_GAP: dict[str, float] = {}
_LAST_REQUEST_AT: dict[str, float] = {}
_pacing_lock = threading.Lock()

#: Fallback pacing key when a client cannot describe itself.
_PACING_DEFAULT = "default"


def _pacing_key(meta: dict | None) -> str:
    """Identity of the *quota* being protected, not of the request."""
    if not meta:
        return _PACING_DEFAULT
    parts = (
        str(meta.get("api") or "").strip().lower(),
        str(meta.get("base_url") or "").strip().lower(),
        str(meta.get("model") or "").strip().lower(),
    )
    joined = "|".join(p for p in parts if p)
    return joined or _PACING_DEFAULT


def _pace(key: str) -> None:
    """Reserve the next paced slot for ``key`` and sleep until it arrives.

    No-op when unthrottled (gap <= 0). Reserving the slot under ``_pacing_lock``
    prevents multiple waiting threads from waking up simultaneously and
    stampeding the provider after a single 429.
    """
    with _pacing_lock:
        gap = _PACING_GAP.get(key, 0.0)
        if gap <= 0.0:
            return
        now = time.time()
        scheduled = max(now, _LAST_REQUEST_AT.get(key, 0.0) + gap)
        _LAST_REQUEST_AT[key] = scheduled
        wait = scheduled - now
    if wait > 0:
        time.sleep(wait)


def _mark_request(key: str) -> None:
    with _pacing_lock:
        _LAST_REQUEST_AT[key] = time.time()


def _throttled(key: str) -> None:
    """Record that ``key`` hit a 429, so the next request to it paces."""
    with _pacing_lock:
        _PACING_GAP[key] = max(_PACING_GAP.get(key, 0.0), 12.0)


def _unthrottled(key: str) -> None:
    """Decay the pacing gap for ``key`` after a successful response."""
    with _pacing_lock:
        gap = _PACING_GAP.get(key)
        if gap is None:
            return
        new_gap = gap / 2.0
        if new_gap < 1.0:
            del _PACING_GAP[key]
        else:
            _PACING_GAP[key] = new_gap


def reset_pacing() -> None:
    """Clear the pacing state (tests, and a manual "unstick the desk")."""
    with _pacing_lock:
        _PACING_GAP.clear()
        _LAST_REQUEST_AT.clear()


# ------------------------------------ session-sticky multi-endpoint pool ----
# Comma- or newline-separated OpenAI-compatible base URLs (e.g. two Basalt
# instances on GPU 0 :8080 and GPU 1 :8081) are balanced by least-inflight
# and least-pinned sessions, while pinning each session_id to one endpoint so
# its KV cache stays hot across every tool round.

_ENDPOINT_LOCK = threading.Lock()
_SESSION_ENDPOINT: dict[str, tuple[str, float]] = {}
_INFLIGHT_COUNT: dict[str, int] = {}
_RR_COUNT: dict[str, int] = {}
_SESSION_STICKY_TTL_S = 6 * 3600.0


def parse_base_urls(raw: str) -> list[str]:
    """Split a comma/newline-separated ``base_url`` string into clean unique URLs."""
    seen: set[str] = set()
    out: list[str] = []
    for part in re.split(r"[,\r\n]+", str(raw or "")):
        cleaned = part.strip().rstrip("/")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def reset_endpoint_pool() -> None:
    """Clear session affinity and load counters (tests / manual rebalance)."""
    with _ENDPOINT_LOCK:
        _SESSION_ENDPOINT.clear()
        _INFLIGHT_COUNT.clear()
        _RR_COUNT.clear()


@contextmanager
def acquire_endpoint(raw_base_url: str, session_id: str | None = None) -> Iterator[str]:
    """Select and hold a session-sticky endpoint from ``raw_base_url``.

    Single-URL configs pass through with zero locking overhead. Multi-URL
    configs pin each ``session_id`` to the least-loaded endpoint (preferring
    lowest inflight count, then fewest pinned sessions, then round-robin) so
    multi-round agent sessions keep a warm KV cache on one GPU.
    """
    endpoints = parse_base_urls(raw_base_url)
    if not endpoints:
        yield ""
        return
    if len(endpoints) == 1:
        yield endpoints[0]
        return

    sid = (session_id or "").strip()
    if not sid:
        try:
            from app.audit.context import current_context_row

            sid = str(current_context_row().get("session_id") or "").strip()
        except Exception:  # noqa: BLE001
            sid = ""

    now = time.time()
    with _ENDPOINT_LOCK:
        stale = [k for k, (_url, ts) in _SESSION_ENDPOINT.items() if now - ts > _SESSION_STICKY_TTL_S]
        for k in stale:
            del _SESSION_ENDPOINT[k]

        chosen: str | None = None
        if sid and sid in _SESSION_ENDPOINT:
            pinned_url = _SESSION_ENDPOINT[sid][0]
            if pinned_url in endpoints:
                chosen = pinned_url
                _SESSION_ENDPOINT[sid] = (chosen, now)

        if chosen is None:
            pinned = {u: 0 for u in endpoints}
            for eu, _ts in _SESSION_ENDPOINT.values():
                if eu in pinned:
                    pinned[eu] += 1
            chosen = min(
                endpoints,
                key=lambda u: (_INFLIGHT_COUNT.get(u, 0), pinned[u], _RR_COUNT.get(u, 0)),
            )
            if sid:
                _SESSION_ENDPOINT[sid] = (chosen, now)

        _INFLIGHT_COUNT[chosen] = _INFLIGHT_COUNT.get(chosen, 0) + 1
        _RR_COUNT[chosen] = _RR_COUNT.get(chosen, 0) + 1

    try:
        yield chosen
    finally:
        with _ENDPOINT_LOCK:
            _INFLIGHT_COUNT[chosen] = max(0, _INFLIGHT_COUNT.get(chosen, 1) - 1)


def _system_text_of(conversation: list[dict]) -> str:
    """The rendered system message actually sent (used for the audit hash).

    The ledger records *which* prompt produced an output by hashing this string,
    so it must come from the outgoing conversation rather than from the caller's
    template, which may not have been used verbatim.
    """
    for message in conversation:
        if isinstance(message, dict) and message.get("role") == "system":
            return str(message.get("content") or "")
    return ""


def _request_meta(
    cfg: AgentConfig,
    conversation: list[dict],
    tools: list[dict],
    endpoint: str,
) -> dict:
    """Everything the audit needs to attribute and interpret one call."""
    names: list[str] = []
    for tool in tools or []:
        if isinstance(tool, dict) and tool.get("name"):
            names.append(str(tool["name"]))
    return {
        "provider": cfg.provider(),
        "api": cfg.preset().get("api", ""),
        "model": cfg.model(),
        "base_url": cfg.base_url(),
        "endpoint": endpoint,
        "api_key": cfg.api_key(),
        "system_text": _system_text_of(conversation),
        "messages": conversation,
        "tool_names": names,
    }


def _do_request(
    url: str,
    payload: dict,
    headers: dict,
    params: dict | None,
    *,
    meta: dict | None,
    attempt: int,
    timeout: float = DEFAULT_LLM_TIMEOUT_S,
) -> Any:
    """One instrumented POST. Records the attempt whatever the outcome.

    Every attempt lands in the audit ledger — a 429 that gets retried, a
    transport error that does not, and the 200 that finally works each appear
    with their own duration, so "why did this run take 40 minutes" is answerable
    rather than a guess.
    """
    from app.audit import record_llm_call

    base = {k: v for k, v in (meta or {}).items() if k != "tool_names"}
    tool_calls = [{"name": n} for n in (meta or {}).get("tool_names") or []]
    started = time.time()
    t0 = time.perf_counter()
    try:
        resp = requests.post(url, params=params, json=payload, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        record_llm_call(
            **base,
            request=payload,
            response=None,
            status=0,
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
            attempt=attempt,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            started_at=started,
            tool_calls=tool_calls,
        )
        raise

    body: Any = resp.text
    try:
        body = resp.json()
    except ValueError:
        pass  # a non-JSON error page: the raw text is the record
    record_llm_call(
        **base,
        request=payload,
        response=body,
        status=resp.status_code,
        ok=200 <= resp.status_code < 300,
        error="" if resp.status_code < 400 else str(resp.text)[:600],
        attempt=attempt,
        duration_ms=int((time.perf_counter() - t0) * 1000),
        started_at=started,
        tool_calls=tool_calls,
    )
    return resp


def _loopback_in_container_hint(url: str, error: str) -> str:
    """Explain the one connection failure that is never a provider problem.

    A backend running in a container that is configured with a loopback base URL
    (``127.0.0.1`` / ``localhost``) is talking to itself: the model server on the host is
    unreachable at that address, and the resulting "connection refused" says nothing about
    why. This exact case cost a support round trip, so the error now names it.
    """
    try:
        from urllib.parse import urlparse

        host = (urlparse(url).hostname or "").strip().lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            return ""
        in_container = os.path.exists("/.dockerenv")
        if not in_container:
            return ""
        return (
            " Hint: this backend is running in a container, so 127.0.0.1 is the container "
            "itself, not your machine. Point the provider's base URL at the host: use "
            "http://host.docker.internal:<port>/v1 — or, if the server rejects that hostname "
            "(DNS-rebinding protection), its gateway IP, e.g. http://192.168.65.254:<port>/v1."
        )
    except Exception:  # noqa: BLE001 — a hint must never mask the real error
        return ""


def _post_with_retry(
    url: str,
    payload: dict,
    headers: dict,
    params: dict | None = None,
    meta: dict | None = None,
    *,
    timeout: float = DEFAULT_LLM_TIMEOUT_S,
) -> Any:
    """POST with bounded backoff on 429 (rate limits / quota exhaustion).

    Honors the provider's suggested retry delay when present (e.g. Gemini's
    "Please retry in 20.17s") and caps the total wait. After the first 429 a
    12 s inter-request gap is enforced **for that provider identity only**
    (matches a ~5 req/min free Tier quota) so successive calls don't burst and
    re-trigger the window without penalising a different provider running
    alongside it.

    Daily-per-model quota exhaustion (Gemini free tier caps at ~20
    requests/day/model) cannot be retried into — we detect the "per day"
    quota id in the error payload and fail fast with a clear message
    instead of spinning through bounded backoff.

    ``meta`` is the audit attribution (provider / model / rendered system prompt
    / tool names). Without it the call is still recorded, just unattributed.
    """
    key = _pacing_key(meta)
    _pace(key)
    resp = None
    last_err: str | None = None
    for attempt in range(1, MAX_LLM_ATTEMPTS + 1):
        try:
            _mark_request(key)
            resp = _do_request(
                url, payload, headers, params, meta=meta, attempt=attempt, timeout=timeout
            )
        except requests.RequestException as exc:
            last_err = str(exc)
            resp = None
            time.sleep(min(2.0 * attempt, 15))
            continue
        if resp.status_code != 429:
            if resp.status_code < 400:
                _unthrottled(key)
            return resp
        last_err = resp.text[:600]
        if "quota" in resp.text.lower() and ("perday" in resp.text.lower() or "per day" in resp.text.lower()):
            raise LLMError(
                "Provider daily quota exhausted (free tier day limit reached "
                "for this model). Retry tomorrow, or switch model/provider in Settings."
            )
        _throttled(key)
        delay = 5.0 * attempt
        m = re.search(r"retry in ([0-9.]+)\s*s?", resp.text, re.IGNORECASE)
        if m:
            try:
                delay = float(m.group(1))
            except ValueError:
                pass
        ra = resp.headers.get("Retry-After")
        if ra:
            try:
                delay = float(ra)
            except ValueError:
                pass
        time.sleep(min(delay + 1.0, 60))
    if resp is None:
        raise LLMError(
            f"Request failed after {MAX_LLM_ATTEMPTS} attempts: {last_err}"
            + _loopback_in_container_hint(url, str(last_err or ""))
        )
    raise LLMError(f"LLM API error 429 after {MAX_LLM_ATTEMPTS} attempts: {last_err}")


def _post(
    url: str,
    payload: dict,
    headers: dict,
    params: dict | None = None,
    meta: dict | None = None,
    *,
    timeout: float | None = None,
) -> Any:
    """Call :func:`_post_with_retry`, tolerating a pre-audit stub.

    The ``params`` and ``meta`` arguments are additive, and callers legitimately
    monkeypatch ``_post_with_retry`` with the original three-argument signature
    (the panel suite does exactly that to drive the native-tools fallback path).
    Rather than breaking those seams, this wrapper measures the target and passes
    only the arguments it actually accepts.
    """
    try:
        parameters = list(inspect.signature(_post_with_retry).parameters.values())
    except (TypeError, ValueError):  # builtins / exotic callables
        parameters = []
    names = {p.name for p in parameters}
    variadic = any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in parameters)

    args: list[Any] = [url, payload, headers]
    if not parameters or variadic or "params" in names:
        args.append(params)
    kwargs: dict[str, Any] = {}
    if meta is not None and (variadic or (not parameters) or "meta" in names):
        kwargs["meta"] = meta
    if timeout is not None and (variadic or (not parameters) or "timeout" in names):
        kwargs["timeout"] = timeout
    return _post_with_retry(*args, **kwargs)


def _tools_description(tools: list[dict]) -> str:
    lines = []
    for t in tools:
        params = t.get("parameters", {})
        props = params.get("properties", {})
        required = params.get("required", [])
        sig = []
        for k, v in props.items():
            sig.append(f"{k}{'*' if k in required else ''}: {v.get('type','any')}")
        lines.append(
            f"- {t['name']}({', '.join(sig)}) — {t.get('description','')}"
        )
    return "\n".join(lines)


def _finish_reason_of(data: dict) -> str:
    """Extract the OpenAI-style finish_reason from a chat completion response
    ('' when absent). 'length' means the output hit max_tokens and was cut."""
    try:
        return str(data.get("choices", [{}])[0].get("finish_reason") or "")
    except Exception:  # noqa: BLE001
        return ""


def _native_tools(tools: list[dict]) -> list[dict]:
    """Convert our tool schemas into OpenAI-style native function definitions.

    Used by providers that support real function calling (feature #22):
    OpenAI-compatible servers (incl. LM Studio / Ollama), Anthropic and
    Gemini. The text-JSON protocol remains as fallback.
    """
    out = []
    for t in tools:
        params = t.get("parameters") or {"type": "object", "properties": {}}
        fn = {
            "name": t["name"],
            "description": t.get("description", ""),
            "parameters": params,
        }
        out.append({"type": "function", "function": fn})
    return out


class BaseClient:
    api = "base"

    def __init__(self, cfg: AgentConfig) -> None:
        self.cfg = cfg

    def _build_messages(self, messages: list[dict], tools: list[dict]) -> list[dict]:
        convo = []
        # Fold prior tool protocol instructions into a single system message.
        system_parts = []
        for m in messages:
            if m["role"] == "system":
                system_parts.append(m["content"])
        system = "\n\n".join(system_parts)
        if tools:
            system += "\n\n" + TOOL_PROTOCOL.replace("{tools}", _tools_description(tools))
        convo.append({"role": "system", "content": system})
        for m in messages:
            if m["role"] == "system":
                continue
            role = "user" if m["role"] == "result" else m["role"]
            convo.append({"role": role, "content": m["content"]})
        return convo

    def parse_reply(self, content: str) -> dict[str, Any]:
        """Turn raw model text into {"tool_calls": [...]} or {"report": "..."}."""
        text = (content or "").strip()
        # tolerate fenced json
        if text.startswith("```"):
            lines = text.splitlines()
            lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines).strip()
        # find the first balanced {...} object (string/escape aware)
        obj = self._extract_json_object(text)
        if obj is not None:
            parsed = obj
            if isinstance(parsed, dict) and "tool" in parsed and isinstance(parsed["tool"], dict):
                return {"tool_calls": [parsed["tool"]]}
            # Batched protocol (feature: conserve tool rounds) — several
            # independent calls in one reply.
            if isinstance(parsed, dict) and "tool_calls" in parsed and isinstance(parsed["tool_calls"], list):
                calls = [c for c in parsed["tool_calls"] if isinstance(c, dict) and c.get("name")]
                if calls:
                    return {"tool_calls": calls}
            if isinstance(parsed, dict) and "report" in parsed:
                return {"report": str(parsed["report"])}
        # The reply looks like a JSON tool call that got truncated or wrapped
        # in prose — that's an error, not a final report.
        if re.search(r'\{?\s*"tool"\s*:', text) or re.search(r'"name"\s*:\s*"', text):
            return {"error": "malformed tool call JSON"}
        return {"report": content or ""}

    @staticmethod
    def _extract_json_object(text: str) -> dict[str, Any] | None:
        """Return the first parseable top-level JSON object in a string.

        Tolerates surrounding prose, nested braces and escaped quotes inside
        string values. If the object looks truncated (unbalanced braces), tries
        repairing it by appending missing closing braces — local models often
        get cut off right at the end of a large args list.
        """
        start = text.find("{")
        while start != -1:
            # walk with a simple depth counter, counting braces outside strings
            depth = 0
            in_str = False
            esc = False
            balanced_end = -1  # index where the first balanced close occurs
            for i in range(start, len(text)):
                ch = text[i]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == '"':
                        in_str = False
                    continue
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        balanced_end = i
                        break
            if balanced_end != -1:
                chunk = text[start : balanced_end + 1]
                try:
                    return json.loads(chunk)
                except json.JSONDecodeError:
                    start = text.find("{", start + 1)
                    continue
            # truncated: the walk never found a balanced close. Try appending
            # up to a handful of closing braces (models regularly drop braces
            # at the tail when the reply is cut off).
            if depth > 0:
                for extra in range(1, 5):
                    try:
                        return json.loads(text[start:] + "}" * extra)
                    except json.JSONDecodeError:
                        continue
            start = text.find("{", start + 1)
        return None

    def _finish_reply(self, content: str) -> dict[str, Any]:
        """Attach the raw model text to the parsed reply (useful for errors)."""
        reply = self.parse_reply(content)
        reply["raw"] = content or ""
        return reply

    def chat(self, messages: list[dict], tools: list[dict]) -> dict[str, Any]:
        raise NotImplementedError


class OpenAIClient(BaseClient):
    api = "openai"

    def chat(self, messages, tools):
        with acquire_endpoint(self.cfg.base_url()) as base_url:
            url = f"{base_url.rstrip('/')}/chat/completions"
            conversation = self._build_messages(messages, tools)
            meta = _request_meta(self.cfg, conversation, tools, url)
            meta["base_url"] = base_url
            payload: dict[str, Any] = {
                "model": self.cfg.model(),
                "messages": conversation,
                "temperature": self.cfg.temperature(),
                # Configurable output cap (default 16384): local thinking models
                # (qwen3.x / gemma) spend a large share on reasoning_content, and a
                # too-small max_tokens truncates the final report mid-sentence.
                "max_tokens": self.cfg.max_tokens(),
            }
            headers = {"Content-Type": "application/json"}
            key = self.cfg.api_key()
            if key:
                headers["Authorization"] = f"Bearer {key}"
            if "opencode.ai" in url.lower():
                if not getattr(self, "_opencode_session_id", ""):
                    self._opencode_session_id = f"ses_{uuid.uuid4().hex[:16]}"
                headers["x-opencode-session"] = self._opencode_session_id
            native = bool(tools)
            if native:
                payload["tools"] = _native_tools(tools)
            timeout = _request_timeout(self.cfg)
            try:
                resp = _post(url, payload, headers, meta=meta, timeout=timeout)
            except LLMError:
                raise
            if resp.status_code == 400 and native and "tools" in payload:
                # Server doesn't accept native function schemas: fall back to the
                # text-JSON tool protocol (feature #22). The messages were built
                # with TOOL_PROTOCOL already, so this stays coherent.
                payload.pop("tools")
                resp = _post(url, payload, headers, meta=meta, timeout=timeout)
            if resp.status_code != 200:
                raise LLMError(f"LLM API error {resp.status_code}: {resp.text[:600]}")
        data = resp.json()
        content, calls = self._parse(data)
        finish_reason = _finish_reason_of(data)

        if not calls and not (content or "").strip() and native and "tools" in payload:
            # Some local models (e.g. Gemma on LM Studio) don't support native
            # function calling and reply with EMPTY content rather than a 400.
            # Retry once with the text-JSON protocol before giving up.
            payload.pop("tools")
            try:
                resp = _post(url, payload, headers, meta=meta, timeout=timeout)
            except LLMError:
                raise
            if resp.status_code == 200:
                data = resp.json()
                content, calls = self._parse(data)
                finish_reason = _finish_reason_of(data)

        if calls:
            return {"tool_calls": calls, "raw": content or str(calls), "finish_reason": finish_reason}
        if not (content or "").strip():
            # thinking models (Qwen3/Gemma/DeepSeek) may only emit
            # reasoning_content with an empty content field — surface it as
            # raw so the runner can nudge rather than guessing.
            raw = ""
            try:
                msg = data.get("choices", [{}])[0].get("message", {})
                raw = msg.get("reasoning_content") or msg.get("reasoning") or ""
            except Exception:  # noqa: BLE001
                raw = ""
            reply = self._finish_reply("")
            reply["raw"] = raw or reply.get("raw") or ""
            reply["finish_reason"] = finish_reason
            return reply
        reply = self._finish_reply(content)
        reply["finish_reason"] = finish_reason
        return reply

    def _parse(self, data: dict) -> tuple[str, list[dict]]:
        """Extract (content, tool_calls) from an OpenAI-style completion."""
        try:
            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"Unexpected response shape: {str(data)[:600]}") from exc
        calls = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except json.JSONDecodeError:
                args = {}
            calls.append({"name": fn.get("name", ""), "args": args})
        return content, calls


class AnthropicClient(BaseClient):
    api = "anthropic"

    def chat(self, messages, tools):
        url = "https://api.anthropic.com/v1/messages"
        convo = self._build_messages(messages, tools)
        system = "\n\n".join(m["content"] for m in convo if m["role"] == "system")
        rest = [
            {"role": m["role"], "content": m["content"]}
            for m in convo
            if m["role"] in ("user", "assistant")
        ]
        payload: dict[str, Any] = {
            "model": self.cfg.model(),
            "max_tokens": self.cfg.max_tokens(),
            "temperature": self.cfg.temperature(),
            "messages": rest,
        }
        if system:
            payload["system"] = system
        native = bool(tools)
        if native:
            payload["tools"] = [
                {
                    "name": t["name"],
                    "description": t.get("description", ""),
                    "input_schema": t.get("parameters", {"type": "object", "properties": {}}),
                }
                for t in tools
            ]
        headers = {
            "x-api-key": self.cfg.api_key(),
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        meta = _request_meta(self.cfg, convo, tools, url)
        try:
            resp = _post(
                url, payload, headers, meta=meta, timeout=_request_timeout(self.cfg)
            )
        except LLMError:
            raise
        if resp.status_code != 200:
            raise LLMError(f"LLM API error {resp.status_code}: {resp.text[:600]}")
        data = resp.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        calls = []
        for b in data.get("content", []):
            if b.get("type") == "tool_use":
                calls.append({"name": b.get("name", ""), "args": b.get("input", {})})
        stop_reason = str(data.get("stop_reason") or "")
        finish_reason = "length" if stop_reason == "max_tokens" else stop_reason
        if calls:
            return {"tool_calls": calls, "raw": text, "finish_reason": finish_reason}
        reply = self._finish_reply(text)
        reply["finish_reason"] = finish_reason
        return reply


class GeminiClient(BaseClient):
    api = "gemini"

    def chat(self, messages, tools):
        base = self.cfg.base_url().rstrip("/") or "https://generativelanguage.googleapis.com"
        key = self.cfg.api_key()
        url = f"{base}/v1beta/models/{self.cfg.model()}:generateContent"
        params = {"key": key} if key else {}
        system = None
        contents = []
        conversation = self._build_messages(messages, tools)
        for m in conversation:
            if m["role"] == "system":
                system = (system + "\n\n" + m["content"]) if system else m["content"]
                continue
            role = "model" if m["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": m["content"]}]})
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {"temperature": self.cfg.temperature()},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        if tools:
            payload["tools"] = [
                {
                    "functionDeclarations": [
                        {
                            "name": t["name"],
                            "description": t.get("description", ""),
                            "parameters": t.get("parameters", {"type": "object", "properties": {}}),
                        }
                        for t in tools
                    ]
                }
            ]
        meta = _request_meta(self.cfg, conversation, tools, url)
        try:
            resp = _post(
                url,
                payload,
                {},
                params=params,
                meta=meta,
                timeout=_request_timeout(self.cfg),
            )
        except LLMError:
            raise
        if resp.status_code != 200:
            raise LLMError(f"LLM API error {resp.status_code}: {resp.text[:600]}")
        data = resp.json()
        try:
            parts = data["candidates"][0]["content"]["parts"]
        except (KeyError, IndexError) as exc:
            raise LLMError(f"Unexpected response shape: {str(data)[:600]}") from exc
        text = "".join(p.get("text", "") for p in parts if "text" in p)
        calls = []
        for p in parts:
            fc = p.get("functionCall")
            if fc:
                calls.append({"name": fc.get("name", ""), "args": fc.get("args", {})})
        try:
            fr_raw = str(data["candidates"][0].get("finishReason") or "")
        except Exception:  # noqa: BLE001
            fr_raw = ""
        finish_reason = "length" if fr_raw.upper() == "MAX_TOKENS" else fr_raw.lower()
        if calls:
            return {"tool_calls": calls, "raw": text, "finish_reason": finish_reason}
        reply = self._finish_reply(text)
        reply["finish_reason"] = finish_reason
        return reply


class MockClient(BaseClient):
    """Deterministic simulated agent for offline testing / dry-run.

    Runs a canned research plan: screens the universe, sweeps `sma_cross` fast
    window on SPY, runs Monte Carlo on the leader, then compares leading
    strategies across a few names, finishing with a short evidence-based
    report. No external API is called — every experiment really executes.
    """

    api = "mock"

    def chat(self, messages, tools):
        done = sum(1 for m in messages if m["role"] == "result")
        plan = [
            {"name": "available_symbols", "args": {}},
            {"name": "backtest", "args": {"symbol": "SPY", "strategy": "sma_cross"}},
            {"name": "parameter_sweep", "args": {"symbol": "SPY", "strategy": "sma_cross", "param_key": "fast", "values": [5, 10, 15, 20, 30, 45]}},
            {"name": "train_test", "args": {"symbol": "SPY", "strategy": "sma_cross", "param_key": "fast", "values": [10, 20, 30, 45]}},
            {"name": "monte_carlo", "args": {"symbol": "SPY", "strategy": "sma_cross", "n_sims": 100}},
            {"name": "strategy_compare", "args": {"symbols": ["SPY", "QQQ", "GLD"], "strategies": ["sma_cross", "rsi", "golden_cross"]}},
            {"name": "portfolio_backtest", "args": {"symbols": ["SPY", "QQQ", "GLD"], "strategy": "sma_cross"}},
        ]
        if done < len(plan):
            return {"tool_calls": [plan[done]]}
        return {
            "report": (
                "## Mock research report (dry-run)\n\n"
                "This session ran against the **mock** provider: every experiment "
                "executed on real cached data, but the reasoning was simulated.\n\n"
                "1. Screened the cached universe.\n"
                "2. Baseline `sma_cross` on SPY.\n"
                "3. Swept the `fast` SMA window (5–100) and ran a train/test "
                "protocol to check parameter stability.\n"
                "4. Ran 100-simulation Monte Carlo on the leader.\n"
                "5. Compared `sma_cross`, `rsi`, `golden_cross` "
                "across SPY/QQQ/GLD, then a 3-asset portfolio.\n\n"
                "Connect a real provider in **Settings** and re-run this brief for "
                "genuine analysis and recommendations."
            )
        }


def make_client(cfg: AgentConfig) -> BaseClient:
    api = cfg.preset()["api"]
    if api == "openai":
        return OpenAIClient(cfg)
    if api == "anthropic":
        return AnthropicClient(cfg)
    if api == "gemini":
        return GeminiClient(cfg)
    if api == "mock":
        return MockClient(cfg)
    raise LLMError(f"Unsupported provider backend: {cfg.provider()}")


# ------------------------------------------------------- audited entry point ---

def call(
    client: BaseClient,
    messages: list[dict],
    tools: list[dict] | None = None,
    *,
    role: str = "other",
    round: int = 0,
    prompt_id: str = "",
    prompt_version: int = 0,
) -> dict[str, Any]:
    """The audited way to talk to a model: ``client.chat`` + attribution.

    Every out-of-loop LLM pass (critic, debate, risk triad, panel moderator,
    brief parsing, planner, earnings, outcome reflection) goes through here so
    the ledger can say *which* pass a call belonged to. The runner's own loop
    calls it too, passing ``round``.

    ``role``/``round``/``prompt_id``/``prompt_version`` are pushed onto the audit
    context for the duration of the call; the transport layer
    (:func:`_post_with_retry`) reads them back when it writes the row. The chat
    contract is unchanged — this returns exactly what ``client.chat`` returns.
    """
    from app.audit.context import audit_context

    with audit_context(
        role=role or "other",
        round=round,
        prompt_id=prompt_id,
        prompt_version=prompt_version,
    ):
        reply = client.chat(messages, tools or [])
    # The prompt identity is a property of the *reply*, so it is stamped onto the
    # reply for the caller (and the runner persists it on the session).
    if isinstance(reply, dict) and prompt_id:
        reply.setdefault("prompt_id", prompt_id)
        reply.setdefault("prompt_version", prompt_version)
    return reply