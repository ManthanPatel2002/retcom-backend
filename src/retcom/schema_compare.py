"""Schema-only comparison of two ``pg_dump --schema-only`` files (Milestone D, MIGRATIONS.md §6).

Offline: ``diff`` reads two dump files and never connects to a database. ``reference`` builds a
throwaway database on the *test* server (``TEST_DATABASE_URL``), upgrades both migration chains
to the given revisions, dumps its schema and drops it. Nothing here reads table rows, and no
connection string or password is printed.

    python -m retcom.schema_compare diff REF.sql LIVE.sql [--json]
    python -m retcom.schema_compare reference --backend 0010 --stock-market 0006 --out REF.sql
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

SCHEMAS = ("public", "app", "paper", "md", "advisor", "news", "hist")
# Timescale internals and the Alembic bookkeeping differ between any two databases.
IGNORED = re.compile(r"_timescaledb_|_hyper_\d|\balembic_version\b")
_SKIP_LINE = re.compile(r"^(--|SET |SELECT pg_catalog\.set_config|\\restrict |\\unrestrict )")
_COL = re.compile(r'^\s+("[^"]+"|[\w$]+) (.+?),?$')


@dataclass(frozen=True)
class Column:
    type: str
    default: str | None
    not_null: bool


@dataclass
class Schema:
    columns: dict[str, Column] = field(default_factory=dict)  # "schema.table.column"
    objects: dict[str, str] = field(default_factory=dict)  # "kind:identity" -> definition


def _statements(text: str) -> Iterable[str]:
    buf: list[str] = []
    for line in text.splitlines():
        if not buf and (not line.strip() or _SKIP_LINE.match(line)):
            continue
        buf.append(line.rstrip())
        if line.rstrip().endswith(";"):
            yield "\n".join(buf)
            buf = []
    if buf:
        yield "\n".join(buf)


def _column(defn: str) -> Column:
    not_null = defn.endswith(" NOT NULL")
    if not_null:
        defn = defn[: -len(" NOT NULL")]
    typ, _, default = defn.partition(" DEFAULT ")
    return Column(typ.strip(), default.strip() or None, not_null)


def _flat(stmt: str) -> str:
    return " ".join(stmt.split())


def _identity(flat: str) -> str:
    """A stable key for one statement: kind plus the object's qualified name."""
    rules = (
        (r"^CREATE (?:UNIQUE )?INDEX (\S+) ON (\S+)", "index:{0}"),
        (r"^ALTER TABLE (?:ONLY )?(\S+) ADD CONSTRAINT (\S+)", "constraint:{0}.{1}"),
        (r"^ALTER TABLE (?:ONLY )?(\S+) ALTER COLUMN (\S+) SET DEFAULT", "default:{0}.{1}"),
        (r"^ALTER TABLE (?:ONLY )?(\S+) ALTER COLUMN (\S+) ADD GENERATED", "identity:{0}.{1}"),
        (r"^ALTER TABLE (?:ONLY )?(\S+) OWNER TO", "owner:{0}"),
        (r"^ALTER (\w+(?: \w+)?) (\S+) OWNER TO", "owner:{0} {1}"),
        (r"^CREATE TYPE (\S+)", "type:{0}"),
        (r"^CREATE SEQUENCE (\S+)", "sequence:{0}"),
        (r"^ALTER SEQUENCE (\S+) OWNED BY", "sequence_owner:{0}"),
        (r"^CREATE (?:OR REPLACE )?FUNCTION (\S+?)\(", "function:{0}"),
        (r"^CREATE (?:CONSTRAINT )?TRIGGER (\S+) .* ON (\S+)", "trigger:{1}.{0}"),
        (r"^CREATE (?:MATERIALIZED )?VIEW (\S+)", "view:{0}"),
        (r"^CREATE SCHEMA (\S+?);?$", "schema:{0}"),
        (r"^CREATE EXTENSION (?:IF NOT EXISTS )?(\S+)", "extension:{0}"),
        (r"^COMMENT ON (\w+(?: \w+)?) (\S+) IS", "comment:{0} {1}"),
        (r"^(GRANT|REVOKE) ", "privilege:" + "{0}"),
    )
    for pat, fmt in rules:
        m = re.match(pat, flat)
        if m:
            if fmt == "privilege:{0}":
                return "privilege:" + flat
            return fmt.format(*m.groups())
    return "other:" + flat


def parse(text: str, keep_owners: bool = False) -> Schema:
    out = Schema()
    for stmt in _statements(text):
        flat = _flat(stmt)
        if IGNORED.search(flat):
            continue
        m = re.match(r"^CREATE (?:UNLOGGED )?TABLE (\S+) \(", flat)
        if m:
            table = m.group(1)
            for line in stmt.splitlines()[1:]:
                if line.strip() in (");", ")"):
                    continue
                c = _COL.match(line)
                if c is None:
                    continue
                name, defn = c.group(1), c.group(2)
                if name.upper() in ("CONSTRAINT", "PRIMARY", "UNIQUE", "CHECK", "FOREIGN"):
                    out.objects[f"table_constraint:{table}:{_flat(line).rstrip(',')}"] = ""
                    continue
                out.columns[f"{table}.{name}"] = _column(defn)
            out.objects[f"table:{table}"] = ""
            continue
        key = _identity(flat)
        if not keep_owners and key.startswith(("owner:", "privilege:")):
            continue
        out.objects[key] = flat
    return out


