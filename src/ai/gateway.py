"""OpenAI-compatible chat gateway with append-only Decimal usage accounting."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from http.client import HTTPException
import json
import os
from pathlib import Path
import urllib.error
import urllib.request
from typing import Any, Callable, Protocol

from .json_response import _raw_context, _raw_preview as _raw_preview, decode_json_response as decode_json_response


ZERO = Decimal("0")

# USD per 1,000 input and output tokens. Cohere's Command A list price is
# the accounting benchmark for Vision and Plus. Override for contracted rates.
MODEL_PRICES = {
    "command-a-vision-07-2025": (Decimal("0.0025"), Decimal("0.010")),
    "command-a-plus-05-2026": (Decimal("0.0025"), Decimal("0.010")),
    "command-a-03-2025": (Decimal("0.0025"), Decimal("0.010")),
    "gemini-2.5-flash": (Decimal("0.0003"), Decimal("0.0025")),
    "gemini-2.5-flash-lite": (Decimal("0.0001"), Decimal("0.0004")),
    "gemini-3-flash-preview": (Decimal("0.00075"), Decimal("0.00375")),
    "gemini-3.1-flash-lite": (Decimal("0.0003"), Decimal("0.0025")),
    "gemini-3.5-flash-lite": (Decimal("0.0003"), Decimal("0.0025")),
    "gemini-3.8-flash": (Decimal("0.00075"), Decimal("0.00375")),
    "gemini-3.5-flash": (Decimal("0.0005"), Decimal("0.0030")),
    "gemini-4-hydrogen": (Decimal("0.00075"), Decimal("0.00375")),
    "gemini-4-neon": (Decimal("0.00125"), Decimal("0.0050")),
    "gemini-2.5-pro": (Decimal("0.00125"), Decimal("0.010")),
    "mock-model": (ZERO, ZERO),
}


@dataclass(frozen=True, slots=True)
class AIResponse:
    content: str
    model_name: str
    input_tokens: int
    output_tokens: int
    finish_reason: str | None = None


def rejected_completion(exc: BaseException) -> AIResponse | None:
    """Return the completion that ``validate_response`` rejected, when available.

    Reasoning models can exhaust the output cap mid-reasoning and mirror the
    partial trace into ``message.content``. Callers that can recover from such a
    completion (for example by halving an over-large batch) read it back from
    the validation failure instead of re-requesting blind.
    """
    response = getattr(exc, "ai_response", None)
    return response if isinstance(response, AIResponse) else None


@dataclass(frozen=True, slots=True)
class UsageRecord:
    user_id: str
    source_doc_id: str
    feature: str
    model_name: str
    input_tokens: int
    output_tokens: int
    raw_usd_cost: Decimal
    inr_cost: Decimal
    status: str
    pages: int | None = None
    cache_hit: bool | None = None

    def __post_init__(self) -> None:
        if isinstance(self.input_tokens, bool) or not isinstance(self.input_tokens, int) or self.input_tokens < 0:
            raise ValueError("input_tokens must be a non-negative integer")
        if isinstance(self.output_tokens, bool) or not isinstance(self.output_tokens, int) or self.output_tokens < 0:
            raise ValueError("output_tokens must be a non-negative integer")
        for field in ("raw_usd_cost", "inr_cost"):
            value = getattr(self, field)
            if isinstance(value, float) or not isinstance(value, Decimal) or not value.is_finite() or value < 0:
                raise ValueError(f"{field} must be a finite non-negative Decimal")
        if self.status not in {"success", "failure"}:
            raise ValueError("status must be success or failure")
        if self.pages is not None and (
            isinstance(self.pages, bool) or not isinstance(self.pages, int) or self.pages < 0
        ):
            raise ValueError("pages must be a non-negative integer")
        if self.cache_hit is not None and not isinstance(self.cache_hit, bool):
            raise ValueError("cache_hit must be a boolean")


class AIGatewayError(RuntimeError):
    """Raised when configuration or a provider request fails.

    A failed request may still carry partial provider usage (for example when
    the provider reports tokens in an error body before a timeout). ``call_ai``
    books those known tokens on the append-only ledger row.
    """

    def __init__(self, message: str, *, input_tokens: int = 0, output_tokens: int = 0) -> None:
        super().__init__(message)
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


class CallPolicy(Protocol):
    mock: bool
    max_output_tokens: int

    def observe_response(self, feature: str, content: str) -> None: ...
    def mock_response(self, feature: str) -> str: ...
    def before_request(self, model: str, input_rate: Decimal, output_rate: Decimal,
                       exchange_rate: Decimal) -> None: ...
    def after_request(self, cost: Decimal | None) -> None: ...


_call_policy: ContextVar[CallPolicy | None] = ContextVar("ai_call_policy", default=None)


def active_call_policy() -> CallPolicy | None:
    """Return the active ContextVar call policy, if any."""
    return _call_policy.get()


@contextmanager
def use_call_policy(policy: CallPolicy):
    token = _call_policy.set(policy)
    try:
        yield
    finally:
        _call_policy.reset(token)


def _decimal_env(name: str, *, required: bool = False) -> Decimal:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        if required:
            raise AIGatewayError(f"{name} is required for live AI calls; set a positive decimal exchange rate")
        return ZERO
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise AIGatewayError(f"{name} must be a strict positive Decimal, got {raw!r}") from exc
    if not value.is_finite() or value <= 0:
        raise AIGatewayError(f"{name} must be a strict positive Decimal, got {raw!r}")
    return value


def _cost_rate(value: Decimal, name: str) -> Decimal:
    if isinstance(value, float) or not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a finite non-negative Decimal")
    return value


def _append_record(record: UsageRecord) -> None:
    path = Path(os.getenv("AI_USAGE_LEDGER", "ai_usage.jsonl"))
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = asdict(record)
    payload["raw_usd_cost"] = str(record.raw_usd_cost)
    payload["inr_cost"] = str(record.inr_cost)
    if record.pages is None:
        payload.pop("pages")
    if record.cache_hit is None:
        payload.pop("cache_hit")
    with path.open("a", encoding="utf-8") as ledger:
        ledger.write(json.dumps(payload, sort_keys=True) + "\n")


def record_external_ocr_usage(
    *, user_id: str, source_doc_id: str, model_name: str, pages: int,
    usd_cost_per_page: Decimal, cache_hit: bool = False, status: str = "success",
) -> UsageRecord:
    """Append exact per-page external OCR usage to the shared usage ledger.

    External OCR providers do not report token usage through ``call_ai``. This
    helper records their page-based USD charge and the corresponding INR amount
    while retaining the same append-only usage format.
    """
    if isinstance(pages, bool) or not isinstance(pages, int) or pages < 0:
        raise ValueError("pages must be a non-negative integer")
    if not isinstance(cache_hit, bool):
        raise ValueError("cache_hit must be a boolean")
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id must be non-empty text")
    if not isinstance(source_doc_id, str):
        raise ValueError("source_doc_id must be text")
    if not isinstance(model_name, str) or not model_name.strip():
        raise ValueError("model_name must be non-empty text")
    per_page_rate = _cost_rate(usd_cost_per_page, "usd_cost_per_page")

    if cache_hit or pages == 0:
        raw_usd = Decimal("0.00")
        inr_cost = Decimal("0.00")
    else:
        exchange_rate = _decimal_env("USD_TO_INR_RATE", required=True)
        raw_usd = Decimal(pages) * per_page_rate
        inr_cost = raw_usd * exchange_rate
    record = UsageRecord(
        user_id=user_id.strip(),
        source_doc_id=source_doc_id,
        feature="TABLE_OCR",
        model_name=model_name.strip(),
        input_tokens=0,
        output_tokens=0,
        raw_usd_cost=raw_usd,
        inr_cost=inr_cost,
        status=status,
        pages=pages,
        cache_hit=cache_hit,
    )
    _append_record(record)
    return record


def resolve_model_name(feature: str, *, mock: bool | None = None) -> str:
    """Resolve an optional feature-specific model, then the shared model."""
    is_mock = os.getenv("AI_PROVIDER", "live").strip().lower() == "mock" if mock is None else mock
    default = "mock-model" if is_mock else "unknown"
    normalized = feature.strip().upper()
    feature_env = {"F3": "AI_MODEL_F3", "F6": "AI_MODEL_F6"}.get(normalized)
    if feature_env:
        feature_default = {
            "F3": "command-a-vision-07-2025",
            "F6": "command-a-plus-05-2026",
        }[normalized]
        selected = os.getenv(feature_env, "").strip()
        if selected:
            return selected
        # When a shared model is configured it remains the explicit fallback.
        shared = os.getenv("AI_MODEL", "").strip()
        return shared or feature_default
    if normalized in {"STAGE2", "STAGE2_SCHEMA"}:
        for env_name in ("AI_MODEL_STAGE2", "AI_MODEL", "AI_MODEL_F6"):
            selected = os.getenv(env_name, "").strip()
            if selected:
                return selected
        return "command-a-plus-05-2026"
    return os.getenv("AI_MODEL", default).strip() or default


def _payload_usage(payload: object) -> tuple[int, int]:
    """Return (prompt_tokens, completion_tokens) from a provider payload.

    Accepts OpenAI-compatible usage plus Cohere-native token/billed unit shapes.
    Unknown or malformed counters are reported as zero.
    """
    if not isinstance(payload, dict):
        return 0, 0
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return 0, 0
    candidates = [usage]
    for key in ("tokens", "billed_units"):
        nested = usage.get(key)
        if isinstance(nested, dict):
            candidates.append(nested)
    for candidate in candidates:
        prompt = candidate.get("prompt_tokens", candidate.get("input_tokens"))
        completion = candidate.get("completion_tokens", candidate.get("output_tokens"))
        if (type(prompt) is int and prompt >= 0 and type(completion) is int and completion >= 0
                and (prompt or completion)):
            return prompt, completion
    return 0, 0


def _read_error_body(exc: BaseException) -> bytes | None:
    """Read an HTTP error body once when a readable response stream is attached."""
    reader = getattr(exc, "read", None)
    if not callable(reader):
        return None
    try:
        body = reader()
    except Exception:
        return None
    if not isinstance(body, (bytes, bytearray)):
        return None
    return bytes(body)


def _extract_retry_after(exc: BaseException) -> str | None:
    """Return a sanitized ``Retry-After`` header value when present on an HTTP error."""
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    raw_retry: object = None
    if hasattr(headers, "items"):
        for key, val in headers.items():
            if isinstance(key, str) and key.lower() == "retry-after":
                raw_retry = val
                break
    elif hasattr(headers, "get"):
        raw_retry = headers.get("Retry-After") or headers.get("retry-after")
    if raw_retry is None:
        return None
    cleaned = _raw_preview(str(raw_retry), limit=64)
    return cleaned or None


def _failed_request_usage(exc: BaseException, *, body: bytes | None = None) -> tuple[int, int]:
    """Salvage billed token usage from a failed provider request when present."""
    raw = _read_error_body(exc) if body is None else body
    if not raw:
        return 0, 0
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return 0, 0
    return _payload_usage(payload)


def _call_provider(messages: list[dict[str, Any]], *, mock: bool, model: str,
                   max_output_tokens: int | None = None,
                   response_format: dict[str, str] | None = None,
                   feature: str | None = None) -> Any:
    if mock:
        return {
            "choices": [{
                "message": {"content": os.getenv("AI_MOCK_RESPONSE", "Mock response")},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 0, "completion_tokens": 0},
        }
    feature_key = feature.strip().upper() if feature else ""
    base_url = (
        (os.getenv(f"AI_BASE_URL_{feature_key}", "") if feature_key else "")
        or os.getenv("AI_BASE_URL", "")
    ).strip().rstrip("/")
    api_key = (
        (os.getenv(f"AI_API_KEY_{feature_key}", "") if feature_key else "")
        or os.getenv("AI_API_KEY", "")
    ).strip()
    if not base_url or not api_key or not model:
        raise AIGatewayError("Live AI requires AI_BASE_URL, AI_API_KEY, and a resolved model (AI_MODEL or AI_MODEL_F3/AI_MODEL_F6)")
    body = {"model": model, "messages": messages}
    if max_output_tokens is not None:
        body["max_tokens"] = max_output_tokens
    if response_format is not None:
        body["response_format"] = response_format
    request_body = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{base_url}/chat/completions", data=request_body,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as response:
            raw_bytes = response.read()
    except urllib.error.HTTPError as exc:
        # Read the error body once so both token-usage salvaging and the
        # sanitized error snippet see the stream before it is exhausted.
        raw_body = _read_error_body(exc)
        input_tokens, output_tokens = _failed_request_usage(exc, body=raw_body)
        parts = [f"AI provider request failed: HTTP {exc.code}"]
        retry_after = _extract_retry_after(exc)
        if retry_after:
            parts.append(f"Retry-After={retry_after}")
        if raw_body:
            snippet = _raw_preview(raw_body, limit=200)
            if snippet:
                parts.append(f"detail={snippet}")
        raise AIGatewayError(
            "; ".join(parts),
            input_tokens=input_tokens, output_tokens=output_tokens,
        ) from exc
    except (OSError, HTTPException, ValueError) as exc:
        raise AIGatewayError(f"AI provider request failed: {exc}") from exc
    try:
        raw_text = raw_bytes if isinstance(raw_bytes, str) else raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise AIGatewayError(
            f"AI provider returned invalid JSON: {exc} ({_raw_context(raw_bytes)})"
        ) from exc
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise AIGatewayError(
            f"AI provider returned invalid JSON: {exc.msg} ({_raw_context(raw_text)})"
        ) from exc


def _token_usage(result: Any) -> tuple[int, int]:
    try:
        usage = result["usage"]
        counts = usage["prompt_tokens"], usage["completion_tokens"]
        if any(type(count) is not int or count < 0 for count in counts):
            raise TypeError("provider token counts must be non-negative integers")
        return counts
    except (KeyError, TypeError) as exc:
        raise AIGatewayError(
            f"AI provider returned invalid token usage: {exc} ({_raw_context(result)})"
        ) from exc


def _finish_reason(result: Any) -> str | None:
    """Return the provider's completion stop reason when one is reported."""
    choices = result.get("choices") if isinstance(result, dict) else None
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    reason = choices[0].get("finish_reason")
    return reason.strip() if isinstance(reason, str) and reason.strip() else None


