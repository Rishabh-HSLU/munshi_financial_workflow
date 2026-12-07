"""Gate the F14 catalog flags against the same endpoints used by API clients."""

import argparse
import asyncio
import os
import subprocess
from copy import deepcopy
from decimal import Decimal as D
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import httpx2

from checks.statutory_cases import CAPITAL, CURRENT, ENTITIES, REMUNERATION, make_case
from checks.statutory_excel import verify_excel
from checks.statutory_layout import require
from checks.statutory_pdf import verify_pdf
from src.api.main import app

ROOT = Path(__file__).resolve().parents[1]


def stages(features, strict):
    wanted = {}
    for key in (13, "14a", "14b"):
        entries = [f for f in features if f["id"] == key]
        require(len(entries) == 1, f"Restore exactly one catalog entry for F{key}.")
        (f,) = entries
        require(
            f["mode"] == ("hybrid" if key == 13 else "deterministic") and type(f["passes"]) is bool,
            f"Restore the expected mode and Boolean passes flag for F{key}.",
        )
        wanted[key] = f["passes"]
    require(not wanted["14b"] or wanted["14a"], "Verify and enable F14a before marking F14b passing.")
    return [s for s in ("14a", "14b") if wanted[s] or strict in (s, "all")]


def response(route, body, status=200, **params):
    async def post():
        async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="http://testserver") as session:
            return await session.post(route, json=body, params=params)

    r = asyncio.run(post())
    require(
        r.status_code == status,
        f"{route} {params}: expected HTTP {status}, got {r.status_code}. "
        + (r.text[:320] if r.status_code >= 400 else "Check the entity/layout or draft gate."),
    )
    return r


def ambiguous(case):
    body = deepcopy(case.body)
    metadata = dict(source_doc_id="ambiguous", timestamp="2026-03-31T00:00:00Z")
    body["trial_balance"]["lines"] = [
        dict(metadata, account_name="Cash", current_year_debit="1", current_year_credit="0"),
        dict(metadata, account_name="Payable", current_year_debit="0", current_year_credit="1"),
    ]
    body["mappings"] = {"Cash": {"head": "Cash and cash equivalents"}, "Payable": {"head": "Trade payables"}}
    body["entity_type"] = case.entity
    for name in ("Unknown", "Unlisted LLP" if case.entity != "llp" else "Unlisted Private Limited"):
        body["trial_balance"]["header"]["entity_name"] = name
        result = response("/compile", body).json()
        require(result.get("entity_type") == case.entity, "Respect the explicit CA entity_type override.")


def exact(node, value, label):
    raw = node["cy"]
    require(
        isinstance(raw, str) and D(raw) == value,
        f"Compute {label} as an exact Decimal string equal to {value}.",
    )


def verify_llp(s):
    def find(nodes, pattern):
        for node in nodes:
            if re.fullmatch(pattern, node["name"], re.I):
                return node
            result = find(node.get("children", []), pattern)
            if result:
                return result

    funds = find(s["sections"], r"partners['’]? funds")
    require(funds, "Present a first-class Partners' Funds section.")
    for label, amount in [("Contribution", CAPITAL), ("Current Account", CURRENT + D(s["net_profit"]["cy"]))]:
        node = find(funds["children"], label + "s?")
        require(node, f"Split {label} out under Partners' Funds.")
        exact(node["amounts"], amount, label)
    exact(funds["amounts"], CAPITAL + CURRENT + D(s["net_profit"]["cy"]), "Partners' Funds")
    remuneration = find([s["profit_and_loss"]], r"partners?['’]? remuneration")
    require(remuneration, "Show Partners' Remuneration inside P&L.")
    exact(remuneration["amounts"], REMUNERATION, "Partners' Remuneration")


def detect_from_tb(case):
    # Remove entity-specific mapping heads. The TB itself must supply the evidence.
    body = dict(case.body, mode="draft", mappings={})
    result = response("/compile", body).json()
    decision = result.get("entity_detection", {})
    require(result.get("entity_type") == case.entity, "Classify the unmapped trial balance from ledger cues.")
    require(
        isinstance(decision.get("reason"), str)
        and decision["reason"].strip()
        and 0 <= D(str(decision.get("confidence", -1))) <= 1,
        "Return a confidence and reason for the classification before mapping.",
    )


