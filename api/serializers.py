"""Response shapes.

These are a contract with the React UI in ``src/``: field names, nesting and
types are dictated by ``src/types/bot.ts``. Anything added here must be additive,
because the UI reads these objects directly.

Note the deliberate aliasing on backtests: the UI displays
``summary.maxDrawdownPct``, while the value is a run-wide peak-to-trough figure
(``max_run_drawdown_pct``). Both keys are emitted so the accurate name is
available to anything new, and old UI code keeps working.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from typing import Any

from service.bot.core.models import BotConfigRow
from service.bot.engine import StrategySnapshot
from service.bot.execution.backtest import BacktestSummary


def _flag(value: Any) -> bool:
    return bool(int(value))


def bot_config(row: sqlite3.Row | BotConfigRow) -> dict[str, Any]:
    if isinstance(row, BotConfigRow):
        return {
            "id": row.id,
            "bot_mode": row.bot_mode,
            "is_running": bool(row.is_running),
            "live_confirmed": bool(row.live_confirmed),
            "max_position_pct": row.max_position_pct,
            "max_open_positions": row.max_open_positions,
            "max_daily_drawdown_pct": row.max_daily_drawdown_pct,
            "day_start_tz": row.day_start_tz,
            "updated_at": row.updated_at,
        }
    return {
        "id": row["id"],
        "bot_mode": row["bot_mode"],
        "is_running": _flag(row["is_running"]),
        "live_confirmed": _flag(row["live_confirmed"]),
        "max_position_pct": row["max_position_pct"],
        "max_open_positions": row["max_open_positions"],
        "max_daily_drawdown_pct": row["max_daily_drawdown_pct"],
        "day_start_tz": row["day_start_tz"],
        "updated_at": row["updated_at"],
    }


def strategy(
    row: sqlite3.Row,
    definition: Mapping[str, Any] | None,
    params: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "strategy_type": row["strategy_type"],
        "display_name": row["display_name"],
        "symbol": row["symbol"],
        "timeframe": row["timeframe"],
        "is_enabled": _flag(row["is_enabled"]),
        "is_custom": _flag(row["is_custom"]),
        "params": dict(params),
        "summary": definition["summary"] if definition else "",
        "paramFields": definition["paramFields"] if definition else [],
        "updated_at": row["updated_at"],
    }


def balance(row: sqlite3.Row, unit_price: float) -> dict[str, Any]:
    total = float(row["free"]) + float(row["locked"])
    return {
        "mode": row["mode"],
        "asset": row["asset"],
        "free": row["free"],
        "locked": row["locked"],
        "unitPrice": unit_price,
        "usdValue": round(total * unit_price, 2),
        "updated_at": row["updated_at"],
    }


def daily_metrics(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "trade_date": row["trade_date"],
        "mode": row["mode"],
        "starting_equity": row["starting_equity"],
        # Not in the UI's type, but useful and additive: it is the value the
        # loss limit is actually measured against.
        "equity_mark": row["equity_mark"],
        "realized_pnl": row["realized_pnl"],
        "kill_switch_triggered": _flag(row["kill_switch_triggered"]),
    }


def order(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "mode": row["mode"],
        "strategy_id": row["strategy_id"],
        "strategy_name": row["strategy_name"] if "strategy_name" in keys else None,
        "exchange_order_id": row["exchange_order_id"],
        "symbol": row["symbol"],
        "side": row["side"],
        "qty": row["qty"],
        "price": row["price"],
        "fee": row["fee"],
        "status": row["status"],
        "pnl": row["pnl"],
        "reason": row["reason"],
        "created_at": row["created_at"],
    }


def log(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "level": row["level"],
        "source": row["source"],
        "message": row["message"],
        "created_at": row["created_at"],
    }


def signal(snapshot: StrategySnapshot) -> dict[str, Any]:
    """Nest the signal, matching ``SignalSnapshot`` in the UI's types."""
    return {
        "strategyId": snapshot.strategy_id,
        "name": snapshot.name,
        "displayName": snapshot.display_name,
        "symbol": snapshot.symbol,
        "timeframe": snapshot.timeframe,
        "signal": {
            "action": snapshot.action,
            "reason": snapshot.reason,
            "metadata": dict(snapshot.metadata),
        },
        "lastPrice": snapshot.last_price,
        "source": snapshot.source,
        "evaluatedAt": snapshot.evaluated_at,
    }


def backtest(summary: BacktestSummary) -> dict[str, Any]:
    trades = [
        {
            "timestamp": trade.timestamp,
            "side": trade.side,
            "price": trade.price,
            "qty": trade.qty,
            "fee": trade.fee,
            "pnl": trade.pnl,
            "reason": trade.reason,
        }
        for trade in summary.trades
    ]
    closed = [trade for trade in trades if trade["pnl"] is not None]
    winning = 0
    for trade in closed:
        pnl = trade["pnl"]
        if isinstance(pnl, (int, float)) and pnl > 0:
            winning += 1

    return {
        "runId": summary.run_id,
        "strategyId": summary.strategy_id,
        "strategyName": summary.strategy_name,
        "symbol": summary.symbol,
        "timeframe": summary.timeframe,
        "source": summary.source,
        "initialCapital": summary.initial_capital,
        "finalEquity": summary.final_equity,
        "totalReturnPct": summary.total_return_pct,
        # UI-compatible alias, and the accurate name alongside it.
        "maxDrawdownPct": summary.max_run_drawdown_pct,
        "maxRunDrawdownPct": summary.max_run_drawdown_pct,
        "winRatePct": summary.win_rate_pct,
        "totalTrades": len(trades),
        "winningTrades": winning,
        "losingTrades": len(closed) - winning,
        "closedTrades": summary.closed_trades,
        "candles": [
            {
                "timestamp": candle.timestamp,
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
                "volume": candle.volume,
            }
            for candle in summary.candles
        ],
        "indicators": [point.as_dict() for point in summary.indicators],
        "equityCurve": [point.as_dict() for point in summary.equity_curve],
        "trades": trades,
    }


def backtest_run(row: sqlite3.Row) -> dict[str, Any]:
    """A persisted run, without the heavy candle/curve payloads."""
    return {
        "runId": row["id"],
        "strategyId": row["strategy_id"],
        "symbol": row["symbol"],
        "timeframe": row["timeframe"],
        "source": row["source"],
        "candleCount": row["candle_count"],
        "initialCapital": row["initial_capital"],
        "finalEquity": row["final_equity"],
        "totalReturnPct": row["total_return_pct"],
        "maxRunDrawdownPct": row["max_run_drawdown_pct"],
        "winRatePct": row["win_rate_pct"],
        "closedTrades": row["closed_trades"],
        "maxPositionPct": row["max_position_pct"],
        "slippageBps": row["slippage_bps"],
        "createdAt": row["created_at"],
    }


def execution_result(result: Any) -> dict[str, Any]:
    return {
        "orderId": result.order_id,
        "status": result.status,
        "filledQty": result.filled_qty,
        "filledPrice": result.filled_price,
        "fee": result.fee,
        "pnl": result.pnl,
        "message": result.message,
        "exchangeOrderId": result.exchange_order_id,
    }