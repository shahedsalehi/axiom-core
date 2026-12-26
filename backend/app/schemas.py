"""Pydantic request/response schemas for the API."""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, Field, FiniteFloat, StrictInt


class ReaderQAAnswer(BaseModel):
    thread_id: str = Field(pattern=r"^th_[0-9a-f]{12}$")
    question: str = Field(min_length=1, max_length=300)
    answer: str = Field(min_length=1, max_length=4000)


class ReaderQADraft(BaseModel):
    source: Literal["desk", "reader"] = "desk"
    title: str = Field(min_length=1, max_length=240)
    answers: list[ReaderQAAnswer] = Field(min_length=1, max_length=8)


class PresetImportRequest(BaseModel):
    preset_id: str = Field(..., description="Preset id from GET /api/library/presets")
    symbol: str = ""
    end: str = "2026-12-31"
    with_snapshot: bool = False


class DayReplayRequest(BaseModel):
    symbol: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.-]{0,14}$")
    session_date: date
    interval: Literal["1m", "5m"] = "5m"
    setup: Literal["orb", "vwap"] = "orb"
    equity: FiniteFloat = Field(gt=0, le=1e9)
    spread_bps: FiniteFloat = Field(default=4, ge=0, le=1000)
    slippage_bps: FiniteFloat = Field(default=2, ge=0, le=1000)
    latency_bars: StrictInt = Field(default=0, ge=0, le=10)
    participation_pct: FiniteFloat = Field(default=1, gt=0, le=100)


class BacktestRequest(BaseModel):
    symbol: str = Field(..., description="Yahoo symbol, e.g. SPY, RY.TO")
    strategy: str = Field(..., description="strategy name from /api/strategies")
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = Field(100_000.0, gt=0, description="> 0")
    commission: float = Field(0.0, ge=0)
    commission_pct: float = Field(0.0, ge=0, lt=1)
    slippage_bps: float = Field(0.0, ge=0)
    sizing_mode: str = "fixed_fraction"
    sizing_params: dict[str, Any] = Field(default_factory=dict)
    risk_params: dict[str, Any] = Field(default_factory=dict)
    benchmark: str = Field(
        "",
        description="Benchmark ticker for POST /api/backtest. Leave blank to compare against the traded symbol.",
    )
    execution: str = "close"
    rf: float = Field(0.0, ge=0, lt=0.5, description="annual risk-free rate for Sharpe/Sortino")
    ann_factor: float = Field(252.0, ge=1, description="bars per year (252 daily; intraday set automatically)")


class DownloadRequest(BaseModel):
    symbols: list[str] = Field(..., description="Symbols to download & cache")
    start: str = "1990-01-01"
    end: str = "2026-12-31"
    force: bool = False


class WalkForwardRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    n_windows: int = Field(4, ge=1, le=20)
    overlap: float = Field(0.0, ge=0, le=0.99)
    initial_capital: float = Field(100_000.0, gt=0)
    commission_pct: float = Field(0.0, ge=0, lt=1)
    slippage_bps: float = Field(0.0, ge=0)


class WalkForwardRefitRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    param_key: str
    values: list[float] = Field(..., min_length=1)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    n_windows: int = Field(4, ge=2, le=12)
    train_frac: float = Field(0.6, ge=0.3, le=0.9, description="Fraction reserved for the initial training period")
    initial_capital: float = Field(100_000.0, gt=0)
    primary: str = "sharpe"
    commission_pct: float = Field(0.0, ge=0, lt=1)
    slippage_bps: float = Field(0.0, ge=0)


class WalkForwardHeatmapRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    param_key: str
    values: list[float] = Field(..., min_length=1)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    n_windows: int = Field(4, ge=2, le=12)
    initial_capital: float = Field(100_000.0, gt=0)
    primary: str = "sharpe"
    commission_pct: float = Field(0.0, ge=0, lt=1)
    slippage_bps: float = Field(0.0, ge=0)


class SignificanceRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = Field(100_000.0, gt=0)
    n_trials: int = Field(1, ge=1, le=100_000, description="total backtests/configs tried before picking this one")
    n_boot: int = Field(500, ge=50, le=5000)
    rf: float = Field(0.0, ge=0, lt=0.5)
    ann_factor: float = Field(252.0, ge=1)
    commission_pct: float = Field(0.0, ge=0, lt=1)
    slippage_bps: float = Field(0.0, ge=0)


class EnsembleRequest(BaseModel):
    symbol: str
    strategies: list[dict] = Field(..., min_length=2, description='[{"strategy": "...", "strategy_params": {...}}, ...]')
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = Field(100_000.0, gt=0)
    method: str = Field("inverse_vol", description="equal | inverse_vol | consensus")
    commission_pct: float = Field(0.0, ge=0, lt=1)
    slippage_bps: float = Field(0.0, ge=0)
    rf: float = Field(0.0, ge=0, lt=0.5)
    ann_factor: float = Field(252.0, ge=1)


class PortfolioConstructionRequest(BaseModel):
    symbols: list[str] = Field(..., min_length=2)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    l2_gamma: float = Field(0.1, ge=0, le=1, description="covariance shrinkage intensity (0 = raw cov, 1 = diagonal)")
    rf: float = Field(0.0, ge=0, lt=0.5)


class StressBookRequest(BaseModel):
    paper: bool | None = None
    scenarios: list[str] = Field(
        default_factory=list,
        description="Custom stress scenario descriptions to evaluate against the live book (e.g. 'SPY -5%', 'crash -20%', 'all stops gap through').",
    )


class StressTestRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = Field(100_000.0, gt=0)
    vol_multiplier: float = Field(1.0, ge=0.1, le=5)
    fee_multiplier: float = Field(1.0, ge=0, le=100)
    slippage_multiplier: float = Field(1.0, ge=0, le=100)
    crash_pct: float = Field(0.0, ge=0, le=100)
    crash_days: int = Field(0, ge=0, le=1000)
    commission_pct: float = Field(0.0, ge=0, lt=1)
    slippage_bps: float = Field(0.0, ge=0)


class RegimesRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = Field(100_000.0, gt=0)
    n_states: int = Field(3, ge=2, le=5)
    lookback: int = Field(20, ge=5, le=120)
    commission_pct: float = Field(0.0, ge=0, lt=1)
    slippage_bps: float = Field(0.0, ge=0)


class ParamSweepRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    param_key: str
    values: list[float] = Field(..., min_length=1)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = Field(100_000.0, gt=0)
    primary: str = "sharpe"
    commission_pct: float = Field(0.0, ge=0, lt=1)
    slippage_bps: float = Field(0.0, ge=0)


class ScenarioReplayRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = 100_000.0
    scenarios: list[dict] | None = None


class TrainTestRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    param_key: str
    values: list[float] = Field(..., min_length=1)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = 100_000.0
    primary: str = "sharpe"
    train_frac: float = 0.6
    commission_pct: float = 0.0
    slippage_bps: float = 0.0


class CorrelationRequest(BaseModel):
    symbols: list[str]
    start: str = "2000-01-01"
    end: str = "2026-12-31"


class MonteCarloRequest(BaseModel):
    symbol: str
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = Field(100_000.0, gt=0)
    n_sims: int = Field(200, ge=1, le=2000)
    horizon_days: int = Field(252, ge=1, le=5000)


class RetirementRequest(BaseModel):
    symbol: str
    goal_amount: float = Field(..., gt=0, description="target portfolio value at retirement")
    years: float = Field(..., gt=0, description="years until retirement")
    initial_capital: float = Field(0.0, ge=0)
    monthly_contribution: float = Field(0.0, ge=0)
    n_sims: int = Field(400, ge=1, le=2000)
    target_annual_return: float | None = None
    start: str = "2000-01-01"
    end: str = "2026-12-31"


