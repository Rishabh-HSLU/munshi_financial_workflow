"""Read the populated input table, not instructions, templates or workings."""
from decimal import Decimal as D
from io import BytesIO
from pathlib import Path
import unittest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from src.api.main import app


class WorkbookSheetSelection(unittest.TestCase):
    def test_publisher_adjusted_input_ignores_blank_templates_and_post_total_workings(self):
        path=Path('tests/fixtures/backtest/proprietorship_03_sharma_xlsx/trial-balance-format-excel.xlsx')
        response=TestClient(app).post('/ingest',files={'file':(path.name,path.read_bytes())})
        self.assertEqual(response.status_code,200,response.text)
        tb=response.json();rows=tb['lines']
        self.assertEqual(sum(D(r['current_year_debit']) for r in rows),D('3923500'))
        self.assertEqual(sum(D(r['current_year_credit']) for r in rows),D('3923500'))
        self.assertEqual(len(rows),22)
        self.assertEqual(next(D(r['current_year_debit']) for r in rows if r['account_name']=='Shop rent'),D('120000'))
        self.assertEqual(tb['header']['financial_year_start'],'2025-04-01')
        self.assertFalse(any('expected' in r['account_name'] or 'not in the trial balance' in r['account_name'] for r in rows))

    def test_multiple_populated_trial_balances_are_not_chosen_silently(self):
        workbook=Workbook()
        for sheet in (workbook.active,workbook.create_sheet('Other business')):
            sheet.append(['Particulars','Debit','Credit'])
            sheet.append(['Bank','10','0']);sheet.append(['Capital','0','10'])
        data=BytesIO();workbook.save(data)
        response=TestClient(app).post('/ingest',files={'file':('ambiguous.xlsx',data.getvalue())})
        self.assertEqual(response.status_code,422,response.text)
        self.assertIn('worksheet',response.json()['detail'].lower())
