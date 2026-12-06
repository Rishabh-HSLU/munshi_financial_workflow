"""Render the shared display values without converting money to binary numbers."""

import csv
from io import BytesIO, StringIO
from decimal import Decimal
import re
from pathlib import Path

from fpdf import FPDF, FontFace
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .presentation import DRAFT_STAMP, Presentation


def render_csv(view: Presentation) -> bytes:
    output = StringIO(newline="")
    writer = csv.writer(output)
    stamp = (DRAFT_STAMP,) if view.draft else ()
    writer.writerow((
        "Statement", "Side", "Particulars", "Note", "CY", "PY", "Unit", "Layout",
        "Entity", "Financial year", "Code", "Period", "Rounded subtotal", "Rounded children",
        "Difference", "Inner", *stamp,
    ))
    metadata = (view.unit, view.layout, view.entity, view.period)

    def write_row(title, side, displayed):
        values = getattr(displayed, "face_values", displayed)
        inner = values[1] if getattr(displayed, "inner", False) else ""
        if inner:
            values = (values[0], "", *values[2:])
        writer.writerow((title, side, *values, *metadata, "", "", "", "", "", inner, *stamp))

    for side in view.balance_sides:
        for displayed in side.rows:
            write_row("Balance Sheet", side.title, displayed)
    for table in view.other_tables:
        if table.title == "Rounding Warnings":
            continue
        for displayed in table.rows:
            for part, offset in getattr(displayed, "parts", ((displayed, 0),)):
                write_row(table.title, ("Debit" if offset == 0 else "Credit") if len(table.headers) == 8 else "", part)
    for warning in view.rounding_warnings:
        code, subtotal, period, rounded, children, difference = warning.row()
        writer.writerow(("Rounding Warnings", "", subtotal, "", "", "", *metadata,
                         code, period, rounded, children, difference, "", *stamp))
    return output.getvalue().encode("utf-8")


NUMBER_FORMAT = '[$-4009]#,##0.00;[$-4009](#,##0.00);[$-4009]0.00'


def indian(value):
    amount = Decimal(value)
    whole, fraction = format(amount.copy_abs(), ".2f").split(".")
    tail, rest = whole[-3:], whole[:-3]
    groups = []
    while rest:
        groups.insert(0, rest[-2:])
        rest = rest[:-2]
    text = ",".join((*groups, tail)) + "." + fraction
    return "(" + text + ")" if amount < 0 else text


def disclosure_groups(table):
    groups = []
    for row in table.rows:
        if re.match(r"^(?:Working )?Note \d+", row[0], re.I):
            groups.append([row, []])
        elif groups:
            groups[-1][1].append(row)
        else:
            groups.append([None, [row]])
    return groups


def note_total_row(title):
    label = re.sub(r"^(?:Working )?Note \d+\s*[:\-]\s*", "", title[0], flags=re.I)
    if not re.match(r"^total(?:\s+|$)", label, re.I):
        label = "Total " + label
    return (label, *title[1:])


def integral_notes_text(view: Presentation) -> str:
    notes_rows = next((t.rows for t in view.other_tables if t.title == "Notes to Accounts"), ())
    count = sum(1 for item in notes_rows if re.match(r"^Note \d+", item[0], re.I))
    span = f" 1 to {count}" if count else ""
    return f"The accompanying Notes{span} form an integral part of these Financial Statements."


