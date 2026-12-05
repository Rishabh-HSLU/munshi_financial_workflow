"""Deterministic, non-destructive Current Year adjustment application."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterable

from .suspense_validator import ValidationReport, validate_trial_balance
from .trial_balance import LedgerAccountLine, TrialBalance


ADJUSTMENT_TYPES = frozenset({"depreciation", "accrual_provision", "deferred_tax"})


def _amount(value: Decimal, field: str) -> Decimal:
    if isinstance(value, float):
        raise TypeError(f"{field} must be Decimal; floats are not permitted")
    if not isinstance(value, Decimal):
        raise TypeError(f"{field} must be a Decimal")
    if not value.is_finite():
        raise ValueError(f"{field} must be finite")
    if value < 0:
        raise ValueError(f"{field} must be non-negative")
    return value


@dataclass(frozen=True, slots=True)
class JournalLine:
    account_name: str
    debit: Decimal
    credit: Decimal
    period: str = "CY"

    def __post_init__(self) -> None:
        if not self.account_name.strip():
            raise ValueError("journal account_name must be non-empty")
        _amount(self.debit, "debit")
        _amount(self.credit, "credit")
        if self.period != "CY":
            raise ValueError("adjustments are Current Year (CY) only; Previous Year (PY) targeting is prohibited")
        if self.debit and self.credit:
            raise ValueError("a journal line cannot contain both debit and credit amounts")


@dataclass(frozen=True, slots=True)
class Adjustment:
    adjustment_id: str
    adjustment_type: str
    source: str
    purpose: str
    lines: tuple[JournalLine, ...]

    def __post_init__(self) -> None:
        if not self.adjustment_id.strip():
            raise ValueError("adjustment_id must be non-empty")
        if self.adjustment_type not in ADJUSTMENT_TYPES:
            raise ValueError(f"adjustment_type must be one of {sorted(ADJUSTMENT_TYPES)}")
        if self.source not in {"human", "ai_suggested"}:
            raise ValueError("source must be 'human' or 'ai_suggested'")
        if not self.purpose.strip():
            raise ValueError("adjustment purpose must be non-empty written text")
        if not self.lines:
            raise ValueError("adjustment must contain journal lines")
        dr = sum((line.debit for line in self.lines), Decimal("0"))
        cr = sum((line.credit for line in self.lines), Decimal("0"))
        if dr != cr:
            raise ValueError(f"adjustment {self.adjustment_id!r} is unbalanced: debits {dr} != credits {cr}")


@dataclass(frozen=True, slots=True)
class AdjustedTrialBalance:
    raw_trial_balance: TrialBalance
    adjustments: tuple[Adjustment, ...]
    trial_balance: TrialBalance
    added_ledger_names: frozenset[str]
    validation: ValidationReport


def apply_adjustments(raw_trial_balance: TrialBalance,
                      adjustments: Iterable[Adjustment]) -> AdjustedTrialBalance:
    """Return a new adjusted TB; raw records and all PY values remain untouched."""
    entries = tuple(adjustments)
    ids = [entry.adjustment_id for entry in entries]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate adjustment_id; each adjustment_id must be unique")

    raw_by_name = {line.account_name: line for line in raw_trial_balance.lines}
    net: dict[str, list[Decimal]] = {}
    for entry in entries:
        for row in entry.lines:
            values = net.setdefault(row.account_name, [Decimal("0"), Decimal("0")])
            values[0] += row.debit
            values[1] += row.credit

    names = list(raw_by_name)
    names.extend(name for name in net if name not in raw_by_name)
    added = frozenset(name for name in names if name not in raw_by_name)
    timestamp = datetime.now(timezone.utc)
    output: list[LedgerAccountLine] = []
    for name in names:
        raw = raw_by_name.get(name)
        debit = (raw.current_year_debit if raw else Decimal("0")) + net.get(name, [Decimal("0"), Decimal("0")])[0]
        credit = (raw.current_year_credit if raw else Decimal("0")) + net.get(name, [Decimal("0"), Decimal("0")])[1]
        if debit and credit:
            # Preserve the canonical one-sided ledger representation by netting CY movement.
            debit, credit = max(debit - credit, Decimal("0")), max(credit - debit, Decimal("0"))
        adjustment_ids = [entry.adjustment_id for entry in entries
                          if any(row.account_name == name for row in entry.lines)]
        source = raw.source_doc_id if raw else "adjustment:" + ",".join(adjustment_ids)
        output.append(LedgerAccountLine(
            name, debit, credit, source, raw.timestamp if raw else timestamp,
            raw.previous_year_debit if raw else (Decimal("0") if raw_trial_balance.lines[0].previous_year_debit is not None else None),
            raw.previous_year_credit if raw else (Decimal("0") if raw_trial_balance.lines[0].previous_year_credit is not None else None),
        ))

    adjusted = TrialBalance(raw_trial_balance.header, tuple(output))
    report = validate_trial_balance(adjusted)
    return AdjustedTrialBalance(raw_trial_balance, entries, adjusted, added, report)
