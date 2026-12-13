"""Permanent synthetic adversaries for clean Indian Trial Balance ingestion."""

from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
import os
import unittest
from unittest.mock import patch

import pymupdf

from src.ai import AIGatewayError
from src.ingest.stage1_geometry import extract_document_geometry
from src.ingest.stage2_schema import MetadataSheetError, map_column_schema
from src.ingest.stage4_repair import ingest_trial_balance
from src.ingest.stage4_vision_extractors import _call_text_structurer
from src.ingest.stage_b_solver import (
    ExtractedRow as R,
    ExtractedTable as T,
    StageBSolverError,
    build_review_draft,
    solve_extracted_table,
)


FAILURE_MODES = (
    "Two-column Dr/Cr; Indian grouping; parenthesized negative values",
    "Four-column opening/net-transaction/net-closing Tally layout",
    "Blank closing Grand Total with transaction-only totals",
    "Six-column opening, transactions and signed closing balances",
    "Partially spaced Grand Total and Carried Over labels (Gra n d T o tal / Carried O v er)",
    "Partially spaced Brought Forward controls (Bro u gh t Forward)",
    "Cross-page parent/child rows and wrapped ledger labels",
    "Mixed-sign contra children under Capital and Current Assets",
    "Active zero-closing accounts with nonzero movement",
    "Duplicate leaf names across groups and bold leaves",
    "Horizontal T-shape debit and credit panels",
    "Rs. in Lakhs and Rs. in Thousands amount scaling",
    "Profit & Loss A/c with an opening balance inside a Trial Balance",
    "Balance Sheet, P&L, stock reports, Party Ledger and Day Book abstention",
    "needs_ca_review without a source mismatch still pins a row",
    "Gemini 429 structurer switches provider without retrying that key",
)

_REPORTS = Path("reports")
_AMOUNT_COLUMNS = 220


def make_pdf(
    path: Path,
    rows: list[tuple[str, ...]],
    headers: tuple[str, ...] = ("Particulars", "Debit", "Credit"),
    *,
    title: str = "Trial Balance",
    unit: str = "",
    extra_pages: tuple[list[tuple[str, ...]], ...] = (),
) -> None:
    """Create a selectable-text PDF with widely separated, stable table columns."""
    width = max(850, 100 + len(headers) * _AMOUNT_COLUMNS)
    with pymupdf.open() as doc:
        for page_idx, page_rows in enumerate((rows, *extra_pages)):
            page = doc.new_page(width=width, height=842)
            if page_idx == 0:
                page.insert_text((35, 35), "Synthetic Trading", fontsize=10)
                page.insert_text((35, 52), title, fontsize=10)
                page.insert_text((35, 69), "01-04-2024 to 31-03-2025", fontsize=10)
                if unit:
                    page.insert_text((35, 86), unit, fontsize=10)
            xs = [35 + i * _AMOUNT_COLUMNS for i in range(len(headers))]
            for y, row in enumerate((headers, *page_rows)):
                for x, cell in zip(xs, row, strict=True):
                    if cell:
                        page.insert_text((x, 125 + y * 19), cell, fontsize=9)
        doc.save(path)


