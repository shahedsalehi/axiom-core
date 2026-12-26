"""Typed evidence packets with canonical SHA-256 digests for extension plugins.

Lets plugin-provided agent tools participate in the exact same evidence-receipt
and claim-linter contract as built-in Axiom tools.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from app.core import db

log = logging.getLogger("axiom.ext.evidence")


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def canonical_digest(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest over a JSON-safe payload."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class EvidencePacket:
    packet_id: str
    session_id: str | None
    plugin_slug: str
    tool: str
    kind: str
    symbol: str | None
    metric: str
    value: Any
    unit: str
    observed_at: str | None
    available_at: str | None
    retrieved_at: str
    source: str
    calibrated: bool
    payload: dict[str, Any]
    sha256_digest: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def make_packet(
    *,
    plugin_slug: str,
    tool: str,
    kind: str,
    metric: str,
    value: Any,
    unit: str,
    payload: dict[str, Any] | None = None,
    symbol: str | None = None,
    session_id: str | None = None,
    observed_at: str | None = None,
    available_at: str | None = None,
    retrieved_at: str | None = None,
    source: str | None = None,
    calibrated: bool = True,
    packet_id: str | None = None,
) -> EvidencePacket:
    """Construct a digest-pinned :class:`EvidencePacket`."""
    sym = str(symbol).upper().strip() if symbol else None
    body = dict(payload) if isinstance(payload, dict) else {"value": value}
    body.setdefault("symbol", sym)
    body.setdefault("metric", str(metric))
    body.setdefault("value", value)
    body.setdefault("unit", str(unit))
    body.setdefault("calibrated", bool(calibrated))
    ts = retrieved_at or _now_iso()
    digest = canonical_digest(body)
    return EvidencePacket(
        packet_id=packet_id or uuid.uuid4().hex,
        session_id=session_id,
        plugin_slug=str(plugin_slug),
        tool=str(tool),
        kind=str(kind),
        symbol=sym,
        metric=str(metric),
        value=value,
        unit=str(unit),
        observed_at=observed_at,
        available_at=available_at,
        retrieved_at=ts,
        source=source or f"plugin:{plugin_slug}",
        calibrated=bool(calibrated),
        payload=body,
        sha256_digest=digest,
    )


def verify_packet_digest(row: dict[str, Any]) -> bool:
    """Return True iff ``row['sha256_digest']`` matches the canonical digest of its payload."""
    payload = row.get("payload")
    if payload is None and "payload_json" in row:
        try:
            payload = json.loads(str(row["payload_json"]))
        except Exception:  # noqa: BLE001
            return False
    if not isinstance(payload, dict):
        return False
    expected = str(row.get("sha256_digest") or "")
    if not expected:
        return False
    try:
        return canonical_digest(payload) == expected
    except (TypeError, ValueError):
        return False


def _row_to_dict(row: Any) -> dict[str, Any]:
    d = dict(row)
    try:
        d["value"] = json.loads(str(d.pop("value_json", "null")))
    except Exception:  # noqa: BLE001
        d["value"] = None
    try:
        d["payload"] = json.loads(str(d.pop("payload_json", "{}")))
    except Exception:  # noqa: BLE001
        d["payload"] = {}
    d["calibrated"] = bool(d.get("calibrated"))
    d["digest_valid"] = verify_packet_digest(d)
    return d


def store_packet(packet: EvidencePacket | dict[str, Any], *, db_target: Any = None) -> dict[str, Any]:
    """Persist an evidence packet in ``ext_evidence_packets`` and return its dict form."""
    if isinstance(packet, EvidencePacket):
        d = packet.as_dict()
    else:
        pkt = make_packet(
            plugin_slug=str(packet.get("plugin_slug") or "unknown"),
            tool=str(packet.get("tool") or "unknown"),
            kind=str(packet.get("kind") or "metric"),
            metric=str(packet.get("metric") or "value"),
            value=packet.get("value"),
            unit=str(packet.get("unit") or "unitless"),
            payload=packet.get("payload") if isinstance(packet.get("payload"), dict) else None,
            symbol=packet.get("symbol"),
            session_id=packet.get("session_id"),
            observed_at=packet.get("observed_at"),
            available_at=packet.get("available_at"),
            retrieved_at=packet.get("retrieved_at"),
            source=packet.get("source"),
            calibrated=bool(packet.get("calibrated", True)),
            packet_id=packet.get("packet_id"),
        )
        d = pkt.as_dict()
    with db.connect(db_target) as conn:
        conn.execute(
            """
            INSERT INTO ext_evidence_packets
                (packet_id, session_id, plugin_slug, tool, kind, symbol, metric, value_json,
                 unit, observed_at, available_at, retrieved_at, source, calibrated,
                 payload_json, sha256_digest)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                d["packet_id"],
                d["session_id"],
                d["plugin_slug"],
                d["tool"],
                d["kind"],
                d["symbol"],
                d["metric"],
                json.dumps(d["value"], allow_nan=False, default=str),
                d["unit"],
                d["observed_at"],
                d["available_at"],
                d["retrieved_at"],
                d["source"],
                1 if d["calibrated"] else 0,
                json.dumps(d["payload"], sort_keys=True, separators=(",", ":"), allow_nan=False, default=str),
                d["sha256_digest"],
            ),
        )
    d["digest_valid"] = True
    return d


