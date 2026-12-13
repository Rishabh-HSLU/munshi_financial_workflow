"""Stage 00-A inputs. Monetary amounts are exact rupees with at most two decimals."""

from datetime import date as Date
from decimal import Decimal
from typing import Annotated, Literal, Self

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

ZERO = Decimal("0.00")


def exact(value):
    if not isinstance(value, (str, Decimal)):
        raise ValueError("Supply a decimal string or Decimal")
    return value


Number = Annotated[
    Decimal,
    BeforeValidator(exact),
    Field(max_digits=24, decimal_places=10, allow_inf_nan=False),
]
Amount = Annotated[
    Decimal,
    BeforeValidator(exact),
    Field(max_digits=32, decimal_places=2, allow_inf_nan=False),
]
Money = Annotated[Amount, Field(ge=0)]
Rate = Annotated[Number, Field(ge=0, le=1)]
Text = Annotated[str, Field(min_length=1)]
Entity = Literal[
    "proprietorship", "partnership", "llp", "company_sch3_div1", "npo_trust"
]
Hook = Literal["AS2", "AS5", "AS9", "AS10", "AS18", "AS22", "AS29", "Ageing"]


class Input(BaseModel):
    model_config = ConfigDict(frozen=True, str_strip_whitespace=True, extra="forbid")


class Posting(Input):
    account: Text
    dr: Money = ZERO
    cr: Money = ZERO

    @model_validator(mode="after")
    def single_side(self) -> Self:
        if bool(self.dr) == bool(self.cr):
            raise ValueError("Supply exactly one positive side")
        return self


class Voucher(Input):
    date: Date
    purpose: Text
    lines: tuple[Posting, ...] = Field(min_length=1)
    partner_account: Text | None = None
    related_party: Text | None = None


class Due(Input):
    due: Date
    amount: Money


class Instalment(Input):
    due: Date
    principal: Money


class Asset(Input):
    machine: Text
    put_to_use: Date
    cost: Money


class ClosingInputs(Input):
    period_start: Date | None = None
    estimated_sale_price: Money | None = None
    selling_cost: Money = ZERO
    service_date: Date | None = None
    book_units_used: Money = ZERO
    book_rate_per_unit: Money = ZERO
    tax_block_rate: Rate = ZERO
    tax_opening_wdv: Money = ZERO
    tax_assets: tuple[Asset, ...] = ()
    schedule_ii_depreciation: Money | None = None
    closing_tax_wdv: Money | None = None
    book_carrying_value: Money | None = None
    enacted_tax_rate: Rate | None = None
    recovery_evidence: Text | None = None
    invoices: tuple[Due, ...] = ()
    repayments: tuple[Due, ...] = ()
    instalments: tuple[Instalment, ...] = ()
    approved_share_issue: Money = ZERO
    deed_rate: Rate | None = None
    capital_held_all_year: Money | None = None
    deed: Text | None = None
    book_profit_before_remuneration: Amount | None = None
    working_partner_current: Text | None = None
    agreed_contribution: Money | None = None
    confirmed_actual_contribution: Money | None = None
    agreed_distribution: Money | None = None
    donor_direction: Text | None = None
    restriction: Text | None = None
    counsel_best_estimate: Money | None = None


class Books(Input):
    entity: Entity
    period_end: Date
    opening_balances: tuple[Posting, ...]
    vouchers: tuple[Voucher, ...]
    as_hooks: tuple[Hook, ...] = ()
    facts: ClosingInputs = ClosingInputs()

    @property
    def start(self) -> Date:
        end = self.period_end
        return self.facts.period_start or Date(end.year - (end.month < 4), 4, 1)


class ClosedBooks(Input):
    books: Books
    balances: tuple[Posting, ...]
    closing_entries: tuple[Voucher, ...]
    disclosures: dict[str, object]
