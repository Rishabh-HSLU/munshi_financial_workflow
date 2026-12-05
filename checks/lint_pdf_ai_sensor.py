#!/usr/bin/env python3
"""Exercise deterministic-first PDF extraction and F12 fallback accounting offline."""
from base64 import b64decode
import json
import os
from datetime import date
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from src.ai.gateway import _call_provider
from src.ingest.pdf_trial_balance import read_pdf_trial_balance

FIXTURES = ROOT / "tests" / "fixtures"
START, END = date(2025, 4, 1), date(2026, 3, 31)


def read(path, doc):
    return read_pdf_trial_balance(path, source_doc_id=doc, user_id="sensor-user",
                                  financial_year_start=START, financial_year_end=END)


def main():
    with tempfile.TemporaryDirectory() as temp:
        ledger = Path(temp) / "usage.jsonl"
        os.environ.update(AI_PROVIDER="mock", AI_USAGE_LEDGER=str(ledger), AI_MODEL="pdf-sensor")
        os.environ.pop("AI_MOCK_RESPONSE", None)
        digital = read(FIXTURES / "multipage_trial_balance.pdf", "digital")
        if len(digital.lines) != 2 or ledger.exists():
            raise AssertionError("Clean digital PDF must parse without an AI usage entry")

        os.environ["AI_MOCK_RESPONSE"] = json.dumps({"grand_total": None, "rows": [
            {"account_name": "Cash", "debit": "100", "credit": "0"},
            {"account_name": "Capital", "debit": "0", "credit": "100"},
        ]})
        with patch("src.ai.gateway._call_provider", wraps=_call_provider) as provider:
            scanned = read(FIXTURES / "blank_text_trial_balance.pdf", "scanned")
        provider.assert_called_once()
        assert provider.call_args.kwargs["mock"]
        messages, = provider.call_args.args
        images = [part["image_url"]["url"] for part in messages[0]["content"] if part["type"] == "image_url"]
        assert images, "Offline mock must receive rendered PDF pages"
        for url in images:
            media_type, data = url.split(",", 1)
            png = b64decode(data, validate=True)
            assert media_type == "data:image/png;base64" and png.startswith(b"\x89PNG\r\n\x1a\n")
            assert b"IDAT" in png, "Rendered page PNG must contain image data"
        if len(scanned.lines) != 2 or not all(line.source_doc_id == "scanned" and line.timestamp.utcoffset() is not None for line in scanned.lines):
            raise AssertionError("Scanned PDF fallback did not produce valid F1 ledger lines")
        os.environ["AI_MOCK_RESPONSE"] = json.dumps({"grand_total": None, "rows": [
            {"account_name": "Cash", "debit": "100.01", "credit": "0"},
            {"account_name": "Capital", "debit": "0", "credit": "100"},
        ]})
        try:
            read(FIXTURES / "blank_text_trial_balance.pdf", "bad-ai")
        except ValueError:
            pass
        else:
            raise AssertionError("Unbalanced AI trial balance was accepted")
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        if len(rows) != 3 or [row["status"] for row in rows] != ["success", "failure", "failure"] or any(row["feature"] != "F3" for row in rows):
            raise AssertionError("F12 must record exactly one success and two rejected AI responses")
    print("PDF hybrid handoff and F12 rejection sensor: OK")


if __name__ == "__main__":
    main()
