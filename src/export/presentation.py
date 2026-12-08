"""Prepare a shared, independently rounded view of F7 statements."""

from dataclasses import dataclass, field
from decimal import Decimal, Inexact, Rounded, ROUND_HALF_UP, localcontext
from typing import Literal

from src.engine.balance_sheet import _binary, CompiledBalanceSheet, LedgerDetail, PeriodAmounts, StatementNode

Layout = Literal["vertical", "horizontal"]
Unit = Literal["rupees", "hundreds", "thousands", "lakhs", "millions", "crores"]
UNIT_POWERS = {"rupees": 0, "hundreds": 2, "thousands": 3, "lakhs": 5, "millions": 6, "crores": 7}
CENT = Decimal("0.01")
HEADERS = ("Particulars", "Note", "CY", "PY")
WARNING_HEADERS = ("Code", "Subtotal", "Period", "Rounded subtotal", "Rounded children", "Difference")


@dataclass(frozen=True, slots=True)
class RoundingWarning:
    subtotal: str
    period: str
    rounded_subtotal: Decimal
    rounded_children: Decimal
    difference: Decimal
    code: Literal["rounding_warning"] = field(init=False, default="rounding_warning")

    def row(self) -> tuple[str, ...]:
        return (
            self.code, self.subtotal, self.period, format(self.rounded_subtotal, "f"),
            format(self.rounded_children, "f"), format(self.difference, "f"),
        )


class DisplayRow(tuple):
    """Display strings plus signed links to the rows that calculate this amount."""

    def __new__(cls, values, links=()):
        result = super().__new__(cls, values)
        result.links = tuple(links)
        return result


def paired(left, right):
    result = DisplayRow((*left, *right))
    result.parts = ((left, 0), (right, 4))
    return result


@dataclass(frozen=True, slots=True)
class Table:
    title: str
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]


@dataclass(frozen=True, slots=True)
class Presentation:
    entity: str
    period: str
    unit: Unit
    layout: Layout
    draft: bool
    balance_sides: tuple[Table, Table]
    other_tables: tuple[Table, ...]
    rounding_warnings: tuple[RoundingWarning, ...]

    entity_type: str
    comparative: bool
    closing_date: str

    def heading(self, title):
        return (("Balance Sheet as at " if title == "Balance Sheet" else "Statement of P&L for the year ended " if title == "Statement of P&L" else "Income & Expenditure Account for the year ended " if title == "Income & Expenditure Account" else title + " — ") + self.closing_date)

    @property
    def management(self):
        return {"npo": "For the Trustees / Committee", "company_schedule_iii": "For the Directors",
                "llp": "For the Designated Partners", "partnership": "On behalf of the Partners",
                "proprietorship": "For the Proprietor"}[self.entity_type]

    @property
    def tables(self) -> tuple[Table, ...]:
        left, right = self.balance_sides
        if self.layout == "horizontal":
            count = max(len(left.rows), len(right.rows))
            blank = ("",) * len(HEADERS)
            left_rows = left.rows[:-1] + (blank,) * (count - len(left.rows)) + left.rows[-1:]
            right_rows = right.rows[:-1] + (blank,) * (count - len(right.rows)) + right.rows[-1:]
            rows = tuple(paired(left_row, right_row) for left_row, right_row in zip(left_rows, right_rows, strict=True))
            headers = ("Equity and Liabilities", "Inner", "CY", "PY", "Assets", "Inner", "CY", "PY")
        else:
            headers, rows = HEADERS, left.rows + right.rows
            if self.entity_type in ("company_schedule_iii", "llp"):
                first = "PARTNERS' FUNDS" if self.entity_type == "llp" else "EQUITY"
                rows = (DisplayRow((f"I. {first} AND LIABILITIES", "", "", "")), *left.rows,
                        DisplayRow(("II. ASSETS", "", "", "")), *right.rows)
        return (Table("Balance Sheet", headers, rows), *self.other_tables)


