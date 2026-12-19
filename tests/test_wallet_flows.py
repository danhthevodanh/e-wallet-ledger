"""Top-up, transfer and withdrawal, including every way the bank can answer."""
import pytest

from wallet import ledger
from wallet.ledger import IdempotencyConflict, InsufficientFunds

from .conftest import balance_of


def system_balance(svc, code):
    with svc.pool.connection() as conn:
        return ledger.balance(conn, svc.system[code])


# ---- top-up ---------------------------------------------------------------
def test_topup_ok_credits_the_wallet(svc):
    w = svc.open_wallet("carol")["id"]
    t = svc.topup(w, 500_000, "topup-ok-0001")
    assert t["status"] == "SUCCEEDED"
    assert balance_of(svc, w) == 500_000
    assert system_balance(svc, "bank_clearing") == -500_000  # the mirror entry


def test_topup_declined_moves_nothing(svc, bank):
    w = svc.open_wallet("carol")["id"]
    bank.queue("declined")
    t = svc.topup(w, 500_000, "topup-no-0001")
    assert t["status"] == "FAILED" and t["journal_id"] is None
    assert balance_of(svc, w) == 0


@pytest.mark.parametrize("outcome", ["timeout_after_processing", "timeout_before_processing"])
def test_topup_timeout_stays_pending_and_does_not_credit(svc, bank, outcome):
    """We cannot know whether the bank took the money, so we credit nothing."""
    w = svc.open_wallet("carol")["id"]
    bank.queue(outcome)
    t = svc.topup(w, 500_000, "topup-to-0001")
    assert t["status"] == "PENDING"
    assert balance_of(svc, w) == 0


def test_topup_retry_with_same_key_does_not_charge_twice(svc, bank):
    w = svc.open_wallet("carol")["id"]
    first = svc.topup(w, 500_000, "topup-rt-0001")
    second = svc.topup(w, 500_000, "topup-rt-0001")
    assert second["id"] == first["id"]
    assert len(bank.statement()) == 1
    assert balance_of(svc, w) == 500_000


def test_topup_key_reused_for_other_amount_is_refused(svc):
    w = svc.open_wallet("carol")["id"]
    svc.topup(w, 500_000, "topup-cf-0001")
    with pytest.raises(IdempotencyConflict):
        svc.topup(w, 600_000, "topup-cf-0001")


def test_settling_twice_has_no_extra_effect(svc, bank):
    """The live answer and reconciliation can race; only the first one counts."""
    w = svc.open_wallet("carol")["id"]
    bank.queue("timeout_after_processing")
    t = svc.topup(w, 500_000, "topup-tw-0001")
    svc.settle_topup(t["id"], succeeded=True)
    svc.settle_topup(t["id"], succeeded=False)  # too late, ignored
    assert svc.get_topup(t["id"])["status"] == "SUCCEEDED"
    assert balance_of(svc, w) == 500_000


# ---- transfer -------------------------------------------------------------
def test_small_transfer_is_free(svc, funded):
    alice, bob = funded
    r = svc.transfer(alice, bob, 200_000, "tr-small-0001")
    assert r["fee"] == 0
    assert (balance_of(svc, alice), balance_of(svc, bob)) == (800_000, 200_000)


def test_large_transfer_pays_a_fee_in_the_same_journal(svc):
    alice = svc.open_wallet("alice")["id"]
    bob = svc.open_wallet("bob")["id"]
    svc.topup(alice, 2_000_000, "seed-big-0001")
    r = svc.transfer(alice, bob, 1_500_000, "tr-big-0001")
    assert r["fee"] == 1_000
    assert balance_of(svc, alice) == 2_000_000 - 1_500_000 - 1_000
    assert balance_of(svc, bob) == 1_500_000
    assert system_balance(svc, "fee_revenue") == 1_000


def test_fee_counts_towards_the_balance_check(svc):
    """Exactly 1,000,000 in the wallet cannot send 1,000,000 plus a 1,000 fee."""
    alice = svc.open_wallet("alice")["id"]
    bob = svc.open_wallet("bob")["id"]
    svc.topup(alice, 1_000_000, "seed-fee-0001")
    with pytest.raises(InsufficientFunds):
        svc.transfer(alice, bob, 1_000_000, "tr-fee-0001")


def test_transfer_to_a_system_account_is_refused(svc, funded):
    alice, _ = funded
    with pytest.raises(ledger.UnknownAccount):
        svc.transfer(alice, svc.system["fee_revenue"], 10_000, "tr-sys-0001")


# ---- withdrawal -----------------------------------------------------------
def test_withdrawal_ok(svc, funded):
    alice, _ = funded
    w = svc.withdraw(alice, 300_000, "wd-ok-0001")
    assert w["status"] == "SUCCEEDED"
    assert balance_of(svc, alice) == 700_000
    assert system_balance(svc, "withdrawal_hold") == 0


def test_withdrawal_declined_releases_the_hold(svc, funded, bank):
    alice, _ = funded
    bank.queue("declined")
    w = svc.withdraw(alice, 300_000, "wd-no-0001")
    assert w["status"] == "FAILED"
    assert balance_of(svc, alice) == 1_000_000
    assert system_balance(svc, "withdrawal_hold") == 0


def test_withdrawal_timeout_keeps_money_on_hold(svc, funded, bank):
    """The money is out of the wallet (so it can't be spent twice) but not gone."""
    alice, bob = funded
    bank.queue("timeout_before_processing")
    w = svc.withdraw(alice, 900_000, "wd-to-0001")
    assert w["status"] == "PENDING"
    assert balance_of(svc, alice) == 100_000
    assert system_balance(svc, "withdrawal_hold") == 900_000
    with pytest.raises(InsufficientFunds):  # the held money cannot be transferred away
        svc.transfer(alice, bob, 200_000, "wd-to-spend-0001")


def test_cannot_withdraw_more_than_the_balance(svc, funded, bank):
    alice, _ = funded
    with pytest.raises(InsufficientFunds):
        svc.withdraw(alice, 1_000_001, "wd-big-0001")
    # the bank was never asked to pay out: only the seed top-up is on its books
    assert [s["direction"] for s in bank.statement()] == ["debit"]
