"""/api/v1/system/health and /system/jobs: admin only, validated enqueue, rate limit, controls;
job failures reach admins' inboxes."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from retcom_market.advisor import db as adb
from retcom_market.jobs import queue
from retcom_market.jobs.config import default_jobs
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from retcom.auth.models import User
from retcom.db import get_engine
from retcom.notifications.models import Notification
from retcom.prefs.watcher import Watcher

from .conftest import FakeRedis, login, make_user

NOW = datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


def admin(api: TestClient) -> dict[str, str]:
    uid = make_user()
    with get_engine().begin() as c:
        c.execute(update(User).where(User.id == uid).values(role="admin"))
    return login(api)


def test_non_admins_are_refused(api: TestClient) -> None:
    assert api.get("/api/v1/system/health").status_code == 401
    make_user()
    h = login(api)
    assert api.get("/api/v1/system/health", headers=h).status_code == 403
    assert api.get("/api/v1/system/jobs", headers=h).status_code == 403
    r = api.post("/api/v1/system/jobs", json={"kind": "provider_health"}, headers=h)
    assert r.status_code == 403
    assert api.post("/api/v1/system/jobs/1/cancel", headers=h).status_code == 403


def test_health_reports_every_section(api: TestClient) -> None:
    h = admin(api)
    queue.enqueue(get_engine(), default_jobs(), "prune", now=NOW, requested_by="t")
    r = api.get("/api/v1/system/health", headers=h).json()
    assert r["trading_mode"] == "paper"
    assert r["host"]["available"] is True and r["host"]["mem_total_mb"] > 0
    assert r["queue"] == {"available": True, "depth": {"queued": {"maintenance": 1}},
                          "failed_24h": 0}  # fmt: skip
    assert r["workers"] == {"available": True, "items": [], "alive": 0}
    for k in ("scanner", "backtests", "providers", "coverage"):
        assert r[k]["available"] is True, k


def test_enqueue_list_and_control(api: TestClient) -> None:
    h = admin(api)
    body = {"kind": "backtest", "payload": {"strategy_id": "tech_pullback", "save": False}}
    r = api.post("/api/v1/system/jobs", json=body, headers=h)
    assert r.status_code == 201, r.text
    jid = r.json()["id"]
    assert api.post("/api/v1/system/jobs", json=body, headers=h).status_code == 409  # same job
    items = api.get("/api/v1/system/jobs?status=queued", headers=h).json()["items"]
    assert [(i["id"], i["kind"], i["requested_by"].startswith("api:")) for i in items] == [
        (jid, "backtest", True)
    ]
    assert api.post(f"/api/v1/system/jobs/{jid}/pause", headers=h).json()["status"] == "paused"
    assert api.post(f"/api/v1/system/jobs/{jid}/pause", headers=h).status_code == 409
    assert api.post(f"/api/v1/system/jobs/{jid}/resume", headers=h).json()["status"] == "queued"
    assert api.post(f"/api/v1/system/jobs/{jid}/cancel", headers=h).json()["status"] == "cancelled"
    assert api.post(f"/api/v1/system/jobs/{jid}/retry", headers=h).json()["status"] == "queued"
    assert api.post("/api/v1/system/jobs/99999/cancel", headers=h).status_code == 404


def test_enqueue_rejects_bad_requests(api: TestClient) -> None:
    h = admin(api)
    for body in (
        {"kind": "prune"},  # scheduler-only
        {"kind": "shell", "payload": {}},
        {"kind": "backtest", "payload": {"strategy_id": "no_such_strategy"}},
        {"kind": "backtest", "payload": {"strategy_id": "tech_pullback", "params": ["a=1;rm"]}},
        {"kind": "scan_eod", "payload": {"force": True, "extra": 1}},
        {"kind": "provider_health", "payload": {}, "priority": 0},
    ):
        assert api.post("/api/v1/system/jobs", json=body, headers=h).status_code == 422, body
    for p in ("/api/v1/system/jobs?status=weird", "/api/v1/system/jobs?limit=0",
              "/api/v1/system/jobs/0/cancel", "/api/v1/system/jobs/1/explode"):  # fmt: skip
        r = api.post(p, headers=h) if p.count("/") > 4 else api.get(p, headers=h)
        assert r.status_code == 422, p


def test_enqueue_is_rate_limited(api: TestClient) -> None:
    h = admin(api)
    codes = [
        api.post("/api/v1/system/jobs", json={"kind": "universe", "payload": {"day": f"2026-12-{d:02d}"}},
                 headers=h).status_code
        for d in range(1, 9)
    ]  # fmt: skip
    assert codes[:6] == [201] * 6 and codes[6:] == [429, 429]


def test_failed_jobs_notify_admins_once(api: TestClient) -> None:
    make_user("user@example.com")
    admin(api)
    eng, cfg = get_engine(), default_jobs()
    w = Watcher(eng, FakeRedis(), now_fn=lambda: NOW)
    assert asyncio.run(w.sweep_jobs()) == 0  # first sweep only sets the high-water mark
    for _ in range(2):
        jid = queue.enqueue(eng, cfg, "prune", now=NOW, requested_by="t", max_attempts=1)
        assert jid is not None
        queue.claim(eng, cfg, "w", NOW, ["maintenance"])
        assert queue.fail(eng, cfg, jid, "w", NOW, "disk full") == "failed"
    assert asyncio.run(w.sweep_jobs()) == 1  # second failure of the same kind: cooldown
    assert asyncio.run(w.sweep_jobs()) == 0
    with Session(eng) as db:
        rows = db.execute(select(Notification.user_id, Notification.title, User.role)
                          .join(User, User.id == Notification.user_id)).all()  # fmt: skip
        assert [(t, r) for _, t, r in rows] == [("Job failed: prune", "admin")]
        assert db.scalar(select(adb.Job.status).limit(1)) == "failed"
