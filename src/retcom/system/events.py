"""Redis pub/sub channel names for UI events, plus a small publisher used by API and jobs.

Writers (advisor CLI, jobs, alert engine) publish JSON ``{"type": ..., ...}``; the WebSocket
forwards it as ``{"ch": <channel>, "ts": <utc iso>, "data": <payload>}``."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

AGENT = "ui:agent"  # agent run status + activity feed (global, single-user app)
RECS = "ui:recs"  # recommendation created / changed / expired (global)


def alerts_channel(user_id: int) -> str:
    return f"ui:alerts:{user_id}"


def jobs_channel(user_id: int) -> str:
    return f"ui:jobs:{user_id}"


def envelope(ch: str, data: Any) -> dict[str, Any]:
    return {"ch": ch, "ts": datetime.now(UTC).isoformat(), "data": data}


async def publish(r: Any, channel: str, payload: dict[str, Any]) -> None:
    await r.publish(channel, json.dumps(payload, default=str, separators=(",", ":")))
