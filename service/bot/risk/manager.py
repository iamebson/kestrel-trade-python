"""Risk control: the single gate every order passes through.

Design commitments, each traceable to a defect in the original TypeScript build:

* **Exposure is per asset, not per order** (PLAN.md F4). The cap is a ceiling on
  what one asset may be worth, so repeated buy signals draw from one remaining
  allowance and then stop. The old build capped each order independently and let
  a position grow without limit.
* **The daily loss limit is mark-to-market** (F2). It compares the portfolio's
  current worth against the day's opening worth, so an unrealised collapse trips
  it. The old build compared *realised* profit and loss, which meant a position
  that fell 40% without being sold tripped nothing.
* **The limit is evaluated on every cycle, not only when an order is attempted**
  (F2). ``evaluate_drawdown`` exists to be called independently of order flow.
* **One writer owns the day's metric row** (F15), and a zero opening balance is
  refused rather than stored (F3), because a stored zero makes the limit
  unreachable.
* **Sells are never blocked by the loss limit.** Refusing to let an operator
  reduce exposure during a drawdown would be the opposite of safe.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from service.bot.core import db
from service.bot.core.logger import log_event
from service.bot.core.models import MIN_ORDER_NOTIONAL_USD, BotConfigRow
from service.bot.risk.sizing import (
    DEFAULT_FEE_RATE,
    MAX_POSITIONS,
    MIN_NOTIONAL,
    MIN_POSITION_VALUE_USD,
    POSITION_CAP,
    sellable_qty,
    size_buy,
)

TRADING_MODES = ("paper", "live")

# Decision codes. Stable strings, so the API and tests can assert on them
# without matching on human-readable text.
APPROVED = "approved"
KILL_SWITCH = "kill_switch"
NOT_RUNNING = "not_running"
INVALID_MODE = "invalid_mode"
MODE_MISMATCH = "mode_mismatch"
INVALID_PRICE = "invalid_price"
UNPRICED = "unpriced"
NO_POSITION = "no_position"


# --------------------------------------------------------------------------
# Value types
# --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    """The portfolio valued at current prices."""

    equity: float
    usd_free: float
    #: USD value per asset, including ``USD`` itself at face value.
    exposures: Mapping[str, float]
    #: Distinct non-USD holdings worth at least ``MIN_POSITION_VALUE_USD``.
    open_positions: int
    #: Assets held but impossible to value, because no price was supplied.
    missing_prices: tuple[str, ...] = ()

    @property
    def priced(self) -> bool:
        return not self.missing_prices

    def exposure(self, asset: str) -> float:
        return float(self.exposures.get(asset, 0.0))


@dataclass(frozen=True, slots=True)
class DrawdownState:
    """The day's loss-limit status."""

    trade_date: str
    mode: str
    starting_equity: float
    equity_mark: float
    drawdown_pct: float
    limit_pct: float
    tripped: bool
    tripped_now: bool
    priced: bool

    @property
    def headroom_pct(self) -> float:
        """Percentage points of loss still permitted today."""
        return max(0.0, self.limit_pct - self.drawdown_pct)


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """Whether an order may proceed, and at what size."""

    approved: bool
    qty: float
    reason: str
    code: str

    def __bool__(self) -> bool:  # a decision reads naturally in an `if`
        return self.approved


# --------------------------------------------------------------------------
# Configuration and day key
# --------------------------------------------------------------------------


def _config(conn: sqlite3.Connection) -> BotConfigRow:
    row = conn.execute("SELECT * FROM bot_config WHERE id = 1").fetchone()
    if row is None:
        raise RuntimeError("bot_config row is missing; the database was not seeded")
    return BotConfigRow.from_row(row)


def load_config(conn: sqlite3.Connection) -> BotConfigRow:
    """Public accessor for the single configuration row."""
    return _config(conn)


def current_trade_date(conn: sqlite3.Connection, tz: str | None = None) -> str:
    """The trading day the metrics are keyed on.

    Defaults to the operator's configured zone, so the "day" rolls over at their
    midnight rather than at UTC midnight (PLAN.md F18).
    """
    zone = tz if tz is not None else _config(conn).day_start_tz
    return db.trade_day_key(tz=zone)


# --------------------------------------------------------------------------
# Valuation
# --------------------------------------------------------------------------


