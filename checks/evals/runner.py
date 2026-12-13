# checks/evals/runner.py
"""Main evaluation harness runner.

Implements the CLI and orchestration for running evaluation suites against the
real FastAPI application via TestClient with fresh state per trial, 0-5 partial
credit grading, unbiased pass@k computation, and 4-panel Decision Decks.
"""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
import inspect
import json
import os
from pathlib import Path
import sys
import threading
import traceback
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from checks.evals.graders import PDF_E2E_Grader
from checks.evals.graders.pdf_e2e import compute_task_pass_k, compute_task_pass_pow_k, render_pass_k_plot
from checks.evals.suites import get_suite
from checks.evals.suites.base import current_usage_ledger
from src.ai.gateway import use_call_policy

REPORTS_DIR = Path("reports")
EVAL_TRACES_DIR = REPORTS_DIR / "eval_traces"

# Hard F12 ceilings for a live evaluation trial. Every live provider call reserves
# its worst-case cost before it is sent, so a single trial cannot overshoot `--budget`.
EVAL_MAX_OUTPUT_TOKENS = 4096
EVAL_MAX_INPUT_TOKENS = 20000


class EvalBudgetStop(RuntimeError):
    """The next live request cannot be sent without exceeding the F12 cap."""


class _EvalBudgetPolicy:
    """Pre-call F12 ceiling that reserves worst-case cost before every live call.

    Settles priced calls with the provider's exact Decimal cost and charges an
    unpriced failure (for example a read timeout) at its full reservation so the
    ledger can never silently undercount a failed call. Safe for concurrent live
    trials: reservations are tracked per thread while totals sit under one lock.
    """

    def __init__(self, limit: Decimal) -> None:
        self.mock = False
        self.max_output_tokens = EVAL_MAX_OUTPUT_TOKENS
        self.limit = limit
        self.spent = Decimal("0")
        self.unpriced = Decimal("0")
        self.reserved = Decimal("0")
        self.stopped: Optional[str] = None
        self._lock = threading.Lock()
        self._local = threading.local()

    def _thread_reservations(self) -> List[Decimal]:
        stack = getattr(self._local, "reservations", None)
        if stack is None:
            stack = []
            self._local.reservations = stack
        return stack

    def _reserve(self, worst_case: Decimal) -> None:
        stack = self._thread_reservations()
        if stack:
            raise EvalBudgetStop("Previous live request has an unsettled F12 usage record")
        with self._lock:
            if self.stopped:
                raise EvalBudgetStop(self.stopped)
            if self.spent + self.reserved + worst_case > self.limit:
                self.stopped = (
                    f"F12 budget stop: next request can cost up to INR {worst_case:f}; "
                    f"remaining INR {self.limit - self.spent:f}"
                )
                raise EvalBudgetStop(self.stopped)
            self.reserved += worst_case
        stack.append(worst_case)

    def _settle(self, cost: Optional[Decimal]) -> None:
        stack = self._thread_reservations()
        reservation = stack.pop() if stack else Decimal("0")
        if cost is None:
            cost = reservation
            with self._lock:
                self.unpriced += cost
        with self._lock:
            self.spent += cost
            self.reserved -= reservation
            if self.reserved < 0:
                self.reserved = Decimal("0")

    # CallPolicy protocol
    def observe_response(self, feature: str, content: str) -> None:
        return None

    def mock_response(self, feature: str) -> str:
        return os.getenv("AI_MOCK_RESPONSE", "Mock response")

    def before_request(self, model: str, input_rate: Decimal, output_rate: Decimal,
                       exchange_rate: Decimal) -> None:
        worst_case = (
            Decimal(EVAL_MAX_INPUT_TOKENS) * input_rate + Decimal(self.max_output_tokens) * output_rate
        ) * exchange_rate / Decimal(1000)
        self._reserve(worst_case)

    def after_request(self, cost: Optional[Decimal]) -> None:
        self._settle(cost)


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    """Parse command line arguments for the evaluation runner."""
    parser = argparse.ArgumentParser(description="Run evaluation suites against the FastAPI application")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--oracle", action="store_true", help="Score golden ledger routing offline")
    action.add_argument("--suite", help="Name of the test suite to run")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock", help="Test mode: mock or live")
    parser.add_argument("--k", type=int, default=1, help="Number of trials per case and pass@k metric (k>=1)")
    parser.add_argument("--budget", type=float, default=50.0, help="F12 INR spend cap for live mode")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of test cases")
    parser.add_argument(
        "--case",
        action="append",
        default=[],
        metavar="CASE_ID",
        help="Filter to matching case ID(s); repeat or comma-separate",
    )
    parser.add_argument(
        "--no-ocr-cache",
        action="store_true",
        help="Disable Stage-1 SHA-256 OCR cache under reports/ocr_cache/",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help=(
            "Parallel worker count: process pool for mock mode (default: CPU count), "
            "shared-process thread pool for live mode (default: 1)"
        ),
    )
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


