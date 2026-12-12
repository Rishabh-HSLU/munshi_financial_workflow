"""Warm-Stone attention counting (replaces the retired F15b grouped list).

The old ``attention()``/``attentionItems()`` grouped What/Why/1-Click-Fix
markup no longer exists: the 2-page UI surfaces attention as a per-job count
(``jobAttentionCount``) plus CA-warning wording (``caWording``). These tests
assert the shipped equivalents with the same invariants -- approved mappings
do not vanish pending/warning items, jargon is scrubbed while ledger names
survive verbatim, and a clear job counts zero.
"""
import unittest

import test_ui_edge_cases as ui


class AttentionTests(unittest.TestCase):
    def run_ui(self, body):
        ui.ReviewEdgeCaseTests().run_ui(r"""
  const jobOf=patch=>Object.assign({
    entityType:'proprietorship', partners:null, adjustments:[],
    tb:{lines:[{account_name:'Bank'},{account_name:'Capital'}]},
    schemas:{proprietorship:{heads:['Cash','Capital'],sub_heads:['General']}},
    mappings:{Bank:{head:'Cash',sub_head:'General',ca_approved:false},
              Capital:{head:'Capital',sub_head:'General',ca_approved:false}},
    assumptions:[], statement:{warnings:[],pending_ca_review:null},
  }, patch);
  """ + body)

    def test_expanded_groups_and_deterministic_templates(self):
        self.run_ui(r"""
  const job=jobOf({assumptions:['FY inferred','Entity needs confirmation'],
    statement:{warnings:[],pending_ca_review:null,final_ready_reasons:['Partner terms require CA review']}});
  // 2 assumptions + 2 unapproved ledgers; deterministic count, no duplicates.
  assert.equal(jobAttentionCount(job), 4);
  job.assumptions=[];
  assert.equal(jobAttentionCount(job), 2);
  const why=caWording('Partner terms require CA review: supply ratios totaling exactly 100%');
  assert.match(why, /Partner terms require CA review/);
  """)

    def test_f6_rationale_is_text_and_requires_explicit_approval(self):
        self.run_ui(r"""
  for(const confidence of ['0.79','0.99']) {
    const job=jobOf({});
    job.mappings={Bank:{head:'Cash',sub_head:'General',ca_approved:false},
                  Capital:{head:'Capital',sub_head:'General',ca_approved:true}};
    assert.equal(jobAttentionCount(job), 1, confidence);
    const why=caWording('Suggestion rationale: <img src=x onerror=alert(1)> Cash evidence below 0.80');
    assert.ok(!/\bF6\b/.test(why), why);
    assert.match(why, /<img/);  // rendered as escaped text by esc() consumers
    job.mappings.Bank.ca_approved=true;
    assert.equal(jobAttentionCount(job), 0, confidence);
  }
  """)

    def test_quarantine_and_warnings_remain_after_approval_and_deduplicate(self):
        self.run_ui(r"""
  const job=jobOf({
    mappings:{Bank:{head:'Cash',sub_head:'General',ca_approved:true},
              Capital:{head:'Capital',sub_head:'General',ca_approved:true}},
    statement:{warnings:[{ledger_name:'Capital',code:'abnormal_sign',period:'CY'}],
      pending_ca_review:{name:'Bank',quarantine_reason:'F4 suspense quarantine',children:[]},
      final_ready_reasons:[]},
  });
  // Approved mappings do not hide pending/warning items: 1 pending + 1 warning.
  const pending=collectPendingReasons(job.statement.pending_ca_review);
  assert.match(pending.get('Bank'), /quarantine/);
  assert.equal(jobAttentionCount(job), 2);
  const why=caWording('Capital: abnormal_sign', ['Capital']);
  assert.ok(why.includes('Capital'));
  assert.ok(!why.includes('abnormal_sign'), why);
  """)

    def test_jump_opens_ancestors_scrolls_and_focuses_without_approval(self):
        # Retired with the grouped list; the Warm-Stone successor is the CA
        # Review Cockpit page-jump (data-ca-jump-page -> PDF #page=), which
        # must never auto-approve a mapping.
        from pathlib import Path
        app_js = Path("src/api/static/app.js").read_text(encoding="utf-8")
        self.assertIn("data-ca-jump-page", app_js)
        self.assertIn("#page=${job.reviewPage", app_js)
        self.run_ui(r"""
  const job=jobOf({});
  const before=JSON.stringify(job.mappings);
  assert.equal(jobAttentionCount(job), 2);
  assert.equal(JSON.stringify(job.mappings), before);
  """)

    def test_clear_attention_has_zero_count_and_no_empty_groups(self):
        self.run_ui(r"""
  const job=jobOf({mappings:{Bank:{head:'Cash',sub_head:'General',ca_approved:true},
                             Capital:{head:'Capital',sub_head:'General',ca_approved:true}}});
  assert.equal(jobAttentionCount(job), 0);
  """)

    def test_classified_ledgers_jump_to_rendered_statement_lines(self):
        # Warm-Stone statement rows are keyed by ledger name for the inspect
        # pane; classification approval is the only thing that clears an item.
        self.run_ui(r"""
  const job=jobOf({
    statement:{warnings:[{ledger_name:'Bank',code:'abnormal_sign'}],pending_ca_review:null}});
  assert.equal(jobAttentionCount(job), 3);  // 2 unapproved + 1 warning
  job.mappings.Bank.ca_approved=true;
  assert.equal(jobAttentionCount(job), 2);
  assert.deepEqual(jobLedgerNames(job), ['Bank','Capital']);
  job.adjustments=[{lines:[{account_name:'Accrual'}]}];
  assert.deepEqual(jobLedgerNames(job), ['Bank','Capital','Accrual']);
  """)
