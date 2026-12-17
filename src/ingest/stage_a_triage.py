"""Stage A deterministic PDF triage, orientation recovery, boundary splitting, and digital routing (INR 0, strictly AI-free)."""

from __future__ import annotations

import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import dataclass, replace
from datetime import date
import hashlib
from io import StringIO
from itertools import pairwise
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
from tempfile import TemporaryDirectory
from typing import Any, Callable, Literal

from PIL import Image
import pymupdf

from src.ingest.stage1_geometry import (
    DocumentGeometry,
    GeoCell,
    GeoRow,
    PageGeometry,
    _collect_digital_spans,
    _collapse_spaced_control_phrases,
    _is_banner_or_footer_row,
    _is_digital_page,
    _looks_like_amount_text,
    _looks_like_compact_header_row,
    _page_image_coverage,
    remove_color_ink_stamps,
)

__all__ = [
    "AiPageDecision",
    "DEFAULT_TRIAGE_DPI",
    "Diagnostic",
    "DocumentTriage",
    "MultiTBKind",
    "PageRole",
    "PageSourceKind",
    "PageTriage",
    "SegmentRoute",
    "TBSegment",
    "rotate_image_clockwise",
    "stitch_cross_page_wrapped_labels",
    "triage_pdf",
]

DEFAULT_TRIAGE_DPI = 150
OSD_MIN_CONFIDENCE = 1.5
BLANK_INK_RATIO_THRESHOLD = 0.00025
GARBLED_TEXT_RATIO_THRESHOLD = 0.15

PageSourceKind = Literal["digital", "scanned", "blank"]
PageRole = Literal["BLANK", "COVER_OR_NOTES", "NON_TB_STATEMENT", "TB_START", "TB_CONTINUATION"]
SegmentRoute = Literal["digital_deterministic", "vision_stage_b"]
MultiTBKind = Literal["none", "single", "multi_fy", "multi_entity", "mixed"]

_VALID_ROTATIONS = frozenset({0, 90, 180, 270})

_CID_TOKEN_RE = re.compile(r"\(cid:\d+\)", re.I)

_TB_TITLE_RE = re.compile(
    r"\b(?:detailed\s+|consolidated\s+|general\s+ledger\s+)?tria[l1!|‘’']\s+bal(?:ance|\.?)\b|\bt\.?\s*b\.?\b",
    re.I,
)
_NON_TB_STATEMENT_RE = re.compile(
    r"\b(?:"
    r"balance\s+sheet|"
    r"(?:statement\s+of\s+)?profit\s*(?:&|and)\s*loss|"
    r"income\s*(?:&|and)\s*expenditure|"
    r"receipts?\s*(?:&|and)\s*payments?|"
    r"cash\s+flow\s+statement|"
    r"bank\s+reconciliation(?:\s+statement)?|"
    r"(?:fixed\s+assets?|depreciation)\s+(?:schedule|register)|"
    r"party\s+ledger|day\s*book|daybook|"
    r"schedules?\s+(?:forming\s+part|to\s+(?:the\s+)?(?:balance|accounts|financial))|"
    r"notes?\s+(?:to|forming\s+part\s+of)\s+(?:the\s+)?(?:accounts|financial)|"
    r"significant\s+accounting\s+policies|"
    r"(?:independent\s+)?auditor['’]?s?\s+report|"
    r"audit\s+report|"
    r"form\s+no\.?\s*3c[bd]"
    r")\b",
    re.I,
)
_NON_TB_INVENTORY_TITLE_RE = re.compile(
    r"(?m)^\s*(?:stock[\s-]*in[\s-]*hand|stock\s+(?:group\s+)?summary)(?:\s+report)?\s*$",
    re.I,
)

_PARTICULARS_HEADER_RE = re.compile(
    r"\b(?:particulars?|account(?:\s+(?:name|head|title|code|description))?|ledger(?:\s+name)?|"
    r"head\s+of\s+account|description)\b",
    re.I,
)
_BALANCE_HEADER_RE = re.compile(
    r"\b(?:debits?|credits?|dr\.?|cr\.?|opening|closing|transactions?|balance|amount)\b",
    re.I,
)
_BROUGHT_FORWARD_RE = re.compile(r"\b(?:brought\s+forward|b\s*/\s*f|b\s*/\s*o)\b", re.I)
_CARRIED_FORWARD_RE = re.compile(
    r"\b(?:carried\s*(?:forward|over)|c\s*/\s*f|c\s*/\s*o|page\s+total|continued|contd\.?)\b",
    re.I,
)
_GRAND_TOTAL_RE = re.compile(
    r"\b(?:grand\s*t[oa]{2}tl|grand\s*total|over\s*all\s*total|grandtotal|overalltotal)\b|"
    r"^\s*t[oa]{2}tl(?:\s+(?:debit|credit|dr|cr|closing|balance|balances|amount|rs\.?|inr))?\s*:?\s*$|"
    r"^\s*total(?:\s+(?:debit|credit|dr|cr|closing|balance|balances|amount|rs\.?|inr))?(?:\s*\([^)]+\))?\s*:?\s*$",
    re.I,
)
_AMOUNT_TOKEN_RE = re.compile(
    r"(?:^|[\s₹(])(?:INR\s*|Rs\.?\s*)?-?(?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d{1,2})?(?:\s*(?:Dr|Cr)\.?)?(?=$|[\s)])",
    re.I,
)
_PAGE_NUM_RE = re.compile(
    r"^(?:page\s*(?:no\.?)?\s*\d+(?:\s*(?:of|/)\s*\d+)?|p\.?\s*\d+\s*/\s*\d+|-\s*\d+\s*-|\d+\s*/\s*\d+)$",
    re.I,
)
_PRINTED_PAGE_RE = re.compile(r"\bpage\s*(?:no\.?\s*)?(\d+)(?:\s*(?:of|/)\s*(\d+))?\b", re.I)
_UNIT_LINE_RE = re.compile(
    r"^(?:[₹`$]+|rs\.?|inr|\(?\s*(?:rs\.?|inr|₹|amount\s+in\s+(?:rs\.?|inr|₹|lakhs?|crores?))\s*\)?|\(\s*\d+\s*\))$",
    re.I,
)

