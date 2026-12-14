"""F7 canonical statements and reconciliation."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, Inexact, localcontext
from typing import Literal, Protocol

from src.schema import (MAPPING_REVIEW_THRESHOLD, PROFIT_HEADS, accumulated_depreciation, approved_heads,
                        approved_mapping_heads, permits_reverse_balance, trading_return_head)

from .entity import EntityDetection, detect_entity
from .cash_flow import CashFlow, build_cash_flow
from .adjustments import AdjustedTrialBalance
from .suspense_validator import SuspensePlug, ValidationReport, validate_trial_balance
from .trial_balance import LedgerAccountLine, TrialBalance, TrialBalanceHeader, _money

ZERO = Decimal("0")
HUNDRED = Decimal("100")
RULESET_VERSION = "F7.1"
EQUITY_HEADS = {
    "company_schedule_iii": (
        "Share capital", "Reserves and surplus", "Money received against share warrants",
        "Share application money pending allotment",
    ),
    "npo": ("Capital fund", "Earmarked funds"),
    "llp": ("Contribution", "Current Account", "Reserves and surplus"),
    "partnership": ("Partners' capital accounts", "Partners' current accounts"),
    "proprietorship": ("Proprietor's capital",),
}
DRAWINGS_TARGETS = {
    "Partners' drawings": "Partners' current accounts",
    "Proprietor's drawings": "Proprietor's capital",
}
ASSET_START = "Property, plant and equipment"


class MappingSuggestion(Protocol):
    """Read-only F6 input contract."""

    @property
    def ledger_name(self) -> str: ...
    @property
    def head(self) -> str | None: ...
    @property
    def confidence(self) -> Decimal: ...
    @property
    def sub_head(self) -> str: ...


@dataclass(frozen=True, slots=True)
class LedgerMapping:
    head: str
    sub_head: str = "General"
    is_contra: bool = False
    ca_approved: bool = False


@dataclass(frozen=True, slots=True)
class PeriodAmounts:
    cy: Decimal
    py: Decimal | None = None

    def __post_init__(self) -> None:
        _money(self.cy, "CY amount")
        if self.py is not None:
            _money(self.py, "PY amount")


@dataclass(frozen=True, slots=True)
class PartnerTerms:
    ratio_percent: Decimal
    interest_on_capital: PeriodAmounts = PeriodAmounts(ZERO)
    remuneration: PeriodAmounts = PeriodAmounts(ZERO)
    commission: PeriodAmounts = PeriodAmounts(ZERO)
    interest_on_drawings: PeriodAmounts = PeriodAmounts(ZERO)


@dataclass(frozen=True, slots=True)
class LedgerDetail:
    name: str
    amounts: PeriodAmounts
    source: LedgerAccountLine | SuspensePlug | None = None
    is_contra: bool = False
    quarantine_reason: str | None = None


@dataclass(frozen=True, slots=True)
class StatementNode:
    name: str
    amounts: PeriodAmounts
    children: tuple["StatementNode | LedgerDetail", ...]
    is_zero: bool


@dataclass(frozen=True, slots=True)
class AuditWarning:
    code: str
    ledger_name: str
    head: str
    period: Literal["CY", "PY"]
    amount: Decimal
    source_doc_id: str


@dataclass(frozen=True, slots=True)
class CompiledBalanceSheet:
    entity_name: str
    entity_type: str
    financial_year: tuple[date, date]
    ruleset_version: str
    is_final_ready: bool
    sections: tuple[StatementNode, ...]
    profit_and_loss: StatementNode
    net_profit: PeriodAmounts
    appropriation: StatementNode | None
    pending_ca_review: StatementNode | None
    warnings: tuple[AuditWarning, ...]
    final_ready_reasons: tuple[str, ...]
    total_assets: PeriodAmounts
    total_equity_and_liabilities: PeriodAmounts
    balance_difference: PeriodAmounts
    entity_detection: EntityDetection | None = None
    partner_ratios: tuple[tuple[str, Decimal], ...] = ()
    cash_flow: CashFlow | None = None


def _binary(left: PeriodAmounts, right: PeriodAmounts, *, subtract: bool = False) -> PeriodAmounts:
    sign = -1 if subtract else 1
    return PeriodAmounts(
        left.cy + sign * right.cy,
        None if left.py is None else left.py + sign * right.py,
    )


def _node(
    name: str, children: Iterable[StatementNode | LedgerDetail], zero: PeriodAmounts,
) -> StatementNode:
    children = tuple(children)
    total = zero
    for child in children:
        total = _binary(total, child.amounts)
    return StatementNode(name, total, children, total.cy == 0 and total.py in (None, ZERO))


def _validate_partners(
    entity_type: str, partners: Mapping[str, PartnerTerms] | None, zero: PeriodAmounts,
) -> None:
    if entity_type not in ("partnership", "llp"):
        if partners is not None:
            raise ValueError("Partner terms require a partnership")
        return
    if not partners:
        raise ValueError("Partnership requires partner ratios totaling exactly 100%")
    ratios = []
    for name, terms in partners.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Partner name must be non-empty")
        ratio = _money(terms.ratio_percent, "Partner ratio")
        if not ZERO <= ratio <= HUNDRED:
            raise ValueError(f"Invalid ratio for partner {name!r}")
        ratios.append(ratio)
        for amounts in (terms.interest_on_capital, terms.remuneration, terms.commission, terms.interest_on_drawings):
            if amounts.cy < 0 or (amounts.py is not None and (zero.py is None or amounts.py < 0)):
                raise ValueError(f"Invalid appropriation amounts for partner {name!r}")
    if sum(ratios, ZERO) != HUNDRED:
        raise ValueError("Partner ratios must total exactly 100%")


def _allocate_profit(
    profit: PeriodAmounts, partners: Mapping[str, PartnerTerms], zero: PeriodAmounts,
    current_accounts: dict[str, list[LedgerDetail]],
) -> StatementNode:
    fixed = {}
    residual = profit
    for name, terms in partners.items():
        fixed[name] = []
        for label, supplied in (
            ("Interest on capital", terms.interest_on_capital), ("Remuneration", terms.remuneration),
            ("Commission", terms.commission), ("Less: Interest on drawings", terms.interest_on_drawings),
        ):
            amounts = PeriodAmounts(supplied.cy, None if zero.py is None else supplied.py or ZERO)
            if label == "Less: Interest on drawings":
                amounts = _binary(zero, amounts, subtract=True)
            fixed[name].append(LedgerDetail(label, amounts))
            residual = _binary(residual, amounts, subtract=True)
    allocations = []
    for name, terms in partners.items():
        ratio = terms.ratio_percent / HUNDRED
        share = PeriodAmounts(residual.cy * ratio, None if residual.py is None else residual.py * ratio)
        details = (*fixed[name], LedgerDetail("Residual profit or loss share", share))
        current_accounts.setdefault(name, []).extend(details)
        sub_head = _node("Appropriations", details, zero)
        allocations.append(_node(name, (sub_head,), zero))
    return _node("P&L Appropriation", allocations, zero)


def compile_balance_sheet(
    trial_balance: TrialBalance | AdjustedTrialBalance | ValidationReport, *,
    entity_type: str | None = None,
    mappings: Mapping[str, LedgerMapping],
    suggestions: Iterable[MappingSuggestion] = (),
    partners: Mapping[str, PartnerTerms] | None = None,
    mode: Literal["final", "draft"] = "final",
    header: TrialBalanceHeader | None = None,
) -> CompiledBalanceSheet:
    """Compile a TB or an F4 report (which requires its source header).

    Sub-heads name the partner for drawings and can identify partner accounts.
    Draft reconciliation uses debit-positive quarantined balances, including F4 plugs.
    """
    if mode not in ("final", "draft"):
        raise ValueError(f"Unsupported compilation mode {mode!r}")
    if isinstance(trial_balance, AdjustedTrialBalance):
        header, source = trial_balance.trial_balance.header, trial_balance.validation
    elif isinstance(trial_balance, TrialBalance):
        header, source = trial_balance.header, trial_balance
    else:
        source = trial_balance
    if header is None:
        raise ValueError("An F4 validation report requires its Trial Balance header")

    lines = source.lines if isinstance(source, TrialBalance) else source.normalized_lines
    detection = detect_entity(header, lines, entity_type)
    entity_type = detection.entity_type
    heads = approved_heads(entity_type)
    values = [HUNDRED]
    for line in lines:
        values.extend((line.current_year_debit, line.current_year_credit,
                       line.previous_year_debit or ZERO, line.previous_year_credit or ZERO))
    for terms in (partners or {}).values():
        values.extend((_money(terms.ratio_percent, "Partner ratio"),
                       terms.interest_on_capital.cy, terms.interest_on_capital.py or ZERO,
                       terms.remuneration.cy, terms.remuneration.py or ZERO,
                       terms.commission.cy, terms.commission.py or ZERO,
                       terms.interest_on_drawings.cy, terms.interest_on_drawings.py or ZERO))
    if isinstance(trial_balance, AdjustedTrialBalance):
        values.extend(amount for entry in trial_balance.adjustments for line in entry.lines
                      for amount in (line.debit, line.credit))
    if isinstance(source, ValidationReport):
        for plug in source.suspense_plugs:
            values.extend((_money(plug.debit, "Suspense debit"), _money(plug.credit, "Suspense credit")))
    # Allow for the full input scale, multiplication by a ratio, and carry from sums.
    values = [value for value in values if value]
    scale = min(0, min(value.as_tuple().exponent for value in values))
    magnitude = max(value.adjusted() for value in values)
    with localcontext() as context:
        context.prec = magnitude - 2 * scale + 2 * len(str(len(values))) + 8
        context.traps[Inexact] = True
        report = validate_trial_balance(source, draft_mode=mode == "draft") if isinstance(source, TrialBalance) else source
        statement = _compile(header, report, entity_type, heads, mappings, suggestions, partners, mode, detection)
        entries = trial_balance.adjustments if isinstance(trial_balance, AdjustedTrialBalance) else ()
        flow = build_cash_flow(statement, entries)
        if statement.is_final_ready and not flow.is_reconciled:
            raise ValueError("Cash flow does not reconcile exactly to Balance Sheet cash")
        return replace(statement, cash_flow=flow)


def _compile(
    header: TrialBalanceHeader, report: ValidationReport, entity_type: str, heads: tuple[str, ...],
    mappings: Mapping[str, LedgerMapping], suggestions: Iterable[MappingSuggestion],
    partners: Mapping[str, PartnerTerms] | None, mode: Literal["final", "draft"],
    detection: EntityDetection,
) -> CompiledBalanceSheet:
    zero = PeriodAmounts(ZERO, None if report.previous_year is None else ZERO)
    missing_partners = entity_type in ("partnership", "llp") and not partners
    if not (mode == "draft" and missing_partners):
        _validate_partners(entity_type, partners, zero)
    if missing_partners:
        partners = None
    allowed_heads = approved_mapping_heads(entity_type)
    equity = EQUITY_HEADS[entity_type]
    assets = heads[heads.index(ASSET_START):]
    liabilities = tuple(head for head in heads[:heads.index(ASSET_START)]
                        if head not in equity and head not in DRAWINGS_TARGETS)
    buckets: dict[str, dict[str, list[LedgerDetail]]] = {head: {} for head in allowed_heads}
    by_name = {}
    for suggestion in suggestions:
        confidence = _money(suggestion.confidence, "F6 confidence")
        if not ZERO <= confidence <= 1 or suggestion.ledger_name in by_name:
            raise ValueError(f"Invalid or duplicate F6 suggestion for {suggestion.ledger_name!r}")
        by_name[suggestion.ledger_name] = suggestion

    pending = []
    warnings = []
    reasons = list(report.final_ready_reasons)
    if not report.is_final_ready and not reasons:
        reasons.append("F4 suspense quarantine")
    for line in report.normalized_lines:
        name = line.account_name
        net = PeriodAmounts(
            line.current_year_debit - line.current_year_credit,
            None if zero.py is None else line.previous_year_debit - line.previous_year_credit,
        )
        suggestion = by_name.get(name)
        mapping = mappings.get(name)
        if mapping is None and suggestion is not None and suggestion.head is not None:
            mapping = LedgerMapping(
                suggestion.head, suggestion.sub_head,
                is_contra=suggestion.head == trading_return_head(name),
            )
        reason = None
        if name.strip().casefold() == "suspense a/c":
            reason = "F4 suspense quarantine"
        elif mapping is None:
            reason = "Unmapped ledger"
        elif missing_partners and mapping.head == "Partners' drawings" and mapping.sub_head in ("", "General"):
            reason = "Drawings require a partner sub-head"
        elif suggestion is not None and not mapping.ca_approved and (
            suggestion.head is None or suggestion.confidence < MAPPING_REVIEW_THRESHOLD
        ):
            reason = "F6 mapping requires CA approval"
        if reason:
            pending.append(LedgerDetail(name, net, line, quarantine_reason=reason))
            reasons.append(f"{name}: {reason}")
            continue
        if mapping.head not in buckets or not mapping.sub_head.strip():
            raise ValueError(f"Invalid taxonomy mapping for {name!r}: {mapping}")
        head = DRAWINGS_TARGETS.get(mapping.head, mapping.head)
        is_contra = mapping.is_contra or mapping.head in DRAWINGS_TARGETS or (
            head == ASSET_START and accumulated_depreciation(name)
        )
        if mapping.head == "Partners' drawings" and not missing_partners and mapping.sub_head not in partners:
            raise ValueError(f"Drawings ledger {name!r} requires a valid partner sub-head")
        debit_normal = head in assets or head == "Expenses"
        amounts = net if debit_normal else _binary(zero, net, subtract=True)
        # Signed amounts already reduce their bucket. Only the audit expectation changes.
        reversible = permits_reverse_balance(head, name)
        for period, amount in (("CY", amounts.cy), ("PY", amounts.py)):
            if amount is not None and ((is_contra and amount > 0) or (not is_contra and not reversible and amount < 0)):
                code = "abnormal_contra_sign" if is_contra else "abnormal_sign"
                warnings.append(AuditWarning(code, name, head, period, amount, line.source_doc_id))
        buckets[head].setdefault(mapping.sub_head, []).append(LedgerDetail(name, amounts, line, is_contra))

    for plug in report.suspense_plugs:
        net = plug.debit - plug.credit
        amounts = PeriodAmounts(net if plug.period == "CY" else ZERO,
                                net if plug.period == "PY" else zero.py)
        pending.append(LedgerDetail(plug.label, amounts, plug, quarantine_reason="F4 suspense plug"))
        reasons.append(f"{plug.period}: F4 suspense plug")
    # A classified LLP draft can retain the result without allocating it.
    # Final compilation still validates explicit partner ratios above.
    if missing_partners and (entity_type == "partnership" or pending):
        reasons.append("Partner terms require CA review: supply ratios totaling exactly 100%")
    if reasons and mode == "final":
        raise ValueError("Balance Sheet blocked: " + "; ".join(reasons))

    def build_head(head: str) -> StatementNode:
        return _node(head, (_node(label, rows, zero) for label, rows in buckets[head].items()), zero)

    revenue, expenses = (build_head(head) for head in PROFIT_HEADS)
    profit = _binary(revenue.amounts, expenses.amounts, subtract=True)
    pnl = StatementNode("Profit and Loss", profit, (revenue, expenses),
                        profit.cy == 0 and profit.py in (None, ZERO))
    appropriation = None
    if partners is not None:
        if entity_type == "llp" and any(value for terms in partners.values()
                                        for supplied in (terms.remuneration, terms.interest_on_capital, terms.commission, terms.interest_on_drawings)
                                        for value in (supplied.cy, supplied.py)):
            raise ValueError("LLP remuneration and interest must be booked in P&L ledgers, not appropriated")
        target = "Current Account" if entity_type == "llp" else "Partners' current accounts"
        allocation = _allocate_profit(profit, partners, zero, buckets[target])
        appropriation = allocation if entity_type == "partnership" else None
    else:
        target = {"company_schedule_iii": "Reserves and surplus", "npo": "Capital fund",
                  "llp": "Reserves and surplus", "partnership": "Partners' current accounts"}.get(entity_type, "Proprietor's capital")
        buckets[target].setdefault("Current statement result", []).append(LedgerDetail("Net profit or loss", profit))

    sections = tuple(_node(label, (build_head(head) for head in section_heads), zero)
                     for label, section_heads in (("Assets", assets), ("Partners' Funds" if entity_type == "llp" else "Equity", equity), ("Liabilities", liabilities)))
    total_assets = sections[0].amounts
    total_equity_and_liabilities = _binary(sections[1].amounts, sections[2].amounts)
    difference = _binary(total_assets, total_equity_and_liabilities, subtract=True)
    quarantine = None
    if pending:
        quarantine = _node("Pending CA Review", (
            _node("Quarantined balances", (_node("Ledger balances", pending, zero),), zero),
        ), zero)
    reconciliation = _binary(difference, quarantine.amounts) if quarantine else difference
    if reconciliation != zero:
        raise ValueError(f"Balance Sheet reconciliation failed: CY={reconciliation.cy}, PY={reconciliation.py}")
    return CompiledBalanceSheet(
        header.entity_name, entity_type, (header.financial_year_start, header.financial_year_end),
        RULESET_VERSION, mode == "final" and not reasons, sections, pnl, profit, appropriation,
        quarantine, tuple(warnings), tuple(reasons), total_assets, total_equity_and_liabilities, difference, detection,
        tuple((name, terms.ratio_percent) for name, terms in (partners or {}).items()),
    )
