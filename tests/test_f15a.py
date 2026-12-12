"""F15a smart ingestion defaults and unwatermarked, gated review exports."""
from dataclasses import replace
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

    def test_filename_stem_is_retained_without_document_name(self):
        for filename in ("client-ledger.xlsx", "client-ledger.pdf", "dated-client.xlsx"):
            with self.subTest(filename=filename):
                content = (self.workbook((("as at 31-03-2026",),)) if filename.startswith("dated") else
                           self.workbook() if filename.endswith("xlsx") else
                           Path("tests/fixtures/multipage_trial_balance.pdf").read_bytes())
                r = self.client.post("/ingest", files={"file": (filename, content)})
                self.assertEqual(r.status_code, 200, r.text)
                self.assertEqual(r.json()["header"]["entity_name"], Path(filename).stem)

    def test_single_closing_date_infers_full_indian_fy(self):
        r = self.client.post("/ingest", files={"file": ("client.xlsx", self.workbook(
            (("Client",), ("as at 31-03-2026",))))})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(r.headers["X-FY-Assumed"], "true")
        self.assertEqual(r.json()["header"]["financial_year_start"], "2025-04-01")
        self.assertEqual(r.json()["header"]["financial_year_end"], "2026-03-31")

    def test_partnership_and_llp_drop_to_draft_without_partner_form(self):
        for entity, name in (("partnership", "Client Partnership"), ("llp", "Client LLP")):
            with self.subTest(entity=entity):
                r = self.client.post("/ingest", files={"file": (name + ".xlsx", self.workbook())})
                self.assertEqual(r.status_code, 200, r.text)
                tb = r.json()
                self.assertEqual(self.client.post("/detect-entity", json={"trial_balance": tb}).json()["entity_type"], entity)
                payload = dict(trial_balance=tb, entity_type=entity, mappings={}, mode="draft")
                preview = self.client.post("/compile", json=payload)
                self.assertEqual(preview.status_code, 200, preview.text)
                self.assertTrue(any("Partner terms" in r for r in preview.json()["final_ready_reasons"]))
                self.assertEqual(self.client.post("/export/pdf?allow_draft=true", json=payload).status_code, 200)
                # Even with all classifications approved, Final still needs partner ratios.
                capital = "Contribution" if entity == "llp" else "Partners' capital accounts"
                payload["mappings"] = {"Bank": dict(head="Cash and cash equivalents", ca_approved=True),
                                       "Capital": dict(head=capital, ca_approved=True)}
                payload["mode"] = "final"
                self.assertEqual(self.client.post("/compile", json=payload).status_code, 422)
                payload["partners"] = {"Owner": {"ratio_percent": "100"}}
                final = self.client.post("/compile", json=payload)
                self.assertEqual(final.status_code, 200, final.text)
                self.assertTrue(final.json()["is_final_ready"])

    def test_final_requires_explicit_approval_even_for_confident_suggestions(self):
        tb, mappings = load_fixture("proprietorship")
        mappings["Bank"] = replace(mappings["Bank"], ca_approved=False)
        from pydantic import TypeAdapter
        payload = TypeAdapter(dict).dump_python(dict(trial_balance=tb, entity_type="proprietorship",
                                                   mappings=mappings, mode="draft", require_ca_approval=True), mode="json")
        payload["suggestions"] = [dict(ledger_name="Bank", head=mappings["Bank"].head,
                                       sub_head=mappings["Bank"].sub_head, confidence="0.99")]
        draft = self.client.post("/compile", json=payload)
        self.assertEqual(draft.status_code, 200, draft.text)
        self.assertIn("Bank: CA approval required", draft.json()["final_ready_reasons"])
        payload["mode"] = "final"
        for route in ("/compile", "/export/pdf", "/export/xlsx"):
            self.assertEqual(self.client.post(route, json=payload).status_code, 422)
        payload["mappings"]["Bank"]["ca_approved"] = True
        self.assertEqual(self.client.post("/compile", json=payload).status_code, 200)

    def test_scanned_pdf_receives_default_ui_user_id(self):
        # Drive the real upload handler in the shared Warm-Stone Node shim:
        # FormData must carry the default UI user and the filename-derived
        # source_doc_id before any response is processed.
        import test_ui_edge_cases as ui
        ui.ReviewEdgeCaseTests().run_ui(r"""
  let captured=null;
  fetch=async (url, options) => {
    assert.equal(url, '/ingest');
    captured={user_id:options.body.get('user_id'), source_doc_id:options.body.get('source_doc_id')};
    return {ok:false,headers:{get:()=>null},json:async()=>({detail:'captured'})};
  };
  $('fileUploadInput').onchange({target:{files:[{name:'scan.pdf'}],value:'scan.pdf'}});
  await new Promise(r=>setTimeout(r,50));
  assert.deepEqual(captured, {user_id:'local-ca', source_doc_id:'scan.pdf'});
  """)
        tb, _ = load_fixture("proprietorship")
        with patch("src.api.main.run") as poppler, patch("src.api.main.read_pdf_trial_balance", return_value=tb) as reader:
            poppler.return_value.stdout = b""
            r = self.client.post("/ingest", files={"file": ("scan.pdf", b"mock scanned PDF")},
                                 data={"user_id": "local-ca"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(reader.call_args.kwargs["user_id"], "local-ca")

    def test_ui_review_and_error_state_regressions(self):
        # Warm-Stone successors of the retired global-function regressions:
        # the shell loads/renders, Final eligibility (recomputeJobStatus)
        # stays blocked by assumptions/unapproved mappings, and PDF refresh
        # failures surface as an error instead of a stale preview.
        import test_ui_edge_cases as ui
        ui.ReviewEdgeCaseTests().run_ui(r"""
  assert.match($('appRoot').innerHTML, /Clients|Company/);
  const job={entityType:'proprietorship', partners:null, adjustments:[],
    tb:{lines:[{account_name:'Bank'},{account_name:'Capital'}]},
    mappings:{Bank:{head:'Cash',sub_head:'General',ca_approved:true},
              Capital:{head:'Cash',sub_head:'General',ca_approved:false}},
    assumptions:['Confirm FY'], status:'needs_review',
    statement:{is_final_ready:true,warnings:[]}};
  recomputeJobStatus(job);
  assert.equal(job.canFinal, false);
  job.mappings.Capital.ca_approved=true;
  recomputeJobStatus(job);
  assert.equal(job.canFinal, false);  // assumption still blocks Final
  job.assumptions=[];
  recomputeJobStatus(job);
  assert.equal(job.canFinal, true);
  job.statement.warnings=[{ledger_name:'Bank',code:'abnormal_sign'}];
  recomputeJobStatus(job);
  assert.equal(job.canFinal, false);
  """)
        app_js = Path("src/api/static/app.js").read_text(encoding="utf-8")
        self.assertIn("Could not render PDF.", app_js)
        self.assertIn("job.pdfStale = true;", app_js)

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
            self.assertNotIn("Pending CA Review", text)
            self.assertNotIn("DRAFT", text)
            self.assertNotIn("NOT FOR STATUTORY FILING", text)
