import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from checks.lint_repo_hygiene import module_errors, violations
from checks.validate_handoff_state import ROOT, main, validate_state

SHA = "a" * 40


def valid_state():
    return {
        "schema_version": "1.0",
        "checkpoint_commit": SHA,
        "autonomy_level": 3,
        "graduation_policy": {
            "min_k": 3, "required_pass_pow_k": 1.0, "require_uncached": True,
            "target_lock_file": "reports/dev_regression_lock.json",
        },
        "global_invariants": [
            {"name": "noop", "command": ["{python}", "-c", "pass"]},
        ],
        "regression_locks": {
            "offline_tests_min_pass": 460,
            "lock_file": "reports/dev_regression_lock.json",
            "max_allowed_regressions": 0,
        },
        "active_stage": {"name": "test", "failed_strategies": [], "min_delta_to_continue": 0.02, "recent_eval_deltas": []},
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
        self.assertEqual(state["autonomy_level"], 3)
        self.assertEqual(state["regression_locks"]["offline_tests_min_pass"], 460)
        self.assertEqual(state["regression_locks"]["lock_file"], "reports/dev_regression_lock.json")
        self.assertEqual(state["regression_locks"]["max_allowed_regressions"], 0)
        self.assertEqual(state["active_stage"]["failed_strategies"], [])
        self.assertEqual(validate_state(state, ROOT, run_commands=False), [])

    def test_schema_version_and_autonomy_are_locked(self):
        self.assertTrue(self.errors(lambda s: s.update(schema_version="2.0")))
        self.assertTrue(self.errors(lambda s: s.update(autonomy_level=2)))
        self.assertTrue(self.errors(lambda s: s.update(autonomy_level=True)))

    def test_regression_lock_values_are_locked(self):
        self.assertTrue(self.errors(lambda s: s["regression_locks"].update(offline_tests_min_pass=1)))
        self.assertTrue(self.errors(lambda s: s["regression_locks"].update(max_allowed_regressions=1)))
        self.assertTrue(self.errors(lambda s: s["regression_locks"].update(lock_file="reports/other.json")))

    def test_graduation_requires_complete_strict_policy(self):
        self.assertTrue(self.errors(lambda s: s.pop("graduation_policy")))
        for key, invalid in (("min_k", 2), ("min_k", 3.5), ("required_pass_pow_k", True),
                             ("required_pass_pow_k", 0.99), ("require_uncached", 1),
                             ("target_lock_file", "other.json")):
            with self.subTest(key=key, invalid=invalid):
                state = valid_state()
                state["graduation_policy"][key] = invalid
                self.assertTrue(validate_state(state, self.root, run_commands=False))
                del state["graduation_policy"][key]
                self.assertTrue(validate_state(state, self.root, run_commands=False))

    def test_hygiene_counts_external_imports_and_excludes_console_scripts(self):
        (self.root / "pyproject.toml").write_text('[project.scripts]\ntool = "src.cli:main"')
        src = self.root / "src"
        src.mkdir()
        for name in ("__init__", "__main__", "cli", "used", "caller"):
            (src / f"{name}.py").touch()
        (src / "caller.py").write_text("from . import used")
        (src / "orphan.py").write_text("import src.orphan")
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "test_usage.py").write_text("from src.caller import run")
        errors = module_errors(self.root)
        self.assertEqual(len(errors), 1)
        self.assertIn("src/orphan.py", errors[0])

    def test_hygiene_stale_doc_and_checkpoint_boundary(self):
        def git(*args):
            return subprocess.check_output(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
                cwd=self.root, text=True,
            ).strip()

        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "checkpoint")
        (self.root / "handoff_state.json").write_text(json.dumps({"checkpoint_commit": git("rev-parse", "HEAD")}))
        (self.root / "pyproject.toml").touch()
        (self.root / "AGENTS.md").write_text("```text\nsrc/\n└── missing.py\n```\nSee `src/old.py`.")
        for _ in range(10):
            git("commit", "--allow-empty", "-qm", "advance")
        errors = violations(self.root)
        self.assertEqual(len(errors), 2)
        self.assertTrue(any("src/missing.py" in error for error in errors))
        self.assertTrue(any("src/old.py" in error for error in errors))
        git("commit", "--allow-empty", "-qm", "advance again")
        self.assertTrue(any("11 commits behind" in error for error in violations(self.root)))

    def test_two_recent_small_deltas_stall(self):
        for values, stalled in [([], False), ([0], False), ([1, 0.019, -1], True),
                                ([0, 0, 0.02], False), ([0.02, 0.01], False)]:
            with self.subTest(values=values):
                errors = self.errors(lambda s, values=values: s["active_stage"].update(recent_eval_deltas=values))
                self.assertEqual(bool(errors), stalled)

    def test_malformed_stall_history_fails_closed(self):
        for key, value in [("recent_eval_deltas", None), ("recent_eval_deltas", [True]),
                           ("recent_eval_deltas", [float("nan")]), ("min_delta_to_continue", 0)]:
            with self.subTest(key=key, value=value):
                self.assertTrue(self.errors(lambda s, key=key, value=value: s["active_stage"].update({key: value})))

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
