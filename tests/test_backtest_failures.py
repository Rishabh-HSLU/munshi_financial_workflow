import json
import tempfile
import unittest
from pathlib import Path

from checks.backtest_failures import BacktestFailure, log_failure


class BacktestFailureTests(unittest.TestCase):
    def test_record_has_three_attribution_fields_and_appends_as_jsonl(self):
        failure = BacktestFailure("engine", "deterministic_bug", "TB mismatch ₹4,500.00")
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "failures.jsonl"
            log_failure(report, failure)
            log_failure(report, BacktestFailure("ai", "probabilistic_miss", 'Misclassified "Suspense - Old" as Trade Payable'))
            records = [json.loads(line) for line in report.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(set(records[0]), {"layer", "nature", "reason"})
        self.assertEqual(records[0]["reason"], "TB mismatch ₹4,500.00")
        self.assertEqual(records[1]["nature"], "probabilistic_miss")

    def test_rejects_incomplete_or_invalid_failure(self):
        for args in (("worker", "deterministic_bug", "bad layer"),
                     ("engine", "unknown", "bad nature"),
                     ("engine", "deterministic_bug", " ")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                BacktestFailure(*args)


if __name__ == "__main__":
    unittest.main()
