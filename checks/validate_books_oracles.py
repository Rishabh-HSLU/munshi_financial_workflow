"""Verify the independent opening, journal, and closing controls for Stage 00-A."""

from collections import Counter, defaultdict
from decimal import Decimal, localcontext
import json
from pathlib import Path
import re

FIXTURES = Path(__file__).resolve().parents[1] / "tests/fixtures/books"
ENTITIES = {"proprietorship", "partnership", "llp", "company_sch3_div1", "npo_trust"}
HOOKS = {"AS10", "Ageing", "AS2", "AS9", "AS22", "AS5", "AS18", "AS29"}


def reject_number(token):
    raise ValueError(f"Use an exact decimal string for {token}")


def postings(rows, label):
    if not isinstance(rows, list) or not rows:
        raise ValueError(f"{label}: supply posting lines")
    balances = defaultdict(Decimal)
    for row in rows:
        account = row["account"]
        if not isinstance(account, str) or not account.strip():
            raise ValueError(f"{label}: supply an account")
        amounts = [row[key] for key in ("dr", "cr")]
        if any(not isinstance(s, str) or not re.fullmatch(r"(?:0|[1-9][0-9]*)\.[0-9]{2}", s)
               for s in amounts):
            raise ValueError(f"{label}: use nonnegative two-place decimal strings")
        dr, cr = map(Decimal, amounts)
        if bool(dr) == bool(cr):
            raise ValueError(f"{label}: enter a positive amount on one side")
        if label in {"opening_balances", "expected_tb"} and account in balances:
            raise ValueError(f"{label}: supply one balance per account")
        balances[account] += dr - cr
    drift = sum(balances.values(), Decimal("0.00"))
    if drift:
        raise ValueError(f"{label}: Dr minus Cr is {drift}")
    return balances


def validate(directory=FIXTURES):
    counts = Counter()
    hooks = set()
    files = sorted(directory.rglob("*.json"))
    if len(files) != 25:
        raise ValueError(f"Expected 25 fixtures, found {len(files)}")
    for path in files:
        try:
            case = json.loads(path.read_text(), parse_float=reject_number, parse_constant=reject_number)
            entity, outcome = case["entity"], case["outcome"]
            counts[entity, outcome] += 1
            if outcome == "REJECT_ERROR":
                if not case["expected_error"] or "expected_tb" in case:
                    raise ValueError("Supply an expected error for rejected input")
                continue
            hooks.update(case["as_hooks"])
            if not case["vouchers"]:
                raise ValueError("Supply at least one voucher")
            # A coefficient cannot exceed the digits in the file; summation needs
            # at most as many extra digits as the number of digits in its size.
            size = path.stat().st_size
            with localcontext() as ctx:
                ctx.prec = size + len(str(size))
                balances = postings(case["opening_balances"], "opening_balances")
                for voucher in [*case["vouchers"], *case.get("expected_closing_entries", [])]:
                    for account, net in postings(voucher["lines"], voucher["purpose"]).items():
                        balances[account] += net
                expected = postings(case["expected_tb"], "expected_tb")
                if {a: n for a, n in balances.items() if n} != expected:
                    raise ValueError("Account balances differ from expected_tb")
        except (ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{path.name}: {exc}") from exc
    required = {(entity, outcome): n for entity in ENTITIES
                for outcome, n in [("VALID_TB", 4), ("REJECT_ERROR", 1)]}
    if counts != required:
        raise ValueError(f"Expected four valid and one reject per entity, found {counts}")
    if hooks != HOOKS:
        raise ValueError(f"Check AS hook coverage: {sorted(hooks ^ HOOKS)}")


if __name__ == "__main__":
    try:
        validate()
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    print("Books oracles: 25 cases, 5 per entity, 20 valid, 5 rejects, 8 hooks, Dr/Cr drift 0.00")
