#!/usr/bin/env python3
"""Swappable multi-extractor Stage A + Stage B benchmark with pass@k, pass^k, latency, and ₹ cost.

Usage:
    set -a && source .env && set +a && export USD_TO_INR_RATE="${USD_TO_INR_RATE:-86}"
    # Fast 6-PDF smoke comparison across extractors with k=3:
    PYTHONPATH=. uv run python reports/benchmark_extractors.py \
        --extractors gemini-3.5-flash-lite,cohere-vision \
        --only TB001,TB004,TB009,TB013,TB020clean,TB024clean --k 3

    # Full dev_corpus benchmark (all 28 PDFs, k=1):
    PYTHONPATH=. uv run python reports/benchmark_extractors.py \
        --extractors gemini-3.5-flash-lite --k 1

    # Uncached k=3 pass^3 gate with manifest + regression-lock enforcement
    # (exits non-zero on any locked-PDF regression):
    PYTHONPATH=. uv run python reports/benchmark_extractors.py \
        --extractors gemini-3.5-flash-lite --k 3 --no-cache \
        --manifest datasets/dev_corpus_manifest.json --regression-lock

Trials record the manifest expected_outcome, the observed safe_end_state
(auto_verified | hard_integrity_block | needs_ca_review | None), the
flagged_row_count from any 422 review_draft, and structured failure
attribution (layer/nature/bucket/reason/cost_inr/latency_s; see
docs/references/LOOP_OBJECTIVES.md for Bucket A/B/C semantics).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import sys
import time
from tempfile import mkdtemp
from typing import Any, Mapping, MutableMapping

# Allow `uv run python reports/benchmark_extractors.py` (script dir on
# sys.path, not repo root) as well as the PYTHONPATH=. form.
_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from checks.evals.graders.pdf_e2e import compute_task_pass_k, compute_task_pass_pow_k
from src.engine.suspense_validator import OpeningDifferenceError
from src.ingest.stage4_repair import Stage4RepairError, ingest_trial_balance

# Known fail-closed accounting integrity PDFs in dev_corpus (legacy fallback
# when no manifest entry exists):
# - TB013: truncated PDF starting with Brought Forward on page 1
# - TB020clean, TB021clean, TB022clean: explicit Opening Balance Difference
EXPECTED_INTEGRITY_REJECTS = frozenset({"TB013", "TB020clean", "TB021clean", "TB022clean"})

SAFE_END_STATES = frozenset({"auto_verified", "hard_integrity_block", "needs_ca_review"})
DEFAULT_MANIFEST = Path("datasets/dev_corpus_manifest.json")
DEFAULT_REGRESSION_LOCK = Path("reports/dev_regression_lock.json")

# Disk caches bypassed by --no-cache: the Table-OCR (LlamaParse) disk cache
# is switched off entirely, and the Stage-2 schema / Stage-4 crop AI disk
# caches are disabled by clearing their cache-dir env vars (their resolvers
# treat an empty value as "no disk cache"; see src/ai/table_ocr.py,
# src/ingest/stage2_schema.py, src/ingest/stage4_repair.py).
NO_CACHE_ENV = {
    "TABLE_OCR_CACHE": "0",
    "STAGE2_SCHEMA_CACHE_DIR": "",
    "STAGE4_CROP_CACHE_DIR": "",
}

_OUTAGE_MARKERS = (
    "timeout",
    "timed out",
    "unavailable",
    "high demand",
    "provider request failed",
    "http 5",
)


def apply_no_cache_env(environ: MutableMapping[str, str] | None = None) -> dict[str, str]:
    """Bypass OCR/AI disk caches in ``environ`` (default: os.environ)."""
    target = os.environ if environ is None else environ
    for key, value in NO_CACHE_ENV.items():
        target[key] = value
    return dict(NO_CACHE_ENV)


def _entries_from_payload(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [e for e in payload if isinstance(e, dict)]
    if isinstance(payload, dict):
        for key in ("entries", "pdfs", "cases"):
            value = payload.get(key)
            if isinstance(value, list):
                return [e for e in value if isinstance(e, dict)]
            if isinstance(value, dict):
                return [
                    {"id": pid, **entry} if isinstance(entry, dict) else {"id": pid}
                    for pid, entry in value.items()
                ]
    raise ValueError("manifest/lock JSON must be a list or an object with entries/pdfs")


def load_manifest(path: str | Path) -> dict[str, dict[str, Any]]:
    """Load dev-corpus manifest -> {id: entry}; validates expected_outcome."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    manifest: dict[str, dict[str, Any]] = {}
    for entry in _entries_from_payload(payload):
        pid = str(entry.get("id") or entry.get("stem") or "").strip()
        if not pid:
            raise ValueError(f"manifest entry missing id: {entry!r}")
        expected = str(entry.get("expected_outcome") or "").strip()
        if expected not in SAFE_END_STATES:
            raise ValueError(f"manifest entry {pid}: invalid expected_outcome {expected!r}")
        if pid in manifest:
            raise ValueError(f"manifest duplicate id: {pid}")
        if entry.get("printed_total") is not None:
            try:
                total = Decimal(str(entry["printed_total"]))
            except InvalidOperation as exc:
                raise ValueError(f"manifest entry {pid}: invalid printed_total") from exc
            if not total.is_finite() or total <= 0:
                raise ValueError(f"manifest entry {pid}: invalid printed_total")
        if entry.get("min_rows") is not None and (type(entry["min_rows"]) is not int or entry["min_rows"] < 1):
            raise ValueError(f"manifest entry {pid}: invalid min_rows")
        manifest[pid] = {**entry, "id": pid, "expected_outcome": expected}
    return manifest


