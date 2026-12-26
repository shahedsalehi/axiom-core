"""Read-only DuckDB analytics over the local parquet bar cache.

Architectural rule: **DuckDB is for analytics only — it is never part of the
transactional/write path.** Every write in this app goes through SQLite
(``app/core/db.py``); this module only ever opens an in-memory DuckDB
connection and runs ``SELECT`` queries against ``read_parquet(...)`` over the
bar cache owned by ``app/data/local_cache.py``. It never creates or opens a
database file, never ``ATTACH``es, and never runs ``COPY ... TO``,
``CREATE TABLE`` or any other DDL/DML, so no call here writes a byte to disk.

Every public helper is read-only and never raises on empty data: a missing
cache directory or an empty cache yields ``[]`` / an empty DataFrame. Results
are JSON-safe (native ``int``/``float``/``str``/``None`` — no numpy or pandas
scalars, no NaN/Inf), per the JSON-safety rule in AGENTS.md. Symbol values are
always passed as bound parameters, never interpolated into SQL.
"""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

log = logging.getLogger("axiom.core.analytics_db")

# Same directory as app/data/local_cache.DEFAULT_CACHE_DIR. Re-derived rather
# than imported so this analytics module has no import side effects.
DEFAULT_CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "data_cache" / "raw"

OHLCV_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]

# Cache filenames are "<12-hex-md5>_<SYMBOL>.parquet" (see local_cache._file).
_HASH_CHARS = 12
_NAME_RE = re.compile(rf"^[0-9a-fA-F]{{{_HASH_CHARS}}}_(.+)$")

# `filename` is the pseudo-column read_parquet exposes for every matched file,
# and the symbol follows the hash, so SQL can filter/group by symbol without
# enumerating files in Python and without interpolating any caller value.
_STEM = "parse_filename(filename, true)"
_SYMBOL = f"substr({_STEM}, {_HASH_CHARS + 2})"
_IS_CACHE_FILE = f"regexp_matches({_STEM}, '^[0-9a-fA-F]{{{_HASH_CHARS}}}_')"


class AnalyticsUnavailable(RuntimeError):
    """Raised by the query helpers when the optional ``duckdb`` package is missing."""


def available() -> bool:
    """True when the ``duckdb`` package can be imported. Never raises."""
    try:
        _duckdb()
    except Exception:  # noqa: BLE001 — a probe must never raise
        return False
    return True


def _duckdb() -> Any:
    try:
        import duckdb
    except Exception as exc:  # noqa: BLE001 — any import failure means unavailable
        raise AnalyticsUnavailable(
            f"duckdb is not installed ({exc}); run `pip install duckdb` to use the "
            "read-only SQL analytics module."
        ) from exc
    return duckdb


def symbol_from_path(path: str | Path) -> str:
    """Extract ``<SYMBOL>`` from a ``<12-hex-hash>_<SYMBOL>.parquet`` cache path.

    Returns ``""`` when the name does not follow the cache convention. The
    ``.parquet`` suffix is optional so a bare stem works too.
    """
    name = Path(path).name
    if name.lower().endswith(".parquet"):
        name = name[: -len(".parquet")]
    match = _NAME_RE.match(name)
    return match.group(1) if match else ""


