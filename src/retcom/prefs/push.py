"""Web Push (VAPID): device subscriptions and the sender.

Security: the server POSTs to the subscription endpoint, so endpoints are restricted to HTTPS on
known browser push services (no SSRF to internal hosts). Payloads are encrypted end to end
(aes128gcm) and kept short: what fired and a same-origin path to open, never account data.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from retcom.auth.deps import CurrentUser
from retcom.config import Settings, get_settings
from retcom.db import SessionDep
from retcom.prefs.models import PushSubscription
from retcom.trading.bridge import RedisDep

log = logging.getLogger("retcom.push")
router = APIRouter(tags=["settings"])

MAX_DEVICES = 10
TIMEOUT_S = 10.0
TTL_S = 3600
# Browser push services (Chrome/Edge via FCM, Firefox autopush, Windows WNS, Safari/Apple).
ALLOWED_HOSTS = (
    "fcm.googleapis.com",
    "android.googleapis.com",
    "updates.push.services.mozilla.com",
    "push.services.mozilla.com",
    "notify.windows.com",
    "push.apple.com",
)
B64URL = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
PATH_RE = re.compile(r"^/(?![/\\])[A-Za-z0-9/_\-?=&.]{0,120}$")  # no //host (protocol-relative)


def endpoint_ok(url: str) -> bool:
    """HTTPS, default port, no credentials, host is (a subdomain of) an allowed push service."""
    try:
        u = urlsplit(url)
        port = u.port
    except ValueError:
        return False
    host = (u.hostname or "").lower()
    if u.scheme != "https" or u.username or u.password or port not in (None, 443):
        return False
    return any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Keys(_In):
    p256dh: Annotated[str, Field(min_length=40, max_length=128)]
    auth: Annotated[str, Field(min_length=16, max_length=64)]

    @field_validator("p256dh", "auth")
    @classmethod
    def _b64(cls, v: str) -> str:
        if not B64URL.match(v):
            raise ValueError("must be base64url")
        return v


class SubIn(_In):
    endpoint: Annotated[str, Field(max_length=512)]
    keys: Keys

    @field_validator("endpoint")
    @classmethod
    def _ep(cls, v: str) -> str:
        if not endpoint_ok(v):
            raise ValueError("unsupported push service")
        return v


class UnsubIn(_In):
    endpoint: Annotated[str, Field(max_length=512)]


def configured(s: Settings) -> bool:
    k = s.vapid_private_key
    return bool(k and k.get_secret_value() and s.vapid_public_key)


def message(title: str, body: str, path: str = "/", tag: str = "") -> dict[str, str]:
    """Push payload. ``path`` must be a same-origin path (the service worker re-checks it)."""
    if not PATH_RE.match(path):
        path = "/"
    return {"title": title[:80], "body": body[:200], "url": path, "tag": tag[:40]}


@router.get("/push/key")
def push_key(user: CurrentUser, db: SessionDep) -> dict[str, Any]:
    s = get_settings()
    n = db.scalar(
        select(func.count())
        .select_from(PushSubscription)
        .where(PushSubscription.user_id == user.id)
    )
    return {
        "configured": configured(s),
        "public_key": s.vapid_public_key if configured(s) else None,
        "devices": int(n or 0),
    }


@router.post("/push/subscriptions", status_code=status.HTTP_204_NO_CONTENT)
def subscribe(body: SubIn, user: CurrentUser, db: SessionDep) -> None:
    if not configured(get_settings()):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Push is not configured.")
    row = db.scalar(select(PushSubscription).where(PushSubscription.endpoint == body.endpoint))
    if row is None:
        n = db.scalar(
            select(func.count())
            .select_from(PushSubscription)
            .where(PushSubscription.user_id == user.id)
        )
        if int(n or 0) >= MAX_DEVICES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Device limit reached.")
        row = PushSubscription(endpoint=body.endpoint, created_at=datetime.now(UTC))
        db.add(row)
    # Same endpoint = same browser profile: it now belongs to whoever signed in last.
    row.user_id, row.p256dh, row.auth = user.id, body.keys.p256dh, body.keys.auth
    db.commit()


@router.post("/push/unsubscribe", status_code=status.HTTP_204_NO_CONTENT)
def unsubscribe(body: UnsubIn, user: CurrentUser, db: SessionDep) -> None:
    db.execute(
        delete(PushSubscription).where(
            PushSubscription.user_id == user.id, PushSubscription.endpoint == body.endpoint
        )
    )
    db.commit()


@router.post("/push/test")
async def push_test(user: CurrentUser, db: SessionDep, r: RedisDep) -> dict[str, int]:
    if not configured(get_settings()):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Push is not configured.")
    if not await r.set(f"push:test:{user.id}", "1", ex=10, nx=True):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Try again in a few seconds.")
    sent = await send_to_user(
        db, user.id, message("Nakshatra AI", "Test notification: push works on this device.")
    )
    return {"sent": sent}


async def _post(sub: PushSubscription, payload: dict[str, str], s: Settings) -> int:
    """Return the push service HTTP status (0 = network error)."""
    from py_vapid import Vapid02
    from pywebpush import WebPushException, webpush_async

    key = s.vapid_private_key
    assert key is not None
    try:
        resp = await asyncio.wait_for(
            webpush_async(
                {"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}},
                data=json.dumps(payload, separators=(",", ":")),
                vapid_private_key=Vapid02.from_raw(key.get_secret_value().encode()),
                vapid_claims={"sub": s.vapid_subject},
                ttl=TTL_S,
                timeout=TIMEOUT_S,
            ),
            TIMEOUT_S + 2,
        )
    except WebPushException as e:
        return int(getattr(e.response, "status", 0) or 0)
    except (TimeoutError, OSError, ValueError) as e:
        log.warning("push failed: %s", type(e).__name__)
        return 0
    return int(getattr(resp, "status", 0) or 0)


async def send_to_user(db: Session, user_id: int, payload: dict[str, str]) -> int:
    """Send to every device of ``user_id``; drop devices the push service says are gone."""
    s = get_settings()
    if not configured(s):
        return 0
    subs = db.scalars(select(PushSubscription).where(PushSubscription.user_id == user_id)).all()
    sent = 0
    now = datetime.now(UTC)
    for sub in subs:
        if not endpoint_ok(sub.endpoint):  # defence in depth: rows predating an allowlist change
            db.delete(sub)
            continue
        code = await _post(sub, payload, s)
        if 200 <= code < 300:
            sent += 1
            sub.last_ok_at = now
        elif code in (404, 410):
            db.delete(sub)  # expired or unsubscribed in the browser
        elif code:
            log.warning("push rejected: status %s", code)
    db.commit()
    return sent
