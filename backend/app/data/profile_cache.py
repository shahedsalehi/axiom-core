"""Tiny TTL-backed JSON cache for stock profiles (feature #60).

get_profile() hits Yahoo live; screening the whole universe would otherwise
be one slow network call per symbol on every run. This keeps a 24h TTL cache
so the screener only refetches stale symbols.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from ..core.io_utils import atomic_write_json

DEFAULT_FILE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "profiles.json"


class ProfileCache:
    def __init__(self, path: Path = DEFAULT_FILE, ttl_hours: float = 24.0) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.ttl = float(ttl_hours) * 3600.0
        self._lock = threading.Lock()

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def _save(self, data: dict) -> None:
        atomic_write_json(self.path, data)

    def get(self, symbol: str) -> dict | None:
        with self._lock:
            row = self._load().get(symbol.upper())
        if not row:
            return None
        if time.time() - row.get("ts", 0) > self.ttl:
            return None
        return row.get("data")

    def set(self, symbol: str, data: dict) -> None:
        with self._lock:
            cache = self._load()
            cache[symbol.upper()] = {"ts": time.time(), "data": data}
            self._save(cache)

    def invalidate(self, symbol: str) -> None:
        with self._lock:
            cache = self._load()
            cache.pop(symbol.upper(), None)
            self._save(cache)
