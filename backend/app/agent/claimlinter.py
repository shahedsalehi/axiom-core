"""Tool-grounded citations / claim linter (FEATURE_IDEAS #3).

Post-hoc verification pass over a research report: every numeric claim in the
report is checked against the numbers that actually appeared in the session's
tool results. Numbers that trace back to a tool result are GROUNDED; numbers
that appear nowhere are flagged as UNGROUNDED (likely invented, hallucinated,
or mis-quoted). This is the #1 hallucination mitigation for LLM-generated
research.

Heuristic, not proof:
  - tool results are stored as truncated JSON summaries, so a number cut off
    by truncation can false-positive as "ungrounded".
  - a number that merely resembles a tool value (e.g. "0.3" matching many
    metrics) counts as grounded.
  - percentages are normalized (report "31.78%" <-> tool "0.3178").
  - 4-digit years and simple counts (rounding artefacts, 0-10) are exempt.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, timedelta
from typing import Any

from . import macro_claims, quote_claims

_METRIC_WORDS = (
    "sharpe", "sortino", "calmar", "return", "cagr", "drawdown", "volatilit",
    "win rate", "profit factor", "expectancy", "payoff", "alpha", "beta",
    "price", "p/e", "pe ", "yield", "ratio", "rsi", "momentum", "correlation",
    "position", "trades", "stopped", "target", "entry", "stop", "ic ", "hit rate", "sentiment score", "conviction",
)
_YEAR_RE = re.compile(r"\b(19|20)\d{2}\b")
_ISO_DATE_RE = re.compile(
    r"\b(?:19|20)\d{2}-(?:0[1-9]|1[0-2])-(?:0[1-9]|[12]\d|3[01])"
    r"(?:T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?\b",
    re.IGNORECASE,
)
# Between adjacent numbers a hyphen is a range separator or subtraction operator.
_NUM_RE = re.compile(r"(?:(?<![\d.])-)?(?:\d{1,3}(?:,\d{3})+(?!\d)|\d+)(?:\.\d+)?(?:[eE][+-]?\d+)?%?")
_RESULT_NUM_RE = re.compile(r"-?\d+\.?\d*(?:[eE][+-]?\d+)?%?")
_WORD = re.compile(r"[A-Za-z]+")
_LINK_DESTINATION = re.compile(r"(?<=\]\()https?://[^\s)]+(?:\([^\s()]*\)[^\s)]*)*", re.IGNORECASE)
_SOURCE_LINK = re.compile(r"\s*[-*+]\s+\[[^\]\n]+\]\(https?://[^\s]+\)\s*", re.IGNORECASE)
_SOURCE_HEADING = re.compile(r"^\s*#{1,6}\s+(?:\d+[.)]\s+)?(?:sources|references)\s*#*\s*$", re.IGNORECASE)
_LOSS_PREFIX = re.compile(r"\b(?:lost|loss of)\s*$", re.IGNORECASE)
_MA_WINDOW_LABEL = re.compile(r"\b(?:above|below)(?P<window>-\d+(?:-day|d))-(?:MA|EMA|SMA)\b", re.IGNORECASE)
_INDICATOR_PERIOD_LABEL = re.compile(r"\b(?:SMA|EMA|RSI|ATR)(?P<window>-\d{1,3})(?![\w.%])", re.IGNORECASE)
_SMA_DISTANCE = re.compile(
    r"(?<![\w.+-])(?P<value>\d+(?:\.\d+)?)\s*%\s+(?P<direction>above|over|below|under)\s+"
    r"(?:its\s+|the\s+)?(?:SMA[- ]?(?P<short>20|50|200)\b|"
    r"(?P<long>20|50|200)[- ]day\b(?:\s+(?:S?MA|(?:simple\s+)?moving average)\b|(?=\s*(?:[,.);]|$))))",
    re.IGNORECASE,
)
_TECHNICAL_LABELS = {"ADX", "ATR", "EMA", "MA", "MACD", "OBV", "OHLC", "OHLCV", "ROC", "RSI", "SMA", "VWAP"}
_EXPERIMENT_REF = re.compile(r"\b(?P<ticker>[A-Z][A-Z0-9.\-]*)/(?P<strategy>[a-z][a-z0-9_]*)\b")
_SWEEP_SETTING = re.compile(r"\s+at\s+(?P<param>\w+)\s*=\s*(?P<setting>[+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_SWEEP_FOLLOWUP = re.compile(r"\s*(?:,\s*(?:and\s+)?|and\s+)(?P<value>[+-]?\d+(?:\.\d+)?)", re.IGNORECASE)
_TRIAL_SETTINGS = re.compile(
    r"\b(?P<param>\w+)\s*∈\s*\{(?P<values>[+\-\d.,\s]+)\}\s*,\s*n_trials\s*=\s*(?P<trials>\d+)"
)
_EARNINGS_CITATION = re.compile(
    r"\b(?P<ticker>[A-Z][A-Z0-9.\-]{0,12}) earnings\s+"
    r"(?P<label>estimate|confirmed|scheduled|date)\s+for\s+(?P<event>\d{4}-\d{2}-\d{2})"
    r"\s*\(yfinance as of (?P<as_of>\d{4}-\d{2}-\d{2})\)"
)
_TYPED_CLAIM = re.compile(
    r"\b(?P<metric>(?:deflated\s+)?sharpe(?: ratio)?|atr(?:\s*\(14\))?|stoch[- ]rsi|rsi(?:\s*\(14\))?)"
    r"(?:\s+(?:was|is|of|at))?\s*[:=]?\s*\$?\s*"
    r"(?P<value>[+-]?\d+(?:\.\d+)?)(?!\d|\.\d|\s*/)(?:\s*(?P<percent>%))?",
    re.IGNORECASE,
)
_FILING_METRICS = {
    "revenue": "revenue", "gross profit": "gross_profit", "operating income": "operating_income",
    "net income": "net_income", "total assets": "assets", "total liabilities": "liabilities",
    "operating cash flow": "operating_cash_flow",
}
_FILING_CLAIM = re.compile(
    r"\b(?P<metric>" + "|".join(_FILING_METRICS) + r")\b"
    r"(?:\s+for\s+(?P<period>\d{4}-\d{2}-\d{2}))?"
    r"\s*[:|]?\s*(?:(?:was|were|is|of|at)\s+)?(?P<currency>USD|CAD|EUR|GBP|\$)\s*"
    r"(?P<value>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)(?!\d|[.,]\d)"
    r"(?:\s*(?P<scale>thousand|million|billion|trillion|bn|[kmbt])\b)?"
    r"(?:\s+\(accession\s+(?P<accession>\d{10}-\d{2}-\d{6})\))?",
    re.IGNORECASE,
)
_FILING_SCALE = {"thousand": 1_000, "million": 1_000_000, "billion": 1_000_000_000,
                 "trillion": 1_000_000_000_000, "k": 1_000, "m": 1_000_000,
                 "b": 1_000_000_000, "bn": 1_000_000_000, "t": 1_000_000_000_000}


def _mask_iso_dates(text: str) -> str:
    """Hide calendar components while keeping report offsets and line numbers intact."""
    return _ISO_DATE_RE.sub(lambda match: " " * len(match[0]), text)


def _mask_ma_window_labels(text: str) -> str:
    """Hide hyphenated indicator periods while leaving their values in place."""
    for pattern in (_MA_WINDOW_LABEL, _INDICATOR_PERIOD_LABEL):
        text = pattern.sub(lambda match: match[0].replace(match["window"], " " * len(match["window"])), text)
    return text


def _mask_citations(text: str) -> str:
    """Remove bibliography links and link destinations while preserving line numbers."""
    lines = []
    sources = False
    for line in text.split("\n"):
        if re.match(r"^\s*#{1,6}\s", line):
            sources = bool(_SOURCE_HEADING.fullmatch(line))
        if sources and _SOURCE_LINK.fullmatch(line):
            lines.append(" " * len(line))
        else:
            lines.append(_LINK_DESTINATION.sub(lambda match: " " * len(match[0]), line))
    return "\n".join(lines)


def _claim_value(match: re.Match, text: str) -> float:
    token = match[0].replace(",", "")
    if token.endswith("%"):
        value = float(token[:-1]) / 100
        if value > 0 and _LOSS_PREFIX.search(text[max(0, match.start() - 20):match.start()]):
            return -value
        return value
    return float(token)


def _floats_in(text: str) -> list[float]:
    """Extract all numbers from text. Percentages are recorded as the value
    AND value/100 so both '31.78%' and '0.3178' compare to tool results."""
    out: list[float] = []
    # Saved evidence can be compact JSON. Its commas may separate array items.
    for m in _RESULT_NUM_RE.finditer(_mask_iso_dates(text.replace("−", "-"))):
        tok = m.group(0)
        try:
            if tok.endswith("%"):
                out.append(float(tok[:-1]) / 100.0)
                out.append(float(tok[:-1]))
            else:
                out.append(float(tok))
        except ValueError:
            continue
    return out


def _result_text(step: dict) -> str:
    payload = step.get("evidence_result")
    if isinstance(payload, str):
        digest = (step.get("evidence") or {}).get("result_sha256")
        return payload if hashlib.sha256(payload.encode()).hexdigest() == digest else ""
    summary = step.get("summary")
    if isinstance(summary, str):
        return summary
    return json.dumps(summary, default=str) if summary else ""


def _corpus_numbers(steps: list[dict]) -> set[float]:
    out: set[float] = set()
    for step in steps or []:
        if step.get("ok") is False:
            continue
        for v in _floats_in(_result_text(step)):
            if _is_meaningful(v):
                out.add(v)
    return out


def _is_meaningful(v: float) -> bool:
    """Filter trivial numbers (round counts, exact dates) from the corpus."""
    if v != v or v in (float("inf"), float("-inf")):
        return False
    if abs(v) > 1e12:  # timestamps, market caps in raw dollars -> keep? skip
        return False
    return True


def _match(v: float, corpus: set[float]) -> bool:
    """Does `v` (a report number) match any corpus value within tolerance?"""
    for c in corpus:
        if abs(c - v) <= max(0.005, abs(v) * 0.01):
            return True
        # percentage ↔ fraction cross-check (31.78 vs 0.3178)
        if abs(v) > 1 and abs(c - v / 100.0) <= max(0.00005, abs(v / 100.0) * 0.01):
            return True
        if abs(c - v * 100.0) <= max(0.005, abs(v * 100.0) * 0.01):
            return True
    return False


def _exempt(v: float, context: str) -> bool:
    """Skip numbers that are obviously not claims: years, small round counts,
    dates, numbers inside URLs."""
    if _YEAR_RE.search(str(v)):
        return True
    if "http" in context or "://" in context:
        return True
    # small integers that look like counts / ids
    if v == int(v) and abs(v) <= 10:
        return True
    return False


def lint_report(report: str, steps: list[dict], limit: int = 40, *, verified_claims: int = 0) -> dict[str, Any]:
    """Check every numeric claim in a report against the session's tool results."""
    if not report:
        return {"error": "No report to lint."}
    report = _mask_citations(report.replace("−", "-"))
    corpus = _corpus_numbers(steps)
    if not corpus:
        return {
            "grounded": 0,
            "ungrounded": [],
            "grounded_share": None,
            "evidence_available": False,
            "verdict": "No tool results available to verify against.",
            "note": "Run the agent with tools first, then re-lint.",
        }

    ungrounded: list[dict] = []
    grounded = verified_claims
    date_masked = _mask_ma_window_labels(_mask_iso_dates(report))
    for m in _NUM_RE.finditer(date_masked):
        try:
            raw = _claim_value(m, date_masked)
        except ValueError:
            continue
        if _exempt(raw, report[max(0, m.start() - 60) : m.end() + 60]):
            continue
        if not _is_meaningful(raw):
            continue
        ctx = report[max(0, m.start() - 45) : m.end() + 45].replace("\n", " ")
        near_metric = any(w in ctx.lower() for w in _METRIC_WORDS)
        if _match(raw, corpus):
            grounded += 1
        else:
            ungrounded.append(
                {
                    "number": raw,
                    "context": ctx,
                    "metric_claim": near_metric,
                    "line": (report[: m.start()].count("\n") + 1),
                }
            )
    ungrounded.sort(key=lambda c: not c["metric_claim"])  # metric claims first
    total = grounded + len(ungrounded)
    share = round(grounded / total, 3) if total else None
    # pick a verdict
    metric_ungrounded = [c for c in ungrounded if c["metric_claim"]]
    if not ungrounded:
        verdict = "All numbers trace to tool results."
    elif not metric_ungrounded:
        verdict = "{} number(s) not found in tool results (none near a metric) — review, likely formatting/rounding.".format(len(ungrounded))
    else:
        verdict = "{} metric claim(s) NOT traceable to tool results — likely invented or mis-quoted.".format(len(metric_ungrounded))
    return {
        "grounded": grounded,
        "evidence_available": True,
        "grounded_share": share,
        "ungrounded": ungrounded[:limit],
        "ungrounded_count": len(ungrounded),
        "metric_ungrounded_count": len(metric_ungrounded),
        "verdict": verdict,
        "note": "Heuristic: tool summaries are truncated, so false positives are possible. Always verify manually.",
    }


