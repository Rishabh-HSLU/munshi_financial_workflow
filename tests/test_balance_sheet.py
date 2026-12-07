"""F7 approved mapping fixtures and reconciliation regressions."""

import csv
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal as D, localcontext
from pathlib import Path
import unittest

from src.ai.balance_sheet import HeadSuggestion
from src.engine.adjustments import apply_adjustments
from src.engine.balance_sheet import (
    LedgerMapping, PartnerTerms, PeriodAmounts, compile_balance_sheet,
)
from src.engine.suspense_validator import validate_trial_balance
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader
from src.schema import approved_heads

FIXTURES = Path(__file__).parent / "fixtures"
HEADER = TrialBalanceHeader("Fixture business", date(2025, 4, 1), date(2026, 3, 31))
TIMESTAMP = datetime(2026, 4, 1, tzinfo=timezone.utc)
ZERO = D("0")


def load_fixture(name):
    lines, mappings = [], {}
    with (FIXTURES / f"f7_{name}.csv").open(newline="") as fixture:
        for row in csv.DictReader(fixture):
            cy = D(row["cy"])
            py = D(row["py"]) if row["py"] else None
            ledger = row["ledger"]
            lines.append(LedgerAccountLine(
                ledger, max(cy, ZERO), max(-cy, ZERO), fixture.name, TIMESTAMP,
                None if py is None else max(py, ZERO), None if py is None else max(-py, ZERO),
            ))
            mappings[ledger] = LedgerMapping(row["head"], row["sub_head"], row["contra"] == "true", True)
    return TrialBalance(HEADER, tuple(lines)), mappings


def child(node, name):
    return next(child for child in node.children if child.name == name)


