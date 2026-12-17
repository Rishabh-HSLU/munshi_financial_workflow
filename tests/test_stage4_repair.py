"""Offline tests for Stage 4 surgical Vision crop repair and 4-stage pipeline wiring."""

from __future__ import annotations

from base64 import b64decode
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

from fastapi.testclient import TestClient
from PIL import Image
import pymupdf

from src.ai.gateway import AIResponse, _call_provider, resolve_model_name, use_call_policy
from src.api.main import app
from src.engine.suspense_validator import OpeningDifferenceError
from src.engine.trial_balance import TrialBalance
from src.ingest import (
    MAX_CROPS_PER_FILE,
    stage4_repair,
    Stage4FailureRecord,
    Stage4RepairError,
    ingest_trial_balance,
    rank_flagged_boxes,
    read_pdf_trial_balance,
    render_flagged_box_crop,
    repair_stage4,
)
from src.ingest.stage1_geometry import (
    ColumnBand,
    DocumentGeometry,
    GeoCell,
    GeoRow,
    GeoToken,
    PageGeometry,
    extract_document_geometry,
)
from src.ingest.stage2_schema import ColumnSchema, SchemaMappingError, map_column_schema
from src.ingest.stage3_reconcile import FlaggedBox, Stage3FlagReport, reconcile_stage3


FIXTURES = Path(__file__).parent / "fixtures"


class _SequenceCallPolicy:
    """Offline CallPolicy returning queued per-crop JSON payloads at INR 0."""

    def __init__(self, responses: list[str], *, mock: bool = True, max_output_tokens: int = 1024) -> None:
        self._responses = iter(responses)
        self.mock = mock
        self.max_output_tokens = max_output_tokens
        self.features: list[str] = []
        self.observed: list[str] = []

    def observe_response(self, feature: str, content: str) -> None:
        self.observed.append(content)

    def mock_response(self, feature: str) -> str:
        self.features.append(feature)
        return next(self._responses)

    def before_request(self, model: str, input_rate: Decimal, output_rate: Decimal, exchange_rate: Decimal) -> None:
        return None

    def after_request(self, cost: Decimal | None) -> None:
        return None


def _make_digital_pdf(
    pdf_path: Path,
    rows: list[tuple[str, str, str]],
    *,
    headers: tuple[str, str, str] = ("Particulars", "Debit", "Credit"),
    grand_total: tuple[str, str] | None = None,
    banner: tuple[str, ...] = ("Synthetic Digital Corp", "01-04-2025 to 31-03-2026"),
) -> None:
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        y = 50
        for line in banner:
            page.insert_text((45, y), line, fontsize=11, fontname="helv")
            y += 18
        y += 8
        page.insert_text((45, y), headers[0], fontsize=10, fontname="hebo")
        page.insert_text((350, y), headers[1], fontsize=10, fontname="hebo")
        page.insert_text((460, y), headers[2], fontsize=10, fontname="hebo")
        y += 22
        for label, dr, cr in rows:
            page.insert_text((45, y), label, fontsize=10, fontname="helv")
            if dr:
                page.insert_text((340, y), dr, fontsize=10, fontname="helv")
            if cr:
                page.insert_text((450, y), cr, fontsize=10, fontname="helv")
            y += 18
        if grand_total is not None:
            page.insert_text((45, y), "Grand Total", fontsize=10, fontname="hebo")
            if grand_total[0]:
                page.insert_text((340, y), grand_total[0], fontsize=10, fontname="hebo")
            if grand_total[1]:
                page.insert_text((450, y), grand_total[1], fontsize=10, fontname="hebo")
        doc.save(pdf_path)


