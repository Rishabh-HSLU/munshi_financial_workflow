# checks/evals/suites/pdf_e2e.py
"""PDF end-to-end evaluation suite.

Implements comprehensive testing of the PDF processing pipeline through the
real FastAPI TestClient (`/ingest -> /detect-entity -> /suggest-mappings ->
/compile -> /export/pdf`). Tests all 28 PDFs from `datasets/dev_corpus/` plus
3 negative 422 cases with fresh state per trial and 0-5 partial-credit grading.
"""

from __future__ import annotations

from contextlib import ExitStack
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import traceback
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import patch
import uuid

from fastapi.testclient import TestClient
import pymupdf

from checks.evals.ocr_cache import use_stage1_ocr_cache
from checks.evals.suites.base import BaseSuite, route_ai_usage_ledger

ZERO = Decimal("0")


def _build_negative_pdf_bytes(kind: str) -> bytes:
    """Create minimal valid in-memory PDF bytes for negative 422 test cases."""
    with pymupdf.open() as doc:
        page = doc.new_page(width=595, height=842)
        if kind == "opening_diff":
            page.insert_text((45, 50), "Negative Test Corp", fontsize=11, fontname="helv")
            page.insert_text((45, 68), "01-04-2025 to 31-03-2026", fontsize=10, fontname="helv")
            page.insert_text((45, 95), "Particulars", fontsize=10, fontname="hebo")
            page.insert_text((340, 95), "Debit", fontsize=10, fontname="hebo")
            page.insert_text((450, 95), "Credit", fontsize=10, fontname="hebo")
            page.insert_text((45, 118), "Cash", fontsize=10, fontname="helv")
            page.insert_text((340, 118), "100.00", fontsize=10, fontname="helv")
            page.insert_text((45, 136), "Difference in Opening Balances", fontsize=10, fontname="helv")
            page.insert_text((450, 136), "100.00", fontsize=10, fontname="helv")
        elif kind == "non_tb":
            page.insert_text((45, 50), "Field", fontsize=10, fontname="hebo")
            page.insert_text((260, 50), "Value", fontsize=10, fontname="hebo")
            page.insert_text((45, 75), "Entity", fontsize=10, fontname="helv")
            page.insert_text((260, 75), "Example Non-TB Corp", fontsize=10, fontname="helv")
            page.insert_text((45, 95), "Purpose", fontsize=10, fontname="helv")
            page.insert_text((260, 95), "Cover memorandum without trial balance", fontsize=10, fontname="helv")
            page.insert_text((45, 115), "Status", fontsize=10, fontname="helv")
            page.insert_text((260, 115), "Draft", fontsize=10, fontname="helv")
        elif kind == "blank":
            pass
        else:
            raise ValueError(f"Unknown negative PDF kind: {kind!r}")
        return doc.tobytes()


def _extract_error_detail(response: Dict[str, Any]) -> str:
    content = response.get("content")
    if isinstance(content, dict):
        for key in ("detail", "rejection_reason", "reason", "message"):
            val = content.get(key)
            if val:
                return str(val)
        return json.dumps(content)
    if content:
        return str(content)
    return str(response.get("error", ""))


def _classify_ingest_failure(status: int, detail: str) -> str:
    lowered = detail.lower()
    if "stage 2 llm" in lowered or "deterministic fast-path" in lowered:
        return "stage2_schema_ai_required"
    if "no monetary trial balance" in lowered or "metadata" in lowered or "no extractable table" in lowered:
        return "stage2_non_tb_rejected"
    if "max_crops_per_file" in lowered:
        return "stage4_crop_limit_exceeded"
    if "stage 4" in lowered or "stage 3" in lowered:
        return "stage4_repair_rejected"
    if "opening balance" in lowered:
        return "opening_difference_rejected"
    if "aigatewayerror" in lowered or "ai provider" in lowered or "ai_base_url" in lowered:
        return "ai_gateway_error"
    return f"ingest_http_{status}"


