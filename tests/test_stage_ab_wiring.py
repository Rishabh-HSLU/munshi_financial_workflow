"""Offline unit tests for Stage A + Stage B wiring in ingest_trial_balance (₹0)."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import os
import unittest
from unittest.mock import patch

from src.engine.suspense_validator import OpeningDifferenceError
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader
from src.ingest import stage4_repair
from src.ingest.stage1_geometry import DocumentGeometry, PageGeometry
from types import SimpleNamespace
from src.ingest.stage4_vision_extractors import PageExtractionResult, SegmentExtractionResult
from src.ingest.stage_a_triage import DocumentTriage, PageTriage, TBSegment
from src.ingest.stage_b_solver import ExtractedRow, ExtractedTable


def _make_page(num: int, *, src: str = "digital", role: str = "TB_START", bf: bool = False) -> PageTriage:
    return PageTriage(
        page_number=num,
        source_kind=src,  # type: ignore[arg-type]
        rotation_deg=0,
        osd_confidence=None,
        role=role,  # type: ignore[arg-type]
        entity_hint="Wired Corp",
        fy_start=date(2024, 4, 1),
        fy_end=date(2025, 3, 31),
        has_tb_title=True,
        has_tb_headers=True,
        has_grand_total=True,
        has_carried_forward=False,
        starts_with_brought_forward=bf,
        numeric_row_count=4,
    )


def _sample_tb(doc_id: str = "wired.pdf") -> TrialBalance:
    ts = datetime(2025, 4, 1, tzinfo=timezone.utc)
    return TrialBalance(
        header=TrialBalanceHeader(
            entity_name="Wired Corp",
            financial_year_start=date(2024, 4, 1),
            financial_year_end=date(2025, 3, 31),
        ),
        lines=(
            LedgerAccountLine("Cash", Decimal("100.00"), Decimal("0"), source_doc_id=doc_id, timestamp=ts),
            LedgerAccountLine("Capital", Decimal("0"), Decimal("100.00"), source_doc_id=doc_id, timestamp=ts),
        ),
    )


class StageABWiringTests(unittest.TestCase):
    def test_digital_segment_uses_zero_cost_sliced_fast_path(self) -> None:
        p1 = _make_page(1, src="digital")
        p2 = _make_page(2, src="digital", role="NON_TB_STATEMENT")
        triage = DocumentTriage(
            source_path="digital.pdf",
            total_pages=2,
            pages=(p1, p2),
            segments=(
                TBSegment(
                    segment_index=0,
                    page_numbers=(1,),
                    pages=(p1,),
                    entity_hint="Wired Corp",
                    fy_start=date(2024, 4, 1),
                    fy_end=date(2025, 3, 31),
                    has_grand_total=True,
                    starts_with_brought_forward=False,
                    route="digital_deterministic",
                ),
            ),
            primary_index=0,
            multi_tb_kind="single",
        )
        geo = DocumentGeometry(
            source_path="digital.pdf",
            pages=(
                PageGeometry(page_number=1, width=600.0, height=800.0, dpi=72, source_kind="digital", tokens=(), rows=()),
                PageGeometry(page_number=2, width=600.0, height=800.0, dpi=72, source_kind="digital", tokens=(), rows=()),
            ),
        )
        seen_pages: list[tuple[int, ...]] = []

        def fake_schema(g, **kwargs):
            seen_pages.append(tuple(p.page_number for p in g.pages))
            self.assertFalse(kwargs.get("allow_ai"))
            return SimpleNamespace(metadata={})

        meta: dict[str, object] = {}
        with (
            patch.object(stage4_repair, "triage_pdf", return_value=triage),
            patch.object(stage4_repair, "extract_document_geometry", return_value=geo),
            patch.object(stage4_repair, "map_column_schema", side_effect=fake_schema),
            patch.object(stage4_repair, "reconcile_stage3", return_value=_sample_tb("digital.pdf")),
            patch.object(stage4_repair, "extract_segment_with_vision") as mock_vision,
        ):
            tb = stage4_repair.ingest_trial_balance("digital.pdf", inference_metadata=meta)

        self.assertEqual(len(tb.lines), 2)
        self.assertEqual(seen_pages, [(1,)])  # Page 2 (NON_TB_STATEMENT) was sliced out!
        mock_vision.assert_not_called()
        self.assertIn("stage_a", meta)

    def test_truncated_brought_forward_fails_closed_at_zero_cost(self) -> None:
        p1 = _make_page(1, src="scanned", bf=True)
        triage = DocumentTriage(
            source_path="TB013.pdf",
            total_pages=1,
            pages=(p1,),
            segments=(
                TBSegment(
                    segment_index=0,
                    page_numbers=(1,),
                    pages=(p1,),
                    entity_hint="Truncated Corp",
                    fy_start=date(2024, 4, 1),
                    fy_end=date(2025, 3, 31),
                    has_grand_total=True,
                    starts_with_brought_forward=True,
                    route="vision_stage_b",
                ),
            ),
            primary_index=0,
            multi_tb_kind="single",
        )
        with (
            patch.object(stage4_repair, "triage_pdf", return_value=triage),
            patch.object(stage4_repair, "extract_segment_with_vision") as mock_vision,
            patch.object(stage4_repair, "extract_document_geometry") as mock_geo,
        ):
            with self.assertRaises(stage4_repair.Stage4RepairError) as ctx:
                stage4_repair.ingest_trial_balance("TB013.pdf")
        self.assertIn("Brought Forward", str(ctx.exception))
        mock_vision.assert_not_called()
        mock_geo.assert_not_called()

    def test_scanned_segment_routes_to_stage_b_vision_and_solver(self) -> None:
        p1 = _make_page(1, src="scanned")
        triage = DocumentTriage(
            source_path="TB004.pdf",
            total_pages=1,
            pages=(p1,),
            segments=(
                TBSegment(
                    segment_index=0,
                    page_numbers=(1,),
                    pages=(p1,),
                    entity_hint="Scanned Corp",
                    fy_start=date(2024, 4, 1),
                    fy_end=date(2025, 3, 31),
                    has_grand_total=True,
                    starts_with_brought_forward=False,
                    route="vision_stage_b",
                ),
            ),
            primary_index=0,
            multi_tb_kind="single",
        )
        fake_seg_res = SegmentExtractionResult(
            table=ExtractedTable(
                entity_name="Scanned Corp",
                fy_start=date(2024, 4, 1),
                fy_end=date(2025, 3, 31),
                rows=(
                    ExtractedRow("Cash", closing_dr="250.00"),
                    ExtractedRow("Capital", closing_cr="250.00"),
                ),
            ),
            pages=(PageExtractionResult(page_number=1, rows=()),),
            extractor_name="gemini-3.5-flash-lite",
            model_name="gemini-3.5-flash-lite",
            total_input_tokens=100,
            total_output_tokens=50,
            total_latency_s=1.2,
        )
        meta: dict[str, object] = {}
        with (
            patch.dict(os.environ, {"AI_PROVIDER": "live", "STAGE_B_EXTRACTOR": "gemini-3.5-flash-lite"}),
            patch.object(stage4_repair, "triage_pdf", return_value=triage),
            patch.object(stage4_repair, "extract_segment_with_vision", return_value=fake_seg_res) as mock_vision,
            patch.object(stage4_repair, "extract_document_geometry") as mock_legacy_geo,
        ):
            tb = stage4_repair.ingest_trial_balance("TB004.pdf", inference_metadata=meta)

        self.assertEqual(tb.header.entity_name, "Scanned Corp")
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("250.00"))
        mock_vision.assert_called_once()
        mock_legacy_geo.assert_not_called()  # Skipped legacy Stage 1 OCR completely!
        self.assertIn("stage_b", meta)

    def test_opening_difference_propagates_without_being_swallowed(self) -> None:
        p1 = _make_page(1, src="scanned")
        triage = DocumentTriage(
            source_path="TB020.pdf",
            total_pages=1,
            pages=(p1,),
            segments=(
                TBSegment(
                    segment_index=0,
                    page_numbers=(1,),
                    pages=(p1,),
                    entity_hint="Diff Corp",
                    fy_start=date(2024, 4, 1),
                    fy_end=date(2025, 3, 31),
                    has_grand_total=True,
                    starts_with_brought_forward=False,
                    route="vision_stage_b",
                ),
            ),
            primary_index=0,
            multi_tb_kind="single",
        )
        fake_seg_res = SegmentExtractionResult(
            table=ExtractedTable(
                rows=(
                    ExtractedRow("Diff. in Opening Balances", closing_dr="0.00"),
                    ExtractedRow("Cash", closing_dr="100.00"),
                    ExtractedRow("Capital", closing_cr="100.00"),
                ),
            ),
            pages=(PageExtractionResult(page_number=1, rows=()),),
            extractor_name="auto",
            model_name="gemini-3.5-flash-lite",
            total_input_tokens=10,
            total_output_tokens=10,
            total_latency_s=0.5,
        )
        with (
            patch.dict(os.environ, {"AI_PROVIDER": "live"}),
            patch.object(stage4_repair, "triage_pdf", return_value=triage),
            patch.object(stage4_repair, "extract_segment_with_vision", return_value=fake_seg_res),
        ):
            with self.assertRaises(OpeningDifferenceError):
                stage4_repair.ingest_trial_balance("TB020.pdf")


if __name__ == "__main__":
    unittest.main()
