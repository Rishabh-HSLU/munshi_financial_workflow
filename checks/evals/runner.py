# checks/evals/runner.py
"""Main evaluation harness runner.

Implements the CLI and orchestration for running evaluation suites against the
real FastAPI application via TestClient with fresh state per trial, 0-5 partial
credit grading, unbiased pass@k computation, and 4-panel Decision Decks.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import sys
import traceback
from typing import Any, Dict, List, Optional, Tuple

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks.evals.graders import PDF_E2E_Grader
from checks.evals.graders.pdf_e2e import compute_task_pass_k, render_pass_k_plot
from checks.evals.suites import get_suite

REPORTS_DIR = Path("reports")
EVAL_TRACES_DIR = REPORTS_DIR / "eval_traces"


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse command line arguments for the evaluation runner."""
    parser = argparse.ArgumentParser(description="Run evaluation suites against the FastAPI application")
    parser.add_argument("--suite", required=True, help="Name of the test suite to run")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock", help="Test mode: mock or live")
    parser.add_argument("--k", type=int, default=1, help="Number of trials per case and pass@k metric (k>=1)")
    parser.add_argument("--budget", type=float, default=50.0, help="F12 INR spend cap for live mode")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of test cases")
    parser.add_argument("--workers", type=int, default=None, help="Parallel worker count for mock mode")
    parser.add_argument("--output", help="Output file for results JSON")
    return parser.parse_args(argv)


def initialize_reports() -> None:
    """Ensure reports directory structure exists."""
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    EVAL_TRACES_DIR.mkdir(parents=True, exist_ok=True)


def load_test_cases(suite_name: str, mode: str) -> List[Dict[str, Any]]:
    """Load test cases from the specified suite."""
    suite = get_suite(suite_name)
    return suite.load_test_cases(mode)


def _run_trial_worker(
    suite_name: str,
    test_case: Dict[str, Any],
    mode: str,
    trial_index: int,
) -> Dict[str, Any]:
    """Execute one isolated trial inside a worker process."""
    suite = get_suite(suite_name)
    try:
        return suite.run(test_case, mode, None, trial_index=trial_index)
    except Exception as exc:
        return {
            "id": test_case.get("id"),
            "trial_index": trial_index,
            "type": test_case.get("type", "unknown"),
            "mode": mode,
            "stage": "ingest",
            "status": "failed",
            "failure_type": "worker_exception",
            "passed": False,
            "score": 0.0,
            "errors": [{"type": "exception", "message": str(exc), "traceback": traceback.format_exc()}],
            "cost_inr": "0",
            "trace_id": suite._generate_trace_id(str(test_case.get("id", "unknown"))),
        }


