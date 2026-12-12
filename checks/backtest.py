"""F11 corpus runner. Run with python -m checks.backtest."""

import argparse
import csv
import fcntl
from dataclasses import asdict, dataclass, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import NamedTemporaryFile

from openpyxl import load_workbook

from src.ai import AIGatewayError, decode_json_response, suggest_head_mappings
from src.ai.gateway import use_call_policy
from src.engine.adjustments import apply_adjustments
from src.engine.entity import detect_entity
from src.engine.balance_sheet import LedgerMapping, PartnerTerms, compile_balance_sheet
from src.engine.suspense_validator import OpeningDifferenceError, validate_trial_balance
from src.export.presentation import Presentation, prepare_statement
from src.export.renderers import render_csv, render_pdf, render_xlsx
from src.ingest.pdf_trial_balance import read_pdf_trial_balance
from src.ingest.excel_trial_balance import read_excel_trial_balance
from src.schema import BALANCE_SHEET_HEADS

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "tests/fixtures/backtest"
REPORT = ROOT / "reports/backtest_latest.json"
DRAFT_ROOT = REPORT.parent / "backtest_drafts"
ZERO = Decimal(0)
HARD_INR_CAP = Decimal("1000")
# Bound multimodal input by the supported model's full context, independently
# of page count, image dimensions, or provider tokenization.
CONTEXT_LIMITS = {
    "command-a-vision-07-2025": 128 * 1024,
    # https://docs.cohere.com/v2/changelog/command-a-plus-05-2026
    "command-a-plus-05-2026": 128 * 1024,
    # Verified input token limit for Gemini 3.5 Flash-Lite:
    # https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite
    "gemini-3.5-flash-lite": 1_048_576,
}


class FixtureError(ValueError):
    """A required case input or reference is unavailable or invalid."""


class BudgetStop(AIGatewayError):
    """The next live request cannot safely be sent."""


@dataclass
class Budget:
    limit: Decimal
    spent: Decimal = ZERO
    reserved: Decimal = ZERO
    stopped: str | None = None
    reservation_path: Path | None = None
    unpriced_override: str | None = None
    usage_ledger: Path | None = None
    estimated_spent: Decimal = ZERO
    usage_lines_before: int = 0

    def __post_init__(self):
        if not self.limit.is_finite() or self.limit < 0:
            raise ValueError("Budget must be finite and non-negative")
        self.limit = min(self.limit, HARD_INR_CAP)
        if self.unpriced_override is not None and (not self.unpriced_override.strip() or self.usage_ledger is None):
            raise ValueError("An unpriced override requires a written reason and the existing usage ledger")

    def reserve(self, worst_case: Decimal) -> None:
        if not worst_case.is_finite() or worst_case < 0:
            raise BudgetStop("Invalid reservation")
        if self.stopped:
            raise BudgetStop(self.stopped)
        if self.reserved:
            raise BudgetStop("Previous request has an unsettled F12 usage record")
        if self.spent + worst_case > self.limit:
            self.stopped = f"Budget stop: next request can cost INR {worst_case:f}, remaining INR {self.limit - self.spent:f}"
            raise BudgetStop(self.stopped)
        if self.unpriced_override:
            self.usage_lines_before = len(self.usage_ledger.read_text().splitlines()) if self.usage_ledger.exists() else 0
        if self.reservation_path:
            self.reservation_path.write_text(json.dumps({'reserved_inr': str(worst_case)}) + '\n')
        self.reserved = worst_case

    def settle(self, cost: Decimal | None) -> None:
        if cost is None and self.unpriced_override:
            rows = self.usage_ledger.read_text().splitlines()
            if len(rows) != self.usage_lines_before + 1:
                raise BudgetStop("Concurrent usage prevents attributing an unknown charge; reservation retained")
            record = json.loads(rows[-1])
            if record.get('status') != 'failure' or _amount(record['inr_cost']):
                raise BudgetStop("Unknown charge does not match its usage record; reservation retained")
            audit = dict(usage_line=len(rows), usage_sha256=sha256(rows[-1].encode()).hexdigest(),
                         budget_upper_bound_inr=str(self.reserved), reason=self.unpriced_override,
                         source_doc_id=record.get('source_doc_id'), model_name=record.get('model_name'))
            with self.usage_ledger.with_suffix('.upper_bounds.jsonl').open('a') as stream:
                stream.write(json.dumps(audit, sort_keys=True) + '\n')
                stream.flush()
                os.fsync(stream.fileno())
            cost = self.reserved
            self.estimated_spent += cost
        if cost is None:
            self.stopped = "Budget stop: provider returned no reliable usage; worst-case reservation retained"
            return
        self.spent += cost
        if cost > self.reserved:
            self.stopped = "Budget stop: provider billing exceeded the configured model bounds"
        self.reserved = ZERO
        if self.reservation_path:
            self.reservation_path.unlink(missing_ok=True)


