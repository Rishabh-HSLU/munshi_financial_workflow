"""Replay the reported live discrepancy through /ingest with no provider traffic."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
from src.api.main import app


class Vision422Replay(unittest.TestCase):
    def test_unbalanced_live_extraction_remains_422_with_exact_diagnostics(self):
        folder = Path(__file__).parent / 'fixtures/backtest/svt_partnership'
        replay = json.loads((folder / 'vision_422_replay.json').read_text())
        def response(messages, **kwargs):
            kwargs['validate_response'](json.dumps(replay['payload']))
        with patch('src.ingest.pdf_trial_balance._extract_pages', return_value=['']), \
             patch('src.ingest.pdf_trial_balance._render_page_images', return_value=[]), \
             patch('src.ingest.pdf_trial_balance.call_ai', side_effect=response) as gateway:
            result = TestClient(app).post('/ingest', data={'source_doc_id': 'replay', 'user_id': 'offline',
                'financial_year_start': '2022-04-01', 'financial_year_end': '2023-03-31'},
                files={'file': ('trial_balance.pdf', (folder / replay['pdf']).read_bytes(), 'application/pdf')})
        self.assertEqual(result.status_code, replay['expected_http_status'], result.text)
        self.assertGreater(gateway.call_count, 0)
        for field in ('observed_debit', 'printed_each'):
            self.assertIn(replay[field], result.text)
        self.assertIn('credit_sum', result.text)