def evidence_badge(lint: dict | None) -> str:
    """Short 'computed by engine' style badge for the UI."""
    if not lint or lint.get("grounded_share") is None:
        return "not checked"
    if lint.get("metric_ungrounded_count"):
        return "⚠ needs review"
    if lint.get("grounded_share", 0) >= 0.95:
        return "grounded"
    return "mostly grounded"


_TICKER_RE = re.compile(r"\b([A-Z]{2,5}(?:\.[A-Z]{1,2})?)\b")
_TICKER_STOP = frozenset(
    {
        "CPI", "GDP", "FED", "FOMC", "ETF", "USD", "CAD", "ATR", "RSI", "MACD",
        "EPS", "PE", "ROE", "ROI", "CAGR", "VAR", "CVAR", "YOY", "QOQ", "MOM",
        "BMO", "AMC", "GTC", "OCO", "OTO", "PDT", "RTH", "SEC", "CRA", "ACB",
        "FIFO", "NAV", "THE", "AND", "FOR", "WITH", "FROM", "THIS", "THAT",
    }
)


def _typed_metrics(value: Any) -> list[tuple[str, float]]:
    values = []
    if isinstance(value, dict):
        scalars = {key: value.get(key) for key in ("sharpe", "deflated_sharpe", "atr", "atr_pct")}
        if value.get("name") == "rsi_14":
            scalars["rsi"] = value.get("value")
        if value.get("name") == "stoch_rsi_k":
            scalars["stoch-rsi"] = value.get("value")
        values.extend((key, val) for key, val in scalars.items() if type(val) in (float, int))
        for child in value.values():
            values.extend(_typed_metrics(child))
    elif isinstance(value, list):
        for child in value:
            values.extend(_typed_metrics(child))
    return values


