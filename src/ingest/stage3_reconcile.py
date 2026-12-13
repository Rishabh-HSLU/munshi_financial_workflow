"""Stage 3 deterministic projection, Grand Total anchoring, deduplication, and tie-out (INR 0, strictly AI-free)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
import re
import statistics
from typing import Literal, Protocol

from src.engine.suspense_validator import OpeningDifferenceError, reject_opening_difference
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader
from src.ingest.stage1_geometry import (
    DocumentGeometry,
    FontRole,
    GeoRow,
    GeoToken,
    PageGeometry,
    _collapse_spaced_control_phrases,
)

__all__ = [
    "ColumnSchemaLike",
    "FlaggedBox",
    "LOW_CONF_THRESHOLD",
    "OpeningDifferenceError",
    "ProjectedEntry",
    "Stage3FlagReport",
    "Stage3ReconciliationError",
    "parse_stage3_amount",
    "quantize_indentations",
    "reconcile_stage3",
]


ColumnInterval = tuple[float, float]
Side = Literal["dr", "cr"]

LOW_CONF_THRESHOLD = 40.0
_ZERO = Decimal("0")
_TWO = Decimal("2")

_DASH_TOKENS = frozenset({"", "-", "—", "–", "nil", "nil."})
_SCIENTIFIC_RE = re.compile(r"\d\s*[eE]\s*[+-]?\d")
_NUMERIC_BODY_RE = re.compile(
    r"^(?:\d+(?:\.\d+)?|\d{1,3}(?:,\d{2})*,\d{3}(?:\.\d+)?|\d{1,3}(?:,\d{3})+(?:\.\d+)?|"
    r"\d{1,3}(?:\s\d{2})*\s\d{3}(?:\.\d+)?|\d{1,3}(?:\s\d{3})+(?:\.\d+)?)$"
)
_DR_CR_SUFFIX_RE = re.compile(r"^(.*?)(?<![A-Za-z])(Dr|Cr)\.?\s*$", re.I)
_AMOUNT_LIKE_RE = re.compile(
    r"^[₹`(\s\-—–]*(?:INR\s*|Rs\.?\s*)?[\d,]+(?:\.\d+)?[\s)]*(?:Dr|Cr)?\.?$",
    re.I,
)
_CURRENCY_STRIP_RE = re.compile(r"^(?:INR|Rs\.?)\s*|\s*(?:INR|Rs\.?)$", re.I)
_OCR_NUMERIC_TOKEN_RE = re.compile(r"[+-]?[\d,]+(?:\.\d+)?")
_MISGROUPED_DECIMAL_RE = re.compile(r"^([+-]?)(\d{1,3}(?:,\d{2,3})*),(\d{2})$")
_OCR_LEADING_NOISE_CHARS = ",;:§—–~*|_\\"

_GRAND_TOTAL_RE = re.compile(r"\b(?:grand|over\s*all)\s*total\b|grandtotal|overalltotal", re.I)
_CLIPPED_SUFFIX_RE = re.compile(r"^\s*([0-9,]+(?:\.[0-9]+)?)\s*(?:[A-Za-z]{1,2})?\s*$")
_PLAIN_TOTAL_RE = re.compile(
    r"^total(?:\s+(?:debit|credit|dr|cr|closing|balance|balances|amount|rs\.?|inr))?(?:\s*\([^)]+\))?\s*:?$",
    re.I,
)
_PAGE_FURNITURE_RE = re.compile(
    r"\b(?:c\s*/\s*f|b\s*/\s*f|c\s*/\s*o|b\s*/\s*o|"
    r"carried\s*(?:forward|over)|brought\s*(?:forward|over)|"
    r"page\s*total|sub\s*-?\s*total|continued|contd\.?|"
    r"page\s*(?:no\.?)?\s*\d+\s*(?:of|/)\s*\d+)\b|"
    r"^©|\bcopyright\b|"
    r"^(?:page\s*(?:no\.?)?\s*\d+(?:\s*(?:of|/)\s*\d+)?|-\s*\d+\s*-|\d+\s*/\s*\d+)$",
    re.I,
)
_BANNER_LINE_RE = re.compile(
    r"^(?:trial\s+balance(?:\s+report|\s*\(continued\))?|statement\s+of\s+trial\s+balance|"
    r"financial\s+year.*|as\s+(?:at|on)\b.*|for\s+the\s+(?:year|period)\b.*|"
    r"address\s*:.*|gstin\b.*|cin\b.*|pan\b.*)$",
    re.I,
)
_UNIT_CELL_RE = re.compile(
    r"^(?:[₹`$]+|rs\.?|inr|(?:in\s+)?indian\s+rupees(?:\s*\([^)]+\))?|\(?\s*(?:rs\.?|inr|₹|amount\s+in\s+(?:rs\.?|inr|₹|lakhs?|crores?))\s*\)?|\(\s*\d+\s*\))$",
    re.I,
)
_HEADER_WORD_RE = re.compile(
    r"^(?:particulars?|name\s+of\s+(?:the\s+)?account|account\s+(?:name|head|title|code)|accounts?|"
    r"ledger\s*(?:name|account)?|opening|transactions?|closing|unadjusted|adjustment|adjusted|"
    r"debits?|credits?|dr\.?|cr\.?|balance|amount|s\.?\s*no\.?|sr\.?\s*no\.?|sl\.?\s*no\.?|"
    r"l\.?\s*f\.?|folio|total\s+debit(?:\s*\([^)]+\))?|total\s+credit(?:\s*\([^)]+\))?|"
    r"(?:opening|closing)\s+balance|transactions?\s+(?:debit|credit))$",
    re.I,
)
# Generic vocabulary of words that appear in Trial Balance column headers. A row with no
# monetary cell whose every word is in this set is treated as a repeated header/footer band
# (e.g. "Head Code | Head Name | Opening Balance | Closing Balance" on continuation pages).
_HEADER_VOCAB = frozenset({
    "particulars", "particular", "name", "account", "accounts", "head", "heads", "code",
    "no", "sl", "sr", "s", "of", "the", "for", "during", "period", "year", "years",
    "opening", "closing", "net", "balance", "balances", "bal", "transaction", "transactions",
    "tx", "debit", "credits", "credit", "debits", "dr", "cr", "amount", "amt", "total",
    "unadjusted", "adjusted", "adjustment", "adjustments", "folio", "ref", "reference",
    "schedule", "iii", "group", "sub", "as", "at", "on", "to", "from", "and",
})
_AUX_OR_SECTION_LABEL_RE = re.compile(r"^[\d\W_]+$")

# Predefined Tally groups, including legacy display variants.
_TALLY_GROUPS = frozenset({
    "branch/divisions",
    "branch / divisions",
    "capital account",
    "current assets",
    "current liabilities",
    "direct expenses",
    "direct incomes",
    "fixed assets",
    "indirect expenses",
    "indirect incomes",
    "investments",
    "loans (liability)",
    "misc. expenses (asset)",
    "purchase accounts",
    "sales accounts",
    "suspense a/c",
    "bank accounts",
    "bank od a/c",
    "bank occ a/c",
    "cash-in-hand",
    "deposits (asset)",
    "duties & taxes",
    "loans & advances (asset)",
    "provisions",
    "reserves & surplus",
    "secured loans",
    "stock-in-hand",
    "sundry creditors",
    "sundry debtors",
    "unsecured loans",
    "sales",
})

_FONT_HIERARCHY_RANK: dict[FontRole, int] = {
    "bold": 2,
    "bold_italic": 2,
    "regular": 1,
    "italic": 0,
}

_MONEY_ROLES: tuple[str, ...] = (
    "closing_dr",
    "closing_cr",
    "closing_signed",
    "opening_dr",
    "opening_cr",
    "opening_signed",
    "tx_signed",
    "tx_dr",
    "tx_cr",
    "unadjusted_dr",
    "unadjusted_cr",
    "adjustment_dr",
    "adjustment_cr",
)

_FLAG_PRIORITY: dict[str, int] = {
    "grand_total": 1,
    "unparseable_amount": 2,
    "missing_side": 2,
    "column_straddle": 3,
    "low_confidence": 3,
    "subtotal_mismatch": 4,
    "residual_match": 4,
    "imbalance_suspect": 5,
}


class ColumnSchemaLike(Protocol):
    """Structural Stage 2 schema contract (avoids cross-stage imports)."""

    table_start: tuple[int, int]
    header_signature: tuple[str, ...]
    layout: str
    particulars: ColumnInterval
    closing_dr: ColumnInterval | None
    closing_cr: ColumnInterval | None
    closing_signed: ColumnInterval | None
    credit_particulars: ColumnInterval | None
    opening_dr: ColumnInterval | None
    opening_cr: ColumnInterval | None
    opening_signed: ColumnInterval | None
    tx_signed: ColumnInterval | None
    tx_dr: ColumnInterval | None
    tx_cr: ColumnInterval | None
    unadjusted_dr: ColumnInterval | None
    unadjusted_cr: ColumnInterval | None
    adjustment_dr: ColumnInterval | None
    adjustment_cr: ColumnInterval | None
    metadata: Mapping[str, object]
    is_t_account: bool
    entity_name: str | None
    fy_start: date | None
    fy_end: date | None
    header_rows: tuple[tuple[int, int], ...]


class Stage3ReconciliationError(ValueError):
    """Raised when Stage 3 receives structurally invalid geometry or schema."""


class AmountParseError(ValueError):
    """Internal parse error for unparseable monetary cells."""


@dataclass(frozen=True)
class FlaggedBox:
    """Single suspect geometric region flagged by Stage 3 for Stage 4 Vision repair."""

    kind: str
    page_number: int
    row_index: int
    bbox: tuple[float, float, float, float]
    raw_text: str
    reason: str
    residual: Decimal | None = None
    column_role: str | None = None
    conf: float = 100.0

    @property
    def page(self) -> int:
        return self.page_number


@dataclass(frozen=True)
class Stage3FlagReport:
    """Deterministic tie-out failure report emitting exact discrepancies and FlaggedBoxes."""

    source_doc_id: str
    debit_sum: Decimal
    credit_sum: Decimal
    debit_minus_credit: Decimal
    printed_grand_total: tuple[Decimal, Decimal] | None
    debit_minus_printed: Decimal | None
    credit_minus_printed: Decimal | None
    residual: Decimal
    flagged_boxes: tuple[FlaggedBox, ...]
    candidate_lines: tuple[LedgerAccountLine, ...]
    table_end: tuple[int, int] | None
    rejection_reason: str
    entity_name: str
    fy_start: date | None = None
    fy_end: date | None = None
    candidate_positions: tuple[tuple[int, int], ...] = ()

    @property
    def passed(self) -> bool:
        return False


@dataclass(frozen=True)
class ProjectedEntry:
    """Single projected ledger or group row ready for indentation quantization and dedup."""

    page_number: int
    row_index: int
    bbox: tuple[float, float, float, float]
    account_name: str
    debit: Decimal
    credit: Decimal
    indent_x: float
    font_role: FontRole
    side_stream: Literal["main", "t_debit", "t_credit"] = "main"
    conf: float = 100.0
    had_negative_closing: bool = False


@dataclass(frozen=True)
class _ProjectedCellSpan:
    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    conf: float
    font_role: FontRole


@dataclass(frozen=True)
class _SubtotalNode:
    entry: ProjectedEntry
    depth: int
    index: int


def _normalize_text(text: str) -> str:
    text = _collapse_spaced_control_phrases(text)
    collapsed = " ".join(text.split())
    tokens = collapsed.split()
    normalized: list[str] = []
    word: list[str] = []

    def flush_word() -> None:
        if word:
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


def _repair_ocr_amount_text(text: str) -> str:
    """Repair deterministic OCR artifacts before exact Decimal parsing.

    Handles stray leading marks (em-dash, section sign), cells where a garbled token
    precedes the real amount (e.g. ``4.00 15,914.82``), and Indian groupings where the
    decimal separator was misread as a comma (``61,30,390,00`` -> ``61,30,390.00``).
    """
    cleaned = text.strip()
    if not cleaned:
        return cleaned
    if _NUMERIC_BODY_RE.fullmatch(re.sub(r"\s+", " ", cleaned)) is None:
        tokens = cleaned.split()
        if len(tokens) > 1 and all(_OCR_NUMERIC_TOKEN_RE.fullmatch(t) for t in tokens):
            cleaned = tokens[-1]
    cleaned = cleaned.lstrip(_OCR_LEADING_NOISE_CHARS)
    misgrouped = _MISGROUPED_DECIMAL_RE.fullmatch(cleaned)
    if misgrouped is not None:
        cleaned = f"{misgrouped.group(1)}{misgrouped.group(2)}.{misgrouped.group(3)}"
    return cleaned


def _interval_overlap(a: ColumnInterval, b: ColumnInterval) -> float:
    return min(a[1], b[1]) - max(a[0], b[0])


def _union_boxes(boxes: Sequence[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


def _exact_sum(values: Sequence[Decimal]) -> Decimal:
    if not values:
        return _ZERO
    with localcontext() as ctx:
        min_exp = min((v.as_tuple().exponent for v in values if isinstance(v.as_tuple().exponent, int)), default=0)
        max_adj = max((v.adjusted() for v in values), default=0)
        ctx.prec = max(28, max_adj - min_exp + 8)
        total = _ZERO
        for value in values:
            total += value
        return total


def parse_stage3_amount(
    value: object,
    *,
    expected_side: Side | None = None,
    require_side_for_signed: bool = False,
) -> tuple[Decimal, Side | None]:
    """Parse an exact Decimal cell value, validating currency, Indian grouping, and Dr/Cr tags.

    Returns `(signed_value, parsed_side)` where `signed_value` is negative when enclosed in
    parentheses or prefixed with `-`, and `parsed_side` is `"dr" | "cr" | None`.
    """
    if isinstance(value, bool):
        raise TypeError("Amount value cannot be a boolean")
    if isinstance(value, float):
        raise TypeError(f"Float amounts are forbidden in Stage 3: {value!r}")
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise AmountParseError(f"Non-finite Decimal amount: {value!r}")
        return value, None
    if isinstance(value, int):
        return Decimal(value), None
    if value is None:
        return _ZERO, None
    if not isinstance(value, str):
        raise TypeError(f"Unsupported amount cell type {type(value).__name__}")

    raw = value.strip()
    if raw.lower() in _DASH_TOKENS:
        return _ZERO, None

    if _SCIENTIFIC_RE.search(raw) or re.fullmatch(r"[+-]?(?:s?nan|inf(?:inity)?)", raw, re.I):
        raise AmountParseError(f"Invalid numeric notation (scientific/NaN/Inf): {value!r}")

    text = raw.replace("₹", "").replace("`", "").strip()
    text = _CURRENCY_STRIP_RE.sub("", text).strip()
    if text.lower() in _DASH_TOKENS:
        return _ZERO, None

    side: Side | None = None
    suffix_match = _DR_CR_SUFFIX_RE.fullmatch(text)
    if suffix_match:
        text = suffix_match.group(1).strip()
        side = suffix_match.group(2).lower()  # type: ignore[assignment]

    if side is not None and expected_side is not None and side != expected_side:
        raise AmountParseError(f"Amount tag {side!r} conflicts with {expected_side!r} column: {value!r}")

    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    elif text.startswith("-"):
        negative = True
        text = text[1:].strip()
    elif text.startswith("+"):
        text = text[1:].strip()

    text = text.replace("₹", "").replace("`", "").strip()
    text = _CURRENCY_STRIP_RE.sub("", text).strip()
    text = _repair_ocr_amount_text(text)
    if not text:
        raise AmountParseError(f"Missing numeric digits in amount cell: {value!r}")
    if side is not None and negative:
        raise AmountParseError(f"Negative sign cannot be combined with Dr/Cr tag: {value!r}")

    normalized_spaces = re.sub(r"\s+", " ", text)
    if _NUMERIC_BODY_RE.fullmatch(normalized_spaces) is None:
        raise AmountParseError(f"Unparseable monetary amount cell: {value!r}")

    compact = normalized_spaces.replace(",", "").replace(" ", "")
    try:
        magnitude = Decimal(compact)
    except InvalidOperation as exc:
        raise AmountParseError(f"Invalid Decimal amount {value!r}") from exc
    if not magnitude.is_finite():
        raise AmountParseError(f"Non-finite amount {value!r}")

    if require_side_for_signed and magnitude != _ZERO and side is None and not negative:
        raise AmountParseError(f"Signed closing cell requires Dr/Cr suffix or sign: {value!r}")

    signed = -magnitude if negative else magnitude
    return signed, side


def quantize_indentations(
    indent_values: Sequence[float],
    *,
    source_kind: str,
    row_heights: Sequence[float] = (),
) -> list[int]:
    """Quantize Stage 1 indent_x floats into monotonic integer hierarchy depths (0, 1, 2, ...)."""
    if not indent_values:
        return []
    if source_kind == "excel":
        tol = 0.02
    else:
        positive_heights = [h for h in row_heights if h > 0]
        med_h = statistics.median(positive_heights) if positive_heights else 12.0
        tol = max(3.5, 0.35 * med_h)

    ordered = sorted(set(indent_values))
    clusters: list[list[float]] = []
    for val in ordered:
        if not clusters or val - clusters[-1][0] > tol:
            clusters.append([val])
        else:
            clusters[-1].append(val)

    depth_map: dict[float, int] = {}
    for depth_idx, cluster in enumerate(clusters):
        for val in cluster:
            depth_map[val] = depth_idx
    return [depth_map[val] for val in indent_values]


def _schema_columns(schema: ColumnSchemaLike) -> dict[str, ColumnInterval]:
    roles = (
        "particulars",
        "closing_dr",
        "closing_cr",
        "closing_signed",
        "credit_particulars",
        "opening_dr",
        "opening_cr",
        "opening_signed",
        "tx_signed",
        "tx_dr",
        "tx_cr",
        "unadjusted_dr",
        "unadjusted_cr",
        "adjustment_dr",
        "adjustment_cr",
    )
    out: dict[str, ColumnInterval] = {}
    for role in roles:
        iv = getattr(schema, role, None)
        if iv is not None:
            out[role] = iv
    return out


def _group_cell_tokens(tokens: tuple[GeoToken, ...], columns: dict[str, ColumnInterval]) -> list[list[GeoToken]]:
    """Split a GeoCell's tokens when adjacent tokens span distinct schema columns."""
    if not tokens:
        return []
    if len(tokens) == 1:
        return [[tokens[0]]]

    ordered_cols = sorted(columns.items(), key=lambda kv: kv[1][0])

    def _token_col(x0: float, x1: float) -> str | None:
        overlaps = [(role, _interval_overlap((x0, x1), iv)) for role, iv in ordered_cols]
        positive = [(role, ov) for role, ov in overlaps if ov > 0]
        if not positive:
            return None
        return max(positive, key=lambda item: item[1])[0]

    # Pre-merge comma/decimal OCR numeric fragments within the same physical number.
    units: list[list[GeoToken]] = [[tokens[0]]]
    for tok in tokens[1:]:
        prev_unit = units[-1]
        prev_tok = prev_unit[-1]
        gap = tok.x0 - prev_tok.x1
        ref_h = max(1.0, min(prev_tok.height, tok.height))
        prev_text = "".join(t.text for t in prev_unit)
        is_comma_split = prev_text.endswith(",") and any(ch.isdigit() for ch in tok.text) and gap <= 0.65 * ref_h
        is_dec_split = "." not in prev_text and tok.text.startswith(".") and gap <= 0.45 * ref_h
        is_drcr_tail = bool(re.fullmatch(r"(?:Dr|Cr)\.?", tok.text, re.I)) and bool(_AMOUNT_LIKE_RE.fullmatch(prev_text)) and gap <= 1.5 * ref_h
        if is_comma_split or is_dec_split or is_drcr_tail:
            prev_unit.append(tok)
        else:
            units.append([tok])

    grouped: list[list[GeoToken]] = []
    prev_role: str | None = None
    for unit in units:
        ux0 = min(t.x0 for t in unit)
        ux1 = max(t.x1 for t in unit)
        role = _token_col(ux0, ux1)
        if not grouped:
            grouped.append(list(unit))
            prev_role = role
            continue
        if role is not None and prev_role is not None and role != prev_role:
            grouped.append(list(unit))
            prev_role = role
        elif role is not None and prev_role is None:
            prev_x1 = max(t.x1 for t in grouped[-1])
            min_h = max(1.0, min(t.height for t in grouped[-1]))
            if ux0 - prev_x1 > 0.35 * min_h:
                grouped.append(list(unit))
                prev_role = role
            else:
                grouped[-1].extend(unit)
                prev_role = role
        else:
            grouped[-1].extend(unit)
            if role is not None:
                prev_role = role
    return grouped


