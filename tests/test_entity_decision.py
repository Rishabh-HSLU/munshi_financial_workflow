"""Offline tests for the calibrated entity-detection fallback and its API wiring.

All Decisions traffic is faked: ``gateway.call_decisions`` is replaced with a
canned-probability reply. The deterministic engine path and the explicit CA
override must never reach the service, and mock/offline runs abstain at no
cost so the endpoint reports ``ambiguous=True``.
"""

from decimal import Decimal
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.ai import gateway
from src.ai.entity_decision import (
    AMBIGUOUS,
    OPTIONS,
    REASONS,
    detect_entity_with_decisions,
)
from src.api.main import app

COMPANY_LEDGERS = [
    "Director Remuneration",
    "ROC Fees and Filing Charges",
    "MAT Credit Entitlement",
    "Plant and Machinery",
    "Trade Receivables",
    "Sales Revenue",
    "Trade Payables",
]
_JARGON = (
    "probab",
    "margin",
    "threshold",
    "model",
    "gemini",
    "classifier",
    "deterministic",
    "fallback",
    "score",
)


def _header(name="Aarav Chemtech Industries"):
    return SimpleNamespace(entity_name=name)


def _lines(*names):
    return [SimpleNamespace(account_name=name) for name in names]


def _answer(probabilities):
    filled = {option: float(probabilities.get(option, Decimal(0))) for option in OPTIONS}
    top = max(filled, key=filled.get)
    return {
        "type": "choice",
        "choice": top,
        "probabilities": filled,
        "confidence": filled[top],
    }


class _FakeDecisions:
    def __init__(self):
        self.calls = []
        self.probabilities = {}
        self.raw_answer = None
        self.result_none = False

    def __call__(self, *, questions, **kwargs):
        if set(questions) != {"entity_type"}:
            raise AssertionError(f"expected one entity_type question, got {set(questions)!r}")
        criteria = questions["entity_type"]["criteria"]
        if set(criteria) != set(OPTIONS):
            raise AssertionError(f"expected the exact 6 options, got {set(criteria)!r}")
        self.calls.append(kwargs)
        if self.result_none:
            return None
        answer = self.raw_answer if self.raw_answer is not None else _answer(self.probabilities)
        return gateway.DecisionsResult(
            answers={"entity_type": answer},
            usage={"total_input_tokens": 1000},
            model_name=gateway.DECISIONS_MODEL,
            input_tokens=1000,
            raw_usd_cost=Decimal("0.0001"),
            inr_cost=Decimal("0.0085"),
            cache_hit=False,
        )


def _env(folder):
    return {
        "AI_PROVIDER": "live",
        "AI_MODEL": gateway.DECISIONS_MODEL,
        "GEMINI_API_KEY": "test-key",
        "STAGE_A_DECISIONS_DOTENV": "0",
        "USD_TO_INR_RATE": "85.00",
        "STAGE_A_DECISIONS_LEDGER": str(Path(folder) / "decisions.jsonl"),
        "STAGE_A_DECISIONS_CACHE_DIR": str(Path(folder) / "cache"),
    }


