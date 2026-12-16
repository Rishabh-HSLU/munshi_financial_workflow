"""Stage B pluggable Vision and document extractors routed through ``src.ai``.

Design invariants:
- Single AI gateway boundary: chat completions and document OCR stay in ``src.ai``
  (zero direct provider SDK imports, compliant with ``checks/lint_ai_boundary.py``).
- Upright rendering: every page is rotated using Stage A's ``PageTriage.rotation_deg``
  via ``rotate_image_clockwise`` before being sent to any Vision model.
- Page-by-page extraction: never sends a multi-page dump in one completion, avoiding
  output-token truncation on 15–30 page Trial Balances.
- Automatic truncation recovery: if a single dense page hits ``finish_reason == "length"``
  or returns truncated JSON, the page image is split horizontally into top/bottom halves
  with slight overlap and extracted separately without duplicating the seam row.
- Rate-limit resilience: exponential backoff with jitter + ``Retry-After`` honoring on
  transient 429/502/503/504/timeout responses.
- Swappable extractors via a single name/flag: ``auto``, ``gemini-3.8-flash``,
  ``gemini-3.5-flash-lite``, ``gemini-3-flash-preview``, ``gemini-3.1-flash-lite``,
  ``cohere-vision`` (``command-a-vision-07-2025``), or any explicit model ID.
"""

from __future__ import annotations

import base64
from collections import Counter
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
import io
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterator, Protocol

from PIL import Image

from src.ai import (
    AIGatewayError, AIResponse, DATALAB_MONEY_FIELDS, DatalabEmptyError, TableOCRError, call_ai, decode_json_response,
    extract_datalab_pdf, parse_pdf_tables,
)
from src.engine.suspense_validator import OpeningDifferenceError
from src.ingest.stage_a_triage import (
    DocumentTriage, PageTriage, TBSegment, rotate_image_clockwise, _AS_ON_DATE_RE, _DATE_RANGE_RE, _extract_fy_range,
)
from src.ingest.stage_b_solver import (
    ExtractedRow, ExtractedTable, IdentityMismatch, apply_row_corrections,
    _has_any_closing, _has_comparative, parse_decimal_cell, solve_extracted_table, StageBSolverError,
    TruncatedTrialBalanceError,
)

DEFAULT_RENDER_DPI = 180
HIGH_RES_REPAIR_DPI = 240
DEFAULT_MAX_SIDE_PX = 2200
DEFAULT_MAX_OUTPUT_TOKENS = 8192
DEFAULT_MAX_RETRIES = 4
DEFAULT_BASE_BACKOFF_S = 2.0

_GEMINI_OPENAI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai"
_COHERE_OPENAI_BASE_URL = "https://api.cohere.ai/compatibility/v1"

EXTRACTOR_PRESETS: dict[str, tuple[str | None, str | None]] = {
    # name -> (model_override, provider_family)
    "auto": (None, None),
    "gemini-3.8-flash": ("gemini-3.8-flash", "gemini"),
    "gemini-3.5-flash-lite": ("gemini-3.5-flash-lite", "gemini"),
    "gemini-3-flash-preview": ("gemini-3-flash-preview", "gemini"),
    "gemini-3.1-flash-lite": ("gemini-3.1-flash-lite", "gemini"),
    "cohere-vision": ("command-a-vision-07-2025", "cohere"),
    "command-a-vision-07-2025": ("command-a-vision-07-2025", "cohere"),
}

LLAMAPARSE_TIERS: dict[str, str] = {
    "llamaparse": "agentic",
    "llamaparse-agentic": "agentic",
    "llamaparse-agentic-plus": "agentic_plus",
    "llamaparse-cost-effective": "cost_effective",
}

DATALAB_TIERS = {"datalab-fast": "fast", "datalab-balanced": "balanced"}


def is_llamaparse_extractor(name: str | None) -> bool:
    return (name or "").strip().lower() in LLAMAPARSE_TIERS


def is_datalab_extractor(name: str | None) -> bool:
    normalized = (name or "").strip().lower()
    return normalized == "datalab-auto" or normalized in DATALAB_TIERS


_RETRYABLE_STATUS_RE = re.compile(r"\bHTTP\s+(429|500|502|503|504)\b", re.I)
_RETRY_AFTER_RE = re.compile(r"Retry-After\s*=\s*(\d+(?:\.\d+)?)", re.I)
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_BF_ROW_RE = re.compile(r"(?<![A-Za-z\.])\b(?:brought\s+forward|brought\s+over|b\s*/\s*f|b\s*/\s*o)\b", re.I)

_VALID_ROW_KINDS = {"ledger", "group", "bf", "cf", "grand_total", "total", "header", "other"}

_SYSTEM_PROMPT = """You are a forensic Indian Chartered Accountant Trial Balance transcriber.
Your ONLY job is to transcribe the visible Trial Balance table on this single upright page into strict JSON.

HARD RULES (NEVER VIOLATE):
1. Do NOT perform arithmetic, invent missing numbers, or force totals to balance.
2. Copy EVERY visible ledger row, group/subtotal row, Brought Forward row, Carried Forward row, and Grand Total row in exact top-to-bottom reading order.
3. Preserve account names verbatim, including rows like "Difference in Opening Balances", "Opening Difference", or "Suspense" — NEVER omit or rename them.
4. Preserve bold/parent group rows AND bold leaf rows accurately: set "is_bold": true when the row is visually bold, and set "indent_level" (0 for top-level/leftmost, 1 for first indent, 2 for deeper) from visual indentation.
5. Copy numeric cells as raw strings exactly as printed (keep commas, decimals, parentheses, minus signs, and Dr/Cr suffixes). Use null for empty cells.
6. Column mapping:
   - "opening": single signed/tagged Opening Balance column (e.g. "12,500.00 Dr") if there is only one Opening column; otherwise use "opening_dr" and "opening_cr".
   - "tx_dr" / "tx_cr": Period / Transactions Debit and Credit columns (if present).
   - "closing_dr" / "closing_cr": Primary Closing Balance Debit and Credit columns (for 2-column TBs, put Debit in "closing_dr" and Credit in "closing_cr").
   - "closing_signed": single Closing Balance column when Closing is not split into separate Dr/Cr columns.
   - "comparative_dr" / "comparative_cr": Previous Year / Comparative Debit and Credit columns (if present).
7. Row classification ("row_kind"):
   - "ledger": regular account row
   - "group": group/category header or subtotal row
   - "bf": "Brought Forward" / "B/F" / "Opening Total B/F" row
   - "cf": "Carried Forward" / "C/F" / "Carried Over" row
   - "grand_total": final closing "Grand Total" / "Total" row of the Trial Balance
   - "header": repeated column header row
   - "other": non-table note or footer
8. Return ONLY a single valid JSON object with NO markdown fences and NO prose outside JSON."""

_USER_PROMPT_TEMPLATE = """Transcribe page {page_number}{band_note} of this Trial Balance into this exact JSON schema:
{{
  "entity_name": string or null,
  "fy_start": "YYYY-MM-DD" or null,
  "fy_end": "YYYY-MM-DD" or null,
  "starts_with_brought_forward": boolean,
  "printed_grand_total": [closing_debit_string, closing_credit_string] or null (ONLY if separate Closing Dr/Cr Grand Totals are printed; null if only Transactions totals are printed),
  "rows": [
    {{
      "account_name": string,
      "indent_level": integer or null,
      "is_bold": boolean,
      "row_kind": "ledger" | "group" | "bf" | "cf" | "grand_total" | "header" | "other",
      "opening": string or null,
      "opening_dr": string or null,
      "opening_cr": string or null,
      "tx_dr": string or null,
      "tx_cr": string or null,
      "closing_dr": string or null,
      "closing_cr": string or null,
      "closing_signed": string or null,
      "comparative_dr": string or null,
      "comparative_cr": string or null
    }}
  ]
}}"""


class VisionExtractionError(RuntimeError):
    """Raised when Stage B Vision extraction cannot produce valid structured rows."""


@dataclass(frozen=True)
class PageExtractionResult:
    """Structured transcription result for a single PDF page."""

    page_number: int
    rows: tuple[ExtractedRow, ...]
    entity_name: str | None = None
    fy_start: date | None = None
    fy_end: date | None = None
    printed_grand_total: tuple[str, str] | None = None
    starts_with_brought_forward: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    model_name: str = ""
    latency_s: float = 0.0
    split_retries: int = 0
    cell_rereads: tuple[tuple[str, str, str, str], ...] = ()


@dataclass(frozen=True)
class SegmentExtractionResult:
    """Complete Stage B Vision extraction for one Stage A Trial Balance segment."""

    table: ExtractedTable
    pages: tuple[PageExtractionResult, ...]
    extractor_name: str
    model_name: str
    total_input_tokens: int
    total_output_tokens: int
    total_latency_s: float
    truncation_retries: int = 0
    escalation_reason: str | None = None
    escalation_failed: bool = False


class VisionExtractor(Protocol):
    """Pluggable interface for page-level Vision Trial Balance extractors."""

    name: str

    def extract_page(
        self,
        image: Image.Image,
        *,
        page_number: int,
        source_doc_id: str,
        user_id: str = "system",
    ) -> PageExtractionResult: ...


