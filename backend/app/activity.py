"""Unified activity log — aggregates every persistent activity source into one
chronological feed for the detailed log page (feature: very detailed log).

Sources covered (all JSON-safe, never 500s):
- research sessions: SessionStore events + steps + lifecycle
- connectivity: ConnectivityMonitor ring + JSONL tail
- alerts: AlertStore fired events + active alerts
- experiments: ExperimentStore records (agent + user)
- journal: TradeJournal entries
- plans: PlanStore creations
- runs: RunStore saved backtests
- data: digest / scans are ephemeral — not persisted, so not included
- audit ledger: every LLM call, every outbound API call, every trade decision
  (see app/audit/). This is what makes the feed a record of what the desk *did*
  rather than only what it produced: the request that was sent, what it cost, how
  long it took, and why a trade decision was reached. Entries deep-link into /audit,
  where the raw request/response bodies live — this feed reads metadata only, never
  a body column, so it stays cheap.

All timestamps are epoch seconds (float). The endpoint never raises — each
source is isolated in its own try/except so a corrupt file can't break the feed.
"""

from __future__ import annotations

import json
import time
from typing import Any

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ts(v: Any) -> float:
	try:
		f = float(v)
		if f != f or f in (float("inf"), float("-inf")):
			return 0.0
		return f
	except Exception:
		return 0.0


def _fmt_ts(ts: float) -> str:
	try:
		import datetime
		return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
	except Exception:
		return str(ts)


LEVEL_MAP = {
	"error": "error",
	"rate_limit": "warning",
	"gate": "warning",
	"sched": "info",
	"start": "info",
	"llm": "info",
	"tool": "info",
	"result": "info",
	"report": "success",
	"plan": "success",
	"provenance": "info",
	"critique": "info",
	"lint": "info",
	"summary": "info",
	"fetch_fail": "error",
	"recovered": "success",
	"probe": "info",
}


def _level(t: str) -> str:
	return LEVEL_MAP.get(t, "info")


def _safe_detail(text: Any, limit: int = 500) -> str:
	s = str(text or "")
	if len(s) > limit:
		return s[:limit] + "…"
	return s


# ---------------------------------------------------------------------------
# Collectors — each returns list[dict] with keys {id, ts, category, type, level, title, detail, meta, link}
# ---------------------------------------------------------------------------

def _research_entries(limit_sessions: int = 80, events_per_session: int = 25) -> list[dict]:
	try:
		from .agent.store import session_store
		store = session_store()
		summaries = store.list()
	except Exception:
		return []
	out: list[dict] = []
	# summaries are already sorted newest-first by updated_at; cap for perf
	for s in summaries[:limit_sessions]:
		sid = str(s.get("id") or "")
		title = str(s.get("title") or "Untitled research")
		created = _ts(s.get("created_at"))
		updated = _ts(s.get("updated_at"))
		status = str(s.get("status") or "")
		provider = str(s.get("provider") or "")
		# session lifecycle entry
		if created:
			out.append({
				"id": f"research-{sid}-created",
				"ts": created,
				"category": "research",
				"type": "session_created",
				"level": "info",
				"title": title,
				"detail": _safe_detail(f"Session created — status {status} · provider {provider or '—'}", 300),
				"meta": {"session_id": sid, "status": status, "provider": provider, "kind": s.get("kind", "")},
				"link": f"/research?session={sid}",
			})
		# load full doc for events/steps
		try:
			full = store.get(sid)
			if not full:
				continue
			events = full.get("events") if isinstance(full.get("events"), list) else []
			steps = full.get("steps") if isinstance(full.get("steps"), list) else []
			# emit events (newest last in file, take tail)
			for ev in events[-events_per_session:]:
				ts = _ts(ev.get("ts"))
				if not ts:
					ts = updated or created
				etype = str(ev.get("type") or "event")
				msg = _safe_detail(ev.get("message") or "", 600)
				out.append({
					"id": f"research-{sid}-ev-{ts}-{etype}",
					"ts": ts,
					"category": "research",
					"type": etype,
					"level": _level(etype),
					"title": f"{title} · {etype}",
					"detail": msg,
					"meta": {"session_id": sid, "status": status, "provider": provider, "event_type": etype},
					"link": f"/research?session={sid}",
				})
			# emit steps as tool activity
			for st in steps[-events_per_session:]:
				ts = _ts(st.get("time") or st.get("ts"))
				if not ts:
					ts = updated or created
				tool = str(st.get("tool") or "?")
				ok = bool(st.get("ok", True))
				dur = st.get("duration_s")
				summary = _safe_detail(st.get("summary") or json.dumps(st.get("args") or {}, default=str)[:400], 500)
				out.append({
					"id": f"research-{sid}-step-{st.get('step_id') or ts}",
					"ts": ts,
					"category": "research",
					"type": "tool",
					"level": "success" if ok else "error",
					"title": f"{title} · {tool}",
					"detail": summary,
					"meta": {"session_id": sid, "tool": tool, "ok": ok, "duration_s": dur, "step_id": st.get("step_id", "")},
					"link": f"/research?session={sid}",
				})
		except Exception:
			continue
	return out


