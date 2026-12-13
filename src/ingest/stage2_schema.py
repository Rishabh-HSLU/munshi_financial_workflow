"""Stage 2 schema & header mapper: INR 0 deterministic fast-path + Command A top-20 fallback."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
from types import MappingProxyType
from typing import Literal

from src.ai import call_ai, decode_json_response
from src.ingest.stage1_geometry import (
    DEFAULT_SCANNED_DPI,
    ColumnBand,
    DocumentGeometry,
    GeoCell,
    GeoRow,
    GeoToken,
    PageGeometry,
    _collapse_spaced_control_phrases,
    extract_document_geometry,
)


LayoutKind = Literal["closing_pair", "signed_closing", "adjusted_derived", "single_amount"]
SchemaSource = Literal["deterministic_fast_path", "command_a_cached", "command_a_live"]
ColumnInterval = tuple[float, float]

STAGE2_AI_FEATURE = "stage2_schema"
MAX_FALLBACK_ROWS = 20

_VALID_LAYOUTS = frozenset({"closing_pair", "signed_closing", "adjusted_derived", "single_amount"})
_VALID_SCHEMA_SOURCES = frozenset({"deterministic_fast_path", "command_a_cached", "command_a_live"})
_COLUMN_ROLE_ORDER = (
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
_VALID_COLUMN_ROLES = frozenset(_COLUMN_ROLE_ORDER)
_CLOSING_ROLES = frozenset({"closing_dr", "closing_cr", "closing_signed"})
_ALLOWED_LLM_KEYS = frozenset({
    "is_metadata_sheet",
    "rejection_reason",
    "layout",
    "is_t_account",
    "table_start",
    "header_rows",
    "header_signature",
    "columns",
    "entity_name",
    "fy_start",
    "fy_end",
})

_DASH_TOKENS = frozenset({"", "-", "—", "–", "nil"})
_AMOUNT_PARSE_RE = re.compile(r"^([+-]?[0-9]+(?:\.[0-9]+)?)(?:\s*(Dr|Cr)\.?)?$", re.I)
_AMOUNT_LIKE_RE = re.compile(
    r"^[₹`(\s\-—–]*(?:INR\s*|Rs\.?\s*)?[\d,]+(?:\.\d+)?[\s)]*(?:Dr|Cr)?\.?$",
    re.I,
)
_DATE_RANGE_RE = re.compile(
    r"(?:\d{1,2}[-/.]\w{3,9}[-/.]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4})"
    r"\s+(?:to|[-–])\s+"
    r"(?:\d{1,2}[-/.]\w{3,9}[-/.]\d{2,4}|\d{4}-\d{2}-\d{2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4})",
    re.I,
)
_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}
_FOOTER_RE = re.compile(
    r"\b(?:grand\s*total|carried\s*(?:forward|over)|brought\s*(?:forward|over)|page\s+total|c\s*/\s*f|b\s*/\s*f|continued)\b|^\s*total(?:\s+(?:debit|credit))?\s*$|^©|\bcopyright\b",
    re.I,
)
_UNIT_ROW_RE = re.compile(
    r"^(?:[₹`$]+|rs\.?|inr|\(?\s*(?:rs\.?|inr|₹|amount\s+in\s+(?:rs\.?|inr|₹|lakhs?|crores?))\s*\)?|\(\s*\d+\s*\))$",
    re.I,
)
_AMOUNT_SCALE_RE = re.compile(
    r"\b(?:amounts?|rs\.?|inr|₹)\s*(?:\(\s*in\s*)?(?:in\s*)?[(:]?\s*"
    r"(?P<unit>thousands?|lakhs?|crores?)\b",
    re.I,
)
_URL_OR_FILE_RE = re.compile(r"https?://|\.(?:pdf|xlsx|xls|csv)\b", re.I)
_CONTINUATION_MARKER_RE = re.compile(
    r"\b(?:brought\s+forward|b\s*/\s*f|carried\s+(?:forward|over)|c\s*/\s*[fo]|continued)\b",
    re.I,
)

_HEADER_START_KEYWORD_RE = re.compile(
    r"\b(?:particulars?|name\s+of\s+(?:the\s+)?account|account\s+(?:name|head|title|code)|"
    r"ledger\s*(?:name|account)?|opening|transactions?|closing|unadjusted|adjustment|adjusted|"
    r"debits?|credits?|dr|cr|balance|amount|s\.?\s*no\.?|sr\.?\s*no\.?|sl\.?\s*no\.?|schedule\s+iii)\b",
    re.I,
)

_METADATA_HEADER_TOKENS = frozenset({
    "field", "attribute", "property", "parameter", "setting", "key", "value",
    "case", "case id", "source type", "source url", "original location",
    "local input", "test scope", "review evidence", "original source and review evidence",
    "reviewer", "reviewed by", "preparer", "prepared by", "author", "owner",
    "sign-off", "sign off", "audit status", "status", "purpose", "remarks",
    "sheet", "sheet name", "tab", "tab name", "worksheet", "version",
    "change log", "changelog", "created at", "updated at", "file name", "filename",
    "instructions", "language", "notes",
})
_METADATA_TITLE_RE = re.compile(
    r"\b(?:instructions|readme|metadata|index|table\s+of\s+contents|change\s*log|version\s+history|review\s+pack|audit\s+pack)\b",
    re.I,
)
_METADATA_KEY_RE = re.compile(
    r"^(?:entity(?:\s+name)?|client|company|firm|financial\s+year|fy|currency|unit|"
    r"preparer|prepared\s+by|reviewer|reviewed\s+by|author|owner|auditor|status|"
    r"notes?|remarks?|purpose|source(?:\s+url)?|local\s+input|test\s+scope|"
    r"original\s+location|version|date|period|pan|gstin|cin|case(?:\s+id)?|"
    r"language|sheet(?:\s+name)?|report\s+type)$",
    re.I,
)

_AUX_SL_NO_RE = re.compile(r"^(?:s\.?\s*no\.?|sr\.?\s*no\.?|sl\.?\s*no\.?|serial\s*(?:no\.?|number)|#)$", re.I)
_AUX_CODE_RE = re.compile(r"^(?:account\s*code|acc\.?\s*code|a/c\s*code|gl\s*code|ledger\s*code|acct\.?\s*code|code)$", re.I)
_AUX_FOLIO_RE = re.compile(r"^(?:l\.?\s*f\.?|folio|ledger\s*folio|ref\.?|reference|schedule(?:\s*no\.?)?|note(?:\s*no\.?)?|goes\s+to.*)$", re.I)
_AUX_GROUP_RE = re.compile(
    r"^(?:schedule\s+iii\s+(?:heading|head)|group(?:\s+in\s+books)?|sub\s*-?\s*group|category|shown\s+under)$",
    re.I,
)
_AUX_STATUS_RE = re.compile(r"^(?:mapped|reviewed|approved|verified|checked|complete|status)\??$", re.I)
_CURRENT_YEAR_PREFIX_RE = re.compile(r"^(?:cy|current(?:\s+year)?)\b[\s:._/-]*", re.I)
_PRIOR_YEAR_PREFIX_RE = re.compile(
    r"^(?:py|previous(?:\s+year)?|prior(?:\s+year)?|comparative)\b[\s:._/-]*",
    re.I,
)
_NET_COLUMN_RE = re.compile(r"\b(?:net|difference)\b", re.I)

_PARTICULARS_EXACT_RE = re.compile(
    r"^(?:particulars?|name\s+of\s+(?:the\s+)?account|account\s+name|ledger\s+name|"
    r"ledger\s*/\s*account|ledger\s+account|account\s*/\s*ledger|account\s+head|"
    r"head\s+of\s+account|account\s+head\s+name|head\s+name|name\s+of\s+(?:the\s+)?head|"
    r"account\s+title|account\s+description|accounts?|ledger|"
    r"head|particulars?\s*/\s*head\s+of\s+account|"
    r"(?:debit|dr\.?|credit|cr\.?)\s+particulars?|"
    r"assets?(?:\s*/\s*expenses?)?|liabilities?(?:\s*/\s*incomes?)?)$",
    re.I,
)
_PARTICULARS_SOFT_RE = re.compile(r"^(?:description|items?|account\s+particulars?)$", re.I)

_SIDE_DR_RE = re.compile(r"\b(?:debits?|dr)\b", re.I)
_SIDE_CR_RE = re.compile(r"\b(?:credits?|cr)\b", re.I)
_OPENING_PREFIX_RE = re.compile(r"\b(?:opening|op\.?|b\s*/\s*f|brought\s+forward)\b", re.I)
_TX_PREFIX_RE = re.compile(r"\b(?:transactions?|tx|movements?|turnover|actuals?|during\s+(?:the\s+)?(?:year|period))\b", re.I)
_CLOSING_PREFIX_RE = re.compile(r"\b(?:closing|cl\.?|ending|net\s+balance|net\s+bal\.?)\b", re.I)
_UNADJUSTED_PREFIX_RE = re.compile(r"\bunadjusted\b", re.I)
_ADJUSTMENT_PREFIX_RE = re.compile(r"\badjustments?\b|\badj\.?\b", re.I)
_ADJUSTED_PREFIX_RE = re.compile(r"\badjusted\b", re.I)
_BALANCE_WORD_RE = re.compile(r"\b(?:balance|bal\.?)\b", re.I)
_AMOUNT_WORD_RE = re.compile(r"\b(?:amount|amt\.?|rs\.?|inr)\b|[₹`]", re.I)
_COMPARATIVE_HEADER_RE = re.compile(r"^(?:20\d{2}\s*[-–/]\s*(?:20)?\d{2}|(?:cy|py)|current\s+year|previous\s+year|prior\s+year|ltd\.?)$", re.I)
_BANNER_SKIP_RE = re.compile(
    r"^(?:trial\s+balance(?:\s+report|\s+as\s+(?:at|on)\b.*)?|statement\s+of\s+trial\s+balance|financial\s+year.*|"
    r"as\s+(?:at|on)\b.*|for\s+the\s+year\b.*|page\s+\d.*|address\s*:.*|gstin\b.*|cin\b.*|pan\b.*|"
    r"illustration\s+\d+.*|you\s+are\s+required.*|solution\b.*)$",
    re.I,
)


class SchemaMappingError(ValueError):
    """Raised when Stage 2 cannot determine a valid Trial Balance schema."""


class MetadataSheetError(SchemaMappingError):
    """Raised deterministically (INR 0) for metadata, index, template, or non-TB documents."""


def _validate_interval(interval: object, name: str) -> ColumnInterval:
    if not isinstance(interval, tuple) or len(interval) != 2:
        raise SchemaMappingError(f"{name} must be a 2-tuple (x_min, x_max)")
    x_min, x_max = interval
    if isinstance(x_min, bool) or isinstance(x_max, bool):
        raise SchemaMappingError(f"{name} bounds must be numeric, not bool")
    if not isinstance(x_min, (int, float)) or not isinstance(x_max, (int, float)):
        raise SchemaMappingError(f"{name} bounds must be numeric")
    f_min, f_max = float(x_min), float(x_max)
    if not (math.isfinite(f_min) and math.isfinite(f_max)) or f_min >= f_max:
        raise SchemaMappingError(f"{name} must have finite x_min < x_max, got {interval!r}")
    return (f_min, f_max)


@dataclass(frozen=True)
class ColumnSchema:
    """Resolved column intervals and header metadata emitted by Stage 2."""

    table_start: tuple[int, int]
    header_signature: tuple[str, ...]
    layout: LayoutKind
    schema_source: SchemaSource
    particulars: ColumnInterval
    closing_dr: ColumnInterval | None = None
    closing_cr: ColumnInterval | None = None
    closing_signed: ColumnInterval | None = None
    credit_particulars: ColumnInterval | None = None
    opening_dr: ColumnInterval | None = None
    opening_cr: ColumnInterval | None = None
    opening_signed: ColumnInterval | None = None
    tx_signed: ColumnInterval | None = None
    tx_dr: ColumnInterval | None = None
    tx_cr: ColumnInterval | None = None
    unadjusted_dr: ColumnInterval | None = None
    unadjusted_cr: ColumnInterval | None = None
    adjustment_dr: ColumnInterval | None = None
    adjustment_cr: ColumnInterval | None = None
    is_t_account: bool = False
    entity_name: str | None = None
    fy_start: date | None = None
    fy_end: date | None = None
    closing_layout: LayoutKind | None = None
    header_rows: tuple[tuple[int, int], ...] = ()
    cache_key: str | None = None
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (
            not isinstance(self.table_start, tuple)
            or len(self.table_start) != 2
            or any(isinstance(v, bool) or not isinstance(v, int) for v in self.table_start)
            or self.table_start[0] < 1
            or self.table_start[1] < 0
        ):
            raise SchemaMappingError(f"table_start must be (page_number >= 1, row_index >= 0), got {self.table_start!r}")
        if self.layout not in _VALID_LAYOUTS:
            raise SchemaMappingError(f"Unsupported layout {self.layout!r}")
        if self.schema_source not in _VALID_SCHEMA_SOURCES:
            raise SchemaMappingError(f"Unsupported schema_source {self.schema_source!r}")
        closing_layout = self.layout if self.closing_layout is None else self.closing_layout
        if closing_layout != self.layout:
            raise SchemaMappingError("closing_layout must match layout")
        object.__setattr__(self, "closing_layout", closing_layout)

        normalized_intervals: list[tuple[str, ColumnInterval]] = []
        for role in _COLUMN_ROLE_ORDER:
            raw = getattr(self, role)
            if raw is None:
                continue
            cleaned = _validate_interval(raw, role)
            object.__setattr__(self, role, cleaned)
            normalized_intervals.append((role, cleaned))

        if self.is_t_account:
            if self.layout != "closing_pair" or self.credit_particulars is None:
                raise SchemaMappingError("T-account schema requires layout='closing_pair' and credit_particulars")
        elif self.credit_particulars is not None:
            raise SchemaMappingError("credit_particulars is only valid when is_t_account=True")

        if self.layout == "closing_pair":
            if self.closing_dr is None or self.closing_cr is None or self.closing_signed is not None:
                raise SchemaMappingError("closing_pair layout requires closing_dr and closing_cr without closing_signed")
        elif self.layout in {"signed_closing", "single_amount"}:
            if self.closing_signed is None or self.closing_dr is not None or self.closing_cr is not None:
                raise SchemaMappingError(f"{self.layout} layout requires closing_signed without closing_dr/closing_cr")
        elif self.layout == "adjusted_derived":
            has_adjusted = self.closing_dr is not None and self.closing_cr is not None
            has_components = all(
                getattr(self, role) is not None
                for role in ("unadjusted_dr", "unadjusted_cr", "adjustment_dr", "adjustment_cr")
            )
            if self.closing_signed is not None or not (has_adjusted or has_components):
                raise SchemaMappingError(
                    "adjusted_derived layout requires (closing_dr, closing_cr) or all four unadjusted/adjustment columns"
                )

        ordered = sorted(normalized_intervals, key=lambda item: (item[1][0], item[1][1]))
        for (prev_role, prev_iv), (curr_role, curr_iv) in zip(ordered[:-1], ordered[1:], strict=True):
            if prev_iv[1] - curr_iv[0] > 1e-6:
                raise SchemaMappingError(
                    f"Overlapping column intervals between {prev_role} {prev_iv} and {curr_role} {curr_iv}"
                )

        if self.fy_start is not None and self.fy_end is not None and self.fy_end < self.fy_start:
            raise SchemaMappingError("fy_end must not precede fy_start")
        object.__setattr__(self, "header_signature", tuple(self.header_signature))
        object.__setattr__(self, "header_rows", tuple(self.header_rows))
        object.__setattr__(self, "metadata", MappingProxyType(dict(self.metadata)))

    @property
    def columns(self) -> dict[str, ColumnInterval]:
        return {
            role: getattr(self, role)
            for role in _COLUMN_ROLE_ORDER
            if getattr(self, role) is not None
        }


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


def _interval_overlap(a: ColumnInterval, b: ColumnInterval) -> float:
    return min(a[1], b[1]) - max(a[0], b[0])


def _is_date_range_or_period_cell(text: str) -> bool:
    cleaned = _normalize_text(text)
    if _DATE_RANGE_RE.search(cleaned):
        return True
    return bool(re.fullmatch(r"(?:for\s+the\s+period|from)\s+.*(?:\d{4}|\d{2})", cleaned, re.I))


def _looks_like_amount_value(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned or not any(ch.isdigit() for ch in cleaned):
        return False
    return _AMOUNT_LIKE_RE.fullmatch(cleaned) is not None


def _parse_amount_cell(text: str, *, expected_side: Literal["dr", "cr"] | None = None) -> Decimal:
    cleaned = text.strip()
    if cleaned.lower() in _DASH_TOKENS:
        return Decimal("0")
    if re.search(r"[eE]", cleaned) and not re.search(r"\b(?:debit|credit)\b", cleaned, re.I):
        raise SchemaMappingError(f"Scientific notation is not permitted in Trial Balance amounts: {text!r}")
    normalized = cleaned.replace("₹", "").replace("`", "").replace("INR", "").replace("Rs.", "").replace("Rs", "").replace(",", "").strip()
    normalized = re.sub(r"\s+", " ", normalized)
    if normalized.lower() in _DASH_TOKENS:
        return Decimal("0")
    negative = normalized.startswith("(") and normalized.endswith(")")
    if negative:
        normalized = normalized[1:-1].strip()
    match = _AMOUNT_PARSE_RE.fullmatch(normalized)
    if match is None:
        raise SchemaMappingError(f"Unparseable monetary amount cell: {text!r}")
    num_text, side = match.groups()
    if side and expected_side and side.lower() != expected_side:
        raise SchemaMappingError(f"Amount tag {side!r} conflicts with column {expected_side!r}: {text!r}")
    if side and num_text.startswith("-"):
        raise SchemaMappingError(f"Negative sign cannot be combined with Dr/Cr suffix: {text!r}")
    try:
        value = Decimal(num_text)
    except InvalidOperation as exc:
        raise SchemaMappingError(f"Invalid Decimal amount {text!r}") from exc
    if not value.is_finite():
        raise SchemaMappingError(f"Non-finite amount {text!r}")
    if negative:
        value = -value
    if side and side.lower() == "cr":
        value = -abs(value)
    return value


def _parse_single_date(token: str) -> date | None:
    cleaned = re.sub(r"(\d)(?:st|nd|rd|th)\b", r"\1", token.strip(), flags=re.I)
    cleaned = cleaned.replace(",", " ")
    cleaned = " ".join(cleaned.split())
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    match = re.fullmatch(r"(\d{1,2})[-/\s]+([A-Za-z]+)[-/\s]+(\d{2,4})", cleaned)
    if match:
        day_s, mon_s, year_s = match.groups()
        month = _MONTHS.get(mon_s.lower())
        if month is not None:
            year = int(year_s)
            if year < 100:
                year += 2000
            try:
                return date(year, month, int(day_s))
            except ValueError:
                return None
    return None


def _extract_fy_and_entity(
    rows: tuple[GeoRow, ...],
    header_start_idx: int,
    header_end_idx: int,
) -> tuple[str | None, date | None, date | None, bool]:
    banner_rows = rows[:header_start_idx]
    entity_name: str | None = None
    for row in banner_rows:
        if not row.cells:
            continue
        candidate = _normalize_text(row.cells[0].text)
        if (
            not candidate
            or _BANNER_SKIP_RE.match(candidate)
            or _is_date_range_or_period_cell(candidate)
            or _looks_like_amount_value(candidate)
            or len(candidate) > 90
        ):
            continue
        entity_name = candidate
        break

    # Scan banner plus the header band (Tally often puts the period range on the Particulars row).
    date_pairs: list[tuple[date, date]] = []
    single_dates: list[date] = []
    for row in rows[: header_end_idx + 1]:
        for cell in row.cells:
            if isinstance(cell.raw_value, datetime):
                single_dates.append(cell.raw_value.date())
                continue
            if isinstance(cell.raw_value, date):
                single_dates.append(cell.raw_value)
                continue
            text = _normalize_text(cell.text)
            fy_match = re.search(r"\b(?:FY|F\.?Y\.?|financial\s+year)\s*(\d{4})\s*[-–/]\s*(\d{4}|\d{2})\b", text, re.I)
            if fy_match:
                y1, y2 = int(fy_match.group(1)), int(fy_match.group(2))
                y2 = (y1 // 100) * 100 + y2 if y2 < 100 else y2
                if y2 == y1 + 1:
                    date_pairs.append((date(y1, 4, 1), date(y2, 3, 31)))
            range_match = _DATE_RANGE_RE.search(text)
            if range_match:
                parts = re.split(r"\s+(?:to|[-–])\s+", range_match.group(0), maxsplit=1, flags=re.I)
                if len(parts) == 2:
                    d1 = _parse_single_date(parts[0])
                    d2 = _parse_single_date(parts[1])
                    if d1 is not None and d2 is not None and d2 >= d1:
                        date_pairs.append((d1, d2))
                        continue
            for token in re.findall(
                r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4}|\d{1,2}(?:st|nd|rd|th)?[-/\s]+[A-Za-z]{3,9}[,\s]+\d{2,4})\b",
                text,
            ):
                parsed = _parse_single_date(token)
                if parsed is not None:
                    single_dates.append(parsed)

    if date_pairs:
        return entity_name, date_pairs[-1][0], date_pairs[-1][1], False
    if len(single_dates) >= 2 and single_dates[0] < single_dates[-1]:
        return entity_name, single_dates[0], single_dates[-1], False
    if single_dates:
        end_d = single_dates[-1]
        start_y = end_d.year if end_d.month >= 4 else end_d.year - 1
        return entity_name, date(start_y, 4, 1), date(start_y + 1, 3, 31), True
    return entity_name, None, None, False


def _schema_metadata(rows: tuple[GeoRow, ...], data_start_idx: int, fy_assumed: bool) -> dict[str, object]:
    """Collect deterministic banner metadata that changes how printed amounts are interpreted."""
    metadata: dict[str, object] = {"fy_assumed": True} if fy_assumed else {}
    scale_by_unit = {
        "thousand": Decimal("1000"),
        "lakh": Decimal("100000"),
        "crore": Decimal("10000000"),
    }
    for row in rows[:data_start_idx]:
        match = _AMOUNT_SCALE_RE.search(_normalize_text(row.text))
        if match is None:
            continue
        unit = match.group("unit").casefold().rstrip("s")
        scale = scale_by_unit.get(unit)
        if scale is not None:
            metadata["amount_multiplier"] = str(scale)
            break
    return metadata


@dataclass(frozen=True)
class _HeaderItem:
    text: str
    x0: float
    x1: float
    col_idx: int | None = None


def _split_merged_t_header_cell(cell: GeoCell) -> list[_HeaderItem]:
    """Split PDF cells where a currency/side token glued onto 'Particulars'."""
    whole_text = _normalize_text(cell.text)
    if _PARTICULARS_EXACT_RE.fullmatch(whole_text):
        return [_HeaderItem(whole_text, cell.x0, cell.x1)]
    if len(cell.tokens) < 2:
        return [_HeaderItem(whole_text, cell.x0, cell.x1)]
    tokens: tuple[GeoToken, ...] = cell.tokens
    for idx in range(1, len(tokens)):
        prefix_text = " ".join(t.text for t in tokens[:idx]).strip()
        suffix_text = " ".join(t.text for t in tokens[idx:]).strip()
        if (_AMOUNT_WORD_RE.search(prefix_text) or _SIDE_DR_RE.search(prefix_text) or _SIDE_CR_RE.search(prefix_text)) and (
            _PARTICULARS_EXACT_RE.fullmatch(_normalize_text(suffix_text))
        ):
            return [
                _HeaderItem(_normalize_text(prefix_text), min(t.x0 for t in tokens[:idx]), max(t.x1 for t in tokens[:idx])),
                _HeaderItem(_normalize_text(suffix_text), min(t.x0 for t in tokens[idx:]), max(t.x1 for t in tokens[idx:])),
            ]
    return [_HeaderItem(_normalize_text(cell.text), cell.x0, cell.x1)]


def _classify_header_label(text: str) -> str | None:
    cleaned = _normalize_text(text)
    if not cleaned:
        return None
    if _AUX_SL_NO_RE.fullmatch(cleaned):
        return "aux_sl_no"
    if _AUX_CODE_RE.fullmatch(cleaned):
        return "aux_code"
    if _AUX_FOLIO_RE.fullmatch(cleaned):
        return "aux_folio"
    if _AUX_GROUP_RE.fullmatch(cleaned):
        return "aux_group"
    if _AUX_STATUS_RE.fullmatch(cleaned):
        return "aux_status"

    # Comparative-period headers: a leading CY marker is stripped so the current-year
    # column keeps its real role, while prior-year columns stay auxiliary and are never
    # mistaken for the closing columns.
    if _PRIOR_YEAR_PREFIX_RE.match(cleaned):
        return "aux_comparative"
    current_year = _CURRENT_YEAR_PREFIX_RE.match(cleaned)
    if current_year is not None:
        remainder = cleaned[current_year.end():].strip()
        if remainder:
            cleaned = remainder

    if _PARTICULARS_EXACT_RE.fullmatch(cleaned):
        return "particulars"
    if _PARTICULARS_SOFT_RE.fullmatch(cleaned):
        return "particulars_soft"

    has_dr = bool(_SIDE_DR_RE.search(cleaned))
    has_cr = bool(_SIDE_CR_RE.search(cleaned))
    if has_dr and has_cr:
        # Derived "Net (Dr - Cr)" style columns are never primary closing columns.
        if _NET_COLUMN_RE.search(cleaned):
            return "aux_derived"
        # Single signed amount columns annotated "Dr + / Cr -" or "Closing Balance (Dr/Cr)".
        if _AMOUNT_WORD_RE.search(cleaned) or _BALANCE_WORD_RE.search(cleaned) or _CLOSING_PREFIX_RE.search(cleaned):
            return "closing_signed"
        return None

    if _ADJUSTED_PREFIX_RE.search(cleaned):
        if has_dr:
            return "closing_dr"
        if has_cr:
            return "closing_cr"
        return "adjusted_group"
    if _UNADJUSTED_PREFIX_RE.search(cleaned):
        if has_dr:
            return "unadjusted_dr"
        if has_cr:
            return "unadjusted_cr"
        return "unadjusted_group"
    if _ADJUSTMENT_PREFIX_RE.search(cleaned):
        if has_dr:
            return "adjustment_dr"
        if has_cr:
            return "adjustment_cr"
        return "adjustment_group"
    if _OPENING_PREFIX_RE.search(cleaned):
        if has_dr:
            return "opening_dr"
        if has_cr:
            return "opening_cr"
        return "opening_signed"
    if _TX_PREFIX_RE.search(cleaned):
        if has_dr:
            return "tx_dr"
        if has_cr:
            return "tx_cr"
        return "tx_group"
    if _CLOSING_PREFIX_RE.search(cleaned):
        if has_dr:
            return "closing_dr"
        if has_cr:
            return "closing_cr"
        return "closing_signed"
    if has_dr:
        return "dr"
    if has_cr:
        return "cr"
    if _BALANCE_WORD_RE.search(cleaned):
        return "balance"
    if _AMOUNT_WORD_RE.search(cleaned):
        return "amount"
    return None


def _combine_group_and_sub(group_role: str | None, sub_role: str | None) -> str | None:
    if group_role is None:
        return sub_role
    if sub_role is None:
        return group_role
    if group_role in {"opening_signed", "opening_dr", "opening_cr"}:
        if sub_role == "dr":
            return "opening_dr"
        if sub_role == "cr":
            return "opening_cr"
        if sub_role in {"balance", "amount"}:
            return "opening_signed"
    if group_role == "tx_group":
        if sub_role == "dr":
            return "tx_dr"
        if sub_role == "cr":
            return "tx_cr"
    if group_role in {"closing_signed", "closing_dr", "closing_cr"}:
        if sub_role == "dr":
            return "closing_dr"
        if sub_role == "cr":
            return "closing_cr"
        if sub_role in {"balance", "amount"}:
            return "closing_signed"
    if group_role == "unadjusted_group":
        if sub_role == "dr":
            return "unadjusted_dr"
        if sub_role == "cr":
            return "unadjusted_cr"
    if group_role == "adjustment_group":
        if sub_role == "dr":
            return "adjustment_dr"
        if sub_role == "cr":
            return "adjustment_cr"
    if group_role == "adjusted_group":
        if sub_role == "dr":
            return "closing_dr"
        if sub_role == "cr":
            return "closing_cr"
    if group_role in {"dr", "cr"} and sub_role in {"balance", "amount"}:
        return "closing_dr" if group_role == "dr" else "closing_cr"
    return sub_role


def _build_excel_header_items(band_rows: tuple[GeoRow, ...]) -> list[tuple[_HeaderItem, str | None]] | None:
    cols: dict[int, list[str]] = {}
    for row in band_rows:
        for cell in row.cells:
            text = _normalize_text(cell.text)
            if not text or _is_date_range_or_period_cell(text):
                continue
            bucket = cols.setdefault(int(cell.x0), [])
            if bucket and bucket[-1].casefold() == text.casefold():
                continue
            bucket.append(text)
    if not cols:
        return None

    # Propagate merged group headers across adjacent Dr/Cr child columns in 2+ row Excel bands.
    if len(band_rows) >= 2:
        row0_map = {int(c.x0): _normalize_text(c.text) for c in band_rows[0].cells}
        row_last_map = {int(c.x0): _normalize_text(c.text) for c in band_rows[-1].cells}
        for col_idx in sorted(cols):
            if col_idx not in row0_map and col_idx - 1 in row0_map:
                parent_role = _classify_header_label(row0_map[col_idx - 1])
                child_role = _classify_header_label(row_last_map.get(col_idx, ""))
                if parent_role in {"opening_signed", "tx_group", "closing_signed", "unadjusted_group", "adjustment_group", "adjusted_group", "dr", "cr"} and child_role in {"dr", "cr"}:
                    if not cols[col_idx] or cols[col_idx][0].casefold() != row0_map[col_idx - 1].casefold():
                        cols[col_idx] = [row0_map[col_idx - 1], *cols[col_idx]]

    out: list[tuple[_HeaderItem, str | None]] = []
    for col_idx in sorted(cols):
        combined_text = " ".join(cols[col_idx])
        role = _classify_header_label(combined_text)
        if role == "dr":
            role = "closing_dr"
        elif role == "cr":
            role = "closing_cr"
        item = _HeaderItem(combined_text, float(col_idx), float(col_idx + 1), col_idx=col_idx)
        out.append((item, role))
    return out


def _assign_groups_to_subcols(
    groups: list[tuple[_HeaderItem, str]],
    subcols: list[tuple[_HeaderItem, str | None]],
    page_width: float,
) -> list[tuple[_HeaderItem, str | None]]:
    if not groups or not subcols:
        return subcols
    # Match paired groups 1-to-1 when groups equal subcol Dr/Cr pairs, else assign by Voronoi x-zones.
    group_items = sorted(groups, key=lambda g: g[0].x0)
    sub_items = sorted(subcols, key=lambda s: s[0].x0)
    dr_cr_subs = [s for s in sub_items if s[1] in {"dr", "cr"}]
    pair_groups = [g for g in group_items if g[1] in {"opening_signed", "tx_group", "closing_signed", "unadjusted_group", "adjustment_group", "adjusted_group"}]
    if len(dr_cr_subs) == 2 * len(pair_groups) and len(pair_groups) >= 2:
        paired_roles: dict[int, tuple[str | None, str]] = {}
        for g_idx, (g_item, g_role) in enumerate(pair_groups):
            for offset in (0, 1):
                sub_item, sub_role = dr_cr_subs[2 * g_idx + offset]
                combined_text = sub_item.text if g_item.text.lower() in sub_item.text.lower() else f"{g_item.text} {sub_item.text}"
                paired_roles[id(sub_item)] = (_combine_group_and_sub(g_role, sub_role), combined_text)
        out: list[tuple[_HeaderItem, str | None]] = []
        for item, role in sub_items:
            if id(item) in paired_roles:
                new_role, new_text = paired_roles[id(item)]
                out.append((_HeaderItem(new_text, item.x0, item.x1, item.col_idx), new_role))
            else:
                out.append((item, role))
        return out

    boundaries: list[tuple[float, float, _HeaderItem, str]] = []
    for idx, (g_item, g_role) in enumerate(group_items):
        left = (group_items[idx - 1][0].x1 + g_item.x0) / 2.0 if idx > 0 else g_item.x0 - 30.0
        right = (g_item.x1 + group_items[idx + 1][0].x0) / 2.0 if idx + 1 < len(group_items) else page_width + 1.0
        boundaries.append((left, right, g_item, g_role))

    merged: list[tuple[_HeaderItem, str | None]] = []
    for s_item, s_role in sub_items:
        s_mid = (s_item.x0 + s_item.x1) / 2.0
        assigned_group: str | None = None
        assigned_text: str | None = None
        for b_left, b_right, g_item, g_role in boundaries:
            if b_left <= s_mid <= b_right or _interval_overlap((b_left, b_right), (s_item.x0, s_item.x1)) > 0:
                assigned_group = g_role
                assigned_text = g_item.text
                break
        final_role = _combine_group_and_sub(assigned_group, s_role)
        if final_role == "dr":
            final_role = "closing_dr"
        elif final_role == "cr":
            final_role = "closing_cr"
        if assigned_text and assigned_group and assigned_text.lower() not in s_item.text.lower():
            s_item = _HeaderItem(f"{assigned_text} {s_item.text}", s_item.x0, s_item.x1, s_item.col_idx)
        merged.append((s_item, final_role))
    return merged


def _build_pdf_header_items(band_rows: tuple[GeoRow, ...], page_width: float) -> list[tuple[_HeaderItem, str | None]] | None:
    row_items: list[list[_HeaderItem]] = []
    for row in band_rows:
        expanded: list[_HeaderItem] = []
        for cell in row.cells:
            for part in _split_merged_t_header_cell(cell):
                if part.text and not _is_date_range_or_period_cell(part.text):
                    expanded.append(part)
        if not expanded:
            continue
        row_items.append(expanded)
    if not row_items:
        return None
    if len(row_items) == 1:
        single: list[tuple[_HeaderItem, str | None]] = []
        for item in row_items[0]:
            role = _classify_header_label(item.text)
            if role == "dr":
                role = "closing_dr"
            elif role == "cr":
                role = "closing_cr"
            single.append((item, role))
        return single

    bottom = [(item, _classify_header_label(item.text)) for item in row_items[-1]]
    groups: list[tuple[_HeaderItem, str]] = []
    pulled_cols: list[tuple[_HeaderItem, str | None]] = []
    for upper in row_items[:-1]:
        for item in upper:
            role = _classify_header_label(item.text)
            if role is None:
                continue
            if role in {"particulars", "particulars_soft", "aux_sl_no", "aux_code", "aux_folio", "aux_group"}:
                if not any(_interval_overlap((item.x0 - 20.0, item.x1 + 20.0), (b_item.x0, b_item.x1)) > 0 for b_item, _ in bottom):
                    pulled_cols.append((item, role))
            elif role in {"opening_signed", "tx_group", "closing_signed", "unadjusted_group", "adjustment_group", "adjusted_group", "dr", "cr"}:
                # If no bottom item sits underneath this group header, keep it as its own column (e.g. Opening Balance above nothing in bottom row).
                under = [b for b, _ in bottom if _interval_overlap((item.x0 - 25.0, item.x1 + 25.0), (b.x0, b.x1)) > 0]
                if under:
                    groups.append((item, role))
                else:
                    pulled_cols.append((item, role))

    merged_bottom = _assign_groups_to_subcols(groups, bottom, page_width)
    combined = sorted([*pulled_cols, *merged_bottom], key=lambda pair: (pair[0].x0, pair[0].x1))
    normalized: list[tuple[_HeaderItem, str | None]] = []
    for item, role in combined:
        if role == "dr":
            role = "closing_dr"
        elif role == "cr":
            role = "closing_cr"
        normalized.append((item, role))
    return normalized


def _header_band_is_pure_header(row: GeoRow) -> bool:
    if not row.cells:
        return False
    if any(_looks_like_amount_value(c.text) for c in row.cells):
        return False
    return True


def _is_post_header_unit_or_noise_row(row: GeoRow) -> bool:
    if not row.cells:
        return True
    if any(_looks_like_amount_value(c.text) for c in row.cells):
        return False
    texts = [_normalize_text(c.text) for c in row.cells]
    if all(_UNIT_ROW_RE.fullmatch(t) for t in texts):
        return True
    if len(texts) == 1 and len(texts[0]) <= 2 and not texts[0].isdigit():
        return True
    return False


def _is_header_continuation_row(row: GeoRow) -> bool:
    """Return True when a no-amount row is still part of the column header band.

    Sub-header rows such as ``Code`` under ``Account`` or ``Debit(₹) | Credit(₹)``
    under a currency group carry no monetary values and every cell classifies as a
    known header label, so they must be absorbed into the header band instead of
    being projected as the first data row. Pure currency/unit rows and amount-only
    rows stay out so the header roles keep their printed alignment.
    """
    if not row.cells or not _header_band_is_pure_header(row):
        return False
    texts = [_normalize_text(c.text) for c in row.cells if _normalize_text(c.text)]
    if not texts or all(_UNIT_ROW_RE.fullmatch(t) for t in texts):
        return False
    roles = [_classify_header_label(t) for t in texts]
    if any(role is None or role == "amount" for role in roles):
        return False
    return True


def _find_matching_numeric_bands(
    x0: float,
    x1: float,
    numeric_bands: list[ColumnBand],
    tol: float,
) -> list[ColumnBand]:
    overlapping = [b for b in numeric_bands if _interval_overlap((x0 - tol, x1 + tol), (b.x_min, b.x_max)) > 0]
    if overlapping:
        return overlapping
    if not numeric_bands:
        return []
    mid = (x0 + x1) / 2.0
    nearest = min(numeric_bands, key=lambda b: min(abs(mid - b.x_min), abs(mid - b.anchor_x_max), abs(mid - (b.x_min + b.x_max) / 2.0)))
    if min(abs(mid - nearest.x_min), abs(mid - nearest.x_max)) <= 2.5 * tol:
        return [nearest]
    return []


def _try_t_account_schema(
    page: PageGeometry,
    items: list[tuple[_HeaderItem, str | None]],
    band_rows: tuple[GeoRow, ...],
    table_start_idx: int,
) -> ColumnSchema | None:
    part_indices = [idx for idx, (_, role) in enumerate(items) if role in {"particulars", "particulars_soft"}]
    if len(part_indices) != 2:
        return None
    p1_idx, p2_idx = part_indices
    if p1_idx > p2_idx:
        return None

    left_amt_candidates = [
        items[i] for i in range(p1_idx + 1, p2_idx)
        if items[i][1] in {"closing_dr", "closing_signed", "amount", "balance"}
    ]
    right_amt_candidates = [
        items[i] for i in range(p2_idx + 1, len(items))
        if items[i][1] in {"closing_cr", "closing_signed", "amount", "balance"}
    ]
    if not left_amt_candidates or not right_amt_candidates:
        return None
    if any(items[i][1] in {"closing_cr"} for i in range(p1_idx + 1, p2_idx)):
        return None
    if any(items[i][1] in {"closing_dr"} for i in range(p2_idx + 1, len(items))):
        return None

    p1_item = items[p1_idx][0]
    p2_item = items[p2_idx][0]
    dr_item = left_amt_candidates[-1][0]
    cr_item = right_amt_candidates[-1][0]

    if page.source_kind == "excel":
        p1_iv = (p1_item.x0, p1_item.x1)
        dr_iv = (dr_item.x0, dr_item.x1)
        p2_iv = (p2_item.x0, p2_item.x1)
        cr_iv = (cr_item.x0, cr_item.x1)
    else:
        num_bands = sorted((b for b in page.column_bands if b.is_numeric), key=lambda b: b.x_min)
        tol = max(12.0, page.width * 0.03)
        left_bands = [b for b in num_bands if b.x_max <= p2_item.x0 + tol and b.x_min >= p1_item.x0]
        right_bands = [b for b in num_bands if b.x_min >= p2_item.x0]
        if not left_bands or not right_bands:
            return None
        dr_band = min(left_bands, key=lambda b: abs((b.x_min + b.x_max) / 2.0 - (dr_item.x0 + dr_item.x1) / 2.0))
        cr_band = min(right_bands, key=lambda b: abs((b.x_min + b.x_max) / 2.0 - (cr_item.x0 + cr_item.x1) / 2.0))
        dr_iv = (min(dr_item.x0, dr_band.x_min), max(dr_item.x1, dr_band.x_max))
        cr_iv = (min(cr_item.x0, cr_band.x_min), max(cr_item.x1, cr_band.x_max))
        p1_iv = (min(p1_item.x0, min((c.x0 for r in page.rows[table_start_idx:table_start_idx + 20] for c in r.cells if c.x1 <= dr_iv[0] + 2.0), default=p1_item.x0)), dr_iv[0])
        p2_iv = (max(dr_iv[1], min(p2_item.x0, dr_iv[1] + 1.0)), cr_iv[0])
        if p1_iv[0] >= p1_iv[1] or p2_iv[0] >= p2_iv[1]:
            return None

    data_rows = page.rows[table_start_idx : table_start_idx + 25]
    if not _verify_sample_closing_rows(
        data_rows,
        particulars=p1_iv,
        closing_dr=dr_iv,
        closing_cr=cr_iv,
        closing_signed=None,
        credit_particulars=p2_iv,
        allow_ocr_noise=(page.source_kind == "scanned"),
    ):
        return None

    header_start = band_rows[0].row_index
    header_end = band_rows[-1].row_index
    entity_name, fy_start, fy_end, fy_assumed = _extract_fy_and_entity(page.rows, header_start, header_end)
    sig = tuple(item.text for item, _ in items if item.text)
    return ColumnSchema(
        table_start=(page.page_number, page.rows[table_start_idx].row_index),
        header_signature=sig,
        layout="closing_pair",
        schema_source="deterministic_fast_path",
        particulars=p1_iv,
        closing_dr=dr_iv,
        closing_cr=cr_iv,
        credit_particulars=p2_iv,
        is_t_account=True,
        entity_name=entity_name,
        fy_start=fy_start,
        fy_end=fy_end,
        header_rows=tuple((r.page_number, r.row_index) for r in band_rows),
        metadata=_schema_metadata(page.rows, table_start_idx, fy_assumed),
    )


def _cell_overlaps_interval(cell: GeoCell, interval: ColumnInterval) -> bool:
    return _interval_overlap((cell.x0, cell.x1), interval) > 0


def _tokens_in_interval(row: GeoRow, interval: ColumnInterval) -> list[str]:
    parts: list[str] = []
    for cell in row.cells:
        if cell.tokens and (_interval_overlap((cell.x0, cell.x1), interval) > 0):
            in_toks = [t.text for t in cell.tokens if _interval_overlap((t.x0, t.x1), interval) > 0]
            if in_toks:
                parts.append(" ".join(in_toks))
        elif _cell_overlaps_interval(cell, interval):
            parts.append(cell.text)
    return parts


def _verify_sample_closing_rows(
    data_rows: tuple[GeoRow, ...],
    *,
    particulars: ColumnInterval,
    closing_dr: ColumnInterval | None,
    closing_cr: ColumnInterval | None,
    closing_signed: ColumnInterval | None,
    credit_particulars: ColumnInterval | None = None,
    require_closing_values: bool = True,
    component_intervals: tuple[ColumnInterval, ...] = (),
    allow_ocr_noise: bool = False,
) -> bool:
    parsed_closing_rows = 0
    parsed_component_rows = 0
    invalid_cells = 0
    total_money_cells = 0
    for row in data_rows:
        joined = _normalize_text(row.text)
        if not joined:
            continue
        if re.search(r"\bgrand\s*total\b", joined, re.I):
            break
        if _FOOTER_RE.search(joined):
            continue
        p_texts = _tokens_in_interval(row, particulars)
        if credit_particulars is not None:
            p_texts.extend(_tokens_in_interval(row, credit_particulars))
        if not p_texts:
            continue
        row_has_closing = False
        cols_to_check: list[tuple[ColumnInterval, Literal["dr", "cr"] | None, bool]] = []
        if closing_dr is not None:
            cols_to_check.append((closing_dr, "dr", True))
        if closing_cr is not None:
            cols_to_check.append((closing_cr, "cr", True))
        if closing_signed is not None:
            cols_to_check.append((closing_signed, None, True))
        for iv in component_intervals:
            cols_to_check.append((iv, None, False))

        row_has_comp = False
        for iv, expected_side, is_closing in cols_to_check:
            for txt in _tokens_in_interval(row, iv):
                if txt.strip().lower() in _DASH_TOKENS:
                    continue
                total_money_cells += 1
                try:
                    _parse_amount_cell(txt, expected_side=expected_side)
                except SchemaMappingError as exc:
                    if not allow_ocr_noise or "conflicts with column" in str(exc):
                        return False
                    # Reject alphabetic words without digits even when OCR noise tolerance is enabled.
                    if not any(ch.isdigit() for ch in txt) and len(re.findall(r"[A-Za-z]{3,}", txt)) >= 1:
                        return False
                    invalid_cells += 1
                else:
                    if is_closing:
                        row_has_closing = True
                    else:
                        row_has_comp = True
        if row_has_comp:
            parsed_component_rows += 1
        if row_has_closing:
            parsed_closing_rows += 1

    if data_rows and not any(_looks_like_amount_value(c.text) for c in data_rows[0].cells):
        sub_roles = [_classify_header_label(c.text) for c in data_rows[0].cells]
        if any(r in {"dr", "cr", "balance", "closing_dr", "closing_cr", "closing_signed", "tx_dr", "tx_cr"} for r in sub_roles):
            return False
    if allow_ocr_noise and total_money_cells > 0 and invalid_cells * 2 >= total_money_cells:
        return False
    if require_closing_values:
        return parsed_closing_rows >= 1
    return (parsed_closing_rows + parsed_component_rows) >= 1


def _try_single_table_schema(
    page: PageGeometry,
    items: list[tuple[_HeaderItem, str | None]],
    band_rows: tuple[GeoRow, ...],
    table_start_idx: int,
) -> ColumnSchema | None:
    part_candidates = [(i, item, role) for i, (item, role) in enumerate(items) if role in {"particulars", "particulars_soft"}]
    if part_candidates:
        # Prefer exact Particulars/Account Name over soft or group labels.
        part_idx, part_item, part_role = max(part_candidates, key=lambda t: (t[2] == "particulars", t[0]))
        if part_role == "particulars_soft" and not any(
            role in {"closing_dr", "closing_cr", "closing_signed", "opening_signed", "opening_dr", "tx_dr", "unadjusted_dr"}
            for _, role in items
        ):
            return None
    else:
        # Many Tally/ERP exports leave the ledger-name column header blank. Synthesize an
        # implicit Particulars column spanning the left region when money columns exist and
        # no non-auxiliary header already occupies that left region (otherwise the band is a
        # description/group row, not a genuine missing-particulars header).
        money_items = [
            item for item, role in items
            if role is not None and role in _VALID_COLUMN_ROLES and not role.startswith("aux_")
        ]
        if not money_items:
            return None
        first_money_item_x = min(item.x0 for item in money_items)
        if any(
            role is not None and not role.startswith("aux_") and item.x0 < first_money_item_x - 1.0
            for item, role in items
        ):
            return None
        part_idx = -1
        part_item = None
        part_role = "particulars"

    # Reject unknown or comparative headers on columns to the right of particulars.
    post_items = items[part_idx + 1 :]
    if not post_items:
        return None
    unknown_post = [item for item, role in post_items if role is None]
    if unknown_post:
        return None
    if any(_COMPARATIVE_HEADER_RE.fullmatch(item.text) for item, _ in post_items):
        return None

    # When an explicit Closing column exists on the right, bare Balance/Dr/Cr strictly
    # to its left belong to Opening/Transactions rather than Closing (e.g. clipped OCR headers).
    explicit_closing = [
        (idx, item, role) for idx, (item, role) in enumerate(items)
        if idx > part_idx and _CLOSING_PREFIX_RE.search(item.text) and role in {"closing_signed", "closing_dr", "closing_cr"}
    ]
    if explicit_closing:
        min_closing_idx = min(idx for idx, _, _ in explicit_closing)
        reclassified: list[tuple[_HeaderItem, str | None]] = []
        for idx, (item, role) in enumerate(items):
            if idx < min_closing_idx and idx > part_idx:
                if role == "balance":
                    role = "opening_signed"
                elif role == "closing_dr" and not _CLOSING_PREFIX_RE.search(item.text):
                    role = "tx_dr"
                elif role == "closing_cr" and not _CLOSING_PREFIX_RE.search(item.text):
                    role = "tx_cr"
            reclassified.append((item, role))
        items = reclassified

    # Gather non-auxiliary accounting columns in order.
    role_items: dict[str, list[_HeaderItem]] = {}
    aux_intervals: list[ColumnInterval] = []
    for idx, (item, role) in enumerate(items):
        if idx == part_idx:
            continue
        if role == "tx_group":
            role = "tx_signed"
        if role is None:
            continue
        if role.startswith("aux_"):
            aux_intervals.append((item.x0, item.x1))
            continue
        if idx < part_idx:
            if role == "particulars":
                # Split auxiliary code columns (e.g. "Account" stacked over "Code") can be
                # misclassified as particulars; only the rightmost particulars label is the
                # real ledger-name column, so treat left-hand ones as auxiliary.
                aux_intervals.append((item.x0, item.x1))
                continue
            # Unexpected numeric role left of particulars -> uncertain.
            return None
        role_items.setdefault(role, []).append(item)

    if any(len(v) > 1 for v in role_items.values()):
        return None

    has_adjusted_cols = any(_ADJUSTED_PREFIX_RE.search(item.text) for item, _ in items)
    has_unadjusted_pair = "unadjusted_dr" in role_items and "unadjusted_cr" in role_items
    has_adjustment_pair = "adjustment_dr" in role_items and "adjustment_cr" in role_items

    # Convert a lone 'balance' or 'amount' role into closing_signed when no explicit closing role exists.
    single_amount_mode = False
    if not any(k in role_items for k in ("closing_dr", "closing_cr", "closing_signed")):
        if "balance" in role_items and len(role_items) == 1:
            role_items["closing_signed"] = role_items.pop("balance")
        elif "amount" in role_items and len(role_items) == 1:
            role_items["closing_signed"] = role_items.pop("amount")
            single_amount_mode = True
        elif not (has_unadjusted_pair and has_adjustment_pair):
            return None

    if "closing_dr" in role_items and "closing_cr" not in role_items:
        return None
    if "closing_cr" in role_items and "closing_dr" not in role_items:
        return None
    if "closing_signed" in role_items and ("closing_dr" in role_items or "closing_cr" in role_items):
        return None

    data_rows = page.rows[table_start_idx : table_start_idx + 25]
    if not data_rows:
        return None

    num_bands = sorted((b for b in page.column_bands if b.is_numeric), key=lambda b: b.x_min)
    tol = max(12.0, page.width * 0.03) if page.source_kind != "excel" else 0.0

    # Check if a single PDF Closing Balance header spans 2 unsigned numeric bands (Tally 2-column).
    split_closing_pair: tuple[ColumnInterval, ColumnInterval] | None = None
    if page.source_kind != "excel" and "closing_signed" in role_items:
        cs_item = role_items["closing_signed"][0]
        matching_bands = _find_matching_numeric_bands(cs_item.x0, cs_item.x1, num_bands, tol)
        # Also include a second right-side band when Closing Balance header is centered over two bands.
        right_bands = [b for b in num_bands if b.x_max >= cs_item.x0 - tol]
        if len(matching_bands) == 2:
            b0, b1 = matching_bands[0], matching_bands[1]
            split_closing_pair = ((b0.x_min, b0.x_max), (b1.x_min, b1.x_max))
        elif len(right_bands) == 2 and cs_item.x1 >= right_bands[1].x_min - tol and cs_item.x0 <= right_bands[0].x_max + tol:
            split_closing_pair = ((right_bands[0].x_min, right_bands[0].x_max), (right_bands[1].x_min, right_bands[1].x_max))
        if split_closing_pair is not None:
            # Only split if data in those two bands does NOT have explicit Dr/Cr suffixes inside a single signed column.
            has_tags = any(
                re.search(r"\b(?:Dr|Cr)\.?\s*$", txt, re.I)
                for r in data_rows
                for iv in split_closing_pair
                for txt in _tokens_in_interval(r, iv)
            )
            if has_tags:
                split_closing_pair = None

    intervals: dict[str, ColumnInterval] = {}
    if page.source_kind == "excel":
        for role, item_list in role_items.items():
            if role in _VALID_COLUMN_ROLES:
                intervals[role] = (item_list[0].x0, item_list[0].x1)
        if part_item is not None:
            part_iv = (part_item.x0, part_item.x1)
        else:
            first_money_x = min((iv[0] for iv in intervals.values()), default=page.width)
            part_iv = (0.0, first_money_x)
    else:
        mapped_numeric_bands: set[int] = set()
        for role, item_list in role_items.items():
            if role not in _VALID_COLUMN_ROLES:
                continue
            item = item_list[0]
            if role == "closing_signed" and split_closing_pair is not None:
                intervals["closing_dr"], intervals["closing_cr"] = split_closing_pair
                for b in num_bands:
                    if _interval_overlap((b.x_min, b.x_max), split_closing_pair[0]) > 0 or _interval_overlap((b.x_min, b.x_max), split_closing_pair[1]) > 0:
                        mapped_numeric_bands.add(b.band_index)
                continue
            # Prefer bands not already claimed by a left-hand role so a header label
            # sitting between two numeric bands (e.g. "Credit" over the closing pair)
            # resolves to its own band instead of collapsing to the header bounds.
            unmapped_bands = [b for b in num_bands if b.band_index not in mapped_numeric_bands]
            matched = _find_matching_numeric_bands(item.x0, item.x1, unmapped_bands, tol)
            if not matched:
                matched = _find_matching_numeric_bands(item.x0, item.x1, num_bands, tol)
            if len(matched) == 1:
                band = matched[0]
                mapped_numeric_bands.add(band.band_index)
                intervals[role] = (min(item.x0, band.x_min), max(item.x1, band.x_max))
            else:
                intervals[role] = (item.x0, item.x1)

        # Reject if an unexplained numeric band sits to the right of the rightmost mapped column.
        max_mapped_x = max((iv[1] for iv in intervals.values()), default=part_item.x1 if part_item is not None else 0.0)
        for band in num_bands:
            if band.band_index not in mapped_numeric_bands and band.x_min > max_mapped_x + tol:
                return None

        # Compute full Particulars interval up to first numeric column without overlapping auxiliary left columns.
        if part_item is not None:
            left_bound = max((iv[1] for iv in aux_intervals if iv[1] <= part_item.x0 + 2.0), default=0.0)
        else:
            left_bound = max((iv[1] for iv in aux_intervals), default=0.0)
        first_money_x = min((iv[0] for iv in intervals.values()), default=page.width)
        label_cells = [
            c for r in data_rows for c in r.cells
            if c.x0 >= left_bound - 1.0 and c.x1 <= first_money_x + 1.0 and not _looks_like_amount_value(c.text)
        ]
        anchor_x0 = part_item.x0 if part_item is not None else left_bound
        anchor_x1 = part_item.x1 if part_item is not None else left_bound
        p_min = min([anchor_x0, *(c.x0 for c in label_cells)], default=anchor_x0)
        p_max = max([anchor_x1, *(c.x1 for c in label_cells)], default=anchor_x1)
        p_min = max(p_min, left_bound)
        p_max = min(p_max, first_money_x)
        if p_min >= p_max:
            return None
        part_iv = (p_min, p_max)

        # Enforce strictly disjoint adjacent numeric intervals by splitting minor header overhang at midpoints.
        ordered_roles = sorted(intervals.items(), key=lambda kv: (kv[1][0], kv[1][1]))
        resolved: list[tuple[str, ColumnInterval]] = []
        for role, (x0, x1) in ordered_roles:
            if resolved:
                prev_role, (px0, px1) = resolved[-1]
                if x0 < px1:
                    mid = (px1 + x0) / 2.0
                    if px0 >= mid or mid >= x1:
                        return None
                    resolved[-1] = (prev_role, (px0, mid))
                    x0 = mid
            resolved.append((role, (x0, x1)))
        intervals = dict(resolved)

    if has_unadjusted_pair and has_adjustment_pair and (has_adjusted_cols or ("closing_dr" not in intervals and "closing_signed" not in intervals)):
        layout: LayoutKind = "adjusted_derived"
    elif "closing_dr" in intervals and "closing_cr" in intervals:
        layout = "closing_pair"
    elif "closing_signed" in intervals:
        if single_amount_mode:
            has_dr_cr_tags = any(
                re.search(r"\b(?:Dr|Cr)\.?\s*$", txt, re.I)
                for r in data_rows
                for txt in _tokens_in_interval(r, intervals["closing_signed"])
            )
            layout = "signed_closing" if has_dr_cr_tags else "single_amount"
        else:
            layout = "signed_closing"
    else:
        return None

    comp_ivs = tuple(intervals[r] for r in ("unadjusted_dr", "unadjusted_cr", "adjustment_dr", "adjustment_cr") if r in intervals)
    if not _verify_sample_closing_rows(
        data_rows,
        particulars=part_iv,
        closing_dr=intervals.get("closing_dr"),
        closing_cr=intervals.get("closing_cr"),
        closing_signed=intervals.get("closing_signed"),
        require_closing_values=(layout != "adjusted_derived"),
        component_intervals=comp_ivs,
        allow_ocr_noise=(page.source_kind == "scanned"),
    ):
        return None

    header_start = band_rows[0].row_index
    header_end = band_rows[-1].row_index
    entity_name, fy_start, fy_end, fy_assumed = _extract_fy_and_entity(page.rows, header_start, header_end)
    sig = tuple(item.text for item, _ in items if item.text)
    return ColumnSchema(
        table_start=(page.page_number, page.rows[table_start_idx].row_index),
        header_signature=sig,
        layout=layout,
        schema_source="deterministic_fast_path",
        particulars=part_iv,
        closing_dr=intervals.get("closing_dr"),
        closing_cr=intervals.get("closing_cr"),
        closing_signed=intervals.get("closing_signed"),
        opening_dr=intervals.get("opening_dr"),
        opening_cr=intervals.get("opening_cr"),
        opening_signed=intervals.get("opening_signed"),
        tx_signed=intervals.get("tx_signed"),
        tx_dr=intervals.get("tx_dr"),
        tx_cr=intervals.get("tx_cr"),
        unadjusted_dr=intervals.get("unadjusted_dr"),
        unadjusted_cr=intervals.get("unadjusted_cr"),
        adjustment_dr=intervals.get("adjustment_dr"),
        adjustment_cr=intervals.get("adjustment_cr"),
        is_t_account=False,
        entity_name=entity_name,
        fy_start=fy_start,
        fy_end=fy_end,
        header_rows=tuple((r.page_number, r.row_index) for r in band_rows),
        metadata=_schema_metadata(page.rows, table_start_idx, fy_assumed),
    )


def _row_has_header_keyword(row: GeoRow) -> bool:
    return any(_HEADER_START_KEYWORD_RE.search(_normalize_text(c.text)) for c in row.cells)


def _first_data_row_on_page(page: PageGeometry, schema: ColumnSchema) -> GeoRow | None:
    """Return the first row carrying a monetary cell inside one of the schema columns."""
    money_roles = [
        role for role in schema.columns
        if role not in {"particulars", "credit_particulars"}
    ]
    for row in page.rows:
        for cell in row.cells:
            if not _looks_like_amount_value(cell.text):
                continue
            if any(_interval_overlap((cell.x0, cell.x1), schema.columns[role]) > 0 for role in money_roles):
                return row
    return None


def _extend_table_start_for_continuation(geometry: DocumentGeometry, schema: ColumnSchema) -> ColumnSchema:
    """Extend a later-page schema back to the first page of its table when continuation markers prove it.

    Multi-period ERP exports often contain several Trial Balances where only one page has a
    machine-readable header. When the resolved schema page opens with a Brought Forward marker and
    the preceding page closes with a Carried Over marker, the table actually starts on the earlier
    page, so ``table_start`` must move back or those ledger rows are silently dropped.
    """
    if schema.table_start[0] <= 1:
        return schema
    page_map = {p.page_number: p for p in geometry.pages}
    start_page = page_map.get(schema.table_start[0])
    if start_page is None:
        return schema
    anchor_rows = [r for r in start_page.rows if r.row_index <= schema.table_start[1]]
    if not any(_CONTINUATION_MARKER_RE.search(_normalize_text(r.text)) for r in anchor_rows[-4:]):
        return schema

    new_start = schema.table_start
    current_page = start_page
    while current_page.page_number > 1:
        previous_page = page_map.get(current_page.page_number - 1)
        if previous_page is None or not previous_page.rows:
            break
        if not any(_CONTINUATION_MARKER_RE.search(_normalize_text(r.text)) for r in previous_page.rows[-4:]):
            break
        first_data = _first_data_row_on_page(previous_page, schema)
        if first_data is None:
            break
        new_start = (previous_page.page_number, first_data.row_index)
        current_page = previous_page

    if new_start == schema.table_start:
        return schema
    return replace(schema, table_start=new_start)


def _try_fast_path_page(page: PageGeometry) -> ColumnSchema | None:
    rows = page.rows
    if len(rows) < 2:
        return None
    limit = min(len(rows) - 1, 30)
    for start_idx in range(limit):
        if not _header_band_is_pure_header(rows[start_idx]) or not _row_has_header_keyword(rows[start_idx]):
            continue
        # Try widest candidate header band first (3 -> 2 -> 1 rows) so Dr/Cr sub-rows are absorbed.
        for span in (3, 2, 1):
            end_idx = start_idx + span - 1
            if end_idx >= len(rows) - 1:
                continue
            band = rows[start_idx : end_idx + 1]
            if not all(_header_band_is_pure_header(r) for r in band):
                continue
            if span > 1 and not _row_has_header_keyword(band[-1]):
                continue
            # Absorb trailing sub-header rows (e.g. "Code", "Debit(₹) | Credit(₹)")
            # so the first projected data row starts after every header line.
            while end_idx + 1 < len(rows) - 1 and _is_header_continuation_row(rows[end_idx + 1]):
                end_idx += 1
            band = rows[start_idx : end_idx + 1]
            items = (
                _build_excel_header_items(band)
                if page.source_kind == "excel"
                else _build_pdf_header_items(band, page.width)
            )
            if not items:
                continue
            data_idx = end_idx + 1
            while data_idx < len(rows) - 1 and _is_post_header_unit_or_noise_row(rows[data_idx]):
                data_idx += 1
            if data_idx >= len(rows):
                continue
            t_schema = _try_t_account_schema(page, items, band, data_idx)
            if t_schema is not None:
                return t_schema
            single_schema = _try_single_table_schema(page, items, band, data_idx)
            if single_schema is not None:
                return single_schema
    return None


def _is_obvious_metadata_page(page: PageGeometry) -> str | None:
    rows = page.rows
    if not rows:
        return "Document page contains no extractable table rows"

    top = rows[:25]
    all_texts = [_normalize_text(c.text) for r in top for c in r.cells]
    # 1. Explicit metadata table headers (Field | Value, Case | Entity | Source URL, etc.).
    for row in top:
        if len(row.cells) < 2:
            continue
        normalized_cells = [_normalize_text(c.text).lower() for c in row.cells]
        meta_hits = sum(1 for c in normalized_cells if c in _METADATA_HEADER_TOKENS)
        has_acct = any(
            _classify_header_label(c.text) in {"closing_dr", "closing_cr", "closing_signed", "opening_signed", "unadjusted_dr"}
            for c in row.cells
        )
        if meta_hits >= 2 and not has_acct:
            return f"Detected metadata table header: {normalized_cells}"

    # 2. Multiple URLs or spreadsheet/PDF inventory rows without TB amounts.
    url_rows = sum(1 for r in top if any(_URL_OR_FILE_RE.search(c.text) for c in r.cells))
    if url_rows >= 2:
        return "Detected URL/file-inventory metadata sheet"

    # 3. Key-value metadata sheets or explicit metadata/instruction titles with minimal/non-TB amounts.
    kv_rows = [r for r in top if len(r.cells) == 2]
    if len(kv_rows) >= 3 and len(kv_rows) >= int(0.75 * len(top)):
        meta_keys = sum(1 for r in kv_rows if _METADATA_KEY_RE.fullmatch(_normalize_text(r.cells[0].text)))
        non_money_vals = sum(1 for r in kv_rows if not _looks_like_amount_value(r.cells[1].text))
        if meta_keys >= 2 and non_money_vals >= int(0.7 * len(kv_rows)):
            return "Detected key-value metadata sheet"

    # 4. Zero monetary data rows anywhere on the page (prose, instructions, blank template).
    monetary_rows = sum(
        1 for r in rows
        if any(_looks_like_amount_value(c.text) and not re.fullmatch(r"\d{1,4}", c.text.strip()) for c in r.cells)
    )
    if monetary_rows == 0:
        return "Page contains no monetary Trial Balance rows"

    if any(_METADATA_TITLE_RE.search(t) for t in all_texts[:5]) and monetary_rows < 2:
        return "Detected non-Trial-Balance metadata/instruction sheet"

    return None


def _select_candidate_fallback_page(geometry: DocumentGeometry) -> PageGeometry:
    best_page = geometry.pages[0]
    best_score = -1
    for page in geometry.pages:
        if not page.rows:
            continue
        money_rows = sum(
            1 for r in page.rows[:30]
            if any(_looks_like_amount_value(c.text) and not re.fullmatch(r"\d{1,4}", c.text.strip()) for c in r.cells)
        )
        # Prefer the first page that actually carries tabular monetary rows (e.g. skip prose cover pages).
        if money_rows >= 2:
            return page
        if money_rows > best_score:
            best_score = money_rows
            best_page = page
    return best_page


def build_top_rows_payload(geometry: DocumentGeometry, *, page_number: int | None = None) -> dict[str, object]:
    """Build the strictly <= 20-row canonical geometric payload for Stage 2 LLM fallback."""
    if not geometry.pages:
        raise SchemaMappingError("DocumentGeometry contains no pages")
    target = (
        next((p for p in geometry.pages if p.page_number == page_number), None)
        if page_number is not None
        else _select_candidate_fallback_page(geometry)
    )
    if target is None:
        raise SchemaMappingError(f"Page {page_number} not found in DocumentGeometry")
    top_rows = target.rows[:MAX_FALLBACK_ROWS]
    if not top_rows:
        raise MetadataSheetError("Candidate page has no rows to inspect")
    return {
        "page_number": target.page_number,
        "page_width": round(float(target.width), 2),
        "source_kind": target.source_kind,
        "column_bands": [
            {
                "band_index": b.band_index,
                "x_min": round(float(b.x_min), 2),
                "x_max": round(float(b.x_max), 2),
                "is_numeric": b.is_numeric,
            }
            for b in target.column_bands
        ],
        "rows": [
            {
                "page_number": row.page_number,
                "row_index": row.row_index,
                "indent_x": round(float(row.indent_x), 2),
                "cells": [
                    {
                        "x0": round(float(cell.x0), 2),
                        "x1": round(float(cell.x1), 2),
                        "text": cell.text,
                        "band": cell.column_band,
                    }
                    for cell in row.cells
                ],
            }
            for row in top_rows
        ],
    }


def _hash_top_payload(payload: dict[str, object]) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def compute_top_rows_hash(geometry: DocumentGeometry, *, page_number: int | None = None) -> str:
    """Compute a deterministic SHA-256 content key from the normalized <= 20 top rows."""
    return _hash_top_payload(build_top_rows_payload(geometry, page_number=page_number))


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise SchemaMappingError(f"Duplicate JSON key in Stage 2 schema response: {key!r}")
        result[key] = value
    return result


def _parse_row_ref(value: object, name: str) -> tuple[int, int]:
    if isinstance(value, dict):
        if set(value.keys()) != {"page_number", "row_index"}:
            raise SchemaMappingError(f"{name} object must have page_number and row_index")
        p, r = value["page_number"], value["row_index"]
    elif isinstance(value, list) and len(value) == 2:
        p, r = value[0], value[1]
    else:
        raise SchemaMappingError(f"{name} must be [page_number, row_index] or {{page_number, row_index}}")
    if isinstance(p, bool) or isinstance(r, bool) or not isinstance(p, int) or not isinstance(r, int):
        raise SchemaMappingError(f"{name} coordinates must be integers")
    return (p, r)


def _validate_llm_schema_payload(
    content: str | Mapping[str, object],
    *,
    page: PageGeometry,
    top_rows: tuple[GeoRow, ...],
    schema_source: SchemaSource,
    cache_key: str,
) -> tuple[ColumnSchema | None, str | None, dict[str, object]]:
    if isinstance(content, str):
        try:
            payload = decode_json_response(content, object_pairs_hook=_unique_json_object)
        except json.JSONDecodeError as exc:
            raise SchemaMappingError(f"Stage 2 LLM returned invalid JSON: {exc}") from exc
    elif isinstance(content, Mapping):
        payload = dict(content)
    else:
        raise SchemaMappingError("Stage 2 LLM payload must be a JSON object")

    if not isinstance(payload, dict):
        raise SchemaMappingError("Stage 2 LLM response must decode to a JSON object")
    extra_keys = set(payload.keys()) - _ALLOWED_LLM_KEYS
    if extra_keys:
        raise SchemaMappingError(f"Stage 2 LLM returned unexpected keys: {sorted(extra_keys)}")

    is_meta = payload.get("is_metadata_sheet", False)
    if not isinstance(is_meta, bool):
        raise SchemaMappingError("is_metadata_sheet must be a boolean")
    if is_meta:
        reason = payload.get("rejection_reason")
        if not isinstance(reason, str) or not reason.strip():
            raise SchemaMappingError("Metadata rejection requires a non-empty rejection_reason string")
        return None, reason.strip(), payload

    layout = payload.get("layout")
    if not isinstance(layout, str) or layout not in _VALID_LAYOUTS:
        raise SchemaMappingError(f"Invalid or missing Stage 2 layout {layout!r}")
    is_t_account = payload.get("is_t_account", False)
    if not isinstance(is_t_account, bool):
        raise SchemaMappingError("is_t_account must be a boolean")
    if is_t_account and layout != "closing_pair":
        raise SchemaMappingError("T-account schema requires layout='closing_pair'")

    table_start = _parse_row_ref(payload.get("table_start"), "table_start")
    row_lookup = {(r.page_number, r.row_index): idx for idx, r in enumerate(top_rows)}
    if table_start not in row_lookup:
        raise SchemaMappingError(f"table_start {table_start} does not refer to a row in the top-{MAX_FALLBACK_ROWS} slice")
    start_pos = row_lookup[table_start]

    raw_header_rows = payload.get("header_rows", ())
    if not isinstance(raw_header_rows, list) and raw_header_rows != ():
        raise SchemaMappingError("header_rows must be a list of [page_number, row_index]")
    header_rows: list[tuple[int, int]] = []
    for ref in raw_header_rows:
        parsed_ref = _parse_row_ref(ref, "header_rows item")
        if parsed_ref not in row_lookup or row_lookup[parsed_ref] >= start_pos:
            raise SchemaMappingError(f"header_rows entry {parsed_ref} must precede table_start within top-{MAX_FALLBACK_ROWS}")
        header_rows.append(parsed_ref)

    raw_sig = payload.get("header_signature")
    if not isinstance(raw_sig, list) or not raw_sig or not all(isinstance(s, str) and s.strip() for s in raw_sig):
        raise SchemaMappingError("header_signature must be a non-empty list of strings")
    header_signature = tuple(s.strip() for s in raw_sig)

    raw_cols = payload.get("columns")
    if not isinstance(raw_cols, dict) or not raw_cols:
        raise SchemaMappingError("columns must be a non-empty JSON object")
    unknown_roles = set(raw_cols.keys()) - _VALID_COLUMN_ROLES
    if unknown_roles:
        raise SchemaMappingError(f"Unknown Stage 2 column roles: {sorted(unknown_roles)}")
    if "particulars" not in raw_cols:
        raise SchemaMappingError("Stage 2 columns must include 'particulars'")

    parsed_cols: dict[str, ColumnInterval] = {}
    for role, iv in raw_cols.items():
        if not isinstance(iv, list) or len(iv) != 2:
            raise SchemaMappingError(f"Column {role!r} interval must be a 2-element [x_min, x_max] list")
        cleaned_iv = _validate_interval((iv[0], iv[1]), role)
        if cleaned_iv[0] < -1e-6 or cleaned_iv[1] > float(page.width) + 1.0:
            raise SchemaMappingError(
                f"Column {role!r} interval {cleaned_iv} lies outside page width [0, {page.width}]"
            )
        parsed_cols[role] = cleaned_iv

    # Ensure every column maps to actual Stage 1 cells/bands and does not span multiple closing columns.
    top_cells = [c for r in top_rows for c in r.cells]
    for role, iv in parsed_cols.items():
        if not any(_interval_overlap((c.x0, c.x1), iv) > 0 for c in top_cells):
            raise SchemaMappingError(f"Column {role!r} interval {iv} maps to no Stage 1 cells")

    # Verify closing intervals do not collide inside single Stage 1 cells on sample rows.
    sample_rows = top_rows[start_pos:]
    closing_ivs = [(role, parsed_cols[role]) for role in ("closing_dr", "closing_cr", "closing_signed") if role in parsed_cols]
    for row in sample_rows:
        if _FOOTER_RE.search(_normalize_text(row.text)):
            continue
        for cell in row.cells:
            hits = [role for role, iv in closing_ivs if _interval_overlap((cell.x0, cell.x1), iv) > 0]
            if len(hits) > 1:
                raise SchemaMappingError(f"Stage 1 cell {cell.text!r} straddles multiple closing intervals: {hits}")

    comp_ivs = tuple(parsed_cols[r] for r in ("unadjusted_dr", "unadjusted_cr", "adjustment_dr", "adjustment_cr") if r in parsed_cols)
    if not _verify_sample_closing_rows(
        sample_rows,
        particulars=parsed_cols["particulars"],
        closing_dr=parsed_cols.get("closing_dr"),
        closing_cr=parsed_cols.get("closing_cr"),
        closing_signed=parsed_cols.get("closing_signed"),
        credit_particulars=parsed_cols.get("credit_particulars"),
        require_closing_values=(layout != "adjusted_derived"),
        component_intervals=comp_ivs,
        allow_ocr_noise=(page.source_kind == "scanned"),
    ):
        raise SchemaMappingError("Stage 2 LLM schema failed sample data-row amount validation")

    entity_name = payload.get("entity_name")
    if entity_name is not None:
        if not isinstance(entity_name, str) or not entity_name.strip():
            raise SchemaMappingError("entity_name must be null or a non-empty string")
        entity_name = entity_name.strip()

    fy_start = _parse_iso_date_field(payload.get("fy_start"), "fy_start")
    fy_end = _parse_iso_date_field(payload.get("fy_end"), "fy_end")
    det_entity, det_start, det_end, det_assumed = _extract_fy_and_entity(page.rows, start_pos, start_pos)
    fy_assumed = (fy_start is None or fy_end is None) and det_assumed

    schema = ColumnSchema(
        table_start=table_start,
        header_signature=header_signature,
        layout=layout,  # type: ignore[arg-type]
        schema_source=schema_source,
        particulars=parsed_cols["particulars"],
        closing_dr=parsed_cols.get("closing_dr"),
        closing_cr=parsed_cols.get("closing_cr"),
        closing_signed=parsed_cols.get("closing_signed"),
        credit_particulars=parsed_cols.get("credit_particulars"),
        opening_dr=parsed_cols.get("opening_dr"),
        opening_cr=parsed_cols.get("opening_cr"),
        opening_signed=parsed_cols.get("opening_signed"),
        tx_signed=parsed_cols.get("tx_signed"),
        tx_dr=parsed_cols.get("tx_dr"),
        tx_cr=parsed_cols.get("tx_cr"),
        unadjusted_dr=parsed_cols.get("unadjusted_dr"),
        unadjusted_cr=parsed_cols.get("unadjusted_cr"),
        adjustment_dr=parsed_cols.get("adjustment_dr"),
        adjustment_cr=parsed_cols.get("adjustment_cr"),
        is_t_account=is_t_account,
        entity_name=entity_name or det_entity,
        fy_start=fy_start or det_start,
        fy_end=fy_end or det_end,
        header_rows=tuple(header_rows),
        cache_key=cache_key,
        metadata=_schema_metadata(page.rows, start_pos, fy_assumed),
    )
    return schema, None, payload


def _parse_iso_date_field(value: object, name: str) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise SchemaMappingError(f"{name} must be an ISO YYYY-MM-DD string or null")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise SchemaMappingError(f"Invalid ISO date for {name}: {value!r}") from exc


def _resolve_cache_dir(cache_dir: str | Path | None) -> Path | None:
    if cache_dir is not None:
        return Path(cache_dir)
    env_dir = os.getenv("STAGE2_SCHEMA_CACHE_DIR", "").strip()
    return Path(env_dir) if env_dir else None


def _load_cached_payload(
    cache_key: str,
    *,
    cache: MutableMapping[str, object] | None,
    cache_dir: Path | None,
) -> Mapping[str, object] | str | None:
    if cache is not None and cache_key in cache:
        entry = cache[cache_key]
        if isinstance(entry, (Mapping, str)):
            return entry
        raise SchemaMappingError(f"Corrupt in-memory Stage 2 cache entry for {cache_key}")
    if cache_dir is not None:
        path = cache_dir / f"{cache_key}.json"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return None


def _store_cached_payload(
    cache_key: str,
    payload: dict[str, object],
    *,
    cache: MutableMapping[str, object] | None,
    cache_dir: Path | None,
) -> None:
    if cache is not None:
        cache[cache_key] = payload
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / f"{cache_key}.json"
        path.write_text(json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _call_stage2_llm_fallback(
    geometry: DocumentGeometry,
    *,
    user_id: str | None,
    source_doc_id: str,
    cache: MutableMapping[str, object] | None,
    cache_dir: Path | None,
) -> ColumnSchema:
    page = _select_candidate_fallback_page(geometry)
    top_payload = build_top_rows_payload(geometry, page_number=page.page_number)
    top_rows = page.rows[:MAX_FALLBACK_ROWS]
    cache_key = _hash_top_payload(top_payload)

    cached = _load_cached_payload(cache_key, cache=cache, cache_dir=cache_dir)
    if cached is not None:
        schema, rejection_reason, _ = _validate_llm_schema_payload(
            cached,
            page=page,
            top_rows=top_rows,
            schema_source="command_a_cached",
            cache_key=cache_key,
        )
        if rejection_reason is not None:
            raise MetadataSheetError(rejection_reason)
        assert schema is not None
        return schema

    system_prompt = (
        "You are a Trial Balance schema mapper for Indian accounting documents (including Hindi, "
        "non-English, garbled OCR, and custom-header tables). Inspect only the supplied top rows "
        "and return one JSON object matching the exact schema:\n"
        '{"is_metadata_sheet": bool, "rejection_reason": string|null, '
        '"layout": "closing_pair"|"signed_closing"|"adjusted_derived"|"single_amount", '
        '"is_t_account": bool, "table_start": [page_number, row_index], '
        '"header_rows": [[page_number, row_index]], "header_signature": [string], '
        '"columns": {"particulars": [x_min, x_max], ...}, '
        '"entity_name": string|null, "fy_start": "YYYY-MM-DD"|null, "fy_end": "YYYY-MM-DD"|null}.\n'
        "Allowed column keys: particulars, credit_particulars, closing_dr, closing_cr, closing_signed, "
        "opening_dr, opening_cr, opening_signed, tx_signed, tx_dr, tx_cr, unadjusted_dr, unadjusted_cr, "
        "adjustment_dr, adjustment_cr. Intervals must be strictly non-overlapping x-bounds within "
        "page_width that cover the Stage 1 cells. table_start MUST be the first data row strictly AFTER the last row in header_rows. If the input is a metadata/index/non-TB sheet, set "
        "is_metadata_sheet=true with a short rejection_reason."
    )
    resolved_doc_id = source_doc_id.strip() or (Path(geometry.source_path).name if geometry.source_path else "stage2-doc")
    holder: list[tuple[ColumnSchema | None, str | None, dict[str, object]]] = []

    def validate(content: str) -> None:
        validated = _validate_llm_schema_payload(
            content,
            page=page,
            top_rows=top_rows,
            schema_source="command_a_live",
            cache_key=cache_key,
        )
        holder.append(validated)

    call_ai(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(top_payload, ensure_ascii=False)},
        ],
        user_id=user_id,
        source_doc_id=resolved_doc_id,
        feature=STAGE2_AI_FEATURE,
        validate_response=validate,
        response_format={"type": "json_object"},
        max_output_tokens=2048,
    )
    schema, rejection_reason, validated_payload = holder[0]
    _store_cached_payload(cache_key, validated_payload, cache=cache, cache_dir=cache_dir)
    if rejection_reason is not None:
        raise MetadataSheetError(rejection_reason)
    assert schema is not None
    return schema


def map_column_schema(
    geometry: DocumentGeometry,
    *,
    user_id: str | None = "system",
    source_doc_id: str = "",
    cache: MutableMapping[str, object] | None = None,
    cache_dir: str | Path | None = None,
    allow_ai: bool = True,
) -> ColumnSchema:
    """Resolve Stage 2 ColumnSchema via INR 0 fast-path first, then cached/gateway Command A."""
    if not geometry.pages:
        raise SchemaMappingError("DocumentGeometry contains no pages")

    for page in geometry.pages:
        schema = _try_fast_path_page(page)
        if schema is not None:
            return _extend_table_start_for_continuation(geometry, schema)

    # Deterministically reject obvious metadata / non-TB documents at INR 0 before touching AI.
    meta_reasons = [_is_obvious_metadata_page(page) for page in geometry.pages]
    if all(reason is not None for reason in meta_reasons):
        raise MetadataSheetError(meta_reasons[0] or "Document is not a Trial Balance")

    if not allow_ai:
        raise SchemaMappingError("Deterministic fast-path could not resolve schema and AI fallback is disabled")

    return _extend_table_start_for_continuation(
        geometry,
        _call_stage2_llm_fallback(
            geometry,
            user_id=user_id,
            source_doc_id=source_doc_id,
            cache=cache,
            cache_dir=_resolve_cache_dir(cache_dir),
        ),
    )


def infer_schema_from_file(
    path: str | Path,
    *,
    dpi: int = DEFAULT_SCANNED_DPI,
    user_id: str | None = "system",
    source_doc_id: str = "",
    cache: MutableMapping[str, object] | None = None,
    cache_dir: str | Path | None = None,
    allow_ai: bool = True,
) -> tuple[DocumentGeometry, ColumnSchema]:
    """Run Stage 1 geometry extraction followed by Stage 2 schema mapping."""
    geometry = extract_document_geometry(path, dpi=dpi)
    resolved_doc = source_doc_id or Path(path).name
    schema = map_column_schema(
        geometry,
        user_id=user_id,
        source_doc_id=resolved_doc,
        cache=cache,
        cache_dir=cache_dir,
        allow_ai=allow_ai,
    )
    return geometry, schema
