"""Schedules for the Piece 2 chart. Debits are positive in TB controls.

Trade items replace the legacy receivables list when supplied. Stock lots
split the Inventory control account. Sales are posted net of Output GST.
"""

from collections import defaultdict
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal

from .closing import close_books, months
from .ledger import Ledger
from .models import ClosedBooks, Input, Money, Text, ZERO


class TradeItem(Input):
    side: Literal["AR", "AP"]
    due: date
    amount: Money
    msme: bool = False
    disputed: bool = False
    interest: Money = ZERO


class StockLot(Input):
    category: Literal["RM", "WIP", "FG"]
    cost: Money
    nrv: Money


class ScheduleInputs(Input):
    trade: tuple[TradeItem, ...] = ()
    stock: tuple[StockLot, ...] = ()
    contingencies: dict[Text, Money] = {}


def tie(label, actual, expected):
    drift = actual - expected
    if drift:
        raise ValueError(f"{label} drift {drift:+.2f}")


def verified_tb(closed: ClosedBooks, contingencies=()):
    """Recompute from source so even offsetting edits to the TB fail."""
    expected = close_books(closed.books)
    tb = defaultdict(Decimal)
    excluded = {name.casefold() for name in contingencies}
    for p in closed.balances:
        name = p.account.casefold()
        if "contingen" in name or name in excluded:
            raise ValueError(f"Off-BS contingency in TB: {p.account}")
        if p.account in tb:
            raise ValueError(f"Duplicate TB account: {p.account}")
        tb[p.account] = p.dr - p.cr
    reference = {p.account: p.dr - p.cr for p in expected.balances}
    for name in sorted(tb.keys() | reference.keys()):
        tie(name, tb.get(name, ZERO), reference.get(name, ZERO))
    tie("TB", sum(tb.values(), ZERO), ZERO)
    if (
        closed.closing_entries != expected.closing_entries
        or closed.disclosures != expected.disclosures
    ):
        raise ValueError("Closing journals or disclosures differ from source")
    return tb


def ppe(closed, tb):
    f = closed.books.facts
    gross, accum = tb["Plant"], -tb["Accumulated depreciation"]
    net = gross - accum
    if f.book_carrying_value is not None:
        tie("AS10 carrying value", net, f.book_carrying_value)
    wdv = closed.disclosures.get("tax_closing_wdv", f.closing_tax_wdv)
    if f.closing_tax_wdv is not None:
        tie("AS10 tax block", wdv, f.closing_tax_wdv)
    return dict(
        gross=gross,
        accumulated=accum,
        net=net,
        tax_wdv=wdv,
        tax_depreciation=closed.disclosures.get("tax_depreciation", {}),
    )


def ageing(books, tb, items):
    if not items:
        items = tuple(
            TradeItem(side="AR", **i.model_dump()) for i in books.facts.invoices
        )
    company = books.entity == "company_sch3_div1"
    end = books.period_end
    labels = ("<1y", "1-2y", "2-3y", ">3y") if company else ("<=6m", ">6m")
    result = {}
    for side, control in (
        ("AR", tb["Trade receivables"]),
        ("AP", -tb["Trade payables"]),
    ):
        buckets = dict.fromkeys(("not_due", *labels), ZERO)
        rows = []
        interest = ZERO
        for item in items:
            if item.side != side:
                continue
            if item.interest and (not item.msme or side != "AP"):
                raise ValueError("MSMED interest requires an MSME payable")
            due = item.due
            if due > end:
                bucket = "not_due"
            elif company:
                bucket = labels[
                    sum(due <= months(end, -n) for n in (12, 24))
                    + (due < months(end, -36))
                ]
            else:
                bucket = labels[int(due < months(end, -6))]
            buckets[bucket] += item.amount
            interest += item.interest
            rows.append(dict(**item.model_dump(), bucket=bucket))
        tie(f"Ageing {side}", sum(buckets.values(), ZERO), control)
        result[side] = dict(buckets=buckets, items=rows, msmed_interest=interest)
    tie("MSMED interest", result["AP"]["msmed_interest"], -tb["MSMED interest payable"])
    return result


def inventory(books, tb, lots):
    f = books.facts
    cost = tb["Inventory"] + tb["Stock write-down"]
    if not lots and cost:
        nrv = (
            None
            if f.estimated_sale_price is None
            else max(ZERO, f.estimated_sale_price - f.selling_cost)
        )
        # Unclassified stock must not be represented as finished goods.
        rows = [dict(category="unclassified", cost=cost, nrv=nrv)]
    else:
        rows = [lot.model_dump() for lot in lots]
    values = dict.fromkeys(("RM", "WIP", "FG"), ZERO)
    for row in rows:
        value = row["cost"] if row["nrv"] is None else min(row["cost"], row["nrv"])
        row["carrying"] = value
        key = row["category"]
        values[key] = values.get(key, ZERO) + value
    tie("AS2 cost", sum((r["cost"] for r in rows), ZERO), cost)
    total = sum(values.values(), ZERO)
    tie("AS2 inventory", total, tb["Inventory"])
    return dict(lots=rows, categories=values, carrying=total, write_down=cost - total)


