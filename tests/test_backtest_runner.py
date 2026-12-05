from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks.backtest import Budget, BudgetStop, CaseCalls, CORPUS, main, run_case, run_corpus
from src.ai.gateway import call_ai, use_call_policy


class BacktestRunnerTests(unittest.TestCase):
    def test_plus_reservation_fits_live_budget_and_block_is_attributed(self):
        budget = Budget(Decimal("50"))
        CaseCalls("live", budget).before_request(
            "command-a-plus-05-2026", Decimal("0.0025"), Decimal("0.010"), Decimal(85),
        )
        self.assertEqual(budget.reserved, Decimal("34.816"))
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "AI_USAGE_LEDGER": str(Path(directory) / "usage.jsonl"), "USD_TO_INR_RATE": "85",
            "AI_MODEL_F3": "command-a-vision-07-2025",
        }), patch("src.ai.gateway._call_provider") as provider:
            row = run_case(CORPUS / "salafi_scanned_opening_diff", mode="live", budget=Budget(Decimal(0)))
        provider.assert_not_called()
        self.assertEqual(row.nature, "budget_stop")

    def test_mock_cli_keeps_live_report_and_usage_separate(self):
        with TemporaryDirectory() as directory:
            live = Path(directory) / "backtest_latest.json"
            with patch("checks.backtest.REPORT", live), patch("sys.argv", ["backtest", "--mode", "mock"]), \
                 patch.dict(os.environ, {}, clear=True), patch("checks.backtest.run_corpus", return_value=0) as run:
                self.assertEqual(main(), 0)
                self.assertEqual(os.environ["AI_USAGE_LEDGER"], str(live.with_name("backtest_mock_usage.jsonl")))
            run.assert_called_once_with(CORPUS, live.with_name("backtest_mock.json"),
                                        mode="mock", max_inr_budget=Decimal("50"))

    def test_mock_corpus_uses_no_network_and_scores_all_eight_cases(self):
        with TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            report = Path(directory) / "backtest_latest.json"
            ledger = Path(directory) / "usage.jsonl"
            with patch.dict(os.environ, {"AI_PROVIDER": "live", "AI_USAGE_LEDGER": str(ledger)}):
                with patch("src.ai.gateway.urllib.request.urlopen") as network:
                    exit_code = run_corpus(CORPUS, report, mode="mock", max_inr_budget=Decimal("0"))
            network.assert_not_called()
            payload = json.loads(report.read_text())
            rows = {case["case_id"]: case for case in payload["cases"]}
            self.assertEqual(exit_code, 0)
            self.assertEqual(len(rows), 8)
            self.assertEqual(payload["total_cost_inr"], "0")
            self.assertEqual(rows["isai_ragam_multipage_tb"]["layer"], "validate")
            self.assertEqual(rows["salafi_scanned_opening_diff"]["status"], "pass")
            self.assertIn("Difference in opening balances", rows["salafi_scanned_opening_diff"]["reason"])
            self.assertEqual(rows["mes_institute_multipage_tb"]["nature"], "fixture_contract_error")
            apeejay = rows["apeejay_audited_tb"]
            self.assertIn("2023-03-31", apeejay["reason"])
            self.assertIn("2024-03-31", apeejay["reason"])
            self.assertEqual(sum(case["layer"] == "export" and case["status"] == "pass" for case in rows.values()), 4)
            records = [json.loads(line) for line in ledger.read_text().splitlines()]
            self.assertEqual({row["user_id"] for row in records}, {"system"})
            self.assertEqual({row["inr_cost"] for row in records}, {"0"})

    def test_attribution_detects_export_regression_and_continues(self):
        with TemporaryDirectory() as directory, redirect_stdout(StringIO()):
            report = Path(directory) / "backtest_latest.json"
            with patch.dict(os.environ, {"AI_USAGE_LEDGER": str(Path(directory) / "usage.jsonl")}):
                with patch("checks.backtest.render_csv", side_effect=RuntimeError("export regression")):
                    exit_code = run_corpus(CORPUS, report, mode="mock", max_inr_budget=Decimal("50"))
            rows = json.loads(report.read_text())["cases"]
            self.assertEqual(exit_code, 1)
            self.assertEqual(len(rows), 8)
            failures = [row for row in rows if row["nature"] == "deterministic_bug"]
            self.assertEqual(len(failures), 4)
            self.assertTrue(all(row["layer"] == "export" and "export regression" in row["reason"] for row in failures))

    def test_live_invalid_ocr_is_a_probabilistic_miss_and_records_billed_usage(self):
        with TemporaryDirectory() as directory:
            ledger = Path(directory) / "usage.jsonl"
            env = {"AI_PROVIDER": "mock", "AI_USAGE_LEDGER": str(ledger), "USD_TO_INR_RATE": "85"}
            response = {
                "usage": {"prompt_tokens": 100, "completion_tokens": 10},
                "choices": [{"message": {"content": "unreadable"}}],
            }
            with patch.dict(os.environ, env):
                with patch("src.ai.gateway._call_provider", return_value=response) as provider:
                    row = run_case(CORPUS / "salafi_scanned_opening_diff",
                                   mode="live", budget=Budget(Decimal("50")))
            provider.assert_called_once()
            self.assertEqual((row.status, row.layer, row.nature), ("fail", "ingest", "probabilistic_miss"))
            self.assertEqual(Decimal(row.cost_inr), Decimal("0.02975"))
            record = json.loads(ledger.read_text())
            self.assertEqual((record["user_id"], record["status"]), ("system", "failure"))
            self.assertEqual(record["inr_cost"], row.cost_inr)

    def test_budget_blocks_before_next_provider_request(self):
        budget = Budget(Decimal("35"))
        calls = CaseCalls("live", budget)
        response = {
            "usage": {"prompt_tokens": 10000, "completion_tokens": 0},
            "choices": [{"message": {"content": "ok"}}],
        }
        with TemporaryDirectory() as directory:
            ledger = Path(directory) / "usage.jsonl"
            env = {"AI_USAGE_LEDGER": str(ledger), "USD_TO_INR_RATE": "85"}
            with patch.dict(os.environ, env), use_call_policy(calls):
                with patch("src.ai.gateway._call_provider", return_value=response) as provider:
                    call_ai([], user_id="system", feature="F3")
                    with self.assertRaisesRegex(BudgetStop, "next request can cost"):
                        call_ai([], user_id="system", feature="F3")
                    provider.assert_called_once_with(
                        [], mock=False, model="command-a-vision-07-2025", max_output_tokens=8192,
                    )
            self.assertEqual(budget.spent, Decimal("2.125"))
            records = [json.loads(line) for line in ledger.read_text().splitlines()]
            self.assertEqual([record["status"] for record in records], ["success", "failure"])
            self.assertEqual(records[1]["inr_cost"], "0")

    def test_missing_live_usage_retains_reservation_and_blocks_later_calls(self):
        budget = Budget(Decimal("100"))
        with TemporaryDirectory() as directory:
            env = {"AI_USAGE_LEDGER": str(Path(directory) / "usage.jsonl"), "USD_TO_INR_RATE": "85"}
            with patch.dict(os.environ, env), use_call_policy(CaseCalls("live", budget)):
                with patch("src.ai.gateway._call_provider", return_value={}) as provider:
                    with self.assertRaisesRegex(RuntimeError, "invalid token usage"):
                        call_ai([], user_id="system", feature="F3")
                    with self.assertRaisesRegex(BudgetStop, "no reliable usage"):
                        call_ai([], user_id="system", feature="F3")
                    provider.assert_called_once()
            self.assertGreater(budget.reserved, 0)
