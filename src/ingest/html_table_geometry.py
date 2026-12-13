"""Convert Table-OCR HTML/Markdown tables into uniform Excel-style DocumentGeometry."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
import re

from src.ingest.stage1_geometry import (
    ColumnBand,
    DocumentGeometry,
    GeoCell,
    GeoRow,
    GeoToken,
    PageGeometry,
    _collapse_spaced_control_phrases,
)

_COL_WIDTH = 120.0
_COL_PAD = 10.0
_ROW_HEIGHT = 18.0
_SIGNED_DR_CR_RE = re.compile(r"^([+-])\s*([₹`INRRs.\s]*[\d,]+(?:\.\d+)?)\s*(Dr|Cr)\.?$", re.I)
_SHORTHAND_DC_RE = re.compile(r"^([\d,]+(?:\.\d+)?)\s+([DC])\.?$")
_MD_TAG_RE = re.compile(r"<[^>]+>")
_MD_FMT_RE = re.compile(r"^\s*#+\s*|\*\*|__|\*")
_PIPE_SEP_RE = re.compile(r"^[\s|:-]+$")
_GRAND_TOTAL_RE = re.compile(r"^\s*(?:grand\s*total|total)\s*$", re.I)
_TOTAL_LABEL_RE = re.compile(r"\btotals?\b|grandtotal", re.I)
_CONTINUE_TOTAL_RE = re.compile(
    r"\b(?:(?:brought|carried)(?:\s*/\s*carried)?\s+(?:forward|over)|broughtforward|carriedover|"
    r"page\s+total|sub\s*-?\s*total|b\s*/\s*f|c\s*/\s*[fo])\b",
    re.I,
)
_NUMERIC_LIKE_RE = re.compile(r"^[+-]?[₹`(\s]*(?:INR\s*|Rs\.?\s*)?[\d,]+(?:\.\d+)?[\s)]*(?:Dr|Cr)?\.?$", re.I)
_NUMERIC_OR_SUFFIX_RE = re.compile(r"^[+-]?[₹`(\s]*(?:INR\s*|Rs\.?\s*)?[\d,]+(?:\.\d+)?[\s)]*(?:([A-Za-z]+)\.?)?$")
_DASH_TOKENS = frozenset({"", "-", "—", "–", "nil"})


class _HTMLTableExtractor(HTMLParser):
    """Extract HTML <table> blocks with full rowspan/colspan grid expansion."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[str]]] = []
        self._in_table = False
        self._cur_table: list[list[str]] = []
        self._pending_spans: dict[int, tuple[int, str]] = {}
        self._cur_row: list[str] | None = None
        self._cur_col = 0
        self._in_cell = False
        self._cell_buf: list[str] = []
        self._cell_rowspan = 1
        self._cell_colspan = 1

    def _advance_spans(self) -> None:
        while self._cur_col in self._pending_spans and self._cur_row is not None:
            rem, text = self._pending_spans[self._cur_col]
            self._cur_row.append(text)
            if rem <= 1:
                del self._pending_spans[self._cur_col]
            else:
                self._pending_spans[self._cur_col] = (rem - 1, text)
            self._cur_col += 1

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t == "table":
            self._in_table = True
            self._cur_table = []
            self._pending_spans = {}
        elif t == "tr" and self._in_table:
            self._cur_row = []
            self._cur_col = 0
            self._advance_spans()
        elif t in ("td", "th") and self._cur_row is not None:
            self._advance_spans()
            self._in_cell = True
            self._cell_buf = []
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            try:
                self._cell_rowspan = max(1, int(attr_map.get("rowspan", "1") or "1"))
            except ValueError:
                self._cell_rowspan = 1
            try:
                self._cell_colspan = max(1, int(attr_map.get("colspan", "1") or "1"))
            except ValueError:
                self._cell_colspan = 1
        elif t == "br" and self._in_cell:
            self._cell_buf.append(" ")

    def handle_data(self, data: str) -> None:
        if self._in_cell:
            self._cell_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("td", "th") and self._in_cell and self._cur_row is not None:
            text = " ".join("".join(self._cell_buf).split())
            self._in_cell = False
            for offset in range(self._cell_colspan):
                col = self._cur_col + offset
                cell_text = text if (offset == 0 or t == "th") else ""
                self._cur_row.append(cell_text)
                if self._cell_rowspan > 1:
                    self._pending_spans[col] = (self._cell_rowspan - 1, cell_text)
            self._cur_col += self._cell_colspan
            self._advance_spans()
        elif t == "tr" and self._cur_row is not None:
            self._advance_spans()
            if any(cell.strip() for cell in self._cur_row):
                self._cur_table.append(self._cur_row)
            self._cur_row = None
        elif t == "table" and self._in_table:
            self._in_table = False
            if self._cur_table:
                self.tables.append(self._cur_table)


