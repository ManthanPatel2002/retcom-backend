# Retcom Paper Trading Platform — Architecture (DRAFT, waiting for approval)

Status: **proposal, 2026-12-05.** No code until it is approved. Companion docs: [PLAN.md](PLAN.md),
[REFERENCE-ANALYSIS.md](REFERENCE-ANALYSIS.md), [SMARTAPI-NOTES.md](SMARTAPI-NOTES.md).

Knowledge used (`stock-market/knowledge/`): order-types, margin-rules, taxes-and-costs,
rules-data-spec, fo-rules, trading-hours-and-sessions, brokers/{fno-on-brokers, order-lifecycle,
technology-architecture, funds-and-ledger}, commodity-derivatives, currency-derivatives,
corporate-actions, 14-derivatives/{option-pricing-models, oi-and-option-chain-analysis},
18-market-microstructure/liquidity-spread-slippage, 24-algo-trading/execution-and-backtest-infrastructure,
17-quant/{strategy-evaluation-metrics, robustness-testing}, 05-technical-analysis/evidence-and-backtesting.
The ChatGPT plan (shared link) was also read. Its core ideas match this design: one engine for backtest,
replay and paper; an immutable ledger; adapters per asset class; and signals kept separate from execution.

**Hard rule: no real-money orders, ever.** No code path calls a broker order, GTT or convert
endpoint. A test enforces this (SMARTAPI-NOTES §intro).

---

## 1. Principles
1. **One simulation core** (`retcom_market.sim`): pure, deterministic, with no I/O. It holds the order
   state machine, fill model, charges, margin, settlement and corporate actions. The backtester, the
   replay runner and the live paper engine all call it. Only the *clock* and the *market-data
   source* change between them.
2. **Event-sourced ledger.** Orders, fills, cash and margin movements are append-only events.
   Positions and balances are projections that can be rebuilt from events at any time.
3. **Dated rules.** Lot sizes, charges, margins %, session times, holidays and square-off times
   come from the effective-dated rules table (`rules-data-spec.md`), read with `as_of`. Nothing is
   hard-coded.
4. **Signals ≠ orders.** Strategies and the Advisor emit *intents*. The risk engine (the existing
   `advisor/risk.py`, extended) approves, sizes or vetoes them. Only then does the OMS create an order.
5. **Pluggable data source.** `MarketDataSource` has SmartAPI live, SmartAPI historical, Parquet
   replay and synthetic implementations. Swapping to a licensed feed later is just a new adapter.
6. Project rules apply: Decimal money with a currency code, UTC storage, Pydantic/zod validation, argon2id,
   HttpOnly cookies, CSRF, no PII in logs, mypy and TS strict, and tests for every rule.

## 2. Repo split (default kept, with one clarification)
| Repo | Owns |
|---|---|
| `stock-market/` | SmartAPI adapter, market-data service (WebSocket, candles, instrument sync, backfill), **`sim` core library** (fills, charges, margin, settlement, corp actions), strategy engine, backtest engine + batch runner, the daily improvement loop, and the Advisor (existing). DB schemas `md`, `research`. |
| `backend/` | Users and auth, **the paper-trading engine service** (the stateful OMS that runs the `sim` core on live ticks), the REST + WebSocket API, and reports. DB schemas `app`, `paper`. |
| `frontend/` | The web app. |

**Clarification (the one change from the brief's default):** the *rules* of the paper engine (fill, charges,
margin, settlement) live in `stock-market/sim` and not in backend. The brief requires the backtest to use
**the same** logic, and backend already imports `retcom_market` as a library (DECISIONS 2026-12-04).
Backend owns the *state* (accounts, orders, DB, API). It does not own a second copy of the rules.

