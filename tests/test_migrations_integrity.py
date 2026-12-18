"""Migration integrity (Milestone B): no drift, safe round trip, independent chains.

Runs on throwaway ``retcom_t_<hex>`` databases only (never the dev or live database).
"""

from __future__ import annotations

import ast
import os
import re
import secrets
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from dotenv import dotenv_values
from sqlalchemy import create_engine, make_url, text

from retcom.migration_meta import OWNED_SCHEMAS, include_name, target_metadata

ROOT = Path(__file__).resolve().parents[1]
# same source as conftest.py: the environment, else TEST_DATABASE_URL from .env
BASE_URL = os.environ.get("TEST_DATABASE_URL") or dotenv_values(".env").get("TEST_DATABASE_URL")
TEST_DB_URL = os.environ["DATABASE_URL"]  # conftest points this at the session test DB
VERSIONS = ROOT / "migrations" / "versions"
LAST_ORM_DERIVED = 8  # 0002-0008 build tables from the live models; later ones must not
SM_SCHEMAS = {"news", "advisor", "md", "hist"}


def _cfg(url: str) -> Config:
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


def _drift(url: str) -> list[object]:
    eng = create_engine(url)
    try:
        with eng.connect() as conn:
            ctx = MigrationContext.configure(
                conn,
                opts={
                    "include_schemas": True,
                    "include_name": include_name,
                    "compare_type": True,
                    "target_metadata": target_metadata(),
                },
            )
            # a list of MetaData is accepted at runtime (as in env.py); the stub says MetaData
            return list(compare_metadata(ctx, target_metadata()))  # type: ignore[arg-type]
    finally:
        eng.dispose()


@pytest.fixture
def fresh_url() -> Iterator[str]:
    name = f"retcom_t_{secrets.token_hex(6)}"
    if not BASE_URL:
        pytest.skip("TEST_DATABASE_URL not set in the environment")
    admin = create_engine(BASE_URL, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))  # generated hex name
    try:
        yield make_url(BASE_URL).set(database=name).render_as_string(hide_password=False)
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_head_matches_the_models() -> None:
    """The session database (both chains at head) has exactly what the backend models say."""
    assert _drift(TEST_DB_URL) == []


def test_autogenerate_sees_every_backend_table() -> None:
    names = {t.fullname for md in target_metadata() for t in md.tables.values()}
    assert len(names) == 28  # 22 + the 5 advisor chat tables (0011) + notifications (0012)
    assert {n.split(".")[0] if "." in n else "public" for n in names} == OWNED_SCHEMAS


def test_round_trip_from_empty(fresh_url: str) -> None:
    cfg = _cfg(fresh_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "base")
    eng = create_engine(fresh_url)
    with eng.connect() as c:
        left = c.execute(
            text("SELECT schemaname, tablename FROM pg_tables WHERE schemaname IN ('app','paper')")
        ).all()
    eng.dispose()
    assert left == []
    command.upgrade(cfg, "head")
    assert _drift(fresh_url) == []


def test_0011_frozen_ddl_matches_the_models(fresh_url: str) -> None:
    """The live database is at 0010 without the advisor chat tables, so there 0011 runs its own
    frozen DDL (on a fresh database 0003 creates them first). That DDL must equal the models."""
    cfg = _cfg(fresh_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0010")
    eng = create_engine(fresh_url)
    with eng.connect() as c:
        q = text(
            "SELECT count(*) FROM pg_tables WHERE schemaname='app' AND tablename LIKE 'advisor_%'"
        )
        assert c.execute(q).scalar() == 0
    eng.dispose()
    command.upgrade(cfg, "head")  # 0011 and later run their own frozen DDL
    assert _drift(fresh_url) == []


def test_0012_frozen_ddl_matches_the_models(fresh_url: str) -> None:
    """Same check for the notifications inbox: down to 0011, then 0012's own DDL."""
    cfg = _cfg(fresh_url)
    command.upgrade(cfg, "head")
    command.downgrade(cfg, "0011")
    eng = create_engine(fresh_url)
    with eng.connect() as c:
        q = text(
            "SELECT count(*) FROM pg_tables WHERE schemaname='app' AND tablename='notifications'"
        )
        assert c.execute(q).scalar() == 0
    eng.dispose()
    command.upgrade(cfg, "0012")
    assert _drift(fresh_url) == []


def test_foreign_keys_are_valid_and_stay_inside_the_chain() -> None:
    eng = create_engine(TEST_DB_URL)
    with eng.connect() as c:
        rows = c.execute(
            text(
                "SELECT n1.nspname, n2.nspname, con.convalidated FROM pg_constraint con "
                "JOIN pg_class c1 ON c1.oid = con.conrelid "
                "JOIN pg_namespace n1 ON n1.oid = c1.relnamespace "
                "JOIN pg_class c2 ON c2.oid = con.confrelid "
                "JOIN pg_namespace n2 ON n2.oid = c2.relnamespace WHERE con.contype = 'f'"
            )
        ).all()
    eng.dispose()
    ours = [r for r in rows if r[0] in OWNED_SCHEMAS or r[0] in SM_SCHEMAS]
    assert ours, "expected foreign keys"
    for src, dst, valid in ours:
        assert valid, (src, dst)
        assert (src in OWNED_SCHEMAS) == (dst in OWNED_SCHEMAS), f"cross-chain FK {src}->{dst}"


def test_new_migrations_use_frozen_definitions() -> None:
    """Applied migrations stay as they are; from 0009 on, no live-model imports or create_all
    (the table would silently follow later model edits). 0009 and 0010 already comply."""
    for path in sorted(VERSIONS.glob("*.py")):
        m = re.match(r"(\d{4})_", path.name)
        if m is None or int(m.group(1)) <= LAST_ORM_DERIVED:
            continue
        src = path.read_text()
        assert "create_all(" not in src and "drop_all(" not in src, path.name
        for n in ast.walk(ast.parse(src)):
            if isinstance(n, ast.ImportFrom) and (n.module or "").startswith("retcom"):
                pytest.fail(f"{path.name} imports {n.module}: freeze the columns instead")
