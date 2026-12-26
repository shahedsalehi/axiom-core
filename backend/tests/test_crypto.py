"""Tests for the crypto market module + Daily Crypto Brief (backend).

Mock-friendly: no network in CI. CoinGecko calls are monkeypatched at
``app.modules.crypto.summary.requests.get``, OHLCV frames come from synthetic
pandas frames injected via ``summary._load_frames``, and the agent endpoints
are exercised through TestClient with stores redirected into tmp_path.
"""

from __future__ import annotations

import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from app.data import http_client


# --- helpers -----------------------------------------------------------------


def _mk_frame(closes, volumes=None, end="2026-08-24"):
    """Synthetic daily OHLCV frame (crypto trades every calendar day)."""
    n = len(closes)
    idx = pd.date_range(end=end, periods=n, freq="D")
    vols = list(volumes) if volumes is not None else [1000.0] * n
    return pd.DataFrame(
        {
            "Open": [float(c) for c in closes],
            "High": [float(c) for c in closes],
            "Low": [float(c) for c in closes],
            "Close": [float(c) for c in closes],
            "Volume": [float(v) for v in vols],
        },
        index=idx,
    )


FIVE_SYMS = ["BTC-USD", "ETH-USD", "SOL-USD", "DOGE-USD", "ADA-USD"]


@pytest.fixture
def cs(monkeypatch):
    """The summary module with a cold ranking cache (no cross-test pollution)."""
    import app.modules.crypto.summary as mod

    mod._CG_CACHE["ts"] = 0.0
    mod._CG_CACHE["symbols"] = []
    yield mod
    mod._CG_CACHE["ts"] = 0.0
    mod._CG_CACHE["symbols"] = []


def _static_ranking(mod):
    return lambda n, refresh=False: list(mod.TOP_CRYPTO)[:n]


# --- symbol universe ----------------------------------------------------------


def test_rank_universe_consistent(cs):
    assert len(cs.TOP_CRYPTO) == 60
    assert len(set(cs.TOP_CRYPTO)) == 60
    assert all(sym.endswith("-USD") for sym in cs.TOP_CRYPTO)
    assert cs.RANK == {sym: i + 1 for i, sym in enumerate(cs.TOP_CRYPTO)}
    assert cs.RANK["BTC-USD"] == 1 and cs.RANK["ETH-USD"] == 2


def test_name_for_top_and_fallback(cs):
    assert cs.name_for("BTC-USD") == "Bitcoin"
    assert cs.name_for("SOL-USD") == "Solana"
    assert cs.name_for("FOO-USD") == "Foo"
    assert cs.name_for("weird input") == "Weird Input"  # no '-USD', still safe
    assert cs.name_for(None) == ""


def test_top_crypto_symbols_fallback_on_request_error(cs, monkeypatch):
    def boom(*a, **k):
        raise ConnectionError("offline")

    monkeypatch.setattr(http_client, "get", boom)
    out = cs.top_crypto_symbols(20)
    assert out == list(cs.TOP_CRYPTO)[:20]
    big = cs.top_crypto_symbols(500)
    assert len(big) == min(500, len(cs.RANK)) == 60
    # the degraded fallback must NOT be cached as live ranking data
    assert cs._CG_CACHE["symbols"] == []


def test_top_crypto_symbols_bad_json_fallback(cs, monkeypatch):
    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            raise ValueError("bad json")

    monkeypatch.setattr(http_client, "get", lambda *a, **k: _Resp())
    assert cs.top_crypto_symbols(10) == list(cs.TOP_CRYPTO)[:10]
    assert cs._CG_CACHE["symbols"] == []


def test_top_crypto_symbols_http_error_fallback(cs, monkeypatch):
    class _Resp:
        def raise_for_status(self):
            raise RuntimeError("HTTP 429")

        def json(self):
            return []

    monkeypatch.setattr(http_client, "get", lambda *a, **k: _Resp())
    assert cs.top_crypto_symbols(7) == list(cs.TOP_CRYPTO)[:7]


def test_top_crypto_symbols_coingecko_parse_maps_skips_fills(cs, monkeypatch):
    payload = [
        {"symbol": "btc"},
        {"symbol": "xyz"},  # no Yahoo mapping -> skipped
        {"symbol": "btc"},  # duplicate -> skipped
        {"symbol": "eth"},
        {"symbol": None},  # garbage row -> skipped
    ]

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    monkeypatch.setattr(http_client, "get", lambda *a, **k: _Resp())
    out = cs.top_crypto_symbols(5)
    # mapped coins first (CoinGecko order), then static fill to exactly n=5
    assert out == ["BTC-USD", "ETH-USD", "USDT-USD", "BNB-USD", "SOL-USD"]
    assert all(sym in cs.RANK for sym in out)


