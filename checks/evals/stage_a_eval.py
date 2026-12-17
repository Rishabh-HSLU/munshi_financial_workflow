"""Immutable Stage A page-triage sensor: grade ``triage_pdf()`` against verified ground truth.

Default mode grades the current deterministic Stage A (``src.ingest.stage_a_triage.triage_pdf``,
INR 0, no AI/network) against ``stage_a_ground_truth.json`` next to this file:

* exact match of ``primary_segment.page_numbers`` (expected primary = FIRST TB
  segment in the manifest, see the manifest ``description``),
* TB page recall over ALL expected TB pages (union of every segment) using the
  union of every predicted segment,
* NON_TB leakage: verified non-TB pages (or blank pages) appearing in ANY
  predicted TB segment,
* ``starts_with_brought_forward`` accuracy on the primary segment.

Exit 0 only when exact-primary rate, TB recall and B/F accuracy are all 100%
and leakage is zero; exit 1 when any grade is below 100%; exit 2 for
manifest/usage errors. Progress goes to stderr; the table goes to stdout.

``--smoke-decision`` makes exactly ONE live call to the Gemini Decisions API
(``POST https://generativelanguage.googleapis.com/v1beta/decisions``) with the
exact model id ``gemini-decision-2`` and a native inline-PDF document block,
then verifies the calibrated label-score response schema (choice ->
``choice``/``probabilities``/``confidence``; noul -> ``noul``/``confidence``).
``gemini-decision-2`` is a Decisions-API model: it is NOT served by
``generateContent`` and generates zero output tokens. The key comes from
``GEMINI_API_KEY`` (process env, else project ``.env``), falling back to
``GOOGLE_API_KEY`` and then to the Gemini ``AI_API_KEY_F3`` entry in ``.env``;
only the source NAME is ever printed, never the value. This mode is never run
by ``./init.sh`` (which stays 100% offline under ``AI_PROVIDER=mock``).
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pymupdf  # noqa: E402

from src.ingest.stage_a_triage import triage_pdf  # noqa: E402

DEFAULT_MANIFEST = Path(__file__).resolve().with_name("stage_a_ground_truth.json")
SMOKE_MODEL = "gemini-decision-2"
SMOKE_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
SMOKE_DEFAULT_FILE = "datasets/holdout_english/en_holdout_03_icai_dhanbad_fy22_23.pdf"
PAGE_ROLE_CRITERIA = {
    "TB_START": "First page of a Trial Balance statement: it shows a Trial Balance title/header and begins that statement's ledger rows (not merely a later continuation page).",
    "TB_CONTINUATION": "A later page of a multi-page Trial Balance, continuing the same statement (continuation headers and/or Brought Forward / Carried Over rows).",
    "NON_TB_STATEMENT": "A non-Trial-Balance financial statement page: Balance Sheet, Profit & Loss / Income & Expenditure, Receipts & Payments, Cash Flow, schedules, group summaries, notes to accounts, or an auditor's report.",
    "COVER_OR_NOTES": "Cover letter, index, shareholder/party list, or other front/back matter that is not itself a financial statement page.",
    "BLANK": "A completely blank page with no printed content.",
}
REQUIRED_CASE_KEYS = {
    "id",
    "file",
    "categories",
    "modality",
    "total_pages",
    "expected_segments",
    "expected_primary_pages",
    "expected_all_tb_pages",
    "expected_starts_with_brought_forward",
    "expected_non_tb_pages",
    "expected_blank_pages",
    "verification",
}


def _fmt_pages(pages: Any) -> str:
    """Render page numbers compactly: [1,2,3,5] -> '1-3,5'; [] -> '-'."""
    nums = [int(p) for p in pages]
    if not nums:
        return "-"
    parts: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
            continue
        parts.append(f"{start}-{prev}" if prev > start else str(start))
        start = prev = n
    parts.append(f"{start}-{prev}" if prev > start else str(start))
    return ",".join(parts)


def load_manifest(manifest_path: Path) -> list[dict[str, Any]]:
    """Load and integrity-check the ground-truth manifest (partition of every page)."""
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"cannot read manifest {manifest_path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("cases"), list) or not data["cases"]:
        raise ValueError("manifest must be an object with version=1 and a non-empty cases list")
    seen_ids: set[str] = set()
    seen_files: set[str] = set()
    for case in data["cases"]:
        if not isinstance(case, dict):
            raise ValueError("manifest case is not an object")
        case_id = str(case.get("id") or "<missing id>")
        missing = REQUIRED_CASE_KEYS - case.keys()
        if missing:
            raise ValueError(f"case {case_id}: missing keys {sorted(missing)}")
        if case_id in seen_ids:
            raise ValueError(f"duplicate case id: {case_id}")
        seen_ids.add(case_id)
        rel_file = Path(str(case["file"]))
        if rel_file.is_absolute() or "holdout_english_v2" in rel_file.parts:
            raise ValueError(f"case {case_id}: file must be repo-relative and outside holdout_english_v2/: {rel_file}")
        full_file = ROOT / rel_file
        if not full_file.is_file():
            raise ValueError(f"case {case_id}: file not found: {rel_file}")
        if str(rel_file) in seen_files:
            raise ValueError(f"duplicate file in manifest: {rel_file}")
        seen_files.add(str(rel_file))
        total = case["total_pages"]
        if not isinstance(total, int) or total < 1:
            raise ValueError(f"case {case_id}: total_pages must be a positive int")
        with pymupdf.open(full_file) as doc:
            if len(doc) != total:
                raise ValueError(f"case {case_id}: total_pages={total} but PDF has {len(doc)} pages")
        segments = case["expected_segments"]
        if not isinstance(segments, list) or any(not isinstance(s, list) or not s for s in segments):
            raise ValueError(f"case {case_id}: expected_segments must be a list of non-empty page lists")
        flat_tb: list[int] = []
        for seg in segments:
            if seg != list(range(seg[0], seg[-1] + 1)):
                raise ValueError(f"case {case_id}: segment {seg} is not one contiguous run")
            flat_tb.extend(seg)
        if sorted(flat_tb) != flat_tb or len(set(flat_tb)) != len(flat_tb):
            raise ValueError(f"case {case_id}: segments overlap or are out of order")
        expected_primary = segments[0] if segments else []
        if list(case["expected_primary_pages"]) != list(expected_primary):
            raise ValueError(f"case {case_id}: expected_primary_pages must equal the first segment (manifest rule)")
        if list(case["expected_all_tb_pages"]) != sorted(flat_tb):
            raise ValueError(f"case {case_id}: expected_all_tb_pages must be the sorted union of segments")
        non_tb = list(case["expected_non_tb_pages"])
        blank = list(case["expected_blank_pages"])
        partition = sorted(flat_tb + non_tb + blank)
        if partition != list(range(1, total + 1)):
            raise ValueError(f"case {case_id}: TB/non-TB/blank pages must partition 1..{total} exactly once")
        if not isinstance(case["expected_starts_with_brought_forward"], bool):
            raise ValueError(f"case {case_id}: expected_starts_with_brought_forward must be bool")
    return data["cases"]


def select_cases(cases: list[dict[str, Any]], wanted: list[str], limit: int | None) -> list[dict[str, Any]]:
    if wanted:
        by_id = {str(c["id"]): c for c in cases}
        unknown = [w for w in wanted if w not in by_id]
        if unknown:
            sample = ", ".join(str(c["id"]) for c in cases[:6])
            raise ValueError(f"unknown --case id(s): {unknown} (available e.g.: {sample}, ...)")
        cases = [by_id[w] for w in wanted]
    if limit is not None:
        cases = cases[:limit]
    return cases


def grade_case(case: dict[str, Any], max_workers: int | None) -> dict[str, Any]:
    started = time.monotonic()
    row: dict[str, Any] = {
        "id": case["id"],
        "file": case["file"],
        "categories": case["categories"],
        "expected_primary_pages": list(case["expected_primary_pages"]),
        "expected_starts_with_brought_forward": bool(case["expected_starts_with_brought_forward"]),
        "error": None,
    }
    try:
        doc = triage_pdf(ROOT / str(case["file"]), max_workers=max_workers)
    except Exception as exc:  # keep grading other cases; the sensor still fails below
        row.update({
            "predicted_primary_pages": [],
            "predicted_segments": [],
            "exact_primary": False,
            "primary_recall": 0.0,
            "tb_recall_all": 0.0,
            "predicted_starts_with_brought_forward": False,
            "bf_correct": False,
            "leakage_pages": sorted(case["expected_non_tb_pages"]),
            "blank_leakage_pages": list(case["expected_blank_pages"]),
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed_s": round(time.monotonic() - started, 2),
        })
        return row
    primary = doc.primary_segment
    pred_primary = list(primary.page_numbers) if primary is not None else []
    pred_segments = [list(seg.page_numbers) for seg in doc.segments]
    pred_all = sorted({p for seg in pred_segments for p in seg})
    exp_primary = list(case["expected_primary_pages"])
    exp_all = list(case["expected_all_tb_pages"])
    pred_bf = bool(primary.starts_with_brought_forward) if primary is not None else False
    row.update({
        "predicted_primary_pages": pred_primary,
        "predicted_segments": pred_segments,
        "exact_primary": pred_primary == exp_primary,
        "primary_recall": (len(set(pred_primary) & set(exp_primary)) / len(exp_primary)) if exp_primary else (1.0 if not pred_primary else 0.0),
        "tb_recall_all": (len(set(pred_all) & set(exp_all)) / len(exp_all)) if exp_all else (1.0 if not pred_all else 0.0),
        "predicted_starts_with_brought_forward": pred_bf,
        "bf_correct": pred_bf == bool(case["expected_starts_with_brought_forward"]),
        "leakage_pages": sorted(set(pred_all) & set(case["expected_non_tb_pages"])),
        "blank_leakage_pages": sorted(set(pred_all) & set(case["expected_blank_pages"])),
        "elapsed_s": round(time.monotonic() - started, 2),
    })
    return row


def run_eval(args: argparse.Namespace) -> int:
    try:
        cases = load_manifest(args.manifest)
        wanted: list[str] = []
        for item in args.case:
            wanted.extend(part.strip() for part in str(item).split(",") if part.strip())
        cases = select_cases(cases, wanted, args.limit)
    except ValueError as exc:
        print(f"MANIFEST ERROR: {exc}", file=sys.stderr)
        return 2
    if not cases:
        print("MANIFEST ERROR: no cases selected", file=sys.stderr)
        return 2

    rows: list[dict[str, Any]] = []
    for idx, case in enumerate(cases, 1):
        print(f"[{idx}/{len(cases)}] triage {case['id']} ...", file=sys.stderr, flush=True)
        rows.append(grade_case(case, args.max_workers))

    print(f"{'CASE':<30} {'EXP_PRIMARY':<22} {'PRED_PRIMARY':<22} {'EXACT':<6} {'RECALL':<7} {'BF_EXP/PRED':<12} LEAK_PAGES")
    for row in rows:
        bf_cell = f"{'T' if row['expected_starts_with_brought_forward'] else 'F'}/{'T' if row['predicted_starts_with_brought_forward'] else 'F'}"
        leak = _fmt_pages(row["leakage_pages"] + row["blank_leakage_pages"])
        print(
            f"{str(row['id']):<30} {_fmt_pages(row['expected_primary_pages']):<22} "
            f"{_fmt_pages(row['predicted_primary_pages']):<22} {'yes' if row['exact_primary'] else 'NO':<6} "
            f"{row['tb_recall_all']:.3f}  {bf_cell:<12} {leak}"
        )
    for row in rows:
        if not row["exact_primary"] or row["error"] or row["leakage_pages"] or row["blank_leakage_pages"] or not row["bf_correct"]:
            detail = f"pred_segments={[_fmt_pages(s) for s in row['predicted_segments']]}"
            if row["error"]:
                detail += f" error={row['error']}"
            print(f"  FAIL-DETAIL {row['id']}: {detail}", file=sys.stderr)

    n = len(rows)
    exact_n = sum(1 for r in rows if r["exact_primary"])
    bf_n = sum(1 for r in rows if r["bf_correct"])
    tb_tp = 0
    tb_den = 0
    primary_tp = 0
    primary_den = 0
    for case, row in zip(cases, rows, strict=True):
        tb_den += len(case["expected_all_tb_pages"])
        tb_tp += len(set(p for s in row["predicted_segments"] for p in s) & set(case["expected_all_tb_pages"]))
        primary_den += len(case["expected_primary_pages"])
        primary_tp += len(set(row["predicted_primary_pages"]) & set(case["expected_primary_pages"]))
    tb_recall = (tb_tp / tb_den) if tb_den else 1.0
    primary_recall = (primary_tp / primary_den) if primary_den else 1.0
    leak_total = sum(len(r["leakage_pages"]) for r in rows)
    blank_leak_total = sum(len(r["blank_leakage_pages"]) for r in rows)
    errors = sum(1 for r in rows if r["error"])
    elapsed = [r["elapsed_s"] for r in rows]
    print(
        f"SUMMARY cases={n} exact_primary={exact_n}/{n} ({exact_n / n:.1%}) "
        f"primary_recall={primary_tp}/{primary_den} ({primary_recall:.1%}) "
        f"tb_recall_all_segments={tb_tp}/{tb_den} ({tb_recall:.1%}) "
        f"non_tb_leakage_pages={leak_total} blank_leakage_pages={blank_leak_total} "
        f"bf_accuracy={bf_n}/{n} ({bf_n / n:.1%}) errors={errors} "
        f"elapsed_s={sum(elapsed):.1f} (max case {max(elapsed):.1f})"
    )
    passed = (
        exact_n == n and tb_recall == 1.0 and primary_recall == 1.0
        and leak_total == 0 and blank_leak_total == 0 and bf_n == n and errors == 0
    )
    print(f"RESULT: {'PASS' if passed else 'FAIL'} (exit {'0' if passed else '1'})")
    if args.json_out:
        payload = {
            "manifest": str(args.manifest),
            "summary": {
                "cases": n,
                "exact_primary": exact_n,
                "primary_recall": primary_recall,
                "tb_recall": tb_recall,
                "leakage_pages": leak_total,
                "blank_leakage_pages": blank_leak_total,
                "bf_correct": bf_n,
                "errors": errors,
                "passed": passed,
            },
            "cases": rows,
        }
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(f"JSON written to {out_path}", file=sys.stderr)
    return 0 if passed else 1


def _parse_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _resolve_gemini_key() -> tuple[str | None, str]:
    dotenv = _parse_dotenv(ROOT / ".env")
    if os.environ.get("GEMINI_API_KEY"):
        return os.environ["GEMINI_API_KEY"], "env:GEMINI_API_KEY"
    if os.environ.get("GOOGLE_API_KEY"):
        return os.environ["GOOGLE_API_KEY"], "env:GOOGLE_API_KEY"
    if dotenv.get("GEMINI_API_KEY"):
        return dotenv["GEMINI_API_KEY"], ".env:GEMINI_API_KEY"
    if dotenv.get("GOOGLE_API_KEY"):
        return dotenv["GOOGLE_API_KEY"], ".env:GOOGLE_API_KEY"
    f3_url = dotenv.get("AI_BASE_URL_F3") or os.environ.get("AI_BASE_URL_F3") or ""
    f3_key = dotenv.get("AI_API_KEY_F3") or os.environ.get("AI_API_KEY_F3") or ""
    if f3_key and "generativelanguage.googleapis.com" in f3_url:
        return f3_key, ".env:AI_API_KEY_F3"
    return None, "none (checked env/.env GEMINI_API_KEY, GOOGLE_API_KEY, .env AI_API_KEY_F3)"


def _expected_role_for_page(case: dict[str, Any], page_number: int) -> str:
    if page_number in case["expected_blank_pages"]:
        return "BLANK"
    segments = case["expected_segments"]
    if segments and page_number == segments[0][0]:
        return "TB_START"
    if page_number in case["expected_all_tb_pages"]:
        return "TB_CONTINUATION"
    if page_number in case["expected_non_tb_pages"]:
        return "NON_TB_STATEMENT"
    return "UNKNOWN"


def run_smoke_decision(args: argparse.Namespace) -> int:
    print("SMOKE-DECISION (exactly 1 live Decisions API call; no retries)")
    print(f"model={SMOKE_MODEL}")
    print(f"endpoint=POST {SMOKE_ENDPOINT} (Decisions API; generateContent does not serve this model)")
    rel_file = Path(args.smoke_file)
    pdf_path = rel_file if rel_file.is_absolute() else ROOT / rel_file
    if not pdf_path.is_file():
        print(f"SMOKE-DECISION RESULT: FAIL (input file not found: {rel_file})")
        return 2
    pdf_bytes = pdf_path.read_bytes()
    if not pdf_bytes.startswith(b"%PDF"):
        print(f"SMOKE-DECISION RESULT: FAIL (input is not a PDF: {rel_file})")
        return 2
    with pymupdf.open(pdf_path) as doc:
        page_count = len(doc)
    pdf_b64 = base64.b64encode(pdf_bytes).decode("ascii")
    payload_ok = base64.b64decode(pdf_b64) == pdf_bytes
    print(
        f"input_file={rel_file} pages={page_count} bytes={len(pdf_bytes)} "
        f"mime_type=application/pdf inline_data_b64_chars={len(pdf_b64)} b64_roundtrip_ok={payload_ok}"
    )
    if not payload_ok:
        print("SMOKE-DECISION RESULT: FAIL (inline PDF payload does not round-trip)")
        return 2

    questions: dict[str, Any] = {}
    for page_number in range(1, page_count + 1):
        questions[f"page_{page_number}_role"] = {
            "type": "choice",
            "instructions": (
                f"Consider page {page_number} of the PDF document provided as input "
                f"(pages are counted from 1 in document order). Which role best describes page {page_number}?"
            ),
            "criteria": dict(PAGE_ROLE_CRITERIA),
        }
        questions[f"page_{page_number}_starts_with_brought_forward"] = {
            "type": "noul",
            "instructions": (
                f"On page {page_number} of the PDF document provided as input, "
                "does the first ledger/table row read 'Brought Forward' (or 'B/F')?"
            ),
        }
    print(f"questions={','.join(questions)}")
    key, key_source = _resolve_gemini_key()
    print(f"key_source={key_source} (value never printed)")
    if not key:
        print("SMOKE-DECISION RESULT: FAIL (no Gemini API key available; 0 calls made)")
        return 2

    body = json.dumps({
        "model": SMOKE_MODEL,
        "input": [{"type": "document", "data": pdf_b64, "mime_type": "application/pdf"}],
        "questions": questions,
    }).encode("utf-8")
    request = urllib.request.Request(
        SMOKE_ENDPOINT,
        data=body,
        headers={"Content-Type": "application/json", "X-Goog-Api-Key": key},
        method="POST",
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=args.smoke_timeout) as response:  # the single live call
            status = response.status
            raw = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        elapsed = time.monotonic() - started
        print(f"http_status={exc.code} elapsed_s={elapsed:.2f} live_calls=1")
        print(f"error_body={raw[:600]}")
        print("SMOKE-DECISION RESULT: FAIL (non-200 response; see body above)")
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        elapsed = time.monotonic() - started
        print(f"elapsed_s={elapsed:.2f} live_calls=1 transport_error={type(exc).__name__}: {exc}")
        print("SMOKE-DECISION RESULT: FAIL (transport error)")
        return 1
    elapsed = time.monotonic() - started
    print(f"http_status={status} elapsed_s={elapsed:.2f} live_calls=1")
    try:
        payload = json.loads(raw)
    except ValueError:
        print(f"response_not_json={raw[:600]}")
        print("SMOKE-DECISION RESULT: FAIL (response is not JSON)")
        return 1
    print(f"response={json.dumps(payload, indent=2, sort_keys=True)}")

    checks: list[tuple[str, bool, str]] = []
    answers = payload.get("answers") if isinstance(payload, dict) else None
    usage = payload.get("usage") if isinstance(payload, dict) else None
    checks.append(("answers_present", isinstance(answers, dict), f"type={type(answers).__name__}"))
    if isinstance(answers, dict):
        for qkey, question in questions.items():
            answer = answers.get(qkey)
            if not isinstance(answer, dict):
                checks.append((f"{qkey}_present", False, "missing"))
                continue
            if question["type"] == "choice":
                probs = answer.get("probabilities") or {}
                prob_sum = sum(probs.values()) if isinstance(probs, dict) else float("nan")
                checks.append((
                    f"{qkey}_choice_in_criteria",
                    answer.get("type") == "choice" and answer.get("choice") in PAGE_ROLE_CRITERIA,
                    f"choice={answer.get('choice')!r}",
                ))
                checks.append((
                    f"{qkey}_probabilities_cover_criteria",
                    isinstance(probs, dict) and set(probs) == set(PAGE_ROLE_CRITERIA) and abs(prob_sum - 1.0) <= 0.02,
                    f"probabilities_sum={prob_sum:.4f}" if prob_sum == prob_sum else "probabilities_sum=nan",
                ))
                conf = answer.get("confidence")
                checks.append((
                    f"{qkey}_confidence_is_max_probability",
                    isinstance(conf, (int, float)) and 0.0 <= conf <= 1.0 and bool(probs) and abs(float(conf) - max(probs.values())) <= 0.02,
                    f"confidence={conf}",
                ))
            else:
                noul = answer.get("noul")
                conf = answer.get("confidence")
                # gemini-decision-2 noul spans the full [0, 1] range; never assert [0.01, 0.99].
                checks.append((
                    f"{qkey}_noul_in_full_range",
                    answer.get("type") == "noul" and isinstance(noul, (int, float)) and 0.0 <= float(noul) <= 1.0,
                    f"noul={noul}",
                ))
                checks.append((
                    f"{qkey}_confidence_is_max_noul_complement",
                    isinstance(conf, (int, float)) and isinstance(noul, (int, float))
                    and abs(float(conf) - max(float(noul), 1.0 - float(noul))) <= 0.02,
                    f"confidence={conf}",
                ))
    out_tokens = usage.get("total_output_tokens") if isinstance(usage, dict) else None
    checks.append(("usage_output_tokens_zero", out_tokens == 0, f"total_output_tokens={out_tokens}"))
    in_tokens = usage.get("total_input_tokens") if isinstance(usage, dict) else None
    checks.append((
        "usage_input_tokens_positive",
        isinstance(in_tokens, (int, float)) and in_tokens > 0,
        f"total_input_tokens={in_tokens}",
    ))
    for name, ok, detail in checks:
        print(f"check {name}={'ok' if ok else 'FAIL'} ({detail})")
    failed = [name for name, ok, _ in checks if not ok]

    expected_note = "expected=unavailable (smoke file not in manifest)"
    try:
        smoke_cases = load_manifest(DEFAULT_MANIFEST)
    except ValueError:
        smoke_cases = []
    for case in smoke_cases:
        if str(case["file"]) == str(rel_file):
            roles = {p: _expected_role_for_page(case, p) for p in range(1, page_count + 1)}
            expected_note = f"expected_roles={roles}"
            if isinstance(answers, dict):
                matches = []
                for p in range(1, page_count + 1):
                    got = (answers.get(f"page_{p}_role") or {}).get("choice")
                    matches.append(f"p{p}:{'match' if got == roles[p] else 'MISMATCH'}")
                expected_note += " " + " ".join(matches)
            break
    print(expected_note)
    print("calibration_note=per-option probabilities/confidence schema verified above; calibration quality itself needs labeled traffic, not one call")
    if failed:
        print(f"SMOKE-DECISION RESULT: FAIL ({', '.join(failed)})")
        return 1
    print("SMOKE-DECISION RESULT: PASS (model id, native-PDF payload, and calibrated label-score schema verified)")
    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Immutable Stage A page-triage sensor (offline) with optional 1-call Decisions smoke test")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST, help="ground-truth manifest JSON")
    parser.add_argument("--case", action="append", default=[], help="only run case id(s); repeat or comma-separate")
    parser.add_argument("--limit", type=int, default=None, help="only run the first N cases")
    parser.add_argument("--max-workers", type=int, default=None, help="tesseract workers passed to triage_pdf")
    parser.add_argument("--json-out", default=None, help="optional path to write full JSON results")
    parser.add_argument("--smoke-decision", action="store_true", help="make exactly 1 live gemini-decision-2 Decisions API call and exit")
    parser.add_argument("--smoke-file", default=SMOKE_DEFAULT_FILE, help="PDF sent as the native inline document in --smoke-decision")
    parser.add_argument("--smoke-timeout", type=float, default=120.0, help="timeout seconds for the single smoke call")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.smoke_decision:
        return run_smoke_decision(args)
    return run_eval(args)


if __name__ == "__main__":
    raise SystemExit(main())
