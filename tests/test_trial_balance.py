import unittest
from datetime import date, datetime, timezone
from decimal import Decimal

from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader


class TrialBalanceTests(unittest.TestCase):
    def setUp(self):
        self.header = TrialBalanceHeader("Example Ltd", date(2025, 4, 1), date(2026, 3, 31))

    def line(self, name, debit, credit, *, previous_debit=None, previous_credit=None,
             source="TB-001", timestamp=None):
        return LedgerAccountLine(name, debit, credit, source,
                                 timestamp or datetime(2026, 3, 31, tzinfo=timezone.utc),
                                 previous_debit, previous_credit)

    def test_valid_current_and_previous_year(self):
        tb = TrialBalance(self.header, (
            self.line("Cash", Decimal("100.00"), Decimal("0"), previous_debit=Decimal("80"), previous_credit=Decimal("0")),
            self.line("Capital", Decimal("0"), Decimal("100.00"), previous_debit=Decimal("0"), previous_credit=Decimal("80")),
        ))
        self.assertEqual(len(tb.lines), 2)

    def test_rejects_raw_float_money_immediately(self):
        with self.assertRaisesRegex(TypeError, "floats are not permitted"):
            self.line("Cash", 0.1, Decimal("0"))

    def test_rejects_current_year_mismatch_of_one_paisa(self):
        with self.assertRaisesRegex(ValueError, "current-year trial balance"):
            TrialBalance(self.header, (self.line("Cash", Decimal("10.01"), Decimal("10.00")),))

    def test_rejects_previous_year_mismatch_of_one_paisa(self):
        with self.assertRaisesRegex(ValueError, "previous-year trial balance"):
            TrialBalance(self.header, (self.line("Cash", Decimal("10"), Decimal("10"),
                                                previous_debit=Decimal("10.01"), previous_credit=Decimal("10")),))

    def test_requires_audit_trail(self):
        with self.assertRaisesRegex(ValueError, "source_doc_id"):
            self.line("Cash", Decimal("0"), Decimal("0"), source=" ")
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            self.line("Cash", Decimal("0"), Decimal("0"), timestamp=datetime(2026, 3, 31))

    def test_previous_year_pair_must_be_complete(self):
        with self.assertRaisesRegex(ValueError, "supplied together"):
            self.line("Cash", Decimal("0"), Decimal("0"), previous_debit=Decimal("0"))


if __name__ == "__main__":
    unittest.main()
