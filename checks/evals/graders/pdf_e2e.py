# checks/evals/graders/pdf_e2e.py
"""PDF E2E test grader.

Computes unbiased per-task pass@k and pass^k metrics, partial-credit summary
statistics, 5-panel Decision Decks, and PNG learning curves without external
plotting dependencies.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import Image, ImageDraw

from checks.evals.suites.base import BaseSuite

ZERO = Decimal("0")

STAGE_LABELS: Tuple[Tuple[str, str], ...] = (
    ("stage1_geometry", "Stage 1: Geometry & OCR"),
    ("stage2_schema", "Stage 2: Schema Mapping"),
    ("stage3_reconcile", "Stage 3: Reconcile & Dedup"),
    ("stage4_repair", "Stage 4: Surgical Vision Repair"),
    ("detect_entity", "Detect Entity (/detect-entity)"),
    ("suggest_mappings", "Suggest Mappings (/suggest-mappings F6)"),
    ("compile", "Compile (/compile)"),
    ("export_pdf", "Export PDF (/export/pdf)"),
)


def compute_task_pass_k(results: List[Dict[str, Any]], k: int) -> Tuple[float, List[float]]:
    """Compute unbiased per-task pass@k across trial results in [0.0, 1.0].

    Groups trials by test case `id`, computes `1 - comb(n - c, m) / comb(n, m)`
    per case (with `m = min(k, n)` when `n < k`), and returns `(overall_pass_k, curve)`.
    """
    if k < 1 or not results:
        return 0.0, []

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in results:
        test_id = str(row.get("id") or "unknown")
        grouped.setdefault(test_id, []).append(row)

    curve: List[float] = []
    running_sum = 0.0
    for idx, trials in enumerate(grouped.values(), 1):
        n = len(trials)
        c = sum(1 for r in trials if r.get("passed", False))
        m = min(k, n)
        if n - c < m:
            task_pass = 1.0
        else:
            task_pass = 1.0 - (math.comb(n - c, m) / math.comb(n, m))
        running_sum += task_pass
        curve.append(running_sum / idx)

    return curve[-1], curve


def compute_task_pass_pow_k(results: List[Dict[str, Any]], k: int) -> Tuple[float, List[float]]:
    """Compute unbiased per-task pass^k (all k sampled trials succeed) in [0.0, 1.0].

    Groups trials by test case `id`, computes `comb(c, m) / comb(n, m)` per case
    (with `m = min(k, n)` when `n < k`), and returns `(overall_pass_pow_k, curve)`.
    """
    if k < 1 or not results:
        return 0.0, []

    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for row in results:
        test_id = str(row.get("id") or "unknown")
        grouped.setdefault(test_id, []).append(row)

    curve: List[float] = []
    running_sum = 0.0
    for idx, trials in enumerate(grouped.values(), 1):
        n = len(trials)
        c = sum(1 for r in trials if r.get("passed", False))
        m = min(k, n)
        task_pass_pow = math.comb(c, m) / math.comb(n, m)
        running_sum += task_pass_pow
        curve.append(running_sum / idx)

    return curve[-1], curve


def _draw_dashed_polyline(
    draw: ImageDraw.ImageDraw,
    coords: List[Tuple[int, int]],
    *,
    fill: Tuple[int, int, int],
    width: int = 2,
    dash_len: int = 10,
    gap_len: int = 6,
) -> None:
    """Draw a dashed polyline between coordinate pairs."""
    for (x0, y0), (x1, y1) in zip(coords[:-1], coords[1:], strict=True):
        dx = x1 - x0
        dy = y1 - y0
        dist = math.hypot(dx, dy)
        if dist <= 0:
            continue
        ux, uy = dx / dist, dy / dist
        pos = 0.0
        step = dash_len + gap_len
        while pos < dist:
            end = min(dist, pos + dash_len)
            sx = int(round(x0 + ux * pos))
            sy = int(round(y0 + uy * pos))
            ex = int(round(x0 + ux * end))
            ey = int(round(y0 + uy * end))
            draw.line((sx, sy, ex, ey), fill=fill, width=width)
            pos += step


def render_pass_k_plot(
    pass_k_data: Dict[int, Dict[str, Any]],
    output_path: Path,
    title: str,
    *,
    pass_pow_k_data: Optional[Dict[int, Dict[str, Any]]] = None,
) -> None:
    """Render pass@k and pass^k curves across k to PNG using matplotlib or Pillow."""
    if not pass_k_data:
        return
    output_path.parent.mkdir(parents=True, exist_ok=True)

    k_values = sorted(pass_k_data)
    use_k_axis = len(k_values) >= 2 or pass_pow_k_data is not None or all(
        "score" in pass_k_data[k_val] for k_val in k_values
    )

    if use_k_axis:
        pass_k_pts = [
            (k_val, float(pass_k_data[k_val].get("score", (pass_k_data[k_val].get("curve") or [0.0])[-1])))
            for k_val in k_values
        ]
        pass_pow_pts: List[Tuple[int, float]] = []
        if pass_pow_k_data:
            pass_pow_pts = [
                (
                    k_val,
                    float(
                        pass_pow_k_data[k_val].get(
                            "score", (pass_pow_k_data[k_val].get("curve") or [0.0])[-1]
                        )
                    ),
                )
                for k_val in sorted(pass_pow_k_data)
            ]
        try:
            import matplotlib.pyplot as plt  # type: ignore[import-not-found]

            plt.figure(figsize=(10, 6))
            plt.plot(
                [p[0] for p in pass_k_pts],
                [p[1] for p in pass_k_pts],
                marker="o",
                linewidth=2.5,
                color="#2563eb",
                label="pass@k (>=1 of k)",
            )
            if pass_pow_pts:
                plt.plot(
                    [p[0] for p in pass_pow_pts],
                    [p[1] for p in pass_pow_pts],
                    marker="s",
                    linewidth=2.5,
                    color="#dc2626",
                    label="pass^k (all k of k)",
                )
            plt.title(title)
            plt.xlabel("k (trials per case)")
            plt.ylabel("Rate")
            plt.xticks(k_values)
            plt.ylim(0.0, 1.05)
            plt.legend()
            plt.grid(True, alpha=0.3)
            plt.tight_layout()
            plt.savefig(output_path)
            plt.close()
            return
        except ImportError:
            pass

        width, height = 880, 520
        pad_l, pad_r, pad_t, pad_b = 72, 48, 84, 68
        img = Image.new("RGB", (width, height), (255, 255, 255))
        draw = ImageDraw.Draw(img)

        draw.text((pad_l, 16), title, fill=(17, 24, 39))
        # Legend header bar cleanly above the plot frame
        blue = (37, 99, 235)
        red = (220, 38, 38)
        draw.line((pad_l, 48, pad_l + 24, 48), fill=blue, width=3)
        draw.ellipse((pad_l + 8, 44, pad_l + 16, 52), fill=blue)
        draw.text((pad_l + 32, 42), "pass@k (>= 1 of k trials passes)", fill=(31, 41, 55))

        if pass_pow_pts:
            leg_x = pad_l + 280
            _draw_dashed_polyline(draw, [(leg_x, 48), (leg_x + 26, 48)], fill=red, width=3, dash_len=7, gap_len=4)
            draw.rectangle((leg_x + 9, 44, leg_x + 17, 52), outline=red, width=2)
            draw.text((leg_x + 34, 42), "pass^k (all k trials pass)", fill=(31, 41, 55))

        plot_w = width - pad_l - pad_r
        plot_h = height - pad_t - pad_b
        draw.rectangle((pad_l, pad_t, pad_l + plot_w, pad_t + plot_h), outline=(156, 163, 175), width=1)

        for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
            y = int(pad_t + plot_h * (1.0 - frac))
            draw.line((pad_l, y, pad_l + plot_w, y), fill=(229, 231, 235), width=1)
            draw.text((18, y - 6), f"{int(frac * 100)}%", fill=(75, 85, 99))

        n_k = len(k_values)
        inner_pad = min(70, plot_w // 6) if n_k > 1 else plot_w // 2
        span_w = max(1, plot_w - 2 * inner_pad)

        def _x_for_idx(i: int) -> int:
            if n_k <= 1:
                return pad_l + plot_w // 2
            return pad_l + inner_pad + int(i * span_w / (n_k - 1))

        def _y_for_val(val: float) -> int:
            clamped = max(0.0, min(1.0, float(val)))
            return int(pad_t + plot_h * (1.0 - clamped))

        for i, k_val in enumerate(k_values):
            x = _x_for_idx(i)
            draw.line((x, pad_t, x, pad_t + plot_h), fill=(243, 244, 246), width=1)
            draw.text((x - 10, pad_t + plot_h + 10), f"k={k_val}", fill=(55, 65, 81))
        draw.text((pad_l + plot_w // 2 - 72, height - 26), "k (trials per case)", fill=(55, 65, 81))

        pow_by_k = dict(pass_pow_pts)
        k_by_k = dict(pass_k_pts)

        k_coords = [(_x_for_idx(i), _y_for_val(v)) for i, (_, v) in enumerate(pass_k_pts)]
        if len(k_coords) >= 2:
            draw.line(k_coords, fill=blue, width=3)
        for x, y in k_coords:
            draw.ellipse((x - 5, y - 5, x + 5, y + 5), fill=blue)

        if pass_pow_pts:
            pow_coords = [(_x_for_idx(i), _y_for_val(v)) for i, (_, v) in enumerate(pass_pow_pts)]
            if len(pow_coords) >= 2:
                _draw_dashed_polyline(draw, pow_coords, fill=red, width=3)
            for x, y in pow_coords:
                draw.rectangle((x - 7, y - 7, x + 7, y + 7), outline=red, width=2)

        # Place data labels without collisions
        for i, k_val in enumerate(k_values):
            x = _x_for_idx(i)
            kv = k_by_k[k_val]
            ky = _y_for_val(kv)
            k_label = f"{kv:.1%}"
            pv = pow_by_k.get(k_val)
            if pv is None:
                ly = max(pad_t + 4, ky - 18) if ky > pad_t + 24 else ky + 10
                draw.text((x - 16, ly), k_label, fill=blue)
                continue
            py = _y_for_val(pv)
            p_label = f"{pv:.1%}"
            if abs(ky - py) < 22:
                k_ly = max(pad_t + 4, min(ky, py) - 18)
                p_ly = min(pad_t + plot_h - 14, max(ky, py) + 10)
            else:
                k_ly = max(pad_t + 4, ky - 18) if ky <= py else min(pad_t + plot_h - 14, ky + 10)
                p_ly = min(pad_t + plot_h - 14, py + 10) if py >= ky else max(pad_t + 4, py - 18)
            draw.text((x - 16, k_ly), k_label, fill=blue)
            draw.text((x - 16, p_ly), p_label, fill=red)

        img.save(output_path, format="PNG")
        return

    # Fallback: legacy single-k case curve
    width, height = 800, 460
    pad_l, pad_r, pad_t, pad_b = 64, 32, 48, 56
    img = Image.new("RGB", (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.text((pad_l, 16), title, fill=(31, 41, 55))
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b
    draw.rectangle((pad_l, pad_t, pad_l + plot_w, pad_t + plot_h), outline=(156, 163, 175), width=1)
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = int(pad_t + plot_h * (1.0 - frac))
        draw.line((pad_l, y, pad_l + plot_w, y), fill=(229, 231, 235), width=1)
        draw.text((12, y - 6), f"{int(frac * 100)}%", fill=(75, 85, 99))

    palette = ((37, 99, 235), (22, 163, 74), (217, 119, 6), (220, 38, 38))
    for idx, (k_val, data) in enumerate(sorted(pass_k_data.items())):
        curve = data.get("curve") or []
        if not curve:
            continue
        color = palette[idx % len(palette)]
        n_pts = len(curve)
        pts = []
        for i, val in enumerate(curve):
            x = pad_l + (int(i * plot_w / max(1, n_pts - 1)) if n_pts > 1 else plot_w // 2)
            y = int(pad_t + plot_h * (1.0 - max(0.0, min(1.0, float(val)))))
            pts.append((x, y))
        if len(pts) >= 2:
            draw.line(pts, fill=color, width=2)
        for x, y in pts:
            draw.ellipse((x - 3, y - 3, x + 3, y + 3), fill=color)
        draw.text((pad_l + idx * 90, height - 28), f"Pass@{k_val}: {curve[-1]:.1%}", fill=color)
    img.save(output_path, format="PNG")


class PDF_E2E_Grader:
    """Grader for PDF E2E test suite."""

    def __init__(self, suite: Optional[BaseSuite] = None) -> None:
        self.suite = suite
        self.results: List[Dict[str, Any]] = []
        self.metrics: Dict[str, Any] = {}

    def grade(self, raw_results: List[Dict[str, Any]], *, k: int = 1) -> Dict[str, Any]:
        """Process and grade raw trial results with pass@k and failure diagnostics."""
        self.results = list(raw_results)
        unique_ids = list(dict.fromkeys(str(r.get("id") or "unknown") for r in self.results))
        passed_trials = sum(1 for r in self.results if r.get("passed", False))
        failed_trials = len(self.results) - passed_trials

        by_case: Dict[str, List[Dict[str, Any]]] = {}
        for row in self.results:
            by_case.setdefault(str(row.get("id") or "unknown"), []).append(row)
        passed_cases = sum(1 for trials in by_case.values() if any(t.get("passed", False) for t in trials))

        total_cost = ZERO
        for row in self.results:
            try:
                total_cost += Decimal(str(row.get("cost_inr", "0")))
            except InvalidOperation:
                pass

        max_k = max(1, min(20, max((len(t) for t in by_case.values()), default=1), max(1, k)))
        pass_k_report: Dict[int, Dict[str, Any]] = {}
        pass_pow_k_report: Dict[int, Dict[str, Any]] = {}
        for k_val in range(1, max_k + 1):
            score, curve = compute_task_pass_k(self.results, k_val)
            pass_k_report[k_val] = {"score": score, "curve": curve}
            pow_score, pow_curve = compute_task_pass_pow_k(self.results, k_val)
            pass_pow_k_report[k_val] = {"score": pow_score, "curve": pow_curve}

        target_pass_k, _ = compute_task_pass_k(self.results, max(1, k))
        target_pass_pow_k, _ = compute_task_pass_pow_k(self.results, max(1, k))

        grade_report: Dict[str, Any] = {
            "total_cases": len(unique_ids),
            "passed_cases": passed_cases,
            "failed_cases": len(unique_ids) - passed_cases,
            "total_tests": len(self.results),
            "passed_tests": passed_trials,
            "failed_tests": failed_trials,
            "average_score": round(
                sum(float(r.get("score", 0.0)) for r in self.results) / max(len(self.results), 1),
                4,
            ),
            "pass_k_target": max(1, k),
            "pass_k_score": target_pass_k,
            "pass_pow_k_score": target_pass_pow_k,
            "total_cost_inr": str(total_cost),
            "score_distribution": self._compute_score_distribution(self.results),
            "pass_k": pass_k_report,
            "pass_pow_k": pass_pow_k_report,
            "detailed_analysis": self._generate_detailed_analysis(self.results),
            "generated_at": datetime.now(timezone.utc).isoformat(),
        }

        if k > 1 and pass_k_report:
            suite_name = self.suite.name if self.suite else "pdf_e2e"
            plot_title = f"pass@k vs. pass^k - {suite_name} ({len(unique_ids)} cases, k={k})"
            render_pass_k_plot(
                pass_k_report,
                Path("reports") / "eval_pass_k.png",
                plot_title,
                pass_pow_k_data=pass_pow_k_report,
            )

        self.metrics = grade_report
        return grade_report

    def _compute_pass_k(self, results: List[Dict[str, Any]], k: int) -> Tuple[float, List[float]]:
        """Compute pass@k metric."""
        return compute_task_pass_k(results, k)

    def _compute_score_distribution(self, results: List[Dict[str, Any]]) -> Dict[str, int]:
        """Compute distribution of 0-5 partial-credit scores across trials."""
        distribution: Dict[str, int] = {}
        for result in results:
            score = float(result.get("score", 0.0))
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
        """Generate detailed analysis by case type, stage, status, and failure type."""
        analysis: Dict[str, Any] = {
            "by_type": {"real": 0, "negative": 0},
            "by_status": {"passed": 0, "failed": 0},
            "by_stage": {},
            "by_failure_type": {},
            "by_score": {},
        }
        for result in results:
            test_type = str(result.get("type", "unknown"))
            analysis["by_type"][test_type] = analysis["by_type"].get(test_type, 0) + 1

            status = "passed" if result.get("passed", False) else "failed"
            analysis["by_status"][status] = analysis["by_status"].get(status, 0) + 1

            stage = str(result.get("stage", "unknown"))
            stage_key = f"{stage}_{status}"
            analysis["by_stage"][stage_key] = analysis["by_stage"].get(stage_key, 0) + 1

            if status == "failed":
                ftype = str(result.get("failure_type") or "unknown")
                analysis["by_failure_type"][ftype] = analysis["by_failure_type"].get(ftype, 0) + 1

            score_bucket = str(int(float(result.get("score", 0.0))))
            analysis["by_score"][score_bucket] = analysis["by_score"].get(score_bucket, 0) + 1
        return analysis

    def generate_decision_deck(
        self,
        *,
        suite_name: Optional[str] = None,
        mode: Optional[str] = None,
        k: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Generate structured 4-panel Decision Deck."""
        name = suite_name or (self.suite.name if self.suite else "pdf_e2e")
        inferred_mode = mode or (self.results[0].get("mode", "mock") if self.results else "mock")
        target_k = k or int(self.metrics.get("pass_k_target", 1))
        total_trials = len(self.results)
        passed_trials = sum(1 for r in self.results if r.get("passed", False))
        avg_score = sum(float(r.get("score", 0.0)) for r in self.results) / max(total_trials, 1)
        pass_k_val, _ = compute_task_pass_k(self.results, target_k)
        pass_pow_k_val, _ = compute_task_pass_pow_k(self.results, target_k)
        total_cost = ZERO
        for row in self.results:
            try:
                total_cost += Decimal(str(row.get("cost_inr", "0")))
            except InvalidOperation:
                pass

        unique_ids = {str(r.get("id") or "unknown") for r in self.results}
        real_count = len({str(r.get("id")) for r in self.results if r.get("type") == "real"})
        neg_count = len({str(r.get("id")) for r in self.results if r.get("type") == "negative"})

        deck: Dict[str, Any] = {
            "headline": f"Evaluation Decision Deck: {name} - {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')}",
            "summary": {
                "suite": name,
                "mode": inferred_mode,
                "k": target_k,
                "total_cases": len(unique_ids),
                "real_cases": real_count,
                "negative_cases": neg_count,
                "total_trials": total_trials,
                "passed_trials": passed_trials,
                "failed_trials": total_trials - passed_trials,
                "pass_k": pass_k_val,
                "pass_pow_k": pass_pow_k_val,
                "average_score": avg_score,
                "cost_inr": str(total_cost),
            },
            "stage_funnel": {},
            "fix_queue": [],
            "traces": [],
            "ai_deterministic_split": self._summarize_ai_deterministic_split(total_cost),
        }

        for result in self.results:
            stage = "negative_422" if result.get("type") == "negative" else str(result.get("stage", "unknown"))
            status = "passed" if result.get("passed", False) else "failed"
            key = f"{stage}_{status}"
            deck["stage_funnel"][key] = deck["stage_funnel"].get(key, 0) + 1

        grouped_failures: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for result in self.results:
            if result.get("passed", False):
                continue
            stage = "negative_422" if result.get("type") == "negative" else str(result.get("stage", "unknown"))
            ftype = str(result.get("failure_type") or "unknown")
            impact = max(0.0, 5.0 - float(result.get("score", 0.0)))
            bucket = grouped_failures.setdefault(
                (stage, ftype),
                {"stage": stage, "failure_type": ftype, "count": 0, "impact": 0.0, "samples": []},
            )
            bucket["count"] += 1
            bucket["impact"] += impact
            cid = str(result.get("id", "unknown"))
            if cid not in bucket["samples"] and len(bucket["samples"]) < 4:
                bucket["samples"].append(cid)

        deck["fix_queue"] = sorted(
            grouped_failures.values(),
            key=lambda item: (-item["impact"], -item["count"], item["stage"], item["failure_type"]),
        )

        for result in self.results:
            if result.get("passed", False):
                continue
            trace_id = str(result.get("trace_id") or "")
            summary_path = Path("reports/eval_traces") / trace_id / "trace_summary.json"
            trace_dir = Path("reports/eval_traces") / trace_id
            resolved = summary_path if summary_path.exists() else trace_dir
            if trace_id and resolved.exists():
                deck["traces"].append(
                    {
                        "id": str(result.get("id", "unknown")),
                        "stage": str(result.get("stage", "unknown")),
                        "failure_type": str(result.get("failure_type") or "unknown"),
                        "score": float(result.get("score", 0.0)),
                        "path": str(resolved),
                    }
                )

        return deck

    def _summarize_ai_deterministic_split(self, total_cost: Decimal) -> Dict[str, Any]:
        """Aggregate per-stage deterministic vs. AI execution counts and exact INR cost."""
        buckets: Dict[str, Dict[str, Any]] = {
            key: {
                "stage": key,
                "label": label,
                "deterministic": 0,
                "ai": 0,
                "ai_calls": 0,
                "cost_inr": ZERO,
            }
            for key, label in STAGE_LABELS
        }
        ingest_det = 0
        ingest_ai = 0
        ingest_total = 0

        for result in self.results:
            usage = result.get("stage_usage")
            if isinstance(usage, dict) and usage:
                has_ingest = any(
                    k in usage for k in ("stage1_geometry", "stage2_schema", "stage3_reconcile", "stage4_repair")
                )
                if has_ingest:
                    ingest_total += 1
                    used_ai_ingest = any(
                        usage.get(k, {}).get("mode") == "ai" or int(usage.get(k, {}).get("ai_calls", 0)) > 0
                        for k in ("stage2_schema", "stage4_repair")
                    )
                    if used_ai_ingest:
                        ingest_ai += 1
                    else:
                        ingest_det += 1

                for key, _label in STAGE_LABELS:
                    entry = usage.get(key)
                    if not isinstance(entry, dict):
                        continue
                    bucket = buckets[key]
                    if entry.get("mode") == "ai":
                        bucket["ai"] += 1
                    else:
                        bucket["deterministic"] += 1
                    bucket["ai_calls"] += int(entry.get("ai_calls", 0) or 0)
                    try:
                        bucket["cost_inr"] += Decimal(str(entry.get("cost_inr", "0")))
                    except InvalidOperation:
                        pass
                continue

            # Fallback inference when raw results lack stage_usage telemetry
            steps = result.get("steps") or {}
            ftype = str(result.get("failure_type") or "")
            if "ingest" in steps:
                ingest_total += 1
                buckets["stage1_geometry"]["deterministic"] += 1
                buckets["stage2_schema"]["ai" if ftype == "stage2_schema_ai_required" else "deterministic"] += 1
                if ftype not in ("stage2_schema_ai_required", "stage2_non_tb_rejected"):
                    buckets["stage3_reconcile"]["deterministic"] += 1
                if ftype in ("stage4_crop_limit_exceeded", "stage4_repair_rejected"):
                    buckets["stage4_repair"]["ai" if ftype == "stage4_repair_rejected" else "deterministic"] += 1
                if ftype in ("stage2_schema_ai_required", "stage4_repair_rejected"):
                    ingest_ai += 1
                else:
                    ingest_det += 1
            if "detect_entity" in steps:
                buckets["detect_entity"]["deterministic"] += 1
            if "suggest_mappings" in steps:
                buckets["suggest_mappings"]["ai"] += 1
                buckets["suggest_mappings"]["ai_calls"] += 1
            if "compile" in steps:
                buckets["compile"]["deterministic"] += 1
            if "export_pdf" in steps:
                buckets["export_pdf"]["deterministic"] += 1

        rows: List[Dict[str, Any]] = []
        tot_det = 0
        tot_ai = 0
        tot_calls = 0
        tot_stage_cost = ZERO
        for key, _label in STAGE_LABELS:
            b = buckets[key]
            tot_det += b["deterministic"]
            tot_ai += b["ai"]
            tot_calls += b["ai_calls"]
            tot_stage_cost += b["cost_inr"]
            rows.append(
                {
                    "stage": b["stage"],
                    "label": b["label"],
                    "deterministic": b["deterministic"],
                    "ai": b["ai"],
                    "ai_calls": b["ai_calls"],
                    "cost_inr": str(b["cost_inr"]),
                }
            )

        return {
            "ingest_deterministic_trials": ingest_det,
            "ingest_ai_trials": ingest_ai,
            "ingest_total_trials": ingest_total,
            "total_deterministic": tot_det,
            "total_ai": tot_ai,
            "total_ai_calls": tot_calls,
            "total_cost_inr": str(total_cost if total_cost > tot_stage_cost else tot_stage_cost),
            "stages": rows,
        }

    def save_reports(
        self,
        output_dir: Optional[Path] = None,
        *,
        results_path: Optional[Path] = None,
        suite_name: Optional[str] = None,
        mode: Optional[str] = None,
        k: Optional[int] = None,
    ) -> Tuple[Path, Path]:
        """Save evaluation results JSON and 5-panel Decision Deck markdown."""
        output_dir = output_dir or Path("reports")
        output_dir.mkdir(parents=True, exist_ok=True)

        target_results = results_path or (output_dir / "eval_results_pdf_e2e.json")
        with target_results.open("w", encoding="utf-8") as handle:
            json.dump({"metrics": self.metrics, "results": self.results}, handle, indent=2)

        deck = self.generate_decision_deck(suite_name=suite_name, mode=mode, k=k)
        deck_path = output_dir / "eval_deck_latest.md"
        with deck_path.open("w", encoding="utf-8") as handle:
            handle.write(self._generate_deck_markdown(deck))
        return target_results, deck_path

    def _generate_deck_markdown(self, deck: Dict[str, Any]) -> str:
        """Render the 5-panel Decision Deck markdown."""
        s = deck.get("summary") or {}
        target_k = s.get("k", 1)
        pass_pow_str = f" | Pass^{target_k}: `{s.get('pass_pow_k', 0.0):.2%}`" if "pass_pow_k" in s else ""
        lines = [
            f"# {deck['headline']}",
            "",
            "## 1. Headline Summary",
            f"- Suite: `{s.get('suite', 'pdf_e2e')}` | Mode: `{s.get('mode', 'mock')}` | k: `{target_k}` | AI Spend: `INR {s.get('cost_inr', '0')}`",
            f"- Cases: `{s.get('total_cases', 0)}` ({s.get('real_cases', 0)} dev_corpus inputs + {s.get('negative_cases', 0)} negative 422) | Trials: `{s.get('total_trials', 0)}`",
            f"- Passed: `{s.get('passed_trials', 0)}/{s.get('total_trials', 0)}` | Pass@{target_k}: `{s.get('pass_k', 0.0):.2%}`{pass_pow_str} | Avg Score: `{s.get('average_score', 0.0):.2f}/5.00`",
            "",
            "## 2. Stage Funnel",
        ]
        funnel = deck.get("stage_funnel") or {}
        if funnel:
            for key, count in sorted(funnel.items(), key=lambda x: (-x[1], x[0])):
                lines.append(f"- {key}: {count}")
        else:
            lines.append("- (no trials executed)")

        lines.extend(["", "## 3. Ranked Fix Queue"])
        fix_queue = deck.get("fix_queue") or []
        if fix_queue:
            for idx, item in enumerate(fix_queue, 1):
                samples = ", ".join(item.get("samples") or ())
                lines.append(
                    f"{idx}. [{item['stage']} / {item['failure_type']}] {item['count']} instances "
                    f"(impact: {item['impact']:.1f} pts; e.g. {samples})"
                )
        else:
            lines.append("- No failures recorded.")

        lines.extend(["", "## 4. Trace References"])
        traces = deck.get("traces") or []
        if traces:
            for trace in traces:
                lines.append(
                    f"- {trace['id']} ({trace['stage']} / {trace['failure_type']}, {trace['score']:.1f}/5.0): `{trace['path']}`"
                )
        else:
            lines.append("- No failure traces recorded.")

        split = deck.get("ai_deterministic_split") or {}
        lines.extend(["", "## 5. AI vs. Deterministic Split & Cost"])
        lines.append(
            f"- Ingest Split: `{split.get('ingest_deterministic_trials', 0)}` deterministic (0 AI calls) vs "
            f"`{split.get('ingest_ai_trials', 0)}` AI-assisted (`{split.get('ingest_total_trials', 0)}` ingest trials) | "
            f"Total AI Spend: `INR {split.get('total_cost_inr', s.get('cost_inr', '0'))}`"
        )
        stages = split.get("stages") or []
        if stages:
            lines.extend([
                "",
                "| Stage | Deterministic | AI | AI Calls | Cost (INR) |",
                "| --- | ---: | ---: | ---: | ---: |",
            ])
            for row in stages:
                lines.append(
                    f"| {row['label']} | {row['deterministic']} | {row['ai']} | {row['ai_calls']} | INR {row['cost_inr']} |"
                )
            lines.append(
                f"| **Total** | **{split.get('total_deterministic', 0)}** | **{split.get('total_ai', 0)}** | "
                f"**{split.get('total_ai_calls', 0)}** | **INR {split.get('total_cost_inr', '0')}** |"
            )

        return "\n".join(lines) + "\n"