def _mock_f6_payload(
    ledger_context: Dict[str, str],
    entity_type: str,
    approved_bs_heads: List[str],
) -> Dict[str, Dict[str, Any]]:
    """Build deterministic valid F6 suggestions using the entity's approved heads."""
    allowed = set(approved_bs_heads) | {"Revenue", "Expenses"}
    capital_head = next(
        (
            head
            for head in (
                "Share capital",
                "Contribution",
                "Partners' capital accounts",
                "Proprietor's capital",
                "Capital fund",
            )
            if head in allowed
        ),
        approved_bs_heads[0],
    )
    fallback_asset = next(
        (h for h in ("Other current assets", "Other assets", "Cash and cash equivalents") if h in allowed),
        approved_bs_heads[-1],
    )
    fallback_liab = next(
        (h for h in ("Other current liabilities", "Other liabilities", "Trade payables") if h in allowed),
        approved_bs_heads[0],
    )
    rules = (
        (("cash", "bank", "petty cash"), "Cash and cash equivalents", "General"),
        (("debtor", "receivable"), "Trade receivables", "General"),
        (("creditor", "payable"), "Trade payables", "General"),
        (("stock", "inventory", "inventories"), "Inventories", "General"),
        (("capital", "share capital", "corpus", "fund", "reserve", "surplus"), capital_head, "General"),
        (("sales", "revenue", "income", "receipt", "fee", "grant", "tax", "interest received"), "Revenue", "General"),
        (("purchase", "wage", "salary", "salaries", "rent", "expense", "cost", "repair", "audit", "electricity", "printing"), "Expenses", "General"),
        (("loan", "borrowing", "overdraft"), next((h for h in ("Short-term borrowings", "Long-term borrowings") if h in allowed), fallback_liab), "General"),
        (("furniture", "equipment", "building", "land", "vehicle", "machinery", "fixed asset"), "Property, plant and equipment", "General"),
        (("investment", "fd", "deposit"), next((h for h in ("Current investments", "Investments") if h in allowed), fallback_asset), "General"),
    )
    result: Dict[str, Dict[str, Any]] = {}
    for name, ctx in ledger_context.items():
        lowered = name.casefold()
        chosen_head: Optional[str] = None
        chosen_sub = "General"
        for keywords, candidate, sub in rules:
            if candidate in allowed and any(kw in lowered for kw in keywords):
                chosen_head = candidate
                chosen_sub = sub
                break
        if chosen_head is None:
            # Infer normal side from CY debit/credit context string
            is_credit = False
            match = re.search(r"debit\s+([0-9.]+),\s*credit\s+([0-9.]+)", ctx)
            if match:
                try:
                    is_credit = Decimal(match.group(2)) > Decimal(match.group(1))
                except InvalidOperation:
                    is_credit = False
            chosen_head = fallback_liab if is_credit else fallback_asset
        result[name] = {
            "head": chosen_head,
            "sub_head": chosen_sub,
            "confidence": "0.85",
            "rationale": f"Offline deterministic mock mapping for {name}.",
        }
    return result


def _collect_compiled_ledgers(compile_data: Dict[str, Any]) -> set[str]:
    """Collect all leaf ledger account names from compiled sections, P&L, and quarantine."""
    found: set[str] = set()

    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return
        children = node.get("children")
        if children is None:
            name = node.get("name")
            if isinstance(name, str) and name.strip() and name != "Net profit or loss":
                found.add(name)
            return
        for child in children:
            walk(child)

    for section in compile_data.get("sections") or ():
        walk(section)
    walk(compile_data.get("profit_and_loss"))
    walk(compile_data.get("pending_ca_review"))
    return found


