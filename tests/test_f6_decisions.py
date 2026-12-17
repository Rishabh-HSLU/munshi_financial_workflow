"""Offline tests for the F6 Decisions remainder path (gemini-decision-2).

All provider traffic is faked: either ``call_decisions`` is replaced with a
canned-probability fake, or the real gateway ``call_decisions`` runs against
a fake ``urlopen`` with cache/ledger redirected to a TemporaryDirectory.
Live calls are never made. Fast-path and sign-guard behaviour is unchanged.
"""

from __future__ import annotations

from decimal import Decimal
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.ai.balance_sheet import HeadSuggestion, suggest_head_mappings
from src.ai.gateway import DECISIONS_MODEL, DecisionsResult, decisions_spent_inr

IDENTITY = {"user_id": "test-ca", "source_doc_id": "test-doc"}
REVIEW_ID = "needs_ca_review"
_JARGON = ("probabilit", "margin", "needs_ca_review", "confidence", "endpoint", "token", "f6")


def _answers_for(questions: dict, plan: dict) -> dict:
    """Build Decisions choice answers from a per-ledger probability plan."""
    answers: dict[str, dict] = {}
    for key, question in questions.items():
        instructions = question["instructions"]
        if key.endswith("_head"):
            name = re.search(r"name: (.+?)\. Balance:", instructions).group(1)  # type: ignore[union-attr]
            head_to_id = {}
            for option_id, text in question["criteria"].items():
                if option_id == REVIEW_ID:
                    head_to_id[REVIEW_ID] = option_id
                    continue
                head = text.split(" (profit")[0].rstrip(".")
                head_to_id[head] = option_id
            probabilities = {option_id: 0.0 for option_id in question["criteria"]}
            for head, prob in plan[name]["probs"].items():
                probabilities[head_to_id[head]] = prob
            top = max(probabilities, key=probabilities.get)  # type: ignore[arg-type]
            answers[key] = {
                "type": "choice",
                "choice": top,
                "probabilities": probabilities,
                "confidence": probabilities[top],
            }
        elif key.endswith("_subhead"):
            name = re.search(r"\(\s*(.+?)\): if this", instructions).group(1)  # type: ignore[union-attr]
            sub_name, sub_prob = plan[name]["sub"]
            top_id = sub_name.casefold()
            other_id = "general" if top_id == "trading" else "trading"
            answers[key] = {
                "type": "choice",
                "choice": top_id,
                "probabilities": {top_id: sub_prob, other_id: 1.0 - sub_prob},
                "confidence": sub_prob,
            }
    return answers


def _fake_decisions(plan: dict, captured: dict | None = None):
    def _call(*, questions, **_kwargs) -> DecisionsResult:  # noqa: ANN001
        if captured is not None:
            captured["questions"] = questions
        return DecisionsResult(
            answers=_answers_for(questions, plan),
            usage={"total_input_tokens": 1000},
            model_name=DECISIONS_MODEL,
            input_tokens=1000,
            raw_usd_cost=Decimal("0.0001"),
            inr_cost=Decimal("0.0085"),
            cache_hit=False,
        )

    return _call


def _live_env() -> dict[str, str]:
    return {
        "AI_PROVIDER": "live",
        "GEMINI_API_KEY": "test-key",
        "USD_TO_INR_RATE": "85.00",
        "STAGE_A_DECISIONS_DOTENV": "0",
        "STAGE_A_DECISIONS_RETRY_SLEEP_S": "0",
        "F6_DECISIONS_BUDGET_INR": "3",
    }


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


