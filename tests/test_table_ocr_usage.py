"""Offline LlamaParse usage accounting tests."""

import json
import os
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.ai import gateway
from src.ai.table_ocr import _llamaparse_usd_per_page, parse_pdf_tables


class TableOCRUsageTests(unittest.TestCase):
    def test_cache_miss_books_exact_page_cost_and_cache_hit_books_zero(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf_path = root / "input.pdf"
            pdf_bytes = b"%PDF-1.7 offline fixture"
            pdf_path.write_bytes(pdf_bytes)
            ledger = root / "usage.jsonl"
            parsed = [(1, "page one"), (2, "page two"), (3, "page three")]
            env = {
                "AI_PROVIDER": "live",
                "AI_USAGE_LEDGER": str(ledger),
                "USD_TO_INR_RATE": "83.25",
                "LLAMA_PARSE_AGENTIC_USD_PER_PAGE": "0.012345",
                "TABLE_OCR_CACHE": "1",
                "TABLE_OCR_CACHE_DIR": str(root / "cache"),
            }
            append_record = gateway._append_record

            def routed_append(record):
                append_record(record)

            with patch.dict(os.environ, env), patch.object(gateway, "_append_record", routed_append), patch(
                "src.ai.table_ocr._parse_with_llamaparse", return_value=parsed,
            ) as parser:
                self.assertEqual(parse_pdf_tables(pdf_path, backend="llamaparse", tier="agentic"), parsed)
                self.assertEqual(parse_pdf_tables(pdf_path, backend="llamaparse", tier="agentic"), parsed)

            parser.assert_called_once_with(pdf_path, pdf_bytes, tier="agentic")
            records = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(records), 2)
            miss, hit = records
            self.assertEqual(miss["feature"], "TABLE_OCR")
            self.assertEqual(miss["model_name"], "llamaparse:agentic")
            self.assertEqual(miss["pages"], 3)
            self.assertFalse(miss["cache_hit"])
            self.assertEqual(Decimal(miss["raw_usd_cost"]), Decimal("0.037035"))
            self.assertEqual(
                Decimal(miss["inr_cost"]),
                Decimal(3) * Decimal("0.012345") * Decimal("83.25"),
            )
            self.assertEqual(hit["pages"], 3)
            self.assertTrue(hit["cache_hit"])
            self.assertEqual(Decimal(hit["raw_usd_cost"]), Decimal("0.00"))
            self.assertEqual(Decimal(hit["inr_cost"]), Decimal("0.00"))

    def test_failed_cache_miss_is_logged_as_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf_path = root / "input.pdf"
            pdf_bytes = b"%PDF-1.7 failed offline fixture"
            pdf_path.write_bytes(pdf_bytes)
            ledger = root / "usage.jsonl"
            env = {
                "AI_PROVIDER": "live",
                "AI_USAGE_LEDGER": str(ledger),
                "USD_TO_INR_RATE": "83.25",
                "TABLE_OCR_CACHE": "1",
                "TABLE_OCR_CACHE_DIR": str(root / "cache"),
            }
            with patch.dict(os.environ, env), patch(
                "src.ai.table_ocr._parse_with_llamaparse", side_effect=RuntimeError("offline failure"),
            ):
                with self.assertRaisesRegex(RuntimeError, "offline failure"):
                    parse_pdf_tables(pdf_path, backend="llamaparse", tier="cost-effective")

            [record] = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(record["status"], "failure")
            self.assertEqual(record["pages"], 0)
            self.assertFalse(record["cache_hit"])
            self.assertEqual(Decimal(record["inr_cost"]), Decimal("0.00"))

    def test_default_rates_cover_each_configured_tier(self):
        expected = {
            "cost_effective": Decimal("0.0045"),
            "agentic": Decimal("0.015"),
            "agentic-plus": Decimal("0.0375"),
        }
        with patch.dict(os.environ, {}, clear=True):
            for tier, rate in expected.items():
                with self.subTest(tier=tier):
                    _tier_name, actual = _llamaparse_usd_per_page(tier)
                    self.assertEqual(actual, rate)


if __name__ == "__main__":
    unittest.main()
