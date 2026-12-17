"""Loop 2 generalization tests: proof-gated deterministic Stage B structural rules.

Positive cases are enriched multi-column tables (Opening + Tx Dr/Cr +
Closing) whose gross-total, nested-group, blank-subtotal and carry-over
structures are provable from independent turnover/hierarchy controls.
Bare closing-only lookalikes must still fail closed to Loop 1 / CA review.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import unittest

from src.engine.suspense_validator import OpeningDifferenceError
from src.ingest.stage_b_solver import (
    ExtractedRow,
    ExtractedTable,
    StageBSolverError,
    TruncatedTrialBalanceError,
    solve_extracted_table,
)


def _amount(value: int) -> str:
    return f"{Decimal(value):.2f}"


def _mc(name: str, opening_net: int, tx_dr: int, tx_cr: int, **kwargs) -> ExtractedRow:
    """Multi-column row whose closing satisfies Opening + Tx Dr - Tx Cr exactly."""
    closing_net = opening_net + tx_dr - tx_cr
    opening = f"{_amount(abs(opening_net))} {'Dr' if opening_net >= 0 else 'Cr'}"
    return ExtractedRow(
        account_name=name,
        opening=opening,
        tx_dr=_amount(tx_dr),
        tx_cr=_amount(tx_cr),
        closing_dr=_amount(closing_net) if closing_net > 0 else None,
        closing_cr=_amount(-closing_net) if closing_net < 0 else None,
        **kwargs,
    )


def _gt(dr: int, cr: int, **kwargs) -> ExtractedRow:
    return ExtractedRow(
        account_name="Grand Total",
        closing_dr=_amount(dr),
        closing_cr=_amount(cr),
        row_kind="grand_total",
        **kwargs,
    )


def _tb(rows, printed=None) -> ExtractedTable:
    return ExtractedTable(
        rows=tuple(rows),
        entity_name="Synthetic Generalization Co",
        fy_start=date(2025, 4, 1),
        fy_end=date(2026, 3, 31),
        printed_grand_total=(
            (_amount(printed[0]), _amount(printed[1])) if printed else None
        ),
    )


def _base_leaves():
    """Balanced multi-column leaves: Dr 2000.00 == Cr 2000.00.

    Turnover sums are Tx Dr 1200.00 / Tx Cr 500.00; gross closing volume
    (Dr + Cr) is 4000.00.
    """
    return [
        _mc("Alpha Debtors", 1000, 500, 200),
        _mc("Beta Cash", 0, 700, 0),
        _mc("Gamma Capital", -1200, 0, 300),
        _mc("Delta Sales", -500, 0, 0),
    ]


def _nested_rows():
    """Bold two-level groups with mixed-side children; leaves total 1300/1300."""
    return [
        _mc("Group Alpha", 600, 500, 400, is_bold=True),
        _mc("Group Beta", 800, 500, 300, is_bold=True),
        _mc("Alpha Debtors", 1000, 500, 200),
        _mc("Beta Creditors", -200, 0, 100),
        _mc("Epsilon Sales", -200, 0, 100),
        _mc("Gamma Capital", -700, 0, 0),
    ]


class TestLoop2GrossPrintedTotal(unittest.TestCase):
    def test_gross_duplicated_printed_total_multi_column(self):
        audit: dict[str, object] = {}
        table = _tb([*_base_leaves(), _gt(4000, 4000)], printed=(4000, 4000))
        tb = solve_extracted_table(table, source_doc_id="loop2-gross-dup.pdf", audit=audit)
        self.assertEqual(
            [line.account_name for line in tb.lines],
            ["Alpha Debtors", "Beta Cash", "Gamma Capital", "Delta Sales"],
        )
        self.assertEqual(sum(line.current_year_debit for line in tb.lines), Decimal("2000.00"))
        self.assertEqual(sum(line.current_year_credit for line in tb.lines), Decimal("2000.00"))
        self.assertTrue(audit.get("loop2_structural_fallback"))

    def test_gross_turnover_printed_total_multi_column(self):
        table = _tb([*_base_leaves(), _gt(1200, 500)], printed=(1200, 500))
        tb = solve_extracted_table(table, source_doc_id="loop2-gross-turnover.pdf")
        self.assertEqual(sum(line.current_year_debit for line in tb.lines), Decimal("2000.00"))
        self.assertEqual(sum(line.current_year_credit for line in tb.lines), Decimal("2000.00"))

    def test_closing_only_gross_lookalike_still_fails_closed(self):
        rows = [
            ExtractedRow("Alpha Debtors", closing_dr="2000.00"),
            ExtractedRow("Gamma Capital", closing_cr="2000.00"),
            _gt(4000, 4000),
        ]
        table = _tb(rows, printed=(4000, 4000))
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(table, source_doc_id="loop2-gross-bare.pdf")

    def test_gross_lookalike_without_proof_still_fails_closed(self):
        leaves = _base_leaves()
        leaves[0] = _mc("Alpha Debtors", 1000, 500, 201)  # identity broken by 1.00
        # Recompute Leaf A closing so leaf closings still balance at 2000/2000.
        leaves[0] = ExtractedRow(
            account_name="Alpha Debtors", opening="1000.00 Dr",
            tx_dr="500.00", tx_cr="201.00", closing_dr="1300.00",
        )
        table = _tb([*leaves, _gt(9999, 9999)], printed=(9999, 9999))
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(table, source_doc_id="loop2-gross-trap.pdf")


class TestLoop2NestedGroups(unittest.TestCase):
    def test_bold_mixed_side_nested_groups_collapse(self):
        audit: dict[str, object] = {}
        table = _tb([*_nested_rows(), _gt(1300, 1300)], printed=(1300, 1300))
        tb = solve_extracted_table(table, source_doc_id="loop2-nested.pdf", audit=audit)
        self.assertEqual(
            [line.account_name for line in tb.lines],
            ["Alpha Debtors", "Beta Creditors", "Epsilon Sales", "Gamma Capital"],
        )
        self.assertEqual(sum(line.current_year_debit for line in tb.lines), Decimal("1300.00"))
        self.assertEqual(sum(line.current_year_credit for line in tb.lines), Decimal("1300.00"))
        self.assertTrue(audit.get("loop2_structural_fallback"))

    def test_unproven_parent_net_still_fails_closed(self):
        rows = _nested_rows()
        rows[0] = _mc("Group Alpha", 600, 500, 300, is_bold=True)  # net 800, children net 700
        table = _tb([*rows, _gt(1300, 1300)], printed=(1300, 1300))
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(table, source_doc_id="loop2-nested-trap.pdf")

    def test_closing_only_unbolded_nested_lookalike_still_fails_closed(self):
        rows = [
            ExtractedRow("Head Control", closing_dr="1300.00"),
            ExtractedRow("Alpha Debtors", closing_dr="1300.00"),
            ExtractedRow("Beta Creditors", closing_cr="300.00"),
            ExtractedRow("Gamma Capital", closing_cr="1000.00"),
            _gt(1300, 1300),
        ]
        table = _tb(rows, printed=(1300, 1300))
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(table, source_doc_id="loop2-nested-bare.pdf")


class TestLoop2BlankSubtotal(unittest.TestCase):
    def _blank_table(self, bold: bool) -> ExtractedTable:
        rows = [
            _mc("—", 800, 500, 300, is_bold=bold),
            _mc("Alpha Debtors", 1000, 500, 200),
            _mc("Beta Creditors", -200, 0, 100),
            _mc("Gamma Capital", -1000, 0, 0),
        ]
        return _tb([*rows, _gt(1300, 1300)], printed=(1300, 1300))

    def test_bold_blank_subtotal_row_excluded(self):
        tb = solve_extracted_table(
            self._blank_table(bold=True), source_doc_id="loop2-blank-bold.pdf"
        )
        self.assertEqual(
            [line.account_name for line in tb.lines],
            ["Alpha Debtors", "Beta Creditors", "Gamma Capital"],
        )

    def test_turnover_evidenced_blank_subtotal_row_excluded(self):
        tb = solve_extracted_table(
            self._blank_table(bold=False), source_doc_id="loop2-blank-evidence.pdf"
        )
        self.assertEqual(
            [line.account_name for line in tb.lines],
            ["Alpha Debtors", "Beta Creditors", "Gamma Capital"],
        )
        self.assertEqual(sum(line.current_year_debit for line in tb.lines), Decimal("1300.00"))

    def test_closing_only_blank_lookalike_still_fails_closed(self):
        rows = [
            ExtractedRow("—", closing_dr="1000.00"),
            ExtractedRow("Alpha Debtors", closing_dr="1300.00"),
            ExtractedRow("Beta Creditors", closing_cr="300.00"),
            ExtractedRow("Gamma Capital", closing_cr="1000.00"),
            _gt(1300, 1300),
        ]
        table = _tb(rows, printed=(1300, 1300))
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(table, source_doc_id="loop2-blank-bare.pdf")


class TestLoop2CarryOver(unittest.TestCase):
    def _carry_table(self, cf_row: ExtractedRow, bf_row: ExtractedRow) -> ExtractedTable:
        rows = [
            _mc("Alpha Debtors", 1000, 500, 200, page_number=1),
            cf_row,
            bf_row,
            _mc("Beta Creditors", -200, 0, 100, page_number=2),
            _mc("Gamma Capital", -1000, 0, 0, page_number=2),
            _gt(1300, 1300, page_number=2),
        ]
        return _tb(rows, printed=(1300, 1300))

    def test_corroborated_carry_wins_over_uncorroborated_bf(self):
        cf = _mc("Carried Forward", 1000, 500, 200, page_number=1, row_kind="cf")
        bf = _mc("Brought Forward", 900, 100, 0, page_number=2, row_kind="bf")
        tb = solve_extracted_table(
            self._carry_table(cf, bf), source_doc_id="loop2-carry-resolved.pdf"
        )
        self.assertEqual(
            [line.account_name for line in tb.lines],
            ["Alpha Debtors", "Beta Creditors", "Gamma Capital"],
        )

    def test_carry_conflict_corroborated_by_neither_side_fails_closed(self):
        cf = _mc("Carried Forward", 900, 100, 0, page_number=1, row_kind="cf")
        bf = _mc("Brought Forward", 800, 100, 0, page_number=2, row_kind="bf")
        with self.assertRaisesRegex(StageBSolverError, "Conflicting brought and carried"):
            solve_extracted_table(
                self._carry_table(cf, bf), source_doc_id="loop2-carry-neither.pdf"
            )

    def test_opposite_sign_carry_conflict_fails_closed(self):
        cf = _mc("Carried Forward", 1000, 500, 200, page_number=1, row_kind="cf")
        bf = _mc("Brought Forward", -1300, 0, 0, page_number=2, row_kind="bf")
        with self.assertRaisesRegex(StageBSolverError, "Conflicting brought and carried"):
            solve_extracted_table(
                self._carry_table(cf, bf), source_doc_id="loop2-carry-opposite.pdf"
            )


class TestLoop2CombinedAndHardBlocks(unittest.TestCase):
    def test_combined_gross_nesting_carry_and_blank(self):
        rows = [
            _mc("Group Alpha", 600, 500, 400, is_bold=True, page_number=1),
            _mc("Group Beta", 800, 500, 300, is_bold=True, page_number=1),
            _mc("Alpha Debtors", 1000, 500, 200, page_number=1),
            _mc("Beta Creditors", -200, 0, 100, page_number=1),
            _mc("Epsilon Sales", -200, 0, 100, page_number=1),
            _mc("Carried Forward", 2000, 1500, 1100, page_number=1, row_kind="cf"),
            _mc("Brought Forward", 1900, 1500, 1000, page_number=2, row_kind="bf"),
            _mc("—", 200, 200, 200, is_bold=True, page_number=2),
            _mc("Cash Ledger", 300, 200, 0, page_number=2),
            _mc("Delta Creditors", -100, 0, 200, page_number=2),
            _mc("Gamma Capital", -900, 0, 0, page_number=2),
            _gt(3600, 3600, page_number=2),
        ]
        table = _tb(rows, printed=(3600, 3600))
        tb = solve_extracted_table(table, source_doc_id="loop2-combined.pdf")
        self.assertEqual(
            [line.account_name for line in tb.lines],
            [
                "Alpha Debtors", "Beta Creditors", "Epsilon Sales",
                "Cash Ledger", "Delta Creditors", "Gamma Capital",
            ],
        )
        self.assertEqual(sum(line.current_year_debit for line in tb.lines), Decimal("1800.00"))
        self.assertEqual(sum(line.current_year_credit for line in tb.lines), Decimal("1800.00"))

    def test_genuinely_unbalanced_multi_column_fails_closed(self):
        leaves = _base_leaves()
        leaves[2] = ExtractedRow(
            account_name="Gamma Capital", opening="1200.00 Cr",
            tx_dr="0.00", tx_cr="300.00", closing_cr="1750.00",
        )
        table = _tb([*leaves, _gt(2000, 2250)], printed=(2000, 2250))
        with self.assertRaises(StageBSolverError):
            solve_extracted_table(table, source_doc_id="loop2-unbalanced.pdf")

    def test_opening_difference_still_hard_blocked(self):
        rows = [
            *_base_leaves(),
            ExtractedRow("Difference in Opening Balances", closing_dr="250.00"),
            _gt(2000, 2000),
        ]
        table = _tb(rows, printed=(2000, 2000))
        with self.assertRaises(OpeningDifferenceError):
            solve_extracted_table(table, source_doc_id="loop2-opening-diff.pdf")

    def test_truncated_brought_forward_still_hard_blocked(self):
        from dataclasses import replace

        table = _tb([*_base_leaves(), _gt(2000, 2000)], printed=(2000, 2000))
        truncated = replace(table, starts_with_brought_forward=True)
        with self.assertRaises(TruncatedTrialBalanceError):
            solve_extracted_table(truncated, source_doc_id="loop2-truncated.pdf")


if __name__ == "__main__":
    unittest.main()