class EntityDecisionTests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", _env(self.folder)))
        self.fake = _FakeDecisions()
        self.provider = self.enterContext(
            patch.object(gateway, "call_decisions", side_effect=self.fake)
        )

    def detect(self, **kwargs):
        return detect_entity_with_decisions(
            _header(), _lines(*COMPANY_LEDGERS), **kwargs
        )

    def assert_plain_reason(self, reason):
        self.assertTrue(reason)
        for word in _JARGON:
            self.assertNotIn(word, reason.casefold())

    def test_clear_acceptance(self):
        self.fake.probabilities = {
            "company_schedule_iii": Decimal("0.90"),
            "llp": Decimal("0.02"),
            "partnership": Decimal("0.02"),
            "proprietorship": Decimal("0.03"),
            "npo": Decimal("0.02"),
            AMBIGUOUS: Decimal("0.01"),
        }
        decision = self.detect()
        self.assertIsNotNone(decision)
        self.assertEqual(decision.entity_type, "company_schedule_iii")
        self.assertEqual(decision.confidence, Decimal("0.9"))
        self.assertEqual(decision.reason, REASONS["company_schedule_iii"])
        self.assert_plain_reason(decision.reason)
        (call,) = self.fake.calls
        self.assertEqual(call["feature"], "ENTITY_DETECT")
        self.assertEqual(call["budget_inr"], Decimal("1"))
        self.assertEqual(call["source_doc_id"], "detect-entity")

    def test_custom_budget_and_source_pass_through(self):
        self.fake.probabilities = {"llp": Decimal("0.92"), AMBIGUOUS: Decimal("0.08")}
        decision = self.detect(
            source_doc_id="entity-decision-test", budget_inr=Decimal("0.5")
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.entity_type, "llp")
        (call,) = self.fake.calls
        self.assertEqual(call["budget_inr"], Decimal("0.5"))
        self.assertEqual(call["source_doc_id"], "entity-decision-test")

    def test_below_acceptance_probability_rejected(self):
        # Clear margin (0.80 vs 0.10) but the winner is under the 0.85 gate.
        self.fake.probabilities = {
            "company_schedule_iii": Decimal("0.80"),
            "llp": Decimal("0.10"),
            "partnership": Decimal("0.04"),
            "proprietorship": Decimal("0.03"),
            "npo": Decimal("0.02"),
            AMBIGUOUS: Decimal("0.01"),
        }
        self.assertIsNone(self.detect())

    def test_close_margin_rejected(self):
        # Top two within 0.15 of each other: the CA must decide.
        self.fake.probabilities = {
            "company_schedule_iii": Decimal("0.45"),
            "llp": Decimal("0.35"),
            "partnership": Decimal("0.10"),
            "proprietorship": Decimal("0.05"),
            "npo": Decimal("0.03"),
            AMBIGUOUS: Decimal("0.02"),
        }
        self.assertIsNone(self.detect())

    def test_ambiguous_winner_rejected(self):
        self.fake.probabilities = {AMBIGUOUS: Decimal("0.90")}
        for option in OPTIONS:
            self.fake.probabilities.setdefault(option, Decimal("0.02"))
        self.fake.probabilities[AMBIGUOUS] = Decimal("0.90")
        self.assertIsNone(self.detect())

    def test_malformed_probabilities_rejected(self):
        cases = {
            "missing option": _answer({"company_schedule_iii": Decimal("0.9")}),
            "bad sum": {
                "type": "choice",
                "choice": "company_schedule_iii",
                "probabilities": {option: 0.9 for option in OPTIONS},
                "confidence": 0.9,
            },
            "wrong type": dict(_answer({}), type="score"),
            "not a number": {
                "type": "choice",
                "choice": "company_schedule_iii",
                "probabilities": {
                    **{option: 0.0 for option in OPTIONS},
                    "company_schedule_iii": "high",
                },
                "confidence": 1.0,
            },
        }
        valid = _answer({"company_schedule_iii": Decimal("0.9"), AMBIGUOUS: Decimal("0.1")})
        cases["missing option"]["probabilities"].pop("npo")
        cases["missing option"]["probabilities"]["company_schedule_iii"] = 0.9
        cases["wrong type"] = dict(valid, type="score")
        for name, answer in cases.items():
            with self.subTest(name=name):
                self.fake.raw_answer = answer
                self.assertIsNone(self.detect())
        self.fake.raw_answer = valid
        self.assertIsNotNone(self.detect())

    def test_mock_offline_abstains_without_calling(self):
        with patch.dict("os.environ", {"AI_PROVIDER": "mock"}):
            self.assertIsNone(self.detect())
        self.provider.assert_not_called()

    def test_gateway_unavailable_returns_none(self):
        self.fake.result_none = True
        self.assertIsNone(self.detect())
        self.provider.assert_called_once()


def _payload(entity_name, entries):
    return {
        "header": {
            "entity_name": entity_name,
            "financial_year_start": "2025-04-01",
            "financial_year_end": "2026-03-31",
        },
        "lines": [
            {
                "account_name": name,
                "current_year_debit": debit,
                "current_year_credit": credit,
                "source_doc_id": "entity-decision-test",
                "timestamp": "2026-03-31T00:00:00+00:00",
            }
            for name, debit, credit in entries
        ],
    }


