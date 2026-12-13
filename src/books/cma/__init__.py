"""Deterministic CMA credit spreading."""

from .engine import spread
from .excel import workbook_bytes
from .models import CMARequest, CMAYear, CreditLimits, CreditSpread

__all__ = [
    "CMARequest",
    "CMAYear",
    "CreditLimits",
    "CreditSpread",
    "spread",
    "workbook_bytes",
]
