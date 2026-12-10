"""Read a common single-sheet Excel trial balance into canonical records.

The reader intentionally uses only the Python standard library. It supports
the Open XML workbook format (.xlsx) and legacy BIFF workbooks (.xls).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
import math
from pathlib import Path
import re
from zipfile import ZipFile
import xml.etree.ElementTree as ET

from src.engine.suspense_validator import reject_opening_difference
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader


_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
       "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
       "p": "http://schemas.openxmlformats.org/package/2006/relationships"}
_FOOTER = re.compile(r"(?:^\s*total(?:\s+(?:debit|credit))?\s*$|\bgrand\s+total\b|\bcarried\s+forward\b|\bbrought\s+forward\b|\bpage\s+\d+\b)", re.I)
_SCIENTIFIC_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$")


def _canonical_number_text(raw: str) -> str:
    """Render a native spreadsheet number as plain decimal text (never scientific notation).

    Spreadsheet XML stores numeric cells verbatim, so large or scaled values such as
    ``1.31E7`` and IEEE-754 artifacts such as ``2125380767.2599999999`` reach downstream
    stages as text. Native spreadsheet numbers are IEEE-754 doubles, so the exact stored
    value is the shortest decimal string that round-trips to the same double; normalizing
    to it keeps the strict Stage 2/3 "no scientific notation in amounts" rule for OCR text
    and stops binary-float tails from breaking exact Decimal tie-out.
    """
    cleaned = raw.strip()
    if not cleaned:
        return raw
    try:
        number = Decimal(cleaned)
    except InvalidOperation:
        return raw
    if not number.is_finite():
        return raw
    try:
        as_float = float(number)
    except (OverflowError, ValueError):
        as_float = math.inf
    if not math.isfinite(as_float):
        return format(number, "f") if _SCIENTIFIC_NUMBER_RE.fullmatch(cleaned) else raw
    canonical = Decimal(repr(as_float))
    if not canonical.is_finite():
        return raw
    if canonical == 0:
        return "0"
    return format(canonical.normalize(), "f")


def _column_index(reference: str) -> int:
    letters = re.match(r"[A-Z]+", reference.upper())
    if not letters:
        raise ValueError(f"invalid cell reference: {reference}")
    value = 0
    for char in letters.group():
        value = value * 26 + ord(char) - 64
    return value - 1


def _workbook_rows(path: Path, sheet_index: int = 0) -> list[list[object]]:
    if path.suffix.lower() == ".xls":
        try:
            import xlrd
        except ImportError as exc:  # pragma: no cover - dependency is declared
            raise RuntimeError("reading .xls requires xlrd") from exc
        book = xlrd.open_workbook(str(path), on_demand=True)
        if book.nsheets == 0:
            raise ValueError("workbook has no worksheets")
        if sheet_index >= book.nsheets:
            book.release_resources()
            raise IndexError(sheet_index)
        sheet = book.sheet_by_index(sheet_index)
        rows = []
        for row_index in range(sheet.nrows):
            row = []
            for col_index in range(sheet.ncols):
                cell = sheet.cell(row_index, col_index)
                value = cell.value
                if cell.ctype == xlrd.XL_CELL_EMPTY:
                    value = None
                elif cell.ctype == xlrd.XL_CELL_DATE:
                    value = (xlrd.xldate_as_datetime(value, book.datemode).time() if 0 <= value < 1
                             else xlrd.xldate_as_datetime(value, book.datemode).date())
                elif cell.ctype == xlrd.XL_CELL_NUMBER:
                    value = _canonical_number_text(str(value))
                row.append(value)
            rows.append(row)
        book.release_resources()
        return rows
    with ZipFile(path) as archive:
        workbook = ET.fromstring(archive.read("xl/workbook.xml"))
        rels = ET.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        sheets = workbook.findall("m:sheets/m:sheet", _NS)
        if not sheets:
            raise ValueError("workbook has no worksheets")
        relation = sheets[sheet_index]
        rel_id = relation.attrib[f"{{{_NS['r']}}}id"]
        target = next((node.attrib["Target"] for node in rels.findall("p:Relationship", _NS)
                       if node.attrib.get("Id") == rel_id), None)
        if target is None:
            raise ValueError("workbook worksheet relationship is missing")
        sheet_path = target.lstrip("/") if target.startswith("/") else "xl/" + target
        sheet = ET.fromstring(archive.read(sheet_path))
        shared: list[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            strings = ET.fromstring(archive.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in item.findall(".//m:t", _NS))
                      for item in strings.findall("m:si", _NS)]
        date_styles = set()
        if "xl/styles.xml" in archive.namelist():
            styles = ET.fromstring(archive.read("xl/styles.xml"))
            formats = {int(n.attrib["numFmtId"]): n.attrib["formatCode"] for n in styles.findall("m:numFmts/m:numFmt", _NS)}
            for i, style in enumerate(styles.findall("m:cellXfs/m:xf", _NS)):
                code = int(style.attrib.get("numFmtId", "0"))
                fmt = re.sub(r'"[^"]*"|\\.|\[[^\]]*\]', '', formats.get(code, ''))
                if code in {14, 15, 16, 17, 22, *range(27, 37), *range(50, 59)} or re.search(r'[dy]', fmt, re.I):
                    date_styles.add(i)
        properties = workbook.find("m:workbookPr", _NS)
        mac_dates = properties is not None and properties.attrib.get("date1904", "false").lower() in ("true", "1")
        rows: list[list[object]] = []
        for row in sheet.findall(".//m:sheetData/m:row", _NS):
            cells: list[object] = []
            for cell in row.findall("m:c", _NS):
                index = _column_index(cell.attrib["r"])
                while len(cells) <= index:
                    cells.append(None)
                kind = cell.attrib.get("t")
                if kind == "inlineStr":
                    value: object = "".join(t.text or "" for t in cell.findall(".//m:t", _NS))
                else:
                    raw = cell.findtext("m:v", default="", namespaces=_NS)
                    value = shared[int(raw)] if kind == "s" and raw else raw
                    if raw and kind == "d" and re.match(r"^\d{4}-\d{2}-\d{2}", raw):
                        value = datetime.fromisoformat(raw).date()
                    elif raw and kind in (None, "n") and int(cell.attrib.get("s", "0")) in date_styles:
                        serial = Decimal(raw)
                        days = int(serial)
                        if not mac_dates and 0 < serial < 60:
                            days += 1  # Excel's fictitious 1900 leap day.
                        value = (time() if 0 <= serial < 1 else
                                 (date(1904, 1, 1) if mac_dates else date(1899, 12, 30)) + timedelta(days=days))
                    elif raw and kind in (None, "n"):
                        value = _canonical_number_text(raw)
                cells[index] = value
            rows.append(cells)
        return rows


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _amount(value: object) -> Decimal:
    text = _text(value).replace("₹", "").replace("INR", "").replace(",", "").strip()
    if not text or text in {"-", "—", "–"}:
        return Decimal("0")
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1].strip()
    direction = None
    match = re.search(r"\s*(Dr|Cr)\.?\s*$", text, re.I)
    if match:
        direction = match.group(1).lower()
        text = text[:match.start()].strip()
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"invalid amount {value!r}") from exc
    if not number.is_finite():
        raise ValueError("amount must be finite")
    if negative:
        number = -number
    if direction == "cr":
        number = -abs(number)
    return number


def _date(value: object, fallback: date | None) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = _text(value)
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    if fallback is not None:
        return fallback
    raise ValueError(f"unable to determine financial year date from {value!r}")


def _find_header(rows):
    header_row = None
    header_index = None
    for row in rows:
        normalized = [" ".join(_text(cell).lower().split()) for cell in row]
        account_col = next((i for i, cell in enumerate(normalized)
                            if any(word in cell for word in ("particular", "account", "ledger", "name"))), None)
        closing_col = next((i for i, cell in enumerate(normalized)
                            if "closing balance" in cell or "closing bal" in cell), None)
        def side_column(word, short, normalized=normalized):
            columns = [i for i, cell in enumerate(normalized) if word in cell or re.search(r"\b" + short + r"\b", cell)]
            return next(iter(sorted(columns, key=lambda i: "closing" in normalized[i] or normalized[i].startswith("adjusted"), reverse=True)), None)
        debit_col, credit_col = side_column("debit", "dr"), side_column("credit", "cr")
        if closing_col is not None and re.search(r"debit|credit|\bdr\b|\bcr\b", normalized[closing_col]):
            closing_col = None
        if account_col is not None and (debit_col is not None or credit_col is not None or closing_col is not None):
            header_row, header_index = row, (account_col, debit_col, credit_col, closing_col)
            return header_row, header_index
    return None, None


def _select_workbook_rows(path):
    candidates, populated, first = [], [], None
    index = 0
    while True:
        try:
            rows = _workbook_rows(path, index)
        except IndexError:
            break
        index += 1
        if first is None:
            first = rows
        header, columns = _find_header(rows)
        if header is None:
            continue
        candidates.append(rows)
        account = columns[0]
        money_columns = [i for i, cell in enumerate(header) if re.search(r"debit|credit|closing|\bdr\b|\bcr\b", _text(cell), re.I)]
        start = next(i for i, row in enumerate(rows) if row is header)
        found = False
        for row in rows[start + 1:]:
            if account >= len(row) or not _text(row[account]) or _FOOTER.search(_text(row[account])):
                continue
            for i in money_columns:
                try:
                    found = found or (i < len(row) and bool(_amount(row[i])))
                except ValueError:
                    continue
        if found:
            populated.append(rows)
    choices = populated or candidates
    if len(choices) > 1:
        raise ValueError("Multiple worksheets contain Trial Balances; upload a workbook with one populated input worksheet")
    return choices[0] if choices else first


def read_excel_trial_balance(
    path: str | Path,
    *,
    source_doc_id: str,
    entity_name: str | None = None,
    financial_year_start: date | None = None,
    financial_year_end: date | None = None,
    timestamp: datetime | None = None,
    inference_metadata: dict | None = None,
) -> TrialBalance:
    """Read an .xls or .xlsx trial balance with stable source/audit context."""
    path = Path(path)
    rows = _select_workbook_rows(path)
    header_row, header_index = _find_header(rows)
    if header_row is None or header_index is None:
        raise ValueError("could not find account and debit/credit columns")
    account_col, debit_col, credit_col, closing_col = header_index
    # Optional single amount column uses inline Dr/Cr tags; standard separate columns take priority.
    amount_col = closing_col if closing_col is not None else next((i for i, cell in enumerate(header_row)
                       if any(token in _text(cell).lower() for token in ("balance", "amount"))), None)
    labels = [" ".join(_text(cell).lower().split()) for cell in header_row]
    raw_columns = [next((i for i, label in enumerate(labels) if label == name), None) for name in
                   ("unadjusted dr", "adjustment dr", "unadjusted cr", "adjustment cr")]
    derive_adjusted = all(i is not None for i in raw_columns) and debit_col is not None and labels[debit_col].startswith("adjusted")
    financial_columns = [i for i in (debit_col, credit_col, closing_col, *(raw_columns if derive_adjusted else ())) if i is not None]
    parsed: list[tuple[int, str, Decimal, Decimal]] = []
    header_position = next(i for i, row in enumerate(rows) if row is header_row)
    for row_index, row in enumerate(rows[header_position + 1:]):
        raw_name = str(row[account_col]) if account_col < len(row) and row[account_col] is not None else ""
        name = raw_name.strip()
        if parsed and re.fullmatch(r"(?:grand\s+)?total(?:\s+(?:debit|credit))?", name, re.I):
            break
        if not name or _FOOTER.search(name):
            continue
        reject_opening_difference(name)
        values = [_text(cell) for cell in row]
        if not any(values):
            continue
        if name.lower() in {"particulars", "account name", "ledger name"}:
            continue
        debit = credit = Decimal("0")
        if closing_col is not None:
            raw = row[closing_col] if closing_col < len(row) else None
            value = _amount(raw)
            if value < 0:
                credit = abs(value)
            else:
                debit = value
        elif debit_col is not None or credit_col is not None:
            debit_value = row[debit_col] if debit_col is not None and debit_col < len(row) else None
            credit_value = row[credit_col] if credit_col is not None and credit_col < len(row) else None
            if derive_adjusted and not _text(debit_value) and not _text(credit_value):
                parts = []
                for column, sign in zip(raw_columns, (1, 1, -1, -1), strict=True):
                    raw = row[column] if column < len(row) else None
                    amount = _amount(raw)
                    tag = re.search(r"(Dr|Cr)\.?\s*$", _text(raw), re.I)
                    parts.append((amount.copy_abs() if tag[1].lower() == "dr" else amount.copy_abs().copy_negate()) if tag else (amount if sign == 1 else amount.copy_negate()))
                with localcontext() as context:
                    context.prec = max(28, max(v.adjusted() for v in parts) - min(v.as_tuple().exponent for v in parts) + 4)
                    net = sum(parts, Decimal(0))
                debit_value, credit_value = max(net, Decimal(0)), max(net.copy_negate(), Decimal(0))
            debit_raw, credit_raw = _amount(debit_value), _amount(credit_value)
            debit_tag = re.search(r"\s*(Dr|Cr)\.?\s*$", _text(debit_value), re.I)
            credit_tag = re.search(r"\s*(Dr|Cr)\.?\s*$", _text(credit_value), re.I)
            if debit_tag:
                if debit_tag.group(1).lower() == "cr": credit += abs(debit_raw)
                else: debit += abs(debit_raw)
            else:
                debit += max(debit_raw, Decimal("0"))
                credit += max(-debit_raw, Decimal("0"))
            if credit_tag:
                if credit_tag.group(1).lower() == "dr": debit += abs(credit_raw)
                else: credit += abs(credit_raw)
            else:
                credit += max(credit_raw, Decimal("0"))
                debit += max(-credit_raw, Decimal("0"))
        elif amount_col is not None and amount_col < len(row):
            raw = _text(row[amount_col])
            val = _amount(raw)
            is_credit = val < 0
            if is_credit:
                credit = abs(val)
            else:
                debit = val
        else:
            continue
        if not debit and not credit and not any(i < len(row) and _text(row[i]) for i in financial_columns):
            continue
        parsed.append((row_index, raw_name, debit, credit))
    # A row with greater leading-space indentation is a child; discard its parent subtotal.
    kept: list[tuple[int, str, Decimal, Decimal]] = []
    for pos, item in enumerate(parsed):
        _, name, _, _ = item
        indent = len(name) - len(name.lstrip())
        has_child = any((len(child[1]) - len(child[1].lstrip())) > indent
                        for child in parsed[pos + 1:])
        if not has_child:
            kept.append(item)
    if not kept:
        raise ValueError("no ledger account rows found")
    if entity_name is None:
        names = (_text(row[0]) for row in rows[:header_position])
        entity_name = next((name for name in names if name
                            and name.casefold() not in ("trial balance", "trial balance report")
                            and not re.search(r"\d{1,2}[-/.]\d{1,2}[-/.]\d{4}", name)), path.stem)
    start = _date(None, financial_year_start) if financial_year_start else None
    end = _date(None, financial_year_end) if financial_year_end else None
    # Read date-typed cells as dates, retaining numeric ledger strings exactly.
    candidates = []
    for row in rows[:header_position]:
        for cell in row:
            if isinstance(cell, date):
                candidates.append(_date(cell, None))
            else:
                fy = re.search(r"\b(?:FY|financial year)\s*(\d{4})\s*[-–/]\s*(\d{4}|\d{2})\b", _text(cell), re.I)
                if fy:
                    year, finish = int(fy[1]), int(fy[2])
                    finish = (year // 100 * 100 + finish) if finish < 100 else finish
                    if finish == year + 1:
                        candidates.extend((date(year, 4, 1), date(finish, 3, 31)))
                for token in re.findall(r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}[-/.]\d{1,2}[-/.]\d{4})\b", _text(cell)):
                    try:
                        candidates.append(_date(token, None))
                    except ValueError:
                        continue
    inferred_start = candidates[0] if candidates else None
    inferred_end = candidates[-1] if candidates else None
    if inferred_start is not None and inferred_start == inferred_end:
        year = inferred_end.year if inferred_end.month >= 4 else inferred_end.year - 1
        inferred_start, inferred_end = date(year, 4, 1), date(year + 1, 3, 31)
        if inference_metadata is not None and not (financial_year_start and financial_year_end):
            inference_metadata["fy_assumed"] = True
    start, end = start or inferred_start, end or inferred_end
    if start is None or end is None:
        raise ValueError("financial_year_start and financial_year_end are required when not inferable")
    audit_time = timestamp or datetime.now(timezone.utc)
    lines = tuple(LedgerAccountLine(name.strip(), debit, credit, source_doc_id, audit_time)
                  for _, name, debit, credit in kept)
    return TrialBalance(TrialBalanceHeader(entity_name, start, end), lines)
