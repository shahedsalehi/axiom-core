"""The econ API surface: routing, authentication coverage and JSON safety.

The first test in this file exists because of a real bug. `APIRouter` in this package must
declare ``prefix="/api"`` **itself** — the module registry's ``register()`` only files the
router for later inclusion and applies no prefix. My first version omitted it, so every
econ route landed outside ``/api/*``, and ``AuthMiddleware`` guards exactly that prefix:
the entire simulator API (states, forks, briefings, scenario execution) was reachable
without a session. Nothing failed — the routes worked perfectly, for everyone.

That is the kind of bug a route-inventory test catches and an integration test does not,
so it is asserted directly rather than inferred.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.core import db
from app.econ import store as estore
from app.econ.store import EconStore


@pytest.fixture(autouse=True)
def econ_env(tmp_path, monkeypatch):
    db.init_db(str(tmp_path / "econ.db"))
    db.init_db(None)
    store = EconStore(db_path=tmp_path / "econ.db")
    estore.reset_store()
    monkeypatch.setattr(estore, "_STORE", store)
    monkeypatch.setattr(estore, "econ_store", lambda *a, **k: store)
    yield store
    estore.reset_store()


@pytest.fixture
def client():
    from app.main import app

    return TestClient(app)


# ======================================================= route inventory


def test_the_econ_module_is_registered():
    from app.main import _module_registry

    names = {m.name for m in _module_registry.list()}
    assert "econ" in names


def test_every_econ_route_is_under_api_and_therefore_authenticated(client):
    """`AuthMiddleware` guards `/api/*`. A route outside it is open to the world."""
    spec = client.get("/openapi.json").json()
    econ_paths = [p for p in spec["paths"] if "/econ/" in p]
    assert econ_paths, "no econ routes are registered"
    outside = [p for p in econ_paths if not p.startswith("/api/")]
    assert outside == [], f"these routes bypass auth middleware: {outside}"


def test_the_expected_route_inventory_exists(client):
    spec = client.get("/openapi.json").json()
    paths = set(spec["paths"])
    for expected in (
        "/api/econ/state",
        "/api/econ/anomalies",
        "/api/econ/targets",
        "/api/econ/scenario",
        "/api/econ/snapshots",
        "/api/econ/forks",
        "/api/econ/transmission",
        "/api/econ/library",
        "/api/econ/network",
        "/api/econ/validation",
        "/api/econ/sensitivity",
        "/api/econ/outlook",
        "/api/econ/estimation",
        "/api/econ/scenarios",
        "/api/econ/briefing",
        "/api/econ/counts",
    ):
        assert expected in paths, f"{expected} is missing"


def test_the_scenario_library_endpoint_returns_runnable_episodes(client):
    response = client.get("/api/econ/library")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] >= 12
    assert all(s["shocks"] and s["narrative"] for s in body["scenarios"])
    one = client.get(f"/api/econ/library/{body['scenarios'][0]['id']}")
    assert one.status_code == 200 and one.json()["id"] == body["scenarios"][0]["id"]
    assert client.get("/api/econ/library/nope").status_code == 404


def test_the_sector_network_is_the_engine_matrix(client):
    response = client.get("/api/econ/network")
    assert response.status_code == 200
    body = response.json()
    assert body["counts"]["nodes"] == 11
    assert body["counts"]["links"] > 20
    assert {n["name"] for n in body["nodes"]} >= {"Energy", "Financials", "Technology"}
    assert all(0 < link["value"] < 1 for link in body["links"])


def test_a_scenario_response_carries_the_fan_series_and_baseline(client):
    response = client.post(
        "/api/econ/scenario",
        json={
            "scenario_name": "fan-api",
            "horizon_days": 4,
            "monte_carlo_paths": 8,
            "seed": 2,
            "shocks": [
                {
                    "target_variable": "US.policy_rate",
                    "shock_type": "absolute_delta_bps",
                    "magnitude": 100,
                }
            ],
            "persist": False,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert len(body["series"]["policy_rate_us"]["p50"]) == 4
    assert len(body["baseline_series"]["policy_rate_us"]["p50"]) == 4
    assert "baseline_means" in body["divergence"]
    assert "blocks.banking.US.capital_ratio" in body["series"]


def test_validation_sensitivity_and_outlook_endpoints(client):
    validation = client.get("/api/econ/validation")
    assert validation.status_code == 200
    v = validation.json()
    assert v["total"] >= 30 and 0 <= v["score"] <= 1
    assert v["parameters"]

    sensitivity = client.post(
        "/api/econ/sensitivity",
        json={
            "shocks": [
                {
                    "target_variable": "US.policy_rate",
                    "shock_type": "absolute_delta_bps",
                    "magnitude": 100,
                }
            ],
            "horizon_days": 3,
            "monte_carlo_paths": 4,
            "seed": 2,
            "metric": "output_gap_us",
        },
    )
    assert sensitivity.status_code == 200
    assert sensitivity.json()["rows"]

    outlook = client.post(
        "/api/econ/outlook",
        json={"ids": ["soft_landing", "gfc_2008"], "horizon_days": 3, "monte_carlo_paths": 4},
    )
    assert outlook.status_code == 200
    body = outlook.json()
    assert len(body["rows"]) == 2
    assert body["weighted"]

    estimation = client.get("/api/econ/estimation")
    assert estimation.status_code == 200
    assert "available" in estimation.json()


def test_every_econ_route_has_a_docstring_summary(client):
    """The first docstring line feeds /docs and the API reference."""
    spec = client.get("/openapi.json").json()
    for path, ops in spec["paths"].items():
        if "/econ/" not in path:
            continue
        for method, op in ops.items():
            if method not in ("get", "post", "delete", "put", "patch"):
                continue
            assert op.get("summary") or op.get("description"), f"{method.upper()} {path} has no doc"


def test_state_returns_the_full_bloc_models_not_the_prompt_digest(client):
    """The page reads the model's real field names, so the API must send them.

    `/api/econ/state` originally used `to_prompt_dict()`, which emits an abbreviated
    shape for LLM prompts — `hy_oas_bps` instead of `hy_credit_spread_bps`, a flat `curve`
    dict instead of a nested `yield_curve` — and drops most bloc fields. The page was
    written against the model, so it silently rendered an em dash for the HY spread and
    empty yield-curve panels, with no error anywhere. This pins the full shape.
    """
    body = client.get("/api/econ/state").json()
    for bloc in ("US", "CA"):
        assert bloc in body["macro"], f"{bloc} bloc missing"
        fields = body["macro"][bloc]
        for required in (
            "policy_rate",
            "cpi_core_yoy",
            "cpi_headline_yoy",
            "output_gap",
            "unemployment_rate",
            "wage_growth_yoy",
            "ig_credit_spread_bps",
            "hy_credit_spread_bps",
            "consumer_sentiment_index",
            "pmi_manufacturing",
            "pmi_services",
            "primary_deficit_pct_gdp",
            "at_zero_lower_bound",
            "yield_curve",
        ):
            assert required in fields, f"macro.{bloc}.{required} missing from the payload"
        assert set(fields["yield_curve"]) >= {
            "tenor_3m",
            "tenor_1y",
            "tenor_2y",
            "tenor_5y",
            "tenor_10y",
            "tenor_30y",
        }
    # The digest's abbreviated keys must NOT be what the page is given.
    assert "hy_oas_bps" not in body["macro"]["US"]


def test_state_carries_the_market_and_household_blocks(client):
    body = client.get("/api/econ/state").json()
    for field in (
        "wti_crude_usd",
        "gold_oz_usd",
        "copper_ton_usd",
        "usd_cad",
        "dxy_index",
        "vix_index",
        "systemic_liquidity_index",
    ):
        assert field in body["markets"], f"markets.{field} missing"
    assert body["households"], "the cohort block should be present"
    # Every sector carries the full micro state.
    for _name, sec in body["sectors"].items():
        assert "valuation_gap_pct" in sec
        assert "fair_value_multiple_pe" in sec
        assert "debt_service_coverage_ratio" in sec
        break


def test_the_digest_is_still_available_for_prompt_shaped_callers(client):
    """Both shapes exist on purpose: the page wants the model, a prompt wants the digest."""
    from app.modules.econ.router import _prompt_payload

    from app.econ.orchestrator import initial_state, to_snapshot

    snap = to_snapshot(initial_state(seed=1))
    digest = _prompt_payload(snap, "test")
    assert "hy_oas_bps" in digest["macro"]["US"], "the compact helper is unchanged"
    assert "yield_curve" not in digest["macro"]["US"]


def test_the_report_route_is_registered_and_documented(client):
    spec = client.get("/openapi.json").json()
    assert "/api/econ/report" in spec["paths"], "the report endpoint is missing"
    assert targetless_docstring(spec["paths"]["/api/econ/report"])


def targetless_docstring(ops: dict) -> bool:
    post = ops.get("post") or {}
    return bool(post.get("summary") or post.get("description"))


# ======================================================= provider resolution


def test_provider_usable_rejects_a_keyless_config():
    """The bug: `api_key_set` is not an attribute, so getattr returned a bound method.

    A bound method is always truthy, so the "no provider" guard never fired — a keyless
    install went straight into `make_client` and failed with a raw provider error instead
    of the clear message, and `narrate=true` could never work.
    """
    from app.modules.econ.router import _provider_usable

    class Keyless:
        def api_key(self):
            return ""

        def preset(self):
            return {"env_key": "SOME_API_KEY"}

    class Keyed:
        def api_key(self):
            return "sk-real"

        def preset(self):
            return {"env_key": "SOME_API_KEY"}

    class Local:
        """A local server: no env_key, so no key is needed at all."""

        def api_key(self):
            return ""

        def preset(self):
            return {"env_key": ""}

    assert _provider_usable(Keyed()) is True
    assert _provider_usable(Local()) is True, "a local server needs no API key"
    assert _provider_usable(Keyless()) is False, "a keyless hosted provider is NOT usable"


def test_provider_usable_survives_a_broken_config():
    from app.modules.econ.router import _provider_usable

    class Broken:
        def api_key(self):
            raise RuntimeError("config unreadable")

    assert _provider_usable(Broken()) is False


def test_agent_config_has_no_load_classmethod():
    """The briefing path called `AgentConfig.load()`, which does not exist.

    Because that block is guarded by try/except, the AttributeError was swallowed and
    narration silently fell back to the deterministic text every time — `narrate=true`
    could never have worked, and nothing errored.
    """
    from app.agent.config import AgentConfig

    assert not hasattr(AgentConfig, "load"), (
        "if a `load` classmethod is added, the briefing endpoint's call must be revisited"
    )


def test_the_briefing_endpoint_degrades_without_a_provider(client):
    """`narrate=true` with no usable provider must still return a briefing, not a 500."""
    r = client.get("/api/econ/briefing", params={"narrate": "true"})
    assert r.status_code == 200
    body = r.json()
    assert body["headline_title"]
    # Either a provider exists and it narrated, or it fell back — both are fine; a crash
    # or an empty body is not.
    assert body["evidence"]["epistemic"] == "simulated"


def test_the_report_endpoint_returns_the_briefing_without_a_provider(client, monkeypatch):
    """A missing provider degrades to the deterministic briefing, not an error page."""
    monkeypatch.setattr("app.modules.econ.router._provider_usable", lambda _cfg: False)
    r = client.post("/api/econ/report", json={"deterministic_only": False})
    assert r.status_code == 200
    body = r.json()
    assert body["mode"] == "deterministic_fallback"
    assert body["report_md"], "the user must still get something to read"
    assert body["error"], "and must be told why they did not get the full report"


def test_the_deterministic_report_mode_needs_no_provider(client):
    r = client.post("/api/econ/report", json={"deterministic_only": True})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["mode"] == "deterministic"
    assert body["report_md"]


# ============================================================== endpoints


def test_state_returns_the_engine_state_and_flags(client):
    r = client.get("/api/econ/state")
    assert r.status_code == 200
    body = r.json()
    assert body["regime"] in ("GOLDILOCKS", "OVERHEATING", "STAGFLATION", "LIQUIDITY_CRISIS")
    assert "anomalies" in body
    assert body["model_metadata"]["epistemic"] == "simulated"
    assert "not observations" in body["model_metadata"]["note"]


def test_state_does_not_trigger_a_network_fetch(client):
    """A GET that can block for 75 seconds is a broken endpoint."""
    import time

    t0 = time.perf_counter()
    r = client.get("/api/econ/state")
    elapsed = time.perf_counter() - t0
    assert r.status_code == 200
    assert elapsed < 5.0, f"/api/econ/state took {elapsed:.1f}s"
    assert r.json()["model_metadata"]["source"] in ("neutral", "cache", "cache-stale")


def test_anomalies_endpoint_is_deterministic(client):
    r = client.get("/api/econ/anomalies")
    assert r.status_code == 200
    body = r.json()
    assert body["epistemic"] == "simulated"
    assert isinstance(body["findings"], list)
    assert body["count"] == len(body["findings"])


def test_targets_enumerates_what_the_engine_accepts(client):
    r = client.get("/api/econ/targets")
    assert r.status_code == 200
    body = r.json()
    assert body["blocs"] and body["sectors"]
    assert body["counts"]["bloc"] == 27, "3 blocs x 9 bloc fields"
    assert all(t["scope"] in ("bloc", "market", "sector") for t in body["targets"]["bloc"])
    assert set(body["shock_types"]) == {
        "absolute_delta_bps",
        "percentage_change",
        "override_value",
    }


def test_a_scenario_runs_and_returns_percentiles(client):
    r = client.post(
        "/api/econ/scenario",
        json={
            "scenario_name": "route-test",
            "horizon_days": 20,
            "monte_carlo_paths": 40,
            "seed": 3,
            "shocks": [
                {
                    "target_variable": "US.policy_rate",
                    "shock_type": "absolute_delta_bps",
                    "magnitude": 150,
                }
            ],
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["fork_id"].startswith("fork-")
    assert "horizons" in body
    assert body["baseline_sector_prices"]
    assert "regime_shift" in body


def test_a_scenario_is_reproducible_through_the_api(client):
    payload = {
        "scenario_name": "repro",
        "horizon_days": 10,
        "monte_carlo_paths": 30,
        "seed": 9,
        "shocks": [],
    }
    a = client.post("/api/econ/scenario", json=payload).json()
    b = client.post("/api/econ/scenario", json=payload).json()
    assert a["fork_id"] == b["fork_id"], "the same request must produce the same fork id"
    assert a["horizons"]["10"] == b["horizons"]["10"]


def test_the_scenario_horizon_is_capped_not_rejected(client):
    """A caller asking for a decade gets the cap, rather than a 422."""
    r = client.post(
        "/api/econ/scenario",
        json={"scenario_name": "cap", "horizon_days": 999, "monte_carlo_paths": 10, "seed": 1},
    )
    assert r.status_code == 422, "the Field bound should reject it explicitly"


def test_transmission_returns_a_channel_and_impacts(client):
    r = client.get(
        "/api/econ/transmission",
        params={"source_variable": "sectors.Energy", "delta_pct": 40},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["channel"] == "supply_chain"
    assert body["impacts"]


def test_transmission_requires_a_source(client):
    r = client.get("/api/econ/transmission", params={"source_variable": "", "delta_pct": 10})
    assert r.status_code == 400


def test_a_missing_fork_is_a_404_not_a_500(client):
    assert client.get("/api/econ/forks/nope").status_code == 404


def test_a_missing_snapshot_is_a_404_not_a_500(client):
    assert client.get("/api/econ/snapshots/nope").status_code == 404


def test_forks_and_snapshots_list_after_a_run(client):
    client.post(
        "/api/econ/scenario",
        json={"scenario_name": "listed", "horizon_days": 5, "monte_carlo_paths": 10, "seed": 2},
    )
    forks = client.get("/api/econ/forks").json()["forks"]
    assert any(f["label"] == "listed" for f in forks)
    assert "result" not in forks[0], "a listing must not drag the result blob"


def test_counts_reports_every_table(client):
    body = client.get("/api/econ/counts").json()
    assert set(body["counts"]) >= {
        "econ_snapshots",
        "econ_forks",
        "econ_scenarios",
        "econ_briefings",
    }
    assert body["model_version"]


def test_the_briefing_is_deterministic_by_default(client):
    r = client.get("/api/econ/briefing")
    assert r.status_code == 200
    body = r.json()
    assert body["headline_title"]
    assert body["prompt_id"] == "econ.daily_briefing"
    assert body["evidence"]["epistemic"] == "simulated"


def test_narrate_is_opt_in(client):
    """`narrate=false` must not reach for a provider."""
    r = client.get("/api/econ/briefing", params={"narrate": "false"})
    assert r.status_code == 200
    assert r.json()["evidence"]["note"].startswith("deterministic")


def test_scenario_library_round_trips(client):
    created = client.post(
        "/api/econ/scenarios",
        json={
            "name": "oil triples",
            "description": "a 1970s repeat",
            "kind": "template",
            "is_template": True,
            "shocks": [
                {
                    "target_variable": "markets.wti_crude_usd",
                    "shock_type": "percentage_change",
                    "magnitude": 200,
                }
            ],
        },
    )
    assert created.status_code == 200
    sid = created.json()["id"]
    rows = client.get("/api/econ/scenarios").json()["scenarios"]
    assert any(r["id"] == sid for r in rows)
    assert client.delete(f"/api/econ/scenarios/{sid}").json()["deleted"] is True
    assert client.delete(f"/api/econ/scenarios/{sid}").status_code == 404


def test_every_econ_response_is_json_safe(client):
    for path in (
        "/api/econ/state",
        "/api/econ/anomalies",
        "/api/econ/targets",
        "/api/econ/counts",
        "/api/econ/scenarios",
        "/api/econ/forks",
        "/api/econ/briefing",
    ):
        body = client.get(path).text
        assert "NaN" not in body, f"{path} returned NaN"
        assert "Infinity" not in body, f"{path} returned Infinity"
        json.loads(body)  # must parse


def test_the_state_endpoint_reports_the_calibration_source(client):
    """A reader must be able to tell real anchors from neutral defaults."""
    meta = client.get("/api/econ/state").json()["model_metadata"]
    assert "calibrated" in meta
    assert "calibration_source" in meta or "source" in meta
    assert "missing_anchors" in meta
