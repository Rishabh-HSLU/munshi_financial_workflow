"""Read a common single-sheet Excel trial balance into canonical records.

The reader intentionally uses only the Python standard library. It supports
the Open XML workbook format (.xlsx) and legacy BIFF workbooks (.xls).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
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
_FOOTER = re.compile(r"(?:^\s*totals?(?:\s+(?:debit|credit))?\s*$|\bgrand\s+total\b|\bcarried\s+forward\b|\bbrought\s+forward\b|\bpage\s+\d+\b)", re.I)
_SCIENTIFIC_NUMBER_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$")

# Generic Tally-style group headings used to disambiguate single-child subtotal
# rows from flat ledgers that merely share an amount with the next row.
_SUBTOTAL_GROUP_NAMES = frozenset({
    "bank accounts", "bank od a/c", "bank occ a/c", "branch / divisions", "branch/divisions",
    "capital", "capital account", "cash in hand", "cash-in-hand", "current assets",
    "current liabilities", "deposits (asset)", "direct expenses", "direct incomes",
    "duties & taxes", "duties and taxes", "fixed assets", "indirect expenses",
    "indirect incomes", "investments", "loans & advances (asset)", "loans (liability)",
    "misc. expenses (asset)", "provisions", "purchase accounts", "purchases",
    "reserves & surplus", "sales", "sales accounts", "secured loans", "stock-in-hand",
    "sundry creditors", "sundry debtors", "unsecured loans",
})

_ACCOUNT_HEADER_WORDS = ("particular", "account", "ledger", "name", "description")
_MONEY_HEADER_RE = re.compile(r"debit|credit|closing|\bbal(?:ance)?\b|\bdr\b|\bcr\b|\bamount\b", re.I)


def _canonical_number_text(raw: str) -> str:
    """Render a native spreadsheet number as plain decimal text (never scientific notation).

    Native spreadsheet numbers are IEEE-754 doubles written with up to 17 significant
    digits, so ``1.31E7`` and binary-float tails such as ``2125380767.2599999999`` reach
    downstream stages as text. The exact stored value is the shortest decimal string that
    round-trips to the same double; normalizing to it keeps the strict Stage 2/3 "no
    scientific notation in amounts" rule for OCR text and stops float tails from breaking
    exact Decimal tie-out.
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
    # Snap binary-arithmetic noise that is within a fraction of an ULP of a
    # paise-rounded amount (e.g. 19080786.519999996 -> 19080786.52).
    rounded = canonical.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if abs(canonical - rounded) <= max(Decimal("1e-9"), abs(canonical) * Decimal("1e-14")):
        canonical = rounded
    return format(canonical.normalize(), "f")


