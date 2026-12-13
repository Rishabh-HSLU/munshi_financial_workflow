"""Annual rupee inputs. Send amounts as decimal strings or whole rupees."""

from decimal import Decimal
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    model_validator,
)


def exact(value):
    if type(value) not in (str, int, Decimal):
        raise ValueError("Use a decimal string or whole rupees")
    return value


Money = Annotated[
    Decimal,
    Field(max_digits=13, decimal_places=2, allow_inf_nan=False),
    BeforeValidator(exact),
]
Amount = Annotated[Money, Field(ge=0)]
Kind = Literal["Actual", "Estimated", "Projected"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CreditLimits(Record):
    working_capital: Amount
    term: Amount = Decimal(0)
    non_fund: Amount = Decimal(0)


class CMAYear(Record):
    year: int = Field(strict=True, ge=1900, le=9999)
    kind: Kind
    limits: CreditLimits
    turnover: Amount
    cost_of_sales: Amount
    operating_expenses: Amount
    depreciation: Amount
    interest: Amount
    tax: Money
    principal_due: Amount
    dividends: Amount = Decimal(0)
    cash: Amount
    inventory: Amount
    receivables: Amount
    other_current_assets: Amount
    net_fixed_assets: Amount
    other_long_term_assets: Amount = Decimal(0)
    payables: Amount
    other_current_liabilities: Amount
    bank_borrowings: Amount
    term_debt: Amount
    capital: Amount
    reserves: Money


class CMARequest(Record):
    msme: StrictBool
    years: tuple[CMAYear, ...] = Field(min_length=2, max_length=20)

    @model_validator(mode="after")
    def chronological(self):
        for prior, current in zip(self.years, self.years[1:], strict=False):
            if current.year != prior.year + 1 or current.kind < prior.kind:
                raise ValueError(
                    "Supply consecutive years in Actual, Estimated, Projected order"
                )
        return self


class CreditRatios(Record):
    current_ratio: Decimal | None
    tol_tnw: Decimal | None
    debt_equity: Decimal | None
    dscr: Decimal | None
    iscr: Decimal | None
    ebitda_pct: Decimal | None
    net_margin_pct: Decimal | None


class FundsFlow(Record):
    capital_change: Decimal
    debt_change: Decimal
    net_investment: Decimal
    lt_sources: Decimal
    lt_uses: Decimal
    delta_nwc: Decimal
    funds_flow_drift: Decimal


class AnnualSpread(Record):
    inputs: CMAYear
    total_limits: Decimal
    ebitda: Decimal
    ebit: Decimal
    pbt: Decimal
    pat: Decimal
    current_assets: Decimal
    assets: Decimal
    ocl: Decimal
    current_liabilities: Decimal
    liabilities: Decimal
    net_worth: Decimal
    bs_drift: Decimal
    inventory_days: Decimal | None
    receivable_days: Decimal | None
    payable_days: Decimal | None
    nwc: Decimal
    nwc_margin: Decimal
    tandon_ii: Decimal
    nayak: Decimal | None
    ratios: CreditRatios
    funds_flow: FundsFlow | None


class CreditSpread(Record):
    msme: bool
    years: tuple[AnnualSpread, ...]
