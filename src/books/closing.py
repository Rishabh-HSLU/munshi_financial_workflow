"""Period-end journals and memorandum tax computations for Stage 00-A."""

from calendar import monthrange
from collections import defaultdict
from datetime import date
from decimal import Decimal as D, ROUND_HALF_UP, localcontext
from .ledger import Ledger
from .models import Books, ClosedBooks, ZERO


def money(value):
    return value.quantize(ZERO, rounding=ROUND_HALF_UP)


def months(day, offset):
    year, month = divmod(day.year * 12 + day.month - 1 + offset, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))


def assets(ledger: Ledger):
    f, end = ledger.books.facts, ledger.books.period_end
    if f.estimated_sale_price is not None:
        nrv = max(ZERO, f.estimated_sale_price - f.selling_cost)
        ledger.transfer(
            "AS2 lower of cost and NRV",
            "Stock write-down",
            "Inventory",
            max(ZERO, ledger.net["Inventory"] - nrv),
        )
    if f.service_date:
        advance = -ledger.net["Customer advances"]
        earned = advance if f.service_date <= end else ZERO
        ledger.transfer(
            "AS9 completed services", "Customer advances", "Service revenue", earned
        )
        ledger.notes["recognised_revenue"] = earned
    ledger.transfer(
        "AS10 units of production",
        "Book depreciation",
        "Accumulated depreciation",
        money(f.book_units_used * f.book_rate_per_unit),
    )
    if f.tax_assets or f.tax_opening_wdv:
        wdv = f.tax_opening_wdv - money(f.tax_opening_wdv * f.tax_block_rate)
        depreciation = {}
        for asset in f.tax_assets:
            if (
                asset.machine in depreciation
                or not ledger.books.start <= asset.put_to_use <= end
            ):
                raise ValueError("Invalid tax block addition")
            days = (end - asset.put_to_use).days + 1
            charge = money(asset.cost * f.tax_block_rate / (1 if days >= 180 else 2))
            depreciation[asset.machine] = charge
            wdv += asset.cost - charge
        ledger.notes.update(tax_depreciation=depreciation, tax_closing_wdv=wdv)


def maturities(ledger: Ledger, account, schedule):
    cutoff = months(ledger.books.period_end, 12)
    due = sum((value for day, value in schedule if day <= cutoff), ZERO)
    if due and due > -ledger.net[account]:
        raise ValueError("Maturities exceed principal")
    ledger.transfer(
        "Principal due within twelve months", account, "Current maturities", due
    )


def company(ledger: Ledger):
    f, end = ledger.books.facts, ledger.books.period_end
    changes = [
        p
        for v in ledger.books.vouchers
        for p in v.lines
        if p.account.casefold() == "share capital"
    ]
    if (
        any(p.dr for p in changes)
        or sum(p.cr for p in changes) > f.approved_share_issue
    ):
        raise ValueError("FROZEN_SHARE_CAPITAL")
    maturities(
        ledger, "Non-current borrowing", ((x.due, x.amount) for x in f.repayments)
    )
    if f.schedule_ii_depreciation is not None:
        ledger.transfer(
            "Schedule II annual depreciation",
            "Depreciation",
            "Accumulated depreciation",
            f.schedule_ii_depreciation - ledger.net["Depreciation"],
        )
    if f.invoices:
        buckets = dict.fromkeys(
            ("not_due", "under_six_months", "six_months_to_one_year"), ZERO
        )
        for item in f.invoices:
            key = next(
                (
                    label
                    for n, label in [
                        (0, "not_due"),
                        (6, "under_six_months"),
                        (12, "six_months_to_one_year"),
                        (24, "one_to_two_years"),
                        (36, "two_to_three_years"),
                    ]
                    if item.due > months(end, -n)
                ),
                "over_three_years",
            )
            buckets[key] = buckets.get(key, ZERO) + item.amount
        ledger.notes["undisputed_good_ageing"] = buckets
    if f.enacted_tax_rate is not None:
        # Compare the Schedule II carrying
        # amount with the tax block, and deduct provisions allowed on payment.
        tax = ledger.notes.get("tax_closing_wdv", f.closing_tax_wdv)
        difference = ledger.net["Warranty provision"]
        if tax is not None:
            book = f.book_carrying_value
            if book is None:
                book = ledger.net["Plant"] + ledger.net["Accumulated depreciation"]
            difference += book - tax
        deferred = money(difference * f.enacted_tax_rate)
        if deferred > 0:
            ledger.transfer(
                "AS22 taxable difference",
                "Deferred tax expense",
                "Non-current DTL",
                deferred,
            )
        elif deferred < 0 and f.recovery_evidence:
            ledger.transfer(
                "AS22 recoverable difference",
                "Non-current DTA",
                "Deferred tax benefit",
                -deferred,
            )


