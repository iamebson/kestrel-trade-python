"""The trading cycle: signal, risk, execution.

Four behaviours are load-bearing, each tied to a defect in the original build:

* **One strategy cannot break the cycle** (PLAN.md F11). Every strategy is
  evaluated inside its own error boundary, so a malformed row or a maths error
  becomes a logged skip instead of aborting the loop or crashing the process.
* **A strategy gets the history it says it needs** (F12). The feed request is
  derived from ``required_candles``, so a valid configuration can no longer sit
  on ``hold`` forever because the loop only ever fetched 90 candles.
* **Protective exits run even for a disabled strategy** (F13). Switching a
  strategy off must not strand an open position with no one watching it.
* **Fabricated prices never trade** (F17). A synthetic feed is reported to the
  operator and skipped.

The cycle is also safe to call concurrently: a second call returns immediately
rather than queueing, so the timer and the dashboard cannot double-trade.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from service.bot.core.logger import log_event
from service.bot.core.models import validate_strategy_params
from service.bot.data.market_feed import MarketFeedResult, get_candles
from service.bot.execution.base import OrderRequest
from service.bot.execution.paper import PaperExecutionAdapter
from service.bot.risk import manager as risk
from service.bot.strategies.base import PositionContext, Signal
from service.bot.strategies.registry import get_strategy

#: Never ask the exchange for less than this, even if a strategy needs less.
MIN_HISTORY = 120

#: Timeframe used to price a holding that no strategy is currently analysing.
PRICING_TIMEFRAME = "15m"

FeedFn = Callable[[str, str, int], MarketFeedResult]


@dataclass(frozen=True, slots=True)
class StrategySnapshot:
    """What one strategy currently thinks, for the dashboard."""

    strategy_id: int
    name: str
    display_name: str
    symbol: str
    timeframe: str
    action: str
    reason: str
    metadata: Mapping[str, float | str]
    last_price: float
    source: str
    evaluated_at: str


@dataclass(frozen=True, slots=True)
class CycleResult:
    executed: int
    blocked: str | None
    messages: tuple[str, ...]
    snapshots: tuple[StrategySnapshot, ...]


class TradingEngine:
    """Runs one pass over every strategy."""

    def __init__(
        self,
        *,
        feed: FeedFn | None = None,
        paper: PaperExecutionAdapter | None = None,
    ) -> None:
        self._feed: FeedFn = feed or get_candles
        self._paper = paper or PaperExecutionAdapter()
        self._lock = threading.Lock()
        self._snapshots: dict[int, StrategySnapshot] = {}

    # -- public ------------------------------------------------------------

    def last_signals(self) -> tuple[StrategySnapshot, ...]:
        return tuple(self._snapshots.values())

    def evaluate_signals(self, conn: sqlite3.Connection) -> CycleResult:
        """Refresh signals without trading. Safe on a paused bot."""
        return self.run_cycle(conn, trade=False)

    def run_cycle(
        self, conn: sqlite3.Connection, *, trade: bool = True
    ) -> CycleResult:
        if not self._lock.acquire(blocking=False):
            return CycleResult(
                executed=0,
                blocked="busy",
                messages=("A cycle is already in progress.",),
                snapshots=self.last_signals(),
            )
        try:
            return self._cycle(conn, trade=trade)
        finally:
            self._lock.release()

    # -- internals ---------------------------------------------------------

    def _cycle(self, conn: sqlite3.Connection, *, trade: bool) -> CycleResult:
        config = risk.load_config(conn)
        mode = config.bot_mode
        messages: list[str] = []
        snapshots: list[StrategySnapshot] = []

        if mode == "backtest":
            return CycleResult(
                executed=0,
                blocked="backtest",
                messages=("Backtest mode does not trade. Run a simulation instead.",),
                snapshots=self.last_signals(),
            )

        block, block_reason = risk.gate_status(conn, mode)
        if block is not None and trade:
            messages.append(block_reason)

        analyses = self._load_analyses(conn, messages)
        feeds = self._load_feeds(analyses, messages)
        prices = self._collect_prices(conn, mode, feeds)

        executed = 0
        for row, strategy, params in analyses:
            symbol = str(row["symbol"])
            timeframe = str(row["timeframe"])
            feed = feeds.get((symbol, timeframe))
            if feed is None:
                continue

            signal = self._analyze(conn, strategy, params, feed, mode, row, symbol, messages)
            if signal is None:
                continue

            snapshot = StrategySnapshot(
                strategy_id=int(row["id"]),
                name=str(row["name"]),
                display_name=str(row["display_name"]),
                symbol=symbol,
                timeframe=timeframe,
                action=signal.action,
                reason=signal.reason,
                metadata=signal.metadata,
                last_price=feed.last_price,
                source=feed.source,
                evaluated_at=datetime.now(UTC).isoformat(),
            )
            self._snapshots[int(row["id"])] = snapshot
            snapshots.append(snapshot)

            if not trade or block is not None or signal.action == "hold":
                continue

            executed += self._maybe_execute(
                conn, row, signal, feed, prices, mode, messages
            )

        if not messages and trade:
            messages.append("Cycle evaluated all strategies: nothing to do.")
        return CycleResult(
            executed=executed,
            blocked=block,
            messages=tuple(messages),
            snapshots=tuple(snapshots),
        )

    def _load_analyses(
        self, conn: sqlite3.Connection, messages: list[str]
    ) -> list[tuple[sqlite3.Row, object, dict[str, float]]]:
        """Validate every strategy row, skipping (never failing on) bad ones."""
        rows = conn.execute("SELECT * FROM strategies ORDER BY id").fetchall()
        analyses: list[tuple[sqlite3.Row, object, dict[str, float]]] = []

        for row in rows:
            try:
                params = validate_strategy_params(
                    str(row["strategy_type"]), json.loads(row["params_json"])
                )
                strategy = get_strategy(str(row["strategy_type"]))
            except Exception as exc:  # noqa: BLE001 - isolate one bad row
                log_event(
                    conn,
                    "WARN",
                    "engine",
                    f"Skipping strategy {row['name']}: {exc}",
                )
                messages.append(f"{row['name']}: skipped ({exc})")
                continue
            analyses.append((row, strategy, params))

        return analyses

    def _load_feeds(
        self,
        analyses: list[tuple[sqlite3.Row, object, dict[str, float]]],
        messages: list[str],
    ) -> dict[tuple[str, str], MarketFeedResult]:
        """Fetch one feed per (symbol, timeframe), sized to the largest need."""
        required: dict[tuple[str, str], int] = {}
        for row, strategy, params in analyses:
            key = (str(row["symbol"]), str(row["timeframe"]))
            need = strategy.required_candles(params)  # type: ignore[attr-defined]
            required[key] = max(required.get(key, 0), need)

        feeds: dict[tuple[str, str], MarketFeedResult] = {}
        for (symbol, timeframe), need in required.items():
            try:
                feeds[(symbol, timeframe)] = self._feed(
                    symbol, timeframe, max(need, MIN_HISTORY)
                )
            except Exception as exc:  # noqa: BLE001 - one bad symbol must not stop the rest
                messages.append(f"{symbol}: price feed failed ({exc})")
        return feeds

    def _collect_prices(
        self,
        conn: sqlite3.Connection,
        mode: str,
        feeds: Mapping[tuple[str, str], MarketFeedResult],
    ) -> dict[str, float]:
        """Prices for everything the portfolio holds, plus everything analysed."""
        prices: dict[str, float] = {
            symbol: feed.last_price for (symbol, _), feed in feeds.items()
        }

        held = conn.execute(
            """
            SELECT asset FROM balances
            WHERE mode = ? AND asset != 'USD' AND free + locked > 0
            """,
            (mode,),
        ).fetchall()

        for row in held:
            symbol = f"{row['asset']}-USD"
            if symbol in prices:
                continue
            price = self._safe_price(symbol)
            if price is not None:
                prices[symbol] = price

        return prices

    def _safe_price(self, symbol: str) -> float | None:
        """Best-effort price for a held asset.

        Returning ``None`` rather than raising keeps one unreachable symbol from
        aborting the cycle; the risk manager reports missing prices itself.
        """
        try:
            return self._feed(symbol, PRICING_TIMEFRAME, MIN_HISTORY).last_price
        except Exception:  # noqa: BLE001 - a pricing gap is reported downstream
            return None

    def _analyze(
        self,
        conn: sqlite3.Connection,
        strategy: object,
        params: dict[str, float],
        feed: MarketFeedResult,
        mode: str,
        row: sqlite3.Row,
        symbol: str,
        messages: list[str],
    ) -> Signal | None:
        position = self._position(conn, mode, symbol, feed.last_price)
        try:
            return strategy.analyze(  # type: ignore[attr-defined]
                feed.candles, params, position
            )
        except Exception as exc:  # noqa: BLE001 - isolate one bad strategy
            log_event(
                conn,
                "WARN",
                "engine",
                f"Strategy {row['name']} failed on {symbol}: {exc}",
            )
            messages.append(f"{row['name']}: evaluation failed ({exc})")
            return None

    def _position(
        self,
        conn: sqlite3.Connection,
        mode: str,
        symbol: str,
        last_price: float,
    ) -> PositionContext | None:
        base_asset = symbol.split("-")[0]
        row = conn.execute(
            "SELECT free FROM balances WHERE mode = ? AND asset = ?",
            (mode, base_asset),
        ).fetchone()
        qty = float(row["free"]) if row else 0.0
        if qty <= 0:
            return None

        cost = conn.execute(
            "SELECT avg_cost FROM position_costs WHERE mode = ? AND asset = ?",
            (mode, base_asset),
        ).fetchone()
        entry_price = float(cost["avg_cost"]) if cost else last_price
        return PositionContext(entry_price=entry_price or last_price, qty=qty)

    def _maybe_execute(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        signal: Signal,
        feed: MarketFeedResult,
        prices: Mapping[str, float],
        mode: str,
        messages: list[str],
    ) -> int:
        symbol = str(row["symbol"])
        is_protective_exit = bool(signal.metadata.get("exit"))

        # F13: a disabled strategy still gets to close its own position.
        if int(row["is_enabled"]) != 1 and not is_protective_exit:
            return 0

        # F17: fabricated prices must never drive an order.
        if not feed.tradable:
            log_event(
                conn,
                "WARN",
                "engine",
                f"Not trading {symbol}: price feed is {feed.source}, not real market data.",
            )
            messages.append(
                f"{symbol}: skipped because the price feed is the offline fallback."
            )
            return 0

        if mode == "live":
            messages.append("Live trading is not implemented; the order was skipped.")
            return 0

        decision = risk.evaluate_order(
            conn,
            mode=mode,
            symbol=symbol,
            side=signal.action,
            price=feed.last_price,
            prices=prices,
        )
        if not decision.approved:
            log_event(
                conn,
                "WARN",
                "risk_manager",
                f"{row['display_name']} ({symbol}): {decision.reason}",
            )
            messages.append(f"{symbol}: {decision.reason}")
            return 0

        try:
            result = self._paper.execute(
                conn,
                OrderRequest(
                    mode=mode,
                    strategy_id=int(row["id"]),
                    symbol=symbol,
                    side=signal.action,
                    qty=decision.qty,
                    price=feed.last_price,
                    reason=signal.reason,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - execution failure must not kill the cycle
            log_event(
                conn, "ERROR", "engine", f"Order failed for {symbol}: {exc}"
            )
            messages.append(f"{symbol}: order failed ({exc})")
            return 0

        messages.append(result.message)
        return 1 if result.filled else 0


#: Default instance for the API layer to reuse.
default_engine = TradingEngine()