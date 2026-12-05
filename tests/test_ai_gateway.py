import json
import os
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.ai import AIGatewayError, UsageRecord, call_ai


class AIGatewayTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.ledger = Path(self.temporary.name) / "usage.jsonl"
        self.env = patch.dict(os.environ, {
            "AI_USAGE_LEDGER": str(self.ledger), "AI_PROVIDER": "mock",
            "AI_MODEL": "offline-test", "USD_TO_INR_RATE": "85.00",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def records(self):
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]

    def test_mock_call_has_exact_success_record(self):
        result = call_ai([], user_id="u-1", source_doc_id="doc-1", feature="mapping")
        self.assertEqual(result.model_name, "offline-test")
        row = self.records()[0]
        self.assertEqual(row["status"], "success")
        self.assertEqual(Decimal(row["raw_usd_cost"]), Decimal("0"))
        self.assertEqual(Decimal(row["inr_cost"]), Decimal("0"))

    def test_missing_user_is_rejected_and_failure_is_logged(self):
        with self.assertRaisesRegex(ValueError, "user_id is required"):
            call_ai([], user_id=None, source_doc_id="doc-2", feature="mapping")
        row = self.records()[0]
        self.assertEqual((row["user_id"], row["status"]), ("(missing)", "failure"))

    def test_live_missing_exchange_rate_fails_and_logs(self):
        os.environ["AI_PROVIDER"] = "live"
        os.environ.pop("USD_TO_INR_RATE", None)
        with self.assertRaisesRegex(AIGatewayError, "USD_TO_INR_RATE is required"):
            call_ai([], user_id="system", source_doc_id="backtest", feature="backtest")
        self.assertEqual(self.records()[0]["status"], "failure")

    def test_usage_record_rejects_float_cost(self):
        with self.assertRaises(ValueError):
            UsageRecord("u", "d", "f", "m", 0, 0, 0.0, Decimal("0"), "success")

    def test_live_call_cost_is_decimal_and_logged(self):
        os.environ["AI_PROVIDER"] = "live"
        os.environ["AI_BASE_URL"] = "https://example.invalid/v1"
        os.environ["AI_API_KEY"] = "test-key"
        os.environ["AI_MODEL"] = "configured-model"
        completion = {
            "model": "provider-model", "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps(completion).encode()
        with patch("src.ai.gateway.urllib.request.urlopen", return_value=Response()) as request:
            call_ai([], user_id="u", source_doc_id="d", feature="f",
                    input_usd_per_1k=Decimal("0.01"), output_usd_per_1k=Decimal("0.02"))
        self.assertEqual(request.call_args.kwargs["timeout"], 120)
        row = self.records()[0]
        self.assertEqual(Decimal(row["raw_usd_cost"]), Decimal("0.002"))
        self.assertEqual(Decimal(row["inr_cost"]), Decimal("0.17000"))


if __name__ == "__main__":
    unittest.main()
