"""Execute the real UI attention templates and navigation without a provider."""
import unittest

import test_ui_edge_cases as ui


class AttentionTests(unittest.TestCase):
    def run_ui(self, body):
        ui.ReviewEdgeCaseTests().run_ui(r"""
 tb={header:{},lines:[{account_name:'Bank'},{account_name:'Capital'}]};
 $('adjustments').value='[]';$('partners').value='null';
 schemas={proprietorship:{heads:['Cash','Capital'],sub_heads:['General']}};
 const result={sections:[],final_ready_reasons:[],warnings:[]};
 render();
 """ + body)

    def test_expanded_groups_and_deterministic_templates(self):
        self.run_ui(r"""
 assumptions=['FY inferred','Entity needs confirmation'];
 result.final_ready_reasons=['Partner terms require CA review: supply ratios totaling exactly 100%'];
 attention(result);
 const groups=$('attention-list').children;
 assert.deepEqual(Array.from(groups,g=>g.children[0].textContent),['FY and entity','Ledger classification','Statement checks']);
 assert.equal($('attention').textContent,'5 items need your attention');
 for(const group of groups) for(const li of group.children[1].children){
   assert.match(li.children[0].textContent,/^What · /);
   assert.match(li.children[1].textContent,/^Why · /);
   assert.match(li.children[2].textContent,/^1-Click Fix · /);
 }
 const items=attentionItems(result);
 assert.match(items[0].why,/April–March/);assert.equal(items[0].target,'fy-start');
 assert.equal(items[1].target,'entity');assert.equal(items[4].target,'partners');
 assert.match(items[2].why,/No statement head/);
 const before=JSON.stringify(items);attention(result);assert.equal(JSON.stringify(attentionItems(result)),before);
 """)

    def test_f6_rationale_is_text_and_requires_explicit_approval(self):
        self.run_ui(r"""
 for(const confidence of ['0.79','0.99']) {
   overrides={};suggestions=[{ledger_name:'Bank',head:'Cash',confidence,rationale:'<img src=x onerror=alert(1)> Cash evidence'}];
   render();attention(result);
   const item=attentionItems(result)[0];
   assert.match(item.why,/Suggestion rationale: <img/);assert.ok(item.why.includes(confidence));
   assert.equal(item.why.includes('below 0.80'),confidence==='0.79');
   assert.equal(overrides.Bank.ca_approved,false);
   const why=$('attention-list').children[0].children[1].children[0].children[1];
   assert.equal(why.children.length,0);assert.ok(why.textContent.includes('<img'));
   overrides.Bank.ca_approved=true;
   assert.equal(attentionItems(result).some(i=>i.what.startsWith('Bank')),false);
 }
 """)

    def test_quarantine_and_warnings_remain_after_approval_and_deduplicate(self):
        self.run_ui(r"""
 overrides={Bank:{head:'Cash',ca_approved:true},Capital:{head:'Capital',ca_approved:true}};
 result.pending_ca_review={children:[{name:'Bank',quarantine_reason:'F4 suspense quarantine'}]};
 result.final_ready_reasons=['Bank: F4 suspense quarantine','Capital: abnormal_sign','Partner terms require CA review','Partner terms require CA review'];
 result.warnings=[{ledger_name:'Capital',code:'abnormal_sign',period:'CY'},{ledger_name:'Capital',code:'abnormal_sign',period:'PY'}];
 const items=attentionItems(result);assert.equal(items.length,3);
 assert.match(items[0].why,/F4 suspense pending review/);
 assert.match(items[2].why,/opposite sign/);assert.equal(items[2].target,'ledger-1');
 attention(result);assert.equal($('attention').textContent,'3 items need your attention');
 """)

    def test_jump_opens_ancestors_scrolls_and_focuses_without_approval(self):
        self.run_ui(r"""
 attention(result);
 const fix=$('attention-list').children[0].children[1].children[0].children[2];
 assert.equal(fix.href,'#ledger-0');
 const calls=[],target=$('ledger-0'),outer={tagName:'DETAILS',open:false},inner={tagName:'DETAILS',open:false,parentElement:outer};
 target.parentElement=inner;
 target.setAttribute=(name,value)=>calls.push([name,value]);
 target.focus=options=>calls.push(['focus',options.preventScroll]);
 target.scrollIntoView=options=>calls.push(['scroll',options.block]);
 const before=JSON.stringify(overrides);
 fix.onclick({preventDefault:()=>calls.push(['preventDefault'])});
 assert.equal(outer.open,true);assert.equal(inner.open,true);
 assert.equal(JSON.stringify(overrides),before);
 assert.deepEqual(calls,[['preventDefault'],['tabindex','-1'],['focus',true],['scroll','center']]);
 // Ledger order, including adjustment-only ledgers, owns stable targets.
 $('adjustments').value='[{"lines":[{"account_name":"Accrual"}]}]';render();
 overrides={Accrual:{head:'Cash',ca_approved:false},Bank:{head:'Cash',ca_approved:true},Capital:{head:'Capital',ca_approved:true}};
 assert.equal(attentionItems(result)[0].target,'ledger-2');
 """)

    def test_clear_attention_has_zero_count_and_no_empty_groups(self):
        self.run_ui(r"""
 overrides={Bank:{head:'Cash',ca_approved:true},Capital:{head:'Capital',ca_approved:true}};
 attention(result);assert.equal($('attention-list').children.length,0);
 assert.equal($('attention').textContent,'0 items need your attention');
 """)

    def test_classified_ledgers_jump_to_rendered_statement_lines(self):
        self.run_ui(r"""
 result.sections=[{name:'Assets',amounts:{cy:'10'},children:[{name:'Bank',amounts:{cy:'10'}}]}];
 overrides.Bank={head:'Cash',ca_approved:true};
 result.warnings=[{ledger_name:'Bank',code:'abnormal_sign'}];
 statement(result);
 assert.equal(ledgerTarget(result,'Bank'),'statement-ledger-0');
 assert.equal(ledgerTarget(result,'Capital'),'ledger-1');
 assert.equal(ledgerTarget(result,'Unlisted'),'preview');
 const table=$('preview').children[2],line=table.children[2];
 assert.equal(line.id,'statement-ledger-0');
 assert.equal(line.children[0].children[0].href,'#ledger-0');
 const items=attentionItems(result);
 assert.equal(items.find(i=>i.what.includes('Unexpected balance sign')).target,line.id);
 overrides.Bank.ca_approved=false;
 assert.equal(attentionItems(result)[0].target,line.id);
 """)
