"""Offline deterministic tests for Stage 1 per-page (x, y) geometry extraction."""

from __future__ import annotations

from datetime import datetime
from io import BytesIO
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
import urllib.request
from zipfile import ZipFile

from openpyxl import Workbook
from openpyxl.utils.datetime import CALENDAR_MAC_1904
from PIL import Image, ImageDraw
import pymupdf

from src.ingest.stage1_geometry import (
    DocumentGeometry,
    GeoCell,
    GeoRow,
    GeoToken,
    PageGeometry,
    _build_pdf_page_geometry,
    _parse_tesseract_tsv,
    extract_document_geometry,
    remove_color_ink_stamps,
)


FIXTURES = Path(__file__).parent / "fixtures"


def _write_minimal_xlsx(path: Path) -> None:
    """Create a minimal .xlsx archive without styles.xml or sharedStrings.xml."""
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
        '<sheetData>'
        '<row r="1">'
        '<c r="A1" t="inlineStr"><is><t>Particulars</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>Debit</t></is></c>'
        '<c r="C1" t="inlineStr"><is><t>Credit</t></is></c>'
        '</row>'
        '<row r="2">'
        '<c r="A2" t="inlineStr"><is><t>Current Assets</t></is></c>'
        '<c r="B2"><v>500</v></c>'
        '</row>'
        '<row r="3">'
        '<c r="A3" t="inlineStr"><is><t xml:space="preserve">  Petty Cash</t></is></c>'
        '<c r="B3"><v>500</v></c>'
        '</row>'
        '<row r="4">'
        '<c r="A4" t="inlineStr"><is><t>Capital</t></is></c>'
        '<c r="C4"><v>500</v></c>'
        '</row>'
        '</sheetData>'
        '</worksheet>'
    )
    with ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet1_xml)


def _render_synthetic_scan_image(
    *,
    with_color_stamp: bool = False,
    with_vertical_divider: bool = False,
) -> Image.Image:
    """Create a crisp 250-DPI-scaled scanned table PNG in memory using PyMuPDF + PIL."""
    with pymupdf.open() as src:
        page = src.new_page(width=595, height=842)
        page.insert_text((45, 70), "Synthetic Trading Co.", fontsize=13, fontname="helv")
        page.insert_text((45, 110), "Particulars", fontsize=11, fontname="hebo")
        page.insert_text((360, 110), "Debit", fontsize=11, fontname="hebo")
        page.insert_text((480, 110), "Credit", fontsize=11, fontname="hebo")

        page.insert_text((45, 145), "Cash in Hand", fontsize=11, fontname="helv")
        page.insert_text((350, 145), "1,500.00", fontsize=11, fontname="helv")

        page.insert_text((65, 175), "Petty Cash", fontsize=11, fontname="helv")
        page.insert_text((362, 175), "500.00", fontsize=11, fontname="helv")

        page.insert_text((45, 205), "Share Capital", fontsize=11, fontname="helv")
        page.insert_text((470, 205), "2,000.00", fontsize=11, fontname="helv")

        page.insert_text((45, 240), "Grand Total", fontsize=11, fontname="hebo")
        page.insert_text((350, 240), "2,000.00", fontsize=11, fontname="hebo")
        page.insert_text((470, 240), "2,000.00", fontsize=11, fontname="hebo")
        if with_color_stamp:
            # Blue rubber-stamp text near the table that must be removed before OCR.
            page.insert_text((210, 160), "AUDITED", fontsize=16, fontname="hebo", color=(0.05, 0.20, 0.85))
            page.insert_text((205, 190), "STAMP", fontsize=16, fontname="hebo", color=(0.85, 0.10, 0.10))
        pix = page.get_pixmap(dpi=250)
        image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

    if with_color_stamp:
        draw = ImageDraw.Draw(image)
        draw.rectangle([700, 490, 1150, 720], outline=(10, 45, 220), width=4)
    if with_vertical_divider:
        draw = ImageDraw.Draw(image)
        draw.line([(1140, 340), (1140, 860)], fill=(0, 0, 0), width=4)
    return image