def test_top_crypto_symbols_cache_within_ttl(cs, monkeypatch):
    payload = [{"symbol": "btc"}, {"symbol": "eth"}]
    calls = {"n": 0}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    def fake_get(*a, **k):
        calls["n"] += 1
        return _Resp()

    monkeypatch.setattr(http_client, "get", fake_get)
    first = cs.top_crypto_symbols(4)
    second = cs.top_crypto_symbols(4)
    assert first == second == ["BTC-USD", "ETH-USD", "USDT-USD", "BNB-USD"]
    assert calls["n"] == 1  # served from the 6h cache, no re-fetch


def test_top_crypto_symbols_refresh_bypasses_cache(cs, monkeypatch):
    payload = [{"symbol": "sol"}]
    calls = {"n": 0}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return payload

    def fake_get(*a, **k):
        calls["n"] += 1
        return _Resp()

    monkeypatch.setattr(http_client, "get", fake_get)
    assert cs.top_crypto_symbols(3) == ["SOL-USD", "BTC-USD", "ETH-USD"]
    assert cs.top_crypto_symbols(3) == ["SOL-USD", "BTC-USD", "ETH-USD"]
    assert calls["n"] == 1
    assert cs.top_crypto_symbols(3, refresh=True) == ["SOL-USD", "BTC-USD", "ETH-USD"]
    assert calls["n"] == 2  # refresh forced a re-fetch


# --- crypto_summary on synthetic frames ----------------------------------------


def _patch_frames(monkeypatch, cs, frames, universe=None):
    """Pin the ranked universe + synthetic frames so nothing touches network/disk."""
    if universe is None:
        universe = sorted(frames, key=lambda s: cs.RANK.get(s, 9999))
    monkeypatch.setattr(cs, "_load_frames", lambda symbols, cache=None: {
        s: frames[s] for s in symbols if s in frames
    })
    monkeypatch.setattr(cs, "top_crypto_symbols", lambda n, refresh=False: list(universe))


def test_crypto_summary_change_calcs(cs, monkeypatch):
    closes = [100.0, 102.0, 101.0, 103.0, 104.0, 106.0, 105.0, 110.0]
    _patch_frames(monkeypatch, cs, {"BTC-USD": _mk_frame(closes)})
    out = cs.crypto_summary(top_n=5)
    assert out["ok"] is True
    coin = out["coins"][0]
    assert coin["symbol"] == "BTC-USD"
    assert coin["rank"] == 1
    assert coin["name"] == "Bitcoin"
    assert coin["price"] == 110.0
    assert abs(coin["change_24h_pct"] - (110.0 / 105.0 - 1.0)) < 1e-9
    assert abs(coin["change_7d_pct"] - (110.0 / 100.0 - 1.0)) < 1e-9
    assert coin["cached_as_of"] == "2026-08-24"


def test_crypto_summary_breadth_counts_and_share(cs, monkeypatch):
    frames = {
        "BTC-USD": _mk_frame([100.0, 105.0]),          # +5%
        "ETH-USD": _mk_frame([100.0, 98.0]),           # -2%
        "SOL-USD": _mk_frame([50.0, 50.0]),            # flat
        "DOGE-USD": _mk_frame([0.10, 0.11], volumes=[900.0, 900.0]),
        "ADA-USD": _mk_frame([2.0, 1.94]),
    }
    _patch_frames(monkeypatch, cs, frames)
    out = cs.crypto_summary(top_n=5)
    mkt = out["market"]
    assert mkt["advancers"] == 2 and mkt["decliners"] == 2 and mkt["flat"] == 1
    expected_avg = (0.05 + -0.02 + 0.0 + 0.10 + -0.03) / 5
    assert abs(mkt["avg_change_24h"] - expected_avg) < 1e-9
    assert mkt["btc_change_24h"] > 0 and mkt["eth_change_24h"] < 0
    # volumes: BTC 1000 of (1000+1000+1000+900+1000) = 1000/4900
    assert abs(mkt["btc_volume_share_pct"] - round(100.0 * 1000.0 / 4900.0, 2)) < 1e-6
    assert mkt["generated_at"]


