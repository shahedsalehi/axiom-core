"""Smart-money / unusual-activity signals (feature #13).

Flags unusual activity for watchlist (or cached-universe) symbols — the kind of
institutional footprint a solo desk wants to see before the algos pile on
(inspired by Kavout Smart Money / FlowAlgo). Four signal families, all
computed from data the repo already owns:

    VOLUME_SPIKE   latest daily volume vs the symbol's OWN trailing N-day
                   mean (default 20) — ratio >= 3x (configurable) flags a
                   possible block-trade / accumulation footprint.
    DAY_MOVE       a big single-day move (|close vs prev close| >= 5%) backed
                   by volume confirmation (>= 2x trailing average volume).
    OPTIONS_FLOW   when options snapshot history exists (app/options/chains):
                   IV rank >= 80th percentile or an ATM IV spike vs the
                   symbol's own 50th percentile. No snapshot history ->
                   section skipped gracefully (never an error).
    NEWS_SIGNAL    reuses the existing news pipeline (app.earnings.recent_news
                   -> app.agent.news): >= 3 headlines in the last 3 days, or
                   strong sentiment (|score| >= 0.5), with the top headline.

REUSE (never duplicate):
  - symbols: app.watchlists.load_watchlists (union of watchlist symbols),
    falling back to the cached universe (app.data.local_cache.LocalCache).
  - price/volume data: the cached daily OHLCV parquet store — no network.
  - options: app.options.chains.iv_rank (persisted snapshot history only).
  - news: app.earnings.recent_news + app.agent.news.market_sentiment, plus the
    same keyless headline heuristic earnings uses when no provider is keyed.

Every function is resilient: missing sources degrade to empty sections or a
graceful empty report with a ``note`` — callers never get a 500. All returned
values are JSON-safe native types (see ``_json_safe``).
"""

from __future__ import annotations

import datetime as _dt
import logging
import math
from typing import Any

log = logging.getLogger("axiom.unusual")

# Tunable thresholds (documented contract -- tweak freely).
VOLUME_SPIKE_MULT = 3.0    # latest vol >= 3x trailing mean -> spike
VOLUME_WINDOW = 20         # trailing N-day mean used as the baseline
DAY_MOVE_PCT = 5.0         # |close vs prev close| >= 5%
DAY_MOVE_VOL_MULT = 2.0    # ... with latest volume >= 2x trailing mean
IV_RANK_HIGH = 0.80        # IV rank >= 80th percentile of own history
IV_SPIKE_MULT = 1.3        # ATM IV >= 1.3x its own 50th percentile
NEWS_MIN_HEADLINES = 3     # >= 3 headlines in the window -> flag
NEWS_MIN_SENTIMENT = 0.5   # ... or |sentiment score| >= 0.5
NEWS_WINDOW_DAYS = 3       # headline recency window
MAX_SYMBOLS = 30           # cap on the scanned universe (speed)
LOOKBACK_BARS = 252        # daily bars kept per symbol (plenty for 20d stats)

_MIN_DAYS = 1
_MAX_DAYS = 365


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat()


def _norm(sym: Any) -> str:
    return str(sym or "").strip().upper()


def _clamp_days(days: Any) -> int:
    try:
        d = int(days)
    except (TypeError, ValueError):
        d = 30
    return max(_MIN_DAYS, min(d, _MAX_DAYS))


def _json_safe(obj: Any) -> Any:
    """Recursively coerce a value tree to JSON-safe native types."""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, float):
        return obj if obj == obj and obj not in (float("inf"), float("-inf")) else None
    if isinstance(obj, (_dt.datetime, _dt.date)):
        return obj.isoformat()
    if obj is None or isinstance(obj, (str, int, bool)):
        return obj
    try:
        return str(obj)
    except Exception:  # noqa: BLE001
        return None


def _series(values) -> list[float]:
    """Finite, JSON-safe floats from a pandas Series / iterable."""
    out: list[float] = []
    for v in values:
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f == f and math.isfinite(f):
            out.append(f)
    return out


def _z_of(last: float, trailing: list[float]) -> float | None:
    """Population-ish z-score of ``last`` vs ``trailing`` (sample std)."""
    n = len(trailing)
    if n < 2:
        return None
    mean = sum(trailing) / n
    var = sum((v - mean) ** 2 for v in trailing) / (n - 1)
    if var <= 0:
        return None
    std = math.sqrt(var)
    if std <= 0:
        return None
    return (last - mean) / std


