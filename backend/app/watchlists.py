"""Persistent, named watchlists with AI trigger alerts (feature #9).

Watchlists live in SQLite like every other metadata store. A per-user JSON file was
the last shared mutable file in the app: one account could read or overwrite another's
lists, and two concurrent adds could lose one. The table is keyed by
``(owner_user, name)``, so two users may both have a list called "Tech".

The legacy ``data_cache/watchlists.json`` is imported once, on first use, under the
legacy (shared) bucket. Every public function still accepts ``path=`` for tests: an
explicit path selects a database beside it, so a test never touches real data.

``evaluate_triggers`` derives TradingView-style technical alerts from daily OHLCV for
each symbol and returns a JSON-safe list of ``{symbol, trigger, level, message}`` hits.

Trigger rules (all computed from daily OHLCV, no look-ahead):

    oversold    RSI(14) < 30                  -> "RSI oversold" buy alert
    overbought  RSI(14) > 70                  -> "RSI overbought"
    breakout    close > max(high[-20:-1])     -> "20-day high breakout"
    volume      volume > 2x 20-day avg vol    -> "volume spike"
    low52       close within 2% of 52-week low -> "near 52-week low"
    high52      close within 2% of 52-week high -> "near 52-week high"

Every returned value is JSON-safe.
"""

from __future__ import annotations

import json
import math
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import pandas as pd

from .core import db
from .engine.indicators import rsi as _rsi

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data_cache"
#: The pre-v22 store. Kept as the import source and as the env seam tests already use.
DEFAULT_WATCHLISTS_FILE = DEFAULT_DATA_DIR / "watchlists.json"
DEFAULT_WATCHLISTS_DB = DEFAULT_DATA_DIR / "watchlists.db"

# Tunable trigger thresholds (documented contract -- tweak freely).
RSI_OVERSOLD = 30.0
RSI_OVERBOUGHT = 70.0
VOLUME_SPIKE_MULT = 2.0
NEAR_52WK_PCT = 0.02  # within 2% of a 52-week extreme

LEGACY_OWNER = "legacy"
GLOBAL_OWNER = "global"

_lock = threading.RLock()
_ready_targets: set[str] = set()


def default_watchlists_path() -> Path:
    """The legacy JSON location (``AXIOM_WATCHLISTS_FILE`` overrides it)."""
    override = os.environ.get("AXIOM_WATCHLISTS_FILE")
    if override:
        return Path(override)
    return DEFAULT_WATCHLISTS_FILE


def default_watchlists_db() -> Path:
    """The SQLite location (``AXIOM_WATCHLISTS_DB`` overrides it)."""
    override = os.environ.get("AXIOM_WATCHLISTS_DB")
    if override:
        return Path(override)
    return DEFAULT_WATCHLISTS_DB


def _db_path(path: Path | str | None) -> Path:
    if path is None:
        return Path(default_watchlists_db())
    p = Path(path)
    return p if p.suffix == ".db" else p.with_suffix(".db")


def _norm_owner(value: str | None) -> str:
    text = str(value or "").strip().lower()
    return text or LEGACY_OWNER


def _visible(record: dict, owner: str | None) -> bool:
    """Mirror ``accounts.owner_visible`` for a watchlist record."""
    scope = str(owner or "").strip().lower()
    if scope in ("", "*", LEGACY_OWNER):
        return True
    bucket = _norm_owner(record.get("owner_user") or record.get("owner"))
    if scope == GLOBAL_OWNER:
        return bucket in (GLOBAL_OWNER, LEGACY_OWNER)
    return bucket in (scope, GLOBAL_OWNER, LEGACY_OWNER)


@contextmanager
def _open(path: Path | str | None = None) -> Iterator[Any]:
    target_path = _db_path(path)
    key = str(target_path)
    if key not in _ready_targets:
        with _lock:
            if key not in _ready_targets:
                with db.connect(target_path) as conn:
                    db.init_schema(conn)
                    _import_legacy(conn, path)
                _ready_targets.add(key)
    with db.connect(target_path) as conn:
        yield conn


