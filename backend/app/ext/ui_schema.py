"""Declarative UI specification validator for Axiom extension plugins.

Plugins are 100% Python: instead of shipping dynamic JS/Svelte bundles, a plugin
may return a declarative ``ui_spec`` dict rendered by Core's ``/ext/[slug]``
host page using existing design-system primitives.

Allowlisted block types:
    stat_grid, table, chart, markdown, form, action_bar, alert, tabs
"""

from __future__ import annotations

import re
from typing import Any

ALLOWED_BLOCK_TYPES = frozenset(
    {
        "stat_grid",
        "table",
        "chart",
        "markdown",
        "form",
        "action_bar",
        "alert",
        "tabs",
    }
)
ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
ALLOWED_STATUS_TONES = frozenset({"gain", "loss", "warn", "info", "neutral", "default"})
ALLOWED_ALERT_TONES = frozenset({"info", "warn", "error", "success"})
ALLOWED_FIELD_TYPES = frozenset(
    {"text", "number", "integer", "boolean", "select", "textarea", "date", "password"}
)

_RAW_SCRIPT_RE = re.compile(r"<\s*script\b|javascript\s*:|on[a-z]+\s*=", re.IGNORECASE)
_EXTERNAL_SCHEME_RE = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)


def _check_safe_text(value: Any, where: str, problems: list[str], *, allow_empty: bool = True) -> None:
    if not isinstance(value, str):
        problems.append(f"{where} must be a string")
        return
    if not allow_empty and not value.strip():
        problems.append(f"{where} must be a non-empty string")
    if _RAW_SCRIPT_RE.search(value):
        problems.append(f"{where} must not contain raw script or inline event handler markup")


def _check_rel_path(value: Any, where: str, problems: list[str]) -> None:
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{where} must be a non-empty relative path starting with '/'")
        return
    path = value.strip()
    if _EXTERNAL_SCHEME_RE.match(path) or path.startswith("//"):
        problems.append(f"{where} must be a relative plugin route, not an external URL")
    elif not path.startswith("/"):
        problems.append(f"{where} must start with '/' (got {path!r})")
    elif ".." in path.split("/"):
        problems.append(f"{where} must not contain '..' path traversal segments")


def _validate_action_target(target: Any, where: str, problems: list[str]) -> None:
    if not isinstance(target, dict):
        problems.append(f"{where} must be an object")
        return
    method = str(target.get("method") or "").upper()
    if method not in ALLOWED_METHODS:
        problems.append(f"{where}.method must be one of {sorted(ALLOWED_METHODS)} (got {method!r})")
    _check_rel_path(target.get("path"), f"{where}.path", problems)


