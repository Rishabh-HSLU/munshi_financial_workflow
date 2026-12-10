#!/usr/bin/env python3
"""Exercise F12 accounting and prevent accidental live network access in tests."""

import ast
import io
import json
import os
from decimal import Decimal
from pathlib import Path
import tempfile
import urllib.request
import sys
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ai import AIGatewayError, call_ai

# Phase 3 objective that burns this debt to zero. While it is pending, the sensor
# enforces the requirement for every new live call_ai site without blocking the
# pre-existing sites that the sprint has not yet capped.
OUTPUT_CAP_OBJECTIVE = "phase3-stage2-output-cap"

# Pre-existing live call_ai sites that still send no explicit output cap. Each
# entry is file -> allowed uncapped call count. New sites (or extra sites in these
# files) fail the sensor; flip the Phase 3 objective to require zero everywhere.
LIVE_CALL_CAP_DEBT = {
    "src/ai/balance_sheet.py": 2,
    "src/ingest/pdf_trial_balance.py": 2,
    "src/ingest/stage2_schema.py": 1,
    "src/ingest/stage4_repair.py": 1,
}


def _policy_covered_nodes(tree: ast.AST) -> set[int]:
    """Return ids of AST nodes lexically inside a `with use_call_policy(...)` block."""
    covered: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.With):
            continue
        is_policy = any(
            isinstance(item.context_expr, ast.Call)
            and isinstance(item.context_expr.func, ast.Name)
            and item.context_expr.func.id == "use_call_policy"
            for item in node.items
        )
        if not is_policy:
            continue
        for statement in node.body:
            for child in ast.walk(statement):
                covered.add(id(child))
    return covered


def output_cap_objective_active(root: Path) -> bool:
    catalog_path = root / "feature_list.json"
    if not catalog_path.is_file():
        return False
    features = json.loads(catalog_path.read_text(encoding="utf-8"))
    return any(
        str(feature.get("id")) == OUTPUT_CAP_OBJECTIVE and feature.get("passes") is True
        for feature in features
    )


def max_output_token_violations(root: Path) -> tuple[list[str], dict[str, int]]:
    """Require an explicit output cap on every live `call_ai` call site.

    A site is covered when it passes `max_output_tokens=...` directly or runs
    inside a `with use_call_policy(...)` block whose policy bounds the completion.
    Pre-existing debt is tracked per file until the Phase 3 objective activates.
    """
    violations: list[str] = []
    offenders: dict[str, int] = {}
    src_root = root / "src"
    if not src_root.is_dir():
        return violations, offenders
    for path in sorted(src_root.rglob("*.py")):
        relative = path.relative_to(root)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError) as exc:
            violations.append(f"Cannot inspect {relative}: {exc}")
            continue
        covered = _policy_covered_nodes(tree)
        for node in ast.walk(tree):
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "call_ai"
            ):
                continue
            has_cap = any(keyword.arg == "max_output_tokens" for keyword in node.keywords)
            if has_cap or id(node) in covered:
                continue
            key = str(relative)
            offenders[key] = offenders.get(key, 0) + 1

    if output_cap_objective_active(root):
        allowed = {key: 0 for key in offenders}
    else:
        allowed = LIVE_CALL_CAP_DEBT
    for key, count in sorted(offenders.items()):
        budget = allowed.get(key, 0)
        if count > budget:
            violations.append(
                f"{key}: {count} live call_ai site(s) send no explicit max_output_tokens "
                f"(baseline allows {budget}); pass max_output_tokens or wrap the call in use_call_policy"
            )
    return violations, offenders


