"""Prepare saved research for editorial review, including legacy reports."""

from __future__ import annotations

import hashlib
import json
import re

_PRIVATE_SECTIONS = {"trade plan"}
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*#*\s*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_PROVENANCE = re.compile(r"^Provenance: \d+ numbers, .*\. Model: .+\.$")
_ENVELOPE = re.compile(r'^\{\s*"(?:report|markdown|content)"\s*:\s*"')
_ENVELOPE_TEXT = re.compile(r'(?:[^"\\]|\\[\s\S])*')
_TICKER = re.compile(r"[\^$]?[A-Z0-9][A-Z0-9.=-]{0,14}")
_CRITIQUE_SECTIONS = (
    ("strengths", "Strengths"),
    ("risks", "Risks"),
    ("caveats", "Caveats"),
    ("unsupported_claims", "Unsupported claims"),
    ("data_gaps", "Data gaps"),
)


def _report_text(report: str) -> str:
    """Unwrap older saved reports before section filtering, including truncated envelopes."""
    report = report.strip()
    for _ in range(3):
        prefix = _ENVELOPE.match(report)
        if not prefix:
            break
        value = _ENVELOPE_TEXT.match(report, prefix.end()).group()
        try:
            report = json.loads(f'"{value}"', strict=False).strip()
        except ValueError:
            # A truncated escape sequence must not expose an unfiltered envelope.
            report = value.replace(r"\n", "\n").replace(r'\"', '"').strip()
    return report


def draft_copy(record: dict, report: str, *, linked_record: dict | None = None) -> str:
    """Keep the Plans research and critique in an editorial draft without the trade plan."""
    report = _report_text(report or record.get("report_core") or "")
    kept = []
    private_level = 0
    fence = ""
    for line in report.splitlines():
        marker = _FENCE.match(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker:
            fence = marker[1]
        else:
            heading = _HEADING.match(line)
            if heading:
                level = len(heading[1])
                if level <= private_level:
                    private_level = 0
                if not private_level and heading[2].strip(" *_").casefold() in _PRIVATE_SECTIONS:
                    private_level = level
            if _PROVENANCE.fullmatch(line):
                continue
        if not private_level:
            kept.append(line)
    body = "\n".join(kept).strip()
    linked = linked_record or {}
    coverage = record.get("evidence_coverage") or linked.get("evidence_coverage")
    appendices = []
    if isinstance(coverage, dict):
        checks = []
        for field, label in (("trailed", "Evidence trail recorded"), ("missing", "Evidence trail missing")):
            symbols = coverage.get(field)
            if isinstance(symbols, list):
                tickers = [symbol for symbol in symbols if isinstance(symbol, str) and _TICKER.fullmatch(symbol)]
                if tickers:
                    checks.append(f"- **{label}:** " + ", ".join(tickers))
        if checks:
            appendices.append("## Evidence per idea\n\n" + "\n".join(checks))
    critique = record.get("critique") or linked.get("critique")
    if isinstance(critique, dict):
        notes = []
        for field, label in _CRITIQUE_SECTIONS:
            items = critique.get(field)
            if isinstance(items, list):
                bullets = ["- " + " ".join(item.split()) for item in items if isinstance(item, str) and item.strip()]
                if bullets:
                    notes.append(f"### {label}\n\n" + "\n".join(bullets))
        if notes:
            appendices.append("\n\n".join(["## Risk & caveats", *notes]))
    if appendices:
        # Close a truncated public code block so the review still renders as Markdown.
        if fence and not private_level:
            body += f"\n{fence}"
        body = "\n\n".join(part for part in (body, *appendices) if part)
    return body


def research_export(source_type: str, source_id: str, title: str, kind: str,
                    tickers: list, body: str) -> dict:
    """Create a versioned, digest-pinned research export payload."""
    payload = {
        "schema_version": 1, "source_type": source_type, "source_id": source_id,
        "title": title, "kind": kind, "tickers": tickers, "body_md": body,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return {**payload, "sha256": hashlib.sha256(encoded.encode("utf-8")).hexdigest()}


def export_plan(plan_id: str, plan: dict, session: dict | None = None) -> dict:
    return research_export(
        "plan", plan_id, str(plan.get("title") or "Research Plan"),
        str(plan.get("kind") or "morning"),
        [symbol.strip() for symbol in str(plan.get("symbol") or "").split(",") if symbol.strip()],
        draft_copy(plan, str(plan.get("report") or plan.get("market_report") or ""), linked_record=session),
    )