def _extract_banner_lines(markdown: str) -> list[str]:
    table_start = markdown.lower().find("<table")
    prefix = markdown[:table_start] if table_start >= 0 else markdown
    lines: list[str] = []
    for raw in prefix.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("|") or _PIPE_SEP_RE.fullmatch(stripped):
            continue
        clean = _MD_TAG_RE.sub(" ", stripped)
        clean = _MD_FMT_RE.sub("", clean)
        clean = " ".join(clean.split())
        if clean:
            lines.append(clean)
    return lines[:12]


def _extract_markdown_pipe_tables(markdown: str) -> list[list[list[str]]]:
    tables: list[list[list[str]]] = []
    cur: list[list[str]] = []
    for raw in markdown.splitlines():
        stripped = raw.strip()
        if stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2:
            if _PIPE_SEP_RE.fullmatch(stripped):
                continue
            cells = [" ".join(_MD_TAG_RE.sub(" ", c).split()) for c in stripped.strip("|").split("|")]
            if any(cells):
                cur.append(cells)
        else:
            if cur:
                tables.append(cur)
                cur = []
    if cur:
        tables.append(cur)
    return tables


def _extract_page_tables(markdown: str) -> list[list[list[str]]]:
    parser = _HTMLTableExtractor()
    parser.feed(markdown)
    if parser.tables:
        return parser.tables
    return _extract_markdown_pipe_tables(markdown)


def _normalize_redundant_signed_dr_cr(tables: list[list[list[str]]]) -> None:
    signed_dr = 0
    signed_cr = 0
    contradictory = 0
    for tbl in tables:
        for row in tbl:
            for cell in row:
                m = _SIGNED_DR_CR_RE.fullmatch(cell.strip())
                if not m:
                    continue
                sign, _body, side = m.groups()
                side_l = side.lower()
                if side_l == "dr":
                    signed_dr += 1
                elif side_l == "cr":
                    signed_cr += 1
                else:
                    contradictory += 1
    if (signed_dr + signed_cr) == 0 or contradictory > 0:
        return
    for tbl in tables:
        for row in tbl:
            for idx, cell in enumerate(row):
                m = _SIGNED_DR_CR_RE.fullmatch(cell.strip())
                if m:
                    _sign, body, side = m.groups()
                    row[idx] = f"{body.strip()} {side}"


