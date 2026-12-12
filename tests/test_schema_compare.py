"""Schema-only comparison tool (MIGRATIONS.md §6): offline parsing, and a real reference build on
the test server that is deterministic and detects drift. No live database is involved."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from retcom import schema_compare as sc

DUMP = """--
-- PostgreSQL database dump
--
\\restrict AbC123
SET statement_timeout = 0;
SELECT pg_catalog.set_config('search_path', '', false);

CREATE SCHEMA app;

CREATE TYPE app.side AS ENUM (
    'BUY',
    'SELL'
);

CREATE TABLE app.users (
    id uuid NOT NULL,
    email text NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    note text
);

ALTER TABLE app.users OWNER TO retcom;

CREATE SEQUENCE app.seq_x
    START WITH 1
    INCREMENT BY 1;

ALTER TABLE ONLY app.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);

CREATE UNIQUE INDEX ix_users_email ON app.users USING btree (email);

CREATE TABLE _timescaledb_internal._hyper_1_1_chunk (x int);

\\unrestrict AbC123
"""


def _diff(a: str, b: str, keep_owners: bool = False) -> sc.Diff:
    return sc.compare(sc.parse(a, keep_owners), sc.parse(b, keep_owners))


def test_identical_dumps_are_the_same_even_with_a_different_restrict_key() -> None:
    other = DUMP.replace("AbC123", "ZzZ999").replace("-- PostgreSQL database dump", "-- x")
    assert _diff(DUMP, other).same


def test_column_order_does_not_matter() -> None:
    swapped = DUMP.replace("    email text NOT NULL,\n    created_at", "    created_at").replace(
        "    note text\n", "    note text,\n    email text NOT NULL\n"
    )
    assert _diff(DUMP, swapped).same


def test_missing_column_is_reported_on_the_right_side() -> None:
    live = DUMP.replace("    note text\n", "").replace("NOT NULL,\n);", "NOT NULL\n);")
    d = _diff(DUMP, live)
    assert d.only_in_reference == ["column:app.users.note"] and not d.only_in_live


def test_type_default_and_nullability_changes_are_each_reported() -> None:
    live = DUMP.replace("email text NOT NULL", "email character varying").replace(
        "DEFAULT now() NOT NULL", "NOT NULL"
    )
    got = {(c["object"], c["attribute"]) for c in _diff(DUMP, live).changed}
    assert got == {
        ("column:app.users.email", "type"),
        ("column:app.users.email", "not_null"),
        ("column:app.users.created_at", "default"),
    }


def test_missing_index_constraint_and_enum_change_are_reported() -> None:
    live = (
        DUMP.replace("CREATE UNIQUE INDEX ix_users_email ON app.users USING btree (email);\n", "")
        .replace(
            "ALTER TABLE ONLY app.users\n    ADD CONSTRAINT users_pkey PRIMARY KEY (id);\n", ""
        )
        .replace("    'SELL'\n", "    'SELL',\n    'HOLD'\n")
    )
    d = _diff(DUMP, live)
    assert "index:ix_users_email" in d.only_in_reference
    assert "constraint:app.users.users_pkey" in d.only_in_reference
    assert [c["object"] for c in d.changed] == ["type:app.side"]


def test_timescale_internals_are_ignored_and_owners_only_on_request() -> None:
    s = sc.parse(DUMP)
    assert not any("_hyper_" in k for k in [*s.objects, *s.columns])
    other_owner = DUMP.replace("OWNER TO retcom", "OWNER TO someone")
    assert _diff(DUMP, other_owner).same
    assert not _diff(DUMP, other_owner, keep_owners=True).same


def test_cli_exit_code_and_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    a, b = tmp_path / "ref.sql", tmp_path / "live.sql"
    a.write_text(DUMP)
    b.write_text(DUMP.replace("    note text\n", "    note text,\n    extra int\n"))
    assert sc.main(["diff", str(a), str(a)]) == 0
    assert "SAME" in capsys.readouterr().out
    assert sc.main(["diff", str(a), str(b), "--json"]) == 1
    assert '"column:app.users.extra"' in capsys.readouterr().out


@pytest.mark.skipif(shutil.which("pg_dump") is None, reason="pg_dump is not installed")
def test_reference_build_is_deterministic_and_detects_a_dropped_column(tmp_path: Path) -> None:
    """Two throwaway databases on the TEST server at the live heads give the same schema; a
    removed column in one of them is found. Proves the procedure before the user runs it."""
    a, b = tmp_path / "a.sql", tmp_path / "b.sql"
    sc.build_reference("0010", "0006", a)
    sc.build_reference("0010", "0006", b)
    ref, again = sc.parse(a.read_text()), sc.parse(b.read_text())
    assert sc.compare(ref, again).same
    assert len(ref.columns) > 100 and any(k.startswith("advisor.") for k in ref.columns)
    col = next(k for k in ref.columns if k.startswith("advisor.paper_trades."))
    del again.columns[col]
    assert sc.compare(ref, again).only_in_reference == ["column:" + col]
