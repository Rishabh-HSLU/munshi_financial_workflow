"""Offline deterministic tests for Stage B Decimal solver, identity recovery, tree dedup, and hard fail-closed gates."""

from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
from pathlib import Path
import unittest

from src.engine.suspense_validator import OpeningDifferenceError
from src.ingest.stage_b_solver import (
    apply_row_corrections,
    build_review_draft,
    find_identity_mismatches,
    ExtractedRow,
    ExtractedTable,
    StageBSolverError,
    TruncatedTrialBalanceError,
    parse_decimal_cell,
    solve_extracted_table,
)


class StageBSolverTests(unittest.TestCase):
    def test_duplicate_signed_column_cannot_invert_a_balanced_statement(self):
        table = ExtractedTable((
            ExtractedRow("Bank", opening="0", tx_dr="40", closing_signed="40", closing_cr="40"),
            ExtractedRow("Equity", opening="0", tx_cr="(40)", closing_signed="(40)", closing_cr="(40)"),
            ExtractedRow("Grand Total", tx_dr="40", tx_cr="(40)", closing_signed="0"),
        ))
        result = solve_extracted_table(table, source_doc_id="signed")
        self.assertEqual(result.lines[0].current_year_debit, Decimal("40"))
        self.assertEqual(result.lines[1].current_year_credit, Decimal("40"))
        self.assertEqual(find_identity_mismatches(table), [])

    def test_signed_split_columns_must_prove_both_printed_totals_after_dedup(self):
        from src.engine.suspense_validator import validate_trial_balance

        rows = (
            ExtractedRow("Assets", row_kind="group", indent_level=0, closing_dr="97.75"),
            ExtractedRow("Cash", indent_level=1, closing_dr="100"),
            ExtractedRow("Return", indent_level=1, closing_dr="(2.25)"),
            ExtractedRow("Capital", indent_level=0, closing_cr="110"),
            ExtractedRow("Reversal", indent_level=0, closing_cr="-12.25"),
        )
        tb = solve_extracted_table(ExtractedTable(rows, printed_grand_total=("97.75", "97.75")), source_doc_id="signed")
        self.assertEqual(sum(line.current_year_debit for line in tb.lines), Decimal("97.75"))
        self.assertEqual(sum(line.current_year_credit for line in tb.lines), Decimal("97.75"))
        self.assertEqual(len(tb.lines), 4)
        validated = validate_trial_balance(tb)
        self.assertEqual(validated.normalized_lines[1].current_year_credit, Decimal("2.25"))
        self.assertEqual(validated.normalized_lines[3].current_year_debit, Decimal("12.25"))
        for pair in (("97.76", "97.76"), ("97.75", "97.74"), ("100", "100")):
            with self.subTest(pair=pair), self.assertRaises(StageBSolverError):
                solve_extracted_table(ExtractedTable(rows, printed_grand_total=pair), source_doc_id="off")

    def test_intermediate_totals_are_excluded_through_final_control_and_review(self):
        rows = (
            ExtractedRow("Till", closing_dr="105"),
            ExtractedRow("TOTAL :", row_kind="total", closing_dr="105"),
            ExtractedRow("Asset total", row_kind="grand_total", closing_dr="105"),
            ExtractedRow("Bank", page_number=2, closing_dr="3.50"),
            ExtractedRow("Total", page_number=2, closing_dr="3.50"),
            ExtractedRow("Capital", page_number=2, closing_cr="108.50"),
            ExtractedRow("GRAND TOTAL :", page_number=2, closing_dr="108.50", closing_cr="108.50"),
            ExtractedRow("Summary", page_number=2, closing_cr="108.50"),
        )
        tb = solve_extracted_table(ExtractedTable(rows), source_doc_id="sections")
        self.assertEqual([r.account_name for r in tb.lines], ["Till", "Bank", "Capital"])
        wrong = ExtractedTable(rows[:6] + (ExtractedRow("Grand Total", 2, closing_dr="109", closing_cr="109"),))
        with self.assertRaises(StageBSolverError) as error:
            solve_extracted_table(wrong, source_doc_id="wrong")
        draft = build_review_draft(wrong, error=error.exception)
        self.assertEqual([r["row_index"] for r in draft["rows"]], [0, 3, 5])
        self.assertEqual(draft["printed_grand_total"]["row_index"], 6)
        self.assertEqual(draft["printed_grand_total"]["page_number"], 2)

    def test_balanced_subtotal_cannot_hide_later_rows_or_carry_conflicts(self):
        rows = (
            ExtractedRow("Bank", closing_dr="123"),
            ExtractedRow("Capital", closing_cr="123"),
            ExtractedRow("Total", closing_dr="123", closing_cr="123"),
            ExtractedRow("Carried Over", row_kind="cf", closing_dr="123", closing_cr="123"),
            ExtractedRow("Brought Forward", 2, row_kind="bf", closing_dr="123", closing_cr="120"),
            ExtractedRow("Receivable", 2, closing_dr="44"),
            ExtractedRow("Payable", 2, closing_cr="44"),
            ExtractedRow("Grand Total", 2, closing_dr="167", closing_cr="167"),
        )
        with self.assertRaisesRegex(StageBSolverError, "Conflicting"):
            solve_extracted_table(ExtractedTable(rows), source_doc_id="page")
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(ExtractedTable(rows[:3] + rows[5:6] + rows[-1:]), source_doc_id="missing")

    def test_equal_siblings_are_distinct_in_a_turnover_proven_hierarchy(self):
        rows = (
            ExtractedRow("Fees", row_kind="group", indent_level=0, tx_cr="50", closing_cr="50"),
            ExtractedRow("Admission", indent_level=1, tx_cr="25", closing_cr="25"),
            ExtractedRow("Exam", indent_level=1, tx_cr="25", closing_cr="25"),
            # The parent has lost its indentation. The turnover still proves the branch.
            ExtractedRow("Assets", row_kind="group", indent_level=0, tx_dr="50", closing_dr="50"),
            ExtractedRow("Bank", indent_level=0, tx_dr="40", closing_dr="40"),
            ExtractedRow("Till", indent_level=0, tx_dr="10", closing_dr="10"),
            ExtractedRow("Grand Total", row_kind="grand_total", tx_dr="50", tx_cr="50"),
        )
        audit = {}
        tb = solve_extracted_table(ExtractedTable(rows), source_doc_id="siblings", audit=audit)
        self.assertEqual([r.account_name for r in tb.lines], ["Admission", "Exam", "Bank", "Till"])
        self.assertEqual(audit["hierarchy"]["groups"], 2)

    def test_zero_ai_or_network_imports(self) -> None:
        src_path = Path(__file__).resolve().parents[1] / "src" / "ingest" / "stage_b_solver.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        forbidden = {
            "ai", "src.ai", "cohere", "openai", "anthropic", "httpx",
            "requests", "urllib", "urllib3", "aiohttp", "socket",
            "google.generativeai", "google.genai",
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden)
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").lstrip(".")
                self.assertNotIn(mod.split(".")[0], forbidden)

    def test_hard_reject_opening_difference_even_if_zero(self) -> None:
        table = ExtractedTable(
            rows=(
                ExtractedRow("Cash in Hand", closing_dr="100.00"),
                ExtractedRow("Difference in Opening Balances", closing_cr="0.00"),
                ExtractedRow("Capital Account", closing_cr="100.00"),
            )
        )
        with self.assertRaises(OpeningDifferenceError):
            solve_extracted_table(table, source_doc_id="TB020-test")

    def test_hard_reject_truncated_brought_forward_page1(self) -> None:
        # Both via Stage A flag and via first body row on page 1.
        table_flagged = ExtractedTable(
            rows=(
                ExtractedRow("Cash", closing_dr="100.00"),
                ExtractedRow("Capital", closing_cr="100.00"),
            ),
            starts_with_brought_forward=True,
        )
        with self.assertRaises(TruncatedTrialBalanceError):
            solve_extracted_table(table_flagged, source_doc_id="TB013-flag")

        table_row = ExtractedTable(
            rows=(
                ExtractedRow("Brought Forward", page_number=1, row_kind="bf", closing_dr="500.00", closing_cr="500.00"),
                ExtractedRow("Cash", page_number=1, closing_dr="100.00"),
                ExtractedRow("Capital", page_number=1, closing_cr="100.00"),
            )
        )
        with self.assertRaises(TruncatedTrialBalanceError):
            solve_extracted_table(table_row, source_doc_id="TB013-row")

    def test_post_total_summary_box_and_toatl_typo_truncated(self) -> None:
        # Covers TB009 p1 (4-row summary table below TOTAL) and TB023clean (TOATL typo).
        table = ExtractedTable(
            rows=(
                ExtractedRow("Cash", closing_dr="1,500.00"),
                ExtractedRow("Capital", closing_cr="1,500.00"),
                ExtractedRow("TOATL", closing_dr="1,500.00", closing_cr="1,500.00"),
                ExtractedRow("Summary Assets", closing_dr="1,500.00"),
                ExtractedRow("Summary Liabilities", closing_cr="1,500.00"),
            )
        )
        tb = solve_extracted_table(table, source_doc_id="TB009-TB023")
        self.assertEqual([l.account_name for l in tb.lines], ["Cash", "Capital"])
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("1500.00"))

    def test_bold_leaf_rows_preserved_and_proven_parents_deduplicated(self) -> None:
        # Covers TB028clean (bold leaf rows must NOT be dropped) + TB027clean multi-level Tally tree.
        table = ExtractedTable(
            rows=(
                ExtractedRow("Current Assets", indent_level=0, is_bold=True, row_kind="group", closing_dr="300.00"),
                ExtractedRow("Cash-in-Hand", indent_level=1, is_bold=True, row_kind="group", closing_dr="100.00"),
                ExtractedRow("Petty Cash", indent_level=2, is_bold=False, closing_dr="100.00"),
                ExtractedRow("Bank Accounts", indent_level=1, is_bold=True, closing_dr="200.00"),
                # Bold leaf row with NO children -> must be preserved!
                ExtractedRow("Capital Account", indent_level=0, is_bold=True, closing_cr="300.00"),
                ExtractedRow("Carried Over", page_number=1, row_kind="cf", closing_dr="300.00", closing_cr="300.00"),
                ExtractedRow("Brought Forward", page_number=2, row_kind="bf", closing_dr="300.00", closing_cr="300.00"),
                ExtractedRow("Grand Total", page_number=2, row_kind="grand_total", closing_dr="300.00", closing_cr="300.00"),
            )
        )
        tb = solve_extracted_table(table, source_doc_id="TB027-TB028")
        self.assertEqual([l.account_name for l in tb.lines], ["Petty Cash", "Bank Accounts", "Capital Account"])
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("300.00"))
        self.assertEqual(sum(l.current_year_credit for l in tb.lines), Decimal("300.00"))

    def test_cropped_dr_cr_recovered_via_accounting_identity(self) -> None:
        # Covers TB012 / TB029clean where closing Dr/Cr suffix is cropped off the right edge.
        table = ExtractedTable(
            rows=(
                # Opening 100 Dr + Tx Dr 50 - Tx Cr 20 = +130 -> Dr
                ExtractedRow("Cash", opening="100.00 Dr", tx_dr="50.00", tx_cr="20.00", closing_signed="130.00"),
                # Opening 200 Cr + Tx Dr 70 - Tx Cr 0 = -130 -> Cr
                ExtractedRow("Creditors", opening="200.00 Cr", tx_dr="70.00", tx_cr="0.00", closing_signed="130.00"),
            )
        )
        tb = solve_extracted_table(table, source_doc_id="TB012-identity")
        by_name = {l.account_name: (l.current_year_debit, l.current_year_credit) for l in tb.lines}
        self.assertEqual(by_name["Cash"], (Decimal("130.00"), Decimal("0")))
        self.assertEqual(by_name["Creditors"], (Decimal("0"), Decimal("130.00")))

    def test_cropped_dr_cr_ambiguous_fails_closed(self) -> None:
        # Identity does not match -> must NEVER guess.
        table = ExtractedTable(
            rows=(
                ExtractedRow("Cash", opening="100.00 Dr", tx_dr="0", tx_cr="0", closing_signed="999.00"),
            )
        )
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(table, source_doc_id="TB012-ambiguous")

    def test_redundant_signs_and_dr_cr_in_debit_credit_columns(self) -> None:
        # Covers TB004 (+/- paired with Dr/Cr) and TB028clean (Dr/Cr inside Debit/Credit columns).
        table = ExtractedTable(
            rows=(
                ExtractedRow("Cash", closing_dr="+1,250.50 Dr"),
                ExtractedRow("Capital", closing_cr="-1,250.50 Cr"),
            )
        )
        tb = solve_extracted_table(table, source_doc_id="TB004-TB028-signs")
        self.assertEqual(tb.lines[0].current_year_debit, Decimal("1250.50"))
        self.assertEqual(tb.lines[1].current_year_credit, Decimal("1250.50"))

        # Conflicting suffix inside Debit column must fail closed.
        with self.assertRaises(StageBSolverError):
            parse_decimal_cell("100.00 Cr", expected_side="dr")

    def test_blank_primary_comparative_column_promotion(self) -> None:
        # Covers TB025clean (primary year blank, prior comparative column populated).
        table = ExtractedTable(
            rows=(
                ExtractedRow("Cash", closing_dr=None, closing_cr=None, comparative_dr="4,500.00"),
                ExtractedRow("Capital", closing_dr=None, closing_cr=None, comparative_cr="4,500.00"),
            )
        )
        tb = solve_extracted_table(table, source_doc_id="TB025-comparative")
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("4500.00"))
        self.assertEqual(sum(l.current_year_credit for l in tb.lines), Decimal("4500.00"))

    def test_mixed_unit_rupees_vs_lakhs_normalization(self) -> None:
        # Covers TB024clean: Opening & Tx in Rupees, Closing in Lakhs (1e5 scale).
        table = ExtractedTable(
            rows=(
                ExtractedRow(
                    "Cash in Hand",
                    opening="100000.00 Dr",
                    tx_dr="50000.00",
                    tx_cr="0.00",
                    closing_dr="1.50",  # Lakhs -> 150,000.00 Rupees
                ),
                ExtractedRow(
                    "Bank Account",
                    opening="200000.00 Dr",
                    tx_dr="0.00",
                    tx_cr="50000.00",
                    closing_dr="1.50",  # Lakhs -> 150,000.00 Rupees
                ),
                ExtractedRow(
                    "Capital Fund",
                    opening="300000.00 Cr",
                    tx_dr="0.00",
                    tx_cr="0.00",
                    closing_cr="3.00",  # Lakhs -> 300,000.00 Rupees
                ),
            )
        )
        tb = solve_extracted_table(table, source_doc_id="TB024-lakhs")
        by_name = {l.account_name: (l.current_year_debit, l.current_year_credit) for l in tb.lines}
        self.assertEqual(by_name["Cash in Hand"], (Decimal("150000.00"), Decimal("0")))
        self.assertEqual(by_name["Capital Fund"], (Decimal("0"), Decimal("300000.00")))

    def test_subtree_only_parent_fallback_on_source_pdf_rounding_drift(self) -> None:
        # Covers TB026clean: one subtree's leaves drift by 0.47 from its parent while another subtree is exact.
        table = ExtractedTable(
            rows=(
                # Exact subtree -> keep leaves!
                ExtractedRow("Fixed Assets", indent_level=0, is_bold=True, row_kind="group", closing_dr="500.00"),
                ExtractedRow("Computers", indent_level=1, closing_dr="300.00"),
                ExtractedRow("Furniture", indent_level=1, closing_dr="200.00"),
                # Drifting subtree (leaves sum to 100.47 vs parent 100.00, drift = 0.47 <= 1.00) -> fall back to parent only here!
                ExtractedRow("Current Assets", indent_level=0, is_bold=True, row_kind="group", closing_dr="100.00"),
                ExtractedRow("Cash", indent_level=1, closing_dr="60.24"),
                ExtractedRow("Petty Cash", indent_level=1, closing_dr="40.23"),
                # Credit side matches exact Grand Total 600.00
                ExtractedRow("Capital Account", indent_level=0, is_bold=True, closing_cr="600.00"),
                ExtractedRow("Grand Total", row_kind="grand_total", closing_dr="600.00", closing_cr="600.00"),
            )
        )
        tb = solve_extracted_table(table, source_doc_id="TB026-drift")
        names = [l.account_name for l in tb.lines]
        self.assertEqual(names, ["Computers", "Furniture", "Current Assets", "Capital Account"])
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("600.00"))
        self.assertEqual(sum(l.current_year_credit for l in tb.lines), Decimal("600.00"))

    def test_unbalanced_table_fails_closed_without_plug(self) -> None:
        table = ExtractedTable(
            rows=(
                ExtractedRow("Cash", closing_dr="100.00"),
                ExtractedRow("Capital", closing_cr="95.00"),
            )
        )
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(
                table,
                source_doc_id="unbalanced",
                financial_year_start=date(2024, 4, 1),
                financial_year_end=date(2025, 3, 31),
            )


    def test_transactions_grand_total_not_confused_with_closing_total(self) -> None:
        # Single-signed-closing Tally layout: Grand Total prints Transactions Dr/Cr, closing is blank.
        table = ExtractedTable(
            printed_grand_total=("20,926,885.28", "20,926,885.28"),
            rows=(
                ExtractedRow("Fixed Assets", indent_level=0, is_bold=True, row_kind="group", tx_dr="100.00", closing_signed="-500.00 Dr"),
                ExtractedRow("Computers", indent_level=1, tx_dr="100.00", closing_signed="-500.00 Dr"),
                ExtractedRow("Capital Account", indent_level=0, is_bold=True, row_kind="group", tx_cr="100.00", closing_signed="+500.00 Cr"),
                ExtractedRow("Capital", indent_level=1, tx_cr="100.00", closing_signed="+500.00 Cr"),
                ExtractedRow("Grand Total", row_kind="grand_total", tx_dr="20,926,885.28", tx_cr="20,926,885.28"),
            ),
        )
        tb = solve_extracted_table(table, source_doc_id="TB004-tx-gt")
        self.assertEqual([l.account_name for l in tb.lines], ["Computers", "Capital"])
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("500.00"))
        self.assertEqual(sum(l.current_year_credit for l in tb.lines), Decimal("500.00"))


    def test_identity_mismatch_pinpoints_single_digit_ocr_error_and_patches_cleanly(self) -> None:
        # Cash has 1-digit OCR error in closing_dr (521.00 instead of 500.00; 100 + 400 - 0 = 500)
        table = ExtractedTable(
            rows=(
                ExtractedRow("Cash in Hand", page_number=1, opening="100.00 Dr", tx_dr="400.00", tx_cr="0.00", closing_dr="521.00"),
                ExtractedRow("Capital Fund", page_number=1, opening="500.00 Cr", tx_dr="0.00", tx_cr="0.00", closing_cr="500.00"),
            )
        )
        mismatches = find_identity_mismatches(table)
        self.assertEqual(len(mismatches), 1)
        self.assertEqual(mismatches[0].account_name, "Cash in Hand")
        self.assertEqual(mismatches[0].delta, Decimal("21.00"))

        patched = apply_row_corrections(
            table,
            {
                (1, "cash in hand"): ExtractedRow(
                    "Cash in Hand", page_number=1, opening="100.00 Dr", tx_dr="400.00", tx_cr="0.00", closing_dr="500.00"
                )
            },
        )
        tb = solve_extracted_table(patched, source_doc_id="repaired")
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("500.00"))
        self.assertEqual(sum(l.current_year_credit for l in tb.lines), Decimal("500.00"))


    def test_horizontal_identity_repairs_closing_ocr_slip_when_triple_locked(self) -> None:
        # Mirrors TB001: Opening + Actuals tie exactly, while 1 row has a stray Closing Cr OCR slip.
        table = ExtractedTable(
            rows=(
                ExtractedRow("Tax Revenue", page_number=1, opening_dr="0", opening_cr="100.00", tx_dr="0", tx_cr="50.00", closing_dr="0", closing_cr="150.00"),
                ExtractedRow("Receivable", page_number=1, opening_dr="100.00", opening_cr="0", tx_dr="50.00", tx_cr="0", closing_dr="150.00", closing_cr="99.00"),
                ExtractedRow("Cleared Control", page_number=1, opening_dr="0", opening_cr="0", tx_dr="25.00", tx_cr="25.00", closing_dr="0", closing_cr="12.00"),
                ExtractedRow("Grand Total", page_number=1, row_kind="grand_total", closing_dr="150", closing_cr="150"),
            ),
            printed_grand_total=("150", "150"),
        )
        tb = solve_extracted_table(table, source_doc_id="identity-locked")
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("150.00"))
        self.assertEqual(sum(l.current_year_credit for l in tb.lines), Decimal("150.00"))

    def test_horizontal_identity_fails_closed_when_opening_and_tx_do_not_tie(self) -> None:
        table = ExtractedTable(
            rows=(
                ExtractedRow("Cash", page_number=1, opening_dr="100.00", opening_cr="0", tx_dr="50.00", tx_cr="0", closing_dr="999.00", closing_cr="0"),
                ExtractedRow("Capital", page_number=1, opening_dr="0", opening_cr="100.00", tx_dr="0", tx_cr="40.00", closing_dr="0", closing_cr="140.00"),
                ExtractedRow("Bank", page_number=1, opening_dr="0", opening_cr="0", tx_dr="0", tx_cr="0", closing_dr="0", closing_cr="0"),
            )
        )
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(table, source_doc_id="identity-unbalanced")


    def test_null_and_lone_side_tokens_and_contra_cr_in_dr_column(self) -> None:
        table = ExtractedTable(
            rows=(
                ExtractedRow("Bank OD", page_number=1, closing_dr="500.00 Cr", closing_cr="null"),
                ExtractedRow("Cash", page_number=1, closing_dr="500.00", closing_cr="D"),
                ExtractedRow("Empty Marker", page_number=1, closing_dr="C", closing_cr="none"),
            )
        )
        tb = solve_extracted_table(table, source_doc_id="contra-tokens")
        by_name = {l.account_name: (l.current_year_debit, l.current_year_credit) for l in tb.lines}
        self.assertEqual(by_name["Bank OD"], (Decimal("0"), Decimal("500.00")))
        self.assertEqual(by_name["Cash"], (Decimal("500.00"), Decimal("0")))


if __name__ == "__main__":
    unittest.main()
