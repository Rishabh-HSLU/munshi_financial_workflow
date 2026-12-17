"""Offline Lumen Extract wire, accounting and Stage B integration tests."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from email import policy
from email.parser import BytesParser
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pymupdf

from checks.evals import datalab_bakeoff as bakeoff
from src.ai import AIGatewayError, DATALAB_PAGE_SCHEMA, TableOCRError, extract_datalab_pdf
from src.ai.table_ocr import active_table_ocr_backend
from src.engine.suspense_validator import OpeningDifferenceError
from src.ingest import stage4_repair, stage4_vision_extractors as vision
from src.ingest.stage_a_triage import DocumentTriage, TBSegment, triage_pdf
from src.ingest.stage_b_solver import StageBSolverError, TruncatedTrialBalanceError, solve_extracted_table


API = "https://www.datalab.to/api/v1"
JOB = {"success": True, "request_id": "job-1", "request_check_url": f"{API}/extract/job-1?check=1"}
AMOUNT = "1,23,456.78"


def _response(data):
    return io.BytesIO(json.dumps(data).encode())


def _job(document, pages=1):
    return [
        _response(JOB),
        _response({
            "status": "complete", "success": True, "page_count": pages,
            "extraction_schema_json": json.dumps(document),
        }),
        io.BytesIO(),  # DELETE with no body
    ]


def _document(credit=AMOUNT):
    return {
        "entity_name": "Sample Books", "fy_start": "2024-04-01", "fy_end": "2025-03-31",
        "printed_grand_total": [AMOUNT, AMOUNT], "starts_with_brought_forward": False,
        "rows": [
            {
                "account_name": "Cash", "closing_dr": AMOUNT, "closing_cr": "",
                "account_name_citations": [{
                    "block": "/page/0/Table/4", "page": 0, "text": "Cash", "offset": 7,
                    "length": 4, "score": 1.0, "bbox": [10, 20, 30, 40],
                }],
            },
            {"account_name": "Capital", "closing_cr": credit, "page_number": 1},
        ],
    }


def _triage(numbers=(1,), total_pages=1):
    segment = TBSegment(
        segment_index=0, page_numbers=numbers, pages=(), entity_hint=None, fy_start=None, fy_end=None,
        has_grand_total=True, starts_with_brought_forward=False, route="vision_stage_b",
    )
    return DocumentTriage("input.pdf", total_pages, (), (segment,), 0, "single")


def _form(request):
    headers = f"Content-Type: {request.get_header('Content-type')}\r\n\r\n".encode()
    message = BytesParser(policy=policy.default).parsebytes(headers + request.data)
    return {
        part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
        for part in message.iter_parts()
    }


class DatalabExtractTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pdf = root / "input.pdf"
        self.pdf.write_bytes(b"%PDF-1.7 offline trial balance")
        self.ledger = root / "usage.jsonl"
        self.cache = root / "cache"
        self.enterContext(patch.dict(os.environ, {
            "AI_PROVIDER": "live", "DATALAB_API_KEY": "offline-key", "STAGE_A_DECISIONS_DOTENV": "0",
            "AI_USAGE_LEDGER": str(self.ledger), "USD_TO_INR_RATE": "83.25",
            "TABLE_OCR_CACHE_DIR": str(self.cache),
        }, clear=True))
        self.http = self.enterContext(patch("urllib.request.urlopen"))

    def records(self):
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def requests(self):
        return [call.args[0] for call in self.http.call_args_list]

    def test_multipart_schema_poll_and_delete(self):
        for mode in ("fast", "balanced"):
            with self.subTest(mode=mode), patch("src.ai.table_ocr.time.sleep") as sleep:
                replies = _job(_document())
                replies.insert(1, _response({"status": "processing"}))
                self.http.reset_mock()
                self.http.side_effect = replies
                result = extract_datalab_pdf(self.pdf, extraction_mode=mode)
                self.assertEqual(result, _document())
                sleep.assert_called_once()
                post, first, second, delete = self.requests()
                self.assertEqual([(r.method, r.full_url) for r in self.requests()], [
                    ("POST", f"{API}/extract"), ("GET", JOB["request_check_url"]),
                    ("GET", JOB["request_check_url"]), ("DELETE", f"{API}/results/job-1"),
                ])
                for req in (post, first, second, delete):
                    self.assertEqual(req.get_header("X-api-key"), "offline-key")
                form = _form(post)
                self.assertEqual(form["file"], self.pdf.read_bytes())
                self.assertEqual(form["extraction_mode"], mode.encode())
                self.assertEqual(form["citation_granularity"], b"phrase")
                schema = json.loads(form["page_schema"])
                self.assertEqual(schema, DATALAB_PAGE_SCHEMA)
                row = schema["properties"]["rows"]["items"]
                for obj in (schema, row):
                    self.assertFalse(obj["additionalProperties"])
                    self.assertCountEqual(obj["required"], obj["properties"])
                for name in bakeoff.MONEY_FIELDS:
                    self.assertEqual(row["properties"][name]["type"], "string")
                self.assertEqual(schema["properties"]["printed_grand_total"]["items"]["type"], "string")

    def test_false_success_overrides_complete_and_never_caches(self):
        failure = {"success": False, "error": "bad input"}
        self.http.side_effect = [
            _response(failure), _response(JOB), _response({
                **failure, "status": "complete", "extraction_schema_json": json.dumps(_document()),
            }), io.BytesIO(),
        ]
        for _ in range(2):
            with self.assertRaisesRegex(TableOCRError, "bad input"):
                extract_datalab_pdf(self.pdf, extraction_mode="fast")
        self.assertEqual([req.method for req in self.requests()], ["POST", "POST", "GET", "DELETE"])
        self.assertEqual([r["status"] for r in self.records()], ["failure", "failure"])
        self.assertFalse(self.cache.exists())

    def test_poll_timeout_stops_requests_and_attempts_cleanup(self):
        os.environ["TABLE_OCR_TIMEOUT_SEC"] = "2"
        self.http.side_effect = [_response(JOB), _response({"status": "processing"}), io.BytesIO()]
        with (
            patch("src.ai.table_ocr.time.monotonic", side_effect=[0, 0, 1, 2]),
            patch("src.ai.table_ocr.time.sleep") as sleep,
            self.assertRaisesRegex(TableOCRError, "timed out"),
        ):
            extract_datalab_pdf(self.pdf, extraction_mode="fast")
        sleep.assert_called_once_with(1)
        self.assertEqual([req.method for req in self.requests()], ["POST", "GET", "DELETE"])
        self.assertEqual(self.records()[0]["status"], "failure")

    def test_never_sends_key_to_an_untrusted_poll_url(self):
        self.http.side_effect = [
            _response({**JOB, "request_check_url": "https://other.invalid/check"}), io.BytesIO(),
        ]
        with self.assertRaisesRegex(TableOCRError, "request_check_url"):
            extract_datalab_pdf(self.pdf, extraction_mode="fast")
        self.assertEqual([r.full_url for r in self.requests()], [f"{API}/extract", f"{API}/results/job-1"])

    def test_mock_disables_both_modes_without_http_or_ledger(self):
        os.environ["AI_PROVIDER"] = "mock"
        for name in bakeoff.DATALAB_NAMES:
            with self.assertRaisesRegex(vision.VisionExtractionError, "mock"):
                vision.extract_segment_with_vision(self.pdf, _triage(), extractor_name=name)
        self.http.assert_not_called()
        self.assertFalse(self.ledger.exists())

    def test_missing_key_invalid_rates_and_unknown_mode_fail_before_http(self):
        for overrides in ({"DATALAB_API_KEY": ""}, {"USD_TO_INR_RATE": "0"}, {"DATALAB_FAST_USD_PER_PAGE": "NaN"}):
            with self.subTest(overrides=overrides), patch.dict(os.environ, overrides), self.assertRaises(AIGatewayError):
                extract_datalab_pdf(self.pdf, extraction_mode="fast")
        with self.assertRaisesRegex(TableOCRError, "extraction_mode"):
            extract_datalab_pdf(self.pdf, extraction_mode="auto")
        self.http.assert_not_called()

    def test_decimal_rates_cache_separation_and_best_effort_cleanup(self):
        replies = _job(_document(), 3) + _job(_document(), 3) + _job(_document(), 2)
        replies[2] = TimeoutError("cleanup unavailable")
        self.http.side_effect = replies
        for mode in ("fast", "fast", "balanced"):
            extract_datalab_pdf(self.pdf, extraction_mode=mode, user_id="reviewer", source_doc_id="doc")
        os.environ["DATALAB_BALANCED_USD_PER_PAGE"] = "0.00123456789012345"
        extract_datalab_pdf(b"different file", extraction_mode="balanced")
        fast, hit, balanced, custom = self.records()
        self.assertEqual(self.http.call_count, 9)
        self.assertEqual(len(list(self.cache.glob("*.json"))), 3)
        self.assertEqual((fast["feature"], fast["user_id"], fast["source_doc_id"]), ("TABLE_OCR", "reviewer", "doc"))
        self.assertEqual((fast["model_name"], balanced["model_name"]), ("datalab:fast", "datalab:balanced"))
        self.assertTrue(hit["cache_hit"])
        self.assertEqual(hit["pages"], 3)
        self.assertEqual(Decimal(hit["inr_cost"]), Decimal(0))
        for record, pages, rate in ((fast, 3, "0.0015"), (balanced, 3, "0.005625"), (custom, 2, "0.00123456789012345")):
            usd = Decimal(pages) * Decimal(rate)
            self.assertIsInstance(record["raw_usd_cost"], str)
            self.assertIsInstance(record["inr_cost"], str)
            self.assertEqual(Decimal(record["raw_usd_cost"]), usd)
            self.assertEqual(Decimal(record["inr_cost"]), usd * Decimal("83.25"))

    def test_numeric_money_is_rejected_before_coercion_but_completed_job_is_metered(self):
        for bad in (12.5, 10, True):
            with self.subTest(bad=bad), self.assertRaisesRegex(TableOCRError, "closing_cr"):
                self.http.side_effect = _job(_document(credit=bad))
                extract_datalab_pdf(self.pdf, extraction_mode="fast")
        self.http.side_effect = _job({**_document(), "printed_grand_total": [AMOUNT, 1.75]})
        with self.assertRaisesRegex(TableOCRError, "printed_grand_total"):
            extract_datalab_pdf(self.pdf, extraction_mode="fast")
        self.assertFalse(self.cache.exists())
        for rec in self.records():
            self.assertEqual(rec["status"], "failure")
            self.assertEqual(Decimal(rec["raw_usd_cost"]), Decimal("0.0015"))

    def test_incomplete_or_unparseable_extraction_is_not_cached(self):
        for result in (
            {"page_count": 2, "extraction_schema_json": json.dumps(_document())},
            {"page_count": 1, "extraction_schema_json": "not json"},
            {"page_count": 1, "extraction_schema_json": {"rows": [None]}},
        ):
            self.http.side_effect = [
                _response(JOB), _response({"status": "complete", "success": True, **result}), io.BytesIO(),
            ]
            with self.subTest(result=result), self.assertRaises(vision.VisionExtractionError):
                vision.extract_segment_with_vision(self.pdf, _triage(), extractor_name="datalab-fast")
        self.assertEqual([r["pages"] for r in self.records()], [2, 1, 1])
        self.assertFalse(self.cache.exists())

    def test_malformed_controls_are_extraction_errors(self):
        for invalid in (
            {"printed_grand_total": [AMOUNT, ""]},
            {"starts_with_brought_forward": "false"},
            {"rows": [{"account_name": "Cash", "row_kind": ["ledger"]}]},
            {"rows": [{"account_name": "Cash", "is_bold": "false"}]},
        ):
            self.http.side_effect = _job({**_document(), **invalid})
            with self.subTest(invalid=invalid), self.assertRaises(vision.VisionExtractionError):
                vision.extract_segment_with_vision(self.pdf, _triage(), extractor_name="datalab-fast")
        self.assertFalse(self.cache.exists())

    def test_nonpair_metadata_never_invents_a_control_or_drops_a_real_footer(self):
        for index, total in enumerate(("123", ["123"], ["1", "2", "3"], {"debit": "123"})):
            with self.subTest(total=total):
                doc = {**_document(), "printed_grand_total": total}
                if index:
                    doc["rows"].append({"account_name": "Grand Total", "row_kind": "grand_total",
                                        "closing_dr": "123", "closing_cr": "123"})
                self.http.side_effect = _job(doc)
                for _ in range(2):
                    result = vision.extract_segment_with_vision(
                        str(index).encode(), _triage(), extractor_name="datalab-fast",
                    )
                    self.assertIsNone(result.table.printed_grand_total)
                    if index:
                        with self.assertRaisesRegex(StageBSolverError, "printed_grand_total"):
                            solve_extracted_table(result.table, source_doc_id="wrong-footer")
                    else:
                        self.assertEqual(len(solve_extracted_table(result.table, source_doc_id="ok").lines), 2)
        self.assertEqual([r["cache_hit"] for r in self.records()], [False, True] * 4)

    def test_auto_escalates_empty_and_reconciliation_failure_once_through_production(self):
        self.assertTrue(vision.is_datalab_extractor("datalab-auto"))
        os.environ.update(STAGE_B_EXTRACTOR="datalab-auto", LLAMA_CLOUD_API_KEY="unused")
        for reason, fast in (("empty", {"rows": []}), ("reconciliation", _document(credit="1.00"))):
            self.pdf.write_bytes(reason.encode())
            self.http.reset_mock()
            self.http.side_effect = _job(fast) + _job(_document())
            with (
                self.subTest(reason=reason),
                patch.object(stage4_repair, "triage_pdf", return_value=_triage()),
                patch.object(stage4_repair, "repair_segment_identity_mismatches") as repair,
            ):
                for _ in range(2):
                    metadata = {}
                    tb = stage4_repair.ingest_trial_balance(self.pdf, inference_metadata=metadata)
                    self.assertEqual(tb.lines[0].current_year_debit, Decimal("123456.78"))
                    self.assertEqual(metadata["stage_b"]["datalab_escalation"], reason)
                    self.assertEqual(metadata["stage_b"]["model"], "datalab:balanced")
                repair.assert_not_called()
                forms = [_form(req) for req in self.requests() if req.method == "POST"]
                self.assertEqual([f["extraction_mode"] for f in forms], [b"fast", b"balanced"])
                self.assertEqual([f["file"] for f in forms], [self.pdf.read_bytes()] * 2)
                self.assertEqual([r["cache_hit"] for r in self.records()[-4:]], [False, False, True, True])
                self.assertEqual(sum(Decimal(r["inr_cost"]) for r in self.records()[-4:]),
                                 Decimal("83.25") * Decimal("0.007125"))

    def test_auto_stops_on_success_integrity_and_extraction_errors(self):
        os.environ["TABLE_OCR_CACHE"] = "0"
        for doc, error in (
            (_document(), None),
            ({"rows": [{"account_name": "Difference in Opening Balances"}]}, OpeningDifferenceError),
            ({**_document(), "starts_with_brought_forward": True}, TruncatedTrialBalanceError),
            ({"rows": [{"account_name": "Brought Forward", "row_kind": "bf"}]}, TruncatedTrialBalanceError),
            ({"rows": [], "starts_with_brought_forward": True}, vision.VisionExtractionError),
            ({"rows": None}, vision.VisionExtractionError),
            (_document(credit=12.5), vision.VisionExtractionError),
        ):
            self.http.reset_mock()
            self.http.side_effect = _job(doc)
            with self.subTest(error=error):
                def run():
                    result = vision.extract_segment_with_vision(self.pdf, _triage(), extractor_name="datalab-auto")
                    self.assertEqual(result.model_name, "datalab:fast")
                    return solve_extracted_table(result.table, source_doc_id="doc")
                if error is None:
                    self.assertEqual(len(run().lines), 2)
                else:
                    with self.assertRaises(error):
                        run()
                self.assertEqual(self.http.call_count, 3)

    def test_two_panels_require_exact_native_evidence_for_every_account_and_both_totals(self):
        with pymupdf.open() as document:
            page = document.new_page()
            page.insert_text((200, 25), "Trial Balance")
            for x, title, name in ((30, "Receipts", "Opening Balance"), (300, "Payments", "Closing Balance")):
                page.insert_text((x, 50), title)
                page.insert_text((x, 80), name)
                page.insert_text((x + 175, 80), "100.00")
                page.insert_text((x, 120), "Total")
                page.insert_text((x + 175, 120), "100.00")
            self.pdf.write_bytes(document.tobytes())
        plan = _triage()
        segment = replace(plan.primary_segment, route="digital_deterministic")
        doc = {
            "starts_with_brought_forward": True, "printed_grand_total": ["100", "100"],
            "rows": [
                {"account_name": "Receipts", "row_kind": "header"},
                {"account_name": "Opening Balance", "row_kind": "bf", "opening": "100"},
                {"account_name": "Total", "row_kind": "grand_total", "opening": "100"},
                {"account_name": "Payments", "row_kind": "header"},
                {"account_name": "Closing Balance", "row_kind": "cf", "tx_dr": "100"},
                {"account_name": "Total", "row_kind": "grand_total", "tx_dr": "100"},
            ],
        }
        for change, carry in (({}, False), ({"opening": "99.99"}, False),
                              ({"account_name": "Brought Forward"}, False), ({}, True)):
            with self.subTest(change=change, carry=carry):
                rows = [dict(row) for row in doc["rows"]]
                rows[1].update(change)
                triage = replace(plan, segments=(replace(segment, starts_with_brought_forward=carry),))
                with patch.object(vision, "extract_datalab_pdf", return_value={**doc, "rows": rows}):
                    result = vision.extract_segment_with_vision(self.pdf, triage, extractor_name="datalab-auto")
                if change or carry:
                    with self.assertRaises(TruncatedTrialBalanceError):
                        solve_extracted_table(result.table, source_doc_id="example")
                else:
                    tb = solve_extracted_table(result.table, source_doc_id="example")
                    self.assertEqual([r.current_year_debit for r in tb.lines], [Decimal("100"), Decimal("0")])
                    self.assertEqual(result.table.rows[0].citations[0]["source"], "pdf_text")

    def test_auto_never_retries_a_second_miss_or_loses_first_draft_on_outage(self):
        os.environ.update(STAGE_B_EXTRACTOR="datalab-auto", LLAMA_CLOUD_API_KEY="unused", TABLE_OCR_CACHE="0")
        for second in (_job(_document(credit="11")), [TimeoutError("outage")]):
            self.http.reset_mock()
            self.http.side_effect = _job(_document(credit="12")) + second
            metadata = {}
            with (
                patch.object(stage4_repair, "triage_pdf", return_value=_triage()),
                self.assertRaises(stage4_repair.Stage4RepairError),
            ):
                stage4_repair.ingest_trial_balance(self.pdf, inference_metadata=metadata,
                                                   failure_log_path=self.ledger.with_suffix(".log"))
            self.assertEqual(metadata["review_draft"]["status"], "needs_ca_review")
            self.assertEqual(metadata["stage_b"]["datalab_escalation_failed"], isinstance(second[0], TimeoutError))
            self.assertEqual(len([r for r in self.requests() if r.method == "POST"]), 2)

    def test_corrupt_cache_is_validated_and_replaced(self):
        self.http.side_effect = _job(_document()) + _job(_document())
        extract_datalab_pdf(self.pdf, extraction_mode="fast")
        [entry] = self.cache.glob("*.json")
        self.assertRegex(entry.name, r"^datalab_fast_[0-9a-f]{64}\.json$")
        self.assertNotIn("offline-key", entry.read_text())
        entry.write_text(json.dumps({"page_count": 1, "extraction_schema_json": _document(credit=1.2)}))
        for _ in range(2):
            self.assertEqual(extract_datalab_pdf(self.pdf, extraction_mode="fast"), _document())
        self.assertEqual([r["cache_hit"] for r in self.records()], [False, False, True])

    def test_citations_and_original_page_numbers_survive_segment_cache_and_solver(self):
        with pymupdf.open() as doc:
            for _ in range(3):
                doc.new_page()
            pdf = doc.tobytes()
        data = _document()
        data["rows"][1]["closing_cr_citations"] = [{"block": "/page/1/Table/4", "page": 1}]
        data["rows"].append({"account_name": "Grand Total", "page_number": 2, "row_kind": "grand_total"})
        self.http.side_effect = _job(data, 2)
        for _ in range(2):
            result = vision.extract_segment_with_vision(pdf, _triage((2, 3), 3), extractor_name="datalab-fast")
            self.assertEqual([p.page_number for p in result.pages], [2, 3])
            cash, capital, total = result.table.rows
            self.assertEqual((cash.page_number, capital.page_number, total.page_number), (2, 3, 3))
            self.assertEqual(cash.closing_dr, AMOUNT)
            self.assertIsNone(cash.closing_cr)
            self.assertEqual(cash.citations[0]["field"], "account_name")
            self.assertEqual(cash.citations[0]["text"], "Cash")
            self.assertEqual(cash.citations[0]["bbox"], [10, 20, 30, 40])
            self.assertEqual(capital.citations[0]["page_number"], 3)
            self.assertEqual([bakeoff._row_has_citation(r) for r in result.table.rows], [True, True, False])
            self.assertEqual(result.table.printed_grand_total, (AMOUNT, AMOUNT))
            tb = solve_extracted_table(result.table, source_doc_id="doc")
            self.assertEqual(tb.header.financial_year_end, date(2025, 3, 31))
            self.assertEqual(tb.lines[0].current_year_debit, Decimal("123456.78"))
        self.assertEqual(self.http.call_count, 3)
        with pymupdf.open(stream=_form(self.requests()[0])["file"], filetype="pdf") as upload:
            self.assertEqual(len(upload), 2)

    def test_zero_row_cover_page_tolerated_but_all_empty_segment_fails_closed(self):
        os.environ["TABLE_OCR_CACHE"] = "0"
        with pymupdf.open() as doc:
            for _ in range(3):
                doc.new_page()
            pdf = doc.tobytes()
        data = _document()
        # Cover page is local page 0 (original page 1): no rows cite it.
        # TB rows live on local pages 1-2 (original pages 2-3).
        data["rows"][0]["account_name_citations"] = [{
            "block": "/page/1/Table/4", "page": 1, "text": "Cash", "offset": 7,
            "length": 4, "score": 1.0, "bbox": [10, 20, 30, 40],
        }]
        data["rows"][1] = {
            "account_name": "Capital", "closing_cr": AMOUNT, "page_number": 2,
            "closing_cr_citations": [{"block": "/page/1/Table/5", "page": 1}],
        }
        data["rows"].append({"account_name": "Grand Total", "page_number": 3, "row_kind": "grand_total"})
        self.http.side_effect = _job(data, 3)
        result = vision.extract_segment_with_vision(pdf, _triage((1, 2, 3), 3), extractor_name="datalab-fast")
        self.assertEqual([p.page_number for p in result.pages], [1, 2, 3])
        self.assertEqual(result.pages[0].rows, ())
        self.assertEqual([r.account_name for r in result.table.rows], ["Cash", "Capital", "Grand Total"])
        self.assertEqual([r.page_number for r in result.table.rows], [2, 2, 3])
        cash, capital, _total = result.table.rows
        self.assertEqual(cash.closing_dr, AMOUNT)
        self.assertEqual(cash.citations[0]["page_number"], 2)
        self.assertEqual(cash.citations[0]["field"], "account_name")
        self.assertEqual(cash.citations[0]["text"], "Cash")
        self.assertEqual(cash.citations[0]["bbox"], [10, 20, 30, 40])
        self.assertEqual(capital.citations[0]["page_number"], 2)
        self.assertEqual(capital.citations[0]["field"], "closing_cr")
        tb = solve_extracted_table(result.table, source_doc_id="doc")
        self.assertEqual(tb.lines[0].current_year_debit, Decimal("123456.78"))
        # Entire segment empty still fails closed (upstream has-no-rows path).
        self.http.side_effect = _job({**_document(), "rows": []}, 3)
        with self.assertRaises(vision.VisionExtractionError):
            vision.extract_segment_with_vision(pdf, _triage((1, 2, 3), 3), extractor_name="datalab-fast")
        # Stage-level guard: even a (mocked) empty-rows payload raises.
        with patch.object(vision, "extract_datalab_pdf", return_value={"rows": []}), \
                self.assertRaisesRegex(vision.VisionExtractionError, "no rows for the segment"):
            vision.extract_segment_with_vision(pdf, _triage((1, 2, 3), 3), extractor_name="datalab-fast")
        self.assertEqual(self.http.call_count, 6)

    def test_bakeoff_b2_reuses_fast_then_escalates_only_on_solver_failure(self):
        self.http.side_effect = _job(_document(credit="15.00")) + _job(_document())
        b1 = bakeoff._run_one_arm_pdf("B1", self.pdf, _triage(), "doc")
        b2 = bakeoff._run_one_arm_pdf("B2", self.pdf, _triage(), "doc")
        self.assertFalse(b1.tied_out)
        self.assertTrue(b2.escalated)
        self.assertTrue(b2.tied_out, b2.error)
        self.assertEqual((b2.citation_covered, b2.citation_total), (1, 2))
        self.assertEqual(b1.cost_inr, Decimal("0.0015") * Decimal("83.25"))
        self.assertEqual(b2.cost_inr, Decimal("0.005625") * Decimal("83.25"))
        modes = [_form(req)["extraction_mode"] for req in self.requests() if req.method == "POST"]
        self.assertEqual(modes, [b"fast", b"balanced"])

    def test_real_triage_preserves_conflicting_page_carries_for_the_solver(self):
        pdf = Path(__file__).parent / "fixtures" / "multipage_trial_balance.pdf"
        triage = triage_pdf(pdf)
        self.assertEqual(triage.primary_segment.page_numbers, (1, 2))
        # The printed leaf amounts balance, but the C/F and B/F are on opposite sides.
        data = {"rows": [
            {"account_name": name, "row_kind": kind, "closing_dr": dr, "closing_cr": cr,
             "account_name_citations": [f"/page/{page}/Table/1"]}
            for page, name, kind, dr, cr in (
                (0, "Main Current Account", "ledger", "1000", "0"),
                (0, "Carried Forward", "cf", "1000", "0"),
                (1, "Share Capital", "ledger", "0", "1000"),
                (1, "B/F", "bf", "0", "1000"),
                (1, "Grand Total", "grand_total", "1000", "1000"),
            )
        ]}
        self.http.side_effect = _job(data, 2) + _job(data, 2)
        result = bakeoff._run_one_arm_pdf("B2", pdf, triage, "doc")
        self.assertTrue(result.escalated)
        self.assertFalse(result.tied_out)
        self.assertIn("Conflicting brought and carried balances", result.error)
        self.assertEqual(result.citation_covered, 5)

    def test_integrity_blocks_and_extraction_errors_do_not_escalate(self):
        os.environ["TABLE_OCR_CACHE"] = "0"
        for data in (
            {"rows": [{"account_name": "Difference in Opening Balances", "closing_dr": "10"}]},
            {**_document(), "starts_with_brought_forward": True},
            {"rows": []},
        ):
            with self.subTest(data=data):
                self.http.side_effect = _job(data)
                result = bakeoff._run_one_arm_pdf("B2", self.pdf, _triage(), "doc")
                self.assertTrue(result.error)
                self.assertFalse(result.tied_out)
                self.assertFalse(result.escalated)

    def test_datalab_key_does_not_change_auto_or_arm_a(self):
        self.assertEqual(active_table_ocr_backend(), "none")
        os.environ["LLAMA_CLOUD_API_KEY"] = "offline-llama"
        self.assertEqual(active_table_ocr_backend(), "llamaparse")
        html = (
            "<table><tr><th>Particulars</th><th>Debit</th><th>Credit</th></tr>"
            "<tr><td>Cash</td><td>10</td><td></td></tr>"
            "<tr><td>Capital</td><td></td><td>10</td></tr></table>"
        )
        self.http.side_effect = [
            _response({"id": "file1"}), _response({"id": "parse1"}),
            _response({"status": "COMPLETED", "markdown": {"pages": [{"page_number": 1, "markdown": html}]}}),
        ]
        arm_a = bakeoff._run_one_arm_pdf("A", self.pdf, _triage(), "doc")
        self.assertTrue(arm_a.tied_out, arm_a.error)
        self.assertEqual((arm_a.citation_covered, arm_a.citation_total), (2, 2))
        upload, parse, poll = self.requests()
        self.assertEqual(_form(upload), {"purpose": b"parse", "file": self.pdf.read_bytes()})
        self.assertEqual(json.loads(parse.data)["tier"], "agentic")
        self.assertTrue(poll.full_url.endswith("/api/v2/parse/parse1?expand=markdown"))
        self.assertTrue(all(req.get_header("X-api-key") is None for req in self.requests()))
        digest = sha256(self.pdf.read_bytes()).hexdigest()[:24]
        self.assertTrue((self.cache / f"llamaparse_agentic_{digest}.json").is_file())


if __name__ == "__main__":
    unittest.main()
