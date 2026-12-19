"""The HTTP layer: status codes, headers, and a full story over the API."""
import pytest
from fastapi.testclient import TestClient

from wallet.api import create_app


@pytest.fixture
def client(svc):
    with TestClient(create_app(svc)) as c:
        yield c


def new_wallet(client, owner):
    r = client.post("/wallets", json={"owner": owner})
    assert r.status_code == 201
    return r.json()["id"]


def test_money_moving_calls_need_an_idempotency_key(client):
    w = new_wallet(client, "eve")
    r = client.post("/topups", json={"wallet_id": w, "amount": 1000})
    assert r.status_code == 422


@pytest.mark.parametrize("amount", [0, -5, 1.5, 100_000_001])
def test_bad_amounts_are_rejected(client, amount):
    w = new_wallet(client, "eve")
    r = client.post("/topups", json={"wallet_id": w, "amount": amount},
                    headers={"Idempotency-Key": "api-bad-0001"})
    assert r.status_code == 422


def test_error_codes(client):
    a, b = new_wallet(client, "a"), new_wallet(client, "b")
    h = {"Idempotency-Key": "api-err-0001"}
    assert client.get("/wallets/999999").status_code == 404
    r = client.post("/transfers", json={"from_wallet_id": a, "to_wallet_id": b, "amount": 5}, headers=h)
    assert r.status_code == 422 and r.json()["error"] == "InsufficientFunds"
    client.post("/topups", json={"wallet_id": a, "amount": 100}, headers={"Idempotency-Key": "api-err-0002"})
    r = client.post("/topups", json={"wallet_id": a, "amount": 200}, headers={"Idempotency-Key": "api-err-0002"})
    assert r.status_code == 409


def test_full_story_over_http(client):
    """Top-up times out, transfer, reconcile, verify: the whole whiteboard flow."""
    alice, bob = new_wallet(client, "alice"), new_wallet(client, "bob")
    client.post("/admin/fake-bank/next", json={"outcomes": ["timeout_after_processing"]})
    t = client.post("/topups", json={"wallet_id": alice, "amount": 500_000},
                    headers={"Idempotency-Key": "story-0001"}).json()
    assert t["status"] == "PENDING"
    assert client.get(f"/wallets/{alice}").json()["balance"] == 0

    rec = client.post("/admin/reconcile").json()
    assert rec["clean"] and len(rec["settled_succeeded"]) == 1
    assert client.get(f"/topups/{t['id']}").json()["status"] == "SUCCEEDED"

    r = client.post("/transfers", json={"from_wallet_id": alice, "to_wallet_id": bob, "amount": 120_000},
                    headers={"Idempotency-Key": "story-0002"})
    assert r.status_code == 200
    wallet = client.get(f"/wallets/{bob}").json()
    assert wallet["balance"] == 120_000 and wallet["entries"][0]["kind"] == "transfer"
    assert client.get("/admin/verify").json() == {"ok": True, "problems": []}


def test_unknown_bank_outcome_is_rejected(client):
    r = client.post("/admin/fake-bank/next", json={"outcomes": ["maybe"]})
    assert r.status_code == 422
