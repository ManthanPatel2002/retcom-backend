"""Local setup helper for the two `.env` files (backend + stock-market).

Run it yourself in a terminal: ``python -m retcom.devenv`` (from ``backend/``).
It fills what can be derived (JWT secret, Redis URL, shared DATABASE_URL, dev CORS origin) and,
with flags, asks for keys with hidden input. It prints key NAMES only, never values.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import os
import re
import secrets
from collections.abc import Callable, Mapping
from pathlib import Path
from urllib.parse import quote

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[3]
BACKEND_ENV = ROOT / "backend" / ".env"
MARKET_ENV = ROOT / "stock-market" / ".env"
DEV_ORIGIN = "http://localhost:5173"
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
ANGEL_KEYS = ("ANGEL_API_KEY", "ANGEL_CLIENT_CODE", "ANGEL_PIN", "ANGEL_TOTP_SECRET")

Env = Mapping[str, str | None]


def _has(env: Env, key: str) -> bool:
    return bool((env.get(key) or "").strip())


def _b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def vapid_pair() -> tuple[str, str]:
    """New Web Push key pair: (private raw 32 bytes, public uncompressed point), base64url."""
    key = ec.generate_private_key(ec.SECP256R1())
    priv = key.private_numbers().private_value.to_bytes(32, "big")
    pub = key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    )
    return _b64url(priv), _b64url(pub)


def derive(
    backend: Env,
    market: Env,
    new_secret: Callable[[], str] = lambda: secrets.token_urlsafe(48),
    new_vapid: Callable[[], tuple[str, str]] = vapid_pair,
) -> tuple[dict[str, str], dict[str, str]]:
    """Return the missing values to add to (backend, stock-market). Existing values are kept."""
    b: dict[str, str] = {}
    m: dict[str, str] = {}
    if not _has(backend, "JWT_SECRET"):
        b["JWT_SECRET"] = new_secret()
    if not _has(
        backend, "VAPID_PRIVATE_KEY"
    ):  # pair is regenerated together (old devices re-subscribe)
        b["VAPID_PRIVATE_KEY"], b["VAPID_PUBLIC_KEY"] = new_vapid()
    if not _has(backend, "CORS_ORIGINS"):
        b["CORS_ORIGINS"] = DEV_ORIGIN
    redis = (backend.get("REDIS_URL") or "").strip()
    if not redis and _has(backend, "REDIS_PASSWORD"):
        pw = quote((backend.get("REDIS_PASSWORD") or "").strip(), safe="")
        redis = f"redis://:{pw}@127.0.0.1:6380/0"
        b["REDIS_URL"] = redis
    if redis and not _has(market, "REDIS_URL"):
        m["REDIS_URL"] = redis
    if _has(backend, "DATABASE_URL") and not _has(market, "DATABASE_URL"):
        m["DATABASE_URL"] = (backend.get("DATABASE_URL") or "").strip()
    return b, m


def _quote(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError("values must be one line")
    if re.fullmatch(r"[A-Za-z0-9_./:@%+=,-]*", value):
        return value
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def render(text: str, updates: Mapping[str, str]) -> str:
    """Replace `KEY=...` lines for keys in `updates` (or append them); leave every other line as is."""
    for key in updates:
        if not KEY_RE.match(key):
            raise ValueError(f"bad key name: {key}")
    lines = text.splitlines()
    done: set[str] = set()
    out: list[str] = []
    for line in lines:
        m = re.match(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=", line)
        if m and m.group(1) in updates:
            key = m.group(1)
            if key in done:
                continue  # drop duplicate definitions of a key we set
            out.append(f"{key}={_quote(updates[key])}")
            done.add(key)
        else:
            out.append(line)
    out.extend(f"{k}={_quote(v)}" for k, v in updates.items() if k not in done)
    return "\n".join(out) + "\n"


def write_env(path: Path, updates: Mapping[str, str]) -> None:
    if not updates:
        return
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(render(text, updates))
    os.replace(tmp, path)
    path.chmod(0o600)


def _ask(names: tuple[str, ...]) -> dict[str, str]:
    got: dict[str, str] = {}
    for name in names:
        value = getpass.getpass(f"{name} (hidden, Enter to skip): ").strip()
        if value:
            got[name] = value
    return got


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m retcom.devenv", description=__doc__)
    p.add_argument(
        "--openrouter-key",
        action="store_true",
        help="ask for OPENROUTER_API_KEY (AI Advisor chat and research; kept in stock-market/.env)",
    )
    p.add_argument("--bls-key", action="store_true", help="ask for BLS_API_KEY (news calendar)")
    p.add_argument("--angel", action="store_true", help="ask for the four Angel One SmartAPI keys")
    args = p.parse_args(argv)

    bvals = dotenv_values(BACKEND_ENV) if BACKEND_ENV.exists() else {}
    mvals = dotenv_values(MARKET_ENV) if MARKET_ENV.exists() else {}
    b, m = derive(bvals, mvals)
    if args.openrouter_key:
        m.update(_ask(("OPENROUTER_API_KEY",)))
    if args.bls_key:
        m.update(_ask(("BLS_API_KEY",)))
    if args.angel:
        m.update(_ask(ANGEL_KEYS))
    write_env(BACKEND_ENV, b)
    write_env(MARKET_ENV, m)
    print("backend/.env      set:", ", ".join(sorted(b)) or "nothing (already complete)")
    print("stock-market/.env set:", ", ".join(sorted(m)) or "nothing (already complete)")
    if not _has(bvals, "REDIS_PASSWORD") and not _has(bvals, "REDIS_URL"):
        print("note: REDIS_PASSWORD not found in backend/.env, so REDIS_URL was not built")


if __name__ == "__main__":
    main()
