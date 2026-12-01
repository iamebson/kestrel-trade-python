"""Validation-bound tests, mirroring the Zod rules the UI was built against.

If a bound here changes, the UI's number inputs change with it -- these limits
are part of the API contract, not an implementation detail.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from service.bot.core import models as m

VALID_TREND = {
    "fast_period": 9,
    "slow_period": 21,
    "stop_loss_pct": 2.5,
    "take_profit_pct": 5.0,
}
VALID_MEAN_REVERSION = {
    "lookback_period": 20,
    "std_dev": 2.0,
    "rsi_period": 14,
    "rsi_oversold": 32,
    "rsi_overbought": 68,
}
VALID_CUSTOM = {
    "buy_rule": 1,
    "sell_rule": 1,
    "fast_period": 9,
    "slow_period": 21,
    "std_dev": 2.0,
    "rsi_period": 14,
    "rsi_oversold": 32,
    "rsi_overbought": 68,
    "stop_loss_pct": 2.5,
    "take_profit_pct": 5.0,
}


# --------------------------------------------------------------------------
# Strategy parameters
# --------------------------------------------------------------------------


def test_valid_trend_params_accepted():
    assert m.validate_strategy_params("trend_follow", VALID_TREND) == VALID_TREND


def test_valid_mean_reversion_params_accepted():
    result = m.validate_strategy_params("mean_reversion", VALID_MEAN_REVERSION)
    # Caller-supplied values survive untouched...
    for key, value in VALID_MEAN_REVERSION.items():
        assert result[key] == value
    # ...and the protective exits are filled in with defaults (F14).
    assert result["stop_loss_pct"] == 2.5
    assert result["take_profit_pct"] == 5.0


def test_valid_custom_params_accepted():
    assert m.validate_strategy_params("custom_rule", VALID_CUSTOM) == VALID_CUSTOM


@pytest.mark.parametrize(
    ("strategy_type", "params"),
    [
        ("trend_follow", {**VALID_TREND, "fast_period": 1}),  # below min
        ("trend_follow", {**VALID_TREND, "slow_period": 201}),  # above max
        ("trend_follow", {**VALID_TREND, "stop_loss_pct": 0.4}),  # below min
        ("mean_reversion", {**VALID_MEAN_REVERSION, "std_dev": 4.5}),  # above max
        ("mean_reversion", {**VALID_MEAN_REVERSION, "rsi_period": 31}),  # above max
        ("custom_rule", {**VALID_CUSTOM, "buy_rule": 5}),  # not a known rule
    ],
)
def test_out_of_range_params_rejected(strategy_type, params):
    with pytest.raises(ValueError):
        m.validate_strategy_params(strategy_type, params)


def test_trend_slow_must_exceed_fast():
    with pytest.raises(ValueError):
        m.validate_strategy_params("trend_follow", {**VALID_TREND, "slow_period": 9})


def test_mean_reversion_overbought_must_exceed_oversold():
    with pytest.raises(ValueError):
        m.validate_strategy_params("mean_reversion", {**VALID_MEAN_REVERSION, "rsi_overbought": 30})


def test_custom_rule_cross_field_rules():
    with pytest.raises(ValueError):
        m.validate_strategy_params("custom_rule", {**VALID_CUSTOM, "slow_period": 9})
    with pytest.raises(ValueError):
        m.validate_strategy_params("custom_rule", {**VALID_CUSTOM, "rsi_overbought": 30})


def test_integer_fields_reject_fractional_values():
    # Matches Zod's z.number().int(): 9.0 is fine, 9.5 is not.
    assert m.validate_strategy_params("trend_follow", {**VALID_TREND, "fast_period": 9.0})
    with pytest.raises(ValueError):
        m.validate_strategy_params("trend_follow", {**VALID_TREND, "fast_period": 9.5})


def test_missing_required_param_rejected():
    incomplete = {k: v for k, v in VALID_TREND.items() if k != "slow_period"}
    with pytest.raises(ValueError):
        m.validate_strategy_params("trend_follow", incomplete)


def test_unknown_param_keys_are_ignored():
    """Parity with Zod's default strip behaviour."""
    result = m.validate_strategy_params("trend_follow", {**VALID_TREND, "legacy_field": 1})
    assert "legacy_field" not in result
    assert result == VALID_TREND


def test_unknown_strategy_type_rejected():
    with pytest.raises(ValueError):
        m.validate_strategy_params("does_not_exist", VALID_TREND)


# --------------------------------------------------------------------------
# Bot configuration
# --------------------------------------------------------------------------


def test_config_update_accepts_partial_payload():
    parsed = m.BotConfigUpdate.model_validate({"max_position_pct": 7.5})
    assert parsed.max_position_pct == 7.5
    assert parsed.bot_mode is None


