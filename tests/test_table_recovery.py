"""Synthetic controls for table grammar and multi-page hierarchy proofs."""

from decimal import Decimal
import unittest

from src.ingest.stage4_vision_extractors import _try_parse_llamaparse_html_page
from src.ingest.stage_b_columns import recover_columns
from src.ingest.stage_b_solver import ExtractedRow, ExtractedTable, StageBSolverError, solve_extracted_table


def html_table(*rows):
    html = (
        "<table>"
        + "".join("<tr>" + "".join(f"<td>{value}</td>" for value in cells) + "</tr>" for cells in rows)
        + "</table>"
    )
    result, _ = _try_parse_llamaparse_html_page(html, page_number=1, inherited_layout=None)
    return ExtractedTable(rows=result.rows, printed_grand_total=result.printed_grand_total)


def displaced():
    header = [["Opening Balance", "Transactions", "Closing Balance"], ["Debit", "Credit"]]
    return [
        (
            1,
            [
                *header,
                ["Current Assets", "", "", "", ""],
                ["Bank", "20 Dr", "40", "10", "50"],
                ["Cash", "10 Dr", "30", "5", "35"],
                ["", "10 Dr", "10", "5", "15"],
                ["Carried Over", "20 Dr", "40", "10", "50"],
            ],
        ),
        (
            2,
            [
                ["Brought Forward"],
                *header,
                ["", "20 Dr", "40", "10", "50"],
                ["Current Liabilities", "20 Cr", "10", "40", "50"],
                ["Trade", "15 Cr", "6", "20", "29"],
                ["Rent", "5 Cr", "4", "20", "21"],
                ["Grand Total", "", "50", "50", ""],
            ],
        ),
    ]


class TableRecoveryTests(unittest.TestCase):
    def test_no_rounding_at_whole_unit_control(self):
        table = ExtractedTable(
            rows=(
                ExtractedRow("Rent", closing_dr="19.99"),
                ExtractedRow("Bank", closing_cr="19.99"),
            ),
            printed_grand_total=("20", "20"),
        )
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(table, source_doc_id="test")

    def test_multi_column_closing_uses_label_and_last_pair(self):
        table = html_table(
            ["Code", "Account Head", "Opening Balance", "Actuals", "Net Balance"],
            ["101", "Fixtures", "4", "", "6", "", "10", ""],
            ["202", "Payable", "", "4", "", "6", "", "10"],
            ["Grand Total", "", "4", "4", "6", "6", "10", "10"],
        )
        tb = solve_extracted_table(table, source_doc_id="test")
        self.assertEqual([r.account_name for r in tb.lines], ["Fixtures", "Payable"])
        self.assertEqual(tb.lines[0].current_year_debit, Decimal("10"))

    def test_prior_period_only_if_entire_primary_blank(self):
        table = html_table(
            ["Particulars", "Debit", "Credit", "Debit", "Credit"],
            ["Rent", "", "", "12.15", ""],
            ["Payable", "", "", "", "12.15"],
            ["Grand Total", "", "", "12.15", "12.15"],
        )
        tb = solve_extracted_table(table, source_doc_id="test")
        self.assertEqual(tb.lines[0].current_year_debit, Decimal("12.15"))

    def test_printed_net_of_mixed_children_with_exact_carry(self):
        table = ExtractedTable(
            rows=(
                ExtractedRow("Current Assets", closing_dr="90"),
                ExtractedRow("Positive", closing_dr="100"),
                ExtractedRow("Overdraft", closing_cr="10"),
                ExtractedRow("Carried Over", row_kind="cf", closing_dr="90"),
                ExtractedRow("Capital", page_number=2, closing_cr="90"),
            ),
            printed_grand_total=("90", "90"),
        )
        audit = {}
        tb = solve_extracted_table(table, source_doc_id="test", audit=audit)
        self.assertEqual([r.account_name for r in tb.lines], ["Current Assets", "Capital"])
        self.assertEqual(len(audit["hierarchy"]["rolled_up"][0]["children"]), 2)

    def test_displaced_labels_require_complete_carry_and_turnover_proof(self):
        rows, proof = recover_columns(displaced())
        self.assertEqual([r.account_name for r in rows], ["Bank", "Cash", "Trade", "Rent"])
        self.assertEqual(proof["root_count"], 2)
        self.assertEqual(rows[0].closing_dr, "35")
        for page, row, column in [(1, 3, 4), (1, -1, 2), (1, -1, 3), (0, -1, 1), (0, -1, 4)]:
            pages = displaced()
            pages[page][1][row][column] = "99"
            self.assertIsNone(recover_columns(pages))

    def test_truncated_first_page_cannot_be_recovered(self):
        pages = displaced()
        pages[0][1].insert(0, ["Brought Forward"])
        self.assertIsNone(recover_columns(pages))
