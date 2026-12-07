"""Parked public regressions for the next corpus/accounting implementation pass."""
from datetime import datetime
from decimal import Decimal as D
from io import BytesIO
import unittest

from fastapi.testclient import TestClient
from openpyxl import Workbook

from checks.overnight_gate import enabled, leaves
from checks.statutory_cases import make_case
from src.api.main import app


@unittest.skipUnless(enabled('corpus-accounting'), 'Pending corpus/accounting hardening')
class CorpusAccounting(unittest.TestCase):
    def test_f2_excel_date_cells_infer_full_indian_fy(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append(['Trial Balance as at', datetime(2024, 3, 31)])
        sheet.append(['Particulars', 'Debit', 'Credit'])
        sheet.append(['Bank', '100.25', '0'])
        sheet.append(['Capital', '0', '100.25'])
        data = BytesIO()
        workbook.save(data)
        response = TestClient(app).post('/ingest', files={'file': ('date-cells.xlsx', data.getvalue())},
                                        data={'source_doc_id': 'date-cell', 'user_id': 'offline'})
        self.assertEqual(response.status_code, 200, response.text)
        header = response.json()['header']
        self.assertEqual(header['financial_year_start'], '2023-04-01')
        self.assertEqual(header['financial_year_end'], '2024-03-31')

    def test_tally_carried_profit_does_not_duplicate_current_profit(self):
        body = dict(entity_type='company_schedule_iii', mode='final', trial_balance=dict(
            header=dict(entity_name='Generated Company', financial_year_start='2025-04-01', financial_year_end='2026-03-31'),
            lines=[dict(account_name=name, current_year_debit=str(dr), current_year_credit=str(cr),
                        source_doc_id='offset', timestamp='2026-03-31T00:00:00Z') for name, dr, cr in
                   [('Bank', 1200, 0), ('Capital', 0, 1000), ('Profit & Loss A/c', 0, 100),
                    ('Sales', 0, 200), ('Expenses', 100, 0)]]), mappings={name: {'head': head} for name, head in
                   [('Bank', 'Cash and cash equivalents'), ('Capital', 'Share capital'),
                    ('Profit & Loss A/c', 'Reserves and surplus'), ('Sales', 'Revenue'), ('Expenses', 'Expenses')]})
        response = TestClient(app).post('/compile', json=body)
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(D(result['net_profit']['cy']), D('100'))
        self.assertEqual(D(result['total_equity_and_liabilities']['cy']), D('1200'))
        self.assertEqual(D(result['total_assets']['cy']), D('1200'))

    def test_schedule_iii_deferred_tax_separate_non_current_heads(self):
        for head, debit_tax in [('Deferred tax liabilities (net)', False), ('Deferred tax assets (net)', True)]:
            case = make_case('company_schedule_iii', 42)
            body = dict(case.body, entity_type=case.entity, mode='final')
            # Reverse tax benefit for an asset; charge deferred tax for a liability.
            body['adjustments'] = [dict(adjustment_id='tax', adjustment_type='deferred_tax', source='human',
                purpose='Recognise timing difference in deferred tax', lines=[
                    dict(account_name='Deferred tax balance', debit='125.25' if debit_tax else '0', credit='0' if debit_tax else '125.25'),
                    dict(account_name='Deferred tax charge', debit='0' if debit_tax else '125.25', credit='125.25' if debit_tax else '0')])]
            body['mappings'].update({'Deferred tax balance': {'head': head}, 'Deferred tax charge': {'head': 'Expenses'}})
            response = TestClient(app).post('/compile', json=body)
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            tax = next(n for section in result['sections'] for n in leaves(section) if n.get('name') == 'Deferred tax balance')
            self.assertEqual(D(tax['amounts']['cy']), D('125.25'))
            self.assertEqual(D(result['net_profit']['cy']), case.profit + (D('125.25') if debit_tax else -D('125.25')))
            self.assertEqual(result['total_assets']['cy'], result['total_equity_and_liabilities']['cy'])
