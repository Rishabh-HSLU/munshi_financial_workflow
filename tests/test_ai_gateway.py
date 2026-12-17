import io
import json
import os
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

from src.ai import AIGatewayError, UsageRecord, call_ai, decode_json_response, suggest_head_mappings
from src.ai.gateway import (
    _raw_preview,
    decode_json_response as gateway_decode_json_response,
    parse_choice_probabilities,
    rejected_completion,
    use_call_policy,
)


class _RecordingPolicy:
    """Minimal CallPolicy that records reservations and settlements."""

    mock = False
    max_output_tokens = 4096

    def __init__(self):
        self.before = 0
        self.settled = []

    def observe_response(self, feature, content):
        return None

    def mock_response(self, feature):
        return "{}"

    def before_request(self, model, input_rate, output_rate, exchange_rate):
        self.before += 1

    def after_request(self, cost):
        self.settled.append(cost)


def _live_f6_env():
    return {"AI_PROVIDER": "live", "AI_BASE_URL": "https://example.invalid/v1",
            "AI_API_KEY": "test-key", "AI_MODEL_F6": "command-a-plus-05-2026"}


class ChoiceProbabilityTests(unittest.TestCase):
    def test_valid_answer_returns_exact_ranked_pairs(self):
        answer = {
            "type": "choice",
            "choice": "llp",
            "probabilities": {"company_schedule_iii": "0.10", "llp": 0.80, "npo": 0.10},
            "confidence": 0.80,
        }
        self.assertEqual(
            parse_choice_probabilities(answer, {"company_schedule_iii", "llp", "npo"}),
            [("llp", Decimal("0.8")), ("company_schedule_iii", Decimal("0.1")), ("npo", Decimal("0.1"))],
        )

    def test_key_set_must_match_exactly(self):
        answer = {"type": "choice", "probabilities": {"a": 0.5, "b": 0.5}}
        self.assertIsNone(parse_choice_probabilities(answer, {"a"}))
        self.assertIsNone(parse_choice_probabilities(answer, {"a", "b", "c"}))

    def test_probabilities_must_be_decimal_in_unit_interval(self):
        for value in (-0.01, 1.01, "high", True, None):
            with self.subTest(value=value):
                answer = {"type": "choice", "probabilities": {"a": value, "b": 0.5}}
                self.assertIsNone(parse_choice_probabilities(answer, {"a", "b"}))

    def test_sum_and_confidence_tolerances_fail_closed(self):
        self.assertIsNone(parse_choice_probabilities(
            {"type": "choice", "probabilities": {"a": 0.60, "b": 0.30}}, {"a", "b"}))
        self.assertIsNone(parse_choice_probabilities(
            {"type": "choice", "probabilities": {"a": 0.80, "b": 0.20}, "confidence": 0.50},
            {"a", "b"},
        ))
        self.assertIsNotNone(parse_choice_probabilities(
            {"type": "choice", "probabilities": {"a": 0.80, "b": 0.19}, "confidence": 0.81},
            {"a", "b"},
        ))

    def test_non_choice_answers_are_rejected(self):
        for answer in (None, {}, {"type": "score", "probabilities": {"a": 1.0}}):
            with self.subTest(answer=answer):
                self.assertIsNone(parse_choice_probabilities(answer, {"a"}))


class AIGatewayTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.ledger = Path(self.temporary.name) / "usage.jsonl"
        self.env = patch.dict(os.environ, {
            "AI_USAGE_LEDGER": str(self.ledger), "AI_PROVIDER": "mock",
            "AI_MODEL": "offline-test", "USD_TO_INR_RATE": "85.00",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

    def records(self):
        return [json.loads(line) for line in self.ledger.read_text(encoding="utf-8").splitlines()]

    def test_mock_call_has_exact_success_record(self):
        result = call_ai([], user_id="u-1", source_doc_id="doc-1", feature="mapping")
        self.assertEqual(result.model_name, "offline-test")
        self.assertEqual(result.finish_reason, "stop")
        row = self.records()[0]
        self.assertEqual(row["status"], "success")
        self.assertEqual(Decimal(row["raw_usd_cost"]), Decimal("0"))
        self.assertEqual(Decimal(row["inr_cost"]), Decimal("0"))

    def test_broken_responses_use_typed_provider_errors(self):
        from http.client import IncompleteRead

        from src.ai.table_ocr import TableOCRError, _http_json

        os.environ.update(_live_f6_env())
        for error in (TimeoutError("timeout"), ConnectionResetError("reset"), IncompleteRead(b"partial")):
            with self.subTest(error=type(error)), patch("urllib.request.urlopen", side_effect=error):
                with self.assertRaises(AIGatewayError):
                    call_ai([], user_id="u", source_doc_id="d", feature="F6")
                with self.assertRaises(TableOCRError):
                    _http_json("https://example.invalid", method="GET", headers={})
        self.assertEqual(len(self.records()), 3)

    def test_live_completion_exposes_finish_reason(self):
        os.environ.update(_live_f6_env())
        completion = {
            "model": "provider-model",
            "choices": [{"message": {"content": "{}"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 4096},
        }

        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps(completion).encode()

        with patch("src.ai.gateway.urllib.request.urlopen", return_value=Response()):
            result = call_ai([], user_id="u", source_doc_id="d", feature="F6", max_output_tokens=4096)
        self.assertEqual(result.finish_reason, "length")

    def test_validation_rejection_carries_the_rejected_completion(self):
        os.environ.update(_live_f6_env())
        completion = {
            "model": "provider-model",
            "choices": [{
                "message": {"content": "We need to draft Balance Sheet mappings..."},
                "finish_reason": "length",
            }],
            "usage": {"prompt_tokens": 1135, "completion_tokens": 4096},
        }

        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps(completion).encode()

        def reject(_content):
            raise ValueError("F6 response must be a JSON object")

        with patch("src.ai.gateway.urllib.request.urlopen", return_value=Response()):
            with self.assertRaisesRegex(ValueError, "must be a JSON object") as ctx:
                call_ai([], user_id="u", source_doc_id="d", feature="F6",
                        validate_response=reject, max_output_tokens=4096)
        rejected = rejected_completion(ctx.exception)
        self.assertIsNotNone(rejected)
        self.assertEqual((rejected.finish_reason, rejected.output_tokens), ("length", 4096))
        self.assertEqual(self.records()[0]["status"], "failure")
        self.assertIsNone(rejected_completion(ValueError("unrelated failure")))

    def test_missing_user_is_rejected_and_failure_is_logged(self):
        with self.assertRaisesRegex(ValueError, "user_id is required"):
            call_ai([], user_id=None, source_doc_id="doc-2", feature="mapping")
        row = self.records()[0]
        self.assertEqual((row["user_id"], row["status"]), ("(missing)", "failure"))

    def test_live_missing_exchange_rate_fails_and_logs(self):
        os.environ["AI_PROVIDER"] = "live"
        os.environ.pop("USD_TO_INR_RATE", None)
        with self.assertRaisesRegex(AIGatewayError, "USD_TO_INR_RATE is required"):
            call_ai([], user_id="system", source_doc_id="backtest", feature="backtest")
        self.assertEqual(self.records()[0]["status"], "failure")

    def test_usage_record_rejects_float_cost(self):
        with self.assertRaises(ValueError):
            UsageRecord("u", "d", "f", "m", 0, 0, 0.0, Decimal("0"), "success")

    def test_mapping_accepts_prose_wrapped_json(self):
        row = {"head": "Cash and cash equivalents", "confidence": "0.80", "rationale": 'See note "[1]".'}
        content = f"[Draft] Proposed mappings follow. {json.dumps({'Cash': row})} End of draft."
        with patch.dict(os.environ, AI_MOCK_RESPONSE=content):
            (suggestion,) = suggest_head_mappings(
                {"Cash": ""}, entity_type="company_schedule_iii", user_id="u", source_doc_id="d",
            )
        self.assertEqual(suggestion.rationale, row["rationale"])
        self.assertFalse(suggestion.requires_review)

    def test_profit_head_validation(self):
        identity = {"entity_type": "proprietorship", "user_id": "u", "source_doc_id": "d"}
        for head, sub_head in (("Revenue", "Trading"), ("Expenses", "Trading"),
                               ("Revenue", "General"), ("Expenses", "General")):
            row = {"head": head, "sub_head": sub_head, "confidence": "0.90", "rationale": "Evidence"}
            with self.subTest(head=head, sub_head=sub_head), patch.dict(os.environ, AI_MOCK_RESPONSE=json.dumps({"Item": row})):
                (suggestion,) = suggest_head_mappings({"Item": ""}, **identity)
                self.assertEqual((suggestion.head, suggestion.sub_head), (head, sub_head))
        for head, sub_head, error in (("Revenue", "Other", "invalid profit sub_head"),
                                      ("Unknown", "General", "unapproved head")):
            row = {"head": head, "sub_head": sub_head, "confidence": "0.9", "rationale": "Evidence"}
            with self.subTest(head=head), patch.dict(os.environ, AI_MOCK_RESPONSE=json.dumps({"Item": row})):
                with self.assertRaisesRegex(ValueError, error):
                    suggest_head_mappings({"Item": ""}, **identity)

    def test_mapping_array_uses_strict_taxonomy_and_confidence_validation(self):
        row = {"ledger_name": "Cash", "head": "Cash and cash equivalents",
               "confidence": "0.799999999999999999", "rationale": "Check the bank statement."}
        identity = {"entity_type": "company_schedule_iii", "user_id": "u", "source_doc_id": "d"}
        with patch.dict(os.environ, AI_MOCK_RESPONSE=json.dumps([row])):
            (suggestion,) = suggest_head_mappings({"Cash": ""}, **identity)
        self.assertEqual(suggestion.confidence, Decimal(row["confidence"]))
        self.assertTrue(suggestion.requires_review)

        for response, error in (
            ([dict(row, head="Invented head")], "unapproved head"),
            ([dict(row, confidence=0.95)], "must be a decimal string"),
            ([row, row], "duplicate ledger name"),
            ([dict(row, ledger_name="Bank")], "each input ledger name exactly once"),
        ):
            with self.subTest(error=error), patch.dict(os.environ, AI_MOCK_RESPONSE=json.dumps(response)):
                with self.assertRaisesRegex(ValueError, error):
                    suggest_head_mappings({"Cash": ""}, **identity)

    def test_live_call_cost_is_decimal_and_logged(self):
        os.environ["AI_PROVIDER"] = "live"
        os.environ["AI_BASE_URL"] = "https://example.invalid/v1"
        os.environ["AI_API_KEY"] = "test-key"
        os.environ["AI_MODEL"] = "configured-model"
        completion = {
            "model": "provider-model", "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50},
        }
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps(completion).encode()
        with patch("src.ai.gateway.urllib.request.urlopen", return_value=Response()) as request:
            call_ai([], user_id="u", source_doc_id="d", feature="f",
                    input_usd_per_1k=Decimal("0.01"), output_usd_per_1k=Decimal("0.02"),
                    response_format={"type": "json_object"})
        self.assertEqual(request.call_args.kwargs["timeout"], 120)
        self.assertEqual(json.loads(request.call_args.args[0].data)["response_format"], {"type": "json_object"})
        row = self.records()[0]
        self.assertEqual(Decimal(row["raw_usd_cost"]), Decimal("0.002"))
        self.assertEqual(Decimal(row["inr_cost"]), Decimal("0.17000"))

    def test_explicit_output_cap_is_sent_to_provider(self):
        os.environ.update(_live_f6_env())
        completion = {"model": "provider-model", "choices": [{"message": {"content": "{}"}}],
                      "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps(completion).encode()

        with patch("src.ai.gateway.urllib.request.urlopen", return_value=Response()) as request:
            call_ai([], user_id="u", source_doc_id="d", feature="F6", max_output_tokens=1234)
        self.assertEqual(json.loads(request.call_args.args[0].data)["max_tokens"], 1234)

    def test_invalid_output_cap_is_rejected_and_logged(self):
        for invalid in (0, -1, True, "4096", 1.5):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "max_output_tokens"):
                call_ai([], user_id="u", source_doc_id="d", feature="mapping", max_output_tokens=invalid)
        self.assertEqual([row["status"] for row in self.records()], ["failure"] * 5)

    def test_policy_bounds_requested_output_cap(self):
        os.environ.update(_live_f6_env())
        completion = {"choices": [{"message": {"content": "{}"}}],
                      "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps(completion).encode()

        policy = _RecordingPolicy()
        with use_call_policy(policy), patch("src.ai.gateway.urllib.request.urlopen", return_value=Response()) as request:
            call_ai([], user_id="u", source_doc_id="d", feature="F6", max_output_tokens=8192)
        self.assertEqual(json.loads(request.call_args.args[0].data)["max_tokens"], 4096)
        self.assertEqual(policy.before, 1)

    def test_http_error_books_partial_provider_usage(self):
        os.environ.update(_live_f6_env())
        body = json.dumps({"message": "upstream timeout",
                           "usage": {"prompt_tokens": 100, "completion_tokens": 50}}).encode()
        error = urllib.error.HTTPError("https://example.invalid/v1/chat/completions", 504,
                                       "Gateway Timeout", {}, io.BytesIO(body))
        policy = _RecordingPolicy()
        with use_call_policy(policy), patch("src.ai.gateway.urllib.request.urlopen", side_effect=error):
            with self.assertRaisesRegex(AIGatewayError, "HTTP 504"):
                call_ai([], user_id="u", source_doc_id="d", feature="F6", max_output_tokens=512)
        row = self.records()[0]
        self.assertEqual(row["status"], "failure")
        self.assertEqual((row["input_tokens"], row["output_tokens"]), (100, 50))
        self.assertEqual(Decimal(row["raw_usd_cost"]), Decimal("0.00075"))
        self.assertEqual(Decimal(row["inr_cost"]), Decimal("0.06375"))
        self.assertEqual(policy.settled, [Decimal("0.06375")])

    def test_timeout_books_no_usage_and_settles_reservation(self):
        os.environ.update(_live_f6_env())
        policy = _RecordingPolicy()
        with use_call_policy(policy), patch("src.ai.gateway.urllib.request.urlopen",
                                            side_effect=TimeoutError("The read operation timed out")):
            with self.assertRaisesRegex(AIGatewayError, "read operation timed out"):
                call_ai([], user_id="u", source_doc_id="d", feature="F6", max_output_tokens=512)
        row = self.records()[0]
        self.assertEqual(row["status"], "failure")
        self.assertEqual((row["input_tokens"], row["output_tokens"]), (0, 0))
        self.assertEqual(Decimal(row["inr_cost"]), Decimal("0"))
        self.assertEqual(policy.settled, [None])

    def test_decode_json_response_parse_errors_include_truncated_preview_and_redact_secrets(self):
        self.assertIs(decode_json_response, gateway_decode_json_response)

        secret = "cohere-live-secret-987654"
        prose = (
            f"  Sorry,\n\tcannot   parse   with   Bearer {secret}   "
            + ("x" * 260)
            + " TAIL_SHOULD_TRUNCATE"
        )
        with patch.dict(os.environ, {"AI_API_KEY": secret}):
            with self.assertRaises(json.JSONDecodeError) as ctx:
                decode_json_response(prose)
        message = str(ctx.exception)
        self.assertIn("raw_type=str", message)
        self.assertIn("raw_preview=", message)
        self.assertNotIn(secret, message)
        self.assertNotIn("TAIL_SHOULD_TRUNCATE", message)
        self.assertIn("[REDACTED]", message)
        preview = _raw_preview(prose)
        self.assertEqual(len(preview), 200)
        self.assertTrue(preview.endswith("..."))
        self.assertNotIn("\n", preview)
        self.assertNotIn("\t", preview)

        truncated_json = '{"Cash": {\n  "head": "' + ("A" * 250)
        with self.assertRaises(json.JSONDecodeError) as truncated_ctx:
            decode_json_response(truncated_json)
        self.assertIn("raw_type=str", str(truncated_ctx.exception))
        self.assertIn("raw_preview=", str(truncated_ctx.exception))
        self.assertNotIn("A" * 210, str(truncated_ctx.exception))

        with self.assertRaises(json.JSONDecodeError) as non_str_ctx:
            decode_json_response(None)  # type: ignore[arg-type]
        self.assertIn("raw_type=NoneType", str(non_str_ctx.exception))
        self.assertIn("raw_preview='None'", str(non_str_ctx.exception))

        self.assertEqual(
            _raw_preview('{"rationale": "Cheque payable to bearer on demand", "api_key": "sk-secret12345678"}'),
            '{"rationale": "Cheque payable to bearer on demand", "api_key": "[REDACTED]"}',
        )

    def test_live_gateway_invalid_json_and_completion_include_raw_preview_without_secrets(self):
        os.environ.update(_live_f6_env())
        secret = "live-secret-key-98765"
        os.environ["AI_API_KEY"] = secret

        class HtmlResponse:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return (f"<html>\n  502 Bad Gateway {secret} " + ("z" * 260) + "</html>").encode()

        with patch("src.ai.gateway.urllib.request.urlopen", return_value=HtmlResponse()):
            with self.assertRaises(AIGatewayError) as html_ctx:
                call_ai([], user_id="u", source_doc_id="d", feature="F6", max_output_tokens=512)
        self.assertIn("raw_type=str", str(html_ctx.exception))
        self.assertIn("raw_preview=", str(html_ctx.exception))
        self.assertNotIn(secret, str(html_ctx.exception))
        self.assertNotIn("</html>", str(html_ctx.exception))

        bad_completion = {
            "choices": [{"message": {"content": [{"type": "text", "text": "x" * 250}]}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 5},
        }

        class JsonResponse:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return json.dumps(bad_completion).encode()

        with patch("src.ai.gateway.urllib.request.urlopen", return_value=JsonResponse()):
            with self.assertRaises(AIGatewayError) as comp_ctx:
                call_ai([], user_id="u", source_doc_id="d", feature="F6", max_output_tokens=512)
        self.assertIn("invalid chat completion", str(comp_ctx.exception))
        self.assertIn("raw_type=list", str(comp_ctx.exception))
        self.assertIn("raw_preview=", str(comp_ctx.exception))

    def test_http_error_surfaces_sanitized_snippet_and_retry_after_reading_body_once(self):
        os.environ.update(_live_f6_env())
        secret = "cohere-secret-token-xyz"
        os.environ["AI_API_KEY"] = secret
        payload = {
            "message": f"rate limited for Bearer {secret} " + ("x" * 260) + " TAIL_TRUNCATED",
            "usage": {"prompt_tokens": 25, "completion_tokens": 5},
        }
        body_bytes = json.dumps(payload).encode("utf-8")

        class SingleReadStream(io.BytesIO):
            def __init__(self, data: bytes) -> None:
                super().__init__(data)
                self.read_calls = 0

            def read(self, size: int | None = -1) -> bytes:
                self.read_calls += 1
                return super().read(size)

        stream = SingleReadStream(body_bytes)
        error = urllib.error.HTTPError(
            "https://example.invalid/v1/chat/completions",
            429,
            "Too Many Requests",
            {"retry-after": "17"},
            stream,
        )
        with patch("src.ai.gateway.urllib.request.urlopen", side_effect=error):
            with self.assertRaises(AIGatewayError) as ctx:
                call_ai([], user_id="u", source_doc_id="d", feature="F6", max_output_tokens=256)

        msg = str(ctx.exception)
        self.assertEqual(stream.read_calls, 1)
        self.assertIn("HTTP 429", msg)
        self.assertIn("Retry-After=17", msg)
        self.assertIn("detail=", msg)
        self.assertNotIn(secret, msg)
        self.assertNotIn("TAIL_TRUNCATED", msg)
        self.assertIn("[REDACTED]", msg)
        snippet = msg.split("detail=", 1)[1]
        self.assertLessEqual(len(snippet), 200)
        row = self.records()[0]
        self.assertEqual((row["input_tokens"], row["output_tokens"]), (25, 5))


if __name__ == "__main__":
    unittest.main()
