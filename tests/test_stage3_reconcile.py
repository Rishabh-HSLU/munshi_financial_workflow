"""Offline deterministic tests for Stage 3 projection, Grand Total anchoring, dedup, and tie-out."""

from __future__ import annotations

import ast
from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.request

from openpyxl import Workbook
import pymupdf

from src.engine.suspense_validator import OpeningDifferenceError
from src.engine.trial_balance import TrialBalance
from src.ingest.stage1_geometry import (
    ColumnBand,
    DocumentGeometry,
    GeoCell,
    GeoRow,
    GeoToken,
    PageGeometry,
    _build_pdf_page_geometry,
    _collect_digital_spans,
    _tokens_from_digital_spans,
    extract_document_geometry,
)
from src.ingest.stage2_schema import ColumnSchema, map_column_schema
from src.ingest.stage3_reconcile import (
    AmountParseError,
    FlaggedBox,
    Stage3FlagReport,
    _is_repeated_header_row,
    _project_row,
    _schema_columns,
    parse_stage3_amount,
    reconcile_stage3,
)


FIXTURES = Path(__file__).parent / "fixtures"


def _excel_bytes(rows: list[list[object]]) -> bytes:
    wb = Workbook()
    ws = wb.active
    for row in rows:
        ws.append(row)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _make_pair_geometry(
    rows_spec: list[tuple[str, str | None, str | None, float, str]],
    *,
    source_kind: str = "digital",
    entity_name: str = "Synthetic Test Co.",
    grand_total: tuple[str, str, str] | None = None,
    post_total_rows: list[tuple[str, str | None, str | None]] = (),
    confs: dict[int, float] | None = None,
) -> tuple[DocumentGeometry, ColumnSchema]:
    """Build deterministic Stage 1 + Stage 2 objects for controlled unit tests."""
    confs = confs or {}
    geo_rows: list[GeoRow] = []

    def _mk_cell(text: str, x0: float, y0: float, x1: float, y1: float, band: int, conf: float, role: str) -> GeoCell:
        tok = GeoToken(text, x0, y0, x1, y1, conf, source_kind, font_role=role)  # type: ignore[arg-type]
        return GeoCell(text, x0, y0, x1, y1, conf, font_role=role, column_band=band, tokens=(tok,))  # type: ignore[arg-type]

    # Row 0: Header
    h_cells = (
        _mk_cell("Particulars", 40.0, 40.0, 200.0, 52.0, 0, 100.0, "bold"),
        _mk_cell("Debit", 320.0, 40.0, 400.0, 52.0, 1, 100.0, "bold"),
        _mk_cell("Credit", 430.0, 40.0, 510.0, 52.0, 2, 100.0, "bold"),
    )
    geo_rows.append(GeoRow(1, 0, (40.0, 40.0, 510.0, 52.0), h_cells, 40.0, font_role="bold"))

    row_idx = 1
    for label, dr, cr, indent_x, font_role in rows_spec:
        y0 = 60.0 + row_idx * 16.0
        y1 = y0 + 12.0
        conf = confs.get(row_idx, 100.0)
        cells = [_mk_cell(label, indent_x, y0, indent_x + 120.0, y1, 0, 100.0, font_role)]
        if dr is not None:
            cells.append(_mk_cell(dr, 330.0, y0, 400.0, y1, 1, conf, font_role))
        if cr is not None:
            cells.append(_mk_cell(cr, 440.0, y0, 510.0, y1, 2, conf, font_role))
        bbox = (min(c.x0 for c in cells), y0, max(c.x1 for c in cells), y1)
        geo_rows.append(GeoRow(1, row_idx, bbox, tuple(cells), indent_x, font_role=font_role))  # type: ignore[arg-type]
        row_idx += 1

    if grand_total is not None:
        gt_label, gt_dr, gt_cr = grand_total
        y0 = 60.0 + row_idx * 16.0
        y1 = y0 + 12.0
        conf = confs.get(row_idx, 100.0)
        gt_cells = []
        if gt_label:
            gt_cells.append(_mk_cell(gt_label, 40.0, y0, 140.0, y1, 0, conf, "bold"))
        if gt_dr:
            gt_cells.append(_mk_cell(gt_dr, 330.0, y0, 400.0, y1, 1, conf, "bold"))
        if gt_cr:
            gt_cells.append(_mk_cell(gt_cr, 440.0, y0, 510.0, y1, 2, conf, "bold"))
        bbox = (min(c.x0 for c in gt_cells), y0, max(c.x1 for c in gt_cells), y1)
        geo_rows.append(GeoRow(1, row_idx, bbox, tuple(gt_cells), 40.0, font_role="bold"))
        row_idx += 1

    for label, dr, cr in post_total_rows:
        y0 = 60.0 + row_idx * 16.0
        y1 = y0 + 12.0
        cells = [_mk_cell(label, 40.0, y0, 180.0, y1, 0, 100.0, "regular")]
        if dr is not None:
            cells.append(_mk_cell(dr, 330.0, y0, 400.0, y1, 1, 100.0, "regular"))
        if cr is not None:
            cells.append(_mk_cell(cr, 440.0, y0, 510.0, y1, 2, 100.0, "regular"))
        bbox = (min(c.x0 for c in cells), y0, max(c.x1 for c in cells), y1)
        geo_rows.append(GeoRow(1, row_idx, bbox, tuple(cells), 40.0))
        row_idx += 1

    bands = (
        ColumnBand(0, 40.0, 260.0, 260.0, len(geo_rows), is_numeric=False),
        ColumnBand(1, 320.0, 400.0, 400.0, len(geo_rows), is_numeric=True),
        ColumnBand(2, 430.0, 510.0, 510.0, len(geo_rows), is_numeric=True),
    )
    page = PageGeometry(1, 595.0, 842.0, source_kind, None, (), tuple(geo_rows), column_bands=bands)  # type: ignore[arg-type]
    geom = DocumentGeometry(pages=(page,), source_path="synthetic.pdf", file_format="pdf")
    schema = ColumnSchema(
        table_start=(1, 1),
        header_signature=("Particulars", "Debit", "Credit"),
        layout="closing_pair",
        schema_source="deterministic_fast_path",
        particulars=(40.0, 260.0),
        closing_dr=(320.0, 400.0),
        closing_cr=(430.0, 510.0),
        entity_name=entity_name,
        fy_start=date(2025, 4, 1),
        fy_end=date(2026, 3, 31),
        header_rows=((1, 0),),
    )
    return geom, schema


