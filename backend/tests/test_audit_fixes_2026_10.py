"""Regression tests for the October 2026 overnight audit.

Each test pins a bug that produced a plausible-but-wrong number or a silent
security/data-integrity failure. Grouped by area so a future failure points at
the subsystem rather than at one function.
"""

from __future__ import annotations

import json
import math
from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest


# --------------------------------------------------------------------- helpers --


def _df(n: int = 300, start: str = "2024-01-01", trend: float = 0.0005) -> pd.DataFrame:
    idx = pd.date_range(start, periods=n, freq="D")
    close = 100.0 * np.cumprod(1.0 + np.full(n, trend))
    return pd.DataFrame(
        {
            "Open": close * 0.999,
            "High": close * 1.01,
            "Low": close * 0.99,
            "Close": close,
            "Volume": np.full(n, 1_000_000),
        },
        index=idx,
    )


def _cfg(strategy: str = "buy_and_hold", **kw):
    from app.engine.engine import BacktestConfig

    base = {
        "symbol": "SPY",
        "strategy": strategy,
        "strategy_params": {},
        "start": "2024-01-01",
        "end": "2025-01-01",
    }
    base.update(kw)
    return BacktestConfig(**base)


# ------------------------------------------------------------------ indicators --


def test_rsi_trend_only_long_does_not_raise():
    from app.engine import strategies

    cls = strategies.get_strategy("rsi_trend")
    df = _df(400, trend=-0.0008)
    signals = cls({"only_long": True}).generate_signals(df)
    assert len(signals) == len(df)
    assert signals.iloc[0] == 0.0


def test_rsi_is_100_on_a_monotone_rise_and_50_when_flat():
    from app.engine import indicators as ta

    rising = pd.Series(np.linspace(1.0, 2.0, 80))
    assert float(ta.rsi(rising, 14).iloc[-1]) == pytest.approx(100.0)
    flat = pd.Series(np.full(80, 5.0))
    assert float(ta.rsi(flat, 14).iloc[-1]) == pytest.approx(50.0)


def test_screener_handles_60_to_63_bar_history_and_stays_json_safe():
    from app.engine.screener import screen

    short = _df(62)
    out = screen({"NEW": short})
    row = out["rows"][0]
    assert row["momentum_3m"] is None
    assert row["rsi_14"] is not None
    json.dumps(out, allow_nan=False)


# ------------------------------------------------------------------- analytics --


def test_stress_crash_pct_is_a_percentage():
    from app.analytics import stress_test

    out = stress_test(_df(300), _cfg(), crash_pct=25.0, crash_days=40)
    crash = next(s for s in out["scenarios"] if s["id"] == "crash")
    assert crash["metrics"]["total_return"] < 0
    assert math.isfinite(crash["metrics"]["total_return"])


def test_whipsaw_shock_is_continuous():
    from app.analytics import _apply_shock

    shocked = _apply_shock(
        _df(200),
        {"shock_pct": -0.20, "shock_days": 40, "whipsaw": True},
    )
    tail = shocked["Close"].tail(40)
    base = _df(200)["Close"].tail(40)
    factor = (tail / base).to_numpy()
    assert factor[0] == pytest.approx(1.0)
    assert factor[-1] == pytest.approx(1.0, abs=1e-6)
    # Discrete 40-bar ramp: the midpoint falls between samples.
    assert factor.min() == pytest.approx(0.80, abs=0.01)
    assert np.abs(np.diff(factor)).max() < 0.03


def test_monte_carlo_drawdown_is_the_path_minimum():
    from app.analytics import monte_carlo

    rets = pd.Series(([-0.5, 0.01] * 60))
    out = monte_carlo(rets, n_sims=40, horizon_days=20, initial_capital=100_000)
    pcts = out["drawdown_percentiles"]
    assert all(v <= 0 for v in pcts.values())
    assert pcts["95"] < -0.4  # virtually every path samples a -50% day


def test_retirement_solver_converts_annual_to_monthly():
    from app.analytics import retirement_solver

    idx = pd.date_range("2020-01-01", periods=1000, freq="D")
    rets = pd.Series(0.0002 + 0.005 * np.sin(np.arange(1000) / 10.0), index=idx)
    out = retirement_solver(
        rets,
        goal_amount=1_000_000,
        years=30,
        initial_capital=100_000,
        monthly_contribution=0,
    )
    expected = (10.0 ** (1.0 / 30.0)) - 1.0
    assert out["required_annual_return"] == pytest.approx(expected, abs=5e-4)


