"""Bollinger bands plus RSI mean reversion.

Difference from the original build: this strategy now honours stop-loss and
profit-target exits (PLAN.md F14). Previously it ignored the open position
entirely, so a position opened on a dip had no exit except the opposite band
condition -- on a market that keeps falling, that could be a long way down.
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


class MeanReversionStrategy(BaseStrategy):
    """Buy dips below the lower band while momentum is oversold; exit on a
    return to the upper band, overbought momentum, or a stop/target breach."""

    name = "mean_reversion"
    display_name = "Mean Reversion (Bollinger + RSI)"
    summary = (
        "Buys temporary dips below the lower price band when momentum looks "
        "oversold, and sells rebounds near the upper band."
    )

    param_fields = (
        ParamField(
            key="lookback_period",
            label="Band Lookback Window",
            helper="Candles used to measure the average price and normal volatility band.",
            min=5,
            max=100,
            step=1,
            unit="candles",
        ),
        ParamField(
            key="std_dev",
            label="Band Width Multiplier",
            helper="How wide the upper and lower bands sit around the average price.",
            min=0.5,
            max=4.0,
            step=0.1,
            unit="\u03c3",
        ),
        ParamField(
            key="rsi_period",
            label="Momentum (RSI) Window",
            helper="Candles used to gauge whether recent buying or selling is stretched.",
            min=5,
            max=30,
            step=1,
            unit="candles",
        ),
        ParamField(
            key="rsi_oversold",
            label="Oversold Buy Threshold",
            helper="RSI level below which selling pressure is considered stretched.",
            min=10,
            max=45,
            step=1,
            unit="RSI",
        ),
        ParamField(
            key="rsi_overbought",
            label="Overbought Sell Threshold",
            helper="RSI level above which buying pressure is considered stretched.",
            min=55,
            max=90,
            step=1,
            unit="RSI",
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

    def _settings(self, params: Mapping[str, float]) -> tuple[int, float, int]:
        lookback = self._int_param(params, "lookback_period", 20)
        multiplier = self._float_param(params, "std_dev", 2.0)
        rsi_period = self._int_param(params, "rsi_period", 14)
        return lookback, multiplier, rsi_period

    def required_candles(self, params: Mapping[str, float]) -> int:
        lookback, _, rsi_period = self._settings(params)
        # RSI needs one extra close beyond its period; the +1 gives the bands
        # one settled bar to lean on.
        return max(lookback, rsi_period + 1) + 1

    def analyze(
        self,
        candles: Sequence[Candle],
        params: Mapping[str, float],
        position: PositionContext | None = None,
    ) -> Signal:
        lookback, multiplier, rsi_period = self._settings(params)
        oversold = self._float_param(params, "rsi_oversold", 32.0)
        overbought = self._float_param(params, "rsi_overbought", 68.0)
        stop_loss_pct = self._float_param(params, "stop_loss_pct", 2.5)
        take_profit_pct = self._float_param(params, "take_profit_pct", 5.0)

        needed = self.required_candles(params)
        if len(candles) < needed:
            return hold(
                f"Waiting for at least {needed} candles to calculate volatility bands and RSI.",
                candles_available=len(candles),
            )

        closes = [candle.close for candle in candles]
        means = sma(closes, lookback)
        sigmas = stddev(closes, lookback, means)
        rsi_series = rsi(closes, rsi_period)

        price = closes[-1]
        mean = means[-1]
        sigma = sigmas[-1]
        momentum = rsi_series[-1]

        if mean is None or sigma is None or momentum is None:
            return hold(
                "Volatility bands are not available yet for these window settings.",
                candles_available=len(candles),
            )

        upper = mean + multiplier * sigma
        lower = mean - multiplier * sigma
        metadata = {
            "price": round(price, 2),
            "upper_band": round(upper, 2),
            "lower_band": round(lower, 2),
            "rsi": round(momentum, 1),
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

        if sigma == 0:
            # A motionless market has no band to bounce off. Emitting signals
            # here would produce constant noise (and, before the RSI fix, a
            # stream of meaningless sells).
            return hold("Price is flat: no volatility band to trade against.", **metadata)

        if price <= lower and momentum <= oversold:
            return Signal(
                action="buy",
                reason=(
                    f"Price (${price:,.2f}) dipped to lower band (${lower:,.2f}) "
                    f"with oversold RSI ({momentum:.1f})."
                ),
                metadata=metadata,
            )

        if price >= upper or momentum >= overbought:
            reason = (
                f"Price (${price:,.2f}) reached upper band (${upper:,.2f}), "
                "taking mean-reversion exit."
                if price >= upper
                else f"Momentum reached overbought RSI ({momentum:.1f} \u2265 {overbought})."
            )
            return Signal(action="sell", reason=reason, metadata=metadata)

        return hold(
            f"Price (${price:,.2f}) sits inside normal bands "
            f"(${lower:,.2f} \u2013 ${upper:,.2f}) with neutral RSI ({momentum:.1f}).",
            **metadata,
        )

    def compute_indicators(
        self,
        candles: Sequence[Candle],
        params: Mapping[str, float],
    ) -> list[IndicatorPoint]:
        lookback, multiplier, rsi_period = self._settings(params)
        closes = [candle.close for candle in candles]
        means = sma(closes, lookback)
        sigmas = stddev(closes, lookback, means)
        rsi_series = rsi(closes, rsi_period)

        points: list[IndicatorPoint] = []
        for i, candle in enumerate(candles):
            mean = means[i]
            sigma = sigmas[i]
            has_band = mean is not None and sigma is not None
            points.append(
                IndicatorPoint(
                    timestamp=candle.timestamp,
                    primary=mean,
                    upper=mean + multiplier * sigma if has_band else None,  # type: ignore[operator]
                    lower=mean - multiplier * sigma if has_band else None,  # type: ignore[operator]
                    rsi=rsi_series[i],
                )
            )
        return points