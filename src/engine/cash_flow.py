"""Exact indirect cash flows from classified balances and non-cash journals."""
from dataclasses import dataclass
from decimal import Decimal
import re

ZERO = Decimal('0.00')
SINGLE_YEAR_NOTE = 'Single-year statement: opening balances assumed to be 0.00.'
INVESTING = frozenset({'Property, plant and equipment', 'Capital work-in-progress', 'Intangible assets',
    'Intangible assets under development', 'Investments', 'Non-current investments', 'Current investments',
    'Long-term loans and advances', 'Other non-current assets'})
BORROWINGS = frozenset({'Long-term borrowings', 'Short-term borrowings', 'Secured loans', 'Unsecured loans',
                        'Loans from partners', 'Other long-term liabilities'})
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
    interest_paid: Decimal = ZERO
    investment_income_received: Decimal = ZERO


def leaves(node):
    for child in getattr(node, 'children', ()):
        if hasattr(child, 'children'):
            yield from leaves(child)
        else:
            yield child


def tax(label):
    return bool(re.search(r'^tax credit$|current tax|income[ -]?tax|taxation|tax expense|provision for tax|advance tax|\bTDS\b', label, re.I))


def depreciation(label):
    return bool(re.search(r'depreciation|amorti[sz]ation', label, re.I))


def investment_income(label):
    return bool(re.search(r'profit.*(?:sale|disposal)|investment income|\binterest\b|\bdividends?\b', label, re.I))


def disposal_loss(label):
    return bool(re.search(r'loss.*(?:sale|disposal)', label, re.I))


def interest_cost(label):
    return bool(re.search(r'\binterest\b|finance (?:costs?|charges?)', label, re.I))


def interest_payable(label):
    return bool(not income_advance(label) and re.search(r'\binterest\b', label, re.I) and re.search(r'payable|accrued|outstanding|due', label, re.I))


def interest_prepaid(label):
    return bool(re.search(r'\binterest\b', label, re.I) and re.search(r'prepaid|paid in advance|advance interest', label, re.I))


def income_receivable(label):
    return bool(not interest_prepaid(label) and re.search(r'\binterest\b|\bdividends?\b', label, re.I) and re.search(r'receivable|accrued|outstanding|due', label, re.I))


