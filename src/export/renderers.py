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
        "Difference", *stamp,
    ))
    metadata = (view.unit, view.layout, view.entity, view.period)
    for side in view.balance_sides:
        for row in side.rows:
            writer.writerow(("Balance Sheet", side.title, *row, *metadata, "", "", "", "", "", *stamp))
    for table in view.other_tables:
        if table.title == "Rounding Warnings":
            continue
        for row in table.rows:
            writer.writerow((table.title, "", *row, *metadata, "", "", "", "", "", *stamp))
    for warning in view.rounding_warnings:
        code, subtotal, period, rounded, children, difference = warning.row()
        writer.writerow(("Rounding Warnings", "", subtotal, "", "", "", *metadata,
                         code, period, rounded, children, difference, *stamp))
    return output.getvalue().encode("utf-8")


NUMBER_FORMAT = '[$-4009]#,##0.00;[$-4009](#,##0.00);[$-4009]0.00'


def indian(value):
    amount = Decimal(value)
    whole, fraction = format(abs(amount), ".2f").split(".")
    tail, rest = whole[-3:], whole[:-3]
    groups = []
    while rest:
        groups.insert(0, rest[-2:])
        rest = rest[:-2]
    text = ",".join((*groups, tail)) + "." + fraction
    return "(" + text + ")" if amount < 0 else text