def _formula_cell_value(
    formula: str,
    values: dict[tuple[int, int], Decimal],
    rows: list[list[object]],
    row_number_to_index: dict[int, int],
) -> Decimal | None:
    """Evaluate a simple spreadsheet formula (SUM ranges plus + - * / and parentheses).

    Only deterministic arithmetic is supported. Anything else (IF, lookups, text, errors)
    returns ``None`` and leaves the cell empty, exactly as an uncached formula cell would
    behave for the deterministic pipeline.
    """
    tokens: list[str] = []
    index = 0
    text = formula.strip().lstrip("=")
    while index < len(text):
        char = text[index]
        if char.isspace():
            index += 1
            continue
        if char in "+-*/():,":
            tokens.append(char)
            index += 1
            continue
        match = re.match(r"\$?[A-Za-z]{1,3}\$?\d+", text[index:])
        if match:
            tokens.append(match.group(0).replace("$", "").upper())
            index += match.end()
            continue
        match = re.match(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", text[index:])
        if match:
            tokens.append(match.group(0))
            index += match.end()
            continue
        match = re.match(r"[A-Za-z]+", text[index:])
        if match:
            tokens.append(match.group(0).upper())
            index += match.end()
            continue
        return None

    def _column_index(reference: str) -> int:
        letters = re.match(r"[A-Z]+", reference)
        if not letters:
            raise ValueError(reference)
        value = 0
        for char in letters.group():
            value = value * 26 + ord(char) - 64
        return value - 1

    def _cell_value(reference: str) -> Decimal:
        letters = re.match(r"[A-Z]+", reference)
        row_number = int(reference[len(letters.group()):])
        row_idx = row_number_to_index.get(row_number)
        col_idx = _column_index(reference)
        if row_idx is None:
            return Decimal(0)
        if (row_idx, col_idx) in values:
            return values[(row_idx, col_idx)]
        if row_idx < len(rows) and col_idx < len(rows[row_idx]):
            raw = rows[row_idx][col_idx]
            if raw not in (None, ""):
                try:
                    return Decimal(str(raw))
                except InvalidOperation as exc:
                    raise ValueError(reference) from exc
        return Decimal(0)

    position = 0

    def _parse_expression() -> Decimal:
        nonlocal position
        value = _parse_term()
        while position < len(tokens) and tokens[position] in "+-":
            operator = tokens[position]
            position += 1
            other = _parse_term()
            value = value + other if operator == "+" else value - other
        return value

    def _parse_term() -> Decimal:
        nonlocal position
        value = _parse_factor()
        while position < len(tokens) and tokens[position] in "*/":
            operator = tokens[position]
            position += 1
            other = _parse_factor()
            if operator == "/":
                if other == 0:
                    raise ValueError("division by zero")
                value = value / other
            else:
                value = value * other
        return value

    def _parse_factor() -> Decimal:
        nonlocal position
        if position >= len(tokens):
            raise ValueError("unexpected end of formula")
        token = tokens[position]
        if token in "+-":
            position += 1
            value = _parse_factor()
            return value if token == "+" else -value
        if token == "(":
            position += 1
            value = _parse_expression()
            if position >= len(tokens) or tokens[position] != ")":
                raise ValueError("unbalanced parentheses")
            position += 1
            return value
        if token in ("SUM", "MAX", "MIN"):
            function = token
            position += 1
            if position >= len(tokens) or tokens[position] != "(":
                raise ValueError(f"{function} requires parentheses")
            position += 1
            arguments: list[Decimal] = []
            while True:
                if position + 2 < len(tokens) and re.fullmatch(r"[A-Z]{1,3}\d+", tokens[position]) and tokens[position + 1] == ":":
                    start, end = tokens[position], tokens[position + 2]
                    position += 3
                    start_letters = re.match(r"[A-Z]+", start).group()
                    end_letters = re.match(r"[A-Z]+", end).group()
                    if start_letters != end_letters:
                        raise ValueError("unsupported range")
                    first_row = int(start[len(start_letters):])
                    last_row = int(end[len(end_letters):])
                    if last_row < first_row:
                        raise ValueError("reversed range")
                    for row_number in range(first_row, last_row + 1):
                        arguments.append(_cell_value(f"{start_letters}{row_number}"))
                else:
                    arguments.append(_parse_expression())
                if position < len(tokens) and tokens[position] == ",":
                    position += 1
                    continue
                break
            if position >= len(tokens) or tokens[position] != ")":
                raise ValueError(f"unbalanced {function} parentheses")
            position += 1
            if not arguments:
                raise ValueError(f"{function} requires arguments")
            if function == "SUM":
                return sum(arguments, Decimal(0))
            return max(arguments) if function == "MAX" else min(arguments)
        if re.fullmatch(r"\$?[A-Z]{1,3}\$?\d+", token):
            position += 1
            return _cell_value(token)
        if re.fullmatch(r"\d+(?:\.\d+)?(?:[eE][+-]?\d+)?", token):
            position += 1
            return Decimal(token)
        raise ValueError(f"unsupported token {token!r}")

    try:
        result = _parse_expression()
    except (ValueError, InvalidOperation, ZeroDivisionError):
        return None
    if position != len(tokens) or not result.is_finite():
        return None
    return result


def _evaluate_formulas(
    rows: list[list[object]],
    formulas: dict[tuple[int, int], str],
    row_numbers: list[int] | None = None,
) -> None:
    """Fill uncached formula cells in place with their deterministically evaluated value.

    Footer/Total rows stay untouched: Stage 3 expects uncached Total cells in
    adjusted-derived spreadsheets to be empty and validates the ledger lines instead.
    """
    if not formulas:
        return
    row_number_to_index = {number: idx for idx, number in enumerate(row_numbers or range(1, len(rows) + 1))}
    footer_rows = {
        row_idx
        for row_idx, row in enumerate(rows)
        if any(re.fullmatch(r"\s*(?:grand\s+)?totals?(?:\s+(?:debit|credit))?\s*", str(cell), re.I)
               for cell in row if cell not in (None, ""))
    }
    values: dict[tuple[int, int], Decimal] = {}
    for row_idx, row in enumerate(rows):
        for col_idx, raw in enumerate(row):
            if raw in (None, ""):
                continue
            try:
                values[(row_idx, col_idx)] = Decimal(str(raw))
            except InvalidOperation:
                continue
    pending = {key: formula for key, formula in formulas.items() if key[0] not in footer_rows}
    for _ in range(12):
        progressed = False
        for (row_idx, col_idx), formula in list(pending.items()):
            result = _formula_cell_value(formula, values, rows, row_number_to_index)
            if result is None:
                continue
            values[(row_idx, col_idx)] = result
            while len(rows[row_idx]) <= col_idx:
                rows[row_idx].append(None)
            rows[row_idx][col_idx] = _canonical_number_text(format(result, "f"))
            del pending[(row_idx, col_idx)]
            progressed = True
        if not progressed:
            break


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
        row_numbers: list[int] = []
        formulas: dict[tuple[int, int], str] = {}
        for row in sheet.findall(".//m:sheetData/m:row", _NS):
            row_numbers.append(int(row.attrib.get("r", len(rows) + 1)))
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
                    elif not raw and kind in (None, "n"):
                        formula = cell.findtext("m:f", default="", namespaces=_NS)
                        if formula:
                            formulas[(len(rows), index)] = formula
                cells[index] = value
            rows.append(cells)
        _evaluate_formulas(rows, formulas, row_numbers)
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
                            if any(word in cell for word in _ACCOUNT_HEADER_WORDS)), None)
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


