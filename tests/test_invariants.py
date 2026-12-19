"""Property-based test: random sequences of operations and bank answers.

Instead of writing cases by hand, Hypothesis generates hundreds of random
histories and checks that the rules hold after every one of them. When it
finds a failure it shrinks it to the smallest history that still fails.
"""
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from wallet import db
from wallet.bank import OUTCOMES
from wallet.ledger import InsufficientFunds
from wallet.recon import reconcile
from wallet.service import WalletService

op = st.one_of(
    st.tuples(st.just("topup"), st.integers(0, 2), st.integers(1, 500_000), st.sampled_from(OUTCOMES)),
    st.tuples(st.just("transfer"), st.integers(0, 2), st.integers(1, 1_500_000), st.integers(0, 2)),
    st.tuples(st.just("withdraw"), st.integers(0, 2), st.integers(1, 500_000), st.sampled_from(OUTCOMES)),
)


@settings(max_examples=60, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(ops=st.lists(op, min_size=1, max_size=25), retry_every=st.integers(2, 5))
def test_books_always_balance(pool, ops, retry_every):
    db.reset(pool)
    from wallet.bank import FakeBank
    bank = FakeBank()
    svc = WalletService(pool, bank)
    svc.ensure_system_accounts()
    wallets = [svc.open_wallet(f"user{i}")["id"] for i in range(3)]

    for n, (kind, who, amount, extra) in enumerate(ops):
        key = f"prop-{n:04d}"
        try:
            if kind == "topup":
                bank.queue(extra)
                svc.topup(wallets[who], amount, key)
            elif kind == "withdraw":
                bank.queue(extra)
                svc.withdraw(wallets[who], amount, key)
            elif who != extra:
                svc.transfer(wallets[who], wallets[extra], amount, key)
        except InsufficientFunds:
            pass
        if n % retry_every == 0 and kind == "transfer" and who != extra:  # a client retry
            try:
                svc.transfer(wallets[who], wallets[extra], amount, key)
            except InsufficientFunds:
                pass
        assert svc.verify() == [], f"books broken after op {n}: {kind}"

    # After the end-of-day run nothing is left PENDING and nothing is flagged.
    report = reconcile(svc, bank.statement())
    assert report.clean, report.flagged
    with pool.connection() as conn:
        pending = conn.execute(
            "SELECT (SELECT count(*) FROM topups WHERE status='PENDING') + "
            "(SELECT count(*) FROM withdrawals WHERE status='PENDING') AS n").fetchone()["n"]
        held = conn.execute("SELECT balance FROM accounts WHERE code='withdrawal_hold'").fetchone()
    assert pending == 0 and held["balance"] == 0
    assert svc.verify() == []

    # Money in the wallets equals what the bank says came in minus what went out.
    statement = bank.statement()
    net_at_bank = sum(r["amount"] if r["direction"] == "debit" else -r["amount"] for r in statement)
    with pool.connection() as conn:
        held_by_users = conn.execute(
            "SELECT COALESCE(SUM(balance),0) AS s FROM accounts WHERE kind IN ('wallet','fee_revenue')"
        ).fetchone()["s"]
    assert held_by_users == net_at_bank
