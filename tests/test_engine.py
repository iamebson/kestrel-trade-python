"""Trading cycle tests.

Each test targets one guarantee the original loop did not make: isolation
between strategies, adequate history, protective exits for disabled strategies,
and refusal to trade on fallback data.
"""

from __future__ import annotations

import json

import pytest

from service.bot.core import db
from service.bot.data.market_feed import Candle, MarketFeedResult
from service.bot.engine import TradingEngine

BTC = "BTC-USD"
STEP = 3_600_000
TREND_PARAMS = {
    "fast_period": 2,
    "slow_period": 5,
    "stop_loss_pct": 2.5,
    "take_profit_pct": 5.0,
}


def make_candles(closes: list[float], start: int = 1_700_000_000_000) -> list[Candle]:
    return [
        Candle(
            timestamp=start + i * STEP,
            open=close,
            high=close,
            low=close,
            close=close,
            volume=1.0,
        )
        for i, close in enumerate(closes)
    ]


def crossover_candles() -> list[Candle]:
    """A dip then a recovery, so fast crosses above slow on the last bar."""
    return make_candles([10] * 5 + [9, 8, 7, 6, 5, 5.1, 9.0])


def feed_from(candles: list[Candle], source: str = "coinbase"):
    calls: list[tuple[str, str, int]] = []

    def feed(symbol: str, timeframe: str, limit: int) -> MarketFeedResult:
        calls.append((symbol, timeframe, limit))
        sliced = candles[-limit:] if len(candles) > limit else candles
        return MarketFeedResult(
            symbol, timeframe, tuple(sliced), source, sliced[-1].close
        )

    feed.calls = calls  # type: ignore[attr-defined]
    return feed


@pytest.fixture()
def conn(tmp_path):
    connection = db.open_database(tmp_path / "bot.db")
    connection.execute(
        "UPDATE strategies SET params_json = ? WHERE name = 'trend_follow'",
        (json.dumps(TREND_PARAMS),),
    )
    connection.execute(
        "UPDATE bot_config SET bot_mode = 'paper', is_running = 1 WHERE id = 1"
    )
    yield connection
    connection.close()


def set_config(conn, **fields) -> None:
    assignments = ", ".join(f"{key} = ?" for key in fields)
    conn.execute(
        f"UPDATE bot_config SET {assignments} WHERE id = 1",
        tuple(fields.values()),
    )


def add_strategy(
    conn,
    name: str,
    params: object,
    *,
    symbol: str = BTC,
    timeframe: str = "1h",
    is_enabled: int = 1,
    strategy_type: str = "trend_follow",
) -> int:
    info = conn.execute(
        """
        INSERT INTO strategies (name, strategy_type, display_name, symbol, timeframe,
                                is_enabled, is_custom, params_json)
        VALUES (?, ?, ?, ?, ?, ?, 0, ?)
        """,
        (name, strategy_type, name, symbol, timeframe, is_enabled, json.dumps(params)),
    )
    return int(info.lastrowid or 0)


def orders(conn) -> list:
    return conn.execute("SELECT * FROM orders ORDER BY id").fetchall()


def run(conn, candles, source="coinbase", trade=True):
    engine = TradingEngine(feed=feed_from(candles, source))
    return engine, engine.run_cycle(conn, trade=trade)


# --------------------------------------------------------------------------
# Gating
# --------------------------------------------------------------------------


def test_paused_engine_does_not_trade_but_still_reports_signals(conn):
    set_config(conn, is_running=0)
    _, result = run(conn, crossover_candles())

    assert result.executed == 0
    assert orders(conn) == []
    assert result.snapshots, "the dashboard still needs a signal while paused"
    assert any("paused" in message.lower() for message in result.messages)


def test_backtest_mode_does_not_trade(conn):
    set_config(conn, bot_mode="backtest")
    _, result = run(conn, crossover_candles())

    assert result.blocked == "backtest"
    assert result.executed == 0
    assert orders(conn) == []


def test_live_mode_does_not_trade(conn):
    set_config(conn, bot_mode="live")
    _, result = run(conn, crossover_candles())

    assert result.executed == 0
    assert orders(conn) == []
    assert any("not implemented" in message.lower() for message in result.messages)


def test_signals_can_be_refreshed_without_trading(conn):
    _, result = run(conn, crossover_candles(), trade=False)

    assert result.executed == 0
    assert orders(conn) == []
    assert result.snapshots


# --------------------------------------------------------------------------
# Isolation (PLAN.md F11)
# --------------------------------------------------------------------------


def test_one_malformed_strategy_does_not_stop_the_others(conn):
    add_strategy(conn, "broken", {"bogus_field": 1})
    _, result = run(conn, crossover_candles())

    assert result.executed == 1, "the valid strategy must still trade"
    assert any("skipped" in message.lower() for message in result.messages)


