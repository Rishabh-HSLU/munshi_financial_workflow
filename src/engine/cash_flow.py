"""Exact indirect cash flows from classified balances and non-cash journals."""
from dataclasses import dataclass
from decimal import Decimal
import re

ZERO = Decimal('0.00')
SINGLE_YEAR_NOTE = 'Single-year statement: opening balances assumed to be 0.00.'
INVESTING = frozenset({'Property, plant and equipment', 'Capital work-in-progress', 'Intangible assets',
    'Intangible assets under development', 'Investments', 'Non-current investments', 'Current investments',
    'Long-term loans and advances', 'Other non-current assets'})
BORROWINGS = frozenset({'Long-term borrowings', 'Short-term borrowings', 'Loans from partners', 'Other long-term liabilities'})
DEFERRED = frozenset({'Deferred tax assets (net)', 'Deferred tax liabilities (net)'})


@dataclass(frozen=True, slots=True)
class CashFlow:
    profit_before_tax: Decimal
    non_cash_adjustments: Decimal
    working_capital_changes: Decimal
    tax_paid: Decimal
    operating: Decimal
    investing: Decimal
    financing: Decimal
    net_change: Decimal
    opening_cash: Decimal
    closing_cash: Decimal
    note: str
    is_reconciled: bool
    review_reason: str = ''


def leaves(node):
    for child in getattr(node, 'children', ()):
        if hasattr(child, 'children'):
            yield from leaves(child)
        else:
            yield child


def tax(label):
    return bool(re.search(r'current tax|income[ -]?tax|taxation|tax expense|provision for tax|advance tax|\bTDS\b', label, re.I))


def depreciation(label):
    return bool(re.search(r'depreciation|amorti[sz]ation', label, re.I))


def investment_income(label):
    return bool(re.search(r'profit.*(?:sale|disposal)|(?:investment|dividend) income|interest (?:income|received)', label, re.I))


def disposal_loss(label):
    return bool(re.search(r'loss.*(?:sale|disposal)', label, re.I))


def build_cash_flow(statement, adjustments=()):
    assets, equity, liabilities = statement.sections
    comparable = statement.net_profit.py is not None
    def movement(amounts):
        return amounts.cy - (amounts.py if comparable else ZERO)
    def delta(head):
        return movement(head.amounts)
    def total(values):
        return sum(values, ZERO)
    cash = next(h for h in assets.children if h.name == 'Cash and cash equivalents')
    investing = -total(delta(h) for h in assets.children if h.name in INVESTING)
    financing = delta(equity) - statement.net_profit.cy + total(delta(h) for h in liabilities.children if h.name in BORROWINGS)
    wc = total(delta(h) for h in liabilities.children if h.name not in BORROWINGS | DEFERRED)
    wc -= total(delta(h) for h in assets.children if h.name not in INVESTING | DEFERRED | {'Cash and cash equivalents'})
    tax_assets = total(movement(v.amounts) for h in assets.children if h.name not in INVESTING | DEFERRED | {'Cash and cash equivalents'}
                       for v in leaves(h) if tax(v.name))
    tax_liabilities = total(movement(v.amounts) for h in liabilities.children if h.name not in BORROWINGS | DEFERRED
                            for v in leaves(h) if tax(v.name))
    wc += tax_assets - tax_liabilities
    revenue, expenses = statement.profit_and_loss.children
    expense_rows = tuple(leaves(expenses))
    current_tax = total(v.amounts.cy for v in expense_rows if tax(v.name) and 'deferred' not in v.name.lower())
    deferred_tax = total(v.amounts.cy for v in expense_rows if re.search(r'deferred.*tax|tax.*deferred', v.name, re.I))
    dep = total(v.amounts.cy for v in expense_rows if depreciation(v.name))
    nonoperating = total(v.amounts.cy for v in leaves(revenue) if investment_income(v.name))
    nonoperating -= total(v.amounts.cy for v in expense_rows if disposal_loss(v.name))
    deferred_movement = total(delta(h) for h in liabilities.children if h.name in DEFERRED)
    deferred_movement -= total(delta(h) for h in assets.children if h.name in DEFERRED)
    pbt = statement.net_profit.cy + current_tax + deferred_tax
    noncash = dep + deferred_movement - deferred_tax - nonoperating
    investing += nonoperating - dep
    paid = current_tax + tax_assets - tax_liabilities
    # Refunds remain operating receipts; tax_paid records only payments.
    wc += max(-paid, ZERO)
    paid = max(paid, ZERO)
    # Remove only movements proved non-cash by a balanced supplied journal.
    # The adjustment is derived from journal lines, never a closing-cash residual.
    classified = {v.name: h.name for section in (assets, equity, liabilities, revenue, expenses)
                  for h in section.children for v in leaves(h)}
    # Profit heads have one less grouping level than Balance Sheet sections.
    classified.update({v.name: h.name for h in (revenue, expenses) for v in leaves(h)})
    equity_heads = {h.name for h in equity.children}
    for entry in adjustments:
        if any(line.account_name not in classified or classified[line.account_name] == 'Cash and cash equivalents' for line in entry.lines):
            continue
        invest_effect = finance_effect = ZERO
        for line in entry.lines:
            head = classified[line.account_name]
            net = line.debit - line.credit
            if head in INVESTING:
                invest_effect -= net
            if head in equity_heads | BORROWINGS:
                finance_effect -= net
            if head == 'Expenses' and depreciation(line.account_name):
                invest_effect -= net
            if head == 'Revenue' and investment_income(line.account_name):
                invest_effect -= net
            if head == 'Expenses' and disposal_loss(line.account_name):
                invest_effect -= net
        investing -= invest_effect
        financing -= finance_effect
        noncash += invest_effect + finance_effect
    operating = pbt + noncash + wc - paid
    change = operating + investing + financing
    opening = cash.amounts.py if comparable else ZERO
    reconciled = opening + change == cash.amounts.cy
    return CashFlow(pbt, noncash, wc, paid, operating, investing, financing, change, opening, cash.amounts.cy,
                    '' if comparable else SINGLE_YEAR_NOTE, reconciled,
                    '' if reconciled else 'Classify pending ledgers before relying on this cash flow; no balancing amount has been inserted.')
