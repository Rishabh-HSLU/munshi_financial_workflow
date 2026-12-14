"""Run Munshi's full pipeline on every blind case before opening any sealed answer.

Default (live): auto-load ``.env``, then deterministic pre-mapping plus whatever
live AI provider ``src.ai`` resolves from the environment (``suggest_head_mappings``
-> gateway: ``AI_MODEL_F6``/``AI_MODEL`` and ``AI_BASE_URL[_F6]``/``AI_API_KEY[_F6]``;
no provider or model is hardcoded here). ``--offline`` keeps pytest fast and free:
deterministic fast-path only, no ``.env`` load, no AI call.
"""

import argparse
import json
import os
import re
import sys
from datetime import date
from decimal import Decimal, localcontext
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from src.ai.balance_sheet import _fast_path_suggestions, suggest_head_mappings
from src.books.bridge import to_trial_balance
from src.books.closing import close_books
from src.books.models import Books, Posting, Voucher
from src.engine.balance_sheet import compile_balance_sheet
from src.ingest.excel_trial_balance import read_excel_trial_balance

PACK = ROOT / "tests/fixtures/blind_benchmark"
OUTPUT = ROOT / "reports/blind_benchmark_scorecard.json"
ENTITIES = {"company": "company_schedule_iii", "npo_trust": "npo", "llp": "llp"}


def _load_dotenv(env_file=None):
    """Load Munshi's live AI config from the project ``.env`` (setdefault only).

    Mirrors ``src.api.main`` lifespan: existing environment wins (so CI/mock pins
    are never overridden), mock mode loads nothing, and only ``AI_*`` plus
    ``USD_TO_INR_RATE`` are taken from the file.
    """
    if os.getenv("AI_PROVIDER", "").strip().lower() == "mock":
        return
    path = ROOT / ".env" if env_file is None else Path(env_file)
    if path.is_file():
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip().removeprefix("export ").strip()
            value = value.strip().strip('"').strip("'")
            if key.startswith("AI_") or key == "USD_TO_INR_RATE":
                os.environ.setdefault(key, value)
    os.environ.setdefault("AI_USAGE_LEDGER", str(ROOT / "reports" / "ai_usage.jsonl"))


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


# The manifest mixes two schemas: Pack 1 (cases 01-06) uses
# company_name/financial_year/input_tb_file/sealed_answer_file, while
# Pack 2 (cases 07-16) uses entity_name/fy/input_file/answer_file.
def _case_name(case):
    return case.get("company_name") or case.get("entity_name")


def _case_year(case):
    return case.get("financial_year") or case.get("fy")


def _case_input(case):
    return case.get("input_tb_file") or case.get("input_file")


def _case_answer(case):
    return case.get("sealed_answer_file") or case.get("answer_file")


_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan", "feb", "mar", "apr", "may", "jun",
         "jul", "aug", "sep", "oct", "nov", "dec"),
        start=1,
    )
}


def _period(year_label):
    """Return ``(start, end)`` dates for both packs' year labels.

    ``FY 2024-25`` -> 2024-04-01..2025-03-31 (Pack-1 behaviour, unchanged).
    ``9M ended 31 Dec 2024 (Restated AS)`` -> 2024-04-01..2024-12-31.
    """
    explicit = re.search(r"(\d{1,2})\s+([A-Za-z]{3,9})\s+(\d{4})", year_label)
    if explicit and explicit.group(2)[:3].casefold() in _MONTHS:
        month = _MONTHS[explicit.group(2)[:3].casefold()]
        end = date(int(explicit.group(3)), month, int(explicit.group(1)))
        start_year = end.year if month >= 4 else end.year - 1
        return date(start_year, 4, 1), end
    match = re.search(r"(?:19|20)\d\d", year_label)
    if not match:
        raise ValueError(f"Cannot parse financial year: {year_label!r}")
    start_year = int(match.group())
    return date(start_year, 4, 1), date(start_year + 1, 3, 31)


def _file(pack, folder, relative):
    path = (pack / relative).resolve()
    if not path.is_relative_to(pack.resolve() / folder):
        raise ValueError(f"Expected file inside {folder}/")
    return path


