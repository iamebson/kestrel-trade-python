"""HTTP API tests.

These assert the contract the React UI depends on (`src/types/bot.ts`), plus the
security posture: no cross-origin writes, live mode fail-closed, loopback-only
intent. The feed and engine are injected so no test touches the network.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from service.bot.core import db
from service.bot.data.market_feed import Candle, MarketFeedResult
from service.bot.engine import TradingEngine

BTC = "BTC-USD"
STEP = 3_600_000


def make_candles(count: int = 160) -> list[Candle]:
    return [
        Candle(
            timestamp=1_700_000_000_000 + i * STEP,
            open=100.0 + i * 0.1,
            high=101.0 + i * 0.1,
            low=99.0 + i * 0.1,
            close=100.0 + i * 0.1,
            volume=10.0,
        )
        for i in range(count)
    ]


def fake_feed(source: str = "coinbase"):
    candles = make_candles()

    def feed(symbol: str, timeframe: str, limit: int) -> MarketFeedResult:
        sliced = candles[-limit:] if len(candles) > limit else candles
        return MarketFeedResult(symbol, timeframe, tuple(sliced), source, sliced[-1].close)

    return feed


@pytest.fixture()
def app_and_path(tmp_path):
    path = tmp_path / "bot.db"
    feed = fake_feed()
    app = create_app(
        db_path=path,
        engine=TradingEngine(feed=feed),
        feed=feed,
        # Point at a directory that does not exist so these tests never depend
        # on whether the UI happens to be built in the working tree.
        ui_dist=tmp_path / "unbuilt-ui",
    )
    return app, path


@pytest.fixture()
def client(app_and_path):
    app, _ = app_and_path
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def conn(app_and_path):
    path = app_and_path[1]
    connection = db.connect(path)
    yield connection
    connection.close()


def set_config(conn, **fields) -> None:
    assignments = ", ".join(f"{key} = ?" for key in fields)
    conn.execute(
        f"UPDATE bot_config SET {assignments} WHERE id = 1",
        tuple(fields.values()),
    )
    conn.commit()


# --------------------------------------------------------------------------
# Health and dashboard contract
# --------------------------------------------------------------------------


def test_health(client):
    payload = client.get("/api/health").json()
    assert payload["ok"] is True
    assert payload["database"] == "ok"


def test_dashboard_has_every_key_the_ui_reads(client):
    payload = client.get("/api/dashboard").json()

    assert set(payload) == {
        "config",
        "strategies",
        "balances",
        "latestPrices",
        "feedSource",
        "totalEquity",
        "dailyMetrics",
        "orders",
        "logs",
        "signals",
        "envStatus",
    }


def test_dashboard_config_flags_are_booleans(client):
    config = client.get("/api/dashboard").json()["config"]
    assert isinstance(config["is_running"], bool)
    assert isinstance(config["live_confirmed"], bool)
    assert config["bot_mode"] == "paper"


def test_strategies_carry_params_and_ui_fields(client):
    strategies = client.get("/api/dashboard").json()["strategies"]
    assert strategies

    for item in strategies:
        assert item["is_enabled"] in (True, False)
        assert isinstance(item["params"], dict)
        assert isinstance(item["paramFields"], list)
        assert item["summary"]
        assert item["strategy_type"] in {"trend_follow", "mean_reversion", "custom_rule"}


def test_mean_reversion_row_resolves_to_its_own_implementation(client):
    """The F1 regression, observed through the API this time."""
    strategies = client.get("/api/dashboard").json()["strategies"]
    mean_reversion = next(s for s in strategies if s["name"] == "mean_reversion")
    assert mean_reversion["strategy_type"] == "mean_reversion"
    assert "lookback_period" in mean_reversion["params"]


def test_balances_carry_unit_price_and_value(client):
    balances = client.get("/api/dashboard").json()["balances"]
    assert balances

    for item in balances:
        assert "unitPrice" in item
        assert "usdValue" in item
        assert item["usdValue"] == pytest.approx(
            (item["free"] + item["locked"]) * item["unitPrice"], abs=0.01
        )


def test_signals_are_nested_as_the_ui_expects(client):
    signals = client.get("/api/dashboard").json()["signals"]
    assert signals, "the dashboard should evaluate signals on first load"

    snapshot = signals[0]
    assert set(snapshot) == {
        "strategyId",
        "name",
        "displayName",
        "symbol",
        "timeframe",
        "signal",
        "lastPrice",
        "source",
        "evaluatedAt",
    }
    assert snapshot["signal"]["action"] in {"buy", "sell", "hold"}
    assert isinstance(snapshot["signal"]["reason"], str)


def test_dashboard_reports_feed_source(client):
    payload = client.get("/api/dashboard").json()
    assert payload["feedSource"] == "coinbase"
    assert isinstance(payload["totalEquity"], (int, float))


def test_env_status_keys(client):
    status = client.get("/api/dashboard").json()["envStatus"]
    assert set(status) == {"exchangeKeysConfigured", "liveSecretRequired"}


def test_order_and_log_filters_work(client):
    assert client.get("/api/dashboard", params={"orderMode": "paper"}).status_code == 200
    assert client.get("/api/dashboard", params={"logLevel": "INFO"}).status_code == 200


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


def test_config_update_is_applied(client, conn):
    response = client.patch("/api/config", json={"max_position_pct": 7.5})
    assert response.status_code == 200
    assert response.json()["config"]["max_position_pct"] == 7.5

    set_config(conn, bot_mode="paper", is_running=1)
    response = client.patch("/api/config", json={"is_running": False})
    assert response.json()["config"]["is_running"] is False


def test_config_rejects_out_of_range_values_with_an_error_key(client):
    response = client.patch("/api/config", json={"max_position_pct": 500})
    assert response.status_code == 400
    assert "error" in response.json()


def test_cannot_switch_to_live_without_confirmation(client):
    response = client.patch("/api/config", json={"bot_mode": "live"})
    assert response.status_code == 400
    assert "Live" in response.json()["error"] or "live" in response.json()["error"]


def test_backtest_mode_never_looks_running(client, conn):
    client.patch("/api/config", json={"bot_mode": "backtest", "is_running": True})
    assert client.get("/api/dashboard").json()["config"]["is_running"] is False


# --------------------------------------------------------------------------
# Live mode (fail closed)
# --------------------------------------------------------------------------


def test_live_confirmation_fails_closed_without_a_secret(client, monkeypatch):
    monkeypatch.delenv("LIVE_MODE_SECRET", raising=False)
    response = client.post(
        "/api/live/confirm",
        json={"confirm_no_withdrawals": True, "confirm_risk_limits": True},
    )
    assert response.status_code == 400
    assert "LIVE_MODE_SECRET" in response.json()["error"]


def test_live_confirmation_requires_the_right_secret(client, monkeypatch):
    monkeypatch.setenv("LIVE_MODE_SECRET", "correct-horse")

    wrong = client.post(
        "/api/live/confirm",
        json={
            "confirm_no_withdrawals": True,
            "confirm_risk_limits": True,
            "secret": "wrong",
        },
    )
    assert wrong.status_code == 403

    right = client.post(
        "/api/live/confirm",
        json={
            "confirm_no_withdrawals": True,
            "confirm_risk_limits": True,
            "secret": "correct-horse",
        },
    )
    assert right.status_code == 200
    assert right.json()["live_confirmed"] is True


def test_live_confirmation_requires_both_acknowledgements(client, monkeypatch):
    monkeypatch.setenv("LIVE_MODE_SECRET", "s3cret")
    response = client.post(
        "/api/live/confirm",
        json={"confirm_no_withdrawals": True, "confirm_risk_limits": False},
    )
    assert response.status_code == 400


def test_revoke_live_clears_the_flag_and_pauses(client, conn):
    client.patch("/api/config", json={"max_position_pct": 6.0})
    set_config(conn, live_confirmed=1, bot_mode="live", is_running=1)

    assert client.post("/api/live/revoke").status_code == 200

    config = client.get("/api/dashboard").json()["config"]
    assert config["live_confirmed"] is False
    assert config["bot_mode"] == "paper"
    assert config["is_running"] is False


# --------------------------------------------------------------------------
# Strategies
# --------------------------------------------------------------------------


def test_create_strategy_defaults_to_disabled(client):
    response = client.post(
        "/api/strategies",
        json={
            "display_name": "My Test Strategy",
            "strategy_type": "trend_follow",
            "symbol": BTC,
            "timeframe": "1h",
            "params": {
                "fast_period": 9,
                "slow_period": 21,
                "stop_loss_pct": 2.5,
                "take_profit_pct": 5.0,
            },
        },
    )
    assert response.status_code == 201
    assert response.json()["strategy"]["is_enabled"] is False


def test_create_strategy_rejects_invalid_params(client):
    response = client.post(
        "/api/strategies",
        json={
            "display_name": "Bad Strategy",
            "strategy_type": "trend_follow",
            "symbol": BTC,
            "timeframe": "1h",
            "params": {"fast_period": 50, "slow_period": 5},
        },
    )
    assert response.status_code == 400
    assert "error" in response.json()


def test_create_strategy_rejects_unknown_symbol(client):
    response = client.post(
        "/api/strategies",
        json={
            "display_name": "Doge Bot",
            "strategy_type": "trend_follow",
            "symbol": "DOGE-USD",
            "timeframe": "1h",
            "params": {
                "fast_period": 9,
                "slow_period": 21,
                "stop_loss_pct": 2.5,
                "take_profit_pct": 5.0,
            },
        },
    )
    assert response.status_code == 400


def test_toggle_and_patch_strategy(client):
    enabled = client.patch("/api/strategies/1", json={"is_enabled": False})
    assert enabled.status_code == 200
    assert enabled.json()["strategy"]["is_enabled"] is False

    renamed = client.patch("/api/strategies/1", json={"display_name": "Renamed"})
    assert renamed.json()["strategy"]["display_name"] == "Renamed"


def test_builtin_strategy_cannot_be_deleted(client):
    response = client.delete("/api/strategies/1")
    assert response.status_code == 400
    assert "Built-in" in response.json()["error"]


def test_custom_strategy_can_be_deleted(client):
    created = client.post(
        "/api/strategies",
        json={
            "display_name": "Deletable",
            "strategy_type": "mean_reversion",
            "symbol": "ETH-USD",
            "timeframe": "15m",
            "params": {
                "lookback_period": 20,
                "std_dev": 2.0,
                "rsi_period": 14,
                "rsi_oversold": 32,
                "rsi_overbought": 68,
            },
        },
    )
    strategy_id = created.json()["strategy"]["id"]

    assert client.delete(f"/api/strategies/{strategy_id}").status_code == 200
    assert client.delete(f"/api/strategies/{strategy_id}").status_code == 404


# --------------------------------------------------------------------------
# Market data
# --------------------------------------------------------------------------


def test_candles_with_indicators(client):
    payload = client.get(
        "/api/candles", params={"symbol": BTC, "timeframe": "1h", "strategyId": 1}
    ).json()

    assert payload["candles"]
    assert payload["indicators"]
    assert len(payload["indicators"]) == len(payload["candles"])
    assert payload["source"] == "coinbase"


def test_candles_rejects_unknown_symbol(client):
    response = client.get("/api/candles", params={"symbol": "DOGE-USD"})
    assert response.status_code == 400


def test_candles_indicators_never_contain_null(client):
    """Regression guard for a UI crash.

    The chart tests indicator fields for absence (`!== undefined`). A JSON null
    passed that check and reached `null.toFixed(...)`, throwing
    "Cannot read properties of null (reading 'toFixed')" as soon as the cursor
    hovered a candle inside the warm-up window.
    """
    for strategy_id in (1, 2):
        payload = client.get(
            "/api/candles",
            params={"symbol": BTC, "timeframe": "1h", "strategyId": strategy_id},
        ).json()

        assert payload["indicators"], "expected indicators"
        for point in payload["indicators"]:
            for key, value in point.items():
                assert value is not None, f"null {key} in indicator payload: {point}"


# --------------------------------------------------------------------------
# Trading cycle and paper account
# --------------------------------------------------------------------------


def test_engine_tick_shape(client):
    payload = client.post("/api/engine/tick").json()
    assert set(payload) == {"executed", "blocked", "messages", "snapshots"}
    assert isinstance(payload["messages"], list)


def test_engine_tick_does_not_trade_while_paused(client, conn):
    set_config(conn, is_running=0)
    payload = client.post("/api/engine/tick").json()
    assert payload["executed"] == 0
    assert client.get("/api/dashboard").json()["orders"] == []


def test_paper_test_order_works_while_paused(client, conn):
    """Agreed for this phase: paper money, explicit operator action, allowed."""
    set_config(conn, bot_mode="paper", is_running=0)

    response = client.post(
        "/api/paper/test-order", json={"strategy_id": 1, "side": "buy"}
    )
    assert response.status_code == 200
    result = response.json()["result"]
    assert result["status"] == "filled"
    assert result["filledQty"] > 0


def test_paper_test_order_is_refused_outside_paper_mode(client, conn):
    set_config(conn, bot_mode="live", live_confirmed=1)

    response = client.post(
        "/api/paper/test-order", json={"strategy_id": 1, "side": "buy"}
    )
    assert response.status_code == 400
    assert "Paper" in response.json()["error"]


def test_paper_reset_restores_cash_and_clears_cost_basis(client, conn):
    client.post("/api/paper/test-order", json={"strategy_id": 1, "side": "buy"})
    assert client.get("/api/dashboard").json()["orders"]

    assert client.post("/api/paper/reset").status_code == 200

    dashboard = client.get("/api/dashboard").json()
    usd = next(b for b in dashboard["balances"] if b["asset"] == "USD")
    assert usd["free"] == pytest.approx(10_000.0)
    assert conn.execute("SELECT COUNT(*) FROM position_costs").fetchone()[0] == 0
    # Order history is deliberately preserved: a reset should not destroy the
    # audit trail of what the bot did with that money.
    assert dashboard["orders"], "reset must not erase trade history"


def test_kill_switch_reset_returns_ok(client):
    response = client.post("/api/risk/reset-kill-switch")
    assert response.status_code == 200
    assert response.json()["ok"] is True


# --------------------------------------------------------------------------
# Backtests
# --------------------------------------------------------------------------


def test_backtest_returns_the_shape_the_ui_reads(client):
    response = client.post(
        "/api/backtest",
        json={
            "strategy_id": 1,
            "symbol": BTC,
            "timeframe": "1h",
            "candle_count": 120,
            "initial_capital": 10_000,
        },
    )
    assert response.status_code == 200
    summary = response.json()["summary"]

    for key in (
        "strategyId",
        "strategyName",
        "symbol",
        "timeframe",
        "source",
        "initialCapital",
        "finalEquity",
        "totalReturnPct",
        "maxDrawdownPct",
        "winRatePct",
        "totalTrades",
        "winningTrades",
        "losingTrades",
        "candles",
        "indicators",
        "equityCurve",
        "trades",
    ):
        assert key in summary, f"missing {key}"

    assert (
        summary["winningTrades"] + summary["losingTrades"]
        <= summary["totalTrades"]
    )


def test_backtest_rejects_unknown_strategy(client):
    response = client.post(
        "/api/backtest",
        json={"strategy_id": 9_999, "symbol": BTC, "timeframe": "1h"},
    )
    assert response.status_code == 400
    assert "error" in response.json()


def test_backtest_runs_are_listed(client):
    client.post(
        "/api/backtest",
        json={"strategy_id": 1, "symbol": BTC, "timeframe": "1h", "candle_count": 120},
    )
    runs = client.get("/api/backtests").json()["runs"]
    assert runs
    assert runs[0]["symbol"] == BTC
    assert "maxRunDrawdownPct" in runs[0]


# --------------------------------------------------------------------------
# Security posture
# --------------------------------------------------------------------------


def test_cross_origin_writes_are_refused(client):
    response = client.post(
        "/api/engine/tick", headers={"Origin": "https://evil.example"}
    )
    assert response.status_code == 403
    assert "Cross-origin" in response.json()["error"]


def test_local_origin_writes_are_allowed(client):
    response = client.post(
        "/api/engine/tick", headers={"Origin": "http://127.0.0.1:8000"}
    )
    assert response.status_code == 200


def test_reads_are_allowed_from_anywhere(client):
    assert client.get(
        "/api/health", headers={"Origin": "https://evil.example"}
    ).status_code == 200


def test_unknown_api_path_returns_json_error(client):
    response = client.get("/api/does-not-exist")
    assert response.status_code == 404
    assert "error" in response.json()


def test_root_reports_api_only_when_ui_is_not_built(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.json()["service"] == "Kestrel Trade API"


def test_built_ui_is_served_with_spa_fallback(tmp_path):
    """The production shape: one origin serves both the API and the UI."""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html><body><div id='root'>ui</div></body></html>")
    (dist / "assets" / "app.js").write_text("console.log('hi')")

    feed = fake_feed()
    app = create_app(
        db_path=tmp_path / "bot.db",
        engine=TradingEngine(feed=feed),
        feed=feed,
        ui_dist=dist,
    )
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 200
        assert "ui" in root.text

        # A client-side route still returns the app shell.
        assert client.get("/settings").status_code == 200
        assert "id='root'" in client.get("/settings").text

        # Assets and the API both keep working.
        assert client.get("/assets/app.js").text == "console.log('hi')"
        assert client.get("/api/health").json()["ok"] is True

        # An unknown API path must stay JSON, not fall through to the app shell.
        unknown = client.get("/api/does-not-exist")
        assert unknown.status_code == 404
        assert "error" in unknown.json()


def test_error_responses_never_leak_internals(client):
    response = client.patch("/api/config", json={"max_position_pct": -5})
    body = json.dumps(response.json())
    assert "Traceback" not in body
    assert "sqlite3" not in body.lower()
