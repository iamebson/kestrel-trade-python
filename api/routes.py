"""All HTTP endpoints.

Every route opens its own SQLite connection. That costs microseconds and buys
thread-safety, which matters because FastAPI may run synchronous handlers in a
worker thread while the engine holds its own connection.

Request bodies are validated by the Pydantic models in ``core.models``; failures
are converted to the ``{"error": "..."}`` shape the UI expects.
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from api import serializers
from service.bot.core import db
from service.bot.core.models import (
    ALLOWED_SYMBOLS,
    ALLOWED_TIMEFRAMES,
    BacktestRequest,
    BotConfigUpdate,
    CreateStrategy,
    LiveConfirm,
    StrategyUpdate,
    TestOrderRequest,
    validate_strategy_params,
)
from service.bot.data.market_feed import FeedSource, MarketFeedResult
from service.bot.engine import TradingEngine
from service.bot.execution.backtest import run_backtest
from service.bot.execution.base import OrderRequest
from service.bot.execution.paper import PaperExecutionAdapter
from service.bot.risk import manager as risk
from service.bot.strategies.registry import get_strategy, list_definitions

router = APIRouter(prefix="/api")

RESET_PAPER_CASH = 10_000.0


# --------------------------------------------------------------------------
# Wiring helpers
# --------------------------------------------------------------------------


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    conn = db.connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


def _engine(request: Request) -> TradingEngine:
    return request.app.state.engine  # type: ignore[no-any-return]


def _feed(request: Request):
    return request.app.state.feed


def _definitions() -> dict[str, dict[str, Any]]:
    return {definition["name"]: definition for definition in list_definitions()}


def _params(row: sqlite3.Row) -> dict[str, float]:
    try:
        return {str(key): float(value) for key, value in json.loads(row["params_json"]).items()}
    except (ValueError, TypeError):
        return {}


def _latest_prices(
    request: Request, symbols: tuple[str, ...] = ALLOWED_SYMBOLS
) -> tuple[dict[str, float], FeedSource]:
    """Current price per symbol, plus the worst feed quality seen."""
    feed = _feed(request)
    prices: dict[str, float] = {}
    source: FeedSource = "coinbase"
    for symbol in symbols:
        result: MarketFeedResult = feed(symbol, "15m", 30)
        prices[symbol] = result.last_price
        if result.source == "synthetic_feed":
            source = "synthetic_feed"
    return prices, source


def _today(conn: sqlite3.Connection) -> str:
    return risk.current_trade_date(conn)


def _base36(value: int) -> str:
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyz"
    digits = ""
    while value:
        value, remainder = divmod(value, 36)
        digits = alphabet[remainder] + digits
    return digits or "0"


def _unique_strategy_name(display_name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", display_name.lower()).strip("_")[:32] or "custom"
    return f"{slug}_{_base36(time.time_ns())}"


def _require_strategy(conn: sqlite3.Connection, strategy_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM strategies WHERE id = ?", (strategy_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Strategy not found.")
    return row


# --------------------------------------------------------------------------
# Health and dashboard
# --------------------------------------------------------------------------


@router.get("/health")
def health(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    conn.execute("SELECT 1").fetchone()
    return {"ok": True, "database": "ok", "schema_version": db.SCHEMA_VERSION}


@router.get("/dashboard")
def dashboard(
    request: Request,
    orderMode: str = Query(default="all"),
    logLevel: str = Query(default="ALL"),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    config_row = conn.execute("SELECT * FROM bot_config WHERE id = 1").fetchone()
    if config_row is None:
        raise HTTPException(status_code=500, detail="Configuration row is missing.")

    mode = str(config_row["bot_mode"])
    balance_mode = "live" if mode == "live" else "paper"
    definitions = _definitions()

    strategy_rows = conn.execute("SELECT * FROM strategies ORDER BY id").fetchall()
    strategies = [
        serializers.strategy(row, definitions.get(str(row["strategy_type"])), _params(row))
        for row in strategy_rows
    ]

    prices, feed_source = _latest_prices(request)
    balances = conn.execute(
        "SELECT * FROM balances WHERE mode = ? ORDER BY asset", (balance_mode,)
    ).fetchall()
    balance_items = [
        serializers.balance(
            row,
            1.0
            if row["asset"] == "USD"
            else float(prices.get(f"{row['asset']}-USD", 0.0)),
        )
        for row in balances
    ]

    snapshot = risk.compute_portfolio(conn, balance_mode, prices)
    # Evaluate the loss limit on every dashboard read as well as every cycle, so
    # a breach cannot sit undetected while the engine is paused.
    risk.evaluate_drawdown(conn, balance_mode, prices)

    metric_row = conn.execute(
        "SELECT * FROM daily_metrics WHERE trade_date = ? AND mode = ?",
        (_today(conn), balance_mode),
    ).fetchone()
    daily = (
        serializers.daily_metrics(metric_row)
        if metric_row is not None
        else {
            "trade_date": _today(conn),
            "mode": balance_mode,
            "starting_equity": 0.0,
            "equity_mark": snapshot.equity,
            "realized_pnl": 0.0,
            "kill_switch_triggered": False,
        }
    )

    if orderMode in ("paper", "live", "backtest"):
        order_rows = conn.execute(
            """
            SELECT o.*, s.display_name AS strategy_name
            FROM orders o LEFT JOIN strategies s ON s.id = o.strategy_id
            WHERE o.mode = ? ORDER BY o.id DESC LIMIT 40
            """,
            (orderMode,),
        ).fetchall()
    else:
        order_rows = conn.execute(
            """
            SELECT o.*, s.display_name AS strategy_name
            FROM orders o LEFT JOIN strategies s ON s.id = o.strategy_id
            ORDER BY o.id DESC LIMIT 40
            """
        ).fetchall()

    if logLevel in ("INFO", "WARN", "ERROR"):
        log_rows = conn.execute(
            "SELECT * FROM system_logs WHERE level = ? ORDER BY id DESC LIMIT 60",
            (logLevel,),
        ).fetchall()
    else:
        log_rows = conn.execute(
            "SELECT * FROM system_logs ORDER BY id DESC LIMIT 60"
        ).fetchall()

    engine = _engine(request)
    signals = engine.last_signals()
    if not signals:
        signals = engine.evaluate_signals(conn).snapshots

    return {
        "config": serializers.bot_config(config_row),
        "strategies": strategies,
        "balances": balance_items,
        "latestPrices": prices,
        "feedSource": feed_source,
        "totalEquity": snapshot.equity,
        "dailyMetrics": daily,
        "orders": [serializers.order(row) for row in order_rows],
        "logs": [serializers.log(row) for row in log_rows],
        "signals": [serializers.signal(item) for item in signals],
        "envStatus": {
            "exchangeKeysConfigured": bool(
                os.environ.get("EXCHANGE_API_KEY", "").strip()
                and os.environ.get("EXCHANGE_API_SECRET", "").strip()
            ),
            "liveSecretRequired": bool(os.environ.get("LIVE_MODE_SECRET", "").strip()),
        },
    }


# --------------------------------------------------------------------------
# Configuration and live mode
# --------------------------------------------------------------------------


@router.patch("/config")
def update_config(
    request: Request,
    payload: BotConfigUpdate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    current = conn.execute("SELECT * FROM bot_config WHERE id = 1").fetchone()
    if current is None:
        raise HTTPException(status_code=500, detail="Configuration row is missing.")

    next_mode = payload.bot_mode or str(current["bot_mode"])

    if next_mode == "live" and int(current["live_confirmed"]) != 1:
        raise HTTPException(
            status_code=400,
            detail=(
                "Confirm live trading safety requirements in Settings before "
                "switching to Live mode."
            ),
        )

    if payload.is_running is None:
        next_running = 0 if next_mode == "backtest" else int(current["is_running"])
    else:
        next_running = 1 if payload.is_running else 0
        if next_mode == "backtest":
            # Never leave a backtest-mode configuration marked as running.
            next_running = 0

    if next_running == 1 and next_mode != "backtest":
        active, reason = risk.gate_status(conn, next_mode)
        if active is False and "loss limit" in reason:
            raise HTTPException(status_code=400, detail=reason)

    values = {
        "bot_mode": next_mode,
        "is_running": next_running,
        "max_position_pct": payload.max_position_pct
        if payload.max_position_pct is not None
        else current["max_position_pct"],
        "max_open_positions": payload.max_open_positions
        if payload.max_open_positions is not None
        else current["max_open_positions"],
        "max_daily_drawdown_pct": payload.max_daily_drawdown_pct
        if payload.max_daily_drawdown_pct is not None
        else current["max_daily_drawdown_pct"],
        "day_start_tz": payload.day_start_tz
        if payload.day_start_tz is not None
        else current["day_start_tz"],
    }

    conn.execute(
        """
        UPDATE bot_config
        SET bot_mode = ?, is_running = ?, max_position_pct = ?, max_open_positions = ?,
            max_daily_drawdown_pct = ?, day_start_tz = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = 1
        """,
        (
            values["bot_mode"],
            values["is_running"],
            values["max_position_pct"],
            values["max_open_positions"],
            values["max_daily_drawdown_pct"],
            values["day_start_tz"],
        ),
    )
    conn.commit()

    if next_running == 1 and next_mode != "backtest":
        # Refresh signals immediately so the UI is not showing stale state.
        _engine(request).run_cycle(conn)

    updated = conn.execute("SELECT * FROM bot_config WHERE id = 1").fetchone()
    return {"config": serializers.bot_config(updated)}


@router.post("/live/confirm")
def confirm_live(
    payload: LiveConfirm,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    expected = os.environ.get("LIVE_MODE_SECRET", "").strip()
    if not expected:
        # Fail closed: an unset passphrase used to mean "anyone may unlock live".
        raise HTTPException(
            status_code=400,
            detail=(
                "LIVE_MODE_SECRET is not configured on the server, so live mode "
                "cannot be unlocked. Set it in the environment and restart."
            ),
        )

    provided = (payload.secret or "").strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Invalid Live Mode passphrase.")

    conn.execute(
        "UPDATE bot_config SET live_confirmed = 1, updated_at = CURRENT_TIMESTAMP WHERE id = 1"
    )
    conn.commit()
    return {"ok": True, "live_confirmed": True}


@router.post("/live/revoke")
def revoke_live(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    current = conn.execute("SELECT bot_mode FROM bot_config WHERE id = 1").fetchone()
    fallback = "paper" if current is not None and current["bot_mode"] == "live" else (
        current["bot_mode"] if current is not None else "paper"
    )
    conn.execute(
        """
        UPDATE bot_config
        SET live_confirmed = 0, bot_mode = ?, is_running = 0, updated_at = CURRENT_TIMESTAMP
        WHERE id = 1
        """,
        (fallback,),
    )
    conn.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# Strategies
# --------------------------------------------------------------------------


@router.post("/strategies", status_code=201)
def create_strategy(
    request: Request,
    payload: CreateStrategy,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    try:
        params = validate_strategy_params(payload.strategy_type, payload.params)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    name = _unique_strategy_name(payload.display_name)
    info = conn.execute(
        """
        INSERT INTO strategies (name, strategy_type, display_name, symbol, timeframe,
                                is_enabled, is_custom, params_json)
        VALUES (?, ?, ?, ?, ?, ?, 1, ?)
        """,
        (
            name,
            payload.strategy_type,
            payload.display_name,
            payload.symbol,
            payload.timeframe,
            1 if payload.is_enabled else 0,
            json.dumps(params, sort_keys=True),
        ),
    )
    conn.commit()
    row = _require_strategy(conn, int(info.lastrowid or 0))
    _engine(request).evaluate_signals(conn)
    return {
        "strategy": serializers.strategy(
            row, _definitions().get(str(row["strategy_type"])), json.loads(row["params_json"])
        )
    }


@router.patch("/strategies/{strategy_id}")
def update_strategy(
    request: Request,
    strategy_id: int,
    payload: StrategyUpdate,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    existing = _require_strategy(conn, strategy_id)

    merged = _params(existing)
    if payload.params:
        merged.update(payload.params)
    try:
        params = validate_strategy_params(str(existing["strategy_type"]), merged)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    next_enabled = (
        payload.is_enabled
        if payload.is_enabled is not None
        else bool(existing["is_enabled"])
    )

    conn.execute(
        """
        UPDATE strategies
        SET display_name = ?, symbol = ?, timeframe = ?, is_enabled = ?,
            params_json = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (
            payload.display_name or existing["display_name"],
            payload.symbol or existing["symbol"],
            payload.timeframe or existing["timeframe"],
            1 if next_enabled else 0,
            json.dumps(params, sort_keys=True),
            strategy_id,
        ),
    )
    conn.commit()

    row = _require_strategy(conn, strategy_id)
    _engine(request).evaluate_signals(conn)
    return {
        "strategy": serializers.strategy(
            row, _definitions().get(str(row["strategy_type"])), json.loads(row["params_json"])
        )
    }