class CaseCalls:
    max_output_tokens = 8192

    def __init__(self, mode: str, budget: Budget):
        self.mock = mode == "mock"
        self.budget = budget
        self.period = {}
        self.mock_mapping = {}
        self.calls = 0
        self.periods = {}
        self.trace = {}

    def observe_response(self, feature: str, content: str) -> None:
        try:
            response = decode_json_response(content)
        except ValueError:
            response = content
        self.trace.setdefault(feature, []).append(response)
        self.trace.setdefault("raw_completions", {}).setdefault(feature, []).append(content)

    def mock_response(self, feature: str) -> str:
        self.calls += 1
        if feature == "F3":
            if "mock_rows" not in self.period:
                raise FixtureError("No verified mock transcription for the scanned or unreadable Trial Balance")
            rows = self.period["mock_rows"]
            layout = self.period.get("scanned_tally_layout")
            if layout == "signed_closing":
                rows = [
                    {"account_name": row["account_name"], "depth": 0,
                     "closing": row["debit"] + " Dr" if Decimal(row["debit"]) else row["credit"] + " Cr"}
                    for row in rows
                ]
            elif layout == "closing_pair":
                rows = [dict(row, depth=0) for row in rows]
            return json.dumps({"rows": rows, "grand_total": None})
        return json.dumps(self.mock_mapping)

    def before_request(self, model: str, input_rate: Decimal, output_rate: Decimal,
                       exchange_rate: Decimal) -> None:
        if model not in CONTEXT_LIMITS:
            raise BudgetStop(f"No verified token bound for live model {model!r}")
        worst_case = (CONTEXT_LIMITS[model] * input_rate + self.max_output_tokens * output_rate)
        self.budget.reserve(worst_case * exchange_rate / 1000)
        self.calls += 1

    def after_request(self, cost: Decimal | None) -> None:
        self.budget.settle(cost)


@dataclass(frozen=True)
class CaseResult:
    case_id: str
    status: str
    layer: str
    nature: str | None
    reason: str
    cost_inr: str
    draft_periods: tuple[dict, ...] = ()
    debug_artifact: str | None = None
    exported_periods: tuple[dict, ...] = ()


def _load_case(directory: Path) -> dict:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    source = ((directory / manifest["source_file"]).resolve() if "source_file" in manifest
              else directory.parent / "raw" / f"{directory.name}.pdf")
    if not source.resolve().is_relative_to(directory.parent.resolve()):
        raise FixtureError("Publisher source must stay inside the corpus")
    if not source.is_file():
        raise FixtureError(f"Publisher download unavailable: {manifest['source_url']}")
    if sha256(source.read_bytes()).hexdigest() != manifest["source_sha256"]:
        raise FixtureError("Publisher PDF SHA-256 differs from the manifest")
    outcome = manifest["expected_outcome"]
    if outcome not in {"export", "validate", "reject_opening_difference", "fixture_contract_error"} or not manifest["inputs"]:
        raise FixtureError("Expected a supported outcome and at least one input period")
    if outcome == "export" and manifest["entity_type"] not in BALANCE_SHEET_HEADS:
        raise FixtureError(f"No compiler taxonomy for {manifest['entity_type']}")
    if outcome == "reject_opening_difference" and not manifest.get("expected_reason"):
        raise FixtureError("Opening-difference case requires an expected reason")
    for period in manifest["inputs"]:
        pdf = (directory / period.get("file", period.get("pdf", ""))).resolve()
        if pdf != source.resolve() and not pdf.is_relative_to(directory.resolve()):
            raise FixtureError(f"Input PDF is outside the case: {pdf.name}")
        if pdf.suffix.lower() not in {".pdf", ".xlsx", ".xls"} or not pdf.is_file():
            raise FixtureError(f"Missing Trial Balance dataset: {pdf.name}")
        if period.get("scanned_tally_layout") not in (None, "signed_closing", "closing_pair"):
            raise FixtureError(f"Unsupported scanned Tally layout for {pdf.name}")
        period["pdf"] = pdf
        period["fy_start"] = date.fromisoformat(period["fy_start"])
        period["fy_end"] = date.fromisoformat(period["fy_end"])
        for field in ("expected_leaf_total", "expected_assets"):
            if field in period:
                period[field] = _amount(period[field])
    return manifest