def test_out_of_sample_ratio_rejects_a_losing_strategy():
    from app.analytics import train_test_protocol

    # A persistent decline: buy-and-hold loses in BOTH windows. The old ratio
    # (te/tr) was positive and certified it as "Strong out-of-sample confirmation".
    df = _df(500, trend=-0.001)
    out = train_test_protocol(
        df,
        _cfg("buy_and_hold"),
        "unused",
        [1, 2],
    )
    assert out["verdict"] != "Strong out-of-sample confirmation"
    assert out["stable"] is False


# ---------------------------------------------------------------------- engine --


def test_trailing_stop_state_resets_on_a_long_to_short_flip():
    from app.engine.risk import TradeManager

    m = TradeManager(enabled=True, trailing_stop_pct=5.0)
    # establish a long leg with a high water mark
    m.evaluate(1.0, 100.0, 110.0, 100)
    # one-bar flip: the manager must reset rather than inherit the long's peak
    _, exit_ = m.evaluate(-1.0, 111.0, 111.0, 100)
    assert exit_ is False
    # first bar of the new short: +0.45% adverse move is well inside a 5% trail
    _, exit_ = m.evaluate(-1.0, 111.0, 111.5, -100)
    assert exit_ is False


def test_trade_pnl_reconciles_with_equity_for_a_scaled_position():
    from app.engine import strategies
    from app.engine.engine import run_backtest

    class _Scaling(strategies.Strategy):
        name = "audit_scaling_test"
        label = "scaling"

        def generate_signals(self, df):
            s = pd.Series(0.0, index=df.index)
            s.iloc[0:3] = 0.25
            s.iloc[3:6] = 1.0
            s.iloc[6:8] = 0.5
            s.iloc[8:] = 0.0
            return s

    strategies.register_strategy(_Scaling)
    try:
        cfg = _cfg(
            "audit_scaling_test",
            commission=0.01,
            commission_pct=0.001,
            slippage_bps=10.0,
        )
        res = run_backtest(_df(12), cfg)
    finally:
        strategies.STRATEGIES.pop("audit_scaling_test", None)
        strategies._STRATEGY_CLASSES.remove(_Scaling)

    equity_change = float(res.equity_curve["equity"].iloc[-1]) - cfg.initial_capital
    assert sum(t.pnl for t in res.trades) == pytest.approx(equity_change, abs=1e-6)


def test_next_open_acts_one_bar_later_and_dates_the_fill_bar():
    from app.engine.engine import run_backtest

    df = _df(12)
    close_res = run_backtest(df, _cfg(execution="close"))
    next_res = run_backtest(df, _cfg(execution="next_open"))
    assert close_res.equity_curve["position"].iloc[0] > 0
    # next_open decides on bar 0's close and fills at bar 1's open
    assert next_res.equity_curve["position"].iloc[0] == 0
    assert next_res.equity_curve["position"].iloc[1] > 0
    assert next_res.trades[0].entry_date == str(df.index[1].date())


# --------------------------------------------------------------------- options --


def test_options_commission_is_actually_charged():
    from app.options.strategies import backtest_options_strategy
    from app.options.synthetic import reconstruct_history

    surface = reconstruct_history(_df(120), expiries_days=[30])
    free = backtest_options_strategy(surface, "covered_call", tenor_dte=30, commission_per_contract=0.0)
    paid = backtest_options_strategy(surface, "covered_call", tenor_dte=30, commission_per_contract=10.0)
    assert paid["n_trades"] > 0
    assert paid["metrics"]["total_return"] < free["metrics"]["total_return"]


def test_iv_history_does_not_crash_once_a_snapshot_exists(tmp_path):
    from app.options.chains import ChainSnapshotStore

    store = ChainSnapshotStore(root=tmp_path / "snapshots")
    store.add("SPY", {"date": "2026-10-21 12:00", "expiry": "2026-11-20", "atm_iv": 0.2})
    assert len(store.history("SPY")) == 1


# ---------------------------------------------------------------- data / cache --


def test_local_cache_round_trips_a_p_prefixed_symbol(tmp_path):
    from app.data.local_cache import LocalCache

    cache = LocalCache(root=tmp_path / "raw", intraday_root=tmp_path / "intraday")
    cache.save("PLTR", _df(10))
    cache.save("^VIX", _df(10))
    assert set(cache.cached_symbols()) == {"PLTR", "^VIX"}


