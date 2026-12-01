"""Phase 0 acceptance tests: schema, migrations, seeding, constraints.

The tests named ``test_*f1*`` and ``test_*f3*`` are regression guards for
defects that existed in the TypeScript build. If one of them fails, a
money-losing bug has been reintroduced -- do not relax the assertion.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime

import pytest

from service.bot.core import db
from service.bot.core.models import validate_strategy_params

TABLES = {
    "bot_config",
    "strategies",
    "balances",
    "orders",
    "daily_metrics",
    "system_logs",
}


@pytest.fixture()
def conn(tmp_path):
    connection = db.open_database(tmp_path / "bot.db")
    yield connection
    connection.close()


# --------------------------------------------------------------------------
# Connection and schema
# --------------------------------------------------------------------------


def test_wal_is_enabled(conn):
    mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode.lower() == "wal"


def test_foreign_keys_and_busy_timeout(conn):
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000


def test_all_tables_created(conn):
    found = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if not row[0].startswith("sqlite_")
    }
    assert TABLES <= found


def test_indexes_created(conn):
    found = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")
        if not row[0].startswith("sqlite_autoindex")
    }
    assert {
        "idx_orders_mode_created",
        "idx_logs_created",
        "idx_orders_strategy",
        "idx_orders_symbol_mode_id",
    } <= found


def test_schema_version_recorded(conn):
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


def test_migration_is_idempotent(conn):
    before = conn.execute("PRAGMA user_version").fetchone()[0]
    assert db.migrate(conn) == before
    # A second call must not attempt to re-create tables.
    assert db.migrate(conn) == before


def test_reopening_database_does_not_duplicate_data(tmp_path):
    path = tmp_path / "bot.db"
    first = db.open_database(path)
    counts_before = _counts(first)
    first.close()

    second = db.open_database(path)
    try:
        assert _counts(second) == counts_before
    finally:
        second.close()


def _counts(conn) -> dict[str, int]:
    return {
        table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        for table in TABLES
    }


# --------------------------------------------------------------------------
# Seeding
# --------------------------------------------------------------------------


def test_seeds_single_config_row(conn):
    rows = conn.execute("SELECT * FROM bot_config").fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == 1
    assert row["bot_mode"] == "paper"
    assert row["is_running"] == 0
    assert row["live_confirmed"] == 0
    # PLAN.md F26: README documented 5.0 while the Node build seeded 10.0.
    assert row["max_position_pct"] == 5.0


def test_seeds_paper_cash(conn):
    cash = conn.execute(
        "SELECT free FROM balances WHERE mode = 'paper' AND asset = 'USD'"
    ).fetchone()[0]
    assert cash == 10_000.0


def test_seed_f1_mean_reversion_uses_mean_reversion_impl(conn):
    """F1: the seeded mean-reversion row must resolve to its own implementation.

    In the TypeScript build a migration repaired this column before seeding
    ran, so this row was stored as 'trend_follow' and the strategy silently
    ran moving-average maths.
    """
    row = conn.execute(
        "SELECT strategy_type, params_json FROM strategies WHERE name = 'mean_reversion'"
    ).fetchone()
    assert row is not None, "mean_reversion strategy was not seeded"
    assert row["strategy_type"] == "mean_reversion"

    # Its parameters must validate as mean-reversion parameters. They cannot
    # validate as trend-following parameters, which is what made the bug
    # invisible in the UI but fatal in the engine.
    params = json.loads(row["params_json"])
    validated = validate_strategy_params("mean_reversion", params)
    for key, value in params.items():
        assert validated[key] == value
    with pytest.raises(ValueError):
        validate_strategy_params("trend_follow", params)


def test_seed_f1_trend_follow_type_correct(conn):
    row = conn.execute(
        "SELECT strategy_type FROM strategies WHERE name = 'trend_follow'"
    ).fetchone()
    assert row["strategy_type"] == "trend_follow"


def test_seeded_params_are_valid(conn):
    for row in conn.execute("SELECT strategy_type, params_json FROM strategies"):
        params = json.loads(row["params_json"])
        # Validation may add defaults (e.g. protective exits) but must never
        # alter or drop a seeded value.
        validated = validate_strategy_params(row["strategy_type"], params)
        for key, value in params.items():
            assert validated[key] == value


def test_seed_is_idempotent(conn):
    before = _counts(conn)
    db.seed(conn)
    db.seed(conn)
    assert _counts(conn) == before


def test_seed_logs_initialisation_once(conn):
    count = conn.execute("SELECT COUNT(*) FROM system_logs").fetchone()[0]
    assert count == 1


# --------------------------------------------------------------------------
# Constraints that encode safety rules
# --------------------------------------------------------------------------


def test_strategy_type_has_no_default(conn):
    """F1: an INSERT that omits strategy_type must fail, not guess."""
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO strategies (name, display_name, symbol, timeframe, params_json)
            VALUES ('forgot_type', 'Forgot Type', 'BTC-USD', '1h', '{}')
            """
        )