def _assert_bbox_invariants(test: unittest.TestCase, page: PageGeometry) -> None:
    for expected_idx, row in enumerate(page.rows):
        test.assertIsInstance(row, GeoRow)
        test.assertEqual(row.page_number, page.page_number)
        test.assertEqual(row.row_index, expected_idx)
        test.assertTrue(row.cells)
        x0 = min(c.x0 for c in row.cells)
        y0 = min(c.y0 for c in row.cells)
        x1 = max(c.x1 for c in row.cells)
        y1 = max(c.y1 for c in row.cells)
        test.assertEqual(row.bbox, (x0, y0, x1, y1))
        test.assertGreaterEqual(x0, 0.0)
        test.assertGreaterEqual(y0, 0.0)
        test.assertLess(x0, x1)
        test.assertLess(y0, y1)
        test.assertLessEqual(x1, page.width + 1.0)
        test.assertLessEqual(y1, page.height + 1.0)
        for cell in row.cells:
            test.assertIsInstance(cell, GeoCell)
            if cell.tokens:
                for tok in cell.tokens:
                    test.assertIsInstance(tok, GeoToken)
                test.assertAlmostEqual(cell.x0, min(t.x0 for t in cell.tokens), places=5)
                test.assertAlmostEqual(cell.y0, min(t.y0 for t in cell.tokens), places=5)
                test.assertAlmostEqual(cell.x1, max(t.x1 for t in cell.tokens), places=5)
                test.assertAlmostEqual(cell.y1, max(t.y1 for t in cell.tokens), places=5)


