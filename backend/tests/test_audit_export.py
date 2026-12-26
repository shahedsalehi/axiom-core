"""Publication audit bundles (feature #95) and the decision ledger (feature #94).

A bundle is the artifact that leaves the building, so these tests are strict about
the properties a reviewer depends on:

- every member is listed in ``manifest.json`` with a SHA-256 that actually matches
  the bytes in the zip (tamper evidence);
- **no secret is in it** — including in the config snapshot, which is built from a
  payload that normally *does* carry keys;
- the prompt versions actually used are recorded with their bodies, so a result can
  be read back after the prompt was edited;
- a scoped bundle contains only its scope;
- the README explains itself to someone who has never seen Axiom.

The decision ledger tests pin the join that matters: a decision carries its reason,
its evidence, and the call that produced it — and its outcome can be stamped later
without disturbing anything else.
"""

from __future__ import annotations

import hashlib
import json
import zipfile

import pytest

from app.agent.decisions import (
    backfill_session_decisions,
    decision_summary,
    idea_reason,
    record_decision_outcomes,
    record_no_trade,
    record_plan_decisions,
    record_user_plan,
)
from app.audit.exporter import build_bundle
from app.audit.store import AuditStore


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    """A private ledger, wired into every binding it is reached through.

    There are three: ``app.audit.store.audit_store`` (the definition),
    ``app.audit.audit_store`` (a by-value re-export in the package facade), and
    ``app.modules.audit.router._store`` (a lazy import inside the endpoint module).
    Missing one silently writes to the real database — which shows up as an empty
    read rather than an error, so it is worth being explicit about.
    """
    store = AuditStore(db_path=tmp_path / "axiom.db")
    from app import audit as audit_pkg
    from app.audit import store as store_mod

    monkeypatch.setattr(store_mod, "audit_store", lambda: store)
    monkeypatch.setattr(audit_pkg, "audit_store", lambda: store)
    store_mod.reset_store()
    # Bundle files go to tmp, not data_cache/exports.
    monkeypatch.setenv("AXIOM_EXPORT_DIR", str(tmp_path / "exports"))
    return store


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    """An isolated session store; returns (store, session_id)."""
    from app.agent.store import SessionStore

    store = SessionStore(root=tmp_path / "sessions")
    sid = store.create({"title": "Bundle test", "objective": "verify the bundle", "kind": "morning"})
    monkeypatch.setattr("app.agent.store.session_store", lambda: store)
    monkeypatch.setattr("app.agent.decisions.session_store", lambda: store, raising=False)
    return store, sid


class _FakeResp:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload

    @property
    def text(self):
        return json.dumps(self._payload)


# =============================================================== decisions ===


def test_idea_reason_prefers_the_models_own_words(ledger):
    assert idea_reason({"rationale": "gold momentum"}) == "gold momentum"
    assert idea_reason({"reason": "because"}) == "because"
    # never a paraphrase of our own when the model said something
    assert idea_reason({"rationale": "theirs", "thesis": "ours"}) == "theirs"


def test_idea_reason_falls_back_to_recorded_facts(ledger):
    assert idea_reason({"risk_verdict": "trim to half"}) == "(risk desk: trim to half)"
    with_evidence = {"evidence": [{"tool": "backtest"}, {"tool": "walk_forward"}]}
    assert "backtest" in idea_reason(with_evidence)
    assert idea_reason({}) == ""


def test_record_plan_decisions_writes_one_row_per_idea(ledger):
    ids = record_plan_decisions(
        session_id="ses-1",
        plan_id="plan-1",
        trade_plan=[
            {"symbol": "gld", "side": "long", "rationale": "momentum", "confidence": "high",
             "sizing": "half", "risk_score": 4.5,
             "evidence": [{"step_id": "R-a-1", "tool": "backtest", "source_url": "https://x/"}]},
            {"symbol": "QQQ", "side": "short", "rationale": "mean reversion"},
        ],
        brief={"kind": "morning"},
        call_ids=["call-1"],
        prompt_id="agent.system",
        prompt_version=3,
    )
    assert len(ids) == 2
    rows = ledger.list_decisions(session_id="ses-1")
    assert {r["subject"] for r in rows} == {"GLD", "QQQ"}
    gld = next(r for r in rows if r["subject"] == "GLD")
    assert gld["side"] == "long"
    assert gld["reason"] == "momentum"
    assert gld["confidence"] == "high"
    assert gld["sizing"] == "half"
    assert gld["risk_score"] == 4.5
    assert gld["call_ids"] == ["call-1"]
    assert gld["step_ids"] == ["R-a-1"]
    assert gld["prompt_id"] == "agent.system" and gld["prompt_version"] == 3
    assert gld["plan_id"] == "plan-1"
    assert gld["session_id"] == "ses-1"


