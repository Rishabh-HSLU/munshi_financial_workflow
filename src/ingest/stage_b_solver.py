"""Stage B deterministic Decimal solver, identity recovery, Tally tree deduplication, and fail-closed gates (INR 0, strictly AI-free)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Callable, Literal

from src.engine.suspense_validator import OpeningDifferenceError, reject_opening_difference
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader
from src.ingest.stage1_geometry import _collapse_spaced_control_phrases

__all__ = [
    "ExtractedRow",
    "ExtractedTable",
    "StageBSolverError",
    "TruncatedTrialBalanceError",
    "parse_decimal_cell",
    "solve_extracted_table",
]

_ZERO = Decimal("0")
_MAX_SUBTREE_ROUNDING_DRIFT = Decimal("1.00")
_SCALE_CANDIDATES: tuple[Decimal, ...] = (
    Decimal("1000"),       # Thousands
    Decimal("100000"),     # Lakhs (1e5)
    Decimal("10000000"),   # Crores (1e7)
)

RowKind = Literal["ledger", "group", "bf", "cf", "total", "grand_total", "header", "other"]
Side = Literal["dr", "cr"]

_DASH_TOKENS = frozenset({"", "-", "—", "–", "nil", "nil.", "n/a", "na", "null", "none", "d", "c", "dr", "cr"})
_SCIENTIFIC_RE = re.compile(r"\d\s*[eE]\s*[+-]?\d")
_CURRENCY_STRIP_RE = re.compile(r"^(?:INR|Rs\.?|₹)\s*|\s*(?:INR|Rs\.?|₹)$", re.I)
_DR_CR_SUFFIX_RE = re.compile(r"^(.*?)(?<![A-Za-z])(Dr|Cr)\.?\s*$", re.I)
_NUMERIC_BODY_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")

_BROUGHT_FORWARD_RE = re.compile(r"\b(?:brought\s+forward|b\s*/\s*f|b\s*/\s*o)\b", re.I)
_CARRIED_FORWARD_RE = re.compile(
    r"\b(?:carried\s*(?:forward|over)|c\s*/\s*f|c\s*/\s*o|page\s+total|continued|contd\.?)\b",
    re.I,
)
_EXPLICIT_GRAND_TOTAL_RE = re.compile(r"\b(?:grand\s*t[oa]{2}tl|grand\s*total|over\s*all\s*total)\b", re.I)
_GRAND_TOTAL_LABEL_RE = re.compile(
    _EXPLICIT_GRAND_TOTAL_RE.pattern + "|"
    r"^\s*t[oa]{2}tl(?:\s+(?:debit|credit|dr|cr|closing|balance|balances|amount|rs\.?|inr))?\s*:?\s*$|"
    r"^\s*total(?:\s+(?:debit|credit|dr|cr|closing|balance|balances|amount|rs\.?|inr))?(?:\s*\([^)]+\))?\s*:?\s*$",
    re.I,
)
_TALLY_GROUPS = frozenset({
    "branch/divisions", "branch / divisions", "capital account", "current assets",
    "current liabilities", "direct expenses", "direct incomes", "fixed assets",
    "indirect expenses", "indirect incomes", "investments", "loans (liability)",
    "misc. expenses (asset)", "purchase accounts", "sales accounts", "suspense a/c",
    "bank accounts", "bank od a/c", "bank occ a/c", "cash-in-hand", "deposits (asset)",
    "duties & taxes", "loans & advances (asset)", "provisions", "reserves & surplus",
    "secured loans", "stock-in-hand", "sundry creditors", "sundry debtors",
    "unsecured loans", "sales",
})


class StageBSolverError(ValueError):
    """Raised when Stage B deterministic solving fails closed."""

    def __init__(
        self,
        message: str,
        *,
        debit_sum: Decimal | None = None,
        credit_sum: Decimal | None = None,
        printed_grand_total: tuple[Decimal, Decimal] | None = None,
    ) -> None:
        self.debit_sum = debit_sum
        self.credit_sum = credit_sum
        self.printed_grand_total = printed_grand_total
        super().__init__(message)


class TruncatedTrialBalanceError(StageBSolverError):
    """Raised when page 1 starts with Brought Forward (truncated Trial Balance)."""


@dataclass(frozen=True)
class ExtractedRow:
    """Extractor-agnostic structured Trial Balance row passed into the Stage B solver."""

    account_name: str
    page_number: int = 1
    indent_level: int | None = None
    is_bold: bool = False
    row_kind: RowKind = "ledger"
    opening: str | None = None
    opening_dr: str | None = None
    opening_cr: str | None = None
    tx_dr: str | None = None
    tx_cr: str | None = None
    closing_dr: str | None = None
    closing_cr: str | None = None
    closing_signed: str | None = None
    comparative_dr: str | None = None
    comparative_cr: str | None = None


@dataclass(frozen=True)
class ExtractedTable:
    """Extractor-agnostic structured Trial Balance table."""

    rows: tuple[ExtractedRow, ...]
    entity_name: str | None = None
    fy_start: date | None = None
    fy_end: date | None = None
    printed_grand_total: tuple[str, str] | None = None
    starts_with_brought_forward: bool = False
    column_proof: dict | None = None


@dataclass(frozen=True)
class _NormalizedRow:
    name: str
    page_number: int
    indent_level: int | None
    is_bold: bool
    row_kind: RowKind
    opening_signed: Decimal | None
    opening_unsigned_mag: Decimal | None
    tx_dr: Decimal
    tx_cr: Decimal
    closing_dr: Decimal
    closing_cr: Decimal
    closing_unsigned_mag: Decimal | None


def parse_decimal_cell(
    raw: object,
    *,
    expected_side: Side | None = None,
) -> tuple[Decimal, Side | None, bool]:
    """Parse an accounting cell into (signed_or_magnitude_decimal, explicit_side, is_blank).

    - Rejects floats, NaN, Infinity, and scientific notation.
    - Supports Indian/Western comma grouping, currency symbols, parentheses, +/- signs, and Dr/Cr suffixes.
    - Handles redundant signs paired with Dr/Cr (e.g. '-500.00 Cr' -> magnitude 500.00, side 'cr').
    - Rejects Dr/Cr suffix contradicting an explicit expected_side column (e.g. '100 Cr' in Debit col).
    """
    if raw is None:
        return _ZERO, None, True
    if isinstance(raw, float):
        raise StageBSolverError("Float amounts are forbidden; pass exact Decimal strings")
    if isinstance(raw, Decimal):
        if not raw.is_finite():
            raise StageBSolverError("Non-finite Decimal amount")
        return raw, expected_side, False
    if not isinstance(raw, str):
        raise StageBSolverError(f"Unsupported amount cell type: {type(raw).__name__}")

    text = raw.strip()
    if text.lower() in _DASH_TOKENS:
        return _ZERO, None, True
    if _SCIENTIFIC_RE.search(text):
        raise StageBSolverError(f"Scientific notation is forbidden in monetary cell: {raw!r}")

    explicit_side: Side | None = None
    m_side = _DR_CR_SUFFIX_RE.match(text)
    if m_side:
        text = m_side.group(1).strip()
        explicit_side = "dr" if m_side.group(2).lower() == "dr" else "cr"

    if expected_side is not None and explicit_side is not None and explicit_side != expected_side:
        raise StageBSolverError(
            f"Conflicting Dr/Cr suffix {explicit_side!r} inside {expected_side!r} column: {raw!r}"
        )

    text = _CURRENCY_STRIP_RE.sub("", text).strip()
    is_paren_neg = text.startswith("(") and text.endswith(")")
    if is_paren_neg:
        text = text[1:-1].strip()
    text = _CURRENCY_STRIP_RE.sub("", text).strip()

    # Remove commas and internal grouping spaces.
    compact = re.sub(r"[,\s]", "", text)
    if compact.lower() in _DASH_TOKENS:
        return _ZERO, explicit_side, True

    if not _NUMERIC_BODY_RE.fullmatch(compact):
        raise StageBSolverError(f"Unparseable monetary amount: {raw!r}")

    try:
        value = Decimal(compact)
    except InvalidOperation as exc:
        raise StageBSolverError(f"Invalid Decimal amount: {raw!r}") from exc
    if not value.is_finite():
        raise StageBSolverError(f"Non-finite Decimal amount: {raw!r}")

    if is_paren_neg and value > _ZERO:
        value = -value

    # Redundant sign paired with explicit Dr/Cr (e.g. "-500.00 Cr" or "+500.00 Dr"):
    # explicit Dr/Cr determines the side; magnitude is abs(value).
    if explicit_side is not None:
        return abs(value), explicit_side, False

    if expected_side is not None:
        return abs(value) if value >= _ZERO else value, expected_side, False

    return value, None, False


def _has_any_closing(rows: tuple[ExtractedRow, ...]) -> bool:
    for r in rows:
        if r.row_kind in ("header", "other", "bf", "cf", "total", "grand_total"):
            continue
        for field in (r.closing_dr, r.closing_cr, r.closing_signed):
            if field is not None and str(field).strip().lower() not in _DASH_TOKENS:
                return True
    return False


def _has_comparative(rows: tuple[ExtractedRow, ...]) -> bool:
    count = 0
    for r in rows:
        if r.row_kind in ("header", "other", "bf", "cf", "total", "grand_total"):
            continue
        if (
            (r.comparative_dr is not None and str(r.comparative_dr).strip().lower() not in _DASH_TOKENS)
            or (r.comparative_cr is not None and str(r.comparative_cr).strip().lower() not in _DASH_TOKENS)
        ):
            count += 1
    return count >= 2


def _parse_opening(row: ExtractedRow) -> tuple[Decimal | None, Decimal | None]:
    """Return (signed_opening_where_dr_pos_cr_neg, unsigned_magnitude_if_cropped)."""
    if row.opening_dr is not None or row.opening_cr is not None:
        dr_val, dr_side, dr_blank = parse_decimal_cell(row.opening_dr)
        cr_val, cr_side, cr_blank = parse_decimal_cell(row.opening_cr)
        if dr_blank and cr_blank:
            return _ZERO, None
        net = _ZERO
        if not dr_blank:
            net += (-abs(dr_val) if dr_side == "cr" else dr_val)
        if not cr_blank:
            net += (abs(cr_val) if cr_side == "dr" else -cr_val)
        return net, None

    if row.opening is not None:
        val, side, blank = parse_decimal_cell(row.opening)
        if blank or val == _ZERO:
            return _ZERO, None
        if side == "dr":
            return abs(val), None
        if side == "cr":
            return -abs(val), None
        # No Dr/Cr suffix: if negative sign present, treat as signed Cr; else unsigned/ambiguous magnitude.
        if val < _ZERO:
            return val, None
        return None, val

    return None, None


def _parse_closing(row: ExtractedRow) -> tuple[Decimal, Decimal, Decimal | None]:
    """Return (closing_dr, closing_cr, unsigned_closing_mag_if_cropped)."""
    if row.closing_dr is not None or row.closing_cr is not None:
        dr_val, dr_side, dr_blank = parse_decimal_cell(row.closing_dr)
        cr_val, cr_side, cr_blank = parse_decimal_cell(row.closing_cr)
        # An extractor may duplicate a single signed balance into a split
        # column. Its guessed column can invert every side and still tie.
        # Require the exact same cell and an independent horizontal identity.
        if (
            row.closing_signed and dr_blank != cr_blank and not (dr_side or cr_side)
            and row.closing_signed == (row.closing_cr if dr_blank else row.closing_dr)
            and (row.tx_dr or row.tx_cr)
        ):
            opening, unsigned = _parse_opening(row)
            value = cr_val if dr_blank else dr_val
            movement = abs(parse_decimal_cell(row.tx_dr)[0]) - abs(parse_decimal_cell(row.tx_cr)[0])
            if unsigned is None and opening is not None and opening + movement == value:
                return max(value, _ZERO), max(-value, _ZERO), None
        dr = _ZERO
        cr = _ZERO
        if not dr_blank:
            if dr_side == "cr" or dr_val < _ZERO:
                cr += abs(dr_val)
            else:
                dr += abs(dr_val)
        if not cr_blank:
            if cr_side == "dr" or cr_val < _ZERO:
                dr += abs(cr_val)
            else:
                cr += abs(cr_val)
        return dr, cr, None

    if row.closing_signed is not None:
        # A clipped single glyph is not a reliable Dr/Cr tag. Recover
        # only if the unsigned amount uniquely matches the row identity.
        raw = re.sub(r"(?<=\d)\s*[cdl]\.?$", "", row.closing_signed.strip(), flags=re.I)
        val, side, blank = parse_decimal_cell(raw)
        if blank or val == _ZERO:
            return _ZERO, _ZERO, None
        if side == "dr":
            return abs(val), _ZERO, None
        if side == "cr":
            return _ZERO, abs(val), None
        if val < _ZERO:
            return _ZERO, abs(val), None
        # Unsigned positive closing without Dr/Cr (e.g. right-edge cropped scan) -> defer to identity recovery.
        return _ZERO, _ZERO, val

    return _ZERO, _ZERO, None


def _normalized_control_label(name: str) -> str:
    """Collapse OCR letter spacing for control classification without changing ledger names."""
    name = _collapse_spaced_control_phrases(name)
    tokens = name.split()
    normalized: list[str] = []
    word: list[str] = []

    def flush_word() -> None:
        if not word:
            return
        spaced_letters = sum(len(token) == 1 and token.isalpha() for token in word)
        normalized.append("".join(word) if spaced_letters >= 2 else " ".join(word))
        word.clear()

    for token in tokens:
        if not token.isalpha():
            flush_word()
            normalized.append(token)
        elif not word:
            word.append(token)
        elif len(token) == 1 and token.isupper():
            if len(word) == 1 and len(word[0]) == 1 and word[0].isupper():
                word.append(token)
            else:
                flush_word()
                word.append(token)
        elif len(token) == 1 and token.islower():
            word.append(token)
        elif len(token) > 1 and token[0].islower() and sum(
            len(part) == 1 and part.isalpha() for part in word
        ) >= 2:
            word.append(token)
        else:
            flush_word()
            word.append(token)
    flush_word()
    return " ".join(normalized)


def _table_controls(rows: tuple[ExtractedRow, ...]) -> tuple[set[int], int]:
    """Locate section totals and the closing footer once, in reading order.

    A group label may even be tagged grand_total by OCR. The first explicit
    Grand/Overall Total terminates the statement, including when a summary
    follows. Without one, the last plain total is the closing control.
    """
    totals = set()
    for i, row in enumerate(rows):
        if row.row_kind in ("header", "other", "bf", "cf"):
            continue
        label = _normalized_control_label(row.account_name)
        if _EXPLICIT_GRAND_TOTAL_RE.search(label):
            return totals, i
        if row.row_kind in ("total", "grand_total") or _GRAND_TOTAL_LABEL_RE.search(label):
            totals.add(i)
    end = max(totals, default=len(rows))
    totals.discard(end)
    return totals, end


def _signed_column_leaves(
    extracted: list[ExtractedRow], normalized: list[_NormalizedRow], leaves: list[_NormalizedRow],
    printed: tuple[Decimal, Decimal],
) -> list[_NormalizedRow] | None:
    """Check the original one-sided columns after selecting the same ledger leaves.

    Moving -x Dr to +x Cr increases *both* column totals by x. Some forms
    sum the signed cells instead. Preserve that presentation for F1 only
    with exact source totals and unchanged per-ledger net. F4 can then
    normalize contra entries with its usual audit warnings.
    """
    sources = {id(row): raw for raw, row in zip(extracted, normalized, strict=True)}
    signed = []
    for leaf in leaves:
        source = sources[id(leaf)]
        dr = parse_decimal_cell(source.closing_dr)[0]
        cr = parse_decimal_cell(source.closing_cr)[0]
        if dr < _ZERO or cr < _ZERO:
            if (dr and cr) or dr - cr != leaf.closing_dr - leaf.closing_cr:
                return None
            leaf = replace(leaf, closing_dr=dr, closing_cr=cr)
        signed.append(leaf)
    if (sum(r.closing_dr for r in signed), sum(r.closing_cr for r in signed)) == printed:
        return signed
    return None


def _detect_and_normalize_mixed_units(
    rows: list[_NormalizedRow],
) -> tuple[list[_NormalizedRow], Decimal]:
    """Detect constant mixed-unit scaling (e.g. Opening/Tx in Rupees, Closing in Lakhs = 1e5)."""
    best_scale = Decimal("1")
    best_hits = 0

    checkable = [
        r for r in rows
        if r.opening_signed is not None
        and (r.closing_dr > _ZERO or r.closing_cr > _ZERO or (r.closing_unsigned_mag or _ZERO) > _ZERO)
        and (r.opening_signed != _ZERO or r.tx_dr != _ZERO or r.tx_cr != _ZERO)
    ]
    if len(checkable) < 2:
        return rows, Decimal("1")

    # First check if scale == 1 already matches closely.
    unit_hits = 0
    for r in checkable:
        expected = abs(r.opening_signed + r.tx_dr - r.tx_cr)
        printed = r.closing_dr if r.closing_dr > _ZERO else (r.closing_cr if r.closing_cr > _ZERO else (r.closing_unsigned_mag or _ZERO))
        if abs(expected - printed) <= Decimal("1.00"):
            unit_hits += 1
    if unit_hits * 2 >= len(checkable):
        return rows, Decimal("1")

    for scale in _SCALE_CANDIDATES:
        # Allow 0.01 * scale rounding tolerance (2 decimal places in Lakhs = +/- 1,000 Rupees).
        tol = Decimal("0.01") * scale
        hits = 0
        for r in checkable:
            expected = abs(r.opening_signed + r.tx_dr - r.tx_cr)
            printed = r.closing_dr if r.closing_dr > _ZERO else (r.closing_cr if r.closing_cr > _ZERO else (r.closing_unsigned_mag or _ZERO))
            if abs(expected - printed * scale) <= tol:
                hits += 1
        if hits > best_hits:
            best_hits = hits
            best_scale = scale

    if best_hits < 2 or best_hits * 5 < len(checkable) * 3:
        return rows, Decimal("1")

    # Normalize closing balances into exact Rupees.
    # If Closing * scale already sums cleanly, use scaled closing; if rounding in Lakhs causes
    # drift, replace each row's closing with the exact Rupee identity (verified within tol).
    scaled_dr_sum = sum((r.closing_dr * best_scale for r in rows), _ZERO)
    scaled_cr_sum = sum((r.closing_cr * best_scale for r in rows), _ZERO)
    tol = Decimal("0.01") * best_scale
    use_exact_identity = scaled_dr_sum != scaled_cr_sum

    normalized: list[_NormalizedRow] = []
    for r in rows:
        if use_exact_identity and r.opening_signed is not None:
            net = r.opening_signed + r.tx_dr - r.tx_cr
            printed = r.closing_dr if r.closing_dr > _ZERO else (r.closing_cr if r.closing_cr > _ZERO else (r.closing_unsigned_mag or _ZERO))
            if printed == _ZERO and net == _ZERO:
                new_dr, new_cr = _ZERO, _ZERO
            elif abs(abs(net) - printed * best_scale) <= tol:
                new_dr, new_cr = (net, _ZERO) if net >= _ZERO else (_ZERO, abs(net))
            else:
                new_dr, new_cr = r.closing_dr * best_scale, r.closing_cr * best_scale
            normalized.append(
                _NormalizedRow(
                    name=r.name,
                    page_number=r.page_number,
                    indent_level=r.indent_level,
                    is_bold=r.is_bold,
                    row_kind=r.row_kind,
                    opening_signed=r.opening_signed,
                    opening_unsigned_mag=r.opening_unsigned_mag,
                    tx_dr=r.tx_dr,
                    tx_cr=r.tx_cr,
                    closing_dr=new_dr,
                    closing_cr=new_cr,
                    closing_unsigned_mag=None if (new_dr > _ZERO or new_cr > _ZERO) else (
                        r.closing_unsigned_mag * best_scale if r.closing_unsigned_mag is not None else None
                    ),
                )
            )
        else:
            normalized.append(
                _NormalizedRow(
                    name=r.name,
                    page_number=r.page_number,
                    indent_level=r.indent_level,
                    is_bold=r.is_bold,
                    row_kind=r.row_kind,
                    opening_signed=r.opening_signed,
                    opening_unsigned_mag=r.opening_unsigned_mag,
                    tx_dr=r.tx_dr,
                    tx_cr=r.tx_cr,
                    closing_dr=r.closing_dr * best_scale,
                    closing_cr=r.closing_cr * best_scale,
                    closing_unsigned_mag=(
                        r.closing_unsigned_mag * best_scale if r.closing_unsigned_mag is not None else None
                    ),
                )
            )

    return normalized, best_scale


def _recover_cropped_closing_sides(rows: list[_NormalizedRow]) -> list[_NormalizedRow]:
    """Recover right-edge cropped Dr/Cr suffixes deterministically via Opening + Tx Dr - Tx Cr = Closing."""
    resolved: list[_NormalizedRow] = []
    for r in rows:
        if r.closing_unsigned_mag is None:
            resolved.append(r)
            continue

        mag = r.closing_unsigned_mag
        candidates: list[Side] = []

        if r.opening_signed is not None:
            net = r.opening_signed + r.tx_dr - r.tx_cr
            if net == mag:
                candidates.append("dr")
            elif net == -mag:
                candidates.append("cr")
        elif r.opening_unsigned_mag is None and (r.tx_dr or r.tx_cr) and abs(r.tx_dr - r.tx_cr) == mag:
            candidates.append("dr" if r.tx_dr > r.tx_cr else "cr")
        elif r.opening_unsigned_mag is not None:
            # Both opening and closing Dr/Cr were cropped: test both opening signs; accept only unique match.
            for op_sign in (r.opening_unsigned_mag, -r.opening_unsigned_mag):
                net = op_sign + r.tx_dr - r.tx_cr
                if net == mag and "dr" not in candidates:
                    candidates.append("dr")
                elif net == -mag and "cr" not in candidates:
                    candidates.append("cr")

        if len(candidates) != 1:
            raise StageBSolverError(
                f"Cannot deterministically recover cropped Dr/Cr side for {r.name!r} "
                f"(closing={mag}, opening={r.opening_signed or r.opening_unsigned_mag}, "
                f"tx_dr={r.tx_dr}, tx_cr={r.tx_cr})"
            )

        dr, cr = (mag, _ZERO) if candidates[0] == "dr" else (_ZERO, mag)
        resolved.append(
            _NormalizedRow(
                name=r.name,
                page_number=r.page_number,
                indent_level=r.indent_level,
                is_bold=r.is_bold,
                row_kind=r.row_kind,
                opening_signed=r.opening_signed,
                opening_unsigned_mag=r.opening_unsigned_mag,
                tx_dr=r.tx_dr,
                tx_cr=r.tx_cr,
                closing_dr=dr,
                closing_cr=cr,
                closing_unsigned_mag=None,
            )
        )
    return resolved


def _is_group_candidate(row: _NormalizedRow) -> bool:
    norm = " ".join(row.name.casefold().split())
    return row.row_kind == "group" or row.is_bold or norm in _TALLY_GROUPS


def _deduplicate_tree_with_drift_tracking(
    rows: list[_NormalizedRow],
) -> tuple[list[_NormalizedRow], list[tuple[int, int, Decimal]]]:
    """Bottom-up Tally tree deduplication.

    - Bold rows are NEVER dropped unless their children prove them to be a parent subtotal.
    - Tracks subtrees whose children drift from the parent by <= 1.00 (source-PDF rounding drift)
      so the caller can fall back to the parent ONLY on the drifting subtree if exact leaves fail tie-out.
    """
    n = len(rows)
    subtree_end = list(range(1, n + 1))
    drifting_subtrees: list[tuple[int, int, Decimal]] = []
    indent_levels = {r.indent_level for r in rows if r.indent_level is not None}
    has_explicit_hierarchy = len(indent_levels) >= 2

    for i in range(n - 1, -1, -1):
        row = rows[i]
        dr, cr = row.closing_dr, row.closing_cr
        if dr == _ZERO and cr == _ZERO:
            continue
        parent_net = dr - cr
        group_like = _is_group_candidate(row)

        # Path 1: Explicit indentation boundary proof (handles mixed-side children cleanly).
        if row.indent_level is not None and i + 1 < n and rows[i + 1].indent_level is not None and rows[i + 1].indent_level > row.indent_level:
            end = i + 1
            child_net = _ZERO
            child_count = 0
            while end < n and rows[end].indent_level is not None and rows[end].indent_level > row.indent_level:
                child_net += rows[end].closing_dr - rows[end].closing_cr
                child_count += 1
                end = subtree_end[end]
            if child_count >= 1:
                drift = child_net - parent_net
                if drift == _ZERO:
                    subtree_end[i] = end
                    continue
                if group_like and _ZERO < abs(drift) <= _MAX_SUBTREE_ROUNDING_DRIFT:
                    # Prefer children initially, but record this exact drifting subtree for targeted fallback.
                    subtree_end[i] = end
                    drifting_subtrees.append((i, end, drift))
                    continue

        # Path 2: Flat/missing-indent exact same-side child-sum proof.
        # Never allow a row in an explicitly indented tree to absorb peer or shallower-indented rows.
        if has_explicit_hierarchy and row.indent_level is not None:
            continue
        if dr > _ZERO and cr == _ZERO:
            side_idx, remaining = 0, dr
        elif cr > _ZERO and dr == _ZERO:
            side_idx, remaining = 1, cr
        else:
            continue

        child = i + 1
        child_count = 0
        while child < n:
            c_dr, c_cr = rows[child].closing_dr, rows[child].closing_cr
            amt = c_dr if side_idx == 0 else c_cr
            other = c_cr if side_idx == 0 else c_dr
            if amt <= _ZERO or other > _ZERO or amt > remaining:
                break
            remaining -= amt
            child_count += 1
            child = subtree_end[child]
            if remaining == _ZERO:
                if group_like or child_count >= 2:
                    subtree_end[i] = child
                break

    leaves = [rows[idx] for idx in range(n) if subtree_end[idx] == idx + 1 and (rows[idx].closing_dr > _ZERO or rows[idx].closing_cr > _ZERO)]
    return leaves, drifting_subtrees


_TOTAL_LABEL_TOKEN_RE = re.compile(r"\b(?:sub\s*-?\s*total|total)\b", re.I)


def _is_placeholder_name(name: str) -> bool:
    """True when a row label carries no ledger identity (dashes/dots only)."""
    return not any(character.isalnum() for character in name)


def _is_total_labelled(row: _NormalizedRow) -> bool:
    return bool(_TOTAL_LABEL_TOKEN_RE.search(_normalized_control_label(row.name)))


def _has_turnover_evidence(row: _NormalizedRow) -> bool:
    return (
        row.opening_signed is not None
        or row.tx_dr != _ZERO
        or row.tx_cr != _ZERO
    )


def _placeholder_is_structural(row: _NormalizedRow) -> bool:
    """A placeholder label is only treated as a separator with independent evidence."""
    return row.is_bold or row.indent_level is not None or _has_turnover_evidence(row)


def _gross_printed_accepted(
    leaves: list[_NormalizedRow],
    printed_gt: tuple[Decimal, Decimal] | None,
    all_rows: list[_NormalizedRow],
) -> bool:
    """Accept a printed footer only under an independently proven gross basis.

    The leaf closing balances must balance to exact Rs.0.00 and the printed
    footer must be reconcilable as a gross basis: the per-side turnover sums,
    a duplicated gross value (closing/turnover/opening+closing volume) on a
    multi-column table, or a table whose every leaf closing is proven by the
    Opening + Tx Dr - Tx Cr identity. Closing-only tables without turnover
    evidence never qualify here; they remain Loop 1 / CA-review territory.
    """
    dr_sum = sum((r.closing_dr for r in leaves), _ZERO)
    cr_sum = sum((r.closing_cr for r in leaves), _ZERO)
    if dr_sum != cr_sum or dr_sum <= _ZERO:
        return False
    if printed_gt is None or (dr_sum, cr_sum) == printed_gt:
        return True
    tx_dr_sum = sum((r.tx_dr for r in leaves), _ZERO)
    tx_cr_sum = sum((r.tx_cr for r in leaves), _ZERO)
    if tx_dr_sum > _ZERO and tx_cr_sum > _ZERO and printed_gt == (tx_dr_sum, tx_cr_sum):
        return True
    if printed_gt[0] != printed_gt[1] or printed_gt[0] <= _ZERO:
        return False
    value = printed_gt[0]
    closing_abs_leaves = sum(
        (abs(r.closing_dr - r.closing_cr) for r in leaves), _ZERO
    )
    opening_abs_leaves = sum(
        (abs(r.opening_signed or _ZERO) for r in leaves), _ZERO
    )
    candidates = {
        dr_sum + cr_sum,
        closing_abs_leaves,
        tx_dr_sum + tx_cr_sum,
        opening_abs_leaves + closing_abs_leaves,
        sum((r.closing_dr + r.closing_cr for r in all_rows), _ZERO),
        sum((abs(r.closing_dr - r.closing_cr) for r in all_rows), _ZERO),
    }
    if value in candidates and any(_has_turnover_evidence(r) for r in leaves):
        return True
    return bool(leaves) and all(
        r.opening_signed is not None
        and r.opening_unsigned_mag is None
        and r.opening_signed + r.tx_dr - r.tx_cr == r.closing_dr - r.closing_cr
        for r in leaves
    )


def _collapse_mixed_side_groups(rows: list[_NormalizedRow]) -> list[_NormalizedRow]:
    """Collapse bold/group/total-labelled parents over contiguous mixed-side children.

    A parent is collapsed only when the signed net of the contiguous subtree
    roots immediately following it equals the parent net exactly (single-root
    blocks require a proven subtree or explicit indentation). This is the
    fallback analogue of the primary same-side tree dedup for parents whose
    children net opposing sides.
    """
    n = len(rows)
    ends = list(range(1, n + 1))
    for i in range(n - 1, -1, -1):
        row = rows[i]
        parent_net = row.closing_dr - row.closing_cr
        if parent_net == _ZERO:
            continue
        if not (_is_group_candidate(row) or _is_total_labelled(row)):
            continue
        accumulated = _ZERO
        roots = 0
        first = i + 1
        j = i + 1
        while j < n:
            if (
                row.indent_level is not None
                and rows[j].indent_level is not None
                and rows[j].indent_level < row.indent_level
            ):
                break
            accumulated += rows[j].closing_dr - rows[j].closing_cr
            roots += 1
            j = ends[j]
            if accumulated == parent_net:
                indented_child = (
                    row.indent_level is not None
                    and rows[first].indent_level is not None
                    and rows[first].indent_level > row.indent_level
                )
                if roots >= 2 or ends[first] > first + 1 or indented_child:
                    ends[i] = j
                break
    return [
        rows[idx]
        for idx in range(n)
        if ends[idx] == idx + 1 and (rows[idx].closing_dr > _ZERO or rows[idx].closing_cr > _ZERO)
    ]


def _structural_fallback_leaves(
    normalized: list[_NormalizedRow],
    primary_leaves: list[_NormalizedRow],
    printed_gt: tuple[Decimal, Decimal] | None,
    tx_gt: tuple[Decimal, Decimal] | None,
    carries: dict[int, tuple[Decimal, ...]],
) -> list[_NormalizedRow] | None:
    """Loop 2 deterministic generalization, tried only after primary solving fails.

    Every variant must still tie out to exact Rs.0.00 (against the printed
    closing control, or a proven gross basis) before it is accepted.
    """

    def accepted(leaves: list[_NormalizedRow]) -> list[_NormalizedRow] | None:
        if leaves and _gross_printed_accepted(leaves, printed_gt, normalized):
            return leaves
        return None

    gross_only = accepted(list(primary_leaves))
    if gross_only is not None:
        return gross_only

    if printed_gt is not None or tx_gt is not None:
        from src.ingest.stage_b_hierarchy import resolve_hierarchy

        proven = resolve_hierarchy(
            list(normalized), printed_gt=printed_gt, tx_gt=tx_gt, carries=carries
        )
        if proven is not None:
            hierarchy_leaves = accepted(list(proven[0]))
            if hierarchy_leaves is not None:
                return hierarchy_leaves

    no_placeholder = [
        r for r in normalized
        if not (_is_placeholder_name(r.name) and _placeholder_is_structural(r))
    ]
    no_total_label = [r for r in normalized if not _is_total_labelled(r)]
    no_both = [r for r in no_placeholder if not _is_total_labelled(r)]

    for candidate_rows in (no_placeholder, no_total_label, no_both):
        if len(candidate_rows) == len(normalized):
            continue
        cand_leaves, _drifting = _deduplicate_tree_with_drift_tracking(list(candidate_rows))
        result = accepted(list(cand_leaves))
        if result is not None:
            return result

    for candidate_rows in (no_both, no_placeholder, no_total_label, list(normalized)):
        result = accepted(_collapse_mixed_side_groups(list(candidate_rows)))
        if result is not None:
            return result
    return None


def _repair_closing_via_horizontal_identity(
    rows: list[_NormalizedRow],
    printed_gt: tuple[Decimal, Decimal] | None,
    matches_gt_fn: Callable[[Decimal, Decimal, tuple[Decimal, Decimal] | None], bool],
) -> list[_NormalizedRow] | None:
    """Triple-locked accounting-identity repair for 4/6-column Trial Balances.

    When raw Closing balances fail tie-out due to a few Closing-column OCR slips
    (or stray values in both closing_dr and closing_cr), recompute Closing strictly
    as ``Opening + Tx Dr - Tx Cr`` ONLY on rows violating the horizontal identity.

    Accepts the repaired table ONLY when ALL THREE locks pass:
    1. At least 80% of rows carry Opening/Tx evidence and <= max(5, 10%) of rows mismatch.
    2. Recomputing Closing on those mismatched rows yields exact ``debit_sum == credit_sum > 0``.
    3. Recomputed totals match ``printed_grand_total`` (when present) and the horizontal
       Opening+Tx ledger itself sums to exact zero net drift.
    """
    if not rows:
        return None
    with_evidence = [
        r for r in rows
        if r.opening_signed is not None or r.tx_dr != _ZERO or r.tx_cr != _ZERO
    ]
    if len(with_evidence) < max(3, int(len(rows) * 0.8)):
        return None

    repaired: list[_NormalizedRow] = []
    mismatch_count = 0
    for r in rows:
        if r.closing_unsigned_mag is not None:
            return None
        op_val = r.opening_signed if r.opening_signed is not None else _ZERO
        expected_cl = op_val + r.tx_dr - r.tx_cr
        actual_cl = r.closing_dr - r.closing_cr
        has_both_sides = r.closing_dr > _ZERO and r.closing_cr > _ZERO
        if actual_cl != expected_cl or has_both_sides:
            mismatch_count += 1
            new_dr = expected_cl if expected_cl > _ZERO else _ZERO
            new_cr = -expected_cl if expected_cl < _ZERO else _ZERO
            repaired.append(
                _NormalizedRow(
                    name=r.name,
                    page_number=r.page_number,
                    indent_level=r.indent_level,
                    is_bold=r.is_bold,
                    row_kind=r.row_kind,
                    opening_signed=r.opening_signed,
                    opening_unsigned_mag=r.opening_unsigned_mag,
                    tx_dr=r.tx_dr,
                    tx_cr=r.tx_cr,
                    closing_dr=new_dr,
                    closing_cr=new_cr,
                    closing_unsigned_mag=None,
                )
            )
        else:
            repaired.append(r)

    max_allowed = max(5, int(len(rows) * 0.10))
    if mismatch_count == 0 or mismatch_count > max_allowed:
        return None

    cand_leaves, _ = _deduplicate_tree_with_drift_tracking(repaired)
    if not cand_leaves:
        return None
    cand_dr = sum((r.closing_dr for r in cand_leaves), _ZERO)
    cand_cr = sum((r.closing_cr for r in cand_leaves), _ZERO)
    if cand_dr != cand_cr or cand_dr <= _ZERO:
        return None
    if not matches_gt_fn(cand_dr, cand_cr, printed_gt):
        return None
    return cand_leaves


def _resolve_with_drifting_subtrees(
    rows: list[_NormalizedRow],
    base_leaves: list[_NormalizedRow],
    drifting_subtrees: list[tuple[int, int, Decimal]],
    printed_gt: tuple[Decimal, Decimal] | None,
) -> list[_NormalizedRow] | None:
    """If leaf tie-out fails by the exact drift of drifting subtree(s), collapse ONLY those subtree(s) to parent."""
    if not drifting_subtrees:
        return None

    # Sort outermost-first and avoid overlapping ranges.
    ordered = sorted(drifting_subtrees, key=lambda item: (item[0], -item[1]))
    disjoint: list[tuple[int, int, Decimal]] = []
    for start, end, drift in ordered:
        if any(s <= start and end <= e for s, e, _ in disjoint):
            continue
        disjoint.append((start, end, drift))

    # Build index map of base_leaves (by identity index in rows).
    base_indices = {id(r): idx for idx, r in enumerate(rows)}
    leaf_idx_set = {base_indices[id(r)] for r in base_leaves}

    # Try collapsing all disjoint drifting subtrees whose drift contributes to the tie-out gap.
    collapsed_indices = set(leaf_idx_set)
    for parent_idx, end_idx, _drift in disjoint:
        for k in range(parent_idx + 1, end_idx):
            collapsed_indices.discard(k)
        collapsed_indices.add(parent_idx)

    candidate = [rows[idx] for idx in sorted(collapsed_indices) if rows[idx].closing_dr > _ZERO or rows[idx].closing_cr > _ZERO]
    dr_sum = sum((r.closing_dr for r in candidate), _ZERO)
    cr_sum = sum((r.closing_cr for r in candidate), _ZERO)
    if dr_sum == cr_sum and dr_sum > _ZERO:
        if printed_gt is None or (dr_sum == printed_gt[0] and cr_sum == printed_gt[1]):
            return candidate
    return None


def solve_extracted_table(
    table: ExtractedTable,
    *,
    source_doc_id: str,
    entity_name: str | None = None,
    financial_year_start: date | None = None,
    financial_year_end: date | None = None,
    timestamp: datetime | None = None,
    audit: dict | None = None,
) -> TrialBalance:
    """Deterministically validate, normalize, deduplicate, and tie out an extracted Trial Balance."""
    # Gate 1A: Truncated Trial Balance (page 1 starts with Brought Forward).
    if table.starts_with_brought_forward:
        raise TruncatedTrialBalanceError(
            "Trial Balance rejected: page 1 starts with Brought Forward (missing preceding pages)"
        )

    # Gate 1B: Opening balance difference check across ALL rows before truncation/dedup.
    for row in table.rows:
        if row.account_name:
            reject_opening_difference(row.account_name)
            if re.search(r"\b(?:diff\.?|difference)\s+in\s+opening\b|\bopening\s+(?:balance\s+)?(?:diff\.?|difference)\b", row.account_name, re.I):
                raise OpeningDifferenceError(f"unreconciled Difference in Opening Balances detected: {row.account_name.strip()}")

    if not table.rows:
        raise StageBSolverError("Extracted Trial Balance contains zero rows")

    # Promote the comparative pair only for a blank primary period.
    use_comparative = not _has_any_closing(table.rows) and _has_comparative(table.rows)

    # Step 3: Strip headers/carry rows, check first-row Brought Forward, and truncate at closing Grand Total.
    printed_gt: tuple[Decimal, Decimal] | None = None
    if table.printed_grand_total is not None:
        gt_dr, _, gt_dr_b = parse_decimal_cell(table.printed_grand_total[0], expected_side="dr")
        gt_cr, _, gt_cr_b = parse_decimal_cell(table.printed_grand_total[1], expected_side="cr")
        if not gt_dr_b and not gt_cr_b and gt_dr > _ZERO and gt_cr > _ZERO:
            printed_gt = (abs(gt_dr), abs(gt_cr))

    subtotals, table_end = _table_controls(table.rows)
    active_rows: list[ExtractedRow] = []
    seen_data_row = False
    for idx, row in enumerate(table.rows):
        name = " ".join((row.account_name or "").split()).strip()
        control_name = _normalized_control_label(name)
        if not name or row.row_kind in ("header", "other") or idx in subtotals:
            continue

        if row.row_kind == "bf" or _BROUGHT_FORWARD_RE.search(control_name):
            if not seen_data_row and row.page_number == 1:
                raise TruncatedTrialBalanceError(
                    "Trial Balance rejected: first row on page 1 is Brought Forward (missing preceding pages)"
                )
            continue

        if row.row_kind == "cf" or _CARRIED_FORWARD_RE.search(control_name):
            continue

        if idx == table_end:
            # Capture printed closing Grand Total if present, then stop to drop post-total summary boxes.
            c_dr_raw = row.comparative_dr if use_comparative else row.closing_dr
            c_cr_raw = row.comparative_cr if use_comparative else row.closing_cr
            if c_dr_raw is not None or c_cr_raw is not None:
                try:
                    gt_dr, _, b1 = parse_decimal_cell(c_dr_raw, expected_side="dr")
                    gt_cr, _, b2 = parse_decimal_cell(c_cr_raw, expected_side="cr")
                    if not b1 and not b2 and gt_dr > _ZERO and gt_cr > _ZERO:
                        printed_gt = (abs(gt_dr), abs(gt_cr))
                except StageBSolverError:
                    pass
            elif printed_gt is not None and (row.tx_dr is not None or row.tx_cr is not None):
                # Single-signed-closing TBs print Grand Total ONLY on Transactions Dr/Cr (closing is blank).
                # Do not compare closing leaf sum against a Transactions Grand Total!
                try:
                    tx_gt_dr, _, b1 = parse_decimal_cell(row.tx_dr, expected_side="dr")
                    tx_gt_cr, _, b2 = parse_decimal_cell(row.tx_cr, expected_side="cr")
                    if not b1 and not b2 and (abs(tx_gt_dr), abs(tx_gt_cr)) == printed_gt:
                        printed_gt = None
                except StageBSolverError:
                    pass
            break

        seen_data_row = True
        if use_comparative:
            active_rows.append(
                ExtractedRow(
                    account_name=name,
                    page_number=row.page_number,
                    indent_level=row.indent_level,
                    is_bold=row.is_bold,
                    row_kind=row.row_kind,
                    opening=row.opening,
                    opening_dr=row.opening_dr,
                    opening_cr=row.opening_cr,
                    tx_dr=row.tx_dr,
                    tx_cr=row.tx_cr,
                    closing_dr=row.comparative_dr,
                    closing_cr=row.comparative_cr,
                    closing_signed=None,
                )
            )
        else:
            active_rows.append(
                ExtractedRow(
                    account_name=name,
                    page_number=row.page_number,
                    indent_level=row.indent_level,
                    is_bold=row.is_bold,
                    row_kind=row.row_kind,
                    opening=row.opening,
                    opening_dr=row.opening_dr,
                    opening_cr=row.opening_cr,
                    tx_dr=row.tx_dr,
                    tx_cr=row.tx_cr,
                    closing_dr=row.closing_dr,
                    closing_cr=row.closing_cr,
                    closing_signed=row.closing_signed,
                )
            )

    if not active_rows:
        raise StageBSolverError("No ledger rows remained after stripping headers and totals")

    # Step 4: Parse exact Decimals for every active row.
    normalized: list[_NormalizedRow] = []
    for row in active_rows:
        op_signed, op_unsigned = _parse_opening(row)
        tx_dr, _, _ = parse_decimal_cell(row.tx_dr, expected_side="dr")
        tx_cr, _, _ = parse_decimal_cell(row.tx_cr, expected_side="cr")
        cl_dr, cl_cr, cl_unsigned = _parse_closing(row)
        normalized.append(
            _NormalizedRow(
                name=row.account_name,
                page_number=row.page_number,
                indent_level=row.indent_level,
                is_bold=row.is_bold,
                row_kind=row.row_kind,
                opening_signed=op_signed,
                opening_unsigned_mag=op_unsigned,
                tx_dr=abs(tx_dr),
                tx_cr=abs(tx_cr),
                closing_dr=cl_dr,
                closing_cr=cl_cr,
                closing_unsigned_mag=cl_unsigned,
            )
        )

    # Step 5: Detect & normalize mixed-unit columns (e.g. Rupees vs Lakhs 1e5).
    normalized, scale = _detect_and_normalize_mixed_units(normalized)
    if scale != Decimal("1") and printed_gt is not None:
        # Scale printed Grand Total only if it was in the smaller unit too.
        dr_check = sum((r.closing_dr for r in normalized), _ZERO)
        if abs(dr_check - printed_gt[0] * scale) < abs(dr_check - printed_gt[0]):
            printed_gt = (printed_gt[0] * scale, printed_gt[1] * scale)

    # A signed-closing Tally statement prints the turnover pair in the
    # footer. It controls the turnover, never the sum of closing balances.
    tx_gt = None
    carries = {}
    for idx, control in enumerate(table.rows):
        if idx == table_end:
            if control.tx_dr and control.tx_cr and not (control.closing_dr or control.closing_cr):
                tx_gt = (abs(parse_decimal_cell(control.tx_dr)[0]), abs(parse_decimal_cell(control.tx_cr)[0]))
            break
        if control.row_kind not in ("bf", "cf"):
            continue
        page = control.page_number - int(control.row_kind == "bf")
        if control.tx_dr and control.tx_cr and control.opening:
            op, unsigned = _parse_opening(control)
            if unsigned or op is None:
                continue
            td, tc = parse_decimal_cell(control.tx_dr)[0], parse_decimal_cell(control.tx_cr)[0]
            dr, cr, mag = _parse_closing(control)
            balance = op + td - tc
            if (mag is None and dr - cr != balance) or (mag is not None and mag != abs(balance)):
                continue
            values = (op, td, tc, balance)
        elif control.closing_dr or control.closing_cr:
            dr, cr, _ = _parse_closing(control)
            values = (dr, cr)
        else:
            continue
        if page in carries and carries[page] != values:
            existing = carries[page]
            cumulative_closing = (
                sum((r.closing_dr for r in normalized if r.page_number <= page), _ZERO),
                sum((r.closing_cr for r in normalized if r.page_number <= page), _ZERO),
            )
            cumulative_vector = (
                sum(((r.opening_signed or _ZERO) for r in normalized if r.page_number <= page), _ZERO),
                sum((r.tx_dr for r in normalized if r.page_number <= page), _ZERO),
                sum((r.tx_cr for r in normalized if r.page_number <= page), _ZERO),
                sum(
                    ((r.closing_dr - r.closing_cr) for r in normalized if r.page_number <= page),
                    _ZERO,
                ),
            )

            existing_corroborated = (
                cumulative_vector == existing if len(existing) == 4
                else cumulative_closing == existing
            )
            values_corroborated = (
                cumulative_vector == values if len(values) == 4
                else cumulative_closing == values
            )

            # Full-vector carries can be resolved componentwise: keep the one
            # carry exactly corroborated by the cumulative rows when the other
            # is not. Opposite-sign nets, closing-only conflicts, and
            # conflicts corroborated by neither side stay fail-closed.
            if (
                len(existing) == 4
                and len(values) == 4
                and existing[-1] * values[-1] >= _ZERO
                and existing_corroborated != values_corroborated
            ):
                if values_corroborated:
                    carries[page] = values
                continue
            raise StageBSolverError("Conflicting brought and carried balances")
        carries[page] = values

    # Step 6: Recover cropped Dr/Cr suffixes via Opening + Tx Dr - Tx Cr = Closing.
    normalized = _recover_cropped_closing_sides(normalized)

    # Prefer a control-proven hierarchy to heuristic indentation. Keep
    # supporting detail for any group printed net of opposing children.
    proven = None
    if tx_gt or (printed_gt and carries):
        from src.ingest.stage_b_hierarchy import resolve_hierarchy

        proven = resolve_hierarchy(normalized, printed_gt=printed_gt, tx_gt=tx_gt, carries=carries)
    if table.column_proof:
        # Already reduced to verified entries. Do not remove matching amounts twice.
        proven = (normalized, table.column_proof)
    if proven:
        leaves, proof = proven
        drifting_subtrees = []
        if audit is not None:
            audit["hierarchy"] = proof
    else:
        leaves, drifting_subtrees = _deduplicate_tree_with_drift_tracking(normalized)
    if not leaves:
        raise StageBSolverError("No non-zero closing balance rows remained after tree deduplication")

    debit_sum = sum((r.closing_dr for r in leaves), _ZERO)
    credit_sum = sum((r.closing_cr for r in leaves), _ZERO)

    def _matches_printed_gt(dr_s: Decimal, cr_s: Decimal, gt: tuple[Decimal, Decimal] | None) -> bool:
        return gt is None or (dr_s, cr_s) == gt

    tied_out = debit_sum == credit_sum and debit_sum > _ZERO and _matches_printed_gt(debit_sum, credit_sum, printed_gt)

    if not tied_out and printed_gt and printed_gt[0] == printed_gt[1] and debit_sum == credit_sum and scale == 1:
        signed = _signed_column_leaves(active_rows, normalized, leaves, printed_gt)
        if signed is not None:
            leaves = signed
            tied_out = True

    if not tied_out and drifting_subtrees:
        fallback_leaves = _resolve_with_drifting_subtrees(normalized, leaves, drifting_subtrees, printed_gt)
        if fallback_leaves is not None:
            leaves = fallback_leaves
            debit_sum = sum((r.closing_dr for r in leaves), _ZERO)
            credit_sum = sum((r.closing_cr for r in leaves), _ZERO)
            tied_out = True

    if not tied_out:
        identity_leaves = _repair_closing_via_horizontal_identity(normalized, printed_gt, _matches_printed_gt)
        if identity_leaves is not None:
            leaves = identity_leaves
            debit_sum = sum((r.closing_dr for r in leaves), _ZERO)
            credit_sum = sum((r.closing_cr for r in leaves), _ZERO)
            tied_out = True

    if not tied_out:
        fallback_leaves = _structural_fallback_leaves(
            normalized, leaves, printed_gt, tx_gt, carries
        )
        if fallback_leaves is not None:
            leaves = fallback_leaves
            debit_sum = sum((r.closing_dr for r in leaves), _ZERO)
            credit_sum = sum((r.closing_cr for r in leaves), _ZERO)
            tied_out = True
            if audit is not None:
                audit["loop2_structural_fallback"] = True

    if not tied_out:
        raise StageBSolverError(
            f"Stage B exact Decimal tie-out failed: debit_sum={debit_sum}, credit_sum={credit_sum}, "
            f"diff={debit_sum - credit_sum}, printed_grand_total={printed_gt}",
            debit_sum=debit_sum,
            credit_sum=credit_sum,
            printed_grand_total=printed_gt,
        )

    # Zero-closing active ledgers do not affect tie-out, but keeping them preserves
    # evidence that opening and transaction activity netted to zero. Never add group
    # controls or parents with descendants to the canonical leaf list.
    included_ids = {id(row) for row in leaves}
    for idx, row in enumerate(normalized):
        if id(row) in included_ids or row.row_kind != "ledger":
            continue
        if _normalized_control_label(row.name).casefold() in _TALLY_GROUPS:
            continue
        if row.closing_dr != _ZERO or row.closing_cr != _ZERO:
            continue
        has_activity = (
            row.opening_signed not in (None, _ZERO)
            or row.opening_unsigned_mag not in (None, _ZERO)
            or row.tx_dr != _ZERO
            or row.tx_cr != _ZERO
        )
        if not has_activity:
            continue
        has_descendant = False
        if row.indent_level is not None:
            for following in normalized[idx + 1:]:
                if following.indent_level is not None and following.indent_level <= row.indent_level:
                    break
                if following.indent_level is not None and following.indent_level > row.indent_level:
                    has_descendant = True
                    break
        if has_descendant:
            continue
        leaves.append(row)
        included_ids.add(id(row))

    fy_start = financial_year_start or table.fy_start
    fy_end = financial_year_end or table.fy_end
    if fy_start is None or fy_end is None or fy_end < fy_start:
        today = date.today()
        start_year = today.year if today.month >= 4 else today.year - 1
        fy_start = date(start_year, 4, 1)
        fy_end = date(start_year + 1, 3, 31)

    resolved_entity = (entity_name or "").strip() or (table.entity_name or "").strip() or source_doc_id
    audit_ts = timestamp or datetime.now(timezone.utc)
    lines = tuple(
        LedgerAccountLine(
            account_name=r.name,
            current_year_debit=r.closing_dr,
            current_year_credit=r.closing_cr,
            source_doc_id=source_doc_id,
            timestamp=audit_ts,
        )
        for r in leaves
    )
    return TrialBalance(
        header=TrialBalanceHeader(
            entity_name=resolved_entity,
            financial_year_start=fy_start,
            financial_year_end=fy_end,
        ),
        lines=lines,
    )


@dataclass(frozen=True)
class IdentityMismatch:
    """A single row whose horizontal accounting identity (Opening + Tx Dr - Tx Cr == Closing) fails."""

    page_number: int
    row_index: int
    account_name: str
    expected_closing: Decimal
    actual_closing: Decimal
    delta: Decimal


def find_identity_mismatches(table: ExtractedTable) -> list[IdentityMismatch]:
    """Deterministically pinpoint rows where Opening + Tx Dr - Tx Cr != Closing.

    Uses exact Decimal math (₹0, zero AI) to locate single-digit OCR typos on 4/6-column TBs.
    """
    mismatches: list[IdentityMismatch] = []
    use_comparative = not _has_any_closing(table.rows) and _has_comparative(table.rows)
    if use_comparative:
        return mismatches

    # First parse all rows so we can apply mixed-unit scaling consistently.
    parsed_pairs: list[tuple[int, ExtractedRow, _NormalizedRow]] = []
    subtotals, table_end = _table_controls(table.rows)
    for idx, row in enumerate(table.rows[:table_end]):
        name = " ".join((row.account_name or "").split()).strip()
        if not name or row.row_kind in ("header", "other", "bf", "cf") or idx in subtotals:
            continue
        if _BROUGHT_FORWARD_RE.search(name) or _CARRIED_FORWARD_RE.search(name) or _GRAND_TOTAL_LABEL_RE.search(name):
            continue
        try:
            op_signed, op_unsigned = _parse_opening(row)
            tx_dr, _, _ = parse_decimal_cell(row.tx_dr, expected_side="dr")
            tx_cr, _, _ = parse_decimal_cell(row.tx_cr, expected_side="cr")
            cl_dr, cl_cr, cl_unsigned = _parse_closing(row)
        except StageBSolverError:
            continue
        parsed_pairs.append(
            (
                idx,
                row,
                _NormalizedRow(
                    name=name,
                    page_number=row.page_number,
                    indent_level=row.indent_level,
                    is_bold=row.is_bold,
                    row_kind=row.row_kind,
                    opening_signed=op_signed,
                    opening_unsigned_mag=op_unsigned,
                    tx_dr=abs(tx_dr),
                    tx_cr=abs(tx_cr),
                    closing_dr=cl_dr,
                    closing_cr=cl_cr,
                    closing_unsigned_mag=cl_unsigned,
                ),
            )
        )

    if not parsed_pairs:
        return mismatches

    norm_rows = [item[2] for item in parsed_pairs]
    scaled_rows, _ = _detect_and_normalize_mixed_units(norm_rows)

    for (orig_idx, orig_row, _), nr in zip(parsed_pairs, scaled_rows, strict=True):
        has_tx = (orig_row.tx_dr is not None) or (orig_row.tx_cr is not None)
        has_op = nr.opening_signed is not None
        if not has_op and not has_tx:
            continue
        if nr.closing_unsigned_mag is not None:
            continue
        # Require at least one non-zero opening or transaction to verify horizontal identity.
        op_val = nr.opening_signed if nr.opening_signed is not None else _ZERO
        if op_val == _ZERO and nr.tx_dr == _ZERO and nr.tx_cr == _ZERO:
            continue
        expected_cl = op_val + nr.tx_dr - nr.tx_cr
        actual_cl = nr.closing_dr - nr.closing_cr
        delta = actual_cl - expected_cl
        if delta != _ZERO:
            mismatches.append(
                IdentityMismatch(
                    page_number=nr.page_number,
                    row_index=orig_idx,
                    account_name=nr.name,
                    expected_closing=expected_cl,
                    actual_closing=actual_cl,
                    delta=delta,
                )
            )
    return mismatches


def apply_row_corrections(
    table: ExtractedTable,
    corrections: dict[tuple[int, str], ExtractedRow],
) -> ExtractedTable:
    """Replace only matched (page_number, normalized_account_name) rows with re-read rows."""
    if not corrections:
        return table
    updated: list[ExtractedRow] = []
    for row in table.rows:
        key = (row.page_number, " ".join((row.account_name or "").casefold().split()))
        replacement = corrections.get(key)
        if replacement is not None:
            updated.append(
                ExtractedRow(
                    account_name=replacement.account_name or row.account_name,
                    page_number=row.page_number,
                    indent_level=row.indent_level if replacement.indent_level is None else replacement.indent_level,
                    is_bold=row.is_bold if not replacement.is_bold else replacement.is_bold,
                    row_kind=row.row_kind if replacement.row_kind == "ledger" and row.row_kind != "ledger" else replacement.row_kind,
                    opening=replacement.opening,
                    opening_dr=replacement.opening_dr,
                    opening_cr=replacement.opening_cr,
                    tx_dr=replacement.tx_dr,
                    tx_cr=replacement.tx_cr,
                    closing_dr=replacement.closing_dr,
                    closing_cr=replacement.closing_cr,
                    closing_signed=replacement.closing_signed,
                    comparative_dr=replacement.comparative_dr if replacement.comparative_dr is not None else row.comparative_dr,
                    comparative_cr=replacement.comparative_cr if replacement.comparative_cr is not None else row.comparative_cr,
                )
            )
        else:
            updated.append(row)
    return ExtractedTable(
        rows=tuple(updated),
        entity_name=table.entity_name,
        fy_start=table.fy_start,
        fy_end=table.fy_end,
        printed_grand_total=table.printed_grand_total,
        starts_with_brought_forward=table.starts_with_brought_forward,
    )


def build_review_draft(
    table: ExtractedTable,
    *,
    error: BaseException,
    entity_name: str | None = None,
    fy_start: date | None = None,
    fy_end: date | None = None,
) -> dict[str, object]:
    """Build a structured, UI-ready CA review payload from a failed Stage B extraction.

    Preserves all extracted candidate rows and pinpoints exact flagged rows (page number,
    account name, reason, delta) so the UI can render the PDF side-by-side and let a CA
    resolve 1-2 OCR digits or cropped Dr/Cr tags without losing the rest of the table.
    """
    from src.engine.suspense_validator import OpeningDifferenceError as _OpDiffErr

    resolved_entity = (entity_name or table.entity_name or "").strip() or None
    r_fy_start = (fy_start or table.fy_start).isoformat() if (fy_start or table.fy_start) else None
    r_fy_end = (fy_end or table.fy_end).isoformat() if (fy_end or table.fy_end) else None

    if isinstance(error, _OpDiffErr):
        return {
            "status": "hard_integrity_block",
            "blocker_type": "opening_difference",
            "plain_english_summary": (
                "This Trial Balance contains an unreconciled 'Difference in Opening Balances' line. "
                "Fix the opening balances in your accounting software before generating a Balance Sheet."
            ),
            "entity_name": resolved_entity,
            "fy_start": r_fy_start,
            "fy_end": r_fy_end,
            "debit_sum": "0",
            "credit_sum": "0",
            "diff": "0",
            "rows": [],
            "flagged_rows": [],
        }

    if isinstance(error, TruncatedTrialBalanceError):
        return {
            "status": "hard_integrity_block",
            "blocker_type": "truncated_brought_forward",
            "plain_english_summary": (
                "Page 1 starts with 'Brought Forward', which means earlier pages are missing. "
                "Upload the complete PDF including page 1."
            ),
            "entity_name": resolved_entity,
            "fy_start": r_fy_start,
            "fy_end": r_fy_end,
            "debit_sum": "0",
            "credit_sum": "0",
            "diff": "0",
            "rows": [],
            "flagged_rows": [],
        }

    mismatches = find_identity_mismatches(table)
    mismatch_by_idx = {m.row_index: m for m in mismatches}
    use_comparative = not _has_any_closing(table.rows) and _has_comparative(table.rows)

    ui_rows: list[dict[str, object]] = []
    flagged_rows: list[dict[str, object]] = []
    dr_total = _ZERO
    cr_total = _ZERO
    has_cropped_side = False

    subtotals, table_end = _table_controls(table.rows)
    for idx, row in enumerate(table.rows[:table_end]):
        name = " ".join((row.account_name or "").split()).strip()
        control_name = _normalized_control_label(name)
        if not name or row.row_kind in ("header", "other", "bf", "cf"):
            continue
        if idx in subtotals:
            continue
        if _BROUGHT_FORWARD_RE.search(control_name) or _CARRIED_FORWARD_RE.search(control_name):
            continue

        cl_dr = _ZERO
        cl_cr = _ZERO
        needs_side = False
        parse_note: str | None = None
        try:
            if use_comparative:
                c_dr_val, _, _ = parse_decimal_cell(row.comparative_dr, expected_side="dr")
                c_cr_val, _, _ = parse_decimal_cell(row.comparative_cr, expected_side="cr")
                cl_dr, cl_cr = abs(c_dr_val), abs(c_cr_val)
            else:
                cl_dr, cl_cr, cl_unsigned = _parse_closing(row)
                if cl_unsigned is not None and cl_unsigned > _ZERO:
                    needs_side = True
                    has_cropped_side = True
                    cl_dr = cl_unsigned
                    parse_note = "Cropped/missing Dr or Cr tag — choose Debit or Credit"
        except StageBSolverError as parse_exc:
            parse_note = f"Unreadable amount: {parse_exc}"

        mm = mismatch_by_idx.get(idx)
        flag_reason = parse_note
        delta_str: str | None = None
        if mm is not None:
            flag_reason = f"Opening + Tx Dr - Tx Cr != Closing (off by {mm.delta})"
            delta_str = str(mm.delta)

        is_flagged = flag_reason is not None
        dr_total += cl_dr
        cr_total += cl_cr
        entry = {
            "row_index": idx,
            "page_number": row.page_number,
            "account_name": name,
            "row_kind": row.row_kind,
            "debit": str(cl_dr),
            "credit": str(cl_cr),
            "needs_side_choice": needs_side,
            "flagged": is_flagged,
            "flag_reason": flag_reason,
        }
        ui_rows.append(entry)
        if is_flagged:
            flagged_rows.append(
                {
                    "row_index": idx,
                    "page_number": row.page_number,
                    "account_name": name,
                    "reason": flag_reason,
                    "delta": delta_str,
                }
            )

    err_dr = getattr(error, "debit_sum", None)
    err_cr = getattr(error, "credit_sum", None)
    final_dr = err_dr if err_dr is not None else dr_total
    final_cr = err_cr if err_cr is not None else cr_total
    diff = final_dr - final_cr
    blocker_type = "cropped_dr_cr" if has_cropped_side else "tie_out_mismatch"
    if has_cropped_side:
        summary = "One or more rows have a cropped Dr/Cr tag. Choose Debit or Credit on the highlighted rows to balance."
    elif diff == _ZERO:
        summary = "Extracted rows balance (Dr == Cr), but differ from the printed Grand Total. Verify the highlighted rows or confirm."
    else:
        summary = f"Extracted rows are off by {abs(diff)} (Dr {final_dr} vs Cr {final_cr}). Review the highlighted rows against the PDF."

    # A source can disagree with its footer even when every row satisfies
    # its horizontal identity. Pin the printed control itself in that case.
    printed = getattr(error, "printed_grand_total", None)
    control = None
    if printed is not None and printed != (final_dr, final_cr):
        footer_idx = table_end
        footer_page = table.rows[min(footer_idx, len(table.rows) - 1)].page_number if table.rows else 1
        control = {
            "page_number": footer_page, "row_index": footer_idx,
            "debit": str(printed[0]), "credit": str(printed[1]),
        }
        summary = (
            f"Ledger totals are Dr {final_dr} and Cr {final_cr}. "
            f"Page {footer_page} prints Dr {printed[0]} and Cr {printed[1]}. "
            "Verify the discrepancy against the source."
        )
        if not flagged_rows:
            flagged_rows.append({
                "row_index": footer_idx, "page_number": footer_page, "account_name": "Printed Grand Total",
                "reason": summary, "delta": f"Dr {final_dr - printed[0]}, Cr {final_cr - printed[1]}",
            })

    if not flagged_rows:
        if ui_rows:
            first_row = ui_rows[0]
            reason = "Extraction failed without a row-level mismatch; verify this source row against the PDF."
            first_row["flagged"] = True
            first_row["flag_reason"] = reason
            flagged_rows.append({
                "row_index": first_row["row_index"],
                "page_number": first_row["page_number"],
                "account_name": first_row["account_name"],
                "reason": reason,
                "delta": None,
            })
        else:
            flagged_rows.append({
                "row_index": 0,
                "page_number": 1,
                "account_name": "Trial Balance source",
                "reason": "No ledger row could be extracted; verify the source page and table bounds.",
                "delta": None,
            })

    return {
        "status": "needs_ca_review",
        "printed_grand_total": control,
        "blocker_type": blocker_type,
        "plain_english_summary": summary,
        "entity_name": resolved_entity,
        "fy_start": r_fy_start,
        "fy_end": r_fy_end,
        "debit_sum": str(final_dr),
        "credit_sum": str(final_cr),
        "diff": str(diff),
        "rows": ui_rows,
        "flagged_rows": flagged_rows,
    }
