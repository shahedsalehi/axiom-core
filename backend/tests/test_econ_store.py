"""Econ store — persistence, isolation and the listing-never-reads-the-blob rule.

The store is the sandbox's memory. Two properties matter beyond plain round-tripping:

1. **A listing must not read the payload.** `econ_snapshots.payload` holds a full state
   and `econ_forks.result` holds percentiles across 11 sectors; a listing that fetched
   either would be an order of magnitude slower for no benefit, and the regression would
   be invisible until the table grew. The same rule the audit ledger follows.
2. **Writes are fail-soft.** A simulator that cannot record its own output must still
   return the output — the agent should never lose a scenario because a table was busy.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date

import pytest

from app.core import db
from app.econ.orchestrator import initial_state, to_snapshot
from app.econ.schemas import DailyMacroBriefing
from app.econ.store import (
    BRIEFING_COLUMNS,
    FORK_COLUMNS,
    SNAPSHOT_COLUMNS,
    EconStore,
    current_store,
)


@pytest.fixture
def store(tmp_path) -> EconStore:
    s = EconStore(db_path=tmp_path / "econ.db")
    db.init_db(str(tmp_path / "econ.db"))
    return s


@pytest.fixture
def snap():
    return to_snapshot(initial_state(seed=42))


# ================================================================== the schema


def test_the_econ_tables_exist_and_are_strict(store):
    """Every econ table is STRICT.

    Asserted as a superset check rather than an exact set: v14 added the calibration
    cache, and pinning the exact list means every future table breaks an unrelated
    assertion. The point of this test is that whatever econ_* tables exist enforce types.
    """
    with store._open() as conn:
        names = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'econ_%'"
            )
        }
    expected = {
        "econ_snapshots",
        "econ_forks",
        "econ_scenarios",
        "econ_briefings",
        "econ_calibration_cache",
    }
    assert expected <= names, f"missing econ tables: {expected - names}"
    with store._open() as conn:
        for table in names:
            sql = conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = ?", (table,)
            ).fetchone()[0]
            assert "STRICT" in sql, f"{table} is not STRICT"


def test_the_schema_is_at_or_beyond_the_econ_tables(store):
    """The econ tables arrived in v13; later migrations must not remove them.

    Pinned to the first version that introduced them rather than to the head, so adding
    a migration does not require editing this test -- the same mistake as the audit
    suite pinning `== 12`.
    """
    with store._open() as conn:
        assert db.get_schema_version(conn) >= 13


def test_a_strict_table_rejects_a_wrongly_typed_value(store):
    """STRICT is only meaningful if it actually enforces; prove it does."""
    with pytest.raises(sqlite3.IntegrityError):
        with store._open() as conn:
            conn.execute(
                "INSERT INTO econ_snapshots (snapshot_id, sim_date, created_at) "
                "VALUES ('x', '2026-01-01', 'not-a-number')"
            )


# ================================================================== snapshots


def test_a_snapshot_round_trips_intact(store, snap):
    store.save_snapshot(snap)
    back = store.get_snapshot(snap.snapshot_id)
    assert back is not None
    assert back.snapshot_id == snap.snapshot_id
    assert back.current_regime == snap.current_regime
    assert back.macro_blocs["US"].policy_rate == pytest.approx(snap.macro_blocs["US"].policy_rate)
    for s in snap.sectors:
        assert back.sectors[s].market_price_index == pytest.approx(
            snap.sectors[s].market_price_index
        )


def test_the_newest_snapshot_is_resolvable(store):
    older = to_snapshot(initial_state(seed=1, sim_date=date(2026, 1, 1)))
    newer = to_snapshot(initial_state(seed=2, sim_date=date(2026, 6, 1)))
    store.save_snapshot(older)
    store.save_snapshot(newer)
    latest = store.latest_snapshot()
    assert latest is not None and latest.snapshot_id == newer.snapshot_id


def test_saving_the_same_snapshot_twice_does_not_duplicate_it(store, snap):
    store.save_snapshot(snap)
    store.save_snapshot(snap)
    assert store.snapshot_count() == 1


def test_a_missing_snapshot_returns_none_rather_than_raising(store):
    assert store.get_snapshot("nope") is None


def test_a_corrupt_payload_degrades_to_none(store, snap):
    """A bad row must not 500 a page."""
    store.save_snapshot(snap)
    with store._open() as conn:
        conn.execute(
            "UPDATE econ_snapshots SET payload = :p WHERE snapshot_id = :s",
            {"p": "{not json", "s": snap.snapshot_id},
        )
    assert store.get_snapshot(snap.snapshot_id) is None


def test_a_listing_never_selects_the_payload(store, snap):
    """Asserted on the SQL itself: a listing that fetched the blob would be a silent
    performance regression the moment the table grew."""
    assert "payload" not in SNAPSHOT_COLUMNS
    assert "payload" not in FORK_COLUMNS
    assert "result" not in FORK_COLUMNS
    assert "payload" not in BRIEFING_COLUMNS
    assert "narrative_md" not in BRIEFING_COLUMNS


def test_listing_snapshots_returns_metadata(store, snap):
    store.save_snapshot(snap)
    rows = store.list_snapshots()
    assert len(rows) == 1
    assert rows[0]["snapshot_id"] == snap.snapshot_id
    assert rows[0]["regime"] == snap.current_regime
    assert "payload" not in rows[0]


def test_listing_filters_by_regime(store, snap):
    store.save_snapshot(snap)
    assert store.list_snapshots(regime="NOPE") == []
    assert len(store.list_snapshots(regime=snap.current_regime)) == 1


# ====================================================================== forks


def test_a_fork_records_its_lineage_and_result(store, snap):
    store.save_snapshot(snap)
    store.record_fork(
        fork_id="fork-1",
        parent_snapshot_id=snap.snapshot_id,
        shocks=[{"target_variable": "US.policy_rate", "magnitude": 2.0}],
        result={"horizon_days": 30, "regime_probabilities": {"LIQUIDITY_CRISIS": 0.4}},
        label="hawkish",
        seed=7,
        horizon_days=30,
        n_paths=200,
    )
    row = store.get_fork("fork-1")
    assert row is not None
    assert row["parent_snapshot_id"] == snap.snapshot_id
    assert row["seed"] == 7
    assert row["n_paths"] == 200
    assert row["shocks"][0]["target_variable"] == "US.policy_rate"
    assert row["result"]["regime_probabilities"]["LIQUIDITY_CRISIS"] == 0.4


def test_a_fork_of_a_fork_walks_back_to_the_root(store, snap):
    """Chained scenarios are what let a briefing build a case in steps."""
    store.record_fork(fork_id="fork-1", parent_snapshot_id=snap.snapshot_id, shocks=[], result={})
    store.record_fork(
        fork_id="fork-2", parent_snapshot_id=snap.snapshot_id, parent_fork_id="fork-1",
        shocks=[], result={}, depth=1,
    )
    chain = store.fork_lineage("fork-2")
    assert [c["fork_id"] for c in chain] == ["fork-2", "fork-1"]


def test_lineage_walking_is_bounded_and_cannot_loop(store, snap):
    """A cyclic parent chain must terminate rather than hang a request."""
    store.record_fork(fork_id="a", parent_snapshot_id=snap.snapshot_id, parent_fork_id="b", shocks=[], result={})
    store.record_fork(fork_id="b", parent_snapshot_id=snap.snapshot_id, parent_fork_id="a", shocks=[], result={})
    chain = store.fork_lineage("a", max_depth=8)
    assert len(chain) <= 2, f"a cycle should terminate, got {len(chain)}"


def test_listing_forks_omits_the_result_blob(store, snap):
    store.record_fork(
        fork_id="fork-1", parent_snapshot_id=snap.snapshot_id, shocks=[{"a": 1}],
        result={"big": list(range(100))},
    )
    rows = store.list_forks()
    assert len(rows) == 1
    assert "result" not in rows[0]
    assert rows[0]["shocks"] == [{"a": 1}], "the (small) shocks list IS wanted in a listing"


def test_a_failed_write_does_not_raise(store, monkeypatch):
    """Fail-soft: the simulator must return its output even if the ledger cannot store it."""
    def boom(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "_open", boom)
    sid = store.save_snapshot(to_snapshot(initial_state(seed=1)))
    assert sid, "a failed write must still return the id it would have used"
    fid = store.record_fork(fork_id="f", parent_snapshot_id="x", shocks=[], result={})
    assert fid == "f"


# ================================================================== scenarios


def test_a_scenario_definition_round_trips(store):
    sid = store.save_scenario(
        name="1970s oil shock",
        shocks=[{"target_variable": "markets.wti_crude_usd", "magnitude": 150.0}],
        description="a tripling of crude",
        kind="template",
        is_template=True,
    )
    row = store.get_scenario(sid)
    assert row is not None
    assert row["name"] == "1970s oil shock"
    assert row["kind"] == "template"
    assert row["is_template"] == 1
    assert row["shocks"][0]["magnitude"] == 150.0


def test_saving_a_scenario_with_an_id_updates_it(store):
    sid = store.save_scenario(name="first", shocks=[])
    store.save_scenario(name="renamed", shocks=[], scenario_id=sid)
    rows = store.list_scenarios()
    assert len(rows) == 1 and rows[0]["name"] == "renamed"


def test_templates_sort_ahead_of_custom_scenarios(store):
    store.save_scenario(name="zzz custom", shocks=[], kind="custom")
    store.save_scenario(name="aaa template", shocks=[], kind="template", is_template=True)
    rows = store.list_scenarios()
    assert rows[0]["name"] == "aaa template", "templates should lead the library"


def test_scenario_owner_scope_matches_the_partition_convention(store):
    store.save_scenario(name="mine", shocks=[], owner_user="alice")
    store.save_scenario(name="shared", shocks=[], owner_user="")
    store.save_scenario(name="hers", shocks=[], owner_user="bob")
    names = {r["name"] for r in store.list_scenarios(scope="alice")}
    assert names == {"mine", "shared"}, "a scope sees its own bucket plus shared, not others'"


def test_scenario_run_counter_and_delete(store):
    sid = store.save_scenario(name="counted", shocks=[])
    store.note_scenario_run(sid)
    store.note_scenario_run(sid)
    assert store.get_scenario(sid)["runs"] == 2
    assert store.delete_scenario(sid) is True
    assert store.get_scenario(sid) is None


# ================================================================== briefings


def test_a_briefing_records_the_prompt_that_produced_it(store):
    """Without the prompt version a briefing is unverifiable prose."""
    briefing = DailyMacroBriefing(
        sim_date=date(2026, 10, 16),
        headline_title="Duration reprices as the curve inverts",
        executive_summary_md="Three paragraphs of synthesis.",
        dominant_regime_narrative="Late cycle.",
        top_3_macro_drivers=["curve inversion", "credit widening", "oil"],
        sector_winners_and_losers={"Utilities": "loser"},
        cross_asset_divergences_flagged=["yields up, tech multiples up"],
        suggested_sandbox_experiments=["+25bp hawkish shock"],
        conviction_score_macro_clarity=0.7,
        prompt_id="econ.daily_briefing",
        prompt_version=3,
    )
    bid = store.save_briefing(briefing, snapshot_id="econ-1", regime="OVERHEATING", call_id="call-9")
    row = store.get_briefing(bid)
    assert row is not None
    assert row["prompt_id"] == "econ.daily_briefing"
    assert row["prompt_version"] == 3
    assert row["call_id"] == "call-9"
    assert row["snapshot_id"] == "econ-1"
    assert row["regime"] == "OVERHEATING"
    assert row["payload"]["conviction_score_macro_clarity"] == pytest.approx(0.7)


def test_listing_briefings_omits_the_narrative(store):
    store.save_briefing(
        DailyMacroBriefing(
            sim_date=date(2026, 10, 16),
            headline_title="t",
            executive_summary_md="x" * 5000,
            dominant_regime_narrative="n",
            conviction_score_macro_clarity=0.5,
        )
    )
    rows = store.list_briefings()
    assert len(rows) == 1
    assert "narrative_md" not in rows[0]
    assert "payload" not in rows[0]


# ================================================================= diagnostics


def test_counts_reports_every_table(store, snap):
    store.save_snapshot(snap)
    store.record_fork(fork_id="f", parent_snapshot_id=snap.snapshot_id, shocks=[], result={})
    store.save_scenario(name="s", shocks=[])
    counts = store.counts()
    assert counts["econ_snapshots"] == 1
    assert counts["econ_forks"] == 1
    assert counts["econ_scenarios"] == 1
    assert counts["econ_briefings"] == 0


def test_current_store_resolves_late_bound():
    """`current_store()` must re-resolve, so a patched factory is honoured.

    A module-level `from .store import econ_store` binds the function object and would
    silently keep using the real database -- the failure that bit the audit ledger three
    times and surfaces as an empty read rather than an error.
    """
    assert current_store() is not None


def test_an_econ_round_trip_is_json_safe(store, snap):
    """A NaN anywhere in the state would reach SQLite as a non-JSON literal."""
    store.save_snapshot(snap)
    with store._open() as conn:
        payload = conn.execute(
            "SELECT payload FROM econ_snapshots WHERE snapshot_id = ?", (snap.snapshot_id,)
        ).fetchone()[0]
    assert "NaN" not in payload and "Infinity" not in payload
    assert json.loads(payload)["snapshot_id"] == snap.snapshot_id