def _import_legacy(conn: Any, path: Path | str | None = None) -> int:
    """Import the pre-v22 JSON file once (ledger-keyed)."""
    source = Path(path) if path is not None else default_watchlists_path()
    if not source.exists():
        return 0
    ledger_key = f"watchlists:{source}"
    if db.legacy_import_done(conn, ledger_key):
        return 0
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a corrupt file must not block boot
        raw = []
    records = raw if isinstance(raw, list) else []
    rows: list[dict[str, Any]] = []
    for index, record in enumerate(records):
        if not isinstance(record, dict) or not str(record.get("name") or "").strip():
            continue
        rows.append(
            {
                "owner_user": _norm_owner(record.get("owner_user") or record.get("owner")),
                "name": str(record.get("name")).strip(),
                "seq": index + 1,
                "color": str(record.get("color") or ""),
                "created_at": str(record.get("created_at") or ""),
                "symbols": json.dumps(_clean_symbols(record.get("symbols") or [])),
            }
        )
    written = db.insert_many(conn, "watchlists", rows)
    db.record_legacy_import(conn, ledger_key, written)
    return written


def _row_to_watch(row: Any) -> dict:
    try:
        symbols = json.loads(row["symbols"]) if row["symbols"] else []
    except (TypeError, ValueError):
        symbols = []
    if not isinstance(symbols, list):
        symbols = []
    return {
        "name": row["name"],
        "symbols": symbols,
        "color": row["color"],
        "created_at": row["created_at"],
        "owner_user": row["owner_user"],
    }


def _rows(conn: Any, owner: str | None = None) -> list[Any]:
    where = ""
    params: dict[str, Any] = {}
    if owner is not None:
        from .core.accounts import owner_where

        clause, extra = owner_where(owner, "owner_user")
        if clause:
            where = f" WHERE {clause}"
            params.update(extra)
    return conn.execute(
        f"SELECT * FROM watchlists{where} ORDER BY seq, name", params
    ).fetchall()


def _find(conn: Any, name: str, owner: str | None = None) -> Any:
    """The caller's own row for ``name``, else a shared/heritage one."""
    candidates = [row for row in _rows(conn, owner) if row["name"] == name]
    if not candidates:
        return None
    scope = str(owner or "").strip().lower()
    if scope not in ("", "*", LEGACY_OWNER, GLOBAL_OWNER):
        exact = next(
            (row for row in candidates if _norm_owner(row["owner_user"]) == scope), None
        )
        if exact is not None:
            return exact
    shared = next(
        (
            row
            for row in candidates
            if _norm_owner(row["owner_user"]) in (GLOBAL_OWNER, LEGACY_OWNER)
        ),
        None,
    )
    return shared or candidates[0]


def load_watchlists(path: Path | None = None, owner: str | None = None) -> list[dict]:
    """Watchlists visible to ``owner`` in insertion order; [] on failure."""
    try:
        with _open(path) as conn:
            return [_row_to_watch(row) for row in _rows(conn, owner)]
    except Exception:  # noqa: BLE001 - a board must not 500 on a store failure
        return []


def save_watchlists(watchlists: list[dict], path: Path | None = None) -> None:
    """Replace the whole store (compatibility helper; prefer the CRUD functions).

    This is deliberately unscoped: it exists for callers restoring a file, not for
    the request path. It holds the module lock so a concurrent add cannot interleave.
    """
    with _lock, _open(path) as conn:
        conn.execute("DELETE FROM watchlists")
        for index, record in enumerate(watchlists or []):
            if not isinstance(record, dict) or not str(record.get("name") or "").strip():
                continue
            conn.execute(
                "INSERT INTO watchlists "
                "(owner_user, name, seq, color, created_at, symbols) "
                "VALUES (:owner, :name, :seq, :color, :created, :symbols)",
                {
                    "owner": _norm_owner(record.get("owner_user") or record.get("owner")),
                    "name": str(record.get("name")).strip(),
                    "seq": index + 1,
                    "color": str(record.get("color") or ""),
                    "created": str(record.get("created_at") or ""),
                    "symbols": json.dumps(_clean_symbols(record.get("symbols") or [])),
                },
            )


def get_watchlist(name: str, path: Path | None = None, owner: str | None = None) -> dict | None:
    try:
        with _open(path) as conn:
            row = _find(conn, name, owner)
            return _row_to_watch(row) if row is not None else None
    except Exception:  # noqa: BLE001
        return None


