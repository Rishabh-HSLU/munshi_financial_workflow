import json
import os
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import HTTPException
from openpyxl import Workbook

from checks.evals import run_blind_benchmark as benchmark
from src.ai.balance_sheet import HeadSuggestion


def _pack(tmp, *, raw_books=False):
    pack = Path(tmp)
    inputs = pack / "inputs"
    inputs.mkdir()
    workbook = Workbook()
    workbook.active.append(["Ledger Name", "Debit (INR)", "Credit (INR)"])
    workbook.active.append(["Loans & Advances", 10, 0])
    workbook.active.append(["Grants / Donations Received", 0, 10])
    workbook.save(inputs / "tb.xlsx")
    raw = {
        "opening_balances": [],
        "vouchers": [
            {
                "date": "2024-05-01",
                "narration": "Receipt",
                "entries": [
                    {
                        "account": "Loans & Advances",
                        "debit": "10",
                        "credit": "0",
                    },
                    {
                        "account": "Grants / Donations Received",
                        "debit": "0",
                        "credit": "10",
                    },
                ],
            }
        ],
        "audited_target": {"balance_sheet_total": "999"},
    }
    (inputs / "books.json").write_text(json.dumps(raw))
    cases = [
        dict(
            case_id=str(i),
            entity_type="npo_trust",
            company_name="Example Trust",
            financial_year="FY 2024-25",
            scale_factor=1,
            unit="INR",
            input_tb_file="inputs/tb.xlsx",
            sealed_answer_file=f"answers/{i}.json",
        )
        for i in range(3)
    ]
    if raw_books:
        cases[1]["input_raw_books_file"] = "inputs/books.json"
    (pack / "sources.json").write_text(json.dumps({"cases": cases}))
    return pack, cases


