"""Validation schemas for everything the operator can change from the UI.

These mirror the bounds the TypeScript build enforced with Zod, with three
deliberate differences, each tied to a finding in PLAN.md:

* New strategies default to **disabled** (F22). The TypeScript build defaulted
  to enabled, so creating one started trading it on the next loop cycle.
* Params are validated when they are **read** as well as when written, via
  :func:`validate_strategy_params`. Validating only on write let a bad row
  reach the strategies and crash a cycle (F11).
* Cross-field rules (slow > fast, overbought > oversold) are model validators,
  so they cannot be bypassed by validating fields individually.

Unknown keys are ignored, matching Zod's default ``strip`` behaviour: an older
UI sending a field we have since removed must not start failing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

BotMode = Literal["backtest", "paper", "live"]
OrderSide = Literal["buy", "sell"]
OrderStatus = Literal["open", "filled", "canceled", "rejected"]
LogLevel = Literal["INFO", "WARN", "ERROR"]
StrategyType = Literal["trend_follow", "mean_reversion", "custom_rule"]

SUPPORTED_STRATEGY_TYPES: tuple[str, ...] = ("trend_follow", "mean_reversion", "custom_rule")

ALLOWED_SYMBOLS: tuple[str, ...] = ("BTC-USD", "ETH-USD", "SOL-USD")
ALLOWED_TIMEFRAMES: tuple[str, ...] = ("5m", "15m", "1h", "4h", "1d")

#: Smallest order the risk manager will place, in quote currency.
MIN_ORDER_NOTIONAL_USD = 10.0


class _InputSchema(BaseModel):
    """Base for request bodies: ignore unknown keys, forbid nothing else."""

    model_config = ConfigDict(extra="ignore")


# --------------------------------------------------------------------------
# Row shapes (what the database returns)
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class BotConfigRow:
    id: int
    bot_mode: BotMode
    is_running: int
    live_confirmed: int
    max_position_pct: float
    max_open_positions: int
    max_daily_drawdown_pct: float
    day_start_tz: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> BotConfigRow:
        return cls(**{field: row[field] for field in cls.__slots__})  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class StrategyRow:
    id: int
    name: str
    strategy_type: str
    display_name: str
    symbol: str
    timeframe: str
    is_enabled: int
    is_custom: int
    params_json: str
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> StrategyRow:
        return cls(**{field: row[field] for field in cls.__slots__})  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class BalanceRow:
    mode: str
    asset: str
    free: float
    locked: float
    updated_at: str

    @classmethod
    def from_row(cls, row: Any) -> BalanceRow:
        return cls(**{field: row[field] for field in cls.__slots__})  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class OrderRow:
    id: int
    mode: str
    strategy_id: int
    exchange_order_id: str | None
    symbol: str
    side: OrderSide
    qty: float
    price: float
    fee: float
    status: OrderStatus
    pnl: float | None
    reason: str | None
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> OrderRow:
        return cls(**{field: row[field] for field in cls.__slots__})  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class DailyMetricRow:
    trade_date: str
    mode: str
    starting_equity: float
    equity_mark: float
    realized_pnl: float
    kill_switch_triggered: int

    @classmethod
    def from_row(cls, row: Any) -> DailyMetricRow:
        return cls(**{field: row[field] for field in cls.__slots__})  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class SystemLogRow:
    id: int
    level: LogLevel
    source: str
    message: str
    created_at: str

    @classmethod
    def from_row(cls, row: Any) -> SystemLogRow:
        return cls(**{field: row[field] for field in cls.__slots__})  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# Bot configuration
# --------------------------------------------------------------------------


class BotConfigUpdate(_InputSchema):
    """Partial update. Omitted fields keep their stored value."""

    bot_mode: BotMode | None = None
    is_running: bool | None = None
    max_position_pct: float | None = Field(default=None, ge=0.5, le=50.0)
    max_open_positions: int | None = Field(default=None, ge=1, le=20)
    max_daily_drawdown_pct: float | None = Field(default=None, ge=0.5, le=25.0)
    # live_confirmed is intentionally absent: it can only be set by completing
    # the live-mode confirmation flow, never by a generic config update.
    day_start_tz: str | None = Field(default=None, min_length=1, max_length=64)


# --------------------------------------------------------------------------
# Strategy parameters
# --------------------------------------------------------------------------


class TrendFollowParams(_InputSchema):
    fast_period: int = Field(ge=2, le=50)
    slow_period: int = Field(ge=5, le=200)
    stop_loss_pct: float = Field(ge=0.5, le=25.0)
    take_profit_pct: float = Field(ge=0.5, le=100.0)

    @model_validator(mode="after")
    def _slow_must_exceed_fast(self) -> TrendFollowParams:
        if self.slow_period <= self.fast_period:
            raise ValueError("slow_period must be strictly greater than fast_period")
        return self


class MeanReversionParams(_InputSchema):
    lookback_period: int = Field(ge=5, le=100)
    std_dev: float = Field(ge=0.5, le=4.0)
    rsi_period: int = Field(ge=5, le=30)
    rsi_oversold: float = Field(ge=10, le=45)
    rsi_overbought: float = Field(ge=55, le=90)
    # Defaulted rather than required: rows seeded before this change (and the
    # original build) carry no stop settings, and they must keep validating
    # while gaining a protective exit (PLAN.md F14).
    stop_loss_pct: float = Field(default=2.5, ge=0.5, le=25.0)
    take_profit_pct: float = Field(default=5.0, ge=0.5, le=100.0)

    @model_validator(mode="after")
    def _overbought_must_exceed_oversold(self) -> MeanReversionParams:
        if self.rsi_overbought <= self.rsi_oversold:
            raise ValueError("rsi_overbought must be greater than rsi_oversold")
        return self


class CustomRuleParams(_InputSchema):
    buy_rule: int = Field(ge=1, le=4)
    sell_rule: int = Field(ge=1, le=4)
    fast_period: int = Field(ge=2, le=50)
    slow_period: int = Field(ge=5, le=200)
    std_dev: float = Field(ge=0.5, le=4.0)
    rsi_period: int = Field(ge=5, le=30)
    rsi_oversold: float = Field(ge=10, le=48)
    rsi_overbought: float = Field(ge=52, le=90)
    stop_loss_pct: float = Field(ge=0.5, le=25.0)
    take_profit_pct: float = Field(ge=0.5, le=100.0)

    @model_validator(mode="after")
    def _cross_field_rules(self) -> CustomRuleParams:
        if self.slow_period <= self.fast_period:
            raise ValueError("slow_period must be strictly greater than fast_period")
        if self.rsi_overbought <= self.rsi_oversold:
            raise ValueError("rsi_overbought must be greater than rsi_oversold")
        return self


PARAM_SCHEMAS: dict[str, type[BaseModel]] = {
    "trend_follow": TrendFollowParams,
    "mean_reversion": MeanReversionParams,
    "custom_rule": CustomRuleParams,
}


def validate_strategy_params(strategy_type: str, params: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalise parameters for one strategy type.

    Raises :class:`ValueError` with a readable message, which is what the API
    layer turns into a 400 response. Every caller that loads a strategy row
    should go through here, so a malformed row fails at the point of use with
    a clear reason instead of raising deep inside indicator maths.
    """
    schema = PARAM_SCHEMAS.get(strategy_type)
    if schema is None:
        raise ValueError(
            f"Unknown strategy type {strategy_type!r}. "
            f"Expected one of: {', '.join(sorted(PARAM_SCHEMAS))}."
        )
    try:
        validated = schema.model_validate(params)
    except Exception as exc:  # pydantic.ValidationError, kept out of the API's import surface
        raise ValueError(f"Invalid parameters for {strategy_type}: {exc}") from exc
    return validated.model_dump(mode="json")