def filter_test_cases(
    test_cases: List[Dict[str, Any]],
    cases: Optional[Sequence[str]] = None,
) -> List[Dict[str, Any]]:
    """Filter loaded test cases by exact or stem-normalized --case IDs."""
    if not cases:
        return test_cases
    requested: List[str] = []
    for item in cases:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned:
                requested.append(cleaned)
    if not requested:
        return test_cases

    by_norm: Dict[str, Dict[str, Any]] = {}
    for tc in test_cases:
        cid = str(tc.get("id") or "")
        by_norm[cid.casefold()] = tc
        if tc.get("path"):
            stem = Path(str(tc["path"])).stem.replace("-", "_")
            by_norm.setdefault(stem.casefold(), tc)

    selected: List[Dict[str, Any]] = []
    seen_ids: set[str] = set()
    unknown: List[str] = []
    for req in requested:
        norm = req.casefold()
        if norm.endswith(".pdf"):
            norm = norm[:-4]
        norm = norm.replace("-", "_")
        match = by_norm.get(norm)
        if match is None:
            unknown.append(req)
            continue
        cid = str(match.get("id") or "")
        if cid not in seen_ids:
            seen_ids.add(cid)
            selected.append(match)

    if unknown:
        sample = ", ".join(str(tc.get("id")) for tc in test_cases[:8])
        raise ValueError(f"Unknown --case ID(s): {', '.join(unknown)} (available e.g.: {sample}, ...)")
    return selected


def _invoke_suite_run(
    suite: Any,
    test_case: Dict[str, Any],
    mode: str,
    test_client: Optional[TestClient],
    *,
    trial_index: int,
    ocr_cache: bool,
) -> Dict[str, Any]:
    params = inspect.signature(suite.run).parameters
    kwargs: Dict[str, Any] = {}
    if "trial_index" in params:
        kwargs["trial_index"] = trial_index
    if "ocr_cache" in params:
        kwargs["ocr_cache"] = ocr_cache
    return suite.run(test_case, mode, test_client, **kwargs)


def _run_trial_worker(
    suite_name: str,
    test_case: Dict[str, Any],
    mode: str,
    trial_index: int,
    ocr_cache: bool = True,
) -> Dict[str, Any]:
    """Execute one isolated trial inside a worker process."""
    suite = get_suite(suite_name)
    try:
        return _invoke_suite_run(
            suite,
            test_case,
            mode,
            None,
            trial_index=trial_index,
            ocr_cache=ocr_cache,
        )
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


def _job_priority(item: Tuple[int, Dict[str, Any], int]) -> Tuple[int, int]:
    """Schedule larger inputs first so parallel workers drain together."""
    path_str = item[1].get("path")
    size_prio = -Path(path_str).stat().st_size if (path_str and Path(path_str).is_file()) else 0
    return (item[2], size_prio)


def _run_live_trial_worker(
    suite_name: str,
    test_case: Dict[str, Any],
    mode: str,
    trial_index: int,
    ocr_cache: bool,
    budget_policy: Optional[_EvalBudgetPolicy],
) -> Dict[str, Any]:
    """Execute one live trial inside a worker thread under the shared F12 policy."""
    if budget_policy is None:
        return _run_trial_worker(suite_name, test_case, mode, trial_index, ocr_cache)
    with use_call_policy(budget_policy):
        return _run_trial_worker(suite_name, test_case, mode, trial_index, ocr_cache)


@contextmanager
def _route_usage_ledger_to_context() -> Iterator[None]:
    """Make the gateway prefer the per-trial ContextVar usage ledger.

    Parallel live trials share one process, so the per-trial ``AI_USAGE_LEDGER``
    environment variable races between threads. The suite pins the ledger in a
    ContextVar that TestClient copies into endpoint worker threads; this hook
    swaps the environment value under a lock only for the duration of a write.
    """
    from src.ai import gateway

    original = gateway._append_record
    write_lock = threading.RLock()

    def _routed_append(record: Any) -> None:
        target = current_usage_ledger()
        with write_lock:
            if target is None:
                return original(record)
            previous = os.environ.get("AI_USAGE_LEDGER")
            os.environ["AI_USAGE_LEDGER"] = target
            try:
                return original(record)
            finally:
                if previous is None:
                    os.environ.pop("AI_USAGE_LEDGER", None)
                else:
                    os.environ["AI_USAGE_LEDGER"] = previous

    with patch.object(gateway, "_append_record", _routed_append):
        yield