def _amount(value: str) -> Decimal:
    amount = Decimal(value)
    if not amount.is_finite() or amount < 0:
        raise ValueError("Expected a finite, non-negative reference amount")
    return amount


def _path_label(path: Path) -> str:
    return str(path.relative_to(ROOT) if path.is_relative_to(ROOT) else path)


def _save_draft(view: Presentation, case_id: str, period_end: date) -> dict[str, str]:
    # Review status is verified in compiler/report metadata, not visible export labels.
    outputs = {"csv": render_csv(view), "xlsx": render_xlsx(view), "pdf": render_pdf(view)}
    csv_rows = list(csv.DictReader(StringIO(outputs["csv"].decode("utf-8"))))
    if not csv_rows or not {"Statement", "Particulars", "CY", "PY"}.issubset(csv_rows[0]):
        raise ValueError("CSV draft statement data missing")
    workbook = load_workbook(BytesIO(outputs["xlsx"]), read_only=True)
    try:
        if not any(any(value is not None for value in row)
                   for sheet in workbook for row in sheet.iter_rows(values_only=True)):
            raise ValueError("Excel draft statement data missing")
    finally:
        workbook.close()
    pdf_text = subprocess.run(["pdftotext", "-", "-"], input=outputs["pdf"],
                              check=True, capture_output=True).stdout.decode("utf-8")
    if not pdf_text.strip(" \n\r\t\f"):
        raise ValueError("PDF draft statement data missing")

    return _write_exports(outputs, case_id, period_end)


def _write_exports(outputs, case_id, period_end):
    directory = _case_output_directory(case_id)
    directory.mkdir(parents=True, exist_ok=True)
    paths = {}
    for extension, content in outputs.items():
        path = directory / f"statement-{period_end}.{extension}"
        path.write_bytes(content)
        paths[extension] = _path_label(path)
    return paths


def _case_output_directory(case_id: str) -> Path:
    if not case_id or case_id in {".", ".."} or Path(case_id).name != case_id:
        raise ValueError("Case ID must be a single directory name")
    directory = DRAFT_ROOT / case_id
    if DRAFT_ROOT.is_symlink() or directory.is_symlink():
        raise ValueError("Backtest output directories must not be symlinks")
    return directory


def run_case(directory: Path, *, mode: str, budget: Budget, debug_root: Path | None = None) -> CaseResult:
    # Clear once per case, including failed/validation-only reruns, while keeping
    # every successfully exported period from this run in the same flat folder.
    output = _case_output_directory(directory.name)
    if output.exists():
        shutil.rmtree(output)
    calls = CaseCalls(mode, budget)
    drafts, exports = [], []
    row = _grade_case(directory, calls, drafts, exports)
    if mode == "live" or row.status == "fail" or drafts:
        parent = (debug_root or REPORT.parent / "debug") / directory.name
        parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=parent, prefix=f"{mode}-",
                                suffix=".json", delete=False) as output:
            json.dump({"case_id": directory.name, "mode": mode, "status": row.status,
                       "layer": row.layer, "nature": row.nature, "reason": row.reason, "periods": calls.periods}, output, ensure_ascii=False, indent=2)
            output.write("\n")
        row = replace(row, debug_artifact=_path_label(Path(output.name)))
    return replace(row, draft_periods=tuple(drafts), exported_periods=tuple(exports))


