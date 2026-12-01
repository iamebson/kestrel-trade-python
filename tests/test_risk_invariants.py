"""Phase 2 acceptance tests: risk invariants.

These are written as invariants rather than as example outputs, because the
question they answer is "can this ever be violated?" The sequences are generated
from a fixed seed, so a failure is always reproducible.
"""

from __future__ import annotations

import random

import pytest

from service.bot.core import db
from service.bot.risk import manager as risk

BTC = "BTC-USD"
ETH = "ETH-USD"


# --------------------------------------------------------------------------
# Fixtures and helpers
# --------------------------------------------------------------------------


@pytest.fixture()
def conn(tmp_path):
    connection = db.open_database(tmp_path / "bot.db")
    yield connection
    connection.close()


def set_config(conn, **fields) -> None:
    allowed = {
        "bot_mode",
        "is_running",
        "max_position_pct",
        "max_open_positions",
        "max_daily_drawdown_pct",
        "day_start_tz",
    }
    unknown = set(fields) - allowed
    assert not unknown, f"unknown config fields: {unknown}"
    assignments = ", ".join(f"{key} = ?" for key in fields)
    conn.execute(
        f"UPDATE bot_config SET {assignments} WHERE id = 1",
        tuple(fields.values()),
    )


def start_trading(conn, mode: str = "paper") -> None:
    set_config(conn, bot_mode=mode, is_running=1)


def set_balance(conn, mode: str, asset: str, free: float, locked: float = 0.0) -> None:
    conn.execute(
        """
        INSERT INTO balances (mode, asset, free, locked) VALUES (?, ?, ?, ?)
        ON CONFLICT(mode, asset) DO UPDATE SET free = excluded.free, locked = excluded.locked
        """,
        (mode, asset, free, locked),
    )


def apply_buy(conn, qty: float, price: float, mode: str = "paper") -> None:
    """Move cash into an asset, charging a 0.1% fee like the paper adapter will."""
    fee = qty * price * 0.001
    with db.transaction(conn):
        conn.execute(
            "UPDATE balances SET free = free - ? WHERE mode = ? AND asset = 'USD'",
            (qty * price + fee, mode),
        )
        conn.execute(
            """
            INSERT INTO balances (mode, asset, free, locked) VALUES (?, 'BTC', ?, 0.0)
            ON CONFLICT(mode, asset) DO UPDATE SET free = free + excluded.free
            """,
            (mode, qty),
        )


def exposure_cap(conn, prices) -> float:
    snapshot = risk.compute_portfolio(conn, "paper", prices)
    pct = conn.execute("SELECT max_position_pct FROM bot_config WHERE id = 1").fetchone()[0]
    return snapshot.equity * pct / 100.0


def order_count(conn, mode: str = "paper") -> int:
    return int(
        conn.execute("SELECT COUNT(*) FROM orders WHERE mode = ?", (mode,)).fetchone()[0]
    )


# --------------------------------------------------------------------------
# Valuation
# --------------------------------------------------------------------------


def test_portfolio_values_holdings_at_market_price(conn):
    set_balance(conn, "paper", "BTC", 0.5)
    snapshot = risk.compute_portfolio(conn, "paper", {BTC: 40_000.0})

    assert snapshot.usd_free == 10_000.0
    assert snapshot.exposure("BTC") == pytest.approx(20_000.0)
    assert snapshot.equity == pytest.approx(30_000.0)
    assert snapshot.open_positions == 1
    assert snapshot.priced


def test_equity_includes_cash_and_positions(conn):
    set_balance(conn, "paper", "BTC", 1.0)
    set_balance(conn, "paper", "ETH", 2.0)
    snapshot = risk.compute_portfolio(conn, "paper", {BTC: 100.0, ETH: 10.0})
    assert snapshot.equity == pytest.approx(10_000 + 100 + 20)


def test_tiny_holding_is_not_a_position(conn):
    set_balance(conn, "paper", "BTC", 0.00001)  # worth well under $5
    snapshot = risk.compute_portfolio(conn, "paper", {BTC: 100_000.0})
    assert snapshot.open_positions == 0


def test_unpriced_holding_is_reported_not_valued_at_zero(conn):
    set_balance(conn, "paper", "BTC", 1.0)
    snapshot = risk.compute_portfolio(conn, "paper", {})
    assert snapshot.missing_prices == ("BTC",)
    assert not snapshot.priced


# --------------------------------------------------------------------------
# Per-asset exposure cap (PLAN.md F4)
# --------------------------------------------------------------------------


