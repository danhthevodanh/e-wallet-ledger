"""Many requests at the same moment: the cases a single-user test never sees."""
from concurrent.futures import ThreadPoolExecutor

from wallet.ledger import InsufficientFunds

from .conftest import balance_of


def run_parallel(fn, args_list, workers=20):
    def safe(args):
        try:
            return fn(*args)
        except InsufficientFunds:
            return "insufficient"
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(safe, args_list))


def test_double_spend_race_cannot_overdraw(svc):
    """Alice has 100,000. Twenty requests try to send 80,000 at the same time."""
    alice = svc.open_wallet("alice")["id"]
    bob = svc.open_wallet("bob")["id"]
    svc.topup(alice, 100_000, "race-seed-0001")
    results = run_parallel(svc.transfer,
                           [(alice, bob, 80_000, f"race-{i:04d}") for i in range(20)])
    assert sum(r != "insufficient" for r in results) == 1
    assert balance_of(svc, alice) == 20_000
    assert balance_of(svc, bob) == 80_000


def test_same_request_sent_twenty_times_at_once_is_paid_once(svc, funded):
    alice, bob = funded
    results = run_parallel(svc.transfer, [(alice, bob, 50_000, "same-key-0001")] * 20)
    assert len({r["journal_id"] for r in results}) == 1
    assert balance_of(svc, bob) == 50_000


def test_opposite_transfers_do_not_deadlock(svc):
    """A->B and B->A in parallel would deadlock without the id-ordered locks."""
    a = svc.open_wallet("a")["id"]
    b = svc.open_wallet("b")["id"]
    svc.topup(a, 500_000, "dl-seed-a-0001")
    svc.topup(b, 500_000, "dl-seed-b-0001")
    jobs = [(a, b, 1_000, f"dl-ab-{i:04d}") for i in range(30)] + \
           [(b, a, 1_000, f"dl-ba-{i:04d}") for i in range(30)]
    results = run_parallel(svc.transfer, jobs)
    assert all(isinstance(r, dict) for r in results)
    assert balance_of(svc, a) + balance_of(svc, b) == 1_000_000


def test_duplicate_withdrawal_requests_hold_once(svc, funded):
    alice, _ = funded
    results = run_parallel(svc.withdraw, [(alice, 300_000, "wd-twin-0001")] * 10)
    assert len({r["id"] for r in results}) == 1
    assert balance_of(svc, alice) == 700_000