def _grade_case(directory: Path, calls: CaseCalls, drafts: list[dict], exports: list[dict]) -> CaseResult:
    budget = calls.budget
    start = budget.spent - budget.estimated_spent
    layer = "ingest"
    stage_calls = 0
    period_end = None

    def result(status: str, reason: str, nature: str | None = None) -> CaseResult:
        if period_end and status == "fail":
            reason = f"FY ending {period_end}: {reason}"
        return CaseResult(directory.name, status, layer, nature, reason, str(budget.spent - budget.estimated_spent - start))

    try:
        manifest = _load_case(directory)
        outcome = manifest["expected_outcome"]
        partner_ratios = manifest.get("partner_ratios")
        partners = None if partner_ratios is None else {
            name: PartnerTerms(_amount(ratio)) for name, ratio in partner_ratios.items()
        }
        if outcome == "export" and manifest["entity_type"] == "partnership":
            if not partners or sum(term.ratio_percent for term in partners.values()) != 100:
                raise FixtureError("Partnership export requires documented partner ratios totaling 100%")
    except (OSError, TypeError, AttributeError, ValueError, KeyError, InvalidOperation) as exc:
        return result("fail", str(exc), "fixture_contract_error")

    failures = []
    with use_call_policy(calls):
        for period in manifest["inputs"]:
            try:
                calls.period = period
                period_end = period["fy_end"]
                source_id = f"{directory.name}:{period_end}"
                trace = {"F3": [], "F6": []}
                calls.trace = calls.periods[source_id] = trace
                layer, stage_calls = "ingest", calls.calls
                if outcome == "fixture_contract_error":
                    raise FixtureError(period.get("incomplete_reason") or "Fixture is marked incomplete")
                try:
                    common = dict(source_doc_id=source_id,
                                  entity_name=manifest.get("entity_name", directory.name),
                                  financial_year_start=period["fy_start"], financial_year_end=period_end)
                    if period["pdf"].suffix.lower() in {".xlsx", ".xls"}:
                        trial = read_excel_trial_balance(period["pdf"], **common)
                    else:
                        trial = read_pdf_trial_balance(
                            period["pdf"], user_id="system", **common,
                            scanned_tally_layout=period.get("scanned_tally_layout"),
                            on_text_extracted=lambda pages, trace=trace: trace.update(text_pages=pages),
                        )
                except OpeningDifferenceError as exc:
                    if outcome == "reject_opening_difference" and manifest["expected_reason"].casefold() in str(exc).casefold():
                        layer = "validate"
                        continue
                    raise

                trace["extracted_ledgers"] = [
                    {"account_name": line.account_name, "debit": str(line.current_year_debit),
                     "credit": str(line.current_year_credit)} for line in trial.lines
                ]
                layer = "validate"
                validation = validate_trial_balance(trial)
                if outcome == "reject_opening_difference":
                    raise ValueError(f"Required hard rejection was absent: {manifest['expected_reason']}")
                total = period.get("expected_leaf_total")
                if total is not None and validation.current_year.total_dr != total:
                    raise ValueError(f"Leaf debit total {validation.current_year.total_dr} differs from reference {total}")
                if outcome == "validate":
                    continue

                decision = detect_entity(trial.header, trial.lines)
                trace["entity_detection"] = {"entity_type": decision.entity_type,
                                             "confidence": str(decision.confidence), "reason": decision.reason}
                layer, stage_calls = "adjust", calls.calls
                adjusted = apply_adjustments(trial, ())
                layer = "ai_mapping"
                overrides = {name: LedgerMapping(head, ca_approved=True)
                             for name, head in period.get("overrides", {}).items()}
                context = {
                    line.account_name: f"Closing debit {line.current_year_debit}; credit {line.current_year_credit}"
                    for line in adjusted.trial_balance.lines if line.account_name not in overrides
                }
                if calls.mock:
                    heads = period.get("mock_heads", {})
                    if context.keys() != heads.keys():
                        raise FixtureError("Mock mapping keys differ from the extracted ledger names")
                    calls.mock_mapping = {
                        name: {"head": head, "confidence": "1", "rationale": "Mapping from the case reference."}
                        for name, head in heads.items()
                    }
                trace["overrides"] = period.get("overrides", {})
                suggestions = suggest_head_mappings(
                    context, entity_type=decision.entity_type, user_id="system", source_doc_id=source_id,
                )
                pending = [
                    suggestion.ledger_name for suggestion in suggestions
                    if suggestion.requires_review or suggestion.head == "Partners' drawings"
                ]
                trace["pending_review"] = pending
                layer = "compile"
                # A drawings suggestion has no partner sub-head. Leave it unmapped for CA allocation.
                statement = compile_balance_sheet(
                    adjusted, mappings=overrides,
                    suggestions=[s for s in suggestions if s.head != "Partners' drawings"], partners=partners,
                    mode="draft" if pending else "final",
                )
                if pending:
                    bucket = statement.pending_ca_review
                    if statement.is_final_ready or bucket is None or bucket.name != "Pending CA Review":
                        raise ValueError("F7 draft requires a non-final statement with a Pending CA Review bucket")
                    nodes, quarantined = [bucket], set()
                    while nodes:
                        node = nodes.pop()
                        if hasattr(node, "children"):
                            nodes.extend(node.children)
                        else:
                            quarantined.add(node.name)
                    if not set(pending).issubset(quarantined):
                        raise ValueError("F7 draft quarantine metadata missing pending ledgers")
                    layer = "export"
                    view = prepare_statement(statement, allow_draft=True)
                    paths = _save_draft(view, directory.name, period_end)
                    exported = {"fy_end": str(period_end), "is_final_ready": statement.is_final_ready,
                                "entity_type": statement.entity_type, "layout": view.layout,
                                "entity_detection": trace["entity_detection"],
                                "pending_ca_review": pending, "exports": paths}
                    trace["layout"] = view.layout
                    drafts.append(exported)
                    exports.append(exported)
                    continue

                assets = period.get("expected_assets")
                if assets is not None and statement.total_assets.cy != assets:
                    reason = f"Compiled assets {statement.total_assets.cy} differ from reference {assets}"
                    if not calls.mock:
                        failures.append(result("fail", reason, "probabilistic_miss"))
                        continue
                    raise ValueError(reason)

                layer = "export"
                view = prepare_statement(statement)
                outputs = {"csv": render_csv(view), "xlsx": render_xlsx(view), "pdf": render_pdf(view)}
                if not all(outputs.values()):
                    raise ValueError("Renderer returned an empty export")
                paths = _write_exports(outputs, directory.name, period_end)
                trace["layout"] = view.layout
                exports.append({"fy_end": str(period_end), "is_final_ready": True,
                                "entity_type": statement.entity_type, "layout": view.layout,
                                "entity_detection": trace["entity_detection"],
                                "pending_ca_review": [], "exports": paths})
            except BudgetStop as exc:
                failures.append(result("fail", str(exc), "budget_stop"))
            except FixtureError as exc:
                failures.append(result("fail", str(exc), "fixture_contract_error"))
            except Exception as exc:
                used_ai = calls.calls > stage_calls and not calls.mock
                rejected_output = (
                    layer in {"ingest", "validate", "ai_mapping"} and isinstance(exc, (ValueError, TypeError))
                )
                nature = ("probabilistic_miss" if isinstance(exc, AIGatewayError)
                          or (used_ai and rejected_output) else "deterministic_bug")
                failures.append(result("fail", f"{type(exc).__name__}: {exc}", nature))
    if failures:
        primary = next((failure for failure in failures if failure.nature == "deterministic_bug"), failures[0])
        return CaseResult(directory.name, "fail", primary.layer, primary.nature,
                          " | ".join(failure.reason for failure in failures), str(budget.spent - budget.estimated_spent - start))
    if drafts:
        return result("pass_draft_review", "Verified CSV, Excel and PDF with pending-review metadata")
    reason = {
        "validate": "Trial Balance validated",
        "export": "Compiled and rendered CSV, Excel and PDF",
        "reject_opening_difference": f"Hard-rejected: {manifest.get('expected_reason', '')}",
    }[outcome]
    return result("pass", reason)


