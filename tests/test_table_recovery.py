"""Synthetic controls for table grammar and multi-page hierarchy proofs."""

from decimal import Decimal
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from src.ingest import stage4_vision_extractors as vision
from src.engine.suspense_validator import OpeningDifferenceError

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

    def test_later_opening_block_does_not_depend_on_structurer(self):
        pages = [(1, "bad layout"), (2, "<table><tr><td>Difference in Opening Balances</td></tr></table>")]
        with (
            patch.object(vision, "parse_pdf_tables", return_value=pages),
            patch.object(vision, "_structure_markdown_page_with_ai", side_effect=AssertionError("unavailable")),
        ):
            result = vision._extract_segment_with_llamaparse(
                "fake.pdf",
                SimpleNamespace(
                    page_numbers=(1, 2),
                    entity_hint=None,
                    fy_start=None,
                    fy_end=None,
                    starts_with_brought_forward=False,
                ),
            )
        self.assertEqual(result.table.rows[0].page_number, 2)
        with self.assertRaisesRegex(OpeningDifferenceError, "Difference in Opening"):
            solve_extracted_table(result.table, source_doc_id="example")

    def test_code_matched_rereads_need_both_group_and_grand_totals(self):
        def make_table(*rows):
            return (
                "<table>"
                + "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
                + "</table>"
            )

        ledger = make_table(
            ["Code", "Account Head", "Debit", "Credit"],
            ["101", "Rent", "124.50", ""],
            ["201", "Payable", "", "24.50"],
            ["", "Total", "24.50", "24.50"],
        )
        for code, subtotal, total, expected in [
            ("101", "24.50", "24.50", True),
            ("102", "24.50", "24.50", False),
            ("101", "24.51", "24.50", False),
            ("101", "24.50", "24.51", False),
        ]:
            summary = make_table(["100", subtotal, ""], ["200", "", "24.50"], ["Total", total, "24.50"])
            with (
                patch.object(vision, "parse_pdf_tables", return_value=[(1, ledger + summary)]),
                patch("src.ingest.stage_b_voting._read_lines", return_value=[f"{code} Rent 24.50"]),
            ):
                result = vision._extract_segment_with_llamaparse(
                    "fake.pdf",
                    SimpleNamespace(
                        page_numbers=(1,),
                        entity_hint=None,
                        fy_start=None,
                        fy_end=None,
                        starts_with_brought_forward=False,
                    ),
                )
            self.assertEqual(bool(result.pages[0].cell_rereads), expected)
            self.assertEqual(result.table.rows[0].closing_dr, "24.50" if expected else "124.50")

    def test_sliced_ocr_preserves_original_page_and_rejects_missing_page(self):
        import pymupdf

        md = "<table><tr><th>Particulars</th><th>Debit</th><th>Credit</th></tr><tr><td>Rent</td><td>42</td><td></td></tr></table>"
        with pymupdf.open() as doc:
            for _ in range(4):
                doc.new_page()
            pdf = doc.tobytes()
        segment = SimpleNamespace(
            page_numbers=(2, 3), entity_hint=None, fy_start=None, fy_end=None, starts_with_brought_forward=False
        )

        def parse(path, **kwargs):
            with pymupdf.open(path) as uploaded:
                self.assertEqual(len(uploaded), 2)
            return [(1, md), (2, md)]

        with patch.object(vision, "parse_pdf_tables", side_effect=parse):
            result = vision._extract_segment_with_llamaparse(pdf, segment, only_segment=True)
        self.assertEqual([r.page_number for r in result.table.rows], [2, 3])
        with (
            patch.object(vision, "parse_pdf_tables", return_value=[(1, md)]),
            self.assertRaises(vision.VisionExtractionError),
        ):
            vision._extract_segment_with_llamaparse(pdf, segment, only_segment=True)

    def test_dated_caption_before_numbered_table_needs_no_structuring(self):
        md = (
            '<table><thead><tr><th colspan="5">Example Trust<br>Trial Balance as on 31.03.2023</th></tr>'
            '<tr><th>SN</th><th>Particulars</th><th>Code</th><th>Debit</th><th>Credit</th></tr></thead>'
            '<tbody><tr><td>1</td><td>Cash</td><td>600</td><td>17.08</td><td></td></tr>'
            '<tr><td>2</td><td>Capital</td><td>900</td><td></td><td>17.08</td></tr>'
            '<tr><td></td><td>Total</td><td></td><td>17.08</td><td>17.08</td></tr></tbody></table>'
        )
        segment = SimpleNamespace(
            page_numbers=(1,), entity_hint=None, fy_start=None, fy_end=None, starts_with_brought_forward=False,
        )
        with patch.object(vision, "parse_pdf_tables", return_value=[(1, md)]), patch.object(
            vision, "_structure_markdown_page_with_ai", side_effect=AssertionError("unavailable")
        ):
            result = vision._extract_segment_with_llamaparse("fake.pdf", segment)
        tb = solve_extracted_table(result.table, source_doc_id="test")
        self.assertEqual([r.account_name for r in tb.lines], ["Cash", "Capital"])
        self.assertEqual(str(result.table.fy_end), "2023-03-31")
        self.assertEqual(result.total_input_tokens, 0)
