"""Deterministic Trial Balance math, normalization, and suspense policy."""

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal
import re
from typing import Iterable

from .trial_balance import LedgerAccountLine, TrialBalance


@dataclass(frozen=True, slots=True)
class PeriodMath:
    total_dr: Decimal
    total_cr: Decimal
    imbalance: Decimal


@dataclass(frozen=True, slots=True)
class SuspensePlug:
    period: str
    debit: Decimal
    credit: Decimal
    purpose: str
    source_doc_ids: tuple[str, ...]
    timestamp: datetime
    label: str = "Draft-only Suspense A/c plug"


@dataclass(frozen=True, slots=True)
class ValidationReport:
    current_year: PeriodMath
    previous_year: PeriodMath | None
    normalized_lines: tuple[LedgerAccountLine, ...]
    warnings: tuple[str, ...]
    suspense_plugs: tuple[SuspensePlug, ...]
    is_final_ready: bool
    final_ready_reasons: tuple[str, ...]


def _period(lines: tuple[LedgerAccountLine, ...], debit_attr: str, credit_attr: str) -> PeriodMath:
    dr = sum((getattr(line, debit_attr) for line in lines), Decimal("0"))
    cr = sum((getattr(line, credit_attr) for line in lines), Decimal("0"))
    return PeriodMath(dr, cr, dr - cr)


class OpeningDifferenceError(ValueError):
    """An explicit unreconciled opening-balance ledger."""


def reject_opening_difference(account_name: str) -> None:
    if re.search(r"\bdifference\s+in\s+opening\s+balances?\b", account_name, re.I):
        raise OpeningDifferenceError(f"unreconciled Difference in Opening Balances detected: {account_name.strip()}")


def validate_trial_balance(
    trial_balance: TrialBalance | Iterable[LedgerAccountLine], *, draft_mode: bool = False
) -> ValidationReport:
    """Validate exact CY/PY sums. Iterable input supports validating draft imports before F1 balance construction."""
    lines = tuple(trial_balance.lines if isinstance(trial_balance, TrialBalance) else trial_balance)
    if not lines:
        raise ValueError("trial balance must contain at least one ledger line")

    warnings: list[str] = []
    normalized: list[LedgerAccountLine] = []
    for line in lines:
        reject_opening_difference(line.account_name)
        changes = {}
        for side, opposite in (("debit", "credit"), ("credit", "debit")):
            for period in ("current_year", "previous_year"):
                attr = f"{period}_{side}"
                amount = getattr(line, attr)
                if amount is not None and amount < 0:
                    opposite_attr = f"{period}_{opposite}"
                    other = getattr(line, opposite_attr)
                    if other is not None and other != 0:
                        raise ValueError(f"cannot normalize {line.account_name}: both {side} and {opposite} are non-zero for {period}")
                    changes[attr] = Decimal("0")
                    changes[opposite_attr] = abs(amount)
                    warnings.append(
                        f"Negative {side} normalized: ledger={line.account_name!r}, amount={amount}, side={side}, period={period}; moved to {opposite}."
                    )
        normalized.append(replace(line, **changes) if changes else line)
    rows = tuple(normalized)
    cy = _period(rows, "current_year_debit", "current_year_credit")
    has_py = [line.previous_year_debit is not None for line in rows]
    if any(has_py) and not all(has_py):
        raise ValueError("previous-year amounts must be present on every line or none")
    py = _period(rows, "previous_year_debit", "previous_year_credit") if all(has_py) else None

    plugs: list[SuspensePlug] = []
    reasons: list[str] = []
    for period, math in (("CY", cy), ("PY", py)):
        if math is None:
            continue
        if math.imbalance:
            if not draft_mode:
                raise ValueError(f"{period} trial balance is out of balance: total_dr={math.total_dr}, total_cr={math.total_cr}, imbalance={math.imbalance}")
            # Add the amount to the deficient side so the draft presentation balances.
            debit = max(-math.imbalance, Decimal("0"))
            credit = max(math.imbalance, Decimal("0"))
            plugs.append(SuspensePlug(
                period, debit, credit,
                f"Temporary balancing plug for {period} imbalance {math.imbalance}; resolve before finalization.",
                tuple(sorted({line.source_doc_id for line in rows})), datetime.now(timezone.utc),
            ))
            reasons.append(f"{period} has an opt-in draft Suspense plug ({math.imbalance}).")
    if any(line.account_name.strip().casefold() == "suspense a/c" for line in rows):
        reasons.append("Input contains an existing Suspense A/c ledger row.")
    return ValidationReport(cy, py, rows, tuple(warnings), tuple(plugs), not reasons, tuple(reasons))