def load_regression_lock(path: str | Path) -> dict[str, dict[str, Any]]:
    """Load regression lock -> {id: {expected_outcome, safe_end_state}}."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    lock: dict[str, dict[str, Any]] = {}
    for entry in _entries_from_payload(payload):
        pid = str(entry.get("id") or entry.get("stem") or "").strip()
        if not pid:
            raise ValueError(f"regression-lock entry missing id: {entry!r}")
        locked = str(entry.get("safe_end_state") or entry.get("expected_outcome") or "").strip()
        if locked not in SAFE_END_STATES:
            raise ValueError(f"regression-lock entry {pid}: invalid safe_end_state {locked!r}")
        if pid in lock:
            raise ValueError(f"regression-lock duplicate id: {pid}")
        lock[pid] = {
            "id": pid,
            "expected_outcome": entry.get("expected_outcome") or locked,
            "safe_end_state": locked,
        }
    return lock


def _expected_outcome(stem: str, manifest: Mapping[str, Mapping[str, Any]] | None) -> str:
    if manifest and stem in manifest:
        return str(manifest[stem].get("expected_outcome") or "auto_verified")
    return "hard_integrity_block" if stem in EXPECTED_INTEGRITY_REJECTS else "auto_verified"


def _is_pass(safe_end_state: str | None, expected_outcome: str) -> bool:
    """Pass = reached expected safe end-state (auto_verified exceeds a
    needs_ca_review expectation when the source genuinely ties out)."""
    if safe_end_state is None:
        return False
    if safe_end_state == expected_outcome:
        return True
    return expected_outcome == "needs_ca_review" and safe_end_state == "auto_verified"


def _review_draft(meta: Mapping[str, Any]) -> dict[str, Any]:
    draft = meta.get("review_draft") if isinstance(meta, Mapping) else None
    return draft if isinstance(draft, dict) else {}


def _flagged_row_count(meta: Mapping[str, Any]) -> int:
    flagged = _review_draft(meta).get("flagged_rows")
    return len(flagged) if isinstance(flagged, list) else 0


def _draft_safe_end_state(meta: Mapping[str, Any]) -> str | None:
    status = str(_review_draft(meta).get("status") or "").strip()
    if status == "hard_integrity_block":
        return status
    if status == "needs_ca_review" and 1 <= _flagged_row_count(meta) <= 5:
        return status
    return None


def attribute_failure(
    *,
    reason: str,
    safe_end_state: str | None,
    expected_outcome: str | None,
    flagged_row_count: int = 0,
    cost_inr: str | Decimal = "0",
    latency_s: float = 0.0,
    exc_name: str = "",
) -> dict[str, Any]:
    """Structured failure attribution; see LOOP_OBJECTIVES.md Bucket A/B/C.

    Bucket A: deterministic bugs / provider outages / crashes.
    Bucket B: OCR/table extraction or solver tie-out misses.
    Bucket C: genuine source near-misses landing in clean needs_ca_review.
    """
    text = (reason or "")[:500]
    low = text.lower()
    if any(marker in low for marker in _OUTAGE_MARKERS) or re.search(r"\b(?:503|429)\b", low):
        layer, nature, bucket = "ai", "outage", "A"
    elif (
        safe_end_state == "hard_integrity_block"
        or "opening" in low
        or "brought forward" in low
    ):
        layer, nature, bucket = "deterministic", "accounting_integrity", "A"
    elif safe_end_state == "needs_ca_review":
        layer, nature = "ai", "probabilistic_miss"
        bucket = "C" if expected_outcome == "needs_ca_review" and flagged_row_count <= 5 else "B"
    elif safe_end_state == "auto_verified":
        # Unexpected pass where an integrity/CA outcome was expected.
        layer, nature, bucket = "deterministic", "accounting_integrity", "A"
    elif exc_name and exc_name not in {"Stage4RepairError", "OpeningDifferenceError"}:
        layer, nature, bucket = "deterministic", "crash", "A"
    else:
        layer, nature, bucket = "ai", "probabilistic_miss", "B"
    return {
        "layer": layer,
        "nature": nature,
        "bucket": bucket,
        "reason": text,
        "cost_inr": str(cost_inr),
        "latency_s": round(float(latency_s), 3),
    }


def check_regression_lock(
    summaries: list[Mapping[str, Any]],
    lock: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    """Return regression violations for locked PDFs (empty = lock holds).

    Every trial for a locked PDF must pass at the locked safe_end_state. A locked
    PDF absent from the run is also a violation (lock runs are full runs).
    """
    by_id: dict[str, list[Mapping[str, Any]]] = {}
    for summary in summaries:
        for trial in summary.get("trials") or []:
            if isinstance(trial, Mapping):
                by_id.setdefault(str(trial.get("id")), []).append(trial)
    violations: list[str] = []
    for pid in sorted(lock):
        locked = str(lock[pid].get("safe_end_state") or lock[pid].get("expected_outcome") or "")
        trials = by_id.get(pid)
        if not trials:
            violations.append(f"{pid}: locked PDF not run (expected safe_end_state={locked})")
            continue
        held = all(
            t.get("passed", False) and str(t.get("safe_end_state")) == locked for t in trials
        )
        if not held:
            got = sorted({str(t.get("safe_end_state")) for t in trials})
            violations.append(
                f"{pid}: regression - did not reach locked safe_end_state={locked} (got {got})"
            )
    return violations


def _read_ledger_cost_inr(ledger_path: Path, start_line: int) -> tuple[Decimal, int, int]:
    if not ledger_path.is_file():
        return Decimal("0"), 0, 0
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    cost = Decimal("0")
    in_tok = 0
    out_tok = 0
    for raw in lines[start_line:]:
        if not raw.strip():
            continue
        try:
            row = json.loads(raw)
        except json.JSONDecodeError:
            continue
        cost += Decimal(str(row.get("inr_cost", "0")))
        in_tok += int(row.get("input_tokens", 0))
        out_tok += int(row.get("output_tokens", 0))
    return cost, in_tok, out_tok


def _discover_dev_pdfs(corpus_dir: Path, only: set[str] | None) -> list[Path]:
    excluded = {"blind_holdout", "holdout_test"}
    if excluded.intersection(corpus_dir.parts) or excluded.intersection(corpus_dir.resolve().parts):
        return []
    pdfs = []
    for directory, subdirs, files in corpus_dir.walk():
        subdirs[:] = [name for name in subdirs if name not in excluded]
        for name in files:
            path = directory / name
            if path.suffix.lower() != ".pdf" or path.is_symlink():
                continue
            if not only or path.stem in only or name in only:
                pdfs.append(path)
    return sorted(pdfs)


def _print_pdf_results(trials: list[dict[str, Any]]) -> dict[str, int]:
    """Keep both the worst per-PDF result and the full cost and latency series."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for record in trials:
        grouped.setdefault(record["id"], []).append(record)
    print(f"{'PDF':<13} {'Pass':>4} {'safe_end_state':<25} {'Flags':>5} {'Ledger ₹/trial':>23} {'Seconds/trial':>27}")
    counts = {"safe_pdfs": 0, "ca_review_pdfs": 0, "digital_pdfs": 0, "digital_ok": 0, "max_flagged_rows": 0}
    for pid, records in grouped.items():
        states = [r["safe_end_state"] or "unsafe" for r in records]
        flags = max(r["flagged_row_count"] for r in records)
        counts["safe_pdfs"] += int("unsafe" not in states)
        counts["ca_review_pdfs"] += int(any(r["draft_status"] == "needs_ca_review" for r in records))
        counts["max_flagged_rows"] = max(counts["max_flagged_rows"], flags)
        if any(r["route"] == "digital_deterministic" for r in records):
            counts["digital_pdfs"] += 1
            counts["digital_ok"] += int(all(
                r["route"] == "digital_deterministic" and Decimal(r["cost_inr"]) == 0
                and r["digital_budget_ok"] for r in records
            ))
        costs = "/".join(f"{Decimal(r['cost_inr']):.2f}" for r in records)
        times = "/".join(f"{r['elapsed_s']:.3f}" for r in records)
        passed = f"{sum(r['passed'] for r in records)}/{len(records)}"
        state = "/".join(dict.fromkeys(states))
        print(f"{pid:<13} {passed:>4} {state:<25} {flags:5} {costs:>23} {times:>27}")
    return counts