class Stage3ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.audit_time = datetime(2026, 4, 1, 9, 30, tzinfo=timezone.utc)

    def test_column_projection_preserves_blank_cells_t_account_and_signed_layouts(self):
        # 1. Excel closing_pair, legacy .xls, signed_closing, and adjusted_derived
        for rel_path, expected_count, expected_total in (
            ("indian_trial_balance.xlsx", 4, Decimal("250000")),
            ("legacy_trial_balance.xls", 4, Decimal("225000")),
            ("closing_balance_trial_balance.xlsx", 2, Decimal("50")),
            ("backtest/proprietorship_03_sharma_xlsx/trial-balance-format-excel.xlsx", 22, Decimal("3923500")),
        ):
            with self.subTest(fixture=rel_path):
                geom = extract_document_geometry(FIXTURES / rel_path)
                schema = map_column_schema(geom, allow_ai=False)
                tb = reconcile_stage3(geom, schema, source_doc_id="xls-doc", timestamp=self.audit_time)
                self.assertIsInstance(tb, TrialBalance)
                assert isinstance(tb, TrialBalance)
                self.assertEqual(len(tb.lines), expected_count)
                self.assertEqual(sum((l.current_year_debit for l in tb.lines), Decimal(0)), expected_total)
                self.assertEqual(sum((l.current_year_credit for l in tb.lines), Decimal(0)), expected_total)
                self.assertTrue(all(type(l.current_year_debit) is Decimal for l in tb.lines))
                self.assertTrue(all(l.source_doc_id == "xls-doc" and l.timestamp == self.audit_time for l in tb.lines))

        # 2. Multi-page digital PDF (repeated headers, B/F, C/F, Page Total, blank cells preserved)
        multi_geom = extract_document_geometry(FIXTURES / "multipage_trial_balance.pdf")
        multi_schema = map_column_schema(multi_geom, allow_ai=False)
        multi_tb = reconcile_stage3(
            multi_geom,
            multi_schema,
            source_doc_id="multi-pdf",
            financial_year_start=date(2025, 4, 1),
            financial_year_end=date(2026, 3, 31),
            timestamp=self.audit_time,
        )
        self.assertIsInstance(multi_tb, TrialBalance)
        assert isinstance(multi_tb, TrialBalance)
        self.assertEqual(
            [(l.account_name, l.current_year_debit, l.current_year_credit) for l in multi_tb.lines],
            [("Main Current Account", Decimal("1000"), Decimal("0")), ("Share Capital", Decimal("0"), Decimal("1000"))],
        )

        # 3. Signed Dr/Cr multi-page digital PDF (isai_ragam)
        signed_geom = extract_document_geometry(FIXTURES / "backtest/raw/isai_ragam_multipage_tb.pdf")
        signed_schema = map_column_schema(signed_geom, allow_ai=False)
        signed_tb = reconcile_stage3(signed_geom, signed_schema, source_doc_id="signed-pdf", timestamp=self.audit_time)
        self.assertIsInstance(signed_tb, TrialBalance)
        assert isinstance(signed_tb, TrialBalance)
        self.assertEqual(len(signed_tb.lines), 44)
        self.assertEqual(sum((l.current_year_debit for l in signed_tb.lines), Decimal(0)), Decimal("3772962.87"))
        self.assertEqual(sum((l.current_year_credit for l in signed_tb.lines), Decimal(0)), Decimal("3772962.87"))

        # 4. Synthetic T-account Excel + real multi-page ICAI T-account PDF (with glued tokens & wrapped credit labels)
        t_xlsx = Path(self.temp.name) / "t_account.xlsx"
        t_xlsx.write_bytes(
            _excel_bytes([
                ["T-Shape Traders"],
                ["Particulars", "Debit", "Particulars", "Credit"],
                ["Cash", "1,200", "Capital", "2,000"],
                ["Bank", "800", "", ""],
            ])
        )
        t_geom = extract_document_geometry(t_xlsx)
        t_schema = map_column_schema(t_geom, allow_ai=False)
        t_tb = reconcile_stage3(
            t_geom,
            t_schema,
            source_doc_id="t-xlsx",
            financial_year_start=date(2025, 4, 1),
            financial_year_end=date(2026, 3, 31),
        )
        self.assertIsInstance(t_tb, TrialBalance)
        assert isinstance(t_tb, TrialBalance)
        self.assertEqual(
            [(l.account_name, l.current_year_debit, l.current_year_credit) for l in t_tb.lines],
            [
                ("Cash", Decimal("1200"), Decimal("0")),
                ("Bank", Decimal("800"), Decimal("0")),
                ("Capital", Decimal("0"), Decimal("2000")),
            ],
        )

        with pymupdf.open(FIXTURES / "backtest/company_01_icai_haria/74715bos60485-inter-p1-cp11-u1.pdf") as doc:
            pages = []
            for pnum in (29, 30):
                p = doc[pnum - 1]
                spans, _, _ = _collect_digital_spans(p)
                pages.append(
                    _build_pdf_page_geometry(
                        _tokens_from_digital_spans(spans),
                        page_number=pnum,
                        width=float(p.rect.width),
                        height=float(p.rect.height),
                        source_kind="digital",
                        dpi=None,
                    )
                )
        haria_geom = DocumentGeometry(pages=tuple(pages), source_path="haria.pdf", file_format="pdf")
        haria_schema = map_column_schema(haria_geom, allow_ai=False)
        haria_tb = reconcile_stage3(
            haria_geom,
            haria_schema,
            source_doc_id="haria-t",
            financial_year_start=date(2020, 4, 1),
            financial_year_end=date(2021, 3, 31),
        )
        self.assertIsInstance(haria_tb, TrialBalance)
        assert isinstance(haria_tb, TrialBalance)
        self.assertEqual(len(haria_tb.lines), 35)
        self.assertEqual(sum((l.current_year_debit for l in haria_tb.lines), Decimal(0)), Decimal("8535000"))
        self.assertEqual(sum((l.current_year_credit for l in haria_tb.lines), Decimal(0)), Decimal("8535000"))
        self.assertIn("Equity Shares Capital (Shares of `10 each)", [l.account_name for l in haria_tb.lines])
        self.assertIn("Depreciation provision: Machinery", [l.account_name for l in haria_tb.lines])

        # 5. Sparse blank-cell PDF rows never shift Debit/Credit left
        sparse_geom, sparse_schema = _make_pair_geometry(
            [
                ("Cash", "250.00", None, 40.0, "regular"),
                ("Capital", None, "250.00", 40.0, "regular"),
            ]
        )
        sparse_tb = reconcile_stage3(sparse_geom, sparse_schema, source_doc_id="sparse-blank")
        self.assertIsInstance(sparse_tb, TrialBalance)
        assert isinstance(sparse_tb, TrialBalance)
        self.assertEqual(
            [(l.account_name, l.current_year_debit, l.current_year_credit) for l in sparse_tb.lines],
            [("Cash", Decimal("250.00"), Decimal("0")), ("Capital", Decimal("0"), Decimal("250.00"))],
        )

    def test_grand_total_anchors_table_end_and_excludes_post_total_workings(self):
        # Tier 2 workbook with plain "Total" footer
        tier2_geom = extract_document_geometry(FIXTURES / "tier2_hardening_trial_balance.xlsx")
        tier2_schema = map_column_schema(tier2_geom, allow_ai=False)
        tier2_tb = reconcile_stage3(tier2_geom, tier2_schema, source_doc_id="tier2")
        self.assertIsInstance(tier2_tb, TrialBalance)
        assert isinstance(tier2_tb, TrialBalance)
        self.assertEqual(sum((l.current_year_debit for l in tier2_tb.lines), Decimal(0)), Decimal("250000"))

        # Unlabeled balanced pair + post-total narrative exclusion (proprietorship_01_icai_english)
        with pymupdf.open(FIXTURES / "backtest/proprietorship_01_icai_english/88110bos-aps2240-ch7u1.pdf") as doc:
            p = doc[43]
            spans, _, _ = _collect_digital_spans(p)
            pg = _build_pdf_page_geometry(
                _tokens_from_digital_spans(spans),
                page_number=44,
                width=float(p.rect.width),
                height=float(p.rect.height),
                source_kind="digital",
                dpi=None,
            )
        p01_geom = DocumentGeometry(pages=(pg,), source_path="mittal.pdf", file_format="pdf")
        p01_schema = map_column_schema(p01_geom, allow_ai=False)
        p01_tb = reconcile_stage3(
            p01_geom,
            p01_schema,
            source_doc_id="p01",
            financial_year_start=date(2021, 4, 1),
            financial_year_end=date(2022, 3, 31),
        )
        self.assertIsInstance(p01_tb, TrialBalance)
        assert isinstance(p01_tb, TrialBalance)
        self.assertEqual(len(p01_tb.lines), 16)
        self.assertEqual(sum((l.current_year_debit for l in p01_tb.lines), Decimal(0)), Decimal("2607000"))

        # Synthetic document with trailing post-total workings and secondary table after Grand Total
        geom, schema = _make_pair_geometry(
            [
                ("Cash", "500.00", None, 40.0, "regular"),
                ("Capital", None, "500.00", 40.0, "regular"),
            ],
            grand_total=("Grand Total", "500.00", "500.00"),
            post_total_rows=[
                ("Closing Stock Working", "99,999.00", None),
                ("Secondary Period Table", "1,234.00", "2,000.00"),
                ("Grand Total", "99,999.00", "2,000.00"),
            ],
        )
        res = reconcile_stage3(geom, schema, source_doc_id="anchor-test")
        self.assertIsInstance(res, TrialBalance)
        assert isinstance(res, TrialBalance)
        self.assertEqual([l.account_name for l in res.lines], ["Cash", "Capital"])
        self.assertEqual(sum((l.current_year_debit for l in res.lines), Decimal(0)), Decimal("500.00"))

        # Printed Grand Total mismatch against balanced line sums must fail closed with Stage3FlagReport
        bad_gt_geom, bad_gt_schema = _make_pair_geometry(
            [
                ("Cash", "500.00", None, 40.0, "regular"),
                ("Capital", None, "500.00", 40.0, "regular"),
            ],
            grand_total=("Grand Total", "600.00", "600.00"),
        )
        report = reconcile_stage3(bad_gt_geom, bad_gt_schema, source_doc_id="gt-mismatch")
        self.assertIsInstance(report, Stage3FlagReport)
        assert isinstance(report, Stage3FlagReport)
        self.assertEqual(report.printed_grand_total, (Decimal("600.00"), Decimal("600.00")))
        self.assertEqual(report.debit_minus_printed, Decimal("-100.00"))
        self.assertEqual(report.credit_minus_printed, Decimal("-100.00"))
        self.assertEqual(report.flagged_boxes[0].kind, "grand_total")

    def test_bottom_up_deduplication_opening_difference_and_exact_decimal_validation(self):
        # 1. Mixed-side indentation-bounded net proof + font_role hierarchy + standalone Tally group
        geom, schema = _make_pair_geometry(
            [
                ("Capital Account", "30.00", None, 40.0, "bold"),
                ("Accumulated Loss", "130.00", None, 60.0, "italic"),
                ("Share Capital", None, "100.00", 60.0, "italic"),
                ("Custom Header", "200.00", None, 40.0, "bold"),
                ("Sub A", "120.00", None, 40.0, "regular"),
                ("Sub B", "80.00", None, 40.0, "regular"),
                ("Sundry Creditors", None, "230.00", 40.0, "bold"),
            ],
            grand_total=("Grand Total", "230.00", "330.00"),  # intentionally mismatched if Credit not 330 -> adjust
        )
        # Wait: lines after dedup have Dr=130+120+80=330, Cr=100+230=330 -> Grand Total=(330, 330)
        geom, schema = _make_pair_geometry(
            [
                ("Capital Account", "30.00", None, 40.0, "bold"),
                ("Accumulated Loss", "130.00", None, 60.0, "italic"),
                ("Share Capital", None, "100.00", 60.0, "italic"),
                ("Custom Header", "200.00", None, 40.0, "bold"),
                ("Sub A", "120.00", None, 40.0, "regular"),
                ("Sub B", "80.00", None, 40.0, "regular"),
                ("Sundry Creditors", None, "230.00", 40.0, "bold"),
            ],
            grand_total=("Grand Total", "330.00", "330.00"),
        )
        tb = reconcile_stage3(geom, schema, source_doc_id="dedup-test")
        self.assertIsInstance(tb, TrialBalance)
        assert isinstance(tb, TrialBalance)
        self.assertEqual(
            [l.account_name for l in tb.lines],
            ["Accumulated Loss", "Share Capital", "Sub A", "Sub B", "Sundry Creditors"],
        )

        # 2. Standalone balance-bearing Tally group followed by same-amount unrelated ledger
        stand_geom, stand_schema = _make_pair_geometry(
            [
                ("Fixed Assets", "1000.00", None, 40.0, "bold"),
                ("Office Rent", "1000.00", None, 40.0, "regular"),
                ("Share Capital", None, "2000.00", 40.0, "regular"),
            ],
            grand_total=("Grand Total", "2000.00", "2000.00"),
        )
        stand_tb = reconcile_stage3(stand_geom, stand_schema, source_doc_id="standalone")
        self.assertIsInstance(stand_tb, TrialBalance)
        assert isinstance(stand_tb, TrialBalance)
        self.assertEqual([l.account_name for l in stand_tb.lines], ["Fixed Assets", "Office Rent", "Share Capital"])

        # 3. One-paisa mismatch prevents false subtotal deduplication
        paisa_geom, paisa_schema = _make_pair_geometry(
            [
                ("Fixed Assets", "50.01", None, 40.0, "bold"),
                ("Equipment", "50.00", None, 60.0, "italic"),
                ("Share Capital", None, "50.00", 40.0, "regular"),
            ],
        )
        paisa_rep = reconcile_stage3(paisa_geom, paisa_schema, source_doc_id="one-paisa")
        self.assertIsInstance(paisa_rep, Stage3FlagReport)
        assert isinstance(paisa_rep, Stage3FlagReport)
        self.assertEqual(paisa_rep.flagged_boxes[0].kind, "subtotal_mismatch")
        self.assertEqual(paisa_rep.flagged_boxes[0].residual, Decimal("0.01"))

        # 3b. Rounding drift in the detail is collapsed to the authoritative group only when
        # the resulting roots tie out exactly against the printed Grand Total.
        drift_geom, drift_schema = _make_pair_geometry(
            [
                ("Group A", "100.00", None, 40.0, "bold"),
                ("Child A1", "60.00", None, 40.0, "regular"),
                ("Child A2", "40.01", None, 40.0, "regular"),
                ("Group B", None, "100.00", 40.0, "regular"),
            ],
            grand_total=("Grand Total", "100.00", "100.00"),
        )
        drift_tb = reconcile_stage3(drift_geom, drift_schema, source_doc_id="rounding-drift")
        self.assertIsInstance(drift_tb, TrialBalance)
        assert isinstance(drift_tb, TrialBalance)
        self.assertEqual([l.account_name for l in drift_tb.lines], ["Group A", "Group B"])
        self.assertEqual(sum(l.current_year_debit for l in drift_tb.lines),
                         sum(l.current_year_credit for l in drift_tb.lines))

        # 4. OpeningDifferenceError takes precedence even with 0/blank/illegible earlier cells or inside child group
        od_geom = extract_document_geometry(FIXTURES / "opening_difference_trial_balance.xlsx")
        od_schema = map_column_schema(od_geom, allow_ai=False)
        with self.assertRaises(OpeningDifferenceError):
            reconcile_stage3(
                od_geom,
                od_schema,
                source_doc_id="od-xlsx",
                financial_year_start=date(2025, 4, 1),
                financial_year_end=date(2026, 3, 31),
            )

        od_zero_geom, od_zero_schema = _make_pair_geometry(
            [
                ("Cash", "illegible", None, 40.0, "regular"),
                ("Opening Group", "100.00", None, 40.0, "bold"),
                ("Difference in Opening Balances", "-", "-", 60.0, "italic"),
            ]
        )
        with self.assertRaises(OpeningDifferenceError):
            reconcile_stage3(od_zero_geom, od_zero_schema, source_doc_id="od-precedence")

        # 5. Exact Decimal amount parsing & rejection checks
        self.assertEqual(parse_stage3_amount("₹ 1,23,456.78 Dr", expected_side="dr"), (Decimal("123456.78"), "dr"))
        self.assertEqual(parse_stage3_amount("` 1,34,287.52Dr", expected_side="dr"), (Decimal("134287.52"), "dr"))
        self.assertEqual(parse_stage3_amount("(1,000.50)"), (Decimal("-1000.50"), None))
        for bad_val, expected_side, exc_type in (
            (10.5, None, TypeError),
            ("1e5", None, AmountParseError),
            ("NaN", None, AmountParseError),
            ("Infinity", None, AmountParseError),
            ("50.00 Cr", "dr", AmountParseError),
            ("-50.00 Dr", "dr", AmountParseError),
            ("100.00", "dr", None),  # valid
        ):
            if exc_type is None:
                self.assertEqual(parse_stage3_amount(bad_val, expected_side=expected_side), (Decimal("100.00"), None))
            else:
                with self.assertRaises(exc_type):
                    parse_stage3_amount(bad_val, expected_side=expected_side)

    def test_stage3_flag_report_emission_and_surgical_patch_repair(self):
        # 1. Surgical residual match flags ONLY the suspect row(s), carrying exact page/bbox/residual/reason
        gap_no_gt_geom, gap_no_gt_schema = _make_pair_geometry(
            [
                ("Cash", "500.00", None, 40.0, "regular"),
                ("Bank", "500.00", None, 40.0, "regular"),
                ("Extra Debit", "125.50", None, 40.0, "regular"),
                ("Capital", None, "1000.00", 40.0, "regular"),
            ],
        )
        gap_no_gt_report = reconcile_stage3(gap_no_gt_geom, gap_no_gt_schema, source_doc_id="gap-no-gt")
        self.assertIsInstance(gap_no_gt_report, Stage3FlagReport)
        assert isinstance(gap_no_gt_report, Stage3FlagReport)
        self.assertEqual(gap_no_gt_report.residual, Decimal("125.50"))
        self.assertEqual(len(gap_no_gt_report.flagged_boxes), 1)
        box = gap_no_gt_report.flagged_boxes[0]
        self.assertIsInstance(box, FlaggedBox)
        self.assertEqual(box.kind, "residual_match")
        self.assertEqual(box.page, 1)
        self.assertEqual(box.page_number, 1)
        self.assertEqual(box.row_index, 3)
        self.assertEqual(box.residual, Decimal("125.50"))
        self.assertEqual(box.bbox, gap_no_gt_geom.pages[0].rows[3].bbox)
        self.assertIn("125.50", box.reason)

        gap_geom, gap_schema = _make_pair_geometry(
            [
                ("Cash", "500.00", None, 40.0, "regular"),
                ("Bank", "500.00", None, 40.0, "regular"),
                ("Extra Debit", "125.50", None, 40.0, "regular"),
                ("Capital", None, "1000.00", 40.0, "regular"),
            ],
            grand_total=("Grand Total", "1000.00", "1000.00"),
        )
        gap_report = reconcile_stage3(gap_geom, gap_schema, source_doc_id="gap-test")
        self.assertIsInstance(gap_report, Stage3FlagReport)
        assert isinstance(gap_report, Stage3FlagReport)
        self.assertEqual([b.kind for b in gap_report.flagged_boxes], ["grand_total", "residual_match"])
        self.assertEqual({b.row_index for b in gap_report.flagged_boxes}, {3, 5})

        # 2. Unparseable cell, low-confidence cell, missing Dr/Cr tag, and column straddle emission
        bad_geom, bad_schema = _make_pair_geometry(
            [
                ("Cash", "10O.00", None, 40.0, "regular"),
                ("Capital", None, "100.00", 40.0, "regular"),
            ],
        )
        bad_report = reconcile_stage3(bad_geom, bad_schema, source_doc_id="unparseable-test")
        self.assertIsInstance(bad_report, Stage3FlagReport)
        assert isinstance(bad_report, Stage3FlagReport)
        self.assertEqual(len(bad_report.flagged_boxes), 1)
        self.assertEqual(bad_report.flagged_boxes[0].kind, "unparseable_amount")
        self.assertEqual(bad_report.flagged_boxes[0].raw_text, "10O.00")

        low_conf_geom, low_conf_schema = _make_pair_geometry(
            [
                ("Cash", "100.00", None, 40.0, "regular"),
                ("Capital", None, "100.00", 40.0, "regular"),
            ],
            source_kind="scanned",
            confs={1: 22.0},
        )
        low_conf_report = reconcile_stage3(low_conf_geom, low_conf_schema, source_doc_id="low-conf")
        self.assertIsInstance(low_conf_report, Stage3FlagReport)
        assert isinstance(low_conf_report, Stage3FlagReport)
        self.assertEqual(len(low_conf_report.flagged_boxes), 1)
        self.assertEqual(low_conf_report.flagged_boxes[0].kind, "low_confidence")
        self.assertEqual(low_conf_report.flagged_boxes[0].row_index, 1)

        # Signed closing missing Dr/Cr side tag emits missing_side FlaggedBox
        signed_rows = (
            GeoRow(
                1,
                0,
                (40.0, 40.0, 500.0, 52.0),
                (
                    GeoCell("Particulars", 40.0, 40.0, 200.0, 52.0, 100.0, font_role="bold"),
                    GeoCell("Closing Balance", 420.0, 40.0, 500.0, 52.0, 100.0, font_role="bold"),
                ),
                40.0,
                font_role="bold",
            ),
            GeoRow(
                1,
                1,
                (40.0, 70.0, 500.0, 82.0),
                (
                    GeoCell("Cash", 40.0, 70.0, 100.0, 82.0, 100.0),
                    GeoCell("100.00 Dr", 420.0, 70.0, 500.0, 82.0, 100.0),
                ),
                40.0,
            ),
            GeoRow(
                1,
                2,
                (40.0, 90.0, 500.0, 102.0),
                (
                    GeoCell("Capital", 40.0, 90.0, 100.0, 102.0, 100.0),
                    GeoCell("100.00", 420.0, 90.0, 500.0, 102.0, 100.0),
                ),
                40.0,
            ),
        )
        signed_schema = ColumnSchema(
            table_start=(1, 1),
            header_signature=("Particulars", "Closing Balance"),
            layout="signed_closing",
            schema_source="deterministic_fast_path",
            particulars=(40.0, 250.0),
            closing_signed=(420.0, 500.0),
            fy_start=date(2025, 4, 1),
            fy_end=date(2026, 3, 31),
        )
        signed_page = PageGeometry(1, 595.0, 842.0, "digital", None, (), signed_rows)
        missing_side_rep = reconcile_stage3(
            DocumentGeometry(pages=(signed_page,)),
            signed_schema,
            source_doc_id="missing-side",
        )
        self.assertIsInstance(missing_side_rep, Stage3FlagReport)
        assert isinstance(missing_side_rep, Stage3FlagReport)
        self.assertEqual([b.kind for b in missing_side_rep.flagged_boxes], ["missing_side"])
        self.assertEqual(missing_side_rep.flagged_boxes[0].row_index, 2)

        # Column straddle across closing_dr and closing_cr emits column_straddle FlaggedBox
        straddle_rows = (
            GeoRow(
                1,
                0,
                (40.0, 40.0, 510.0, 52.0),
                (
                    GeoCell("Particulars", 40.0, 40.0, 200.0, 52.0, 100.0, font_role="bold"),
                    GeoCell("Debit", 320.0, 40.0, 400.0, 52.0, 100.0, font_role="bold"),
                    GeoCell("Credit", 430.0, 40.0, 510.0, 52.0, 100.0, font_role="bold"),
                ),
                40.0,
                font_role="bold",
            ),
            GeoRow(
                1,
                1,
                (40.0, 70.0, 470.0, 82.0),
                (
                    GeoCell("Cash", 40.0, 70.0, 120.0, 82.0, 100.0),
                    GeoCell("100.00", 360.0, 70.0, 470.0, 82.0, 25.0),
                ),
                40.0,
            ),
            GeoRow(
                1,
                2,
                (40.0, 90.0, 510.0, 102.0),
                (
                    GeoCell("Capital", 40.0, 90.0, 120.0, 102.0, 100.0),
                    GeoCell("100.00", 440.0, 90.0, 510.0, 102.0, 100.0),
                ),
                40.0,
            ),
        )
        straddle_page = PageGeometry(1, 595.0, 842.0, "scanned", 250, (), straddle_rows)
        straddle_rep = reconcile_stage3(
            DocumentGeometry(pages=(straddle_page,)),
            gap_schema,
            source_doc_id="straddle",
        )
        self.assertIsInstance(straddle_rep, Stage3FlagReport)
        assert isinstance(straddle_rep, Stage3FlagReport)
        self.assertEqual([b.kind for b in straddle_rep.flagged_boxes], ["column_straddle"])
        self.assertEqual(straddle_rep.flagged_boxes[0].row_index, 1)

        # 3. Real scanned PDFs: NAPC (1 Grand Total FlaggedBox) + Picard (3 FlaggedBoxes) + surgical patches pass Stage 3
        napc_geom = extract_document_geometry(FIXTURES / "backtest/napc_radiance_llp/trial_balance.pdf")
        napc_schema = map_column_schema(napc_geom, allow_ai=False)
        napc_report = reconcile_stage3(napc_geom, napc_schema, source_doc_id="napc")
        self.assertIsInstance(napc_report, Stage3FlagReport)
        assert isinstance(napc_report, Stage3FlagReport)
        self.assertEqual(len(napc_report.flagged_boxes), 1)
        self.assertEqual(napc_report.flagged_boxes[0].kind, "grand_total")
        napc_tb = reconcile_stage3(
            napc_geom,
            napc_schema,
            source_doc_id="napc",
            cell_patches={(1, 17, "closing_dr"): "10,79,888.32", (1, 17, "closing_cr"): "10,79,888.32"},
        )
        self.assertIsInstance(napc_tb, TrialBalance)
        assert isinstance(napc_tb, TrialBalance)
        self.assertEqual(sum((l.current_year_debit for l in napc_tb.lines), Decimal(0)), Decimal("1079888.32"))

        picard_geom = extract_document_geometry(FIXTURES / "backtest/picard_angst_pvt_ltd/trial_balance.pdf")
        picard_schema = map_column_schema(picard_geom, allow_ai=False)
        picard_report = reconcile_stage3(picard_geom, picard_schema, source_doc_id="picard")
        self.assertIsInstance(picard_report, Stage3FlagReport)
        assert isinstance(picard_report, Stage3FlagReport)
        self.assertEqual(len(picard_report.flagged_boxes), 3)
        self.assertEqual({b.row_index for b in picard_report.flagged_boxes}, {6, 8, 17})
        picard_tb = reconcile_stage3(
            picard_geom,
            picard_schema,
            source_doc_id="picard",
            cell_patches={
                (1, 6, "closing_signed"): "7000000.00 Cr",
                (1, 17, "closing_signed"): "106641.00 Cr",
            },
        )
        self.assertIsInstance(picard_tb, TrialBalance)
        assert isinstance(picard_tb, TrialBalance)
        self.assertEqual(len(picard_tb.lines), 13)
        self.assertEqual(sum((l.current_year_debit for l in picard_tb.lines), Decimal(0)), Decimal("9180813.00"))

        svt_geom = extract_document_geometry(FIXTURES / "backtest/svt_partnership/trial_balance.pdf")
        svt_schema = map_column_schema(svt_geom, allow_ai=False)
        svt_report = reconcile_stage3(svt_geom, svt_schema, source_doc_id="svt")
        self.assertIsInstance(svt_report, Stage3FlagReport)
        assert isinstance(svt_report, Stage3FlagReport)
        self.assertEqual(svt_report.flagged_boxes[0].kind, "grand_total")

    def test_continuation_page_header_bands_are_skipped_not_flagged(self):
        # Multi-page ERP exports repeat the column header band on every page. A continuation-page
        # header row whose cells are split header words (not exact signature tokens) must be
        # recognised and skipped instead of being projected as an unparseable data row.
        def _mk_cell(text: str, x0: float, x1: float, band: int) -> GeoCell:
            tok = GeoToken(text, x0, 60.0, x1, 72.0, 100.0, "digital")
            return GeoCell(text, x0, 60.0, x1, 72.0, 100.0, column_band=band, tokens=(tok,))

        header_row = GeoRow(
            2,
            0,
            (40.0, 60.0, 520.0, 72.0),
            (
                _mk_cell("Head Code", 40.0, 120.0, 0),
                _mk_cell("Head Name", 130.0, 260.0, 0),
                _mk_cell("Opening Balance", 330.0, 410.0, 1),
                _mk_cell("Closing Balance", 430.0, 520.0, 2),
            ),
            40.0,
        )
        schema = ColumnSchema(
            table_start=(1, 1),
            header_signature=(
                "Head Name",
                "Opening Balance Debit",
                "Opening Balance Credit",
                "Closing Balance Debit",
                "Closing Balance Credit",
            ),
            layout="closing_pair",
            schema_source="deterministic_fast_path",
            particulars=(40.0, 320.0),
            closing_dr=(330.0, 410.0),
            closing_cr=(430.0, 520.0),
        )
        columns = _schema_columns(schema)
        by_col, _ = _project_row(header_row, columns, 595.0, "digital")
        self.assertTrue(_is_repeated_header_row(header_row, by_col, schema))

        # A genuine continuation-page data row is still kept.
        data_row = GeoRow(
            2,
            1,
            (40.0, 80.0, 520.0, 92.0),
            (
                _mk_cell("Cash in Hand", 40.0, 200.0, 0),
                _mk_cell("1,000.00", 330.0, 410.0, 1),
                _mk_cell("0.00", 430.0, 520.0, 2),
            ),
            40.0,
        )
        by_col2, _ = _project_row(data_row, columns, 595.0, "digital")
        self.assertFalse(_is_repeated_header_row(data_row, by_col2, schema))

    def test_ocr_amount_repair_footer_wrapped_label_and_plain_total(self):
        # 1. Deterministic OCR repairs: misgrouped decimal commas, stray leading marks, and a
        #    garbled token printed before the real amount. Space-grouped Indian numbers stay whole.
        self.assertEqual(parse_stage3_amount("61,30,390,00 Dr", expected_side="dr"), (Decimal("6130390.00"), "dr"))
        self.assertEqual(parse_stage3_amount("2,11,000,00 Cr", expected_side="cr"), (Decimal("211000.00"), "cr"))
        self.assertEqual(parse_stage3_amount("—1,39,230.00 Dr", expected_side="dr"), (Decimal("139230.00"), "dr"))
        self.assertEqual(parse_stage3_amount("§,18,500.00 Cr", expected_side="cr"), (Decimal("18500.00"), "cr"))
        self.assertEqual(parse_stage3_amount("4.00 15,914.82 Dr", expected_side="dr"), (Decimal("15914.82"), "dr"))
        self.assertEqual(parse_stage3_amount("1 23 456"), (Decimal("123456"), None))
        for bad in ("10O.00", "1e5", "abc 123", "152.00 abc"):
            with self.subTest(bad=bad), self.assertRaises(AmountParseError):
                parse_stage3_amount(bad)

        def _mk_cell(text: str, x0: float, y0: float, x1: float, y1: float, band: int = 0) -> GeoCell:
            tok = GeoToken(text, x0, y0, x1, y1, 100.0, "digital")
            return GeoCell(text, x0, y0, x1, y1, 100.0, column_band=band, tokens=(tok,))

        def _page(rows: tuple[GeoRow, ...]) -> PageGeometry:
            return PageGeometry(1, 595.0, 842.0, "digital", None, (), rows)

        def _schema() -> ColumnSchema:
            return ColumnSchema(
                table_start=(1, 1),
                header_signature=("Particulars", "Debit", "Credit"),
                layout="closing_pair",
                schema_source="deterministic_fast_path",
                particulars=(40.0, 260.0),
                closing_dr=(320.0, 400.0),
                closing_cr=(430.0, 510.0),
                fy_start=date(2025, 4, 1),
                fy_end=date(2026, 3, 31),
            )

        header_row = GeoRow(
            1, 0, (40.0, 40.0, 510.0, 52.0),
            (
                _mk_cell("Particulars", 40.0, 40.0, 200.0, 52.0),
                _mk_cell("Debit", 320.0, 40.0, 400.0, 52.0, 1),
                _mk_cell("Credit", 430.0, 40.0, 510.0, 52.0, 2),
            ),
            40.0, font_role="bold",
        )

        # 2. A running footer containing "Page N of M" is furniture, not an unparseable closing cell.
        footer_page = _page((
            header_row,
            GeoRow(1, 1, (40.0, 70.0, 510.0, 82.0), (
                _mk_cell("Cash", 40.0, 70.0, 120.0, 82.0),
                _mk_cell("100.00", 330.0, 70.0, 400.0, 82.0, 1),
            ), 40.0),
            GeoRow(1, 2, (40.0, 90.0, 510.0, 102.0), (
                _mk_cell("Capital", 40.0, 90.0, 120.0, 102.0),
                _mk_cell("100.00", 430.0, 90.0, 510.0, 102.0, 2),
            ), 40.0),
            GeoRow(1, 3, (300.0, 110.0, 510.0, 122.0), (
                _mk_cell("General Ledger Trial balance Page 1 of 25", 300.0, 110.0, 510.0, 122.0),
            ), 300.0),
        ))
        footer_tb = reconcile_stage3(DocumentGeometry(pages=(footer_page,)), _schema(), source_doc_id="footer-page")
        self.assertIsInstance(footer_tb, TrialBalance)

        # 3. An amount row whose ledger label wraps onto the line below keeps that label.
        wrapped_page = _page((
            header_row,
            GeoRow(1, 1, (40.0, 70.0, 510.0, 82.0), (
                _mk_cell("Cash", 40.0, 70.0, 120.0, 82.0),
                _mk_cell("100.00", 330.0, 70.0, 400.0, 82.0, 1),
            ), 40.0),
            GeoRow(1, 2, (330.0, 90.0, 400.0, 102.0), (
                _mk_cell("50.00", 330.0, 90.0, 400.0, 102.0, 1),
            ), 40.0),
            GeoRow(1, 3, (40.0, 110.0, 220.0, 122.0), (
                _mk_cell("Wrapped Expense", 40.0, 110.0, 220.0, 122.0),
            ), 40.0),
            GeoRow(1, 4, (40.0, 130.0, 510.0, 142.0), (
                _mk_cell("Capital", 40.0, 130.0, 120.0, 142.0),
                _mk_cell("150.00", 430.0, 130.0, 510.0, 142.0, 2),
            ), 40.0),
        ))
        wrapped_tb = reconcile_stage3(DocumentGeometry(pages=(wrapped_page,)), _schema(), source_doc_id="wrapped-label")
        self.assertIsInstance(wrapped_tb, TrialBalance)
        assert isinstance(wrapped_tb, TrialBalance)
        self.assertEqual(
            [(line.account_name, line.current_year_debit, line.current_year_credit) for line in wrapped_tb.lines],
            [
                ("Cash", Decimal("100.00"), Decimal("0.00")),
                ("Wrapped Expense", Decimal("50.00"), Decimal("0.00")),
                ("Capital", Decimal("0.00"), Decimal("150.00")),
            ],
        )

        # 4. A plain "Total" row is diagnostic: balanced exact lines tie out even when the printed
        #    pair disagrees, while an explicit "Grand Total" mismatch still fails closed.
        plain_geom, plain_schema = _make_pair_geometry(
            [("Cash", "500.00", None, 40.0, "regular"), ("Capital", None, "500.00", 40.0, "regular")],
            grand_total=("Total", "600.00", "600.00"),
        )
        plain_tb = reconcile_stage3(plain_geom, plain_schema, source_doc_id="plain-total")
        self.assertIsInstance(plain_tb, TrialBalance)

        strict_geom, strict_schema = _make_pair_geometry(
            [("Cash", "500.00", None, 40.0, "regular"), ("Capital", None, "500.00", 40.0, "regular")],
            grand_total=("Grand Total", "600.00", "600.00"),
        )
        strict_rep = reconcile_stage3(strict_geom, strict_schema, source_doc_id="strict-total")
        self.assertIsInstance(strict_rep, Stage3FlagReport)
        assert isinstance(strict_rep, Stage3FlagReport)
        self.assertEqual(strict_rep.flagged_boxes[0].kind, "grand_total")

    def test_blocked_socket_zero_rupee_execution_and_strict_ai_isolation(self):
        # Verify AST isolation on src/ingest/stage3_reconcile.py
        src_path = Path(__file__).resolve().parents[1] / "src/ingest/stage3_reconcile.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        forbidden = {"ai", "cohere", "openai", "anthropic", "httpx", "requests", "urllib", "socket"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden)
            elif isinstance(node, ast.ImportFrom):
                mod = (node.module or "").lstrip(".")
                self.assertNotIn(mod.split(".")[0], forbidden)
                self.assertFalse(mod.startswith(("src.ai", "stage2", "stage4")))

        def blocked(*_args, **_kwargs):
            raise AssertionError("Stage 3 must never open network sockets or make HTTP calls")

        ledger = Path(self.temp.name) / "usage.jsonl"
        with (
            patch.dict(os.environ, {"AI_PROVIDER": "mock", "AI_USAGE_LEDGER": str(ledger)}),
            patch.object(urllib.request, "urlopen", side_effect=blocked),
            patch.object(socket, "create_connection", side_effect=blocked),
            patch.object(socket.socket, "connect", side_effect=blocked),
        ):
            for f_path, s_d, e_d in (
                (FIXTURES / "indian_trial_balance.xlsx", None, None),
                (FIXTURES / "multipage_trial_balance.pdf", date(2025, 4, 1), date(2026, 3, 31)),
                (FIXTURES / "backtest/raw/isai_ragam_multipage_tb.pdf", None, None),
                (FIXTURES / "backtest/napc_radiance_llp/trial_balance.pdf", None, None),
            ):
                geom = extract_document_geometry(f_path)
                schema = map_column_schema(geom, allow_ai=False)
                out = reconcile_stage3(
                    geom,
                    schema,
                    source_doc_id=f_path.name,
                    financial_year_start=s_d,
                    financial_year_end=e_d,
                )
                self.assertIsInstance(out, (TrialBalance, Stage3FlagReport))
            self.assertFalse(ledger.exists())


if __name__ == "__main__":
    unittest.main()