COMPANY_BODY = _payload(
    "Aarav Chemtech Industries",
    [
        ("Director Remuneration", "2400000.00", "0.00"),
        ("ROC Fees and Filing Charges", "85000.00", "0.00"),
        ("Sales Revenue", "0.00", "2485000.00"),
    ],
)


class EntityDecisionApiTests(unittest.TestCase):
    def setUp(self):
        self.folder = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", _env(self.folder)))
        self.fake = _FakeDecisions()
        self.fake.probabilities = {
            "company_schedule_iii": Decimal("0.90"),
            "llp": Decimal("0.02"),
            "partnership": Decimal("0.02"),
            "proprietorship": Decimal("0.03"),
            "npo": Decimal("0.02"),
            AMBIGUOUS: Decimal("0.01"),
        }
        self.provider = self.enterContext(
            patch.object(gateway, "call_decisions", side_effect=self.fake)
        )
        self.client = self.enterContext(TestClient(app))

    def post(self, trial_balance, **extra):
        response = self.client.post(
            "/detect-entity", json={"trial_balance": trial_balance, **extra}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def test_deterministic_fast_path_bypasses_service(self):
        body = self.post(_payload("Opaque LLP", [
            ("Sales", "0.00", "100000.00"),
            ("Bank Account", "100000.00", "0.00"),
        ]))
        self.assertFalse(body["ambiguous"])
        self.assertEqual(body["entity_type"], "llp")
        self.assertEqual(body["confidence"], "0.95")
        self.provider.assert_not_called()

    def test_trust_fast_path_bypasses_service(self):
        body = self.post(_payload("Seva Relief Work", [
            ("Objects of the Trust - Relief", "50000.00", "0.00"),
            ("Corpus Fund", "0.00", "50000.00"),
        ]))
        self.assertFalse(body["ambiguous"])
        self.assertEqual(body["entity_type"], "npo")
        self.provider.assert_not_called()

    def test_explicit_override_bypasses_service(self):
        body = self.post(
            _payload("Unspecified Traders", [
                ("Purchases", "60000.00", "0.00"),
                ("Cash in Hand", "15000.00", "0.00"),
                ("Sales", "0.00", "75000.00"),
            ]),
            entity_type="proprietorship",
        )
        self.assertFalse(body["ambiguous"])
        self.assertEqual(body["entity_type"], "proprietorship")
        self.assertEqual(body["confidence"], "1")
        self.provider.assert_not_called()

    def test_fallback_acceptance_returns_calibrated_entity(self):
        body = self.post(COMPANY_BODY)
        self.assertFalse(body["ambiguous"])
        self.assertEqual(body["entity_type"], "company_schedule_iii")
        self.assertEqual(body["confidence"], "0.9")
        self.assertEqual(body["reason"], REASONS["company_schedule_iii"])
        for word in _JARGON:
            self.assertNotIn(word, body["reason"].casefold())
        self.assertIn("company_schedule_iii", body["schemas"])
        self.provider.assert_called_once()
        self.assertEqual(self.fake.calls[0]["feature"], "ENTITY_DETECT")

    def test_fallback_rejection_stays_ambiguous(self):
        self.fake.probabilities = {AMBIGUOUS: Decimal("0.90")}
        for option in OPTIONS:
            self.fake.probabilities.setdefault(option, Decimal("0.02"))
        self.fake.probabilities[AMBIGUOUS] = Decimal("0.90")
        body = self.post(COMPANY_BODY)
        self.assertTrue(body["ambiguous"])
        self.assertNotIn("entity_type", body)
        self.provider.assert_called_once()

    def test_mock_mode_api_fallback_abstains(self):
        with patch.dict("os.environ", {"AI_PROVIDER": "mock"}):
            body = self.post(COMPANY_BODY)
        self.assertTrue(body["ambiguous"])
        self.provider.assert_not_called()


if __name__ == "__main__":
    unittest.main()
