"""Replay audited live Vision discrepancies to ensure exact rejection stays locked."""
from pathlib import Path
import json
import unittest
from unittest.mock import patch
import test_pdf_trial_balance as existing
from src.ingest import pdf_trial_balance as pdf


class ReadingAidTests(unittest.TestCase):
    def test_live_wrong_column_and_shifted_row_replays_remain_rejected(self):
        for case, layout in [('picard_angst_pvt_ltd', 'signed_closing'), ('svt_partnership', 'closing_pair')]:
            payloads = json.loads((Path('tests/fixtures/backtest') / case / 'vision_miss_closure.json').read_text())
            # No visual guide or alternative model may weaken exact rejection.
            with self.subTest(case=case), self.assertRaisesRegex(pdf._VisionDiscrepancy, 'do not reconcile'):
                replies = iter(payloads)
                with patch.object(pdf, 'call_ai', side_effect=lambda messages, replies=replies, **kw: kw['validate_response'](json.dumps(next(replies)))), \
                     patch.object(pdf, '_extract_pages', return_value=['']), patch.object(pdf, '_render_page_images', return_value=[]):
                    existing.PdfTrialBalanceTests().read(scanned_tally_layout=layout)

    def test_audited_multipage_wrong_sides_and_duplicate_document_replay_stays_rejected(self):
        replies = iter(json.loads(Path('tests/fixtures/backtest/apeejay_audited_tb/vision_miss_closure.json').read_text())['2023-03-31'])
        images = [{'type': 'image_url', 'image_url': {'url': str(i)}} for i in range(3)]

        def gateway(messages, **kw):
            kw['validate_response'](json.dumps(next(replies)))

        with patch.dict('os.environ', {'AI_PROVIDER': 'live'}), patch.object(pdf, 'call_ai', side_effect=gateway), \
             patch.object(pdf, '_extract_pages', return_value=['', '', '']), patch.object(pdf, '_render_page_images', return_value=images), \
             patch.object(pdf, '_ocr_table_reference', return_value=''), self.assertRaises(pdf._VisionDiscrepancy):
            existing.PdfTrialBalanceTests().read()
