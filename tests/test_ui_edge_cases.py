"""Regressions for CA review drafts, replacement uploads and attention items.

The 2-page Warm-Stone UI in ``src/api/static/app.js`` is an IIFE with no
exported globals. These tests therefore (a) load the real script in a Node
VM against a DOM shim that stubs ``document.body.classList`` (and the other
surface the script touches at load/render time), and (b) exercise the pure
helpers (exact-Decimal sums, Dr/Cr diffs, CA wording, sub-heads, attention
count, CA-review totals) by extracting their verbatim source.
"""
import json
from decimal import Decimal
from pathlib import Path
import subprocess
import unittest

from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from src.api.main import app
from test_balance_sheet import load_fixture

APP_JS = Path("src/api/static/app.js").read_text(encoding="utf-8")

# Pure helpers extracted verbatim from the IIFE for direct assertion. Their
# Decimal/jargon behaviour is exactly the shipped behaviour.
HELPER_NAMES = (
    "esc", "caWording", "formatIndianNumber", "formatCompactINR", "formatMoney",
    "exactSumDecimals", "exactDiff", "drCrPair",
    "collectPendingReasons", "jobLedgerNames", "jobSubHeads", "jobAttentionCount",
    "parseExactScaled", "formatExactScaled", "computeCaReviewTotals", "updateCost",
    "recomputeJobStatus",
)


def extract_js_function(source, name):
    start = source.index(f"function {name}(")
    brace = source.index("{", start)
    depth = 0
    for index in range(brace, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start:index + 1]
    raise AssertionError(f"unterminated JS function {name}")


def extracted_helpers(source=APP_JS):
    parts = []
    start = source.index("const PARTNER_HEADS = {")
    parts.append(source[start:source.index("};", start) + 2])
    parts.extend(extract_js_function(source, name) for name in HELPER_NAMES)
    return "\n".join(parts)


NODE_SETUP = r"""
const assert=require('node:assert/strict'), vm=require('node:vm');
class Element {
  constructor(tag){
    this.tagName=String(tag||'div').toUpperCase(); this.id='';
    this.children=[]; this.attrs={}; this.dataset={}; this.value='';
    this.textContent=''; this.innerHTML=''; this.hidden=false; this.disabled=false;
    this.options=[{},{}]; this.style={setProperty(){}};
    const classes=new Set();
    this.classList={
      add(c){classes.add(c);}, remove(c){classes.delete(c);},
      contains(c){return classes.has(c);},
      toggle(c,on){
        if(on===undefined){ if(classes.has(c))classes.delete(c); else classes.add(c); }
        else if(on){classes.add(c);} else {classes.delete(c);}
      },
    };
  }
  add(option){this.children.push(option);}
  append(...nodes){for(const node of nodes){this.children.push(node); if(node&&typeof node==='object')node.parentElement=this;}}
  replaceChildren(...nodes){this.children=[]; this.append(...nodes);}
  querySelector(){return new Element();}
  querySelectorAll(){return [];}
  setAttribute(name,value){this.attrs[name]=String(value);}
  getAttribute(name){return name in this.attrs?this.attrs[name]:null;}
  createTHead(){const e=new Element('thead'); this.append(e); return e;}
  insertRow(){const e=new Element('tr'); this.append(e); return e;}
  focus(){document.activeElement=this;}
  click(){if(this.onclick)this.onclick({preventDefault(){},stopPropagation(){}});}
  scrollIntoView(){} remove(){}
  contains(node){return this===node||this.children.includes(node);}
}
const elements=new Map(),
  get=id=>{if(!elements.has(id)){const el=new Element(); el.id=id; elements.set(id,el);} return elements.get(id);};
const document={
  activeElement:null, body:new Element('body'),
  getElementById:get, createElement:tag=>new Element(tag),
  createTextNode:text=>({textContent:String(text)}),
  querySelector:()=>null, querySelectorAll:()=>[], addEventListener(){},
};
const $=id=>document.getElementById(id);
class FormDataStub{constructor(){this.m=new Map();} set(k,v){this.m.set(k,v);} get(k){return this.m.get(k);}}
const context=vm.createContext({assert, document, $, Intl, Date,
  Option:function(text,value){this.text=text; this.value=value;},
  FormData:FormDataStub, URLSearchParams,
  URL:{createObjectURL:()=> 'blob:preview', revokeObjectURL(){}},
  setTimeout, clearTimeout, console,
  fetch:async()=>{throw new Error('no fetch stub installed');},
  state:{unitMode:'rupees', jobs:[], activeJobId:null, view:'dashboard', splitPct:41, userId:'local-ca'},
});
vm.runInContext(SOURCE, context);
vm.runInContext(HELPERS, context);
vm.runInContext(BODY, context);
"""


