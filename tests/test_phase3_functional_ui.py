"""Phase 3 functional UI: 422 recovery, statement tabs and live diagnostics."""
import json
import os
from html.parser import HTMLParser
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.main import _usage_cost_inr, app

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/api/static"

# docs/references/UI_BLUEPRINT.md phase3-functional-ui contract.
PHASE3_HOOKS = {
    "recovery-panel": {"div", "section", "aside", "form"},
    "recovery-retry": {"button"},
    "tab-statement": {"button"},
    "tab-working-notes": {"button"},
    "working-notes-pane": {"div", "section", "aside"},
    "diagnostics-bar": {"div", "section", "aside", "header"},
    "diagnostics-stage": None,
    "diagnostics-route": None,
    "diagnostics-latency": None,
    "diagnostics-cost": None,
}

NODE_HARNESS = r"""
const assert=require('node:assert/strict'),vm=require('node:vm');
class Element {
  constructor(tag){this.tagName=String(tag||'div').toUpperCase();this.children=[];this.style={};this.options=[{},{}];this.attrs={};this.value='';this.hidden=false;this.textContent='';this.disabled=false;this.found=new Map();
    if(!Element.all)Element.all=[];Element.all.push(this);
    this.classList={set:new Set(),add(c){this.set.add(c);},remove(c){this.set.delete(c);},contains(c){return this.set.has(c);},toggle(c,on){on?this.set.add(c):this.set.delete(c);}};}
  add(option){this.children.push(option);}
  append(...nodes){for(const node of nodes){this.children.push(node);if(node&&typeof node==='object')node.parentElement=this;}}
  replaceChildren(...nodes){this.children=[];this.append(...nodes);}
  querySelector(selector){if(!this.found.has(selector))this.found.set(selector,new Element('input'));return this.found.get(selector);}
  querySelectorAll(){return [];}
  setAttribute(name,value){this.attrs[name]=String(value);}
  getAttribute(name){return name in this.attrs?this.attrs[name]:null;}
  createTHead(){const e=new Element('thead');this.append(e);return e;}
  insertRow(){const e=new Element('tr');this.append(e);return e;}
  focus(){document.activeElement=this;}
  click(){if(this.onclick)this.onclick({preventDefault(){}});}
  scrollIntoView(){}
  contains(node){return this===node||this.children.includes(node);}
}
const elements=new Map(),get=id=>{if(!elements.has(id)){const found=(Element.all||[]).find(el=>el.id===id);elements.set(id,found||new Element(id));}return elements.get(id);};
const document={activeElement:null,getElementById:get,createElement:tag=>new Element(tag),createTextNode:text=>({textContent:String(text)}),querySelector(){return null;},addEventListener(){}};
const context=vm.createContext({assert,document,Intl,Date,Option:function(text,value){this.text=text;this.value=value;},
  FormData:class{set(){}get(){}},URLSearchParams,URL:{createObjectURL:()=> 'blob:preview',revokeObjectURL(){}},setTimeout,clearTimeout,console});
vm.runInContext(SOURCE,context);
vm.runInContext(BODY,context);
"""


class HookParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def parsed_static_elements():
    parser = HookParser()
    for name in ("index.html", "app.js"):
        parser.feed((STATIC / name).read_text(encoding="utf-8"))
    return parser.elements


class Phase3HookContractTests(unittest.TestCase):
    def test_documented_hooks_are_unique_real_markup(self):
        elements = parsed_static_elements()
        for hook, tags in PHASE3_HOOKS.items():
            with self.subTest(hook=hook):
                matches = [(tag, attrs) for tag, attrs in elements if attrs.get("data-testid") == hook]
                self.assertEqual(len(matches), 1, f"{hook} must occur exactly once in static markup")
                if tags:
                    self.assertIn(matches[0][0], tags)

    def test_recovery_panel_starts_hidden_and_working_notes_starts_closed(self):
        elements = parsed_static_elements()
        attrs = {attrs["data-testid"]: attrs for _, attrs in elements
                 if attrs.get("data-testid") in {"recovery-panel", "working-notes-pane"}}
        self.assertIn("hidden", attrs["recovery-panel"])
        self.assertIn("hidden", attrs["working-notes-pane"])


class UsageCostHeaderTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.workbook = (ROOT / "tests/fixtures/indian_trial_balance.xlsx").read_bytes()

    def test_ingest_and_suggest_headers_sum_the_ledger_exactly(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "usage.jsonl"
            ledger.write_text("\n".join([
                json.dumps({"inr_cost": "0.06375", "status": "success"}),
                json.dumps({"inr_cost": "1.25", "status": "failure"}),
                "",
                json.dumps({"status": "success"}),  # Missing cost counts as zero.
            ]) + "\n")
            with patch.dict(os.environ, {"AI_USAGE_LEDGER": str(ledger), "AI_PROVIDER": "mock",
                                         "USD_TO_INR_RATE": "85"}):
                ingest = self.client.post("/ingest", files={"file": ("client.xlsx", self.workbook)})
                self.assertEqual(ingest.status_code, 200, ingest.text)
                self.assertEqual(ingest.headers["X-AI-Cost-INR"], "1.31375")
                with patch("src.ai.balance_sheet.suggest_head_mappings", return_value=()):
                    suggest = self.client.post("/suggest-mappings", json={
                        "ledger_context": {"Bank": "debit"}, "entity_type": "proprietorship",
                        "user_id": "reviewer", "source_doc_id": "client.xlsx"})
                self.assertEqual(suggest.status_code, 200, suggest.text)
                self.assertEqual(suggest.headers["X-AI-Cost-INR"], "1.31375")

    def test_missing_and_malformed_ledger_rows_are_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "usage.jsonl"
            ledger.write_text("not json\n" + json.dumps({"inr_cost": "2.5"}) + "\n"
                              + json.dumps({"inr_cost": "oops"}) + "\n")
            with patch.dict(os.environ, {"AI_USAGE_LEDGER": str(ledger)}):
                self.assertEqual(_usage_cost_inr(), "2.5")
            with patch.dict(os.environ, {"AI_USAGE_LEDGER": str(Path(directory) / "absent.jsonl")}):
                self.assertEqual(_usage_cost_inr(), "0")


class Phase3UiBehaviorTests(unittest.TestCase):
    def run_ui(self, body):
        script = NODE_HARNESS.replace("SOURCE", json.dumps((STATIC / "app.js").read_text())).replace(
            "BODY", json.dumps("(async()=>{\n" + body + "\n})().catch(e=>{throw e});"))
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rejected_upload_shows_exact_drcr_diff_and_retains_state(self):
        self.run_ui(r"""
 tb={header:{entity_name:'Prior client'},lines:[{account_name:'Bank'}]};
 schemas={proprietorship:{heads:['Cash'],sub_heads:['General']}};
 suggestions=[];overrides={Bank:{head:'Cash',sub_head:'General',ca_approved:true}};
 assumptions=[];$('adjustments').value='[]';$('partners').value='null';$('mode').value='draft';
 render();$('preview').textContent='Prior statement';$('pdf-frame').src='blob:prior';
 $('mode').options[1].disabled=false;enable(true);
 const before=JSON.stringify({tb,schemas,suggestions,overrides,assumptions,revision});
 fetch=async()=>({ok:false,json:async()=>({detail:'current-year trial balance is out of balance: debits 9978018.00 != credits 0'})});
 await action(()=>upload({name:'bad.xlsx'}));
 assert.equal($('recovery-panel').hidden,false);
 assert.match($('recovery-reason').textContent,/out of balance/);
 assert.match($('recovery-diff').textContent,/Dr 99,78,018\.00 − Cr 0\.00 = 99,78,018\.00/);
 assert.equal(JSON.stringify({tb,schemas,suggestions,overrides,assumptions,revision}),before);
 assert.equal($('preview').textContent,'Prior statement');
 assert.equal($('pdf-frame').src,'blob:prior');
 assert.equal($('mode').value,'draft');
 assert.equal($('mode').options[1].disabled,false);
 for(const id of ['confirm','suggest','refresh','pdf','xlsx']) assert.equal($(id).disabled,false);
 assert.match($('diagnostics-stage').textContent,/rejected/i);
 """)

    def test_f4_and_stage4_diagnostics_render_exact_decimal_differences(self):
        self.run_ui(r"""
 tb={header:{},lines:[{account_name:'Bank'}]};$('adjustments').value='[]';
 showRecovery({detail:'CY trial balance is out of balance: total_dr=100.5, total_cr=99.25, imbalance=1.25'});
 assert.match($('recovery-diff').textContent,/Dr 100\.5 − Cr 99\.25 = 1\.25/);
 showRecovery({detail:'Stage 4 ingestion rejected',debit_sum:'9978018.00',credit_sum:'0',debit_minus_credit:'9978018.00'});
 assert.match($('recovery-diff').textContent,/Dr 99,78,018\.00 − Cr 0\.00 = 99,78,018\.00/);
 showRecovery('Line totals (Dr 2491714.00, Cr 2491715.00) do not match printed Grand Total');
 assert.match($('recovery-diff').textContent,/Dr 24,91,714\.00 − Cr 24,91,715\.00 = −1\.00/);
 showRecovery({detail:'File is not a zip file'});
 assert.equal($('recovery-diff').textContent,'');
 assert.match($('recovery-reason').textContent,/File is not a zip file/);
 """)

    def test_retry_reopens_drop_zone_and_override_keeps_previous_statement(self):
        self.run_ui(r"""
 tb={header:{},lines:[{account_name:'Bank'}]};$('adjustments').value='[]';
 fetch=async()=>({ok:false,json:async()=>({detail:'invalid workbook'})});
 await action(()=>upload({name:'bad.xlsx'}));
 const input=$('upload').querySelector('input');
 input.value='bad.xlsx';
 $('recovery-retry').onclick();
 assert.equal(input.value,'');
 assert.equal($('upload').classList.contains('retry'),true);
 assert.equal(document.activeElement,input);
 assert.equal($('recovery-panel').hidden,false);
 $('recovery-override').onclick();
 assert.equal($('recovery-panel').hidden,true);
 assert.match($('status').textContent,/previous statement retained/);
 assert.equal(tb.header.entity_name,undefined);
 """)

    def test_tabs_switch_statement_and_working_notes_views(self):
        self.run_ui(r"""
 tb={header:{},lines:[{account_name:'Bank'},{account_name:'Sales'}]};
 schemas={proprietorship:{heads:['Cash','Revenue'],sub_heads:['General']}};
 $('adjustments').value='[]';$('partners').value='null';
 overrides={Bank:{head:'Cash',sub_head:'General',ca_approved:true},Sales:{head:'Revenue',sub_head:'General',ca_approved:true}};
 const result={sections:[{name:'Assets',amounts:{cy:'10'},children:[]}],
   profit_and_loss:{name:'P&L',amounts:{cy:'1'},children:[{name:'Sales',amounts:{cy:'1'}}]},
   appropriation:{name:'Appropriation',amounts:{cy:'1'},children:[]},
   cash_flow:{profit_before_tax:'1',non_cash_adjustments:'0',working_capital_changes:'0',tax_paid:'0',operating:'1',investing:'0',financing:'0',interest_paid:'0',investment_income_received:'0',net_change:'1',opening_cash:'0',closing_cash:'1',note:'',review_reason:''},
   final_ready_reasons:[],warnings:[]};
 statement(result);
 const heading=name=>$('preview').children.find(c=>c.tagName==='H3'&&c.textContent===name);
 $('tab-working-notes').onclick();
 assert.equal($('working-notes-pane').hidden,false);
 assert.equal($('preview').hidden,true);
 assert.equal($('tab-working-notes').getAttribute('aria-selected'),'true');
 $('tab-pl').onclick();
 assert.equal($('preview').hidden,false);
 assert.equal($('working-notes-pane').hidden,true);
 assert.equal(heading('P&L').hidden,false);
 assert.equal(heading('Assets').hidden,true);
 assert.equal(heading('Appropriation').hidden,true);
 $('tab-statement').onclick();
 assert.equal(heading('Assets').hidden,false);
 assert.equal(heading('P&L').hidden,true);
 assert.equal($('tab-statement').getAttribute('aria-selected'),'true');
 // Jumping to a P&L statement line re-activates the owning view.
 $('tab-working-notes').onclick();
 assert.equal($('preview').hidden,true);
 jumpTo('statement-ledger-1');
 assert.equal($('preview').hidden,false);
 assert.equal(heading('P&L').hidden,false);
 assert.equal(heading('Assets').hidden,true);
 """)

    def test_successful_upload_tracks_stage_route_latency_and_cost(self):
        self.run_ui(r"""
 tb={header:{entity_name:'Client',financial_year_start:'2025-04-01',financial_year_end:'2026-03-31'},
   lines:[{account_name:'Bank',current_year_debit:'10',current_year_credit:'0',source_doc_id:'client.xlsx',timestamp:'2026-03-31T00:00:00Z'},
          {account_name:'Capital',current_year_debit:'0',current_year_credit:'10',source_doc_id:'client.xlsx',timestamp:'2026-03-31T00:00:00Z'}]};
 const result={sections:[{name:'Assets',amounts:{cy:'10'},children:[{name:'Bank',amounts:{cy:'10'}}]}],
   profit_and_loss:null,appropriation:null,cash_flow:null,final_ready_reasons:[],warnings:[]};
 fetch=async url=>{
   if(url==='/ingest') return {ok:true,headers:{get:n=>n==='X-FY-Assumed'?'false':n==='X-AI-Cost-INR'?'12.50':null},json:async()=>tb};
   if(url==='/detect-entity') return {ok:true,headers:{get:()=>null},json:async()=>({ambiguous:false,entity_type:'proprietorship',confidence:'1',reason:'ledger names',
     schemas:{proprietorship:{heads:['Cash',"Proprietor's capital"],sub_heads:['General']}}})};
   if(url==='/compile') return {ok:true,headers:{get:()=>null},json:async()=>result};
   if(url.startsWith('/export/')) return {ok:true,headers:{get:()=>null},blob:async()=>({})};
   throw new Error('unexpected route '+url);
 };
 $('recovery-panel').hidden=false;
 await upload({name:'client.xlsx'});
 assert.equal($('recovery-panel').hidden,true);
 assert.equal($('diagnostics-cost').textContent,'₹12.50');
 assert.equal($('diagnostics-stage').textContent,'Ready');
 assert.match($('diagnostics-route').textContent,/^\/export\//);
 assert.match($('diagnostics-latency').textContent,/^\d+ ms$/);
 assert.equal($('source').textContent,'Source · client.xlsx');
 """)

    def test_track_reads_cost_header_without_exposing_raw_json(self):
        self.run_ui(r"""
 fetch=async()=>({ok:true,headers:{get:name=>name==='X-AI-Cost-INR'?'7.5':null},json:async()=>({})});
 await track('/compile',fetch('/compile',{}));
 assert.equal($('diagnostics-route').textContent,'/compile');
 assert.match($('diagnostics-latency').textContent,/^\d+ ms$/);
 assert.equal($('diagnostics-cost').textContent,'₹7.5');
 setStage('Ready');
 assert.equal($('diagnostics-stage').textContent,'Ready');
 """)


if __name__ == '__main__':
    unittest.main()
