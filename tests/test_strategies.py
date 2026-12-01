"""Behavioural tests for the three strategies and the registry.

The point of these tests is not that any strategy is profitable. It is that a
strategy never raises, never signals without enough data, honours protective
exits, and that its thresholds mean what they say.
"""

from __future__ import annotations

import math

import pytest

from service.bot.data.market_feed import Candle
from service.bot.strategies import registry
from service.bot.strategies.base import PositionContext, Signal
from service.bot.strategies.custom_rule import CustomRuleStrategy
from service.bot.strategies.mean_reversion import MeanReversionStrategy
from service.bot.strategies.trend_follow import TrendFollowStrategy

TREND = TrendFollowStrategy()
MEAN_REVERSION = MeanReversionStrategy()
CUSTOM = CustomRuleStrategy()
ALL_STRATEGIES = (TREND, MEAN_REVERSION, CUSTOM)

TREND_PARAMS = {
    "fast_period": 9,
    "slow_period": 21,
    "stop_loss_pct": 2.5,
    "take_profit_pct": 5.0,
}
MEAN_REVERSION_PARAMS = {
    "lookback_period": 20,
    "std_dev": 2.0,
    "rsi_period": 14,
    "rsi_oversold": 32.0,
    "rsi_overbought": 68.0,
    "stop_loss_pct": 2.5,
    "take_profit_pct": 5.0,
}
CUSTOM_PARAMS = {
    "buy_rule": 1,
    "sell_rule": 1,
    "fast_period": 9,
    "slow_period": 21,
    "std_dev": 2.0,
    "rsi_period": 14,
    "rsi_oversold": 32.0,
    "rsi_overbought": 68.0,
    "stop_loss_pct": 2.5,
    "take_profit_pct": 5.0,
}


def make_candles(closes: list[float], start: int = 1_700_000_000_000) -> list[Candle]:
    step = 3_600_000
    return [
        Candle(
            timestamp=start + i * step,
            open=close,
            high=close,
            low=close,
            close=close,
            volume=1.0,
        )
        for i, close in enumerate(closes)
    ]


# --------------------------------------------------------------------------
# Registry
# --------------------------------------------------------------------------


def test_registry_exposes_all_strategies():
    assert set(registry.STRATEGY_NAMES) == {"trend_follow", "mean_reversion", "custom_rule"}


@pytest.mark.parametrize("name", registry.STRATEGY_NAMES)
def test_registry_returns_implementation(name):
    strategy = registry.get_strategy(name)
    assert strategy.name == name


def test_registry_unknown_name_raises_readable_error():
    with pytest.raises(ValueError) as excinfo:
        registry.get_strategy("nope")
    assert "Unknown strategy type" in str(excinfo.value)
    # The message must list what is valid; this is user-facing text.
    assert "trend_follow" in str(excinfo.value)


def test_registry_definitions_shape():
    definitions = registry.list_definitions()
    assert len(definitions) == 3
    for definition in definitions:
        # camelCase keys are part of the API contract consumed by the UI.
        assert set(definition) == {"name", "displayName", "summary", "paramFields"}
        assert definition["paramFields"], f"{definition['name']} has no param fields"


@pytest.mark.parametrize("strategy", ALL_STRATEGIES)
def test_param_fields_are_coherent(strategy):
    keys = [field.key for field in strategy.param_fields]
    assert len(keys) == len(set(keys)), "duplicate parameter keys"
    for field in strategy.param_fields:
        assert field.min < field.max
        assert field.step > 0
        assert field.label and field.helper


# --------------------------------------------------------------------------
# Required history (PLAN.md F12)
# --------------------------------------------------------------------------


def test_trend_required_candles_accounts_for_previous_bar():
    assert TREND.required_candles(TREND_PARAMS) == 21 + 2


def test_trend_required_candles_tracks_large_windows():
    """F12: a valid slow window needs more history than a fixed feed may give."""
    needed = TREND.required_candles({"fast_period": 9, "slow_period": 200})
    assert needed == 202
    assert needed > 90, "a 90-candle feed would leave this config silently inert"


def test_mean_reversion_required_candles():
    assert MEAN_REVERSION.required_candles(MEAN_REVERSION_PARAMS) == max(20, 15) + 1


def test_custom_required_candles():
    assert CUSTOM.required_candles(CUSTOM_PARAMS) == max(21, 9, 15) + 2


