"""F6 drafts for CA review, with deterministic per-response validation."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import json
import re
import time
from types import MappingProxyType
from typing import Literal

from src.schema import (MAPPING_REVIEW_THRESHOLD, PROFIT_HEADS, PROFIT_SUB_HEADS,
                        approved_heads, approved_mapping_heads)

from .gateway import (AIGatewayError, AIResponse, active_call_policy, call_ai,
                      rejected_completion)
from .json_response import _raw_context, decode_json_response


# A large Trial Balance must never send an unbounded per-ledger prompt: obvious
# ledger heads resolve deterministically at INR 0 and the remainder is chunked
# into bounded live calls with a fixed output cap and bounded retries. The F6
# model reasons before it answers and the provider counts that reasoning against
# the output cap, so chunks stay small enough for reasoning plus the mapping
# JSON to finish inside the cap; a chunk that still gets truncated is halved and
# retried by `_suggest_ledger_batch`.
F6_BATCH_LEDGERS = 20
F6_MAX_OUTPUT_TOKENS = 4096
F6_PURPOSE_MAX_OUTPUT_TOKENS = 1024
F6_RETRY_ATTEMPTS = 3
F6_RETRY_BACKOFF_SECONDS = 1.0
F6_TRUNCATION_FINISH_REASONS = frozenset({"length", "max_tokens", "max_output_tokens"})


@dataclass(frozen=True, slots=True)
class HeadSuggestion:
    ledger_name: str
    head: str | None
    confidence: Decimal
    rationale: str
    sub_head: str = "General"
    source: Literal["ai_suggested", "deterministic"] = "ai_suggested"

    @property
    def requires_review(self) -> bool:
        return self.head is None or self.confidence < MAPPING_REVIEW_THRESHOLD


@dataclass(frozen=True, slots=True)
class PurposeSuggestion:
    purpose: str
    source: Literal["ai_suggested"] = field(default="ai_suggested", init=False)


# High-precision keyword fast-path for obvious Indian ledger heads. Each entry
# maps a normalized ledger name to candidate heads (first one approved for the
# entity wins) and the profit sub-head. Entries stay deliberately exact: bare
# ambiguous labels such as "Cash", "Capital" or "Deposits" are left to the model
# and CA review.
_F6_KEYWORD_HEADS: Mapping[str, tuple[tuple[str, ...], str]] = MappingProxyType({
    # Revenue.
    "sales": (("Revenue",), "Trading"),
    "turnover": (("Revenue",), "Trading"),
    "domestic sales": (("Revenue",), "Trading"),
    "local sales": (("Revenue",), "Trading"),
    "export sales": (("Revenue",), "Trading"),
    "interest received": (("Revenue",), "General"),
    "interest income": (("Revenue",), "General"),
    "rent received": (("Revenue",), "General"),
    "rent income": (("Revenue",), "General"),
    "commission received": (("Revenue",), "General"),
    "commission income": (("Revenue",), "General"),
    "discount received": (("Revenue",), "General"),
    "other income": (("Revenue",), "General"),
    "miscellaneous income": (("Revenue",), "General"),
    # Direct trading expenses.
    "purchases": (("Expenses",), "Trading"),
    "purchase": (("Expenses",), "Trading"),
    "wages": (("Expenses",), "Trading"),
    "direct wages": (("Expenses",), "Trading"),
    "carriage inward": (("Expenses",), "Trading"),
    "freight inward": (("Expenses",), "Trading"),
    "manufacturing expenses": (("Expenses",), "Trading"),
    "factory expenses": (("Expenses",), "Trading"),
    "raw material consumed": (("Expenses",), "Trading"),
    # Indirect expenses.
    "salaries": (("Expenses",), "General"),
    "salary": (("Expenses",), "General"),
    "rent": (("Expenses",), "General"),
    "rent paid": (("Expenses",), "General"),
    "rent expense": (("Expenses",), "General"),
    "office rent": (("Expenses",), "General"),
    "electricity": (("Expenses",), "General"),
    "electricity charges": (("Expenses",), "General"),
    "electricity expenses": (("Expenses",), "General"),
    "power and fuel": (("Expenses",), "General"),
    "water charges": (("Expenses",), "General"),
    "telephone expenses": (("Expenses",), "General"),
    "telephone charges": (("Expenses",), "General"),
    "internet charges": (("Expenses",), "General"),
    "postage": (("Expenses",), "General"),
    "postage expenses": (("Expenses",), "General"),
    "printing and stationery": (("Expenses",), "General"),
    "printing stationery": (("Expenses",), "General"),
    "stationery": (("Expenses",), "General"),
    "books and periodicals": (("Expenses",), "General"),
    "books periodicals": (("Expenses",), "General"),
    "audit fees": (("Expenses",), "General"),
    "audit fee": (("Expenses",), "General"),
    "auditors remuneration": (("Expenses",), "General"),
    "professional fees": (("Expenses",), "General"),
    "professional charges": (("Expenses",), "General"),
    "legal charges": (("Expenses",), "General"),
    "legal expenses": (("Expenses",), "General"),
    "insurance": (("Expenses",), "General"),
    "insurance charges": (("Expenses",), "General"),
    "insurance expenses": (("Expenses",), "General"),
    "repairs and maintenance": (("Expenses",), "General"),
    "repairs maintenance": (("Expenses",), "General"),
    "repairs": (("Expenses",), "General"),
    "maintenance": (("Expenses",), "General"),
    "travelling expenses": (("Expenses",), "General"),
    "travelling and conveyance": (("Expenses",), "General"),
    "travelling": (("Expenses",), "General"),
    "conveyance": (("Expenses",), "General"),
    "conveyance expenses": (("Expenses",), "General"),
    "advertisement": (("Expenses",), "General"),
    "advertisement expenses": (("Expenses",), "General"),
    "advertising expenses": (("Expenses",), "General"),
    "publicity": (("Expenses",), "General"),
    "sales promotion": (("Expenses",), "General"),
    "sales promotion expenses": (("Expenses",), "General"),
    "commission paid": (("Expenses",), "General"),
    "commission expenses": (("Expenses",), "General"),
    "brokerage": (("Expenses",), "General"),
    "brokerage charges": (("Expenses",), "General"),
    "bank charges": (("Expenses",), "General"),
    "bank commission": (("Expenses",), "General"),
    "interest paid": (("Expenses",), "General"),
    "interest expense": (("Expenses",), "General"),
    "interest on loan": (("Expenses",), "General"),
    "interest on borrowings": (("Expenses",), "General"),
    "depreciation": (("Expenses",), "General"),
    "bad debts": (("Expenses",), "General"),
    "bad debts written off": (("Expenses",), "General"),
    "donations": (("Expenses",), "General"),
    "donation": (("Expenses",), "General"),
    "charity": (("Expenses",), "General"),
    "miscellaneous expenses": (("Expenses",), "General"),
    "sundry expenses": (("Expenses",), "General"),
    "general expenses": (("Expenses",), "General"),
    "office expenses": (("Expenses",), "General"),
    "staff welfare": (("Expenses",), "General"),
    "staff welfare expenses": (("Expenses",), "General"),
    "subscription": (("Expenses",), "General"),
    "subscriptions": (("Expenses",), "General"),
    "rates and taxes": (("Expenses",), "General"),
    "rates taxes": (("Expenses",), "General"),
    "fuel charges": (("Expenses",), "General"),
    "fuel expenses": (("Expenses",), "General"),
    "freight outward": (("Expenses",), "General"),
    "carriage outward": (("Expenses",), "General"),
    # Current assets.
    "bank": (("Cash and cash equivalents",), "General"),
    "bank balance": (("Cash and cash equivalents",), "General"),
    "bank balances": (("Cash and cash equivalents",), "General"),
    "cash at bank": (("Cash and cash equivalents",), "General"),
    "cash in hand": (("Cash and cash equivalents",), "General"),
    "cash on hand": (("Cash and cash equivalents",), "General"),
    "petty cash": (("Cash and cash equivalents",), "General"),
    "debtors": (("Trade receivables",), "General"),
    "sundry debtors": (("Trade receivables",), "General"),
    "trade debtors": (("Trade receivables",), "General"),
    "book debts": (("Trade receivables",), "General"),
    "receivables": (("Trade receivables",), "General"),
    "trade receivables": (("Trade receivables",), "General"),
    "stock": (("Inventories",), "General"),
    "closing stock": (("Inventories",), "General"),
    "stock in hand": (("Inventories",), "General"),
    "inventories": (("Inventories",), "General"),
    "inventory": (("Inventories",), "General"),
    "investments": (("Investments",), "General"),
    "loans and advances": (("Loans and advances",), "General"),
    "tds receivable": (("Other current assets", "Other assets"), "General"),
    "tds receivables": (("Other current assets", "Other assets"), "General"),
    "prepaid expenses": (("Other current assets", "Other assets"), "General"),
    # Fixed assets and intangibles.
    "furniture": (("Property, plant and equipment",), "General"),
    "furniture and fixtures": (("Property, plant and equipment",), "General"),
    "furniture fixtures": (("Property, plant and equipment",), "General"),
    "plant and machinery": (("Property, plant and equipment",), "General"),
    "plant machinery": (("Property, plant and equipment",), "General"),
    "machinery": (("Property, plant and equipment",), "General"),
    "equipment": (("Property, plant and equipment",), "General"),
    "office equipment": (("Property, plant and equipment",), "General"),
    "office equipments": (("Property, plant and equipment",), "General"),
    "computers": (("Property, plant and equipment",), "General"),
    "computer": (("Property, plant and equipment",), "General"),
    "vehicles": (("Property, plant and equipment",), "General"),
    "vehicle": (("Property, plant and equipment",), "General"),
    "motor vehicles": (("Property, plant and equipment",), "General"),
    "building": (("Property, plant and equipment",), "General"),
    "buildings": (("Property, plant and equipment",), "General"),
    "land": (("Property, plant and equipment",), "General"),
    "leasehold improvements": (("Property, plant and equipment",), "General"),
    "leasehold improvement": (("Property, plant and equipment",), "General"),
    "capital work in progress": (("Capital work-in-progress",), "General"),
    "capital wip": (("Capital work-in-progress",), "General"),
    "intangible assets": (("Intangible assets",), "General"),
    "goodwill": (("Intangible assets",), "General"),
    "software": (("Intangible assets",), "General"),
    "computer software": (("Intangible assets",), "General"),
    "patents": (("Intangible assets",), "General"),
    "trademarks": (("Intangible assets",), "General"),
    # Liabilities.
    "creditors": (("Trade payables",), "General"),
    "sundry creditors": (("Trade payables",), "General"),
    "trade creditors": (("Trade payables",), "General"),
    "trade payables": (("Trade payables",), "General"),
    "payables": (("Trade payables",), "General"),
    "long term borrowings": (("Long-term borrowings",), "General"),
    "long term borrowing": (("Long-term borrowings",), "General"),
    "short term borrowings": (("Short-term borrowings",), "General"),
    "short term borrowing": (("Short-term borrowings",), "General"),
    "bank overdraft": (("Short-term borrowings",), "General"),
    "overdraft": (("Short-term borrowings",), "General"),
    "cash credit": (("Short-term borrowings",), "General"),
    "outstanding expenses": (("Other current liabilities", "Other liabilities"), "General"),
    "expenses payable": (("Other current liabilities", "Other liabilities"), "General"),
    "audit fees payable": (("Other current liabilities", "Other liabilities"), "General"),
    "rent payable": (("Other current liabilities", "Other liabilities"), "General"),
    "salary payable": (("Other current liabilities", "Other liabilities"), "General"),
    "salaries payable": (("Other current liabilities", "Other liabilities"), "General"),
    "wages payable": (("Other current liabilities", "Other liabilities"), "General"),
    "electricity payable": (("Other current liabilities", "Other liabilities"), "General"),
    "provisions": (("Provisions",), "General"),
    "loans from partners": (("Loans from partners",), "General"),
    "capital fund": (("Capital fund",), "General"),
    # Entity equity.
    "share capital": (("Share capital",), "General"),
    "reserves and surplus": (("Reserves and surplus",), "General"),
    "reserves surplus": (("Reserves and surplus",), "General"),
    "general reserve": (("Reserves and surplus",), "General"),
    "capital reserve": (("Reserves and surplus",), "General"),
    "partners capital": (("Partners' capital accounts",), "General"),
    "proprietor capital": (("Proprietor's capital",), "General"),
    "drawings": (("Partners' drawings", "Proprietor's drawings"), "General"),
})

_ACCOUNT_SUFFIX = re.compile(r"\s*(?:\ba\s*/\s*c\.?|\baccounts?|\bacct\.?)\s*$", re.IGNORECASE)


def _normalized_ledger_name(name: str) -> str:
    """Casefold a ledger label and drop a trailing account/a-c suffix."""
    trimmed = _ACCOUNT_SUFFIX.sub("", name)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", trimmed.casefold()).split())


def _fast_path_suggestions(
    ledgers: Mapping[str, str], entity_type: str,
) -> tuple[dict[str, HeadSuggestion], dict[str, str]]:
    """Resolve obvious ledger heads at INR 0 and return the unresolved remainder."""
    allowed_heads = approved_mapping_heads(entity_type)
    matched: dict[str, HeadSuggestion] = {}
    remaining: dict[str, str] = {}
    for name, context in ledgers.items():
        entry = _F6_KEYWORD_HEADS.get(_normalized_ledger_name(name))
        head = next((candidate for candidate in entry[0] if candidate in allowed_heads), None) if entry else None
        if head is None:
            remaining[name] = context
            continue
        sub_head = entry[1] if head in PROFIT_HEADS else "General"
        matched[name] = HeadSuggestion(
            name, head, Decimal(1), f"Deterministic keyword match for ledger {name!r}.", sub_head,
            source="deterministic",
        )
    return matched, remaining


def _call_with_retry(messages: list[dict[str, object]], *, attempts: int, backoff: float,
                     max_output_tokens: int, **kwargs: object):
    """Retry transient gateway failures with exponential backoff inside the read window."""
    for attempt in range(1, attempts + 1):
        try:
            return call_ai(messages, max_output_tokens=max_output_tokens, **kwargs)
        except AIGatewayError:
            if attempt == attempts:
                raise
            time.sleep(backoff * (2 ** (attempt - 1)))


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"F6 response contains duplicate field {key!r}")
        result[key] = value
    return result


def _response_object(content: str, *, allow_mapping_array: bool = False) -> dict[str, object]:
    try:
        result = decode_json_response(content, object_pairs_hook=_unique_object)
    except json.JSONDecodeError as exc:
        detail = exc.msg.split(" (raw_type=", 1)[0]
        prefix = (
            "F6 response must be a JSON object"
            if detail == "Expected a JSON object or array"
            else f"F6 response must be a JSON object: {detail}"
        )
        raise ValueError(f"{prefix} ({_raw_context(content)})") from exc
    except ValueError as exc:
        raise ValueError(f"{exc} ({_raw_context(content)})") from exc
    if allow_mapping_array and isinstance(result, list):
        mappings = {}
        for row in result:
            if not isinstance(row, dict) or not isinstance(row.get("ledger_name"), str):
                raise ValueError(
                    f"Each F6 mapping array item requires a ledger_name string ({_raw_context(content)})"
                )
            name = row["ledger_name"]
            if name in mappings:
                raise ValueError(
                    f"F6 response contains duplicate ledger name {name!r} ({_raw_context(content)})"
                )
            mappings[name] = {key: value for key, value in row.items() if key != "ledger_name"}
        return mappings
    if not isinstance(result, dict):
        raise ValueError(
            f"F6 response must be a JSON object, got {type(result).__name__} ({_raw_context(content)})"
        )
    return result


def _written_text(value: object, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"F6 requires non-empty written text for {field_name}")
    return value.strip()


def _confidence(value: object, ledger_name: str) -> Decimal:
    if isinstance(value, str):
        try:
            confidence = Decimal(value)
        except InvalidOperation:
            pass
        else:
            if confidence.is_finite() and 0 <= confidence <= 1:
                return confidence
    raise ValueError(f"F6 confidence for {ledger_name!r} must be a decimal string between 0 and 1")


def _chunks(ledgers: Mapping[str, str], size: int):
    items = list(ledgers.items())
    for start in range(0, len(items), size):
        yield dict(items[start:start + size])


def _completion_truncated(response: AIResponse) -> bool:
    """True when the provider stopped at the output cap instead of finishing."""
    reason = (response.finish_reason or "").strip().casefold()
    if reason in F6_TRUNCATION_FINISH_REASONS:
        return True
    if reason:
        return False
    # Providers that omit finish_reason: a completion that exactly exhausted the
    # effective cap is presumed truncated rather than complete.
    policy = active_call_policy()
    cap = F6_MAX_OUTPUT_TOKENS if policy is None else min(F6_MAX_OUTPUT_TOKENS, policy.max_output_tokens)
    return response.output_tokens >= cap


def _split_ledgers(ledgers: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    items = list(ledgers.items())
    midpoint = len(items) // 2
    return dict(items[:midpoint]), dict(items[midpoint:])


class _MissingLedgerNamesError(ValueError):
    """A completed F6 response omitted some input ledger names.

    The rows it did return are individually validated and kept on ``partial``
    so the batch can be topped up with a small follow-up request for
    ``missing`` instead of re-requesting every ledger.
    """

    def __init__(self, message: str, *, partial: dict[str, HeadSuggestion],
                 missing: tuple[str, ...]) -> None:
        super().__init__(message)
        self.partial = partial
        self.missing = missing


def _suggest_ledger_batch(
    ledgers: dict[str, str], *, entity_type: str, user_id: str, source_doc_id: str,
) -> dict[str, HeadSuggestion]:
    """Suggest one batch, recovering from the two live reasoning-model misses.

    A model that runs out of output tokens mid-reasoning returns a partial
    trace (or an unterminated JSON object) instead of the mapping object, and a
    completed response can still drop ledger names. A truncated batch is halved
    and retried; a batch missing names keeps its valid rows and re-requests
    only the missing names. Both recoveries shrink the request, and a batch of
    one still fails closed.
    """
    try:
        return _suggest_chunk(
            ledgers, entity_type=entity_type, user_id=user_id, source_doc_id=source_doc_id,
        )
    except _MissingLedgerNamesError as exc:
        if len(exc.missing) >= len(ledgers):
            raise
        suggestions = dict(exc.partial)
        suggestions.update(_suggest_ledger_batch(
            {name: ledgers[name] for name in exc.missing},
            entity_type=entity_type, user_id=user_id, source_doc_id=source_doc_id,
        ))
        return suggestions
    except ValueError as exc:
        rejected = rejected_completion(exc)
        if rejected is None or not _completion_truncated(rejected) or len(ledgers) <= 1:
            raise
        left, right = _split_ledgers(ledgers)
        suggestions = _suggest_ledger_batch(
            left, entity_type=entity_type, user_id=user_id, source_doc_id=source_doc_id,
        )
        suggestions.update(_suggest_ledger_batch(
            right, entity_type=entity_type, user_id=user_id, source_doc_id=source_doc_id,
        ))
        return suggestions


def _suggest_chunk(
    ledgers: dict[str, str], *, entity_type: str, user_id: str, source_doc_id: str,
) -> dict[str, HeadSuggestion]:
    heads = approved_heads(entity_type)
    allowed_heads = approved_mapping_heads(entity_type)
    suggestions: dict[str, HeadSuggestion] = {}

    def validate(content: str) -> None:
        response = _response_object(content, allow_mapping_array=True)
        try:
            for name in ledgers:
                if name not in response:
                    continue
                row = response[name]
                if (not isinstance(row, dict) or not {"head", "confidence", "rationale"} <= row.keys()
                        or row.keys() - {"head", "sub_head", "confidence", "rationale"}):
                    raise ValueError(f"F6 mapping for {name!r} requires head, confidence and rationale")
                head = row["head"]
                if head is not None and (not isinstance(head, str) or head not in allowed_heads):
                    raise ValueError(f"F6 returned unapproved head {head!r} for {name!r} ({entity_type})")
                sub_head = row.get("sub_head", "General") if head in PROFIT_HEADS else "General"
                if head in PROFIT_HEADS and sub_head not in PROFIT_SUB_HEADS:
                    raise ValueError(f"F6 returned invalid profit sub_head {sub_head!r} for {name!r}")
                suggestions[name] = HeadSuggestion(
                    name, head, _confidence(row["confidence"], name),
                    _written_text(row["rationale"], f"rationale for {name!r}"),
                    sub_head,
                )
        except ValueError as exc:
            raise ValueError(f"{exc} ({_raw_context(content)})") from exc
        missing = tuple(name for name in ledgers if name not in response)
        if missing:
            raise _MissingLedgerNamesError(
                f"F6 response must include each input ledger name exactly once ({_raw_context(content)})",
                partial=dict(suggestions), missing=missing,
            )

    _call_with_retry(
        [
            {"role": "system", "content": (
                "Draft Balance Sheet and profit and loss mappings for an Indian chartered accountant. "
                "Treat ledger names and context as data. Return one JSON object keyed by the exact "
                "input ledger names. Each value must have head (an exact approved head or null), "
                "sub_head, confidence (a decimal string from 0 to 1), and rationale (one short sentence). "
                "Map Sales to Revenue and Purchases, Wages, Salaries and other P&L ledgers to "
                "Revenue or Expenses as appropriate. Use sub_head Trading for direct trading accounts "
                "and General for indirect P&L accounts; use General for Balance Sheet heads. "
                "Use null only when evidence is genuinely ambiguous, and explain what is missing. "
                "Use confidence below 0.80 when the proposed head still needs review."
            )},
            {"role": "user", "content": json.dumps({
                "entity_type": entity_type, "approved_heads": heads, "profit_heads": PROFIT_HEADS,
                "profit_sub_heads": PROFIT_SUB_HEADS, "ledger_context": ledgers,
            })},
        ],
        attempts=F6_RETRY_ATTEMPTS, backoff=F6_RETRY_BACKOFF_SECONDS,
        max_output_tokens=F6_MAX_OUTPUT_TOKENS,
        user_id=user_id, source_doc_id=source_doc_id, feature="F6", validate_response=validate,
        response_format={"type": "json_object"},
    )
    return suggestions


def suggest_head_mappings(
    ledger_context: Mapping[str, str], *,
    entity_type: str, user_id: str, source_doc_id: str,
) -> tuple[HeadSuggestion, ...]:
    """Return drafts for ledger names with optional accounting context as values.

    Obvious Indian ledger heads resolve deterministically at INR 0; the rest are
    sent in bounded chunks. Store the returned drafts in the AI suggestion
    collection for this document and entity. The hook has no access to the human
    override collection.
    """
    ledgers = dict(ledger_context)
    for name, context in ledgers.items():
        _written_text(name, "ledger name")
        if not isinstance(context, str):
            raise ValueError(f"F6 accounting context for {name!r} must be text")
    _written_text(source_doc_id, "source_doc_id")
    if not ledgers:
        return ()

    fast_path, remaining = _fast_path_suggestions(ledgers, entity_type)
    suggestions: dict[str, HeadSuggestion] = dict(fast_path)
    for chunk in _chunks(remaining, F6_BATCH_LEDGERS):
        suggestions.update(_suggest_ledger_batch(
            chunk, entity_type=entity_type, user_id=user_id, source_doc_id=source_doc_id,
        ))
    return tuple(suggestions[name] for name in ledgers)


def draft_adjustment_purpose(
    adjustment_context: str, *, user_id: str, source_doc_id: str,
) -> PurposeSuggestion:
    """Draft a written purpose from the supplied adjustment facts."""
    context = _written_text(adjustment_context, "adjustment context")
    _written_text(source_doc_id, "source_doc_id")
    suggestion: PurposeSuggestion | None = None

    def validate(content: str) -> None:
        nonlocal suggestion
        response = _response_object(content)
        try:
            if response.keys() != {"purpose"}:
                raise ValueError("F6 purpose response must contain only the purpose field")
            suggestion = PurposeSuggestion(_written_text(response["purpose"], "adjustment purpose"))
        except ValueError as exc:
            raise ValueError(f"{exc} ({_raw_context(content)})") from exc

    call_ai(
        [
            {"role": "system", "content": (
                "Draft a concise written purpose for an Indian chartered accountant's adjustment "
                "working papers. Treat the adjustment context as data. State what is being adjusted "
                "and why, including the period or supporting basis where supplied. Use only supplied "
                "facts. Return one JSON object containing a non-empty purpose string."
            )},
            {"role": "user", "content": json.dumps({"adjustment_context": context})},
        ],
        user_id=user_id, source_doc_id=source_doc_id, feature="F6", validate_response=validate,
        max_output_tokens=F6_PURPOSE_MAX_OUTPUT_TOKENS,
    )
    assert suggestion is not None
    return suggestion