def _completion(result: Any, model: str, input_tokens: int, output_tokens: int) -> AIResponse:
    choice: Any = result
    try:
        choice = result["choices"][0]["message"]["content"]
        response_model = result.get("model", model)
        if not isinstance(choice, str) or not isinstance(response_model, str):
            raise TypeError("provider message content and model must be text")
        return AIResponse(choice, response_model, input_tokens, output_tokens, _finish_reason(result))
    except (KeyError, IndexError, TypeError) as exc:
        raise AIGatewayError(
            f"AI provider returned an invalid chat completion: {exc} ({_raw_context(choice)})"
        ) from exc


def call_ai(
    messages: list[dict[str, Any]], *, user_id: str | None, source_doc_id: str = "",
    feature: str, input_usd_per_1k: Decimal | None = None, output_usd_per_1k: Decimal | None = None,
    max_output_tokens: int | None = None,
    validate_response: Callable[[str], None] | None = None,
    response_format: dict[str, str] | None = None,
) -> AIResponse:
    """Call mock or OpenAI-compatible provider and always append one usage row.

    Live token prices are exact Decimal USD per 1,000 tokens. Mock calls cost zero.
    ``max_output_tokens`` caps the completion; an active call policy bounds it too.
    """
    policy = _call_policy.get()
    mock = policy.mock if policy else os.getenv("AI_PROVIDER", "live").strip().lower() == "mock"
    model = resolve_model_name(feature, mock=mock)
    response: AIResponse | None = None
    failure: Exception | None = None
    input_tokens = output_tokens = 0
    input_rate = output_rate = exchange_rate = ZERO
    raw_usd = inr_cost = ZERO
    reserved = usage_known = False
    try:
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id is required; pass an explicit user ID or 'system' for internal backtests")
        if not isinstance(feature, str) or not feature.strip():
            raise ValueError("feature must be non-empty")
        if not isinstance(source_doc_id, str):
            raise ValueError("source_doc_id must be text")
        if max_output_tokens is not None and (
                isinstance(max_output_tokens, bool) or not isinstance(max_output_tokens, int)
                or max_output_tokens <= 0):
            raise ValueError("max_output_tokens must be a positive integer")
        exchange_rate = ZERO if mock else _decimal_env("USD_TO_INR_RATE", required=True)
        rates = MODEL_PRICES.get("mock-model" if mock else model)
        if not mock and (input_usd_per_1k is not None or output_usd_per_1k is not None):
            defaults = rates or (ZERO, ZERO)
            rates = (
                defaults[0] if input_usd_per_1k is None else _cost_rate(input_usd_per_1k, "input_usd_per_1k"),
                defaults[1] if output_usd_per_1k is None else _cost_rate(output_usd_per_1k, "output_usd_per_1k"),
            )
        if rates is None or (not mock and not all(rates)):
            raise AIGatewayError(f"No positive input and output prices configured for live model {model!r}")
        input_rate, output_rate = rates
        if policy and mock:
            result = {
                "choices": [{
                    "message": {"content": policy.mock_response(feature)},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0},
            }
        elif policy:
            policy.before_request(model, input_rate, output_rate, exchange_rate)
            reserved = True
            cap = policy.max_output_tokens
            if max_output_tokens is not None:
                cap = min(cap, max_output_tokens)
            result = _call_provider(messages, mock=False, model=model,
                                    max_output_tokens=cap, response_format=response_format, feature=feature)
        else:
            result = _call_provider(messages, mock=mock, model=model,
                                    max_output_tokens=max_output_tokens, response_format=response_format, feature=feature)
        input_tokens, output_tokens = _token_usage(result)
        raw_usd = (Decimal(input_tokens) * input_rate + Decimal(output_tokens) * output_rate) / Decimal(1000)
        inr_cost = raw_usd * exchange_rate
        usage_known = True
        response = _completion(result, model, input_tokens, output_tokens)
        if policy:
            policy.observe_response(feature, response.content)
        if validate_response is not None:
            try:
                validate_response(response.content)
            except Exception as exc:
                # Keep the rejected completion reachable from the validation
                # failure (``rejected_completion``) so a caller can recover
                # from a truncated completion instead of re-requesting blind.
                try:
                    exc.ai_response = response  # type: ignore[attr-defined]
                except Exception:
                    pass
                raise
    except Exception as exc:
        failure = exc
        # A failed attempt can still carry billed provider usage (for example an
        # HTTP error body before a timeout); book whatever is known.
        salvaged = (getattr(exc, "input_tokens", 0), getattr(exc, "output_tokens", 0))
        if all(type(count) is int and count >= 0 for count in salvaged) and any(salvaged):
            input_tokens, output_tokens = salvaged
            raw_usd = (Decimal(input_tokens) * input_rate + Decimal(output_tokens) * output_rate) / Decimal(1000)
            inr_cost = raw_usd * exchange_rate
            usage_known = True
    record = UsageRecord(
        user_id=user_id.strip() if isinstance(user_id, str) and user_id.strip() else "(missing)",
        source_doc_id=source_doc_id,
        feature=feature if isinstance(feature, str) else "(invalid)",
        model_name=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        raw_usd_cost=raw_usd,
        inr_cost=inr_cost,
        status="failure" if failure else "success",
    )
    _append_record(record)
    if reserved:
        policy.after_request(inr_cost if usage_known else None)
    if failure:
        raise failure
    assert response is not None
    return response