def _prepare_statement(
    statement: CompiledBalanceSheet, *, layout: Layout | None = None,
    unit: Unit | None = None, allow_draft: bool = False,
) -> Presentation:
    """Apply presentation gates, then build the same display values for every format."""
    if layout is None:
        layout = "horizontal" if statement.entity_type in ("partnership", "proprietorship", "npo") else "vertical"
    if layout not in ("vertical", "horizontal"):
        raise ValueError("Layout must be vertical or horizontal")
    draft = not statement.is_final_ready
    if draft and allow_draft is not True:
        raise ValueError("Draft export requires explicit allow_draft=true")

    revenue, expenses = statement.profit_and_loss.children
    company = statement.entity_type == "company_schedule_iii"
    if statement.entity_type in ("company_schedule_iii", "llp") and layout == "horizontal":
        raise ValueError("Company and LLP statements require vertical layout")
    if company and not draft:
        if layout != "vertical":
            raise ValueError("Final Schedule III requires the vertical layout")
        # F7 groups all income under Revenue. The current period selects the unit.
        allowed = (
            ("hundreds", "thousands", "lakhs", "millions")
            if revenue.amounts.cy < Decimal("1000000000") else ("lakhs", "millions", "crores")
        )
        if unit is not None and unit not in allowed:
            raise ValueError(f"Final Schedule III unit must be one of: {', '.join(allowed)}")
        unit = unit or "lakhs"
    unit = unit if unit is not None else "rupees"
    if unit not in UNIT_POWERS:
        raise ValueError(f"Unsupported display unit: {unit}")

    quarantine = statement.pending_ca_review
    for period in ("cy", "py"):
        difference = getattr(statement.balance_difference, period)
        if difference is None:
            continue
        expected = (
            getattr(quarantine.amounts, period).copy_negate() if draft and quarantine else Decimal(0)
        )
        if difference != expected or (
            not draft and getattr(statement.total_assets, period)
            != getattr(statement.total_equity_and_liabilities, period)
        ):
            raise ValueError("Balance Sheet has an unreconciled exact difference")

    power = UNIT_POWERS[unit]
    warnings = []
    notes = []
    note_number = 0

    def scaled(value: Decimal) -> Decimal:
        with localcontext() as context:
            context.prec = max(len(value.as_tuple().digits), value.adjusted() - power + 4, 4)
            context.traps[Inexact] = context.traps[Rounded] = False
            rounded = value.scaleb(-power).quantize(CENT, rounding=ROUND_HALF_UP)
        return rounded if rounded else rounded.copy_abs()

    def row(label: str, amounts: PeriodAmounts, note: str = "") -> tuple[str, ...]:
        return DisplayRow((label, note, format(scaled(amounts.cy), "f"),
                           "" if amounts.py is None else format(scaled(amounts.py), "f")))

    def check(
        path: str, total: PeriodAmounts, children: tuple[StatementNode | LedgerDetail, ...],
        *, subtract_last: bool = False,
    ) -> None:
        for attr in ("cy", "py"):
            exact = getattr(total, attr)
            if exact is None or not children:
                continue
            rounded = scaled(exact)
            parts = [scaled(getattr(child.amounts, attr)) for child in children]
            if subtract_last:
                parts[-1] = parts[-1].copy_negate()
            with localcontext() as context:
                context.prec = max(len(v.as_tuple().digits) for v in (rounded, *parts)) + len(str(len(parts))) + 2
                children_sum = sum(parts, Decimal("0.00"))
                difference = children_sum - rounded
            if difference.copy_abs() >= CENT:
                warnings.append(RoundingWarning(path, attr.upper(), rounded, children_sum, difference))

    detail_sources = {}
    node_rows = {}
    profit_rows = []
    allocation_rows = []

    def detail_rows(node, path, indent="", note=""):
        check(path, node.amounts, node.children)
        result = []
        children = []
        for child in node.children:
            if isinstance(child, StatementNode) and child.name.casefold() == "general":
                descendants, links = detail_rows(child, path, indent, note)
                result.extend(descendants)
                children.extend(links)
                continue
            if isinstance(child, StatementNode) and child.name.casefold() == "current statement result" and len(child.children) == 1:
                descendants, links = detail_rows(child, path, indent, note)
                result.extend(descendants)
                children.extend(links)
                continue
            displayed = row(indent + child.name, child.amounts, note)
            result.append(displayed)
            children.append((displayed, 1))
            if isinstance(child, LedgerDetail):
                if id(child) in detail_sources:
                    displayed.links = ((detail_sources[id(child)], 1),)
                else:
                    detail_sources[id(child)] = displayed
                    if child.name == "Net profit or loss":
                        profit_rows.append(displayed)
                    if child.name == "Residual profit or loss share":
                        allocation_rows.append((node.name, displayed))
            if isinstance(child, StatementNode):
                node_rows.setdefault(id(child), displayed)
                descendants, links = detail_rows(child, path + " / " + child.name, indent + "  ", note)
                displayed.links = tuple(links)
                result.extend(descendants)
            elif child.quarantine_reason:
                result.append(DisplayRow((indent + "  " + child.quarantine_reason, "", "", "")))
        return result, children

    def drilldown(node, path, indent, note):
        return detail_rows(node, path, indent, note)[0]

    def reference(node, path, label=None):
        nonlocal note_number
        displayed = row(label or node.name, node.amounts)
        if node.children:
            note_number += 1
            note = str(note_number)
            heading = row(f"Note {note}: {path.rsplit(' / ', 1)[-1]}", node.amounts)
            details, links = detail_rows(node, path, "  ")
            heading.links = tuple(links)
            notes.extend((heading, *details))
            displayed = row(label or node.name, node.amounts, note)
            displayed.links = ((heading, 1),)
        return displayed

    def section_rows(section):
        check(f"Balance Sheet / {section.name}", section.amounts, section.children)
        children = [reference(head, f"{section.name} / {head.name}", "  " + head.name)
                    for head in section.children if not head.is_zero or head.children]
        heading = row(section.name, section.amounts)
        heading.links = tuple((child, 1) for child in children)
        return [heading, *children]

    assets, equity, liabilities = statement.sections
    equity_rows, liability_rows, asset_rows = map(section_rows, (equity, liabilities, assets))
    total_left = row("Total Equity and Liabilities", statement.total_equity_and_liabilities)
    total_left.links = ((equity_rows[0], 1), (liability_rows[0], 1))
    total_right = row("Total Assets", statement.total_assets)
    total_right.links = ((asset_rows[0], 1),)
    left = Table("Equity and Liabilities", HEADERS, (*equity_rows, *liability_rows, total_left))
    right = Table("Assets", HEADERS, (*asset_rows, total_right))
    check("Balance Sheet / Total Equity and Liabilities",
          statement.total_equity_and_liabilities, (equity, liabilities))

    income = reference(revenue, "Statement of P&L / Total Income", "Total Income")
    expenditure = reference(expenses, "Statement of P&L / Total Expenses", "Total Expenses")
    nonprofit = statement.entity_type == "npo"
    result = row("Net Surplus / (Deficit)" if nonprofit else "Net Profit or Loss", statement.net_profit)
    result.links = ((income, 1), (expenditure, -1))
    for displayed in profit_rows:
        displayed.links = ((result, 1),)
    pnl = Table("Income & Expenditure Account" if nonprofit else "Statement of P&L", HEADERS, (income, expenditure, result))
    check("Statement of P&L / Net Profit or Loss",
          statement.net_profit, (revenue, expenses), subtract_last=True)
    tables = [pnl]
    if appropriation := statement.appropriation:
        details, links = detail_rows(appropriation, appropriation.name)
        total = row("Total Appropriated", appropriation.amounts)
        total.links = tuple(links)
        transferred = row("Profit for the year transferred", statement.net_profit)
        transferred.links = ((result, 1),)
        tables.append(Table(appropriation.name, HEADERS, (transferred, *details, total)))
    if statement.partner_ratios:
        ratios = dict(statement.partner_ratios)
        fixed_rows = [displayed for displayed in detail_sources.values()
                      if displayed[0].strip() in ("Interest on capital", "Remuneration", "Commission", "Less: Interest on drawings")]
        for partner_name, displayed in allocation_rows:
            ratio = ratios[partner_name] / Decimal(100)
            displayed.links = ((result, ratio), *((fixed, -ratio) for fixed in fixed_rows))
    if statement.entity_type == "llp":
        note_number += 1
        movement = [DisplayRow((f"Note {note_number} - Partner Movement", "", "", ""))]
        for head in equity.children:
            for partner in head.children:
                opening = PeriodAmounts(partner.amounts.py or Decimal(0))
                closing = PeriodAmounts(partner.amounts.cy)
                account = head.name if partner.name.casefold() == "general" else f"{partner.name} / {head.name}"
                start = row(f"{account} - Opening balance", opening)
                change = row("Changes during the year", PeriodAmounts(closing.cy - opening.cy))
                finish = row("Closing balance", closing)
                finish.links = (((node_rows[id(partner)], 1),) if id(partner) in node_rows else
                                tuple((detail_sources[id(child)], 1) for child in partner.children))
                change.links = ((finish, 1), (start, -1))
                movement.extend((start, change, finish))
        notes.extend(movement)
    if nonprofit:
        capital = next(head for head in equity.children if head.name == "Capital fund")
        opening = row("Capital Fund Opening", _binary(capital.amounts, statement.net_profit, subtract=True))
        closing = row("Capital Fund Closing", capital.amounts)
        fund_row = next(r for r in equity_rows if r[0].strip() == capital.name)
        opening.links = (*fund_row.links, (result, -1))

        def fund_movement(label, sign):
            profit = statement.net_profit
            amount = PeriodAmounts(max(Decimal(0), sign * profit.cy), None if profit.py is None else max(Decimal(0), sign * profit.py))
            entry = row(label, amount)
            entry.links = ((result, sign),)
            entry.operation = "positive"
            return entry

        surplus, deficit = fund_movement("Add: Surplus", 1), fund_movement("Less: Deficit", -1)
        closing.links = ((opening, 1), (surplus, 1), (deficit, -1))
        opening.face_values = (opening[0] + " (WN 1)", *opening[1:])
        working = [row("Working Note 1 - Capital Fund", capital.amounts)]
        working[0].links = ((closing, 1),)
        for component in (opening, surplus, deficit, closing):
            detail = DisplayRow(component, ((component, 1),))
            working.append(detail)
        if layout == "horizontal":
            for component in (opening, surplus, deficit):
                component.inner = True
                label = getattr(component, "face_values", component)[0]
                component.face_values = (label, component[2], "", component[3])
            for item in (*left.rows, *right.rows):
                if item[1]:
                    item.face_values = (f"{item[0]} (Note {item[1]})", "", *item[2:])
        index = left.rows.index(fund_row)
        left = Table(left.title, left.headers, (*left.rows[:index], opening, surplus, deficit,
                                                closing, *left.rows[index + 1:]))
        equity_rows[0].links = tuple((closing if child is fund_row else child, sign)
                                     for child, sign in equity_rows[0].links)
    if flow := statement.cash_flow:
        cash_rows = {}
        for key, label in (("profit_before_tax", "Profit before tax"), ("non_cash_adjustments", "Non-cash and non-operating adjustments"),
                           ("working_capital_changes", "Working capital changes and tax refunds"), ("tax_paid", "Income tax paid"),
                           ("operating", "Operating cash flow"), ("investing", "Investing cash flow"),
                           ("financing", "Financing cash flow"), ("interest_paid", "Of financing: interest paid"),
                           ("investment_income_received", "Of investing: interest/dividends received"), ("net_change", "Net change in cash"),
                           ("opening_cash", "Opening cash and cash equivalents"), ("closing_cash", "Closing cash and cash equivalents")):
            cash_rows[key] = row(label, PeriodAmounts(getattr(flow, key)))
        cash_rows["operating"].links = tuple((cash_rows[key], sign) for key, sign in
            (("profit_before_tax", 1), ("non_cash_adjustments", 1), ("working_capital_changes", 1), ("tax_paid", -1)))
        cash_rows["net_change"].links = tuple((cash_rows[key], 1) for key in ("operating", "investing", "financing"))
        if flow.is_reconciled:
            cash_rows["closing_cash"].links = ((cash_rows["opening_cash"], 1), (cash_rows["net_change"], 1))
        for key, label in (("operating", "Operating cash flow"), ("net_change", "Net change in cash"), ("closing_cash", "Closing cash and cash equivalents")):
            linked = cash_rows[key].links
            if linked:
                rounded = Decimal(cash_rows[key][2])
                children = sum((Decimal(child[2]) * sign for child, sign in linked), Decimal(0))
                if abs(children - rounded) >= CENT:
                    warnings.append(RoundingWarning("Cash Flow / " + label, "CY", rounded, children, children - rounded))
        cash_note = tuple(DisplayRow((text, "", "", "")) for text in (flow.note, flow.review_reason) if text)
        tables.append(Table("Cash Flow Statement", HEADERS, (*cash_rows.values(), *cash_note)))
    tables.append(Table("Notes to Accounts", HEADERS, tuple(notes)))
    if nonprofit:
        tables.append(Table("Working Notes", HEADERS, tuple(working)))
    if warnings:
        tables.append(Table("Rounding Warnings", WARNING_HEADERS, tuple(warning.row() for warning in warnings)))

    if layout == "horizontal" and not nonprofit:
        from .horizontal import horizontal_tables
        left, right, tables = horizontal_tables(
            statement, left, right, tables, row, detail_sources, result,
        )

    start, end = statement.financial_year
    suffix = "th" if 11 <= end.day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(end.day % 10, "th")
    closing_date = f"{end.day}{suffix} {end:%B, %Y}"
    return Presentation(statement.entity_name, f"{start.isoformat()} to {end.isoformat()}",
                        unit, layout, draft, (left, right), tuple(tables), tuple(warnings), statement.entity_type, statement.net_profit.py is not None, closing_date)


def prepare_statement(
    statement: CompiledBalanceSheet, *, layout: Layout | None = None,
    unit: Unit | None = None, allow_draft: bool = False,
) -> Presentation:
    """Size Decimal precision from source values, independently of the caller."""
    values = []

    def visit(node):
        values.extend(v for v in (node.amounts.cy, node.amounts.py) if v)
        for child in getattr(node, "children", ()):
            visit(child)

    for node in (*statement.sections, statement.profit_and_loss,
                 statement.appropriation, statement.pending_ca_review):
        if node is not None:
            visit(node)
    values.extend(ratio for _, ratio in statement.partner_ratios if ratio)
    scale = min((v.as_tuple().exponent for v in values), default=0)
    magnitude = max((v.adjusted() for v in values), default=0)
    with localcontext() as context:
        context.prec = max(28, magnitude - 2 * min(0, scale) + len(str(len(values))) + 8)
        return _prepare_statement(statement, layout=layout, unit=unit, allow_draft=allow_draft)