def _filing_receipt(claim: re.Match, ticker: str, facts: dict) -> dict | None:
    """Resolve a currency claim to exactly one reported period and filing."""
    metric = _FILING_METRICS[claim["metric"].lower()]
    unit = claim["currency"].upper().replace("$", "USD")
    scale = _FILING_SCALE.get((claim["scale"] or "").lower(), 1)
    display = claim["value"].replace(",", "")
    amount = float(display) * scale
    tolerance = scale * 0.5 / 10 ** len(display.partition(".")[2])
    matches = {}
    for fact in facts.get(metric, []):
        value = fact.get("value")
        if (fact.get("unit") != unit or type(value) not in (int, float)
            or abs(value - amount) > tolerance or (claim["period"] and fact.get("end") != claim["period"])
            or (claim["accession"] and fact.get("accession") != claim["accession"])):
            continue
        receipt = {key: fact.get(key) for key in ("start", "end", "unit", "value", "filed", "accession")}
        receipt.update(ticker=ticker, metric=metric)
        if type(fact.get("cik")) is int and fact["cik"] > 0:
            receipt["cik"] = fact["cik"]
        matches[tuple(receipt.values())] = receipt
    return next(iter(matches.values())) if len(matches) == 1 else None


def verify_evidence_invocations(
    trade_plan: list[dict],
    steps: list[dict],
    *,
    required_tools: tuple[str, ...] = ("technicals_snapshot", "backtest"),
) -> dict[str, Any]:
    """Verify required tools were actually invoked for each executable ticker in ``steps``."""
    per_symbol: dict[str, dict[str, Any]] = {}
    missing_count = 0
    for idea in trade_plan or []:
        if not isinstance(idea, dict) or idea.get("rejected_reason"):
            continue
        if str(idea.get("action") or "open").lower() not in ("open", "add"):
            continue
        sym = str(idea.get("symbol") or "").upper().strip()
        if not sym:
            continue
        invoked: list[str] = []
        missing: list[str] = []
        for req in required_tools:
            matched = any(
                step.get("ok") is not False and str(step.get("tool") or "") == req
                and str((step.get("args") or {}).get("symbol") or "").strip().upper() == sym
                for step in (steps or [])
                if isinstance(step, dict)
            )
            if matched:
                invoked.append(req)
            else:
                missing.append(req)
        missing_count += len(missing)
        per_symbol[sym] = {"invoked": invoked, "missing": missing}
    return {
        "ok": missing_count == 0,
        "per_symbol": per_symbol,
        "missing_count": missing_count,
    }


