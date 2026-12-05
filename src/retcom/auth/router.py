"""/api/v1/auth: login, refresh, logout, me. No public registration (invite-only, D7)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from retcom.auth import service
from retcom.auth.deps import (
    REFRESH_COOKIE,
    CurrentUser,
    check_csrf,
    clear_session_cookies,
    jwt_secret,
    set_session_cookies,
)
from retcom.auth.models import User
from retcom.config import Settings, get_settings
from retcom.db import SessionDep

router = APIRouter(prefix="/auth", tags=["auth"])
SettingsDep = Annotated[Settings, Depends(get_settings)]


class LoginIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(min_length=1, max_length=128)


class UserOut(BaseModel):
    id: int
    email: str
    display_name: str
    role: str


def _out(u: User) -> UserOut:
    return UserOut(id=u.id, email=u.email, display_name=u.display_name, role=u.role)


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


@router.post("/login", response_model=UserOut)
def login(
    body: LoginIn, request: Request, response: Response, db: SessionDep, settings: SettingsDep
) -> UserOut:
    try:
        issued = service.login(
            db, jwt_secret(settings), body.email, body.password, _client_ip(request)
        )
    except service.AuthError as e:
        raise HTTPException(e.status, e.message) from None
    set_session_cookies(response, settings, issued.access, issued.refresh, issued.csrf)
    return _out(issued.user)


@router.post("/refresh", response_model=UserOut)
def refresh(request: Request, response: Response, db: SessionDep, settings: SettingsDep) -> UserOut:
    check_csrf(request)
    token = request.cookies.get(REFRESH_COOKIE)
    if not token:
        raise HTTPException(401, "Session expired.")
    try:
        issued = service.refresh(db, jwt_secret(settings), token)
    except service.AuthError as e:
        clear_session_cookies(response)
        raise HTTPException(e.status, e.message) from None
    set_session_cookies(response, settings, issued.access, issued.refresh, issued.csrf)
    return _out(issued.user)


@router.post("/logout", status_code=204)
def logout(request: Request, response: Response, db: SessionDep) -> Response:
    check_csrf(request)
    service.logout(db, request.cookies.get(REFRESH_COOKIE))
    out = Response(status_code=204)
    clear_session_cookies(out)
    return out


@router.get("/me", response_model=UserOut)
def me(user: CurrentUser) -> UserOut:
    return _out(user)
