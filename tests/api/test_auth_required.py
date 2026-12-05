import pytest
from fastapi.testclient import TestClient

from retcom.main import create_app


@pytest.mark.parametrize(
    ("method", "path"),
    [("get", "/api/instruments"), ("post", "/api/instruments"), ("get", "/api/quotes/TCS")],
)
def test_legacy_routes_need_login(method: str, path: str) -> None:
    with TestClient(create_app()) as c:
        r = c.request(method, path, json={})
    assert r.status_code == 401


def test_health_stays_public() -> None:
    with TestClient(create_app()) as c:
        assert c.get("/api/health").status_code in (200, 503)
