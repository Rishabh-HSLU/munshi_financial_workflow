import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

from src.ingest.pdf_trial_balance import read_pdf_trial_balance


FIXTURE = Path(__file__).parent / "fixtures" / "multipage_trial_balance.pdf"


class PdfTrialBalanceTests(unittest.TestCase):
    def test_multipage_leaf_closing_balances_and_audit_metadata(self):
        tb = read_pdf_trial_balance(
            FIXTURE,
            source_doc_id="pdf-sample-1",
            entity_name="Example Trading Co.",
            financial_year_start=date(2025, 4, 1),
            financial_year_end=date(2026, 3, 31),
            timestamp=datetime(2026, 4, 1, tzinfo=timezone.utc),
        )
        self.assertEqual([line.account_name for line in tb.lines],
                         ["Main Current Account", "Share Capital"])
        self.assertEqual([(line.current_year_debit, line.current_year_credit) for line in tb.lines],
                         [(Decimal("1000"), Decimal("0")), (Decimal("0"), Decimal("1000"))])
        self.assertTrue(all(type(line.current_year_debit) is Decimal for line in tb.lines))
        self.assertTrue(all(line.source_doc_id == "pdf-sample-1" for line in tb.lines))
        self.assertTrue(all(line.timestamp.tzinfo is not None for line in tb.lines))


if __name__ == "__main__":
    unittest.main()