@pytest.mark.parametrize(
    "payload",
    [
        {"max_position_pct": 0.4},
        {"max_position_pct": 51.0},
        {"max_open_positions": 0},
        {"max_open_positions": 21},
        {"max_daily_drawdown_pct": 0.1},
        {"max_daily_drawdown_pct": 26.0},
        {"bot_mode": "turbo"},
    ],
)
def test_config_update_rejects_out_of_range(payload):
    with pytest.raises(ValidationError):
        m.BotConfigUpdate.model_validate(payload)


def test_config_update_cannot_set_live_confirmed():
    """live_confirmed is only reachable through the confirmation flow."""
    parsed = m.BotConfigUpdate.model_validate({"live_confirmed": True})
    assert not hasattr(parsed, "live_confirmed")


# --------------------------------------------------------------------------
# Strategy create / update
# --------------------------------------------------------------------------


def test_new_strategy_defaults_to_disabled():
    """F22: creating a strategy must not start trading it immediately."""
    parsed = m.CreateStrategy.model_validate(
        {
            "display_name": "My Strategy",
            "strategy_type": "trend_follow",
            "symbol": "BTC-USD",
            "timeframe": "1h",
            "params": VALID_TREND,
        }
    )
    assert parsed.is_enabled is False


def test_new_strategy_enabled_explicitly():
    parsed = m.CreateStrategy.model_validate(
        {
            "display_name": "My Strategy",
            "strategy_type": "trend_follow",
            "symbol": "BTC-USD",
            "timeframe": "1h",
            "is_enabled": True,
            "params": VALID_TREND,
        }
    )
    assert parsed.is_enabled is True


def test_display_name_is_trimmed():
    parsed = m.CreateStrategy.model_validate(
        {
            "display_name": "  Spaced Name  ",
            "strategy_type": "trend_follow",
            "symbol": "BTC-USD",
            "timeframe": "1h",
            "params": VALID_TREND,
        }
    )
    assert parsed.display_name == "Spaced Name"


@pytest.mark.parametrize("name", ["", " ", "x"])
def test_display_name_too_short_rejected(name):
    with pytest.raises(ValidationError):
        m.CreateStrategy.model_validate(
            {
                "display_name": name,
                "strategy_type": "trend_follow",
                "symbol": "BTC-USD",
                "timeframe": "1h",
                "params": VALID_TREND,
            }
        )


@pytest.mark.parametrize("symbol", ["DOGE-USD", "btc-usd", ""])
def test_unsupported_symbol_rejected(symbol):
    with pytest.raises(ValidationError):
        m.CreateStrategy.model_validate(
            {
                "display_name": "Test",
                "strategy_type": "trend_follow",
                "symbol": symbol,
                "timeframe": "1h",
                "params": VALID_TREND,
            }
        )


@pytest.mark.parametrize("timeframe", ["2h", "1m", ""])
def test_unsupported_timeframe_rejected(timeframe):
    with pytest.raises(ValidationError):
        m.CreateStrategy.model_validate(
            {
                "display_name": "Test",
                "strategy_type": "trend_follow",
                "symbol": "BTC-USD",
                "timeframe": timeframe,
                "params": VALID_TREND,
            }
        )


def test_strategy_update_all_fields_optional():
    parsed = m.StrategyUpdate.model_validate({})
    assert parsed.display_name is None
    assert parsed.params is None


# --------------------------------------------------------------------------
# Live confirmation and backtests
# --------------------------------------------------------------------------


def test_live_confirm_requires_both_acknowledgements():
    ok = m.LiveConfirm.model_validate(
        {"confirm_no_withdrawals": True, "confirm_risk_limits": True}
    )
    assert ok.confirm_no_withdrawals is True

    with pytest.raises(ValidationError):
        m.LiveConfirm.model_validate({"confirm_no_withdrawals": True})
    with pytest.raises(ValidationError):
        m.LiveConfirm.model_validate(
            {"confirm_no_withdrawals": False, "confirm_risk_limits": True}
        )


def test_backtest_request_defaults():
    parsed = m.BacktestRequest.model_validate(
        {"strategy_id": 1, "symbol": "BTC-USD", "timeframe": "1h"}
    )
    assert parsed.candle_count == 180
    assert parsed.initial_capital == 10_000


@pytest.mark.parametrize(
    "payload",
    [
        {"strategy_id": 0, "symbol": "BTC-USD", "timeframe": "1h"},
        {"strategy_id": 1, "symbol": "BTC-USD", "timeframe": "1h", "candle_count": 59},
        {"strategy_id": 1, "symbol": "BTC-USD", "timeframe": "1h", "candle_count": 361},
        {"strategy_id": 1, "symbol": "BTC-USD", "timeframe": "1h", "initial_capital": 499},
    ],
)
def test_backtest_request_bounds(payload):
    with pytest.raises(ValidationError):
        m.BacktestRequest.model_validate(payload)


def test_test_order_side_defaults_to_buy():
    parsed = m.TestOrderRequest.model_validate({"strategy_id": 1})
    assert parsed.side == "buy"


def test_test_order_rejects_unknown_side():
    with pytest.raises(ValidationError):
        m.TestOrderRequest.model_validate({"strategy_id": 1, "side": "short"})