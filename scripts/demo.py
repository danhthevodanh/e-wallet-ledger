"""Walk through the whiteboard scenario end to end and print what happens.

    make demo    (needs Postgres: `make db` starts one in Docker)
"""
import os

from wallet import db, ledger
from wallet.bank import FakeBank
from wallet.recon import reconcile
from wallet.service import WalletService


def show(svc, title, *wallets):
    with svc.pool.connection() as conn:
        parts = [f"{name}={ledger.balance(conn, wid):>9,}" for name, wid in wallets]
        parts.append(f"bank_clearing={ledger.balance(conn, svc.system['bank_clearing']):>10,}")
        parts.append(f"hold={ledger.balance(conn, svc.system['withdrawal_hold']):>8,}")
    print(f"  {title:<44} " + "  ".join(parts))


def main():
    pool = db.make_pool(os.environ.get("DATABASE_URL"))
    db.apply_schema(pool)
    db.reset(pool)
    bank = FakeBank()
    svc = WalletService(pool, bank)
    svc.ensure_system_accounts()
    alice, bob = svc.open_wallet("alice")["id"], svc.open_wallet("bob")["id"]
    W = (("alice", alice), ("bob", bob))

    print("\n1. Top-up 500,000: the bank takes the money, but its answer is lost")
    bank.queue("timeout_after_processing")
    t = svc.topup(alice, 500_000, "demo-topup-0001")
    show(svc, f"top-up {t['id']} is {t['status']}, wallet not credited", *W)

    print("\n2. The app retries with the same Idempotency-Key")
    t = svc.topup(alice, 500_000, "demo-topup-0001")
    show(svc, f"same top-up {t['id']}, bank calls so far: {len(bank.statement())}", *W)

    print("\n3. End-of-day reconciliation reads the bank's statement")
    r = reconcile(svc, bank.statement())
    show(svc, f"settled: {r.settled_succeeded}", *W)

    print("\n4. Alice taps 'send 400,000' twice; the second request is a retry")
    for _ in range(2):
        res = svc.transfer(alice, bob, 400_000, "demo-transfer-0001")
    show(svc, f"journal {res['journal_id']} written once (replayed={res['replayed']})", *W)

    print("\n5. Bob withdraws 300,000; the bank never received the request")
    bank.queue("timeout_before_processing")
    w = svc.withdraw(bob, 300_000, "demo-withdraw-0001")
    show(svc, f"withdrawal {w['status']}: money on hold, not gone", *W)
    r = reconcile(svc, bank.statement())
    show(svc, f"after reconciliation: released {r.settled_failed}", *W)

    problems = svc.verify()
    print(f"\nverify_ledger: {'OK, the books balance' if not problems else problems}\n")
    pool.close()


if __name__ == "__main__":
    main()