def _resolve_amount_columns(header_row, account_col, debit_col, credit_col, closing_col):
    """Resolve optional single amount column and adjusted-derived component columns."""
    del account_col
    amount_col = closing_col if closing_col is not None else next((i for i, cell in enumerate(header_row)
                       if any(token in _text(cell).lower() for token in ("balance", "amount"))), None)
    labels = [" ".join(_text(cell).lower().split()) for cell in header_row]
    raw_columns = [next((i for i, label in enumerate(labels) if label == name), None) for name in
                   ("unadjusted dr", "adjustment dr", "unadjusted cr", "adjustment cr")]
    derive_adjusted = all(i is not None for i in raw_columns) and debit_col is not None and labels[debit_col].startswith("adjusted")
    return amount_col, raw_columns, derive_adjusted


def _row_amounts(
    row,
    *,
    debit_col,
    credit_col,
    closing_col,
    amount_col,
    raw_columns,
    derive_adjusted,
    financial_columns,
):
    """Return exact `(debit, credit)` for one ledger row, or None when the row carries none."""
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
        if val < 0:
            credit = abs(val)
        else:
            debit = val
    else:
        return None
    if not debit and not credit and not any(i < len(row) and _text(row[i]) for i in financial_columns):
        return None
    return debit, credit


def _normalized_name(name: str) -> str:
    return " ".join(name.casefold().split())


def _is_group_heading(name: str) -> bool:
    normalized = _normalized_name(name).rstrip(":")
    for group in _SUBTOTAL_GROUP_NAMES:
        if normalized == group or normalized.startswith((group + " ", group + "(", group + " -", group + "-")):
            return True
    return False


