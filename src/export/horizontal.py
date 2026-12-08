"""Two-sided Indian accounts with auditable inner-column roll-ups."""

from decimal import Decimal
import re

from src.engine.balance_sheet import LedgerDetail, PeriodAmounts, _binary
from .presentation import DisplayRow, HEADERS, Table, paired


def leaves(node):
    for child in node.children:
        if isinstance(child, LedgerDetail):
            yield child
        else:
            yield from leaves(child)


def horizontal_tables(statement, left, right, tables, row, details, result):
    zero = PeriodAmounts(Decimal(0), None if statement.net_profit.py is None else Decimal(0))

    def add(values):
        total = zero
        for value in values:
            total = _binary(total, value)
        return total

    def amount(label, value, links=(), inner=False):
        displayed = row(label, value)
        if inner:
            displayed = DisplayRow((displayed[0], displayed[2], "", displayed[3]))
            displayed.inner = True
        displayed.links = tuple(links)
        return displayed

    def from_leaves(label, values, sign=1, inner=False):
        values = list(values)
        total = add(v.amounts for v in values)
        if sign < 0:
            total = _binary(zero, total, subtract=True)
        return amount(label, total, ((details[id(v)], sign) for v in values), inner)

    # Preserve references in the numbered Notes; face roll-ups point to those
    # same detail rows rather than duplicating source balances as new inputs.
    equity = statement.sections[1]
    drawings = [v for v in leaves(equity) if v.is_contra]
    drawn = from_leaves("Less: Drawings", drawings, -1, True)
    base_amount = _binary(_binary(equity.amounts, statement.net_profit, subtract=True),
                          add(v.amounts for v in drawings), subtract=True)
    head_links = [(child, sign) for displayed in left.rows
                  if displayed[0].strip() in {h.name for h in equity.children}
                  for child, sign in displayed.links]
    capital_notes = "; ".join("Note " + displayed[1] for displayed in left.rows
                              if displayed[0].strip() in {h.name for h in equity.children} and displayed[1])
    capital = amount("Capital per TB before result/drawings" + (" (" + capital_notes + ")" if capital_notes else ""), base_amount,
                     (*head_links, (result, -1), (drawn, 1)), True)
    earned = amount("Add: Profit / (loss) for the year", statement.net_profit, ((result, 1),), True)
    closing = amount("Total closing capital", equity.amounts, ((capital, 1), (earned, 1), (drawn, -1)))
    liabilities = list(left.rows)
    start = next(i for i, displayed in enumerate(liabilities) if displayed[0] == "Liabilities")
    lrows = [capital, earned, drawn, closing, *liabilities[start:]]
    lrows[-1].links = ((closing, 1), (liabilities[start], 1))

    rrows = []
    for displayed in right.rows:
        if displayed[0] == "Assets":
            continue
        if displayed[0].strip() != "Property, plant and equipment":
            rrows.append(displayed)
            continue
        plant = next(h for h in statement.sections[0].children if h.name == "Property, plant and equipment")
        gross = from_leaves("Plant and machinery - gross", (v for v in leaves(plant) if not v.is_contra), inner=True)
        depreciation = from_leaves("Less: Accumulated depreciation", (v for v in leaves(plant) if v.is_contra), -1, True)
        net = amount("Net PPE (Note " + displayed[1] + ")", plant.amounts, ((gross, 1), (depreciation, -1)))
        rrows.extend((gross, depreciation, net))
    # The asset total must refer to face net balances, excluding inner workings.
    rrows[-1].links = tuple((displayed, 1) for displayed in rrows[:-1] if not getattr(displayed, "inner", False))
    # Bare numeric note columns become monetary inner columns. Write references
    # beside the label, retaining the numbered detail definitions in Notes.
    for displayed in (*lrows, *rrows):
        if not getattr(displayed, "inner", False) and displayed[1]:
            replacement = DisplayRow((displayed[0] + " (Note " + displayed[1] + ")", "", *displayed[2:]))
            replacement.links = displayed.links
            # Preserve identity for all existing references to this face row.
            displayed.face_values = replacement

    revenue, expenses = statement.profit_and_loss.children
    direct_pattern = r"\b(?:trading|sales?|turnover|revenue from operations|purchases?|opening stock|closing stock|cost of (?:goods|sales)|direct expenses?)\b"
    trading_income, other_income, trading_cost, other_cost = [], [], [], []
    for root, direct, other, prefix in ((revenue, trading_income, other_income, "By "),
                                        (expenses, trading_cost, other_cost, "To ")):
        for group in root.children:
            for child in group.children:
                trading = bool(re.search(direct_pattern, group.name + " " + child.name, re.I))
                label = prefix + child.name
                item = amount(label, child.amounts, ((details[id(child)], 1),))
                (direct if trading else other).append(item)
    def trading_total(root):
        return add(child.amounts for group in root.children for child in group.children
                   if re.search(direct_pattern, group.name + " " + child.name, re.I))
    gross_value = _binary(trading_total(revenue), trading_total(expenses), subtract=True)
    def positive(value):
        return PeriodAmounts(max(value.cy, Decimal(0)),
                             None if value.py is None else max(value.py, Decimal(0)))

    def split(label, value, links):
        displayed = amount(label, positive(value), links)
        displayed.operation = "positive"
        return displayed

    gross_links = (*((r, 1) for r in trading_income), *((r, -1) for r in trading_cost))
    gross_profit = split("To Gross profit c/d", gross_value, gross_links)
    gross_loss = split("By Gross loss c/d", _binary(zero, gross_value, subtract=True),
                       tuple((r, -coefficient) for r, coefficient in gross_links))
    has_trading = bool(trading_income or trading_cost)
    carried_profit = amount("By Gross profit b/d", positive(gross_value), ((gross_profit, 1),) if has_trading else (())) ((gross_profit, 1),) if has_trading else (())) ((gross_profit, 1),) if has_trading else ())
                            ((gross_profit, 1),) if has_trading else ())
                            ((gross_profit, 1),) if has_trading else ())
    carried_loss = amount("To Gross loss b/d", positive(_binary(zero, gross_value, subtract=True)),
                          ((gross_loss, 1),) if has_trading else ())
    result.links = (*((r, 1) for r in (*trading_income, *other_income)),
                    *((r, -1) for r in (*trading_cost, *other_cost)))
    profit_transfer = split("To Net profit transferred", statement.net_profit, ((result, 1),))
    loss_transfer = split("By Net loss transferred", _binary(zero, statement.net_profit, subtract=True), ((result, -1),))

    def has_positive(amounts):
        return amounts.cy > 0 or (amounts.py is not None and amounts.py > 0)

    def has_negative(amounts):
        return amounts.cy < 0 or (amounts.py is not None and amounts.py < 0)

    def make_account(title, debit_body, credit_body, total_value, debit_closing=(), credit_closing=()):
        count = max(len(debit_body), len(credit_body))
        blank = DisplayRow(("", "", "", ""))
        rows = [paired(debit_body[i] if i < len(debit_body) else blank,
                       credit_body[i] if i < len(credit_body) else blank)
                for i in range(count)]
        closing_count = max(len(debit_closing), len(credit_closing))
        for i in range(closing_count):
            rows.append(paired(debit_closing[i] if i < len(debit_closing) else blank,
                               credit_closing[i] if i < len(credit_closing) else blank))
        debit = (*debit_body, *debit_closing)
        credit = (*credit_body, *credit_closing)
        rows.append(paired(amount("Total debit", total_value, ((r, 1) for r in debit)),
                           amount("Total credit", total_value, ((r, 1) for r in credit))))
        return Table(title, ("Debit / To", "Inner", "CY", "PY", "Credit / By", "Inner", "CY", "PY"), tuple(rows))

    trading_value = _binary(trading_total(expenses), positive(gross_value))
    trading = make_account("Trading Account", [*trading_cost, gross_profit],
                           [*trading_income, gross_loss], trading_value)
    indirect_cost = _binary(expenses.amounts, trading_total(expenses), subtract=True)
    pnl_value = _binary(_binary(indirect_cost, positive(_binary(zero, gross_value, subtract=True))),
                        positive(statement.net_profit))
    show_profit = has_positive(statement.net_profit) or not has_negative(statement.net_profit)
    show_loss = has_negative(statement.net_profit)
    pnl = make_account("Statement of P&L", [carried_loss, *other_cost],
                       [carried_profit, *other_income], pnl_value,
                       (profit_transfer,) if show_profit else (),
                       (loss_transfer,) if show_loss else ())
    other_tables = list(tables[1:])
    if statement.appropriation:
        debits, credits = [], []
        for partner in statement.appropriation.children:
            for detail in leaves(partner):
                for sign, destination, prefix in ((1, debits, "To "), (-1, credits, "By ")):
                    value = detail.amounts if sign == 1 else _binary(zero, detail.amounts, subtract=True)
                    if has_positive(value):
                        destination.append(split(prefix + partner.name + " / " + detail.name.removeprefix("Less: "),
                                                 value, ((details[id(detail)], sign),)))
        if has_positive(statement.net_profit) or not has_negative(statement.net_profit):
            credits.insert(0, split("By Profit for the year transferred", statement.net_profit, ((result, 1),)))
        if has_negative(statement.net_profit):
            debits.insert(0, split("To Loss for the year transferred", _binary(zero, statement.net_profit, subtract=True), ((result, -1),)))
        appropriation_total = add([positive(detail.amounts) for partner in statement.appropriation.children
                                   for detail in leaves(partner)] + [positive(_binary(zero, statement.net_profit, subtract=True))])
        account = make_account(statement.appropriation.name, debits, credits, appropriation_total)
        other_tables = [account if table.title == statement.appropriation.name else table for table in other_tables]
    return (Table(left.title, HEADERS, tuple(lrows)), Table(right.title, HEADERS, tuple(rrows)),
            [*([trading] if has_trading else []), pnl, *other_tables])
