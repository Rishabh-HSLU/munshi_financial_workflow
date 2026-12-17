"""Stage 4 surgical Vision crop repair and unified 4-stage ingestion pipeline."""

from __future__ import annotations

from base64 import b64encode
from collections.abc import Mapping, MutableMapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from typing import Literal

from PIL import Image, ImageDraw
import pymupdf

from src.ai import AIGatewayError, TableOCRError, active_call_policy, call_ai, decode_json_response, parse_pdf_tables, table_ocr_enabled
from src.engine.suspense_validator import OpeningDifferenceError, reject_opening_difference
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader
from src.ingest.stage1_geometry import (
    DEFAULT_SCANNED_DPI,
    DocumentGeometry,
    GeoRow,
    PageGeometry,
    extract_document_geometry,
    remove_color_ink_stamps,
)
from src.ingest.html_table_geometry import html_tables_to_geometry
from src.ingest.stage2_schema import ColumnSchema, MetadataSheetError, SchemaMappingError, map_column_schema
from src.ingest.stage3_reconcile import (
    AmountParseError,
    FlaggedBox,
    Stage3FlagReport,
    parse_stage3_amount,
    reconcile_stage3,
)
from src.ingest.stage4_vision_extractors import (
    HIGH_RES_REPAIR_DPI,
    SegmentExtractionResult,
    VisionExtractionError,
    extract_segment_with_vision,
    is_datalab_extractor,
    is_llamaparse_extractor,
    repair_segment_identity_mismatches,
)
from src.ingest.stage_a_triage import stitch_cross_page_wrapped_labels, triage_pdf
from src.ingest.rsi_loop1 import propose_structural_repair
from src.ingest.stage_b_solver import (
    ExtractedRow,
    ExtractedTable,
    StageBSolverError,
    TruncatedTrialBalanceError,
    build_review_draft,
    find_identity_mismatches,
    solve_extracted_table,
)

__all__ = [
    "MAX_CROPS_PER_FILE",
    "STAGE4_AI_FEATURE",
    "Stage4FailureRecord",
    "Stage4RepairError",
    "ingest_trial_balance",
    "rank_flagged_boxes",
    "render_flagged_box_crop",
    "repair_stage4",
]


MAX_CROPS_PER_FILE = 5
STAGE4_AI_FEATURE = "F3"
DEFAULT_DIGITAL_CROP_DPI = 200
_DEFAULT_TABLE_OCR_ENABLED = table_ocr_enabled

_FLAG_RANK_TIER: dict[str, int] = {
    "grand_total": 1,
    "unparseable_amount": 2,
    "missing_side": 2,
    "column_straddle": 3,
    "low_confidence": 3,
    "subtotal_mismatch": 4,
    "residual_match": 4,
    "imbalance_suspect": 4,
}
_MANDATORY_BLOCKER_KINDS = frozenset({"unparseable_amount", "missing_side", "column_straddle"})


@dataclass(frozen=True)
class Stage4FailureRecord:
    """Structured fail-closed diagnostic record emitted when Stage 4 cannot tie out."""

    source_doc_id: str
    stage: Literal["stage4"]
    layer: Literal["ingest", "ai", "engine", "export"]
    nature: Literal["deterministic_bug", "probabilistic_miss", "accounting_integrity"]
    reason: str
    crop_count: int
    flagged_boxes: tuple[dict[str, object], ...]
    debit_sum: str
    credit_sum: str
    debit_minus_credit: str
    printed_grand_total: dict[str, str] | None
    debit_minus_printed: str | None
    credit_minus_printed: str | None
    repair_attempts: tuple[dict[str, object], ...]
    rejection_reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "source_doc_id": self.source_doc_id,
            "stage": self.stage,
            "layer": self.layer,
            "nature": self.nature,
            "reason": self.reason,
            "crop_count": self.crop_count,
            "flagged_boxes": list(self.flagged_boxes),
            "debit_sum": self.debit_sum,
            "credit_sum": self.credit_sum,
            "debit_minus_credit": self.debit_minus_credit,
            "printed_grand_total": self.printed_grand_total,
            "debit_minus_printed": self.debit_minus_printed,
            "credit_minus_printed": self.credit_minus_printed,
            "repair_attempts": list(self.repair_attempts),
            "rejection_reason": self.rejection_reason,
        }


class Stage4RepairError(ValueError):
    """Raised when Stage 4 fails closed, carrying structured diagnostics."""

    def __init__(self, failure_record: Stage4FailureRecord) -> None:
        self.failure_record = failure_record
        self.layer = failure_record.layer
        self.nature = failure_record.nature
        self.reason = failure_record.reason
        self.stage = failure_record.stage
        self.crop_count = failure_record.crop_count
        super().__init__(
            f"Stage 4 ingestion rejected ({failure_record.layer}/{failure_record.nature}, "
            f"crops={failure_record.crop_count}/{MAX_CROPS_PER_FILE}): {failure_record.rejection_reason} "
            f"[debit_sum={failure_record.debit_sum}, credit_sum={failure_record.credit_sum}]"
        )

    def to_dict(self) -> dict[str, object]:
        return self.failure_record.to_dict()


def _box_residual(box: FlaggedBox) -> Decimal:
    return box.residual if box.residual is not None else Decimal("0")


def rank_flagged_boxes(boxes: Sequence[FlaggedBox]) -> tuple[FlaggedBox, ...]:
    """Rank FlaggedBoxes by largest Grand-Total/subtotal residual, then repair priority.

    The dominant tie-out gap is explained by the box with the largest residual, so the
    crop budget must spend its first crops there instead of on arbitrary row order. Kind
    priority, OCR confidence, page, and row stay as deterministic tie-breakers.
    """
    return tuple(
        sorted(
            boxes,
            key=lambda box: (
                -_box_residual(box),
                _FLAG_RANK_TIER.get(box.kind, 5),
                float(box.conf),
                box.page_number,
                box.row_index,
            ),
        )
    )


def _is_mandatory_blocker(box: FlaggedBox, report: Stage3FlagReport) -> bool:
    """Return True for proven data-loss boxes that the crop budget must cover.

    Unparseable cells, missing sides, straddles, and broken Grand Total anchors are
    proven defects. A low-confidence cell is a suspect that ranking still prioritizes
    (lowest confidence first), but it does not by itself exceed the crop budget check.
    """
    if box.kind in _MANDATORY_BLOCKER_KINDS:
        return True
    if box.kind == "grand_total":
        printed = report.printed_grand_total
        if printed is None or printed[0] != printed[1]:
            return True
    return False


def _mandatory_blocker_rows(report: Stage3FlagReport) -> set[tuple[int, int]]:
    return {
        (box.page_number, box.row_index)
        for box in report.flagged_boxes
        if _is_mandatory_blocker(box, report)
    }


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key in Stage 4 Vision response: {key!r}")
        result[key] = value
    return result


def _load_page_image(
    geometry: DocumentGeometry,
    page: PageGeometry,
    *,
    page_images: Mapping[int, Image.Image] | None,
    rendered_cache: dict[int, Image.Image],
) -> Image.Image:
    if page.page_number in rendered_cache:
        return rendered_cache[page.page_number]
    if page_images is not None and page.page_number in page_images:
        img = page_images[page.page_number]
        rendered_cache[page.page_number] = img
        return img
    if not geometry.source_path:
        raise ValueError("Source PDF path is unavailable for Stage 4 crop rendering")
    pdf_path = Path(geometry.source_path)
    if not pdf_path.is_file() or pdf_path.suffix.lower() != ".pdf":
        raise ValueError(f"Stage 4 Vision crop requires an existing PDF file, got {geometry.source_path!r}")

    if page.source_kind == "scanned":
        dpi = page.dpi or DEFAULT_SCANNED_DPI
        pdftoppm = shutil.which("pdftoppm")
        if pdftoppm is not None:
            with TemporaryDirectory() as temp_dir:
                prefix = Path(temp_dir) / f"crop-src-{page.page_number}"
                subprocess.run(
                    [
                        pdftoppm,
                        "-r",
                        str(dpi),
                        "-png",
                        "-f",
                        str(page.page_number),
                        "-l",
                        str(page.page_number),
                        str(pdf_path.resolve()),
                        str(prefix),
                    ],
                    check=True,
                    capture_output=True,
                )
                rendered = sorted(Path(temp_dir).glob(f"crop-src-{page.page_number}-*.png"))
                if not rendered:
                    raise ValueError(f"Poppler rendered no PNG image for page {page.page_number}")
                with Image.open(rendered[0]) as raw_img:
                    cleaned, _ = remove_color_ink_stamps(raw_img)
                    img = cleaned.copy()
                    rendered_cache[page.page_number] = img
                    return img

    render_dpi = (page.dpi or DEFAULT_SCANNED_DPI) if page.source_kind == "scanned" else DEFAULT_DIGITAL_CROP_DPI
    with pymupdf.open(pdf_path) as doc:
        if page.page_number < 1 or page.page_number > len(doc):
            raise ValueError(f"Page {page.page_number} out of bounds for {pdf_path.name}")
        pix = doc[page.page_number - 1].get_pixmap(dpi=render_dpi)
        mode = "RGBA" if pix.alpha else ("RGB" if pix.n >= 3 else "L")
        raw_img = Image.frombytes(mode, (pix.width, pix.height), pix.samples)
        if page.source_kind == "scanned":
            cleaned, _ = remove_color_ink_stamps(raw_img)
            img = cleaned
        else:
            img = raw_img.convert("RGB")
    rendered_cache[page.page_number] = img
    return img


