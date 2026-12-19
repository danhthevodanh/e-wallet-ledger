"""The double-entry core: post a balanced journal, read balances, verify.

Every movement of money is one *journal* made of two or more *entries*.
Each entry adds a signed amount to one account, and the amounts of a journal
always sum to zero, so money is never created or destroyed, only moved.

    top-up of 100,000 dong:   wallet:alice  +100,000
                              bank_clearing -100,000      (sum = 0)

All functions take an open connection whose transaction the caller owns, so
several ledger calls can be committed (or rolled back) together.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass

from psycopg import Connection


class LedgerError(Exception):
    """Base class for errors a caller is expected to handle."""


class UnknownAccount(LedgerError):
    pass


class InsufficientFunds(LedgerError):
    pass


class IdempotencyConflict(LedgerError):
    """The idempotency key was already used for a *different* request."""


class UnbalancedJournal(LedgerError):
    pass


@dataclass(frozen=True)
class Line:
    account_id: int
    amount: int  # signed, in dong


@dataclass(frozen=True)
class Posted:
    journal_id: int
    replayed: bool  # True when the key was seen before and nothing new was written


def create_account(conn: Connection, code: str, kind: str, owner: str | None = None,
                   allow_negative: bool = False) -> dict:
    return conn.execute(
        """INSERT INTO accounts (code, kind, owner, allow_negative)
           VALUES (%s, %s, %s, %s) RETURNING *""",
        (code, kind, owner, allow_negative),
    ).fetchone()


def get_account(conn: Connection, account_id: int) -> dict:
    row = conn.execute("SELECT * FROM accounts WHERE id = %s", (account_id,)).fetchone()
    if row is None:
        raise UnknownAccount(f"account {account_id} does not exist")
    return row


def account_by_code(conn: Connection, code: str) -> dict | None:
    return conn.execute("SELECT * FROM accounts WHERE code = %s", (code,)).fetchone()


def post_journal(conn: Connection, *, kind: str, idempotency_key: str, lines: list[Line],
                 reference: str | None = None) -> Posted:
    """Write one balanced journal, exactly once per idempotency key."""
    if len(lines) < 2:
        raise UnbalancedJournal("a journal needs at least two entries")
    if any(not isinstance(line.amount, int) or line.amount == 0 for line in lines):
        raise UnbalancedJournal("every entry needs a non-zero whole number of dong")
    if sum(line.amount for line in lines) != 0:
        raise UnbalancedJournal("entries must sum to zero")

    # Net change per account (one account may appear in several lines).
    delta: dict[int, int] = defaultdict(int)
    for line in lines:
        delta[line.account_id] += line.amount

    # Lock every account this journal touches, always in id order. Two
    # transfers A->B and B->A then wait for each other instead of deadlocking,
    # and nobody else can spend the same balance until we commit.
    ids = sorted(delta)
    locked = conn.execute(
        "SELECT id, allow_negative, balance FROM accounts WHERE id = ANY(%s) ORDER BY id FOR UPDATE",
        (ids,),
    ).fetchall()
    if len(locked) != len(ids):
        missing = set(ids) - {row["id"] for row in locked}
        raise UnknownAccount(f"unknown account(s): {sorted(missing)}")

    # Checked after the locks: a concurrent request with the same key that got
    # the locks first has committed by now, so we see its journal.
    existing = conn.execute(
        "SELECT id FROM journals WHERE idempotency_key = %s", (idempotency_key,)
    ).fetchone()
    if existing:
        return _replay(conn, existing["id"], lines)

    for row in locked:
        new_balance = row["balance"] + delta[row["id"]]
        if new_balance < 0 and not row["allow_negative"]:
            raise InsufficientFunds(
                f"account {row['id']} has {row['balance']} dong, needs {-delta[row['id']]}"
            )

    journal = conn.execute(
        """INSERT INTO journals (idempotency_key, kind, reference) VALUES (%s, %s, %s)
           ON CONFLICT (idempotency_key) DO NOTHING RETURNING id""",
        (idempotency_key, kind, reference),
    ).fetchone()
    if journal is None:  # same key, different accounts, committed in between
        existing = conn.execute(
            "SELECT id FROM journals WHERE idempotency_key = %s", (idempotency_key,)
        ).fetchone()
        return _replay(conn, existing["id"], lines)

    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO entries (journal_id, account_id, amount) VALUES (%s, %s, %s)",
            [(journal["id"], line.account_id, line.amount) for line in lines],
        )
        cur.executemany(
            "UPDATE accounts SET balance = balance + %s WHERE id = %s",
            [(amount, account_id) for account_id, amount in delta.items()],
        )
    return Posted(journal_id=journal["id"], replayed=False)


def _replay(conn: Connection, journal_id: int, lines: list[Line]) -> Posted:
    """Same key again: fine if it is the same request, an error otherwise."""
    stored = conn.execute(
        "SELECT account_id, amount FROM entries WHERE journal_id = %s", (journal_id,)
    ).fetchall()
    if Counter((r["account_id"], r["amount"]) for r in stored) != Counter(
        (line.account_id, line.amount) for line in lines
    ):
        raise IdempotencyConflict("idempotency key already used for a different request")
    return Posted(journal_id=journal_id, replayed=True)


def balance(conn: Connection, account_id: int) -> int:
    return get_account(conn, account_id)["balance"]


def entries_for(conn: Connection, account_id: int, limit: int = 20) -> list[dict]:
    return conn.execute(
        """SELECT e.id, e.journal_id, j.kind, j.reference, e.amount, j.created_at
           FROM entries e JOIN journals j ON j.id = e.journal_id
           WHERE e.account_id = %s ORDER BY e.id DESC LIMIT %s""",
        (account_id, limit),
    ).fetchall()


def verify_ledger(conn: Connection) -> list[str]:
    """Check the books from scratch. Returns a list of problems (empty = OK).

    This is the same idea as a data-quality gate in a pipeline: the rules are
    enforced on write, and this job proves after the fact that they held.
    """
    problems = []
    total = conn.execute("SELECT COALESCE(SUM(amount), 0) AS s FROM entries").fetchone()["s"]
    if total != 0:
        problems.append(f"all entries sum to {total}, expected 0")
    for row in conn.execute(
        """SELECT j.id, SUM(e.amount) AS s FROM journals j JOIN entries e ON e.journal_id = j.id
           GROUP BY j.id HAVING SUM(e.amount) <> 0"""
    ):
        problems.append(f"journal {row['id']} sums to {row['s']}")
    for row in conn.execute(
        """SELECT a.id, a.balance, COALESCE(SUM(e.amount), 0) AS real
           FROM accounts a LEFT JOIN entries e ON e.account_id = a.id
           GROUP BY a.id HAVING a.balance <> COALESCE(SUM(e.amount), 0)"""
    ):
        problems.append(
            f"account {row['id']} caches balance {row['balance']} but its entries sum to {row['real']}"
        )
    for row in conn.execute(
        "SELECT id, balance FROM accounts WHERE NOT allow_negative AND balance < 0"
    ):
        problems.append(f"account {row['id']} is negative: {row['balance']}")
    return problems
