"""Inspect original OOXML styles/formulas and independently recalculate in Calc."""

import re
import shutil
import subprocess

from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.utils import get_column_letter

from checks.statutory_layout import (
    Item,
    NUMBER,
    line,
    require,
    verify_balance,
    verify_movement,
    verify_tshape,
    verify_statutory_text,
    verify_npo,
)
from checks.statutory_pdf import extract, verify_llp_text


def convert(path, fmt):
    exe = shutil.which("libreoffice")
    require(exe, "Install LibreOffice Calc to recalculate and print the F14 workbook.")
    target = path.parent / "calc"
    target.mkdir(exist_ok=True)
    subprocess.run(
        [
            exe,
            "-env:UserInstallation=" + (target / "profile").resolve().as_uri(),
            "--headless",
            "--convert-to",
            fmt,
            "--outdir",
            str(target),
            str(path.resolve()),
        ],
        check=True,
        capture_output=True,
        timeout=90,
    )
    result = target / (path.stem + "." + fmt)
    require(result.exists(), f"Ensure Calc can open and convert the workbook to {fmt}.")
    return result


def aggregate_names(statement):
    names = set()

    def visit(node):
        if node.get("children"):
            names.add(node["name"].casefold())
            for child in node["children"]:
                visit(child)

    for node in [*statement["sections"], statement["profit_and_loss"]]:
        visit(node)
    return names


def verify_printed_stress(printed, draft):
    """Inspect Calc's actual page breaks, including continued long-note tables."""
    pages = [page for page in printed.split("\f") if page.strip()]
    require(pages, "Print at least one workbook page.")
    note_pages = 0
    for index, page in enumerate(pages, 1):
        require(bool(re.search(r"\bDRAFT\b", page, re.I)) == draft,
                f"Mark draft workbook print page {index} and clear the stamp on finals.")
        if re.search(r"\bbranch\b", page, re.I):
            note_pages += 1
            if note_pages > 1:
                require(any(re.search(r"particulars|description", row, re.I) and
                            re.search(r"amount|rupees|rs\.?|2026", row, re.I)
                            for row in page.splitlines()[:12]),
                        f"Repeat the Notes table header on workbook print page {index}.")
    require(note_pages >= 2, "Paginate the workbook stress ledger across multiple Notes pages.")


