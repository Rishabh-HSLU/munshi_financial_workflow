"""Cash flows use classified movements and documented non-cash journals."""
from decimal import Decimal as D
import unittest
from hypothesis import given, settings, strategies as st
from hypothesis.configuration import set_hypothesis_home_dir
from pathlib import Path

set_hypothesis_home_dir(Path(__file__).resolve().parents[1] / "reports/hypothesis")
from fastapi.testclient import TestClient
from src.api.main import app
from checks.overnight_gate import verify_cash_flow


def payload(rows, heads, adjustments=()):
    return dict(entity_type='proprietorship',mode='final',mappings={n:{'head':h} for n,h in heads.items()},
        adjustments=list(adjustments),trial_balance=dict(header=dict(entity_name='Generated business',
            financial_year_start='2025-04-01',financial_year_end='2026-03-31'),lines=[dict(account_name=n,
                current_year_debit=str(max(D(cy),0)),current_year_credit=str(max(-D(cy),0)),
                previous_year_debit=str(max(D(py),0)),previous_year_credit=str(max(-D(py),0)),
                source_doc_id='cash-flow-test',timestamp='2026-03-31T00:00:00Z') for n,cy,py in rows]))


class CashFlowTests(unittest.TestCase):
    def compile(self,body):
        response=TestClient(app).post('/compile',json=body)
        self.assertEqual(response.status_code,200,response.text)
        return response.json()

    def test_non_cash_loan_for_asset_has_no_investing_or_financing_cash(self):
        body=payload([('Bank','100','100'),('Capital','-100','-100')],
            {'Bank':'Cash and cash equivalents','Capital':"Proprietor's capital",'Machine':'Property, plant and equipment','Loan':'Long-term borrowings'},
            [dict(adjustment_id='loan-asset',adjustment_type='accrual_provision',source='human',purpose='Recognise equipment acquired directly through lender',
                  lines=[dict(account_name='Machine',debit='25.125',credit='0'),dict(account_name='Loan',debit='0',credit='25.125')])])
        result=self.compile(body)
        verify_cash_flow(result,D(100),D(100),False)
        for field in ('operating','investing','financing'):
            self.assertEqual(D(result['cash_flow'][field]),0)

    def test_depreciation_addback_and_asset_purchase_are_not_double_counted(self):
        body=payload([('Bank','90','100'),('Capital','-100','-100'),('Machine','20','0'),('Depreciation','10','0'),('Accumulated depreciation','-10','0'),('Sales','-10','0')],
            {'Bank':'Cash and cash equivalents','Capital':"Proprietor's capital",'Machine':'Property, plant and equipment',
             'Depreciation':'Expenses','Accumulated depreciation':'Property, plant and equipment','Sales':'Revenue'})
        body['mappings']['Accumulated depreciation']['is_contra']=True
        result=self.compile(body);verify_cash_flow(result,D(90),D(100),False)
        self.assertEqual(D(result['cash_flow']['non_cash_adjustments']),10)
        self.assertEqual(D(result['cash_flow']['operating']),10)
        self.assertEqual(D(result['cash_flow']['investing']),-20)
        self.assertEqual(D(result['cash_flow']['financing']),0)

    def test_current_and_deferred_tax_are_deducted_once(self):
        body=payload([('Bank','127','100'),('Capital','-100','-100'),('Sales','-30','0'),
                      ('Current tax expense','5','0'),('Deferred tax expense','3','0'),
                      ('Income tax payable','-2','0'),('Deferred tax payable','-3','0')],
            {'Bank':'Cash and cash equivalents','Capital':'Share capital','Sales':'Revenue',
             'Current tax expense':'Expenses','Deferred tax expense':'Expenses',
             'Income tax payable':'Short-term provisions','Deferred tax payable':'Deferred tax liabilities (net)'})
        body['entity_type']='company_schedule_iii'
        result=self.compile(body);verify_cash_flow(result,D(127),D(100),False)
        for field,value in [('profit_before_tax','30'),('tax_paid','3'),('operating','27'),('financing','0')]:
            self.assertEqual(D(result['cash_flow'][field]),D(value))

    def test_interest_cash_payment_and_investment_receipt_use_accrual_movements(self):
        body=payload([('Bank','142','100'),('Capital','-100','-100'),('Sales','-50','0'),
                      ('Interest expense','20','0'),('Accrued interest payable','-5','0'),
                      ('Interest income','-10','0'),('Interest receivable','3','0')],
            {'Bank':'Cash and cash equivalents','Capital':"Proprietor's capital",'Sales':'Revenue',
             'Interest expense':'Expenses','Accrued interest payable':'Other liabilities',
             'Interest income':'Revenue','Interest receivable':'Other assets'})
        result=self.compile(body);verify_cash_flow(result,D(142),D(100),False)
        for field,value in [('operating','50'),('investing','7'),('financing','-15'),
                            ('interest_paid','15'),('investment_income_received','7')]:
            self.assertEqual(D(result['cash_flow'][field]),D(value),field)

    def test_non_cash_interest_accrual_and_capitalisation_do_not_create_cash_flows(self):
        for payable_head in ('Other liabilities','Long-term borrowings'):
            body=payload([('Bank','100','100'),('Capital','-100','-100')],
                {'Bank':'Cash and cash equivalents','Capital':"Proprietor's capital",'Interest expense':'Expenses','Accrued interest payable':payable_head},
                [dict(adjustment_id='interest',adjustment_type='accrual_provision',source='human',purpose='Accrue financing cost without a cash payment',
                      lines=[dict(account_name='Interest expense',debit='20',credit='0'),dict(account_name='Accrued interest payable',debit='0',credit='20')])])
            result=self.compile(body);verify_cash_flow(result,D(100),D(100),False)
            for field in ('operating','investing','financing','interest_paid'):
                self.assertEqual(D(result['cash_flow'][field]),0,(payable_head,field))

    def test_settling_prior_interest_payable_is_financing_cash(self):
        body=payload([('Bank','100','105'),('Capital','-100','-100'),('Interest payable','0','-5')],
            {'Bank':'Cash and cash equivalents','Capital':"Proprietor's capital",'Interest payable':'Other liabilities'})
        result=self.compile(body);verify_cash_flow(result,D(100),D(105),False)
        self.assertEqual(D(result['cash_flow']['operating']),0)
        self.assertEqual(D(result['cash_flow']['financing']),-5)

    @settings(max_examples=60, derandomize=True, deadline=None)
    @given(expense=st.integers(0,10**6), income=st.integers(0,10**6),
           payable_share=st.integers(0,100), receivable_share=st.integers(0,100),
           borrow=st.booleans(), investment=st.booleans())
    def test_fractional_interest_accrual_classification_property(self,expense,income,payable_share,receivable_share,borrow,investment):
        capital,sales=D('100000000'),D('123.45')
        expense,income=D(expense)/100,D(income)/100
        payable,receivable=expense*D(payable_share)/100,income*D(receivable_share)/100
        cash=capital+sales+income-receivable-expense+payable
        body=payload([('Bank',str(cash),str(capital)),('Capital',str(-capital),str(-capital)),('Sales',str(-sales),'0'),
                      ('Interest expense',str(expense),'0'),('Accrued interest payable',str(-payable),'0'),
                      ('Interest income',str(-income),'0'),('Interest receivable',str(receivable),'0')],
            {'Bank':'Cash and cash equivalents','Capital':"Proprietor's capital",'Sales':'Revenue',
             'Interest expense':'Expenses','Accrued interest payable':'Long-term borrowings' if borrow else 'Other liabilities',
             'Interest income':'Revenue','Interest receivable':'Investments' if investment else 'Other assets'})
        result=self.compile(body);verify_cash_flow(result,cash,capital,False)
        self.assertEqual(D(result['cash_flow']['operating']),sales)
        self.assertEqual(D(result['cash_flow']['investing']),income-receivable)
        self.assertEqual(D(result['cash_flow']['financing']),payable-expense)
