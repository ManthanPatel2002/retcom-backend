"""Password hashing (argon2id), access JWTs (15 min, HS256), opaque rotating refresh tokens
(stored as sha256), CSRF double-submit tokens. Secrets come from settings (env), never code."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

ACCESS_TTL = timedelta(minutes=15)
REFRESH_TTL = timedelta(days=7)
ALGO = "HS256"
ISSUER = "retcom"

_ph = PasswordHasher()  # argon2id with library defaults (RFC 9106 low-memory profile)
# Verified against when the user does not exist, so timing doesn't reveal valid emails.
_DUMMY_HASH = _ph.hash("dummy-password-for-timing")


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(stored: str | None, pw: str) -> bool:
    try:
        return _ph.verify(stored or _DUMMY_HASH, pw) and stored is not None
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def password_problems(pw: str) -> list[str]:
    out = []
    if len(pw) < 12:
        out.append("at least 12 characters")
    if len(pw) > 128:
        out.append("at most 128 characters")
    if pw.lower() == pw or pw.upper() == pw or not any(c.isdigit() for c in pw):
        out.append("upper and lower case letters and a digit")
    return out


def make_access(secret: str, user_id: int, role: str, now: datetime | None = None) -> str:
    now = now or datetime.now(UTC)
    claims = {
        "sub": str(user_id),
        "role": role,
        "iss": ISSUER,
        "iat": int(now.timestamp()),
        "exp": int((now + ACCESS_TTL).timestamp()),
        "typ": "access",
    }
    return jwt.encode(claims, secret, algorithm=ALGO)


def read_access(secret: str, token: str) -> dict[str, Any] | None:
    try:
        claims = jwt.decode(
            token,
            secret,
            algorithms=[ALGO],
            issuer=ISSUER,
            options={"require": ["exp", "sub", "iss"]},
        )
    except jwt.PyJWTError:
        return None
    return claims if claims.get("typ") == "access" else None


def new_opaque() -> str:
    return secrets.token_urlsafe(32)


def sha256(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())