## 3. Runtime processes (single machine: 12 cores, **6 GB RAM**, Docker)
```
                 ┌────────────── stock-market ───────────────┐
SmartAPI WS ───► │ md-service  (asyncio)                     │──► Postgres/Timescale (md.*)
SmartAPI REST ─► │  session · subscriptions · candle builder │──► Redis pub/sub  "tick.<token>", "bar.1m.<token>"
                 │  instrument sync · backfill · limiter     │
                 └───────────────────────────────────────────┘
                                   │ Redis
             ┌─────────────────────┼─────────────────────────────┐
             ▼                     ▼                             ▼
   backend: paper-engine     backend: api (FastAPI)        stock-market: jobs (systemd timers)
   single writer per account  REST + WS fan-out (conflate    EOD sync · backtests (process pool)
   matches orders on ticks    250 ms) · auth · reports       rank/promote · advisor runs
             │                                                   │
             └──────────────► Postgres (paper.*, research.*) ◄───┘
```
- **Redis (new dependency):** tick fan-out between processes, the shared rate limiter, quote cache
  (latest snapshot per token) and idempotency keys. Postgres LISTEN/NOTIFY can't carry thousands of
  ticks per second. Kafka/NATS is too heavy for one machine. *Needs your OK (decision D2).*
- **paper-engine** is a single asyncio process. Order matching is serialised per account, so
  there are no race conditions on margin or cash. It restarts from the DB (open orders + projections).
- Memory budget (6 GB): Postgres 1.5 GB, Redis 256 MB, md-service 300 MB, engine 300 MB, API 300 MB,
  backtest pool **≤ 2.5 GB in total** (workers = min(cores−2, RAM/400 MB) ≈ 6). The batch runner
  reads columnar Parquet with memory-mapping, so it never loads every symbol at once.

## 4. Market data service (`stock-market/src/retcom_market/md/`)
### 4.1 Session
`AngelSession`: TOTP login (pyotp), holds the jwt, refresh and feed tokens in memory only (never in the DB
or logs). Scheduled login at 08:30 IST. Refresh on 401/403/TokenException, then full re-login.
Logout at 23:59. A health endpoint exposes state (no secrets). One session per client code, shared
by every process through a small "session broker" in md-service. Other processes ask it over Redis
for REST calls, which keeps the rate limit in one place.

### 4.2 Instrument master sync (08:15 IST daily, plus on demand)
Download OpenAPIScripMaster.json → validate each row (Pydantic) → normalise the scaling for each
`exch_seg` → upsert `md.instruments` (SCD-2: `valid_from`/`valid_to` per token, so lot-size changes
keep their history) → retire missing tokens (never delete) → derive `md.underlyings` and the
expiry calendar. Also: the intraday-allowed list plus multipliers (MIS leverage), and cautionary
scrips (ASM/GSM/T2T flags). It cross-checks lot sizes against the dated rules table and alerts on any mismatch.

### 4.3 Live ticks
- Up to 3 WebSocket connections × 1000 tokens. A **subscription manager** with priorities:
  P0 open positions + pending orders → P1 symbols open in the UI (chain or chart) → P2 the
  watchlists → P3 strategy and paper-deployment universes → P4 the default universe (NIFTY 500 cash, index and
  MCX near-month futures, index options ATM ±15 strikes for the 2 nearest expiries).
  When the budget is full, the lowest priority drops first. Mode: SnapQuote (depth + OI) for P0–P2,
  Quote for the rest.
- A binary decoder (from SMARTAPI-NOTES §4) turns packets into `Tick` (Decimal prices, UTC ts), with
  property tests on fixed byte fixtures.
- Validation: drop ticks with a non-monotonic sequence, a price outside the circuit band ×1.05, or a
  timestamp outside the session ±5 min. Count the drops (as metrics).
- Reconnect with backoff, then re-subscribe and mark the gap. If a subscribed liquid token is silent
  for more than 10 s in its session, raise a staleness alert. The paper engine **refuses fills on stale
  quotes** (older than 5 s by default, configurable).

### 4.4 Candle builder
1-minute OHLCV(+OI) candles per token, built from the LTP and cumulative volume (volume is the
difference of the day-volume field). Candles close on the wall clock with a 2 s grace period. Higher
timeframes are rolled up from 1-minute candles (continuous aggregates). At EOD the day's 1-minute
candles are **reconciled** against `getCandleData`, and the official ones replace ours (logged).

### 4.5 Historical downloader and cache
- A token-bucket limiter for each endpoint with the s/min/hr windows (SMARTAPI-NOTES §6), stored in Redis.
- Chunking by the max-days table. Resumable (a `md.backfill_jobs` cursor). Idempotent upserts.
- Local cache: Postgres is the truth. A **Parquet export** (per symbol per month,
  `stock-market/data/parquet/`, git-ignored) feeds the backtester for fast, memory-light reads.
