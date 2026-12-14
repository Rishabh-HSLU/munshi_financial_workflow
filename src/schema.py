"""Canonical Balance Sheet heads shared by mapping and compilation."""

import re
from decimal import Decimal
from types import MappingProxyType


MAPPING_REVIEW_THRESHOLD = Decimal("0.80")
PROFIT_HEADS = ("Revenue", "Expenses")
PROFIT_SUB_HEADS = ("Trading", "General")


_BUSINESS_HEADS = (
    "Long-term borrowings",
    "Short-term borrowings",
    "Trade payables",
    "Provisions",
    "Other liabilities",
    "Property, plant and equipment",
    "Capital work-in-progress",
    "Intangible assets",
    "Investments",
    "Inventories",
    "Trade receivables",
    "Cash and cash equivalents",
    "Loans and advances",
    "Other assets",
)

BALANCE_SHEET_HEADS = MappingProxyType({
    # Schedule III, Division I. Disclosure breakdowns belong in the compiler.
    "company_schedule_iii": (
        "Share capital",
        "Reserves and surplus",
        "Money received against share warrants",
        "Share application money pending allotment",
        "Long-term borrowings",
        "Deferred tax liabilities (net)",
        "Other long-term liabilities",
        "Long-term provisions",
        "Short-term borrowings",
        "Trade payables",
        "Other current liabilities",
        "Short-term provisions",
        "Property, plant and equipment",
        "Intangible assets",
        "Capital work-in-progress",
        "Intangible assets under development",
        "Non-current investments",
        "Deferred tax assets (net)",
        "Long-term loans and advances",
        "Other non-current assets",
        "Current investments",
        "Inventories",
        "Trade receivables",
        "Cash and cash equivalents",
        "Short-term loans and advances",
        "Other current assets",
    ),
    "npo": ("Capital fund", "Earmarked funds", *_BUSINESS_HEADS),
    "llp": (
        "Contribution", "Current Account", "Reserves and surplus", "Loans from partners",
        "Secured loans", "Unsecured loans", "Current liabilities", "Current liabilities and provisions",
        "Deferred tax liabilities (net)", *_BUSINESS_HEADS, "Deferred tax assets (net)",
    ),
    "partnership": (
        "Partners' capital accounts",
        "Partners' current accounts",
        "Partners' drawings",
        "Loans from partners",
        *_BUSINESS_HEADS,
    ),
    "proprietorship": (
        "Proprietor's capital",
        "Proprietor's drawings",
        *_BUSINESS_HEADS,
    ),
})


def approved_heads(entity_type: str) -> tuple[str, ...]:
    """Return the exact head labels accepted for an entity type."""
    try:
        return BALANCE_SHEET_HEADS[entity_type]
    except KeyError as exc:
        raise ValueError(f"Unsupported Balance Sheet entity type {entity_type!r}") from exc


def approved_mapping_heads(entity_type: str) -> tuple[str, ...]:
    """Return all accepted Balance Sheet and profit and loss heads."""
    return approved_heads(entity_type) + PROFIT_HEADS


_ACCOUNT_SUFFIX = re.compile(r"\s*(?:\ba\s*/\s*c\.?|\baccounts?|\bacct\.?)\s*$", re.IGNORECASE)


def normalized_ledger_name(name: str, *, strip_schedule: bool = False) -> str:
    """Casefold a ledger label and drop a trailing account/a-c suffix."""
    if strip_schedule:
        name = re.sub(r"(?i)[-(]?\s*\bschedule\s+\d+\)?\s*$", "", name)
    trimmed = _ACCOUNT_SUFFIX.sub("", name)
    label = " ".join(re.sub(r"[^a-z0-9]+", " ", trimmed.casefold()).split())
    return re.sub(r" schedule [0-9]+$", "", label) if strip_schedule else label


ACCUMULATED_LOSSES = ("accumulated loss", "accumulated losses", "accumulated deficit")
NPO_CAPITAL_LABELS = frozenset({
    "capital fund", "general fund", "opening general fund", "corpus", "corpus fund",
    "reserves surplus", "opening reserves surplus", "reserves surplus opening general fund",
    "opening general fund reserves surplus", *ACCUMULATED_LOSSES,
})
_STOCK_CLASS = r"(?:finished goods|wip|work (?:in )?progress|stock in trade)"
_INVENTORY_CHANGE = re.compile(
    r"\b(?:changes?|(?:increase|decrease)(?: (?:increase|decrease))?) in "
    rf"(?:inventor(?:y|ies)|{_STOCK_CLASS}|stock$)\b"
)
_TAX_CHARGE = re.compile(
    r"\b(?:(?:income |current )?tax expenses?|deferred tax (?:credits?|benefits?|charges?|write ?back|reversal))\b"
    r"|^(?:as 22 )?deferred tax$"
)


def statutory_expense_subhead(label: str) -> str | None:
    """Recognise reversible P&L phrases within normalized captions."""
    if _INVENTORY_CHANGE.search(label) or re.fullmatch(
        r"(?:stock|inventory) changes?|changes? in stocks?", label
    ):
        return "Trading"
    if _TAX_CHARGE.search(label) or re.fullmatch(
        r"(?:current|income) tax(?: (?:credits?|benefits?|write ?back|reversal))?|tax credit", label
    ):
        return "General"
    return None


def trading_return_head(name: str) -> str | None:
    """Identify explicit trading returns that reduce sales or purchases."""
    label = normalized_ledger_name(name)
    if re.fullmatch(r"sales? returns?|returns? inwards?", label):
        return "Revenue"
    if re.fullmatch(r"purchases? returns?|returns? outwards?", label):
        return "Expenses"
    return None


def accumulated_depreciation(name: str) -> bool:
    return normalized_ledger_name(name, strip_schedule=True) in {
        "accumulated depreciation", "accumulated depreciation on fixed assets",
    }


def permits_reverse_balance(head: str, name: str) -> bool:
    """Identify heads and ledger captions that permit either balance sign."""
    if head in {"Reserves and surplus", "Current Account"}:
        return True
    if head == "Capital fund":
        return normalized_ledger_name(name, strip_schedule=True).replace(" and ", " ") in NPO_CAPITAL_LABELS
    if head == "Expenses":
        return statutory_expense_subhead(normalized_ledger_name(name, strip_schedule=True)) is not None
    return False
