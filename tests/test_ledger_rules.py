"""The ledger's hard rules, checked directly against the database.

These go around the Python service on purpose: they prove the database
itself refuses bad data, even from code that skips our checks.
"""
import psycopg
import pytest

from wallet import ledger
from wallet.ledger import IdempotencyConflict, InsufficientFunds, Line, UnbalancedJournal

from .conftest import balance_of


def test_unbalanced_journal_is_refused_by_python(svc, funded):
    alice, bob = funded
    with svc.pool.connection() as conn, pytest.raises(UnbalancedJournal):
        ledger.post_journal(conn, kind="bad", idempotency_key="k-unbalanced",
                            lines=[Line(alice, -100), Line(bob, 90)])


def test_unbalanced_journal_is_refused_by_the_database_too(svc, funded):
    """Even raw SQL that skips post_journal cannot commit an unbalanced journal."""
    alice, _ = funded
    with pytest.raises(psycopg.errors.RaiseException, match="unbalanced"):
        with svc.pool.connection() as conn:
            j = conn.execute("INSERT INTO journals (idempotency_key, kind) VALUES ('raw', 'x') "
                             "RETURNING id").fetchone()
            conn.execute("INSERT INTO entries (journal_id, account_id, amount) VALUES (%s, %s, 500)",
                         (j["id"], alice))
    # the whole transaction was rolled back
    with svc.pool.connection() as conn:
        assert conn.execute("SELECT count(*) AS n FROM journals WHERE idempotency_key='raw'"
                            ).fetchone()["n"] == 0


@pytest.mark.parametrize("statement", [
    "UPDATE entries SET amount = amount * 2",
    "DELETE FROM entries",
    "UPDATE journals SET kind = 'edited'",
    "DELETE FROM journals",
])
def test_history_is_append_only(svc, funded, statement):
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        with svc.pool.connection() as conn:
            conn.execute(statement)


def test_wallet_cannot_go_negative_even_with_raw_sql(svc, funded):
    _, bob = funded
    with pytest.raises(psycopg.errors.CheckViolation):
        with svc.pool.connection() as conn:
            conn.execute("UPDATE accounts SET balance = -1 WHERE id = %s", (bob,))


def test_overdraft_is_refused_and_nothing_is_written(svc, funded):
    alice, bob = funded
    with pytest.raises(InsufficientFunds):
        svc.transfer(alice, bob, 1_000_001, "too-much-0001")
    assert balance_of(svc, alice) == 1_000_000
    assert balance_of(svc, bob) == 0


def test_same_key_same_request_is_written_once(svc, funded):
    alice, bob = funded
    first = svc.transfer(alice, bob, 100_000, "dup-key-0001")
    again = svc.transfer(alice, bob, 100_000, "dup-key-0001")
    assert again["journal_id"] == first["journal_id"]
    assert (first["replayed"], again["replayed"]) == (False, True)
    assert balance_of(svc, bob) == 100_000


def test_same_key_different_request_is_a_conflict(svc, funded):
    alice, bob = funded
    svc.transfer(alice, bob, 100_000, "dup-key-0002")
    with pytest.raises(IdempotencyConflict):
        svc.transfer(alice, bob, 200_000, "dup-key-0002")
    assert balance_of(svc, bob) == 100_000


def test_amounts_must_be_whole_dong(svc, funded):
    alice, bob = funded
    with svc.pool.connection() as conn, pytest.raises(UnbalancedJournal):
        ledger.post_journal(conn, kind="x", idempotency_key="float-0001",
                            lines=[Line(alice, -0.5), Line(bob, 0.5)])


def test_verify_catches_a_cached_balance_that_drifted(svc, funded):
    """verify_ledger is the safety net: here a buggy job edits the cache."""
    alice, _ = funded
    with svc.pool.connection() as conn:
        conn.execute("UPDATE accounts SET balance = balance + 1 WHERE id = %s", (alice,))
    problems = svc.verify()
    assert len(problems) == 1 and "caches balance 1000001" in problems[0]
    with svc.pool.connection() as conn:  # undo, so the fixture's final check passes
        conn.execute("UPDATE accounts SET balance = balance - 1 WHERE id = %s", (alice,))
