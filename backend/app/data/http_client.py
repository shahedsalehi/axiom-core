"""Shared outbound HTTP session (connection pooling) for Axiom data calls.

One process-wide ``requests.Session`` keeps TCP/TLS connections warm across
call sites (news providers, stooq CSV fetches, health pings), cutting
per-request latency versus bare ``requests.get``/``post`` which open a fresh
connection every time.

``max_retries=0`` preserves the historical fail-fast transport behavior —
retry policies stay per call site where one exists (e.g. CoinGecko's bounded
Retry-After backoff). Per-call ``timeout=`` remains mandatory at each site.

**Every call is audited.** :func:`get`/:func:`post` are the single seam the audit
ledger hooks (features #91/#92), which is why the whole app is expected to route
its outbound HTTP through them rather than importing ``requests`` directly —
``tests/test_audit_no_direct_requests.py`` enforces that. The record captures
provider, kind, status, byte count, latency and the session that triggered it,
with every URL/body/preview redacted by :mod:`app.core.redact`.

Use the module-level :func:`get` / :func:`post` helpers (drop-in for the
``requests`` equivalents) so tests have a single seam to monkeypatch.
"""

from __future__ import annotations

import ipaddress
import logging
import socket
import threading
import time
from typing import Any
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

log = logging.getLogger("axiom.data.http")

#: Re-exported so a call site that migrated off ``import requests`` can still
#: catch the transport exception without importing requests back in (which the
#: no-direct-requests guard forbids): ``except http_client.RequestException``.
RequestException = requests.RequestException
HTTPError = requests.HTTPError
Timeout = requests.Timeout
ConnectionError = requests.ConnectionError

#: The pristine module, kept so :func:`_delegated` can tell a patched double from
#: the real thing by identity.
_REAL_REQUESTS = requests

_lock = threading.Lock()
_session: requests.Session | None = None

#: ``(host needle, path needle, provider, kind)`` — checked before the plain
#: substring map so one host can serve more than one kind (Yahoo serves both news
#: and quotes; a single substring rule would mislabel one of them). An empty
#: needle matches anything.
HOST_PATH_MAP: tuple[tuple[str, str, str, str], ...] = (
    ("finance.yahoo.com", "/news", "yahoo", "news"),
    ("finance.yahoo.com", "/quote", "yahoo", "quotes"),
    ("finance.yahoo.com", "/chart", "yahoo", "quotes"),
    ("query1.finance.yahoo.com", "/v7/finance/quote", "yahoo", "quotes"),
    ("query2.finance.yahoo.com", "/v7/finance/quote", "yahoo", "quotes"),
    ("query1.finance.yahoo.com", "/v8/finance/chart", "yahoo", "quotes"),
    ("query2.finance.yahoo.com", "/v8/finance/chart", "yahoo", "quotes"),
    ("finance.yahoo.com", "", "yahoo", "quotes"),
)

#: Host-substring -> (provider, kind). Declarative so a new provider is one line
#: and so the audit page can group "how much news did we pull" without parsing
#: URLs in the UI.
PROVIDER_MAP: tuple[tuple[str, str, str], ...] = (
    ("finnhub.io", "finnhub", "news"),
    ("alphavantage.co", "alphavantage", "sentiment"),
    ("marketaux.com", "marketaux", "sentiment"),
    ("serper.dev", "serper", "search"),
    ("googleapis.com/customsearch", "google", "search"),
    ("api.search.brave.com", "brave", "search"),
    ("duckduckgo.com", "duckduckgo", "search"),
    ("coingecko.com", "coingecko", "crypto"),
    ("stlouisfed.org", "fred", "macro"),
    ("stooq.com", "stooq", "quotes"),
    ("alpaca.markets", "alpaca", "broker"),
    ("news.google.com", "google-news", "news"),
    ("discord.com", "discord", "webhook"),
    ("hooks.slack.com", "slack", "webhook"),
    ("generativelanguage.googleapis.com", "gemini", "llm"),
    ("api.openai.com", "openai", "llm"),
    ("api.anthropic.com", "anthropic", "llm"),
    ("openrouter.ai", "openrouter", "llm"),
    ("finance.yahoo.com", "yahoo", "quotes"),
    ("yahoo.com", "yahoo", "quotes"),
    ("localhost", "local", "local"),
    ("127.0.0.1", "local", "local"),
)


