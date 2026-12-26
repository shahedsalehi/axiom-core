"""Tests for central settings + startup validation (app.core.config).

Pure-logic checks: CSV origin parsing, secret masking, validate() diagnostic
levels, strict-mode fail-fast, and get_settings() cache semantics. No
network, no filesystem.
"""

from __future__ import annotations

import logging

import pytest

from app.core.config import (
    ENV_API_TOKEN,
    ENV_CORS_ORIGINS,
    Settings,
    get_settings,
    mask_secret,
    parse_boolish,
    parse_csv_origins,
    reset_settings,
    run_startup_validation,
)


# ---------------------------------------------------------------------------
# parse_csv_origins
# ---------------------------------------------------------------------------


def test_parse_csv_origins_happy_path() -> None:
    assert parse_csv_origins("http://a:5173, http://b:4173 ,http://c:8000") == [
        "http://a:5173",
        "http://b:4173",
        "http://c:8000",
    ]


def test_parse_csv_origins_junk_input() -> None:
    assert parse_csv_origins(None) == []
    assert parse_csv_origins("") == []
    assert parse_csv_origins("   ") == []
    # empties between commas are dropped; whitespace stripped
    assert parse_csv_origins(" ,, http://ok:1 ,,\t") == ["http://ok:1"]
    assert parse_csv_origins("one,two") == ["one", "two"]  # no scheme policing here


# ---------------------------------------------------------------------------
# mask_secret
# ---------------------------------------------------------------------------


def test_mask_secret_unset_cases() -> None:
    assert mask_secret(None) == "<unset>"
    assert mask_secret("") == "<unset>"
    assert mask_secret("   ") == "<unset>"


def test_mask_secret_set_cases() -> None:
    assert mask_secret("abcd1234") == "***1234"
    assert mask_secret("  abcd1234  ") == "***1234"
    assert mask_secret("ab") == "***ab"  # shorter than 4 still masks, never leaks
    assert "abcd1234" not in mask_secret("abcd1234")


# ---------------------------------------------------------------------------
# parse_boolish (helper behind the boolean diagnostics)
# ---------------------------------------------------------------------------


def test_parse_boolish_known_and_unknown() -> None:
    assert parse_boolish("1") is True
    assert parse_boolish(" yes ") is True
    assert parse_boolish("ON") is True
    assert parse_boolish("0") is False
    assert parse_boolish("off") is False
    assert parse_boolish("") is None
    assert parse_boolish("yea") is None


# ---------------------------------------------------------------------------
# validate()
# ---------------------------------------------------------------------------


def test_validate_missing_token_warns_on_non_loopback() -> None:
    # Empty host => assume non-loopback bind per restart-servers convention.
    s = Settings(api_token="", host="")
    diags = s.validate()
    token_diags = [d for d in diags if d[1] == ENV_API_TOKEN]
    assert len(token_diags) == 1
    level, _, msg = token_diags[0]
    assert level == "warn"
    assert "<unset>" in msg  # masked secret summary present, never raw value

    s_loopback = Settings(api_token="", host="127.0.0.1")
    assert [d for d in s_loopback.validate() if d[1] == ENV_API_TOKEN] == []

    s_set = Settings(api_token="supersecret", host="0.0.0.0")
    assert [d for d in s_set.validate() if d[1] == ENV_API_TOKEN] == []


def test_validate_malformed_origin_is_error() -> None:
    s = Settings(api_token="t", cors_origins_extra=["http://ok:1", "localhost:5173", "ftp://nope"])
    diags = s.validate()
    errors = [d for d in diags if d[0] == "error"]
    assert {d[1] for d in errors} == {ENV_CORS_ORIGINS}
    assert len(errors) == 2
    assert any("localhost:5173" in d[2] for d in errors)
    assert any("ftp://nope" in d[2] for d in errors)