def _run_trials(
    extractor: str,
    pdfs: list[Path],
    *,
    k: int,
    ledger_path: Path,
    manifest: Mapping[str, Mapping[str, Any]] | None = None,
    no_cache: bool = False,
) -> list[dict[str, Any]]:
    os.environ["STAGE_B_EXTRACTOR"] = extractor
    os.environ["AI_USAGE_LEDGER"] = str(ledger_path)
    os.environ["AI_PROVIDER"] = "live"
    if no_cache:
        apply_no_cache_env()

    trial_records: list[dict[str, Any]] = []

    for pdf in pdfs:
        stem = pdf.stem
        expected_outcome = _expected_outcome(stem, manifest)
        expect_reject = expected_outcome == "hard_integrity_block"
        manifest_entry = manifest.get(stem) if manifest else None
        printed_total: Decimal | None = None
        if manifest_entry is not None and manifest_entry.get("printed_total") is not None:
            printed_total = Decimal(str(manifest_entry["printed_total"]))
        min_rows = (manifest_entry or {}).get("min_rows") or 1
        for trial in range(1, k + 1):
            if no_cache:
                # Re-assert per trial so k=3 trials never reuse a disk cache
                # populated by an earlier trial in this run.
                apply_no_cache_env()
            start_lines = len(ledger_path.read_text(encoding="utf-8").splitlines()) if ledger_path.is_file() else 0
            meta: dict[str, object] = {}
            t0 = time.monotonic()
            passed = False
            status = "FAIL"
            safe_end_state: str | None = None
            leaves = 0
            detail = ""
            exc_name = ""
            try:
                tb = ingest_trial_balance(
                    pdf,
                    source_doc_id=f"{stem}-t{trial}",
                    user_id="system",
                    inference_metadata=meta,
                )
                leaves = len(tb.lines)
                dr = sum((l.current_year_debit for l in tb.lines), Decimal("0"))
                cr = sum((l.current_year_credit for l in tb.lines), Decimal("0"))
                ties_out = dr == cr and dr > Decimal("0") and leaves >= min_rows
                if printed_total is not None:
                    ties_out = ties_out and dr == printed_total and cr == printed_total
                if ties_out:
                    safe_end_state = "auto_verified"
                    passed = _is_pass(safe_end_state, expected_outcome)
                    if passed:
                        status = "PASS"
                    elif expect_reject:
                        status = "UNEXP_PASS"
                    else:
                        status = "FAIL"
                    detail = f"dr={dr}"
                else:
                    detail = f"dr={dr} cr={cr} leaves={leaves} min_rows={min_rows}"
                    if printed_total is not None:
                        detail += f" printed_total={printed_total}"
            except OpeningDifferenceError as exc:
                exc_name = type(exc).__name__
                if _draft_safe_end_state(meta) == "hard_integrity_block":
                    safe_end_state = "hard_integrity_block"
                passed = _is_pass(safe_end_state, expected_outcome)
                status = "PASS_REJECT" if passed else "REJECT_OPDIFF"
                detail = str(exc)
            except Stage4RepairError as exc:
                exc_name = type(exc).__name__
                safe_end_state = _draft_safe_end_state(meta)
                passed = _is_pass(safe_end_state, expected_outcome)
                if passed and safe_end_state == "hard_integrity_block":
                    status = "PASS_REJECT"
                elif passed and safe_end_state == "needs_ca_review":
                    status = "PASS_REVIEW"
                else:
                    status = "FAIL"
                detail = str(exc)
            except Exception as exc:
                exc_name = type(exc).__name__
                status = "ERROR"
                detail = f"{type(exc).__name__}: {exc}"

            # An unexpected integrity classification or an auto-pass of a
            # truncated source is unsafe even if the status itself is known.
            if safe_end_state and (safe_end_state == "hard_integrity_block") != expect_reject:
                safe_end_state = None
                passed = False
                status = "UNEXP_PASS" if expect_reject else "UNEXP_REJECT"

            elapsed = time.monotonic() - t0
            cost_inr, in_tok, out_tok = _read_ledger_cost_inr(ledger_path, start_lines)

            stage_a = meta.get("stage_a") if isinstance(meta.get("stage_a"), dict) else {}
            segs = stage_a.get("segments") if isinstance(stage_a, dict) else []
            p_idx = stage_a.get("primary_index") if isinstance(stage_a, dict) else None
            route = segs[p_idx]["route"] if isinstance(segs, list) and p_idx is not None and p_idx < len(segs) else "-"

            flagged_row_count = _flagged_row_count(meta)
            failure: dict[str, Any] | None = None
            if not passed or safe_end_state == "needs_ca_review":
                failure = attribute_failure(
                    reason=detail,
                    safe_end_state=safe_end_state,
                    expected_outcome=expected_outcome,
                    flagged_row_count=flagged_row_count,
                    cost_inr=cost_inr,
                    latency_s=elapsed,
                    exc_name=exc_name,
                )

            print(
                f"{stem:<14} {trial:<3} {status:<13} {elapsed:5.1f}s {cost_inr:7.2f} {leaves:6d} {route:<21} {detail}"
            )
            trial_records.append(
                {
                    "id": stem,
                    "trial": trial,
                    "passed": passed,
                    "status": status,
                    "expect_reject": expect_reject,
                    "expected_outcome": expected_outcome,
                    "safe_end_state": safe_end_state,
                    "flagged_row_count": flagged_row_count,
                    "draft_status": _review_draft(meta).get("status"),
                    "blocker_type": _review_draft(meta).get("blocker_type"),
                    "digital_budget_ok": cost_inr == 0 and elapsed < 2 and not meta.get("stage_b"),
                    "stage_b": meta.get("stage_b"),
                    "failure": failure,
                    "elapsed_s": round(elapsed, 3),
                    "latency_s": round(elapsed, 3),
                    "cost_inr": str(cost_inr),
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "leaves": leaves,
                    "route": route,
                    "detail": detail,
                }
            )

    return trial_records