def test_a_skipped_idea_is_recorded_as_a_skip(ledger):
    """'We saw the setup and passed' is the decision most likely to be interesting
    later, so it must not be dropped."""
    record_plan_decisions(
        session_id="s", trade_plan=[{"symbol": "SPY", "sizing": "skip", "rationale": "no edge"}]
    )
    row = ledger.list_decisions()[0]
    assert row["kind"] == "skip"
    assert row["subject"] == "SPY"
    assert row["reason"] == "no edge"


def test_ideas_without_a_symbol_are_skipped(ledger):
    ids = record_plan_decisions(session_id="s", trade_plan=[{"side": "long"}, {"symbol": ""}])
    assert ids == []
    assert ledger.list_decisions() == []


def test_no_trade_is_recorded_explicitly(ledger):
    """A brief with no ideas is a result, not a failure — and without the row it is
    indistinguishable from a run that died."""
    did = record_no_trade(session_id="s", brief={"title": "Crypto brief", "kind": "crypto"})
    assert did
    row = ledger.get_decision(did)
    assert row["kind"] == "no_trade"
    # `subject` is upper-cased by the store (it is normally a ticker), so a
    # no-trade row for a titled brief reads back as the upper-cased title.
    assert "CRYPTO BRIEF" in row["subject"]
    assert row["extra"]["session_kind"] == "crypto"
    assert "no trade ideas" in row["reason"]


def test_user_plans_land_in_the_same_ledger(ledger):
    ids = record_user_plan(plan_id="p1", trade_plan=[{"symbol": "AAPL", "side": "long"}], title="Mine")
    assert len(ids) == 1
    row = ledger.list_decisions()[0]
    assert row["actor"] == "user"
    assert row["subject"] == "AAPL"
    assert "Manually added" in row["reason"]


def test_decision_outcomes_are_stamped_without_touching_the_reason(ledger):
    ids = record_plan_decisions(
        session_id="s1", plan_id="p1",
        trade_plan=[{"symbol": "GLD", "rationale": "momentum"}],
    )
    before = ledger.get_decision(ids[0])

    updated = record_decision_outcomes(
        plan_id="p1", outcomes=[{"symbol": "GLD", "hit": True, "return_pct": 3.5}]
    )
    assert updated == 1
    after = ledger.get_decision(ids[0])
    assert after["outcome"] == "hit"
    assert after["outcome_pct"] == 3.5
    # the record itself is untouched
    assert after["reason"] == before["reason"]
    assert after["ts"] == before["ts"]
    assert after["evidence_refs"] == before["evidence_refs"]


def test_a_miss_is_stamped_too(ledger):
    ids = record_plan_decisions(session_id="s", plan_id="p", trade_plan=[{"symbol": "SPY"}])
    record_decision_outcomes(plan_id="p", outcomes=[{"symbol": "SPY", "hit": False, "return_pct": -1.2}])
    row = ledger.get_decision(ids[0])
    assert row["outcome"] == "miss"
    assert row["outcome_pct"] == -1.2


def test_outcome_matching_uses_the_newest_decision_for_a_symbol(ledger):
    record_plan_decisions(session_id="s", plan_id="p", trade_plan=[{"symbol": "SPY", "rationale": "old"}])
    newest = record_plan_decisions(
        session_id="s", plan_id="p", trade_plan=[{"symbol": "SPY", "rationale": "new"}]
    )[0]
    record_decision_outcomes(plan_id="p", outcomes=[{"symbol": "SPY", "hit": True}])
    assert ledger.get_decision(newest)["outcome"] == "hit"
    old = [d for d in ledger.list_decisions(plan_id="p") if d["id"] != newest][0]
    assert old["outcome"] == ""  # only one stamp per idea


