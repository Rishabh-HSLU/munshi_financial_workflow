from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date
from decimal import Decimal
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pymupdf
from openpyxl import Workbook

from checks.backtest import Budget, BudgetStop, CaseCalls, CaseResult, CORPUS, _save_draft, _write_exports, main, run_case, run_corpus
from src.ai.gateway import call_ai, use_call_policy
from src.engine.balance_sheet import compile_balance_sheet
from src.ingest.pdf_trial_balance import read_pdf_trial_balance


class BacktestRunnerTests(unittest.TestCase):
    def setUp(self):
        # Hermetic against a sourced .env: ambient AI_MODEL*/AI_BASE_URL*/
        # AI_API_KEY* routing must not leak into deterministic budget/cost
        # assertions (each test sets the routing it needs explicitly).
        self._env_guard = patch.dict(os.environ)
        self._env_guard.start()
        self.addCleanup(self._env_guard.stop)
        for key in list(os.environ):
            if key.startswith(("AI_MODEL", "AI_BASE_URL", "AI_API_KEY")):
                del os.environ[key]

    def test_case_outputs_are_replaced_and_periods_remain_flat(self):
        with TemporaryDirectory() as temporary, patch("checks.backtest.DRAFT_ROOT", Path(temporary)):
            root = Path(temporary)
            stale = root / "sample/old/random/statement.pdf"
            stale.parent.mkdir(parents=True)
            stale.write_bytes(b"stale")
            untouched = root / "other/statement-2024-03-31.pdf"
            untouched.parent.mkdir()
            untouched.write_bytes(b"other")

            def grade(directory, calls, drafts, exports):
                for year in (2023, 2024):
                    paths = _write_exports({"pdf": b"fresh"}, directory.name, date(year, 3, 31))
                    self.assertEqual(Path(paths["pdf"]), root / f"sample/statement-{year}-03-31.pdf")
                return CaseResult("sample", "pass", "export", None, "verified", "0")

            with patch("checks.backtest._grade_case", side_effect=grade):
                for _ in range(2):
                    run_case(root / "sample", mode="mock", budget=Budget(Decimal(0)))
                    self.assertEqual(sorted(p.name for p in (root / "sample").iterdir()),
                                     ["statement-2023-03-31.pdf", "statement-2024-03-31.pdf"])
            self.assertEqual(untouched.read_bytes(), b"other")
            # A later rejected case must not leave earlier passing exports behind.
            with patch("checks.backtest._grade_case", return_value=CaseResult(
                "sample", "pass", "validate", None, "rejected", "0",
            )):
                run_case(root / "sample", mode="mock", budget=Budget(Decimal(0)))
            self.assertFalse((root / "sample").exists())

    def test_gemini_flash_lite_has_verified_token_bound(self):
        # Verified input limit 1,048,576 (Google Gemini API model docs);
        # reservation is the exact Decimal worst case at the F3 output cap.
        from checks.backtest import CONTEXT_LIMITS
        self.assertEqual(CONTEXT_LIMITS["gemini-3.5-flash-lite"], 1_048_576)
        budget = Budget(Decimal("50"))
        CaseCalls("live", budget).before_request(
            "gemini-3.5-flash-lite", Decimal("0.0003"), Decimal("0.0025"), Decimal(85),
        )
        expected = (Decimal(1_048_576) * Decimal("0.0003")
                    + Decimal(8192) * Decimal("0.0025")) * Decimal(85) / 1000
        self.assertEqual(budget.reserved, expected)

    def test_plus_reservation_fits_live_budget_and_block_is_attributed(self):
        budget = Budget(Decimal("50"))
        CaseCalls("live", budget).before_request(
            "command-a-plus-05-2026", Decimal("0.0025"), Decimal("0.010"), Decimal(85),
        )
        self.assertEqual(budget.reserved, Decimal("34.816"))
        with TemporaryDirectory() as directory, patch.dict(os.environ, {
            "AI_USAGE_LEDGER": str(Path(directory) / "usage.jsonl"), "USD_TO_INR_RATE": "85",
            "AI_MODEL_F3": "command-a-vision-07-2025",
        }), patch("src.ai.gateway._call_provider") as provider, \
             patch("src.ingest.pdf_trial_balance.call_ai", wraps=call_ai):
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
                                        mode="mock", max_inr_budget=Decimal("50"), case_ids=())

    def test_cli_filters_to_requested_cases_and_rejects_unknown_ids(self):
        selected = ["napc_radiance_llp", "picard_angst_pvt_ltd"]
        args = ["backtest", "--mode", "mock", "--case", selected[0], "--case", selected[1]]
        with TemporaryDirectory() as directory, redirect_stdout(StringIO()), \
             patch("checks.backtest.REPORT", Path(directory) / "backtest_latest.json"), \
             patch.dict(os.environ, {"AI_USAGE_LEDGER": str(Path(directory) / "usage.jsonl")}), \
             patch("src.ai.gateway.urllib.request.urlopen") as network:
            with patch("sys.argv", args):
                self.assertEqual(main(), 0)
            report = Path(directory) / "backtest_mock.json"
            payload = json.loads(report.read_text())
            self.assertCountEqual([case["case_id"] for case in payload["cases"]], selected)
            self.assertEqual(Decimal(payload["total_cost_inr"]), 0)
            with patch("sys.argv", [*args, "--case", "unknown"]), patch("sys.stderr", StringIO()) as stderr, \
                 patch("checks.backtest.run_case") as run:
                with self.assertRaises(SystemExit) as error:
                    main()
                self.assertEqual(error.exception.code, 2)
                self.assertIn("Unknown backtest case ID(s): unknown", stderr.getvalue())
                run.assert_not_called()
            network.assert_not_called()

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
            self.assertEqual(list(rows), [
                "solar91_pvt_ltd", "picard_angst_pvt_ltd", "napc_radiance_llp",
                "svt_partnership", "salafi_scanned_opening_diff", "isai_ragam_multipage_tb",
                "mes_institute_multipage_tb", "apeejay_audited_tb",
            ])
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

    def test_ca_review_continues_through_verified_draft_exports(self):
        case = "napc_radiance_llp"
        original = CaseCalls.mock_response

        def response(calls, feature):
            if feature == "F6":
                calls.mock_mapping["NAPC Limited"]["confidence"] = "0.79"
                calls.mock_mapping["Radiance Realty Developers India Limited"]["head"] = None
                # A pending asset makes the final expected-assets checkpoint inapplicable.
                calls.mock_mapping["Axis Bank A/c 917020060044023"]["confidence"] = "0.42"
            return original(calls, feature)

        with TemporaryDirectory() as tmp, redirect_stdout(StringIO()):
            root = Path(tmp)
            report = root / "reports" / "backtest.json"
            with patch.object(CaseCalls, "mock_response", response), \
                 patch("checks.backtest.DRAFT_ROOT", root / "fixtures"), \
                 patch.dict(os.environ, {"AI_USAGE_LEDGER": str(root / "usage.jsonl")}):
                self.assertEqual(run_corpus(CORPUS, report, mode="mock", max_inr_budget=Decimal(0),
                                            case_ids=(case,)), 0)
                row, = json.loads(report.read_text())["cases"]
                self.assertEqual((row["status"], row["layer"], row["nature"]), ("pass_draft_review", "export", None))
                draft, = row["draft_periods"]
                self.assertFalse(draft["is_final_ready"])
                self.assertEqual(set(draft["exports"]), {"csv", "xlsx", "pdf"})
                self.assertTrue(all(Path(path).stat().st_size for path in draft["exports"].values()))
                self.assertEqual(set(draft["pending_ca_review"]), {
                    "NAPC Limited", "Radiance Realty Developers India Limited", "Axis Bank A/c 917020060044023",
                })
                debug = Path(row["debug_artifact"])
                self.assertEqual(debug.parent, report.parent / "debug" / case)
                trace, = json.loads(debug.read_text())["periods"].values()
                self.assertEqual(trace["F3"][0]["rows"], trace["extracted_ledgers"])
                self.assertEqual(trace["F6"][0]["NAPC Limited"]["confidence"], "0.79")
                self.assertEqual(trace["pending_review"], draft["pending_ca_review"])
                with patch("checks.backtest.render_csv", return_value=b""):
                    self.assertEqual(run_corpus(CORPUS, report, mode="mock", max_inr_budget=Decimal(0),
                                                case_ids=(case,)), 1)
                failed, = json.loads(report.read_text())["cases"]
                self.assertEqual((failed["layer"], failed["nature"]), ("export", "deterministic_bug"))
                self.assertIn("CSV draft statement data missing", failed["reason"])

                def missing_quarantine(*args, **kwargs):
                    statement = compile_balance_sheet(*args, **kwargs)
                    return replace(statement, pending_ca_review=replace(statement.pending_ca_review, children=()))

                with patch("checks.backtest.compile_balance_sheet", side_effect=missing_quarantine):
                    self.assertEqual(run_corpus(CORPUS, report, mode="mock", max_inr_budget=Decimal(0),
                                                case_ids=(case,)), 1)
                failed, = json.loads(report.read_text())["cases"]
                self.assertEqual((failed["layer"], failed["nature"]), ("compile", "deterministic_bug"))
                self.assertIn("quarantine metadata missing pending ledgers", failed["reason"])

    def test_draft_exports_accept_no_visual_review_labels(self):
        book = Workbook()
        book.active.append(("Particulars", "CY"))
        book.active.append(("Bank", 64))
        workbook = BytesIO()
        book.save(workbook)
        book.close()
        with pymupdf.open() as document:
            document.new_page().insert_text((50, 50), "Balance Sheet: Bank 64.00")
            pdf = document.tobytes()
        csv = b"Statement,Side,Particulars,CY,PY\nBalance Sheet,Assets,Bank,64.00,\n"
        with TemporaryDirectory() as tmp, \
             patch("checks.backtest.DRAFT_ROOT", Path(tmp)), \
             patch("checks.backtest.render_csv", return_value=csv), \
             patch("checks.backtest.render_xlsx", return_value=workbook.getvalue()), \
             patch("checks.backtest.render_pdf", return_value=pdf):
            paths = _save_draft(None, "unmarked", date(2026, 3, 31))
            self.assertEqual(set(paths), {"csv", "xlsx", "pdf"})
            for extension, content in (("csv", csv), ("xlsx", workbook.getvalue()), ("pdf", pdf)):
                self.assertEqual(Path(paths[extension]).read_bytes(), content)

    def test_failed_scan_saves_both_raw_attempts_before_validation(self):
        case = "picard_angst_pvt_ltd"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            replies = [
                json.dumps({"rows": [{"account_name": "Cash", "depth": 0, "closing": f"{amount} Dr"}],
                            "grand_total": None}) for amount in (12, 21)
            ]
            with patch.object(CaseCalls, "mock_response", side_effect=replies), \
                 patch.dict(os.environ, {"AI_USAGE_LEDGER": str(root / "usage.jsonl")}):
                row = run_case(CORPUS / case, mode="mock", budget=Budget(Decimal(0)), debug_root=root / "debug")
            self.assertEqual((row.status, row.layer), ("fail", "ingest"))
            trace, = json.loads(Path(row.debug_artifact).read_text())["periods"].values()
            self.assertEqual(trace["F3"], [json.loads(reply) for reply in replies])
            self.assertEqual(trace["F6"], [])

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
                with patch("src.ai.gateway._call_provider", return_value=response) as provider, \
                     patch("src.ingest.pdf_trial_balance.call_ai", wraps=call_ai):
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
                        response_format=None, feature="F3",
                    )
            self.assertEqual(budget.spent, Decimal("2.125"))
            records = [json.loads(line) for line in ledger.read_text().splitlines()]
            self.assertEqual([record["status"] for record in records], ["success", "failure"])
            self.assertEqual(records[1]["inr_cost"], "0")

    def test_f3_retries_only_on_exact_reconciliation_failure(self):
        # Preserve the historical retry/accounting oracle behind an explicit fake gateway.
        # Production ingestion uses Stage 4 crops; no whole-page requests are made here.
        for first_credit, second_credit, first_debit, limit, expected_statuses in [
            ("99.99", "100", "100", "50", ["failure", "success"]),
            ("99.99", "99.98", "100", "50", ["failure", "failure"]),
            ("99.99", "100", "100", "35", ["failure", "failure"]),
            ("99.99", "100", "99.99", "50", ["failure", "success"]),
            ("100", "100", "100", "50", ["success"]),
        ]:
            with self.subTest(first_credit=first_credit, second_credit=second_credit,
                              first_debit=first_debit, limit=limit), TemporaryDirectory() as directory:
                ledger = Path(directory) / "usage.jsonl"
                budget = Budget(Decimal(limit))
                responses = []
                for debit, credit in [(first_debit, first_credit), ("100", second_credit)]:
                    payload = {
                        "rows": [
                            {"account_name": "Cash", "debit": debit, "credit": "0"},
                            {"account_name": "Capital", "debit": "0", "credit": credit},
                        ],
                        "grand_total": {"debit": "100", "credit": "100"},
                    }
                    responses.append({
                        "usage": {"prompt_tokens": 10000, "completion_tokens": 0},
                        "choices": [{"message": {"content": json.dumps(payload)}}],
                    })

                def read():
                    return read_pdf_trial_balance(
                        CORPUS.parent / "blank_text_trial_balance.pdf", source_doc_id="retry-test",
                        user_id="system", financial_year_start=date(2025, 4, 1),
                        financial_year_end=date(2026, 3, 31),
                    )

                env = {"AI_USAGE_LEDGER": str(ledger), "USD_TO_INR_RATE": "85",
                       "AI_MODEL_F3": "command-a-vision-07-2025"}
                with patch.dict(os.environ, env), use_call_policy(CaseCalls("live", budget)), \
                     patch("src.ai.gateway._call_provider", side_effect=responses) as provider, \
                     patch("src.ingest.pdf_trial_balance.call_ai", wraps=call_ai):
                    if limit == "35":
                        with self.assertRaises(BudgetStop):
                            read()
                    elif second_credit != "100":
                        with self.assertRaisesRegex(ValueError, "99.98"):
                            read()
                    else:
                        trial = read()
                        self.assertEqual(trial.lines[1].current_year_credit, Decimal("100"))

                expected_calls = 1 if limit == "35" else len(expected_statuses)
                self.assertEqual(provider.call_count, expected_calls)
                self.assertEqual(budget.reserved, 0)
                self.assertEqual(budget.spent, Decimal("2.125") * expected_calls)
                records = [json.loads(line) for line in ledger.read_text().splitlines()]
                self.assertEqual([record["status"] for record in records], expected_statuses)
                self.assertEqual([record["feature"] for record in records], ["F3"] * len(records))
                self.assertEqual(sum(Decimal(record["inr_cost"]) for record in records), budget.spent)
                if expected_calls == 2:
                    first, second = [call.args[0][0]["content"] for call in provider.call_args_list]
                    self.assertEqual(first[1:], second[1:])
                    feedback = json.loads(second[0]["text"].split("Prior extraction: ", 1)[1])
                    self.assertEqual(feedback["debit_sum"], first_debit)
                    self.assertEqual(feedback["credit_sum"], first_credit)
                    self.assertEqual(feedback["debit_minus_credit"], "0.00" if first_debit == first_credit else "0.01")
                    self.assertEqual(feedback["grand_total"], {"debit": "100", "credit": "100"})
                    self.assertEqual(feedback["rows"][1]["credit"], first_credit)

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
