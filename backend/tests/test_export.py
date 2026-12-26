"""Tests for unified export endpoints (GET /api/export/{kind}).

Follows isolation pattern from tests/test_events.py: tmp_path injection
via module path overrides (PLANS_ROOT etc.) so suite never touches
real data_cache files.
"""
from __future__ import annotations

import csv
import io

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.exportapi import router as export_router


def _client():
    app = FastAPI()
    app.include_router(export_router)
    return TestClient(app)


VALID_KINDS = ["plans", "runs", "journal", "watchlists", "events"]

EXPECTED_COLS = {
    "plans": ["id", "date", "title", "symbol", "kind", "n_ideas", "latest_evaluation", "trade_plan_summary"],
    "runs": ["id", "symbol", "strategy", "strategy_params", "name", "start", "end", "saved_at", "metrics", "has_equity"],
    "journal": ["id", "ts", "date", "symbol", "instrument", "side", "entry", "exit", "qty", "pnl", "setup"],
    "watchlists": ["name", "symbols", "color", "created_at"],
    "events": ["date", "type", "symbol", "name", "note", "source"],
}


def _seed_all(tmp_path, monkeypatch):
    """Seed each store with one row and point exportapi globals to tmp."""
    import app.exportapi as ex

    # ---- plans ----
    plans_root = tmp_path / "plans"
    plans_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ex, "PLANS_ROOT", plans_root)
    from app.agent.plan import PlanStore

    ps = PlanStore(root=plans_root)
    ps.create(
        title="Test Plan",
        report="# Hello\nBody",
        trade_plan=[{"symbol": "AAPL", "side": "long", "entry": 100, "target": 110, "stop": 90}],
        symbol="AAPL",
        kind="manual",
        date="2026-08-21",
    )

    # ---- runs ----
    runs_root = tmp_path / "runs"
    runs_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ex, "RUNS_ROOT", runs_root)
    from app.engine.runstore import RunStore

    rs = RunStore(root=runs_root)
    rs.save({"symbol": "SPY", "strategy": "sma_cross", "strategy_params": {"fast": 10}, "metrics": {"sharpe": 1.2}, "name": "r1", "start": "2020-01-01", "end": "2020-12-31"})

    # ---- journal ----
    journal_path = tmp_path / "journal.json"
    monkeypatch.setattr(ex, "JOURNAL_PATH", journal_path)
    from app.agent.journal import TradeJournal

    tj = TradeJournal(path=journal_path)
    tj.add({"symbol": "TSLA", "side": "long", "entry": 100, "exit": 110, "qty": 10, "date": "2026-08-20", "setup": "breakout"})

    # ---- watchlists ----
    wl_path = tmp_path / "watchlists.json"
    monkeypatch.setattr(ex, "WATCHLISTS_PATH", wl_path)
    from app.watchlists import create_watchlist

    create_watchlist("Tech", ["AAPL", "MSFT"], path=wl_path)

    # ---- events ----
    ev_path = tmp_path / "events.json"
    monkeypatch.setattr(ex, "EVENTS_HISTORY_PATH", ev_path)
    from app.event_history import save_history

    save_history([{"date": "2026-08-25", "type": "earnings", "symbol": "AAPL", "name": "AAPL earnings", "note": "EPS", "source": "yfinance"}], path=ev_path)


def _parse_csv(text: str):
    reader = csv.DictReader(io.StringIO(text))
    return reader.fieldnames, list(reader)


# ---------- CSV header present for each kind ----------


def test_csv_header_per_kind(tmp_path, monkeypatch):
    _seed_all(tmp_path, monkeypatch)
    client = _client()
    for kind in VALID_KINDS:
        resp = client.get(f"/api/export/{kind}?format=csv")
        assert resp.status_code == 200, f"{kind} csv status {resp.status_code} body {resp.text[:500]}"
        assert "text/csv" in resp.headers.get("content-type", "")
        # filename
        cd = resp.headers.get("content-disposition", "")
        assert f"axiom-{kind}-" in cd
        assert cd.endswith('.csv"') or ".csv" in cd
        fieldnames, rows = _parse_csv(resp.text)
        assert fieldnames is not None, f"{kind} missing header"
        for col in EXPECTED_COLS[kind]:
            assert col in fieldnames, f"{kind} header missing {col}: got {fieldnames}"
        assert len(rows) >= 1, f"{kind} csv should have at least one data row when seeded"


def test_csv_default_format_is_csv(tmp_path, monkeypatch):
    _seed_all(tmp_path, monkeypatch)
    client = _client()
    resp = client.get("/api/export/plans")
    assert resp.status_code == 200
    assert "text/csv" in resp.headers.get("content-type", "")


# ---------- JSON shape ----------


def test_json_shape_per_kind(tmp_path, monkeypatch):
    _seed_all(tmp_path, monkeypatch)
    client = _client()
    for kind in VALID_KINDS:
        resp = client.get(f"/api/export/{kind}?format=json")
        assert resp.status_code == 200, f"{kind} json status {resp.status_code}"
        data = resp.json()
        assert isinstance(data, list), f"{kind} json should be list"
        assert len(data) >= 1, f"{kind} json should have >=1 row"
        row = data[0]
        assert isinstance(row, dict)
        for col in EXPECTED_COLS[kind]:
            assert col in row, f"{kind} json row missing {col}: {list(row.keys())}"