def classify(url: str) -> tuple[str, str]:
    """``(provider, kind)`` for a URL, or ``("", "")`` when unrecognized.

    Host+path rules win over bare host rules, so a host that serves several kinds
    (Yahoo: news vs quotes) is labelled by what was actually requested.
    """
    text = (url or "").lower()
    try:
        parsed = urlparse(text)
        host, path = parsed.netloc, parsed.path
    except Exception:  # noqa: BLE001 — an unparsable URL falls through to substrings
        host, path = "", ""
    for host_needle, path_needle, provider, kind in HOST_PATH_MAP:
        if host_needle and host_needle not in host:
            continue
        if path_needle and path_needle not in path:
            continue
        return provider, kind
    for needle, provider, kind in PROVIDER_MAP:
        if needle in text:
            return provider, kind
    return "", ""


def caller_name(depth: int = 3) -> str:
    """``module.function`` of the first frame outside this module.

    Cheap enough for this path (one ``sys._getframe`` walk of a few frames) and
    the single most useful field when reading the HTTP ledger back: it says
    *which* code fetched a URL, which a URL alone cannot.
    """
    import sys

    try:
        frame = sys._getframe(1)
    except ValueError:  # pragma: no cover — no frame (embedded interpreter)
        return ""
    steps = 0
    while frame is not None and steps < depth + 4:
        name = frame.f_globals.get("__name__", "")
        if name and name != __name__:
            func = frame.f_code.co_name
            return f"{name}.{func}" if func else name
        frame = frame.f_back
        steps += 1
    return ""


def get_session() -> requests.Session:
    """The shared session (created lazily, thread-safe)."""
    global _session
    if _session is None:
        with _lock:
            if _session is None:
                s = requests.Session()
                adapter = HTTPAdapter(
                    max_retries=0,
                    pool_connections=10,
                    pool_maxsize=25,
                )
                s.mount("https://", adapter)
                s.mount("http://", adapter)
                _session = s
    return _session


def _preview(response: Any) -> tuple[str, int]:
    """A short text preview + byte count for an audit row.

    Reads ``response.content`` length when available (no decode) and only
    decodes a bounded head, so auditing a large CSV/parquet fetch does not
    duplicate the payload in memory.
    """
    try:
        raw = getattr(response, "content", b"") or b""
        size = len(raw)
        head = raw[:2048]
        try:
            text = head.decode(getattr(response, "encoding", None) or "utf-8", "replace")
        except (LookupError, TypeError):
            text = head.decode("utf-8", "replace")
        return text, size
    except Exception:  # noqa: BLE001 — a weird response object must not break us
        return "", 0


def _audit(
    method: str,
    url: str,
    *,
    kwargs: dict[str, Any],
    response: Any = None,
    error: str = "",
    started: float,
    t0: float,
    from_cache: bool = False,
    private: bool = False,
) -> None:
    """Write one audit row for a completed/attempted request (never raises)."""
    try:
        from app.audit import record_http

        provider, kind = classify(url)
        preview, size = _preview(response) if response is not None and not private else ("", 0)
        status = int(getattr(response, "status_code", 0) or 0)
        record_http(
            method=method,
            url=url,
            status=status,
            ok=(0 < status < 400) if response is not None else False,
            error=error,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            response_body=preview,
            response_bytes=size,
            request_body=None if private else kwargs.get("json"),
            provider=provider,
            kind=kind,
            caller=caller_name(),
            from_cache=from_cache,
            started_at=started,
        )
    except Exception as exc:  # noqa: BLE001 — auditing must never fail a request
        log.debug("http audit write failed: %s", exc)