class CompilerTests(unittest.TestCase):
    def test_f6_profit_suggestions_preserve_subheads(self):
        names = ("Sales", "Other Income", "Purchases", "Salaries")
        amounts = (("0", "100"), ("0", "20"), ("70", "0"), ("50", "0"))
        lines = tuple(LedgerAccountLine(name, D(debit), D(credit), "seam", TIMESTAMP)
                      for name, (debit, credit) in zip(names, amounts, strict=True))
        suggestions = tuple(HeadSuggestion(name, head, D("0.9"), "Evidence", sub_head)
                            for name, head, sub_head in zip(names, ("Revenue", "Revenue", "Expenses", "Expenses"),
                                                             ("Trading", "General", "Trading", "General"), strict=True))
        result = compile_balance_sheet(TrialBalance(HEADER, lines), entity_type="proprietorship",
                                       mappings={}, suggestions=suggestions)
        self.assertTrue(result.is_final_ready)
        self.assertIsNone(result.pending_ca_review)
        for head, trading, general in (("Revenue", D("100"), D("20")), ("Expenses", D("70"), D("50"))):
            node = child(result.profit_and_loss, head)
            self.assertEqual(child(node, "Trading").amounts.cy, trading)
            self.assertEqual(child(node, "General").amounts.cy, general)

    def compile(self, fixture, **kwargs):
        tb, mappings = load_fixture(fixture)
        entity_type = "company_schedule_iii" if fixture == "company" else fixture
        return compile_balance_sheet(tb, entity_type=entity_type, mappings=mappings, **kwargs)

    def test_company_comparatives_contra_and_abnormal_sign(self):
        tb, mappings = load_fixture("company")
        with localcontext() as context:
            context.prec = 3
            result = compile_balance_sheet(tb, entity_type="company_schedule_iii", mappings=mappings)
        assets, equity, liabilities = result.sections
        self.assertEqual(result.net_profit, PeriodAmounts(D("80.005"), D("30")))
        self.assertEqual(result.total_assets, PeriodAmounts(D("195.005"), D("136")))
        self.assertEqual(result.total_equity_and_liabilities, result.total_assets)
        self.assertEqual(result.financial_year, (HEADER.financial_year_start, HEADER.financial_year_end))
        self.assertEqual(result.ruleset_version, "F7.1")
        self.assertTrue(result.is_final_ready)
        self.assertEqual({node.name for section in result.sections for node in section.children},
                         set(approved_heads("company_schedule_iii")))
        self.assertEqual(child(equity, "Reserves and surplus").amounts, result.net_profit)
        self.assertTrue(child(liabilities, "Short-term provisions").is_zero)
        equipment = child(child(assets, "Property, plant and equipment"), "Equipment")
        self.assertEqual(equipment.amounts, PeriodAmounts(D("30"), D("32")))
        contra = child(equipment, "Accumulated depreciation")
        self.assertTrue(contra.is_contra)
        self.assertEqual(contra.amounts, PeriodAmounts(D("-10"), D("-8")))
        self.assertEqual(contra.source.timestamp, TIMESTAMP)
        self.assertEqual(child(assets, "Trade receivables").amounts, PeriodAmounts(D("-2"), D("-1")))
        self.assertEqual([(w.code, w.ledger_name, w.period, w.amount) for w in result.warnings], [
            ("abnormal_sign", "Customer credit", "CY", D("-2")),
            ("abnormal_sign", "Customer credit", "PY", D("-1")),
        ])

    def test_partnership_appropriation_and_drawings(self):
        terms = {
            "Alice": PartnerTerms(D("62.5"), PeriodAmounts(D("3"), D("2")), PeriodAmounts(D("5"), D("1"))),
            "Ben": PartnerTerms(D("37.5"), PeriodAmounts(D("2"), D("1"))),
        }
        result = self.compile("partnership", partners=terms)
        self.assertEqual(result.net_profit, PeriodAmounts(D("30"), D("50")))
        self.assertEqual(result.appropriation.amounts, result.net_profit)
        self.assertEqual(child(result.appropriation, "Alice").amounts, PeriodAmounts(D("20.5"), D("31.75")))
        currents = child(result.sections[1], "Partners' current accounts")
        self.assertEqual(child(currents, "Alice").amounts, PeriodAmounts(D("12.5"), D("30.75")))
        self.assertEqual(result.total_assets, PeriodAmounts(D("122"), D("149")))
        self.assertEqual(result.total_equity_and_liabilities, result.total_assets)

    def test_bad_partner_ratios(self):
        for ratios in (None, {}, {"A": D("99.999")}, {"A": D("100.001"), "B": D("-0.001")},
                       {"A": D("NaN")}, {"A": 100.0}):
            with self.subTest(ratios=ratios), self.assertRaises((TypeError, ValueError)):
                terms = None if ratios is None else {name: PartnerTerms(ratio) for name, ratio in ratios.items()}
                self.compile("partnership", partners=terms)

    def test_proprietorship_loss_and_drawings_from_adjusted_trial_balance(self):
        tb, mappings = load_fixture("proprietorship")
        result = compile_balance_sheet(apply_adjustments(tb, ()), entity_type="proprietorship", mappings=mappings)
        self.assertEqual(result.net_profit, PeriodAmounts(D("-30")))
        self.assertEqual(child(result.sections[1], "Proprietor's capital").amounts, PeriodAmounts(D("64")))
        self.assertEqual(result.total_assets, result.total_equity_and_liabilities)
        self.assertIsNone(result.appropriation)

    def test_draft_quarantine_and_ca_override(self):
        tb, mappings = load_fixture("company")
        bank = mappings.pop("Bank")
        sales = mappings["Sales"]
        mappings["Sales"] = replace(sales, ca_approved=False)
        suggestions = (HeadSuggestion("Sales", None, D("0.79"), "Requires CA classification"),)
        options = dict(entity_type="company_schedule_iii", mappings=mappings, suggestions=suggestions)
        with self.assertRaisesRegex(ValueError, "Bank: Unmapped ledger.*Sales: F6 mapping"):
            compile_balance_sheet(tb, **options)
        result = compile_balance_sheet(tb, **options, mode="draft")
        self.assertFalse(result.is_final_ready)
        self.assertTrue(child(result.sections[0], "Cash and cash equivalents").is_zero)
        self.assertTrue(child(result.profit_and_loss, "Revenue").is_zero)
        self.assertEqual(result.pending_ca_review.amounts, PeriodAmounts(D("67"), D("45")))
        self.assertEqual(result.balance_difference, PeriodAmounts(D("-67"), D("-45")))
        mappings.update(Bank=bank, Sales=sales)
        approved = compile_balance_sheet(tb, **options)
        self.assertTrue(approved.is_final_ready)
        self.assertFalse(compile_balance_sheet(tb, **options, mode="draft").is_final_ready)

    def test_f6_threshold_and_f4_suspense(self):
        tb, mappings = load_fixture("company")
        mappings.pop("Bank")
        suggestion = HeadSuggestion("Bank", "Cash and cash equivalents", D("0.80"), "Bank account")
        options = dict(entity_type="company_schedule_iii", mappings=mappings, suggestions=(suggestion,))
        self.assertTrue(compile_balance_sheet(tb, **options).is_final_ready)
        low = replace(suggestion, confidence=D("0.7999"))
        with self.assertRaisesRegex(ValueError, "requires CA approval"):
            compile_balance_sheet(tb, **{**options, "suggestions": (low,)})
        lines = (replace(tb.lines[0], account_name="Suspense A/c"), *tb.lines[1:])
        mappings["Suspense A/c"] = LedgerMapping("Cash and cash equivalents", ca_approved=True)
        suspense_tb = TrialBalance(tb.header, lines)
        with self.assertRaisesRegex(ValueError, "suspense quarantine"):
            compile_balance_sheet(suspense_tb, **options)
        draft = compile_balance_sheet(suspense_tb, **options, mode="draft")
        self.assertTrue(child(draft.sections[0], "Cash and cash equivalents").is_zero)
        self.assertEqual(draft.balance_difference.cy, D("-167.005"))

        report = validate_trial_balance(tb.lines[1:], draft_mode=True)
        with self.assertRaisesRegex(ValueError, "Suspense plug"):
            compile_balance_sheet(report, **options, header=tb.header)
        draft = compile_balance_sheet(report, **options, header=tb.header, mode="draft")
        self.assertEqual(draft.pending_ca_review.amounts, PeriodAmounts(D("167.005"), D("105")))
        self.assertEqual(draft.balance_difference, PeriodAmounts(D("-167.005"), D("-105")))

    def test_unreconciled_f4_comparative_is_rejected(self):
        tb, mappings = load_fixture("company")
        report = validate_trial_balance(tb)
        rows = (replace(tb.lines[0], previous_year_debit=D("106")), *tb.lines[1:])
        with self.assertRaisesRegex(ValueError, r"reconciliation failed: CY=.*PY=1"):
            compile_balance_sheet(
                replace(report, normalized_lines=rows), entity_type="company_schedule_iii",
                mappings=mappings, header=tb.header,
            )