def desk_tool_gaps(symbol: str, steps: list[dict], completed: date) -> list[str]:
    """Verify current-session technicals and a matching pair of strategy experiments."""
    fresh = False
    backtests: set[str] = set()
    walk_forwards: set[str] = set()
    for step in steps:
        tool = step.get("tool")
        if (tool not in ("technicals_snapshot", "backtest", "walk_forward")
                or step.get("ok") is not True or not isinstance(step.get("evidence_result"), str)
                or str((step.get("args") or {}).get("symbol") or "").strip().upper() != symbol):
            continue
        try:
            result = json.loads(_result_text(step))
        except ValueError:
            continue
        if (not isinstance(result, dict) or result.get("ok") is False or result.get("error")
                or str(result.get("symbol") or "").strip().upper() != symbol):
            continue
        if tool == "technicals_snapshot":
            fresh |= result.get("completed_through") == completed.isoformat()
            continue
        try:
            tested_through = date.fromisoformat(result.get("data_through") or "")
        except (ValueError, TypeError):
            continue
        if tested_through > completed or not result.get("strategy"):
            continue
        experiment = json.dumps([result["strategy"], result.get("strategy_params") or {}], sort_keys=True)
        if tool == "backtest" and result.get("metrics"):
            backtests.add(experiment)
        elif tool == "walk_forward" and len(result.get("windows") or []) >= 2:
            walk_forwards.add(experiment)
    gaps = []
    if not fresh:
        gaps.append(f"technical snapshot through {completed.isoformat()}")
    if not backtests:
        gaps.append("verified backtest")
    if not backtests.intersection(walk_forwards):
        gaps.append("matching walk-forward with at least two out-of-sample windows")
    return gaps


def _quoted_precision_matches(quoted: str, values: set[float]) -> bool:
    decimals = len(quoted.partition(".")[2])
    tolerance = 0.5 * 10.0 ** -decimals + 1e-12
    return any(abs(value - float(quoted)) <= tolerance for value in values)


