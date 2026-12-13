"""Promote stable PDF outcomes from an uncached benchmark_extractors JSON report."""
import argparse
from collections import defaultdict
import fcntl
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from checks.validate_handoff_state import ROOT, validate_state

SAFE = {"auto_verified", "needs_ca_review", "hard_integrity_block"}


def candidates(report, policy):
    if report.get("no_cache") is not policy["require_uncached"] or not report.get("results"):
        raise ValueError("expected a nonempty --no-cache benchmark report")
    outcomes = defaultdict(list)
    for run in report["results"]:
        k = run["k"]
        if type(k) is not int or k < policy["min_k"] or run.get("no_cache") is not True:
            raise ValueError("extractor run fails graduation k or cache requirement")
        grouped = defaultdict(dict)
        for row in run["trials"]:
            task, index = row["id"], row["trial"]
            if not isinstance(task, str) or not task.strip() or type(index) is not int or not 1 <= index <= k:
                raise ValueError("invalid task or trial index")
            if index in grouped[task] or type(row["passed"]) is not bool:
                raise ValueError(f"{task}: duplicate trial or invalid passed flag")
            grouped[task][index] = row
        if not grouped or run.get("pdf_count", len(grouped)) != len(grouped):
            raise ValueError("missing PDF trials")
        for task, trials in grouped.items():
            if len(trials) != k:
                raise ValueError(f"{task}: incomplete trials")
            states = {(r["expected_outcome"], r["safe_end_state"]) for r in trials.values()}
            if len(states) == 1 and all(r["passed"] for r in trials.values()):
                expected, actual = states.pop()
                if expected not in SAFE or actual not in SAFE or (
                    expected != actual and (expected, actual) != ("needs_ca_review", "auto_verified")
                ):
                    raise ValueError(f"{task}: inconsistent passing outcome")
                outcomes[task].append((expected, actual))
            else:
                outcomes[task].append(None)
    return {task: {"expected_outcome": rows[0][0], "safe_end_state": rows[0][1]}
            for task, rows in outcomes.items() if rows[0] is not None and len(set(rows)) == 1}


def graduate(report_path, state_path, apply):
    root = state_path.resolve().parent
    state = json.loads(state_path.read_text())
    errors = validate_state(state, root, run_commands=False)
    if errors:
        raise ValueError("; ".join(errors))
    policy = state["graduation_policy"]
    promotions = candidates(json.loads(report_path.read_text()), policy)
    target = root / policy["target_lock_file"]
    # Serialize the read/merge/replace even when another CLI invocation is applying.
    directory = os.open(target.parent, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX if apply else fcntl.LOCK_SH)
        lock = json.loads(target.read_text())
        pdfs = lock["pdfs"]
        if not isinstance(pdfs, dict) or lock["count"] != len(pdfs):
            raise ValueError("invalid regression lock count or PDF mapping")
        for task in pdfs.keys() & promotions.keys():
            if any(pdfs[task].get(key) != value for key, value in promotions[task].items()):
                raise ValueError(f"{task}: conflicts with existing regression lock")
        additions = {task: value for task, value in promotions.items() if task not in pdfs}
        if apply and additions:
            pdfs.update(additions)
            lock["count"] = len(pdfs)
            with TemporaryDirectory(dir=target.parent) as staging:
                temporary = Path(staging) / target.name
                temporary.write_text(json.dumps(lock, indent=2, ensure_ascii=False) + "\n")
                temporary.chmod(target.stat().st_mode)
                os.replace(temporary, target)
        return sorted(additions)
    finally:
        os.close(directory)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--state", type=Path, default=ROOT / "handoff_state.json")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Preview promotions (default)")
    mode.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    try:
        tasks = graduate(args.report, args.state, args.apply)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        print(f"Graduation failed: {exc}")
        return 1
    print(f"{'Promoted' if args.apply else 'Would promote'} {len(tasks)}: {', '.join(tasks)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
