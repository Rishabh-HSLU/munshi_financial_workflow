"""Six-form credit spread. All non-current assets are assumed tangible."""

from decimal import Decimal, ROUND_HALF_UP

from .models import (
    AnnualSpread,
    CMARequest,
    CMAYear,
    CreditRatios,
    CreditSpread,
    FundsFlow,
)

NAYAK_LIMIT = Decimal("50000000")


def rounded(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def ratio(numerator, denominator):
    return rounded(numerator / denominator) if denominator else None


def prove(year, name, drift):
    if drift:
        raise ValueError(f"{year} {name} out of balance by ₹{drift:.2f}")
    return rounded(drift)


def funds_flow(
    y: CMAYear, prior: AnnualSpread, pat: Decimal, nwc: Decimal
) -> FundsFlow:
    old = prior.inputs
    capital = y.capital - old.capital
    debt = y.term_debt - old.term_debt
    investment = (
        y.net_fixed_assets
        - old.net_fixed_assets
        + y.depreciation
        + y.other_long_term_assets
        - old.other_long_term_assets
    )
    # Independent of closing reserves. Unexplained movements fail the proof.
    accrual = pat + y.depreciation
    sources = max(accrual, 0) + max(capital, 0) + max(debt, 0) + max(-investment, 0)
    uses = (
        y.dividends
        + max(-accrual, 0)
        + max(-capital, 0)
        + max(-debt, 0)
        + max(investment, 0)
    )
    change = nwc - prior.nwc
    return FundsFlow(
        capital_change=capital,
        debt_change=debt,
        net_investment=investment,
        lt_sources=sources,
        lt_uses=uses,
        delta_nwc=change,
        funds_flow_drift=prove(y.year, "funds flow", sources - uses - change),
    )


def spread(request: CMARequest) -> CreditSpread:
    years = []
    for y in request.years:
        limits = y.limits
        ebitda = y.turnover - y.cost_of_sales - y.operating_expenses
        ebit = ebitda - y.depreciation
        pbt = ebit - y.interest
        pat = pbt - y.tax
        ca = y.cash + y.inventory + y.receivables + y.other_current_assets
        assets = ca + y.net_fixed_assets + y.other_long_term_assets
        ocl = y.payables + y.other_current_liabilities
        cl = ocl + y.bank_borrowings
        liabilities = cl + y.term_debt
        worth = y.capital + y.reserves
        proof = prove(y.year, "balance sheet", assets - liabilities - worth)
        nwc = ca - cl
        ratios = CreditRatios(
            current_ratio=ratio(ca, cl),
            tol_tnw=ratio(liabilities, worth),
            debt_equity=ratio(y.term_debt + y.bank_borrowings, worth),
            dscr=ratio(pat + y.depreciation + y.interest, y.principal_due + y.interest),
            iscr=ratio(ebit, y.interest),
            ebitda_pct=ratio(100 * ebitda, y.turnover),
            net_margin_pct=ratio(100 * pat, y.turnover),
        )
        years.append(
            AnnualSpread(
                inputs=y,
                total_limits=limits.working_capital + limits.term + limits.non_fund,
                ebitda=ebitda,
                ebit=ebit,
                pbt=pbt,
                pat=pat,
                current_assets=ca,
                assets=assets,
                ocl=ocl,
                current_liabilities=cl,
                liabilities=liabilities,
                net_worth=worth,
                bs_drift=proof,
                inventory_days=ratio(365 * y.inventory, y.cost_of_sales),
                receivable_days=ratio(365 * y.receivables, y.turnover),
                payable_days=ratio(365 * y.payables, y.cost_of_sales),
                nwc=nwc,
                nwc_margin=rounded(ca * Decimal("0.25")),
                tandon_ii=rounded(ca * Decimal("0.75") - ocl),
                nayak=rounded(y.turnover * Decimal("0.20"))
                if request.msme and limits.working_capital <= NAYAK_LIMIT
                else None,
                ratios=ratios,
                funds_flow=funds_flow(y, years[-1], pat, nwc) if years else None,
            )
        )
    return CreditSpread(msme=request.msme, years=tuple(years))
