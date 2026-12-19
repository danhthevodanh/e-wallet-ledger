"""End-of-day reconciliation: settle what timed out, flag what must not be auto-fixed."""
from wallet.recon import reconcile

from .conftest import balance_of


def run(svc, bank):
    return reconcile(svc, bank.statement())


def test_clean_day_matches_everything(svc, funded, bank):
    alice, bob = funded
    svc.withdraw(alice, 100_000, "rc-clean-0001")
    report = run(svc, bank)
    assert report.clean and report.matched == 2  # seed top-up + withdrawal


def test_topup_whose_answer_was_lost_is_credited(svc, bank):
    """The case from the whiteboard: bank took the money, the answer was lost."""
    w = svc.open_wallet("dan")["id"]
    bank.queue("timeout_after_processing")
    t = svc.topup(w, 500_000, "rc-lost-0001")
    assert balance_of(svc, w) == 0

    report = run(svc, bank)
    assert report.settled_succeeded == [f"topup {t['id']} ({t['bank_ref']})"]
    assert balance_of(svc, w) == 500_000
    assert report.clean


def test_topup_the_bank_never_received_is_failed(svc, bank):
    w = svc.open_wallet("dan")["id"]
    bank.queue("timeout_before_processing")
    t = svc.topup(w, 500_000, "rc-never-0001")
    report = run(svc, bank)
    assert report.settled_failed == [f"topup {t['id']} ({t['bank_ref']})"]
    assert svc.get_topup(t["id"])["status"] == "FAILED"
    assert balance_of(svc, w) == 0


def test_withdrawal_timeouts_resolve_both_ways(svc, funded, bank):
    alice, _ = funded
    bank.queue("timeout_after_processing", "timeout_before_processing")
    paid = svc.withdraw(alice, 100_000, "rc-wd-0001")
    lost = svc.withdraw(alice, 200_000, "rc-wd-0002")
    assert balance_of(svc, alice) == 700_000  # both still on hold

    run(svc, bank)
    assert svc.get_withdrawal(paid["id"])["status"] == "SUCCEEDED"
    assert svc.get_withdrawal(lost["id"])["status"] == "FAILED"
    assert balance_of(svc, alice) == 900_000  # the lost one was given back


def test_amount_mismatch_is_flagged_not_fixed(svc, bank):
    w = svc.open_wallet("dan")["id"]
    bank.queue("timeout_after_processing")
    t = svc.topup(w, 500_000, "rc-diff-0001")
    bank.tamper(t["bank_ref"], 50_000)
    report = run(svc, bank)
    assert not report.clean and "we have 500000, bank has 50000" in report.flagged[0]
    assert svc.get_topup(t["id"])["status"] == "PENDING"  # a person decides
    assert balance_of(svc, w) == 0


def test_succeeded_here_but_missing_at_bank_is_flagged(svc, funded, bank):
    bank.processed.clear()  # the bank lost its record of the seed top-up
    report = run(svc, bank)
    assert any("missing at the bank" in f for f in report.flagged)


def test_unknown_bank_record_is_flagged(svc, bank):
    bank.processed["TOP-ghost"] = {"bank_ref": "TOP-ghost", "direction": "debit",
                                   "amount": 1, "value_date": "2026-12-20"}
    report = run(svc, bank)
    assert report.flagged == ["bank record TOP-ghost matches nothing on our side"]


def test_running_reconciliation_twice_changes_nothing_more(svc, bank):
    w = svc.open_wallet("dan")["id"]
    bank.queue("timeout_after_processing")
    svc.topup(w, 500_000, "rc-twice-0001")
    run(svc, bank)
    second = run(svc, bank)
    assert second.settled_succeeded == [] and second.clean
    assert balance_of(svc, w) == 500_000
