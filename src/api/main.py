"""Run locally with uv run uvicorn src.api.main:app.

POST /ingest accepts multipart file, optional filename-derived source_doc_id and entity/date
metadata. POST /compile accepts canonical trial_balance, entity_type, mappings,
and optional partners, adjustments, and mode. POST /export/{format} accepts
the same compile body and layout, unit, and allow_draft query parameters.
"""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, localcontext
import json
import os
from pathlib import Path
import re
from subprocess import CalledProcessError, run
from tempfile import TemporaryDirectory
from typing import Annotated, Literal
from zipfile import BadZipFile
from zoneinfo import ZoneInfo

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, BeforeValidator, ConfigDict, TypeAdapter
from starlette.config import Config
from xlrd import XLRDError

from src.ai import AIGatewayError
from src.books import (
    Books, ScheduleInputs, build_schedules, close_books, dump_snapshot, to_trial_balance,
)
from src.books.cma import CMARequest, spread
from src.books.models import ZERO, Input, Text
from src.books.reconcile import (
    BankEntry, BankStatement, GSTAmounts, GSTOutward, LoanPayment, MSMEInvoice, ReconciliationException, TDSCredit,
    reconcile_bank, reconcile_gst, reconcile_tds, section_43bh, verify_emi,
)
from src.credit_spread_router import router as credit_router
from src.engine.adjustments import Adjustment, apply_adjustments
from src.engine.balance_sheet import (
    CompiledBalanceSheet, LedgerMapping, PartnerTerms, compile_balance_sheet,
)
from src.engine.trial_balance import TrialBalance
from src.export import ExportFormat, export_statement
from src.export.presentation import Layout, Unit
from src.ingest import Stage4RepairError, ingest_trial_balance
from src.ingest.pdf_trial_balance import read_pdf_trial_balance


_ENV_FILE = Path(__file__).resolve().parents[2] / ".env"
_ENV_PREFIXES = (
    "AI_",
    "DATALAB_",
    "GEMINI_",
    "STAGE_A_",
    "STAGE_B_",
    "TABLE_OCR_",
    "F6_",
    "RSI_",
)


@asynccontextmanager
async def _lifespan(app: FastAPI):
    # Offline gates pin mock before startup. Never import local credentials there.
    if os.getenv("AI_PROVIDER", "").strip().lower() != "mock" and _ENV_FILE.is_file():
        for key, value in Config(_ENV_FILE).file_values.items():
            if key == "USD_TO_INR_RATE" or key.startswith(_ENV_PREFIXES):
                os.environ.setdefault(key, value)
    os.environ.setdefault("AI_USAGE_LEDGER", str(_ENV_FILE.parent / "reports" / "ai_usage.jsonl"))
    yield


def _has_env(*names: str) -> bool:
    return any(os.getenv(name, "").strip() for name in names)