def _resolve_span_column(
    span: _ProjectedCellSpan,
    columns: dict[str, ColumnInterval],
    page_width: float,
    source_kind: str,
) -> tuple[str | None, bool]:
    """Return `(column_role, is_straddle)` for a cell or sub-cell token span."""
    if source_kind == "excel":
        for role, iv in columns.items():
            if _interval_overlap((span.x0, span.x1), iv) > 0:
                return role, False
        return None, False

    overlaps = [(role, _interval_overlap((span.x0, span.x1), iv)) for role, iv in columns.items()]
    positive = sorted(((role, ov) for role, ov in overlaps if ov > 0), key=lambda item: item[1], reverse=True)
    if len(positive) == 1:
        return positive[0][0], False
    if len(positive) > 1:
        best_role, best_ov = positive[0]
        second_role, second_ov = positive[1]
        span_w = max(1.0, span.x1 - span.x0)
        # Significant overlap across two distinct monetary columns or particulars+money straddle.
        if second_ov > max(4.0, 0.25 * span_w):
            both_numeric = best_role != "particulars" and best_role != "credit_particulars" and second_role not in {
                "particulars",
                "credit_particulars",
            }
            if both_numeric:
                return best_role, True
            # Text + amount straddling particulars and a monetary column.
            has_words = bool(re.search(r"[A-Za-z]{3,}", re.sub(r"\b(?:Dr|Cr|INR|Rs)\b", "", span.text, flags=re.I)))
            has_digits = any(ch.isdigit() for ch in span.text)
            if has_words and has_digits:
                return best_role, True
        return best_role, False

    # Zero direct overlap: check if right-aligned dash/number sits just outside a nearby money column.
    part_x0 = columns["particulars"][0]
    if span.x1 <= part_x0 + 1.0:
        return None, False
    money_cols = [
        (role, iv)
        for role, iv in columns.items()
        if role not in {"particulars", "credit_particulars"}
    ]
    if not money_cols:
        return None, False
    tol = max(15.0, 0.03 * page_width)
    mid = (span.x0 + span.x1) / 2.0
    nearest_role, nearest_iv = min(
        money_cols,
        key=lambda item: min(abs(mid - item[1][0]), abs(mid - item[1][1]), abs(span.x1 - item[1][1])),
    )
    dist = min(abs(span.x1 - nearest_iv[0]), abs(span.x0 - nearest_iv[1]), abs(span.x1 - nearest_iv[1]))
    if dist <= tol:
        return nearest_role, False
    return None, False


def _join_token_group_text(tokens: Sequence[GeoToken]) -> str:
    if not tokens:
        return ""
    parts = [tokens[0].text]
    for prev, curr in zip(tokens[:-1], tokens[1:], strict=True):
        gap = curr.x0 - prev.x1
        ref_h = max(1.0, min(prev.height, curr.height))
        prev_txt = parts[-1]
        is_comma_split = prev_txt.endswith(",") and any(ch.isdigit() for ch in curr.text) and gap <= 0.65 * ref_h
        is_dec_split = "." not in prev_txt and curr.text.startswith(".") and gap <= 0.45 * ref_h
        sep = "" if (gap <= 0.10 * ref_h or is_comma_split or is_dec_split) else " "
        parts.append(sep + curr.text)
    return "".join(parts)


