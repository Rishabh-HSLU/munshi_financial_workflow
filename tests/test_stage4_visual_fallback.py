"""Offline tests for Tier-2 visual PDF fallback null/blank cells and failure diagnostics."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pymupdf

from src.ai import AIGatewayError
from src.ingest import stage4_repair


class _FakeAIResponse:
    def __init__(self, content: object) -> None:
        self.content = content


def _make_blank_pdf(path: Path, pages: int = 1) -> None:
    with pymupdf.open() as doc:
        for _ in range(pages):
            doc.new_page(width=595, height=842)
        doc.save(str(path))


class _NullBlankTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.pdf = self.dir / "visual_probe.pdf"
        _make_blank_pdf(self.pdf, pages=1)

    def _invoke(
        self,
        payload: object,
        *,
        inference_metadata: dict[str, object] | None,
        call_ai: object | None = None,
        max_pages: int | None = None,
    ):
        def fake_call_ai(messages: list[dict[str, object]], **kwargs: object):
            if isinstance(call_ai, Exception):
                raise call_ai
            if isinstance(call_ai, str):
                raise AIGatewayError(call_ai)
            return _FakeAIResponse(json.dumps(payload))

        patchers = [patch.object(stage4_repair, "call_ai", side_effect=fake_call_ai)]
        if max_pages is not None:
            patchers.append(patch.object(stage4_repair, "VISUAL_FALLBACK_MAX_PAGES", max_pages))
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)
        return stage4_repair._visual_pdf_fallback(
            self.pdf,
            source_doc_id="SRC",
            entity_name=None,
            financial_year_start=date(2020, 4, 1),
            financial_year_end=date(2021, 3, 31),
            timestamp=datetime(2026, 1, 1, tzinfo=timezone.utc),
            user_id="system",
            inference_metadata=inference_metadata,
        )


def _base_payload(lines: list[dict[str, object]], **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "entity_name": "NullCells Corp",
        "financial_year_start": "2020-04-01",
        "financial_year_end": "2021-03-31",
        "opening_difference": None,
        "lines": lines,
    }
    payload.update(overrides)
    return payload


NULL_BLANK_LINES = [
    {"account_name": "Cash", "debit": None, "credit": "500.00"},
    {"account_name": "Sales", "debit": "500.00", "credit": ""},
    {"account_name": "Equity", "debit": "—", "credit": None},
]


class VisualFallbackNullBlankTests(_NullBlankTestCase):
    def test_null_and_blank_cells_normalize_to_zero(self) -> None:
        metadata: dict[str, object] = {}
        tb = self._invoke(
            _base_payload(NULL_BLANK_LINES),
            inference_metadata=metadata,
        )
        self.assertIsNotNone(tb)
        self.assertEqual(
            stage4_repair._visual_fallback_failure_entry(metadata),
            None,
        )
        by_name = {line.account_name: line for line in tb.lines}
        self.assertEqual(set(by_name), {"Cash", "Sales"})
        self.assertEqual(by_name["Cash"].current_year_debit, Decimal("0"))
        self.assertEqual(by_name["Cash"].current_year_credit, Decimal("500.00"))
        self.assertEqual(by_name["Sales"].current_year_debit, Decimal("500.00"))
        self.assertEqual(by_name["Sales"].current_year_credit, Decimal("0"))
        total_dr = sum((line.current_year_debit for line in tb.lines), Decimal("0"))
        total_cr = sum((line.current_year_credit for line in tb.lines), Decimal("0"))
        self.assertEqual(total_dr, total_cr)


class VisualFallbackFailureDiagnosticsTests(_NullBlankTestCase):
    def test_amount_parse_error_is_surfaced(self) -> None:
        payload = _base_payload([{"account_name": "Bad", "debit": "abc", "credit": "1.00"}])
        metadata: dict[str, object] = {}
        tb = self._invoke(payload, inference_metadata=metadata)
        self.assertIsNone(tb)
        entry = stage4_repair._visual_fallback_failure_entry(metadata)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["reason"], "amount_parse_error")

    def test_tie_out_failure_is_surfaced_with_exact_sums(self) -> None:
        payload = _base_payload(
            [
                {"account_name": "Cash", "debit": "100.00", "credit": ""},
                {"account_name": "Sales", "debit": "", "credit": "50.00"},
            ]
        )
        metadata: dict[str, object] = {}
        tb = self._invoke(payload, inference_metadata=metadata)
        self.assertIsNone(tb)
        entry = stage4_repair._visual_fallback_failure_entry(metadata)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["reason"], "tie_out_failed")
        self.assertEqual(entry["line_count"], 2)
        self.assertEqual(entry["sum_dr"], Decimal("100.00"))
        self.assertEqual(entry["sum_cr"], Decimal("50.00"))
        self.assertEqual(entry["diff"], Decimal("50.00"))
        self.assertEqual(
            stage4_repair._visual_fallback_failure_text(metadata),
            "tie_out_failed (line_count=2; sum_dr=100.00; sum_cr=50.00; diff=50.00)",
        )

    def test_max_pages_is_surfaced_with_actual_and_max(self) -> None:
        _make_blank_pdf(self.pdf, pages=2)
        payload = _base_payload(
            [
                {"account_name": "Cash", "debit": "1.00", "credit": "1.00"},
            ]
        )
        metadata: dict[str, object] = {}
        tb = self._invoke(payload, inference_metadata=metadata, max_pages=1)
        self.assertIsNone(tb)
        entry = stage4_repair._visual_fallback_failure_entry(metadata)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["reason"], "max_pages")
        self.assertEqual(entry["actual_pages"], 2)
        self.assertEqual(entry["max_pages"], 1)

    def test_ai_error_is_surfaced(self) -> None:
        metadata: dict[str, object] = {}
        tb = self._invoke(
            _base_payload([]),
            inference_metadata=metadata,
            call_ai=AIGatewayError("provider down"),
        )
        self.assertIsNone(tb)
        entry = stage4_repair._visual_fallback_failure_entry(metadata)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["reason"], "ai_or_json_error")


if __name__ == "__main__":
    unittest.main()