def test_exposure_cap_is_per_asset_not_per_order(conn):
    start_trading(conn)
    set_config(conn, max_position_pct=10.0)  # cap: $1,000 of $10,000
    prices = {BTC: 100.0}

    first = risk.evaluate_order(conn, mode="paper", symbol=BTC, side="buy", price=100.0, prices=prices)
    assert first.approved
    notional = first.qty * 100.0
    # It should use essentially the whole allowance (leaving a hair for the fee),
    # and never exceed it.
    assert notional <= 1_000.0
    assert notional >= 999.0

    apply_buy(conn, first.qty, 100.0)

    # The position is now full, so a second signal must be refused outright.
    second = risk.evaluate_order(conn, mode="paper", symbol=BTC, side="buy", price=100.0, prices=prices)
    assert not second.approved
    assert second.code == risk.POSITION_CAP


def test_buy_shrinks_to_the_remaining_allowance(conn):
    start_trading(conn)
    set_config(conn, max_position_pct=10.0)
    prices = {BTC: 100.0}

    # $950 of a $1,095 cap is already held (the cap is 10% of a $10,950
    # portfolio, and the holding itself counts towards equity).
    set_balance(conn, "paper", "BTC", 9.5)
    snapshot = risk.compute_portfolio(conn, "paper", prices)
    allowance = snapshot.equity * 0.10 - snapshot.exposure("BTC")

    decision = risk.evaluate_order(conn, mode="paper", symbol=BTC, side="buy", price=100.0, prices=prices)

    assert decision.approved
    notional = decision.qty * 100.0
    assert notional <= allowance
    assert notional >= allowance * 0.999, "should use nearly all of the allowance"


def test_repeated_buys_never_exceed_the_cap(tmp_path_factory):
    """The core invariant, over a seeded random price walk.

    Price appreciation afterwards is market drift, not a risk breach, so the
    assertion is made at the moment of each fill.
    """
    rng = random.Random(20261201)
    for pct in (2.0, 5.0, 10.0, 25.0):
        path = tmp_path_factory.mktemp(f"cap{pct:g}") / "bot.db"
        conn = db.open_database(path)
        try:
            start_trading(conn)
            set_config(conn, max_position_pct=pct, max_open_positions=5)
            price = 100.0
            fills = 0

            for _ in range(40):
                price = max(1.0, price * (1 + rng.uniform(-0.02, 0.02)))
                prices = {BTC: price}
                decision = risk.evaluate_order(
                    conn, mode="paper", symbol=BTC, side="buy", price=price, prices=prices
                )
                if not decision.approved:
                    continue

                apply_buy(conn, decision.qty, price)
                fills += 1

                snapshot = risk.compute_portfolio(conn, "paper", prices)
                cap = snapshot.equity * pct / 100.0
                assert snapshot.exposure("BTC") <= cap + 0.01, (
                    f"exposure {snapshot.exposure('BTC')} exceeded cap {cap} "
                    f"at {pct}% after a fill at {price}"
                )
            assert fills > 0, "no fill occurred; the invariant was never exercised"
        finally:
            conn.close()


def test_cap_uses_equity_not_cash(conn):
    """"A position grows in value, so the cap must scale with equity, not cash."""
    start_trading(conn)
    set_config(conn, max_position_pct=10.0)
    set_balance(conn, "paper", "BTC", 0.5)  # $20,000 at 40k, $10,000 cash
    prices = {BTC: 40_000.0}
    snapshot = risk.compute_portfolio(conn, "paper", prices)
    assert snapshot.equity == pytest.approx(30_000.0)

    decision = risk.evaluate_order(conn, mode="paper", symbol=BTC, side="buy", price=40_000.0, prices=prices)
    # cap = 10% of 30,000 = 3,000; already 20,000 -> already over -> refused
    assert not decision.approved
    assert decision.code == risk.POSITION_CAP


# --------------------------------------------------------------------------
# Position count
# --------------------------------------------------------------------------


def test_max_open_positions_blocks_a_new_asset(conn):
    start_trading(conn)
    set_config(conn, max_open_positions=1, max_position_pct=10.0)
    set_balance(conn, "paper", "BTC", 0.1)  # a small but real position

    decision = risk.evaluate_order(
        conn, mode="paper", symbol=ETH, side="buy", price=10.0, prices={BTC: 100.0, ETH: 10.0}
    )
    assert not decision.approved
    assert decision.code == risk.MAX_POSITIONS


