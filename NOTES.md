# Notes
## Done
- 2026-12-04: FastAPI + Postgres (Docker) + Alembic; health, instruments, quotes endpoints; 18 tests.
- 2026-12-05: Nakshatra UI API: system/market/advisor/strategies/news/broker routers, WS channels (anyio task group),
  Ask (Claude, SSE, quota, usage log 0004), chain analytics + iv_history (0005), payoff POP/greeks/margin, journal
  grading, settings + price alerts (0006), screener. 111 tests.
## Next
- Price history tables; auth.
- Starlette deprecates HTTP_422_UNPROCESSABLE_ENTITY → HTTP_422_UNPROCESSABLE_CONTENT (one test warning); swap repo-wide.
- Price alerts are evaluated on read; a server-side watcher would let them fire with no browser open.
