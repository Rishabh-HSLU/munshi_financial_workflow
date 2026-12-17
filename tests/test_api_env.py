"""Startup .env loading and stale AI setup error handling for the Web API."""

from pathlib import Path
from tempfile import TemporaryDirectory
import os
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from src.ai import AIGatewayError
from src.api import main


class LifespanEnvTests(unittest.TestCase):
    def _write_env(self, directory: str) -> Path:
        env_file = Path(directory) / ".env"
        env_file.write_text(
            "DATALAB_API_KEY=datalab-secret\n"
            "GEMINI_API_KEY=gemini-secret\n"
            "STAGE_B_EXTRACTOR=datalab-auto\n"
            "STAGE_A_AI_BUDGET_INR=2.50\n"
            "TABLE_OCR_CACHE=0\n"
            "F6_DECISIONS_BUDGET_INR=1.25\n"
            "RSI_LOOP1_BUDGET_INR=0.75\n"
            "AI_MODEL_F6=gemini-decision-2\n"
            "USD_TO_INR_RATE=85.00\n"
            "OTHER_SECRET=must-not-load\n"
        )
        return env_file

    def test_lifespan_loads_datalab_and_decisions_settings_live(self):
        with TemporaryDirectory() as tmp:
            env_file = self._write_env(tmp)
            with (
                patch.object(main, "_ENV_FILE", env_file),
                patch.dict(os.environ, {"AI_PROVIDER": "live", "GEMINI_API_KEY": "from-env"}, clear=True),
                TestClient(main.app),
            ):
                self.assertEqual(os.environ["DATALAB_API_KEY"], "datalab-secret")
                self.assertEqual(os.environ["GEMINI_API_KEY"], "from-env")
                self.assertEqual(os.environ["STAGE_B_EXTRACTOR"], "datalab-auto")
                self.assertEqual(os.environ["STAGE_A_AI_BUDGET_INR"], "2.50")
                self.assertEqual(os.environ["TABLE_OCR_CACHE"], "0")
                self.assertEqual(os.environ["F6_DECISIONS_BUDGET_INR"], "1.25")
                self.assertEqual(os.environ["RSI_LOOP1_BUDGET_INR"], "0.75")
                self.assertEqual(os.environ["AI_MODEL_F6"], "gemini-decision-2")
                self.assertEqual(os.environ["USD_TO_INR_RATE"], "85.00")
                self.assertNotIn("OTHER_SECRET", os.environ)

    def test_lifespan_skips_env_file_completely_in_mock_mode(self):
        with TemporaryDirectory() as tmp:
            env_file = self._write_env(tmp)
            with (
                patch.object(main, "_ENV_FILE", env_file),
                patch.dict(os.environ, {"AI_PROVIDER": "mock"}, clear=True),
                TestClient(main.app),
            ):
                for key in (
                    "DATALAB_API_KEY",
                    "GEMINI_API_KEY",
                    "STAGE_B_EXTRACTOR",
                    "STAGE_A_AI_BUDGET_INR",
                    "TABLE_OCR_CACHE",
                    "F6_DECISIONS_BUDGET_INR",
                    "RSI_LOOP1_BUDGET_INR",
                    "AI_MODEL_F6",
                    "USD_TO_INR_RATE",
                ):
                    self.assertNotIn(key, os.environ)
                self.assertNotIn("OTHER_SECRET", os.environ)


class StaleAISetupMessageTests(unittest.TestCase):
    def test_suggest_mappings_does_not_claim_missing_setup_with_decisions_key(self):
        environment = {
            "AI_PROVIDER": "live",
            "AI_USAGE_LEDGER": "/tmp/unused-api-env-ledger.jsonl",
            "GEMINI_API_KEY": "gemini-secret",
            "DATALAB_API_KEY": "datalab-secret",
            "STAGE_B_EXTRACTOR": "datalab-auto",
        }
        with (
            TemporaryDirectory() as tmp,
            patch.object(main, "_ENV_FILE", Path(tmp) / "absent.env"),
            patch.dict(os.environ, environment, clear=True),
            patch(
                "src.ai.balance_sheet.suggest_head_mappings",
                side_effect=AIGatewayError("Live AI requires AI_BASE_URL, AI_API_KEY, and a resolved model"),
            ),
            TestClient(main.app) as client,
        ):
            response = client.post("/suggest-mappings", json={
                "ledger_context": {"Unknown": "Cr"},
                "entity_type": "llp",
                "user_id": "reviewer",
                "source_doc_id": "source",
            })
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("needs setup", response.text)
        self.assertNotIn("AI_BASE_URL", response.text)

    def test_ingest_scrubs_stale_missing_base_url_error_with_decisions_and_datalab(self):
        environment = {
            "AI_PROVIDER": "live",
            "AI_USAGE_LEDGER": "/tmp/unused-api-env-ledger.jsonl",
            "GEMINI_API_KEY": "gemini-secret",
            "DATALAB_API_KEY": "datalab-secret",
            "STAGE_B_EXTRACTOR": "datalab-auto",
        }
        with (
            TemporaryDirectory() as tmp,
            patch.object(main, "_ENV_FILE", Path(tmp) / "absent.env"),
            patch.dict(os.environ, environment, clear=True),
            patch(
                "src.api.main.ingest_trial_balance",
                side_effect=ValueError(
                    "Live AI requires AI_BASE_URL, AI_API_KEY, and a resolved model (AI_MODEL or AI_MODEL_F3/AI_MODEL_F6)"
                ),
            ),
            TestClient(main.app) as client,
        ):
            response = client.post(
                "/ingest",
                files={"file": ("client.xlsx", b"not-a-real-workbook")},
                data={"user_id": "reviewer"},
            )
        self.assertEqual(response.status_code, 422)
        self.assertNotIn("AI_BASE_URL", response.text)
        self.assertIn("AI extraction is unavailable right now", response.text)
