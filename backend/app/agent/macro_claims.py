"""Match explicit macro observation claims to saved point-in-time results."""

from __future__ import annotations

import math
import re
from datetime import date

_PREFIX = re.compile(r"\bALFRED\s+(?P<series>[A-Z][A-Z0-9]{1,23})\s+for\b")
_OBSERVATION = re.compile(
    r"\s+(?P<day>\d{4}-\d{2}-\d{2})\s+was\s+(?P<value>[+-]?\d+(?:\.\d+)?)"
    r"\s*(?P<unit>%|percent|index)\s+\(vintage\s+(?P<vintage>\d{4}-\d{2}-\d{2})\)"
)


def observations(result: object, requested: dict) -> list[dict]:
    """Read verified ALFRED rows only when the result belongs to the recorded query."""
    if not isinstance(result, dict):
        return []
    series = result.get("series_id")
    vintage = result.get("as_of")
    unit = result.get("unit")
    rows = result.get("observations")
    if (result.get("ok") is not True or result.get("source") != "ALFRED"
            or series != str(requested.get("series_id") or "").strip().upper() or vintage != requested.get("as_of")
            or not isinstance(series, str) or not re.fullmatch(r"[A-Z][A-Z0-9]{1,23}", series)
            or unit not in ("percent", "index") or not isinstance(vintage, str) or not isinstance(rows, list)):
        return []
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        day, value = row.get("date"), row.get("value")
        if type(value) not in (int, float) or not math.isfinite(value) or not isinstance(day, str):
            continue
        try:
            if date.fromisoformat(day) > date.fromisoformat(vintage):
                continue
        except ValueError:
            continue
        out.append({"series_id": series, "observation_date": day, "vintage": vintage, "unit": unit,
                    "value": value, "source_url": f"https://alfred.stlouisfed.org/series?seid={series}"})
    return out


def review(report: str, rows: list[dict]) -> tuple[list[dict], list[dict]]:
    receipts: list[dict] = []
    flags = []
    for line_no, raw in enumerate(report.splitlines(), start=1):
        line = raw.replace("*", "").replace("`", "")
        for prefix in _PREFIX.finditer(line):
            claim = _OBSERVATION.match(line, prefix.end())
            if claim:
                unit = "percent" if claim["unit"] == "%" else claim["unit"]
                identity = (prefix["series"], claim["day"], claim["vintage"], unit)
                matches = [row for row in rows
                           if (row["series_id"], row["observation_date"], row["vintage"], row["unit"]) == identity]
                if matches and all(row["value"] == float(claim["value"]) for row in matches):
                    if matches[0] not in receipts:
                        receipts.append(matches[0])
                    continue
            flags.append({"series_id": prefix["series"], "metric": "macro observation", "line": line_no,
                          "token": (line[prefix.start():claim.end()] if claim else line[prefix.start():])[:220]})
    return receipts, flags
