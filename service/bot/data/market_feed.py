"""Price data: exchange candles with a deterministic offline fallback.

Two rules matter here:

* **The fallback series is not tradable.** ``source`` says which feed a result
  came from, and the engine refuses to trade on ``synthetic_feed``. The original
  build silently substituted fabricated prices, and its generator was explicitly
  tuned to produce trending, mean-reverting shapes "for strategy testing", so
  fallback data flattered these exact strategies (PLAN.md F17).
* **A forming candle is a forming candle.** The final bar's close is the current
  price, not a settled value. Nothing here mutates a candle after handing it
  out; the earlier build rewrote the in-progress bar in place, so the same
  history could give different answers seconds apart (PLAN.md F17).

The fetcher is injectable so tests never touch the network.
"""

from __future__ import annotations

import hashlib
import math
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

import httpx

TradingTimeframe = Literal["5m", "15m", "1h", "4h", "1d"]

ALLOWED_TIMEFRAMES: tuple[str, ...] = ("5m", "15m", "1h", "4h", "1d")

#: Seconds per candle, used to align timestamps and to size history requests.
TIMEFRAME_SECONDS: dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14_400,
    "1d": 86_400,
}

FeedSource = Literal["coinbase", "synthetic_feed"]

#: Below this many candles the feed is not usable for analysis.
MIN_USABLE_CANDLES = 20

#: The exchange caps a single candles response at 300 rows.
MAX_ROWS_PER_REQUEST = 300

CACHE_TTL_SECONDS = 12.0

HTTP_TIMEOUT_SECONDS = 3.5

_CANDLES_URL = "https://api.exchange.coinbase.com/products/{product_id}/candles"

#: Anchor prices for the offline series. Deliberately round and obviously fake.
SYNTHETIC_BASE_PRICES: dict[str, float] = {
    "BTC-USD": 96_000.0,
    "ETH-USD": 3_400.0,
    "SOL-USD": 210.0,
}

_SYNTHETIC_VOLATILITY: dict[str, float] = {
    "5m": 0.0015,
    "15m": 0.0030,
    "1h": 0.0060,
    "4h": 0.0120,
    "1d": 0.0250,
}


@dataclass(frozen=True, slots=True)
class Candle:
    """One OHLCV bar.

    ``timestamp`` is Unix milliseconds at the bar's **open**, matching the
    exchange payload. The final candle in a series is normally still forming.
    """

    timestamp: int
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True, slots=True)
class MarketFeedResult:
    symbol: str
    timeframe: str
    candles: tuple[Candle, ...]
    source: FeedSource
    last_price: float

    @property
    def tradable(self) -> bool:
        """Only real exchange data may drive real orders."""
        return self.source == "coinbase"


#: A fetcher takes (symbol, timeframe, limit) and returns candles, oldest first.
CandleFetcher = Callable[[str, str, int], list[Candle]]

_cache: dict[tuple[str, str, int], tuple[float, MarketFeedResult]] = {}


def clear_cache() -> None:
    """Drop cached feeds. Tests and the UI's refresh button both need this."""
    _cache.clear()


def get_candles(
    symbol: str,
    timeframe: str,
    limit: int = 120,
    *,
    fetcher: CandleFetcher | None = None,
    now_ms: int | None = None,
) -> MarketFeedResult:
    """Return at least ``limit`` candles, preferring real exchange data.

    Never raises for network reasons: a failed fetch degrades to the offline
    series, which the caller can detect via ``source`` and must not trade on.
    """
    if timeframe not in TIMEFRAME_SECONDS:
        raise ValueError(f"Unsupported timeframe {timeframe!r}.")
    if limit <= 0:
        raise ValueError("limit must be positive")

    key = (symbol, timeframe, limit)
    cached = _cache.get(key)
    if cached is not None and time.monotonic() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    fetch = fetcher or _fetch_coinbase
    candles: list[Candle] = []
    source: FeedSource = "coinbase"

    try:
        candles = fetch(symbol, timeframe, limit)
    except Exception:  # noqa: BLE001 - any transport failure degrades to offline data
        candles = []

    if len(candles) < MIN_USABLE_CANDLES:
        source = "synthetic_feed"
        candles = _synthetic_series(
            symbol, timeframe, max(limit, MIN_USABLE_CANDLES), _now_ms(now_ms)
        )

    result = MarketFeedResult(
        symbol=symbol,
        timeframe=timeframe,
        candles=tuple(candles[-limit:]) if len(candles) > limit else tuple(candles),
        source=source,
        last_price=candles[-1].close,
    )
    _cache[key] = (time.monotonic(), result)
    return result


def _now_ms(now_ms: int | None) -> int:
    return now_ms if now_ms is not None else int(time.time() * 1000)


# --------------------------------------------------------------------------
# Exchange
# --------------------------------------------------------------------------