def _parse_iso_date(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not _ISO_DATE_RE.match(cleaned):
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def _opt_str(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    text = str(raw).strip()
    return text if text else None


def _opt_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 0 else None
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _encode_png_data_url(image: Image.Image, *, max_side_px: int = DEFAULT_MAX_SIDE_PX) -> str:
    img = image
    if max_side_px > 0 and max(img.size) > max_side_px:
        scale = max_side_px / float(max(img.size))
        new_size = (max(1, int(round(img.width * scale))), max(1, int(round(img.height * scale))))
        img = img.resize(new_size, Image.Resampling.LANCZOS)
    if img.mode not in ("RGB", "L"):
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/png;base64,{b64}"


def render_upright_page_image(
    pdf_source: str | Path | bytes,
    page_number: int,
    *,
    rotation_deg: int = 0,
    dpi: int = DEFAULT_RENDER_DPI,
) -> Image.Image:
    """Render a 1-indexed PDF page via PyMuPDF and rotate it upright per Stage A."""
    import pymupdf  # Lazy import so offline unit tests can run without PyMuPDF if mocked.

    if isinstance(pdf_source, (bytes, bytearray)):
        doc = pymupdf.open(stream=bytes(pdf_source), filetype="pdf")
    else:
        doc = pymupdf.open(str(pdf_source))
    try:
        if page_number < 1 or page_number > len(doc):
            raise VisionExtractionError(f"Page {page_number} out of range (1..{len(doc)})")
        page = doc[page_number - 1]
        zoom = dpi / 72.0
        pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    finally:
        doc.close()
    return rotate_image_clockwise(img, rotation_deg)


def parse_page_extraction_payload(raw_text: str, *, page_number: int) -> PageExtractionResult:
    """Parse strict JSON returned by a Vision model into a ``PageExtractionResult``."""
    payload = decode_json_response(raw_text)
    if not isinstance(payload, dict):
        raise VisionExtractionError(f"Page {page_number}: expected JSON object, got {type(payload).__name__}")
    raw_rows = payload.get("rows")
    if not isinstance(raw_rows, list):
        raise VisionExtractionError(f"Page {page_number}: missing or non-list 'rows' field")

    parsed_rows: list[ExtractedRow] = []
    for item in raw_rows:
        if not isinstance(item, dict):
            continue
        name = _opt_str(item.get("account_name"))
        if not name:
            continue
        raw_kind = (_opt_str(item.get("row_kind")) or "ledger").casefold()
        row_kind = raw_kind if raw_kind in _VALID_ROW_KINDS else "ledger"
        parsed_rows.append(
            ExtractedRow(
                account_name=name,
                page_number=page_number,
                indent_level=_opt_int(item.get("indent_level")),
                is_bold=bool(item.get("is_bold", False)),
                row_kind=row_kind,  # type: ignore[arg-type]
                opening=_opt_str(item.get("opening")),
                opening_dr=_opt_str(item.get("opening_dr")),
                opening_cr=_opt_str(item.get("opening_cr")),
                tx_dr=_opt_str(item.get("tx_dr")),
                tx_cr=_opt_str(item.get("tx_cr")),
                closing_dr=_opt_str(item.get("closing_dr")),
                closing_cr=_opt_str(item.get("closing_cr")),
                closing_signed=_opt_str(item.get("closing_signed")),
                comparative_dr=_opt_str(item.get("comparative_dr")),
                comparative_cr=_opt_str(item.get("comparative_cr")),
            )
        )

    printed_gt: tuple[str, str] | None = None
    raw_gt = payload.get("printed_grand_total")
    if isinstance(raw_gt, list) and len(raw_gt) == 2:
        gt0, gt1 = _opt_str(raw_gt[0]), _opt_str(raw_gt[1])
        if gt0 and gt1:
            printed_gt = (gt0, gt1)

    return PageExtractionResult(
        page_number=page_number,
        rows=tuple(parsed_rows),
        entity_name=_opt_str(payload.get("entity_name")),
        fy_start=_parse_iso_date(payload.get("fy_start")),
        fy_end=_parse_iso_date(payload.get("fy_end")),
        printed_grand_total=printed_gt,
        starts_with_brought_forward=bool(payload.get("starts_with_brought_forward", False)),
    )


def _row_dedup_key(row: ExtractedRow) -> tuple[Any, ...]:
    norm_name = " ".join(row.account_name.casefold().split())
    return (
        norm_name,
        row.row_kind,
        row.closing_dr or "",
        row.closing_cr or "",
        row.closing_signed or "",
        row.tx_dr or "",
        row.tx_cr or "",
        row.opening or "",
    )


def _merge_split_half_rows(top_rows: tuple[ExtractedRow, ...], bottom_rows: tuple[ExtractedRow, ...]) -> tuple[ExtractedRow, ...]:
    """Merge top-half and bottom-half extractions, dropping duplicated seam rows."""
    if not top_rows or not bottom_rows:
        return top_rows + bottom_rows
    # Check up to 5 trailing rows of top_rows against leading rows of bottom_rows.
    max_overlap = min(5, len(top_rows), len(bottom_rows))
    top_keys = [_row_dedup_key(r) for r in top_rows]
    bot_keys = [_row_dedup_key(r) for r in bottom_rows]
    for k in range(max_overlap, 0, -1):
        if top_keys[-k:] == bot_keys[:k]:
            return top_rows + bottom_rows[k:]
    # Single-row seam fallback if only the first row of bottom repeats one of the last 2 of top.
    if bot_keys[0] in top_keys[-2:]:
        return top_rows + bottom_rows[1:]
    return top_rows + bottom_rows


@contextmanager
def _scoped_extractor_env(extractor_name: str) -> Iterator[None]:
    """Temporarily configure AI_MODEL_F3 (and provider URL/key if needed) for a preset."""
    normalized = extractor_name.strip().lower()
    if normalized == "auto" or not normalized:
        yield
        return

    model_override, family = EXTRACTOR_PRESETS.get(normalized, (extractor_name.strip(), None))
    if family is None and model_override:
        low = model_override.lower()
        if low.startswith("gemini"):
            family = "gemini"
        elif low.startswith("command-"):
            family = "cohere"

    saved: dict[str, str | None] = {}

    def _set_env(key: str, value: str) -> None:
        if key not in saved:
            saved[key] = os.environ.get(key)
        os.environ[key] = value

    try:
        if model_override:
            _set_env("AI_MODEL_F3", model_override)

        current_url = (os.getenv("AI_BASE_URL_F3") or os.getenv("AI_BASE_URL") or "").strip().lower()
        if family == "gemini" and "generativelanguage.googleapis.com" not in current_url:
            gemini_key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
            if gemini_key:
                _set_env("AI_BASE_URL_F3", _GEMINI_OPENAI_BASE_URL)
                _set_env("AI_API_KEY_F3", gemini_key)
        elif family == "cohere" and "cohere" not in current_url:
            cohere_key = (os.getenv("COHERE_API_KEY") or "").strip()
            cohere_url = _COHERE_OPENAI_BASE_URL
            if not cohere_key:
                for url_var, key_var in (("AI_BASE_URL_F6", "AI_API_KEY_F6"), ("AI_BASE_URL", "AI_API_KEY")):
                    cand_url = (os.getenv(url_var) or "").strip()
                    cand_key = (os.getenv(key_var) or "").strip()
                    if "cohere" in cand_url.lower() and cand_key:
                        cohere_url = cand_url
                        cohere_key = cand_key
                        break
            if cohere_key:
                _set_env("AI_BASE_URL_F3", cohere_url)
                _set_env("AI_API_KEY_F3", cohere_key)
        yield
    finally:
        for key, prev in saved.items():
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev


def _is_retryable_gateway_error(exc: BaseException) -> bool:
    msg = str(exc)
    low = msg.lower()
    if "exceeded your current quota" in low or "billing details" in low:
        return False
    if _RETRYABLE_STATUS_RE.search(msg):
        return True
    return "timed out" in low or "timeout" in low or "temporarily unavailable" in low


def _cohere_structurer_model(model_name: str) -> str | None:
    """Choose a separately credentialed Cohere structurer for Gemini quota failures."""
    if not model_name.strip().lower().startswith("gemini"):
        return None
    has_cohere_key = bool(os.getenv("COHERE_API_KEY", "").strip())
    has_cohere_compat_key = any(
        "cohere" in (os.getenv(url_name, "").strip().lower())
        and bool(os.getenv(key_name, "").strip())
        for url_name, key_name in (
            ("AI_BASE_URL_F6", "AI_API_KEY_F6"),
            ("AI_BASE_URL", "AI_API_KEY"),
        )
    )
    if not (has_cohere_key or has_cohere_compat_key):
        return None
    fallback = os.getenv("STAGE_B_STRUCTURER_FALLBACK_MODEL", "command-a-03-2025").strip()
    return fallback if fallback and fallback.casefold() != model_name.strip().casefold() else None


def _compute_backoff_delay(exc: BaseException, attempt: int, base_backoff_s: float) -> float:
    m = _RETRY_AFTER_RE.search(str(exc))
    if m:
        try:
            retry_after = float(m.group(1))
            if 0 < retry_after <= 60.0:
                return retry_after
        except ValueError:
            pass
    return min(30.0, base_backoff_s * (2 ** attempt))


class GatewayVisionExtractor:
    """Vision extractor backed by ``src.ai.call_ai`` with backoff and split-page fallback."""

    def __init__(
        self,
        name: str = "auto",
        *,
        max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_backoff_s: float = DEFAULT_BASE_BACKOFF_S,
        max_side_px: int = DEFAULT_MAX_SIDE_PX,
        call_ai_fn: Callable[..., AIResponse] = call_ai,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.name = name
        self.max_output_tokens = max_output_tokens
        self.max_retries = max_retries
        self.base_backoff_s = base_backoff_s
        self.max_side_px = max_side_px
        self._call_ai = call_ai_fn
        self._sleep = sleep_fn

    def _call_once_with_backoff(
        self,
        image: Image.Image,
        *,
        page_number: int,
        band_note: str,
        source_doc_id: str,
        user_id: str,
    ) -> tuple[AIResponse, float]:
        data_url = _encode_png_data_url(image, max_side_px=self.max_side_px)
        messages = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _USER_PROMPT_TEMPLATE.format(page_number=page_number, band_note=band_note)},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            },
        ]
        last_exc: Exception | None = None
        started = time.monotonic()
        with _scoped_extractor_env(self.name):
            for attempt in range(self.max_retries + 1):
                try:
                    resp = self._call_ai(
                        messages,
                        user_id=user_id,
                        source_doc_id=source_doc_id,
                        feature="F3",
                        max_output_tokens=self.max_output_tokens,
                        response_format={"type": "json_object"},
                    )
                    return resp, time.monotonic() - started
                except AIGatewayError as exc:
                    last_exc = exc
                    if attempt < self.max_retries and _is_retryable_gateway_error(exc):
                        delay = _compute_backoff_delay(exc, attempt, self.base_backoff_s)
                        self._sleep(delay)
                        continue
                    raise VisionExtractionError(f"Page {page_number} Vision call failed: {exc}") from exc
        raise VisionExtractionError(f"Page {page_number} Vision call failed: {last_exc}")

    def extract_page(
        self,
        image: Image.Image,
        *,
        page_number: int,
        source_doc_id: str,
        user_id: str = "system",
    ) -> PageExtractionResult:
        resp, elapsed = self._call_once_with_backoff(
            image,
            page_number=page_number,
            band_note="",
            source_doc_id=source_doc_id,
            user_id=user_id,
        )
        truncated = (resp.finish_reason or "").strip().lower() == "length"
        if not truncated:
            try:
                parsed = parse_page_extraction_payload(resp.content, page_number=page_number)
                return PageExtractionResult(
                    page_number=parsed.page_number,
                    rows=parsed.rows,
                    entity_name=parsed.entity_name,
                    fy_start=parsed.fy_start,
                    fy_end=parsed.fy_end,
                    printed_grand_total=parsed.printed_grand_total,
                    starts_with_brought_forward=parsed.starts_with_brought_forward,
                    input_tokens=resp.input_tokens,
                    output_tokens=resp.output_tokens,
                    model_name=resp.model_name,
                    latency_s=elapsed,
                    split_retries=0,
                )
            except (ValueError, VisionExtractionError):
                truncated = True

        # Truncation recovery: split dense page into top & bottom halves with 6% overlap.
        w, h = image.size
        if h < 120:
            raise VisionExtractionError(f"Page {page_number}: Vision returned invalid/truncated JSON on tiny image")
        mid = h // 2
        overlap = max(24, int(h * 0.06))
        top_img = image.crop((0, 0, w, min(h, mid + overlap)))
        bot_img = image.crop((0, max(0, mid - overlap), w, h))

        top_resp, top_elapsed = self._call_once_with_backoff(
            top_img,
            page_number=page_number,
            band_note=" (TOP HALF ONLY)",
            source_doc_id=source_doc_id,
            user_id=user_id,
        )
        bot_resp, bot_elapsed = self._call_once_with_backoff(
            bot_img,
            page_number=page_number,
            band_note=" (BOTTOM HALF ONLY)",
            source_doc_id=source_doc_id,
            user_id=user_id,
        )
        try:
            top_parsed = parse_page_extraction_payload(top_resp.content, page_number=page_number)
            bot_parsed = parse_page_extraction_payload(bot_resp.content, page_number=page_number)
        except (ValueError, VisionExtractionError) as exc:
            raise VisionExtractionError(f"Page {page_number}: split-page Vision recovery failed: {exc}") from exc

        merged_rows = _merge_split_half_rows(top_parsed.rows, bot_parsed.rows)
        return PageExtractionResult(
            page_number=page_number,
            rows=merged_rows,
            entity_name=top_parsed.entity_name or bot_parsed.entity_name,
            fy_start=top_parsed.fy_start or bot_parsed.fy_start,
            fy_end=top_parsed.fy_end or bot_parsed.fy_end,
            printed_grand_total=bot_parsed.printed_grand_total or top_parsed.printed_grand_total,
            starts_with_brought_forward=top_parsed.starts_with_brought_forward,
            input_tokens=resp.input_tokens + top_resp.input_tokens + bot_resp.input_tokens,
            output_tokens=resp.output_tokens + top_resp.output_tokens + bot_resp.output_tokens,
            model_name=top_resp.model_name or resp.model_name,
            latency_s=elapsed + top_elapsed + bot_elapsed,
            split_retries=1,
        )


