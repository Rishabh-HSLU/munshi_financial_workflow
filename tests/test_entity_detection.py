"""Legal-form evidence and LLP accounting through the public compile contract."""

from copy import deepcopy
from decimal import Decimal
import unittest
from types import SimpleNamespace

from src.engine.entity import detect_entity

from checks.statutory_cases import CAPITAL, CURRENT, make_case
from src.api.main import CompileRequest, _compile


class EntityDetectionTests(unittest.TestCase):
    def test_standalone_capital_and_drawings_and_precedence(self):
        def detect(name, labels):
            return detect_entity(SimpleNamespace(entity_name=name),
                                 [SimpleNamespace(account_name=label) for label in labels])
        for capital in ("Capital", "Capital A/c", "Capital Account", "Capital (1 April 2025)"):
            decision = detect("Mehra Stationers", [capital, "Drawings A/c"])
            self.assertEqual((decision.entity_type, decision.confidence, decision.reason),
                             ("proprietorship", Decimal("0.85"), "Standalone capital and drawings ledgers"))
        for name, extra, expected in (
            ("Opaque", ["Alice Capital Account", "Bob Capital Account"], "partnership"),
            ("Opaque Ltd", [], "company_schedule_iii"),
            ("Opaque LLP", [], "llp"),
            ("Opaque Foundation", [], "npo"),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(detect(name, ["Capital", "Drawings", *extra]).entity_type, expected)

    def test_opaque_and_renamed_entities_use_ledgers_before_mappings(self):
        for entity in ("company_schedule_iii", "llp", "partnership", "proprietorship", "npo"):
            body = make_case(entity, 113).body
            for name in ("Opaque 0042", "Opaque 0187"):
                body["trial_balance"]["header"]["entity_name"] = name
                request = CompileRequest.model_validate(dict(body, mappings={}, mode="draft"))
                result = _compile(request)
                self.assertEqual(result.entity_type, entity)
                self.assertTrue(result.entity_detection.reason)
                self.assertIsInstance(result.entity_detection.confidence, Decimal)

    def test_npo_deficit_reduces_only_the_capital_fund(self):
        from src.export.presentation import prepare_statement

        body = make_case("npo", 127).body
        for line in body["trial_balance"]["lines"]:
            if line["account_name"] == "Sales":
                line["current_year_credit"] = "0"
            if line["account_name"] == "Bank":
                line["current_year_debit"] = str(Decimal(line["current_year_debit"]) - Decimal("345678.92"))
        statement = _compile(CompileRequest.model_validate(body))
        self.assertEqual(statement.total_assets, statement.total_equity_and_liabilities)
        view = prepare_statement(statement, layout="vertical")
        amounts = {r[0].strip(): Decimal(r[2]) for r in view.balance_sides[0].rows}
        self.assertEqual(amounts["Capital Fund Closing"], CAPITAL + statement.net_profit.cy)
        self.assertEqual(amounts["Less: Deficit"], -statement.net_profit.cy)
        self.assertEqual(amounts["Earmarked funds"], Decimal("3200.45"))

    def test_llp_funds_and_partner_movements_reconcile(self):
        request = CompileRequest.model_validate(make_case("llp", 217).body)
        result = _compile(request)
        funds = result.sections[1]
        self.assertEqual(funds.name, "Partners' Funds")
        self.assertEqual(funds.children[0].amounts.cy, CAPITAL)
        self.assertEqual(funds.children[1].amounts.cy, CURRENT + result.net_profit.cy)
        self.assertEqual(result.total_assets, result.total_equity_and_liabilities)
        self.assertEqual(funds.amounts.py, CAPITAL + CURRENT - 600)
        body = make_case("llp", 217).body
        for terms in body["partners"].values():
            terms["remuneration"] = {"cy": "0", "py": "0"}
            terms["interest_on_capital"] = {"cy": "0", "py": "0"}
        self.assertEqual(_compile(CompileRequest.model_validate(body)).total_assets, result.total_assets)

    def test_explicit_override_precedes_conflicting_legal_suffix(self):
        body = deepcopy(make_case("proprietorship", 114).body)
        body["trial_balance"]["header"]["entity_name"] = "Opaque LLP"
        body["entity_type"] = "proprietorship"
        self.assertEqual(_compile(CompileRequest.model_validate(body)).entity_type, "proprietorship")

    def test_multiple_unlabelled_owner_capitals_identify_a_firm(self):
        for labels in (("Owner North Capital Account", "Owner South Capital Account"),
                       ("Owner South Capital Account", "Owner North Capital Account")):
            decision = detect_entity(SimpleNamespace(entity_name="Opaque"),
                                     [SimpleNamespace(account_name=name) for name in labels])
            self.assertEqual(decision.entity_type, "partnership")

    def test_ambiguous_tb_requires_ca_override(self):
        header = SimpleNamespace(entity_name="Opaque")
        lines = [SimpleNamespace(account_name="Bank"), SimpleNamespace(account_name="Payable")]
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            detect_entity(header, lines)
        self.assertEqual(detect_entity(header, lines, "proprietorship").entity_type, "proprietorship")
