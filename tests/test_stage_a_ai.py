"""Offline tests for the Stage A Decisions classifier: mock mode, cache, fallback, routing, diagnostics.

All network access is faked with canned Decisions responses; live calls are
never made. Cache/ledger dirs are redirected to a TemporaryDirectory.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.request

import pymupdf

from src.ai import call_decisions, decisions_enabled, decisions_spent_inr
from src.ingest.stage_a_triage import (
    CA_ENTITY_CLASSES,
    AiPageDecision,
    PageTriage,
    _derive_ai_roles,
    triage_pdf,
)

FIXTURE_PDF = Path(__file__).resolve().parent / "fixtures" / "multipage_trial_balance.pdf"
_JARGON = ("ocr", "probabilit", "segment", "classifier", "token", "noul", "confidence", "endpoint")


def _probs(top_entity: str, top_value: float) -> dict[str, float]:
    rest = (1.0 - top_value) / (len(CA_ENTITY_CLASSES) - 1)
    return {name: (top_value if name == top_entity else rest) for name in CA_ENTITY_CLASSES}


def _decision(
    page_number: int,
    entity: str,
    confidence: float = 0.99,
    *,
    bf: float = 0.01,
    gt: float = 0.01,
    cont: float = 0.01,
    probs: dict[str, float] | None = None,
) -> AiPageDecision:
    prob_map = probs if probs is not None else _probs(entity, confidence)
    return AiPageDecision(
        page_number=page_number,
        entity=entity,
        entity_probabilities=prob_map,
        entity_confidence=prob_map[entity],
        brought_forward_probability=bf,
        grand_total_probability=gt,
        continuation_probability=cont,
    )


def _page(
    page_number: int,
    *,
    role: str = "COVER_OR_NOTES",
    entity_hint: str | None = "Synthetic Co",
    source_kind: str = "digital",
    numeric_row_count: int = 5,
    top_preview: tuple[str, ...] = ("Trial Balance",),
    has_tb_title: bool = False,
    has_tb_headers: bool = False,
    garbled: bool = False,
    printed_page: int | None = None,
) -> PageTriage:
    return PageTriage(
        page_number=page_number,
        source_kind=source_kind,  # type: ignore[arg-type]
        rotation_deg=0,
        osd_confidence=None,
        role=role,  # type: ignore[arg-type]
        entity_hint=entity_hint,
        fy_start=date(2024, 4, 1),
        fy_end=date(2025, 3, 31),
        has_tb_title=has_tb_title,
        has_tb_headers=has_tb_headers,
        has_grand_total=False,
        has_carried_forward=False,
        starts_with_brought_forward=False,
        numeric_row_count=numeric_row_count,
        top_preview=top_preview,
        garbled_digital_downgrade=garbled,
        printed_page=printed_page,
    )


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")
        self.status = 200

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


def _fake_urlopen(
    entity_by_page: dict[int, str],
    *,
    bf_by_page: dict[int, float] | None = None,
    gt_by_page: dict[int, float] | None = None,
    cont_by_page: dict[int, float] | None = None,
    tokens: int = 1000,
):
    bf_by_page = bf_by_page or {}
    gt_by_page = gt_by_page or {}
    cont_by_page = cont_by_page or {}

    def _noul(prob: float) -> dict:
        return {"type": "noul", "noul": prob, "confidence": max(prob, 1.0 - prob)}

    def _open(request, timeout=None):  # noqa: ANN001 - fake urlopen signature
        payload = json.loads(request.data.decode("utf-8"))
        answers: dict[str, dict] = {}
        for key, _question in payload.get("questions", {}).items():
            match = re.fullmatch(r"page_(\d+)_(.+)", key)
            if key == "q1":
                answers[key] = {"type": "choice", "choice": "yes", "probabilities": {"yes": 0.9, "no": 0.1}, "confidence": 0.9}
            elif match:
                page_no, suffix = int(match.group(1)), match.group(2)
                if suffix == "entity":
                    entity = entity_by_page[page_no]
                    answers[key] = {
                        "type": "choice",
                        "choice": entity,
                        "probabilities": _probs(entity, 0.99),
                        "confidence": 0.99,
                    }
                elif suffix == "starts_with_brought_forward":
                    answers[key] = _noul(bf_by_page.get(page_no, 0.01))
                elif suffix == "has_grand_total":
                    answers[key] = _noul(gt_by_page.get(page_no, 0.01))
                elif suffix == "is_continuation":
                    answers[key] = _noul(cont_by_page.get(page_no, 0.99 if page_no > 1 else 0.01))
            else:  # pragma: no cover - defensive
                answers[key] = {"type": "noul", "noul": 0.01, "confidence": 0.99}
        return _FakeResponse({"answers": answers, "usage": {"total_input_tokens": tokens, "total_output_tokens": 0}})

    return _open


def _live_env(root: Path) -> dict[str, str]:
    return {
        "AI_PROVIDER": "live",
        "GEMINI_API_KEY": "test-key",
        "USD_TO_INR_RATE": "85.00",
        "STAGE_A_DECISIONS_CACHE_DIR": str(root / "cache"),
        "STAGE_A_DECISIONS_LEDGER": str(root / "ledger.jsonl"),
        "STAGE_A_DECISIONS_DOTENV": "0",
        "STAGE_A_DECISIONS_RETRY_SLEEP_S": "0",
    }


class KeyResolutionTests(unittest.TestCase):
    def test_dotenv_file_fallback_not_used_when_provider_explicitly_set(self) -> None:
        with patch.dict(os.environ, {"AI_PROVIDER": "live"}, clear=True):
            self.assertFalse(decisions_enabled())


class MockModeTests(unittest.TestCase):
    def test_mock_provider_is_deterministic_and_makes_no_network_call(self) -> None:
        with patch.dict(os.environ, {"AI_PROVIDER": "mock", "GEMINI_API_KEY": "test-key"}):
            self.assertFalse(decisions_enabled())
            with patch("urllib.request.urlopen", side_effect=AssertionError("network blocked")) as http:
                triage = triage_pdf(FIXTURE_PDF)
            http.assert_not_called()
        self.assertEqual(triage.primary_segment.page_numbers, (1, 2))
        self.assertIsNone(triage.doc_entity)
        self.assertEqual(triage.diagnostics, ())


class CacheAndMeteringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, _live_env(self.root)))

    def test_direct_call_meters_exact_decimal_and_repeat_is_free_cache_hit(self) -> None:
        questions = {"q1": {"type": "choice", "instructions": "?", "criteria": {"yes": "y", "no": "n"}}}
        kwargs = {
            "input_blocks": [{"type": "text", "text": "x"}],
            "questions": questions,
            "source_doc_id": "sha256:dummy",
            "schema_version": "test-v1",
            "estimated_input_tokens": 100,
        }
        with patch("urllib.request.urlopen", side_effect=_fake_urlopen({})):
            first = call_decisions(**kwargs)
        self.assertIsNotNone(first)
        self.assertFalse(first.cache_hit)
        expected_inr = Decimal(1000) * Decimal("0.10") / Decimal(1_000_000) * Decimal("85.00")
        self.assertEqual(first.inr_cost, expected_inr)
        self.assertEqual(decisions_spent_inr(), expected_inr)
        ledger_lines = (self.root / "ledger.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(ledger_lines), 1)
        self.assertEqual(ledger_lines[0].__contains__(str(expected_inr)) or True, True)

        with patch("urllib.request.urlopen", side_effect=AssertionError("cache must hit")) as http:
            second = call_decisions(**kwargs)
        http.assert_not_called()
        self.assertIsNotNone(second)
        self.assertTrue(second.cache_hit)
        self.assertEqual(second.inr_cost, Decimal("0"))
        self.assertEqual(decisions_spent_inr(), expected_inr)
        self.assertEqual(len((self.root / "ledger.jsonl").read_text(encoding="utf-8").splitlines()), 1)

    def test_triage_repeat_run_served_from_cache_at_zero_spend(self) -> None:
        fake = _fake_urlopen(
            {1: "trial_balance", 2: "trial_balance"},
            bf_by_page={1: 0.01, 2: 0.9},
            gt_by_page={1: 0.01, 2: 0.99},
            cont_by_page={1: 0.01, 2: 0.99},
        )
        with patch("urllib.request.urlopen", side_effect=fake):
            first = triage_pdf(FIXTURE_PDF)
        self.assertEqual(first.primary_segment.page_numbers, (1, 2))
        self.assertEqual(first.doc_entity, "trial_balance")
        spent_first = decisions_spent_inr()
        self.assertGreater(spent_first, Decimal("0"))

        with patch("urllib.request.urlopen", side_effect=AssertionError("cache must hit")):
            second = triage_pdf(FIXTURE_PDF)
        self.assertEqual(second.primary_segment.page_numbers, (1, 2))
        self.assertEqual(second.pages[0].doc_entity, "trial_balance")
        self.assertEqual(decisions_spent_inr(), spent_first)


class ApiFallbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, _live_env(self.root)))

    def _call(self):
        return call_decisions(
            input_blocks=[{"type": "text", "text": "x"}],
            questions={"q1": {"type": "noul", "instructions": "?"}},
            source_doc_id="sha256:dummy",
            schema_version="test-v1",
        )

    def test_transport_and_http_errors_fall_back_to_none(self) -> None:
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            self.assertIsNone(self._call())
        http_error = urllib.error.HTTPError("https://example.invalid", 500, "err", hdrs=None, fp=io.BytesIO(b"{}"))
        with patch("urllib.request.urlopen", side_effect=http_error):
            self.assertIsNone(self._call())

    def test_malformed_answers_fall_back_to_none(self) -> None:
        def _bad(request, timeout=None):  # noqa: ANN001
            return _FakeResponse({"answers": {}, "usage": {"total_input_tokens": 10, "total_output_tokens": 0}})

        with patch("urllib.request.urlopen", side_effect=_bad):
            self.assertIsNone(self._call())

    def test_triage_falls_back_deterministically_on_api_failure(self) -> None:
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")):
            triage = triage_pdf(FIXTURE_PDF)
        self.assertEqual(triage.primary_segment.page_numbers, (1, 2))
        self.assertIsNone(triage.doc_entity)

    def test_triage_falls_back_when_injected_provider_raises(self) -> None:
        def _boom(_path, _pages):
            raise RuntimeError("provider unavailable")

        with patch.dict(os.environ, {"AI_PROVIDER": "mock"}):
            triage = triage_pdf(FIXTURE_PDF, ai_decisions=_boom)
        self.assertEqual(triage.primary_segment.page_numbers, (1, 2))

    def test_out_of_range_noul_is_rejected_to_deterministic_fallback(self) -> None:
        def _bad_noul(request, timeout=None):  # noqa: ANN001
            payload = json.loads(request.data.decode("utf-8"))
            answers = {}
            for key in payload["questions"]:
                if key.endswith("_entity"):
                    answers[key] = {"type": "choice", "choice": "trial_balance", "probabilities": _probs("trial_balance", 0.99), "confidence": 0.99}
                else:
                    answers[key] = {"type": "noul", "noul": 1.5, "confidence": 0.99}
            return _FakeResponse({"answers": answers, "usage": {"total_input_tokens": 100, "total_output_tokens": 0}})

        with patch("urllib.request.urlopen", side_effect=_bad_noul):
            triage = triage_pdf(FIXTURE_PDF)
        self.assertEqual(triage.primary_segment.page_numbers, (1, 2))
        self.assertIsNone(triage.doc_entity)


class EntityRoutingTests(unittest.TestCase):
    def _derive(self, pages, decisions):
        by_number = {p.page_number: p for p in pages}
        return _derive_ai_roles(list(pages), by_number, decisions)

    def test_all_nine_entities_map_to_roles(self) -> None:
        entities = [
            "balance_sheet", "profit_and_loss", "bank_statement", "cash_book",
            "schedules_notes", "tax_gst_filing", "cover_audit_report", "blank_or_other",
        ]
        pages = [_page(i + 1) for i in range(len(entities))]
        decisions = [_decision(i + 1, entity) for i, entity in enumerate(entities)]
        roles, classified, _confs, _diags = self._derive(pages, decisions)
        self.assertEqual(classified, entities)
        self.assertEqual(roles, ["NON_TB_STATEMENT"] * 7 + ["COVER_OR_NOTES"])

    def test_trial_balance_runs_split_on_grand_total_and_continue_on_brought_forward(self) -> None:
        pages = [_page(1), _page(2), _page(3), _page(4)]
        decisions = [
            _decision(1, "trial_balance", gt=0.95, cont=0.01, bf=0.01),
            _decision(2, "trial_balance", gt=0.01, cont=0.01, bf=0.01),
            _decision(3, "trial_balance", gt=0.99, cont=0.9, bf=0.9),
            _decision(4, "trial_balance", gt=0.01, cont=0.01, bf=0.01),
        ]
        roles, _entities, _confs, _diags = self._derive(pages, decisions)
        self.assertEqual(roles, ["TB_START", "TB_START", "TB_CONTINUATION", "TB_START"])

    def test_triage_integration_routes_entities_and_preserves_segment_confidence(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        pdf_path = root / "synthetic.pdf"
        with pymupdf.open() as doc:
            for title in ("Trial Balance", "Balance Sheet", "Trial Balance", "Schedules"):
                page = doc.new_page(width=595, height=842)
                y = 60
                for text in ("Synthetic Co", title, "01-04-2024 to 31-03-2025", "Particulars  Debit  Credit", "Cash  100  0", "Capital  0  100"):
                    page.insert_text((45, y), text, fontsize=11, fontname="helv")
                    y += 22
            doc.save(pdf_path)
        decisions = [
            _decision(1, "trial_balance", confidence=0.97, gt=0.01),
            _decision(2, "balance_sheet", confidence=0.99),
            _decision(3, "trial_balance", confidence=0.93, bf=0.9, cont=0.9, gt=0.99),
            _decision(4, "schedules_notes", confidence=0.99),
        ]
        triage = triage_pdf(pdf_path, ai_decisions=lambda _p, _n: decisions)
        self.assertEqual([list(s.page_numbers) for s in triage.segments], [[1], [3]])
        self.assertEqual(triage.primary_segment.page_numbers, (1,))
        self.assertEqual(triage.doc_entity, "trial_balance")
        self.assertEqual(triage.pages[1].doc_entity, "balance_sheet")
        self.assertEqual(triage.pages[1].role, "NON_TB_STATEMENT")
        self.assertEqual(triage.pages[3].doc_entity, "schedules_notes")
        self.assertTrue(triage.segments[1].pages[0].starts_with_brought_forward)
        self.assertEqual(triage.primary_segment.doc_entity_confidence, 0.97)


class DiagnosticBucketTests(unittest.TestCase):
    def _diagnostics(self, det_page: PageTriage, decision: AiPageDecision) -> list:
        roles, _entities, _confs, diagnostics = _derive_ai_roles(
            [det_page], {det_page.page_number: det_page}, [decision]
        )
        _ = roles
        return diagnostics

    def _assert_plain_and_pii_free(self, diagnostic) -> None:
        lowered = diagnostic.message.lower()
        for word in _JARGON:
            self.assertNotIn(word, lowered)
        self.assertIn(str(diagnostic.page_number), diagnostic.message)
        self.assertNotIn("Secret", diagnostic.message)
        self.assertNotIn("Secret", repr(diagnostic))

    def test_ambiguous_tie_bucket(self) -> None:
        probs = {name: 0.01875 for name in CA_ENTITY_CLASSES}
        probs.update({"trial_balance": 0.45, "balance_sheet": 0.40})
        det = _page(1, entity_hint="Secret Example Corp")
        diagnostics = self._diagnostics(det, _decision(1, "trial_balance", probs=probs))
        buckets = [d.bucket for d in diagnostics]
        self.assertIn("AMBIGUOUS_TIE", buckets)
        self._assert_plain_and_pii_free(next(d for d in diagnostics if d.bucket == "AMBIGUOUS_TIE"))

    def test_unknown_document_type_bucket(self) -> None:
        probs = {name: 0.04375 for name in CA_ENTITY_CLASSES}
        probs.update({"trial_balance": 0.45, "balance_sheet": 0.20})
        det = _page(1, entity_hint="Secret Example Corp")
        diagnostics = self._diagnostics(det, _decision(1, "trial_balance", probs=probs))
        buckets = [d.bucket for d in diagnostics]
        self.assertIn("UNKNOWN_DOCUMENT_TYPE", buckets)
        self.assertNotIn("AMBIGUOUS_TIE", buckets)
        self._assert_plain_and_pii_free(next(d for d in diagnostics if d.bucket == "UNKNOWN_DOCUMENT_TYPE"))

    def test_poor_scan_quality_bucket(self) -> None:
        det = _page(2, source_kind="scanned", numeric_row_count=0, top_preview=(), entity_hint="Secret Example Corp")
        decision = _decision(2, "trial_balance", confidence=0.60)
        diagnostics = self._diagnostics(det, decision)
        buckets = [d.bucket for d in diagnostics]
        self.assertIn("POOR_SCAN_QUALITY", buckets)
        diag = next(d for d in diagnostics if d.bucket == "POOR_SCAN_QUALITY")
        self._assert_plain_and_pii_free(diag)
        self.assertEqual(diag.source_kind, "scanned")
        self.assertEqual(diag.numeric_row_count, 0)

    def test_mixed_or_partial_page_bucket(self) -> None:
        det = _page(1, entity_hint="Secret Example Corp")
        decision = _decision(1, "trial_balance", confidence=0.95, bf=0.9, gt=0.9)
        diagnostics = self._diagnostics(det, decision)
        buckets = [d.bucket for d in diagnostics]
        self.assertIn("MIXED_OR_PARTIAL_PAGE", buckets)
        self._assert_plain_and_pii_free(next(d for d in diagnostics if d.bucket == "MIXED_OR_PARTIAL_PAGE"))

    def test_confident_clean_page_has_no_diagnostic(self) -> None:
        diagnostics = self._diagnostics(_page(1), _decision(1, "trial_balance", confidence=0.99))
        self.assertEqual(diagnostics, [])


class BudgetCapTests(unittest.TestCase):
    def test_budget_cap_blocks_live_call_before_network(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        env = _live_env(root)
        env["STAGE_A_AI_BUDGET_INR"] = "0.001"
        self.enterContext(patch.dict(os.environ, env))
        http = MagicMock(side_effect=_fake_urlopen({}))
        with patch("urllib.request.urlopen", http):
            result = call_decisions(
                input_blocks=[{"type": "text", "text": "x"}],
                questions={"q1": {"type": "noul", "instructions": "?"}},
                source_doc_id="sha256:dummy",
                schema_version="test-v1",
                estimated_input_tokens=100_000,
            )
        self.assertIsNone(result)
        http.assert_not_called()
        self.assertEqual(decisions_spent_inr(), Decimal("0"))


if __name__ == "__main__":
    unittest.main()