# ---------------------------------------------------------------------------
# Symbol + data resolution (never network)
# ---------------------------------------------------------------------------


def _candidate_symbols(symbols: list[str] | None = None, limit: int = MAX_SYMBOLS) -> list[str]:
    """Explicit list -> watchlist symbols -> cached universe (cap ~30).

    ``symbols`` wins when given. Otherwise the union of ALL persisted
    watchlists' symbols is used; if there are no watchlist symbols the top of
    the cached universe is scanned instead. Never raises.
    """
    if symbols is not None:
        out: list[str] = []
        seen: set[str] = set()
        for s in symbols:
            n = _norm(s)
            if n and n not in seen:
                seen.add(n)
                out.append(n)
        return out[: int(limit)]

    try:
        from .watchlists import load_watchlists

        syms: list[str] = []
        seen_wl: set[str] = set()
        for wl in load_watchlists() or []:
            for s in wl.get("symbols") or []:
                n = _norm(s)
                if n and n not in seen_wl:
                    seen_wl.add(n)
                    syms.append(n)
        if syms:
            return syms[: int(limit)]
    except Exception as exc:  # noqa: BLE001
        log.warning("unusual: watchlists unavailable: %s", exc)

    try:
        from .data.local_cache import LocalCache

        return LocalCache().cached_symbols()[: int(limit)]
    except Exception as exc:  # noqa: BLE001
        log.warning("unusual: cache unavailable: %s", exc)
    return []


def _load_ohlcv(symbol: str, days: int) -> Any | None:
    """Cached daily OHLCV for a symbol (last ~252 bars). Never raises."""
    try:
        from .data.local_cache import LocalCache

        df = LocalCache().load(symbol)
    except Exception:  # noqa: BLE001
        return None
    if df is None or df.empty:
        return None
    if not all(c in df.columns for c in ("Open", "High", "Low", "Close", "Volume")):
        return None
    n = max(int(days) * 2, LOOKBACK_BARS)
    return df.iloc[-n:]


# ---------------------------------------------------------------------------
# Signal detectors (pure functions of the loaded data)
# ---------------------------------------------------------------------------


