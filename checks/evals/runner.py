# checks/evals/runner.py
"""Main evaluation harness runner.

Implements command-line interface for running evaluation suites with
support for different modes (mock/live), k-value computation for
pass@k metrics, and comprehensive result reporting.
"""

import argparse
import json
import sys
import traceback
from pathlib import Path
from typing import Dict, List, Tuple, Any
from datetime import datetime

import matplotlib.pyplot as plt

# Try to import suite and grader classes with multiple strategies
try:
    # Strategy 1: Direct import (works when run as script from project root)
    from checks.evals.suites import get_suite
    from checks.evals.suites import PDF_E2E_Suite
    from checks.evals.graders import PDF_E2E_Grader
except ImportError:
    try:
        # Strategy 2: Relative import within package
        from ...suites import get_suite
        from ...suites import PDF_E2E_Suite
        from ...graders import PDF_E2E_Grader
    except ImportError:
        try:
            # Strategy 3: Import from current directory structure
            sys.path.insert(0, str(Path.cwd()))
            from checks.evals.suites import get_suite
            from checks.evals.suites import PDF_E2E_Suite
            from checks.evals.graders import PDF_E2E_Grader
        except ImportError as e:
            print(f"Failed to import suite/grader classes: {e}", file=sys.stderr)
            sys.exit(1)

# Constants
REPORTS_DIR = Path("reports")
EVAL_TRACES_DIR = REPORTS_DIR / "eval_traces"


def parse_args(argv: List[str] = None) -> argparse.Namespace:
    """Parse command line arguments for the evaluation runner."""
    parser = argparse.ArgumentParser(description="Run evaluation suites against the application")
    parser.add_argument("--suite", required=True, help="Name of the test suite to run")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock", help="Test mode: mock or live")
    parser.add_argument("--k", type=int, default=1, help="Compute pass@k metrics; k>=1")
    parser.add_argument("--budget", type=float, default=1.0, help="F12 Budget cap (minutes)")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of test cases")
    parser.add_argument("--output", help="Output file for results JSON")
    return parser.parse_args(argv)


def initialize_reports() -> None:
    """Ensure reports directory structure exists."""
    REPORTS_DIR.mkdir(exist_ok=True)
    EVAL_TRACES_DIR.mkdir(exist_ok=True)


def load_test_cases(suite_name: str, mode: str) -> List[Dict[str, Any]]:
    """Load test cases from the specified suite.

    Args:
        suite_name: Name of the suite
        mode: Test mode (mock/live)

    Returns:
        List of test case dictionaries
    """
    suite = get_suite(suite_name)
    if not suite:
        raise ValueError(f"Suite '{suite_name}' not found")
    return suite.load_test_cases(mode)


