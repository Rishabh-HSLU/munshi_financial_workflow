"""Phase 3 Loop 1: read-only structural repair proposer + Loop 2 failure queue.

Loop 1 receives a failed ``ExtractedTable`` and proposes ONLY structural
reinterpretations -- ``total_basis``, ``row_role_overrides`` and
``carry_pairing`` -- never altering an amount, a name, or a page citation.
Proposals are classified by ``gemini-decision-2`` via
``src.ai.gateway.call_decisions`` (0 output tokens, feature ``RSI_LOOP1``);
a proposal is accepted only when the deterministic solver proves an exact
Rs.0.00 ``Decimal`` tie-out on the reinterpreted table with every original
amount and citation preserved. Anything else fails closed.

Every attempt appends exactly one PII-free JSONL record to the Loop 2 queue:
no ledger/entity names, no filenames, and no raw rupee amounts.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
import importlib
import json
from pathlib import Path
import re
from typing import Any

from src.engine.suspense_validator import OpeningDifferenceError
from src.ingest.stage_b_solver import (
    ExtractedRow,
    ExtractedTable,
    StageBSolverError,
    TruncatedTrialBalanceError,
    parse_decimal_cell,
    solve_extracted_table,
)

__all__ = [
    "Loop1Result",
    "QUEUE_SCHEMA_VERSION",
    "attempt_loop1_repair",
    "propose_structural_repair",
]

QUEUE_SCHEMA_VERSION = "rsi-failure-queue-v1"
_DECISIONS_SCHEMA_VERSION = "rsi-loop1-structural-v1"
_ALLOWED_MODALITIES = frozenset({"digital", "scanned", "mixed", "synthetic", "unknown"})
_MONEY_FIELDS = (
    "opening", "opening_dr", "opening_cr", "tx_dr", "tx_cr",
    "closing_dr", "closing_cr", "closing_signed",
    "comparative_dr", "comparative_cr",
)
_MAX_DECISIONS_SUSPECTS = 12
_MAX_PAIR_COMBOS = 600
_TOTAL_BASIS_KEYS = frozenset({"gross", "net", "keep_printed"})
_CARRY_PAIRING_KEYS = frozenset({"paired", "unpaired_bf"})
_ROW_ROLE_KEYS = frozenset({"keep", "group", "total", "other"})

_BROUGHT_FORWARD_RE = re.compile(r"\b(?:brought\s+forward|b\s*/\s*f|b\s*/\s*o)\b", re.I)
_CARRIED_FORWARD_RE = re.compile(
    r"\b(?:carried\s*(?:forward|over)|c\s*/\s*f|c\s*/\s*o|page\s+total|continued|contd\.?)\b",
    re.I,
)
_GRAND_TOTAL_RE = re.compile(r"\b(?:grand\s*t[oa]{2}tl|grand\s*total|over\s*all\s*total)\b", re.I)
_TOTAL_LABEL_RE = re.compile(
    r"^\s*t[oa]{2}tl(?:\s+(?:debit|credit|dr|cr|closing|balance|balances|amount|rs\.?|inr))?\s*:?\s*$|"
    r"^\s*total(?:\s+(?:debit|credit|dr|cr|closing|balance|balances|amount|rs\.?|inr))?(?:\s*\([^)]+\))?\s*:?\s*$",
    re.I,
)
_OPENING_DIFF_RE = re.compile(
    r"\bdifference\s+in\s+opening\s+balances?\b|"
    r"\b(?:diff\.?|difference)\s+in\s+opening\b|\bopening\s+(?:balance\s+)?(?:diff\.?|difference)\b",
    re.I,
)
_AMOUNT_TOKEN_RE = re.compile(r"-?\d[\d,]*\.\d{2}")
_DASH_NAMES = frozenset({"", "-", "–", "—", "nil", "n/a", "na", "null", "none", "..", "..."})
_TALLY_GROUP_NAMES = frozenset({
    "branch/divisions", "branch / divisions", "capital account", "current assets",
    "current liabilities", "direct expenses", "direct incomes", "fixed assets",
    "indirect expenses", "indirect incomes", "investments", "loans (liability)",
    "misc. expenses (asset)", "purchase accounts", "sales accounts", "suspense a/c",
    "bank accounts", "bank od a/c", "bank occ a/c", "cash-in-hand", "deposits (asset)",
    "duties & taxes", "loans & advances (asset)", "provisions", "reserves & surplus",
    "secured loans", "stock-in-hand", "sundry creditors", "sundry debtors",
    "unsecured loans", "sales",
})


@dataclass(frozen=True)
class Loop1Result:
    """Outcome of one Loop 1 attempt (sensor contract surface)."""

    resolved: bool
    proof_verified: bool
    action: str | None
    table: ExtractedTable | None
    error_class: str
    structural_signature: str

    @property
    def loop1_resolved(self) -> bool:
        return self.resolved

    @property
    def loop1_action(self) -> str | None:
        return self.action


@dataclass
class _Suspects:
    blank: tuple[int, ...] = ()
    bf: tuple[int, ...] = ()
    cf: tuple[int, ...] = ()
    grand_total: tuple[int, ...] = ()
    bold_or_group: tuple[int, ...] = ()
    total_label: tuple[int, ...] = ()
    duplicate_parent: tuple[int, ...] = ()

    def union(self) -> tuple[int, ...]:
        seen: tuple[int, ...] = ()
        for group in (self.blank, self.bf, self.cf, self.grand_total,
                      self.bold_or_group, self.total_label, self.duplicate_parent):
            for index in group:
                if index not in seen:
                    seen += (index,)
        return seen


def _is_placeholder_name(name: str) -> bool:
    text = " ".join((name or "").split()).strip()
    if text.casefold() in _DASH_NAMES:
        return True
    return not any(ch.isalnum() for ch in text)


def _label_class(row: ExtractedRow) -> str:
    name = " ".join((row.account_name or "").split()).strip()
    if _is_placeholder_name(name):
        return "PLACEHOLDER"
    folded = name.casefold()
    if _BROUGHT_FORWARD_RE.search(name):
        return "BROUGHT_FORWARD"
    if _CARRIED_FORWARD_RE.search(name):
        return "CARRIED_FORWARD"
    if _GRAND_TOTAL_RE.search(name):
        return "GRAND_TOTAL"
    if _TOTAL_LABEL_RE.match(name):
        return "TOTAL_LABEL"
    if folded in _TALLY_GROUP_NAMES:
        return "TALLY_GROUP"
    return "PLAIN"


def _closing_side_amount(row: ExtractedRow) -> tuple[str, Decimal] | None:
    """Return (side, magnitude) for a single-sided closing cell, else None."""
    try:
        dr_val, dr_side, dr_blank = parse_decimal_cell(row.closing_dr, expected_side="dr")
        cr_val, cr_side, cr_blank = parse_decimal_cell(row.closing_cr, expected_side="cr")
    except StageBSolverError:
        return None
    dr_mag = Decimal("0") if dr_blank else abs(dr_val)
    cr_mag = Decimal("0") if cr_blank else abs(cr_val)
    if dr_mag > 0 and cr_mag == 0 and dr_side in (None, "dr"):
        return "dr", dr_mag
    if cr_mag > 0 and dr_mag == 0 and cr_side in (None, "cr"):
        return "cr", cr_mag
    if dr_mag == 0 and cr_mag == 0 and row.closing_signed:
        try:
            val, side, blank = parse_decimal_cell(row.closing_signed)
        except StageBSolverError:
            return None
        if not blank and side in ("dr", "cr") and val != 0:
            return side, abs(val)
    return None


def _duplicate_parents(table: ExtractedTable) -> tuple[int, ...]:
    """Rows whose single-sided amount equals the sum of the next same-side rows."""
    parsed = [_closing_side_amount(row) for row in table.rows]
    found: list[int] = []
    for index, row in enumerate(table.rows):
        if row.row_kind in ("header", "other", "bf", "cf", "total", "grand_total"):
            continue
        current = parsed[index]
        if current is None:
            continue
        side, amount = current
        if amount <= 0:
            continue
        cumulative = Decimal("0")
        for following in parsed[index + 1:]:
            if following is None:
                continue
            next_side, next_amount = following
            if next_side != side:
                break
            cumulative += next_amount
            if cumulative == amount:
                found.append(index)
                break
            if cumulative > amount:
                break
    return tuple(found)


def _find_suspects(table: ExtractedTable) -> _Suspects:
    blank: list[int] = []
    bf: list[int] = []
    cf: list[int] = []
    grand_total: list[int] = []
    bold_or_group: list[int] = []
    total_label: list[int] = []
    for index, row in enumerate(table.rows):
        label = _label_class(row)
        if _is_placeholder_name(row.account_name or ""):
            blank.append(index)
        if row.row_kind == "bf" or label == "BROUGHT_FORWARD":
            bf.append(index)
        elif row.row_kind == "cf" or label == "CARRIED_FORWARD":
            cf.append(index)
        if row.row_kind == "grand_total" or label == "GRAND_TOTAL":
            grand_total.append(index)
        if row.row_kind == "total" or (label == "TOTAL_LABEL" and row.row_kind not in ("header", "other")):
            total_label.append(index)
        if (
            row.is_bold
            or row.row_kind == "group"
            or label == "TALLY_GROUP"
        ) and row.row_kind not in ("header", "other"):
            bold_or_group.append(index)
    return _Suspects(
        blank=tuple(blank),
        bf=tuple(bf),
        cf=tuple(cf),
        grand_total=tuple(grand_total),
        bold_or_group=tuple(bold_or_group),
        total_label=tuple(total_label),
        duplicate_parent=_duplicate_parents(table),
    )


def _structural_signature(table: ExtractedTable, suspects: _Suspects) -> str:
    counts: dict[str, int] = {}
    for row in table.rows:
        counts[row.row_kind] = counts.get(row.row_kind, 0) + 1
    kinds = ",".join(f"{kind}:{counts[kind]}" for kind in sorted(counts))
    return (
        f"rows={len(table.rows)};suspects={len(suspects.union())};"
        f"blank={len(suspects.blank)};bf={len(suspects.bf)};cf={len(suspects.cf)};"
        f"gt={len(suspects.grand_total)};bold_group={len(suspects.bold_or_group)};"
        f"total_label={len(suspects.total_label)};dup_parent={len(suspects.duplicate_parent)};"
        f"kinds={kinds}"
    )


def _default_queue_path() -> Path:
    return Path(__file__).resolve().parents[2] / "reports" / "rsi_failure_queue.jsonl"


def _pii_guard_text(table: ExtractedTable, source_doc_id: str) -> list[str]:
    needles: list[str] = []
    if table.entity_name:
        needles.append(table.entity_name)
    if source_doc_id:
        needles.append(source_doc_id)
        needles.append(Path(source_doc_id).stem)
    for row in table.rows:
        if row.account_name and row.account_name.strip():
            needles.append(row.account_name.strip())
    return [needle for needle in needles if needle and len(needle) >= 3]


def _sanitize_record(record: dict[str, Any], table: ExtractedTable, source_doc_id: str) -> dict[str, Any]:
    """Fail-closed PII guard: strip anything that could carry names or amounts."""
    text = json.dumps(record, sort_keys=True)
    folded = text.casefold()
    violated = any(needle.casefold() in folded for needle in _pii_guard_text(table, source_doc_id))
    if not violated:
        for token in _AMOUNT_TOKEN_RE.findall(text):
            try:
                value = Decimal(token.replace(",", ""))
            except InvalidOperation:
                continue
            if value.is_finite() and value != 0:
                violated = True
                break
    if violated:
        record["structural_signature"] = f"rows={len(table.rows)}"
        if record.get("loop1_action"):
            record["loop1_action"] = "structural_repair"
    return record


def _emit_record(
    *,
    queue_path: Path,
    doc_type: str,
    modality: str,
    error_class: str,
    signature: str,
    action: str | None,
    resolved: bool,
    proof_verified: bool,
    table: ExtractedTable,
    source_doc_id: str,
) -> None:
    safe_modality = modality if modality in _ALLOWED_MODALITIES else "unknown"
    record: dict[str, Any] = {
        "schema_version": QUEUE_SCHEMA_VERSION,
        "doc_type": doc_type or "trial_balance",
        "modality": safe_modality,
        "error_class": error_class or "StageBSolverError",
        "structural_signature": signature,
        "loop1_attempted": True,
        "loop1_action": action,
        "loop1_resolved": bool(resolved),
        "proof_verified": bool(proof_verified),
    }
    record = _sanitize_record(record, table, source_doc_id)
    try:
        queue_path.parent.mkdir(parents=True, exist_ok=True)
        with queue_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError:
        pass


def _apply_overrides(
    table: ExtractedTable,
    overrides: dict[int, str],
    *,
    clear_printed: bool,
) -> ExtractedTable:
    rows = tuple(
        replace(row, row_kind=overrides[index]) if index in overrides else row  # type: ignore[arg-type]
        for index, row in enumerate(table.rows)
    )
    return replace(
        table,
        rows=rows,
        printed_grand_total=None if clear_printed else table.printed_grand_total,
    )


def _preservation_ok(original: ExtractedTable, repaired: ExtractedTable) -> bool:
    if len(repaired.rows) != len(original.rows):
        return False
    if repaired.printed_grand_total not in (original.printed_grand_total, None):
        return False
    for before, after in zip(original.rows, repaired.rows, strict=True):
        if before.account_name != after.account_name:
            return False
        if before.page_number != after.page_number:
            return False
        for field in _MONEY_FIELDS:
            if getattr(before, field) != getattr(after, field):
                return False
    return True


def _verified(original: ExtractedTable, repaired: ExtractedTable, source_doc_id: str) -> bool:
    if not _preservation_ok(original, repaired):
        return False
    try:
        solve_extracted_table(repaired, source_doc_id=source_doc_id or "rsi-loop1")
    except Exception:  # noqa: BLE001 - any solver rejection means fail closed
        return False
    return True


def _derive_action(
    original: ExtractedTable,
    repaired: ExtractedTable,
    suspects: _Suspects,
) -> str:
    parts: list[str] = []
    changed = {
        index: repaired.rows[index].row_kind
        for index in range(len(original.rows))
        if repaired.rows[index].row_kind != original.rows[index].row_kind
    }
    printed_cleared = (
        original.printed_grand_total is not None and repaired.printed_grand_total is None
    )
    gt_indices = set(suspects.grand_total)
    gt_demoted = {index for index in gt_indices if changed.get(index) == "other"}
    if gt_demoted or printed_cleared:
        parts.append("total_basis=gross")
    bf_indices = set(suspects.bf)
    bf_demoted = {index for index in bf_indices if changed.get(index) == "other"}
    if bf_demoted:
        parts.append("carry_pairing=unpaired_bf")
    handled = set(gt_demoted) | bf_demoted
    if printed_cleared:
        handled |= gt_indices & set(changed)
    role_parts = [
        f"{index}={kind}"
        for index, kind in sorted(changed.items())
        if index not in handled
    ]
    if role_parts:
        parts.append("row_role_overrides:" + ",".join(role_parts))
    return ";".join(parts) if parts else "already_tied_out"


def _decisions_questions(table: ExtractedTable, suspects: _Suspects) -> tuple[dict[str, Any], tuple[int, ...]]:
    questioned: list[int] = []
    for group in (suspects.blank, suspects.bold_or_group, suspects.duplicate_parent, suspects.total_label):
        for index in group:
            if index not in questioned and index not in suspects.grand_total and index not in suspects.bf:
                questioned.append(index)
    questioned = tuple(questioned[:_MAX_DECISIONS_SUSPECTS])
    questions: dict[str, Any] = {
        "total_basis": {
            "type": "choice",
            "instructions": (
                "Is the printed Grand Total a gross turnover total (not a closing-balance "
                "control), or a net closing-balance control that the leaf closing balances "
                "must sum to?"
            ),
            "criteria": {
                "gross": "Printed Grand Total reports gross turnover totals; it is not a closing-balance control.",
                "net": "Printed Grand Total is the closing-balance control the leaf balances must tie to.",
                "keep_printed": "Keep the printed Grand Total as extracted; make no total-basis change.",
            },
        },
        "carry_pairing": {
            "type": "choice",
            "instructions": (
                "Do the Carried Over and Brought Forward carry rows pair up consistently, "
                "or is the Brought Forward row unpaired (conflicting with the carry)?"
            ),
            "criteria": {
                "paired": "Carried Over and Brought Forward rows pair consistently; keep both as carry rows.",
                "unpaired_bf": "The Brought Forward row is unpaired and conflicts with the carry; treat it as a non-ledger row.",
            },
        },
    }
    for index in questioned:
        questions[f"row_role_{index}"] = {
            "type": "choice",
            "instructions": (
                f"Row {index} is a structural suspect (see the structural summary). "
                "What is its correct structural role?"
            ),
            "criteria": {
                "keep": "Ordinary leaf ledger row; include it in the closing balance.",
                "group": "Parent group heading whose amount duplicates its children; exclude the parent row (group).",
                "total": "Subtotal row; exclude it from the leaf sum (subtotal/total).",
                "other": "Non-ledger control row; exclude it entirely (other).",
            },
        }
    return questions, questioned


def _structural_prompt(table: ExtractedTable, suspects: _Suspects, questioned: tuple[int, ...]) -> str:
    lines = [
        "Structural summary of an extracted Trial Balance whose exact Decimal tie-out failed.",
        f"rows={len(table.rows)} printed_grand_total_present={table.printed_grand_total is not None}",
        "Suspect-row slice (index: label_class kind bold indent page):",
    ]
    for index in questioned:
        row = table.rows[index]
        indent = row.indent_level if row.indent_level is not None else -1
        lines.append(
            f"row {index}: {_label_class(row)} kind={row.row_kind} bold={row.is_bold} "
            f"indent={indent} page={row.page_number}"
        )
    all_suspects = suspects.union()
    if all_suspects and questioned != all_suspects:
        lines.append(f"additional structural suspects (not questioned): {list(all_suspects)}")
    lines.append("Classify only structure; amounts and names are never to be changed.")
    return "\n".join(lines)


def _gateway_module():
    return importlib.import_module("src.ai.gateway")


def _gateway_call_decisions():
    return _gateway_module().call_decisions


def _gateway_parse_choice_probabilities():
    return _gateway_module().parse_choice_probabilities


def _ask_decisions(
    table: ExtractedTable,
    suspects: _Suspects,
    *,
    source_doc_id: str,
    user_id: str,
    budget_inr: Decimal | None,
) -> dict[str, Any]:
    questions, questioned = _decisions_questions(table, suspects)
    prompt = _structural_prompt(table, suspects, questioned)
    estimated = max(256, len(prompt) // 4 + 64 * len(questions))
    try:
        call_decisions = _gateway_call_decisions()
    except Exception:  # noqa: BLE001 - gateway unavailable means deterministic candidates only
        return {}
    try:
        result = call_decisions(
            input_blocks=[{"type": "text", "text": prompt}],
            questions=questions,
            source_doc_id=source_doc_id,
            schema_version=_DECISIONS_SCHEMA_VERSION,
            estimated_input_tokens=estimated,
            feature="RSI_LOOP1",
            budget_inr=budget_inr,
        )
    except Exception:  # noqa: BLE001 - transport/budget failures fail closed to candidates
        return {}
    if result is None:
        return {}
    answers = getattr(result, "answers", None)
    return answers if isinstance(answers, dict) else {}


def _choice_answer(
    answers: dict[str, Any], question_id: str, expected_keys: frozenset[str],
) -> str | None:
    """Prefer the validated probability winner; fall back to the provider's choice."""
    answer = answers.get(question_id)
    if not isinstance(answer, dict):
        return None
    try:
        ranked = _gateway_parse_choice_probabilities()(answer, expected_keys)
    except Exception:  # noqa: BLE001 - malformed answers fall back to the choice string
        ranked = None
    if ranked:
        return ranked[0][0]
    choice = answer.get("choice")
    return choice if isinstance(choice, str) and choice.strip() else None