class CleanTBInvariants(unittest.TestCase):
    def setUp(self) -> None:
        _REPORTS.mkdir(exist_ok=True)
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("network forbidden")))
        self.enterContext(patch("src.ingest.stage4_repair.call_ai", side_effect=AssertionError("AI forbidden")))
        self.enterContext(patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("schema AI forbidden")))
        self.enterContext(patch.dict(os.environ, {"DISABLE_STAGE_AB": "", "PDF_OCR_BACKEND": ""}))

    def solve(self, rows: list[R], total: str = "100"):
        tb = solve_extracted_table(
            T(tuple(rows), fy_start=date(2024, 4, 1), fy_end=date(2025, 3, 31)),
            source_doc_id="synthetic-clean-tb",
        )
        self.assertEqual(sum((line.current_year_debit for line in tb.lines), Decimal(0)), Decimal(total))
        self.assertEqual(sum((line.current_year_credit for line in tb.lines), Decimal(0)), Decimal(total))
        return tb

    def test_mixed_contra_cross_page_duplicate_names_and_bold_leaf(self) -> None:
        tb = self.solve([
            R("Capital", indent_level=0, row_kind="group", closing_cr="80"),
            R("Balance", indent_level=1, closing_cr="100"),
            R("Less: Drawing", page_number=2, indent_level=1, closing_dr="20"),
            R("Current Assets", page_number=2, indent_level=0, row_kind="group", closing_dr="80"),
            R("Balance", page_number=2, indent_level=1, is_bold=True, closing_dr="80"),
        ])
        self.assertEqual([line.account_name for line in tb.lines].count("Balance"), 2)

    def test_current_asset_cash_contra_child(self) -> None:
        self.solve([
            R("Current Assets", indent_level=0, row_kind="group", closing_dr="80"),
            R("Bank", indent_level=1, closing_dr="100"),
            R("Cash-in-Hand", indent_level=1, closing_cr="20"),
            R("Capital", indent_level=0, closing_cr="80"),
        ])

    def test_transaction_only_grand_total_and_zero_closing_active_account(self) -> None:
        tb = self.solve([
            R("Cash", opening="90 Dr", tx_dr="20", tx_cr="10", closing_signed="100 Dr"),
            R("Capital", opening="90 Cr", tx_dr="10", tx_cr="20", closing_signed="100 Cr"),
            R("Clearing", opening="0", tx_dr="5", tx_cr="5", closing_signed="0"),
            R("Grand Total", row_kind="grand_total", tx_dr="35", tx_cr="35"),
        ])
        clearing = next((line for line in tb.lines if line.account_name == "Clearing"), None)
        self.assertIsNotNone(clearing, "a zero-closing account with activity must remain auditable")
        assert clearing is not None
        self.assertEqual((clearing.current_year_debit, clearing.current_year_credit), (Decimal(0), Decimal(0)))

    def test_six_column_opening_transactions_and_closing(self) -> None:
        self.solve([
            R("Cash", opening_dr="90", opening_cr="0", tx_dr="20", tx_cr="10", closing_dr="100"),
            R("Capital", opening_cr="90", opening_dr="0", tx_dr="10", tx_cr="20", closing_cr="100"),
        ])

    def test_spaced_total_and_carry_controls(self) -> None:
        self.solve([
            R("Cash", closing_dr="100"),
            R("Capital", closing_cr="100"),
            R("Carried O v er", closing_dr="100", closing_cr="100"),
            R("Gra n d T o tal", closing_dr="100", closing_cr="100"),
        ])

    def test_parenthesized_negative_and_indian_grouping(self) -> None:
        self.solve([
            R("Bank", closing_dr="1,00,100"),
            R("Reversal", closing_dr="(100)"),
            R("Capital", closing_cr="1,00,000"),
        ], "100100")

    def test_profit_and_loss_opening_ledger_is_not_a_header(self) -> None:
        tb = self.solve([
            R("Cash", opening_dr="100", closing_dr="100"),
            R("Profit & Loss A/c", opening_cr="100", closing_cr="100"),
        ])
        self.assertIn("Profit & Loss A/c", {line.account_name for line in tb.lines})

    def test_needs_ca_review_always_pins_a_source_row_or_control(self) -> None:
        examples = [
            (T(()), StageBSolverError("Unresolved table")),
            (
                T((R("Cash", closing_dr="100"), R("Capital", closing_cr="100"))),
                StageBSolverError("Unresolved source control"),
            ),
            (T((R("Cash", closing_dr="100"), R("Capital", closing_cr="99"))),
             StageBSolverError("Unresolved tie-out")),
        ]
        for table, error in examples:
            with self.subTest(table=table):
                draft = build_review_draft(table, error=error)
                self.assertEqual(draft["status"], "needs_ca_review")
                self.assertGreaterEqual(len(draft["flagged_rows"]), 1)

    def test_structurer_429_switches_to_independent_provider(self) -> None:
        models: list[str | None] = []

        def call(*args, **kwargs):
            model = os.environ.get("AI_MODEL_F3")
            models.append(model)
            if model and model.startswith("gemini"):
                raise AIGatewayError("HTTP 429 quota exhausted")
            return "structured"

        with patch.dict(os.environ, {"COHERE_API_KEY": "synthetic-test-key"}):
            result, _ = _call_text_structurer(
                "table",
                page_number=1,
                band_note="",
                model_name="gemini-3.5-flash-lite",
                source_doc_id="synthetic-clean-tb",
                user_id="test",
                call_ai_fn=call,
                sleep_fn=lambda _: None,
            )
        self.assertEqual(result, "structured")
        self.assertEqual(models, ["gemini-3.5-flash-lite", "command-a-03-2025"])

    def test_clean_pdf_layouts_are_exact_and_fast(self) -> None:
        cases = [
            (
                ("Particulars", "Debit", "Credit"),
                [("Cash", "100", ""), ("Profit & Loss A/c", "", "100"), ("Grand Total", "100", "100")],
                "",
                "100",
            ),
            (
                ("Particulars", "Opening Balance", "Net Transactions", "Closing Balance"),
                [
                    ("Cash", "90 Dr", "20 Dr", "110 Dr"),
                    ("Capital", "90 Cr", "20 Cr", "110 Cr"),
                    ("Grand Total", "", "", ""),
                ],
                "",
                "110",
            ),
            (
                ("Particulars", "Opening Balance", "Transactions Debit", "Transactions Credit", "Closing Balance"),
                [
                    ("Cash", "90 Dr", "20", "10", "100 Dr"),
                    ("Capital", "90 Cr", "10", "20", "100 Cr"),
                    ("Grand Total", "", "30", "30", ""),
                ],
                "",
                "100",
            ),
            (
                ("Particulars", "Opening Debit", "Opening Credit", "Transactions Debit", "Transactions Credit", "Closing Balance"),
                [
                    ("Cash", "90", "", "20", "10", "100 Dr"),
                    ("Capital", "", "90", "10", "20", "100 Cr"),
                    ("Clearing", "", "", "5", "5", "0"),
                    ("Grand Total", "", "", "35", "35", ""),
                ],
                "",
                "100",
            ),
            (
                ("Debit Particulars", "Debit", "Credit Particulars", "Credit"),
                [("Cash", "100", "Capital", "100"), ("Grand Total", "100", "", "100")],
                "",
                "100",
            ),
            (
                ("Particulars", "Debit", "Credit"),
                [("Cash", "1", ""), ("Capital", "", "1"), ("Grand Total", "1", "1")],
                "Rs. in Lakhs",
                "100000",
            ),
            (
                ("Particulars", "Debit", "Credit"),
                [("Cash", "1", ""), ("Capital", "", "1"), ("Grand Total", "1", "1")],
                "Amount in Thousands",
                "1000",
            ),
            (
                ("Particulars", "Debit", "Credit"),
                [
                    ("Cash", "100", ""),
                    ("Capital", "", "100"),
                    ("C a r r i e d  O v e r", "100", "100"),
                    ("G r a n d  T o t a l", "100", "100"),
                ],
                "",
                "100",
            ),
        ]
        with TemporaryDirectory(dir=_REPORTS) as tmp:
            for headers, rows, unit, total in cases:
                with self.subTest(headers=headers, unit=unit):
                    path = Path(tmp) / "generated.pdf"
                    make_pdf(path, rows, headers, unit=unit)
                    start = perf_counter()
                    tb = ingest_trial_balance(path, source_doc_id="synthetic-clean-tb", allow_ai=False)
                    elapsed = perf_counter() - start
                    self.assertLess(elapsed, 2.0, f"synthetic deterministic PDF took {elapsed:.3f}s")
                    self.assertEqual(
                        sum((line.current_year_debit for line in tb.lines), Decimal(0)), Decimal(total),
                    )
                    self.assertEqual(
                        sum((line.current_year_credit for line in tb.lines), Decimal(0)), Decimal(total),
                    )

    def test_four_column_net_transactions_are_mapped(self) -> None:
        headers = ("Particulars", "Opening Balance", "Net Transactions", "Closing Balance")
        rows = [
            ("Cash", "90 Dr", "20 Dr", "110 Dr"),
            ("Capital", "90 Cr", "20 Cr", "110 Cr"),
            ("Grand Total", "", "", ""),
        ]
        with TemporaryDirectory(dir=_REPORTS) as tmp:
            path = Path(tmp) / "net-transactions.pdf"
            make_pdf(path, rows, headers)
            geometry = extract_document_geometry(path)
            schema = map_column_schema(geometry, allow_ai=False)
        self.assertIsNotNone(schema.tx_signed)

    def test_cross_page_parent_and_wrapped_ledger_pdf(self) -> None:
        headers = ("Particulars", "Debit", "Credit")
        page_one = [("Current Assets", "", ""), ("Cash in", "", "")]
        page_two = [("Hand", "100", ""), ("Capital", "", "100"), ("Grand Total", "100", "100")]
        with TemporaryDirectory(dir=_REPORTS) as tmp:
            path = Path(tmp) / "wrapped.pdf"
            make_pdf(path, page_one, headers, extra_pages=(page_two,))
            tb = ingest_trial_balance(path, source_doc_id="synthetic-wrapped-tb", allow_ai=False)
        names = [line.account_name for line in tb.lines]
        self.assertIn("Cash in Hand", names)

    def test_partially_spaced_footer_labels_are_excluded_in_pdf(self) -> None:
        rows = [
            ("Cash", "100", ""),
            ("Capital", "", "100"),
            ("Bro u gh t Forward", "100", "100"),
            ("Carried O v er", "100", "100"),
            ("Gra n d T o tal", "100", "100"),
        ]
        with TemporaryDirectory(dir=_REPORTS) as tmp:
            path = Path(tmp) / "partial-spaced-controls.pdf"
            make_pdf(path, rows)
            tb = ingest_trial_balance(path, source_doc_id="synthetic-partial-spaced", allow_ai=False)
        self.assertEqual({line.account_name for line in tb.lines}, {"Cash", "Capital"})

    def test_pdf_subtotals_with_mixed_contra_children_keep_leaf_rows(self) -> None:
        rows = [
            ("Capital Account", "", "80"),
            ("  Balance", "", "100"),
            ("  Less: Drawing", "20", ""),
            ("Current Assets", "80", ""),
            ("  Bank", "100", ""),
            ("  Cash-in-Hand", "", "20"),
            ("Grand Total", "120", "120"),
        ]
        with TemporaryDirectory(dir=_REPORTS) as tmp:
            path = Path(tmp) / "mixed-contra-subtotals.pdf"
            make_pdf(path, rows)
            tb = ingest_trial_balance(path, source_doc_id="synthetic-contra-subtotals", allow_ai=False)
        names = {line.account_name for line in tb.lines}
        self.assertEqual(names, {"Balance", "Less: Drawing", "Bank", "Cash-in-Hand"})
        self.assertEqual(
            sum((line.current_year_debit for line in tb.lines), Decimal(0)),
            Decimal("120"),
        )

    def test_non_tb_pdf_abstention_before_ai(self) -> None:
        titles = (
            "Balance Sheet",
            "Profit & Loss",
            "Stock-In-Hand",
            "Stock Group Summary",
            "Party Ledger",
            "Day Book",
        )
        with TemporaryDirectory(dir=_REPORTS) as tmp:
            for title in titles:
                with self.subTest(title=title):
                    path = Path(tmp) / "non-tb.pdf"
                    make_pdf(
                        path,
                        [("Cash", "100", ""), ("Capital", "", "100"), ("Grand Total", "100", "100")],
                        title=title,
                    )
                    with self.assertRaises(MetadataSheetError):
                        ingest_trial_balance(path, source_doc_id="synthetic-non-tb", allow_ai=False)


if __name__ == "__main__":
    unittest.main()
