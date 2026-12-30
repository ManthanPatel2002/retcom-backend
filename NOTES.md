# Notes
## Done
- 2026-12-29 GET /agents/scoreboard (read-only; logic in stock-market `agents/scoreboard.py`). 407 tests pass, 1 skipped.
- 2026-12-18 market-intelligence merged (PR #4) and deployed; live DB at BE 0012. requirements.lock regenerated: the service venv now holds the stock-market deps (polars, mcp, qdrant-client, fastembed ...) the API imports; pip-audit clean.
- 2026-12-18 market-intelligence (merged PR #4; #6 adds data_quality on the rec detail): /providers, /coverage, /scanner/*, /notifications (inbox, dedup + cooldown, BE migration 0012 NOT applied live), /system/health + /system/jobs (admin), /advisor/calibration, rec-card additive fields (opportunity, votes, calibration, evidence_note), watcher producers, B-05 plain decimals, TRADING_MODE. Next: workspace docs/implementation/FINAL_REPORT.md §24.
- 2026-12-04: FastAPI + Postgres (Docker) + Alembic; health, instruments, quotes endpoints; 18 tests.
- 2026-12-05: Nakshatra UI API: system/market/advisor/strategies/news/broker routers, WS channels (anyio task group),
  Ask (Claude, SSE, quota, usage log 0004), chain analytics + iv_history (0005), payoff POP/greeks/margin, journal
  grading, settings + price alerts (0006), screener. 111 tests.
- 2026-12-06: `python -m retcom.devenv` fills both .env files (JWT secret, Redis URL, shared DB URL, CORS; hidden
  prompts for Anthropic/BLS/Angel keys; prints names only). 422 constant swapped. 117 tests.
- 2026-12-06: server-side alert watcher (inside `python -m retcom.paper`: price rules every 5 s, engine risk
  alerts, new picks) + Web Push (pywebpush, VAPID from devenv, migration 0007, endpoint host allowlist). 141 tests.
- 2026-12-06: Strategy Lab API: /strategies/swing/params, /proposals, /changes/{id}/backtest|decision (admin only;
  decisions run `advisor change accept|reject`). 146 tests.
- 2026-12-07: auto paper trading (`retcom.autopaper`, runs in `python -m retcom.paper`): Settings → "Auto paper
  trading" places each new advisor pick in the user's "Nakshatra Auto" paper account (₹5,00,000, kind=advisor,
  daily loss limit from prefs) with stop + first target; cancels at pick expiry; re-places DAY entries (max 5);
  skips with a saved reason (`app.auto_trades`, migration 0008); GET /api/v1/auto-paper. systemd user units in deploy/.
- 2026-12-07: Paper Trading area API `/api/v1/paper-hub` (overview, strategy, backtests, picks); auto paper: one
  account per 5-style strategy (u{id}-auto-swing|lt|idn|opi|opw), option baskets (wings first, squared off on
  expiry day); migration 0009 (auto_trades.strategy_id, legs); `journal_for` helper. 167 tests.
- 2026-12-11 (branch feat/multi-agent): `/api/v1/agents*` + `/skills` (reads for users; pause/promote/research admin-only, CSRF, 10 writes/min, audited), `?agent=`/`?book=` on advisor recs + paper hub, `by_agent` performance, agent paper sub-accounts (`u{id}-ag-xx`, kind=agent), migration 0010 `auto_trades.agent`. Tests 177 pass (isolated DB).
- 2026-12-12 (M1, branch feat/m1-baseline, uncommitted): tests use a fresh throwaway DB per session with both migration
  chains (fixes the 31 stale-DB failures); autopaper routes validated picks to separate -v accounts and re-checks the strategy
  lifecycle before each order; recommendation cards return `validation`; funds view returns `daily_loss_breached`. 182 pass.
- 2026-12-12 (Milestone B, branch feat/milestone-b-core-integrity, committed 21ca451): rec-card.v1 contract (advisor_api/contracts.py)
  with lifecycle / risk / provenance blocks; golden fixture tests/contracts/rec_card.v1.json from a real pipeline record;
  migration_meta.py (autogenerate sees all 22 tables, owned schemas only); migration integrity tests; eligibility agreement
  and no-writer tests. 198 pass (also with no .env).
- 2026-12-12 (Milestone C, branch feat/milestone-c-data-integrity): rec-card.v1 gains `regime_snapshot` (additive,
  null before C; fixture regenerated and mirrored); push watcher validates ui:recs events with the stock-market
  UiEventV1 model (one authority) and ignores anything else; contract test against the stock-market event fixture.
  199 pass (also with no .env and no API keys), ruff/format/mypy clean.
- 2026-12-12 (Milestone D, branch feat/milestone-d-historical-integrity): schema_compare.py (offline semantic diff of
  schema-only dumps; reference build on the test server only, throwaway DB); paper service publishes only
  paper-event.v1 (stock-market sim/events.to_wire; invalid events logged by kind + error count and dropped).
  210 pass (209 + 1 skip with no .env, no API keys, no frontend next to it), ruff/format/mypy clean.
- 2026-12-12 (Milestone E, branch feat/milestone-e-platform-completion): paper-funds.v1 (retcom/paper/contracts.py
  authority; core.funds stamps schema_version/stale; REST serves only valid views, else the stale ledger view; WS skips
  broken views; golden fixture tests/contracts/paper_funds.v1.json mirrored to the frontend); requirements.lock records
  the tested environment (Docker/CI unchanged, T-04). 220 pass (also with no .env and no API keys), ruff/format/mypy
  clean, pip-audit clean.
- 2026-12-13: Advisor chat M4: `retcom/advisor_chat/tools/` — 19 typed tools (lookup, quote with "last close,
  not live" label, OHLCV summary, regime, 5 specialist-backed analyses, 3 calculators, knowledge + document
  search, strategies, user-scoped paper results, admin-only read-only backtest). Strict schemas, identity from
  the server context, pydantic re-validation, per-tool timeout, safe error codes; static guard test that tools
  never write, trade, run SQL text or execute code. 20 tests on the throwaway test DB.
- 2026-12-13: Advisor chat M6: 6 workflow tools (`advisor_chat/tools/workflows.py`): plan_entry (validated by the
  M5 engine; levels withheld unless the verdict allows a plan), plan_options, compare_symbols, review_portfolio
  (own paper positions), screen_long_term, strategy_attribution. 7 tests.
- 2026-12-13: Advisor chat M7 orchestrator (`advisor_chat/`): intents (16, rules first + low-effort model
  fallback, symbols always from the DB), `defaults/routing.toml` (steps + model tool allow-list per intent,
  budgets), planner (2 waves), executor (parallel, own DB session per step, real statuses), aggregate
  (evidence E#, contradictions, verdict fixed before the model, cards from tool data), synthesis (checked
  stream: guard/grounding/citations per sentence, one rewrite, fallback summary), orchestrator + safe_turn
  (advisor-event.v1). New tool get_recommendations. 43 new tests (advisor_chat 70).
- 2026-12-13: Advisor chat M8 memory: migration 0011 (frozen, idempotent: app.advisor_conversations, _messages,
  _analyses, _preferences, _feedback; applied to the TEST DB only — live DB untouched), `advisor_chat/models.py`,
  `memory.py` (owner-scoped reads/writes, history with strict alternation, save_turn + analysis audit trail,
  stated-only preference parser, feedback, per-minute/day/monthly-USD limits). Preferences reach plan_entry
  validation (pref_* checks) and plan_options (F&O). Test 0011's own DDL == models. 13 new tests.
- 2026-12-13: Advisor chat M9 API (`advisor_chat/router.py`, under /api/v1/advisor): POST /chat (SSE advisor-event.v1,
  saves the turn before `done`, also on client disconnect), /chat/quota, /agents, conversations list/get/delete/delete-all,
  /analysis/{id}, /feedback, /preferences GET/DELETE. Owner-scoped (404), CSRF on writes, strict bodies, limits (429).
  `request_id.py`: pure-ASGI X-Request-ID middleware (safe client ids kept). New settings ADVISOR_MD_DATA_DIR,
  ADVISOR_RAG_ENABLED. Golden fixture tests/contracts/advisor_event.v1.json from a real stream (frontend mirror).
- 2026-12-13: Advisor chat M11 lifecycle: `get_strategy` shows validation label, eligibility, approval gaps, change
  lineage, backtest cost basis/provenance; `get_recommendations` re-checks `trade_eligibility` at read time (not eligible
  → withheld). Requests to approve/promote/retire/roll back get a fixed refusal. New admin-only `request_research` tool
  (only when the user's own message asks) via shared `agents_api.service.file_research` + `write_allowed` (the
  /agents/research route uses the same code).
- 2026-12-13: Advisor chat M12 evaluation (`tests/advisor_eval/`): routing set (150 labelled questions, rules path
  only; floors intent 0.72, symbols 0.95, specialist set 0.90), the 15 prompt scenarios end to end, reliability faults,
  opt-in live-model check (`-m llm_eval`, ADVISOR_LIVE_EVAL=1, cost cap; never run without the owner's OK). Fixes it
  found: "buy N shares … for me" now gets the trade refusal; a missing entry plan is `no_suitable_setup`, never
  conditional. Results: docs/advisor-chat/EVALUATION.md.
- 2026-12-13: Advisor chat M13: import-boundary test over the whole `advisor_chat` package (no broker/order/sim/
  subprocess imports; only `RedisDep` from trading.bridge); SEBI F&O risk notice on every options answer.
  Docs: docs/advisor-chat/SECURITY.md, COMPLIANCE.md. pip-audit and npm audit clean.
- 2026-12-13: Advisor chat M14 (`advisor_chat/ops.py`): circuit breakers (model: transient errors only; Qdrant),
  per-process metrics (admin GET /advisor/metrics), readiness GET /advisor/health (database, chat tables, Redis hard),
  one `advisor_turn` JSON log line per turn (ids and counts, never the text). Redis down → 503, fail closed.
  Runbook: docs/advisor-chat/RUNBOOK.md.
- 2026-12-28: `/api/v1/research/sessions` (`research_api/`): start (202, one key per click), current, history, detail,
  events, cancel, retry. Writes: admin, CSRF, 6/min, audited. The work runs in the stock-market worker. The option chain
  loader moved to `retcom_market.specialists.loaders` (chat tools import it from there).
- 2026-12-29: OpenRouter replaces the Anthropic SDK (`llm/openrouter_provider.py` on `retcom_market.llm`; key only in
  `stock-market/.env`). Ask merged into the chat: `POST /advisor/chat` takes `rec_id` (tool `get_idea`), `/advisor/ask*` is
  gone. `advisor_chat/privacy.py` is the only gate to the model. `app.ask_log` stays (empty, no longer written).
- 2026-12-30 (branch `fix/p1-defects`, QA RQA-0006, 0012, 0015, 0016, 0032): limits change only the fields that are sent (`null` removes one), and a daily loss limit that was hit stays hit. The engine drops requests older than 4 s, less than the API waits (5 s), so an answer "not responding" is never executed later. Tags starting with AUTO, TARGET or STOP are refused from clients: they pass the kill switch. stock-market `sim/engine.py`: open delivery and option buys reserve their cash; a waiting exit counts against the position; targets and stops shrink with the position; waiting and after-market orders are checked again before they fill.
- 2026-12-29 (branch `fix/paper-engine-outage`, QA RQA-0011, 0013, 0014): one user could stop paper trading for everyone. stock-market `sim/engine.py`: a combined basket needs the shares for delivery sells and the cash for delivery buys; a changed order passes the same checks as a new one (only a lower quantity is always allowed). Here: an unexpected error stops one order or one request, never the whole step. Needs both repos merged together, then a restart of `retcom-paper`.

## Next
- Drop `app.ask_log` with the next migration, if wanted. Deploy branch: regenerate the hashed lockfiles after merging main.
- Manual research: deploy together with stock-market migration 0014 (without it the endpoints answer 503).
- Advisor chat: full live-model evaluation (`-m llm_eval`, uses daily requests). Metrics are per process (reset on restart).
- Milestone E: decide whether Docker/CI install from requirements.lock (T-04). After a deliberate funds change:
  `UPDATE_CONTRACTS=1 pytest tests/paper/test_paper_funds_contract.py` and copy the fixture to the frontend.
- Milestones M1/B/C/D: merge/deploy (user decision).
- Live schema check (user-run, docs/MIGRATIONS.md §8.3): pg_dump --schema-only, then `python -m retcom.schema_compare diff`. After a deliberate card change:
  `UPDATE_CONTRACTS=1` and copy the fixture to the frontend.
- M1: after merge, check old auto kill switches (no longer cleared at SOD).
- Multi-agent go-live: `alembic upgrade head` (0010) after merge.
- Auto paper: multi-target partial exits (only first target now); option structures (only single long options).
- Price history tables; auth.
