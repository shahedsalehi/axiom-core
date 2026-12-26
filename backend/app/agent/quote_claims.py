"""Verify a cited quote against its saved ticker, unit, value and retrieval time."""

from __future__ import annotations

import math
import re

_CITATION = re.compile(
    r"(?<![\w^])(?P<ticker>\^?[A-Z][A-Z0-9.\-]{0,14}) quote\s+"
    r"(?P<value>\d+(?:\.\d+)?)\s+(?P<unit>points|[A-Z]{3})\b"
    r"(?:(?!\bquote\s|\(yfinance retrieved)[^\n])*?"
    r"\(yfinance retrieved (?P<retrieved_at>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z)\)"
)


def observations(result: dict) -> list[dict]:
    rows = []
    for row in result.get("result", []):
        if not isinstance(row, dict) or row.get("error"):
            continue
        ticker, price, received = (row.get(key) for key in ("symbol", "price", "retrieved_at"))
        if not isinstance(ticker, str) or not isinstance(received, str) or type(price) not in (int, float):
            continue
        unit = "points" if ticker.startswith("^") else row.get("currency")
        if not unit or not math.isfinite(price):
            continue
        rows.append({"ticker": ticker, "price": price, "unit": unit, "retrieved_at": received})
    return rows


def review(report: str, rows: list[dict]) -> tuple[list[dict], list[dict]]:
    receipts, findings = [], []
    for line_no, raw in enumerate(report.splitlines(), start=1):
        line = raw.replace("*", "").replace("`", "")
        for claim in _CITATION.finditer(line):
            fields = ("ticker", "unit", "retrieved_at")
            matches = [row for row in rows if all(row[key] == claim[key] for key in fields)]
            value = float(claim["value"])
            tolerance = 0.5 * 10.0 ** -len(claim["value"].partition(".")[2]) + 1e-12
            if matches and all(abs(row["price"] - value) <= tolerance for row in matches):
                if matches[0] not in receipts:
                    receipts.append(matches[0])
                continue
            findings.append({"ticker": claim["ticker"], "metric": "provider quote", "token": claim[0], "line": line_no})
    return receipts, findings