- **F&O recorder:** before each expiry, and daily at EOD, pull 1-minute candles + OI for every contract
  in the P4 universe, because expired contracts can't be fetched later.

### 4.6 Data volume and storage choice
- Per day: about 3000 tokens × 375 min ≈ 1.1 M 1-minute rows (MCX adds about 70k). About 270 M rows per year.
- Raw ticks: we store **only** P0/P1 tokens plus NIFTY/BANKNIFTY ATM ±5 (about 15–20 M rows/day), and keep
  them **30 days**, for replay and fill audits. Everything else stays as candles.
- **Recommendation: TimescaleDB** (the PG17 image `timescale/timescaledb`). We get hypertables, native
  compression (about 10–20× on candles; needed on a 6 GB / 380 GB-free box), continuous aggregates
  (5m/15m/1h/1d), and retention policies with a single command. Plain declarative partitioning
  would need us to hand-build compression, rollups and retention. *Decision D1.* Fallback if you
  say no: monthly range partitions plus our own rollup jobs.

## 5. Paper-trading engine
### 5.1 Instruments and segments
`Instrument{token, exchange(NSE|BSE|NFO|BFO|MCX|CDS), segment(EQ|FUT|OPT|COMFUT|COMOPT|CURFUT|CUROPT),
symbol, underlying, expiry, strike, option_type, lot_size, tick_size, multiplier, price_unit,
settlement(cash|physical|devolve_to_future), freeze_qty, currency='INR'}`. Here `multiplier` covers MCX
quotes per unit vs lot (for example gold per 10 g × lot 1 kg) and currency lots (USD 1000).

### 5.2 Orders (from the reference + order-types.md)
| Feature | Supported |
|---|---|
| Types | MARKET, LIMIT, SL (stop-limit), SL-M, **TTL / auto-limit** (tracks LTP by a set offset, reprices on each tick until filled or expired) |
| Validity | DAY, IOC; **AMO** (queued, released at the session open) |
| Products | **CNC** (delivery equity), **MIS** (intraday, all segments), **NRML** (F&O/MCX/CDS carry-forward) |
| Attached exits | Target (price or %), Stop (fixed price or %, **trailing** with trail-by step) → engine-managed OCO children |
| Bracket / Cover | Bracket = entry + target + SL (OCO). Cover = market/limit entry + compulsory SL. Both MIS only |
| GTT | single trigger and **OCO**, valid up to 1 year, creates a normal order when triggered |
| Baskets / multi-leg | **ISO** (independent legs) and **COMB** (all-or-none; margin uses the hedge benefit) |
| Modify / cancel | price, qty, trigger, product (pending only); cancel one or all |
State machine: `NEW → VALIDATED → OPEN → (TRIGGER_PENDING) → PARTIAL → FILLED | CANCELLED | REJECTED | EXPIRED`.
Every transition is an event with a reason. A client idempotency key is required on every order.

**Pre-trade validation** (a rejection always gives a reason): session open for that segment (with holidays),
tick-size multiple, lot multiple, ≤ freeze qty (or auto-slice), price inside the circuit/price band
(fat-finger ±X% of LTP), MIS allowed (intraday list), T2T/ASM/F&O-ban flags, expiry-day cut-offs,
sufficient margin or cash, the risk engine (per-account limits), and quote freshness.

### 5.3 Fill model (`sim.fills`; the same code in backtest, replay and paper)
- **Quote mode** (live/replay with depth): a market BUY walks the **ask** book (best-5), and a SELL walks
  the bid. Partial fill up to the visible quantity at each level. Any remainder rests as a LIMIT at the
  last level (IOC cancels it). Latency is a configurable 250 ms (the order sees the quote *after* the latency).
- **Limit:** a buy fills when ask ≤ limit, at min(limit, ask). Passive conservatism: if the limit
  equals the bid (resting), it fills only when LTP trades *through* the limit (no queue-position
  optimism).
- **Stops:** trigger on LTP crossing the trigger. SL-M then fills as market. SL becomes a limit.
  A gap through the trigger fills at the worse price.
- **LTP-only mode** (tokens without depth, and bar backtests): price = LTP ± half the estimated
  spread (from `liquidity-spread-slippage.md`, by instrument class and liquidity bucket) + slippage
  bps. Bars: the existing conservative rules in `advisor/paper.py` (stop before target in the same bar,
  gap at the open, …) move into `sim.fills.bar_rules`.
