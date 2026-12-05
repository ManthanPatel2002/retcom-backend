"""FastAPI dependencies: current user from the access cookie (deny by default), CSRF check for
unsafe methods (double-submit cookie + header), cookie helpers."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response, status

from retcom.auth import security as S
from retcom.auth.models import User
from retcom.config import Settings, get_settings
from retcom.db import SessionDep

ACCESS_COOKIE = "rc_access"
REFRESH_COOKIE = "rc_refresh"
CSRF_COOKIE = "rc_csrf"
CSRF_HEADER = "x-csrf-token"
REFRESH_PATH = "/api/v1/auth"
UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}


def jwt_secret(settings: Settings) -> str:
    s = settings.jwt_secret
    if s is None or len(s.get_secret_value()) < 32:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Service not configured.")
    return s.get_secret_value()


def set_session_cookies(
    resp: Response, settings: Settings, access: str, refresh: str, csrf: str
) -> None:
    secure = settings.cookie_secure
    resp.set_cookie(
        ACCESS_COOKIE,
        access,
        max_age=int(S.ACCESS_TTL.total_seconds()),
        httponly=True,
        secure=secure,
        samesite="strict",
        path="/",
    )
    resp.set_cookie(
        REFRESH_COOKIE,
        refresh,
        max_age=int(S.REFRESH_TTL.total_seconds()),
        httponly=True,
        secure=secure,
        samesite="strict",
        path=REFRESH_PATH,
    )
    # Readable by our JS on purpose (double-submit); useless to other origins.
    resp.set_cookie(
        CSRF_COOKIE,
        csrf,
        max_age=int(S.REFRESH_TTL.total_seconds()),
        httponly=False,
        secure=secure,
        samesite="strict",
        path="/",
    )


def clear_session_cookies(resp: Response) -> None:
    resp.delete_cookie(ACCESS_COOKIE, path="/")
    resp.delete_cookie(REFRESH_COOKIE, path=REFRESH_PATH)
    resp.delete_cookie(CSRF_COOKIE, path="/")


def check_csrf(request: Request) -> None:
    if request.method not in UNSAFE:
        return
    cookie = request.cookies.get(CSRF_COOKIE, "")
    header = request.headers.get(CSRF_HEADER, "")
    if not cookie or not header or not S.same(cookie, header):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "CSRF check failed.")


def user_from_token(token: str | None, settings: Settings, db: SessionDep) -> User | None:
    if not token:
        return None
    claims = S.read_access(jwt_secret(settings), token)
    if claims is None:
        return None
    try:
        uid = int(claims["sub"])
    except (KeyError, ValueError):
        return None
    user = db.get(User, uid)
    return user if user is not None and user.active else None


def current_user(
    request: Request, db: SessionDep, settings: Annotated[Settings, Depends(get_settings)]
) -> User:
    user = user_from_token(request.cookies.get(ACCESS_COOKIE), settings, db)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Not signed in.")
    check_csrf(request)
    return user


CurrentUser = Annotated[User, Depends(current_user)]