def _connectivity_entries(limit: int = 100) -> list[dict]:
	try:
		from .data.connectivity import get_monitor
		mon = get_monitor()
		events = mon.recent_events(limit)
	except Exception:
		return []
	out: list[dict] = []
	for ev in events:
		ts = _ts(ev.get("ts"))
		if not ts:
			continue
		event = str(ev.get("event") or "probe")
		state = str(ev.get("state") or "")
		detail = _safe_detail(ev.get("detail") or "", 500)
		lat = ev.get("latency_ms")
		out.append({
			"id": f"conn-{ts}-{event}",
			"ts": ts,
			"category": "system",
			"type": event,
			"level": _level(event),
			"title": f"Connectivity · {event} ({state})",
			"detail": f"{detail} — {lat}ms" if lat is not None else detail,
			"meta": {"state": state, "latency_ms": lat, "endpoints": ev.get("detail", "")},
			"link": "/",
		})
	return out


def _alert_entries(limit: int = 100) -> list[dict]:
	try:
		from .data.alerts import alert_store
		store = alert_store()
		events = store.events()
		alerts = store.list()
	except Exception:
		return []
	out: list[dict] = []
	for ev in events[:limit]:
		ts = _ts(ev.get("ts"))
		if not ts:
			continue
		sym = str(ev.get("symbol") or "")
		detail = _safe_detail(ev.get("detail") or "", 400)
		price = ev.get("price")
		out.append({
			"id": f"alert-fired-{ts}-{sym}",
			"ts": ts,
			"category": "alert",
			"type": "alert_fired",
			"level": "warning",
			"title": f"Alert fired · {sym}",
			"detail": f"{detail} @ {price}" if price is not None else detail,
			"meta": {"symbol": sym, "condition": ev.get("condition"), "value": ev.get("value"), "price": price},
			"link": "/market",
		})
	for a in alerts[:limit]:
		ts = _ts(a.get("created_at"))
		if not ts:
			continue
		out.append({
			"id": f"alert-created-{a.get('id')}",
			"ts": ts,
			"category": "alert",
			"type": "alert_created",
			"level": "info",
			"title": f"Alert created · {a.get('symbol', '')}",
			"detail": _safe_detail(f"{a.get('condition')} {a.get('value')} — {a.get('label','')}", 300),
			"meta": {"alert_id": a.get("id"), "symbol": a.get("symbol"), "condition": a.get("condition"), "enabled": a.get("enabled")},
			"link": "/market",
		})
	return out


