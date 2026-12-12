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


    def test_cropped_dr_cr_error_with_none_sums_populates_review_draft_without_type_error(self) -> None:
        p1 = _make_page(1, src="scanned")
        triage = DocumentTriage(
            source_path="TB011.pdf",
            total_pages=1,
            pages=(p1,),
            segments=(
                TBSegment(
                    segment_index=0,
                    page_numbers=(1,),
                    pages=(p1,),
                    entity_hint="Cropped Corp",
                    fy_start=date(2024, 4, 1),
                    fy_end=date(2025, 3, 31),
                    has_grand_total=False,
                    starts_with_brought_forward=False,
                    route="vision_stage_b",
                ),
            ),
            primary_index=0,
            multi_tb_kind="single",
        )
        fake_seg_res = SegmentExtractionResult(
            table=ExtractedTable(
                entity_name="Cropped Corp",
                rows=(
                    ExtractedRow("Cash", page_number=1, closing_signed="500.00"),
                    ExtractedRow("Capital", page_number=1, closing_cr="500.00"),
                ),
            ),
            pages=(PageExtractionResult(page_number=1, rows=()),),
            extractor_name="gemini-3.5-flash-lite",
            model_name="gemini-3.5-flash-lite",
            total_input_tokens=100,
            total_output_tokens=50,
            total_latency_s=1.0,
        )
        meta: dict[str, object] = {}
        with (
            patch.dict(os.environ, {"AI_PROVIDER": "live"}),
            patch.object(stage4_repair, "triage_pdf", return_value=triage),
            patch.object(stage4_repair, "extract_segment_with_vision", return_value=fake_seg_res),
        ):
            with self.assertRaises(stage4_repair.Stage4RepairError):
                stage4_repair.ingest_trial_balance("TB011.pdf", inference_metadata=meta)

        self.assertIn("review_draft", meta)
        draft = meta["review_draft"]
        assert isinstance(draft, dict)
        self.assertEqual(draft["status"], "needs_ca_review")
        self.assertEqual(draft["blocker_type"], "cropped_dr_cr")
        self.assertEqual(len(draft["rows"]), 2)
        self.assertEqual(len(draft["flagged_rows"]), 1)
        self.assertEqual(draft["flagged_rows"][0]["account_name"], "Cash")

    def test_failed_reread_preserves_initial_extraction_and_populates_review_draft(self) -> None:
        p1 = _make_page(1, src="scanned")
        triage = DocumentTriage(
            source_path="TB012.pdf",
            total_pages=1,
            pages=(p1,),
            segments=(
                TBSegment(
                    segment_index=0,
                    page_numbers=(1,),
                    pages=(p1,),
                    entity_hint="Reread Corp",
                    fy_start=date(2024, 4, 1),
                    fy_end=date(2025, 3, 31),
                    has_grand_total=False,
                    starts_with_brought_forward=False,
                    route="vision_stage_b",
                ),
            ),
            primary_index=0,
            multi_tb_kind="single",
        )
        fake_seg_res = SegmentExtractionResult(
            table=ExtractedTable(
                entity_name="Reread Corp",
                rows=(
                    ExtractedRow("Cash", page_number=1, opening="100.00 Dr", tx_dr="400.00", tx_cr="0.00", closing_dr="521.00"),
                    ExtractedRow("Capital", page_number=1, opening="500.00 Cr", tx_dr="0.00", tx_cr="0.00", closing_cr="500.00"),
                ),
            ),
            pages=(PageExtractionResult(page_number=1, rows=()),),
            extractor_name="gemini-3.5-flash-lite",
            model_name="gemini-3.5-flash-lite",
            total_input_tokens=100,
            total_output_tokens=50,
            total_latency_s=1.0,
        )
        meta: dict[str, object] = {}
        with (
            patch.dict(os.environ, {"AI_PROVIDER": "live"}),
            patch.object(stage4_repair, "triage_pdf", return_value=triage),
            patch.object(stage4_repair, "extract_segment_with_vision", return_value=fake_seg_res),
            patch.object(
                stage4_repair,
                "repair_segment_identity_mismatches",
                side_effect=stage4_repair.VisionExtractionError("reread truncated"),
            ),
        ):
            with self.assertRaises(stage4_repair.Stage4RepairError) as ctx:
                stage4_repair.ingest_trial_balance("TB012.pdf", inference_metadata=meta)

        self.assertIn("521.00", str(ctx.exception))
        draft = meta["review_draft"]
        assert isinstance(draft, dict)
        self.assertEqual(draft["status"], "needs_ca_review")
        self.assertEqual(draft["diff"], "21.00")
        self.assertEqual(draft["flagged_rows"][0]["account_name"], "Cash")


    def test_tier2_llamaparse_cascade_rescues_failed_primary_vision_tieout(self) -> None:
        p1 = _make_page(1, src="scanned")
        triage = DocumentTriage(
            source_path="TB024clean.pdf",
            total_pages=1,
            pages=(p1,),
            segments=(
                TBSegment(
                    segment_index=0,
                    page_numbers=(1,),
                    pages=(p1,),
                    entity_hint="Cascade Corp",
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
        bad_primary = SegmentExtractionResult(
            table=ExtractedTable(
                entity_name="Cascade Corp",
                rows=(
                    ExtractedRow("Cash", page_number=1, closing_dr="500.00"),
                    ExtractedRow("Capital", page_number=1, closing_cr="521.00"),
                ),
            ),
            pages=(PageExtractionResult(page_number=1, rows=()),),
            extractor_name="gemini-3.5-flash-lite",
            model_name="gemini-3.5-flash-lite",
            total_input_tokens=100,
            total_output_tokens=50,
            total_latency_s=1.0,
        )
        good_fallback = SegmentExtractionResult(
            table=ExtractedTable(
                entity_name="Cascade Corp",
                fy_start=date(2024, 4, 1),
                fy_end=date(2025, 3, 31),
                rows=(
                    ExtractedRow("Cash", page_number=1, closing_dr="500.00"),
                    ExtractedRow("Capital", page_number=1, closing_cr="500.00"),
                ),
            ),
            pages=(PageExtractionResult(page_number=1, rows=()),),
            extractor_name="llamaparse-agentic",
            model_name="llamaparse:agentic+gemini-3.5-flash-lite",
            total_input_tokens=60,
            total_output_tokens=40,
            total_latency_s=1.5,
        )

        def _fake_extract(pdf_source, tr, *, extractor_name="auto", **kwargs):
            if extractor_name == "llamaparse-agentic":
                return good_fallback
            return bad_primary

        meta: dict[str, object] = {}
        with (
            patch.dict(os.environ, {"AI_PROVIDER": "live", "LLAMA_CLOUD_API_KEY": "llx-test", "STAGE_B_EXTRACTOR": "gemini-3.5-flash-lite"}),
            patch.object(stage4_repair, "triage_pdf", return_value=triage),
            patch.object(stage4_repair, "extract_segment_with_vision", side_effect=_fake_extract),
        ):
            tb = stage4_repair.ingest_trial_balance("TB024clean.pdf", inference_metadata=meta)

        self.assertEqual(tb.header.entity_name, "Cascade Corp")
        self.assertEqual(len(tb.lines), 2)
        self.assertEqual(meta["stage_b"]["fallback_extractor"], "llamaparse-agentic")


class ExtractionCascadeTests(unittest.TestCase):
    def setUp(self):
        page = _make_page(1, src="scanned")
        segment = TBSegment(
            0, (1,), (page,), page.entity_hint, page.fy_start, page.fy_end, True, False, "vision_stage_b",
        )
        self.triage = DocumentTriage("scan.pdf", 1, (page,), (segment,), 0, "single")
        self.enterContext(patch.object(stage4_repair, "triage_pdf", return_value=self.triage))
        self.enterContext(patch.dict(os.environ, {
            "STAGE_B_EXTRACTOR": "primary", "AI_PROVIDER": "live",
            "STAGE_B_FALLBACK_EXTRACTOR": "auto", "LLAMA_CLOUD_API_KEY": "test-only",
        }))
        self.extract = self.enterContext(patch.object(stage4_repair, "extract_segment_with_vision"))
        self.meta = {}

    @staticmethod
    def result(*rows):
        return SegmentExtractionResult(
            table=ExtractedTable(rows=rows), pages=(), extractor_name="test", model_name="test",
            total_input_tokens=100, total_output_tokens=20, total_latency_s=0.25,
        )

    def ingest(self):
        return stage4_repair.ingest_trial_balance("scan.pdf", inference_metadata=self.meta)

    def test_tier_one_outage_goes_straight_to_fallback(self):
        self.extract.side_effect = [
            stage4_repair.VisionExtractionError("HTTP 503"),
            self.result(ExtractedRow("Bank", closing_dr="60"), ExtractedRow("Capital", closing_cr="60")),
        ]
        self.assertEqual(len(self.ingest().lines), 2)
        self.assertEqual([c.kwargs["extractor_name"] for c in self.extract.call_args_list],
                         ["primary", "llamaparse-agentic"])
        self.assertTrue(self.meta["stage_b"]["tier_1_extraction_failed"])
        self.assertEqual(self.meta["stage_b"]["input_tokens"], 100)

    def test_alternate_table_read_verifies_failed_turnover_layout(self):
        self.extract.side_effect = [
            stage4_repair.VisionExtractionError("HTTP 503"),
            self.result(ExtractedRow("Bank", tx_dr="60", closing_dr="60")),
            self.result(ExtractedRow("Bank", closing_dr="60"), ExtractedRow("Capital", closing_cr="60")),
        ]
        self.assertEqual(len(self.ingest().lines), 2)
        self.assertEqual(self.meta["stage_b"]["alternate_table_extractor"], "llamaparse-cost-effective")
        self.assertEqual(self.meta["stage_b"]["input_tokens"], 200)

    def test_shared_provider_outage_can_use_independent_html(self):
        self.extract.side_effect = [
            stage4_repair.VisionExtractionError("HTTP 429"),
            stage4_repair.VisionExtractionError("Structuring failed: HTTP 429"),
            self.result(ExtractedRow("Bank", closing_dr="60"), ExtractedRow("Capital", closing_cr="60")),
        ]
        self.assertEqual(len(self.ingest().lines), 2)
        self.assertEqual(self.extract.call_args.kwargs["extractor_name"], "llamaparse-cost-effective")

    def test_fallback_disabled_or_unavailable_rejects_without_fake_draft(self):
        for fallback, key in [("none", "configured"), ("auto", ""), ("primary", "configured")]:
            self.extract.reset_mock()
            self.extract.side_effect = stage4_repair.VisionExtractionError("HTTP 503")
            with patch.dict(os.environ, {"STAGE_B_FALLBACK_EXTRACTOR": fallback, "LLAMA_CLOUD_API_KEY": key}):
                with self.assertRaisesRegex(stage4_repair.Stage4RepairError, "503"):
                    self.ingest()
            self.extract.assert_called_once()
            self.assertNotIn("review_draft", self.meta)

    def test_earlier_review_survives_worse_reread_and_failed_tier_two(self):
        self.extract.side_effect = [
            self.result(ExtractedRow("Cash", closing_dr="10"), ExtractedRow("Capital", closing_cr="11")),
            self.result(ExtractedRow("Other", closing_dr="100"), ExtractedRow("Debt", closing_cr="30")),
            stage4_repair.VisionExtractionError("HTTP 503"),
        ]
        with self.assertRaises(stage4_repair.Stage4RepairError):
            self.ingest()
        self.assertEqual(self.meta["review_draft"]["diff"], "-1")
        self.assertEqual(self.meta["review_draft"]["rows"][0]["account_name"], "Cash")
        self.assertEqual(self.meta["stage_b"]["input_tokens"], 200)

    def test_discovered_truncation_is_terminal_even_if_another_read_would_pass(self):
        self.extract.side_effect = [
            self.result(ExtractedRow("Brought Forward", row_kind="bf")),
            self.result(ExtractedRow("Cash", closing_dr="60"), ExtractedRow("Capital", closing_cr="60")),
        ]
        with self.assertRaisesRegex(stage4_repair.Stage4RepairError, "Brought Forward"):
            self.ingest()
        self.extract.assert_called_once()
        self.assertEqual(self.meta["review_draft"]["status"], "hard_integrity_block")

    def test_fallback_integrity_block_carries_its_own_draft(self):
        self.extract.side_effect = [
            stage4_repair.VisionExtractionError("timeout"),
            self.result(ExtractedRow("Difference in Opening Balances", closing_dr="7")),
        ]
        with self.assertRaises(OpeningDifferenceError):
            self.ingest()
        self.assertEqual(self.meta["review_draft"]["blocker_type"], "opening_difference")

    def test_clean_digital_discrepancy_pins_footer_without_vision(self):
        from dataclasses import replace
        segment = replace(self.triage.segments[0], route="digital_deterministic")
        triage = replace(self.triage, segments=(segment,))
        sample = _sample_tb()
        report = stage4_repair.Stage3FlagReport(
            source_doc_id="digital", debit_sum=Decimal(100), credit_sum=Decimal(100),
            debit_minus_credit=Decimal(0), printed_grand_total=(Decimal(101), Decimal(101)),
            debit_minus_printed=Decimal(-1), credit_minus_printed=Decimal(-1), residual=Decimal(1),
            flagged_boxes=(), candidate_lines=sample.lines, candidate_positions=((1, 2), (2, 3)),
            table_end=(3, 7), rejection_reason="Ledger differs from printed control", entity_name="Client",
        )
        with (
            patch.object(stage4_repair, "triage_pdf", return_value=triage),
            patch.object(stage4_repair, "extract_document_geometry", return_value=DocumentGeometry(pages=())),
            patch.object(stage4_repair, "map_column_schema", return_value=SimpleNamespace(metadata={})),
            patch.object(stage4_repair, "reconcile_stage3", return_value=report),
            self.assertRaises(stage4_repair.Stage4RepairError),
        ):
            self.ingest()
        self.extract.assert_not_called()
        draft = self.meta["review_draft"]
        self.assertEqual(draft["status"], "needs_ca_review")
        self.assertEqual([r["page_number"] for r in draft["rows"]], [1, 2])
        self.assertEqual(draft["flagged_rows"][0]["page_number"], 3)
        self.assertEqual(draft["printed_grand_total"]["debit"], "101")


if __name__ == "__main__":
    unittest.main()
