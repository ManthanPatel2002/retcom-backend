import os

import pytest
from alembic import command
from alembic.config import Config
from dotenv import dotenv_values
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

TEST_DB_URL = os.environ.get("TEST_DATABASE_URL") or dotenv_values(".env").get("TEST_DATABASE_URL")
if not TEST_DB_URL:
    raise RuntimeError(
        "Set TEST_DATABASE_URL (see .env.example) and start: docker compose up -d db"
    )

# App code must talk to the test DB, never the dev DB.
os.environ["DATABASE_URL"] = TEST_DB_URL
# Test-only signing key (random per run) and plain-http cookies for the TestClient.
os.environ["JWT_SECRET"] = __import__("secrets").token_urlsafe(48)
os.environ["COOKIE_SECURE"] = "false"

from retcom.config import get_settings
from retcom.db import get_engine

get_settings.cache_clear()
get_engine.cache_clear()


@pytest.fixture(scope="session", autouse=True)
def migrated_db():
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DB_URL.replace("%", "%%"))
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield


@pytest.fixture(autouse=True)
def clean_tables():
    yield
    engine = create_engine(TEST_DB_URL)
    with engine.begin() as conn:
        conn.execute(text("TRUNCATE instruments RESTART IDENTITY"))
    engine.dispose()


@pytest.fixture
def app():
    from retcom.main import create_app

    return create_app()


@pytest.fixture
def client(app):
    with TestClient(app) as c:
        yield c
