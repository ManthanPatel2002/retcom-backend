"""Auth flows on the DB: login with rate limit + lockout, refresh rotation with reuse detection,
logout (revoke family), user lookup, audit. Messages to clients stay generic."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from retcom.auth import security as S
from retcom.auth.models import AuditLog, LoginAttempt, RefreshToken, User

WINDOW = timedelta(minutes=15)
MAX_FAIL_PER_EMAIL = 5
MAX_FAIL_PER_IP = 20


class AuthError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Issued:
    user: User
    access: str
    refresh: str
    csrf: str


def audit(
    db: Session, user_id: int | None, action: str, data: dict[str, Any] | None = None
) -> None:
    db.add(AuditLog(user_id=user_id, action=action, data=data or {}))


def _failures(db: Session, key: str, now: datetime) -> int:
    q = (
        select(func.count())
        .select_from(LoginAttempt)
        .where(LoginAttempt.key == key, LoginAttempt.ts > now - WINDOW, LoginAttempt.ok.is_(False))
    )
    return int(db.scalar(q) or 0)


def _issue(db: Session, secret: str, user: User, family: str, now: datetime) -> Issued:
    refresh = S.new_opaque()
    db.add(
        RefreshToken(
            user_id=user.id,
            family=family,
            token_hash=S.sha256(refresh),
            expires_at=now + S.REFRESH_TTL,
        )
    )
    return Issued(user, S.make_access(secret, user.id, user.role, now), refresh, S.new_opaque())


def login(
    db: Session, secret: str, email: str, password: str, ip: str, now: datetime | None = None
) -> Issued:
    now = now or datetime.now(UTC)
    email = email.strip().lower()
    ekey, ikey = S.sha256("e:" + email), S.sha256("i:" + ip)
    if (
        _failures(db, ekey, now) >= MAX_FAIL_PER_EMAIL
        or _failures(db, ikey, now) >= MAX_FAIL_PER_IP
    ):
        raise AuthError(429, "Too many attempts. Try again later.")
    user = db.scalar(select(User).where(User.email == email))
    ok = S.verify_password(user.password_hash if user else None, password) and bool(
        user and user.active
    )
    db.add_all([LoginAttempt(key=ekey, ts=now, ok=ok), LoginAttempt(key=ikey, ts=now, ok=ok)])
    if not ok or user is None:
        db.commit()
        raise AuthError(401, "Invalid email or password.")
    issued = _issue(db, secret, user, str(uuid.uuid4()), now)
    audit(db, user.id, "login")
    db.commit()
    return issued


def refresh(db: Session, secret: str, token: str, now: datetime | None = None) -> Issued:
    now = now or datetime.now(UTC)
    row = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == S.sha256(token)))
    if row is None:
        raise AuthError(401, "Session expired.")
    if row.used_at is not None or row.revoked:
        # Reuse of a rotated token: assume theft, kill the whole family.
        db.execute(
            update(RefreshToken).where(RefreshToken.family == row.family).values(revoked=True)
        )
        audit(db, row.user_id, "refresh_reuse")
        db.commit()
        raise AuthError(401, "Session expired.")
    user = db.get(User, row.user_id)
    if row.expires_at <= now or user is None or not user.active:
        raise AuthError(401, "Session expired.")
    row.used_at = now
    issued = _issue(db, secret, user, row.family, now)
    db.commit()
    return issued


def logout(db: Session, token: str | None) -> None:
    if not token:
        return
    row = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == S.sha256(token)))
    if row is not None:
        db.execute(
            update(RefreshToken).where(RefreshToken.family == row.family).values(revoked=True)
        )
        audit(db, row.user_id, "logout")
        db.commit()


def create_user(db: Session, email: str, password: str, name: str, role: str = "user") -> User:
    problems = S.password_problems(password)
    if problems:
        raise ValueError("password needs " + ", ".join(problems))
    if role not in ("user", "admin"):
        raise ValueError("bad role")
    u = User(
        email=email.strip().lower(),
        password_hash=S.hash_password(password),
        display_name=name[:60],
        role=role,
        active=True,
    )
    db.add(u)
    db.flush()
    audit(db, u.id, "user_created")
    db.commit()
    return u
