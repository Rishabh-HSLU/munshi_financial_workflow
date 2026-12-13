"""External controls return an empty list on success and one record per discrepancy."""

from decimal import Decimal
from typing import Annotated

from pydantic import BeforeValidator, Field, StrictBool

from ..models import Input, Text, exact


class ReconciliationException(Input):
    """Signed observed minus expected amount, or zero for missing evidence."""

    source: Text
    code: Text
    amount_diff: Annotated[Decimal, BeforeValidator(exact), Field(allow_inf_nan=False)]
    narration: Text
    requires_ca_triage: StrictBool = True
    metadata: dict[str, str] = Field(default_factory=dict)


# Define the shared contract before loading its producers.
from .bank_loan import (  # noqa: E402
    BankEntry,
    BankRow,
    BankStatement,
    LoanPayment,
    reconcile_bank,
    verify_emi,
)
from .tax_statutory import (  # noqa: E402
    GSTAmounts,
    GSTOutward,
    MSMEInvoice,
    TDSCredit,
    reconcile_gst,
    reconcile_tds,
    section_43bh,
)

__all__ = [
    "ReconciliationException",
    "BankEntry",
    "BankRow",
    "BankStatement",
    "LoanPayment",
    "reconcile_bank",
    "verify_emi",
    "GSTAmounts",
    "GSTOutward",
    "MSMEInvoice",
    "TDSCredit",
    "reconcile_gst",
    "reconcile_tds",
    "section_43bh",
]