def _clamp_pixel_box(
    coords: tuple[float, float, float, float],
    *,
    scale_x: float,
    scale_y: float,
    img_w: int,
    img_h: int,
) -> tuple[int, int, int, int]:
    x0 = max(0, min(img_w - 1, int(round(coords[0] * scale_x))))
    y0 = max(0, min(img_h - 1, int(round(coords[1] * scale_y))))
    x1 = max(x0 + 1, min(img_w, int(round(coords[2] * scale_x))))
    y1 = max(y0 + 1, min(img_h, int(round(coords[3] * scale_y))))
    return (x0, y0, x1, y1)


def _find_header_rows_for_crop(
    geometry: DocumentGeometry,
    schema: ColumnSchema,
    target_page: PageGeometry,
) -> tuple[PageGeometry, tuple[GeoRow, ...]]:
    page_map = {p.page_number: p for p in geometry.pages}
    if schema.header_rows:
        by_page: dict[int, list[GeoRow]] = {}
        for pnum, ridx in schema.header_rows:
            pg = page_map.get(pnum)
            if pg is None:
                continue
            row = next((r for r in pg.rows if r.row_index == ridx), None)
            if row is not None:
                by_page.setdefault(pnum, []).append(row)
        if target_page.page_number in by_page:
            return target_page, tuple(by_page[target_page.page_number])
        for pnum in sorted(by_page):
            return page_map[pnum], tuple(by_page[pnum])
    start_page = page_map.get(schema.table_start[0])
    if start_page is not None:
        prior = [r for r in start_page.rows if r.row_index < schema.table_start[1]]
        if prior:
            return start_page, tuple(prior[-2:])
    return target_page, ()


def render_flagged_box_crop(
    geometry: DocumentGeometry,
    schema: ColumnSchema,
    box: FlaggedBox,
    *,
    page_images: Mapping[int, Image.Image] | None = None,
    _rendered_cache: dict[int, Image.Image] | None = None,
) -> bytes:
    """Render a tight PNG strip for one FlaggedBox plus an aligned column-header strip."""
    page_map = {p.page_number: p for p in geometry.pages}
    page = page_map.get(box.page_number)
    if page is None:
        raise ValueError(f"Page {box.page_number} missing from DocumentGeometry")

    cache = _rendered_cache if _rendered_cache is not None else {}
    page_img = _load_page_image(geometry, page, page_images=page_images, rendered_cache=cache)
    img_w, img_h = page_img.size
    scale_x = img_w / max(1.0, float(page.width))
    scale_y = img_h / max(1.0, float(page.height))

    col_bounds = list(schema.columns.values())
    table_x0 = min([box.bbox[0], *(iv[0] for iv in col_bounds)])
    table_x1 = max([box.bbox[2], *(iv[1] for iv in col_bounds)])
    pad_x = max(8.0, 0.02 * float(page.width))
    crop_x0 = max(0.0, table_x0 - pad_x)
    crop_x1 = min(float(page.width), table_x1 + pad_x)

    row_h = max(6.0, box.bbox[3] - box.bbox[1])
    pad_y = min(max(3.0, 0.45 * row_h), max(4.0, 0.08 * float(page.height)))
    row_y0 = max(0.0, box.bbox[1] - pad_y)
    row_y1 = min(float(page.height), box.bbox[3] + pad_y)

    # Ensure the row strip never expands into a full-page image.
    max_row_span = max(12.0, 0.25 * float(page.height))
    if row_y1 - row_y0 > max_row_span:
        mid_y = (box.bbox[1] + box.bbox[3]) / 2.0
        row_y0 = max(0.0, mid_y - max_row_span / 2.0)
        row_y1 = min(float(page.height), mid_y + max_row_span / 2.0)

    row_px = _clamp_pixel_box((crop_x0, row_y0, crop_x1, row_y1), scale_x=scale_x, scale_y=scale_y, img_w=img_w, img_h=img_h)
    row_strip = page_img.crop(row_px).convert("RGB")

    hdr_page, hdr_rows = _find_header_rows_for_crop(geometry, schema, page)
    strips: list[Image.Image] = []
    if hdr_rows:
        hdr_img = _load_page_image(geometry, hdr_page, page_images=page_images, rendered_cache=cache)
        h_w, h_h = hdr_img.size
        h_sx = h_w / max(1.0, float(hdr_page.width))
        h_sy = h_h / max(1.0, float(hdr_page.height))
        raw_hy0 = min(r.bbox[1] for r in hdr_rows)
        raw_hy1 = max(r.bbox[3] for r in hdr_rows)
        if raw_hy1 - raw_hy0 > 0.15 * float(hdr_page.height):
            raise ValueError("Column header region is too large for a surgical crop")
        hdr_span = max(6.0, raw_hy1 - raw_hy0)
        pad_hdr = min(max(3.0, 0.25 * hdr_span), max(4.0, 0.06 * float(hdr_page.height)))
        hy0 = max(0.0, raw_hy0 - pad_hdr)
        hy1 = min(float(hdr_page.height), raw_hy1 + pad_hdr)
        hdr_px = _clamp_pixel_box((crop_x0, hy0, crop_x1, hy1), scale_x=h_sx, scale_y=h_sy, img_w=h_w, img_h=h_h)
        hdr_strip = hdr_img.crop(hdr_px).convert("RGB")
        if hdr_strip.width != row_strip.width:
            hdr_strip = hdr_strip.resize((row_strip.width, hdr_strip.height), Image.Resampling.BILINEAR)
        strips.append(hdr_strip)

    if strips:
        sep_h = 4
        canvas = Image.new("RGB", (row_strip.width, strips[0].height + sep_h + row_strip.height), (255, 255, 255))
        canvas.paste(strips[0], (0, 0))
        draw = ImageDraw.Draw(canvas)
        draw.rectangle((0, strips[0].height, row_strip.width, strips[0].height + sep_h - 1), fill=(40, 40, 40))
        canvas.paste(row_strip, (0, strips[0].height + sep_h))
        composite = canvas
    else:
        composite = row_strip

    buf = BytesIO()
    composite.save(buf, format="PNG")
    return buf.getvalue()


def _allowed_crop_keys(box: FlaggedBox, schema: ColumnSchema) -> set[str]:
    allowed: set[str] = set()
    if box.kind != "grand_total":
        allowed.add("particulars")
        if schema.is_t_account:
            allowed.add("credit_particulars")
    if schema.layout in {"closing_pair", "adjusted_derived"}:
        allowed.update({"closing_dr", "closing_cr"})
        if schema.layout == "adjusted_derived" and box.kind != "grand_total":
            for role in ("unadjusted_dr", "unadjusted_cr", "adjustment_dr", "adjustment_cr"):
                if getattr(schema, role, None) is not None:
                    allowed.add(role)
    else:
        allowed.add("closing_signed")
    return allowed


def _build_crop_prompt(box: FlaggedBox, schema: ColumnSchema, allowed_keys: set[str]) -> str:
    cols_desc = ", ".join(sorted(allowed_keys))
    if box.kind == "grand_total":
        task = (
            "Read ONLY the printed Grand Total / Total closing figures on the bottom strip. "
            "Use the header strip above strictly for column alignment. Never compute sums from lines."
        )
    else:
        task = (
            f"Read ONLY the single flagged Trial Balance row below the dark divider "
            f"(row {box.row_index} on page {box.page_number}, reason: {box.reason}). "
            "Use the column-header strip above strictly to verify column alignment. "
            "Leave blank closing cells as null; never shift amounts across columns."
        )
    if schema.layout == "signed_closing":
        amt_fmt = 'Preserve exact Dr/Cr suffix on closing_signed (e.g. "7000000.00 Cr") or null if blank.'
    else:
        amt_fmt = (
            'Return every monetary value as a plain decimal string (or Indian commas without currency symbols), '
            'e.g. "1079888.32", or null if blank. Never use floats, scientific notation, or balancing plugs.'
        )
    return (
        f"{task}\n{amt_fmt}\n"
        f"Return ONE JSON object containing only relevant keys from [{cols_desc}] "
        f'(and optionally "page_number": {box.page_number}, "row_index": {box.row_index}).'
    )