def test_raw_price_falls_back_to_adjusted_when_the_raw_fetch_missed(tmp_path):
    from app.data.local_cache import LocalCache

    cache = LocalCache(root=tmp_path / "raw2", intraday_root=tmp_path / "intraday2")
    df = _df(4)
    df["OpenRaw"] = df["Open"]
    df["HighRaw"] = df["High"]
    df["LowRaw"] = df["Low"]
    df["CloseRaw"] = df["Close"]
    df.iloc[-1, df.columns.get_loc("CloseRaw")] = np.nan
    expected = float(df["Close"].iloc[-1])
    cache.save("SPY", df)

    loaded = cache.load("SPY", adjusted=False)
    # the row without a raw close keeps the adjusted close, not 0.00
    assert float(loaded["Close"].iloc[-1]) == pytest.approx(expected)
    # rows that did have raw data still use it
    assert float(loaded["Close"].iloc[0]) == pytest.approx(float(df["CloseRaw"].iloc[0]))


def test_data_telemetry_redacts_a_token_in_an_error(tmp_path):
    from app.data.telemetry import FetchLog

    log = FetchLog(db_path=tmp_path / "axiom.db")
    secret = "supersecret123456789"
    log.record(
        provider="finnhub",
        operation="archive",
        symbol="SPY",
        ok=False,
        error=f"GET https://finnhub.io/api/v1/company-news?symbol=SPY&token={secret} failed",
    )
    row = log.recent(limit=1)[0]
    assert secret not in row["error"]
    assert "«redacted»" in row["error"]


def test_paper_book_average_cost_and_short_pnl():
    from app.data.paper import _next_avg_cost, _unrealized_pnl

    # scale in: 100 @ 10 then 100 @ 20 -> average 15
    assert _next_avg_cost(100, 10.0, 200, 20.0) == pytest.approx(15.0)
    # partial reduce keeps the average
    assert _next_avg_cost(200, 15.0, 100, 30.0) == pytest.approx(15.0)
    # opening and flipping start the new leg at the fill
    assert _next_avg_cost(0, 0.0, 50, 12.0) == pytest.approx(12.0)
    assert _next_avg_cost(100, 10.0, -50, 20.0) == pytest.approx(20.0)
    # a short loses when the mark rises
    assert _unrealized_pnl(-50, 100.0, 110.0) == pytest.approx(-500.0)


# --------------------------------------------------------------- audit / backup --


def test_audit_http_redacts_a_webhook_token_in_the_path(tmp_path):
    from app.audit.store import AuditStore

    store = AuditStore(db_path=tmp_path / "audit.db")
    token = "abcdefghijklmnopqrstuvwxyz123456"
    row_id = store.record_http(
        provider="discord",
        method="POST",
        url=f"https://discord.com/api/webhooks/123456789/{token}",
        status=204,
        response_preview=f"failed for {token}",
    )
    row = store.get_http(row_id)
    assert token not in row["url"]
    assert token not in row["path"]
    assert token not in row["response_preview"]


def test_export_id_cannot_traverse(tmp_path):
    from app.audit.exporter import _new_export_id

    export_id = _new_export_id("session", "../../../evil")
    assert ".." not in export_id
    assert "/" not in export_id
    assert "\\" not in export_id


def test_backup_endpoints_refuse_an_unauthenticated_caller(monkeypatch):
    from app import backup

    monkeypatch.setenv("AXIOM_AUTH_ENABLED", "1")
    response = backup._require_admin(SimpleNamespace(cookies={}))
    assert response is not None
    assert response.status_code == 401


# ------------------------------------------------------------------- agent core --


def test_report_status_calls_done_a_terminal_status(monkeypatch):
    from app.agent import reports

    class _Store:
        def get(self, sid):
            return {"id": sid, "status": "done", "brief": {"title": "x"}, "report": "ok"}

    monkeypatch.setattr("app.agent.store.session_store", lambda: _Store())
    out = reports.report_status("abc")
    assert out["done"] is True


