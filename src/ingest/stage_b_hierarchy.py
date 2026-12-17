"""Independent, fail-closed Tally hierarchy verification on exact, normalized values."""

from __future__ import annotations

from decimal import Decimal, ROUND_HALF_UP

from src.ingest.stage_b_solver import _NormalizedRow, _is_group_candidate

_ZERO = Decimal("0")
_Pair = tuple[Decimal, Decimal]
_Vector = tuple[Decimal, Decimal, Decimal, Decimal]


def _vector(row: _NormalizedRow) -> _Vector:
    return (row.opening_signed or _ZERO, row.tx_dr, row.tx_cr, row.closing_dr - row.closing_cr)


def _total(rows: list[_NormalizedRow]) -> _Vector:
    return (
        tuple(sum(column, _ZERO) for column in zip(*map(_vector, rows), strict=True)) if rows else (_ZERO,) * 4
    )


def _gross(rows: list[_NormalizedRow]) -> _Pair:
    return sum((r.closing_dr for r in rows), _ZERO), sum((r.closing_cr for r in rows), _ZERO)


def _whole_units(parent: _Vector, children: _Vector) -> bool:
    # Identify separately rounded detail. Never round the amount posted to the ledger.
    return all(
        a == b or a.to_integral_value(rounding=ROUND_HALF_UP) == b
        for a, b in zip(parent, children, strict=True)
    )


def resolve_hierarchy(
    rows: list[_NormalizedRow],
    *,
    printed_gt: _Pair | None = None,
    tx_gt: _Pair | None = None,
    displaced: bool = False,
    damaged: set[int] | None = None,
    carries: dict[int, tuple[Decimal, ...]] | None = None,
) -> tuple[list[_NormalizedRow], dict] | None:
    """Reconstruct contiguous subtotals. Return None without independent exact controls.

    The transaction GT is a control on turnover, never a substitute for a closing GT.
    A carry represents the running total of groups already started on or before that page.
    """
    if not (printed_gt or tx_gt) or any(
        gt and (gt[0] <= _ZERO or gt[0] != gt[1]) for gt in (printed_gt, tx_gt)
    ):
        return None
    if any(r.opening_unsigned_mag or r.closing_unsigned_mag for r in rows):
        return None
    if not displaced:
        rows = [r for r in rows if r.closing_dr or r.closing_cr or r.tx_dr or r.tx_cr or r.opening_signed]
    n = len(rows)
    values = [_vector(row) for row in rows]
    ends = list(range(1, n + 1))
    children: dict[int, list[int]] = {}
    rollup: dict[int, str] = {}
    exact_branches = 0
    for i in reversed(range(n)):
        parent = values[i]
        if not any(parent):
            continue
        frontier = []
        subtotal = (_ZERO,) * 4
        j = i + 1
        candidate = None
        while j < n:
            if (
                rows[i].indent_level is not None
                and rows[j].indent_level is not None
                and (rows[j].indent_level < rows[i].indent_level)
            ):
                break
            frontier.append(j)
            subtotal = tuple(a + b for a, b in zip(subtotal, values[j], strict=True))
            j = ends[j]
            if (
                displaced
                and len(frontier) >= 2
                and _is_group_candidate(rows[i])
                and all(parent[:3])
                and subtotal[0] == parent[0]
                and (subtotal[1] == parent[1] or subtotal[2] == parent[2])
                and subtotal != parent
            ):
                candidate = (j, frontier.copy(), "subtotal confirmed by page and transaction controls")
            if subtotal[1] > parent[1] or subtotal[2] > parent[2]:
                break
            if subtotal == parent:
                # Equal adjacent siblings can both be genuine ledgers. A
                # single child needs structural evidence of a parent, too.
                if len(frontier) == 1 and not _is_group_candidate(rows[i]) and not (
                    rows[i].indent_level is not None
                    and rows[frontier[0]].indent_level is not None
                    and rows[frontier[0]].indent_level > rows[i].indent_level
                ):
                    break
                candidate = (j, frontier, "")
                break
            if (
                not candidate
                and tx_gt
                and len(frontier) >= 2
                and _is_group_candidate(rows[i])
                and any(parent[1:3])
                and subtotal[1:3] == parent[1:3]
                and parent[0] + parent[1] - parent[2] == parent[3]
            ):
                if _whole_units(parent, subtotal):
                    candidate = (j, frontier.copy(), "rounded detail")
                elif (
                    carries
                    and all(parent[1:3])
                    and parent[0] - subtotal[0] == parent[3] - subtotal[3]
                    and rows[i].page_number in carries
                ):
                    candidate = (j, frontier.copy(), "group corroborated by turnover and carry")
        if candidate:
            end, members, reason = candidate
            ends[i] = end
            children[i] = members
            if reason:
                rollup[i] = reason
            elif len(members) >= 2:
                exact_branches += 1

    # A pair of matching amounts is not a hierarchy. Require independent group structure.
    if not exact_branches or (exact_branches == 1 and not any(_is_group_candidate(rows[i]) for i in children)):
        return None
    if tx_gt is None and not (carries or all(_is_group_candidate(rows[i]) for i in children)):
        return None
    roots = []
    i = 0
    while i < n:
        # An isolated ledger with a damaged closing has no independent
        # subtotal to corroborate its identity.
        if damaged and i in damaged and i not in children:
            return None
        roots.append(rows[i])
        i = ends[i]
    if printed_gt and _gross(roots) != printed_gt:
        return None
    if tx_gt and _total(roots) != (_ZERO, *tx_gt, _ZERO):
        return None
    for page, control in (carries or {}).items():
        started = [r for r in roots if r.page_number <= page]
        if (_gross(started) if len(control) == 2 else _total(started)) != control:
            return None

    if printed_gt:
        # A printed one-sided subtotal can net opposing children. Preserve both
        # sides of a split parent and only collapse the lowest netted subtree.
        for i, members in children.items():
            if _gross([rows[j] for j in members]) != _gross([rows[i]]):
                if rows[i].closing_dr and rows[i].closing_cr:
                    return None
                rollup[i] = "printed net of opposing children"

    if displaced:
        for i, row in enumerate(rows):
            if not row.name:
                ancestor = next((p for p in reversed(range(i)) if ends[p] > i and rows[p].name), None)
                if ancestor is None:
                    return None
                rollup[ancestor] = "merged labels under a proven group"
    entries, audit = [], []
    i = 0
    while i < n:
        if i in rollup:
            audit.append(
                {
                    "reason": rollup[i],
                    "parent": rows[i].name,
                    "children": [
                        (r.page_number, r.name, str(r.closing_dr), str(r.closing_cr))
                        for r in rows[i + 1 : ends[i]]
                        if r.closing_dr or r.closing_cr
                    ],
                }
            )
        if i not in children or i in rollup:
            entries.append(rows[i])
        i = ends[i] if i in rollup else i + 1
    if tx_gt and (
        _total(entries) != (_ZERO, *tx_gt, _ZERO)
        or any(op + dr - cr != cl for op, dr, cr, cl in map(_vector, entries))
    ):
        return None
    dr, cr = _gross(entries)
    if dr <= _ZERO or dr != cr or (printed_gt and (dr, cr) != printed_gt):
        return None
    if any(r.closing_dr and r.closing_cr for r in entries):
        return None
    return [r for r in entries if r.closing_dr or r.closing_cr], {
        "groups": len(children),
        "root_count": len(roots),
        "carries": len(carries or {}),
        "rolled_up": audit,
    }