def _experiment_entries(limit: int = 200) -> list[dict]:
	try:
		from .agent.experiments import experiment_store
		items = experiment_store().list(limit=limit)
	except Exception:
		return []
	out: list[dict] = []
	for e in items:
		ts = _ts(e.get("ts"))
		if not ts:
			continue
		tool = str(e.get("tool") or "experiment")
		sym = str(e.get("symbol") or "")
		strat = str(e.get("strategy") or "")
		metrics = e.get("metrics") if isinstance(e.get("metrics"), dict) else {}
		detail = ""
		if metrics:
			parts = []
			for k in ("sharpe", "total_return", "cagr", "max_drawdown", "win_rate", "num_trades"):
				if k in metrics and metrics[k] is not None:
					v = metrics[k]
					parts.append(f"{k}={round(float(v),3) if isinstance(v,(int,float)) else v}")
			detail = ", ".join(parts)
		title = f"Experiment · {tool}"
		if sym:
			title += f" · {sym}"
		if strat:
			title += f" · {strat}"
		out.append({
			"id": f"exp-{e.get('id')}",
			"ts": ts,
			"category": "experiment",
			"type": tool,
			"level": "success" if metrics else "info",
			"title": title,
			"detail": _safe_detail(detail or str(e.get("strategy_params") or "")[:300], 400),
			"meta": {"experiment_id": e.get("id"), "symbol": sym, "strategy": strat, "source": e.get("source"), "metrics": metrics, "session_id": e.get("session_id","")},
			"link": "/experiments",
		})
	return out


def _journal_entries(limit: int = 100) -> list[dict]:
	try:
		from .agent.journal import trade_journal
		items = trade_journal().list()
	except Exception:
		return []
	out: list[dict] = []
	for t in items[:limit]:
		ts = _ts(t.get("ts"))
		if not ts:
			try:
				import datetime
				ts = datetime.datetime.strptime(str(t.get("date") or ""), "%Y-%m-%d").timestamp()
			except Exception:
				continue
		sym = str(t.get("symbol") or "")
		pnl = t.get("pnl")
		level = "success" if isinstance(pnl,(int,float)) and pnl > 0 else ("error" if isinstance(pnl,(int,float)) and pnl < 0 else "info")
		detail = f"{t.get('side','')} {t.get('qty','')} {sym} {t.get('entry','')}→{t.get('exit','')} PnL {pnl}"
		if t.get("r_multiple") is not None:
			detail += f" · R {t.get('r_multiple')}"
		if t.get("setup"):
			detail += f" · setup {t.get('setup')}"
		out.append({
			"id": f"journal-{t.get('id')}",
			"ts": ts,
			"category": "journal",
			"type": "trade",
			"level": level,
			"title": f"Journal · {sym} · {t.get('side','')}",
			"detail": _safe_detail(detail, 400),
			"meta": {"trade_id": t.get("id"), "symbol": sym, "pnl": pnl, "r_multiple": t.get("r_multiple"), "setup": t.get("setup"), "instrument": t.get("instrument")},
			"link": "/journal",
		})
	return out


def _plan_entries(limit: int = 50) -> list[dict]:
	try:
		from .agent.plan import plan_store
		items = plan_store().list(limit=limit)
	except Exception:
		return []
	out: list[dict] = []
	for p in items:
		ts = _ts(p.get("ts") or p.get("run_finished_at") or p.get("run_started_at"))
		if not ts:
			continue
		kind = str(p.get("kind") or "plan")
		out.append({
			"id": f"plan-{p.get('id')}",
			"ts": ts,
			"category": "plan",
			"type": kind,
			"level": "success",
			"title": str(p.get("title") or f"Plan {p.get('id')}"),
			"detail": _safe_detail(f"{p.get('n_ideas',0)} ideas · {p.get('report_preview','')[:200]}", 400),
			"meta": {"plan_id": p.get("id"), "symbol": p.get("symbol",""), "n_ideas": p.get("n_ideas"), "session_id": p.get("session_id","")},
			"link": f"/plans/{p.get('id')}",
		})
	return out


def _run_entries(limit: int = 100) -> list[dict]:
	try:
		from .engine.runstore import RunStore
		items = RunStore().list()
	except Exception:
		return []
	out: list[dict] = []
	for r in items[:limit]:
		ts = _ts(r.get("saved_at"))
		if not ts:
			continue
		sym = str(r.get("symbol") or "")
		strat = str(r.get("strategy") or "")
		metrics = r.get("metrics") if isinstance(r.get("metrics"), dict) else {}
		detail = ""
		if metrics:
			parts = []
			for k in ("sharpe","total_return","max_drawdown","num_trades"):
				if k in metrics and metrics[k] is not None:
					parts.append(f"{k}={metrics[k]}")
			detail = ", ".join(parts)
		out.append({
			"id": f"run-{r.get('id')}",
			"ts": ts,
			"category": "run",
			"type": "backtest",
			"level": "info",
			"title": f"Backtest · {sym} · {strat}" if sym or strat else f"Backtest · {r.get('name','')}",
			"detail": _safe_detail(detail, 400),
			"meta": {"run_id": r.get("id"), "symbol": sym, "strategy": strat, "metrics": metrics, "has_equity": r.get("has_equity", False)},
			"link": "/runs",
		})
	return out


