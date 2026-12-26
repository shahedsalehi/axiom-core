"""Strategy-library endpoints, moved verbatim out of app/main.py (wave W7-C).

Contract freeze: paths, request/response shapes and status codes here are
byte-identical to the pre-module monolith (frontend + tests depend on them).
Covers the /api/library family (8 routes):

    POST   /api/library
    POST   /api/library/{sid}/record
    GET    /api/library
    POST   /api/library/compare
    GET    /api/library/presets
    GET    /api/library/{sid}
    DELETE /api/library/{sid}
    POST   /api/library/presets/import

Domain logic lives in ``app.engine.strategylib`` and is imported rather than
copied. Shared state/helpers that stayed in the monolith (``strategylib``,
``_strategy_entry``, ``compare_entries``, ``PRESETS``, ``get_data``,
``BacktestConfig``, ``run_backtest``, ``PortfolioConfig``, ``run_portfolio``
in ``app/main.py``) are imported lazily inside handlers to avoid circular
imports; everything else imports at module level.
"""

from fastapi import APIRouter, HTTPException

from ...schemas import PresetImportRequest, StrategySaveRequest

router = APIRouter(prefix="/api")

# Contract freeze: every (method, path) this module serves, exactly as they
# existed in app/main.py before the W7-C migration. tests/test_library_module.py
# asserts the live router matches this list 1:1.
ROUTE_INVENTORY: list[tuple[str, str]] = [
    ("POST", "/api/library"),
    ("POST", "/api/library/{sid}/record"),
    ("GET", "/api/library"),
    ("POST", "/api/library/compare"),
    ("GET", "/api/library/presets"),
    ("GET", "/api/library/{sid}"),
    ("DELETE", "/api/library/{sid}"),
    ("POST", "/api/library/presets/import"),
]


@router.post("/library")
def save_strategy(req: StrategySaveRequest):
    """Create a saved strategy definition; optionally attach a performance
    snapshot from metrics/equity provided by the caller."""
    from ...main import _strategy_entry, strategylib

    solver = None
    if req.metrics:
        solver = {"metrics": req.metrics, "equity": req.equity}
    sid = strategylib.create(_strategy_entry(req), solver)
    return {"id": sid}


@router.post("/library/{sid}/record")
def record_strategy(sid: str, payload: dict):
    """Append a new performance snapshot to a saved strategy."""
    from ...main import strategylib

    metrics = payload.get("metrics") or {}
    equity = payload.get("equity") or []
    ok = strategylib.record(sid, {"metrics": metrics, "equity": equity})
    if not ok:
        raise HTTPException(status_code=404, detail="Strategy not found or no metrics supplied.")
    entry = strategylib.load(sid)
    return {"id": sid, "snapshots": len(entry.get("history", []))}


@router.get("/library")
def list_strategies():
    from ...main import strategylib

    return {"strategies": strategylib.list()}


@router.post("/library/compare")
def compare_strategies(payload: dict):
    from ...main import compare_entries, strategylib

    ids = [s for s in (payload.get("ids") or []) if s]
    if not ids:
        raise HTTPException(status_code=400, detail="Provide at least one strategy id.")
    try:
        return compare_entries(strategylib, ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/library/presets")
def list_presets():
    """One-click strategy presets gallery (#16)."""
    from ...main import PRESETS

    return {"presets": PRESETS}


@router.get("/library/{sid}")
def get_strategy(sid: str):
    from ...main import strategylib

    entry = strategylib.load(sid)
    if entry is None:
        raise HTTPException(status_code=404, detail="Strategy not found.")
    return entry


@router.delete("/library/{sid}")
def delete_strategy(sid: str):
    from ...main import strategylib

    if not strategylib.delete(sid):
        raise HTTPException(status_code=404, detail="Strategy not found.")
    return {"ok": True}


@router.post("/library/presets/import")
def import_preset(req: PresetImportRequest):
    """Import a preset as a named library entry (optionally with a live
    backtest snapshot so the new entry starts with a track record)."""
    from ...main import PRESETS, BacktestConfig, PortfolioConfig, get_data, run_backtest, run_portfolio, strategylib

    preset = next((p for p in PRESETS if p["id"] == req.preset_id), None)
    if preset is None:
        raise HTTPException(status_code=404, detail=f"Unknown preset '{req.preset_id}'.")

    entry = {
        "name": f"{preset['name']} ({req.symbol or preset.get('suggested_symbols', ['SPY'])[0]})",
        "kind": preset["kind"],
        "symbol": (req.symbol or preset.get("suggested_symbols", ["SPY"])[0]) if preset["kind"] == "single" else None,
        "symbols": preset.get("symbols", []) if preset["kind"] == "portfolio" else [],
        "strategy": preset["strategy"],
        "strategy_params": preset.get("strategy_params", {}),
        "weights": preset.get("weights", {}),
        "rebalance": preset.get("rebalance", "monthly"),
        "start": preset.get("start", "2010-01-01"),
        "end": req.end,
        "commission_pct": 0.0,
        "slippage_bps": 0.0,
    }

    solver = None
    if req.with_snapshot:
        try:
            if entry["kind"] == "single":
                df = get_data(entry["symbol"], entry["start"], entry["end"], auto_fetch=True)
                cfg = BacktestConfig(
                    symbol=entry["symbol"],
                    strategy=entry["strategy"],
                    strategy_params=entry["strategy_params"],
                    start=entry["start"],
                    end=entry["end"],
                    initial_capital=100_000.0,
                    benchmark="SPY",
                )
                res = run_backtest(df, cfg)
                metrics, eq = res.metrics, res.equity_curve
                curve = [
                    {"date": str(ts.date()), "equity": round(float(eq.at[ts, "equity"]), 2),
                     "benchmark": round(float(eq.at[ts, "benchmark"]), 2)}
                    for ts in eq.index
                ]
            else:
                dfs = {
                    s: get_data(s, entry["start"], entry["end"], auto_fetch=True)
                    for s in entry["symbols"]
                }
                cfg = PortfolioConfig(
                    symbols=entry["symbols"],
                    weights=entry["weights"],
                    strategy=entry["strategy"],
                    strategy_params=entry["strategy_params"],
                    start=entry["start"],
                    end=entry["end"],
                    initial_capital=100_000.0,
                    rebalance=entry["rebalance"],
                )
                res = run_portfolio(dfs, cfg)
                metrics, curve = res["metrics"], res["equity_curve"]
            solver = {"metrics": metrics, "equity": curve}
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"Preset import snapshot failed: {exc}") from exc

    sid = strategylib.create(entry, solver)
    return {"id": sid, "name": entry["name"], "snapshot": bool(solver)}