def create_watchlist(
    name: str,
    symbols: list[str] | None = None,
    color: str | None = None,
    path: Path | None = None,
    owner: str | None = None,
) -> dict:
    """Create (or return the caller's existing) watchlist named ``name``."""
    with _lock, _open(path) as conn:
        existing = _find(conn, name, owner)
        if existing is not None:
            return _row_to_watch(existing)
        scope = str(owner or "").strip().lower()
        bucket = _norm_owner(scope) if scope not in ("", "*") else LEGACY_OWNER
        conn.execute(
            "INSERT INTO watchlists "
            "(owner_user, name, seq, color, created_at, symbols) VALUES "
            "(:owner, :name, (SELECT COALESCE(MAX(seq), 0) FROM watchlists) + 1, "
            ":color, :created, :symbols)",
            {
                "owner": bucket,
                "name": name,
                "color": color or _default_color(len(_rows(conn))),
                "created": datetime.now(timezone.utc).isoformat(),
                "symbols": json.dumps(_clean_symbols(symbols or [])),
            },
        )
        row = _find(conn, name, owner)
        return _row_to_watch(row)


def delete_watchlist(name: str, path: Path | None = None, owner: str | None = None) -> bool:
    with _lock, _open(path) as conn:
        target = _find(conn, name, owner)
        if target is None:
            return False
        cur = conn.execute(
            "DELETE FROM watchlists WHERE owner_user = :owner AND name = :name",
            {"owner": target["owner_user"], "name": target["name"]},
        )
        return cur.rowcount > 0


def rename_watchlist(
    name: str,
    new_name: str,
    path: Path | None = None,
    owner: str | None = None,
) -> dict | None:
    with _lock, _open(path) as conn:
        target = _find(conn, name, owner)
        if target is None:
            return None
        if new_name == name:
            return _row_to_watch(target)
        collision = conn.execute(
            "SELECT 1 FROM watchlists WHERE owner_user = :owner AND name = :name",
            {"owner": target["owner_user"], "name": new_name},
        ).fetchone()
        if collision is not None:
            return None
        conn.execute(
            "UPDATE watchlists SET name = :new WHERE owner_user = :owner AND name = :name",
            {"new": new_name, "owner": target["owner_user"], "name": target["name"]},
        )
        return _row_to_watch(_find(conn, new_name, owner))


def _update_symbols(
    name: str, sym: str, add: bool, path: Path | None, owner: str | None
) -> dict | None:
    with _lock, _open(path) as conn:
        target = _find(conn, name, owner)
        if target is None:
            return None
        try:
            symbols = json.loads(target["symbols"]) if target["symbols"] else []
        except (TypeError, ValueError):
            symbols = []
        symbol = _norm_symbol(sym)
        changed = False
        if add and symbol and symbol not in symbols:
            symbols.append(symbol)
            changed = True
        elif not add and symbol in symbols:
            symbols = [s for s in symbols if s != symbol]
            changed = True
        if changed:
            conn.execute(
                "UPDATE watchlists SET symbols = :symbols "
                "WHERE owner_user = :owner AND name = :name",
                {
                    "symbols": json.dumps(symbols),
                    "owner": target["owner_user"],
                    "name": target["name"],
                },
            )
        row = _find(conn, name, owner)
        return _row_to_watch(row) if row is not None else None


def add_symbol(
    name: str, sym: str, path: Path | None = None, owner: str | None = None
) -> dict | None:
    return _update_symbols(name, sym, True, path, owner)


def remove_symbol(
    name: str, sym: str, path: Path | None = None, owner: str | None = None
) -> dict | None:
    return _update_symbols(name, sym, False, path, owner)


def _norm_symbol(sym: str) -> str:
    return (sym or "").strip().upper()