def get_vision_extractor(name: str = "auto", **kwargs: Any) -> GatewayVisionExtractor:
    """Resolve a swappable Vision extractor by preset name or model identifier."""
    return GatewayVisionExtractor(name=name, **kwargs)


def extract_segment_with_vision(
    pdf_source: str | Path | bytes,
    triage: DocumentTriage,
    *,
    segment_index: int | None = None,
    extractor: VisionExtractor | None = None,
    extractor_name: str = "auto",
    source_doc_id: str = "",
    user_id: str = "system",
    dpi: int = DEFAULT_RENDER_DPI,
    only_segment: bool = False,
    render_fn: Callable[..., Image.Image] = render_upright_page_image,
) -> SegmentExtractionResult:
    """Extract all pages of a Stage A Trial Balance segment into an ``ExtractedTable``."""
    if not triage.segments:
        raise VisionExtractionError("DocumentTriage contains zero Trial Balance segments")
    idx = (0 if triage.primary_index is None else triage.primary_index) if segment_index is None else segment_index
    if idx < 0 or idx >= len(triage.segments):
        raise VisionExtractionError(f"segment_index {idx} out of range (0..{len(triage.segments) - 1})")
    segment: TBSegment = triage.segments[idx]
    page_by_num: dict[int, PageTriage] = {p.page_number: p for p in triage.pages}

    if extractor is None and is_llamaparse_extractor(extractor_name):
        return _extract_segment_with_llamaparse(
            pdf_source,
            segment,
            only_segment=only_segment,
            extractor_name=extractor_name,
            source_doc_id=source_doc_id,
            user_id=user_id,
        )

    if extractor is None and is_datalab_extractor(extractor_name):
        return _extract_segment_with_datalab(
            pdf_source, segment, extractor_name=extractor_name.strip().lower(),
            only_segment=only_segment or len(segment.page_numbers) != triage.total_pages,
            source_doc_id=source_doc_id, user_id=user_id,
        )

    active_extractor = extractor or get_vision_extractor(extractor_name)
    doc_id = source_doc_id or (Path(pdf_source).stem if isinstance(pdf_source, (str, Path)) else "upload")

    page_results: list[PageExtractionResult] = []
    all_rows: list[ExtractedRow] = []
    entity_name: str | None = segment.entity_hint
    fy_start: date | None = segment.fy_start
    fy_end: date | None = segment.fy_end
    printed_gt: tuple[str, str] | None = None
    starts_with_bf: bool = segment.starts_with_brought_forward
    total_in = 0
    total_out = 0
    total_lat = 0.0
    trunc_retries = 0
    model_name = ""

    for pos, page_num in enumerate(segment.page_numbers):
        pt = page_by_num.get(page_num)
        rot = pt.rotation_deg if pt is not None else 0
        img = render_fn(pdf_source, page_num, rotation_deg=rot, dpi=dpi)
        res = active_extractor.extract_page(
            img,
            page_number=page_num,
            source_doc_id=doc_id,
            user_id=user_id,
        )
        page_results.append(res)
        all_rows.extend(res.rows)
        total_in += res.input_tokens
        total_out += res.output_tokens
        total_lat += res.latency_s
        trunc_retries += res.split_retries
        if res.model_name:
            model_name = res.model_name
        if pos == 0:
            if res.entity_name:
                entity_name = res.entity_name
            if res.starts_with_brought_forward:
                first_data = next((r for r in res.rows if r.row_kind not in ("header", "other")), None)
                if first_data is not None and (
                    first_data.row_kind == "bf" or bool(_BF_ROW_RE.search(first_data.account_name))
                ):
                    starts_with_bf = True
        if fy_start is None and res.fy_start is not None:
            fy_start = res.fy_start
        if fy_end is None and res.fy_end is not None:
            fy_end = res.fy_end
        if res.printed_grand_total is not None:
            printed_gt = res.printed_grand_total

    table = ExtractedTable(
        rows=tuple(all_rows),
        entity_name=entity_name,
        fy_start=fy_start,
        fy_end=fy_end,
        printed_grand_total=printed_gt,
        starts_with_brought_forward=starts_with_bf,
    )
    return SegmentExtractionResult(
        table=table,
        pages=tuple(page_results),
        extractor_name=active_extractor.name,
        model_name=model_name or active_extractor.name,
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_latency_s=total_lat,
        truncation_retries=trunc_retries,
    )