def test_unknown_symbols_in_outcomes_are_ignored(ledger):
    record_plan_decisions(session_id="s", plan_id="p", trade_plan=[{"symbol": "SPY"}])
    assert record_decision_outcomes(plan_id="p", outcomes=[{"symbol": "NOPE", "hit": True}]) == 0


def test_decision_outcomes_never_raise_on_empty_input(ledger):
    assert record_decision_outcomes(plan_id="p", outcomes=[]) == 0
    assert record_decision_outcomes(plan_id="p", outcomes=None) == 0


def test_decision_summary_measures_the_record(ledger):
    ids = record_plan_decisions(
        session_id="s", plan_id="p",
        trade_plan=[{"symbol": "SPY"}, {"symbol": "SPY"}, {"symbol": "SPY"}],
    )
    ledger.set_decision_outcome(ids[0], "hit", 1.0)
    ledger.set_decision_outcome(ids[1], "miss", -1.0)
    summary = decision_summary("SPY")
    assert summary["n"] == 3
    assert summary["hits"] == 1 and summary["misses"] == 1
    assert summary["pending"] == 1
    assert summary["hit_rate"] == 0.5


def test_backfill_reconstructs_a_prompt_era_session(ledger, sessions):
    store, sid = sessions
    store.update(sid, trade_plan=[{"symbol": "GLD", "side": "long", "rationale": "old run"}])
    ids = backfill_session_decisions(sid)
    assert len(ids) == 1
    row = ledger.list_decisions(session_id=sid)[0]
    assert row["subject"] == "GLD"
    assert row["actor"] == "backfill"  # a reconstruction is labelled as one
    assert "old run" in row["reason"]


def test_backfill_of_a_session_with_no_plan_writes_nothing(ledger, sessions):
    store, sid = sessions
    assert backfill_session_decisions(sid) == []


def test_backfill_404s_for_an_unknown_session(ledger, sessions):
    with pytest.raises(FileNotFoundError):
        backfill_session_decisions("nope")


# ================================================================ bundles ===


def _seed_a_run(ledger, store, sid: str, monkeypatch) -> None:
    """One LLM call, one HTTP call, one tool step and one decision for a session."""
    ledger.record_llm_call(
        session_id=sid, role="brief", round=1, provider="openai", model="gpt-4o-mini",
        status=200, ts=1000.0, duration_ms=120,
        request={"messages": [{"role": "system", "content": "SYS-PROMPT"},
                              {"role": "user", "content": "research GLD"}]},
        response={"choices": [{"message": {"content": "the report"}, "finish_reason": "stop"}],
                  "usage": {"prompt_tokens": 1000, "completion_tokens": 100,
                            "total_tokens": 1100}},
        system_text="SYS-PROMPT",
        api_key="sk-shouldneverappearinabundle1234",
        prompt_id="agent.system",
        prompt_version=0,
    )
    ledger.record_http(
        session_id=sid, method="GET", url="https://finnhub.io/api/v1/news?token=abcdef1234567890",
        status=200, provider="finnhub", kind="news", ts=1000.5,
        response_preview='{"headlines": []}',
    )
    store.update(sid, report="## Report\n\nGLD looks good.", plan_id="plan-1")
    store.append_step(sid, {"time": 1000.6, "tool": "backtest",
                            "args": {"symbol": "GLD"}, "ok": True,
                            "duration_s": 1.5, "summary": '{"sharpe": 1.1}'})
    record_plan_decisions(
        session_id=sid, plan_id="plan-1",
        trade_plan=[{"symbol": "GLD", "side": "long", "rationale": "gold momentum",
                     "sizing": "half", "evidence": [{"step_id": "R-x-1", "tool": "backtest"}]}],
        call_ids=[c["id"] for c in ledger.list_calls(session_id=sid)],
        prompt_id="agent.system",
        prompt_version=0,
    )


