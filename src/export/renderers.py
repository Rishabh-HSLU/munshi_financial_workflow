"""Render the shared display values without converting money to binary numbers."""

import csv
from io import BytesIO, StringIO
from pathlib import Path

from fpdf import FPDF, FontFace
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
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


def render_xlsx(view: Presentation) -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)
    for table in view.tables:
        sheet = workbook.create_sheet(table.title)
        sheet.sheet_view.showGridLines = False
        if view.draft:
            sheet.append((DRAFT_STAMP,))
            sheet.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(table.headers))
            sheet["A1"].font = Font(bold=True, color="A51929")
            sheet.oddHeader.center.text = DRAFT_STAMP
        for text in (view.entity, view.period, f"INR in {view.unit}"):
            sheet.append((text,))
            sheet.cell(sheet.max_row, 1).data_type = "s"
        sheet.append(table.headers)
        header_row = sheet.max_row
        for cell in sheet[header_row]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="203449")
        sheet.freeze_panes = f"A{header_row + 1}"
        for row in table.rows:
            sheet.append(row)
            for cell, header in zip(sheet[sheet.max_row], table.headers):
                # Excel's numeric cells have a 15-significant-digit ceiling.
                # String cells keep all displayed digits and prevent formulas.
                cell.data_type = "s"
                if header in ("CY", "PY", "Rounded subtotal", "Rounded children", "Difference"):
                    cell.alignment = Alignment(horizontal="right")
        for index, header in enumerate(table.headers, 1):
            width = max(len(header), *(len(row[index - 1]) for row in table.rows), 0)
            sheet.column_dimensions[get_column_letter(index)].width = min(100, max(10, width + 3))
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
            self.set_font(self.family, "B", 12)
            self.set_text_color(165, 25, 41)
            self.cell(0, 7, DRAFT_STAMP, new_x="LMARGIN", new_y="NEXT")
        self.set_text_color(32, 52, 73)
        self.set_font(self.family, "B", 12)
        self.multi_cell(0, 7, self.view.entity, new_x="LMARGIN", new_y="NEXT")
        self.cell(0, 7, self.section, new_x="LMARGIN", new_y="NEXT")
        self.set_font(self.family, size=9)
        self.cell(0, 6, f"{self.view.period}  |  INR in {self.view.unit}", new_x="LMARGIN", new_y="NEXT")
        self.ln(2)


def render_pdf(view: Presentation) -> bytes:
    pdf = StatementPDF(view)
    for table in view.tables:
        pdf.section = table.title
        pdf.add_page()
        pdf.set_font(pdf.family, size=8)
        if table.title == "Rounding Warnings":
            widths = (23, 37, 8, 12, 12, 10)
            align = ("LEFT", "LEFT", "CENTER", "RIGHT", "RIGHT", "RIGHT")
        else:
            sides = len(table.headers) // 4
            widths = (49, 9, 21, 21) * sides
            align = ("LEFT", "CENTER", "RIGHT", "RIGHT") * sides
        with pdf.table(
            col_widths=widths, text_align=align, line_height=4, padding=1,
            headings_style=FontFace(emphasis="BOLD", color=255, fill_color=(32, 52, 73)),
        ) as pdf_table:
            pdf_table.row(table.headers)
            for row in table.rows:
                pdf_table.row(row)
    return bytes(pdf.output())
