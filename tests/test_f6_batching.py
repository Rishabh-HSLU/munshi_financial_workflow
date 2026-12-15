"""F6 keyword fast-path, batching, output caps and retry behavior (INR 0)."""

import json
from decimal import Decimal
import unittest
from unittest.mock import patch

from src.ai import AIResponse
from src.ai.balance_sheet import (
    F6_BATCH_LEDGERS,
    _head_choices,
    F6_MAX_OUTPUT_TOKENS,
    F6_PURPOSE_MAX_OUTPUT_TOKENS,
    F6_RETRY_ATTEMPTS,
    F6_RETRY_BACKOFF_SECONDS,
    draft_adjustment_purpose,
    suggest_head_mappings,
)
from src.ai.gateway import AIGatewayError

IDENTITY = {"user_id": "ca-user", "source_doc_id": "doc-1"}


def _suggestion_response(ledgers, head="Other current assets", confidence="0.9"):
    return json.dumps({
        name: {"head": head, "confidence": confidence, "rationale": "Evidence"} for name in ledgers
    })


class F6FastPathTests(unittest.TestCase):
    def test_head_choices_group_by_accounting_constraints(self):
        heads = ("Expenses", "Revenue", "Reserves and surplus", "Current Account")
        groups = _head_choices({
            "Alpha": "CY debit 100, credit 0", "Beta": "Dr", "Gamma": "Cr",
            "Sales returns": "Debit", "Delta": "",
        }, heads)
        self.assertEqual(groups[0], {
            "ledgers": ["Alpha", "Beta"], "choices": ("Expenses", *heads[2:]),
        })
        self.assertEqual(groups[1]["choices"], heads[1:])
        self.assertEqual(groups[2]["ledgers"], ["Sales returns", "Delta"])
        self.assertEqual(groups[2]["choices"], heads)

    def test_nearby_resolved_heads_provide_context_without_exposing_balances(self):
        def fake(messages, *, validate_response, **kwargs):
            payload = json.loads(messages[1]["content"])
            self.assertEqual(payload["chart"], [
                [1, "Revenue", None], [2, None, "Alpha"], [3, "Expenses", None],
            ])
            self.assertNotIn("41234", messages[1]["content"])
            self.assertEqual(list(payload["ledger_context"]), ["Alpha"])
            validate_response(_suggestion_response(["Alpha"], head="Expenses"))
            return AIResponse("", "fake", 0, 0)

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            result = suggest_head_mappings(
                {"Sales": "Credit 41234", "Alpha": "Debit 17", "Rent": "Debit 200"},
                entity_type="company_schedule_iii", **IDENTITY,
            )
        self.assertEqual([row.ledger_name for row in result], ["Sales", "Alpha", "Rent"])

    def test_keyword_fast_path_maps_obvious_heads_without_ai(self):
        with patch("src.ai.balance_sheet.call_ai", side_effect=AssertionError("fast-path must not call AI")):
            suggestions = suggest_head_mappings(
                {
                    "Sales": "CY credit",
                    "Purchases": "",
                    "Salaries": "",
                    "Bank": "",
                    "Printing & Stationery": "",
                    "Cash-in-hand": "",
                },
                entity_type="proprietorship",
                **IDENTITY,
            )
        by_name = {suggestion.ledger_name: suggestion for suggestion in suggestions}
        self.assertEqual(
            [s.ledger_name for s in suggestions],
            ["Sales", "Purchases", "Salaries", "Bank", "Printing & Stationery", "Cash-in-hand"],
        )
        self.assertEqual((
            by_name["Sales"].head,
            by_name["Sales"].sub_head,
        ), ("Revenue", "Trading"))
        self.assertEqual((
            by_name["Purchases"].head,
            by_name["Purchases"].sub_head,
        ), ("Expenses", "Trading"))
        self.assertEqual((
            by_name["Salaries"].head,
            by_name["Salaries"].sub_head,
        ), ("Expenses", "General"))
        self.assertEqual(by_name["Bank"].head, "Cash and cash equivalents")
        self.assertEqual(by_name["Printing & Stationery"].head, "Expenses")
        self.assertEqual(by_name["Cash-in-hand"].head, "Cash and cash equivalents")
        for suggestion in suggestions:
            self.assertEqual(suggestion.source, "deterministic")
            self.assertEqual(suggestion.confidence, Decimal(1))
            self.assertFalse(suggestion.requires_review)
            self.assertTrue(suggestion.rationale)

    def test_fast_path_respects_entity_taxonomy(self):
        with patch(
            "src.ai.balance_sheet.call_ai", side_effect=AssertionError("fast-path must not call AI")
        ):
            (share,) = suggest_head_mappings(
                {"Share Capital": ""},
                entity_type="company_schedule_iii",
                **IDENTITY,
            )
            (investments,) = suggest_head_mappings(
                {"Investments": ""},
                entity_type="partnership",
                **IDENTITY,
            )
        self.assertEqual(share.head, "Share capital")
        self.assertEqual(investments.head, "Investments")

        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            calls.append(1)
            validate_response(
                json.dumps(
                    {
                        "Share Capital": {
                            "head": "Proprietor's capital",
                            "confidence": "0.6",
                            "rationale": "Confirm the owner's contribution.",
                        }
                    }
                )
            )
            return AIResponse("", "fake", 0, 0)

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            (suggestion,) = suggest_head_mappings(
                {"Share Capital": ""},
                entity_type="proprietorship",
                **IDENTITY,
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(suggestion.source, "ai_suggested")

    def test_ambiguous_heads_still_use_the_model(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            payload = json.loads(messages[1]["content"])
            names = list(payload["ledger_context"])
            calls.append(names)
            validate_response(
                json.dumps(
                    {
                        name: {
                            "head": None,
                            "confidence": "0.5",
                            "rationale": "Ambiguous; obtain details.",
                        }
                        for name in names
                    }
                )
            )
            return AIResponse("", "fake", 0, 0)

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            suggestions = suggest_head_mappings(
                {"Cash": "", "Capital": "", "Deposits": ""},
                entity_type="company_schedule_iii",
                **IDENTITY,
            )
        self.assertEqual(calls, [["Cash", "Capital", "Deposits"]])
        self.assertTrue(
            all(suggestion.source == "ai_suggested" for suggestion in suggestions)
        )


class F6BatchingTests(unittest.TestCase):
    def test_cohere_json_array_response_handling(self):
        """Test that F6 properly handles Cohere JSON array responses.

        This verifies the fix for the live bug where Cohere sometimes returns a list of
        mapping dicts instead of a single JSON object, causing "F6 response must be a
        JSON object" failures.
        """
        # Test 1: Direct _response_object handling of valid array
        from src.ai.balance_sheet import _response_object

        valid_array = [
            {
                "ledger_name": "A",
                "head": "Revenue",
                "confidence": "0.9",
                "rationale": "Test",
            },
            {
                "ledger_name": "B",
                "head": "Expenses",
                "confidence": "0.8",
                "rationale": "Test",
            },
        ]
        result = _response_object(json.dumps(valid_array), allow_mapping_array=True)
        self.assertIsInstance(result, dict)
        self.assertEqual(result["A"]["head"], "Revenue")
        self.assertEqual(result["B"]["head"], "Expenses")

        # Test 2: Array with duplicate ledger name should raise ValueError
        duplicate_array = [
            {
                "ledger_name": "A",
                "head": "Revenue",
                "confidence": "0.9",
                "rationale": "Test",
            },
            {
                "ledger_name": "A",
                "head": "Revenue",
                "confidence": "0.9",
                "rationale": "Test",
            },
        ]
        with self.assertRaisesRegex(ValueError, "duplicate ledger name"):
            _response_object(json.dumps(duplicate_array), allow_mapping_array=True)

        # Test 3: suggest_head_mappings with array response (non-fast-path ledgers)
        def fake_array(messages, *, validate_response=None, **kwargs):
            fake_response = json.dumps(
                [
                    {
                        "ledger_name": "X",
                        "head": "Revenue",
                        "confidence": "0.95",
                        "rationale": "X",
                    },
                    {
                        "ledger_name": "Y",
                        "head": "Expenses",
                        "confidence": "0.85",
                        "rationale": "Y",
                    },
                ]
            )
            validate_response(fake_response)
            return AIResponse("", "fake-model", 0, 0)

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake_array):
            suggestions = suggest_head_mappings(
                {"X": "", "Y": ""},
                entity_type="proprietorship",
                **IDENTITY,
            )
        by_name = {s.ledger_name: s for s in suggestions}
        self.assertEqual(len(by_name), 2)
        self.assertEqual(by_name["X"].head, "Revenue")
        self.assertEqual(by_name["X"].confidence, Decimal("0.95"))
        self.assertEqual(by_name["Y"].head, "Expenses")
        self.assertEqual(by_name["Y"].confidence, Decimal("0.85"))

    def test_batching_sends_at_most_20_ledgers_per_call_with_output_cap(self):
        total = F6_BATCH_LEDGERS * 2 + 15
        ledgers = {f"Ledger {index}": "" for index in range(total)}
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            payload = json.loads(messages[1]["content"])
            chunk = list(payload["ledger_context"])
            calls.append(
                {"chunk": chunk, "max_output_tokens": kwargs.get("max_output_tokens")}
            )
            validate_response(_suggestion_response(ledgers))
            return AIResponse("", "fake", 0, 0)

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            suggestions = suggest_head_mappings(
                ledgers, entity_type="company_schedule_iii", **IDENTITY
            )
        self.assertEqual(
            [len(call["chunk"]) for call in calls],
            [F6_BATCH_LEDGERS] * 2 + [15],
        )
        self.assertLessEqual(max(len(call["chunk"]) for call in calls), F6_BATCH_LEDGERS)
        self.assertEqual(
            {call["max_output_tokens"] for call in calls},
            {F6_MAX_OUTPUT_TOKENS},
        )
        self.assertEqual(
            [suggestion.ledger_name for suggestion in suggestions],
            list(ledgers),
        )
        self.assertEqual(len(suggestions), total)

    def test_chunk_response_missing_a_ledger_is_rejected(self):
        def fake(messages, *, validate_response=None, **kwargs):
            validate_response(_suggestion_response(["Only One"]))
            return AIResponse("", "fake", 0, 0)

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            with self.assertRaisesRegex(
                ValueError, "each input ledger name exactly once"
            ):
                suggest_head_mappings(
                    {"Only One": "", "Missing": ""},
                    entity_type="company_schedule_iii",
                    **IDENTITY,
                )

    def test_retry_with_backoff_recovers_from_transient_timeout(self):
        attempts_seen, sleeps = [], []

        def flaky(messages, *, validate_response=None, **kwargs):
            attempts_seen.append(1)
            if len(attempts_seen) == 1:
                raise AIGatewayError("AI provider request failed: The read operation timed out")
            validate_response(_suggestion_response(["Misc Balance"]))
            return AIResponse("", "fake", 0, 0)

        with patch(
            "src.ai.balance_sheet.call_ai", side_effect=flaky
        ), patch(
            "src.ai.balance_sheet.time.sleep", side_effect=sleeps.append
        ):
            (suggestion,) = suggest_head_mappings(
                {"Misc Balance": ""},
                entity_type="company_schedule_iii",
                **IDENTITY,
            )
        self.assertEqual(len(attempts_seen), 2)
        self.assertEqual(sleeps, [F6_RETRY_BACKOFF_SECONDS])
        self.assertEqual(suggestion.head, "Other current assets")

    def test_retry_backoff_is_bounded_and_then_fails(self):
        sleeps = []

        def always_timeout(messages, **kwargs):
            raise AIGatewayError("AI provider request failed: The read operation timed out")

        with patch(
            "src.ai.balance_sheet.call_ai", side_effect=always_timeout
        ), patch(
            "src.ai.balance_sheet.time.sleep", side_effect=sleeps.append
        ):
            with self.assertRaisesRegex(AIGatewayError, "timed out"):
                suggest_head_mappings(
                    {"Misc Balance": ""},
                    entity_type="company_schedule_iii",
                    **IDENTITY,
                )
        self.assertEqual(
            sleeps,
            [F6_RETRY_BACKOFF_SECONDS * (2 ** attempt) for attempt in range(F6_RETRY_ATTEMPTS - 1)],
        )

    def test_parse_and_schema_errors_include_truncated_raw_preview(self):
        from src.ai.balance_sheet import _response_object

        secret = "cohere-f6-secret-4567"
        raw_prose = (
            f"Cannot comply\n\tfor Authorization: Bearer {secret}   "
            + ("b" * 260)
            + " HIDDEN_TAIL"
        )

        def fake_prose(messages, *, validate_response=None, **kwargs):
            validate_response(raw_prose)
            return AIResponse("", "fake", 0, 0)

        with patch.dict("os.environ", {"AI_API_KEY": secret}), patch(
            "src.ai.balance_sheet.call_ai", side_effect=fake_prose
        ):
            with self.assertRaises(ValueError) as prose_ctx:
                suggest_head_mappings(
                    {"Misc Balance": ""},
                    entity_type="company_schedule_iii",
                    **IDENTITY,
                )
        msg = str(prose_ctx.exception)
        self.assertIn("F6 response must be a JSON object", msg)
        self.assertIn("raw_type=str", msg)
        self.assertIn("raw_preview=", msg)
        self.assertIn("[REDACTED]", msg)
        self.assertNotIn(secret, msg)
        self.assertNotIn("HIDDEN_TAIL", msg)
        self.assertLessEqual(len(msg), 300)

        wrapped_schema = json.dumps({"mappings": {"Misc Balance": {"head": "Other current assets"}}})

        def fake_wrapped(messages, *, validate_response=None, **kwargs):
            validate_response(wrapped_schema)
            return AIResponse("", "fake", 0, 0)

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake_wrapped):
            with self.assertRaises(ValueError) as schema_ctx:
                suggest_head_mappings(
                    {"Misc Balance": ""},
                    entity_type="company_schedule_iii",
                    **IDENTITY,
                )
        self.assertIn("raw_type=str", str(schema_ctx.exception))
        self.assertIn("raw_preview=", str(schema_ctx.exception))
        self.assertIn("mappings", str(schema_ctx.exception))

        with self.assertRaises(ValueError) as list_ctx:
            _response_object(json.dumps([{"ledger_name": "A"}]), allow_mapping_array=False)
        self.assertIn("got list", str(list_ctx.exception))
        self.assertIn("raw_type=str", str(list_ctx.exception))
        self.assertIn("raw_preview=", str(list_ctx.exception))


