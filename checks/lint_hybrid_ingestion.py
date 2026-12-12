#!/usr/bin/env python3
"""Enforce 4-stage hybrid ingestion boundaries: Stage 1 & 3 stay AI-free; init stays offline."""

import ast
from datetime import date
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
SPEC = Path("docs/references/hybrid_ingestion_v2.md")
EXPECTED_STAGE_MODES = (
    ("ingest-v2-stage1", "deterministic"),
    ("ingest-v2-stage2", "hybrid"),
    ("ingest-v2-stage3", "deterministic"),
    ("ingest-v2-stage4", "hybrid"),
    ("corpus-accounting", "hybrid"),
)
DETERMINISTIC_STAGE_MARKERS = ("stage1", "stage_1", "geometry", "stage3", "stage_3", "reconcile", "dedup")
FORBIDDEN_DETERMINISTIC_IMPORTS = {
    "ai",
    "cohere",
    "openai",
    "anthropic",
    "httpx",
    "requests",
    "urllib",
    "urllib3",
    "aiohttp",
    "http.client",
    "socket",
    "google.generativeai",
    "google.genai",
}
FORBIDDEN_INLINE_CALLS = {"call_ai", "_call_provider", "suggest_head_mappings", "draft_adjustment_purpose"}
FORBIDDEN_INIT_PATTERNS = (
    re.compile(r"\bAI_PROVIDER\s*=\s*live\b", re.I),
    re.compile(r"--mode\s+live\b", re.I),
    # Assigning (not unsetting) a live key/endpoint/model in init.sh would
    # break offline isolation; the unset loop for AI_MODEL*/AI_BASE_URL*/
    # AI_API_KEY* is required and must not be flagged.
    re.compile(r"\b(?:export\s+)?AI_(?:API_KEY|BASE_URL|MODEL)[A-Z0-9_]*\s*="),
    re.compile(r"https?://", re.I),
)


def _is_deterministic_stage_path(relative: Path) -> bool:
    parts = [part.lower() for part in relative.parts]
    if relative.name == "excel_trial_balance.py":
        return True
    return any(marker in part for part in parts for marker in DETERMINISTIC_STAGE_MARKERS)


def _is_forbidden_import(name: str, *, allow_src_ai: bool = False) -> bool:
    if not name:
        return False
    normalized = name.lstrip(".")
    root_name = normalized.split(".", 1)[0]
    if not allow_src_ai and (
        name == "src.ai"
        or name.startswith("src.ai.")
        or normalized == "ai"
        or normalized.startswith("ai.")
    ):
        return True
    if name in FORBIDDEN_DETERMINISTIC_IMPORTS or root_name in FORBIDDEN_DETERMINISTIC_IMPORTS:
        return True
    parts = normalized.split(".")
    if any(part.startswith(("stage2", "stage_2", "stage4", "stage_4")) or part == "pdf_trial_balance" for part in parts):
        return True
    return False


def _node_imported_names(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom):
        module = node.module or ""
        if node.level and any(alias.name == "ai" for alias in node.names):
            return ["..ai"]
        if module == "src" and any(alias.name == "ai" for alias in node.names):
            return ["src.ai"]
        names = []
        if module:
            names.append(("." * node.level + module) if node.level else module)
        for alias in node.names:
            if (
                alias.name in FORBIDDEN_DETERMINISTIC_IMPORTS
                or alias.name.startswith(("stage2", "stage_2", "stage4", "stage_4"))
                or alias.name == "pdf_trial_balance"
            ):
                names.append(alias.name)
        return names
    return []


