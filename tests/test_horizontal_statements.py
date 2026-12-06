"""Defaults, negative results and scaled inner-column workings."""

from decimal import Decimal
import unittest
from io import BytesIO
from openpyxl import load_workbook

from checks.statutory_cases import make_case
from src.api.main import CompileRequest, _compile
from src.export import export_statement
from src.export.presentation import prepare_statement


class HorizontalTests(unittest.TestCase):
    def test_defaults_and_explicit_vertical(self):
        for entity in ("company_schedule_iii", "llp", "partnership", "proprietorship", "npo"):
            statement = _compile(CompileRequest.model_validate(make_case(entity, 9221).body))
            expected = "vertical" if entity in ("llp", "company_schedule_iii") else "horizontal"
            self.assertEqual(prepare_statement(statement).layout, expected)
            self.assertEqual(prepare_statement(statement, layout="vertical").layout, "vertical")

    def test_loss_and_scaled_workings_preserve_exact_equation(self):
        body = make_case("proprietorship", 127).body
        difference = Decimal("345678.92") - Decimal("20000")
        for line in body["trial_balance"]["lines"]:
            if line["account_name"] == "Sales":
                line["current_year_credit"] = "20000"
            if line["account_name"] == "Bank":
                line["current_year_debit"] = str(Decimal(line["current_year_debit"]) - difference)
        statement = _compile(CompileRequest.model_validate(body))
        self.assertLess(statement.net_profit.cy, 0)
        self.assertEqual(statement.total_assets, statement.total_equity_and_liabilities)
        view = prepare_statement(statement, unit="thousands")
        self.assertEqual(view.layout, "horizontal")
        self.assertTrue(any(row[1] == "23456.79" for row in view.balance_sides[0].rows))
        trading = next(table for table in view.tables if table.title == "Trading Account")
        pnl = next(table for table in view.tables if table.title == "Statement of P&L")
        self.assertTrue(any("By Gross loss" in row[4] and row[6] == "103.46" for row in trading.rows))
        self.assertTrue(any("By Net loss" in row[4] and row[6] == "104.66" for row in pnl.rows))
        for fmt in ("pdf", "xlsx", "csv"):
            self.assertTrue(export_statement(statement, fmt, unit="thousands").content)

    def test_untrusted_ledger_labels_stay_text_in_numeric_input_workbook(self):
        body = make_case("proprietorship", 128).body
        name = next(name for name in body["mappings"] if "branch" in name)
        label = "=SUM(A1:A2)"
        body["mappings"][label] = body["mappings"].pop(name)
        for ledger in body["trial_balance"]["lines"]:
            if ledger["account_name"] == name:
                ledger["account_name"] = label
        statement = _compile(CompileRequest.model_validate(body))
        book = load_workbook(BytesIO(export_statement(statement, "xlsx").content))
        matches = [cell for sheet in book for cells in sheet for cell in cells if cell.value == label]
        self.assertTrue(matches)
        self.assertTrue(all(cell.data_type == "s" for cell in matches))
