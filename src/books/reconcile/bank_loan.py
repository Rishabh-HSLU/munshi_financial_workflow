"""Statement proof and one-to-one bank reconciliation in account currency."""

from collections import defaultdict, deque
from decimal import Decimal, localcontext
from typing import Self

from pydantic import PositiveInt, model_validator

from ..models import ZERO, Amount, Input, Money, Text
from . import ReconciliationException


class BankEntry(Input):
    narration: Text
    reference: Text | None = None
    inflow: Money = ZERO
    outflow: Money = ZERO

    @model_validator(mode="after")
    def single_side(self) -> Self:
        if bool(self.inflow) == bool(self.outflow):
            raise ValueError("Expected one positive inflow or outflow")
        return self

    @property
    def movement(self) -> Decimal:
        return self.inflow - self.outflow

    @property
    def match_key(self):
        # A supplied transaction reference takes precedence over free text.
        label = " ".join((self.reference or self.narration).casefold().split())
        return self.reference is not None, label, self.movement


class BankRow(BankEntry):
    sequence: PositiveInt
    balance: Amount | None = None


class BankStatement(Input):
    """OD balances are negative. Preserve original one-based row numbers."""

    opening: Amount
    closing: Amount
    rows: tuple[BankRow, ...]


def reconcile_bank(
    statement: BankStatement, books: tuple[BankEntry, ...]
) -> list[ReconciliationException]:
    """Compare one statement period with the corresponding book movements."""
    issues = []
    with localcontext() as ctx:
        ctx.prec = 60
        pending = defaultdict(deque)
        for index, entry in enumerate(books, 1):
            pending[entry.match_key].append(index)
        running = statement.opening
        expected = 1
        for row in statement.rows:
            meta = {"sequence": str(row.sequence)}
            if row.sequence != expected:
                issues.append(
                    ReconciliationException(
                        source="bank",
                        code="ROW_SEQUENCE",
                        amount_diff=ZERO,
                        narration=row.narration,
                        metadata={**meta, "expected": str(expected)},
                    )
                )
            expected = row.sequence + 1
            running += row.movement
            if row.balance is None or row.balance != running:
                issues.append(
                    ReconciliationException(
                        source="bank",
                        code="MISSING_BALANCE"
                        if row.balance is None
                        else "RUNNING_BALANCE",
                        amount_diff=ZERO
                        if row.balance is None
                        else row.balance - running,
                        narration=row.narration,
                        metadata={**meta, "expected": str(running)},
                    )
                )
            matches = pending.get(row.match_key)
            if matches:
                matches.popleft()
            else:
                label = row.narration.casefold()
                charge = row.outflow and ("bank charge" in label or "bank fee" in label)
                issues.append(
                    ReconciliationException(
                        source="bank",
                        code="BANK_CHARGES" if charge else "UNMATCHED_STATEMENT",
                        amount_diff=row.movement,
                        narration=row.narration,
                        metadata=meta,
                    )
                )
        if running != statement.closing:
            issues.append(
                ReconciliationException(
                    source="bank",
                    code="CLOSING_BALANCE",
                    amount_diff=statement.closing - running,
                    narration="Statement closing balance differs from opening plus net movements",
                    metadata={"expected": str(running)},
                )
            )
        for indices in pending.values():
            for index in indices:
                entry = books[index - 1]
                cheque = any(
                    word in entry.narration.casefold().split()
                    for word in ("cheque", "chq")
                )
                issues.append(
                    ReconciliationException(
                        source="books",
                        code="CHEQUE_IN_TRANSIT" if cheque else "UNMATCHED_BOOKS",
                        amount_diff=-entry.movement,
                        narration=entry.narration,
                        metadata={"book_row": str(index)},
                    )
                )
    return issues


class LoanPayment(Input):
    opening: Money
    emi: Money
    principal: Money
    interest: Money
    closing: Money
    booked_expense: Money


def verify_emi(payment: LoanPayment) -> list[ReconciliationException]:
    with localcontext() as ctx:
        ctx.prec = 60
        expense_code = (
            "FULL_EMI_EXPENSE"
            if payment.booked_expense == payment.emi
            else "INTEREST_EXPENSE"
        )
        controls = (
            (
                "EMI_SPLIT",
                payment.emi,
                payment.principal + payment.interest,
                "EMI split",
            ),
            (
                "LOAN_CLOSING",
                payment.closing,
                payment.opening - payment.principal,
                "Loan closing principal",
            ),
            (
                expense_code,
                payment.booked_expense,
                payment.interest,
                "P&L interest expense",
            ),
        )
        return [
            ReconciliationException(
                source="loan",
                code=code,
                amount_diff=actual - expected,
                narration=label,
                metadata={"expected": str(expected), "actual": str(actual)},
            )
            for code, actual, expected, label in controls
            if actual != expected
        ]