_REREAD_PROMPT_TEMPLATE = """Re-read ONLY the following specific rows on page {page_number} carefully at high resolution.
A deterministic accounting check flagged a digit-reading discrepancy on these rows.
Transcribe EVERY digit, comma, decimal point, and Dr/Cr suffix VERBATIM from the image.
Do NOT invent numbers or force them to balance — copy ONLY what is printed on the page.

Flagged account names to re-read:
{account_list}

Return ONLY valid JSON with this exact schema:
{{
  "rows": [
    {{
      "account_name": string,
      "indent_level": integer or null,
      "is_bold": boolean,
      "row_kind": "ledger" | "group" | "bf" | "cf" | "grand_total" | "header" | "other",
      "opening": string or null,
      "opening_dr": string or null,
      "opening_cr": string or null,
      "tx_dr": string or null,
      "tx_cr": string or null,
      "closing_dr": string or null,
      "closing_cr": string or null,
      "closing_signed": string or null,
      "comparative_dr": string or null,
      "comparative_cr": string or null
    }}
  ]
}}"""


def reread_flagged_rows_on_page(
    extractor: GatewayVisionExtractor,
    image: Image.Image,
    *,
    page_number: int,
    flagged_account_names: list[str],
    source_doc_id: str,
    user_id: str = "system",
) -> PageExtractionResult:
    """Ask Vision to re-transcribe ONLY specific flagged rows from a high-DPI upright page."""
    if not flagged_account_names:
        return PageExtractionResult(page_number=page_number, rows=())
    data_url = _encode_png_data_url(image, max_side_px=max(extractor.max_side_px, 2800))
    account_list = "\n".join(f"- {name}" for name in flagged_account_names[:8])
    messages = [
        {"role": "system", "content": _SYSTEM_PROMPT},
        {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": _REREAD_PROMPT_TEMPLATE.format(page_number=page_number, account_list=account_list),
                },
                {"type": "image_url", "image_url": {"url": data_url}},
            ],
        },
    ]
    started = time.monotonic()
    with _scoped_extractor_env(extractor.name):
        last_exc: Exception | None = None
        for attempt in range(extractor.max_retries + 1):
            try:
                resp = extractor._call_ai(
                    messages,
                    user_id=user_id,
                    source_doc_id=source_doc_id,
                    feature="F3",
                    max_output_tokens=extractor.max_output_tokens,
                    response_format={"type": "json_object"},
                )
                parsed = parse_page_extraction_payload(resp.content, page_number=page_number)
                return PageExtractionResult(
                    page_number=page_number,
                    rows=parsed.rows,
                    input_tokens=resp.input_tokens,
                    output_tokens=resp.output_tokens,
                    model_name=resp.model_name,
                    latency_s=time.monotonic() - started,
                )
            except (AIGatewayError, ValueError, VisionExtractionError) as exc:
                last_exc = exc
                if attempt < extractor.max_retries and isinstance(exc, AIGatewayError) and _is_retryable_gateway_error(exc):
                    extractor._sleep(_compute_backoff_delay(exc, attempt, extractor.base_backoff_s))
                    continue
                raise VisionExtractionError(f"Page {page_number} flagged-row re-read failed: {exc}") from exc
    raise VisionExtractionError(f"Page {page_number} flagged-row re-read failed: {last_exc}")


def repair_segment_identity_mismatches(
    pdf_source: str | Path | bytes,
    triage: DocumentTriage,
    table: ExtractedTable,
    mismatches: list[IdentityMismatch],
    *,
    extractor: GatewayVisionExtractor | None = None,
    extractor_name: str = "auto",
    source_doc_id: str = "",
    user_id: str = "system",
    dpi: int = HIGH_RES_REPAIR_DPI,
    max_pages_to_repair: int = 4,
    render_fn: Callable[..., Image.Image] = render_upright_page_image,
) -> tuple[ExtractedTable, int, int, int]:
    """Re-read only rows violating Opening + Tx Dr - Tx Cr == Closing at high DPI and patch the table.

    Returns ``(patched_table, repaired_pages, extra_input_tokens, extra_output_tokens)``.
    """
    if not mismatches:
        return table, 0, 0, 0

    by_page: dict[int, list[str]] = {}
    for m in mismatches:
        bucket = by_page.setdefault(m.page_number, [])
        if m.account_name not in bucket:
            bucket.append(m.account_name)

    page_by_num: dict[int, PageTriage] = {p.page_number: p for p in triage.pages}
    active_extractor = extractor or get_vision_extractor(extractor_name)
    doc_id = source_doc_id or (Path(pdf_source).stem if isinstance(pdf_source, (str, Path)) else "upload")

    corrections: dict[tuple[int, str], ExtractedRow] = {}
    extra_in = 0
    extra_out = 0
    repaired_pages = 0

    for page_num in sorted(by_page)[:max_pages_to_repair]:
        pt = page_by_num.get(page_num)
        rot = pt.rotation_deg if pt is not None else 0
        img = render_fn(pdf_source, page_num, rotation_deg=rot, dpi=dpi)
        res = reread_flagged_rows_on_page(
            active_extractor,
            img,
            page_number=page_num,
            flagged_account_names=by_page[page_num],
            source_doc_id=doc_id,
            user_id=user_id,
        )
        repaired_pages += 1
        extra_in += res.input_tokens
        extra_out += res.output_tokens
        for row in res.rows:
            norm_key = (page_num, " ".join((row.account_name or "").casefold().split()))
            corrections[norm_key] = row

    patched = apply_row_corrections(table, corrections)
    return patched, repaired_pages, extra_in, extra_out


_MARKDOWN_STRUCTURER_SYSTEM_PROMPT = """You are a forensic Indian Chartered Accountant Trial Balance parser.
You are given the OCR-extracted Markdown/HTML tables for ONE page of a Trial Balance (from LlamaParse OCRia-1).
Convert every visible Trial Balance row on this page into the exact JSON schema requested.

HARD RULES (NEVER VIOLATE):
1. Do NOT perform arithmetic, invent missing numbers, or force totals to balance.
2. Preserve EVERY ledger row, group/subtotal row, Brought Forward row, Carried Forward row, and Grand Total row in exact top-to-bottom order.
3. Preserve account names verbatim, including "Difference in Opening Balances", "Opening Difference", or "Suspense" — NEVER omit or rename them.
4. Copy numeric cells as raw strings exactly as printed (keep commas, decimals, parentheses, minus signs, and Dr/Cr suffixes). Use null for empty cells.
5. Set "is_bold": true for bold/header/parent rows (e.g. **Name** or <b>/<th>) and set "indent_level" (0, 1, 2) from leading indentation or hierarchy cues when visible.
6. Column mapping:
   - "opening": single signed/tagged Opening Balance column if only one Opening column; otherwise "opening_dr" and "opening_cr".
   - "tx_dr" / "tx_cr": Period / Transactions Debit and Credit columns (if present).
   - "closing_dr" / "closing_cr": Primary Closing Balance Debit and Credit columns (for 2-column TBs, Debit -> "closing_dr", Credit -> "closing_cr").
   - "closing_signed": single Closing Balance column when Closing is not split into Dr/Cr.
   - "comparative_dr" / "comparative_cr": Previous Year / Comparative Debit and Credit columns (if present).
7. Return ONLY a single valid JSON object with NO markdown fences and NO prose outside JSON."""


