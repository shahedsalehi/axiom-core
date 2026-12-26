"""Source-level contracts for two UI behaviours no build check can catch.

`svelte-check` and `vite build` are type/build gates: they cannot see that a reactive
statement stopped tracking the values it renders, or that a stylesheet lost an
accessibility rule. Both failures listed here shipped and were invisible — which is
exactly the failure mode `verify_ui.py` exists for, but these two are cheaper to pin
deterministically than to reproduce in a browser:

1. **Svelte reactive dependencies are statement-level.** `$: if (chart) apply()` only
   re-runs when `chart` changes, NOT when the props `apply()` reads change, because the
   compiler does not look inside the called function. Charts rendered without a `key`
   prop therefore never repainted after their option changed.
2. **`prefers-reduced-motion` has no CSS-less equivalent.** tw-animate-css and every
   `transition-*` utility animate unconditionally unless the stylesheet opts out, and
   canvas charts need their own opt-out (asserted via the Chart contract below).

These are text assertions on purpose: they pin the shape of the fix, not an
implementation detail, and they cost microseconds in the backend suite.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[2] / "web"


def _read(relative: str) -> str:
    path = WEB / relative
    if not path.exists():
        pytest.skip(f"frontend not present at {path}")
    return path.read_text(encoding="utf-8")


def test_chart_primitives_reactive_statement_depends_on_its_props():
    """The apply() call must NAMEDLY reference option and loading.

    `$: if (chart) apply()` compiled to a dependency array containing only `chart`,
    so the twelve call sites that pass no `key` (dashboard, /portfolio, /runs, /data, the
    dive page's four charts, the two AlpacaPortfolio panels, the heatmap and the pattern
    overlay) rendered only whatever option existed at mount. The fix passes the props as
    arguments, which is what registers them.
    """
    source = _read("src/lib/components/Chart.svelte")
    # Ignore the explanatory comments above the statement: they quote the OLD shape.
    code = "\n".join(
        line for line in source.splitlines() if not line.lstrip().startswith(("//", "/*", "*"))
    )
    calls = re.findall(r"\$\:\s*if \(chart\) apply\(([^)]*)\)", code)
    assert calls, "Chart.svelte lost its reactive apply() statement"
    args = [arg.strip() for arg in calls[0].split(",")]
    assert args[:2] == ["option", "loading"], (
        "the reactive apply() must pass option and loading so Svelte tracks them; "
        f"got {args!r}"
    )


def test_chart_turns_echarts_animation_off_for_reduced_motion():
    """ECharts animates on canvas, so the CSS media query cannot reach it."""
    source = _read("src/lib/components/Chart.svelte")
    assert "prefers-reduced-motion: reduce" in source
    assert "merged.animation = false" in source


def test_the_stylesheet_honours_reduced_motion():
    """A global opt-out for tw-animate-css and every transition utility."""
    css = _read("src/app.css")
    block = re.search(r"@media \(prefers-reduced-motion: reduce\)\s*\{(?P<body>.*?)\n\}", css, re.S)
    assert block, "app.css has no prefers-reduced-motion block"
    body = block.group("body")
    for rule in ("animation-duration", "animation-iteration-count", "transition-duration"):
        assert rule in body, f"the reduced-motion block must collapse {rule}"


def test_pattern_overlay_colours_come_from_tokens():
    """The one chart that pasted hex values ignored the theme switcher.

    `patterns.js` had `PATTERN_COLORS = { support: '#22c55e', ... }` read at module
    load, so the dive page's pattern overlay kept the dark palette after switching to
    light. DESIGN.md: tokens only, read when the option is built.
    """
    source = _read("src/lib/patterns.js")
    assert "PATTERN_COLORS" not in source, "pattern colours must not be a constant table"
    for token in ("'--gain'", "'--loss'", "'--warn'", "'--primary'"):
        assert token in source, f"patterns.js does not read the {token} token"


def test_chat_stream_tolerates_crlf_frames():
    """`EventSource` cannot POST, so the parser is hand-written; a proxy that rewrites
    the frame separator to CRLF must not turn a working turn into a silent hang."""
    source = _read("src/lib/api.js")
    start = source.find("chatStream")
    assert start >= 0, "api.js lost chatStream"
    body = source[start : start + 3000]
    assert "replace(/\\r\\n/g, '\\n')" in body, "the SSE buffer is not CRLF-normalised"
