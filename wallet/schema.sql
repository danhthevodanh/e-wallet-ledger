-- E-wallet ledger schema.
--
-- The rules that keep money correct live here, in the database, not only in
-- Python: a bug in application code (or a second service writing to the same
-- tables) still cannot break them.
--
--   1. Every journal balances: its entries sum to zero (deferred trigger).
--   2. Entries and journals are append-only: UPDATE and DELETE are refused.
--      A mistake is corrected by a new, reversing journal.
--   3. A wallet can never go below zero (CHECK on the cached balance).
--   4. The same request can only be posted once (UNIQUE idempotency_key).

CREATE TABLE IF NOT EXISTS accounts (
    id             BIGSERIAL PRIMARY KEY,
    code           TEXT NOT NULL UNIQUE,
    kind           TEXT NOT NULL CHECK (kind IN (
                       'wallet',          -- a customer's balance (what MoMo owes them)
                       'bank_clearing',   -- money on its way to / from partner banks
                       'withdrawal_hold', -- money reserved for a withdrawal in flight
                       'fee_revenue'      -- fees the company has earned
                   )),
    owner          TEXT,
    allow_negative BOOLEAN NOT NULL DEFAULT FALSE,
    -- Cached sum of this account's entries, updated in the same transaction
    -- as the entries. verify_ledger() checks it against the real sum.
    balance        BIGINT NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT balance_not_negative CHECK (allow_negative OR balance >= 0)
);

CREATE TABLE IF NOT EXISTS journals (
    id              BIGSERIAL PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    kind            TEXT NOT NULL,   -- topup | transfer | withdrawal_hold | ...
    reference       TEXT,            -- e.g. the top-up or withdrawal id
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS entries (
    id         BIGSERIAL PRIMARY KEY,
    journal_id BIGINT NOT NULL REFERENCES journals(id),
    account_id BIGINT NOT NULL REFERENCES accounts(id),
    -- Signed amount in dong (VND has no minor unit). Never a float.
    amount     BIGINT NOT NULL CHECK (amount <> 0)
);
CREATE INDEX IF NOT EXISTS entries_account_idx ON entries(account_id);
CREATE INDEX IF NOT EXISTS entries_journal_idx ON entries(journal_id);

-- Payment state machines. These rows DO change (PENDING -> SUCCEEDED/FAILED);
-- the money they move is recorded only in the append-only tables above.
CREATE TABLE IF NOT EXISTS topups (
    id              BIGSERIAL PRIMARY KEY,
    wallet_id       BIGINT NOT NULL REFERENCES accounts(id),
    amount          BIGINT NOT NULL CHECK (amount > 0),
    idempotency_key TEXT NOT NULL UNIQUE,
    bank_ref        TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL CHECK (status IN ('PENDING', 'SUCCEEDED', 'FAILED')),
    journal_id      BIGINT REFERENCES journals(id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS withdrawals (
    id                BIGSERIAL PRIMARY KEY,
    wallet_id         BIGINT NOT NULL REFERENCES accounts(id),
    amount            BIGINT NOT NULL CHECK (amount > 0),
    idempotency_key   TEXT NOT NULL UNIQUE,
    bank_ref          TEXT NOT NULL UNIQUE,
    status            TEXT NOT NULL CHECK (status IN ('PENDING', 'SUCCEEDED', 'FAILED')),
    hold_journal_id   BIGINT NOT NULL REFERENCES journals(id),
    settle_journal_id BIGINT REFERENCES journals(id),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Rule 1: a journal's entries must sum to zero. Checked at COMMIT (deferred),
-- so a journal can be written entry by entry inside one transaction.
CREATE OR REPLACE FUNCTION check_journal_balanced() RETURNS trigger AS $$
DECLARE
    total BIGINT;
BEGIN
    SELECT COALESCE(SUM(amount), 0) INTO total FROM entries WHERE journal_id = NEW.journal_id;
    IF total <> 0 THEN
        RAISE EXCEPTION 'journal % is unbalanced: entries sum to %', NEW.journal_id, total;
    END IF;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS entries_balanced ON entries;
CREATE CONSTRAINT TRIGGER entries_balanced
    AFTER INSERT ON entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION check_journal_balanced();

-- Rule 2: append-only.
CREATE OR REPLACE FUNCTION refuse_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: post a reversing journal instead', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS entries_append_only ON entries;
CREATE TRIGGER entries_append_only BEFORE UPDATE OR DELETE ON entries
    FOR EACH ROW EXECUTE FUNCTION refuse_change();

DROP TRIGGER IF EXISTS journals_append_only ON journals;
CREATE TRIGGER journals_append_only BEFORE UPDATE OR DELETE ON journals
    FOR EACH ROW EXECUTE FUNCTION refuse_change();