def _project_hierarchy_rows(rows, header_row, columns):
    """Mark exact subtotal children with indentation so leaf balances survive dedup.

    Real Indian Excel Trial Balances export a group heading followed by its child
    ledgers (sometimes repeating the same name, or splitting amounts across a wrapped
    continuation row). The raw grid is retained for Stage 1, and any row whose
    debit/credit exactly equals the sum of a contiguous run of following ledger rows
    has that run indented one level deeper so Stage 3's bottom-up deduplication keeps
    the leaf closing balances and drops the subtotal. A flat ledger that merely shares
    an amount with the next row is never treated as a parent unless the next row
    repeats the same name or the row reads as a generic accounting group heading.
    """
    account_col, debit_col, credit_col, closing_col = columns
    amount_col, raw_columns, derive_adjusted = _resolve_amount_columns(header_row, *columns)
    financial_columns = [i for i in (debit_col, credit_col, closing_col, *(raw_columns if derive_adjusted else ())) if i is not None]
    header_position = next((i for i, row in enumerate(rows) if row is header_row), None)
    if header_position is None:
        return rows
    output = [list(row) for row in rows]
    # Normalize reference-column labels (e.g. "Notes") to the singular forms the
    # downstream schema vocabulary understands.
    header_cells = output[header_position]
    for col in range(len(header_cells)):
        label = _text(header_cells[col])
        if re.fullmatch(r"notes?(?:\s*no\.?)?", label, re.I):
            header_cells[col] = "Note"
    entries: list[tuple[int, str, Decimal, Decimal]] = []
    previous_name = ""
    for row_index in range(header_position + 1, len(output)):
        row = output[row_index]
        name = _text(row[account_col]) if account_col < len(row) else ""
        if not name:
            if previous_name and any(cell not in (None, "") for cell in row):
                try:
                    continuation = _row_amounts(
                        row,
                        debit_col=debit_col,
                        credit_col=credit_col,
                        closing_col=closing_col,
                        amount_col=amount_col,
                        raw_columns=raw_columns,
                        derive_adjusted=derive_adjusted,
                        financial_columns=financial_columns,
                    )
                except ValueError:
                    continuation = None
                one_sided = continuation is not None and (continuation[0] == 0) != (continuation[1] == 0)
                if one_sided:
                    # Wrapped continuation row: reuse the previous ledger label so its
                    # amounts stay attributed instead of tripping a Stage-3 flag.
                    while len(row) <= account_col:
                        row.append(None)
                    row[account_col] = previous_name
                    name = previous_name
                else:
                    continue
            else:
                continue
        if _FOOTER.search(name) or _normalized_name(name) in {"particulars", "account name", "ledger name", "description"}:
            continue
        # Page-continuation abbreviations are not part of a ledger name; leaving them in
        # makes Stage 3 treat a real opening balance row as page furniture.
        normalized_label = " ".join(re.sub(r"\b[bc]\s*/\s*[fo]\b\.?", "", name, flags=re.I).split())
        if normalized_label and normalized_label != name:
            name = normalized_label
            while len(row) <= account_col:
                row.append(None)
            row[account_col] = name
        try:
            amounts = _row_amounts(
                row,
                debit_col=debit_col,
                credit_col=credit_col,
                closing_col=closing_col,
                amount_col=amount_col,
                raw_columns=raw_columns,
                derive_adjusted=derive_adjusted,
                financial_columns=financial_columns,
            )
        except ValueError:
            continue
        if amounts is None:
            continue
        previous_name = name
        entries.append((row_index, name, amounts[0], amounts[1]))

    levels: dict[int, int] = {}
    total = len(entries)
    for pos in range(total - 1, -1, -1):
        row_index, name, dr, cr = entries[pos]
        if dr == 0 and cr == 0:
            continue
        remaining_dr, remaining_cr = dr, cr
        matched_end = None
        matched_count = 0
        first_child_name = ""
        for nxt in range(pos + 1, total):
            child = entries[nxt]
            child_dr, child_cr = child[2], child[3]
            if child_dr == 0 and child_cr == 0:
                continue
            if not first_child_name:
                first_child_name = child[1]
            remaining_dr -= child_dr
            remaining_cr -= child_cr
            matched_count += 1
            if remaining_dr < 0 or remaining_cr < 0 or matched_count > 200:
                break
            if remaining_dr == 0 and remaining_cr == 0:
                matched_end = nxt
                break
        if matched_end is None:
            continue
        same_name = _normalized_name(first_child_name) == _normalized_name(name)
        if matched_count == 1 and not same_name and not _is_group_heading(name):
            continue
        # Mark the matched block one hierarchy level deeper: Stage 1 keeps the raw grid
        # and Stage 3's bottom-up deduplication then retains the leaf closing balances
        # and drops the exact subtotal.
        for child_pos in range(pos + 1, matched_end + 1):
            child_index = entries[child_pos][0]
            levels[child_index] = levels.get(child_index, 0) + 1
    for row_index, level in levels.items():
        if level <= 0:
            continue
        row = output[row_index]
        name = _text(row[account_col])
        if name:
            row[account_col] = "  " * level + name
    return output


