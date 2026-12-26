"""One redaction implementation for the whole app (audit plan §4.1).

Before this module there were three divergent copies of "hide the api key":
``main._redact_keys`` (a 2-name dict walk), ``explain._redact`` (a 4-name set)
and ``panel._redact``. Each only knew about *key names*, so a secret that was
pasted into a prompt, echoed inside a provider error body, or carried in a URL
query string went straight into the record.

This module handles both halves:

``KEYS``
    Dict-key matching (case-insensitive, separator-insensitive) — catches
    ``api_key``, ``apiKey``, ``X-Api-Key``, ``Authorization``, ``token``, …
``PATTERNS``
    Value matching over strings — catches ``Bearer …``, ``?key=…`` inside a URL,
    and the recognizable shapes of the providers Axiom talks to (``AIza…``,
    ``sk-…``, ``ghp_…``, ``xoxb-…``), which is what catches a secret that leaked
    into a *message* rather than a named field.

Every writer of an audit row routes its payload through :func:`redact`, and the
counter it returns is persisted as ``redactions`` so a human can see that
scrubbing happened at all.

Secrets hygiene, extending ``core/config.py``'s rule: a raw secret value never
leaves a call site that has one. :func:`key_id` exists so a key can still be
*identified* — "was this the same key as last week?" — without being stored.

Usage:
    from app.core.redact import redact, key_id
    stats: dict[str, int] = {}
    safe = redact(payload, stats=stats)   # stats["n"] = replacements made
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

#: Placeholder written in place of a redacted value. Deliberately visible and
#: greppable: a reviewer should be able to see that something was removed
#: rather than wonder whether a field was always empty.
MARKER = "«redacted»"

# ---------------------------------------------------------------- key names ---

#: Dict keys whose *value* is never stored. Compared after lower-casing and
#: stripping ``-``/``_``/spaces, so ``X-Api-Key``, ``apiKey`` and ``api_key``
#: are one entry. Includes the provider env-var names because a settings dump
#: can carry them as keys.
KEYS: frozenset[str] = frozenset(
    {
        "apikey",
        "key",
        "keys",
        "secret",
        "secretkey",
        "clientsecret",
        "token",
        "accesstoken",
        "refreshtoken",
        "authtoken",
        "sessiontoken",
        "authorization",
        "auth",
        "bearer",
        "password",
        "passwordhash",
        "passwd",
        "pwd",
        "cookie",
        "cookies",
        "session",
        "credential",
        "credentials",
        "privatekey",
        "signature",
        # provider-specific field names seen in config.json / settings payloads
        "alpacaapikey",
        "alpacasecretkey",
        "finnhubapikey",
        "alphavantageapikey",
        "marketauxapikey",
        "serperapikey",
        "braveapikey",
        "xapikey",
        "apisecret",
    }
)

#: Keys excused from redaction even though a substring looks secret-ish. The
#: agent config reports booleans like ``api_key_set`` and the UI needs them;
#: redacting those would turn "is a key configured?" into a lie.
KEY_ALLOWLIST: frozenset[str] = frozenset(
    {
        "apikeyset",
        "keyid",
        "keyset",
        "envkeyname",
        "tokensexpected",
        "tokensprompt",
        "tokenscompletion",
        "tokenstotal",
        "tokensestimated",
        "maxtokens",
        "sessionid",
        "sessionttlmin",
        "keyoptional",
    }
)


def _norm_key(name: Any) -> str:
    """Normalize a dict key for comparison: lowercase, drop separators."""
    return re.sub(r"[\s_\-.]", "", str(name).lower())


def is_secret_key(name: Any) -> bool:
    """True when a dict key names a value that must never be stored."""
    n = _norm_key(name)
    if not n or n in KEY_ALLOWLIST:
        return False
    return n in KEYS


# ----------------------------------------------------------- value patterns ---

#: Value-level secret shapes. Order matters only for the marker; each pattern
#: keeps any structural prefix (``Bearer ``, ``key=``) so the redacted text
#: still reads as what it was.
PATTERNS: tuple[re.Pattern[str], ...] = (
    # Authorization headers and prose: "Bearer sk-abc123..."
    re.compile(r"(?i)\b(bearer|basic|token)\s+([A-Za-z0-9._\-+/=]{8,})"),
    # Query strings / JSON-ish fragments: ?key=abc, "api_key": "abc", &token=abc
    re.compile(
        r"(?i)\b(api[_-]?key|apikey|x-api-key|key|token|access[_-]?token|"
        r"secret|client[_-]?secret|password)(\"?\s*[:=]\s*\"?)([^&\"'\s,}]{6,})"
    ),
    # Recognizable provider key prefixes (the shapes Axiom's providers issue).
    re.compile(r"\bAIza[0-9A-Za-z._\-]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9._\-]{16,}"),
    re.compile(r"\bsk_[A-Za-z0-9._\-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    # Path-embedded bearer tokens: Discord webhook URLs carry the secret in the
    # path (``/api/webhooks/<id>/<token>``), as do Slack incoming webhooks.
    # Query-string redaction never saw these, so they reached the audit ledger.
    re.compile(r"(?i)(/api/webhooks/\d+/)([A-Za-z0-9_\-]{20,})"),
    re.compile(r"(?i)(/services/[A-Za-z0-9_\-/]+/)([A-Za-z0-9_\-]{20,})"),
    # Google/Gemini/OpenAI-style long opaque tokens are NOT matched by shape on
    # purpose: a false positive would redact real research text. They are
    # caught by key name or by the `key=`/`Bearer` prefixes above.
)

#: Group index holding the secret inside each PATTERNS entry (0 = whole match).
_PATTERN_GROUP: tuple[int, ...] = (2, 3, 0, 0, 0, 0, 0, 0, 2, 2)


def _bump(stats: dict[str, int] | None) -> None:
    if stats is not None:
        stats["n"] = stats.get("n", 0) + 1


def _sub_with_group(group: int, marker: str, stats: dict[str, int] | None):
    """Build a ``re.sub`` handler that replaces only group ``group``.

    Letting the surrounding structure stand (``Bearer ``, ``"api_key": "``)
    means a reviewer can still see *what kind* of value was removed instead of
    reading a hole in the payload.
    """

    def handler(m: re.Match[str]) -> str:
        whole = m.group(0)
        secret = m.group(group) if (m.lastindex or 0) >= group else ""
        if not secret:
            return whole
        _bump(stats)
        return whole.replace(secret, marker)

    return handler


def _sub_whole(marker: str, stats: dict[str, int] | None):
    def handler(_m: re.Match[str]) -> str:
        _bump(stats)
        return marker

    return handler


def redact_text(
    text: str,
    *,
    marker: str = MARKER,
    stats: dict[str, int] | None = None,
) -> str:
    """Replace recognizable secret values inside a string.

    Structural prefixes (``Bearer ``, ``"api_key": "``) are preserved so the
    redacted text still shows *what kind* of value was removed. ``stats``, when
    given, gets ``n`` incremented per replacement.
    """
    if not text:
        return text
    out = text
    for pattern, group in zip(PATTERNS, _PATTERN_GROUP, strict=True):
        handler = (
            _sub_with_group(group, marker, stats)
            if group
            else _sub_whole(marker, stats)
        )
        out = pattern.sub(handler, out)
    return out


# -------------------------------------------------------------- tree walker ---


def redact(
    obj: Any,
    *,
    marker: str = MARKER,
    stats: dict[str, int] | None = None,
    _depth: int = 0,
) -> Any:
    """Deep-copy ``obj`` with every secret removed.

    - a dict value whose key is a secret name becomes ``""`` (matching the
      historical ``main._redact_keys`` behaviour, so the Settings form still
      sees an empty field rather than the literal marker);
    - dict keys are then run through :func:`redact_text` too, because a query
      string decoded into ``{"key": "…"}`` is handled by the rule above but a
      payload can also be keyed by a URL;
    - every string (keys and values) gets the value-pattern scrub;
    - lists/tuples are walked; scalars pass through.

    Never raises: an object that cannot be walked is returned as ``str(obj)``
    with the patterns applied, so a hostile payload cannot break a writer.
    Depth is capped so a self-referential structure cannot recurse forever.
    """
    if _depth > 12:
        return marker
    if isinstance(obj, dict):
        out: dict[Any, Any] = {}
        for k, v in obj.items():
            if is_secret_key(k):
                if stats is not None:
                    stats["n"] = stats.get("n", 0) + 1
                out[k] = ""
                continue
            new_key = redact_text(str(k), marker=marker, stats=stats) if isinstance(k, str) else k
            out[new_key] = redact(v, marker=marker, stats=stats, _depth=_depth + 1)
        return out
    if isinstance(obj, (list, tuple)):
        return [redact(v, marker=marker, stats=stats, _depth=_depth + 1) for v in obj]
    if isinstance(obj, str):
        return redact_text(obj, marker=marker, stats=stats)
    if isinstance(obj, (bytes, bytearray)):
        try:
            return redact_text(bytes(obj).decode("utf-8", "replace"), marker=marker, stats=stats)
        except Exception:  # noqa: BLE001 — bytes must never break a writer
            return marker
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    # Anything else (a dataclass, a Response, an exception): stringify, then scrub.
    try:
        return redact_text(str(obj), marker=marker, stats=stats)
    except Exception:  # noqa: BLE001
        return marker


def redaction_count(stats: dict[str, int] | None) -> int:
    """Replacements recorded in a ``stats`` counter (0 when None/empty)."""
    if not stats:
        return 0
    try:
        return int(stats.get("n", 0))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- key identity --


def key_id(value: str | None) -> str:
    """Stable, non-reversible fingerprint of an API key: ``sha256[:12]``.

    Lets the audit ledger answer "same key as the run that produced the
    published result?" and "when did the key change?" without storing anything
    that could be used to authenticate.
    """
    s = (value or "").strip()
    if not s:
        return ""
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:12]


def mask(value: str | None, keep: int = 4) -> str:
    """``***<last4>`` for logs — delegates to the house helper when available.

    ``core/config.mask_secret`` already implements this; the local fallback
    exists so this module has no import cycle with the settings loader.
    """
    s = (value or "").strip()
    if not s:
        return "<unset>"
    return "***" + s[-keep:] if keep else "***"