def render_xlsx(view: Presentation) -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)
    locations, pending = {}, []
    header_rows = {"Inputs": {2}}
    table_bounds = {}
    inputs = workbook.create_sheet("Inputs")
    inputs.append((DRAFT_STAMP if view.draft else "Source amounts",))
    inputs.append(("Input", "Amount", "Description"))
    inputs.sheet_state = "hidden"
    inputs.print_title_rows = "1:2"
    if view.draft:
        inputs.oddHeader.center.text = DRAFT_STAMP
    for table in view.tables:
        sheet = workbook.create_sheet(table.title)
        sheet.sheet_view.showGridLines = False
        if view.draft:
            sheet.append((DRAFT_STAMP,))
            sheet.oddHeader.center.text = DRAFT_STAMP
        for text in (view.entity.upper(), view.heading(table.title), f"INR in {view.unit}"):
            sheet.append((text,))
            sheet.cell(sheet.max_row, 1).data_type = "s"
        disclosure = table.title in ("Notes to Accounts", "Working Notes", "Pending CA Review")
        columns = [i for i, h in enumerate(table.headers) if not (disclosure and h == "Note")]
        if table.title in ("Notes to Accounts", "Working Notes") and table.rows:
            sheet.append((table.rows[0][0],))
        sheet.append(tuple("Amount" if table.headers[i] == "CY" else None if table.headers[i] == "PY" and not view.comparative else table.headers[i] for i in columns))
        header_row = sheet.max_row
        header_rows[sheet.title] = {header_row}
        bounds = []
        table_start = header_row
        sheet.freeze_panes = f"A{header_row + 1}"
        sheet.print_title_rows = f"1:{header_row}"
        grouped = disclosure_groups(table) if table.title in ("Notes to Accounts", "Working Notes") else []
        ordered = []
        if grouped:
            for group_index, (title, details) in enumerate(grouped):
                if group_index:
                    ordered.append(("title", title))
                ordered.extend(("row", detail) for detail in details)
                if title and any(title[2:]):
                    ordered.append(("total", title))
        else:
            ordered = [("row", item) for item in table.rows]
        for kind, displayed in ordered:
            if kind == "title":
                bounds.append((table_start, sheet.max_row))
                sheet.append(())
                sheet.append((displayed[0],))
                sheet.append(tuple("Amount" if table.headers[i] == "CY" else None if table.headers[i] == "PY" and not view.comparative else table.headers[i] for i in columns))
                table_start = sheet.max_row
                header_rows[sheet.title].add(table_start)
                continue
            parts = getattr(displayed, "parts", ((displayed, 0),))
            values = tuple(v for part, _ in parts for v in getattr(part, "face_values", part))
            if kind == "total":
                values = note_total_row(values)
            sheet.append(tuple(values[i] for i in columns))
            index = sheet.max_row
            for part, offset in parts:
                locations[id(part)] = (sheet.title, index, offset, columns)
            for col, source_index in enumerate(columns, 1):
                value, heading = values[source_index], table.headers[source_index]
                cell = sheet.cell(index, col)
                if heading in ("Inner", "CY", "PY", "Rounded subtotal", "Rounded children", "Difference") and value:
                    part, offset = next((part, offset) for part, offset in parts if offset <= source_index < offset + len(part))
                    pending.append((cell, part, source_index + 1 - offset, value))
                else:
                    cell.data_type = "s"
                    cell.alignment = Alignment(vertical="top", wrap_text=True)
            label_width = 26 if len(table.headers) == 8 else 60
            longest = max(len(str(values[c])) for c in range(0, len(values), 4))
            sheet.row_dimensions[index].height = max(22, 15 * (1 + longest // label_width))
        bounds.append((table_start, sheet.max_row))
        table_bounds[sheet.title] = (bounds, len(columns))
        for col, source_index in enumerate(columns, 1):
            heading = table.headers[source_index]
            if heading == "PY" and not view.comparative:
                sheet.column_dimensions[get_column_letter(col)].hidden = True
            sheet.column_dimensions[get_column_letter(col)].width = (
                (19 if len(table.headers) == 8 else 23)
                if heading in ("Inner", "CY", "PY", "Rounded subtotal", "Rounded children", "Difference")
                else 10 if heading == "Note" else 26 if len(table.headers) == 8 else 60
            )
        if table.title in ("Balance Sheet", "Statement of P&L", "Income & Expenditure Account"):
            sheet.append(("",))
            notes_line = integral_notes_text(view)
            sheet.append((notes_line,))
            label_width = 26 if len(table.headers) == 8 else 60
            sheet.row_dimensions[sheet.max_row].height = max(22, 15 * (1 + len(notes_line) // label_width))
            gap = ("",) * (3 if len(table.headers) == 8 else 1)
            for ca, management in (("For Chartered Accountants", view.management),
                                   ("Firm registration no.: __________", "Authorised signatory: __________"),
                                   ("Membership no.: __________", "Date / place: __________")):
                sheet.append((ca, *gap, management))
                sheet.row_dimensions[sheet.max_row].height = 34
        sheet.print_area = f"A1:{get_column_letter(len(columns))}{sheet.max_row}"
    # Numeric leaf inputs remain editable. Every displayed aggregate links to its
    # immediate children; no cached totals or formulas containing literal totals.
    workings = {}

    def link_reference(child, col):
        source_col = 4 if col == 4 else (2 if getattr(child, "inner", False) else 3)
        if id(child) in locations:
            title, index, offset, child_columns = locations[id(child)]
            return "'" + title.replace("'", "''") + "'!" + get_column_letter(child_columns.index(offset + source_col - 1) + 1) + str(index)
        key = (id(child), source_col)
        if key not in workings:
            label = str(child[0]).strip()
            tag = label if source_col != 4 else f"{label} (PY)"
            expression = build_expression(getattr(child, "links", ()), col)
            if expression:
                inputs.append(("Working", None, tag))
                inputs.cell(inputs.max_row, 3).data_type = "s"
                op = "MAX(0," + expression + ")" if getattr(child, "operation", None) == "positive" else "SUM(" + expression + ")"
                inputs.cell(inputs.max_row, 2).value = "=" + op
            else:
                inputs.append(("Source amount", Decimal(child[source_col - 1] or "0"), "Working result"))
                inputs.cell(inputs.max_row, 3).data_type = "s"
            workings[key] = f"Inputs!B{inputs.max_row}"
        return workings[key]

    def build_expression(links, col):
        terms = []
        for child, sign in links:
            reference = link_reference(child, col)
            coefficient = sign.copy_abs() if isinstance(sign, Decimal) else abs(sign)
            terms.append(("+" if sign >= 0 else "-") + reference
                         + ("*" + str(coefficient) if coefficient != 1 else ""))
        return "".join(terms).lstrip("+")

    for cell, displayed, col, value in pending:
        expression = build_expression(getattr(displayed, "links", ()), col)
        if expression:
            cell.value = "=" + ("MAX(0," + expression + ")" if getattr(displayed, "operation", None) == "positive" else "SUM(" + expression + ")")
        else:
            inputs.append(("Source amount", Decimal(value), str(displayed[max(0, col - 3)]).strip()))
            inputs.cell(inputs.max_row, 3).data_type = "s"
            cell.value = f"=Inputs!B{inputs.max_row}"
    inputs.column_dimensions["A"].width = 24
    inputs.column_dimensions["C"].width = 68
    inputs.column_dimensions["B"].width = 24
    inputs.print_area = f"A1:C{inputs.max_row}"
    for sheet in workbook:
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A4
        sheet.page_setup.orientation = "landscape" if view.layout == "horizontal" else "portrait"
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
        sheet.oddFooter.center.text = "Page &P of &N"
        for cells in sheet:
            label = " ".join(str(cell.value) for cell in cells if cell.data_type == "s" and cell.value)
            total = bool(re.search(r"total|subtotal|gross profit|net profit|closing balance", label, re.I))
            for cell in cells:
                heading = cell.row in header_rows[sheet.title]
                note = bool(re.match(r"^Note \d+", str(cells[0].value or "")))
                cell.font = Font(name="Calibri", size=11, bold=total or heading or note or cell.row <= 2, color="203449")
                rule = Side(style="thin", color="1F2937")
                grand = bool(re.search(r"\btotal (?:equity and liabilities|assets)\b", label, re.I))
                bounds, width = table_bounds.get(sheet.title, ([(2, sheet.max_row)], sheet.max_column))
                bound = next(((start, end) for start, end in bounds if start <= cell.row <= end), None)
                if bound and cell.column <= width:
                    bottom = Side(style="double" if grand else "thin", color="1F2937") if heading or total or cell.row == bound[1] else None
                    cell.border = Border(left=rule, right=rule, top=rule if heading or total else None, bottom=bottom)
                if cell.data_type == "s":
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
                if cell.data_type in ("f", "n") and cell.value is not None:
                    cell.number_format = NUMBER_FORMAT
                    cell.alignment = Alignment(horizontal="right", vertical="top")
                if cell.row in (1, 2) and sheet.title != "Inputs":
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                if cell.row == 3 and sheet.title != "Inputs":
                    cell.alignment = Alignment(horizontal="right")
                if bound and cell.column <= width and cell.column > 1 and str(sheet.cell(bound[0], cell.column).value or "").lower() == "note":
                    cell.alignment = Alignment(horizontal="center", vertical="top")
                if heading:
                    cell.fill = PatternFill("solid", fgColor="E5E7EB")
    # Keep the statement first when the workbook is opened.
    workbook._sheets.remove(inputs)
    workbook._sheets.append(inputs)
    workbook.active = 0
    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


class StatementPDF(FPDF):
    def __init__(self, view: Presentation):
        super().__init__(orientation="landscape" if view.layout == "horizontal" else "portrait")
        self.view = view
        self.section = ""
        self.family = "Helvetica"
        self.core_fonts_encoding = "cp1252"
        self.alias_nb_pages()
        font_directory = Path("/usr/share/fonts/truetype/dejavu")
        regular = font_directory / "DejaVuSans.ttf"
        bold = font_directory / "DejaVuSans-Bold.ttf"
        if regular.is_file() and bold.is_file():
            self.family = "DejaVu"
            self.add_font(self.family, fname=regular)
            self.add_font(self.family, style="B", fname=bold)

    def header(self):
        if self.view.draft:
            with self.rotation(45, self.w / 2, self.h / 2):
                self.set_font(self.family, "B", 62)
                self.set_text_color(228, 231, 234)
                self.set_xy(self.w / 2 - 45, self.h / 2 - 14)
                self.cell(90, 28, "DRAFT", align="C")
            self.set_xy(self.l_margin, self.t_margin)
            self.set_font(self.family, "B", 8)
            self.set_text_color(110, 120, 130)
            self.cell(0, 6, DRAFT_STAMP, align="C", new_x="LMARGIN", new_y="NEXT")
        self.set_text_color(32, 52, 73)
        self.set_font(self.family, "B", 13)
        self.multi_cell(0, 7, self.view.entity.upper(), align="C", new_x="LMARGIN", new_y="NEXT")
        self.set_font(self.family, "B", 11)
        self.cell(0, 7, self.view.heading(self.section), align="C", new_x="LMARGIN", new_y="NEXT")
        self.set_font(self.family, size=9)
        self.cell(0, 6, f"INR in {self.view.unit}", align="R", new_x="LMARGIN", new_y="NEXT")
        self.ln(4)

    def footer(self):
        self.set_y(-12)
        self.set_font(self.family, size=8)
        self.set_text_color(110, 120, 130)
        self.cell(0, 5, f"Page {self.page_no()} of {{nb}}", align="R")


def render_pdf(view: Presentation) -> bytes:
    pdf = StatementPDF(view)
    pdf.set_auto_page_break(False)
    for table in view.tables:
        pdf.section = table.title
        pdf.add_page()
        sides = len(table.headers) // 4
        line_h = 4.0 if view.layout == "horizontal" and sides > 1 else 4.5
        pad = 3.0 if view.layout == "horizontal" else 4.0
        if table.title == "Rounding Warnings":
            ratios = (22, 70, 18, 28, 28, 24)
        else:
            ratios = (100, 14, 38, 38) if sides == 1 else (52, 29, 29, 28) * 2
        disclosure = table.title in ("Notes to Accounts", "Working Notes", "Pending CA Review")
        visible = [i for i, h in enumerate(table.headers) if (h != "PY" or view.comparative) and not (disclosure and h == "Note")]
        ratios = [ratios[i] for i in visible]
        widths = [pdf.epw * r / sum(ratios) for r in ratios]

        def row_metrics(values, heading=False):
            if not heading:
                parts = getattr(values, "parts", ((values, 0),))
                values = tuple(v for part, _ in parts for v in getattr(part, "face_values", part))
            text = [indian(v) if not heading and v and table.headers[i] in ("Inner", "CY", "PY", "Rounded subtotal", "Rounded children", "Difference") else v
                    for i, v in enumerate(values)]
            text = [("Amount" if heading and text[i] == "CY" else text[i]) for i in visible]
            side_labels = (values[0], values[4]) if len(values) == 8 and sides == 2 else (values[0],)
            bold = heading or any(
                re.search(r"total|net profit|net surplus|net loss|net deficit|closing balance|^(?:I|II)\. |^(?:Equity|Liabilities|Assets)$", label, re.I)
                for label in side_labels
            ) or bool(re.search(r"gross profit", values[0], re.I))
            pdf.set_font(pdf.family, "B" if bold else "", 8 if sides > 1 else 9)
            heights = [pdf.multi_cell(w - 3, line_h, t or " ", dry_run=True, output="HEIGHT") for w, t in zip(widths, text)]
            return values, text, side_labels, bold, heights, max(heights) + pad

        def draw_row(values, heading=False):
            values, text, side_labels, bold, heights, height = row_metrics(values, heading)
            reserve = 14 if re.match(r"^Note \d+", values[0]) else 0
            if pdf.y + height + reserve > pdf.h - 20:
                pdf.line(pdf.l_margin, pdf.y, pdf.l_margin + pdf.epw, pdf.y)
                pdf.add_page()
                draw_row(table.headers, True)
                pdf.set_font(pdf.family, "B" if bold else "", 8 if sides > 1 else 9)
            if not heading and any(re.search(r"total|closing balance|net profit|net surplus|net loss|net deficit", label, re.I) for label in side_labels):
                pdf.set_draw_color(31, 41, 55)
                pdf.line(pdf.l_margin, pdf.y, pdf.l_margin + pdf.epw, pdf.y)
            y, x = pdf.y, pdf.l_margin
            for i, (w, t) in enumerate(zip(widths, text)):
                if heading:
                    pdf.set_fill_color(229, 231, 235)
                    pdf.rect(x, y, w, height, style="F")
                pdf.set_draw_color(31, 41, 55)
                pdf.set_line_width(.15)
                pdf.line(x, y, x, y + height)
                pdf.line(x + w, y, x + w, y + height)
                if heading:
                    pdf.line(x, y, x + w, y)
                    pdf.line(x, y + height, x + w, y + height)
                pdf.set_xy(x + 1.5, y + 1)
                align = "R" if table.headers[visible[i]] in ("Inner", "CY", "PY", "Rounded subtotal", "Rounded children", "Difference") else "C" if table.headers[visible[i]] == "Note" else "L"
                pdf.multi_cell(w - 3, line_h, t or " ", align=align)
                grand_balance = table.title == "Balance Sheet" and any(
                    re.search(r"\btotal (?:(?:(?:equity|capital) (?:and|&) )?liabilities|assets)\b", label, re.I)
                    for label in side_labels
                )
                grand_pnl = table.title in ("Statement of P&L", "Income & Expenditure Account") and any(
                    re.search(r"\bnet (?:profit|surplus|loss|deficit)\b", label, re.I)
                    for label in side_labels
                )
                if not heading and (grand_balance or grand_pnl) and t and align == "R":
                    pdf.set_draw_color(45, 55, 65)
                    pdf.set_line_width(.18)
                    bottom = y + heights[i] + 1.2
                    pdf.line(x + 1, bottom, x + w - 1, bottom)
                    pdf.line(x + 1, bottom + .8, x + w - 1, bottom + .8)
                x += w
            pdf.set_xy(pdf.l_margin, y + height)

        groups = disclosure_groups(table) if table.title in ("Notes to Accounts", "Working Notes") else []
        if groups:
            page_top = pdf.y
            for title, details in groups:
                total = note_total_row(title) if title and any(title[2:]) else None
                group_h = ((6 if title else 0) + row_metrics(table.headers, True)[5]
                           + sum(row_metrics(item)[5] for item in details)
                           + (row_metrics(total)[5] if total else 0))
                needed = group_h if group_h <= pdf.h - 20 - page_top else 35
                if pdf.y > page_top and pdf.y + needed > pdf.h - 20:
                    pdf.add_page()
                if title:
                    pdf.set_font(pdf.family, "B", 9)
                    pdf.cell(0, 6, title[0], new_x="LMARGIN", new_y="NEXT")
                draw_row(table.headers, True)
                for index, item in enumerate(details):
                    if total and index == len(details) - 1:
                        if pdf.y + row_metrics(item)[5] + row_metrics(total)[5] > pdf.h - 20:
                            pdf.line(pdf.l_margin, pdf.y, pdf.l_margin + pdf.epw, pdf.y)
                            pdf.add_page()
                            draw_row(table.headers, True)
                    draw_row(item)
                if total:
                    draw_row(total)
                pdf.line(pdf.l_margin, pdf.y, pdf.l_margin + pdf.epw, pdf.y)
                pdf.ln(4)
        else:
            draw_row(table.headers, True)
            for item in table.rows:
                draw_row(item)
            pdf.line(pdf.l_margin, pdf.y, pdf.l_margin + pdf.epw, pdf.y)
        if table.title in ("Balance Sheet", "Statement of P&L", "Income & Expenditure Account"):
            notes_text = integral_notes_text(view)
            pdf.set_font(pdf.family, size=9)
            notes_h = pdf.multi_cell(0, 5, notes_text, dry_run=True, output="HEIGHT")
            sig_row_h = 7 if view.layout == "horizontal" else 8
            block_h = 3 + notes_h + 3 + 3 * sig_row_h
            if pdf.y + block_h > pdf.h - 15:
                pdf.add_page()
            pdf.ln(3)
            pdf.set_font(pdf.family, size=9)
            pdf.multi_cell(0, 5, notes_text, new_x="LMARGIN", new_y="NEXT")
            pdf.ln(3)
            for ca, management in (("For Chartered Accountants", view.management),
                                   ("Firm registration no.: __________", "Authorised signatory: __________"),
                                   ("Membership no.: __________", "Date / place: __________")):
                y = pdf.y
                pdf.set_xy(pdf.l_margin, y)
                pdf.cell(pdf.epw / 2, sig_row_h, ca)
                pdf.set_xy(pdf.w / 2 + 3, y)
                pdf.cell(pdf.epw / 2 - 3, sig_row_h, management)
                pdf.set_xy(pdf.l_margin, y + sig_row_h)
    return bytes(pdf.output())