def check_rejected_live_cost(ledger_path):
    completion = {
        "choices": [{"message": {"content": "invalid extraction"}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 50},
    }

    def reject(_content):
        raise ValueError("rejected extraction")

    env = {
        "AI_PROVIDER": "live", "AI_BASE_URL": "https://example.invalid/v1",
        "AI_API_KEY": "offline-sensor", "AI_MODEL_F3": "command-a-vision-07-2025",
        "USD_TO_INR_RATE": "85.00",
    }
    with patch.dict(os.environ, env), patch("urllib.request.urlopen") as request:
        for invalid_envelope in (False, True):
            if invalid_envelope:
                del completion["choices"]
            request.return_value = io.BytesIO(json.dumps(completion).encode())
            try:
                call_ai([], user_id="sensor-user", feature="F3", validate_response=reject)
            except (ValueError, AIGatewayError) as exc:
                expected = "invalid chat completion" if invalid_envelope else "rejected extraction"
                assert expected in str(exc)
            else:
                raise AssertionError("Invalid completion was accepted")
        os.environ["AI_MODEL_F3"] = "unpriced-sensor-model"
        request.reset_mock()
        try:
            call_ai([], user_id="sensor-user", feature="F3")
        except AIGatewayError as exc:
            assert "prices configured" in str(exc)
        else:
            raise AssertionError("Unpriced live model was accepted")
        request.assert_not_called()

    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
    billed = rows[2:4]
    assert len(billed) == 2
    for row in billed:
        assert row["status"] == "failure"
        assert (row["input_tokens"], row["output_tokens"]) == (100, 50)
        assert Decimal(row["raw_usd_cost"]) == Decimal("0.00075")
        assert Decimal(row["inr_cost"]) == Decimal("0.06375")


def check_budget_ceiling() -> None:
    """Prove the eval F12 policy aborts before a call that would exceed the cap."""
    from checks.evals.runner import EvalBudgetStop, _EvalBudgetPolicy

    policy = _EvalBudgetPolicy(Decimal("8"))
    input_rate, output_rate, exchange = Decimal("0.0025"), Decimal("0.010"), Decimal("85")
    policy.before_request("command-a-plus-05-2026", input_rate, output_rate, exchange)
    reservation = policy.reserved
    assert reservation > Decimal("0"), "The eval budget policy reserved no worst-case cost"
    # An unpriced failure (for example a read timeout) is charged at its reservation.
    policy.after_request(None)
    assert policy.spent == reservation, "Unpriced failures must be charged at their reservation"
    try:
        policy.before_request("command-a-plus-05-2026", input_rate, output_rate, exchange)
    except EvalBudgetStop:
        pass
    else:
        raise AssertionError("The eval budget policy allowed a call past the F12 cap")
    assert policy.stopped, "A blocked call must record the budget stop reason"


def main() -> int:
    with tempfile.TemporaryDirectory() as temporary:
        ledger_path = Path(temporary) / "usage.jsonl"
        os.environ["AI_USAGE_LEDGER"] = str(ledger_path)
        os.environ["AI_PROVIDER"] = "mock"
        os.environ["AI_MODEL"] = "sensor-mock"
        original_urlopen = urllib.request.urlopen

        def blocked(*args, **kwargs):
            raise AssertionError("Live HTTP attempted by AI tests; force AI_PROVIDER=mock")

        urllib.request.urlopen = blocked
        try:
            call_ai([], user_id="sensor-user", source_doc_id="doc-1", feature="sensor")
            try:
                call_ai([], user_id=None, source_doc_id="doc-2", feature="sensor")
            except ValueError:
                pass
            else:
                raise AssertionError("Missing user_id was accepted; supply an ID or 'system'")
        finally:
            urllib.request.urlopen = original_urlopen
        rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
        if len(rows) != 2 or [row["status"] for row in rows] != ["success", "failure"]:
            raise AssertionError("Every success and failure must append one F12 usage record")
        for row in rows:
            if row["user_id"] == "" or row["input_tokens"] != 0 or row["output_tokens"] != 0:
                raise AssertionError("Usage record is missing required identity/token fields")
            if Decimal(row["raw_usd_cost"]) != 0 or Decimal(row["inr_cost"]) != 0:
                raise AssertionError("Mock costs must be exact Decimal zero values")
        check_rejected_live_cost(ledger_path)
        check_budget_ceiling()
        cap_violations, offenders = max_output_token_violations(ROOT)
        if cap_violations:
            print("Live call_ai output-cap sensor failed:")
            print("\n".join(cap_violations))
            return 1
        if output_cap_objective_active(ROOT):
            print("F12 usage ledger, no-live-call, budget-ceiling and output-cap sensors: OK")
        else:
            pending = sum(offenders.values())
            print(
                "F12 usage ledger, no-live-call and budget-ceiling sensors: OK "
                f"({pending} live call_ai site(s) awaiting an explicit output cap)"
            )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
