"""/api/v1/providers and /api/v1/coverage: auth, shape, no local process details, validation."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from fastapi.testclient import TestClient
from retcom_market.md import db as mdb
from sqlalchemy.orm import Session

from retcom.db import get_engine
from tests.v1.conftest import login, make_user

NOW = datetime(2026, 12, 18, 6, 0, tzinfo=UTC)


def test_providers_and_coverage_need_login(api: TestClient) -> None:
    for path in ("/api/v1/providers", "/api/v1/coverage", "/api/v1/coverage/symbols"):
        assert api.get(path).status_code == 401


def test_providers_list_shape_and_no_local_details(api: TestClient) -> None:
    make_user()
    h = login(api)
    with Session(get_engine()) as s:
        s.add(
            mdb.ProviderStatus(
                provider="hist_db", enabled=True, verification="verified", state="ok",
                successes=9, failures=1, reliability=Decimal("0.8333"), latency_ms=None,
                breaker="closed", last_success_at=NOW, last_failure_at=None,
                last_error_code="", quota_used=None, tools=[], tools_sha256="",
                schema_drift=False, updated_at=NOW,
            )
        )  # fmt: skip
        s.commit()
    r = api.get("/api/v1/providers", headers=h)
    assert r.status_code == 200
    body = r.json()
    by = {p["name"]: p for p in body["providers"]}
    assert by["hist_db"]["state"] == "ok" and by["hist_db"]["health"]["successes"] == 9
    assert by["angel_cache"]["state"] == "unknown"  # enabled, never recorded
    assert by["indian_market_mcp"]["state"] == "excluded"
    assert by["marketping"]["state"] == "unverified" and by["marketping"]["daily_quota"] == 200
    assert by["marketping"]["endpoint"] == "https://mcp.marketping.in/mcp"
    assert by["trademcp"]["endpoint"] is None and by["trademcp"]["schema_pinned"] is True
    text = r.text.lower()
    for leak in ("command", "cwd", "pythonpath", "trademcp_user_agent", "secret", "password"):
        assert leak not in text, leak
    assert body["calendar"]["consistent"] is True


def test_coverage_summary_and_symbols(api: TestClient) -> None:
    make_user()
    h = login(api)
    assert api.get("/api/v1/coverage", headers=h).json() == {"available": True, "categories": {}}
    with Session(get_engine()) as s:
        for sym, st, yrs in (
            ("INFY", "ok", "6.10"),
            ("TCS", "partial", "1.20"),
            ("TCSL", "ok", "5"),
        ):
            s.add(
                mdb.DataCoverage(
                    symbol=sym, category="bars_1d", source="hist.candles_1d", exchange="NSE",
                    first_date=date(2020, 1, 1), last_date=date(2026, 12, 17), rows=10,
                    expected=10, gaps=0, years=Decimal(yrs), status=st, refreshed_at=NOW,
                )
            )  # fmt: skip
        s.commit()
    cats = api.get("/api/v1/coverage", headers=h).json()["categories"]
    assert cats["bars_1d"]["symbols"] == 3 and cats["bars_1d"]["at_least_5y"] == 2
    assert cats["bars_1d"]["by_status"] == {"ok": 2, "partial": 1}
    r = api.get("/api/v1/coverage/symbols?status=ok&q=tc", headers=h).json()
    assert (
        r["total"] == 1 and r["items"][0]["symbol"] == "TCSL" and r["items"][0]["years"] == "5.00"
    )
    r = api.get("/api/v1/coverage/symbols?limit=1&offset=1", headers=h).json()
    assert r["total"] == 3 and [i["symbol"] for i in r["items"]] == ["TCS"]


def test_coverage_symbols_rejects_bad_params(api: TestClient) -> None:
    make_user()
    h = login(api)
    for qs in ("category=x", "status=great", "limit=0", "limit=500", "q=a%27%3B--", "offset=-1"):
        assert api.get(f"/api/v1/coverage/symbols?{qs}", headers=h).status_code == 422, qs