def _candidate_list(
    table: ExtractedTable,
    suspects: _Suspects,
    questioned: tuple[int, ...],
    answers: dict[str, Any],
) -> list[tuple[dict[int, str], bool]]:
    candidates: list[tuple[dict[int, str], bool]] = []
    seen: set[tuple[tuple[tuple[int, str], ...], bool]] = set()

    def add(overrides: dict[int, str], clear_printed: bool) -> None:
        # Keep only genuine kind changes; printed clearing is carried separately.
        clean = {
            index: kind
            for index, kind in overrides.items()
            if 0 <= index < len(table.rows) and table.rows[index].row_kind != kind
        }
        key = (tuple(sorted(clean.items())), bool(clear_printed))
        if key not in seen:
            seen.add(key)
            candidates.append((clean, bool(clear_printed)))

    gross: dict[int, str] = {index: "other" for index in suspects.grand_total}
    carry_bf: dict[int, str] = {index: "other" for index in suspects.bf}
    carry_both: dict[int, str] = {**carry_bf, **{index: "other" for index in suspects.cf}}

    # Decisions pieces, tried as minimal printed-preserving interpretations
    # first so a correct printed Grand Total is never cleared unnecessarily.
    dec_carry: dict[int, str] = {}
    dec_perrow: dict[int, str] = {}
    dec_gross = False
    if answers:
        if _choice_answer(answers, "total_basis", _TOTAL_BASIS_KEYS) == "gross":
            dec_gross = True
        if _choice_answer(answers, "carry_pairing", _CARRY_PAIRING_KEYS) == "unpaired_bf":
            dec_carry = dict(carry_bf)
        for index in questioned:
            choice = _choice_answer(answers, f"row_role_{index}", _ROW_ROLE_KEYS)
            if choice in ("group", "total", "other"):
                dec_perrow[index] = choice

    all_suspects = suspects.union()
    blank_total = {index: "total" for index in suspects.blank}
    blank_group = {index: "group" for index in suspects.blank}
    bold_group = {index: "group" for index in suspects.bold_or_group}
    bold_total = {index: "total" for index in suspects.bold_or_group}
    all_group = {index: "group" for index in all_suspects}
    all_total = {index: "total" for index in all_suspects}
    all_other = {index: "other" for index in all_suspects}

    # 1. Minimal printed-preserving interpretations (Decisions carry/row roles,
    #    then single structural families).
    add(dec_carry, False)
    add(blank_total, False)
    add(blank_group, False)
    add(dec_perrow, False)
    add(bold_group, False)
    add(bold_total, False)
    add({**dec_carry, **dec_perrow}, False)
    add(carry_bf, False)
    add(carry_both, False)
    add(all_group, False)
    add(all_total, False)
    add(all_other, False)
    add({**carry_bf, **all_group}, False)
    add({**carry_bf, **all_total}, False)

    # 2. Gross-total interpretations clear the printed control, so they are
    #    tried only after every printed-preserving candidate. The full
    #    Decisions proposal (gross + carry + per-row) comes last in this tier.
    add(gross, True)
    add({**gross, **carry_bf}, True)
    add({**gross, **dec_perrow}, True)
    if dec_gross:
        add({**gross, **dec_carry, **dec_perrow}, True)
    add({**gross, **all_group}, True)
    add({**gross, **all_total}, True)
    add({**gross, **carry_bf, **all_group}, True)
    add({**gross, **carry_bf, **all_total}, True)

    # 4. Individual suspect flips, alone and combined with gross/carry.
    for index in all_suspects:
        for kind in ("group", "total", "other"):
            add({index: kind}, False)
            if gross:
                add({**gross, index: kind}, True)
            if carry_bf:
                add({**carry_bf, index: kind}, False)

    # 5. Pair flips over a bounded suspect set (nested parents needing two flips).
    bounded = all_suspects[:12]
    if 2 <= len(bounded) <= 12:
        pair_budget = _MAX_PAIR_COMBOS
        for left_pos, left in enumerate(bounded):
            for right in bounded[left_pos + 1:]:
                for left_kind in ("group", "total", "other"):
                    for right_kind in ("group", "total", "other"):
                        if pair_budget <= 0:
                            break
                        pair_budget -= 1
                        add({left: left_kind, right: right_kind}, False)
                        if gross:
                            add({**gross, left: left_kind, right: right_kind}, True)
    return candidates


