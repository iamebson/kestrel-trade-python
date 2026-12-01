"""Historical replay simulator.

Three properties are non-negotiable, because the original simulator's results
could not be trusted (PLAN.md F8-F10):

* A signal computed from bar ``i`` is filled at bar ``i+1``'s **open**, with
  slippage. Filling at the same close that produced the signal books a price
  nobody could have obtained.
* Profit per round trip includes **both** fees. The old cost basis ignored the
  entry fee, so a flat round trip reported half its true cost and marginal
  losers were counted as winners.
* Drawdown is reported as a **run-wide peak-to-trough** figure and is *not*
  wired to the live daily loss limit. Those are different measurements; the old
  build compared a run drawdown against a daily limit and permanently disabled
  entries after one early dip.

Backtests write to ``backtest_runs`` only. They never touch ``orders``, so a
simulation cannot be mistaken for a real trade record (PLAN.md F24).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from service.bot.core.models import validate_strategy_params
from service.bot.data.market_feed import (
    Candle,
    MarketFeedResult,
    get_candles,
)
from service.bot.risk.manager import load_config
from service.bot.risk.sizing import (
    DEFAULT_FEE_RATE,
    blended_cost,
    size_buy,
)
from service.bot.strategies.base import IndicatorPoint, PositionContext
from service.bot.strategies.registry import get_strategy

#: Assumed adverse price movement on every fill, in basis points (0.05%).
DEFAULT_SLIPPAGE_BPS = 5.0


@dataclass(frozen=True, slots=True)
class BacktestTrade:
    timestamp: int
    side: str
    price: float
    qty: float
    fee: float
    pnl: float | None
    reason: str

    def as_dict(self) -> dict[str, object]:
        return {
            "timestamp": self.timestamp,
            "side": self.side,
            "price": self.price,
            "qty": self.qty,
            "fee": self.fee,
            "pnl": self.pnl,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class EquityPoint:
    timestamp: int
    equity: float
    price: float

    def as_dict(self) -> dict[str, object]:
        return {
            "timestamp": self.timestamp,
            "equity": self.equity,
            "price": self.price,
        }


@dataclass(frozen=True, slots=True)
class BacktestSummary:
    run_id: int
    strategy_id: int
    strategy_name: str
    symbol: str
    timeframe: str
    source: str
    initial_capital: float
    final_equity: float
    total_return_pct: float
    max_run_drawdown_pct: float
    win_rate_pct: float
    closed_trades: int
    trades: tuple[BacktestTrade, ...] = ()
    equity_curve: tuple[EquityPoint, ...] = ()
    candles: tuple[Candle, ...] = ()
    indicators: tuple[IndicatorPoint, ...] = field(default=())

    def as_dict(self) -> dict[str, object]:
        """The shape the UI consumes."""
        return {
            "runId": self.run_id,
            "strategyId": self.strategy_id,
            "strategyName": self.strategy_name,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "source": self.source,
            "initialCapital": self.initial_capital,
            "finalEquity": self.final_equity,
            "totalReturnPct": self.total_return_pct,
            "maxRunDrawdownPct": self.max_run_drawdown_pct,
            "winRatePct": self.win_rate_pct,
            "closedTrades": self.closed_trades,
            "totalTrades": len(self.trades),
            "trades": [trade.as_dict() for trade in self.trades],
            "equityCurve": [point.as_dict() for point in self.equity_curve],
            "candles": [
                {
                    "timestamp": candle.timestamp,
                    "open": candle.open,
                    "high": candle.high,
                    "low": candle.low,
                    "close": candle.close,
                    "volume": candle.volume,
                }
                for candle in self.candles
            ],
            "indicators": [point.as_dict() for point in self.indicators],
        }


FeedFn = Callable[[str, str, int], MarketFeedResult]


def run_backtest(
    conn: sqlite3.Connection,
    *,
    strategy_id: int,
    symbol: str,
    timeframe: str,
    candle_count: int = 180,
    initial_capital: float = 10_000.0,
    feed: FeedFn | None = None,
    slippage_bps: float = DEFAULT_SLIPPAGE_BPS,
    fee_rate: float = DEFAULT_FEE_RATE,
    max_position_pct: float | None = None,
) -> BacktestSummary:
    """Replay history for one strategy and persist the summary."""
    row = conn.execute(
        "SELECT * FROM strategies WHERE id = ?", (strategy_id,)
    ).fetchone()
    if row is None:
        raise ValueError(f"Strategy {strategy_id} was not found.")

    # Validated on read as well as on write: a malformed row must produce a
    # clear message here rather than an exception deep inside indicator maths.
    params = validate_strategy_params(
        str(row["strategy_type"]), json.loads(row["params_json"])
    )
    strategy = get_strategy(str(row["strategy_type"]))

    if max_position_pct is None:
        max_position_pct = float(load_config(conn).max_position_pct)

    fetch = feed or get_candles
    market = fetch(symbol, timeframe, max(candle_count, 2))
    candles = market.candles

    required = strategy.required_candles(params)
    if len(candles) < required + 1:
        raise ValueError(
            f"Not enough history for this configuration: it needs "
            f"{required + 1} candles, the feed supplied {len(candles)}."
        )

    slippage = slippage_bps / 10_000.0

    cash = float(initial_capital)
    qty = 0.0
    avg_cost = 0.0
    peak_equity = cash
    max_drawdown = 0.0
    trades: list[BacktestTrade] = []
    equity_curve: list[EquityPoint] = []

    first_signal_index = required - 1

    for i in range(len(candles)):
        candle = candles[i]
        equity = cash + qty * candle.close
        peak_equity = max(peak_equity, equity)
        if peak_equity > 0:
            max_drawdown = max(max_drawdown, (peak_equity - equity) / peak_equity * 100.0)
        equity_curve.append(EquityPoint(candle.timestamp, round(equity, 2), candle.close))

        # A signal from this bar can only be filled at the next bar's open.
        if i < first_signal_index or i >= len(candles) - 1:
            continue

        position = (
            PositionContext(entry_price=avg_cost, qty=qty) if qty > 0 else None
        )
        signal = strategy.analyze(candles[: i + 1], params, position)
        next_open = candles[i + 1].open

        if signal.action == "buy" and qty == 0:
            fill_price = next_open * (1.0 + slippage)
            decision = size_buy(
                equity=equity,
                current_exposure=0.0,
                usd_free=cash,
                price=fill_price,
                max_position_pct=max_position_pct,
                open_positions=0,
                max_open_positions=1,
                fee_rate=fee_rate,
            )
            if not decision.approved:
                continue

            notional = decision.qty * fill_price
            fee = notional * fee_rate
            cash -= notional + fee
            qty = decision.qty
            avg_cost = blended_cost(0.0, 0.0, qty, notional, fee)
            trades.append(
                BacktestTrade(
                    timestamp=candles[i + 1].timestamp,
                    side="buy",
                    price=round(fill_price, 4),
                    qty=qty,
                    fee=round(fee, 8),
                    pnl=None,
                    reason=signal.reason,
                )
            )

        elif signal.action == "sell" and qty > 0:
            fill_price = next_open * (1.0 - slippage)
            gross = qty * fill_price
            fee = gross * fee_rate
            proceeds = gross - fee
            # Cost basis already includes the entry fee, so this is the true
            # round-trip result (F9).
            pnl = proceeds - qty * avg_cost
            cash += proceeds
            trades.append(
                BacktestTrade(
                    timestamp=candles[i + 1].timestamp,
                    side="sell",
                    price=round(fill_price, 4),
                    qty=qty,
                    fee=round(fee, 8),
                    pnl=round(pnl, 2),
                    reason=signal.reason,
                )
            )
            qty = 0.0
            avg_cost = 0.0

    # Any position still open is marked at the last close; it is not a closed
    # trade and carries no exit fee, which the summary states plainly.
    final_equity = round(cash + qty * candles[-1].close, 2)
    total_return_pct = round(
        (final_equity - initial_capital) / initial_capital * 100.0, 2
    )

    closed = [trade for trade in trades if trade.side == "sell" and trade.pnl is not None]
    winners = sum(1 for trade in closed if (trade.pnl or 0) > 0)
    win_rate_pct = round(winners / len(closed) * 100.0, 1) if closed else 0.0

    info = conn.execute(
        """
        INSERT INTO backtest_runs (
            strategy_id, symbol, timeframe, candle_count, initial_capital,
            final_equity, total_return_pct, max_run_drawdown_pct, win_rate_pct,
            closed_trades, max_position_pct, slippage_bps, source, trades_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            strategy_id,
            symbol,
            timeframe,
            len(candles),
            initial_capital,
            final_equity,
            total_return_pct,
            round(max_drawdown, 2),
            win_rate_pct,
            len(closed),
            max_position_pct,
            slippage_bps,
            market.source,
            json.dumps([trade.as_dict() for trade in trades]),
        ),
    )

    return BacktestSummary(
        run_id=int(info.lastrowid or 0),
        strategy_id=strategy_id,
        strategy_name=str(row["display_name"]),
        symbol=symbol,
        timeframe=timeframe,
        source=market.source,
        initial_capital=initial_capital,
        final_equity=final_equity,
        total_return_pct=total_return_pct,
        max_run_drawdown_pct=round(max_drawdown, 2),
        win_rate_pct=win_rate_pct,
        closed_trades=len(closed),
        trades=tuple(trades),
        equity_curve=tuple(equity_curve),
        candles=tuple(candles),
        indicators=tuple(strategy.compute_indicators(candles, params)),
    )