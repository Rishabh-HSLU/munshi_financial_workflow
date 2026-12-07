"""Exact journal validation before UI state or HTTP is changed."""
import unittest
import test_ui_edge_cases as ui


class YearEndEditorTests(unittest.TestCase):
    def test_fractional_rupees_balance_exactly_without_binary_float(self):
        ui.ReviewEdgeCaseTests().run_ui(r'''
 const make=lines=>journalEntry('Year-end accrual',JSON.stringify(lines));
 const row=(name,debit,credit)=>({account_name:name,debit,credit});
 const lines=[row('Expense','0.1','0'),row('Expense two','0.2','0'),row('Accrual','0','0.3')];
 assert.equal(make(lines).lines.length,3);
 lines[2].credit='0.300000000000000001';assert.throws(()=>make(lines),/balanced/);
 assert.throws(()=>journalEntry('  ','[]'),/purpose/);
 assert.throws(()=>make([row('Expense','NaN','0')]),/decimal/);
 assert.throws(()=>make([row('Expense','1','1')]),/one side/);
 assert.throws(()=>make([row('Expense','0','0')]),/non-zero/);
 ''')
