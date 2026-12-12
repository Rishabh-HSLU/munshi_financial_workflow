"""Recover displaced Tally columns only with independent, exact page and turnover proofs."""

from dataclasses import dataclass
from decimal import Decimal
import re

from src.ingest.stage_b_hierarchy import resolve_hierarchy
from src.ingest.stage_b_solver import (
    ExtractedRow,
    StageBSolverError,
    _NormalizedRow,
    parse_decimal_cell,
    reject_opening_difference,
)


@dataclass
class _Amounts:
    opening: Decimal
    debit: Decimal
    credit: Decimal
    magnitude: Decimal
    displaced: bool

    @property
    def closing(self):
        return self.opening + self.debit - self.credit

    @property
    def vector(self):
        return self.opening, self.debit, self.credit, self.closing


def _amounts(cells):
    op, side, _ = parse_decimal_cell(cells[-4])
    dr, cr, cl = (parse_decimal_cell(x) for x in cells[-3:])
    if any(x[1] or x[0] < 0 for x in (dr, cr, cl)):
        raise StageBSolverError("Expected unsigned transaction columns and clipped closing tags")
    # An amount in the opening column without a Dr/Cr tag can be a
    # left-shifted debit. Accept only with exact horizontal and global proof.
    shifted = bool(op and not side)
    if shifted:
        if dr[0] or op < 0:
            raise StageBSolverError("Ambiguous opening side")
        return _Amounts(Decimal(0), op, cr[0], cl[0], True)
    return _Amounts(-op if side == "cr" else op, dr[0], cr[0], cl[0], False)


def _align(body, brought):
    """Align independently serialized labels and amounts within one page."""
    names, amounts = [], []
    for cells in body:
        if len(cells) == 5 and cells[0]:
            names.append(cells[0])
        if any(cells[-4:]):
            amounts.append(_amounts(cells))
    if brought:
        names.insert(0, brought)
    if len(names) == len(amounts):
        return list(zip(names, amounts, strict=True))
    # A blank name column may follow a merged block of labels. Keep the
    # ambiguous block anonymous so only a proven enclosing group may post.
    if len(names) < len(amounts) and not brought and all(any(r[-4:]) for r in body):
        return [(r[0] if i == 0 else None, _amounts(r)) for i, r in enumerate(body)]
    raise StageBSolverError("Unaligned labels")


def _page_rows(body, brought):
    if (
        all(len(r) == 5 for r in body)
        and bool(brought) + sum(bool(r[0]) - bool(any(r[-4:])) for r in body) == 0
    ):
        return _align(body, brought)
    pairs = []
    block = []
    for cells in body:
        if len(cells) == 4:
            if block or not any(cells):
                raise StageBSolverError("Unexpected rowspan")
            pairs.append((None, _amounts(cells)))
            brought = None
        else:
            block.append(cells)
            balance = bool(brought) + sum(bool(r[0]) - bool(any(r[-4:])) for r in block)
            if not cells[0] and (
                balance == 0 or (balance < 0 and block[0][0] and all(any(r[-4:]) for r in block))
            ):
                pairs.extend(_align(block, brought))
                block, brought = [], None
    if block:
        pairs.extend(_align(block, brought))
    return pairs


def recover_columns(pages):
    """Return verified rows and the complete evidence, or defer to the regular parser."""
    if len(pages) < 2 or not any(len(r) == 5 and r[0] and not any(r[1:]) for _, raw in pages for r in raw):
        return None
    try:
        return _recover(pages)
    except StageBSolverError:
        return None


def _recover(pages):
    rows, carries, source = [], {}, []
    previous = None
    incorrect = set()
    for pos, (page, raw) in enumerate(pages):
        header = " ".join(" ".join(row) for row in raw[:3]).casefold()
        if not all(s in header for s in ("opening balance", "transactions", "closing balance")):
            return None
        if ("brought forward" in header) != bool(pos):
            return None
        start = next((i for i, r in enumerate(raw) if r == ["Debit", "Credit"]), None)
        if start is None or len(raw) <= start + 2:
            return None
        body, footer = raw[start + 1 : -1], raw[-1]
        if len(footer) != 5 or any(len(r) not in (4, 5) for r in body):
            return None
        for r in body:
            if len(r) == 5:
                reject_opening_difference(r[0])
                if re.search(
                    r"opening.*diff|diff.*opening|grand total|brought forward|carried over", r[0], re.I
                ):
                    return None
        brought = None
        if previous:
            bf = _amounts(body[0])
            if bf.vector != previous.vector or bf.magnitude != abs(bf.closing) or bf.displaced:
                return None
            # A clipped right edge must have the exact prefix and a complete
            # independent B/F on the following page. Never compare rounded sums.
            if previous.magnitude != bf.magnitude and not (
                previous.magnitude.as_tuple().exponent == -1
                and str(bf.magnitude).startswith(str(previous.magnitude))
            ):
                return None
            carries[pages[pos - 1][0]] = bf.vector
            brought = body.pop(0)[0]
        control = _amounts(footer)
        if control.displaced:
            return None
        if pos == len(pages) - 1:
            if footer[0].casefold() != "grand total" or control.opening or control.magnitude:
                return None
        elif footer[0].casefold() != "carried over":
            return None
        previous = control
        pairs = _page_rows(body, brought)
        for i, (name, a) in enumerate(pairs):
            if a.displaced and abs(a.closing) != a.magnitude:
                if i + 1 == len(pairs):
                    return None
                b = pairs[i + 1][1]
                if (
                    b.debit
                    or abs(a.closing - a.debit) != a.magnitude
                    or abs(b.closing + a.debit) != b.magnitude
                ):
                    return None
                b.debit, a.debit = a.debit, Decimal(0)
            if a.magnitude != abs(a.closing):
                incorrect.add(len(rows))
            rows.append(
                _NormalizedRow(
                    name or "",
                    page,
                    None,
                    False,
                    "ledger",
                    a.opening,
                    None,
                    a.debit,
                    a.credit,
                    max(a.closing, Decimal(0)),
                    max(-a.closing, Decimal(0)),
                    None,
                )
            )
            source.append((page, name, str(a.magnitude), str(a.closing)))
    result = resolve_hierarchy(
        rows, tx_gt=(control.debit, control.credit), carries=carries, displaced=True, damaged=incorrect
    )
    if not result:
        return None
    leaves, proof = result
    proof["source_columns"] = pages
    proof["aligned_closings"] = source
    return tuple(
        ExtractedRow(
            r.name,
            r.page_number,
            closing_dr=str(r.closing_dr),
            closing_cr=str(r.closing_cr),
        )
        for r in leaves
    ), proof
