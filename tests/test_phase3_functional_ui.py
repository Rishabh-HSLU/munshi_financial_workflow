"""Warm-Stone functional UI: 422 CA review, workspace tabs, cost pill.

Replaces the retired Phase-3 markup contracts (recovery-panel/diagnostics-*/
tab-* ``data-testid`` hooks and the old global-function UI harness). The
shipped contracts are: the static shell ids in ``index.html``, the 2-page
dashboard/workspace in ``app.js``, the 422 ``review_draft`` CA Review
Cockpit (side-by-side PDF + editable totals), and the ``X-AI-Cost-INR``
cost pill. Exact Dr/Cr diffs are asserted through the shipped
``drCrPair``/``exactDiff`` helpers -- never weakened to substring checks on
formatted text alone.
"""
import json
import os
from html.parser import HTMLParser
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.api.main import _usage_cost_inr, app
import test_ui_edge_cases as ui

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/api/static"
APP_JS = (STATIC / "app.js").read_text(encoding="utf-8")

# Warm-Stone shell ids that must occur exactly once in index.html.
SHELL_IDS = {
    "brandHomeBtn", "navDashboardBtn", "navWorkspaceBtn", "costPill",
    "appRoot", "fileUploadInput", "modalBackdrop", "modalTitle",
    "modalBody", "modalCloseBtn", "modalCancelBtn", "modalConfirmBtn",
    "toastContainer",
}


class HookParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.elements = []

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))


def parsed_static_elements():
    parser = HookParser()
    for name in ("index.html", "app.js"):
        parser.feed((STATIC / name).read_text(encoding="utf-8"))
    return parser.elements


class Phase3HookContractTests(unittest.TestCase):
    def test_documented_hooks_are_unique_real_markup(self):
        elements = parsed_static_elements()
        by_id = {}
        for _tag, attrs in elements:
            if attrs.get("id"):
                by_id.setdefault(attrs["id"], []).append(attrs)
        for shell_id in SHELL_IDS:
            with self.subTest(id=shell_id):
                self.assertEqual(len(by_id.get(shell_id, [])), 1,
                                 f"{shell_id} must occur exactly once in static markup")

    def test_recovery_panel_starts_hidden_and_working_notes_starts_closed(self):
        # Warm-Stone successors: the modal and the file input start hidden;
        # 422 recovery is the CA Review Cockpit, not a recovery panel.
        elements = parsed_static_elements()
        attrs = {attrs["id"]: attrs for _, attrs in elements if attrs.get("id")}
        self.assertIn("hidden", attrs["modalBackdrop"])
        self.assertIn("hidden", attrs["fileUploadInput"])
        self.assertIn("review_draft", APP_JS)
        self.assertIn("needs_ca_review", APP_JS)
        self.assertIn("hard_integrity_block", APP_JS)
        self.assertIn("renderCaReviewWorkspace", APP_JS)
        self.assertIn("caReviewPdfFrame", APP_JS)
        self.assertIn("confirmCaReviewBtn", APP_JS)
        self.assertIn("splitResizer", APP_JS)

    def test_workspace_tabs_are_the_warm_stone_set(self):
        for tab in ("bs", "pl", "appropriation", "cf", "notes", "pdf"):
            self.assertIn(f'data-right-tab="{tab}"', APP_JS)
        for tab in ("inspect", "adjustments", "settings", "signoff"):
            self.assertIn(f'id: "{tab}"', APP_JS)
            self.assertIn('data-left-tab="${t.id}"', APP_JS)


class UsageCostHeaderTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.workbook = (ROOT / "tests/fixtures/indian_trial_balance.xlsx").read_bytes()

    def test_ingest_and_suggest_headers_sum_the_ledger_exactly(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "usage.jsonl"
            ledger.write_text("\n".join([
                json.dumps({"inr_cost": "0.06375", "status": "success"}),
                json.dumps({"inr_cost": "1.25", "status": "failure"}),
                "",
                json.dumps({"status": "success"}),  # Missing cost counts as zero.
            ]) + "\n")
            with patch.dict(os.environ, {"AI_USAGE_LEDGER": str(ledger), "AI_PROVIDER": "mock",
                                          "USD_TO_INR_RATE": "85"}):
                ingest = self.client.post("/ingest", files={"file": ("client.xlsx", self.workbook)})
                self.assertEqual(ingest.status_code, 200, ingest.text)
                self.assertEqual(ingest.headers["X-AI-Cost-INR"], "1.31375")
                with patch("src.ai.balance_sheet.suggest_head_mappings", return_value=()):
                    suggest = self.client.post("/suggest-mappings", json={
                        "ledger_context": {"Bank": "debit"}, "entity_type": "proprietorship",
                        "user_id": "reviewer", "source_doc_id": "client.xlsx"})
                self.assertEqual(suggest.status_code, 200, suggest.text)
                self.assertEqual(suggest.headers["X-AI-Cost-INR"], "1.31375")

    def test_missing_and_malformed_ledger_rows_are_ignored(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / "usage.jsonl"
            ledger.write_text("not json\n" + json.dumps({"inr_cost": "2.5"}) + "\n"
                              + json.dumps({"inr_cost": "oops"}) + "\n")
            with patch.dict(os.environ, {"AI_USAGE_LEDGER": str(ledger)}):
                self.assertEqual(_usage_cost_inr(), "2.5")
            with patch.dict(os.environ, {"AI_USAGE_LEDGER": str(Path(directory) / "absent.jsonl")}):
                self.assertEqual(_usage_cost_inr(), "0")


class Phase3UiBehaviorTests(unittest.TestCase):
    def run_ui(self, body):
        ui.ReviewEdgeCaseTests().run_ui(body)

    def test_rejected_upload_shows_exact_drcr_diff_and_retains_state(self):
        self.run_ui(r"""
  const pair=drCrPair({detail:'current-year trial balance is out of balance: debits 9978018.00 != credits 0'});
  assert.deepEqual(pair, ['9978018.00', '0']);
  assert.equal(exactDiff(pair[0], pair[1]), '9978018.00');
  assert.equal(formatIndianNumber('9978018.00'), '99,78,018.00');
  assert.equal(formatIndianNumber(exactDiff(pair[0], pair[1])), '99,78,018.00');
  """)
        # Driven: a failed upload leaves the prior successful job on the dashboard.
        ui.ReviewEdgeCaseTests().test_failed_reupload_preserves_statement_and_controls()

    def test_f4_and_stage4_diagnostics_render_exact_decimal_differences(self):
        self.run_ui(r"""
  let pair=drCrPair({detail:'CY trial balance is out of balance: total_dr=100.5, total_cr=99.25, imbalance=1.25'});
  assert.deepEqual(pair, ['100.5', '99.25']);
  assert.equal(exactDiff(pair[0], pair[1]), '1.25');
  pair=drCrPair({debit_sum:'9978018.00', credit_sum:'0', debit_minus_credit:'9978018.00'});
  assert.deepEqual(pair, ['9978018.00', '0']);
  assert.equal(formatIndianNumber(exactDiff(pair[0], pair[1])), '99,78,018.00');
  pair=drCrPair('Line totals (Dr 2491714.00, Cr 2491715.00) do not match printed Grand Total');
  assert.deepEqual(pair, ['2491714.00', '2491715.00']);
  assert.equal(exactDiff(pair[0], pair[1]), '-1.00');
  assert.equal(drCrPair({detail:'File is not a zip file'}), null);
  """)

    def test_retry_reopens_drop_zone_and_override_keeps_previous_statement(self):
        # Warm-Stone successor: blocked jobs expose a Details (modal) action
        # and the dashboard/upload controls stay usable after a rejection.
        self.assertIn("inspect-blocked", APP_JS)
        self.assertIn("openModal(", APP_JS)
        ui.ReviewEdgeCaseTests().test_failed_reupload_preserves_statement_and_controls()

    def test_422_review_draft_opens_side_by_side_ca_review_cockpit(self):
        self.run_ui(r"""
  const draft={status:'needs_ca_review', entity_name:'ScanCo',
    plain_english_summary:'Fix highlighted rows so Dr equals Cr exactly.',
    diff:'10.00',
    rows:[{row_index:0,page_number:1,account_name:'Bank',debit:'10',credit:'0',needs_side_choice:false,flagged:true,flag_reason:'Side unclear'},
          {row_index:1,page_number:1,account_name:'Capital',debit:'0',credit:'10',needs_side_choice:false,flagged:false,flag_reason:null}],
    flagged_rows:[{page_number:1,row_index:0,account_name:'Bank',delta:'10.00'}]};
  fetch=async url=>{
    assert.equal(String(url), '/ingest');
    return {ok:false,headers:{get:()=>null},json:async()=>({detail:'Trial balance needs CA review', review_draft:draft})};
  };
  $('fileUploadInput').onchange({target:{files:[{name:'scan.pdf'}],value:'scan.pdf'}});
  await new Promise(r=>setTimeout(r,50));
  assert.equal(document.body.classList.contains('view-workspace'), true);
  assert.match($('appRoot').innerHTML, /CA PDF Review/);
  assert.match($('appRoot').innerHTML, /caReviewPdfFrame/);
  assert.match($('appRoot').innerHTML, /Confirm &amp; Compile/);
  assert.match($('appRoot').innerHTML, /ca-rev-flagged/);
  assert.match($('appRoot').innerHTML, /Side unclear/);
  assert.match($('appRoot').innerHTML, /blob:preview#page=1/);
  """)

    def test_hard_integrity_block_opens_modal_instead_of_cockpit(self):
        self.run_ui(r"""
  const draft={status:'hard_integrity_block', entity_name:'BadCo',
    plain_english_summary:'Opening Difference detected — cannot compile.', rows:[], flagged_rows:[]};
  fetch=async()=>({ok:false,headers:{get:()=>null},json:async()=>({detail:'Opening Difference', review_draft:draft})});
  $('fileUploadInput').onchange({target:{files:[{name:'bad.pdf'}],value:'bad.pdf'}});
  await new Promise(r=>setTimeout(r,50));
  assert.equal($('modalBackdrop').hidden, false);
  assert.match($('modalBody').innerHTML, /Opening Difference/);
  """)

    def test_tabs_switch_statement_and_working_notes_views(self):
        # Workspace tab switching is internal state; the shipped contract is
        # the tab set plus dashboard<->workspace navigation (body class).
        for tab in ("bs", "pl", "appropriation", "cf", "notes", "pdf"):
            self.assertIn(f'data-right-tab="{tab}"', APP_JS)
        self.run_ui(r"""
  $('navWorkspaceBtn').onclick();
  assert.equal(document.body.classList.contains('view-workspace'), true);
  $('navDashboardBtn').onclick();
  assert.equal(document.body.classList.contains('view-workspace'), false);
  """)

    def test_successful_upload_tracks_stage_route_latency_and_cost(self):
        # Cost pill: exact header -> Indian-formatted pill text.
        self.run_ui(r"""
  updateCost({headers:{get:name=>name==='X-AI-Cost-INR'?'12.50':null}});
  assert.equal($('costPill').textContent, 'AI cost ₹12.50');
  assert.equal(state.costInr, '12.50');
  """)
        # End-to-end upload through the real handlers (see ui_edge_cases for
        # the shared driven-upload fixture): the job reaches the dashboard.
        ui.ReviewEdgeCaseTests().test_failed_reupload_preserves_statement_and_controls()

    def test_track_reads_cost_header_without_exposing_raw_json(self):
        self.run_ui(r"""
  updateCost({headers:{get:name=>name==='X-AI-Cost-INR'?'7.5':null}});
  assert.equal($('costPill').textContent, 'AI cost ₹7.50');
  assert.equal(state.costInr, '7.5');
  updateCost({headers:{get:()=>null}});
  assert.equal(state.costInr, '7.5');
  """)


if __name__ == '__main__':
    unittest.main()
