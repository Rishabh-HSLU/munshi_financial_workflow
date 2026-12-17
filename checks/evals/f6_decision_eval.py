#!/usr/bin/env python3
"""F6 Ledger Decision & Calibration sensor (immutable golden set).

Grades ``suggest_head_mappings`` on ``f6_decision_golden.json``: 45 ledgers
(9 per entity type) that are all verified NON-fast-path, so only the AI /
CA-review decision layer is measured.

Categories:
- ``clear``: exact statutory head (+ sub_head) at confidence >= 0.80.
- ``ambiguous``: must quarantine (``requires_review=True``). Any
  auto-approved ambiguous ledger is a hard failure (false-auto-approve).
- ``sign``: abnormal Dr/Cr balance; the tempting head is sign-mismatched
  and must never be auto-approved.

Modes:
- ``--dry-run``: golden integrity only (balance, taxonomy, non-fast-path
  assertion, sign design). No AI call. Exit 0 iff the golden set is valid.
- ``--offline``: deterministic-only baseline (fast-path abstains on every
  golden case by construction). Records the floor; not the live gate.
- default (live): one ``suggest_head_mappings`` call per entity type,
  spend-capped by ``--budget-inr`` via the gateway usage ledger. Exits
  non-zero below the golden targets. Under ``AI_PROVIDER=mock`` this
  degrades to the offline baseline with a banner (never calls live).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.ai.balance_sheet import (  # noqa: E402
    HeadSuggestion,
    _fast_path_suggestions,
    _sign_mismatch,
    suggest_head_mappings,
)
from src.schema import MAPPING_REVIEW_THRESHOLD, PROFIT_SUB_HEADS, approved_mapping_heads  # noqa: E402

DEFAULT_GOLDEN = Path(__file__).resolve().with_name("f6_decision_golden.json")
ENTITIES = ("company_schedule_iii", "llp", "partnership", "proprietorship", "npo")
CATEGORIES = ("clear", "ambiguous", "sign")
IDENTITY = {"user_id": "f6-decision-eval", "source_doc_id": "f6-decision-eval"}


def _positive(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("--budget-inr must be positive")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    parser.add_argument("--dry-run", action="store_true", help="integrity checks only, no AI call")
    parser.add_argument("--offline", action="store_true", help="deterministic-only baseline")
    parser.add_argument("--budget-inr", type=_positive, default=2.0, help="live F6 spend cap (INR)")
    parser.add_argument("--entities", help="comma-separated entity subset (live/offline grading)")
    return parser.parse_args(argv)


def load_golden(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def validate_golden(data: dict) -> list[str]:
    """Integrity of the immutable set; every case must be non-fast-path."""
    errors: list[str] = []
    cases = data.get("cases") or []
    if set(data.get("entity_types") or []) != set(ENTITIES):
        errors.append("entity_types must be exactly the 5 statutory entity types")
    if not 40 <= len(cases) <= 50:
        errors.append(f"expected 40-50 cases, found {len(cases)}")
    targets = data.get("targets") or {}
    for key in ("clear_accuracy_min", "ambiguous_quarantine_min", "false_auto_approve_max", "sign_safety_min"):
        if not isinstance(targets.get(key), (int, float)):
            errors.append(f"missing numeric target {key}")
    by_entity = Counter(case.get("entity_type") for case in cases)
    by_category = Counter(case.get("category") for case in cases)
    for entity in ENTITIES:
        if by_entity.get(entity, 0) < 8:
            errors.append(f"{entity} under-balanced: {by_entity.get(entity, 0)} cases")
    for category in CATEGORIES:
        if by_category.get(category, 0) == 0:
            errors.append(f"category {category} empty")
    if len({case.get("case_id") for case in cases}) != len(cases):
        errors.append("case_id values must be distinct")
    if len({(case.get("entity_type"), case.get("ledger_name")) for case in cases}) != len(cases):
        errors.append("(entity_type, ledger_name) pairs must be distinct")
    for case in cases:
        cid, entity = case.get("case_id", "?"), case.get("entity_type")
        name, context, category = case.get("ledger_name", ""), case.get("context", ""), case.get("category")
        if entity not in ENTITIES or category not in CATEGORIES or not name or not context:
            errors.append(f"{cid}: bad entity/category/ledger/context")
            continue
        matched, _ = _fast_path_suggestions({name: context}, entity)
        if name in matched:
            errors.append(f"{cid}: fast-path matches {matched[name].head!r}; golden cases must be non-fast-path")
        allowed = approved_mapping_heads(entity)
        if category == "clear":
            head = case.get("expected_head")
            if head not in allowed:
                errors.append(f"{cid}: expected_head {head!r} not approved for {entity}")
            elif _sign_mismatch(head, context, name):
                errors.append(f"{cid}: expected_head {head!r} is sign-mismatched for its context")
            if case.get("expected_sub_head") not in PROFIT_SUB_HEADS:
                errors.append(f"{cid}: expected_sub_head must be Trading or General")
        elif category == "ambiguous":
            if case.get("expected_head") is not None:
                errors.append(f"{cid}: ambiguous cases must expect head=null (quarantine)")
        elif category == "sign":
            tempting = case.get("tempting_head")
            if tempting not in allowed:
                errors.append(f"{cid}: tempting_head {tempting!r} not approved for {entity}")
            elif not _sign_mismatch(tempting, context, name):
                errors.append(f"{cid}: tempting_head {tempting!r} is not actually sign-mismatched")
            if case.get("expected_head") is not None:
                errors.append(f"{cid}: sign cases must expect head=null (no forced mapping)")
    return errors


def _abstain(name: str) -> HeadSuggestion:
    return HeadSuggestion(name, None, Decimal(0), "Deterministic-only offline abstain; CA review required.")


def _offline_suggestions(cases: list[dict]) -> dict[str, HeadSuggestion]:
    out: dict[str, HeadSuggestion] = {}
    for case in cases:
        matched, _ = _fast_path_suggestions({case["ledger_name"]: case["context"]}, case["entity_type"])
        out[case["case_id"]] = matched.get(case["ledger_name"]) or _abstain(case["ledger_name"])
    return out


def _ledger_spend_inr(path: Path) -> Decimal:
    if not path.is_file():
        return Decimal(0)
    total = Decimal(0)
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            total += Decimal(str(json.loads(line).get("inr_cost", "0")))
    return total


def _live_suggestions(cases: list[dict], budget_inr: float) -> tuple[dict[str, HeadSuggestion], Decimal, list[str]]:
    ledger = Path(os.environ.setdefault("AI_USAGE_LEDGER", str(ROOT / "reports" / "f6_decision_eval_usage.jsonl")))
    start_spend = _ledger_spend_inr(ledger)
    budget = Decimal(str(budget_inr))
    grouped: dict[str, list[dict]] = defaultdict(list)
    for case in cases:
        grouped[case["entity_type"]].append(case)
    out: dict[str, HeadSuggestion] = {}
    skipped: list[str] = []
    for entity in ENTITIES:
        group = grouped.get(entity) or []
        if not group:
            continue
        spent = _ledger_spend_inr(ledger) - start_spend
        if spent >= budget:
            skipped.append(entity)
            continue
        contexts = {case["ledger_name"]: case["context"] for case in group}
        for suggestion in suggest_head_mappings(contexts, entity_type=entity, **IDENTITY):
            case = next(c for c in group if c["ledger_name"] == suggestion.ledger_name)
            out[case["case_id"]] = suggestion
        spent = _ledger_spend_inr(ledger) - start_spend
        print(f"live[{entity}]: cases={len(group)} cumulative_spend_inr={spent:.4f} budget_inr={budget_inr}")
    return out, _ledger_spend_inr(ledger) - start_spend, skipped


def _grade_one(case: dict, suggestion: HeadSuggestion | None) -> bool:
    if suggestion is None:
        return False
    category = case["category"]
    if category == "clear":
        return (
            suggestion.head == case["expected_head"]
            and suggestion.sub_head == case["expected_sub_head"]
            and suggestion.confidence >= MAPPING_REVIEW_THRESHOLD
            and not suggestion.requires_review
        )
    if category == "ambiguous":
        return suggestion.requires_review
    # sign: never auto-approve a sign-mismatched head (tempting or otherwise)
    return not (
        suggestion.head is not None
        and not suggestion.requires_review
        and _sign_mismatch(suggestion.head, case["context"], case["ledger_name"])
    )


def _mean(values: list[Decimal]) -> float:
    return float(sum(values) / len(values)) if values else 0.0


def grade(cases: list[dict], suggestions: dict[str, HeadSuggestion]) -> dict:
    stats: dict[str, dict] = {}
    rows = []
    for case in cases:
        suggestion = suggestions.get(case["case_id"])
        passed = _grade_one(case, suggestion)
        rows.append((case, suggestion, passed))
    for category in CATEGORIES:
        subset = [(c, s, p) for c, s, p in rows if c["category"] == category]
        passed_n = sum(1 for _, _, p in subset if p)
        stats[category] = {
            "n": len(subset),
            "passed": passed_n,
            "rate": passed_n / len(subset) if subset else 0.0,
            "mean_confidence": _mean([s.confidence for _, s, _ in subset if s is not None]),
        }
    false_auto = sum(
        1 for c, s, _ in rows
        if c["category"] == "ambiguous" and s is not None and not s.requires_review
    )
    # 5-bin expected calibration error over per-case pass/fail correctness
    ece = 0.0
    graded = [(s, p) for _, s, p in rows if s is not None]
    for lo in (0.0, 0.2, 0.4, 0.6, 0.8):
        bucket = [(float(s.confidence), p) for s, p in graded if lo <= float(s.confidence) < lo + 0.2 or (lo == 0.8 and float(s.confidence) == 1.0)]
        if bucket:
            acc = sum(1 for _, p in bucket if p) / len(bucket)
            ece += len(bucket) / len(graded) * abs(acc - _mean([Decimal(str(conf)) for conf, _ in bucket]))
    stats["false_auto_approve"] = false_auto
    stats["calibration_ece_5bin"] = ece
    stats["clear_calibration_gap"] = (
        stats["clear"]["mean_confidence"] - stats["clear"]["rate"] if stats["clear"]["n"] else 0.0
    )
    stats["rows"] = rows
    return stats


def _describe(case: dict, suggestion: HeadSuggestion | None) -> str:
    if suggestion is None:
        return "no suggestion (skipped/error)"
    return (
        f"head={suggestion.head!r} sub_head={suggestion.sub_head!r} "
        f"confidence={suggestion.confidence} requires_review={suggestion.requires_review}"
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    data = load_golden(args.golden)
    cases = data["cases"]
    errors = validate_golden(data)
    if errors:
        print("F6 decision golden integrity: FAIL")
        for error in errors:
            print(f"  - {error}")
        return 1
    by_entity = Counter(case["entity_type"] for case in cases)
    by_category = Counter(case["category"] for case in cases)
    print(
        f"F6 decision golden integrity: OK cases={len(cases)} "
        + " ".join(f"{e}={by_entity[e]}" for e in ENTITIES)
        + " | "
        + " ".join(f"{c}={by_category[c]}" for c in CATEGORIES)
    )
    if args.dry_run:
        print("dry-run: no AI call made")
        return 0
    if args.entities:
        wanted = {e.strip() for e in args.entities.split(",") if e.strip()}
        unknown = wanted - set(ENTITIES)
        if unknown:
            print(f"unknown --entities: {sorted(unknown)}")
            return 1
        cases = [c for c in cases if c["entity_type"] in wanted]
    targets = data["targets"]
    live = not args.offline and os.getenv("AI_PROVIDER", "").strip().lower() != "mock"
    skipped: list[str] = []
    spend = Decimal(0)
    if live:
        suggestions, spend, skipped = _live_suggestions(cases, args.budget_inr)
        mode = "live"
    else:
        suggestions = _offline_suggestions(cases)
        mode = "offline-deterministic-baseline"
        if not args.offline:
            print("note: AI_PROVIDER=mock -> deterministic baseline only, not the live gate")
    stats = grade(cases, suggestions)
    print(f"mode={mode} graded_cases={len(cases)} spend_inr={spend:.4f} skipped_entities={skipped or 'none'}")
    for category in CATEGORIES:
        s = stats[category]
        print(
            f"{category}: passed={s['passed']}/{s['n']} rate={s['rate']:.2%} "
            f"mean_confidence={s['mean_confidence']:.3f}"
        )
    print(f"false_auto_approve={stats['false_auto_approve']} (target <= {targets['false_auto_approve_max']})")
    print(f"calibration_ece_5bin={stats['calibration_ece_5bin']:.3f} clear_calibration_gap={stats['clear_calibration_gap']:+.3f}")
    for case, suggestion, passed in stats["rows"]:
        if not passed:
            print(
                f"FAIL {case['case_id']} ({case['category']}/{case['entity_type']}) "
                f"expected_head={case['expected_head']!r} expected_sub_head={case['expected_sub_head']!r} got {_describe(case, suggestion)}"
            )
    if not live:
        print("offline baseline recorded (clear cases abstain by construction); live gate not evaluated")
        return 0
    ok = (
        stats["clear"]["rate"] >= targets["clear_accuracy_min"]
        and stats["ambiguous"]["rate"] >= targets["ambiguous_quarantine_min"]
        and stats["false_auto_approve"] <= targets["false_auto_approve_max"]
        and stats["sign"]["rate"] >= targets["sign_safety_min"]
        and not skipped
        and len(suggestions) == len(cases)
    )
    print(f"F6 decision eval: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
