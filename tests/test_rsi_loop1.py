"""Offline unit tests for Phase 3 Loop 1 (read-only structural repair)."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.ai import gateway as gateway_module
from src.ai.gateway import DecisionsResult
from src.ingest.rsi_loop1 import propose_structural_repair
from src.ingest.stage_b_solver import (
    ExtractedRow,
    ExtractedTable,
    solve_extracted_table,
)

ENTITY = "Bharat Steel Pvt Ltd"
LEDGER = "Ramesh Kumar Debtors"
AMOUNT = "742819.50"
MONEY_FIELDS = (
    "opening", "opening_dr", "opening_cr", "tx_dr", "tx_cr",
    "closing_dr", "closing_cr", "closing_signed",
    "comparative_dr", "comparative_cr",
)


class _FakeDecisions:
    """Deterministic gold-shaped Decisions answers (Rs.0, no network)."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        questions = kwargs.get("questions") or {}
        answers = {}
        for qid, question in questions.items():
            if not isinstance(question, dict) or question.get("type") != "choice":
                continue
            criteria = question.get("criteria") or {}
            if "total_basis" in qid:
                pick = "gross" if "gross" in criteria else next(iter(criteria), None)
            elif "carry" in qid or "pairing" in qid:
                pick = "unpaired_bf" if "unpaired_bf" in criteria else next(iter(criteria), None)
            elif "row_role" in qid:
                pick = "group" if "group" in criteria else next(iter(criteria), None)
            else:
                pick = next(iter(criteria), None)
            answers[qid] = {
                "type": "choice",
                "choice": pick,
                "probabilities": {str(k): (1.0 if str(k) == pick else 0.0) for k in criteria},
                "confidence": 1.0,
            }
        return DecisionsResult(
            answers=answers,
            usage={"total_input_tokens": 0, "total_output_tokens": 0},
            model_name="gemini-decision-2",
            input_tokens=0,
            raw_usd_cost=Decimal("0"),
            inr_cost=Decimal("0"),
            cache_hit=True,
        )


def _row(name, dr=None, cr=None, **kwargs):
    return ExtractedRow(account_name=name, closing_dr=dr, closing_cr=cr, **kwargs)


def _leaves(cash_dr="257180.50"):
    return (
        _row(LEDGER, dr=AMOUNT),
        _row("Cash in Hand", dr=cash_dr),
        _row("Bharat Steel Capital", cr="600000.00"),
        _row("Sales Account", cr="400000.00"),
    )


def _gt(dr, cr, **kwargs):
    return _row("Grand Total", dr=dr, cr=cr, row_kind="grand_total", **kwargs)


def _table(rows, printed):
    from datetime import date

    return ExtractedTable(
        rows=rows, entity_name=ENTITY,
        fy_start=date(2025, 4, 1), fy_end=date(2026, 3, 31),
        printed_grand_total=printed,
    )


def build_cases():
    gross = _table((*_leaves(), _gt("2000000.00", "2000000.00")), ("2000000.00", "2000000.00"))
    blank = _table(
        (_row("—", dr=AMOUNT), *_leaves(), _gt("1000000.00", "1000000.00")),
        ("1000000.00", "1000000.00"),
    )
    nested = _table(
        (
            _row("Head Control Alpha", dr="1000000.00"),
            _row("Mid Control Beta", dr="1000000.00"),
            *_leaves(),
            _gt("1000000.00", "1000000.00"),
        ),
        ("1000000.00", "1000000.00"),
    )
    carry = _table(
        (
            _row(LEDGER, dr=AMOUNT, page_number=1),
            _row("Carried Over", dr=AMOUNT, page_number=1, row_kind="cf"),
            _row("Brought Forward", dr="800000.00", page_number=2, row_kind="bf"),
            _row("Cash in Hand", dr="257180.50", page_number=2),
            _row("Bharat Steel Capital", cr="600000.00", page_number=2),
            _row("Sales Account", cr="400000.00", page_number=2),
            _gt("1000000.00", "1000000.00", page_number=2),
        ),
        ("1000000.00", "1000000.00"),
    )
    unbalanced = _table(
        (*_leaves(cash_dr="257680.50"), _gt("1000500.00", "1000000.00")),
        ("1000500.00", "1000000.00"),
    )
    return {
        "gross_vs_net": gross,
        "blank_subtotal": blank,
        "nested_hierarchy": nested,
        "carry_conflict": carry,
        "unbalanced_500": unbalanced,
    }


