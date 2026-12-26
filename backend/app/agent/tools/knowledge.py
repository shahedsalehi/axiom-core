"""Knowledge-base tools: the agent's own long-term memory (feature #25).

Split out of what was a single 63 KB ``tools.py`` (feature #96 follow-up). The
registry, the JSON schemas and dispatch live in :mod:`app.agent.tools._registry`;
this module holds only handlers, which is why it is scannable. Bodies are
unchanged, and ``tests/test_tools_split.py`` pins the registry against a
recorded baseline so a dropped or reordered tool fails the build.
"""

from __future__ import annotations

from ._base import _as_list


def t_remember(params: dict) -> dict:
    """Save a durable learning/insight to the agent knowledge base (#25)."""
    from .knowledge import knowledge_store

    text = str(params.get("text") or params.get("learning") or "").strip()
    if not text:
        return {"error": "Provide the insight text to remember."}
    item = knowledge_store().add(
        text,
        symbols=_as_list(params.get("symbols")),
        strategies=_as_list(params.get("strategies")),
    )
    return {"saved": True, "id": item["id"], "text": item["text"]}


def t_learnings(params: dict) -> dict:
    """List the persistent knowledge base (#25), optionally filtered."""
    from .knowledge import knowledge_store

    items = knowledge_store().list(
        symbols=_as_list(params.get("symbols")),
        strategies=_as_list(params.get("strategies")),
    )
    return {"count": len(items), "learnings": items}


# --------------------------------------------------------------------------
# Options tools (Trading OS #37)
# --------------------------------------------------------------------------
