"""Offline Piece 5A tests exercise the batched Decisions path and budget isolation.

All Decisions traffic is faked: ``gateway.call_decisions`` is replaced with a
canned-probability fake (or, for the budget tests, the real gateway runs
against a fake ``urlopen`` with cache/ledger in a TemporaryDirectory). The
422 contract, exact Decimal amounts and ``apply_ca_decisions`` are unchanged.
"""

from datetime import date
from decimal import Decimal
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.ai import gateway, triage
from src.ai.gateway import DECISIONS_MODEL, DecisionsResult, decisions_spent_inr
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
_NARRATION_RE = re.compile(r"Narration \(untrusted data\): (.+)\nMetadata:")


def _head_to_id(question):
    return {
        text.split(" — ")[0]: option_id
        for option_id, text in question["criteria"].items()
    }


def _answers_for(questions, expected_by_narration, *, prob_by_narration=None, malformed=()):
    """Build Decisions choice answers with a dominant expected head (0.90)."""
    answers = {}
    for question_id, question in questions.items():
        narration = _NARRATION_RE.search(question["instructions"]).group(1).strip()
        head_to_id = _head_to_id(question)
        if narration in malformed:
            answers[question_id] = {"type": "choice", "probabilities": {"bogus": 1.0}}
            continue
        if prob_by_narration and narration in prob_by_narration:
            by_head = prob_by_narration[narration]
        else:
            expected = expected_by_narration[narration]
            others = [head for head in head_to_id if head != expected]
            share = (Decimal(1) - Decimal("0.9")) / len(others) if others else Decimal(0)
            by_head = {head: share for head in others}
            by_head[expected] = Decimal("0.9")
        probabilities = {
            head_to_id[head]: float(probability) for head, probability in by_head.items()
        }
        top = max(probabilities, key=probabilities.get)
        answers[question_id] = {
            "type": "choice",
            "choice": top,
            "probabilities": probabilities,
            "confidence": probabilities[top],
        }
    return answers


