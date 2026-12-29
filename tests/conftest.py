"""Test harness: every test session gets its own fresh, throwaway Postgres database.

``TEST_DATABASE_URL`` (env or ``.env``) names a server and a database the test user can connect to.
The session creates ``retcom_t_<random>`` next to it, migrates it with BOTH Alembic chains (backend and
stock-market), runs the tests, and drops it at the end. Nothing depends on the state of an existing
developer or test database, so a stale schema can no longer break the suite.
"""

import os
import secrets
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url, text

BASE_URL = os.environ.get("TEST_DATABASE_URL") or dotenv_values(".env").get("TEST_DATABASE_URL")
if not BASE_URL:
    raise RuntimeError(
        "Set TEST_DATABASE_URL (see .env.example) and start: docker compose up -d db"
    )

# Generated name: lowercase hex only, so it is safe to quote into CREATE/DROP DATABASE.
DB_NAME = f"retcom_t_{secrets.token_hex(6)}"
TEST_DB_URL = make_url(BASE_URL).set(database=DB_NAME).render_as_string(hide_password=False)

# App code must talk to the per-session test DB, never the dev DB.
os.environ["DATABASE_URL"] = TEST_DB_URL
# Test-only signing key (random per run) and plain-http cookies for the TestClient.
os.environ["JWT_SECRET"] = secrets.token_urlsafe(48)
os.environ["COOKIE_SECURE"] = "false"
os.environ["OPENROUTER_API_KEY"] = ""  # never the real key from stock-market/.env

from retcom.config import get_settings
from retcom.db import get_engine

get_settings.cache_clear()
get_engine.cache_clear()

# Tables that only migrations may fill: never truncated between tests.
_KEEP = {"alembic_version"}
_SCHEMAS = ("public", "app", "paper", "md", "advisor", "news", "hist")


def _admin_engine():  # type: ignore[no-untyped-def]
    return create_engine(BASE_URL, isolation_level="AUTOCOMMIT")


def _stock_market_alembic() -> Config:
    import retcom_market

    root = Path(retcom_market.__file__).resolve().parents[2]
    ini = root / "alembic.ini"
    if not ini.is_file():
        raise RuntimeError(f"stock-market alembic.ini not found at {ini} (install it editable)")
    cfg = Config(str(ini))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.set_main_option("sqlalchemy.url", TEST_DB_URL.replace("%", "%%"))
    return cfg


@pytest.fixture(scope="session", autouse=True)
def migrated_db():
    admin = _admin_engine()
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{DB_NAME}"'))
    try:
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", TEST_DB_URL.replace("%", "%%"))
        command.upgrade(cfg, "head")
        command.upgrade(_stock_market_alembic(), "head")
        yield
    finally:
        get_engine().dispose()
        get_engine.cache_clear()
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{DB_NAME}" WITH (FORCE)'))
        admin.dispose()


@pytest.fixture(autouse=True)
def clean_tables(migrated_db):
    """Empty every table after each test, so no state leaks between tests."""
    yield
    eng = get_engine()
    with eng.begin() as c:
        rows = c.execute(
            text("SELECT schemaname, tablename FROM pg_tables WHERE schemaname = ANY(:s)"),
            {"s": list(_SCHEMAS)},
        ).all()
        names = [f'"{s}"."{t}"' for s, t in rows if t not in _KEEP]
        if names:
            c.execute(text(f"TRUNCATE {', '.join(names)} RESTART IDENTITY CASCADE"))


@pytest.fixture
def app():
    from retcom.main import create_app

    return create_app()


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c
