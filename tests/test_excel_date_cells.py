"""Workbook epochs and ISO dates must retain historical financial years."""
from datetime import datetime, time
from io import BytesIO
import unittest
from openpyxl import Workbook
from openpyxl.utils.datetime import CALENDAR_MAC_1904
from fastapi.testclient import TestClient
from src.api.main import app


class ExcelDateCells(unittest.TestCase):
    def test_date_storage_epoch_and_explicit_overrides(self):
        for iso in (False,True):
            for mac in (False,True):
                workbook=Workbook(iso_dates=iso)
                if mac: workbook.epoch=CALENDAR_MAC_1904
                sheet=workbook.active
                sheet.append(['Trial Balance as at',datetime(2024,3,31)])
                sheet.append(['Printed at',time(18,35)])
                sheet.append(['Particulars','Debit','Credit'])
                sheet.append(['Bank','100.25','0']);sheet.append(['Capital','0','100.25'])
                data=BytesIO();workbook.save(data)
                for override in (False,True):
                    with self.subTest(iso=iso,mac=mac,override=override):
                        form={'financial_year_start':'2020-04-01','financial_year_end':'2021-03-31'} if override else {}
                        result=TestClient(app).post('/ingest',files={'file':('dated.xlsx',data.getvalue())},data=form)
                        self.assertEqual(result.status_code,200,result.text)
                        dates=result.json()['header']
                        self.assertEqual(dates['financial_year_start'],'2020-04-01' if override else '2023-04-01')
                        self.assertEqual(dates['financial_year_end'],'2021-03-31' if override else '2024-03-31')