def _clean_symbols(symbols: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for s in symbols:
        s = _norm_symbol(s)
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return out


def _default_color(index: int) -> str:
    palette = ["#22c55e", "#3b82f6", "#f59e0b", "#a855f7", "#ef4444", "#06b6d4"]
    return palette[index % len(palette)]


# ---------------------------------------------------------------------------
# Trigger evaluation
# ---------------------------------------------------------------------------


def _series(ohlcv: list[dict], long_key: str, short_key: str) -> list[float]:
    """Extract a numeric series from OHLCV dicts ({date,..} or {t,o,h,l,c,v})."""
    out: list[float] = []
    for row in ohlcv or []:
        if not isinstance(row, dict):
            continue
        v = row.get(long_key, row.get(short_key))
        if v is None:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(f):
            continue
        out.append(f)
    return out


def _mean(xs: list[float]) -> float | None:
    if not xs:
        return None
    return sum(xs) / len(xs)


def _last_non_nan(series: pd.Series) -> float | None:
    vals = series.dropna()
    if vals.empty:
        return None
    v = float(vals.iloc[-1])
    return v if math.isfinite(v) else None


def _round(v: float | None, n: int = 4) -> float | None:
    if v is None:
        return None
    return round(v, n)


def evaluate_triggers(
    symbols: list[str], market_data: dict[str, list[dict]]
) -> list[dict]:
    """Evaluate the trigger rules for every symbol in ``symbols``.

    ``market_data`` maps symbol -> OHLCV record list ({date,open,high,low,
    close,volume} or compact {t,o,h,l,c,v}). Returns a JSON-safe list of
    ``{symbol, trigger, level, message}`` hits. Symbols with insufficient
    data simply produce no hits.
    """
    hits: list[dict] = []
    for sym in symbols:
        rows = market_data.get(sym) if isinstance(market_data, dict) else None
        if not rows:
            continue
        try:
            hits.extend(_evaluate_symbol(sym, rows))
        except Exception:  # noqa: BLE001 -- one bad symbol must not break the board
            continue
    return hits


def _evaluate_symbol(symbol: str, rows: list[dict]) -> list[dict]:
    closes = _series(rows, "close", "c")
    highs = _series(rows, "high", "h")
    lows = _series(rows, "low", "l")
    volumes = _series(rows, "volume", "v")

    hits: list[dict] = []
    if not closes:
        return hits

    close = closes[-1]

    # ---- RSI(14) overbought / oversold ------------------------------
    rsi_val = None
    if len(closes) >= 15:
        s = pd.Series(closes)
        rsi_val = _last_non_nan(_rsi(s, 14))
    if rsi_val is not None:
        if rsi_val < RSI_OVERSOLD:
            hits.append(
                {
                    "symbol": symbol,
                    "trigger": "oversold",
                    "level": _round(rsi_val, 2),
                    "message": f"RSI {_round(rsi_val, 1)} < {RSI_OVERSOLD:.0f} — oversold (buy alert)",
                }
            )
        elif rsi_val > RSI_OVERBOUGHT:
            hits.append(
                {
                    "symbol": symbol,
                    "trigger": "overbought",
                    "level": _round(rsi_val, 2),
                    "message": f"RSI {_round(rsi_val, 1)} > {RSI_OVERBOUGHT:.0f} — overbought",
                }
            )

    # ---- 20-day high breakout (close above prior 20-day high) --------
    if len(highs) >= 21:
        prior_high = max(highs[-21:-1])
        if close > prior_high:
            hits.append(
                {
                    "symbol": symbol,
                    "trigger": "breakout",
                    "level": _round(close),
                    "message": f"Close {_round(close, 2)} broke above 20-day high {_round(prior_high, 2)}",
                }
            )

    # ---- volume spike (volume > 2x 20-day avg) ----------------------
    if len(volumes) >= 21:
        avg_vol = _mean(volumes[-21:-1])
        last_vol = volumes[-1]
        if avg_vol and avg_vol > 0 and last_vol > VOLUME_SPIKE_MULT * avg_vol:
            hits.append(
                {
                    "symbol": symbol,
                    "trigger": "volume",
                    "level": _round(last_vol / avg_vol, 2),
                    "message": f"Volume {last_vol:,.0f} is {last_vol / avg_vol:.1f}x the 20-day avg",
                }
            )

    # ---- near 52-week high / low ------------------------------------
    if len(lows) >= 252:
        wk_low = min(lows[-252:])
        if 0 < close <= wk_low * (1 + NEAR_52WK_PCT):
            hits.append(
                {
                    "symbol": symbol,
                    "trigger": "low52",
                    "level": _round((close / wk_low - 1.0) * 100.0, 2),
                    "message": f"Close {_round(close, 2)} within 2% of 52-week low {_round(wk_low, 2)}",
                }
            )
    if len(highs) >= 252:
        wk_high = max(highs[-252:])
        if close >= wk_high * (1 - NEAR_52WK_PCT):
            hits.append(
                {
                    "symbol": symbol,
                    "trigger": "high52",
                    "level": _round((close / wk_high - 1.0) * 100.0, 2),
                    "message": f"Close {_round(close, 2)} within 2% of 52-week high {_round(wk_high, 2)}",
                }
            )

    return hits