@pytest.mark.parametrize(
    ("strategy", "params"),
    [
        (TREND, TREND_PARAMS),
        (MEAN_REVERSION, MEAN_REVERSION_PARAMS),
        (CUSTOM, CUSTOM_PARAMS),
    ],
)
def test_holds_when_history_is_short(strategy, params):
    needed = strategy.required_candles(params)
    closes = [100.0 + i for i in range(needed - 1)]
    signal = strategy.analyze(make_candles(closes), params)
    assert signal.action == "hold"
    assert "Waiting for at least" in signal.reason


# --------------------------------------------------------------------------
# Robustness: no strategy may raise, ever
# --------------------------------------------------------------------------


@pytest.mark.parametrize("strategy", ALL_STRATEGIES)
def test_no_candles_returns_hold(strategy):
    assert strategy.analyze([], {}).action == "hold"


@pytest.mark.parametrize(
    ("strategy", "params"),
    [
        (TREND, {}),
        (MEAN_REVERSION, {}),
        (CUSTOM, {}),
        # Unvalidated nonsense: fast larger than slow, zero-ish sizes.
        (TREND, {"fast_period": 50, "slow_period": 5}),
        (MEAN_REVERSION, {"lookback_period": 0, "rsi_period": 0}),
        (CUSTOM, {"buy_rule": 99, "sell_rule": -1}),
        # Wrong types, as if a value were edited directly in the database.
        (TREND, {"fast_period": "nonsense", "slow_period": None}),
        (CUSTOM, {"buy_rule": "one", "sell_rule": None}),
    ],
)
def test_malformed_params_do_not_raise(strategy, params):
    closes = [100.0 + (i % 5) for i in range(120)]
    signal = strategy.analyze(make_candles(closes), params)  # type: ignore[arg-type]
    assert isinstance(signal, Signal)
    assert signal.action in {"buy", "sell", "hold"}


@pytest.mark.parametrize("strategy", ALL_STRATEGIES)
def test_indicators_align_with_candles(strategy):
    closes = [100.0 + math.sin(i / 3) * 5 for i in range(60)]
    candles = make_candles(closes)
    points = strategy.compute_indicators(candles, {})
    assert len(points) == len(candles)
    for point, candle in zip(points, candles, strict=True):
        assert point.timestamp == candle.timestamp


@pytest.mark.parametrize("strategy", ALL_STRATEGIES)
def test_indicators_on_empty_series(strategy):
    assert strategy.compute_indicators([], {}) == []


# --------------------------------------------------------------------------
# Trend following
# --------------------------------------------------------------------------


def test_trend_follow_buys_on_upward_crossover():
    # Flat, decline, then a sharp recovery: fast crosses above slow on the
    # final bar. Verified against the SMA helper, not assumed.
    closes = [10, 10, 10, 10, 10, 9, 8, 7, 6, 5, 5.1, 9.0]
    params = {"fast_period": 2, "slow_period": 5, "stop_loss_pct": 2.5, "take_profit_pct": 5.0}
    signal = TREND.analyze(make_candles(closes), params)
    assert signal.action == "buy"
    assert "crossed above" in signal.reason


def test_trend_follow_sells_on_downward_crossover():
    closes = [10, 10, 10, 10, 10, 11, 12, 13, 14, 15, 14.9, 11.0]
    params = {"fast_period": 2, "slow_period": 5, "stop_loss_pct": 2.5, "take_profit_pct": 5.0}
    signal = TREND.analyze(make_candles(closes), params)
    assert signal.action == "sell"
    assert "crossed below" in signal.reason


def test_trend_follow_holds_inside_trend():
    closes = [100.0 + i * 0.5 for i in range(40)]
    signal = TREND.analyze(make_candles(closes), TREND_PARAMS)
    assert signal.action == "hold"


def test_trend_follow_stop_loss_takes_precedence():
    closes = [100.0] * 40
    signal = TREND.analyze(
        make_candles(closes), TREND_PARAMS, PositionContext(entry_price=110.0)
    )
    assert signal.action == "sell"
    assert "Stop loss" in signal.reason


def test_trend_follow_profit_target():
    closes = [100.0] * 40
    signal = TREND.analyze(
        make_candles(closes), TREND_PARAMS, PositionContext(entry_price=90.0)
    )
    assert signal.action == "sell"
    assert "Profit target" in signal.reason


# --------------------------------------------------------------------------
# Mean reversion
# --------------------------------------------------------------------------


def test_mean_reversion_holds_on_flat_market():
    closes = [100.0] * 60
    signal = MEAN_REVERSION.analyze(make_candles(closes), MEAN_REVERSION_PARAMS)
    assert signal.action == "hold"
    assert "flat" in signal.reason.lower()