def _case_order(directory: Path) -> tuple[bool, int, int, str]:
    try:
        inputs = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))["inputs"]
        page_count = sum(len(period.get("source_pages", [1])) for period in inputs)
        input_bytes = sum((directory / period.get("file", period.get("pdf", ""))).stat().st_size for period in inputs)
    except (OSError, KeyError, TypeError, ValueError):
        # run_case reports fixture errors through the normal attribution path.
        return True, 0, 0, directory.name
    return False, page_count, input_bytes, directory.name


def ledger_spend(path: Path, *, unpriced_override: str | None = None) -> Decimal:
    """Known billing plus authorized conservative bounds; strict by default."""
    if unpriced_override is not None and not unpriced_override.strip():
        raise ValueError('An override requires a written authorization reason')
    bounds = {}
    audit = path.with_suffix('.upper_bounds.jsonl')
    if unpriced_override and audit.exists():
        for line in audit.read_text().splitlines():
            row = json.loads(line)
            key = (int(row['usage_line']), row['usage_sha256'])
            bounds[key] = max(bounds.get(key, ZERO), _amount(row['budget_upper_bound_inr']))
    total = ZERO
    for index, line in enumerate(path.read_text().splitlines() if path.exists() else (), 1):
        row = json.loads(line)
        amount = _amount(row["inr_cost"])
        if row.get("model_name") != "mock-model":
            if row.get("status") == "failure" and not amount:
                if not unpriced_override:
                    raise BudgetStop("Unpriced live failure in session ledger; reconcile before continuing")
                # Historical unknown billing is explicitly waived, never rewritten.
                # New unknown calls have durable full-reservation bounds.
                amount = bounds.get((index, sha256(line.encode()).hexdigest()), ZERO)
            total += amount
    return total


