"""Redaction — one implementation for every secret that could reach a row.

These tests are deliberately paranoid: an audit ledger that stores an API key is
worse than no ledger at all, so the value-pattern half (not just the key-name
half) is exercised in every position a secret can occupy — a named field, a URL
query string, an Authorization header, a provider error body, and free prose.
"""

from __future__ import annotations

import pytest

from app.core.redact import (
    MARKER,
    is_secret_key,
    key_id,
    mask,
    redact,
    redact_text,
    redaction_count,
)


# ------------------------------------------------------------ key names ------


@pytest.mark.parametrize(
    "name",
    [
        "api_key",
        "apiKey",
        "API_KEY",
        "X-Api-Key",
        "x_api_key",
        "key",
        "secret",
        "secret_key",
        "client_secret",
        "token",
        "access_token",
        "Authorization",
        "password",
        "password_hash",
        "Cookie",
        "session",
        "credentials",
        "alpaca_secret_key",
        "finnhub_api_key",
        "private_key",
    ],
)
def test_secret_key_names_are_recognized(name):
    assert is_secret_key(name) is True


@pytest.mark.parametrize(
    "name",
    [
        "symbol",
        "sharpe",
        "api_key_set",
        "key_id",
        "tokens_total",
        "max_tokens",
        "session_id",
        "name",
        "text",
        "objective",
        "",
        None,
    ],
)
def test_non_secret_keys_are_not_redacted(name):
    """`api_key_set` must stay truthful, and ordinary research fields must live."""
    assert is_secret_key(name) is False


def test_named_secret_becomes_empty_string_not_marker():
    """The Settings form pre-fills from this payload; an empty field is the
    historical contract (`main._redact_keys`), not the literal marker."""
    out = redact({"api_key": "AIzaSySuperSecretValue1234", "model": "gpt-4o"})
    assert out["api_key"] == ""
    assert out["model"] == "gpt-4o"


def test_named_secret_redaction_is_counted():
    stats: dict[str, int] = {}
    redact({"api_key": "x", "secret": "y", "symbol": "SPY"}, stats=stats)
    assert redaction_count(stats) == 2


def test_nested_structures_are_walked():
    payload = {
        "provider": "gemini",
        "members": [
            {"label": "bull", "api_key": "AIzaSyAAAAAAAAAAAAAAAAAAAAAAAAA"},
            {"label": "bear", "api_key": ""},
        ],
        "config": {"alpaca": {"alpaca_secret_key": "abcdef123456"}},
    }
    out = redact(payload)
    assert out["provider"] == "gemini"
    assert out["members"][0]["label"] == "bull"
    assert out["members"][0]["api_key"] == ""
    assert out["config"]["alpaca"]["alpaca_secret_key"] == ""


# --------------------------------------------------------- value patterns ----


def test_bearer_token_in_a_header_is_scrubbed_and_label_kept():
    out = redact_text("Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz012345")
    assert "sk-abcdefghijklmnopqrstuvwxyz012345" not in out
    assert "Bearer" in out
    assert MARKER in out


def test_key_in_a_query_string_is_scrubbed():
    url = "https://generativelanguage.googleapis.com/v1beta/models/x:generateContent?key=AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ123"
    out = redact_text(url)
    assert "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ123" not in out
    assert "key=" in out
    assert "generativelanguage" in out  # the URL is still identifiable


def test_key_echoed_inside_a_provider_error_body_is_scrubbed():
    """The real leak vector: a provider echoes the key back in its error text."""
    body = '{"error": {"message": "API key not valid. key=AIzaSyLEAKEDLEAKEDLEAKEDLEAKED12"}}'
    out = redact_text(body)
    assert "AIzaSyLEAKEDLEAKEDLEAKEDLEAKED12" not in out
    assert "API key not valid" in out


@pytest.mark.parametrize(
    "secret",
    [
        "AIzaSyABCDEFGHIJKLMNOPQRSTUVWXYZ1234567",
        "sk-proj-abcdefghijklmnopqrstuvwxyz123456",
        "ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "xoxb-123456789012-abcdefghijklmnop",
        "AKIAIOSFODNN7EXAMPLE",
    ],
)
def test_known_provider_key_shapes_are_scrubbed_anywhere(secret):
    prose = f"As discussed in the note, my key is {secret} — please rotate it."
    out = redact(prose)
    assert secret not in out
    assert "please rotate it" in out


def test_secret_inside_a_deeply_nested_string_is_scrubbed():
    payload = {"messages": [{"role": "system", "content": "use key=AIzaSyDEEPDEEPDEEPDEEPDEEPDEEP1"}]}
    out = redact(payload)
    assert "AIzaSyDEEPDEEPDEEPDEEPDEEPDEEP1" not in str(out)


# ---------------------------------------------------------- false positives --


@pytest.mark.parametrize(
    "text",
    [
        "Sharpe 0.31, max drawdown -12.4%, win rate 55.6%",
        "The Fed's key message was hawkish; the market keyed off CPI.",
        "GLD long 398.50 -> 412.00, stop 391.00, size 100 shares",
        "see https://www.reuters.com/markets/rates-bonds/fed-cuts-2026-10-15/",
        "risk_score 4.5/10, sizing 'half', verdict 'trim to half size'",
        "token budget 16384, prompt tokens 8123",
    ],
)
def test_ordinary_research_text_is_untouched(text):
    assert redact_text(text) == text


def test_short_values_after_a_key_name_are_left_alone():
    """`key=SPY` is a query parameter in a symbol lookup, not a credential."""
    assert redact_text("?key=SPY") == "?key=SPY"


def test_empty_and_non_string_inputs_pass_through():
    assert redact_text("") == ""
    assert redact(None) is None
    assert redact(3.5) == 3.5
    assert redact(True) is True


def test_unwalkable_object_is_stringified_and_scrubbed():
    class Weird:
        def __str__(self):
            return "token=AIzaSyWEIRDWEIRDWEIRDWEIRDWEIRD1"

    out = redact({"payload": Weird()})
    assert "AIzaSyWEIRDWEIRDWEIRDWEIRDWEIRD1" not in str(out)


def test_self_referential_structure_terminates():
    """A recursive payload must not spin forever inside a writer."""
    loop: dict = {"name": "loop"}
    loop["self"] = loop
    out = redact(loop)
    assert isinstance(out, dict)


def test_bytes_are_decoded_and_scrubbed():
    out = redact({"body": b'{"key": "AIzaSyBYTESBYTESBYTESBYTESBYTES12"}'})
    assert "AIzaSyBYTESBYTESBYTESBYTESBYTES12" not in str(out)


# ------------------------------------------------------------- key identity --


def test_key_id_is_stable_and_non_reversible():
    a = key_id("AIzaSySomeRealLookingKeyValue123")
    b = key_id("AIzaSySomeRealLookingKeyValue123")
    c = key_id("AIzaSySomeOtherKeyValue4567890")
    assert a == b and a != c
    assert len(a) == 12
    assert "SomeReal" not in a  # nothing recognizable survives


def test_key_id_of_nothing_is_empty():
    assert key_id("") == ""
    assert key_id(None) == ""
    assert key_id("   ") == ""


def test_mask_hides_all_but_the_tail():
    assert mask("abcdef1234567890") == "***7890"
    assert mask("") == "<unset>"
    assert mask(None) == "<unset>"
