#!/usr/bin/env python3
"""RSI Loop 2 "Night Shift" runner: queue clustering, prompt packet, and ratchet gates.

The runner reads the PII-free Loop 1 failure queue (``reports/rsi_failure_queue.jsonl``),
validates its schema, and HARD-ABORTS if any PII or raw non-zero rupee amount leaks
into a record. Actionable observations are clustered by
``(doc_type, modality, error_class, loop1_action)`` and rendered into a strictly
anonymous Loop 2 prompt packet under ``reports/rsi_loop2/``.

Live runs (``--run``) refuse a dirty tree, create an isolated ``rsi/loop2-<timestamp>``
branch, execute a pluggable headless agent (``--agent-cmd`` or
``RSI_LOOP2_AGENT_CMD``; ``{prompt_file}`` is substituted), and enforce four
anti-decay gates in order:

1. ``checks/lint_sensor_immutability.py``
2. ``checks/audit_diff.py``
3. ``./init.sh``
4. optional ``--verify-live-corpus <dir>`` (deterministic passes improved, Loop 1
   trigger rate dropped, zero regressions)

Any failure discards the sandbox changes, restores the starting branch, deletes
the sandbox branch, and writes a concise report under ``reports/rsi_loop2/``.
Offline ``--self-test`` and ``--dry-run`` modes spend no money and never mutate
the repository.
"""

from __future__ import annotations

import argparse
from collections import Counter
from contextlib import redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_QUEUE = Path("reports/rsi_failure_queue.jsonl")
DEFAULT_REPORT_DIR = Path("reports/rsi_loop2")
DEFAULT_AGENT_CMD = (
    'opencode run --model opencode-go/deepseek-v4.1-flash '
    '"Follow the Loop 2 prompt packet at {prompt_file} exactly."'
)
SCHEMA_VERSION = "rsi-failure-queue-v1"
QUEUE_FIELDS = (
    "schema_version",
    "doc_type",
    "modality",
    "error_class",
    "structural_signature",
    "loop1_attempted",
    "loop1_action",
    "loop1_resolved",
    "proof_verified",
)
STRING_FIELDS = ("schema_version", "doc_type", "modality", "error_class", "structural_signature")
BOOL_FIELDS = ("loop1_attempted", "loop1_resolved", "proof_verified")