def _parallel_trials(
    extractor: str, pdfs: list[Path], *, jobs: int, k: int, ledger_path: Path,
    manifest: Mapping[str, Mapping[str, Any]] | None, no_cache: bool,
) -> list[dict[str, Any]]:
    """Time native-text candidates in isolation, then run scans in separate processes.

    A process owns its environment, cache settings and usage ledger. Workers never
    share in-memory OCR results. Keep unmerged ledgers if a run is interrupted.
    """
    import pymupdf

    native, scanned = [], []
    for pdf in pdfs:
        with pymupdf.open(pdf) as doc:
            visible = doc and any(t["type"] != 3 for t in doc[0].get_texttrace())
            (native if visible else scanned).append(pdf)
    records = _run_trials(extractor, native, k=k, ledger_path=ledger_path, manifest=manifest, no_cache=no_cache)
    if not scanned:
        return records
    folder = Path(mkdtemp(prefix="benchmark-", dir=ledger_path.parent))
    with ProcessPoolExecutor(max_workers=jobs) as pool:
        futures = {}
        for i, pdf in enumerate(sorted(scanned, key=lambda item: item.stat().st_size, reverse=True)):
            worker_ledger = folder / f"worker-{i}.jsonl"
            future = pool.submit(
                _run_trials, extractor, [pdf], k=k, ledger_path=worker_ledger, manifest=manifest, no_cache=no_cache,
            )
            futures[future] = worker_ledger
        for future in as_completed(futures):
            rows = future.result()
            records.extend(rows)
            worker_ledger = futures[future]
            if worker_ledger.exists():
                with ledger_path.open("ab") as combined:
                    combined.write(worker_ledger.read_bytes())
                worker_ledger.unlink()
    folder.rmdir()
    return sorted(records, key=lambda row: (row["id"], row["trial"]))