def _postings(rows):
    return tuple(
        Posting(account=r["account"], dr=r["debit"], cr=r["credit"]) for r in rows
    )


def _raw_tb(path, entity, name, end):
    # The input also contains audited_target. Only journal data enters Books.
    data = _read(path)
    books = Books(
        entity="company_sch3_div1" if entity == "company" else entity,
        period_end=end,
        opening_balances=_postings(data["opening_balances"]),
        vouchers=tuple(
            Voucher(
                date=v["date"], purpose=v["narration"], lines=_postings(v["entries"])
            )
            for v in data["vouchers"]
        ),
    )
    return to_trial_balance(close_books(books), name, path.name)


def _suggest(contexts, entity_key, source_doc_id, offline, result):
    """Full pipeline: deterministic pre-mapper, then live AI for the remainder.

    Offline (pytest/CI) stops after the deterministic fast-path. Live delegates
    to ``suggest_head_mappings`` — the same entry point the API uses — which
    itself runs the fast-path first and only sends the remainder to the
    configured provider, so Det/AI counts below reflect the real split.
    """
    if offline:
        matched, remaining = _fast_path_suggestions(contexts, entity_key)
        result.update(
            det_mapped=len(matched), ai_mapped=0,
            unmapped_ledgers=list(remaining), unmapped_count=len(remaining),
        )
        return matched.values()
    suggestions = suggest_head_mappings(
        contexts, entity_type=entity_key,
        user_id="blind-benchmark", source_doc_id=source_doc_id,
    )
    unmapped = [s.ledger_name for s in suggestions if s.head is None]
    result.update(
        det_mapped=sum(
            1 for s in suggestions if s.source == "deterministic" and s.head is not None
        ),
        ai_mapped=sum(
            1 for s in suggestions if s.source != "deterministic" and s.head is not None
        ),
        # Preserve the F6 sign guard signal without exporting suggestion text.
        sign_mismatch=any(
            s.head is None and s.rationale.startswith("The balance side conflicts with the suggested head.")
            for s in suggestions
        ),
        unmapped_ledgers=unmapped,
        unmapped_count=len(unmapped),
    )
    return suggestions


def _predict(pack, relative, entity, name, year, raw, offline=False):
    result = {
        "unmapped_ledgers": [], "unmapped_count": 0,
        "det_mapped": 0, "ai_mapped": 0,
    }
    try:
        path = _file(pack, "inputs", relative)
        period_start, end = _period(year)
        if raw:
            tb = _raw_tb(path, entity, name, end)
        else:
            tb = read_excel_trial_balance(
                path,
                source_doc_id=path.name,
                entity_name=name,
                financial_year_start=period_start,
                financial_year_end=end,
            )
        contexts = {
            line.account_name: f"CY Dr {line.current_year_debit} Cr {line.current_year_credit}"
            for line in tb.lines
        }
        suggestions = _suggest(contexts, ENTITIES[entity], path.name, offline, result)
        statement = compile_balance_sheet(
            tb,
            entity_type=ENTITIES[entity],
            mappings={},
            suggestions=suggestions,
            mode="draft",
        )
        result.update(
            status="UNMAPPED"
            if result["unmapped_count"]
            else "REVIEW"
            if statement.final_ready_reasons
            else "READY",
            reasons=list(statement.final_ready_reasons),
            assets=statement.total_assets.cy,
            equity_and_liabilities=statement.total_equity_and_liabilities.cy,
            net_profit=statement.net_profit.cy,
        )
    except Exception as exc:
        result.update(
            status="TRIAGE_422"
            if getattr(exc, "status_code", None) == 422
            else "ERROR",
            error_class=type(exc).__name__,
            error=str(getattr(exc, "detail", exc)),
        )
    return result