@router.delete("/strategies/{strategy_id}")
def delete_strategy(
    request: Request,
    strategy_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    existing = _require_strategy(conn, strategy_id)
    if int(existing["is_custom"]) != 1:
        raise HTTPException(
            status_code=400,
            detail="Built-in strategies cannot be deleted. Disable the strategy instead.",
        )

    traded = conn.execute(
        "SELECT COUNT(*) FROM orders WHERE strategy_id = ?", (strategy_id,)
    ).fetchone()[0]
    if traded:
        raise HTTPException(
            status_code=400,
            detail=(
                "Cannot delete a strategy with recorded paper or live orders. "
                "Disable it instead to preserve trade history."
            ),
        )

    with db.transaction(conn):
        # Simulation history belongs to the strategy, so it goes with it.
        conn.execute("DELETE FROM backtest_runs WHERE strategy_id = ?", (strategy_id,))
        conn.execute("DELETE FROM strategies WHERE id = ?", (strategy_id,))

    _engine(request).evaluate_signals(conn)
    return {"ok": True}


# --------------------------------------------------------------------------
# Market data and the trading cycle
# --------------------------------------------------------------------------


@router.get("/candles")
def candles(
    request: Request,
    symbol: str = Query(default="BTC-USD"),
    timeframe: str = Query(default="1h"),
    strategyId: int | None = Query(default=None),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    if symbol not in ALLOWED_SYMBOLS or timeframe not in ALLOWED_TIMEFRAMES:
        raise HTTPException(status_code=400, detail="Unsupported symbol or timeframe.")

    feed: MarketFeedResult = _feed(request)(symbol, timeframe, 80)
    indicators: list[dict[str, Any]] = []

    if strategyId is not None:
        row = conn.execute(
            "SELECT * FROM strategies WHERE id = ?", (strategyId,)
        ).fetchone()
        if row is not None:
            try:
                strategy = get_strategy(str(row["strategy_type"]))
                points = strategy.compute_indicators(feed.candles, _params(row))
                indicators = [point.as_dict() for point in points]
            except ValueError:
                indicators = []

    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "source": feed.source,
        "lastPrice": feed.last_price,
        "candles": [
            {
                "timestamp": candle.timestamp,
                "open": candle.open,
                "high": candle.high,
                "low": candle.low,
                "close": candle.close,
                "volume": candle.volume,
            }
            for candle in feed.candles
        ],
        "indicators": indicators,
    }


@router.post("/engine/tick")
def engine_tick(
    request: Request, conn: sqlite3.Connection = Depends(get_conn)
) -> dict[str, Any]:
    result = _engine(request).run_cycle(conn)
    return {
        "executed": result.executed,
        "blocked": result.blocked,
        "messages": list(result.messages),
        "snapshots": [serializers.signal(item) for item in result.snapshots],
    }


@router.get("/strategy-definitions")
def strategy_definitions() -> dict[str, Any]:
    """Not used by the current UI; kept for building a strategy picker."""
    return {"definitions": list_definitions()}


# --------------------------------------------------------------------------
# Paper account
# --------------------------------------------------------------------------


@router.post("/paper/test-order")
def paper_test_order(
    request: Request,
    payload: TestOrderRequest,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    config_row = conn.execute("SELECT * FROM bot_config WHERE id = 1").fetchone()
    if config_row is not None and config_row["bot_mode"] != "paper":
        raise HTTPException(
            status_code=400, detail="Test orders can only be triggered in Paper mode."
        )

    strategy = _require_strategy(conn, payload.strategy_id)
    symbol = str(strategy["symbol"])

    prices, _ = _latest_prices(request)
    price = float(prices.get(symbol, 0.0))
    if price <= 0:
        raise HTTPException(
            status_code=400,
            detail=f"No price available for {symbol} right now.",
        )

    # The operator asked for this explicitly, and it is paper money, so the
    # "engine must be running" check is waived here — the loss limit is not.
    decision = risk.evaluate_order(
        conn,
        mode="paper",
        symbol=symbol,
        side=payload.side,
        price=price,
        prices=prices,
        require_running=False,
    )
    if not decision.approved:
        raise HTTPException(status_code=400, detail=decision.reason)

    result = PaperExecutionAdapter().execute(
        conn,
        OrderRequest(
            mode="paper",
            strategy_id=int(strategy["id"]),
            symbol=symbol,
            side=payload.side,
            qty=decision.qty,
            price=price,
            reason=f"Manual paper {payload.side} test",
        ),
    )
    return {"result": serializers.execution_result(result)}


@router.post("/paper/reset")
def paper_reset(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    today = _today(conn)
    with db.transaction(conn):
        conn.execute(
            "UPDATE balances SET free = ?, locked = 0.0, updated_at = CURRENT_TIMESTAMP "
            "WHERE mode = 'paper' AND asset = 'USD'",
            (RESET_PAPER_CASH,),
        )
        conn.execute(
            "UPDATE balances SET free = 0.0, locked = 0.0, updated_at = CURRENT_TIMESTAMP "
            "WHERE mode = 'paper' AND asset != 'USD'"
        )
        conn.execute("DELETE FROM position_costs WHERE mode = 'paper'")
        conn.execute(
            """
            INSERT INTO daily_metrics (trade_date, mode, starting_equity, equity_mark,
                                       realized_pnl, kill_switch_triggered)
            VALUES (?, 'paper', ?, ?, 0.0, 0)
            ON CONFLICT(trade_date, mode) DO UPDATE
                SET starting_equity = excluded.starting_equity,
                    equity_mark = excluded.equity_mark,
                    realized_pnl = 0.0,
                    kill_switch_triggered = 0
            """,
            (today, RESET_PAPER_CASH, RESET_PAPER_CASH),
        )
    return {"ok": True}


@router.post("/risk/reset-kill-switch")
def reset_kill_switch(conn: sqlite3.Connection = Depends(get_conn)) -> dict[str, Any]:
    config_row = conn.execute("SELECT bot_mode FROM bot_config WHERE id = 1").fetchone()
    mode = "live" if config_row is not None and config_row["bot_mode"] == "live" else "paper"
    risk.reset_kill_switch(conn, mode)
    return {"ok": True}


# --------------------------------------------------------------------------
# Backtests
# --------------------------------------------------------------------------


@router.post("/backtest")
def backtest(
    request: Request,
    payload: BacktestRequest,
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    try:
        summary = run_backtest(
            conn,
            strategy_id=payload.strategy_id,
            symbol=payload.symbol,
            timeframe=payload.timeframe,
            candle_count=payload.candle_count,
            initial_capital=payload.initial_capital,
            feed=_feed(request),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"summary": serializers.backtest(summary)}


@router.get("/backtests")
def backtests(
    limit: int = Query(default=20, ge=1, le=100),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM backtest_runs ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return {"runs": [serializers.backtest_run(row) for row in rows]}