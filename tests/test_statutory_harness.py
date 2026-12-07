import unittest

from checks.statutory_cases import ENTITIES, make_case
from checks.statutory_layout import verify_statutory_text
from checks.statutory_excel import verify_printed_stress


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

class NpoRollupTest(unittest.TestCase):
    def test_requires_reconciled_fund_rollup_and_parties(self):
        from checks.statutory_cases import CAPITAL
        from checks.statutory_layout import Item, verify_npo

        case = make_case("npo", 42)
        def row(label, amount=None):
            result = [Item(label, 0, 0, 1, 1)]
            if amount is not None:
                result.append(Item(str(amount), 2, 0, 3, 1))
            return result
        rows = [row("Income & Expenditure Account"), row("Working Notes"),
                row("Trustees Auditor"), row("Earmarked Funds", "3200.45"),
                row("Capital Fund Opening", CAPITAL), row("Add: Surplus", case.profit),
                row("Closing", CAPITAL + case.profit)]
        verify_npo(rows, case)
        with self.assertRaises(ValueError):
            verify_npo(rows[:-1], case)
        with self.assertRaises(ValueError):
            verify_npo(rows, case, set())
        verify_npo(rows, case, {id(rows[-1][1])})
        with self.assertRaises(ValueError):
            verify_npo([r for r in rows if "Trustees" not in r[0].text], case)


class PrintedStressTest(unittest.TestCase):
    def test_continuation_headers_without_requiring_draft_stamps(self):
        pages = ["DRAFT\nParticulars Amount\nbranch 001",
                 "DRAFT\nParticulars Amount\nbranch 002"]
        verify_printed_stress("\f".join(pages), True)
        for broken in ([pages[0], "DRAFT\nbranch 002"],
                       [pages[0]]):
            with self.subTest(broken=broken), self.assertRaises(ValueError):
                verify_printed_stress("\f".join(broken), True)
        unmarked = "\f".join(p.replace("DRAFT\n", "") for p in pages)
        verify_printed_stress(unmarked, True)
        verify_printed_stress(unmarked, False)
        with self.assertRaises(ValueError):
            verify_printed_stress("\f".join(pages), False)
