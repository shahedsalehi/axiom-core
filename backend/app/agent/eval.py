"""Decision-level evaluation: does a prompt change actually help?

Axiom can edit any prompt in Prompt Studio in ten seconds and had no way to say whether the
edit improved anything. This module runs the **decision** the desk would have made on a grid
of symbols and dates, then scores it against the benchmark the way a reviewer would:

* **entry at the first close after the decision date** (a run reads that day's news, which is
  published after the close — TradingAgents' rule, and the honest one),
* **exit N sessions later** (the plan's horizon),
* **alpha vs the symbol's regional benchmark** (SPY for US, XIU.TO for Canada by default),
* a **hit** only when the call had a direction and that direction beat the benchmark.

The decision is produced by the debate prompts (`debate.bull` / `debate.bear` /
`debate.manager`), so editing those prompts changes the score. It is deliberately *not* a full
research run: three calls per cell keeps a 60-cell grid affordable, and re-running a grid is
resumable by `run_id`.

Cells whose holding window has not traded yet are `pending`, not failures — a run started today
is settled by a later pass.
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
import uuid
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Callable, Iterator

from ..core import db

log = logging.getLogger("axiom.agent.eval")

#: The horizon (sessions) a decision is scored over when the caller does not say.
DEFAULT_HORIZON = 5
#: Benchmarks by region, used when a cell does not name one.
REGION_BENCHMARK = {"US": "SPY", "CA": "XIU.TO"}
#: Hard cap on a single grid: each cell is three model calls.
MAX_CELLS = 200

_lock = threading.Lock()
_ready_targets: set[str] = set()


@dataclass
class EvalConfig:
    symbols: list[str]
    start: str
    end: str
    every_days: int = 7
    horizon_days: int = DEFAULT_HORIZON
    benchmark: str = ""
    rounds: int = 1
    label: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbols": list(self.symbols),
            "start": self.start,
            "end": self.end,
            "every_days": int(self.every_days),
            "horizon_days": int(self.horizon_days),
            "benchmark": self.benchmark,
            "rounds": int(self.rounds),
            "label": self.label,
        }


def build_cells(symbols: list[str], start: str, end: str, every_days: int = 7) -> list[tuple[str, str]]:
    """Ticker × date grid. Roll weekend samples forward within the requested range."""
    first = date.fromisoformat(start[:10])
    last = date.fromisoformat(end[:10])
    if last < first:
        raise ValueError("end is before start")
    step = max(1, int(every_days))
    cells: list[tuple[str, str]] = []
    day = first
    previous = None
    while day <= last:
        weekday = day.weekday()
        sampled = day + timedelta(days=7 - weekday) if weekday >= 5 else day
        if sampled <= last and sampled != previous:
            for symbol in symbols:
                cells.append((symbol, sampled.isoformat()))
            previous = sampled
        day += timedelta(days=step)
    return cells


def _validated_cells(config: EvalConfig) -> list[tuple[str, str]]:
    cells = build_cells(config.symbols, config.start, config.end, config.every_days)
    if not cells:
        raise ValueError("the grid is empty")
    if len(cells) > MAX_CELLS:
        raise ValueError(f"grid has {len(cells)} cells; the cap is {MAX_CELLS}")
    return cells


def _snapshot_prompts() -> dict:
    from .debate import BEAR_SYSTEM, BULL_SYSTEM, MANAGER_SYSTEM
    from .prompts import prompt_registry

    registry = prompt_registry()
    snapshot = {}
    for role, fallback in (("bull", BULL_SYSTEM), ("bear", BEAR_SYSTEM), ("manager", MANAGER_SYSTEM)):
        rendered = registry.render(f"debate.{role}")
        body = rendered.text or fallback
        snapshot[role] = {
            "prompt_id": rendered.prompt_id, "version": rendered.version if rendered.text else 0,
            "sha256": sha256(body.encode()).hexdigest(), "body": body,
        }
    return snapshot


# --------------------------------------------------------------------------- store


class EvalStore:
    """The grid, its cells and their scores. One row per cell; resumable by run id."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path is not None else None

    @contextmanager
    def _open(self) -> Iterator[Any]:
        target = db.database_target(self.db_path).describe()
        if target not in _ready_targets:
            with _lock:
                if target not in _ready_targets:
                    with db.connect(self.db_path) as conn:
                        db.init_schema(conn)
                    _ready_targets.add(target)
        with db.connect(self.db_path) as conn:
            yield conn

    def create_run(
        self, config: EvalConfig, cells: list[tuple[str, str]], owner: str = ""
    ) -> str:
        run_id = f"ev-{uuid.uuid4().hex[:10]}"
        config_doc = {**config.to_dict(), "prompt_snapshot": _snapshot_prompts()}
        with self._open() as conn:
            conn.execute(
                """
                INSERT INTO agent_eval_runs
                    (run_id, created_at, status, config, summary, owner_user)
                VALUES (:id, :now, 'queued', :config, '{}', :owner)
                """,
                {
                    "id": run_id,
                    "now": time.time(),
                    "config": json.dumps(config_doc),
                    "owner": str(owner or ""),
                },
            )
            for seq, (symbol, when) in enumerate(cells):
                conn.execute(
                    """
                    INSERT INTO agent_eval_cells
                        (run_id, seq, symbol, decision_date, status)
                    VALUES (:run_id, :seq, :symbol, :when, 'pending')
                    """,
                    {"run_id": run_id, "seq": seq, "symbol": symbol, "when": when},
                )
        return run_id

    def set_status(self, run_id: str, status: str, summary: dict | None = None) -> None:
        fields = "status = :status, finished_at = :now"
        params: dict[str, Any] = {"id": run_id, "status": status, "now": time.time()}
        if summary is not None:
            fields += ", summary = :summary"
            params["summary"] = json.dumps(summary)
        with self._open() as conn:
            conn.execute(f"UPDATE agent_eval_runs SET {fields} WHERE run_id = :id", params)

    def pending_cells(self, run_id: str) -> list[dict]:
        with self._open() as conn:
            rows = conn.execute(
                """
                SELECT run_id, seq, symbol, decision_date, status, stance, side, confidence, evidence_sha
                FROM agent_eval_cells
                WHERE run_id = :id AND status IN ('pending', 'pending_future')
                ORDER BY seq
                """,
                {"id": run_id},
            ).fetchall()
        return [dict(row) for row in rows]

    def save_cell(self, run_id: str, seq: int, **fields: Any) -> None:
        with self._open() as conn:
            self._write_cell(conn, run_id, seq, fields)

    @staticmethod
    def _write_cell(conn, run_id: str, seq: int, fields: dict, *, settle: bool = False) -> int:
        allowed = (
            "status", "stance", "side", "confidence", "entry_date", "entry_price",
            "exit_date", "exit_price", "forward_pct", "benchmark", "benchmark_pct",
            "alpha_pct", "hit", "error", "evidence_sha",
        )
        sets, params = [], {"run_id": run_id, "seq": seq}
        for key in allowed:
            if key in fields:
                sets.append(f"{key} = :{key}")
                params[key] = fields[key]
        if not sets:
            return 0
        guard = (
            " AND status = 'pending_future' AND EXISTS "
            "(SELECT 1 FROM agent_eval_runs WHERE run_id = :run_id AND status = 'done')"
            if settle else ""
        )
        return conn.execute(
            f"UPDATE agent_eval_cells SET {', '.join(sets)} WHERE run_id = :run_id AND seq = :seq{guard}", params,
        ).rowcount

    def record_settlements(self, run_id: str, outcomes: list[tuple[int, dict]]) -> int:
        """Update pending cells and the run summary in the same transaction."""
        if not outcomes:
            return 0
        with self._open() as conn:
            count = sum(self._write_cell(conn, run_id, seq, fields, settle=True) for seq, fields in outcomes)
            if count:
                rows = conn.execute("SELECT * FROM agent_eval_cells WHERE run_id = :id", {"id": run_id}).fetchall()
                conn.execute("UPDATE agent_eval_runs SET summary = :summary WHERE run_id = :id", {
                    "id": run_id, "summary": json.dumps(summarise([dict(row) for row in rows])),
                })
        return count

    def cells(self, run_id: str) -> list[dict]:
        with self._open() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_eval_cells WHERE run_id = :id ORDER BY seq", {"id": run_id}
            ).fetchall()
        return [dict(row) for row in rows]

    def run(self, run_id: str, *, include_prompt_bodies: bool = False) -> dict | None:
        with self._open() as conn:
            row = conn.execute(
                "SELECT * FROM agent_eval_runs WHERE run_id = :id", {"id": run_id}
            ).fetchone()
        if row is None:
            return None
        return _run_document(row, include_prompt_bodies=include_prompt_bodies)

    def runs(self, limit: int = 20, scope: str | None = None) -> list[dict]:
        where = ""
        params: dict[str, Any] = {"n": max(1, min(int(limit), 100))}
        if scope is not None:
            from ..core.accounts import owner_where

            clause, extra = owner_where(scope, "owner_user")
            if clause:
                where = f" WHERE {clause}"
                params.update(extra)
        with self._open() as conn:
            rows = conn.execute(
                "SELECT run_id, created_at, finished_at, status, config, summary, owner_user "
                f"FROM agent_eval_runs{where} ORDER BY created_at DESC LIMIT :n",
                params,
            ).fetchall()
        return [_run_document(row) for row in rows]