class Stage1GeometryTests(unittest.TestCase):
    def test_digital_pdf_xmax_bands_font_roles_watermarks_and_wrapped_labels(self):
        with TemporaryDirectory() as temp:
            pdf_path = Path(temp) / "digital.pdf"
            with pymupdf.open() as doc:
                p1 = doc.new_page(width=595, height=842)
                p1.insert_text((45, 45), "Example Digital Ltd.", fontsize=14, fontname="hebo")
                p1.insert_text((530, 45), "Page 1 of 2", fontsize=9, fontname="helv")
                p1.insert_text((45, 80), "Particulars", fontsize=10, fontname="hebo")
                p1.insert_text((390, 80), "Debit", fontsize=10, fontname="hebo")
                p1.insert_text((490, 80), "Credit", fontsize=10, fontname="hebo")

                # Bold group header + deeper indented italic/regular child rows.
                p1.insert_text((45, 110), "Current Assets", fontsize=10, fontname="hebo")
                p1.insert_text((58, 128), "Bank Account", fontsize=10, fontname="heit")
                p1.insert_text((375, 128), "1,25,000.00", fontsize=10, fontname="helv")

                # Wrapped multi-line particulars label at matching indent_x without amounts on first line.
                p1.insert_text((58, 146), "Long Statutory Audit Fee", fontsize=10, fontname="helv")
                p1.insert_text((58, 158), "Payable Account", fontsize=10, fontname="helv")
                p1.insert_text((480, 158), "1,25,000.00", fontsize=10, fontname="helv")

                # Rotated diagonal watermark + oversized faint watermark + margin red seal.
                p1.insert_text(
                    (140, 260),
                    "CONFIDENTIAL",
                    fontsize=28,
                    fontname="hebo",
                    color=(0.75, 0.75, 0.75),
                    morph=(pymupdf.Point(140, 260), pymupdf.Matrix(45)),
                )
                p1.insert_text((110, 190), "DRAFT COPY", fontsize=38, fontname="hebo", color=(0.86, 0.86, 0.86))
                p1.insert_text((490, 805), "AUDITED SEAL", fontsize=10, fontname="hebo", color=(0.85, 0.1, 0.1))
                p1.insert_text((45, 815), "- 1 -", fontsize=9, fontname="helv")
                doc.save(pdf_path)

            geom = extract_document_geometry(pdf_path)
            self.assertIsInstance(geom, DocumentGeometry)
            self.assertEqual(geom.file_format, "pdf")
            self.assertEqual(len(geom.pages), 1)
            page = geom.pages[0]
            self.assertEqual(page.source_kind, "digital")
            self.assertIsNone(page.dpi)
            _assert_bbox_invariants(self, page)

            all_text = "\n".join(row.text for row in page.rows)
            self.assertNotIn("CONFIDENTIAL", all_text)
            self.assertNotIn("DRAFT COPY", all_text)
            self.assertNotIn("AUDITED SEAL", all_text)
            self.assertNotIn("Page 1 of 2", all_text)
            self.assertNotIn("- 1 -", all_text)

            group_row = next(r for r in page.rows if "Current Assets" in r.text)
            bank_row = next(r for r in page.rows if "Bank Account" in r.text)
            wrapped_row = next(r for r in page.rows if "Payable Account" in r.text)
            self.assertEqual(group_row.font_role, "bold")
            self.assertTrue(group_row.is_bold)
            self.assertEqual(bank_row.cells[0].font_role, "italic")
            self.assertGreater(bank_row.indent_x, group_row.indent_x)
            self.assertIn("Long Statutory Audit Fee Payable Account", wrapped_row.cells[0].text)
            self.assertAlmostEqual(wrapped_row.indent_x, bank_row.indent_x, delta=1.0)
            # Wrapped label bbox expands vertically to cover both line 1 (~146) and line 2 (~158).
            self.assertGreater(wrapped_row.bbox[3] - wrapped_row.bbox[1], 16.0)

            numeric_bands = [b for b in page.column_bands if b.is_numeric]
            self.assertEqual(len(numeric_bands), 2)
            # Credit cell must remain in the right band rather than shifting left.
            self.assertEqual(bank_row.cells[1].column_band, numeric_bands[0].band_index)
            self.assertEqual(wrapped_row.cells[1].column_band, numeric_bands[1].band_index)

    def test_rotated_digital_page_reads_vertical_content_as_horizontal_rows(self):
        # Landscape TBs are stored with vertical text runs plus a page /Rotate of 90.
        # PyMuPDF returns the text in the unrotated frame with a rotated dir vector; Stage 1
        # must transform boxes into the displayed page frame instead of falling back to OCR.
        with TemporaryDirectory() as temp:
            pdf_path = Path(temp) / "rotated.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=595, height=842)
                page.insert_text((80, 120), "Particulars  Debit  Credit", fontsize=11, fontname="hebo", rotate=90)
                page.insert_text((110, 120), "Cash in Hand  1,00,000.00", fontsize=11, fontname="helv", rotate=90)
                page.set_rotation(90)
                doc.save(pdf_path)

            geom = extract_document_geometry(pdf_path)
            self.assertEqual(len(geom.pages), 1)
            page = geom.pages[0]
            self.assertEqual(page.source_kind, "digital")
            self.assertIsNone(page.dpi)
            self.assertAlmostEqual(page.width, 842.0, delta=1.0)
            _assert_bbox_invariants(self, page)
            all_text = "\n".join(row.text for row in page.rows)
            self.assertIn("Particulars", all_text)
            self.assertIn("Cash in Hand", all_text)
            header_row = next(r for r in page.rows if "Particulars" in r.text)
            self.assertGreater(header_row.bbox[2] - header_row.bbox[0], header_row.bbox[3] - header_row.bbox[1])

    def test_digital_fixtures_preserve_indentation_roles_and_blank_cells(self):
        multi = extract_document_geometry(FIXTURES / "multipage_trial_balance.pdf")
        self.assertEqual([p.source_kind for p in multi.pages], ["digital", "digital"])
        for page in multi.pages:
            _assert_bbox_invariants(self, page)
        p1_rows = {r.cells[0].text: r for r in multi.pages[0].rows}
        self.assertLess(p1_rows["Assets"].indent_x, p1_rows["Cash and Bank"].indent_x)
        self.assertLess(p1_rows["Cash and Bank"].indent_x, p1_rows["Main Current Account"].indent_x)
        self.assertEqual(len(p1_rows["Carried Forward"].cells), 3)

        isai = extract_document_geometry(FIXTURES / "backtest/raw/isai_ragam_multipage_tb.pdf")
        self.assertEqual([p.source_kind for p in isai.pages], ["digital", "digital"])
        p1_isai = isai.pages[0]
        _assert_bbox_invariants(self, p1_isai)
        self.assertFalse(any(r.text == "Page 1" for r in p1_isai.rows))
        roles = {r.cells[0].text: r.font_role for r in p1_isai.rows}
        self.assertEqual(roles["Capital Fund"], "bold")
        self.assertEqual(roles["Capital Account"], "italic")
        self.assertEqual(roles["Sundry Creditors"], "regular")
        self.assertEqual(len([b for b in p1_isai.column_bands if b.is_numeric]), 4)

    def test_scanned_pdf_stamp_removal_block_agnostic_clustering_and_pixel_bbox(self):
        scan_img = _render_synthetic_scan_image(with_color_stamp=True, with_vertical_divider=True)
        cleaned_img, removed = remove_color_ink_stamps(scan_img)
        self.assertEqual(cleaned_img.mode, "L")
        self.assertGreater(removed, 500)

        with TemporaryDirectory() as temp:
            pdf_path = Path(temp) / "scanned.pdf"
            img_bytes = BytesIO()
            scan_img.save(img_bytes, format="PNG")
            with pymupdf.open() as doc:
                page = doc.new_page(width=595, height=842)
                page.insert_image(page.rect, stream=img_bytes.getvalue())
                doc.save(pdf_path)

            geom = extract_document_geometry(pdf_path)
            self.assertEqual(len(geom.pages), 1)
            page = geom.pages[0]
            self.assertEqual(page.source_kind, "scanned")
            self.assertEqual(page.dpi, 250)
            self.assertGreater(page.stamp_pixels_removed, 500)
            _assert_bbox_invariants(self, page)

            joined = "\n".join(r.text for r in page.rows)
            self.assertNotIn("AUDITED", joined)
            self.assertNotIn("STAMP", joined)

            cash_row = next(r for r in page.rows if "Cash in Hand" in r.text)
            petty_row = next(r for r in page.rows if "Petty Cash" in r.text)
            cap_row = next(r for r in page.rows if "Share Capital" in r.text)
            self.assertGreater(petty_row.indent_x, cash_row.indent_x + 20.0)

            numeric_bands = [b for b in page.column_bands if b.is_numeric]
            self.assertEqual(len(numeric_bands), 2)
            self.assertEqual(cash_row.cells[-1].column_band, numeric_bands[0].band_index)
            self.assertEqual(cap_row.cells[-1].column_band, numeric_bands[1].band_index)

            # Verify 1:1 pixel bbox mapping against a 250 DPI rendered PNG crop.
            crop = scan_img.resize((int(page.width), int(page.height))).crop(tuple(int(v) for v in cash_row.bbox))
            dark_pixels = sum(1 for r, g, b in crop.get_flattened_data() if r < 100 and g < 100 and b < 100)
            self.assertGreater(dark_pixels, 100)

        # Explicitly verify block-split-independent clustering across different Tesseract block_num values.
        tsv = (
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
            "5\t1\t1\t1\t1\t1\t100\t200\t80\t24\t95.0\tCash\n"
            "5\t1\t2\t1\t1\t1\t900\t202\t120\t24\t94.0\t1,000.00\n"
            "5\t1\t3\t1\t1\t1\t1032\t201\t20\t22\t96.0\tDr\n"
            "5\t1\t1\t1\t2\t1\t100\t240\t100\t24\t95.0\tCapital\n"
            "5\t1\t2\t1\t2\t1\t1220\t241\t120\t24\t93.0\t1,000.00\n"
            "5\t1\t4\t1\t1\t1\t600\t240\t2\t40\t10.0\t|\n"
        )
        tokens = _parse_tesseract_tsv(tsv)
        self.assertFalse(any(t.text == "|" for t in tokens))
        built = _build_pdf_page_geometry(tokens, page_number=1, width=1500.0, height=600.0, source_kind="scanned", dpi=250)
        self.assertEqual(len(built.rows), 2)
        self.assertEqual([c.text for c in built.rows[0].cells], ["Cash", "1,000.00 Dr"])
        self.assertEqual([c.text for c in built.rows[1].cells], ["Capital", "1,000.00"])
        self.assertEqual(built.rows[0].bbox, (100.0, 200.0, 1052.0, 226.0))

    def test_mixed_digital_scanned_and_invisible_ocr_per_page_detection(self):
        scan_img = _render_synthetic_scan_image(with_color_stamp=False, with_vertical_divider=False)
        img_bytes = BytesIO()
        scan_img.save(img_bytes, format="PNG")

        with TemporaryDirectory() as temp:
            mixed_pdf = Path(temp) / "mixed.pdf"
            with pymupdf.open() as doc:
                p1 = doc.new_page(width=595, height=842)
                p1.insert_text((45, 70), "Particulars        Debit      Credit", fontsize=11, fontname="hebo")
                p1.insert_text((45, 100), "Bank Balance     500.00          0.00", fontsize=11, fontname="helv")

                # Page 2: full-page scanned image + invisible OCR overlay (render_mode=3 -> alpha=0).
                p2 = doc.new_page(width=595, height=842)
                p2.insert_image(p2.rect, stream=img_bytes.getvalue())
                p2.insert_text((50, 100), "FAKE_INVISIBLE_OCR_TEXT_DO_NOT_TRUST", fontsize=11, render_mode=3)

                p3 = doc.new_page(width=595, height=842)
                p3.insert_text((45, 70), "Particulars        Debit      Credit", fontsize=11, fontname="hebo")
                p3.insert_text((45, 100), "Share Capital       0.00      500.00", fontsize=11, fontname="helv")
                doc.save(mixed_pdf)

            geom = extract_document_geometry(mixed_pdf)
            self.assertEqual([p.source_kind for p in geom.pages], ["digital", "scanned", "digital"])
            self.assertEqual([p.dpi for p in geom.pages], [None, 250, None])
            for page in geom.pages:
                _assert_bbox_invariants(self, page)
            self.assertNotIn("FAKE_INVISIBLE_OCR_TEXT_DO_NOT_TRUST", "\n".join(r.text for r in geom.pages[1].rows))
            self.assertTrue(any("Cash in Hand" in r.text for r in geom.pages[1].rows))

        blank = extract_document_geometry(FIXTURES / "blank_text_trial_balance.pdf")
        self.assertEqual(blank.pages[0].source_kind, "scanned")
        self.assertEqual(blank.pages[0].rows, ())

        # Real-world full-page image with alpha=0 invisible OCR overlay must route to scanned path.
        invisible_ocr = extract_document_geometry(FIXTURES / "backtest/mes_institute_multipage_tb/trial_balance.pdf")
        self.assertEqual([p.source_kind for p in invisible_ocr.pages], ["scanned", "scanned"])
        self.assertEqual(len([b for b in invisible_ocr.pages[0].column_bands if b.is_numeric]), 4)

    def test_trailing_wrapped_label_and_unsupported_extension_validation(self):
        with TemporaryDirectory() as temp:
            bad = Path(temp) / "notes.txt"
            bad.write_text("hello", encoding="utf-8")
            with self.assertRaises(ValueError):
                extract_document_geometry(bad)

            pdf_path = Path(temp) / "trailing_wrap.pdf"
            with pymupdf.open() as doc:
                p = doc.new_page(width=595, height=842)
                p.insert_text((45, 80), "Particulars", fontsize=10, fontname="hebo")
                p.insert_text((390, 80), "Debit", fontsize=10, fontname="hebo")
                p.insert_text((490, 80), "Credit", fontsize=10, fontname="hebo")
                p.insert_text((45, 110), "Sundry Debtors", fontsize=10, fontname="helv")
                p.insert_text((380, 110), "1,000.00", fontsize=10, fontname="helv")
                p.insert_text((45, 121), "(Domestic Trade)", fontsize=10, fontname="helv")
                p.insert_text((45, 145), "Capital", fontsize=10, fontname="helv")
                p.insert_text((480, 145), "1,000.00", fontsize=10, fontname="helv")
                doc.save(pdf_path)

            geom = extract_document_geometry(pdf_path)
            _assert_bbox_invariants(self, geom.pages[0])
            debtors = next(r for r in geom.pages[0].rows if "Sundry Debtors" in r.text)
            self.assertIn("(Domestic Trade)", debtors.cells[0].text)
            self.assertGreater(debtors.bbox[3] - debtors.bbox[1], 16.0)

    def test_excel_grid_paths_epochs_and_minimal_zipfile_xml(self):
        xlsx = extract_document_geometry(FIXTURES / "indian_trial_balance.xlsx")
        self.assertEqual(xlsx.file_format, "xlsx")
        p_xlsx = xlsx.pages[0]
        self.assertEqual(p_xlsx.source_kind, "excel")
        self.assertIsNone(p_xlsx.dpi)
        _assert_bbox_invariants(self, p_xlsx)
        parent_row = next(r for r in p_xlsx.rows if r.cells[0].text == "Current Assets")
        child_row = next(r for r in p_xlsx.rows if r.cells[0].text == "Cash in Hand")
        self.assertLess(parent_row.indent_x, child_row.indent_x)
        self.assertEqual(child_row.cells[0].bbox, (0.0, 5.0, 1.0, 6.0))
        self.assertEqual(child_row.cells[1].bbox, (1.0, 5.0, 2.0, 6.0))

        xls = extract_document_geometry(FIXTURES / "legacy_trial_balance.xls")
        self.assertEqual(xls.file_format, "xls")
        p_xls = xls.pages[0]
        _assert_bbox_invariants(self, p_xls)
        bank_row = next(r for r in p_xls.rows if r.cells[0].text == "Bank")
        # Blank Debit cell remains blank so Credit stays at synthetic column x0=2.0.
        self.assertEqual([(c.text, c.x0, c.x1) for c in bank_row.cells], [("Bank", 0.0, 1.0), ("1,25,000 Cr", 2.0, 3.0)])

        with TemporaryDirectory() as temp:
            minimal = Path(temp) / "minimal.xlsx"
            _write_minimal_xlsx(minimal)
            min_geom = extract_document_geometry(minimal)
            p_min = min_geom.pages[0]
            _assert_bbox_invariants(self, p_min)
            petty = next(r for r in p_min.rows if r.cells[0].text == "Petty Cash")
            assets = next(r for r in p_min.rows if r.cells[0].text == "Current Assets")
            capital = next(r for r in p_min.rows if r.cells[0].text == "Capital")
            self.assertGreater(petty.indent_x, assets.indent_x)
            self.assertEqual(petty.cells[1].bbox, (1.0, 2.0, 2.0, 3.0))
            self.assertEqual(capital.cells[1].bbox, (2.0, 3.0, 3.0, 4.0))

            mac_xlsx = Path(temp) / "mac1904.xlsx"
            wb = Workbook()
            wb.epoch = CALENDAR_MAC_1904
            ws = wb.active
            ws.append(["Trial Balance as at", datetime(2024, 3, 31)])
            ws.append(["Particulars", "Debit", "Credit"])
            ws.append(["Cash", "100", "0"])
            ws.append(["Capital", "0", "100"])
            wb.save(mac_xlsx)
            mac_geom = extract_document_geometry(mac_xlsx)
            self.assertEqual(mac_geom.pages[0].rows[0].cells[1].text, "2024-03-31")

    def test_stage1_runs_strictly_offline_with_zero_ai_or_network_calls(self):
        original_urlopen = urllib.request.urlopen
        original_connect = socket.create_connection

        def blocked(*_args, **_kwargs):
            raise AssertionError("Stage 1 must never open network sockets")

        with TemporaryDirectory() as temp:
            ledger = Path(temp) / "usage.jsonl"
            saved_env = {k: os.environ.get(k) for k in ("AI_PROVIDER", "AI_USAGE_LEDGER")}
            urllib.request.urlopen = blocked
            socket.create_connection = blocked
            os.environ["AI_PROVIDER"] = "mock"
            os.environ["AI_USAGE_LEDGER"] = str(ledger)
            try:
                digital = extract_document_geometry(FIXTURES / "multipage_trial_balance.pdf")
                scanned = extract_document_geometry(FIXTURES / "backtest/picard_angst_pvt_ltd/trial_balance.pdf")
                excel = extract_document_geometry(FIXTURES / "indian_trial_balance.xlsx")
                self.assertEqual(digital.pages[0].source_kind, "digital")
                self.assertEqual(scanned.pages[0].source_kind, "scanned")
                self.assertGreater(scanned.pages[0].stamp_pixels_removed, 5000)
                self.assertEqual(len([b for b in scanned.pages[0].column_bands if b.is_numeric]), 4)
                self.assertEqual(excel.pages[0].source_kind, "excel")
                self.assertFalse(ledger.exists())
            finally:
                urllib.request.urlopen = original_urlopen
                socket.create_connection = original_connect
                for key, value in saved_env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value


if __name__ == "__main__":
    unittest.main()
