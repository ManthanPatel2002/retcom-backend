"""WebSocket ``/api/v1/ws``: cookie auth + Origin allowlist; channels:
- quotes: client sends {"op":"quotes","tokens":[...]} (<= 200); server pushes changed quotes
  every 250 ms (conflated; latest wins).
- account: {"op":"account","account_id":"..."} (ownership checked) -> engine events + funds (1 s).
The socket closes when the access token expires; the client refreshes and reconnects."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from retcom_market.md import bus
from sqlalchemy.orm import Session

from retcom.auth import security as S
from retcom.auth.deps import ACCESS_COOKIE, jwt_secret
from retcom.auth.models import User
from retcom.config import get_settings
from retcom.db import get_engine
from retcom.paper import models as M
from retcom.paper.service import event_channel, funds_key
from retcom.trading.bridge import _redis

router = APIRouter()
MAX_TOKENS = 200
MAX_MSG = 4096


def ws_redis() -> Any:
    """Indirection so tests can swap the Redis client."""
    return _redis()


def _origin_ok(ws: WebSocket) -> bool:
    allowed = get_settings().cors_origins
    origin = ws.headers.get("origin")
    return origin is not None and origin in allowed


@router.websocket("/ws")
async def stream(ws: WebSocket) -> None:
    settings = get_settings()
    claims = S.read_access(jwt_secret(settings), ws.cookies.get(ACCESS_COOKIE, ""))
    if not _origin_ok(ws) or claims is None:
        await ws.close(code=1008)
        return
    uid = int(claims["sub"])
    with Session(get_engine()) as db:
        user = db.get(User, uid)
        if user is None or not user.active:
            await ws.close(code=1008)
            return
    await ws.accept()
    r = ws_redis()
    tokens: set[str] = set()
    accounts: set[str] = set()
    pubsub = r.pubsub()
    last: dict[str, str] = {}
    deadline = float(claims["exp"])

    async def pump_quotes() -> None:
        tick = 0
        while True:
            await asyncio.sleep(0.25)
            if time.time() >= deadline:
                await ws.close(code=4001)  # token expired: refresh and reconnect
                return
            out: dict[str, Any] = {}
            if tokens:
                toks = sorted(tokens)
                for t, v in zip(toks, await r.mget([bus.qkey(t) for t in toks]), strict=True):
                    sv = v.decode() if isinstance(v, bytes) else v
                    if sv and last.get(t) != sv:
                        last[t] = sv
                        out[t] = json.loads(sv)
            if out:
                await ws.send_json({"ch": "quotes", "data": out})
            tick += 1
            if accounts and tick % 4 == 0:
                for aid in sorted(accounts):
                    f = await r.get(funds_key(aid))
                    if f:
                        await ws.send_json(
                            {"ch": "funds", "account_id": aid, "data": json.loads(f)}
                        )

    async def pump_events() -> None:
        while True:
            if not accounts:
                await asyncio.sleep(0.25)
                continue
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if msg and msg.get("type") == "message":
                await ws.send_json({"ch": "account", "data": json.loads(msg["data"])})

    async def receive() -> None:
        while True:
            raw = await ws.receive_text()
            if len(raw) > MAX_MSG:
                await ws.close(code=1009)
                return
            try:
                msg = json.loads(raw)
                op = msg["op"]
            except (ValueError, KeyError, TypeError):
                await ws.send_json({"error": "bad message"})
                continue
            if op == "quotes":
                toks = msg.get("tokens", [])
                if (
                    not isinstance(toks, list)
                    or len(toks) > MAX_TOKENS
                    or not all(isinstance(t, str) and t.isdigit() and len(t) <= 20 for t in toks)
                ):
                    await ws.send_json({"error": "bad tokens"})
                    continue
                tokens.clear()
                tokens.update(toks)
                last.clear()
            elif op == "account":
                aid = str(msg.get("account_id", ""))[:32]
                with Session(get_engine()) as db:
                    acc = db.get(M.Account, aid)
                    ok = acc is not None and acc.owner_user_id == uid
                if not ok:
                    await ws.send_json({"error": "account not found"})
                    continue
                if aid not in accounts:
                    accounts.add(aid)
                    await pubsub.subscribe(event_channel(aid))
            else:
                await ws.send_json({"error": "unknown op"})

    tasks = [asyncio.create_task(f()) for f in (pump_quotes, pump_events, receive)]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    except WebSocketDisconnect:
        pass
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await pubsub.aclose()