def run_case(folder, stage, case, draft, errors, layout_filter=None):
    body = dict(case.body, mode="draft" if draft else "final")
    if stage == "14b":
        body["entity_type"] = case.entity
    compiled = response("/compile", body).json()
    require(
        compiled.get("entity_type") == case.entity, "Resolve the entity before selecting an export layout."
    )
    require(compiled.get("is_final_ready") is (not draft), "Preserve draft/final status.")
    exact(compiled["total_assets"], case.assets, "assets")
    exact(compiled["total_equity_and_liabilities"], case.assets, "equity and liabilities")
    exact(compiled["net_profit"], case.profit, "net profit")
    if case.entity == "llp":
        verify_llp(compiled)
    vertical_only = case.entity in ENTITIES[:2]
    params = dict(allow_draft=str(draft).lower(), unit="hundreds" if case.scale == 100 else "rupees")
    for fmt, inspect in (("pdf", verify_pdf), ("xlsx", verify_excel)):
        route = "/export/" + fmt
        if draft:
            response(route, body, 422, layout="vertical", unit=params["unit"])
        if vertical_only:
            rejected = response(route, body, 422, layout="horizontal", **params)
            require(
                re.search(r"layout|horizontal|vertical", rejected.text, re.I),
                "Reject horizontal with a layout-specific error.",
            )
        elif stage == "14a":
            response(route, body, layout="horizontal", **params)
        layouts = (
            ["vertical", None]
            if vertical_only
            else (["vertical"] if stage == "14a" else [None, "horizontal", "vertical"])
        )
        for layout in layouts:
            if layout_filter and (layout or "default") != layout_filter:
                continue
            selected = {} if layout is None else dict(layout=layout)
            try:
                r = response(route, body, **params, **selected)
                with TemporaryDirectory(dir=folder) as d:
                    path = Path(d) / f"statement.{fmt}"
                    path.write_bytes(r.content)
                    inspection = os.environ.get("CONVERGENCE_INSPECTION_DIR")
                    if fmt == "pdf" and inspection:
                        destination = Path(inspection)
                        destination.mkdir(parents=True, exist_ok=True)
                        stem = f"f{stage}-{case.entity}-{'draft' if draft else 'final'}-{layout or 'default'}"
                        subprocess.run(["pdftoppm", "-scale-to", "1200", "-png", str(path), str(destination / stem)], check=True)
                    args = (path, case, not vertical_only and layout != "vertical", draft)
                    if fmt == "xlsx":
                        inspect(*args, compiled)
                    else:
                        inspect(*args)
            except Exception as exc:
                errors.append(f"F{stage} {case.entity} {body['mode']} {fmt} layout={layout or 'default'}: {exc}")



def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--strict", nargs="?", const="all", choices=["14a", "14b", "all"])
    parser.add_argument("--entity", choices=(*ENTITIES, "company"))
    parser.add_argument("--layout", choices=("vertical", "horizontal", "default"))
    args = parser.parse_args()
    if args.entity == "company":
        args.entity = "company_schedule_iii"
    try:
        active = stages(json.loads((ROOT / "feature_list.json").read_text()), args.strict)
    except ValueError as exc:
        parser.exit(1, f"F14 catalog: {exc}\n")
    from checks.overnight_gate import main as overnight
    if overnight([]):
        return 1
    if not active:
        print("F14 catalog OK. Craft gates parked. Preview with ./init.sh --strict 14a or --strict 14b.")
        return 0
    errors = []
    folder = ROOT / "reports"
    folder.mkdir(exist_ok=True)
    for stage in active:
        for entity in ENTITIES if stage == "14a" else ENTITIES[2:]:
            if args.entity and entity != args.entity:
                continue
            for draft in (False, True):
                case = make_case(entity, 7349 + int(draft))
                try:
                    if stage == "14a":
                        ambiguous(case)
                        detect_from_tb(case)
                    run_case(folder, stage, case, draft, errors, args.layout)
                except Exception as exc:
                    errors.append(f"F{stage} {entity} {'draft' if draft else 'final'}: {exc}")
    if errors:
        print("\n".join(errors))
        print(
            "Fix the indicated public compile/export behavior using docs/references/STATUTORY_BLUEPRINT.md, then rerun ./init.sh --strict "
            + (args.strict or active[-1])
            + "."
        )
        return 1
    print("Statutory craft gates passed:", ", ".join(active))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