def test_a_holding_does_not_count_as_a_new_position(conn):
    start_trading(conn)
    set_config(conn, max_open_positions=1, max_position_pct=50.0)
    set_balance(conn, "paper", "BTC", 0.2)  # $20 of a $10,000 portfolio

    decision = risk.evaluate_order(
        conn, mode="paper", symbol=BTC, side="buy", price=100.0, prices={BTC: 100.0}
    )
    # Same asset, so the position-count limit does not apply; size limit does.
    assert decision.approved


# --------------------------------------------------------------------------
# Daily loss limit (PLAN.md F2, F3)
# --------------------------------------------------------------------------


def _open_day(conn, prices, trade_date: str | None = None):
    """Establish the day's baseline before any position exists."""
    return risk.evaluate_drawdown(conn, "paper", prices, trade_date=trade_date)


def test_drawdown_trips_on_an_unrealised_loss(conn):
    """F2: the limit must respond to a fall in value, with nothing sold."""
    start_trading(conn)
    set_config(conn, max_daily_drawdown_pct=3.0)
    _open_day(conn, {BTC: 100.0})

    # A purchase at 100: $5,000 cash, 50 BTC.
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)

    state = _open_day(conn, {BTC: 90.0})

    assert state.priced
    assert state.equity_mark == pytest.approx(9_500.0)
    assert state.drawdown_pct == pytest.approx(5.0)
    assert state.tripped
    assert state.tripped_now


def test_no_sell_is_recorded_when_the_limit_trips(conn):
    start_trading(conn)
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)

    _open_day(conn, {BTC: 80.0})

    assert order_count(conn) == 0, "the risk layer must never trade on its own"


def test_small_dip_does_not_trip(conn):
    start_trading(conn)
    set_config(conn, max_daily_drawdown_pct=3.0)
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)

    state = _open_day(conn, {BTC: 98.0})
    assert not state.tripped
    assert state.drawdown_pct == pytest.approx(1.0)


def test_profit_never_trips(conn):
    start_trading(conn)
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)

    state = _open_day(conn, {BTC: 120.0})
    assert not state.tripped
    assert state.drawdown_pct < 0


def test_tripping_pauses_the_engine(conn):
    start_trading(conn)
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)
    _open_day(conn, {BTC: 80.0})

    assert conn.execute("SELECT is_running FROM bot_config").fetchone()[0] == 0


def test_trip_is_recorded_once(conn):
    start_trading(conn)
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)

    first = _open_day(conn, {BTC: 80.0})
    assert first.tripped_now

    set_config(conn, is_running=1)  # pretend someone re-enabled the engine
    second = _open_day(conn, {BTC: 80.0})
    assert second.tripped
    assert not second.tripped_now, "the trip must be recorded once, not on every cycle"


def test_equal_equity_never_trips(conn):
    start_trading(conn)
    _open_day(conn, {BTC: 100.0})
    state = _open_day(conn, {BTC: 100.0})
    assert state.drawdown_pct == pytest.approx(0.0)
    assert not state.tripped


# --------------------------------------------------------------------------
# Blocking behaviour at the limit
# --------------------------------------------------------------------------


def test_limit_blocks_buys_and_permits_sells(conn):
    start_trading(conn)
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)
    _open_day(conn, {BTC: 80.0})
    set_config(conn, is_running=1)

    prices = {BTC: 80.0}
    buy = risk.evaluate_order(conn, mode="paper", symbol=BTC, side="buy", price=80.0, prices=prices)
    assert not buy.approved
    assert buy.code == risk.KILL_SWITCH

    sell = risk.evaluate_order(conn, mode="paper", symbol=BTC, side="sell", price=80.0, prices=prices)
    assert sell.approved, "an operator must always be able to reduce exposure"
    assert sell.qty == pytest.approx(50.0)


def test_reset_rebaselines_so_it_does_not_retrip(conn):
    """F5: clearing the flag alone would re-trip on the next evaluation."""
    start_trading(conn)
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)
    _open_day(conn, {BTC: 80.0})

    risk.reset_kill_switch(conn, "paper")
    set_config(conn, is_running=1)

    after = _open_day(conn, {BTC: 80.0})
    assert not after.tripped
    assert after.drawdown_pct == pytest.approx(0.0)
    assert after.starting_equity == pytest.approx(9_000.0)


