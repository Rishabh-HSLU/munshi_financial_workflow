"""CA text preserves source labels; JV types/ids and appropriation preview.

Warm-Stone update: the old IIFE-exposed globals (``attentionItems``,
``journalEntry``, ``statement``/``$('preview')``) no longer exist. The same
invariants are now asserted against the shipped pure helpers (``caWording``,
``exactSumDecimals``), the JV form contract in ``app.js``, and the public
``/compile`` API for partner appropriation.
"""
from pathlib import Path
import unittest

from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from src.api.main import app
from test_balance_sheet import load_fixture
import test_ui_edge_cases as ui

APP_JS = Path("src/api/static/app.js").read_text(encoding="utf-8")


class ClosureUI(unittest.TestCase):
    def test_ledger_names_are_verbatim_even_when_containing_internal_words(self):
        ui.ReviewEdgeCaseTests().run_ui(r'''
  const name='F6 quarantine abnormal_sign';
  const reason=name+': deterministic compiler quarantine abnormal_contra_sign';
  const why=caWording(reason,[name]);
  assert.ok(why.includes(name), why);
  assert.ok(!why.includes('deterministic compiler'), why);
  assert.ok(!why.includes('abnormal_contra_sign'), why);
  ''')

    def test_journal_type_and_ids_are_explicit_and_collision_free(self):
        # JV types are the closed <select> set in the Warm-Stone workspace;
        # ids combine a timestamp with a monotonically increasing sequence,
        # and the constructed lines always balance by exact Decimal strings.
        for jv_type in ("accrual_provision", "depreciation", "deferred_tax"):
            self.assertIn(f'<option value="{jv_type}"', APP_JS)
        self.assertIn("adjustment_id: `year-end-${Date.now()}-${++state.jvSeq}`", APP_JS)
        self.assertIn("adjustment_type: type,", APP_JS)
        ui.ReviewEdgeCaseTests().run_ui(r'''
  const lines=[{debit:'1',credit:'0'},{debit:'0',credit:'1'}];
  assert.equal(exactSumDecimals(lines.map(l=>l.debit)), exactSumDecimals(lines.map(l=>l.credit)));
  assert.equal(exactSumDecimals(lines.map(l=>l.debit)), '1.00');
  ''')

    def test_preview_includes_partner_appropriation(self):
        tb, mappings = load_fixture("partnership")
        payload = TypeAdapter(dict).dump_python(
            dict(trial_balance=tb, entity_type="partnership", mappings=mappings, mode="draft",
                 partners={"Alice": {"ratio_percent": "60"}, "Ben": {"ratio_percent": "40"}}),
            mode="json")
        response = TestClient(app).post("/compile", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        statement = response.json()
        self.assertIsNotNone(statement["appropriation"], statement.keys())
        self.assertIn("appropriation", APP_JS)  # rendered by the workspace right tabs

    def test_suggestion_rationale_scrubs_jargon_in_the_ledger_editor(self):
        ui.ReviewEdgeCaseTests().run_ui(r'''
  const name='F6 quarantine';
  const cleaned=caWording('F6 deterministic compiler quarantine abnormal_contra_sign', [name]);
  assert.ok(!/deterministic compiler|abnormal_contra_sign/.test(cleaned), cleaned);
  assert.ok(!/\bF6\b/.test(cleaned.split(name).join('')), cleaned);
  ''')
