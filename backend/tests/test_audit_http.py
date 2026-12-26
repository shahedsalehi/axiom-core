"""Outbound HTTP capture (feature #92) and the single-seam guard.

Every external API call Axiom makes (news, sentiment, search, crypto, macro,
broker, webhook) is supposed to travel through :mod:`app.data.http_client`, which
is where the ledger hooks in. That only stays true if nothing imports ``requests``
directly, so :func:`test_no_module_imports_requests_directly` enforces it — the
seam erodes silently otherwise, and a silently incomplete audit ledger is worse
than none.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app.data import http_client
from app.audit.store import AuditStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = AuditStore(db_path=tmp_path / "axiom.db")
    # Patch BOTH bindings (see test_audit_api for why) and drop the cached
    # instance so nothing built before the patch survives.
    from app.audit import store as store_mod
    from app import audit as audit_pkg

    monkeypatch.setattr(store_mod, "audit_store", lambda: s)
    monkeypatch.setattr(audit_pkg, "audit_store", lambda: s)
    store_mod.reset_store()
    return s


class FakeResponse:
    def __init__(self, status_code=200, body=b'{"ok": true}', encoding="utf-8"):
        self.status_code = status_code
        self.content = body
        self.encoding = encoding

    def json(self):
        return json.loads(self.content.decode(self.encoding))

    @property
    def text(self):
        return self.content.decode(self.encoding, "replace")


# ------------------------------------------------------- provider mapping --


@pytest.mark.parametrize(
    "url,provider,kind",
    [
        ("https://finnhub.io/api/v1/company-news?symbol=SPY", "finnhub", "news"),
        ("https://www.alphavantage.co/query?function=NEWS_SENTIMENT", "alphavantage", "sentiment"),
        ("https://api.marketaux.com/v1/news/all", "marketaux", "sentiment"),
        ("https://google.serper.dev/search", "serper", "search"),
        ("https://api.search.brave.com/res/v1/web/search", "brave", "search"),
        ("https://html.duckduckgo.com/html/?q=x", "duckduckgo", "search"),
        ("https://api.coingecko.com/api/v3/coins/markets", "coingecko", "crypto"),
        ("https://api.stlouisfed.org/fred/series/observations", "fred", "macro"),
        ("https://stooq.com/q/d/l/?s=spy.us", "stooq", "quotes"),
        ("https://paper-api.alpaca.markets/v2/account", "alpaca", "broker"),
        ("https://query1.finance.yahoo.com/v7/finance/quote", "yahoo", "quotes"),
        ("https://news.google.com/rss/search?q=markets", "google-news", "news"),
        ("http://127.0.0.1:8888/v1/models", "local", "local"),
        ("https://example.invalid/unknown", "", ""),
    ],
)
def test_provider_classification(url, provider, kind):
    assert http_client.classify(url) == (provider, kind)


# ---------------------------------------------------------------- capture --


def test_get_records_status_bytes_and_latency(store, monkeypatch):
    monkeypatch.setattr(
        http_client, "_dispatch", lambda *a, **k: FakeResponse(200, b"x" * 500)
    )
    http_client.get("https://finnhub.io/api/v1/news?symbol=SPY", timeout=5)

    rows = store.list_http()
    assert len(rows) == 1
    row = rows[0]
    assert row["method"] == "GET"
    assert row["provider"] == "finnhub"
    assert row["kind"] == "news"
    assert row["host"] == "finnhub.io"
    assert row["path"] == "/api/v1/news"
    assert row["status"] == 200
    assert row["ok"] is True
    assert row["response_bytes"] == 500
    assert row["duration_ms"] >= 0


def test_post_records_the_request_body(store, monkeypatch):
    monkeypatch.setattr(http_client, "_dispatch", lambda *a, **k: FakeResponse(200))
    http_client.post(
        "https://discord.com/api/webhooks/1/abc",
        json={"content": "alert fired: SPY 500"},
        timeout=5,
    )
    row = store.list_http()[0]
    assert row["method"] == "POST"
    assert row["provider"] == "discord"
    assert "alert fired" in row["request_body"]


def test_a_transport_failure_is_recorded_with_the_error(store, monkeypatch):
    def boom(*_a, **_k):
        raise http_client.ConnectionError("connection reset")

    monkeypatch.setattr(http_client, "_dispatch", boom)
    with pytest.raises(http_client.ConnectionError):
        http_client.get("https://finnhub.io/api/v1/news", timeout=5)

    rows = store.list_http()
    assert len(rows) == 1
    assert rows[0]["ok"] is False
    assert rows[0]["status"] == 0
    assert "connection reset" in rows[0]["error"]


def test_a_5xx_is_recorded_as_not_ok(store, monkeypatch):
    monkeypatch.setattr(
        http_client, "_dispatch", lambda *a, **k: FakeResponse(503, b"down")
    )
    http_client.get("https://api.search.brave.com/x", timeout=5)
    row = store.list_http()[0]
    assert row["status"] == 503
    assert row["ok"] is False


def test_the_calling_module_is_attributed(store, monkeypatch):
    monkeypatch.setattr(http_client, "_dispatch", lambda *a, **k: FakeResponse(200))
    http_client.get("https://finnhub.io/x", timeout=5)
    caller = store.list_http()[0]["caller"]
    assert caller  # never empty in-process
    assert caller != "app.data.http_client"  # it names the caller, not the seam
    assert "test_audit_http" in caller


def test_the_session_in_context_is_attributed(store, monkeypatch):
    from app.audit import audit_context

    monkeypatch.setattr(http_client, "_dispatch", lambda *a, **k: FakeResponse(200))
    with audit_context(session_id="ses-42"):
        http_client.get("https://finnhub.io/x", timeout=5)
    assert store.list_http()[0]["session_id"] == "ses-42"


# ------------------------------------------------------------- redaction --


def test_a_secret_in_the_url_query_is_scrubbed(store, monkeypatch):
    monkeypatch.setattr(http_client, "_dispatch", lambda *a, **k: FakeResponse(200))
    http_client.get(
        "https://api.stlouisfed.org/fred/series?series_id=GDP&api_key=abcdef1234567890",
        timeout=5,
    )
    row = store.list_http(session_id="")[0]
    assert "abcdef1234567890" not in row["url"]
    assert "series_id=GDP" in row["url"]  # the useful part survives
    assert row["redactions"] >= 0  # counted when matched


def test_a_bearer_token_in_a_request_body_is_scrubbed(store, monkeypatch):
    monkeypatch.setattr(http_client, "_dispatch", lambda *a, **k: FakeResponse(200))
    http_client.post(
        "https://hooks.slack.com/services/x",
        json={"text": "Authorization: Bearer sk-abcdefghijklmnopqrstuvwxyz"},
        timeout=5,
    )
    row = store.list_http()[0]
    assert "sk-abcdefghijklmnopqrstuvwxyz" not in row["request_body"]


def test_the_response_preview_is_capped(store, monkeypatch):
    monkeypatch.setattr(
        http_client, "_dispatch", lambda *a, **k: FakeResponse(200, b"z" * 50000)
    )
    http_client.get("https://finnhub.io/x", timeout=5)
    row = store.list_http()[0]
    assert len(row["response_preview"]) <= 2100
    assert row["response_bytes"] == 50000  # the size is still exact


def test_cache_marker_is_recorded_and_not_forwarded(store, monkeypatch):
    seen: list[dict] = []

    def fake_dispatch(_method, _url, **kwargs):
        seen.append(kwargs)
        return FakeResponse(200)

    monkeypatch.setattr(http_client, "_dispatch", fake_dispatch)
    http_client.get("https://finnhub.io/x", timeout=5, _audit_from_cache=True)

    assert store.list_http()[0]["from_cache"] is True
    # the audit-only marker must never reach requests (it would TypeError)
    assert "_audit_from_cache" not in seen[0]


def test_private_transport_records_only_metadata(store, monkeypatch):
    def dispatch(method, url, **kwargs):
        assert kwargs["json"] == {"note": "Private editorial note"}
        return FakeResponse(200, b'{"reason":"Private reader report"}')

    monkeypatch.setattr(http_client, "_dispatch_private", dispatch)
    response = http_client.request(
        "POST", "https://reader.example.com/resolve", json={"note": "Private editorial note"},
        _private_transport=True,
    )
    assert response.json()["reason"] == "Private reader report"
    rows = store.list_http()
    assert len(rows) == 1 and rows[0]["status"] == 200
    exported = json.dumps(rows)
    assert "Private editorial note" not in exported and "Private reader report" not in exported


def test_audit_failure_does_not_break_the_request(store, monkeypatch):
    monkeypatch.setattr(http_client, "_dispatch", lambda *a, **k: FakeResponse(200))
    monkeypatch.setattr(
        "app.audit.store.AuditStore.record_http",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("ledger on fire")),
    )
    resp = http_client.get("https://finnhub.io/x", timeout=5)
    assert resp.status_code == 200


# ------------------------------------------------------------- kill switch --


def test_audit_disabled_records_nothing_but_still_requests(store, monkeypatch):
    monkeypatch.setattr(http_client, "_dispatch", lambda *a, **k: FakeResponse(200))
    monkeypatch.setenv("AXIOM_AUDIT_ENABLED", "0")
    resp = http_client.get("https://finnhub.io/x", timeout=5)
    assert resp.status_code == 200
    assert store.list_http() == []


# ------------------------------------------------------------- the guard --


#: Files allowed to import ``requests`` directly. ``http_client`` IS the seam;
#: ``agent.llm`` owns the LLM transport, which is audited separately (and must
#: stay byte-compatible with its own retry/pacing semantics). The audit package
#: never makes requests itself.
_ALLOWED_REQUEST_IMPORTERS = {
    "app/data/http_client.py",
    "app/agent/llm.py",
}

_IMPORT_RE = re.compile(r"^\s*(?:import\s+requests\b|from\s+requests[\s.])", re.MULTILINE)


def test_no_module_imports_requests_directly():
    """The audit seam must not erode.

    A new module that reaches for ``requests`` silently produces an unaudited
    external call — the exact failure this feature exists to prevent. If a new
    call site genuinely needs raw requests, add it here deliberately and say why.
    """
    app_root = Path(__file__).resolve().parents[1] / "app"
    offenders: list[str] = []
    for path in app_root.rglob("*.py"):
        rel = path.relative_to(app_root.parent).as_posix()
        if rel in _ALLOWED_REQUEST_IMPORTERS:
            continue
        text = path.read_text(encoding="utf-8")
        if _IMPORT_RE.search(text):
            offenders.append(rel)
    assert offenders == [], (
        "these modules import requests directly, bypassing the audit seam; "
        f"use app.data.http_client instead: {sorted(offenders)}"
    )
