"""Tests for typed EvidencePacket persistence, claimlinter checks, and provenance receipts."""

from __future__ import annotations

import json
from pathlib import Path

from app.agent import claimlinter, provenance
from app.core import db
from app.ext import evidence


def _db_target(tmp_path: Path) -> db.DatabaseTarget:
    p = tmp_path / "ev.db"
    db.init_db(p)
    return db.database_target(p)


def test_evidence_packet_store_and_tamper_detection(tmp_path):
    target = _db_target(tmp_path)
    pkt = evidence.make_packet(
        plugin_slug="earnings_calendar",
        tool="earnings_lookup",
        kind="metric",
        symbol="AAPL",
        metric="close_price",
        value=214.5,
        unit="USD",
        session_id="sess-1",
        calibrated=True,
        payload={"symbol": "AAPL", "metric": "close_price", "value": 214.5, "unit": "USD"},
    )
    saved = evidence.store_packet(pkt, db_target=target)
    assert saved["digest_valid"] is True

    loaded = evidence.get_packet(pkt.packet_id, db_target=target)
    assert loaded is not None
    assert loaded["digest_valid"] is True
    assert loaded["symbol"] == "AAPL"
    assert loaded["value"] == 214.5

    # Tamper payload directly in SQLite -> digest check must fail
    with db.connect(target) as conn:
        bad_payload = json.dumps({"symbol": "AAPL", "metric": "close_price", "value": 999.0, "unit": "USD"})
        conn.execute(
            "UPDATE ext_evidence_packets SET payload_json = ? WHERE packet_id = ?",
            (bad_payload, pkt.packet_id),
        )
    tampered = evidence.get_packet(pkt.packet_id, db_target=target)
    assert tampered is not None
    assert tampered["digest_valid"] is False


def test_extract_from_tool_result_creates_packets():
    cfg = {
        "kind": "metric",
        "symbol_field": "symbol",
        "metric_field": "metric",
        "value_field": "value",
        "unit": "USD",
        "calibrated": False,
    }
    pkts = evidence.extract_from_tool_result(
        "demo_sim",
        "demo_forecast",
        cfg,
        {"items": [{"symbol": "SPY", "metric": "fair_value", "value": 512.0}]},
        session_id="s-2",
    )
    assert len(pkts) == 1
    assert pkts[0].symbol == "SPY"
    assert pkts[0].unit == "USD"
    assert pkts[0].calibrated is False


def test_claimlinter_verify_ext_evidence_checks_integrity_units_ticker_and_calibration():
    good = evidence.make_packet(
        plugin_slug="quotes_ext",
        tool="quote_get",
        kind="metric",
        symbol="AAPL",
        metric="price",
        value=214.5,
        unit="USD",
        calibrated=True,
    ).as_dict()
    good["digest_valid"] = True

    sim = evidence.make_packet(
        plugin_slug="sim_ext",
        tool="sim_run",
        kind="simulation",
        symbol="SPY",
        metric="projected",
        value=612.25,
        unit="points",
        calibrated=False,
    ).as_dict()
    sim["digest_valid"] = True

    # 1. Valid match
    ok_res = claimlinter.verify_ext_evidence("AAPL closed at $214.50 USD today.", [good])
    assert ok_res["verified_count"] == 1
    assert ok_res["issues"] == []

    # 2. Unit mismatch (USD packet cited as points)
    unit_res = claimlinter.verify_ext_evidence("AAPL closed at 214.50 points today.", [good])
    assert any(i["kind"] == "unit_mismatch" for i in unit_res["issues"])

    # 3. Cross-ticker mismatch
    x_res = claimlinter.verify_ext_evidence("MSFT closed at $214.50 USD today.", [good])
    assert any(i["kind"] == "cross_ticker_mismatch" for i in x_res["issues"])

    # 4. Uncalibrated cited as observed without caveat
    cal_res = claimlinter.verify_ext_evidence("Observed SPY level was 612.25 points.", [sim])
    assert any(i["kind"] == "uncalibrated_as_observed" for i in cal_res["issues"])

    # 5. Tampered digest
    bad = dict(good)
    bad["digest_valid"] = False
    t_res = claimlinter.verify_ext_evidence("AAPL closed at $214.50 USD.", [bad])
    assert any(i["kind"] == "tampered_evidence_digest" for i in t_res["issues"])


def test_provenance_classifies_verified_receipt():
    pkt = evidence.make_packet(
        plugin_slug="quotes_ext",
        tool="quote_get",
        kind="metric",
        symbol="AAPL",
        metric="price",
        value=214.5,
        unit="USD",
        calibrated=True,
    ).as_dict()
    pkt["digest_valid"] = True

    # Even with empty tool_calls/summaries (simulating 200-char truncation), receipt verifies the claim.
    res = provenance.analyze_provenance(
        "AAPL traded at $214.50 while another unverified number was 88.42.",
        tool_calls=[],
        evidence_packets=[pkt],
    )
    assert res["verified_receipt_count"] == 1
    assert res["unsourced"] == 1
    statuses = {c["token"]: c["status"] for c in res["classifications"]}
    assert statuses["$214.50"] == "VERIFIED_RECEIPT"
    assert statuses["88.42"] == "UNSOURCED"