def test_panel_auto_mode_with_two_members_is_bull_and_bear(tmp_path):
    from app.agent.panel import run_panel
    from app.agent.store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    sid = store.create(
        {
            "title": "Two",
            "objective": "Is gold a buy?",
            "symbols": ["GLD"],
            "strategies": [],
            "context": "",
            "kind": "panel",
            "schedule": {"enabled": False},
        }
    )
    store.update(
        sid,
        panel={
            "mode": "auto",
            "max_rounds": 4,
            "members": [
                {"provider": "mock", "model": "mock", "label": "A"},
                {"provider": "mock", "model": "mock", "label": "B"},
            ],
        },
    )
    result = run_panel(store, sid)
    assert result["status"] == "done"
    roles = {m["role"] for m in store.get(sid)["panel"]["members"]}
    assert roles == {"bull", "bear"}


def test_evidence_coverage_has_no_100_percent_for_an_empty_plan():
    from app.agent.morning import evidence_coverage

    cov = evidence_coverage([], [{"ticker": "SPY"}], "")
    assert cov["coverage_pct"] is None
    assert cov["check"] == "pass"


def test_evidence_coverage_never_exceeds_the_plan():
    from app.agent.morning import evidence_coverage

    cov = evidence_coverage(
        [{"symbol": "SPY"}],
        [{"ticker": "SPY"}, {"ticker": "QQQ"}],
        "",
    )
    assert cov["coverage_pct"] == pytest.approx(1.0)
    assert cov["trailed"] == ["SPY"]
    assert cov["extra_trails"] == ["QQQ"]


def test_tool_signature_is_canonical():
    from app.agent.runner import _tool_signature

    assert _tool_signature("backtest", {"symbol": "spy", "limit": "10"}) == _tool_signature(
        "backtest", {"symbol": "SPY", "limit": 10.0}
    )


def test_critic_keeps_unsupported_claims_and_recovers_from_bad_first_json():
    from app.agent.critic import _parse_critique

    text = '{"risks": [, "bad"} {"risks": ["a"], "unsupported_claims": ["b"], "score": 7}'
    parsed = _parse_critique(text)
    assert parsed["risks"] == ["a"]
    assert parsed["unsupported_claims"] == ["b"]
    assert parsed["score"] == 7


def test_critic_result_carries_unsupported_claims():
    from app.agent import critic

    class _Client:
        api = "openai"

        def chat(self, messages, tools):
            return {
                "raw": json.dumps(
                    {
                        "risks": ["r"],
                        "caveats": ["c"],
                        "unsupported_claims": ["u"],
                        "data_gaps": ["g"],
                        "score": 6,
                    }
                )
            }

    out = critic.run_critic(_Client(), "report", {}, [], max_retries=0)
    assert out["unsupported_claims"] == ["u"]
    assert out["data_gaps"] == ["g"]


# --------------------------------------------------------------------- outcomes --


def test_eval_runs_carry_and_filter_the_owner_bucket(tmp_path):
    from app.agent.eval import EvalConfig, EvalStore

    store = EvalStore(db_path=tmp_path / "eval.db")
    config = EvalConfig(symbols=["SPY"], start="2026-01-01", end="2026-01-02")
    alice = store.create_run(config, [("SPY", "2026-01-01")], owner="alice")
    bob = store.create_run(config, [("SPY", "2026-01-02")], owner="bob")

    assert [r["run_id"] for r in store.runs(scope="alice")] == [alice]
    assert {r["run_id"] for r in store.runs()} == {alice, bob}
    assert store.run(alice)["owner_user"] == "alice"


def test_a_failed_migration_rolls_back_its_ddl(tmp_path, monkeypatch):
    """A crash inside a migration must not leave a DROP committed.

    SQLite DDL is transactional, but Python's sqlite3 legacy mode autocommits it;
    the v8 rebuild (`DROP TABLE users` then `RENAME`) could therefore lose every
    account on a crash. Each step now runs in a savepoint.
    """
    from app.core import db

    path = tmp_path / "migration.db"
    with db.connect(path) as conn:
        db.apply_statements(conn, db._SCHEMA_VERSION_SQL)
        db.set_schema_version(conn, db.CURRENT_SCHEMA_VERSION)
        conn.execute("CREATE TABLE keepme (id INTEGER NOT NULL)")
        conn.execute("INSERT INTO keepme (id) VALUES (1)")

    def _boom(conn):
        conn.execute("DROP TABLE keepme")
        raise RuntimeError("simulated crash")

    next_version = db.CURRENT_SCHEMA_VERSION + 1
    monkeypatch.setattr(db, "CURRENT_SCHEMA_VERSION", next_version)
    monkeypatch.setitem(db._MIGRATIONS, next_version, _boom)
    with pytest.raises(RuntimeError):
        with db.connect(path) as conn:
            db.migrate(conn)

    with db.connect(path) as conn:
        assert db.get_schema_version(conn) == next_version - 1
        assert db.table_exists(conn, "keepme")
        assert conn.execute("SELECT COUNT(*) AS n FROM keepme").fetchone()["n"] == 1


