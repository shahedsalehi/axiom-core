"""One-line brief parsing (feature #23).

Turns a free-text research request into a structured brief (title, objective,
symbols, strategies, context) using the configured LLM, before the agent run
starts. Unknown symbols/strategies are passed through but flagged, so the user
can confirm or correct before running.
"""

from __future__ import annotations

import json
from . import llm
import logging
from typing import Any

log = logging.getLogger(__name__)

PARSE_SYSTEM = """You structure a trading-research request into a JSON brief.
Given a free-text request, reply with ONLY this JSON object:
{
  "title": "short title",
  "objective": "restate the research question in one or two sentences",
  "symbols": ["SPY", ...],
  "strategies": ["sma_cross", ...],
  "context": "any constraints, timeframes, risk preferences, or extra context (or empty string)"
}
Rules:
- Only include symbols/strategies the user actually mentioned or clearly implied.
- Keep the objective faithful to the request; do not invent goals.
- If nothing maps, use empty arrays / empty string.
- No markdown, no commentary."""


def _parse_system() -> str:
    """The brief-parser system prompt, from the prompt registry (feature #93)."""
    from .prompts import active_body

    return active_body("brief.parse", fallback=PARSE_SYSTEM)


def parse_brief(
    client: Any,
    text: str,
    known_symbols: list[str],
    known_strategies: list[str],
) -> dict[str, Any]:
    """Parse a one-line brief into a structured brief dict (never raises)."""
    known_symbols = [s for s in (known_symbols or []) if s]
    known_strategies = [s for s in (known_strategies or []) if s]
    user = text or ""
    if known_symbols:
        user += "\n\nKnown symbols (use their exact tickers): " + ", ".join(known_symbols[:60])
    if known_strategies:
        user += "\nKnown strategy names: " + ", ".join(known_strategies)
    user += '\nReply with the JSON brief only.'

    brief: dict[str, Any] = {
        "title": (text or "Research")[:80],
        "objective": text or "",
        "symbols": [],
        "strategies": [],
        "context": "",
        "parsed_by_llm": False,
        "unrecognized_symbols": [],
        "unrecognized_strategies": [],
    }
    try:
        reply = llm.call(
            client,
            [{"role": "system", "content": _parse_system()}, {"role": "user", "content": user}],
            [],
            role="parse_brief",
            prompt_id="brief.parse",
        )
        if reply.get("tool_calls"):
            # mock/dry-run provider returns a tool call, not a JSON brief
            brief["parsed_by_llm"] = False
            brief["context"] = (
                "Brief parsing requires a real LLM provider — the configured "
                "provider (mock) returned a tool call instead of a structured brief."
            )
            return brief
        raw = reply.get("raw") or reply.get("report") or reply.get("content") or ""
        parsed = _extract_json(raw)
        if not parsed or not isinstance(parsed, dict):
            return brief
        brief["title"] = str(parsed.get("title") or brief["title"])[:120]
        brief["objective"] = str(parsed.get("objective") or text or "")[:2000]
        brief["context"] = str(parsed.get("context") or "")[:2000]
        syms = [str(s).strip().upper() for s in (parsed.get("symbols") or []) if str(s).strip()]
        strats = [str(s).strip() for s in (parsed.get("strategies") or []) if str(s).strip()]
        brief["symbols"] = syms
        brief["strategies"] = strats
        brief["unrecognized_symbols"] = [s for s in syms if s not in known_symbols]
        brief["unrecognized_strategies"] = [s for s in strats if s not in known_strategies]
        brief["parsed_by_llm"] = True
        return brief
    except Exception as exc:  # noqa: BLE001
        log.warning("Brief parsing failed: %s", exc)
        return brief


def _extract_json(raw: str) -> dict | None:
    text = (raw or "").strip()
    start = text.find("{")
    while start != -1:
        depth = 0
        in_str = False
        esc = False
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
                    try:
                        return json.loads(text[start : i + 1])
                    except json.JSONDecodeError:
                        pass
                    break
        start = text.find("{", start + 1)
    return None
