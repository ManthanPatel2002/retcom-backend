from pathlib import Path

import pytest

from retcom import devenv


def test_derive_fills_missing_only() -> None:
    b, m = devenv.derive(
        {
            "DATABASE_URL": "postgresql+psycopg://u:p@localhost:5433/retcom",
            "REDIS_PASSWORD": "a/b c",
        },
        {},
        new_secret=lambda: "S" * 40,
        new_vapid=lambda: ("PRIV", "PUB"),
    )
    assert b == {
        "JWT_SECRET": "S" * 40,
        "VAPID_PRIVATE_KEY": "PRIV",
        "VAPID_PUBLIC_KEY": "PUB",
        "CORS_ORIGINS": "http://localhost:5173",
        "REDIS_URL": "redis://:a%2Fb%20c@127.0.0.1:6380/0",
    }
    assert m == {
        "REDIS_URL": "redis://:a%2Fb%20c@127.0.0.1:6380/0",
        "DATABASE_URL": "postgresql+psycopg://u:p@localhost:5433/retcom",
    }


def test_derive_keeps_existing() -> None:
    full = {
        "JWT_SECRET": "x" * 40,
        "CORS_ORIGINS": "o",
        "REDIS_URL": "r",
        "DATABASE_URL": "d",
        "VAPID_PRIVATE_KEY": "k",
    }
    assert devenv.derive(full, {"REDIS_URL": "r2", "DATABASE_URL": "d2"}) == ({}, {})


def test_derive_no_redis_password() -> None:
    b, m = devenv.derive({"JWT_SECRET": "x", "CORS_ORIGINS": "o", "VAPID_PRIVATE_KEY": "k"}, {})
    assert b == {} and m == {}


def test_render_replaces_appends_and_keeps_comments() -> None:
    text = "# c\nA=1\nexport B=2\nB=3\nC=keep\n"
    out = devenv.render(text, {"B": "new", "D": "it's"})
    assert out == "# c\nA=1\nB=new\nC=keep\nD='it\\'s'\n"


def test_render_rejects_bad_input() -> None:
    with pytest.raises(ValueError):
        devenv.render("", {"bad-key": "v"})
    with pytest.raises(ValueError):
        devenv.render("", {"K": "a\nb"})


def test_write_env_mode_and_noop(tmp_path: Path) -> None:
    p = tmp_path / ".env"
    devenv.write_env(p, {})
    assert not p.exists()
    devenv.write_env(p, {"K": "v"})
    assert p.read_text() == "K=v\n" and (p.stat().st_mode & 0o777) == 0o600


def test_vapid_pair_shapes() -> None:
    import base64

    priv, pub = devenv.vapid_pair()
    raw = base64.urlsafe_b64decode(priv + "=" * (-len(priv) % 4))
    point = base64.urlsafe_b64decode(pub + "=" * (-len(pub) % 4))
    assert len(raw) == 32 and len(point) == 65 and point[0] == 4
    from py_vapid import Vapid02

    assert Vapid02.from_raw(priv.encode()).public_key is not None