def get_packet(packet_id: str, *, db_target: Any = None) -> dict[str, Any] | None:
    with db.connect(db_target) as conn:
        row = conn.execute(
            "SELECT * FROM ext_evidence_packets WHERE packet_id = ?",
            (packet_id,),
        ).fetchone()
    return _row_to_dict(row) if row is not None else None


def list_session_packets(session_id: str, *, db_target: Any = None) -> list[dict[str, Any]]:
    with db.connect(db_target) as conn:
        rows = conn.execute(
            "SELECT * FROM ext_evidence_packets WHERE session_id = ? ORDER BY retrieved_at ASC",
            (session_id,),
        ).fetchall()
    return [_row_to_dict(r) for r in rows]


def extract_from_tool_result(
    slug: str,
    tool_name: str,
    evidence_cfg: dict[str, Any],
    result: dict[str, Any],
    *,
    session_id: str | None = None,
) -> list[EvidencePacket]:
    """Extract digest-pinned :class:`EvidencePacket` records from a plugin tool return value."""
    if not isinstance(result, dict):
        return []
    kind = str(evidence_cfg.get("kind") or "metric")
    default_unit = str(evidence_cfg.get("unit") or "unitless")
    default_cal = bool(evidence_cfg.get("calibrated", True))
    sym_field = str(evidence_cfg.get("symbol_field") or "symbol")
    metric_field = str(evidence_cfg.get("metric_field") or "metric")
    val_field = str(evidence_cfg.get("value_field") or "value")
    as_of_field = str(evidence_cfg.get("as_of_field") or "as_of")
    avail_field = str(evidence_cfg.get("available_at_field") or "available_at")

    raw_list = result.get("evidence")
    packets: list[EvidencePacket] = []
    if isinstance(raw_list, list):
        for item in raw_list:
            if isinstance(item, EvidencePacket):
                packets.append(item)
            elif isinstance(item, dict):
                packets.append(
                    make_packet(
                        plugin_slug=slug,
                        tool=tool_name,
                        kind=str(item.get("kind") or kind),
                        symbol=item.get("symbol") or item.get(sym_field),
                        metric=str(item.get("metric") or item.get(metric_field) or tool_name),
                        value=item.get("value") if "value" in item else item.get(val_field),
                        unit=str(item.get("unit") or default_unit),
                        observed_at=item.get("observed_at") or item.get(as_of_field),
                        available_at=item.get("available_at") or item.get(avail_field),
                        source=item.get("source") or f"plugin:{slug}",
                        calibrated=bool(item.get("calibrated", default_cal)),
                        session_id=session_id,
                        payload=item.get("payload") if isinstance(item.get("payload"), dict) else dict(item),
                    )
                )
        return packets

    items = result.get("items")
    candidates = items if isinstance(items, list) else [result]
    for rec in candidates:
        if not isinstance(rec, dict):
            continue
        if val_field not in rec:
            continue
        packets.append(
            make_packet(
                plugin_slug=slug,
                tool=tool_name,
                kind=kind,
                symbol=rec.get(sym_field),
                metric=str(rec.get(metric_field) or tool_name),
                value=rec.get(val_field),
                unit=str(rec.get("unit") or default_unit),
                observed_at=rec.get(as_of_field),
                available_at=rec.get(avail_field),
                source=str(rec.get("source") or f"plugin:{slug}"),
                calibrated=bool(rec.get("calibrated", default_cal)),
                session_id=session_id,
                payload=dict(rec),
            )
        )
    return packets


__all__ = [
    "EvidencePacket",
    "canonical_digest",
    "extract_from_tool_result",
    "get_packet",
    "list_session_packets",
    "make_packet",
    "store_packet",
    "verify_packet_digest",
]