def spec_and_catalog_violations(root: Path) -> list[str]:
    violations = []
    spec_path = root / SPEC
    if not spec_path.is_file():
        violations.append(f"Missing hybrid ingestion specification: {SPEC}")
    else:
        text = spec_path.read_text(encoding="utf-8")
        for marker in ("Stage 1", "Stage 2", "Stage 3", "Stage 4", "<= 5", "Grand Total", "Decimal", "Command A", "pymupdf", "Tesseract"):
            if marker not in text:
                violations.append(f"{SPEC}: missing required contract section or token {marker!r}")

    catalog_path = root / "feature_list.json"
    if not catalog_path.is_file():
        violations.append("Missing feature_list.json")
        return violations
    features = json.loads(catalog_path.read_text(encoding="utf-8"))
    by_id = {str(item.get("id")): item for item in features}
    for feature_id, expected_mode in EXPECTED_STAGE_MODES:
        entry = by_id.get(feature_id)
        if entry is None:
            violations.append(f"Missing catalog entry {feature_id!r} in feature_list.json")
            continue
        if entry.get("mode") != expected_mode:
            violations.append(f"Catalog entry {feature_id!r} must have mode {expected_mode!r}, got {entry.get('mode')!r}")
        if type(entry.get("passes")) is not bool:
            violations.append(f"Catalog entry {feature_id!r} must have boolean passes flag")

    stage_ids = [item[0] for item in EXPECTED_STAGE_MODES[:4]]
    for prev_id, next_id in zip(stage_ids[:-1], stage_ids[1:], strict=True):
        if by_id.get(next_id, {}).get("passes") is True and by_id.get(prev_id, {}).get("passes") is not True:
            violations.append(f"Sequential ingestion rule broken: {next_id!r} cannot pass before {prev_id!r}")
    return violations


def stage_import_violations(root: Path) -> list[str]:
    violations = []
    src_root = root / "src"
    if not src_root.is_dir():
        return violations
    for path in sorted(src_root.rglob("*.py")):
        relative = path.relative_to(root)
        in_ai = (root / "src" / "ai") in path.parents or path == root / "src" / "ai"
        in_ingest = (root / "src" / "ingest") in path.parents
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as exc:
            violations.append(f"Cannot inspect {relative}: {exc}")
            continue

        if not in_ai:
            for node in ast.walk(tree):
                for name in _node_imported_names(node):
                    root_name = name.lstrip(".").split(".", 1)[0]
                    if root_name == "cohere":
                        violations.append(f"{relative}:{node.lineno}: Cohere import {name!r} is forbidden outside src/ai/")

        if not in_ingest:
            continue

        deterministic_file = _is_deterministic_stage_path(relative.relative_to("src/ingest"))
        for node in ast.walk(tree):
            if deterministic_file and isinstance(node, (ast.Import, ast.ImportFrom)):
                for name in _node_imported_names(node):
                    if _is_forbidden_import(name, allow_src_ai=False):
                        violations.append(f"{relative}:{node.lineno}: Stage 1/3 deterministic module must not import {name!r}")

            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fn_name = node.name.lower()
                if fn_name.startswith(("stage1", "stage_1", "stage3", "stage_3")):
                    for inner in ast.walk(node):
                        if isinstance(inner, (ast.Import, ast.ImportFrom)):
                            for name in _node_imported_names(inner):
                                if _is_forbidden_import(name, allow_src_ai=False):
                                    violations.append(f"{relative}:{inner.lineno}: {node.name} must not import {name!r}")
                        elif isinstance(inner, ast.Name) and inner.id in FORBIDDEN_INLINE_CALLS:
                            violations.append(f"{relative}:{inner.lineno}: {node.name} must not reference {inner.id!r}")
                        elif isinstance(inner, ast.Attribute) and inner.attr in FORBIDDEN_INLINE_CALLS:
                            violations.append(f"{relative}:{inner.lineno}: {node.name} must not reference {inner.attr!r}")
                        elif isinstance(inner, ast.Constant) and isinstance(inner.value, str) and "cohere" in inner.value.lower():
                            violations.append(f"{relative}:{inner.lineno}: {node.name} must not reference Cohere endpoint/model")
    return sorted(set(violations))


