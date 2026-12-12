"""Mutation checks for parked sensors and exact statement invariants."""
from copy import deepcopy
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from hypothesis import given, settings, strategies as st
from hypothesis.configuration import set_hypothesis_home_dir

from checks.backtest import Budget, BudgetStop, CaseCalls, HARD_INR_CAP, ledger_spend, run_case, _load_case
from checks.check_ui_stress import datasets, tie_out
from checks.lint_gui_contract import REQUIRED, violations
from types import SimpleNamespace
from checks.overnight_gate import SINGLE_YEAR_NOTE, enabled, verify_appropriation, verify_cash_flow
from src.ai.gateway import call_ai, use_call_policy

ROOT = Path(__file__).resolve().parents[1]
set_hypothesis_home_dir(ROOT / 'reports/hypothesis')


class OvernightSensors(unittest.TestCase):
    def test_f15c_real_markup_cardinality_and_types(self):
        # Retired: the fast GUI sensor no longer enforces F15C data-testid
        # hooks (Warm-Stone UI uses ids). What still bites is the route +
        # workflow-coverage contract, asserted here against a temp root.
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'feature_list.json').write_text(json.dumps([{'id': 15, 'passes': True}]))
            routes = [SimpleNamespace(path=p, methods={m}) for m, p in REQUIRED]
            static = root / 'src/api/static'
            static.mkdir(parents=True)
            workflow = ("fetch('/ingest');fetch('/detect-entity');fetch('/suggest-mappings');"
                        "fetch('/compile');fetch('/export/pdf');")
            (static / 'index.html').write_text(workflow + '<div id="appRoot"></div>')
            self.assertEqual(violations(root, routes), [])
            # Missing a workflow target still fails closed (5 coverage errors).
            (static / 'index.html').write_text('<div id="appRoot"></div>')
            errors = violations(root, routes)
            self.assertEqual(len(errors), 5)
            self.assertTrue(all('workflow coverage rule broken:' in e for e in errors))

    def test_cap_stops_provider_and_ledger_carries_prior_spend(self):
        with TemporaryDirectory() as directory:
            ledger = Path(directory) / 'usage.jsonl'
            ledger.write_text(json.dumps({'inr_cost': '990', 'model_name': 'command-a-vision-07-2025', 'status': 'success'}) + '\n')
            remaining = HARD_INR_CAP - ledger_spend(ledger)
            policy = CaseCalls('live', Budget(remaining))
            with patch.dict('os.environ', {'AI_PROVIDER': 'live', 'AI_MODEL_F3': 'command-a-vision-07-2025',
                                          'USD_TO_INR_RATE': '85', 'AI_USAGE_LEDGER': str(ledger)}), \
                 patch('src.ai.gateway._call_provider') as network, use_call_policy(policy):
                with self.assertRaises(BudgetStop):
                    call_ai([], user_id='sensor', feature='F3')
                network.assert_not_called()
            self.assertEqual(Budget(D('999999')).limit, D('1000'))
            budget = Budget(D('1000'), spent=D('999'))
            budget.reserve(D('1'))
            budget.settle(D('1'))
            with self.assertRaises(BudgetStop):
                budget.reserve(D('.01'))
            policy = CaseCalls('live', Budget(D('1000')))
            policy.before_request('command-a-vision-07-2025', D('.0025'), D('.010'), D('85'))
            policy.after_request(None)
            with self.assertRaises(BudgetStop):
                policy.before_request('command-a-vision-07-2025', D('.0025'), D('.010'), D('85'))
            self.assertGreater(policy.budget.reserved, 0)
            with self.assertRaises(BudgetStop):
                ledger_spend(ledger)  # unpriced failure blocks continuation

    def test_excel_manifest_readers_and_structured_failures(self):
        from hashlib import sha256
        import shutil
        for filename in ('indian_trial_balance.xlsx', 'legacy_trial_balance.xls'):
            with self.subTest(filename=filename), TemporaryDirectory() as directory:
                case = Path(directory) / 'case'
                case.mkdir()
                source = case / filename
                shutil.copy(ROOT / 'tests/fixtures' / filename, source)
                manifest = {'source_file': filename, 'source_sha256': sha256(source.read_bytes()).hexdigest(),
                            'expected_outcome': 'validate', 'inputs': [{'file': filename, 'fy_start': '2025-04-01', 'fy_end': '2026-03-31'}]}
                (case / 'manifest.json').write_text(json.dumps(manifest))
                self.assertEqual(_load_case(case)['inputs'][0]['pdf'], source)
                with patch('checks.backtest.DRAFT_ROOT', Path(directory) / 'drafts'):
                    row = run_case(case, mode='mock', budget=Budget(D(0)))
                self.assertEqual(row.status, 'pass', row.reason)

    def test_dataset_inventory_and_exact_draft_tie_out(self):
        inventory = datasets()
        for suffix in ('.pdf', '.xls', '.xlsx'):
            self.assertTrue(any(p.suffix == suffix for p in inventory))
        self.assertFalse(any('reports' in p.relative_to(ROOT).parts for p in inventory))
        statement = {'total_assets': {'cy': '10', 'py': None}, 'total_equity_and_liabilities': {'cy': '12'},
                     'pending_ca_review': {'amounts': {'cy': '2'}}, 'is_final_ready': False}
        tie_out(statement)
        statement['pending_ca_review']['amounts']['cy'] = '2.000001'
        with self.assertRaises(ValueError):
            tie_out(statement)

    @settings(max_examples=100, derandomize=True, deadline=None)
    @given(profit=st.integers(-10**9, 10**9), ratio=st.integers(0, 100), opening=st.integers(0, 10**9))
    def test_exact_statement_oracles_reject_small_mutations(self, profit, ratio, opening):
        profit = D(profit) / 100
        first = profit * D(ratio) / 100
        statement = {'net_profit': {'cy': str(profit), 'py': None}, 'appropriation': {
            'amounts': {'cy': str(profit), 'py': None}, 'children': [
                {'amounts': {'cy': str(first)}}, {'amounts': {'cy': str(profit-first)}}]}}
        verify_appropriation(statement)
        broken = deepcopy(statement)
        broken['appropriation']['children'][0]['amounts']['cy'] = str(first + D('.000001'))
        with self.assertRaises(ValueError):
            verify_appropriation(broken)
        fields = dict(profit_before_tax=str(profit), non_cash_adjustments='0', working_capital_changes='0',
                      tax_paid='0', operating=str(profit), investing='0', financing='0', net_change=str(profit),
                      opening_cash=str(opening), closing_cash=str(D(opening)+profit), note='')
        verify_cash_flow({'cash_flow': fields}, D(opening)+profit, D(opening), False)
        fields['net_change'] = str(profit + D('.000001'))
        with self.assertRaises(ValueError):
            verify_cash_flow({'cash_flow': fields}, D(opening)+profit, D(opening), False)
        fields.update(net_change=str(profit), opening_cash='0.00', closing_cash=str(profit), note=SINGLE_YEAR_NOTE)
        verify_cash_flow({'cash_flow': fields}, profit, D(0), True)
        fields['note'] = ''
        with self.assertRaises(ValueError):
            verify_cash_flow({'cash_flow': fields}, profit, D(0), True)