def test_crypto_summary_gainers_losers_ordering(cs, monkeypatch):
    frames = {
        "BTC-USD": _mk_frame([100.0, 101.0]),   # +1%
        "ETH-USD": _mk_frame([100.0, 104.0]),   # +4% best gainer
        "SOL-USD": _mk_frame([100.0, 102.0]),   # +2%
        "DOGE-USD": _mk_frame([100.0, 90.0]),   # -10% worst loser
        "ADA-USD": _mk_frame([100.0, 97.0]),    # -3%
    }
    _patch_frames(monkeypatch, cs, frames)
    mkt = cs.crypto_summary(top_n=5)["market"]
    gainers = [g["symbol"] for g in mkt["top_gainers"]]
    losers = [row["symbol"] for row in mkt["top_losers"]]
    assert gainers == ["ETH-USD", "SOL-USD", "BTC-USD"]
    assert losers == ["DOGE-USD", "ADA-USD", "BTC-USD"]
    changes = [g["change_24h_pct"] for g in mkt["top_gainers"]]
    assert changes == sorted(changes, reverse=True)


def test_crypto_summary_unavailable_coins_counted(cs, monkeypatch):
    # 5 symbols requested, only BTC has usable data -> 4 unavailable
    frames = {"BTC-USD": _mk_frame([1.0, 2.0])}
    _patch_frames(monkeypatch, cs, frames, universe=FIVE_SYMS)
    out = cs.crypto_summary(top_n=5)
    assert out["ok"] is True
    assert out["unavailable"] == 4
    assert set(out["missing"]) == {"ETH-USD", "SOL-USD", "DOGE-USD", "ADA-USD"}
    assert [c["symbol"] for c in out["coins"]] == ["BTC-USD"]


def test_crypto_summary_empty_data_degrades_to_ok_false(cs, monkeypatch):
    _patch_frames(monkeypatch, cs, {})
    out = cs.crypto_summary(top_n=5)
    assert out["ok"] is False
    assert "error" in out and out["error"]
    assert "coins" not in out or not out.get("coins")


def test_crypto_summary_never_raises_on_bad_frames(cs, monkeypatch):
    # A frame missing OHLCV columns must be skipped, not crash the summary.
    bad = pd.DataFrame({"Close": []})
    _patch_frames(monkeypatch, cs, {"BTC-USD": bad})
    out = cs.crypto_summary(top_n=5)
    assert out["ok"] is False  # nothing usable left


def test_crypto_summary_json_safe_no_nan(cs, monkeypatch):
    # NaN volume flows through the raw row and MUST be cleaned before output.
    frames = {
        "BTC-USD": _mk_frame([100.0, 101.0], volumes=[float("nan"), float("nan")]),
        "ETH-USD": _mk_frame([200.0, 202.0]),
        "SOL-USD": _mk_frame([50.0, 51.0]),
        "DOGE-USD": _mk_frame([0.1, 0.1]),
        "ADA-USD": _mk_frame([2.0, 2.02]),
    }
    _patch_frames(monkeypatch, cs, frames)
    out = cs.crypto_summary(top_n=5)
    assert isinstance(out, dict) and out["ok"] is True
    btc = next(c for c in out["coins"] if c["symbol"] == "BTC-USD")
    assert btc["volume_usd"] is None  # NaN -> None via tools._clean
    json.dumps(out, allow_nan=False)  # would raise ValueError on any NaN/Inf


def test_crypto_summary_alias_fallback(cs, monkeypatch):
    # When the canonical symbol has no frame but its alias does, the row is
    # produced from alias data and not counted missing (one retry, never raise).
    real_frame = _mk_frame([100.0, 101.0])
    # Ensure the alias mapping for this test exists
    monkeypatch.setitem(cs.SYMBOL_ALIASES, "MATIC-USD", "POL-USD")

    def fake_load_frame(symbol, cache, start):
        if symbol == "POL-USD":
            return real_frame
        return None  # MATIC-USD primary missing

    monkeypatch.setattr(cs, "_load_frame", fake_load_frame)
    monkeypatch.setattr(cs, "top_crypto_symbols", lambda n, refresh=False: ["MATIC-USD"])
    out = cs.crypto_summary(top_n=5)
    assert out["ok"] is True
    assert out["unavailable"] == 0
    assert out["missing"] == []
    assert len(out["coins"]) == 1
    assert out["coins"][0]["symbol"] == "MATIC-USD"
    assert out["coins"][0]["price"] == 101.0
    # Alias fallback also works via _load_frames directly
    frames = cs._load_frames(["MATIC-USD"])
    assert "MATIC-USD" in frames
    assert not frames["MATIC-USD"].empty


# --- routes ---------------------------------------------------------------------


@pytest.fixture(scope="module")
def client():
    from app.main import app

    return TestClient(app)


