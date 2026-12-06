"""Balanced, generated inputs and independent expected values for the craft gates."""

from dataclasses import dataclass
from decimal import Decimal as D
from random import Random
from uuid import UUID

ENTITIES = ("company_schedule_iii", "llp", "partnership", "proprietorship", "npo")
LONG = "Regional equipment maintenance and calibration services for the distribution facility"
CAPITAL = D("23456789.12")
CURRENT = D("12345.68")
SALES = D("345678.92")
PURCHASES = D("123456.78")
DEP = D("1200.12")
DRAWINGS = D("2100.22")
REMUNERATION = D("4500.12")
PLANT = D("75000.48")
LOSS = D("567890.54")


@dataclass
class Case:
    entity: str
    body: dict
    names: list[str]
    profit: D
    assets: D
    capital: D
    scale: D

    def display(self, amount):
        return (amount / self.scale).quantize(D(".01"), rounding="ROUND_HALF_UP")


def make_case(entity, seed):
    rng = Random(seed)
    token = UUID(int=rng.getrandbits(128)).hex[:10]
    owners = ["Partner " + token[:5], "Partner " + token[5:]]
    rows, mappings, names = [], {}, []
    scale = D(100 if entity == "company_schedule_iii" else 1)

    def add(name, head, debit, group="General", contra=False):
        rows.append(
            dict(
                account_name=name,
                current_year_debit=str(max(debit, 0) * scale),
                current_year_credit=str(max(-debit, 0) * scale),
                source_doc_id=token,
                timestamp="2026-03-31T12:00:00+05:30",
            )
        )
        mappings[name] = dict(head=head, sub_head=group, is_contra=contra)

    add("Sales", "Revenue", -SALES, "Trading")
    add("Purchases", "Expenses", PURCHASES, "Trading")
    add("Depreciation expense", "Expenses", DEP)
    add("Plant and machinery", "Property, plant and equipment", PLANT)
    add("Accumulated depreciation", "Property, plant and equipment", -DEP, contra=True)
    add("Trade creditors", "Trade payables", -D("12000.16"))
    for idx in range(84):
        name = f"{LONG} {token} branch {idx:03}"
        names.append(name)
        add(name, "Trade receivables", D("123.45") + idx, "Regional accounts")

    profit = SALES - PURCHASES - DEP
    capital = CAPITAL + profit
    body = {}
    if entity == "company_schedule_iii":
        add("Equity share capital", "Share capital", -CAPITAL)
        add("Accumulated losses", "Reserves and surplus", LOSS)
        capital -= LOSS
    elif entity == "proprietorship":
        add("Proprietor's capital", "Proprietor's capital", -CAPITAL)
        add("Proprietor's drawings", "Proprietor's drawings", DRAWINGS)
        capital -= DRAWINGS
    elif entity == "npo":
        add("Capital fund opening", "Capital fund", -CAPITAL)
        add("Earmarked funds", "Earmarked funds", -D("3200.45"))
        capital += D("3200.45")
    else:
        llp = entity == "llp"
        for owner in owners:
            head = "Contribution" if llp else "Partners' capital accounts"
            cue = "Designated partner contribution" if llp else "Partner capital"
            add(f"{cue} - {owner}", head, -CAPITAL / 2, owner)
            add(
                f"Partner current account - {owner}",
                "Current Account" if llp else "Partners' current accounts",
                -CURRENT / 2,
                owner,
            )
        if llp:
            add("Partners' remuneration", "Expenses", REMUNERATION, "Partners' remuneration")
            profit -= REMUNERATION
            capital += CURRENT - REMUNERATION
        else:
            add("Partner drawings", "Partners' drawings", DRAWINGS, owners[0])
            capital += CURRENT - DRAWINGS
        body["partners"] = {owner: {"ratio_percent": "50"} for owner in owners}

    bank = sum(D(r["current_year_credit"]) - D(r["current_year_debit"]) for r in rows)
    add("Bank", "Cash and cash equivalents", bank / scale)
    if entity == "llp":
        # Prior close establishes two independent opening balances in the movement note.
        for row in rows:
            head = mappings[row["account_name"]]["head"]
            opening = {"Contribution": CAPITAL / 2 - 250, "Current Account": CURRENT / 2 - 50}.get(head, 0)
            row["previous_year_credit"] = str(opening)
            row["previous_year_debit"] = str(CAPITAL + CURRENT - 600 if row["account_name"] == "Bank" else 0)
    rng.shuffle(rows)
    body.update(
        trial_balance=dict(
            header=dict(
                entity_name=token, financial_year_start="2025-04-01", financial_year_end="2026-03-31"
            ),
            lines=rows,
        ),
        mappings=mappings,
    )
    return Case(
        entity, body, names, profit * scale, (capital + D("12000.16")) * scale, capital * scale, scale
    )
