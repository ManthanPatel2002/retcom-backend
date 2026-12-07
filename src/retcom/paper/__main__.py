"""Run the paper engine: ``python -m retcom.paper`` (needs DATABASE_URL and REDIS_URL)."""

from __future__ import annotations

import asyncio
import logging
import signal

import redis.asyncio as aioredis
from sqlalchemy import create_engine

from retcom.autopaper.trader import AutoTrader
from retcom.config import get_settings
from retcom.paper.service import PaperService
from retcom.prefs.watcher import Watcher


async def _main() -> None:
    s = get_settings()
    if not s.redis_url:
        raise SystemExit("REDIS_URL is not set")
    db = create_engine(s.database_url, pool_pre_ping=True)
    r = aioredis.from_url(s.redis_url, socket_timeout=10)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        # Alert watcher + Web Push and the auto paper trader share the process; their errors never
        # stop the engine. The trader talks to the engine only through the paper:cmd stream.
        await asyncio.gather(
            PaperService(db, r).run(stop), Watcher(db, r).run(stop), AutoTrader(db, r).run(stop)
        )
    finally:
        await r.aclose()
        db.dispose()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(_main())


if __name__ == "__main__":
    main()
