# Kestrel Trade — Python Port Plan

**Status:** agreed direction, not yet started
**Decision date:** 2026-12-01
**Supersedes:** the AI Studio TypeScript implementation in this repo (kept for reference, retired at end of Phase 4)

---

## 1. Decisions

| # | Decision | Rationale |
|---|---|---|
| D1 | **Port the trading logic to Python; keep the React UI.** | The spec always targeted Python. Python's `sqlite3` is stdlib, which eliminates the native-build and toolchain problems the Node build has. The React UI is the strongest part of the AI Studio work and is cleanly decoupled (see §4.2) — rewriting it in Jinja would be weeks of regression risk for zero functional gain. |
| D2 | **Paper-only is the target for this milestone.** Live trading is a separate, later milestone. | A trustworthy simulation is worth more than a rushed live path. The current live adapter is a stub anyway (§3, F6). |
| D3 | **Port the schema and module layout from the spec verbatim.** | The original schema is sound. Deviate only where §3 says a defect demands it. |
| D4 | **Fix the audit defects during the port, not after.** | Porting is a transcription exercise; carrying known bugs through it wastes the one cheap opportunity to drop them. |

### Corrections required before Phase 0 (agreed at plan time)

- **`core/` must become `service/bot/core/`.** The spec's `core/` would collide with the React app's `src/` layer and, more importantly, `core/` is a plausible future dependency name. More decisively: the spec's flat layout (`main.py`, `web_app.py`, `core/`, `data/`, …) puts Python packages at the repo root, where `data/` and `core/` are generic enough to shadow installed packages on `sys.path`. Nested module namespaces avoid that class of bug entirely.
- **Launch port becomes `8000`** per the spec, even though `server.ts` used `3000`.

---

## 2. Scope

### In scope

- Python implementation of: DB layer, models/validation, logger, market feed, three strategies, risk manager, paper + backtest adapters, engine loop.
- FastAPI service on `http://localhost:8000` reproducing **every** existing endpoint with identical JSON shapes (§4.1).
- Verification gate: indicator fixtures, risk-invariant property tests, backtest determinism, paper soak (§6).
- Preserve the existing React UI unchanged apart from a dev-proxy base URL.

### Out of scope (this milestone)

- Real exchange integration (Coinbase signing, order placement, balance sync, fill reconciliation).
- Live-mode UI flows beyond keeping the buttons present and safely disabled.
- Multi-user, auth-hardening beyond loopback binding, cloud deployment.
- New strategies or indicators.

---

## 3. Defect backlog

Everything below was found by reading the code; F1 and F10 were additionally **reproduced** against SQLite (see `PROVEN` notes). "Carry" means the behaviour exists in the Node build and must **not** be reproduced in Python.

Severity: **P0** = can lose money or corrupt state · **P1** = wrong results / reliability · **P2** = polish.

### P0

