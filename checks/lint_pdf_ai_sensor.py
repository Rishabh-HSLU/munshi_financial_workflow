#!/usr/bin/env python3
"""Exercise deterministic-first PDF extraction and F12 fallback accounting offline."""
import json
import os
from datetime import date
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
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

        os.environ["AI_MOCK_RESPONSE"] = json.dumps({"rows": [
            {"account_name": "Cash", "debit": "100", "credit": "0"},
            {"account_name": "Capital", "debit": "0", "credit": "100"},
        ]})
        scanned = read(FIXTURES / "blank_text_trial_balance.pdf", "scanned")
        if len(scanned.lines) != 2 or not all(line.source_doc_id == "scanned" and line.timestamp.utcoffset() is not None for line in scanned.lines):
            raise AssertionError("Scanned PDF fallback did not produce valid F1 ledger lines")
        os.environ["AI_MOCK_RESPONSE"] = json.dumps({"rows": [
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
        if len(rows) != 2 or [row["status"] for row in rows] != ["success", "failure"] or any(row["feature"] != "F3" for row in rows):
            raise AssertionError("F12 must record exactly one success and one rejected AI response")
    print("PDF hybrid handoff and F12 rejection sensor: OK")


if __name__ == "__main__":
    main()
