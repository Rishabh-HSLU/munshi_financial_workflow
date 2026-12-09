# checks/evals/suites/base.py
"""Base suite class for evaluation tests.

All suites must inherit from BaseSuite and implement the required
methods for loading test cases and executing them.
"""

from __future__ import annotations

from typing import Dict, List, Any, Optional
import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient


class BaseSuite:
    """Base class for all evaluation test suites.

    Subclasses must implement:
    - name: Unique identifier for the suite
    - load_test_cases(self, mode: str) -> List[Dict[str, Any]]
    - run(self, test_case: Dict[str, Any], mode: str, test_client: Optional[TestClient]) -> Dict[str, Any]
    """

    def __init__(self):
        self.name = ""
        self.description = ""

    @property
    def test_data_dir(self) -> Path:
        """Default directory for test data"""
        return Path("datasets/dev_corpus")

    def load_test_cases(self, mode: str) -> List[Dict[str, Any]]:
        """Load test cases for the suite.

        Args:
            mode: Test mode (mock/live)

        Returns:
            List of test case dictionaries
        """
        raise NotImplementedError("Subclasses must implement load_test_cases")

    def run(self, test_case: Dict[str, Any], mode: str, test_client: Optional[TestClient]) -> Dict[str, Any]:
        """Run a single test case.

        Args:
            test_case: Test case configuration
            mode: Test mode (mock/live)
            test_client: FastAPI TestClient instance for live mode

        Returns:
            Test result dictionary
        """
        raise NotImplementedError("Subclasses must implement run")

    def _load_pdf_content(self, pdf_path: Path) -> Dict[str, Any]:
        """Load PDF content and compute hash.

        Returns:
            Dictionary with content, hash, and metadata
        """
        try:
            content = pdf_path.read_text(encoding="utf-8")
        except Exception as e:
            content = f""
            print(f"Error reading {pdf_path}: {e}")
        hash_digest = hashlib.sha256(content.encode()).hexdigest()
        return {
            "content": content,
            "hash": hash_digest,
            "path": str(pdf_path),
            "size": len(content),
        }

    def _make_request(
        self,
        test_client: TestClient,
        method: str,
        path: str,
        data: Dict[str, Any] = None,
        expected_status: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Make HTTP request through TestClient.

        Returns:
            Response dictionary with status, content, and metadata
        """
        try:
            response = getattr(test_client, method.lower())(path, json=data)
            return {
                "status": response.status_code,
                "content": response.json() if response.status_code != 204 else None,
                "headers": dict(response.headers),
                "request_data": data,
            }
        except Exception as e:
            return {
                "status": 500,
                "error": str(e),
                "request_data": data,
            }

    def _grade_response(
        self,
        test_case: Dict[str, Any],
        response: Dict[str, Any],
    ) -> Tuple[bool, List[str], Dict[str, Any]]:
        """Grade a single API response.

        Returns:
            Tuple of (passed, error_messages, grading_details)
        """
        passed = True
        errors = []
        details = {
            "checks": {},
            "raw_response": response,
        }

        # Default checks for all responses
        if "status" not in response:
            passed = False
            errors.append("Missing status code in response")
        else:
            details["checks"]["has_status"] = True

        return passed, errors, details

    def _generate_trace_id(self, test_id: str) -> str:
        """Generate a unique trace ID for the test case."""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        return f"{test_id}_{timestamp}"