def _make_synthetic_scanned_geometry(
    pdf_path: Path,
    row_specs: list[tuple[str, str | None, str | None, float]],
    *,
    grand_total: tuple[str, str] | None = None,
) -> tuple[DocumentGeometry, ColumnSchema]:
    """Create a real multi-row PDF file alongside synthetic low-conf/unparseable Stage 1+2 metadata."""
    _make_digital_pdf(
        pdf_path,
        [(lbl, dr or "", cr or "") for lbl, dr, cr, _ in row_specs],
        grand_total=grand_total,
    )
    geo_rows: list[GeoRow] = []

    def _cell(txt: str, x0: float, y0: float, x1: float, y1: float, band: int, conf: float = 100.0) -> GeoCell:
        tok = GeoToken(txt, x0, y0, x1, y1, conf, "digital")
        return GeoCell(txt, x0, y0, x1, y1, conf, column_band=band, tokens=(tok,))

    geo_rows.append(
        GeoRow(
            1,
            0,
            (45.0, 82.0, 510.0, 96.0),
            (
                _cell("Particulars", 45.0, 82.0, 140.0, 96.0, 0),
                _cell("Debit", 340.0, 82.0, 395.0, 96.0, 1),
                _cell("Credit", 450.0, 82.0, 510.0, 96.0, 2),
            ),
            45.0,
            font_role="bold",
        )
    )
    y = 108.0
    for idx, (lbl, dr, cr, conf) in enumerate(row_specs, start=1):
        cells = [_cell(lbl, 45.0, y, 180.0, y + 12.0, 0, 100.0)]
        if dr is not None:
            cells.append(_cell(dr, 340.0, y, 400.0, y + 12.0, 1, conf))
        if cr is not None:
            cells.append(_cell(cr, 450.0, y, 510.0, y + 12.0, 2, conf))
        geo_rows.append(
            GeoRow(1, idx, (45.0, y, max(c.x1 for c in cells), y + 12.0), tuple(cells), 45.0)
        )
        y += 18.0
    if grand_total is not None:
        idx = len(geo_rows)
        gt_cells = [
            _cell("Grand Total", 45.0, y, 130.0, y + 12.0, 0, 100.0),
            _cell(grand_total[0], 340.0, y, 400.0, y + 12.0, 1, 100.0),
            _cell(grand_total[1], 450.0, y, 510.0, y + 12.0, 2, 100.0),
        ]
        geo_rows.append(
            GeoRow(1, idx, (45.0, y, 510.0, y + 12.0), tuple(gt_cells), 45.0, font_role="bold")
        )

    bands = (
        ColumnBand(0, 45.0, 240.0, 240.0, len(geo_rows), is_numeric=False),
        ColumnBand(1, 330.0, 410.0, 410.0, len(geo_rows), is_numeric=True),
        ColumnBand(2, 440.0, 520.0, 520.0, len(geo_rows), is_numeric=True),
    )
    page = PageGeometry(1, 595.0, 842.0, "digital", None, (), tuple(geo_rows), column_bands=bands)
    geom = DocumentGeometry(pages=(page,), source_path=str(pdf_path), file_format="pdf")
    schema = ColumnSchema(
        table_start=(1, 1),
        header_signature=("Particulars", "Debit", "Credit"),
        layout="closing_pair",
        schema_source="deterministic_fast_path",
        particulars=(45.0, 240.0),
        closing_dr=(330.0, 410.0),
        closing_cr=(440.0, 520.0),
        entity_name="Synthetic Digital Corp",
        fy_start=date(2025, 4, 1),
        fy_end=date(2026, 3, 31),
        header_rows=((1, 0),),
    )
    return geom, schema


def _assert_tight_png_crop(test: unittest.TestCase, data_url: str, *, full_page_height: float) -> None:
    media_type, payload = data_url.split(",", 1)
    test.assertEqual(media_type, "data:image/png;base64")
    png = b64decode(payload, validate=True)
    test.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
    test.assertIn(b"IDAT", png)
    with Image.open(BytesIO(png)) as cropped:
        test.assertGreater(cropped.width, 50)
        test.assertGreater(cropped.height, 20)
        test.assertLess(cropped.height, 0.35 * full_page_height)