def _review_sma_distances(report: str, snapshots: dict, symbols: set[str]) -> tuple[str, int, list[dict]]:
    """Check the stated direction and percentage as (close / SMA - 1) from the same snapshot."""
    findings = []
    verified = 0
    masked = []
    for line_no, line in enumerate(report.split("\n"), start=1):
        plain = line.replace("*", " ").replace(chr(96), " ")
        claims = list(_SMA_DISTANCE.finditer(plain))
        if claims:
            explicit = set(_TICKER_RE.findall(plain)) - _TECHNICAL_LABELS
            tickers = explicit or symbols
            ticker = next(iter(tickers)) if len(tickers) == 1 else ""
            dates = {date[0][:10] for date in _ISO_DATE_RE.finditer(plain)}
            for claim in reversed(claims):
                period = claim["short"] or claim["long"]
                sign = 1 if claim["direction"].lower() in ("above", "over") else -1
                distances = {
                    distance for day, distance in snapshots.get((ticker, period), ())
                    if not dates or dates == {day}
                }
                if distances and all(
                    distance * sign > 0 and _quoted_precision_matches(claim["value"], {abs(distance)})
                    for distance in distances
                ):
                    verified += 1
                else:
                    findings.append({
                        "ticker": ticker, "metric": f"distance to SMA{period}", "token": claim[0],
                        "line": line_no,
                    })
                line = line[:claim.start()] + " " * (claim.end() - claim.start()) + line[claim.end():]
        masked.append(line)
    return "\n".join(masked), verified, findings


def _sweep_sharpe_errors(line: str, claim: re.Match, setting: re.Match, results: list[dict]) -> list[str]:
    errors = []
    while setting:
        param = setting["param"]
        tested = float(setting["setting"])
        values = {
            row["sharpe"] for result in results if result.get("param") == param
            for row in result.get("table", []) if not row.get("error") and row.get(param) == tested
            and type(row.get("sharpe")) in (int, float)
        }
        if not _quoted_precision_matches(claim["value"], values):
            errors.append(line[claim.start():setting.end()].strip(" ,"))
        claim = _SWEEP_FOLLOWUP.match(line, setting.end())
        setting = _SWEEP_SETTING.match(line, claim.end()) if claim else None
    return errors


def _earnings_estimates(result: dict) -> set[tuple[str, str, str]]:
    if result.get("source") != "yfinance earnings calendar":
        return set()
    window = result.get("window_days")
    if type(window) is not int or not 0 <= window <= 365:
        return set()
    as_of = date.fromisoformat(result["as_of"])
    end = as_of + timedelta(days=window)
    status = result.get("status_by_symbol", {})
    return {
        (symbol, row["date"], as_of.isoformat())
        for symbol, rows in result.get("symbols", {}).items() if status.get(symbol) == "scheduled"
        for row in rows if as_of <= date.fromisoformat(row["date"]) <= end
    }


def review_earnings_estimates(report: str, estimates: set[tuple[str, str, str]]) -> tuple[list[dict], list[dict]]:
    """Verify explicit calendar citations while preserving their estimate status."""
    receipts, findings = [], []
    for line_no, raw in enumerate(report.splitlines(), start=1):
        line = raw.replace("*", "").replace("`", "")
        for claim in _EARNINGS_CITATION.finditer(line):
            identity = (claim["ticker"], claim["event"], claim["as_of"])
            if claim["label"] == "estimate" and identity in estimates:
                receipt = {"ticker": claim["ticker"], "estimated_date": claim["event"], "as_of": claim["as_of"]}
                if receipt not in receipts:
                    receipts.append(receipt)
            else:
                findings.append({"ticker": claim["ticker"], "metric": "earnings calendar", "token": claim[0], "line": line_no})
    return receipts, findings


