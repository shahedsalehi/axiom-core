"""Demo broker adapter reading a local CSV feed (feature #27).

CsvBrokerAdapter is a credential-free adapter that proves the multi-broker
abstraction end to end. It reads two tiny CSV files from
backend/data/broker_samples/ (positions.csv, account.csv) and nothing else.
It is explicitly a DEMO adapter: it never touches a network and is safe to
run anywhere. If the sample directory is missing it returns a graceful empty
state, exactly like every other adapter.
"""

from __future__ import annotations

import csv
from pathlib import Path

from .base import BrokerAdapter, _num, normalize_position

SAMPLE_DIR = Path(__file__).resolve().parent.parent.parent / "data" / "broker_samples"


class CsvBrokerAdapter(BrokerAdapter):
    """Read-only adapter over sample CSVs (demo only, no credentials)."""

    name = "csv-demo"

    def __init__(self, directory: Path | str | None = None) -> None:
        self.dir = Path(directory) if directory is not None else SAMPLE_DIR

    def _read_rows(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        try:
            with path.open("r", encoding="utf-8", newline="") as fh:
                return [dict(r) for r in csv.DictReader(fh)]
        except Exception:  # noqa: BLE001
            return []

    def account(self) -> dict:
        rows = self._read_rows(self._account_file())
        if not rows:
            return {"broker": self.name, "status": "empty", "note": "no account.csv sample"}
        row = rows[0]
        return {
            "broker": self.name,
            "account_number": row.get("account_number"),
            "status": row.get("status") or "ok",
            "currency": row.get("currency") or "USD",
            "equity": _num(row.get("equity")),
            "cash": _num(row.get("cash")),
            "note": "demo sample data",
        }

    def _account_file(self) -> Path:
        return self.dir / "account.csv"

    def _positions_file(self) -> Path:
        return self.dir / "positions.csv"

    def positions(self) -> list[dict]:
        return [normalize_position(r, broker=self.name) for r in self._read_rows(self._positions_file())]

    def orders(self, limit: int = 50) -> list[dict]:
        # Demo feed carries positions/account only — no order history.
        return []

    def cash(self) -> dict:
        acct = self.account()
        return {
            "broker": self.name,
            "cash": _num(acct.get("cash")) or 0.0,
            "currency": acct.get("currency") or "USD",
        }