def test_bundle_contains_every_expected_member(ledger, sessions, monkeypatch):
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)

    assert result["bytes"] > 0
    assert len(result["sha256"]) == 64
    names = set(result["files"])
    for expected in (
        "manifest.json", "README.md", "report.md", "sessions.json", "plans.json",
        "calls.jsonl", "http.jsonl", "prompts.json", "config_snapshot.json",
        "decisions.json", "decisions.csv", "steps.csv",
    ):
        assert expected in names, f"{expected} missing from the bundle"

    with zipfile.ZipFile(result["path"]) as zf:
        assert zf.testzip() is None
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["counts"]["calls"] == 1
        assert manifest["counts"]["http_requests"] == 1
        assert manifest["counts"]["decisions"] == 1
        assert manifest["counts"]["steps"] == 1
        assert manifest["counts"]["prompts_used"] >= 1
        assert manifest["models"] == ["gpt-4o-mini"]
        assert manifest["tokens"]["total"] == 1100
        assert manifest["cost_usd"] > 0
        assert manifest["bundle_schema"] == 1
        assert manifest["scope"] == "session"


def test_every_manifest_hash_matches_the_bytes(ledger, sessions, monkeypatch):
    """The tamper-evidence property: a reviewer can prove nothing was altered."""
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)

    with zipfile.ZipFile(result["path"]) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["files"]
        for name, want in manifest["files"].items():
            got = hashlib.sha256(zf.read(name)).hexdigest()
            assert got == want, f"{name} hash mismatch"


def test_the_bundle_recorded_hash_matches_the_file(ledger, sessions, monkeypatch):
    from app.audit.store import sha256_file

    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)
    assert sha256_file(result["path"]) == result["sha256"]

    row = ledger.get_export(result["export_id"])
    assert row is not None
    assert row["sha256"] == result["sha256"]
    assert row["bytes"] == result["bytes"]
    assert row["scope"] == "session"


def test_no_secret_reaches_a_bundle(ledger, sessions, monkeypatch):
    """The strictest test in the file. The config snapshot is built from a payload
    that normally carries keys, and the call row carries an error body."""
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    # An api key echoed inside a provider error, plus a key in a URL query.
    ledger.record_llm_call(
        session_id=sid, model="m", status=401, ts=1001.0,
        error="API key not valid: key=AIzaSyLEAKEDLEAKEDLEAKEDLEAKED12",
        request={"headers": {"Authorization": "Bearer sk-abcdefghijklmnopqrstuvwxyz"}},
        response={"error": {"message": "key=AIzaSyLEAKEDLEAKEDLEAKEDLEAKED12"}},
        api_key="sk-shouldneverappearinabundle1234",
    )
    result = build_bundle(scope="session", scope_id=sid)

    with zipfile.ZipFile(result["path"]) as zf:
        blob = b"".join(zf.read(n) for n in zf.namelist()).decode("utf-8", "replace")
    for secret in (
        "sk-shouldneverappearinabundle1234",
        "AIzaSyLEAKEDLEAKEDLEAKEDLEAKED12",
        "sk-abcdefghijklmnopqrstuvwxyz",
        "abcdef1234567890",  # the finnhub token in the URL
    ):
        assert secret not in blob, f"{secret} leaked into the bundle"
    # ...and the reader is told redaction happened
    with zipfile.ZipFile(result["path"]) as zf:
        manifest = json.loads(zf.read("manifest.json"))
    assert "redact" in zf_read_text(result["path"], "README.md").lower()
    assert manifest["counts"]["calls"] == 2


def zf_read_text(path: str, name: str) -> str:
    with zipfile.ZipFile(path) as zf:
        return zf.read(name).decode("utf-8")


def test_calls_jsonl_is_line_delimited_and_readable(ledger, sessions, monkeypatch):
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)
    text = zf_read_text(result["path"], "calls.jsonl")
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["model"] == "gpt-4o-mini"
    assert entry["request"]["messages"][1]["content"] == "research GLD"
    assert entry["response"]["choices"][0]["message"]["content"] == "the report"


def test_prompts_json_holds_the_versions_actually_used(ledger, sessions, monkeypatch):
    """The property that makes a result readable after a prompt was edited."""
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)
    payload = json.loads(zf_read_text(result["path"], "prompts.json"))
    assert "used" in payload and "active_bundle" in payload
    used = payload["used"].get("agent.system")
    assert used is not None
    assert used["version"] == 0
    assert used["body_available"] is True
    assert "quantitative research agent" in used["body"]


