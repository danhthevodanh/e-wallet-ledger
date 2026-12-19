"""Wallet operations built on the ledger: top-up, transfer, withdrawal.

Two rules shape every operation here:

* Never hold a database transaction open while waiting for the bank. A slow
  bank would keep account rows locked and stall every other payment. So each
  bank operation is: record the intent (commit) -> call the bank -> record
  the result (commit).
* Never guess. If the bank times out, the operation stays PENDING and
  reconciliation settles it from the bank's own records later.
"""
from __future__ import annotations

import uuid

from psycopg_pool import ConnectionPool

from . import ledger
from .bank import BankTimeout, FakeBank
from .ledger import IdempotencyConflict, Line, LedgerError

SYSTEM_ACCOUNTS = {
    # code:            (kind,              allow_negative)
    "bank_clearing":   ("bank_clearing",   True),
    "withdrawal_hold": ("withdrawal_hold", False),
    "fee_revenue":     ("fee_revenue",     False),
}


def transfer_fee(amount: int) -> int:
    """Demo fee rule (not MoMo's real pricing): free below 1,000,000 dong,
    a flat 1,000 dong from there on. It exists so that a transfer shows a
    journal with three entries instead of two."""
    return 0 if amount < 1_000_000 else 1_000


class NotFound(LedgerError):
    pass


