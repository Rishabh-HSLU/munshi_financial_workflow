"""Independent AS-3 audit cases with nonzero comparative profit and accruals."""
from decimal import Decimal as D
from hypothesis import given, settings, strategies as st
import unittest
from fastapi.testclient import TestClient
from src.api.main import app
from test_cash_flow import payload


class ClosureCashFlow(unittest.TestCase):
    def compile(self, body):
        result=TestClient(app).post("/compile",json=body)
        self.assertEqual(result.status_code,200,result.text)
        return result.json()

    @settings(max_examples=40, derandomize=True, deadline=None)
    @given(prior=st.integers(1, 100000), current=st.integers(1, 100000))
    def test_nonzero_prior_profit_is_not_a_capital_cash_inflow(self, prior, current):
        body = payload([('Bank', str(100+current), str(100+prior)),
                        ('Capital', '-100', '-100'), ('Sales', str(-current), str(-prior))],
                       {'Bank':'Cash and cash equivalents', 'Capital':"Proprietor's capital", 'Sales':'Revenue'})
        flow = self.compile(body)['cash_flow']
        self.assertEqual(D(flow['financing']), 0)
        self.assertEqual(D(flow['operating']), current-prior)
        self.assertTrue(flow['is_reconciled'])

    def test_prepaid_interest_accrued_is_only_a_prepaid_asset(self):
        body = payload([('Bank','90','100'), ('Capital','-100','-100'),
                        ('Prepaid accrued interest','10','0')],
                       {'Bank':'Cash and cash equivalents', 'Capital':"Proprietor's capital",
                        'Prepaid accrued interest':'Other assets'})
        flow = self.compile(body)['cash_flow']
        self.assertEqual(D(flow['financing']), -10)
        self.assertEqual(D(flow['investing']), 0)
        self.assertTrue(flow['is_reconciled'])

    def test_tax_in_noncurrent_head_remains_operating(self):
        body = payload([('Bank','95','100'), ('Capital','-100','-100'), ('Advance income tax','5','0')],
                       {'Bank':'Cash and cash equivalents', 'Capital':"Proprietor's capital",
                        'Advance income tax':'Long-term loans and advances'})
        body['entity_type']='company_schedule_iii';body['mappings']['Capital']['head']='Share capital'
        flow = self.compile(body)['cash_flow']
        self.assertEqual(D(flow['tax_paid']), 5)
        self.assertEqual(D(flow['investing']), 0)
        self.assertEqual(D(flow['operating']), -5)

    def test_deferred_tax_credit_in_revenue_reverses_in_pbt(self):
        body = payload([('Bank','100','100'), ('Capital','-100','-100'),
                        ('Deferred tax asset','5','0'), ('Deferred tax benefit','-5','0')],
                       {'Bank':'Cash and cash equivalents', 'Capital':"Proprietor's capital",
                        'Deferred tax asset':'Deferred tax assets (net)', 'Deferred tax benefit':'Revenue'})
        body['entity_type']='company_schedule_iii';body['mappings']['Capital']['head']='Share capital'
        flow = self.compile(body)['cash_flow']
        self.assertEqual(D(flow['profit_before_tax']), 0)
        self.assertEqual(D(flow['operating']), 0)

    def test_non_cash_capitalised_interest_disclosure_is_zero(self):
        body = payload([('Bank','100','100'),('Capital','-100','-100')],
            {'Bank':'Cash and cash equivalents','Capital':"Proprietor's capital",
             'Machine':'Property, plant and equipment','Interest payable':'Long-term borrowings'},
            [dict(adjustment_id='capitalise',adjustment_type='accrual_provision',source='human',
                  purpose='Capitalise accrued borrowing cost without cash',lines=[
                      dict(account_name='Machine',debit='5',credit='0'),
                      dict(account_name='Interest payable',debit='0',credit='5')])])
        flow = self.compile(body)['cash_flow']
        for field in ('operating','investing','financing','interest_paid'):
            self.assertEqual(D(flow[field]), 0, field)