def _has_loose_header(rows) -> bool:
    """True when a worksheet has an account+amount header band Stage 2 may still resolve."""
    for row in rows[:40]:
        normalized = [" ".join(_text(cell).lower().split()) for cell in row]
        has_account = any(any(word in cell for word in _ACCOUNT_HEADER_WORDS) for cell in normalized)
        has_money = any(_MONEY_HEADER_RE.search(cell) for cell in normalized)
        if has_account and has_money:
            return True
    return False


def _looks_like_headerless_financial_table(rows) -> bool:
    """True when a worksheet has an account column plus monetary data but no money header.

    Such a sheet is a financial table the deterministic schema cannot map (e.g. a fund
    balance-sheet retrieval), so the reader refuses explicitly instead of falling through
    to an AI schema request.
    """
    for row_index, row in enumerate(rows[:30]):
        for col_index, cell in enumerate(row):
            text = " ".join(_text(cell).lower().split())
            if not text or not any(word in text for word in _ACCOUNT_HEADER_WORDS):
                continue
            monetary = 0
            for later in rows[row_index + 1: row_index + 40]:
                for other_index, other in enumerate(later):
                    if other_index == col_index or other in (None, ""):
                        continue
                    try:
                        if _amount(other):
                            monetary += 1
                    except ValueError:
                        continue
                if monetary >= 2:
                    return True
    return False


def _select_workbook_rows(path):
    candidates, populated, first = [], [], None
    loose = False
    headerless_table = False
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
            loose = loose or _has_loose_header(rows)
            headerless_table = headerless_table or _looks_like_headerless_financial_table(rows)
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
    if choices:
        chosen = choices[0]
        header, columns = _find_header(chosen)
        if header is not None and columns is not None:
            chosen = _project_hierarchy_rows(chosen, header, columns)
        return chosen
    if loose:
        return first
    if headerless_table:
        raise ValueError("could not find account and debit/credit columns")
    return first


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
    amount_col, raw_columns, derive_adjusted = _resolve_amount_columns(header_row, *header_index)
    financial_columns = [i for i in (debit_col, credit_col, closing_col, *(raw_columns if derive_adjusted else ())) if i is not None]
    parsed: list[tuple[int, str, Decimal, Decimal]] = []
    header_position = next(i for i, row in enumerate(rows) if row is header_row)
    for row_index, row in enumerate(rows[header_position + 1:]):
        raw_name = str(row[account_col]) if account_col < len(row) and row[account_col] is not None else ""
        name = raw_name.strip()
        if parsed and re.fullmatch(r"(?:grand\s+)?totals?(?:\s+(?:debit|credit))?", name, re.I):
            break
        if not name or _FOOTER.search(name):
            continue
        reject_opening_difference(name)
        values = [_text(cell) for cell in row]
        if not any(values):
            continue
        if name.lower() in {"particulars", "account name", "ledger name"}:
            continue
        amounts = _row_amounts(
            row,
            debit_col=debit_col,
            credit_col=credit_col,
            closing_col=closing_col,
            amount_col=amount_col,
            raw_columns=raw_columns,
            derive_adjusted=derive_adjusted,
            financial_columns=financial_columns,
        )
        if amounts is None:
            continue
        parsed.append((row_index, raw_name, amounts[0], amounts[1]))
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