def _extract_pdf_text(pdf_bytes: bytes) -> str:
    if not pdf_bytes.startswith(b"%PDF"):
        return ""
    proc = subprocess.run(
        ["pdftotext", "-layout", "-", "-"],
        input=pdf_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", errors="replace")


def _safe_json_response(res: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if res is None:
        return None
    cleaned = {k: v for k, v in res.items() if k != "raw_bytes"}
    return cleaned


class PDF_E2E_Suite(BaseSuite):
    """PDF E2E evaluation suite.

    Tests the complete PDF processing pipeline through FastAPI TestClient:
    1. Ingest PDF via POST /ingest
    2. Detect entity via POST /detect-entity
    3. Suggest mappings via POST /suggest-mappings
    4. Compile via POST /compile
    5. Export PDF via POST /export/pdf

    Includes 28 real PDFs from datasets/dev_corpus/ and 3 negative 422 cases.
    """

    TRACE_PREFIX = "pdf_e2e"

    def __init__(self) -> None:
        super().__init__()
        self.name = "pdf_e2e"
        self.description = "PDF End-to-End Pipeline Test Suite"
        self.negative_cases: List[Dict[str, Any]] = [
            {
                "id": "negative_422_opening_diff",
                "type": "negative",
                "description": "Opening Difference PDF - should return 422",
                "mode": "both",
                "pdf_kind": "opening_diff",
                "expected_reason_pattern": r"opening\s+balance|difference\s+in\s+opening",
            },
            {
                "id": "negative_422_non_tb",
                "type": "negative",
                "description": "Non-TB PDF - should return 422",
                "mode": "both",
                "pdf_kind": "non_tb",
                "expected_reason_pattern": r"metadata|not\s+a\s+trial\s+balance|no\s+monetary|no\s+extractable|could\s+not\s+find",
            },
            {
                "id": "negative_422_blank",
                "type": "negative",
                "description": "Blank PDF - should return 422",
                "mode": "both",
                "pdf_kind": "blank",
                "expected_reason_pattern": r"no\s+extractable|no\s+monetary|no\s+pages|metadata",
            },
        ]

    def load_test_cases(self, mode: str) -> List[Dict[str, Any]]:
        """Load 28 dev_corpus PDF test cases + 3 negative 422 cases."""
        test_cases: List[Dict[str, Any]] = []
        dev_corpus_dir = self.test_data_dir
        pdf_paths = sorted(
            dev_corpus_dir.rglob("*.pdf"),
            key=lambda p: (p.parent.name, p.name),
        )

        for pdf_path in pdf_paths:
            if "holdout" in str(pdf_path).lower():
                continue
            test_id = pdf_path.stem.replace("-", "_")
            test_cases.append(
                {
                    "id": test_id,
                    "type": "real",
                    "mode": mode,
                    "description": f"PDF: {pdf_path.parent.name}/{pdf_path.name}",
                    "path": str(pdf_path),
                    "real_pdf": True,
                }
            )

        for negative in self.negative_cases:
            test_cases.append(dict(negative))

        test_cases.sort(key=lambda x: (0 if x.get("type") == "real" else 1, x.get("id", "")))
        return test_cases

    def run(
        self,
        test_case: Dict[str, Any],
        mode: str,
        test_client: Optional[TestClient] = None,
        *,
        trial_index: int = 1,
        ocr_cache: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Run a single PDF E2E trial with fresh state and 0-5 partial-credit grading."""
        trace_id = f"{self.TRACE_PREFIX}_{test_case['id']}_t{trial_index}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{uuid.uuid4().hex[:6]}"
        trace_dir = Path("reports/eval_traces") / trace_id
        trace_dir.mkdir(parents=True, exist_ok=True)

        result: Dict[str, Any] = {
            "id": test_case["id"],
            "trial_index": trial_index,
            "type": test_case["type"],
            "mode": mode,
            "stage": "ingest",
            "status": "failed",
            "failure_type": None,
            "passed": False,
            "score": 0.0,
            "credit_breakdown": {},
            "steps": {},
            "stage_usage": {},
            "errors": [],
            "cost_inr": "0",
            "trace_id": trace_id,
        }

        ingest_res: Optional[Dict[str, Any]] = None
        detect_res: Optional[Dict[str, Any]] = None
        mappings_res: Optional[Dict[str, Any]] = None
        compile_res: Optional[Dict[str, Any]] = None
        export_res: Optional[Dict[str, Any]] = None

        if test_case.get("type") == "unsupported":
            result["stage"] = "ingest"
            result["failure_type"] = "unsupported_extension"
            result["errors"].append(
                f"Unsupported input extension {test_case.get('unsupported_suffix')!r}: {test_case.get('path')}"
            )
            self._save_trace(trace_dir, test_case, result, None, None, None, None, None)
            return result

        env_keys = (
            "AI_PROVIDER",
            "AI_MOCK_RESPONSE",
            "AI_USAGE_LEDGER",
            "USD_TO_INR_RATE",
            "STAGE2_SCHEMA_CACHE_DIR",
            "STAGE4_CROP_CACHE_DIR",
            "OMP_THREAD_LIMIT",
        )
        saved_env = {k: os.environ.get(k) for k in env_keys}
        usage_ledger_path = trace_dir / "usage.jsonl"

        stage_stats: Dict[str, Any] = {
            "stage1_ran": False,
            "stage2_ran": False,
            "stage2_source": None,
            "stage3_ran": False,
            "stage4_ran": False,
        }
        use_cache = (
            (os.getenv("EVAL_OCR_CACHE", "1").strip() != "0" if ocr_cache is None else ocr_cache)
            and test_case.get("type") == "real"
        )

        try:
            with TemporaryDirectory() as trial_tmp, ExitStack() as stack:
                tmp_path = Path(trial_tmp)
                os.environ["OMP_THREAD_LIMIT"] = "1"
                os.environ["AI_USAGE_LEDGER"] = str(usage_ledger_path)
                # Parallel live trials run in threads of one process; the context
                # value keeps per-trial usage records in the right ledger.
                stack.enter_context(route_ai_usage_ledger(usage_ledger_path))
                os.environ["STAGE2_SCHEMA_CACHE_DIR"] = str(tmp_path / "stage2_cache")
                os.environ["STAGE4_CROP_CACHE_DIR"] = str(tmp_path / "stage4_cache")
                os.environ.pop("AI_MOCK_RESPONSE", None)
                if mode == "mock":
                    os.environ["AI_PROVIDER"] = "mock"
                    os.environ["USD_TO_INR_RATE"] = "85.00"
                else:
                    os.environ["AI_PROVIDER"] = "live"

                stack.enter_context(use_stage1_ocr_cache(enabled=use_cache))

                from src.ingest import stage4_repair

                orig_stage1 = stage4_repair.extract_document_geometry
                orig_stage2 = stage4_repair.map_column_schema
                orig_stage3 = stage4_repair.reconcile_stage3
                orig_stage4 = stage4_repair.repair_stage4

                def _tracked_stage1(*args: Any, **kwargs: Any) -> Any:
                    stage_stats["stage1_ran"] = True
                    return orig_stage1(*args, **kwargs)

                def _tracked_stage2(*args: Any, **kwargs: Any) -> Any:
                    stage_stats["stage2_ran"] = True
                    schema = orig_stage2(*args, **kwargs)
                    stage_stats["stage2_source"] = getattr(schema, "schema_source", None)
                    return schema

                def _tracked_stage3(*args: Any, **kwargs: Any) -> Any:
                    stage_stats["stage3_ran"] = True
                    return orig_stage3(*args, **kwargs)

                def _tracked_stage4(*args: Any, **kwargs: Any) -> Any:
                    stage_stats["stage4_ran"] = True
                    return orig_stage4(*args, **kwargs)

                stack.enter_context(patch.object(stage4_repair, "extract_document_geometry", _tracked_stage1))
                stack.enter_context(patch.object(stage4_repair, "map_column_schema", _tracked_stage2))
                stack.enter_context(patch.object(stage4_repair, "reconcile_stage3", _tracked_stage3))
                stack.enter_context(patch.object(stage4_repair, "repair_stage4", _tracked_stage4))

                if test_client is None:
                    from src.api.main import app

                    client = stack.enter_context(TestClient(app, raise_server_exceptions=False))
                else:
                    client = test_client

                # Step 1: POST /ingest
                ingest_res = self._run_ingest(test_case, mode, client)
                result["steps"]["ingest"] = _safe_json_response(ingest_res)

                if test_case["type"] == "negative":
                    detail = _extract_error_detail(ingest_res)
                    pattern = test_case.get("expected_reason_pattern", "")
                    status_ok = ingest_res.get("status") == 422
                    reason_ok = bool(re.search(pattern, detail, re.I)) if pattern else True
                    if status_ok and reason_ok:
                        result["passed"] = True
                        result["status"] = "passed"
                        result["score"] = 5.0
                        result["credit_breakdown"] = {"negative_422_rejected": 5.0}
                    else:
                        result["failure_type"] = (
                            "negative_422_wrong_status" if not status_ok else "negative_422_unexpected_reason"
                        )
                        result["credit_breakdown"] = {"negative_422_rejected": 0.0}
                        result["errors"].append(
                            f"Expected HTTP 422 matching {pattern!r}, got status={ingest_res.get('status')} detail={detail!r}"
                        )
                    return result

                if ingest_res.get("status") != 200:
                    detail = _extract_error_detail(ingest_res)
                    result["stage"] = "ingest"
                    result["failure_type"] = _classify_ingest_failure(ingest_res.get("status", 500), detail)
                    result["errors"].append(f"Ingest failed ({ingest_res.get('status')}): {detail[:300]}")
                    score, breakdown = self._grade_test(
                        test_case, ingest_res, detect_res, mappings_res, compile_res, export_res
                    )
                    result["score"] = score
                    result["credit_breakdown"] = breakdown
                    return result

                trial_balance = ingest_res.get("content") or {}
                lines = trial_balance.get("lines") or []
                if not lines:
                    result["stage"] = "ingest"
                    result["failure_type"] = "ingest_empty_lines"
                    result["errors"].append("Ingest returned 200 with zero ledger lines")
                    score, breakdown = self._grade_test(
                        test_case, ingest_res, detect_res, mappings_res, compile_res, export_res
                    )
                    result["score"] = score
                    result["credit_breakdown"] = breakdown
                    return result

                # Step 2: POST /detect-entity
                result["stage"] = "detect_entity"
                detect_res = self._run_detect_entity(trial_balance, client)
                result["steps"]["detect_entity"] = _safe_json_response(detect_res)

                if detect_res.get("status") != 200:
                    detail = _extract_error_detail(detect_res)
                    result["failure_type"] = "detect_entity_failed"
                    result["errors"].append(f"Detect entity failed ({detect_res.get('status')}): {detail[:300]}")
                    score, breakdown = self._grade_test(
                        test_case, ingest_res, detect_res, mappings_res, compile_res, export_res
                    )
                    result["score"] = score
                    result["credit_breakdown"] = breakdown
                    return result

                detect_data = detect_res.get("content") or {}
                schemas = detect_data.get("schemas") or {}
                entity_type = "proprietorship" if detect_data.get("ambiguous") else detect_data.get("entity_type")
                if not entity_type or entity_type not in schemas:
                    result["failure_type"] = "detect_entity_invalid_schema"
                    result["errors"].append(f"Invalid entity_type {entity_type!r} from /detect-entity")
                    score, breakdown = self._grade_test(
                        test_case, ingest_res, detect_res, mappings_res, compile_res, export_res
                    )
                    result["score"] = score
                    result["credit_breakdown"] = breakdown
                    return result

                # Step 3: POST /suggest-mappings
                result["stage"] = "suggest_mappings"
                ledger_context = {
                    line["account_name"]: f"CY debit {line['current_year_debit']}, credit {line['current_year_credit']}"
                    for line in lines
                }
                source_doc_id = str(lines[0].get("source_doc_id") or test_case["id"])
                approved_heads = list(schemas[entity_type].get("heads", []))

                if mode == "mock":
                    os.environ["AI_MOCK_RESPONSE"] = json.dumps(
                        _mock_f6_payload(ledger_context, entity_type, approved_heads)
                    )
                try:
                    mappings_res = self._run_suggest_mappings(
                        ledger_context=ledger_context,
                        entity_type=entity_type,
                        user_id=f"eval-{mode}",
                        source_doc_id=source_doc_id,
                        test_client=client,
                    )
                finally:
                    os.environ.pop("AI_MOCK_RESPONSE", None)

                result["steps"]["suggest_mappings"] = _safe_json_response(mappings_res)
                if mappings_res.get("status") != 200:
                    detail = _extract_error_detail(mappings_res)
                    result["failure_type"] = "suggest_mappings_failed"
                    result["errors"].append(f"Suggest mappings failed ({mappings_res.get('status')}): {detail[:300]}")
                    score, breakdown = self._grade_test(
                        test_case, ingest_res, detect_res, mappings_res, compile_res, export_res
                    )
                    result["score"] = score
                    result["credit_breakdown"] = breakdown
                    return result

                # Step 4: POST /compile
                result["stage"] = "compile"
                suggestions_list = (mappings_res.get("content") or {}).get("suggestions") or []
                compile_payload, compile_res = self._run_compile(
                    trial_balance=trial_balance,
                    entity_type=entity_type,
                    suggestions=suggestions_list,
                    schemas=schemas,
                    test_client=client,
                )
                result["steps"]["compile"] = _safe_json_response(compile_res)

                if compile_res.get("status") != 200:
                    detail = _extract_error_detail(compile_res)
                    result["failure_type"] = "compile_failed"
                    result["errors"].append(f"Compile failed ({compile_res.get('status')}): {detail[:300]}")
                    score, breakdown = self._grade_test(
                        test_case, ingest_res, detect_res, mappings_res, compile_res, export_res
                    )
                    result["score"] = score
                    result["credit_breakdown"] = breakdown
                    return result

                # Step 5: POST /export/pdf
                result["stage"] = "export_pdf"
                compile_data = compile_res.get("content") or {}
                export_res = self._run_export_pdf(
                    compile_payload=compile_payload,
                    compile_data=compile_data,
                    entity_type=entity_type,
                    test_client=client,
                )
                result["steps"]["export_pdf"] = _safe_json_response(export_res)

                score, breakdown = self._grade_test(
                    test_case, ingest_res, detect_res, mappings_res, compile_res, export_res
                )
                result["score"] = score
                result["credit_breakdown"] = breakdown

                if export_res.get("status") != 200:
                    detail = _extract_error_detail(export_res)
                    result["failure_type"] = "export_pdf_failed"
                    result["errors"].append(f"Export PDF failed ({export_res.get('status')}): {detail[:300]}")
                    return result

                invariants_ok = (
                    breakdown.get("dr_eq_cr", 0.0) >= 1.0
                    and breakdown.get("assets_and_ledgers", 0.0) >= 1.0
                    and breakdown.get("exported_pdf", 0.0) >= 1.0
                )
                if breakdown.get("dr_eq_cr", 0.0) < 1.0:
                    result["failure_type"] = "ingest_imbalanced"
                    result["errors"].append("Ingested Trial Balance failed Dr == Cr check")
                elif breakdown.get("assets_and_ledgers", 0.0) < 1.0:
                    result["failure_type"] = "compile_reconciliation_or_dropped_ledgers"
                    result["errors"].append("Compiled statement dropped ledgers or failed Assets == L+E")
                elif breakdown.get("exported_pdf", 0.0) < 1.0:
                    result["failure_type"] = "export_pdf_unreadable"
                    result["errors"].append("Exported PDF failed readability or totals check")

                if score >= 3.0 and export_res.get("status") == 200 and invariants_ok:
                    result["passed"] = True
                    result["status"] = "passed"
                else:
                    result["passed"] = False
                    result["status"] = "failed"
                    if not result["failure_type"]:
                        result["failure_type"] = "score_below_threshold"

        except Exception as exc:
            result["failure_type"] = result.get("failure_type") or "unhandled_exception"
            result["errors"].append(f"Exception: {exc}")
            result["traceback"] = traceback.format_exc()
        finally:
            by_feature_calls: Dict[str, int] = {}
            by_feature_cost: Dict[str, Decimal] = {}
            total_inr = ZERO
            if usage_ledger_path.is_file():
                for line in usage_ledger_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        entry = json.loads(line)
                        feat = str(entry.get("feature") or "unknown")
                        cost = Decimal(str(entry.get("inr_cost", "0")))
                        by_feature_calls[feat] = by_feature_calls.get(feat, 0) + 1
                        by_feature_cost[feat] = by_feature_cost.get(feat, ZERO) + cost
                        total_inr += cost
                    except Exception:
                        pass
            result["cost_inr"] = str(total_inr)

            s2_calls = by_feature_calls.get("stage2_schema", 0)
            s2_cost = by_feature_cost.get("stage2_schema", ZERO)
            s2_ai = s2_calls > 0 or stage_stats.get("stage2_source") in ("command_a_cached", "command_a_live")
            s4_calls = by_feature_calls.get("F3", 0)
            s4_cost = by_feature_cost.get("F3", ZERO)
            s4_ran = bool(stage_stats.get("stage4_ran") or s4_calls > 0)
            f6_calls = by_feature_calls.get("F6", 0)
            f6_cost = by_feature_cost.get("F6", ZERO)

            stage_usage: Dict[str, Dict[str, Any]] = {}
            if stage_stats.get("stage1_ran"):
                stage_usage["stage1_geometry"] = {"mode": "deterministic", "ai_calls": 0, "cost_inr": "0"}
            if stage_stats.get("stage2_ran"):
                stage_usage["stage2_schema"] = {
                    "mode": "ai" if s2_ai else "deterministic",
                    "ai_calls": s2_calls,
                    "cost_inr": str(s2_cost),
                }
            if stage_stats.get("stage3_ran"):
                stage_usage["stage3_reconcile"] = {"mode": "deterministic", "ai_calls": 0, "cost_inr": "0"}
            if s4_ran:
                stage_usage["stage4_repair"] = {
                    "mode": "ai" if s4_calls > 0 else "deterministic",
                    "ai_calls": s4_calls,
                    "cost_inr": str(s4_cost),
                }
            if detect_res is not None:
                stage_usage["detect_entity"] = {"mode": "deterministic", "ai_calls": 0, "cost_inr": "0"}
            if mappings_res is not None or f6_calls > 0:
                stage_usage["suggest_mappings"] = {
                    "mode": "ai",
                    "ai_calls": f6_calls,
                    "cost_inr": str(f6_cost),
                }
            if compile_res is not None:
                stage_usage["compile"] = {"mode": "deterministic", "ai_calls": 0, "cost_inr": "0"}
            if export_res is not None:
                stage_usage["export_pdf"] = {"mode": "deterministic", "ai_calls": 0, "cost_inr": "0"}
            result["stage_usage"] = stage_usage

            for key, val in saved_env.items():
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val
            self._save_trace(
                trace_dir,
                test_case,
                result,
                _safe_json_response(ingest_res),
                _safe_json_response(detect_res),
                _safe_json_response(mappings_res),
                _safe_json_response(compile_res),
                _safe_json_response(export_res),
            )

        return result

    def _run_ingest(self, test_case: Dict[str, Any], mode: str, test_client: TestClient) -> Dict[str, Any]:
        """Run Step 1: POST /ingest with real multipart PDF bytes."""
        if test_case.get("type") == "negative":
            pdf_bytes = _build_negative_pdf_bytes(test_case["pdf_kind"])
            filename = f"{test_case['id']}.pdf"
        else:
            pdf_path = Path(test_case["path"])
            pdf_bytes = pdf_path.read_bytes()
            filename = pdf_path.name

        return self._make_request(
            test_client,
            "POST",
            "/ingest",
            files={"file": (filename, pdf_bytes, "application/pdf")},
            form_data={"source_doc_id": test_case["id"], "user_id": f"eval-{mode}"},
        )

    def _run_detect_entity(self, trial_balance: Dict[str, Any], test_client: TestClient) -> Dict[str, Any]:
        """Run Step 2: POST /detect-entity."""
        return self._make_request(
            test_client,
            "POST",
            "/detect-entity",
            data={"trial_balance": trial_balance},
        )

    def _run_suggest_mappings(
        self,
        *,
        ledger_context: Dict[str, str],
        entity_type: str,
        user_id: str,
        source_doc_id: str,
        test_client: TestClient,
    ) -> Dict[str, Any]:
        """Run Step 3: POST /suggest-mappings."""
        return self._make_request(
            test_client,
            "POST",
            "/suggest-mappings",
            data={
                "ledger_context": ledger_context,
                "entity_type": entity_type,
                "user_id": user_id,
                "source_doc_id": source_doc_id,
            },
        )

    def _run_compile(
        self,
        *,
        trial_balance: Dict[str, Any],
        entity_type: str,
        suggestions: List[Dict[str, Any]],
        schemas: Dict[str, Any],
        test_client: TestClient,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        """Run Step 4: POST /compile (trying final when clean, falling back to draft when quarantined)."""
        mappings: Dict[str, Dict[str, Any]] = {}
        compile_suggestions: List[Dict[str, Any]] = []
        needs_draft = any(
            line.get("account_name", "").strip().casefold() == "suspense a/c"
            for line in (trial_balance.get("lines") or [])
        )

        for row in suggestions:
            name = row.get("ledger_name")
            head = row.get("head")
            sub_head = row.get("sub_head") or "General"
            conf = str(row.get("confidence", "0"))
            compile_suggestions.append(
                {
                    "ledger_name": name,
                    "head": head,
                    "confidence": conf,
                    "sub_head": sub_head,
                }
            )
            if head is None or row.get("requires_review") or head == "Partners' drawings":
                needs_draft = True
            if head is not None and head != "Partners' drawings":
                mappings[name] = {
                    "head": head,
                    "sub_head": sub_head,
                    "is_contra": False,
                    "ca_approved": False,
                }

        partners: Optional[Dict[str, Dict[str, str]]] = None
        if entity_type in ("partnership", "llp"):
            partner_names = list((schemas.get(entity_type) or {}).get("partner_names") or ("Partner 1", "Partner 2"))
            if len(partner_names) == 2:
                partners = {
                    partner_names[0]: {"ratio_percent": "50"},
                    partner_names[1]: {"ratio_percent": "50"},
                }
            elif partner_names:
                partners = {partner_names[0]: {"ratio_percent": "100"}}

        payload: Dict[str, Any] = {
            "trial_balance": trial_balance,
            "entity_type": entity_type,
            "mappings": mappings,
            "partners": partners,
            "suggestions": compile_suggestions,
            "adjustments": [],
            "mode": "draft" if needs_draft else "final",
            "require_ca_approval": False,
        }
        response = self._make_request(test_client, "POST", "/compile", data=payload)
        if response.get("status") == 422 and payload["mode"] == "final":
            payload = dict(payload, mode="draft")
            response = self._make_request(test_client, "POST", "/compile", data=payload)
        return payload, response

    def _run_export_pdf(
        self,
        *,
        compile_payload: Dict[str, Any],
        compile_data: Dict[str, Any],
        entity_type: str,
        test_client: TestClient,
    ) -> Dict[str, Any]:
        """Run Step 5: POST /export/pdf and verify binary PDF bytes + Poppler text."""
        is_final = bool(compile_data.get("is_final_ready"))
        params: Dict[str, str] = {"allow_draft": "false" if is_final else "true"}
        if entity_type in ("company_schedule_iii", "llp"):
            params["layout"] = "vertical"
        if entity_type == "company_schedule_iii" and is_final:
            params["unit"] = "lakhs"

        res = self._make_request(
            test_client,
            "POST",
            "/export/pdf",
            data=compile_payload,
            params=params,
        )
        raw_bytes = res.pop("raw_bytes", b"") or b""
        starts_with_pdf = raw_bytes.startswith(b"%PDF")
        extracted_text = _extract_pdf_text(raw_bytes) if starts_with_pdf else ""
        res["content"] = {
            "size_bytes": len(raw_bytes),
            "starts_with_pdf": starts_with_pdf,
            "sha256": hashlib.sha256(raw_bytes).hexdigest() if raw_bytes else "",
            "text_length": len(extracted_text),
            "text_preview": extracted_text[:500],
            "has_totals": bool(re.search(r"\btotal\b|\bassets\b|\bbalance sheet\b", extracted_text, re.I)),
        }
        return res

    def _grade_test(
        self,
        test_case: Dict[str, Any],
        ingest_res: Optional[Dict[str, Any]],
        detect_res: Optional[Dict[str, Any]],
        mappings_res: Optional[Dict[str, Any]],
        compile_res: Optional[Dict[str, Any]],
        export_res: Optional[Dict[str, Any]],
    ) -> Tuple[float, Dict[str, float]]:
        """Grade test results with exact 0.0-5.0 partial credit across the 5 pipeline stages.

        Criteria (1.0 pt each, total = 5.0):
        - dr_eq_cr (1.0): /ingest 200 with lines (0.5) + exact Decimal Dr == Cr (0.5)
        - valid_entity (1.0): /detect-entity 200 with schemas (0.5) + unambiguous (0.5) or provisional fallback (0.25)
        - valid_mappings (1.0): /suggest-mappings 200 covering all ledgers (0.5) + valid taxonomy & confidences (0.5)
        - assets_and_ledgers (1.0): /compile 200 with zero dropped ledgers (0.5) + Assets == L+E / draft tie-out (0.5)
        - exported_pdf (1.0): /export/pdf 200 with %PDF bytes (0.5) + readable Poppler text with totals (0.5)
        """
        del test_case
        breakdown: Dict[str, float] = {
            "dr_eq_cr": 0.0,
            "valid_entity": 0.0,
            "valid_mappings": 0.0,
            "assets_and_ledgers": 0.0,
            "exported_pdf": 0.0,
        }

        tb_lines: List[Dict[str, Any]] = []
        if ingest_res and ingest_res.get("status") == 200:
            tb_data = ingest_res.get("content") or {}
            tb_lines = tb_data.get("lines") or []
            if isinstance(tb_lines, list) and tb_lines:
                breakdown["dr_eq_cr"] += 0.5
                try:
                    cy_dr = sum((Decimal(str(l["current_year_debit"])) for l in tb_lines), ZERO)
                    cy_cr = sum((Decimal(str(l["current_year_credit"])) for l in tb_lines), ZERO)
                    py_ok = True
                    if any(l.get("previous_year_debit") is not None for l in tb_lines):
                        py_dr = sum((Decimal(str(l["previous_year_debit"])) for l in tb_lines), ZERO)
                        py_cr = sum((Decimal(str(l["previous_year_credit"])) for l in tb_lines), ZERO)
                        py_ok = py_dr == py_cr
                    if cy_dr == cy_cr and cy_dr > ZERO and py_ok:
                        breakdown["dr_eq_cr"] += 0.5
                except (InvalidOperation, KeyError, TypeError):
                    pass

        resolved_entity: Optional[str] = None
        schemas: Dict[str, Any] = {}
        if detect_res and detect_res.get("status") == 200:
            d_data = detect_res.get("content") or {}
            schemas = d_data.get("schemas") or {}
            if isinstance(schemas, dict) and schemas:
                breakdown["valid_entity"] += 0.5
                ambiguous = bool(d_data.get("ambiguous"))
                resolved_entity = "proprietorship" if ambiguous else d_data.get("entity_type")
                if resolved_entity in schemas:
                    breakdown["valid_entity"] += 0.25 if ambiguous else 0.5

        if mappings_res and mappings_res.get("status") == 200:
            suggestions = (mappings_res.get("content") or {}).get("suggestions") or []
            expected_names = {l["account_name"] for l in tb_lines if "account_name" in l}
            returned_names = {s.get("ledger_name") for s in suggestions if isinstance(s, dict)}
            if expected_names and expected_names <= returned_names:
                breakdown["valid_mappings"] += 0.5
                allowed_heads = (
                    set((schemas.get(resolved_entity) or {}).get("heads", [])) | {"Revenue", "Expenses"}
                    if resolved_entity in schemas
                    else set()
                )
                valid_all = True
                for s in suggestions:
                    head = s.get("head")
                    try:
                        conf = Decimal(str(s.get("confidence", "")))
                    except InvalidOperation:
                        valid_all = False
                        break
                    if not (ZERO <= conf <= Decimal("1")):
                        valid_all = False
                        break
                    if head is not None and allowed_heads and head not in allowed_heads:
                        valid_all = False
                        break
                if valid_all:
                    breakdown["valid_mappings"] += 0.5

        if compile_res and compile_res.get("status") == 200:
            c_data = compile_res.get("content") or {}
            expected_names = {l["account_name"] for l in tb_lines if "account_name" in l}
            compiled_names = _collect_compiled_ledgers(c_data)
            if expected_names and expected_names <= compiled_names:
                breakdown["assets_and_ledgers"] += 0.5
            try:
                is_final = bool(c_data.get("is_final_ready"))
                diff = c_data.get("balance_difference") or {}
                pending = c_data.get("pending_ca_review")
                cy_diff = Decimal(str(diff["cy"]))
                pending_cy = Decimal(str(pending["amounts"]["cy"])) if pending else ZERO
                cy_balanced = (
                    Decimal(str(c_data["total_assets"]["cy"]))
                    == Decimal(str(c_data["total_equity_and_liabilities"]["cy"]))
                    and cy_diff == ZERO
                    if is_final
                    else (cy_diff + pending_cy) == ZERO
                )
                py_balanced = True
                if diff.get("py") is not None:
                    py_diff = Decimal(str(diff["py"]))
                    pending_py = Decimal(str(pending["amounts"]["py"])) if pending else ZERO
                    py_balanced = (
                        Decimal(str(c_data["total_assets"]["py"]))
                        == Decimal(str(c_data["total_equity_and_liabilities"]["py"]))
                        and py_diff == ZERO
                        if is_final
                        else (py_diff + pending_py) == ZERO
                    )
                if cy_balanced and py_balanced:
                    breakdown["assets_and_ledgers"] += 0.5
            except (InvalidOperation, KeyError, TypeError):
                pass

        if export_res and export_res.get("status") == 200:
            e_data = export_res.get("content") or {}
            if isinstance(e_data, dict) and e_data.get("starts_with_pdf"):
                breakdown["exported_pdf"] += 0.5
                if e_data.get("text_length", 0) > 50 and e_data.get("has_totals"):
                    breakdown["exported_pdf"] += 0.5

        score = round(min(sum(breakdown.values()), 5.0), 4)
        return score, breakdown

    def _save_trace(
        self,
        trace_dir: Path,
        test_case: Dict[str, Any],
        result: Dict[str, Any],
        ingest_res: Optional[Dict[str, Any]],
        detect_res: Optional[Dict[str, Any]],
        mappings_res: Optional[Dict[str, Any]],
        compile_res: Optional[Dict[str, Any]],
        export_res: Optional[Dict[str, Any]],
    ) -> None:
        """Save detailed JSON-safe trace files for every trial."""
        timestamp = datetime.now(timezone.utc).isoformat()
        trace_dir.mkdir(parents=True, exist_ok=True)

        def _save_json(name: str, data: Any) -> None:
            path = trace_dir / f"{name}.json"
            with path.open("w", encoding="utf-8") as handle:
                json.dump({"timestamp": timestamp, "data": data}, handle, indent=2)

        _save_json("test_case", test_case)
        _save_json("result", result)
        for step_name, payload in (
            ("ingest_response", ingest_res),
            ("detect_response", detect_res),
            ("mappings_response", mappings_res),
            ("compile_response", compile_res),
            ("export_response", export_res),
        ):
            if payload is not None:
                _save_json(step_name, payload)

        summary = {
            "trace_id": result["trace_id"],
            "test_id": test_case["id"],
            "trial_index": result.get("trial_index", 1),
            "type": test_case["type"],
            "stage": result.get("stage"),
            "status": result.get("status"),
            "failure_type": result.get("failure_type"),
            "score": result["score"],
            "passed": result["passed"],
            "cost_inr": result.get("cost_inr", "0"),
            "steps": list(result["steps"].keys()),
            "errors": result["errors"],
            "timestamp": timestamp,
        }
        with (trace_dir / "trace_summary.json").open("w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2)


suite_cls = PDF_E2E_Suite