def _validate_crop_response(
    content: str | Mapping[str, object],
    *,
    box: FlaggedBox,
    schema: ColumnSchema,
) -> tuple[dict[str, str], dict[str, object]]:
    if isinstance(content, str):
        try:
            payload = decode_json_response(content, object_pairs_hook=_unique_json_object)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Stage 4 Vision returned invalid JSON: {exc}") from exc
    elif isinstance(content, Mapping):
        payload = dict(content)
    else:
        raise ValueError("Stage 4 Vision payload must be a JSON object")

    if not isinstance(payload, dict) or not payload:
        raise ValueError("Stage 4 Vision response must be a non-empty JSON object")

    if "page_number" in payload:
        pn = payload["page_number"]
        if isinstance(pn, bool) or not isinstance(pn, int) or pn != box.page_number:
            raise ValueError(f"Out-of-scope page_number {pn!r}; expected {box.page_number}")
    if "row_index" in payload:
        ri = payload["row_index"]
        if isinstance(ri, bool) or not isinstance(ri, int) or ri != box.row_index:
            raise ValueError(f"Out-of-scope row_index {ri!r}; expected {box.row_index}")

    allowed_keys = _allowed_crop_keys(box, schema)
    extra_keys = set(payload.keys()) - allowed_keys - {"page_number", "row_index"}
    if extra_keys:
        raise ValueError(f"Stage 4 Vision returned out-of-scope keys: {sorted(extra_keys)}")

    value_keys = [k for k in payload if k in allowed_keys]
    if not value_keys:
        raise ValueError("Stage 4 Vision response omitted all target column fields")

    patches: dict[str, str] = {}
    for key in value_keys:
        raw_val = payload[key]
        if key in {"particulars", "credit_particulars"}:
            if raw_val is None:
                continue
            if not isinstance(raw_val, str) or not raw_val.strip():
                raise ValueError(f"Stage 4 {key!r} must be null or a non-empty string")
            cleaned_label = " ".join(raw_val.split())
            reject_opening_difference(cleaned_label)
            patches[key] = cleaned_label
            continue

        if isinstance(raw_val, (bool, int, float)) or (raw_val is not None and not isinstance(raw_val, str)):
            raise ValueError(f"Stage 4 {key!r} must be a Decimal string or null, got {type(raw_val).__name__}")

        if raw_val is None or raw_val.strip().lower() in {"", "-", "—", "–"}:
            patches[key] = ""
            continue

        expected_side: Literal["dr", "cr"] | None = None
        if key.endswith("_dr"):
            expected_side = "dr"
        elif key.endswith("_cr"):
            expected_side = "cr"
        require_side = schema.layout == "signed_closing" and key == "closing_signed"
        try:
            parse_stage3_amount(raw_val, expected_side=expected_side, require_side_for_signed=require_side)
        except (AmountParseError, TypeError) as exc:
            raise ValueError(f"Invalid Stage 4 amount for {key!r}: {exc}") from exc
        patches[key] = raw_val.strip()

    if not patches:
        raise ValueError("Stage 4 Vision response produced no usable cell patches")
    return patches, payload


def _resolve_crop_cache_dir(cache_dir: str | Path | None) -> Path | None:
    if cache_dir is not None:
        return Path(cache_dir)
    env_dir = os.getenv("STAGE4_CROP_CACHE_DIR", "").strip()
    return Path(env_dir) if env_dir else None


def _crop_cache_key(png_bytes: bytes, box: FlaggedBox, schema: ColumnSchema) -> str:
    header = json.dumps({
        "layout": schema.layout, "columns": schema.columns, "t_account": schema.is_t_account,
        "page": box.page_number, "row": box.row_index, "kind": box.kind, "role": box.column_role,
    }, sort_keys=True)
    return sha256(header.encode("utf-8") + b"\n" + png_bytes).hexdigest()


def _load_crop_cache(
    key: str,
    *,
    cache: MutableMapping[str, object] | None,
    cache_dir: Path | None,
) -> Mapping[str, object] | str | None:
    if cache is not None and key in cache:
        entry = cache[key]
        if isinstance(entry, (Mapping, str)):
            return entry
        raise ValueError(f"Corrupt Stage 4 cache entry for {key}")
    if cache_dir is not None:
        path = cache_dir / f"{key}.json"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    return None


def _store_crop_cache(
    key: str,
    payload: dict[str, object],
    *,
    cache: MutableMapping[str, object] | None,
    cache_dir: Path | None,
) -> None:
    if cache is not None:
        cache[key] = payload
    if cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        path = cache_dir / f"{key}.json"
        path.write_text(json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _build_failure_record(
    report: Stage3FlagReport,
    *,
    layer: Literal["ingest", "ai", "engine", "export"],
    nature: Literal["deterministic_bug", "probabilistic_miss", "accounting_integrity"],
    crop_count: int,
    repair_attempts: Sequence[dict[str, object]],
    rejection_reason: str,
) -> Stage4FailureRecord:
    printed = (
        {"debit": str(report.printed_grand_total[0]), "credit": str(report.printed_grand_total[1])}
        if report.printed_grand_total is not None
        else None
    )
    serialized_boxes = tuple(
        {
            "page_number": box.page_number,
            "row_index": box.row_index,
            "bbox": [float(v) for v in box.bbox],
            "kind": box.kind,
            "reason": box.reason,
        }
        for box in report.flagged_boxes
    )
    return Stage4FailureRecord(
        source_doc_id=report.source_doc_id,
        stage="stage4",
        layer=layer,
        nature=nature,
        reason=rejection_reason,
        crop_count=crop_count,
        flagged_boxes=serialized_boxes,
        debit_sum=str(report.debit_sum),
        credit_sum=str(report.credit_sum),
        debit_minus_credit=str(report.debit_minus_credit),
        printed_grand_total=printed,
        debit_minus_printed=str(report.debit_minus_printed) if report.debit_minus_printed is not None else None,
        credit_minus_printed=str(report.credit_minus_printed) if report.credit_minus_printed is not None else None,
        repair_attempts=tuple(repair_attempts),
        rejection_reason=rejection_reason,
    )


def _write_failure_log(record: Stage4FailureRecord, failure_log_path: str | Path | None) -> None:
    target = failure_log_path or os.getenv("STAGE4_FAILURE_LOG", "").strip() or None
    if target is None:
        return
    path = Path(target)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(record.to_dict(), sort_keys=True, ensure_ascii=False) + "\n")


def _fail_closed(
    report: Stage3FlagReport,
    *,
    layer: Literal["ingest", "ai", "engine", "export"],
    nature: Literal["deterministic_bug", "probabilistic_miss", "accounting_integrity"],
    crop_count: int,
    repair_attempts: Sequence[dict[str, object]],
    rejection_reason: str,
    failure_log_path: str | Path | None = None,
) -> Stage4RepairError:
    record = _build_failure_record(
        report,
        layer=layer,
        nature=nature,
        crop_count=crop_count,
        repair_attempts=repair_attempts,
        rejection_reason=rejection_reason,
    )
    _write_failure_log(record, failure_log_path)
    return Stage4RepairError(record)