class DecisionsDerivationTests(unittest.TestCase):
    def setUp(self) -> None:
        # Any accidental chat fallback must fail loudly, never touch the network.
        self.enterContext(patch(
            "src.ai.balance_sheet.call_ai",
            side_effect=AssertionError("chat fallback must not run in Decisions tests"),
        ))
    def test_clear_heads_and_pl_subheads_from_probabilities(self) -> None:
        plan = {
            "Export Sales Revenue": {
                "probs": {"Revenue": 0.90, "Share capital": 0.05, REVIEW_ID: 0.05},
                "sub": ("Trading", 0.88),
            },
            "Depreciation on Plant and Machinery": {
                "probs": {"Expenses": 0.92, "Inventories": 0.03, REVIEW_ID: 0.05},
                "sub": ("General", 0.90),
            },
        }
        contexts = {
            "Export Sales Revenue": "CY debit 0, credit 5300000",
            "Depreciation on Plant and Machinery": "CY debit 340000, credit 0",
        }
        with patch.dict(os.environ, _live_env()), patch(
            "src.ai.balance_sheet.call_decisions", side_effect=_fake_decisions(plan)
        ):
            sales, depreciation = suggest_head_mappings(
                contexts, entity_type="company_schedule_iii", **IDENTITY
            )
        self.assertEqual((sales.head, sales.sub_head), ("Revenue", "Trading"))
        self.assertEqual(sales.confidence, Decimal("0.88"))  # min(head, sub-head) probabilities
        self.assertFalse(sales.requires_review)
        self.assertEqual((depreciation.head, depreciation.sub_head), ("Expenses", "General"))
        self.assertEqual(depreciation.confidence, Decimal("0.9"))
        self.assertFalse(depreciation.requires_review)

    def test_ambiguous_review_option_quarantines_with_plain_rationale(self) -> None:
        plan = {
            "Sharma Traders": {
                "probs": {REVIEW_ID: 0.62, "Trade payables": 0.20, "Revenue": 0.18},
                "sub": ("General", 0.90),
            }
        }
        with patch.dict(os.environ, _live_env()), patch(
            "src.ai.balance_sheet.call_decisions", side_effect=_fake_decisions(plan)
        ):
            (suggestion,) = suggest_head_mappings(
                {"Sharma Traders": "CY debit 0, credit 85000"},
                entity_type="company_schedule_iii", **IDENTITY,
            )
        self.assertIsNone(suggestion.head)
        self.assertTrue(suggestion.requires_review)
        self.assertIn("chartered accountant", suggestion.rationale)
        for word in _JARGON:
            self.assertNotIn(word, suggestion.rationale.casefold())

    def test_close_tie_and_low_probability_quarantine(self) -> None:
        plan = {
            "Mystery Receipts": {
                "probs": {"Revenue": 0.45, "Other liabilities": 0.42, REVIEW_ID: 0.13},
                "sub": ("General", 0.90),
            },
            "Vague Credit Balance": {
                "probs": {"Revenue": 0.75, "Other liabilities": 0.10, REVIEW_ID: 0.15},
                "sub": ("General", 0.95),
            },
        }
        contexts = {
            "Mystery Receipts": "CY debit 0, credit 41000",
            "Vague Credit Balance": "CY debit 0, credit 12000",
        }
        with patch.dict(os.environ, _live_env()), patch(
            "src.ai.balance_sheet.call_decisions", side_effect=_fake_decisions(plan)
        ):
            tied, low = suggest_head_mappings(
                contexts, entity_type="proprietorship", **IDENTITY
            )
        self.assertTrue(tied.requires_review)
        self.assertLess(tied.confidence, Decimal("0.80"))
        self.assertIn("almost equally possible", tied.rationale)
        self.assertTrue(low.requires_review)
        self.assertEqual(low.confidence, Decimal("0.75"))
        self.assertIn("not clear enough", low.rationale)

    def test_sign_mismatched_head_is_never_offered_or_autoapproved(self) -> None:
        plan = {
            "Term Loan from State Bank of India": {
                "probs": {REVIEW_ID: 0.70, "Cash and cash equivalents": 0.20, "Other current assets": 0.10},
                "sub": ("General", 0.90),
            }
        }
        captured: dict = {}
        with patch.dict(os.environ, _live_env()), patch(
            "src.ai.balance_sheet.call_decisions", side_effect=_fake_decisions(plan, captured)
        ):
            (suggestion,) = suggest_head_mappings(
                {"Term Loan from State Bank of India": "CY debit 8000000, credit 0"},
                entity_type="company_schedule_iii", **IDENTITY,
            )
        head_question = captured["questions"]["ledger_1_head"]
        offered = " ".join(head_question["criteria"].values())
        self.assertNotIn("Long-term borrowings", offered)
        self.assertIsNone(suggestion.head)
        self.assertTrue(suggestion.requires_review)