def compute_portfolio(
    conn: sqlite3.Connection,
    mode: str,
    prices: Mapping[str, float],
) -> PortfolioSnapshot:
    """Value every balance in ``mode`` at ``prices``.

    ``prices`` maps a symbol (``"BTC-USD"``) to its USD price. A holding with no
    price is reported in ``missing_prices`` instead of being silently valued at
    zero: valuing it at zero would understate equity and could trip the loss
    limit on a data glitch.
    """
    rows = conn.execute(
        "SELECT asset, free, locked FROM balances WHERE mode = ? ORDER BY asset",
        (mode,),
    ).fetchall()

    usd_free = 0.0
    exposures: dict[str, float] = {}
    missing: list[str] = []

    for row in rows:
        asset = str(row["asset"])
        total = float(row["free"]) + float(row["locked"])

        if asset == "USD":
            usd_free = float(row["free"])
            exposures["USD"] = total
            continue

        price = prices.get(f"{asset}-USD")
        if price is None or not math.isfinite(price) or price <= 0:
            if total > 0:
                missing.append(asset)
            exposures[asset] = 0.0
            continue

        exposures[asset] = total * price

    equity = round(sum(exposures.values()), 2)
    open_positions = sum(
        1
        for asset, value in exposures.items()
        if asset != "USD" and value >= MIN_POSITION_VALUE_USD
    )

    return PortfolioSnapshot(
        equity=equity,
        usd_free=usd_free,
        exposures={asset: round(value, 2) for asset, value in exposures.items()},
        open_positions=open_positions,
        missing_prices=tuple(missing),
    )


# --------------------------------------------------------------------------
# Daily metrics
# --------------------------------------------------------------------------


def _metric_row(
    conn: sqlite3.Connection, trade_date: str, mode: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM daily_metrics WHERE trade_date = ? AND mode = ?",
        (trade_date, mode),
    ).fetchone()


def ensure_daily_metrics(
    conn: sqlite3.Connection,
    mode: str,
    opening_equity: float,
    *,
    trade_date: str | None = None,
) -> sqlite3.Row:
    """Return the day's row, creating it once with ``opening_equity``.

    This is the only function that creates a row. Creating it with
    ``INSERT ... ON CONFLICT DO NOTHING`` means a concurrent caller cannot
    overwrite the day's established baseline, so the limit is measured from one
    consistent opening value (PLAN.md F15).
    """
    date = trade_date or current_trade_date(conn)
    if not math.isfinite(opening_equity) or opening_equity <= 0:
        # F3: a non-positive baseline makes the loss limit unreachable, so it is
        # refused outright rather than stored.
        raise ValueError(
            f"Refusing to record an opening equity of {opening_equity!r} for "
            f"{mode} on {date}; the daily loss limit needs a positive baseline."
        )

    with db.transaction(conn):
        conn.execute(
            """
            INSERT INTO daily_metrics (trade_date, mode, starting_equity, equity_mark)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(trade_date, mode) DO NOTHING
            """,
            (date, mode, opening_equity, opening_equity),
        )

    row = _metric_row(conn, date, mode)
    if row is None:  # pragma: no cover - only reachable on a concurrent delete
        raise RuntimeError(f"daily_metrics row vanished for {mode} on {date}")
    return row


def evaluate_drawdown(
    conn: sqlite3.Connection,
    mode: str,
    prices: Mapping[str, float],
    *,
    trade_date: str | None = None,
) -> DrawdownState:
    """Price the portfolio and trip the daily loss limit if it has been breached.

    Intended to run on **every** engine cycle, whether or not an order is being
    considered. Calling it only before orders (as the original build did) leaves
    a drawdown undetected during a quiet period.
    """
    config = _config(conn)
    limit_pct = float(config.max_daily_drawdown_pct)
    date = trade_date or current_trade_date(conn, config.day_start_tz)
    snapshot = compute_portfolio(conn, mode, prices)

    row = _metric_row(conn, date, mode)
    if row is None:
        if not snapshot.priced or snapshot.equity <= 0:
            # Nothing to baseline: fail closed rather than invent a number.
            return DrawdownState(
                trade_date=date,
                mode=mode,
                starting_equity=0.0,
                equity_mark=snapshot.equity,
                drawdown_pct=0.0,
                limit_pct=limit_pct,
                tripped=True,
                tripped_now=False,
                priced=False,
            )
        row = ensure_daily_metrics(
            conn, mode, snapshot.equity, trade_date=date
        )

    starting = float(row["starting_equity"])
    drawdown_pct = (starting - snapshot.equity) / starting * 100.0
    already_tripped = int(row["kill_switch_triggered"]) == 1
    breached = drawdown_pct >= limit_pct
    tripped_now = breached and not already_tripped

    with db.transaction(conn):
        conn.execute(
            "UPDATE daily_metrics SET equity_mark = ? WHERE trade_date = ? AND mode = ?",
            (snapshot.equity, date, mode),
        )
        if tripped_now:
            conn.execute(
                "UPDATE daily_metrics SET kill_switch_triggered = 1 "
                "WHERE trade_date = ? AND mode = ?",
                (date, mode),
            )
            # Pausing is the conservative response: stop *everything* now, then
            # let a human decide. The per-mode flag above is what gates mode
            # switches, so switching modes is not a way around the halt.
            conn.execute(
                "UPDATE bot_config SET is_running = 0, updated_at = CURRENT_TIMESTAMP "
                "WHERE id = 1"
            )

    if tripped_now and snapshot.priced:
        log_event(
            conn,
            "ERROR",
            "risk_manager",
            f"Daily loss limit reached in {mode} mode: portfolio is down "
            f"{drawdown_pct:.2f}% from ${starting:,.2f} today (limit {limit_pct:g}%). "
            f"Bot paused; new buys blocked.",
        )

    return DrawdownState(
        trade_date=date,
        mode=mode,
        starting_equity=starting,
        equity_mark=snapshot.equity,
        drawdown_pct=drawdown_pct,
        limit_pct=limit_pct,
        tripped=already_tripped or breached,
        tripped_now=tripped_now,
        priced=snapshot.priced,
    )