class ReviewEdgeCaseTests(unittest.TestCase):
    def run_ui(self, body):
        script = (NODE_SETUP
                  .replace("SOURCE", json.dumps(APP_JS))
                  .replace("HELPERS", json.dumps(extracted_helpers()))
                  .replace("BODY", json.dumps("(async()=>{\n" + body + "\n})().catch(e=>{throw e});")))
        # The full UI bundle can exceed the OS limit for a single argument.
        result = subprocess.run(["node", "-"], input=script, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_warm_stone_shell_loads_and_navigation_toggles_body_class(self):
        self.run_ui(r"""
  // Loading the real IIFE already rendered the dashboard into #appRoot and
  // toggled document.body.classList (previously: TypeError reading classList).
  assert.match($('appRoot').innerHTML, /Clients|Company/);
  assert.equal(document.body.classList.contains('view-workspace'), false);
  $('navWorkspaceBtn').onclick();
  assert.equal(document.body.classList.contains('view-workspace'), true);
  $('navDashboardBtn').onclick();
  assert.equal(document.body.classList.contains('view-workspace'), false);
  assert.equal($('navDashboardBtn').classList.contains('active'), true);
  assert.equal($('navWorkspaceBtn').classList.contains('active'), false);
  """)

    def test_drawings_compile_before_partner_terms_and_validate_after_assignment(self):
        client = TestClient(app)
        tb, mappings = load_fixture("partnership")
        payload = TypeAdapter(dict).dump_python(dict(trial_balance=tb, entity_type="partnership",
                                                    mappings=mappings, mode="draft"), mode="json")
        schema = client.post("/detect-entity", json={"trial_balance": payload["trial_balance"]}).json()["schemas"]
        for sub_head in ("Alice", *schema["partnership"]["partner_names"], "General"):
            with self.subTest(sub_head=sub_head):
                payload["mappings"]["Alice drawings"]["sub_head"] = sub_head
                result = client.post("/compile", json=payload)
                self.assertEqual(result.status_code, 200, result.text)
                statement = result.json()
                self.assertFalse(statement["is_final_ready"])
                self.assertTrue(any("Partner terms" in r for r in statement["final_ready_reasons"]))
                pending = statement["pending_ca_review"]
                for period in ("cy", "py"):
                    self.assertEqual(Decimal(statement["balance_difference"][period]) +
                                     (Decimal(pending["amounts"][period]) if pending else 0), 0)
                self.assertEqual(client.post("/export/pdf?allow_draft=true", json=payload).status_code, 200)
                payload["mode"] = "final"
                self.assertEqual(client.post("/compile", json=payload).status_code, 422)
                payload["mode"] = "draft"
        payload["partners"] = {"Alice": {"ratio_percent": "50"}, "Ben": {"ratio_percent": "50"}}
        self.assertEqual(client.post("/compile", json=payload).status_code, 422)
        payload["mappings"]["Alice drawings"]["sub_head"] = "Alice"
        payload["mode"] = "final"
        self.assertEqual(client.post("/compile", json=payload).status_code, 200)

    def test_partner_sub_head_options_follow_active_and_provisional_names(self):
        self.run_ui(r"""
  const job={entityType:'partnership', partners:null, tb:{lines:[{account_name:'Drawings'}]},
    schemas:{partnership:{heads:["Partners' drawings","Partners' capital accounts","Partners' current accounts",'Cash'],sub_heads:['General'],partner_names:['Partner 1','Partner 2']}}};
  for(const head of ["Partners' drawings","Partners' capital accounts","Partners' current accounts"]){
    assert.deepEqual(Array.from(jobSubHeads(job, head)), ['Partner 1', 'Partner 2']);
  }
  assert.deepEqual(Array.from(jobSubHeads(job, 'Cash')), ['General']);
  job.partners={'Alice':{ratio_percent:'60'},'Ben':{ratio_percent:'40'}};
  assert.deepEqual(Array.from(jobSubHeads(job, "Partners' drawings")), ['Alice', 'Ben']);
  const llp={entityType:'llp', partners:null, schemas:{llp:{heads:['Contribution','Current Account'],sub_heads:['General'],partner_names:['Partner 1']}}};
  assert.deepEqual(Array.from(jobSubHeads(llp, 'Contribution')), ['Partner 1']);
  assert.deepEqual(Array.from(jobSubHeads(llp, 'Current Account')), ['Partner 1']);
  """)

    def test_failed_reupload_preserves_statement_and_controls(self):
        self.run_ui(r"""
  const tb={header:{entity_name:'Prior client',financial_year_start:'2025-04-01',financial_year_end:'2026-03-31'},
    lines:[{account_name:'Bank',current_year_debit:'10',current_year_credit:'0',source_doc_id:'good.xlsx',timestamp:'2026-03-31T00:00:00Z'},
           {account_name:'Capital',current_year_debit:'0',current_year_credit:'10',source_doc_id:'good.xlsx',timestamp:'2026-03-31T00:00:00Z'}]};
  const statement={sections:[{name:'Assets',amounts:{cy:'10'},children:[]}],profit_and_loss:null,appropriation:null,
    cash_flow:null,final_ready_reasons:[],warnings:[],is_final_ready:false,pending_ca_review:null};
  let failGood=false;
  fetch=async url=>{
    const route=String(url);
    if(route==='/ingest'){
      if(failGood) return {ok:false,headers:{get:()=>null},json:async()=>({detail:'Invalid workbook'})};
      return {ok:true,headers:{get:n=>n==='X-FY-Assumed'?'false':null},json:async()=>tb};
    }
    if(route==='/detect-entity') return {ok:true,headers:{get:()=>null},json:async()=>({ambiguous:false,entity_type:'proprietorship',confidence:'1',reason:'ledger names',schemas:{proprietorship:{heads:['Cash',"Proprietor's capital"],sub_heads:['General']}}})};
    if(route==='/suggest-mappings') return {ok:true,headers:{get:()=>null},json:async()=>({suggestions:[]})};
    if(route==='/compile') return {ok:true,headers:{get:()=>null},json:async()=>statement};
    throw new Error('unexpected route '+route);
  };
  const input=$('fileUploadInput');
  input.onchange({target:{files:[{name:'good.xlsx'}],value:'good.xlsx'}});
  await new Promise(r=>setTimeout(r,50));
  assert.match($('appRoot').innerHTML, /Prior client/);
  // A failed re-upload adds a blocked job; the prior successful job survives.
  failGood=true;
  input.onchange({target:{files:[{name:'bad.xlsx'}],value:'bad.xlsx'}});
  await new Promise(r=>setTimeout(r,50));
  assert.match($('appRoot').innerHTML, /Prior client/);
  assert.match($('appRoot').innerHTML, /bad\.xlsx/);
  assert.match($('appRoot').innerHTML, /Blocked|Invalid workbook/);
  """)

    def test_audit_warning_attention_appears_once_after_approval(self):
        tb, mappings = load_fixture("company")
        payload = TypeAdapter(dict).dump_python(dict(trial_balance=tb, entity_type="company_schedule_iii",
                                                    mappings=mappings, mode="draft", require_ca_approval=True), mode="json")
        payload["mappings"] = {name: {**mapping, "ca_approved": True} for name, mapping in payload["mappings"].items()}
        response = TestClient(app).post("/compile", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertTrue(result["warnings"])
        data = json.dumps(result)
        self.run_ui("const result=" + data + r""";
  const job={entityType:'company_schedule_iii', partners:null, adjustments:[],
    tb:{lines:[{account_name:'Customer credit'}]}, schemas:null,
    mappings:{'Customer credit':{head:'Trade receivables', sub_head:'General', ca_approved:true}},
    assumptions:[], statement:result};
  // Exactly the warnings returned by the deterministic compile, no duplicates
  // invented by the UI layer, and the approved mapping adds nothing.
  assert.equal(jobAttentionCount(job), result.warnings.length);
  assert.ok(result.warnings.length>=1);
  for(const w of result.warnings) assert.ok(typeof w==='object' && w!==null);
  """)