def income_advance(label):
    return bool(re.search(r'\binterest\b|\bdividends?\b', label, re.I) and re.search(r'unearned|received in advance|advance receipts', label, re.I))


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
    financing = delta(equity) - movement(statement.net_profit) + total(delta(h) for h in liabilities.children if h.name in BORROWINGS)
    wc = total(delta(h) for h in liabilities.children if h.name not in BORROWINGS | DEFERRED)
    wc -= total(delta(h) for h in assets.children if h.name not in INVESTING | DEFERRED | {'Cash and cash equivalents'})
    tax_assets = total(movement(v.amounts) for h in assets.children if h.name not in DEFERRED | {'Cash and cash equivalents'}
                       for v in leaves(h) if tax(v.name))
    tax_liabilities = total(movement(v.amounts) for h in liabilities.children if h.name not in DEFERRED
                            for v in leaves(h) if tax(v.name))
    wc += total(movement(v.amounts) for h in assets.children if h.name not in INVESTING | DEFERRED | {'Cash and cash equivalents'}
                for v in leaves(h) if tax(v.name))
    wc -= total(movement(v.amounts) for h in liabilities.children if h.name not in BORROWINGS | DEFERRED
                for v in leaves(h) if tax(v.name))
    investing += total(movement(v.amounts) for h in assets.children if h.name in INVESTING for v in leaves(h) if tax(v.name))
    financing -= total(movement(v.amounts) for h in liabilities.children if h.name in BORROWINGS for v in leaves(h) if tax(v.name))
    # Financing costs and investing returns use cash payments/receipts, not
    # their P&L accruals. Exclude the related balances from operating capital.
    payable = total(movement(v.amounts) for h in liabilities.children if h.name not in DEFERRED
                    for v in leaves(h) if interest_payable(v.name))
    prepaid = total(movement(v.amounts) for h in assets.children if h.name not in DEFERRED | {'Cash and cash equivalents'}
                    for v in leaves(h) if interest_prepaid(v.name))
    receivable = total(movement(v.amounts) for h in assets.children if h.name not in DEFERRED | {'Cash and cash equivalents'}
                       for v in leaves(h) if income_receivable(v.name))
    advance = total(movement(v.amounts) for h in liabilities.children if h.name not in DEFERRED
                    for v in leaves(h) if income_advance(v.name))
    special_assets = lambda name: interest_prepaid(name) or income_receivable(name)
    special_liabilities = lambda name: interest_payable(name) or income_advance(name)
    wc += total(movement(v.amounts) for h in assets.children if h.name not in INVESTING | DEFERRED | {'Cash and cash equivalents'}
                for v in leaves(h) if special_assets(v.name))
    wc -= total(movement(v.amounts) for h in liabilities.children if h.name not in BORROWINGS | DEFERRED
                for v in leaves(h) if special_liabilities(v.name))
    investing += total(movement(v.amounts) for h in assets.children if h.name in INVESTING
                       for v in leaves(h) if special_assets(v.name))
    financing -= total(movement(v.amounts) for h in liabilities.children if h.name in BORROWINGS
                       for v in leaves(h) if special_liabilities(v.name))
    revenue, expenses = statement.profit_and_loss.children
    expense_rows = tuple(leaves(expenses))
    current_tax = total(v.amounts.cy for v in expense_rows if tax(v.name) and 'deferred' not in v.name.lower())
    deferred_tax = total(v.amounts.cy for v in expense_rows if re.search(r'deferred.*tax|tax.*deferred', v.name, re.I))
    deferred_tax -= total(v.amounts.cy for v in leaves(revenue) if re.search(r'deferred.*tax|tax.*deferred', v.name, re.I))
    dep = total(v.amounts.cy for v in expense_rows if depreciation(v.name))
    interest = total(v.amounts.cy for v in expense_rows if interest_cost(v.name))
    interest_paid = interest - payable + prepaid
    income_received = total(v.amounts.cy for v in leaves(revenue) if re.search(r'\binterest\b|\bdividends?\b', v.name, re.I)) - receivable + advance
    nonoperating = total(v.amounts.cy for v in leaves(revenue) if investment_income(v.name))
    nonoperating -= total(v.amounts.cy for v in expense_rows if disposal_loss(v.name))
    deferred_movement = total(delta(h) for h in liabilities.children if h.name in DEFERRED)
    deferred_movement -= total(delta(h) for h in assets.children if h.name in DEFERRED)
    pbt = statement.net_profit.cy + current_tax + deferred_tax
    # Comparative TBs include their opening P&L closing balance in equity.
    # Reverse that opening result explicitly; it is not a capital cash receipt.
    opening_result = statement.net_profit.py if comparable else ZERO
    noncash = dep + deferred_movement - deferred_tax - nonoperating + interest - opening_result
    investing += nonoperating - dep - receivable + advance
    financing -= interest_paid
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
    asset_heads = {h.name for h in assets.children}
    liability_heads = {h.name for h in liabilities.children}
    for entry in adjustments:
        if any(line.account_name not in classified or classified[line.account_name] == 'Cash and cash equivalents' for line in entry.lines):
            continue
        invest_effect = finance_effect = noncash_interest = noncash_income = ZERO
        for line in entry.lines:
            head = classified[line.account_name]
            net = line.debit - line.credit
            if head in INVESTING and not special_assets(line.account_name):
                invest_effect -= net
            if head in equity_heads | BORROWINGS and not special_liabilities(line.account_name):
                finance_effect -= net
            if (head in asset_heads and interest_prepaid(line.account_name)) or (head in liability_heads and interest_payable(line.account_name)):
                finance_effect -= net
                noncash_interest -= net
            if (head in asset_heads and income_receivable(line.account_name)) or (head in liability_heads and income_advance(line.account_name)):
                invest_effect -= net
                noncash_income -= net
            if head == 'Expenses' and interest_cost(line.account_name):
                finance_effect -= net
                noncash_interest -= net
            if head == 'Expenses' and depreciation(line.account_name):
                invest_effect -= net
            if head == 'Revenue' and investment_income(line.account_name):
                invest_effect -= net
                if re.search(r'\binterest\b|\bdividends?\b', line.account_name, re.I):
                    noncash_income -= net
            if head == 'Expenses' and disposal_loss(line.account_name):
                invest_effect -= net
        investing -= invest_effect
        financing -= finance_effect
        noncash += invest_effect + finance_effect
        interest_paid += noncash_interest
        income_received -= noncash_income
    operating = pbt + noncash + wc - paid
    change = operating + investing + financing
    opening = cash.amounts.py if comparable else ZERO
    reconciled = opening + change == cash.amounts.cy
    return CashFlow(pbt, noncash, wc, paid, operating, investing, financing, change, opening, cash.amounts.cy,
                    '' if comparable else SINGLE_YEAR_NOTE, reconciled,
                    '' if reconciled else 'Classify pending ledgers before relying on this cash flow; no balancing amount has been inserted.',
                    interest_paid=interest_paid, investment_income_received=income_received)
