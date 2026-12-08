"""Formula dependencies, appropriation labels and AS-3 scaled casting evidence."""
from dataclasses import replace
from decimal import Decimal as D
from io import BytesIO
import unittest
import pymupdf as fitz
from openpyxl import load_workbook
from src.engine.balance_sheet import compile_balance_sheet
from src.export.presentation import prepare_statement
from src.export.renderers import render_xlsx, render_pdf
from test_export_api import fixture


class ClosureExports(unittest.TestCase):
    def test_vertical_profit_transfer_links_to_pnl_and_drawings_label_is_positive(self):
        tb, options=fixture('partnership')
        options['partners']={name:replace(term,interest_on_drawings=type(term.interest_on_drawings)(D('2'),D('1')))
                             for name,term in options['partners'].items()}
        statement=compile_balance_sheet(tb,**options)
        vertical=prepare_statement(statement,layout='vertical')
        table=next(t for t in vertical.tables if 'Appropriation' in t.title)
        self.assertTrue(table.rows[0].links,'Transferred profit must depend on P&L')
        book=load_workbook(BytesIO(render_xlsx(vertical)))
        transfer=next(row for row in book[table.title[:31]] if row[0].value=='Profit for the year transferred')
        self.assertIn('Statement of P&L',transfer[2].value)
        horizontal=prepare_statement(statement,layout='horizontal')
        table=next(t for t in horizontal.tables if 'Appropriation' in t.title)
        labels=[r[i] for r in table.rows for i in (0,4)]
        self.assertTrue(any('By ' in label and 'Interest on drawings' in label for label in labels))
        self.assertFalse(any('By ' in label and 'Less: Interest on drawings' in label for label in labels))

    def test_cash_flow_rounding_discrepancy_is_reported_and_totals_bold(self):
        tb, options=fixture('proprietorship')
        statement=compile_balance_sheet(tb,**options)
        flow=replace(statement.cash_flow,profit_before_tax=D('5'),non_cash_adjustments=D('5'),
                     working_capital_changes=D('0'),tax_paid=D('0'),operating=D('10'))
        view=prepare_statement(replace(statement,cash_flow=flow),unit='thousands')
        self.assertTrue(any('Cash Flow' in w.subtotal and 'Operating' in w.subtotal for w in view.rounding_warnings))
        book=load_workbook(BytesIO(render_xlsx(view)))
        sheet=book['Cash Flow Statement']
        totals={'Operating cash flow','Investing cash flow','Financing cash flow','Net change in cash','Closing cash and cash equivalents'}
        for cells in sheet:
            if cells[0].value in totals:
                self.assertTrue(cells[0].font.bold,cells[0].value)
        pdf=fitz.open(stream=render_pdf(view),filetype='pdf')
        spans=[span for page in pdf for block in page.get_text('dict')['blocks'] if 'lines' in block
               for line in block['lines'] for span in line['spans']]
        for label in totals:
            selected=[s for s in spans if s['text']==label]
            self.assertTrue(selected,label)
            self.assertTrue(all('Bold' in s['font'] for s in selected),label)
