# checks/evals/graders/pdf_e2e.py
"""PDF E2E test grader.

Implements grading logic for PDF end-to-end tests, computing pass@k
metrics and generating evaluation reports. Reuses the suite's test
execution but provides additional grading analysis.
"""

from __future__ import annotations

import json
import matplotlib.pyplot as plt
from pathlib import Path
from typing import Dict, List, Any, Tuple
from datetime import datetime

from checks.evals.suites.pdf_e2e import PDF_E2E_Suite


class PDF_E2E_Grader:
    """Grader for PDF E2E test suite.

    Handles detailed analysis of test results, pass@k computation,
    and generation of evaluation reports and visualizations.
    """

    def __init__(self, suite: PDF_E2E_Suite):
        self.suite = suite
        self.results: List[Dict[str, Any]] = []
        self.metrics: Dict[str, Any] = {}

    def grade(self, raw_results: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Process and grade raw test results.

        Returns comprehensive grading report with pass@k metrics.
        """
        self.results = raw_results
        grade_report = {
            "total_tests": len(raw_results),
            "passed_tests": sum(1 for r in raw_results if r.get("passed", False)),
            "failed_tests": sum(1 for r in raw_results if not r.get("passed", False)),
            "average_score": sum(r.get("score", 0) for r in raw_results) / max(len(raw_results), 1),
            "score_distribution": self._compute_score_distribution(raw_results),
            "pass_k": {},
            "detailed_analysis": {},
            "generated_at": datetime.now().isoformat(),
        }

        # Compute pass@k for various k values
        max_k = min(20, len(raw_results))
        for k in range(1, max_k + 1):
            pass_k, curve = self._compute_pass_k(raw_results, k)
            grade_report["pass_k"][k] = {
                "score": pass_k,
                "curve": curve,
            }

        # Generate detailed analysis
        grade_report["detailed_analysis"] = self._generate_detailed_analysis(raw_results)

        # Save visualization if k > 1
        if max_k > 1:
            self._save_pass_k_plot(grade_report["pass_k"], max_k)

        self.metrics = grade_report
        return grade_report

    def _compute_pass_k(self, results: List[Dict[str, Any]], k: int) -> Tuple[float, List[float]]:
        """Compute pass@k metric.

        Returns stabilized pass@k score and learning curve.
        """
        if k < 1 or not results:
            return 0.0, []

        # Sort results by test order (preserving input order)
        cumulative_pass = 0
        pass_k_curve: List[float] = []

        for i, result in enumerate(results, 1):
            if result.get("passed", False):
                cumulative_pass += 1
            # For pass@k at position i, consider min(i, k) samples
            current_k = min(i, k)
            pass_k_curve.append(cumulative_pass / current_k)

        # Final pass@k (stabilized)
        final_pass_k = cumulative_pass / len(results)
        # For k > 1, use the value at k or end of sequence
        stabilized_idx = min(k - 1, len(pass_k_curve) - 1)
        stabilized_pass_k = pass_k_curve[stabilized_idx]

        return stabilized_pass_k, pass_k_curve

    def _compute_score_distribution(self, results: List[Dict[str, Any]]) -> Dict[str, int]:
        """Compute distribution of scores across test cases."""
        distribution: Dict[str, int] = {}
        for result in results:
            score = result.get("score", 0)
            # Bucket scores
            if score >= 5.0:
                bucket = "5.0"
            elif score >= 4.0:
                bucket = "4.0-4.9"
            elif score >= 3.0:
                bucket = "3.0-3.9"
            elif score >= 2.0:
                bucket = "2.0-2.9"
            elif score >= 1.0:
                bucket = "1.0-1.9"
            else:
                bucket = "0.0-0.9"
            distribution[bucket] = distribution.get(bucket, 0) + 1
        return distribution

    def _generate_detailed_analysis(self, results: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Generate detailed analysis by failure type and category."""
        analysis = {
            "by_type": {"real": 0, "negative": 0},
            "by_status": {"passed": 0, "failed": 0},
            "by_score": {},
            "errors": {},
        }

        for result in results:
            test_type = result.get("type", "unknown")
            analysis["by_type"][test_type] = analysis["by_type"].get(test_type, 0) + 1
            analysis["by_status"][result.get("status", "unknown")] = (
                analysis["by_status"].get(result.get("status", "unknown"), 0) + 1
            )
            score = result.get("score", 0)
            analysis["by_score"][f"{int(score)}"] = analysis["by_score"].get(f"{int(score)}", 0) + 1
            for error in result.get("errors", []):
                error_type = error.get("type", "unknown") if isinstance(error, dict) else str(error)
                analysis["errors"][error_type] = analysis["errors"].get(error_type, 0) + 1

        return analysis

    def _save_pass_k_plot(self, pass_k_data: Dict[int, Dict[str, Any]], max_k: int) -> None:
        """Save pass@k plot to reports directory."""
        try:
            plt.figure(figsize=(10, 6))
            for k, data in pass_k_data.items():
                curve = data["curve"]
                plt.plot(
                    range(1, len(curve) + 1),
                    curve,
                    marker='o',
                    label=f"Pass@{k}"
                )
            plt.title(f"Pass@k Learning Curve - PDF E2E Suite")
            plt.xlabel("Number of Samples")
            plt.ylabel("Pass@{k}")
            plt.legend()
            plt.grid(True, alpha=0.3)
            plt.tight_layout()
            output_path = Path("reports") / f"eval_pass_k_pdf_e2e_{max_k}.png"
            plt.savefig(output_path)
            plt.close()
        except Exception as e:
            print(f"Warning: Failed to save pass@k plot: {e}")

    def generate_decision_deck(self) -> Dict[str, Any]:
        """Generate 4-panel decision deck.

        Returns deck structure compatible with runner's deck generation.
        """
        deck = {
            "headline": f"PDF E2E Evaluation - {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "stage_funnel": {},
            "fix_queue": {},
            "traces": {},
        }

        # Stage funnel
        for result in self.results:
            stage = result.get("stage", "unknown")
            status = result.get("status", "unknown")
            key = f"{stage}_{status}"
            deck["stage_funnel"][key] = deck["stage_funnel"].get(key, 0) + 1

        # Fix queue - rank by failure impact
        for result in self.results:
            if not result.get("passed", False):
                # Higher score = more critical
                priority = 5 - result.get("score", 0)
                failure_type = result.get("failure_type", "unknown")
                deck["fix_queue"][failure_type] = deck["fix_queue"].get(failure_type, 0) + 1

        # Trace references
        for result in self.results:
            if not result.get("passed", False):
                trace_path = Path("reports/eval_traces") / result.get("trace_id", "")
                if trace_path.exists():
                    deck["traces"][result.get("id", "unknown")] = str(trace_path)

        return deck

    def save_reports(self, output_dir: Path = None) -> None:
        """Save evaluation reports and deck.

        Args:
            output_dir: Base directory for reports (defaults to reports/)
        """
        output_dir = output_dir or Path("reports")
        output_dir.mkdir(exist_ok=True)

        # Save detailed results
        results_path = output_dir / "eval_results_pdf_e2e.json"
        with open(results_path, "w") as f:
            json.dump({"results": self.results, "metrics": self.metrics}, f, indent=2)

        # Save deck markdown
        deck = self.generate_decision_deck()
        deck_path = output_dir / "eval_deck_latest.md"
        with open(deck_path, "w") as f:
            f.write(self._generate_deck_markdown(deck))

        print(f"Reports saved to: {output_dir}")

    def _generate_deck_markdown(self, deck: Dict[str, Any]) -> str:
        """Generate markdown for decision deck."""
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
