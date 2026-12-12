"""Independent numeric reread of coded ledgers with printed group summaries."""

from dataclasses import replace
from decimal import Decimal
import os
from pathlib import Path
import re
import subprocess

from src.ingest.stage_b_solver import StageBSolverError, parse_decimal_cell


def _read_lines(source, number):
    # Use a separate rasterizer and OCR engine. In particular, audit marks in
    # ruled cells can look like an extra digit to the table recognizer.
    rendered = subprocess.run(
        [
            "pdftoppm",
            "-singlefile",
            "-f",
            str(number),
            "-l",
            str(number),
            "-r",
            "180",
            "-gray",
            "-" if isinstance(source, bytes) else str(Path(source).resolve()),
        ],
        input=source if isinstance(source, bytes) else None,
        capture_output=True,
        timeout=20,
        check=True,
    )
    text = subprocess.run(
        ["tesseract", "stdin", "stdout", "--psm", "6"],
        input=rendered.stdout,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
        capture_output=True,
        timeout=30,
        check=True,
    )
    return text.stdout.decode("utf-8", errors="replace").splitlines()


def _number(raw):
    value, side, _ = parse_decimal_cell(raw)
    if side or value < 0:
        raise StageBSolverError("Expected unsigned amounts")
    return value


def _pair(cells):
    return tuple(_number(x) for x in cells[-2:])


def verify_coded_rows(source, page, tables):
    """Require exact group totals and two copies of the grand total, or leave OCR alone."""
    if not page.printed_grand_total or len(tables) != 2:
        return page
    try:
        return _verify(source, page, tables)
    except (StageBSolverError, OSError, subprocess.SubprocessError):
        return page


def _verify(source, page, tables):
    details, summary = [[[c[0] for c in r] for r in t] for t in tables]
    if len(summary) < 3 or not all(len(r) == 3 for r in summary):
        return page
    total = _pair(page.printed_grand_total)
    if total[0] <= 0 or total[0] != total[1] or not re.fullmatch(r"(grand\s*)?total", summary[-1][0], re.I):
        return page
    if _pair(summary[-1]) != total:
        return page
    groups = {r[0]: _pair(r) for r in summary[:-1] if r[0].isdigit() and r[0].endswith("0")}
    if len(groups) != len(summary) - 1 or tuple(map(sum, zip(*groups.values(), strict=True))) != total:
        return page
    codes = [(r[0], r[1]) for r in details if len(r) == 4 and r[0].isdigit() and not r[1].isdigit()]
    rows = list(page.rows)
    if (
        len(codes) != len(rows) - 1
        or rows[-1].row_kind != "grand_total"
        or len({code for code, _ in codes}) != len(codes)
    ):
        return page
    membership = {g: [] for g in groups}
    for i, (code, name) in enumerate(codes):
        match = [g for g in groups if len(g) == len(code) and code.startswith(g.rstrip("0"))]
        if len(match) != 1 or rows[i].account_name != " ".join(name.split()) or rows[i].row_kind != "ledger":
            return page
        membership[match[0]].append(i)

    lines = None
    changes = []
    for group, target in groups.items():
        members = membership[group]
        for side, field in enumerate(("closing_dr", "closing_cr")):
            amount = sum((_number(getattr(rows[i], field)) for i in members), Decimal(0))
            if amount == target[side]:
                continue
            if amount < target[side]:
                return page
            if lines is None:
                lines = _read_lines(source, page.page_number)
            for i in members:
                code, _ = codes[i]
                raw = getattr(rows[i], field)
                if not raw:
                    continue
                # The independent read must contain the exact same account
                # code and a single, fully printed amount with cents.
                matches = [line for line in lines if re.search(rf"(?<!\d){code}(?!\d)", line)]
                if len(matches) != 1:
                    continue
                values = re.findall(r"(?<![\d.,])\d[\d,]*\.\d{2}(?!\d)", matches[0])
                if len(values) != 1:
                    continue
                observed = values[0].replace(",", "")
                digits = raw.replace(",", "").strip()
                if len(digits) != len(observed) + 1 or digits[1:] != observed or not digits[0].isdigit():
                    continue
                amount += _number(observed) - _number(raw)
                rows[i] = replace(rows[i], **{field: observed})
                changes.append((code, field, raw, observed))
            if amount != target[side]:
                return page
    return replace(page, rows=tuple(rows), cell_rereads=tuple(changes))