def run_suite(
    suite_name: str,
    mode: str,
    limit: Optional[int] = None,
    *,
    k: int = 1,
    budget: Optional[float] = None,
    workers: Optional[int] = None,
    test_client: Optional[TestClient] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Run an evaluation suite across k independent fresh-state trials per case."""
    initialize_reports()
    suite = get_suite(suite_name)
    test_cases = suite.load_test_cases(mode)
    if limit is not None:
        test_cases = test_cases[:limit]

    k = max(1, k)
    jobs: List[Tuple[int, Dict[str, Any], int]] = []
    idx = 0
    for test_case in test_cases:
        for trial_index in range(1, k + 1):
            jobs.append((idx, test_case, trial_index))
            idx += 1

    total_jobs = len(jobs)
    if workers is None:
        workers = min(8, os.cpu_count() or 1) if (mode == "mock" and test_client is None) else 1
    workers = max(1, workers)
    if mode == "live" or test_client is not None:
        workers = 1

    ordered_results: List[Optional[Dict[str, Any]]] = [None] * total_jobs
    spent_inr = Decimal("0")
    budget_cap = Decimal(str(budget)) if (mode == "live" and budget is not None) else None

    if workers > 1 and total_jobs > 1:
        def _job_priority(item: Tuple[int, Dict[str, Any], int]) -> int:
            path_str = item[1].get("path")
            if path_str and Path(path_str).is_file():
                return -Path(path_str).stat().st_size
            return 0

        with ProcessPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(_run_trial_worker, suite_name, tc, mode, t_idx): (job_idx, tc, t_idx)
                for job_idx, tc, t_idx in sorted(jobs, key=_job_priority)
            }
            completed = 0
            for future in as_completed(future_map):
                job_idx, tc, t_idx = future_map[future]
                completed += 1
                try:
                    res = future.result()
                except Exception as exc:
                    res = {
                        "id": tc.get("id"),
                        "trial_index": t_idx,
                        "type": tc.get("type", "unknown"),
                        "mode": mode,
                        "stage": "ingest",
                        "status": "failed",
                        "failure_type": "worker_crash",
                        "passed": False,
                        "score": 0.0,
                        "errors": [{"type": "exception", "message": str(exc)}],
                        "cost_inr": "0",
                        "trace_id": suite._generate_trace_id(str(tc.get("id", "unknown"))),
                    }
                ordered_results[job_idx] = res
                print(
                    f"[{completed}/{total_jobs}] {res.get('id')} (t{t_idx}/{k}): "
                    f"stage={res.get('stage')} status={res.get('status')} score={res.get('score', 0.0):.2f}/5.0",
                    flush=True,
                )
    else:
        for job_idx, tc, t_idx in jobs:
            if budget_cap is not None and spent_inr >= budget_cap:
                print(f"F12 budget cap reached ({spent_inr} >= {budget_cap} INR); stopping live trials.", flush=True)
                break
            print(f"[{job_idx + 1}/{total_jobs}] Running: {tc.get('id', 'unknown')} (t{t_idx}/{k})", flush=True)
            try:
                res = suite.run(tc, mode, test_client, trial_index=t_idx)
            except Exception as exc:
                res = {
                    "id": tc.get("id"),
                    "trial_index": t_idx,
                    "type": tc.get("type", "unknown"),
                    "mode": mode,
                    "stage": "ingest",
                    "status": "failed",
                    "failure_type": "exception",
                    "passed": False,
                    "score": 0.0,
                    "errors": [{"type": "exception", "message": str(exc), "traceback": traceback.format_exc()}],
                    "cost_inr": "0",
                    "trace_id": suite._generate_trace_id(str(tc.get("id", "unknown"))),
                }
            ordered_results[job_idx] = res
            try:
                spent_inr += Decimal(str(res.get("cost_inr", "0")))
            except InvalidOperation:
                pass
            print(
                f"  -> stage={res.get('stage')} status={res.get('status')} score={res.get('score', 0.0):.2f}/5.0",
                flush=True,
            )

    results = [res for res in ordered_results if res is not None]
    return {
        "suite": suite_name,
        "mode": mode,
        "k": k,
        "total_cases": len(test_cases),
        "total_tests": len(results),
        "results": results,
    }, results


def compute_pass_k(results: List[Dict[str, Any]], k: int) -> Tuple[float, List[float]]:
    """Compute unbiased per-task pass@k metric in [0.0, 1.0]."""
    return compute_task_pass_k(results, k)


def save_pass_k_plot(pass_k_curve: List[float], suite_name: str, k: int) -> None:
    """Save pass@k curve plot using Pillow/matplotlib."""
    if not pass_k_curve or k <= 1:
        return
    output_path = REPORTS_DIR / f"eval_pass_k_{suite_name}_{k}.png"
    render_pass_k_plot({k: {"curve": pass_k_curve}}, output_path, f"Pass@{k} Learning Curve - {suite_name}")


def generate_decision_deck(results: List[Dict[str, Any]], suite_name: str) -> Dict[str, Any]:
    """Generate 4-panel decision deck structure from raw results."""
    grader = PDF_E2E_Grader()
    grader.grade(results)
    return grader.generate_decision_deck(suite_name=suite_name)


def generate_deck_markdown(deck: Dict[str, Any]) -> str:
    """Generate markdown representation of decision deck."""
    return PDF_E2E_Grader()._generate_deck_markdown(deck)


def main(argv: Optional[List[str]] = None) -> int:
    """Main entry point for the evaluation runner."""
    try:
        args = parse_args(argv)
        suite_name = args.suite.lower()
        mode = args.mode.lower()
        k = max(1, args.k)
        budget = args.budget

        suite_results, raw_results = run_suite(
            suite_name=suite_name,
            mode=mode,
            limit=args.limit,
            k=k,
            budget=budget,
            workers=args.workers,
        )

        suite_obj = get_suite(suite_name)
        grader = PDF_E2E_Grader(suite_obj)
        graded_results = grader.grade(raw_results, k=k)

        output_file = Path(args.output) if args.output else (REPORTS_DIR / f"eval_results_{suite_name}_{mode}_{k}.json")
        _, deck_file = grader.save_reports(
            REPORTS_DIR,
            results_path=output_file,
            suite_name=suite_name,
            mode=mode,
            k=k,
        )

        pass_k_score = float(graded_results.get("pass_k_score", 0.0))
        pass_k_display = f"{pass_k_score:.2%}" if suite_results["total_tests"] > 0 else "N/A"

        print("\n=== Evaluation Complete ===")
        print(f"Suite: {suite_name}")
        print(f"Mode: {mode}")
        print(f"Total Cases: {graded_results.get('total_cases', 0)}")
        print(f"Total Trials: {suite_results['total_tests']}")
        print(f"Passed Trials: {graded_results.get('passed_tests', 0)}")
        print(f"Average Score: {graded_results.get('average_score', 0.0):.2f} / 5.00")
        print(f"Pass@{k}: {pass_k_display}")
        print(f"Total AI Spend: INR {graded_results.get('total_cost_inr', '0')}")
        print(f"Results saved to: {output_file}")
        print(f"Deck saved to: {deck_file}")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
