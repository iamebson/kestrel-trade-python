"""Paper trading: simulated fills against the SQLite ledger.

Each fill is a single transaction covering both balance updates, the cost-basis
update and the order row, so a crash cannot leave the ledger half-written. That
property survived the original build and was worth preserving.

What changed (see PLAN.md):

* **F16** — cost basis is a running weighted average held in ``position_costs``,
  not "the price of the most recent buy". The old approach double-counted profit
  after any partial exit or re-entry.
* **F20** — the fee is charged on the quantity actually sold, not the quantity
  requested. A sell larger than the balance used to overpay the fee.
* **F21** — rejected sells are recorded like rejected buys, so nothing
  disappears from the audit trail.
"""

from __future__ import annotations

import sqlite3

from service.bot.core import db
from service.bot.core.logger import log_event
from service.bot.execution.base import ExecutionAdapter, ExecutionResult, OrderRequest
from service.bot.risk.sizing import DEFAULT_FEE_RATE, blended_cost

#: Cash balances are rounded to cents, matching how the UI displays them.
CASH_DECIMALS = 2


class PaperExecutionAdapter(ExecutionAdapter):
    """Simulated execution against the paper ledger."""

    mode = "paper"

    def __init__(self, fee_rate: float = DEFAULT_FEE_RATE) -> None:
        self.fee_rate = fee_rate

    def execute(
        self, conn: sqlite3.Connection, request: OrderRequest
    ) -> ExecutionResult:
        base_asset = request.symbol.split("-")[0]

        # One transaction: balances, cost basis and the order row move together.
        with db.transaction(conn):
            if request.side == "buy":
                result = self._buy(conn, request, base_asset)
            else:
                result = self._sell(conn, request, base_asset)

        log_event(
            conn,
            "INFO" if result.filled else "WARN",
            "paper_adapter",
            result.message,
        )
        return result

    # -- internals ---------------------------------------------------------

    def _fee(self, notional: float) -> float:
        return round(notional * self.fee_rate, 8)

    def _balance(self, conn: sqlite3.Connection, asset: str) -> float:
        row = conn.execute(
            "SELECT free FROM balances WHERE mode = 'paper' AND asset = ?", (asset,)
        ).fetchone()
        return float(row["free"]) if row else 0.0

    def _avg_cost(self, conn: sqlite3.Connection, asset: str) -> float | None:
        row = conn.execute(
            "SELECT avg_cost FROM position_costs WHERE mode = 'paper' AND asset = ?",
            (asset,),
        ).fetchone()
        return float(row["avg_cost"]) if row else None

    def _set_avg_cost(
        self, conn: sqlite3.Connection, asset: str, avg_cost: float
    ) -> None:
        conn.execute(
            """
            INSERT INTO position_costs (mode, asset, avg_cost) VALUES ('paper', ?, ?)
            ON CONFLICT(mode, asset) DO UPDATE
                SET avg_cost = excluded.avg_cost, updated_at = CURRENT_TIMESTAMP
            """,
            (asset, avg_cost),
        )

    def _clear_avg_cost(self, conn: sqlite3.Connection, asset: str) -> None:
        conn.execute(
            "DELETE FROM position_costs WHERE mode = 'paper' AND asset = ?", (asset,)
        )

    def _credit_cash(self, conn: sqlite3.Connection, amount: float) -> None:
        conn.execute(
            "UPDATE balances SET free = free + ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE mode = 'paper' AND asset = 'USD'",
            (amount,),
        )

    def _debit_cash(self, conn: sqlite3.Connection, amount: float) -> None:
        conn.execute(
            "UPDATE balances SET free = free - ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE mode = 'paper' AND asset = 'USD'",
            (amount,),
        )

    def _adjust_base(self, conn: sqlite3.Connection, asset: str, delta: float) -> None:
        """Move a base-asset balance by ``delta``.

        Deliberately an UPDATE followed by an INSERT rather than an upsert: a
        negative delta cannot pass through ``INSERT ... ON CONFLICT``, because
        SQLite validates the proposed row against the CHECK constraints before
        it resolves the conflict.
        """
        cursor = conn.execute(
            """
            UPDATE balances
            SET free = free + ?, updated_at = CURRENT_TIMESTAMP
            WHERE mode = 'paper' AND asset = ?
            """,
            (delta, asset),
        )
        if cursor.rowcount == 0:
            if delta < 0:
                raise ValueError(
                    f"Cannot reduce a {asset} balance that does not exist."
                )
            conn.execute(
                "INSERT INTO balances (mode, asset, free, locked) "
                "VALUES ('paper', ?, ?, 0.0)",
                (asset, delta),
            )

    def _record_rejected(
        self,
        conn: sqlite3.Connection,
        request: OrderRequest,
        reason: str,
    ) -> ExecutionResult:
        info = conn.execute(
            """
            INSERT INTO orders (mode, strategy_id, exchange_order_id, symbol, side,
                                qty, price, fee, status, pnl, reason)
            VALUES ('paper', ?, NULL, ?, ?, ?, ?, 0.0, 'rejected', NULL, ?)
            """,
            (request.strategy_id, request.symbol, request.side, request.qty, request.price, reason),
        )
        return ExecutionResult(
            order_id=int(info.lastrowid) if info.lastrowid else None,
            status="rejected",
            filled_qty=0.0,
            filled_price=request.price,
            fee=0.0,
            pnl=None,
            message=reason,
        )

    def _record_fill(
        self,
        conn: sqlite3.Connection,
        request: OrderRequest,
        *,
        qty: float,
        price: float,
        fee: float,
        pnl: float | None,
    ) -> int:
        info = conn.execute(
            """
            INSERT INTO orders (mode, strategy_id, exchange_order_id, symbol, side,
                                qty, price, fee, status, pnl, reason)
            VALUES ('paper', ?, NULL, ?, ?, ?, ?, ?, 'filled', ?, ?)
            """,
            (
                request.strategy_id,
                request.symbol,
                request.side,
                qty,
                price,
                fee,
                pnl,
                request.reason,
            ),
        )
        return int(info.lastrowid or 0)

    def _buy(
        self, conn: sqlite3.Connection, request: OrderRequest, base_asset: str
    ) -> ExecutionResult:
        notional = request.qty * request.price
        fee = self._fee(notional)
        total_cost = notional + fee
        usd_free = self._balance(conn, "USD")

        if usd_free + 1e-9 < total_cost:
            return self._record_rejected(
                conn, request, "Insufficient paper USD balance."
            )

        held_qty = self._balance(conn, base_asset)
        prior_cost = self._avg_cost(conn, base_asset) or 0.0

        self._debit_cash(conn, total_cost)
        self._adjust_base(conn, base_asset, request.qty)
        self._set_avg_cost(
            conn,
            base_asset,
            blended_cost(held_qty, prior_cost, request.qty, notional, fee),
        )

        order_id = self._record_fill(
            conn,
            request,
            qty=request.qty,
            price=request.price,
            fee=fee,
            pnl=None,
        )

        return ExecutionResult(
            order_id=order_id,
            status="filled",
            filled_qty=request.qty,
            filled_price=request.price,
            fee=fee,
            pnl=None,
            message=(
                f"Paper buy filled: {request.qty} {base_asset} at "
                f"${request.price:,.2f} (fee ${fee:,.2f})."
            ),
        )

    def _sell(
        self, conn: sqlite3.Connection, request: OrderRequest, base_asset: str
    ) -> ExecutionResult:
        held_qty = self._balance(conn, base_asset)
        sell_qty = min(request.qty, held_qty)

        if sell_qty <= 0:
            return self._record_rejected(
                conn, request, f"No {base_asset} balance available to sell."
            )

        # F20: the fee follows the quantity actually sold.
        gross = sell_qty * request.price
        fee = self._fee(gross)
        proceeds = round(gross - fee, 8)

        basis_price = self._avg_cost(conn, base_asset)
        if basis_price is None:
            # A position with no recorded cost (legacy data): fall back to the
            # most recent filled buy, then to the sale price. Recorded profit is
            # then conservative rather than invented.
            basis_price = self._fallback_entry_price(conn, request.symbol, request.price)

        realized = round(proceeds - sell_qty * basis_price, 8)

        self._adjust_base(conn, base_asset, -sell_qty)
        self._credit_cash(conn, proceeds)

        remaining = held_qty - sell_qty
        if remaining <= 1e-12:
            self._clear_avg_cost(conn, base_asset)

        self._add_realized_pnl(conn, realized)

        order_id = self._record_fill(
            conn,
            request,
            qty=sell_qty,
            price=request.price,
            fee=fee,
            pnl=realized,
        )

        return ExecutionResult(
            order_id=order_id,
            status="filled",
            filled_qty=sell_qty,
            filled_price=request.price,
            fee=fee,
            pnl=realized,
            message=(
                f"Paper sell filled: {sell_qty} {base_asset} at "
                f"${request.price:,.2f} (profit {realized:+,.2f}, fee ${fee:,.2f})."
            ),
        )

    def _fallback_entry_price(
        self, conn: sqlite3.Connection, symbol: str, default: float
    ) -> float:
        row = conn.execute(
            """
            SELECT price FROM orders
            WHERE mode = 'paper' AND symbol = ? AND side = 'buy' AND status = 'filled'
            ORDER BY id DESC LIMIT 1
            """,
            (symbol,),
        ).fetchone()
        return float(row["price"]) if row else default

    def _add_realized_pnl(self, conn: sqlite3.Connection, amount: float) -> None:
        """Accumulate today's realised profit for reporting.

        ``orders.pnl`` remains authoritative; this column exists so the UI can
        show a day total without summing the whole table. If the day's row is
        absent the update is a no-op and the figure is still recoverable from
        the orders.
        """
        config = conn.execute("SELECT day_start_tz FROM bot_config WHERE id = 1").fetchone()
        zone = str(config["day_start_tz"]) if config else "local"
        today = db.trade_day_key(tz=zone)
        conn.execute(
            "UPDATE daily_metrics SET realized_pnl = realized_pnl + ? "
            "WHERE trade_date = ? AND mode = 'paper'",
            (amount, today),
        )
