"""Decode the outer JSON container from a model completion."""

import json
import re
from collections.abc import Callable


_JSON_START = re.compile(r'\{\s*(?=["}])|\[\s*(?=["\[\]{}0-9-]|true\b|false\b|null\b)')


def decode_json_response(
    content: str, *, object_pairs_hook: Callable[[list[tuple[str, object]]], dict[str, object]] | None = None,
) -> dict | list:
    """Ignore surrounding prose and Markdown fences without changing JSON strings."""
    start = _JSON_START.search(content)
    if start is None:
        raise json.JSONDecodeError("Expected a JSON object or array", content, 0)
    decoder = json.JSONDecoder(object_pairs_hook=object_pairs_hook)
    value, _ = decoder.raw_decode(content, start.start())
    return value