def repair_stage4(
    geometry: DocumentGeometry,
    schema: ColumnSchema,
    report: Stage3FlagReport,
    *,
    user_id: str | None = "system",
    entity_name: str | None = None,
    financial_year_start: date | None = None,
    financial_year_end: date | None = None,
    timestamp: datetime | None = None,
    allow_ai: bool = True,
    cache: MutableMapping[str, object] | None = None,
    cache_dir: str | Path | None = None,
    page_images: Mapping[int, Image.Image] | None = None,
    failure_log_path: str | Path | None = None,
) -> TrialBalance:
    """Repair Stage-3 FlaggedBoxes via <=5 surgical Vision crops and re-verify via Stage 3."""
    source_kind = geometry.pages[0].source_kind if geometry.pages else ""
    if source_kind == "excel":
        raise _fail_closed(
            report,
            layer="ingest",
            nature="deterministic_bug",
            crop_count=0,
            repair_attempts=(),
            rejection_reason=f"Spreadsheet Trial Balance failed exact Decimal tie-out: {report.rejection_reason}",
            failure_log_path=failure_log_path,
        )

    blocker_rows = _mandatory_blocker_rows(report)
    if len(blocker_rows) > MAX_CROPS_PER_FILE:
        raise _fail_closed(
            report,
            layer="ingest",
            nature="probabilistic_miss",
            crop_count=0,
            repair_attempts=(),
            rejection_reason=(
                f"Stage 3 flagged {len(blocker_rows)} mandatory blocker rows exceeding "
                f"MAX_CROPS_PER_FILE ({MAX_CROPS_PER_FILE}): {report.rejection_reason}"
            ),
            failure_log_path=failure_log_path,
        )

    resolved_cache_dir = _resolve_crop_cache_dir(cache_dir)
    rendered_cache: dict[int, Image.Image] = {}
    patches: dict[tuple[int, int, str], str] = {}
    visited_rows: set[tuple[int, int]] = set()
    repair_attempts: list[dict[str, object]] = []
    crop_count = 0
    current_report = report

    while crop_count < MAX_CROPS_PER_FILE:
        candidates = [
            box for box in rank_flagged_boxes(current_report.flagged_boxes)
            if (box.page_number, box.row_index) not in visited_rows
        ]
        if not candidates:
            break

        remaining_blockers = _mandatory_blocker_rows(current_report) - visited_rows
        remaining_budget = MAX_CROPS_PER_FILE - crop_count
        if len(remaining_blockers) > remaining_budget:
            raise _fail_closed(
                current_report,
                layer="ingest",
                nature="probabilistic_miss",
                crop_count=crop_count,
                repair_attempts=repair_attempts,
                rejection_reason=(
                    f"Remaining mandatory blockers ({len(remaining_blockers)}) exceed remaining crop budget "
                    f"({remaining_budget}/{MAX_CROPS_PER_FILE}): {current_report.rejection_reason}"
                ),
                failure_log_path=failure_log_path,
            )

        box = candidates[0]
        visited_rows.add((box.page_number, box.row_index))

        try:
            crop_png = render_flagged_box_crop(
                geometry,
                schema,
                box,
                page_images=page_images,
                _rendered_cache=rendered_cache,
            )
        except Exception as exc:
            raise _fail_closed(
                current_report,
                layer="ingest",
                nature="deterministic_bug",
                crop_count=crop_count,
                repair_attempts=repair_attempts,
                rejection_reason=f"Failed to render Stage 4 crop for ({box.page_number}, {box.row_index}): {exc}",
                failure_log_path=failure_log_path,
            ) from exc

        crop_count += 1
        crop_key = _crop_cache_key(crop_png, box, schema)
        try:
            cached = _load_crop_cache(crop_key, cache=cache, cache_dir=resolved_cache_dir)
        except (ValueError, OSError) as exc:
            raise _fail_closed(
                current_report, layer="ingest", nature="deterministic_bug",
                crop_count=crop_count, repair_attempts=repair_attempts,
                rejection_reason=f"Cannot read Stage 4 crop cache: {exc}",
                failure_log_path=failure_log_path,
            ) from exc
        allowed_keys = _allowed_crop_keys(box, schema)

        if cached is None and not allow_ai:
            raise _fail_closed(
                current_report,
                layer="ingest",
                nature="deterministic_bug",
                crop_count=crop_count,
                repair_attempts=repair_attempts,
                rejection_reason=f"Stage 3 tie-out failed and Stage 4 Vision repair is disabled: {current_report.rejection_reason}",
                failure_log_path=failure_log_path,
            )

        if cached is not None:
            try:
                row_patches, _ = _validate_crop_response(cached, box=box, schema=schema)
            except OpeningDifferenceError:
                raise
            except ValueError as exc:
                repair_attempts.append({
                    "attempt": crop_count,
                    "page_number": box.page_number,
                    "row_index": box.row_index,
                    "kind": box.kind,
                    "column_role": box.column_role,
                    "cache_hit": True,
                    "status": "rejected",
                    "error": str(exc),
                })
                raise _fail_closed(
                    current_report,
                    layer="ai",
                    nature="probabilistic_miss",
                    crop_count=crop_count,
                    repair_attempts=repair_attempts,
                    rejection_reason=str(exc),
                    failure_log_path=failure_log_path,
                ) from exc
            cache_hit = True
        else:
            cache_hit = False
            prompt = _build_crop_prompt(box, schema, allowed_keys)
            data_url = "data:image/png;base64," + b64encode(crop_png).decode("ascii")
            holder: list[tuple[dict[str, str], dict[str, object]]] = []

            def validate_crop(content: str, *, _box: FlaggedBox = box, _holder: list[tuple[dict[str, str], dict[str, object]]] = holder) -> None:
                _holder.append(_validate_crop_response(content, box=_box, schema=schema))

            try:
                ai_resp = call_ai(
                    [
                        {
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": data_url}},
                            ],
                        }
                    ],
                    user_id=user_id,
                    source_doc_id=current_report.source_doc_id,
                    feature=STAGE4_AI_FEATURE,
                    validate_response=validate_crop,
                    response_format={"type": "json_object"},
                    max_output_tokens=1024,
                )
                if not holder:
                    holder.append(_validate_crop_response(ai_resp.content, box=box, schema=schema))
            except OpeningDifferenceError:
                raise
            except (AIGatewayError, ValueError, TypeError) as exc:
                if type(exc).__name__ == "BudgetStop":
                    raise
                repair_attempts.append({
                    "attempt": crop_count,
                    "page_number": box.page_number,
                    "row_index": box.row_index,
                    "kind": box.kind,
                    "column_role": box.column_role,
                    "cache_hit": False,
                    "status": "rejected",
                    "error": str(exc),
                })
                raise _fail_closed(
                    current_report,
                    layer="ai",
                    nature="probabilistic_miss",
                    crop_count=crop_count,
                    repair_attempts=repair_attempts,
                    rejection_reason=str(exc),
                    failure_log_path=failure_log_path,
                ) from exc

            row_patches, validated_payload = holder[0]
            _store_crop_cache(crop_key, validated_payload, cache=cache, cache_dir=resolved_cache_dir)

        for col_role, patched_text in row_patches.items():
            patches[(box.page_number, box.row_index, col_role)] = patched_text
        repair_attempts.append({
            "attempt": crop_count,
            "page_number": box.page_number,
            "row_index": box.row_index,
            "kind": box.kind,
            "column_role": box.column_role,
            "cache_hit": cache_hit,
            "status": "applied",
            "patches": dict(row_patches),
        })

        reverified = reconcile_stage3(
            geometry,
            schema,
            source_doc_id=current_report.source_doc_id,
            entity_name=entity_name,
            financial_year_start=financial_year_start,
            financial_year_end=financial_year_end,
            timestamp=timestamp,
            cell_patches=patches,
        )
        if isinstance(reverified, TrialBalance):
            return reverified
        current_report = reverified

    final_reason = (
        f"Stage 3 tie-out failed after {crop_count}/{MAX_CROPS_PER_FILE} Stage 4 Vision crop(s): "
        f"{current_report.rejection_reason}"
    )
    raise _fail_closed(
        current_report,
        layer="ingest",
        nature="probabilistic_miss",
        crop_count=crop_count,
        repair_attempts=repair_attempts,
        rejection_reason=final_reason,
        failure_log_path=failure_log_path,
    )


VISUAL_FALLBACK_MAX_PAGES = 10
VISUAL_FALLBACK_MAX_OUTPUT_TOKENS = 8192
VISUAL_FALLBACK_DPI = 150


def _parse_iso_date(raw: object) -> date | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return date.fromisoformat(raw.strip()[:10])
    except ValueError:
        return None


_VISUAL_DASH_CHARS = frozenset({"-", "–", "—"})
_VISUAL_FALLBACK_FAILURE_KEY = "visual_pdf_fallback_failure"
_VISUAL_FAILURE_DETAIL_KEYS = ("actual_pages", "max_pages", "line_count", "sum_dr", "sum_cr", "diff")


def _is_blank_amount_cell(value: object) -> bool:
    """Return True for JSON null, blank, or dash-only amount placeholders."""
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    return not stripped or all(ch in _VISUAL_DASH_CHARS for ch in stripped)


def _parse_visual_amount_cell(value: object) -> Decimal:
    """Parse a JSON amount cell, normalizing null/blank/dash placeholders to Decimal("0").

    parse_stage3_amount is checked first and stays the authority for every other
    cell: it validates currency symbols, Indian grouping, Dr/Cr tags, and exact
    Decimal parsing.
    """
    try:
        parsed, _ = parse_stage3_amount(value)
    except (AmountParseError, TypeError):
        if _is_blank_amount_cell(value):
            return Decimal("0")
        raise
    return parsed


def _record_visual_fallback_failure(
    inference_metadata: dict[str, object] | None,
    reason: str,
    **details: object,
) -> None:
    """Record the exact Tier-2 visual fallback failure on inference_metadata."""
    if inference_metadata is None:
        return
    entry: dict[str, object] = {"reason": reason}
    entry.update(details)
    inference_metadata[_VISUAL_FALLBACK_FAILURE_KEY] = entry


def _visual_fallback_failure_entry(inference_metadata: dict[str, object] | None) -> dict[str, object] | None:
    if not isinstance(inference_metadata, dict):
        return None
    entry = inference_metadata.get(_VISUAL_FALLBACK_FAILURE_KEY)
    return entry if isinstance(entry, dict) else None


def _visual_fallback_failure_text(inference_metadata: dict[str, object] | None) -> str:
    """Render the surfaced Tier-2 failure reason and its exact details."""
    entry = _visual_fallback_failure_entry(inference_metadata)
    if entry is None:
        return ""
    reason = str(entry.get("reason", "unknown"))
    details = [f"{key}={entry[key]}" for key in _VISUAL_FAILURE_DETAIL_KEYS if key in entry]
    if not details:
        return reason
    return f"{reason} ({'; '.join(details)})"


