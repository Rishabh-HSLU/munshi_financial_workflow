"""F15b audit edge cases stay parked independently of the active baseline."""
import unittest

from checks.overnight_gate import enabled
import test_ui_edge_cases as ui


@unittest.skipUnless(enabled('15b-audit'), 'Pending F15b audit hardening')
class PendingAttentionAudit(unittest.TestCase):
    def test_nested_review_reasons_survive_approved_mapping(self):
        ui.ReviewEdgeCaseTests().run_ui(r"""
 tb={header:{},lines:[{account_name:'Bank'}]};$('adjustments').value='[]';$('partners').value='null';
 overrides={Bank:{head:'Cash',ca_approved:true}};
 const leaf={name:'Bank',quarantine_reason:'Review nested allocation evidence'};
 const result={sections:[],warnings:[],final_ready_reasons:[],pending_ca_review:{children:[{children:[{children:[leaf]}]}]}};
 const items=attentionItems(result);
 assert.equal(items.filter(i=>i.what.includes('Bank')).length,1);
 assert.ok(items[0].why.includes(leaf.quarantine_reason));
 """)

    def test_ca_facing_templates_ban_internal_jargon(self):
        ui.ReviewEdgeCaseTests().run_ui(r"""
 tb={header:{},lines:[{account_name:'Bank'}]};$('adjustments').value='[]';$('partners').value='null';
 suggestions=[{ledger_name:'Bank',head:'Cash',confidence:'0.7',rationale:'Bank evidence'}];
 const result={sections:[],warnings:[{ledger_name:'Bank',code:'abnormal_sign'}],final_ready_reasons:['Suspense requires review']};
 const text=attentionItems(result).map(i=>[i.what,i.why,i.fix].join(' ')).join(' ');
 assert.doesNotMatch(text,/\bF6\b|deterministic compiler|quarantine|abnormal_sign/i);
 """)

    def test_tabindex_focus_and_post_ingest_recovery_contracts(self):
        # Execute established failure-preservation and tabindex behavior against real JS.
        ui.ReviewEdgeCaseTests().test_failed_reupload_preserves_statement_and_controls()
        from test_f15b import AttentionTests
        AttentionTests().test_jump_opens_ancestors_scrolls_and_focuses_without_approval()
