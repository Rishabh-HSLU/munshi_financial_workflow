"""Exercise F8 end to end using the approved F7 entity fixtures."""

import csv
from dataclasses import replace
from decimal import Decimal as D, Inexact, localcontext
from io import BytesIO, StringIO
import re
import subprocess
import unittest

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pydantic import TypeAdapter

from src.api.main import app
from src.engine.balance_sheet import PartnerTerms, compile_balance_sheet
from src.engine.trial_balance import TrialBalance
from src.export import export_statement

from test_balance_sheet import FIXTURES, load_fixture


def fixture(name):
    tb, mappings = load_fixture(name)
    entity_type = "company_schedule_iii" if name == "company" else name
    partners = {"Alice": PartnerTerms(D("62.5")), "Ben": PartnerTerms(D("37.5"))} if name == "partnership" else None
    return tb, dict(entity_type=entity_type, mappings=mappings, partners=partners)


def csv_rows(content):
    return list(csv.DictReader(StringIO(content.decode("utf-8"))))


def pdf_pages(content):
    return subprocess.run(["pdftotext", "-layout", "-", "-"], input=content, capture_output=True,
                          check=True).stdout.decode("utf-8").strip("\f").split("\f")


def xlsx_rows(workbook, sheet):
    return tuple(workbook[sheet].values)


def with_income(tb, income):
    sales = next(line for line in tb.lines if line.account_name == "Sales")
    delta = income - sales.current_year_credit
    return TrialBalance(tb.header, tuple(
        replace(line, current_year_credit=income) if line.account_name == "Sales"
        else replace(line, current_year_debit=line.current_year_debit + delta) if line.account_name == "Bank"
        else line for line in tb.lines
    ))