def _fetch_coinbase(symbol: str, timeframe: str, limit: int) -> list[Candle]:
    """Fetch candles from Coinbase Exchange. Raises on any transport problem.

    Coinbase supports 5m/15m/1h/6h/1d granularities, so 4h bars are aggregated
    from 1h data rather than requested directly.
    """
    granularity = TIMEFRAME_SECONDS[timeframe]
    aggregate_hours = 0
    fetch_granularity = granularity
    wanted = limit

    if granularity == TIMEFRAME_SECONDS["4h"]:
        aggregate_hours = 4
        fetch_granularity = TIMEFRAME_SECONDS["1h"]
        wanted = limit * 4 + 4

    wanted = min(wanted, MAX_ROWS_PER_REQUEST)

    with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS) as client:
        response = client.get(
            _CANDLES_URL.format(product_id=symbol),
            params={"granularity": fetch_granularity},
            headers={"Accept": "application/json", "User-Agent": "KestrelTradeBot/2.0"},
        )
        response.raise_for_status()
        rows = response.json()

    candles = _parse_rows(rows)
    if aggregate_hours:
        candles = _aggregate(candles, aggregate_hours)
    return candles[-wanted:] if len(candles) > wanted else candles


def _parse_rows(rows: object) -> list[Candle]:
    """Parse Coinbase's ``[time, low, high, open, close, volume]`` rows."""
    if not isinstance(rows, list):
        return []

    candles: list[Candle] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        values = [float(value) for value in row[:6]]
        timestamp, low, high, open_, close, volume = values
        if not all(math.isfinite(value) for value in values):
            continue
        candles.append(
            Candle(
                timestamp=int(timestamp) * 1000,
                open=open_,
                high=high,
                low=low,
                close=close,
                volume=volume,
            )
        )
    candles.sort(key=lambda candle: candle.timestamp)
    return candles


def _aggregate(candles: Sequence[Candle], hours_per_bar: int) -> list[Candle]:
    """Combine 1h candles into bars aligned to real clock boundaries.

    Incomplete buckets are dropped: a half-formed 4h bar presented as a finished
    one is exactly the kind of quietly wrong input the strategies must not see
    (PLAN.md F19).
    """
    step_ms = hours_per_bar * 3600 * 1000
    buckets: dict[int, list[Candle]] = {}

    for candle in candles:
        bucket_start = (candle.timestamp // step_ms) * step_ms
        buckets.setdefault(bucket_start, []).append(candle)

    combined: list[Candle] = []
    for bucket_start in sorted(buckets):
        group = buckets[bucket_start]
        if len(group) < hours_per_bar:
            continue
        combined.append(
            Candle(
                timestamp=bucket_start,
                open=group[0].open,
                high=max(item.high for item in group),
                low=min(item.low for item in group),
                close=group[-1].close,
                volume=sum(item.volume for item in group),
            )
        )
    return combined


# --------------------------------------------------------------------------
# Offline fallback
# --------------------------------------------------------------------------


def _unit(*parts: object) -> float:
    """Deterministic value in [0, 1) derived from the arguments.

    ``hash()`` is randomised per process, so it cannot be used for anything that
    needs to be reproducible.
    """
    payload = ":".join(str(part) for part in parts).encode("utf-8")
    digest = hashlib.blake2b(payload, digest_size=8).digest()
    return int.from_bytes(digest, "big") / 2**64


def _round_price(value: float) -> float:
    return round(value, 2) if value >= 10 else round(value, 4)


def _synthetic_series(
    symbol: str,
    timeframe: str,
    limit: int,
    now_ms: int,
) -> list[Candle]:
    """A deterministic random-walk series, for display only.

    Values are a pure function of (symbol, timeframe, bar index), so repeated
    calls within the same bar return identical candles and nothing is mutated
    after the fact. It carries no pretence of resembling real market behaviour.
    """
    step_ms = TIMEFRAME_SECONDS[timeframe] * 1000
    last_bar = now_ms // step_ms
    first_bar = last_bar - (limit - 1)

    base = SYNTHETIC_BASE_PRICES[symbol]
    volatility = _SYNTHETIC_VOLATILITY[timeframe]
    price = base * (0.90 + 0.20 * _unit(symbol, timeframe, first_bar, "start"))

    candles: list[Candle] = []
    for bar in range(first_bar, last_bar + 1):
        move = (_unit(symbol, timeframe, bar, "move") - 0.5) * 2.0 * volatility
        open_price = price
        close_price = max(0.01, open_price * (1.0 + move))
        wick_up = _unit(symbol, timeframe, bar, "up") * volatility * open_price
        wick_down = _unit(symbol, timeframe, bar, "down") * volatility * open_price

        candles.append(
            Candle(
                timestamp=bar * step_ms,
                open=_round_price(open_price),
                high=_round_price(max(open_price, close_price) + wick_up),
                low=_round_price(max(0.01, min(open_price, close_price) - wick_down)),
                close=_round_price(close_price),
                volume=round(100.0 + 900.0 * _unit(symbol, timeframe, bar, "vol"), 2),
            )
        )
        price = close_price

    return candles