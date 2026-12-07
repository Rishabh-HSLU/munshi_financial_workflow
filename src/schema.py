"""Canonical Balance Sheet heads shared by mapping and compilation."""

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
    "llp": ("Contribution", "Current Account", "Loans from partners", *_BUSINESS_HEADS),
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