# --------------------------------------------------------------------------
# Strategy create / update
# --------------------------------------------------------------------------

_DisplayName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=2, max_length=80),
]


class CreateStrategy(_InputSchema):
    display_name: _DisplayName
    strategy_type: StrategyType
    symbol: Literal["BTC-USD", "ETH-USD", "SOL-USD"]
    timeframe: Literal["5m", "15m", "1h", "4h", "1d"]
    # Disabled by default: see F22. The UI sends an explicit value.
    is_enabled: bool = False
    params: dict[str, float]


class StrategyUpdate(_InputSchema):
    display_name: _DisplayName | None = None
    symbol: Literal["BTC-USD", "ETH-USD", "SOL-USD"] | None = None
    timeframe: Literal["5m", "15m", "1h", "4h", "1d"] | None = None
    is_enabled: bool | None = None
    params: dict[str, float] | None = None


# --------------------------------------------------------------------------
# Live mode, backtests
# --------------------------------------------------------------------------


class LiveConfirm(_InputSchema):
    """Both acknowledgements must be literally true to unlock live mode."""

    confirm_no_withdrawals: Literal[True]
    confirm_risk_limits: Literal[True]
    secret: str | None = Field(default=None, max_length=512)


class BacktestRequest(_InputSchema):
    strategy_id: int = Field(gt=0)
    symbol: Literal["BTC-USD", "ETH-USD", "SOL-USD"]
    timeframe: Literal["5m", "15m", "1h", "4h", "1d"]
    candle_count: int = Field(default=180, ge=60, le=360)
    initial_capital: float = Field(default=10_000, ge=500, le=1_000_000)


class TestOrderRequest(_InputSchema):
    strategy_id: int = Field(gt=0)
    side: Literal["buy", "sell"] = "buy"