class PendingPublicProperties(unittest.TestCase):
    @unittest.skipUnless(enabled('pl-appropriation'), 'Pending appropriation implementation')
    @settings(max_examples=100, derandomize=True, deadline=None)
    @given(seed=st.integers(0, 2**32-1), ratio=st.integers(0,100),
           sales=st.integers(0,10**9), fixed=st.integers(0,10**6))
    def test_appropriation_public_compile(self, seed, ratio, sales, fixed):
        from checks.statutory_cases import make_case
        from checks.statutory_gate import response
        case = make_case('partnership', seed)
        rows = case.body['trial_balance']['lines']
        sale = next(r for r in rows if r['account_name'] == 'Sales')
        delta = D(sales)/100 - D(sale['current_year_credit'])
        sale['current_year_credit'] = str(D(sales)/100)
        bank = next(r for r in rows if r['account_name'] == 'Bank')
        bank['current_year_debit'] = str(D(bank['current_year_debit']) + delta)
        partners = list(case.body['partners'])
        charge = D(fixed)/100
        for name, share in zip(partners, (ratio,100-ratio), strict=True):
            case.body['partners'][name] = {'ratio_percent': str(share), 'interest_on_capital': {'cy': str(charge)},
                                          'remuneration': {'cy': str(charge)}}
        result = response('/compile', dict(case.body, mode='final', entity_type=case.entity)).json()
        verify_appropriation(result)
        profit = case.profit + delta
        self.assertEqual(D(result['net_profit']['cy']), profit)
        allocations = {node['name']: D(node['amounts']['cy']) for node in result['appropriation']['children']}
        for name, share in zip(partners, (ratio,100-ratio), strict=True):
            self.assertEqual(allocations[name], charge*2 + (profit-charge*4)*D(share)/100)

    @unittest.skipUnless(enabled('cash-flow'), 'Pending cash-flow implementation')
    @settings(max_examples=100, derandomize=True, deadline=None)
    @given(capital=st.integers(0, 10**9), profit=st.integers(0, 10**9), comparative=st.booleans())
    def test_cash_flow_public_compile(self, capital, profit, comparative):
        from checks.statutory_gate import response
        capital, profit = D(capital)/100, D(profit)/100
        rows = []
        for name, dr, cr in [('Bank', capital+profit, D(0)), ('Capital', D(0), capital), ('Sales', D(0), profit)]:
            row = dict(account_name=name, current_year_debit=str(dr), current_year_credit=str(cr),
                       source_doc_id='property', timestamp='2026-03-31T00:00:00Z')
            if comparative:
                row.update(previous_year_debit=str(capital if name == 'Bank' else 0),
                           previous_year_credit=str(capital if name == 'Capital' else 0))
            rows.append(row)
        body = dict(trial_balance=dict(header=dict(entity_name='Generated', financial_year_start='2025-04-01',
                                                  financial_year_end='2026-03-31'), lines=rows),
                    entity_type='proprietorship', mode='final', mappings={name: {'head': head} for name, head in
                    [('Bank', 'Cash and cash equivalents'), ('Capital', "Proprietor's capital"), ('Sales', 'Revenue')]})
        result = response('/compile', body).json()
        verify_cash_flow(result, capital+profit, capital if comparative else D('0.00'), not comparative)
        self.assertEqual(D(result['cash_flow']['operating']), profit)
        self.assertEqual(D(result['cash_flow']['investing']), D(0))
        self.assertEqual(D(result['cash_flow']['financing']), D(0) if comparative else capital)


