"""CA text preserves source labels and journals retain explicit types and unique IDs."""
import unittest
import test_ui_edge_cases as ui


class ClosureUI(unittest.TestCase):
    def test_ledger_names_are_verbatim_even_when_containing_internal_words(self):
        ui.ReviewEdgeCaseTests().run_ui(r'''
 const name='F6 quarantine abnormal_sign';tb={header:{},lines:[{account_name:name}]};
 $('adjustments').value='[]';overrides={};assumptions=[];
 const items=attentionItems({final_ready_reasons:[name+': deterministic compiler quarantine abnormal_contra_sign'],warnings:[]});
 assert.equal(items[0].what,name+' · CA review');
 assert.ok(items[0].why.includes(name));
 assert.ok(!items[0].why.includes('deterministic compiler'));
 assert.ok(!items[0].why.includes('abnormal_contra_sign'));
 ''')

    def test_journal_type_and_ids_are_explicit_and_collision_free(self):
        ui.ReviewEdgeCaseTests().run_ui(r'''
 const lines=JSON.stringify([{account_name:'Expense',debit:'1',credit:'0'},{account_name:'Payable',debit:'0',credit:'1'}]);
 Date.now=()=>1234;
 const a=journalEntry('Recognise depreciation',lines,'depreciation');
 const b=journalEntry('Recognise deferred tax',lines,'deferred_tax');
 assert.equal(a.adjustment_type,'depreciation');assert.equal(b.adjustment_type,'deferred_tax');
 assert.notEqual(a.adjustment_id,b.adjustment_id);
 assert.throws(()=>journalEntry('Unknown type',lines,'unknown'),/type/);
 ''')

    def test_preview_includes_partner_appropriation(self):
        ui.ReviewEdgeCaseTests().run_ui(r'''
 tb={header:{},lines:[]};overrides={};assumptions=[];$('adjustments').value='[]';
 const node={name:'P&L Appropriation Account',amounts:{cy:'12.00',py:null},children:[]};
 statement({sections:[],profit_and_loss:null,appropriation:node,final_ready_reasons:[],warnings:[]});
 assert.ok($('preview').children.some(e=>e.textContent==='P&L Appropriation Account'));
 ''')

    def test_suggestion_rationale_scrubs_jargon_in_the_ledger_editor(self):
        ui.ReviewEdgeCaseTests().run_ui(r'''
 const name='F6 quarantine';tb={header:{},lines:[{account_name:name,current_year_debit:'1',current_year_credit:'0'}]};
 $('adjustments').value='[]';$('partners').value='null';$('entity').value='proprietorship';
 schemas={proprietorship:{heads:['Revenue'],sub_heads:['General']}};
 suggestions=[{ledger_name:name,head:'Revenue',confidence:'0.9',rationale:'F6 deterministic compiler quarantine abnormal_contra_sign'}];
 render();const cells=$('rows').children[0].children;
 assert.ok(cells[0].children[0].textContent.startsWith(name+' · '));
 assert.ok(!/F6|deterministic compiler|quarantine|abnormal_contra_sign/.test(cells[3].children[0].textContent));
 ''')