def current_account(ledger):
    if ledger.books.facts.working_partner_current:
        return ledger.books.facts.working_partner_current
    names = [
        k.removesuffix(" capital") + " current"
        for k in ledger.net
        if k.startswith("Partner ") and k.endswith(" capital")
    ]
    if len(names) != 1:
        raise ValueError("Specify working partner current account")
    return names[0]


def partners(ledger: Ledger):
    f = ledger.books.facts
    # Section 194T applies to each partner's aggregate, including capital credits.
    gross = defaultdict(D)
    withheld = defaultdict(D)
    for v in ledger.books.vouchers:
        pay = sum(
            (
                p.dr - p.cr
                for p in v.lines
                if p.account
                in {
                    "Partner interest",
                    "Partner remuneration",
                    "Partner commission",
                    "Partner salary",
                    "Partner bonus",
                }
            ),
            ZERO,
        )
        if not pay:
            # A separate withholding voucher may already settle part of the tax.
            tax = sum(
                (p.cr - p.dr for p in v.lines if p.account == "TDS payable"), ZERO
            )
            debits = [
                p
                for p in v.lines
                if p.dr
                and p.account.startswith("Partner ")
                and p.account.endswith(" current")
            ]
            if tax and sum(p.dr for p in debits) == tax:
                for line in debits:
                    withheld[line.account] += line.dr
            continue
        credits = [
            p
            for p in v.lines
            if p.cr
            and p.account.startswith("Partner ")
            and p.account.endswith((" capital", " current"))
        ]
        tax = sum((p.cr for p in v.lines if p.account == "TDS payable"), ZERO)
        if len(credits) > 1 and not v.partner_account:
            if tax or sum(p.cr for p in credits) != pay:
                raise ValueError("Split partner payments by recipient")
            for p in credits:
                gross[
                    p.account.removesuffix(" capital").removesuffix(" current")
                    + " current"
                ] += p.cr
        else:
            account = v.partner_account or (
                credits[0].account if credits else current_account(ledger)
            )
            if account.endswith(" capital"):
                account = account.removesuffix(" capital") + " current"
            gross[account] += pay
            withheld[account] += tax
    if f.deed_rate is not None:
        if f.capital_held_all_year is None:
            raise ValueError("Supply capital held for interest")
        allowed = money(f.capital_held_all_year * min(f.deed_rate, D("0.12")))
        booked = ledger.net["Partner interest"]
        if booked != money(f.capital_held_all_year * f.deed_rate):
            raise ValueError("Interest does not reconcile to deed")
        ledger.notes.update(tax_deduction=allowed, add_back=booked - allowed)
    # Section 40(b) / 35(e). Supply book profit for a ceiling-based deed.
    accrual = ZERO
    recipient = None
    profit = f.book_profit_before_remuneration
    if profit is not None:
        ceiling = money(
            max(D(300000), min(profit, 600000) * D("0.90"))
            + max(ZERO, profit - 600000) * D("0.60")
        )
        booked = ledger.net["Partner remuneration"]
        if f.deed and "statutory ceiling" in f.deed.casefold():
            recipient = current_account(ledger)
            accrual = max(ZERO, ceiling - booked)
            gross[recipient] += accrual
        ledger.notes["deductible"] = min(booked + accrual, ceiling)
        ledger.notes["remuneration_add_back"] = max(ZERO, booked - ceiling)
    total = ZERO
    for account, amount in gross.items():
        due = money(amount * D("0.10")) if amount > 20000 else ZERO
        total += due
        tax = max(ZERO, due - withheld[account])
        if account == recipient and accrual:
            ledger.journal(
                "Working partner deed ceiling and section 194T",
                **{
                    "Partner remuneration": accrual,
                    account: tax - accrual,
                    "TDS payable": -tax,
                },
            )
        else:
            ledger.transfer(
                "Section 194T cumulative withholding", account, "TDS payable", tax
            )
    ledger.notes["tds"] = total
    if ledger.books.entity == "llp":
        actual = -ledger.net["Partner contributions"]
        if (
            f.confirmed_actual_contribution is not None
            and actual != f.confirmed_actual_contribution
        ):
            raise ValueError("ACTUAL_CONTRIBUTION_MISMATCH")
        ledger.notes["actual"] = actual
        if f.agreed_contribution is not None:
            ledger.notes.update(
                agreed=f.agreed_contribution,
                uncalled=max(ZERO, f.agreed_contribution - actual),
            )
        maturities(ledger, "Term loan", ((x.due, x.principal) for x in f.instalments))
        if f.agreed_distribution is not None:
            pnl = {
                k: -v
                for k, v in ledger.net.items()
                if k.endswith((" income", " expense", " revenue"))
                or k
                in {
                    "Rent",
                    "Partner remuneration",
                    "Partner interest",
                    "Partner commission",
                }
            }
            surplus = sum(pnl.values(), ZERO)
            if f.agreed_distribution > surplus:
                raise ValueError("Distribution exceeds surplus")
            ledger.journal(
                "Allocate LLP surplus",
                **pnl,
                **{
                    "Partner current": -f.agreed_distribution,
                    "Undistributed surplus": f.agreed_distribution - surplus,
                },
            )
    ledger.notes["partner_grid"] = {
        name: -value
        for name, value in ledger.net.items()
        if name.startswith("Partner ")
        and name.endswith((" capital", " current", " contributions"))
    }


