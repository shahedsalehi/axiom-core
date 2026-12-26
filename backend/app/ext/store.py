"""SQLite persistence layer for extension plugins (schema v54).

Stores plugin enablement/verification state (``ext_plugins``), validated
per-plugin settings with secret masking (``ext_plugin_settings``), and the
namespaced plugin key-value store (``ext_plugin_kv``).

All functions fail softly when no database is initialized or in minimal unit
tests where callers explicitly pass an isolated ``db_target``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

from app.core import db

log = logging.getLogger("axiom.ext.store")

_SECRET_PREFIX = "enc:v1:"
_PLAIN_PREFIX = "raw:v1:"


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _mask_secret(raw: str) -> str:
    if not raw:
        return ""
    if len(raw) <= 4:
        return "••••"
    return f"••••{raw[-4:]}"


def _derive_fernet():
    """Optional Fernet cipher derived from AXIOM_SECRET_KEY when cryptography is available."""
    key_src = (os.environ.get("AXIOM_SECRET_KEY") or "").strip()
    if not key_src:
        return None
    try:
        from cryptography.fernet import Fernet

        digest = hashlib.sha256(key_src.encode("utf-8")).digest()
        return Fernet(base64.urlsafe_b64encode(digest))
    except Exception:  # noqa: BLE001
        return None


def _encode_secret(plaintext: str) -> str:
    if not plaintext:
        return ""
    cipher = _derive_fernet()
    if cipher is not None:
        return _SECRET_PREFIX + cipher.encrypt(plaintext.encode("utf-8")).decode("ascii")
    return _PLAIN_PREFIX + base64.urlsafe_b64encode(plaintext.encode("utf-8")).decode("ascii")


def _decode_secret(stored: str) -> str:
    if not stored:
        return ""
    if stored.startswith(_SECRET_PREFIX):
        cipher = _derive_fernet()
        if cipher is None:
            log.warning("AXIOM_SECRET_KEY missing; cannot decrypt stored plugin secret")
            return ""
        try:
            return cipher.decrypt(stored[len(_SECRET_PREFIX):].encode("ascii")).decode("utf-8")
        except Exception:  # noqa: BLE001
            log.warning("Failed to decrypt stored plugin secret (key rotated?)")
            return ""
    if stored.startswith(_PLAIN_PREFIX):
        try:
            return base64.urlsafe_b64decode(stored[len(_PLAIN_PREFIX):].encode("ascii")).decode("utf-8")
        except Exception:  # noqa: BLE001
            return ""
    return stored


# ------------------------------------------------------------ ext_plugins ---


def upsert_plugin(
    slug: str,
    *,
    version: str,
    tier: str = "optional",
    enabled: bool = False,
    source: str = "local",
    install_path: str = "",
    sha256_tree: str | None = None,
    verified_at: str | None = None,
    verify_status: str | None = None,
    last_error: str | None = None,
    db_target: Any = None,
) -> None:
    now = _now_iso()
    with db.connect(db_target) as conn:
        conn.execute(
            """
            INSERT INTO ext_plugins
                (slug, version, tier, enabled, source, install_path, sha256_tree,
                 verified_at, verify_status, last_error, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(slug) DO UPDATE SET
                version = excluded.version,
                tier = excluded.tier,
                enabled = excluded.enabled,
                source = excluded.source,
                install_path = excluded.install_path,
                sha256_tree = COALESCE(excluded.sha256_tree, ext_plugins.sha256_tree),
                verified_at = COALESCE(excluded.verified_at, ext_plugins.verified_at),
                verify_status = COALESCE(excluded.verify_status, ext_plugins.verify_status),
                last_error = excluded.last_error,
                updated_at = excluded.updated_at
            """,
            (
                slug,
                version,
                tier,
                1 if enabled else 0,
                source,
                install_path,
                sha256_tree,
                verified_at,
                verify_status,
                last_error,
                now,
            ),
        )


def set_enabled(slug: str, enabled: bool, *, db_target: Any = None) -> None:
    now = _now_iso()
    with db.connect(db_target) as conn:
        conn.execute(
            "UPDATE ext_plugins SET enabled = ?, updated_at = ? WHERE slug = ?",
            (1 if enabled else 0, now, slug),
        )


def set_verify_status(
    slug: str,
    status: str,
    *,
    sha256_tree: str | None = None,
    verified_at: str | None = None,
    db_target: Any = None,
) -> None:
    now = _now_iso()
    with db.connect(db_target) as conn:
        conn.execute(
            """
            UPDATE ext_plugins
               SET verify_status = ?,
                   sha256_tree = COALESCE(?, sha256_tree),
                   verified_at = COALESCE(?, verified_at),
                   updated_at = ?
             WHERE slug = ?
            """,
            (status, sha256_tree, verified_at or now, now, slug),
        )


def get_plugin_row(slug: str, *, db_target: Any = None) -> dict[str, Any] | None:
    with db.connect(db_target) as conn:
        row = conn.execute("SELECT * FROM ext_plugins WHERE slug = ?", (slug,)).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["enabled"] = bool(d.get("enabled"))
    return d


def list_plugin_rows(*, db_target: Any = None) -> dict[str, dict[str, Any]]:
    with db.connect(db_target) as conn:
        rows = conn.execute("SELECT * FROM ext_plugins").fetchall()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        d = dict(row)
        d["enabled"] = bool(d.get("enabled"))
        out[str(d["slug"])] = d
    return out


# ---------------------------------------------------- ext_plugin_settings ---


def _coerce_setting_value(spec: dict[str, Any], value: Any) -> Any:
    stype = str(spec.get("type") or "string")
    if value is None:
        return spec.get("default")
    if stype == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if stype == "integer":
        v = int(value)
        if "min" in spec and v < int(spec["min"]):
            raise ValueError(f"value {v} is below min {spec['min']}")
        if "max" in spec and v > int(spec["max"]):
            raise ValueError(f"value {v} exceeds max {spec['max']}")
        return v
    if stype == "number":
        v = float(value)
        if "min" in spec and v < float(spec["min"]):
            raise ValueError(f"value {v} is below min {spec['min']}")
        if "max" in spec and v > float(spec["max"]):
            raise ValueError(f"value {v} exceeds max {spec['max']}")
        return v
    if stype == "enum":
        opts = list(spec.get("options") or [])
        if value not in opts:
            raise ValueError(f"value {value!r} must be one of {opts}")
        return value
    return str(value)


def save_settings(
    slug: str,
    schema: dict[str, dict[str, Any]],
    values: dict[str, Any],
    *,
    updated_by: str | None = None,
    db_target: Any = None,
) -> dict[str, Any]:
    """Validate and persist settings; returns a redacted summary safe for audit logs."""
    now = _now_iso()
    redacted_changes: dict[str, Any] = {}
    with db.connect(db_target) as conn:
        for key, raw_val in values.items():
            if key not in schema:
                raise ValueError(f"unknown setting key '{key}' for plugin '{slug}'")
            spec = schema[key]
            is_secret = bool(spec.get("secret"))
            # Ignore placeholder masked echo-backs so editing another field keeps the secret intact.
            if is_secret and isinstance(raw_val, dict) and "masked" in raw_val:
                continue
            if is_secret and isinstance(raw_val, str) and raw_val.startswith("••••"):
                continue
            coerced = _coerce_setting_value(spec, raw_val)
            if is_secret:
                encoded = _encode_secret("" if coerced is None else str(coerced))
                stored_json = json.dumps(encoded)
                redacted_changes[key] = _mask_secret(str(coerced or ""))
            else:
                stored_json = json.dumps(coerced)
                redacted_changes[key] = coerced
            conn.execute(
                """
                INSERT INTO ext_plugin_settings (slug, key, value_json, is_secret, updated_at, updated_by)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug, key) DO UPDATE SET
                    value_json = excluded.value_json,
                    is_secret = excluded.is_secret,
                    updated_at = excluded.updated_at,
                    updated_by = excluded.updated_by
                """,
                (slug, key, stored_json, 1 if is_secret else 0, now, updated_by),
            )
    return redacted_changes


def load_settings(
    slug: str,
    schema: dict[str, dict[str, Any]],
    *,
    mask_secrets: bool = False,
    db_target: Any = None,
) -> dict[str, Any]:
    """Load merged plugin settings (defaults + SQLite overrides)."""
    stored: dict[str, tuple[str, int]] = {}
    try:
        with db.connect(db_target) as conn:
            rows = conn.execute(
                "SELECT key, value_json, is_secret FROM ext_plugin_settings WHERE slug = ?",
                (slug,),
            ).fetchall()
        for row in rows:
            stored[str(row["key"])] = (str(row["value_json"]), int(row["is_secret"]))
    except Exception:  # noqa: BLE001
        log.debug("Could not read ext_plugin_settings for '%s'; using defaults", slug, exc_info=True)

    out: dict[str, Any] = {}
    for key, spec in (schema or {}).items():
        is_secret = bool(spec.get("secret"))
        if key not in stored:
            default = spec.get("default")
            if mask_secrets and is_secret:
                out[key] = {"configured": bool(default), "masked": _mask_secret(str(default or ""))}
            else:
                out[key] = default
            continue
        raw_json, _row_secret = stored[key]
        try:
            decoded = json.loads(raw_json)
        except Exception:  # noqa: BLE001
            decoded = None
        if is_secret or _row_secret:
            plain = _decode_secret(str(decoded or ""))
            if mask_secrets:
                out[key] = {"configured": bool(plain), "masked": _mask_secret(plain)}
            else:
                out[key] = plain
        else:
            out[key] = decoded
    return out


# ---------------------------------------------------------- ext_plugin_kv ---


def kv_get(slug: str, key: str, default: Any = None, *, db_target: Any = None) -> Any:
    with db.connect(db_target) as conn:
        row = conn.execute(
            "SELECT value_json FROM ext_plugin_kv WHERE slug = ? AND key = ?",
            (slug, key),
        ).fetchone()
    if row is None:
        return default
    return json.loads(str(row["value_json"]))


def kv_set(slug: str, key: str, value: Any, *, db_target: Any = None) -> None:
    payload = json.dumps(value, allow_nan=False)
    now = _now_iso()
    with db.connect(db_target) as conn:
        conn.execute(
            """
            INSERT INTO ext_plugin_kv (slug, key, value_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(slug, key) DO UPDATE SET
                value_json = excluded.value_json,
                updated_at = excluded.updated_at
            """,
            (slug, key, payload, now),
        )


def kv_delete(slug: str, key: str, *, db_target: Any = None) -> bool:
    with db.connect(db_target) as conn:
        cur = conn.execute(
            "DELETE FROM ext_plugin_kv WHERE slug = ? AND key = ?",
            (slug, key),
        )
    return cur.rowcount > 0


def kv_list_keys(slug: str, prefix: str = "", *, db_target: Any = None) -> list[str]:
    with db.connect(db_target) as conn:
        if prefix:
            rows = conn.execute(
                "SELECT key FROM ext_plugin_kv WHERE slug = ? AND key LIKE ? ORDER BY key",
                (slug, f"{prefix}%"),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT key FROM ext_plugin_kv WHERE slug = ? ORDER BY key",
                (slug,),
            ).fetchall()
    return [str(r["key"]) for r in rows]


__all__ = [
    "get_plugin_row",
    "kv_delete",
    "kv_get",
    "kv_list_keys",
    "kv_set",
    "list_plugin_rows",
    "load_settings",
    "save_settings",
    "set_enabled",
    "set_verify_status",
    "upsert_plugin",
]