def test_unknown_strategy_type_rejected(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO strategies (name, strategy_type, display_name, symbol, timeframe, params_json)
            VALUES ('bogus', 'not_a_strategy', 'Bogus', 'BTC-USD', '1h', '{}')
            """
        )


def test_f3_daily_metrics_rejects_zero_starting_equity(conn):
    """F3: a zero baseline silently disables the daily loss limit."""
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO daily_metrics (trade_date, mode, starting_equity, equity_mark)
            VALUES ('2026-12-01', 'live', 0.0, 0.0)
            """
        )


def test_f3_daily_metrics_rejects_negative_starting_equity(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO daily_metrics (trade_date, mode, starting_equity, equity_mark)
            VALUES ('2026-12-01', 'live', -5.0, 0.0)
            """
        )


def test_daily_metrics_accepts_valid_baseline(conn):
    conn.execute(
        """
        INSERT INTO daily_metrics (trade_date, mode, starting_equity, equity_mark)
        VALUES ('2026-12-01', 'paper', 10_000.0, 10_000.0)
        """
    )
    row = conn.execute("SELECT * FROM daily_metrics").fetchone()
    assert row["starting_equity"] == 10_000.0
    assert row["equity_mark"] == 10_000.0


def test_balances_cannot_go_negative(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "UPDATE balances SET free = -1.0 WHERE mode = 'paper' AND asset = 'USD'"
        )


def test_rejected_order_may_have_zero_qty(conn):
    """F21: rejections must be recordable even when no size was computed."""
    strategy_id = conn.execute("SELECT id FROM strategies LIMIT 1").fetchone()[0]
    conn.execute(
        """
        INSERT INTO orders (mode, strategy_id, symbol, side, qty, price, status, reason)
        VALUES ('paper', ?, 'BTC-USD', 'sell', 0.0, 0.0, 'rejected', 'no position held')
        """,
        (strategy_id,),
    )
    assert conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1


def test_filled_order_requires_positive_size(conn):
    strategy_id = conn.execute("SELECT id FROM strategies LIMIT 1").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO orders (mode, strategy_id, symbol, side, qty, price, status)
            VALUES ('paper', ?, 'BTC-USD', 'buy', 0.0, 0.0, 'filled')
            """,
            (strategy_id,),
        )


def test_orders_require_existing_strategy(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """
            INSERT INTO orders (mode, strategy_id, symbol, side, qty, price, status)
            VALUES ('paper', 9999, 'BTC-USD', 'buy', 1.0, 100.0, 'filled')
            """
        )


def test_config_is_single_row(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO bot_config (id) VALUES (2)")


# --------------------------------------------------------------------------
# Trading day boundary
# --------------------------------------------------------------------------


def test_trade_day_key_follows_local_zone_not_utc():
    # 23:30 UTC on 1 Dec is already 00:30 on 2 Dec in Lagos (UTC+1).
    moment = datetime(2026, 12, 1, 23, 30, tzinfo=UTC)
    assert db.trade_day_key(moment, tz="UTC") == "2026-12-01"
    assert db.trade_day_key(moment, tz="Africa/Lagos") == "2026-12-02"


def test_trade_day_key_rejects_naive_time_with_zone():
    with pytest.raises(ValueError):
        db.trade_day_key(datetime(2026, 12, 1, 12, 0), tz="Africa/Lagos")


def test_trade_day_key_returns_iso_date():
    key = db.trade_day_key()
    assert len(key) == 10 and key[4] == "-" and key[7] == "-"


# --------------------------------------------------------------------------
# Path handling
# --------------------------------------------------------------------------


def test_db_path_is_module_relative_not_cwd(tmp_path, monkeypatch):
    monkeypatch.delenv("KESTREL_DB_PATH", raising=False)
    monkeypatch.chdir(tmp_path)
    # Must not resolve to <tmp_path>/bot.db just because the CWD changed.
    assert db.default_db_path().parent != tmp_path


def test_db_path_env_override(tmp_path, monkeypatch):
    target = tmp_path / "custom" / "alt.db"
    monkeypatch.setenv("KESTREL_DB_PATH", str(target))
    assert db.default_db_path() == target.resolve()


# --------------------------------------------------------------------------
# Row mapping
# --------------------------------------------------------------------------


def test_row_dataclasses_map_from_query(conn):
    from service.bot.core.models import BotConfigRow, StrategyRow

    config = BotConfigRow.from_row(
        conn.execute("SELECT * FROM bot_config WHERE id = 1").fetchone()
    )
    assert config.bot_mode == "paper"
    assert config.max_position_pct == 5.0

    strategy = StrategyRow.from_row(
        conn.execute("SELECT * FROM strategies WHERE name = 'mean_reversion'").fetchone()
    )
    assert strategy.strategy_type == "mean_reversion"
    assert strategy.is_custom == 0