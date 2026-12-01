"""User-composed strategy: pick one buy rule and one sell rule.

Rules are stored as numbers inside ``params_json`` so every parameter stays
numeric and easy to validate. The encoding matches the original build:

===== ====== ========================================== ==============================================
Value  Buy    Meaning                                    Sell meaning
===== ====== ========================================== ==============================================
1      buy    Fast MA crosses above Slow MA              Fast MA crosses below Slow MA
2      buy    Price crosses above the baseline MA        Price crosses below the baseline MA
3      buy    RSI drops to/below the buy threshold       RSI rises to/above the sell threshold
4      buy    Price touches the lower band               Price touches the upper band
===== ====== ========================================== ==============================================
"""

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
    rsi,
    sma,
    stddev,
)

BUY_RULE_LABELS: dict[int, str] = {
    1: "Fast MA crosses above Slow MA",
    2: "Price crosses above Moving Average",
    3: "RSI drops below Buy Threshold",
    4: "Price touches Lower Bollinger Band",
}

SELL_RULE_LABELS: dict[int, str] = {
    1: "Fast MA crosses below Slow MA",
    2: "Price crosses below Moving Average",
    3: "RSI rises above Sell Threshold",
    4: "Price touches Upper Bollinger Band",
}


class CustomRuleStrategy(BaseStrategy):
    """Two independently chosen rules, plus the shared protective exits."""

    name = "custom_rule"
    display_name = "Custom Rule Strategy"
    summary = (
        "Combines user-selected entry and exit rules using moving averages, RSI "
        "momentum, volatility bands, and stop/target protection."
    )

    param_fields = (
        ParamField(
            key="fast_period",
            label="Fast Average Window",
            helper="Short-term moving average window (used by MA rules).",
            min=2,
            max=50,
            step=1,
            unit="candles",
        ),
        ParamField(
            key="slow_period",
            label="Slow / Baseline Average Window",
            helper="Baseline moving average or Bollinger window.",
            min=5,
            max=200,
            step=1,
            unit="candles",
        ),
        ParamField(
            key="std_dev",
            label="Band Width Multiplier",
            helper="Volatility multiplier for Bollinger Band rules.",
            min=0.5,
            max=4.0,
            step=0.1,
            unit="\u03c3",
        ),
        ParamField(
            key="rsi_period",
            label="RSI Window",
            helper="Candles used for RSI momentum calculation.",
            min=5,
            max=30,
            step=1,
            unit="candles",
        ),
        ParamField(
            key="rsi_oversold",
            label="RSI Buy Threshold",
            helper="Trigger buy when RSI drops at or below this value.",
            min=10,
            max=48,
            step=1,
            unit="RSI",
        ),
        ParamField(
            key="rsi_overbought",
            label="RSI Sell Threshold",
            helper="Trigger sell when RSI rises at or above this value.",
            min=52,
            max=90,
            step=1,
            unit="RSI",
        ),
        ParamField(
            key="stop_loss_pct",
            label="Protective Stop Loss",
            helper="Automatically exit if price drops by this percentage from entry.",
            min=0.5,
            max=25,
            step=0.5,
            unit="%",
        ),
        ParamField(
            key="take_profit_pct",
            label="Profit Target",
            helper="Automatically take profit if price rises by this percentage from entry.",
            min=0.5,
            max=100,
            step=0.5,
            unit="%",
        ),
    )

    def _settings(self, params: Mapping[str, float]) -> dict[str, float]:
        return {
            "buy_rule": self._int_param(params, "buy_rule", 1),
            "sell_rule": self._int_param(params, "sell_rule", 1),
            "fast": self._int_param(params, "fast_period", 9),
            "slow": self._int_param(params, "slow_period", 21),
            "multiplier": self._float_param(params, "std_dev", 2.0),
            "rsi_period": self._int_param(params, "rsi_period", 14),
            "oversold": self._float_param(params, "rsi_oversold", 32.0),
            "overbought": self._float_param(params, "rsi_overbought", 68.0),
            "stop_loss_pct": self._float_param(params, "stop_loss_pct", 2.5),
            "take_profit_pct": self._float_param(params, "take_profit_pct", 5.0),
        }

    def required_candles(self, params: Mapping[str, float]) -> int:
        settings = self._settings(params)
        return int(max(settings["slow"], settings["fast"], settings["rsi_period"] + 1) + 2)

    def analyze(
        self,
        candles: Sequence[Candle],
        params: Mapping[str, float],
        position: PositionContext | None = None,
    ) -> Signal:
        settings = self._settings(params)
        buy_rule = int(settings["buy_rule"])
        sell_rule = int(settings["sell_rule"])
        fast = int(settings["fast"])
        slow = int(settings["slow"])
        multiplier = settings["multiplier"]
        rsi_period = int(settings["rsi_period"])

        needed = self.required_candles(params)
        if len(candles) < needed:
            return hold(
                f"Waiting for at least {needed} candles to evaluate custom rules.",
                candles_available=len(candles),
            )

        closes = [candle.close for candle in candles]
        fast_series = sma(closes, fast)
        slow_series = sma(closes, slow)
        sigmas = stddev(closes, slow, slow_series)
        rsi_series = rsi(closes, rsi_period)

        price = closes[-1]
        prev_price = closes[-2]
        curr_fast, prev_fast = fast_series[-1], fast_series[-2]
        curr_slow, prev_slow = slow_series[-1], slow_series[-2]
        sigma = sigmas[-1]
        momentum = rsi_series[-1]

        if (
            curr_fast is None
            or prev_fast is None
            or curr_slow is None
            or prev_slow is None
            or momentum is None
        ):
            return hold(
                "Indicator values are not available yet for these window settings.",
                candles_available=len(candles),
            )

        metadata = {
            "price": round(price, 2),
            "fast": round(curr_fast, 2),
            "slow": round(curr_slow, 2),
            "rsi": round(momentum, 1),
        }

        exit_signal = protective_exit(
            price=price,
            position=position,
            stop_loss_pct=settings["stop_loss_pct"],
            take_profit_pct=settings["take_profit_pct"],
            extra_metadata=metadata,
        )
        if exit_signal is not None:
            return exit_signal

        # Bands only exist when the window has some spread. Without this, a
        # motionless market puts price exactly on both bands and every band
        # rule fires at once.
        has_bands = sigma is not None and sigma > 0
        upper = curr_slow + multiplier * sigma if has_bands else None  # type: ignore[operator]
        lower = curr_slow - multiplier * sigma if has_bands else None  # type: ignore[operator]

        buy_signal = self._evaluate_buy(
            rule=buy_rule,
            price=price,
            prev_price=prev_price,
            curr_fast=curr_fast,
            prev_fast=prev_fast,
            curr_slow=curr_slow,
            prev_slow=prev_slow,
            momentum=momentum,
            oversold=settings["oversold"],
            lower=lower,
            slow_period=slow,
            fast_period=fast,
            metadata=metadata,
        )
        sell_signal = self._evaluate_sell(
            rule=sell_rule,
            price=price,
            prev_price=prev_price,
            curr_fast=curr_fast,
            prev_fast=prev_fast,
            curr_slow=curr_slow,
            prev_slow=prev_slow,
            momentum=momentum,
            overbought=settings["overbought"],
            upper=upper,
            slow_period=slow,
            fast_period=fast,
            metadata=metadata,
        )

        # Conflict policy: when holding, an exit wins over a new entry. Opening
        # more exposure while a rule is asking to leave is the wrong way round.
        # When flat, entry wins, matching the original evaluation order.
        if position is not None and sell_signal is not None:
            return sell_signal
        if buy_signal is not None:
            return buy_signal
        if sell_signal is not None:
            return sell_signal

        watching = (
            f"Watching custom rules ({BUY_RULE_LABELS.get(buy_rule, 'Buy')} / "
            f"{SELL_RULE_LABELS.get(sell_rule, 'Sell')}) \u00b7 RSI {momentum:.1f}."
        )
        return hold(watching, **metadata)

    # -- rule evaluation ---------------------------------------------------

    @staticmethod
    def _evaluate_buy(
        *,
        rule: int,
        price: float,
        prev_price: float,
        curr_fast: float,
        prev_fast: float,
        curr_slow: float,
        prev_slow: float,
        momentum: float,
        oversold: float,
        lower: float | None,
        slow_period: int,
        fast_period: int,
        metadata: Mapping[str, float | str],
    ) -> Signal | None:
        if rule == 1 and prev_fast <= prev_slow and curr_fast > curr_slow:
            return Signal(
                action="buy",
                reason=(
                    f"Custom Buy: Fast {fast_period} MA crossed above Slow "
                    f"{slow_period} MA."
                ),
                metadata=metadata,
            )
        if rule == 2 and prev_price <= prev_slow and price > curr_slow:
            return Signal(
                action="buy",
                reason=(
                    f"Custom Buy: Price (${price:,.2f}) crossed above "
                    f"{slow_period}-candle MA (${curr_slow:,.2f})."
                ),
                metadata=metadata,
            )
        if rule == 3 and momentum <= oversold:
            return Signal(
                action="buy",
                reason=(
                    f"Custom Buy: RSI ({momentum:.1f}) dropped to or below "
                    f"threshold ({oversold:g})."
                ),
                metadata=metadata,
            )
        if rule == 4 and lower is not None and price <= lower:
            return Signal(
                action="buy",
                reason=(
                    f"Custom Buy: Price (${price:,.2f}) touched lower band "
                    f"(${lower:,.2f})."
                ),
                metadata=metadata,
            )
        return None

    @staticmethod
    def _evaluate_sell(
        *,
        rule: int,
        price: float,
        prev_price: float,
        curr_fast: float,
        prev_fast: float,
        curr_slow: float,
        prev_slow: float,
        momentum: float,
        overbought: float,
        upper: float | None,
        slow_period: int,
        fast_period: int,
        metadata: Mapping[str, float | str],
    ) -> Signal | None:
        if rule == 1 and prev_fast >= prev_slow and curr_fast < curr_slow:
            return Signal(
                action="sell",
                reason=(
                    f"Custom Sell: Fast {fast_period} MA crossed below Slow "
                    f"{slow_period} MA."
                ),
                metadata=metadata,
            )
        if rule == 2 and prev_price >= prev_slow and price < curr_slow:
            return Signal(
                action="sell",
                reason=(
                    f"Custom Sell: Price (${price:,.2f}) crossed below "
                    f"{slow_period}-candle MA (${curr_slow:,.2f})."
                ),
                metadata=metadata,
            )
        if rule == 3 and momentum >= overbought:
            return Signal(
                action="sell",
                reason=(
                    f"Custom Sell: RSI ({momentum:.1f}) reached or exceeded "
                    f"threshold ({overbought:g})."
                ),
                metadata=metadata,
            )
        if rule == 4 and upper is not None and price >= upper:
            return Signal(
                action="sell",
                reason=(
                    f"Custom Sell: Price (${price:,.2f}) reached upper band "
                    f"(${upper:,.2f})."
                ),
                metadata=metadata,
            )
        return None

    def compute_indicators(
        self,
        candles: Sequence[Candle],
        params: Mapping[str, float],
    ) -> list[IndicatorPoint]:
        settings = self._settings(params)
        fast = int(settings["fast"])
        slow = int(settings["slow"])
        multiplier = settings["multiplier"]
        rsi_period = int(settings["rsi_period"])

        closes = [candle.close for candle in candles]
        fast_series = sma(closes, fast)
        slow_series = sma(closes, slow)
        sigmas = stddev(closes, slow, slow_series)
        rsi_series = rsi(closes, rsi_period)

        points: list[IndicatorPoint] = []
        for i, candle in enumerate(candles):
            mean = slow_series[i]
            sigma = sigmas[i]
            has_band = mean is not None and sigma is not None
            points.append(
                IndicatorPoint(
                    timestamp=candle.timestamp,
                    primary=fast_series[i],
                    secondary=mean,
                    upper=mean + multiplier * sigma if has_band else None,  # type: ignore[operator]
                    lower=mean - multiplier * sigma if has_band else None,  # type: ignore[operator]
                    rsi=rsi_series[i],
                )
            )
        return points