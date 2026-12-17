"""OpenAI-compatible chat gateway with append-only Decimal usage accounting."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Iterable, Protocol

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


# --- Gemini Decisions API: calibrated classification with disk cache + F12 metering ---
# ``gemini-decision-2`` is served only by POST /v1beta/decisions (not
# generateContent). It evaluates typed noul/choice/score questions over shared
# input (including native inline PDF document blocks) and generates zero output
# tokens. List price is USD 0.10 per million input tokens.

DECISIONS_MODEL = "gemini-decision-2"
DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"
DECISIONS_USD_PER_MILLION_INPUT_TOKENS = Decimal("0.10")
CHOICE_PROBABILITY_SUM_TOLERANCE = Decimal("0.02")
_GATEWAY_ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True, slots=True)
class DecisionsResult:
    """One validated Decisions API response (live or served from disk cache)."""

    answers: dict[str, Any]
    usage: dict[str, Any]
    model_name: str
    input_tokens: int
    raw_usd_cost: Decimal
    inr_cost: Decimal
    cache_hit: bool


def _decisions_dotenv() -> dict[str, str]:
    """Read project-root .env values (never prints secrets); STAGE_A_DECISIONS_DOTENV=0 disables."""
    if os.getenv("STAGE_A_DECISIONS_DOTENV", "").strip() == "0":
        return {}
    path = _GATEWAY_ROOT / ".env"
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def _decisions_api_key() -> str | None:
    """Resolve the Gemini key: GEMINI_API_KEY / GOOGLE_API_KEY, then the F3 Gemini key in .env."""
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        if os.getenv(name):
            return os.environ[name]
    # The .env file is a standalone-CLI fallback only: when a caller explicitly
    # sets AI_PROVIDER (tests patch it to live/mock), env vars alone decide, so
    # offline test runs never pick up the developer's local .env key by accident.
    if "AI_PROVIDER" in os.environ:
        return None
    dotenv = _decisions_dotenv()
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        if dotenv.get(name):
            return dotenv[name]
    f3_url = dotenv.get("AI_BASE_URL_F3") or os.getenv("AI_BASE_URL_F3") or ""
    f3_key = dotenv.get("AI_API_KEY_F3") or os.getenv("AI_API_KEY_F3") or ""
    if f3_key and "generativelanguage.googleapis.com" in f3_url:
        return f3_key
    return None


def decisions_enabled() -> bool:
    """Live Decisions calls are on unless AI_PROVIDER=mock (gateway convention: default live)."""
    if os.getenv("AI_PROVIDER", "live").strip().lower() == "mock":
        return False
    return _decisions_api_key() is not None


def _decisions_rate_inr() -> Decimal | None:
    raw = os.getenv("USD_TO_INR_RATE") or _decisions_dotenv().get("USD_TO_INR_RATE") or ""
    if not raw.strip():
        return Decimal("85.00")
    try:
        rate = Decimal(raw.strip())
    except InvalidOperation:
        return None
    return rate if rate.is_finite() and rate > 0 else None


def _decisions_decimal_env(name: str, default: Decimal) -> Decimal:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return default
    return value if value.is_finite() and value >= 0 else default


def decisions_cache_dir() -> Path:
    override = os.getenv("STAGE_A_DECISIONS_CACHE_DIR", "").strip()
    return Path(override) if override else _GATEWAY_ROOT / "reports" / "stage_a_decisions_cache"


def decisions_ledger_path() -> Path:
    override = os.getenv("STAGE_A_DECISIONS_LEDGER", "").strip()
    return Path(override) if override else _GATEWAY_ROOT / "reports" / "stage_a_decisions_ledger.jsonl"


def decisions_spent_inr(
    ledger_path: Path | None = None, *, feature: str | None = None
) -> Decimal:
    """Exact cumulative INR booked on the Decisions ledger (Decimal strings only).

    With ``feature`` set, only rows booked under that feature count, so
    Stage A, F6 and BOOKS_TRIAGE budgets cannot starve each other. Without
    it, the historic all-features total is preserved for existing callers.
    """
    path = ledger_path if ledger_path is not None else decisions_ledger_path()
    spent = ZERO
    if not path.is_file():
        return spent
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            if feature is not None and row.get("feature") != feature:
                continue
            spent += Decimal(str(row.get("inr_cost", "0")))
        except (ValueError, InvalidOperation, AttributeError):
            continue
    return spent


def _choice_probability(value: object) -> Decimal | None:
    """Return one probability as an exact Decimal in [0, 1], or None if malformed."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() and ZERO <= number <= Decimal(1) else None