def _blotter_entries(limit: int = 100) -> list[dict]:
	"""Live blotter orders — best-effort, never blocks the feed."""
	try:
		from .blotter import blotter as blotter_fn
		res = blotter_fn(limit=limit)
		orders = res.get("orders") if isinstance(res.get("orders"), list) else []
	except Exception:
		return []
	out: list[dict] = []
	for o in orders:
		# blotter orders have submitted_at / filled_at strings — parse to epoch if possible
		ts_raw = o.get("submitted_at") or o.get("filled_at") or o.get("created")
		ts = 0.0
		if isinstance(ts_raw, (int, float)):
			ts = float(ts_raw)
		else:
			try:
				import datetime
				# try ISO parse
				s = str(ts_raw).replace("Z", "+00:00")
				ts = datetime.datetime.fromisoformat(s).timestamp()
			except Exception:
				ts = time.time()
		sym = str(o.get("symbol") or "")
		status = str(o.get("status") or "")
		level = "success" if status == "filled" else ("warning" if status in ("partial","working") else "info")
		out.append({
			"id": f"blotter-{o.get('id')}",
			"ts": ts,
			"category": "blotter",
			"type": "order",
			"level": level,
			"title": f"Order · {sym} · {o.get('side','')} {o.get('qty','')}",
			"detail": _safe_detail(f"{o.get('type','')} {status} · filled {o.get('filled_qty','')}/{o.get('qty','')} @ {o.get('avg_fill_price','') or o.get('filled_avg_price','')}", 400),
			"meta": {"order_id": o.get("id"), "symbol": sym, "side": o.get("side"), "status": status, "filled_qty": o.get("filled_qty")},
			"link": "/blotter",
		})
	return out


# ---------------------------------------------------------------------------
# Audit ledger (the transactional record of what the desk actually did)
# ---------------------------------------------------------------------------


def _audit_store_or_none():
    """The audit ledger, or None when it is unavailable/disabled.

    Resolved through ``current_store()`` rather than a module-level import: the
    package facade copies the function object, so an import-time binding freezes a
    pointer to the original singleton and silently ignores a later patch. That
    surfaces as an empty feed, not an error.
    """
    try:
        from .audit.store import current_store
        return current_store()
    except Exception:
        return None


def _audit_call_entries(limit: int = 150) -> list[dict]:
    """LLM calls — one entry per provider request, with cost and timing.

    A call is the single most useful thing to see in a chronological feed: it links
    the prompt, the model, what it cost and how long it took. Bodies are deliberately
    NOT read here (the store's list projection excludes them); the entry links to the
    inspector in /audit where the raw request/response live.
    """
    store = _audit_store_or_none()
    if store is None:
        return []
    try:
        rows = store.list_calls(limit=limit)
    except Exception:
        return []

    out: list[dict] = []
    for r in rows:
        ts = _ts(r.get("ts"))
        if not ts:
            continue
        ok = bool(r.get("ok"))
        role = str(r.get("role") or "llm")
        model = str(r.get("model") or "")
        provider = str(r.get("provider") or "")
        cost = r.get("cost_usd")
        tokens = r.get("tokens_total") or 0
        dur = r.get("duration_ms") or 0
        parts = [f"{provider}/{model}" if provider or model else "model?"]
        if r.get("attempt") and int(r.get("attempt") or 1) > 1:
            parts.append(f"attempt {r['attempt']}")
        if tokens:
            parts.append(f"{tokens} tok")
        if cost:
            parts.append(f"${float(cost):.4f}")
        if dur:
            parts.append(f"{int(dur)} ms")
        if r.get("finish_reason"):
            parts.append(str(r["finish_reason"]))
        if r.get("body_truncated"):
            parts.append("body truncated")
        if r.get("error"):
            parts.append(f"error: {r['error']}")
        title = f"LLM {role} · {model or provider or 'call'}"
        if r.get("prompt_id"):
            title += f" · {r['prompt_id']}"
            if r.get("prompt_version") is not None:
                title += f" v{r['prompt_version']}"
        out.append({
            "id": f"llmcall-{r.get('id')}",
            "ts": ts,
            "category": "audit",
            "type": "llm_call",
            "level": "info" if ok else "error",
            "title": title,
            "detail": _safe_detail(" · ".join(parts), 400),
            "meta": {
                "call_id": r.get("id"),
                "session_id": r.get("session_id"),
                "role": role,
                "provider": provider,
                "model": model,
                "status": r.get("status"),
                "ok": ok,
                "tokens_total": tokens,
                "cost_usd": cost,
                "duration_ms": dur,
                "finish_reason": r.get("finish_reason"),
                "tool_names": r.get("tool_names"),
                "prompt_id": r.get("prompt_id"),
                "prompt_version": r.get("prompt_version"),
                "redactions": r.get("redactions"),
            },
            # Deep-link straight to the call's inspector.
            "link": f"/audit?call={r.get('id')}",
        })
    return out


