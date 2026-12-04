import pytest

TCS = {"symbol": " tcs ", "exchange": "NSE", "name": "Tata Consultancy Services"}


def test_list_empty(client):
    assert client.get("/api/instruments").json() == []


def test_create_and_list(client):
    r = client.post("/api/instruments", json=TCS)
    assert r.status_code == 201
    body = r.json()
    assert body["symbol"] == "TCS"
    assert body["currency"] == "INR"
    assert body["created_at"].endswith(("Z", "+00:00"))

    client.post("/api/instruments", json={"symbol": "INFY", "exchange": "BSE", "name": "Infosys"})
    symbols = [i["symbol"] for i in client.get("/api/instruments").json()]
    assert symbols == ["INFY", "TCS"]


def test_same_symbol_other_exchange_allowed(client):
    assert client.post("/api/instruments", json=TCS).status_code == 201
    assert client.post("/api/instruments", json=TCS | {"exchange": "BSE"}).status_code == 201


def test_duplicate_conflict(client):
    client.post("/api/instruments", json=TCS)
    r = client.post("/api/instruments", json=TCS | {"symbol": "TCS"})
    assert r.status_code == 409


@pytest.mark.parametrize(
    "bad",
    [
        {"currency": "inr"},
        {"currency": "RUPEE"},
        {"exchange": "NYSE"},
        {"symbol": ""},
        {"name": ""},
    ],
)
def test_validation_errors(client, bad):
    assert client.post("/api/instruments", json=TCS | bad).status_code == 422
