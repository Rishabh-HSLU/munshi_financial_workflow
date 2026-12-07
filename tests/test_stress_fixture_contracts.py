"""Stress fixture refusals are explicit; accounting bugs never become refusals."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from checks import check_ui_stress as stress
from checks.backtest import CaseResult


class StressFixtureContracts(unittest.TestCase):
    def test_real_dataset_reaches_backtest_validation(self):
        path=stress.ROOT/'tests/fixtures/indian_trial_balance.xlsx'
        with TemporaryDirectory(dir=stress.ROOT/'reports') as folder:
            result=stress.dataset_backtest(path,Path(folder),{}, {})
        self.assertEqual(result['status'],'pass')
        self.assertEqual(result['layer'],'validate')
        self.assertEqual(result['cost_inr'],'0')

    def test_missing_ocr_is_explicit_but_unbalanced_accounting_is_never_whitelisted(self):
        path=stress.ROOT/'tests/fixtures/indian_trial_balance.xlsx'
        contract={'category':'offline_ocr_unavailable','pattern':'AI PDF extraction returned invalid JSON'}
        with TemporaryDirectory(dir=stress.ROOT/'reports') as folder:
            missing=CaseResult('fixture','fail','ingest','fixture_contract_error','No verified mock transcription for scan','0')
            with patch.object(stress,'run_case',return_value=missing):
                result=stress.dataset_backtest(path,Path(folder),{},contract)
            self.assertEqual(result['status'],'expected_rejection')
            self.assertEqual(result['observed_status'],'fail')
            broken=CaseResult('fixture','fail','validate','deterministic_bug','Debits and credits differ','0')
            with patch.object(stress,'run_case',return_value=broken), self.assertRaisesRegex(ValueError,'deterministic_bug'):
                stress.dataset_backtest(path,Path(folder),{},contract)

    def test_ambiguous_entity_uses_explicit_ui_provisional_override(self):
        result=stress.backend(stress.ROOT/'tests/fixtures/multipage_trial_balance.pdf')
        self.assertEqual(result['ingest'],200)
        self.assertEqual(result['compile'],200)
        self.assertTrue(result['tie_out'])