def test_reset_leaves_realised_pnl_intact(conn):
    """The limit is measured on equity now, so the reporting figure is kept."""
    start_trading(conn)
    _open_day(conn, {BTC: 100.0})
    conn.execute(
        "UPDATE daily_metrics SET realized_pnl = -123.45 WHERE mode = 'paper'"
    )
    risk.reset_kill_switch(conn, "paper")
    realised = conn.execute(
        "SELECT realized_pnl FROM daily_metrics WHERE mode = 'paper'"
    ).fetchone()[0]
    assert realised == pytest.approx(-123.45)


def test_reset_without_a_row_is_a_no_op(conn):
    start_trading(conn)
    risk.reset_kill_switch(conn, "paper")  # must not raise


# --------------------------------------------------------------------------
# Zero and unpriced portfolios (PLAN.md F3)
# --------------------------------------------------------------------------


def test_non_positive_baseline_is_refused(conn):
    with pytest.raises(ValueError, match="positive baseline"):
        risk.ensure_daily_metrics(conn, "paper", 0.0)
    with pytest.raises(ValueError, match="positive baseline"):
        risk.ensure_daily_metrics(conn, "paper", -5.0)


def test_empty_portfolio_cannot_trade(conn):
    start_trading(conn, "live")
    decision = risk.evaluate_order(
        conn, mode="live", symbol=BTC, side="buy", price=100.0, prices={BTC: 100.0}
    )
    assert not decision.approved
    assert decision.code == risk.UNPRICED


def test_unpriced_holding_blocks_trading(conn):
    start_trading(conn)
    set_balance(conn, "paper", "ETH", 1.0)
    decision = risk.evaluate_order(
        conn, mode="paper", symbol=BTC, side="buy", price=100.0, prices={BTC: 100.0}
    )
    assert not decision.approved
    assert decision.code == risk.UNPRICED
    assert "ETH" in decision.reason


# --------------------------------------------------------------------------
# Input validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize("price", [0.0, -1.0, float("nan"), float("inf")])
def test_non_finite_or_negative_price_is_refused(conn, price):
    start_trading(conn)
    decision = risk.evaluate_order(
        conn, mode="paper", symbol=BTC, side="buy", price=price, prices={BTC: 100.0}
    )
    assert not decision.approved
    assert decision.code == risk.INVALID_PRICE


def test_below_minimum_notional_is_refused(conn):
    start_trading(conn)
    # $10 of equity allows a $10 position, but the fee-aware size drops just
    # under the $10 minimum, so it must be refused rather than rounded up.
    set_config(conn, max_position_pct=100.0)
    set_balance(conn, "paper", "USD", 10.0)
    decision = risk.evaluate_order(
        conn, mode="paper", symbol=BTC, side="buy", price=100.0, prices={BTC: 100.0}
    )
    assert not decision.approved
    assert decision.code == risk.MIN_NOTIONAL


def test_backtest_is_not_a_trading_mode(conn):
    start_trading(conn)
    decision = risk.evaluate_order(
        conn, mode="backtest", symbol=BTC, side="buy", price=100.0, prices={BTC: 100.0}
    )
    assert not decision.approved
    assert decision.code == risk.INVALID_MODE


def test_unknown_side_is_refused(conn):
    start_trading(conn)
    decision = risk.evaluate_order(
        conn, mode="paper", symbol=BTC, side="short", price=100.0, prices={BTC: 100.0}
    )
    assert not decision.approved
    assert decision.code == risk.INVALID_MODE


# --------------------------------------------------------------------------
# Sells
# --------------------------------------------------------------------------


def test_sell_without_a_position_is_refused(conn):
    start_trading(conn)
    decision = risk.evaluate_order(
        conn, mode="paper", symbol=BTC, side="sell", price=100.0, prices={BTC: 100.0}
    )
    assert not decision.approved
    assert decision.code == risk.NO_POSITION


def test_sell_returns_the_whole_free_balance(conn):
    start_trading(conn)
    set_balance(conn, "paper", "BTC", 1.23456789)
    decision = risk.evaluate_order(
        conn, mode="paper", symbol=BTC, side="sell", price=100.0, prices={BTC: 100.0}
    )
    assert decision.approved
    assert decision.qty == pytest.approx(1.234567, abs=1e-9)


# --------------------------------------------------------------------------
# Trading gate (PLAN.md F5)
# --------------------------------------------------------------------------


def test_gate_allows_a_running_bot(conn):
    start_trading(conn)
    allowed, _ = risk.trading_gate(conn, "paper")
    assert allowed


