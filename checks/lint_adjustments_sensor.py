"""F5 deterministic adjustment sensors."""
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.engine.adjustments import Adjustment, JournalLine, apply_adjustments
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader


def must_reject(action, hint):
    try:
        action()
    except (TypeError, ValueError):
        return
    raise AssertionError(f"{hint}: invalid adjustment was accepted")


def main():
    header = TrialBalanceHeader("Sensor Ltd", date(2025, 4, 1), date(2026, 3, 31))
    stamp = datetime(2026, 3, 31, tzinfo=timezone.utc)
    raw_lines = (
        LedgerAccountLine("Cash", Decimal("100"), Decimal("0"), "raw-doc", stamp, Decimal("80"), Decimal("0")),
        LedgerAccountLine("Capital", Decimal("0"), Decimal("100"), "raw-doc", stamp, Decimal("0"), Decimal("80")),
    )
    raw = TrialBalance(header, raw_lines)
    entries = (
        Adjustment("DEP-1", "depreciation", "human", "Record annual depreciation", (
            JournalLine("Depreciation Expense", Decimal("10"), Decimal("0")),
            JournalLine("Accumulated Depreciation", Decimal("0"), Decimal("10")))),
        Adjustment("ACC-1", "accrual_provision", "human", "Accrue year-end audit fee", (
            JournalLine("Audit Expense", Decimal("5"), Decimal("0")),
            JournalLine("Accrued Expenses", Decimal("0"), Decimal("5")))),
        Adjustment("DT-1", "deferred_tax", "human", "Recognize deferred tax liability", (
            JournalLine("Deferred Tax Expense", Decimal("2"), Decimal("0")),
            JournalLine("Deferred Tax Liability", Decimal("0"), Decimal("2")))),
    )
    result = apply_adjustments(raw, entries)
    assert result.validation.is_final_ready
    assert result.validation.current_year.imbalance == 0
    assert result.validation.previous_year and result.validation.previous_year.imbalance == 0
    assert "Deferred Tax Liability" in result.added_ledger_names
    assert result.trial_balance is not raw and result.raw_trial_balance is raw
    assert raw.lines == raw_lines
    assert all((line.previous_year_debit, line.previous_year_credit) == (Decimal("80"), Decimal("0"))
               for line in result.trial_balance.lines if line.account_name == "Cash")
    assert all(line.previous_year_debit == line.previous_year_credit == 0
               for line in result.trial_balance.lines if line.account_name not in {"Cash", "Capital"})

    must_reject(lambda: Adjustment("BAD", "depreciation", "human", "purpose", (
        JournalLine("Expense", Decimal("1"), Decimal("0")),)), "balance debits and credits")
    must_reject(lambda: Adjustment("BAD", "depreciation", "human", "  ", (
        JournalLine("Expense", Decimal("1"), Decimal("1")),)), "supply written purpose")
    must_reject(lambda: apply_adjustments(raw, (entries[0], entries[0])), "use unique adjustment_id values")
    must_reject(lambda: JournalLine("Expense", 0.1, Decimal("0")), "use Decimal amounts, never floats")
    must_reject(lambda: JournalLine("Expense", Decimal("1"), Decimal("0"), "PY"), "target CY only")
    print("F5 adjustment engine sensors: OK")


if __name__ == "__main__":
    main()