def _project_row(
    row: GeoRow,
    columns: dict[str, ColumnInterval],
    page_width: float,
    source_kind: str,
) -> tuple[dict[str, list[_ProjectedCellSpan]], list[tuple[_ProjectedCellSpan, str]]]:
    """Project row cells onto Stage 2 intervals without shifting blank cells."""
    by_col: dict[str, list[_ProjectedCellSpan]] = {}
    straddles: list[tuple[_ProjectedCellSpan, str]] = []

    for cell in row.cells:
        if isinstance(cell.raw_value, float):
            raise TypeError(f"Float amounts are forbidden in Stage 3 cell {cell.text!r}: {cell.raw_value!r}")
        if source_kind != "excel" and cell.tokens:
            for tok in cell.tokens:
                if isinstance(tok.raw_value, float):
                    raise TypeError(f"Float amounts are forbidden in Stage 3 token {tok.text!r}: {tok.raw_value!r}")
            token_groups = _group_cell_tokens(cell.tokens, columns)
            spans = [
                _ProjectedCellSpan(
                    text=_join_token_group_text(grp),
                    x0=min(t.x0 for t in grp),
                    y0=min(t.y0 for t in grp),
                    x1=max(t.x1 for t in grp),
                    y1=max(t.y1 for t in grp),
                    conf=min(t.conf for t in grp),
                    font_role=grp[0].font_role,
                )
                for grp in token_groups
            ]
        else:
            spans = [
                _ProjectedCellSpan(
                    text=cell.text,
                    x0=cell.x0,
                    y0=cell.y0,
                    x1=cell.x1,
                    y1=cell.y1,
                    conf=cell.conf,
                    font_role=cell.font_role,
                )
            ]

        for span in spans:
            role, is_straddle = _resolve_span_column(span, columns, page_width, source_kind)
            if role is None:
                continue
            by_col.setdefault(role, []).append(span)
            if is_straddle:
                straddles.append((span, role))

    return by_col, straddles


def _join_spans_text(spans: Sequence[_ProjectedCellSpan]) -> str:
    return _normalize_text(" ".join(s.text for s in spans if s.text.strip()))


def _cell_is_headerish(text: str, sig_norm: set[str]) -> bool:
    """Return True when a no-amount cell is composed only of column-header vocabulary."""
    t = _normalize_text(text)
    if not t:
        return True
    if _HEADER_WORD_RE.fullmatch(t) or t.casefold() in sig_norm or _UNIT_CELL_RE.fullmatch(t):
        return True
    words = [w for w in re.findall(r"[a-z]+", t.casefold()) if w]
    return bool(words) and all(w in _HEADER_VOCAB for w in words)


def _is_repeated_header_row(
    row: GeoRow,
    by_col: dict[str, list[_ProjectedCellSpan]],
    schema: ColumnSchemaLike,
) -> bool:
    if not row.cells:
        return True
    texts = [_normalize_text(c.text) for c in row.cells if c.text.strip()]
    if not texts:
        return True
    if all(_UNIT_CELL_RE.fullmatch(t) for t in texts):
        return True
    if any(_AMOUNT_LIKE_RE.fullmatch(t) and not re.fullmatch(r"\(\d+\)", t) for t in texts):
        return False

    sig_norm = {_normalize_text(s).casefold() for s in schema.header_signature if s.strip()}
    sig_words = {w for s in sig_norm for w in s.split() if len(w) >= 2}
    row_norm = [t.casefold() for t in texts]
    if sum(1 for t in row_norm if t in sig_norm) >= 2:
        return True
    header_hits = sum(1 for t in texts if _HEADER_WORD_RE.fullmatch(t))
    if header_hits >= 2 and header_hits == len(texts):
        return True
    if row.page_number > schema.table_start[0]:
        row_words = {w for t in row_norm for w in t.split() if len(w) >= 2}
        if sig_words and len(row_words & sig_words) >= max(2, len(sig_words) // 2) and all(
            _cell_is_headerish(t, sig_norm) for t in texts
        ):
            return True
        # Repeated header/footer bands on continuation pages (e.g. "Head Code | Head Name | Closing Balance").
        if len(texts) >= 2 and all(_cell_is_headerish(t, sig_norm) for t in texts):
            return True
    return False


def _is_banner_or_furniture_row(
    row: GeoRow,
    by_col: dict[str, list[_ProjectedCellSpan]],
    schema: ColumnSchemaLike,
) -> bool:
    full_norm = _normalize_text(row.text)
    if not full_norm:
        return True
    if _PAGE_FURNITURE_RE.search(full_norm):
        return True
    part_text = _join_spans_text(by_col.get("particulars", ()))
    if part_text and _PAGE_FURNITURE_RE.search(part_text):
        return True

    has_any_money = any(
        _AMOUNT_LIKE_RE.fullmatch(_normalize_text(c.text))
        for role, spans in by_col.items()
        if role not in {"particulars", "credit_particulars"}
        for c in spans
    )
    if not has_any_money:
        if _BANNER_LINE_RE.match(full_norm):
            return True
        if schema.entity_name and full_norm.casefold() == _normalize_text(schema.entity_name).casefold():
            return True
        if row.page_number > schema.table_start[0]:
            # Running textbook/report headers at top of continuation pages (e.g. "11.30 ADVANCED ACCOUNTING").
            if row.row_index <= 1 and len(row.cells) <= 3 and re.match(r"^\d+(?:\.\d+)?\s+[A-Z\s]{4,}$", full_norm):
                return True
    return False


def _detect_total_anchor_kind(row: GeoRow, by_col: dict[str, list[_ProjectedCellSpan]], schema: ColumnSchemaLike) -> Literal["grand_total", "plain_total", "unlabeled_pair"] | None:
    """Identify whether a row is a Grand Total / Total anchor."""
    full_norm = _normalize_text(row.text)
    if _PAGE_FURNITURE_RE.search(full_norm):
        return None
    if _GRAND_TOTAL_RE.search(full_norm):
        return "grand_total"

    left_texts: list[str] = []
    part_x0 = schema.particulars[0]
    for c in row.cells:
        if c.x1 <= part_x0 + 1.0 and not _AMOUNT_LIKE_RE.fullmatch(c.text.strip()):
            left_texts.append(_normalize_text(c.text))
    part_text = _join_spans_text(by_col.get("particulars", ()))
    credit_part_text = _join_spans_text(by_col.get("credit_particulars", ()))
    for candidate in (part_text, credit_part_text, *left_texts):
        if candidate and _PLAIN_TOTAL_RE.fullmatch(candidate):
            return "plain_total"

    # Unlabeled closing-pair total row (e.g. Dr == Cr > 0 with empty particulars on both sides).
    if schema.layout in {"closing_pair", "adjusted_derived"} and not part_text and not credit_part_text:
        dr_spans = by_col.get("closing_dr", ())
        cr_spans = by_col.get("closing_cr", ())
        if dr_spans and cr_spans:
            try:
                dr_val, _ = parse_stage3_amount(_join_spans_text(dr_spans), expected_side="dr")
                cr_val, _ = parse_stage3_amount(_join_spans_text(cr_spans), expected_side="cr")
            except (AmountParseError, TypeError):
                return None
            if dr_val > _ZERO and dr_val == cr_val:
                return "unlabeled_pair"
    return None


def _has_later_grand_total(
    remaining_rows: Sequence[tuple[PageGeometry, GeoRow]],
) -> bool:
    """Return True if a later explicit Grand Total or B/F continuation indicates this Total is mid-table."""
    for idx, (_page, row) in enumerate(remaining_rows):
        norm = _normalize_text(row.text)
        if _GRAND_TOTAL_RE.search(norm):
            return True
        if idx < 4 and re.search(r"\b(?:b\s*/\s*f|brought\s+forward)\b", norm, re.I):
            return True
        if idx > 8:
            break
    return False


def _find_table_end(
    ordered_rows: Sequence[tuple[PageGeometry, GeoRow]],
    columns: dict[str, ColumnInterval],
    schema: ColumnSchemaLike,
) -> tuple[int | None, Literal["grand_total", "plain_total", "unlabeled_pair"] | None]:
    """Locate authoritative table_end index in ordered_rows."""
    seen_data_row = False
    for idx, (page, row) in enumerate(ordered_rows):
        by_col, _ = _project_row(row, columns, page.width, page.source_kind)
        if _is_repeated_header_row(row, by_col, schema):
            continue
        anchor = _detect_total_anchor_kind(row, by_col, schema)
        if anchor == "grand_total":
            return idx, anchor
        if anchor == "plain_total" and seen_data_row:
            if not _has_later_grand_total(ordered_rows[idx + 1 :]):
                return idx, anchor
        if anchor == "unlabeled_pair" and seen_data_row:
            if not _has_later_grand_total(ordered_rows[idx + 1 :]):
                return idx, anchor
        part_text = _join_spans_text(by_col.get("particulars", ()))
        credit_part_text = _join_spans_text(by_col.get("credit_particulars", ()))
        if (part_text or credit_part_text) and not _is_banner_or_furniture_row(row, by_col, schema):
            seen_data_row = True
    return None, None


def _extract_closing_pair_or_derived(
    *,
    by_col: dict[str, list[_ProjectedCellSpan]],
    schema: ColumnSchemaLike,
    raw_dr_override: str | None = None,
    raw_cr_override: str | None = None,
    component_overrides: Mapping[str, str] | None = None,
) -> tuple[Decimal, Decimal, float, bool, list[tuple[str, str, str, float]]]:
    """Extract `(debit, credit, min_conf, had_negative, errors[(role, raw_text, reason, conf)])`."""
    errors: list[tuple[str, str, str, float]] = []
    dr_spans = by_col.get("closing_dr", ())
    cr_spans = by_col.get("closing_cr", ())
    dr_text = raw_dr_override if raw_dr_override is not None else _join_spans_text(dr_spans)
    cr_text = raw_cr_override if raw_cr_override is not None else _join_spans_text(cr_spans)
    confs = [
        100.0 if raw_dr_override is not None else min((s.conf for s in dr_spans), default=100.0),
        100.0 if raw_cr_override is not None else min((s.conf for s in cr_spans), default=100.0),
    ]

    if (
        schema.layout == "adjusted_derived"
        and not dr_text
        and not cr_text
        and schema.unadjusted_dr is not None
        and schema.unadjusted_cr is not None
        and schema.adjustment_dr is not None
        and schema.adjustment_cr is not None
    ):
        comp_specs: tuple[tuple[str, Side, int], ...] = (
            ("unadjusted_dr", "dr", 1),
            ("adjustment_dr", "dr", 1),
            ("unadjusted_cr", "cr", -1),
            ("adjustment_cr", "cr", -1),
        )
        parts: list[Decimal] = []
        comp_confs: list[float] = []
        overrides = component_overrides or {}
        for role, expected_side, sign in comp_specs:
            spans = by_col.get(role, ())
            override = overrides.get(role)
            comp_confs.append(100.0 if override is not None else min((s.conf for s in spans), default=100.0))
            raw_val = override if override is not None else _join_spans_text(spans)
            if not raw_val:
                continue
            try:
                signed_val, tag = parse_stage3_amount(raw_val, expected_side=expected_side)
            except (AmountParseError, TypeError) as exc:
                errors.append((role, raw_val, str(exc), 100.0 if override is not None else min((s.conf for s in spans), default=100.0)))
                continue
            if tag is not None:
                parts.append(abs(signed_val) if tag == "dr" else -abs(signed_val))
            else:
                parts.append(signed_val if sign == 1 else -signed_val)
        if errors:
            return _ZERO, _ZERO, min(comp_confs, default=100.0), False, errors
        net = _exact_sum(parts)
        debit = net if net > _ZERO else _ZERO
        credit = -net if net < _ZERO else _ZERO
        return debit, credit, min(comp_confs, default=100.0), False, []

    debit = _ZERO
    credit = _ZERO
    had_negative = False

    if dr_text:
        try:
            val, tag = parse_stage3_amount(dr_text, expected_side="dr")
        except AmountParseError as exc:
            errors.append(("closing_dr", dr_text, str(exc), min((s.conf for s in dr_spans), default=100.0)))
        else:
            if tag is not None:
                debit += abs(val)
            elif val < _ZERO:
                had_negative = True
                credit += abs(val)
            else:
                debit += val

    if cr_text:
        try:
            val, tag = parse_stage3_amount(cr_text, expected_side="cr")
        except AmountParseError as exc:
            errors.append(("closing_cr", cr_text, str(exc), min((s.conf for s in cr_spans), default=100.0)))
        else:
            if tag is not None:
                credit += abs(val)
            elif val < _ZERO:
                had_negative = True
                debit += abs(val)
            else:
                credit += val

    if had_negative and debit > _ZERO and credit > _ZERO:
        errors.append(
            ("closing_dr", f"{dr_text} | {cr_text}".strip(" |"), "Negative closing value collides with opposite side", min(confs, default=100.0))
        )

    return debit, credit, min(confs, default=100.0), had_negative, errors


