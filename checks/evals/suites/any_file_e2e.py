# checks/evals/suites/any_file_e2e.py
"""Unified any-file end-to-end evaluation suite.

Covers every committed input under `datasets/dev_corpus/`: all 28 PDFs
(14 digital + 14 scanned) and all 10 Excel workbooks (.xlsx/.xls), plus the 3
negative 422 cases. Each trial drives the real FastAPI TestClient through
`/ingest -> /detect-entity -> /suggest-mappings -> /compile -> /export/pdf` with
fresh state per trial and 0-5 partial-credit grading.

The suite fails closed on any unhandled extension: a file whose suffix is not
`.pdf`, `.xlsx`, or `.xls` is reported as an explicit `unsupported_extension`
failure instead of being silently skipped.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

from fastapi.testclient import TestClient

from checks.evals.suites.pdf_e2e import PDF_E2E_Suite, _build_negative_pdf_bytes

SUPPORTED_SUFFIXES = {".pdf", ".xlsx", ".xls"}
CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".xls": "application/vnd.ms-excel",
}


class AnyFileE2E_Suite(PDF_E2E_Suite):
    """PDF + Excel end-to-end pipeline suite over the whole dev corpus."""

    TRACE_PREFIX = "any_file_e2e"

    def __init__(self) -> None:
        super().__init__()
        self.name = "any_file_e2e"
        self.description = "Any-file (PDF + Excel) End-to-End Pipeline Test Suite"

    def load_test_cases(self, mode: str) -> List[Dict[str, Any]]:
        """Load every dev_corpus PDF and Excel workbook plus the 3 negative 422 cases."""
        test_cases: List[Dict[str, Any]] = []
        corpus_dir = self.test_data_dir
        inputs = sorted(
            (path for path in corpus_dir.rglob("*") if path.is_file()),
            key=lambda path: (path.parent.name, path.name),
        )

        seen_ids: set[str] = set()
        for path in inputs:
            if "holdout" in str(path).lower():
                continue
            suffix = path.suffix.lower()
            if suffix not in SUPPORTED_SUFFIXES:
                # Fail closed: surface the unsupported input rather than skipping it.
                test_id = f"unsupported_{path.stem}".replace("-", "_")
                if test_id in seen_ids:
                    continue
                seen_ids.add(test_id)
                test_cases.append(
                    {
                        "id": test_id,
                        "type": "unsupported",
                        "mode": mode,
                        "description": f"Unsupported extension: {path.parent.name}/{path.name}",
                        "path": str(path),
                        "unsupported_suffix": suffix,
                    }
                )
                continue
            test_id = path.stem.replace("-", "_")
            if test_id in seen_ids:
                continue
            seen_ids.add(test_id)
            test_cases.append(
                {
                    "id": test_id,
                    "type": "real",
                    "mode": mode,
                    "description": f"Input: {path.parent.name}/{path.name}",
                    "path": str(path),
                    "real_file": True,
                    "extension": suffix,
                }
            )

        for negative in self.negative_cases:
            test_cases.append(dict(negative))

        test_cases.sort(key=lambda item: (0 if item.get("type") == "real" else 1, item.get("id", "")))
        return test_cases

    def _run_ingest(
        self,
        test_case: Dict[str, Any],
        mode: str,
        test_client: TestClient,
    ) -> Dict[str, Any]:
        """Run Step 1: POST /ingest with the input's real bytes and extension-aware filename."""
        if test_case.get("type") == "negative":
            raw = _build_negative_pdf_bytes(test_case["pdf_kind"])
            filename = f"{test_case['id']}.pdf"
            content_type = CONTENT_TYPES[".pdf"]
        elif test_case.get("type") == "unsupported":
            raw = Path(test_case["path"]).read_bytes()
            filename = Path(test_case["path"]).name
            content_type = "application/octet-stream"
        else:
            path = Path(test_case["path"])
            raw = path.read_bytes()
            filename = path.name
            content_type = CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")

        return self._make_request(
            test_client,
            "POST",
            "/ingest",
            files={"file": (filename, raw, content_type)},
            form_data={"source_doc_id": test_case["id"], "user_id": f"eval-{mode}"},
        )


suite_cls = AnyFileE2E_Suite
