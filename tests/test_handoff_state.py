import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from checks.validate_handoff_state import ROOT, main, validate_state

SHA = "a" * 40


def valid_state():
    return {
        "schema_version": "1.0",
        "checkpoint_commit": SHA,
        "autonomy_level": 2,
        "global_invariants": [
            {"name": "noop", "command": ["{python}", "-c", "pass"]},
        ],
        "regression_locks": {
            "offline_tests_min_pass": 429,
            "lock_file": "reports/dev_regression_lock.json",
            "max_allowed_regressions": 0,
        },
        "active_stage": {"name": "test", "failed_strategies": []},
    }


class HandoffStateTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        lock = self.root / "reports" / "dev_regression_lock.json"
        lock.parent.mkdir(parents=True)
        lock.write_text('{"count": 27}', encoding="utf-8")

    def errors(self, mutate=None, run_commands=False):
        state = valid_state()
        if mutate is not None:
            mutate(state)
        return validate_state(state, self.root, run_commands=run_commands)

    def test_valid_state_passes_and_runs_invariants(self):
        self.assertEqual(self.errors(run_commands=True), [])

    def test_real_handoff_state_passes(self):
        state = json.loads((ROOT / "handoff_state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["autonomy_level"], 2)
        self.assertEqual(state["regression_locks"]["offline_tests_min_pass"], 429)
        self.assertEqual(state["regression_locks"]["lock_file"], "reports/dev_regression_lock.json")
        self.assertEqual(state["regression_locks"]["max_allowed_regressions"], 0)
        self.assertEqual(state["active_stage"]["failed_strategies"], [])
        self.assertEqual(validate_state(state, ROOT, run_commands=False), [])

    def test_schema_version_and_autonomy_are_locked(self):
        self.assertTrue(self.errors(lambda s: s.update(schema_version="2.0")))
        self.assertTrue(self.errors(lambda s: s.update(autonomy_level=3)))
        self.assertTrue(self.errors(lambda s: s.update(autonomy_level=True)))

    def test_regression_lock_values_are_locked(self):
        self.assertTrue(self.errors(lambda s: s["regression_locks"].update(offline_tests_min_pass=1)))
        self.assertTrue(self.errors(lambda s: s["regression_locks"].update(max_allowed_regressions=1)))
        self.assertTrue(self.errors(lambda s: s["regression_locks"].update(lock_file="reports/other.json")))

    def test_missing_lock_file_fails_closed(self):
        (self.root / "reports" / "dev_regression_lock.json").unlink()
        self.assertTrue(any("missing" in error for error in self.errors()))

    def test_bad_checkpoint_and_failed_strategies_fail(self):
        self.assertTrue(self.errors(lambda s: s.update(checkpoint_commit="not-a-sha")))
        self.assertTrue(self.errors(lambda s: s["active_stage"].update(failed_strategies="none")))
        self.assertTrue(self.errors(lambda s: s.update(global_invariants=[])))

    def test_failing_invariant_command_fails_closed(self):
        def mutate(state):
            state["global_invariants"] = [
                {"name": "boom", "command": ["{python}", "-c", "import sys; sys.exit(3)"]}
            ]

        self.assertTrue(any("boom" in error for error in self.errors(mutate, run_commands=True)))

    def test_main_fails_closed_on_tampered_state_file(self):
        state = valid_state()
        state["autonomy_level"] = 9
        bad = self.root / "handoff_state.json"
        bad.write_text(json.dumps(state), encoding="utf-8")
        self.assertEqual(main(["--state", str(bad), "--root", str(self.root), "--no-run-commands"]), 1)

    def test_validator_cli_passes_on_real_state(self):
        result = subprocess.run(
            [sys.executable, "checks/validate_handoff_state.py", "--no-run-commands"],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
