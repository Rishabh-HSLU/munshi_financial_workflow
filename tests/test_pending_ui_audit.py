"""F15b-audit-era edge cases, re-expressed for the Warm-Stone UI.

Nested pending reasons, CA-facing jargon bans, and failed-upload state
preservation are live invariants of the shipped helpers / dashboard flow,
independent of the retired attention-list markup.
"""
import unittest

from checks.overnight_gate import enabled
import test_ui_edge_cases as ui


@unittest.skipUnless(enabled('15b-audit'), 'Pending F15b audit hardening')
class PendingAttentionAudit(unittest.TestCase):
    def test_nested_review_reasons_survive_approved_mapping(self):
        ui.ReviewEdgeCaseTests().run_ui(r"""
  const leaf={name:'Bank',quarantine_reason:'Review nested allocation evidence'};
  const pending=collectPendingReasons({children:[{children:[{children:[leaf]}]}]});
  assert.equal(pending.size,1);
  assert.ok(pending.get('Bank').includes(leaf.quarantine_reason));
  const job={entityType:'proprietorship',partners:null,adjustments:[],
    tb:{lines:[{account_name:'Bank'}]},schemas:null,
    mappings:{Bank:{head:'Cash',sub_head:'General',ca_approved:true}},
    assumptions:[],statement:{warnings:[],pending_ca_review:{children:[{children:[{children:[leaf]}]}]}}};
  assert.equal(jobAttentionCount(job), 1);
  """)

    def test_ca_facing_templates_ban_internal_jargon(self):
        ui.ReviewEdgeCaseTests().run_ui(r"""
  const text=caWording('Suspense requires review · F6 deterministic compiler quarantine abnormal_sign abnormal_contra_sign');
  assert.doesNotMatch(text,/\bF6\b|deterministic compiler|quarantine|abnormal_sign|abnormal_contra_sign/i);
  assert.match(text,/pending review|Suspense requires review/);
  """)

    def test_tabindex_focus_and_post_ingest_recovery_contracts(self):
        # Failed re-upload preserves the prior job in the dashboard (the
        # Warm-Stone successor of the old recovery contract).
        ui.ReviewEdgeCaseTests().test_failed_reupload_preserves_statement_and_controls()
        ui.ReviewEdgeCaseTests().test_warm_stone_shell_loads_and_navigation_toggles_body_class()