_DOC_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9_./-]*$")
_MODALITY_RE = re.compile(r"^[a-z][a-z0-9_-]*$")
_ERROR_CLASS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_SIGNATURE_RE = re.compile(r"^[A-Za-z0-9_:;,.=+-]*$")
_ACTION_RE = re.compile(r"^[A-Za-z0-9_:;,.=+-]+$")
_SENSITIVE_KEY_RE = re.compile(
    r"(?:^|_)(?:name|entity|ledger|party|vendor|customer|supplier|client|company|firm|"
    r"owner|filename|file_name|doc_id|document_id|source_doc_id|source_file|source|path|"
    r"url|email|phone|mobile|pan|gstin|tan|aadhaar|address)s?(?:$|_)",
    re.IGNORECASE,
)
_MONEY_KEY_RE = re.compile(
    r"(?:^|_)(?:amount|rupee|inr|money|balance|total|opening|closing|debit|credit|"
    r"transaction|value)s?(?:$|_)",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_FILE_EXTENSION_RE = re.compile(
    r"\.(?:pdf|xlsx|xls|csv|docx?|pptx?|png|jpe?g|tiff?|zip|log|jsonl?)\b",
    re.IGNORECASE,
)
_ENTITY_SUFFIX_RE = re.compile(
    r"\b(?:pvt\.?\s*ltd\.?|private\s+limited|limited|ltd\.?|llp|inc\.?|corp\.?|"
    r"corporation|enterprises?|traders?|industries|&\s*sons)\b",
    re.IGNORECASE,
)
_TITLE_NAME_RE = re.compile(r"\b[A-Z][a-z]{2,}\s+[A-Z][a-z]{2,}\b")
_UPPER_NAME_RE = re.compile(r"\b[A-Z]{2,}\s+[A-Z]{2,}\b")
_DECIMAL_AMOUNT_RE = re.compile(r"(?<![\d.])-?\d[\d,]*(?:\.\d+)(?![\d.])")
_GROUPED_AMOUNT_RE = re.compile(r"(?<![\w.])-?\d{1,3}(?:,\d{2,3})+(?:\.\d+)?(?![\w.])")
_CURRENCY_NUMBER_RE = re.compile(
    r"(?:₹|\brs\.?|\binr\b|\brupees?\b)\s*[:=#-]?\s*(-?\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)
_MONEY_CONTEXT_RE = re.compile(
    r"\b(?:"
    r"(?:amount|rupees?|rs\.?|inr|balance|diff|difference|opening|closing|debit|credit)"
    r"\s*[:=#-]?\s*"
    r"|total(?:\s*[:=#-]\s+|\s+)"
    r")(-?\d[\d,]*(?:\.\d+)?)",
    re.IGNORECASE,
)


class QueueAbortError(Exception):
    """Fail-closed queue validation / PII firewall abort."""

    def __init__(self, violations: list[str]) -> None:
        self.violations = violations
        super().__init__("; ".join(violations))


@dataclass(frozen=True)
class CommandOutcome:
    name: str
    returncode: int
    tail: str
    ok: bool


def _is_nonzero_number(token: str) -> bool:
    try:
        value = Decimal(token.replace(",", ""))
    except InvalidOperation:
        return False
    return value.is_finite() and value != 0


def text_pii_violations(text: str, *, money_context: bool = True) -> list[str]:
    """Return anonymous violation categories for PII/amount leaks in text."""
    violations: list[str] = []
    if _EMAIL_RE.search(text):
        violations.append("email address")
    if _FILE_EXTENSION_RE.search(text):
        violations.append("source filename or document extension")
    if _ENTITY_SUFFIX_RE.search(text):
        violations.append("entity/company suffix")
    patterns = [_DECIMAL_AMOUNT_RE, _GROUPED_AMOUNT_RE, _CURRENCY_NUMBER_RE]
    if money_context:
        patterns.append(_MONEY_CONTEXT_RE)
    for pattern in patterns:
        for match in pattern.finditer(text):
            token = match.group(1) if match.groups() else match.group(0)
            if _is_nonzero_number(token):
                violations.append("raw non-zero rupee amount")
                break
        if "raw non-zero rupee amount" in violations:
            break
    return violations


def _record_pii_violations(record: dict[str, object], line_no: int) -> list[str]:
    violations: list[str] = []
    for key, value in record.items():
        if not isinstance(key, str):
            violations.append(f"line {line_no}: non-string key")
            continue
        if key not in QUEUE_FIELDS and _SENSITIVE_KEY_RE.search(key):
            violations.append(f"line {line_no}: PII/sensitive field key {key!r}")
        if key not in QUEUE_FIELDS and _MONEY_KEY_RE.search(key):
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value != 0:
                violations.append(f"line {line_no}: PII/sensitive field key {key!r}")
            elif isinstance(value, str):
                for match in re.finditer(r"-?\d[\d,]*(?:\.\d+)?", value):
                    if _is_nonzero_number(match.group(0)):
                        violations.append(f"line {line_no}: PII/sensitive field key {key!r}")
                        break
        values = [value] if isinstance(value, str) else [json.dumps(value, sort_keys=True)]
        metadata_field = key in {"structural_signature", "loop1_action"}
        for text in values:
            for category in text_pii_violations(text, money_context=not metadata_field):
                violations.append(f"line {line_no}: {category} in field {key!r}")
            if _TITLE_NAME_RE.search(text) or _UPPER_NAME_RE.search(text):
                violations.append(f"line {line_no}: possible entity/person name in field {key!r}")
    deduped: list[str] = []
    for item in violations:
        if item not in deduped:
            deduped.append(item)
    return deduped


def _schema_violations(record: object, line_no: int) -> list[str]:
    if not isinstance(record, dict):
        return [f"line {line_no}: record is not a JSON object"]
    violations: list[str] = []
    for field in QUEUE_FIELDS:
        if field not in record:
            violations.append(f"line {line_no}: missing required field {field!r}")
    for field in STRING_FIELDS:
        value = record.get(field)
        if field in record and (not isinstance(value, str) or not value.strip()):
            violations.append(f"line {line_no}: field {field!r} must be a non-empty string")
    for field in BOOL_FIELDS:
        value = record.get(field)
        if field in record and type(value) is not bool:
            violations.append(f"line {line_no}: field {field!r} must be bool")
    action = record.get("loop1_action")
    if "loop1_action" in record and action is not None and (
        not isinstance(action, str) or not action.strip()
    ):
        violations.append(f"line {line_no}: field 'loop1_action' must be a non-empty string or null")
    if isinstance(record.get("schema_version"), str) and record["schema_version"] != SCHEMA_VERSION:
        violations.append(f"line {line_no}: unsupported schema_version")
    if isinstance(record.get("doc_type"), str) and not _DOC_TYPE_RE.fullmatch(record["doc_type"]):
        violations.append(f"line {line_no}: invalid doc_type format")
    if isinstance(record.get("modality"), str) and not _MODALITY_RE.fullmatch(record["modality"]):
        violations.append(f"line {line_no}: invalid modality format")
    if isinstance(record.get("error_class"), str) and not _ERROR_CLASS_RE.fullmatch(record["error_class"]):
        violations.append(f"line {line_no}: invalid error_class format")
    signature = record.get("structural_signature")
    if isinstance(signature, str) and not _SIGNATURE_RE.fullmatch(signature):
        violations.append(f"line {line_no}: invalid structural_signature format")
    if isinstance(action, str) and not _ACTION_RE.fullmatch(action):
        violations.append(f"line {line_no}: invalid loop1_action format")
    if record.get("loop1_attempted") is False:
        violations.append(f"line {line_no}: loop1_attempted must be true for a queue attempt")
    if record.get("loop1_resolved") is True:
        if not isinstance(action, str) or not action:
            violations.append(f"line {line_no}: resolved record must carry non-empty loop1_action")
        if record.get("proof_verified") is not True:
            violations.append(f"line {line_no}: resolved record must have proof_verified=true")
    return violations


def load_queue(path: Path) -> list[dict[str, object]]:
    """Read and validate the JSONL queue, failing closed on schema or PII leaks."""
    if not path.is_file():
        raise QueueAbortError([f"queue file does not exist: {path}"])
    records: list[dict[str, object]] = []
    violations: list[str] = []
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            record = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            violations.append(f"line {line_no}: invalid JSON ({exc.__class__.__name__})")
            continue
        record_violations = _schema_violations(record, line_no)
        if isinstance(record, dict):
            record_violations.extend(_record_pii_violations(record, line_no))
        if record_violations:
            violations.extend(record_violations)
        elif isinstance(record, dict):
            records.append(record)
    if violations:
        raise QueueAbortError(violations)
    return records


def cluster_records(records: list[dict[str, object]]) -> list[dict[str, object]]:
    """Cluster observations by (doc_type, modality, error_class, loop1_action)."""
    groups: dict[tuple[str, str, str, str | None], dict[str, object]] = {}
    for record in records:
        action = record.get("loop1_action")
        key = (
            str(record["doc_type"]),
            str(record["modality"]),
            str(record["error_class"]),
            action if isinstance(action, str) else None,
        )
        entry = groups.setdefault(
            key,
            {
                "count": 0,
                "loop1_resolved_count": 0,
                "proof_verified_count": 0,
                "signatures": Counter(),
            },
        )
        entry["count"] = int(entry["count"]) + 1
        if record.get("loop1_resolved") is True:
            entry["loop1_resolved_count"] = int(entry["loop1_resolved_count"]) + 1
        if record.get("proof_verified") is True:
            entry["proof_verified_count"] = int(entry["proof_verified_count"]) + 1
        signatures = entry["signatures"]
        assert isinstance(signatures, Counter)
        signatures[str(record["structural_signature"])] += 1
    ordered = sorted(
        groups.items(),
        key=lambda item: (
            -int(item[1]["count"]),
            item[0][0],
            item[0][1],
            item[0][2],
            item[0][3] or "",
            item[0][3] is None,
        ),
    )
    clusters: list[dict[str, object]] = []
    for index, (key, data) in enumerate(ordered, start=1):
        doc_type, modality, error_class, loop1_action = key
        signatures = data["signatures"]
        assert isinstance(signatures, Counter)
        count = int(data["count"])
        resolved = int(data["loop1_resolved_count"])
        clusters.append(
            {
                "cluster_id": f"C{index:02d}",
                "doc_type": doc_type,
                "modality": modality,
                "error_class": error_class,
                "loop1_action": loop1_action,
                "count": count,
                "loop1_resolved_count": resolved,
                "loop1_unresolved_count": count - resolved,
                "proof_verified_count": int(data["proof_verified_count"]),
                "structural_signatures": [
                    {"signature": signature, "count": amount}
                    for signature, amount in sorted(signatures.items(), key=lambda item: (-item[1], item[0]))
                ],
            }
        )
    return clusters


def filter_clusters(clusters: list[dict[str, object]], min_cluster_size: int) -> list[dict[str, object]]:
    """Keep only clusters with at least min_cluster_size observations."""
    return [cluster for cluster in clusters if int(cluster["count"]) >= min_cluster_size]


def build_prompt_packet(
    clusters: list[dict[str, object]],
    *,
    generated_at: str,
    min_cluster_size: int,
) -> str:
    """Render a strictly anonymous Loop 2 prompt packet with anti-decay rules."""
    lines = [
        "# RSI Loop 2 Prompt Packet",
        "",
        f"- generated_at: {generated_at}",
        f"- minimum cluster size: {min_cluster_size}",
        "- source: PII-free Loop 1 failure queue metadata only",
        "- anonymity: no entity names, no ledger names, no source filenames, no raw nonzero rupee amounts",
        "",
        "## Target clusters",
        "",
    ]
    for cluster in clusters:
        action = cluster["loop1_action"] if cluster["loop1_action"] is not None else "(none)"
        lines.extend(
            [
                f"### {cluster['cluster_id']}: {cluster['doc_type']} / {cluster['modality']} / "
                f"{cluster['error_class']} / {action}",
                f"- observations: {cluster['count']} "
                f"(loop1_resolved={cluster['loop1_resolved_count']}, "
                f"loop1_unresolved={cluster['loop1_unresolved_count']}, "
                f"proof_verified={cluster['proof_verified_count']})",
                "- structural signatures:",
            ]
        )
        for item in cluster["structural_signatures"]:
            lines.append(f"  - `{item['signature']}` x {item['count']}")
        lines.append("")
    lines.extend(
        [
            "## ArtRL-style harder boundary synthetic test requirements",
            "",
            "For every target cluster:",
            "1. Add deterministic synthetic regression cases that reproduce the structural failure class "
            "without using any real entity, ledger, filename, or corpus identifier.",
            "2. Generate harder boundary variants one step beyond the observed structural signature: "
            "shift row counts across the boundary, split a parent/child or carry pair across pages, "
            "vary blank/total/group markers, and include a poison boundary that must still fail closed.",
            "3. Prove every accepted repair with exact Decimal tie-out to Rs.0.00 and preserve every "
            "source amount, name, and page citation.",
            "4. Include negative tests proving fail-closed integrity traps still fire (for example: "
            "unresolved opening difference or truncated opening balance) and that ambiguity is not force-passed.",
            "5. Verify the new deterministic cases fail before the fix and pass after it.",
            "",
            "## Anti-decay rules",
            "",
            "- Prefer consolidating existing rules over adding new branches or code bloat; if a new rule "
            "overlaps an existing rule, merge or replace it.",
            "- Never weaken fail-closed traps or exact Rs.0.00 proofs.",
            "- Never special-case filenames, entity names, document hashes, or corpus case IDs.",
            "- Keep deterministic accounting/export code model-free; route any provider call only through "
            "src/ai if strictly required.",
            "- Do not edit protected sensor files under checks/ or weaken any gate or test; implement "
            "general fixes in src/ and deterministic regression tests in tests/.",
            "- Keep the change minimal and general so the same structural boundary generalizes to unseen "
            "documents.",
            "",
            "## Required verification before handoff",
            "",
            "- Run the offline gates locally: sensor immutability, diff audit, and the full offline suite.",
            "- Keep every existing regression green and preserve exact Decimal fail-closed behavior.",
            "",
        ]
    )
    return "\n".join(lines)


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")


def utc_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _display_path(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(path)


def resolve_agent_command(agent_cmd: str | None, prompt_file: str) -> list[str]:
    """Resolve the agent command template and substitute ``{prompt_file}``."""
    template = (agent_cmd or "").strip() or os.environ.get("RSI_LOOP2_AGENT_CMD", "").strip()
    if not template:
        template = DEFAULT_AGENT_CMD
    try:
        tokens = shlex.split(template)
    except ValueError as exc:
        raise ValueError(f"Invalid agent command template: {exc}") from exc
    if not tokens:
        raise ValueError("Agent command template is empty")
    replaced = False
    resolved: list[str] = []
    for token in tokens:
        if "{prompt_file}" in token:
            token = token.replace("{prompt_file}", prompt_file)
            replaced = True
        resolved.append(token)
    if not replaced:
        resolved.append(prompt_file)
    return resolved


def _tail(text: str, max_lines: int = 20, max_chars: int = 2400) -> str:
    trimmed = "\n".join(text.splitlines()[-max_lines:])
    return trimmed[-max_chars:]


def _run_process(
    command: list[str],
    cwd: Path,
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr = exc.stderr if isinstance(exc.stderr, str) else ""
        return subprocess.CompletedProcess(
            command, 124, stdout=stdout, stderr=(stderr + "\ncommand timed out").strip()
        )
    except OSError as exc:
        return subprocess.CompletedProcess(command, 127, stdout="", stderr=f"{type(exc).__name__}: {exc}")


def _git(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return _run_process(["git", *args], repo_root)


def _git_ok(repo_root: Path, *args: str) -> str:
    result = _git(repo_root, *args)
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def _is_dirty(repo_root: Path) -> bool:
    return bool(_git_ok(repo_root, "status", "--porcelain=v1", "--untracked-files=all").strip())


def _has_changes(repo_root: Path, base_commit: str) -> bool:
    status = _git_ok(repo_root, "status", "--porcelain=v1", "--untracked-files=all").strip()
    head = _git_ok(repo_root, "rev-parse", "HEAD").strip()
    return bool(status) or head != base_commit


def _new_sandbox_branch(repo_root: Path, timestamp: str) -> str:
    base = f"rsi/loop2-{timestamp}"
    candidate = base
    suffix = 1
    while _git(repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}").returncode == 0:
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _discard_sandbox(
    repo_root: Path,
    base_commit: str,
    starting_branch: str,
    sandbox_branch: str,
) -> None:
    _git(repo_root, "reset", "--hard", base_commit)
    _git(repo_root, "clean", "-fd")
    _git(repo_root, "checkout", starting_branch)
    _git(repo_root, "branch", "-D", sandbox_branch)


def parse_live_scorecard(output: str) -> dict[str, object]:
    """Parse rsi_loop1_eval live totals and per-document pass sets."""
    scalar_patterns = {
        "total_pdfs": r"^total_pdfs=(\d+)$",
        "deterministic_passes": r"^deterministic_passes=(\d+)$",
        "loop1_triggers": r"^loop1_triggers=(\d+)$",
        "loop1_recoveries": r"^loop1_recoveries=(\d+)$",
        "total_passes": r"^total_passes=(\d+)$",
        "loop1_trigger_rate_pct": r"^loop1_trigger_rate_pct=([0-9]+(?:\.[0-9]+)?)$",
    }
    scorecard: dict[str, object] = {}
    for name, pattern in scalar_patterns.items():
        match = re.search(pattern, output, re.MULTILINE)
        if match is None:
            raise ValueError(f"live scorecard missing {name}")
        value = match.group(1)
        scorecard[name] = float(value) if name == "loop1_trigger_rate_pct" else int(value)
    deterministic: set[str] = set()
    passed: set[str] = set()
    for match in re.finditer(r"^pass (\S+): deterministic solver tie-out", output, re.MULTILINE):
        deterministic.add(match.group(1))
        passed.add(match.group(1))
    for match in re.finditer(r"^loop1 (\S+): modality=\S+ recovered=(True|False)", output, re.MULTILINE):
        if match.group(2) == "True":
            passed.add(match.group(1))
    scorecard["deterministic_cases"] = sorted(deterministic)
    scorecard["passed_cases"] = sorted(passed)
    return scorecard


def compare_scorecards(before: dict[str, object], after: dict[str, object]) -> list[str]:
    """Gate 4: deterministic passes improved, Loop 1 trigger rate dropped, zero regressions."""
    errors: list[str] = []
    if int(after["deterministic_passes"]) <= int(before["deterministic_passes"]):
        errors.append(
            f"deterministic passes did not improve ({before['deterministic_passes']} -> "
            f"{after['deterministic_passes']})"
        )
    if float(after["loop1_trigger_rate_pct"]) >= float(before["loop1_trigger_rate_pct"]):
        errors.append(
            f"Loop 1 trigger rate did not drop ({before['loop1_trigger_rate_pct']}% -> "
            f"{after['loop1_trigger_rate_pct']}%)"
        )
    if int(after["total_passes"]) < int(before["total_passes"]):
        errors.append(
            f"total passes regressed ({before['total_passes']} -> {after['total_passes']})"
        )
    before_passed = set(before.get("passed_cases", []))
    after_passed = set(after.get("passed_cases", []))
    regressed = sorted(before_passed - after_passed)
    if regressed:
        errors.append(f"pass regressions: {', '.join(regressed)}")
    before_det = set(before.get("deterministic_cases", []))
    after_det = set(after.get("deterministic_cases", []))
    det_regressed = sorted(before_det - after_det)
    if det_regressed:
        errors.append(f"deterministic regressions: {', '.join(det_regressed)}")
    return errors


def _run_live_eval(repo_root: Path, corpus: Path, budget_inr: float) -> tuple[int, str]:
    command = [
        sys.executable,
        "checks/evals/rsi_loop1_eval.py",
        "--live",
        "--corpus",
        str(corpus),
        "--budget-inr",
        str(budget_inr),
    ]
    result = _run_process(command, repo_root)
    output = (result.stdout + "\n" + result.stderr).strip()
    return result.returncode, output


def _write_report(report_dir: Path, timestamp: str, payload: dict[str, object]) -> Path:
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / f"report_{timestamp}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _cluster_summary(clusters: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        {
            "cluster_id": cluster["cluster_id"],
            "doc_type": cluster["doc_type"],
            "modality": cluster["modality"],
            "error_class": cluster["error_class"],
            "loop1_action": cluster["loop1_action"],
            "count": cluster["count"],
            "loop1_resolved_count": cluster["loop1_resolved_count"],
            "loop1_unresolved_count": cluster["loop1_unresolved_count"],
        }
        for cluster in clusters
    ]


def _build_pr_body(
    clusters: list[dict[str, object]],
    scorecard: dict[str, object] | None,
    gate_results: list[CommandOutcome],
) -> str:
    lines = [
        "## RSI Loop 2 Night Shift",
        "",
        "Automated deterministic fix for anonymous failure-queue clusters.",
        "",
        "### Gate results",
    ]
    for gate in gate_results:
        lines.append(f"- `{gate.name}`: {'PASS' if gate.ok else 'FAIL'}")
    lines.extend(["", "### Before / after scorecard"])
    if scorecard is None:
        lines.append("- Live corpus verification not requested; offline gates passed.")
    else:
        before = scorecard["before"]
        after = scorecard["after"]
        assert isinstance(before, dict) and isinstance(after, dict)
        lines.extend(
            [
                f"- deterministic passes: {before['deterministic_passes']} -> {after['deterministic_passes']}",
                f"- Loop 1 trigger rate: {before['loop1_trigger_rate_pct']}% -> {after['loop1_trigger_rate_pct']}%",
                f"- total passes: {before['total_passes']} -> {after['total_passes']}",
                "- regressions: none",
            ]
        )
    lines.extend(["", "### Target clusters"])
    for cluster in clusters:
        action = cluster["loop1_action"] if cluster["loop1_action"] is not None else "(none)"
        lines.append(
            f"- {cluster['cluster_id']}: `{cluster['doc_type']}` / `{cluster['modality']}` / "
            f"`{cluster['error_class']}` / `{action}` (observations={cluster['count']})"
        )
    lines.extend(
        [
            "",
            "### Anti-decay",
            "- Prefer consolidated rules over bloat.",
            "- Fail-closed traps and exact Rs.0.00 proofs unchanged.",
            "- Anonymous artifacts only; no entity names, filenames, or raw nonzero rupee amounts.",
            "",
        ]
    )
    return "\n".join(lines)


def run_loop(
    *,
    repo_root: Path,
    queue_path: Path,
    report_dir: Path,
    min_cluster_size: int,
    agent_cmd: str | None,
    agent_timeout: float,
    verify_live_corpus: Path | None,
    verify_live_budget_inr: float,
    open_pr: bool,
) -> int:
    """Execute the Loop 2 --run workflow with fail-closed discard semantics."""
    timestamp = utc_timestamp()
    isolated = utc_iso()
    starting_branch = ""
    sandbox_branch = ""
    base_commit = ""
    prompt_file_display = ""
    gate_results: list[CommandOutcome] = []
    scorecard: dict[str, object] | None = None
    keep_changes = False
    outcome = "aborted"
    failed_gate: str | None = None
    failure_detail: str | None = None
    commit_sha: str | None = None
    pr_output: str | None = None

    def finish(exit_code: int) -> int:
        report_payload: dict[str, object] = {
            "timestamp": isolated,
            "outcome": outcome,
            "discarded": not keep_changes,
            "failed_gate": failed_gate,
            "failure_detail": failure_detail,
            "starting_branch": starting_branch,
            "sandbox_branch": sandbox_branch,
            "base_commit": base_commit or None,
            "commit_sha": commit_sha,
            "prompt_file": prompt_file_display or None,
            "gates": [
                {"name": gate.name, "ok": gate.ok, "returncode": gate.returncode, "tail": gate.tail}
                for gate in gate_results
            ],
            "scorecard": scorecard,
            "pr_output": pr_output,
        }
        try:
            report_path = _write_report(report_dir, timestamp, report_payload)
            print(f"Loop 2 report: {report_path}")
        except OSError as exc:
            print(f"Loop 2 report write failed: {exc}")
        return exit_code

    try:
        records = load_queue(queue_path)
    except QueueAbortError as exc:
        failed_gate = "queue_validation"
        failure_detail = "; ".join(exc.violations)
        print("PII FIREWALL / SCHEMA HARD ABORT:")
        for violation in exc.violations:
            print(f"  - {violation}")
        outcome = "aborted"
        return finish(1)

    clusters = filter_clusters(cluster_records(records), min_cluster_size)
    print(f"Queue records: {len(records)}; eligible clusters: {len(clusters)}")
    if not clusters:
        outcome = "no_clusters"
        print(f"No clusters meet --min-cluster-size={min_cluster_size}; exiting cleanly.")
        return 0

    if _is_dirty(repo_root):
        failed_gate = "dirty_tree"
        failure_detail = "working tree is dirty; commit or stash changes before --run"
        print(f"Refusing --run: {failure_detail}")
        return finish(1)

    starting_branch = _git_ok(repo_root, "branch", "--show-current").strip()
    if not starting_branch or starting_branch == "HEAD":
        failed_gate = "detached_head"
        failure_detail = "detached HEAD is not supported; check out a branch first"
        print(f"Refusing --run: {failure_detail}")
        return finish(1)

    corpus_path: Path | None = None
    if verify_live_corpus is not None:
        corpus_path = verify_live_corpus
        if not corpus_path.is_absolute():
            corpus_path = repo_root / corpus_path
        if not corpus_path.is_dir():
            failed_gate = "verify_live_corpus"
            failure_detail = f"corpus directory does not exist: {corpus_path}"
            print(f"Refusing --run: {failure_detail}")
            return finish(1)

    packet_text = build_prompt_packet(clusters, generated_at=isolated, min_cluster_size=min_cluster_size)
    packet_violations = text_pii_violations(packet_text)
    if packet_violations:
        failed_gate = "prompt_pii_firewall"
        failure_detail = "; ".join(packet_violations)
        print("Prompt packet PII firewall HARD ABORT:")
        for violation in packet_violations:
            print(f"  - {violation}")
        return finish(1)

    report_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = report_dir / f"prompt_packet_{timestamp}.md"
    prompt_path.write_text(packet_text, encoding="utf-8")
    prompt_file_display = _display_path(prompt_path, repo_root)
    print(f"Prompt packet: {prompt_file_display}")

    try:
        resolved_command = resolve_agent_command(agent_cmd, prompt_file_display)
    except ValueError as exc:
        failed_gate = "agent_command"
        failure_detail = str(exc)
        print(f"Agent command resolution failed: {exc}")
        return finish(1)

    if corpus_path is not None:
        print("[loop2] baseline live corpus scorecard...")
        before_rc, before_output = _run_live_eval(repo_root, corpus_path, verify_live_budget_inr)
        if before_rc != 0:
            failed_gate = "verify_live_corpus_baseline"
            failure_detail = _tail(before_output)
            print(f"Baseline live corpus eval failed (exit {before_rc}).")
            return finish(1)
        try:
            before_scorecard = parse_live_scorecard(before_output)
        except ValueError as exc:
            failed_gate = "verify_live_corpus_baseline"
            failure_detail = str(exc)
            print(f"Baseline live scorecard parse failed: {exc}")
            return finish(1)
        scorecard = {"before": before_scorecard}

    base_commit = _git_ok(repo_root, "rev-parse", "HEAD").strip()
    sandbox_branch = _new_sandbox_branch(repo_root, timestamp)
    try:
        _git_ok(repo_root, "checkout", "-b", sandbox_branch)
        print(f"[loop2] sandbox branch: {sandbox_branch}")

        print(f"[loop2] executing agent: {shlex.join(resolved_command)}")
        agent_env = dict(os.environ)
        agent_env["RSI_LOOP2_PROMPT_FILE"] = str(prompt_path)
        agent_result = _run_process(
            resolved_command, repo_root, timeout=agent_timeout, env=agent_env
        )
        agent_tail = _tail((agent_result.stdout + "\n" + agent_result.stderr).strip())
        gate_results.append(
            CommandOutcome("agent", agent_result.returncode, agent_tail, agent_result.returncode == 0)
        )
        if agent_result.returncode != 0:
            failed_gate = "agent"
            failure_detail = f"agent exited with code {agent_result.returncode}"
        elif not _has_changes(repo_root, base_commit):
            failed_gate = "no_changes"
            failure_detail = "agent produced no repository changes"
        else:
            for gate_name, gate_command in (
                ("lint_sensor_immutability", [sys.executable, "checks/lint_sensor_immutability.py"]),
                ("audit_diff", [sys.executable, "checks/audit_diff.py"]),
                ("init.sh", ["./init.sh"]),
            ):
                print(f"[loop2] gate {gate_name}...")
                gate_process = _run_process(gate_command, repo_root)
                gate_output = (gate_process.stdout + "\n" + gate_process.stderr).strip()
                gate_ok = gate_process.returncode == 0
                gate_results.append(
                    CommandOutcome(gate_name, gate_process.returncode, _tail(gate_output), gate_ok)
                )
                if not gate_ok:
                    failed_gate = gate_name
                    failure_detail = f"{gate_name} failed with exit code {gate_process.returncode}"
                    break

            if failed_gate is None and corpus_path is not None:
                print("[loop2] gate verify_live_corpus...")
                after_rc, after_output = _run_live_eval(repo_root, corpus_path, verify_live_budget_inr)
                after_tail = _tail(after_output)
                if after_rc != 0:
                    gate_results.append(CommandOutcome("verify_live_corpus", after_rc, after_tail, False))
                    failed_gate = "verify_live_corpus"
                    failure_detail = f"live corpus eval failed with exit code {after_rc}"
                else:
                    try:
                        after_scorecard = parse_live_scorecard(after_output)
                        before_scorecard = scorecard["before"] if scorecard else {}
                        assert isinstance(before_scorecard, dict)
                        comparison_errors = compare_scorecards(before_scorecard, after_scorecard)
                    except (ValueError, AssertionError) as exc:
                        comparison_errors = [f"scorecard parse failed: {exc}"]
                        after_scorecard = None
                    scorecard = {"before": before_scorecard, "after": after_scorecard}
                    gate_ok = not comparison_errors
                    gate_results.append(
                        CommandOutcome(
                            "verify_live_corpus",
                            0 if gate_ok else 1,
                            "; ".join(comparison_errors) if comparison_errors else after_tail,
                            gate_ok,
                        )
                    )
                    if comparison_errors:
                        failed_gate = "verify_live_corpus"
                        failure_detail = "; ".join(comparison_errors)

        if failed_gate is None:
            status_text = _git_ok(
                repo_root, "status", "--porcelain=v1", "--untracked-files=all"
            ).strip()
            if status_text:
                _git_ok(repo_root, "add", "-A")
                commit_message = (
                    f"fix(rsi-loop2): deterministic fixes for {len(clusters)} queued cluster(s)"
                )
                commit_result = _git(repo_root, "commit", "-m", commit_message)
                if commit_result.returncode != 0:
                    failed_gate = "commit"
                    failure_detail = _tail((commit_result.stdout + "\n" + commit_result.stderr).strip())
            if failed_gate is None:
                commit_sha = _git_ok(repo_root, "rev-parse", "HEAD").strip()
                if commit_sha == base_commit:
                    failed_gate = "commit"
                    failure_detail = "no commit could be created"
                else:
                    keep_changes = True
                    outcome = "passed"
                    print(f"[loop2] all gates passed; committed {commit_sha[:12]} on {sandbox_branch}")
    except Exception as exc:  # noqa: BLE001 - always discard on unexpected runner failure
        failed_gate = failed_gate or "runner_error"
        failure_detail = f"{type(exc).__name__}: {exc}"
    finally:
        if not keep_changes and starting_branch and base_commit and sandbox_branch:
            print(f"[loop2] discarding sandbox branch {sandbox_branch} after failure...")
            _discard_sandbox(repo_root, base_commit, starting_branch, sandbox_branch)

    if not keep_changes:
        outcome = "discarded"
        if failed_gate:
            print(f"[loop2] FAILED gate={failed_gate}: {failure_detail}")
            for gate in gate_results:
                if not gate.ok:
                    print(f"--- {gate.name} output tail ---")
                    print(gate.tail)
        return finish(1)

    exit_code = 0
    if open_pr:
        pr_title = f"fix(rsi-loop2): deterministic fixes for {len(clusters)} failure cluster(s)"
        pr_body = _build_pr_body(clusters, scorecard, gate_results)
        pr_process = _run_process(
            [
                "gh",
                "pr",
                "create",
                "--base",
                starting_branch,
                "--head",
                sandbox_branch,
                "--title",
                pr_title,
                "--body",
                pr_body,
            ],
            repo_root,
        )
        pr_output = (pr_process.stdout + "\n" + pr_process.stderr).strip()
        if pr_process.returncode != 0:
            outcome = "passed_pr_failed"
            failure_detail = f"gh pr create failed with exit code {pr_process.returncode}"
            exit_code = 1
            print(f"[loop2] {failure_detail}: {_tail(pr_output)}")
        else:
            print(f"[loop2] PR opened: {pr_output}")
    return finish(exit_code)


def run_dry(
    *,
    repo_root: Path,
    queue_path: Path,
    report_dir: Path,
    min_cluster_size: int,
    agent_cmd: str | None,
) -> int:
    """Validate queue + PII firewall, print clusters and agent command preview."""
    if min_cluster_size < 1:
        print("--min-cluster-size must be >= 1")
        return 1
    try:
        records = load_queue(queue_path)
    except QueueAbortError as exc:
        print("PII FIREWALL / SCHEMA HARD ABORT:")
        for violation in exc.violations:
            print(f"  - {violation}")
        return 1
    clusters = cluster_records(records)
    eligible = filter_clusters(clusters, min_cluster_size)
    print(f"PII firewall: OK ({len(records)} records)")
    packet_text = build_prompt_packet(
        eligible, generated_at=utc_iso(), min_cluster_size=min_cluster_size
    )
    packet_violations = text_pii_violations(packet_text)
    if packet_violations:
        print("Prompt packet PII firewall HARD ABORT:")
        for violation in packet_violations:
            print(f"  - {violation}")
        return 1
    print("Prompt packet PII firewall: OK")
    print(f"Clusters total={len(clusters)} eligible={len(eligible)} min_cluster_size={min_cluster_size}")
    for cluster in clusters:
        action = cluster["loop1_action"] if cluster["loop1_action"] is not None else "(none)"
        marker = "*" if int(cluster["count"]) >= min_cluster_size else " "
        print(
            f"{marker} {cluster['cluster_id']} count={cluster['count']} "
            f"doc_type={cluster['doc_type']} modality={cluster['modality']} "
            f"error_class={cluster['error_class']} loop1_action={action} "
            f"resolved={cluster['loop1_resolved_count']} unresolved={cluster['loop1_unresolved_count']}"
        )
    if not eligible:
        print(f"No clusters meet --min-cluster-size={min_cluster_size}; --run would exit cleanly.")
    timestamp = utc_timestamp()
    prompt_display = _display_path(report_dir / f"prompt_packet_{timestamp}.md", repo_root)
    try:
        resolved = resolve_agent_command(agent_cmd, prompt_display)
    except ValueError as exc:
        print(f"Agent command resolution failed: {exc}")
        return 1
    print("Resolved agent command preview: " + shlex.join(resolved))
    print("Dry run complete: no branch created, no agent executed, no files written.")
    return 0


def _write_queue(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(record, sort_keys=True) + "\n" for record in records),
        encoding="utf-8",
    )


def _queue_record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "doc_type": "trial_balance",
        "modality": "scanned",
        "error_class": "StageBSolverError",
        "structural_signature": "rows=2",
        "loop1_attempted": True,
        "loop1_action": None,
        "loop1_resolved": False,
        "proof_verified": False,
    }
    record.update(overrides)
    return record


def _make_temp_repo(repo: Path, *, init_exit: int) -> None:
    (repo / "checks").mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "reports").mkdir()
    (repo / ".gitignore").write_text("/reports/\n__pycache__/\n", encoding="utf-8")
    (repo / "src" / "app.py").write_text("def answer():\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_app.py").write_text(
        "def test_placeholder():\n    assert True\n", encoding="utf-8"
    )
    (repo / "checks" / "lint_sensor_immutability.py").write_text(
        "print('Sensor immutability OK')\n", encoding="utf-8"
    )
    (repo / "checks" / "audit_diff.py").write_text("print('audit ok')\n", encoding="utf-8")
    init_script = repo / "init.sh"
    init_script.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\necho 'temp init gate'\n"
        + ("exit 1\n" if init_exit else "exit 0\n"),
        encoding="utf-8",
    )
    init_script.chmod(0o755)
    _run_process(["git", "init", "-b", "main"], repo)
    _git_ok(repo, "config", "user.email", "selftest@example.invalid")
    _git_ok(repo, "config", "user.name", "Loop2 Self Test")
    _git_ok(repo, "add", "-A")
    _git_ok(repo, "commit", "-m", "initial")


