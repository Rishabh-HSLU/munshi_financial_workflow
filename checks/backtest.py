"""F11 corpus runner. Run with python -m checks.backtest."""

import argparse
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from src.ai import AIGatewayError, suggest_head_mappings
from src.ai.gateway import use_call_policy
from src.engine.adjustments import apply_adjustments
from src.engine.balance_sheet import LedgerMapping, PartnerTerms, compile_balance_sheet
from src.engine.suspense_validator import OpeningDifferenceError, validate_trial_balance
from src.export.presentation import prepare_statement
from src.export.renderers import render_csv, render_pdf, render_xlsx
from src.ingest.pdf_trial_balance import read_pdf_trial_balance
from src.schema import BALANCE_SHEET_HEADS

ROOT = Path(__file__).resolve().parents[1]
CORPUS = ROOT / "tests/fixtures/backtest"
REPORT = ROOT / "reports/backtest_latest.json"
ZERO = Decimal(0)
# Bound multimodal input by the supported model's full context, independently
# of page count, image dimensions, or provider tokenization.
CONTEXT_LIMITS = {
    "command-a-vision-07-2025": 128 * 1024,
    # https://docs.cohere.com/v2/changelog/command-a-plus-05-2026
    "command-a-plus-05-2026": 128 * 1024,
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

    def reserve(self, worst_case: Decimal) -> None:
        if self.stopped:
            raise BudgetStop(self.stopped)
        if self.reserved:
            raise BudgetStop("Previous request has an unsettled F12 usage record")
        if self.spent + worst_case > self.limit:
            self.stopped = f"Budget stop: next request can cost INR {worst_case:f}, remaining INR {self.limit - self.spent:f}"
            raise BudgetStop(self.stopped)
        self.reserved = worst_case

    def settle(self, cost: Decimal | None) -> None:
        if cost is None:
            self.stopped = "Budget stop: provider returned no reliable usage; worst-case reservation retained"
            return
        self.spent += cost
        if cost > self.reserved:
            self.stopped = "Budget stop: provider billing exceeded the configured model bounds"
        self.reserved = ZERO


class CaseCalls:
    max_output_tokens = 8192

    def __init__(self, mode: str, budget: Budget):
        self.mock = mode == "mock"
        self.budget = budget
        self.period = {}
        self.mock_mapping = {}
        self.calls = 0

    def mock_response(self, feature: str) -> str:
        self.calls += 1
        if feature == "F3":
            if "mock_rows" not in self.period:
                raise FixtureError("No verified mock transcription for the scanned or unreadable Trial Balance")
            return json.dumps({"rows": self.period["mock_rows"], "grand_total": None})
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


def _load_case(directory: Path) -> dict:
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    source = directory.parent / "raw" / f"{directory.name}.pdf"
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
        pdf = (directory / period["pdf"]).resolve()
        if pdf != source.resolve() and not pdf.is_relative_to(directory.resolve()):
            raise FixtureError(f"Input PDF is outside the case: {pdf.name}")
        if pdf.suffix != ".pdf" or not pdf.is_file():
            raise FixtureError(f"Missing Trial Balance PDF: {pdf.name}")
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


def run_case(directory: Path, *, mode: str, budget: Budget) -> CaseResult:
    calls = CaseCalls(mode, budget)
    start = budget.spent
    layer = "ingest"
    stage_calls = 0
    period_end = None

    def result(status: str, reason: str, nature: str | None = None) -> CaseResult:
        if period_end and status == "fail":
            reason = f"FY ending {period_end}: {reason}"
        return CaseResult(directory.name, status, layer, nature, reason, str(budget.spent - start))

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
                layer, stage_calls = "ingest", calls.calls
                if outcome == "fixture_contract_error":
                    raise FixtureError(period.get("incomplete_reason") or "Fixture is marked incomplete")
                try:
                    trial = read_pdf_trial_balance(
                        period["pdf"], source_doc_id=source_id, user_id="system",
                        entity_name=directory.name, financial_year_start=period["fy_start"],
                        financial_year_end=period_end,
                    )
                except OpeningDifferenceError as exc:
                    if outcome == "reject_opening_difference" and manifest["expected_reason"].casefold() in str(exc).casefold():
                        layer = "validate"
                        continue
                    raise

                layer = "validate"
                validation = validate_trial_balance(trial)
                if outcome == "reject_opening_difference":
                    raise ValueError(f"Required hard rejection was absent: {manifest['expected_reason']}")
                total = period.get("expected_leaf_total")
                if total is not None and validation.current_year.total_dr != total:
                    raise ValueError(f"Leaf debit total {validation.current_year.total_dr} differs from reference {total}")
                if outcome == "validate":
                    continue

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
                suggestions = suggest_head_mappings(
                    context, entity_type=manifest["entity_type"], user_id="system", source_doc_id=source_id,
                )
                pending = [
                    suggestion.ledger_name for suggestion in suggestions
                    if suggestion.requires_review or suggestion.head == "Partners' drawings"
                ]
                if pending:
                    failures.append(result("fail", f"Mapping requires CA review: {', '.join(pending)}",
                                           "probabilistic_miss"))
                    continue

                layer = "compile"
                statement = compile_balance_sheet(
                    adjusted, entity_type=manifest["entity_type"], mappings=overrides,
                    suggestions=suggestions, partners=partners,
                )
                assets = period.get("expected_assets")
                if assets is not None and statement.total_assets.cy != assets:
                    reason = f"Compiled assets {statement.total_assets.cy} differ from reference {assets}"
                    if not calls.mock:
                        failures.append(result("fail", reason, "probabilistic_miss"))
                        continue
                    raise ValueError(reason)

                layer = "export"
                view = prepare_statement(statement)
                for render in (render_csv, render_xlsx, render_pdf):
                    if not render(view):
                        raise ValueError(f"{render.__name__} returned an empty export")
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
                          " | ".join(failure.reason for failure in failures), str(budget.spent - start))
    reason = {
        "validate": "Trial Balance validated",
        "export": "Compiled and rendered CSV, Excel and PDF",
        "reject_opening_difference": f"Hard-rejected: {manifest.get('expected_reason', '')}",
    }[outcome]
    return result("pass", reason)