def test_plan_simulation_skips_options_and_coerces_levels(monkeypatch):
    from types import SimpleNamespace

    import pandas as pd

    from app.agent.plan import plan_store
    from app.modules.plans import router as plans_router

    plan = plan_store().create(
        title="Mixed",
        report="r",
        date="2026-10-01",
        trade_plan=[
            {"symbol": "SPY", "instrument": "stock", "side": "LONG", "entry": "100",
             "stop": "95", "target": "110"},
            {"symbol": "AMZN", "instrument": "call", "side": "long", "entry": 730,
             "stop": "N/A", "target": 1600},
        ],
    )
    frame = pd.DataFrame(
        {
            "Open": [100.0, 101.0],
            "High": [111.0, 112.0],
            "Low": [94.0, 95.0],
            "Close": [105.0, 106.0],
            "Volume": [1000, 1000],
        },
        index=pd.to_datetime(["2026-09-30", "2026-10-01"]),
    )
    monkeypatch.setattr(
        "app.data.local_cache.LocalCache",
        lambda: SimpleNamespace(load=lambda symbol: frame),
    )

    ev = plans_router.api_plan_simulate(plan["id"], {"date": "2026-10-01"})
    ideas = {row["symbol"]: row for row in ev["ideas"]}
    assert ideas["SPY"]["status"] == "OK"
    assert ideas["SPY"]["side"] == "long"  # normalized
    assert ideas["SPY"]["stop"] == 95.0  # string coerced
    assert ideas["AMZN"]["status"] == "OPTION"
    assert "not simulated" in ideas["AMZN"]["note"]
    # the average is over the stock idea only, not the option premium
    assert ev["plan_avg_return_pct"] == pytest.approx(4.95, abs=0.01)


def test_plan_history_evaluation_backfills_past_plans_only(monkeypatch):
    """Batch backfill: past plans without an evaluation get one; today's do not."""
    from types import SimpleNamespace

    import pandas as pd

    from app.agent.plan import plan_store
    from app.modules.plans import router as plans_router

    today = __import__("time").strftime("%Y-%m-%d")
    store = plan_store()
    past = store.create(
        title="Past",
        report="r",
        date="2026-10-01",
        trade_plan=[{"symbol": "SPY", "side": "long", "entry": 100, "stop": 95, "target": 110}],
    )
    already = store.create(
        title="Already",
        report="r",
        date="2026-09-30",
        trade_plan=[{"symbol": "SPY", "side": "long", "entry": 100, "stop": 95, "target": 110}],
    )
    store.add_evaluation(
        already["id"],
        {"date": "2026-09-30", "plan_would_have": "loss", "plan_avg_return_pct": -1.0},
    )
    todays = store.create(
        title="Today",
        report="r",
        date=today,
        trade_plan=[{"symbol": "SPY", "side": "long", "entry": 100}],
    )
    empty = store.create(title="Empty", report="r", date="2026-09-29", trade_plan=[])

    frame = pd.DataFrame(
        {
            "Open": [100.0, 101.0],
            "High": [101.0, 102.0],
            "Low": [99.0, 100.0],
            "Close": [101.0, 103.0],
            "Volume": [1000, 1000],
        },
        index=pd.to_datetime(["2026-09-30", "2026-10-01"]),
    )
    monkeypatch.setattr(
        "app.data.local_cache.LocalCache",
        lambda: SimpleNamespace(load=lambda symbol: frame),
    )
    request = SimpleNamespace(cookies={}, headers={})

    out = plans_router.api_plans_evaluate_history(request, {"limit": 50})
    assert out["evaluated"] == 1
    assert out["skipped"] == 3
    assert out["errors"] == 0
    assert store.get(past["id"])["evaluations"]
    assert not store.get(todays["id"]).get("evaluations")
    assert store.get(already["id"])["evaluations"][0]["plan_avg_return_pct"] == -1.0
    assert not store.get(empty["id"]).get("evaluations")

    again = plans_router.api_plans_evaluate_history(request, {"limit": 50})
    assert again["evaluated"] == 0
    assert any(r["status"] == "already_evaluated" for r in again["results"])