def init_offline_violations(root: Path) -> list[str]:
    violations = []
    init_path = root / "init.sh"
    if not init_path.is_file():
        return ["Missing init.sh"]
    script = init_path.read_text(encoding="utf-8")
    if not re.search(r"^\s*export\s+AI_PROVIDER=mock\b", script, re.M):
        violations.append("init.sh must explicitly export AI_PROVIDER=mock")
    if "lint_hybrid_ingestion.py" not in script:
        violations.append("init.sh must invoke checks/lint_hybrid_ingestion.py")
    for line_no, line in enumerate(script.splitlines(), 1):
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        for pattern in FORBIDDEN_INIT_PATTERNS:
            if pattern.search(stripped):
                violations.append(f"init.sh:{line_no}: forbidden live/network token matching {pattern.pattern!r}")
    return violations


def runtime_offline_check(root: Path) -> list[str]:
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from src.ingest.excel_trial_balance import read_excel_trial_balance
    from src.ingest.pdf_trial_balance import read_pdf_trial_balance

    original_urlopen = urllib.request.urlopen
    original_connect = socket.create_connection
    saved_env = {k: os.environ.get(k) for k in ("AI_PROVIDER", "AI_USAGE_LEDGER", "AI_MOCK_RESPONSE", "AI_MODEL")}

    def blocked(*_args, **_kwargs):
        raise AssertionError("Live network access is forbidden during offline ingestion sensor checks")

    urllib.request.urlopen = blocked
    socket.create_connection = blocked
    try:
        with tempfile.TemporaryDirectory() as temp:
            ledger = Path(temp) / "usage.jsonl"
            os.environ["AI_PROVIDER"] = "mock"
            os.environ["AI_USAGE_LEDGER"] = str(ledger)
            os.environ.pop("AI_MOCK_RESPONSE", None)

            excel = read_excel_trial_balance(
                root / "tests/fixtures/indian_trial_balance.xlsx",
                source_doc_id="offline-excel",
                financial_year_start=date(2025, 4, 1),
                financial_year_end=date(2026, 3, 31),
            )
            if not excel.lines or ledger.exists():
                return ["Excel ingestion must stay strictly offline with zero AI usage entries"]

            digital = read_pdf_trial_balance(
                root / "tests/fixtures/multipage_trial_balance.pdf",
                source_doc_id="offline-digital",
                user_id="offline-sensor",
                financial_year_start=date(2025, 4, 1),
                financial_year_end=date(2026, 3, 31),
            )
            if not digital.lines or ledger.exists():
                return ["Clean digital PDF ingestion must stay strictly offline with zero AI usage entries"]

            os.environ["AI_MOCK_RESPONSE"] = json.dumps({
                "grand_total": None,
                "rows": [
                    {"account_name": "Cash", "debit": "100", "credit": "0"},
                    {"account_name": "Capital", "debit": "0", "credit": "100"},
                ],
            })
            scanned = read_pdf_trial_balance(
                root / "tests/fixtures/blank_text_trial_balance.pdf",
                source_doc_id="offline-scan",
                user_id="offline-sensor",
                financial_year_start=date(2025, 4, 1),
                financial_year_end=date(2026, 3, 31),
            )
            if len(scanned.lines) != 2 or not ledger.exists():
                return ["Mock scanned PDF ingestion failed offline verification"]
            rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
            if len(rows) != 1 or rows[0]["inr_cost"] != "0":
                return ["Mock offline sensor run must record exactly one zero-cost usage row"]
    finally:
        urllib.request.urlopen = original_urlopen
        socket.create_connection = original_connect
        for key, value in saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
    return []


def main() -> int:
    violations = (
        spec_and_catalog_violations(ROOT)
        + stage_import_violations(ROOT)
        + init_offline_violations(ROOT)
        + runtime_offline_check(ROOT)
    )
    if violations:
        print("Hybrid ingestion v2 boundary sensor failed:")
        print("\n".join(violations))
        return 1
    print("Hybrid ingestion v2 boundaries & offline sensor: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