def run_suite(
    suite_name: str,
    mode: str,
    limit: int = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Run complete evaluation suite.

    Args:
        suite_name: Name of the suite to run
        mode: Test mode (mock/live)
        limit: Maximum number of test cases to run

    Returns:
        Tuple of (suite_results, raw_results)
    """
    initialize_reports()
    test_cases = load_test_cases(suite_name, mode)
    if limit:
        test_cases = test_cases[:limit]

    # Initialize FastAPI TestClient for live mode
    test_client = None
    if mode == "live":
        try:
            from fastapi.testclient import TestClient
            from src.api.main import app
            test_client = TestClient(app, raise_server_exceptions=False)
        except Exception as e:
            print(f"Warning: Could not initialize TestClient: {e}", file=sys.stderr)

    results: List[Dict[str, Any]] = []
    start_time = datetime.now()
    budget_seconds = (budget * 60) if 'budget' in locals() else 300

    for i, test_case in enumerate(test_cases, 1):
        elapsed = (datetime.now() - start_time).total_seconds()
        if elapsed > budget_seconds:
            print(f"Budget cap reached after {elapsed:.1f}s ({i-1}/{len(test_cases)} tests)")
            break

        print(f"[{i}/{len(test_cases)}] Running: {test_case.get('id', 'unknown')}")
        try:
            # Run test through suite
            suite = get_suite(suite_name)
            test_result = suite.run(test_case, mode, test_client)
            results.append(test_result)
        except Exception as e:
            error_result = {
                "id": test_case.get("id"),
                "mode": mode,
                "status": "failed",
                "passed": False,
                "score": 0.0,
                "errors": [{"type": "exception", "message": str(e), "traceback": traceback.format_exc()}],
                "trace_id": suite._generate_trace_id(test_case.get("id", "")),
            }
            results.append(error_result)

    return {
        "suite": suite_name,
        "mode": mode,
        "total_tests": len(results),
        "results": results,
    }, results


def compute_pass_k(results: List[Dict[str, Any]], k: int) -> Tuple[float, List[float]]:
    """Compute pass@k metric.

    Returns:
        Tuple of (pass_k_score, list of incremental pass@k values)
    """
    if k < 1:
        return 0.0, []

    total_tests = len(results)
    if total_tests == 0:
        return 0.0, []

    cumulative_pass = 0
    pass_k_curve: List[float] = []
    for i, result in enumerate(results, 1):
        if result.get("passed", False):
            cumulative_pass += 1
        current_k = min(i, k)
        pass_k_curve.append(cumulative_pass / current_k)

    stabilized_idx = min(k - 1, len(pass_k_curve) - 1)
    stabilized_pass_k = pass_k_curve[stabilized_idx]

    return stabilized_pass_k, pass_k_curve


def save_pass_k_plot(pass_k_curve: List[float], suite_name: str, k: int) -> None:
    """Save pass@k curve plot.
        
    Args:
        pass_k_curve: List of pass@k values at each step
        suite_name: Name of the suite for filename
        k: k value used for evaluation
    """
    if not pass_k_curve or k <= 1:
        return

    try:
        plt.figure(figsize=(10, 6))
        plt.plot(range(1, len(pass_k_curve) + 1), pass_k_curve, marker='o', linewidth=2)
        plt.axhline(y=pass_k_curve[-1], color='r', linestyle='--', alpha=0.5, label=f"Final: {pass_k_curve[-1]:.2%}")
        plt.axvline(x=k, color='g', linestyle='--', alpha=0.5, label=f"k={k}")
        plt.title(f"Pass@{k} Learning Curve - {suite_name}")
        plt.xlabel("Number of Samples")
        plt.ylabel("Pass@{k}")
        plt.legend()
        plt.grid(True, alpha=0.3)
        plt.tight_layout()
        output_path = REPORTS_DIR / f"eval_pass_k_{suite_name}_{k}.png"
        plt.savefig(output_path)
        plt.close()
    except Exception as e:
        print(f"Warning: Failed to save plot: {e}")


def generate_decision_deck(results: List[Dict[str, Any]], suite_name: str) -> Dict[str, Any]:
    """Generate 4-panel decision deck.

    Returns:
        Dictionary with deck components
    """
    deck = {
        "headline": f"Evaluation Results: {suite_name} - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "stage_funnel": {},
        "fix_queue": {},
        "traces": {},
    }

    # Stage funnel
    for result in results:
        stage = result.get("stage", "unknown")
        status = result.get("status", "unknown")
        key = f"{stage}_{status}"
        deck["stage_funnel"][key] = deck["stage_funnel"].get(key, 0) + 1

    # Fix queue
    for result in results:
        if not result.get("passed", False):
            failure_type = result.get("failure_type", "unknown")
            deck["fix_queue"][failure_type] = deck["fix_queue"].get(failure_type, 0) + 1

    # Trace references
    for result in results:
        if not result.get("passed", False):
            trace_path = Path("reports/eval_traces") / result.get("trace_id", "")
            if trace_path.exists():
                deck["traces"][result.get("id", "unknown")] = str(trace_path)

    return deck


def main(argv: List[str] = None) -> int:
    """Main entry point for the evaluation runner."""
    try:
        args = parse_args(argv)
        suite_name = args.suite.lower()
        mode = args.mode.lower()
        k = max(1, args.k)
        budget = args.budget

        # Run suite
        suite_results, raw_results = run_suite(
            suite_name=suite_name,
            mode=mode,
            limit=args.limit,
        )

        # Grade results
        suite_obj = get_suite(suite_name)
        grader = PDF_E2E_Grader(suite_obj)
        graded_results = grader.grade(raw_results)

        # Save results JSON
        output_file = args.output or REPORTS_DIR / f"eval_results_{suite_name}_{mode}_{k}.json"
        with open(output_file, "w") as f:
            json.dump(graded_results, f, indent=2)

        # Save decision deck
        deck = generate_decision_deck(raw_results, suite_name)
        deck_file = REPORTS_DIR / f"eval_deck_latest.md"
        with open(deck_file, "w") as f:
            f.write(generate_deck_markdown(deck))

        # Save pass@k plot if k > 1
        pass_k_score, pass_k_curve = compute_pass_k(
            [r for r in raw_results if r.get("passed", False)], k
        )
        if k > 1:
            save_pass_k_plot(pass_k_curve, suite_name, k)

        print(f"\n=== Evaluation Complete ===")
        print(f"Suite: {suite_name}")
        print(f"Mode: {mode}")
        print(f"Total Tests: {suite_results['total_tests']}")
        print(f"Passed: {graded_results.get('passed_tests', 0)}")
        print(f"Pass@{k}: {pass_k_score:.2%}" if pass_k_score else "Pass@{k}: N/A")
        print(f"Results saved to: {output_file}")
        print(f"Deck saved to: {deck_file}")

        return 0
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1


def generate_deck_markdown(deck: Dict[str, Any]) -> str:
    """Generate markdown representation of decision deck."""
    lines = [f"# {deck['headline']}", "", "## Stage Funnel", ""]
    for key, count in sorted(deck["stage_funnel"].items(), key=lambda x: -x[1]):
        lines.append(f"- {key}: {count}")
    lines.extend(["", "## Ranked Fix Queue", ""])
    for failure_type, count in sorted(deck["fix_queue"].items(), key=lambda x: -x[1]):
        lines.append(f"- [{failure_type}] {count} instances")
    lines.extend(["", "## Trace References", ""])
    for test_id, trace_path in deck["traces"].items():
        lines.append(f"- [{test_id}]({trace_path}) - Failed")
    return "\n".join(lines)