def _case_order(directory: Path) -> tuple[bool, int, int, str]:
    try:
        inputs = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))["inputs"]
        page_count = sum(len(period["source_pages"]) for period in inputs)
        input_bytes = sum((directory / period["pdf"]).stat().st_size for period in inputs)
    except (OSError, KeyError, TypeError, ValueError):
        # run_case reports fixture errors through the normal attribution path.
        return True, 0, 0, directory.name
    return False, page_count, input_bytes, directory.name


def run_corpus(
    corpus: Path, report: Path, *, mode: str, max_inr_budget: Decimal, case_ids: tuple[str, ...] = (),
) -> int:
    budget = Budget(max_inr_budget)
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
    results = [run_case(directory, mode=mode, budget=budget) for directory in sorted(directories, key=_case_order)]
    payload = {
        "mode": mode,
        "max_inr_budget": str(budget.limit),
        "total_cost_inr": str(budget.spent),
        "unsettled_reservation_inr": str(budget.reserved),
        "budget_stop": budget.stopped,
        "cases": [asdict(result) for result in results],
    }
    report.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=report.parent, delete=False) as output:
        json.dump(payload, output, indent=2)
        output.write("\n")
    Path(output.name).replace(report)

    print(f"{'CASE':31} {'STATUS':6} {'LAYER':11} {'INR':>10}  ATTRIBUTION")
    for result in results:
        print(f"{result.case_id:31} {result.status:6} {result.layer:11} {result.cost_inr:>10}  {result.nature or '-'}")
    print(f"{sum(row.status == 'pass' for row in results)}/{len(results)} passed. Total INR {budget.spent:f}.")
    if budget.stopped:
        print(budget.stopped)
    return int(any(row.nature == "deterministic_bug" for row in results))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "live"), required=True)
    parser.add_argument("--max-inr-budget", default="50")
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
        return run_corpus(CORPUS, report, mode=args.mode, max_inr_budget=limit, case_ids=tuple(args.case))
    except FixtureError as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    raise SystemExit(main())