def _extract_printed_grand_total(
    anchor_row: GeoRow,
    by_col: dict[str, list[_ProjectedCellSpan]],
    schema: ColumnSchemaLike,
    *,
    dr_override: str | None = None,
    cr_override: str | None = None,
) -> tuple[tuple[Decimal, Decimal] | None, FlaggedBox | None]:
    """Extract verbatim printed_grand_total or emit FlaggedBox(kind='grand_total') if corrupt."""
    if schema.layout in {"signed_closing", "single_amount"}:
        # Single signed-closing columns do not carry a Dr/Cr closing total pair.
        return None, None

    dr_spans = by_col.get("closing_dr", ())
    cr_spans = by_col.get("closing_cr", ())
    dr_text = dr_override if dr_override is not None else _join_spans_text(dr_spans)
    cr_text = cr_override if cr_override is not None else _join_spans_text(cr_spans)

    # Excel uncached formulas in adjusted_derived may have empty Total cells.
    if not dr_text and not cr_text:
        full_norm = _normalize_text(anchor_row.text)
        has_garbled_numbers = bool(re.search(r"\d", re.sub(_PLAIN_TOTAL_RE, "", re.sub(_GRAND_TOTAL_RE, "", full_norm))))
        if has_garbled_numbers:
            return None, FlaggedBox(
                kind="grand_total",
                page_number=anchor_row.page_number,
                row_index=anchor_row.row_index,
                bbox=anchor_row.bbox,
                raw_text=anchor_row.text,
                reason="Grand Total row has non-aligned or garbled numeric text outside closing columns",
                column_role="grand_total",
                conf=min((c.conf for c in anchor_row.cells), default=0.0),
            )
        return None, None

    if not dr_text or not cr_text:
        return None, FlaggedBox(
            kind="grand_total",
            page_number=anchor_row.page_number,
            row_index=anchor_row.row_index,
            bbox=anchor_row.bbox,
            raw_text=anchor_row.text,
            reason="Grand Total anchor is missing one closing side (Dr or Cr)",
            column_role="grand_total",
            conf=min((c.conf for c in anchor_row.cells), default=0.0),
        )

    try:
        dr_val, _ = parse_stage3_amount(dr_text, expected_side="dr")
        cr_val, _ = parse_stage3_amount(cr_text, expected_side="cr")
    except (AmountParseError, TypeError) as exc:
        return None, FlaggedBox(
            kind="grand_total",
            page_number=anchor_row.page_number,
            row_index=anchor_row.row_index,
            bbox=anchor_row.bbox,
            raw_text=anchor_row.text,
            reason=f"Unparseable Grand Total amount: {exc}",
            column_role="grand_total",
            conf=min((c.conf for c in anchor_row.cells), default=0.0),
        )

    gt_dr_conf = 100.0 if dr_override is not None else min((s.conf for s in dr_spans), default=100.0)
    gt_cr_conf = 100.0 if cr_override is not None else min((s.conf for s in cr_spans), default=100.0)
    gt_conf = min(gt_dr_conf, gt_cr_conf)
    if gt_conf < LOW_CONF_THRESHOLD:
        return None, FlaggedBox(
            kind="grand_total",
            page_number=anchor_row.page_number,
            row_index=anchor_row.row_index,
            bbox=anchor_row.bbox,
            raw_text=anchor_row.text,
            reason=f"Low-confidence Grand Total anchor (conf={gt_conf:.1f})",
            residual=abs(dr_val - cr_val),
            column_role="grand_total",
            conf=gt_conf,
        )

    if dr_val != cr_val:
        return (dr_val, cr_val), FlaggedBox(
            kind="grand_total",
            page_number=anchor_row.page_number,
            row_index=anchor_row.row_index,
            bbox=anchor_row.bbox,
            raw_text=anchor_row.text,
            reason=f"Printed Grand Total Dr ({dr_val}) != Cr ({cr_val})",
            residual=abs(dr_val - cr_val),
            column_role="grand_total",
            conf=gt_conf,
        )

    return (dr_val, cr_val), None


def _deduplicate_stream(
    entries: Sequence[ProjectedEntry],
    *,
    source_kind: str,
    row_heights: Sequence[float],
    allow_flat_dedup: bool = True,
    allow_flat_multi_child: bool = False,
    prefer_parent_on_mismatch: bool = False,
) -> tuple[list[ProjectedEntry], list[tuple[ProjectedEntry, Decimal]]]:
    """Bottom-up subtotal deduplication on one hierarchy stream.

    Returns `(kept_entries, subtotal_discrepancies)` where each discrepancy records
    `(parent_entry, parent_net_minus_children_net)` for indented parent groups whose
    children failed to reconcile exactly.
    """
    if not entries:
        return [], []
    depths = quantize_indentations(
        [e.indent_x for e in entries],
        source_kind=source_kind,
        row_heights=row_heights,
    )
    n = len(entries)
    subtree_end = list(range(1, n + 1))
    dropped = [False] * n
    discrepancies: list[tuple[ProjectedEntry, Decimal]] = []

    for idx in range(n - 1, -1, -1):
        parent = entries[idx]
        p_dr, p_cr = parent.debit, parent.credit
        if p_dr == _ZERO and p_cr == _ZERO:
            continue
        p_depth = depths[idx]
        p_rank = _FONT_HIERARCHY_RANK[parent.font_role]
        is_known_group = " ".join(parent.account_name.casefold().split()) in _TALLY_GROUPS

        # 1. Indentation-bounded subtree proof (handles single-child, multi-child, both-side, and mixed-side net).
        if idx + 1 < n and depths[idx + 1] > p_depth:
            end = idx + 1
            sum_dr = _ZERO
            sum_cr = _ZERO
            child_count = 0
            child_ranks: list[int] = []
            while end < n and depths[end] > p_depth:
                sum_dr += entries[end].debit
                sum_cr += entries[end].credit
                child_count += 1
                child_ranks.append(_FONT_HIERARCHY_RANK[entries[end].font_role])
                end = subtree_end[end]

            if child_count >= 1:
                if sum_dr == p_dr and sum_cr == p_cr:
                    subtree_end[idx] = end
                    continue
                net_parent = p_dr - p_cr
                net_children = sum_dr - sum_cr
                has_font_drop = any(p_rank > cr for cr in child_ranks)
                if net_children == net_parent and (is_known_group or has_font_drop or child_count >= 2):
                    subtree_end[idx] = end
                    continue
                if prefer_parent_on_mismatch and abs(net_parent - net_children) <= Decimal("0.50"):
                    # The group total is authoritative; keep it and retire the drifting detail.
                    for k in range(idx + 1, end):
                        if subtree_end[k] == k + 1:
                            dropped[k] = True
                    continue
                discrepancies.append((parent, net_parent - net_children))
                continue

        # 2. Flat-depth / unindented same-side proof (for known Tally groups, stronger font role, or opt-in flat multi-child).
        if not allow_flat_dedup:
            continue
        if p_dr > _ZERO and p_cr == _ZERO:
            side_attr = "debit"
            other_attr = "credit"
            remaining = p_dr
        elif p_cr > _ZERO and p_dr == _ZERO:
            side_attr = "credit"
            other_attr = "debit"
            remaining = p_cr
        else:
            continue

        child = idx + 1
        child_count = 0
        min_child_rank = p_rank
        while child < n:
            if depths[child] < p_depth:
                break
            c_entry = entries[child]
            amt = getattr(c_entry, side_attr)
            other_amt = getattr(c_entry, other_attr)
            if amt <= _ZERO or other_amt > _ZERO or amt > remaining:
                break
            min_child_rank = min(min_child_rank, _FONT_HIERARCHY_RANK[c_entry.font_role])
            remaining -= amt
            child_count += 1
            child = subtree_end[child]
            if remaining == _ZERO:
                has_font_drop = p_rank > min_child_rank
                if is_known_group or has_font_drop or (allow_flat_multi_child and child_count >= 2):
                    subtree_end[idx] = child
                break

    kept = [entries[idx] for idx in range(n) if subtree_end[idx] == idx + 1 and not dropped[idx]]
    return kept, discrepancies


def _is_continuation_entry(entry: ProjectedEntry) -> bool:
    label = " ".join(entry.account_name.casefold().split())
    compact = label.replace(" ", "")
    return bool(
        _PAGE_FURNITURE_RE.search(label)
        or compact in {"carriedover", "broughtforward", "grandtotal"}
    )


def _collapse_balanced_roots(
    entries: Sequence[ProjectedEntry],
    *,
    tolerance: Decimal = Decimal("0.50"),
) -> list[ProjectedEntry]:
    """Collapse contiguous subtrees whose net equals their parent within rounding.

    Tally prints a group total and its ledgers from the same balances, but the
    ledger columns can carry paisa rounding drift. This bottom-up pass keeps the
    authoritative group row when its descendants sum to it within ``tolerance``.
    Continuation rows (Carried/Brought Forward) are dropped. The caller must
    still verify that the returned roots tie out exactly.
    """
    n = len(entries)
    active = [True] * n
    for i in range(n - 1, -1, -1):
        if not active[i] or _is_continuation_entry(entries[i]):
            continue
        parent = entries[i]
        target = parent.debit - parent.credit
        if target == _ZERO:
            continue
        acc = _ZERO
        children = 0
        matched_end: int | None = None
        best_residual: Decimal | None = None
        j = i + 1
        while j < n and j - i <= 400:
            if active[j] and not _is_continuation_entry(entries[j]):
                acc += entries[j].debit - entries[j].credit
                children += 1
                if children >= 1:
                    residual = abs(acc - target)
                    if residual <= tolerance and (best_residual is None or residual < best_residual):
                        best_residual = residual
                        matched_end = j
                        if residual == 0:
                            break
                if abs(acc) > abs(target) + Decimal("1000000") and best_residual is not None:
                    break
            j += 1
        if matched_end is not None:
            for k in range(i + 1, matched_end + 1):
                active[k] = False
    return [
        entry
        for idx, entry in enumerate(entries)
        if active[idx] and not _is_continuation_entry(entry)
    ]