def test_gate_blocks_a_paused_bot(conn):
    set_config(conn, bot_mode="paper", is_running=0)
    allowed, reason = risk.trading_gate(conn, "paper")
    assert not allowed
    assert "paused" in reason


def test_gate_blocks_a_mode_mismatch(conn):
    set_config(conn, bot_mode="paper", is_running=1)
    allowed, reason = risk.trading_gate(conn, "live")
    assert not allowed
    assert "not live" in reason


def test_gate_blocks_after_the_limit_trips(conn):
    start_trading(conn)
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)
    _open_day(conn, {BTC: 80.0})

    allowed, reason = risk.trading_gate(conn, "paper")
    assert not allowed
    assert "loss limit" in reason


def test_paused_engine_rejects_orders_regardless_of_caller(conn):
    """F5: no entry point may trade while paused, including a forced cycle."""
    set_config(conn, bot_mode="paper", is_running=0)
    decision = risk.evaluate_order(
        conn, mode="paper", symbol=BTC, side="buy", price=100.0, prices={BTC: 100.0}
    )
    assert not decision.approved
    assert decision.code == risk.NOT_RUNNING


def test_manual_action_can_bypass_the_running_check_only(conn):
    """Explicitly manual flows may ask for the check to be skipped, but the
    loss limit still applies."""
    set_config(conn, bot_mode="paper", is_running=0, max_daily_drawdown_pct=3.0)
    decision = risk.evaluate_order(
        conn,
        mode="paper",
        symbol=BTC,
        side="buy",
        price=100.0,
        prices={BTC: 100.0},
        require_running=False,
    )
    assert decision.approved

    # ...and a tripped limit is still enforced.
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)
    _open_day(conn, {BTC: 80.0})
    blocked = risk.evaluate_order(
        conn,
        mode="paper",
        symbol=BTC,
        side="buy",
        price=80.0,
        prices={BTC: 80.0},
        require_running=False,
    )
    assert not blocked.approved
    assert blocked.code == risk.KILL_SWITCH


# --------------------------------------------------------------------------
# Daily metrics bookkeeping (PLAN.md F15, F18)
# --------------------------------------------------------------------------


def test_daily_rows_are_separate_per_mode(conn):
    set_balance(conn, "live", "USD", 1_000.0)
    risk.evaluate_drawdown(conn, "paper", {})
    risk.evaluate_drawdown(conn, "live", {})

    modes = {
        row[0]
        for row in conn.execute("SELECT mode FROM daily_metrics")
    }
    assert modes == {"paper", "live"}


def test_daily_rows_are_separate_per_day(conn):
    risk.evaluate_drawdown(conn, "paper", {}, trade_date="2026-12-01")
    risk.evaluate_drawdown(conn, "paper", {}, trade_date="2026-12-02")

    dates = {row[0] for row in conn.execute("SELECT trade_date FROM daily_metrics")}
    assert dates == {"2026-12-01", "2026-12-02"}


def test_opening_equity_is_written_once(conn):
    """F15: one writer, and an established baseline is never overwritten."""
    first = risk.ensure_daily_metrics(conn, "paper", 10_000.0, trade_date="2026-12-01")
    second = risk.ensure_daily_metrics(conn, "paper", 1.0, trade_date="2026-12-01")
    assert first["starting_equity"] == pytest.approx(10_000.0)
    assert second["starting_equity"] == pytest.approx(10_000.0)


def test_equity_mark_is_refreshed_each_evaluation(conn):
    risk.evaluate_drawdown(conn, "paper", {}, trade_date="2026-12-01")
    set_balance(conn, "paper", "USD", 7_500.0)
    risk.evaluate_drawdown(conn, "paper", {}, trade_date="2026-12-01")

    row = conn.execute(
        "SELECT equity_mark FROM daily_metrics WHERE trade_date = '2026-12-01'"
    ).fetchone()
    assert row["equity_mark"] == pytest.approx(7_500.0)


def test_drawdown_reports_headroom(conn):
    start_trading(conn)
    set_config(conn, max_daily_drawdown_pct=5.0)
    _open_day(conn, {BTC: 100.0})
    set_balance(conn, "paper", "USD", 5_000.0)
    set_balance(conn, "paper", "BTC", 50.0)

    # $5,000 cash + 50 BTC at $98 = $9,900, i.e. 1% down against a 5% limit.
    state = _open_day(conn, {BTC: 98.0})
    assert state.headroom_pct == pytest.approx(4.0)
    assert not state.tripped