def _delegated(method: str) -> Any | None:
    """The module-level ``requests`` function when a caller has patched it.

    Two reasons this exists rather than being dead weight:

    1. **Call-site doubles.** Existing suites stub ``fred.requests.get`` /
       ``summary.requests.get`` — and since this module *is* the module those
       names now resolve through, patching it replaces ``requests.get`` here too.
       Honouring that keeps those suites meaningful instead of letting them fall
       through to a real network call.
    2. **Explicit opt-out.** A caller that genuinely needs bare requests (no
       pooling) can pass its own function; the call is still audited.

    Detection is by identity against the pristine module, so normal operation
    (where ``requests.get`` is untouched) never takes this path and the pooled
    session stays the default.
    """
    public = getattr(requests, method, None)
    pristine = getattr(_REAL_REQUESTS, method, None)
    if public is None or public is pristine:
        return None
    return public


def _dispatch(method: str, url: str, **kwargs) -> requests.Response:
    """The transport: pooled session by default, a patched double when one exists.

    This is the innermost seam — tests stub it to drive a request without a
    network call while still exercising the audit path in :func:`request`.
    """
    return get_session().request(method, url, **kwargs)


def _perform(method: str, url: str, kwargs: dict[str, Any]) -> Any:
    """Issue the request via :func:`_dispatch`, honouring a patched ``requests``."""
    upper = method.upper()
    if upper == "GET":
        patched = _delegated("get")
        if patched is not None:
            return patched(url, **kwargs)
    elif upper == "POST":
        patched = _delegated("post")
        if patched is not None:
            return patched(url, **kwargs)
    return _dispatch(method, url, **kwargs)


def _dispatch_private(method: str, url: str, **kwargs) -> requests.Response:
    with requests.Session() as session:
        session.trust_env = False
        return session.request(method, url, **kwargs)


def request(method: str, url: str, *, _private_transport: bool = False, **kwargs) -> requests.Response:
    """Session-backed ``requests.request`` with one audit row per attempt."""
    started = time.time()
    t0 = time.perf_counter()
    # Audit-only markers are ours, not requests'; strip them before the call.
    from_cache = bool(kwargs.pop("_audit_from_cache", False))
    try:
        response = _dispatch_private(method, url, **kwargs) if _private_transport else _perform(method, url, kwargs)
    except requests.RequestException as exc:
        error = type(exc).__name__ if _private_transport else f"{type(exc).__name__}: {exc}"
        _audit(
            method, url, kwargs=kwargs, error=error,
            started=started, t0=t0, from_cache=from_cache, private=_private_transport,
        )
        raise
    _audit(method, url, kwargs=kwargs, response=response, started=started, t0=t0,
           from_cache=from_cache, private=_private_transport)
    return response


def get(url: str, **kwargs) -> requests.Response:
    """Session-backed, audited drop-in for ``requests.get``."""
    return request("GET", url, **kwargs)


def post(url: str, **kwargs) -> requests.Response:
    """Session-backed, audited drop-in for ``requests.post``."""
    return request("POST", url, **kwargs)


def put(url: str, **kwargs) -> requests.Response:
    """Session-backed, audited drop-in for ``requests.put``."""
    return request("PUT", url, **kwargs)


def delete(url: str, **kwargs) -> requests.Response:
    """Session-backed, audited drop-in for ``requests.delete``."""
    return request("DELETE", url, **kwargs)


def url_host(url: str) -> str:
    """Host of a URL ("" when unparsable) — used by the provider classification tests."""
    try:
        return urlparse(url).netloc
    except Exception:  # noqa: BLE001
        return ""


def _is_forbidden_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    return bool(
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def validate_outbound_url(url: str, *, allow_private: bool = False) -> None:
    """Reject non-HTTP(S) schemes and private/loopback/metadata SSRF targets."""
    if not url or not isinstance(url, str):
        raise ValueError("Invalid URL")
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL is missing a hostname")
    if allow_private:
        return
    if host in ("localhost", "localhost.localdomain", "host.docker.internal") or host.endswith(".local"):
        raise ValueError(f"SSRF blocked: internal hostname {host!r}")
    if _is_forbidden_ip(host):
        raise ValueError(f"SSRF blocked: private/internal address for {host}")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return
    for info in infos:
        sockaddr = info[4]
        if sockaddr and _is_forbidden_ip(str(sockaddr[0])):
            raise ValueError(f"SSRF blocked: DNS resolved {host} to private/internal IP")