| ID | Defect | Evidence (Node) | Python requirement |
|---|---|---|---|
| F1 | **Seeded `mean_reversion` row resolves to the trend-following implementation.** `strategy_type` is repaired by a migration that runs *before* the seed inserts the row, so the INSERT takes the column's default `'trend_follow'`. The ETH strategy silently runs MA-crossover logic, and its params then fail trend-follow validation, making the row uneditable (400). | `core/db.ts:100` runs pre-seed; `:124-127` omits the column; `:143-156` inserts. `registry.ts:12-18`. | Seed each row with an **explicit** `strategy_type`. PROVEN: probe reproduced `mean_reversion → 'trend_follow'` and flagged all 4 required trend-follow keys missing. |
| F2 | **Daily drawdown guard measures realized PnL, not drawdown**, and is only evaluated when an order is attempted — so a large unrealized loss never trips it. | `risk/manager.ts:73-74`; sole writer of `realized_pnl` is `execution/paper.ts:112-115`; call site `engine.ts:174`. | Track **mark-to-market equity** against the day's `starting_equity`, and evaluate on **every loop iteration**, not only on order attempts. |
| F3 | **Live drawdown guard structurally cannot fire**: live `starting_equity` is stored as `0`, and the trigger requires `starting_equity > 0`. | `server.ts:116` (no floor for live); `risk/manager.ts:74`. | Reject/repair non-positive `starting_equity` at creation; never allow a `<= 0` baseline. PROVEN: probe produced `starting_equity=0.0 → armed? False`. |
| F4 | **Pyramiding into falling assets.** `mean_reversion` ignores position state and is level-triggered; adding to an existing base position skips the max-open-positions check; the position-size cap applies per *order*, not per asset. The live loop re-buys roughly every 15s until cash is exhausted. | `strategies/mean_reversion.ts:58,87,100`; `risk/manager.ts:115`; `:124`; `engine.ts:170-204`. Contrast `execution/backtest.ts:134` (`assetQty === 0`), which prevents it. | Enforce **per-asset exposure** = `max_position_pct` of equity, and require an explicit "add to position" policy. Live and backtest must share one rule. |
| F5 | **Kill switch / `is_running` bypasses.** Forced tick executes a full cycle while paused; kill-switch reset clears the flag but not `realized_pnl`, so it re-trips immediately; the trigger sets one global `is_running=0` across both modes. | `server.ts:512-519` → `engine.ts:118` (`force`); `server.ts:595-606`; `manager.ts:80`. | A paused engine must not trade under any endpoint. Reset must clear the loss baseline. Mode-scope the pause. |
| F6 | **"Live" execution places no exchange order** yet records an `'open'` order with a synthetic ID, reports `filledQty = req.qty`, and logs "submitted". No `UPDATE orders` statement exists anywhere, so those rows are orphaned forever. | `execution/live.ts:55-64,66-76`; `engine.ts:200-202`. | Live stays a **hard-disabled stub** with no simulated fills and no fake IDs until the live milestone. |
| F7 | **No auth; binds `0.0.0.0`; `LIVE_MODE_SECRET` optional.** If the secret is unset, two JSON booleans from any LAN device unlock live mode; then `/api/engine/tick` can trigger it. Bodyless POSTs are also CSRF-reachable from any web page in the operator's browser. | `server.ts:647`; `:48-637` (no auth middleware); `:281-289`; `:512-519`. | Bind **`127.0.0.1`** only. Require `LIVE_MODE_SECRET` (fail closed if unset) for any live confirmation. Reject state-changing requests whose `Origin` is not the local UI. |

### P1

