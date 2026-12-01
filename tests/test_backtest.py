"""Backtest correctness.

The simulator is the thing an operator will use to judge a strategy, so its
optimism is the risk being tested here: next-open fills, both fees, and no
conflation of run drawdown with the live daily limit.
"""

from __future__ import annotations

import math

import pytest

from service.bot.core import db
from service.bot.data.market_feed import Candle, MarketFeedResult
from service.bot.execution.backtest import run_backtest
from service.bot.risk.sizing import blended_cost

BTC = "BTC-USD"
STEP = 3_600_000


def make_candles(
    closes: list[float],
    *,
    opens: list[float] | None = None,
    start: int = 1_700_000_000_000,
) -> list[Candle]:
    candles: list[Candle] = []
    for i, close in enumerate(closes):
        open_price = opens[i] if opens else close
        candles.append(
            Candle(
                timestamp=start + i * STEP,
                open=open_price,
                high=max(open_price, close),
                low=min(open_price, close),
                close=close,
                volume=1.0,
            )
        )
    return candles


def feed_from(candles: list[Candle], source: str = "coinbase"):
    calls: list[tuple[str, str, int]] = []

    def feed(symbol: str, timeframe: str, limit: int) -> MarketFeedResult:
        calls.append((symbol, timeframe, limit))
        sliced = candles[-limit:] if len(candles) > limit else candles
        return MarketFeedResult(symbol, timeframe, tuple(sliced), source, sliced[-1].close)

    feed.calls = calls  # type: ignore[attr-defined]
    return feed


def rising_then_flat() -> list[float]:
    """A dip then a recovery, so a moving-average crossover fires once."""
    return [10] * 5 + [9, 8, 7, 6, 5, 5.1, 9.0] + [9.0] * 12


def strategy_id_for(conn, name: str) -> int:
    row = conn.execute("SELECT id FROM strategies WHERE name = ?", (name,)).fetchone()
    assert row is not None
    return int(row[0])


@pytest.fixture()
def conn(tmp_path):
    connection = db.open_database(tmp_path / "bot.db")
    # Make the seeded trend strategy responsive to the small test series.
    connection.execute(
        "UPDATE strategies SET params_json = ? WHERE name = 'trend_follow'",
        ('{"fast_period": 2, "slow_period": 5, "stop_loss_pct": 2.5, "take_profit_pct": 5.0}',),
    )
    yield connection
    connection.close()


def run(conn, **kwargs):
    candles = kwargs.pop("candles")
    return run_backtest(
        conn,
        strategy_id=strategy_id_for(conn, "trend_follow"),
        symbol=BTC,
        timeframe="1h",
        candle_count=len(candles),
        feed=feed_from(candles),
        **kwargs,
    )


# --------------------------------------------------------------------------
# Fills (PLAN.md F8)
# --------------------------------------------------------------------------


def test_fills_at_the_next_bars_open(conn):
    closes = rising_then_flat()
    opens = [close + 1.0 for close in closes]  # distinct from the close
    candles = make_candles(closes, opens=opens)

    summary = run(conn, candles=candles)
    buys = [trade for trade in summary.trades if trade.side == "buy"]

    assert buys, "the crossover should have produced a buy"
    buy = buys[0]
    signal_index = next(
        i for i, candle in enumerate(candles) if candle.timestamp == buy.timestamp
    ) - 1

    # The signal came from the previous bar; the fill is the next bar's open,
    # marked up by slippage.
    assert buy.timestamp == candles[signal_index + 1].timestamp
    assert buy.price == pytest.approx(
        candles[signal_index + 1].open * (1 + 5.0 / 10_000), rel=1e-9
    )
    assert buy.price != pytest.approx(candles[signal_index].close)


def test_slippage_moves_buys_and_sells_adversely(conn):
    closes = rising_then_flat()
    candles = make_candles(closes, opens=[c + 1.0 for c in closes])

    no_slip = run(conn, candles=candles, slippage_bps=0.0)
    with_slip = run(conn, candles=candles, slippage_bps=50.0)

    assert with_slip.trades[0].price > no_slip.trades[0].price


# --------------------------------------------------------------------------
# Fees (PLAN.md F9)
# --------------------------------------------------------------------------


def test_sell_pnl_includes_the_entry_fee(conn):
    """Recompute each sell from the preceding buy's actual cost, fees included."""
    closes = [100 + 6 * math.sin(i / 3.0) for i in range(200)]
    candles = make_candles(closes)

    summary = run(conn, candles=candles)

    sells = [trade for trade in summary.trades if trade.side == "sell"]
    assert sells, "the test series produced no round trip; it proves nothing"

    last_buy = None
    checked = 0
    for trade in summary.trades:
        if trade.side == "buy":
            last_buy = trade
            continue
        assert last_buy is not None
        entry_basis = (last_buy.qty * last_buy.price + last_buy.fee) / last_buy.qty
        proceeds = trade.qty * trade.price - trade.fee
        expected = proceeds - trade.qty * entry_basis
        assert trade.pnl == pytest.approx(expected, abs=0.01)
        checked += 1

    assert checked == len(sells)