- No fill if the quote is stale, the price is locked at a circuit (no opposite side), or the market is closed.
- Every fill records: the reference quote, slippage vs mid, latency, and depth consumed (for audits
  and calibration).

### 5.4 Margin model (`sim.margin`)
| Position | Block |
|---|---|
| CNC buy | 100% value + charges. Sale proceeds usable intraday (T+1 for withdrawal) |
| MIS equity | value ÷ Angel's per-scrip intraday multiplier (from `nseIntraday`), with a minimum VaR+ELM floor (20%) |
| Long option | premium + charges |
| Futures / short options | **SPAN-like estimate** + exposure from dated per-underlying parameters. Hedged baskets get spread benefit (vertical/calendar offsets) |
| MCX / CDS | exchange-% estimate per contract from the rules table |
| Stock F&O in expiry week | delivery margin add-on (10% → 20% → 35%… from fo-rules, **[Changes often]**) |
- MTM is recomputed on every tick for open positions. If available margin goes below 0, new
  orders are blocked. Below −X% (configurable), the engine **auto squares-off** the largest losing MIS
  first (mirrors the broker RMS, fno-on-brokers §4).
- **Calibration:** a daily job sends a sample of positions to Angel's `margin/v1/batch` and fits the
  per-underlying estimate parameters. It stores the error stats. The order window shows "Broker
  margin (Angel)" next to our estimate on demand. **Backtest and paper both use the estimate model**,
  which gives exact parity. *Decision D3.*

### 5.5 Charges and taxes (`sim.charges`, extends `advisor/costs.py`)
Per fill, from the dated rules table and a **broker profile** (default "angelone", values from
angelone.in/list-of-charges, **[Changes often]**, checked at Phase 2 start): brokerage, STT
(delivery both sides; intraday sell; options sell on premium; **exercised ITM on intrinsic**),
CTT (MCX non-agri futures sell, options sell), exchange transaction charges per exchange and
segment, SEBI fee, stamp duty (buy side), IPFT, GST 18% on (brokerage + txn + SEBI), DP charge on
a CNC sell day, and auto-square-off fee (MIS). Currency: no STT/CTT. Tax (STCG/LTCG/business income)
is a **report-time estimate only** (`trading-income-tax.md`), never deducted from the ledger.
Each charge is stored as its own row, so reports can break it down.

### 5.6 Sessions, holidays, square-off (rules table; defaults below, all configurable)
| Segment | Session (IST) | MIS auto square-off (default, broker-specific **[Verify Angel]**) |
|---|---|---|
| NSE/BSE cash | 09:15–15:30 (pre-open 09:00–09:08; CAS 15:30–15:40 for F&O stocks from 7 Dec 2026) | 15:15 |
| NFO/BFO index | 09:15–15:30 | 15:25 |
| NFO stock derivatives | 09:15–15:45 (from 7 Dec 2026) | 15:25 |
| CDS | 09:00–17:00 | 16:45 |
| MCX non-agri | 09:00–23:30 / 23:55 (US DST) | 23:00 / 23:25 |
- Exchange holiday calendars per segment (MCX evening sessions can differ). Muhurat and special
  sessions are entered as dated rows.
- Square-off = engine-generated market orders, tagged `AUTO_SQOFF`, with the fee applied.
- In the CAS phase, paper orders on F&O stocks between 15:30 and 15:40 fill at the official close
  (taken from the EOD candle). This is a simplification and is documented.

