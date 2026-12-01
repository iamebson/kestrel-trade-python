"""Position sizing, shared by the live risk check and the backtest simulator.

This module exists so that "how big may this order be" has exactly one answer.
PLAN.md F4 records why that matters: the original build sized orders in two
places with two different rules, so its backtest described a strategy the live
engine could not run.

Everything here is pure: no database, no clock, no network. Callers supply the
numbers, which makes the arithmetic directly testable.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from service.bot.core.models import MIN_ORDER_NOTIONAL_USD

#: A holding worth less than this counts as flat rather than as a position.
MIN_POSITION_VALUE_USD = 5.0

#: Fraction of spare cash a buy may use, leaving room for the fee so the balance
#: can never be overdrawn by rounding.
CASH_HEADROOM = 0.998

#: Default fee assumption, overridable by whoever owns the real fee schedule.
DEFAULT_FEE_RATE = 0.001

#: Quantities are truncated to this many decimals, never rounded up.
QTY_DECIMALS = 6

# Sizing outcomes.
OK = "ok"
POSITION_CAP = "position_cap"
MAX_POSITIONS = "max_positions"
MIN_NOTIONAL = "min_notional"


@dataclass(frozen=True, slots=True)
class SizingDecision:
    """The sized order, or the reason it could not be sized."""

    qty: float
    notional: float
    cap_usd: float
    allowance_usd: float
    code: str

    @property
    def approved(self) -> bool:
        return self.code == OK


def truncate(value: float, decimals: int = QTY_DECIMALS) -> float:
    """Truncate, never round up: a rounded-up quantity can exceed the allowance."""
    factor = 10**decimals
    return math.floor(value * factor) / factor


def size_buy(
    *,
    equity: float,
    current_exposure: float,
    usd_free: float,
    price: float,
    max_position_pct: float,
    open_positions: int,
    max_open_positions: int,
    fee_rate: float = DEFAULT_FEE_RATE,
) -> SizingDecision:
    """Size a buy against a per-asset ceiling.

    ``current_exposure`` is what the asset is worth *now*, so repeated signals
    draw from one shared allowance rather than each getting a fresh percentage.
    """
    pct_fraction = max_position_pct / 100.0
    cap_usd = equity * pct_fraction
    allowance = cap_usd - current_exposure

    if allowance < MIN_ORDER_NOTIONAL_USD:
        return SizingDecision(0.0, 0.0, cap_usd, allowance, POSITION_CAP)

    already_held = current_exposure >= MIN_POSITION_VALUE_USD
    if not already_held and open_positions >= max_open_positions:
        return SizingDecision(0.0, 0.0, cap_usd, allowance, MAX_POSITIONS)

    # The fee is paid out of equity, which shrinks the cap by fee * pct. Solving
    # allowance >= notional * (1 + pct * fee) keeps the ceiling satisfied *after*
    # the fill; ignoring it lets every purchase overshoot by the fee.
    max_by_cap = allowance / (1.0 + pct_fraction * fee_rate)
    spendable = min(max_by_cap, usd_free * CASH_HEADROOM)

    if spendable < MIN_ORDER_NOTIONAL_USD:
        return SizingDecision(0.0, 0.0, cap_usd, allowance, MIN_NOTIONAL)

    qty = truncate(spendable / price)
    if qty <= 0:
        return SizingDecision(0.0, 0.0, cap_usd, allowance, MIN_NOTIONAL)

    return SizingDecision(qty, qty * price, cap_usd, allowance, OK)


def sellable_qty(free_qty: float, price: float) -> float:
    """How much of a holding may be sold, truncated to the quantity precision.

    Returns ``0.0`` when the holding is below the minimum order size, so callers
    can distinguish "nothing to sell" from "sell a small amount".
    """
    if free_qty <= 0 or free_qty * price < MIN_ORDER_NOTIONAL_USD:
        return 0.0
    qty = truncate(free_qty)
    return qty if qty > 0 else 0.0


def blended_cost(
    held_qty: float,
    held_avg_cost: float,
    bought_qty: float,
    bought_notional: float,
    fee: float,
) -> float:
    """New average cost per unit after buying more of an asset.

    The fee is folded into the cost, so a round trip that goes nowhere reports
    the fees as a loss rather than breaking even (PLAN.md F9).
    """
    total_qty = held_qty + bought_qty
    if total_qty <= 0:
        return 0.0
    total_cost = held_qty * held_avg_cost + bought_notional + fee
    return total_cost / total_qty