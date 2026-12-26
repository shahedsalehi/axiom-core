"""FRED macro series + Fear & Greed gauge (W6-C).

Public FRED CSV endpoint (no key):
  https://fred.stlouisfed.org/graph/fredgraph.csv?id=<ID>&cosd=YYYY-MM-DD

CNN Fear & Greed:
  https://production.dataviz.cnn.io/index/fearandgreed/graphdata

Both are cached under backend/data_cache/macro/ and never raise.
"""

from __future__ import annotations

import csv
import json
import logging
import math
import os
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import http_client

from ..core.io_utils import atomic_write_json, atomic_write_text

log = logging.getLogger("axiom.data.fred")

# ---------------------------------------------------------------------------
# FRED series catalogue
# ---------------------------------------------------------------------------
# PCEPILFE (core PCE) is monthly; include it — if Yahoo/FRED is unavailable the
# per-series try/except in macro_snapshot() will emit an {"error": ...} entry
# instead of failing the whole snapshot.
SERIES: dict[str, dict[str, Any]] = {
    "CPIAUCSL": {"label": "CPI", "yoy": True, "unit": "index"},
    "FEDFUNDS": {"label": "Fed Funds Rate", "yoy": False, "unit": "percent"},
    "DGS10": {"label": "10Y Treasury Yield", "yoy": False, "unit": "percent"},
    "DGS2": {"label": "2Y Treasury Yield", "yoy": False, "unit": "percent"},
    "UNRATE": {"label": "Unemployment Rate", "yoy": False, "unit": "percent"},
    "PCEPILFE": {"label": "Core PCE", "yoy": True, "unit": "index"},
    "BAMLH0A0HYM2": {"label": "US High Yield OAS", "yoy": False, "unit": "percent"},
    "BAMLC0A0CM": {"label": "US Investment Grade OAS", "yoy": False, "unit": "percent"},
    "UMCSENT": {"label": "UMich Consumer Sentiment", "yoy": False, "unit": "index"},
    "FYFSGDA188S": {"label": "US Federal Surplus/Deficit % GDP", "yoy": False, "unit": "percent"},
}

CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "data_cache" / "macro"
CACHE_TTL_FRED = 6 * 3600  # macro data updates daily at worst
CACHE_TTL_FG = 1 * 3600  # sentiment updates intraday


def _fred_cache_path(series_id: str) -> Path:
    return CACHE_DIR / f"fred_{series_id}.csv"


def _fg_cache_path() -> Path:
    return CACHE_DIR / "fear_greed.json"


def _is_fresh(path: Path, ttl: float) -> bool:
    try:
        return path.exists() and (time.time() - path.stat().st_mtime) < ttl
    except Exception:
        return False


# ---------------------------------------------------------------------------
# CSV parsing
# ---------------------------------------------------------------------------

def _parse_fred_csv(text: str, observations: int = 24) -> list[dict]:
    """Parse FRED CSV text into [{date, value}].

    FRED CSV shape is:
      DATE,VALUE
      1947-01-01,21.48
      ...
    Missing values are "." — skipped but ordering preserved.
    Returns at most the last `observations` valid rows.
    """
    rows: list[dict] = []
    try:
        reader = csv.DictReader(text.splitlines())
        # FRED header is DATE,VALUE (case-sensitive); be tolerant
        for raw in reader:
            # normalize keys
            d = raw.get("DATE") or raw.get("date") or raw.get("Date") or ""
            v_raw = raw.get("VALUE") or raw.get("value") or raw.get("Value") or ""
            d = str(d).strip()
            v_raw = str(v_raw).strip()
            if not d:
                continue
            if v_raw == "" or v_raw == ".":
                continue
            try:
                v = float(v_raw)
            except ValueError:
                continue
            # JSON-safe: filter NaN/Inf
            if v != v or v in (float("inf"), float("-inf")):
                continue
            rows.append({"date": d, "value": v})
    except Exception:
        return []
    # keep chronological order, slice tail
    if observations and len(rows) > observations:
        rows = rows[-observations:]
    return rows


# ---------------------------------------------------------------------------
# Public: fetch_fred_series
# ---------------------------------------------------------------------------

