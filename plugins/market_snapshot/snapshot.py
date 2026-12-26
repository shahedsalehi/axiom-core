"""MarketSnapshotPlugin: market journal + on-demand quote snapshots (task W5-C).

A "data provider / dashboard widget" dogfood plugin for the axiom.ext
marketplace. Two halves:

    - **Journal**: auto-subscribed ``@hook`` handlers append one JSON line per
      ``brief.completed`` / ``trade.recorded`` event to ``journal.jsonl`` under
      the plugin's data dir, trimmed to ``config.max_journal`` lines (newest
      kept). All file I/O is wrapped so a disk error can never break the bus.
    - **Snapshot**: the ``snapshot.capture`` command fetches current quotes for
      configured symbols through the app's own data layer, read-only.

Config (via the loader's ctx factory): ``symbols`` (list of tickers),
``max_journal`` (int, default 500).
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.ext.sdk import Plugin, PluginContext, command, hook

JOURNAL_FILE = "journal.jsonl"
DEFAULT_MAX_JOURNAL = 500
DEFAULT_LIMIT = 50


class MarketSnapshotPlugin(Plugin):
    slug = "market_snapshot"
    version = "1.0.0"
    description = "Market journal + on-demand quote snapshots for configured symbols"
    permissions = ["data.read"]
    tier = "optional"

    def __init__(self) -> None:
        self.ctx: PluginContext | None = None

    def setup(self, ctx: PluginContext) -> None:
        self.ctx = ctx
        ctx.config.setdefault("symbols", [])
        ctx.config.setdefault("max_journal", DEFAULT_MAX_JOURNAL)
        ctx.log.info(
            "market_snapshot ready: journaling brief.completed/trade.recorded "
            "(max_journal=%d), %d symbol(s) configured",
            self._max_journal(),
            len(self._symbols()),
        )

    def teardown(self) -> None:
        self.ctx = None

    # --- config helpers ------------------------------------------------------

    def _symbols(self) -> list[str]:
        raw = self.ctx.config.get("symbols") if self.ctx else []
        return _norm_symbols(raw)

    def _max_journal(self) -> int:
        raw = self.ctx.config.get("max_journal") if self.ctx else None
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            return DEFAULT_MAX_JOURNAL

    # --- journal -------------------------------------------------------------

    def _journal_path(self) -> Path:
        assert self.ctx is not None
        return self.ctx.ensure_data_dir() / JOURNAL_FILE

    def _append_event(self, event_type: str, payload: dict) -> None:
        """Append one JSON line and trim to max_journal; never raises."""
        if self.ctx is None:
            return
        try:
            path = self._journal_path()
            record = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "event": event_type,
                "payload": payload,
            }
            lines: list[str] = []
            if path.exists():
                lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            lines.append(json.dumps(record, ensure_ascii=False, default=str))
            keep = lines[-self._max_journal() :]
            path.write_text("\n".join(keep) + "\n", encoding="utf-8")
        except Exception:  # noqa: BLE001 - a disk error must not break the hook
            if self.ctx:
                self.ctx.log.exception("journal append failed for '%s'", event_type)

    def _read_journal(self) -> tuple[list[dict], int]:
        """Parse journal.jsonl newest-first; returns ``(entries, skipped_bad)``."""
        entries: list[dict] = []
        skipped = 0
        try:
            path = self._journal_path()
            if not path.exists():
                return entries, skipped
            for line in reversed(path.read_text(encoding="utf-8").splitlines()):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    parsed = json.loads(stripped)
                except ValueError:
                    skipped += 1
                    continue
                if isinstance(parsed, dict):
                    entries.append(parsed)
        except Exception:  # noqa: BLE001 - reads are best-effort too
            if self.ctx:
                self.ctx.log.exception("journal read failed")
        return entries, skipped

    @hook("brief.completed")
    def on_brief_completed(self, payload: dict) -> None:
        self._append_event("brief.completed", payload)

    @hook("trade.recorded")
    def on_trade_recorded(self, payload: dict) -> None:
        self._append_event("trade.recorded", payload)

    # --- commands ------------------------------------------------------------

    @command("market.journal")
    def journal_command(self, ctx: PluginContext, payload: dict) -> dict:
        """Return recent journal entries, newest first."""
        limit = _as_int(payload.get("limit"), DEFAULT_LIMIT)
        all_entries, skipped = self._read_journal()
        if limit >= 0:
            page = all_entries[:limit]
        else:
            page = all_entries
        return {"entries": page, "total": len(all_entries), "skipped": skipped}

    @command("snapshot.capture")
    def capture_command(self, ctx: PluginContext, payload: dict) -> dict:
        """Fetch current quotes for symbols via the app data layer (read-only)."""
        symbols = _norm_symbols(payload.get("symbols")) or self._symbols()
        if not symbols:
            return {"error": "no symbols configured"}
        captured_at = datetime.now(timezone.utc).isoformat()

        # Lazy + resolved through the module namespace so tests can monkeypatch
        # app.data.fetcher members; built exactly like main.py does.
        from app.data import fetcher as fetcher_mod

        try:
            fetcher = fetcher_mod.DataFetcher(fetcher_mod.LocalCache())
        except Exception as exc:  # noqa: BLE001 - never let construction escape
            return {"error": f"data layer unavailable: {exc}"}

        rows = self._quote_rows(fetcher, fetcher_mod, symbols)
        by_symbol: dict[str, dict] = {}
        for row in rows or []:
            if isinstance(row, dict):
                sym = str(row.get("symbol") or "").upper()
                if sym:
                    by_symbol[sym] = row

        quotes: dict[str, dict] = {}
        errors = 0
        for sym in symbols:
            try:
                row = by_symbol.get(sym)
                if row is None:
                    raise RuntimeError("no quote returned")
                if row.get("error"):
                    raise RuntimeError(str(row["error"]))
                price = row.get("price")
                if price is None:
                    raise RuntimeError("no price in quote")
                quote: dict[str, Any] = {"price": float(price), "ts": captured_at}
                source = row.get("source")
                if source:
                    quote["source"] = str(source)
                quotes[sym] = quote
            except Exception as exc:  # noqa: BLE001 - per-symbol isolation
                quotes[sym] = {"error": str(exc)}
                errors += 1
        return {"captured_at": captured_at, "quotes": quotes, "errors_count": errors}

    def _quote_rows(self, fetcher: Any, fetcher_mod: Any, symbols: list[str]) -> list[dict]:
        """Resolve quote rows without real network when DataFetcher is faked.

        Prefers an instance-level ``get_quotes`` (what test fakes provide once
        the class is monkeypatched); otherwise falls back to the same
        module-level helper the rest of the app uses.
        """
        quote_fn = getattr(fetcher, "get_quotes", None)
        if not callable(quote_fn):
            quote_fn = fetcher_mod.get_quotes
        return list(quote_fn(list(symbols)) or [])


# Manifest alias: entrypoint resolves "snapshot:MarketSnapshotPlugin"; this
# keeps the shorter documented class name importable as the same object.
MarketSnapshot = MarketSnapshotPlugin


def _norm_symbols(raw: Any) -> list[str]:
    """Uppercase/strip a symbols config value; dedupe, preserve order."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str):
            continue
        sym = item.strip().upper()
        if sym and sym not in out:
            out.append(sym)
    return out


def _as_int(raw: Any, default: int) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return default
