# Paper Trading Platform — PLAN (waiting for approval)

Design: [ARCHITECTURE.md](ARCHITECTURE.md). Each phase is tested and working before the next one starts.
After each phase: tests + ruff + mypy (Python), tsc + oxlint (web) → update each repo's NOTES.md →
tick the boxes here. **No real orders, ever.**

Legend: `SM` = stock-market, `BE` = backend, `FE` = frontend.

Legend: [x] done · [~] partly done (see Status notes below) · [ ] not started.

## Status notes (2026-12-05)
- `.env.example`: backend done; stock-market keys (ANGEL_API_KEY, ANGEL_CLIENT_CODE, ANGEL_PIN,
  ANGEL_TOTP_SECRET, ANGEL_CLIENT_PUBLIC_IP, REDIS_URL, MD_DATA_DIR) still to add by hand.
- Master sync: parse/scale/link/deactivate-missing done; SCD-2 history, intraday list and
  cautionary flags are fetched by the client but not stored yet.
- Candles: 1m builder + gap flags + roll-ups + hist repair done; Timescale continuous aggregates
  and the EOD reconcile job not yet.
- md migration 0003: instruments, candles_1m/1d, chain_snapshots, sync_state (hypertables +
  compression). Calendar/session rules/charges live in `sim/defaults/paper_rules.toml` (dated).
- Margin: model done; daily calibration job vs Angel's margin API pending (Phase 6 timer).
- Charges: all components done; tax estimate report pending (Phase 3 reports).
- Phase 3 endpoints: done except strategies/backtests/deployments/advisor (Phases 5-6), tax-estimate
  report and OpenAPI snapshot test. Legacy `/api/instruments` POST + `/api/quotes` are still unauthenticated
  (pre-existing; decision pending).
- [Verify] items + live check: need your `.env` (`python -m retcom_market.md check`).