| ID | Defect | Evidence (Node) | Python requirement |
|---|---|---|---|
| F8 | **Backtest lookahead:** fills at the same `close` that generated the signal. | `execution/backtest.ts:132,139,154` | Signal on candle *i*, fill at candle *i+1* open. |
| F9 | **Backtest per-trade PnL omits the buy fee**, so a flat round trip reports −0.1% instead of −0.2% and marginal losers become winners → win rate inflated. | `backtest.ts:157` vs `:135-140` | Cost basis includes entry fee. |
| F10 | **Backtest "daily" kill switch is a run-wide peak drawdown** that never resets; one early dip disables every later entry. | `backtest.ts:108,119-129` | Per-day baseline, or rename the metric to `max_run_drawdown_pct`. |
| F11 | **One strategy's exception aborts the whole cycle** and can crash the process (interval discards the rejection); the preview path has per-row isolation, so the dashboard keeps looking healthy. | `engine.ts:105-213` (no per-row catch), `:36` (`void` + no `.catch`). | Per-strategy isolation; a bad row becomes a logged skip, never a cycle or process failure. |
| F12 | **Validated ranges are unreachable live**: params allow `slow_period` up to 200, but the loop only ever feeds 90 candles, so such configs never leave `hold` — silently, forever. | `engine.ts:58,128` vs `models.ts:117`; gates `trend_follow.ts:60`. | Derive required history from params, with a minimum. Never let a validated config be silently inert. |
| F13 | **Disabling a strategy strands its open position** — the loop skips disabled rows before any stop logic, so the exit signal is discarded and no other component manages the position. | `engine.ts:170` | Stops/exits must run for open positions regardless of a strategy's enabled state. |
| F14 | **`mean_reversion` has no stop-loss or take-profit at all**, despite the class summary and README claiming otherwise. | `mean_reversion.ts:58` (drops both params). | Either give it the shared stop/target handling or correct the documentation. Pick one deliberately. |
| F15 | **`realized_pnl` silently dropped** when the day's `daily_metrics` row does not yet exist (bare `UPDATE` affects 0 rows). Also creates two conflicting `starting_equity` policies ($10k floor in the dashboard, `max(equity,1)` in risk). | `paper.ts:112-115`; `server.ts:116` vs `manager.ts:59`. | Single writer for metric rows, `INSERT ... ON CONFLICT DO UPDATE`, one documented baseline policy. |
| F16 | **Cost basis is the last buy price only**, ignoring quantity, fees, and prior partial exits — so PnL double-counts after any partial exit or re-entry. | `paper.ts:92-103`. | Track weighted-average cost per `(mode, asset)`. |
| F17 | **Synthetic fallback feed is used silently for trading** and its generator deliberately embeds trend/reversion cycles "for strategy testing", so fallback data is *designed* to make these strategies look good. It also mutates the in-progress candle in place, so the same data repaints. | `market_feed.ts:183-184`; mutation at `:228-231`; silent degrade `:112-114`. | Never trade on synthetic data. Mark it loudly in the UI and refuse order placement when `source == synthetic_feed`. |
| F18 | Day boundary is UTC, so for a UTC+1 operator the trading day, drawdown window and $10k reset roll over at 01:00 local. | `db.ts:107-109`. | Use a configured local day boundary (default to the operator's zone). |

### P2

| ID | Defect | Evidence (Node) | Python requirement |
|---|---|---|---|
| F19 | 4h candles are aggregated from index 0, so bars aren't aligned to real 4h edges and a trailing partial chunk is emitted as a full bar. | `market_feed.ts:133-148`. | Align buckets to epoch edges. |
| F20 | Sell fee is computed on the **requested** notional, not the filled one — overcharge when the request exceeds the balance. | `paper.ts:13` vs `:78,101`. | Fee on filled notional. |
| F21 | Rejected **sells** write no order row (rejected buys do), so they vanish from the audit trail. | `paper.ts:78-90`. | Log every rejection, both sides. |
| F22 | Creating a strategy defaults `is_enabled = true`, so a new row starts trading immediately on a 15s loop. | `models.ts:147`; `server.ts:340`. | New strategies start **disabled**. |
| F23 | No bid/ask, slippage, or partial fills; `raw.length >= 20` / `slice(-limit)` silently caps history below what was requested. | throughout. | Model slippage in backtest; surface when history is capped. |
| F24 | `trading_bot.log` and `system_logs` grow unbounded; every backtest deletes all prior backtest orders. | `logger.ts`; `backtest.ts:183`. | Rotation and retention; keep backtest runs in their own table. |
| F25 | `.env.example` still documents AI Studio's `GEMINI_API_KEY` / `APP_URL`; `@google/genai` is an unused dependency. | `.env.example:1-8`; `package.json:15`. | Remove artifacts. |
| F26 | `README.md` claims `max_position_pct` defaults to 5.0; the code seeds 10.0. | `README.md:76` vs `db.ts:118`. | Make doc and code agree. |

---

## 4. Architecture

### 4.1 Target layout

```text
kestrel-trade-python/
├── main.py                      # entry point: uvicorn app on 127.0.0.1:8000
├── requirements.txt
├── .env.example                 # LIVE_MODE_SECRET (required), exchange keys (live milestone)
├── bot.db                       # auto-created, WAL
├── service/
│   └── bot/
│       ├── core/
│       │   ├── db.py            # connection factory, WAL, migrations, seeding
│       │   ├── models.py        # Pydantic v2 schemas (mirror of models.ts bounds)
│       │   └── logger.py        # system_logs + rotating trading_bot.log
│       ├── data/
│       │   └── market_feed.py   # Coinbase REST, cache, synthetic fallback (never traded on)
│       ├── strategies/
│       │   ├── base.py          # BaseStrategy, Signal, sma/stddev/rsi helpers
│       │   ├── trend_follow.py
│       │   ├── mean_reversion.py
│       │   ├── custom_rule.py
│       │   └── registry.py
│       ├── risk/
│       │   └── manager.py       # per-asset exposure, mark-to-market drawdown
│       ├── execution/
│       │   ├── base.py          # ExecutionAdapter contract
│       │   ├── paper.py         # transactional, weighted-average cost basis
│       │   ├── backtest.py      # next-open fills, fee-inclusive PnL
│       │   └── live.py          # HARD-DISABLED stub this milestone
│       └── engine.py            # loop: per-strategy isolation, every-iteration risk check
├── api/
│       └── routes.py            # all 14 endpoints
├── tests/
│       ├── test_indicators.py
│       ├── test_risk_invariants.py
│       ├── test_backtest.py
│       ├── test_api_contract.py
│       └── fixtures/
│       └── ...
└── ui/                          # existing React app, preserved
    ├── src/  index.html  package.json  vite.config.ts
    └── dist/                    # built and served by FastAPI at :8000
```

**Why `service/bot/…` rather than the spec's flat `core/`, `data/`, `strategies/`:** flat top-level Python packages named `core/`, `data/`, `base/` sit on `sys.path` and are generic enough to shadow, or be shadowed by, installed packages. The nested namespace costs nothing and removes that hazard.

### 4.2 Why the React UI is preserved, not rewritten

The frontend is **fully decoupled** from the TypeScript backend: it contains no imports of `src/bot/**` and talks exclusively over HTTP (`fetch('/api/…')` from `App.tsx`, `SettingsView.tsx`, `StrategiesView.tsx`, `BacktestView.tsx`, `OverviewView.tsx`). Even its rule label lists are defined locally (`StrategiesView.tsx:13-27`). 

Consequently the port's contract is **HTTP-only**, and the UI needs exactly one change: a dev-time proxy so Vite forwards `/api` to `:8000`. Production runs single-origin with FastAPI serving `ui/dist`.

### 4.3 API contract to reproduce exactly

The frontend consumes these; shapes are part of the port's acceptance criteria.

| Method | Path | Notes |
|---|---|---|
| GET | `/api/health` | `{ ok: true }` |
| GET | `/api/dashboard` | `{ config, strategies[], balances[], latestPrices, feedSource, totalEquity, dailyMetrics, orders[], logs[], signals[], envStatus }`. Query: `orderMode`, `logLevel`. `strategies[]` items carry `params`, `summary`, `paramFields`. |
| PATCH | `/api/config` | Body `{ bot_mode?, is_running?, max_position_pct?, max_open_positions?, max_daily_drawdown_pct? }` → `{ config }` |
| POST | `/api/live/confirm` | Body `{ confirm_no_withdrawals: true, confirm_risk_limits: true, secret? }` → `{ ok, live_confirmed }` |
| POST | `/api/live/revoke` | → `{ ok }` |
| POST | `/api/strategies` | Body `{ display_name, strategy_type, symbol, timeframe, is_enabled?, params }` → 201 `{ strategy }` |
| PATCH | `/api/strategies/:id` | Body `{ display_name?, symbol?, timeframe?, is_enabled?, params? }` → `{ strategy }` |
| DELETE | `/api/strategies/:id` | → `{ ok }` |
| GET | `/api/candles` | Query `symbol`, `timeframe`, `strategyId?` → `{ symbol, timeframe, source, lastPrice, candles[], indicators[] }` |
| POST | `/api/engine/tick` | → `{ executed, snapshots[], messages[] }` |
| POST | `/api/paper/test-order` | Body `{ strategy_id, side }` → `{ result }` |
| POST | `/api/paper/reset` | → `{ ok }` |
| POST | `/api/risk/reset-kill-switch` | → `{ ok }` |
| POST | `/api/backtest` | Body `{ strategy_id, symbol, timeframe, candle_count, initial_capital }` → `{ summary }` |

Convert TS-only conventions to Python ones deliberately: booleans in responses (the Node code maps `0/1` → `bool` at the serialisation boundary), and Pydantic camelCase aliases where the UI expects them (`is_running`, `dailyMetrics`, `feedSource`, `latestPrices`, `totalEquity`, `paramFields`, `envStatus`, `liveSecretRequired`, `exchangeKeysConfigured`).

### 4.4 Schema changes

Keep the spec's six tables. Additions required by the fixes above:

- `orders`: add `mode`-scoped `realized_pnl` already present; add an index on `(strategy_id)` and `(symbol, mode, id DESC)` to support F16's cost-basis query and the engine's last-buy lookup.
- `balances`: add `CHECK (free >= 0 AND locked >= 0)` — the Node schema permits negative balances.
- `daily_metrics`: add `CHECK (starting_equity > 0)` so F3 cannot recur, plus an `equity_mark` column for the mark-to-market guard (F2).
- `bot_config`: add `day_start_tz` (F18) and a `synthetic_feed_confirmed` flag if trading on synthetic data is ever permitted (F17).
- `strategies`: make `strategy_type` **NOT NULL with no default** so a missing value is a loud insert error, not a silent `'trend_follow'` (F1).
- Migrations: `PRAGMA user_version` steps, each in a transaction, version recorded only on success.

---

## 5. Phases

Each phase ends in a runnable, testable state. Do not start a phase before the previous one's checks pass.

### Phase 0 — Foundations

**Deliverables**
- Move the project to a non–cloud-synced local path (see §7) and create `.venv`.
- `requirements.txt`: `fastapi`, `uvicorn[standard]`, `pydantic>=2`, `httpx`, `python-dotenv`, `pytest`.
- `service/bot/core/db.py`: connection factory with the three pragmas, `user_version` migration runner, seed routine seeding **explicit** `strategy_type` per row.
- `core/models.py`: Pydantic mirrors of every Zod schema with identical bounds.

**Acceptance**
- Fresh `bot.db` created; `PRAGMA journal_mode` returns `wal`.
- Seeding test asserts `get_named('mean_reversion').strategy_type == 'mean_reversion'` — the exact check that would have caught F1.
- Migration is re-runnable (idempotent) and rolls back cleanly on error.

**Note:** install dependencies with a cache inside the project or a shell without the sandbox, since the global npm/pip caches are outside the workspace.

**Status: complete — 2026-12-01.** 76 tests passing.

| Delivered | Detail |
|---|---|
| `requirements.txt` | `pydantic`, `pytest`, `tzdata`, plus the Phase 4 HTTP stack |
| Python environment | venv at `%LOCALAPPDATA%\KestrelTrade\venv` — deliberately **outside** OneDrive (see §7) |
| `service/bot/core/db.py` | Connection factory (WAL asserted, not assumed), `user_version` migrations applied atomically, explicit-`strategy_type` seeding, `transaction()` helper, `trade_day_key()` |
| `service/bot/core/models.py` | Pydantic v2 mirrors of every Zod schema with identical bounds, plus row dataclasses |
| `tests/test_db.py`, `tests/test_models.py` | 76 tests, including named regression guards for F1, F3, F21, F22, F26 |
| `.gitignore`, `pytest.ini` | Python artefacts ignored; project root importable without an editable install |

Two deviations from the plan above, both deliberate:

- **`tzdata` was not in the original requirements list.** Windows ships no system timezone database, so `ZoneInfo("Africa/Lagos")` fails without it. Caught by the `trade_day_key` tests.
- **The repository itself was not moved off OneDrive.** Only the virtual environment was relocated. Moving the working copy mid-session relocates the active workspace, so it belongs at a session boundary. **This must happen before Phase 5**, when the bot first runs continuously and starts writing `bot.db-wal` in a synced folder.

Verified properties of a freshly created database: `journal_mode = wal`, `user_version = 1`, all six tables and four indexes present, `mean_reversion` seeded as `mean_reversion`, `$10,000.00` paper cash, `max_position_pct = 5.0`, and re-opening the same file duplicates nothing.

### Phase 1 — Signal layer

**Deliverables**
- `strategies/base.py` with `Signal`, `BaseStrategy`, and `sma`/`stddev`/`rsi`, transcribed — the math is verified correct (SMA exact; RSI matches Wilder's 70.53 fixture) and must not be "improved".
- The three strategies, plus `registry.py`.
- Static type checking in CI (`mypy` or `ruff`).

**Acceptance**
- `test_indicators.py` pins: SMA on `[1,2,3,4,5]` p3 → `[None,None,2,3,4]`; population stddev on `[1,3,5]` p3 → `1.63299`; RSI on Wilder's 15-close series p14 → `70.53`; flat series → defined behaviour (documented choice, default 50 not 100).
- Every strategy returns `hold` below its warmup needs (no exceptions, no null derefs — the Node code uses unchecked non-null assertions).
- Param validation rejects `slow_period <= fast_period` at read **and** write time, not just write time (F4/F11 hardening).

### Phase 2 — Risk manager

**Deliverables**
- `risk/manager.py`: per-asset exposure (F4), mark-to-market daily drawdown evaluated every iteration (F2), single metric-row writer (F15), local-day boundary (F18), mode-scoped pause (F5).

**Acceptance** — `test_risk_invariants.py`, property-based where practical:
- Per-asset USD exposure never exceeds `max_position_pct × equity`, even across N consecutive buy signals.
- Drawdown triggers on **unrealized** loss, with no sell ever executed.
- `starting_equity <= 0` is impossible (construction rejects it — F3).
- Reset produces a state in which the next evaluation does not re-trip (F5).
- A paused engine rejects orders from every entry point, including a forced tick.

### Phase 3 — Execution adapters + engine

**Deliverables**
- `execution/paper.py`: transactional, weighted-average cost basis (F16), fee on filled notional (F20), rejection logged both sides (F21).
- `execution/backtest.py`: next-open fills (F8), fee-inclusive cost basis (F9), corrected drawdown metric (F10), results in their own table (F24).
- `execution/live.py`: raises `NotImplementedError` behind an explicit guard; records nothing (F6).
- `engine.py`: per-strategy isolation (F11), param-derived history (F12), stops always run (F13), synthetic data blocks trading (F17).

**Acceptance**
- `test_backtest.py`: identical inputs → byte-identical `summary` (determinism, tested against a committed candle fixture); a flat market round trip returns exactly `-2 × fee`, not `-1 × fee` (F9); a buy never fills at the close that signalled it (F8).
- Engine test: a strategy whose `analyze` raises does not prevent the remaining strategies from being evaluated, and does not propagate.
- Paper test: partial exit then re-entry yields correct weighted-average PnL.

### Phase 4 — FastAPI service + UI wiring

**Deliverables**
- `api/routes.py`: all 14 endpoints with the §4.3 shapes; loopback bind; `Origin` check on state-changing routes; `LIVE_MODE_SECRET` required.
- `main.py` serving `ui/dist` with SPA fallback.
- `ui/vite.config.ts`: dev proxy `/api` → `http://127.0.0.1:8000`.
- Remove the retired TypeScript backend (`server.ts`, `src/bot/**`) **after** the UI is verified against Python.

**Acceptance**
- `test_api_contract.py` drives every endpoint and asserts response keys/types against the §4.3 contract.
- Manual: each of the six UI views (Overview, Strategies, Backtest, Logs, Settings) loads and mutates state against the Python backend with no UI changes beyond the proxy.
- `curl` from another machine on the LAN is **refused** (loopback bind verified).

### Phase 5 — Paper soak (gate to the live milestone)

**Deliverables**
- Run the bot in paper mode for a fixed duration on live Coinbase data.
- A written soak report: signals fired, orders filled, kill-switch behaviour, any F-class regressions observed, and the equity curve.

**Acceptance**
- No unhandled exceptions, no orphaned orders, no balance drift (reconstructed ledger matches stored balances to the cent).
- Kill switch demonstrably trips on a real mark-to-market breach, then stays tripped until reset.

**Paper is done when this soak is clean.** Live trading is a separate plan: exchange signing, balance sync from the exchange (never the local ledger), order/fill reconciliation, per-order notional caps, and an idempotency key on every submission.

---

## 6. Testing strategy

| Layer | What it pins | Why |
|---|---|---|
| Indicator fixtures | Exact numeric outputs on hand-checked series | The math is currently correct; a port must not drift |
| Risk invariants (property-based) | Exposure caps, kill-switch arming, pause semantics | This is where money-losing bugs live (F2–F5) |
| Backtest determinism | Same input → same output, against a committed fixture | Guards F8/F9/F10 and prevents fabricated confidence |
| API contract | Response shape per §4.3 | The UI is preserved only if the contract holds |
| Soak | Whole-system behaviour over time | Catches ordering/race bugs that unit tests cannot |

Explicitly **not** a goal: testing the strategies' *profitability*. Nothing in this milestone can establish that, and the current backtest cannot be trusted to (F8–F10, F17).

---

## 7. Operational notes

- **Move off OneDrive before Phase 0.** This repo currently lives at `C:\Users\ogunr\OneDrive\Documentos\GitHub\kestrel-trade-python`. Two concrete problems: (a) SQLite in WAL mode writes `bot.db-wal` / `bot.db-shm` continuously and a sync client copying them mid-write is a documented corruption vector; (b) a `.venv` would add tens of thousands of small files to the sync set. Target: `C:\kestrel-trade\`. Keep the GitHub remote for history; add `bot.db*`, `.venv/`, `ui/node_modules/` to `.gitignore`.

  **Partially resolved (Phase 0):** the virtual environment is at `%LOCALAPPDATA%\KestrelTrade\venv`, outside OneDrive, so dependency installs and byte-code caches never enter the sync set. The repository itself still sits under OneDrive; only source files live there, which is sync-safe while nothing is running. **Relocate the working copy before Phase 5** (the first continuous run) and before any `bot.db` is created here. `KESTREL_DB_PATH` can point the database at a local folder in the meantime, which is a valid stopgap.
- **Loopback only.** `127.0.0.1:8000`. The Node build's `0.0.0.0` bind is the single largest security deviation (F7).
- **`LIVE_MODE_SECRET` is required, and absence is a startup warning**, not a silent downgrade (F7).
- **No secrets in the DB.** The Node build got this right — keep it; credentials live only in `.env`.

---

## 8. Open questions

1. **`mean_reversion` stop-loss (F14):** give it the shared stop/target handling, or document the absence? *(Recommendation: give it, for parity with the other two.)*
2. **Adding to positions (F4):** is pyramiding ever wanted? *(Recommendation: no for this milestone — one position per asset, full stop.)*
3. **Synthetic fallback (F17):** keep it as a UI-only demo aid, or remove entirely? *(Recommendation: keep for chart display, hard-block orders — this is already the Phase 3 acceptance criterion.)*
4. **Local day boundary (F18):** hard-code `Africa/Lagos`, or make it a `bot_config` setting? *(Recommendation: setting, defaulting to the host zone.)*

---

*Audit method: all findings are from reading the source at commit `e87ec0c`, except F1 and F3, which were reproduced by replicating `core/db.ts`'s migration-then-seed sequence in Python's `sqlite3`. The Node app was not executed — `npm install` stalled on dependency fetch and `better-sqlite3` requires a C++ toolchain absent on this machine.*