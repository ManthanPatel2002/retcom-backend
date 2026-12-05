from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from retcom.auth import security as S
from retcom.auth.service import create_user
from retcom.db import get_engine

from .conftest import PASSWORD, login, make_user


def test_login_me_refresh_logout(api: TestClient) -> None:
    make_user()
    h = login(api)
    assert api.get("/api/v1/auth/me").json()["email"] == "alice@example.com"
    old_refresh = api.cookies.get("rc_refresh", path="/api/v1/auth")
    r = api.post("/api/v1/auth/refresh", headers=h)
    assert r.status_code == 200
    new_h = {"X-CSRF-Token": api.cookies["rc_csrf"]}
    assert api.cookies.get("rc_refresh", path="/api/v1/auth") != old_refresh
    assert api.post("/api/v1/auth/logout", headers=new_h).status_code == 204
    api.cookies.clear()
    assert api.get("/api/v1/auth/me").status_code == 401


def test_cookies_are_httponly_strict(api: TestClient) -> None:
    make_user()
    r = api.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})
    sc = r.headers.get_list("set-cookie")
    access = next(c for c in sc if c.startswith("rc_access="))
    refresh = next(c for c in sc if c.startswith("rc_refresh="))
    csrf = next(c for c in sc if c.startswith("rc_csrf="))
    assert "HttpOnly" in access and "SameSite=strict" in access
    assert "HttpOnly" in refresh and "Path=/api/v1/auth" in refresh
    assert "HttpOnly" not in csrf
    assert "password" not in r.text.lower()


def _swap_refresh(api: TestClient, value: str) -> None:
    """Replace the refresh cookie in place (same domain/path), so only one is sent."""
    domain = next(c.domain for c in api.cookies.jar if c.name == "rc_refresh")
    api.cookies.delete("rc_refresh", domain=domain, path="/api/v1/auth")
    api.cookies.set("rc_refresh", value, domain=domain, path="/api/v1/auth")


def test_refresh_reuse_kills_family(api: TestClient) -> None:
    make_user()
    h = login(api)
    stolen = api.cookies.get("rc_refresh", path="/api/v1/auth")
    assert api.post("/api/v1/auth/refresh", headers=h).status_code == 200
    h2 = {"X-CSRF-Token": api.cookies["rc_csrf"]}
    good = api.cookies.get("rc_refresh", path="/api/v1/auth")
    _swap_refresh(api, stolen or "")
    assert api.post("/api/v1/auth/refresh", headers=h2).status_code == 401
    _swap_refresh(api, good or "")
    api.cookies.set("rc_csrf", h2["X-CSRF-Token"])
    assert api.post("/api/v1/auth/refresh", headers=h2).status_code == 401  # family revoked


def test_wrong_password_generic_and_lockout(api: TestClient) -> None:
    make_user()
    for _ in range(5):
        r = api.post(
            "/api/v1/auth/login",
            json={"email": "alice@example.com", "password": "wrong-Password-1"},
        )
        assert r.status_code == 401 and r.json()["detail"] == "Invalid email or password."
    r = api.post("/api/v1/auth/login", json={"email": "alice@example.com", "password": PASSWORD})
    assert r.status_code == 429
    r = api.post("/api/v1/auth/login", json={"email": "nobody@example.com", "password": "x"})
    assert r.status_code == 401 and r.json()["detail"] == "Invalid email or password."


def test_csrf_required_for_unsafe_methods(api: TestClient) -> None:
    make_user()
    login(api)
    r = api.post("/api/v1/accounts", json={"name": "Main", "capital": "500000"})
    assert r.status_code == 403
    r = api.post(
        "/api/v1/accounts",
        json={"name": "Main", "capital": "500000"},
        headers={"X-CSRF-Token": "forged"},
    )
    assert r.status_code == 403


def test_forged_or_expired_token_rejected(api: TestClient) -> None:
    api.cookies.set("rc_access", S.make_access("x" * 40, 1, "admin"))
    assert api.get("/api/v1/auth/me").status_code == 401
    assert api.get("/api/v1/accounts").status_code == 401


def test_password_policy_and_no_registration_route(api: TestClient) -> None:
    with Session(get_engine()) as db:
        try:
            create_user(db, "b@example.com", "short", "B")
            raise AssertionError("weak password accepted")
        except ValueError as e:
            assert "12 characters" in str(e)
    assert api.post("/api/v1/auth/register", json={}).status_code in (404, 405)
    assert S.verify_password(S.hash_password("Abcdefghij12"), "Abcdefghij12")
    assert S.hash_password("Abcdefghij12").startswith("$argon2id$")


def test_security_headers_and_body_limit(api: TestClient) -> None:
    r = api.get("/api/health")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    r = api.post(
        "/api/v1/auth/login", content=b"x" * 70_000, headers={"content-type": "application/json"}
    )
    assert r.status_code == 413
