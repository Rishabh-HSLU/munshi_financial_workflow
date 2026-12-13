import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest

from checks.audit_diff import audit, findings
from checks.evals import graduate, runner
from checks.validate_handoff_state import ROOT
from tests.test_handoff_state import valid_state


class HarnessControls(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_diff_weakenings_and_line_local_allow(self):
        source = """@unittest.skip('later')
def test_route(self):
    self.skipTest('later')
    try:
        check()
    except:
        recover()
    try:
        check()
    except Exception:
        pass
"""
        def audit(lines):
            return list(findings("tests/example.py", "", source, set(lines)))
        self.assertEqual(len(audit(range(1, 12))), 4)
        self.assertEqual(len(audit([11])), 1)
        self.assertFalse(audit([2, 4]))
        source = source.replace("except Exception:", "except Exception:  # audit: allow")
        self.assertFalse(audit([10, 11]))
        self.assertEqual(len(audit([1, 3])), 2)

    def test_audits_staged_and_worktree_changes_against_head(self):
        def git(*args):
            subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                           cwd=self.root, check=True, capture_output=True)
        git("init", "-q")
        tests = self.root / "tests"
        tests.mkdir()
        file = tests / "test_sample.py"
        file.write_text("def test_first(): pass\ndef test_other(): pass\n")
        git("add", ".")
        git("commit", "-qm", "baseline")
        file.write_text("def test_first(): pass\n")
        git("add", ".")
        file.write_text("@unittest.skip('later')\ndef test_first(): pass\n")
        errors = list(audit(self.root))
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("deleted test_other" in e for e in errors))
        self.assertTrue(any("skip decorator" in e for e in errors))

    def test_deleted_tests_checked_by_scope(self):
        old = "class First:\n    def test_case(self): pass\nclass Second:\n    def test_case(self): pass\n"
        new = "class Second:\n    def test_case(self): pass\n"
        self.assertEqual(len(list(findings("tests/x.py", old, new, set()))), 1)
        annotated = new + "# audit: allow deleted First.test_case\n"
        self.assertFalse(list(findings("tests/x.py", old, annotated, {3})))
        self.assertFalse(list(findings("checks/x.py", old, new, set())))
        self.assertFalse(list(findings("tests/x.py", old.replace(": pass", ": pass # audit: allow"), new, set())))

    def test_oracle_grades_real_and_mutated_expectations(self):
        fixture = ROOT / "tests/fixtures/f6_golden_ledgers.json"
        self.assertEqual(runner.main(["--oracle"]), 0)
        data = json.loads(fixture.read_text())
        data["ledgers"][0]["expected_head"] = "incorrect"
        altered = self.root / "fixture.json"
        altered.write_text(json.dumps(data))
        self.assertEqual(runner.run_oracle(altered), 1)

    def report(self):
        rows = [{"id": task, "trial": i, "passed": task == "stable" or i < 3,
                 "expected_outcome": "auto_verified", "safe_end_state": "auto_verified"}
                for task in ("stable", "flaky") for i in range(1, 4)]
        return {"no_cache": True, "results": [{"k": 3, "no_cache": True, "trials": rows}]}

    def test_graduation_rejects_insufficient_evidence(self):
        policy = valid_state()["graduation_policy"]
        for mutate in (lambda r: r.update(no_cache=False),
                       lambda r: r["results"][0].update(no_cache=1),
                       lambda r: r["results"][0].update(k=2),
                       lambda r: r["results"][0]["trials"].pop(),
                       lambda r: r["results"][0]["trials"][0].update(trial=2)):
            report = self.report()
            mutate(report)
            with self.assertRaises(ValueError):
                graduate.candidates(report, policy)

    def test_graduation_dry_run_apply_and_retry(self):
        state = self.root / "handoff_state.json"
        state.write_text(json.dumps(valid_state()))
        lock = self.root / "reports/dev_regression_lock.json"
        lock.parent.mkdir()
        original = '{"count":1,"pdfs":{"prior":{"safe_end_state":"needs_ca_review"}}}'
        lock.write_text(original)
        report = self.root / "report.json"
        report.write_text(json.dumps(self.report()))
        args = ["--state", str(state), "--report", str(report)]
        self.assertEqual(graduate.main(args), 0)
        self.assertEqual(lock.read_text(), original)
        self.assertEqual(graduate.main([*args, "--apply"]), 0)
        result = json.loads(lock.read_text())
        self.assertEqual(result["count"], 2)
        self.assertEqual(set(result["pdfs"]), {"prior", "stable"})
        self.assertEqual(result["pdfs"]["prior"], json.loads(original)["pdfs"]["prior"])
        self.assertEqual(graduate.graduate(report, state, True), [])

    def test_cadence_logs_real_script_exit_once(self):
        script = self.root / "init.sh"
        shutil.copy(ROOT / "init.sh", script)
        uv = self.root / "uv"
        uv.write_text('#!/bin/sh\nexit "$TEST_STATUS"\n')
        uv.chmod(0o755)
        python = self.root / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        python.touch(mode=0o755)
        for args, status in [(["--probe"], 0), (["--gate"], 17), ([], 0), (["--startup"], 0)]:
            env = dict(os.environ, PATH=f"{self.root}:{os.environ['PATH']}", TEST_STATUS=str(status))
            self.assertEqual(subprocess.run([script, *args], env=env, check=False).returncode, status)
        records = [json.loads(line) for line in (self.root / "reports/eval_cadence.jsonl").read_text().splitlines()]
        self.assertEqual([(r["mode"], r["exit_code"]) for r in records], [("probe", 0), ("gate", 17), ("gate", 0)])
        self.assertTrue(all(r["ts"].endswith("Z") for r in records))