def reset_kill_switch(
    conn: sqlite3.Connection,
    mode: str,
    *,
    trade_date: str | None = None,
) -> None:
    """Clear today's halt and re-open the loss budget from the current value.

    Re-baselining is what makes a reset meaningful: clearing the flag alone would
    re-trip on the very next evaluation, because the limit is measured against an
    unchanged opening balance (PLAN.md F5). This deliberately forgives the prior
    loss for the remainder of the day, so it is logged loudly.
    """
    config = _config(conn)
    date = trade_date or current_trade_date(conn, config.day_start_tz)
    row = _metric_row(conn, date, mode)
    if row is None:
        return

    # Re-baseline to the last marked equity. No live prices are needed: the mark
    # is refreshed on every evaluation cycle.
    new_baseline = float(row["equity_mark"])
    if new_baseline <= 0:
        raise ValueError(
            f"Cannot reset the loss limit for {mode} on {date}: the marked "
            f"equity is {new_baseline!r}."
        )

    with db.transaction(conn):
        conn.execute(
            "UPDATE daily_metrics SET kill_switch_triggered = 0, starting_equity = ? "
            "WHERE trade_date = ? AND mode = ?",
            (new_baseline, date, mode),
        )

    log_event(
        conn,
        "WARN",
        "risk_manager",
        f"Daily loss limit manually reset for {mode} on {date}. New baseline "
        f"${new_baseline:,.2f}; today's earlier loss is forgiven.",
    )


# --------------------------------------------------------------------------
# Trading gate
# --------------------------------------------------------------------------


def gate_status(
    conn: sqlite3.Connection,
    mode: str,
    *,
    trade_date: str | None = None,
) -> tuple[str | None, str]:
    """Why trading is blocked, or ``(None, ...)`` when it is allowed.

    Returns a decision code as well as a message, so callers can distinguish
    "the loss limit tripped" from "the engine is paused" without matching on
    human-readable text.
    """
    config = _config(conn)
    if mode not in TRADING_MODES:
        return INVALID_MODE, f"{mode} is not a trading mode."
    if config.bot_mode != mode:
        return MODE_MISMATCH, f"The bot is in {config.bot_mode} mode, not {mode}."

    # Checked before `is_running` so that a bot paused *because* the limit
    # tripped reports the real cause rather than a generic "paused".
    date = trade_date or current_trade_date(conn, config.day_start_tz)
    row = _metric_row(conn, date, mode)
    if row is not None and int(row["kill_switch_triggered"]) == 1:
        return (
            KILL_SWITCH,
            "The daily loss limit is active. Reset it before opening new positions.",
        )

    if int(config.is_running) != 1:
        return NOT_RUNNING, "The engine is paused."

    return None, "Trading is allowed."


def trading_gate(
    conn: sqlite3.Connection,
    mode: str,
    *,
    trade_date: str | None = None,
) -> tuple[bool, str]:
    """Whether the engine may act in ``mode`` right now.

    Every entry point must consult this, so that a paused bot cannot be made to
    trade through a side door such as a forced cycle (PLAN.md F5).
    """
    code, reason = gate_status(conn, mode, trade_date=trade_date)
    return code is None, reason


# --------------------------------------------------------------------------
# Pre-trade check
# --------------------------------------------------------------------------


