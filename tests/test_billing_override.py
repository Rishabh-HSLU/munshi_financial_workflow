"""Explicit billing overrides preserve actual records and bound unknown new calls."""
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from checks.backtest import Budget, BudgetStop, ledger_spend


class BillingOverrideTests(unittest.TestCase):
    def test_history_is_waived_only_explicitly_and_known_cost_is_retained(self):
        with TemporaryDirectory() as directory:
            ledger=Path(directory)/'usage.jsonl'
            original='\n'.join(json.dumps(r) for r in [
                {'model_name':'command-a-vision-07-2025','status':'success','inr_cost':'12.25'},
                {'model_name':'command-a-vision-07-2025','status':'failure','inr_cost':'0'}])+'\n'
            ledger.write_text(original)
            with self.assertRaises(BudgetStop):ledger_spend(ledger)
            self.assertEqual(ledger_spend(ledger,unpriced_override='User authorization'),D('12.25'))
            self.assertEqual(ledger.read_text(),original)

    def test_new_unknown_usage_consumes_reserved_upper_bound_across_runs(self):
        with TemporaryDirectory() as directory:
            ledger=Path(directory)/'usage.jsonl';ledger.write_text('')
            reserve=ledger.with_suffix('.reservation.json')
            budget=Budget(D('20'),reservation_path=reserve,unpriced_override='User authorization',usage_ledger=ledger)
            for source in ('first','second'):
                budget.reserve(D('10'))
                with ledger.open('a') as stream:
                    stream.write(json.dumps({'source_doc_id':source,'model_name':'command-a-vision-07-2025','status':'failure','inr_cost':'0'})+'\n')
                budget.settle(None)
                self.assertFalse(reserve.exists())
            self.assertEqual(budget.spent,D('20'))
            self.assertEqual(budget.estimated_spent,D('20'))
            self.assertEqual(ledger_spend(ledger,unpriced_override='User authorization'),D('20'))
            with self.assertRaises(BudgetStop):budget.reserve(D('.01'))
            with self.assertRaises(BudgetStop):ledger_spend(ledger)
            self.assertTrue(all(json.loads(line)['inr_cost']=='0' for line in ledger.read_text().splitlines()))

    def test_override_does_not_clear_an_ambiguous_concurrent_reservation(self):
        with TemporaryDirectory() as directory:
            ledger=Path(directory)/'usage.jsonl';ledger.write_text('')
            reserve=ledger.with_suffix('.reservation.json')
            budget=Budget(D('20'),reservation_path=reserve,unpriced_override='User authorization',usage_ledger=ledger)
            budget.reserve(D('10'))
            # A conflicting writer prevents attribution to a single request.
            ledger.write_text('\n'.join(json.dumps({'model_name':'model','status':'failure','inr_cost':'0'}) for _ in range(2))+'\n')
            with self.assertRaises(BudgetStop):budget.settle(None)
            self.assertTrue(reserve.exists())
