"""Lookup of strategy implementations by name.

The registry is the single place that knows which implementations exist, so
adding a strategy is one import plus one entry. Callers should treat an unknown
name as a configuration error and surface it, never fall back silently to a
different strategy -- that fallback is precisely what PLAN.md F1 describes.
"""

from __future__ import annotations

from typing import Any

from service.bot.strategies.base import BaseStrategy
from service.bot.strategies.custom_rule import CustomRuleStrategy
from service.bot.strategies.mean_reversion import MeanReversionStrategy
from service.bot.strategies.trend_follow import TrendFollowStrategy

_STRATEGIES: dict[str, BaseStrategy] = {
    strategy.name: strategy
    for strategy in (
        TrendFollowStrategy(),
        MeanReversionStrategy(),
        CustomRuleStrategy(),
    )
}

#: Names of every registered strategy.
STRATEGY_NAMES: tuple[str, ...] = tuple(_STRATEGIES)


def get_strategy(strategy_type: str) -> BaseStrategy:
    """Return the implementation for ``strategy_type``.

    Raises :class:`ValueError` rather than a bare ``KeyError`` so callers can
    turn it into a readable 400/500 without an extra translation step.
    """
    try:
        return _STRATEGIES[strategy_type]
    except KeyError:
        raise ValueError(
            f"Unknown strategy type {strategy_type!r}. "
            f"Registered strategies: {', '.join(STRATEGY_NAMES)}."
        ) from None


def list_definitions() -> list[dict[str, Any]]:
    """Every strategy's definition, in registration order (used by the UI)."""
    return [strategy.describe() for strategy in _STRATEGIES.values()]