def bars_overview(root: Path | str | None = None) -> list[dict]:
    """Per-symbol bar counts and date span from the parquet cache.

    One dict per cached symbol, with keys ``symbol``, ``bars``, ``first_date``,
    ``last_date`` and ``avg_volume``, sorted by symbol. Dates are
    ``YYYY-MM-DD`` strings (``None`` when a file has no valid dates); numbers
    are native ``int``/``float``. Returns ``[]`` for a missing/empty cache.
    """
    root_dir = _root(root)
    if not _parquet_files(root_dir):
        return []

    def _sql(source: str) -> str:
        return (
            f"SELECT {_SYMBOL} AS symbol, "
            "count(*) AS bars, "
            "strftime(min(CAST(\"date\" AS DATE)), '%Y-%m-%d') AS first_date, "
            "strftime(max(CAST(\"date\" AS DATE)), '%Y-%m-%d') AS last_date, "
            "avg(\"Volume\") AS avg_volume "
            f"FROM read_parquet({source}) "
            f"WHERE {_IS_CACHE_FILE} "
            "GROUP BY 1 ORDER BY 1"
        )

    try:
        with _connect() as con:
            try:
                frame = con.execute(_sql(_glob_literal(root_dir))).fetchdf()
            except Exception as exc:  # noqa: BLE001 — one bad file must not empty all
                log.warning("bars_overview hit an unreadable parquet file (%s); retrying per file", exc)
                source = _readable_list_literal(con, root_dir)
                if source == "[]":
                    return []
                frame = con.execute(_sql(source)).fetchdf()
    except AnalyticsUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 — unreadable cache is not a crash
        log.warning("bars_overview query failed over %s: %s", root_dir, exc)
        return []

    rows: list[dict] = []
    for record in frame.to_dict("records"):
        rows.append(
            {
                "symbol": str(record["symbol"]),
                "bars": int(record["bars"]),
                "first_date": _date_str(record["first_date"]),
                "last_date": _date_str(record["last_date"]),
                "avg_volume": _f(record["avg_volume"]),
            }
        )
    rows.sort(key=lambda row: row["symbol"])
    return rows


def read_bars(
    symbol: str | None = None,
    start: str | date | None = None,
    end: str | date | None = None,
    root: Path | str | None = None,
) -> pd.DataFrame:
    """OHLCV bars read with DuckDB, indexed by a sorted ``date`` DatetimeIndex.

    ``symbol=None`` reads every cached symbol and keeps a ``symbol`` column;
    ``start``/``end`` are optional inclusive ``YYYY-MM-DD`` bounds. A missing
    cache, an unknown symbol or an empty date window all yield an empty, but
    correctly-typed, DataFrame rather than an exception.
    """
    root_dir = _root(root)
    all_symbols = symbol is None
    if not _parquet_files(root_dir):
        return _empty_bars(all_symbols)

    start_s = _date_param(start, "start")
    end_s = _date_param(end, "end")

    params: list[Any] = []
    where = [_IS_CACHE_FILE]
    if symbol is not None:
        where.append(f"{_SYMBOL} = ?")  # bound parameter: symbols cannot alter the SQL
        params.append(str(symbol))
    if start_s is not None:
        where.append('CAST("date" AS DATE) >= CAST(? AS DATE)')
        params.append(start_s)
    if end_s is not None:
        where.append('CAST("date" AS DATE) <= CAST(? AS DATE)')
        params.append(end_s)

    def _run(con: Any, source: str) -> tuple[pd.DataFrame, list[str]] | None:
        columns = _columns(con, source)
        wanted = [col for col in OHLCV_COLUMNS if col in columns]
        if "date" not in columns or not wanted:
            log.warning("Parquet cache at %s has no usable date/OHLCV columns", root_dir)
            return None
        select = ([f"{_SYMBOL} AS symbol"] if all_symbols else []) + [f'"{col}"' for col in wanted]
        order = '"date"' + (", symbol" if all_symbols else "")
        sql = (
            f'SELECT "date" AS "date", {", ".join(select)} '
            f"FROM read_parquet({source}) WHERE {' AND '.join(where)} ORDER BY {order}"
        )
        return con.execute(sql, params).fetchdf(), wanted

    try:
        with _connect() as con:
            result = None
            try:
                result = _run(con, _glob_literal(root_dir))
            except Exception as exc:  # noqa: BLE001 — one bad file must not hide the rest
                log.warning("read_bars hit an unreadable parquet file (%s); retrying per file", exc)
                source = _readable_list_literal(con, root_dir)
                result = _run(con, source) if source != "[]" else None
            if result is None:
                return _empty_bars(all_symbols)
            frame, wanted = result
    except AnalyticsUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 — unreadable cache is not a crash
        log.warning("read_bars query failed over %s: %s", root_dir, exc)
        return _empty_bars(all_symbols)

    return _finish_bars(frame, all_symbols, wanted)


# ----------------------------------------------------------------------
# internals
# ----------------------------------------------------------------------


def _root(root: Path | str | None) -> Path:
    return DEFAULT_CACHE_DIR if root is None else Path(root)


