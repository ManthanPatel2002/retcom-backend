"""Legacy /api routes now require a signed-in user (deny by default). Tests here sign in a stub
user by overriding the dependency; tests/api/test_auth_required.py checks the 401 path."""

from types import SimpleNamespace

import pytest

from retcom.auth.deps import current_user


@pytest.fixture
def app(app):
    app.dependency_overrides[current_user] = lambda: SimpleNamespace(id=1, active=True)
    return app