def _execute(pack, case, offline=False):
    args = case["entity_type"], _case_name(case), _case_year(case)
    row = dict(
        case_id=case["case_id"],
        entity_type=args[0],
        unit=case["unit"],
        scale_factor=case["scale_factor"],
    )
    row.update(_predict(pack, _case_input(case), *args, raw=False, offline=offline))
    if case.get("input_raw_books_file"):
        row["raw_books"] = _predict(
            pack, case["input_raw_books_file"], *args, raw=True, offline=offline
        )
    return row


def _grade(result, expected):
    """Compare in the case's own unit: inputs and sealed answers share it.

    No scale_factor is applied — the TB inputs are already expressed in the
    sealed answers' unit (INR, INR Hundreds, or INR Lakhs), so multiplying a
    native-unit difference by 100/100000 only inflates the reported diff.
    """
    if "assets" not in result:
        return
    # Pack 1 nests amounts under expected_outputs; Pack 2 is flat
    # (assets/net_profit at the top level of the sealed answer).
    nested = expected.get("income_and_expenditure") or {}
    profit = Decimal(nested.get("net_profit_or_surplus", expected.get("net_profit")))
    total = Decimal(expected.get("balance_sheet_total", expected.get("assets")))
    if not (total.is_finite() and profit.is_finite()):
        raise ValueError("Invalid reference amount")
    diffs = {
        "bs_diff": result["assets"] - total,
        "pnl_diff": result["net_profit"] - profit,
        "balance_diff": result["assets"] - result["equity_and_liabilities"],
    }
    result.update(diffs)
    if result["status"] == "READY":
        result["status"] = "FAIL" if any(diffs.values()) else "PASS"


def _money(value):
    if value is None:
        return "-"
    return format(value, ".2f" if value.as_tuple().exponent >= -2 else "f")


def run(pack=PACK, output=OUTPUT, offline=False):
    if not offline:
        _load_dotenv()
    cases = _read(pack / "sources.json")["cases"]
    with localcontext() as ctx:
        ctx.prec = 80
        # Strict blind execution: every workbook (and any raw-books file) runs
        # to completion before any path under answers/ is even resolved.
        rows = [_execute(pack, case, offline=offline) for case in cases]
        for case, row in zip(cases, rows, strict=True):
            runs = [row]
            if "raw_books" in row:
                runs.append(row["raw_books"])
            try:
                answer = _read(_file(pack, "answers", _case_answer(case)))
                if any(
                    answer[key] != case[key]
                    for key in ("case_id", "entity_type", "scale_factor")
                ):
                    raise ValueError("Sealed answer does not match case")
                # Pack 1 wraps amounts in expected_outputs; Pack 2 is flat.
                expected = answer.get("expected_outputs") or answer
                for result in runs:
                    _grade(result, expected)
            except Exception as exc:
                for result in runs:
                    result["grading_error"] = str(exc)
                    if result["status"] == "READY":
                        result["status"] = "ERROR"
        print("Case ID | Entity | Status | BS Diff | P&L Diff | Det Mapped | AI Mapped | Unmapped")
        for row in rows:
            labelled = [(row["case_id"], row)]
            if "raw_books" in row:
                labelled.append((row["case_id"] + " (raw)", row["raw_books"]))
            for label, result in labelled:
                print(
                    label,
                    row["entity_type"],
                    result["status"],
                    _money(result.get("bs_diff")),
                    _money(result.get("pnl_diff")),
                    result["det_mapped"],
                    result["ai_mapped"],
                    result["unmapped_count"],
                    sep=" | ",
                )

    scorecard = {"diff_unit": "case_unit", "cases": rows}
    if output is None:
        return scorecard
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(scorecard, indent=2, default=_money) + "\n", encoding="utf-8"
    )
    return scorecard


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--offline", action="store_true",
        help="deterministic fast-path only (no .env load, no live AI); for pytest/CI",
    )
    parser.add_argument(
        "--json-stdout", action="store_true",
        help="Stream a fresh scorecard without replacing the saved benchmark report.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(argv)
    if args.json_stdout:
        from contextlib import redirect_stdout

        with redirect_stdout(sys.stderr):
            card = run(output=None, offline=args.offline)
        print(json.dumps(card, default=_money))
    else:
        run(offline=args.offline)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
