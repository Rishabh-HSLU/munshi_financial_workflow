"""Stage 1 deterministic per-page (x, y) geometry extractor (INR 0, strictly AI-free)."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import date, datetime, time
from io import StringIO
from pathlib import Path
import re
import shutil
import statistics
import subprocess
from tempfile import TemporaryDirectory
from typing import Literal

from PIL import Image, ImageChops
import pymupdf

from src.ingest.excel_trial_balance import _select_workbook_rows


SourceKind = Literal["digital", "scanned", "excel"]
FontRole = Literal["regular", "bold", "italic", "bold_italic"]

DEFAULT_SCANNED_DPI = 250

_AMOUNT_CELL_RE = re.compile(
    r"^[₹(\s\-—–]*(?:INR\s*)?[\d,]+(?:\.\d+)?[\s)]*(?:Dr|Cr)?\.?$",
    re.I,
)
_NUMERIC_START_RE = re.compile(r"^[₹(\-—–]*\d")
_DR_CR_RE = re.compile(r"^(?:Dr|Cr)\.?$", re.I)
_PAGE_NUMBER_RE = re.compile(
    r"^(?:page\s*(?:no\.?)?\s*\d+(?:\s*(?:of|/)\s*\d+)?|p\.?\s*\d+\s*/\s*\d+|-\s*\d+\s*-|\d+\s*/\s*\d+)$",
    re.I,
)
_STAMP_KEYWORD_RE = re.compile(
    r"\b(?:audited|certified|verified|confidential|draft\s+only|watermark|rubber\s+stamp|seal|signatory|specimen|cancelled|not\s+for\s+filing)\b",
    re.I,
)
_HEADER_WORD_RE = re.compile(
    r"\b(?:particulars?|account(?:\s+name)?|ledger(?:\s+name)?|opening|transactions?|closing|debit|credit|balance)\b",
    re.I,
)
_BANNER_OR_FOOTER_RE = re.compile(
    r"\b(?:trial\s+balance|balance\s+sheet|profit\s*(?:&|and)\s*loss|financial\s+year|grand\s+total|carried\s+forward|carried\s+over|brought\s+forward|page\s+total|c\s*/\s*f|b\s*/\s*f|continued)\b|^\s*total\s*$",
    re.I,
)


def _spaced_word_pattern(word: str) -> str:
    return r"\s*".join(re.escape(char) for char in word)


_SPACED_CONTROL_PATTERNS = (
    (re.compile(rf"(?<![A-Za-z]){_spaced_word_pattern('grand')}\s*{_spaced_word_pattern('total')}(?![A-Za-z])", re.I), "Grand Total"),
    (re.compile(rf"(?<![A-Za-z]){_spaced_word_pattern('carried')}\s*{_spaced_word_pattern('forward')}(?![A-Za-z])", re.I), "Carried Forward"),
    (re.compile(rf"(?<![A-Za-z]){_spaced_word_pattern('carried')}\s*{_spaced_word_pattern('over')}(?![A-Za-z])", re.I), "Carried Over"),
    (re.compile(rf"(?<![A-Za-z]){_spaced_word_pattern('brought')}\s*{_spaced_word_pattern('forward')}(?![A-Za-z])", re.I), "Brought Forward"),
    (re.compile(rf"(?<![A-Za-z]){_spaced_word_pattern('brought')}\s*{_spaced_word_pattern('over')}(?![A-Za-z])", re.I), "Brought Over"),
)


def _collapse_spaced_control_phrases(text: str) -> str:
    """Normalize OCR-inserted spaces inside common TB control phrases only."""
    for pattern, canonical in _SPACED_CONTROL_PATTERNS:
        text = pattern.sub(canonical, text)
    return text


def _derive_font_role(is_bold: bool, is_italic: bool, font_role: str) -> tuple[bool, bool, FontRole]:
    if font_role in {"bold", "italic", "bold_italic"} and not (is_bold or is_italic):
        is_bold = "bold" in font_role
        is_italic = "italic" in font_role
    if is_bold and is_italic:
        return True, True, "bold_italic"
    if is_bold:
        return True, False, "bold"
    if is_italic:
        return False, True, "italic"
    return False, False, "regular"


@dataclass(frozen=True)
class GeoToken:
    """Single word or grid token in page coordinate space."""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    conf: float
    source_kind: SourceKind
    is_bold: bool = False
    is_italic: bool = False
    font_name: str = ""
    font_size: float = 0.0
    font_role: FontRole = "regular"
    raw_value: object = None

    def __post_init__(self) -> None:
        bold, italic, role = _derive_font_role(self.is_bold, self.is_italic, self.font_role)
        object.__setattr__(self, "is_bold", bold)
        object.__setattr__(self, "is_italic", italic)
        object.__setattr__(self, "font_role", role)

    @property
    def x_mid(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def y_mid(self) -> float:
        return (self.y0 + self.y1) / 2.0

    @property
    def width(self) -> float:
        return max(0.0, self.x1 - self.x0)

    @property
    def height(self) -> float:
        return max(0.0, self.y1 - self.y0)

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.x0, self.y0, self.x1, self.y1)


@dataclass(frozen=True)
class GeoCell:
    """Horizontally adjacent token cluster inside a row."""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    conf: float
    is_bold: bool = False
    is_italic: bool = False
    font_role: FontRole = "regular"
    column_band: int | None = None
    tokens: tuple[GeoToken, ...] = ()
    raw_value: object = None

    def __post_init__(self) -> None:
        bold, italic, role = _derive_font_role(self.is_bold, self.is_italic, self.font_role)
        object.__setattr__(self, "is_bold", bold)
        object.__setattr__(self, "is_italic", italic)
        object.__setattr__(self, "font_role", role)

    @property
    def x_mid(self) -> float:
        return (self.x0 + self.x1) / 2.0

    @property
    def y_mid(self) -> float:
        return (self.y0 + self.y1) / 2.0

    @property
    def width(self) -> float:
        return max(0.0, self.x1 - self.x0)

    @property
    def height(self) -> float:
        return max(0.0, self.y1 - self.y0)

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return (self.x0, self.y0, self.x1, self.y1)


@dataclass(frozen=True)
class GeoRow:
    """Logical horizontal row with union bounding box and leading indent."""

    page_number: int
    row_index: int
    bbox: tuple[float, float, float, float]
    cells: tuple[GeoCell, ...]
    indent_x: float
    font_role: FontRole = "regular"
    is_bold: bool = False
    is_italic: bool = False

    def __post_init__(self) -> None:
        bold, italic, role = _derive_font_role(self.is_bold, self.is_italic, self.font_role)
        object.__setattr__(self, "is_bold", bold)
        object.__setattr__(self, "is_italic", italic)
        object.__setattr__(self, "font_role", role)

    @property
    def text(self) -> str:
        return " ".join(cell.text for cell in self.cells)


@dataclass(frozen=True)
class ColumnBand:
    """Per-page column band, anchored on xMax for right-aligned numeric columns."""

    band_index: int
    x_min: float
    x_max: float
    anchor_x_max: float
    cell_count: int
    is_numeric: bool = False


@dataclass(frozen=True)
class PageGeometry:
    """Uniform geometric extraction result for one page or selected worksheet."""

    page_number: int
    width: float
    height: float
    source_kind: SourceKind
    dpi: int | None
    tokens: tuple[GeoToken, ...]
    rows: tuple[GeoRow, ...]
    column_bands: tuple[ColumnBand, ...] = ()
    sheet_name: str | None = None
    stamp_pixels_removed: int = 0


@dataclass(frozen=True)
class DocumentGeometry:
    """Uniform Stage 1 document geometry across digital PDF, scanned PDF, and Excel."""

    pages: tuple[PageGeometry, ...]
    source_path: str = ""
    file_format: str = ""


def _color_components(color: int) -> tuple[int, int, int]:
    return (color >> 16) & 255, (color >> 8) & 255, color & 255


def _luminance(color: int) -> float:
    r, g, b = _color_components(color)
    return 0.299 * r + 0.587 * g + 0.114 * b


def _chroma(color: int) -> int:
    r, g, b = _color_components(color)
    return max(r, g, b) - min(r, g, b)


def _boxes_overlap(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> bool:
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def _looks_like_amount_text(text: str) -> bool:
    cleaned = text.strip()
    if not cleaned or not any(ch.isdigit() for ch in cleaned):
        return False
    if _AMOUNT_CELL_RE.fullmatch(cleaned) is None:
        return False
    # Reject bare 1-2 word sentences or long non-delimited serial strings only when clearly prose.
    return True


def _looks_like_compact_header_row(row: GeoRow) -> bool:
    joined = " ".join(c.text for c in row.cells)
    matches = _HEADER_WORD_RE.findall(joined)
    return len(matches) >= 2 and not any(_looks_like_amount_text(c.text) for c in row.cells)


def _is_banner_or_footer_row(row: GeoRow) -> bool:
    joined = " ".join(c.text for c in row.cells)
    compact = re.sub(r"(?<=\b\w) (?=\w\b)", "", joined)
    return bool(_BANNER_OR_FOOTER_RE.search(joined) or _BANNER_OR_FOOTER_RE.search(compact))


def _span_font_flags(span: dict) -> tuple[bool, bool]:
    flags = int(span.get("flags", 0))
    font_name = str(span.get("font", ""))
    is_bold = bool(flags & pymupdf.TEXT_FONT_BOLD) or bool(
        re.search(r"(?:bold|black|heavy|demi|semibold)", font_name, re.I)
    )
    is_italic = bool(flags & pymupdf.TEXT_FONT_ITALIC) or bool(
        re.search(r"(?:italic|oblique|slant)", font_name, re.I)
    )
    return is_bold, is_italic


def _page_image_coverage(page: pymupdf.Page) -> tuple[float, float]:
    rect = page.rect
    page_area = max(1.0, float(rect.width) * float(rect.height))
    max_cov = 0.0
    total_cov = 0.0
    for info in page.get_image_info():
        bbox = info.get("bbox")
        if not bbox:
            continue
        x0 = max(float(rect.x0), float(bbox[0]))
        y0 = max(float(rect.y0), float(bbox[1]))
        x1 = min(float(rect.x1), float(bbox[2]))
        y1 = min(float(rect.y1), float(bbox[3]))
        if x1 > x0 and y1 > y0:
            cov = ((x1 - x0) * (y1 - y0)) / page_area
            max_cov = max(max_cov, cov)
            total_cov += cov
    return max_cov, min(1.0, total_cov)


def _collect_digital_spans(page: pymupdf.Page, *, with_chars: bool = True) -> tuple[list[dict], int, int]:
    """Return horizontal visible spans after watermark/stamp filtering, plus visible/invisible char counts.

    Text extracted from a page with a non-zero ``/Rotate`` is returned by PyMuPDF in the
    *unrotated* media-box frame with a rotated ``dir`` vector. Transform span/char boxes into
    the displayed page frame (``page.rotation_matrix``) so rotated landscape TBs are read as
    normal horizontal tables instead of being misclassified as scanned images.
    """
    # Triage uses whole spans for headings. Only the selected table needs
    # word-level character boxes, which are expensive on rotated pages.
    raw = page.get_text(
        "rawdict" if with_chars else "dict",
        flags=pymupdf.TEXTFLAGS_RAWDICT & ~pymupdf.TEXT_PRESERVE_IMAGES,
    )
    rotation = page.rotation % 360
    matrix = page.rotation_matrix if rotation else None
    raw_spans: list[dict] = []
    invisible_chars = 0
    for block in raw.get("blocks", ()):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", ()):
            dx, dy = line.get("dir", (1.0, 0.0))
            wmode = line.get("wmode", 0)
            if matrix is not None:
                origin = pymupdf.Point(0.0, 0.0) * matrix
                vec = pymupdf.Point(float(dx), float(dy)) * matrix
                ddx, ddy = vec.x - origin.x, vec.y - origin.y
            else:
                ddx, ddy = float(dx), float(dy)
            horizontal = wmode == 0 and abs(ddx) >= 0.95 and abs(ddy) <= 0.05
            for span in line.get("spans", ()):
                chars = span.get("chars") or []
                text = "".join(ch.get("c", "") for ch in chars) if chars else str(span.get("text", ""))
                non_ws = len("".join(text.split()))
                if not non_ws:
                    continue
                alpha = int(span.get("alpha", 255))
                size = float(span.get("size", 0.0))
                if alpha == 0 or size <= 1.0:
                    invisible_chars += non_ws
                    continue
                if not horizontal:
                    # Rotated/diagonal spans are watermarks/stamps, not table content.
                    continue
                bbox = tuple(float(v) for v in span["bbox"])
                if matrix is not None:
                    rect = pymupdf.Rect(bbox) * matrix
                    page_rect = page.rect
                    bbox = (
                        min(max(rect.x0, page_rect.x0), page_rect.x1),
                        min(max(rect.y0, page_rect.y0), page_rect.y1),
                        min(max(rect.x1, page_rect.x0), page_rect.x1),
                        min(max(rect.y1, page_rect.y0), page_rect.y1),
                    )
                    if chars:
                        page_x0, page_y0, page_x1, page_y1 = page_rect
                        transformed_chars = []
                        for ch in chars:
                            c_rect = pymupdf.Rect(ch["bbox"]) * matrix
                            transformed_chars.append({
                                **ch,
                                "bbox": (
                                    min(max(c_rect.x0, page_x0), page_x1),
                                    min(max(c_rect.y0, page_y0), page_y1),
                                    min(max(c_rect.x1, page_x0), page_x1),
                                    min(max(c_rect.y1, page_y0), page_y1),
                                ),
                            })
                        chars = transformed_chars
                raw_spans.append({
                    "span": span,
                    "text": text,
                    "non_ws": non_ws,
                    "bbox": bbox,
                    "size": size,
                    "alpha": alpha,
                    "color": int(span.get("color", 0)),
                    "chars": chars,
                })

    if not raw_spans:
        return [], 0, invisible_chars

    sizes = [item["size"] for item in raw_spans if item["alpha"] >= 160]
    median_size = statistics.median(sizes) if sizes else statistics.median(item["size"] for item in raw_spans)

    dark_boxes = [item["bbox"] for item in raw_spans if _luminance(item["color"]) < 120 and item["alpha"] >= 160]
    body_chromas = [_chroma(item["color"]) for item in raw_spans if abs(item["size"] - median_size) <= 2.0]
    dominant_neutral = bool(body_chromas) and statistics.median(body_chromas) < 25

    page_w = max(1.0, float(page.rect.width))
    page_h = max(1.0, float(page.rect.height))

    kept: list[dict] = []
    for item in raw_spans:
        x0, y0, x1, y1 = item["bbox"]
        size = item["size"]
        alpha = item["alpha"]
        lum = _luminance(item["color"])
        chroma = _chroma(item["color"])
        text = item["text"].strip()

        if alpha < 110:
            continue
        if size >= max(18.0, 1.8 * median_size) and (lum >= 165 or alpha < 180):
            continue
        if size >= max(28.0, 2.6 * median_size) and (lum >= 120 or alpha < 220):
            continue
        if lum >= 185 and any(_boxes_overlap(item["bbox"], db) for db in dark_boxes):
            continue

        in_outer_margin = (
            x1 <= 0.06 * page_w
            or x0 >= 0.92 * page_w
            or y1 <= 0.04 * page_h
            or y0 >= 0.90 * page_h
        )
        if in_outer_margin and not _looks_like_amount_text(text):
            if (dominant_neutral and chroma >= 45) or _STAMP_KEYWORD_RE.search(text):
                continue
        if dominant_neutral and chroma >= 60 and _STAMP_KEYWORD_RE.search(text) and not _looks_like_amount_text(text):
            continue
        kept.append(item)

    visible_chars = sum(item["non_ws"] for item in kept)
    return kept, visible_chars, invisible_chars


def _is_digital_page(page: pymupdf.Page, visible_chars: int, invisible_chars: int) -> bool:
    if visible_chars < 20:
        return False
    if invisible_chars > visible_chars:
        return False
    max_cov, total_cov = _page_image_coverage(page)
    if total_cov >= 0.35 and visible_chars < 80:
        return False
    if max_cov >= 0.85 and invisible_chars > 0:
        return False
    return True


def _tokens_from_digital_spans(spans: list[dict]) -> list[GeoToken]:
    tokens: list[GeoToken] = []
    for item in spans:
        span = item["span"]
        is_bold, is_italic = _span_font_flags(span)
        font_name = str(span.get("font", ""))
        font_size = float(span.get("size", 0.0))
        # Prefer char boxes already transformed into the displayed page frame (rotated pages).
        chars = item.get("chars")
        if chars is None:
            chars = span.get("chars") or []
        if chars:
            word_chars: list[dict] = []
            for ch in chars:
                c = ch.get("c", "")
                if c.isspace():
                    if word_chars:
                        tokens.append(_token_from_chars(word_chars, is_bold, is_italic, font_name, font_size))
                        word_chars = []
                else:
                    word_chars.append(ch)
            if word_chars:
                tokens.append(_token_from_chars(word_chars, is_bold, is_italic, font_name, font_size))
        else:
            raw_text = item["text"]
            x0, y0, x1, y1 = item["bbox"]
            width = max(0.0, x1 - x0)
            char_w = width / max(1, len(raw_text))
            for match in re.finditer(r"\S+", raw_text):
                tokens.append(
                    GeoToken(
                        text=match.group(0),
                        x0=x0 + match.start() * char_w,
                        y0=y0,
                        x1=x0 + match.end() * char_w,
                        y1=y1,
                        conf=100.0,
                        source_kind="digital",
                        is_bold=is_bold,
                        is_italic=is_italic,
                        font_name=font_name,
                        font_size=font_size,
                    )
                )
    return tokens


def _token_from_chars(
    chars: list[dict],
    is_bold: bool,
    is_italic: bool,
    font_name: str,
    font_size: float,
) -> GeoToken:
    text = "".join(ch.get("c", "") for ch in chars)
    x0 = min(float(ch["bbox"][0]) for ch in chars)
    y0 = min(float(ch["bbox"][1]) for ch in chars)
    x1 = max(float(ch["bbox"][2]) for ch in chars)
    y1 = max(float(ch["bbox"][3]) for ch in chars)
    return GeoToken(
        text=text,
        x0=x0,
        y0=y0,
        x1=x1,
        y1=y1,
        conf=100.0,
        source_kind="digital",
        is_bold=is_bold,
        is_italic=is_italic,
        font_name=font_name,
        font_size=font_size,
    )


def remove_color_ink_stamps(image: Image.Image) -> tuple[Image.Image, int]:
    """Whiten chromatic rubber-stamp/signature ink while preserving neutral black/gray text."""
    if image.mode in ("L", "1"):
        return (image.convert("L") if image.mode != "L" else image), 0
    rgb = image.convert("RGB")
    r, g, b = rgb.split()
    max_ch = ImageChops.lighter(ImageChops.lighter(r, g), b)
    min_ch = ImageChops.darker(ImageChops.darker(r, g), b)
    chroma = ImageChops.subtract(max_ch, min_ch)

    not_white = min_ch.point(lambda v: 255 if v < 235 else 0)
    mid_chroma = chroma.point(lambda v: 255 if v > 24 else 0)
    not_black = max_ch.point(lambda v: 255 if v >= 65 else 0)
    mid_mask = ImageChops.darker(ImageChops.darker(mid_chroma, not_black), not_white)

    strong_chroma = chroma.point(lambda v: 255 if v > 45 else 0)
    dark_mask = ImageChops.darker(strong_chroma, not_white)

    stamp_mask = ImageChops.lighter(mid_mask, dark_mask)
    removed = int(stamp_mask.histogram()[255])
    if removed == 0:
        return rgb.convert("L"), 0
    cleaned = Image.composite(Image.new("L", rgb.size, 255), rgb.convert("L"), stamp_mask)
    return cleaned, removed


def _render_scanned_page_png(pdf_path: Path, page_number: int, dpi: int, directory: Path) -> Path:
    pdftoppm = shutil.which("pdftoppm")
    if pdftoppm is None:
        raise RuntimeError("scanned PDFs require the Poppler pdftoppm utility")
    prefix = directory / f"page-{page_number}"
    subprocess.run(
        [pdftoppm, "-r", str(dpi), "-png", "-f", str(page_number), "-l", str(page_number), str(pdf_path.resolve()), str(prefix)],
        check=True,
        capture_output=True,
    )
    rendered = sorted(directory.glob(f"page-{page_number}-*.png"))
    if not rendered:
        raise ValueError(f"Poppler rendered no PNG image for page {page_number}")
    return rendered[0]


def _parse_tesseract_tsv(tsv_text: str) -> list[GeoToken]:
    raw_tokens: list[GeoToken] = []
    for row in csv.DictReader(StringIO(tsv_text), delimiter="\t", quoting=csv.QUOTE_NONE):
        level = row.get("level")
        if level is not None and str(level).strip() != "5":
            continue
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            x0 = float(row["left"])
            y0 = float(row["top"])
            w = float(row["width"])
            h = float(row["height"])
            conf = max(0.0, float(row.get("conf", 0.0)))
        except (KeyError, TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        # Drop tiny noise specks, 1-2px hairlines, and thin horizontal/vertical border rules.
        if (w <= 4 and h <= 4) or w <= 2 or h <= 2:
            continue
        if not text.strip("|_~`¦"):
            continue
        if (h <= 4 and w >= 8 * h and conf < 60.0) or (w <= 4 and h >= 8 * w and conf < 60.0):
            continue
        if not any(ch.isalnum() for ch in text) and conf < 50.0:
            continue
        raw_tokens.append(
            GeoToken(
                text=text,
                x0=x0,
                y0=y0,
                x1=x0 + w,
                y1=y0 + h,
                conf=conf,
                source_kind="scanned",
            )
        )

    if not raw_tokens:
        return []
    normal_heights = [t.height for t in raw_tokens if t.height > 4 and t.conf >= 30.0]
    med_h = statistics.median(normal_heights) if normal_heights else statistics.median(t.height for t in raw_tokens)
    return [t for t in raw_tokens if not (t.height > 3.5 * med_h and t.conf < 25.0)]


def _estimate_scanned_skew_slope(tokens: list[GeoToken], page_width: float, med_h: float) -> float:
    """Estimate mild page skew geometrically without using Tesseract block/line splits."""
    if len(tokens) < 8 or page_width <= 0:
        return 0.0
    left = [t for t in tokens if t.x_mid < 0.45 * page_width and 0.4 * med_h <= t.height <= 2.0 * med_h]
    right = [t for t in tokens if t.x_mid > 0.55 * page_width and 0.4 * med_h <= t.height <= 2.0 * med_h]
    if not left or not right:
        return 0.0
    slopes: list[float] = []
    y_search = 0.85 * med_h
    for lt in left:
        near = [rt for rt in right if abs(rt.y_mid - lt.y_mid) <= y_search]
        if not near:
            continue
        # Require a vertically unambiguous right-side anchor.
        closest = min(near, key=lambda rt: abs(rt.y_mid - lt.y_mid))
        if len(near) > 1:
            sorted_near = sorted(near, key=lambda rt: abs(rt.y_mid - lt.y_mid))
            if abs(sorted_near[1].y_mid - lt.y_mid) - abs(sorted_near[0].y_mid - lt.y_mid) < 0.35 * med_h:
                continue
        dx = closest.x_mid - lt.x_mid
        if dx <= 0.25 * page_width:
            continue
        slope = (closest.y_mid - lt.y_mid) / dx
        if abs(slope) <= 0.05:
            slopes.append(slope)
    if len(slopes) < 4:
        return 0.0
    slopes.sort()
    q1 = slopes[len(slopes) // 4]
    q3 = slopes[(3 * len(slopes)) // 4]
    if q3 - q1 > 0.015:
        return 0.0
    return statistics.median(slopes)


def _cell_is_bold_italic(tokens: list[GeoToken]) -> tuple[bool, bool]:
    total = sum(max(1, len(t.text)) for t in tokens)
    bold_weight = sum(max(1, len(t.text)) for t in tokens if t.is_bold)
    italic_weight = sum(max(1, len(t.text)) for t in tokens if t.is_italic)
    return bold_weight * 2 >= total, italic_weight * 2 >= total


def _should_merge_into_cell(prev_tokens: list[GeoToken], curr: GeoToken, ref_h: float, is_scanned: bool) -> tuple[bool, str]:
    gap = curr.x0 - max(t.x1 for t in prev_tokens)
    max_gap = (1.15 if is_scanned else 0.95) * ref_h
    prev_text = _join_token_texts(prev_tokens)

    # Trailing Dr/Cr stays bound to its preceding numeric token.
    if _DR_CR_RE.fullmatch(curr.text) and _looks_like_amount_text(prev_text) and not _DR_CR_RE.search(prev_text):
        if gap <= 1.45 * ref_h:
            return True, " "
        return False, ""

    # Keep adjacent standalone monetary columns separated even when tightly spaced.
    if _looks_like_amount_text(prev_text) and _NUMERIC_START_RE.match(curr.text):
        # Allow comma/decimal OCR fragments of a single number to reunite.
        if prev_text.endswith(",") and gap <= 0.55 * ref_h:
            return True, ""
        if "." not in prev_text and "." in curr.text and gap <= 0.45 * ref_h:
            return True, ""
        if gap > 0.35 * ref_h:
            return False, ""

    if gap > max_gap:
        return False, ""
    if gap <= 0.10 * ref_h:
        return True, ""
    return True, " "


def _join_token_texts(tokens: list[GeoToken], seps: list[str] | None = None) -> str:
    if not tokens:
        return ""
    if seps is None:
        parts = [tokens[0].text]
        for prev, curr in zip(tokens[:-1], tokens[1:], strict=True):
            ref_h = max(1.0, min(prev.height, curr.height))
            sep = "" if (curr.x0 - prev.x1) <= 0.10 * ref_h else " "
            parts.append(sep + curr.text)
        return "".join(parts)
    parts = [tokens[0].text]
    for tok, sep in zip(tokens[1:], seps, strict=True):
        parts.append(sep + tok.text)
    return "".join(parts)


def _cluster_cells(row_tokens: list[GeoToken], med_h: float, is_scanned: bool) -> tuple[GeoCell, ...]:
    ordered = sorted(row_tokens, key=lambda t: (t.x0, t.y0))
    groups: list[tuple[list[GeoToken], list[str]]] = []
    for tok in ordered:
        if not groups:
            groups.append(([tok], []))
            continue
        prev_tokens, seps = groups[-1]
        ref_h = max(med_h, min(tok.height, min(t.height for t in prev_tokens)))
        merge, sep = _should_merge_into_cell(prev_tokens, tok, ref_h, is_scanned)
        if merge:
            prev_tokens.append(tok)
            seps.append(sep)
        else:
            groups.append(([tok], []))

    cells: list[GeoCell] = []
    for toks, seps in groups:
        is_bold, is_italic = _cell_is_bold_italic(toks)
        cells.append(
            GeoCell(
                text=_join_token_texts(toks, seps),
                x0=min(t.x0 for t in toks),
                y0=min(t.y0 for t in toks),
                x1=max(t.x1 for t in toks),
                y1=max(t.y1 for t in toks),
                conf=min(t.conf for t in toks),
                is_bold=is_bold,
                is_italic=is_italic,
                tokens=tuple(toks),
            )
        )
    return tuple(cells)


def _assign_xmax_column_bands(rows: list[GeoRow], med_h: float) -> tuple[list[GeoRow], tuple[ColumnBand, ...]]:
    """Detect per-page xMax column bands from right-aligned numeric cells plus left text columns."""
    all_cells = [cell for row in rows for cell in row.cells]
    if not all_cells:
        return rows, ()

    numeric_cells = [cell for cell in all_cells if _looks_like_amount_text(cell.text)]
    tol = max(8.0, 1.5 * med_h)

    numeric_clusters: list[list[GeoCell]] = []
    for cell in sorted(numeric_cells, key=lambda c: c.x1):
        if not numeric_clusters:
            numeric_clusters.append([cell])
            continue
        anchor = statistics.median(c.x1 for c in numeric_clusters[-1])
        if abs(cell.x1 - anchor) <= tol:
            numeric_clusters[-1].append(cell)
        else:
            numeric_clusters.append([cell])

    min_support = 2 if len(numeric_cells) >= 4 else 1
    strong_numeric = [cluster for cluster in numeric_clusters if len(cluster) >= min_support]

    # Fold weak sub-clusters (e.g. OCR-truncated values) that fall inside a dominant numeric column.
    cluster_stats = [
        (
            statistics.median(c.x0 for c in cl),
            statistics.median(c.x1 for c in cl),
            len(cl),
            cl,
        )
        for cl in strong_numeric
    ]
    filtered_clusters: list[list[GeoCell]] = []
    for med_x0, anchor_x1, cnt, cl in cluster_stats:
        absorbed = False
        for other_x0, other_x1, other_cnt, _ in cluster_stats:
            if other_cnt >= 3 * cnt and other_x0 - tol * 0.5 <= anchor_x1 <= other_x1 and med_x0 >= other_x0 - tol * 0.5:
                absorbed = True
                break
        if not absorbed:
            filtered_clusters.append(cl)

    band_specs: list[tuple[float, float, float, int, bool]] = []
    for cluster in filtered_clusters:
        anchor_x1 = statistics.median(c.x1 for c in cluster)
        band_specs.append((
            min(c.x0 for c in cluster),
            max(c.x1 for c in cluster),
            anchor_x1,
            len(cluster),
            True,
        ))

    # Resolve non-overlapping bounds between adjacent numeric bands.
    band_specs.sort(key=lambda b: b[2])
    resolved_numeric: list[tuple[float, float, float, int, bool]] = []
    for idx, (x_min, x_max, anchor, count, is_num) in enumerate(band_specs):
        if idx > 0:
            prev_x_min, prev_x_max, prev_anchor, prev_cnt, prev_num = resolved_numeric[-1]
            if x_min < prev_x_max:
                mid = (prev_x_max + x_min) / 2.0
                resolved_numeric[-1] = (prev_x_min, mid, prev_anchor, prev_cnt, prev_num)
                x_min = mid
        resolved_numeric.append((x_min, x_max, anchor, count, is_num))

    first_num_x = min((b[0] for b in resolved_numeric), default=float("inf"))
    left_cells = [c for c in all_cells if c not in numeric_cells and c.x0 < first_num_x]
    final_specs: list[tuple[float, float, float, int, bool]] = []
    if left_cells:
        left_max = min(max(c.x1 for c in left_cells), first_num_x)
        final_specs.append((
            min(c.x0 for c in left_cells),
            left_max,
            left_max,
            len(left_cells),
            False,
        ))
    final_specs.extend(resolved_numeric)
    final_specs.sort(key=lambda b: (b[0], b[2]))

    bands = tuple(
        ColumnBand(
            band_index=idx,
            x_min=spec[0],
            x_max=spec[1],
            anchor_x_max=spec[2],
            cell_count=spec[3],
            is_numeric=spec[4],
        )
        for idx, spec in enumerate(final_specs)
    )

    updated_rows: list[GeoRow] = []
    for row in rows:
        new_cells: list[GeoCell] = []
        for cell in row.cells:
            band_id = _match_cell_band(cell, bands, tol)
            new_cells.append(
                GeoCell(
                    text=cell.text,
                    x0=cell.x0,
                    y0=cell.y0,
                    x1=cell.x1,
                    y1=cell.y1,
                    conf=cell.conf,
                    is_bold=cell.is_bold,
                    is_italic=cell.is_italic,
                    font_role=cell.font_role,
                    column_band=band_id,
                    tokens=cell.tokens,
                    raw_value=cell.raw_value,
                )
            )
        updated_rows.append(
            GeoRow(
                page_number=row.page_number,
                row_index=row.row_index,
                bbox=row.bbox,
                cells=tuple(new_cells),
                indent_x=row.indent_x,
                font_role=row.font_role,
                is_bold=row.is_bold,
                is_italic=row.is_italic,
            )
        )
    return updated_rows, bands


def _match_cell_band(cell: GeoCell, bands: tuple[ColumnBand, ...], tol: float) -> int | None:
    if not bands:
        return None
    if _looks_like_amount_text(cell.text):
        numeric_bands = [b for b in bands if b.is_numeric]
        if numeric_bands:
            best = min(numeric_bands, key=lambda b: abs(cell.x1 - b.anchor_x_max))
            if abs(cell.x1 - best.anchor_x_max) <= tol:
                return best.band_index
    overlapping = [
        b for b in bands
        if min(cell.x1, b.x_max) - max(cell.x0, b.x_min) > 0
    ]
    if overlapping:
        # Prefer the band with largest horizontal overlap ratio.
        return max(
            overlapping,
            key=lambda b: (min(cell.x1, b.x_max) - max(cell.x0, b.x_min), -(abs(cell.x_mid - (b.x_min + b.x_max) / 2.0))),
        ).band_index
    return min(bands, key=lambda b: min(abs(cell.x0 - b.x_max), abs(cell.x1 - b.x_min))).band_index


def _drop_running_page_numbers(rows: list[GeoRow], page_height: float) -> list[GeoRow]:
    numeric_row_indices = [
        idx for idx, row in enumerate(rows)
        if any(_looks_like_amount_text(cell.text) for cell in row.cells)
    ]
    first_num_y = rows[numeric_row_indices[0]].bbox[1] if numeric_row_indices else page_height
    last_num_y = rows[numeric_row_indices[-1]].bbox[3] if numeric_row_indices else 0.0

    filtered: list[GeoRow] = []
    for row in rows:
        outside_table = row.bbox[3] <= first_num_y + 2.0 or row.bbox[1] >= last_num_y - 2.0
        kept_cells: list[GeoCell] = []
        for cell in row.cells:
            text = cell.text.strip()
            if _PAGE_NUMBER_RE.fullmatch(text) and (outside_table or len(row.cells) == 1):
                continue
            in_extreme_margin = row.bbox[3] <= 0.07 * page_height or row.bbox[1] >= 0.91 * page_height
            if in_extreme_margin and outside_table and len(row.cells) == 1 and re.fullmatch(r"\d{1,4}", text):
                continue
            kept_cells.append(cell)
        if not kept_cells:
            continue
        if len(kept_cells) == len(row.cells):
            filtered.append(row)
        else:
            bbox = (
                min(c.x0 for c in kept_cells),
                min(c.y0 for c in kept_cells),
                max(c.x1 for c in kept_cells),
                max(c.y1 for c in kept_cells),
            )
            filtered.append(
                GeoRow(
                    page_number=row.page_number,
                    row_index=row.row_index,
                    bbox=bbox,
                    cells=tuple(kept_cells),
                    indent_x=kept_cells[0].x0,
                    font_role=kept_cells[0].font_role,
                    is_bold=kept_cells[0].is_bold,
                    is_italic=kept_cells[0].is_italic,
                )
            )
    return filtered


def _is_label_only_particulars(row: GeoRow, first_numeric_x: float) -> bool:
    if not row.cells:
        return False
    if any(_looks_like_amount_text(c.text) for c in row.cells):
        return False
    if _looks_like_compact_header_row(row) or _is_banner_or_footer_row(row):
        return False
    if any(c.x0 >= first_numeric_x - 2.0 for c in row.cells):
        return False
    return any(any(ch.isalpha() for ch in c.text) for c in row.cells)


def _merge_wrapped_labels(rows: list[GeoRow], med_h: float, is_scanned: bool, first_numeric_x: float) -> list[GeoRow]:
    if len(rows) < 2:
        return rows

    indent_tol = (0.45 if is_scanned else 0.35) * med_h
    max_vgap = 1.25 * med_h
    header_positions = [idx for idx, row in enumerate(rows) if _looks_like_compact_header_row(row)]
    numeric_positions = [idx for idx, row in enumerate(rows) if any(_looks_like_amount_text(c.text) for c in row.cells)]
    if header_positions:
        table_start_idx = header_positions[0] + 1
    elif numeric_positions:
        table_start_idx = max(0, numeric_positions[0] - 1)
    else:
        return rows

    def _same_style(a: GeoRow, b: GeoRow) -> bool:
        return is_scanned or a.font_role == b.font_role

    def _combine_label_cells(top: GeoRow, bottom: GeoRow) -> GeoRow:
        rest_source = bottom if any(_looks_like_amount_text(c.text) for c in bottom.cells) else top
        top_labels = [c for c in top.cells if c.x0 < first_numeric_x] or [top.cells[0]]
        bottom_labels = [c for c in bottom.cells if c.x0 < first_numeric_x] or [bottom.cells[0]]
        parts = [*top_labels, *bottom_labels] if top.bbox[1] <= bottom.bbox[1] else [*bottom_labels, *top_labels]
        primary = rest_source.cells[0]
        merged_first = GeoCell(
            text=" ".join(c.text for c in parts),
            x0=min(c.x0 for c in parts),
            y0=min(c.y0 for c in parts),
            x1=max(c.x1 for c in parts),
            y1=max(c.y1 for c in parts),
            conf=min(c.conf for c in parts),
            is_bold=primary.is_bold,
            is_italic=primary.is_italic,
            font_role=primary.font_role,
            column_band=primary.column_band,
            tokens=tuple(tok for c in parts for tok in c.tokens),
            raw_value=primary.raw_value,
        )
        rest_labels = set(bottom_labels if rest_source is bottom else top_labels)
        trailing_cells = [c for c in rest_source.cells if c not in rest_labels]
        new_cells = (merged_first, *trailing_cells)
        bbox = (
            min(top.bbox[0], bottom.bbox[0]),
            min(top.bbox[1], bottom.bbox[1]),
            max(top.bbox[2], bottom.bbox[2]),
            max(top.bbox[3], bottom.bbox[3]),
        )
        return GeoRow(
            page_number=rest_source.page_number,
            row_index=rest_source.row_index,
            bbox=bbox,
            cells=new_cells,
            indent_x=min(top.indent_x, bottom.indent_x),
            font_role=rest_source.font_role,
            is_bold=rest_source.is_bold,
            is_italic=rest_source.is_italic,
        )

    merged: list[GeoRow] = list(rows[:table_start_idx])
    pending: list[GeoRow] = []
    idx = table_start_idx
    while idx < len(rows):
        row = rows[idx]
        if _is_banner_or_footer_row(row) or _looks_like_compact_header_row(row):
            merged.extend(pending)
            pending.clear()
            merged.append(row)
            idx += 1
            continue

        if _is_label_only_particulars(row, first_numeric_x):
            # Check whether this label-only row is a trailing wrap of the previous numeric row.
            if not pending and merged and any(_looks_like_amount_text(c.text) for c in merged[-1].cells):
                prev_row = merged[-1]
                prev_gap = row.bbox[1] - prev_row.bbox[3]
                next_row = rows[idx + 1] if idx + 1 < len(rows) else None
                next_gap = (next_row.bbox[1] - row.bbox[3]) if next_row is not None else float("inf")
                next_is_child = next_row is not None and next_row.indent_x > row.indent_x + indent_tol
                next_claims_forward = (
                    next_row is not None
                    and abs(next_row.indent_x - row.indent_x) <= indent_tol
                    and any(_looks_like_amount_text(c.text) for c in next_row.cells)
                    and not row.text[:1].islower()
                    and not row.text.startswith(("(", "&", "/", "-", ","))
                    and prev_gap >= 0.70 * next_gap
                )
                if (
                    -0.25 * med_h <= prev_gap <= max_vgap
                    and abs(row.indent_x - prev_row.indent_x) <= indent_tol
                    and _same_style(prev_row, row)
                    and not next_is_child
                    and not next_claims_forward
                ):
                    merged[-1] = _combine_label_cells(prev_row, row)
                    idx += 1
                    continue

            # Otherwise accumulate forward-wrapped lines at matching indent_x and style.
            if pending:
                last_p = pending[-1]
                vgap = row.bbox[1] - last_p.bbox[3]
                if (
                    abs(row.indent_x - last_p.indent_x) <= indent_tol
                    and _same_style(last_p, row)
                    and -0.2 * med_h <= vgap <= max_vgap
                ):
                    pending.append(row)
                else:
                    merged.extend(pending)
                    pending = [row]
            else:
                pending.append(row)
            idx += 1
            continue

        # Data row with amounts (or non-particulars cell).
        if pending:
            last_p = pending[-1]
            vgap = row.bbox[1] - last_p.bbox[3]
            first_p_text = pending[0].text.strip()
            top_of_page_continuation = (
                bool(merged)
                and (_is_banner_or_footer_row(merged[-1]) or _looks_like_compact_header_row(merged[-1]))
                and bool(first_p_text)
                and (first_p_text[0].islower() or first_p_text.startswith(("&", "/", "(", "-", ",")))
            )
            if (
                not top_of_page_continuation
                and abs(row.indent_x - last_p.indent_x) <= indent_tol
                and _same_style(last_p, row)
                and -0.2 * med_h <= vgap <= max_vgap
            ):
                acc = row
                for p_row in reversed(pending):
                    acc = _combine_label_cells(p_row, acc)
                pending.clear()
                merged.append(acc)
                idx += 1
                continue
            merged.extend(pending)
            pending.clear()

        merged.append(row)
        idx += 1

    merged.extend(pending)
    return merged


def _build_pdf_page_geometry(
    tokens: list[GeoToken],
    *,
    page_number: int,
    width: float,
    height: float,
    source_kind: Literal["digital", "scanned"],
    dpi: int | None,
    stamp_pixels_removed: int = 0,
) -> PageGeometry:
    if not tokens:
        return PageGeometry(
            page_number=page_number,
            width=width,
            height=height,
            source_kind=source_kind,
            dpi=dpi,
            tokens=(),
            rows=(),
            column_bands=(),
            stamp_pixels_removed=stamp_pixels_removed,
        )

    med_h = max(1.0, statistics.median(t.height for t in tokens if t.height > 0))
    is_scanned = source_kind == "scanned"
    slope = _estimate_scanned_skew_slope(tokens, width, med_h) if is_scanned else 0.0
    y_tol = (0.55 if is_scanned else 0.45) * med_h

    def _y_adj(tok: GeoToken) -> float:
        return tok.y_mid - slope * tok.x_mid

    ordered = sorted(tokens, key=lambda t: (_y_adj(t), t.x0))
    row_groups: list[list[GeoToken]] = []
    for tok in ordered:
        if not row_groups:
            row_groups.append([tok])
            continue
        active = row_groups[-1]
        anchor_y = statistics.mean(_y_adj(t) for t in active)
        if abs(_y_adj(tok) - anchor_y) <= y_tol:
            # Do not merge vertically stacked lines that overlap horizontally without vertical overlap.
            x_conflicts = [
                other for other in active
                if min(tok.x1, other.x1) > max(tok.x0, other.x0)
            ]
            if x_conflicts and all(
                (min(tok.y1, other.y1) - max(tok.y0, other.y0)) < 0.25 * min(tok.height, other.height)
                for other in x_conflicts
            ):
                row_groups.append([tok])
            else:
                active.append(tok)
        else:
            row_groups.append([tok])

    raw_rows: list[GeoRow] = []
    for r_idx, group in enumerate(row_groups):
        cells = _cluster_cells(group, med_h, is_scanned)
        if not cells:
            continue
        bbox = (
            min(c.x0 for c in cells),
            min(c.y0 for c in cells),
            max(c.x1 for c in cells),
            max(c.y1 for c in cells),
        )
        lead = next((c for c in cells if any(ch.isalpha() for ch in c.text)), cells[0])
        raw_rows.append(
            GeoRow(
                page_number=page_number,
                row_index=r_idx,
                bbox=bbox,
                cells=cells,
                indent_x=cells[0].x0,
                font_role=lead.font_role,
                is_bold=lead.is_bold,
                is_italic=lead.is_italic,
            )
        )

    cleaned_rows = _drop_running_page_numbers(raw_rows, height)
    banded_rows, column_bands = _assign_xmax_column_bands(cleaned_rows, med_h)
    first_numeric_x = min((b.x_min for b in column_bands if b.is_numeric), default=width)
    merged_rows = _merge_wrapped_labels(banded_rows, med_h, is_scanned, first_numeric_x)
    # Re-assign column bands after wrapped-label expansion and normalize row indices.
    final_rows, final_bands = _assign_xmax_column_bands(merged_rows, med_h)
    reindexed = tuple(
        GeoRow(
            page_number=row.page_number,
            row_index=idx,
            bbox=row.bbox,
            cells=row.cells,
            indent_x=row.indent_x,
            font_role=row.font_role,
            is_bold=row.is_bold,
            is_italic=row.is_italic,
        )
        for idx, row in enumerate(final_rows)
    )
    ordered_tokens = tuple(sorted(tokens, key=lambda t: (_y_adj(t), t.x0)))
    return PageGeometry(
        page_number=page_number,
        width=width,
        height=height,
        source_kind=source_kind,
        dpi=dpi,
        tokens=ordered_tokens,
        rows=reindexed,
        column_bands=final_bands,
        stamp_pixels_removed=stamp_pixels_removed,
    )


def extract_pdf_geometry(
    path: str | Path, *, dpi: int = DEFAULT_SCANNED_DPI, page_numbers: tuple[int, ...] | None = None,
) -> DocumentGeometry:
    """Extract per-page (x, y) geometry from a digital, scanned, or mixed PDF."""
    pdf_path = Path(path)
    if not pdf_path.is_file():
        raise FileNotFoundError(pdf_path)

    pages: list[PageGeometry] = []
    with pymupdf.open(pdf_path) as document:
        if len(document) == 0:
            raise ValueError("PDF has no pages")
        with TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            selected = None if page_numbers is None else set(page_numbers)
            for idx, page in enumerate(document, start=1):
                if selected is not None and idx not in selected:
                    continue
                spans, visible_chars, invisible_chars = _collect_digital_spans(page)
                if _is_digital_page(page, visible_chars, invisible_chars):
                    tokens = _tokens_from_digital_spans(spans)
                    pages.append(
                        _build_pdf_page_geometry(
                            tokens,
                            page_number=idx,
                            width=float(page.rect.width),
                            height=float(page.rect.height),
                            source_kind="digital",
                            dpi=None,
                        )
                    )
                    continue

                tesseract = shutil.which("tesseract")
                if tesseract is None:
                    raise RuntimeError("scanned PDFs require the tesseract utility")
                rendered_path = _render_scanned_page_png(pdf_path, idx, dpi, temp_root)
                with Image.open(rendered_path) as raw_image:
                    cleaned_image, removed = remove_color_ink_stamps(raw_image)
                    img_w, img_h = cleaned_image.size
                    cleaned_path = temp_root / f"cleaned-{idx}.png"
                    cleaned_image.save(cleaned_path, format="PNG")
                result = subprocess.run(
                    [tesseract, str(cleaned_path), "stdout", "--psm", "6", "tsv"],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                tokens = _parse_tesseract_tsv(result.stdout)
                pages.append(
                    _build_pdf_page_geometry(
                        tokens,
                        page_number=idx,
                        width=float(img_w),
                        height=float(img_h),
                        source_kind="scanned",
                        dpi=dpi,
                        stamp_pixels_removed=removed,
                    )
                )

    return DocumentGeometry(
        pages=tuple(pages),
        source_path=str(pdf_path),
        file_format="pdf",
    )


def _excel_cell_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    return str(value)


def extract_excel_geometry(path: str | Path) -> DocumentGeometry:
    """Extract raw Excel grid geometry using synthetic (col, row) coordinates."""
    excel_path = Path(path)
    if not excel_path.is_file():
        raise FileNotFoundError(excel_path)
    ext = excel_path.suffix.lower().lstrip(".")
    raw_rows = _select_workbook_rows(excel_path) or []

    all_tokens: list[GeoToken] = []
    geo_rows: list[GeoRow] = []
    max_cols = 0

    for sheet_row_idx, row in enumerate(raw_rows):
        row_cells: list[GeoCell] = []
        first_leading_spaces = 0
        for col_idx, raw_val in enumerate(row):
            raw_text = _excel_cell_text(raw_val)
            stripped = raw_text.strip()
            if not stripped:
                continue
            leading = len(raw_text) - len(raw_text.lstrip())
            if not row_cells:
                first_leading_spaces = leading
            x0, y0 = float(col_idx), float(sheet_row_idx)
            x1, y1 = float(col_idx + 1), float(sheet_row_idx + 1)
            tok = GeoToken(
                text=stripped,
                x0=x0,
                y0=y0,
                x1=x1,
                y1=y1,
                conf=100.0,
                source_kind="excel",
                raw_value=raw_val,
            )
            all_tokens.append(tok)
            row_cells.append(
                GeoCell(
                    text=stripped,
                    x0=x0,
                    y0=y0,
                    x1=x1,
                    y1=y1,
                    conf=100.0,
                    column_band=col_idx,
                    tokens=(tok,),
                    raw_value=raw_val,
                )
            )
            max_cols = max(max_cols, col_idx + 1)

        if not row_cells:
            continue
        indent_x = row_cells[0].x0 + (first_leading_spaces / (first_leading_spaces + 20.0))
        bbox = (
            min(c.x0 for c in row_cells),
            min(c.y0 for c in row_cells),
            max(c.x1 for c in row_cells),
            max(c.y1 for c in row_cells),
        )
        geo_rows.append(
            GeoRow(
                page_number=1,
                row_index=len(geo_rows),
                bbox=bbox,
                cells=tuple(row_cells),
                indent_x=indent_x,
            )
        )

    col_counts: dict[int, int] = {}
    col_numeric: dict[int, int] = {}
    for row in geo_rows:
        for cell in row.cells:
            band = int(cell.x0)
            col_counts[band] = col_counts.get(band, 0) + 1
            if _looks_like_amount_text(cell.text):
                col_numeric[band] = col_numeric.get(band, 0) + 1
    bands = tuple(
        ColumnBand(
            band_index=col,
            x_min=float(col),
            x_max=float(col + 1),
            anchor_x_max=float(col + 1),
            cell_count=col_counts[col],
            is_numeric=col_numeric.get(col, 0) * 2 >= col_counts[col],
        )
        for col in sorted(col_counts)
    )

    page = PageGeometry(
        page_number=1,
        width=float(max_cols),
        height=float(len(raw_rows)),
        source_kind="excel",
        dpi=None,
        tokens=tuple(all_tokens),
        rows=tuple(geo_rows),
        column_bands=bands,
    )
    return DocumentGeometry(
        pages=(page,),
        source_path=str(excel_path),
        file_format=ext,
    )


def extract_document_geometry(
    path: str | Path, *, dpi: int = DEFAULT_SCANNED_DPI, page_numbers: tuple[int, ...] | None = None,
) -> DocumentGeometry:
    """Extract deterministic Stage 1 geometry for .pdf, .xlsx, or .xls Trial Balances."""
    target = Path(path)
    ext = target.suffix.lower()
    if ext == ".pdf":
        return extract_pdf_geometry(target, dpi=dpi, page_numbers=page_numbers)
    if ext in {".xlsx", ".xls"}:
        return extract_excel_geometry(target)
    raise ValueError(f"Unsupported Trial Balance format for Stage 1 geometry: {target.suffix or target.name}")