def render_xlsx(view: Presentation) -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)
    locations, pending = {}, []
    inputs = workbook.create_sheet("Inputs")
    inputs.append((DRAFT_STAMP if view.draft else "Source amounts",))
    inputs.append(("Input", "Amount", "Description"))
    inputs.sheet_state = "hidden"
    for table in view.tables:
        sheet = workbook.create_sheet(table.title)
        sheet.sheet_view.showGridLines = False
        if view.draft:
            sheet.append((DRAFT_STAMP,))
            sheet.oddHeader.center.text = DRAFT_STAMP
        for text in (view.entity, table.title, view.period, f"INR in {view.unit}"):
            sheet.append((text,))
            sheet.cell(sheet.max_row, 1).data_type = "s"
        sheet.append(table.headers)
        header_row = sheet.max_row
        sheet.freeze_panes = f"A{header_row + 1}"
        sheet.print_title_rows = f"1:{header_row}"
        for displayed in table.rows:
            sheet.append(tuple(displayed))
            index = sheet.max_row
            locations[id(displayed)] = (sheet.title, index)
            for col, (value, heading) in enumerate(zip(displayed, table.headers), 1):
                cell = sheet.cell(index, col)
                if heading in ("CY", "PY", "Rounded subtotal", "Rounded children", "Difference") and value:
                    pending.append((cell, displayed, col, value))
                else:
                    cell.data_type = "s"
                    cell.alignment = Alignment(vertical="top", wrap_text=True)
            sheet.row_dimensions[index].height = max(22, 14 * (1 + len(str(displayed[0])) // 66))
        for col, heading in enumerate(table.headers, 1):
            sheet.column_dimensions[get_column_letter(col)].width = (
                24 if heading in ("CY", "PY", "Rounded subtotal", "Rounded children", "Difference")
                else 12 if heading == "Note" else 68
            )
        if table.title == "Balance Sheet":
            sheet.append(("",))
            sheet.append(("For Chartered Accountants", "", "For the management"))
            sheet.append(("Firm registration no.: __________", "", "Authorised signatory: __________"))
            sheet.append(("Membership no.: __________", "", "Date / place: __________"))
        sheet.print_area = f"A1:{get_column_letter(len(table.headers))}{sheet.max_row}"
    # Numeric leaf inputs remain editable. Every displayed aggregate links to its
    # immediate children; no cached totals or formulas containing literal totals.
    for cell, displayed, col, value in pending:
        links = getattr(displayed, "links", ())
        terms = []
        for child, sign in links:
            title, index = locations[id(child)]
            reference = "'" + title.replace("'", "''") + "'!" + get_column_letter(col) + str(index)
            coefficient = abs(sign)
            terms.append(("+" if sign >= 0 else "-") + reference
                         + ("*" + str(coefficient) if coefficient != 1 else ""))
        if terms:
            cell.value = "=" + "".join(terms).lstrip("+")
        else:
            inputs.append(("Source amount", Decimal(value), str(displayed[max(0, col - 3)]).strip()))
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
            label = str(cells[0].value or "")
            total = bool(re.search(r"total|subtotal|gross profit|net profit|closing balance", label, re.I))
            for cell in cells:
                cell.font = Font(name="Calibri", size=11, bold=total or cell.row <= 2, color="203449")
                cell.border = Border(bottom=Side(style="double" if total else "hair", color="A9B4BD"))
                if cell.data_type == "s":
                    cell.alignment = Alignment(wrap_text=True, vertical="top")
                if cell.data_type in ("f", "n") and cell.value is not None:
                    cell.number_format = NUMBER_FORMAT
                    cell.alignment = Alignment(horizontal="right", vertical="top")
                if cell.row == 2:
                    cell.fill = PatternFill("solid", fgColor="EDF1F4")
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
            self.cell(0, 6, DRAFT_STAMP, new_x="LMARGIN", new_y="NEXT")
        self.set_text_color(32, 52, 73)
        self.set_font(self.family, "B", 13)
        self.multi_cell(0, 7, self.view.entity, new_x="LMARGIN", new_y="NEXT")
        self.set_font(self.family, "B", 11)
        self.cell(0, 7, self.section, new_x="LMARGIN", new_y="NEXT")
        self.set_font(self.family, size=9)
        self.cell(0, 6, f"{self.view.period}  |  INR in {self.view.unit}", new_x="LMARGIN", new_y="NEXT")
        self.ln(4)

    def footer(self):
        self.set_y(-12)
        self.set_font(self.family, size=8)
        self.set_text_color(110, 120, 130)
        self.cell(0, 5, f"Page {self.page_no()}", align="R")


def render_pdf(view: Presentation) -> bytes:
    pdf = StatementPDF(view)
    pdf.set_auto_page_break(False)
    for table in view.tables:
        pdf.section = table.title
        pdf.add_page()
        sides = len(table.headers) // 4
        if table.title == "Rounding Warnings":
            ratios = (22, 76, 12, 28, 28, 24)
        else:
            ratios = (100, 14, 38, 38) if sides == 1 else (69, 13, 28, 28) * 2
        widths = [pdf.epw * r / sum(ratios) for r in ratios]

        def draw_row(values, heading=False):
            text = [indian(v) if not heading and v and table.headers[i] in ("CY", "PY", "Rounded subtotal", "Rounded children", "Difference") else v
                    for i, v in enumerate(values)]
            bold = heading or bool(re.search(r"total|net profit|gross profit|^Note \d+|closing balance", values[0], re.I))
            pdf.set_font(pdf.family, "B" if bold else "", 8 if sides > 1 else 9)
            heights = [pdf.multi_cell(w - 3, 4.5, t or " ", dry_run=True, output="HEIGHT") for w, t in zip(widths, text)]
            height = max(heights) + 4
            reserve = 14 if re.match(r"^Note \d+", values[0]) else 0
            if pdf.y + height + reserve > pdf.h - 20:
                pdf.add_page()
            y, x = pdf.y, pdf.l_margin
            for i, (w, t) in enumerate(zip(widths, text)):
                if heading:
                    pdf.set_fill_color(237, 241, 244)
                    pdf.rect(x, y, w, height, style="F")
                pdf.set_xy(x + 1.5, y + 1)
                align = "R" if table.headers[i] in ("CY", "PY", "Rounded subtotal", "Rounded children", "Difference") else "L"
                pdf.multi_cell(w - 3, 4.5, t or " ", align=align)
                if not heading and re.search(r"total|net profit|gross profit|closing balance", " ".join(values), re.I) and t and align == "R":
                    pdf.set_draw_color(45, 55, 65)
                    pdf.set_line_width(.18)
                    bottom = y + heights[i] + 1.2
                    pdf.line(x + 1, bottom, x + w - 1, bottom)
                    pdf.line(x + 1, bottom + .8, x + w - 1, bottom + .8)
                x += w
            pdf.set_xy(pdf.l_margin, y + height)

        draw_row(table.headers, True)
        for row in table.rows:
            draw_row(row)
        if table.title == "Balance Sheet":
            if pdf.y > pdf.h - 65:
                pdf.add_page()
            pdf.ln(10)
            pdf.set_font(pdf.family, size=9)
            for label in ("For Chartered Accountants                         For the management",
                          "Firm registration no.: __________                Authorised signatory: __________",
                          "Membership no.: __________                       Date / place: __________"):
                pdf.cell(0, 8, label, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())
