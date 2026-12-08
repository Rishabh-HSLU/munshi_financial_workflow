import re
from decimal import Decimal, InvalidOperation, localcontext
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from zipfile import ZipFile
import xml.etree.ElementTree as ET

from src.engine.suspense_validator import reject_opening_difference
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader, _money

_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
        "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
        "p": "http://schemas.openxmlformats.org/package/2006/relationships"}
_FOOTER = re.compile(r"(?:^\s*total(?:\s+(?:debit|credit))?\s*$|\bgrand\s+total\b|\bcarried\s+forward\b|\bbrought\s+forward\b|\bpage\s+\d+\b)", re.I)

def _column_index(reference: str) -> int:
    letters = re.match(r"[A-Z]+\s*", reference.upper())
    if not letters:
        raise ValueError(f"invalid cell reference: {reference}")
    value = 0
    for char in letters.group().strip():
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
            book.release_resources()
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
                    value = str(value)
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
                fmt = re.sub(r'"[^\"]*"|\\.|\[[^\]]*\]', '', formats.get(code, ''))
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
        if header is not None:
            return rows, header, columns
    if first is not None:
        return first, None, None
    raise ValueError("No trial balance found in workbook")

# Corpus accounting: FY inference support
financial_year_start: date | None = None
financial_year_end: date | None = None
inferred_fy_start: date | None = None
inferred_fy_end: date | None = None

def _read_excel(path: Path, source_doc_id: str, entity_name: str | None = None, inference_metadata: dict | None = None) -> TrialBalance:
    """Read Excel workbook into canonical TrialBalance.
    Supports both .xlsx and .xls files with deterministic parsing.
    """
    if path.is_file():
        try:
            import openpyxl
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError("reading .xlsx requires openpyxl") from exc
        wb = openpyxl.load_workbook(path, data_only=True)
        sheet_count = len(wb.sheetnames)
    else:
        raise ValueError(f"Excel file not found: {path}")
    rows, header_row, header_cols = _select_workbook_rows(path)
    if header_row is None:
        raise ValueError("No header row found in workbook")
    account_col, debit_col, credit_col, closing_col = header_cols
    if account_col is None:
        raise ValueError("Particulars/Account column not found")
    # First pass: scan all sheets for date cells to infer FY
    for sheet_index in range(sheet_count):
        ws = wb.worksheets[sheet_index] if hasattr(wb, "worksheets") else wb.sheet_by_index(sheet_index)
        for row in ws.iter_rows(min_row=1, max_row=50, min_col=1, max_col=ws.max_column if hasattr(ws, "max_column") else ws.ncols):
            for cell in row:
                cell_val = cell.value if hasattr(cell, "value") else cell
                if cell_val and hasattr(cell_val, "date") and cell_val.date:
                    cell_date = cell_val.date
                    if inferred_fy_start is None or cell_date < inferred_fy_start:
                        inferred_fy_start = cell_date
                    if inferred_fy_end is None or cell_date > inferred_fy_end:
                        inferred_fy_end = cell_date
    # Infer Indian FY (April-March) from date range
    if inferred_fy_start and inferred_fy_end:
        if inferred_fy_end.month == 3 and inferred_fy_end.day == 31:
            inferred_start = date(inferred_fy_end.year - 1, 4, 1)
            inferred_end = inferred_fy_end
            if financial_year_start is None:
                financial_year_start = inferred_start
                financial_year_end = inferred_end
    # Second pass: extract ledger lines
    ledger_lines: list[LedgerAccountLine] = []
    for row in rows:
        if not row:
            continue
        account_name = _text(row[account_col]) if account_col < len(row) else ""
        debit_raw = _text(row[debit_col]) if debit_col is not None and debit_col < len(row) else ""
        credit_raw = _text(row[credit_col]) if credit_col is not None and credit_col < len(row) else ""
        # Skip footer rows
        if re.search(r"\btotal\b|\bgross\b|\bgrand\b|\bcarried\b", account_name, re.I):
            continue
        debit = _amount(debit_raw) if debit_raw else Decimal("0")
        credit = _amount(credit_raw) if credit_raw else Decimal("0")
        # Apply Dr/Cr direction from amount parsing
        ledger_lines.append(LedgerAccountLine(
            account_name=account_name,
            current_year_debit=debit if debit >= 0 else Decimal("0"),
            current_year_credit=credit if credit >= 0 else Decimal("0"),
            previous_year_debit=Decimal("0"),
            previous_year_credit=Decimal("0"),
            source_doc_id=source_doc_id,
            timestamp="",
            line_number=len(ledger_lines) + 1
        ))
    if not ledger_lines:
        raise ValueError("No ledger lines extracted")
    # Apply FY inference if available
    if inferred_fy_start and inferred_fy_end and financial_year_start is None:
        financial_year_start = inferred_fy_start
        financial_year_end = inferred_fy_end
    header = TrialBalanceHeader(entity_name or path.stem, financial_year_start, financial_year_end)
    return TrialBalance(header, tuple(ledger_lines))