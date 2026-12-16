#!/usr/bin/env python3
"""Sensor-first English-PDF bake-off: LlamaParse (Arm A) vs Datalab (Arms B1/B2).

Commit 1 builds only this harness under ``checks/`` (zero ``src/`` changes).

Arms
- Arm A:  current default, ``llamaparse-agentic``
  (``src.ingest.stage4_vision_extractors`` dispatches LlamaParse v2 ``agentic``).
- Arm B1: ``datalab-fast`` only.
- Arm B2: ``datalab-fast``, escalating to ``datalab-balanced`` ONLY when
  ``stage_b_solver.solve_extracted_table`` fails to produce a Rs.0.00 tie-out
  (``StageBSolverError``; truncated-trial-balance integrity blocks and plain
  extraction failures never escalate).

Modes (mutually exclusive, exactly one required)
- ``--dry-run``: 100% offline, Rs.0. Lists the English-PDF targets under the
  corpus dir (default ``datasets/dev_corpus/``) and verifies Arm A imports
  cleanly with the network blocked. Exits 0 when Arm A is importable and
  targets exist.
- ``--check-contract``: offline, Rs.0. Sensor assertions for the Commit 2
  ``src/`` contract: prints one PASS/FAIL line per assertion and exits 1 on
  any FAIL (never a traceback) so the gap is explicit, not hidden.
- ``--live [--limit N]`` (default N=5): runs the selected arms (default all
  three: A, B1, B2) on the first N English targets through
  ``stage_b_solver.solve_extracted_table`` and prints a Markdown summary
  table plus the full (untruncated) per-PDF solver error. Fails closed
  (exit 2, before any provider spend) when the Datalab contract, the
  LlamaParse key, or a positive ``USD_TO_INR_RATE`` is missing. Live mode is
  the only mode that reads the project ``.env`` (mirroring
  ``src/api/main.py``) or touches the network.

Shared options (all modes)
- ``--corpus-dir PATH`` (default ``datasets/dev_corpus``): any folder of
  PDFs, e.g. ``datasets/holdout_english``. Relative paths resolve against
  the project root; absolute paths are used as-is.
- ``--modality {all,scanned,digital}`` (default ``all``): offline Rs.0
  Stage A text-layer filter (``_collect_digital_spans`` +
  ``_is_digital_page`` from ``stage1_geometry``, the same gate
  ``triage_pdf`` applies first). ``scanned`` = pure scanned (zero digital
  pages); ``digital`` = at least one digital page.
- ``--arms A,B1,B2`` (default all three): comma-separated subset, e.g.
  ``--arms A,B1`` or ``--arms all``. Applies to ``--live`` (and is reported
  by ``--dry-run``); ``--check-contract`` always audits the full contract.

Run as ``uv run python checks/evals/datalab_bakeoff.py --dry-run`` or
``uv run python -m checks.evals.datalab_bakeoff --dry-run``.
``./init.sh`` never invokes this file, so the offline gate stays green.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CORPUS_DIR = ROOT / "datasets" / "dev_corpus"

ALL_ARMS = ("A", "B1", "B2")
MODALITIES = ("all", "scanned", "digital")

ARM_A_NAME = "llamaparse-agentic"
ARM_B1_NAME = "datalab-fast"
ARM_B2_FAST_NAME = "datalab-fast"
ARM_B2_ESCALATION_NAME = "datalab-balanced"
DATALAB_NAMES = (ARM_B1_NAME, ARM_B2_ESCALATION_NAME)

# ExtractedRow money fields (src.ingest.stage_b_solver). Every one must travel
# as a JSON string end-to-end (exact Decimal downstream); zero floats allowed.
MONEY_FIELDS = (
    "opening", "opening_dr", "opening_cr", "tx_dr", "tx_cr",
    "closing_dr", "closing_cr", "closing_signed",
    "comparative_dr", "comparative_cr",
)

_TB_KEYWORDS = ("trial", "balance", "debit", "credit", "particulars", "account", "total")
_NON_LATIN_RANGES = ((0x0900, 0x097F), (0x0980, 0x09FF), (0x0A00, 0x0A7F),
                     (0x0A80, 0x0AFF), (0x0B00, 0x0B7F), (0x0B80, 0x0BFF),
                     (0x0C00, 0x0C7F), (0x0C80, 0x0CFF), (0x0D00, 0x0D7F),
                     (0x3040, 0x30FF), (0x4E00, 0x9FFF), (0xAC00, 0xD7AF))


# ---------------------------------------------------------------------------
# Offline guards / env helpers
# ---------------------------------------------------------------------------

def _is_latin_letter(ch: str) -> bool:
    return ch.isascii() and ch.isalpha()


def _is_non_latin_letter(ch: str) -> bool:
    code = ord(ch)
    return ch.isalpha() and any(lo <= code <= hi for lo, hi in _NON_LATIN_RANGES)


@contextmanager
def _block_network(attempts: list[str]) -> Iterator[None]:
    """Block urllib + socket connects, recording every blocked attempt."""

    def _blocked(*args: Any, **kwargs: Any) -> Any:
        attempts.append(f"{args[0] if args else '?'}")
        raise AssertionError("network access blocked by datalab_bakeoff offline guard")

    with patch.object(urllib.request, "urlopen", _blocked), \
            patch.object(socket, "create_connection", _blocked):
        yield


@contextmanager
def _patched_env(updates: dict[str, str | None]) -> Iterator[None]:
    saved = {key: os.environ.get(key) for key in updates}
    try:
        for key, value in updates.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ---------------------------------------------------------------------------
# English-PDF discovery (offline, deterministic heuristic)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TargetPdf:
    path: Path
    bucket: str  # "english" | "assumed-no-text-layer" | "non-english"
    pages: int | None
    detail: str
    modality: str = ""  # "scanned" (pure, zero digital pages) | "digital" (>=1 digital page)


def _pdf_head_text(path: Path, max_pages: int = 3) -> tuple[str, int | None]:
    """Best-effort text from the first pages via PyMuPDF, else Poppler."""
    try:
        import pymupdf

        with pymupdf.open(path) as doc:
            pages = len(doc)
            text = "\n".join(doc[i].get_text() for i in range(min(pages, max_pages)))
            return text, pages
    except Exception:
        text = ""  # fall through to the Poppler fallback below
    try:
        proc = subprocess.run(
            ["pdftotext", "-layout", "-f", "1", "-l", str(max_pages), str(path), "-"],
            capture_output=True, timeout=60, check=False,
        )
        return proc.stdout.decode("utf-8", errors="replace"), None
    except Exception:
        return "", None


def _classify_english(text: str) -> tuple[str, str]:
    """Classify a text head as English / assumed-English / non-English.

    Scanned PDFs have no text layer: they stay targets (bucket
    ``assumed-no-text-layer``) because live OCR arms are exactly what is being
    baked off; the label keeps the assumption explicit instead of silent.
    """
    stripped = text.strip()
    if len(stripped) < 40:
        return "assumed-no-text-layer", "no usable text layer in first pages"
    letters = [c for c in stripped if c.isalpha()]
    if not letters:
        return "assumed-no-text-layer", "no letters in first pages"
    latin = sum(1 for c in letters if _is_latin_letter(c))
    non_latin = sum(1 for c in letters if _is_non_latin_letter(c))
    ascii_ratio = latin / len(letters)
    lowered = stripped.casefold()
    tb_hits = sum(1 for kw in _TB_KEYWORDS if kw in lowered)
    if non_latin / len(letters) > 0.30:
        return "non-english", f"non-Latin letter share {non_latin / len(letters):.0%}"
    if ascii_ratio >= 0.85 and tb_hits >= 2:
        return "english", f"latin {ascii_ratio:.0%}, trial-balance keywords {tb_hits}"
    if ascii_ratio >= 0.85:
        return "english", f"latin {ascii_ratio:.0%}, trial-balance keywords {tb_hits}"
    return "non-english", f"latin letter share only {ascii_ratio:.0%}"


def _resolve_corpus_dir(corpus_dir: Path | str | None = None) -> Path:
    """Corpus dir for discovery: None keeps the datasets/dev_corpus default.

    Relative paths resolve against the project root (so
    ``--corpus-dir datasets/holdout_english`` works from any cwd);
    absolute paths are used as-is.
    """
    if corpus_dir is None:
        return CORPUS_DIR
    path = Path(corpus_dir)
    return path if path.is_absolute() else ROOT / path


def _display_path(path: Path) -> str:
    """Project-relative display path when under ROOT, else the full path."""
    try:
        return str(path.relative_to(ROOT))
    except ValueError:
        return str(path)


def _pdf_modality(path: Path) -> str:
    """Stage A text-layer modality, offline Rs.0: "digital" | "scanned" | "".

    Mirrors the first gate of ``stage_a_triage.triage_pdf``: a page is
    digital when ``_collect_digital_spans`` + ``_is_digital_page``
    (stage1_geometry) accept its text layer. A PDF with at least one
    digital page is ``digital``; a PDF with zero digital pages is pure
    ``scanned``. Returns "" when the PDF cannot be inspected at all
    (caller falls back to the English-text bucket).
    """
    try:
        import pymupdf

        from src.ingest.stage1_geometry import _collect_digital_spans, _is_digital_page

        with pymupdf.open(path) as doc:
            if len(doc) == 0:
                return ""
            for page in doc:
                _spans, visible, invisible = _collect_digital_spans(page, with_chars=False)
                if _is_digital_page(page, visible, invisible):
                    return "digital"
        return "scanned"
    except Exception:  # noqa: BLE001 - unreadable PDF: caller falls back to bucket
        return ""


def _parse_arms(value: str | None) -> tuple[str, ...]:
    """Parse ``--arms`` (None/"all" -> all three; else comma-separated subset)."""
    if value is None:
        return ALL_ARMS
    tokens = [token.strip().upper() for token in str(value).replace(";", ",").split(",") if token.strip()]
    if not tokens or tokens == ["ALL"]:
        return ALL_ARMS
    unknown = [token for token in tokens if token not in ALL_ARMS]
    if unknown:
        raise ValueError(f"unknown arm(s): {', '.join(unknown)} (valid: A, B1, B2, all)")
    # Canonical A,B1,B2 order regardless of input order/duplicates.
    return tuple(arm for arm in ALL_ARMS if arm in tokens)


def _format_solver_error(exc: BaseException) -> str:
    """Full solver error string, enriched with structured tie-out fields.

    ``StageBSolverError`` carries exact-Decimal ``debit_sum`` /
    ``credit_sum`` / ``printed_grand_total`` attributes; append any that
    the message does not already carry (plus the computed diff) so a
    printed_grand_total mismatch (e.g. TB003) is always visible in full.
    Never truncated.
    """
    detail = str(exc)
    extras: list[str] = []
    debit_sum = getattr(exc, "debit_sum", None)
    credit_sum = getattr(exc, "credit_sum", None)
    printed = getattr(exc, "printed_grand_total", None)
    if debit_sum is not None and "debit_sum" not in detail:
        extras.append(f"debit_sum={debit_sum}")
    if credit_sum is not None and "credit_sum" not in detail:
        extras.append(f"credit_sum={credit_sum}")
    if debit_sum is not None and credit_sum is not None and "diff=" not in detail.casefold():
        extras.append(f"diff={debit_sum - credit_sum}")
    if printed is not None and "printed_grand_total" not in detail:
        try:
            extras.append(f"printed_grand_total=({printed[0]}, {printed[1]})")
        except (TypeError, IndexError, KeyError):
            extras.append(f"printed_grand_total={printed}")
    if extras:
        detail = f"{detail}; {', '.join(extras)}"
    return detail


def discover_targets(
    limit: int | None = None,
    corpus_dir: Path | str | None = None,
    modality: str = "all",
) -> list[TargetPdf]:
    """All English (incl. assumed) PDFs under the corpus dir, sorted.

    ``modality`` (all|scanned|digital) applies the offline Stage A
    text-layer filter; ``scanned`` keeps only pure-scanned PDFs.
    """
    if modality not in MODALITIES:
        raise ValueError(f"unknown modality: {modality!r} (valid: {', '.join(MODALITIES)})")
    root = _resolve_corpus_dir(corpus_dir)
    if not root.is_dir():
        return []
    targets: list[TargetPdf] = []
    for path in sorted(root.rglob("*.pdf"), key=lambda p: (p.parent.name, p.name)):
        text, pages = _pdf_head_text(path)
        bucket, detail = _classify_english(text)
        if bucket == "non-english":
            continue
        # Stage A probe; "" (unreadable) falls back to the text bucket.
        pdf_modality = _pdf_modality(path) or ("digital" if bucket == "english" else "scanned")
        if modality != "all" and pdf_modality != modality:
            continue
        targets.append(TargetPdf(path=path, bucket=bucket, pages=pages, detail=detail, modality=pdf_modality))
    return targets[:limit] if limit is not None else targets


def _all_corpus_pdfs(corpus_dir: Path | str | None = None) -> list[Path]:
    root = _resolve_corpus_dir(corpus_dir)
    if not root.is_dir():
        return []
    return sorted(root.rglob("*.pdf"), key=lambda p: (p.parent.name, p.name))


# ---------------------------------------------------------------------------
# --dry-run
# ---------------------------------------------------------------------------

def _verify_arm_a_imports(attempts: list[str]) -> list[str]:
    """Import Arm A modules with the network blocked; return error strings."""
    errors: list[str] = []
    try:
        from src.ingest import stage4_vision_extractors as vision
        from src.ingest.stage_b_solver import solve_extracted_table
        from src.ai.table_ocr import parse_pdf_tables

        if vision.LLAMAPARSE_TIERS.get(ARM_A_NAME) != "agentic":
            errors.append(f"Arm A tier missing: LLAMAPARSE_TIERS[{ARM_A_NAME!r}] != 'agentic'")
        if not vision.is_llamaparse_extractor(ARM_A_NAME):
            errors.append(f"is_llamaparse_extractor({ARM_A_NAME!r}) is not True")
        if not callable(solve_extracted_table):
            errors.append("stage_b_solver.solve_extracted_table is not callable")
        if not callable(parse_pdf_tables):
            errors.append("src.ai.table_ocr.parse_pdf_tables is not callable")
        # Construction only: resolving an extractor must never touch the network.
        vision.get_vision_extractor(ARM_A_NAME)
    except Exception as exc:  # noqa: BLE001 - sensor reports, never tracebacks
        errors.append(f"Arm A import/construction failed: {exc}")
    if attempts:
        errors.append(f"network attempted during Arm A import probe: {attempts}")
    return errors


def run_dry_run(
    limit: int | None,
    corpus_dir: Path | str | None = None,
    modality: str = "all",
    arms: tuple[str, ...] = ALL_ARMS,
) -> int:
    print("datalab_bakeoff --dry-run (offline, Rs.0, network blocked)")
    root = _resolve_corpus_dir(corpus_dir)
    if not root.is_dir():
        print(f"FAIL corpus: corpus dir does not exist: {_display_path(root)}")
        return 1
    attempts: list[str] = []
    with _block_network(attempts), _patched_env({"AI_PROVIDER": "mock"}):
        errors = _verify_arm_a_imports(attempts)
        all_targets = discover_targets(None, corpus_dir=root, modality=modality)
        targets = all_targets[:limit] if limit is not None else all_targets
        total_pdfs = len(_all_corpus_pdfs(root))
    if errors:
        for error in errors:
            print(f"FAIL arm-a-import: {error}")
        return 1
    print(f"Arm A ({ARM_A_NAME}): imports cleanly, 0 network attempts")
    print(f"Arms: {','.join(arms)} (default: {','.join(ALL_ARMS)})")
    print(f"Modality filter: {modality}")
    configured = (os.getenv("STAGE_B_EXTRACTOR") or "").strip()
    print(f"STAGE_B_EXTRACTOR env: {configured or '(unset -> auto; llamaparse fallback when LLAMA_CLOUD_API_KEY present)'}")
    print(f"LLAMA_CLOUD_API_KEY present: {bool(os.getenv('LLAMA_CLOUD_API_KEY', '').strip())}")
    for name in DATALAB_NAMES:
        present = _datalab_registry().get(name)
        state = ", ".join(present) if present else "MISSING (expected until Commit 2; see --check-contract)"
        print(f"Arm {name}: {state}")
    print(f"\nEnglish PDF targets in {_display_path(root)} "
          f"({len(targets)} shown of {total_pdfs} corpus PDFs, modality={modality}):")
    for target in targets:
        pages = target.pages if target.pages is not None else "?"
        print(f"  {_display_path(target.path)}  pages={pages}  modality={target.modality}  "
              f"[{target.bucket}: {target.detail}]")
    if not targets:
        print(f"FAIL corpus: zero English PDF targets under {_display_path(root)} "
              f"(modality={modality})")
        return 1
    print(f"\nDry run OK: {len(targets)} target(s), Arm A verified offline, spend Rs.0.")
    return 0


# ---------------------------------------------------------------------------
# --check-contract discovery helpers (Commit 2 surface, found generically)
# ---------------------------------------------------------------------------

def _module_dicts(module: Any) -> Iterator[tuple[str, dict]]:
    for attr, value in vars(module).items():
        if isinstance(value, dict):
            yield attr, value


def _registry_in_module(module: Any) -> dict[str, list[str]]:
    """Find datalab extractor names registered in any module-level container."""
    found: dict[str, list[str]] = {name: [] for name in DATALAB_NAMES}
    for attr, value in vars(module).items():
        if isinstance(value, dict):
            for key in value:
                if isinstance(key, str) and key.strip().lower() in found:
                    found[key.strip().lower()].append(f"{module.__name__}.{attr}")
        elif isinstance(value, (set, frozenset, list, tuple)):
            for item in value:
                if isinstance(item, str) and item.strip().lower() in found:
                    found[item.strip().lower()].append(f"{module.__name__}.{attr}")
    probe = getattr(module, "is_datalab_extractor", None)
    if callable(probe):
        for name in DATALAB_NAMES:
            try:
                if probe(name):
                    found[name].append(f"{module.__name__}.is_datalab_extractor({name!r})")
            except Exception:  # noqa: BLE001 - a raising probe counts as absent
                continue
    return {name: sorted(set(ev)) for name, ev in found.items() if ev}


def _datalab_registry() -> dict[str, list[str]]:
    """Datalab names registered in stage4_vision_extractors or table_ocr."""
    registry: dict[str, list[str]] = {}
    for module_name in ("src.ingest.stage4_vision_extractors", "src.ai.table_ocr"):
        try:
            module = __import__(module_name, fromlist=["*"])
        except Exception:  # noqa: BLE001 - missing module = missing registry
            continue
        for name, evidence in _registry_in_module(module).items():
            registry.setdefault(name, []).extend(evidence)
    return registry


def _walk_schema(obj: Any, seen: set[int], path: str, violations: list[str],
                 hits: list[str]) -> None:
    """Walk nested dicts; money fields inside JSON-schema 'properties' must be strings."""
    if id(obj) in seen:
        return
    seen.add(id(obj))
    if isinstance(obj, dict):
        props = obj.get("properties")
        if isinstance(props, dict):
            for field, spec in props.items():
                if field not in MONEY_FIELDS:
                    continue
                hits.append(f"{path}.{field}")
                type_spec = spec.get("type") if isinstance(spec, dict) else spec
                types = type_spec if isinstance(type_spec, list) else [type_spec]
                if "number" in types or "integer" in types:
                    violations.append(f"{path}.{field}: JSON type {type_spec!r} allows floats")
                elif types != ["string"] and types != ["string", "null"] and types != ["null", "string"]:
                    violations.append(f"{path}.{field}: JSON type {type_spec!r} is not \"string\"")
        for key, value in obj.items():
            _walk_schema(value, seen, f"{path}.{key}", violations, hits)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for index, value in enumerate(obj):
            _walk_schema(value, seen, f"{path}[{index}]", violations, hits)


def _money_schema_audit() -> tuple[list[str], list[str]]:
    """Return (violations, schema locations) across datalab-bearing modules."""
    violations: list[str] = []
    hits: list[str] = []
    for module_name in ("src.ingest.stage4_vision_extractors", "src.ai.table_ocr"):
        try:
            module = __import__(module_name, fromlist=["*"])
        except Exception:  # noqa: BLE001
            continue
        for attr, value in vars(module).items():
            _walk_schema(value, set(), f"{module_name}.{attr}", violations, hits)
            if isinstance(value, str) and "datalab" in attr.casefold():
                for field in MONEY_FIELDS:
                    match = re.search(rf'"{field}"\s*:\s*(string|number|integer)', value)
                    if match:
                        hits.append(f"{module_name}.{attr}.{field}")
                        if match.group(1) != "string":
                            violations.append(
                                f"{module_name}.{attr}.{field}: prompt schema says {match.group(1)!r}")
    return violations, sorted(set(hits))


def _extraction_mode_audit() -> tuple[bool, list[str]]:
    """True when extraction_mode is passed explicitly (call kwarg / param / dict key)."""
    evidence: list[str] = []
    import ast

    source_files = [
        ROOT / "src/ingest/stage4_vision_extractors.py",
        ROOT / "src/ai/table_ocr.py",
    ]
    for path in source_files:
        if not path.is_file():
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "extraction_mode":
                        evidence.append(f"{path.relative_to(ROOT)}:{node.lineno} call passes extraction_mode=")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                params = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
                if args.vararg and args.vararg.arg == "extraction_mode":
                    params.append("extraction_mode")
                if args.kwarg and args.kwarg.arg == "extraction_mode":
                    params.append("extraction_mode")
                if "extraction_mode" in params:
                    evidence.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.name}() declares extraction_mode")
            elif isinstance(node, ast.Dict):
                for key_node in node.keys:
                    if isinstance(key_node, ast.Constant) and key_node.value == "extraction_mode":
                        evidence.append(f"{path.relative_to(ROOT)}:{node.lineno} dict sets 'extraction_mode'")
    return bool(evidence), sorted(set(evidence))


def _check_mock_zero_http(
    corpus_dir: Path | str | None = None,
    modality: str = "all",
) -> tuple[bool, list[str]]:
    """AI_PROVIDER=mock: gateway + Arm A construction/backend make zero HTTP calls."""
    details: list[str] = []
    http_calls: list[str] = []
    ok = True

    def _recorder(label: str):
        def _call(*args: Any, **kwargs: Any) -> Any:
            http_calls.append(label)
            raise AssertionError(f"{label} called under AI_PROVIDER=mock")
        return _call

    targets = discover_targets(1, corpus_dir=corpus_dir, modality=modality)
    sample_pdf = targets[0].path if targets else None
    with tempfile.TemporaryDirectory() as temp:
        ledger = Path(temp) / "usage.jsonl"
        env = {
            "AI_PROVIDER": "mock",
            "AI_USAGE_LEDGER": str(ledger),
            "AI_MOCK_RESPONSE": None,
            "USD_TO_INR_RATE": "85.00",
        }
        with _patched_env(env):
            try:
                from src.ai.gateway import call_ai
                from src.ai.table_ocr import TableOCRError, active_table_ocr_backend, parse_pdf_tables
                from src.ingest.stage4_vision_extractors import get_vision_extractor

                with patch.object(urllib.request, "urlopen", _recorder("urllib.request.urlopen")), \
                        patch.object(socket, "create_connection", _recorder("socket.create_connection")):
                    resp = call_ai(
                        [{"role": "user", "content": "contract probe"}],
                        user_id="bakeoff-contract", source_doc_id="contract-probe", feature="F3",
                    )
                    details.append(f"mock call_ai returned model={resp.model_name!r}")
                    backend = active_table_ocr_backend()
                    details.append(f"active_table_ocr_backend() under mock = {backend!r}")
                    if backend != "none":
                        ok = False
                        details.append("FAIL: Table-OCR backend must be 'none' under mock")
                    extractor = get_vision_extractor(ARM_A_NAME)
                    details.append(f"Arm A extractor constructed: name={extractor.name!r}")
                    if sample_pdf is not None:
                        try:
                            parse_pdf_tables(sample_pdf)
                            details.append("parse_pdf_tables under mock did not raise (check backend gate)")
                        except TableOCRError as exc:
                            details.append(f"parse_pdf_tables under mock disabled: {exc}")
                # F12: the mock call must still append exactly one zero-cost row.
                rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
                if len(rows) != 1 or rows[0].get("inr_cost") != "0":
                    ok = False
                    details.append(f"FAIL: expected one Rs.0 mock ledger row, got {rows!r}")
                else:
                    details.append("mock ledger: exactly one row, inr_cost='0'")
            except AssertionError as exc:
                ok = False
                details.append(f"FAIL: network attempted under mock: {exc}")
            except Exception as exc:  # noqa: BLE001
                ok = False
                details.append(f"FAIL: mock probe raised {type(exc).__name__}: {exc}")
    if http_calls:
        ok = False
        details.append(f"FAIL: HTTP attempted under mock: {http_calls}")
    return ok, details


def _check_f12_decimal() -> tuple[bool, list[str]]:
    """F12 usage logs exact Decimal cost (external-OCR helper + UsageRecord guard)."""
    details: list[str] = []
    ok = True
    with tempfile.TemporaryDirectory() as temp:
        ledger = Path(temp) / "usage.jsonl"
        env = {"AI_PROVIDER": "mock", "AI_USAGE_LEDGER": str(ledger), "USD_TO_INR_RATE": "85.00"}
        with _patched_env(env):
            try:
                from src.ai.gateway import UsageRecord, record_external_ocr_usage

                record = record_external_ocr_usage(
                    user_id="bakeoff-contract", source_doc_id="contract-probe",
                    model_name="datalab-contract-probe", pages=2,
                    usd_cost_per_page=Decimal("0.015"),
                )
                expected_inr = Decimal(2) * Decimal("0.015") * Decimal("85.00")
                expected_usd = Decimal(2) * Decimal("0.015")
                if record.inr_cost != expected_inr or record.raw_usd_cost != expected_usd:
                    ok = False
                    details.append(f"FAIL: computed inr={record.inr_cost} usd={record.raw_usd_cost}")
                else:
                    details.append(f"exact Decimal: 2 pages x $0.015 x 85.00 = INR {record.inr_cost.normalize():f}")
                rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
                row = rows[-1]
                for field, expected in (("inr_cost", expected_inr), ("raw_usd_cost", expected_usd)):
                    raw = row.get(field)
                    if not isinstance(raw, str) or Decimal(raw) != expected:
                        ok = False
                        details.append(f"FAIL: ledger {field}={raw!r} is not the exact Decimal string {expected}")
                details.append("ledger JSON stores both costs as strings (Decimal-serialised)")
                try:
                    UsageRecord(  # type: ignore[arg-type]
                        user_id="u", source_doc_id="s", feature="TABLE_OCR", model_name="m",
                        input_tokens=0, output_tokens=0, raw_usd_cost=0.1, inr_cost=Decimal("0"),
                        status="success",
                    )
                    ok = False
                    details.append("FAIL: UsageRecord accepted a float cost")
                except ValueError:
                    details.append("UsageRecord rejects float costs (ValueError)")
            except Exception as exc:  # noqa: BLE001
                ok = False
                details.append(f"FAIL: F12 probe raised {type(exc).__name__}: {exc}")
    return ok, details


def run_check_contract(
    corpus_dir: Path | str | None = None,
    modality: str = "all",
) -> int:
    print("datalab_bakeoff --check-contract (offline, Rs.0)")
    results: list[tuple[str, bool, list[str]]] = []

    registry = _datalab_registry()
    for name in DATALAB_NAMES:
        evidence = registry.get(name, [])
        results.append((
            f"datalab extractor {name!r} registered in stage4_vision_extractors/table_ocr",
            bool(evidence),
            [f"registered at: {', '.join(evidence)}"] if evidence
            else ["not found in EXTRACTOR_PRESETS-like registries, *DATALAB* containers, or is_datalab_extractor"],
        ))

    # Money-as-strings: datalab schema/prompt audit + deterministic solver guard.
    money_details: list[str] = []
    violations, hits = _money_schema_audit()
    if not registry:
        money_ok = False
        money_details.append("no datalab extractors registered, so no datalab money schema exists to audit")
    elif not hits:
        money_ok = False
        money_details.append("datalab registered but no money schema/prompt fields discovered")
    else:
        money_ok = not violations
        money_details.append(f"money fields audited: {', '.join(hits)}")
        money_details.extend(f"violation: {v}" for v in violations)
    try:
        from src.ingest.stage_b_solver import StageBSolverError, parse_decimal_cell

        try:
            parse_decimal_cell(1.5)  # type: ignore[arg-type]
            money_ok = False
            money_details.append("FAIL: solver accepted a float money cell")
        except StageBSolverError:
            money_details.append("solver rejects float money cells (exact Decimal strings only)")
    except Exception as exc:  # noqa: BLE001
        money_ok = False
        money_details.append(f"FAIL: solver probe raised {exc}")
    results.append((
        "all money schema fields are JSON \"string\" (zero floats)",
        money_ok, money_details,
    ))

    mode_ok, mode_evidence = _extraction_mode_audit()
    results.append((
        "extraction_mode is passed explicitly (never left to a provider default)",
        mode_ok and bool(registry),
        mode_evidence if mode_evidence else
        ["no extraction_mode call keyword, parameter, or dict key in stage4_vision_extractors/table_ocr"],
    ))

    mock_ok, mock_details = _check_mock_zero_http(corpus_dir=corpus_dir, modality=modality)
    results.append(("AI_PROVIDER=mock makes zero HTTP calls", mock_ok, mock_details))

    f12_ok, f12_details = _check_f12_decimal()
    results.append(("F12 usage logs exact Decimal cost", f12_ok, f12_details))

    failures = 0
    for label, passed, details in results:
        print(f"{'PASS' if passed else 'FAIL'} {label}")
        for detail in details:
            print(f"     - {detail}")
        failures += 0 if passed else 1
    if failures:
        print(f"\nContract: {failures}/{len(results)} assertion(s) FAILING "
              "(expected until Commit 2 builds src/ datalab extractors).")
        return 1
    print(f"\nContract: all {len(results)} assertions PASS.")
    return 0


# ---------------------------------------------------------------------------
# --live
# ---------------------------------------------------------------------------

def _load_live_env_file() -> None:
    """Mirror src/api/main.py .env loading (AI_* + rate), widened for OCR keys.

    Live mode only. Uses setdefault so an explicit shell environment wins.
    """
    if os.getenv("AI_PROVIDER", "").strip().lower() == "mock":
        return
    env_file = ROOT / ".env"
    if env_file.is_file():
        prefixes = ("AI_", "LLAMA_", "DATALAB_", "PDF_OCR_", "STAGE_B_", "TABLE_OCR_")
        for raw_line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip("\"'")
            if key == "USD_TO_INR_RATE" or key.startswith(prefixes):
                os.environ.setdefault(key, value)
    os.environ.setdefault("AI_USAGE_LEDGER", str(ROOT / "reports" / "ai_usage.jsonl"))


def _ledger_path() -> Path:
    return Path(os.getenv("AI_USAGE_LEDGER", "ai_usage.jsonl"))


def _ledger_offset(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _ledger_cost_since(path: Path, offset: int) -> Decimal:
    """Exact Decimal INR appended to the F12 ledger since ``offset`` bytes."""
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            payload = handle.read().decode("utf-8", errors="replace")
    except OSError:
        return Decimal("0")
    total = Decimal("0")
    for line in payload.splitlines():
        if not line.strip():
            continue
        try:
            total += Decimal(str(json.loads(line).get("inr_cost", "0")))
        except (InvalidOperation, ValueError):
            continue
    return total


def _row_has_citation(row: Any) -> bool:
    page = getattr(row, "page_number", None)
    if not (isinstance(page, int) and not isinstance(page, bool) and page >= 1):
        return False
    for attr in ("citation", "citations", "source_page", "bbox", "bounding_box"):
        if hasattr(row, attr) and getattr(row, attr) in (None, "", (), []):
            return False
    return True


@dataclass
class ArmPdfResult:
    arm: str
    pdf: Path
    tied_out: bool
    rows: int
    latency_s: float
    cost_inr: Decimal
    citation_covered: int
    citation_total: int
    escalated: bool = False
    error: str = ""


def _median_or_none(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _format_decimal(value: Decimal) -> str:
    if value == 0:
        return "0"
    return f"{value.normalize():f}"


def _run_one_arm_pdf(arm: str, pdf: Path, triage: Any, doc_id: str) -> ArmPdfResult:
    from src.engine.suspense_validator import OpeningDifferenceError
    from src.ingest.stage4_vision_extractors import extract_segment_with_vision
    from src.ingest.stage_b_solver import StageBSolverError, TruncatedTrialBalanceError, solve_extracted_table

    ledger = _ledger_path()
    offset = _ledger_offset(ledger)
    started = time.perf_counter()
    rows = 0
    covered = 0
    tied_out = False
    escalated = False
    error = ""

    def _extract_and_solve(extractor_name: str) -> tuple[bool, str, bool]:
        """Return (tied_out, error, solver_failed).

        ``solver_failed`` is True only when extraction completed and
        ``solve_extracted_table`` raised ``StageBSolverError`` (other than the
        truncated-trial-balance integrity block) -- i.e. no Rs.0.00 tie-out.
        Extraction failures and integrity blocks never set it.
        """
        nonlocal rows, covered
        result = extract_segment_with_vision(
            pdf, triage, extractor_name=extractor_name,
            source_doc_id=doc_id, user_id="datalab-bakeoff",
        )
        table = result.table
        rows = len(table.rows)
        covered = sum(1 for row in table.rows if _row_has_citation(row))
        try:
            solve_extracted_table(table, source_doc_id=doc_id)
            return True, "", False
        except OpeningDifferenceError as exc:
            # Hard integrity block: a different OCR tier cannot fix opening balances.
            return False, _format_solver_error(exc), False
        except StageBSolverError as exc:
            if isinstance(exc, TruncatedTrialBalanceError):
                return False, _format_solver_error(exc), False
            return False, _format_solver_error(exc), True

    primary_name = ARM_B1_NAME if arm in ("B1", "B2") else ARM_A_NAME
    try:
        tied_out, error, solver_failed = _extract_and_solve(primary_name)
        if arm == "B2" and solver_failed:
            # Escalate ONLY on a solver tie-out failure from completed fast extraction.
            escalated = True
            tied_out, error, _ = _extract_and_solve(ARM_B2_ESCALATION_NAME)
    except Exception as exc:  # noqa: BLE001 - per-PDF arm failure is bake-off data
        error = f"{type(exc).__name__}: {exc}"
    latency = time.perf_counter() - started
    return ArmPdfResult(
        arm=arm, pdf=pdf, tied_out=tied_out, rows=rows, latency_s=latency,
        cost_inr=_ledger_cost_since(ledger, offset),
        citation_covered=covered, citation_total=rows,
        escalated=escalated, error=error,
    )


def _print_summary_table(
    results: dict[str, list[ArmPdfResult]],
    arms: tuple[str, ...] | None = None,
) -> None:
    labels = {
        "A": f"A ({ARM_A_NAME})",
        "B1": f"B1 ({ARM_B1_NAME})",
        "B2": f"B2 ({ARM_B2_FAST_NAME} -> {ARM_B2_ESCALATION_NAME})",
    }
    selected = arms if arms is not None else tuple(arm for arm in ALL_ARMS if arm in results)
    print("\n| Arm | ₹0.00 Tie-Out | Rows | Median Latency (s) | Cost (₹) | Citation Coverage |")
    print("| --- | --- | --- | --- | --- | --- |")
    for arm in selected:
        arm_results = results.get(arm, [])
        passed = sum(1 for r in arm_results if r.tied_out)
        rows_values = [float(r.rows) for r in arm_results]
        median_rows = _median_or_none(rows_values)
        median_latency = _median_or_none([r.latency_s for r in arm_results])
        total_cost = sum((r.cost_inr for r in arm_results), Decimal("0"))
        covered = sum(r.citation_covered for r in arm_results)
        total_rows = sum(r.citation_total for r in arm_results)
        coverage = f"{(100.0 * covered / total_rows):.1f}%" if total_rows else "n/a"
        rows_cell = f"{median_rows:g}" if median_rows is not None else "n/a"
        latency_cell = f"{median_latency:.3f}" if median_latency is not None else "n/a"
        print(f"| {labels[arm]} | {passed}/{len(arm_results)} | {rows_cell} | {latency_cell} "
              f"| {_format_decimal(total_cost)} | {coverage} |")
    print("\nDefinitions: Tie-Out = PDFs where stage_b_solver.solve_extracted_table returned "
          "(exact Rs.0.00).")
    print("Rows = median extracted rows per PDF. Median Latency excludes shared Rs.0 Stage A triage; "
          "B2 latency/cost include any balanced escalation.")
    print("Cost = exact-Decimal F12 ledger inr_cost delta per arm. "
          "Citation Coverage = share of extracted rows carrying a page citation.")
    failures = [
        (arm, result) for arm in selected for result in results.get(arm, []) if result.error
    ]
    if failures:
        print("\nPer-PDF errors (full, untruncated):")
        for arm, result in failures:
            print(f"- [{arm}] {result.pdf.name}: {result.error}")


def run_live(
    limit: int,
    corpus_dir: Path | str | None = None,
    modality: str = "all",
    arms: tuple[str, ...] = ALL_ARMS,
) -> int:
    _load_live_env_file()
    if os.getenv("AI_PROVIDER", "").strip().lower() == "mock":
        print("FAIL live: AI_PROVIDER=mock; live bake-off requires a live provider.", file=sys.stderr)
        return 2
    if any(arm in ("B1", "B2") for arm in arms):
        registry = _datalab_registry()
        missing = [name for name in DATALAB_NAMES if name not in registry]
        if missing:
            print(f"FAIL live: datalab extractor(s) missing: {', '.join(missing)}. "
                  "Run --check-contract (expected until Commit 2 builds src/). No spend incurred.",
                  file=sys.stderr)
            return 2
    if "A" in arms and not os.getenv("LLAMA_CLOUD_API_KEY", "").strip():
        print("FAIL live: LLAMA_CLOUD_API_KEY is not set (Arm A cannot run). No spend incurred.",
              file=sys.stderr)
        return 2
    try:
        rate = Decimal(os.getenv("USD_TO_INR_RATE", ""))
        if not rate.is_finite() or rate <= 0:
            raise InvalidOperation
    except InvalidOperation:
        print("FAIL live: USD_TO_INR_RATE must be a positive Decimal. No spend incurred.", file=sys.stderr)
        return 2
    if not any(k.startswith("DATALAB") and ("KEY" in k or "TOKEN" in k) for k in os.environ):
        print("NOTE live: no DATALAB_*KEY/TOKEN env detected by name; extractors fail closed "
              "per-PDF if unconfigured.", file=sys.stderr)

    root = _resolve_corpus_dir(corpus_dir)
    targets = discover_targets(limit, corpus_dir=root, modality=modality)
    if not targets:
        print(f"FAIL live: zero English PDF targets under {_display_path(root)} "
              f"(modality={modality}). No spend incurred.", file=sys.stderr)
        return 2
    print(f"Live bake-off: {len(targets)} English PDF(s) in {_display_path(root)}, "
          f"modality={modality}, arms={','.join(arms)}.", file=sys.stderr)

    from src.ingest.stage_a_triage import triage_pdf

    results: dict[str, list[ArmPdfResult]] = {arm: [] for arm in arms}
    for target in targets:
        doc_id = target.path.stem
        try:
            triage = triage_pdf(target.path)
        except Exception as exc:  # noqa: BLE001
            for arm in arms:
                results[arm].append(ArmPdfResult(
                    arm=arm, pdf=target.path, tied_out=False, rows=0, latency_s=0.0,
                    cost_inr=Decimal("0"), citation_covered=0, citation_total=0,
                    error=f"triage: {type(exc).__name__}: {exc}",
                ))
            continue
        for arm in arms:
            result = _run_one_arm_pdf(arm, target.path, triage, doc_id)
            results[arm].append(result)
            print(f"[{arm}] {target.path.name}: tie_out={result.tied_out} rows={result.rows} "
                  f"latency_s={result.latency_s:.3f} cost_inr={_format_decimal(result.cost_inr)} "
                  f"escalated={result.escalated} error={result.error}", file=sys.stderr)
    _print_summary_table(results, arms)
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="English-PDF bake-off sensor: Arm A (llamaparse-agentic) vs "
                    "Arm B1 (datalab-fast) vs Arm B2 (datalab-fast -> datalab-balanced "
                    "only on solver tie-out failure).",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="offline Rs.0: list English targets + verify Arm A imports")
    mode.add_argument("--check-contract", action="store_true",
                      help="offline Rs.0: assert the Commit 2 datalab contract (fails until built)")
    mode.add_argument("--live", action="store_true",
                      help="live: run all 3 arms through solve_extracted_table (needs keys)")
    parser.add_argument("--limit", type=int, default=None,
                        help="max PDFs: live default 5; dry-run default = all targets")
    parser.add_argument("--corpus-dir", type=Path, default=CORPUS_DIR,
                        help="folder of PDFs to benchmark (default: datasets/dev_corpus; "
                             "e.g. datasets/holdout_english). Relative paths resolve "
                             "against the project root")
    parser.add_argument("--modality", choices=MODALITIES, default="all",
                        help="offline Stage A text-layer filter: all (default), "
                             "scanned (pure scanned only), or digital")
    parser.add_argument("--arms", default=None,
                        help="comma-separated arms to run, e.g. A,B1,B2 (default: all "
                             "three) or 'all'. Live only; reported by --dry-run")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be >= 1")
    try:
        args.arms = _parse_arms(args.arms)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        return run_dry_run(args.limit, corpus_dir=args.corpus_dir,
                           modality=args.modality, arms=args.arms)
    if args.check_contract:
        return run_check_contract(corpus_dir=args.corpus_dir, modality=args.modality)
    return run_live(args.limit if args.limit is not None else 5,
                    corpus_dir=args.corpus_dir, modality=args.modality, arms=args.arms)


if __name__ == "__main__":
    raise SystemExit(main())
