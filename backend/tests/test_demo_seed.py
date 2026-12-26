"""Tests for auto-seeding showcase demo reports into a fresh Axiom Core database."""

from __future__ import annotations

import json
import sqlite3

from app.core.demo_seed import seed_demo_showcase


def test_demo_seed_is_idempotent_and_skips_non_empty_db(tmp_path):
    fixture = tmp_path / "demo_showcase.json"
    fixture.write_text(
        json.dumps(
            {
                "sessions": [
                    {
                        "id": "demo-stock-nvda",
                        "kind": "stock",
                        "status": "done",
                        "title": "Stock Research — NVDA",
                        "symbols": ["NVDA"],
                        "report": "Grounded NVDA report.",
                    }
                ],
                "plans": [
                    {
                        "id": "plan-demo-nvda",
                        "kind": "stock",
                        "title": "Stock Research — NVDA",
                        "symbol": "NVDA",
                        "session_id": "demo-stock-nvda",
                        "date": "2026-12-25",
                        "report": "Grounded NVDA report.",
                    }
                ],
                "econ_briefings": [
                    {
                        "briefing_id": "econ-demo-1",
                        "sim_date": "2026-12-25",
                        "headline_title": "Illustrative Macro State",
                        "narrative_md": "Simulated output (calibrated=false).",
                        "regime": "expansion",
                        "conviction": 0.5,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    db_path = tmp_path / "fresh.db"
    res1 = seed_demo_showcase(db_path=db_path, fixture_path=fixture, force=True)
    assert res1["seeded"] is True
    assert res1["counts"] == {"sessions": 1, "plans": 1, "econ_briefings": 1}

    # Without force, non-empty DB must be left untouched.
    res2 = seed_demo_showcase(db_path=db_path, fixture_path=fixture, force=False)
    assert res2["seeded"] is False

    conn = sqlite3.connect(str(db_path))
    assert conn.execute("SELECT COUNT(*) FROM agent_sessions").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM econ_briefings").fetchone()[0] == 1
    conn.close()


def test_demo_seed_is_disabled_during_pytest(tmp_path):
    db_path = tmp_path / "pytest_guard.db"
    res = seed_demo_showcase(db_path=db_path, force=False)
    assert res["seeded"] is False
    assert res["reason"] == "disabled"
