"""/api/v1/broker: READ-ONLY Angel One account data for the "live portfolio" card.

The backend never talks to Angel directly and never holds broker credentials. The md-service
(stock-market) fetches holdings with the read-only portfolio endpoint and caches a summary in
Redis (``md:holdings``, short TTL). No order, GTT or convert endpoint is reachable from here."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter

from retcom.auth.deps import CurrentUser
from retcom.trading.bridge import RedisDep

router = APIRouter(prefix="/broker", tags=["broker"])
HOLDINGS_KEY = "md:holdings"


@router.get("/holdings")
async def holdings(user: CurrentUser, r: RedisDep) -> dict[str, Any]:
    raw = await r.get(HOLDINGS_KEY)
    if not raw:
        return {"status": "not_available", "reason": "Broker holdings sync is not running."}
    data = json.loads(raw)
    if not isinstance(data, dict):
        return {"status": "not_available", "reason": "Unexpected holdings data."}
    return {"status": "ok", **data}