def _visual_fallback_rejection_detail(inference_metadata: dict[str, object] | None) -> str:
    text = _visual_fallback_failure_text(inference_metadata)
    if not text:
        return ""
    return f" visual_pdf_fallback failure: {text}"


def _visual_pdf_fallback(
    target: Path,
    *,
    source_doc_id: str,
    entity_name: str | None,
    financial_year_start: date | None,
    financial_year_end: date | None,
    timestamp: datetime | None,
    user_id: str | None,
    inference_metadata: dict[str, object] | None,
) -> TrialBalance | None:
    """Universal Tier-2 visual PDF extraction verified by exact Decimal Dr == Cr tie-out."""
    try:
        doc = pymupdf.open(str(target))
    except Exception:
        _record_visual_fallback_failure(inference_metadata, "ai_or_json_error")
        return None
    try:
        page_count = len(doc)
        if page_count == 0 or page_count > VISUAL_FALLBACK_MAX_PAGES:
            _record_visual_fallback_failure(
                inference_metadata,
                "max_pages",
                actual_pages=page_count,
                max_pages=VISUAL_FALLBACK_MAX_PAGES,
            )
            return None
        content_parts: list[dict[str, object]] = [
            {
                "type": "text",
                "text": (
                    "Extract the closing Trial Balance from these PDF pages as one strict JSON object with keys: "
                    "entity_name (string or null), financial_year_start (YYYY-MM-DD or null), "
                    "financial_year_end (YYYY-MM-DD or null), opening_difference (decimal string, '0' if none), "
                    "and lines (array of {account_name, debit, credit}). "
                    "Rules: (1) Include ONLY leaf ledger accounts—exclude parent group subtotals, Carried Over, "
                    "Brought Forward, and Grand Total rows. (2) Use exact printed closing balances as non-negative "
                    "decimal strings without commas ('0' for the empty side). (3) If a single Closing column uses "
                    "Dr/Cr or unsigned Tally layout, place each leaf balance on its correct debit or credit side. "
                    "(4) If a non-zero Difference in Opening Balances row is printed, put its amount in "
                    "opening_difference and do not invent plug lines. (5) Never fabricate or alter numbers."
                ),
            }
        ]
        scale = VISUAL_FALLBACK_DPI / 72.0
        matrix = pymupdf.Matrix(scale, scale)
        for page_index in range(page_count):
            pix = doc[page_index].get_pixmap(matrix=matrix, alpha=False)
            png_bytes = pix.tobytes("png")
            b64 = b64encode(png_bytes).decode("ascii")
            content_parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64}"},
            })
    finally:
        doc.close()

    try:
        response = call_ai(
            [{"role": "user", "content": content_parts}],
            user_id=user_id,
            source_doc_id=source_doc_id,
            feature=STAGE4_AI_FEATURE,
            max_output_tokens=VISUAL_FALLBACK_MAX_OUTPUT_TOKENS,
            response_format={"type": "json_object"},
        )
        payload = decode_json_response(response.content)
    except (AIGatewayError, ValueError):
        _record_visual_fallback_failure(inference_metadata, "ai_or_json_error")
        return None

    if not isinstance(payload, dict):
        _record_visual_fallback_failure(inference_metadata, "ai_or_json_error")
        return None
    raw_open_diff = payload.get("opening_difference", "0")
    try:
        open_diff = _parse_visual_amount_cell(raw_open_diff)
    except (AmountParseError, TypeError):
        _record_visual_fallback_failure(inference_metadata, "amount_parse_error")
        return None
    if open_diff != Decimal("0"):
        raise OpeningDifferenceError(f"Difference in opening balances detected: {open_diff}")

    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines:
        _record_visual_fallback_failure(inference_metadata, "ai_or_json_error")
        return None

    resolved_ts = timestamp or datetime.now(timezone.utc)
    if resolved_ts.tzinfo is None or resolved_ts.utcoffset() is None:
        resolved_ts = resolved_ts.replace(tzinfo=timezone.utc)

    parsed_lines: list[LedgerAccountLine] = []
    for item in raw_lines:
        if not isinstance(item, dict):
            _record_visual_fallback_failure(inference_metadata, "ai_or_json_error")
            return None
        name = str(item.get("account_name") or "").strip()
        if not name:
            continue
        try:
            dr = _parse_visual_amount_cell(item.get("debit", "0"))
            cr = _parse_visual_amount_cell(item.get("credit", "0"))
        except (AmountParseError, TypeError):
            _record_visual_fallback_failure(inference_metadata, "amount_parse_error")
            return None
        if dr == Decimal("0") and cr == Decimal("0"):
            continue
        if dr < Decimal("0") or cr < Decimal("0"):
            _record_visual_fallback_failure(inference_metadata, "amount_parse_error")
            return None
        reject_opening_difference(name)
        parsed_lines.append(
            LedgerAccountLine(
                account_name=name,
                current_year_debit=dr,
                current_year_credit=cr,
                source_doc_id=source_doc_id,
                timestamp=resolved_ts,
            )
        )

    if not parsed_lines:
        _record_visual_fallback_failure(inference_metadata, "ai_or_json_error")
        return None

    fy_start = financial_year_start or _parse_iso_date(payload.get("financial_year_start"))
    fy_end = financial_year_end or _parse_iso_date(payload.get("financial_year_end"))
    if fy_start is None or fy_end is None or fy_end < fy_start:
        today = date.today()
        start_year = today.year if today.month >= 4 else today.year - 1
        fy_start = date(start_year, 4, 1)
        fy_end = date(start_year + 1, 3, 31)
        if inference_metadata is not None:
            inference_metadata["fy_assumed"] = True

    resolved_entity = (
        (entity_name or "").strip()
        or (str(payload.get("entity_name") or "").strip())
        or target.stem
        or source_doc_id
    )
    sum_dr = sum((line.current_year_debit for line in parsed_lines), Decimal("0"))
    sum_cr = sum((line.current_year_credit for line in parsed_lines), Decimal("0"))
    diff = sum_dr - sum_cr
    try:
        return TrialBalance(
            header=TrialBalanceHeader(
                entity_name=resolved_entity,
                financial_year_start=fy_start,
                financial_year_end=fy_end,
            ),
            lines=tuple(parsed_lines),
        )
    except ValueError:
        if diff != Decimal("0"):
            _record_visual_fallback_failure(
                inference_metadata,
                "tie_out_failed",
                line_count=len(parsed_lines),
                sum_dr=sum_dr,
                sum_cr=sum_cr,
                diff=diff,
            )
        else:
            _record_visual_fallback_failure(
                inference_metadata,
                "trial_balance_invalid",
                line_count=len(parsed_lines),
                sum_dr=sum_dr,
                sum_cr=sum_cr,
                diff=diff,
            )
        return None


def _slice_geometry_to_pages(geometry: DocumentGeometry, page_numbers: Sequence[int]) -> DocumentGeometry:
    """Restrict a DocumentGeometry to a specific Stage A segment's 1-indexed pages."""
    keep = set(page_numbers)
    selected = tuple(page for page in geometry.pages if page.page_number in keep)
    if not selected:
        return geometry
    return DocumentGeometry(source_path=geometry.source_path, pages=selected)


def _is_mock_ai_active() -> bool:
    policy = active_call_policy()
    if policy is not None:
        return bool(policy.mock)
    return os.getenv("AI_PROVIDER", "live").strip().lower() == "mock"


def _stage_ab_fail_closed(
    *,
    source_doc_id: str,
    entity_name: str,
    fy_start: date | None,
    fy_end: date | None,
    rejection_reason: str,
    layer: Literal["deterministic", "ai"] = "ai",
    nature: Literal["deterministic_bug", "probabilistic_miss", "accounting_integrity"] = "probabilistic_miss",
    debit_sum: Decimal | None = Decimal("0"),
    credit_sum: Decimal | None = Decimal("0"),
    printed_grand_total: tuple[Decimal, Decimal] | None = None,
    failure_log_path: str | Path | None = None,
) -> Stage4RepairError:
    dr_val = debit_sum if debit_sum is not None else Decimal("0")
    cr_val = credit_sum if credit_sum is not None else Decimal("0")
    report = Stage3FlagReport(
        source_doc_id=source_doc_id,
        debit_sum=dr_val,
        credit_sum=cr_val,
        debit_minus_credit=dr_val - cr_val,
        printed_grand_total=printed_grand_total,
        debit_minus_printed=(dr_val - printed_grand_total[0]) if printed_grand_total is not None else None,
        credit_minus_printed=(cr_val - printed_grand_total[1]) if printed_grand_total is not None else None,
        residual=abs(dr_val - cr_val),
        flagged_boxes=(),
        candidate_lines=(),
        table_end=None,
        rejection_reason=rejection_reason,
        entity_name=entity_name,
        fy_start=fy_start,
        fy_end=fy_end,
    )
    return _fail_closed(
        report,
        layer=layer,
        nature=nature,
        crop_count=0,
        repair_attempts=(),
        rejection_reason=rejection_reason,
        failure_log_path=failure_log_path,
    )


