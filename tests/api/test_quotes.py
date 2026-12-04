from datetime import UTC, datetime
from decimal import Decimal

import pytest
from retcom_market import Exchange, MarketDataError, Quote, QuoteNotFoundError

from retcom.api.quotes import get_quote_provider


class FakeProvider:
    def __init__(self, error=None):
        self.error = error

    def get_quote(self, symbol, exchange):
        if self.error:
            raise self.error
        return Quote(
            symbol=symbol.upper(),
            exchange=exchange,
            price=Decimal("3456.79"),
            currency="INR",
            as_of=datetime(2026, 12, 4, 9, 59, tzinfo=UTC),
        )


@pytest.fixture
def use_provider(app):
    def _use(provider):
        app.dependency_overrides[get_quote_provider] = lambda: provider

    return _use


def test_quote_ok(client, use_provider):
    use_provider(FakeProvider())
    r = client.get("/api/quotes/tcs", params={"exchange": "BSE"})
    assert r.status_code == 200
    body = r.json()
    assert body["price"] == "3456.79"  # exact decimal string, not float
    assert body["exchange"] == Exchange.BSE
    assert body["currency"] == "INR"


def test_quote_not_found(client, use_provider):
    use_provider(FakeProvider(QuoteNotFoundError("nope")))
    assert client.get("/api/quotes/NOPE").status_code == 404


def test_quote_provider_down(client, use_provider):
    use_provider(FakeProvider(MarketDataError("offline")))
    assert client.get("/api/quotes/TCS").status_code == 502


def test_quote_bad_exchange(client):
    assert client.get("/api/quotes/TCS", params={"exchange": "NYSE"}).status_code == 422
