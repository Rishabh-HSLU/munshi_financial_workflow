"""CORO India FCRA accounts FY 2024–25, pp. 1–4.
https://coroindia.org/wp-content/uploads/2026/07/CORO-FCRA-Accounts-FY-2024-2025.pdf
"""

from datetime import UTC, date, datetime
from decimal import Decimal
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.ai.balance_sheet import suggest_head_mappings
from src.api import main
from src.engine.balance_sheet import compile_balance_sheet
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader


IDENTITY = dict(entity_type="npo", user_id="reviewer", source_doc_id="coro-fcra-2025")


@patch.dict(os.environ, AI_PROVIDER="mock")
class CoroRegression(unittest.TestCase):
    def test_pre_closing_trial_balance(self):
        # Schedule 2 deducts expenses directly from reserves, outside I&E.
        opening = Decimal("28593315.90") - Decimal("254957.00")
        rows = [
            ("Loans & Advances (Schedule 5)", "4358395.83", "0"),
            ("Cash & Cash Equivalents (Schedule 6)", "284063349.55", "0"),
            ("Expenditure on Objects of the Trust (Schedule 9)", "79464299.45", "0"),
            ("Other Expenses (Schedule 10)", "5808389.89", "0"),
            ("Reserves and Surplus - Opening General Fund (Schedule 2)", "0", str(opening)),
            ("Earmarked Funds - Restricted (Schedule 3)", "0", "239214219.80"),
            ("Current Liabilities & Provisions (Schedule 4)", "0", "343986.00"),
            ("Grants / Donations Received (Schedule 7)", "0", "85413753.22"),
            ("Interest and Other Income (Schedule 8)", "0", "20384116.80"),
        ]
        tb = TrialBalance(
            TrialBalanceHeader("CORO India", date(2024, 4, 1), date(2025, 3, 31)),
            tuple(LedgerAccountLine(name, Decimal(dr), Decimal(cr), IDENTITY["source_doc_id"],
                                    datetime(2025, 3, 31, tzinfo=UTC)) for name, dr, cr in rows),
        )
        detection = main.detect(main.DetectRequest(trial_balance=tb))
        self.assertEqual(detection["entity_type"], "npo")
        with patch("src.ai.balance_sheet.call_ai", side_effect=AssertionError("Unexpected AI call")):
            suggestions = suggest_head_mappings(
                {name: f"CY debit {dr}, credit {cr}" for name, dr, cr in rows}, **IDENTITY,
            )
        self.assertEqual(len(suggestions), 9)
        self.assertFalse(any(s.requires_review for s in suggestions))
        result = compile_balance_sheet(tb, entity_type="npo", mappings={}, suggestions=suggestions)
        self.assertIsNone(result.pending_ca_review)
        self.assertTrue(result.is_final_ready)
        self.assertEqual(result.net_profit.cy, Decimal("20525180.68"))
        self.assertEqual(result.total_assets.cy, Decimal("288421745.38"))
        self.assertEqual(result.total_equity_and_liabilities.cy, result.total_assets.cy)
        self.assertEqual(result.balance_difference.cy, Decimal("0.00"))

        def walk(node):
            yield node
            for child in getattr(node, "children", ()):
                yield from walk(child)

        funds = [n.amounts.cy for section in result.sections for n in walk(section) if n.name == "Earmarked funds"]
        self.assertEqual(funds, [Decimal("239214219.80")])
        self.assertNotIn(rows[5][0], [n.name for n in walk(result.profit_and_loss)])

    def test_fund_aliases(self):
        names = ["Corpus Fund", "Opening General Fund", "Reserves & Surplus", "Restricted Funds"]
        with patch("src.ai.balance_sheet.call_ai", side_effect=AssertionError):
            rows = suggest_head_mappings(dict.fromkeys(names, "Cr"), **IDENTITY)
        self.assertEqual([r.head for r in rows], ["Capital fund"] * 3 + ["Earmarked funds"])

    def test_mock_cannot_force_credit_to_asset_or_expense(self):
        response = {
            name: dict(head=head, confidence="1", rationale="Mock")
            for name, head in [("Bank", "Cash and cash equivalents"), ("Project receipts", "Expenses"),
                               ("Grant payable", "Loans and advances")]
        }
        with TemporaryDirectory() as tmp, patch.dict(
            os.environ, AI_MOCK_RESPONSE=json.dumps(response), AI_USAGE_LEDGER=f"{tmp}/usage.jsonl",
        ):
            rows = suggest_head_mappings({
                "Bank": "CY debit 0, credit 1.01", "Project receipts": "Cr 2.00", "Grant payable": "Dr: 0, Cr: 3.00",
            }, **IDENTITY)
        self.assertEqual(len(rows), 3)
        self.assertTrue(all(r.head is None and r.requires_review for r in rows))

    def test_startup_and_setup_notice(self):
        with TemporaryDirectory() as tmp, patch.object(main, "_ENV_FILE", Path(tmp) / ".env"):
            main._ENV_FILE.write_text("AI_BASE_URL=https://example.invalid\nAI_API_KEY='sample'\n"
                                      "AI_MODEL=local\nUSD_TO_INR_RATE=85.00\n")
            with patch.dict(os.environ, {}, clear=True), TestClient(main.app):
                self.assertEqual(os.environ["AI_API_KEY"], "sample")
                self.assertEqual(os.environ["AI_MODEL"], "local")
                self.assertEqual(os.environ["AI_BASE_URL"], "https://example.invalid")
                self.assertEqual(os.environ["USD_TO_INR_RATE"], "85.00")
            with patch.dict(os.environ, {"AI_PROVIDER": "mock"}, clear=True), TestClient(main.app):
                self.assertNotIn("AI_API_KEY", os.environ)
            main._ENV_FILE.unlink()
            with (patch.dict(os.environ, {"AI_USAGE_LEDGER": f"{tmp}/usage.jsonl", "STAGE_A_DECISIONS_DOTENV": "0"}, clear=True),
                  patch("src.ai.balance_sheet.time.sleep"), TestClient(main.app) as client):
                response = client.post("/suggest-mappings", json=dict(IDENTITY, ledger_context={"Unknown": "Cr"}))
                self.assertEqual(response.status_code, 422)
                self.assertIn("needs setup", response.text)
                self.assertNotIn("AI_", response.text)
