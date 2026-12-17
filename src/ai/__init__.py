"""Provider-agnostic AI gateway and deterministic usage accounting."""

from .balance_sheet import HeadSuggestion, PurposeSuggestion, draft_adjustment_purpose, suggest_head_mappings
from .gateway import (
    AIGatewayError, AIResponse, DECISIONS_MODEL, DecisionsResult, UsageRecord, active_call_policy, call_ai,
    call_decisions, decisions_enabled, decisions_spent_inr, parse_choice_probabilities, rejected_completion,
)
from .json_response import decode_json_response
from .table_ocr import (
    DATALAB_MONEY_FIELDS, DATALAB_PAGE_SCHEMA, DatalabEmptyError, TableOCRError, extract_datalab_pdf, parse_pdf_tables, table_ocr_enabled,
)

__all__ = [
    "AIGatewayError", "AIResponse", "UsageRecord", "active_call_policy", "call_ai", "decode_json_response",
    "rejected_completion", "DECISIONS_MODEL", "DecisionsResult", "call_decisions", "decisions_enabled",
    "decisions_spent_inr", "parse_choice_probabilities",
    "HeadSuggestion", "PurposeSuggestion", "draft_adjustment_purpose", "suggest_head_mappings",
    "TableOCRError", "parse_pdf_tables", "table_ocr_enabled",
    "DATALAB_MONEY_FIELDS", "DATALAB_PAGE_SCHEMA", "DatalabEmptyError", "extract_datalab_pdf",
]
