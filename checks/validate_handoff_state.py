#!/usr/bin/env python3
"""Fail-closed validator for the machine-checked handoff_state.json contract."""

import argparse
import json
import math
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = "1.0"
EXPECTED_AUTONOMY_LEVEL = 3
MIN_OFFLINE_TESTS = 460
EXPECTED_LOCK_FILE = "reports/dev_regression_lock.json"
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
COMMAND_TIMEOUT_SECONDS = 120


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _finite_number(value) -> bool:
    return _is_int(value) or (isinstance(value, float) and math.isfinite(value))


def _git_ok(root: Path, *args: str) -> bool:
    try:
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _expand_command(command: list[str]) -> list[str]:
    return [sys.executable if token == "{python}" else token for token in command]


def validate_state(state, root: Path, run_commands: bool = True) -> list[str]:
    errors: list[str] = []
    if not isinstance(state, dict):
        return ["handoff_state must be a JSON object"]

    if state.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION!r}")

    commit = state.get("checkpoint_commit")
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        errors.append("checkpoint_commit must be a full 40-char hex commit sha")
    elif (root / ".git").exists():
        if not _git_ok(root, "cat-file", "-e", f"{commit}^{{commit}}"):
            errors.append("checkpoint_commit does not exist in this repository")
        elif not _git_ok(root, "merge-base", "--is-ancestor", commit, "HEAD"):
            errors.append("checkpoint_commit is not an ancestor of HEAD")

    if not _is_int(state.get("autonomy_level")) or state.get("autonomy_level") != EXPECTED_AUTONOMY_LEVEL:
        errors.append(f"autonomy_level must be {EXPECTED_AUTONOMY_LEVEL}")

    policy = state.get("graduation_policy")
    if not isinstance(policy, dict):
        errors.append("Set graduation_policy to an object with all four graduation requirements")
    else:
        k = policy.get("min_k")
        if not _is_int(k) or k < 3:
            errors.append("Set graduation_policy.min_k to an integer >= 3")
        score = policy.get("required_pass_pow_k")
        if isinstance(score, bool) or score != 1.0:
            errors.append("Set graduation_policy.required_pass_pow_k to 1.0")
        if policy.get("require_uncached") is not True:
            errors.append("Set graduation_policy.require_uncached to true")
        if policy.get("target_lock_file") != EXPECTED_LOCK_FILE:
            errors.append(f"Set graduation_policy.target_lock_file to {EXPECTED_LOCK_FILE}")

    locks = state.get("regression_locks")
    if not isinstance(locks, dict):
        errors.append("regression_locks must be an object")
    else:
        minimum = locks.get("offline_tests_min_pass")
        if not _is_int(minimum) or minimum < MIN_OFFLINE_TESTS:
            errors.append(f"regression_locks.offline_tests_min_pass must be an integer >= {MIN_OFFLINE_TESTS}")
        if locks.get("lock_file") != EXPECTED_LOCK_FILE:
            errors.append(f"regression_locks.lock_file must be {EXPECTED_LOCK_FILE!r}")
        elif not (root / EXPECTED_LOCK_FILE).is_file():
            errors.append(f"regression lock file is missing: {EXPECTED_LOCK_FILE}")
        if not _is_int(locks.get("max_allowed_regressions")) or locks.get("max_allowed_regressions") != 0:
            errors.append("regression_locks.max_allowed_regressions must be 0")

    invariants = state.get("global_invariants")
    if not isinstance(invariants, list) or not invariants:
        errors.append("global_invariants must be a non-empty list")
    else:
        names = set()
        for index, invariant in enumerate(invariants):
            label = f"global_invariants[{index}]"
            if not isinstance(invariant, dict):
                errors.append(f"{label} must be an object")
                continue
            name = invariant.get("name")
            if not isinstance(name, str) or not name:
                errors.append(f"{label}.name must be a non-empty string")
                continue
            if name in names:
                errors.append(f"duplicate global invariant name: {name}")
            names.add(name)
            command = invariant.get("command")
            if not isinstance(command, list) or not command or not all(isinstance(part, str) and part for part in command):
                errors.append(f"global invariant {name!r} command must be a non-empty list of strings")
                continue
            if run_commands:
                try:
                    result = subprocess.run(
                        _expand_command(command), cwd=root, capture_output=True, text=True,
                        timeout=COMMAND_TIMEOUT_SECONDS,
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    errors.append(f"global invariant {name!r} could not run: {exc}")
                    continue
                if result.returncode != 0:
                    detail = (result.stdout + result.stderr).strip()[-500:]
                    errors.append(f"global invariant {name!r} failed with exit {result.returncode}: {detail}")

    active = state.get("active_stage")
    if not isinstance(active, dict):
        errors.append("active_stage must be an object")
    elif not isinstance(active.get("failed_strategies"), list) or not all(
        isinstance(item, str) for item in active.get("failed_strategies", [])
    ):
        errors.append("active_stage.failed_strategies must be a list of strings")

    if isinstance(active, dict):
        threshold = active.get("min_delta_to_continue")
        deltas = active.get("recent_eval_deltas")
        if not _finite_number(threshold) or threshold <= 0:
            errors.append("active_stage.min_delta_to_continue must be a positive finite number")
        elif not isinstance(deltas, list) or not all(_finite_number(delta) for delta in deltas):
            errors.append("active_stage.recent_eval_deltas must be a list of finite numbers")
        elif len(deltas) >= 2 and all(delta < threshold for delta in deltas[-2:]):
            errors.append("Stall Breaker: last two eval deltas below min_delta_to_continue")

    return errors


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=ROOT / "handoff_state.json")
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--no-run-commands", action="store_true", help="Validate schema/locks only; skip invariant commands.")
    args = parser.parse_args(argv)
    try:
        state = json.loads(args.state.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"handoff_state validation failed: {exc}")
        return 1
    errors = validate_state(state, args.root, run_commands=not args.no_run_commands)
    if errors:
        print("handoff_state validation failed:")
        print("\n".join(f"- {error}" for error in errors))
        return 1
    print("handoff_state: OK (schema, regression locks, global invariants)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
