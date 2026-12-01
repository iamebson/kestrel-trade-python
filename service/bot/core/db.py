"""SQLite persistence for Kestrel Trade.

Design notes that must survive future edits:

* The trading loop and the web API are separate processes sharing this one file
  through WAL, so every write path has to be safe to run concurrently. Busy
  timeouts and explicit transactions are not optional here.
* ``strategies.strategy_type`` deliberately has **no default**. An INSERT that
  forgets it must fail loudly rather than silently store a wrong strategy type.
  That is exactly the bug recorded as F1 in PLAN.md: the TypeScript build
  repaired that column *before* the seed inserted its rows, so the
  mean-reversion strategy ended up running trend-following maths.
* ``daily_metrics.starting_equity`` is required to be positive. A stored zero
  makes the daily loss limit unreachable, which silently disables the single
  most important safety check in the bot (PLAN.md F3).
* The database path is resolved relative to this module, not the current
  working directory. A CWD-relative path means launching from a different
  folder silently creates a second, empty database.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from service.bot.core.models import validate_strategy_params

# --------------------------------------------------------------------------
# Location and connection
# --------------------------------------------------------------------------

DEFAULT_DB_FILENAME = "bot.db"

# service/bot/core/db.py -> core -> bot -> service -> project root
_PROJECT_ROOT = Path(__file__).resolve().parents[3]

#: Schema revision written to ``PRAGMA user_version``.
SCHEMA_VERSION = 2


def default_db_path() -> Path:
    """Return the database path, honouring ``KESTREL_DB_PATH`` if set."""
    override = os.environ.get("KESTREL_DB_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return _PROJECT_ROOT / DEFAULT_DB_FILENAME


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open a configured connection. Does not migrate or seed."""
    path = Path(db_path) if db_path is not None else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    # isolation_level=None puts SQLite in autocommit mode so that every
    # transaction boundary is one we wrote ourselves, visible in the code.
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.row_factory = sqlite3.Row
    _apply_pragmas(conn)
    return conn


def _apply_pragmas(conn: sqlite3.Connection) -> None:
    # Order matters: busy_timeout and foreign_keys are per-connection settings
    # and must be established before any statement runs.
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA foreign_keys = ON")

    mode = conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]
    if str(mode).lower() != "wal":
        # Refusing here is deliberate. Running without WAL would let the API
        # and the engine block each other, and the failure would surface later
        # as unexplained "database is locked" errors.
        raise RuntimeError(
            f"Could not enable WAL journaling on {conn.execute('PRAGMA database_list').fetchone()[2]!r}; "
            f"SQLite reported {mode!r}. This usually means the database lives on a "
            "filesystem that cannot support WAL."
        )

    # NORMAL is the recommended pairing with WAL: durable across application
    # crashes, without paying for an fsync on every single commit.
    conn.execute("PRAGMA synchronous = NORMAL")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Run a write transaction atomically, rolling back on any exception."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


# --------------------------------------------------------------------------
# Migrations
# --------------------------------------------------------------------------
#
# Each entry is (version, statements). Versions are applied in order and the
# version marker is written inside the same transaction as the change, so a
# failure leaves neither a half-applied schema nor a recorded version.

