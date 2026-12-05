#!/usr/bin/env python3
"""Exercise F12 accounting and prevent accidental live network access in tests."""

import json
import os
from decimal import Decimal
from pathlib import Path
import tempfile
import urllib.request
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ai import call_ai


def main() -> int:
    with tempfile.TemporaryDirectory() as temporary:
        ledger_path = Path(temporary) / "usage.jsonl"
        os.environ["AI_USAGE_LEDGER"] = str(ledger_path)
        os.environ["AI_PROVIDER"] = "mock"
        os.environ["AI_MODEL"] = "sensor-mock"
        original_urlopen = urllib.request.urlopen

        def blocked(*args, **kwargs):
            raise AssertionError("Live HTTP attempted by AI tests; force AI_PROVIDER=mock")

        urllib.request.urlopen = blocked
        try:
            call_ai([], user_id="sensor-user", source_doc_id="doc-1", feature="sensor")
            try:
                call_ai([], user_id=None, source_doc_id="doc-2", feature="sensor")
            except ValueError:
                pass
            else:
                raise AssertionError("Missing user_id was accepted; supply an ID or 'system'")
        finally:
            urllib.request.urlopen = original_urlopen
        rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
        if len(rows) != 2 or [row["status"] for row in rows] != ["success", "failure"]:
            raise AssertionError("Every success and failure must append one F12 usage record")
        for row in rows:
            if row["user_id"] == "" or row["input_tokens"] != 0 or row["output_tokens"] != 0:
                raise AssertionError("Usage record is missing required identity/token fields")
            if Decimal(row["raw_usd_cost"]) != 0 or Decimal(row["inr_cost"]) != 0:
                raise AssertionError("Mock costs must be exact Decimal zero values")
        print("F12 usage ledger and no-live-call sensors: OK")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