def run_suite(
    suite_name: str,
    mode: str,
    limit: Optional[int] = None,
    *,
    k: int = 1,
    budget: Optional[float] = None,
    workers: Optional[int] = None,
    cases: Optional[Sequence[str]] = None,
    ocr_cache: bool = True,
    test_client: Optional[TestClient] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Run an evaluation suite across k independent fresh-state trials per case."""
    initialize_reports()
    suite = get_suite(suite_name)
    test_cases = filter_test_cases(suite.load_test_cases(mode), cases)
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
    if test_client is not None:
        workers = 1

    ordered_results: List[Optional[Dict[str, Any]]] = [None] * total_jobs
    spent_inr = Decimal("0")
    budget_cap = Decimal(str(budget)) if (mode == "live" and budget is not None) else None
    budget_policy = _EvalBudgetPolicy(budget_cap) if budget_cap is not None else None

    if mode == "live" and workers > 1 and total_jobs > 1:
        # Live trials share one process, so they run in a thread pool while the
        # thread-safe F12 reservation policy gates every provider call.
        completed = 0
        pending: Dict[Future, Tuple[int, Dict[str, Any], int]] = {}
        remaining_jobs = iter(sorted(jobs, key=_job_priority))
        max_in_flight = max(workers, min(total_jobs, workers * 2))

        def _budget_exhausted() -> bool:
            if budget_policy is None:
                return False
            return budget_policy.stopped is not None or budget_policy.spent >= budget_cap

        with _route_usage_ledger_to_context(), ThreadPoolExecutor(max_workers=workers) as pool:
            def _submit_next() -> bool:
                job = next(remaining_jobs, None)
                if job is None:
                    return False
                future = pool.submit(
                    _run_live_trial_worker,
                    suite_name,
                    job[1],
                    mode,
                    job[2],
                    ocr_cache,
                    budget_policy,
                )
                pending[future] = job
                return True

            while len(pending) < max_in_flight and not _budget_exhausted():
                if not _submit_next():
                    break
            while pending:
                done, _ = wait(set(pending), return_when=FIRST_COMPLETED)
                for future in done:
                    job_idx, tc, t_idx = pending.pop(future)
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
                while len(pending) < max_in_flight and not _budget_exhausted():
                    if not _submit_next():
                        break
        if budget_policy is not None:
            spent_inr = budget_policy.spent
            if budget_policy.stopped:
                print(budget_policy.stopped, flush=True)
    elif workers > 1 and total_jobs > 1:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            future_map = {
                pool.submit(_run_trial_worker, suite_name, tc, mode, t_idx, ocr_cache): (job_idx, tc, t_idx)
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
            if budget_policy is not None:
                if budget_policy.stopped or budget_policy.spent >= budget_cap:
                    reason = budget_policy.stopped or f"spent INR {budget_policy.spent} >= cap INR {budget_cap}"
                    print(f"F12 budget cap reached ({reason}); stopping live trials.", flush=True)
                    break
            elif budget_cap is not None and spent_inr >= budget_cap:
                print(f"F12 budget cap reached ({spent_inr} >= {budget_cap} INR); stopping live trials.", flush=True)
                break
            print(f"[{job_idx + 1}/{total_jobs}] Running: {tc.get('id', 'unknown')} (t{t_idx}/{k})", flush=True)
            try:
                if budget_policy is not None:
                    with use_call_policy(budget_policy):
                        res = _invoke_suite_run(
                            suite,
                            tc,
                            mode,
                            test_client,
                            trial_index=t_idx,
                            ocr_cache=ocr_cache,
                        )
                else:
                    res = _invoke_suite_run(
                        suite,
                        tc,
                        mode,
                        test_client,
                        trial_index=t_idx,
                        ocr_cache=ocr_cache,
                    )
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
            if budget_policy is not None:
                # Count priced calls and charge unpriced failures at their reservation.
                spent_inr = budget_policy.spent
                if budget_policy.stopped:
                    print(budget_policy.stopped, flush=True)
            else:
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


def compute_pass_pow_k(results: List[Dict[str, Any]], k: int) -> Tuple[float, List[float]]:
    """Compute unbiased per-task pass^k metric in [0.0, 1.0]."""
    return compute_task_pass_pow_k(results, k)


def save_pass_k_plot(
    pass_k_curve: List[float],
    suite_name: str,
    k: int,
    *,
    pass_k_data: Optional[Dict[int, Dict[str, Any]]] = None,
    pass_pow_k_data: Optional[Dict[int, Dict[str, Any]]] = None,
) -> None:
    """Save pass@k and pass^k curve plot to reports/eval_pass_k.png when k > 1."""
    if k <= 1 or (not pass_k_curve and not pass_k_data):
        return
    output_path = REPORTS_DIR / "eval_pass_k.png"
    data = pass_k_data or {k: {"curve": pass_k_curve}}
    render_pass_k_plot(
        data,
        output_path,
        f"pass@k vs. pass^k - {suite_name} (k={k})",
        pass_pow_k_data=pass_pow_k_data,
    )


def generate_decision_deck(results: List[Dict[str, Any]], suite_name: str) -> Dict[str, Any]:
    """Generate 5-panel decision deck structure from raw results."""
    grader = PDF_E2E_Grader()
    grader.grade(results)
    return grader.generate_decision_deck(suite_name=suite_name)


def generate_deck_markdown(deck: Dict[str, Any]) -> str:
    """Generate markdown representation of decision deck."""
    return PDF_E2E_Grader()._generate_deck_markdown(deck)


def run_oracle(fixture: Path) -> int:
    from src.ai.balance_sheet import _fast_path_suggestions

    rows = json.loads(fixture.read_text())["ledgers"]
    results = []
    with patch("src.ai.balance_sheet.call_ai", side_effect=AssertionError("oracle must run offline")):
        for row in rows:
            name = row["ledger_name"]
            matched, review = _fast_path_suggestions({name: row["context"]}, row["entity_type"])
            suggestion = matched.get(name)
            route = "review" if name in review else "fast_path"
            head = suggestion.head if suggestion else None
            passed = (route, head) == (row["expected_route"], row["expected_head"])
            results.append({"id": row["case_id"], "passed": passed})
            if not passed:
                print(f"Oracle mismatch: {row['case_id']}", file=sys.stderr)
    if not results or len({r["id"] for r in results}) != len(results):
        raise ValueError("oracle requires distinct, nonempty golden cases")
    metrics = PDF_E2E_Grader().grade(results)
    score = metrics["pass_pow_k_score"]
    print(f"Oracle: {metrics['passed_tests']}/{len(results)} golden cases, score {score}")
    return int(score != 1.0 or metrics["passed_tests"] != len(results))


def main(argv: Optional[List[str]] = None) -> int:
    """Main entry point for the evaluation runner."""
    try:
        args = parse_args(argv)
        if args.oracle:
            if args.mode != "mock":
                raise ValueError("--oracle requires offline mode")
            return run_oracle(ROOT / "tests/fixtures/f6_golden_ledgers.json")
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
            cases=args.case,
            ocr_cache=not args.no_ocr_cache,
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
        pass_pow_k_score = float(graded_results.get("pass_pow_k_score", 0.0))
        pass_k_display = f"{pass_k_score:.2%}" if suite_results["total_tests"] > 0 else "N/A"
        pass_pow_k_display = f"{pass_pow_k_score:.2%}" if suite_results["total_tests"] > 0 else "N/A"

        print("\n=== Evaluation Complete ===")
        print(f"Suite: {suite_name}")
        print(f"Mode: {mode}")
        print(f"Total Cases: {graded_results.get('total_cases', 0)}")
        print(f"Total Trials: {suite_results['total_tests']}")
        print(f"Passed Trials: {graded_results.get('passed_tests', 0)}")
        print(f"Average Score: {graded_results.get('average_score', 0.0):.2f} / 5.00")
        print(f"Pass@{k}: {pass_k_display}")
        print(f"Pass^{k}: {pass_pow_k_display}")
        if k > 1:
            print(f"Pass@k plot saved to: {REPORTS_DIR / 'eval_pass_k.png'}")
        print(f"Total AI Spend: INR {graded_results.get('total_cost_inr', '0')}")
        print(f"Results saved to: {output_file}")
        print(f"Deck saved to: {deck_file}")
        html_deck = REPORTS_DIR / "eval_deck.html"
        if html_deck.is_file():
            print(f"HTML deck saved to: {html_deck}")
        return 0
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
