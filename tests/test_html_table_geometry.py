"""Unit tests for Table-OCR HTML/Markdown geometry conversion and structural heuristics."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import unittest

from src.ingest.html_table_geometry import (
    _infer_parent_child_indents,
    _is_final_grand_total_row,
    _is_hierarchy_skip_row,
    _normalize_label_text,
    _normalize_shorthand_dr_cr,
    html_tables_to_geometry,
)
from src.ingest.stage2_schema import map_column_schema
from src.ingest.stage3_reconcile import reconcile_stage3


def _html_table(rows: list[list[str]]) -> str:
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>"
        for row in rows
    )
    return f"<table>{body}</table>"


class HTMLTableGeometryTests(unittest.TestCase):
    def test_contiguous_table_cutoff_stops_on_width_mismatch_without_resuming(self) -> None:
        p1_tb = _html_table([
            ["Particulars", "Opening Balance", "Debit", "Credit", "Closing Balance"],
            ["Cash", "", "100.00", "", "100.00 Dr"],
            ["Capital", "", "", "100.00", "100.00 Cr"],
        ])
        # Page 2 is a 3-column financial statement (narrower than the 5-col TB).
        p2_narrow_bs = _html_table([
            ["Code", "Balance Sheet Item", "Amount"],
            ["100", "Total Assets", "100.00"],
        ])
        # Page 3 is a disconnected 5-column annexure that must NOT be resumed onto.
        p3_annexure = _html_table([
            ["Particulars", "Opening Balance", "Debit", "Credit", "Closing Balance"],
            ["Annexure Account", "", "500.00", "", "500.00 Dr"],
        ])
        geom = html_tables_to_geometry([(1, p1_tb), (2, p2_narrow_bs), (3, p3_annexure)], source_path="tb.pdf")
        self.assertEqual([p.page_number for p in geom.pages], [1])
        self.assertNotIn("Annexure Account", " ".join(r.text for r in geom.pages[0].rows))

        # Narrow 2-column banner/meta table BEFORE the primary table starts is skipped without stopping.
        p1_with_prefix = _html_table([["Entity", "Demo Ltd"]]) + p1_tb
        p2_cont = _html_table([
            ["Particulars", "Opening Balance", "Debit", "Credit", "Closing Balance"],
            ["Bank", "", "50.00", "", "50.00 Dr"],
        ])
        p3_two_col_notes = _html_table([["Note", "Description"], ["1", "Accounting Policy"]])
        p4_annexure = _html_table([
            ["Particulars", "Opening Balance", "Debit", "Credit", "Closing Balance"],
            ["Late Annexure", "", "999.00", "", "999.00 Dr"],
        ])
        geom2 = html_tables_to_geometry(
            [(1, p1_with_prefix), (2, p2_cont), (3, p3_two_col_notes), (4, p4_annexure)],
            source_path="tb2.pdf",
        )
        self.assertEqual([p.page_number for p in geom2.pages], [1, 2])

    def test_spaced_continuation_labels_are_hierarchy_furniture(self) -> None:
        for label in ("C a r r i e d O v e r", "B r o u g h t F o r w a r d", "Carried Over", "Brought Forward"):
            with self.subTest(label=label):
                normalized = _normalize_label_text(label)
                self.assertIn(normalized.replace(" ", "").casefold(), {"carriedover", "broughtforward"})
                self.assertTrue(_is_hierarchy_skip_row([label, "100.00", "100.00", ""]))

    def test_final_grand_total_row_generalized_balanced_pair_and_exclusions(self) -> None:
        # Generalized total label with a balanced non-zero adjacent pair triggers cutoff.
        self.assertTrue(
            _is_final_grand_total_row(
                ["", "Over All Total", "7226483761", "7226483761", "9121466027", "9121466027"],
                6,
            )
        )
        self.assertTrue(_is_final_grand_total_row(["Net Total (All Heads)", "1,250.00", "1,250"], 3))

        # Continuation totals must be excluded even when balanced and non-zero.
        for label in ("Sub-Total", "Subtotal", "Page Total", "B/F Total", "Total C/F", "Brought Forward", "Carried Forward"):
            with self.subTest(label=label):
                self.assertFalse(_is_final_grand_total_row([label, "500.00", "500.00"], 3))

        # Generalized label with zero-only pair or unbalanced pair must NOT match.
        self.assertFalse(_is_final_grand_total_row(["Net Total", "0.00", "0.00"], 3))
        self.assertFalse(_is_final_grand_total_row(["Total Expenses", "100.00", "200.00"], 3))

        # Existing explicit Grand Total / Total handling is preserved.
        self.assertTrue(_is_final_grand_total_row(["Grand Total", "", "100.00", "90.00", ""], 5))
        self.assertTrue(_is_final_grand_total_row(["Total", "0.00", "0.00"], 3))

        # html_tables_to_geometry stops at generalized total and excludes trailing schedules of same width.
        p1 = _html_table([
            ["Particulars", "Opening", "Debit", "Credit", "Closing"],
            ["Cash", "", "100.00", "", "100.00 Dr"],
            ["Capital", "", "", "100.00", "100.00 Cr"],
            ["Over All Total", "", "100.00", "100.00", ""],
        ])
        p2 = _html_table([
            ["Particulars", "Opening", "Debit", "Credit", "Closing"],
            ["Trailing Schedule", "", "999.00", "", "999.00 Dr"],
        ])
        geom = html_tables_to_geometry([(1, p1), (2, p2)], source_path="overall_total.pdf")
        self.assertEqual([p.page_number for p in geom.pages], [1])

    def test_bottom_up_three_level_and_cross_page_subtotal_inference(self) -> None:
        # 3-level hierarchy: Current Assets (0.99 Dr) = Sundry Debtors (0.05 Cr) + Bank Accounts (0.80 Dr -> SBI 0.80 Dr) + Accrued (0.24 Dr).
        rows = [
            ["Particulars", "Closing Balance"],
            ["Current Assets", "0.99 Dr"],
            ["Sundry Debtors", "0.05 Cr"],
            ["Bank Accounts", "0.80 Dr"],
            ["SBI", "0.80 Dr"],
            ["Accrued Interest", "0.24 Dr"],
        ]
        is_parent, is_child = _infer_parent_child_indents(rows)
        self.assertEqual(is_parent, [False, True, False, True, False, False])
        self.assertEqual(is_child, [False, False, True, True, True, True])

        # Cross-page parent-child resolution with Stage 2 + Stage 3 exact tie-out.
        p1 = _html_table([
            ["Particulars", "Opening Balance", "Transactions", "Transactions", "Closing Balance"],
            ["Particulars", "Opening Balance", "Debit", "Credit", "Closing Balance"],
            ["Capital Account", "", "", "0.99", "0.99 Cr"],
            ["Current Assets", "", "1.04", "0.05", "0.99 Dr"],
            ["Sundry Debtors", "", "", "0.05", "0.05 Cr"],
            ["Bank Accounts", "", "0.80", "", "0.80 Dr"],
            ["Carried Over", "", "1.04", "1.04", "0.00 Dr"],
        ])
        p2 = _html_table([
            ["Particulars", "Opening Balance", "Transactions", "Transactions", "Closing Balance"],
            ["Particulars", "Opening Balance", "Debit", "Credit", "Closing Balance"],
            ["Brought Forward", "", "1.04", "1.04", "0.00 Dr"],
            ["SBI", "", "0.80", "", "0.80 Dr"],
            ["Accrued Interest", "", "0.24", "", "0.24 Dr"],
            ["Grand Total", "", "1.04", "1.04", ""],
        ])
        geom = html_tables_to_geometry([(1, p1), (2, p2)], source_path="cross_page_hierarchy.pdf")
        self.assertEqual(len(geom.pages), 2)
        p1_rows = {r.cells[0].text: r for r in geom.pages[0].rows if r.cells}
        p2_rows = {r.cells[0].text: r for r in geom.pages[1].rows if r.cells}
        self.assertTrue(p1_rows["Current Assets"].is_bold)
        self.assertTrue(p1_rows["Bank Accounts"].is_bold)
        self.assertLess(p1_rows["Current Assets"].indent_x, p1_rows["Bank Accounts"].indent_x)
        self.assertLess(p1_rows["Bank Accounts"].indent_x, p2_rows["SBI"].indent_x)
        self.assertAlmostEqual(p1_rows["Bank Accounts"].indent_x, p2_rows["Accrued Interest"].indent_x)

        schema = map_column_schema(geom, user_id="offline", source_doc_id="cross_page", allow_ai=False)
        tb = reconcile_stage3(
            geom,
            schema,
            source_doc_id="cross_page",
            financial_year_start=date(2024, 4, 1),
            financial_year_end=date(2025, 3, 31),
        )
        self.assertEqual(len(tb.lines), 4)
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("1.04"))
        self.assertEqual(sum(l.current_year_credit for l in tb.lines), Decimal("1.04"))

    def test_column_consistent_shorthand_d_c_normalization_leaves_text_and_inconsistent_cols_alone(self) -> None:
        tbl = [
            ["Particulars", "Opening Balance", "Amount", "Closing Balance"],
            ["100 D", "1,000.00 Dr", "100.00", "18,351.00 D"],
            ["Plot 20 C", "", "200.00", "7,000.00 C"],
            ["Office Rent", "500.00 Cr", "300.00", "4,500.00 C."],
            ["Misc Expense", "", "400.00", "2,000.00 Dr"],
            ["Stray Tag", "", "500.00 D", "-100.00 D"],
        ]
        _normalize_shorthand_dr_cr([tbl])
        # Text column 0 untouched ("100 D" stays "100 D").
        self.assertEqual([r[0] for r in tbl[1:]], ["100 D", "Plot 20 C", "Office Rent", "Misc Expense", "Stray Tag"])
        # Inconsistent plain numeric column 2 (only 1/5 has suffix) stays untouched.
        self.assertEqual(tbl[5][2], "500.00 D")
        # Balance-suffixed numeric column 3 normalizes valid D/C/. cells, leaving signed "-100.00 D" untouched.
        self.assertEqual(
            [r[3] for r in tbl[1:]],
            ["18,351.00 Dr", "7,000.00 Cr", "4,500.00 Cr", "2,000.00 Dr", "-100.00 D"],
        )


if __name__ == "__main__":
    unittest.main()
