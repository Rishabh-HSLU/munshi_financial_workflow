"""Offline golden coverage for F6 Indian ledger routing (INR 0)."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from src.ai.balance_sheet import _fast_path_suggestions
from src.schema import approved_mapping_heads


FIXTURE = Path(__file__).parent / "fixtures" / "f6_golden_ledgers.json"


class F6GoldenLedgerFixtureTests(unittest.TestCase):
    def test_golden_ledgers_route_deterministically_with_entity_taxonomy(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        ledgers = fixture["ledgers"]
        self.assertEqual(len(ledgers), 50)
        self.assertEqual(
            {row["entity_type"] for row in ledgers},
            set(fixture["entity_types"]),
        )
        by_case = {row["case_id"]: row for row in ledgers}
        self.assertEqual(len(by_case), len(ledgers))

        grouped = {}
        for row in ledgers:
            grouped.setdefault(row["entity_type"], {})[row["ledger_name"]] = row

        with patch(
            "src.ai.balance_sheet.call_ai",
            side_effect=AssertionError("golden fast-path decisions must cost ₹0"),
        ) as call_ai:
            for entity_type, rows in grouped.items():
                contexts = {row["ledger_name"]: row["context"] for row in rows.values()}
                matched, remaining = _fast_path_suggestions(contexts, entity_type)
                expected_fast = {
                    row["ledger_name"]: row
                    for row in rows.values()
                    if row["expected_route"] == "fast_path"
                }
                expected_review = {
                    row["ledger_name"]: row
                    for row in rows.values()
                    if row["expected_route"] == "review"
                }
                self.assertEqual(set(matched), set(expected_fast), entity_type)
                self.assertEqual(set(remaining), set(expected_review), entity_type)

                allowed = set(approved_mapping_heads(entity_type))
                for name, expected in expected_fast.items():
                    suggestion = matched[name]
                    self.assertEqual(suggestion.head, expected["expected_head"], expected["case_id"])
                    self.assertIn(suggestion.head, allowed, expected["case_id"])
                    self.assertEqual(suggestion.source, "deterministic")
                    self.assertEqual(str(suggestion.confidence), "1")
                for name, expected in expected_review.items():
                    self.assertIsNone(expected["expected_head"], expected["case_id"])
                    self.assertIn(name, remaining, expected["case_id"])

        call_ai.assert_not_called()

        # A credit-side bank overdraft is a normal short-term borrowing, while
        # its debit-side counterpart is routed onward for review.
        self.assertEqual(by_case["partnership_bank_od_credit"]["expected_route"], "fast_path")
        self.assertEqual(by_case["partnership_bank_od_debit"]["expected_route"], "review")
        self.assertEqual(by_case["llp_partner_capital"]["expected_head"], "Contribution")
        self.assertEqual(by_case["partnership_partner_capital"]["expected_head"], "Partners' capital accounts")
        self.assertEqual(by_case["partnership_partner_loan"]["expected_head"], "Loans from partners")


if __name__ == "__main__":
    unittest.main()
