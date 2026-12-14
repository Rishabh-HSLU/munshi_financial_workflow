"""Decode the outer JSON container from a model completion."""

from collections.abc import Callable
import json
import os
import re


_JSON_START = re.compile(r'\{\s*(?=["}])|\[\s*(?=["\[\]{}0-9-]|true\b|false\b|null\b)')
_SECRET_KV_RE = re.compile(
    r'(?i)(["\']?(?:ai_api_key|cohere_api_key|openai_api_key|anthropic_api_key|'
    r'api[_-]?key|x-api-key|authorization|secret[_-]?key|access[_-]?token|'
    r'refresh[_-]?token|auth[_-]?token|password)["\']?\s*[:=]\s*["\']?)'
    r'(?:(?:bearer|basic)\s+)?([^\s"\',}\]]+)'
)
_BEARER_TOKEN_RE = re.compile(
    r"(?i)\b(bearer)\s+(?:(?=[A-Za-z0-9._\-+/=]*[0-9._\-+/=])[A-Za-z0-9._\-+/=]{6,}|[A-Za-z0-9._\-+/=]{20,})"
)
_KNOWN_KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|co-[A-Za-z0-9_-]{12,}|ghp_[A-Za-z0-9]{20,}|"
    r"AIza[0-9A-Za-z_-]{20,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})\b"
)
_SECRET_ENV_VARS = ("AI_API_KEY", "COHERE_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")


def _raw_preview(content: object, limit: int = 200) -> str:
    """Collapse whitespace, redact credentials/API keys, and truncate to ``limit`` chars."""
    if limit <= 0:
        return ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, (bytes, bytearray)):
        text = bytes(content).decode("utf-8", errors="replace")
    else:
        text = repr(content)
    for env_name in _SECRET_ENV_VARS:
        secret = os.getenv(env_name, "").strip()
        if len(secret) >= 6:
            text = text.replace(secret, "[REDACTED]")
    text = _SECRET_KV_RE.sub(r"\1[REDACTED]", text)
    text = _BEARER_TOKEN_RE.sub(r"\1 [REDACTED]", text)
    text = _KNOWN_KEY_RE.sub("[REDACTED]", text)
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    if limit <= 3:
        return collapsed[:limit]
    return collapsed[: limit - 3] + "..."


def _raw_context(content: object, limit: int = 200) -> str:
    return f"raw_type={type(content).__name__}, raw_preview={_raw_preview(content, limit=limit)!r}"


def decode_json_response(
    content: str, *, object_pairs_hook: Callable[[list[tuple[str, object]]], dict[str, object]] | None = None,
) -> dict | list:
    """Ignore surrounding prose and Markdown fences without changing JSON strings."""
    if not isinstance(content, str):
        raise json.JSONDecodeError(f"Expected a JSON object or array ({_raw_context(content)})", "", 0)
    decoder = json.JSONDecoder(object_pairs_hook=object_pairs_hook)
    try:
        # Decode a quoted envelope before scanning for nested containers.
        if content.lstrip().startswith('"'):
            inner = decoder.decode(content).strip()
            if not inner.startswith(("{", "[")):
                raise json.JSONDecodeError("Expected a JSON object or array", content, 0)
            return decoder.decode(inner)
        start = _JSON_START.search(content)
        if start is None:
            raise json.JSONDecodeError("Expected a JSON object or array", content, 0)
        value, _ = decoder.raw_decode(content, start.start())
    except json.JSONDecodeError as exc:
        raise json.JSONDecodeError(f"{exc.msg} ({_raw_context(content)})", exc.doc, exc.pos) from exc
    return value
