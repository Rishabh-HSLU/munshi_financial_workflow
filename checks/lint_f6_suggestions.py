#!/usr/bin/env python3
"""Exercise F6 and F12 with offline provider responses."""

from decimal import Decimal
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.ai import draft_adjustment_purpose, suggest_head_mappings
from src.schema import approved_heads


IDENTITY = {"user_id": "sensor-ca", "source_doc_id": "sensor-tb"}
COMPANY = "company_schedule_iii"
MONEY_HEAD = "Cash and cash equivalents"


def mapping(head, confidence, rationale):
    return {"head": head, "confidence": confidence, "rationale": rationale}


def suggestions(entity_type, response):
    with patch.dict(os.environ, AI_MOCK_RESPONSE=json.dumps(response)):
        return suggest_head_mappings(dict.fromkeys(response, ""), entity_type=entity_type, **IDENTITY)


def check_success_and_review():
    for entity, capital_head in (
        (COMPANY, "Share capital"),
        ("partnership", "Partners' capital accounts"),
        ("proprietorship", "Proprietor's capital"),
    ):
        (capital,) = suggestions(entity, {
            "Capital": mapping(capital_head, "0.80", "Records funds contributed by owners."),
        })
        assert capital.head == capital_head and capital.head in approved_heads(entity), (
            "Use each entity's shared canonical taxonomy to validate F6 heads"
        )
        assert type(capital.confidence) is Decimal and capital.confidence == Decimal("0.80")
        assert capital.source == "ai_suggested" and capital.rationale and not capital.requires_review, (
            "Keep exact confidence, tag the suggestion and accept 0.80 at the review threshold"
        )

    purpose_text = "Accrue March electricity charges in the period in which the supply was consumed."
    with patch.dict(os.environ, AI_MOCK_RESPONSE=json.dumps({"purpose": purpose_text})):
        purpose = draft_adjustment_purpose("March electricity charges were incurred and are unpaid.", **IDENTITY)
    assert purpose.purpose == purpose_text and purpose.source == "ai_suggested", (
        "Return a non-empty, AI-tagged draft purpose"
    )

    low, ambiguous = suggestions(COMPANY, {
        "ABC A/c": mapping("Trade receivables", "0.799999999999999999", "Check ABC's invoices."),
        "Deposits": mapping(None, "0.95", "Obtain the maturity and counterparty details."),
    })
    assert low.requires_review and low.head == "Trade receivables" and low.rationale, (
        "Flag confidence below 0.80 for CA review and retain the candidate and rationale"
    )
    assert ambiguous.requires_review and ambiguous.head is None, (
        "Always require CA review when F6 abstains, even with a high score"
    )


def check_override_preservation():
    # The caller owns overrides and stores returned drafts in a separate collection.
    override = {"source": "human_override", "head": "Other current assets", "reason": "CA reviewed bank terms."}
    human_overrides = {"Term deposit": override}
    original = json.dumps(human_overrides)
    ai_suggestions = suggestions(COMPANY, {
        "Term deposit": mapping(MONEY_HEAD, "0.91", "The label suggests a bank deposit."),
    })
    assert ai_suggestions[0].head == MONEY_HEAD and ai_suggestions[0].source == "ai_suggested"
    assert json.dumps(human_overrides) == original and human_overrides["Term deposit"] is override, (
        "Keep F6 drafts separate from existing human overrides, even on conflicting ledgers"
    )


def check_billed_rejection():
    # As in the F12 sensor, substitute a billed completion at the HTTP boundary.
    invented = "Invented Head"
    response = {"Cash": mapping(invented, "0.99", "Test unapproved taxonomy value.")}
    envelope = {
        "model": "provider-model-alias",
        "choices": [{"message": {"content": json.dumps(response)}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }
    with patch.dict(os.environ, AI_PROVIDER="live", AI_BASE_URL="https://example.invalid/v1",
                    AI_API_KEY="offline-sensor", AI_MODEL_F6="command-a-plus-05-2026"):
        with patch("urllib.request.urlopen", return_value=io.BytesIO(json.dumps(envelope).encode())) as request:
            try:
                suggest_head_mappings({"Cash": ""}, entity_type=COMPANY, **IDENTITY)
            except ValueError as exc:
                assert "unapproved head" in str(exc) and invented in str(exc), (
                    "Report the invented head explicitly when rejecting the F6 batch"
                )
            else:
                raise AssertionError("Reject AI-invented heads with the shared entity taxonomy")
            request.assert_called_once()


def main():
    with tempfile.TemporaryDirectory() as temporary:
        ledger = Path(temporary) / "usage.jsonl"
        env = dict(AI_PROVIDER="mock", AI_USAGE_LEDGER=str(ledger), AI_MODEL="shared-model",
                   AI_MODEL_F6="f6-sensor-model", USD_TO_INR_RATE="85.00")
        with patch.dict(os.environ, env), patch("urllib.request.urlopen", side_effect=AssertionError(
            "F6 sensors must use offline mock responses"
        )) as network:
            check_success_and_review()
            check_override_preservation()
            network.assert_not_called()
            check_billed_rejection()
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        assert len(rows) == 7, "Write one F12 record per F6 attempt"
        for row in rows:
            assert row["feature"] == "F6" and all(row[key] == value for key, value in IDENTITY.items()), (
                "Pass feature, user and source document identity through the F12 gateway"
            )
        assert all(row["model_name"] == "f6-sensor-model" and row["status"] == "success" for row in rows[:-1]), (
            "Resolve AI_MODEL_F6 over AI_MODEL for both successful hooks"
        )
        rejected = rows[-1]
        assert rejected["status"] == "failure" and rejected["model_name"] == "command-a-plus-05-2026"
        assert Decimal(rejected["raw_usd_cost"]) == Decimal("0.00075")
        assert Decimal(rejected["inr_cost"]) == Decimal("0.06375"), (
            "Keep the pre-validation billed cost when F6 rejects a hallucinated head"
        )
    print("F6 taxonomy, CA review, overrides and F12 usage sensors: OK")


if __name__ == "__main__":
    main()
