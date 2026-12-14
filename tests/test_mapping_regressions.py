"""Regression tests for signed mappings and model response decoding."""

import json
import unittest
from decimal import Decimal

from src.ai.balance_sheet import _fast_path_suggestions, _response_object
from src.engine.balance_sheet import LedgerMapping, PartnerTerms, compile_balance_sheet
from src.engine.trial_balance import LedgerAccountLine, TrialBalance
from tests.test_balance_sheet import HEADER, TIMESTAMP


class MappingRegressionTests(unittest.TestCase):
    def test_current_account_allows_both_signs(self):
        lines = (
            LedgerAccountLine("Opening debit", Decimal(10), Decimal(0), "source", TIMESTAMP),
            LedgerAccountLine("Opening credit", Decimal(0), Decimal(10), "source", TIMESTAMP),
        )
        result = compile_balance_sheet(
            TrialBalance(HEADER, lines), entity_type="llp",
            mappings={name: LedgerMapping("Current Account", name) for name in ("Opening debit", "Opening credit")},
            partners={name: PartnerTerms(Decimal(50)) for name in ("Opening debit", "Opening credit")},
        )
        self.assertFalse(result.warnings)

    def test_credit_captions(self):
        for caption, sub_head in (
            ("Changes in inventories (Increase) / Decrease", "Trading"),
            ("(Increase) / Decrease in stock-in-trade", "Trading"),
            ("Deferred Tax Credit (AS 22 timing differences)", "General"),
        ):
            with self.subTest(caption=caption):
                matched, pending = _fast_path_suggestions({caption: "Cr"}, "llp")
                self.assertFalse(pending)
                self.assertEqual((matched[caption].head, matched[caption].sub_head), ("Expenses", sub_head))

    def test_balance_sheet_captions_are_not_expenses(self):
        for caption in ("Deferred tax assets (net)", "Deferred tax liabilities (net)", "Increase in loans"):
            matched, _ = _fast_path_suggestions({caption: "Cr"}, "llp")
            if caption in matched:
                self.assertNotEqual(matched[caption].head, "Expenses")

    def test_double_encoded_mappings(self):
        expected = {"Sales": {"head": "Revenue", "notes": [1, 2]}}
        for payload in (expected, [{"ledger_name": "Sales", **expected["Sales"]}]):
            with self.subTest(payload=payload):
                raw = json.dumps(json.dumps(payload))
                self.assertEqual(_response_object(raw, allow_mapping_array=True), expected)

    def test_encoding_limit_and_duplicate_checks(self):
        with self.assertRaisesRegex(ValueError, "duplicate field"):
            _response_object(json.dumps('{"head":1,"head":2}'))
        for raw in (json.dumps(json.dumps(json.dumps({}))), json.dumps("invalid"), json.dumps("123")):
            with self.assertRaises(ValueError):
                _response_object(raw, allow_mapping_array=True)
