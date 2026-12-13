"""Year-end JSON snapshots. Partner and fund grids use credit-positive signs."""

import json
from datetime import date, timedelta
from decimal import localcontext

from .closing import months
from .ledger import Ledger
from .models import (
    Amount,
    Books,
    ClosedBooks,
    ClosingInputs,
    Entity,
    Input,
    Money,
    Posting,
    Rate,
    Text,
    ZERO,
)
from .schedules import ppe, verified_tb

_DESTINATION = {
    "company_sch3_div1": "Retained earnings",
    "llp": "Undistributed surplus",
    "partnership": "Undistributed surplus",
    "proprietorship": "Owner capital",
    "npo_trust": "General fund",
}


def nominal(name):
    return (
        name.startswith("Prior-period ")
        or name.endswith((" income", " expense", " revenue"))
        or name
        in {
            "Rent",
            "Sales",
            "Sales returns",
            "Purchases",
            "Cost of sales",
            "Wages",
            "Salaries",
            "Depreciation",
            "Book depreciation",
            "Stock write-down",
            "Current tax",
            "Deferred tax benefit",
            "Partner interest",
            "Partner remuneration",
            "Partner commission",
            "Partner salary",
            "Partner bonus",
            "MSMED interest",
            "Profit and loss",
            "Income and expenditure",
            "Drawings",
        }
    )


class Snapshot(Input):
    entity: Entity
    period_end: date
    balances: tuple[Posting, ...]
    ppe_gross: Money
    accumulated_depreciation: Money
    tax_wdv: Money | None
    tax_block_rate: Rate
    partner_grid: dict[Text, Amount]
    funds: dict[Text, Amount]
    dta: Money
    dtl: Money


def grids(balances):
    credits = {p.account: p.cr - p.dr for p in balances}
    return dict(
        partner_grid={
            k: v
            for k, v in credits.items()
            if k.startswith("Partner ")
            and k.endswith((" capital", " current", " contributions"))
        },
        funds={k: v for k, v in credits.items() if k.endswith(" fund")},
        ppe_gross=-credits.get("Plant", ZERO),
        accumulated_depreciation=credits.get("Accumulated depreciation", ZERO),
        dta=-credits.get("Non-current DTA", ZERO),
        dtl=credits.get("Non-current DTL", ZERO),
    )


def dump_snapshot(closed: ClosedBooks, *, extra_nominals: tuple[str, ...] = ()) -> str:
    """Transfer residual profit once. Supply custom nominal chart names explicitly."""
    with localcontext() as ctx:
        ctx.prec = 80
        tb = verified_tb(closed)
        books = closed.books
        block = ppe(closed, tb)
        ledger = Ledger(
            Books(
                entity=books.entity,
                period_end=books.period_end,
                opening_balances=closed.balances,
                vouchers=(),
            )
        )
        destination = _DESTINATION[books.entity]
        if destination in extra_nominals:
            raise ValueError("Cannot clear the surplus destination")
        for name, amount in list(ledger.net.items()):
            if nominal(name) or name in extra_nominals:
                ledger.transfer("Year-end nominal transfer", destination, name, amount)
        balances = ledger.balances()
        return Snapshot(
            entity=books.entity,
            period_end=books.period_end,
            balances=balances,
            tax_wdv=block["tax_wdv"],
            tax_block_rate=books.facts.tax_block_rate,
            **grids(balances),
        ).model_dump_json()


def _reject_number(value):
    raise ValueError("Snapshot amounts must be exact decimal strings")


def load_snapshot(payload: str) -> Ledger:
    """Load opening postings only. Prior-year vouchers and closing events expire."""
    with localcontext() as ctx:
        ctx.prec = 80
        snapshot = Snapshot.model_validate(
            json.loads(
                payload, parse_float=_reject_number, parse_constant=_reject_number
            )
        )
        if any(nominal(p.account) for p in snapshot.balances):
            raise ValueError("Nominal opening balance")
        start = snapshot.period_end + timedelta(days=1)
        books = Books(
            entity=snapshot.entity,
            period_end=months(start, 12) - timedelta(days=1),
            opening_balances=snapshot.balances,
            vouchers=(),
            facts=ClosingInputs(
                period_start=start,
                tax_opening_wdv=snapshot.tax_wdv or ZERO,
                tax_block_rate=snapshot.tax_block_rate,
            ),
        )
        ledger = Ledger(books)
        for field, expected in grids(snapshot.balances).items():
            if getattr(snapshot, field) != expected:
                raise ValueError(f"Snapshot does not reconcile: {field}")
        return ledger


def carry_forward(
    closed: ClosedBooks, *, extra_nominals: tuple[str, ...] = ()
) -> Ledger:
    return load_snapshot(dump_snapshot(closed, extra_nominals=extra_nominals))
