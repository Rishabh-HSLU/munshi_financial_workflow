"""Fast deterministic core math and suspense policy sensors."""
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader
from src.engine.suspense_validator import validate_trial_balance


def line(name, dr, cr, py_dr=None, py_cr=None):
    return LedgerAccountLine(name, Decimal(dr), Decimal(cr), "sensor-doc",
                             datetime(2026, 3, 31, tzinfo=timezone.utc),
                             Decimal(py_dr) if py_dr is not None else None,
                             Decimal(py_cr) if py_cr is not None else None)


def rejected(rows, description):
    try:
        validate_trial_balance(rows)
    except ValueError:
        return
    raise AssertionError(f"{description} was not rejected in default mode")


def main():
    balanced = (line("Cash", "10", "0", "8", "0"), line("Capital", "0", "10", "0", "8"))
    report = validate_trial_balance(balanced)
    assert report.is_final_ready and not report.warnings and report.current_year.imbalance == 0
    assert report.previous_year and report.previous_year.imbalance == 0

    cy_bad = (line("Cash", "10.01", "0", "8", "0"), line("Capital", "0", "10", "0", "0"), line("PY Capital", "0", "0", "0", "8"))
    rejected(cy_bad, "CY one-paisa imbalance")
    draft = validate_trial_balance(cy_bad, draft_mode=True)
    assert not draft.is_final_ready and draft.suspense_plugs[0].period == "CY"
    assert draft.suspense_plugs[0].debit == 0 and draft.suspense_plugs[0].credit == Decimal("0.01")
    assert draft.suspense_plugs[0].source_doc_ids == ("sensor-doc",)
    assert draft.suspense_plugs[0].timestamp.tzinfo is not None

    py_bad = (line("Cash", "10", "0", "8.01", "0"), line("Capital", "0", "10", "0", "8"))
    rejected(py_bad, "PY imbalance")
    py_draft = validate_trial_balance(py_bad, draft_mode=True)
    assert {plug.period for plug in py_draft.suspense_plugs} == {"PY"}

    suspense = validate_trial_balance((line("Cash", "1", "0"), line("Suspense A/c", "0", "1")))
    assert not suspense.is_final_ready and suspense.final_ready_reasons

    opening_difference = TrialBalance(
        TrialBalanceHeader("Sensor Ltd", date(2025, 4, 1), date(2026, 3, 31)),
        (line("Cash", "1", "0"), line("Difference in Opening Balances", "0", "1")),
    )
    for draft_mode in (False, True):
        try:
            validate_trial_balance(opening_difference, draft_mode=draft_mode)
        except ValueError as exc:
            assert "Difference in Opening Balances" in str(exc)
        else:
            raise AssertionError("A balanced opening-difference Trial Balance was accepted")

    flipped = validate_trial_balance((line("Cash", "-2.50", "0"), line("Capital", "2.50", "0")))
    assert flipped.normalized_lines[0].current_year_debit == 0
    assert flipped.normalized_lines[0].current_year_credit == Decimal("2.50")
    assert len(flipped.warnings) == 1 and "Cash" in flipped.warnings[0] and "-2.50" in flipped.warnings[0]
    print("F4 core math and suspense sensors: OK")


if __name__ == "__main__":
    main()
