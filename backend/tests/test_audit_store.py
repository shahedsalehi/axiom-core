"""The audit ledger's store: writers, readers, projections and fail-soft rules.

These tests own the ledger's *contract*:

- ``seq`` is gapless and assigned inside the INSERT (the panel writes from many
  threads, so a preceding ``SELECT MAX`` would collide);
- a **list** query provably never selects a body column (the whole reason the
  hybrid row/blob split exists);
- writes are append-only, with the one documented exception;
- every write is fail-soft — a broken ledger must never fail a research run;
- ``AXIOM_AUDIT_ENABLED=0`` turns every writer into a no-op.
"""

from __future__ import annotations

import json
import threading

import pytest

from app.audit import (
    audit_context,
    current_context_row,
    record_decision,
    record_http,
    record_llm_call,
)
from app.audit.store import AuditStore, cap_body, sha16


@pytest.fixture
def store(tmp_path):
    return AuditStore(db_path=tmp_path / "axiom.db")


# ------------------------------------------------------------------ writers --


def test_record_llm_call_round_trips(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    call_id = record_llm_call(
        provider="gemini",
        api="gemini",
        model="gemini-2.0-flash",
        request={"contents": [{"role": "user", "parts": [{"text": "hi"}]}]},
        response={
            "candidates": [{"content": {"parts": [{"text": "hello"}]}}],
            "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 3},
        },
        status=200,
        messages=[{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
        system_text="sys",
    )
    assert call_id
    row = store.get_call(call_id)
    assert row["provider"] == "gemini"
    assert row["model"] == "gemini-2.0-flash"
    assert row["status"] == 200
    assert row["ok"] is True
    assert row["tokens_prompt"] == 10
    assert row["tokens_completion"] == 3
    assert row["tokens_total"] == 13
    assert row["tokens_estimated"] is False
    assert row["n_messages"] == 2
    assert row["system_sha"] == sha16("sys")
    # bodies come back parsed, not as raw text
    assert row["request"]["contents"][0]["role"] == "user"
    assert row["response"]["candidates"][0]["content"]["parts"][0]["text"] == "hello"


def test_ok_is_derived_from_status_when_not_given(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    good = record_llm_call(model="m", status=200, request={}, response={})
    bad = record_llm_call(model="m", status=500, request={}, response={}, error="boom")
    assert store.get_call(good)["ok"] is True
    assert store.get_call(bad)["ok"] is False
    assert store.get_call(bad)["error"] == "boom"


def test_tokens_are_estimated_when_the_provider_reports_nothing(store, monkeypatch):
    """Local servers report no usage; storing 0 would understate the run and hide
    that we do not know, so the estimate is flagged instead."""
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    call_id = record_llm_call(
        provider="lmstudio",
        model="local-model",
        request={"messages": [{"role": "user", "content": "x" * 400}]},
        response={"choices": [{"message": {"content": "y" * 40}}]},
        status=200,
    )
    row = store.get_call(call_id)
    assert row["tokens_estimated"] is True
    assert row["tokens_prompt"] > 0
    assert row["tokens_completion"] > 0
    assert row["cost_usd"] == 0.0  # local model: known free


def test_cost_is_computed_for_a_priced_cloud_model(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    call_id = record_llm_call(
        provider="openai",
        model="gpt-4o-mini",
        request={"messages": []},
        response={"usage": {"prompt_tokens": 1000, "completion_tokens": 1000,
                            "total_tokens": 2000}},
        status=200,
    )
    row = store.get_call(call_id)
    # (1000/1000)*0.00015 + (1000/1000)*0.0006
    assert row["cost_usd"] == pytest.approx(0.00075, abs=1e-9)


def test_attempts_land_as_separate_rows(store, monkeypatch):
    """A 429 followed by a 200 must be visible as two attempts, not one."""
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_llm_call(model="m", status=429, ok=False, attempt=1, error="rate limited")
    record_llm_call(model="m", status=200, ok=True, attempt=2)
    rows = store.list_calls()
    assert [r["attempt"] for r in rows] == [2, 1]  # newest first
    assert store.count_calls() == 2


def test_seq_is_gapless_and_unique_across_threads(store, monkeypatch):
    """The panel writes from N threads; a preceding SELECT MAX would collide."""
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    errors: list[Exception] = []

    def worker(n: int) -> None:
        try:
            for i in range(8):
                record_llm_call(model=f"m{n}", status=200, request={"i": i}, response={})
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    with store._open() as conn:
        seqs = [r["seq"] for r in conn.execute("SELECT seq FROM audit_llm_calls").fetchall()]
    assert len(seqs) == 32
    assert len(set(seqs)) == 32  # no duplicates
    assert sorted(seqs) == list(range(1, 33))  # no gaps


# -------------------------------------------------------------- projections --


def test_list_never_selects_a_body_column(store, monkeypatch):
    """The hybrid split exists so listing 20k calls cannot read 20k bodies."""
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_llm_call(model="m", status=200, request={"big": "x" * 5000}, response={})
    rows = store.list_calls()
    assert rows, "expected the recorded call"
    for forbidden in ("request_json", "response_json", "request", "response"):
        assert forbidden not in rows[0]
    # ...but the single-row getter does carry them
    full = store.get_call(rows[0]["id"])
    assert full["request"]["big"].startswith("x")


def test_decision_list_decodes_json_columns(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_decision(
        subject="gld",
        side="long",
        reason="gold momentum",
        evidence_refs=[{"step_id": "R-a-1", "tool": "backtest"}],
        call_ids=["abc123"],
        extra={"note": "x"},
    )
    row = store.list_decisions()[0]
    assert row["subject"] == "GLD"  # normalized upper
    assert row["evidence_refs"][0]["step_id"] == "R-a-1"
    assert row["call_ids"] == ["abc123"]
    assert row["extra"] == {"note": "x"}


# ----------------------------------------------------------------- filters --


def test_call_filters(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_llm_call(session_id="s1", role="brief", model="a", status=200)
    record_llm_call(session_id="s1", role="critic", model="b", status=500, ok=False)
    record_llm_call(session_id="s2", role="brief", model="a", status=200)

    assert len(store.list_calls(session_id="s1")) == 2
    assert len(store.list_calls(role="brief")) == 2
    assert len(store.list_calls(ok=False)) == 1
    assert len(store.list_calls(model="a")) == 2
    assert store.count_calls(session_id="s2") == 1
    assert len(store.list_calls(q="critic")) == 0  # q searches error/tool/model
    assert len(store.list_calls(q="a")) == 2


def test_http_filters_by_provider_and_kind(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_http(method="GET", url="https://finnhub.io/api/v1/news", status=200,
                provider="finnhub", kind="news")
    record_http(method="POST", url="https://api.search.brave.com/x", status=500,
                provider="brave", kind="search", ok=False, error="nope")

    assert len(store.list_http(provider="finnhub")) == 1
    assert len(store.list_http(kind="search")) == 1
    assert len(store.list_http(ok=False)) == 1
    assert store.list_http()[0]["method"] == "POST"
    assert store.list_http(provider="finnhub")[0]["host"] == "finnhub.io"


# ------------------------------------------------------------ append-only --


def test_outcome_update_touches_only_the_outcome_columns(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    did = record_decision(subject="SPY", reason="original reason")
    before = store.get_decision(did)
    assert store.set_decision_outcome(did, "hit", 2.5) is True
    after = store.get_decision(did)
    assert after["outcome"] == "hit"
    assert after["outcome_pct"] == 2.5
    # everything else is byte-identical: an outcome pass cannot rewrite history
    for key in ("reason", "subject", "side", "actor", "ts", "extra"):
        assert after[key] == before[key]


def test_set_decision_outcome_reports_missing_rows(store):
    assert store.set_decision_outcome("nope", "hit", 1.0) is False


# ------------------------------------------------------------- fail-soft --


def test_writes_are_fail_soft_when_the_database_is_unusable(tmp_path):
    """A ledger problem must degrade to '' — never propagate into a research run."""
    import sqlite3

    store = AuditStore(db_path=tmp_path / "axiom.db")
    # Make the connection factory raise, simulating a broken/removed database.
    def boom(*_a, **_k):
        raise sqlite3.OperationalError("database is locked forever")

    store._ready = True  # skip schema init
    store.db_path = tmp_path / "missing-dir" / "nope.db"
    original = store._open

    def failing_open():
        raise sqlite3.OperationalError("boom")

    store._open = failing_open  # type: ignore[method-assign]
    try:
        assert store.record_llm_call(model="m", ts=1.0) == ""
        assert store.record_decision(subject="SPY") == ""
        assert store.record_http(method="GET", url="https://x/") == ""
    finally:
        store._open = original  # type: ignore[method-assign]


def test_kill_switch_makes_every_writer_a_noop(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    monkeypatch.setenv("AXIOM_AUDIT_ENABLED", "0")
    assert record_llm_call(model="m", status=200) == ""
    assert record_decision(subject="SPY") == ""
    assert record_http(method="GET", url="https://x/") == ""
    assert store.count_calls() == 0


def test_recorder_never_raises_on_a_hostile_payload(store, monkeypatch):
    """A self-referential or exotic object must not break the run."""
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    loop: dict = {}
    loop["self"] = loop
    call_id = record_llm_call(model="m", status=200, request=loop, response=loop)
    assert call_id  # recorded, redacted, no explosion


# ------------------------------------------------------------- redaction --


def test_secrets_never_reach_a_row(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    call_id = record_llm_call(
        provider="gemini",
        model="gemini-2.0-flash",
        api_key="AIzaSyREALKEYREALKEYREALKEYREALKE",
        status=401,
        error="API key not valid: key=AIzaSyLEAKEDLEAKEDLEAKEDLEAKED123",
        request={"headers": {"Authorization": "Bearer sk-abcdefghijklmnopqrstuvwxyz"}},
        response={"error": {"message": "key=AIzaSyLEAKEDLEAKEDLEAKEDLEAKED123"}},
    )
    row = store.get_call(call_id)
    blob = json.dumps(row)
    assert "AIzaSyREALKEYREALKEYREALKEYREALKE" not in blob
    assert "AIzaSyLEAKEDLEAKEDLEAKEDLEAKED123" not in blob
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in blob
    # the key is still *identifiable* without being stored
    assert row["key_id"] == "22a4c1a05bd8" or len(row["key_id"]) == 12
    assert row["redactions"] >= 2


def test_key_id_is_never_the_key_itself(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    secret = "AIzaSyVerySecretKeyValue1234567890"
    call_id = record_llm_call(model="m", api_key=secret, status=200)
    row = store.get_call(call_id)
    assert row["key_id"] and secret not in row["key_id"]
    assert len(row["key_id"]) == 12


# ------------------------------------------------------------- body caps --


def test_cap_body_marks_truncation():
    text, truncated = cap_body("x" * 100, 40)
    assert truncated is True
    assert len(text.encode()) <= 40
    assert text.endswith("[truncated]")
    # under the cap: untouched
    small, trunc2 = cap_body("hello", 100)
    assert small == "hello" and trunc2 is False


def test_oversized_bodies_are_capped_and_flagged(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    monkeypatch.setenv("AXIOM_AUDIT_MAX_BODY", "2048")
    call_id = record_llm_call(
        model="m", status=200, request={"blob": "y" * 20000},
        response={"blob": "z" * 20000},
    )
    row = store.get_call(call_id)
    assert row["body_truncated"] is True
    assert len(row["request_json"].encode()) <= 2048


def test_bodies_can_be_switched_off(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    monkeypatch.setenv("AXIOM_AUDIT_STORE_BODIES", "0")
    call_id = record_llm_call(
        model="m", status=200, request={"secret_ish": "payload"}, response={"text": "reply"}
    )
    row = store.get_call(call_id)
    assert "payload" not in json.dumps(row)
    assert "_omitted" in row["request_json"]


# ------------------------------------------------------------- context --


def test_ambient_context_attributes_writes(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    with audit_context(session_id="ses-1", role="debate:bull", round=2):
        call_id = record_llm_call(model="m", status=200)
        did = record_decision(subject="SPY")
    row = store.get_call(call_id)
    assert row["session_id"] == "ses-1"
    assert row["role"] == "debate:bull"
    assert row["round"] == 2
    assert store.get_decision(did)["session_id"] == "ses-1"


def test_explicit_arguments_beat_the_ambient_context(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    with audit_context(session_id="ambient", role="brief"):
        call_id = record_llm_call(session_id="explicit", model="m", status=200)
    assert store.get_call(call_id)["session_id"] == "explicit"


def test_nested_context_restores_the_outer_one(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    with audit_context(session_id="ses-1", role="brief"):
        assert current_context_row()["role"] == "brief"
        with audit_context(role="critic"):
            assert current_context_row()["role"] == "critic"
            assert current_context_row()["session_id"] == "ses-1"
        assert current_context_row()["role"] == "brief"


# ----------------------------------------------------------------- stats --


def test_stats_aggregates_without_reading_bodies(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_llm_call(provider="openai", model="gpt-4o-mini", role="brief", status=200,
                    duration_ms=100, response={"usage": {"prompt_tokens": 100,
                                                        "completion_tokens": 50}})
    record_llm_call(provider="openai", model="gpt-4o-mini", role="critic", status=500,
                    ok=False, duration_ms=300)
    record_http(method="GET", url="https://finnhub.io/x", status=200, provider="finnhub",
                kind="news")
    record_decision(subject="SPY", reason="r")

    stats = store.stats()
    assert stats["calls"] == 2
    assert stats["ok_calls"] == 1
    assert stats["failed_calls"] == 1
    assert stats["error_rate"] == pytest.approx(0.5)
    assert stats["tokens_total"] == 150
    assert stats["by_model"][0]["key"] == "gpt-4o-mini"
    assert {r["key"] for r in stats["by_role"]} == {"brief", "critic"}
    assert stats["http"]["calls"] == 1
    assert stats["decisions"]["total"] == 1
    assert stats["p50_ms"] > 0


def test_session_cost_splits_by_model_and_role(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_llm_call(session_id="s1", model="gpt-4o-mini", role="brief", status=200,
                    response={"usage": {"prompt_tokens": 1000, "completion_tokens": 1000}})
    record_llm_call(session_id="s1", model="gpt-4o-mini", role="critic", status=200,
                    response={"usage": {"prompt_tokens": 1000, "completion_tokens": 0}})
    record_llm_call(session_id="other", model="x", status=200)

    cost = store.session_cost("s1")
    assert cost["calls"] == 2
    assert cost["tokens_total"] == 3000
    assert cost["cost_usd"] > 0
    assert cost["by_role"]["brief"]["calls"] == 1


def test_counts_reports_every_table(store):
    counts = store.counts()
    for table in ("audit_llm_calls", "audit_http", "audit_decisions", "audit_exports",
                  "prompt_templates", "prompt_versions"):
        assert table in counts
    assert counts["audit_llm_calls"] == 0


# --------------------------------------------------------------- timeline --


def test_timeline_merges_every_record_type_in_order(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_llm_call(session_id="s1", role="brief", model="m", status=200, ts=100.0)
    record_decision(session_id="s1", subject="SPY", reason="because", ts=101.0)
    record_http(session_id="s1", method="GET", url="https://finnhub.io/x", status=200,
                provider="finnhub", kind="news", ts=102.0)
    record_llm_call(session_id="other", model="m", status=200, ts=103.0)

    entries = store.timeline(session_id="s1")
    assert [e["kind"] for e in entries] == ["llm", "decision", "http"]
    assert entries[0]["role"] == "brief"
    assert entries[1]["subject"] == "SPY"
    assert entries[2]["provider"] == "finnhub"
    # a different session is excluded
    assert all(e["kind"] != "llm" or e["role"] == "brief" for e in entries)


def test_timeline_of_an_unknown_session_is_empty(store):
    assert store.timeline(session_id="nope") == []
    assert store.timeline(session_id="") == []


# ----------------------------------------------------------------- purge --


def test_purge_deletes_only_older_rows(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_llm_call(model="old", status=200, ts=100.0)
    record_llm_call(model="new", status=200, ts=200.0)
    record_decision(subject="SPY", ts=100.0)

    out = store.purge(before=150.0)
    assert out["calls"] == 1
    assert out["decisions"] == 1
    assert [r["model"] for r in store.list_calls()] == ["new"]


def test_purge_can_target_one_table(store, monkeypatch):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    record_llm_call(model="old", status=200, ts=100.0)
    record_http(method="GET", url="https://x/", status=200, ts=100.0)
    out = store.purge(before=150.0, scope="calls")
    assert out == {"calls": 1}
    assert len(store.list_http()) == 1


# -------------------------------------------------------- raw JSONL mirror --


def test_raw_mirror_writes_one_line_per_call(store, monkeypatch, tmp_path):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    mirror = tmp_path / "mirror"
    monkeypatch.setenv("AXIOM_AUDIT_RAW_DIR", str(mirror))
    record_llm_call(model="m", status=200, request={"a": 1}, response={"b": 2})
    record_http(method="GET", url="https://finnhub.io/x", status=200)

    llm_lines = (mirror / "llm.jsonl").read_text(encoding="utf-8").strip().splitlines()
    http_lines = (mirror / "http.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(llm_lines) == 1 and len(http_lines) == 1
    entry = json.loads(llm_lines[0])
    assert entry["model"] == "m"
    assert "request" in entry and "response" in entry


def test_raw_mirror_can_be_switched_off(store, monkeypatch, tmp_path):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    mirror = tmp_path / "mirror2"
    monkeypatch.setenv("AXIOM_AUDIT_RAW_DIR", str(mirror))
    monkeypatch.setenv("AXIOM_AUDIT_RAW_MIRROR", "0")
    record_llm_call(model="m", status=200)
    assert not (mirror / "llm.jsonl").exists()


def test_raw_mirror_folds_at_the_configured_size(store, monkeypatch, tmp_path):
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    mirror = tmp_path / "mirror3"
    monkeypatch.setenv("AXIOM_AUDIT_RAW_DIR", str(mirror))
    monkeypatch.setenv("AXIOM_AUDIT_RAW_FOLD", "3")
    for i in range(5):
        record_llm_call(model=f"m{i}", status=200, request={}, response={})
    segments = sorted(p.name for p in mirror.glob("llm.*.jsonl"))
    assert segments, "expected the active file to have been folded"
    assert (mirror / "llm.jsonl").exists()


def test_raw_mirror_does_not_lose_concurrent_writes(store, monkeypatch, tmp_path):
    """The fold is a rename under a lock; concurrent writers must all land."""
    import threading

    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    mirror = tmp_path / "mirror-concurrent"
    monkeypatch.setenv("AXIOM_AUDIT_RAW_DIR", str(mirror))
    monkeypatch.setenv("AXIOM_AUDIT_RAW_FOLD", "4")

    def _write(i: int) -> None:
        record_llm_call(model=f"m{i}", status=200, request={}, response={})

    threads = [threading.Thread(target=_write, args=(i,)) for i in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    files = sorted(mirror.glob("llm*.jsonl"))
    total = sum(len(p.read_text(encoding="utf-8").strip().splitlines()) for p in files)
    assert total == 12, [p.name for p in files]


# -------------------------------------------------------------- JSON safety --


def test_every_row_is_json_safe(store, monkeypatch):
    """NaN/Inf must never reach a response (the house rule, enforced here)."""
    monkeypatch.setattr("app.audit.store.audit_store", lambda: store)
    did = record_decision(
        subject="SPY", risk_score=float("nan"), outcome_pct=float("inf"), reason="x"
    )
    row = store.get_decision(did)
    assert row["risk_score"] is None
    assert row["outcome_pct"] is None
    assert json.dumps(row)  # would raise on a NaN under this strict encoder? no —
    # so assert explicitly that no float NaN/Inf survived:
    for value in row.values():
        if isinstance(value, float):
            assert value == value and value not in (float("inf"), float("-inf"))