def test_json_format_case_insensitive(tmp_path, monkeypatch):
    _seed_all(tmp_path, monkeypatch)
    client = _client()
    resp = client.get("/api/export/plans?format=JSON")
    assert resp.status_code == 200
    assert isinstance(resp.json(), list)


# ---------- 404 unknown kind ----------


def test_404_unknown_kind():
    client = _client()
    resp = client.get("/api/export/bogus?format=csv")
    assert resp.status_code == 404
    detail = resp.json().get("detail", "")
    # must list valid kinds
    for k in VALID_KINDS:
        assert k in detail.lower() or k in detail

    # also json format for same bogus
    resp2 = client.get("/api/export/unknown?format=json")
    assert resp2.status_code == 404


# ---------- 422 bad format ----------


def test_422_bad_format(tmp_path, monkeypatch):
    _seed_all(tmp_path, monkeypatch)
    client = _client()
    resp = client.get("/api/export/plans?format=xml")
    assert resp.status_code == 422
    assert "format" in resp.json().get("detail", "").lower()

    resp2 = client.get("/api/export/runs?format=bad")
    assert resp2.status_code == 422


# ---------- empty-source behavior ----------


def test_empty_source_header_only_csv_and_empty_json(tmp_path, monkeypatch):
    import app.exportapi as ex

    # point all to empty tmp locations (no seeding)
    monkeypatch.setattr(ex, "PLANS_ROOT", tmp_path / "empty_plans")
    monkeypatch.setattr(ex, "RUNS_ROOT", tmp_path / "empty_runs")
    monkeypatch.setattr(ex, "JOURNAL_PATH", tmp_path / "empty_journal.json")
    monkeypatch.setattr(ex, "WATCHLISTS_PATH", tmp_path / "empty_watchlists.json")
    monkeypatch.setattr(ex, "EVENTS_HISTORY_PATH", tmp_path / "empty_events.json")
    # ensure dirs exist so stores don't error
    (tmp_path / "empty_plans").mkdir(parents=True, exist_ok=True)
    (tmp_path / "empty_runs").mkdir(parents=True, exist_ok=True)

    client = _client()
    for kind in VALID_KINDS:
        # CSV: header only, 200
        resp = client.get(f"/api/export/{kind}?format=csv")
        assert resp.status_code == 200, f"{kind} empty csv failed"
        assert "text/csv" in resp.headers.get("content-type", "")
        fieldnames, rows = _parse_csv(resp.text)
        assert fieldnames is not None
        for col in EXPECTED_COLS[kind]:
            assert col in fieldnames
        assert len(rows) == 0, f"{kind} empty csv should have 0 data rows"

        # JSON: empty list
        resp2 = client.get(f"/api/export/{kind}?format=json")
        assert resp2.status_code == 200
        assert resp2.json() == [], f"{kind} empty json should be []"


def test_empty_csv_has_header_line_only(tmp_path, monkeypatch):
    import app.exportapi as ex

    monkeypatch.setattr(ex, "PLANS_ROOT", tmp_path / "empty_plans2")
    (tmp_path / "empty_plans2").mkdir(parents=True, exist_ok=True)
    client = _client()
    resp = client.get("/api/export/plans?format=csv")
    lines = [line for line in resp.text.splitlines() if line.strip() != ""]
    assert len(lines) == 1  # header only
    assert "id" in lines[0] and "title" in lines[0]


# ---------- CSV formula injection ----------
#
# The exported fields include LLM- and user-authored text (plan titles, journal notes,
# report previews). A cell that begins with '=' is executed as a formula when the file
# is opened in Excel/Sheets, so a note is a code-execution vector. The mitigation is a
# leading apostrophe — but only for text, never for a real number, or every exported
# P&L column would stop parsing.


def test_a_formula_shaped_cell_is_defused():
    import app.exportapi as ex

    assert ex._csv_safe("=HYPERLINK('http://evil','click')").startswith("'=")
    assert ex._csv_safe("+cmd|' /C calc'!A0").startswith("'+")
    assert ex._csv_safe("@SUM(A1:A9)").startswith("'@")
    assert ex._csv_safe("\t=1+1").startswith("'\t")


def test_numbers_are_never_quoted():
    import app.exportapi as ex

    for text in ("-12.5", "+3", "-0.0001", "42", "1e-9"):
        assert ex._csv_safe(text) == text
    assert ex._csv_safe(-12.5) == "-12.5"
    assert ex._csv_safe(0.0) == "0.0"
    # Plain text keeps its leading apostrophe-free form.
    assert ex._csv_safe("AAPL") == "AAPL"
    assert ex._csv_safe(None) == ""


def test_the_exported_csv_carries_the_defused_text(tmp_path, monkeypatch):
    import app.exportapi as ex
    from app.agent.journal import TradeJournal

    journal_path = tmp_path / "journal.json"
    monkeypatch.setattr(ex, "JOURNAL_PATH", journal_path)
    TradeJournal(path=journal_path).add(
        {
            "symbol": "TSLA",
            "side": "long",
            "entry": 100,
            "exit": 90,
            "qty": 10,
            "pnl": -100.0,
            "date": "2026-08-20",
            "setup": "breakout",
            "notes": "=cmd|'/C calc'!A0",
        }
    )
    resp = _client().get("/api/export/journal?format=csv")
    assert resp.status_code == 200
    _fields, rows = _parse_csv(resp.text)
    assert rows[0]["notes"].startswith("'=")
    # The numeric P&L is untouched, so the column still parses as a number.
    assert float(rows[0]["pnl"]) == -100.0