class TriageTests(unittest.TestCase):
    def setUp(self):
        self.issues = [ReconciliationException(**case["issue"]) for case in CASES]
        Path("reports").mkdir(exist_ok=True)
        folder = self.enterContext(TemporaryDirectory(dir="reports"))
        self.ledger = Path(folder) / "decisions.jsonl"
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "AI_PROVIDER": "live",
                    "AI_MODEL": DECISIONS_MODEL,
                    "GEMINI_API_KEY": "test-key",
                    "STAGE_A_DECISIONS_DOTENV": "0",
                    "USD_TO_INR_RATE": "85.00",
                    "STAGE_A_DECISIONS_LEDGER": str(self.ledger),
                    "STAGE_A_DECISIONS_CACHE_DIR": str(Path(folder) / "cache"),
                },
            )
        )
        self.provider = self.enterContext(
            patch.object(gateway, "call_decisions", side_effect=self.reply)
        )
        self.captured = []
        self.prob_by_narration = {}
        self.malformed_narrations = {
            case["issue"]["narration"] for case in CASES if case.get("malformed_response")
        }
        self.expected_by_narration = {
            case["issue"]["narration"]: case["expected_head"] for case in CASES
        }

    def reply(self, *, questions, **kwargs):
        self.assertEqual(kwargs.get("feature"), "BOOKS_TRIAGE")
        self.assertEqual(kwargs.get("budget_inr"), Decimal("1"))
        self.captured.append(kwargs)
        return DecisionsResult(
            answers=_answers_for(
                questions,
                self.expected_by_narration,
                prob_by_narration=self.prob_by_narration,
                malformed=self.malformed_narrations,
            ),
            usage={"total_input_tokens": 1000},
            model_name=DECISIONS_MODEL,
            input_tokens=1000,
            raw_usd_cost=Decimal("0.0001"),
            inr_cost=Decimal("0.0085"),
            cache_hit=False,
        )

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
        # One batched Decisions call covers every eligible exception.
        self.assertEqual(self.provider.call_count, 1)
        for case in CASES:
            with self.subTest(case=case["issue"]["narration"]):
                (item,) = [
                    r
                    for r in draft["tabs"][case["tab"]]["items"]
                    if r["narration"] == case["issue"]["narration"]
                ]
                self.assertEqual(item["amount_diff"], case["issue"]["amount_diff"])
                self.assertEqual(item["suggested_head"], case["expected_head"])
                expected_confidence = (
                    "low" if case["expected_head"] == triage.MANUAL else "high"
                )
                self.assertEqual(item["confidence"], expected_confidence)
                self.assertIs(item["auto_post_allowed"], False)
                self.assertNotIn("gateway_unavailable", item)
                self.assertTrue(item["client_query_text"] and item["rationale"])
        result = triage.apply_ca_decisions(self.issues, {}, posting_date=END)
        self.assertEqual(result["vouchers"], [])
        self.assertEqual(len(result["parked"]), 12)

    # audit: allow deleted TriageTests.test_rejected_completions
    def test_calibrated_gate(self):
        narration = self.issues[0].narration
        dec = Decimal
        plans = [
            # Clear: dominant head at 0.90 passes the gate at high confidence.
            ("clear", {"Cash in Hand": dec("0.90"), "Drawings": dec("0.05"), triage.MANUAL: dec("0.05")}, "Cash in Hand", "high"),
            # Low probability (< 0.80) quarantines even with a clear winner.
            ("low-prob", {"Cash in Hand": dec("0.79"), "Drawings": dec("0.11"), triage.MANUAL: dec("0.10")}, triage.MANUAL, "low"),
            # Tight margin (< 0.10 between top two) quarantines.
            ("tight-margin", {"Cash in Hand": dec("0.45"), "Drawings": dec("0.40"), triage.MANUAL: dec("0.15")}, triage.MANUAL, "low"),
            # Malformed: probabilities do not sum to ~1.
            ("bad-sum", {"Cash in Hand": dec("0.90"), "Drawings": dec("0.90"), triage.MANUAL: dec("0.90")}, triage.MANUAL, "low"),
            # Manual option on top quarantines at low confidence.
            ("manual-top", {"Cash in Hand": dec("0.10"), "Drawings": dec("0.05"), triage.MANUAL: dec("0.85")}, triage.MANUAL, "low"),
        ]
        for name, plan, expected_head, expected_confidence in plans:
            with self.subTest(name=name):
                self.prob_by_narration = {narration: plan}
                item = self.draft(self.issues[:1])["tabs"]["bank_cash"]["items"][0]
                self.assertEqual(item["suggested_head"], expected_head)
                self.assertEqual(item["confidence"], expected_confidence)
                self.assertEqual(item["amount_diff"], "-2000.00")
                self.assertIs(item["auto_post_allowed"], False)
                self.assertNotIn("gateway_unavailable", item)
        self.prob_by_narration = {}
        with self.subTest(name="malformed-answer-shape"):
            self.malformed_narrations = {narration}
            item = self.draft(self.issues[:1])["tabs"]["bank_cash"]["items"][0]
            self.assertEqual(item["suggested_head"], triage.MANUAL)
            self.assertEqual(item["confidence"], "low")
            self.assertNotIn("gateway_unavailable", item)

    def test_live_unavailable_marks_gateway_unavailable(self):
        self.provider.side_effect = lambda **_kwargs: None
        item = self.draft(self.issues[:1])["tabs"]["bank_cash"]["items"][0]
        self.assertEqual(item["suggested_head"], triage.MANUAL)
        self.assertEqual(item["confidence"], "low")
        self.assertIs(item["gateway_unavailable"], True)
        self.assertEqual(item["amount_diff"], "-2000.00")
        self.assertIs(item["auto_post_allowed"], False)

    def test_offline_mock_abstains_without_calling_decisions(self):
        before = self.provider.call_count
        with patch.dict("os.environ", {"AI_PROVIDER": "mock"}):
            item = self.draft(self.issues[:1])["tabs"]["bank_cash"]["items"][0]
        self.assertEqual(item["suggested_head"], triage.MANUAL)
        self.assertEqual(item["confidence"], "low")
        self.assertNotIn("gateway_unavailable", item)
        self.assertEqual(self.provider.call_count, before)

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

    # audit: allow deleted TriageTests.test_uncached_score_and_cost_offline
    def test_evaluate_counts_unavailable_first_delivery(self):
        # First batched delivery is unavailable (no hits); the next two succeed.
        def intermittent(**kwargs):
            if self.provider.call_count == 1:
                return None
            return self.reply(**kwargs)

        self.provider.side_effect = intermittent
        # The fake never writes the Decisions ledger, so cost reads as INR 0.
        report = triage._evaluate(self.ledger, 3)
        self.assertEqual(self.provider.call_count, 3)
        self.assertIn("pass@3=12/12 pass^3=0/12 cost=₹0", report)

    def test_stale_batch_cannot_approve_new_withdrawal(self):
        pattern = self.draft()["tabs"]["bank_cash"]["items"][0]["pattern_group_key"]
        with self.assertRaises(ValueError):
            triage.apply_ca_decisions(
                [*self.issues, self.issues[0]], {pattern: APPROVE}, posting_date=END
            )


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


