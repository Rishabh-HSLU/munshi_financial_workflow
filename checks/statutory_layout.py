"""Common geometric and monetary assertions for PDF words and spreadsheet cells."""

from dataclasses import dataclass
from decimal import Decimal
import re

from checks.statutory_cases import CAPITAL, CURRENT, DEP, DRAWINGS, PLANT, PURCHASES, SALES


def require(condition, remedy):
    if not condition:
        raise ValueError(remedy)


@dataclass(frozen=True)
class Item:
    text: str
    x: float
    y: float
    right: float
    bottom: float


def line(row):
    return " ".join(item.text for item in row)


NUMBER = re.compile(r"^\(?-?\d[\d,]*(?:\.\d+)?\)?$")


def money(item):
    if NUMBER.fullmatch(item.text):
        return Decimal(item.text.replace(",", "").replace("(", "-").replace(")", ""))
    return None


def numbers(row, amount):
    return [item for item in row if money(item) == amount]


def verify_balance(rows, case, horizontal):
    profit = case.display(case.profit)
    require(
        any(
            re.search(r"net (?:profit|surplus)|profit (?:for|after)|profit.*transferred", line(row), re.I)
            and numbers(row, profit)
            for row in rows
        ),
        f"Show the reconciled net profit of {profit} in the exported statements.",
    )
    amount = case.display(case.assets)
    liabilities = r"total\s+(?:(?:equity|capital)\s+(?:and|&)\s+)?liabilities"
    assets = r"total\s+assets"
    marked = []
    for pattern in (liabilities, assets):
        hits = [row for row in rows if re.search(pattern, line(row), re.I) and numbers(row, amount)]
        require(hits, f"Label both Balance Sheet totals and reconcile each to {amount}.")
        marked.append(hits[0])
    require(
        (marked[0] is marked[1]) == horizontal,
        "Place both Balance Sheet totals on one horizontal row or separate vertical rows as selected.",
    )
    if horizontal:
        row = marked[0]
        amounts = numbers(row, amount)
        require(
            len(amounts) == 2
            and re.search(liabilities + ".*" + assets, line(row), re.I)
            and re.search(assets, line([item for item in row if item.x > amounts[0].x]), re.I),
            "Align liabilities and their total on the left and assets and their total on the right.",
        )
    return marked


def verify_tshape(rows, case, formula_cells=None):
    # Each account must have its own two sides. A To/By legend alone cannot pass.
    for title, debit, credit in [
        (r"trading\s+(?:account|a/c)", PURCHASES, SALES),
        (r"(?:profit\s*(?:and|&)\s*loss|p\s*&\s*l)\s*(?:account|a/c|statement)?", DEP, SALES - PURCHASES),
    ]:
        starts = [i for i, row in enumerate(rows) if re.search(title, line(row), re.I)]
        matched = False
        for start in starts:
            region = []
            for row in rows[start + 1 :]:
                if re.search(
                    r"trading account|profit and loss account|balance sheet|notes to accounts",
                    line(row),
                    re.I,
                ):
                    break
                region.append(row)
            left = [
                cell.x
                for row in region
                for cell in row
                if re.match(r"^To\b", cell.text, re.I) and any(cell.x < n.x for n in numbers(row, debit))
            ]
            right = [
                cell.x
                for row in region
                for cell in row
                if re.match(r"^By\b", cell.text, re.I) and any(cell.x < n.x for n in numbers(row, credit))
            ]
            if left and right:
                matched |= any(
                    n.right <= min(right)
                    for row in region
                    if any(re.match(r"^To\b", c.text, re.I) for c in row)
                    for n in numbers(row, debit)
                ) and max(left) < min(right)
        require(matched, f"Give {title} separate To/By sides carrying {debit} and {credit}.")

    # Match each component to its own inner column and its calculated outer total.
    cap = CAPITAL + (CURRENT if case.entity == "partnership" else 0)
    for components, total in [
        ([(r"capital", cap), (r"add\s*:", case.profit), (r"less\s*:", DRAWINGS)], case.capital),
        ([(r"plant|machinery", PLANT), (r"less\s*:", DEP)], PLANT - DEP),
    ]:
        positions = [
            i
            for i, row in enumerate(rows)
            if re.search(components[0][0], line(row), re.I) and numbers(row, components[0][1])
        ]
        ok = False
        for start in positions:
            cursor = start
            inner = numbers(rows[start], components[0][1])[0].x
            for label, amount in components[1:]:
                candidates = [
                    i
                    for i in range(cursor + 1, min(start + 12, len(rows)))
                    if re.search(label, line(rows[i]), re.I)
                    and any(
                        abs(n.right - numbers(rows[start], components[0][1])[0].right) < 2
                        for n in numbers(rows[i], amount)
                    )
                ]
                if not candidates:
                    break
                cursor = candidates[0]
            else:
                ok |= any(
                    n.x > inner and n.x >= numbers(rows[start], components[0][1])[0].right
                    and (formula_cells is None or id(n) in formula_cells)
                    for row in rows[cursor : cursor + 4]
                    for n in numbers(row, total)
                )
        require(
            ok,
            f"Roll up the {components[0][0]} inner column to {total} outside it. Use a live formula in Excel.",
        )


