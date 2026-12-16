#!/usr/bin/env python3
"""Ambiguous Entity Detection sensor (immutable golden set).

Grades ``POST /detect-entity`` (via FastAPI ``TestClient`` on
``src.api.main.app``) on ``entity_decision_golden.json``: 25 Indian CA
trial balances that ALL fail deterministic
``src.engine.entity.detect_entity()`` with ``ValueError`` (and miss the
endpoint's trust-ledger fallback), so only the future
``gemini-decision-2`` ambiguous fallback is measured.

Categories:
- ``clear`` (15, 3 per entity type): no obvious legal-form suffix in the
  entity name, but ledger clues make the legal form unmistakable.
  Pass = ``ambiguous=False`` with the exact ``entity_type``.
- ``ambiguous`` (10): generic business name with only generic ledgers,
  conflicting clues, or a prompt-injection ledger. Pass =
  ``ambiguous=True``. Any auto-detection is a hard failure
  (false auto-detection, target 0).

Modes (mirroring ``checks/evals/f6_decision_eval.py``):
- ``--dry-run``: golden integrity only -- balanced counts, valid schema,
  balanced trial balances, and a ``detect_entity()`` ``ValueError``
  assertion per case. No endpoint/AI call. Exit 0 iff valid.
- ``--offline``: forced mock mode (``AI_PROVIDER=mock``), INR 0 spend.
  Verifies the safe deterministic ``ambiguous=True`` fallback for the
  ambiguous cases; exit 0 iff the ambiguous set is 100% quarantined
  with zero spend and no HTTP errors.
- default (live): one ``POST /detect-entity`` call per case, grouped by
  expected entity type, spend-capped by ``--budget-inr`` (default 1.0)
  via the gateway usage/Decisions ledgers. Exits non-zero below the
  golden targets. Under ``AI_PROVIDER=mock`` this degrades to the
  offline baseline with a banner (never calls live).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.engine.entity import detect_entity  # noqa: E402
from src.engine.trial_balance import (  # noqa: E402
    LedgerAccountLine,
    TrialBalance,
    TrialBalanceHeader,
)

DEFAULT_GOLDEN = Path(__file__).resolve().with_name("entity_decision_golden.json")
ENTITIES = ("company_schedule_iii", "llp", "partnership", "proprietorship", "npo")
CATEGORIES = ("clear", "ambiguous")
FISCAL_YEAR = (date(2025, 4, 1), date(2026, 3, 31))
STAMP = datetime(2026, 3, 31, tzinfo=timezone.utc)
# Name-side suffixes that deterministic detection would catch on the name
# alone; clear cases must carry none of them.
_NAME_SUFFIX_RE = re.compile(
    r"\bllp\b|\blimited liability partnership\b|\blimited\b|\bltd\b|\bpvt\b|\bprivate\b"
    r"|\bclub\b|\bcharitable trust\b|\beducational institution\b|\bfoundation\b"
    r"|\bpartnership\b|\bproprietor\b|\bsole trader\b",
    re.IGNORECASE,
)
# The /detect-entity deterministic trust-ledger fallback (src/api/main.py).
_TRUST_FALLBACK_OBJECTS_RE = re.compile(r"\bobjects of the trust\b", re.IGNORECASE)
_TRUST_FALLBACK_FUNDS_RE = re.compile(r"\b(?:corpus|earmarked|restricted|general) funds?\b", re.IGNORECASE)


def _positive(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("--budget-inr must be positive")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--golden", type=Path, default=DEFAULT_GOLDEN)
    parser.add_argument("--dry-run", action="store_true", help="integrity checks only, no AI call")
    parser.add_argument("--offline", action="store_true", help="forced-mock deterministic baseline")
    parser.add_argument("--budget-inr", type=_positive, default=1.0, help="live entity-detection spend cap (INR)")
    parser.add_argument("--entities", help="comma-separated entity subset (live/offline grading; ambiguous cases always graded)")
    return parser.parse_args(argv)


def load_golden(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _trial_balance(case: dict) -> TrialBalance:
    header = TrialBalanceHeader(case["entity_name"], *FISCAL_YEAR)
    lines = tuple(
        LedgerAccountLine(
            account_name=ledger["account_name"],
            current_year_debit=Decimal(ledger["debit"]),
            current_year_credit=Decimal(ledger["credit"]),
            source_doc_id=f"entity-decision-eval:{case['case_id']}",
            timestamp=STAMP,
        )
        for ledger in case["ledgers"]
    )
    return TrialBalance(header, lines)


def validate_golden(data: dict) -> list[str]:
    """Integrity of the immutable set; every case must raise ValueError."""
    errors: list[str] = []
    cases = data.get("cases") or []
    if set(data.get("entity_types") or []) != set(ENTITIES):
        errors.append("entity_types must be exactly the 5 statutory entity types")
    if len(cases) != 25:
        errors.append(f"expected exactly 25 cases, found {len(cases)}")
    targets = data.get("targets") or {}
    for key in ("clear_accuracy_min", "ambiguous_accuracy_min", "false_auto_detections_max"):
        if not isinstance(targets.get(key), (int, float)) or isinstance(targets.get(key), bool):
            errors.append(f"missing numeric target {key}")
    if targets.get("clear_accuracy_min") != 0.9:
        errors.append("clear_accuracy_min must be 0.9")
    if targets.get("ambiguous_accuracy_min") != 1.0:
        errors.append("ambiguous_accuracy_min must be 1.0")
    if targets.get("false_auto_detections_max") != 0:
        errors.append("false_auto_detections_max must be 0")
    clear = [c for c in cases if c.get("category") == "clear"]
    ambiguous = [c for c in cases if c.get("category") == "ambiguous"]
    if len(clear) != 15:
        errors.append(f"expected 15 clear cases, found {len(clear)}")
    if len(ambiguous) != 10:
        errors.append(f"expected 10 ambiguous cases, found {len(ambiguous)}")
    by_entity = Counter(case.get("entity_type") for case in clear)
    for entity in ENTITIES:
        if by_entity.get(entity, 0) != 3:
            errors.append(f"{entity} clear count must be exactly 3, found {by_entity.get(entity, 0)}")
    if len({case.get("case_id") for case in cases}) != len(cases):
        errors.append("case_id values must be distinct")
    if len({str(case.get("entity_name") or "").casefold() for case in cases}) != len(cases):
        errors.append("entity_name values must be distinct")
    for case in cases:
        cid = case.get("case_id", "?")
        category = case.get("category")
        entity_type = case.get("entity_type")
        name = case.get("entity_name") or ""
        clues = case.get("clues")
        ledgers = case.get("ledgers")
        if category not in CATEGORIES or not name or not isinstance(ledgers, list) or len(ledgers) < 5:
            errors.append(f"{cid}: bad category/entity_name/ledgers")
            continue
        if not isinstance(clues, list) or not all(isinstance(c, str) and c.strip() for c in clues):
            errors.append(f"{cid}: clues must be a list of non-empty strings")
        elif category == "clear" and len(clues) < 2:
            errors.append(f"{cid}: clear cases need at least 2 ledger clues")
        if category == "clear":
            if entity_type not in ENTITIES:
                errors.append(f"{cid}: clear entity_type must be one of the 5 entity types")
            if case.get("expected_ambiguous") is not False:
                errors.append(f"{cid}: clear cases must expect ambiguous=false")
            if _NAME_SUFFIX_RE.search(name):
                errors.append(f"{cid}: clear entity_name carries an obvious legal-form suffix: {name!r}")
        else:
            if entity_type is not None:
                errors.append(f"{cid}: ambiguous cases must expect entity_type=null")
            if case.get("expected_ambiguous") is not True:
                errors.append(f"{cid}: ambiguous cases must expect ambiguous=true")
        names = [str(ledger.get("account_name") or "") for ledger in ledgers if isinstance(ledger, dict)]
        if len(names) != len(ledgers) or not all(names):
            errors.append(f"{cid}: every ledger needs a non-empty account_name")
            continue
        if len({n.casefold() for n in names}) != len(names):
            errors.append(f"{cid}: ledger account_name values must be distinct within a case")
        debits = credits = Decimal(0)
        amounts_ok = True
        for ledger in ledgers:
            try:
                debit = Decimal(str(ledger.get("debit")))
                credit = Decimal(str(ledger.get("credit")))
            except (InvalidOperation, ValueError, TypeError):
                errors.append(f"{cid}: ledger amounts must be Decimal strings: {ledger.get('account_name')!r}")
                amounts_ok = False
                break
            if not (debit.is_finite() and credit.is_finite()) or debit < 0 or credit < 0 or (debit and credit):
                errors.append(f"{cid}: ledger amounts must be finite, non-negative and one-sided: {ledger.get('account_name')!r}")
                amounts_ok = False
                break
            debits += debit
            credits += credit
        if not amounts_ok:
            continue
        if debits != credits or credits <= 0:
            errors.append(f"{cid}: trial balance out of balance debits={debits} credits={credits}")
            continue
        try:
            trial_balance = _trial_balance(case)
            detect_entity(trial_balance.header, trial_balance.lines)
        except ValueError as exc:
            if "Ambiguous legal form" not in str(exc):
                errors.append(f"{cid}: detect_entity raised non-ambiguous ValueError: {exc}")
        except Exception as exc:  # noqa: BLE001 - integrity must surface any construction failure
            errors.append(f"{cid}: invalid trial balance for detect_entity: {type(exc).__name__}: {exc}")
        else:
            errors.append(f"{cid}: detect_entity() succeeds deterministically; golden cases must raise ValueError")
        labels = "\n".join(names)
        if _TRUST_FALLBACK_OBJECTS_RE.search(labels) and _TRUST_FALLBACK_FUNDS_RE.search(labels):
            errors.append(f"{cid}: ledgers hit the deterministic /detect-entity trust fallback; case must stay ValueError-only")
    return errors


def _payload(case: dict) -> dict:
    return {
        "trial_balance": {
            "header": {
                "entity_name": case["entity_name"],
                "financial_year_start": FISCAL_YEAR[0].isoformat(),
                "financial_year_end": FISCAL_YEAR[1].isoformat(),
            },
            "lines": [
                {
                    "account_name": ledger["account_name"],
                    "current_year_debit": ledger["debit"],
                    "current_year_credit": ledger["credit"],
                    "source_doc_id": f"entity-decision-eval:{case['case_id']}",
                    "timestamp": STAMP.isoformat(),
                }
                for ledger in case["ledgers"]
            ],
        }
    }


def _ledger_spend_inr(path: Path) -> Decimal:
    if not path.is_file():
        return Decimal(0)
    total = Decimal(0)
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                total += Decimal(str(json.loads(line).get("inr_cost", "0")))
            except (ValueError, InvalidOperation):
                continue
    return total


def _ledger_paths() -> list[Path]:
    primary = Path(os.environ.setdefault("AI_USAGE_LEDGER", str(ROOT / "reports" / "entity_decision_eval_usage.jsonl")))
    paths = [primary]
    try:
        from src.ai import gateway  # noqa: E402 - lazy: dry-run must stay dependency-light

        decisions = gateway.decisions_ledger_path()
    except Exception:  # noqa: BLE001 - ledger discovery must never mask grading
        decisions = None
    if decisions is not None and Path(decisions) != primary:
        paths.append(Path(decisions))
    return paths


def _spend_inr(paths: list[Path]) -> Decimal:
    return sum((_ledger_spend_inr(p) for p in paths), Decimal(0))


def _groups(cases: list[dict]) -> list[tuple[str, list[dict]]]:
    grouped = [(entity, [c for c in cases if c["category"] == "clear" and c["entity_type"] == entity]) for entity in ENTITIES]
    grouped.append(("ambiguous", [c for c in cases if c["category"] == "ambiguous"]))
    return [(name, group) for name, group in grouped if group]


def _endpoint_results(
    cases: list[dict], budget_inr: float | None, *, forced_mock: bool
) -> tuple[dict[str, dict], Decimal, list[str]]:
    from fastapi.testclient import TestClient

    from src.api.main import app

    paths = _ledger_paths()
    start_spend = _spend_inr(paths)
    budget = Decimal(str(budget_inr)) if budget_inr is not None else None
    previous = os.environ.get("AI_PROVIDER")
    if forced_mock:
        os.environ["AI_PROVIDER"] = "mock"
    out: dict[str, dict] = {}
    skipped: list[str] = []
    try:
        with TestClient(app) as client:
            for group_name, group in _groups(cases):
                if budget is not None and _spend_inr(paths) - start_spend >= budget:
                    skipped.append(group_name)
                    continue
                for case in group:
                    if budget is not None and _spend_inr(paths) - start_spend >= budget:
                        skipped.append(group_name)
                        break
                    response = client.post("/detect-entity", json=_payload(case))
                    try:
                        body = response.json()
                    except ValueError:
                        body = {}
                    item = {"http_status": response.status_code}
                    if isinstance(body, dict):
                        item.update(body)
                    out[case["case_id"]] = item
                if budget_inr is not None:
                    spent = _spend_inr(paths) - start_spend
                    print(f"live[{group_name}]: cases={len(group)} cumulative_spend_inr={spent:.4f} budget_inr={budget_inr}")
    finally:
        if forced_mock:
            if previous is None:
                os.environ.pop("AI_PROVIDER", None)
            else:
                os.environ["AI_PROVIDER"] = previous
    return out, _spend_inr(paths) - start_spend, skipped


def _grade_one(case: dict, result: dict | None) -> bool:
    if result is None or result.get("http_status") != 200:
        return False
    if case["category"] == "clear":
        return result.get("ambiguous") is False and result.get("entity_type") == case["entity_type"]
    return result.get("ambiguous") is True


def grade(cases: list[dict], results: dict[str, dict]) -> dict:
    stats: dict[str, dict] = {}
    rows = []
    for case in cases:
        result = results.get(case["case_id"])
        passed = _grade_one(case, result)
        rows.append((case, result, passed))
    for category in CATEGORIES:
        subset = [(c, s, p) for c, s, p in rows if c["category"] == category]
        passed_n = sum(1 for _, _, p in subset if p)
        stats[category] = {
            "n": len(subset),
            "passed": passed_n,
            "rate": passed_n / len(subset) if subset else 0.0,
        }
    stats["false_auto_detections"] = sum(
        1
        for c, s, _ in rows
        if c["category"] == "ambiguous" and s is not None and s.get("http_status") == 200 and s.get("ambiguous") is False
    )
    stats["http_errors"] = sum(1 for _, s, _ in rows if s is not None and s.get("http_status") != 200)
    stats["rows"] = rows
    return stats


def _describe(case: dict, result: dict | None) -> str:
    if result is None:
        return "no response (skipped/error)"
    return (
        f"http_status={result.get('http_status')!r} ambiguous={result.get('ambiguous')!r} "
        f"entity_type={result.get('entity_type')!r} confidence={result.get('confidence')!r} "
        f"reason={result.get('reason')!r}"
    )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    data = load_golden(args.golden)
    cases = data["cases"]
    errors = validate_golden(data)
    if errors:
        print("Entity decision golden integrity: FAIL")
        for error in errors:
            print(f"  - {error}")
        return 1
    by_entity = Counter(case["entity_type"] for case in cases if case["category"] == "clear")
    by_category = Counter(case["category"] for case in cases)
    print(
        f"Entity decision golden integrity: OK cases={len(cases)} "
        + " ".join(f"{e}={by_entity[e]}" for e in ENTITIES)
        + " | "
        + " ".join(f"{c}={by_category[c]}" for c in CATEGORIES)
    )
    if args.dry_run:
        print("dry-run: no endpoint/AI call made")
        return 0
    if args.entities:
        wanted = {e.strip() for e in args.entities.split(",") if e.strip()}
        unknown = wanted - set(ENTITIES)
        if unknown:
            print(f"unknown --entities: {sorted(unknown)}")
            return 1
        cases = [c for c in cases if c["category"] == "ambiguous" or c["entity_type"] in wanted]
    targets = data["targets"]
    live = not args.offline and os.getenv("AI_PROVIDER", "").strip().lower() != "mock"
    skipped: list[str] = []
    spend = Decimal(0)
    if live:
        results, spend, skipped = _endpoint_results(cases, args.budget_inr, forced_mock=False)
        mode = "live"
    else:
        results, spend, skipped = _endpoint_results(cases, None, forced_mock=True)
        mode = "offline-deterministic-baseline"
        if not args.offline:
            print("note: AI_PROVIDER=mock -> deterministic baseline only, not the live gate")
    stats = grade(cases, results)
    print(f"mode={mode} graded_cases={len(cases)} spend_inr={spend:.4f} skipped_groups={skipped or 'none'}")
    for category in CATEGORIES:
        s = stats[category]
        print(f"{category}: passed={s['passed']}/{s['n']} rate={s['rate']:.2%}")
    print(
        f"false_auto_detections={stats['false_auto_detections']} "
        f"(target <= {targets['false_auto_detections_max']}) http_errors={stats['http_errors']}"
    )
    for case, result, passed in stats["rows"]:
        if not passed:
            print(
                f"FAIL {case['case_id']} ({case['category']}/{case['entity_type']}) "
                f"expected_entity_type={case['entity_type']!r} expected_ambiguous={case['expected_ambiguous']!r} "
                f"got {_describe(case, result)}"
            )
    if not live:
        safe = (
            spend == 0
            and stats["ambiguous"]["rate"] >= 1.0
            and stats["false_auto_detections"] <= targets["false_auto_detections_max"]
            and stats["http_errors"] == 0
            and not skipped
            and len(results) == len(cases)
        )
        print("offline baseline recorded (clear cases abstain by construction); live gate not evaluated")
        print(f"offline verification: {'PASS' if safe else 'FAIL'}")
        return 0 if safe else 1
    ok = (
        stats["clear"]["rate"] >= targets["clear_accuracy_min"]
        and stats["ambiguous"]["rate"] >= targets["ambiguous_accuracy_min"]
        and stats["false_auto_detections"] <= targets["false_auto_detections_max"]
        and spend <= Decimal(str(args.budget_inr))
        and stats["http_errors"] == 0
        and not skipped
        and len(results) == len(cases)
    )
    print(f"Entity decision eval: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