class BlindBenchmarkTest(unittest.TestCase):
    def test_sealed_until_all_inputs_finish(self):
        with TemporaryDirectory() as tmp:
            pack, cases = _pack(tmp, raw_books=True)
            original = benchmark.compile_balance_sheet
            calls = []

            def compile_blind(*args, **kwargs):
                calls.append(kwargs["entity_type"])
                if len(calls) == 1:
                    raise HTTPException(422, detail="needs_ca_review")
                statement = original(*args, **kwargs)
                if len(calls) == 4:
                    (pack / "answers").mkdir()
                    for i, case in enumerate(cases):
                        expected = {
                            "balance_sheet_total": "10.01" if i == 2 else "10.00",
                            "income_and_expenditure": {
                                "net_profit_or_surplus": "10.00"
                            },
                        }
                        (pack / case["sealed_answer_file"]).write_text(
                            json.dumps(dict(case, expected_outputs=expected))
                        )
                return statement

            output = pack / "report.json"
            stdout = StringIO()
            with (
                patch.object(benchmark, "compile_balance_sheet", compile_blind),
                redirect_stdout(stdout),
            ):
                # --offline path: deterministic only, fast and free for pytest.
                benchmark.run(pack, output, offline=True)
            self.assertEqual(
                stdout.getvalue().splitlines()[0],
                "Case ID | Entity | Status | BS Diff | P&L Diff | Det Mapped | AI Mapped | Unmapped",
            )
            rows = json.loads(output.read_text())["cases"]
            self.assertEqual(calls, ["npo"] * 4)
            self.assertEqual(
                [row["status"] for row in rows], ["TRIAGE_422", "PASS", "FAIL"]
            )
            self.assertEqual(rows[1]["raw_books"]["status"], "PASS")
            self.assertEqual(rows[2]["bs_diff"], "-0.01")
            self.assertEqual(rows[1]["balance_diff"], "0.00")
            self.assertEqual(
                (rows[1]["det_mapped"], rows[1]["ai_mapped"], rows[1]["unmapped_count"]),
                (2, 0, 0),
            )
            self.assertEqual(json.loads(output.read_text())["diff_unit"], "case_unit")
            with self.assertRaises(ValueError):
                benchmark._file(pack, "inputs", "inputs/../answers/1.json")

    def test_each_difference_blocks_pass_in_native_unit(self):
        # Regression: a 0.01 native-unit miss must report 0.01, never 0.01*scale
        # (the old code scaled Lakhs/Hundreds diffs by 100000/100).
        expected = {
            "balance_sheet_total": "1",
            "income_and_expenditure": {"net_profit_or_surplus": "-1"},
        }
        cases = [
            ("assets", Decimal("0.01"), Decimal("0.01"), Decimal("0")),
            ("equity_and_liabilities", Decimal("0"), Decimal("-0.01"), Decimal("0")),
            ("net_profit", Decimal("0"), Decimal("0"), Decimal("0.01")),
        ]
        for field, bs_diff, balance_diff, pnl_diff in cases:
            with self.subTest(field=field):
                result = dict(
                    status="READY",
                    assets=Decimal(1),
                    equity_and_liabilities=Decimal(1),
                    net_profit=Decimal(-1),
                )
                result[field] += Decimal("0.01")
                benchmark._grade(result, expected)
                self.assertEqual(result["status"], "FAIL")
                self.assertEqual(result["bs_diff"], bs_diff)
                self.assertEqual(result["balance_diff"], balance_diff)
                self.assertEqual(result["pnl_diff"], pnl_diff)

    def test_live_path_counts_deterministic_and_ai_mapped(self):
        with TemporaryDirectory() as tmp:
            pack, _cases = _pack(tmp)
            pack2_cases = json.loads((pack / "sources.json").read_text())["cases"][:1]
            (pack / "sources.json").write_text(json.dumps({"cases": pack2_cases}))
            (pack / "answers").mkdir()
            (pack / "answers/0.json").write_text(json.dumps(dict(
                pack2_cases[0],
                expected_outputs={
                    "balance_sheet_total": "10.00",
                    "income_and_expenditure": {"net_profit_or_surplus": "10.00"},
                },
            )))
            seen = {}

            def fake_suggest(contexts, *, entity_type, user_id, source_doc_id):
                seen.update(entity_type=entity_type, user_id=user_id,
                            source_doc_id=source_doc_id, contexts=dict(contexts))
                return (
                    HeadSuggestion("Loans & Advances", "Loans and advances",
                                   Decimal(1), "det", source="deterministic"),
                    HeadSuggestion("Grants / Donations Received", "Revenue",
                                   Decimal("0.90"), "ai", sub_head="General",
                                   source="ai_suggested"),
                )

            output = pack / "report.json"
            with (
                patch.object(benchmark, "_load_dotenv", lambda *a, **k: None),
                patch.object(benchmark, "suggest_head_mappings", fake_suggest),
                redirect_stdout(StringIO()),
            ):
                scorecard = benchmark.run(pack, output)  # live by default
            row = scorecard["cases"][0]
            self.assertEqual(seen["entity_type"], "npo")
            self.assertEqual((row["det_mapped"], row["ai_mapped"], row["unmapped_count"]), (1, 1, 0))
            self.assertEqual(row["status"], "PASS")

    def test_dotenv_loader_setdefault_and_mock_skip(self):
        with TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".env"
            env_file.write_text(
                "AI_BASE_URL=https://example.invalid/v1\n"
                "AI_API_KEY=from-file\n"
                "USD_TO_INR_RATE=85.00\n"
                "OTHER_SECRET=nope\n"
            )
            with patch.dict(os.environ, {"AI_API_KEY": "from-env"}, clear=True):
                benchmark._load_dotenv(env_file)
                self.assertEqual(os.environ["AI_API_KEY"], "from-env")
                self.assertEqual(os.environ["AI_BASE_URL"], "https://example.invalid/v1")
                self.assertEqual(os.environ["USD_TO_INR_RATE"], "85.00")
                self.assertNotIn("OTHER_SECRET", os.environ)
            with patch.dict(os.environ, {"AI_PROVIDER": "mock"}, clear=True):
                benchmark._load_dotenv(env_file)
                self.assertNotIn("AI_BASE_URL", os.environ)

    def test_cli_defaults_live_with_offline_flag(self):
        self.assertFalse(benchmark._parse_args([]).offline)
        self.assertTrue(benchmark._parse_args(["--offline"]).offline)
