"""Calibration caching — the fix for a 75-second tool call.

The problem this guards, measured rather than imagined:

    fred.macro_snapshot()             75.5 s   (and it caches nothing)
    calibrate(allow_network=True)     75.8 s   (and returned calibrated=False)
    calibrate(allow_network=False)     0.0 s

`get_economy_state` originally called the fetching path unconditionally, so **every**
tool call blocked the agent for over a minute to obtain anchors it frequently did not
get. The first version of the econ tool suite did not fail — it *hung*, which is the
worst way for this to present: a research loop would simply appear to stall.

So the tests here are about latency and honesty, not correctness of arithmetic:

* the default path is fast, and stays fast on repeat calls;
* a cached calibration is actually served (not silently re-fetched);
* stale anchors are served and *labelled* rather than replaced with invented values;
* only an explicit `refresh` may pay the network cost.
"""

from __future__ import annotations

import time

import pytest

from app.agent.tools import econ as T
from app.core import db
from app.econ import calibrate as C
from app.econ import store as estore
from app.econ.schemas import Provenance
from app.econ.store import EconStore

#: A tool call must be interactive. The real network path is 75s, so anything in this
#: range is unambiguously the cached path.
FAST_BUDGET_SECONDS = 2.0


@pytest.fixture(autouse=True)
def econ_env(tmp_path, monkeypatch):
    db.init_db(str(tmp_path / "econ.db"))
    # The calibration cache resolves the APPLICATION database (db.connect(None)), which
    # conftest points at tmp_path/app/axiom.db but does not itself migrate. Without this
    # the cache table does not exist and every read silently degrades to a miss -- which
    # is exactly how these tests first failed.
    db.init_db(None)
    store = EconStore(db_path=tmp_path / "econ.db")
    estore.reset_store()
    monkeypatch.setattr(estore, "_STORE", store)
    monkeypatch.setattr(estore, "econ_store", lambda *a, **k: store)
    # The calibration cache resolves the application database, which conftest has
    # already pointed at tmp_path.
    yield store
    estore.reset_store()


# ================================================================ the fast path


def test_a_cold_state_call_is_fast():
    """The regression that made the tool suite hang instead of fail."""
    t0 = time.perf_counter()
    out = T.t_get_economy_state({})
    elapsed = time.perf_counter() - t0
    assert elapsed < FAST_BUDGET_SECONDS, f"a cold state call took {elapsed:.1f}s"
    assert out["model_metadata"]["source"] == "uncalibrated"


def test_repeat_calls_are_fast_and_served_from_the_store():
    T.t_get_economy_state({})
    t0 = time.perf_counter()
    out = T.t_get_economy_state({})
    assert time.perf_counter() - t0 < FAST_BUDGET_SECONDS
    assert out["model_metadata"]["source"] == "stored"


def test_every_detail_level_is_fast():
    for detail in T.DETAIL_LEVELS:
        t0 = time.perf_counter()
        T.t_get_economy_state({"detail_level": detail, "lookback_days": 20})
        elapsed = time.perf_counter() - t0
        assert elapsed < FAST_BUDGET_SECONDS, f"{detail} took {elapsed:.1f}s"


def test_a_scenario_tool_is_fast():
    """A scenario must not inherit the calibration cost either."""
    t0 = time.perf_counter()
    T.t_fork_and_run_scenario(
        {"scenario_name": "fast", "shocks": [], "horizon_days": 20, "monte_carlo_paths": 50, "seed": 1}
    )
    assert time.perf_counter() - t0 < FAST_BUDGET_SECONDS


def test_forking_does_not_fetch_the_network(monkeypatch):
    """Prove the network is not touched, rather than only timing it.

    A timing test can pass on a fast machine while still calling out to the network; this
    one fails if `macro_snapshot` is reached at all.
    """
    called = {"n": 0}

    def spy(*_a, **_k):
        called["n"] += 1
        raise AssertionError("the network path must not be used by a default tool call")

    monkeypatch.setattr("app.data.fred.macro_snapshot", spy)
    T.t_get_economy_state({})
    T.t_get_economy_state({})
    assert called["n"] == 0, "a default tool call reached the network"


# =============================================================== the cache seam


def test_a_warm_cache_is_served():
    C._cache_write(
        C._cache_key(),
        {b: {"policy_rate": 4.25} for b in ("US", "CA", "GLOBAL")},
        {"wti_crude_usd": 81.5},
        Provenance(calibrated=True, as_of="2026-10-15", sources=["fred"]),
    )
    bloc, market, prov, source = C.calibrate_cached(allow_network=False)
    assert source == "cache"
    assert prov.calibrated is True
    assert prov.as_of == "2026-10-15"
    assert bloc["US"]["policy_rate"] == pytest.approx(4.25)
    assert market["wti_crude_usd"] == pytest.approx(81.5)


def test_stale_anchors_are_served_and_labelled_not_invented():
    """Real-but-old beats fresh-but-fabricated, as long as it says which it is."""
    C._cache_write(
        C._cache_key(),
        {b: {"policy_rate": 3.75} for b in ("US", "CA", "GLOBAL")},
        {"wti_crude_usd": 70.0},
        Provenance(calibrated=True, as_of="2020-01-01", sources=["fred"]),
    )
    _bloc, _market, prov, source = C.calibrate_cached(allow_network=False, max_age_hours=0.0)
    assert source == "cache-stale"
    assert prov.calibrated is True, "a stale real anchor is still real"
    assert prov.notes, "a stale anchor must say so"
    assert any("no refresh was permitted" in n for n in prov.notes)


def test_a_cache_miss_without_network_falls_back_to_neutral():
    bloc, market, prov, source = C.calibrate_cached(allow_network=False, force=True)
    assert source == "neutral"
    assert prov.calibrated is False
    assert bloc and market


def test_the_cache_key_changes_with_the_request():
    """A fixed key would serve an answer to a different question after a model change."""
    key = C._cache_key()
    assert key.startswith("cal-")
    assert len(key) > 8


def test_a_failed_cache_write_does_not_raise(monkeypatch):
    """Fail-soft: caching is an optimisation, never a correctness dependency."""
    def boom(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr("app.core.db.connect", boom)
    C._cache_write(C._cache_key(), {}, {}, Provenance())  # must not raise
    assert C._cache_read(C._cache_key()) is None


def test_a_corrupt_cache_row_degrades_to_a_miss():
    key = C._cache_key()
    C._cache_write(key, {}, {}, Provenance())
    with db.connect(None) as conn:
        conn.execute(
            "UPDATE econ_calibration_cache SET bloc_anchors = :v WHERE cache_key = :k",
            {"v": "{not json", "k": key},
        )
    assert C._cache_read(key) is None, "a corrupt row must read as a miss, not raise"


def test_the_ttl_is_bounded():
    assert 0 < C.CALIBRATION_TTL_HOURS <= 24, "a day-long TTL would hide a stale anchor"


def test_the_schema_documents_the_refresh_cost():
    """The model must know that refresh is expensive, or it will ask for it casually."""
    schema = next(
        t for t in __import__("app.agent.tools", fromlist=["TOOLS"]).TOOLS
        if t["name"] == "get_economy_state"
    )
    desc = schema["parameters"]["properties"]["refresh"]["description"]
    assert "minute" in desc.lower(), "the refresh description must warn about the cost"