def _collapse_contiguous_exact_subtotals(
    entries: Sequence[ProjectedEntry],
    *,
    source_kind: str,
    row_heights: Sequence[float],
) -> list[ProjectedEntry]:
    """Drop exact group/subtotal duplicates when PDF indentation is inconsistent.

    Known Tally groups use the next group at the same or a shallower group depth as
    their boundary. Other rows require an exact net match with at least two following,
    visibly indented rows. Source balances are never changed; final Dr and Cr still
    have to tie exactly before this projection can pass.
    """
    active = list(entries)
    group_entries = [
        entry for entry in entries
        if " ".join(entry.account_name.casefold().split()) in _TALLY_GROUPS
    ]
    if group_entries:
        group_depths_list = quantize_indentations(
            [entry.indent_x for entry in group_entries],
            source_kind=source_kind,
            row_heights=row_heights,
        )
        group_depths = {
            (entry.page_number, entry.row_index): depth
            for entry, depth in zip(group_entries, group_depths_list, strict=True)
        }
    else:
        group_depths = {}
    positive_heights = [height for height in row_heights if height > 0]
    tolerance = max(3.5, 0.35 * statistics.median(positive_heights)) if positive_heights else 3.5

    while True:
        changed = False
        for idx in range(len(active) - 1, -1, -1):
            parent = active[idx]
            parent_key = (parent.page_number, parent.row_index)
            parent_depth = group_depths.get(parent_key)
            is_known_group = parent_depth is not None
            end = len(active)
            for child_idx in range(idx + 1, len(active)):
                child = active[child_idx]
                child_key = (child.page_number, child.row_index)
                child_depth = group_depths.get(child_key)
                if is_known_group and child_depth is not None and child_depth <= parent_depth:
                    end = child_idx
                    break
                if not is_known_group and (
                    child.indent_x < parent.indent_x - tolerance
                    or (
                        child.font_role in {"bold", "bold_italic"}
                        and child.indent_x <= parent.indent_x + tolerance
                    )
                ):
                    end = child_idx
                    break

            net = _ZERO
            for child_count, child in enumerate(active[idx + 1 : end], start=1):
                net += child.debit - child.credit
                if net != parent.debit - parent.credit:
                    continue
                descendants = active[idx + 1 : idx + child_count + 1]
                has_indent_evidence = any(
                    descendant.indent_x > parent.indent_x + 1.0
                    for descendant in descendants
                )
                if is_known_group or (child_count >= 2 and has_indent_evidence):
                    del active[idx]
                    changed = True
                    break
        if not changed:
            return active


def _build_suspect_boxes(
    *,
    explicit_flags: Sequence[FlaggedBox],
    kept_entries: Sequence[ProjectedEntry],
    discrepancies: Sequence[tuple[ProjectedEntry, Decimal]],
    gt_row: GeoRow | None,
    gt_flag: FlaggedBox | None,
    printed_grand_total: tuple[Decimal, Decimal] | None,
    debit_sum: Decimal,
    credit_sum: Decimal,
) -> tuple[FlaggedBox, ...]:
    """Identify only the suspect FlaggedBoxes explaining the tie-out failure."""
    boxes: dict[tuple[int, int], FlaggedBox] = {}

    def _add(box: FlaggedBox) -> None:
        key = (box.page_number, box.row_index)
        existing = boxes.get(key)
        if existing is None:
            boxes[key] = box
            return
        new_prio = _FLAG_PRIORITY.get(box.kind, 9)
        old_prio = _FLAG_PRIORITY.get(existing.kind, 9)
        if new_prio < old_prio or (new_prio == old_prio and box.conf < existing.conf):
            boxes[key] = box

    if gt_flag is not None:
        _add(gt_flag)
    for box in explicit_flags:
        _add(box)

    imbalance = debit_sum - credit_sum
    dr_gap = (debit_sum - printed_grand_total[0]) if printed_grand_total is not None else None
    cr_gap = (credit_sum - printed_grand_total[1]) if printed_grand_total is not None else None
    residual = max(
        abs(imbalance),
        abs(dr_gap) if dr_gap is not None else _ZERO,
        abs(cr_gap) if cr_gap is not None else _ZERO,
    )

    if gt_row is not None and gt_flag is None and printed_grand_total is not None:
        if debit_sum != printed_grand_total[0] or credit_sum != printed_grand_total[1]:
            if not explicit_flags:
                _add(
                    FlaggedBox(
                        kind="grand_total",
                        page_number=gt_row.page_number,
                        row_index=gt_row.row_index,
                        bbox=gt_row.bbox,
                        raw_text=gt_row.text,
                        reason=(
                            f"Line totals (Dr {debit_sum}, Cr {credit_sum}) do not match "
                            f"printed Grand Total (Dr {printed_grand_total[0]}, Cr {printed_grand_total[1]})"
                        ),
                        residual=residual,
                        column_role="grand_total",
                        conf=min((c.conf for c in gt_row.cells), default=100.0),
                    )
                )

    for parent, sub_residual in discrepancies:
        _add(
            FlaggedBox(
                kind="subtotal_mismatch",
                page_number=parent.page_number,
                row_index=parent.row_index,
                bbox=parent.bbox,
                raw_text=parent.account_name,
                reason=f"Parent subtotal {parent.account_name!r} differs from indented children by {sub_residual}",
                residual=abs(sub_residual),
                column_role="particulars",
                conf=parent.conf,
            )
        )

    # Pinpoint rows matching exact discrepancy residual or half-residual (side swap) when no unparseable cells already explain the gap.
    half_imbalance = abs(imbalance) / _TWO if imbalance != _ZERO else None
    if not explicit_flags:
        for entry in kept_entries:
            net_amt = abs(entry.debit - entry.credit)
            if net_amt == _ZERO:
                continue
            if dr_gap is not None and cr_gap is not None:
                if dr_gap != _ZERO and cr_gap == _ZERO and entry.debit == abs(dr_gap):
                    _add(
                        FlaggedBox(
                            kind="residual_match",
                            page_number=entry.page_number,
                            row_index=entry.row_index,
                            bbox=entry.bbox,
                            raw_text=f"{entry.account_name} ({entry.debit})",
                            reason=f"Debit balance {entry.debit} equals exact debit discrepancy {abs(dr_gap)}",
                            residual=abs(dr_gap),
                            column_role="closing_dr",
                            conf=entry.conf,
                        )
                    )
                elif cr_gap != _ZERO and dr_gap == _ZERO and entry.credit == abs(cr_gap):
                    _add(
                        FlaggedBox(
                            kind="residual_match",
                            page_number=entry.page_number,
                            row_index=entry.row_index,
                            bbox=entry.bbox,
                            raw_text=f"{entry.account_name} ({entry.credit})",
                            reason=f"Credit balance {entry.credit} equals exact credit discrepancy {abs(cr_gap)}",
                            residual=abs(cr_gap),
                            column_role="closing_cr",
                            conf=entry.conf,
                        )
                    )
                elif dr_gap != _ZERO and cr_gap != _ZERO and half_imbalance is not None and net_amt == half_imbalance:
                    _add(
                        FlaggedBox(
                            kind="residual_match",
                            page_number=entry.page_number,
                            row_index=entry.row_index,
                            bbox=entry.bbox,
                            raw_text=f"{entry.account_name} ({net_amt})",
                            reason=f"Balance {net_amt} equals half the Dr/Cr imbalance {abs(imbalance)} (possible side swap)",
                            residual=abs(imbalance),
                            column_role="closing_dr" if entry.debit > _ZERO else "closing_cr",
                            conf=entry.conf,
                        )
                    )
            elif imbalance != _ZERO and (net_amt == abs(imbalance) or (half_imbalance is not None and net_amt == half_imbalance)):
                _add(
                    FlaggedBox(
                        kind="residual_match",
                        page_number=entry.page_number,
                        row_index=entry.row_index,
                        bbox=entry.bbox,
                        raw_text=f"{entry.account_name} ({net_amt})",
                        reason=f"Balance {net_amt} matches tie-out residual {abs(imbalance)}",
                        residual=abs(imbalance),
                        column_role="closing_dr" if entry.debit > _ZERO else "closing_cr",
                        conf=entry.conf,
                    )
                )

    # Also add any scanned/low-confidence entries when tie-out still lacks a targeted suspect.
    if not boxes:
        low_conf_entries = [e for e in kept_entries if e.conf < 85.0]
        for entry in sorted(low_conf_entries, key=lambda e: e.conf)[:5]:
            _add(
                FlaggedBox(
                    kind="low_confidence",
                    page_number=entry.page_number,
                    row_index=entry.row_index,
                    bbox=entry.bbox,
                    raw_text=f"{entry.account_name} (Dr {entry.debit}, Cr {entry.credit})",
                    reason=f"Low OCR confidence ({entry.conf:.1f}) in unbalanced Trial Balance",
                    residual=residual,
                    column_role="closing_dr" if entry.debit > _ZERO else "closing_cr",
                    conf=entry.conf,
                )
            )

    # Last resort: restrict fallback suspects strictly to mismatched side(s).
    if not boxes:
        suspect_dr = dr_gap != _ZERO if dr_gap is not None else imbalance != _ZERO
        suspect_cr = cr_gap != _ZERO if cr_gap is not None else imbalance != _ZERO
        for entry in kept_entries:
            if (suspect_dr and entry.debit > _ZERO) or (suspect_cr and entry.credit > _ZERO):
                _add(
                    FlaggedBox(
                        kind="imbalance_suspect",
                        page_number=entry.page_number,
                        row_index=entry.row_index,
                        bbox=entry.bbox,
                        raw_text=f"{entry.account_name} (Dr {entry.debit}, Cr {entry.credit})",
                        reason=f"Row on imbalanced side (residual {residual})",
                        residual=residual,
                        column_role="closing_dr" if entry.debit > _ZERO else "closing_cr",
                        conf=entry.conf,
                    )
                )

    ordered = sorted(
        boxes.values(),
        key=lambda b: (_FLAG_PRIORITY.get(b.kind, 9), b.conf, b.page_number, b.row_index),
    )
    return tuple(
        FlaggedBox(
            kind=b.kind,
            page_number=b.page_number,
            row_index=b.row_index,
            bbox=b.bbox,
            raw_text=b.raw_text,
            reason=b.reason,
            residual=residual if b.residual is None else b.residual,
            column_role=b.column_role,
            conf=b.conf,
        )
        for b in ordered
    )


def _expected_closing_from_identity(
    by_col: dict[str, list[_ProjectedCellSpan]],
    schema: ColumnSchemaLike,
    *,
    page_number: int,
    row_index: int,
    patches: Mapping[tuple[int, int, str], str],
    closing_magnitude: Decimal | None = None,
) -> Decimal | None:
    """Compute expected signed closing (Dr > 0, Cr < 0) from Opening + Tx_Dr - Tx_Cr.

    When the Opening cell is unsigned, both opening sides are consistent with the
    arithmetic; ``closing_magnitude`` (the printed unsigned closing) disambiguates
    them by keeping the side whose result matches the printed amount.
    """
    has_op = schema.opening_signed is not None or (
        schema.opening_dr is not None and schema.opening_cr is not None
    )
    has_tx = schema.tx_signed is not None or schema.tx_dr is not None or schema.tx_cr is not None
    if not (has_op and has_tx):
        return None

    def _txt(role: str) -> str:
        ov = patches.get((page_number, row_index, role))
        return ov if ov is not None else _join_spans_text(by_col.get(role, ()))

    def _tx_net() -> Decimal | None:
        if schema.tx_signed is not None:
            raw = _txt("tx_signed")
            if not raw:
                return _ZERO
            value, tag = parse_stage3_amount(raw)
            if value == _ZERO:
                return _ZERO
            if tag == "dr":
                return abs(value)
            if tag == "cr":
                return -abs(value)
            return value if value < _ZERO else None
        td_raw, tc_raw = _txt("tx_dr"), _txt("tx_cr")
        td_val, _ = parse_stage3_amount(td_raw, expected_side="dr") if td_raw else (_ZERO, None)
        tc_val, _ = parse_stage3_amount(tc_raw, expected_side="cr") if tc_raw else (_ZERO, None)
        return abs(td_val) - abs(tc_val)

    try:
        if schema.opening_signed is not None:
            op_raw = _txt("opening_signed")
            if not op_raw:
                op_net = _ZERO
            else:
                op_val, op_side = parse_stage3_amount(op_raw)
                if op_val == _ZERO:
                    op_net = _ZERO
                elif op_side == "cr" or (op_side is None and op_val < _ZERO):
                    op_net = -abs(op_val)
                elif op_side == "dr":
                    op_net = abs(op_val)
                else:
                    # Unsigned opening: the arithmetic sign is ambiguous. When the printed
                    # closing amount is available, keep the opening side that reproduces it.
                    if closing_magnitude is None:
                        return None
                    try:
                        tx_net = _tx_net()
                    except (AmountParseError, TypeError):
                        return None
                    if tx_net is None:
                        return None
                    candidates = [abs(op_val) + tx_net, -abs(op_val) + tx_net]
                    matches = [c for c in candidates if abs(abs(c) - abs(closing_magnitude)) <= Decimal("0.50")]
                    if len(matches) != 1:
                        return None
                    return matches[0]
        else:
            od_raw, oc_raw = _txt("opening_dr"), _txt("opening_cr")
            od_val, _ = parse_stage3_amount(od_raw, expected_side="dr") if od_raw else (_ZERO, None)
            oc_val, _ = parse_stage3_amount(oc_raw, expected_side="cr") if oc_raw else (_ZERO, None)
            op_net = abs(od_val) - abs(oc_val)

        tx_net = _tx_net()
    except (AmountParseError, TypeError):
        return None
    if tx_net is None:
        return None
    return op_net + tx_net