def test_plan_history_evaluation_dry_run_writes_nothing(monkeypatch):
    from types import SimpleNamespace

    from app.agent.plan import plan_store
    from app.modules.plans import router as plans_router

    plan = plan_store().create(
        title="Past",
        report="r",
        date="2026-10-01",
        trade_plan=[{"symbol": "SPY", "side": "long", "entry": 100}],
    )
    request = SimpleNamespace(cookies={}, headers={})
    out = plans_router.api_plans_evaluate_history(request, {"dry_run": True})
    assert out["would_run"] == 1
    assert out["evaluated"] == 0
    assert not plan_store().get(plan["id"]).get("evaluations")


def test_plan_validation_survives_a_zero_stop_and_an_option_idea(monkeypatch):
    """The reported `Revalidate vs live prices` 500: `stop: 0.0` divided by zero.

    The same plan also carried an option idea whose `entry` is a premium, not
    the underlying price; comparing them was meaningless as well as unsafe.
    """
    from types import SimpleNamespace

    from app.agent.plan import plan_store
    from app.modules.plans import router as plans_router

    plan = plan_store().create(
        title="Morning Brief",
        report="r",
        date="2026-10-21",
        trade_plan=[
            {
                "symbol": "BNS.TO",
                "instrument": "stock",
                "side": "long",
                "entry": "129.78",
                "stop": "126.90",
                "target": "139.50",
            },
            {
                "symbol": "AMZN",
                "instrument": "call",
                "side": "long",
                "entry": 730.23,
                "stop": 0.0,
                "target": 1600.0,
                "strike": 265.0,
            },
        ],
    )
    monkeypatch.setattr(
        "app.data.fetcher.get_quotes",
        lambda symbols: [
            {"symbol": "BNS.TO", "price": 132.0, "change_pct": 0.01},
            {"symbol": "AMZN", "price": 220.0, "change_pct": -0.01},
        ],
    )
    monkeypatch.setattr(
        "app.data.local_cache.LocalCache",
        lambda: SimpleNamespace(load=lambda symbol: None),
    )

    out = plans_router.api_plan_validate(plan["id"])
    ideas = {row["symbol"]: row for row in out["ideas"]}

    assert ideas["BNS.TO"]["status"] == "OK"
    assert ideas["BNS.TO"]["dist_from_entry"] is not None
    assert ideas["BNS.TO"]["stop"] == 126.9  # string coerced

    option = ideas["AMZN"]
    assert option["status"] == "NO QUOTE"
    assert option["current_price"] is None
    assert option["underlying_price"] == 220.0
    assert "contract premium" in option["note"]
    assert option["dist_from_stop"] is None  # no division by the 0 stop


def test_plan_validation_with_no_trade_plan_is_empty(monkeypatch):
    from app.agent.plan import plan_store
    from app.modules.plans import router as plans_router

    plan = plan_store().create(title="Empty", report="r", date="2026-10-21", trade_plan=[])
    out = plans_router.api_plan_validate(plan["id"])
    assert out["ideas"] == []


def test_memos_carry_and_filter_the_owner_bucket(tmp_path):
    from app.memo import MemoStore

    store = MemoStore(root=tmp_path / "memos", db_path=tmp_path / "memos.db")
    alice_memo = store.save({"symbol": "SPY", "thesis": "a"}, owner="alice")
    store.save({"symbol": "QQQ", "thesis": "b"}, owner="bob")

    alice = store.list(scope="alice")
    assert [m["symbol"] for m in alice] == ["SPY"]
    assert alice[0]["owner_user"] == "alice"
    assert len(store.list()) == 2
    # a status-only edit must not move the memo back to legacy
    store.update_status(alice_memo["id"], "active")
    assert store.get(alice_memo["id"])["owner_user"] == "alice"


def test_memos_table_has_the_owner_column(tmp_path):
    from app.core import db

    with db.connect(tmp_path / "schema.db") as conn:
        db.init_schema(conn)
        assert "owner_user" in db.table_columns(conn, "memos")


def test_experiments_carry_and_filter_the_owner_bucket(tmp_path):
    from app.agent.experiments import ExperimentStore

    store = ExperimentStore(db_path=tmp_path / "experiments.db")
    result = {"metrics": {"sharpe": 1.0, "num_trades": 10, "total_return": 0.1}}
    store.record("backtest", {"symbol": "SPY"}, result, owner="alice")
    store.record("backtest", {"symbol": "QQQ"}, result, owner="bob")

    alice = store.list(scope="alice")
    assert [row["symbol"] for row in alice] == ["SPY"]
    assert alice[0]["owner_user"] == "alice"
    assert len(store.list()) == 2
    assert [row["symbol"] for row in store.best(scope="alice")] == ["SPY"]