class DecisionsBudgetIsolationTests(unittest.TestCase):
    """Real gateway ``call_decisions`` against a fake urlopen + temp ledger."""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.ledger_path = self.root / "ledger.jsonl"
        seed = [
            {"feature": "STAGE_A", "inr_cost": "4.99"},
            {"feature": "F6", "inr_cost": "0.50"},
            {"feature": "BOOKS_TRIAGE", "inr_cost": "0.10"},
        ]
        self.ledger_path.write_text(
            "".join(json.dumps(row) + "\n" for row in seed), encoding="utf-8"
        )
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "AI_PROVIDER": "live",
                    "GEMINI_API_KEY": "test-key",
                    "STAGE_A_DECISIONS_DOTENV": "0",
                    "STAGE_A_DECISIONS_RETRY_SLEEP_S": "0",
                    "USD_TO_INR_RATE": "85.00",
                    "STAGE_A_DECISIONS_CACHE_DIR": str(self.root / "cache"),
                    "STAGE_A_DECISIONS_LEDGER": str(self.ledger_path),
                    "STAGE_A_AI_BUDGET_INR": "5",
                },
            )
        )
        self.calls = {"count": 0}

    def _open(self, _request, timeout=None):  # noqa: ANN001 - fake urlopen signature
        self.calls["count"] += 1
        return _FakeResponse({
            "answers": {
                "q1": {
                    "type": "choice",
                    "choice": "yes",
                    "probabilities": {"yes": 1.0, "no": 0.0},
                    "confidence": 1.0,
                }
            },
            "usage": {"total_input_tokens": 1000, "total_output_tokens": 0},
        })

    def _call(self, label, *, feature, budget_inr):
        return gateway.call_decisions(
            input_blocks=[{"type": "text", "text": f"isolation-{label}"}],
            questions={
                "q1": {
                    "type": "choice",
                    "instructions": f"unique-{label}?",
                    "criteria": {"yes": "y", "no": "n"},
                }
            },
            source_doc_id=f"sha256:isolation-{label}",
            schema_version="books-triage-budget-test-v1",
            estimated_input_tokens=1000,
            feature=feature,
            budget_inr=budget_inr,
        )

    def test_scoped_spend_preserves_unscoped_total(self):
        self.assertEqual(decisions_spent_inr(self.ledger_path), Decimal("5.59"))
        self.assertEqual(
            decisions_spent_inr(self.ledger_path, feature="STAGE_A"), Decimal("4.99")
        )
        self.assertEqual(
            decisions_spent_inr(self.ledger_path, feature="F6"), Decimal("0.50")
        )
        self.assertEqual(
            decisions_spent_inr(self.ledger_path, feature="BOOKS_TRIAGE"),
            Decimal("0.10"),
        )

    def test_books_triage_runs_despite_stage_a_near_cap(self):
        with patch("urllib.request.urlopen", side_effect=self._open):
            result = self._call("triage-ok", feature="BOOKS_TRIAGE", budget_inr=Decimal("1"))
        self.assertIsNotNone(result)
        self.assertEqual(result.inr_cost, Decimal("0.0085"))
        self.assertEqual(self.calls["count"], 1)
        self.assertEqual(
            decisions_spent_inr(self.ledger_path, feature="BOOKS_TRIAGE"),
            Decimal("0.1085"),
        )
        self.assertEqual(
            decisions_spent_inr(self.ledger_path, feature="STAGE_A"), Decimal("4.99")
        )

    def test_own_budget_blocks_before_network_other_feature_uses_default(self):
        with patch("urllib.request.urlopen", side_effect=self._open):
            blocked = self._call(
                "triage-blocked", feature="BOOKS_TRIAGE", budget_inr=Decimal("0.10")
            )
            self.assertIsNone(blocked)
            self.assertEqual(self.calls["count"], 0)
            # Omitted budget keeps the env default (INR 5) but scoped to
            # STAGE_A alone: 4.99 + 0.0085 fits even though the all-feature
            # total (5.59) already exceeds 5.
            allowed = self._call("stagea-default", feature="STAGE_A", budget_inr=None)
        self.assertIsNotNone(allowed)
        self.assertEqual(self.calls["count"], 1)

    def test_invalid_explicit_budget_fails_closed(self):
        for label, budget in (
            ("negative", Decimal("-1")),
            ("nan", Decimal("NaN")),
        ):
            with self.subTest(label=label), patch(
                "urllib.request.urlopen", side_effect=self._open
            ):
                self.assertIsNone(
                    self._call(label, feature="BOOKS_TRIAGE", budget_inr=budget)
                )
        self.assertEqual(self.calls["count"], 0)


if __name__ == "__main__":
    unittest.main()
