"""Persistent store for saved backtest runs (JSON documents)."""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from ..core.io_utils import atomic_write_json

DEFAULT_STORE = Path(__file__).resolve().parent.parent.parent / "data_cache" / "runs"


class RunStore:
    """Append-only JSON library of saved strategy runs."""

    def __init__(self, root: Path = DEFAULT_STORE) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _file(self, run_id: str) -> Path:
        return self.root / f"{run_id}.json"

    def save(self, record: dict[str, Any]) -> str:
        run_id = str(uuid.uuid4())[:12]
        record["id"] = run_id
        record["saved_at"] = time.time()
        atomic_write_json(self._file(run_id), record)
        return run_id

    def load(self, run_id: str) -> dict | None:
        path = self._file(run_id)
        if not path.exists():
            return None
        return json.loads(path.read_text(encoding="utf-8"))

    def list(self) -> list[dict]:
        out = []
        for path in sorted(self.root.glob("*.json"), reverse=True):
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                out.append(
                    {
                        "id": d.get("id", path.stem),
                        "symbol": d.get("symbol"),
                        "benchmark_symbol": d.get("benchmark_symbol"),
                        "strategy": d.get("strategy"),
                        "strategy_params": d.get("strategy_params", {}),
                        "name": d.get("name", ""),
                        "start": d.get("start"),
                        "end": d.get("end"),
                        "saved_at": d.get("saved_at"),
                        "metrics": d.get("metrics", {}),
                        "has_equity": bool(d.get("equity")),
                    }
                )
            except Exception:  # noqa: BLE001
                continue
        return out

    def delete(self, run_id: str) -> bool:
        path = self._file(run_id)
        if path.exists():
            path.unlink()
            return True
        return False