def _run_one_extractor(
    extractor: str,
    pdfs: list[Path],
    *,
    k: int,
    ledger_path: Path,
    manifest: Mapping[str, Mapping[str, Any]] | None = None,
    no_cache: bool = False,
    jobs: int = 1,
) -> dict[str, Any]:
    print(f"\n=== EXTRACTOR: {extractor} (pdfs={len(pdfs)}, k={k}, no_cache={no_cache}) ===")
    print(f"{'PDF':<14} {'T':<3} {'Status':<13} {'Time':>6} {'Cost₹':>7} {'Leaves':>6} {'Route':<21} {'Detail'}")
    print("-" * 112)

    start = time.monotonic()
    if jobs > 1:
        trial_records = _parallel_trials(
            extractor, pdfs, jobs=jobs, k=k, ledger_path=ledger_path, manifest=manifest, no_cache=no_cache,
        )
    else:
        trial_records = _run_trials(
            extractor, pdfs, k=k, ledger_path=ledger_path, manifest=manifest, no_cache=no_cache,
        )
    elapsed = time.monotonic() - start
    total_time = sum(r["elapsed_s"] for r in trial_records)
    total_cost = sum((Decimal(r["cost_inr"]) for r in trial_records), Decimal(0))
    pass_at_1, _ = compute_task_pass_k(trial_records, 1)
    pass_at_k, _ = compute_task_pass_k(trial_records, k)
    pass_pow_k, _ = compute_task_pass_pow_k(trial_records, k)
    safe_counts = {state: 0 for state in sorted(SAFE_END_STATES)}
    for record in trial_records:
        state = record.get("safe_end_state")
        if state in safe_counts:
            safe_counts[state] += 1
    safe_trials = sum(safe_counts.values())
    total_trials = len(trial_records)
    print("-" * 112)
    by_pdf = _print_pdf_results(trial_records)
    print(
        f"SUMMARY {extractor:<22} | pass@1={pass_at_1:6.2%} | pass@{k}={pass_at_k:6.2%} | "
        f"pass^{k}={pass_pow_k:6.2%} | total_time={total_time:6.1f}s | total_cost=₹{total_cost:.2f}"
    )
    print(
        f"SAFE_END_STATES {extractor:<22} | auto_verified={safe_counts['auto_verified']} "
        f"hard_integrity_block={safe_counts['hard_integrity_block']} "
        f"needs_ca_review={safe_counts['needs_ca_review']} unsafe={total_trials - safe_trials}"
    )
    print(
        f"PDFS safe_end_state={by_pdf['safe_pdfs']}/{len(pdfs)} "
        f"CA-review={by_pdf['ca_review_pdfs']}/{len(pdfs)} ({by_pdf['ca_review_pdfs'] / len(pdfs):.2%}) "
        f"max_flagged_rows={by_pdf['max_flagged_rows']} "
        f"digital_₹0_<2s={by_pdf['digital_ok']}/{by_pdf['digital_pdfs']}"
    )
    return {
        **by_pdf,
        "extractor": extractor,
        "k": k,
        "no_cache": no_cache,
        "pdf_count": len(pdfs),
        "pass_at_1": pass_at_1,
        "pass_at_k": pass_at_k,
        "pass_pow_k": pass_pow_k,
        "jobs": jobs,
        "wall_time_s": round(elapsed, 2),
        "total_time_s": round(total_time, 2),
        "total_cost_inr": str(total_cost),
        "safe_end_state_counts": safe_counts,
        "safe_end_state_rate": (safe_trials / total_trials) if total_trials else 0.0,
        "ca_review_rate": (safe_counts["needs_ca_review"] / total_trials) if total_trials else 0.0,
        "trials": trial_records,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark swappable Stage B Vision extractors with pass@k and pass^k."
    )
    parser.add_argument(
        "--extractors",
        default="gemini-3.5-flash-lite",
        help="Comma-separated extractor names (e.g. gemini-3.5-flash-lite,cohere-vision,gemini-3.8-flash).",
    )
    parser.add_argument("--jobs", type=int, default=1, help="Independent PDF workers with separate ledgers and serial timing of native-text candidates.")
    parser.add_argument("--k", type=int, default=1, help="Trials per PDF per extractor for pass@k and pass^k.")
    parser.add_argument("--corpus-dir", type=Path, default=Path("datasets/dev_corpus"), help="Dev corpus directory.")
    parser.add_argument("--only", default="", help="Optional comma-separated PDF stems (e.g. TB001,TB004,TB009).")
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="Bypass OCR/AI disk caches (TABLE_OCR_CACHE=0; Stage-2 schema and "
        "Stage-4 crop disk cache dirs cleared) so every k trial is uncached.",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=DEFAULT_MANIFEST,
        help=f"Dev-corpus manifest JSON with expected_outcome per PDF (default: {DEFAULT_MANIFEST}).",
    )
    parser.add_argument(
        "--regression-lock",
        action="store_true",
        help="Enforce the regression lock: exit non-zero if any locked PDF "
        "does not reach its locked safe_end_state in this run.",
    )
    parser.add_argument(
        "--regression-lock-path",
        type=Path,
        default=DEFAULT_REGRESSION_LOCK,
        help=f"Regression-lock JSON path (default: {DEFAULT_REGRESSION_LOCK}).",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("reports/benchmark_extractors_latest.json"),
        help="JSON output path under reports/.",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.regression_lock and not args.regression_lock_path.is_file():
        print(f"ERROR: regression lock not found: {args.regression_lock_path}", file=sys.stderr)
        return 2

    manifest: dict[str, dict[str, Any]] | None = None
    if args.manifest.is_file():
        try:
            manifest = load_manifest(args.manifest)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            print(f"ERROR: cannot load manifest {args.manifest}: {exc}", file=sys.stderr)
            return 2
    else:
        print(f"WARNING: manifest not found ({args.manifest}); using legacy expected-reject fallback.", file=sys.stderr)

    only_set = {s.strip() for s in args.only.split(",") if s.strip()} or None
    pdfs = _discover_dev_pdfs(args.corpus_dir, only_set)
    if not pdfs:
        print(f"ERROR: No PDFs found in {args.corpus_dir} (filter={only_set})", file=sys.stderr)
        return 2

    if args.k < 1 or args.jobs < 1:
        print("ERROR: --k and --jobs must be positive", file=sys.stderr)
        return 2
    if manifest and not only_set:
        found = {pdf.stem for pdf in pdfs}
        if set(manifest) != found or len(pdfs) != len(found):
            print("ERROR: corpus must contain each manifest PDF exactly once", file=sys.stderr)
            return 2
    if args.no_cache:
        apply_no_cache_env()

    extractors = [e.strip() for e in args.extractors.split(",") if e.strip()]
    ledger_path = Path("reports/ai_usage_bench.jsonl")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)

    summaries = [
        _run_one_extractor(
            ext, pdfs, k=args.k, ledger_path=ledger_path, manifest=manifest, no_cache=args.no_cache, jobs=args.jobs
        )
        for ext in extractors
    ]

    if len(summaries) > 1:
        print("\n=== SIDE-BY-SIDE COMPARISON ===")
        print(f"{'Extractor':<24} {'pass@1':>8} {f'pass@{args.k}':>8} {f'pass^{args.k}':>8} {'Time':>8} {'Cost₹':>9}")
        print("-" * 72)
        for s in summaries:
            print(
                f"{s['extractor']:<24} {s['pass_at_1']:7.2%} {s['pass_at_k']:7.2%} "
                f"{s['pass_pow_k']:7.2%} {s['total_time_s']:7.1f}s {Decimal(s['total_cost_inr']):9.2f}"
            )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(
            {
                "results": summaries,
                "manifest": str(args.manifest),
                "no_cache": bool(args.no_cache),
                "regression_lock": str(args.regression_lock_path) if args.regression_lock else None,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"\nSaved full JSON report to {args.out}")

    if args.regression_lock:
        lock = load_regression_lock(args.regression_lock_path)
        violations = check_regression_lock(summaries, lock)
        if violations:
            print("REGRESSION LOCK FAILED:", file=sys.stderr)
            for violation in violations:
                print(f"  {violation}", file=sys.stderr)
            return 1
        print(f"Regression lock: OK ({len(lock)} locked PDFs held)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