def test_black_scholes_dividend_yield_preserves_parity():
    from app.options.bs import bs_price, implied_vol

    S, K, T, r, sigma, q = 100.0, 100.0, 1.0, 0.05, 0.20, 0.03
    call = bs_price(S, K, T, r, sigma, "call", q)
    put = bs_price(S, K, T, r, sigma, "put", q)
    assert call < bs_price(S, K, T, r, sigma, "call", 0.0)
    assert put > bs_price(S, K, T, r, sigma, "put", 0.0)
    # put-call parity with a continuous yield
    assert call - put == pytest.approx(
        S * math.exp(-q * T) - K * math.exp(-r * T), abs=1e-8
    )
    solved = implied_vol(call, S, K, T, r, "call", q=q)
    assert solved == pytest.approx(sigma, abs=1e-4)


def test_outcome_entry_is_the_first_close_after_the_decision(monkeypatch):
    from app.agent import outcomes as oc

    frame = _df(6, start="2026-07-20")
    frame["Close"] = [100, 102, 104, 106, 108, 110]
    monkeypatch.setattr(oc, "_load_history", lambda sym: frame if sym == "NVDA" else None)
    idea = {"symbol": "NVDA", "side": "long", "date": "2026-07-20"}
    out = oc.evaluate_idea_outcome(idea, as_of=date(2026, 7, 24))
    # entry 07-21 = 102, exit 07-24 = 108
    assert out["realized_return_pct"] == pytest.approx((108 / 102 - 1) * 100, abs=0.01)


def test_outcome_horizon_is_fixed_and_pending_when_unfilled(monkeypatch):
    from app.agent import outcomes as oc

    idx = pd.date_range("2026-07-20", periods=8, freq="D")
    frame = pd.DataFrame(
        {
            "Close": [100, 101, 102, 103, 104, 105, 106, 107],
            "Open": [100, 101, 102, 103, 104, 105, 106, 107],
            "High": [101, 102, 103, 104, 105, 106, 107, 108],
            "Low": [99, 100, 101, 102, 103, 104, 105, 106],
            "Volume": [1000] * 8,
        },
        index=idx,
    )
    monkeypatch.setattr(oc, "_load_history", lambda sym: frame if sym == "SPY" else None)
    idea = {"symbol": "SPY", "side": "long", "date": "2026-07-20"}

    out = oc.evaluate_idea_outcome(idea, horizon_days=2)
    # entry 07-21 = 101, exit 07-23 (two bars later) = 103, not the latest bar
    assert out["realized_return_pct"] == pytest.approx((103 / 101 - 1) * 100, abs=0.01)
    assert out["end_date"] == "2026-07-23"

    pending = oc.evaluate_idea_outcome(idea, horizon_days=7)
    assert pending["status"] == "pending_future"


def test_outcome_pending_future_when_no_bar_trades_after_the_decision(monkeypatch):
    from app.agent import outcomes as oc

    frame = _df(3, start="2026-07-20")
    monkeypatch.setattr(oc, "_load_history", lambda sym: frame)
    out = oc.evaluate_idea_outcome({"symbol": "SPY", "side": "long", "date": "2026-07-25"})
    assert out["status"] == "pending_future"


def test_outcome_stop_wins_when_both_levels_are_touched_in_one_bar(monkeypatch):
    from app.agent import outcomes as oc

    idx = pd.date_range("2026-07-20", periods=5, freq="D")
    frame = pd.DataFrame(
        {
            "Close": [100, 100, 100, 100, 100],
            "Open": [100] * 5,
            "High": [101, 101, 120, 101, 101],
            "Low": [99, 99, 80, 99, 99],
            "Volume": [1000] * 5,
        },
        index=idx,
    )
    monkeypatch.setattr(oc, "_load_history", lambda sym: frame)
    idea = {
        "symbol": "SPY",
        "side": "long",
        "date": "2026-07-20",
        "target": 115,
        "stop": 90,
    }
    out = oc.evaluate_idea_outcome(idea, as_of=date(2026, 7, 24))
    assert out["hit_stop"] is True
    assert out["hit_target"] is False