class PortfolioRequest(BaseModel):
    symbols: list[str]
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    start: str = "2000-01-01"
    end: str = "2026-12-31"
    initial_capital: float = 100_000.0
    weights: dict[str, float] = Field(default_factory=dict)
    rebalance: str = "monthly"
    commission_pct: float = 0.0
    slippage_bps: float = 0.0
    sizing_mode: str = "fixed_fraction"
    sizing_params: dict[str, Any] = Field(default_factory=dict)
    risk_params: dict[str, Any] = Field(default_factory=dict)


class ScreenerRequest(BaseModel):
    symbols: list[str] = Field(default_factory=list)
    lookback: int = 252


class BasketRequest(BaseModel):
    symbols: list[str] = Field(default_factory=list)
    count: int = 5
    lookback: int = 252
    momentum_window: int = 252


class CompareRequest(BaseModel):
    symbols: list[str]
    strategies: list[str] = Field(default_factory=list)
    start: str = "2010-01-01"
    end: str = "2026-12-31"
    initial_capital: float = 100_000.0
    commission_pct: float = 0.0
    slippage_bps: float = 0.0
    sizing_mode: str = "fixed_fraction"
    sizing_params: dict[str, Any] = Field(default_factory=dict)
    risk_params: dict[str, Any] = Field(default_factory=dict)
    primary: str = "sharpe"


class RunSaveRequest(BaseModel):
    symbol: str
    benchmark_symbol: str | None = None
    data_coverage: dict[str, Any] = Field(default_factory=dict)
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    start: str
    end: str
    metrics: dict[str, Any] = Field(default_factory=dict)
    name: str = ""
    equity: list[dict] = Field(default_factory=list)


class StrategySaveRequest(BaseModel):
    name: str = ""
    kind: str = "single"  # 'single' | 'portfolio'
    symbol: str | None = None
    symbols: list[str] = Field(default_factory=list)
    strategy: str
    strategy_params: dict[str, Any] = Field(default_factory=dict)
    weights: dict[str, float] = Field(default_factory=dict)
    rebalance: str = "monthly"
    start: str = ""
    end: str = ""
    initial_capital: float = 100_000.0
    commission_pct: float = 0.0
    slippage_bps: float = 0.0
    snapshot: bool = True  # whether to record a performance snapshot if  ready
    metrics: dict[str, Any] = Field(default_factory=dict)
    equity: list[dict] = Field(default_factory=list)


class ShortLocateRequest(BaseModel):
    symbols: list[str] = Field(..., description="Symbols to run a short-locate on (comma/space/newline separated in the UI)")
    paper: bool | None = Field(None, description="Override the brokerage mode (paper/live); defaults to the configured mode")


class LoginRequest(BaseModel):
    username: str = Field(..., description="Account username (see python -m app.core.create_user)")
    password: str = Field(..., description="Account password")


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(..., description="The account's existing password")
    new_password: str = Field(..., description="The replacement password")


class CreateUserRequest(BaseModel):
    username: str = Field(..., description="Login name for the new family member account")
    password: str = Field(..., description="Initial password; shared with them out of band")
    display_name: str = Field("", description="Friendly name shown in the UI")
    role: str = Field("member", description="'member' for family, 'admin' for another administrator")
    must_change_password: bool = Field(
        True, description="Require them to choose their own password at first login"
    )


class UpdateUserRequest(BaseModel):
    display_name: str | None = Field(None, description="Friendly name shown in the UI")
    role: str | None = Field(None, description="'member' or 'admin'")
    disabled: bool | None = Field(None, description="Disable the account and end its sessions")


class ResetPasswordRequest(BaseModel):
    password: str = Field(..., description="New password to set for the account")
    must_change_password: bool = Field(
        True, description="Require them to choose their own password at next login"
    )
