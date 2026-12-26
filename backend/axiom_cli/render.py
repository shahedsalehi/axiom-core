"""Terminal output for the Axiom CLI.

Two modes, and the split is a contract rather than a preference:

* **Human** -- tables, headings, wrapped prose. Uses `rich` when it is installed and degrades to
  plain text when it is not, because the CLI must work on a stock install with no extras.
* **`--json`** -- machine-readable, stable keys, nothing else on stdout. Scripts and `jq` depend on
  it, so a key rename is a breaking change and `tests/test_cli.py` pins the key sets.

Every value that reaches the screen goes through `json_safe` first: the API is supposed to be
JSON-safe already, but a NaN reaching a table formatter is ugly and a NaN reaching JSON is invalid.
"""

from __future__ import annotations

import json
import math
import sys
from typing import Any

__all__ = [
    "bold",
    "dim",
    "error",
    "heading",
    "json_safe",
    "kv",
    "ok",
    "print_json",
    "table",
    "warn",
    "wrap_text",
]

_RESET = "\033[0m"
_BOLD = "\033[1m"
_DIM = "\033[2m"
_GREEN = "\033[32m"
_YELLOW = "\033[33m"
_RED = "\033[31m"
_CYAN = "\033[36m"


def _colour(code: str, text: str) -> str:
    """Colour only when stdout is a terminal, so pipes stay clean."""
    if not sys.stdout.isatty():
        return text
    return f"{code}{text}{_RESET}"


def bold(text: str) -> str:
    return _colour(_BOLD, str(text))


def dim(text: str) -> str:
    return _colour(_DIM, str(text))


def ok(text: str) -> str:
    return _colour(_GREEN, str(text))


def warn(text: str) -> str:
    return _colour(_YELLOW, str(text))


def error(text: str) -> str:
    return _colour(_RED, str(text))


def heading(text: str) -> str:
    return _colour(_CYAN + _BOLD, str(text))


def json_safe(obj: Any) -> Any:
    """Recursively make a value JSON-safe.

    NaN and infinity become null: they are not valid JSON, and a value that cannot survive a round
    trip is worse than a missing one. Mirrors `agent.tools._clean`, which the API already uses.
    """
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, float):
        return None if (math.isnan(obj) or math.isinf(obj)) else obj
    if isinstance(obj, dict):
        return {str(k): json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [json_safe(v) for v in obj]
    # numpy / decimal / datetime shapes the API should have normalised already.
    for meth in ("item", "isoformat"):
        fn = getattr(obj, meth, None)
        if callable(fn):
            try:
                return json_safe(fn())
            except Exception:  # noqa: BLE001
                break
    return str(obj)


def print_json(value: Any) -> None:
    """The `--json` contract: JSON on stdout and nothing else.

    Written as UTF-8 BYTES rather than through `sys.stdout.write`. On Windows the console encoding
    is cp1252, so a report containing any character outside it -- a minus sign, a curly quote, a
    non-Latin script -- raised UnicodeEncodeError and the command exited 1 with a traceback. JSON is
    defined as UTF-8, so encoding explicitly is the correct thing rather than a workaround.
    """
    text = json.dumps(json_safe(value), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    data = text.encode("utf-8")
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is not None:
        try:
            buffer.write(data)
            buffer.flush()
            return
        except (ValueError, OSError):
            pass
    # A replaced stdout with no usable buffer (captured in tests, or a wrapper).
    sys.stdout.write(text)
    sys.stdout.flush()


def wrap_text(text: str, width: int = 96) -> str:
    """Wrap prose without breaking markdown fences."""
    import textwrap

    lines = str(text or "").splitlines()
    out: list[str] = []
    in_fence = False
    for line in lines:
        if line.strip().startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if in_fence or len(line) <= width:
            out.append(line)
            continue
        out.extend(textwrap.wrap(line, width=width, break_long_words=False) or [line])
    return "\n".join(out)


def table(rows: list[dict], columns: list[tuple[str, str]], *, empty: str = "(none)") -> str:
    """A plain aligned table. `columns` is [(key, heading), ...]."""
    if not rows:
        return dim(empty)
    widths = {}
    for key, title in columns:
        widths[key] = max(
            len(title), max((len(_cell(r.get(key))) for r in rows), default=0)
        )
    header = "  ".join(_pad(title, widths[key]) for key, title in columns)
    sep = "  ".join("-" * widths[key] for key, _ in columns)
    body = [
        "  ".join(_pad(_cell(r.get(key)), widths[key]) for key, _ in columns) for r in rows
    ]
    return "\n".join([bold(header), dim(sep), *body])


def kv(pairs: list[tuple[str, Any]], *, indent: int = 2) -> str:
    """A key/value block, keys dimmed and aligned."""
    if not pairs:
        return ""
    width = max(len(str(k)) for k, _ in pairs)
    pad = " " * indent
    return "\n".join(
        f"{pad}{dim(str(k).ljust(width))}  {_cell(v)}" for k, v in pairs if v is not None
    )


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:,.4g}" if abs(value) < 1e6 else f"{value:,.0f}"
    if isinstance(value, (list, tuple)):
        return ", ".join(_cell(v) for v in value)
    if isinstance(value, dict):
        return json.dumps(json_safe(value), ensure_ascii=False)
    return str(value)


def _pad(text: str, width: int) -> str:
    return text + " " * max(0, width - len(text))
