# e-wallet-ledger

[![CI](https://github.com/danhthevodanh/e-wallet-ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/danhthevodanh/e-wallet-ledger/actions/workflows/ci.yml)

A small e-wallet (think MoMo, GrabPay, Venmo) built on a **double-entry ledger**, with the part
that real payment systems spend most of their effort on: what to do when the bank does not answer.

- Top-up, wallet-to-wallet transfer and withdrawal over a FastAPI API, on PostgreSQL.
- A fake partner bank that can approve, decline, or **time out** (with or without having moved the money).
- End-of-day **reconciliation** against the bank's statement that settles what timed out and flags what it must not fix alone.
- 48 tests, including race conditions (20 parallel requests) and a property-based test that runs random histories.

```bash
make db        # Postgres 16 in Docker
make install
make test      # 48 passed
make demo      # the scenario below, printed step by step
make run       # API docs at http://localhost:8000/docs
```

## The problem it solves

A customer tops up 500,000 dong. The bank takes the money, but its answer to the wallet is lost on the
network. What should the wallet do?

- **Credit the wallet anyway?** If the bank in fact never received the request, the company has just
  given away 500,000 dong.
- **Report a failure?** The customer was charged and sees nothing. They retry, and pay twice.

This project does neither. The top-up stays `PENDING` and the wallet is not credited. Retries with the
same `Idempotency-Key` return the same top-up instead of charging again. At the end of the day,
reconciliation reads the bank's own statement: if the bank processed it, the top-up is credited; if
not, it fails. `make demo` shows exactly this:

```
1. Top-up 500,000: the bank takes the money, but its answer is lost
  top-up 1 is PENDING, wallet not credited     alice=        0  bob=        0  bank_clearing=         0
3. End-of-day reconciliation reads the bank's statement
  settled: ['topup 1 (TOP-7a31acdd8d244b55)']  alice=  500,000  bob=        0  bank_clearing=  -500,000
4. Alice taps 'send 400,000' twice; the second request is a retry
  journal 2 written once (replayed=True)       alice=  100,000  bob=  400,000  bank_clearing=  -500,000
5. Bob withdraws 300,000; the bank never received the request
  withdrawal PENDING: money on hold, not gone  alice=  100,000  bob=  100,000  hold= 300,000
  after reconciliation: released [...]         alice=  100,000  bob=  400,000  hold=       0
verify_ledger: OK, the books balance
```

```mermaid
sequenceDiagram
    participant App
    participant Wallet as Wallet service
    participant DB as Ledger (Postgres)
    participant Bank
    App->>Wallet: POST /topups (Idempotency-Key)
    Wallet->>DB: insert top-up PENDING, commit
    Wallet->>Bank: debit customer (no DB transaction open)
    Bank--xWallet: timeout
    Wallet-->>App: 200 PENDING, wallet not credited
    Note over Wallet,Bank: end of day
    Bank->>Wallet: statement file
    Wallet->>DB: bank processed it: post journal, SUCCEEDED
```

## How the ledger works

Every movement of money is one **journal** of two or more **entries**. Each entry adds a signed
amount to one account, and a journal's entries always sum to zero: money is moved, never created.

| Operation | Entries |
|---|---|
| Top-up 500,000 | `wallet:alice +500,000`, `bank_clearing −500,000` |
| Transfer 1,500,000 (fee 1,000) | `wallet:alice −1,501,000`, `wallet:bob +1,500,000`, `fee_revenue +1,000` |
| Withdrawal 300,000, step 1 | `wallet:bob −300,000`, `withdrawal_hold +300,000` |
| ... bank paid out | `withdrawal_hold −300,000`, `bank_clearing +300,000` |
| ... bank refused | `withdrawal_hold −300,000`, `wallet:bob +300,000` |

`bank_clearing` is the mirror of the money held for customers at the bank: −500,000 there means
500,000 real dong in the company's bank account that belong to wallets. Because all balances sum to
zero, any bug that creates or loses money shows up as a non-zero total.

The rules that keep money correct are enforced **by the database**, so a bug in Python, or another
service writing to the same tables, still cannot break them:

1. **Balanced journals:** a deferred constraint trigger refuses to commit a journal whose entries do not sum to zero.
2. **Append-only history:** `UPDATE` and `DELETE` on entries and journals raise an error. A mistake is corrected by a new reversing journal, so the history stays auditable.
3. **No negative wallets:** a `CHECK` constraint on the balance.
4. **Exactly once:** a `UNIQUE` idempotency key per journal, per top-up, per withdrawal.

`verify_ledger()` (also at `GET /admin/verify`) recomputes everything from the entries and reports any
drift. It is the after-the-fact proof that the write-time rules held, the same idea as the quality gates
in [finance-elt-pipeline](https://github.com/danhthevodanh/finance-elt-pipeline).

## Design decisions

| Decision | Chosen | Alternatives | Why |
|---|---|---|---|
| Ledger engine | Own schema in PostgreSQL | [TigerBeetle](https://github.com/tigerbeetle/tigerbeetle), [Formance](https://github.com/formancehq/ledger), [Blnk](https://github.com/blnkfinance/blnk), [pgledger](https://github.com/pgr0ss/pgledger) | Those are the right choice in production. Here the point is to show the mechanics, so I borrowed their ideas instead: pgledger's "balances live in Postgres next to the entries", TigerBeetle's and Blnk's two-step "pending / inflight" transfers, which became the withdrawal hold. |
| Money type | `BIGINT` dong | `NUMERIC`, `float` | VND has no minor unit. Integers cannot round; floats can. |
| Concurrency | `SELECT … FOR UPDATE`, accounts locked in id order | Optimistic version column; `SERIALIZABLE` + retry | Simplest correct option at this scale. Fixed lock order means A→B and B→A cannot deadlock (tested). |
| Bank call | Outside any DB transaction: record intent, commit, call, record result | One transaction around everything | A slow bank would otherwise keep wallet rows locked and stall every other payment. |
| On timeout | Stay `PENDING`, resolve from the bank statement | Credit optimistically; fail immediately | Both alternatives are wrong in one of the two real cases (see above). |
| Withdrawal | Hold the money first, then call the bank | Debit only after the bank confirms | Otherwise the customer could transfer the same money away while the payout is in flight. |
| Reconciliation | Auto-settles `PENDING`, **flags** amount mismatches and "succeeded here, missing at the bank" | Auto-fix everything | Those cases mean someone's records are wrong. A person must decide. |

What is left out on purpose: authentication, multiple currencies, sharding the ledger by user, and
publishing ledger events to Kafka for analytics. In the reference architecture of a wallet like
MoMo (app → services → ledger → event bus → data platform, with a bank gateway beside the ledger),
this repo is the ledger and the bank gateway.

## Tests

| File | What it proves |
|---|---|
| `test_ledger_rules.py` | The database itself refuses unbalanced journals, edits to history and negative wallets, even from raw SQL; idempotency replay vs conflict; `verify_ledger` catches a drifted balance. |
| `test_wallet_flows.py` | Every bank outcome for top-ups and withdrawals; fees; retries; settling twice is harmless. |
| `test_reconciliation.py` | Lost answers are credited, lost requests failed, holds released; mismatches and unknown records flagged and left alone; running it twice changes nothing more. |
| `test_concurrency.py` | 20 parallel 80,000 transfers from a 100,000 balance: exactly one succeeds. The same request sent 20 times at once: paid once. Opposite transfers do not deadlock. |
| `test_invariants.py` | Hypothesis generates random histories (operations, bank outcomes, retries). After each step the books balance; after reconciliation nothing is pending and wallet money equals the bank's net. |
| `test_api.py` | Status codes (404, 409, 422), required `Idempotency-Key`, and the whole story over HTTP. |

To check that the tests have teeth, I broke the code on purpose three ways and ran the suite each time:
- Removing the row locks fails a race test.
- Crediting the wallet on timeout fails 7 tests.
- Accepting a reused key without comparing the request fails the conflict test.

## Project layout

```
wallet/
  schema.sql     tables, constraints and triggers (the rules)
  ledger.py      post_journal, balances, verify_ledger
  service.py     top-up, transfer, withdrawal
  bank.py        fake partner bank with scriptable outcomes
  recon.py       end-of-day reconciliation
  api.py         FastAPI app
scripts/demo.py  the scenario above
tests/           48 tests
```

## License

MIT
