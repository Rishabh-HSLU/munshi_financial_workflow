#!/usr/bin/env python3
"""Offline sensor for feature-specific model routing and F12 model attribution."""
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.ai import call_ai
from src.ai.gateway import resolve_model_name


def main() -> int:
    with tempfile.TemporaryDirectory() as temporary:
        ledger = Path(temporary) / "usage.jsonl"
        os.environ.update(
            AI_PROVIDER="mock", AI_USAGE_LEDGER=str(ledger), AI_MODEL="shared-model",
            AI_MODEL_F3="f3-routed-model", AI_MODEL_F6="f6-routed-model",
        )
        call_ai([], user_id="sensor", source_doc_id="ocr-doc", feature="F3")
        call_ai([], user_id="sensor", source_doc_id="mapping-doc", feature="F6")
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        expected = [("F3", "f3-routed-model"), ("F6", "f6-routed-model")]
        actual = [(row["feature"], row["model_name"]) for row in rows]
        if actual != expected or any(row["status"] != "success" for row in rows):
            raise AssertionError(f"Per-feature routing/F12 attribution mismatch: expected {expected!r}, got {actual!r}")
        os.environ.pop("AI_MODEL_F3")
        if resolve_model_name("F3") != "shared-model":
            raise AssertionError("F3 must fall back to AI_MODEL when AI_MODEL_F3 is unset")
        os.environ.pop("AI_MODEL")
        os.environ.pop("AI_MODEL_F6")
        if resolve_model_name("F3") != "command-a-vision-07-2025" or resolve_model_name("F6") != "command-a-plus-05-2026":
            raise AssertionError("F3/F6 feature defaults were not selected when shared and feature models are unset")
    print("Per-feature model routing and F12 attribution sensor: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