def test_validate_unknown_boolean_warns() -> None:
    s = Settings(api_token="t")
    # validate() re-reads bool-ish env vars directly, so patch them here
    import os

    old_json, old_strict = os.environ.get("AXIOM_LOG_JSON"), os.environ.get("AXIOM_CONFIG_STRICT")
    try:
        os.environ["AXIOM_LOG_JSON"] = "yea"
        os.environ["AXIOM_CONFIG_STRICT"] = "true"
        diags = s.validate()
        warn_fields = {d[1] for d in diags if d[0] == "warn"}
        assert "AXIOM_LOG_JSON" in warn_fields
        assert "AXIOM_CONFIG_STRICT" not in warn_fields  # recognized -> no diag
    finally:
        _restore("AXIOM_LOG_JSON", old_json)
        _restore("AXIOM_CONFIG_STRICT", old_strict)


def test_validate_duplicate_origin_warns() -> None:
    s = Settings(api_token="t", cors_origins_extra=["HTTP://HostA:5173", "http://hosta:5173"])
    diags = [d for d in s.validate() if "duplicate" in d[2]]
    assert len(diags) == 1 and diags[0][0] == "warn"

    base = ["http://base:8000"]
    s2 = Settings(api_token="t", cors_origins_extra=["http://BASE:8000"])
    dup_vs_base = [d for d in s2.validate(base_origins=base) if "duplicate" in d[2]]
    assert len(dup_vs_base) == 1


def test_validate_clean_config_has_no_diagnostics() -> None:
    s = Settings(
        api_token="tok",
        host="127.0.0.1",
        cors_origins_extra=["https://good.example"],
    )
    assert s.validate() == []


# ---------------------------------------------------------------------------
# strict mode (fail-fast)
# ---------------------------------------------------------------------------


def test_strict_mode_raises_on_error_level(monkeypatch) -> None:
    monkeypatch.setenv("AXIOM_CONFIG_STRICT", "1")
    s = Settings(api_token="t", cors_origins_extra=["not-a-url"], config_strict=True)
    with pytest.raises(RuntimeError, match="AXIOM_CORS_ORIGINS"):
        run_startup_validation(logging.getLogger("axiom.test"), settings=s)


def test_lenient_mode_only_logs_errors(caplog) -> None:
    s = Settings(api_token="t", cors_origins_extra=["not-a-url"], config_strict=False)
    with caplog.at_level(logging.ERROR, logger="axiom.test"):
        diags = run_startup_validation(logging.getLogger("axiom.test"), settings=s)
    assert [d[0] for d in diags].count("error") == 1
    assert not any(rec.levelname == "ERROR" and "startup config validation failed" in rec.message for rec in caplog.records)


def test_strict_mode_unset_tolerates_errors(monkeypatch) -> None:
    monkeypatch.delenv("AXIOM_CONFIG_STRICT", raising=False)
    s = Settings(api_token="t", cors_origins_extra=["bad"], config_strict=False)
    diags = run_startup_validation(logging.getLogger("axiom.test"), settings=s)
    assert any(d[0] == "error" for d in diags)


# ---------------------------------------------------------------------------
# get_settings() caching semantics
# ---------------------------------------------------------------------------


def test_get_settings_returns_same_object(monkeypatch) -> None:
    monkeypatch.setenv(ENV_API_TOKEN, "first-token")
    reset_settings()
    try:
        a = get_settings()
        b = get_settings()
        assert a is b
    finally:
        reset_settings()


def test_env_change_after_first_call_does_not_mutate_cache(monkeypatch) -> None:
    monkeypatch.setenv(ENV_API_TOKEN, "before")
    reset_settings()
    try:
        cached = get_settings()
        assert cached.api_token == "before"
        monkeypatch.setenv(ENV_API_TOKEN, "after")
        assert get_settings() is cached  # same object...
        assert cached.api_token == "before"  # ...still holding the old snapshot
        assert get_settings().api_token == "before"
    finally:
        reset_settings()


def _restore(key: str, old: str | None) -> None:
    import os

    if old is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = old
