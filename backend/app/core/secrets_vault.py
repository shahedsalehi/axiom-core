"""Authenticated secrets envelope encryption using Python stdlib only (v0.3).

Format: ``enc:v1:<urlsafe_b64(version_byte || 16B_salt || ciphertext || 32B_hmac)>``
Key derivation: PBKDF2-HMAC-SHA256 (100,000 iterations) splitting 64 bytes into
32B encryption key + 32B HMAC key. Keystream uses counter-mode SHA-256 blocks.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from typing import Any

PREFIX = "enc:v1:"
_VERSION = b"\x01"
_ITERATIONS = 100_000
_SECRET_KEYS = frozenset(
    {
        "api_key",
        "secret",
        "secret_key",
        "alpaca_key",
        "alpaca_secret",
        "alpaca_live_key",
        "alpaca_live_secret",
        "telegram_bot_token",
        "telegram_webhook_secret",
        "finnhub_api_key",
        "polygon_api_key",
        "tiingo_api_key",
        "brave_api_key",
        "serper_api_key",
        "password",
        "refresh_token",
    }
)


def _derive_keys(master_key: str, salt: bytes) -> tuple[bytes, bytes]:
    material = hashlib.pbkdf2_hmac(
        "sha256",
        master_key.encode("utf-8"),
        salt,
        _ITERATIONS,
        dklen=64,
    )
    return material[:32], material[32:]


def _keystream(enc_key: bytes, salt: bytes, length: int) -> bytes:
    blocks = []
    counter = 0
    produced = 0
    while produced < length:
        block = hashlib.sha256(enc_key + salt + counter.to_bytes(8, "big")).digest()
        blocks.append(block)
        produced += len(block)
        counter += 1
    return b"".join(blocks)[:length]


def _resolve_key(master_key: str | None) -> str:
    key = master_key if master_key is not None else os.environ.get("AXIOM_MASTER_KEY", "")
    if not key:
        raise ValueError("AXIOM_MASTER_KEY is not set")
    return key


def is_sealed(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def seal(plaintext: str, *, master_key: str | None = None) -> str:
    """Encrypt and MAC-authenticate ``plaintext`` under ``master_key`` / ``AXIOM_MASTER_KEY``."""
    key = _resolve_key(master_key)
    salt = secrets.token_bytes(16)
    enc_key, mac_key = _derive_keys(key, salt)
    raw = plaintext.encode("utf-8")
    stream = _keystream(enc_key, salt, len(raw))
    ct = bytes(a ^ b for a, b in zip(raw, stream, strict=True))
    body = _VERSION + salt + ct
    tag = hmac.new(mac_key, body, hashlib.sha256).digest()
    return PREFIX + base64.urlsafe_b64encode(body + tag).decode("ascii")


def unseal(token: str, *, master_key: str | None = None) -> str:
    """Verify HMAC and decrypt an ``enc:v1:...`` secret; passes through unsealed strings."""
    if not is_sealed(token):
        return token
    key = _resolve_key(master_key)
    try:
        blob = base64.urlsafe_b64decode(token[len(PREFIX) :].encode("ascii"))
    except Exception as exc:
        raise ValueError("Malformed sealed secret") from exc
    if len(blob) < 1 + 16 + 32 or blob[:1] != _VERSION:
        raise ValueError("Invalid sealed secret envelope")
    body, tag = blob[:-32], blob[-32:]
    salt = body[1:17]
    ct = body[17:]
    enc_key, mac_key = _derive_keys(key, salt)
    expected_tag = hmac.new(mac_key, body, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("Sealed secret authentication failed (wrong key or tampered)")
    stream = _keystream(enc_key, salt, len(ct))
    pt = bytes(a ^ b for a, b in zip(ct, stream, strict=True))
    return pt.decode("utf-8")


def scrub_secrets_from_dict(obj: Any) -> Any:
    """Recursively redact secret keys from a config/backup dictionary."""
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in _SECRET_KEYS or kl.endswith(("_api_key", "_secret", "_token", "_password")):
                out[k] = "[REDACTED]" if v else ""
            else:
                out[k] = scrub_secrets_from_dict(v)
        return out
    if isinstance(obj, list):
        return [scrub_secrets_from_dict(item) for item in obj]
    return obj