def run_corpus(corpus, report, *, mode, max_inr_budget, case_ids=(), unpriced_override=None):
    if mode not in {'mock', 'live'}:
        raise ValueError('Expected mock or live mode')
    if unpriced_override is not None and (mode != 'live' or not unpriced_override.strip()):
        raise FixtureError('An unpriced-billing override requires live mode and a written authorization reason')
    if mode != 'live':
        return _run_corpus(corpus, report, mode=mode, max_inr_budget=max_inr_budget, case_ids=case_ids, unpriced_override=unpriced_override)
    ledger = Path(os.environ.get('AI_USAGE_LEDGER', str(report.with_name('backtest_usage.jsonl')))).resolve()
    os.environ['AI_USAGE_LEDGER'] = str(ledger)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    # Serialise runners sharing the session ledger and retain unknown reservations
    # across crashes. A new run never silently clears an outstanding request.
    with ledger.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise BudgetStop('Another live runner owns this F12 session ledger') from exc
        reservation = ledger.with_suffix('.reservation.json')
        if reservation.exists():
            raise BudgetStop('Outstanding F12 reservation; reconcile before continuing')
        return _run_corpus(corpus, report, mode=mode, max_inr_budget=max_inr_budget,
                           case_ids=case_ids, reservation=reservation, unpriced_override=unpriced_override)


