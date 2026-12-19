"""A fake partner bank, so the hard cases can be produced on purpose.

A real bank connection fails in more ways than "yes" or "no". The nasty one
is the timeout: the wallet cannot tell whether the bank moved the money and
only the answer was lost, or the request never arrived. Each outcome below
lets a test (or the demo) choose which one happens next.

    ok                         bank moves the money and says so
    declined                   bank refuses; nothing moves
    timeout_after_processing   bank moves the money, but the answer is lost
    timeout_before_processing  request lost; nothing moves

The bank is idempotent on `bank_ref`, as real bank APIs are: sending the same
reference twice moves the money once.
"""
from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import date

OUTCOMES = ("ok", "declined", "timeout_after_processing", "timeout_before_processing")


class BankTimeout(Exception):
    """No answer from the bank. The money may or may not have moved."""


@dataclass
class FakeBank:
    processed: dict[str, dict] = field(default_factory=dict)
    _queue: deque = field(default_factory=deque)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def queue(self, *outcomes: str) -> None:
        """Set what the next calls will do, in order. Afterwards: 'ok'."""
        for outcome in outcomes:
            if outcome not in OUTCOMES:
                raise ValueError(f"unknown outcome {outcome!r}; pick one of {OUTCOMES}")
        with self._lock:
            self._queue.extend(outcomes)

    def debit_customer(self, bank_ref: str, amount: int) -> str:
        """Take money from the customer's bank account (a wallet top-up)."""
        return self._call(bank_ref, amount, "debit")

    def credit_customer(self, bank_ref: str, amount: int) -> str:
        """Pay money into the customer's bank account (a wallet withdrawal)."""
        return self._call(bank_ref, amount, "credit")

    def _call(self, bank_ref: str, amount: int, direction: str) -> str:
        with self._lock:
            if bank_ref in self.processed:  # retry of a reference already done
                return "ok"
            outcome = self._queue.popleft() if self._queue else "ok"
            if outcome in ("ok", "timeout_after_processing"):
                self.processed[bank_ref] = {
                    "bank_ref": bank_ref, "direction": direction, "amount": amount,
                    "value_date": date.today().isoformat(),
                }
        if outcome.startswith("timeout"):
            raise BankTimeout(bank_ref)
        return outcome

    def statement(self) -> list[dict]:
        """End-of-day file: every operation the bank actually processed."""
        with self._lock:
            return [dict(row) for row in self.processed.values()]

    def tamper(self, bank_ref: str, amount: int) -> None:
        """Test helper: make the bank's record disagree with ours."""
        with self._lock:
            self.processed[bank_ref]["amount"] = amount