def _digital_control_review(report: Stage3FlagReport) -> dict[str, object]:
    """Keep the Stage 3 leaf set and source pages, with the footer outside the ledger."""
    assert report.printed_grand_total and report.table_end
    rows = tuple(
        ExtractedRow(
            line.account_name, page_number=page,
            closing_dr=str(line.current_year_debit), closing_cr=str(line.current_year_credit),
        )
        for line, (page, _) in zip(report.candidate_lines, report.candidate_positions, strict=True)
    )
    total = ExtractedRow("Grand Total", page_number=report.table_end[0], row_kind="grand_total")
    return build_review_draft(
        ExtractedTable(rows=(*rows, total)),
        error=StageBSolverError(
            report.rejection_reason, debit_sum=report.debit_sum, credit_sum=report.credit_sum,
            printed_grand_total=report.printed_grand_total,
        ),
        entity_name=report.entity_name, fy_start=report.fy_start, fy_end=report.fy_end,
    )


def _default_stage_b_extractor() -> str:
    """Choose Stage B's primary extractor: explicit override, Datalab if keyed, else auto."""
    configured = os.getenv("STAGE_B_EXTRACTOR", "").strip()
    if configured:
        return configured
    if os.getenv("DATALAB_API_KEY", "").strip():
        return "datalab-auto"
    return "auto"


def _fallback_extractor(primary: str) -> str | None:
    """Resolve a distinct Tier 2 for both extraction and reconciliation failures."""
    configured = os.getenv("STAGE_B_FALLBACK_EXTRACTOR", "auto").strip().lower()
    if configured != "auto":
        if configured in {"", "none", "off", "false", "0", primary.strip().lower()}:
            return None
        return configured
    if primary.strip().lower() == "datalab-auto":
        return None  # Already has a solver-gated second tier.
    if not is_llamaparse_extractor(primary) and os.getenv("LLAMA_CLOUD_API_KEY", "").strip():
        return "llamaparse-agentic"
    return None


def _review_gap(error: StageBSolverError) -> Decimal:
    """Rank failed reads for review only. Include the printed controls even when Dr == Cr."""
    dr, cr = error.debit_sum, error.credit_sum
    if dr is None or cr is None:
        return Decimal("Infinity")
    if error.printed_grand_total is None:
        return abs(dr - cr)
    gt_dr, gt_cr = error.printed_grand_total
    return max(abs(dr - cr), abs(dr - gt_dr), abs(cr - gt_cr))


def _try_rsi_loop1(
    table: ExtractedTable,
    error: StageBSolverError,
    *,
    source_doc_id: str,
    entity_name: str | None,
    financial_year_start: date | None,
    financial_year_end: date | None,
    timestamp: datetime | None,
    user_id: str | None,
    modality: str,
    inference_metadata: dict[str, object] | None,
) -> TrialBalance | None:
    """Silently attempt read-only Loop 1 structural repair after Stage B failure.

    Returns the balanced ``TrialBalance`` only when Loop 1 proves an exact
    Rs.0.00 tie-out; any failure (including hard integrity blocks, which
    Loop 1 never overrides) returns ``None`` so the existing CA review flow
    is preserved unchanged.
    """
    try:
        raw_budget = os.getenv("RSI_LOOP1_BUDGET_INR", "").strip()
        budget = Decimal(raw_budget) if raw_budget else Decimal("2")
        if not budget.is_finite() or budget < 0:
            budget = Decimal("2")
        queue_env = os.getenv("RSI_FAILURE_QUEUE", "").strip()
        result = propose_structural_repair(
            table,
            error=error,
            source_doc_id=source_doc_id,
            user_id=user_id or "system",
            budget_inr=budget,
            queue_path=Path(queue_env) if queue_env else None,
            doc_type="trial_balance",
            modality=modality,
        )
    except Exception:  # noqa: BLE001 - Loop 1 must never break the CA review flow
        return None
    if inference_metadata is not None:
        inference_metadata["rsi_loop1"] = {
            "attempted": True,
            "resolved": bool(result.resolved),
            "proof_verified": bool(result.proof_verified),
            "action": result.action,
        }
    if not result.resolved or result.table is None:
        return None
    try:
        return solve_extracted_table(
            result.table,
            source_doc_id=source_doc_id,
            entity_name=entity_name,
            financial_year_start=financial_year_start,
            financial_year_end=financial_year_end,
            timestamp=timestamp,
        )
    except Exception:  # noqa: BLE001 - re-verification failure fails closed to CA review
        return None