def lint_report_semantic(report: str, steps: list[dict], *, limit: int = 25) -> dict[str, Any]:
    """Verify numeric grounding AND ensure ticker-scoped sentences match that ticker's steps."""
    report = _mask_citations((report or "").replace("−", "-"))
    corpus_by_symbol: dict[str, set[float]] = {}
    metrics_by_symbol: dict[str, dict[str, set[float]]] = {}
    filings_by_symbol: dict[str, dict[str, list[dict]]] = {}
    experiments: dict[tuple[str, str, str], list[dict]] = {}
    earnings_estimates: set[tuple[str, str, str]] = set()
    quote_rows: list[dict] = []
    macro_rows: list[dict] = []
    sma_distances: dict[tuple[str, str], list[tuple[str, float]]] = {}
    symbols: set[str] = set()
    for step in steps or []:
        if not isinstance(step, dict) or step.get("ok") is False:
            continue
        text = _result_text(step)
        args = step.get("args") or {}
        tool = step.get("tool")
        if tool == "live_quotes" and step.get("ok") is True and step.get("evidence_result") and text:
            quote_rows.extend(quote_claims.observations(json.loads(text)))
        if tool == "earnings_calendar" and step.get("ok") is True and step.get("evidence_result") and text:
            try:
                earnings_estimates.update(_earnings_estimates(json.loads(text)))
            except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
                pass
        if step.get("tool") == "strategy_compare" and step.get("evidence_result") and text:
            comparison = json.loads(text)
            symbols = set(comparison.get("symbols", []))
            for row in comparison.get("rows", []):
                ticker = row.get("symbol")
                if ticker not in symbols:
                    continue
                nums = _floats_in(json.dumps(row))
                corpus_by_symbol.setdefault(ticker, set()).update(v for v in nums if _is_meaningful(v))
                typed = metrics_by_symbol.setdefault(ticker, {})
                for metric, value in _typed_metrics(row):
                    typed.setdefault(metric, set()).add(value)
        if step.get("tool") == "market_sentiment" and text:
            try:
                sentiment = json.loads(text)
            except ValueError:
                sentiment = {}
            by_symbol = sentiment.get("symbols") if isinstance(sentiment, dict) else None
            if isinstance(by_symbol, dict):
                for ticker, row in by_symbol.items():
                    nums = _floats_in(json.dumps(row))
                    corpus_by_symbol.setdefault(ticker.upper(), set()).update(v for v in nums if _is_meaningful(v))
        if (step.get("ok") is True and step.get("tool") == "get_economy_state"
                and step.get("evidence_result") and text and isinstance(args.get("vintage"), dict)):
            macro_rows.extend(macro_claims.observations(json.loads(text), args["vintage"]))
        symbol = str(args.get("symbol") or "").strip().upper()
        if symbol:
            symbols.add(symbol)
        if symbol and tool == "technicals_snapshot" and step.get("ok") is True and step.get("evidence_result") and text:
            snapshot = json.loads(text)
            levels = snapshot.get("levels") or {}
            close = levels.get("close")
            last_bar = snapshot.get("last_bar")
            if (snapshot.get("ok") is True and snapshot.get("symbol") == symbol and not snapshot.get("partial_bar")
                    and last_bar and last_bar == snapshot.get("completed_through")
                    and type(close) in (int, float) and 0 < close < float("inf")):
                for period in ("20", "50", "200"):
                    average = levels.get(f"sma_{period}")
                    if type(average) in (int, float) and 0 < average < float("inf"):
                        distance = 100 * (close / average - 1)
                        sma_distances.setdefault((symbol, period), []).append((last_bar, distance))
        if symbol and step.get("tool") == "company_facts":
            observed = filings_by_symbol.setdefault(symbol, {})
            if step.get("evidence_result") and text:
                result = json.loads(text)
                for metric, facts in (result.get("facts") or {}).items():
                    observed.setdefault(metric, []).extend({**fact, "cik": result.get("cik")} for fact in facts)
        nums = {v for v in _floats_in(text) if _is_meaningful(v)}
        if not nums:
            continue
        if symbol:
            corpus_by_symbol.setdefault(symbol, set()).update(nums)
            if step.get("evidence_result") and text:
                typed = metrics_by_symbol.setdefault(symbol, {})
                result = json.loads(text)
                if (tool in ("parameter_sweep", "strategy_significance") and step.get("ok") is True
                        and result.get("symbol") == symbol and result.get("strategy") == args.get("strategy")):
                    experiments.setdefault((tool, symbol, result["strategy"]), []).append(result)
                for metric, value in _typed_metrics(result):
                    typed.setdefault(metric, set()).add(value)
                if step.get("tool") == "hmm_regimes" and result.get("symbol") == symbol:
                    typed.setdefault("sharpe", set()).update(
                        row["strat_sharpe"] for row in result.get("state_stats", [])
                        if type(row.get("strat_sharpe")) in (int, float)
                    )

    generic_report, verified_sma, metric_mismatches = _review_sma_distances(report, sma_distances, symbols)
    base = lint_report(generic_report, steps, limit=limit, verified_claims=verified_sma)
    mismatches: list[dict[str, Any]] = []
    filing_receipts: list[dict[str, Any]] = []
    for line_no, (raw_line, generic_line) in enumerate(zip(report.split("\n"), generic_report.split("\n")), start=1):
        filing_line = raw_line.replace("*", "").replace("`", "")
        named = set(_TICKER_RE.findall(filing_line)) & (corpus_by_symbol.keys() | filings_by_symbol.keys())
        if not named and len(filings_by_symbol) == 1 and len(corpus_by_symbol) <= 1:
            named = set(filings_by_symbol)
        if len(named) == 1 and (ticker := next(iter(named))) in filings_by_symbol:
            for claim in _FILING_CLAIM.finditer(filing_line):
                receipt = _filing_receipt(claim, ticker, filings_by_symbol[ticker])
                if receipt:
                    if receipt not in filing_receipts:
                        filing_receipts.append(receipt)
                else:
                    metric_mismatches.append({"ticker": ticker, "metric": claim["metric"],
                                              "token": claim[0], "line": line_no})
        line_clean = _YEAR_RE.sub("", _mask_ma_window_labels(_mask_iso_dates(generic_line)))
        plain_line = line_clean.replace("*", "").replace("`", "")
        experiment = _EXPERIMENT_REF.search(plain_line)
        if experiment and "strategy_significance" in plain_line and (settings := _TRIAL_SETTINGS.search(plain_line)):
            ticker, strategy = experiment.groups()
            try:
                values = {float(item) for item in settings["values"].split(",")}
            except ValueError:
                values = set()
            trials = int(settings["trials"])
            results = experiments.get(("strategy_significance", ticker, strategy), [])
            if not values or not any(
                result.get("n_trials") == trials and (pbo := result.get("pbo") or {}).get("param_key") == settings["param"]
                and pbo.get("tested_values") and set(pbo["tested_values"]) == values for result in results
            ):
                metric_mismatches.append({"ticker": ticker, "metric": "trial settings",
                                          "token": settings[0], "line": line_no})
        typed_tickers = set(_TICKER_RE.findall(plain_line)) & metrics_by_symbol.keys()
        if experiment and "parameter_sweep" in plain_line:
            typed_tickers.add(experiment["ticker"])
        if not typed_tickers and len(metrics_by_symbol) == 1 and len(corpus_by_symbol) == 1:
            typed_tickers = set(metrics_by_symbol)
        if len(typed_tickers) == 1:
            ticker = next(iter(typed_tickers))
            for claim in _TYPED_CLAIM.finditer(plain_line):
                label = claim["metric"].lower().split()
                metric = ("deflated_sharpe" if label[0] == "deflated" else
                          "stoch-rsi" if label[0] == "stoch" else label[0])
                if metric == "atr" and claim["percent"]:
                    metric = "atr_pct"
                values = metrics_by_symbol.get(ticker, {}).get(metric, set())
                if (metric == "sharpe" and experiment and experiment["ticker"] == ticker
                        and "parameter_sweep" in plain_line and (setting := _SWEEP_SETTING.match(plain_line, claim.end()))):
                    results = experiments.get(("parameter_sweep", ticker, experiment["strategy"]), [])
                    for token in _sweep_sharpe_errors(plain_line, claim, setting, results):
                        metric_mismatches.append({"ticker": ticker, "metric": metric, "token": token, "line": line_no})
                    continue
                if (claim["percent"] and metric != "atr_pct") or not _quoted_precision_matches(claim["value"], values):
                    metric_mismatches.append({"ticker": ticker, "metric": metric, "token": claim[0], "line": line_no})
        lower = line_clean.lower()
        if not any(w in lower for w in _METRIC_WORDS):
            continue
        tickers = list(dict.fromkeys(t for t in _TICKER_RE.findall(line_clean) if t in corpus_by_symbol))
        if len(tickers) != 1:
            continue
        ticker = tickers[0]
        sym_corpus = corpus_by_symbol[ticker]
        for m in _NUM_RE.finditer(line_clean):
            tok = m.group(0)
            try:
                val = _claim_value(m, line_clean)
            except ValueError:
                continue
            if not _is_meaningful(val) or (not tok.endswith("%") and "." not in tok and abs(val) <= 10):
                continue
            if not _match(val, sym_corpus):
                mismatches.append({"ticker": ticker, "token": tok, "line": line_no})

    base["cross_ticker_mismatches"] = mismatches[:limit]
    macro_receipts, macro_flags = macro_claims.review(report, macro_rows)
    metric_mismatches.extend(macro_flags)
    earnings_receipts, earnings_findings = review_earnings_estimates(report, earnings_estimates)
    metric_mismatches.extend(earnings_findings)
    quote_receipts, quote_findings = quote_claims.review(report, quote_rows)
    metric_mismatches.extend(quote_findings)
    base["metric_identity_mismatches"] = metric_mismatches[:limit]
    base["filing_claim_receipts"] = filing_receipts[:limit]
    base["macro_claim_receipts"] = macro_receipts[:limit]
    base["earnings_estimate_receipts"] = earnings_receipts[:limit]
    base["quote_claim_receipts"] = quote_receipts[:limit]
    base["semantic_ok"] = bool(corpus_by_symbol or macro_receipts or earnings_receipts or quote_receipts) and not mismatches and not metric_mismatches and base.get("metric_ungrounded_count", 0) == 0
    return base


