# checks/evals/suites/pdf_e2e.py
"""PDF end-to-end evaluation suite.

Implements comprehensive testing of PDF processing pipeline through
FastAPI endpoints. Tests all 28 PDFs from dev_corpus plus negative
422 cases, grading deterministic invariants with partial credit.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Dict, List, Any, Optional, Tuple
from datetime import datetime

import hashlib

from fastapi.testclient import TestClient

from checks.evals.suites.base import BaseSuite


class PDF_E2E_Suite(BaseSuite):
    """PDF E2E evaluation suite.

    Tests the complete PDF processing pipeline:
    1. Ingest PDF via /ingest
    2. Detect entities via /detect-entity
    3. Suggest mappings via /suggest-mappings
    4. Compile via /compile
    5. Export PDF via /export/pdf

    Includes 28 real PDFs from dev_corpus and 3 negative 422 cases.
    """

    def __init__(self):
        super().__init__()
        self.name = "pdf_e2e"
        self.description = "PDF End-to-End Pipeline Test Suite"
        self.negative_cases = [
            {
                "id": "negative_422_opening_diff",
                "type": "negative",
                "description": "Opening Difference - should return 422",
                "mode": "both",  # Works in both mock and live
                "payload": {
                    "content": "This is a test PDF with opening difference",
                    "metadata": {"source": "test", "type": "invalid"},
                },
            },
            {
                "id": "negative_422_non_tb",
                "type": "negative",
                "description": "Non-TB PDF - should return 422",
                "mode": "both",
                "payload": {
                    "content": "This is a document without trial balance data",
                    "metadata": {"source": "test", "type": "non_tb"},
                },
            },
            {
                "id": "negative_422_blank",
                "type": "negative",
                "description": "Blank PDF - should return 422",
                "mode": "both",
                "payload": {
                    "content": "",
                    "metadata": {"source": "test", "type": "blank"},
                },
            },
        ]

    def load_test_cases(self, mode: str) -> List[Dict[str, Any]]:
        """Load all test cases for the suite.

        Returns:
            28 real PDF test cases + 3 negative 422 cases
        """
        test_cases: List[Dict[str, Any]] = []

        # Load real PDFs from dev_corpus
        dev_corpus_dir = Path("datasets/dev_corpus")
        # Find all PDF files recursively
        pdf_paths = list(dev_corpus_dir.rglob("*.pdf"))

        # Sort for consistent ordering
        pdf_paths.sort()

        for pdf_path in pdf_paths:
            # Skip if this is in holdout (if any)
            if "holdout" in str(pdf_path):
                continue

            test_id = pdf_path.stem.replace("-", "_")
            test_case = {
                "id": test_id,
                "type": "real",
                "mode": mode,
                "description": f"PDF: {pdf_path.name}",
                "path": str(pdf_path),
                "real_pdf": True,
            }
            test_cases.append(test_case)

        # Add negative 422 cases (always included for comprehensive testing)
        for negative in self.negative_cases:
            # Include negative cases in both mock and live modes
            test_cases.append(negative)

        # Shuffle slightly for randomness but keep deterministic via seed
        # Use hash of test_id for consistent ordering
        test_cases.sort(key=lambda x: hashlib.sha256(x.get("id", "").encode()).hexdigest())

        return test_cases

    def run(self, test_case: Dict[str, Any], mode: str, test_client: Optional[TestClient]) -> Dict[str, Any]:
        """Run a single PDF E2E test case.

        Executes the full pipeline and grades results with partial credit.
        """
        result = {
            "id": test_case["id"],
            "type": test_case["type"],
            "mode": mode,
            "passed": False,
            "score": 0.0,
            "credit_breakdown": {},
            "steps": {},
            "errors": [],
            "trace_id": self._generate_trace_id(test_case["id"]),
        }

        trace_dir = Path("reports/eval_traces") / result["trace_id"]
        trace_dir.mkdir(parents=True, exist_ok=True)

        try:
            # Step 1: Ingest PDF
            ingest_result = self._run_ingest(test_case, mode, test_client)
            result["steps"]["ingest"] = ingest_result

            if test_case["type"] == "negative":
                # For negative cases, we expect 422 from ingest
                if ingest_result.get("status") == 422:
                    result["passed"] = True
                    result["score"] = 5.0
                    result["credit_breakdown"]["negative_case_correct"] = 5.0
                else:
                    result["errors"].append("Ingest did not return 422 for negative case")
                return result

            # Continue only for real PDFs that ingested successfully
            if ingest_result.get("status") != 200:
                result["errors"].append(f"Ingest failed with status {ingest_result.get('status')}")
                return result

            entity_id = ingest_result.get("content", {}).get("entity_id")
            if not entity_id:
                result["errors"].append("No entity_id returned from ingest")
                return result

            # Step 2: Detect Entity
            detect_result = self._run_detect_entity(entity_id, test_client)
            result["steps"]["detect_entity"] = detect_result

            if detect_result.get("status") != 200:
                result["errors"].append(f"Detect entity failed: {detect_result.get('status')}")
                return result

            detect_data = detect_result.get("content", {})
            ledger_items = detect_data.get("ledgers", [])
            if not ledger_items:
                result["errors"].append("No ledgers detected")
                return result

            # Step 3: Suggest Mappings
            mappings_result = self._run_suggest_mappings(entity_id, test_client)
            result["steps"]["suggest_mappings"] = mappings_result

            if mappings_result.get("status") != 200:
                result["errors"].append(f"Suggest mappings failed: {mappings_result.get('status')}")
                return result

            mappings = mappings_result.get("content", {})
            mapping_items = mappings.get("mappings", [])
            # Check for quarantine status
            quarantined = mappings.get("quarantined", [])

            # Step 4: Compile
            compile_result = self._run_compile(entity_id, test_client)
            result["steps"]["compile"] = compile_result

            if compile_result.get("status") != 200:
                result["errors"].append(f"Compile failed: {compile_result.get('status')}")
                return result

            compile_data = compile_result.get("content", {})
            assets = compile_data.get("assets", {})
            liabilities = compile_data.get("liabilities", {})
            equity = compile_data.get("equity", {})

            # Step 5: Export PDF
            export_result = self._run_export_pdf(entity_id, test_client)
            result["steps"]["export_pdf"] = export_result

            if export_result.get("status") != 200:
                result["errors"].append(f"Export PDF failed: {export_result.get('status')}")
                return result

            exported_content = export_result.get("content", "")

            # === Grading ===
            score, breakdown = self._grade_test(
                test_case, ingest_result, detect_result, mappings_result, compile_result, export_result
            )
            result["score"] = score
            result["credit_breakdown"] = breakdown
            result["passed"] = score >= 3.0  # Pass threshold

            # Save trace files
            self._save_trace(trace_dir, test_case, result, ingest_result, detect_result, mappings_result, compile_result, export_result)

        except Exception as e:
            result["errors"].append(f"Exception: {str(e)}")
            result["traceback"] = traceback.format_exc()

        return result

    def _run_ingest(self, test_case: Dict[str, Any], mode: str, test_client: Optional[TestClient]) -> Dict[str, Any]:
        """Run ingest step - POST /ingest"""
        if mode == "mock":
            # Mock response for testing without real API
            return {
                "status": 200,
                "content": {
                    "entity_id": f"mock_{hashlib.sha256(test_case['id'].encode()).hexdigest()[:8]}",
                    "pdf_hash": hashlib.sha256(test_case.get("content", "").encode()).hexdigest(),
                },
                "mock": True,
            }
        else:
            # Live mode - use real TestClient
            if not test_client:
                return {"status": 500, "error": "TestClient not available in live mode"}
            payload = {
                "content": test_case.get("content", ""),
                "metadata": test_case.get("metadata", {}),
            }
            if test_case.get("real_pdf"):
                # For real PDFs, read actual file content
                pdf_path = Path(test_case["path"])
                try:
                    payload["content"] = pdf_path.read_text(encoding="utf-8")
                except Exception as e:
                    return {"status": 500, "error": f"Failed to read PDF: {e}"}
            return self._make_request(test_client, "POST", "/ingest", payload)

    def _run_detect_entity(self, entity_id: str, test_client: Optional[TestClient]) -> Dict[str, Any]:
        """Run detect entity step - POST /detect-entity"""
        if not test_client:
            return {"status": 500, "error": "TestClient not available"}
        payload = {"entity_id": entity_id}
        return self._make_request(test_client, "POST", "/detect-entity", payload)

    def _run_suggest_mappings(self, entity_id: str, test_client: Optional[TestClient]) -> Dict[str, Any]:
        """Run suggest mappings step - POST /suggest-mappings"""
        if not test_client:
            return {"status": 500, "error": "TestClient not available"}
        payload = {"entity_id": entity_id}
        return self._make_request(test_client, "POST", "/suggest-mappings", payload)

    def _run_compile(self, entity_id: str, test_client: Optional[TestClient]) -> Dict[str, Any]:
        """Run compile step - POST /compile"""
        if not test_client:
            return {"status": 500, "error": "TestClient not available"}
        payload = {"entity_id": entity_id}
        return self._make_request(test_client, "POST", "/compile", payload)

    def _run_export_pdf(self, entity_id: str, test_client: Optional[TestClient]) -> Dict[str, Any]:
        """Run export PDF step - GET /export/pdf"""
        if not test_client:
            return {"status": 500, "error": "TestClient not available"}
        params = {"entity_id": entity_id}
        # GET request uses params instead of json
        response = getattr(test_client, "get")("/export/pdf", params=params)
        return {
            "status": response.status_code,
            "content": response.json() if response.status_code != 204 else None,
            "headers": dict(response.headers),
        }

    def _grade_test(
        self,
        test_case: Dict[str, Any],
        ingest_res: Dict[str, Any],
        detect_res: Dict[str, Any],
        mappings_res: Dict[str, Any],
        compile_res: Dict[str, Any],
        export_res: Dict[str, Any],
    ) -> Tuple[float, Dict[str, Any]]:
        """Grade test results with 0-5 partial credit.

        Credit criteria:
        - Dr == Cr (2 points)
        - Valid entity detected (1 point)
        - Valid mappings/quarantine (1 point)
        - No dropped ledgers & Assets == L+E (1 point)
        - Readable exported PDF with totals (1 point)
        """
        score = 0.0
        breakdown = {
            "dr_eq_cr": 0.0,
            "valid_entity": 0.0,
            "valid_mappings": 0.0,
            "assets_balance": 0.0,
            "exported_pdf": 0.0,
        }

        # Check Dr == Cr (2 points)
        try:
            ledgers = detect_res.get("content", {}).get("ledgers", [])
            dr_total = sum(l.get("dr", 0) for l in ledgers)
            cr_total = sum(l.get("cr", 0) for l in ledgers)
            if abs(dr_total - cr_total) < 0.01:  # Allow small floating point error
                breakdown["dr_eq_cr"] = 2.0
                score += 2.0
        except Exception:
            pass

        # Check valid entity (1 point)
        try:
            entity_data = ingest_res.get("content", {})
            if entity_data.get("entity_id") and len(entity_data.get("entity_id", "")) > 0:
                breakdown["valid_entity"] = 1.0
                score += 1.0
        except Exception:
            pass

        # Check valid mappings/quarantine (1 point)
        try:
            mappings_data = mappings_res.get("content", {})
            mappings = mappings_data.get("mappings", [])
            quarantined = mappings_data.get("quarantined", [])
            if isinstance(mappings, list) and len(mappings) > 0:
                breakdown["valid_mappings"] = 0.5
                score += 0.5
            if isinstance(quarantined, list):
                breakdown["valid_mappings"] = max(breakdown["valid_mappings"], 0.5)
                score += 0.5
        except Exception:
            pass

        # Check assets balance (1 point)
        try:
            assets = compile_res.get("content", {}).get("assets", {})
            liabilities = compile_res.get("content", {}).get("liabilities", {})
            equity = compile_res.get("content", {}).get("equity", {})
            total_assets = sum(assets.get("values", [{}])[0].get("value", 0) for asset in assets.get("values", []))
            total_liabilities = sum(liab.get("value", 0) for liab in liabilities.get("values", [{}]))
            total_equity = sum(eq.get("value", 0) for eq in equity.get("values", [{}]))
            if abs(total_assets - (total_liabilities + total_equity)) < 0.01:
                breakdown["assets_balance"] = 1.0
                score += 1.0
        except Exception:
            pass

        # Check exported PDF (1 point)
        try:
            export_content = export_res.get("content", {})
            if export_content and isinstance(export_content, dict):
                pdf_text = export_content.get("content", "")
                totals_present = "TOTAL" in pdf_text.upper() or "ASSETS" in pdf_text.upper()
                if pdf_text and len(pdf_text) > 100 and totals_present:
                    breakdown["exported_pdf"] = 1.0
                    score += 1.0
        except Exception:
            pass

        # Cap at 5.0
        score = min(score, 5.0)
        return score, breakdown

    def _save_trace(
        self,
        trace_dir: Path,
        test_case: Dict[str, Any],
        result: Dict[str, Any],
        ingest_res: Dict[str, Any],
        detect_res: Dict[str, Any],
        mappings_res: Dict[str, Any],
        compile_res: Dict[str, Any],
        export_res: Dict[str, Any],
    ) -> None:
        """Save detailed trace files for analysis."""
        timestamp = datetime.now().isoformat()

        # Save step responses
        trace_dir.mkdir(parents=True, exist_ok=True)

        def _save_json(name: str, data: Any) -> None:
            path = trace_dir / f"{name}.json"
            with open(path, "w") as f:
                json.dump({"timestamp": timestamp, "data": data}, f, indent=2)

        _save_json("test_case", test_case)
        _save_json("result", result)
        _save_json("ingest_response", ingest_res)
        _save_json("detect_response", detect_res)
        _save_json("mappings_response", mappings_res)
        _save_json("compile_response", compile_res)
        _save_json("export_response", export_res)

        # Create a combined trace summary
        summary = {
            "trace_id": result["trace_id"],
            "test_id": test_case["id"],
            "type": test_case["type"],
            "score": result["score"],
            "passed": result["passed"],
            "steps": list(result["steps"].keys()),
            "errors": result["errors"],
            "timestamp": timestamp,
        }
        with open(trace_dir / "trace_summary.json", "w") as f:
            json.dump(summary, f, indent=2)

    def _generate_trace_id(self, test_id: str) -> str:
        """Generate trace ID with timestamp."""
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        return f"pdf_e2e_{test_id}_{timestamp}"


# Register the suite
suite_cls = PDF_E2E_Suite
register_suite(suite_cls)
