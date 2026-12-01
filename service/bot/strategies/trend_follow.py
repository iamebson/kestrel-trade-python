"""Moving-average crossover trend following with protective exits."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from service.bot.data.market_feed import Candle
from service.bot.strategies.base import (
    BaseStrategy,
    IndicatorPoint,
    ParamField,
    PositionContext,
    Signal,
    hold,
    protective_exit,
    sma,
)


class TrendFollowStrategy(BaseStrategy):
    """Buy when the fast average crosses above the slow one; exit on the
    reverse cross, or on a stop/target breach."""

    name = "trend_follow"
    display_name = "Trend Following (Moving Average Crossover)"
    summary = (
        "Buys when a shorter price average crosses above a longer average, and "
        "exits on a downward cross or protective stop/target."
    )

    param_fields = (
        ParamField(
            key="fast_period",
            label="Fast Average Window",
            helper="Number of recent candles used for the quick price average.",
            min=2,
            max=50,
            step=1,
            unit="candles",
        ),
        ParamField(
            key="slow_period",
            label="Slow Average Window",
            helper="Longer baseline average; must stay larger than the fast window.",
            min=5,
            max=200,
            step=1,
            unit="candles",
        ),
        ParamField(
            key="stop_loss_pct",
            label="Protective Stop Loss",
            helper="Automatically exit an open position if price drops by this percentage.",
            min=0.5,
            max=25,
            step=0.5,
            unit="%",
        ),
        ParamField(
            key="take_profit_pct",
            label="Profit Target",
            helper="Lock in gains automatically if price rises by this percentage.",
            min=0.5,
            max=100,
            step=0.5,
            unit="%",
        ),
    )

    def _periods(self, params: Mapping[str, float]) -> tuple[int, int]:
        fast = self._int_param(params, "fast_period", 9)
        slow = self._int_param(params, "slow_period", 21)
        return fast, slow

    def required_candles(self, params: Mapping[str, float]) -> int:
        fast, slow = self._periods(params)
        # +2 because the crossover needs the previous bar's averages as well as
        # the current one. Using max() rather than just the slow period keeps
        # this honest even if the parameters were never validated.
        return max(fast, slow) + 2

    def analyze(
        self,
        candles: Sequence[Candle],
        params: Mapping[str, float],
        position: PositionContext | None = None,
    ) -> Signal:
        fast, slow = self._periods(params)
        stop_loss_pct = self._float_param(params, "stop_loss_pct", 2.5)
        take_profit_pct = self._float_param(params, "take_profit_pct", 5.0)

        needed = self.required_candles(params)
        if len(candles) < needed:
            return hold(
                f"Waiting for at least {needed} candles to compute trend averages.",
                candles_available=len(candles),
            )

        closes = [candle.close for candle in candles]
        fast_series = sma(closes, fast)
        slow_series = sma(closes, slow)

        price = closes[-1]
        curr_fast, curr_slow = fast_series[-1], slow_series[-1]
        prev_fast, prev_slow = fast_series[-2], slow_series[-2]

        # Defensive: an unvalidated fast > slow combination could leave values
        # undefined. Hold instead of raising mid-cycle (PLAN.md F11).
        if curr_fast is None or curr_slow is None or prev_fast is None or prev_slow is None:
            return hold(
                "Trend averages are not available yet for these window settings.",
                candles_available=len(candles),
            )

        spread_pct = round((curr_fast - curr_slow) / curr_slow * 100.0, 2)
        metadata = {
            "fast": round(curr_fast, 2),
            "slow": round(curr_slow, 2),
            "spread_pct": spread_pct,
        }

        exit_signal = protective_exit(
            price=price,
            position=position,
            stop_loss_pct=stop_loss_pct,
            take_profit_pct=take_profit_pct,
            extra_metadata=metadata,
        )
        if exit_signal is not None:
            return exit_signal

        if prev_fast <= prev_slow and curr_fast > curr_slow:
            return Signal(
                action="buy",
                reason=(
                    f"Fast {fast}-candle average crossed above slow {slow}-candle "
                    f"average ({spread_pct:+.2f}%)."
                ),
                metadata=metadata,
            )

        if prev_fast >= prev_slow and curr_fast < curr_slow:
            return Signal(
                action="sell",
                reason=(
                    f"Fast {fast}-candle average crossed below slow {slow}-candle "
                    f"average ({spread_pct:.2f}%)."
                ),
                metadata=metadata,
            )

        if curr_fast > curr_slow:
            return hold(f"Uptrend intact: fast average leads slow average by +{spread_pct}%.", **metadata)
        return hold(f"Downtrend intact: fast average trails slow average by {spread_pct}%.", **metadata)

    def compute_indicators(
        self,
        candles: Sequence[Candle],
        params: Mapping[str, float],
    ) -> list[IndicatorPoint]:
        fast, slow = self._periods(params)
        closes = [candle.close for candle in candles]
        fast_series = sma(closes, fast)
        slow_series = sma(closes, slow)

        return [
            IndicatorPoint(
                timestamp=candle.timestamp,
                primary=fast_series[i],
                secondary=slow_series[i],
            )
            for i, candle in enumerate(candles)
        ]