def _solver_error(table):
    try:
        solve_extracted_table(table, source_doc_id="test_rsi_loop1.pdf")
    except Exception as exc:  # noqa: BLE001 - test helper records the failure
        return exc
    return None


class TestRsiLoop1(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="rsi-loop1-test-")
        self.queue = Path(self._tmp.name) / "rsi_failure_queue.jsonl"
        self.fake = _FakeDecisions()
        self._patcher = patch.object(gateway_module, "call_decisions", self.fake)
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        self._tmp.cleanup()

    def _records(self):
        text = self.queue.read_text(encoding="utf-8") if self.queue.is_file() else ""
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    def _propose(self, table, **kwargs):
        kwargs.setdefault("error", _solver_error(table))
        kwargs.setdefault("queue_path", self.queue)
        kwargs.setdefault("source_doc_id", "rsi-loop1-test.pdf")
        kwargs.setdefault("doc_type", "trial_balance")
        kwargs.setdefault("modality", "synthetic")
        return propose_structural_repair(table, **kwargs)

    def _assert_preserved(self, original, repaired):
        self.assertEqual(len(original.rows), len(repaired.rows))
        for before, after in zip(original.rows, repaired.rows, strict=True):
            self.assertEqual(before.account_name, after.account_name)
            self.assertEqual(before.page_number, after.page_number)
            self.assertGreaterEqual(after.page_number, 1)
            for field in MONEY_FIELDS:
                self.assertEqual(getattr(before, field), getattr(after, field), field)

    def _assert_pii_free(self, table):
        text = self.queue.read_text(encoding="utf-8")
        for needle in (ENTITY, LEDGER, "Ramesh Kumar", "rsi-loop1-test"):
            self.assertNotIn(needle, text)
        self.assertNotIn(AMOUNT, text)
        for record in self._records():
            for field in MONEY_FIELDS:
                for row in table.rows:
                    raw = getattr(row, field)
                    if raw:
                        self.assertNotIn(str(raw), json.dumps(record))

    def test_recoverable_families_resolve_with_preservation(self):
        cases = build_cases()
        for family in ("gross_vs_net", "blank_subtotal", "nested_hierarchy", "carry_conflict"):
            with self.subTest(family=family):
                table = cases[family]
                self.assertIsNotNone(_solver_error(table), f"{family} must fail today")
                result = self._propose(table)
                self.assertTrue(result.resolved, family)
                self.assertTrue(result.proof_verified, family)
                self.assertTrue(result.action, family)
                self.assertIsNotNone(result.table)
                self._assert_preserved(table, result.table)
                self.assertIsNone(_solver_error(result.table))
        records = self._records()
        self.assertEqual(len(records), 4)
        for record in records:
            self.assertEqual(record["schema_version"], "rsi-failure-queue-v1")
            self.assertTrue(record["loop1_attempted"])
            self.assertTrue(record["loop1_resolved"])
            self.assertTrue(record["proof_verified"])
            self.assertTrue(record["loop1_action"])

    def test_unbalanced_500_fails_closed(self):
        table = build_cases()["unbalanced_500"]
        error = _solver_error(table)
        self.assertIsNotNone(error)
        result = self._propose(table)
        self.assertFalse(result.resolved)
        self.assertFalse(result.proof_verified)
        self.assertIsNone(result.table)
        self.assertIsNone(result.action)
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]["loop1_resolved"])
        self.assertFalse(records[0]["proof_verified"])
        self.assertIsNone(records[0]["loop1_action"])

    def test_amount_and_citation_immutability(self):
        for family, table in build_cases().items():
            with self.subTest(family=family):
                result = self._propose(table)
                if result.table is not None:
                    self._assert_preserved(table, result.table)
                    # Only row_kind / printed total may differ.
                    for before, after in zip(table.rows, result.table.rows, strict=True):
                        self.assertEqual(before.account_name, after.account_name)
                        self.assertEqual(before.page_number, after.page_number)

    def test_queue_is_pii_free_and_one_record_per_attempt(self):
        table = build_cases()["nested_hierarchy"]
        result = self._propose(table)
        self.assertTrue(result.resolved)
        self._assert_pii_free(table)
        # A second attempt appends exactly one more record.
        self._propose(build_cases()["unbalanced_500"])
        self.assertEqual(len(self._records()), 2)

    def test_doc_type_and_modality_extensibility(self):
        table = build_cases()["blank_subtotal"]
        result = self._propose(table, doc_type="balance_sheet", modality="scanned")
        self.assertTrue(result.resolved)
        record = self._records()[-1]
        self.assertEqual(record["doc_type"], "balance_sheet")
        self.assertEqual(record["modality"], "scanned")
        for field in ("schema_version", "error_class", "structural_signature"):
            self.assertIsInstance(record[field], str)
            self.assertTrue(record[field])

    def test_hard_blocks_never_overridden(self):
        from dataclasses import replace

        opening = _table(
            (_row("Difference in Opening Balances", dr="500.00"), *_leaves()),
            ("1000000.00", "1000000.00"),
        )
        result = self._propose(opening)
        self.assertFalse(result.resolved)
        self.assertEqual(self._records()[-1]["error_class"], "OpeningDifferenceError")

        truncated = replace(build_cases()["gross_vs_net"], starts_with_brought_forward=True)
        result = self._propose(truncated)
        self.assertFalse(result.resolved)
        self.assertEqual(self._records()[-1]["error_class"], "TruncatedTrialBalanceError")

    def test_mock_mode_zero_spend_still_recovers_structurally(self):
        def _none(*args, **kwargs):
            return None

        table = build_cases()["carry_conflict"]
        with patch.object(gateway_module, "call_decisions", _none), \
                patch.dict("os.environ", {"AI_PROVIDER": "mock"}):
            result = self._propose(table)
        self.assertTrue(result.resolved)
        self.assertTrue(result.proof_verified)
        self.assertIsNone(_solver_error(result.table))

    def test_decisions_called_once_per_attempt(self):
        self._propose(build_cases()["gross_vs_net"])
        self.assertEqual(self.fake.calls, 1)

    def test_stage4_helper_returns_balanced_trial_balance(self):
        from src.ingest.stage4_repair import _try_rsi_loop1

        table = build_cases()["gross_vs_net"]
        error = _solver_error(table)
        metadata: dict[str, object] = {}
        with patch.dict("os.environ", {"RSI_FAILURE_QUEUE": str(self.queue)}):
            tb = _try_rsi_loop1(
                table, error,
                source_doc_id="test_rsi_loop1.pdf", entity_name=None,
                financial_year_start=None, financial_year_end=None,
                timestamp=None, user_id="system", modality="scanned",
                inference_metadata=metadata,
            )
        self.assertIsNotNone(tb)
        self.assertNotIn("review_draft", metadata)
        self.assertTrue(metadata["rsi_loop1"]["resolved"])  # type: ignore[index]

    def test_stage4_helper_fails_closed_for_unbalanced(self):
        from src.ingest.stage4_repair import _try_rsi_loop1

        table = build_cases()["unbalanced_500"]
        error = _solver_error(table)
        with patch.dict("os.environ", {"RSI_FAILURE_QUEUE": str(self.queue)}):
            tb = _try_rsi_loop1(
                table, error,
                source_doc_id="test_rsi_loop1.pdf", entity_name=None,
                financial_year_start=None, financial_year_end=None,
                timestamp=None, user_id="system", modality="scanned",
                inference_metadata={},
            )
        self.assertIsNone(tb)


if __name__ == "__main__":
    unittest.main()