def _is_hard_block(table: ExtractedTable, error: BaseException | None) -> bool:
    if isinstance(error, (OpeningDifferenceError, TruncatedTrialBalanceError)):
        return True
    if table.starts_with_brought_forward:
        return True
    for row in table.rows:
        if row.account_name and _OPENING_DIFF_RE.search(row.account_name):
            return True
    return False


def propose_structural_repair(
    table: ExtractedTable,
    *,
    error: BaseException | None = None,
    pdf_page_bytes: bytes | None = None,
    source_doc_id: str = "",
    user_id: str = "system",
    budget_inr: Decimal | None = Decimal("2"),
    queue_path: Path | str | None = None,
    doc_type: str = "trial_balance",
    modality: str = "unknown",
) -> Loop1Result:
    """Propose a read-only structural repair for a failed ``ExtractedTable``.

    ``pdf_page_bytes`` is accepted for contract compatibility; Loop 1 works
    from the compact structural summary alone and never uploads whole
    documents. Exactly one PII-free queue record is emitted per attempt.
    """
    del pdf_page_bytes  # structural summary only; never dump whole documents
    resolved_queue = Path(queue_path) if queue_path is not None else _default_queue_path()
    suspects = _find_suspects(table)
    signature = _structural_signature(table, suspects)
    solver_doc_id = source_doc_id or "rsi-loop1"

    def finish(
        *,
        resolved: bool,
        proof_verified: bool,
        action: str | None,
        repaired: ExtractedTable | None,
        error_class: str,
    ) -> Loop1Result:
        _emit_record(
            queue_path=resolved_queue,
            doc_type=doc_type,
            modality=modality,
            error_class=error_class,
            signature=signature,
            action=action,
            resolved=resolved,
            proof_verified=proof_verified,
            table=table,
            source_doc_id=source_doc_id,
        )
        return Loop1Result(
            resolved=resolved,
            proof_verified=proof_verified,
            action=action,
            table=repaired,
            error_class=error_class or "StageBSolverError",
            structural_signature=signature,
        )

    # Hard integrity blocks are never overridden (and never spend Decisions).
    if _is_hard_block(table, error):
        error_class = type(error).__name__ if error is not None else "StageBSolverError"
        if isinstance(error, TruncatedTrialBalanceError):
            error_class = "TruncatedTrialBalanceError"
        elif table.starts_with_brought_forward:
            error_class = "TruncatedTrialBalanceError"
        elif any(row.account_name and _OPENING_DIFF_RE.search(row.account_name) for row in table.rows):
            error_class = "OpeningDifferenceError"
        return finish(
            resolved=False, proof_verified=False, action=None, repaired=None,
            error_class=error_class,
        )

    # Already tied out: nothing to repair.
    if error is None and _verified(table, table, solver_doc_id):
        return finish(
            resolved=True, proof_verified=True, action="already_tied_out",
            repaired=table, error_class="StageBSolverError",
        )

    error_class = type(error).__name__ if error is not None else "StageBSolverError"

    answers = _ask_decisions(
        table, suspects,
        source_doc_id=source_doc_id, user_id=user_id, budget_inr=budget_inr,
    )
    _, questioned = _decisions_questions(table, suspects)

    for overrides, clear_printed in _candidate_list(table, suspects, questioned, answers):
        repaired = _apply_overrides(table, overrides, clear_printed=clear_printed)
        if repaired.rows == table.rows and repaired.printed_grand_total == table.printed_grand_total:
            continue
        if _verified(table, repaired, solver_doc_id):
            action = _derive_action(table, repaired, suspects)
            return finish(
                resolved=True, proof_verified=True, action=action,
                repaired=repaired, error_class=error_class,
            )

    return finish(
        resolved=False, proof_verified=False, action=None, repaired=None,
        error_class=error_class,
    )


def attempt_loop1_repair(table: ExtractedTable, **kwargs: Any) -> Loop1Result:
    """Alias for :func:`propose_structural_repair`."""
    return propose_structural_repair(table, **kwargs)