def _run_corpus(
    corpus: Path, report: Path, *, mode: str, max_inr_budget: Decimal, case_ids: tuple[str, ...] = (), reservation: Path | None = None, unpriced_override: str | None = None,
) -> int:
    # The same F12 ledger is the session boundary. Never reset it to bypass caps.
    usage = Path(os.environ['AI_USAGE_LEDGER']) if mode == 'live' else None
    prior = ledger_spend(usage, unpriced_override=unpriced_override) if mode == "live" else ZERO
    history = usage.read_bytes() if unpriced_override and usage.exists() else b''
    budget = Budget(min(max_inr_budget, max(ZERO, HARD_INR_CAP - prior)), reservation_path=reservation,
                    unpriced_override=unpriced_override if mode == 'live' else None, usage_ledger=usage)
    directories = {path.parent for path in corpus.glob("*/manifest.json")}
    directories.update(corpus / path.stem for path in (corpus / "raw").glob("*.pdf"))
    if not directories:
        raise FixtureError(f"No backtest cases found in {corpus}")
    if case_ids:
        available = {directory.name: directory for directory in directories}
        unknown = set(case_ids) - available.keys()
        if unknown:
            raise FixtureError(f"Unknown backtest case ID(s): {', '.join(sorted(unknown))}")
        directories = {available[case_id] for case_id in case_ids}
    results = [run_case(directory, mode=mode, budget=budget, debug_root=report.parent / "debug")
               for directory in sorted(directories, key=_case_order)]
    payload = {
        "mode": mode,
        "max_inr_budget": str(budget.limit),
        "session_prior_inr": str(prior),
        "hard_inr_cap": str(HARD_INR_CAP),
        "total_cost_inr": str(budget.spent - budget.estimated_spent),
        "budget_accounted_inr": str(budget.spent),
        "unpriced_usage_upper_bound_inr": str(budget.estimated_spent),
        "unpriced_history_override": unpriced_override,
        "history_sha256_before_run": sha256(history).hexdigest() if unpriced_override else None,
        "history_lines_before_run": len(history.splitlines()) if unpriced_override else None,
        "unsettled_reservation_inr": str(budget.reserved),
        "budget_stop": budget.stopped,
        "cases": [asdict(result) for result in results],
    }
    report.parent.mkdir(parents=True, exist_ok=True)
    failures_path = report.with_name(report.stem + "_failures.jsonl")
    failures_path.write_text("".join(json.dumps(asdict(row)) + "\n" for row in results if row.status == "fail"))
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=report.parent, delete=False) as output:
        json.dump(payload, output, indent=2)
        output.write("\n")
    Path(output.name).replace(report)

    print(f"{'CASE':31} {'STATUS':6} {'LAYER':11} {'INR':>10}  ATTRIBUTION")
    for result in results:
        print(f"{result.case_id:31} {result.status:6} {result.layer:11} {result.cost_inr:>10}  {result.nature or '-'}")
    print(f"{sum(row.status in ('pass', 'pass_draft_review') for row in results)}/{len(results)} passed. Total known INR {budget.spent - budget.estimated_spent:f}.")
    if budget.estimated_spent:
        print(f"Unpriced usage upper bound INR {budget.estimated_spent:f}; budget accounted INR {budget.spent:f}.")
    if budget.stopped:
        print(budget.stopped)
    return int(any(row.nature == "deterministic_bug" for row in results))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "live"), required=True)
    parser.add_argument("--max-inr-budget", default="50")
    parser.add_argument("--allow-unpriced-billing", metavar="AUTHORIZATION_REASON",
                        help="Explicitly waive unknown historical billing; charge new unknown calls at their reserved upper bound.")
    parser.add_argument("--case", action="append", default=[], metavar="CASE_ID",
                        help="Run only this case ID. Repeat to select multiple cases.")
    args = parser.parse_args()
    try:
        limit = _amount(args.max_inr_budget)
    except (InvalidOperation, ValueError):
        parser.error("--max-inr-budget must be a finite, non-negative decimal")
    report = REPORT if args.mode == "live" else REPORT.with_name("backtest_mock.json")
    ledger_name = "backtest_usage.jsonl" if args.mode == "live" else "backtest_mock_usage.jsonl"
    os.environ.setdefault("AI_USAGE_LEDGER", str(report.with_name(ledger_name)))
    try:
        override = {'unpriced_override': args.allow_unpriced_billing} if args.allow_unpriced_billing is not None else {}
        return run_corpus(CORPUS, report, mode=args.mode, max_inr_budget=limit, case_ids=tuple(args.case), **override)
    except (FixtureError, BudgetStop) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
