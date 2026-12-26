"""Tests for auth primitives (app.core.auth, task W2-E).

Pure-stdlib checks: scrypt password hash/verify roundtrips, storage-format
shape, unique salts, malformed-input tolerance, and session token minting
(raw vs hashed halves). No network, no filesystem.
"""

from __future__ import annotations

import hashlib
import hmac

from app.core.auth import (
    hash_password,
    hash_token,
    new_session_token,
    verify_password,
)


def test_hash_format_is_self_describing() -> None:
    stored = hash_password("hunter2")
    parts = stored.split("$")
    assert len(parts) == 6
    algorithm, n_s, r_s, p_s, salt_hex, hash_hex = parts
    assert algorithm == "scrypt"
    assert int(n_s) > 1 and int(r_s) > 0 and int(p_s) > 0
    assert len(bytes.fromhex(salt_hex)) >= 16  # real random salt
    assert len(bytes.fromhex(hash_hex)) >= 32


def test_roundtrip_and_wrong_password() -> None:
    stored = hash_password("correct horse battery staple")
    assert verify_password("correct horse battery staple", stored) is True
    assert verify_password("Tr0ub4dor&3", stored) is False
    assert verify_password("", stored) is False

    # Empty password is still a legitimate password.
    empty = hash_password("")
    assert verify_password("", empty) is True
    assert verify_password(" ", empty) is False


def test_unique_salts_per_hash() -> None:
    a = hash_password("same-password")
    b = hash_password("same-password")
    assert a != b  # fresh random salt -> different digest + encoding
    assert verify_password("same-password", a) and verify_password("same-password", b)
    a_salt = a.split("$")[4]
    b_salt = b.split("$")[4]
    assert a_salt != b_salt


def test_verify_malformed_stored_is_false_not_raise() -> None:
    for bad in ["", "nonsense", "scrypt", "$$$$$", "scrypt$x$y$z$aa$bb", "md5$5$salt$deadbeef"]:
        assert verify_password("pw", bad) is False, f"expected False for {bad!r}"


def test_new_session_token_shape() -> None:
    raw, token_hash = new_session_token()
    assert raw != token_hash  # never store what you hand out
    assert len(raw) >= 40  # token_urlsafe(32) -> ~43 chars
    assert len(token_hash) == 64
    int(token_hash, 16)  # hex-decodable
    # Hash is exactly sha256 of the raw token.
    assert hmac.compare_digest(token_hash, hashlib.sha256(raw.encode("utf-8")).hexdigest())


def test_tokens_are_unique_and_hash_matches_helper() -> None:
    seen: set[str] = set()
    for _ in range(25):
        raw, token_hash = new_session_token()
        assert raw not in seen
        seen.add(raw)
        assert token_hash == hash_token(raw)