class Stage4RepairTests(unittest.TestCase):
    def setUp(self) -> None:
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

    def test_crop_cap_enforcement_ranking_and_tight_crop_strips(self) -> None:
        self.assertEqual(MAX_CROPS_PER_FILE, 5)

        # 1. Deterministic priority ranking order: grand_total -> unparseable/missing_side -> straddle/low_conf -> residual/subtotal/imbalance
        unordered = (
            FlaggedBox("imbalance_suspect", 1, 9, (40.0, 200.0, 500.0, 212.0), "r9", "suspect", conf=80.0),
            FlaggedBox("residual_match", 1, 8, (40.0, 180.0, 500.0, 192.0), "r8", "residual", conf=70.0),
            FlaggedBox("low_confidence", 1, 6, (40.0, 150.0, 500.0, 162.0), "r6", "low conf", conf=25.0),
            FlaggedBox("column_straddle", 1, 5, (40.0, 130.0, 500.0, 142.0), "r5", "straddle", conf=35.0),
            FlaggedBox("unparseable_amount", 1, 4, (40.0, 110.0, 500.0, 122.0), "r4", "bad", conf=95.0),
            FlaggedBox("missing_side", 1, 3, (40.0, 95.0, 500.0, 107.0), "r3", "missing", conf=90.0),
            FlaggedBox("grand_total", 1, 10, (40.0, 220.0, 500.0, 232.0), "GT", "gt", conf=99.0),
        )
        ranked = rank_flagged_boxes(unordered)
        self.assertEqual(
            [b.kind for b in ranked],
            [
                "grand_total",
                "missing_side",
                "unparseable_amount",
                "low_confidence",
                "column_straddle",
                "residual_match",
                "imbalance_suspect",
            ],
        )

        # 2. > 5 mandatory blocker rows fail closed immediately with 0 Vision calls.
        six_blockers_pdf = Path(self.temp.name) / "six_blockers.pdf"
        b_geom, b_schema = _make_synthetic_scanned_geometry(
            six_blockers_pdf,
            [(f"Ledger {i}", "bad??", None, 100.0) for i in range(6)]
            + [("Capital", None, "600.00", 100.0)],
            grand_total=("600.00", "600.00"),
        )
        b_rep = reconcile_stage3(b_geom, b_schema, source_doc_id="six-blockers")
        self.assertIsInstance(b_rep, Stage3FlagReport)
        assert isinstance(b_rep, Stage3FlagReport)
        self.assertEqual(len(b_rep.flagged_boxes), 6)

        with patch("src.ingest.stage4_repair.call_ai", side_effect=AssertionError("Must not call Vision over cap")):
            with self.assertRaises(Stage4RepairError) as ctx:
                repair_stage4(b_geom, b_schema, b_rep)
        self.assertEqual(ctx.exception.crop_count, 0)
        self.assertEqual(ctx.exception.layer, "ingest")
        self.assertIn("MAX_CROPS_PER_FILE", ctx.exception.reason)
        self.assertFalse(self.ledger.exists())

        # 3. 7 imbalance suspects (non-mandatory) never exceed 5 Vision calls and fail closed at crop_count=5.
        seven_suspects_pdf = Path(self.temp.name) / "seven_suspects.pdf"
        s_geom, s_schema = _make_synthetic_scanned_geometry(
            seven_suspects_pdf,
            [(f"Expense {i}", "100.00", None, 100.0) for i in range(7)]
            + [("Capital", None, "650.00", 100.0)],
        )
        s_rep = reconcile_stage3(s_geom, s_schema, source_doc_id="seven-suspects")
        self.assertIsInstance(s_rep, Stage3FlagReport)
        assert isinstance(s_rep, Stage3FlagReport)
        self.assertGreater(len(s_rep.flagged_boxes), MAX_CROPS_PER_FILE)

        seen_images: list[str] = []
        policy = _SequenceCallPolicy([json.dumps({"closing_dr": "100.00"}) for _ in range(7)])
        with use_call_policy(policy), patch("src.ai.gateway._call_provider", wraps=_call_provider) as provider:
            with self.assertRaises(Stage4RepairError) as s_ctx:
                repair_stage4(s_geom, s_schema, s_rep)
            self.assertEqual(provider.call_count, 0)  # CallPolicy mock path used
        self.assertEqual(len(policy.features), 5)
        self.assertEqual(s_ctx.exception.crop_count, 5)
        self.assertLessEqual(s_ctx.exception.crop_count, MAX_CROPS_PER_FILE)
        self.assertEqual(len(s_ctx.exception.failure_record.repair_attempts), 5)

        # Also inspect the actual rendered strip size via render_flagged_box_crop and gateway call_ai.
        crop_bytes = render_flagged_box_crop(s_geom, s_schema, s_rep.flagged_boxes[0])
        with pymupdf.open(seven_suspects_pdf) as doc:
            pix = doc[0].get_pixmap(dpi=200)
            full_h = pix.height
        with Image.open(BytesIO(crop_bytes)) as img:
            self.assertLess(img.height, 0.35 * full_h)

        # 4. 7 boxes where top-ranked Grand Total + unparseable box resolve tie-out in <= 5 crops.
        mixed_pdf = Path(self.temp.name) / "mixed_seven.pdf"
        m_geom, m_schema = _make_synthetic_scanned_geometry(
            mixed_pdf,
            [
                ("Cash", "500.00", None, 100.0),
                ("Bank", "oops", None, 100.0),
                ("Capital", None, "1000.00", 100.0),
            ],
            grand_total=("bad_gt", "1000.00"),
        )
        m_rep = reconcile_stage3(m_geom, m_schema, source_doc_id="mixed-seven")
        self.assertIsInstance(m_rep, Stage3FlagReport)
        assert isinstance(m_rep, Stage3FlagReport)
        # Inject extra lower-priority imbalance_suspect boxes into a synthetic Stage3FlagReport (>5 total boxes).
        padded_boxes = m_rep.flagged_boxes + tuple(
            FlaggedBox("imbalance_suspect", 1, 10 + i, (45.0, 200.0 + i * 18, 510.0, 212.0 + i * 18), f"pad {i}", "pad")
            for i in range(5)
        )
        padded_rep = Stage3FlagReport(
            source_doc_id=m_rep.source_doc_id,
            debit_sum=m_rep.debit_sum,
            credit_sum=m_rep.credit_sum,
            debit_minus_credit=m_rep.debit_minus_credit,
            printed_grand_total=m_rep.printed_grand_total,
            debit_minus_printed=m_rep.debit_minus_printed,
            credit_minus_printed=m_rep.credit_minus_printed,
            residual=m_rep.residual,
            flagged_boxes=padded_boxes,
            candidate_lines=m_rep.candidate_lines,
            table_end=m_rep.table_end,
            rejection_reason=m_rep.rejection_reason,
            entity_name=m_rep.entity_name,
            fy_start=m_rep.fy_start,
            fy_end=m_rep.fy_end,
        )

        def capture_ai(messages, **kwargs):
            for part in messages[0]["content"]:
                if part["type"] == "image_url":
                    seen_images.append(part["image_url"]["url"])
            idx = len(seen_images)
            reply = (
                json.dumps({"closing_dr": "1000.00", "closing_cr": "1000.00"})
                if idx == 1
                else json.dumps({"closing_dr": "500.00", "closing_cr": None})
            )
            kwargs["validate_response"](reply)
            return AIResponse(reply, "command-a-vision-07-2025", 0, 0)

        with patch("src.ingest.stage4_repair.call_ai", side_effect=capture_ai) as patched_ai:
            repaired_tb = repair_stage4(m_geom, m_schema, padded_rep)
        self.assertEqual(patched_ai.call_count, 2)
        self.assertEqual(len(seen_images), 2)
        for url in seen_images:
            _assert_tight_png_crop(self, url, full_page_height=full_h)
        self.assertEqual(sum((l.current_year_debit for l in repaired_tb.lines), Decimal(0)), Decimal("1000.00"))

    def test_residual_first_crop_ranking_and_low_confidence_suspects(self) -> None:
        # 1. Largest Grand-Total/subtotal residual ranks first, even when its kind tier is lower.
        boxes = (
            FlaggedBox("imbalance_suspect", 1, 9, (40.0, 200.0, 500.0, 212.0), "r9", "suspect", residual=Decimal("100.00"), conf=80.0),
            FlaggedBox("subtotal_mismatch", 1, 8, (40.0, 180.0, 500.0, 192.0), "r8", "sub", residual=Decimal("900.00"), conf=70.0),
            FlaggedBox("low_confidence", 1, 6, (40.0, 150.0, 500.0, 162.0), "r6", "low", residual=Decimal("900.00"), conf=25.0),
            FlaggedBox("unparseable_amount", 1, 4, (40.0, 110.0, 500.0, 122.0), "r4", "bad", residual=Decimal("100.00"), conf=95.0),
            FlaggedBox("grand_total", 1, 10, (40.0, 220.0, 500.0, 232.0), "GT", "gt", residual=Decimal("50.00"), conf=99.0),
        )
        ranked = rank_flagged_boxes(boxes)
        self.assertEqual(
            [box.kind for box in ranked],
            ["low_confidence", "subtotal_mismatch", "unparseable_amount", "imbalance_suspect", "grand_total"],
        )
        self.assertEqual([box.residual for box in ranked[:2]], [Decimal("900.00"), Decimal("900.00")])

        # 2. Low-confidence suspects are ranked but do not exceed the mandatory-blocker budget, so
        #    the crop loop still attempts the five largest-residual suspects and fails closed after.
        low_conf_pdf = Path(self.temp.name) / "six_low_conf.pdf"
        lc_geom, lc_schema = _make_synthetic_scanned_geometry(
            low_conf_pdf,
            [(f"Expense {i}", "10.00", None, 20.0) for i in range(6)] + [("Capital", None, "100.00", 100.0)],
        )
        lc_rep = reconcile_stage3(lc_geom, lc_schema, source_doc_id="six-low-conf")
        self.assertIsInstance(lc_rep, Stage3FlagReport)
        assert isinstance(lc_rep, Stage3FlagReport)
        self.assertGreaterEqual(len(lc_rep.flagged_boxes), 6)
        self.assertTrue(all(box.kind == "low_confidence" for box in lc_rep.flagged_boxes))

        policy = _SequenceCallPolicy([json.dumps({"closing_dr": "10.00"}) for _ in range(7)])
        with use_call_policy(policy), self.assertRaises(Stage4RepairError) as ctx:
            repair_stage4(lc_geom, lc_schema, lc_rep)
        self.assertEqual(ctx.exception.crop_count, 5)
        self.assertEqual(len(ctx.exception.failure_record.repair_attempts), 5)

    def test_mocked_vision_crop_repair_on_real_scanned_pdfs_and_offline_cache(self) -> None:
        # Verify active gateway vision model resolution (never unverified IDs).
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(resolve_model_name("F3", mock=False), "command-a-vision-07-2025")

        # 1. Real scanned PDF 1: NAPC (1 Grand Total FlaggedBox repaired via 1 crop through real gateway + AI_MOCK_RESPONSE)
        napc_pdf = FIXTURES / "backtest/napc_radiance_llp/trial_balance.pdf"
        crop_cache_dir = Path(self.temp.name) / "crop_cache"
        with patch.dict(
            os.environ,
            {"AI_MOCK_RESPONSE": json.dumps({"closing_dr": "10,79,888.32", "closing_cr": "10,79,888.32"})},
        ):
            with patch("src.ai.gateway._call_provider", wraps=_call_provider) as provider:
                napc_tb = ingest_trial_balance(
                    napc_pdf,
                    source_doc_id="napc-stage4",
                    user_id="ca-reviewer",
                    crop_cache_dir=crop_cache_dir,
                )
        provider.assert_called_once()
        self.assertTrue(provider.call_args.kwargs["mock"])
        self.assertEqual(provider.call_args.kwargs["response_format"], {"type": "json_object"})
        sent_parts = provider.call_args.args[0][0]["content"]
        image_parts = [p["image_url"]["url"] for p in sent_parts if p["type"] == "image_url"]
        self.assertEqual(len(image_parts), 1)
        napc_geom = extract_document_geometry(napc_pdf)
        _assert_tight_png_crop(self, image_parts[0], full_page_height=napc_geom.pages[0].height)

        self.assertIsInstance(napc_tb, TrialBalance)
        self.assertEqual(sum((l.current_year_debit for l in napc_tb.lines), Decimal(0)), Decimal("1079888.32"))
        self.assertEqual(sum((l.current_year_credit for l in napc_tb.lines), Decimal(0)), Decimal("1079888.32"))

        # Repeat with populated crop cache -> zero AI/gateway calls!
        with patch("src.ingest.stage4_repair.call_ai", side_effect=AssertionError("Crop cache hit must not call AI")):
            napc_cached = ingest_trial_balance(
                napc_pdf,
                source_doc_id="napc-stage4-cached",
                user_id="ca-reviewer",
                crop_cache_dir=crop_cache_dir,
            )
        self.assertEqual(
            [(l.account_name, l.current_year_debit, l.current_year_credit) for l in napc_cached.lines],
            [(l.account_name, l.current_year_debit, l.current_year_credit) for l in napc_tb.lines],
        )

        # 2. Real scanned PDF 2: Picard (3 FlaggedBoxes -> 2 crops repair rows 6 & 17, resolving subtotal mismatch on row 8)
        picard_pdf = FIXTURES / "backtest/picard_angst_pvt_ltd/trial_balance.pdf"
        picard_policy = _SequenceCallPolicy([
            json.dumps({"closing_signed": "7000000.00 Cr"}),
            json.dumps({"closing_signed": "106641.00 Cr"}),
        ])
        with use_call_policy(picard_policy):
            picard_tb = ingest_trial_balance(
                picard_pdf,
                source_doc_id="picard-stage4",
                user_id="ca-reviewer",
            )
        self.assertEqual(picard_policy.features, ["F3", "F3"])
        self.assertEqual(len(picard_tb.lines), 13)
        self.assertEqual(sum((l.current_year_debit for l in picard_tb.lines), Decimal(0)), Decimal("9180813.00"))
        self.assertEqual(sum((l.current_year_credit for l in picard_tb.lines), Decimal(0)), Decimal("9180813.00"))

        rows = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r["feature"] == "F3" and r["status"] == "success" and r["inr_cost"] == "0" for r in rows))

        # 3. Synthetic column_straddle repair via Stage 4
        straddle_pdf = Path(self.temp.name) / "straddle.pdf"
        _make_digital_pdf(
            straddle_pdf,
            [("Cash", "250.00", ""), ("Capital", "", "250.00")],
        )
        base_geom = extract_document_geometry(straddle_pdf)
        base_schema = map_column_schema(base_geom, allow_ai=False)
        straddle_cell = GeoCell("250.00", 390.0, 110.0, 480.0, 122.0, 20.0, column_band=1)
        old_row = base_geom.pages[0].rows[3]  # Cash row
        broken_row = GeoRow(
            1,
            old_row.row_index,
            (old_row.bbox[0], old_row.bbox[1], 480.0, old_row.bbox[3]),
            (old_row.cells[0], straddle_cell),
            old_row.indent_x,
        )
        straddle_rows = tuple(broken_row if r.row_index == old_row.row_index else r for r in base_geom.pages[0].rows)
        straddle_page = PageGeometry(
            1,
            base_geom.pages[0].width,
            base_geom.pages[0].height,
            "digital",
            None,
            (),
            straddle_rows,
            column_bands=base_geom.pages[0].column_bands,
        )
        straddle_geom = DocumentGeometry(pages=(straddle_page,), source_path=str(straddle_pdf), file_format="pdf")
        straddle_rep = reconcile_stage3(straddle_geom, base_schema, source_doc_id="straddle-doc")
        self.assertIsInstance(straddle_rep, Stage3FlagReport)
        assert isinstance(straddle_rep, Stage3FlagReport)
        self.assertTrue(any(box.kind in {"column_straddle", "low_confidence"} for box in straddle_rep.flagged_boxes))
        with patch.dict(os.environ, {"AI_MOCK_RESPONSE": json.dumps({"closing_dr": "250.00", "closing_cr": None})}):
            fixed_straddle = repair_stage4(straddle_geom, base_schema, straddle_rep)
        self.assertEqual(sum((l.current_year_debit for l in fixed_straddle.lines), Decimal(0)), Decimal("250.00"))

    def test_fail_closed_validation_opening_difference_and_structured_failure_log(self) -> None:
        bad_pdf = Path(self.temp.name) / "unparseable.pdf"
        geom, schema = _make_synthetic_scanned_geometry(
            bad_pdf,
            [
                ("Cash", "10O.00", None, 100.0),
                ("Capital", None, "100.00", 100.0),
            ],
            grand_total=("100.00", "100.00"),
        )
        rep = reconcile_stage3(geom, schema, source_doc_id="fail-closed-doc")
        self.assertIsInstance(rep, Stage3FlagReport)
        assert isinstance(rep, Stage3FlagReport)

        cache: dict[str, object] = {}
        invalid_payloads = [
            "not json at all",
            '{"closing_dr": "100.00", "closing_dr": "200.00"}',
            "[]",
            json.dumps({"rows": [{"account_name": "Cash", "debit": "100", "credit": "0"}]}),
            json.dumps({"page_number": 1, "row_index": 99, "closing_dr": "100.00"}),
            json.dumps({"closing_dr": 100.0, "closing_cr": None}),
            json.dumps({"closing_dr": "1e2", "closing_cr": None}),
            json.dumps({"closing_dr": "NaN", "closing_cr": None}),
            json.dumps({"closing_dr": "100.00 Cr", "closing_cr": None}),
        ]
        log_path = Path(self.temp.name) / "stage4_failures.jsonl"
        for idx, raw in enumerate(invalid_payloads):
            with self.subTest(case=idx), patch.dict(os.environ, {"AI_MOCK_RESPONSE": raw}):
                with self.assertRaises(Stage4RepairError) as ctx:
                    repair_stage4(geom, schema, rep, cache=cache, failure_log_path=log_path)
                rec = ctx.exception.failure_record
                self.assertIsInstance(rec, Stage4FailureRecord)
                self.assertEqual(rec.stage, "stage4")
                self.assertIn(rec.layer, {"ingest", "ai"})
                self.assertEqual(rec.nature, "probabilistic_miss")
                self.assertEqual(rec.crop_count, 1)
                self.assertLessEqual(rec.crop_count, MAX_CROPS_PER_FILE)
        # Invalid Vision outputs must never be cached.
        self.assertEqual(cache, {})
        logged = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(logged), len(invalid_payloads))
        self.assertEqual(
            {
                "source_doc_id",
                "stage",
                "layer",
                "nature",
                "reason",
                "crop_count",
                "flagged_boxes",
                "debit_sum",
                "credit_sum",
                "debit_minus_credit",
                "printed_grand_total",
                "debit_minus_printed",
                "credit_minus_printed",
                "repair_attempts",
                "rejection_reason",
            },
            set(logged[0].keys()),
        )

        # Vision revealing Difference in Opening Balances must propagate OpeningDifferenceError (hard boundary).
        with patch.dict(
            os.environ,
            {"AI_MOCK_RESPONSE": json.dumps({"particulars": "Difference in Opening Balances", "closing_dr": "100.00"})},
        ):
            with self.assertRaises(OpeningDifferenceError):
                repair_stage4(geom, schema, rep)

        # Vision returning parseable but still unbalanced value fails closed with exact discrepancy sums.
        with use_call_policy(_SequenceCallPolicy([
            json.dumps({"closing_dr": "99.00", "closing_cr": None}), "invalid JSON",
        ])):
            with self.assertRaises(Stage4RepairError) as u_ctx:
                repair_stage4(geom, schema, rep)
        u_rec = u_ctx.exception.failure_record
        self.assertEqual(u_rec.debit_sum, "99.00")
        self.assertEqual(u_rec.credit_sum, "100.00")
        self.assertEqual(u_rec.debit_minus_credit, "-1.00")
        self.assertEqual(u_rec.printed_grand_total, {"debit": "100.00", "credit": "100.00"})
        self.assertEqual(u_rec.debit_minus_printed, "-1.00")
        self.assertEqual(u_rec.credit_minus_printed, "0.00")

        # signed_closing rejects missing Dr/Cr tag from Vision crop.
        signed_pdf = Path(self.temp.name) / "signed.pdf"
        _make_digital_pdf(
            signed_pdf,
            [("Cash", "100.00 Dr", ""), ("Capital", "100.00 Cr", "")],
            headers=("Particulars", "Closing Balance", ""),
        )
        s_geom = extract_document_geometry(signed_pdf)
        s_schema = ColumnSchema(
            table_start=(1, 3),
            header_signature=("Particulars", "Closing Balance"),
            layout="signed_closing",
            schema_source="deterministic_fast_path",
            particulars=(45.0, 200.0),
            closing_signed=(330.0, 420.0),
            entity_name="Signed Corp",
            fy_start=date(2025, 4, 1),
            fy_end=date(2026, 3, 31),
            header_rows=((1, 2),),
        )
        s_box = FlaggedBox("missing_side", 1, 4, s_geom.pages[0].rows[4].bbox, "100.00", "missing side", column_role="closing_signed")
        s_rep = Stage3FlagReport(
            source_doc_id="signed-doc",
            debit_sum=Decimal("100.00"),
            credit_sum=Decimal("0"),
            debit_minus_credit=Decimal("100.00"),
            printed_grand_total=None,
            debit_minus_printed=None,
            credit_minus_printed=None,
            residual=Decimal("100.00"),
            flagged_boxes=(s_box,),
            candidate_lines=(),
            table_end=None,
            rejection_reason="missing side",
            entity_name="Signed Corp",
            fy_start=date(2025, 4, 1),
            fy_end=date(2026, 3, 31),
        )
        with patch.dict(os.environ, {"AI_MOCK_RESPONSE": json.dumps({"closing_signed": "100.00"})}):
            with self.assertRaises(Stage4RepairError):
                repair_stage4(s_geom, s_schema, s_rep)

    def test_end_to_end_4stage_wiring_via_api_and_ingest_entry_points(self) -> None:
        client = TestClient(app)

        # 1. Clean Excel, .xls, and digital PDF pass at INR 0 with zero AI calls via unified pipeline & POST /ingest.
        for path in (
            FIXTURES / "indian_trial_balance.xlsx",
            FIXTURES / "legacy_trial_balance.xls",
            FIXTURES / "multipage_trial_balance.pdf",
            FIXTURES / "backtest/raw/isai_ragam_multipage_tb.pdf",
        ):
            with self.subTest(clean=path.name):
                tb = ingest_trial_balance(path, source_doc_id=path.name, financial_year_start=date(2025, 4, 1), financial_year_end=date(2026, 3, 31))
                self.assertGreater(len(tb.lines), 0)
                r = client.post("/ingest", files={"file": (path.name, path.read_bytes())}, data={"user_id": "ca-1"})
                self.assertEqual(r.status_code, 200, r.text)
        self.assertFalse(self.ledger.exists())

        # 2. Scanned PDF needing 1 Vision crop succeeds cleanly via read_pdf_trial_balance and POST /ingest (HTTP 200).
        napc_pdf = FIXTURES / "backtest/napc_radiance_llp/trial_balance.pdf"
        with patch.dict(
            os.environ,
            {"AI_MOCK_RESPONSE": json.dumps({"closing_dr": "10,79,888.32", "closing_cr": "10,79,888.32"})},
        ):
            tb_via_reader = read_pdf_trial_balance(
                napc_pdf,
                source_doc_id="napc-reader",
                user_id="ca-1",
                financial_year_start=date(2021, 4, 1),
                financial_year_end=date(2022, 3, 31),
            )
            self.assertEqual(sum((l.current_year_debit for l in tb_via_reader.lines), Decimal(0)), Decimal("1079888.32"))

            resp_ok = client.post(
                "/ingest",
                files={"file": ("napc.pdf", napc_pdf.read_bytes(), "application/pdf")},
                data={"user_id": "ca-1"},
            )
            self.assertEqual(resp_ok.status_code, 200, resp_ok.text)
            self.assertEqual(
                sum((Decimal(line["current_year_debit"]) for line in resp_ok.json()["lines"]), Decimal(0)),
                Decimal("1079888.32"),
            )

        # 3. Unrepairable PDF fails closed at POST /ingest with HTTP 422 and structured Stage 4 diagnostics.
        unrepairable_pdf = Path(self.temp.name) / "api_fail.pdf"
        _make_digital_pdf(
            unrepairable_pdf,
            [("Cash", "100.00", ""), ("Capital", "", "90.00")],
            grand_total=("100.00", "100.00"),
        )
        with patch.dict(
            os.environ,
            {"AI_MOCK_RESPONSE": json.dumps({"closing_dr": "100.00", "closing_cr": "100.00"})},
        ):
            resp_422 = client.post(
                "/ingest",
                files={"file": ("api_fail.pdf", unrepairable_pdf.read_bytes(), "application/pdf")},
                data={"user_id": "ca-1"},
            )
        self.assertEqual(resp_422.status_code, 422, resp_422.text)
        body = resp_422.json()
        self.assertIsInstance(body["detail"], str)
        self.assertEqual(body["stage"], "stage4")
        self.assertEqual(body["layer"], "ingest")
        self.assertEqual(body["nature"], "probabilistic_miss")
        self.assertLessEqual(body["crop_count"], MAX_CROPS_PER_FILE)
        self.assertTrue(body["flagged_boxes"])
        self.assertEqual(body["debit_sum"], "100.00")
        self.assertEqual(body["credit_sum"], "90.00")
        self.assertEqual(body["debit_minus_credit"], "10.00")
        self.assertIn("Stage 4", body["detail"])

        # 4. OpeningDifferenceError from Stage 4 Vision rejects with HTTP 422 at POST /ingest.
        od_pdf = Path(self.temp.name) / "api_od.pdf"
        _make_digital_pdf(od_pdf, [("Cash", "100.00", ""), ("Capital", "", "90.00")])
        with patch.dict(
            os.environ,
            {"AI_MOCK_RESPONSE": json.dumps({"particulars": "Difference in Opening Balances", "closing_dr": "100.00"})},
        ):
            resp_od = client.post(
                "/ingest",
                files={"file": ("api_od.pdf", od_pdf.read_bytes(), "application/pdf")},
                data={"user_id": "ca-1"},
            )
        self.assertEqual(resp_od.status_code, 422, resp_od.text)
        self.assertIn("Opening Balances", resp_od.json()["detail"])

    def test_blocked_socket_zero_rupee_execution_and_live_vision_envelope(self) -> None:
        def blocked(*_args, **_kwargs):
            raise AssertionError("Network/socket access is strictly forbidden during offline Stage 4 tests")

        napc_pdf = FIXTURES / "backtest/napc_radiance_llp/trial_balance.pdf"
        cache: dict[str, object] = {}

        with (
            patch.object(urllib.request, "urlopen", side_effect=blocked),
            patch.object(socket, "create_connection", side_effect=blocked),
            patch.object(socket.socket, "connect", side_effect=blocked),
        ):
            # Clean Excel + digital PDF at INR 0
            tb_xlsx = ingest_trial_balance(FIXTURES / "indian_trial_balance.xlsx")
            tb_pdf = ingest_trial_balance(
                FIXTURES / "multipage_trial_balance.pdf",
                financial_year_start=date(2025, 4, 1),
                financial_year_end=date(2026, 3, 31),
            )
            self.assertGreater(len(tb_xlsx.lines), 0)
            self.assertEqual(len(tb_pdf.lines), 2)
            self.assertFalse(self.ledger.exists())

            # Mocked Vision repair + cache hit at INR 0
            with patch.dict(
                os.environ,
                {"AI_MOCK_RESPONSE": json.dumps({"closing_dr": "10,79,888.32", "closing_cr": "10,79,888.32"})},
            ):
                repaired = ingest_trial_balance(napc_pdf, user_id="offline", crop_cache=cache)
            self.assertEqual(len(repaired.lines), 6)

            cached = ingest_trial_balance(napc_pdf, user_id="offline", crop_cache=cache, allow_ai=False)
            self.assertEqual(len(cached.lines), 6)

            # Fail-closed rejection at INR 0
            with patch.dict(os.environ, {"AI_MOCK_RESPONSE": json.dumps({"closing_dr": "bad"})}):
                with self.assertRaises(Stage4RepairError):
                    ingest_trial_balance(napc_pdf, user_id="offline")

        rows = [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(Decimal(r["inr_cost"]) == Decimal("0") for r in rows))
        self.assertEqual([r["status"] for r in rows], ["success", "failure"])

        # Verify live-mode Vision gateway envelope uses verified command-a-vision-07-2025 and json_object.
        completion = {
            "model": "command-a-vision-07-2025",
            "choices": [{"message": {"content": json.dumps({"closing_dr": "10,79,888.32", "closing_cr": "10,79,888.32"})}}],
            "usage": {"prompt_tokens": 400, "completion_tokens": 50},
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
            "AI_MODEL_F3": "command-a-vision-07-2025",
            # Keep the mocked Vision envelope on the gateway path even when the
            # shell exports a LlamaParse key or backend.
            "LLAMA_CLOUD_API_KEY": "",
            "PDF_OCR_BACKEND": "none",
            "USD_TO_INR_RATE": "85.00",
        }
        with patch.dict(os.environ, live_env), patch("src.ai.gateway.urllib.request.urlopen", return_value=FakeResp()) as req:
            live_tb = read_pdf_trial_balance(
                napc_pdf, source_doc_id="offline-live-envelope", user_id="offline-live-envelope",
                scanned_tally_layout="closing_pair", on_text_extracted=lambda pages: None,
            )
        self.assertEqual(sum((l.current_year_debit for l in live_tb.lines), Decimal(0)), Decimal("1079888.32"))
        body = json.loads(req.call_args.args[0].data)
        self.assertEqual(body["model"], "command-a-vision-07-2025")
        self.assertEqual(body["response_format"], {"type": "json_object"})
        user_content = body["messages"][0]["content"]
        self.assertEqual([p["type"] for p in user_content], ["text", "image_url"])
        napc_geom = extract_document_geometry(napc_pdf)
        _assert_tight_png_crop(self, user_content[1]["image_url"]["url"], full_page_height=napc_geom.pages[0].height)

    def test_table_ocr_fail_closed_raises_stage4_error_without_type_error(self) -> None:
        from src.ai.table_ocr import TableOCRError

        sample_pdf = FIXTURES / "multipage_trial_balance.pdf"
        log_path = Path(self.temp.name) / "table_ocr_failures.jsonl"
        unbalanced_html = (
            "<table>"
            "<tr><th>Particulars</th><th>Debit</th><th>Credit</th></tr>"
            "<tr><td>Cash</td><td>100.00</td><td>0.00</td></tr>"
            "<tr><td>Capital</td><td>0.00</td><td>90.00</td></tr>"
            "<tr><td>Grand Total</td><td>100.00</td><td>100.00</td></tr>"
            "</table>"
        )
        # Case 1: Table-OCR returns an unbalanced HTML table -> Stage3FlagReport -> _fail_closed raises Stage4RepairError.
        real_map = map_column_schema
        call_count = {"n": 0}

        def map_side_effect(*args, **kwargs):
            call_count["n"] += 1
            if call_count["n"] == 1:
                raise SchemaMappingError("force table-ocr")
            return real_map(*args, **kwargs)

        with (
            patch("src.ingest.stage4_repair.table_ocr_enabled", return_value=True),
            patch("src.ingest.stage4_repair.parse_pdf_tables", return_value=[(1, unbalanced_html)]),
            patch("src.ingest.stage4_repair.map_column_schema", side_effect=map_side_effect),
        ):
            with self.assertRaises(Stage4RepairError) as ctx1:
                ingest_trial_balance(
                    sample_pdf,
                    source_doc_id="ocr-unbalanced",
                    financial_year_start=date(2025, 4, 1),
                    financial_year_end=date(2026, 3, 31),
                    failure_log_path=log_path,
                )
        rec1 = ctx1.exception.failure_record
        self.assertEqual(rec1.layer, "ai")
        self.assertEqual(rec1.nature, "probabilistic_miss")
        self.assertEqual(rec1.crop_count, 0)
        self.assertEqual(rec1.debit_sum, "100.00")
        self.assertEqual(rec1.credit_sum, "90.00")
        self.assertIn("Table-OCR extracted grid failed", rec1.rejection_reason)

        # Case 2: parse_pdf_tables raises TableOCRError -> _fail_closed raises Stage4RepairError cleanly.
        with (
            patch("src.ingest.stage4_repair.table_ocr_enabled", return_value=True),
            patch("src.ingest.stage4_repair.parse_pdf_tables", side_effect=TableOCRError("upstream 502")),
            patch("src.ingest.stage4_repair.map_column_schema", side_effect=SchemaMappingError("force table-ocr")),
        ):
            with self.assertRaises(Stage4RepairError) as ctx2:
                ingest_trial_balance(
                    sample_pdf,
                    source_doc_id="ocr-error",
                    financial_year_start=date(2025, 4, 1),
                    financial_year_end=date(2026, 3, 31),
                    failure_log_path=log_path,
                )
        rec2 = ctx2.exception.failure_record
        self.assertEqual(rec2.layer, "ai")
        self.assertIn("upstream 502", rec2.rejection_reason)
        self.assertEqual(len(log_path.read_text(encoding="utf-8").splitlines()), 2)


class DefaultStageBExtractorTests(unittest.TestCase):
    """Stage B defaults to Datalab when keyed, unless explicitly overridden."""

    def test_explicit_override_wins(self):
        with patch.dict(
            os.environ,
            {"STAGE_B_EXTRACTOR": "gemini-3.5-flash-lite", "DATALAB_API_KEY": "dl-key"},
            clear=True,
        ):
            self.assertEqual(stage4_repair._default_stage_b_extractor(), "gemini-3.5-flash-lite")

    def test_datalab_key_selects_datalab_auto(self):
        with patch.dict(os.environ, {"DATALAB_API_KEY": "dl-key"}, clear=True):
            self.assertEqual(stage4_repair._default_stage_b_extractor(), "datalab-auto")

    def test_without_datalab_key_falls_back_to_auto(self):
        with patch.dict(os.environ, {"DATALAB_API_KEY": "   "}, clear=True):
            self.assertEqual(stage4_repair._default_stage_b_extractor(), "auto")


if __name__ == "__main__":
    unittest.main()
