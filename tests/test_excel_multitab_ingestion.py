"""Multi-tab Excel ingestion: worksheet selection, number canonicalization, formulas.

Covers the Phase 3 ``phase3-multitab-excel-e2e`` behaviors on synthetic workbooks:
the populated Trial Balance tab is chosen over cover/notes tabs, native numbers are
canonicalized out of scientific notation and binary-float tails, uncached formulas
are evaluated deterministically, wrapped continuation rows and subtotal groups stay
exact, and workbooks with no input Trial Balance are rejected explicitly.
"""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from fastapi.testclient import TestClient
from openpyxl import Workbook

from src.api.main import app
from src.ingest.excel_trial_balance import _canonical_number_text


def _workbook_bytes(book: Workbook) -> bytes:
    data = BytesIO()
    book.save(data)
    return data.getvalue()


def _write_raw_xlsx(path: Path, sheet_xml: str) -> None:
    """Create a minimal .xlsx archive with verbatim numeric cell text."""
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '</Types>'
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        '</Relationships>'
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets>'
        '</workbook>'
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        '</Relationships>'
    )
    with ZipFile(path, "w") as archive:
        archive.writestr("[Content_Types].xml", content_types)
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet_xml)


class ExcelMultiTabIngestion(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)

    def ingest(self, book: Workbook, name: str = "workbook.xlsx"):
        return self.client.post("/ingest", files={"file": (name, _workbook_bytes(book))})

    def test_native_numbers_are_canonicalized_to_plain_decimals(self):
        self.assertEqual(_canonical_number_text("1.31E7"), "13100000")
        self.assertEqual(_canonical_number_text("2.565986205E7"), "25659862.05")
        self.assertEqual(_canonical_number_text("2125380767.2599999999"), "2125380767.26")
        self.assertEqual(_canonical_number_text("19080786.519999996"), "19080786.52")
        self.assertEqual(_canonical_number_text("123.456"), "123.456")
        self.assertEqual(_canonical_number_text("1100201"), "1100201")

    def test_raw_scientific_notation_and_float_tails_tie_out_exactly(self):
        path = Path(self.temp.name) / "raw-numbers.xlsx"
        _write_raw_xlsx(
            path,
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
            '<row r="1">'
            '<c r="A1" t="inlineStr"><is><t>Particulars</t></is></c>'
            '<c r="B1" t="inlineStr"><is><t>Debit</t></is></c>'
            '<c r="C1" t="inlineStr"><is><t>Credit</t></is></c>'
            '</row>'
            '<row r="2"><c r="A2" t="inlineStr"><is><t>Cash</t></is></c><c r="B2"><v>1.31E7</v></c></row>'
            '<row r="3"><c r="A3" t="inlineStr"><is><t>Capital</t></is></c>'
            '<c r="C3"><v>13100000.000000002</v></c></row>'
            '<row r="4"><c r="A4" t="inlineStr"><is><t>Total</t></is></c>'
            '<c r="B4"><v>1.31E7</v></c><c r="C4"><v>1.31E7</v></c></row>'
            '</sheetData></worksheet>',
        )
        response = self.client.post("/ingest", files={"file": ("raw-numbers.xlsx", path.read_bytes())})
        self.assertEqual(response.status_code, 200, response.text)
        lines = {line["account_name"]: line for line in response.json()["lines"]}
        self.assertEqual(Decimal(lines["Cash"]["current_year_debit"]), Decimal("13100000"))
        self.assertEqual(Decimal(lines["Capital"]["current_year_credit"]), Decimal("13100000"))

    def test_selects_populated_trial_balance_tab_and_skips_cover_and_notes(self):
        book = Workbook()
        cover = book.active
        cover.title = "Cover"
        cover.append(["Review pack - instructions only"])
        cover.append(["Prepared by CA"])
        notes = book.create_sheet("Notes")
        notes.append(["Note 1: accounting policies"])
        trial = book.create_sheet("Trial Balance")
        trial.append(["Particulars", "Debit", "Credit"])
        trial.append(["Cash", 100, 0])
        trial.append(["Capital", 0, 100])
        response = self.ingest(book)
        self.assertEqual(response.status_code, 200, response.text)
        lines = {line["account_name"]: line for line in response.json()["lines"]}
        self.assertEqual(set(lines), {"Cash", "Capital"})
        self.assertEqual(Decimal(lines["Cash"]["current_year_debit"]), Decimal("100"))

    def test_parent_subtotal_children_are_deduped_end_to_end(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Trial Balance"
        sheet.append(["Particulars", "Debit", "Credit"])
        sheet.append(["Current Assets", 100, 0])
        sheet.append(["Cash", 100, 0])
        sheet.append(["Capital", 0, 100])
        response = self.ingest(book)
        self.assertEqual(response.status_code, 200, response.text)
        names = [line["account_name"] for line in response.json()["lines"]]
        self.assertEqual(names, ["Cash", "Capital"])

    def test_uncached_formula_rows_are_evaluated_for_exact_tie_out(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Trial Balance"
        sheet.append(["Account", "Debit", "Credit"])
        sheet.append(["Cash", 18432.1, None])
        sheet.append(["Sales", None, 20000])
        sheet.append(["Opening deficit", None, "=SUM(B2:B3)-SUM(C2:C3)"])
        response = self.ingest(book)
        self.assertEqual(response.status_code, 200, response.text)
        lines = {line["account_name"]: line for line in response.json()["lines"]}
        self.assertEqual(Decimal(lines["Opening deficit"]["current_year_debit"]), Decimal("1567.9"))
        total_debit = sum(Decimal(line["current_year_debit"]) for line in response.json()["lines"])
        total_credit = sum(Decimal(line["current_year_credit"]) for line in response.json()["lines"])
        self.assertEqual(total_debit, total_credit)

    def test_wrapped_continuation_rows_and_bf_abbreviations_normalize(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Trial Balance"
        sheet.append(["Description", "Notes", "Dr", "Cr"])
        sheet.append(["Loss b/f", None, 241212.44, None])
        sheet.append([None, None, None, 241212.44])
        sheet.append(["Total", None, 241212.44, 241212.44])
        response = self.ingest(book)
        self.assertEqual(response.status_code, 200, response.text)
        lines = response.json()["lines"]
        self.assertEqual([line["account_name"] for line in lines], ["Loss", "Loss"])
        total_debit = sum(Decimal(line["current_year_debit"]) for line in lines)
        total_credit = sum(Decimal(line["current_year_credit"]) for line in lines)
        self.assertEqual(total_debit, total_credit)

    def test_headerless_financial_sheet_rejects_explicitly(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Trial Balance Retrival File"
        sheet.append(["HFM Pension Accounts", "Account Description", "HYTD", "YTD"])
        sheet.append(["P1", "Unit Capital", 100, 100])
        sheet.append(["P2", "Investments", 200, 200])
        response = self.ingest(book)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("could not find account and debit/credit columns", response.json()["detail"])

    def test_blank_template_without_money_rejects_explicitly(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Trial Balance Template"
        sheet.append(["Trial Balance Template"])
        sheet.append(["Account code", "Account name", "Opening balance debit", "Opening balance credit"])
        response = self.ingest(book)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("no monetary", response.json()["detail"].lower())

    def test_multiple_populated_tabs_are_not_chosen_silently(self):
        book = Workbook()
        first = book.active
        first.title = "Business A"
        first.append(["Particulars", "Debit", "Credit"])
        first.append(["Bank", 10, 0])
        first.append(["Capital", 0, 10])
        second = book.create_sheet("Business B")
        second.append(["Particulars", "Debit", "Credit"])
        second.append(["Bank", 20, 0])
        second.append(["Capital", 0, 20])
        response = self.ingest(book)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn("worksheet", response.json()["detail"].lower())


if __name__ == "__main__":
    unittest.main()
