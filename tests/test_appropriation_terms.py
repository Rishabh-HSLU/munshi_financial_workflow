"""Public partner terms must allocate profit without changing firm equity."""
from decimal import Decimal as D
import unittest

from checks.statutory_cases import make_case
from checks.statutory_gate import response
from checks.overnight_gate import verify_appropriation


class AppropriationTermsTests(unittest.TestCase):
    def test_drawings_interest_and_commission_credit_exact_residual_in_both_periods(self):
        body=make_case('partnership',7349).body
        for line in body['trial_balance']['lines']:
            for side in ('debit','credit'):
                line['previous_year_'+side]=line['current_year_'+side]
        names=list(body['partners'])
        for name,ratio in zip(names,('62.5','37.5'),strict=True):
            body['partners'][name]=dict(ratio_percent=ratio,
                interest_on_capital={'cy':'7.25','py':'3.125'},remuneration={'cy':'11.5','py':'2.25'},
                commission={'cy':'4.75','py':'1.125'},interest_on_drawings={'cy':'5.125','py':'0.75'})
        result=response('/compile',dict(body,entity_type='partnership',mode='final')).json()
        verify_appropriation(result)
        for period in ('cy','py'):
            profit=D(result['net_profit'][period])
            fixed=D('23.5') if period=='cy' else D('6.5')
            interest=D('5.125') if period=='cy' else D('.75')
            for node,ratio in zip(result['appropriation']['children'],(D('.625'),D('.375')),strict=True):
                self.assertEqual(D(node['amounts'][period]),fixed-interest+(profit-fixed*2+interest*2)*ratio)
        self.assertEqual({k:D(v) for k,v in result['total_assets'].items()},
                         {k:D(v) for k,v in result['total_equity_and_liabilities'].items()})

    def test_llp_has_profit_allocation_but_no_partnership_appropriation_table(self):
        case=make_case('llp',7349)
        result=response('/compile',dict(case.body,entity_type='llp',mode='final')).json()
        self.assertIsNone(result['appropriation'])
        self.assertEqual({k:D(v) for k,v in result['total_assets'].items()},
                         {k:D(v) for k,v in result['total_equity_and_liabilities'].items()})
