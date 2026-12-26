"""Auth primitives: password hashing + session tokens (task W2-E).

Pure-stdlib building blocks for the persistence layer — no framework or
FastAPI imports live here. Everything is deliberately small and side-effect
free so it can be unit-tested in isolation:

    - ``hash_password(pw)`` / ``verify_password(pw, stored)`` use
      ``hashlib.scrypt`` with a random per-hash salt, stored as
      ``scrypt$n$r$p$salt_hex$hash_hex`` (self-describing, so parameters can
      evolve without invalidating old rows).
    - ``new_session_token()`` returns ``(raw_token, token_hash)``. The raw
      token (``secrets.token_urlsafe(32)``) is what the client sees; only the
      sha256 hex of it is ever stored server-side, so a database leak does
      not leak usable sessions.
    - All comparisons of secret material go through ``hmac.compare_digest``
      (constant time).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_DKLEN = 64
_SALT_BYTES = 16
_ALGORITHM = "scrypt"


def _derive(password: str, salt: bytes, *, n: int, r: int, p: int, dklen: int) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=dklen)


def hash_password(pw: str) -> str:
    """Hash a plaintext password; returns the self-describing storage string."""
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = _derive(pw, salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_DKLEN)
    return f"{_ALGORITHM}${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${salt.hex()}${digest.hex()}"


def verify_password(pw: str, stored: str) -> bool:
    """Check a plaintext password against a ``hash_password`` string.

    Malformed/foreign-format stored values return False instead of raising,
    so bad rows can never crash a login path.
    """
    if not isinstance(pw, str) or not isinstance(stored, str):
        return False
    try:
        algorithm, n_s, r_s, p_s, salt_hex, hash_hex = stored.split("$")
        if algorithm != _ALGORITHM:
            return False
        expected = bytes.fromhex(hash_hex)
        actual = _derive(pw, bytes.fromhex(salt_hex), n=int(n_s), r=int(r_s), p=int(p_s), dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


def hash_token(raw_token: str) -> str:
    """Sha256 hex of a raw session token — the ONLY thing persisted."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def new_session_token() -> tuple[str, str]:
    """Mint a session credential as ``(raw_token, token_hash)``.

    The raw half goes to the client exactly once; the hashed half goes to the
    database. Never store the raw token.
    """
    raw = secrets.token_urlsafe(32)
    return raw, hash_token(raw)