class GateActivationTests(unittest.TestCase):
    def test_f15c_and_audit_acceptance_is_gated_and_rejects_missing_evidence(self):
        from checks.check_ui_legibility import assess
        from checks.lint_gui_contract import F15C_HOOKS
        trace = {'console_errors': [], 'page_errors': [], 'http_errors': []}
        self.assertTrue(assess(trace, {}, False))
        self.assertFalse(assess(trace, {}, False, strict_audit=True))
        trace['f15b_audit'] = {k: True for k in ('nested-review', 'ca-wording', 'tabindex', 'ingest-recovery')}
        self.assertTrue(assess(trace, {}, False, strict_audit=True))
        self.assertFalse(assess(trace, {}, False, strict_f15c=True))
        dom = {'hooks': {h: {'count': 1, 'typed': True} for h in F15C_HOOKS}}
        trace['f15c'] = {k: True for k in ('edit-controls', 'adjustment-cancel', 'adjustment-validation', 'adjustment-save')}
        self.assertTrue(assess(trace, dom, False, strict_f15c=True))
        for k in trace['f15c']:
            bad = deepcopy(trace)
            bad['f15c'][k] = False
            self.assertFalse(assess(bad, dom, False, strict_f15c=True))

    def test_durable_reservation_survives_unknown_usage_and_clears_known_usage(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'reservation.json'
            budget = Budget(D(1000), reservation_path=path)
            budget.reserve(D('12.5'))
            self.assertEqual(D(json.loads(path.read_text())['reserved_inr']), D('12.5'))
            budget.settle(None)
            self.assertTrue(path.exists())
            budget = Budget(D(1000), reservation_path=path)
            budget.reserve(D('12.5'))
            budget.settle(D('1.25'))
            self.assertFalse(path.exists())

    def test_doc_sync_rejects_stale_active_status(self):
        from checks.lint_agent_docs import ui_doc_violations
        self.assertEqual(ui_doc_violations(ROOT), [])
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'docs/references').mkdir(parents=True)
            for file in ('feature_list.json', 'docs/references/UI_BLUEPRINT.md'):
                (root / file).write_text((ROOT / file).read_text())
            blueprint = root / 'docs/references/UI_BLUEPRINT.md'
            blueprint.write_text(blueprint.read_text().replace('F15b is deterministic and active (`passes: true`).',
                                                               'F15b is deterministic and pending (`passes: false`).'))
            self.assertTrue(ui_doc_violations(root))