def _ingest_pdf_stage_ab(
    target: Path,
    *,
    resolved_doc_id: str,
    entity_name: str | None,
    financial_year_start: date | None,
    financial_year_end: date | None,
    timestamp: datetime | None,
    user_id: str | None,
    dpi: int,
    schema_cache: MutableMapping[str, object] | None,
    schema_cache_dir: str | Path | None,
    allow_ai: bool,
    failure_log_path: str | Path | None,
    inference_metadata: dict[str, object] | None,
) -> TrialBalance | None:
    """Run deterministic Stage A triage -> ₹0 digital fast-path or Stage B Vision + Solver.

    Returns ``None`` only when Stage A finds no TB segments (e.g. blank/synthetic test
    fixtures) or when running in offline mock mode so legacy mock tests remain untouched.
    """
    triage = triage_pdf(target)
    if inference_metadata is not None:
        inference_metadata["stage_a"] = {
            "total_pages": triage.total_pages,
            "multi_tb_kind": triage.multi_tb_kind,
            "segment_count": len(triage.segments),
            "primary_index": triage.primary_index,
            "segments": [
                {
                    "segment_index": seg.segment_index,
                    "page_numbers": list(seg.page_numbers),
                    "entity_hint": seg.entity_hint,
                    "fy_start": seg.fy_start.isoformat() if seg.fy_start else None,
                    "fy_end": seg.fy_end.isoformat() if seg.fy_end else None,
                    "route": seg.route,
                    "starts_with_brought_forward": seg.starts_with_brought_forward,
                }
                for seg in triage.segments
            ],
        }

    if not triage.segments:
        non_tb_page = next((page for page in triage.pages if page.role == "NON_TB_STATEMENT"), None)
        if non_tb_page is not None:
            title = "; ".join(non_tb_page.top_preview) or "non-Trial-Balance statement"
            raise MetadataSheetError(f"Document contains no Trial Balance table ({title})")
        return None

    seg_idx = 0 if triage.primary_index is None else triage.primary_index
    primary = triage.segments[seg_idx]
    resolved_entity = (entity_name or primary.entity_hint or target.stem).strip() or resolved_doc_id

    # Gate 1 (₹0): Page 1 starts with Brought Forward -> truncated PDF, hard fail-closed.
    if primary.starts_with_brought_forward:
        if inference_metadata is not None:
            inference_metadata["review_draft"] = {
                "status": "hard_integrity_block",
                "blocker_type": "truncated_brought_forward",
                "plain_english_summary": (
                    "Page 1 starts with 'Brought Forward', which means earlier pages are missing. "
                    "Upload the complete PDF including page 1."
                ),
                "entity_name": resolved_entity,
                "fy_start": (financial_year_start or primary.fy_start).isoformat() if (financial_year_start or primary.fy_start) else None,
                "fy_end": (financial_year_end or primary.fy_end).isoformat() if (financial_year_end or primary.fy_end) else None,
                "debit_sum": "0",
                "credit_sum": "0",
                "diff": "0",
                "rows": [],
                "flagged_rows": [],
            }
        raise _stage_ab_fail_closed(
            source_doc_id=resolved_doc_id,
            entity_name=resolved_entity,
            fy_start=financial_year_start or primary.fy_start,
            fy_end=financial_year_end or primary.fy_end,
            rejection_reason="Trial Balance rejected: page 1 starts with Brought Forward (missing preceding pages)",
            layer="deterministic",
            nature="accounting_integrity",
            failure_log_path=failure_log_path,
        )

    # Fast Path (₹0): clean digital segment -> slice geometry + cross-page wrap stitch -> Stage 2/3 offline.
    if primary.route == "digital_deterministic":
        try:
            geometry = extract_document_geometry(target, dpi=dpi, page_numbers=primary.page_numbers)
            sliced = _slice_geometry_to_pages(geometry, primary.page_numbers)
            stitched = stitch_cross_page_wrapped_labels(sliced)
            det_schema = map_column_schema(
                stitched,
                user_id=user_id,
                source_doc_id=resolved_doc_id,
                cache=schema_cache,
                cache_dir=schema_cache_dir,
                allow_ai=False,
            )
            if inference_metadata is not None and not (financial_year_start and financial_year_end):
                if det_schema.metadata.get("fy_assumed"):
                    inference_metadata["fy_assumed"] = True
            det_stage3 = reconcile_stage3(
                stitched,
                det_schema,
                source_doc_id=resolved_doc_id,
                entity_name=entity_name or primary.entity_hint,
                financial_year_start=financial_year_start or primary.fy_start,
                financial_year_end=financial_year_end or primary.fy_end,
                timestamp=timestamp,
            )
            if isinstance(det_stage3, TrialBalance):
                return det_stage3
            # Fully readable digital amounts already disagree with the source
            # control. OCR cannot resolve an exact, native-text discrepancy.
            if (
                det_stage3.printed_grand_total and det_stage3.table_end and det_stage3.candidate_lines
                and len(det_stage3.candidate_positions) == len(det_stage3.candidate_lines)
                and det_stage3.residual > 0
                and all(box.kind in {"grand_total", "residual_match", "imbalance_suspect"}
                        for box in det_stage3.flagged_boxes)
            ):
                if inference_metadata is not None:
                    inference_metadata["review_draft"] = _digital_control_review(det_stage3)
                raise _fail_closed(
                    det_stage3, layer="ingest", nature="probabilistic_miss", crop_count=0,
                    repair_attempts=(), rejection_reason=det_stage3.rejection_reason, failure_log_path=failure_log_path,
                )
        except OpeningDifferenceError as exc:
            if inference_metadata is not None:
                inference_metadata["review_draft"] = build_review_draft(
                    ExtractedTable(rows=()), error=exc, entity_name=resolved_entity,
                    fy_start=financial_year_start or primary.fy_start, fy_end=financial_year_end or primary.fy_end,
                )
            raise
        except (MetadataSheetError, SchemaMappingError):
            pass
        if not allow_ai or _is_mock_ai_active():
            return None

    # Stage B Vision + deterministic Decimal solver for scanned segments (or digital fallback).
    if not allow_ai or _is_mock_ai_active():
        return None

    extractor_name = _default_stage_b_extractor()
    fallback_name = _fallback_extractor(extractor_name)
    latest_table: ExtractedTable | None = None
    best_failure: tuple[ExtractedTable, StageBSolverError] | None = None
    stage_b = {
        "extractor": extractor_name,
        "input_tokens": 0,
        "output_tokens": 0,
        "split_retries": 0,
        "latency_s": 0.0,
    }
    if inference_metadata is not None:
        inference_metadata["stage_b"] = stage_b

    def read_segment(name: str, render_dpi: int, *, only_segment: bool = False) -> SegmentExtractionResult:
        result = extract_segment_with_vision(
            target, triage, segment_index=seg_idx, extractor_name=name,
            source_doc_id=resolved_doc_id, user_id=user_id or "system", dpi=render_dpi, only_segment=only_segment,
        )
        for page in result.pages:
            if page.cell_rereads:
                stage_b.setdefault("cell_rereads", []).extend(page.cell_rereads)
        stage_b.setdefault("model", result.model_name)
        if result.escalation_reason:
            stage_b["datalab_escalation"] = result.escalation_reason
            stage_b["datalab_escalation_failed"] = result.escalation_failed
        stage_b["input_tokens"] += result.total_input_tokens
        stage_b["output_tokens"] += result.total_output_tokens
        stage_b["split_retries"] += result.truncation_retries
        stage_b["latency_s"] = round(stage_b["latency_s"] + result.total_latency_s, 3)
        return result

    def try_solve(table: ExtractedTable) -> TrialBalance | None:
        nonlocal latest_table, best_failure
        latest_table = table
        try:
            return solve_extracted_table(
                table, source_doc_id=resolved_doc_id, entity_name=entity_name,
                financial_year_start=financial_year_start, financial_year_end=financial_year_end,
                timestamp=timestamp, audit=stage_b,
            )
        except TruncatedTrialBalanceError:
            # Integrity decisions are terminal even when a later tier detects them.
            raise
        except StageBSolverError as error:
            if best_failure is None or _review_gap(error) < _review_gap(best_failure[1]):
                best_failure = (table, error)
            return None

    try:
        extraction_error = None
        alternate = "llamaparse-cost-effective" if fallback_name == "llamaparse-agentic" else None
        for tier, name in enumerate((extractor_name, fallback_name, alternate), start=1):
            if tier == 3:
                # Both the primary and the markdown structurer may depend on
                # the same unavailable model. An independent HTML layout can
                # still be solved without any structuring calls.
                missing = latest_table is None and stage_b.get("tier_2_extraction_failed")
                signed = latest_table is not None and any(
                    row.tx_dr or row.tx_cr or row.opening for row in latest_table.rows
                )
                if not name or not (missing or signed):
                    continue
                stage_b["alternate_table_extractor"] = name
            if not name:
                continue
            if tier == 2:
                stage_b["fallback_extractor"] = name
            try:
                result = read_segment(name, min(dpi, 180) if tier == 1 else HIGH_RES_REPAIR_DPI)
            except VisionExtractionError as exc:
                # A provider outage can happen before the solver ever sees rows.
                extraction_error = exc
                stage_b[f"tier_{tier}_extraction_failed"] = True
                continue

            solved = try_solve(result.table)
            if solved is not None:
                return solved
            if tier >= 2 or is_datalab_extractor(name):
                # Document extractors do not accept chat-model crop or DPI retries.
                continue

            mismatches = find_identity_mismatches(result.table)
            try:
                if mismatches:
                    repair_name = "gemini-3.5-flash-lite" if is_llamaparse_extractor(name) else name
                    patched, pages, extra_in, extra_out = repair_segment_identity_mismatches(
                        target, triage, result.table, mismatches, extractor_name=repair_name,
                        source_doc_id=resolved_doc_id, user_id=user_id or "system", dpi=HIGH_RES_REPAIR_DPI,
                    )
                    stage_b["identity_mismatches"] = len(mismatches)
                    stage_b["repaired_pages"] = pages
                    stage_b["input_tokens"] += extra_in
                    stage_b["output_tokens"] += extra_out
                    solved = try_solve(patched)
                elif not is_llamaparse_extractor(name) and len(primary.page_numbers) <= 2:
                    stage_b["high_dpi_retry"] = True
                    solved = try_solve(read_segment(name, HIGH_RES_REPAIR_DPI).table)
                if solved is not None:
                    return solved
            except VisionExtractionError:
                stage_b["repair_extraction_failed"] = True

        # Long mixed documents may contain similar tables for different
        # periods. Give the OCR engine only the selected pages on the last
        # attempt. Never combine rows from different statements.
        if alternate and len(primary.page_numbers) < triage.total_pages and len(primary.page_numbers) > 1:
            stage_b["segment_only_retry"] = True
            try:
                solved = try_solve(read_segment(fallback_name, HIGH_RES_REPAIR_DPI, only_segment=True).table)
                if solved is not None:
                    return solved
            except VisionExtractionError as exc:
                extraction_error = exc

        if best_failure is not None:
            latest_table, error = best_failure
            raise error
        if extraction_error is not None:
            raise extraction_error
        raise VisionExtractionError("No Stage B extractor available")
    except OpeningDifferenceError as exc:
        if inference_metadata is not None and latest_table is not None:
            inference_metadata["review_draft"] = build_review_draft(
                latest_table,
                error=exc,
                entity_name=resolved_entity,
                fy_start=financial_year_start or primary.fy_start,
                fy_end=financial_year_end or primary.fy_end,
            )
        raise
    except TruncatedTrialBalanceError as exc:
        if inference_metadata is not None and latest_table is not None:
            inference_metadata["review_draft"] = build_review_draft(
                latest_table,
                error=exc,
                entity_name=resolved_entity,
                fy_start=financial_year_start or primary.fy_start,
                fy_end=financial_year_end or primary.fy_end,
            )
        raise _stage_ab_fail_closed(
            source_doc_id=resolved_doc_id,
            entity_name=resolved_entity,
            fy_start=financial_year_start or primary.fy_start,
            fy_end=financial_year_end or primary.fy_end,
            rejection_reason=str(exc),
            layer="deterministic",
            nature="accounting_integrity",
            failure_log_path=failure_log_path,
        ) from exc
    except StageBSolverError as exc:
        # Phase 3 Loop 1: silent read-only structural repair, tried only after
        # every Stage B tier failed. A proven repair returns the balanced
        # TrialBalance with no CA-review notice; failure preserves the flow.
        if latest_table is not None:
            loop1_tb = _try_rsi_loop1(
                latest_table,
                exc,
                source_doc_id=resolved_doc_id,
                entity_name=entity_name,
                financial_year_start=financial_year_start,
                financial_year_end=financial_year_end,
                timestamp=timestamp,
                user_id=user_id,
                modality="digital" if primary.route == "digital_deterministic" else "scanned",
                inference_metadata=inference_metadata,
            )
            if loop1_tb is not None:
                return loop1_tb
        if inference_metadata is not None and latest_table is not None:
            inference_metadata["review_draft"] = build_review_draft(
                latest_table,
                error=exc,
                entity_name=resolved_entity,
                fy_start=financial_year_start or primary.fy_start,
                fy_end=financial_year_end or primary.fy_end,
            )
        raise _stage_ab_fail_closed(
            source_doc_id=resolved_doc_id,
            entity_name=resolved_entity,
            fy_start=financial_year_start or primary.fy_start,
            fy_end=financial_year_end or primary.fy_end,
            rejection_reason=f"Stage B ({extractor_name}): {exc}",
            layer="ai",
            nature="probabilistic_miss",
            debit_sum=exc.debit_sum,
            credit_sum=exc.credit_sum,
            printed_grand_total=exc.printed_grand_total,
            failure_log_path=failure_log_path,
        ) from exc
    except VisionExtractionError as exc:
        raise _stage_ab_fail_closed(
            source_doc_id=resolved_doc_id,
            entity_name=resolved_entity,
            fy_start=financial_year_start or primary.fy_start,
            fy_end=financial_year_end or primary.fy_end,
            rejection_reason=f"Stage B Vision ({extractor_name}) failed: {exc}",
            layer="ai",
            nature="probabilistic_miss",
            failure_log_path=failure_log_path,
        ) from exc


