from sqlalchemy.exc import OperationalError

from retcom.db import get_session


def test_health_ok(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "up"}


def test_health_db_down(app, client):
    class BrokenSession:
        def execute(self, *_):
            raise OperationalError("SELECT 1", {}, Exception("down"))

    app.dependency_overrides[get_session] = lambda: BrokenSession()
    r = client.get("/api/health")
    assert r.status_code == 503
    assert r.json()["database"] == "down"