def _audit_http_entries(limit: int = 150) -> list[dict]:
    """Outbound API calls — news, quotes, macro, broker, search."""
    store = _audit_store_or_none()
    if store is None:
        return []
    try:
        rows = store.list_http(limit=limit)
    except Exception:
        return []

    out: list[dict] = []
    for r in rows:
        ts = _ts(r.get("ts"))
        if not ts:
            continue
        ok = bool(r.get("ok"))
        provider = str(r.get("provider") or "")
        kind = str(r.get("kind") or "")
        parts = [f"{r.get('method', 'GET')} {provider or r.get('host', '')}"]
        if r.get("status"):
            parts.append(f"HTTP {r['status']}")
        if r.get("response_bytes"):
            parts.append(f"{r['response_bytes']} B")
        if r.get("duration_ms"):
            parts.append(f"{int(r['duration_ms'])} ms")
        if r.get("from_cache"):
            parts.append("cache hit")
        if r.get("caller"):
            parts.append(f"by {r['caller']}")
        if r.get("error"):
            parts.append(f"error: {r['error']}")
        out.append({
            "id": f"audithttp-{r.get('id')}",
            "ts": ts,
            "category": "audit",
            "type": "api_call",
            "level": "info" if ok else "warning",
            "title": f"API {provider or r.get('host', '')} · {kind or 'call'}",
            "detail": _safe_detail(" · ".join(parts), 400),
            "meta": {
                "http_id": r.get("id"),
                "session_id": r.get("session_id"),
                "provider": provider,
                "kind": kind,
                "method": r.get("method"),
                "host": r.get("host"),
                "path": r.get("path"),
                "status": r.get("status"),
                "ok": ok,
                "caller": r.get("caller"),
                "duration_ms": r.get("duration_ms"),
                "response_bytes": r.get("response_bytes"),
                "from_cache": r.get("from_cache"),
                "redactions": r.get("redactions"),
            },
            "link": "/audit?tab=http",
        })
    return out


