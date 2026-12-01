"""Paper execution tests.

The accounting rules are the point: a round trip must cost two fees, a partial
exit must not corrupt the cost basis, and every rejection must leave a record.
"""

from __future__ import annotations

import pytest

from service.bot.core import db
from service.bot.execution.base import OrderRequest
from service.bot.execution.paper import PaperExecutionAdapter

BTC = "BTC-USD"
STRATEGY_ID = 1


@pytest.fixture()
def conn(tmp_path):
    connection = db.open_database(tmp_path / "bot.db")
    strategy_id = connection.execute("SELECT id FROM strategies LIMIT 1").fetchone()[0]
    yield connection, strategy_id
    connection.close()


def paper(conn, strategy_id, side, qty, price, symbol=BTC, reason="test"):
    adapter = PaperExecutionAdapter()
    return adapter.execute(
        conn,
        OrderRequest(
            mode="paper",
            strategy_id=strategy_id,
            symbol=symbol,
            side=side,
            qty=qty,
            price=price,
            reason=reason,
        ),
    )


def cash(conn):
    return conn.execute(
        "SELECT free FROM balances WHERE mode = 'paper' AND asset = 'USD'"
    ).fetchone()[0]


def held(conn, asset="BTC"):
    row = conn.execute(
        "SELECT free FROM balances WHERE mode = 'paper' AND asset = ?", (asset,)
    ).fetchone()
    return row["free"] if row else 0.0


def avg_cost(conn, asset="BTC"):
    row = conn.execute(
        "SELECT avg_cost FROM position_costs WHERE mode = 'paper' AND asset = ?",
        (asset,),
    ).fetchone()
    return row["avg_cost"] if row else None


# --------------------------------------------------------------------------
# Buys
# --------------------------------------------------------------------------


def test_buy_fills_and_moves_cash(conn):
    connection, sid = conn
    result = paper(connection, sid, "buy", 1.0, 100.0)

    assert result.filled
    assert result.fee == pytest.approx(0.1)
    assert held(connection) == pytest.approx(1.0)
    # $100 notional plus $0.10 fee
    assert cash(connection) == pytest.approx(9_899.9)


def test_buy_records_cost_basis_including_the_fee(conn):
    connection, sid = conn
    paper(connection, sid, "buy", 1.0, 100.0)
    assert avg_cost(connection) == pytest.approx(100.1)


def test_insufficient_cash_is_rejected_and_recorded(conn):
    connection, sid = conn
    result = paper(connection, sid, "buy", 1_000.0, 100.0)

    assert result.status == "rejected"
    assert held(connection) == 0.0
    assert cash(connection) == pytest.approx(10_000.0)

    row = connection.execute("SELECT * FROM orders").fetchone()
    assert row["status"] == "rejected"
    assert row["side"] == "buy"


def test_every_fill_writes_exactly_one_order(conn):
    connection, sid = conn
    paper(connection, sid, "buy", 1.0, 100.0)
    paper(connection, sid, "sell", 1.0, 110.0)
    assert connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 2


# --------------------------------------------------------------------------
# Cost basis (PLAN.md F16)
# --------------------------------------------------------------------------


def test_cost_basis_is_a_weighted_average(conn):
    connection, sid = conn
    paper(connection, sid, "buy", 1.0, 100.0)  # 100.00 + 0.10 fee
    paper(connection, sid, "buy", 1.0, 200.0)  # 200.00 + 0.20 fee

    assert held(connection) == pytest.approx(2.0)
    # (100.10 + 200.20) / 2
    assert avg_cost(connection) == pytest.approx(150.15)


def test_sell_realises_against_the_average_not_the_last_buy(conn):
    """F16: the old build used the most recent buy price, double counting."""
    connection, sid = conn
    paper(connection, sid, "buy", 1.0, 100.0)
    paper(connection, sid, "buy", 1.0, 200.0)

    result = paper(connection, sid, "sell", 2.0, 150.0)

    gross = 2.0 * 150.0
    fee = gross * 0.001
    expected = (gross - fee) - 2.0 * 150.15
    assert result.pnl == pytest.approx(expected, abs=1e-6)


def test_partial_sell_keeps_the_average_cost(conn):
    connection, sid = conn
    paper(connection, sid, "buy", 2.0, 100.0)
    before = avg_cost(connection)

    paper(connection, sid, "sell", 1.0, 120.0)

    assert held(connection) == pytest.approx(1.0)
    assert avg_cost(connection) == pytest.approx(before)


def test_full_sell_clears_the_cost_basis(conn):
    connection, sid = conn
    paper(connection, sid, "buy", 1.0, 100.0)
    paper(connection, sid, "sell", 1.0, 100.0)

    assert held(connection) == pytest.approx(0.0)
    assert avg_cost(connection) is None


def test_reentry_after_a_full_exit_starts_a_fresh_basis(conn):
    connection, sid = conn
    paper(connection, sid, "buy", 1.0, 100.0)
    paper(connection, sid, "sell", 1.0, 100.0)
    paper(connection, sid, "buy", 1.0, 300.0)

    assert avg_cost(connection) == pytest.approx(300.3)


# --------------------------------------------------------------------------
# Sells
# --------------------------------------------------------------------------


def test_sell_fee_uses_the_quantity_actually_sold(conn):
    """F20: requesting more than the balance must not overcharge the fee."""
    connection, sid = conn
    paper(connection, sid, "buy", 1.0, 100.0)

    result = paper(connection, sid, "sell", 5.0, 100.0)

    assert result.filled_qty == pytest.approx(1.0)
    assert result.fee == pytest.approx(0.1), "fee must be charged on 1 unit, not 5"


def test_sell_without_a_position_is_rejected_and_recorded(conn):
    """F21: rejected sells used to vanish from the audit trail."""
    connection, sid = conn
    result = paper(connection, sid, "sell", 1.0, 100.0)

    assert result.status == "rejected"
    rows = connection.execute("SELECT * FROM orders").fetchall()
    assert len(rows) == 1
    assert rows[0]["status"] == "rejected"
    assert rows[0]["side"] == "sell"


def test_cash_never_goes_negative(conn):
    connection, sid = conn
    paper(connection, sid, "buy", 99.0, 100.0)  # spends nearly everything
    balance = cash(connection)
    assert balance >= 0.0


def test_round_trip_records_both_fees(conn):
    connection, sid = conn
    paper(connection, sid, "buy", 1.0, 100.0)
    sell = paper(connection, sid, "sell", 1.0, 100.0)

    # Flat price: the loss is exactly the two fees.
    assert sell.pnl == pytest.approx(-0.2, abs=1e-9)