def reconcile_stage3(
    geometry: DocumentGeometry,
    schema: ColumnSchemaLike,
    *,
    source_doc_id: str,
    entity_name: str | None = None,
    financial_year_start: date | None = None,
    financial_year_end: date | None = None,
    timestamp: datetime | None = None,
    cell_patches: Mapping[tuple[int, int, str], str] | None = None,
) -> TrialBalance | Stage3FlagReport:
    """Execute deterministic Stage 3 projection, Grand Total anchoring, dedup, and Decimal tie-out."""
    if not geometry.pages:
        raise Stage3ReconciliationError("DocumentGeometry contains no pages")
    if not source_doc_id.strip():
        raise ValueError("source_doc_id must be non-empty")
    audit_time = timestamp or datetime.now(timezone.utc)
    if audit_time.tzinfo is None or audit_time.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")

    metadata = getattr(schema, "metadata", {})
    raw_multiplier = metadata.get("amount_multiplier", "1") if isinstance(metadata, Mapping) else "1"
    try:
        amount_multiplier = Decimal(str(raw_multiplier))
    except InvalidOperation as exc:
        raise Stage3ReconciliationError(f"Invalid amount multiplier: {raw_multiplier!r}") from exc
    if not amount_multiplier.is_finite() or amount_multiplier <= _ZERO:
        raise Stage3ReconciliationError(f"Invalid amount multiplier: {raw_multiplier!r}")

    columns = _schema_columns(schema)
    ordered_rows: list[tuple[PageGeometry, GeoRow]] = [
        (page, row)
        for page in geometry.pages
        for row in page.rows
        if (row.page_number, row.row_index) >= schema.table_start
    ]
    if not ordered_rows:
        raise Stage3ReconciliationError(f"No rows at or after table_start {schema.table_start}")

    table_end_idx, anchor_kind = _find_table_end(ordered_rows, columns, schema)
    anchor_pair = ordered_rows[table_end_idx] if table_end_idx is not None else None
    body_rows = ordered_rows[:table_end_idx] if table_end_idx is not None else ordered_rows

    # Pass 1: Hard-reject any Difference in Opening Balances BEFORE deduplication or balancing.
    patches = dict(cell_patches or {})
    projected_cache: list[tuple[PageGeometry, GeoRow, dict[str, list[_ProjectedCellSpan]], list[tuple[_ProjectedCellSpan, str]]]] = []
    for page, row in body_rows:
        by_col, straddles = _project_row(row, columns, page.width, page.source_kind)
        if _is_repeated_header_row(row, by_col, schema):
            continue
        for label_role in ("particulars", "credit_particulars"):
            patched_label = patches.get((row.page_number, row.row_index, label_role))
            raw_label = patched_label if patched_label is not None else " ".join(
                s.text for s in by_col.get(label_role, ()) if s.text.strip()
            )
            if raw_label:
                reject_opening_difference(raw_label)
                reject_opening_difference(_normalize_text(raw_label))
        if not by_col.get("particulars") and not by_col.get("credit_particulars"):
            raw_full = row.text
            if raw_full:
                reject_opening_difference(raw_full)
                reject_opening_difference(_normalize_text(raw_full))
        if _is_banner_or_furniture_row(row, by_col, schema):
            continue
        projected_cache.append((page, row, by_col, straddles))

    # ERP exports frequently wrap a long ledger name onto the line below its closing row, leaving
    # the amount row without any Particulars text. Attach the following label-only row(s) to the
    # amount row instead of flagging it as label-less (and never consume a row that carries money).
    label_overrides: dict[tuple[int, int], str] = {}
    consumed_label_rows: set[tuple[int, int]] = set()
    for idx, (_page, row, by_col, _straddles) in enumerate(projected_cache):
        key = (row.page_number, row.row_index)
        if key in consumed_label_rows:
            continue
        if patches.get((row.page_number, row.row_index, "particulars")) is not None:
            continue
        if by_col.get("particulars") or by_col.get("credit_particulars"):
            continue
        if not any(by_col.get(role) for role in ("closing_dr", "closing_cr", "closing_signed")):
            continue
        continuation: list[str] = []
        for next_idx in range(idx + 1, min(idx + 4, len(projected_cache))):
            n_page, n_row, n_by_col, _ = projected_cache[next_idx]
            n_key = (n_row.page_number, n_row.row_index)
            if n_key in consumed_label_rows:
                break
            n_part = _join_spans_text(n_by_col.get("particulars", ()))
            if (
                not n_part
                or n_by_col.get("credit_particulars")
                or _AMOUNT_LIKE_RE.fullmatch(n_part)
                or not re.search(r"[A-Za-z]", n_part)
            ):
                break
            if any(n_by_col.get(role) for role in _MONEY_ROLES):
                break
            continuation.append(n_part)
            consumed_label_rows.add(n_key)
        if continuation:
            label_overrides[key] = _normalize_text(" ".join(continuation))

    explicit_flags: list[FlaggedBox] = []
    main_entries: list[ProjectedEntry] = []
    t_debit_entries: list[ProjectedEntry] = []
    t_credit_entries: list[ProjectedEntry] = []
    row_heights: list[float] = []
    expected_by_key: dict[tuple[int, int], Decimal] = {}

    if schema.layout in {"signed_closing", "single_amount"}:
        # Determine whether closing_signed uses explicit Dr/Cr suffixes or numeric signs.
        closing_texts = [
            patches.get((row.page_number, row.row_index, "closing_signed"))
            or _join_spans_text(by_col.get("closing_signed", ()))
            for _, row, by_col, _ in projected_cache
        ]
        has_dr_cr_tags = any(re.search(r"\b(?:Dr|Cr)\.?\s*$", t, re.I) for t in closing_texts if t)
        has_negative_signs = any(
            t.startswith("-") or (t.startswith("(") and t.endswith(")"))
            for t in closing_texts
            if t
        )
        require_tags = schema.layout == "signed_closing" and (has_dr_cr_tags or not has_negative_signs)
    else:
        require_tags = False

    pending_t_credit_label: tuple[str, float, FontRole, tuple[float, float, float, float]] | None = None

    for page, row, by_col, straddles in projected_cache:
        if (row.page_number, row.row_index) in consumed_label_rows:
            continue
        row_h = row.bbox[3] - row.bbox[1]
        if row_h > 0:
            row_heights.append(row_h)

        # Record any column straddle flags first when the straddle involves non-clean tokens.
        for span, role in straddles:
            if (row.page_number, row.row_index, role) in patches:
                continue
            if span.conf < LOW_CONF_THRESHOLD or any(ch.isalpha() for ch in re.sub(r"\b(?:Dr|Cr|INR|Rs)\b", "", span.text, flags=re.I)):
                explicit_flags.append(
                    FlaggedBox(
                        kind="column_straddle",
                        page_number=row.page_number,
                        row_index=row.row_index,
                        bbox=row.bbox,
                        raw_text=span.text,
                        reason=f"Cell text {span.text!r} straddles column boundary near {role}",
                        column_role=role,
                        conf=span.conf,
                    )
                )

        if schema.is_t_account:
            # Left (Debit) side stream.
            left_spans = by_col.get("particulars", ())
            dr_spans = by_col.get("closing_dr", ())
            left_ov = patches.get((row.page_number, row.row_index, "particulars"))
            left_label = _normalize_text(left_ov) if left_ov is not None else _join_spans_text(left_spans)
            if not left_label:
                left_label = label_overrides.get((row.page_number, row.row_index), "")
            dr_override = patches.get((row.page_number, row.row_index, "closing_dr"))
            dr_text = dr_override if dr_override is not None else _join_spans_text(dr_spans)
            dr_eff_conf = 100.0 if dr_override is not None else min((s.conf for s in dr_spans), default=100.0)

            if left_label and dr_text:
                try:
                    dr_val, tag = parse_stage3_amount(dr_text, expected_side="dr")
                except (AmountParseError, TypeError) as exc:
                    explicit_flags.append(
                        FlaggedBox(
                            kind="unparseable_amount",
                            page_number=row.page_number,
                            row_index=row.row_index,
                            bbox=row.bbox,
                            raw_text=dr_text,
                            reason=f"Unparseable T-account debit amount for {left_label!r}: {exc}",
                            column_role="closing_dr",
                            conf=dr_eff_conf,
                        )
                    )
                else:
                    if dr_eff_conf < LOW_CONF_THRESHOLD:
                        explicit_flags.append(
                            FlaggedBox(
                                kind="low_confidence",
                                page_number=row.page_number,
                                row_index=row.row_index,
                                bbox=row.bbox,
                                raw_text=dr_text,
                                reason=f"Low-confidence debit cell for {left_label!r} (conf={dr_eff_conf:.1f})",
                                column_role="closing_dr",
                                conf=dr_eff_conf,
                            )
                        )
                    debit = abs(dr_val) if (tag is not None or dr_val >= _ZERO) else _ZERO
                    credit = abs(dr_val) if (tag is None and dr_val < _ZERO) else _ZERO
                    if debit != _ZERO or credit != _ZERO:
                        ix = (left_spans[0].x0 if left_spans else schema.particulars[0]) if page.source_kind != "excel" else row.indent_x
                        l_font = left_spans[0].font_role if left_spans else row.font_role
                        t_debit_entries.append(
                            ProjectedEntry(
                                page_number=row.page_number,
                                row_index=row.row_index,
                                bbox=row.bbox,
                                account_name=left_label,
                                debit=debit,
                                credit=credit,
                                indent_x=ix,
                                font_role=l_font,
                                side_stream="t_debit",
                                conf=dr_eff_conf,
                            )
                        )
            elif not left_label and dr_text:
                try:
                    dr_val, _ = parse_stage3_amount(dr_text, expected_side="dr")
                except (AmountParseError, TypeError):
                    dr_val = None
                if dr_val is None or dr_val != _ZERO:
                    explicit_flags.append(
                        FlaggedBox(
                            kind="unparseable_amount",
                            page_number=row.page_number,
                            row_index=row.row_index,
                            bbox=row.bbox,
                            raw_text=dr_text,
                            reason="T-account debit amount without account label",
                            column_role="closing_dr",
                            conf=dr_eff_conf,
                        )
                    )

            # Right (Credit) side stream.
            right_spans = by_col.get("credit_particulars", ())
            cr_spans = by_col.get("closing_cr", ())
            right_ov = patches.get((row.page_number, row.row_index, "credit_particulars"))
            right_label = _normalize_text(right_ov) if right_ov is not None else _join_spans_text(right_spans)
            cr_override = patches.get((row.page_number, row.row_index, "closing_cr"))
            cr_text = cr_override if cr_override is not None else _join_spans_text(cr_spans)
            cr_eff_conf = 100.0 if cr_override is not None else min((s.conf for s in cr_spans), default=100.0)

            if right_label and not cr_text:
                # Retain pending wrapped label on credit side (e.g. "Equity Shares" / "Depreciation provision:").
                r_ix = right_spans[0].x0 if right_spans else (schema.credit_particulars[0] if schema.credit_particulars else row.indent_x)
                r_font = right_spans[0].font_role if right_spans else row.font_role
                r_box = _union_boxes([(sp.x0, sp.y0, sp.x1, sp.y1) for sp in right_spans]) if right_spans else row.bbox
                if pending_t_credit_label is not None and abs(r_ix - pending_t_credit_label[1]) <= 4.0 and r_font == pending_t_credit_label[2]:
                    pending_t_credit_label = (
                        f"{pending_t_credit_label[0]} {right_label}",
                        min(pending_t_credit_label[1], r_ix),
                        pending_t_credit_label[2],
                        _union_boxes([pending_t_credit_label[3], r_box]),
                    )
                else:
                    pending_t_credit_label = (right_label, r_ix, r_font, r_box)
            elif right_label and cr_text:
                r_ix = right_spans[0].x0 if right_spans else (schema.credit_particulars[0] if schema.credit_particulars else row.indent_x)
                r_font = right_spans[0].font_role if right_spans else row.font_role
                combined_label = right_label
                combined_bbox = row.bbox
                if pending_t_credit_label is not None:
                    p_txt, p_ix, p_font, p_bbox = pending_t_credit_label
                    if (abs(r_ix - p_ix) <= 4.0 and r_font == p_font) or p_txt.endswith(":"):
                        combined_label = f"{p_txt} {right_label}"
                        combined_bbox = _union_boxes([p_bbox, row.bbox])
                    pending_t_credit_label = None

                try:
                    cr_val, tag = parse_stage3_amount(cr_text, expected_side="cr")
                except (AmountParseError, TypeError) as exc:
                    explicit_flags.append(
                        FlaggedBox(
                            kind="unparseable_amount",
                            page_number=row.page_number,
                            row_index=row.row_index,
                            bbox=combined_bbox,
                            raw_text=cr_text,
                            reason=f"Unparseable T-account credit amount for {combined_label!r}: {exc}",
                            column_role="closing_cr",
                            conf=cr_eff_conf,
                        )
                    )
                else:
                    if cr_eff_conf < LOW_CONF_THRESHOLD:
                        explicit_flags.append(
                            FlaggedBox(
                                kind="low_confidence",
                                page_number=row.page_number,
                                row_index=row.row_index,
                                bbox=combined_bbox,
                                raw_text=cr_text,
                                reason=f"Low-confidence credit cell for {combined_label!r} (conf={cr_eff_conf:.1f})",
                                column_role="closing_cr",
                                conf=cr_eff_conf,
                            )
                        )
                    credit = abs(cr_val) if (tag is not None or cr_val >= _ZERO) else _ZERO
                    debit = abs(cr_val) if (tag is None and cr_val < _ZERO) else _ZERO
                    if debit != _ZERO or credit != _ZERO:
                        t_credit_entries.append(
                            ProjectedEntry(
                                page_number=row.page_number,
                                row_index=row.row_index,
                                bbox=combined_bbox,
                                account_name=combined_label,
                                debit=debit,
                                credit=credit,
                                indent_x=r_ix,
                                font_role=r_font,
                                side_stream="t_credit",
                                conf=cr_eff_conf,
                            )
                        )
            else:
                pending_t_credit_label = None
                if not right_label and cr_text:
                    try:
                        cr_val, _ = parse_stage3_amount(cr_text, expected_side="cr")
                    except (AmountParseError, TypeError):
                        cr_val = None
                    if cr_val is None or cr_val != _ZERO:
                        explicit_flags.append(
                            FlaggedBox(
                                kind="unparseable_amount",
                                page_number=row.page_number,
                                row_index=row.row_index,
                                bbox=row.bbox,
                                raw_text=cr_text,
                                reason="T-account credit amount without account label",
                                column_role="closing_cr",
                                conf=cr_eff_conf,
                            )
                        )
            continue

        # Standard single-table layout (closing_pair, adjusted_derived, signed_closing, single_amount).
        part_spans = by_col.get("particulars", ())
        part_ov = patches.get((row.page_number, row.row_index, "particulars"))
        account_name = _normalize_text(part_ov) if part_ov is not None else _join_spans_text(part_spans)
        if not account_name:
            account_name = label_overrides.get((row.page_number, row.row_index), "")

        if schema.layout in {"closing_pair", "adjusted_derived"}:
            dr_ov = patches.get((row.page_number, row.row_index, "closing_dr"))
            cr_ov = patches.get((row.page_number, row.row_index, "closing_cr"))
            comp_ovs = {
                role: patches[(row.page_number, row.row_index, role)]
                for role in ("unadjusted_dr", "unadjusted_cr", "adjustment_dr", "adjustment_cr")
                if (row.page_number, row.row_index, role) in patches
            }
            debit, credit, min_conf, had_neg, errs = _extract_closing_pair_or_derived(
                by_col=by_col,
                schema=schema,
                raw_dr_override=dr_ov,
                raw_cr_override=cr_ov,
                component_overrides=comp_ovs,
            )
            for err_role, raw_txt, reason, err_conf in errs:
                explicit_flags.append(
                    FlaggedBox(
                        kind="unparseable_amount",
                        page_number=row.page_number,
                        row_index=row.row_index,
                        bbox=row.bbox,
                        raw_text=raw_txt,
                        reason=f"{reason} (account={account_name or '<blank>'})",
                        column_role=err_role,
                        conf=err_conf,
                    )
                )
            if errs:
                continue
            if not account_name:
                if debit != _ZERO or credit != _ZERO:
                    explicit_flags.append(
                        FlaggedBox(
                            kind="unparseable_amount",
                            page_number=row.page_number,
                            row_index=row.row_index,
                            bbox=row.bbox,
                            raw_text=row.text,
                            reason="Closing amount row has no Particulars account label",
                            column_role="particulars",
                            conf=min_conf,
                        )
                    )
                continue
            if min_conf < LOW_CONF_THRESHOLD and (debit != _ZERO or credit != _ZERO):
                explicit_flags.append(
                    FlaggedBox(
                        kind="low_confidence",
                        page_number=row.page_number,
                        row_index=row.row_index,
                        bbox=row.bbox,
                        raw_text=row.text,
                        reason=f"Low-confidence closing cell for {account_name!r} (conf={min_conf:.1f})",
                        column_role="closing_dr" if debit >= credit else "closing_cr",
                        conf=min_conf,
                    )
                )
            if debit == _ZERO and credit == _ZERO:
                continue
            ix = (
                row.indent_x
                if page.source_kind == "excel" and int(row.indent_x) == int(schema.particulars[0])
                else (part_spans[0].x0 if part_spans else schema.particulars[0])
            )
            p_font = part_spans[0].font_role if part_spans else row.font_role
            main_entries.append(
                ProjectedEntry(
                    page_number=row.page_number,
                    row_index=row.row_index,
                    bbox=row.bbox,
                    account_name=account_name,
                    debit=debit,
                    credit=credit,
                    indent_x=ix,
                    font_role=p_font,
                    conf=min_conf,
                    had_negative_closing=had_neg,
                )
            )
            exp_val = _expected_closing_from_identity(
                by_col, schema, page_number=row.page_number, row_index=row.row_index, patches=patches
            )
            if exp_val is not None:
                expected_by_key[(row.page_number, row.row_index)] = exp_val
            continue

        # signed_closing or single_amount layout.
        signed_spans = by_col.get("closing_signed", ())
        signed_ov = patches.get((row.page_number, row.row_index, "closing_signed"))
        signed_text = signed_ov if signed_ov is not None else _join_spans_text(signed_spans)
        signed_conf = 100.0 if signed_ov is not None else min((s.conf for s in signed_spans), default=100.0)
        if not signed_text:
            continue
        if not account_name:
            try:
                val_only, _ = parse_stage3_amount(signed_text)
            except (AmountParseError, TypeError):
                val_only = None
            if val_only is None or val_only != _ZERO:
                explicit_flags.append(
                    FlaggedBox(
                        kind="unparseable_amount",
                        page_number=row.page_number,
                        row_index=row.row_index,
                        bbox=row.bbox,
                        raw_text=row.text,
                        reason="Signed closing amount row has no Particulars account label",
                        column_role="particulars",
                        conf=signed_conf,
                    )
                )
            continue

        try:
            signed_val, tag = parse_stage3_amount(signed_text, require_side_for_signed=require_tags)
        except (AmountParseError, TypeError) as exc:
            healed = False
            mag: Decimal | None = None
            m_clip = _CLIPPED_SUFFIX_RE.fullmatch(signed_text.strip())
            if m_clip is not None:
                try:
                    mag = Decimal(m_clip.group(1).replace(",", ""))
                except InvalidOperation:
                    mag = None
            else:
                try:
                    mag, _ = parse_stage3_amount(signed_text, require_side_for_signed=False)
                except (AmountParseError, TypeError):
                    mag = None
            exp_val = _expected_closing_from_identity(
                by_col, schema, page_number=row.page_number, row_index=row.row_index,
                patches=patches, closing_magnitude=mag,
            )
            if exp_val is not None and mag is not None and abs(abs(exp_val) - abs(mag)) <= Decimal("0.50"):
                signed_val = abs(mag)
                tag = "dr" if exp_val >= _ZERO else "cr"
                healed = True
            if not healed:
                kind = "missing_side" if "requires Dr/Cr suffix" in str(exc) else "unparseable_amount"
                explicit_flags.append(
                    FlaggedBox(
                        kind=kind,
                        page_number=row.page_number,
                        row_index=row.row_index,
                        bbox=row.bbox,
                        raw_text=signed_text,
                        reason=f"{exc} (account={account_name!r})",
                        column_role="closing_signed",
                        conf=signed_conf,
                    )
                )
                continue

        if signed_conf < LOW_CONF_THRESHOLD and signed_val != _ZERO:
            explicit_flags.append(
                FlaggedBox(
                    kind="low_confidence",
                    page_number=row.page_number,
                    row_index=row.row_index,
                    bbox=row.bbox,
                    raw_text=signed_text,
                    reason=f"Low-confidence closing cell for {account_name!r} (conf={signed_conf:.1f})",
                    column_role="closing_signed",
                    conf=signed_conf,
                )
            )

        if signed_val == _ZERO:
            continue
        if tag == "cr" or (tag is None and signed_val < _ZERO):
            debit, credit = _ZERO, abs(signed_val)
        else:
            debit, credit = abs(signed_val), _ZERO

        ix = (
            row.indent_x
            if page.source_kind == "excel" and int(row.indent_x) == int(schema.particulars[0])
            else (part_spans[0].x0 if part_spans else schema.particulars[0])
        )
        p_font = part_spans[0].font_role if part_spans else row.font_role
        main_entries.append(
            ProjectedEntry(
                page_number=row.page_number,
                row_index=row.row_index,
                bbox=row.bbox,
                account_name=account_name,
                debit=debit,
                credit=credit,
                indent_x=ix,
                font_role=p_font,
                conf=signed_conf,
            )
        )
        exp_val = _expected_closing_from_identity(
            by_col, schema, page_number=row.page_number, row_index=row.row_index, patches=patches
        )
        if exp_val is not None:
            expected_by_key[(row.page_number, row.row_index)] = exp_val

    if amount_multiplier != Decimal("1"):
        main_entries = [replace(entry, debit=entry.debit * amount_multiplier, credit=entry.credit * amount_multiplier)
                        for entry in main_entries]
        t_debit_entries = [replace(entry, debit=entry.debit * amount_multiplier, credit=entry.credit * amount_multiplier)
                           for entry in t_debit_entries]
        t_credit_entries = [replace(entry, debit=entry.debit * amount_multiplier, credit=entry.credit * amount_multiplier)
                            for entry in t_credit_entries]
        expected_by_key = {key: value * amount_multiplier for key, value in expected_by_key.items()}

    # Extract printed Grand Total verbatim from table_end anchor.
    gt_row: GeoRow | None = None
    printed_grand_total: tuple[Decimal, Decimal] | None = None
    gt_flag: FlaggedBox | None = None
    if anchor_pair is not None:
        gt_page, gt_row = anchor_pair
        gt_by_col, _ = _project_row(gt_row, columns, gt_page.width, gt_page.source_kind)
        printed_grand_total, gt_flag = _extract_printed_grand_total(
            gt_row,
            gt_by_col,
            schema,
            dr_override=patches.get((gt_row.page_number, gt_row.row_index, "closing_dr")),
            cr_override=patches.get((gt_row.page_number, gt_row.row_index, "closing_cr")),
        )
        if printed_grand_total is not None and amount_multiplier != Decimal("1"):
            printed_grand_total = (
                printed_grand_total[0] * amount_multiplier,
                printed_grand_total[1] * amount_multiplier,
            )

    # Bottom-up subtotal deduplication.
    source_kind = geometry.pages[0].source_kind
    if schema.is_t_account:
        kept_dr, disc_dr = _deduplicate_stream(t_debit_entries, source_kind=source_kind, row_heights=row_heights)
        kept_cr, disc_cr = _deduplicate_stream(t_credit_entries, source_kind=source_kind, row_heights=row_heights)
        kept = kept_dr + kept_cr
        discrepancies = disc_dr + disc_cr
    else:
        kept, discrepancies = _deduplicate_stream(main_entries, source_kind=source_kind, row_heights=row_heights)

    debit_sum = _exact_sum([e.debit for e in kept])
    credit_sum = _exact_sum([e.credit for e in kept])

    # An explicit "Grand Total" is authoritative for the closing pair. A plain "Total" row may be a
    # gross column total (for example opening + transactions printed under Closing), so the exact
    # line-level Dr == Cr invariant governs tie-out there and the printed pair stays diagnostic.
    printed_authoritative = anchor_kind == "grand_total"

    # If strict hierarchy dedup did not balance, test indentation-only and flat multi-child proofs against exact tie-out.
    strict_balanced = (
        bool(kept)
        and debit_sum == credit_sum
        and (
            not printed_authoritative
            or printed_grand_total is None
            or (debit_sum == printed_grand_total[0] and credit_sum == printed_grand_total[1])
        )
    )
    if not strict_balanced and not explicit_flags and gt_flag is None:
        for flat_flag, multi_flag in ((False, False), (True, True)):
            if schema.is_t_account:
                alt_dr, alt_disc_dr = _deduplicate_stream(
                    t_debit_entries,
                    source_kind=source_kind,
                    row_heights=row_heights,
                    allow_flat_dedup=flat_flag,
                    allow_flat_multi_child=multi_flag,
                )
                alt_cr, alt_disc_cr = _deduplicate_stream(
                    t_credit_entries,
                    source_kind=source_kind,
                    row_heights=row_heights,
                    allow_flat_dedup=flat_flag,
                    allow_flat_multi_child=multi_flag,
                )
                alt_kept, alt_disc = alt_dr + alt_cr, alt_disc_dr + alt_disc_cr
            else:
                alt_kept, alt_disc = _deduplicate_stream(
                    main_entries,
                    source_kind=source_kind,
                    row_heights=row_heights,
                    allow_flat_dedup=flat_flag,
                    allow_flat_multi_child=multi_flag,
                )
            alt_dr_sum = _exact_sum([e.debit for e in alt_kept])
            alt_cr_sum = _exact_sum([e.credit for e in alt_kept])
            alt_balanced = (
                bool(alt_kept)
                and alt_dr_sum == alt_cr_sum
                and (
                    not printed_authoritative
                    or printed_grand_total is None
                    or (alt_dr_sum == printed_grand_total[0] and alt_cr_sum == printed_grand_total[1])
                )
            )
            if alt_balanced:
                kept, discrepancies = alt_kept, alt_disc
                debit_sum, credit_sum = alt_dr_sum, alt_cr_sum
                break

    if debit_sum != credit_sum and not schema.is_t_account:
        pref_kept, pref_disc = _deduplicate_stream(
            main_entries,
            source_kind=source_kind,
            row_heights=row_heights,
            prefer_parent_on_mismatch=True,
        )
        p_dr = _exact_sum([e.debit for e in pref_kept])
        p_cr = _exact_sum([e.credit for e in pref_kept])
        if (
            pref_kept
            and p_dr == p_cr
            and (
                not printed_authoritative
                or printed_grand_total is None
                or (p_dr == printed_grand_total[0] and p_cr == printed_grand_total[1])
            )
        ):
            kept, discrepancies = pref_kept, pref_disc
            debit_sum, credit_sum = p_dr, p_cr
            kept_keys = {(e.page_number, e.row_index) for e in pref_kept}
            explicit_flags = [
                flag for flag in explicit_flags
                if (flag.page_number, flag.row_index) in kept_keys
            ]

    if debit_sum != credit_sum and not explicit_flags and expected_by_key:
        healed_kept: list[ProjectedEntry] = []
        changed = False
        for e in kept:
            exp = expected_by_key.get((e.page_number, e.row_index))
            actual = e.debit - e.credit
            if exp is not None and abs(exp - actual) > Decimal("0.05"):
                changed = True
                healed_kept.append(
                    ProjectedEntry(
                        page_number=e.page_number,
                        row_index=e.row_index,
                        bbox=e.bbox,
                        account_name=e.account_name,
                        debit=exp if exp >= _ZERO else _ZERO,
                        credit=abs(exp) if exp < _ZERO else _ZERO,
                        indent_x=e.indent_x,
                        font_role=e.font_role,
                        side_stream=e.side_stream,
                        conf=e.conf,
                        had_negative_closing=e.had_negative_closing,
                    )
                )
            else:
                healed_kept.append(e)
        if changed:
            h_dr = _exact_sum([e.debit for e in healed_kept])
            h_cr = _exact_sum([e.credit for e in healed_kept])
            if abs(h_dr - h_cr) < abs(debit_sum - credit_sum):
                kept = healed_kept
                debit_sum, credit_sum = h_dr, h_cr

    # Last resort: the printed ledger detail can carry paisa rounding drift against the
    # group totals Tally prints. Collapse each subtree to its authoritative group when the
    # descendants sum to it within rounding, and accept the result only on an exact tie-out.
    if debit_sum != credit_sum:
        roots = _collapse_balanced_roots(main_entries)
        r_dr = _exact_sum([e.debit for e in roots])
        r_cr = _exact_sum([e.credit for e in roots])
        roots_balanced = (
            bool(roots)
            and r_dr == r_cr
            and (
                not printed_authoritative
                or printed_grand_total is None
                or (r_dr == printed_grand_total[0] and r_cr == printed_grand_total[1])
            )
        )
        if roots_balanced:
            kept = roots
            debit_sum, credit_sum = r_dr, r_cr
            kept_keys = {(e.page_number, e.row_index) for e in roots}
            explicit_flags = [
                flag for flag in explicit_flags
                if (flag.page_number, flag.row_index) in kept_keys
                and flag.kind not in {"missing_side", "unparseable_amount", "low_confidence"}
            ]
            discrepancies = []
            if not printed_authoritative or printed_grand_total is None:
                gt_flag = None

    # Tally text PDFs can shift glyph starts enough that geometric indentation
    # places a group heading beside its children. Re-prove contiguous subtotal
    # identities on the untouched projected rows before sending a clean report
    # to review; exact debit and credit pairs remain mandatory.
    if not explicit_flags and gt_flag is None:
        subtotal_kept = _collapse_contiguous_exact_subtotals(
            main_entries,
            source_kind=source_kind,
            row_heights=row_heights,
        )
        subtotal_dr = _exact_sum([entry.debit for entry in subtotal_kept])
        subtotal_cr = _exact_sum([entry.credit for entry in subtotal_kept])
        if (
            subtotal_kept
            and subtotal_dr == subtotal_cr
            and (
                not printed_authoritative
                or printed_grand_total is None
                or (subtotal_dr == printed_grand_total[0] and subtotal_cr == printed_grand_total[1])
            )
        ):
            kept = subtotal_kept
            discrepancies = []
            debit_sum, credit_sum = subtotal_dr, subtotal_cr

    resolved_entity = (
        entity_name
        or schema.entity_name
        or (Path(geometry.source_path).stem if geometry.source_path else "")
        or source_doc_id
    ).strip()
    fy_start = financial_year_start or schema.fy_start
    fy_end = financial_year_end or schema.fy_end

    candidate_lines = tuple(
        LedgerAccountLine(
            account_name=e.account_name,
            current_year_debit=e.debit,
            current_year_credit=e.credit,
            source_doc_id=source_doc_id,
            timestamp=audit_time,
        )
        for e in kept
    )

    debit_minus_credit = debit_sum - credit_sum
    debit_minus_printed = (debit_sum - printed_grand_total[0]) if printed_grand_total is not None else None
    credit_minus_printed = (credit_sum - printed_grand_total[1]) if printed_grand_total is not None else None
    residual = max(
        abs(debit_minus_credit),
        abs(debit_minus_printed) if debit_minus_printed is not None else _ZERO,
        abs(credit_minus_printed) if credit_minus_printed is not None else _ZERO,
    )

    is_clean = (
        not explicit_flags
        and gt_flag is None
        and bool(candidate_lines)
        and debit_sum == credit_sum
        and (
            not printed_authoritative
            or printed_grand_total is None
            or (debit_sum == printed_grand_total[0] and credit_sum == printed_grand_total[1])
        )
    )
    if is_clean:
        if fy_start is None or fy_end is None:
            raise ValueError("financial_year_start and financial_year_end are required when not inferable")
        return TrialBalance(
            TrialBalanceHeader(resolved_entity, fy_start, fy_end),
            candidate_lines,
        )

    flagged_boxes = _build_suspect_boxes(
        explicit_flags=explicit_flags,
        kept_entries=kept,
        discrepancies=discrepancies,
        gt_row=gt_row,
        gt_flag=gt_flag,
        printed_grand_total=printed_grand_total,
        debit_sum=debit_sum,
        credit_sum=credit_sum,
    )

    reasons: list[str] = []
    if explicit_flags:
        reasons.append(f"{len(explicit_flags)} unparseable or low-confidence closing cell(s)")
    if gt_flag is not None:
        reasons.append(gt_flag.reason)
    if not candidate_lines:
        reasons.append("No non-zero closing ledger lines extracted")
    if debit_sum != credit_sum:
        reasons.append(f"Debit ({debit_sum}) != Credit ({credit_sum})")
    if printed_grand_total is not None and (debit_sum != printed_grand_total[0] or credit_sum != printed_grand_total[1]):
        reasons.append(
            f"Lines (Dr {debit_sum}, Cr {credit_sum}) != Printed Grand Total (Dr {printed_grand_total[0]}, Cr {printed_grand_total[1]})"
        )

    return Stage3FlagReport(
        source_doc_id=source_doc_id,
        debit_sum=debit_sum,
        credit_sum=credit_sum,
        debit_minus_credit=debit_minus_credit,
        printed_grand_total=printed_grand_total,
        debit_minus_printed=debit_minus_printed,
        credit_minus_printed=credit_minus_printed,
        residual=residual,
        flagged_boxes=flagged_boxes,
        candidate_lines=candidate_lines,
        candidate_positions=tuple((e.page_number, e.row_index) for e in kept),
        table_end=(gt_row.page_number, gt_row.row_index) if gt_row is not None else None,
        rejection_reason="; ".join(reasons) or "Stage 3 tie-out failed",
        entity_name=resolved_entity,
        fy_start=fy_start,
        fy_end=fy_end,
    )
