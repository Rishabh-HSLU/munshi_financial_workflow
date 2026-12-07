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
        # Execute the actual upload handler and inspect its FormData, before the response.
        js = Path("src/api/static/app.js").read_text()
        script = r"""
const assert=require('node:assert/strict'), vm=require('node:vm');
const elements = new Map();
const get = id => { if(!elements.has(id)) elements.set(id, {
  value:'', add(){}, querySelector(){return {};}, options:[{},{}]
}); return elements.get(id); };
const context=vm.createContext({assert,document:{getElementById:get}, Intl, Date,
  Option:function(){}, FormData, fetch:async (url, options) => {
    assert.equal(url, '/ingest');
    assert.equal(options.body.get('user_id'), 'local-ca');
    throw new Error('form-captured');
  }});
vm.runInContext(SOURCE,context);
vm.runInContext("upload({name:'scan.pdf'}).then(()=>{assert.equal($('status').textContent,'form-captured')})",context);
""".replace("SOURCE", __import__("json").dumps(js))
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        tb, _ = load_fixture("proprietorship")
        with patch("src.api.main.run") as poppler, patch("src.api.main.read_pdf_trial_balance", return_value=tb) as reader:
            poppler.return_value.stdout = b""
            r = self.client.post("/ingest", files={"file": ("scan.pdf", b"mock scanned PDF")},
                                 data={"user_id": "local-ca"})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(reader.call_args.kwargs["user_id"], "local-ca")

    def test_ui_review_and_error_state_regressions(self):
        import json
        script = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
class Element {
  constructor(){this.value='';this.children=[];this.style={};this.options=[{},{}];}
  add(){} append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;} querySelector(){return new Element();}
  setAttribute(){} createTHead(){const e=new Element();this.append(e);return e;}
  insertRow(){const e=new Element();this.append(e);return e;}
}
const elements=new Map(),get=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
const context=vm.createContext({assert,document:{getElementById:get,createElement:()=>new Element(),createTextNode:text=>({textContent:text})},
 Intl,Date,Option:function(){},setTimeout,clearTimeout,URLSearchParams,
 URL:{createObjectURL:()=> 'blob:preview',revokeObjectURL(){}},
 fetch:async()=>{throw Error('export unavailable');}});
vm.runInContext(SOURCE,context);
vm.runInContext(`
(async()=>{
 tb={header:{},lines:[{account_name:'Bank'},{account_name:'Capital'}]};
 $('partners').value='null';
 schemas={proprietorship:{heads:['Cash'],sub_heads:['General']}};
 $('adjustments').value='[]';render();assert.equal(body().require_ca_approval,true);
 const oldRows=$('rows').children;
 $('adjustments').value='{';assert.throws(render);assert.equal($('rows').children,oldRows);
 $('adjustments').value='[]';
 // Object insertion order changes during suggestion updates; attention anchors must not.
 overrides={Capital:{head:'Cash',ca_approved:false},Bank:{head:'Cash',ca_approved:true}};
 const result={sections:[],profit_and_loss:null,final_ready_reasons:[],warnings:[]};
 statement(result);assert.equal($('mode').options[1].disabled,true);
 assert.equal($('attention-list').children[0].children[1].children[0].children[2].href,'#ledger-1');
 overrides.Capital.ca_approved=true;statement(result);assert.equal($('mode').options[1].disabled,false);
 assumptions=['Confirm FY'];statement(result);assert.equal($('mode').options[1].disabled,true);
 await $('confirm').onclick();assert.equal(assumptions.length,1);
 await assert.rejects(refreshPDF,/export unavailable/);
 assert.match($('pdf-state').textContent,/failed/);
 assumptions=[];
 fetch=async()=>({ok:true,blob:async()=>({})});
 tb.header={};await refreshPDF();assert.equal($('pdf-frame').src,'blob:preview#navpanes=0&view=FitH');
})().catch(e=>{throw e});
`,context);
""".replace("SOURCE", json.dumps(Path("src/api/static/app.js").read_text()))
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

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