def evaluate_order(
    conn: sqlite3.Connection,
    *,
    mode: str,
    symbol: str,
    side: str,
    price: float,
    prices: Mapping[str, float],
    require_running: bool = True,
    trade_date: str | None = None,
    fee_rate: float = DEFAULT_FEE_RATE,
) -> RiskDecision:
    """Decide whether one order may proceed, and at what size.

    ``prices`` should cover every asset the portfolio holds, plus this order's
    symbol. ``require_running=False`` exists for explicitly manual, operator
    initiated actions; the engine must never pass it.
    """
    base_asset = symbol.split("-")[0]

    if mode not in TRADING_MODES:
        return RiskDecision(False, 0.0, f"{mode} is not a trading mode.", INVALID_MODE)

    if not math.isfinite(price) or price <= 0:
        return RiskDecision(
            False, 0.0, f"Refusing to trade {symbol} at a non-positive price.", INVALID_PRICE
        )

    if side not in ("buy", "sell"):
        return RiskDecision(False, 0.0, f"Unknown order side {side!r}.", INVALID_MODE)

    if require_running:
        block, reason = gate_status(conn, mode, trade_date=trade_date)
        # Risk-reducing exits stay available when the loss limit has tripped.
        # Blocking them would trap an operator in the position that caused the
        # halt.
        risk_reducing_exit = block == KILL_SWITCH and side == "sell"
        if block is not None and not risk_reducing_exit:
            return RiskDecision(False, 0.0, reason, block)

    snapshot = compute_portfolio(conn, mode, prices)
    if not snapshot.priced:
        held = ", ".join(snapshot.missing_prices)
        return RiskDecision(
            False,
            0.0,
            f"Cannot value the portfolio: no price for {held}. Trading is blocked "
            "rather than sizing orders against an unknown balance.",
            UNPRICED,
        )

    # Refresh the day's mark and trip the limit *before* considering the order.
    drawdown = evaluate_drawdown(conn, mode, prices, trade_date=trade_date)
    config = _config(conn)

    if side == "sell":
        return _evaluate_sell(conn, mode, base_asset, price)

    return _evaluate_buy(
        conn, mode, base_asset, price, snapshot, drawdown, config, fee_rate
    )


def _evaluate_sell(
    conn: sqlite3.Connection,
    mode: str,
    base_asset: str,
    price: float,
) -> RiskDecision:
    """Sells reduce exposure, so the loss limit never blocks them."""
    row = conn.execute(
        "SELECT free FROM balances WHERE mode = ? AND asset = ?", (mode, base_asset)
    ).fetchone()
    free = float(row["free"]) if row else 0.0

    qty = sellable_qty(free, price)
    if qty <= 0:
        return RiskDecision(
            False,
            0.0,
            f"No {base_asset} position held to sell.",
            NO_POSITION,
        )

    return RiskDecision(
        True,
        qty,
        f"Risk check passed: closing {qty} {base_asset}.",
        APPROVED,
    )


def _evaluate_buy(
    conn: sqlite3.Connection,
    mode: str,
    base_asset: str,
    price: float,
    snapshot: PortfolioSnapshot,
    drawdown: DrawdownState,
    config: BotConfigRow,
    fee_rate: float,
) -> RiskDecision:
    if not drawdown.priced:
        # Nothing was worth anything at the start of the day, so there is no
        # limit to measure against and no money to deploy.
        return RiskDecision(
            False, 0.0, "Cannot establish today's opening balance.", UNPRICED
        )

    if drawdown.tripped:
        return RiskDecision(
            False,
            0.0,
            f"Rejected by the daily loss limit ({drawdown.drawdown_pct:.2f}% of a "
            f"{drawdown.limit_pct:g}% allowance used).",
            KILL_SWITCH,
        )

    decision = size_buy(
        equity=snapshot.equity,
        current_exposure=snapshot.exposure(base_asset),
        usd_free=snapshot.usd_free,
        price=price,
        max_position_pct=float(config.max_position_pct),
        open_positions=snapshot.open_positions,
        max_open_positions=int(config.max_open_positions),
        fee_rate=fee_rate,
    )

    if decision.code == POSITION_CAP:
        return RiskDecision(
            False,
            0.0,
            f"Rejected: {base_asset} is already at "
            f"${snapshot.exposure(base_asset):,.2f} of a ${decision.cap_usd:,.2f} "
            f"position limit ({config.max_position_pct:g}% of equity).",
            POSITION_CAP,
        )

    if decision.code == MAX_POSITIONS:
        return RiskDecision(
            False,
            0.0,
            f"Rejected: maximum open positions limit "
            f"({config.max_open_positions}) reached.",
            MAX_POSITIONS,
        )

    if decision.code == MIN_NOTIONAL:
        return RiskDecision(
            False,
            0.0,
            f"Rejected: the order would be below the "
            f"${MIN_ORDER_NOTIONAL_USD:,.2f} minimum order size.",
            MIN_NOTIONAL,
        )

    return RiskDecision(
        True,
        decision.qty,
        f"Risk check passed: ${decision.notional:,.2f} of a ${decision.cap_usd:,.2f} "
        f"position limit ({config.max_position_pct:g}% of equity).",
        APPROVED,
    )