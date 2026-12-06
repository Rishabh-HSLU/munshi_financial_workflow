import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

import pymupdf
from openpyxl import Workbook
from openpyxl.styles import Border, PatternFill, Side

from checks.statutory_excel import verify_table_geometry
from checks.statutory_pdf import extract, page_rows
from checks.statutory_vectors import verify_vector_page


class ExcelGeometryTest(unittest.TestCase):
    def workbook(self):
        sheet = Workbook().active
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.fitToWidth = 1
        for col in "AB":
            sheet.column_dimensions[col].width = 24
        for start in (1, 6):
            for index, values in enumerate([("Particulars", "Amount"), ("Detail", 12), ("Grand Total", 12)]):
                for col, value in enumerate(values, 1):
                    cell = sheet.cell(start+index, col, value)
                    thin = Side(style="thin")
                    cell.border = Border(left=thin, right=thin, top=thin,
                                         bottom=Side(style="double" if index == 2 else "thin"))
                    if index == 0:
                        cell.fill = PatternFill("solid", fgColor="EEEEEE")
        return sheet

    def test_scoped_cells(self):
        verify_table_geometry(self.workbook())
        for cell, style, value in [
            ("B6", "fill", PatternFill()), ("A6", "border", Border()), ("B8", "border", Border()),
            ("A7", "border", Border(left=Side(style="thin"), bottom=Side(style="double"))),
            ("B8", "border", Border(left=Side(style="thin"), right=Side(style="thin"), bottom=Side(style="thin"))),
        ]:
            sheet = self.workbook()
            setattr(sheet[cell], style, value)
            with self.subTest(cell=cell, style=style), self.assertRaises(ValueError):
                verify_table_geometry(sheet)
        sheet = self.workbook()
        sheet["A7"].border = Border(left=Side(style="thin"))
        sheet["B7"].border = Border(right=Side(style="thin"))
        with self.assertRaisesRegex(ValueError, "divider"):
            verify_table_geometry(sheet)
        sheet = self.workbook()
        sheet.column_dimensions["A"].width = 3
        with self.assertRaisesRegex(ValueError, "fit the column"):
            verify_table_geometry(sheet)
        sheet = self.workbook()
        sheet.page_setup.fitToWidth = 2
        with self.assertRaisesRegex(ValueError, "one page wide"):
            verify_table_geometry(sheet)


class PdfGeometryTest(unittest.TestCase):
    def inspect(self, flaw):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "grid.pdf"
            with pymupdf.open() as doc:
                for n in range(2):
                    page = doc.new_page()
                    defect = flaw if n else None
                    if defect != "missing stamp":
                        pivot = pymupdf.Point(180, 300)
                        page.insert_text(pivot, "DRAFT", fontsize=40,
                                         color=(.2,)*3 if defect == "dark" else (.88,)*3,
                                         morph=(pivot, pymupdf.Matrix(0 if defect == "horizontal" else 45)))
                    for y in (50, 160):
                        broken = defect if y == 160 else None
                        if broken != "fill":
                            page.draw_rect((30,y,250,y+20), color=None, fill=(.9,)*3)
                        for x in (30,150,250):
                            if broken != "divider" or x != 150:
                                page.draw_line((x,y), (x,y+60))
                        page.draw_line((30,y),(250,y))
                        page.draw_line((30,y+40),(250,y+40))
                        if broken != "bottom":
                            page.draw_line((30,y+60),(250,y+60))
                        for i, (label, amount) in enumerate([("Particulars","Amount"),("Detail","12.00"),("Grand Total","12.00")]):
                            baseline = y+13+i*20
                            page.insert_text((35,baseline),label,fontsize=9)
                            page.insert_text((170,baseline),amount,fontsize=9)
                            if (i == 2 and broken != "total") or (i == 1 and broken == "detail"):
                                for gap in (3,5):
                                    page.draw_line((168,baseline+gap),(203,baseline+gap))
                doc.save(path)
            text = ET.fromstring(extract(path,"-nodiag","-bbox-layout")).findall(".//{*}page")
            with pymupdf.open(path) as doc:
                for page, words in zip(doc,text,strict=True):
                    verify_vector_page(page,page_rows(words),True)

    def test_vector_defects_on_second_page_and_table(self):
        self.inspect(None)
        for flaw in ("fill","divider","bottom","total","detail","dark","horizontal","missing stamp"):
            with self.subTest(flaw=flaw), self.assertRaises(ValueError):
                self.inspect(flaw)