def _normalize_shorthand_dr_cr(tables: list[list[list[str]]]) -> None:
    """Expand single-letter trailing ``D``/``C`` to ``Dr``/``Cr`` on balance-suffixed numeric columns."""
    by_width: dict[int, list[list[list[str]]]] = {}
    for tbl in tables:
        width = max((len(r) for r in tbl), default=0)
        if width > 0:
            by_width.setdefault(width, []).append(tbl)

    for width, group_tables in by_width.items():
        data_rows: list[list[str]] = []
        for tbl in group_tables:
            for row in tbl:
                if any(
                    _NUMERIC_LIKE_RE.fullmatch(c.strip()) or _SHORTHAND_DC_RE.fullmatch(c.strip())
                    for c in row
                    if c.strip()
                ):
                    data_rows.append(row)
        if not data_rows:
            continue

        for col_idx in range(width):
            non_empty = 0
            numeric_cells = 0
            balance_suffix_cells = 0
            shorthand_dc_cells = 0
            other_single_alpha = 0
            other_multi_alpha = 0
            for row in data_rows:
                if col_idx >= len(row):
                    continue
                cell = row[col_idx].strip()
                if cell.lower() in _DASH_TOKENS:
                    continue
                non_empty += 1
                m = _NUMERIC_OR_SUFFIX_RE.fullmatch(cell)
                if not m:
                    continue
                numeric_cells += 1
                suffix = m.group(1)
                if suffix is None:
                    continue
                sl = suffix.lower()
                if sl in {"dr", "cr"}:
                    balance_suffix_cells += 1
                elif suffix in {"D", "C"} and _SHORTHAND_DC_RE.fullmatch(cell):
                    balance_suffix_cells += 1
                    shorthand_dc_cells += 1
                elif len(suffix) == 1:
                    other_single_alpha += 1
                else:
                    other_multi_alpha += 1

            if non_empty == 0 or shorthand_dc_cells == 0:
                continue
            if numeric_cells * 3 < non_empty * 2:
                continue
            if other_multi_alpha > 0:
                continue
            if balance_suffix_cells * 2 < numeric_cells:
                continue
            if other_single_alpha > balance_suffix_cells // 2:
                continue

            for tbl in group_tables:
                for row in tbl:
                    if col_idx >= len(row):
                        continue
                    m = _SHORTHAND_DC_RE.fullmatch(row[col_idx].strip())
                    if m:
                        num, letter = m.groups()
                        row[col_idx] = f"{num} {'Dr' if letter == 'D' else 'Cr'}"


def _normalize_label_text(text: str) -> str:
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


def _parse_total_decimal(cell_text: str) -> Decimal | None:
    raw = cell_text.strip()
    if not raw or not _NUMERIC_LIKE_RE.fullmatch(raw):
        return None
    cleaned = re.sub(r"\s*(?:Dr|Cr)\.?\s*$", "", raw, flags=re.I)
    cleaned = cleaned.replace("₹", "").replace("`", "").strip()
    cleaned = re.sub(r"^(?:INR|Rs\.?)\s*|\s*(?:INR|Rs\.?)$", "", cleaned, flags=re.I).strip()
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()
    elif cleaned.startswith("-"):
        negative = True
        cleaned = cleaned[1:].strip()
    elif cleaned.startswith("+"):
        cleaned = cleaned[1:].strip()
    cleaned = cleaned.replace(",", "").replace(" ", "")
    if not cleaned:
        return None
    try:
        val = Decimal(cleaned)
    except InvalidOperation:
        return None
    if not val.is_finite():
        return None
    return -val if negative else val


def _has_balanced_nonzero_pair(row: Sequence[str]) -> bool:
    parsed = [_parse_total_decimal(cell) for cell in row]
    for idx in range(len(parsed) - 1):
        a, b = parsed[idx], parsed[idx + 1]
        if a is not None and b is not None and a != 0 and a == b:
            return True
    return False


def _is_final_grand_total_row(row: list[str], expected_cols: int) -> bool:
    if len(row) < max(3, expected_cols - 2):
        return False
    first_non_empty = next((c.strip() for c in row[:max(3, len(row) - 2)] if c.strip()), "")
    if not first_non_empty:
        return False
    label_norm = _normalize_label_text(first_non_empty)
    if _CONTINUE_TOTAL_RE.search(label_norm) or any(
        _CONTINUE_TOTAL_RE.search(_normalize_label_text(c))
        for c in row
        if c.strip() and not _NUMERIC_LIKE_RE.fullmatch(c.strip())
    ):
        return False
    if _GRAND_TOTAL_RE.fullmatch(label_norm):
        numeric_cells = sum(1 for c in row[1:] if _NUMERIC_LIKE_RE.fullmatch(c.strip()))
        return numeric_cells >= 2
    if not _TOTAL_LABEL_RE.search(label_norm):
        return False
    return _has_balanced_nonzero_pair(row)


def _is_hierarchy_skip_row(row: Sequence[str]) -> bool:
    for cell in row:
        stripped = cell.strip()
        if not stripped:
            continue
        if not _NUMERIC_LIKE_RE.fullmatch(stripped) and _CONTINUE_TOTAL_RE.search(_normalize_label_text(stripped)):
            return True
    return not any(_NUMERIC_LIKE_RE.fullmatch(c.strip()) for c in row if c.strip())


