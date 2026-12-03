import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from src.ingest.excel_trial_balance import read_excel_trial_balance


FIXTURE = Path(__file__).parent / "fixtures" / "indian_trial_balance.xlsx"
HARDENING_FIXTURE = Path(__file__).parent / "fixtures" / "tier2_hardening_trial_balance.xlsx"
LEGACY_FIXTURE = Path(__file__).parent / "fixtures" / "legacy_trial_balance.xls"
CLOSING_FIXTURE = Path(__file__).parent / "fixtures" / "closing_balance_trial_balance.xlsx"
OPENING_DIFFERENCE_FIXTURE = Path(__file__).parent / "fixtures" / "opening_difference_trial_balance.xlsx"


class ExcelTrialBalanceTests(unittest.TestCase):
    def read(self):
        return read_excel_trial_balance(
            FIXTURE,
            source_doc_id="upload-2026-001",
            financial_year_start=date(2025, 4, 1),
            financial_year_end=date(2026, 3, 31),
            timestamp=datetime(2026, 4, 1, 8, tzinfo=timezone.utc),
        )

    def test_parent_subtotals_and_grand_totals_are_not_double_counted(self):
        tb = self.read()
        self.assertEqual([line.account_name for line in tb.lines],
                         ["Cash in Hand", "Bank", "Capital", "Drawings"])
        self.assertEqual(sum((line.current_year_debit for line in tb.lines), Decimal(0)), Decimal("250000"))
        self.assertEqual(sum((line.current_year_credit for line in tb.lines), Decimal(0)), Decimal("250000"))

    def test_indian_commas_inline_dr_cr_and_dashes_are_exact_decimals(self):
        tb = self.read()
        self.assertEqual(tb.lines[0].current_year_debit, Decimal("125000"))
        self.assertEqual(tb.lines[0].current_year_credit, Decimal(0))
        self.assertEqual(tb.lines[1].current_year_debit, Decimal(0))
        self.assertEqual(tb.lines[1].current_year_credit, Decimal("125000"))
        self.assertTrue(all(type(line.current_year_debit) is Decimal for line in tb.lines))

    def test_banner_footer_skipping_and_audit_metadata(self):
        tb = self.read()
        self.assertEqual(tb.header.entity_name, "Example Manufacturing Pvt Ltd")
        self.assertEqual(tb.header.financial_year_start, date(2025, 4, 1))
        self.assertEqual(tb.header.financial_year_end, date(2026, 3, 31))
        self.assertTrue(all(line.source_doc_id == "upload-2026-001" for line in tb.lines))
        self.assertTrue(all(line.timestamp.tzinfo is not None for line in tb.lines))
        self.assertNotIn("Grand Total", [line.account_name for line in tb.lines])

    def test_infers_entity_and_financial_year_dates_from_banner(self):
        tb = read_excel_trial_balance(FIXTURE, source_doc_id="upload-2026-001")
        self.assertEqual(tb.header.entity_name, "Example Manufacturing Pvt Ltd")
        self.assertEqual(tb.header.financial_year_start, date(2025, 4, 1))
        self.assertEqual(tb.header.financial_year_end, date(2026, 3, 31))

    def test_tier2_fixture_rejects_plain_total_footer_and_keeps_all_sensors(self):
        tb = read_excel_trial_balance(
            HARDENING_FIXTURE, source_doc_id="hardening-sample",
            timestamp=datetime(2026, 4, 1, 8, tzinfo=timezone.utc),
        )
        self.assertEqual([line.account_name for line in tb.lines],
                         ["Cash in Hand", "Bank", "Capital", "Drawings"])
        self.assertEqual(sum((line.current_year_debit for line in tb.lines), Decimal(0)), Decimal("250000"))
        self.assertEqual(sum((line.current_year_credit for line in tb.lines), Decimal(0)), Decimal("250000"))
        self.assertTrue(all(type(line.current_year_debit) is Decimal for line in tb.lines))
        self.assertTrue(all(line.source_doc_id == "hardening-sample" for line in tb.lines))
        self.assertTrue(all(line.timestamp.tzinfo is not None for line in tb.lines))

    def test_legacy_xls_fixture_parses_like_xlsx(self):
        tb = read_excel_trial_balance(LEGACY_FIXTURE, source_doc_id="legacy-xls")
        self.assertEqual([line.account_name for line in tb.lines],
                         ["Cash in Hand", "Bank", "Capital", "Drawings"])
        self.assertEqual(sum((line.current_year_debit for line in tb.lines), Decimal(0)), Decimal("225000"))
        self.assertEqual(sum((line.current_year_credit for line in tb.lines), Decimal(0)), Decimal("225000"))
        self.assertTrue(all(type(line.current_year_debit) is Decimal for line in tb.lines))
        self.assertTrue(all(line.source_doc_id == "legacy-xls" for line in tb.lines))
        self.assertTrue(all(line.timestamp.tzinfo is not None for line in tb.lines))

    def test_real_workbook_uses_closing_balance_only(self):
        tb = read_excel_trial_balance(
            CLOSING_FIXTURE, source_doc_id="closing-only",
            timestamp=datetime(2026, 4, 1, 8, tzinfo=timezone.utc),
        )
        self.assertEqual([(line.current_year_debit, line.current_year_credit) for line in tb.lines],
                         [(Decimal("50"), Decimal("0")), (Decimal("0"), Decimal("50"))])
        self.assertTrue(all(line.source_doc_id == "closing-only" for line in tb.lines))
        self.assertTrue(all(line.timestamp.tzinfo is not None for line in tb.lines))

    def test_real_workbook_opening_difference_is_rejected_loudly(self):
        with self.assertRaisesRegex(ValueError, "unreconciled Difference in Opening Balances"):
            read_excel_trial_balance(
                OPENING_DIFFERENCE_FIXTURE, source_doc_id="opening-difference",
                financial_year_start=date(2025, 4, 1), financial_year_end=date(2026, 3, 31),
            )


if __name__ == "__main__":
    unittest.main()