def _volume_spike(volumes: list[float]) -> dict | None:
    """Latest volume vs the trailing ``VOLUME_WINDOW`` mean + z-score."""
    if not volumes:
        return None
    last_vol = volumes[-1]
    trailing = volumes[:-1][-VOLUME_WINDOW:]
    if not last_vol or len(trailing) < max(5, VOLUME_WINDOW // 2):
        return None
    avg_vol = sum(trailing) / len(trailing)
    if not avg_vol or avg_vol <= 0:
        return None
    ratio = last_vol / avg_vol
    if ratio < VOLUME_SPIKE_MULT:
        return None
    z = _z_of(last_vol, trailing)
    return {
        "ratio": round(ratio, 2),
        "z_score": round(z, 2) if z is not None else None,
        "avg_vol": int(round(avg_vol)),
        "last_vol": int(round(last_vol)),
        "window_days": VOLUME_WINDOW,
    }


def _day_move(closes: list[float], volumes: list[float]) -> dict | None:
    """|close vs prev close| >= ``DAY_MOVE_PCT`` with volume confirmation."""
    if len(closes) < 2 or len(volumes) < 2:
        return None
    prev, last = closes[-2], closes[-1]
    if not prev or not last:
        return None
    move_pct = (last / prev - 1.0) * 100.0
    if abs(move_pct) < DAY_MOVE_PCT:
        return None
    last_vol = volumes[-1]
    trailing = volumes[:-1][-VOLUME_WINDOW:]
    if not trailing:
        return None
    avg_vol = sum(trailing) / len(trailing)
    if not avg_vol or avg_vol <= 0 or last_vol < DAY_MOVE_VOL_MULT * avg_vol:
        return None
    return {
        "move_pct": round(move_pct, 2),
        "direction": "gain" if move_pct > 0 else "loss",
        "vol_ratio": round(last_vol / avg_vol, 2),
        "close": round(last, 4),
        "prev_close": round(prev, 4),
    }


def _options_flow(symbol: str) -> dict | None:
    """IV rank / IV spike from the symbol's OWN snapshot history (#58).

    Reads only the persisted snapshot store (never the live network). No
    history -> gracefully returns None (options section skipped).
    """
    try:
        from .options.chains import iv_rank

        r = iv_rank(symbol)
    except Exception as exc:  # noqa: BLE001
        log.debug("unusual: options unavailable for %s: %s", symbol, exc)
        return None
    if not isinstance(r, dict) or r.get("error"):
        return None
    try:
        rank = float(r["iv_rank"])
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(rank) or not 0.0 <= rank <= 1.0:
        return None
    iv_pctile = round(rank * 100.0, 1)
    spike = None
    try:
        cur = r.get("current_atm_iv")
        p50 = r.get("p50")
        if cur is not None and p50:
            spike = float(cur) / float(p50)
    except (TypeError, ValueError):
        spike = None
    if rank < IV_RANK_HIGH and (spike is None or spike < IV_SPIKE_MULT):
        return None
    if spike is not None and spike >= IV_SPIKE_MULT:
        note = f"ATM IV {spike:.2f}x its 50th-percentile — unusual IV spike"
    else:
        note = f"IV rank {iv_pctile:.0f} — rich options vs own history"
    return {
        "iv_rank": round(rank, 3),
        "iv_pctile": iv_pctile,
        "atm_iv": r.get("current_atm_iv"),
        "spike_vs_p50": round(spike, 2) if spike is not None else None,
        "note": note,
    }


# ---------------------------------------------------------------------------
# News signal (reuses the existing news pipeline)
# ---------------------------------------------------------------------------


def _has_sentiment_provider() -> bool:
    """True when a real news-sentiment provider key is configured (so we don't
    pay the keyless lexicon's extra news fetch on top of the headline scan)."""
    try:
        from .agent.config import AgentConfig

        cfg = AgentConfig()
        for name in ("alphavantage_api_key", "marketaux_api_key", "finnhub_api_key"):
            try:
                if getattr(cfg, name, lambda: "")():
                    return True
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        pass
    return False


def _published_date(value: Any) -> _dt.date | None:
    """Best-effort parse of a news item's date into a ``datetime.date``."""
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    for fmt in (
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%a, %d %b %Y %H:%M:%S %Z",
        "%a, %d %b %Y %H:%M:%S %z",
    ):
        try:
            return _dt.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    try:
        return _dt.datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def _headline_count(items: list[dict]) -> int:
    """Headlines published within the last ``NEWS_WINDOW_DAYS`` days.

    Falls back to the total count when none of the items carry a parseable
    date (some providers omit it) so the signal still fires on volume alone.
    """
    now = _dt.datetime.now(_dt.timezone.utc).date()
    cutoff = now - _dt.timedelta(days=NEWS_WINDOW_DAYS - 1)
    dated = 0
    parsed_any = False
    for it in items or []:
        d = _published_date(it.get("published_at"))
        if d is not None:
            parsed_any = True
            if cutoff <= d <= now:
                dated += 1
    return dated if parsed_any else len(items or [])


#: How many symbols to fetch news and sentiment for concurrently.
#:
#: Four, not twenty-eight. The first parallel attempt used 8 and immediately drew `429 Too Many
#: Requests` from both marketaux and finnhub, which is worse than being slow: a 429 is a failure
#: the caller caches, so throttled symbols silently report "no signal". The win here comes from
#: overlapping latency, not from maximum concurrency.
_SIGNAL_WORKERS = 4

#: Seconds to wait between submissions to the pool. A burst of 28 requests is what trips a
#: per-minute cap; spacing them a little keeps the burst under it while still overlapping.
_PREFETCH_STAGGER_SECONDS = 0.05


def _prime_sentiment(target: list[str]) -> None:
    """Fill `_SENTIMENT_CACHE` with ONE batched provider call for the whole scan.

    Never raises: a provider outage degrades to the keyless headline heuristic, which is what
    `_sentiment` falls back to anyway. Cleared first so a previous scan's scores cannot leak into
    this one.
    """
    _SENTIMENT_CACHE.clear()
    if not target:
        return
    if not _has_sentiment_provider():
        return
    try:
        from .agent.news import market_sentiment

        res = market_sentiment(list(target)) or {}
        for sym, entry in (res.get("symbols") or {}).items():
            raw = (entry or {}).get("score")
            if raw is None:
                continue
            try:
                score = float(raw)
            except (TypeError, ValueError):
                continue
            label = (entry or {}).get("label") or (
                "bullish" if score >= 0.25 else ("bearish" if score <= -0.25 else "neutral")
            )
            _SENTIMENT_CACHE[sym] = (score, label)
    except Exception as exc:  # noqa: BLE001 - a provider outage degrades to the heuristic
        log.debug("unusual: batched sentiment unavailable: %s", exc)


def _prefetch_network_signals(target: list[str]) -> dict[str, dict]:
    """Fetch the news and sentiment signals for every symbol concurrently.

    These are the only network-bound parts of `_signal_for_symbol` -- everything else is
    arithmetic over frames already in the local cache. Fetching them up front turns 131 serial
    requests into a handful of overlapping rounds, and the sequential loop below is left
    completely untouched, so every downstream branch and return shape is unchanged.

    Keyed by symbol, so nothing depends on completion order and the response cannot reshuffle
    between refreshes. Any symbol that fails is simply absent, which the callers already treat as
    "no signal". Degrades to sequential if the pool cannot be built, because this sits behind an
    endpoint that must never 500.
    """
    out: dict[str, dict] = {}
    if not target:
        return out

    # A fresh scan must not read the previous scan's headlines.
    reset_news_cache()
    _prime_sentiment(target)

    def work(sym: str) -> tuple[str, dict]:
        try:
            # Prime the news cache and build the signal in one pass; the sequential loop below
            # then reads the cache rather than re-fetching.
            return sym, {"news": _news_signal(sym)}
        except Exception as exc:  # noqa: BLE001 - one symbol must not lose the scan
            log.debug("unusual: news prefetch failed for %s: %s", sym, exc)
            return sym, {}

    if len(target) == 1:
        sym, val = work(target[0])
        out[sym] = val
        return out

    try:
        import time as _time
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=min(_SIGNAL_WORKERS, len(target))) as pool:
            futures = []
            for sym in target:
                futures.append(pool.submit(work, sym))
                # Staggered submission: a single burst of 28 requests is what trips a
                # per-minute cap. Spacing them keeps the burst under it while still
                # overlapping several requests.
                if _PREFETCH_STAGGER_SECONDS:
                    _time.sleep(_PREFETCH_STAGGER_SECONDS)
            for fut in futures:
                try:
                    sym, val = fut.result()
                    out[sym] = val
                except Exception as exc:  # noqa: BLE001 - one symbol must not lose the scan
                    log.debug("unusual: prefetch item failed: %s", exc)
    except Exception as exc:  # noqa: BLE001
        log.warning("unusual: prefetch pool unavailable, falling back to sequential: %s", exc)
        for sym in target:
            key, val = work(sym)
            out[key] = val
    return out