def verify_movement(rows, case):
    start = next(
        (i for i, r in enumerate(rows) if re.search(r"partner[s'’]*\s+movement", line(r), re.I)), None
    )
    require(start is not None, "Add a numbered Partner Movement Note.")
    note = []
    for row in rows[start + 1 :]:
        if re.match(r"^(?:working )?note\s+(?:no\.?\s*)?\d+\s*[-.:]", line(row), re.I):
            break
        note.append(row)
    text = " ".join(line(r) for r in note)
    require(
        all(owner in text for owner in case.body["partners"]), "Identify both partners in the movement note."
    )
    require(
        re.search(r"opening|beginning", text, re.I) and re.search(r"closing|end of", text, re.I),
        "Label opening and closing balances in the Partner Movement Note.",
    )
    # Accept separate contribution/current columns or a combined movement per partner.
    opening = (CAPITAL / 2 - 250, CURRENT / 2 - 50)
    closing = (CAPITAL / 2, (CURRENT + case.profit) / 2)
    for amounts in (opening, closing):
        amounts = [case.display(n) for n in amounts]
        require(
            all(any(numbers(row, n) for row in note) for n in amounts)
            or any(numbers(row, sum(amounts)) for row in note),
            f"Reconcile each partner's movement from {opening} to {closing}.",
        )


def verify_statutory_text(text, case):
    require(not re.search(r"\b\d{4}-\d{2}-\d{2}\b", text), "Replace ISO dates in statements with Indian statutory dates.")
    for pattern in (r"balance sheet\s+as at\s+31st march,?\s+2026", r"for the year ended\s+31st march,?\s+2026"):
        require(re.search(pattern, text, re.I), f"Include statutory date heading matching {pattern!r}.")
    require(not re.search(r"(?im)^\s*general\s*$", text), "Do not print internal General wrapper labels.")
    if not any("previous_year_debit" in row or "previous_year_credit" in row for row in case.body["trial_balance"]["lines"]):
        require(not re.search(r"\b(?:previous|prior)\s+year\b|\b2025\b", text, re.I), "Omit the absent prior-year column.")
    if case.entity == "npo":
        for pattern in (r"capital fund", r"earmarked funds", r"income\s*(?:and|&)\s*expenditure", r"working note", r"trustee|committee", r"auditor|chartered accountant"):
            require(re.search(pattern, text, re.I), f"Include NPO disclosure matching {pattern!r}.")


def verify_npo(rows, case, formula_cells=None):
    """Check the actual capital roll-up and earmarked balance, not isolated keywords."""
    text = "\n".join(line(row) for row in rows)
    require(re.search(r"income\s*(?:and|&)\s*expenditure\s*(?:account|a/c)", text, re.I),
            "Provide an Income & Expenditure Account.")
    require(re.search(r"working\s+notes?", text, re.I), "Provide Working Notes.")
    require(re.search(r"trustees?|committee", text, re.I) and
            re.search(r"auditors?|chartered accountants?|\bCA\b", text, re.I),
            "Provide trustee or committee and auditor or CA sign-off.")
    earmarked = case.display(Decimal("3200.45"))
    require(any(re.search(r"earmarked\s+funds?", line(row), re.I) and numbers(row, earmarked)
                for row in rows), "Show the reconciled Earmarked Funds balance.")
    opening = case.display(CAPITAL)
    surplus = case.display(abs(case.profit))
    closing = case.display(CAPITAL + case.profit)
    direction = r"add\s*:\s*(?:net\s+)?surplus" if case.profit >= 0 else r"less\s*:\s*(?:net\s+)?deficit"
    for start, row in enumerate(rows):
        if not (re.search(r"capital\s+fund", line(row), re.I) and numbers(row, opening)):
            continue
        for next_row in rows[start + 1:start + 12]:
            if re.search(direction, line(next_row), re.I) and numbers(next_row, surplus):
                if any(numbers(end, closing) and (formula_cells is None or
                       any(id(n) in formula_cells for n in numbers(end, closing)))
                       for end in rows[start + 1:start + 16]):
                    return
    require(False, f"Roll Capital Fund opening {opening} and surplus/deficit {surplus} into {closing} using a live Excel formula.")

# Identify printed columns by their captions, independently of their styling.
CAPTION = re.compile(
    r"Equity and Liabilities|Debit / To|Credit / By|Rounded (?:subtotal|children)|"
    r"Current year|Previous year|Working Note|Particulars|Description|Liabilities|"
    r"Assets|Amount|Inner|CY|PY|Note|Code|Subtotal|Period|Difference|20\d\d", re.I
)
GRAND = re.compile(r"\b(?:grand total|total (?:(?:(?:equity|capital) (?:and|&) )?liabilities|assets))\b", re.I)


def table_header(text):
    return bool(re.match(r"^(?:Particulars|Description|(?:Equity and )?Liabilities|Debit|Code)\b", text, re.I)
                and re.search(r"\b(?:Amount|CY|Inner|year|20\d\d|Difference)\b", text, re.I))
