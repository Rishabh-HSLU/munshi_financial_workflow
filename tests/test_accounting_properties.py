"""Fuzz exact Trial Balance compilation, including signed balances and comparatives."""
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
import unittest

from hypothesis import given, settings, strategies as st
from hypothesis.configuration import set_hypothesis_home_dir

from src.engine.balance_sheet import LedgerMapping, compile_balance_sheet
from src.engine.trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader


set_hypothesis_home_dir(Path(__file__).resolve().parents[1] / "reports/hypothesis")


class AccountingProperties(unittest.TestCase):
    @settings(max_examples=200, deadline=None, derandomize=True)
    @given(
        entity=st.sampled_from(['company_schedule_iii', 'proprietorship', 'npo']),
        amounts=st.lists(st.tuples(st.integers(-10**12, 10**12),
                                  st.integers(-10**12, 10**12)), min_size=1, max_size=20),
        scale=st.integers(0, 6),
        comparative=st.booleans(),
    )
    def test_balanced_ledgers_compile_to_exact_balanced_statements(self, entity, amounts, scale, comparative):
        heads = ['Cash and cash equivalents', 'Trade payables', 'Revenue', 'Expenses']
        capital = {'company_schedule_iii': 'Share capital', 'proprietorship': "Proprietor's capital",
                   'npo': 'Capital fund'}[entity]
        rows, mappings = [], {}
        cy_total = py_total = Decimal(0)
        timestamp = datetime(2026, 4, 1, tzinfo=timezone.utc)
        for i, (cy_units, py_units) in enumerate(amounts):
            cy, py = Decimal(cy_units).scaleb(-scale), Decimal(py_units).scaleb(-scale)
            cy_total += cy
            py_total += py
            rows.append((f'Ledger {i}', heads[i % len(heads)], cy, py))
        rows.append(('Balancing capital', capital, -cy_total, -py_total))
        lines = []
        for name, head, cy, py in rows:
            lines.append(LedgerAccountLine(name, max(cy, Decimal(0)), max(-cy, Decimal(0)),
                'property-ledger', timestamp,
                max(py, Decimal(0)) if comparative else None,
                max(-py, Decimal(0)) if comparative else None))
            mappings[name] = LedgerMapping(head, 'General', ca_approved=True)
        tb = TrialBalance(TrialBalanceHeader('Property business', date(2025, 4, 1), date(2026, 3, 31)), tuple(lines))
        result = compile_balance_sheet(tb, entity_type=entity, mappings=mappings)
        self.assertTrue(result.is_final_ready)
        self.assertIsNone(result.pending_ca_review)
        for period in ('cy', 'py') if comparative else ('cy',):
            self.assertEqual(sum(getattr(line, 'current_year_debit' if period == 'cy' else 'previous_year_debit') for line in lines),
                             sum(getattr(line, 'current_year_credit' if period == 'cy' else 'previous_year_credit') for line in lines))
            assets, equity, liabilities = [getattr(node.amounts, period) for node in result.sections]
            self.assertIsInstance(assets, Decimal)
            self.assertIsInstance(equity, Decimal)
            self.assertIsInstance(liabilities, Decimal)
            self.assertEqual(assets, equity + liabilities)
            self.assertEqual(getattr(result.balance_difference, period), Decimal(0))
        # Check exact leaf values too: a compiler returning all zeroes must fail.
        expected_cash = sum((cy for _, head, cy, _ in rows if head == heads[0]), Decimal(0))
        cash = next(node for node in result.sections[0].children if node.name == heads[0])
        self.assertEqual(cash.amounts.cy, expected_cash)
        def assert_decimals(node):
            self.assertIsInstance(node.amounts.cy, Decimal)
            if comparative:
                self.assertIsInstance(node.amounts.py, Decimal)
            for child in getattr(node, 'children', ()):
                assert_decimals(child)
        for section in (*result.sections, result.profit_and_loss):
            assert_decimals(section)
