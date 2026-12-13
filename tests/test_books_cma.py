"""End-to-end credit spread, including a real Calc round trip."""

from decimal import Decimal as D
from io import BytesIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic
import unittest

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from src.api.main import app
from src.books.cma import CMARequest, spread, workbook_bytes
from src.books.cma.excel import FORMS


def sample(n=3):
    years = []
    for i in range(n):
        years.append(
            dict(
                year=2024 + i,
                kind=["Actual", "Estimated", "Projected"][min(i, 2)],
                limits=dict(working_capital=50000000 + i, term=400, non_fund=100),
                turnover=1000,
                cost_of_sales=600,
                operating_expenses=200,
                depreciation=40,
                interest=20,
                tax="39.99",
                dividends=10,
                principal_due=30,
                cash=str(D("100.12") + i * D("70.01")),
                inventory=200,
                receivables=150,
                other_current_assets=50,
                net_fixed_assets=500 + i * 10,
                payables=100,
                other_current_liabilities=50,
                bank_borrowings=150,
                term_debt=300 - i * 10,
                capital=300,
                reserves=str(D("100.12") + i * D("90.01")),
            )
        )
    return dict(msme=True, years=years)


def calculate(data):
    return spread(CMARequest.model_validate(data))


class TestCMA(unittest.TestCase):
    def test_forms_and_ratios(self):
        first, second, third = calculate(sample()).years
        self.assertEqual(first.total_limits, 50000500)
        self.assertEqual(first.pat, D("100.01"))
        self.assertEqual(first.assets, D("1000.12"))
        self.assertEqual(first.bs_drift, 0)
        self.assertEqual(
            (first.inventory_days, first.receivable_days, first.payable_days),
            (D("121.67"), D("54.75"), D("60.83")),
        )
        self.assertEqual(first.nwc_margin, D("125.03"))
        self.assertEqual(first.tandon_ii, D("225.09"))
        self.assertEqual(first.nayak, 200)
        self.assertIsNone(second.nayak)
        self.assertIsNone(calculate(dict(sample(), msme=False)).years[0].nayak)
        self.assertEqual(
            first.ratios.model_dump(),
            dict(
                current_ratio=D("1.67"),
                tol_tnw=D("1.50"),
                debt_equity=D("1.12"),
                dscr=D("3.20"),
                iscr=8,
                ebitda_pct=20,
                net_margin_pct=10,
            ),
        )
        self.assertIsNone(first.funds_flow)
        for year in (second, third):
            flow = year.funds_flow
            self.assertEqual(flow.lt_sources, D("140.01"))
            self.assertEqual(flow.lt_uses, 70)
            self.assertEqual(flow.delta_nwc, D("70.01"))
            self.assertEqual(flow.funds_flow_drift, 0)

    def test_reject_drift_and_invalid_inputs(self):
        for edits, message in [
            ({"cash": "170.14"}, "balance sheet"),
            ({"cash": "170.14", "reserves": "190.14"}, "funds flow"),
            ({"year": 2024}, "consecutive"),
            ({"cash": 170.13}, "decimal string"),
            ({"cash": "170.131"}, "decimal places"),
        ]:
            with self.subTest(edits=edits), self.assertRaisesRegex(ValueError, message):
                data = sample()
                data["years"][1].update(edits)
                calculate(data)

    def test_asgi(self):
        with TestClient(app) as client:
            url = "/api/credit/spread"
            start = monotonic()
            response = client.post(url, json=sample(5))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json(), calculate(sample(5)).model_dump(mode="json")
            )
            excel = client.post(url + "/excel", json=sample(5))
            self.assertLess(monotonic() - start, 60)
            self.assertEqual(excel.status_code, 200)
            self.assertIn("spreadsheetml.sheet", excel.headers["content-type"])
            self.assertEqual(
                load_workbook(BytesIO(excel.content)).sheetnames, list(FORMS)
            )
            bad = sample()
            bad["years"][0]["cash"] = 0
            for route in (url, url + "/excel"):
                self.assertEqual(client.post(route, json=bad).status_code, 422)

    def test_calc(self):
        data = sample(5)
        data["years"][0].update(interest=0, principal_due=0)
        report = calculate(data)
        content = workbook_bytes(report)
        original = load_workbook(BytesIO(content))
        self.assertEqual(
            original.sheetnames,
            [f"Form {i}" for i in ("I", "II", "III", "IV", "V", "VI")],
        )
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "credit.xlsx"
            source.write_bytes(content)
            out = root / "out"
            out.mkdir()
            result = subprocess.run(
                [
                    "libreoffice",
                    "-env:UserInstallation=" + (root / "profile").as_uri(),
                    "--headless",
                    "--convert-to",
                    "xlsx",
                    "--outdir",
                    str(out),
                    str(source),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=True,
            )
            converted = out / source.name
            self.assertTrue(converted.exists(), result.stdout + result.stderr)
            book = load_workbook(converted, data_only=True)
        for page in book:
            for row in page:
                for cell in row:
                    self.assertNotEqual(
                        cell.data_type, "e", (page.title, cell.coordinate, cell.value)
                    )
                    self.assertNotRegex(
                        str(cell.value), r"#REF!|#DIV/0!|#VALUE!|#NAME\?|Err:"
                    )
        for col, year in enumerate(report.years, 2):
            expected = year.model_dump()
            expected.pop("inputs")
            expected.update(expected.pop("ratios"))
            expected.update(expected.pop("funds_flow") or {})
            for sheet, (_, rows) in FORMS.items():
                for row, (key, *_) in enumerate(rows, 3):
                    if key not in expected:
                        continue
                    with self.subTest(sheet=sheet, key=key, year=year.inputs.year):
                        self.assertEqual(original[sheet].cell(row, col).data_type, "f")
                        value = book[sheet].cell(row, col).value
                        target = expected.pop(key)
                        if target is None:
                            self.assertIn(value, (None, ""))
                        else:
                            self.assertEqual(D(str(value)), target)
            self.assertFalse(expected)