## Phase 0 — Groundwork
- [x] Docker: Postgres 17 → TimescaleDB image (D1), add Redis (D2). Memory limits per container (6 GB box).
- [~] `.env.example` keys for SmartAPI, Redis, JWT (no values). Settings classes with `SecretStr`.
- [x] New pinned deps (each one audited with pip-audit/npm audit): `pyotp`, `websockets`, `redis`, `polars`,
      `pyarrow`, `argon2-cffi`, `pyjwt`; FE: `@tanstack/react-query`, `zod`, `lightweight-charts`,
      `react-router`. (We don't use the SmartAPI SDK. We write our own small client to control headers, limits and Decimal.)
- [x] CI guard test: fail if any broker order/GTT/convert endpoint string appears in the code.
- **Test:** containers healthy; settings load and redact secrets in `repr`.

## Phase 1 — SmartAPI data layer + DB (SM)
- [x] `md.client`: auth (TOTP), refresh, logout, headers, response envelope validation, typed errors.
- [x] Central rate limiter (s/min/hr windows, Redis-backed) + 403/429 backoff.
- [~] Instrument master sync (SCD-2, per-segment scaling, retire missing) + intraday list + cautionary flags.
- [x] WebSocket client: binary decoder, ping every 30 s, reconnect + re-subscribe, subscription manager with
      priorities and the 3×1000 budget, staleness detection.
- [~] Candle builder (1m) + continuous aggregates; EOD reconcile against getCandleData.
- [x] Historical downloader (chunking, resumable jobs, Parquet export) + F&O recorder.
- [~] Migrations: `md` schema (instruments, calendar, session rules, ticks, candles, OI, chain snapshots,
      corporate actions, jobs). Dated rules: session times, holidays, square-off times, charges (Angel profile).
- [ ] Verify the **[Verify]** items in SMARTAPI-NOTES (scaling, depth flag, CDS WebSocket, expired history, data depth)
      and update the notes.
- **Tests:** decoder on byte fixtures (all modes, currency scaling), limiter windows, master parsing
  edge cases, candle builder (volume deltas, gaps, late ticks), backfill chunking + resume, no-secret logging.
  **Live check (needs your `.env`):** log in, sync the master, stream NIFTY + 1 option + 1 MCX + 1 CDS token for
  5 minutes, and backfill 1 symbol.

## Phase 2 — Simulation core + paper engine (SM `sim`, BE engine)
- [x] `sim.orders`: state machine, validation (tick, lot, freeze, band, session, MIS allowed, flags).
- [x] `sim.fills`: quote mode (depth walk, partials, latency), LTP mode, bar mode (moved from `advisor/paper.py`).
- [x] Attached exits: target, fixed/trailing SL, OCO; bracket, cover, TTL, AMO, IOC, GTT (single/OCO), baskets ISO/COMB.
- [~] `sim.margin` (estimate model + hedge benefit + expiry-week add-on) + calibration job vs Angel's margin API.
- [~] `sim.charges` (all components per segment, extends `costs.py`) + tax estimate report.
- [x] `sim.settlement`: square-off, expiry (index cash, stock physical, MCX devolve/force-close, CDS cash), corp actions.
- [x] BE: `paper` schema migrations; engine service (single writer, warm start from the DB, tick-driven matching,
      MTM, RMS auto square-off); ledger projections.
- **Tests:** one unit test per rule (each order type × side × product; partial fills; gaps; stale quote;
  circuit lock; every charge line against worked examples from the knowledge files; margin cases; every
  settlement row in ARCHITECTURE §5.7; split/bonus/dividend); a property test that ledger replay equals the
  projection; and a determinism test (same events → same state).

## Phase 3 — Backend API + live streams (BE)
- [x] Auth: argon2id, short-lived access + rotating refresh in HttpOnly cookies, CSRF, login rate limit and lockout,
      invite-only registration.
- [~] Endpoints from ARCHITECTURE §11 with strict Pydantic (`extra="forbid"`), ownership checks, pagination.
- [x] WebSocket `/ws` with channels and 250 ms conflation; Redis subscriber.
- [x] Secure headers, CORS allowlist, generic errors, payload limits.
- **Tests:** API tests per endpoint (authz: user A can't touch B's account), WebSocket auth, CSRF, rate limits,
  and an OpenAPI snapshot.

## Phase 4 — Web app (FE)
- [x] App shell (left watchlist, main area), routing, login page, account switcher, live status.
- [x] Watchlists, chart (1m/daily + live bar), option chain (+Greeks), order window (exits, AMO, IOC),
      positions, holdings, open orders/order book/trade book (modify/cancel/cancel-all), funds + kill switch,
      day-wise and charges reports, strategy builder (payoff) + basket.
- [~] Still open: chart indicators + bar replay, GTT screen, options analyzer page, bottom panel.
- [x] zod validation of every API/WebSocket payload; no `any`; no `dangerouslySetInnerHTML`.
- [x] Vitest unit tests for decimal money maths + live P&L (8). Component click-through: manual, pending live run.
- **Tests:** component tests (Vitest + Testing Library) for the order window maths and the payoff; tsc + lint;
  a manual click-through checklist.

## Phase 5 — Strategy + backtest engine (SM)
- [ ] Strategy protocol, Intent, option selector, sizing; first templates wrap the existing scanner setups
      (technical-scan playbooks) + options templates (defined-risk spreads) + MCX trend.
- [ ] Event-driven backtester on `sim` + Parquet; batch runner (process pool, RAM cap, resumable).
- [ ] Walk-forward, OOS holdout, regime splits, Monte Carlo, deflated Sharpe, PBO; metrics + report template.
- [ ] Stage A vectorised screen (D4); synthetic-option research mode (clearly flagged).
- [ ] FE: Strategy lab (results, leaderboard, run details).
- **Tests:** parity test (the same orders through the backtest and through paper replay give identical fills,
  charges and P&L); a look-ahead injection test; metric formulas against hand-computed examples; batch resume.

## Phase 6 — Daily loop + Advisor integration (SM + BE)
- [ ] systemd timers for the §9 schedule; promotion gates; deployments → paper accounts; auto-pause/retire;
      versioned changes with before/after metrics; rollback command; daily report.
- [ ] Advisor recs → Intents → per-style advisor accounts; outcomes into `perf.py`; tracking of unfilled recs.
- **Tests:** gate logic on fixture metrics; promotion/retire state machine; an end-to-end test with a fake clock
  over 3 simulated days.

## Final — dry run + guide
- [ ] Full E2E during market hours (or replay of recorded ticks if closed): login → stream → manual orders
      in each segment → advisor rec auto-trade → square-off → EOD → backtest cycle → promotion report.
- [ ] `docs/paper-trading/HOW-TO-RUN.md` (start, stop, add credentials, reset account, read the reports).

## Rough size
About 25–35 working sessions in total. Phases 1, 2 and 5 are the largest. Phase 1 needs your SmartAPI credentials in
`stock-market/.env` for the live checks. Everything else can be built and tested before that with
recorded fixtures.