#: Sentiment scores for the CURRENT scan, keyed by symbol. Primed once by
#: `_prefetch_network_signals` with a single batched provider call, because `market_sentiment`
#: accepts a list and joins the symbols into one query. Calling it per symbol issued ~30x the
#: requests and dominated the endpoint's latency.
_SENTIMENT_CACHE: dict[str, tuple[float | None, str]] = {}


def _sentiment(symbol: str, headlines: list[str]) -> tuple[float | None, str]:
    """Provider-grade sentiment when a key is configured, else the same keyless
    headline heuristic earnings.py uses. Never raises, never invents numbers.

    Consults the batched cache first: `market_sentiment` takes a LIST, so the scan primes every
    symbol in one query instead of thirty.
    """
    cached = _SENTIMENT_CACHE.get(symbol)
    if cached is not None:
        return cached
    if _has_sentiment_provider():
        try:
            from .agent.news import market_sentiment

            res = market_sentiment([symbol]) or {}
            entry = (res.get("symbols") or {}).get(symbol) or {}
            raw = entry.get("score")
            if raw is not None:
                try:
                    score = float(raw)
                except (TypeError, ValueError):
                    score = None
                if score is not None:
                    label = entry.get("label") or (
                        "bullish" if score >= 0.25 else ("bearish" if score <= -0.25 else "neutral")
                    )
                    return score, label
        except Exception as exc:  # noqa: BLE001
            log.debug("unusual: sentiment provider failed for %s: %s", symbol, exc)
    try:
        from .earnings import _heuristic_sentiment

        label, score = _heuristic_sentiment(headlines[:10])
        return score, label
    except Exception:  # noqa: BLE001
        return None, "neutral"