_UNIT_TOKENS = {
    "usd": ("$", "usd", "dollar", "dollars"),
    "percent": ("%", "percent", "pct"),
    "points": ("point", "points", "pts"),
}
_NON_TICKER_CAPS = {
    "USD", "EUR", "CAD", "GBP", "JPY", "ETF", "ETFS", "SEC", "CPI", "GDP", "PPI",
    "RSI", "SMA", "EMA", "MACD", "ATR", "VIX", "ADX", "NAV", "API", "LLM", "OK",
    "YTD", "QOQ", "YOY", "BPS", "PTS", "PCT", "EPS", "PE", "ROE", "ROA", "FCF",
    "US", "CA", "UK", "EU", "FED", "ECB", "BOC", "PDF", "CSV", "JSON", "URL",
}
_OBSERVED_CLAIM_RE = re.compile(r"\b(observed|actual|reported|confirmed)\b", re.IGNORECASE)
_CAVEAT_RE = re.compile(r"\b(simulated|heuristic|estimate|estimated|model output|uncalibrated|illustrative)\b", re.IGNORECASE)


def verify_ext_evidence(report: str, packets: list[dict[str, Any]]) -> dict[str, Any]:
    """Verify report claims against digest-pinned extension ``EvidencePacket`` rows.

    Checks:
      - SHA-256 digest integrity (tampered payloads raise ``tampered_evidence_digest``).
      - Unit mismatch (e.g. packet ``unit="USD"`` quoted as ``"points"`` or vice versa).
      - Cross-ticker reuse (numeric value of symbol A quoted on a line naming only symbol B).
      - Uncalibrated-as-observed (``calibrated=False`` cited as observed/confirmed without caveat).
    """
    verified: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    lines = (report or "").splitlines()

    from app.ext.evidence import verify_packet_digest

    for pkt in packets or []:
        digest_ok = pkt.get("digest_valid")
        if digest_ok is None:
            digest_ok = verify_packet_digest(pkt)
        if not digest_ok:
            issues.append(
                {
                    "kind": "tampered_evidence_digest",
                    "packet_id": pkt.get("packet_id"),
                    "plugin_slug": pkt.get("plugin_slug"),
                    "tool": pkt.get("tool"),
                }
            )
            continue

        pv = pkt.get("value")
        psym = str(pkt.get("symbol") or "").upper()
        punit = str(pkt.get("unit") or "").lower()
        calibrated = bool(pkt.get("calibrated", True))
        if not isinstance(pv, (int, float)) or isinstance(pv, bool):
            continue
        val = float(pv)
        matched_line: int | None = None

        for line_no, line in enumerate(lines, start=1):
            line_clean = _mask_citations(_mask_iso_dates(line))
            line_vals = _floats_in(line_clean)
            hit = any(
                abs(lv - val) <= max(0.005, abs(val) * 0.01)
                or (abs(val) <= 1 and abs(lv - val * 100.0) <= max(0.01, abs(val) * 1.0))
                for lv in line_vals
            )
            if not hit:
                continue

            # Check cross-ticker mismatch on the matching line (detect any uppercase ticker)
            named = {t for t in _TICKER_RE.findall(line_clean) if t not in _NON_TICKER_CAPS and len(t) >= 2}
            if psym and named and psym not in named:
                issues.append(
                    {
                        "kind": "cross_ticker_mismatch",
                        "line": line_no,
                        "expected_symbol": psym,
                        "found_symbols": sorted(named),
                        "packet_id": pkt.get("packet_id"),
                    }
                )
                continue

            # Check explicit unit mismatch
            low = line_clean.lower()
            wrong_unit = None
            if punit in _UNIT_TOKENS:
                has_expected = any(tok in low for tok in _UNIT_TOKENS[punit])
                for other_unit, toks in _UNIT_TOKENS.items():
                    if other_unit == punit:
                        continue
                    if any(tok in low for tok in toks) and not has_expected:
                        wrong_unit = other_unit
                        break
            if wrong_unit is not None:
                issues.append(
                    {
                        "kind": "unit_mismatch",
                        "line": line_no,
                        "expected_unit": punit,
                        "found_unit": wrong_unit,
                        "packet_id": pkt.get("packet_id"),
                    }
                )
                continue

            # Check uncalibrated simulation/heuristic stated as observed without caveat
            if not calibrated and _OBSERVED_CLAIM_RE.search(line_clean) and not _CAVEAT_RE.search(line_clean):
                issues.append(
                    {
                        "kind": "uncalibrated_as_observed",
                        "line": line_no,
                        "packet_id": pkt.get("packet_id"),
                        "plugin_slug": pkt.get("plugin_slug"),
                    }
                )
                continue

            matched_line = line_no
            break

        if matched_line is not None:
            verified.append(
                {
                    "packet_id": pkt.get("packet_id"),
                    "plugin_slug": pkt.get("plugin_slug"),
                    "tool": pkt.get("tool"),
                    "symbol": psym or None,
                    "metric": pkt.get("metric"),
                    "value": pv,
                    "unit": punit,
                    "line": matched_line,
                    "sha256_digest": pkt.get("sha256_digest"),
                }
            )

    return {
        "verified": verified,
        "issues": issues,
        "verified_count": len(verified),
    }
