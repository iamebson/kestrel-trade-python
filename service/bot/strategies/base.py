"""The strategy contract, plus the indicator maths every strategy shares.

Two rules govern this module:

1. **Indicators are pinned behaviour.** ``sma``, ``stddev`` and ``rsi`` below
   reproduce the original implementation exactly, including its choice of
   *population* standard deviation for the Bollinger bands. They are verified
   against reference values in ``tests/test_indicators.py``. Changing them
   changes every backtest result ever produced, so change them deliberately or
   not at all.
2. **No strategy may raise on bad input.** A single malformed strategy row must
   never abort a trading cycle, so every strategy returns a ``hold`` signal when
   the data is insufficient or a parameter looks wrong, rather than indexing
   into a missing value. The TypeScript build used unchecked non-null
   assertions here and could throw mid-cycle (PLAN.md F11).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from service.bot.data.market_feed import Candle

SignalAction = Literal["buy", "sell", "hold"]

#: Value returned when a signal carries no numeric metadata.
Metadata = Mapping[str, float | str]


# --------------------------------------------------------------------------
# Value types
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Signal:
    """A strategy's opinion. It carries no size or price: sizing is risk's job."""

    action: SignalAction
    reason: str
    metadata: Metadata = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PositionContext:
    """What a strategy is allowed to know about an open position.

    Strategies use this only for protective exits. They never size, price, or
    decide whether adding to a position is allowed.
    """

    entry_price: float
    qty: float = 0.0

    def change_pct(self, price: float) -> float:
        """Percentage move from entry to ``price``."""
        if self.entry_price <= 0:
            return 0.0
        return (price - self.entry_price) / self.entry_price * 100.0


@dataclass(frozen=True, slots=True)
class ParamField:
    """A description of one tunable parameter, used to render the UI.

    The field names are part of the API contract; the React frontend reads
    ``key``, ``label``, ``helper``, ``min``, ``max``, ``step`` and ``unit``.
    """

    key: str
    label: str
    helper: str
    min: float
    max: float
    step: float
    unit: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "helper": self.helper,
            "min": self.min,
            "max": self.max,
            "step": self.step,
            "unit": self.unit,
        }


@dataclass(frozen=True, slots=True)
class IndicatorPoint:
    """One point on an indicator series, aligned to a candle timestamp."""

    timestamp: int
    primary: float | None = None
    secondary: float | None = None
    upper: float | None = None
    lower: float | None = None
    rsi: float | None = None

    def as_dict(self) -> dict[str, Any]:
        """Serialise, **omitting** fields that are not yet defined.

        Unset indicator values must be absent, not ``null``. The UI was written
        against a payload where an unavailable value was simply missing, so it
        tests for absence (`!== undefined`). An explicit ``null`` slipped past
        those checks and reached `value.toFixed()`, crashing the chart whenever
        the cursor hovered a candle inside an indicator's warm-up window.

        It also mattered numerically: ``Math.min(price, null)`` coerces to ``0``,
        which silently flattened the chart's price scale.
        """
        payload: dict[str, Any] = {"timestamp": self.timestamp}
        for key in ("primary", "secondary", "upper", "lower", "rsi"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload


# --------------------------------------------------------------------------
# Indicator maths
# --------------------------------------------------------------------------


def sma(values: Sequence[float], period: int) -> list[float | None]:
    """Simple moving average. Entries before the window fills are ``None``."""
    out: list[float | None] = [None] * len(values)
    if period <= 0 or len(values) < period:
        return out

    total = 0.0
    for i, value in enumerate(values):
        total += value
        if i >= period:
            total -= values[i - period]
        if i >= period - 1:
            out[i] = total / period
    return out


def stddev(
    values: Sequence[float],
    period: int,
    means: Sequence[float | None],
) -> list[float | None]:
    """**Population** standard deviation over a rolling window.

    Dividing by ``period`` rather than ``period - 1`` matches the Bollinger
    Band convention the original build used. Swapping it would silently widen
    every band by ~2.5% at the default 20-period setting.
    """
    out: list[float | None] = [None] * len(values)
    if period <= 1 or len(values) < period:
        return out

    for i in range(period - 1, len(values)):
        mean = means[i]
        if mean is None:
            continue
        squared = 0.0
        for j in range(i - period + 1, i + 1):
            diff = values[j] - mean
            squared += diff * diff
        out[i] = (squared / period) ** 0.5
    return out


def _rsi_from_averages(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0:
        # No downside at all. If there was also no upside the market is flat,
        # and the neutral reading is 50. The original build returned 100 here,
        # which made a motionless market look maximally overbought and produced
        # spurious sell signals.
        return 50.0 if avg_gain == 0 else 100.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def rsi(closes: Sequence[float], period: int) -> list[float | None]:
    """Wilder's Relative Strength Index.

    The first value appears at index ``period`` (it needs ``period`` changes),
    so a series needs ``period + 1`` closes before anything is defined.
    """
    out: list[float | None] = [None] * len(closes)
    if period <= 0 or len(closes) <= period:
        return out

    gain_sum = 0.0
    loss_sum = 0.0
    for i in range(1, period + 1):
        change = closes[i] - closes[i - 1]
        if change >= 0:
            gain_sum += change
        else:
            loss_sum += -change

    avg_gain = gain_sum / period
    avg_loss = loss_sum / period
    out[period] = _rsi_from_averages(avg_gain, avg_loss)

    for i in range(period + 1, len(closes)):
        change = closes[i] - closes[i - 1]
        gain = change if change > 0 else 0.0
        loss = -change if change < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
        out[i] = _rsi_from_averages(avg_gain, avg_loss)

    return out


# --------------------------------------------------------------------------
# Signal helpers
# --------------------------------------------------------------------------


def hold(reason: str, **metadata: float | str) -> Signal:
    return Signal(action="hold", reason=reason, metadata=metadata)


def protective_exit(
    *,
    price: float,
    position: PositionContext | None,
    stop_loss_pct: float,
    take_profit_pct: float,
    extra_metadata: Metadata | None = None,
) -> Signal | None:
    """Return a sell signal if the position's stop or target has been reached.

    Shared by every strategy so the three cannot drift apart, and so a strategy
    that previously had no stop loss at all (PLAN.md F14) gains one without
    duplicating the comparison.

    Exits are checked *before* entry rules: leaving a losing position matters
    more than opening a new one.
    """
    if position is None or position.entry_price <= 0:
        return None

    change_pct = position.change_pct(price)
    metadata: dict[str, float | str] = dict(extra_metadata or {})

    if change_pct <= -stop_loss_pct:
        metadata["change_pct"] = round(change_pct, 2)
        # The engine uses this marker to let protective exits run even for a
        # strategy that has been switched off (PLAN.md F13).
        metadata["exit"] = "stop_loss"
        return Signal(
            action="sell",
            reason=(
                f"Stop loss triggered at {change_pct:.2f}% below entry "
                f"(${position.entry_price:,.2f})."
            ),
            metadata=metadata,
        )

    if change_pct >= take_profit_pct:
        metadata["change_pct"] = round(change_pct, 2)
        metadata["exit"] = "profit_target"
        return Signal(
            action="sell",
            reason=(
                f"Profit target reached (+{change_pct:.2f}% above entry "
                f"${position.entry_price:,.2f})."
            ),
            metadata=metadata,
        )

    return None


# --------------------------------------------------------------------------
# Contract
# --------------------------------------------------------------------------


class BaseStrategy(ABC):
    """A pluggable signal source.

    Implementations are stateless: all inputs arrive as arguments, so the same
    instance can be safely reused across engines, backtests and API requests.
    """

    name: ClassVar[str]
    display_name: ClassVar[str]
    summary: ClassVar[str]
    param_fields: ClassVar[tuple[ParamField, ...]] = ()

    @abstractmethod
    def analyze(
        self,
        candles: Sequence[Candle],
        params: Mapping[str, float],
        position: PositionContext | None = None,
    ) -> Signal:
        """Evaluate the latest bar and return a signal."""

    @abstractmethod
    def compute_indicators(
        self,
        candles: Sequence[Candle],
        params: Mapping[str, float],
    ) -> list[IndicatorPoint]:
        """Return one indicator point per candle, for charting."""

    @abstractmethod
    def required_candles(self, params: Mapping[str, float]) -> int:
        """How many candles this configuration needs before it can signal.

        The engine must request at least this many, or the strategy sits on
        ``hold`` forever while appearing perfectly configured (PLAN.md F12).
        """

    def describe(self) -> dict[str, Any]:
        """Definition consumed by the API and the strategy picker in the UI."""
        return {
            "name": self.name,
            "displayName": self.display_name,
            "summary": self.summary,
            "paramFields": [field.as_dict() for field in self.param_fields],
        }

    # -- shared parameter access -------------------------------------------
    #
    # Params reach a strategy as a plain mapping. These helpers apply defaults
    # and coerce to int, so a value saved by an older version, or edited
    # directly in the database, cannot raise here.

    @staticmethod
    def _int_param(params: Mapping[str, float], key: str, default: int) -> int:
        try:
            # round() without ndigits already returns an int.
            return round(float(params.get(key, default)))
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _float_param(params: Mapping[str, float], key: str, default: float) -> float:
        try:
            return float(params.get(key, default))
        except (TypeError, ValueError):
            return default