class _SimpleHTMLTableParser(HTMLParser):
    """Lightweight stdlib HTML table parser preserving cell bold/header flags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[tuple[str, bool, bool]]]] = []
        self._in_table = 0
        self._cur_table: list[list[tuple[str, bool, bool]]] | None = None
        self._cur_row: list[tuple[str, bool, bool]] | None = None
        self._cur_cell_parts: list[str] | None = None
        self._cur_cell_bold = False
        self._cur_cell_is_th = False
        self._bold_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "table":
            self._in_table += 1
            if self._in_table == 1:
                self._cur_table = []
        elif t == "tr" and self._in_table == 1 and self._cur_table is not None:
            self._cur_row = []
        elif t in ("td", "th") and self._in_table == 1 and self._cur_row is not None:
            self._cur_cell_parts = []
            self._cur_cell_is_th = t == "th"
            self._cur_cell_bold = self._cur_cell_is_th
        elif t in ("b", "strong") and self._cur_cell_parts is not None:
            self._bold_depth += 1
            self._cur_cell_bold = True
        elif t == "br" and self._cur_cell_parts is not None:
            self._cur_cell_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("b", "strong") and self._bold_depth > 0:
            self._bold_depth -= 1
        elif t in ("td", "th") and self._cur_cell_parts is not None and self._cur_row is not None:
            text = "\n".join(" ".join(line.split()) for line in "".join(self._cur_cell_parts).splitlines()).strip()
            self._cur_row.append((text, self._cur_cell_bold, self._cur_cell_is_th))
            self._cur_cell_parts = None
            self._cur_cell_bold = False
            self._cur_cell_is_th = False
            self._bold_depth = 0
        elif t == "tr" and self._in_table == 1 and self._cur_row is not None and self._cur_table is not None:
            if any(cell[0] for cell in self._cur_row):
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._in_table > 0:
            if self._in_table == 1 and self._cur_table is not None:
                if self._cur_table:
                    self.tables.append(self._cur_table)
                self._cur_table = None
            self._in_table -= 1

    def handle_data(self, data: str) -> None:
        if self._cur_cell_parts is not None:
            self._cur_cell_parts.append(data)


_HTML_TAG = re.compile(r"<[^>]+>")


def _preamble(md: str) -> str:
    pre = re.split(r"<tbody\b|<td\b", md, maxsplit=1, flags=re.I)[0]
    return " ".join(unescape(_HTML_TAG.sub(" ", pre)).replace("*", "").split())


def table_period(markdown_pages: Sequence[str], *, comparative: bool, prior: bool) -> tuple[date, date] | None:
    """Prefer a period explicitly repeated in a signed table or a printed pair for a comparative table."""
    periods = []
    for md in markdown_pages:
        header = _preamble(md)
        if comparative:
            pairs = _AS_ON_DATE_RE.findall(header)
            if len(pairs) != 2:
                continue
            fy = _extract_fy_range(["As on " + pairs[int(prior)]])
        else:
            if prior:
                return None
            if len(markdown_pages) == 1 and re.search(r"\btrial\s+balance\b", header, re.I):
                dates = _AS_ON_DATE_RE.findall(header)
                if len(dates) == 1 and not _DATE_RANGE_RE.search(header):
                    start, end = _extract_fy_range(["As on " + dates[0]])
                    if start and end:
                        return start, end
            ranges = {m.group() for m in _DATE_RANGE_RE.finditer(header)}
            if len(ranges) != 1:
                continue
            fy = _extract_fy_range([ranges.pop()])
        if fy[0] and fy[1]:
            periods.append(fy)
    if len(set(periods)) != 1 or (not comparative and len(periods) < 2):
        return None
    return periods[0]


def _amount(raw: str) -> Decimal:
    number, _, blank = parse_decimal_cell(raw)
    return Decimal("0") if blank else abs(number)


def _key(text: str) -> str:
    return "".join(c for c in text.casefold() if c.isalnum())


def resolve_multiline_label(text: str, values: Sequence[str], page_words: Sequence[tuple]) -> str:
    """Use an embedded word box only as a geometric corroborator for an OCR label.

    Numeric values are still taken from the OCR table. Require a unique, exact
    amount and same-baseline text match. Normal two-line wrapped labels are kept.
    """
    lines = [t.strip() for t in text.split("\n") if t.strip()]
    whole = " ".join(lines)
    if len(lines) < 3 or not page_words:
        return whole
    amounts = {_amount(v) for v in values}
    amounts.discard(Decimal(0))
    if not amounts:
        return whole
    # Word tuples: (x0, y0, x1, y1, text, ...). Duplicate amounts are allowed
    # only when one of their baselines names a supplied candidate.
    norm = {_key(line):line for line in lines if _key(line)}
    matches = set()
    for x0,y0,_,y1,word,*_ in page_words:
        try:
            if _amount(word) not in amounts:
                continue
        except StageBSolverError:
            continue
        baseline = (y0+y1)/2
        neighbouring = sorted(
            (x, chunk) for x,ya,xb,yb,chunk,*_ in page_words
            if xb < x0 and abs((ya+yb)/2-baseline) < 0.45 * min(yb-ya, y1-y0)
        )
        key = _key(" ".join(chunk for _,chunk in neighbouring))
        if key in norm:
            matches.add(norm[key])
    return matches.pop() if len(matches) == 1 else whole



_HTML_TOTAL_LABEL_RE = re.compile(r"^(?:grand|overall)?(?:total|toatl)$", re.I)
_HTML_NUMERIC_RE = re.compile(r"\d")


def _detect_html_table_layout(
    rows: list[list[tuple[str, bool, bool]]],
) -> tuple[tuple[str, dict[str, int]] | None, int]:
    """Detect canonical TB column layout from HTML header rows.

    Returns ``((layout_kind, col_indices) | None, data_start_index)``.
    """
    header = []
    start = 0
    for index, row in enumerate(rows[:6]):
        text = " ".join(" ".join(c[0] for c in row).lower().split())
        # A full-width caption may include a date. Keep the numeric guard
        # for unlabelled data and require a real column heading afterwards.
        if not header and len(row) == 1 and (
            not re.search(r"\d{3}", text) or re.search(r"\btrial\s+balance\b", text)
        ):
            continue
        if not re.search(r"particulars|account head|opening balance|net balance|closing balance|actuals|transactions|debit|credit", text):
            break
        if any(re.search(r"\d{3,}", c[0]) for c in row) and not all(c[2] for c in row) and "particulars" not in text:
            break
        header.append(text)
        start = index + 1
    if not header:
        return None, 0
    joined = " ".join(header)
    width = max((len(r) for r in rows[start:start + 6]), default=0)
    if "opening balance" in joined and ("actuals" in joined or "transactions" in joined):
        if width in (8, 9) and ("net balance" in joined or "closing balance" in joined):
            fields = ("name", "o_dr", "o_cr", "t_dr", "t_cr", "c_dr", "c_cr")
            return (f"{width}col", {key: width - 7 + n for n, key in enumerate(fields)}), start
        if width == 5 and "closing balance" in joined:
            return ("5col_tally", {"name": 0, "op": 1, "t_dr": 2, "t_cr": 3, "cl_signed": 4}), start
    if "debit" in joined and "credit" in joined and "opening" not in joined:
        if width == 5 and joined.count("credit") == 2:
            return ("comparative", {"name": 0, "c_dr": 1, "c_cr": 2, "prior_dr": 3, "prior_cr": 4}), start
        if width == 3 and "particulars" in joined:
            return ("pair", {"name": 0, "c_dr": 1, "c_cr": 2}), start
        if width in (4, 5) and ("account head" in joined or "particulars" in joined):
            return ("numbered", {"name": 1, "c_dr": width - 2, "c_cr": width - 1}), start
    return None, start


def _try_parse_llamaparse_html_page(
    markdown_text: str,
    *,
    page_number: int,
    inherited_layout: tuple[str, dict[str, int]] | None,
    page_words: Sequence[tuple] = (),
) -> tuple[PageExtractionResult | None, tuple[str, dict[str, int]] | None]:
    """Deterministically parse clean LlamaParse HTML tables at ₹0 LLM cost.

    Returns ``(PageExtractionResult | None, resolved_layout)``. Returns ``None`` when
    the page lacks a recognizable canonical HTML table so callers fall back to AI.
    """
    if "<table" not in markdown_text.lower():
        return None, inherited_layout

    parser = _SimpleHTMLTableParser()
    parser.feed(markdown_text)
    if not parser.tables:
        return None, inherited_layout

    active_layout = inherited_layout
    extracted_rows: list[ExtractedRow] = []
    printed_gt: tuple[str, str] | None = None
    starts_with_bf = False

    for tbl in parser.tables:
        # A separate summary box after a printed total can use a different
        # layout. The solver stops at the first total, so do not parse it
        # as a continuation of the ledger.
        if extracted_rows and extracted_rows[-1].row_kind == "grand_total":
            break
        detected, data_start = _detect_html_table_layout(tbl)
        if detected is not None:
            active_layout = detected
        if active_layout is None:
            return None, None
        kind, idx = active_layout
        width = max(idx.values()) + 1
        for pos, row in enumerate(tbl[data_start:], data_start):
            cells = [c[0] for c in row]
            if not any(cells) or cells == [str(i + 1) for i in range(width)]:
                continue
            label = next((c for c in cells[:idx["name"] + 1] if c and not c.isdigit()), "")
            compact = re.sub(r"[\s:.]", "", label)
            anonymous_total = (kind == "comparative" and pos == len(tbl) - 1 and not cells[0]
                               and len(cells) == width and cells[-1] == cells[-2] and bool(cells[-1]))
            if anonymous_total or _HTML_TOTAL_LABEL_RE.fullmatch(compact):
                nums = [c for c in cells if _HTML_NUMERIC_RE.search(c)]
                if len(nums) < 2:
                    return None, active_layout
                if kind == "5col_tally":
                    extracted_rows.append(ExtractedRow(
                        "Grand Total", page_number, row_kind="grand_total", tx_dr=nums[-2], tx_cr=nums[-1],
                    ))
                elif kind == "comparative" and len(cells) == width:
                    extracted_rows.append(ExtractedRow(
                        "Grand Total", page_number, row_kind="grand_total",
                        closing_dr=cells[1], closing_cr=cells[2], comparative_dr=cells[3], comparative_cr=cells[4],
                    ))
                else:
                    printed_gt = (nums[-2], nums[-1])
                    extracted_rows.append(ExtractedRow(
                        "Grand Total", page_number, row_kind="grand_total", closing_dr=nums[-2], closing_cr=nums[-1],
                    ))
                continue
            if len(cells) != width:
                if any(_HTML_NUMERIC_RE.search(c) for c in cells[1:]):
                    return None, active_layout
                continue

            def _cell(key: str, columns=idx, values=cells) -> str | None:
                return (values[columns[key]].strip() or None) if key in columns else None

            name = _cell("name")
            if not name:
                if any(_HTML_NUMERIC_RE.search(c) for c in cells[1:]):
                    return None, active_layout
                continue
            if kind == "comparative" and name.count("\n") >= 2:
                try:
                    name = resolve_multiline_label(name, cells[1:], page_words)
                except StageBSolverError:
                    return None, active_layout
            name = " ".join(name.split())
            kind_of_row = "ledger"
            if _BF_ROW_RE.search(name) or compact.casefold() == "broughtforward":
                kind_of_row = "bf"
                starts_with_bf |= not extracted_rows
            elif compact.casefold() in ("carriedover", "carriedforward", "c/f"):
                kind_of_row = "cf"
            extracted_rows.append(ExtractedRow(
                account_name=name, page_number=page_number, is_bold=row[idx["name"]][1], row_kind=kind_of_row,
                opening=(_cell("op") or "0") if "op" in idx else None,
                opening_dr=_cell("o_dr"), opening_cr=_cell("o_cr"), tx_dr=_cell("t_dr"), tx_cr=_cell("t_cr"),
                closing_dr=_cell("c_dr"), closing_cr=_cell("c_cr"), closing_signed=_cell("cl_signed"),
                comparative_dr=_cell("prior_dr"), comparative_cr=_cell("prior_cr"),
            ))

    if not extracted_rows:
        return None, active_layout

    return (
        PageExtractionResult(
            page_number=page_number,
            rows=tuple(extracted_rows),
            printed_grand_total=printed_gt,
            starts_with_brought_forward=starts_with_bf,
            model_name="llamaparse:html-fastpath",
            latency_s=0.0,
            split_retries=0,
        ),
        active_layout,
    )


def _call_text_structurer(
    markdown_text: str,
    *,
    page_number: int,
    band_note: str,
    model_name: str,
    source_doc_id: str,
    user_id: str,
    max_retries: int = DEFAULT_MAX_RETRIES,
    base_backoff_s: float = DEFAULT_BASE_BACKOFF_S,
    call_ai_fn: Callable[..., AIResponse] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> tuple[AIResponse, float]:
    user_prompt = (
        _USER_PROMPT_TEMPLATE.format(page_number=page_number, band_note=band_note)
        + "\n\nOCR MARKDOWN/HTML FOR THIS PAGE:\n"
        + markdown_text
    )
    messages = [
        {"role": "system", "content": _MARKDOWN_STRUCTURER_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]
    active_call_ai = call_ai_fn or call_ai
    active_sleep = sleep_fn or time.sleep
    t0 = time.perf_counter()
    active_model = model_name
    switched_provider = False
    while True:
        with _scoped_extractor_env(active_model):
            for attempt in range(max_retries + 1):
                try:
                    resp = active_call_ai(
                        messages,
                        user_id=user_id,
                        source_doc_id=source_doc_id or "stage_b_llamaparse",
                        feature="F3",
                        max_output_tokens=DEFAULT_MAX_OUTPUT_TOKENS,
                        response_format={"type": "json_object"},
                    )
                    return resp, time.perf_counter() - t0
                except AIGatewayError as exc:
                    if re.search(r"\bHTTP\s+429\b", str(exc), re.I) and not switched_provider:
                        fallback_model = _cohere_structurer_model(active_model)
                        if fallback_model:
                            active_model = fallback_model
                            switched_provider = True
                            break
                        raise VisionExtractionError(
                            f"Page {page_number} structurer quota exhausted; no independent fallback is configured"
                        ) from exc
                    if attempt < max_retries and _is_retryable_gateway_error(exc):
                        active_sleep(_compute_backoff_delay(exc, attempt, base_backoff_s))
                        continue
                    raise VisionExtractionError(f"Page {page_number} LlamaParse structuring failed: {exc}") from exc
            else:
                break
        if not switched_provider:
            break
        switched_provider = False
    raise VisionExtractionError(f"Page {page_number} LlamaParse structurer produced no response")


def _structure_markdown_page_with_ai(
    markdown_text: str,
    *,
    page_number: int,
    source_doc_id: str,
    user_id: str,
    structurer_model: str,
) -> PageExtractionResult:
    if not markdown_text.strip():
        return PageExtractionResult(page_number=page_number, rows=(), model_name=f"llamaparse+{structurer_model}")

    resp, elapsed = _call_text_structurer(
        markdown_text,
        page_number=page_number,
        band_note="",
        model_name=structurer_model,
        source_doc_id=source_doc_id,
        user_id=user_id,
    )
    truncated = str(resp.finish_reason or "").lower() == "length"
    if not truncated:
        try:
            parsed = parse_page_extraction_payload(resp.content, page_number=page_number)
            return PageExtractionResult(
                page_number=page_number,
                rows=parsed.rows,
                entity_name=parsed.entity_name,
                fy_start=parsed.fy_start,
                fy_end=parsed.fy_end,
                printed_grand_total=parsed.printed_grand_total,
                starts_with_brought_forward=parsed.starts_with_brought_forward,
                input_tokens=resp.input_tokens,
                output_tokens=resp.output_tokens,
                model_name=f"llamaparse+{resp.model_name or structurer_model}",
                latency_s=elapsed,
                split_retries=0,
            )
        except (ValueError, VisionExtractionError):
            truncated = True

    lines = markdown_text.splitlines()
    if len(lines) < 6:
        raise VisionExtractionError(f"Page {page_number}: LlamaParse structuring returned invalid JSON")
    mid = len(lines) // 2
    overlap = min(3, mid)
    top_md = "\n".join(lines[: mid + overlap])
    bot_md = "\n".join(lines[max(0, mid - overlap) :])

    top_resp, top_elapsed = _call_text_structurer(
        top_md,
        page_number=page_number,
        band_note=" (TOP HALF ONLY)",
        model_name=structurer_model,
        source_doc_id=source_doc_id,
        user_id=user_id,
    )
    bot_resp, bot_elapsed = _call_text_structurer(
        bot_md,
        page_number=page_number,
        band_note=" (BOTTOM HALF ONLY)",
        model_name=structurer_model,
        source_doc_id=source_doc_id,
        user_id=user_id,
    )
    try:
        top_parsed = parse_page_extraction_payload(top_resp.content, page_number=page_number)
        bot_parsed = parse_page_extraction_payload(bot_resp.content, page_number=page_number)
    except (ValueError, VisionExtractionError) as exc:
        raise VisionExtractionError(f"Page {page_number}: split LlamaParse structuring failed: {exc}") from exc

    merged_rows = _merge_split_half_rows(top_parsed.rows, bot_parsed.rows)
    return PageExtractionResult(
        page_number=page_number,
        rows=merged_rows,
        entity_name=top_parsed.entity_name or bot_parsed.entity_name,
        fy_start=top_parsed.fy_start or bot_parsed.fy_start,
        fy_end=top_parsed.fy_end or bot_parsed.fy_end,
        printed_grand_total=bot_parsed.printed_grand_total or top_parsed.printed_grand_total,
        starts_with_brought_forward=top_parsed.starts_with_brought_forward,
        input_tokens=resp.input_tokens + top_resp.input_tokens + bot_resp.input_tokens,
        output_tokens=resp.output_tokens + top_resp.output_tokens + bot_resp.output_tokens,
        model_name=f"llamaparse+{top_resp.model_name or structurer_model}",
        latency_s=elapsed + top_elapsed + bot_elapsed,
        split_retries=1,
    )


@dataclass(frozen=True)
class DatalabRow(ExtractedRow):
    """Keep per-field evidence separate from the page used for solver controls."""

    citations: tuple[dict[str, Any], ...] = field(default=(), hash=False)


def _datalab_citations(row: dict[str, Any], page_numbers: tuple[int, ...]) -> Iterator[dict[str, Any]]:
    """Map zero-based phrase pages (or block IDs) to the original one-based PDF."""
    for column in ("account_name", *DATALAB_MONEY_FIELDS, ""):
        refs = row.get(f"{column}_citations" if column else "citations")
        if not isinstance(refs, list):
            continue
        for ref in refs:
            if isinstance(ref, str):
                ref = {"block": ref}
            if not isinstance(ref, dict):
                continue
            page = _opt_int(ref.get("page"))
            block = re.match(r"^/page/(\d+)/", str(ref.get("block", "")))
            if page is None and block:
                page = int(block[1])
            if page is None:
                continue
            if page >= len(page_numbers) or (block and int(block[1]) != page):
                raise VisionExtractionError("Datalab citation does not match the submitted pages")
            yield {**ref, "field": column or ref.get("field", "row"), "page_number": page_numbers[page]}


def _native_parallel_rows(
    source: str | Path | bytes, segment: TBSegment, table: ExtractedTable,
) -> tuple[DatalabRow, ...]:
    """Recover two independent panels when OCR has flattened them into one column.

    Require a bijection of every label and amount with visible PDF text. The
    footer positions identify the two outer amount columns, and the inner
    columns contain detail. The solver still has to reconcile the leaves.
    """
    if segment.route != "digital_deterministic" or segment.starts_with_brought_forward or not table.printed_grand_total:
        return ()

    def key(text: str) -> str:
        return "".join(text.casefold().split())

    headers = [key(r.account_name) for r in table.rows if r.row_kind == "header"]
    if headers not in (["receipts", "payments"], ["debit", "credit"]):
        return ()
    # An actual carry, or even an unexplained document-level carry flag,
    # remains a hard block. A named Opening Balance is a separate account.
    carries = [key(r.account_name) for r in table.rows if r.row_kind == "bf"]
    if (table.starts_with_brought_forward or carries) and carries != ["openingbalance"]:
        return ()
    if any(_BF_ROW_RE.search(r.account_name) or key(r.account_name) == "broughtforward" for r in table.rows):
        return ()
    if any(r.row_kind == "cf" and key(r.account_name) != "closingbalance" for r in table.rows):
        return ()
    import pymupdf
    from src.ingest.stage1_geometry import _collect_digital_spans

    expected = Counter()
    for row in table.rows:
        if row.row_kind == "header":
            continue
        cells = [getattr(row, field) for field in DATALAB_MONEY_FIELDS if getattr(row, field)]
        if len(cells) != 1:
            return ()
        expected[key(row.account_name), parse_decimal_cell(cells[0])[0]] += 1
    args = {"stream": source, "filetype": "pdf"} if isinstance(source, bytes) else {"filename": source}
    with pymupdf.open(**args) as doc:
        sheets = [_collect_digital_spans(page, with_chars=False)[0] for page in doc]
    if not any(key(s["text"]) == "trialbalance" for s in sheets[0]):
        return ()

    def aligned(label, cell):
        return label["bbox"][1] <= (cell["bbox"][1] + cell["bbox"][3]) / 2 <= label["bbox"][3]

    amounts = []
    for number, spans in zip(segment.page_numbers, sheets, strict=True):
        for span in sorted(spans, key=lambda s: s["bbox"][1]):
            if _BF_ROW_RE.search(span["text"]) or key(span["text"]) == "broughtforward":
                return ()
            try:
                value, _, blank = parse_decimal_cell(span["text"])
            except StageBSolverError:
                continue
            if not blank:
                amounts.append((number, spans, span, value))
    totals = [s for s in sheets[-1] if key(s["text"]) == "total"]
    if len(totals) != 2 or not aligned(*totals):
        return ()
    pair = sorted(
        [s for _, spans, s, _ in amounts if spans is sheets[-1] and aligned(totals[0], s)],
        key=lambda s: s["bbox"][0],
    )
    control = tuple(parse_decimal_cell(v)[0] for v in table.printed_grand_total)
    if control[0] <= 0 or control[0] != control[1] or tuple(parse_decimal_cell(s["text"])[0] for s in pair) != control:
        return ()
    divider = pair[0]["bbox"][2]
    panes = [[], []]
    outer = [Decimal(0), Decimal(0)]
    actual = Counter()
    for number, spans, cell, value in amounts:
        x = cell["bbox"][0]
        side = int(x > divider)
        labels = [s for s in spans if s["bbox"][2] <= x and int(s["bbox"][0] > divider) == side and aligned(cell, s)]
        if len(labels) != 1:
            return ()
        label = labels[0]
        actual[key(label["text"]), value] += 1
        if any(cell is item for item in pair):
            continue
        root = cell["bbox"][2] > pair[side]["bbox"][0]
        if root:
            outer[side] += value
        field = "closing_cr" if side else "closing_dr"
        panes[side].append(DatalabRow(
            account_name=label["text"], page_number=number, indent_level=0 if root else round(label["bbox"][0]) + 1,
            citations=tuple({"field": name, "text": span["text"], "bbox": span["bbox"],
                             "page_number": number, "source": "pdf_text"}
                            for name, span in (("account_name", label), (field, cell))),
            **{field: cell["text"]},
        ))
    if actual != expected or tuple(outer) != control:
        return ()
    if carries and key(panes[0][0].account_name) != "openingbalance":
        return ()
    return tuple(panes[0] + panes[1])


def _extract_segment_with_datalab(
    pdf_source: str | Path | bytes, segment: TBSegment, *, extractor_name: str,
    only_segment: bool, source_doc_id: str, user_id: str,
) -> SegmentExtractionResult:
    doc_id = source_doc_id or (Path(pdf_source).stem if isinstance(pdf_source, (str, Path)) else "upload")
    numbers = segment.page_numbers
    if not numbers:
        raise VisionExtractionError("No pages in Datalab segment")
    started = time.monotonic()
    try:
        # Lumen returns one document-level object. Isolate other statements
        # before upload and keep the subset bytes stable for B1/B2 cache reuse.
        upload = pdf_source
        if only_segment:
            import pymupdf

            source = {"stream": pdf_source, "filetype": "pdf"} if isinstance(pdf_source, bytes) else {"filename": pdf_source}
            with pymupdf.open(**source) as document:
                document.select([n - 1 for n in numbers])
                upload = document.tobytes(garbage=3, no_new_id=True)
    except (OSError, ValueError) as exc:
        raise VisionExtractionError(f"Cannot isolate Datalab segment: {exc}") from exc

    def read(name: str) -> SegmentExtractionResult:
        mode = DATALAB_TIERS[name]
        try:
            data = extract_datalab_pdf(
                upload, extraction_mode=mode, source_doc_id=doc_id, user_id=user_id, expected_pages=len(numbers),
            )
            if not data["rows"]:
                raise DatalabEmptyError("Datalab returned no rows for the segment")
        except (AIGatewayError, OSError, ValueError) as exc:
            raise VisionExtractionError(f"Datalab ({mode}) failed: {exc}") from exc
        return _datalab_result(data, segment, name, started, upload)

    if extractor_name != "datalab-auto":
        return read(extractor_name)

    # A tier always reads the entire same segment. Never merge OCR attempts
    # or let a second interpretation override a hard integrity block.
    fast = None
    try:
        fast = read("datalab-fast")
        solve_extracted_table(fast.table, source_doc_id=doc_id)
    except VisionExtractionError as exc:
        if not isinstance(exc.__cause__, DatalabEmptyError) or segment.starts_with_brought_forward:
            raise
        reason = "empty"
    except (OpeningDifferenceError, TruncatedTrialBalanceError):
        return fast  # The calling solver builds the hard-block review from this table.
    except StageBSolverError:
        reason = "reconciliation"
    else:
        return fast
    try:
        balanced = read("datalab-balanced")
    except VisionExtractionError:
        if fast is None:
            raise
        # Retain the original failure and its evidence for CA review.
        return replace(fast, escalation_reason=reason, escalation_failed=True, total_latency_s=time.monotonic() - started)
    return replace(balanced, escalation_reason=reason)


def _datalab_result(
    data: dict[str, Any], segment: TBSegment, extractor_name: str, started: float, upload: str | Path | bytes,
) -> SegmentExtractionResult:
    numbers = segment.page_numbers
    model = f"datalab:{DATALAB_TIERS[extractor_name]}"

    grouped: dict[int, list[ExtractedRow]] = {n: [] for n in numbers}
    for item in data["rows"]:
        citations = tuple(_datalab_citations(item, numbers))
        if citations:
            # Prefer the label over a repeated amount. Never manufacture a
            # citation from the model's page_number or the single-page fallback.
            page_number = citations[0]["page_number"]
        else:
            local = _opt_int(item.get("page_number", 1 if len(numbers) == 1 else None))
            if not local or local > len(numbers):
                raise VisionExtractionError("Datalab row has no reliable page")
            page_number = numbers[local - 1]
        grouped[page_number].append(DatalabRow(
            account_name=item["account_name"].strip(), page_number=page_number, citations=citations,
            row_kind=item.get("row_kind", "ledger"), indent_level=_opt_int(item.get("indent_level")),
            is_bold=item.get("is_bold", False),
            **{name: _opt_str(item.get(name)) for name in DATALAB_MONEY_FIELDS},
        ))
    # Preserve zero-row separator/cover pages, including their original numbering.
    total = data.get("printed_grand_total")
    table = ExtractedTable(
        rows=tuple(row for rows in grouped.values() for row in rows),
        entity_name=_opt_str(data.get("entity_name")) or segment.entity_hint,
        fy_start=segment.fy_start or _parse_iso_date(data.get("fy_start")),
        fy_end=segment.fy_end or _parse_iso_date(data.get("fy_end")),
        printed_grand_total=(total[0], total[1]) if total else None,
        starts_with_brought_forward=segment.starts_with_brought_forward or data.get("starts_with_brought_forward") is True,
    )
    try:
        parallel = _native_parallel_rows(upload, segment, table)
    except (OSError, ValueError):
        parallel = ()
    if parallel:
        table = replace(table, rows=parallel, starts_with_brought_forward=False)
        grouped = {n: [row for row in parallel if row.page_number == n] for n in numbers}
    pages = tuple(
        PageExtractionResult(
            page_number=number, rows=tuple(rows), model_name=model, entity_name=table.entity_name,
            fy_start=table.fy_start, fy_end=table.fy_end,
            printed_grand_total=table.printed_grand_total if number == numbers[-1] else None,
            starts_with_brought_forward=number == numbers[0] and table.starts_with_brought_forward,
        )
        for number, rows in grouped.items()
    )
    return SegmentExtractionResult(
        table=table, pages=pages, extractor_name=extractor_name, model_name=model,
        total_input_tokens=0, total_output_tokens=0, total_latency_s=time.monotonic() - started,
    )


def _extract_segment_with_llamaparse(
    pdf_source: str | Path | bytes,
    segment: TBSegment,
    *,
    extractor_name: str = "llamaparse-agentic",
    source_doc_id: str = "",
    only_segment: bool = False,
    user_id: str = "system",
) -> SegmentExtractionResult:
    """Extract a Stage A segment using LlamaParse v2 (OCRia-1) + lightweight JSON structuring."""
    import tempfile

    tier = LLAMAPARSE_TIERS.get(extractor_name.strip().lower(), "agentic")
    structurer_model = os.getenv("STAGE_B_STRUCTURER_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    doc_id = source_doc_id or (Path(pdf_source).stem if isinstance(pdf_source, (str, Path)) else "upload")

    t0 = time.perf_counter()
    tmp_path: Path | None = None
    try:
        upload = pdf_source
        if only_segment:
            import pymupdf

            source = {"stream": pdf_source, "filetype": "pdf"} if isinstance(pdf_source, bytes) else {"filename": pdf_source}
            with pymupdf.open(**source) as document:
                document.select([n - 1 for n in segment.page_numbers])
                upload = document.tobytes(garbage=3)

        if isinstance(upload, bytes):
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
                tf.write(upload)
                tmp_path = Path(tf.name)
            parsed_pages = parse_pdf_tables(tmp_path, backend="llamaparse", tier=tier)
        else:
            parsed_pages = parse_pdf_tables(pdf_source, backend="llamaparse", tier=tier)
        if only_segment:
            # The provider numbered the subset from one. Keep original page
            # IDs for carry checks, row corrections and the review cockpit.
            if [n for n, _ in parsed_pages] != list(range(1, len(segment.page_numbers) + 1)):
                raise VisionExtractionError("Incomplete or unordered segment OCR")
            parsed_pages = [(segment.page_numbers[n - 1], md) for n, md in parsed_pages]
    except TableOCRError as exc:
        raise VisionExtractionError(f"LlamaParse ({tier}) failed: {exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    ocr_elapsed = time.perf_counter() - t0

    md_by_page = {page_no: md for page_no, md in parsed_pages}
    page_results: list[PageExtractionResult] = []
    all_rows: list[ExtractedRow] = []
    entity_name: str | None = segment.entity_hint
    fy_start: date | None = segment.fy_start
    fy_end: date | None = segment.fy_end
    printed_gt: tuple[str, str] | None = None
    starts_with_bf: bool = segment.starts_with_brought_forward
    total_in = 0
    total_out = 0
    total_lat = ocr_elapsed
    trunc_retries = 0

    # Inspect all selected pages before attempting model-based structuring.
    # A later integrity row is still authoritative if the first page has
    # an unfamiliar layout or the structurer is unavailable.
    for number in segment.page_numbers:
        md = md_by_page.get(number, "")
        if "difference" not in md.casefold():
            continue
        parser = _SimpleHTMLTableParser()
        parser.feed(md)
        for tbl in parser.tables:
            for cells in tbl:
                labels = (c[0].strip() for c in cells[:3] if not c[2])
                opening = next((label for label in labels if re.fullmatch(
                    r"difference\s+in\s+opening\s+balances?\s*[:.]?", label, re.I
                )), None)
                if opening:
                    blocker = ExtractedRow(opening, number)
                    return SegmentExtractionResult(
                        ExtractedTable((blocker,), entity_name, fy_start, fy_end),
                        (PageExtractionResult(number, (blocker,)),), extractor_name,
                        f"llamaparse:{tier}", 0, 0, ocr_elapsed,
                    )

    # Some scans serialize the label column separately from the amounts.
    # Never post a re-aligned row without a full multi-page control proof.
    if len(segment.page_numbers) > 1 and any("rowspan" in md_by_page.get(n, "") for n in segment.page_numbers):
        from src.ingest.stage_b_columns import recover_columns

        raw_pages = []
        for number in segment.page_numbers:
            parser = _SimpleHTMLTableParser()
            parser.feed(md_by_page.get(number, ""))
            if len(parser.tables) != 1:
                break
            raw_pages.append((number, [[c[0] for c in r] for r in parser.tables[0]]))
        else:
            recovered = recover_columns(raw_pages)
            if recovered:
                rows, proof = recovered
                period = table_period([md_by_page[n] for n in segment.page_numbers], comparative=False, prior=False)
                if period:
                    fy_start, fy_end = period
                table = ExtractedTable(
                    rows, entity_name, fy_start, fy_end, starts_with_brought_forward=starts_with_bf,
                    column_proof=proof,
                )
                return SegmentExtractionResult(
                    table, tuple(PageExtractionResult(n, tuple(r for r in rows if r.page_number == n))
                                 for n in segment.page_numbers),
                    extractor_name, f"llamaparse:{tier}", 0, 0, ocr_elapsed,
                )

    html_layout: tuple[str, dict[str, int]] | None = None
    for pos, page_num in enumerate(segment.page_numbers):
        md = md_by_page.get(page_num, "")
        if not md.strip():
            raise VisionExtractionError(f"LlamaParse returned no content for requested page {page_num}")
        page_words = ()
        if md.count("<br") >= 2 and isinstance(pdf_source, (str, Path)) and Path(pdf_source).is_file():
            import pymupdf
            with pymupdf.open(pdf_source) as doc:
                page_words = doc[page_num - 1].get_text("words")
        fast_res, html_layout = _try_parse_llamaparse_html_page(
            md,
            page_number=page_num,
            inherited_layout=html_layout, page_words=page_words,
        )
        if fast_res is not None:
            res = fast_res
            if html_layout and html_layout[0] == "numbered" and len(segment.page_numbers) == 1:
                from src.ingest.stage_b_voting import verify_coded_rows

                parser = _SimpleHTMLTableParser()
                parser.feed(md)
                res = verify_coded_rows(pdf_source, res, parser.tables)
        else:
            res = _structure_markdown_page_with_ai(
                md,
                page_number=page_num,
                source_doc_id=doc_id,
                user_id=user_id,
                structurer_model=structurer_model,
            )
        page_results.append(res)
        all_rows.extend(res.rows)
        total_in += res.input_tokens
        total_out += res.output_tokens
        total_lat += res.latency_s
        trunc_retries += res.split_retries
        if pos == 0:
            if res.entity_name:
                entity_name = res.entity_name
            if res.starts_with_brought_forward:
                first_data = next((r for r in res.rows if r.row_kind not in ("header", "other")), None)
                if first_data is not None and (
                    first_data.row_kind == "bf" or bool(_BF_ROW_RE.search(first_data.account_name))
                ):
                    starts_with_bf = True
        if fy_start is None and res.fy_start is not None:
            fy_start = res.fy_start
        if fy_end is None and res.fy_end is not None:
            fy_end = res.fy_end
        if res.printed_grand_total is not None:
            printed_gt = res.printed_grand_total

    comparative = _has_comparative(tuple(all_rows))
    period = table_period(
        [md_by_page[n] for n in segment.page_numbers],
        comparative=comparative, prior=comparative and not _has_any_closing(tuple(all_rows)),
    )
    if period:
        fy_start, fy_end = period
    table = ExtractedTable(
        rows=tuple(all_rows),
        entity_name=entity_name,
        fy_start=fy_start,
        fy_end=fy_end,
        printed_grand_total=printed_gt,
        starts_with_brought_forward=starts_with_bf,
    )
    return SegmentExtractionResult(
        table=table,
        pages=tuple(page_results),
        extractor_name=extractor_name,
        model_name=f"llamaparse:{tier}+{structurer_model}",
        total_input_tokens=total_in,
        total_output_tokens=total_out,
        total_latency_s=total_lat,
        truncation_retries=trunc_retries,
    )