def ingest_trial_balance(
    path: str | Path,
    *,
    source_doc_id: str = "",
    entity_name: str | None = None,
    financial_year_start: date | None = None,
    financial_year_end: date | None = None,
    timestamp: datetime | None = None,
    user_id: str | None = "system",
    dpi: int = DEFAULT_SCANNED_DPI,
    schema_cache: MutableMapping[str, object] | None = None,
    schema_cache_dir: str | Path | None = None,
    crop_cache: MutableMapping[str, object] | None = None,
    crop_cache_dir: str | Path | None = None,
    allow_ai: bool = True,
    page_images: Mapping[int, Image.Image] | None = None,
    failure_log_path: str | Path | None = None,
    inference_metadata: dict[str, object] | None = None,
) -> TrialBalance:
    """Execute the unified 4-stage ingestion pipeline (Stage 1 -> Stage 2 -> Stage 3 -> optional Stage 4)."""
    target = Path(path)
    resolved_doc_id = source_doc_id.strip() or target.name

    force_table_ocr = (
        (table_ocr_enabled is not _DEFAULT_TABLE_OCR_ENABLED and table_ocr_enabled())
        or os.getenv("PDF_OCR_BACKEND", "").strip().lower() in {"llamaparse", "table_ocr"}
    )
    use_stage_ab = (
        target.suffix.lower() == ".pdf"
        and not bool(crop_cache)
        and crop_cache_dir is None
        and page_images is None
        and not force_table_ocr
        and os.getenv("PDF_OCR_BACKEND", "").strip().lower() != "none"
        and os.getenv("DISABLE_STAGE_AB", "").strip().lower() not in {"1", "true", "yes"}
    )
    if use_stage_ab:
        stage_ab_tb = _ingest_pdf_stage_ab(
            target,
            resolved_doc_id=resolved_doc_id,
            entity_name=entity_name,
            financial_year_start=financial_year_start,
            financial_year_end=financial_year_end,
            timestamp=timestamp,
            user_id=user_id,
            dpi=dpi,
            schema_cache=schema_cache,
            schema_cache_dir=schema_cache_dir,
            allow_ai=allow_ai,
            failure_log_path=failure_log_path,
            inference_metadata=inference_metadata,
        )
        if stage_ab_tb is not None:
            return stage_ab_tb

    geometry = extract_document_geometry(target, dpi=dpi)

    use_table_ocr = (
        target.suffix.lower() == ".pdf"
        and allow_ai
        and table_ocr_enabled()
        and not bool(crop_cache)
        and crop_cache_dir is None
        and page_images is None
    )

    if use_table_ocr:
        try:
            det_schema = map_column_schema(
                geometry,
                user_id=user_id,
                source_doc_id=resolved_doc_id,
                cache=schema_cache,
                cache_dir=schema_cache_dir,
                allow_ai=False,
            )
            if inference_metadata is not None and not (financial_year_start and financial_year_end):
                if det_schema.metadata.get("fy_assumed"):
                    inference_metadata["fy_assumed"] = True
            det_stage3 = reconcile_stage3(
                geometry,
                det_schema,
                source_doc_id=resolved_doc_id,
                entity_name=entity_name,
                financial_year_start=financial_year_start,
                financial_year_end=financial_year_end,
                timestamp=timestamp,
            )
            if isinstance(det_stage3, TrialBalance):
                return det_stage3
        except OpeningDifferenceError:
            raise
        except (MetadataSheetError, SchemaMappingError):
            pass

        try:
            ocr_pages = parse_pdf_tables(target)
            ocr_geometry = html_tables_to_geometry(ocr_pages, source_path=str(target))
            if not ocr_geometry.pages:
                raise MetadataSheetError("Table-OCR extracted no readable Trial Balance tables")
            ocr_schema = map_column_schema(
                ocr_geometry,
                user_id=user_id,
                source_doc_id=resolved_doc_id,
                allow_ai=True,
            )
            if inference_metadata is not None and not (financial_year_start and financial_year_end):
                if ocr_schema.metadata.get("fy_assumed"):
                    inference_metadata["fy_assumed"] = True
            ocr_stage3 = reconcile_stage3(
                ocr_geometry,
                ocr_schema,
                source_doc_id=resolved_doc_id,
                entity_name=entity_name,
                financial_year_start=financial_year_start,
                financial_year_end=financial_year_end,
                timestamp=timestamp,
            )
            if isinstance(ocr_stage3, TrialBalance):
                return ocr_stage3
            visual_tb = _visual_pdf_fallback(
                target,
                source_doc_id=resolved_doc_id,
                entity_name=entity_name,
                financial_year_start=financial_year_start,
                financial_year_end=financial_year_end,
                timestamp=timestamp,
                user_id=user_id,
                inference_metadata=inference_metadata,
            )
            if visual_tb is not None:
                return visual_tb
            raise _fail_closed(
                ocr_stage3,
                layer="ai",
                nature="probabilistic_miss",
                crop_count=0,
                repair_attempts=(),
                rejection_reason=(
                    f"Table-OCR extracted grid failed exact Dr == Cr tie-out: {ocr_stage3.rejection_reason}"
                    + _visual_fallback_rejection_detail(inference_metadata)
                ),
                failure_log_path=failure_log_path,
            )
        except (MetadataSheetError, OpeningDifferenceError, Stage4RepairError):
            raise
        except (TableOCRError, SchemaMappingError) as exc:
            visual_tb = _visual_pdf_fallback(
                target,
                source_doc_id=resolved_doc_id,
                entity_name=entity_name,
                financial_year_start=financial_year_start,
                financial_year_end=financial_year_end,
                timestamp=timestamp,
                user_id=user_id,
                inference_metadata=inference_metadata,
            )
            if visual_tb is not None:
                return visual_tb
            surface = _visual_fallback_rejection_detail(inference_metadata)
            empty_report = Stage3FlagReport(
                source_doc_id=resolved_doc_id,
                debit_sum=Decimal("0"),
                credit_sum=Decimal("0"),
                debit_minus_credit=Decimal("0"),
                printed_grand_total=None,
                debit_minus_printed=None,
                credit_minus_printed=None,
                residual=Decimal("0"),
                flagged_boxes=(),
                candidate_lines=(),
                table_end=None,
                rejection_reason=f"Table-OCR ingestion failed: {exc}",
                entity_name=(entity_name or target.stem).strip() or resolved_doc_id,
                fy_start=financial_year_start,
                fy_end=financial_year_end,
            )
            raise _fail_closed(
                empty_report,
                layer="ai",
                nature="probabilistic_miss",
                crop_count=0,
                repair_attempts=(),
                rejection_reason=f"{empty_report.rejection_reason}{surface}",
                failure_log_path=failure_log_path,
            ) from exc

    schema = map_column_schema(
        geometry,
        user_id=user_id,
        source_doc_id=resolved_doc_id,
        cache=schema_cache,
        cache_dir=schema_cache_dir,
        allow_ai=allow_ai,
    )
    if inference_metadata is not None and not (financial_year_start and financial_year_end):
        if schema.metadata.get("fy_assumed"):
            inference_metadata["fy_assumed"] = True

    stage3_result = reconcile_stage3(
        geometry,
        schema,
        source_doc_id=resolved_doc_id,
        entity_name=entity_name,
        financial_year_start=financial_year_start,
        financial_year_end=financial_year_end,
        timestamp=timestamp,
    )
    if isinstance(stage3_result, TrialBalance):
        return stage3_result

    return repair_stage4(
        geometry,
        schema,
        stage3_result,
        user_id=user_id,
        entity_name=entity_name,
        financial_year_start=financial_year_start,
        financial_year_end=financial_year_end,
        timestamp=timestamp,
        allow_ai=allow_ai,
        cache=crop_cache,
        cache_dir=crop_cache_dir,
        page_images=page_images,
        failure_log_path=failure_log_path,
    )