def _validate_block(block: Any, where: str, problems: list[str], depth: int = 0) -> None:
    if depth > 4:
        problems.append(f"{where}: nesting depth exceeds maximum of 4")
        return
    if not isinstance(block, dict):
        problems.append(f"{where} must be an object")
        return
    btype = block.get("type")
    if btype not in ALLOWED_BLOCK_TYPES:
        problems.append(
            f"{where}.type {btype!r} is not allowed (expected one of {sorted(ALLOWED_BLOCK_TYPES)})"
        )
        return
    if "title" in block and block["title"] is not None:
        _check_safe_text(block["title"], f"{where}.title", problems)
    if "description" in block and block["description"] is not None:
        _check_safe_text(block["description"], f"{where}.description", problems)

    if btype == "stat_grid":
        items = block.get("items")
        if not isinstance(items, list):
            problems.append(f"{where}.items must be a list")
        else:
            for i, item in enumerate(items):
                iw = f"{where}.items[{i}]"
                if not isinstance(item, dict):
                    problems.append(f"{iw} must be an object")
                    continue
                _check_safe_text(item.get("label"), f"{iw}.label", problems, allow_empty=False)
                if "value" not in item:
                    problems.append(f"{iw}.value is required")
                elif isinstance(item["value"], str):
                    _check_safe_text(item["value"], f"{iw}.value", problems)
                if item.get("sub") is not None:
                    _check_safe_text(str(item["sub"]), f"{iw}.sub", problems)
                status = item.get("status")
                if status is not None and status not in ALLOWED_STATUS_TONES:
                    problems.append(f"{iw}.status {status!r} is not a valid tone")

    elif btype == "table":
        cols = block.get("columns")
        rows = block.get("rows")
        if not isinstance(cols, list) or not cols:
            problems.append(f"{where}.columns must be a non-empty list")
        else:
            for i, col in enumerate(cols):
                cw = f"{where}.columns[{i}]"
                if not isinstance(col, dict):
                    problems.append(f"{cw} must be an object")
                    continue
                _check_safe_text(col.get("key"), f"{cw}.key", problems, allow_empty=False)
                _check_safe_text(col.get("label"), f"{cw}.label", problems, allow_empty=False)
        if rows is not None and not isinstance(rows, list):
            problems.append(f"{where}.rows must be a list")
        row_actions = block.get("row_actions")
        if row_actions is not None:
            if not isinstance(row_actions, list):
                problems.append(f"{where}.row_actions must be a list")
            else:
                for i, act in enumerate(row_actions):
                    aw = f"{where}.row_actions[{i}]"
                    if not isinstance(act, dict):
                        problems.append(f"{aw} must be an object")
                        continue
                    _check_safe_text(act.get("label"), f"{aw}.label", problems, allow_empty=False)
                    _validate_action_target(act, aw, problems)

    elif btype == "chart":
        _check_safe_text(block.get("title"), f"{where}.title", problems, allow_empty=False)
        option = block.get("option")
        if not isinstance(option, dict):
            problems.append(f"{where}.option must be an ECharts option object")
        height = block.get("height")
        if height is not None and (not isinstance(height, (int, float)) or height < 80 or height > 1200):
            problems.append(f"{where}.height must be between 80 and 1200 pixels")

    elif btype == "markdown":
        content = block.get("content")
        _check_safe_text(content, f"{where}.content", problems)

    elif btype == "form":
        fields = block.get("fields")
        if not isinstance(fields, list) or not fields:
            problems.append(f"{where}.fields must be a non-empty list")
        else:
            for i, f in enumerate(fields):
                fw = f"{where}.fields[{i}]"
                if not isinstance(f, dict):
                    problems.append(f"{fw} must be an object")
                    continue
                _check_safe_text(f.get("name"), f"{fw}.name", problems, allow_empty=False)
                _check_safe_text(f.get("label"), f"{fw}.label", problems, allow_empty=False)
                ftype = f.get("type", "text")
                if ftype not in ALLOWED_FIELD_TYPES:
                    problems.append(f"{fw}.type {ftype!r} is not supported")
        submit = block.get("submit")
        if not isinstance(submit, dict):
            problems.append(f"{where}.submit must be an object")
        else:
            _check_safe_text(submit.get("label"), f"{where}.submit.label", problems, allow_empty=False)
            _validate_action_target(submit, f"{where}.submit", problems)

    elif btype == "action_bar":
        actions = block.get("actions")
        if not isinstance(actions, list) or not actions:
            problems.append(f"{where}.actions must be a non-empty list")
        else:
            for i, act in enumerate(actions):
                aw = f"{where}.actions[{i}]"
                if not isinstance(act, dict):
                    problems.append(f"{aw} must be an object")
                    continue
                _check_safe_text(act.get("label"), f"{aw}.label", problems, allow_empty=False)
                _validate_action_target(act, aw, problems)

    elif btype == "alert":
        tone = block.get("tone", "info")
        if tone not in ALLOWED_ALERT_TONES:
            problems.append(f"{where}.tone {tone!r} must be one of {sorted(ALLOWED_ALERT_TONES)}")
        _check_safe_text(block.get("message"), f"{where}.message", problems, allow_empty=False)

    elif btype == "tabs":
        items = block.get("items")
        if not isinstance(items, list) or not items:
            problems.append(f"{where}.items must be a non-empty list")
        else:
            for i, tab in enumerate(items):
                tw = f"{where}.items[{i}]"
                if not isinstance(tab, dict):
                    problems.append(f"{tw} must be an object")
                    continue
                _check_safe_text(tab.get("id"), f"{tw}.id", problems, allow_empty=False)
                _check_safe_text(tab.get("label"), f"{tw}.label", problems, allow_empty=False)
                sub_blocks = tab.get("blocks")
                if not isinstance(sub_blocks, list):
                    problems.append(f"{tw}.blocks must be a list")
                else:
                    for j, sb in enumerate(sub_blocks):
                        _validate_block(sb, f"{tw}.blocks[{j}]", problems, depth + 1)