def fetch_fred_vintage(series_id: str, as_of: str, observations: int = 12) -> dict:
    """Return observations as of a completed vintage date, with day-level precision."""
    from .market_hours import EASTERN

    vintage = date.fromisoformat(as_of).isoformat()
    if vintage >= datetime.now(EASTERN).date().isoformat():
        raise ValueError("Choose a completed vintage date. ALFRED has day-level precision.")
    series_id = series_id.strip().upper()
    if series_id not in SERIES:
        raise ValueError("Choose a series from the Axiom FRED catalogue.")
    metadata = {"series_id": series_id, "as_of": vintage, "source": "ALFRED",
                "unit": SERIES[series_id]["unit"], "source_url": f"https://alfred.stlouisfed.org/series?seid={series_id}"}
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        return {**metadata, "ok": False, "error": "FRED_API_KEY is unavailable.", "observations": []}
    try:
        response = http_client.get(
            "https://api.stlouisfed.org/fred/series/observations",
            params={"series_id": series_id, "realtime_start": vintage, "realtime_end": vintage,
                    "observation_end": vintage, "api_key": key, "file_type": "json",
                    "sort_order": "desc", "limit": max(1, min(60, int(observations)))},
            timeout=15,
        )
        if response.status_code != 200:
            raise ValueError("Vintage request failed")
        rows = []
        for row in response.json()["observations"]:
            if row["value"] == ".":
                continue
            day = date.fromisoformat(row["date"]).isoformat()
            value = float(row["value"])
            if day <= vintage and row["realtime_start"] <= vintage <= row["realtime_end"] and math.isfinite(value):
                rows.append({"date": day, "value": value})
    except Exception:  # noqa: BLE001
        return {**metadata, "ok": False, "error": "ALFRED vintage is unavailable.", "observations": []}
    return {**metadata, "ok": bool(rows), "observations": sorted(rows, key=lambda row: row["date"])}