def tax(books, tb, activity):
    current = activity["Current tax expense"] + activity["Current tax"]
    result = dict(current=current, payable=-tb["Current tax payable"])
    dta, dtl = tb["Non-current DTA"], -tb["Non-current DTL"]
    charge = activity["Deferred tax expense"] + activity["Deferred tax benefit"]
    if books.entity != "company_sch3_div1":
        if (
            dta
            or dtl
            or activity["Deferred tax expense"]
            or activity["Deferred tax benefit"]
        ):
            raise ValueError("Current tax only for non-company books")
        return result
    opening = sum(
        (
            p.cr - p.dr
            for p in books.opening_balances
            if p.account in ("Non-current DTA", "Non-current DTL")
        ),
        ZERO,
    )
    tie("AS22 deferred bridge", opening + charge, dtl - dta)
    return dict(
        **result,
        opening_net_liability=opening,
        deferred_charge=charge,
        non_current_dta=dta,
        non_current_dtl=dtl,
        total=current + charge,
    )


def build_schedules(closed: ClosedBooks, details: ScheduleInputs | None = None):
    """Return all eight schedules or fail before releasing any schedule."""
    details = details or ScheduleInputs()
    with localcontext() as ctx:
        ctx.prec = 80
        books = closed.books
        tb = verified_tb(closed, details.contingencies)
        # Reconstruct the period before transfers (AS5, AS9 and AS22).
        # Reconcile this view to the final TB through the transfer journals.
        period = Ledger(books)
        transfers = defaultdict(Decimal)
        for entry in closed.closing_entries:
            if entry.purpose in ("Close unrestricted activity", "Allocate LLP surplus"):
                for p in entry.lines:
                    transfers[p.account] += p.dr - p.cr
            else:
                period.post(entry.lines)
        activity = period.net
        for account in sorted(activity.keys() | transfers.keys() | tb.keys()):
            tie(account, activity[account] + transfers[account], tb[account])
        prior = {
            k: v for k, v in activity.items() if k.startswith("Prior-period ") and v
        }
        net = -sum(
            (
                v
                for k, v in activity.items()
                if not k.startswith("Prior-period ")
                and (
                    k.endswith(" revenue")
                    or k in ("Sales", "Fee income", "Sales returns")
                )
            ),
            ZERO,
        )
        gst = sum(
            (
                p.cr - p.dr
                for v in books.vouchers
                for p in v.lines
                if p.account == "Output GST"
            ),
            ZERO,
        )
        provisions = {k: -v for k, v in tb.items() if k.endswith(" provision") and v}
        disclosures = closed.disclosures
        if "AS18" not in books.as_hooks and any(
            v.related_party for v in books.vouchers
        ):
            tagged = books.model_copy(update={"as_hooks": (*books.as_hooks, "AS18")})
            disclosures = close_books(tagged).disclosures
        related = disclosures.get("related_parties", ())
        for row in related:
            payable = row["transaction"] + " payable"
            tie("AS18 " + payable, row["outstanding"], -tb[payable])
        if "prior_period_disclosure" in disclosures:
            tie(
                "AS5 prior period",
                sum(prior.values(), ZERO),
                disclosures["prior_period_disclosure"],
            )
        if "legal_provision" in disclosures:
            tie(
                "AS29 best estimate",
                provisions.get("Legal provision", ZERO),
                disclosures["legal_provision"],
            )
        return {
            "AS10": ppe(closed, tb),
            "Ageing": ageing(books, tb, details.trade),
            "AS2": inventory(books, tb, details.stock),
            "AS9": dict(
                gross=net + gst,
                gst=gst,
                net=net,
                customer_advances=-tb["Customer advances"],
            ),
            "AS22": tax(books, tb, activity),
            "AS5": dict(items=prior, net_expense=sum(prior.values(), ZERO)),
            "AS18": dict(transactions=tuple(row.copy() for row in related)),
            "AS29": dict(
                provisions=provisions, contingencies=details.contingencies.copy()
            ),
        }


def assert_tie_out(
    closed: ClosedBooks, schedules: dict, details: ScheduleInputs | None = None
):
    """Recheck a downstream schedule against the original TB and subledgers."""
    expected = build_schedules(closed, details)
    if schedules.keys() != expected.keys():
        raise ValueError("Missing or unexpected schedule")
    for hook, control in expected.items():
        if schedules[hook] != control:
            raise ValueError(f"{hook} schedule drift against closed books")