class StressHarnessTests(unittest.TestCase):
    def test_parked_sweep_never_starts_browser(self):
        from checks import check_ui_stress as stress
        with patch.object(stress, 'enabled', return_value=False), patch.object(stress.ui, 'run') as browser:
            self.assertEqual(stress.main([]), 0)
        browser.assert_not_called()

    def test_every_dataset_gets_backend_and_browser_even_after_failure(self):
        from checks import check_ui_stress as stress
        paths = [ROOT / 'tests/fixtures/indian_trial_balance.xlsx', ROOT / 'tests/fixtures/legacy_trial_balance.xls']
        def browser(path, strict, trace, **kwargs):
            trace.update(status='pass', dom={'text': 'CA review'})
        with TemporaryDirectory() as directory, patch.object(stress, 'OUT', Path(directory)), \
             patch.object(stress, 'datasets', return_value=paths), \
             patch.object(stress, 'backend', side_effect=[ValueError('backend discrepancy'), {'tie_out': True}]) as backend, \
             patch.object(stress, 'dataset_backtest', return_value={'status': 'pass'}) as backtest, \
             patch.object(stress.ui, 'run', side_effect=browser) as chrome:
            self.assertEqual(stress.main(['--strict']), 1)
            self.assertEqual(backend.call_count, 2)
            self.assertEqual(chrome.call_count, 2)
            self.assertEqual(backtest.call_count, 2)
            result = json.loads((Path(directory) / 'results.json').read_text())
            self.assertEqual((result['discovered'], result['tested']), (2, 2))
            self.assertEqual(result['cases'][0]['reason'], 'backend discrepancy')
            self.assertEqual(result['cases'][1]['status'], 'pass')


class LiveRunnerCapTests(unittest.TestCase):
    def test_live_runner_clamps_remaining_session_budget_and_blocks_crash_reservation(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from checks.backtest import CORPUS, CaseResult, run_corpus
        with TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = root / 'session.jsonl'
            ledger.write_text(json.dumps({'inr_cost': '990', 'status': 'success', 'model_name': 'command-a-vision-07-2025'}) + '\n')
            report = root / 'live.json'
            with patch.dict('os.environ', {'AI_USAGE_LEDGER': str(ledger)}), redirect_stdout(StringIO()), \
                 patch('checks.backtest.run_case', return_value=CaseResult('sample', 'pass', 'export', None, 'verified', '0')) as case, \
                 patch('src.ai.gateway._call_provider') as provider:
                self.assertEqual(run_corpus(CORPUS, report, mode='live', max_inr_budget=D('99999'),
                                            case_ids=('isai_ragam_multipage_tb',)), 0)
                self.assertEqual(case.call_args.kwargs['budget'].limit, D('10'))
                self.assertEqual(D(json.loads(report.read_text())['max_inr_budget']), D('10'))
                ledger.with_suffix('.reservation.json').write_text('{"reserved_inr":"5"}')
                with self.assertRaisesRegex(BudgetStop, 'Outstanding F12 reservation'):
                    run_corpus(CORPUS, report, mode='live', max_inr_budget=D('1000'))
                provider.assert_not_called()