def test_config_snapshot_carries_no_key(ledger, sessions, monkeypatch):
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)
    config = json.loads(zf_read_text(result["path"], "config_snapshot.json"))
    assert "api_key" not in config
    assert config.get("model") is not None
    assert "api_key_id" in config  # a fingerprint, so rotation is still visible


def test_decisions_csv_has_a_row_per_decision(ledger, sessions, monkeypatch):
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)
    text = zf_read_text(result["path"], "decisions.csv")
    lines = [line for line in text.splitlines() if line.strip()]
    assert len(lines) == 2  # header + one decision
    assert "GLD" in lines[1]
    assert "gold momentum" in lines[1]


def test_steps_csv_lists_the_experiments_that_ran(ledger, sessions, monkeypatch):
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)
    text = zf_read_text(result["path"], "steps.csv")
    assert "backtest" in text
    assert "GLD" in text


def test_readme_explains_itself_to_a_stranger(ledger, sessions, monkeypatch):
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)
    readme = zf_read_text(result["path"], "README.md")
    assert "# Axiom research audit bundle" in readme
    assert "How to check it" in readme
    assert "Caveats" in readme
    assert "sha256" in readme.lower()
    assert "gpt-4o-mini" in readme
    assert "estimated" in readme.lower()  # the token caveat is stated


def test_a_scoped_bundle_excludes_other_sessions(ledger, sessions, monkeypatch):
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    other = store.create({"title": "Other", "objective": "unrelated"})
    ledger.record_llm_call(session_id=other, model="other-model", status=200, ts=2000.0)

    result = build_bundle(scope="session", scope_id=sid)
    with zipfile.ZipFile(result["path"]) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        blob = b"".join(zf.read(n) for n in zf.namelist()).decode("utf-8", "replace")
    assert manifest["counts"]["sessions"] == 1
    assert manifest["counts"]["calls"] == 1
    assert "other-model" not in blob
    assert "unrelated" not in blob


def test_include_bodies_false_keeps_metadata_only(ledger, sessions, monkeypatch):
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid, include_bodies=False)
    text = zf_read_text(result["path"], "calls.jsonl")
    assert "gpt-4o-mini" in text  # metadata survives
    assert "research GLD" not in text  # the body does not
    with zipfile.ZipFile(result["path"]) as zf:
        manifest = json.loads(zf.read("manifest.json"))
    assert manifest["filters"]["include_bodies"] is False


def test_a_bundle_of_an_empty_ledger_still_builds(ledger, tmp_path):
    """A fresh install must be able to produce a (nearly empty) bundle."""
    result = build_bundle(scope="all")
    assert result["bytes"] > 0
    with zipfile.ZipFile(result["path"]) as zf:
        manifest = json.loads(zf.read("manifest.json"))
        assert manifest["counts"]["calls"] == 0
        assert zf.read("report.md").decode().startswith("(no report")


def test_two_bundles_of_the_same_scope_get_distinct_ids(ledger, sessions, monkeypatch):
    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    first = build_bundle(scope="session", scope_id=sid)
    second = build_bundle(scope="session", scope_id=sid)
    assert first["export_id"] != second["export_id"]
    assert first["path"] != second["path"]


def test_bundle_download_and_delete_round_trip(ledger, sessions, monkeypatch):
    from app.audit.exporter import bundle_path

    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    result = build_bundle(scope="session", scope_id=sid)
    path = bundle_path(result["export_id"])
    assert path is not None and path.is_file()
    path.unlink()
    assert bundle_path(result["export_id"]) is None


def test_prune_keeps_the_provenance_rows(ledger, sessions, monkeypatch):
    """A row outlives its file: 'a bundle was built and handed over' is part of the
    audit record even after the file is gone."""
    from app.audit.exporter import prune_bundles

    store, sid = sessions
    _seed_a_run(ledger, store, sid, monkeypatch)
    for _ in range(3):
        build_bundle(scope="session", scope_id=sid)

    removed = prune_bundles(keep=1)
    assert removed == 2
    assert len(ledger.list_exports()) == 3  # every row survives
