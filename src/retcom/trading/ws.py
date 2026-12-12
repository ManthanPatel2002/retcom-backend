"""WebSocket ``/api/v1/ws``: cookie auth + Origin allowlist. Client ops:
- ``{"op":"quotes","tokens":[...]}`` (<= 200): changed quotes every 250 ms (conflated; latest wins).
- ``{"op":"account","account_id":"..."}`` (ownership checked): engine events + funds (1 s).
- ``{"op":"sub","ch":"system"|"indices"|"agent"|"recs"|"alerts"|"jobs"}`` and
  ``{"op":"unsub","ch":...}``: system health (5 s), headline + sector indices (1 s, changed
  rows only), and pub/sub event channels.
Every server message is ``{"ch", "ts", "data"}`` (plus ``account_id`` on funds). Errors are
``{"error": ...}``. The socket closes when the access token expires; the client refreshes and
reconnects."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from retcom_market.md import bus
from sqlalchemy.orm import Session

from retcom.auth import security as S
from retcom.auth.deps import ACCESS_COOKIE, jwt_secret
from retcom.auth.models import User
from retcom.config import get_settings
from retcom.db import get_engine
from retcom.market import quotes as Q
from retcom.paper import contracts as funds_contract
from retcom.paper import models as M
from retcom.paper.service import event_channel, funds_key
from retcom.system import events as E
from retcom.system.router import snapshot
from retcom.trading.bridge import _redis

log = logging.getLogger(__name__)
router = APIRouter()
MAX_TOKENS = 200
MAX_MSG = 4096
SUB_CHANNELS = frozenset({"system", "indices", "agent", "recs", "alerts", "jobs"})


def ws_redis() -> Any:
    """Indirection so tests can swap the Redis client."""
    return _redis()


def _origin_ok(ws: WebSocket) -> bool:
    allowed = get_settings().cors_origins
    origin = ws.headers.get("origin")
    return origin is not None and origin in allowed


def _pubsub_name(ch: str, uid: int) -> str | None:
    return {
        "agent": E.AGENT,
        "recs": E.RECS,
        "alerts": E.alerts_channel(uid),
        "jobs": E.jobs_channel(uid),
    }.get(ch)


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
    subs: set[str] = set()
    pubsub = r.pubsub()
    pubsub_label: dict[str, str] = {}  # redis channel -> ws channel label
    last: dict[str, str] = {}
    last_idx: dict[str, str] = {}
    deadline = float(claims["exp"])

    async def send(ch: str, data: Any, **extra: Any) -> None:
        msg = E.envelope(ch, data)
        msg.update(extra)
        await ws.send_json(msg)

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
                await send("quotes", out)
            tick += 1
            if accounts and tick % 4 == 0:
                for aid in sorted(accounts):
                    f = await r.get(funds_key(aid))
                    if f:
                        try:  # paper-funds.v1: a broken view is not pushed (REST falls back)
                            view = funds_contract.to_wire(
                                {str(k): str(v) for k, v in json.loads(f).items()}
                            )
                        except (ValueError, ValidationError):
                            log.warning("funds view broke paper-funds.v1; not pushed")
                            continue
                        await send("funds", view, account_id=aid)
            if "indices" in subs and tick % 4 == 0:
                await push_indices()
            if "system" in subs and tick % 20 == 1:
                with Session(get_engine()) as db:
                    await send("system", await snapshot(db, r))

    async def push_indices() -> None:
        with Session(get_engine()) as db:
            changed = []
            for defs in (Q.HEADLINE, Q.SECTORS):
                for row in await Q.rows(r, db, Q.resolve(db, defs), defs):
                    key = ("S:" if defs is Q.SECTORS else "H:") + row["key"]
                    js = json.dumps(row, sort_keys=True)
                    if last_idx.get(key) != js:
                        last_idx[key] = js
                        changed.append({**row, "group": "sector" if key[0] == "S" else "headline"})
        if changed:
            await send("indices", changed)

    async def pump_events() -> None:
        while True:
            if not pubsub_label:
                await asyncio.sleep(0.25)
                continue
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if not msg:
                await asyncio.sleep(0.05)  # always yield, even if the client returns at once
                continue
            if msg.get("type") == "message":
                chan = msg.get("channel")
                chan = chan.decode() if isinstance(chan, bytes) else chan
                label = pubsub_label.get(chan or "", "account")
                if label == "account" or label in subs:  # unsub'd channels go quiet
                    await send(label, json.loads(msg["data"]))

    async def listen(redis_ch: str, label: str) -> None:
        if redis_ch not in pubsub_label:
            pubsub_label[redis_ch] = label
            await pubsub.subscribe(redis_ch)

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
                    await listen(event_channel(aid), "account")
            elif op in ("sub", "unsub"):
                ch = msg.get("ch")
                if not isinstance(ch, str) or ch not in SUB_CHANNELS:
                    await ws.send_json({"error": "unknown channel"})
                    continue
                if op == "unsub":
                    subs.discard(ch)
                    continue
                subs.add(ch)
                if ch == "indices":
                    last_idx.clear()
                name = _pubsub_name(ch, uid)
                if name is not None:
                    await listen(name, ch)
            else:
                await ws.send_json({"error": "unknown op"})

    async with anyio.create_task_group() as tg:

        async def guard(f: Callable[[], Awaitable[None]]) -> None:
            try:
                await f()
            except WebSocketDisconnect:
                pass
            finally:
                tg.cancel_scope.cancel()  # any loop ending (disconnect, expiry) ends them all

        for f in (pump_quotes, pump_events, receive):
            tg.start_soon(guard, f)
    with contextlib.suppress(Exception):
        await pubsub.aclose()