class F6BatchRecoveryTests(unittest.TestCase):
    """Live batch recovery: truncation splitting and missing-name top-up (INR 0)."""

    @staticmethod
    def _truncated(
        content: str = "We need to draft Balance Sheet and profit and loss mappings...",
        finish_reason: str | None = "length",
        output_tokens: int = F6_MAX_OUTPUT_TOKENS,
    ) -> ValueError:
        exc = ValueError(f"F6 response must be a JSON object (raw_type=str, raw_preview={content!r})")
        exc.ai_response = AIResponse(content, "fake-model", 1135, output_tokens, finish_reason)
        return exc

    def _chunk_names(self, messages):
        return list(json.loads(messages[1]["content"])["ledger_context"])

    def test_truncated_chunk_is_halved_and_recovered(self):
        half = F6_BATCH_LEDGERS // 2
        other_half = F6_BATCH_LEDGERS - half
        total = F6_BATCH_LEDGERS * 2 + 5
        ledgers = {f"Ledger {index}": "" for index in range(total)}
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            chunk = self._chunk_names(messages)
            calls.append(chunk)
            if len(chunk) > half:
                raise self._truncated()
            validate_response(_suggestion_response(chunk))
            return AIResponse("", "fake", 0, 900, "stop")

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            suggestions = suggest_head_mappings(
                ledgers, entity_type="company_schedule_iii", **IDENTITY
            )
        self.assertEqual(
            [len(chunk) for chunk in calls],
            [F6_BATCH_LEDGERS, half, other_half, F6_BATCH_LEDGERS, half, other_half, 5],
        )
        self.assertEqual([suggestion.ledger_name for suggestion in suggestions], list(ledgers))
        self.assertTrue(all(suggestion.head for suggestion in suggestions))
        self.assertEqual(len(suggestions), total)

    def test_max_tokens_finish_reason_is_also_split(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            chunk = self._chunk_names(messages)
            calls.append(len(chunk))
            if len(chunk) > 1:
                raise self._truncated(finish_reason="max_tokens", output_tokens=64)
            validate_response(_suggestion_response(chunk))
            return AIResponse("", "fake", 0, 20, "stop")

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            (first, second) = suggest_head_mappings(
                {"Alpha": "", "Beta": ""}, entity_type="company_schedule_iii", **IDENTITY
            )
        self.assertEqual(calls, [2, 1, 1])
        self.assertEqual((first.ledger_name, second.ledger_name), ("Alpha", "Beta"))

    def test_exhausted_cap_without_finish_reason_is_split(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            chunk = self._chunk_names(messages)
            calls.append(len(chunk))
            if len(chunk) > 1:
                raise self._truncated(finish_reason=None)
            validate_response(_suggestion_response(chunk))
            return AIResponse("", "fake", 0, 20, None)

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            suggestions = suggest_head_mappings(
                {"Alpha": "", "Beta": ""}, entity_type="company_schedule_iii", **IDENTITY
            )
        self.assertEqual(calls, [2, 1, 1])
        self.assertEqual(len(suggestions), 2)

    def test_missing_ledger_names_are_topped_up(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            chunk = self._chunk_names(messages)
            calls.append(chunk)
            if len(chunk) == 3:
                validate_response(_suggestion_response(chunk[:2]))
            else:
                validate_response(_suggestion_response(chunk))
            return AIResponse("", "fake", 0, 200, "stop")

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            suggestions = suggest_head_mappings(
                {"Alpha": "", "Beta": "", "Gamma": ""},
                entity_type="company_schedule_iii",
                **IDENTITY,
            )
        self.assertEqual([len(chunk) for chunk in calls], [3, 1])
        self.assertEqual(calls[1], ["Gamma"])
        self.assertEqual([suggestion.ledger_name for suggestion in suggestions], ["Alpha", "Beta", "Gamma"])
        self.assertTrue(all(suggestion.head for suggestion in suggestions))

    def test_top_up_still_missing_fails_closed(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            chunk = self._chunk_names(messages)
            calls.append(chunk)
            if len(chunk) == 3:
                validate_response(_suggestion_response(chunk[:2]))
            else:
                validate_response("{}")
            return AIResponse("", "fake", 0, 200, "stop")

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            with self.assertRaisesRegex(ValueError, "each input ledger name exactly once"):
                suggest_head_mappings(
                    {"Alpha": "", "Beta": "", "Gamma": ""},
                    entity_type="company_schedule_iii",
                    **IDENTITY,
                )
        self.assertEqual([len(chunk) for chunk in calls], [3, 1])

    def test_invalid_present_row_blocks_top_up(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            chunk = self._chunk_names(messages)
            calls.append(chunk)
            response = json.loads(_suggestion_response(chunk[:2]))
            response[chunk[0]]["head"] = "Invented Head"
            validate_response(json.dumps(response))
            return AIResponse("", "fake", 0, 200, "stop")

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            with self.assertRaisesRegex(ValueError, "unapproved head"):
                suggest_head_mappings(
                    {"Alpha": "", "Beta": "", "Gamma": ""},
                    entity_type="company_schedule_iii",
                    **IDENTITY,
                )
        self.assertEqual([len(chunk) for chunk in calls], [3])

    def test_completed_rejection_is_not_split(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            calls.append(len(self._chunk_names(messages)))
            exc = ValueError("F6 returned unapproved head 'Invented' for 'Ledger 0' (company_schedule_iii)")
            exc.ai_response = AIResponse("{}", "fake", 0, 300, "stop")
            raise exc

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            with self.assertRaisesRegex(ValueError, "unapproved head"):
                suggest_head_mappings(
                    {f"Ledger {index}": "" for index in range(F6_BATCH_LEDGERS + 5)},
                    entity_type="company_schedule_iii",
                    **IDENTITY,
                )
        self.assertEqual(calls, [F6_BATCH_LEDGERS])

    def test_single_ledger_truncation_fails_closed(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            calls.append(self._chunk_names(messages))
            raise self._truncated()

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            with self.assertRaisesRegex(ValueError, "JSON object"):
                suggest_head_mappings(
                    {"Misc Balance": ""}, entity_type="company_schedule_iii", **IDENTITY
                )
        self.assertEqual([len(chunk) for chunk in calls], [1])

    def test_validation_failure_without_completion_is_not_split(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            calls.append(len(self._chunk_names(messages)))
            raise ValueError("F6 response must be a JSON object")

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            with self.assertRaisesRegex(ValueError, "JSON object"):
                suggest_head_mappings(
                    {f"Ledger {index}": "" for index in range(F6_BATCH_LEDGERS + 5)},
                    entity_type="company_schedule_iii",
                    **IDENTITY,
                )
        self.assertEqual(calls, [F6_BATCH_LEDGERS])

    def test_tolerant_key_matching_avoids_top_up_on_dash_or_spacing_drift(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            calls.append(self._chunk_names(messages))
            drifted = {
                "Profession Tax - Employees": {
                    "head": "Expenses", "sub_head": "General", "confidence": "0.90", "rationale": "Staff tax expense",
                },
                "Solid Waste Management": {
                    "head": "Expenses", "sub_head": "General", "confidence": "0.88", "rationale": "Civic maintenance expense",
                },
            }
            validate_response(json.dumps(drifted))
            return AIResponse("", "fake", 0, 120, "stop")

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            suggestions = suggest_head_mappings(
                {"Profession Tax – Employees": "", "Solid Waste Management -": ""},
                entity_type="company_schedule_iii",
                **IDENTITY,
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            [s.ledger_name for s in suggestions],
            ["Profession Tax – Employees", "Solid Waste Management -"],
        )

    def test_top_up_rounds_are_capped(self):
        calls = []

        def fake(messages, *, validate_response=None, **kwargs):
            chunk = self._chunk_names(messages)
            calls.append(chunk)
            validate_response(_suggestion_response(chunk[:1]))
            return AIResponse("", "fake", 0, 100, "stop")

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            with self.assertRaisesRegex(ValueError, "each input ledger name exactly once"):
                suggest_head_mappings(
                    {f"Alpha {i}": "" for i in range(5)},
                    entity_type="company_schedule_iii",
                    **IDENTITY,
                )
        self.assertEqual([len(c) for c in calls], [5, 4, 3])

    def test_compact_ledger_context_strips_zero_side_noise(self):
        captured = {}

        def fake(messages, *, validate_response=None, **kwargs):
            captured["ctx"] = json.loads(messages[1]["content"])["ledger_context"]
            validate_response(_suggestion_response(list(captured["ctx"])))
            return AIResponse("", "fake", 0, 100, "stop")

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            suggest_head_mappings(
                {
                    "Property Tax": "CY debit 0.00, credit 1005984.00",
                    "Office Upkeep": "CY debit 4200, credit 0",
                    "Custom Note": "credit",
                },
                entity_type="company_schedule_iii",
                **IDENTITY,
            )
        self.assertEqual(
            captured["ctx"],
            {
                "Property Tax": "Credit 1005984.00",
                "Office Upkeep": "Debit 4200",
                "Custom Note": "credit",
            },
        )


class F6PurposeTests(unittest.TestCase):
    def test_purpose_call_caps_output_tokens(self):
        captured = {}

        def fake(messages, *, validate_response=None, **kwargs):
            captured.update(kwargs)
            validate_response(
                json.dumps({"purpose": "Accrue the March electricity charge in its period."})
            )
            return AIResponse("", "fake", 0, 0)

        with patch("src.ai.balance_sheet.call_ai", side_effect=fake):
            purpose = draft_adjustment_purpose(
                "March electricity was consumed and is unpaid.", **IDENTITY
            )
        self.assertEqual(
            purpose.purpose, "Accrue the March electricity charge in its period."
        )
        self.assertEqual(captured["max_output_tokens"], F6_PURPOSE_MAX_OUTPUT_TOKENS)


if __name__ == "__main__":
    unittest.main()
