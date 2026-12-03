"""Smoke-check the three canonical trial balance validation sensors."""

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader


def must_reject(description, expected, action):
    try:
        action()
    except expected:
        return
    raise SystemExit(f"Trial balance sensor failed to reject {description}")


def main() -> int:
    header = TrialBalanceHeader("Sensor Check", date(2025, 4, 1), date(2026, 3, 31))
    timestamp = datetime(2026, 3, 31, tzinfo=timezone.utc)

    def line(debit, credit, source="sensor-doc", at=timestamp):
        return LedgerAccountLine("Account", debit, credit, source, at)

    must_reject("a float amount", TypeError, lambda: line(0.1, Decimal("0")))
    must_reject("a one-paisa imbalance", ValueError, lambda: TrialBalance(
        header, (line(Decimal("1.01"), Decimal("1.00")),)))
    must_reject("a missing source document id", ValueError, lambda: line(
        Decimal("0"), Decimal("0"), source=" "))
    must_reject("a naive timestamp", ValueError, lambda: line(
        Decimal("0"), Decimal("0"), at=datetime(2026, 3, 31)))
    print("Trial balance sensors: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
