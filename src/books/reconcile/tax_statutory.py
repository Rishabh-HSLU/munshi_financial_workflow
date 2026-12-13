"""Period controls for GST, withholding credits and March 31 open payables."""

from collections import defaultdict
from datetime import date, timedelta
from decimal import localcontext
from typing import Literal

from pydantic import StrictBool

from ..models import ZERO, Amount, Input, Money, Text
from . import ReconciliationException


class GSTAmounts(Input):
    cgst: Amount
    sgst: Amount
    igst: Amount


class GSTOutward(GSTAmounts):
    sales: Amount


def reconcile_gst(
    *,
    books_outward: GSTOutward,
    gstr1: GSTOutward,
    gstr3b_outward: GSTOutward,
    books_itc: GSTAmounts,
    gstr2b: GSTAmounts,
    gstr3b_itc: GSTAmounts,
) -> list[ReconciliationException]:
    """Compare each return with the same books baseline, without netting heads."""
    issues = []
    with localcontext() as ctx:
        ctx.prec = 60
        for source, category, actual, books, schema in (
            ("GSTR-1", "OUTWARD", gstr1, books_outward, GSTOutward),
            ("GSTR-3B", "OUTWARD", gstr3b_outward, books_outward, GSTOutward),
            ("GSTR-2B", "ITC", gstr2b, books_itc, GSTAmounts),
            ("GSTR-3B", "ITC", gstr3b_itc, books_itc, GSTAmounts),
        ):
            for head in schema.model_fields:
                reported = getattr(actual, head)
                expected = getattr(books, head)
                if reported != expected:
                    issues.append(
                        ReconciliationException(
                            source=source,
                            code=f"{category}_{head.upper()}",
                            amount_diff=reported - expected,
                            narration=f"{source} {category} {head.upper()} differs from books",
                            metadata={
                                "books": str(expected),
                                "reported": str(reported),
                            },
                        )
                    )
    return issues


class TDSCredit(Input):
    tan: Text
    section: Text
    tds: Amount
    income: Amount


def _totals(rows):
    totals = defaultdict(lambda: (ZERO, ZERO))
    for row in rows:
        key = row.tan.upper(), row.section.upper()
        credit, income = totals[key]
        totals[key] = credit + row.tds, income + row.income
    return totals


def reconcile_tds(
    books: tuple[TDSCredit, ...],
    form26as: tuple[TDSCredit, ...],
    ais: tuple[TDSCredit, ...] | None = None,
) -> list[ReconciliationException]:
    """AIS is independent corroboration. An empty supplied report is checked."""
    issues = []
    with localcontext() as ctx:
        ctx.prec = 60
        expected = _totals(books)
        for source, rows in (("26AS", form26as), ("AIS", ais)):
            if rows is None:
                continue
            reported = _totals(rows)
            for key in sorted(expected.keys() | reported.keys()):
                tan, section = key
                unmatched = key not in reported or key not in expected
                for field, actual, book in zip(
                    ("TDS", "INCOME"),
                    reported.get(key, (ZERO, ZERO)),
                    expected.get(key, (ZERO, ZERO)),
                    strict=True,
                ):
                    if actual != book or (unmatched and field == "TDS"):
                        issues.append(
                            ReconciliationException(
                                source=source,
                                code="UNMATCHED_TAN_SECTION"
                                if unmatched and field == "TDS"
                                else field,
                                amount_diff=actual - book,
                                narration=f"{tan} section {section} {field}",
                                metadata={
                                    "tan": tan,
                                    "section": section,
                                    "field": field,
                                    "books": str(book),
                                    "reported": str(actual),
                                },
                            )
                        )
    return issues


class MSMEInvoice(Input):
    """Outstanding amount is the unpaid portion at March 31, after partial payments."""

    invoice: Text
    accepted_on: date
    outstanding: Money
    size: Literal["micro", "small", "medium", "non_msme"]
    activity: Literal["manufacturer", "service_provider", "trader"]
    written_agreement: StrictBool


def section_43bh(
    invoices: tuple[MSMEInvoice, ...], cutoff: date
) -> list[ReconciliationException]:
    """Each exception amount is the proposed disallowance for that invoice."""
    if (cutoff.month, cutoff.day) != (3, 31):
        raise ValueError("Expected March 31 cutoff")
    issues = []
    for item in invoices:
        if item.size in {"medium", "non_msme"} or item.activity == "trader":
            continue
        days = 45 if item.written_agreement else 15
        if item.outstanding and (cutoff - item.accepted_on).days > days:
            due = item.accepted_on + timedelta(days=days)
            issues.append(
                ReconciliationException(
                    source="43B(h)",
                    code="MSME_DISALLOWANCE",
                    amount_diff=item.outstanding,
                    narration=f"Invoice {item.invoice} overdue at {cutoff}",
                    metadata={
                        "invoice": item.invoice,
                        "due": due.isoformat(),
                        "size": item.size,
                        "activity": item.activity,
                        "limit_days": str(days),
                    },
                )
            )
    return issues