#: Per-symbol recent-news results, with the time they were fetched. See `_recent_news_cached`.
_NEWS_CACHE: dict[str, tuple[float, list]] = {}

#: How long a cached news fetch stays valid. Seconds -- this only needs to span one scan, so
#: the value is small on purpose: a stale headline in a signal would be a correctness bug, not
#: merely a stale number.
_NEWS_CACHE_TTL = 120.0


def reset_news_cache() -> None:
    """Forget cached news fetches.

    Needed because the cache is module-level and therefore outlives a call: a test (or any code)
    that monkeypatches `earnings.recent_news` would silently be ignored while a cache entry is
    live. `_prefetch_network_signals` clears it at the start of every scan for the same reason --
    a previous scan's headlines must not leak into this one.
    """
    _NEWS_CACHE.clear()


def _recent_news_cached(symbol: str, limit: int = 15) -> list:
    """`earnings.recent_news` with a short TTL cache, so one scan fetches each symbol once.

    Never raises and never invents: a failure is cached as an empty list so the loop does not
    retry a broken provider thirty times in a row.
    """
    import time as _time

    now = _time.time()
    hit = _NEWS_CACHE.get(symbol)
    if hit is not None and (now - hit[0]) < _NEWS_CACHE_TTL:
        return hit[1]
    try:
        from .earnings import recent_news as _recent_news

        items = _recent_news(symbol, limit=limit) or []
    except Exception as exc:  # noqa: BLE001
        log.debug("unusual: news unavailable for %s: %s", symbol, exc)
        items = []
    _NEWS_CACHE[symbol] = (now, items)
    return items


def _news_signal(symbol: str) -> dict | None:
    """News-spike / strong-sentiment flag from the existing news pipeline."""
    # Cached: the scan's prefetch already fetched this symbol. Without the cache the provider
    # was called twice per symbol, which is most of the endpoint's latency.
    items = _recent_news_cached(symbol, limit=15)
    if not items:
        return None
    headlines = [it.get("title") for it in items if it.get("title")][:10]
    if not headlines:
        return None
    count = _headline_count(items)
    score, label = _sentiment(symbol, headlines)
    if count < NEWS_MIN_HEADLINES and (score is None or abs(score) < NEWS_MIN_SENTIMENT):
        return None
    return {
        "count": int(count),
        "sentiment": label,
        "score": score,
        "top_headline": headlines[0],
        "window_days": NEWS_WINDOW_DAYS,
    }


# ---------------------------------------------------------------------------
# Aggregation: score + top reason + the report
# ---------------------------------------------------------------------------


def _score(signal: dict) -> int:
    """Deterministic 0-100 heuristic: more/bigger signals score higher."""
    score = 0
    vs = signal.get("volume_spike")
    if vs:
        ratio = float(vs.get("ratio") or VOLUME_SPIKE_MULT)
        score += int(min(50, 30 + (ratio - VOLUME_SPIKE_MULT) * 5.0))
    dm = signal.get("day_move")
    if dm:
        score += int(min(30, 15 + abs(float(dm.get("move_pct") or 0))))
    of = signal.get("options_flow")
    if of:
        pct = float(of.get("iv_pctile") or 0)
        score += 20 if pct >= 90 else (15 if pct >= 80 else 10)
        if of.get("spike_vs_p50") is not None and float(of["spike_vs_p50"]) >= IV_SPIKE_MULT:
            score += 5
    nw = signal.get("news")
    if nw:
        cnt = int(nw.get("count") or 0)
        score += 15 if cnt >= 5 else (10 if cnt >= NEWS_MIN_HEADLINES else 5)
        if nw.get("score") is not None and abs(float(nw["score"])) >= NEWS_MIN_SENTIMENT:
            score += 5
    return min(100, int(round(score)))


