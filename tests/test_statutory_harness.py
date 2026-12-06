import unittest

from checks.statutory_cases import ENTITIES, make_case
from checks.statutory_layout import verify_statutory_text


class StatutoryTextTest(unittest.TestCase):
    def setUp(self):
        self.case = make_case("proprietorship", 42)
        self.header = "Balance Sheet as at 31st March, 2026\nFor the year ended 31st March, 2026"

    def test_five_entities_have_balanced_synthetic_inputs(self):
        self.assertEqual(len(ENTITIES), 5)
        for entity in ENTITIES:
            rows = make_case(entity, 42).body["trial_balance"]["lines"]
            from decimal import Decimal
            self.assertEqual(sum(Decimal(r["current_year_debit"]) - Decimal(r["current_year_credit"]) for r in rows), 0)

    def test_rejects_rendered_dates_wrappers_and_empty_comparatives(self):
        verify_statutory_text(self.header, self.case)
        for flaw in ("2026-03-31", "General", "Previous year"):
            with self.subTest(flaw=flaw), self.assertRaises(ValueError):
                verify_statutory_text(self.header + "\n" + flaw, self.case)
        with self.assertRaises(ValueError):
            verify_statutory_text("Balance Sheet 2026", self.case)