def funds(ledger: Ledger):
    f = ledger.books.facts
    for v in ledger.books.vouchers:
        for p in v.lines:
            if p.dr and p.account.casefold().startswith(("restricted ", "corpus ")):
                raise ValueError("RESTRICTED_FUND_PURPOSE")
    if f.counsel_best_estimate is not None:
        ledger.transfer(
            "AS29 best estimate",
            "Legal expense",
            "Legal provision",
            f.counsel_best_estimate + ledger.net["Legal provision"],
        )
        ledger.notes["legal_provision"] = -ledger.net["Legal provision"]
    ledger.notes["prior_period_disclosure"] = sum(
        (v for k, v in ledger.net.items() if k.startswith("Prior-period ")), ZERO
    )
    general = {}
    for name, value in list(ledger.net.items()):
        if name.endswith(" expense"):
            fund = "Restricted " + name.removesuffix(" expense").lower() + " fund"
            if fund in ledger.net:
                if value > -ledger.net[fund]:
                    raise ValueError("RESTRICTED_FUND_PURPOSE")
                ledger.transfer(
                    "Release matching grant", fund, "Restricted grant income", value
                )
                continue
        if name.endswith((" expense", " income")) and name != "Restricted grant income":
            general[name] = -value
    ledger.journal(
        "Close unrestricted activity",
        **general,
        **{"General fund": -sum(general.values(), ZERO)},
    )
    ledger.notes["funds"] = {
        k: -v for k, v in ledger.net.items() if k.endswith(" fund")
    }


def close_books(books: Books) -> ClosedBooks:
    with localcontext() as ctx:
        ctx.prec = 80
        ledger = Ledger(books)
        assets(ledger)
        if "AS18" in books.as_hooks:
            disclosures = []
            for voucher in books.vouchers:
                relationship = voucher.related_party
                if (
                    not relationship
                    and "partner-controlled" in voucher.purpose.casefold()
                ):
                    relationship = "Enterprise controlled by designated partner"
                if relationship:
                    for line in voucher.lines:
                        if line.dr:
                            disclosures.append(
                                dict(
                                    relationship=relationship,
                                    transaction=line.account,
                                    expense=line.dr,
                                    outstanding=-ledger.net[line.account + " payable"],
                                )
                            )
            ledger.notes["related_parties"] = tuple(disclosures)
        match books.entity:
            case "proprietorship":
                ledger.transfer(
                    "Close drawings",
                    "Owner capital",
                    "Drawings",
                    ledger.net["Drawings"],
                )
            case "partnership" | "llp":
                partners(ledger)
            case "company_sch3_div1":
                company(ledger)
            case "npo_trust":
                funds(ledger)
        return ClosedBooks(
            books=books,
            balances=ledger.balances(),
            closing_entries=ledger.entries,
            disclosures=ledger.notes,
        )