class WalletService:
    def __init__(self, pool: ConnectionPool, bank: FakeBank):
        self.pool = pool
        self.bank = bank
        self.system: dict[str, int] = {}

    # ---- setup -----------------------------------------------------------
    def ensure_system_accounts(self) -> None:
        with self.pool.connection() as conn:
            for code, (kind, allow_negative) in SYSTEM_ACCOUNTS.items():
                row = ledger.account_by_code(conn, code) or ledger.create_account(
                    conn, code, kind, allow_negative=allow_negative
                )
                self.system[code] = row["id"]

    def open_wallet(self, owner: str) -> dict:
        with self.pool.connection() as conn:
            return ledger.create_account(conn, f"wallet:{uuid.uuid4().hex[:12]}", "wallet", owner)

    def wallet(self, wallet_id: int) -> dict:
        with self.pool.connection() as conn:
            account = ledger.get_account(conn, wallet_id)
            if account["kind"] != "wallet":
                raise ledger.UnknownAccount(f"account {wallet_id} is not a wallet")
            account["entries"] = ledger.entries_for(conn, wallet_id)
            return account

    # ---- transfer: wallet to wallet, no bank involved ----------------------
    def transfer(self, from_id: int, to_id: int, amount: int, idempotency_key: str) -> dict:
        if from_id == to_id:
            raise LedgerError("cannot transfer to the same wallet")
        if amount <= 0:
            raise LedgerError("amount must be positive")
        fee = transfer_fee(amount)
        lines = [Line(from_id, -(amount + fee)), Line(to_id, amount)]
        if fee:
            lines.append(Line(self.system["fee_revenue"], fee))
        with self.pool.connection() as conn:
            for wallet_id in (from_id, to_id):
                if ledger.get_account(conn, wallet_id)["kind"] != "wallet":
                    raise ledger.UnknownAccount(f"account {wallet_id} is not a wallet")
            posted = ledger.post_journal(
                conn, kind="transfer", idempotency_key=f"transfer:{idempotency_key}", lines=lines
            )
        return {"journal_id": posted.journal_id, "replayed": posted.replayed,
                "amount": amount, "fee": fee}

    # ---- top-up: bank account -> wallet ------------------------------------
    def topup(self, wallet_id: int, amount: int, idempotency_key: str) -> dict:
        if amount <= 0:
            raise LedgerError("amount must be positive")
        # Step 1: record the intent. No money moves yet.
        with self.pool.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM topups WHERE idempotency_key = %s", (idempotency_key,)
            ).fetchone()
            if existing:
                if (existing["wallet_id"], existing["amount"]) != (wallet_id, amount):
                    raise IdempotencyConflict("idempotency key already used for a different top-up")
                return existing  # a retry: do not charge the customer again
            if ledger.get_account(conn, wallet_id)["kind"] != "wallet":
                raise ledger.UnknownAccount(f"account {wallet_id} is not a wallet")
            topup = conn.execute(
                """INSERT INTO topups (wallet_id, amount, idempotency_key, bank_ref, status)
                   VALUES (%s, %s, %s, %s, 'PENDING')
                   ON CONFLICT (idempotency_key) DO NOTHING RETURNING *""",
                (wallet_id, amount, idempotency_key, f"TOP-{uuid.uuid4().hex[:16]}"),
            ).fetchone()
            if topup is None:  # the same request arrived twice at the same moment
                return self._existing("topups", idempotency_key, wallet_id, amount)

        # Step 2: ask the bank, with no transaction open.
        try:
            outcome = self.bank.debit_customer(topup["bank_ref"], amount)
        except BankTimeout:
            return self.get_topup(topup["id"])  # stays PENDING; the wallet is NOT credited

        # Step 3: record the answer.
        return self.settle_topup(topup["id"], succeeded=(outcome == "ok"))

    def settle_topup(self, topup_id: int, succeeded: bool) -> dict:
        """Move a PENDING top-up to its final state. Safe to call twice: the
        live path and reconciliation may both try, and only one wins."""
        with self.pool.connection() as conn:
            topup = conn.execute(
                "SELECT * FROM topups WHERE id = %s FOR UPDATE", (topup_id,)
            ).fetchone()
            if topup is None:
                raise NotFound(f"top-up {topup_id} does not exist")
            if topup["status"] != "PENDING":
                return topup
            journal_id = None
            if succeeded:
                journal_id = ledger.post_journal(
                    conn, kind="topup", idempotency_key=f"topup:{topup_id}",
                    reference=f"topup:{topup_id}",
                    lines=[Line(topup["wallet_id"], topup["amount"]),
                           Line(self.system["bank_clearing"], -topup["amount"])],
                ).journal_id
            return conn.execute(
                """UPDATE topups SET status = %s, journal_id = %s, updated_at = now()
                   WHERE id = %s RETURNING *""",
                ("SUCCEEDED" if succeeded else "FAILED", journal_id, topup_id),
            ).fetchone()

    def get_topup(self, topup_id: int) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT * FROM topups WHERE id = %s", (topup_id,)).fetchone()
        if row is None:
            raise NotFound(f"top-up {topup_id} does not exist")
        return row

    # ---- withdrawal: wallet -> bank account --------------------------------
    def withdraw(self, wallet_id: int, amount: int, idempotency_key: str) -> dict:
        if amount <= 0:
            raise LedgerError("amount must be positive")
        # Step 1: reserve the money at once (wallet -> hold), so it cannot be
        # spent twice while the bank is working. Unlike a top-up, this side
        # must move first: the customer must not be able to transfer the same
        # dong away while we are paying it out.
        with self.pool.connection() as conn:
            existing = conn.execute(
                "SELECT * FROM withdrawals WHERE idempotency_key = %s", (idempotency_key,)
            ).fetchone()
            if existing:
                if (existing["wallet_id"], existing["amount"]) != (wallet_id, amount):
                    raise IdempotencyConflict("idempotency key already used for a different withdrawal")
                return existing
            if ledger.get_account(conn, wallet_id)["kind"] != "wallet":
                raise ledger.UnknownAccount(f"account {wallet_id} is not a wallet")
            hold = ledger.post_journal(
                conn, kind="withdrawal_hold", idempotency_key=f"withdrawal-hold:{idempotency_key}",
                lines=[Line(wallet_id, -amount), Line(self.system["withdrawal_hold"], amount)],
            )
            if hold.replayed:  # a concurrent twin committed first; return its row
                return self._existing("withdrawals", idempotency_key, wallet_id, amount)
            withdrawal = conn.execute(
                """INSERT INTO withdrawals
                   (wallet_id, amount, idempotency_key, bank_ref, status, hold_journal_id)
                   VALUES (%s, %s, %s, %s, 'PENDING', %s) RETURNING *""",
                (wallet_id, amount, idempotency_key, f"WDR-{uuid.uuid4().hex[:16]}", hold.journal_id),
            ).fetchone()

        # Step 2: ask the bank to pay out.
        try:
            outcome = self.bank.credit_customer(withdrawal["bank_ref"], amount)
        except BankTimeout:
            return self.get_withdrawal(withdrawal["id"])  # money stays on hold

        # Step 3: settle.
        return self.settle_withdrawal(withdrawal["id"], succeeded=(outcome == "ok"))

    def settle_withdrawal(self, withdrawal_id: int, succeeded: bool) -> dict:
        with self.pool.connection() as conn:
            w = conn.execute(
                "SELECT * FROM withdrawals WHERE id = %s FOR UPDATE", (withdrawal_id,)
            ).fetchone()
            if w is None:
                raise NotFound(f"withdrawal {withdrawal_id} does not exist")
            if w["status"] != "PENDING":
                return w
            hold, amount = self.system["withdrawal_hold"], w["amount"]
            if succeeded:  # the money left: hold -> bank
                lines = [Line(hold, -amount), Line(self.system["bank_clearing"], amount)]
                kind = "withdrawal_settle"
            else:          # the bank refused: give it back, hold -> wallet
                lines = [Line(hold, -amount), Line(w["wallet_id"], amount)]
                kind = "withdrawal_release"
            posted = ledger.post_journal(
                conn, kind=kind, idempotency_key=f"withdrawal-settle:{withdrawal_id}",
                reference=f"withdrawal:{withdrawal_id}", lines=lines,
            )
            return conn.execute(
                """UPDATE withdrawals SET status = %s, settle_journal_id = %s, updated_at = now()
                   WHERE id = %s RETURNING *""",
                ("SUCCEEDED" if succeeded else "FAILED", posted.journal_id, withdrawal_id),
            ).fetchone()

    def get_withdrawal(self, withdrawal_id: int) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute("SELECT * FROM withdrawals WHERE id = %s", (withdrawal_id,)).fetchone()
        if row is None:
            raise NotFound(f"withdrawal {withdrawal_id} does not exist")
        return row

    def _existing(self, table: str, idempotency_key: str, wallet_id: int, amount: int) -> dict:
        with self.pool.connection() as conn:
            row = conn.execute(
                f"SELECT * FROM {table} WHERE idempotency_key = %s", (idempotency_key,)
            ).fetchone()
        if (row["wallet_id"], row["amount"]) != (wallet_id, amount):
            raise IdempotencyConflict("idempotency key already used for a different request")
        return row

    # ---- checks ------------------------------------------------------------
    def verify(self) -> list[str]:
        with self.pool.connection() as conn:
            return ledger.verify_ledger(conn)
