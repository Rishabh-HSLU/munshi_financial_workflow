"""Exact Decimal balance validation (never binary float) in the UI helpers.

Warm-Stone rework: multi-line journals are now posted from the JV form with
a single exact amount applied to both sides, so the fractional-rupee
invariant is asserted where exactness actually lives in ``app.js`` --
``exactSumDecimals``/``exactDiff`` and the CA-review totals -- plus the
written-purpose requirement on the JV form. Server-side adjustment
validation remains the authoritative Decimal gate.
"""
from pathlib import Path
import unittest

import test_ui_edge_cases as ui

APP_JS = Path("src/api/static/app.js").read_text(encoding="utf-8")


class YearEndEditorTests(unittest.TestCase):
    def test_fractional_rupees_balance_exactly_without_binary_float(self):
        ui.ReviewEdgeCaseTests().run_ui(r'''
  const row=(name,debit,credit)=>({account_name:name,debit,credit});
  const lines=[row('Expense','0.1','0'),row('Expense two','0.2','0'),row('Accrual','0','0.3')];
  assert.equal(exactSumDecimals(lines.map(l=>l.debit)), '0.30');
  assert.equal(exactSumDecimals(lines.map(l=>l.debit)), exactSumDecimals(lines.map(l=>l.credit)));
  // The binary-float lookalike 0.300000000000000001 must NOT balance.
  lines[2].credit='0.300000000000000001';
  assert.notEqual(exactSumDecimals(lines.map(l=>l.debit)), exactSumDecimals(lines.map(l=>l.credit)));
  assert.equal(exactDiff(exactSumDecimals(lines.map(l=>l.debit)), exactSumDecimals(lines.map(l=>l.credit))), '-0.000000000000000001');
  const t=computeCaReviewTotals([
    {account_name:'Expense',debit:'0.1',credit:'0'},
    {account_name:'Expense two',debit:'0.2',credit:'0'},
    {account_name:'Accrual',debit:'0',credit:'0.300000000000000001'},
  ]);
  assert.equal(t.balanced,false);
  assert.equal(t.valid,true);
  assert.notEqual(t.diffStr,'0.000000000000000000');
  const balanced=computeCaReviewTotals([
    {account_name:'Expense',debit:'0.1',credit:'0'},
    {account_name:'Expense two',debit:'0.2',credit:'0'},
    {account_name:'Accrual',debit:'0',credit:'0.3'},
  ]);
  assert.equal(balanced.valid,true);
  assert.equal(balanced.balanced,true);
  assert.equal(balanced.drStr,'0.30'); assert.equal(balanced.crStr,'0.30');
  // Both-sides and non-decimal rows are invalid, never silently balanced.
  assert.equal(computeCaReviewTotals([{account_name:'X',debit:'1',credit:'1'}]).valid,false);
  assert.equal(computeCaReviewTotals([{account_name:'X',debit:'NaN',credit:'0'}]).valid,false);
  assert.equal(computeCaReviewTotals([{account_name:'X',debit:'0',credit:'0'}]).balanced,false);
  ''')

    def test_jv_form_requires_written_purpose_and_distinct_accounts(self):
        self.assertIn('Written purpose is required.', APP_JS)
        self.assertIn('Debit and Credit ledgers must be non-empty and different.', APP_JS)
        self.assertIn('Enter a positive exact decimal amount.', APP_JS)