def _parquet_files(root_dir: Path) -> list[Path]:
    """Cache files under ``root_dir``; an unreadable/missing dir is just empty."""
    try:
        if not root_dir.is_dir():
            return []
        return sorted(path for path in root_dir.glob("*.parquet") if path.is_file())
    except OSError:
        log.warning("Could not list the parquet cache at %s", root_dir)
        return []


def _glob_literal(root_dir: Path) -> str:
    """A quoted SQL literal for ``<root>/*.parquet`` (forward slashes, escaped)."""
    text = str(root_dir / "*.parquet").replace("\\", "/").replace("'", "''")
    return f"'{text}'"


def _file_literal(path: Path) -> str:
    text = str(path).replace("\\", "/").replace("'", "''")
    return f"'{text}'"


def _readable_list_literal(con: Any, root_dir: Path) -> str:
    """A DuckDB list literal of only the parquet files this build can read.

    ``read_parquet('<dir>/*.parquet')`` is one glob: a single truncated file
    failed the whole query and every symbol looked uncached. Derived analytics
    are rebuildable, so skipping an unreadable file is the correct degradation.
    """
    good: list[str] = []
    for path in _parquet_files(root_dir):
        try:
            con.execute(f"SELECT 1 FROM read_parquet({_file_literal(path)}) LIMIT 1").fetchone()
        except Exception as exc:  # noqa: BLE001
            log.warning("Skipping unreadable parquet cache file %s: %s", path.name, exc)
            continue
        good.append(_file_literal(path))
    return "[" + ", ".join(good) + "]"


@contextmanager
def _connect() -> Iterator[Any]:
    """In-memory, analytics-only DuckDB session; nothing is written to disk."""
    con = _duckdb().connect(":memory:")
    try:
        try:
            con.execute("SET temp_directory = ''")  # never spill blocks to a file
        except Exception as exc:  # noqa: BLE001 — hardening only
            log.warning("Could not disable the DuckDB temp directory: %s", exc)
        yield con
    finally:
        con.close()


def _columns(con: Any, source: str) -> set[str]:
    rows = con.execute(f"DESCRIBE SELECT * FROM read_parquet({source})").fetchall()
    return {str(row[0]) for row in rows}


def _empty_bars(all_symbols: bool, columns: list[str] | None = None) -> pd.DataFrame:
    """Empty, correctly-typed bars frame (float64 OHLCV, DatetimeIndex named date)."""
    data: dict[str, Any] = {}
    if all_symbols:
        data["symbol"] = pd.Series(dtype="object")
    for col in OHLCV_COLUMNS if columns is None else columns:
        data[col] = pd.Series(dtype="float64")
    return pd.DataFrame(data, index=pd.DatetimeIndex([], name="date"))


def _finish_bars(frame: pd.DataFrame, all_symbols: bool, columns: list[str]) -> pd.DataFrame:
    if frame is None or frame.empty:
        return _empty_bars(all_symbols, columns)
    frame = frame.copy()
    frame["date"] = pd.to_datetime(frame["date"])
    frame = frame.set_index("date").sort_index()
    if frame.index.tz is not None:
        frame.index = frame.index.tz_localize(None)
    frame.index.name = "date"
    for col in columns:
        frame[col] = pd.to_numeric(frame[col], errors="coerce").astype("float64")
    order = (["symbol"] if all_symbols else []) + columns
    return frame[[col for col in order if col in frame.columns]]


def _date_param(value: str | date | None, name: str) -> str | None:
    if value is None:
        return None
    try:
        stamp = pd.Timestamp(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a YYYY-MM-DD date, got {value!r}") from exc
    if pd.isna(stamp):
        raise ValueError(f"{name} must be a YYYY-MM-DD date, got {value!r}")
    return stamp.strftime("%Y-%m-%d")


def _date_str(value: Any) -> str | None:
    """JSON-safe ``YYYY-MM-DD`` string, or ``None`` when there is no valid date."""
    if value is None:
        return None
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return value.strftime("%Y-%m-%d")
    text = str(value).strip()
    if not text or text.lower() in {"nat", "none", "null", "nan"}:
        return None
    return text[:10]


def _f(value: Any) -> float:
    """Native float; NaN/Inf/None/unparseable all collapse to 0.0 (JSON safety)."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0
