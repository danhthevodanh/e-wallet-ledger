import os

import pytest

from wallet import db
from wallet.bank import FakeBank
from wallet.service import WalletService

TEST_DSN = os.environ.get("TEST_DATABASE_URL", "postgresql://postgres@localhost:5432/wallet_test")


@pytest.fixture(scope="session")
def pool():
    p = db.make_pool(TEST_DSN, max_size=30)
    db.apply_schema(p)
    yield p
    p.close()


@pytest.fixture
def bank():
    return FakeBank()


@pytest.fixture
def svc(pool, bank):
    """A fresh, empty ledger for every test."""
    db.reset(pool)
    s = WalletService(pool, bank)
    s.ensure_system_accounts()
    yield s
    # Whatever a test did, the books must still be correct afterwards.
    assert s.verify() == []


@pytest.fixture
def funded(svc):
    """Two wallets: alice with 1,000,000 dong, bob with 0."""
    alice = svc.open_wallet("alice")["id"]
    bob = svc.open_wallet("bob")["id"]
    svc.topup(alice, 1_000_000, "seed-alice-0001")
    return alice, bob


def balance_of(svc, account_id):
    return svc.wallet(account_id)["balance"]