_MIGRATION_V1: tuple[str, ...] = (
    """
    CREATE TABLE bot_config (
        id                    INTEGER PRIMARY KEY CHECK (id = 1),
        bot_mode              TEXT    NOT NULL DEFAULT 'paper'
                                      CHECK (bot_mode IN ('backtest', 'paper', 'live')),
        is_running            INTEGER NOT NULL DEFAULT 0 CHECK (is_running IN (0, 1)),
        live_confirmed        INTEGER NOT NULL DEFAULT 0 CHECK (live_confirmed IN (0, 1)),
        max_position_pct      REAL    NOT NULL DEFAULT 5.0
                                      CHECK (max_position_pct > 0 AND max_position_pct <= 100),
        max_open_positions    INTEGER NOT NULL DEFAULT 3
                                      CHECK (max_open_positions >= 1 AND max_open_positions <= 100),
        max_daily_drawdown_pct REAL   NOT NULL DEFAULT 3.0
                                      CHECK (max_daily_drawdown_pct > 0 AND max_daily_drawdown_pct <= 100),
        day_start_tz          TEXT    NOT NULL DEFAULT 'local',
        updated_at            TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # strategy_type: NOT NULL, no default, constrained to known implementations.
    # Adding a strategy type is a migration, which is the point.
    """
    CREATE TABLE strategies (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        name          TEXT    NOT NULL UNIQUE,
        strategy_type TEXT    NOT NULL
                              CHECK (strategy_type IN ('trend_follow', 'mean_reversion', 'custom_rule')),
        display_name  TEXT    NOT NULL,
        symbol        TEXT    NOT NULL CHECK (symbol IN ('BTC-USD', 'ETH-USD', 'SOL-USD')),
        timeframe     TEXT    NOT NULL CHECK (timeframe IN ('5m', '15m', '1h', '4h', '1d')),
        is_enabled    INTEGER NOT NULL DEFAULT 0 CHECK (is_enabled IN (0, 1)),
        is_custom     INTEGER NOT NULL DEFAULT 0 CHECK (is_custom IN (0, 1)),
        params_json   TEXT    NOT NULL,
        updated_at    TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    # Balances may never go negative. The TypeScript schema allowed it, so a
    # bug in the sell path could quietly produce a negative holding.
    """
    CREATE TABLE balances (
        mode       TEXT    NOT NULL CHECK (mode IN ('paper', 'live')),
        asset      TEXT    NOT NULL,
        free       REAL    NOT NULL DEFAULT 0.0 CHECK (free >= 0),
        locked     REAL    NOT NULL DEFAULT 0.0 CHECK (locked >= 0),
        updated_at TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (mode, asset)
    )
    """,
    # A rejected order is allowed to carry a zero quantity (we still want it in
    # the audit trail, see PLAN.md F21); anything else must be a real size.
    """
    CREATE TABLE orders (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        mode              TEXT    NOT NULL CHECK (mode IN ('backtest', 'paper', 'live')),
        strategy_id       INTEGER NOT NULL,
        exchange_order_id TEXT,
        symbol            TEXT    NOT NULL,
        side              TEXT    NOT NULL CHECK (side IN ('buy', 'sell')),
        qty               REAL    NOT NULL CHECK (qty >= 0),
        price             REAL    NOT NULL CHECK (price >= 0),
        fee               REAL    NOT NULL DEFAULT 0.0 CHECK (fee >= 0),
        status            TEXT    NOT NULL
                                  CHECK (status IN ('open', 'filled', 'canceled', 'rejected')),
        pnl               REAL,
        reason            TEXT,
        created_at        TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK (status = 'rejected' OR (qty > 0 AND price > 0)),
        FOREIGN KEY (strategy_id) REFERENCES strategies(id)
    )
    """,
    # starting_equity > 0 is a safety constraint, not a formality: see F3.
    # equity_mark carries the latest mark-to-market valuation so the daily loss
    # limit can be judged on real worth rather than realised cash alone (F2).
    """
    CREATE TABLE daily_metrics (
        trade_date            TEXT    NOT NULL,
        mode                  TEXT    NOT NULL CHECK (mode IN ('paper', 'live')),
        starting_equity       REAL    NOT NULL CHECK (starting_equity > 0),
        equity_mark           REAL    NOT NULL CHECK (equity_mark >= 0),
        realized_pnl          REAL    NOT NULL DEFAULT 0.0,
        kill_switch_triggered INTEGER NOT NULL DEFAULT 0
                                      CHECK (kill_switch_triggered IN (0, 1)),
        PRIMARY KEY (trade_date, mode)
    )
    """,
    """
    CREATE TABLE system_logs (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        level      TEXT NOT NULL CHECK (level IN ('INFO', 'WARN', 'ERROR')),
        source     TEXT NOT NULL,
        message    TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    "CREATE INDEX idx_orders_mode_created ON orders(mode, created_at DESC)",
    "CREATE INDEX idx_logs_created ON system_logs(created_at DESC)",
    # Added beyond the original schema: the engine looks up the most recent
    # filled buy per symbol on every cycle, and cost basis is per (symbol, mode).
    "CREATE INDEX idx_orders_strategy ON orders(strategy_id)",
    "CREATE INDEX idx_orders_symbol_mode_id ON orders(symbol, mode, id DESC)",
)

_MIGRATION_V2: tuple[str, ...] = (
    # Average cost per unit held, so realised profit is computed against what
    # the position actually cost (PLAN.md F16). Quantity deliberately lives in
    # `balances` only, so the two cannot disagree.
    """
    CREATE TABLE position_costs (
        mode       TEXT NOT NULL CHECK (mode IN ('paper', 'live')),
        asset      TEXT NOT NULL,
        avg_cost   REAL NOT NULL CHECK (avg_cost >= 0),
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY (mode, asset)
    )
    """,
    # Backtests keep their own history instead of overwriting the orders table,
    # and are never mixed in with real trade records (PLAN.md F24).
    """
    CREATE TABLE backtest_runs (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        strategy_id         INTEGER NOT NULL,
        symbol              TEXT    NOT NULL,
        timeframe           TEXT    NOT NULL,
        candle_count        INTEGER NOT NULL CHECK (candle_count > 0),
        initial_capital     REAL    NOT NULL CHECK (initial_capital > 0),
        final_equity        REAL    NOT NULL,
        total_return_pct    REAL    NOT NULL,
        max_run_drawdown_pct REAL   NOT NULL CHECK (max_run_drawdown_pct >= 0),
        win_rate_pct        REAL    NOT NULL CHECK (win_rate_pct >= 0 AND win_rate_pct <= 100),
        closed_trades       INTEGER NOT NULL CHECK (closed_trades >= 0),
        max_position_pct    REAL    NOT NULL CHECK (max_position_pct > 0),
        slippage_bps        REAL    NOT NULL CHECK (slippage_bps >= 0),
        source              TEXT    NOT NULL CHECK (source IN ('coinbase', 'synthetic_feed')),
        trades_json         TEXT    NOT NULL,
        created_at          TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (strategy_id) REFERENCES strategies(id)
    )
    """,
    "CREATE INDEX idx_backtest_runs_strategy ON backtest_runs(strategy_id, id DESC)",
)

_MIGRATIONS = ((1, _MIGRATION_V1), (2, _MIGRATION_V2))


def migrate(conn: sqlite3.Connection) -> int:
    """Apply outstanding migrations. Returns the resulting schema version."""
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])

    for version, statements in _MIGRATIONS:
        if version <= current:
            continue
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in statements:
                conn.execute(statement)
            # Interpolated, not parameterised: SQLite does not accept bound
            # parameters in PRAGMA. The value is an int from our own tuple.
            conn.execute(f"PRAGMA user_version = {int(version)}")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        current = version

    return current


# --------------------------------------------------------------------------
# Seed data
# --------------------------------------------------------------------------
#
# Every seeded strategy states its own strategy_type. This is the F1 fix: it
# removes any dependence on column defaults or on migration ordering.

_SEED_STRATEGIES: tuple[dict[str, object], ...] = (
    {
        "name": "trend_follow",
        "strategy_type": "trend_follow",
        "display_name": "Trend Following (Moving Average Crossover)",
        "symbol": "BTC-USD",
        "timeframe": "1h",
        "is_enabled": 1,
        "params": {
            "fast_period": 9,
            "slow_period": 21,
            "stop_loss_pct": 2.5,
            "take_profit_pct": 5.0,
        },
    },
    {
        "name": "mean_reversion",
        "strategy_type": "mean_reversion",
        "display_name": "Mean Reversion (Bollinger + RSI)",
        "symbol": "ETH-USD",
        "timeframe": "15m",
        "is_enabled": 1,
        "params": {
            "lookback_period": 20,
            "std_dev": 2.0,
            "rsi_period": 14,
            "rsi_oversold": 32,
            "rsi_overbought": 68,
        },
    },
)

_SEED_PAPER_BALANCES: tuple[tuple[str, float], ...] = (
    ("USD", 10_000.0),
    ("BTC", 0.0),
    ("ETH", 0.0),
    ("SOL", 0.0),
)

_SEED_LOG = (
    "INFO",
    "system",
    "Database initialised in WAL mode with paper trading defaults ($10,000.00 starting cash).",
)


def seed(conn: sqlite3.Connection) -> None:
    """Insert defaults if absent. Safe to call repeatedly.

    Uses per-row existence checks rather than "is the table empty?", so a run
    interrupted part-way through seeding can still be completed on the next
    start instead of leaving a permanently half-seeded database.
    """
    with transaction(conn):
        conn.execute(
            """
            INSERT OR IGNORE INTO bot_config (
                id, bot_mode, is_running, live_confirmed,
                max_position_pct, max_open_positions, max_daily_drawdown_pct
            ) VALUES (1, 'paper', 0, 0, 5.0, 3, 3.0)
            """
        )

        for strategy in _SEED_STRATEGIES:
            # Validate the seed through the same schema the API uses, so bad
            # defaults fail at startup instead of at the first trade.
            params = validate_strategy_params(
                str(strategy["strategy_type"]), strategy["params"]  # type: ignore[arg-type]
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO strategies (
                    name, strategy_type, display_name, symbol, timeframe,
                    is_enabled, is_custom, params_json
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    strategy["name"],
                    strategy["strategy_type"],
                    strategy["display_name"],
                    strategy["symbol"],
                    strategy["timeframe"],
                    strategy["is_enabled"],
                    json.dumps(params, sort_keys=True),
                ),
            )

        for asset, free in _SEED_PAPER_BALANCES:
            conn.execute(
                "INSERT OR IGNORE INTO balances (mode, asset, free, locked) "
                "VALUES ('paper', ?, ?, 0.0)",
                (asset, free),
            )

        log_count = int(conn.execute("SELECT COUNT(*) FROM system_logs").fetchone()[0])
        if log_count == 0:
            conn.execute(
                "INSERT INTO system_logs (level, source, message) VALUES (?, ?, ?)",
                _SEED_LOG,
            )


# --------------------------------------------------------------------------
# Convenience
# --------------------------------------------------------------------------


def open_database(db_path: str | Path | None = None) -> sqlite3.Connection:
    """Open, migrate and seed a database. This is the normal entry point."""
    conn = connect(db_path)
    migrate(conn)
    seed(conn)
    return conn


def trade_day_key(now: datetime | None = None, tz: str | None = None) -> str:
    """Return the ISO date that the trading day is keyed on.

    ``tz`` may be any IANA zone name (``"Africa/Lagos"``). ``None`` or
    ``"local"`` means the host's local zone, which is what a single-machine,
    one-operator deployment wants: the day should roll over when the operator's
    clock does, not at UTC midnight (PLAN.md F18).
    """
    zone = ZoneInfo(tz) if tz and tz != "local" else None

    if now is None:
        return (datetime.now(zone) if zone else datetime.now()).date().isoformat()

    if now.tzinfo is None:
        if zone is not None:
            # Converting a naive datetime would guess the host's zone, which is
            # exactly the ambiguity a caller passing tz is trying to avoid.
            raise ValueError("now must be timezone-aware when tz is given")
        return now.date().isoformat()

    return (now.astimezone(zone) if zone else now.astimezone()).date().isoformat()