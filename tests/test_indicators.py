"""Indicator maths pinned against reference values.

These numbers are the foundation of every strategy and every backtest result.
If one of these tests fails, the fix is almost never to update the expectation:
it means the maths changed, and every historical result became invalid.
"""

from __future__ import annotations

import itertools

import pytest

from service.bot.strategies.base import (
    IndicatorPoint,
    PositionContext,
    protective_exit,
    rsi,
    sma,
    stddev,
)

# --------------------------------------------------------------------------
# Simple moving average
# --------------------------------------------------------------------------


def test_sma_basic():
    assert sma([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]


def test_sma_period_one_is_identity():
    assert sma([1.0, 2.0, 3.0], 1) == [1.0, 2.0, 3.0]


def test_sma_period_longer_than_series():
    assert sma([1.0, 2.0], 5) == [None, None]


def test_sma_invalid_period_returns_all_none():
    assert sma([1.0, 2.0, 3.0], 0) == [None, None, None]
    assert sma([1.0, 2.0, 3.0], -1) == [None, None, None]


def test_sma_constant_series():
    assert sma([5.0, 5.0, 5.0, 5.0], 2) == [None, 5.0, 5.0, 5.0]


def test_sma_matches_hand_calculation():
    values = [2.0, 4.0, 6.0, 8.0, 10.0]
    expected_3 = [(2 + 4 + 6) / 3, (4 + 6 + 8) / 3, (6 + 8 + 10) / 3]
    assert sma(values, 3)[2:] == expected_3


# --------------------------------------------------------------------------
# Standard deviation (population, not sample)
# --------------------------------------------------------------------------


def test_stddev_is_population_variance():
    values = [1.0, 3.0, 5.0]
    means = sma(values, 3)
    result = stddev(values, 3, means)

    assert result[0] is None
    assert result[1] is None
    # mean 3, squared deviations 4+0+4=8, /3 = 2.6667, sqrt = 1.632993
    # The sample version (dividing by n-1) would give 2.0. It must not.
    assert result[2] == pytest.approx(1.632993, rel=1e-6)


def test_stddev_of_flat_series_is_zero():
    values = [7.0] * 5
    result = stddev(values, 3, sma(values, 3))
    assert result[-1] == 0.0


def test_stddev_requires_matching_means():
    values = [1.0, 2.0, 3.0, 4.0]
    # Means for a longer window leave the short window undefined; the helper
    # must skip those points rather than produce a wrong number.
    means = sma(values, 4)
    result = stddev(values, 2, means)
    assert result[0] is None
    assert result[1] is None
    assert result[2] is None
    assert result[3] is not None


# --------------------------------------------------------------------------
# Relative Strength Index (Wilder)
# --------------------------------------------------------------------------


# Wilder's original worked example. Note: several published reproductions of
# this series quote 70.53 for the first RSI, but that figure requires 3.3506 of
# total gains where these closes provide 3.34. The value below is therefore
# DERIVED from the closes rather than copied from a reference table, so the
# test verifies the formula instead of trusting a number.
WILDER_CLOSES = [
    44.34,
    44.09,
    44.15,
    43.61,
    44.33,
    44.83,
    45.10,
    45.42,
    45.84,
    46.08,
    45.89,
    46.03,
    45.61,
    46.28,
    46.28,
]


def test_rsi_matches_wilder_first_value():
    values = rsi(WILDER_CLOSES, 14)
    assert values[13] is None, "RSI must not exist before period+1 closes"

    # Independent derivation: Wilder's seed is the ratio of the summed gains to
    # the summed losses over the first `period` changes, each divided by period.
    changes = [b - a for a, b in itertools.pairwise(WILDER_CLOSES)]
    first_window = changes[:14]
    avg_gain = sum(c for c in first_window if c > 0) / 14
    avg_loss = sum(-c for c in first_window if c < 0) / 14
    expected = 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)

    assert values[14] == pytest.approx(expected, rel=1e-12)
    # 3.34 gains vs 1.40 losses over 14 changes -> RS 2.385714 -> 70.4641
    assert values[14] == pytest.approx(70.4641, abs=1e-4)


def test_rsi_warmup_is_all_none():
    assert rsi([1.0, 2.0, 3.0, 4.0, 5.0], 5) == [None] * 5


def test_rsi_flat_market_is_neutral():
    # No gains and no losses: 50 is neutral. Returning 100 (as the original
    # build did) made a motionless market look maximally overbought.
    values = rsi([5.0] * 8, 5)
    assert values[5] == 50.0
    assert values[7] == 50.0