def _audit_decision_entries(limit: int = 100) -> list[dict]:
    """Trade decisions — the "why", which is the point of the whole ledger."""
    store = _audit_store_or_none()
    if store is None:
        return []
    try:
        rows = store.list_decisions(limit=limit)
    except Exception:
        return []

    out: list[dict] = []
    for r in rows:
        ts = _ts(r.get("ts"))
        if not ts:
            continue
        subject = str(r.get("subject") or "")
        kind = str(r.get("kind") or "decision")
        side = str(r.get("side") or "")
        instrument = str(r.get("instrument") or subject)
        outcome = str(r.get("outcome") or "")
        level = "info"
        if outcome in ("hit", "win", "correct"):
            level = "success"
        elif outcome in ("miss", "loss", "incorrect"):
            level = "warning"
        elif kind == "no_trade":
            level = "warning"
        # `reason` is the human sentence; `rationale` the longer form. Prefer reason.
        why = str(r.get("reason") or r.get("rationale") or "")
        parts = [p for p in (side, instrument) if p]
        if r.get("confidence") is not None:
            parts.append(f"conf {r['confidence']}")
        if r.get("sizing"):
            parts.append(f"size {r['sizing']}")
        if outcome:
            pct = r.get("outcome_pct")
            parts.append(f"outcome {outcome}" + (f" ({pct}%)" if pct is not None else ""))
        title = f"Decision · {kind} · {subject or instrument or 'unattributed'}"
        out.append({
            "id": f"decision-{r.get('id')}",
            "ts": ts,
            "category": "audit",
            "type": "decision",
            "level": level,
            "title": title,
            "detail": _safe_detail(" · ".join(parts) + (f" — {why}" if why else ""), 500),
            "meta": {
                "decision_id": r.get("id"),
                "session_id": r.get("session_id"),
                "plan_id": r.get("plan_id"),
                "kind": kind,
                "subject": subject,
                "side": side,
                "instrument": instrument,
                "confidence": r.get("confidence"),
                "sizing": r.get("sizing"),
                "risk_score": r.get("risk_score"),
                "reason": why,
                "outcome": outcome,
                "outcome_pct": r.get("outcome_pct"),
                "prompt_id": r.get("prompt_id"),
                "prompt_version": r.get("prompt_version"),
                "actor": r.get("actor"),
            },
            "link": "/audit?tab=decisions",
        })
    return out


# ---------------------------------------------------------------------------
# Public aggregation
# ---------------------------------------------------------------------------

def collect_activity(limit: int = 800) -> dict:
	"""Gather every source, sort newest-first, and cap to ``limit``.
	Returns {entries: [...], stats: {by_category, by_level, total, generated_at}}.
	All entries are JSON-safe.
	"""
	all_entries: list[dict] = []
	all_entries.extend(_research_entries())
	all_entries.extend(_connectivity_entries())
	all_entries.extend(_alert_entries())
	all_entries.extend(_experiment_entries())
	all_entries.extend(_journal_entries())
	all_entries.extend(_plan_entries())
	all_entries.extend(_run_entries())
	all_entries.extend(_blotter_entries())
	# The audit ledger: every LLM call, every outbound API call, every decision.
	# Without these the "detailed log" showed what the desk PRODUCED but not what it
	# actually did to produce it — the requests, the cost and the reasoning.
	all_entries.extend(_audit_call_entries())
	all_entries.extend(_audit_http_entries())
	all_entries.extend(_audit_decision_entries())

	# system synthetic entry: feed generation
	all_entries.append({
		"id": f"activity-generated-{time.time()}",
		"ts": time.time(),
		"category": "system",
		"type": "activity_feed",
		"level": "info",
		"title": "Activity feed generated",
		"detail": f"{len(all_entries)} entries aggregated from 11 sources",
		"meta": {},
		"link": "",
	})

	# sort newest first
	all_entries.sort(key=lambda e: e.get("ts") or 0, reverse=True)
	# dedupe by id keep first (newest)
	seen: set[str] = set()
	deduped: list[dict] = []
	for e in all_entries:
		i = e.get("id")
		if i in seen:
			continue
		seen.add(i)
		deduped.append(e)

	capped = deduped[: max(1, min(limit, 5000))]

	# stats over capped set
	by_category: dict[str, int] = {}
	by_level: dict[str, int] = {}
	by_type: dict[str, int] = {}
	for e in capped:
		# A reader is allowed to omit a field when the source does not carry it. Reading
		# them with `[]` meant one incomplete row turned the whole dashboard feed into a
		# 500 — every source's exception handling was wasted at the aggregation step.
		category = str(e.get("category") or "other")
		level = str(e.get("level") or "info")
		kind = str(e.get("type") or "event")
		by_category[category] = by_category.get(category, 0) + 1
		by_level[level] = by_level.get(level, 0) + 1
		by_type[kind] = by_type.get(kind, 0) + 1

	return {
		"entries": capped,
		"stats": {
			"total": len(capped),
			"total_all": len(deduped),
			"by_category": by_category,
			"by_level": by_level,
			"by_type": by_type,
			"generated_at": time.time(),
		},
	}
