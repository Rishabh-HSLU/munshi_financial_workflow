"""Regressions for CA review drafts, replacement uploads and attention items."""
import json
from decimal import Decimal
from pathlib import Path
import subprocess
import unittest

from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from src.api.main import app
from test_balance_sheet import load_fixture


class ReviewEdgeCaseTests(unittest.TestCase):
    def run_ui(self, body):
        setup = r"""
const assert=require('node:assert/strict'), vm=require('node:vm');
class Element {
 constructor(){this.value='';this.children=[];this.style={};this.options=[{},{}];}
 add(option){this.children.push(option);} append(...nodes){this.children.push(...nodes);}
 replaceChildren(...nodes){this.children=nodes;} querySelector(){return new Element();}
 setAttribute(){} createTHead(){const e=new Element();this.append(e);return e;}
 insertRow(){const e=new Element();this.append(e);return e;}
}
const elements=new Map(),get=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
const context=vm.createContext({assert,document:{getElementById:get,createElement:()=>new Element(),createTextNode:text=>({textContent:text})},
 Intl,Date,Option:function(text,value){this.value=value;},FormData,setTimeout,clearTimeout});
vm.runInContext(SOURCE,context);
vm.runInContext(BODY,context);
"""
        script = setup.replace("SOURCE", json.dumps(Path("src/api/static/app.js").read_text())).replace(
            "BODY", json.dumps("(async()=>{\n" + body + "\n})().catch(e=>{throw e});"))
        result = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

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
 tb={header:{},lines:[{account_name:'Drawings'}]};
 $('entity').value='partnership';$('adjustments').value='[]';$('partners').value='null';
 schemas={partnership:{heads:["Partners' drawings","Partners' capital accounts","Partners' current accounts"],sub_heads:['General'],partner_names:['Partner 1','Partner 2']}};
 for(const head of schemas.partnership.heads){
   overrides={Drawings:{head,sub_head:'General',ca_approved:false}};render();
   assert.equal(body().mappings.Drawings.sub_head,'Partner 1');
   assert.deepEqual(Array.from($('rows').children[0].children[2].children[0].children,o=>o.value),['','Partner 1','Partner 2']);
 }
 $('partners').value='{"Alice":{"ratio_percent":"60"},"Ben":{"ratio_percent":"40"}}';render();
 assert.equal(body().mappings.Drawings.sub_head,'Alice');
 assert.deepEqual(Array.from(subHeads("Partners' drawings")),['Alice','Ben']);
 """)

    def test_failed_reupload_preserves_statement_and_controls(self):
        self.run_ui(r"""
 tb={header:{entity_name:'Prior client'},lines:[{account_name:'Bank'}]};
 schemas={proprietorship:{heads:['Cash'],sub_heads:['General']}};
 suggestions=[{ledger_name:'Bank',head:'Cash',confidence:'0.9'}];
 overrides={Bank:{head:'Cash',sub_head:'General',ca_approved:true}};
 assumptions=['Confirm FY'];$('adjustments').value='[]';$('partners').value='null';$('layout').value='horizontal';
 $('mode').value='final';$('mode').options[1].disabled=false;enable(true);
 render();$('preview').textContent='Prior statement';$('pdf-frame').src='blob:prior';
 const before=JSON.stringify({tb,schemas,suggestions,overrides,assumptions,revision});
 const rows=$('rows').children;
 for(const fail of ['http','network','json']) {
  fetch=async()=>{
   assert.equal(JSON.stringify({tb,schemas,suggestions,overrides,assumptions,revision}),before);
   assert.equal($('pdf').disabled,false);
   if(fail==='network') throw Error('Network failed');
   return {ok:fail!=='http',json:async()=>{if(fail==='json') throw Error('Invalid JSON');return {detail:'Invalid workbook'};}};
  };
  await action(()=>upload({name:'bad.xlsx'}));
  assert.equal(JSON.stringify({tb,schemas,suggestions,overrides,assumptions,revision}),before);
  assert.equal($('rows').children,rows);assert.equal($('preview').textContent,'Prior statement');
  assert.equal($('pdf-frame').src,'blob:prior');assert.equal($('layout').value,'horizontal');
  assert.equal($('adjustments').value,'[]');assert.equal($('partners').value,'null');
  assert.equal($('mode').value,'final');assert.equal($('mode').options[1].disabled,false);
  for(const id of ['confirm','suggest','refresh','pdf','xlsx']) assert.equal($(id).disabled,false);
  assert.match($('status').textContent,/Invalid|Network/);
 }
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
        self.run_ui("const result=" + json.dumps(result) + r""";
 tb={header:{},lines:[{account_name:'Customer credit'}]};$('adjustments').value='[]';
 overrides={'Customer credit':{head:'Trade receivables',ca_approved:true}};
 attention(result);
 const texts=$('attention-list').children.flatMap(g=>g.children[1].children.map(li=>li.children[0].textContent));
 assert.equal(texts.filter(t=>t.includes('Customer credit') && t.includes('Unexpected balance sign')).length,1);
 assert.equal($('attention').textContent,'1 items need your attention');
 """)
