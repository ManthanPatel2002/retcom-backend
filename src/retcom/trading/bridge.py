"""API side of the engine protocol: send a command on ``paper:cmd`` and wait (bounded) for the
reply on ``paper:reply:<rid>``. Also the shared async Redis client dependency."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from functools import lru_cache
from typing import Annotated, Any, Protocol

import redis.asyncio as aioredis
from fastapi import Depends, HTTPException, status
from pydantic import TypeAdapter

from retcom.config import get_settings
from retcom.paper.commands import Command, Envelope
from retcom.paper.service import CMD_STREAM, REPLY_TIMEOUT_S, reply_key

_cmd_adapter: TypeAdapter[Any] = TypeAdapter(Command)


@lru_cache
def _redis() -> aioredis.Redis:
    url = get_settings().redis_url
    if not url:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Service not configured.")
    return aioredis.from_url(url, decode_responses=True, socket_timeout=REPLY_TIMEOUT_S + 2)


async def get_redis() -> AsyncIterator[aioredis.Redis]:
    yield _redis()


RedisDep = Annotated[aioredis.Redis, Depends(get_redis)]


class Bridge(Protocol):
    async def send(self, cmd: dict[str, Any]) -> dict[str, Any]: ...


class RedisBridge:
    def __init__(self, r: aioredis.Redis) -> None:
        self.r = r

    async def send(self, cmd: dict[str, Any]) -> dict[str, Any]:
        rid = uuid.uuid4().hex
        env = Envelope(rid=rid, cmd=_cmd_adapter.validate_python(cmd))
        # exclude_unset: the engine must see which fields were sent (SetLimits).
        raw = env.model_dump_json(exclude_unset=True)
        await self.r.xadd(CMD_STREAM, {"c": raw}, maxlen=10_000, approximate=True)
        got = await self.r.blpop([reply_key(rid)], timeout=REPLY_TIMEOUT_S)
        if got is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Paper engine is not responding. Check your orders before you try again.",
            )
        body = json.loads(got[1])
        if not body.get("ok"):
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT,
                str(body.get("error", "Request failed."))[:200],
            )
        data = body.get("data", {})
        return data if isinstance(data, dict) else {}


async def get_bridge(r: RedisDep) -> Bridge:
    return RedisBridge(r)


BridgeDep = Annotated[Bridge, Depends(get_bridge)]