def _decisions_configured() -> bool:
    if _has_env("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        return True
    f3_url = os.getenv("AI_BASE_URL_F3", "").strip().lower()
    return bool(os.getenv("AI_API_KEY_F3", "").strip() and "generativelanguage.googleapis.com" in f3_url)


def _datalab_configured() -> bool:
    return _has_env("DATALAB_API_KEY") or os.getenv("STAGE_B_EXTRACTOR", "").strip().lower().startswith("datalab")


def _mapping_ai_configured() -> bool:
    chat_ready = _has_env("AI_BASE_URL_F6", "AI_BASE_URL") and _has_env("AI_API_KEY_F6", "AI_API_KEY")
    return chat_ready or _decisions_configured()


def _scrub_stale_ai_setup_text(text: str) -> str:
    """Replace a stale missing-AI_BASE_URL notice when Decisions or Datalab is configured."""
    if "AI_BASE_URL" not in text or not (_decisions_configured() or _datalab_configured()):
        return text
    return "AI extraction is unavailable right now. Try again or upload an Excel Trial Balance."


def _scrub_stale_ai_setup_payload(value):
    if isinstance(value, str):
        return _scrub_stale_ai_setup_text(value)
    if isinstance(value, dict):
        return {key: _scrub_stale_ai_setup_payload(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_stale_ai_setup_payload(item) for item in value]
    return value


app = FastAPI(lifespan=_lifespan)
# Keep both existing credit routes directly inspectable in app.routes.
app.router.routes.extend(credit_router.routes)
trial_balance_json = TypeAdapter(TrialBalance)
statement_json = TypeAdapter(CompiledBalanceSheet)


def _usage_cost_inr() -> str:
    """Running F12 INR cost from the append-only usage ledger, as an exact Decimal string."""
    ledger = Path(os.getenv("AI_USAGE_LEDGER", "ai_usage.jsonl"))
    total = Decimal("0")
    if ledger.is_file():
        for line in ledger.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                total += Decimal(str(json.loads(line).get("inr_cost", "0")))
            except (InvalidOperation, TypeError, ValueError):
                continue
    return str(total)


@app.exception_handler(RequestValidationError)
async def invalid_request(_request, exc: RequestValidationError):
    # Do not echo unvalidated monetary inputs back as JSON numbers.
    return JSONResponse(status_code=422, content={"detail": [
        {key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()
    ]})


def _require_decimal_strings(value):
    # The compile body has no JSON number fields. Booleans are flags.
    if isinstance(value, dict):
        for item in value.values():
            _require_decimal_strings(item)
    elif isinstance(value, list):
        for item in value:
            _require_decimal_strings(item)
    elif not isinstance(value, (str, bool, type(None))):
        raise ValueError("Money and ratios must be exact Decimal strings")
    return value


class MappingSuggestion(BaseModel):
    ledger_name: str
    head: str | None
    confidence: Decimal
    sub_head: str = "General"


class CompileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_balance: TrialBalance
    entity_type: Literal["company_schedule_iii", "llp", "partnership", "proprietorship", "npo"] | None = None
    mappings: dict[str, LedgerMapping]
    partners: dict[str, PartnerTerms] | None = None
    suggestions: tuple[MappingSuggestion, ...] = ()
    adjustments: tuple[Adjustment, ...] = ()
    mode: Literal["final", "draft"] = "final"
    # Existing stateless callers supply explicit mappings; the CA review UI opts into
    # approval tracking for every imported and adjustment ledger.
    require_ca_approval: bool = False


CompileBody = Annotated[CompileRequest, BeforeValidator(_require_decimal_strings)]


def _compile(body: CompileRequest) -> CompiledBalanceSheet:
    try:
        source = apply_adjustments(body.trial_balance, body.adjustments) if body.adjustments else body.trial_balance
        unapproved = sorted({line.account_name for line in (source.trial_balance if body.adjustments else source).lines
                             if body.require_ca_approval and (not body.mappings.get(line.account_name)
                             or not body.mappings[line.account_name].ca_approved)})
        if body.mode == "final" and unapproved:
            raise ValueError("CA approval required: " + ", ".join(unapproved))
        statement = compile_balance_sheet(source, entity_type=body.entity_type, mappings=body.mappings,
                                          suggestions=body.suggestions, partners=body.partners, mode=body.mode)
        reasons = (*statement.final_ready_reasons,
                   *(f"{name}: CA approval required" for name in unapproved),
                   *(f"{w.ledger_name}: {w.code}" for w in statement.warnings if body.require_ca_approval))
        if body.mode == "final" and reasons:
            raise ValueError("Balance Sheet blocked: " + "; ".join(reasons))
        return replace(statement, final_ready_reasons=tuple(dict.fromkeys(reasons)),
                       is_final_ready=statement.is_final_ready and not reasons)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/ingest", response_model=TrialBalance)
def ingest(
    file: Annotated[UploadFile, File()],
    source_doc_id: Annotated[str | None, Form()] = None,
    entity_name: Annotated[str | None, Form()] = None,
    financial_year_start: Annotated[date | None, Form()] = None,
    financial_year_end: Annotated[date | None, Form()] = None,
    user_id: Annotated[str | None, Form()] = None,
):
    extension = Path(file.filename or "").suffix.lower()
    if extension not in {".xlsx", ".xls", ".pdf"}:
        raise HTTPException(415, "Upload an .xlsx, .xls, or .pdf Trial Balance")
    kwargs = dict(source_doc_id=source_doc_id or Path(file.filename or "trial-balance").name, entity_name=entity_name,
                  financial_year_start=financial_year_start, financial_year_end=financial_year_end)
    fy_assumed = False
    metadata: dict[str, object] = {}
    try:
        with TemporaryDirectory() as directory:
            path = Path(directory) / (Path(file.filename or f"trial_balance{extension}").stem + extension)
            with path.open("wb") as output:
                while chunk := file.file.read(65536):
                    output.write(chunk)
            today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
            year = today.year if today.month >= 4 else today.year - 1
            schema_cache: dict[str, object] = {}
            crop_cache: dict[str, object] = {}
            if extension == ".pdf":
                text = run(["pdftotext", "-layout", str(path), "-"], capture_output=True, check=True).stdout.decode("utf-8")
                dates = []
                for token in re.findall(r"\b\d{1,2}[-/.]\d{1,2}[-/.]\d{4}\b", text):
                    try:
                        dates.append(datetime.strptime(re.sub(r"[/.]", "-", token), "%d-%m-%Y").date())
                    except ValueError:
                        continue
                # Use only an unambiguous April–March banner pair.
                pairs = {(d, date(d.year + 1, 3, 31)) for d in dates
                         if (d.month, d.day) == (4, 1) and date(d.year + 1, 3, 31) in dates}
                pair = next(iter(pairs)) if len(pairs) == 1 else None
                kwargs["financial_year_start"] = financial_year_start or (pair[0] if pair else None)
                kwargs["financial_year_end"] = financial_year_end or (pair[1] if pair else None)
                try:
                    result = read_pdf_trial_balance(
                        path,
                        user_id=user_id,
                        schema_cache=schema_cache,
                        crop_cache=crop_cache,
                        inference_metadata=metadata,
                        **kwargs,
                    )
                except ValueError as exc:
                    if "required when not inferable" not in str(exc):
                        raise
                    fy_assumed = True
                    kwargs["financial_year_start"] = financial_year_start or date(year, 4, 1)
                    kwargs["financial_year_end"] = financial_year_end or date(year + 1, 3, 31)
                    result = read_pdf_trial_balance(
                        path,
                        user_id=user_id,
                        schema_cache=schema_cache,
                        crop_cache=crop_cache,
                        **kwargs,
                    )
                fy_assumed = fy_assumed or bool(metadata.get("fy_assumed", False))
            else:
                try:
                    result = ingest_trial_balance(
                        path,
                        user_id=user_id,
                        schema_cache=schema_cache,
                        crop_cache=crop_cache,
                        inference_metadata=metadata,
                        **kwargs,
                    )
                except ValueError as exc:
                    if "required when not inferable" not in str(exc):
                        raise
                    fy_assumed = True
                    kwargs["financial_year_start"] = financial_year_start or date(year, 4, 1)
                    kwargs["financial_year_end"] = financial_year_end or date(year + 1, 3, 31)
                    result = ingest_trial_balance(
                        path,
                        user_id=user_id,
                        schema_cache=schema_cache,
                        crop_cache=crop_cache,
                        **kwargs,
                    )
                fy_assumed = fy_assumed or bool(metadata.get("fy_assumed", False))
    except Stage4RepairError as exc:
        payload: dict[str, object] = _scrub_stale_ai_setup_payload({
            "detail": str(exc), **exc.failure_record.to_dict(),
        })
        if "review_draft" in metadata:
            payload["review_draft"] = _scrub_stale_ai_setup_payload(metadata["review_draft"])
        return JSONResponse(status_code=422, content=payload)
    except (ValueError, AIGatewayError, BadZipFile, CalledProcessError, XLRDError) as exc:
        detail = _scrub_stale_ai_setup_text(str(exc))
        if "review_draft" in metadata:
            return JSONResponse(status_code=422, content={
                "detail": detail,
                "review_draft": _scrub_stale_ai_setup_payload(metadata["review_draft"]),
            })
        raise HTTPException(422, detail) from exc
    return Response(trial_balance_json.dump_json(result), media_type="application/json",
                    headers={"X-FY-Assumed": str(fy_assumed).lower(), "X-AI-Cost-INR": _usage_cost_inr()})


@app.post("/compile", response_model=CompiledBalanceSheet)
def compile_statements(body: CompileBody):
    return Response(statement_json.dump_json(_compile(body)), media_type="application/json",
                    headers={"X-AI-Cost-INR": _usage_cost_inr()})


@app.post("/export/{file_format}")
def export(
    file_format: ExportFormat, body: CompileBody, layout: Layout | None = None,
    unit: Unit | None = None, allow_draft: Literal["true", "false"] = "false",
):
    statement = _compile(body)
    try:
        result = export_statement(statement, file_format, layout=layout, unit=unit, allow_draft=allow_draft == "true")
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return Response(result.content, media_type=result.media_type, headers={
        "Content-Disposition": f'attachment; filename="financial-statements.{file_format}"',
        "X-Rounding-Warning-Count": str(len(result.rounding_warnings)),
        "X-AI-Cost-INR": _usage_cost_inr(),
    })


class DetectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trial_balance: TrialBalance
    entity_type: Literal["company_schedule_iii", "llp", "partnership", "proprietorship", "npo"] | None = None


class SuggestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ledger_context: dict[str, str]
    entity_type: Literal["company_schedule_iii", "llp", "partnership", "proprietorship", "npo"]
    user_id: str
    source_doc_id: str


@app.post("/detect-entity")
def detect(body: Annotated[DetectRequest, BeforeValidator(_require_decimal_strings)]):
    from src.engine.entity import detect_entity
    from src.schema import BALANCE_SHEET_HEADS, PROFIT_SUB_HEADS, approved_mapping_heads
    schemas = {entity: {"heads": approved_mapping_heads(entity), "sub_heads": PROFIT_SUB_HEADS}
               for entity in BALANCE_SHEET_HEADS}
    for entity in ("partnership", "llp"):
        schemas[entity]["partner_names"] = ("Partner 1", "Partner 2")
    try:
        result = detect_entity(body.trial_balance.header, body.trial_balance.lines, body.entity_type)
    except ValueError:
        # Only resolve otherwise ambiguous forms with corroborating trust ledgers.
        labels = "\n".join(line.account_name for line in body.trial_balance.lines)
        if (re.search(r"\bobjects of the trust\b", labels, re.I)
                and re.search(r"\b(?:corpus|earmarked|restricted|general) funds?\b", labels, re.I)):
            return {"ambiguous": False, "entity_type": "npo", "confidence": "0.95",
                    "reason": "Trust expenditure and fund ledgers", "schemas": schemas}
        if body.entity_type is None:
            from ..ai.entity_decision import detect_entity_with_decisions
            decision = detect_entity_with_decisions(body.trial_balance.header, body.trial_balance.lines)
            if decision is not None:
                return {"ambiguous": False, "entity_type": decision.entity_type,
                        "confidence": str(decision.confidence), "reason": decision.reason,
                        "schemas": schemas}
        return {"ambiguous": True, "schemas": schemas}
    return {"ambiguous": False, "entity_type": result.entity_type,
            "confidence": str(result.confidence), "reason": result.reason, "schemas": schemas}


@app.post("/suggest-mappings")
def suggest(body: SuggestRequest):
    from ..ai.balance_sheet import suggest_head_mappings
    from ..ai.gateway import AIGatewayError
    try:
        rows = suggest_head_mappings(**body.model_dump())
    except (ValueError, AIGatewayError) as exc:
        missing_setup = not _mapping_ai_configured()
        if os.getenv("AI_PROVIDER", "live").strip().lower() != "mock" and (
            missing_setup or "USD_TO_INR_RATE" in str(exc)
        ):
            detail = ("AI mapping needs setup. Ask your administrator to configure the AI service, "
                      "access key and exchange rate, or choose statement heads manually.")
        else:
            detail = "AI mapping is unavailable right now. Try again or choose statement heads manually."
        raise HTTPException(422, detail) from None
    return JSONResponse({"suggestions": [
        {"ledger_name": row.ledger_name, "head": row.head, "sub_head": row.sub_head,
         "confidence": str(row.confidence), "rationale": row.rationale,
         "requires_review": row.requires_review}
        for row in rows
    ]}, headers={"X-AI-Cost-INR": _usage_cost_inr()})


class BooksTriageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exceptions: list[ReconciliationException]
    user_id: str = "local-ca"


class BooksTriageApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    exceptions: list[ReconciliationException]
    decisions: dict[str, dict[str, str | None]]
    posting_date: date


@app.post("/api/books/triage")
def books_triage(
    body: Annotated[BooksTriageRequest, BeforeValidator(_require_decimal_strings)],
):
    from ..ai.triage import triage_exceptions

    try:
        payload = triage_exceptions(body.exceptions, user_id=body.user_id)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    return JSONResponse(
        status_code=422,
        content=payload,
        headers={"X-AI-Cost-INR": _usage_cost_inr()},
    )


@app.post("/api/books/triage/apply")
def books_triage_apply(
    body: Annotated[BooksTriageApplyRequest, BeforeValidator(_require_decimal_strings)],
):
    from ..ai.triage import apply_ca_decisions

    try:
        result = apply_ca_decisions(
            body.exceptions,
            body.decisions,
            posting_date=body.posting_date,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc

    return JSONResponse(_posted_vouchers(result), headers={"X-AI-Cost-INR": _usage_cost_inr()})


def _posted_vouchers(result):
    vouchers = []
    grand_dr = ZERO
    grand_cr = ZERO
    for voucher in result["vouchers"]:
        v_dr = sum((line.dr for line in voucher.lines), ZERO)
        v_cr = sum((line.cr for line in voucher.lines), ZERO)
        grand_dr += v_dr
        grand_cr += v_cr
        vouchers.append({
            "date": voucher.date.isoformat(),
            "purpose": voucher.purpose,
            "lines": [
                {
                    "account": line.account,
                    "dr": format(line.dr, ".2f"),
                    "cr": format(line.cr, ".2f"),
                }
                for line in voucher.lines
            ],
            "total_dr": format(v_dr, ".2f"),
            "total_cr": format(v_cr, ".2f"),
            "drift": format(v_dr - v_cr, ".2f"),
        })

    return {
        "vouchers": vouchers,
        "parked": result["parked"],
        "client_queries": result["client_queries"],
        "total_dr": format(grand_dr, ".2f"),
        "total_cr": format(grand_cr, ".2f"),
        "drift": format(grand_dr - grand_cr, ".2f"),
    }


class GSTReports(Input):
    books_outward: GSTOutward
    gstr1: GSTOutward
    gstr3b_outward: GSTOutward
    books_itc: GSTAmounts
    gstr2b: GSTAmounts
    gstr3b_itc: GSTAmounts


class BooksCloseRequest(Input):
    entity_name: Text
    books: Books
    bank: BankStatement | None = None
    bank_entries: tuple[BankEntry, ...] = ()
    tds_books: tuple[TDSCredit, ...] = ()
    form26as: tuple[TDSCredit, ...] = ()
    ais: tuple[TDSCredit, ...] | None = None
    gst: GSTReports | None = None
    loans: tuple[LoanPayment, ...] = ()
    msme_invoices: tuple[MSMEInvoice, ...] = ()
    schedule_inputs: ScheduleInputs = ScheduleInputs()
    mappings: dict[str, LedgerMapping] = {}
    partners: Annotated[dict[str, PartnerTerms] | None, BeforeValidator(_require_decimal_strings)] = None
    cma: CMARequest
    decisions: dict[str, dict[str, str | None]] = {}
    posting_date: date | None = None

    def reconcile(self):
        issues = []
        if self.bank:
            issues.extend(reconcile_bank(self.bank, self.bank_entries))
        elif self.bank_entries:
            raise ValueError("Supply the bank statement for the book entries")
        issues.extend(reconcile_tds(self.tds_books, self.form26as, self.ais))
        for payment in self.loans:
            issues.extend(verify_emi(payment))
        if self.gst:
            issues.extend(reconcile_gst(**dict(self.gst)))
        if self.msme_invoices:
            issues.extend(section_43bh(self.msme_invoices, self.books.period_end))
        return issues


BOOK_ENTITIES = {
    "company_schedule_iii": ("company_sch3_div1", "Share capital", "Private Limited"),
    "llp": ("llp", "Contribution", "LLP"),
    "partnership": ("partnership", "Partners' capital accounts", "& Partners"),
    "proprietorship": ("proprietorship", "Proprietor's capital", "Services"),
    "npo": ("npo_trust", "Capital fund", "Trust"),
}


@app.get("/api/books/sample/{entity_type}")
def books_sample(entity_type: str):
    entity_type = {"company_sch3_div1": "company_schedule_iii", "npo_trust": "npo"}.get(entity_type, entity_type)
    if entity_type not in BOOK_ENTITIES:
        raise HTTPException(404, "Unknown entity type")
    entity, capital, suffix = BOOK_ENTITIES[entity_type]
    partners = None
    if entity in ("llp", "partnership"):
        partners = {f"Partner {i}": {"ratio_percent": "50"} for i in (1, 2)}
    heads = {
        capital: capital, "Bank Account": "Cash and cash equivalents",
        "Cash in Hand": "Cash and cash equivalents", "Service revenue": "Revenue",
        "Salaries": "Expenses", "Rent": "Expenses", "Term loan": "Long-term borrowings",
        "Cash credit": "Short-term borrowings",
    }
    entries = [
        dict(narration="NEFT annual service receipts", inflow="1200000"),
        dict(narration="Payroll transfer", outflow="900000"),
        dict(narration="Office rent", outflow="60000"),
    ]
    vouchers = []
    for entry, name in zip(entries, ("Service revenue", "Salaries", "Rent"), strict=True):
        amount = entry.get("inflow") or entry["outflow"]
        debit, credit = ("Bank Account", name) if "inflow" in entry else (name, "Bank Account")
        vouchers.append(dict(date="2026-03-30", purpose=entry["narration"],
                             lines=[dict(account=debit, dr=amount), dict(account=credit, cr=amount)]))
    rows = [dict(**entry, sequence=i, balance=balance)
            for i, (entry, balance) in enumerate(zip(entries, ("2700000", "1800000", "1740000"), strict=True), 1)]
    rows.append(dict(sequence=4, narration="ATM WDL/3103", outflow="5000", balance="1735000"))
    credit = dict(tan="PNEA12345B", section="194J", income="100000")
    years = [
        dict(year=2026+i, kind=kind, limits=dict(working_capital="200000", term="300000"),
             turnover="1200000", cost_of_sales="0", operating_expenses="960000",
             depreciation="0", interest="0", tax="0", principal_due="50000",
             cash=str(Decimal("1740000") + i * Decimal("190000")), inventory="0", receivables="0", other_current_assets="0",
             net_fixed_assets="0", payables="0", other_current_liabilities="0",
             bank_borrowings="200000", term_debt=str(Decimal("300000") - i * Decimal("50000")), capital="1000000",
             reserves=str(Decimal("240000") * (i + 1)))
        for i, kind in enumerate(("Actual", "Estimated", "Projected"))
    ]
    return dict(
        entity_name=f"Sahyadri Learning {suffix}",
        books=dict(entity=entity, period_end="2026-03-31", vouchers=vouchers, opening_balances=[
            dict(account="Bank Account", dr="1500000"), dict(account=capital, cr="1000000"),
            dict(account="Term loan", cr="300000"), dict(account="Cash credit", cr="200000"),
        ]),
        mappings={name: dict(head=head, ca_approved=True) for name, head in heads.items()},
        partners=partners, bank_entries=entries, bank=dict(opening="1500000", closing="1735000", rows=rows),
        tds_books=[dict(**credit, tds="10000")], form26as=[dict(**credit, tds="9500")],
        cma=dict(msme=entity != "npo_trust", years=years),
    )


def _offline_review(issues):
    """Reuse Piece 5 evidence keys and copy without contacting a provider."""
    from ..ai import triage

    tabs = {key: dict(items=[], unresolved_inr=ZERO) for key in triage.TABS}
    for key, pattern, issue in triage._rows(issues):
        tab = tabs[triage.TAB[issue.source]]
        head = triage.MANUAL
        if issue.code == "UNMATCHED_STATEMENT" and issue.amount_diff < ZERO and issue.narration.upper().startswith("ATM WDL"):
            head = "Cash in Hand"
        reason, question = triage.COPY[head]
        tab["items"].append(dict(
            **issue.model_dump(mode="json"), id=key, pattern_group_key=pattern, suggested_head=head,
            confidence="low", rationale=reason, client_query_text=question, auto_post_allowed=False,
        ))
        tab["unresolved_inr"] += abs(issue.amount_diff)
    total = sum((tab["unresolved_inr"] for tab in tabs.values()), ZERO)
    for tab in tabs.values():
        tab["unresolved_inr"] = format(tab["unresolved_inr"], ".2f")
    return JSONResponse(status_code=422, content=dict(
        status_code=422, exceptions=[i.model_dump(mode="json") for i in issues],
        review_draft=dict(status="needs_ca_review", tabs=tabs, auto_post_allowed=False,
                          unresolved_inr=format(total, ".2f")),
    ), headers={"X-AI-Cost-INR": "0"})


@app.post("/api/books/close-and-compile")
def close_and_compile(body: BooksCloseRequest):
    from ..ai.triage import apply_ca_decisions

    try:
        with localcontext() as ctx:
            ctx.prec = 80
            issues = body.reconcile()
            result = apply_ca_decisions(issues, body.decisions, posting_date=body.posting_date or body.books.period_end)
            # Piece 5 parks both omitted rows and explicit client queries. Only queries may carry forward.
            if any(key not in body.decisions for key in result["parked"]):
                return _offline_review(issues)
            books = body.books.model_copy(update={"vouchers": (*body.books.vouchers, *result["vouchers"])})
            closed = close_books(books)
            schedules = build_schedules(closed, body.schedule_inputs)
            entity = next(k for k, v in BOOK_ENTITIES.items() if v[0] == books.entity)
            tb = to_trial_balance(closed, body.entity_name, "books-" + books.period_end.isoformat())
            mappings = {p.account: body.mappings[p.account] for p in closed.balances if p.account in body.mappings}
            request = CompileRequest(trial_balance=tb, entity_type=entity, mappings=mappings,
                                     partners=body.partners, mode="draft", require_ca_approval=True)
            statement = _compile(request)
            nominal = tuple(k for k, v in mappings.items() if v.head in ("Revenue", "Expenses"))
            snapshot = json.loads(dump_snapshot(closed, extra_nominals=nominal))
            return JSONResponse(dict(
                **request.model_dump(mode="json"), statement=statement_json.dump_python(statement, mode="json"),
                schemas=detect(DetectRequest(trial_balance=tb, entity_type=entity))["schemas"],
                schedules=TypeAdapter(dict).dump_python(schedules, mode="json"), snapshot=snapshot,
                cma=body.cma.model_dump(mode="json"), spread=spread(body.cma).model_dump(mode="json"),
                triage=_posted_vouchers(result),
            ), headers={"X-AI-Cost-INR": "0"})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc


# Explicit asset routes keep the offline boundary inspectable.
from fastapi.responses import FileResponse

STATIC = Path(__file__).with_name("static")


@app.get("/")
def review_ui():
    return FileResponse(STATIC / "index.html")


@app.get("/static/style.css")
def review_style():
    return FileResponse(STATIC / "style.css")


@app.get("/static/app.js")
def review_script():
    return FileResponse(STATIC / "app.js")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


from fastapi.staticfiles import StaticFiles

FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if (FRONTEND_DIST / "index.html").is_file():
    app.mount("/app", StaticFiles(directory=FRONTEND_DIST, html=True), name="frontend")