@dataclass
class Diff:
    only_in_reference: list[str] = field(default_factory=list)
    only_in_live: list[str] = field(default_factory=list)
    changed: list[dict[str, object]] = field(default_factory=list)

    @property
    def same(self) -> bool:
        return not (self.only_in_reference or self.only_in_live or self.changed)

    def as_dict(self) -> dict[str, object]:
        return {
            "same": self.same,
            "only_in_reference": self.only_in_reference,
            "only_in_live": self.only_in_live,
            "changed": self.changed,
        }


def compare(ref: Schema, live: Schema) -> Diff:
    d = Diff()
    for k in sorted(set(ref.columns) - set(live.columns)):
        d.only_in_reference.append("column:" + k)
    for k in sorted(set(live.columns) - set(ref.columns)):
        d.only_in_live.append("column:" + k)
    for k in sorted(set(ref.columns) & set(live.columns)):
        a, b = ref.columns[k], live.columns[k]
        for attr in ("type", "default", "not_null"):
            if getattr(a, attr) != getattr(b, attr):
                d.changed.append(
                    {
                        "object": "column:" + k,
                        "attribute": attr,
                        "reference": getattr(a, attr),
                        "live": getattr(b, attr),
                    }
                )
    d.only_in_reference += sorted(set(ref.objects) - set(live.objects))
    d.only_in_live += sorted(set(live.objects) - set(ref.objects))
    for k in sorted(set(ref.objects) & set(live.objects)):
        if ref.objects[k] != live.objects[k]:
            d.changed.append(
                {
                    "object": k,
                    "attribute": "definition",
                    "reference": ref.objects[k],
                    "live": live.objects[k],
                }
            )
    return d


def _report(d: Diff) -> str:
    if d.same:
        return "SAME: the live schema matches the reference built from the migrations."
    head = f"DIFFERENT: {len(d.only_in_reference)} only in reference, {len(d.only_in_live)}"
    lines = [head + f" only in live, {len(d.changed)} changed"]
    lines += [f"  - only in reference: {k}" for k in d.only_in_reference]
    lines += [f"  + only in live:      {k}" for k in d.only_in_live]
    lines += [
        f"  ~ {c['object']} [{c['attribute']}]: {c['reference']!r} -> {c['live']!r}"
        for c in d.changed
    ]
    return "\n".join(lines)


# ------------------------------------------------------------------ reference build (test server)
def build_reference(backend_rev: str, sm_rev: str, out: Path) -> None:
    """Throwaway database on the TEST server -> both chains to the given revisions -> schema dump
    -> drop. Refuses to run without TEST_DATABASE_URL, so it can never touch the dev database."""
    from alembic import command
    from alembic.config import Config
    from dotenv import dotenv_values
    from sqlalchemy import create_engine, make_url, text

    base = os.environ.get("TEST_DATABASE_URL") or dotenv_values(".env").get("TEST_DATABASE_URL")
    if not base:
        raise SystemExit("TEST_DATABASE_URL is not set; the reference is only built there")
    name = f"retcom_schema_ref_{secrets.token_hex(4)}"  # lowercase hex: safe to quote
    url = make_url(base).set(database=name)
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        rendered = url.render_as_string(hide_password=False).replace("%", "%%")
        be = Config("alembic.ini")
        be.set_main_option("sqlalchemy.url", rendered)
        command.upgrade(be, backend_rev)
        import retcom_market

        root = Path(retcom_market.__file__).resolve().parents[2]
        sm = Config(str(root / "alembic.ini"))
        sm.set_main_option("script_location", str(root / "migrations"))
        sm.set_main_option("sqlalchemy.url", rendered)
        command.upgrade(sm, sm_rev)
        env = {**os.environ, "PGPASSWORD": url.password or ""}
        args = [
            "pg_dump",
            "--schema-only",
            "--no-owner",
            "--no-privileges",
            *(f"--schema={s}" for s in SCHEMAS),
            "-h",
            url.host or "localhost",
            "-p",
            str(url.port or 5432),
            "-U",
            url.username or "postgres",
            "-d",
            name,
            "-f",
            str(out),
        ]
        subprocess.run(args, env=env, check=True, timeout=120, capture_output=True)
    finally:
        with admin.connect() as c:
            c.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m retcom.schema_compare")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("diff", help="compare two schema-only dumps (offline)")
    d.add_argument("reference", type=Path)
    d.add_argument("live", type=Path)
    d.add_argument("--json", action="store_true")
    d.add_argument("--keep-owners", action="store_true", help="also compare owners and grants")
    r = sub.add_parser("reference", help="build a reference dump on the TEST server")
    r.add_argument("--backend", default="0010")
    r.add_argument("--stock-market", dest="sm", default="0006")
    r.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)
    if a.cmd == "reference":
        build_reference(a.backend, a.sm, a.out)
        print(f"reference schema written to {a.out}")
        return 0
    res = compare(
        parse(a.reference.read_text(encoding="utf-8"), a.keep_owners),
        parse(a.live.read_text(encoding="utf-8"), a.keep_owners),
    )
    print(json.dumps(res.as_dict(), indent=2) if a.json else _report(res))
    return 0 if res.same else 1


if __name__ == "__main__":
    sys.exit(main())