def test_a_strategy_that_raises_is_isolated(conn):
    """A strategy row whose params validate but whose maths fails."""

    class Exploding:
        name = "trend_follow"

        def required_candles(self, params):
            return 2

        def analyze(self, candles, params, position=None):
            raise RuntimeError("boom")

    engine = TradingEngine(feed=feed_from(crossover_candles()))
    # Replace the implementation behind the engine's registry lookup.
    import service.bot.engine as engine_module

    original = engine_module.get_strategy
    engine_module.get_strategy = lambda name: Exploding()
    try:
        result = engine.run_cycle(conn)
    finally:
        engine_module.get_strategy = original

    assert result.executed == 0
    assert any("failed" in message.lower() for message in result.messages)


# --------------------------------------------------------------------------
# Protective exits for disabled strategies (PLAN.md F13)
# --------------------------------------------------------------------------


def test_disabled_strategy_can_still_exit_its_position(conn):
    conn.execute("UPDATE strategies SET is_enabled = 0 WHERE name = 'trend_follow'")
    conn.execute(
        "UPDATE balances SET free = 1.0 WHERE mode = 'paper' AND asset = 'BTC'"
    )
    conn.execute(
        "INSERT INTO position_costs (mode, asset, avg_cost) VALUES ('paper', 'BTC', 200.0)"
    )

    _, result = run(conn, make_candles([100.0] * 30))

    assert result.executed == 1
    row = orders(conn)[0]
    assert row["side"] == "sell"
    assert "Stop loss" in (row["reason"] or "")


def test_disabled_strategy_does_not_open_new_positions(conn):
    conn.execute("UPDATE strategies SET is_enabled = 0 WHERE name = 'trend_follow'")
    _, result = run(conn, crossover_candles())

    assert result.executed == 0
    assert orders(conn) == []


# --------------------------------------------------------------------------
# History (PLAN.md F12)
# --------------------------------------------------------------------------


def test_engine_requests_the_history_the_configuration_needs(conn):
    conn.execute(
        "UPDATE strategies SET params_json = ? WHERE name = 'trend_follow'",
        (json.dumps({**TREND_PARAMS, "slow_period": 200, "fast_period": 9}),),
    )
    closes = [100 + i * 0.1 for i in range(260)]
    feed = feed_from(make_candles(closes))
    engine = TradingEngine(feed=feed)

    engine.run_cycle(conn, trade=False)

    assert feed.calls, "the feed was never asked for data"
    assert feed.calls[0][2] >= 202, (
        "a slow_period of 200 needs 202 candles; a fixed 90 would leave it inert"
    )


# --------------------------------------------------------------------------
# Fallback data (PLAN.md F17)
# --------------------------------------------------------------------------


def test_synthetic_feed_is_never_traded(conn):
    _, result = run(conn, crossover_candles(), source="synthetic_feed")

    assert result.executed == 0
    assert orders(conn) == []
    assert any("offline fallback" in message.lower() for message in result.messages)


def test_synthetic_feed_is_flagged_in_the_snapshot(conn):
    _, result = run(conn, crossover_candles(), source="synthetic_feed")
    assert result.snapshots[0].source == "synthetic_feed"


# --------------------------------------------------------------------------
# Risk integration
# --------------------------------------------------------------------------


def test_risk_rejection_is_reported_not_executed(conn):
    conn.execute(
        "UPDATE balances SET free = 5.0 WHERE mode = 'paper' AND asset = 'USD'"
    )
    set_config(conn, max_position_pct=0.5)

    _, result = run(conn, crossover_candles())

    assert result.executed == 0
    assert orders(conn) == []
    assert any("position limit" in message for message in result.messages)


def test_approved_order_is_executed_and_recorded(conn):
    _, result = run(conn, crossover_candles())

    assert result.executed == 1
    row = orders(conn)[0]
    assert row["side"] == "buy"
    assert row["status"] == "filled"
    assert row["mode"] == "paper"


def test_snapshot_carries_what_the_dashboard_needs(conn):
    _, result = run(conn, crossover_candles())
    snapshot = result.snapshots[0]

    assert snapshot.action == "buy"
    assert snapshot.symbol == BTC
    assert snapshot.last_price == pytest.approx(9.0)
    assert snapshot.reason
    assert snapshot.evaluated_at


def test_hold_signal_produces_no_order(conn):
    closes = [100.0 + i * 0.5 for i in range(40)]
    _, result = run(conn, make_candles(closes))

    assert result.executed == 0
    assert orders(conn) == []
    assert result.snapshots[0].action == "hold"