def _run_document(row, *, include_prompt_bodies: bool = False) -> dict:
    data = dict(row)
    config = _json_or_empty(data["config"])
    snapshot = config.pop("prompt_snapshot", {})
    data["config"] = config
    data["summary"] = _json_or_empty(data["summary"])
    data["prompts"] = {
        role: {key: value for key, value in record.items() if include_prompt_bodies or key != "body"}
        for role, record in snapshot.items()
    }
    return data


def _json_or_empty(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    try:
        loaded = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


# ------------------------------------------------------------------------- scoring


def _bars(symbol: str, start: str, end: str):
    """Daily bars for scoring. Uses the local cache and fetches once if the range is new."""
    from .tools._base import _load

    return _load(symbol, start, end)


def score_cell(
    symbol: str,
    decision_date: str,
    side: int,
    *,
    horizon_days: int = DEFAULT_HORIZON,
    benchmark: str = "",
    bars: Callable | None = None,
) -> dict[str, Any]:
    """Score one dated directional call. Never raises; returns a status + numbers."""
    from .. import universe

    load_bars = bars or _bars
    decision = date.fromisoformat(decision_date[:10])
    # Enough forward room for the horizon, and enough backward room for a 20-day ATR.
    forward_end = (decision + timedelta(days=horizon_days * 3 + 20)).isoformat()
    back_start = (decision - timedelta(days=30)).isoformat()
    bench = benchmark.strip() or REGION_BENCHMARK.get(
        universe.build_universe().get(symbol, {}).get("region", "US"), "SPY"
    )
    # Scoring SPY against SPY is degenerate: a directional call would score 0 and a mixed
    # call would score -return. When the symbol IS the benchmark, compare to cash instead.
    self_benchmark = bench.upper() == symbol.upper()

    def _prices(frame, entry_date: str, exit_date: str) -> tuple[float, float] | None:
        closes = {index.date().isoformat(): float(value) for index, value in frame["Close"].items()}
        first, last = closes.get(entry_date), closes.get(exit_date)
        if first is None or last is None or not all(math.isfinite(value) and value > 0 for value in (first, last)):
            return None
        return first, last

    def _round_trip(sym: str) -> dict[str, Any]:
        frame = load_bars(sym, back_start, forward_end)
        if frame is None or frame.empty:
            return {"status": "pending_future"}
        ahead = frame[frame.index > str(decision)]
        if len(ahead) <= horizon_days:
            return {"status": "pending_future"}
        entry_date = str(ahead.index[0].date())
        exit_date = str(ahead.index[horizon_days].date())
        prices = _prices(ahead, entry_date, exit_date)
        if prices is None:
            raise ValueError("Decision entry or exit close is unavailable.")
        entry_price, exit_price = prices
        return {
            "status": "ok",
            "entry_date": entry_date,
            "entry_price": round(entry_price, 4),
            "exit_date": exit_date,
            "exit_price": round(exit_price, 4),
            "return_pct": 100.0 * (exit_price / entry_price - 1.0),
        }

    try:
        own = _round_trip(symbol)
        if own["status"] != "ok":
            return own
        forward_pct = own.pop("return_pct")
        own["forward_pct"] = round(forward_pct, 3)
        benchmark_return = 0.0
        if not self_benchmark:
            try:
                benchmark_prices = _prices(load_bars(bench, back_start, forward_end), own["entry_date"], own["exit_date"])
            except Exception:  # noqa: BLE001
                benchmark_prices = None
            benchmark_return = (100.0 * (benchmark_prices[1] / benchmark_prices[0] - 1.0)
                                if benchmark_prices else None)
        if benchmark_return is None:
            return {
                **own,
                "benchmark": bench,
                "benchmark_pct": None,
                "alpha_pct": None,
                "hit": None,
                "error": "Benchmark close unavailable on an exact entry or exit session.",
            }
        strategy = side * forward_pct
        alpha = strategy - benchmark_return
        hit = None
        if side != 0:
            hit = (forward_pct - benchmark_return) * side > 0
        return {
            **own,
            "strategy_pct": round(strategy, 3),
            "benchmark": "CASH" if self_benchmark else bench,
            "benchmark_pct": round(benchmark_return, 3),
            "alpha_pct": round(alpha, 3),
            "hit": hit,
        }
    except Exception as exc:  # noqa: BLE001 - a bad cell is data, not a crash
        return {"status": "error", "error": str(exc)[:300]}


# ---------------------------------------------------------------------- deciding


def evidence_pack(symbol: str, decision_date: str) -> tuple[str, str]:
    """A compact, dated evidence block for the debate. Returns (text, sha16)."""
    from ..core.redact import key_id  # a stable hash helper that never leaks a value
    from .tools.technicals import technicals_snapshot

    snap = technicals_snapshot(symbol, as_of=decision_date)
    rows = {row["name"]: row for row in snap.get("indicators", [])}
    keep = ("rsi_14", "macd_hist", "adx_14", "atr_pct", "mom_63", "mom_252", "bb_percent_b", "cmf_20")
    picks = {name: rows.get(name, {}).get("value") for name in keep if name in rows}
    lines = [
        f"# {symbol} on {decision_date}",
        f"Regime: {snap['regime']['trend']} / {snap['regime']['direction']}; "
        f"ADX {snap['regime']['adx']}; choppiness {snap['regime']['choppiness']}; "
        f"realized vol {snap['regime']['volatility_pct']}%.",
        f"Close {snap['levels']['close']}; ATR {snap['levels']['atr']} "
        f"({snap['levels']['atr_pct']}%); 20d support {snap['levels']['support_20d']}, "
        f"resistance {snap['levels']['resistance_20d']}.",
        "Indicators: " + ", ".join(f"{k}={v}" for k, v in picks.items() if v is not None),
        "Scorecard (-1..+1): " + ", ".join(
            f"{k}={v}" for k, v in snap.get("scorecard", {}).items() if isinstance(v, (int, float))
        ),
        "Only the data above is available. No news, no fundamentals.",
    ]
    text = "\n".join(lines)
    return text, key_id(text)


def _debate_decision(evidence: str, client: Any, rounds: int, system_prompts: dict[str, str]) -> dict[str, Any]:
    """One decision from the debate prompts. Maps a stance to a side."""
    from .debate import run_debate

    result = run_debate(client, evidence, {"title": "evaluation cell", "objective": evidence[:200]}, [],
                        rounds=rounds, system_prompts=system_prompts)
    stance = str(result.get("stance") or "mixed").lower()
    side = {"bullish": 1, "bearish": -1}.get(stance, 0)
    return {
        "stance": stance if stance in ("bullish", "bearish", "mixed") else "mixed",
        "side": side,
        "confidence": result.get("confidence_delta", 0.0),
        "rounds": result.get("rounds", 0),
        "error": result.get("error", ""),
    }


# ----------------------------------------------------------------------- running

Decide = Callable[[str, Any], dict[str, Any]]


def run_eval(
    config: EvalConfig,
    *,
    client: Any | None = None,
    decide: Decide | None = None,
    store: EvalStore | None = None,
    run_id: str = "",
    progress: Callable[[int, int], None] | None = None,
    owner: str = "",
) -> dict[str, Any]:
    """Run (or resume) a grid. Returns the run document with its cells and summary."""
    store = store or EvalStore()
    cells = _validated_cells(config)
    resuming = bool(run_id)
    if not run_id:
        run_id = store.create_run(config, cells, owner=owner)
    existing = store.run(run_id, include_prompt_bodies=True)
    if existing is None:
        raise ValueError(f"no such eval run: {run_id}")
    if existing["config"] != config.to_dict():
        raise ValueError("the evaluation configuration changed; start a new evaluation")
    if resuming and not store.cells(run_id):
        raise ValueError("the saved grid is empty; start a new evaluation")
    system_prompts = {role: record["body"] for role, record in existing["prompts"].items()}

    store.set_status(run_id, "running")
    pending = store.pending_cells(run_id)
    total = len(pending)
    for index, cell in enumerate(pending, start=1):
        seq, symbol, when = cell["seq"], cell["symbol"], cell["decision_date"]
        try:
            if cell["status"] == "pending_future" and cell["side"] is not None and cell["evidence_sha"]:
                sha = cell["evidence_sha"]
                decision = {key: cell[key] for key in ("stance", "side", "confidence")}
            else:
                evidence, sha = evidence_pack(symbol, when)
                if decide is None and client is None:
                    from .config import AgentConfig
                    from .llm import make_client

                    client = make_client(AgentConfig())
                decision = decide(evidence, client) if decide else _debate_decision(evidence, client, config.rounds, system_prompts)
            if decision.get("error"):
                store.save_cell(
                    run_id, seq, status="error", evidence_sha=sha,
                    error=str(decision["error"])[:300],
                )
            else:
                scored = score_cell(
                    symbol,
                    when,
                    int(decision.get("side") or 0),
                    horizon_days=config.horizon_days,
                    benchmark=config.benchmark,
                )
                fields = {
                    "stance": decision.get("stance", "mixed"),
                    "side": int(decision.get("side") or 0),
                    "confidence": decision.get("confidence"),
                    "evidence_sha": sha,
                    **scored,
                }
                # `score_cell` emits forward_pct; keep the old name working if it reappears.
                if "return_pct" in fields and "forward_pct" not in fields:
                    fields["forward_pct"] = fields.pop("return_pct")
                fields["status"] = "scored" if scored.get("status") == "ok" else scored.get("status", "error")
                store.save_cell(run_id, seq, **fields)
        except Exception as exc:  # noqa: BLE001
            store.save_cell(run_id, seq, status="error", error=str(exc)[:300])
        if progress is not None:
            try:
                progress(index, total)
            except Exception:  # noqa: BLE001
                pass

    summary = summarise(store.cells(run_id))
    store.set_status(run_id, "done", summary=summary)
    run = store.run(run_id) or {}
    run["cells"] = store.cells(run_id)
    return run


def summarise(cells: list[dict]) -> dict[str, Any]:
    """Counts, hit rate and alpha, overall and by stance. Pending cells are counted."""
    scored = [c for c in cells if c.get("status") == "scored" and c.get("alpha_pct") is not None]
    hits = [c for c in scored if c.get("hit") is True or c.get("hit") == 1]
    with_direction = [c for c in scored if (c.get("side") or 0) != 0]
    alphas = [float(c["alpha_pct"]) for c in scored]
    pending = [c for c in cells if c.get("status") in ("pending", "pending_future")]
    errors = [c for c in cells if c.get("status") == "error"]
    by_stance: dict[str, dict[str, Any]] = {}
    for cell in scored:
        key = str(cell.get("stance") or "mixed")
        bucket = by_stance.setdefault(key, {"n": 0, "hits": 0, "alpha_sum": 0.0})
        bucket["n"] += 1
        bucket["hits"] += 1 if cell.get("hit") in (True, 1) else 0
        bucket["alpha_sum"] += float(cell["alpha_pct"])
    for bucket in by_stance.values():
        bucket["hit_rate_pct"] = round(100.0 * bucket["hits"] / bucket["n"], 1) if bucket["n"] else None
        bucket["avg_alpha_pct"] = round(bucket["alpha_sum"] / bucket["n"], 3) if bucket["n"] else None
        bucket.pop("alpha_sum", None)
    return {
        "cells": len(cells),
        "scored": len(scored),
        "benchmark_unavailable": sum(c.get("status") == "scored" and c.get("benchmark_pct") is None for c in cells),
        "pending": len(pending),
        "errors": len(errors),
        "directional": len(with_direction),
        "hit_rate_pct": round(100.0 * len(hits) / len(with_direction), 1) if with_direction else None,
        "avg_alpha_pct": round(sum(alphas) / len(alphas), 3) if alphas else None,
        "median_alpha_pct": round(sorted(alphas)[len(alphas) // 2], 3) if alphas else None,
        "by_stance": by_stance,
        "note": (
            "alpha = side x return - benchmark return: sitting out (a mixed call) costs the "
            "benchmark's move, which is the honest opportunity cost. A grid is a sample: read "
            "the hit rate with its cell count, not on its own."
        ),
    }


def compare_outcomes(baseline: list[dict], candidate: list[dict]) -> dict:
    """Compare only uniquely paired outcomes with identical inputs and scoring windows."""

    def by_decision(cells: list[dict]):
        index = defaultdict(list)
        for cell in cells:
            index[(cell["symbol"], cell["decision_date"])].append(cell)
        return index

    left, right = by_decision(baseline), by_decision(candidate)
    window = ("entry_date", "exit_date", "entry_price", "exit_price", "forward_pct", "benchmark", "benchmark_pct")
    pairs = []
    for symbol, day in sorted(left.keys() | right.keys()):
        a, b = left.get((symbol, day), []), right.get((symbol, day), [])
        row = {"symbol": symbol, "decision_date": day}
        if len(a) > 1 or len(b) > 1:
            row["status"] = "duplicate"
        elif not a or not b:
            row["status"] = "unpaired"
        else:
            first, second = a[0], b[0]
            if any(item["status"] != "scored" or item.get("alpha_pct") is None for item in (first, second)):
                row["status"] = "unscored"
            elif not first.get("evidence_sha") or first["evidence_sha"] != second.get("evidence_sha"):
                row["status"] = "different_evidence"
            elif any(first.get(key) is None or first[key] != second.get(key) for key in window):
                row["status"] = "different_outcome"
            else:
                row.update(status="matched", baseline_alpha=first["alpha_pct"], candidate_alpha=second["alpha_pct"],
                           delta_pp=round(second["alpha_pct"] - first["alpha_pct"], 3))
        pairs.append(row)
    matched = [row for row in pairs if row["status"] == "matched"]
    n = len(matched)
    counts = Counter(row["status"] for row in pairs if row["status"] != "matched")
    return {
        "matched": n,
        "exclusions": dict(counts),
        "baseline_mean_alpha": round(sum(row["baseline_alpha"] for row in matched) / n, 3) if n else None,
        "candidate_mean_alpha": round(sum(row["candidate_alpha"] for row in matched) / n, 3) if n else None,
        "mean_delta_pp": round(sum(row["delta_pp"] for row in matched) / n, 3) if n else None,
        "pairs": pairs,
    }


def settle_outcomes(store: EvalStore, run: dict) -> int:
    """Score saved decisions when their complete outcome is present in the local cache."""
    from ..data.local_cache import LocalCache
    from ..data.market_hours import latest_completed_session_date

    cache = LocalCache()
    cutoff = latest_completed_session_date().isoformat()

    def completed_bars(symbol: str, start: str, end: str):
        return cache.load(symbol, start, min(end, cutoff))

    config = run["config"]
    outcomes = []
    for cell in store.pending_cells(run["run_id"]):
        if cell["status"] != "pending_future" or cell["side"] is None or not cell["evidence_sha"]:
            continue
        outcome = score_cell(
            cell["symbol"], cell["decision_date"], cell["side"], horizon_days=config["horizon_days"],
            benchmark=config["benchmark"], bars=completed_bars,
        )
        if outcome["status"] == "ok" and outcome.get("alpha_pct") is not None:
            outcomes.append((cell["seq"], {**outcome, "status": "scored", "error": None}))
    return store.record_settlements(run["run_id"], outcomes)


def start_eval(config: EvalConfig, *, store: EvalStore | None = None, owner: str = "") -> str:
    """Create the run and execute it on a daemon thread; returns the run id."""
    store = store or EvalStore()
    run_id = store.create_run(config, _validated_cells(config), owner=owner)

    def _work() -> None:
        try:
            run_eval(config, store=store, run_id=run_id, owner=owner)
        except Exception as exc:  # noqa: BLE001
            log.warning("eval run %s failed: %s", run_id, exc)
            store.set_status(run_id, "error", summary={"error": str(exc)[:300]})

    thread = threading.Thread(target=_work, name=f"eval-{run_id}", daemon=True)
    thread.start()
    return run_id


__all__ = [
    "DEFAULT_HORIZON",
    "EvalConfig",
    "EvalStore",
    "build_cells",
    "evidence_pack",
    "run_eval",
    "score_cell",
    "start_eval",
    "summarise",
]