def _write_fake_agent(path: Path) -> None:
    path.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "prompt = Path(sys.argv[1])\n"
        "if not prompt.is_file():\n"
        "    raise SystemExit(3)\n"
        "root = Path.cwd()\n"
        "(root / 'src' / 'app.py').write_text('def answer():\\n    return 2\\n')\n"
        "(root / 'tests' / 'test_agent.py').write_text('def test_agent():\\n    assert True\\n')\n",
        encoding="utf-8",
    )


def self_test() -> int:
    """Run offline temp-repo tests for clustering, PII abort, and discard semantics."""
    failures: list[str] = []
    with tempfile.TemporaryDirectory(prefix="rsi_loop2_selftest_") as temp_name:
        temp = Path(temp_name)
        records = [
            _queue_record(),
            _queue_record(structural_signature="rows=35"),
            _queue_record(
                modality="digital",
                loop1_action="structural_repair",
                loop1_resolved=True,
                proof_verified=True,
                structural_signature="rows=35",
            ),
            _queue_record(
                doc_type="balance_sheet",
                modality="mixed",
                error_class="MetadataSheetError",
                structural_signature="rows=10",
            ),
        ]
        queue = temp / "valid_queue.jsonl"
        _write_queue(queue, records)

        try:
            loaded = load_queue(queue)
            clusters = cluster_records(loaded)
            if len(clusters) != 3:
                failures.append(f"clustering expected 3 clusters, got {len(clusters)}")
            keys = {
                (c["doc_type"], c["modality"], c["error_class"], c["loop1_action"])
                for c in clusters
            }
            expected_key = ("balance_sheet", "mixed", "MetadataSheetError", None)
            if expected_key not in keys:
                failures.append("clustering is not extensible across doc_type/modality")
            scanned = next(
                (
                    c
                    for c in clusters
                    if c["doc_type"] == "trial_balance"
                    and c["modality"] == "scanned"
                    and c["loop1_action"] is None
                ),
                None,
            )
            if scanned is None or scanned["count"] != 2:
                failures.append("scanned trial_balance cluster count mismatch")
            if len(filter_clusters(clusters, 2)) != 1:
                failures.append("min-cluster-size filtering mismatch")
            packet = build_prompt_packet(clusters, generated_at=utc_iso(), min_cluster_size=1)
            if "ArtRL-style" not in packet or "Anti-decay rules" not in packet:
                failures.append("prompt packet missing ArtRL/anti-decay requirements")
            if "Rs.0.00" not in packet or "fail-closed" not in packet:
                failures.append("prompt packet missing exact-proof/fail-closed rules")
            if text_pii_violations(packet):
                failures.append("prompt packet failed anonymous PII firewall")
            with redirect_stdout(io.StringIO()) as dry_text:
                dry_rc = run_dry(
                    repo_root=temp,
                    queue_path=queue,
                    report_dir=temp / "reports" / "rsi_loop2",
                    min_cluster_size=1,
                    agent_cmd=None,
                )
            if dry_rc != 0 or "Resolved agent command preview:" not in dry_text.getvalue():
                failures.append("dry-run on valid queue failed")
            if (temp / "reports" / "rsi_loop2").exists():
                failures.append("dry-run mutated report directory")
        except QueueAbortError as exc:
            failures.append(f"valid queue aborted: {exc}")

        # Benign structural count tokens must pass the prompt PII firewall.
        structural_signature = (
            "rows=113;suspects=3;blank=0;bf=0;cf=0;gt=1;bold_group=3;"
            "total_label=1;dup_parent=0;kinds=grand_total:1,ledger:111,total:1"
        )
        benign_queue = temp / "benign_structural.jsonl"
        _write_queue(benign_queue, [_queue_record(structural_signature=structural_signature)])
        try:
            benign_records = load_queue(benign_queue)
            benign_packet = build_prompt_packet(
                cluster_records(benign_records), generated_at=utc_iso(), min_cluster_size=1
            )
            if text_pii_violations(benign_packet):
                failures.append("benign structural count token tripped PII firewall")
        except QueueAbortError as exc:
            failures.append(f"benign structural count token aborted: {exc}")

        pii_cases = [
            (_queue_record(structural_signature="rows=2;total=742819.50"), "raw amount"),
            (_queue_record(entity_name="Bharat Steel Pvt Ltd"), "entity name"),
            (_queue_record(source_file="ledger-2024.pdf"), "filename"),
            (_queue_record(note="paid ₹500"), "currency amount"),
            (_queue_record(note="paid Rs. 1,250"), "rs grouped amount"),
            (_queue_record(note="paid INR 400"), "inr amount"),
            (_queue_record(note="amount: 1200"), "money context amount"),
            (_queue_record(note="balance: 50000"), "money context balance"),
        ]
        for record, label in pii_cases:
            bad_queue = temp / f"bad_{label.replace(' ', '_')}.jsonl"
            _write_queue(bad_queue, [record])
            try:
                load_queue(bad_queue)
                failures.append(f"PII leak ({label}) was not hard-aborted")
            except QueueAbortError as exc:
                if "742819.50" in str(exc):
                    failures.append("PII abort echoed raw amount")
            with redirect_stdout(io.StringIO()) as abort_text:
                abort_rc = run_dry(
                    repo_root=temp,
                    queue_path=bad_queue,
                    report_dir=temp / "reports" / "rsi_loop2",
                    min_cluster_size=1,
                    agent_cmd=None,
                )
            if abort_rc == 0 or "HARD ABORT" not in abort_text.getvalue():
                failures.append(f"dry-run did not abort PII leak ({label})")

        agent_script = temp / "fake_agent.py"
        _write_fake_agent(agent_script)
        agent_cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(agent_script))} {{prompt_file}}"

        # Gate-failure path: init.sh fails, so sandbox changes/branch must be discarded.
        fail_repo = temp / "fail_repo"
        _make_temp_repo(fail_repo, init_exit=1)
        fail_queue = fail_repo / "reports" / "rsi_failure_queue.jsonl"
        _write_queue(fail_queue, records)
        original_src = (fail_repo / "src" / "app.py").read_text(encoding="utf-8")
        with redirect_stdout(io.StringIO()):
            fail_rc = run_loop(
                repo_root=fail_repo,
                queue_path=fail_queue,
                report_dir=fail_repo / "reports" / "rsi_loop2",
                min_cluster_size=1,
                agent_cmd=agent_cmd,
                agent_timeout=30.0,
                verify_live_corpus=None,
                verify_live_budget_inr=2.0,
                open_pr=False,
            )
        if fail_rc == 0:
            failures.append("gate-failure run unexpectedly succeeded")
        try:
            if _git_ok(fail_repo, "branch", "--show-current").strip() != "main":
                failures.append("gate failure did not switch back to starting branch")
            branches = _git_ok(fail_repo, "branch", "--format=%(refname:short)").splitlines()
            if any(branch.startswith("rsi/loop2-") for branch in branches):
                failures.append("gate failure did not delete sandbox branch")
            if _git_ok(fail_repo, "status", "--porcelain=v1", "--untracked-files=all").strip():
                failures.append("gate failure left dirty working tree")
            if (fail_repo / "src" / "app.py").read_text(encoding="utf-8") != original_src:
                failures.append("gate failure did not discard agent source edit")
            if (fail_repo / "tests" / "test_agent.py").exists():
                failures.append("gate failure did not remove agent untracked test")
            reports = sorted((fail_repo / "reports" / "rsi_loop2").glob("report_*.json"))
            if not reports:
                failures.append("gate failure did not write report")
            else:
                report = json.loads(reports[-1].read_text(encoding="utf-8"))
                if report.get("outcome") != "discarded" or report.get("failed_gate") != "init.sh":
                    failures.append("gate failure report outcome/failed_gate mismatch")
        except (RuntimeError, OSError, json.JSONDecodeError) as exc:
            failures.append(f"gate-failure verification error: {exc}")

        # Gate-pass path: isolated branch keeps a clean commit and leaves main untouched.
        pass_repo = temp / "pass_repo"
        _make_temp_repo(pass_repo, init_exit=0)
        pass_queue = pass_repo / "reports" / "rsi_failure_queue.jsonl"
        _write_queue(pass_queue, records)
        main_before = _git_ok(pass_repo, "rev-parse", "main").strip()
        with redirect_stdout(io.StringIO()):
            pass_rc = run_loop(
                repo_root=pass_repo,
                queue_path=pass_queue,
                report_dir=pass_repo / "reports" / "rsi_loop2",
                min_cluster_size=1,
                agent_cmd=agent_cmd,
                agent_timeout=30.0,
                verify_live_corpus=None,
                verify_live_budget_inr=2.0,
                open_pr=False,
            )
        if pass_rc != 0:
            failures.append("gate-pass run failed")
        try:
            pass_branch = _git_ok(pass_repo, "branch", "--show-current").strip()
            if not pass_branch.startswith("rsi/loop2-"):
                failures.append("gate-pass run did not stay on sandbox branch")
            if _git_ok(pass_repo, "rev-parse", "main").strip() != main_before:
                failures.append("gate-pass run mutated main")
            if _git_ok(pass_repo, "status", "--porcelain=v1").strip():
                failures.append("gate-pass run did not commit cleanly")
            if "return 2" not in (pass_repo / "src" / "app.py").read_text(encoding="utf-8"):
                failures.append("gate-pass run commit missing agent change")
        except RuntimeError as exc:
            failures.append(f"gate-pass verification error: {exc}")

    if failures:
        print("RSI Loop 2 self-test: FAIL")
        for failure in failures:
            print(f"  - {failure}")
        return 1
    print(
        "RSI Loop 2 self-test: PASS "
        "(clustering, PII hard-abort, gate-failure discard, gate-pass commit)"
    )
    return 0