def _signed_closing_from_row(row: Sequence[str]) -> Decimal | None:
    if len(row) < 2:
        return None
    last = row[-1].strip()
    m = re.fullmatch(r"([+-]?)\s*[₹`INRRs.\s]*([\d,]+(?:\.\d+)?)\s*(Dr|Cr)\.?", last, re.I)
    if m:
        _sign, num, side = m.groups()
        try:
            val = Decimal(num.replace(",", ""))
        except InvalidOperation:
            return None
        return val if side.lower() == "dr" else -val
    return None


def _infer_parent_child_depths(rows: Sequence[Sequence[str]]) -> tuple[list[bool], list[int]]:
    n = len(rows)
    is_total_stop = [_is_final_grand_total_row(list(r), len(r)) for r in rows]
    is_furniture = [_is_hierarchy_skip_row(r) for r in rows]
    vals = [
        None if (is_total_stop[idx] or is_furniture[idx]) else _signed_closing_from_row(rows[idx])
        for idx in range(n)
    ]
    is_parent = [False] * n
    child_depths = [0] * n
    subtree_end = list(range(1, n + 1))

    for i in range(n - 1, -1, -1):
        v = vals[i]
        if v is None or v == 0:
            continue
        acc = Decimal("0")
        matched_end: int | None = None
        scanned = 0
        j = i + 1
        while j < n and scanned < 40:
            if is_total_stop[j]:
                break
            vj = vals[j]
            if vj is None:
                j += 1
                continue
            scanned += 1
            acc += vj
            end_j = subtree_end[j]
            if acc == v:
                matched_end = end_j - 1
                break
            j = end_j
        if matched_end is not None:
            is_parent[i] = True
            subtree_end[i] = matched_end + 1
            for k in range(i + 1, matched_end + 1):
                if not is_furniture[k] and not is_total_stop[k]:
                    child_depths[k] += 1
    return is_parent, child_depths


def _infer_parent_child_indents(rows: list[list[str]]) -> tuple[list[bool], list[bool]]:
    is_parent, child_depths = _infer_parent_child_depths(rows)
    return is_parent, [depth > 0 for depth in child_depths]


def _make_geo_row(
    page_num: int,
    row_index: int,
    cells_text: Sequence[str],
    *,
    is_header: bool = False,
    indent_shift: float = 0.0,
) -> GeoRow:
    y0 = float(row_index) * _ROW_HEIGHT
    y1 = y0 + (_ROW_HEIGHT - 2.0)
    geo_cells: list[GeoCell] = []
    for col_idx, raw_text in enumerate(cells_text):
        text = " ".join(raw_text.split())
        if not text:
            continue
        x0 = float(col_idx) * _COL_WIDTH
        x1 = x0 + (_COL_WIDTH - _COL_PAD)
        tok = GeoToken(
            text=text,
            x0=x0,
            y0=y0,
            x1=x1,
            y1=y1,
            conf=100.0,
            source_kind="excel",
            is_bold=is_header,
        )
        geo_cells.append(
            GeoCell(
                text=text,
                x0=x0,
                y0=y0,
                x1=x1,
                y1=y1,
                conf=100.0,
                is_bold=is_header,
                column_band=col_idx,
                tokens=(tok,),
            )
        )
    if geo_cells:
        bbox = (min(c.x0 for c in geo_cells), y0, max(c.x1 for c in geo_cells), y1)
        indent_x = geo_cells[0].x0 + indent_shift
    else:
        bbox = (0.0, y0, _COL_WIDTH, y1)
        indent_x = 0.0
    return GeoRow(
        page_number=page_num,
        row_index=row_index,
        bbox=bbox,
        cells=tuple(geo_cells),
        indent_x=indent_x,
        is_bold=is_header,
    )


