"""Canonical, validated trial balance records owned by the accounting engine."""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal


def _money(value: Decimal, field_name: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{field_name} must be Decimal; floats are not permitted")
    if not isinstance(value, Decimal):
        raise TypeError(f"{field_name} must be a Decimal")
    if not value.is_finite():
        raise ValueError(f"{field_name} must be finite")
    return value


@dataclass(frozen=True, slots=True)
class TrialBalanceHeader:
    entity_name: str
    financial_year_start: date
    financial_year_end: date

    def __post_init__(self) -> None:
        if not self.entity_name.strip():
            raise ValueError("entity_name must be non-empty")
        if self.financial_year_end < self.financial_year_start:
            raise ValueError("financial year end must not precede its start")


@dataclass(frozen=True, slots=True)
class LedgerAccountLine:
    account_name: str
    current_year_debit: Decimal
    current_year_credit: Decimal
    source_doc_id: str
    timestamp: datetime
    previous_year_debit: Decimal | None = None
    previous_year_credit: Decimal | None = None

    def __post_init__(self) -> None:
        if not self.account_name.strip():
            raise ValueError("account_name must be non-empty")
        for field_name in ("current_year_debit", "current_year_credit"):
            _money(getattr(self, field_name), field_name)
        if self.previous_year_debit is not None:
            _money(self.previous_year_debit, "previous_year_debit")
        if self.previous_year_credit is not None:
            _money(self.previous_year_credit, "previous_year_credit")
        if (self.previous_year_debit is None) != (self.previous_year_credit is None):
            raise ValueError("previous-year debit and credit must be supplied together")
        if not self.source_doc_id.strip():
            raise ValueError("source_doc_id must be non-empty")
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")


@dataclass(frozen=True, slots=True)
class TrialBalance:
    header: TrialBalanceHeader
    lines: tuple[LedgerAccountLine, ...]

    def __post_init__(self) -> None:
        if not self.lines:
            raise ValueError("trial balance must contain at least one ledger line")
        for line in self.lines:
            if (line.previous_year_debit is None) != (line.previous_year_credit is None):
                raise ValueError("previous-year debit and credit must be supplied together")
        current_debits = sum((line.current_year_debit for line in self.lines), Decimal("0"))
        current_credits = sum((line.current_year_credit for line in self.lines), Decimal("0"))
        if current_debits != current_credits:
            raise ValueError(f"current-year trial balance is out of balance: debits {current_debits} != credits {current_credits}")
        previous = [line for line in self.lines if line.previous_year_debit is not None]
        if previous and len(previous) != len(self.lines):
            raise ValueError("previous-year amounts must be present on every line or none")
        if previous:
            debits = sum((line.previous_year_debit for line in self.lines), Decimal("0"))
            credits = sum((line.previous_year_credit for line in self.lines), Decimal("0"))
            if debits != credits:
                raise ValueError(f"previous-year trial balance is out of balance: debits {debits} != credits {credits}")