def validate_ui_spec(spec: Any, *, mounted_routes: set[tuple[str, str]] | None = None) -> dict[str, Any]:
    """Validate a plugin's declarative ``ui_spec`` dict; raises ValueError with all issues."""
    if not isinstance(spec, dict):
        raise ValueError(f"ui_spec must be an object/dict, got {type(spec).__name__}")
    problems: list[str] = []
    if "title" in spec and spec["title"] is not None:
        _check_safe_text(spec["title"], "ui_spec.title", problems)
    if "subtitle" in spec and spec["subtitle"] is not None:
        _check_safe_text(spec["subtitle"], "ui_spec.subtitle", problems)
    blocks = spec.get("blocks")
    if blocks is not None:
        if not isinstance(blocks, list):
            problems.append("ui_spec.blocks must be a list")
        else:
            for i, blk in enumerate(blocks):
                _validate_block(blk, f"ui_spec.blocks[{i}]", problems)
    else:
        views = spec.get("views")
        if not isinstance(views, list) or not views:
            problems.append("ui_spec must define either 'blocks' or a non-empty 'views' list")
        else:
            for i, view in enumerate(views):
                vw = f"ui_spec.views[{i}]"
                if not isinstance(view, dict):
                    problems.append(f"{vw} must be an object")
                    continue
                _check_safe_text(view.get("id"), f"{vw}.id", problems, allow_empty=False)
                _check_safe_text(view.get("title"), f"{vw}.title", problems, allow_empty=False)
                vblocks = view.get("blocks")
                if not isinstance(vblocks, list):
                    problems.append(f"{vw}.blocks must be a list")
                else:
                    for j, blk in enumerate(vblocks):
                        _validate_block(blk, f"{vw}.blocks[{j}]", problems)
                de = view.get("data_endpoint")
                if de is not None:
                    if not isinstance(de, str):
                        problems.append(f"{vw}.data_endpoint must be a string like 'GET /items'")
                    else:
                        parts = de.strip().split(None, 1)
                        if len(parts) == 2:
                            method, rel = parts[0].upper(), parts[1].strip()
                            if method not in ALLOWED_METHODS:
                                problems.append(f"{vw}.data_endpoint has invalid method {method!r}")
                            _check_rel_path(rel, f"{vw}.data_endpoint", problems)
                            if mounted_routes is not None and (method, rel) not in mounted_routes:
                                problems.append(
                                    f"{vw}.data_endpoint '{method} {rel}' is not declared by plugin routes()"
                                )
                        else:
                            _check_rel_path(de, f"{vw}.data_endpoint", problems)
    if problems:
        raise ValueError("invalid ui_spec: " + "; ".join(problems))
    return spec


def validate_ui_manifest(ui: Any) -> list[str]:
    """Validate optional manifest ``ui`` metadata section; returns list of problem strings."""
    problems: list[str] = []
    if not isinstance(ui, dict):
        return [f"'ui' must be an object (got {type(ui).__name__})"]
    if not isinstance(ui.get("label"), str) or not ui.get("label").strip():
        problems.append("'ui.label' must be a non-empty string")
    else:
        _check_safe_text(ui["label"], "ui.label", problems)
    icon = ui.get("icon")
    if icon is not None and (not isinstance(icon, str) or not re.fullmatch(r"[a-z0-9-]+", icon)):
        problems.append(f"'ui.icon' must be a lowercase lucide icon slug (got {icon!r})")
    views = ui.get("views")
    if views is not None:
        if not isinstance(views, list):
            problems.append("'ui.views' must be a list")
        else:
            seen: set[str] = set()
            for i, v in enumerate(views):
                vw = f"ui.views[{i}]"
                if not isinstance(v, dict):
                    problems.append(f"{vw} must be an object")
                    continue
                vid = v.get("id")
                if not isinstance(vid, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,48}", vid):
                    problems.append(f"{vw}.id must be lowercase slug (got {vid!r})")
                elif vid in seen:
                    problems.append(f"{vw}.id {vid!r} is declared twice")
                else:
                    seen.add(vid)
                if not isinstance(v.get("title"), str) or not v.get("title").strip():
                    problems.append(f"{vw}.title must be a non-empty string")
                if v.get("data_endpoint") is not None:
                    de = str(v["data_endpoint"]).strip()
                    parts = de.split(None, 1)
                    if len(parts) == 2:
                        if parts[0].upper() not in ALLOWED_METHODS:
                            problems.append(f"{vw}.data_endpoint method {parts[0]!r} invalid")
                        _check_rel_path(parts[1], f"{vw}.data_endpoint", problems)
                    else:
                        _check_rel_path(de, f"{vw}.data_endpoint", problems)
    links = ui.get("links")
    if links is not None:
        if not isinstance(links, list):
            problems.append("'ui.links' must be a list")
        else:
            for i, link in enumerate(links):
                lw = f"ui.links[{i}]"
                if not isinstance(link, dict):
                    problems.append(f"{lw} must be an object")
                    continue
                _check_safe_text(link.get("label"), f"{lw}.label", problems, allow_empty=False)
                _check_rel_path(link.get("href"), f"{lw}.href", problems)
    return problems


__all__ = [
    "ALLOWED_BLOCK_TYPES",
    "ALLOWED_FIELD_TYPES",
    "ALLOWED_METHODS",
    "validate_ui_manifest",
    "validate_ui_spec",
]
