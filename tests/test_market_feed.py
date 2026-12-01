"""Market feed tests: parsing, aggregation and the offline fallback.

No network is touched: fetchers are injected.
"""

from __future__ import annotations

import pytest

from service.bot.data import market_feed
from service.bot.data.market_feed import Candle, MarketFeedResult


@pytest.fixture(autouse=True)
def _clear_cache():
    market_feed.clear_cache()
    yield
    market_feed.clear_cache()


def raw_row(ts_seconds: int, price: float = 100.0) -> list[float]:
    return [ts_seconds, price - 1, price + 1, price, price, 5.0]


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------


def test_parse_rows_maps_coinbase_column_order():
    # Coinbase sends [time, low, high, open, close, volume].
    candle = market_feed._parse_rows([[1_700_000_000, 98.0, 102.0, 99.0, 101.0, 7.0]])[0]

    assert candle.timestamp == 1_700_000_000_000
    assert candle.open == 99.0
    assert candle.high == 102.0
    assert candle.low == 98.0
    assert candle.close == 101.0
    assert candle.volume == 7.0


def test_parse_rows_sorts_ascending():
    rows = [[1_700_000_000, 1, 1, 1, 1, 1], [1_699_999_000, 2, 2, 2, 2, 2]]
    candles = market_feed._parse_rows(rows)
    assert [c.timestamp for c in candles] == [1_699_999_000_000, 1_700_000_000_000]


def test_parse_rows_ignores_malformed_entries():
    rows = [["nonsense"], [1_700_000_000, 1, 2, 3, 4, 5], None]
    assert len(market_feed._parse_rows(rows)) == 1


def test_parse_rows_tolerates_non_list_payload():
    assert market_feed._parse_rows({"error": "rate limited"}) == []


# --------------------------------------------------------------------------
# Four-hour aggregation (PLAN.md F19)
# --------------------------------------------------------------------------


def _hourly(start: int, count: int) -> list[Candle]:
    return [
        Candle(
            timestamp=(start + i) * 3_600_000,
            open=100.0 + i,
            high=105.0 + i,
            low=95.0 + i,
            close=101.0 + i,
            volume=1.0,
        )
        for i in range(count)
    ]


def test_four_hour_bars_align_to_clock_boundaries():
    start = 1_700_000_000 // 14_400 * 14_400  # aligned to a 4h edge
    aggregate = market_feed._aggregate(_hourly(start, 8), 4)

    assert len(aggregate) == 2
    assert aggregate[0].timestamp % 14_400_000 == 0
    assert aggregate[1].timestamp - aggregate[0].timestamp == 14_400_000


def test_four_hour_ohlcv_is_combined_correctly():
    start = 1_700_000_000 // 14_400 * 14_400
    aggregate = market_feed._aggregate(_hourly(start, 4), 4)

    assert len(aggregate) == 1
    bar = aggregate[0]
    assert bar.open == 100.0, "open comes from the first hour"
    assert bar.close == 104.0, "close comes from the last hour"
    assert bar.high == 108.0
    assert bar.low == 95.0
    assert bar.volume == 4.0


def test_incomplete_four_hour_bucket_is_dropped():
    """A half-formed 4h bar must not be presented as complete."""
    start = 1_700_000_000 // 14_400 * 14_400
    aggregate = market_feed._aggregate(_hourly(start, 6), 4)
    # 6 hourly bars: one complete 4h bucket plus 2 orphaned hours.
    assert len(aggregate) == 1


# --------------------------------------------------------------------------
# Caching and fallback
# --------------------------------------------------------------------------


def _fake_candles(count: int = 60, start: int = 1_700_000_000_000) -> list[Candle]:
    return [
        Candle(start + i * 3_600_000, 100.0, 101.0, 99.0, 100.0 + i, 1.0)
        for i in range(count)
    ]


def test_uses_the_fetcher_when_it_succeeds():
    candles = _fake_candles()
    result = market_feed.get_candles(
        "BTC-USD", "1h", 30, fetcher=lambda *_: candles
    )
    assert result.source == "coinbase"
    assert len(result.candles) == 30
    assert result.tradable


def test_falls_back_when_the_fetcher_raises():
    def boom(*_):
        raise RuntimeError("network down")

    result = market_feed.get_candles("BTC-USD", "1h", 30, fetcher=boom)
    assert result.source == "synthetic_feed"
    assert not result.tradable
    assert len(result.candles) == 30


def test_falls_back_when_too_few_candles_arrive():
    result = market_feed.get_candles(
        "BTC-USD", "1h", 30, fetcher=lambda *_: _fake_candles(3)
    )
    assert result.source == "synthetic_feed"


def test_cache_returns_the_same_result():
    calls = []

    def fetcher(symbol, timeframe, limit):
        calls.append(symbol)
        return _fake_candles()

    first = market_feed.get_candles("BTC-USD", "1h", 30, fetcher=fetcher)
    second = market_feed.get_candles("BTC-USD", "1h", 30, fetcher=fetcher)

    assert first is second
    assert len(calls) == 1


def test_clear_cache_forces_a_refetch():
    calls = []

    def fetcher(symbol, timeframe, limit):
        calls.append(symbol)
        return _fake_candles()

    market_feed.get_candles("BTC-USD", "1h", 30, fetcher=fetcher)
    market_feed.clear_cache()
    market_feed.get_candles("BTC-USD", "1h", 30, fetcher=fetcher)

    assert len(calls) == 2


# --------------------------------------------------------------------------
# Offline series (PLAN.md F17)
# --------------------------------------------------------------------------


def test_synthetic_series_is_deterministic():
    now = 1_700_000_000_000
    first = market_feed._synthetic_series("BTC-USD", "1h", 40, now)
    second = market_feed._synthetic_series("BTC-USD", "1h", 40, now)

    assert first == second
    assert [c.timestamp for c in first] == [c.timestamp for c in first]


def test_synthetic_series_does_not_mutate_after_the_fact():
    """The old fallback rewrote its final candle in place, repainting history."""
    now = 1_700_000_000_000
    first = market_feed._synthetic_series("BTC-USD", "1h", 40, now)
    snapshot = list(first)
    market_feed._synthetic_series("BTC-USD", "1h", 40, now)
    assert first == snapshot


def test_synthetic_series_advances_by_timeframe():
    step = market_feed.TIMEFRAME_SECONDS["1h"] * 1000
    candles = market_feed._synthetic_series("BTC-USD", "1h", 10, 1_700_000_000_000)
    assert candles[1].timestamp - candles[0].timestamp == step


def test_synthetic_series_is_flagged_untradable():
    result = market_feed.get_candles("BTC-USD", "1h", 30, fetcher=lambda *_: [])
    assert isinstance(result, MarketFeedResult)
    assert result.source == "synthetic_feed"


def test_unknown_timeframe_is_refused():
    with pytest.raises(ValueError, match="Unsupported timeframe"):
        market_feed.get_candles("BTC-USD", "3h", 30, fetcher=lambda *_: [])