### 5.7 Expiry and settlement (`sim.settlement`, runs at the segment close on expiry day)
| Contract | Paper treatment |
|---|---|
| Index options (NFO/BFO) | Cash-settled: ITM long gets credited (FSP − K)×qty; short gets debited; OTM expires worthless. **FSP** = 15:00–15:30 VWAP of the underlying (from Dec 2026), approximated from our 1-minute candles, and replaced by the official value when imported **[Changes often]**. STT on exercise |
| Index futures | Final MTM at FSP, then closed |
| Stock options / futures | **Physical**: ITM long call / short put → a CNC **buy** of underlying × qty at the strike (or at FSP for futures). ITM long put / short call → a **sell** (needs holdings, otherwise a short-delivery flag + penalty-style debit per broker rules). Delivery margin is checked before expiry. If cash is not enough, the account goes into **debit** and is flagged |
| MCX futures | Cash-settled (energy, …) vs FSP. Physical-delivery contracts are **force-closed before the tender period** starts (dated per contract; paper can't take delivery of goods) |
| MCX options | **Devolve into the underlying futures** position at the strike (ITM, per the MCX rule) |
| CDS futures/options | Cash-settled at the RBI reference rate (manually imported; until then, the last close, flagged as provisional) |

### 5.8 Corporate actions (`sim.corp_actions`)
A table `md.corporate_actions` (ex-date, type, ratio, amount), loaded from official NSE/BSE files by
**manual import** (DECISIONS: no automated NSE scraping) plus SmartAPI master changes. On the ex-date:
split/bonus → adjust holdings qty and avg price; dividend → credit cash on the pay date (estimate:
ex-date + 30 days, configurable); rights → notification only. Backtests use adjusted prices.
F&O contract adjustments come from the new tokens in the master.

### 5.9 Funds and ledger
Each `paper.account` has a starting virtual capital (₹5,00,000 by default). Ledger entry types:
deposit/reset, buy/sell value, charge, MTM (F&O daily settlement), premium, settlement, dividend, margin
block/release. Balances = sum of entries (a projection cached per account). "Reset account" =
a closing event + a fresh opening deposit (history is kept).

## 6. Database (PostgreSQL 17 + TimescaleDB). Schemas, owners and main tables
Conventions: `id` = bigint identity (UUID for client-facing order ids), money = `NUMERIC(20,4)`
plus a `currency CHAR(3)`, times = `timestamptz` (UTC), every table has `created_at`. Events are append-only.

**app** (backend): `users` (email, argon2id hash, role, status), `sessions` / `refresh_tokens` (hashed,
rotating, revocable), `login_attempts`, `user_settings`, `audit_log`.

**md** (stock-market): `instruments` (SCD-2), `underlyings`, `expiries`, `trading_calendar`,
`session_rules`, `corporate_actions`, `ticks` (hypertable, 30-day retention), `candles_1m`
(hypertable + compression; continuous aggregates `candles_5m/15m/1h/1d`), `oi_1m`, `option_chain_snap`
(1-minute snapshot per chain: LTP, bid/ask, IV, Greeks, OI), `backfill_jobs`, `data_quality_events`.

**paper** (backend): `accounts` (owner user, kind = manual|advisor|deployment, capital, broker_profile,
risk_config), `watchlists`, `watchlist_items`, `orders` (current state), `order_events`, `fills`,
`trades` (a round-trip view), `positions` (projection), `holdings` (CNC projection), `ledger_entries`,
`margin_snapshots`, `charges` (one row per component), `pnl_daily` (per account per day), `baskets`,
`basket_legs`, `gtt_rules`, `settlement_events`, `risk_events`.

**research** (stock-market): `strategies` (template), `strategy_versions` (immutable: code hash +
params JSON + data window), `backtest_runs` (version, dataset hash, costs/fill config, seed),
`backtest_trades`, `backtest_metrics` (IS/OOS/WF folds), `rankings` (daily), `deployments`
(version → paper account, state: shadow|paper|paused|retired), `promotion_decisions` (before/after
metrics, gate results, reason). The existing `advisor` tables (recommendations, rec_events, changes…)
stay. Recommendations link to `paper.orders` through `signal_id`.

Migrations: each repo keeps its own Alembic env and version table per schema (the established pattern
for `news`). Timescale objects are created in the `md` migrations.

## 7. Strategy engine (`stock-market/src/retcom_market/strategy/`)
```python
class Strategy(Protocol):                 # code: a registered template
    name: str
    params_model: type[BaseModel]         # Pydantic, extra="forbid", ranges for grid/random search
    timeframe: Timeframe                   # 1m|5m|15m|1h|1d
    universe: UniverseSpec                 # e.g. NIFTY200 cash, NIFTY ATM±2 weekly options, MCX GOLD fut
    def features(self, ctx) -> FeatureSpec # indicators (existing indicators.py), fundamentals, news flags
    def on_bar(self, ctx, bar) -> list[Intent]   # entry/exit intents only, never orders
```
- An `Intent` has: side, instrument (or an option selector like "ATM+1 CE nearest weekly"), entry type,
  entry/stop/targets, time stop, invalidation, sizing rule (risk % of equity / fixed lots / ₹
  investment), product, and reason codes.
- Inputs: technical (indicators.py, regime.py), fundamental (fundamentals.py, point-in-time
  only), news (news schema tags, `newscheck`), and options analytics (options.py).
- **Variants:** `template × param grid/random sample` → each is a hashed `strategy_version`.
  "Thousands of strategies" = for example 30 templates × 100–300 parameter sets each. The count of
  variants tried is logged (needed for the deflated Sharpe).
- No look-ahead: the engine feeds only closed bars. Features come from a point-in-time store. A test
  injects future data and asserts that the signals don't change.

## 8. Backtest engine (`stock-market/src/retcom_market/backtest/`)
- **Event-driven** over 1-minute or higher bars from the Parquet cache. It uses `sim.*` for orders, fills
  (bar mode or quote mode when we have recorded depth), charges, margin, settlement and corp actions.
  This is the same code as paper; the paper engine is just `sim` + live clock + live quotes.
- Speed: indicators precomputed with vectorised numpy/polars per symbol, then an event loop in
  pure Python over signals (not every bar) where possible. Target: ≥ 1 strategy-year (one symbol,
  daily bars) in < 1 s; 1-minute intraday runs are slower.
- **Batch runner:** a process pool (≈6 workers, RAM-capped). Jobs are kept in `research.backtest_runs`
  (resumable). Results are written in bulk.
- **Two-stage daily search (decision D4):** Stage A runs a fast vectorised *screen* of all variants on
  signal returns with a cost haircut (ranking only, nothing reported or promoted). The top ~5% go to
  Stage B, the full event-driven engine with the `sim` core. **Every number shown or used for
  promotion comes from Stage B.**
- Validation: anchored walk-forward (for example train 2y / test 6m, rolling), a final untouched OOS
  holdout (≥ 30% of history, per strategy-evaluation-metrics gate 3), regime splits, parameter-plateau
  check, Monte Carlo trade reshuffle, **deflated Sharpe** and **PBO** (robustness-testing.md).
- Metrics (per fold and overall): CAGR, total return, win rate (Wilson CI), expectancy (₹ and R),
  profit factor, Sharpe (SE), Sortino, max drawdown, MAR, time under water, trade count, avg hold,
  exposure, turnover, charges, slippage.
- Options without real history: **synthetic-price backtests** (Black-76 on the underlying with VIX/IV
  surface) are allowed for *research* but are **never promoted** on synthetic evidence alone. Promotion
  needs recorded real prices (or shadow paper) (SMARTAPI-NOTES §10.2).

## 9. Daily self-improvement loop (systemd timers; times IST)
| Time | Job |
|---|---|
| 08:15 | Instrument master sync, holidays/rules check, corp actions due today |
| 08:30 | SmartAPI login, subscription plan, paper-engine warm start |
| 15:45 / 17:15 / 23:59 | Segment closes: square-off already done; settlement on expiry days; `pnl_daily` per account |
| 16:30 | EOD data: reconcile today's candles with getCandleData, F&O recorder pull, Parquet export |
| 18:00 | **Backtest cycle:** Stage A (all active variants + new mutations) → Stage B (top N) → metrics |
| 21:00 | **Rank and decide:** apply the gates (strategy-evaluation-metrics §4: in-sample, OOS, robustness, Monte Carlo). Pass + not deployed → **shadow paper deployment** (own paper account). Shadow ≥ 30 trades or 3 months and inside the backtest 90% CI → "paper-active". Rolling 30-trade expectancy < 0 or DD > 1.5× the backtest 95th pct → **auto-pause → retire** |
| 21:30 | Report + notification. Every promote/retire/param change writes `promotion_decisions` + `changes` with before/after metrics. Rollback with `research deploy rollback <id>` |
- Caps: the maximum number of concurrent deployments (default 20) keeps the live-token budget (§4.3) and
  CPU in bounds. Mutation (new variants) is bounded per day and logged, so the variant count
  for the deflated Sharpe stays honest.
- Nothing changes silently. This matches the Advisor change loop (stock-market ARCHITECTURE §9).

## 10. Financial Advisor integration
- Advisor recommendations (`advisor rec submit`, after the risk veto) are published as Intents →
  an **advisor paper account per style** (intraday / swing / positional / options), through the same OMS.
  This replaces the bar-replay tracker for live tracking. The replay tracker stays for history.
- The outcome of every recommendation (filled or not, slippage, P&L, R, MAE/MFE) flows back to `perf.py`
  and the performance-reviewer agent. Rejected or unfilled recs are tracked too (no selection bias).
- The existing phase gates (stock-market ARCHITECTURE §11) read paper results from `paper.*`.

## 11. API (backend, `/api/v1`, all endpoints auth-required unless marked public)
`auth/*` (register: off by default and invite-only; login, refresh, logout, me) · `instruments/search` ·
`quotes/{token}` · `candles` · `option-chain/{underlying}/{expiry}` · `watchlists/*` ·
`accounts/*` (funds, ledger, reset) · `orders` (place/modify/cancel/cancel-all, idempotency key) ·
`gtt/*` · `baskets/*` (+ payoff calc) · `positions` · `holdings` · `trades` · `reports/{dashboard,
daywise,tradebook,charges,tax-estimate}` · `strategies/*`, `backtests/*`, `deployments/*` (read +
admin actions) · `advisor/recs`.
**WebSocket `/ws`** (cookie auth + origin check): channels `quotes` (conflated to 250 ms per token),
`orders`, `positions`, `funds`, `alerts`. Server-side authorization on every account id. Payload and
pagination limits. Secure headers (CSP, HSTS, frame-ancestors none). CORS allowlist. Rate limits on auth
and order endpoints.

## 12. Web app screens (frontend)
Layout follows the reference *functionally* (left watchlist, main area, bottom positions panel) with
our own design.
1. Login. 2. **Dashboard** (today + 30-day summary, equity curve). 3. **Watchlists** (several; search
all segments). 4. **Chart** (TradingView *lightweight-charts*, Apache-2.0; indicators computed
server-side from our candles; bar replay). 5. **Option chain** (OI, ΔOI, vol, IV, LTP, Greeks, PCR, max
pain, depth selector, B/S per strike). 6. **Order window** (all types and products from §5.2, target/SL/trailing,
qty by lots or by investment or by risk %, our margin + charges preview + broker margin).
7. **Bottom panel:** Positions / Pending orders / Day's history, with live P&L. 8. **Holdings**.
9. **Order book** and **Trade book**. 10. **Funds** (ledger, reset). 11. **Reports** (day-wise, trade history,
charges breakdown, tax estimate, CSV export). 12. **Strategy builder** (multi-leg, payoff chart, max P/L,
breakevens, ISO/COMB execute) + **Baskets** + **GTT**. 13. **Market watch / screeners** (gainers/losers,
options analyzer). 14. **Strategy lab** (variants, backtest results, leaderboard, deployments,
promotion log). 15. **Advisor** (recs and their paper outcomes). 16. Settings.
State: TanStack Query + zod schemas generated from the OpenAPI spec. Live updates over one WebSocket.

## 13. Security and ops
Secrets only in `.env` (SmartAPI, DB, Redis, JWT keys), all `SecretStr`. Tokens are never logged. Logs mask
client code. The CI grep forbids order endpoints. Backups: nightly `pg_dump` of `app`, `paper` and `research`
(md can be rebuilt). Monitoring: tick lag, drop counts, stale tokens, limiter 403s, engine queue depth,
backtest queue. A daily data-quality report.

## 14. Decisions needed (recommended option first)
- **D1** TimescaleDB image (recommended) vs plain partitioning.
- **D2** Add Redis (recommended) vs a Postgres-only design (slower, more limited live fan-out).
- **D3** Margin: our estimate model in both backtest and paper + daily calibration against Angel
  (recommended) vs Angel's margin API in paper (more accurate, but breaks parity and needs extra API calls).
- **D4** Two-stage search (fast screen → full engine; recommended) vs full engine for every variant
  (on 6 GB RAM that limits us to a few hundred variants per night).
- **D5** Docs location: `backend/docs/paper-trading/` (the workspace root is not a git repo).
- **D6** Historical F&O data: record our own from now + synthetic research only (recommended, free) vs
  buy a vendor dataset (costs money; your call).
- **D7** Users: single user (you) + invite-only registration until public launch (recommended).
