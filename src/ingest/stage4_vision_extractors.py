"""Stage B pluggable Vision extractors routed exclusively through ``src.ai.call_ai``.

Design invariants:
- Single AI gateway boundary: all provider calls go through ``src.ai.call_ai``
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
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from html.parser import HTMLParser
import io
import os
from pathlib import Path
import re
import time
from typing import Any, Callable, Iterator, Protocol

from PIL import Image

from src.ai import AIGatewayError, AIResponse, TableOCRError, call_ai, decode_json_response, parse_pdf_tables
from src.ingest.stage_a_triage import DocumentTriage, PageTriage, TBSegment, rotate_image_clockwise
from src.ingest.stage_b_solver import ExtractedRow, ExtractedTable, IdentityMismatch, apply_row_corrections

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


def is_llamaparse_extractor(name: str | None) -> bool:
    return (name or "").strip().lower() in LLAMAPARSE_TIERS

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
            extractor_name=extractor_name,
            source_doc_id=source_doc_id,
            user_id=user_id,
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
            self._cur_cell_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("b", "strong") and self._bold_depth > 0:
            self._bold_depth -= 1
        elif t in ("td", "th") and self._cur_cell_parts is not None and self._cur_row is not None:
            text = " ".join("".join(self._cur_cell_parts).split()).strip()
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


_HTML_TOTAL_LABEL_RE = re.compile(r"^(?:grand\s+)?total\b", re.I)
_HTML_NUMERIC_RE = re.compile(r"\d")


def _detect_html_table_layout(
    rows: list[list[tuple[str, bool, bool]]],
) -> tuple[tuple[str, dict[str, int]] | None, int]:
    """Detect canonical TB column layout from HTML header rows.

    Returns ``((layout_kind, col_indices) | None, data_start_index)``.
    """
    header_texts: list[list[str]] = []
    data_start = 0
    for idx, row in enumerate(rows[:4]):
        cells = [c[0] for c in row]
        low = " ".join(cells).lower()
        has_header_kw = any(
            kw in low
            for kw in (
                "particulars",
                "account head",
                "account code",
                "opening balance",
                "net balance",
                "closing balance",
                "actuals",
                "transactions",
                "debit",
                "credit",
            )
        )
        has_big_num = any(re.search(r"\d{3,}", c) for c in cells)
        if has_header_kw and not has_big_num:
            header_texts.append(cells)
            data_start = idx + 1
        else:
            break

    if not header_texts:
        return None, 0

    top = header_texts[0]
    low_all = " ".join(" ".join(r) for r in header_texts).lower()

    # 9-col municipal: S.No | Account Code | Account Head Name | O_Dr | O_Cr | Tx_Dr | Tx_Cr | Cl_Dr | Cl_Cr
    if (
        "opening balance" in low_all
        and ("actuals" in low_all or "transactions" in low_all)
        and ("net balance" in low_all or "closing balance" in low_all)
    ):
        if any("s.no" in c.lower() or "sl" in c.lower() or "sr." in c.lower() for c in top):
            return ("9col", {"name": 2, "o_dr": 3, "o_cr": 4, "t_dr": 5, "t_cr": 6, "c_dr": 7, "c_cr": 8}), data_start
        if any("account code" in c.lower() for c in top):
            return ("8col", {"name": 1, "o_dr": 2, "o_cr": 3, "t_dr": 4, "t_cr": 5, "c_dr": 6, "c_cr": 7}), data_start
        # 5-col Tally: Particulars | Opening | Tx Dr | Tx Cr | Closing
        if any("particulars" in c.lower() for c in top):
            return ("5col_tally", {"name": 0, "op": 1, "t_dr": 2, "t_cr": 3, "cl_signed": 4}), data_start

    # 4-col numbered: Sr. No. | Particulars | Debit | Credit
    if (
        any("sr." in c.lower() or "s.no" in c.lower() or "sl" in c.lower() for c in top)
        and "debit" in low_all
        and "credit" in low_all
        and "opening balance" not in low_all
    ):
        return ("4col_sr", {"name": 1, "c_dr": 2, "c_cr": 3}), data_start

    return None, data_start


def _try_parse_llamaparse_html_page(
    markdown_text: str,
    *,
    page_number: int,
    inherited_layout: tuple[str, dict[str, int]] | None,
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
        detected, data_start = _detect_html_table_layout(tbl)
        if detected is not None:
            active_layout = detected
        if active_layout is None:
            return None, None
        kind, idx = active_layout
        expected_min_cols = {"9col": 9, "8col": 8, "5col_tally": 5, "4col_sr": 4}.get(kind, 3)

        for row in tbl[data_start:]:
            cells = [c[0] for c in row]
            if not any(cells):
                continue
            is_bold = any(c[1] for c in row[:3])
            first_nonempty = next((c for c in cells if c), "")
            if not extracted_rows and _BF_ROW_RE.search(first_nonempty):
                starts_with_bf = True
                extracted_rows.append(
                    ExtractedRow(account_name=first_nonempty, page_number=page_number, is_bold=is_bold, row_kind="bf")
                )
                continue

            is_total = bool(
                _HTML_TOTAL_LABEL_RE.match(cells[0])
                or (len(cells) > 1 and _HTML_TOTAL_LABEL_RE.match(cells[1]))
            )
            if is_total:
                nums = [c for c in cells if _HTML_NUMERIC_RE.search(c)]
                if kind in ("9col", "8col") and len(nums) >= 6:
                    printed_gt = (nums[-2], nums[-1])
                elif kind == "4col_sr" and len(nums) >= 2:
                    printed_gt = (nums[-2], nums[-1])
                extracted_rows.append(
                    ExtractedRow(account_name="Grand Total", page_number=page_number, is_bold=True, row_kind="grand_total")
                )
                continue

            if len(cells) < expected_min_cols:
                # Row width mismatch (e.g. merged/wrapped cells or non-TB footer) -> skip non-data
                # for 9/8-col municipal tables, or abort fast-path for 5-col Tally if many rows fail.
                if kind in ("9col", "8col"):
                    continue
                if kind == "5col_tally" and len(cells) < 5:
                    # Group header row in Tally (only account name populated, empty numbers)
                    if cells[0] and not any(_HTML_NUMERIC_RE.search(c) for c in cells[1:]):
                        extracted_rows.append(
                            ExtractedRow(account_name=cells[0], page_number=page_number, is_bold=True, row_kind="group")
                        )
                    continue
                continue

            def _cell(key: str, _idx=idx, _cells=cells) -> str | None:
                pos = _idx.get(key)
                if pos is None or pos >= len(_cells):
                    return None
                val = _cells[pos].strip()
                return val if val else None

            name = _cell("name")
            if not name:
                continue
            if _BF_ROW_RE.search(name):
                if not extracted_rows:
                    starts_with_bf = True
                extracted_rows.append(
                    ExtractedRow(account_name=name, page_number=page_number, is_bold=is_bold, row_kind="bf")
                )
                continue

            extracted_rows.append(
                ExtractedRow(
                    account_name=name,
                    page_number=page_number,
                    is_bold=is_bold,
                    row_kind="ledger",
                    opening=_cell("op"),
                    opening_dr=_cell("o_dr"),
                    opening_cr=_cell("o_cr"),
                    tx_dr=_cell("t_dr"),
                    tx_cr=_cell("t_cr"),
                    closing_dr=_cell("c_dr"),
                    closing_cr=_cell("c_cr"),
                    closing_signed=_cell("cl_signed"),
                )
            )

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
    last_exc: Exception | None = None
    with _scoped_extractor_env(model_name):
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
                last_exc = exc
                if attempt < max_retries and _is_retryable_gateway_error(exc):
                    active_sleep(_compute_backoff_delay(exc, attempt, base_backoff_s))
                    continue
                raise VisionExtractionError(f"Page {page_number} LlamaParse structuring failed: {exc}") from exc
    raise VisionExtractionError(f"Page {page_number} LlamaParse structuring failed: {last_exc}")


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


def _extract_segment_with_llamaparse(
    pdf_source: str | Path | bytes,
    segment: TBSegment,
    *,
    extractor_name: str = "llamaparse-agentic",
    source_doc_id: str = "",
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
        if isinstance(pdf_source, bytes):
            with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
                tf.write(pdf_source)
                tmp_path = Path(tf.name)
            parsed_pages = parse_pdf_tables(tmp_path, backend="llamaparse", tier=tier)
        else:
            parsed_pages = parse_pdf_tables(pdf_source, backend="llamaparse", tier=tier)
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

    html_layout: tuple[str, dict[str, int]] | None = None
    for pos, page_num in enumerate(segment.page_numbers):
        md = md_by_page.get(page_num, "")
        if not md.strip():
            raise VisionExtractionError(f"LlamaParse returned no content for requested page {page_num}")
        fast_res, html_layout = _try_parse_llamaparse_html_page(
            md,
            page_number=page_num,
            inherited_layout=html_layout,
        )
        if fast_res is not None:
            res = fast_res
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
