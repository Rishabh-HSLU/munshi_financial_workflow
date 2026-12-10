# checks/evals/suites/base.py
"""Base suite class for evaluation tests.

All suites must inherit from BaseSuite and implement the required
methods for loading test cases and executing them.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from fastapi.testclient import TestClient

# Per-trial AI usage ledger path. Parallel live trials share one process, where a
# shared ``AI_USAGE_LEDGER`` environment variable races between threads; the
# runner installs a gateway hook that prefers this context value, which
# TestClient copies into endpoint worker threads.
usage_ledger_context: ContextVar[Optional[str]] = ContextVar("eval_usage_ledger", default=None)


@contextmanager
def route_ai_usage_ledger(ledger_path: Path) -> Iterator[None]:
    """Pin the AI usage ledger for the current trial context."""
    token = usage_ledger_context.set(str(ledger_path))
    try:
        yield
    finally:
        usage_ledger_context.reset(token)


def current_usage_ledger() -> Optional[str]:
    """Return the context-pinned AI usage ledger path, if any."""
    return usage_ledger_context.get()


class BaseSuite:
    """Base class for all evaluation test suites.

    Subclasses must implement:
    - name: Unique identifier for the suite
    - load_test_cases(self, mode: str) -> List[Dict[str, Any]]
    - run(self, test_case: Dict[str, Any], mode: str, test_client: Optional[TestClient]) -> Dict[str, Any]
    """

    def __init__(self) -> None:
        self.name = ""
        self.description = ""

    @property
    def test_data_dir(self) -> Path:
        """Default directory for test data."""
        return Path("datasets/dev_corpus")

    def load_test_cases(self, mode: str) -> List[Dict[str, Any]]:
        """Load test cases for the suite."""
        raise NotImplementedError("Subclasses must implement load_test_cases")

    def run(
        self,
        test_case: Dict[str, Any],
        mode: str,
        test_client: Optional[TestClient] = None,
    ) -> Dict[str, Any]:
        """Run a single test case."""
        raise NotImplementedError("Subclasses must implement run")

    def _load_pdf_content(self, pdf_path: Path) -> Dict[str, Any]:
        """Load PDF bytes and compute SHA-256 digest."""
        try:
            raw = pdf_path.read_bytes()
        except Exception as exc:
            raw = b""
            print(f"Error reading {pdf_path}: {exc}")
        hash_digest = hashlib.sha256(raw).hexdigest()
        return {
            "bytes": raw,
            "hash": hash_digest,
            "path": str(pdf_path),
            "size": len(raw),
        }

    def _make_request(
        self,
        test_client: TestClient,
        method: str,
        path: str,
        data: Optional[Dict[str, Any]] = None,
        *,
        params: Optional[Dict[str, Any]] = None,
        files: Optional[Dict[str, Any]] = None,
        form_data: Optional[Dict[str, Any]] = None,
        expected_status: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Make HTTP request through FastAPI TestClient safely for JSON and binary responses."""
        del expected_status
        kwargs: Dict[str, Any] = {}
        if params is not None:
            kwargs["params"] = params
        if files is not None:
            kwargs["files"] = files
            if form_data is not None:
                kwargs["data"] = form_data
        elif form_data is not None:
            kwargs["data"] = form_data
        elif data is not None:
            kwargs["json"] = data

        try:
            response = test_client.request(method.upper(), path, **kwargs)
            content_type = response.headers.get("content-type", "")
            parsed_content: Any = None
            raw_bytes: Optional[bytes] = None
            if response.status_code != 204:
                if "application/json" in content_type:
                    try:
                        parsed_content = response.json()
                    except json.JSONDecodeError:
                        parsed_content = {"raw_text": response.text[:1000]}
                elif content_type.startswith("text/"):
                    parsed_content = response.text
                else:
                    raw_bytes = response.content
            result: Dict[str, Any] = {
                "status": response.status_code,
                "content": parsed_content,
                "headers": dict(response.headers),
            }
            if raw_bytes is not None:
                result["raw_bytes"] = raw_bytes
            return result
        except Exception as exc:
            return {
                "status": 500,
                "error": str(exc),
                "content": None,
                "headers": {},
            }

    def _grade_response(
        self,
        test_case: Dict[str, Any],
        response: Dict[str, Any],
    ) -> Tuple[bool, List[str], Dict[str, Any]]:
        """Grade a single API response."""
        del test_case
        passed = True
        errors: List[str] = []
        details: Dict[str, Any] = {
            "checks": {},
            "raw_response": response,
        }
        if "status" not in response:
            passed = False
            errors.append("Missing status code in response")
        else:
            details["checks"]["has_status"] = True
        return passed, errors, details

    def _generate_trace_id(self, test_id: str) -> str:
        """Generate a unique trace ID for the test case."""
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
        return f"{test_id}_{timestamp}"
