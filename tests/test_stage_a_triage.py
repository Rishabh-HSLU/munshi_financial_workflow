"""Offline deterministic tests for Stage A triage, orientation, boundary splitting, and cross-page wrap stitching."""

from __future__ import annotations

import ast
from datetime import date
from io import BytesIO
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
import urllib.request

from PIL import Image
import pymupdf

from src.ingest.stage1_geometry import extract_document_geometry
from src.ingest.stage_a_triage import (
    _classify_multi_tb_and_primary,
    _detect_page_signals,
    _segment_pages,
    rotate_image_clockwise,
    stitch_cross_page_wrapped_labels,
    triage_pdf,
)


def _add_digital_tb_page(
    doc: pymupdf.Document,
    *,
    entity: str,
    title: str = "Trial Balance",
    period: str = "01-04-2024 to 31-03-2025",
    rows: list[tuple[str, str, str]],
    include_header: bool = True,
    footer: str | None = None,
) -> None:
    page = doc.new_page(width=595, height=842)
    y = 50
    if entity:
        page.insert_text((45, y), entity, fontsize=12, fontname="hebo")
        y += 18
    if title:
        page.insert_text((45, y), title, fontsize=11, fontname="hebo")
        y += 16
    if period:
        page.insert_text((45, y), period, fontsize=10, fontname="helv")
        y += 22
    if include_header:
        page.insert_text((45, y), "Particulars", fontsize=10, fontname="hebo")
        page.insert_text((360, y), "Debit", fontsize=10, fontname="hebo")
        page.insert_text((470, y), "Credit", fontsize=10, fontname="hebo")
        y += 20
    for name, dr, cr in rows:
        page.insert_text((45, y), name, fontsize=10, fontname="helv")
        if dr:
            page.insert_text((360, y), dr, fontsize=10, fontname="helv")
        if cr:
            page.insert_text((470, y), cr, fontsize=10, fontname="helv")
        y += 18
    if footer:
        page.insert_text((45, y + 6), footer, fontsize=10, fontname="hebo")


def _add_scanned_page_from_text(
    doc: pymupdf.Document,
    *,
    lines: list[tuple[float, float, str, float]],
    rotate_ccw_deg: int = 0,
    dpi: int = 200,
) -> None:
    """Render synthetic text to a raster image, optionally rotate it, and embed as a scanned PDF page."""
    with pymupdf.open() as src:
        src_page = src.new_page(width=595, height=842)
        for x, y, text, size in lines:
            src_page.insert_text((x, y), text, fontsize=size, fontname="helv")
        pix = src_page.get_pixmap(dpi=dpi)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)

    if rotate_ccw_deg % 360 != 0:
        # Rotating the input scan CCW by D degrees means restoring it upright requires D degrees CW.
        img = img.rotate(rotate_ccw_deg, expand=True, fillcolor="white")

    buf = BytesIO()
    img.save(buf, format="PNG")
    w_pt = img.width * 72.0 / dpi
    h_pt = img.height * 72.0 / dpi
    dst_page = doc.new_page(width=w_pt, height=h_pt)
    dst_page.insert_image(dst_page.rect, stream=buf.getvalue())