def _positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return number


def _positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a number") from exc
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--self-test", action="store_true", help="offline temp-repo self tests")
    mode.add_argument("--dry-run", action="store_true", help="validate queue + PII firewall; preview")
    mode.add_argument("--run", action="store_true", help="execute isolated agent + 4 gates")
    parser.add_argument("--queue", type=Path, default=None, help="JSONL failure queue path")
    parser.add_argument(
        "--min-cluster-size",
        type=_positive_int,
        default=1,
        help="minimum observations per actionable cluster (default: 1)",
    )
    parser.add_argument(
        "--agent-cmd",
        default=None,
        help="headless agent command template; supports {prompt_file} placeholder",
    )
    parser.add_argument(
        "--verify-live-corpus",
        type=Path,
        default=None,
        help="optional live corpus dir for gate 4 before/after comparison",
    )
    parser.add_argument(
        "--verify-live-budget-inr",
        type=_positive_float,
        default=2.0,
        help="Decisions INR cap per live corpus eval (default: 2.0)",
    )
    parser.add_argument("--open-pr", action="store_true", help="open a PR after all gates pass")
    parser.add_argument(
        "--agent-timeout",
        type=_positive_float,
        default=1800.0,
        help="agent wall-clock timeout in seconds (default: 1800)",
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=ROOT,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        default=None,
        help=argparse.SUPPRESS,
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.self_test:
        return self_test()
    repo_root = args.repo.resolve()
    queue_path = args.queue if args.queue is not None else DEFAULT_QUEUE
    if not queue_path.is_absolute():
        queue_path = repo_root / queue_path
    report_dir = args.report_dir if args.report_dir is not None else DEFAULT_REPORT_DIR
    if not report_dir.is_absolute():
        report_dir = repo_root / report_dir
    if args.dry_run:
        return run_dry(
            repo_root=repo_root,
            queue_path=queue_path,
            report_dir=report_dir,
            min_cluster_size=args.min_cluster_size,
            agent_cmd=args.agent_cmd,
        )
    return run_loop(
        repo_root=repo_root,
        queue_path=queue_path,
        report_dir=report_dir,
        min_cluster_size=args.min_cluster_size,
        agent_cmd=args.agent_cmd,
        agent_timeout=args.agent_timeout,
        verify_live_corpus=args.verify_live_corpus,
        verify_live_budget_inr=args.verify_live_budget_inr,
        open_pr=args.open_pr,
    )


if __name__ == "__main__":
    raise SystemExit(main())
