"""Offline LLP classification and compilation, including signed P&L rows."""

import json
import unittest
from decimal import Decimal as D
from unittest.mock import patch

from src.ai.balance_sheet import _fast_path_suggestions, suggest_head_mappings
from src.engine.balance_sheet import PartnerTerms, compile_balance_sheet
from src.engine.trial_balance import LedgerAccountLine, TrialBalance
from src.schema import approved_heads
from tests.test_balance_sheet import HEADER, TIMESTAMP, child


class LLPMappingTests(unittest.TestCase):
    def test_captions(self):
        cases = {
            "Partners’ Contribution": ("Cr", "Contribution"),
            "Partner's Capital A/c": ("Cr", "Contribution"),
            "Partners' Current Accounts": ("Dr", "Current Account"),
            "Partner Current A/c": ("Cr", "Current Account"),
            "Partner 1 - Current A/c": ("Dr", "Current Account"),
            "Partner B - Capital A/c": ("Cr", "Contribution"),
            "Reserves & Surplus": ("Dr", "Reserves and surplus"),
            "Profit & Loss A/c (Schedule 2)": ("Dr", "Reserves and surplus"),
            "Current Liabilities & Provisions": ("Cr", "Current liabilities and provisions"),
            "Secured Loans": ("Cr", "Secured loans"),
            "Unsecured Loan": ("Cr", "Unsecured loans"),
            "Current Liabilities": ("Cr", "Current liabilities"),
            "Provision for Tax": ("Cr", "Provisions"),
            "Fixed Assets": ("Dr", "Property, plant and equipment"),
            "Depreciation": ("Dr", "Expenses"),
            "Investments": ("Dr", "Investments"),
            "Loans & Advances": ("Dr", "Loans and advances"),
            "Inventory": ("Dr", "Inventories"),
            "Trade Receivables": ("Dr", "Trade receivables"),
            "Cash & Bank Balances": ("Dr", "Cash and cash equivalents"),
            "Revenue from Operations": ("Cr", "Revenue"),
            "Partner Remuneration": ("Dr", "Expenses"),
            "Interest on Partners' Capital": ("Dr", "Expenses"),
            "Finance Costs": ("Dr", "Expenses"),
            "Current Tax": ("Dr", "Expenses"),
            "Deferred Tax Asset": ("Dr", "Deferred tax assets (net)"),
            "Deferred Tax Liability": ("Cr", "Deferred tax liabilities (net)"),
        }
        matched, pending = _fast_path_suggestions({k: v[0] for k, v in cases.items()}, "llp")
        self.assertEqual({k: v.head for k, v in matched.items()}, {k: v[1] for k, v in cases.items()})
        self.assertFalse(pending)
        self.assertNotIn("Secured loans", approved_heads("partnership"))

    def test_signed_draft_and_final(self):
        balances = {
            "Partners' Contribution": -100, "Partner Current Account": 5,
            "Accumulated Losses": 10, "Cash & Bank": 120, "Fixed Assets": 20,
            "Accumulated Depreciation": -4, "Inventory Change": -3,
            "Current Tax Credit": -2, "Deferred Tax Credit": -1,
            "Partners' Remuneration": 5, "Sales": -50,
        }
        lines = tuple(LedgerAccountLine(name, D(max(value, 0)), D(max(-value, 0)), "tb", TIMESTAMP)
                      for name, value in balances.items())
        tb = TrialBalance(HEADER, lines)
        contexts = {v.account_name: f"CY Dr {v.current_year_debit} Cr {v.current_year_credit}" for v in lines}
        with patch("src.ai.balance_sheet.call_ai", side_effect=AssertionError("unexpected fallback")):
            suggestions = suggest_head_mappings(contexts, entity_type="llp", user_id="ca", source_doc_id="tb")
        args = dict(entity_type="llp", mappings={}, suggestions=suggestions)
        draft = compile_balance_sheet(tb, mode="draft", **args)
        self.assertFalse(draft.is_final_ready)
        self.assertFalse(draft.final_ready_reasons)
        self.assertFalse(draft.warnings)
        self.assertIsNone(draft.pending_ca_review)
        self.assertEqual(draft.net_profit.cy, D(51))
        self.assertEqual(child(child(draft.profit_and_loss, "Expenses"), "Trading").amounts.cy, -3)
        self.assertEqual(child(draft.sections[1], "Reserves and surplus").amounts.cy, 41)
        self.assertEqual(draft.total_assets.cy, 136)
        self.assertEqual(draft.total_assets, draft.total_equity_and_liabilities)
        with self.assertRaisesRegex(ValueError, "ratios"):
            compile_balance_sheet(tb, mode="final", **args)
        final = compile_balance_sheet(tb, mode="final", partners={"A": PartnerTerms(D(100))}, **args)
        self.assertTrue(final.is_final_ready)
        self.assertFalse(final.warnings)
        self.assertEqual(child(final.sections[1], "Current Account").amounts.cy, 46)
        self.assertEqual(child(final.sections[1], "Reserves and surplus").amounts.cy, -10)

    def test_comparative_sign_changes_and_borrowing_cash_flow(self):
        balances = [
            ("Cash & Bank", 110, 80), ("Secured Loans", -100, -90),
            ("Partner Current Account", -5, 5), ("Reserves & Surplus", 5, -5),
            ("Stock Change", -8, 8), ("Current Tax", -2, 2),
        ]
        tb = TrialBalance(HEADER, tuple(
            LedgerAccountLine(name, D(max(cy, 0)), D(max(-cy, 0)), "tb", TIMESTAMP,
                              D(max(py, 0)), D(max(-py, 0))) for name, cy, py in balances
        ))
        matched, pending = _fast_path_suggestions(
            {name: "Cr" if cy < 0 else "Dr" for name, cy, _ in balances}, "llp",
        )
        self.assertFalse(pending)
        draft = compile_balance_sheet(tb, entity_type="llp", mappings={}, suggestions=matched.values(), mode="draft")
        self.assertFalse(draft.final_ready_reasons)
        self.assertFalse(draft.warnings)
        self.assertEqual(draft.total_assets, draft.total_equity_and_liabilities)
        self.assertEqual(draft.cash_flow.financing, 10)
        self.assertTrue(draft.cash_flow.is_reconciled)

    def test_model_fallback_checks_signs_and_preserves_low_confidence(self):
        contexts = {"Current balance of designated partner": "Dr", "Equipment additions": "Cr",
                    "Possible reserve": "Dr"}

        def respond(messages, *, validate_response, **kwargs):
            self.assertIn("partner current balances", messages[0]["content"])
            self.assertIn("Reserves and surplus", json.loads(messages[1]["content"])["approved_heads"])
            validate_response(json.dumps({
                name: {"head": head, "confidence": confidence, "rationale": "Synthetic mapping evidence"}
                for name, head, confidence in zip(
                    contexts, ("Current Account", "Property, plant and equipment", "Reserves and surplus"),
                    ("0.95", "0.99", "0.79"), strict=True,
                )
            }))

        with patch("src.ai.balance_sheet.call_ai", side_effect=respond):
            current, invalid, uncertain = suggest_head_mappings(
                contexts, entity_type="llp", user_id="ca", source_doc_id="tb",
            )
        self.assertFalse(current.requires_review)
        self.assertIsNone(invalid.head)
        self.assertTrue(uncertain.requires_review)

    def test_ambiguous_or_wrong_side_still_requires_review(self):
        contexts = {"Current Account": "Dr", "Partner": "Cr", "Fixed Assets": "Cr",
                    "Finance Costs": "Cr", "Input Tax Credit": "Cr", "Deferred Tax Asset": "Cr",
                    "Secured Loans": "Dr", "Accumulated Depreciation": "Dr"}
        self.assertEqual(_fast_path_suggestions(contexts, "llp"), ({}, contexts))
