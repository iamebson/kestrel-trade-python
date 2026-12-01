# Kestrel Trade

A local-first trading bot you drive from a web page on your own machine. It reads
market prices, applies a strategy you choose, checks the result against your risk
limits, and then either simulates the trade (paper) or refuses to (live, not yet
implemented).

**Current state: paper trading only.** Live trading is deliberately unimplemented —
see [What is not built](#what-is-not-built).

---

## Running it

### If someone gave you a zip

1. Unzip it anywhere.
2. Double-click **`Start Kestrel Trade.bat`**.
3. Wait a minute the first time. A browser opens at the control desk.

That is the whole setup. Closing the black window stops the bot; every later run
is the same double-click and starts in seconds.

You need **Python 3.13 or newer** installed. If it is missing the launcher tells
you where to get it. Everything else is installed into a private folder under
`%LOCALAPPDATA%\KestrelTrade` — nothing is installed system-wide, and the
launcher only reinstalls when `requirements.txt` changes.

### From source (developers)

Requires **Python 3.13+** and **Node 20+** (Node is only needed to build the web
page).

```bash
python -m venv %LOCALAPPDATA%\KestrelTrade\venv
%LOCALAPPDATA%\KestrelTrade\venv\Scripts\activate
pip install -r requirements-dev.txt     # includes test and lint tooling
npm install
npm run build
python main.py
```

Set `KESTREL_NO_BROWSER=1` to stop the browser opening automatically.

### Building a release

```bash
python tools/build_release.py
```

Produces `build/release/kestrel-trade-<date>.zip` containing the code, the built
UI and the launcher. `dist/` stays out of git, so the repository remains
source-only.

### Just the API

`python main.py` always serves the API. Without a build, `/` reports that the UI
is not built and every `/api/*` endpoint still works.

### Developing the UI

```bash
npm run dev          # Vite on 5173, proxies /api to 127.0.0.1:8000
```

---

## How it fits together

```text
Coinbase REST  ──►  market_feed.py  ──►  strategies/  ──►  risk/manager.py  ──►  execution/
 (15s cache)        (or offline           Signal              reject or size       paper fill
                     fallback, never                           and gate             in SQLite
                     traded)
```

| Path | Responsibility |
| :--- | :--- |
| `main.py` | Entry point. Refuses to bind anywhere except loopback. |
| `api/app.py` | FastAPI app, origin guard, error shapes, serves the built UI. |
| `api/routes.py` | All endpoints. |
| `service/bot/core/db.py` | Schema, `user_version` migrations, seed data. |
| `service/bot/core/models.py` | Validation for everything the operator can change. |
| `service/bot/core/logger.py` | `system_logs` table plus a rotating file. |
| `service/bot/data/market_feed.py` | Candles, cache, 4h aggregation, offline fallback. |
| `service/bot/strategies/` | Base contract, the three strategies, registry. |
| `service/bot/risk/` | Portfolio valuation, sizing, daily loss limit, trading gate. |
| `service/bot/execution/` | Paper fills, backtest simulator, disabled live adapter. |
| `service/bot/engine.py` | One trading cycle: signal → risk → execution. |
| `src/` | React control desk (built into `dist/`, served by FastAPI). |

Everything the UI does goes through the HTTP API, so the two can be developed
independently.

---

## What the risk controls actually do

Three checks stand between a signal and an order:

1. **Per-position cap.** One coin may not be worth more than `max_position_pct` of
   the portfolio. The cap applies to the position's *value*, so repeated signals
   cannot creep past it.
2. **Daily loss limit.** If the portfolio is worth less than it was this morning by
   more than `max_daily_drawdown_pct`, new purchases are blocked and the bot pauses.
   It measures **current value, not realised profit**, so a position that collapses
   without being sold still trips it. Sells are never blocked, so you can always get
   out.
3. **Position count.** No more than `max_open_positions` distinct coins.

The limit is evaluated on every cycle *and* every dashboard refresh, not only when
an order happens to be attempted.

Resetting the limit re-baselines it to the current value, so it does not immediately
trip again. That deliberately forgives the day's earlier loss, and is logged.

---

## Safety posture

- Binds **127.0.0.1 only**. `main.py` refuses any other host.
- **No authentication** because there is no network exposure; if you ever put this
  behind a proxy, add authentication first.
- State-changing requests from another origin are refused, so a random web page
  cannot drive the bot from your browser.
- Live mode needs `LIVE_MODE_SECRET` in `.env`. **If it is unset, live mode cannot
  be unlocked at all** — the API fails closed rather than allowing an anonymous
  unlock.
- Error responses never include stack traces or exception text.
- Exchange credentials are read from the environment only, never stored in the
  database.

---

## What is not built

- **Live trading.** `service/bot/execution/live.py` raises. It records nothing and
  places nothing. Implementing it needs request signing, balance sync from the
  exchange, fill reconciliation, and idempotency keys.
- **Offline price data is not tradable.** When the exchange is unreachable the feed
  falls back to a deterministic synthetic series for display. The engine refuses to
  trade on it and the dashboard shows the feed source.
- **Backtests are estimates.** They fill at the next bar's open with fixed slippage
  and no partial fills, and any position still open at the end is marked to market
  rather than closed. Useful for comparing configurations; not a forecast.

---

## Tests

```bash
python -m pytest          # 290 tests
python -m ruff check .    # lint
python -m mypy service api main.py
```

The suite deliberately includes named regression guards for defects found in the
earlier TypeScript prototype; see `PLAN.md` for the numbered list and the reasoning.

---

## Environment variables

| Variable | Purpose |
| :--- | :--- |
| `LIVE_MODE_SECRET` | Passphrase required to unlock live mode. Required for live. |
| `EXCHANGE_API_KEY` / `EXCHANGE_API_SECRET` | Reserved for the live milestone. Withdrawals must be disabled. |
| `KESTREL_DB_PATH` | Override the database location. |
| `KESTREL_LOG_PATH` | Override the log location. |
| `KESTREL_PORT` | Defaults to `8000`. |
| `KESTREL_API_URL` | Used by the Vite dev proxy only. |
| `KESTREL_NO_BROWSER` | Set to `1` to stop the browser opening on start. |

Copy `.env.example` to `.env` to start.