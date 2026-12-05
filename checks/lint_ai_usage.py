#!/usr/bin/env python3
"""Exercise F12 accounting and prevent accidental live network access in tests."""

import io
import json
import os
from decimal import Decimal
from pathlib import Path
import tempfile
import urllib.request
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ai import AIGatewayError, call_ai


def check_rejected_live_cost(ledger_path):
    completion = {
        "choices": [{"message": {"content": "invalid extraction"}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }

    def reject(_content):
        raise ValueError("rejected extraction")

    env = {
        "AI_PROVIDER": "live", "AI_BASE_URL": "https://example.invalid/v1",
        "AI_API_KEY": "offline-sensor", "AI_MODEL_F3": "command-a-vision-07-2025",
        "USD_TO_INR_RATE": "85.00",
    }
    with patch.dict(os.environ, env), patch("urllib.request.urlopen") as request:
        for invalid_envelope in (False, True):
            if invalid_envelope:
                del completion["choices"]
            request.return_value = io.BytesIO(json.dumps(completion).encode())
            try:
                call_ai([], user_id="sensor-user", feature="F3", validate_response=reject)
            except (ValueError, AIGatewayError) as exc:
                expected = "invalid chat completion" if invalid_envelope else "rejected extraction"
                assert expected in str(exc)
            else:
                raise AssertionError("Invalid completion was accepted")
        os.environ["AI_MODEL_F3"] = "unpriced-sensor-model"
        request.reset_mock()
        try:
            call_ai([], user_id="sensor-user", feature="F3")
        except AIGatewayError as exc:
            assert "prices configured" in str(exc)
        else:
            raise AssertionError("Unpriced live model was accepted")
        request.assert_not_called()

    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    billed = rows[2:4]
    assert len(billed) == 2
    for row in billed:
        assert row["status"] == "failure"
        assert (row["input_tokens"], row["output_tokens"]) == (100, 50)
        assert Decimal(row["raw_usd_cost"]) == Decimal("0.00075")
        assert Decimal(row["inr_cost"]) == Decimal("0.06375")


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
        check_rejected_live_cost(ledger_path)
        print("F12 usage ledger and no-live-call sensors: OK")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
