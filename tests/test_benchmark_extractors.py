"""Fast offline tests for reports/benchmark_extractors.py (Commit 3).

Covers: (a) --no-cache disk-cache bypass, (b) manifest + safe_end_state +
flagged_row_count + structured failure attribution, and (c) --regression-lock
enforcement. No live AI calls: ingest_trial_balance is faked.
"""

from __future__ import annotations

from decimal import Decimal
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def _load_benchmark():
    spec = importlib.util.spec_from_file_location(
        "benchmark_extractors", ROOT / "reports" / "benchmark_extractors.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bench = _load_benchmark()


def _stage4_error(reason: str):
    from src.ingest.stage4_repair import Stage4FailureRecord

    record = Stage4FailureRecord(
        source_doc_id="test",
        stage="stage4",
        layer="ai",
        nature="probabilistic_miss",
        reason=reason,
        crop_count=0,
        flagged_boxes=(),
        debit_sum="0",
        credit_sum="0",
        debit_minus_credit="0",
        printed_grand_total=None,
        debit_minus_printed=None,
        credit_minus_printed=None,
        repair_attempts=(),
        rejection_reason=reason,
    )
    return bench.Stage4RepairError(record)


def _fake_tb() -> SimpleNamespace:
    line = SimpleNamespace(
        current_year_debit=Decimal("10"), current_year_credit=Decimal("0")
    )
    line2 = SimpleNamespace(
        current_year_debit=Decimal("0"), current_year_credit=Decimal("10")
    )
    return SimpleNamespace(lines=[line, line2])


class NoCacheTest(unittest.TestCase):
    def test_apply_no_cache_env_disables_disk_caches(self):
        env: dict[str, str] = {"TABLE_OCR_CACHE": "1", "STAGE2_SCHEMA_CACHE_DIR": "reports/x"}
        applied = bench.apply_no_cache_env(env)
        self.assertEqual(applied["TABLE_OCR_CACHE"], "0")
        self.assertEqual(env["TABLE_OCR_CACHE"], "0")
        self.assertEqual(env["STAGE2_SCHEMA_CACHE_DIR"], "")
        self.assertEqual(env["STAGE4_CROP_CACHE_DIR"], "")

    def test_table_ocr_cache_path_is_none_when_no_cache(self):
        from src.ai.table_ocr import _cache_path

        with patch.dict(os.environ, {"TABLE_OCR_CACHE": "0"}):
            self.assertIsNone(_cache_path(b"pdf-bytes", "llamaparse", "cost_effective"))

    def test_run_one_extractor_no_cache_sets_env_for_every_trial(self):
        seen_env: list[str] = []

        def fake_ingest(pdf, **kwargs):
            seen_env.append(os.environ.get("TABLE_OCR_CACHE", ""))
            return _fake_tb()

        with TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            with patch.object(bench, "ingest_trial_balance", fake_ingest):
                summary = bench._run_one_extractor(
                    "fake-extractor",
                    [Path("TB001.pdf")],
                    k=3,
                    ledger_path=ledger,
                    manifest={"TB001": {"expected_outcome": "auto_verified"}},
                    no_cache=True,
                )
        self.assertEqual(seen_env, ["0", "0", "0"])
        self.assertTrue(summary["no_cache"])
        self.assertEqual(summary["safe_end_state_counts"]["auto_verified"], 3)
        for trial in summary["trials"]:
            self.assertTrue(trial["passed"])
            self.assertEqual(trial["safe_end_state"], "auto_verified")
            self.assertEqual(trial["flagged_row_count"], 0)
            self.assertIsNone(trial["failure"])

    def test_help_lists_no_cache_and_regression_lock(self):
        help_text = bench.build_parser().format_help()
        self.assertIn("--no-cache", help_text)
        self.assertIn("--regression-lock", help_text)
        self.assertIn("--manifest", help_text)


class ManifestAttributionTest(unittest.TestCase):
    def _write_manifest(self, root: Path, entries: list[dict]) -> Path:
        path = root / "manifest.json"
        path.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        return path

    def test_load_manifest_validates_expected_outcome(self):
        with TemporaryDirectory() as tmp:
            good = self._write_manifest(
                Path(tmp), [{"id": "TB001", "expected_outcome": "auto_verified"}]
            )
            self.assertEqual(bench.load_manifest(good)["TB001"]["expected_outcome"], "auto_verified")
            bad = self._write_manifest(
                Path(tmp), [{"id": "TB001", "expected_outcome": "maybe"}]
            )
            with self.assertRaises(ValueError):
                bench.load_manifest(bad)

    def test_repo_manifest_and_lock_shape(self):
        manifest = bench.load_manifest(ROOT / "datasets" / "dev_corpus_manifest.json")
        self.assertEqual(len(manifest), 28)
        lock = bench.load_regression_lock(ROOT / "reports" / "dev_regression_lock.json")
        # Promotions are monotonic. All original locked IDs must still be present.
        original = {
            "TB001", "TB003", "TB004", "TB005", "TB006", "TB008", "TB009", "TB014",
            "TB023clean", "TB024clean", "TB026clean", "TB032clean",
            "TB013", "TB020clean", "TB021clean", "TB022clean",
        }
        self.assertTrue(original <= set(lock))
        self.assertEqual(len(lock), json.loads(bench.DEFAULT_REGRESSION_LOCK.read_text())["count"])
        self.assertTrue(set(lock) <= set(manifest))
        for pid, entry in lock.items():
            self.assertEqual(entry["safe_end_state"], manifest[pid]["expected_outcome"])

    def test_needs_ca_review_trial_records_flagged_and_bucket_c(self):
        def fake_ingest(pdf, **kwargs):
            kwargs["inference_metadata"]["review_draft"] = {
                "status": "needs_ca_review",
                "flagged_rows": [{"row_index": 1}, {"row_index": 2}],
            }
            raise _stage4_error("tie-out mismatch by 1")

        with TemporaryDirectory() as tmp:
            with patch.object(bench, "ingest_trial_balance", fake_ingest):
                summary = bench._run_one_extractor(
                    "fake",
                    [Path("TB007.pdf")],
                    k=1,
                    ledger_path=Path(tmp) / "ledger.jsonl",
                    manifest={"TB007": {"expected_outcome": "needs_ca_review"}},
                )
        trial = summary["trials"][0]
        self.assertTrue(trial["passed"])  # reached its expected safe end-state
        self.assertEqual(trial["safe_end_state"], "needs_ca_review")
        self.assertEqual(trial["expected_outcome"], "needs_ca_review")
        self.assertEqual(trial["flagged_row_count"], 2)
        failure = trial["failure"]
        self.assertIsNotNone(failure)
        self.assertEqual(failure["bucket"], "C")
        self.assertEqual(failure["layer"], "ai")
        self.assertEqual(failure["nature"], "probabilistic_miss")
        self.assertIn("cost_inr", failure)
        self.assertIn("latency_s", failure)
        self.assertIn("reason", failure)

    def test_outage_is_bucket_a_and_ocr_miss_is_bucket_b(self):
        def outage(pdf, **kwargs):
            raise _stage4_error("AI provider request failed: HTTP 503 UNAVAILABLE")

        def ocr_miss(pdf, **kwargs):
            raise _stage4_error("Stage B solver tie-out mismatch (vision)")

        with TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.jsonl"
            with patch.object(bench, "ingest_trial_balance", outage):
                s_outage = bench._run_one_extractor(
                    "fake", [Path("TB002.pdf")], k=1, ledger_path=ledger,
                    manifest={"TB002": {"expected_outcome": "auto_verified"}},
                )
            with patch.object(bench, "ingest_trial_balance", ocr_miss):
                s_miss = bench._run_one_extractor(
                    "fake", [Path("TB011.pdf")], k=1, ledger_path=ledger,
                    manifest={"TB011": {"expected_outcome": "auto_verified"}},
                )
        outage_trial = s_outage["trials"][0]
        self.assertFalse(outage_trial["passed"])
        self.assertIsNone(outage_trial["safe_end_state"])
        self.assertEqual(outage_trial["failure"]["bucket"], "A")
        self.assertEqual(outage_trial["failure"]["nature"], "outage")

        miss_trial = s_miss["trials"][0]
        self.assertFalse(miss_trial["passed"])
        self.assertEqual(miss_trial["failure"]["bucket"], "B")
        self.assertEqual(miss_trial["failure"]["layer"], "ai")


    def test_unsafe_review_and_unexpected_crashes_are_never_passes(self):
        for count, raises in ((0, False), (6, False), (2, True)):
            def ingest(pdf, _count=count, _raises=raises, **kwargs):
                kwargs["inference_metadata"]["review_draft"] = {
                    "status": "needs_ca_review",
                    "flagged_rows": [{"row_index": i} for i in range(_count)],
                }
                if _raises:
                    raise RuntimeError("broken after building a draft")
                raise _stage4_error("unresolved closing rows")

            with TemporaryDirectory() as tmp, patch.object(bench, "ingest_trial_balance", ingest):
                summary = bench._run_one_extractor(
                    "fake", [Path("ledger.pdf")], k=1, ledger_path=Path(tmp) / "ledger.jsonl",
                    manifest={"ledger": {"expected_outcome": "needs_ca_review"}},
                )
            self.assertEqual(summary["safe_pdfs"], 0)
            self.assertEqual(summary["ca_review_pdfs"], 1)
            self.assertFalse(summary["trials"][0]["passed"])
            self.assertIsNone(summary["trials"][0]["safe_end_state"])

    def test_per_pdf_metrics_require_every_trial_within_limits(self):
        def ingest(pdf, **kwargs):
            kwargs["inference_metadata"]["stage_a"] = {
                "primary_index": 0, "segments": [{"route": "digital_deterministic"}]
            }
            return _fake_tb()

        with (
            TemporaryDirectory() as tmp,
            patch.object(bench, "ingest_trial_balance", ingest),
            patch.object(bench.time, "monotonic", side_effect=[0, 0, 1, 2, 4, 5, 6, 6]),
        ):
            result = bench._run_one_extractor(
                "fake", [Path("ledger.pdf")], k=3, ledger_path=Path(tmp) / "ledger.jsonl",
                manifest={"ledger": {"expected_outcome": "auto_verified", "min_rows": 3}},
            )
        self.assertEqual((result["digital_ok"], result["digital_pdfs"]), (0, 1))
        self.assertEqual(result["pass_pow_k"], 0)
        self.assertEqual(result["safe_pdfs"], 0)

    def test_parallel_costs_are_isolated_and_merged_once(self):
        from concurrent.futures import ThreadPoolExecutor

        import pymupdf

        def fake_trials(extractor, pdfs, *, ledger_path, **kwargs):
            trials = []
            for pdf in pdfs:
                ledger_path.write_text(pdf.name + "\n")
                trials.append({"id": pdf.stem, "trial": 1})
            return trials

        with (
            TemporaryDirectory() as tmp,
            patch.object(bench, "ProcessPoolExecutor", ThreadPoolExecutor),
            patch.object(bench, "_run_trials", side_effect=fake_trials),
        ):
            paths = [Path(tmp) / name for name in ("scan-b.pdf", "digital.pdf", "scan-a.pdf")]
            for pdf in paths:
                with pymupdf.open() as doc:
                    page = doc.new_page()
                    if pdf.stem == "digital":
                        page.insert_text((60, 60), "Trial balance")
                    doc.save(pdf)
            ledger = Path(tmp) / "ledger.jsonl"
            trials = bench._parallel_trials("fake", paths, jobs=2, k=1, ledger_path=ledger, manifest=None, no_cache=True)
            self.assertEqual(sorted(ledger.read_text().splitlines()), sorted(p.name for p in paths))
            self.assertEqual([r["id"] for r in trials], sorted(p.stem for p in paths))

    def test_reject_bad_manifest_numbers(self):
        for fields in ({"printed_total": "oops"}, {"printed_total": "NaN"}, {"min_rows": "3"}):
            with TemporaryDirectory() as tmp:
                path = Path(tmp) / "manifest.json"
                path.write_text(json.dumps([{"id": "case", "expected_outcome": "auto_verified", **fields}]))
                with self.assertRaises(ValueError):
                    bench.load_manifest(path)


class RegressionLockTest(unittest.TestCase):
    def test_one_success_cannot_hide_a_regressed_trial(self):
        lock = {"case": {"safe_end_state": "auto_verified"}}
        summary = {"trials": [
            {"id": "case", "passed": True, "safe_end_state": "auto_verified"},
            {"id": "case", "passed": False, "safe_end_state": "needs_ca_review"},
        ]}
        self.assertEqual(len(bench.check_regression_lock([summary], lock)), 1)

    def test_load_lock_and_check_pass_and_regression(self):
        with TemporaryDirectory() as tmp:
            lock_path = Path(tmp) / "lock.json"
            lock_path.write_text(
                json.dumps(
                    {
                        "pdfs": {
                            "TB001": {"safe_end_state": "auto_verified"},
                            "TB013": {"safe_end_state": "hard_integrity_block"},
                            "TB009": {"safe_end_state": "auto_verified"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            lock = bench.load_regression_lock(lock_path)

        holding = [
            {
                "trials": [
                    {"id": "TB001", "passed": True, "safe_end_state": "auto_verified"},
                    {"id": "TB013", "passed": True, "safe_end_state": "hard_integrity_block"},
                    {"id": "TB009", "passed": True, "safe_end_state": "auto_verified"},
                ]
            }
        ]
        self.assertEqual(bench.check_regression_lock(holding, lock), [])

        regressed = [
            {
                "trials": [
                    {"id": "TB001", "passed": True, "safe_end_state": "auto_verified"},
                    # TB013 now wrongly auto-verifies; TB009 not run at all.
                    {"id": "TB013", "passed": False, "safe_end_state": "auto_verified"},
                ]
            }
        ]
        violations = bench.check_regression_lock(regressed, lock)
        self.assertEqual(len(violations), 2)
        self.assertTrue(any("TB013" in v and "regression" in v for v in violations))
        self.assertTrue(any("TB009" in v and "not run" in v for v in violations))


if __name__ == "__main__":
    unittest.main()
