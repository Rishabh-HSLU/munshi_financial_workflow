"""Offline tests for Stage 2 schema & header mapping (fast-path, metadata rejection, Command A fallback & cache)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from io import BytesIO
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.request

from openpyxl import Workbook
import pymupdf
from zipfile import ZipFile

from src.ai.gateway import _call_provider, resolve_model_name
from src.engine.trial_balance import TrialBalance
from src.ingest.excel_trial_balance import _canonical_number_text, _workbook_rows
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
from src.ingest.stage2_schema import (
    MAX_FALLBACK_ROWS,
    STAGE2_AI_FEATURE,
    ColumnSchema,
    MetadataSheetError,
    SchemaMappingError,
    build_top_rows_payload,
    compute_top_rows_hash,
    infer_schema_from_file,
    map_column_schema,
)
from src.ingest.stage3_reconcile import reconcile_stage3


FIXTURES = Path(__file__).parent / "fixtures"


def _excel_bytes(rows: list[list[object]], sheet_title: str = "Sheet1") -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = sheet_title
    for row in rows:
        ws.append(row)
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _write_minimal_xlsx(path: Path, sheet_data_xml: str) -> None:
    """Write a minimal .xlsx archive so raw numeric cell XML (e.g. 1.31E7) can be tested."""
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )
    sheet1_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f'<sheetData>{sheet_data_xml}</sheetData>'
        '</worksheet>'
    )
    with ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet1_xml)


def _make_hindi_tb_geometry(*, row_count: int = 28) -> DocumentGeometry:
    tokens: list[GeoToken] = []
    rows: list[GeoRow] = []
    headers = [
        ("ब्यौरे", 50.0, 110.0, 0),
        ("नामे", 340.0, 390.0, 1),
        ("जमा", 450.0, 500.0, 2),
    ]
    r0_cells = tuple(
        GeoCell(txt, x0, 60.0, x1, 74.0, 100.0, column_band=b, tokens=(GeoToken(txt, x0, 60.0, x1, 74.0, 100.0, "digital"),))
        for txt, x0, x1, b in headers
    )
    rows.append(GeoRow(1, 0, (50.0, 60.0, 500.0, 74.0), r0_cells, 50.0))

    for i in range(1, row_count):
        y0 = 80.0 + i * 18.0
        y1 = y0 + 12.0
        label = f"खाता {i}"
        c0 = GeoCell(label, 50.0, y0, 130.0, y1, 100.0, column_band=0)
        if i % 2 == 1:
            amt = GeoCell("1,000.00", 335.0, y0, 390.0, y1, 100.0, column_band=1)
        else:
            amt = GeoCell("1,000.00", 445.0, y0, 500.0, y1, 100.0, column_band=2)
        rows.append(GeoRow(1, i, (50.0, y0, amt.x1, y1), (c0, amt), 50.0))

    bands = (
        ColumnBand(0, 50.0, 130.0, 130.0, row_count, is_numeric=False),
        ColumnBand(1, 335.0, 390.0, 390.0, row_count // 2 + 1, is_numeric=True),
        ColumnBand(2, 445.0, 500.0, 500.0, row_count // 2 + 1, is_numeric=True),
    )
    page = PageGeometry(1, 595.0, 842.0, "digital", None, tuple(tokens), tuple(rows), column_bands=bands)
    return DocumentGeometry(pages=(page,), source_path="hindi_tb.pdf", file_format="pdf")


def _make_custom_header_tb_geometry() -> DocumentGeometry:
    rows: list[GeoRow] = [
        GeoRow(
            1,
            0,
            (45.0, 60.0, 510.0, 74.0),
            (
                GeoCell("Head Title", 45.0, 60.0, 120.0, 74.0, 100.0, column_band=0),
                GeoCell("Bucket One", 320.0, 60.0, 395.0, 74.0, 100.0, column_band=1),
                GeoCell("Bucket Two", 435.0, 60.0, 510.0, 74.0, 100.0, column_band=2),
            ),
            45.0,
        ),
        GeoRow(
            1,
            1,
            (45.0, 90.0, 395.0, 104.0),
            (
                GeoCell("Cash Reserve", 45.0, 90.0, 140.0, 104.0, 100.0, column_band=0),
                GeoCell("2,50,000.00", 330.0, 90.0, 395.0, 104.0, 100.0, column_band=1),
            ),
            45.0,
        ),
        GeoRow(
            1,
            2,
            (45.0, 112.0, 510.0, 126.0),
            (
                GeoCell("Owners Equity", 45.0, 112.0, 145.0, 126.0, 100.0, column_band=0),
                GeoCell("2,50,000.00", 445.0, 112.0, 510.0, 126.0, 100.0, column_band=2),
            ),
            45.0,
        ),
    ]
    bands = (
        ColumnBand(0, 45.0, 145.0, 145.0, 3, is_numeric=False),
        ColumnBand(1, 320.0, 395.0, 395.0, 2, is_numeric=True),
        ColumnBand(2, 435.0, 510.0, 510.0, 2, is_numeric=True),
    )
    page = PageGeometry(1, 595.0, 842.0, "digital", None, (), tuple(rows), column_bands=bands)
    return DocumentGeometry(pages=(page,), source_path="custom_headers.pdf", file_format="pdf")


class Stage2SchemaTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.ledger = Path(self.temp.name) / "usage.jsonl"
        self.env = patch.dict(
            os.environ,
            {
                "AI_PROVIDER": "mock",
                "AI_USAGE_LEDGER": str(self.ledger),
                "USD_TO_INR_RATE": "85.00",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_fast_path_standard_2_4_6_column_excel_and_pdf_layouts(self):
        with patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("Fast-path must not call AI")):
            # 3-column Excel (Particulars | Debit | Credit)
            _, xlsx_schema = infer_schema_from_file(FIXTURES / "indian_trial_balance.xlsx")
            self.assertEqual(xlsx_schema.schema_source, "deterministic_fast_path")
            self.assertEqual(xlsx_schema.layout, "closing_pair")
            self.assertEqual(xlsx_schema.closing_layout, "closing_pair")
            self.assertEqual(xlsx_schema.table_start, (1, 4))
            self.assertEqual(xlsx_schema.particulars, (0.0, 1.0))
            self.assertEqual(xlsx_schema.closing_dr, (1.0, 2.0))
            self.assertEqual(xlsx_schema.closing_cr, (2.0, 3.0))
            self.assertEqual(xlsx_schema.fy_start, date(2025, 4, 1))
            self.assertEqual(xlsx_schema.fy_end, date(2026, 3, 31))
            self.assertEqual(xlsx_schema.entity_name, "Example Manufacturing Pvt Ltd")

            # Legacy .xls
            _, xls_schema = infer_schema_from_file(FIXTURES / "legacy_trial_balance.xls")
            self.assertEqual(xls_schema.layout, "closing_pair")
            self.assertEqual(xls_schema.table_start, (1, 3))

            # 4-column Excel (Particulars | Opening | Tx Dr | Tx Cr | Closing)
            _, four_xlsx = infer_schema_from_file(FIXTURES / "closing_balance_trial_balance.xlsx")
            self.assertEqual(four_xlsx.layout, "signed_closing")
            self.assertEqual(four_xlsx.opening_signed, (1.0, 2.0))
            self.assertEqual(four_xlsx.tx_dr, (2.0, 3.0))
            self.assertEqual(four_xlsx.tx_cr, (3.0, 4.0))
            self.assertEqual(four_xlsx.closing_signed, (4.0, 5.0))

            # Adjusted derived Excel (Unadjusted Dr/Cr + Adjustment Dr/Cr + Adjusted Dr/Cr)
            _, adj_schema = infer_schema_from_file(
                FIXTURES / "backtest/proprietorship_03_sharma_xlsx/trial-balance-format-excel.xlsx"
            )
            self.assertEqual(adj_schema.layout, "adjusted_derived")
            self.assertIsNotNone(adj_schema.unadjusted_dr)
            self.assertIsNotNone(adj_schema.adjustment_cr)
            self.assertIsNotNone(adj_schema.closing_dr)
            self.assertIsNotNone(adj_schema.closing_cr)

            # 2-column single_amount Excel (Particulars | Amount)
            two_col_path = Path(self.temp.name) / "two_col.xlsx"
            two_col_path.write_bytes(
                _excel_bytes([
                    ["Alpha Traders"],
                    ["Particulars", "Amount"],
                    ["Cash", "500.00"],
                    ["Capital", "-500.00"],
                ])
            )
            _, two_schema = infer_schema_from_file(two_col_path)
            self.assertEqual(two_schema.layout, "single_amount")
            self.assertEqual(two_schema.closing_signed, (1.0, 2.0))

            # 6-column multi-row header PDF (Account | Opening Dr/Cr | Transactions Dr/Cr | Closing Dr/Cr)
            _, six_pdf = infer_schema_from_file(FIXTURES / "multipage_trial_balance.pdf")
            self.assertEqual(six_pdf.layout, "closing_pair")
            self.assertEqual(six_pdf.table_start, (1, 4))
            self.assertEqual(
                set(six_pdf.columns.keys()),
                {"particulars", "opening_dr", "opening_cr", "tx_dr", "tx_cr", "closing_dr", "closing_cr"},
            )
            self.assertLess(six_pdf.closing_dr[1], six_pdf.closing_cr[0] + 1e-6)
            self.assertEqual(six_pdf.entity_name, "Example Trading Co.")

            # 4-column spaced-letter PDF (P a r t i c u l a r s | Opening | Transactions | Closing)
            _, isai_pdf = infer_schema_from_file(FIXTURES / "backtest/raw/isai_ragam_multipage_tb.pdf")
            self.assertEqual(isai_pdf.layout, "signed_closing")
            self.assertEqual(isai_pdf.table_start, (1, 5))
            self.assertEqual(
                set(isai_pdf.columns.keys()),
                {"particulars", "opening_signed", "tx_dr", "tx_cr", "closing_signed"},
            )
            self.assertEqual(isai_pdf.fy_start, date(2024, 4, 1))
            self.assertEqual(isai_pdf.fy_end, date(2025, 3, 31))

            # Sl No + Account Code + Account Name digital PDF
            with pymupdf.open(FIXTURES / "backtest/trial_balance_ndmc_2019_20/Trial balance 2019-2020.pdf") as doc:
                p = doc[0]
                spans, _, _ = _collect_digital_spans(p)
                pg = _build_pdf_page_geometry(
                    _tokens_from_digital_spans(spans),
                    page_number=1,
                    width=float(p.rect.width),
                    height=float(p.rect.height),
                    source_kind="digital",
                    dpi=None,
                )
            ndmc = map_column_schema(DocumentGeometry(pages=(pg,)))
            self.assertEqual(ndmc.layout, "closing_pair")
            self.assertEqual(ndmc.table_start, (1, 2))
            self.assertGreater(ndmc.particulars[0], 210.0)
            self.assertLessEqual(ndmc.particulars[1], ndmc.closing_dr[0])

        self.assertFalse(self.ledger.exists())

    def test_fast_path_tally_and_t_account_layouts(self):
        with patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("Fast-path must not call AI")):
            # Scanned Tally Closing Balance split into Dr/Cr numeric bands
            _, napc = infer_schema_from_file(FIXTURES / "backtest/napc_radiance_llp/trial_balance.pdf")
            self.assertEqual(napc.layout, "closing_pair")
            self.assertFalse(napc.is_t_account)
            self.assertEqual(napc.table_start, (1, 9))
            self.assertEqual(napc.fy_start, date(2021, 4, 1))
            self.assertEqual(napc.fy_end, date(2022, 3, 31))

            # Scanned Tally signed Closing Balance with clipped Opening/Tx headers
            _, picard = infer_schema_from_file(FIXTURES / "backtest/picard_angst_pvt_ltd/trial_balance.pdf")
            self.assertEqual(picard.layout, "signed_closing")
            self.assertEqual(picard.table_start, (1, 6))
            self.assertIsNotNone(picard.closing_signed)

            # Synthetic T-account Excel (Particulars | Debit | Particulars | Credit)
            t_xlsx = Path(self.temp.name) / "t_account.xlsx"
            t_xlsx.write_bytes(
                _excel_bytes([
                    ["T-Shape Trading Co."],
                    ["Particulars", "Debit", "Particulars", "Credit"],
                    ["Cash", "1,200", "Capital", "1,000"],
                    ["Furniture", "800", "Sales", "1,000"],
                ])
            )
            _, t_xlsx_schema = infer_schema_from_file(t_xlsx)
            self.assertTrue(t_xlsx_schema.is_t_account)
            self.assertEqual(t_xlsx_schema.layout, "closing_pair")
            self.assertEqual(t_xlsx_schema.particulars, (0.0, 1.0))
            self.assertEqual(t_xlsx_schema.closing_dr, (1.0, 2.0))
            self.assertEqual(t_xlsx_schema.credit_particulars, (2.0, 3.0))
            self.assertEqual(t_xlsx_schema.closing_cr, (3.0, 4.0))

            # Synthetic 2-row T-account PDF
            t_pdf = Path(self.temp.name) / "t_account.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=595, height=842)
                page.insert_text((45, 70), "Particulars", fontsize=10, fontname="hebo")
                page.insert_text((210, 70), "Amount (Rs.)", fontsize=10, fontname="hebo")
                page.insert_text((310, 70), "Particulars", fontsize=10, fontname="hebo")
                page.insert_text((475, 70), "Amount (Rs.)", fontsize=10, fontname="hebo")
                page.insert_text((45, 100), "Cash in Hand", fontsize=10, fontname="helv")
                page.insert_text((215, 100), "5,000.00", fontsize=10, fontname="helv")
                page.insert_text((310, 100), "Capital Account", fontsize=10, fontname="helv")
                page.insert_text((480, 100), "5,000.00", fontsize=10, fontname="helv")
                doc.save(t_pdf)
            _, t_pdf_schema = infer_schema_from_file(t_pdf)
            self.assertTrue(t_pdf_schema.is_t_account)
            self.assertEqual(t_pdf_schema.layout, "closing_pair")
            self.assertLess(t_pdf_schema.particulars[1], t_pdf_schema.closing_dr[0] + 1e-6)
            self.assertLess(t_pdf_schema.closing_dr[1], t_pdf_schema.credit_particulars[0] + 1e-6)
            self.assertLess(t_pdf_schema.credit_particulars[1], t_pdf_schema.closing_cr[0] + 1e-6)

            # Real digital PDF T-account page (with glued currency + Particulars token)
            with pymupdf.open(FIXTURES / "backtest/company_01_icai_haria/74715bos60485-inter-p1-cp11-u1.pdf") as doc:
                p = doc[28]
                spans, _, _ = _collect_digital_spans(p)
                pg = _build_pdf_page_geometry(
                    _tokens_from_digital_spans(spans),
                    page_number=29,
                    width=float(p.rect.width),
                    height=float(p.rect.height),
                    source_kind="digital",
                    dpi=None,
                )
            haria_t = map_column_schema(DocumentGeometry(pages=(pg,)))
            self.assertTrue(haria_t.is_t_account)
            self.assertEqual(haria_t.layout, "closing_pair")
            self.assertEqual(haria_t.table_start, (29, 12))

        self.assertFalse(self.ledger.exists())

    def test_fast_path_real_erp_headers_and_implicit_particulars(self):
        with patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("Fast-path must not call AI")):
            # Real Kerala LSG ERP header: "Head Name" (not "Account Name"), "Actuals"/"Net Balance".
            head_pdf = Path(self.temp.name) / "head_name.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=595, height=842)
                page.insert_text((40, 80), "Head Code", fontsize=9, fontname="hebo")
                page.insert_text((150, 80), "Head Name", fontsize=9, fontname="hebo")
                page.insert_text((250, 80), "Opening Balance", fontsize=9, fontname="hebo")
                page.insert_text((360, 80), "Actuals", fontsize=9, fontname="hebo")
                page.insert_text((470, 80), "Net Balance", fontsize=9, fontname="hebo")
                for x, label in ((250, "Debit"), (300, "Credit"), (360, "Debit"), (410, "Credit"), (470, "Debit"), (520, "Credit")):
                    page.insert_text((x, 95), label, fontsize=9, fontname="hebo")
                page.insert_text((40, 115), "1100101", fontsize=9, fontname="helv")
                page.insert_text((150, 115), "Property Tax", fontsize=9, fontname="helv")
                for x, val in ((250, "0.00"), (300, "0.00"), (360, "0.00"), (410, "32887630.00"), (470, "0.00"), (520, "32887630.00")):
                    page.insert_text((x, 115), val, fontsize=9, fontname="helv")
                doc.save(head_pdf)
            _, head_schema = infer_schema_from_file(head_pdf)
            self.assertEqual(head_schema.layout, "closing_pair")
            self.assertEqual(
                set(head_schema.columns.keys()),
                {"particulars", "opening_dr", "opening_cr", "tx_dr", "tx_cr", "closing_dr", "closing_cr"},
            )
            self.assertGreater(head_schema.particulars[0], 100.0)

            # Tally export with a blank ledger-name header: synthesize the Particulars column.
            implicit_pdf = Path(self.temp.name) / "implicit.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=595, height=842)
                page.insert_text((300, 80), "Opening", fontsize=9, fontname="hebo")
                page.insert_text((360, 80), "Transactions", fontsize=9, fontname="hebo")
                page.insert_text((460, 80), "Closing", fontsize=9, fontname="hebo")
                page.insert_text((300, 95), "Balance", fontsize=9, fontname="hebo")
                page.insert_text((360, 95), "Debit", fontsize=9, fontname="hebo")
                page.insert_text((400, 95), "Credit", fontsize=9, fontname="hebo")
                page.insert_text((460, 95), "Balance", fontsize=9, fontname="hebo")
                page.insert_text((40, 115), "Capital Fund", fontsize=9, fontname="helv")
                page.insert_text((300, 115), "3,71,366.00 Cr", fontsize=9, fontname="helv")
                page.insert_text((460, 115), "3,71,366.00 Cr", fontsize=9, fontname="helv")
                page.insert_text((40, 130), "Sundry Creditors", fontsize=9, fontname="helv")
                page.insert_text((360, 130), "6,31,365.00", fontsize=9, fontname="helv")
                page.insert_text((400, 130), "5,49,625.00", fontsize=9, fontname="helv")
                page.insert_text((460, 130), "81,740.00 Dr", fontsize=9, fontname="helv")
                doc.save(implicit_pdf)
            _, implicit_schema = infer_schema_from_file(implicit_pdf)
            self.assertEqual(implicit_schema.layout, "signed_closing")
            self.assertEqual(
                set(implicit_schema.columns.keys()),
                {"particulars", "opening_signed", "tx_dr", "tx_cr", "closing_signed"},
            )
            self.assertLess(implicit_schema.particulars[0], implicit_schema.opening_signed[0])

        self.assertFalse(self.ledger.exists())

    def test_header_subrows_absorbed_and_continuation_table_start(self):
        with patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("Fast-path must not call AI")):
            # 1. Sub-header rows ("Code", then a Dr/Cr band) are absorbed into the header band so the
            #    first data row starts after them and the Dr/Cr labels are never projected as data.
            subheader_pdf = Path(self.temp.name) / "subheaders.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=595, height=842)
                page.insert_text((45, 60), "Synthetic Municipality", fontsize=11, fontname="hebo")
                page.insert_text((45, 80), "Trial Balance", fontsize=11, fontname="hebo")
                page.insert_text((45, 100), "Particulars", fontsize=10, fontname="hebo")
                page.insert_text((250, 100), "Debit(₹)", fontsize=10, fontname="hebo")
                page.insert_text((380, 100), "Credit(₹)", fontsize=10, fontname="hebo")
                page.insert_text((45, 114), "Code", fontsize=10, fontname="hebo")
                page.insert_text((250, 128), "Debit(₹)", fontsize=10, fontname="hebo")
                page.insert_text((380, 128), "Credit(₹)", fontsize=10, fontname="hebo")
                page.insert_text((45, 146), "Cash", fontsize=10, fontname="helv")
                page.insert_text((255, 146), "100.00", fontsize=10, fontname="helv")
                page.insert_text((385, 146), "0.00", fontsize=10, fontname="helv")
                page.insert_text((45, 162), "Capital", fontsize=10, fontname="helv")
                page.insert_text((255, 162), "0.00", fontsize=10, fontname="helv")
                page.insert_text((385, 162), "100.00", fontsize=10, fontname="helv")
                doc.save(subheader_pdf)
            subheader_geom = extract_document_geometry(subheader_pdf)
            subheader_schema = map_column_schema(subheader_geom, allow_ai=False)
            self.assertEqual(subheader_schema.table_start, (1, 5))
            self.assertEqual(subheader_schema.layout, "closing_pair")
            subheader_tb = reconcile_stage3(
                subheader_geom,
                subheader_schema,
                source_doc_id="subheaders",
                financial_year_start=date(2025, 4, 1),
                financial_year_end=date(2026, 3, 31),
            )
            self.assertIsInstance(subheader_tb, TrialBalance)
            assert isinstance(subheader_tb, TrialBalance)
            self.assertEqual(
                [(line.account_name, line.current_year_debit, line.current_year_credit) for line in subheader_tb.lines],
                [("Cash", Decimal("100.00"), Decimal("0.00")), ("Capital", Decimal("0.00"), Decimal("100.00"))],
            )

            # 2. A later-page schema whose table opens with "Brought Forward" and whose previous page
            #    closes with "Carried Over" extends table_start back to that page's first data row.
            def _cell(txt: str, x0: float, y0: float, x1: float, y1: float, band: int = 0) -> GeoCell:
                tok = GeoToken(txt, x0, y0, x1, y1, 100.0, "digital")
                return GeoCell(txt, x0, y0, x1, y1, 100.0, column_band=band, tokens=(tok,))

            page1_rows = (
                GeoRow(1, 0, (40.0, 50.0, 510.0, 64.0), (_cell("Synthetic Corp", 40.0, 50.0, 200.0, 64.0),), 40.0),
                GeoRow(1, 1, (40.0, 70.0, 400.0, 84.0), (_cell("Ledger A", 40.0, 70.0, 160.0, 84.0), _cell("100.00", 340.0, 70.0, 400.0, 84.0, 1)), 40.0),
                GeoRow(
                    1, 2, (40.0, 90.0, 510.0, 104.0),
                    (_cell("Ledger B", 40.0, 90.0, 160.0, 104.0), _cell("0.00", 340.0, 90.0, 400.0, 104.0, 1), _cell("100.00", 450.0, 90.0, 510.0, 104.0, 2)),
                    40.0,
                ),
                GeoRow(1, 3, (40.0, 110.0, 200.0, 124.0), (_cell("Carried Over", 40.0, 110.0, 160.0, 124.0),), 40.0),
            )
            page2_rows = (
                GeoRow(2, 0, (40.0, 50.0, 510.0, 64.0), (_cell("Synthetic Corp", 40.0, 50.0, 200.0, 64.0),), 40.0),
                GeoRow(
                    2, 1, (40.0, 70.0, 510.0, 84.0),
                    (_cell("Particulars", 40.0, 70.0, 140.0, 84.0), _cell("Debit", 340.0, 70.0, 400.0, 84.0, 1), _cell("Credit", 450.0, 70.0, 510.0, 84.0, 2)),
                    40.0,
                ),
                GeoRow(
                    2, 2, (40.0, 90.0, 510.0, 104.0),
                    (_cell("Brought Forward", 40.0, 90.0, 180.0, 104.0), _cell("100.00", 340.0, 90.0, 400.0, 104.0, 1), _cell("0.00", 450.0, 90.0, 510.0, 104.0, 2)),
                    40.0,
                ),
                GeoRow(
                    2, 3, (40.0, 110.0, 510.0, 124.0),
                    (_cell("Ledger C", 40.0, 110.0, 160.0, 124.0), _cell("0.00", 340.0, 110.0, 400.0, 124.0, 1), _cell("100.00", 450.0, 110.0, 510.0, 124.0, 2)),
                    40.0,
                ),
            )
            bands = (
                ColumnBand(0, 40.0, 240.0, 240.0, 4, is_numeric=False),
                ColumnBand(1, 330.0, 410.0, 410.0, 4, is_numeric=True),
                ColumnBand(2, 440.0, 520.0, 520.0, 4, is_numeric=True),
            )
            page1 = PageGeometry(1, 595.0, 842.0, "digital", None, (), page1_rows, column_bands=bands)
            page2 = PageGeometry(2, 595.0, 842.0, "digital", None, (), page2_rows, column_bands=bands)
            continuation_geom = DocumentGeometry(pages=(page1, page2), source_path="continuation.pdf", file_format="pdf")
            continuation_schema = map_column_schema(continuation_geom, allow_ai=False)
            self.assertEqual(continuation_schema.table_start, (1, 1))

        self.assertFalse(self.ledger.exists())

    def test_fast_path_comparative_aux_and_signed_amount_headers(self):
        with patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("Fast-path must not call AI")):
            # CY/PY comparative workbook with Schedule III head, derived net and status columns.
            cy_py_path = Path(self.temp.name) / "cy_py_tb.xlsx"
            cy_py_path.write_bytes(
                _excel_bytes([
                    ["Trial balance"],
                    [
                        "Ledger", "Schedule III head", "CY Debit", "CY Credit",
                        "PY Debit", "PY Credit", "CY net (Dr - Cr)", "PY net (Dr - Cr)", "Mapped?",
                    ],
                    ["Equity share capital", "Share capital", None, "5000000", None, "5000000", "-5000000", "-5000000", "Yes"],
                    ["Plant and machinery", "Property, plant and equipment", "3000000", None, "2800000", None, "3000000", "2800000", "Yes"],
                    ["Term loan", "Long-term borrowings", None, "2000000", None, "2200000", "-2000000", "-2200000", "Yes"],
                    ["Cash", "Cash and cash equivalents", "4000000", None, "3000000", None, "4000000", "3000000", "Yes"],
                ])
            )
            _, cy_py = infer_schema_from_file(cy_py_path)
            self.assertEqual(cy_py.schema_source, "deterministic_fast_path")
            self.assertEqual(cy_py.layout, "closing_pair")
            self.assertEqual(cy_py.closing_dr, (2.0, 3.0))
            self.assertEqual(cy_py.closing_cr, (3.0, 4.0))
            self.assertEqual(set(cy_py.columns.keys()), {"particulars", "closing_dr", "closing_cr"})

            # Single signed amount column annotated "Dr + / Cr -" with auxiliary text columns.
            signed_path = Path(self.temp.name) / "signed_amount_tb.xlsx"
            signed_path.write_bytes(
                _excel_bytes([
                    ["Ledger", "Group in books", "Shown under", "Amount ₹ (Dr + / Cr -)"],
                    ["Capital - Partner A", "Capital Account", "Capital account", "-500000"],
                    ["Plant and Machinery", "Fixed Assets", "Fixed assets (net of depreciation)", "600000"],
                    ["Sales", "Sales Accounts", "Revenue from operations", "-3000000"],
                    ["Purchases", "Purchase Accounts", "Purchases", "2900000"],
                ])
            )
            _, signed = infer_schema_from_file(signed_path)
            self.assertEqual(signed.schema_source, "deterministic_fast_path")
            self.assertEqual(signed.layout, "signed_closing")
            self.assertEqual(signed.closing_signed, (3.0, 4.0))
            self.assertEqual(set(signed.columns.keys()), {"particulars", "closing_signed"})

        self.assertFalse(self.ledger.exists())

    def test_excel_scientific_notation_numbers_are_canonicalized(self):
        path = Path(self.temp.name) / "scientific_notation.xlsx"
        _write_minimal_xlsx(
            path,
            (
                '<row r="1">'
                '<c r="A1" t="inlineStr"><is><t>Ledger</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>Debit</t></is></c>'
                '<c r="C1" t="inlineStr"><is><t>Credit</t></is></c>'
                '</row>'
                '<row r="2"><c r="A2" t="inlineStr"><is><t>Capital</t></is></c>'
                '<c r="C2"><v>1.31E7</v></c></row>'
                '<row r="3"><c r="A3" t="inlineStr"><is><t>Purchases</t></is></c>'
                '<c r="B3"><v>3.772792646E7</v></c></row>'
                '<row r="4"><c r="A4" t="inlineStr"><is><t>Sales</t></is></c>'
                '<c r="C4"><v>2.462792646E7</v></c></row>'
            ),
        )
        # Native spreadsheet numbers are exact Decimals and must never reach Stage 2/3 as
        # scientific-notation text, which is rejected as OCR noise.
        rows = _workbook_rows(path)
        self.assertEqual(rows[1][2], "13100000")
        self.assertEqual(rows[2][1], "37727926.46")
        self.assertEqual(rows[3][2], "24627926.46")

        with patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("Fast-path must not call AI")):
            _, schema = infer_schema_from_file(path)
        self.assertEqual(schema.schema_source, "deterministic_fast_path")
        self.assertEqual(schema.layout, "closing_pair")
        self.assertEqual(schema.closing_dr, (1.0, 2.0))
        self.assertEqual(schema.closing_cr, (2.0, 3.0))
        self.assertFalse(self.ledger.exists())

    def test_native_excel_numbers_are_canonicalized_to_shortest_round_trip(self):
        # IEEE-754 artifact tails collapse to the shortest decimal that round-trips.
        self.assertEqual(_canonical_number_text("2125380767.2599999999"), "2125380767.26")
        self.assertEqual(_canonical_number_text("16967042.059999999"), "16967042.06")
        self.assertEqual(_canonical_number_text("1739412331.3699999"), "1739412331.37")
        # Scientific notation and integral scaling still render as plain decimals.
        self.assertEqual(_canonical_number_text("1.31E7"), "13100000")
        self.assertEqual(_canonical_number_text("450000.0"), "450000")
        # Values already at shortest precision and non-numbers are left untouched.
        self.assertEqual(_canonical_number_text("0.30000000000000004"), "0.3")
        self.assertEqual(_canonical_number_text("not-a-number"), "not-a-number")

        path = Path(self.temp.name) / "float_artifacts.xlsx"
        _write_minimal_xlsx(
            path,
            (
                '<row r="1">'
                '<c r="A1" t="inlineStr"><is><t>Ledger</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>Debit</t></is></c>'
                '<c r="C1" t="inlineStr"><is><t>Credit</t></is></c>'
                '</row>'
                '<row r="2"><c r="A2" t="inlineStr"><is><t>Water Supply</t></is></c>'
                '<c r="B2"><v>2125380767.2599999999</v></c></row>'
                '<row r="3"><c r="A3" t="inlineStr"><is><t>Capital</t></is></c>'
                '<c r="C3"><v>2125380767.2600000299</v></c></row>'
            ),
        )
        rows = _workbook_rows(path)
        self.assertEqual(rows[1][1], "2125380767.26")
        self.assertEqual(rows[2][2], "2125380767.26")

    def test_excel_float_artifact_tails_tie_out_exactly_through_stage3(self):
        path = Path(self.temp.name) / "float_artifact_tie_out.xlsx"
        _write_minimal_xlsx(
            path,
            (
                '<row r="1">'
                '<c r="A1" t="inlineStr"><is><t>Ledger</t></is></c>'
                '<c r="B1" t="inlineStr"><is><t>Debit</t></is></c>'
                '<c r="C1" t="inlineStr"><is><t>Credit</t></is></c>'
                '</row>'
                '<row r="2"><c r="A2" t="inlineStr"><is><t>Water Supply</t></is></c>'
                '<c r="B2"><v>2125380767.2599999999</v></c></row>'
                '<row r="3"><c r="A3" t="inlineStr"><is><t>Capital</t></is></c>'
                '<c r="C3"><v>2125380767.2600000299</v></c></row>'
                '<row r="4"><c r="A4" t="inlineStr"><is><t>Grand Total</t></is></c>'
                '<c r="B4"><v>2125380767.26</v></c>'
                '<c r="C4"><v>2125380767.26</v></c></row>'
            ),
        )
        geometry = extract_document_geometry(path)
        schema = map_column_schema(geometry, allow_ai=False)
        self.assertEqual(schema.schema_source, "deterministic_fast_path")
        result = reconcile_stage3(
            geometry,
            schema,
            source_doc_id="float-artifact",
            financial_year_start=date(2025, 4, 1),
            financial_year_end=date(2026, 3, 31),
        )
        self.assertIsInstance(result, TrialBalance)
        self.assertEqual(
            sum((line.current_year_debit for line in result.lines), Decimal(0)),
            Decimal("2125380767.26"),
        )
        self.assertEqual(
            sum((line.current_year_credit for line in result.lines), Decimal(0)),
            Decimal("2125380767.26"),
        )
        self.assertFalse(self.ledger.exists())

    def test_metadata_sheets_and_empty_documents_reject_at_zero_cost(self):
        cases = [
            (
                "kv_metadata.xlsx",
                [
                    ["Field", "Original source and review evidence"],
                    ["Entity", "Example Corp"],
                    ["Financial Year", "2025-26"],
                    ["Local input", "tb.pdf"],
                    ["Net profit", "50,000"],
                ],
            ),
            (
                "review_pack.xlsx",
                [
                    ["Case", "Entity", "Language", "Source URL", "Total assets (INR)"],
                    ["case_1", "Alpha Ltd", "en", "https://example.invalid/a.pdf", "100000"],
                    ["case_2", "Beta Ltd", "hi", "https://example.invalid/b.pdf", "200000"],
                ],
            ),
            (
                "instructions.xlsx",
                [
                    ["Instructions for preparing your Trial Balance"],
                    ["Yellow cells: enter figures. Blue cells: formulas."],
                    ["Do not edit locked headings."],
                ],
            ),
            (
                "blank_template.xlsx",
                [
                    ["Trial Balance Template"],
                    ["Particulars", "Debit", "Credit"],
                    ["", "", ""],
                ],
            ),
            (
                "sheet_index.xlsx",
                [
                    ["Sheet Name", "Purpose", "Owner", "Status"],
                    ["Tab 1", "Summary notes", "CA", "Draft"],
                    ["Tab 2", "Workings", "Staff", "Pending"],
                ],
            ),
        ]
        with patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("Metadata rejection must not call AI")):
            for filename, rows in cases:
                with self.subTest(filename=filename):
                    path = Path(self.temp.name) / filename
                    path.write_bytes(_excel_bytes(rows))
                    with self.assertRaises(MetadataSheetError):
                        infer_schema_from_file(path)

            with self.assertRaises(MetadataSheetError):
                infer_schema_from_file(FIXTURES / "blank_text_trial_balance.pdf")

        self.assertFalse(self.ledger.exists())

    def test_hindi_and_custom_headers_use_top20_gateway_fallback_and_offline_cache(self):
        hindi_28 = _make_hindi_tb_geometry(row_count=28)
        hindi_30 = _make_hindi_tb_geometry(row_count=30)
        self.assertEqual(len(build_top_rows_payload(hindi_28)["rows"]), MAX_FALLBACK_ROWS)
        # Rows beyond the top-20 window must not alter the cache key.
        self.assertEqual(compute_top_rows_hash(hindi_28), compute_top_rows_hash(hindi_30))

        # Multi-page fallback selects the first table page (not a longer continuation page or prose cover).
        p1_short = PageGeometry(
            1, 595.0, 842.0, "digital", None, (), hindi_28.pages[0].rows[:6], column_bands=hindi_28.pages[0].column_bands
        )
        p2_long = PageGeometry(
            2, 595.0, 842.0, "digital", None, (), hindi_28.pages[0].rows[1:20], column_bands=hindi_28.pages[0].column_bands
        )
        self.assertEqual(build_top_rows_payload(DocumentGeometry(pages=(p1_short, p2_long)))["page_number"], 1)
        p1_cover = PageGeometry(
            1, 595.0, 842.0, "digital", None, (), (GeoRow(1, 0, (50.0, 50.0, 200.0, 65.0), (GeoCell("Cover Page", 50.0, 50.0, 200.0, 65.0, 100.0),), 50.0),)
        )
        self.assertEqual(build_top_rows_payload(DocumentGeometry(pages=(p1_cover, p2_long)))["page_number"], 2)

        # Verify gateway resolves stage2_schema to the active Command A text model ID without hardcoding unverified IDs.
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_model_name(STAGE2_AI_FEATURE, mock=False), "command-a-plus-05-2026")
        with patch.dict(os.environ, {"AI_MODEL_F6": "command-a-plus-05-2026"}, clear=True):
            self.assertEqual(resolve_model_name(STAGE2_AI_FEATURE, mock=False), "command-a-plus-05-2026")

        llm_payload = {
            "is_metadata_sheet": False,
            "rejection_reason": None,
            "layout": "closing_pair",
            "is_t_account": False,
            "table_start": [1, 1],
            "header_rows": [[1, 0]],
            "header_signature": ["ब्यौरे", "नामे", "जमा"],
            "columns": {
                "particulars": [45.0, 150.0],
                "closing_dr": [330.0, 395.0],
                "closing_cr": [440.0, 505.0],
            },
            "entity_name": "श्री मोहन ट्रेडर्स",
            "fy_start": "2025-04-01",
            "fy_end": "2026-03-31",
        }
        cache_dir = Path(self.temp.name) / "schema_cache"
        with patch.dict(os.environ, {"AI_MOCK_RESPONSE": json.dumps(llm_payload, ensure_ascii=False)}):
            with patch("src.ai.gateway._call_provider", wraps=_call_provider) as provider:
                first = map_column_schema(hindi_28, user_id="ca-1", source_doc_id="hindi-doc", cache_dir=cache_dir)

        provider.assert_called_once()
        sent_messages = provider.call_args.args[0]
        sent_user_payload = json.loads(sent_messages[1]["content"])
        self.assertEqual(len(sent_user_payload["rows"]), 20)
        self.assertEqual(provider.call_args.kwargs["response_format"], {"type": "json_object"})
        self.assertEqual(first.schema_source, "command_a_live")
        self.assertEqual(first.layout, "closing_pair")
        self.assertEqual(first.table_start, (1, 1))
        self.assertEqual(first.entity_name, "श्री मोहन ट्रेडर्स")
        self.assertEqual(first.fy_start, date(2025, 4, 1))

        ledger_rows = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(ledger_rows), 1)
        self.assertEqual(ledger_rows[0]["feature"], STAGE2_AI_FEATURE)
        self.assertEqual(ledger_rows[0]["status"], "success")
        self.assertEqual(Decimal(ledger_rows[0]["inr_cost"]), Decimal("0"))

        # Second call hits content-addressed SHA-256 offline cache with zero AI/gateway calls.
        with patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("Cache hit must not call AI")):
            second = map_column_schema(hindi_30, user_id="ca-1", source_doc_id="hindi-doc", cache_dir=cache_dir)
        self.assertEqual(second.schema_source, "command_a_cached")
        self.assertEqual(second.cache_key, first.cache_key)
        self.assertEqual(second.columns, first.columns)

        # Custom headers also route cleanly through gateway fallback + in-memory cache.
        custom = _make_custom_header_tb_geometry()
        custom_payload = {
            "is_metadata_sheet": False,
            "layout": "closing_pair",
            "table_start": [1, 1],
            "header_rows": [[1, 0]],
            "header_signature": ["Head Title", "Bucket One", "Bucket Two"],
            "columns": {
                "particulars": [40.0, 160.0],
                "closing_dr": [315.0, 400.0],
                "closing_cr": [430.0, 515.0],
            },
        }
        mem_cache: dict[str, object] = {}
        with patch.dict(os.environ, {"AI_MOCK_RESPONSE": json.dumps(custom_payload)}):
            live_custom = map_column_schema(custom, user_id="ca-1", source_doc_id="custom-doc", cache=mem_cache)
        self.assertEqual(live_custom.schema_source, "command_a_live")
        with patch("src.ingest.stage2_schema.call_ai", side_effect=AssertionError("Memory cache hit must not call AI")):
            cached_custom = map_column_schema(custom, user_id="ca-1", source_doc_id="custom-doc", cache=mem_cache)
        self.assertEqual(cached_custom.schema_source, "command_a_cached")

        # Real Devanagari PDF page triggers fallback when AI is disabled.
        with pymupdf.open(FIXTURES / "backtest/proprietorship_02_icai_hindi/88866bos-aps2798-ch7u1.pdf") as doc:
            p = doc[46]
            spans, _, _ = _collect_digital_spans(p)
            pg = _build_pdf_page_geometry(
                _tokens_from_digital_spans(spans),
                page_number=47,
                width=float(p.rect.width),
                height=float(p.rect.height),
                source_kind="digital",
                dpi=None,
            )
        with self.assertRaises(SchemaMappingError):
            map_column_schema(DocumentGeometry(pages=(pg,)), allow_ai=False)

    def test_invalid_llm_outputs_are_rejected_and_never_cached(self):
        custom = _make_custom_header_tb_geometry()
        valid = {
            "is_metadata_sheet": False,
            "layout": "closing_pair",
            "table_start": [1, 1],
            "header_rows": [[1, 0]],
            "header_signature": ["Head Title", "Bucket One", "Bucket Two"],
            "columns": {
                "particulars": [40.0, 160.0],
                "closing_dr": [315.0, 400.0],
                "closing_cr": [430.0, 515.0],
            },
        }
        invalid_cases = [
            "Sorry, not JSON at all",
            '{"is_metadata_sheet": false, "is_metadata_sheet": true}',
            json.dumps({**valid, "extra_field": 123}),
            json.dumps({**valid, "layout": "unknown_layout"}),
            json.dumps({**valid, "table_start": [1, 99]}),
            json.dumps({**valid, "header_rows": [[1, 2]]}),
            json.dumps({**valid, "columns": {"particulars": [40.0, 160.0], "closing_dr": [315.0, 400.0]}}),
            json.dumps({**valid, "columns": {"particulars": [40.0, 160.0], "closing_dr": [315.0, 450.0], "closing_cr": [440.0, 515.0]}}),
            json.dumps({**valid, "columns": {"particulars": [40.0, 160.0], "closing_dr": [315.0, 400.0], "closing_cr": [520.0, 700.0]}}),
            json.dumps({**valid, "columns": {"particulars": [40.0, 160.0], "closing_dr": [200.0, 250.0], "closing_cr": [430.0, 515.0]}}),
            # Shifted closing_dr onto Particulars text ("Cash Reserve") must fail sample-row decimal parsing.
            json.dumps({**valid, "columns": {"particulars": [315.0, 400.0], "closing_dr": [40.0, 160.0], "closing_cr": [430.0, 515.0]}}),
            json.dumps({**valid, "fy_start": "2026-03-31", "fy_end": "2025-04-01"}),
        ]
        cache: dict[str, object] = {}
        for idx, raw in enumerate(invalid_cases):
            with self.subTest(case=idx), patch.dict(os.environ, {"AI_MOCK_RESPONSE": raw}):
                with self.assertRaises(SchemaMappingError):
                    map_column_schema(custom, user_id="ca-1", source_doc_id=f"bad-{idx}", cache=cache)
        self.assertEqual(cache, {})
        rows = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), len(invalid_cases))
        self.assertTrue(all(r["status"] == "failure" and Decimal(r["inr_cost"]) == Decimal("0") for r in rows))

        # LLM classification of metadata sheet succeeds in F12 but still raises MetadataSheetError.
        meta_json = json.dumps({"is_metadata_sheet": True, "rejection_reason": "Custom notes sheet"})
        with patch.dict(os.environ, {"AI_MOCK_RESPONSE": meta_json}):
            with self.assertRaisesRegex(MetadataSheetError, "Custom notes sheet"):
                map_column_schema(custom, user_id="ca-1", source_doc_id="meta-llm", cache=cache)

    def test_blocked_socket_zero_rupee_execution_and_live_envelope_verification(self):
        def blocked(*_args, **_kwargs):
            raise AssertionError("Network/socket access is strictly forbidden during offline Stage 2 tests")

        hindi = _make_hindi_tb_geometry(row_count=25)
        llm_payload = {
            "is_metadata_sheet": False,
            "layout": "closing_pair",
            "table_start": [1, 1],
            "header_rows": [[1, 0]],
            "header_signature": ["ब्यौरे", "नामे", "जमा"],
            "columns": {
                "particulars": [45.0, 150.0],
                "closing_dr": [330.0, 395.0],
                "closing_cr": [440.0, 505.0],
            },
        }
        cache: dict[str, object] = {}
        meta_xlsx = Path(self.temp.name) / "meta.xlsx"
        meta_xlsx.write_bytes(_excel_bytes([["Key", "Value"], ["Entity", "Test"], ["Status", "Draft"]]))

        with (
            patch.object(urllib.request, "urlopen", side_effect=blocked),
            patch.object(socket, "create_connection", side_effect=blocked),
            patch.object(socket.socket, "connect", side_effect=blocked),
        ):
            # 1. Fast-path INR 0
            _, fast = infer_schema_from_file(FIXTURES / "indian_trial_balance.xlsx")
            self.assertEqual(fast.schema_source, "deterministic_fast_path")
            # 2. Metadata rejection INR 0
            with self.assertRaises(MetadataSheetError):
                infer_schema_from_file(meta_xlsx)
            # 3. Mocked LLM fallback INR 0
            with patch.dict(os.environ, {"AI_MOCK_RESPONSE": json.dumps(llm_payload, ensure_ascii=False)}):
                live_mock = map_column_schema(hindi, user_id="offline", source_doc_id="h1", cache=cache)
            self.assertEqual(live_mock.schema_source, "command_a_live")
            # 4. Cached LLM fallback INR 0
            cached = map_column_schema(hindi, user_id="offline", source_doc_id="h1", cache=cache)
            self.assertEqual(cached.schema_source, "command_a_cached")

        rows = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(Decimal(rows[0]["inr_cost"]), Decimal("0"))

        # Verify live-mode request builds valid payload using gateway's active text model (mocked urlopen).
        # Pin the Stage 2 model inside the test so a shell-exported AI_MODEL_STAGE2 cannot alter the envelope.
        stage2_model = "command-a-03-2025"
        completion = {
            "model": stage2_model,
            "choices": [{"message": {"content": json.dumps(llm_payload, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": 200, "completion_tokens": 100},
        }

        class FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self):
                return json.dumps(completion).encode("utf-8")

        live_env = {
            "AI_PROVIDER": "live",
            "AI_BASE_URL": "https://example.invalid/v1",
            "AI_API_KEY": "offline-test-key",
            "AI_MODEL_STAGE2": stage2_model,
            "USD_TO_INR_RATE": "85.00",
        }
        with patch.dict(os.environ, live_env), patch("src.ai.gateway.urllib.request.urlopen", return_value=FakeResp()) as req:
            live_res = map_column_schema(hindi, user_id="offline", source_doc_id="h-live")
        self.assertEqual(live_res.schema_source, "command_a_live")
        body = json.loads(req.call_args.args[0].data)
        self.assertEqual(body["model"], stage2_model)
        self.assertEqual(body["response_format"], {"type": "json_object"})

    def test_column_schema_invariants_reject_invalid_construction(self):
        with self.assertRaises(SchemaMappingError):
            ColumnSchema(
                table_start=(1, 1),
                header_signature=("Particulars", "Debit", "Credit"),
                layout="closing_pair",
                schema_source="deterministic_fast_path",
                particulars=(0.0, 100.0),
                closing_dr=(90.0, 200.0),
                closing_cr=(200.0, 300.0),
            )
        with self.assertRaises(SchemaMappingError):
            ColumnSchema(
                table_start=(1, 1),
                header_signature=("Particulars", "Debit"),
                layout="closing_pair",
                schema_source="deterministic_fast_path",
                particulars=(0.0, 100.0),
                closing_dr=(100.0, 200.0),
            )

    def test_stacked_rowspan_header_text_is_deduplicated_case_insensitively(self):
        from src.ingest.stage2_schema import _build_excel_header_items

        def _row(row_idx: int, values: list[str]) -> GeoRow:
            cells = tuple(
                GeoCell(
                    text=val,
                    x0=float(col * 120),
                    y0=float(row_idx * 18),
                    x1=float(col * 120 + 110),
                    y1=float(row_idx * 18 + 16),
                    conf=100.0,
                    column_band=col,
                    tokens=(
                        GeoToken(
                            text=val,
                            x0=float(col * 120),
                            y0=float(row_idx * 18),
                            x1=float(col * 120 + 110),
                            y1=float(row_idx * 18 + 16),
                            conf=100.0,
                            source_kind="excel",
                        ),
                    ),
                )
                for col, val in enumerate(values)
                if val
            )
            return GeoRow(1, row_idx, (0.0, float(row_idx * 18), 600.0, float(row_idx * 18 + 16)), cells, 0.0)

        band = (
            _row(0, ["S.No", "Account Code", "Account Head Name", "Net Balance", "Net Balance"]),
            _row(1, ["s.no", "account code", "account head name", "Debit(₹)", "Credit(₹)"]),
        )
        items = _build_excel_header_items(band)
        self.assertIsNotNone(items)
        assert items is not None
        self.assertEqual(
            [(item.text, role) for item, role in items],
            [
                ("S.No", "aux_sl_no"),
                ("Account Code", "aux_code"),
                ("Account Head Name", "particulars"),
                ("Net Balance Debit(₹)", "closing_dr"),
                ("Net Balance Credit(₹)", "closing_cr"),
            ],
        )

        # Verify full deterministic Stage 2 fast-path succeeds at INR 0 on rowspan-duplicated headers.
        rows = (
            band[0],
            band[1],
            _row(2, ["1", "1101", "Cash", "100.00", "0.00"]),
            _row(3, ["2", "3101", "Capital", "0.00", "100.00"]),
        )
        bands = tuple(
            ColumnBand(ci, float(ci * 120), float(ci * 120 + 110), float(ci * 120 + 110), 4, is_numeric=(ci >= 3))
            for ci in range(5)
        )
        geom = DocumentGeometry(
            pages=(PageGeometry(1, 600.0, 100.0, "excel", None, (), rows, column_bands=bands),),
            source_path="rowspan_tb.pdf",
            file_format="pdf",
        )
        schema = map_column_schema(geom, user_id="offline", source_doc_id="rowspan", allow_ai=False)
        self.assertEqual(schema.schema_source, "deterministic_fast_path")
        self.assertEqual(schema.layout, "closing_pair")
        self.assertEqual(schema.table_start, (1, 2))


if __name__ == "__main__":
    unittest.main()
