"""Offline unit tests for Stage B pluggable Vision extractors (₹0, zero network)."""

from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
import json
import os
from pathlib import Path
import unittest

from PIL import Image

from src.ai import AIGatewayError, AIResponse
from src.ingest.stage4_vision_extractors import (
    repair_segment_identity_mismatches,
    GatewayVisionExtractor,
    VisionExtractionError,
    extract_segment_with_vision,
    get_vision_extractor,
    parse_page_extraction_payload,
)
from src.ingest.stage_a_triage import DocumentTriage, PageTriage, TBSegment
from src.ingest.stage_b_solver import ExtractedRow, ExtractedTable, find_identity_mismatches, solve_extracted_table


def _blank_img(width: int = 400, height: int = 600) -> Image.Image:
    return Image.new("RGB", (width, height), color=(255, 255, 255))


class Stage4VisionExtractorTests(unittest.TestCase):
    def test_no_direct_provider_sdk_imports(self) -> None:
        src_path = Path(__file__).resolve().parents[1] / "src" / "ingest" / "stage4_vision_extractors.py"
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        forbidden = {"openai", "httpx", "requests", "anthropic", "cohere", "google"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotIn(alias.name.split(".")[0], forbidden)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], forbidden)

    def test_parse_clean_and_fenced_json_payload(self) -> None:
        payload = {
            "entity_name": "Tiruchirappalli Corp",
            "fy_start": "2020-04-01",
            "fy_end": "2021-03-31",
            "starts_with_brought_forward": False,
            "printed_grand_total": ["1,000.00", "1,000.00"],
            "rows": [
                {"account_name": "Cash in Hand", "indent_level": 0, "is_bold": True, "row_kind": "ledger", "closing_dr": "1,000.00"},
                {"account_name": "Capital Fund", "indent_level": 0, "is_bold": True, "row_kind": "ledger", "closing_cr": "1,000.00"},
            ],
        }
        fenced = f"```json\n{json.dumps(payload)}\n```"
        res = parse_page_extraction_payload(fenced, page_number=2)
        self.assertEqual(res.page_number, 2)
        self.assertEqual(res.entity_name, "Tiruchirappalli Corp")
        self.assertEqual(res.fy_start, date(2020, 4, 1))
        self.assertEqual(res.fy_end, date(2021, 3, 31))
        self.assertEqual(res.printed_grand_total, ("1,000.00", "1,000.00"))
        self.assertEqual(len(res.rows), 2)
        self.assertTrue(res.rows[0].is_bold)
        self.assertEqual(res.rows[0].page_number, 2)

    def test_429_and_503_exponential_backoff_and_retry_after(self) -> None:
        calls = 0
        sleeps: list[float] = []

        def fake_call_ai(*args, **kwargs) -> AIResponse:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise AIGatewayError("AI provider request failed: HTTP 429; Retry-After=3")
            if calls == 2:
                raise AIGatewayError("AI provider request failed: HTTP 503; detail=overloaded")
            return AIResponse(
                content=json.dumps({"rows": [{"account_name": "Cash", "closing_dr": "100.00"}]}),
                model_name="gemini-3.8-flash",
                input_tokens=500,
                output_tokens=120,
                finish_reason="stop",
            )

        extractor = GatewayVisionExtractor(
            "gemini-3.8-flash",
            max_retries=3,
            base_backoff_s=2.0,
            call_ai_fn=fake_call_ai,
            sleep_fn=sleeps.append,
        )
        res = extractor.extract_page(_blank_img(), page_number=1, source_doc_id="TB004")
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [3.0, 4.0])  # Retry-After=3 honored on attempt 0; 2*2^1=4 on attempt 1
        self.assertEqual(len(res.rows), 1)
        self.assertEqual(res.input_tokens, 500)

    def test_non_retryable_400_fails_immediately(self) -> None:
        sleeps: list[float] = []

        def fake_call_ai(*args, **kwargs) -> AIResponse:
            raise AIGatewayError("AI provider request failed: HTTP 400; detail=bad request")

        extractor = GatewayVisionExtractor(
            "auto",
            max_retries=3,
            call_ai_fn=fake_call_ai,
            sleep_fn=sleeps.append,
        )
        with self.assertRaises(VisionExtractionError):
            extractor.extract_page(_blank_img(), page_number=1, source_doc_id="TB004")
        self.assertEqual(sleeps, [])

    def test_truncation_triggers_split_page_recovery_and_deduplicates_seam(self) -> None:
        calls = 0

        def fake_call_ai(messages, **kwargs) -> AIResponse:
            nonlocal calls
            calls += 1
            prompt_text = messages[1]["content"][0]["text"]
            if calls == 1:
                # Simulate 8192-token truncation
                return AIResponse(
                    content='{"rows": [{"account_name": "Cash", "closing_dr": "100.00"',
                    model_name="gemini-3.8-flash",
                    input_tokens=1000,
                    output_tokens=8192,
                    finish_reason="length",
                )
            if "TOP HALF ONLY" in prompt_text:
                return AIResponse(
                    content=json.dumps(
                        {
                            "entity_name": "Dense Corp",
                            "rows": [
                                {"account_name": "Cash", "closing_dr": "300.00"},
                                {"account_name": "Bank", "closing_dr": "200.00"},
                            ],
                        }
                    ),
                    model_name="gemini-3.8-flash",
                    input_tokens=600,
                    output_tokens=200,
                    finish_reason="stop",
                )
            # Bottom half repeats seam row "Bank"
            return AIResponse(
                content=json.dumps(
                    {
                        "printed_grand_total": ["500.00", "500.00"],
                        "rows": [
                            {"account_name": "Bank", "closing_dr": "200.00"},
                            {"account_name": "Capital", "closing_cr": "500.00"},
                        ],
                    }
                ),
                model_name="gemini-3.8-flash",
                input_tokens=600,
                output_tokens=200,
                finish_reason="stop",
            )

        extractor = GatewayVisionExtractor("gemini-3.8-flash", call_ai_fn=fake_call_ai)
        res = extractor.extract_page(_blank_img(800, 1200), page_number=1, source_doc_id="dense")
        self.assertEqual(calls, 3)
        self.assertEqual(res.split_retries, 1)
        self.assertEqual([r.account_name for r in res.rows], ["Cash", "Bank", "Capital"])
        self.assertEqual(res.entity_name, "Dense Corp")
        self.assertEqual(res.printed_grand_total, ("500.00", "500.00"))

    def test_multi_page_segment_extraction_and_solver_tieout(self) -> None:
        observed_rotations: list[tuple[int, int]] = []

        def fake_render(pdf_source, page_num, *, rotation_deg=0, dpi=180):
            observed_rotations.append((page_num, rotation_deg))
            return _blank_img()

        def fake_call_ai(messages, **kwargs) -> AIResponse:
            prompt_text = messages[1]["content"][0]["text"]
            if "Transcribe page 2 " in prompt_text or "Transcribe page 2\n" in prompt_text or "Transcribe page 2 of" in prompt_text:
                body = {
                    "entity_name": "Sample Society",
                    "fy_start": "2023-04-01",
                    "fy_end": "2024-03-31",
                    "rows": [
                        {"account_name": "Cash in Hand", "closing_dr": "400.00"},
                        {"account_name": "Carried Over", "row_kind": "cf", "closing_dr": "400.00"},
                    ],
                }
            else:
                body = {
                    "printed_grand_total": ["400.00", "400.00"],
                    "rows": [
                        {"account_name": "Brought Forward", "row_kind": "bf", "closing_dr": "400.00"},
                        {"account_name": "Capital Account", "closing_cr": "400.00"},
                        {"account_name": "Grand Total", "row_kind": "grand_total", "closing_dr": "400.00", "closing_cr": "400.00"},
                    ],
                }
            return AIResponse(
                content=json.dumps(body),
                model_name="gemini-3.5-flash-lite",
                input_tokens=300,
                output_tokens=150,
                finish_reason="stop",
            )

        p1 = PageTriage(
            page_number=1, source_kind="scanned", rotation_deg=0, osd_confidence=5.0,
            role="NON_TB_STATEMENT", entity_hint=None, fy_start=None, fy_end=None,
            has_tb_title=False, has_tb_headers=False, has_grand_total=False,
            has_carried_forward=False, starts_with_brought_forward=False, numeric_row_count=0,
        )
        p2 = PageTriage(
            page_number=2, source_kind="scanned", rotation_deg=90, osd_confidence=7.0,
            role="TB_START", entity_hint="Sample Society", fy_start=date(2023, 4, 1), fy_end=date(2024, 3, 31),
            has_tb_title=True, has_tb_headers=True, has_grand_total=False,
            has_carried_forward=True, starts_with_brought_forward=False, numeric_row_count=5,
        )
        p3 = PageTriage(
            page_number=3, source_kind="scanned", rotation_deg=180, osd_confidence=6.5,
            role="TB_CONTINUATION", entity_hint=None, fy_start=None, fy_end=None,
            has_tb_title=False, has_tb_headers=True, has_grand_total=True,
            has_carried_forward=False, starts_with_brought_forward=True, numeric_row_count=4,
        )
        triage = DocumentTriage(
            source_path="dummy.pdf",
            total_pages=3,
            pages=(p1, p2, p3),
            segments=(
                TBSegment(
                    segment_index=0,
                    page_numbers=(2, 3),
                    pages=(p2, p3),
                    entity_hint="Sample Society",
                    fy_start=date(2023, 4, 1),
                    fy_end=date(2024, 3, 31),
                    has_grand_total=True,
                    starts_with_brought_forward=False,
                    route="vision_stage_b",
                ),
            ),
            primary_index=0,
            multi_tb_kind="single",
        )

        extractor = get_vision_extractor("gemini-3.5-flash-lite", call_ai_fn=fake_call_ai)
        seg_res = extract_segment_with_vision(
            "dummy.pdf",
            triage,
            extractor=extractor,
            source_doc_id="sample_doc",
            render_fn=fake_render,
        )
        # Only segment pages 2 & 3 were rendered, with Stage A's exact rotations!
        self.assertEqual(observed_rotations, [(2, 90), (3, 180)])
        self.assertEqual(seg_res.total_input_tokens, 600)
        self.assertEqual(seg_res.total_output_tokens, 300)

        # Feed directly into Patch 2A deterministic solver -> verified TrialBalance!
        tb = solve_extracted_table(seg_res.table, source_doc_id="sample_doc")
        self.assertEqual(tb.header.entity_name, "Sample Society")
        self.assertEqual(len(tb.lines), 2)
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("400.00"))
        self.assertEqual(sum(l.current_year_credit for l in tb.lines), Decimal("400.00"))

    def test_scoped_env_override_restores_original_env(self) -> None:
        orig_model = os.environ.get("AI_MODEL_F3")
        seen_model: list[str | None] = []

        def fake_call_ai(*args, **kwargs) -> AIResponse:
            seen_model.append(os.environ.get("AI_MODEL_F3"))
            return AIResponse(
                content=json.dumps({"rows": [{"account_name": "Cash", "closing_dr": "10.00"}]}),
                model_name="command-a-vision-07-2025",
                input_tokens=10,
                output_tokens=10,
                finish_reason="stop",
            )

        extractor = get_vision_extractor("cohere-vision", call_ai_fn=fake_call_ai)
        extractor.extract_page(_blank_img(), page_number=1, source_doc_id="env_test")
        self.assertEqual(seen_model, ["command-a-vision-07-2025"])
        self.assertEqual(os.environ.get("AI_MODEL_F3"), orig_model)


    def test_hard_quota_429_fails_fast_without_retrying(self) -> None:
        sleeps: list[float] = []

        def fake_call_ai(*args, **kwargs) -> AIResponse:
            raise AIGatewayError("AI provider request failed: HTTP 429; detail=You exceeded your current quota, please check your plan and billing details")

        extractor = GatewayVisionExtractor(
            "gemini-3.8-flash",
            max_retries=4,
            call_ai_fn=fake_call_ai,
            sleep_fn=sleeps.append,
        )
        with self.assertRaises(VisionExtractionError):
            extractor.extract_page(_blank_img(), page_number=1, source_doc_id="quota_test")
        self.assertEqual(sleeps, [])


    def test_bare_vision_brought_forward_hallucination_ignored_when_row0_is_ledger(self) -> None:
        def fake_call_ai(*args, **kwargs) -> AIResponse:
            return AIResponse(
                content=json.dumps({
                    "starts_with_brought_forward": True,
                    "rows": [
                        {"account_name": "Capital Account", "row_kind": "ledger", "closing_cr": "100.00"},
                        {"account_name": "Cash", "row_kind": "ledger", "closing_dr": "100.00"},
                    ],
                }),
                model_name="command-a-vision-07-2025",
                input_tokens=50,
                output_tokens=50,
                finish_reason="stop",
            )

        p1 = PageTriage(
            page_number=1, source_kind="scanned", rotation_deg=0, osd_confidence=5.0,
            role="TB_START", entity_hint="Test Corp", fy_start=date(2024, 4, 1), fy_end=date(2025, 3, 31),
            has_tb_title=True, has_tb_headers=True, has_grand_total=True,
            has_carried_forward=False, starts_with_brought_forward=False, numeric_row_count=2,
        )
        triage = DocumentTriage(
            source_path="t.pdf", total_pages=1, pages=(p1,),
            segments=(TBSegment(0, (1,), (p1,), "Test Corp", date(2024, 4, 1), date(2025, 3, 31), True, False, "vision_stage_b"),),
            primary_index=0, multi_tb_kind="single",
        )
        ext = get_vision_extractor("cohere-vision", call_ai_fn=fake_call_ai)
        seg = extract_segment_with_vision("t.pdf", triage, extractor=ext, render_fn=lambda *a, **k: _blank_img())
        self.assertFalse(seg.table.starts_with_brought_forward)
        tb = solve_extracted_table(seg.table, source_doc_id="t")
        self.assertEqual(len(tb.lines), 2)

    def test_repair_segment_identity_mismatches_rereads_only_flagged_page(self) -> None:
        rendered_calls: list[tuple[int, int]] = []

        def fake_render(pdf, page_num, *, rotation_deg=0, dpi=240):
            rendered_calls.append((page_num, dpi))
            return _blank_img()

        def fake_call_ai(*args, **kwargs) -> AIResponse:
            return AIResponse(
                content=json.dumps({
                    "rows": [
                        {"account_name": "Cash", "opening": "100.00 Dr", "tx_dr": "50.00", "tx_cr": "0.00", "closing_dr": "150.00"},
                    ]
                }),
                model_name="gemini-3.5-flash-lite",
                input_tokens=120,
                output_tokens=40,
                finish_reason="stop",
            )

        p1 = PageTriage(1, "scanned", 0, 5.0, "TB_START", "Corp", date(2024, 4, 1), date(2025, 3, 31), True, True, True, False, False, 2)
        triage = DocumentTriage("t.pdf", 1, (p1,), (TBSegment(0, (1,), (p1,), "Corp", date(2024, 4, 1), date(2025, 3, 31), True, False, "vision_stage_b"),), 0, "single")
        bad_table = ExtractedTable(
            rows=(
                ExtractedRow("Cash", page_number=1, opening="100.00 Dr", tx_dr="50.00", tx_cr="0.00", closing_dr="171.00"),
                ExtractedRow("Capital", page_number=1, opening="150.00 Cr", tx_dr="0.00", tx_cr="0.00", closing_cr="150.00"),
            )
        )
        mismatches = find_identity_mismatches(bad_table)
        ext = get_vision_extractor("gemini-3.5-flash-lite", call_ai_fn=fake_call_ai)
        patched, rep_pages, in_t, out_t = repair_segment_identity_mismatches(
            "t.pdf", triage, bad_table, mismatches, extractor=ext, render_fn=fake_render
        )
        self.assertEqual(rendered_calls, [(1, 240)])
        self.assertEqual(rep_pages, 1)
        self.assertEqual((in_t, out_t), (120, 40))
        tb = solve_extracted_table(patched, source_doc_id="t")
        self.assertEqual(sum(l.current_year_debit for l in tb.lines), Decimal("150.00"))


    def test_llamaparse_agentic_extractor_slices_segment_and_structures_rows(self) -> None:
        from datetime import date
        from unittest.mock import patch
        from src.ingest import stage4_vision_extractors as ve
        from src.ingest.stage_a_triage import DocumentTriage, PageTriage, TBSegment

        p2 = PageTriage(
            page_number=2,
            source_kind="scanned",
            rotation_deg=0,
            osd_confidence=None,
            role="TB_START",
            entity_hint="OCRia Corp",
            fy_start=date(2024, 4, 1),
            fy_end=date(2025, 3, 31),
            has_tb_title=True,
            has_tb_headers=True,
            has_grand_total=True,
            has_carried_forward=False,
            starts_with_brought_forward=False,
            numeric_row_count=2,
        )
        triage = DocumentTriage(
            source_path="sample.pdf",
            total_pages=2,
            pages=(p2,),
            segments=(
                TBSegment(
                    segment_index=0,
                    page_numbers=(2,),
                    pages=(p2,),
                    entity_hint="OCRia Corp",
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
        fake_resp = AIResponse(
            content=(
                '{"entity_name": "OCRia Corp", "fy_start": "2024-04-01", "fy_end": "2025-03-31", '
                '"starts_with_brought_forward": false, "printed_grand_total": ["500.00", "500.00"], '
                '"rows": ['
                '{"account_name": "Cash", "indent_level": 0, "is_bold": false, "row_kind": "ledger", "closing_dr": "500.00", "closing_cr": null},'
                '{"account_name": "Capital", "indent_level": 0, "is_bold": false, "row_kind": "ledger", "closing_dr": null, "closing_cr": "500.00"}'
                ']}'
            ),
            model_name="gemini-3.5-flash-lite",
            input_tokens=80,
            output_tokens=60,
            finish_reason="stop",
        )
        with (
            patch.object(ve, "parse_pdf_tables", return_value=[(1, "Cover Page"), (2, "| Cash | 500.00 | |\n| Capital | | 500.00 |")]) as mock_lp,
            patch.object(ve, "call_ai", return_value=fake_resp),
        ):
            seg = ve.extract_segment_with_vision(
                "sample.pdf",
                triage,
                extractor_name="llamaparse-agentic",
            )
        mock_lp.assert_called_once_with("sample.pdf", backend="llamaparse", tier="agentic")
        self.assertEqual(seg.extractor_name, "llamaparse-agentic")
        self.assertEqual(len(seg.table.rows), 2)
        self.assertEqual(seg.table.rows[0].account_name, "Cash")

    def test_llamaparse_text_structurer_retries_503_and_read_timeout(self) -> None:
        from src.ingest import stage4_vision_extractors as ve
        calls = {"n": 0}
        sleeps: list[float] = []

        def flaky_ai(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise AIGatewayError("AI provider request failed: HTTP 503; UNAVAILABLE")
            if calls["n"] == 2:
                raise AIGatewayError("AI provider request failed: The read operation timed out")
            return AIResponse(content='{"rows": []}', model_name="gemini-3.5-flash-lite", input_tokens=10, output_tokens=5, finish_reason="stop")

        resp, _ = ve._call_text_structurer(
            "| Cash | 100 | |",
            page_number=2,
            band_note="",
            model_name="gemini-3.5-flash-lite",
            source_doc_id="retry-test",
            user_id="u1",
            call_ai_fn=flaky_ai,
            sleep_fn=sleeps.append,
        )
        self.assertEqual(calls["n"], 3)
        self.assertEqual(len(sleeps), 2)
        self.assertEqual(resp.content, '{"rows": []}')

    def test_llamaparse_html_fast_path_parses_9col_and_preserves_fbf_ledger(self) -> None:
        from src.ingest import stage4_vision_extractors as ve
        html_p1 = """<table>
          <tr><th>S.No</th><th>Account Code</th><th>Account Head Name</th><th>Opening Balance</th><th>Actuals</th><th>Net Balance</th></tr>
          <tr><th>Debit</th><th>Credit</th><th>Debit</th><th>Credit</th><th>Debit</th><th>Credit</th></tr>
          <tr><td>1</td><td>3502006</td><td>F.B.F. / GROUP INSURANCE SCHEME RECOVERIES</td><td>0</td><td>100</td><td>0</td><td>50</td><td>0</td><td>150</td></tr>
          <tr><td>2</td><td>4502101</td><td>Cash at Bank</td><td>100</td><td>0</td><td>50</td><td>0</td><td>150</td><td>0</td></tr>
          <tr><td>Total</td><td>100</td><td>100</td><td>50</td><td>50</td><td>150</td><td>150</td></tr>
        </table>"""
        res, layout = ve._try_parse_llamaparse_html_page(html_p1, page_number=1, inherited_layout=None)
        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(layout[0], "9col")
        self.assertFalse(res.starts_with_brought_forward)
        ledger_names = [r.account_name for r in res.rows if r.row_kind == "ledger"]
        self.assertIn("F.B.F. / GROUP INSURANCE SCHEME RECOVERIES", ledger_names)
        self.assertEqual(res.printed_grand_total, ("150", "150"))


if __name__ == "__main__":
    unittest.main()