class StageATriageTests(unittest.TestCase):
    @staticmethod
    def _scan(*page_lines):
        pages = [
            _detect_page_signals(list(lines), page_number=i, source_kind="scanned",
                                 rotation_deg=0, osd_confidence=None)
            for i, lines in enumerate(page_lines, start=1)
        ]
        _, segments = _segment_pages(pages)
        return segments, _classify_multi_tb_and_primary(segments)[1]

    def test_corroborated_interior_pagination_recovers_a_damaged_full_year(self):
        segments, primary = self._scan(
            ["Trial Balance", "01-Apr-2023 to 30-Jun-2023", "Cash 100", "Capital 100"],
            ["Unclear heading", "Bank 25", "Loan 20", "Interest 5"],
            ["Trial Balance", "Financial Year 2023-24", "Cash 10", "Page 2 of 5"],
            ["Unreadable table with broken header"],
            ["Trial Balance", "Inventory 90", "Page 4 of 5"],
            ["Damaged scan with a signature"],
            ["Balance Sheet", "As at 31-Mar-2024", "Assets 500", "Liabilities 500"],
        )
        self.assertEqual([s.page_numbers for s in segments], [(1,), (2, 3, 4, 5, 6)])
        self.assertEqual(primary, 1)
        self.assertEqual(segments[primary].fy_end, date(2024, 3, 31))
        self.assertTrue(all(p.role == "TB_CONTINUATION" for p in segments[primary].pages[1:]))

    def test_page_counters_cannot_join_distinct_statements_or_years(self):
        start = ["Trial Balance", "FY 2022-23", "Page 1 of 3", "Cash 10"]
        end = ["Trial Balance", "FY 2022-23", "Page 3 of 3", "Equity 10"]
        for middle in (
            ["Income and Expenditure", "FY 2022-23", "Page 2 of 3"],
            ["Trial Balance", "FY 2023-24", "Page 2 of 3"],
            ["Trial Balance", "FY 2022-23", "Page 1 of 2", "Grand Total 10 10"],
        ):
            with self.subTest(middle=middle):
                segments, _ = self._scan(start, middle, end)
                self.assertFalse(any(1 in s.page_numbers and 3 in s.page_numbers for s in segments))

    def test_running_page_numbers_survive_missing_titles_and_reset_on_new_statement(self):
        segments, primary = self._scan(
            ["Account schedule", "Particulars Debit Credit", "Bank 1", "Total 1 1"],
            ["4", "Trial Balance Page No. 1", "Bank 10", "Total 10 10", "Till 5 0"],
            ["Bank 10", "Loans 20", "Fees 30", "Page 2"],
            ["Bank 50", "Loans 60", "Fees 70", "Page 3"],
            ["Trial Balance Page No. 4", "Grand Total 250 250"],
            ["Trial Balance Page No. 1", "Grand Total 12 12"],
        )
        self.assertEqual([s.page_numbers for s in segments], [(1,), (2, 3, 4, 5), (6,)])
        self.assertEqual(primary, 1)
        self.assertFalse(segments[primary].pages[0].has_grand_total)

    def setUp(self) -> None:
        # Deterministic Stage A tests stay offline: force the mock provider so
        # the Decisions refinement (live only with a key) never fires here.
        self._env_patch = patch.dict(os.environ, {"AI_PROVIDER": "mock"})
        self._env_patch.start()
        self._orig_urlopen = urllib.request.urlopen
        self._orig_connect = socket.create_connection

        def _blocked(*_args, **_kwargs):
            raise AssertionError("Stage A must never perform network calls")

        urllib.request.urlopen = _blocked
        socket.create_connection = _blocked

    def tearDown(self) -> None:
        urllib.request.urlopen = self._orig_urlopen
        socket.create_connection = self._orig_connect
        self._env_patch.stop()

    def test_zero_ai_or_network_imports(self) -> None:
        src_path = Path(__file__).resolve().parents[1] / "src" / "ingest" / "stage_a_triage.py"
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

    def test_rotate_image_clockwise_geometry(self) -> None:
        img = Image.new("RGB", (100, 60), "white")
        self.assertEqual(rotate_image_clockwise(img, 0).size, (100, 60))
        self.assertEqual(rotate_image_clockwise(img, 90).size, (60, 100))
        self.assertEqual(rotate_image_clockwise(img, 180).size, (100, 60))
        self.assertEqual(rotate_image_clockwise(img, 270).size, (60, 100))

    def test_rotated_scanned_pages_recover_orientation_and_route_to_vision(self) -> None:
        sample_lines = [
            (45, 60, "Shree Ganesh Traders Private Limited", 14),
            (45, 85, "Trial Balance", 13),
            (45, 108, "01-04-2024 to 31-03-2025", 11),
            (45, 145, "Particulars", 11),
            (340, 145, "Debit", 11),
            (460, 145, "Credit", 11),
            (45, 175, "Cash in Hand", 11),
            (340, 175, "1,50,000.00", 11),
            (45, 200, "Bank Account", 11),
            (340, 200, "2,50,000.00", 11),
            (45, 225, "Capital Account", 11),
            (460, 225, "4,00,000.00", 11),
            (45, 260, "Grand Total", 11),
            (340, 260, "4,00,000.00", 11),
            (460, 260, "4,00,000.00", 11),
        ]
        with TemporaryDirectory() as tmp:
            for angle in (90, 180, 270):
                pdf_path = Path(tmp) / f"rotated_{angle}.pdf"
                with pymupdf.open() as doc:
                    _add_scanned_page_from_text(doc, lines=sample_lines, rotate_ccw_deg=angle)
                    doc.save(pdf_path)

                triage = triage_pdf(pdf_path, max_workers=1)
                self.assertEqual(triage.total_pages, 1)
                self.assertEqual(triage.pages[0].source_kind, "scanned")
                self.assertEqual(triage.pages[0].rotation_deg, angle, f"Failed for angle {angle}")
                self.assertEqual(len(triage.segments), 1)
                self.assertEqual(triage.primary_segment.route, "vision_stage_b")
                self.assertTrue(triage.primary_segment.has_grand_total)

    def test_low_confidence_osd_falls_back_to_four_way_legibility_score(self) -> None:
        sample_lines = [
            (45, 60, "Mehta Associates", 14),
            (45, 85, "Trial Balance", 13),
            (45, 120, "Particulars", 11),
            (340, 120, "Debit", 11),
            (460, 120, "Credit", 11),
            (45, 150, "Cash in Hand", 11),
            (340, 150, "10,000.00", 11),
            (45, 175, "Sundry Creditors", 11),
            (460, 175, "10,000.00", 11),
            (45, 205, "Grand Total", 11),
            (340, 205, "10,000.00", 11),
            (460, 205, "10,000.00", 11),
        ]
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "osd_fallback_180.pdf"
            with pymupdf.open() as doc:
                _add_scanned_page_from_text(doc, lines=sample_lines, rotate_ccw_deg=180)
                doc.save(pdf_path)

            with patch("src.ingest.stage_a_triage._run_tesseract_osd", return_value=(None, None)):
                triage = triage_pdf(pdf_path, max_workers=1)

            self.assertEqual(triage.pages[0].rotation_deg, 180)
            self.assertEqual(len(triage.segments), 1)
            self.assertEqual(triage.primary_segment.route, "vision_stage_b")

    def test_multi_statement_packet_isolates_only_tb_pages(self) -> None:
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "packet.pdf"
            with pymupdf.open() as doc:
                # Page 1: Cover sheet
                cover = doc.new_page(width=595, height=842)
                cover.insert_text((45, 100), "Annual Financial Statements", fontsize=16, fontname="hebo")
                cover.insert_text((45, 130), "Apex Foundation Trust", fontsize=13, fontname="helv")
                cover.insert_text((45, 160), "Prepared for statutory audit filing.", fontsize=10, fontname="helv")

                # Page 2-3: Trial Balance (including a body row literally named "Profit & Loss A/c")
                _add_digital_tb_page(
                    doc,
                    entity="Apex Foundation Trust",
                    rows=[
                        ("Cash in Hand", "1,00,000.00", ""),
                        ("Profit & Loss A/c", "", "50,000.00"),
                        ("Balance Sheet Reserve", "", "50,000.00"),
                    ],
                    footer="Carried Over   1,00,000.00   1,00,000.00",
                )
                _add_digital_tb_page(
                    doc,
                    entity="Apex Foundation Trust",
                    rows=[
                        ("Brought Forward", "1,00,000.00", "1,00,000.00"),
                        ("Bank Account", "25,000.00", ""),
                        ("Corpus Fund", "", "25,000.00"),
                        ("Grand Total", "1,25,000.00", "1,25,000.00"),
                    ],
                )

                # Page 4: Income & Expenditure
                _add_digital_tb_page(
                    doc,
                    entity="Apex Foundation Trust",
                    title="Income & Expenditure Account",
                    rows=[
                        ("Salaries", "40,000.00", ""),
                        ("Grants Received", "", "60,000.00"),
                        ("Surplus", "20,000.00", ""),
                    ],
                )

                # Page 5: Balance Sheet
                _add_digital_tb_page(
                    doc,
                    entity="Apex Foundation Trust",
                    title="Balance Sheet as on 31-03-2025",
                    rows=[
                        ("Corpus Fund", "", "1,25,000.00"),
                        ("Cash and Bank", "1,25,000.00", ""),
                    ],
                )

                # Page 6: Bank Reconciliation
                _add_digital_tb_page(
                    doc,
                    entity="Apex Foundation Trust",
                    title="Bank Reconciliation Statement",
                    rows=[
                        ("Balance as per Cash Book", "25,000.00", ""),
                        ("Cheques issued not presented", "5,000.00", ""),
                    ],
                )

                # Page 7: Blank page
                doc.new_page(width=595, height=842)
                doc.save(pdf_path)

            triage = triage_pdf(pdf_path)
            self.assertEqual([p.role for p in triage.pages], [
                "COVER_OR_NOTES",
                "TB_START",
                "TB_CONTINUATION",
                "NON_TB_STATEMENT",
                "NON_TB_STATEMENT",
                "NON_TB_STATEMENT",
                "BLANK",
            ])
            self.assertEqual(len(triage.segments), 1)
            self.assertEqual(triage.primary_segment.page_numbers, (2, 3))
            self.assertEqual(triage.primary_segment.route, "digital_deterministic")
            self.assertFalse(triage.primary_segment.starts_with_brought_forward)
            self.assertTrue(triage.pages[2].starts_with_brought_forward)  # p3 B/F is valid continuation

    def test_multi_tb_by_fy_preserves_all_and_selects_latest(self) -> None:
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "multi_fy.pdf"
            with pymupdf.open() as doc:
                for fy_start, fy_end in (
                    ("01-04-2021", "31-03-2022"),
                    ("01-04-2022", "31-03-2023"),
                    ("01-04-2023", "31-03-2024"),
                ):
                    _add_digital_tb_page(
                        doc,
                        entity="Kashi Textiles Pvt Ltd",
                        period=f"{fy_start} to {fy_end}",
                        rows=[
                            ("Cash", "10,000.00", ""),
                            ("Capital", "", "10,000.00"),
                            ("Grand Total", "10,000.00", "10,000.00"),
                        ],
                    )
                doc.save(pdf_path)

            triage = triage_pdf(pdf_path)
            self.assertEqual(len(triage.segments), 3)
            self.assertEqual(triage.multi_tb_kind, "multi_fy")
            self.assertEqual(triage.primary_index, 2)
            self.assertEqual(triage.primary_segment.fy_start, date(2023, 4, 1))
            self.assertEqual(triage.primary_segment.fy_end, date(2024, 3, 31))
            self.assertEqual([s.page_numbers for s in triage.segments], [(1,), (2,), (3,)])

    def test_multi_tb_by_entity_preserves_all_and_selects_first_complete(self) -> None:
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "multi_entity.pdf"
            with pymupdf.open() as doc:
                _add_digital_tb_page(
                    doc,
                    entity="Alpha Engineering College",
                    rows=[
                        ("Cash", "50,000.00", ""),
                        ("Corpus", "", "50,000.00"),
                        ("Grand Total", "50,000.00", "50,000.00"),
                    ],
                )
                _add_digital_tb_page(
                    doc,
                    entity="Beta Medical Institute",
                    rows=[
                        ("Bank", "80,000.00", ""),
                        ("Capital Fund", "", "80,000.00"),
                        ("Grand Total", "80,000.00", "80,000.00"),
                    ],
                )
                doc.save(pdf_path)

            triage = triage_pdf(pdf_path)
            self.assertEqual(len(triage.segments), 2)
            self.assertEqual(triage.multi_tb_kind, "multi_entity")
            self.assertEqual(triage.primary_index, 0)
            self.assertIn("Alpha", triage.segments[0].entity_hint or "")
            self.assertIn("Beta", triage.segments[1].entity_hint or "")

    def test_page1_starting_with_brought_forward_sets_fail_closed_flag(self) -> None:
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "truncated_bf.pdf"
            with pymupdf.open() as doc:
                _add_digital_tb_page(
                    doc,
                    entity="Truncated Municipal Corp",
                    rows=[
                        ("Brought Forward", "9,00,000.00", "9,00,000.00"),
                        ("Office Rent", "10,000.00", ""),
                        ("Sundry Creditors", "", "10,000.00"),
                        ("Grand Total", "9,10,000.00", "9,10,000.00"),
                    ],
                )
                doc.save(pdf_path)

            triage = triage_pdf(pdf_path)
            self.assertEqual(len(triage.segments), 1)
            self.assertTrue(triage.primary_segment.starts_with_brought_forward)

    def test_garbled_digital_text_downgrades_to_vision_route(self) -> None:
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "garbled.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=595, height=842)
                page.insert_text((45, 60), "Trial Balance", fontsize=12, fontname="helv")
                page.insert_text((45, 90), "Cash 100.00", fontsize=10, fontname="helv")
                doc.save(pdf_path)

            fake_spans = [{"text": "(cid:12)(cid:14)(cid:19) \ufffd\ufffd\ufffd\ufffd Cash 100.00", "non_ws": 30}]
            with (
                patch("src.ingest.stage_a_triage._collect_digital_spans", return_value=(fake_spans, 30, 0)),
                patch("src.ingest.stage_a_triage._is_digital_page", return_value=True),
            ):
                triage = triage_pdf(pdf_path, max_workers=1)

            self.assertTrue(triage.pages[0].garbled_digital_downgrade)
            self.assertEqual(triage.pages[0].source_kind, "scanned")

    def test_cross_page_wrapped_label_stitching_and_parent_guardrail(self) -> None:
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "cross_page_wrap.pdf"
            with pymupdf.open() as doc:
                # Page 1 ends with "Birth" + amounts, followed by Carried Over footer.
                p1 = doc.new_page(width=595, height=842)
                p1.insert_text((45, 60), "Particulars", fontsize=10, fontname="hebo")
                p1.insert_text((360, 60), "Debit", fontsize=10, fontname="hebo")
                p1.insert_text((470, 60), "Credit", fontsize=10, fontname="hebo")
                p1.insert_text((45, 90), "Birth", fontsize=10, fontname="helv")
                p1.insert_text((360, 90), "1,200.00", fontsize=10, fontname="helv")
                p1.insert_text((45, 115), "Carried Over", fontsize=10, fontname="hebo")
                p1.insert_text((360, 115), "1,200.00", fontsize=10, fontname="hebo")

                # Page 2 has repeated header + Brought Forward + trailing orphan "& Death".
                p2 = doc.new_page(width=595, height=842)
                p2.insert_text((45, 60), "Particulars", fontsize=10, fontname="hebo")
                p2.insert_text((360, 60), "Debit", fontsize=10, fontname="hebo")
                p2.insert_text((470, 60), "Credit", fontsize=10, fontname="hebo")
                p2.insert_text((45, 85), "Brought Forward", fontsize=10, fontname="hebo")
                p2.insert_text((360, 85), "1,200.00", fontsize=10, fontname="hebo")
                p2.insert_text((45, 110), "& Death", fontsize=10, fontname="helv")
                p2.insert_text((45, 135), "Capital Account", fontsize=10, fontname="helv")
                p2.insert_text((470, 135), "1,200.00", fontsize=10, fontname="helv")

                # Page 3 starts with a parent group "Current Assets" followed by deeper-indented child:
                # MUST NOT stitch onto Page 2's "Capital Account".
                p3 = doc.new_page(width=595, height=842)
                p3.insert_text((45, 60), "Particulars", fontsize=10, fontname="hebo")
                p3.insert_text((360, 60), "Debit", fontsize=10, fontname="hebo")
                p3.insert_text((470, 60), "Credit", fontsize=10, fontname="hebo")
                p3.insert_text((45, 90), "Current Assets", fontsize=10, fontname="helv")
                p3.insert_text((75, 115), "Petty Cash", fontsize=10, fontname="helv")
                p3.insert_text((360, 115), "500.00", fontsize=10, fontname="helv")
                doc.save(pdf_path)

            geom = extract_document_geometry(pdf_path)
            stitched = stitch_cross_page_wrapped_labels(geom)

            p1_texts = [r.text for r in stitched.pages[0].rows]
            p2_texts = [r.text for r in stitched.pages[1].rows]
            p3_texts = [r.text for r in stitched.pages[2].rows]

            self.assertTrue(any("Birth & Death" in t for t in p1_texts), p1_texts)
            self.assertFalse(any(t.strip() == "& Death" for t in p2_texts), p2_texts)
            # Parent group on p3 must remain intact and NOT stitched onto p2's Capital Account.
            self.assertFalse(any("Capital Account Current Assets" in t for t in p2_texts), p2_texts)
            self.assertTrue(any("Current Assets" in t for t in p3_texts), p3_texts)


    def test_implausible_ocr_year_does_not_fracture_tb(self) -> None:
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "ocr_year_glitch.pdf"
            with pymupdf.open() as doc:
                _add_digital_tb_page(
                    doc,
                    entity="Test Municipal Board",
                    period="01-04-2017 to 31-03-2018",
                    rows=[("Cash", "10,000.00", ""), ("Bank", "20,000.00", "")],
                )
                _add_digital_tb_page(
                    doc,
                    entity="Test Municipal Board",
                    period="01-04-2017 to 31-03-2618",
                    rows=[("Capital", "", "30,000.00"), ("Grand Total", "30,000.00", "30,000.00")],
                )
                doc.save(pdf_path)

            triage = triage_pdf(pdf_path)
            self.assertEqual(len(triage.segments), 1)
            self.assertEqual(triage.primary_segment.page_numbers, (1, 2))
            self.assertEqual(triage.primary_segment.fy_end, date(2018, 3, 31))

    def test_damaged_repeated_title_is_not_a_new_fund_on_the_last_page(self):
        from src.ingest.stage_a_triage import _detect_page_signals, _segment_pages
        pages = [
            _detect_page_signals(
                ["Regional Board", title, "Particulars Debit Credit", "Cash 100", "Bank 200", "Staff 300"],
                page_number=num, source_kind="scanned", rotation_deg=0, osd_confidence=None,
            )
            for num, title in enumerate(("Tria! Balance", "Tria‘ Balance", "Trial Balance 1-Apr-2023 to 31-Mar-2024"), 1)
        ]
        _, segments = _segment_pages(pages)
        self.assertEqual([s.page_numbers for s in segments], [(1, 2, 3)])
        self.assertEqual(segments[0].fy_end, date(2024, 3, 31))

    def test_fresh_banner_after_bannerless_continuations_splits_multi_fund(self) -> None:
        with TemporaryDirectory() as tmp:
            pdf_path = Path(tmp) / "multi_fund.pdf"
            with pymupdf.open() as doc:
                # Fund 1: p1 banner + p2-p3 bannerless continuations
                _add_digital_tb_page(
                    doc,
                    entity="Gudalur Municipality",
                    period="01-04-2021 to 31-03-2022",
                    rows=[("Cash", "10,000.00", ""), ("Bank", "20,000.00", "")],
                )
                _add_digital_tb_page(
                    doc,
                    entity="",
                    title="",
                    period="",
                    rows=[("Receivables", "5,000.00", ""), ("Payables", "", "5,000.00")],
                )
                _add_digital_tb_page(
                    doc,
                    entity="",
                    title="",
                    period="",
                    rows=[("Capital Fund", "", "30,000.00")],
                )
                # Fund 2: p4 fresh banner + FY
                _add_digital_tb_page(
                    doc,
                    entity="Gudalur Municipality",
                    period="01-04-2021 to 31-03-2022",
                    rows=[("Water Fund Cash", "8,000.00", ""), ("Water Fund Capital", "", "8,000.00")],
                )
                doc.save(pdf_path)

            triage = triage_pdf(pdf_path)
            self.assertEqual(len(triage.segments), 2)
            self.assertEqual(triage.segments[0].page_numbers, (1, 2, 3))
            self.assertEqual(triage.segments[1].page_numbers, (4,))

if __name__ == "__main__":
    unittest.main()