def parse_choice_probabilities(
    answer: object, expected_keys: Iterable[str],
) -> list[tuple[str, Decimal]] | None:
    """Validate one Decisions ``choice`` answer and rank its probabilities.

    The answer must be a ``choice`` object whose ``probabilities`` keys match
    ``expected_keys`` exactly, with every value an exact Decimal in [0, 1] and
    the total within 0.02 of 1. An optional self-reported ``confidence`` must
    match the winning probability within the same tolerance. Returns pairs
    sorted high-to-low, or ``None`` for anything malformed so callers fail
    closed.
    """
    if not isinstance(answer, dict) or answer.get("type") != "choice":
        return None
    raw = answer.get("probabilities")
    expected = {str(key) for key in expected_keys}
    if not isinstance(raw, dict) or {str(key) for key in raw} != expected:
        return None
    probabilities: dict[str, Decimal] = {}
    for option_id, value in raw.items():
        probability = _choice_probability(value)
        if probability is None:
            return None
        probabilities[str(option_id)] = probability
    if abs(sum(probabilities.values(), ZERO) - Decimal(1)) > CHOICE_PROBABILITY_SUM_TOLERANCE:
        return None
    if "confidence" in answer:
        claimed = _choice_probability(answer.get("confidence"))
        if claimed is not None and abs(claimed - max(probabilities.values())) > CHOICE_PROBABILITY_SUM_TOLERANCE:
            return None
    return sorted(probabilities.items(), key=lambda item: item[1], reverse=True)


def _decisions_retry_sleep_s() -> float:
    raw = os.getenv("STAGE_A_DECISIONS_RETRY_SLEEP_S", "").strip()
    if not raw:
        return 30.0
    try:
        value = float(raw)
    except ValueError:
        return 30.0
    return value if value >= 0 else 30.0


def _decisions_pacing_sleep(estimated_tokens: int) -> None:
    """Stay under a soft 45k tokens/minute window so bursts do not trip provider limits."""
    if estimated_tokens <= 0:
        return
    for _ in range(2):
        ledger = decisions_ledger_path()
        if not ledger.is_file():
            return
        now = datetime.now(timezone.utc)
        window: list[tuple[datetime, int]] = []
        for line in ledger.read_text(encoding="utf-8", errors="ignore").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                ts = datetime.fromisoformat(str(row.get("ts", "")).replace("Z", "+00:00"))
                tokens = int(row.get("input_tokens", 0))
            except (ValueError, TypeError):
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if (now - ts).total_seconds() < 60:
                window.append((ts, tokens))
        if not window or sum(t for _ts, t in window) + estimated_tokens <= 45_000:
            return
        oldest = min(ts for ts, _t in window)
        wait = 61.0 - (now - oldest).total_seconds()
        if wait <= 0:
            return
        time.sleep(min(wait, 65.0))