def html_tables_to_geometry(
    pages_markdown: Sequence[tuple[int, str]],
    *,
    source_path: str = "",
) -> DocumentGeometry:
    """Build an Excel-style DocumentGeometry from Table-OCR per-page Markdown/HTML output."""
    parsed_pages: list[tuple[int, list[str], list[list[list[str]]]]] = []
    all_tables: list[list[list[str]]] = []
    for page_num, md in pages_markdown:
        banner = _extract_banner_lines(md) if page_num == 1 else []
        tables = _extract_page_tables(md)
        parsed_pages.append((page_num, banner, tables))
        all_tables.extend(tables)

    _normalize_redundant_signed_dr_cr(all_tables)

    primary_cols = 0
    for tbl in all_tables:
        if tbl:
            w = max(len(r) for r in tbl)
            if w >= 3:
                primary_cols = max(primary_cols, w)
                break

    primary_started = False
    stopped = False
    accepted_pages: list[tuple[int, list[str], list[list[list[str]]]]] = []
    accepted_tables: list[list[list[str]]] = []

    for page_num, banner, tables in parsed_pages:
        if stopped:
            break
        page_tables: list[list[list[str]]] = []
        for tbl in tables:
            max_cols = max((len(r) for r in tbl), default=0)
            if primary_cols > 0 and max_cols != primary_cols:
                if primary_started and max_cols >= 3:
                    stopped = True
                    break
                continue
            primary_started = True
            kept_rows: list[list[str]] = []
            for row in tbl:
                kept_rows.append(row)
                if _is_final_grand_total_row(row, primary_cols or max_cols):
                    stopped = True
                    break
            if kept_rows:
                page_tables.append(kept_rows)
                accepted_tables.append(kept_rows)
            if stopped:
                break
        if primary_started and tables and not page_tables:
            stopped = True
            break
        if banner or page_tables:
            accepted_pages.append((page_num, banner, page_tables))

    _normalize_shorthand_dr_cr(accepted_tables)

    stitched_rows: list[list[str]] = []
    row_coords: list[tuple[int, int, list[str]]] = []
    for p_idx, (_page_num, _banner, page_tables) in enumerate(accepted_pages):
        for tbl in page_tables:
            max_cols = max((len(r) for r in tbl), default=0)
            for r_i, row in enumerate(tbl):
                padded = list(row) + [""] * max(0, max_cols - len(row))
                row_coords.append((p_idx, r_i, padded))
                stitched_rows.append(padded)

    parent_flags, child_depths = _infer_parent_child_depths(stitched_rows)

    geo_pages: list[PageGeometry] = []
    for p_idx, (page_num, banner, _page_tables) in enumerate(accepted_pages):
        rows_out: list[GeoRow] = []
        row_idx = 0

        for line in banner:
            rows_out.append(_make_geo_row(page_num, row_idx, [line], is_header=True))
            row_idx += 1

        for flat_idx, (rp_idx, r_i, padded) in enumerate(row_coords):
            if rp_idx != p_idx:
                continue
            depth = child_depths[flat_idx]
            indent_shift = float(depth) / float(depth + 10) if depth > 0 else 0.0
            has_numeric = any(_NUMERIC_LIKE_RE.fullmatch(c.strip()) for c in padded if c.strip())
            is_header = (r_i < 2 and not has_numeric) or parent_flags[flat_idx]
            rows_out.append(
                _make_geo_row(
                    page_num,
                    row_idx,
                    padded,
                    is_header=is_header,
                    indent_shift=indent_shift,
                )
            )
            row_idx += 1

        if not rows_out:
            continue

        all_tokens = tuple(tok for r in rows_out for c in r.cells for tok in c.tokens)
        max_col_seen = max((c.column_band or 0 for r in rows_out for c in r.cells), default=0)
        bands = tuple(
            ColumnBand(
                band_index=ci,
                x_min=float(ci) * _COL_WIDTH,
                x_max=float(ci) * _COL_WIDTH + (_COL_WIDTH - _COL_PAD),
                anchor_x_max=float(ci) * _COL_WIDTH + (_COL_WIDTH - _COL_PAD),
                cell_count=sum(1 for r in rows_out for c in r.cells if c.column_band == ci),
                is_numeric=(ci > 0),
            )
            for ci in range(max_col_seen + 1)
        )
        geo_pages.append(
            PageGeometry(
                page_number=page_num,
                width=float(max_col_seen + 1) * _COL_WIDTH,
                height=max(100.0, float(len(rows_out)) * _ROW_HEIGHT),
                source_kind="excel",
                dpi=None,
                tokens=all_tokens,
                rows=tuple(rows_out),
                column_bands=bands,
            )
        )

    return _promote_multicolumn_parents(DocumentGeometry(pages=tuple(geo_pages), source_path=source_path, file_format="pdf"))