def _top_reason(signal: dict) -> str:
    """Human one-liner for the strongest detected signal."""
    vs = signal.get("volume_spike")
    if vs:
        z = vs.get("z_score")
        return f"Volume {vs['ratio']}x {VOLUME_WINDOW}-day avg (z={'n/a' if z is None else z})"
    dm = signal.get("day_move")
    if dm:
        return f"{dm['move_pct']:+.1f}% move on {dm['vol_ratio']}x volume"
    of = signal.get("options_flow")
    if of:
        return of.get("note") or f"IV rank {of.get('iv_pctile')} "
    nw = signal.get("news")
    if nw:
        return (
            f"{nw['count']} headlines in {nw['window_days']}d "
            f"(sentiment {nw.get('sentiment', 'neutral')})"
        )
    return "Unusual activity"


def _signal_for_symbol(symbol: str, df, news: dict | None = None) -> dict | None:
    """Compute every signal family for one symbol; None when nothing flags.

    ``news`` may be supplied by the caller. `_news_signal` is the only network call in this
    function and it costs ~0.35s per symbol, so `unusual_activity` prefetches them concurrently
    and passes the result in. ``None`` means "not prefetched, fetch it now", so every existing
    caller keeps working unchanged.
    """
    closes = _series(df["Close"])
    volumes = _series(df["Volume"])
    if len(closes) < 2 or not volumes:
        return None
    volume_spike = _volume_spike(volumes)
    day_move = _day_move(closes, volumes)
    options_flow = _options_flow(symbol)
    if news is None:
        news = _news_signal(symbol)
    if not (volume_spike or day_move or options_flow or news):
        return None
    signal: dict = {
        "symbol": symbol,
        "volume_spike": volume_spike,
        "day_move": day_move,
        "options_flow": options_flow,
        "news": news,
    }
    signal["score"] = _score(signal)
    signal["top_reason"] = _top_reason(signal)
    return signal


def unusual_activity(
    days: int = 30,
    paper: bool | None = None,
    symbols: list[str] | None = None,
    _ohlcv: dict[str, Any] | None = None,
) -> dict:
    """Scan watchlist / cached-universe symbols for unusual activity.

    ``days``    report window (1..365, default 30).
    ``paper``   accepted for endpoint symmetry (not used by this scanner).
    ``symbols`` explicit symbol list; None -> watchlist symbols -> cached
                universe (capped at ``MAX_SYMBOLS``).
    ``_ohlcv``  private injection point for tests: symbol -> DataFrame with
                Open/High/Low/Close/Volume columns. When None the cached
                daily store is used (never the network).

    Returns ``{generated_at, window_days, signals: [{symbol, volume_spike,
    day_move, options_flow, news, score, top_reason}], summary, note}``. Empty
    or degraded sources yield ``{signals: [], note: "No data"}`` — never a 500.
    """
    days = _clamp_days(days)
    target = _candidate_symbols(symbols)
    # The network-bound signals, fetched concurrently. Tests inject `_ohlcv`; they get no
    # prefetch, because injected data means the test is exercising the pure detectors.
    news_cache = {} if _ohlcv is not None else _prefetch_network_signals(target)
    if not target:
        return {
            "generated_at": _now_iso(),
            "window_days": days,
            "signals": [],
            "summary": "No unusual signals",
            "note": "No data",
        }

    signals: list[dict] = []
    for sym in target:
        try:
            if _ohlcv is not None:
                df = (_ohlcv or {}).get(sym)  # injected data only (tests)
            else:
                df = _load_ohlcv(sym, days)
            if df is None or len(df) < 2:
                continue
            sig = _signal_for_symbol(sym, df, news=(news_cache.get(sym) or {}).get("news"))
            if sig:
                signals.append(sig)
        except Exception as exc:  # noqa: BLE001 -- one symbol must not break the scan
            log.debug("unusual: %s scan failed: %s", sym, exc)
            continue

    signals.sort(key=lambda s: s["score"], reverse=True)
    if not signals:
        return {
            "generated_at": _now_iso(),
            "window_days": days,
            "signals": [],
            "summary": "No unusual activity in the window",
            "note": "No signals exceeded the configured thresholds.",
        }
    return {
        "generated_at": _now_iso(),
        "window_days": days,
        "signals": _json_safe(signals),
        "summary": f"{len(signals)} unusual signals",
        "note": "",
    }