class ExportTests(unittest.TestCase):
    def test_round_trip_all_entities_and_layouts(self):
        for name, display_total in (("company", "1.95"), ("partnership", "122.00"), ("proprietorship", "64.00")):
            tb, options = fixture(name)
            statement = compile_balance_sheet(tb, **options)
            unit = "hundreds" if name == "company" else "rupees"
            for layout in ("vertical",) if name == "company" else ("vertical", "horizontal"):
                with self.subTest(name=name, layout=layout):
                    exports = {fmt: export_statement(statement, fmt, unit=unit, layout=layout)
                               for fmt in ("xlsx", "csv", "pdf")}
                    book = load_workbook(BytesIO(exports["xlsx"].content), read_only=True)
                    rows = xlsx_rows(book, "Balance Sheet")
                    total_col = 4 if layout == "horizontal" else 0
                    total_row = next(row for row in rows if row[total_col] == "Total Assets")
                    self.assertEqual(total_row[0] == "Total Equity and Liabilities", layout == "horizontal")
                    self.assertTrue(total_row[total_col + 2].startswith("="))
                    self.assertEqual(total_row[total_col + 3] is None, name == "proprietorship")
                    self.assertIn("Statement of P&L", book.sheetnames)
                    self.assertEqual("P&L Appropriation" in book.sheetnames, name == "partnership")
                    self.assertTrue(any(row[0] and row[0].strip() == "Bank"
                                        for row in xlsx_rows(book, "Notes to Accounts")))
                    flat = csv_rows(exports["csv"].content)
                    total = next(row for row in flat if row["Particulars"] == "Total Assets")
                    self.assertEqual((total["CY"], total["Side"], total["Layout"]),
                                     (display_total, "Assets", layout))
                    self.assertEqual(total["PY"] == "", name == "proprietorship")
                    pages = pdf_pages(exports["pdf"].content)
                    self.assertIn("Balance Sheet", pages[0])
                    self.assertIn(display_total, pages[0])
                    self.assertIn("Statement of P&L", "\n".join(pages))
                    self.assertIn("Notes to Accounts", "\n".join(pages))
                    self.assertIn("Bank", "\n".join(pages))
                    if layout == "horizontal":
                        heading = next(line for line in pages[0].splitlines() if "Equity and Liabilities" in line)
                        self.assertLess(heading.index("Equity"), heading.index("Assets"))
                    if name == "partnership":
                        self.assertIn("P&L Appropriation", "\n".join(pages))

    def test_schedule_iii_gates_include_exact_income_boundary(self):
        tb, options = fixture("company")
        for income, valid, invalid in (
            (D("999999999.999"), ("hundreds", "thousands", "lakhs", "millions"), ("rupees", "crores")),
            (D("1000000000"), ("lakhs", "millions", "crores"), ("rupees", "hundreds", "thousands")),
        ):
            result = compile_balance_sheet(with_income(tb, income), **options)
            for unit in valid:
                export_statement(result, "csv", unit=unit)
            for unit in invalid:
                with self.assertRaisesRegex(ValueError, "Schedule III unit"):
                    export_statement(result, "csv", unit=unit, allow_draft=True)
            with self.assertRaisesRegex(ValueError, "vertical"):
                export_statement(result, "csv", layout="horizontal", allow_draft=True)

    def test_round_half_up_and_structured_warning_without_plug(self):
        tb, options = fixture("proprietorship")
        bank = next(line for line in tb.lines if line.account_name == "Bank")
        lines = (*with_income(tb, D("10.010")).lines,
                 replace(bank, account_name="Second bank", current_year_debit=D(".005")))
        lines = tuple(replace(line, current_year_debit=D("64.005")) if line.account_name == "Bank"
                      else line for line in lines)
        options["mappings"]["Second bank"] = options["mappings"]["Bank"]
        result = compile_balance_sheet(TrialBalance(tb.header, lines), **options)
        with localcontext() as context:
            context.prec = 2
            context.traps[Inexact] = True
            exported = export_statement(result, "csv")
        warning = next(w for w in exported.rounding_warnings if w.subtotal.endswith("Bank balances"))
        self.assertEqual((warning.period, warning.rounded_subtotal, warning.rounded_children, warning.difference),
                         ("CY", D("64.01"), D("64.02"), D(".01")))
        rows = csv_rows(exported.content)
        self.assertEqual(next(row["CY"] for row in rows if row["Particulars"] == "Total Assets"), "64.01")
        self.assertTrue(any(row["Code"] == "rounding_warning" and row["Difference"] == "0.01" for row in rows))
        book = load_workbook(BytesIO(export_statement(result, "xlsx").content), read_only=True)
        self.assertTrue(any(row[0] == "rounding_warning" for row in xlsx_rows(book, "Rounding Warnings")))
        pages = pdf_pages(export_statement(result, "pdf").content)
        self.assertIn("Rounding Warnings", pages[-1])
        self.assertRegex(pages[-1], r"Code\s+Subtotal\s+Period\s+Rounded")

    def test_pdf_polish_note_totals_integral_notes_and_horizontal_layout(self):
        for name, layout in (("company", "vertical"), ("partnership", "horizontal")):
            with self.subTest(name=name, layout=layout):
                tb, options = fixture(name)
                unit = "hundreds" if name == "company" else "rupees"
                statement = compile_balance_sheet(tb, **options)
                pdf = export_statement(statement, "pdf", unit=unit, layout=layout).content
                pages = pdf_pages(pdf)
                full_text = "\n".join(pages)
                self.assertNotIn("Total Total ", full_text)
                self.assertIn("Total Expenses", full_text)

                bs_page = next(p for p in pages if "Balance Sheet as at" in p)
                pnl_page = next(p for p in pages if "Statement of P&L for the year ended" in p)
                for page in (bs_page, pnl_page):
                    match = re.search(r"The accompanying Notes 1 to \d+ form an integral part of these Financial Statements\.", page)
                    self.assertIsNotNone(match, page)
                    self.assertLess(match.start(), page.index("For Chartered Accountants"))

                book = load_workbook(BytesIO(export_statement(statement, "xlsx", unit=unit, layout=layout).content), read_only=True)
                notes_labels = [str(row[0]) for row in xlsx_rows(book, "Notes to Accounts") if row and row[0]]
                self.assertFalse(any("Total Total " in label for label in notes_labels))
                self.assertIn("Total Expenses", notes_labels)
                if layout == "horizontal":
                    notes_pages = [p for p in pages if "Notes to Accounts" in p]
                    self.assertFalse(any("Net Profit or Loss" in p for p in notes_pages))
                    self.assertNotIn("Net Profit or Loss", notes_labels)

        tb, options = fixture("partnership")
        costs = next(line for line in tb.lines if line.account_name == "Costs")
        extras = tuple(replace(costs, account_name=f"Indirect expense {i:02}", current_year_debit=D("1"), previous_year_debit=D("0")) for i in range(1, 11))
        lines = tuple(replace(line, current_year_debit=line.current_year_debit - D("10")) if line.account_name == "Bank" else line for line in tb.lines) + extras
        for extra in extras:
            options["mappings"][extra.account_name] = options["mappings"]["Costs"]
        long_pnl = compile_balance_sheet(TrialBalance(tb.header, lines), **options)
        pages = pdf_pages(export_statement(long_pnl, "pdf", layout="horizontal").content)
        pnl_pages = [p for p in pages if "Statement of P&L for the year ended" in p]
        self.assertEqual(len(pnl_pages), 1)
        self.assertIn("Total debit", pnl_pages[0])
        self.assertIn("For Chartered Accountants", pnl_pages[0])
        self.assertLess(pnl_pages[0].index("form an integral part"), pnl_pages[0].index("For Chartered Accountants"))

    def test_draft_requires_opt_in_and_retains_quarantine_metadata(self):
        tb, options = fixture("proprietorship")
        del options["mappings"]["Bank"]
        statement = compile_balance_sheet(tb, **options, mode="draft")
        for fmt in ("xlsx", "csv", "pdf"):
            with self.assertRaisesRegex(ValueError, "allow_draft=true"):
                export_statement(statement, fmt)
        book = load_workbook(BytesIO(export_statement(statement, "xlsx", allow_draft=True).content))
        self.assertTrue(book.sheetnames)
        book.close()
        self.assertFalse(statement.is_final_ready)
        self.assertEqual(statement.pending_ca_review.amounts.cy, D("64"))
        self.assertEqual(statement.balance_difference.cy, D("-64"))
        rows = csv_rows(export_statement(statement, "csv", allow_draft=True).content)
        self.assertEqual(next(row["CY"] for row in rows if row["Particulars"] == "Total Assets"), "0.00")
        pages = pdf_pages(export_statement(statement, "pdf", allow_draft=True).content)
        self.assertGreater(len(pages), 1)
        self.assertTrue(all(page.strip() for page in pages))