def test_a_flat_round_trip_costs_both_fees():
    """The accounting rule the simulator relies on, stated directly.

    Buying at 100 and selling at 100 must lose the entry fee plus the exit fee.
    The original build's cost basis omitted the entry fee, so this came out at
    half its true cost (PLAN.md F9).
    """
    entry_basis = blended_cost(0.0, 0.0, 1.0, 100.0, 0.1)  # 1 unit, $100, $0.10 fee
    proceeds = 1.0 * 100.0 - 0.1  # sale fee
    pnl = proceeds - 1.0 * entry_basis

    assert pnl == pytest.approx(-0.2)
    assert entry_basis == pytest.approx(100.1)


def test_equity_identity_holds(conn):
    """Final equity must equal capital plus realised profit plus open value."""
    closes = [100 + 6 * math.sin(i / 3.0) for i in range(200)]
    candles = make_candles(closes)

    summary = run(conn, candles=candles)

    closed_pnl = sum(trade.pnl for trade in summary.trades if trade.pnl is not None)
    open_value = 0.0
    if summary.trades and summary.trades[-1].side == "buy":
        last = summary.trades[-1]
        open_value = last.qty * candles[-1].close - (last.qty * last.price + last.fee)

    assert summary.final_equity == pytest.approx(
        summary.initial_capital + closed_pnl + open_value, abs=0.05
    )


# --------------------------------------------------------------------------
# Drawdown (PLAN.md F10)
# --------------------------------------------------------------------------


def test_tiny_daily_limit_does_not_stop_later_entries(conn):
    """The live daily limit must not gate a historical replay."""
    closes = [100 + 6 * math.sin(i / 3.0) for i in range(200)]
    candles = make_candles(closes)

    conn.execute("UPDATE bot_config SET max_daily_drawdown_pct = 0.5 WHERE id = 1")
    strict = run(conn, candles=candles)

    conn.execute("UPDATE bot_config SET max_daily_drawdown_pct = 100.0 WHERE id = 1")
    lenient = run(conn, candles=candles)

    assert len(strict.trades) == len(lenient.trades)
    assert strict.closed_trades == lenient.closed_trades


def test_run_drawdown_is_reported_and_bounded(conn):
    closes = [100 + 10 * math.sin(i / 4.0) for i in range(160)]
    summary = run(conn, candles=make_candles(closes))
    assert 0.0 <= summary.max_run_drawdown_pct <= 100.0


# --------------------------------------------------------------------------
# Determinism and persistence (PLAN.md F24)
# --------------------------------------------------------------------------


def test_same_inputs_produce_identical_results(conn):
    closes = [100 + 6 * math.sin(i / 3.0) for i in range(150)]
    first = run(conn, candles=make_candles(closes))
    second = run(conn, candles=make_candles(closes))

    assert first.final_equity == second.final_equity
    assert first.total_return_pct == second.total_return_pct
    assert len(first.trades) == len(second.trades)
    assert [t.pnl for t in first.trades] == [t.pnl for t in second.trades]


def test_backtest_does_not_write_to_orders(conn):
    closes = [100 + 6 * math.sin(i / 3.0) for i in range(150)]
    run(conn, candles=make_candles(closes))
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0


def test_backtest_is_persisted_as_a_run(conn):
    closes = [100 + 6 * math.sin(i / 3.0) for i in range(150)]
    summary = run(conn, candles=make_candles(closes))

    row = conn.execute(
        "SELECT * FROM backtest_runs WHERE id = ?", (summary.run_id,)
    ).fetchone()
    assert row is not None
    assert row["symbol"] == BTC
    assert row["source"] == "coinbase"
    assert row["max_position_pct"] > 0
    assert row["trades_json"].startswith("[")


def test_runs_accumulate_rather_than_replacing(conn):
    closes = [100 + 6 * math.sin(i / 3.0) for i in range(150)]
    run(conn, candles=make_candles(closes))
    run(conn, candles=make_candles(closes))
    assert conn.execute("SELECT COUNT(*) FROM backtest_runs").fetchone()[0] == 2


def test_source_is_recorded(conn):
    closes = [100 + 6 * math.sin(i / 3.0) for i in range(150)]
    candles = make_candles(closes)
    summary = run_backtest(
        conn,
        strategy_id=strategy_id_for(conn, "trend_follow"),
        symbol=BTC,
        timeframe="1h",
        candle_count=len(candles),
        feed=feed_from(candles, source="synthetic_feed"),
    )
    assert summary.source == "synthetic_feed"


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------


def test_unknown_strategy_is_refused(conn):
    with pytest.raises(ValueError, match="not found"):
        run_backtest(
            conn,
            strategy_id=9_999,
            symbol=BTC,
            timeframe="1h",
            candle_count=50,
            feed=feed_from(make_candles([100.0] * 50)),
        )


def test_insufficient_history_is_refused(conn):
    with pytest.raises(ValueError, match="Not enough history"):
        run(conn, candles=make_candles([100.0] * 4))


def test_uses_the_history_the_configuration_needs(conn):
    conn.execute(
        "UPDATE strategies SET params_json = ? WHERE name = 'trend_follow'",
        ('{"fast_period": 9, "slow_period": 21, "stop_loss_pct": 2.5, "take_profit_pct": 5.0}',),
    )
    closes = [100 + 6 * math.sin(i / 3.0) for i in range(120)]
    feed = feed_from(make_candles(closes))

    run_backtest(
        conn,
        strategy_id=strategy_id_for(conn, "trend_follow"),
        symbol=BTC,
        timeframe="1h",
        candle_count=120,
        feed=feed,
    )
    assert feed.calls[0][2] >= 120