_MONTHS: dict[str, int] = {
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

_DATE_TOKEN_PAT = (
    r"(?:\d{1,2}(?:st|nd|rd|th)?[-/.\s]+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*[-/.\s,]+\d{2,4}"
    r"|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{1,2}(?:st|nd|rd|th)?,?\s+\d{4}"
    r"|\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4})"
)
_DATE_RANGE_RE = re.compile(
    rf"({_DATE_TOKEN_PAT})\s+(?:to|[-–—])\s+({_DATE_TOKEN_PAT})",
    re.I,
)
_AS_ON_DATE_RE = re.compile(
    rf"\b(?:as\s+(?:on|at)|year\s+ended|period\s+ended|ending(?:\s+on)?)\s*:?\s*({_DATE_TOKEN_PAT})",
    re.I,
)
_FY_COMPACT_RE = re.compile(
    r"\b(?:f\.?\s*y\.?|financial\s+year|year)\s*:?\s*((?:19|20)\d{2})\s*[-–/]\s*((?:19|20)?\d{2})\b",
    re.I,
)
_YEAR_PAIR_RE = re.compile(r"\b((?:19|20)\d{2})\s*[-–/]\s*((?:19|20)?\d{2})\b")

_ACCOUNTING_KEYWORDS = frozenset({
    "trial", "balance", "particulars", "debit", "credit", "total", "grand",
    "opening", "closing", "transactions", "account", "accounts", "ledger",
    "assets", "liabilities", "cash", "bank", "income", "expenditure",
    "profit", "loss", "schedule", "capital", "carried", "brought", "forward",
    "sundry", "debtors", "creditors", "expenses", "revenue", "fund", "college",
})

_ENTITY_BOILERPLATE_TOKENS = frozenset({
    "trial", "balance", "detailed", "consolidated", "general", "ledger", "statement",
    "report", "as", "on", "at", "for", "the", "of", "year", "period", "ended", "ending",
    "from", "to", "page", "no", "continued", "contd", "fy", "financial", "rs", "inr",
    "amount", "amounts", "in", "lakhs", "crores", "rupees", "particulars", "debit",
    "credit", "opening", "closing", "transactions", "dr", "cr", "date", "dated",
})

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

_OSD_ROTATE_RE = re.compile(r"Rotate:\s*(\d+)")
_OSD_CONF_RE = re.compile(r"Orientation confidence:\s*([0-9]+(?:\.[0-9]+)?)")


@dataclass(frozen=True)
class PageTriage:
    """Deterministic Stage A classification and orientation metadata for one PDF page."""

    page_number: int
    source_kind: PageSourceKind
    rotation_deg: int
    osd_confidence: float | None
    role: PageRole
    entity_hint: str | None
    fy_start: date | None
    fy_end: date | None
    has_tb_title: bool
    has_tb_headers: bool
    has_grand_total: bool
    has_carried_forward: bool
    starts_with_brought_forward: bool
    numeric_row_count: int
    top_preview: tuple[str, ...] = ()
    garbled_digital_downgrade: bool = False
    printed_page: int | None = None
    printed_pages: int | None = None
    doc_entity: str | None = None
    doc_entity_confidence: float | None = None


@dataclass(frozen=True)
class TBSegment:
    """One contiguous Trial Balance segment isolated from a PDF."""

    segment_index: int
    page_numbers: tuple[int, ...]
    pages: tuple[PageTriage, ...]
    entity_hint: str | None
    fy_start: date | None
    fy_end: date | None
    has_grand_total: bool
    starts_with_brought_forward: bool
    route: SegmentRoute
    doc_entity: str | None = None
    doc_entity_confidence: float | None = None


@dataclass(frozen=True)
class Diagnostic:
    """Low-confidence page diagnostic: plain English for the CA plus a PII-free structural trace.

    ``message`` is written for a chartered accountant (no system jargon, no
    document text). The remaining fields are the Loop 1/Loop 2 structural
    trace: page number, bucket, entity choice and its calibrated confidence,
    runner-up entity, probability gap, deterministic signals, and boundary
    cue probabilities. Page text and entity hints are never copied here.
    """

    page_number: int
    bucket: str
    message: str
    doc_entity: str | None
    confidence: float | None
    runner_up_entity: str | None
    top_gap: float | None
    source_kind: str
    numeric_row_count: int
    deterministic_role: str
    ai_role: str
    brought_forward_probability: float | None
    grand_total_probability: float | None
    continuation_probability: float | None


@dataclass(frozen=True)
class DocumentTriage:
    """Complete Stage A triage plan preserving all detected Trial Balance segments."""

    source_path: str
    total_pages: int
    pages: tuple[PageTriage, ...]
    segments: tuple[TBSegment, ...]
    primary_index: int | None
    multi_tb_kind: MultiTBKind
    diagnostics: tuple[Diagnostic, ...] = ()
    doc_entity: str | None = None

    @property
    def primary_segment(self) -> TBSegment | None:
        if self.primary_index is None or not (0 <= self.primary_index < len(self.segments)):
            return None
        return self.segments[self.primary_index]


def _collapse_spaced_letters(text: str) -> str:
    text = _collapse_spaced_control_phrases(text)
    tokens = text.split()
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


def rotate_image_clockwise(image: Image.Image, rotation_deg: int) -> Image.Image:
    """Rotate a PIL image clockwise by 0, 90, 180, or 270 degrees losslessly."""
    deg = rotation_deg % 360
    if deg == 0:
        return image
    if deg == 90:
        return image.transpose(Image.Transpose.ROTATE_270)
    if deg == 180:
        return image.transpose(Image.Transpose.ROTATE_180)
    if deg == 270:
        return image.transpose(Image.Transpose.ROTATE_90)
    raise ValueError(f"Unsupported rotation angle: {rotation_deg}")


def _garbled_ratio(spans: list[dict]) -> float:
    total = 0
    garbled = 0
    for item in spans:
        text = str(item.get("text", ""))
        if not text:
            continue
        cid_matches = _CID_TOKEN_RE.findall(text)
        if cid_matches:
            garbled += sum(len(m) for m in cid_matches)
        for ch in text:
            if ch.isspace():
                continue
            total += 1
            code = ord(ch)
            if ch == "\ufffd" or (0xE000 <= code <= 0xF8FF) or (code < 32):
                garbled += 1
    if total == 0:
        return 0.0
    return garbled / total


def _dark_pixel_ratio(gray_image: Image.Image) -> float:
    gray = gray_image if gray_image.mode == "L" else gray_image.convert("L")
    hist = gray.histogram()
    total = sum(hist)
    if total <= 0:
        return 0.0
    dark = sum(hist[:220])
    return dark / total


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["OMP_THREAD_LIMIT"] = "1"
    return env


def _run_tesseract_osd(image_path: Path, tesseract_bin: str) -> tuple[int | None, float | None]:
    try:
        proc = subprocess.run(
            [tesseract_bin, str(image_path), "stdout", "--psm", "0"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
            env=_subprocess_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    combined = f"{proc.stdout}\n{proc.stderr}"
    rot_m = _OSD_ROTATE_RE.search(combined)
    conf_m = _OSD_CONF_RE.search(combined)
    if not rot_m:
        return None, None
    rot = int(rot_m.group(1)) % 360
    if rot not in _VALID_ROTATIONS:
        return None, None
    conf = float(conf_m.group(1)) if conf_m else 0.0
    return rot, conf


def _run_tesseract_tsv_lines(image_path: Path, tesseract_bin: str) -> tuple[list[str], float, int]:
    """Run fast --psm 6 tsv OCR and return (ordered_lines, legibility_score, keyword_hits)."""
    try:
        proc = subprocess.run(
            [tesseract_bin, str(image_path), "stdout", "--psm", "6", "tsv"],
            capture_output=True,
            text=True,
            check=False,
            timeout=25,
            env=_subprocess_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return [], 0.0, 0
    if proc.returncode != 0 or not proc.stdout.strip():
        return [], 0.0, 0

    words: list[tuple[float, float, str, float]] = []
    alpha_good = 0
    keyword_hits = 0
    for row in csv.DictReader(StringIO(proc.stdout), delimiter="\t", quoting=csv.QUOTE_NONE):
        if str(row.get("level", "")).strip() != "5":
            continue
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            left = float(row["left"])
            top = float(row["top"])
            height = float(row["height"])
            conf = float(row.get("conf", 0.0))
        except (KeyError, TypeError, ValueError):
            continue
        if height <= 2:
            continue
        words.append((top + height / 2.0, left, text, conf))
        cleaned_alpha = re.sub(r"[^A-Za-z]", "", text)
        if len(cleaned_alpha) >= 3 and conf >= 45.0:
            alpha_good += 1
            if cleaned_alpha.lower() in _ACCOUNTING_KEYWORDS:
                keyword_hits += 1

    if not words:
        return [], 0.0, 0

    words.sort(key=lambda item: (item[0], item[1]))
    grouped: list[list[tuple[float, float, str, float]]] = []
    for item in words:
        if not grouped:
            grouped.append([item])
            continue
        anchor_y = statistics.mean(w[0] for w in grouped[-1])
        if abs(item[0] - anchor_y) <= 12.0:
            grouped[-1].append(item)
        else:
            grouped.append([item])

    lines = [
        " ".join(w[2] for w in sorted(group, key=lambda w: w[1])).strip()
        for group in grouped
    ]
    lines = [ln for ln in lines if ln]
    score = float(alpha_good) + 3.0 * float(keyword_hits)
    return lines, score, keyword_hits


def _digital_lines_from_spans(spans: list[dict]) -> list[str]:
    """Cluster whole spans in display order, without re-tokenizing every ledger."""
    items = []
    for item in spans:
        x0, y0, _, y1 = item["bbox"]
        if text := item["text"].strip():
            items.append(((y0 + y1) / 2, x0, text, y1 - y0))
    if not items:
        return []
    tolerance = 0.45 * max(1.0, statistics.median(height for _, _, _, height in items))
    groups: list[list[tuple[float, str]]] = []
    y_sum = 0.0
    for y, x, text, _ in sorted(items):
        if not groups or abs(y - y_sum / len(groups[-1])) > tolerance:
            groups.append([])
            y_sum = 0.0
        groups[-1].append((x, text))
        y_sum += y
    return [" ".join(text for _, text in sorted(group)) for group in groups]


def _parse_single_date(raw: str) -> date | None:
    cleaned = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\b", r"\1", raw.strip(), flags=re.I)
    cleaned = re.sub(r",", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    def _plausible(d: date) -> date | None:
        return d if 1990 <= d.year <= 2035 else None

    # ISO YYYY-MM-DD
    m = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", cleaned)
    if m:
        try:
            return _plausible(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            return None

    # DD-MM-YYYY / DD.MM.YY
    m = re.fullmatch(r"(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})", cleaned)
    if m:
        day, month, year = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if year < 100:
            year += 2000 if year <= 50 else 1900
        try:
            return _plausible(date(year, month, day))
        except ValueError:
            return None

    # DD Mon YYYY or DD-Mon-YYYY
    m = re.fullmatch(r"(\d{1,2})[-/.\s]+([A-Za-z]+)[-/.\s]+(\d{2,4})", cleaned)
    if m:
        month = _MONTHS.get(m.group(2).lower())
        if month is not None:
            day, year = int(m.group(1)), int(m.group(3))
            if year < 100:
                year += 2000 if year <= 50 else 1900
            try:
                return _plausible(date(year, month, day))
            except ValueError:
                return None

    # Mon DD YYYY
    m = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2})\s+(\d{4})", cleaned)
    if m:
        month = _MONTHS.get(m.group(1).lower())
        if month is not None:
            try:
                return _plausible(date(int(m.group(3)), month, int(m.group(2))))
            except ValueError:
                return None

    return None


def _parse_year_pair(y1_str: str, y2_str: str) -> tuple[date, date] | None:
    y1 = int(y1_str)
    y2 = int(y2_str)
    if y2 < 100:
        century = (y1 // 100) * 100
        y2 = century + y2
        if y2 < y1:
            y2 += 100
    if y2 == y1 + 1 and 1980 <= y1 <= 2100:
        return date(y1, 4, 1), date(y2, 3, 31)
    return None


def _extract_fy_range(top_lines: list[str]) -> tuple[date | None, date | None]:
    text = "\n".join(top_lines)

    for m in _DATE_RANGE_RE.finditer(text):
        d1 = _parse_single_date(m.group(1))
        d2 = _parse_single_date(m.group(2))
        if d1 and d2 and d1 <= d2 and (d2 - d1).days <= 550:
            return d1, d2
        if d1 is None and d2 is not None and d2.month == 3:
            return date(d2.year - 1, 4, 1), d2

    for m in _FY_COMPACT_RE.finditer(text):
        pair = _parse_year_pair(m.group(1), m.group(2))
        if pair:
            return pair

    for m in _AS_ON_DATE_RE.finditer(text):
        d_end = _parse_single_date(m.group(1))
        if d_end:
            if d_end.month == 3:
                return date(d_end.year - 1, 4, 1), d_end
            if d_end.month == 12 and d_end.day == 31:
                return date(d_end.year, 1, 1), d_end
            return date(d_end.year - 1, 4, 1), d_end

    for line in top_lines:
        if re.search(r"\b(?:trial\s+bal|financial\s+year|f\.?\s*y\.?|period|year|as\s+(?:on|at))\b", line, re.I):
            for m in _YEAR_PAIR_RE.finditer(line):
                pair = _parse_year_pair(m.group(1), m.group(2))
                if pair:
                    return pair

    return None, None


def _count_amount_tokens(line: str) -> int:
    return len(_AMOUNT_TOKEN_RE.findall(line))


def _split_top_banner_lines(lines: list[str]) -> tuple[list[str], int]:
    """Return (top_zone_lines, first_table_body_idx) above the first numeric data rows."""
    top: list[str] = []
    first_body_idx = len(lines)
    for idx, raw in enumerate(lines):
        compact = _collapse_spaced_letters(raw).strip()
        if not compact:
            continue
        if _PAGE_NUM_RE.fullmatch(compact):
            continue
        amt_count = _count_amount_tokens(compact)
        # Stop the top banner zone at the first numeric ledger row (but keep date/FY lines).
        has_date = bool(_DATE_RANGE_RE.search(compact) or _AS_ON_DATE_RE.search(compact) or _FY_COMPACT_RE.search(compact))
        if amt_count >= 1 and not has_date and not _TB_TITLE_RE.search(compact) and not _NON_TB_STATEMENT_RE.search(compact):
            # Ignore a solitary year token like "2024" in a banner.
            tokens = _AMOUNT_TOKEN_RE.findall(compact)
            all_years = all(re.fullmatch(r"\s*(?:19|20)\d{2}\s*", tok) for tok in tokens)
            if not all_years:
                first_body_idx = idx
                break
        top.append(compact)
        if len(top) >= 12:
            first_body_idx = idx + 1
            break
    return top, first_body_idx


def _has_tb_column_headers(lines: list[str]) -> bool:
    window = [_collapse_spaced_letters(ln) for ln in lines[:18]]
    for i in range(len(window)):
        chunk = " ".join(window[i : i + 3])
        if _PARTICULARS_HEADER_RE.search(chunk) and _BALANCE_HEADER_RE.search(chunk):
            return True
    return False


def _is_ocr_noise_line(line: str) -> bool:
    words = re.findall(r"[A-Za-z]+", line)
    if not words:
        return True
    if any(len(w) > 22 for w in words):
        return True
    short_words = sum(1 for w in words if len(w) <= 2)
    if len(words) >= 3 and short_words / len(words) >= 0.6:
        return True
    long_words = [w for w in words if len(w) >= 4]
    if not long_words:
        return True
    return False


def _extract_entity_hint(top_lines: list[str]) -> str | None:
    for raw in top_lines:
        line = _collapse_spaced_letters(raw).strip()
        if len(line) < 3 or _is_ocr_noise_line(line):
            continue
        if _PAGE_NUM_RE.fullmatch(line) or _UNIT_LINE_RE.fullmatch(line):
            continue
        if _TB_TITLE_RE.fullmatch(line) or _NON_TB_STATEMENT_RE.fullmatch(line):
            continue
        if _PARTICULARS_HEADER_RE.search(line) and _BALANCE_HEADER_RE.search(line):
            continue
        if re.match(r"^(?:as\s+(?:on|at)|for\s+the\s+(?:year|period)|from\s+\d|date\s*:|f\.?\s*y\.?)\b", line, re.I):
            continue
        # Strip inline "Trial Balance..." suffix if entity + title share a line.
        cleaned = re.split(r"\b(?:trial\s+bal(?:ance|\.?)|as\s+(?:on|at)|for\s+the\s+year)\b", line, maxsplit=1, flags=re.I)[0].strip(" -–—:|,")
        if len(cleaned) >= 3 and any(ch.isalpha() for ch in cleaned):
            tokens = _entity_tokens(cleaned)
            if tokens:
                return cleaned
    return None


def _entity_tokens(hint: str | None) -> frozenset[str]:
    if not hint:
        return frozenset()
    raw_words = re.findall(r"[a-z]{2,}", hint.lower())
    return frozenset(w for w in raw_words if w not in _ENTITY_BOILERPLATE_TOKENS)


def _entities_differ(hint_a: str | None, hint_b: str | None) -> bool:
    toks_a = _entity_tokens(hint_a)
    toks_b = _entity_tokens(hint_b)
    if len(toks_a) < 2 or len(toks_b) < 2:
        return False
    if toks_a <= toks_b or toks_b <= toks_a:
        return False
    inter = len(toks_a & toks_b)
    union = len(toks_a | toks_b)
    return (inter / union) < 0.35


def _detect_page_signals(
    lines: list[str],
    *,
    page_number: int,
    source_kind: PageSourceKind,
    rotation_deg: int,
    osd_confidence: float | None,
    garbled_digital_downgrade: bool = False,
) -> PageTriage:
    non_empty = [ln.strip() for ln in lines if ln.strip()]
    joined_chars = sum(len("".join(ln.split())) for ln in non_empty)
    if joined_chars < 15:
        return PageTriage(
            page_number=page_number,
            source_kind="blank" if source_kind != "digital" else "blank",
            rotation_deg=rotation_deg,
            osd_confidence=osd_confidence,
            role="BLANK",
            entity_hint=None,
            fy_start=None,
            fy_end=None,
            has_tb_title=False,
            has_tb_headers=False,
            has_grand_total=False,
            has_carried_forward=False,
            starts_with_brought_forward=False,
            numeric_row_count=0,
            top_preview=(),
            garbled_digital_downgrade=garbled_digital_downgrade,
        )

    top_lines, first_body_idx = _split_top_banner_lines(non_empty)
    # A stray digit above a scanned title can look like the first ledger.
    # Look for an explicit banner before the first row of paired amounts.
    if source_kind == "scanned" and not _has_tb_column_headers(top_lines) and not _TB_TITLE_RE.search("\n".join(top_lines)):
        for i in range(first_body_idx, len(non_empty)):
            line = non_empty[i]
            if _TB_TITLE_RE.search(line) or _NON_TB_STATEMENT_RE.search(line):
                banner, offset = _split_top_banner_lines(non_empty[i:])
                top_lines.extend(banner)
                first_body_idx = i + offset
                break
            if _count_amount_tokens(line) >= 2 or _PARTICULARS_HEADER_RE.search(line):
                break
    top_text = "\n".join(top_lines)
    has_tb_title = bool(_TB_TITLE_RE.search(top_text))
    has_non_tb_banner = bool(
        (_NON_TB_STATEMENT_RE.search(top_text) or _NON_TB_INVENTORY_TITLE_RE.search(top_text))
        and not has_tb_title
    )
    has_tb_headers = _has_tb_column_headers(non_empty)
    fy_start, fy_end = _extract_fy_range(top_lines)
    entity_hint = _extract_entity_hint(top_lines)

    body_lines = non_empty[first_body_idx:] if first_body_idx < len(non_empty) else []
    numeric_row_count = sum(1 for ln in body_lines if _count_amount_tokens(ln) >= 1)

    # Check whether the first table row(s) start with Brought Forward / B/F before any normal ledger rows.
    starts_with_bf = False
    seen_normal_numeric = 0
    for ln in body_lines[:8]:
        compact = _collapse_spaced_letters(ln).strip()
        if not compact or _PAGE_NUM_RE.fullmatch(compact) or _UNIT_LINE_RE.fullmatch(compact):
            continue
        if _PARTICULARS_HEADER_RE.search(compact) and _BALANCE_HEADER_RE.search(compact) and _count_amount_tokens(compact) == 0:
            continue
        if _BROUGHT_FORWARD_RE.search(compact):
            if seen_normal_numeric == 0:
                starts_with_bf = True
            break
        if _count_amount_tokens(compact) >= 1:
            seen_normal_numeric += 1
            if seen_normal_numeric >= 2:
                break

    printed_page = printed_pages = None
    for line in non_empty:
        if match := _PRINTED_PAGE_RE.search(line):
            printed_page = int(match[1]) or None
            if match[2] and printed_page and int(match[2]) >= printed_page:
                printed_pages = int(match[2])
            break

    # A section total followed by more ledger lines is not a page boundary.
    has_grand_total = False
    explicit_total = False
    has_carried_forward = False
    scan_tail = body_lines if body_lines else non_empty
    for ln in scan_tail:
        compact = _collapse_spaced_letters(ln).strip()
        if _CARRIED_FORWARD_RE.search(compact):
            has_carried_forward = True
            continue
        # Strip trailing amounts to test label against GRAND_TOTAL_RE.
        label_part = _AMOUNT_TOKEN_RE.sub(" ", compact).strip(" :-–—|.")
        if _GRAND_TOTAL_RE.search(compact) or (label_part and _GRAND_TOTAL_RE.search(label_part)):
            has_grand_total = True
            explicit_total |= bool(re.search(r"\b(?:grand|over\s*all)\s*t", compact, re.I))
        elif has_grand_total and not explicit_total and _count_amount_tokens(compact) >= 2 and not _PRINTED_PAGE_RE.search(compact):
            has_grand_total = False

    if has_non_tb_banner:
        role: PageRole = "NON_TB_STATEMENT"
    elif has_tb_title or has_tb_headers or numeric_row_count >= 3:
        role = "TB_START" if (has_tb_title or has_tb_headers) else "TB_CONTINUATION"
    else:
        role = "COVER_OR_NOTES"

    return PageTriage(
        page_number=page_number,
        source_kind=source_kind,
        rotation_deg=rotation_deg,
        osd_confidence=osd_confidence,
        role=role,
        entity_hint=entity_hint,
        fy_start=fy_start,
        fy_end=fy_end,
        has_tb_title=has_tb_title,
        has_tb_headers=has_tb_headers,
        has_grand_total=has_grand_total,
        has_carried_forward=has_carried_forward,
        starts_with_brought_forward=starts_with_bf,
        numeric_row_count=numeric_row_count,
        top_preview=tuple(top_lines[:5]),
        garbled_digital_downgrade=garbled_digital_downgrade,
        printed_page=printed_page,
        printed_pages=printed_pages,
    )


def _triage_scanned_page_image(
    page_number: int,
    raw_image: Image.Image,
    temp_dir: Path,
    tesseract_bin: str,
    *,
    garbled_digital_downgrade: bool = False,
) -> PageTriage:
    cleaned, _ = remove_color_ink_stamps(raw_image)
    if _dark_pixel_ratio(cleaned) < BLANK_INK_RATIO_THRESHOLD:
        return PageTriage(
            page_number=page_number,
            source_kind="blank",
            rotation_deg=0,
            osd_confidence=None,
            role="BLANK",
            entity_hint=None,
            fy_start=None,
            fy_end=None,
            has_tb_title=False,
            has_tb_headers=False,
            has_grand_total=False,
            has_carried_forward=False,
            starts_with_brought_forward=False,
            numeric_row_count=0,
            top_preview=(),
            garbled_digital_downgrade=garbled_digital_downgrade,
        )

    base_path = temp_dir / f"triage-{page_number}-0.png"
    cleaned.save(base_path, format="PNG")
    osd_rot, osd_conf = _run_tesseract_osd(base_path, tesseract_bin)

    chosen_rot = 0
    if osd_rot is not None and osd_conf is not None and osd_conf >= OSD_MIN_CONFIDENCE:
        chosen_rot = osd_rot
        if chosen_rot == 0:
            lines, _, _ = _run_tesseract_tsv_lines(base_path, tesseract_bin)
        else:
            rot_path = temp_dir / f"triage-{page_number}-{chosen_rot}.png"
            rotate_image_clockwise(cleaned, chosen_rot).save(rot_path, format="PNG")
            lines, _, _ = _run_tesseract_tsv_lines(rot_path, tesseract_bin)
    else:
        lines_0, score_0, kw_0 = _run_tesseract_tsv_lines(base_path, tesseract_bin)
        best_lines = lines_0
        best_score = score_0
        best_rot = 0
        if score_0 < 10.0 and kw_0 < 2:
            for deg in (90, 180, 270):
                rot_path = temp_dir / f"triage-{page_number}-{deg}.png"
                rotate_image_clockwise(cleaned, deg).save(rot_path, format="PNG")
                cand_lines, cand_score, _ = _run_tesseract_tsv_lines(rot_path, tesseract_bin)
                if cand_score > best_score:
                    best_score = cand_score
                    best_rot = deg
                    best_lines = cand_lines
            if best_rot != 0 and best_score >= max(6.0, 1.5 * score_0):
                chosen_rot = best_rot
                lines = best_lines
            else:
                chosen_rot = 0
                lines = lines_0
        else:
            lines = lines_0

    return _detect_page_signals(
        lines,
        page_number=page_number,
        source_kind="scanned",
        rotation_deg=chosen_rot,
        osd_confidence=osd_conf,
        garbled_digital_downgrade=garbled_digital_downgrade,
    )


def _reread_scan_gaps(
    path: Path, pages: list[PageTriage], dpi: int, temp_dir: Path, tesseract_bin: str,
) -> None:
    """Recheck apparent separators inside an open scanned table at double resolution.

    Use the orientation of the preceding table for this independent read.
    Only a positive statement title or page counter can replace the initial
    classification. Never turn a blank or a known different statement into a gap.
    """
    orientation = None
    with pymupdf.open(path) as doc:
        for i, page in enumerate(pages):
            if page.source_kind != "scanned" or page.role == "NON_TB_STATEMENT" or page.has_grand_total:
                orientation = None
            elif page.has_tb_title:
                orientation = page.rotation_deg
            elif page.role == "COVER_OR_NOTES" and orientation is not None:
                pix = doc[i].get_pixmap(dpi=dpi * 2, colorspace=pymupdf.csGRAY)
                image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
                image_path = temp_dir / f"detail-{page.page_number}.png"
                rotate_image_clockwise(image, orientation).save(image_path)
                lines, _, _ = _run_tesseract_tsv_lines(image_path, tesseract_bin)
                detail = _detect_page_signals(
                    lines, page_number=page.page_number, source_kind="scanned",
                    rotation_deg=orientation, osd_confidence=None,
                    garbled_digital_downgrade=page.garbled_digital_downgrade,
                )
                if detail.has_tb_title or detail.printed_pages or detail.role == "NON_TB_STATEMENT":
                    pages[i] = detail
                    if detail.role == "NON_TB_STATEMENT":
                        orientation = None


def _numbered_tb_runs(pages: list[PageTriage]) -> dict[int, int]:
    """Infer physical [start, stop) from independently corroborated page counters.

    Even an interior "Page x of y" identifies both boundaries. Require
    another counter at its predicted offset and an actual TB title. A new
    page one, a different statement, or an incompatible period vetoes it.
    """
    spans: dict[int, int] = {}
    for i, page in enumerate(pages):
        if not page.printed_page or not page.printed_pages:
            continue
        start = i + 1 - page.printed_page
        stop = start + page.printed_pages
        if start < 0 or stop > len(pages) or start in spans:
            continue
        run = pages[start:stop]
        if any(p.role in ("BLANK", "NON_TB_STATEMENT") for p in run):
            continue
        if not any(p.has_tb_title for p in run) or any(p.printed_page == 1 for p in run[1:]):
            continue
        # A packet can have continuous physical pagination across distinct
        # books. Do not bridge a completed TB to a new entity's banner.
        if any(
            prev.has_grand_total and not prev.has_carried_forward and nxt.has_tb_title
            and _entities_differ(prev.entity_hint, nxt.entity_hint)
            for prev, nxt in pairwise(run)
        ):
            continue
        if not any(
            p is not page and p.printed_page == n and p.printed_pages in (None, page.printed_pages)
            for n, p in enumerate(run, 1)
        ):
            continue
        dated = [p for p in run if p.has_tb_title or p.source_kind == "digital"]
        if len({p.fy_end for p in dated if p.fy_end}) > 1 or len({p.fy_start for p in dated if p.fy_start}) > 1:
            continue
        spans[start] = stop
    return spans


def _segment_pages(pages: list[PageTriage]) -> tuple[list[PageTriage], tuple[TBSegment, ...]]:
    """Run the TB boundary state machine over triaged pages and preserve ALL TB segments."""
    refined: list[PageTriage] = list(pages)
    segments_raw: list[list[PageTriage]] = []
    current: list[PageTriage] = []

    def _current_fy() -> tuple[date | None, date | None]:
        for p in current:
            if p.fy_start is not None or p.fy_end is not None:
                return p.fy_start, p.fy_end
        return None, None

    def _current_entity() -> str | None:
        for p in current:
            if p.entity_hint:
                return p.entity_hint
        return None

    def _flush() -> None:
        nonlocal current
        if current:
            segments_raw.append(current)
            current = []

    numbered = _numbered_tb_runs(pages)
    through = 0
    for idx, page in enumerate(pages):
        if idx < through:
            continue
        if idx in numbered:
            _flush()
            through = numbered[idx]
            for j in range(idx, through):
                refined[j] = replace(pages[j], role="TB_START" if j == idx else "TB_CONTINUATION")
            segments_raw.append(refined[idx:through])
            continue
        if page.role == "NON_TB_STATEMENT":
            _flush()
            continue

        if page.role in ("BLANK", "COVER_OR_NOTES"):
            if current:
                # Close if the current TB already hit a closing Grand Total,
                # or if there is no TB continuation page right after a single blank.
                prev = current[-1]
                next_page = pages[idx + 1] if idx + 1 < len(pages) else None
                bridge_blank = (
                    page.role == "BLANK"
                    and not prev.has_grand_total
                    and next_page is not None
                    and next_page.role in ("TB_START", "TB_CONTINUATION")
                    and not (next_page.fy_end and _current_fy()[1] and next_page.fy_end != _current_fy()[1])
                )
                if not bridge_blank:
                    _flush()
            continue

        # page.role is TB_START or TB_CONTINUATION
        if not current:
            # First page of a new segment.
            refined[idx] = PageTriage(**{**page.__dict__, "role": "TB_START"})
            current = [refined[idx]]
            continue

        prev = current[-1]
        cur_fy_start, cur_fy_end = _current_fy()
        cur_entity = _current_entity()

        # A sudden portrait<->landscape orientation flip without a TB title or B/F indicates an appended schedule.
        orientation_axis_flipped = (
            page.source_kind == "scanned"
            and prev.source_kind == "scanned"
            and (page.rotation_deg % 180) != (prev.rotation_deg % 180)
            and not page.has_tb_title
            and not page.starts_with_brought_forward
        )
        if orientation_axis_flipped:
            _flush()
            refined[idx] = PageTriage(**{**page.__dict__, "role": "NON_TB_STATEMENT"})
            continue

        fy_changed = (
            not page.starts_with_brought_forward
            and (
                (page.fy_end is not None and cur_fy_end is not None and page.fy_end != cur_fy_end)
                or (page.fy_start is not None and cur_fy_start is not None and page.fy_start != cur_fy_start)
            )
        )
        entity_changed = (
            not page.starts_with_brought_forward
            and page.has_tb_title
            and _entities_differ(cur_entity, page.entity_hint)
            and prev.has_grand_total
            and not prev.has_carried_forward
        )
        page_reset = page.printed_page == 1 and page.has_tb_title and not page.starts_with_brought_forward
        consecutive = prev.printed_page is not None and page.printed_page == prev.printed_page + 1
        prev_closed_cleanly = (
            prev.has_grand_total
            and not prev.has_carried_forward
            and not page.starts_with_brought_forward
            and (page.has_tb_title or page.has_tb_headers or any(p.has_tb_title for p in current))
        )
        fresh_banner_after_continuations = (
            not page.starts_with_brought_forward
            and not consecutive
            and (page.has_tb_title or page.fy_end is not None)
            and len(current) >= 2
            and not prev.has_tb_title
            and prev.fy_end is None
            and not current[-2].has_tb_title
            and current[-2].fy_end is None
        )

        if page_reset or fy_changed or entity_changed or prev_closed_cleanly or fresh_banner_after_continuations:
            _flush()
            refined[idx] = PageTriage(**{**page.__dict__, "role": "TB_START"})
            current = [refined[idx]]
        else:
            refined[idx] = PageTriage(**{**page.__dict__, "role": "TB_CONTINUATION"})
            current.append(refined[idx])

    _flush()

    segments: list[TBSegment] = []
    for seg_idx, seg_pages in enumerate(segments_raw):
        entity_hint = next((p.entity_hint for p in seg_pages if p.entity_hint), None)
        dated = next((p for p in seg_pages if p.has_tb_title and p.fy_end), None)
        fy_start = dated.fy_start if dated else next((p.fy_start for p in seg_pages if p.fy_start), None)
        fy_end = dated.fy_end if dated else next((p.fy_end for p in seg_pages if p.fy_end), None)
        has_gt = any(p.has_grand_total for p in seg_pages)
        starts_bf = seg_pages[0].starts_with_brought_forward
        all_digital = all(p.source_kind == "digital" for p in seg_pages)
        route: SegmentRoute = "digital_deterministic" if all_digital else "vision_stage_b"
        segments.append(
            TBSegment(
                segment_index=seg_idx,
                page_numbers=tuple(p.page_number for p in seg_pages),
                pages=tuple(seg_pages),
                entity_hint=entity_hint,
                fy_start=fy_start,
                fy_end=fy_end,
                has_grand_total=has_gt,
                starts_with_brought_forward=starts_bf,
                route=route,
            )
        )

    return refined, tuple(segments)


def _classify_multi_tb_and_primary(segments: tuple[TBSegment, ...]) -> tuple[MultiTBKind, int | None]:
    if not segments:
        return "none", None
    if len(segments) == 1:
        return "single", 0

    fy_ends = {seg.fy_end for seg in segments if seg.fy_end is not None}
    distinct_fys = len(fy_ends) >= 2
    distinct_entities = any(
        _entities_differ(segments[i].entity_hint, segments[j].entity_hint)
        for i in range(len(segments))
        for j in range(i + 1, len(segments))
    )

    fy_list = [seg.fy_end for seg in segments if seg.fy_end is not None]
    all_distinct_fys = distinct_fys and len(fy_list) == len(fy_ends) and len(fy_ends) >= len(segments) - 1

    if all_distinct_fys:
        kind: MultiTBKind = "multi_fy"
    elif distinct_fys and distinct_entities:
        kind = "mixed"
    elif distinct_fys:
        kind = "multi_fy"
    elif distinct_entities:
        kind = "multi_entity"
    else:
        kind = "multi_entity"

    # A schedule with numbers and a total is weaker evidence than a titled
    # TB. Prefer the latest FY within a year pack, then the first complete
    # statement. A corroborated page sequence can survive an unreadable footer.
    primary = max(
        segments,
        key=lambda s: (
            any(p.has_tb_title for p in s.pages),
            not s.starts_with_brought_forward,
            (s.fy_end or date.min) if kind == "multi_fy" else date.min,
            s.has_grand_total or bool(_numbered_tb_runs(list(s.pages))),
            -s.segment_index,
        ),
    ).segment_index

    return kind, primary


# --- Stage A Decisions classifier: declarative CA document entities + boundary cues ---
# One Decisions API call per PDF asks, per page: which of the nine CA document
# entities it is (choice), and three boundary-cue probabilities (starts with
# Brought Forward, has a Grand Total, is a continuation). Roles are then derived
# declaratively in code and fused with the deterministic signals above, so the
# same classifier adapts cleanly to future multi-document routing. Any failure
# (mock mode, missing key, budget, transport, malformed answer) returns None
# and the deterministic triage below is used unchanged.

_AI_SCHEMA_VERSION = "stage-a-ca-decisions-v1"
CA_ENTITY_CLASSES: tuple[str, ...] = (
    "trial_balance",
    "balance_sheet",
    "profit_and_loss",
    "bank_statement",
    "cash_book",
    "schedules_notes",
    "tax_gst_filing",
    "cover_audit_report",
    "blank_or_other",
)
ENTITY_CRITERIA: dict[str, str] = {
    "trial_balance": "Trial Balance statement (Trial Balance title/header, Particulars with Debit/Credit balances, usually a Grand Total).",
    "balance_sheet": "Balance Sheet (assets, liabilities and funds as at a date), including detailed balance sheet schedules.",
    "profit_and_loss": "Profit & Loss, or Income & Expenditure, statement for a period.",
    "bank_statement": "Bank statement or bank reconciliation statement.",
    "cash_book": "Cash book, Receipts & Payments statement, or Cash Flow statement.",
    "schedules_notes": "Schedules, group summaries, registers, notes to accounts, accounting policies, or supporting lists forming part of the accounts.",
    "tax_gst_filing": "Tax or GST return, challan, or filing working.",
    "cover_audit_report": "Auditor's report, audit annexure or observations, or a cover letter.",
    "blank_or_other": "Blank page or anything else not listed above.",
}
_ENTITY_FALLBACK_ROLE: dict[str, PageRole] = {
    "balance_sheet": "NON_TB_STATEMENT",
    "profit_and_loss": "NON_TB_STATEMENT",
    "bank_statement": "NON_TB_STATEMENT",
    "cash_book": "NON_TB_STATEMENT",
    "schedules_notes": "NON_TB_STATEMENT",
    "tax_gst_filing": "NON_TB_STATEMENT",
    "cover_audit_report": "NON_TB_STATEMENT",
    "blank_or_other": "COVER_OR_NOTES",
}
_DIAGNOSTIC_MESSAGES: dict[str, str] = {
    "AMBIGUOUS_TIE": "Page {n} could be two different kinds of document, so we could not tell which it is. Please check this page before posting.",
    "UNKNOWN_DOCUMENT_TYPE": "Page {n} does not clearly match any known document type. Please check this page before posting.",
    "POOR_SCAN_QUALITY": "Page {n} is a poor-quality scan and is hard to read, so we could not classify it confidently. Please check this page before posting.",
    "MIXED_OR_PARTIAL_PAGE": "Page {n} appears to contain more than one part, or only part of a statement, so its boundaries are unclear. Please check this page before posting.",
}


@dataclass(frozen=True)
class AiPageDecision:
    """Validated Decisions answers for one page (calibrated probabilities in [0, 1])."""

    page_number: int
    entity: str
    entity_probabilities: dict[str, float]
    entity_confidence: float
    brought_forward_probability: float
    grand_total_probability: float
    continuation_probability: float


AiDecisionsProvider = Callable[[Path, int], "list[AiPageDecision] | None"]


def _is_probability(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0.0 <= float(value) <= 1.0


def _decisions_questions(page_count: int) -> dict[str, Any]:
    questions: dict[str, Any] = {}
    for n in range(1, page_count + 1):
        questions[f"page_{n}_entity"] = {
            "type": "choice",
            "instructions": f"Consider page {n} of the PDF document in the input (pages counted from 1 in document order). What kind of document is page {n}?",
            "criteria": dict(ENTITY_CRITERIA),
        }
        questions[f"page_{n}_starts_with_brought_forward"] = {
            "type": "noul",
            "instructions": f"On page {n} of the PDF, does the first ledger or table row read 'Brought Forward' (or 'B/F')?",
        }
        questions[f"page_{n}_has_grand_total"] = {
            "type": "noul",
            "instructions": f"On page {n} of the PDF, is there a Grand Total (or final total) row for that statement on this page?",
        }
        questions[f"page_{n}_is_continuation"] = {
            "type": "noul",
            "instructions": f"Is page {n} of the PDF a continuation of a statement that began on an earlier page?",
        }
    return questions


def _noul_probability(answer: Any) -> float | None:
    if not isinstance(answer, dict) or answer.get("type") != "noul":
        return None
    prob = answer.get("noul")
    conf = answer.get("confidence")
    if not _is_probability(prob) or not _is_probability(conf):
        return None
    if abs(float(conf) - max(float(prob), 1.0 - float(prob))) > 0.02:
        return None
    return float(prob)


def _page_decisions_from_answers(answers: Any, page_count: int) -> list[AiPageDecision] | None:
    if not isinstance(answers, dict):
        return None
    decisions: list[AiPageDecision] = []
    for n in range(1, page_count + 1):
        entity_answer = answers.get(f"page_{n}_entity")
        if not isinstance(entity_answer, dict) or entity_answer.get("type") != "choice":
            return None
        probs = entity_answer.get("probabilities")
        choice = entity_answer.get("choice")
        conf = entity_answer.get("confidence")
        if choice not in ENTITY_CRITERIA or not isinstance(probs, dict) or set(probs) != set(ENTITY_CRITERIA):
            return None
        if not all(_is_probability(v) for v in probs.values()) or not _is_probability(conf):
            return None
        prob_map = {str(k): float(v) for k, v in probs.items()}
        if abs(sum(prob_map.values()) - 1.0) > 0.02 or abs(float(conf) - max(prob_map.values())) > 0.02:
            return None
        bf = _noul_probability(answers.get(f"page_{n}_starts_with_brought_forward"))
        gt = _noul_probability(answers.get(f"page_{n}_has_grand_total"))
        cont = _noul_probability(answers.get(f"page_{n}_is_continuation"))
        if bf is None or gt is None or cont is None:
            return None
        decisions.append(
            AiPageDecision(
                page_number=n,
                entity=str(choice),
                entity_probabilities=prob_map,
                entity_confidence=float(conf),
                brought_forward_probability=bf,
                grand_total_probability=gt,
                continuation_probability=cont,
            )
        )
    return decisions


def _classify_pages_with_ai(pdf_path: Path, page_count: int) -> list[AiPageDecision] | None:
    """One cached Decisions call for the whole PDF; None means deterministic fallback.

    The gateway is loaded lazily: this module must stay importable and fully
    deterministic offline (mock mode, missing key, or an unavailable gateway),
    while the provider client itself lives in ``src.ai.gateway``.
    """
    import importlib

    try:
        gateway = importlib.import_module("src.ai.gateway")
    except Exception:
        return None
    if not gateway.decisions_enabled():
        return None
    call_decisions = gateway.call_decisions
    try:
        data = pdf_path.read_bytes()
    except OSError:
        return None
    if len(data) > 50_000_000 or not data.startswith(b"%PDF"):
        return None
    questions = _decisions_questions(page_count)
    input_blocks = [
        {"type": "text", "text": f"PDF document with {page_count} page(s), counted from 1 in document order.\n"},
        {"type": "document", "data": base64.b64encode(data).decode("ascii"), "mime_type": "application/pdf"},
    ]
    result = call_decisions(
        input_blocks=input_blocks,
        questions=questions,
        source_doc_id="sha256:" + hashlib.sha256(data).hexdigest(),
        schema_version=_AI_SCHEMA_VERSION,
        estimated_input_tokens=page_count * 1500 + len(questions) * 80,
    )
    if result is None:
        return None
    return _page_decisions_from_answers(result.answers, page_count)


def _derive_ai_roles(
    refined_pages: list[PageTriage],
    deterministic_by_number: dict[int, PageTriage],
    decisions: list[AiPageDecision],
) -> tuple[list[PageRole], list[str | None], list[float | None], list[Diagnostic]]:
    """Map (entity choice, boundary cues, deterministic signals) to a PageRole per page."""
    roles: list[PageRole] = []
    entities: list[str | None] = []
    confidences: list[float | None] = []
    diagnostics: list[Diagnostic] = []
    prev_role: str | None = None
    prev_gt_probability = 0.0
    for page, decision in zip(refined_pages, decisions, strict=True):
        det = deterministic_by_number.get(page.page_number, page)
        entity = decision.entity
        confidence = decision.entity_confidence
        # Explicit printed-title vetoes: a deterministic non-TB banner (or a TB
        # title plus TB headers) overrides a low-confidence opposing AI choice.
        if entity == "trial_balance" and det.role == "NON_TB_STATEMENT" and confidence < 0.95:
            entity = max(
                (name for name in CA_ENTITY_CLASSES if name != "trial_balance"),
                key=lambda name: decision.entity_probabilities.get(name, 0.0),
            )
            confidence = decision.entity_probabilities.get(entity, 0.0)
        elif entity != "trial_balance" and det.has_tb_title and det.has_tb_headers and confidence < 0.90:
            entity = "trial_balance"
            confidence = decision.entity_probabilities.get("trial_balance", 0.0)
        if det.source_kind == "blank" or det.role == "BLANK":
            role: PageRole = "BLANK"
        elif entity != "trial_balance":
            role = _ENTITY_FALLBACK_ROLE[entity]
        else:
            continuation_cue = decision.continuation_probability >= 0.5 or decision.brought_forward_probability >= 0.5
            if prev_role in ("TB_START", "TB_CONTINUATION"):
                fresh_start = (det.printed_page == 1 or prev_gt_probability >= 0.5) and not continuation_cue
                role = "TB_START" if fresh_start else "TB_CONTINUATION"
            else:
                role = "TB_START"
        roles.append(role)
        entities.append(entity)
        confidences.append(confidence)

        ranked = sorted(decision.entity_probabilities.items(), key=lambda item: item[1], reverse=True)
        top_probability = ranked[0][1] if ranked else 0.0
        runner_up, runner_probability = ranked[1] if len(ranked) > 1 else (None, None)
        top_gap = (top_probability - runner_probability) if runner_probability is not None else None
        conf = decision.entity_confidence
        buckets: list[str] = []
        if (det.source_kind == "scanned" or det.garbled_digital_downgrade) and conf < 0.70 and (
            det.numeric_row_count < 3 or len(det.top_preview) < 2 or conf < 0.60
        ):
            buckets.append("POOR_SCAN_QUALITY")
        if top_gap is not None and top_gap < 0.10 and conf < 0.90:
            buckets.append("AMBIGUOUS_TIE")
        if conf < 0.50:
            buckets.append("UNKNOWN_DOCUMENT_TYPE")
        if (
            (decision.brought_forward_probability > 0.7 and decision.grand_total_probability > 0.7)
            or (decision.grand_total_probability > 0.7 and decision.continuation_probability > 0.7)
            or (entity == "trial_balance" and 0.35 <= decision.continuation_probability <= 0.65 and conf < 0.70)
        ):
            buckets.append("MIXED_OR_PARTIAL_PAGE")
        for bucket in buckets:
            diagnostics.append(
                Diagnostic(
                    page_number=page.page_number,
                    bucket=bucket,
                    message=_DIAGNOSTIC_MESSAGES[bucket].format(n=page.page_number),
                    doc_entity=decision.entity,
                    confidence=conf,
                    runner_up_entity=str(runner_up) if runner_up is not None else None,
                    top_gap=top_gap,
                    source_kind=det.source_kind,
                    numeric_row_count=det.numeric_row_count,
                    deterministic_role=det.role,
                    ai_role=role,
                    brought_forward_probability=decision.brought_forward_probability,
                    grand_total_probability=decision.grand_total_probability,
                    continuation_probability=decision.continuation_probability,
                )
            )
        prev_role = role
        prev_gt_probability = decision.grand_total_probability
    return roles, entities, confidences, diagnostics


def _apply_ai_decisions(
    refined_pages: list[PageTriage],
    deterministic_pages: list[PageTriage],
    decisions: list[AiPageDecision],
) -> tuple[list[PageTriage], tuple[TBSegment, ...], tuple[Diagnostic, ...]]:
    """Fuse AI roles/classification into PageTriage objects and rebuild TB segments."""
    deterministic_by_number = {p.page_number: p for p in deterministic_pages}
    roles, entities, confidences, diagnostics = _derive_ai_roles(refined_pages, deterministic_by_number, decisions)
    new_pages: list[PageTriage] = []
    for page, decision, role, entity, confidence in zip(refined_pages, decisions, roles, entities, confidences, strict=True):
        new_pages.append(
            replace(
                page,
                role=role,
                doc_entity=entity,
                doc_entity_confidence=confidence,
                starts_with_brought_forward=(
                    decision.brought_forward_probability >= 0.5
                    if role in ("TB_START", "TB_CONTINUATION")
                    else page.starts_with_brought_forward
                ),
                has_grand_total=page.has_grand_total or decision.grand_total_probability >= 0.5,
            )
        )
    runs: list[list[PageTriage]] = []
    current: list[PageTriage] = []
    for page in new_pages:
        if page.role == "TB_START":
            if current:
                runs.append(current)
            current = [page]
        elif page.role == "TB_CONTINUATION":
            current.append(page)
        elif current:
            runs.append(current)
            current = []
    if current:
        runs.append(current)
    segments: list[TBSegment] = []
    for seg_idx, seg_pages in enumerate(runs):
        entity_hint = next((p.entity_hint for p in seg_pages if p.entity_hint), None)
        dated = next((p for p in seg_pages if p.has_tb_title and p.fy_end), None)
        fy_start = dated.fy_start if dated else next((p.fy_start for p in seg_pages if p.fy_start), None)
        fy_end = dated.fy_end if dated else next((p.fy_end for p in seg_pages if p.fy_end), None)
        confidences_in_seg = [p.doc_entity_confidence for p in seg_pages if p.doc_entity_confidence is not None]
        segments.append(
            TBSegment(
                segment_index=seg_idx,
                page_numbers=tuple(p.page_number for p in seg_pages),
                pages=tuple(seg_pages),
                entity_hint=entity_hint,
                fy_start=fy_start,
                fy_end=fy_end,
                has_grand_total=any(p.has_grand_total for p in seg_pages),
                starts_with_brought_forward=seg_pages[0].starts_with_brought_forward,
                route="digital_deterministic" if all(p.source_kind == "digital" for p in seg_pages) else "vision_stage_b",
                doc_entity="trial_balance",
                doc_entity_confidence=min(confidences_in_seg) if confidences_in_seg else None,
            )
        )
    return new_pages, tuple(segments), tuple(diagnostics)


def triage_pdf(
    path: str | Path,
    *,
    triage_dpi: int = DEFAULT_TRIAGE_DPI,
    max_workers: int | None = None,
    ai_decisions: AiDecisionsProvider | None = None,
) -> DocumentTriage:
    """Inspect a PDF for orientation, TB boundaries, and routing.

    Deterministic Stage A runs first (INR 0). When a live Decisions key is
    available and ``AI_PROVIDER`` is not ``mock``, one cached
    ``gemini-decision-2`` call per PDF refines page roles/entities; any
    failure falls back cleanly to the deterministic result. Pass
    ``ai_decisions`` to inject a provider (tests, offline runs)."""
    pdf_path = Path(path)
    if not pdf_path.is_file():
        raise FileNotFoundError(pdf_path)

    page_results: dict[int, PageTriage] = {}
    scanned_jobs: list[tuple[int, Image.Image, bool]] = []

    with pymupdf.open(pdf_path) as document:
        total_pages = len(document)
        if total_pages == 0:
            raise ValueError("PDF has no pages")

        for page_num, page in enumerate(document, start=1):
            spans, visible_chars, invisible_chars = _collect_digital_spans(page, with_chars=False)
            is_digital = _is_digital_page(page, visible_chars, invisible_chars)

            if is_digital:
                if _garbled_ratio(spans) > GARBLED_TEXT_RATIO_THRESHOLD:
                    pix = page.get_pixmap(dpi=triage_dpi)
                    mode = "RGBA" if pix.alpha else ("RGB" if pix.n >= 3 else "L")
                    img = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
                    scanned_jobs.append((page_num, img, True))
                    continue
                lines = _digital_lines_from_spans(spans)
                page_results[page_num] = _detect_page_signals(
                    lines,
                    page_number=page_num,
                    source_kind="digital",
                    rotation_deg=0,
                    osd_confidence=None,
                )
                continue

            # Check fast blank digital page before rendering.
            _, total_cov = _page_image_coverage(page)
            if visible_chars < 15 and total_cov < 0.01 and len(page.get_drawings()) <= 10:
                page_results[page_num] = PageTriage(
                    page_number=page_num,
                    source_kind="blank",
                    rotation_deg=0,
                    osd_confidence=None,
                    role="BLANK",
                    entity_hint=None,
                    fy_start=None,
                    fy_end=None,
                    has_tb_title=False,
                    has_tb_headers=False,
                    has_grand_total=False,
                    has_carried_forward=False,
                    starts_with_brought_forward=False,
                    numeric_row_count=0,
                    top_preview=(),
                )
                continue

            pix = page.get_pixmap(dpi=triage_dpi)
            mode = "RGBA" if pix.alpha else ("RGB" if pix.n >= 3 else "L")
            img = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
            scanned_jobs.append((page_num, img, False))

    if scanned_jobs:
        tesseract_bin = shutil.which("tesseract")
        if tesseract_bin is None:
            raise RuntimeError("scanned PDF triage requires the tesseract utility")
        workers = max_workers or min(4, max(1, os.cpu_count() or 2))
        with TemporaryDirectory() as tmp:
            temp_dir = Path(tmp)
            if workers <= 1 or len(scanned_jobs) == 1:
                for page_num, img, garbled in scanned_jobs:
                    page_results[page_num] = _triage_scanned_page_image(
                        page_num,
                        img,
                        temp_dir,
                        tesseract_bin,
                        garbled_digital_downgrade=garbled,
                    )
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [
                        pool.submit(
                            _triage_scanned_page_image,
                            page_num,
                            img,
                            temp_dir,
                            tesseract_bin,
                            garbled_digital_downgrade=garbled,
                        )
                        for page_num, img, garbled in scanned_jobs
                    ]
                    for fut in futures:
                        triage = fut.result()
                        page_results[triage.page_number] = triage

            ordered_pages = [page_results[n] for n in range(1, total_pages + 1)]
            _reread_scan_gaps(pdf_path, ordered_pages, triage_dpi, temp_dir, tesseract_bin)
    else:
        ordered_pages = [page_results[n] for n in range(1, total_pages + 1)]
    refined_pages, segments = _segment_pages(ordered_pages)
    diagnostics: tuple[Diagnostic, ...] = ()
    doc_entity: str | None = None
    try:
        provider = ai_decisions if ai_decisions is not None else _classify_pages_with_ai
        ai_page_decisions = provider(pdf_path, total_pages)
    except Exception:
        ai_page_decisions = None
    if ai_page_decisions is not None and len(ai_page_decisions) == total_pages:
        try:
            refined_pages, segments, diagnostics = _apply_ai_decisions(
                list(refined_pages), ordered_pages, ai_page_decisions
            )
        except Exception:
            diagnostics = ()
    multi_tb_kind, primary_index = _classify_multi_tb_and_primary(segments)
    if segments and primary_index is not None:
        doc_entity = segments[primary_index].doc_entity
    elif refined_pages:
        classified = [p.doc_entity for p in refined_pages if p.doc_entity]
        doc_entity = Counter(classified).most_common(1)[0][0] if classified else None

    return DocumentTriage(
        source_path=str(pdf_path),
        total_pages=total_pages,
        pages=tuple(refined_pages),
        segments=segments,
        primary_index=primary_index,
        multi_tb_kind=multi_tb_kind,
        diagnostics=diagnostics,
        doc_entity=doc_entity,
    )


def _row_has_amount(row: GeoRow) -> bool:
    return any(_looks_like_amount_text(c.text) for c in row.cells)


def _is_boundary_furniture(row: GeoRow) -> bool:
    text = _collapse_spaced_letters(row.text).strip()
    if not text:
        return True
    if _PAGE_NUM_RE.fullmatch(text) or _UNIT_LINE_RE.fullmatch(text):
        return True
    if _looks_like_compact_header_row(row) or _is_banner_or_footer_row(row):
        return True
    if _BROUGHT_FORWARD_RE.search(text) or _CARRIED_FORWARD_RE.search(text):
        return True
    if _TB_TITLE_RE.search(text):
        return True
    return False


def _is_label_only_particulars_row(row: GeoRow, first_numeric_x: float) -> bool:
    if not row.cells or _row_has_amount(row) or _is_boundary_furniture(row):
        return False
    if any(c.x0 >= first_numeric_x - 2.0 for c in row.cells):
        return False
    return any(any(ch.isalpha() for ch in c.text) for c in row.cells)


def _combine_cross_page_rows(base_row: GeoRow, label_row: GeoRow, *, prepend: bool) -> GeoRow:
    """Append or prepend label_row's particulars text into base_row."""
    base_first = base_row.cells[0]
    label_text = " ".join(c.text for c in label_row.cells).strip()
    left, right = (label_text, base_first.text) if prepend else (base_first.text, label_text)
    left_word = left.rstrip().split()[-1].casefold() if left.rstrip().split() else ""
    join_without_space = (
        not left
        or not right
        or left[-1].isspace()
        or right[0].isspace()
        or left.endswith(("-", "/", "'", "’"))
        or (right[0].islower() and left_word not in {"in", "of", "and", "or", "to", "for", "by", "the", "a"})
    )
    separator = "" if join_without_space else " "
    merged_text = f"{left}{separator}{right}".strip()
    merged_first = GeoCell(
        text=merged_text,
        x0=base_first.x0,
        y0=base_first.y0,
        x1=max(base_first.x1, label_row.cells[-1].x1),
        y1=base_first.y1,
        conf=min(base_first.conf, *(c.conf for c in label_row.cells)),
        is_bold=base_first.is_bold,
        is_italic=base_first.is_italic,
        font_role=base_first.font_role,
        column_band=base_first.column_band,
        # The source token coordinates come from different pages and overlap at the
        # page origin. Keep the already-joined label as one cell so Stage 3 does not
        # remove the boundary space while reassembling token geometry.
        tokens=(),
        raw_value=base_first.raw_value,
    )
    new_cells = (merged_first, *base_row.cells[1:])
    return GeoRow(
        page_number=base_row.page_number,
        row_index=base_row.row_index,
        bbox=base_row.bbox,
        cells=new_cells,
        indent_x=base_row.indent_x,
        font_role=base_row.font_role,
        is_bold=base_row.is_bold,
        is_italic=base_row.is_italic,
    )


def _page_median_height(page: PageGeometry) -> float:
    heights = [tok.height for tok in page.tokens if tok.height > 0]
    if heights:
        return max(1.0, statistics.median(heights))
    row_heights = [max(1.0, row.bbox[3] - row.bbox[1]) for row in page.rows]
    return max(1.0, statistics.median(row_heights)) if row_heights else 10.0


def _first_numeric_x(page: PageGeometry) -> float:
    num_bands = [b.x_min for b in page.column_bands if b.is_numeric]
    if num_bands:
        return min(num_bands)
    num_cells = [c.x0 for row in page.rows for c in row.cells if _looks_like_amount_text(c.text)]
    return min(num_cells) if num_cells else page.width


def stitch_cross_page_wrapped_labels(geometry: DocumentGeometry) -> DocumentGeometry:
    """Stitch orphaned wrapped ledger labels split across consecutive digital PDF page breaks."""
    if len(geometry.pages) < 2:
        return geometry

    mutable_rows: list[list[GeoRow]] = [list(page.rows) for page in geometry.pages]

    for idx in range(len(geometry.pages) - 1):
        prev_page = geometry.pages[idx]
        next_page = geometry.pages[idx + 1]
        if prev_page.source_kind != "digital" or next_page.source_kind != "digital":
            continue
        prev_rows = mutable_rows[idx]
        next_rows = mutable_rows[idx + 1]
        if not prev_rows or not next_rows:
            continue

        med_h = max(_page_median_height(prev_page), _page_median_height(next_page))
        indent_tol = 0.45 * med_h
        prev_first_num_x = _first_numeric_x(prev_page)
        next_first_num_x = _first_numeric_x(next_page)

        last_prev_idx = next(
            (i for i in range(len(prev_rows) - 1, -1, -1) if not _is_boundary_furniture(prev_rows[i])),
            None,
        )
        first_next_idx = next(
            (i for i in range(len(next_rows)) if not _is_boundary_furniture(next_rows[i])),
            None,
        )
        if last_prev_idx is None or first_next_idx is None:
            continue

        last_prev = prev_rows[last_prev_idx]
        first_next = next_rows[first_next_idx]

        if last_prev.font_role != first_next.font_role:
            continue
        if abs(last_prev.indent_x - first_next.indent_x) > indent_tol:
            continue

        # Case 1: Trailing orphan fragment on next page (e.g., "Birth" + amounts -> "& Death").
        if _row_has_amount(last_prev) and _is_label_only_particulars_row(first_next, next_first_num_x):
            following = next(
                (next_rows[j] for j in range(first_next_idx + 1, len(next_rows)) if not _is_boundary_furniture(next_rows[j])),
                None,
            )
            following_is_deeper_child = (
                following is not None and following.indent_x > first_next.indent_x + indent_tol
            )
            frag_text = first_next.text.strip()
            starts_like_continuation = bool(frag_text) and (
                frag_text[0].islower() or frag_text.startswith(("&", "/", "(", "-", ","))
            )
            is_known_group = " ".join(frag_text.casefold().split()) in _TALLY_GROUPS
            if not following_is_deeper_child and (starts_like_continuation or not is_known_group):
                prev_rows[last_prev_idx] = _combine_cross_page_rows(last_prev, first_next, prepend=False)
                del next_rows[first_next_idx]
                continue

        # Case 2: Leading orphan label at bottom of prev page whose amounts land at top of next page.
        if _is_label_only_particulars_row(last_prev, prev_first_num_x) and _row_has_amount(first_next):
            prev_text = last_prev.text.strip()
            is_known_group = " ".join(prev_text.casefold().split()) in _TALLY_GROUPS
            if not is_known_group:
                next_rows[first_next_idx] = _combine_cross_page_rows(first_next, last_prev, prepend=True)
                del prev_rows[last_prev_idx]

    updated_pages: list[PageGeometry] = []
    for page, rows in zip(geometry.pages, mutable_rows, strict=True):
        reindexed = tuple(
            GeoRow(
                page_number=row.page_number,
                row_index=new_idx,
                bbox=row.bbox,
                cells=row.cells,
                indent_x=row.indent_x,
                font_role=row.font_role,
                is_bold=row.is_bold,
                is_italic=row.is_italic,
            )
            for new_idx, row in enumerate(rows)
        )
        updated_pages.append(
            PageGeometry(
                page_number=page.page_number,
                width=page.width,
                height=page.height,
                source_kind=page.source_kind,
                dpi=page.dpi,
                tokens=page.tokens,
                rows=reindexed,
                column_bands=page.column_bands,
                sheet_name=page.sheet_name,
                stamp_pixels_removed=page.stamp_pixels_removed,
            )
        )

    return DocumentGeometry(
        pages=tuple(updated_pages),
        source_path=geometry.source_path,
        file_format=geometry.file_format,
    )