def call_decisions(
    *,
    input_blocks: list[dict[str, Any]],
    questions: dict[str, Any],
    source_doc_id: str,
    schema_version: str,
    estimated_input_tokens: int = 0,
    model_name: str = DECISIONS_MODEL,
    feature: str = "STAGE_A",
    budget_inr: Decimal | None = None,
    timeout: float = 120.0,
) -> DecisionsResult | None:
    """Make at most one live Decisions API call, cached by SHA-256 and metered in Decimal.

    Returns ``None`` on mock mode, missing key, budget exhaustion, transport or
    HTTP failure, or a malformed response — callers fall back deterministically.
    A cache hit performs no network call and costs exactly INR 0. Live calls are
    gated by a cumulative INR budget checked against this feature's own ledger
    spend plus a conservative token estimate: an explicit ``budget_inr`` wins,
    otherwise ``STAGE_A_AI_BUDGET_INR`` (default ₹5) applies per feature, so
    Stage A, F6 and BOOKS_TRIAGE never share one starving cap.
    """
    key = _decisions_api_key()
    if os.getenv("AI_PROVIDER", "live").strip().lower() == "mock" or key is None:
        return None
    payload: dict[str, Any] = {"model": model_name, "input": input_blocks, "questions": questions}
    digest = hashlib.sha256(
        json.dumps({"model": model_name, "schema_version": schema_version, "payload": payload}, sort_keys=True).encode("utf-8")
    ).hexdigest()
    cache_path = decisions_cache_dir() / f"{digest}.json"
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
            cached_answers = cached.get("answers")
            cached_usage = cached.get("usage") or {}
            if isinstance(cached_answers, dict) and set(questions) <= set(cached_answers):
                tokens = cached_usage.get("total_input_tokens", 0)
                return DecisionsResult(
                    answers=cached_answers,
                    usage=cached_usage,
                    model_name=model_name,
                    input_tokens=tokens if isinstance(tokens, int) and tokens >= 0 else 0,
                    raw_usd_cost=ZERO,
                    inr_cost=ZERO,
                    cache_hit=True,
                )
        except (OSError, ValueError):
            pass
    rate = _decisions_rate_inr()
    if rate is None:
        return None
    if budget_inr is None:
        budget = _decisions_decimal_env("STAGE_A_AI_BUDGET_INR", Decimal("5"))
    elif isinstance(budget_inr, bool):
        return None
    else:
        try:
            budget = budget_inr if isinstance(budget_inr, Decimal) else Decimal(str(budget_inr))
        except (InvalidOperation, ValueError, TypeError):
            return None
        if not budget.is_finite() or budget < 0:
            return None
    estimate = Decimal(max(0, int(estimated_input_tokens))) * DECISIONS_USD_PER_MILLION_INPUT_TOKENS / Decimal(1_000_000) * rate
    if decisions_spent_inr(feature=feature) + estimate > budget:
        return None
    request = urllib.request.Request(
        DECISIONS_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "X-Goog-Api-Key": key},
        method="POST",
    )
    raw_body: str | None = None
    for attempt in range(3):
        _decisions_pacing_sleep(max(0, int(estimated_input_tokens)))
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw_body = response.read().decode("utf-8", errors="replace")
            break
        except urllib.error.HTTPError as exc:
            if (exc.code == 429 or exc.code >= 500) and attempt < 2:
                time.sleep(_decisions_retry_sleep_s() * (attempt + 1))
                continue
            return None
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < 2:
                time.sleep(_decisions_retry_sleep_s() * (attempt + 1))
                continue
            return None
        except Exception:
            return None
    if raw_body is None:
        return None
    try:
        decoded = json.loads(raw_body)
    except ValueError:
        return None
    answers = decoded.get("answers") if isinstance(decoded, dict) else None
    usage = decoded.get("usage") if isinstance(decoded, dict) else None
    if not isinstance(answers, dict) or not isinstance(usage, dict) or not set(questions) <= set(answers):
        return None
    tokens = usage.get("total_input_tokens")
    if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
        return None
    raw_usd = Decimal(tokens) * DECISIONS_USD_PER_MILLION_INPUT_TOKENS / Decimal(1_000_000)
    inr_cost = raw_usd * rate
    ledger = decisions_ledger_path()
    ledger.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "feature": feature,
        "model_name": model_name,
        "source_doc_id": source_doc_id,
        "input_tokens": tokens,
        "output_tokens": 0,
        "raw_usd_cost": str(raw_usd),
        "inr_cost": str(inr_cost),
        "status": "success",
        "cache_hit": False,
    }
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = cache_path.with_suffix(".tmp.json")
        tmp_path.write_text(json.dumps({"model": model_name, "schema_version": schema_version, "answers": answers, "usage": usage}), encoding="utf-8")
        tmp_path.replace(cache_path)
    except OSError:
        pass
    return DecisionsResult(
        answers=answers,
        usage=usage,
        model_name=model_name,
        input_tokens=tokens,
        raw_usd_cost=raw_usd,
        inr_cost=inr_cost,
        cache_hit=False,
    )
