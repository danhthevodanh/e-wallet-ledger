"""End-of-day reconciliation against the bank's statement.

The bank's file is the truth about what happened at the bank. This job
compares it with our own records, settles what was left PENDING by a timeout,
and flags what it must not fix on its own.

    ours: PENDING,   bank: processed   -> settle as SUCCEEDED
    ours: PENDING,   bank: no record   -> settle as FAILED (withdrawal: release the hold)
    ours: SUCCEEDED, bank: no record   -> FLAG: we moved money the bank did not
    amounts differ                     -> FLAG: never auto-fixed, a person decides
    bank: record we have never seen    -> FLAG

Assumption: the statement is the bank's complete list up to the moment it was
produced, and only operations created before `cutoff` are judged (a request
sent one second before the file was cut may simply not be in it yet).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from .service import WalletService


@dataclass
class Report:
    settled_succeeded: list[str] = field(default_factory=list)
    settled_failed: list[str] = field(default_factory=list)
    flagged: list[str] = field(default_factory=list)
    matched: int = 0

    @property
    def clean(self) -> bool:
        return not self.flagged


def reconcile(service: WalletService, statement: list[dict],
              cutoff: datetime | None = None) -> Report:
    cutoff = cutoff or datetime.now(timezone.utc)
    report = Report()
    bank = {row["bank_ref"]: row for row in statement}
    seen: set[str] = set()

    with service.pool.connection() as conn:
        topups = conn.execute(
            "SELECT * FROM topups WHERE created_at <= %s ORDER BY id", (cutoff,)
        ).fetchall()
        withdrawals = conn.execute(
            "SELECT * FROM withdrawals WHERE created_at <= %s ORDER BY id", (cutoff,)
        ).fetchall()

    for kind, rows, direction, settle in (
        ("topup", topups, "debit", service.settle_topup),
        ("withdrawal", withdrawals, "credit", service.settle_withdrawal),
    ):
        for ours in rows:
            ref = ours["bank_ref"]
            theirs = bank.get(ref)
            seen.add(ref)
            label = f"{kind} {ours['id']} ({ref})"
            if theirs is not None and (theirs["amount"] != ours["amount"]
                                       or theirs["direction"] != direction):
                report.flagged.append(
                    f"{label}: we have {ours['amount']}, bank has {theirs['amount']} "
                    f"({theirs['direction']})"
                )
            elif ours["status"] == "PENDING":
                if theirs is not None:
                    settle(ours["id"], succeeded=True)
                    report.settled_succeeded.append(label)
                else:
                    settle(ours["id"], succeeded=False)
                    report.settled_failed.append(label)
            elif ours["status"] == "SUCCEEDED" and theirs is None:
                report.flagged.append(f"{label}: SUCCEEDED here but missing at the bank")
            elif ours["status"] == "FAILED" and theirs is not None:
                report.flagged.append(f"{label}: FAILED here but the bank processed it")
            else:
                report.matched += 1

    with service.pool.connection() as conn:  # refs newer than cutoff are known too
        seen |= {r["bank_ref"] for r in conn.execute(
            "SELECT bank_ref FROM topups UNION ALL SELECT bank_ref FROM withdrawals")}
    for ref in sorted(bank.keys() - seen):
        report.flagged.append(f"bank record {ref} matches nothing on our side")
    return report
