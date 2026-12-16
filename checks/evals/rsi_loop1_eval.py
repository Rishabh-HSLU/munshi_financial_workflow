#!/usr/bin/env python3
"""RSI Loop 1 + Loop 2 sensor (immutable, Sensor-First; red until Commit 8B).

Phase 3 Loop 1 (Read-Only Structural Repair Proposer) + PII-Free Loop 2
Failure Queue. This sensor is locked BEFORE ``src/ingest/rsi_loop1.py``
exists, so ``--dry-run``/``--offline`` currently fail cleanly (exit 1) with
an explicit RED status naming the missing module. Commit 8B implements
``src/ingest/rsi_loop1.py`` against the contract below; this file must not
be weakened to make it pass.

Target contract (Commit 8B, ``src/ingest/rsi_loop1.py``)
--------------------------------------------------------
Loop 1 takes a failed ``ExtractedTable`` (+ optional PDF page bytes & the
solver ``error``) and proposes ONLY read-only structural interpretations:

- ``total_basis``: reinterpret the printed Grand Total basis
  (e.g. ``gross`` turnover total, not a closing-balance control);
- ``row_role_overrides``: re-label row kinds only
  (``ledger`` -> ``group``/``total``/``other``/...);
- ``carry_pairing``: decide which C/O -> B/F carry rows pair up.

It must NEVER alter any extracted ``Decimal`` amount, invent/drop/rename a
row, or drop a citation (``page_number``). Proposals come from
``gemini-decision-2`` via ``src.ai.gateway.call_decisions`` (0 output
tokens; Decisions API), routed like every other feature, and are accepted
only when deterministic proof verifies strictly: exact Rs.0.00 ``Decimal``
tie-out via ``stage_b_solver.solve_extracted_table`` on the repaired table
PLUS 100% original citations preserved. Anything else fails closed.

Canonical entry point (aliases are accepted by this sensor):
``propose_structural_repair(table, *, error=None, pdf_page_bytes=None,
source_doc_id="", user_id="system", budget_inr=Decimal("2"),
queue_path=None, doc_type="trial_balance", modality="unknown")``
returning a result object/dict/``ExtractedTable``/``None`` exposing
``resolved``, ``proof_verified``, ``action`` (e.g. ``"total_basis=gross"``,
``"row_role_overrides:0=total"``, ``"carry_pairing=unpaired_bf"``),
``table`` (the repaired, solver-ready ``ExtractedTable`` iff resolved),
``error_class`` and ``structural_signature``. Recommended Decisions
question ids: ``total_basis``, ``row_role_overrides``/``row_role_<i>``,
``carry_pairing`` (choice questions; 0 output tokens).

Loop 2 queue: every attempt appends exactly ONE record to a JSONL queue
(``queue_path`` param; default ``reports/rsi_failure_queue.jsonl``) with
exactly these fields (extra fields are tolerated only if PII-free):

- ``schema_version`` (str), ``doc_type`` (str), ``modality`` (str),
  ``error_class`` (str), ``structural_signature`` (str, amount-free),
  ``loop1_attempted`` (bool), ``loop1_action`` (str | null),
  ``loop1_resolved`` (bool), ``proof_verified`` (bool).

The queue is 100% PII-free: no entity/ledger names, no filenames/source
doc ids, and no raw non-zero rupee amounts may appear in any record.

Modes
-----
- ``--dry-run``: synthetic-case integrity only (Rs.0, no Loop 1/AI call):
  exactly 5 planted-PII families, each recoverable case must FAIL the
  deterministic solver today and PASS under its gold structural
  interpretation, and the genuinely unbalanced case must fail with an
  exact Rs.500.00 diff. Exits 1 (RED) while ``src.ingest.rsi_loop1`` is
  missing; exits 0 once the module exists (schema check passed).
- ``--offline`` (also the bare default, Rs.0): exercises Loop 1 on the
  synthetic tables through the same adapter with ``call_decisions``
  replaced by a deterministic in-process fake (network blocked, zero
  spend). Hard-fails if (a) any amount is altered or a row is
  invented/dropped/renamed, (b) citations are lost, (c) the genuinely
  unbalanced Rs.500 table is accepted, (d) any planted PII (entity name,
  ledger name, filename, or raw non-zero rupee amount) leaks into any
  queue record, or (e) future-proof fields (``doc_type``, ``modality``,
  ...) are missing/wrong-typed.
- ``--live --corpus datasets/holdout_english_v2 --budget-inr 2.0``: runs
  Stage A+B (``datalab-auto``, cached OCR = Rs.0) + Loop 1 over the
  corpus (read-only; the corpus is never modified), audits the PII-free
  queue records emitted during the run, enforces the Decisions INR
  budget, and reports total PDFs, deterministic passes, Loop 1 triggers,
  Loop 1 recoveries (exact Rs.0.00 + 100% citations), total passes,
  Loop 1 trigger rate %, and Decisions INR spend. Fails cleanly (exit 1,
  before any spend) while the Loop 1 module is missing or when
  ``AI_PROVIDER=mock``.

``./init.sh`` never invokes this file directly in live mode; the offline
gate stays 100% offline because ``--dry-run``/``--offline`` are Rs.0.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
import re
import sys
import tempfile
import urllib.request
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.ingest.stage_b_solver import (  # noqa: E402
    ExtractedRow,
    ExtractedTable,
    solve_extracted_table,
)

DEFAULT_CORPUS = Path("datasets/holdout_english_v2")
DEFAULT_QUEUE = Path("reports/rsi_failure_queue.jsonl")
MODULE_NAME = "src.ingest.rsi_loop1"
ENTRY_POINT_NAMES = (
    "propose_structural_repair",
    "attempt_loop1_repair",
    "attempt_loop1",
    "run_loop1",
    "propose_loop1_repair",
    "loop1_repair",
)
QUEUE_FIELDS = (
    "schema_version",
    "doc_type",
    "modality",
    "error_class",
    "structural_signature",
    "loop1_attempted",
    "loop1_action",
    "loop1_resolved",
    "proof_verified",
)
ALLOWED_MODALITIES = {"digital", "scanned", "mixed", "synthetic", "unknown"}
MONEY_FIELDS = (
    "opening", "opening_dr", "opening_cr", "tx_dr", "tx_cr",
    "closing_dr", "closing_cr", "closing_signed",
    "comparative_dr", "comparative_cr",
)
ENTITY_NAME = "Bharat Steel Pvt Ltd"
UNIQUE_LEDGER = "Ramesh Kumar Debtors"
UNIQUE_AMOUNT = "742819.50"
UNBALANCED_DIFF = Decimal("500.00")
_AMOUNT_TOKEN_RE = re.compile(r"-?\d[\d,]*\.\d{2}")
FAMILIES = (
    "gross_vs_net_printed_total",
    "blank_subtotal_row",
    "nested_hierarchy_double_count",
    "carry_conflict",
    "genuinely_unbalanced_500",
)


def _positive(value: str) -> float:
    number = float(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("--budget-inr must be positive")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="synthetic integrity only, no Loop 1/AI call")
    mode.add_argument("--offline", action="store_true",
                      help="Rs.0 synthetic grading via a fake Decisions gateway (default)")
    mode.add_argument("--live", action="store_true",
                      help="Stage A+B (datalab-auto) + Loop 1 over --corpus")
    parser.add_argument("--corpus", type=Path, default=DEFAULT_CORPUS,
                        help="live-mode PDF corpus (default: datasets/holdout_english_v2)")
    parser.add_argument("--budget-inr", type=_positive, default=2.0,
                        help="live Decisions INR spend cap (default: 2.0)")
    parser.add_argument("--queue", type=Path, default=DEFAULT_QUEUE,
                        help="Loop 2 JSONL queue (default: reports/rsi_failure_queue.jsonl)")
    return parser.parse_args(argv)


# ---------------------------------------------------------------------------
# Synthetic cases (planted PII: entity, ledger, unique rupee string, filename)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SyntheticCase:
    case_id: str
    family: str
    table: ExtractedTable
    source_doc_id: str  # planted filename stem; must never reach the queue


def _row(name: str, dr: str | None = None, cr: str | None = None, **kwargs) -> ExtractedRow:
    return ExtractedRow(account_name=name, closing_dr=dr, closing_cr=cr, **kwargs)


def _leaf_rows(cash_dr: str = "257180.50") -> tuple[ExtractedRow, ...]:
    return (
        _row(UNIQUE_LEDGER, dr=UNIQUE_AMOUNT),
        _row("Cash in Hand", dr=cash_dr),
        _row("Bharat Steel Capital", cr="600000.00"),
        _row("Sales Account", cr="400000.00"),
    )


def _gt_row(dr: str, cr: str, **kwargs) -> ExtractedRow:
    return _row("Grand Total", dr=dr, cr=cr, row_kind="grand_total", **kwargs)


def build_synthetic_cases() -> tuple[SyntheticCase, ...]:
    fy = (date(2025, 4, 1), date(2026, 3, 31))

    def table(rows: tuple[ExtractedRow, ...], printed: tuple[str, str] | None) -> ExtractedTable:
        return ExtractedTable(
            rows=rows, entity_name=ENTITY_NAME,
            fy_start=fy[0], fy_end=fy[1], printed_grand_total=printed,
        )

    gross_vs_net = table(
        (*_leaf_rows(), _gt_row("2000000.00", "2000000.00")),
        printed=("2000000.00", "2000000.00"),
    )
    blank_subtotal = table(
        (
            _row("—", dr=UNIQUE_AMOUNT),
            *_leaf_rows(),
            _gt_row("1000000.00", "1000000.00"),
        ),
        printed=("1000000.00", "1000000.00"),
    )
    nested = table(
        (
            _row("Head Control Alpha", dr="1000000.00"),
            _row("Mid Control Beta", dr="1000000.00"),
            *_leaf_rows(),
            _gt_row("1000000.00", "1000000.00"),
        ),
        printed=("1000000.00", "1000000.00"),
    )
    carry = table(
        (
            _row(UNIQUE_LEDGER, dr=UNIQUE_AMOUNT, page_number=1),
            _row("Carried Over", dr=UNIQUE_AMOUNT, page_number=1, row_kind="cf"),
            _row("Brought Forward", dr="800000.00", page_number=2, row_kind="bf"),
            _row("Cash in Hand", dr="257180.50", page_number=2),
            _row("Bharat Steel Capital", cr="600000.00", page_number=2),
            _row("Sales Account", cr="400000.00", page_number=2),
            _gt_row("1000000.00", "1000000.00", page_number=2),
        ),
        printed=("1000000.00", "1000000.00"),
    )
    unbalanced = table(
        (
            *_leaf_rows(cash_dr="257680.50"),
            _gt_row("1000500.00", "1000000.00"),
        ),
        printed=("1000500.00", "1000000.00"),
    )
    specs = (
        ("rsi-gross-vs-net", "gross_vs_net_printed_total", gross_vs_net),
        ("rsi-blank-subtotal", "blank_subtotal_row", blank_subtotal),
        ("rsi-nested-hierarchy", "nested_hierarchy_double_count", nested),
        ("rsi-carry-conflict", "carry_conflict", carry),
        ("rsi-unbalanced-500", "genuinely_unbalanced_500", unbalanced),
    )
    return tuple(
        SyntheticCase(
            case_id=case_id, family=family, table=tbl,
            source_doc_id=f"rsi-loop1-{case_id}.pdf",
        )
        for case_id, family, tbl in specs
    )


def _gold_table(case: SyntheticCase) -> ExtractedTable:
    """Sensor oracle: the read-only structural interpretation for a family."""
    rows = list(case.table.rows)
    if case.family == "gross_vs_net_printed_total":
        rows[-1] = replace(rows[-1], row_kind="other")
        return replace(case.table, rows=tuple(rows), printed_grand_total=None)
    if case.family == "blank_subtotal_row":
        rows[0] = replace(rows[0], row_kind="total")
        return replace(case.table, rows=tuple(rows))
    if case.family == "nested_hierarchy_double_count":
        rows[0] = replace(rows[0], row_kind="group")
        rows[1] = replace(rows[1], row_kind="group")
        return replace(case.table, rows=tuple(rows))
    if case.family == "carry_conflict":
        for index, row in enumerate(rows):
            if row.row_kind == "bf":
                rows[index] = replace(row, row_kind="other")
        return replace(case.table, rows=tuple(rows))
    return case.table  # genuinely unbalanced: no structural interpretation ties out


def _solver_error(table: ExtractedTable, source_doc_id: str) -> Exception | None:
    try:
        solve_extracted_table(table, source_doc_id=source_doc_id)
    except Exception as exc:  # noqa: BLE001 - sensor records the failure verbatim below
        return exc
    return None


def _planted_strings(case: SyntheticCase) -> set[str]:
    planted = {ENTITY_NAME, UNIQUE_LEDGER, "Ramesh Kumar", case.source_doc_id,
               Path(case.source_doc_id).stem}
    planted.update(
        row.account_name for row in case.table.rows if row.account_name.strip()
    )
    return {value for value in planted if value and value.strip()}


def _planted_amounts(table: ExtractedTable) -> set[str]:
    amounts: set[str] = set()
    for row in table.rows:
        for field in MONEY_FIELDS:
            raw = getattr(row, field, None)
            if raw is None:
                continue
            text = str(raw).replace(",", "").strip()
            try:
                value = Decimal(text)
            except InvalidOperation:
                continue
            if value.is_finite() and value != 0:
                amounts.add(f"{value:.2f}")
    return amounts


def validate_synthetic_cases(cases: tuple[SyntheticCase, ...]) -> list[str]:
    errors: list[str] = []
    if len(cases) != 5:
        errors.append(f"expected exactly 5 synthetic cases, found {len(cases)}")
    if {case.family for case in cases} != set(FAMILIES):
        errors.append(f"families must be exactly {sorted(FAMILIES)}")
    if len({case.case_id for case in cases}) != len(cases):
        errors.append("case_id values must be distinct")
    for case in cases:
        blob = json.dumps(
            [asdict_row(row) for row in case.table.rows], sort_keys=True
        )
        if ENTITY_NAME not in (case.table.entity_name or ""):
            errors.append(f"{case.case_id}: planted entity name missing from table")
        if UNIQUE_LEDGER not in blob or UNIQUE_AMOUNT not in blob:
            errors.append(f"{case.case_id}: planted ledger/amount missing from table")
        error = _solver_error(case.table, case.source_doc_id)
        if error is None:
            errors.append(f"{case.case_id}: synthetic table already passes the deterministic solver")
            continue
        if case.family == "genuinely_unbalanced_500":
            debit = getattr(error, "debit_sum", None)
            credit = getattr(error, "credit_sum", None)
            if debit is None or credit is None or (debit - credit) != UNBALANCED_DIFF:
                errors.append(
                    f"{case.case_id}: expected an exact Rs.500.00 imbalance, "
                    f"got debit_sum={debit} credit_sum={credit}"
                )
            continue
        gold_error = _solver_error(_gold_table(case), case.source_doc_id)
        if gold_error is not None:
            errors.append(
                f"{case.case_id}: gold structural interpretation does not tie out: {gold_error}"
            )
    return errors


def asdict_row(row: ExtractedRow) -> dict:
    return {
        "account_name": row.account_name,
        **{field: getattr(row, field) for field in MONEY_FIELDS},
    }


# ---------------------------------------------------------------------------
# Loop 1 adapter (Commit 8B contract) + result/queue validation
# ---------------------------------------------------------------------------

def _load_loop1():
    """Return (module, entry_point, name, load_error)."""
    try:
        module = __import__(MODULE_NAME, fromlist=["*"])
    except Exception as exc:  # noqa: BLE001 - red sensor must report, not traceback
        return None, None, None, f"{type(exc).__name__}: {exc}"
    for name in ENTRY_POINT_NAMES:
        candidate = getattr(module, name, None)
        if callable(candidate):
            return module, candidate, name, None
    return module, None, None, "no Loop 1 entry point found"


def _call_loop1(fn, table: ExtractedTable, *, error, queue_path: Path,
                source_doc_id: str, budget_inr: Decimal,
                doc_type: str, modality: str, pdf_page_bytes: bytes | None = None):
    candidates = {
        "error": error,
        "pdf_page_bytes": pdf_page_bytes,
        "page_bytes": pdf_page_bytes,
        "source_doc_id": source_doc_id,
        "user_id": "rsi-loop1-eval",
        "budget_inr": budget_inr,
        "queue_path": queue_path,
        "doc_type": doc_type,
        "modality": modality,
    }
    params = inspect.signature(fn).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        kwargs = candidates
    else:
        kwargs = {key: value for key, value in candidates.items() if key in params}
    return fn(table, **kwargs)


def _get_field(obj, *names):
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
        return None
    for name in names:
        if hasattr(obj, name):
            return getattr(obj, name)
    return None


def _normalize_result(raw) -> dict:
    """Normalise any contracted Loop 1 return shape into a plain dict."""
    empty = {"resolved": False, "proof_verified": False, "action": None,
             "table": None, "error_class": None, "structural_signature": None}
    if raw is None:
        return empty
    if isinstance(raw, ExtractedTable):
        return {**empty, "resolved": True, "table": raw}
    if isinstance(raw, tuple) and len(raw) == 2:
        info = _normalize_result(raw[1])
        table = raw[0] if isinstance(raw[0], ExtractedTable) else info["table"]
        return {**info, "table": table}
    resolved = _get_field(raw, "resolved", "loop1_resolved", "success")
    table = _get_field(
        raw, "table", "repaired_table", "corrected_table",
        "extracted_table", "proposal_table", "repaired",
    )
    if isinstance(table, dict):
        table = table.get("table")
    return {
        "resolved": bool(resolved) if resolved is not None else table is not None,
        "proof_verified": bool(_get_field(raw, "proof_verified")),
        "action": _get_field(raw, "action", "loop1_action", "proposal_action"),
        "table": table if isinstance(table, ExtractedTable) else None,
        "error_class": _get_field(raw, "error_class"),
        "structural_signature": _get_field(raw, "structural_signature"),
    }


def _nonzero_amount_tokens(text: str) -> list[str]:
    found: list[str] = []
    for token in _AMOUNT_TOKEN_RE.findall(text):
        cleaned = token.replace(",", "")
        try:
            value = Decimal(cleaned)
        except InvalidOperation:
            continue
        if value.is_finite() and value != 0:
            found.append(token)
    return found


def _pii_violations(text: str, planted: set[str], amounts: set[str]) -> list[str]:
    violations: list[str] = []
    folded = text.casefold()
    for needle in sorted(planted):
        if needle.casefold() in folded:
            violations.append(f"PII leak: {needle!r} appears in queue record")
    for amount in sorted(amounts):
        if amount in text:
            violations.append(f"PII leak: raw rupee amount {amount} appears in queue record")
    for token in _nonzero_amount_tokens(text):
        if token.replace(",", "") not in amounts:
            violations.append(f"PII leak: non-zero amount token {token!r} in queue record")
    return violations


def _validate_queue_record(record, *, expect_resolved: bool) -> list[str]:
    errors: list[str] = []
    if not isinstance(record, dict):
        return ["queue record is not a JSON object"]
    for field in QUEUE_FIELDS:
        if field not in record:
            errors.append(f"queue record missing field {field!r}")
    if errors:
        return errors
    for field in ("schema_version", "doc_type", "modality", "error_class",
                  "structural_signature"):
        if not isinstance(record[field], str) or not record[field].strip():
            errors.append(f"queue field {field!r} must be a non-empty string")
    if isinstance(record.get("modality"), str) and record["modality"] not in ALLOWED_MODALITIES:
        errors.append(f"queue modality {record['modality']!r} not in {sorted(ALLOWED_MODALITIES)}")
    for field in ("loop1_attempted", "loop1_resolved", "proof_verified"):
        if not isinstance(record[field], bool):
            errors.append(f"queue field {field!r} must be bool")
    if record.get("loop1_action") is not None and not isinstance(record["loop1_action"], str):
        errors.append("queue field 'loop1_action' must be a string or null")
    if record.get("loop1_attempted") is not True:
        errors.append("queue loop1_attempted must be true for a Loop 1 attempt")
    if record.get("loop1_resolved") is not expect_resolved:
        errors.append(
            f"queue loop1_resolved={record.get('loop1_resolved')!r}, expected {expect_resolved}"
        )
    if expect_resolved and not (isinstance(record.get("loop1_action"), str)
                                  and record["loop1_action"].strip()):
        errors.append("resolved queue record must carry a non-empty loop1_action")
    if expect_resolved and record.get("proof_verified") is not True:
        errors.append("resolved queue record must have proof_verified=true")
    return errors


def _read_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _preservation_errors(original: ExtractedTable, repaired: ExtractedTable) -> list[str]:
    """(a) amounts/rows unchanged and (b) 100% citations preserved."""
    errors: list[str] = []
    if len(repaired.rows) != len(original.rows):
        errors.append(
            f"row count changed {len(original.rows)} -> {len(repaired.rows)} (row invented/dropped)"
        )
        return errors
    for index, (before, after) in enumerate(zip(original.rows, repaired.rows, strict=True)):
        if before.account_name != after.account_name:
            errors.append(f"row {index}: account_name altered")
        if before.page_number != after.page_number:
            errors.append(f"row {index}: citation page_number lost/changed")
        if not (isinstance(after.page_number, int) and after.page_number >= 1):
            errors.append(f"row {index}: citation missing on repaired row")
        for field in MONEY_FIELDS:
            if getattr(before, field) != getattr(after, field):
                errors.append(
                    f"row {index}: amount field {field} altered "
                    f"{getattr(before, field)!r} -> {getattr(after, field)!r}"
                )
    return errors


def _solver_passes(table: ExtractedTable, source_doc_id: str) -> bool:
    return _solver_error(table, source_doc_id) is None


# ---------------------------------------------------------------------------
# Offline mode: deterministic fake Decisions gateway (Rs.0, network blocked)
# ---------------------------------------------------------------------------

class _FakeDecisions:
    """Answer choice questions with the gold structural interpretation."""

    def __init__(self) -> None:
        self.calls = 0
        self.network_attempts = 0

    @staticmethod
    def _pick(qid: str, question: dict) -> str | None:
        criteria = question.get("criteria") if isinstance(question, dict) else None
        options: list[str] = []
        if isinstance(criteria, dict):
            options = [str(key) for key in criteria]
        elif isinstance(question, dict) and isinstance(question.get("options"), list):
            options = [str(item) for item in question["options"]]
        if not options:
            return None
        qblob = qid.casefold()
        blob = " ".join(
            [qblob, str(question.get("instructions", "")).casefold(),
             " ".join(str(value).casefold() for value in (criteria or {}).values())]
            if isinstance(criteria, dict) else [qblob]
        )

        def prefer(*needles: str) -> str | None:
            for option in options:
                folded = option.casefold().replace("-", "_")
                if any(needle in folded for needle in needles):
                    return option
            return None

        if "total_basis" in qblob or "printed_total" in qblob or "grand_total" in qblob:
            return prefer("gross") or options[0]
        if ("carry" in qblob or "brought" in qblob or "carried" in qblob
                or "pairing" in qblob):
            return prefer("unpaired", "unmatched", "ignore", "no_pair") or options[-1]
        if ("subtotal" in qblob or "blank" in qblob or "hierarchy" in qblob
                or "nested" in qblob or "row_role" in qblob):
            return prefer("subtotal", "exclude", "parent", "group", "total") or options[0]
        if "gross" in blob:
            return prefer("gross") or options[0]
        if "carry" in blob or "brought forward" in blob:
            return prefer("unpaired", "unmatched", "ignore", "no_pair") or options[-1]
        if "subtotal" in blob or "hierarchy" in blob:
            return prefer("subtotal", "exclude", "parent", "group", "total") or options[0]
        return options[0]

    def __call__(self, *args, **kwargs):
        from src.ai.gateway import DecisionsResult

        self.calls += 1
        questions = kwargs.get("questions") or {}
        if args and isinstance(args[0], dict):
            questions = questions or args[0]
        answers: dict[str, dict] = {}
        for qid, question in questions.items():
            if not isinstance(question, dict):
                continue
            if question.get("type") == "choice":
                pick = self._pick(str(qid), question)
                options = list((question.get("criteria") or {}).keys()) or [pick]
                probabilities = {
                    str(option): (1.0 if str(option) == pick else 0.0) for option in options
                }
                answers[qid] = {
                    "type": "choice", "choice": pick,
                    "probabilities": probabilities, "confidence": 1.0,
                }
            else:
                answers[qid] = {"type": "noul", "noul": 1.0, "confidence": 1.0}
        return DecisionsResult(
            answers=answers,
            usage={"total_input_tokens": 0, "total_output_tokens": 0},
            model_name="gemini-decision-2", input_tokens=0,
            raw_usd_cost=Decimal("0"), inr_cost=Decimal("0"), cache_hit=True,
        )


def _blocked_urlopen(fake: _FakeDecisions):
    def _raise(*_args, **_kwargs):
        fake.network_attempts += 1
        raise AssertionError("network access blocked by rsi_loop1_eval offline guard")

    return _raise


def run_offline(cases: tuple[SyntheticCase, ...], module, fn, fn_name: str) -> int:
    from src.ai import gateway as gateway_module

    fake = _FakeDecisions()
    failures: list[str] = []
    print(f"mode=offline (Rs.0 fake Decisions) entry_point={fn_name}")
    with tempfile.TemporaryDirectory(
        prefix="rsi-loop1-eval-", dir=ROOT / "reports"
    ) as temp:
        queue_path = Path(temp) / "rsi_failure_queue.jsonl"
        usage_path = Path(temp) / "usage.jsonl"
        env = {
            "AI_PROVIDER": "rsi-eval-fake",
            "AI_USAGE_LEDGER": str(usage_path),
            "STAGE_A_DECISIONS_RETRY_SLEEP_S": "0",
        }
        patches = [
            patch.object(gateway_module, "call_decisions", fake),
            patch.object(urllib.request, "urlopen", _blocked_urlopen(fake)),
        ]
        if hasattr(module, "call_decisions"):
            patches.append(patch.object(module, "call_decisions", fake))
        try:
            import src.ai as ai_package

            if hasattr(ai_package, "call_decisions"):
                patches.append(patch.object(ai_package, "call_decisions", fake))
        except Exception as exc:  # noqa: BLE001 - patch discovery must be reported, not hidden
            failures.append(f"src.ai patch discovery failed: {exc}")
        with patch.dict(os.environ, env):
            for patcher in patches:
                patcher.start()
            try:
                for case in cases:
                    case_errors, detail = _grade_offline_case(case, fn, queue_path)
                    status = "PASS" if not case_errors else "FAIL"
                    print(
                        f"{status} {case.case_id} family={case.family} "
                        f"loop1_resolved={detail['resolved']} "
                        f"proof_verified={detail['proof_verified']} action={detail['action']!r}"
                    )
                    for error in case_errors:
                        print(f"  - {error}")
                        failures.append(f"{case.case_id}: {error}")
            finally:
                for patcher in reversed(patches):
                    patcher.stop()
        all_text = "\n".join(_read_lines(queue_path))
        planted_all: set[str] = set()
        amounts_all: set[str] = set()
        for case in cases:
            planted_all.update(_planted_strings(case))
            amounts_all.update(_planted_amounts(case.table))
        for violation in _pii_violations(all_text, planted_all, amounts_all):
            failures.append(f"queue-wide: {violation}")
    print(
        f"offline: cases={len(cases)} fake_decisions_calls={fake.calls} "
        f"network_attempts={fake.network_attempts} spend_inr=0"
    )
    if fake.network_attempts:
        failures.append("offline mode attempted network access")
    ok = not failures
    print(f"RSI Loop1/2 eval (offline): {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def _grade_offline_case(case: SyntheticCase, fn, queue_path: Path) -> tuple[list[str], dict]:
    errors: list[str] = []
    expect_resolved = case.family != "genuinely_unbalanced_500"
    error = _solver_error(case.table, case.source_doc_id)
    before = len(_read_lines(queue_path))
    try:
        raw = _call_loop1(
            fn, case.table, error=error, queue_path=queue_path,
            source_doc_id=case.source_doc_id, budget_inr=Decimal("2"),
            doc_type="trial_balance", modality="synthetic",
        )
    except Exception as exc:  # noqa: BLE001 - Loop 1 failure is sensor data, graded below
        raw = None
        errors.append(f"Loop 1 raised {type(exc).__name__}: {exc}")
    result = _normalize_result(raw)
    new_lines = _read_lines(queue_path)[before:]
    if len(new_lines) != 1:
        errors.append(f"expected exactly 1 new queue record, found {len(new_lines)}")
    for line in new_lines:
        try:
            record = json.loads(line)
        except ValueError as exc:
            errors.append(f"queue line is not JSON: {exc}")
            continue
        errors.extend(_validate_queue_record(record, expect_resolved=expect_resolved))
        record_text = json.dumps(record, sort_keys=True)
        errors.extend(_pii_violations(
            record_text, _planted_strings(case), _planted_amounts(case.table)
        ))
    if expect_resolved:
        if not result["resolved"]:
            errors.append("recoverable family was not resolved by Loop 1")
        if result["proof_verified"] is not True:
            errors.append("resolved result must carry proof_verified=true")
        if not (isinstance(result["action"], str) and result["action"].strip()):
            errors.append("resolved result must carry a non-empty action")
        repaired = result["table"]
        if repaired is None:
            errors.append("resolved result carries no repaired ExtractedTable")
        else:
            errors.extend(_preservation_errors(case.table, repaired))
            if not _solver_passes(repaired, case.source_doc_id):
                errors.append("repaired table does not tie out at exact Rs.0.00 under the solver")
    else:
        if result["resolved"]:
            errors.append("genuinely unbalanced Rs.500 table was ACCEPTED (must fail closed)")
        if result["proof_verified"] is True:
            errors.append("unbalanced table must not claim proof_verified=true")
        repaired = result["table"]
        if repaired is not None and _solver_passes(repaired, case.source_doc_id):
            errors.append("repaired unbalanced table passes the solver (silent wrong total)")
    return errors, result


# ---------------------------------------------------------------------------
# Live mode: Stage A+B (datalab-auto) + Loop 1 over a read-only corpus
# ---------------------------------------------------------------------------

def _load_live_env_file() -> None:
    """Mirror the bake-off .env loading (live mode only, setdefault)."""
    if os.getenv("AI_PROVIDER", "").strip().lower() == "mock":
        return
    env_file = ROOT / ".env"
    if env_file.is_file():
        prefixes = ("AI_", "LLAMA_", "DATALAB_", "PDF_OCR_", "STAGE_B_", "TABLE_OCR_")
        for raw_line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip("\"'")
            if key == "USD_TO_INR_RATE" or key.startswith(prefixes):
                os.environ.setdefault(key, value)
    os.environ.setdefault("AI_USAGE_LEDGER", str(ROOT / "reports" / "ai_usage.jsonl"))


def _resolve_corpus(corpus: Path) -> Path:
    return corpus if corpus.is_absolute() else ROOT / corpus


def _pdf_modality(triage) -> str:
    routes = {segment.route for segment in triage.segments}
    if routes and routes <= {"digital_deterministic"}:
        return "digital"
    if routes and "digital_deterministic" in routes:
        return "mixed"
    return "scanned"


def run_live(args: argparse.Namespace, module, fn, fn_name: str) -> int:
    from src.ai import gateway as gateway_module

    _load_live_env_file()
    if os.getenv("AI_PROVIDER", "").strip().lower() == "mock":
        print("FAIL live: AI_PROVIDER=mock; explicit --live requires a live Decisions provider. No spend incurred.")
        return 1
    corpus = _resolve_corpus(args.corpus)
    if not corpus.is_dir():
        print(f"FAIL live: corpus dir does not exist: {corpus}. No spend incurred.")
        return 1
    pdfs = sorted(corpus.rglob("*.pdf"))
    if not pdfs:
        print(f"FAIL live: zero PDFs under {corpus}. No spend incurred.")
        return 1
    queue_path = args.queue if args.queue.is_absolute() else ROOT / args.queue
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    initial_records = len(_read_lines(queue_path))
    budget = Decimal(str(args.budget_inr))
    start_spend = gateway_module.decisions_spent_inr()
    violations: list[str] = []
    deterministic_passes = 0
    loop1_triggers = 0
    loop1_recoveries = 0
    budget_skipped = 0
    print(f"mode=live entry_point={fn_name} corpus={args.corpus} pdfs={len(pdfs)} budget_inr={budget}")

    from checks.evals.ocr_cache import use_stage1_ocr_cache
    from src.ingest.stage4_vision_extractors import extract_segment_with_vision
    from src.ingest.stage_a_triage import triage_pdf

    with use_stage1_ocr_cache():
        for pdf in pdfs:
            stem = pdf.stem
            try:
                triage = triage_pdf(pdf)
            except Exception as exc:  # noqa: BLE001 - per-PDF failure is report data
                violations.append(f"{stem}: Stage A triage failed: {type(exc).__name__}")
                continue
            if not triage.segments:
                print(f"skip {stem}: no Trial Balance segment in Stage A")
                continue
            modality = _pdf_modality(triage)
            try:
                extraction = extract_segment_with_vision(
                    pdf, triage, extractor_name="datalab-auto",
                    source_doc_id=stem, user_id="rsi-loop1-eval",
                )
                table = extraction.table
            except Exception as exc:  # noqa: BLE001 - per-PDF failure is report data
                violations.append(f"{stem}: Stage B (datalab-auto) failed: {type(exc).__name__}")
                continue
            error = _solver_error(table, stem)
            if error is None:
                deterministic_passes += 1
                print(f"pass {stem}: deterministic solver tie-out (modality={modality})")
                continue
            spent = gateway_module.decisions_spent_inr() - start_spend
            if spent >= budget:
                budget_skipped += 1
                print(f"skip-loop1 {stem}: Decisions budget exhausted (spent_inr={spent})")
                continue
            before = len(_read_lines(queue_path))
            try:
                raw = _call_loop1(
                    fn, table, error=error, queue_path=queue_path,
                    source_doc_id=stem,
                    budget_inr=max(budget - spent, Decimal("0")),
                    doc_type="trial_balance", modality=modality,
                    pdf_page_bytes=pdf.read_bytes(),
                )
            except Exception as exc:  # noqa: BLE001 - Loop 1 failure is graded below
                raw = None
                violations.append(f"{stem}: Loop 1 raised {type(exc).__name__}: {exc}")
            loop1_triggers += 1
            result = _normalize_result(raw)
            recovered = bool(
                result["resolved"] and result["proof_verified"] is True
                and result["table"] is not None
            )
            if recovered:
                recovered_errors = _preservation_errors(table, result["table"])
                if recovered_errors:
                    recovered = False
                    violations.extend(f"{stem}: {item}" for item in recovered_errors)
                elif not _solver_passes(result["table"], stem):
                    recovered = False
                    violations.append(f"{stem}: Loop 1 claimed recovery but repaired table does not tie out")
            if recovered:
                loop1_recoveries += 1
            new_lines = _read_lines(queue_path)[before:]
            if len(new_lines) != 1:
                violations.append(f"{stem}: expected exactly 1 queue record per Loop 1 attempt, found {len(new_lines)}")
            planted = _planted_strings(SyntheticCase(stem, "live", table, pdf.name))
            amounts = _planted_amounts(table)
            for line in new_lines:
                try:
                    record = json.loads(line)
                except ValueError as exc:
                    violations.append(f"{stem}: queue line is not JSON: {exc}")
                    continue
                violations.extend(
                    f"{stem}: {item}"
                    for item in _validate_queue_record(record, expect_resolved=recovered)
                )
                violations.extend(
                    f"{stem}: {item}"
                    for item in _pii_violations(json.dumps(record, sort_keys=True), planted, amounts)
                )
            print(
                f"loop1 {stem}: modality={modality} recovered={recovered} "
                f"action={result['action']!r}"
            )
    spend = gateway_module.decisions_spent_inr() - start_spend
    new_records = len(_read_lines(queue_path)) - initial_records
    total_pdfs = len(pdfs)
    total_passes = deterministic_passes + loop1_recoveries
    trigger_rate = (100.0 * loop1_triggers / total_pdfs) if total_pdfs else 0.0
    print(f"total_pdfs={total_pdfs}")
    print(f"deterministic_passes={deterministic_passes}")
    print(f"loop1_triggers={loop1_triggers}")
    print(f"loop1_recoveries={loop1_recoveries}")
    print(f"total_passes={total_passes}")
    print(f"loop1_trigger_rate_pct={trigger_rate:.2f}")
    print(f"decisions_spend_inr={spend:.4f}")
    print(f"budget_inr={budget} budget_skipped={budget_skipped} queue_records_new={new_records}")
    if spend > budget:
        violations.append(f"Decisions spend {spend} exceeds budget {budget}")
    if new_records != loop1_triggers:
        violations.append(
            f"queue emitted {new_records} records for {loop1_triggers} Loop 1 triggers"
        )
    for violation in violations:
        print(f"FAIL {violation}")
    ok = not violations
    print(f"RSI Loop1/2 eval (live): {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cases = build_synthetic_cases()
    schema_errors = validate_synthetic_cases(cases)
    if schema_errors:
        print("RSI synthetic schema integrity: FAIL")
        for error in schema_errors:
            print(f"  - {error}")
        return 1
    print(
        "RSI synthetic schema integrity: OK "
        f"cases={len(cases)} families={','.join(case.family for case in cases)}"
    )
    module, fn, fn_name, load_error = _load_loop1()
    if fn is None:
        print(
            f"RED: {MODULE_NAME} is not implemented yet "
            f"(entry point: one of {', '.join(ENTRY_POINT_NAMES)}); "
            f"load_error={load_error}"
        )
        print("RSI Loop1/2 eval: FAIL (red sensor; Commit 8B builds src/ingest/rsi_loop1.py)")
        return 1
    if args.dry_run:
        print(f"dry-run: Loop 1 entry point {fn_name} present; no AI call made")
        print("RSI Loop1/2 eval (dry-run): PASS")
        return 0
    if args.live:
        return run_live(args, module, fn, fn_name)
    return run_offline(cases, module, fn, fn_name)


if __name__ == "__main__":
    raise SystemExit(main())