class ApiTests(unittest.TestCase):
    client = TestClient(app)

    def assert_string_money(self, value):
        self.assertNotIsInstance(value, float)
        if isinstance(value, dict):
            for key, item in value.items():
                if key in {"cy", "py", "current_year_debit", "current_year_credit",
                           "previous_year_debit", "previous_year_credit", "amount"} and item is not None:
                    self.assertIsInstance(item, str)
                    self.assertTrue(D(item).is_finite())
                self.assert_string_money(item)
        elif isinstance(value, list):
            for item in value:
                self.assert_string_money(item)

    def test_ingest_health_and_compile_export_all_entities(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})
        for filename in ("indian_trial_balance.xlsx", "legacy_trial_balance.xls", "multipage_trial_balance.pdf"):
            with self.subTest(filename=filename), (FIXTURES / filename).open("rb") as upload:
                response = self.client.post("/ingest", files={"file": (filename, upload)}, data={
                    "source_doc_id": filename, "financial_year_start": "2025-04-01",
                    "financial_year_end": "2026-03-31",
                })
                self.assertEqual(response.status_code, 200, response.text)
                self.assert_string_money(response.json())

        for name in ("company", "partnership", "proprietorship"):
            tb, options = fixture(name)
            payload = TypeAdapter(dict).dump_python(dict(trial_balance=tb, **options), mode="json")
            compiled = self.client.post("/compile", json=payload)
            self.assertEqual(compiled.status_code, 200, compiled.text)
            self.assert_string_money(compiled.json())
            self.assertTrue(compiled.json()["is_final_ready"])
            for layout in ("vertical",) if name == "company" else ("vertical", "horizontal"):
                for fmt, prefix in (("xlsx", b"PK"), ("csv", b"Statement,Side"), ("pdf", b"%PDF")):
                    with self.subTest(name=name, layout=layout, fmt=fmt):
                        response = self.client.post(f"/export/{fmt}", params={"layout": layout}, json=payload)
                        self.assertEqual(response.status_code, 200, response.text[:500])
                        self.assertTrue(response.content.startswith(prefix))
                        self.assertIn(f".{fmt}", response.headers["content-disposition"])

    def test_api_rejects_numeric_money_and_enforces_export_gates(self):
        tb, options = fixture("company")
        payload = TypeAdapter(dict).dump_python(dict(trial_balance=tb, **options), mode="json")
        for params in ({"unit": "rupees"}, {"layout": "horizontal"}):
            self.assertEqual(self.client.post("/export/csv", params=params, json=payload).status_code, 422)
        payload["mode"] = "draft"
        self.assertEqual(self.client.post("/export/csv", json=payload).status_code, 422)
        self.assertEqual(self.client.post("/export/csv?allow_draft=1", json=payload).status_code, 422)
        draft = self.client.post("/export/csv?allow_draft=true", json=payload)
        self.assertEqual(draft.status_code, 200, draft.text)
        self.assertTrue(csv_rows(draft.content))
        compiled = self.client.post("/compile", json=payload)
        self.assertEqual(compiled.status_code, 200)
        self.assertFalse(compiled.json()["is_final_ready"])
        payload["trial_balance"]["lines"][0]["current_year_debit"] = 167.005
        response = self.client.post("/compile", json=payload)
        self.assertEqual(response.status_code, 422)
        self.assert_string_money(response.json())
