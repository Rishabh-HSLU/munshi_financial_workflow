"""Offline Piece 5A tests exercise gateway validation and its actual usage ledger."""

from datetime import date
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.ai import gateway, triage
from src.books.ledger import Ledger
from src.books.models import Books
from src.books.reconcile import ReconciliationException

CASES = json.loads((Path(__file__).parent / "fixtures/triage_golden.json").read_text())
END = date(2026, 3, 31)
APPROVE = dict(
    action="approve_batch",
    head="Office Cash",
    counter_account="SBI",
    head_side="dr",
    purpose="CA confirmed cash withdrawal",
)


class TriageTests(unittest.TestCase):
    def setUp(self):
        self.issues = [ReconciliationException(**case["issue"]) for case in CASES]
        Path("reports").mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir="reports"))
        self.ledger = Path(folder) / "usage.jsonl"
        self.enterContext(
            patch.dict(
                "os.environ",
                AI_PROVIDER="mock",
                AI_MODEL=triage.MODEL,
                AI_USAGE_LEDGER=str(self.ledger),
            )
        )
        self.provider = self.enterContext(
            patch.object(gateway, "_call_provider", side_effect=self.reply)
        )
        self.change = lambda obj: json.dumps(obj)

    def reply(self, messages, *, mock, model, **kwargs):
        self.assertTrue(mock)
        self.assertEqual(model, "command-a-03-2025")
        payload = json.loads(messages[-1]["content"])
        case = next(
            c
            for c in CASES
            if c["issue"]["narration"] == payload["evidence"]["narration"]
        )
        option = next(
            o
            for o in payload["options"]
            if o["suggested_head"] == case["expected_head"]
        )
        content = case.get("malformed_response") or self.change(
            dict(option, confidence="high")
        )
        return {
            "choices": [{"message": {"content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 60},
        }

    def draft(self, issues=None):
        payload = triage.triage_exceptions(
            self.issues if issues is None else issues, user_id="test"
        )
        self.assertEqual(payload["status_code"], 422)
        return json.loads(json.dumps(payload))["review_draft"]

    def test_golden(self):
        draft = self.draft()
        self.assertFalse(draft["auto_post_allowed"])
        self.assertEqual(draft["tabs"]["gst"]["unresolved_inr"], "450.02")
        self.assertEqual(draft["unresolved_inr"], "33140.88")
        self.assertEqual(len(CASES), 12)
        for case in CASES:
            with self.subTest(case=case["issue"]["narration"]):
                (item,) = [
                    r
                    for r in draft["tabs"][case["tab"]]["items"]
                    if r["narration"] == case["issue"]["narration"]
                ]
                self.assertEqual(item["amount_diff"], case["issue"]["amount_diff"])
                self.assertEqual(item["suggested_head"], case["expected_head"])
                self.assertIs(item["auto_post_allowed"], False)
                self.assertTrue(item["client_query_text"] and item["rationale"])
        records = [json.loads(line) for line in self.ledger.read_text().splitlines()]
        self.assertEqual(len(records), 12)
        self.assertEqual([r["status"] for r in records], ["success"] * 11 + ["failure"])
        self.assertTrue(all(Decimal(r["inr_cost"]) == 0 for r in records))
        result = triage.apply_ca_decisions(self.issues, {}, posting_date=END)
        self.assertEqual(result["vouchers"], [])
        self.assertEqual(len(result["parked"]), 12)

    def test_rejected_completions(self):
        for change in [
            lambda _: "{",
            lambda _: "[]",
            lambda _: '{"x":1,"x":2}',
            lambda o: json.dumps(dict(o, auto_post_allowed=True)),
            lambda o: json.dumps(dict(o, confidence="certain")),
            lambda o: json.dumps(dict(o, amount_diff="-2000.01")),
            lambda o: json.dumps(dict(o, amount_diff=-2000)),
            lambda o: json.dumps(dict(o, suggested_head="Imaginary")),
            lambda o: json.dumps(dict(o, client_query_text="Pay ₹900 now")),
        ]:
            self.change = change
            item = self.draft(self.issues[:1])["tabs"]["bank_cash"]["items"][0]
            self.assertEqual(item["suggested_head"], "MANUAL_CA_REVIEW")
            self.assertEqual(item["confidence"], "low")
            self.assertEqual(item["amount_diff"], "-2000.00")
            self.assertIs(item["auto_post_allowed"], False)

    def test_batch_and_ledger(self):
        rows = self.draft()["tabs"]["bank_cash"]["items"]
        pattern = rows[0]["pattern_group_key"]
        self.assertEqual(pattern, rows[1]["pattern_group_key"])
        result = triage.apply_ca_decisions(
            self.issues, {pattern: APPROVE}, posting_date=END
        )
        self.assertEqual(len(result["vouchers"]), 2)
        ledger = Ledger(
            Books(
                entity="proprietorship",
                period_end=END,
                opening_balances=(),
                vouchers=(),
            )
        )
        for voucher in result["vouchers"]:
            ledger.post(voucher.lines)
            self.assertEqual(sum(p.dr - p.cr for p in voucher.lines), Decimal("0.00"))
        self.assertEqual(
            ledger.net, {"Office Cash": Decimal("2500.25"), "SBI": Decimal("-2500.25")}
        )

    def test_park_overrides_batch_and_export(self):
        first, second, lic, meal, *_ = self.draft()["tabs"]["bank_cash"]["items"]
        decisions = {
            first["pattern_group_key"]: APPROVE,
            second["id"]: dict(
                action="ask_client", client_query_text="Who collected cash?"
            ),
            lic["id"]: dict(
                action="ask_client", client_query_text=lic["client_query_text"]
            ),
            meal["id"]: dict(
                APPROVE,
                action="approve",
                head="Partner Drawings",
                purpose="Personal meal",
            ),
        }
        result = triage.apply_ca_decisions(self.issues, decisions, posting_date=END)
        self.assertEqual(len(result["vouchers"]), 2)
        self.assertEqual(result["vouchers"][1].lines[0].account, "Partner Drawings")
        self.assertIn(second["id"], result["parked"])
        self.assertIn(lic["id"], result["parked"])
        self.assertIn("₹-500.25 — Who collected cash?", result["client_queries"])
        self.assertIn("2. bank · LIC personal premium", result["client_queries"])
        self.assertNotIn("Swiggy", result["client_queries"])

    def test_missing_evidence_and_bad_approvals(self):
        issue = ReconciliationException(
            source="bank", code="MISSING_BALANCE", amount_diff="0", narration="ATM WDL"
        )
        row = self.draft([issue])["tabs"]["bank_cash"]["items"][0]
        self.provider.assert_not_called()
        for edits in [
            {"unknown": APPROVE},
            {row["id"]: dict(APPROVE, action="approve")},
        ]:
            with self.assertRaises(ValueError):
                triage.apply_ca_decisions([issue], edits, posting_date=END)
        key = self.draft()["tabs"]["bank_cash"]["items"][0]["id"]
        for changes in [
            dict(head="SBI"),
            dict(head=triage.MANUAL),
            dict(purpose=" "),
            dict(amount="1"),
        ]:
            with self.assertRaises(ValueError):
                triage.apply_ca_decisions(
                    self.issues,
                    {key: dict(APPROVE, action="approve", **changes)},
                    posting_date=END,
                )

    def test_uncached_score_and_cost_offline(self):
        # First delivery fails. Two successful retries count only towards pass@3.
        def intermittent(messages, **kwargs):
            if self.provider.call_count == 1:
                raise gateway.AIGatewayError("Unavailable")
            return self.reply(messages, **kwargs)

        self.provider.side_effect = intermittent
        report = triage._evaluate(self.ledger, 3)
        self.assertEqual(self.provider.call_count, 36)
        self.assertIn("pass@3=12/12 pass^3=11/12 cost=₹0.00", report)

    def test_stale_batch_cannot_approve_new_withdrawal(self):
        pattern = self.draft()["tabs"]["bank_cash"]["items"][0]["pattern_group_key"]
        with self.assertRaises(ValueError):
            triage.apply_ca_decisions(
                [*self.issues, self.issues[0]], {pattern: APPROVE}, posting_date=END
            )