def verify_excel(path, case, horizontal, draft, statement):
    book = load_workbook(path)
    require(any(c.data_type == "f" and re.search(r"\bSUM\s*\(", c.value, re.I) for sheet in book for row in sheet for c in row), "Use live SUM formulas.")
    require(any(c.data_type == "f" for sheet in book for row in sheet for c in row),
            "Replace static workbook totals with live formulas referencing detail cells.")
    values = load_workbook(convert(path, "xlsx"), data_only=True)
    printed = extract(convert(path, "pdf"), "-layout").decode()
    verify_printed_stress(printed, draft)
    require(
        "###" not in printed
        and re.search(r"\d{1,2}(?:,\d{2})+,\d{3}\.\d{2}", printed)
        and re.search(r"\([\d,]+\.\d{2}\)", printed),
        "Set printable amount widths and Indian formats with parentheses for negatives.",
    )
    rows, ledger_names = [], set()
    formula_cells = set()
    aggregates = aggregate_names(statement)
    for sheet in book:
        require(
            sheet.page_setup.paperSize
            and sheet.page_setup.orientation
            and sheet.print_area
            and sheet.sheet_properties.pageSetUpPr.fitToPage
            and sheet.page_setup.fitToWidth == 1,
            f"{sheet.title}: set a paper size, orientation, print area and fit to one page wide.",
        )
        amount_cols = {
            c.column
            for row in sheet
            for c in row
            if c.data_type == "f"
            or (
                c.data_type == "n"
                and isinstance(c.value, (int, float))
                and ("0.0" in c.number_format or "#" in c.number_format)
            )
        }
        require(
            any(c.font.bold and c.has_style for row in sheet for c in row if isinstance(c.value, str)),
            f"{sheet.title}: style the table headings.",
        )
        require(
            any(
                c.border
                and any(
                    getattr(c.border, s) and getattr(c.border, s).style
                    for s in ("left", "right", "bottom", "top")
                )
                for row in sheet
                for c in row
                if c.value is not None
            ),
            f"{sheet.title}: add table borders.",
        )
        populated = [c for row in sheet for c in row if c.value is not None]
        require(any(c.fill.patternType == "solid" and c.fill.fgColor.type in ("rgb", "indexed", "theme") for c in populated),
                f"{sheet.title}: shade table headers.")
        for side in ("left", "right", "top", "bottom"):
            require(any(getattr(c.border, side) and getattr(c.border, side).style for row in sheet for c in row),
                    f"{sheet.title}: draw the {side} table border.")
        require(any(c.border.left and c.border.left.style and c.column > 1 for row in sheet for c in row),
                f"{sheet.title}: draw vertical column dividers.")
        for row in sheet:
            label = " ".join(str(c.value) for c in row if isinstance(c.value, str) and c.data_type != "f")
            is_grand = bool(re.search(r"grand total|total\s+(?:(?:equity|capital)\s+(?:and|&)\s+)?liabilities|total\s+assets", label, re.I))
            for c in row:
                double = (c.border.bottom and c.border.bottom.style == "double") or c.font.underline in ("double", "doubleAccounting")
                require(not double or is_grand, f"{sheet.title}!{c.coordinate}: reserve double rules for statement grand totals.")
        rows.append([Item(sheet.title, 0, 0, 1, 1)])
        for row in sheet:
            items, aggregate, total = [], False, False
            for cell in row:
                v = cell.value
                if v is None:
                    continue
                col = cell.column
                if isinstance(v, str) and cell.data_type != "f":
                    label = v.strip().casefold()
                    require(
                        not NUMBER.fullmatch(label)
                        or (col not in amount_cols and label.isdigit() and len(label) <= 4),
                        f"{sheet.title}!{cell.coordinate}: write the amount as numeric.",
                    )
                    if not NUMBER.fullmatch(label):
                        aggregate = label in aggregates
                        total = bool(
                            re.search(
                                r"\b(?:total|subtotal|gross profit|net profit|closing balance)\b", label
                            )
                        )
                    if v.strip() in case.names:
                        ledger_names.add(v.strip())
                        width = sheet.column_dimensions[get_column_letter(col)].width
                        require(
                            width >= len(v.strip()) or cell.alignment.wrap_text,
                            f"{sheet.title}!{cell.coordinate}: wrap or widen the ledger label.",
                        )
                    printable = v
                else:
                    if cell.data_type == "f":
                        require(
                            any(t.subtype == "RANGE" for t in Tokenizer(v).items),
                            f"{sheet.title}!{cell.coordinate}: reference the underlying amounts in this formula.",
                        )
                    result = values[sheet.title][cell.coordinate]
                    require(
                        result.data_type != "e", f"{sheet.title}!{cell.coordinate}: repair the formula error."
                    )
                    printable = str(result.value)
                    if col in amount_cols:
                        require(
                            isinstance(result.value, (int, float)) and not isinstance(result.value, bool),
                            f"{sheet.title}!{cell.coordinate}: supply a numeric amount or working formula.",
                        )
                        require(
                            not (aggregate or total) or cell.data_type == "f",
                            f"{sheet.title}!{cell.coordinate}: calculate this subtotal from its detail.",
                        )
                        require(
                            not (total and re.search(r"grand total|total\s+(?:(?:equity|capital)\s+(?:and|&)\s+)?liabilities|total\s+assets", " ".join(str(c.value) for c in row if c.value is not None), re.I))
                            or (cell.border.bottom and cell.border.bottom.style == "double")
                            or cell.font.underline in ("double", "doubleAccounting"),
                            f"{sheet.title}!{cell.coordinate}: double-underline the total.",
                        )
                        fmt = cell.number_format
                        require(
                            "(" in fmt
                            and ")" in fmt
                            and (
                                re.search(r"[#0],(?:[#0]{2},)+[#0]{3}", fmt)
                                or re.search(r"en-IN|4009", fmt, re.I)
                            ),
                            f"{sheet.title}!{cell.coordinate}: apply an Indian-grouped accounting number format.",
                        )
                        require(
                            sheet.column_dimensions[get_column_letter(col)].width
                            >= len(f"{abs(result.value):,.2f}"),
                            f"{sheet.title}!{cell.coordinate}: widen the amount column.",
                        )
                item = Item(printable, col, cell.row, col + 1, cell.row + 1)
                items.append(item)
                if cell.data_type == "f":
                    formula_cells.add(id(item))
            if items:
                rows.append(items)
    verify_statutory_text("\n".join(line(r) for r in rows), case)
    require(ledger_names == set(case.names), "Preserve every long branch name in Excel notes.")
    verify_balance(rows, case, horizontal)
    txt = "\n".join(line(r) for r in rows)
    require(
        bool(re.search(r"\bDRAFT\b", txt, re.I)) == draft,
        "Mark draft workbooks and clear the stamp on finals.",
    )
    if case.entity == "npo":
        verify_npo(rows, case, formula_cells)
    if horizontal and case.entity != "npo":
        verify_tshape(rows, case, formula_cells)
    if case.entity == "llp":
        verify_llp_text(txt)
        verify_movement(rows, case)
