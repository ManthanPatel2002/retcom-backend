"""Invite a user (no public sign-up): ``python -m retcom.auth create-user --email you@x --name You``.
The password is typed at a hidden prompt; it is never echoed, logged or passed as an argument."""

from __future__ import annotations

import argparse
import getpass
import sys

from sqlalchemy.orm import Session

from retcom.auth.service import create_user
from retcom.db import get_engine


def main() -> int:
    p = argparse.ArgumentParser(prog="retcom.auth")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("create-user")
    c.add_argument("--email", required=True)
    c.add_argument("--name", required=True)
    c.add_argument("--admin", action="store_true")
    a = p.parse_args()
    pw = getpass.getpass("Password (12+ chars, upper/lower/digit): ")
    if pw != getpass.getpass("Repeat password: "):
        print("Passwords do not match.", file=sys.stderr)
        return 1
    with Session(get_engine()) as db:
        try:
            u = create_user(db, a.email, pw, a.name, "admin" if a.admin else "user")
        except ValueError as e:
            print(f"Not created: {e}", file=sys.stderr)
            return 1
    print(f"User {u.id} created.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