class FallbackTests(unittest.TestCase):
    def test_mock_mode_never_calls_decisions_and_uses_chat(self) -> None:
        name = "Raw Material Inventory at Stores"
        response = {name: {"head": "Inventories", "confidence": "0.90", "rationale": "Stock of raw materials held."}}
        env = {
            "AI_PROVIDER": "mock",
            "GEMINI_API_KEY": "test-key",
            "AI_MOCK_RESPONSE": json.dumps(response),
            "AI_USAGE_LEDGER": "reports/f6_decisions_test_usage.jsonl",
        }
        with patch.dict(os.environ, env), patch(
            "src.ai.balance_sheet.call_decisions", side_effect=AssertionError("decisions must be skipped in mock mode")
        ):
            (suggestion,) = suggest_head_mappings(
                {name: "CY debit 620000, credit 0"}, entity_type="company_schedule_iii", **IDENTITY
            )
        self.assertEqual(suggestion.head, "Inventories")
        self.assertEqual(suggestion.source, "ai_suggested")

    def test_decisions_none_falls_back_to_chat_batch(self) -> None:
        name = "Raw Material Inventory at Stores"
        canned = {name: HeadSuggestion(name, "Inventories", Decimal("0.9"), "Stock held.")}
        with patch.dict(os.environ, _live_env()), patch(
            "src.ai.balance_sheet.call_decisions", return_value=None
        ), patch("src.ai.balance_sheet._suggest_ledger_batch", return_value=canned) as chat:
            (suggestion,) = suggest_head_mappings(
                {name: "CY debit 620000, credit 0"}, entity_type="company_schedule_iii", **IDENTITY
            )
        chat.assert_called_once()
        self.assertEqual(suggestion.head, "Inventories")

    def test_budget_cap_falls_back_without_calling_decisions(self) -> None:
        name = "Raw Material Inventory at Stores"
        with TemporaryDirectory() as temporary:
            ledger = Path(temporary) / "ledger.jsonl"
            ledger.write_text(
                json.dumps({"feature": "F6", "inr_cost": "2.999"}) + "\n", encoding="utf-8"
            )
            canned = {name: HeadSuggestion(name, "Inventories", Decimal("0.9"), "Stock held.")}
            with patch.dict(os.environ, _live_env()), patch(
                "src.ai.balance_sheet.decisions_ledger_path", return_value=ledger
            ), patch(
                "src.ai.balance_sheet.call_decisions", side_effect=AssertionError("over budget")
            ), patch("src.ai.balance_sheet._suggest_ledger_batch", return_value=canned) as chat:
                (suggestion,) = suggest_head_mappings(
                    {name: "CY debit 620000, credit 0"}, entity_type="company_schedule_iii", **IDENTITY
                )
        chat.assert_called_once()
        self.assertEqual(suggestion.head, "Inventories")


class CacheAndMeteringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch(
            "src.ai.balance_sheet.call_ai",
            side_effect=AssertionError("chat fallback must not run in Decisions tests"),
        ))
    def test_repeat_run_is_sha256_cache_hit_at_zero_cost_with_exact_decimal(self) -> None:
        name = "Export Sales Revenue"
        plan = {
            name: {
                "probs": {"Revenue": 0.90, "Share capital": 0.05, REVIEW_ID: 0.05},
                "sub": ("Trading", 0.88),
            }
        }
        calls = {"count": 0}

        def _open(request, timeout=None):  # noqa: ANN001 - fake urlopen signature
            calls["count"] += 1
            payload = json.loads(request.data.decode("utf-8"))
            return _FakeResponse({
                "answers": _answers_for(payload["questions"], plan),
                "usage": {"total_input_tokens": 100000, "total_output_tokens": 0},
            })

        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            env = {
                **_live_env(),
                "STAGE_A_DECISIONS_CACHE_DIR": str(root / "cache"),
                "STAGE_A_DECISIONS_LEDGER": str(root / "ledger.jsonl"),
            }
            contexts = {name: "CY debit 0, credit 5300000"}
            with patch.dict(os.environ, env), patch("urllib.request.urlopen", side_effect=_open):
                (first,) = suggest_head_mappings(contexts, entity_type="company_schedule_iii", **IDENTITY)
            expected_inr = Decimal(100000) * Decimal("0.10") / Decimal(1_000_000) * Decimal("85.00")
            self.assertEqual(expected_inr, Decimal("0.85"))
            self.assertEqual(decisions_spent_inr(root / "ledger.jsonl"), expected_inr)
            self.assertEqual(calls["count"], 1)

            with patch.dict(os.environ, env), patch(
                "urllib.request.urlopen", side_effect=AssertionError("repeat run must hit the cache")
            ):
                (second,) = suggest_head_mappings(contexts, entity_type="company_schedule_iii", **IDENTITY)
            self.assertEqual(first, second)
            self.assertEqual((second.head, second.sub_head), ("Revenue", "Trading"))
            self.assertEqual(decisions_spent_inr(root / "ledger.jsonl"), expected_inr)
            self.assertEqual(calls["count"], 1)


if __name__ == "__main__":
    unittest.main()
