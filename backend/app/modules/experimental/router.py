"""Extracted router module from app.main (disableable via AXIOM_DISABLED_MODULES)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse

from ...engine.engine import BacktestConfig, run_backtest
from ...schemas import ShortLocateRequest

log = logging.getLogger("axiom")
router = APIRouter()


def _m():
    """Lazy access to app.main shared runtime objects (avoids import cycles)."""
    from ... import main as _main
    return _main


def _f(val):
    return _m()._f(val)


def _clean(val):
    return _m()._clean(val)


def _owner_scope(request):
    return _m()._owner_scope(request)


def _current_user(request):
    return _m()._current_user(request)


# ---------------------------------------------------------------------------
# Voice briefing (feature #15): latest morning brief read aloud, hands-free.
# ---------------------------------------------------------------------------


def _voice_briefing_payload(force: bool = False) -> dict:
    """Run the voice briefing pipeline, never raising. Returns a JSON-safe
    dict: {ok, audio_url, format, brief_source, brief_date, note,
    text_preview}. plain calls serve cached audio; force=True re-synthesizes."""
    try:
        from ... import voice

        result = voice.briefing_audio(force=force)
    except Exception as exc:  # noqa: BLE001
        log.warning("Voice briefing failed: %s", exc)
        return {"ok": False, "audio_url": None, "format": None,
                "brief_source": None, "brief_date": None,
                "note": "Voice briefing unavailable.", "text_preview": None}
    return {
        "ok": bool(result.get("ok")),
        "audio_url": "/api/voice/briefing/audio" if result.get("ok") and result.get("audio_path") else None,
        "format": result.get("format"),
        "brief_source": result.get("brief_source"),
        "brief_date": result.get("brief_date"),
        "note": result.get("note"),
        "text_preview": result.get("text_preview"),
    }


@router.get("/api/voice/briefing")
def api_voice_briefing():
    """Voice briefing (#15): latest morning brief read aloud. Returns
    {ok, audio_url, format, brief_source, brief_date, note, text_preview};
    ok=false with a note when no brief or audio is available. Audio is cached
    per brief, so polling this endpoint does not re-run TTS (see /refresh)."""
    return _voice_briefing_payload()


@router.get("/api/voice/briefing/refresh")
@router.post("/api/voice/briefing/refresh")
def api_voice_briefing_refresh():
    """Re-synthesize the latest morning brief to audio (#15). Returns the
    same payload as GET /api/voice/briefing (fresh synthesis each call)."""
    return _voice_briefing_payload(force=True)


@router.get("/api/voice/briefing/audio")
def api_voice_briefing_audio():
    """Serve the synthesized briefing audio file (MP3/WAV), or 404 with JSON
    detail when no audio exists yet."""
    try:
        from ... import voice

        path = voice.audio_file_path()
    except Exception as exc:  # noqa: BLE001
        log.warning("Voice audio lookup failed: %s", exc)
        raise HTTPException(status_code=404, detail="No briefing audio available.")
    if path is None:
        raise HTTPException(status_code=404, detail="No briefing audio available (run the refresh endpoint first).")
    media_type = "audio/mpeg" if path.suffix.lower() == ".mp3" else "audio/wav"
    return FileResponse(path, media_type=media_type, filename=path.name)


# ---------------------------------------------------------------------------
# Short-locate & borrow tracker (feature #26)
# ---------------------------------------------------------------------------


@router.post("/api/shortlocate")
def api_shortlocate(req: ShortLocateRequest):
    """Short-locate & borrow check for a list of symbols (#26).

    Body {symbols: ["SPY","TSLA"], paper?: bool}. Returns per-symbol
    {symbol, shortable, borrow_fee_bp, recall_risk, reg_sho, note} plus a
    {locatable, hard_to_borrow, not_locateable} summary. Borrow fees are a
    documented realized-vol heuristic (labelled) — Alpaca's free tier has no
    real-time borrow data; shortable is the locate source of truth and recall
    risk is True when a name is not shortable. Never 500s: unconfigured or
    unreachable brokerage yields a graceful empty locate.
    """
    from ... import shortlocate

    try:
        return shortlocate.short_locate(req.symbols, req.paper)
    except Exception as exc:  # noqa: BLE001
        return {
            "symbols": [],
            "summary": {"locatable": 0, "hard_to_borrow": 0, "not_locateable": 0},
            "note": f"Short-locate failed: {exc}",
        }


@router.get("/api/shortlocate/{symbol}")
def api_shortlocate_symbol(symbol: str, paper: bool | None = Query(None)):
    """Single-symbol short-locate convenience wrapper around POST /api/shortlocate."""
    from ... import shortlocate

    try:
        return shortlocate.short_locate([symbol], paper)
    except Exception as exc:  # noqa: BLE001
        return {
            "symbols": [],
            "summary": {"locatable": 0, "hard_to_borrow": 0, "not_locateable": 0},
            "note": f"Short-locate failed: {exc}",
        }


@router.get("/api/explain")
def api_explain_list():
    """"Why?" explainability panel (#11): every AI recommendation with a
    has-evidence flag. Returns {items, n, n_with_evidence, n_missing_evidence};
    each item carries the idea id, symbol, side, confidence, rationale preview
    and where it lives (plan/session). Empty stores return an empty list."""
    from ...explain import explain_list

    return explain_list()


@router.get("/api/explain/{idea_id}")
def api_explain_detail(idea_id: str):
    """"Why?" breakdown for one recommendation (#11): the claim text, the
    ordered reasoning chain (tool steps that produced it), the cited sources
    with links, and the data snapshot (what was known / when). Missing ids
    return a graceful `found: false` structure instead of an error."""
    from ...explain import explain

    return explain(idea_id)


# ---------- Natural-language strategy builder (Feature #1) ----------


@router.post("/api/strategy/parse")
def api_strategy_parse(payload: dict):
    """Parse a plain-English strategy description into a machine-readable spec.

    Body: {"text": "buy SPY when RSI(14) < 30 and price above the 200-day SMA,
    sell when RSI > 70, target 5%, stop 3%"}.
    Returns {"ok", "spec": {entry, exit, target, stop, notes}, "error", "warnings"}.
    """
    from ...strategy_builder import parse_strategy, validate

    try:
        text = str(payload.get("text") or "").strip()
    except (AttributeError, TypeError):
        text = ""
    parsed = parse_strategy(text)
    if not parsed.get("ok"):
        return {
            "ok": False,
            "spec": parsed.get("spec"),
            "error": parsed.get("error"),
            "warnings": [],
        }
    v = validate(parsed["spec"])
    return {
        "ok": True,
        "spec": parsed["spec"],
        "error": None,
        "warnings": v.get("warnings", []),
    }


@router.post("/api/strategy/run")
def api_strategy_run(payload: dict):
    """Parse a strategy description and run a backtest through the engine.

    Body: {"text": "..."} or {"spec": {...}, "symbols": ["SPY"], "start",
    "end", "initial_capital", "commission_pct", "slippage_bps"}.
    Returns {"ok", "spec", "warnings", "result": {metrics, equity_curve,
    trades, monthly, yearly, underwater, regimes}, "symbol", "error"}.
    """
    from ...strategy_builder import build_rules, parse_strategy, validate

    try:
        text = str(payload.get("text") or "").strip()
    except (AttributeError, TypeError):
        text = ""

    if text:
        parsed = parse_strategy(text)
        if not parsed.get("ok"):
            return {"ok": False, "error": parsed.get("error"), "spec": parsed.get("spec"), "result": None}
        spec = parsed["spec"]
    else:
        spec = payload.get("spec")
        if not isinstance(spec, dict):
            return {"ok": False, "error": "Provide 'text' or 'spec'.", "spec": None, "result": None}

    v = validate(spec)
    if not v.get("ok"):
        return {
            "ok": False,
            "error": "; ".join(v.get("warnings", [])) or "Invalid spec.",
            "spec": spec,
            "warnings": v.get("warnings", []),
            "result": None,
        }

    symbols = payload.get("symbols") or [payload.get("symbol") or "SPY"]
    if isinstance(symbols, str):
        symbols = [symbols]
    symbols = [s.strip().upper() for s in symbols if s and s.strip()]
    if not symbols:
        symbols = ["SPY"]
    symbol = symbols[0]

    start = str(payload.get("start") or "2010-01-01")
    end = str(payload.get("end") or "2026-12-31")
    initial_capital = float(payload.get("initial_capital") or 100_000.0)
    commission_pct = float(payload.get("commission_pct") or 0.0)
    slippage_bps = float(payload.get("slippage_bps") or 0.0)

    try:
        rules = build_rules(spec)
        df = _m().get_data(symbol, start, end, auto_fetch=True)
        cfg = BacktestConfig(
            symbol=symbol,
            strategy=rules["strategy"],
            strategy_params=rules["strategy_params"],
            risk_params=rules.get("risk_params", {}),
            start=start,
            end=end,
            initial_capital=initial_capital,
            commission_pct=commission_pct,
            slippage_bps=slippage_bps,
        )
        result = run_backtest(df, cfg)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("Strategy run failed for %s", symbol)
        return {
            "ok": False,
            "error": f"Backtest failed: {exc}",
            "spec": spec,
            "warnings": v.get("warnings", []),
            "result": None,
        }

    eq = result.equity_curve
    payload_out = {
        "symbol": result.symbol,
        "strategy": result.strategy,
        "metrics": result.metrics,
        "equity_curve": [
            {
                "date": str(ts.date()),
                "equity": round(float(eq.at[ts, "equity"]), 2),
                "benchmark": round(float(eq.at[ts, "benchmark"]), 2),
                "drawdown": round(float(eq.at[ts, "drawdown"]), 5),
            }
            for ts in eq.index
        ],
        "trades": [t.__dict__ for t in result.trades],
        "monthly": result.monthly,
        "yearly": result.yearly,
        "underwater": result.underwater,
        "regimes": result.regimes,
    }
    return {
        "ok": True,
        "error": None,
        "spec": spec,
        "warnings": v.get("warnings", []),
        "rules": rules,
        "result": payload_out,
    }


@router.get("/api/surveillance")
def api_surveillance(days: int = Query(30, ge=1, le=365), paper: bool | None = Query(None)):
    """Behavioral surveillance (feature #25): deterministic rule-based report
    of trading-behavior leaks from the journal.

    Auto-detects revenge trading (new trade within 60 min of a loss),
    overtrading on losing days, and winners cut early (small-R exits) with
    concrete evidence rows. Returns {generated_at, window_days, stats,
    signals, summary, note}. Never 500s — returns a graceful empty payload
    when the journal is empty or unreadable.
    """

    from ...agent.journal import trade_journal
    from ...surveillance import surveillance_report

    try:
        trades = trade_journal().list() or []
    except Exception:  # noqa: BLE001
        log.exception("surveillance: journal read failed")
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "window_days": days,
            "stats": {},
            "signals": {"revenge": [], "overtrading": [], "cutting_winners": []},
            "summary": "Could not read the journal.",
            "note": "Could not read the journal.",
        }
    try:
        return surveillance_report(days=days, paper=paper, trades=trades)
    except Exception as exc:  # noqa: BLE001
        log.exception("surveillance: report generation failed")
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "window_days": days,
            "stats": {},
            "signals": {"revenge": [], "overtrading": [], "cutting_winners": []},
            "summary": f"Surveillance report unavailable: {exc}",
            "note": f"Surveillance report unavailable: {exc}",
        }


# ---------------------------------------------------------------------------
# Unusual activity / smart-money signals (feature #13) — appended route
# ---------------------------------------------------------------------------


@router.get("/api/unusual")
def api_unusual(
    days: int = Query(30, ge=1, le=365),
    symbols: str = Query(""),
    paper: bool | None = Query(None),
):
    """Unusual activity / smart-money signals (feature #13) for watchlist or
    cached-universe symbols.

    Flags volume spikes vs each symbol's own history (block-trade footprint),
    big single-day moves with volume confirmation, unusual options flow (IV
    rank >= 80 or an ATM IV spike vs the symbol's own snapshot history) when
    options data exists, and news spikes / strong sentiment from the news
    pipeline. Query: ``days`` (1..365, default 30), ``symbols`` (comma-
    separated, optional — defaults to watchlist symbols, then the cached
    universe) and ``paper`` (unused, symmetry). Returns {generated_at,
    window_days, signals: [{symbol, volume_spike, day_move, options_flow,
    news, score, top_reason}], summary, note}. Every source degrades to empty
    sections or an empty report with a note — never a 500.
    """

    from ...unusual import unusual_activity

    syms = None
    if isinstance(symbols, str) and symbols.strip():
        syms = [s.strip().upper() for s in symbols.split(",") if s.strip()]
    try:
        return unusual_activity(days=days, paper=paper, symbols=syms)
    except Exception as exc:  # noqa: BLE001
        log.exception("unusual activity scan failed")
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "window_days": days,
            "signals": [],
            "summary": "No unusual signals",
            "note": f"Unusual-activity scan unavailable: {exc}",
        }
