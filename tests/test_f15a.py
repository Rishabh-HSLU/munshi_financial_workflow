"""F15a smart ingestion defaults and unwatermarked, gated review exports."""
from datetime import datetime
from io import BytesIO
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook

from src.api.main import app
from src.engine.balance_sheet import compile_balance_sheet
from src.export import export_statement
from test_balance_sheet import load_fixture


class F15aTests(unittest.TestCase):
    client = TestClient(app)

    def workbook(self, banner=()):
        book = Workbook()
        sheet = book.active
        for row in (*banner, ("Ledger", "Debit", "Credit"), ("Bank", "100", "0"), ("Capital", "0", "100")):
            sheet.append(row)
        stream = BytesIO()
        book.save(stream)
        return stream.getvalue()

    def test_filename_and_kolkata_fy_fallback_at_april_boundary(self):
        # UTC March 31 is already April 1 in India.
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                from datetime import timezone
                return datetime(2026, 3, 31, 19, tzinfo=timezone.utc).astimezone(tz)
        with patch("src.api.main.datetime", Clock):
            r = self.client.post("/ingest", files={"file":("client.xlsx", self.workbook())})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["X-FY-Assumed"], "true")
        self.assertEqual(r.json()["header"]["financial_year_start"], "2026-04-01")
        self.assertEqual(r.json()["header"]["financial_year_end"], "2027-03-31")
        self.assertEqual({l["source_doc_id"] for l in r.json()["lines"]}, {"client.xlsx"})

    def test_document_dates_take_precedence_over_fallback(self):
        content = self.workbook((("Client",), ("01-04-2022 to 31-03-2023",)))
        r = self.client.post("/ingest", files={"file":("client.xlsx", content)})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.json()["header"]["financial_year_start"], "2022-04-01")
        self.assertEqual(r.headers["X-FY-Assumed"], "false")

    def test_pdf_dates_and_filename_are_inferred_without_a_form(self):
        path = Path("tests/fixtures/multipage_trial_balance.pdf")
        r = self.client.post("/ingest", files={"file":(path.name, path.read_bytes())})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertTrue(all(l["source_doc_id"] == path.name for l in r.json()["lines"]))
        self.assertLess(r.json()["header"]["financial_year_start"], r.json()["header"]["financial_year_end"])

    def test_smart_defaults_do_not_bypass_opening_difference(self):
        path = Path("tests/fixtures/opening_difference_trial_balance.xlsx")
        r = self.client.post("/ingest", files={"file":(path.name, path.read_bytes())})
        self.assertEqual(r.status_code, 422)
        self.assertIn("Opening", r.text)

    def test_favicon_has_no_missing_asset(self):
        self.assertEqual(self.client.get("/favicon.ico").status_code, 204)

    def test_draft_exports_have_no_visual_stamp_and_keep_metadata(self):
        tb, mappings = load_fixture("proprietorship")
        del mappings["Bank"]
        statement = compile_balance_sheet(tb, entity_type="proprietorship", mappings=mappings, mode="draft")
        self.assertIsNotNone(statement.pending_ca_review)
        self.assertFalse(statement.is_final_ready)
        for fmt in ("pdf", "xlsx", "csv"):
            with self.assertRaisesRegex(ValueError, "allow_draft"):
                export_statement(statement, fmt)
            content = export_statement(statement, fmt, allow_draft=True).content
            if fmt == "pdf":
                text = subprocess.run(["pdftotext", "-", "-"], input=content, capture_output=True, check=True).stdout.decode()
            elif fmt == "xlsx":
                book = load_workbook(BytesIO(content))
                text = str([(s.title, s.oddHeader.center.text, list(s.values)) for s in book])
                book.close()
            else:
                text = content.decode()
            self.assertNotIn("DRAFT", text)
            self.assertNotIn("NOT FOR STATUTORY FILING", text)
