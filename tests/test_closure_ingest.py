"""Audit regressions for wrapped headers, time cells and scan retries."""
from datetime import date, time
from decimal import Decimal as D
from io import BytesIO
import json
from pathlib import Path
import unittest
from unittest.mock import patch
from fastapi.testclient import TestClient
from openpyxl import Workbook
from src.api.main import app
from src.ingest.pdf_trial_balance import read_pdf_trial_balance, _deduplicate_tally_subtotals
from src.engine.trial_balance import LedgerAccountLine
from datetime import datetime, timezone


class ClosureIngest(unittest.TestCase):
    def test_time_serial_never_becomes_a_financial_year_date(self):
        book=Workbook();sheet=book.active
        sheet.append(['Trial Balance as at',date(2024,3,31)])
        sheet.append(['Printed at',time(18,35)])
        # Date/time combined formatting used by publisher exports, including serial < 1.
        sheet['B2'].number_format='dd/mm/yyyy hh:mm'
        sheet.append(['Account\nName','Closing\nDebit','Closing\nCredit'])
        sheet.append(['Bank','100','0']);sheet.append(['Capital','0','100'])
        data=BytesIO();book.save(data)
        result=TestClient(app).post('/ingest',files={'file':('wrapped.xlsx',data.getvalue())})
        self.assertEqual(result.status_code,200,result.text)
        self.assertEqual(result.json()['header']['financial_year_end'],'2024-03-31')

    def test_sales_group_with_one_child_is_removed_but_standalone_sales_kept(self):
        now=datetime.now(timezone.utc)
        rows=[LedgerAccountLine(n,D(dr),D(cr),'generated',now) for n,dr,cr in
              [('Bank','100','0'),('Sales','0','100'),('Retail sales','0','100')]]
        self.assertEqual([r.account_name for r in _deduplicate_tally_subtotals(rows,[0,0,1])],['Bank','Retail sales'])
        self.assertEqual(len(_deduplicate_tally_subtotals(rows[:2],[0,0])),2)

    def test_empty_scan_name_is_retried_with_structured_feedback(self):
        valid={'rows':[{'account_name':'Bank','debit':'10','credit':'0'},
                       {'account_name':'Capital','debit':'0','credit':'10'}]}
        invalid={'rows':[{'account_name':'','debit':'10','credit':'0'}]}
        calls=[]
        def gateway(messages, **kwargs):
            calls.append(messages[0]['content'][0]['text'])
            kwargs['validate_response'](json.dumps(invalid if len(calls)==1 else valid))
        with patch('src.ingest.pdf_trial_balance._extract_pages',return_value=['']), \
             patch('src.ingest.pdf_trial_balance._render_page_images',return_value=[]), \
             patch('src.ingest.pdf_trial_balance.call_ai',side_effect=gateway):
            trial=read_pdf_trial_balance(Path('generated.pdf'),source_doc_id='scan',
                financial_year_start=date(2025,4,1),financial_year_end=date(2026,3,31))
        self.assertEqual(len(trial.lines),2)
        self.assertEqual(len(calls),2)
        self.assertIn('account_name',calls[1])

    def test_multipage_text_table_repeated_headers_do_not_become_names(self):
        pages=['Particulars  Closing Balance\nBank  10 Dr\nCarried Over  10 Dr',
               'Generated business\nTrial Balance\nParticulars  Closing Balance\nCapital  10 Cr\nGrand Total  10']
        with patch('src.ingest.pdf_trial_balance._extract_pages',return_value=pages), \
             patch('src.ingest.pdf_trial_balance.call_ai',side_effect=AssertionError('text must stay offline')):
            trial=read_pdf_trial_balance(Path('generated.pdf'),source_doc_id='scan',
                financial_year_start=date(2025,4,1),financial_year_end=date(2026,3,31))
        self.assertEqual([r.account_name for r in trial.lines],['Bank','Capital'])

    def test_generic_scan_removes_only_proven_known_group_subtotals(self):
        rows=[dict(account_name=n,debit=dr,credit=cr) for n,dr,cr in
              [('Current Assets','30','0'),('Bank','10','0'),('Debtors','20','0'),
               ('Capital Account','0','30'),('Owner capital','0','30')]]
        def gateway(messages,**kwargs):
            kwargs['validate_response'](json.dumps({'rows':rows,'grand_total':{'debit':'30','credit':'30'}}))
        with patch('src.ingest.pdf_trial_balance._extract_pages',return_value=['','']), \
             patch('src.ingest.pdf_trial_balance._render_page_images',return_value=[]), \
             patch('src.ingest.pdf_trial_balance.call_ai',side_effect=gateway):
            trial=read_pdf_trial_balance(Path('generated.pdf'),source_doc_id='scan',
                financial_year_start=date(2025,4,1),financial_year_end=date(2026,3,31))
        self.assertEqual([r.account_name for r in trial.lines],['Bank','Debtors','Owner capital'])

    def test_each_scanned_page_is_read_and_combined_before_reconciliation(self):
        pages=[{'rows':[{'account_name':'Bank','debit':'10','credit':'0'}],'grand_total':None},
               {'rows':[{'account_name':'Capital','debit':'0','credit':'10'}],
                'grand_total':{'debit':'10','credit':'10'}}]
        calls=[]
        def gateway(messages,**kwargs):
            images=[part for part in messages[0]['content'] if part['type']=='image_url']
            self.assertEqual(len(images),1,'Read each page independently; never ignore later images')
            kwargs['validate_response'](json.dumps(pages[len(calls)]));calls.append(images[0])
        images=[{'type':'image_url','image_url':{'url':'page-one'}},
                {'type':'image_url','image_url':{'url':'page-two'}}]
        with patch('src.ingest.pdf_trial_balance._extract_pages',return_value=['','']), \
             patch('src.ingest.pdf_trial_balance._render_page_images',return_value=images), \
             patch.dict('os.environ',{'AI_PROVIDER':'live'}), \
             patch('src.ingest.pdf_trial_balance._ocr_table_reference',return_value=''), \
             patch('src.ingest.pdf_trial_balance.call_ai',side_effect=gateway):
            trial=read_pdf_trial_balance(Path('generated.pdf'),source_doc_id='scan',
                financial_year_start=date(2025,4,1),financial_year_end=date(2026,3,31))
        self.assertEqual(len(calls),2)
        self.assertEqual([r.account_name for r in trial.lines],['Bank','Capital'])

    def test_text_continuation_without_repeated_header_retains_column_contract(self):
        pages=['Particulars  Closing Balance\nBank  10 Dr\nCarried Over  10 Dr',
               'Capital  10 Cr\nGrand Total  10']
        with patch('src.ingest.pdf_trial_balance._extract_pages',return_value=pages):
            trial=read_pdf_trial_balance(Path('generated.pdf'),source_doc_id='scan',
                financial_year_start=date(2025,4,1),financial_year_end=date(2026,3,31))
        self.assertEqual([r.account_name for r in trial.lines],['Bank','Capital'])

    def test_wrapped_adjusted_headers_derive_closing_balances_from_movements(self):
        book=Workbook();sheet=book.active
        sheet.append(['Trial Balance as at',date(2024,3,31)])
        sheet.append(['Account\nName','Unadjusted\nDr','Adjustment\nDr','Unadjusted\nCr',
                      'Adjustment\nCr','Adjusted\nDr','Adjusted\nCr'])
        sheet.append(['Bank','100','25','0','0',None,None])
        sheet.append(['Capital','0','0','100','25',None,None])
        data=BytesIO();book.save(data)
        result=TestClient(app).post('/ingest',files={'file':('adjusted.xlsx',data.getvalue())})
        self.assertEqual(result.status_code,200,result.text)
        rows={r['account_name']:r for r in result.json()['lines']}
        self.assertEqual(D(rows['Bank']['current_year_debit']),125)
        self.assertEqual(D(rows['Capital']['current_year_credit']),125)