def fetch_fred_series(series_id: str, observations: int = 24) -> list[dict]:
    """Fetch a single FRED series as [{date, value}].

    - GET https://fred.stlouisfed.org/graph/fredgraph.csv?id=<ID>&cosd=...
    - Cache raw CSV to data_cache/macro/fred_<id>.csv; serve from cache if <6h old.
    - try/except → [] on any failure. Never raises.
    """
    cache_path = _fred_cache_path(series_id)
    # 1) fresh cache hit
    if _is_fresh(cache_path, CACHE_TTL_FRED):
        try:
            txt = cache_path.read_text(encoding="utf-8")
            parsed = _parse_fred_csv(txt, observations)
            if parsed:
                return parsed
        except Exception as exc:  # noqa: BLE001
            log.debug("FRED cache parse failed for %s: %s", series_id, exc)

    # 2) fetch live
    try:
        # Build a reasonable start date so we get ~observations rows.
        # Monthly series: ~30 days per observation; daily series: ~1 day per
        # observation. observations*45 + 90 days guarantees enough rows for
        # either frequency without requesting 40 years of CSV.
        days = observations * 45 + 90
        start = (date.today() - timedelta(days=days)).isoformat()
        url = "https://fred.stlouisfed.org/graph/fredgraph.csv"
        resp = http_client.get(
            url,
            params={"id": series_id, "cosd": start},
            timeout=15,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        resp.raise_for_status()
        text = resp.text
        # cache raw CSV
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            atomic_write_text(cache_path, text)
        except Exception as exc:  # noqa: BLE001
            log.debug("FRED cache write failed for %s: %s", series_id, exc)
        return _parse_fred_csv(text, observations)
    except Exception as exc:  # noqa: BLE001
        log.debug("FRED fetch failed for %s: %s", series_id, exc)
        # 3) stale cache fallback
        try:
            if cache_path.exists():
                txt = cache_path.read_text(encoding="utf-8")
                parsed = _parse_fred_csv(txt, observations)
                if parsed:
                    return parsed
        except Exception:
            pass
        return []


# ---------------------------------------------------------------------------
# Public: macro_snapshot
# ---------------------------------------------------------------------------

def _compute_yoy(rows: list[dict]) -> float | None:
    """YoY % for monthly series: (latest / value_12m_ago -1)*100.

    rows are chronological; for monthly data, 12 observations ≈ 12 months.
    If fewer than 13 rows, return None.
    """
    if len(rows) < 13:
        return None
    try:
        latest = rows[-1]["value"]
        ago = rows[-13]["value"]  # 12 months prior (13th from end includes latest)
        # More precise: look for same month 1 year ago by index offset 12.
        # Using -13 because list is 0-indexed and includes latest at -1.
        # For 24 monthly rows, rows[-13] is 12 months before latest.
        if ago and ago != 0:
            return round((latest / ago - 1.0) * 100, 2)
    except Exception:
        pass
    return None


def macro_snapshot() -> dict[str, Any]:
    """Snapshot for every series in SERIES.

    Returns {series_id: {id, label, latest, prev, change, change_pct, yoy?, ...}}
    Never raises — per-series try/except, missing → {"error": str} entry.
    """
    out: dict[str, Any] = {}
    for sid, meta in SERIES.items():
        try:
            # Request enough rows for YoY when needed
            obs = 24 if not meta.get("yoy") else 24
            rows = fetch_fred_series(sid, observations=obs)
            if not rows:
                out[sid] = {"id": sid, "label": meta.get("label", sid), "error": "no data"}
                continue
            latest = rows[-1]
            prev = rows[-2] if len(rows) >= 2 else None
            entry: dict[str, Any] = {
                "id": sid,
                "label": meta.get("label", sid),
                "latest": latest["value"],
                "latest_date": latest["date"],
            }
            if prev is not None:
                entry["prev"] = prev["value"]
                entry["prev_date"] = prev["date"]
                try:
                    entry["change"] = round(latest["value"] - prev["value"], 4)
                    if prev["value"] not in (0, None):
                        entry["change_pct"] = round((latest["value"] / prev["value"] - 1.0) * 100, 2)
                except Exception:
                    pass
            else:
                entry["prev"] = None
            # YoY for CPI / Core PCE (monthly index series)
            if meta.get("yoy"):
                yoy = _compute_yoy(rows)
                if yoy is not None:
                    entry["yoy"] = yoy
                    entry["yoy_label"] = "YoY %"
            # keep a tiny history for debugging (last 3)
            entry["observations"] = len(rows)
            out[sid] = entry
        except Exception as exc:  # noqa: BLE001
            out[sid] = {"id": sid, "label": meta.get("label", sid), "error": str(exc)}
    # optional as_of for the whole snapshot
    try:
        out["_as_of"] = datetime.now().strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    return out


# ---------------------------------------------------------------------------
# Fear & Greed
# ---------------------------------------------------------------------------

_FG_URL = "https://production.dataviz.cnn.io/index/fearandgreed/graphdata"


def _fg_label(score: float) -> str:
    if score <= 25:
        return "Extreme Fear"
    if score <= 45:
        return "Fear"
    if score <= 55:
        return "Neutral"
    if score <= 75:
        return "Greed"
    return "Extreme Greed"


def fear_greed() -> dict[str, Any]:
    """Fetch CNN Fear & Greed gauge.

    Returns {value: 0-100, label: ..., as_of: ...} or {"error": str}.
    Cached 1h in data_cache/macro/fear_greed.json. Never raises.
    """
    cache_path = _fg_cache_path()
    # 1) fresh cache hit
    if _is_fresh(cache_path, CACHE_TTL_FG):
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and cached:
                return cached
        except Exception:
            pass

    # 2) fetch live
    try:
        resp = http_client.get(
            _FG_URL,
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"},
        )
        # CNN returns 418 when it detects a bot; treat as graceful error
        if resp.status_code != 200:
            raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()

        # Parse flexible shapes:
        # - {"fear_and_greed": {"score": 54, "rating": "neutral", "timestamp": ...}}
        # - {"score": 54}
        # - {"fear_and_greed_historical": {"data": [{"x": ts, "y": score}, ...]}}
        score: float | None = None
        as_of: str | None = None
        raw_label: str | None = None

        if isinstance(data, dict):
            fg = data.get("fear_and_greed")
            if isinstance(fg, dict):
                score = fg.get("score", fg.get("value", fg.get("y")))
                raw_label = fg.get("rating") or fg.get("label")
                # timestamp is often ms since epoch or iso string
                ts = fg.get("timestamp") or fg.get("date") or fg.get("as_of")
                if ts is not None:
                    as_of = str(ts)
            if score is None and "score" in data:
                score = data.get("score")
            if score is None and "value" in data:
                score = data.get("value")
            # historical fallback
            if score is None:
                hist = data.get("fear_and_greed_historical")
                if isinstance(hist, dict):
                    pts = hist.get("data") or hist.get("historical_data") or []
                    if isinstance(pts, list) and pts:
                        last = pts[-1]
                        if isinstance(last, dict):
                            score = last.get("y", last.get("score", last.get("value")))
                            as_of = str(last.get("x", last.get("timestamp", as_of or "")))
                        elif isinstance(last, (list, tuple)) and len(last) >= 2:
                            score = last[1]

        if score is None:
            raise RuntimeError(f"Unrecognized Fear & Greed payload keys: {list(data.keys())[:8]}")

        try:
            score_f = float(score)
        except Exception as exc:
            raise RuntimeError(f"Invalid score {score!r}: {exc}") from exc

        # clamp 0-100
        score_f = max(0.0, min(100.0, score_f))
        label = raw_label.title() if isinstance(raw_label, str) and raw_label else _fg_label(score_f)
        # normalize label to spec's 5 buckets if raw label is close
        # keep raw title-cased but ensure it matches one of the 5 when possible
        if as_of is None:
            as_of = datetime.now().strftime("%Y-%m-%d %H:%M")

        result: dict[str, Any] = {
            "value": round(score_f, 2),
            "score": round(score_f, 2),
            "label": label,
            "as_of": str(as_of),
        }
        # cache
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            atomic_write_json(cache_path, result)
        except Exception:
            pass
        return result

    except Exception as exc:  # noqa: BLE001
        log.debug("Fear & Greed fetch failed: %s", exc)
        # stale cache fallback
        try:
            if cache_path.exists():
                cached = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(cached, dict) and cached.get("value") is not None:
                    return cached
        except Exception:
            pass
        return {"error": str(exc)}