def test_rsi_all_gains_is_100():
    closes = [float(i) for i in range(1, 9)]
    assert rsi(closes, 5)[5] == 100.0


def test_rsi_all_losses_is_0():
    closes = [float(i) for i in range(8, 0, -1)]
    value = rsi(closes, 5)[5]
    assert value is not None
    assert value == pytest.approx(0.0)


def test_rsi_stays_in_range():
    closes = [100 + (i % 7) * 3 - (i % 5) * 2 for i in range(60)]
    for value in rsi(closes, 14):
        if value is not None:
            assert 0.0 <= value <= 100.0


# --------------------------------------------------------------------------
# Protective exits
# --------------------------------------------------------------------------


def test_protective_exit_ignores_no_position():
    assert (
        protective_exit(
            price=100.0, position=None, stop_loss_pct=2.5, take_profit_pct=5.0
        )
        is None
    )


def test_protective_exit_fires_on_stop_loss():
    signal = protective_exit(
        price=97.0,
        position=PositionContext(entry_price=100.0),
        stop_loss_pct=2.5,
        take_profit_pct=5.0,
    )
    assert signal is not None
    assert signal.action == "sell"
    assert "Stop loss" in signal.reason
    assert signal.metadata["change_pct"] == -3.0


def test_protective_exit_fires_on_profit_target():
    signal = protective_exit(
        price=106.0,
        position=PositionContext(entry_price=100.0),
        stop_loss_pct=2.5,
        take_profit_pct=5.0,
    )
    assert signal is not None
    assert signal.action == "sell"
    assert "Profit target" in signal.reason


def test_protective_exit_holds_inside_bounds():
    assert (
        protective_exit(
            price=101.0,
            position=PositionContext(entry_price=100.0),
            stop_loss_pct=2.5,
            take_profit_pct=5.0,
        )
        is None
    )


def test_protective_exit_ignores_invalid_entry_price():
    assert (
        protective_exit(
            price=100.0,
            position=PositionContext(entry_price=0.0),
            stop_loss_pct=2.5,
            take_profit_pct=5.0,
        )
        is None
    )


def test_position_change_pct():
    position = PositionContext(entry_price=200.0)
    assert position.change_pct(220.0) == pytest.approx(10.0)
    assert position.change_pct(180.0) == pytest.approx(-10.0)


# --------------------------------------------------------------------------
# Indicator serialisation
# --------------------------------------------------------------------------


def test_indicator_point_omits_unavailable_values():
    """Unset values must be absent, never null.

    The UI tests for absence (`!== undefined`), so an explicit null reached
    `null.toFixed()` and crashed the chart when the cursor hovered a candle
    inside an indicator's warm-up window. Null also coerces to 0 inside
    `Math.min`, which silently flattened the price scale.
    """
    point = IndicatorPoint(timestamp=1_700_000_000_000, primary=10.0)

    assert point.as_dict() == {"timestamp": 1_700_000_000_000, "primary": 10.0}
    assert "rsi" not in point.as_dict()
    assert "upper" not in point.as_dict()


def test_indicator_point_serialises_defined_values():
    point = IndicatorPoint(
        timestamp=1,
        primary=1.5,
        secondary=2.5,
        upper=3.5,
        lower=0.5,
        rsi=55.5,
    )
    payload = point.as_dict()
    assert payload["rsi"] == 55.5
    assert len(payload) == 6


def test_warmup_points_contain_no_nulls():
    """The first candles of any series are inside the warm-up window."""
    from service.bot.data.market_feed import Candle
    from service.bot.strategies.mean_reversion import MeanReversionStrategy

    strategy = MeanReversionStrategy()
    candles = [
        Candle(
            timestamp=i * 900_000,
            open=100.0 + i * 0.1,
            high=100.0 + i * 0.1,
            low=100.0 + i * 0.1,
            close=100.0 + i * 0.1,
            volume=1.0,
        )
        for i in range(60)
    ]
    params = {
        "lookback_period": 20,
        "std_dev": 2.0,
        "rsi_period": 14,
        "rsi_oversold": 32.0,
        "rsi_overbought": 68.0,
        "stop_loss_pct": 2.5,
        "take_profit_pct": 5.0,
    }

    payload = [point.as_dict() for point in strategy.compute_indicators(candles, params)]

    assert payload, "expected indicator points"
    for point in payload:
        assert all(value is not None for value in point.values()), point
    # The warm-up really is empty of values, which is the point.
    assert "rsi" not in payload[0]