def test_mean_reversion_f14_honours_stop_loss():
    """F14: this strategy previously ignored the open position entirely."""
    closes = [100.0] * 60
    signal = MEAN_REVERSION.analyze(
        make_candles(closes), MEAN_REVERSION_PARAMS, PositionContext(entry_price=110.0)
    )
    assert signal.action == "sell"
    assert "Stop loss" in signal.reason


def test_mean_reversion_f14_honours_profit_target():
    closes = [100.0] * 60
    signal = MEAN_REVERSION.analyze(
        make_candles(closes), MEAN_REVERSION_PARAMS, PositionContext(entry_price=90.0)
    )
    assert signal.action == "sell"
    assert "Profit target" in signal.reason


def test_mean_reversion_signals_respect_their_thresholds():
    """Property check over a wobbling series: whatever fires must satisfy its
    own condition, so a band/RSI mismatch cannot hide behind one data set."""
    closes = [100.0 + math.sin(i / 2.5) * 8 + math.sin(i / 7.0) * 4 for i in range(160)]
    candles = make_candles(closes)
    needed = MEAN_REVERSION.required_candles(MEAN_REVERSION_PARAMS)
    checked = 0

    for end in range(needed, len(candles) + 1):
        signal = MEAN_REVERSION.analyze(candles[:end], MEAN_REVERSION_PARAMS)
        if signal.action == "buy":
            assert signal.metadata["price"] <= signal.metadata["lower_band"] + 0.01
            assert signal.metadata["rsi"] <= MEAN_REVERSION_PARAMS["rsi_oversold"] + 0.05
            checked += 1
        elif signal.action == "sell":
            at_upper = signal.metadata["price"] >= signal.metadata["upper_band"] - 0.01
            overbought = signal.metadata["rsi"] >= MEAN_REVERSION_PARAMS["rsi_overbought"] - 0.05
            assert at_upper or overbought
            checked += 1

    assert checked > 0, "test series never produced a signal; it proves nothing"


# --------------------------------------------------------------------------
# Custom rules
# --------------------------------------------------------------------------


def test_custom_rule_band_rules_do_not_fire_without_volatility():
    closes = [100.0] * 60
    params = {**CUSTOM_PARAMS, "buy_rule": 4, "sell_rule": 4}
    signal = CUSTOM.analyze(make_candles(closes), params)
    assert signal.action == "hold"


def test_custom_rule_ma_cross_entry():
    closes = [10, 10, 10, 10, 10, 9, 8, 7, 6, 5, 5.1, 9.0]
    params = {
        **CUSTOM_PARAMS,
        "buy_rule": 1,
        "sell_rule": 1,
        "fast_period": 2,
        "slow_period": 5,
        "rsi_period": 5,
    }
    signal = CUSTOM.analyze(make_candles(closes), params)
    assert signal.action == "buy"
    assert "Custom Buy" in signal.reason


def _conflicting_rules_params() -> dict[str, float]:
    """Buy rule 2 (price crosses the baseline up) and sell rule 3 (RSI
    overbought) both fire on a single violent up-bar."""
    return {
        **CUSTOM_PARAMS,
        "buy_rule": 2,
        "sell_rule": 3,
        "fast_period": 2,
        "slow_period": 5,
        "rsi_period": 5,
        "rsi_overbought": 52.0,
        "rsi_oversold": 10.0,
        "stop_loss_pct": 2.5,
        "take_profit_pct": 5.0,
    }


CONFLICT_CLOSES = [10, 10, 10, 10, 10, 9, 8, 7, 6, 5, 5, 5, 5, 5, 5, 5, 5, 5, 5, 20]


def test_custom_rule_conflict_takes_the_entry_when_flat():
    signal = CUSTOM.analyze(make_candles(CONFLICT_CLOSES), _conflicting_rules_params())
    assert signal.action == "buy"


def test_custom_rule_conflict_takes_the_exit_when_holding():
    """Deliberate deviation from the original build, which let a buy win a
    conflict even while holding. Adding exposure while an exit rule fires is
    the wrong way round, so an exit takes precedence."""
    signal = CUSTOM.analyze(
        make_candles(CONFLICT_CLOSES),
        _conflicting_rules_params(),
        PositionContext(entry_price=19.5),
    )
    assert signal.action == "sell"


def test_custom_rule_stop_loss_takes_precedence():
    closes = [100.0] * 60
    signal = CUSTOM.analyze(
        make_candles(closes), CUSTOM_PARAMS, PositionContext(entry_price=110.0)
    )
    assert signal.action == "sell"
    assert "Stop loss" in signal.reason