"""Live/paper parity and the `paper=True` literal audit (review #2 Q0-7).

The rule from AGENTS.md is "every live order path answers 403 without the gate". It is easy to
state and easy to miss one route — so this test scans the production tree for the literal that
means "always paper" and fails on any new one. The allowlist is short and each entry is justified.
"""

from __future__ import annotations

import pathlib
import re

import pytest


APP = pathlib.Path(__file__).resolve().parent.parent / "app"

#: Files where a paper-only literal is the *point*, not a slip.
_ALLOWED = {
    # Builds a paper client; the mode is an explicit argument of the helper.
    "data/alpaca.py",
    # Health probes deliberately test paper credentials (never live).
    "syshealth.py",
    # A registry adapter constructed as the paper source in the broker list.
    "brokers/registry.py",
    # `buy-morning-brief` is a paper-only route by name; the OMS still gates it.
    "modules/alpaca/router.py",
    # The probe script lives outside app/ and refuses live keys by construction.
}

_PATTERN = re.compile(r"_alpaca_client\(True\)|_alpaca\(True\)|\bpaper=True\b")


def test_no_production_module_hard_codes_paper_in_the_order_path():
    offenders: list[str] = []
    for path in APP.rglob("*.py"):
        rel = path.relative_to(APP).as_posix()
        if rel in _ALLOWED:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith(("#", '"""', "'''")) or stripped.startswith('"'):
                continue
            if _PATTERN.search(line):
                offenders.append(f"{rel}:{lineno}: {stripped}")
    assert not offenders, "hard-coded paper in production:\n" + "\n".join(offenders)


def test_every_mutating_execution_route_has_the_live_gate():
    """A new mutating route must call `_live_check` (or be submit/halt, which gate themselves)."""
    router = APP / "modules" / "execution" / "router.py"
    text = router.read_text(encoding="utf-8")
    # Each mutating handler body should mention the gate or be one of the two that gate internally.
    handlers = {
        "trim": "api_execution_trim",
        "close": "api_execution_close",
        "stop": "api_execution_stop",
        "queue_cancel": "api_execution_queue_cancel",
    }
    for name, fn in handlers.items():
        if name == "queue_cancel":
            continue  # cancelling a queued intent moves no money
        marker = f"def {fn}("
        assert marker in text, f"{fn} is missing"
        body = text.split(marker, 1)[1].split("\n@router.", 1)[0]
        assert "_live_check(" in body, f"{fn} does not call _live_check"


@pytest.mark.parametrize("mode", ["paper", "live"])
def test_oms_refuses_live_without_the_gate(monkeypatch, mode, tmp_path):
    """A live submission without enable+arm is a refusal, not an order (Q0-7)."""
    from app.execution import oms
    from app.portfolio.ledger import LedgerStore
    from tests.fakes.fake_alpaca import FakeAlpaca

    broker = FakeAlpaca(equity=100_000.0)
    broker.set_price("XLE", 100.0)
    ledger = LedgerStore(db_path=str(tmp_path / "axiom.db"))
    idea = {"symbol": "XLE", "entry": 100.0, "stop": 95.0, "target": 112.0, "bucket": "satellite"}
    if mode == "paper":
        assert oms.submit(idea, client=broker, ledger=ledger)["status"] == "placed"
    else:
        result = oms.submit(idea, client=broker, ledger=ledger, account_mode="live")
        assert result["status"] == "refused" and result["stage"] == "live_gate"
