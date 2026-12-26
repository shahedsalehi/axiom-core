"""Local parquet-backed OHLCV cache keyed by symbol.

We fetch from Yahoo once, normalize, and persist a compressed .parquet
per symbol under data_cache/raw so the full historical dataset exists locally.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
from datetime import date
from pathlib import Path

import pandas as pd

from ..core.io_utils import atomic_write_text

log = logging.getLogger("axiom.data")

#: Cross-instance lock for the meta file. Every ``LocalCache()`` call builds its
#: own in-memory copy, so a per-instance lock let two writers clobber each other.
_META_LOCK = threading.Lock()

DEFAULT_CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "data_cache" / "raw"
DEFAULT_INTRADAY_DIR = Path(__file__).resolve().parent.parent.parent / "data_cache" / "intraday"

OHLCV_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]


def _safe_symbol(symbol: str) -> str:
    return symbol.replace("^", "P").replace(" ", "_")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write bytes through a same-directory temp file + ``os.replace``.

    A killed process mid-write left a truncated .parquet, and because the
    analytics catalog reads ``*.parquet`` in one glob, ONE bad file made the
    whole cache look empty.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


class LocalCache:
    """Parquet-backed daily OHLCV store keyed by symbol."""

    def __init__(self, root: Path = DEFAULT_CACHE_DIR, intraday_root: Path | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.intraday_root = Path(intraday_root or os.environ.get("AXIOM_INTRADAY_CACHE_DIR") or DEFAULT_INTRADAY_DIR)
        self.intraday_root.mkdir(parents=True, exist_ok=True)
        self._meta: dict[str, dict] | None = None
        self._meta_mtime = 0
        self._meta_lock = threading.Lock()

    def _file(self, symbol: str) -> Path:
        safe = hashlib.md5(symbol.strip().encode()).hexdigest()[:12]
        return self.root / f"{safe}_{_safe_symbol(symbol)}.parquet"

    # ------------------------------------------------------------------
    # Per-symbol freshness metadata (sidecar JSON, atomic writes)
    # ------------------------------------------------------------------

    def _meta_path(self) -> Path:
        return self.root / "_meta.json"

    def _load_meta(self) -> dict:
        p = self._meta_path()
        try:
            mtime = p.stat().st_mtime_ns if p.exists() else 0
        except OSError:
            mtime = 0
        if self._meta is None or mtime != self._meta_mtime:
            meta: dict[str, dict] = {}
            if p.exists():
                try:
                    raw = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        meta = raw
                except Exception:  # noqa: BLE001 — corrupt meta must not break the cache
                    log.warning("Could not read cache meta at %s; starting fresh", p)
            self._meta = meta
            self._meta_mtime = mtime
        return self._meta

    def _read_meta_file(self) -> dict:
        """Read the meta file from disk (never the instance cache)."""
        p = self._meta_path()
        if not p.exists():
            return {}
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            return raw if isinstance(raw, dict) else {}
        except Exception:  # noqa: BLE001 — corrupt meta must not break the cache
            log.warning("Could not read cache meta at %s; starting fresh", p)
            return {}

    def _write_meta(self, meta: dict) -> None:
        # Atomic + uniquely-named temp: the old fixed ``.json.tmp`` was shared by
        # every writer, so two instances could interleave and tear the file.
        atomic_write_text(self._meta_path(), json.dumps(meta, ensure_ascii=False, default=str))
        self._meta = meta

    def _quarantine(self, path: Path) -> None:
        """Move an unreadable cache file aside so it cannot fail every future read.

        The bar cache is derived data, so the correct degradation is "no data, fetch
        it again" — not a 500 on every page that touches the symbol. The suffix also
        keeps the file out of ``*.parquet`` globs (``cached_symbols`` and the DuckDB
        catalog), so a quarantined symbol does not look cached to either reader.
        """
        target = path.with_name(path.name + ".corrupt")
        try:
            if target.exists():
                target.unlink()
            path.replace(target)
        except OSError as exc:  # noqa: BLE001 — a failed rename must not turn a read into a crash
            log.warning("Could not quarantine the unreadable cache file %s: %s", path, exc)

    def _forget_meta(self, symbol: str) -> None:
        """Drop a symbol's freshness metadata (its bars are gone, so it is not fresh).

        Without this, ``last_bar_date`` reads the stale ``last_bar`` from meta and the
        refresh policy concludes the cache is current, so the quarantined symbol would
        404 until the cooldown expired instead of being re-fetched on the next ask.
        """
        key = symbol.strip().upper()
        with _META_LOCK:
            meta = self._read_meta_file()
            if meta.pop(key, None) is not None:
                self._write_meta(meta)

    def set_meta(self, symbol: str, **fields) -> None:
        """Record per-symbol fetch metadata (last_fetch, source, last_bar…)."""
        with _META_LOCK:
            # Merge against disk, not this instance's possibly-stale snapshot.
            meta = self._read_meta_file()
            entry = meta.setdefault(symbol.strip().upper(), {})
            for k, v in fields.items():
                if v is not None:
                    entry[k] = v
            self._write_meta(meta)

    def get_meta(self, symbol: str) -> dict:
        with self._meta_lock:
            return dict(self._load_meta().get(symbol.strip().upper(), {}))

    def all_meta(self) -> dict:
        with self._meta_lock:
            return {k: dict(v) for k, v in self._load_meta().items()}

    def last_fetch(self, symbol: str) -> float | None:
        """Epoch seconds of the last successful fetch, or None."""
        m = self.get_meta(symbol)
        lf = m.get("last_fetch")
        if lf is None:
            return None
        try:
            return float(lf)
        except (TypeError, ValueError):
            return None

    def last_bar_date(self, symbol: str) -> date | None:
        """Date of the newest cached bar (meta first, then the frame itself)."""
        m = self.get_meta(symbol)
        lb = m.get("last_bar")
        if lb is not None:
            try:
                return pd.to_datetime(str(lb)).date()
            except (TypeError, ValueError):
                pass
        df = self.load(symbol)
        if df is None or df.empty:
            return None
        return df.index.max().date()

    def describe_daily_window(self, symbol: str, bars: pd.DataFrame, start: str, end: str) -> dict:
        """Describe the nonempty frame actually used, without inferring an exchange calendar."""
        sessions = bars.index
        warnings = []
        meta = self.get_meta(symbol)
        fallback = meta.get("last_stale_serve")
        fetched = meta.get("last_fetch")
        if isinstance(fallback, (int, float)) and (
            not isinstance(fetched, (int, float)) or fallback > fetched
        ):
            warnings.append(f"{symbol}: the last refresh fell back to cached daily prices.")
        gaps = sessions[1:] - sessions[:-1]
        if len(gaps):
            position = gaps.argmax()
            days = gaps[position].days
            if days > 7:
                before, after = sessions[position:position + 2]
                warnings.append(
                    f"{symbol}: {days} calendar days separate {before.date()} and {after.date()}. "
                    "Check the expected market sessions for this window."
                )
        return {
            "symbol": symbol,
            "requested_start": start,
            "requested_end": end,
            "first_session": str(sessions[0].date()),
            "last_session": str(sessions[-1].date()),
            "bars": len(sessions),
            "warnings": warnings,
        }

    def path_for(self, symbol: str) -> Path:
        return self._file(symbol)

    def exists(self, symbol: str) -> bool:
        return self._file(symbol).exists()

    def save(self, symbol: str, df: pd.DataFrame) -> None:
        if df is None or df.empty:
            return
        frame = df.copy()
        if not isinstance(frame.index, pd.DatetimeIndex):
            frame.index = pd.to_datetime(frame.index)
        if frame.index.tz is not None:
            frame.index = frame.index.tz_localize(None)
        frame.index = frame.index.normalize()
        frame.index.name = "date"
        self.root.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(self._file(symbol), frame.to_parquet())
        # Keep bar-span metadata fresh even when a caller only calls save().
        self.set_meta(
            symbol,
            last_bar=str(frame.index.max().date()),
            bar_span={
                "start": str(frame.index.min().date()),
                "end": str(frame.index.max().date()),
                "rows": int(len(frame)),
            },
        )

    def load(
        self,
        symbol: str,
        start: str | date | None = None,
        end: str | date | None = None,
        adjusted: bool = True,
    ) -> pd.DataFrame | None:
        path = self._file(symbol)
        if not path.exists():
            return None
        try:
            df = pd.read_parquet(path)
        except Exception as exc:  # noqa: BLE001 — a corrupt file is a cache miss, not a crash
            # Atomic writes stop US from producing a truncated parquet, but they cannot
            # repair one written by an older version, a killed pyarrow, or a bad disk.
            # The unguarded read raised out of `get_data`, the screener and the agent's
            # bar loader, so one bad file made that symbol fail every request with a 500.
            log.warning(
                "Unreadable bar cache for %s (%s: %s); quarantining %s",
                symbol, type(exc).__name__, exc, path.name,
            )
            self._quarantine(path)
            self._forget_meta(symbol)
            return None
        if "Close" not in getattr(df, "columns", ()):
            # A file that parses but has none of our columns is not a bar cache file.
            log.warning("Ignoring %s: no Close column (%s)", path.name, list(df.columns)[:8])
            self._quarantine(path)
            self._forget_meta(symbol)
            return None
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index)
        if df.index.tz is not None:
            df.index = df.index.tz_localize(None)
        df = df.sort_index()
        if not adjusted:
            # Feature #10: swap in the raw (unadjusted) OHLC columns when the
            # user asks for raw prices; fall back to adjusted if not cached.
            raw_cols = ["OpenRaw", "HighRaw", "LowRaw", "CloseRaw"]
            if all(c in df.columns for c in raw_cols):
                df = df.copy()
                for base, raw in zip(OHLCV_COLUMNS[:4], raw_cols):
                    # Prefer the raw price, but a row whose raw fetch failed must
                    # keep the adjusted price rather than become 0.00. This is what
                    # made recent bars read 0.00 after a narrow refresh.
                    df[base] = df[raw].combine_first(df[base])
                df = df.drop(columns=raw_cols, errors="ignore")
        if start is not None:
            df = df[df.index >= pd.to_datetime(start)]
        if end is not None:
            df = df[df.index <= pd.to_datetime(end)]
        return df

    def cached_symbols(self) -> list[str]:
        # ``_safe_symbol`` maps '^' -> 'P', so the inverse is ambiguous: decoding
        # by first character turned PLTR into ^LTR. The meta file stores the real
        # symbol, so use its hash-keyed mapping and only fall back to the lossy
        # decode for a file that predates meta.
        known = {self._file(sym).name: sym for sym in self._load_meta()}
        out: list[str] = []
        for path in self.root.glob("*.parquet"):
            sym = known.get(path.name)
            if sym is None and "_" in path.stem:
                sym = path.stem.split("_", 1)[1]
                sym = sym.replace("P", "^", 1) if sym.startswith("P") else sym
            if sym:
                out.append(sym)
        return sorted(out)

    def cached_dates(self, symbol: str) -> dict | None:
        df = self.load(symbol)
        if df is None or df.empty:
            return None
        return {
            "start": str(df.index.min().date()),
            "end": str(df.index.max().date()),
            "rows": int(len(df)),
        }

    def clean(self, symbol: str) -> bool:
        path = self._file(symbol)
        removed = False
        if path.exists():
            path.unlink()
            removed = True
        with self._meta_lock:
            meta = self._load_meta()
            if symbol.strip().upper() in meta:
                meta.pop(symbol.strip().upper(), None)
                self._write_meta(meta)
                removed = True
        return removed

    def intraday_file(self, symbol: str, interval: str) -> Path:
        safe = hashlib.md5(symbol.strip().encode()).hexdigest()[:12]
        return self.intraday_root / f"{safe}_{_safe_symbol(symbol)}_{interval}.parquet"

    def intraday_exists(self, symbol: str, interval: str) -> bool:
        return self.intraday_file(symbol, interval).exists()

    def save_intraday(
        self, symbol: str, interval: str, df: pd.DataFrame, retention_days: int = 60
    ) -> None:
        """Persist intraday bars with a rolling retention window (feature #59).

        Older rows than ``retention_days`` are pruned on save so the store
        stays bounded (Yahoo itself only returns ~7d of 1m bars anyway); the
        point is day-over-day accumulation + replay, not infinite history.
        """
        if df is None or df.empty:
            return
        frame = df.copy()
        if not isinstance(frame.index, pd.DatetimeIndex):
            frame.index = pd.to_datetime(frame.index)
        if frame.index.tz is not None:
            frame.index = frame.index.tz_localize(None)
        frame.index = pd.DatetimeIndex(frame.index)
        frame.index.name = "ts"
        self.intraday_root.mkdir(parents=True, exist_ok=True)
        path = self.intraday_file(symbol, interval)
        if path.exists():
            try:
                existing = pd.read_parquet(path)
                frame = pd.concat([existing, frame])
            except Exception:  # noqa: BLE001
                pass
        frame = frame[~frame.index.duplicated(keep="last")].sort_index()
        if retention_days > 0 and len(frame):
            cutoff = frame.index.max() - pd.Timedelta(days=int(retention_days))
            frame = frame[frame.index >= cutoff]
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(path, frame.to_parquet())

    def load_intraday(
        self,
        symbol: str,
        interval: str,
        start=None,
        end=None,
        max_rows: int | None = None,
    ) -> pd.DataFrame | None:
        path = self.intraday_file(symbol, interval)
        if not path.exists():
            return None
        df = pd.read_parquet(path)
        if not isinstance(df.index, pd.DatetimeIndex):
            df.index = pd.to_datetime(df.index)
        if df.index.tz is not None:
            df.index = df.index.tz_localize(None)
        df = df.sort_index()
        if start is not None:
            df = df[df.index >= pd.to_datetime(start)]
        if end is not None:
            df = df[df.index <= pd.to_datetime(end)]
        if max_rows is not None and len(df) > max_rows:
            df = df.iloc[-int(max_rows):]
        return df

    def intraday_cached_dates(self, symbol: str, interval: str) -> dict | None:
        df = self.load_intraday(symbol, interval)
        if df is None or df.empty:
            return None
        return {
            "start": str(df.index.min()),
            "end": str(df.index.max()),
            "rows": int(len(df)),
        }

    def quality_report(self, symbol: str) -> dict:
        """Data gap / quality report for one symbol (feature #11).

        Computes coverage span, missing/NULL cells per column, trading-day
        coverage (weekday rows expected vs actual), and the k longest
        mid-week gaps (>3 weekdays without a row). All pure analysis on the
        cached frame — no network calls.
        """
        df = self.load(symbol)
        if df is None or df.empty:
            return {
                "symbol": symbol,
                "cached": False,
                "error": "not cached",
                "prior_checks": _prior_checks(symbol, None),
            }

        total = int(len(df))
        start = str(df.index.min().date())
        end = str(df.index.max().date())
        span_days = (df.index.max() - df.index.min()).days or 1

        nulls: dict[str, int] = {}
        for col in OHLCV_COLUMNS:
            n = int(df[col].isna().sum())
            if n:
                nulls[col] = n

        # Trading-day coverage: weekday count in calendar span vs rows
        cal = pd.bdate_range(df.index.min(), df.index.max())
        weekday_rows = int(df.index.to_series().apply(lambda d: d.weekday() < 5).sum())
        coverage_pct = round(100.0 * (weekday_rows / len(cal)) if len(cal) else 0.0, 2)

        # Longest mid-week gaps between consecutive cached sessions
        prev_dates = df.index.to_series().shift(1)
        gap_days = (df.index.to_series() - prev_dates).dt.days
        gap_mask = gap_days > 4  # >3 business days missing
        top_gaps = sorted(
            (
                {"date": d.strftime("%Y-%m-%d"), "days": int(dd)}
                for d, dd in zip(df.index[gap_mask], gap_days[gap_mask])
            ),
            key=lambda g: g["days"],
            reverse=True,
        )[:5]

        zero_vol = int((df["Volume"] == 0).sum())
        last = df.iloc[-1]
        resample = df["Close"].resample("30D").count()
        this_month = str(df.index.max().date())[:7]
        thin_months = [
            str(d.date())[:7] for d, cnt in resample.items()
            if cnt < 10 and str(d.date())[:7] != this_month
        ][:6]

        return {
            "symbol": symbol,
            "cached": True,
            "rows": total,
            "start": start,
            "end": end,
            "calendar_span_days": span_days,
            "nulls": nulls,
            "coverage_pct": coverage_pct,
            "zero_volume_rows": zero_vol,
            "longest_gaps": top_gaps,
            "thin_months": thin_months,
            "last_price": _f(last.get("Close")),
            "prior_checks": _prior_checks(symbol, df),
        }


def _prior_checks(symbol: str, df: pd.DataFrame) -> dict:
    """Series-prior sanity block for quality_report (P0-4).

    Warnings only, never failures: any error (priors file missing, odd
    frames) degrades to ``{"enabled", "warnings": []}`` so the report itself
    always answers. Gated by ``AXIOM_PRIORS_ENABLED`` (default off).
    """
    try:
        from .series_priors import prior_warnings_for, priors_enabled

        enabled = bool(priors_enabled())
        warnings = list(prior_warnings_for(symbol, df)) if enabled else []
        return {"enabled": enabled, "warnings": warnings}
    except Exception:  # noqa: BLE001 - advisory block must never fail the report
        return {"enabled": False, "warnings": []}


def normalize_ohlcv(df: pd.DataFrame) -> pd.DataFrame:
    """Return a standard daily OHLCV dataframe from a yfinance-style frame."""
    if df is None or df.empty:
        return pd.DataFrame()

    df = df.copy()
    if isinstance(df.columns, pd.MultiIndex):
        levels = df.columns.get_level_values(0)
        if levels.isin(OHLCV_COLUMNS).any():
            flat = df.droplevel(level=1, axis=1) if df.columns.nlevels == 2 else df
        else:
            flat = df.droplevel(level=0, axis=1)
        cols = [c for c in flat.columns if c in OHLCV_COLUMNS]
        flat = flat[cols]
    else:
        flat = df

    for col in OHLCV_COLUMNS:
        if col not in flat.columns:
            flat[col] = float("nan")
    flat = flat[OHLCV_COLUMNS].copy()

    if not isinstance(flat.index, pd.DatetimeIndex):
        flat.index = pd.to_datetime(flat.index)
    if flat.index.tz is not None:
        flat.index = flat.index.tz_localize(None)
    flat.index = pd.DatetimeIndex(flat.index).normalize()

    for col in OHLCV_COLUMNS:
        flat[col] = pd.to_numeric(flat[col], errors="coerce")

    flat = flat[~flat.index.duplicated(keep="first")].sort_index()
    flat = flat[(flat["Close"].notna()) | (flat["Open"].notna())]
    flat["Volume"] = flat["Volume"].fillna(0.0)
    return flat


def to_records(df: pd.DataFrame, limit: int | None = None) -> list[dict]:
    """Convert an OHLCV dataframe to a compact JSON-able list of dicts."""
    if df is None or df.empty:
        return []
    frame = df.copy()
    if not isinstance(frame.index, pd.DatetimeIndex):
        frame.index = pd.to_datetime(frame.index)
    if limit is not None and len(frame) > limit:
        frame = frame.iloc[-limit:]
    out = []
    for ts, row in frame.iterrows():
        out.append(
            {
                "t": ts.strftime("%Y-%m-%d"),
                "o": _f(row.get("Open")),
                "h": _f(row.get("High")),
                "l": _f(row.get("Low")),
                "c": _f(row.get("Close")),
                "v": _f(row.get("Volume")),
            }
        )
    return out


def to_intraday_records(df: pd.DataFrame, limit: int | None = None) -> list[dict]:
    """Same compact records as `to_records` but preserve intraday timestamps."""
    if df is None or df.empty:
        return []
    frame = df.copy()
    if not isinstance(frame.index, pd.DatetimeIndex):
        frame.index = pd.to_datetime(frame.index)
    if limit is not None and len(frame) > limit:
        frame = frame.iloc[-limit:]
    out = []
    for ts, row in frame.iterrows():
        out.append(
            {
                "t": ts.strftime("%Y-%m-%d %H:%M"),
                "o": _f(row.get("Open")),
                "h": _f(row.get("High")),
                "l": _f(row.get("Low")),
                "c": _f(row.get("Close")),
                "v": _f(row.get("Volume")),
            }
        )
    return out


def _f(x) -> float:
    try:
        v = float(x)
        return v if (v == v) else 0.0  # NaN -> 0
    except (TypeError, ValueError):
        return 0.0
