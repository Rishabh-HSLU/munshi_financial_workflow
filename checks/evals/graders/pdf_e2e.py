# checks/evals/graders/pdf_e2e.py
"""PDF E2E test grader.

Computes unbiased per-task pass@k and pass^k metrics, partial-credit summary
statistics, 5-panel Decision Decks, and PNG learning curves without external
plotting dependencies.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import html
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


_STAGE_DISPLAY_ORDER: Tuple[str, ...] = (
    "stage1_geometry",
    "stage2_schema",
    "stage3_reconcile",
    "stage4_repair",
    "detect_entity",
    "suggest_mappings",
    "compile",
    "export_pdf",
    "ingest",
    "negative_422",
    "unknown",
)


def _html_escape(value: Any) -> str:
    """Escape arbitrary values for safe HTML text and attribute embedding."""
    return html.escape(str(value), quote=True)


def _stage_rank(stage: str) -> int:
    try:
        return _STAGE_DISPLAY_ORDER.index(stage)
    except ValueError:
        return len(_STAGE_DISPLAY_ORDER)


def _render_pass_k_svg(
    pass_k_report: Dict[int, Dict[str, Any]],
    pass_pow_k_report: Dict[int, Dict[str, Any]],
) -> str:
    """Render a self-contained inline SVG pass@k vs. pass^k curve with hover tooltips."""
    k_values = sorted({int(key) for key in (*pass_k_report, *pass_pow_k_report) if int(key) > 0})
    if not k_values:
        return '<p class="empty">No pass@k data recorded.</p>'

    def _score(report: Dict[int, Dict[str, Any]], k_val: int) -> Optional[float]:
        entry = report.get(k_val)
        if not isinstance(entry, dict):
            return None
        curve = entry.get("curve") or []
        value = entry.get("score", curve[-1] if curve else 0.0)
        try:
            return max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return None

    width, height = 760, 320
    pad_l, pad_r, pad_t, pad_b = 64, 28, 36, 58
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    def _x(index: int) -> float:
        if len(k_values) == 1:
            return pad_l + plot_w / 2
        return pad_l + index * plot_w / (len(k_values) - 1)

    def _y(value: float) -> float:
        return pad_t + plot_h * (1.0 - value)

    parts: List[str] = [
        f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="pass@k versus pass^k curve">',
        f'<rect x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>',
    ]
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        y = _y(frac)
        parts.append(f'<line x1="{pad_l}" y1="{y:.1f}" x2="{pad_l + plot_w}" y2="{y:.1f}" stroke="#e5e7eb"/>')
        parts.append(f'<text x="{pad_l - 10}" y="{y + 4:.1f}" text-anchor="end" class="axis">{int(frac * 100)}%</text>')
    for index, k_val in enumerate(k_values):
        x = _x(index)
        parts.append(f'<line x1="{x:.1f}" y1="{pad_t}" x2="{x:.1f}" y2="{pad_t + plot_h}" stroke="#f3f4f6"/>')
        parts.append(f'<text x="{x:.1f}" y="{pad_t + plot_h + 20}" text-anchor="middle" class="axis">k={k_val}</text>')
    parts.append(
        f'<text x="{pad_l + plot_w / 2:.1f}" y="{height - 12}" text-anchor="middle" class="axis">k (trials per case)</text>'
    )

    legend_y = 20
    parts.append(f'<line x1="{pad_l}" y1="{legend_y}" x2="{pad_l + 26}" y2="{legend_y}" stroke="#2563eb" stroke-width="3"/>')
    parts.append(f'<circle cx="{pad_l + 13}" cy="{legend_y}" r="4.5" fill="#2563eb"/>')
    parts.append(f'<text x="{pad_l + 34}" y="{legend_y + 4}" class="axis">pass@k (&#8805; 1 of k)</text>')
    legend_x2 = pad_l + 230
    parts.append(
        f'<line x1="{legend_x2}" y1="{legend_y}" x2="{legend_x2 + 26}" y2="{legend_y}" '
        'stroke="#dc2626" stroke-width="3" stroke-dasharray="7 4"/>'
    )
    parts.append(
        f'<rect x="{legend_x2 + 9}" y="{legend_y - 4.5}" width="9" height="9" fill="none" stroke="#dc2626" stroke-width="2"/>'
    )
    parts.append(f'<text x="{legend_x2 + 34}" y="{legend_y + 4}" class="axis">pass^k (all k of k)</text>')

    def _series_points(report: Dict[int, Dict[str, Any]]) -> List[Tuple[int, int, float]]:
        points: List[Tuple[int, int, float]] = []
        for index, k_val in enumerate(k_values):
            score = _score(report, k_val)
            if score is not None:
                points.append((index, k_val, score))
        return points

    pass_points = _series_points(pass_k_report)
    pow_points = _series_points(pass_pow_k_report)

    if len(pass_points) >= 2:
        coords = " ".join(f"{_x(i):.1f},{_y(v):.1f}" for i, _k, v in pass_points)
        parts.append(f'<polyline points="{coords}" fill="none" stroke="#2563eb" stroke-width="2.5"/>')
    for index, k_val, value in pass_points:
        parts.append(
            f'<circle cx="{_x(index):.1f}" cy="{_y(value):.1f}" r="5" fill="#2563eb">'
            f"<title>pass@{k_val}: {value:.2%}</title></circle>"
        )
    if len(pow_points) >= 2:
        coords = " ".join(f"{_x(i):.1f},{_y(v):.1f}" for i, _k, v in pow_points)
        parts.append(f'<polyline points="{coords}" fill="none" stroke="#dc2626" stroke-width="2.5" stroke-dasharray="8 5"/>')
    for index, k_val, value in pow_points:
        parts.append(
            f'<rect x="{_x(index) - 5:.1f}" y="{_y(value) - 5:.1f}" width="10" height="10" '
            f'fill="#ffffff" stroke="#dc2626" stroke-width="2"><title>pass^{k_val}: {value:.2%}</title></rect>'
        )
    parts.append("</svg>")
    return "".join(parts)


_DECK_CSS = """
:root { --ink:#0f172a; --muted:#64748b; --line:#e2e8f0; --blue:#2563eb; --red:#dc2626; --green:#16a34a; --bg:#f8fafc; }
* { box-sizing:border-box; }
[hidden] { display:none !important; }
body { margin:0; background:var(--bg); color:var(--ink); font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif; }
.deck-header { background:linear-gradient(135deg,#1e3a8a,#2563eb); color:#fff; padding:26px 32px; }
.deck-header h1 { margin:0 0 6px; font-size:22px; line-height:1.3; }
.deck-header .meta { margin:0; opacity:.92; font-size:13.5px; }
.deck-header a { color:#dbeafe; }
.wrap { max-width:1100px; margin:0 auto; padding:20px 18px 64px; }
.card { background:#fff; border:1px solid var(--line); border-radius:12px; padding:20px 22px; margin-top:18px; box-shadow:0 1px 2px rgba(15,23,42,.05); }
.card h2 { margin:0 0 14px; font-size:17px; }
.hint { margin:-6px 0 12px; color:var(--muted); font-size:13px; }
.stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(140px,1fr)); gap:10px; }
.stat { background:var(--bg); border:1px solid var(--line); border-radius:10px; padding:11px 13px; }
.stat .label { font-size:11.5px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
.stat .value { font-size:21px; font-weight:650; margin-top:3px; font-variant-numeric:tabular-nums; }
.funnel-row { display:grid; grid-template-columns:170px minmax(120px,1fr) 150px; gap:12px; align-items:center; padding:6px 8px; border-radius:8px; cursor:pointer; }
.funnel-row:hover, .funnel-row.active { background:#eff6ff; }
.funnel-label { font-size:13.5px; font-weight:600; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
.funnel-track { display:flex; height:20px; background:#f1f5f9; border-radius:6px; overflow:hidden; min-width:60px; }
.seg { height:100%; }
.seg.pass { background:var(--green); }
.seg.fail { background:var(--red); }
.funnel-counts { color:var(--muted); font-size:13px; text-align:right; font-variant-numeric:tabular-nums; }
table.grid { width:100%; border-collapse:collapse; font-size:14px; }
table.grid th, table.grid td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); }
table.grid th { color:var(--muted); font-size:11.5px; text-transform:uppercase; letter-spacing:.03em; font-weight:600; }
table.grid td.num, table.grid th.num { text-align:right; font-variant-numeric:tabular-nums; }
table.grid tr.total td { font-weight:700; background:var(--bg); }
.chip { border:1px solid var(--line); background:#fff; border-radius:999px; padding:1px 9px; font-size:12px; cursor:pointer; margin:1px 3px 1px 0; font-family:inherit; }
.chip:hover { border-color:var(--blue); color:var(--blue); }
.filter-note { color:var(--blue); font-size:13px; min-height:18px; margin-bottom:6px; }
.controls { display:flex; gap:8px; align-items:center; flex-wrap:wrap; margin-bottom:12px; }
.controls input[type=search] { padding:7px 10px; border:1px solid var(--line); border-radius:8px; min-width:250px; font:inherit; }
button.control { padding:7px 12px; border:1px solid var(--line); background:#fff; border-radius:8px; cursor:pointer; font:inherit; }
button.control:hover { border-color:var(--blue); color:var(--blue); }
details.trace-card { border:1px solid var(--line); border-radius:10px; margin-top:8px; background:#fff; }
details.trace-card summary { cursor:pointer; padding:10px 14px; display:flex; gap:8px; align-items:center; flex-wrap:wrap; list-style:none; }
details.trace-card summary::-webkit-details-marker { display:none; }
details.trace-card summary::before { content:"\\25B8"; color:var(--muted); }
details.trace-card[open] summary::before { content:"\\25BE"; }
.trace-case { font-weight:650; }
.badge { border-radius:999px; padding:1px 10px; font-size:12px; font-weight:600; }
.badge.stage { background:#e0e7ff; color:#3730a3; }
.badge.fail { background:#fee2e2; color:#991b1b; }
.badge.score { background:#fef3c7; color:#92400e; }
.badge.trial { background:#f1f5f9; color:#475569; }
.trace-body { padding:2px 14px 14px 30px; border-top:1px dashed var(--line); color:#334155; font-size:13.5px; }
.trace-body .meta { color:var(--muted); margin:10px 0 6px; }
.trace-body ul.errors { margin:8px 0; padding-left:20px; color:#991b1b; }
.trace-body code { background:var(--bg); border:1px solid var(--line); border-radius:4px; padding:0 4px; font-size:12.5px; }
.trace-body a { color:var(--blue); }
svg.chart { width:100%; height:auto; display:block; }
.axis { font-size:11px; fill:#64748b; }
.empty { color:var(--muted); font-style:italic; }
@media (max-width:760px) { .funnel-row { grid-template-columns:110px 1fr 90px; } }
"""

_DECK_JS = """
(function () {
  const stageRows = Array.from(document.querySelectorAll('.funnel-row[data-stage]'));
  const queueRows = Array.from(document.querySelectorAll('tr.queue-row[data-stage]'));
  const traceCards = Array.from(document.querySelectorAll('details.trace-card'));
  const search = document.getElementById('trace-search');
  const filterNote = document.getElementById('filter-note');
  const empty = document.getElementById('trace-empty');
  let activeStage = null;

  function refresh() {
    const query = search ? search.value.trim().toLowerCase() : '';
    let visible = 0;
    traceCards.forEach(function (card) {
      const stageOk = !activeStage || card.dataset.stage === activeStage;
      const textOk = !query || card.textContent.toLowerCase().indexOf(query) !== -1;
      card.hidden = !(stageOk && textOk);
      if (!card.hidden) { visible += 1; }
    });
    queueRows.forEach(function (row) {
      row.hidden = !!(activeStage && row.dataset.stage !== activeStage);
    });
    stageRows.forEach(function (row) {
      row.classList.toggle('active', row.dataset.stage === activeStage);
    });
    if (filterNote) {
      if (activeStage) {
        filterNote.textContent = 'Stage filter: ' + activeStage + ' (click the stage again to clear)';
      } else if (query) {
        filterNote.textContent = 'Trace search: "' + query + '"';
      } else {
        filterNote.textContent = '';
      }
    }
    if (empty) { empty.hidden = visible !== 0; }
  }

  stageRows.forEach(function (row) {
    row.addEventListener('click', function () {
      activeStage = activeStage === row.dataset.stage ? null : row.dataset.stage;
      refresh();
    });
  });
  Array.from(document.querySelectorAll('.chip[data-case]')).forEach(function (chip) {
    chip.addEventListener('click', function () {
      if (search) { search.value = chip.dataset.case; }
      activeStage = null;
      refresh();
    });
  });
  if (search) { search.addEventListener('input', refresh); }
  const expand = document.getElementById('trace-expand');
  const collapse = document.getElementById('trace-collapse');
  if (expand) { expand.addEventListener('click', function () { traceCards.forEach(function (c) { c.open = true; }); }); }
  if (collapse) { collapse.addEventListener('click', function () { traceCards.forEach(function (c) { c.open = false; }); }); }
  refresh();
})();
"""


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
                        "trial_index": int(result.get("trial_index", 1)),
                        "trace_id": trace_id,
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

        results_link: Optional[str] = None
        try:
            results_link = target_results.resolve().relative_to(output_dir.resolve()).as_posix()
        except ValueError:
            results_link = None
        html_path = output_dir / "eval_deck.html"
        with html_path.open("w", encoding="utf-8") as handle:
            handle.write(
                self._generate_deck_html(
                    deck,
                    results_name=results_link,
                    markdown_name=deck_path.name,
                )
            )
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

    def _generate_deck_html(
        self,
        deck: Dict[str, Any],
        *,
        results_name: Optional[str] = None,
        markdown_name: Optional[str] = None,
    ) -> str:
        """Render a clean, self-contained, interactive HTML Decision Deck."""
        s = deck.get("summary") or {}
        target_k = int(s.get("k", 1) or 1)
        headline = _html_escape(deck.get("headline", "Evaluation Decision Deck"))
        suite_name = _html_escape(s.get("suite", "pdf_e2e"))
        mode_name = _html_escape(s.get("mode", "mock"))
        total_trials = int(s.get("total_trials", 0) or 0)
        passed_trials = int(s.get("passed_trials", 0) or 0)

        pass_k_report = {
            int(key): value
            for key, value in (self.metrics.get("pass_k") or {}).items()
            if isinstance(value, dict) and str(key).isdigit()
        }
        pass_pow_k_report = {
            int(key): value
            for key, value in (self.metrics.get("pass_pow_k") or {}).items()
            if isinstance(value, dict) and str(key).isdigit()
        }
        if not pass_k_report:
            pass_k_report = {target_k: {"score": float(s.get("pass_k", 0.0) or 0.0)}}
            pass_pow_k_report = {target_k: {"score": float(s.get("pass_pow_k", 0.0) or 0.0)}}
        chart_svg = _render_pass_k_svg(pass_k_report, pass_pow_k_report)

        links = []
        if markdown_name:
            links.append(f'<a href="{_html_escape(markdown_name)}">Markdown deck</a>')
        if results_name:
            links.append(f'<a href="{_html_escape(results_name)}">Results JSON</a>')
        links_suffix = f" &middot; {' &middot; '.join(links)}" if links else ""

        stat_cards = (
            ("Cases", f"{int(s.get('total_cases', 0) or 0)}"),
            ("Trials", f"{total_trials}"),
            ("Passed trials", f"{passed_trials}/{total_trials}"),
            (f"Pass@{target_k}", f"{float(s.get('pass_k', 0.0) or 0.0):.2%}"),
            (f"Pass^{target_k}", f"{float(s.get('pass_pow_k', 0.0) or 0.0):.2%}"),
            ("Avg score", f"{float(s.get('average_score', 0.0) or 0.0):.2f}/5.00"),
            ("AI spend", f"INR {_html_escape(s.get('cost_inr', '0'))}"),
        )
        stats_html = "".join(
            f'<div class="stat"><div class="label">{_html_escape(label)}</div><div class="value">{value}</div></div>'
            for label, value in stat_cards
        )

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{headline}</title>
<style>{_DECK_CSS}</style>
</head>
<body>
<header class="deck-header">
<h1>{headline}</h1>
<p class="meta">Suite <strong>{suite_name}</strong> &middot; Mode <strong>{mode_name}</strong> &middot; k=<strong>{target_k}</strong>{links_suffix}</p>
</header>
<main class="wrap">
<section class="card" id="headline"><h2>1. Headline</h2><div class="stats">{stats_html}</div></section>
<section class="card" id="funnel"><h2>2. Stage Funnel</h2><p class="hint">Click a stage to filter the fix queue and trace summaries below.</p>{self._deck_funnel_rows(deck)}</section>
<section class="card" id="fix-queue"><h2>3. Ranked Fix Queue</h2><div id="filter-note" class="filter-note"></div>{self._deck_queue_rows(deck)}</section>
<section class="card" id="economics"><h2>4. AI vs. Deterministic Cost</h2>{self._deck_economics(deck)}</section>
<section class="card" id="chart"><h2>5. pass@k vs. pass^k</h2>{chart_svg}</section>
<section class="card" id="traces"><h2>6. Trace Summaries</h2>
<div class="controls"><input id="trace-search" type="search" placeholder="Filter traces by case, stage, or failure" aria-label="Filter traces"><button type="button" class="control" id="trace-expand">Expand all</button><button type="button" class="control" id="trace-collapse">Collapse all</button></div>
{self._deck_trace_cards(deck)}
</section>
</main>
<script>{_DECK_JS}</script>
</body>
</html>
"""

    def _deck_funnel_rows(self, deck: Dict[str, Any]) -> str:
        """Render the Stage Funnel as clickable pass/fail bars."""
        funnel = deck.get("stage_funnel") or {}
        rows: Dict[str, Dict[str, int]] = {}
        for key, count in funnel.items():
            stage, _, status = str(key).rpartition("_")
            if not stage or status not in ("passed", "failed"):
                stage, status = str(key), "passed"
            bucket = rows.setdefault(stage, {"passed": 0, "failed": 0})
            bucket[status] += int(count)
        if not rows:
            return '<p class="empty">No trials executed.</p>'
        max_total = max(sum(bucket.values()) for bucket in rows.values()) or 1
        parts: List[str] = []
        for stage, counts in sorted(rows.items(), key=lambda item: (_stage_rank(item[0]), item[0])):
            total = counts["passed"] + counts["failed"]
            width = max(4.0, 100.0 * total / max_total)
            pass_pct = 100.0 * counts["passed"] / total if total else 0.0
            segments = []
            if counts["passed"]:
                segments.append(
                    f'<span class="seg pass" style="width:{pass_pct:.1f}%" '
                    f'title="{counts["passed"]} passed"></span>'
                )
            if counts["failed"]:
                segments.append(
                    f'<span class="seg fail" style="width:{100.0 - pass_pct:.1f}%" '
                    f'title="{counts["failed"]} failed"></span>'
                )
            parts.append(
                f'<div class="funnel-row" data-stage="{_html_escape(stage)}" role="button" tabindex="0">'
                f'<div class="funnel-label" title="{_html_escape(stage)}">{_html_escape(stage)}</div>'
                f'<div class="funnel-track" style="width:{width:.1f}%">{"".join(segments)}</div>'
                f'<div class="funnel-counts">{counts["passed"]} passed / {counts["failed"]} failed</div>'
                f"</div>"
            )
        return "".join(parts)

    def _deck_queue_rows(self, deck: Dict[str, Any]) -> str:
        """Render the Ranked Fix Queue as a filterable table."""
        queue = deck.get("fix_queue") or []
        if not queue:
            return '<p class="empty">No failures recorded.</p>'
        rows: List[str] = []
        for idx, item in enumerate(queue, 1):
            chips = "".join(
                f'<button type="button" class="chip" data-case="{_html_escape(sample)}">{_html_escape(sample)}</button>'
                for sample in (item.get("samples") or [])
            )
            rows.append(
                f'<tr class="queue-row" data-stage="{_html_escape(item.get("stage", "unknown"))}">'
                f"<td>{idx}</td>"
                f'<td>{_html_escape(item.get("stage", "unknown"))}</td>'
                f'<td>{_html_escape(item.get("failure_type", "unknown"))}</td>'
                f'<td class="num">{int(item.get("count", 0) or 0)}</td>'
                f'<td class="num">{float(item.get("impact", 0.0) or 0.0):.1f} pts</td>'
                f"<td>{chips}</td>"
                f"</tr>"
            )
        return (
            '<table class="grid"><thead><tr><th>#</th><th>Stage</th><th>Failure type</th>'
            '<th class="num">Instances</th><th class="num">Impact</th><th>Samples</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>'
        )

    def _deck_economics(self, deck: Dict[str, Any]) -> str:
        """Render the AI vs. Deterministic Split & Cost table."""
        split = deck.get("ai_deterministic_split") or {}
        stages = split.get("stages") or []
        if not stages:
            return '<p class="empty">No stage economics recorded.</p>'
        rows: List[str] = []
        for row in stages:
            rows.append(
                f"<tr><td>{_html_escape(row.get('label', row.get('stage', '')))}</td>"
                f'<td class="num">{int(row.get("deterministic", 0) or 0)}</td>'
                f'<td class="num">{int(row.get("ai", 0) or 0)}</td>'
                f'<td class="num">{int(row.get("ai_calls", 0) or 0)}</td>'
                f'<td class="num">INR {_html_escape(row.get("cost_inr", "0"))}</td></tr>'
            )
        rows.append(
            "<tr class=\"total\"><td>Total</td>"
            f'<td class="num">{int(split.get("total_deterministic", 0) or 0)}</td>'
            f'<td class="num">{int(split.get("total_ai", 0) or 0)}</td>'
            f'<td class="num">{int(split.get("total_ai_calls", 0) or 0)}</td>'
            f'<td class="num">INR {_html_escape(split.get("total_cost_inr", "0"))}</td></tr>'
        )
        summary_line = (
            f'<p>Ingest split: <strong>{int(split.get("ingest_deterministic_trials", 0) or 0)}</strong> deterministic '
            f'vs <strong>{int(split.get("ingest_ai_trials", 0) or 0)}</strong> AI-assisted '
            f'({int(split.get("ingest_total_trials", 0) or 0)} ingest trials)</p>'
        )
        return summary_line + (
            '<table class="grid"><thead><tr><th>Stage</th><th class="num">Deterministic</th>'
            '<th class="num">AI</th><th class="num">AI calls</th><th class="num">Cost</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>'
        )

    def _load_trace_summary(self, raw_path: Any) -> Tuple[Optional[Path], Dict[str, Any]]:
        """Best-effort load of a trace_summary.json referenced by the deck."""
        if not raw_path:
            return None, {}
        path = Path(str(raw_path))
        summary_path = path / "trace_summary.json" if path.is_dir() else path
        if not summary_path.is_file():
            return None, {}
        try:
            payload = json.loads(summary_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return summary_path, {}
        return summary_path, payload if isinstance(payload, dict) else {}

    def _trace_relative_link(self, path: Path, name: str) -> str:
        """Build an anchor relative to the reports/ directory when possible."""
        try:
            relative = path.resolve().relative_to(Path("reports").resolve())
        except ValueError:
            relative = path
        return f'<a href="{_html_escape(relative.as_posix())}">{_html_escape(name)}</a>'

    def _deck_trace_cards(self, deck: Dict[str, Any]) -> str:
        """Render clickable, expandable trace summary cards."""
        traces = deck.get("traces") or []
        cards: List[str] = []
        for trace in traces:
            raw_path = trace.get("path")
            summary_path, summary = self._load_trace_summary(raw_path)
            trace_dir = summary_path.parent if summary_path is not None else (Path(str(raw_path)) if raw_path else None)
            trace_id = str(trace.get("trace_id") or (trace_dir.name if trace_dir else ""))
            case_id = str(trace.get("id", "unknown"))
            stage = str(trace.get("stage", "unknown"))
            failure = str(trace.get("failure_type") or "unknown")
            score = float(trace.get("score", 0.0) or 0.0)

            header = (
                f'<span class="trace-case">{_html_escape(case_id)}</span>'
                f'<span class="badge stage">{_html_escape(stage)}</span>'
                f'<span class="badge fail">{_html_escape(failure)}</span>'
                f'<span class="badge score">{score:.1f}/5.0</span>'
            )
            trial_index = trace.get("trial_index")
            if trial_index is not None:
                header += f'<span class="badge trial">t{int(trial_index)}</span>'

            body_parts: List[str] = []
            if trace_id:
                body_parts.append(f'<p class="meta">Trace ID: <code>{_html_escape(trace_id)}</code></p>')
            if summary:
                timestamp = summary.get("timestamp")
                if timestamp:
                    body_parts.append(f'<p class="meta">Captured {_html_escape(timestamp)}</p>')
                errors = summary.get("errors") or []
                if errors:
                    items = "".join(f"<li>{_html_escape(err)}</li>" for err in errors)
                    body_parts.append(f'<ul class="errors">{items}</ul>')
                steps = summary.get("steps") or []
                if steps:
                    body_parts.append(
                        "<p>Steps reached: " + ", ".join(f"<code>{_html_escape(step)}</code>" for step in steps) + "</p>"
                    )
            links: List[str] = []
            if trace_dir is not None and trace_dir.is_dir():
                for artifact in sorted(path for path in trace_dir.glob("*.json")):
                    links.append(self._trace_relative_link(artifact, artifact.name))
            if links:
                body_parts.append('<p class="links">' + " &middot; ".join(links) + "</p>")
            if not body_parts:
                body_parts.append('<p class="empty">Trace artifacts were pruned before the deck was rendered.</p>')

            cards.append(
                f'<details class="trace-card" data-stage="{_html_escape(stage)}" data-case="{_html_escape(case_id)}">'
                f"<summary>{header}</summary>"
                f'<div class="trace-body">{"".join(body_parts)}</div>'
                f"</details>"
            )
        if not cards:
            return '<p class="empty">No failure traces recorded.</p>'
        return "".join(cards) + '<p class="empty" id="trace-empty" hidden>No traces match the current filter.</p>'