_PARENT_SKIP_RE = re.compile(
    r"^(?:grand\s*total|over\s*all\s*total|total|particulars|opening|closing|page\b)",
    re.I,
)
_SIGNED_NUM_RE = re.compile(
    r"^\s*(?:\(?\s*([0-9,]+(?:\.[0-9]+)?)\s*\)?)\s*(dr|cr)?\s*$",
    re.I,
)


def _parse_band_val(text: str) -> tuple[Decimal, bool] | None:
    s = " ".join(text.split())
    if not s:
        return None
    m = _SIGNED_NUM_RE.match(s)
    if not m:
        return None
    try:
        mag = Decimal(m.group(1).replace(",", ""))
    except Exception:
        return None
    side = (m.group(2) or "").lower()
    if side == "cr":
        return (-mag, True)
    if side == "dr":
        return (mag, True)
    return (mag, False)


def _promote_multicolumn_parents(doc: DocumentGeometry) -> DocumentGeometry:
    from dataclasses import replace as _dc_replace

    flat: list[tuple[int, int, GeoRow]] = []
    for pi, page in enumerate(doc.pages):
        for ri, row in enumerate(page.rows):
            flat.append((pi, ri, row))
    n = len(flat)
    if n < 3:
        return doc

    row_nums: list[dict[int, tuple[Decimal, bool]]] = []
    skip_row: list[bool] = []
    for _, _, row in flat:
        first_txt = " ".join(row.cells[0].text.split()) if row.cells else ""
        is_skip = bool(not first_txt or _PARENT_SKIP_RE.match(first_txt.replace(" ", "")) or _PARENT_SKIP_RE.match(first_txt))
        nums: dict[int, tuple[Decimal, bool]] = {}
        for c in row.cells:
            band = c.column_band if c.column_band is not None else 0
            if band == 0:
                continue
            pv = _parse_band_val(c.text)
            if pv is not None:
                nums[band] = pv
        row_nums.append(nums)
        skip_row.append(is_skip or not nums)

    is_parent = [row.is_bold for _, _, row in flat]
    covered = [False] * n
    promoted: set[int] = set()

    for i in range(n - 2, -1, -1):
        if skip_row[i] or is_parent[i]:
            continue
        p_nums = row_nums[i]
        close_band = max(p_nums)
        p_close, _ = p_nums[close_band]
        if p_close == 0:
            continue
        other_bands = [b for b, (v, _) in p_nums.items() if b != close_band and v != 0]

        acc: dict[int, Decimal] = {}
        child_count = 0
        matched_end: int | None = None
        for j in range(i + 1, min(n, i + 160)):
            if skip_row[j]:
                # Allow page headers/banners only if we already have children; stop on totals
                first_txt = " ".join(flat[j][2].cells[0].text.split()) if flat[j][2].cells else ""
                if "total" in first_txt.lower().replace(" ", ""):
                    break
                continue
            if covered[j]:
                continue
            c_nums = row_nums[j]
            if close_band not in c_nums:
                continue
            child_count += 1
            for b, (v, _) in c_nums.items():
                acc[b] = acc.get(b, Decimal("0")) + v
            c_close = acc.get(close_band, Decimal("0"))
            close_diff = abs(c_close - p_close)
            if close_diff <= Decimal("1.00"):
                other_ok = any(
                    abs(acc.get(b, Decimal("0")) - p_nums[b][0]) <= Decimal("0.05")
                    for b in other_bands
                )
                if (other_ok and child_count >= 1) or (close_diff == 0 and child_count >= 2):
                    matched_end = j
                    break

        if matched_end is not None:
            is_parent[i] = True
            promoted.add(i)
            for k in range(i + 1, matched_end + 1):
                if not skip_row[k]:
                    covered[k] = True

    if not promoted:
        return doc

    new_pages = []
    idx = 0
    for page in doc.pages:
        new_rows = []
        for row in page.rows:
            if idx in promoted:
                new_rows.append(_dc_replace(row, is_bold=True))
            else:
                new_rows.append(row)
            idx += 1
        new_pages.append(_dc_replace(page, rows=tuple(new_rows)))
    return _dc_replace(doc, pages=tuple(new_pages))