def test_crypto_summary_route_smoke(client, monkeypatch, cs):
    frames = {
        "BTC-USD": _mk_frame([100.0, 104.0]),
        "ETH-USD": _mk_frame([200.0, 198.0]),
        "SOL-USD": _mk_frame([50.0, 52.0]),
        "DOGE-USD": _mk_frame([0.1, 0.09]),
        "ADA-USD": _mk_frame([2.0, 2.0]),
    }
    _patch_frames(monkeypatch, cs, frames)
    r = client.get("/api/crypto/summary", params={"top": 5})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert len(body["coins"]) == 5
    assert body["coins"][0]["symbol"] == "BTC-USD"
    assert {"advancers", "decliners", "flat", "avg_change_24h",
            "btc_change_24h", "eth_change_24h", "btc_volume_share_pct",
            "top_gainers", "top_losers", "generated_at"} <= set(body["market"])
    json.dumps(body, allow_nan=False)


def test_crypto_summary_route_validation(client):
    # FastAPI validates the query bounds before the handler runs, so these
    # never touch data loading (no network).
    assert client.get("/api/crypto/summary", params={"top": 3}).status_code == 422
    assert client.get("/api/crypto/summary", params={"top": 51}).status_code == 422


def test_crypto_brief_in_agent_inventory(client):
    from app.modules.agent.router import ROUTE_INVENTORY

    assert ("POST", "/api/agent/crypto-brief") in ROUTE_INVENTORY
    # Included routers appear as nested wrappers on app.router.routes; check
    # the live module router (same approach as tests/test_agent_module.py).
    from app.main import _module_registry

    router = _module_registry.router("agent")
    methods_paths = set()
    for r in router.routes:
        for meth in (r.methods or set()) - {"HEAD", "OPTIONS"}:
            methods_paths.add((meth, r.path))
    assert ("POST", "/api/agent/crypto-brief") in methods_paths


# --- Daily Crypto Brief -----------------------------------------------------------


def test_crypto_brief_template_renders():
    from app.agent.morning import CRYPTO_BRIEF

    rendered = CRYPTO_BRIEF.format(
        today="2026-08-25",
        symbols="BTC-USD, ETH-USD",
        snapshot="- Breadth: 12 adv / 6 dec / 2 flat",
    )
    assert "2026-08-25" in rendered
    assert "BTC-USD, ETH-USD" in rendered
    assert "- Breadth: 12 adv / 6 dec / 2 flat" in rendered
    assert "## TRADE PLAN" in rendered
    assert "Evidence Trail" in rendered
    assert "{{" not in rendered  # escaped braces fully consumed by .format
    assert "web_search" in rendered and "market_sentiment" in rendered


def test_crypto_brief_endpoint_creates_session_without_run(tmp_path, monkeypatch, client, cs):
    import app.main as main_mod
    import app.agent.morning as morning_mod
    import app.agent.plan as plan_mod
    from app.agent.plan import PlanStore
    from app.agent.store import SessionStore

    sessions = SessionStore(root=tmp_path / "sessions")
    monkeypatch.setattr(main_mod, "agent_store", sessions)
    plans = PlanStore(root=tmp_path / "plans")
    monkeypatch.setattr(plan_mod, "plan_store", lambda: plans)
    monkeypatch.setattr(cs, "top_crypto_symbols", lambda n, refresh=False: list(FIVE_SYMS))
    monkeypatch.setattr(
        cs, "_load_frames",
        lambda symbols, cache=None: {s: _mk_frame([1.0, 1.01]) for s in symbols},
    )
    monkeypatch.setattr(morning_mod, "_crypto_summary_block",
                        lambda symbols=None, top_n=20: "- Breadth: 1 adv / 0 dec / 0 flat")
    monkeypatch.setattr(morning_mod, "enrich_snapshot",
                        lambda snapshot, symbols=None: snapshot)

    r = client.post("/api/agent/crypto-brief", json={"run": False})
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "crypto"
    assert body["title"] == "Daily Crypto Brief"
    assert body["symbols"] == FIVE_SYMS
    stored = sessions.get(body["id"])
    ctx = stored["brief"]["context"]
    assert "TOP-20 cryptocurrencies" in ctx
    assert "BTC-USD" in ctx
    assert "- Breadth: 1 adv / 0 dec / 0 flat" in ctx
    assert "## TRADE PLAN" in ctx


@pytest.mark.parametrize("kind", ["morning", "weekly", "portfolio_review", "crypto"])
def test_debate_brief_kinds_include_crypto(kind):
    from app.agent.runner import DEBATE_BRIEF_KINDS

    assert kind in DEBATE_BRIEF_KINDS
