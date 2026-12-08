"""Unit tests for Stage 1/3 AI-free sensors, offline init guards, and holdout isolation."""
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from checks.lint_agent_docs import allowlist_violations, documented_paths, hygiene_violations, tree_violations
from checks.lint_hybrid_ingestion import (
    init_offline_violations,
    spec_and_catalog_violations,
    stage_import_violations,
)
from checks.lint_output_hygiene import output_violations


class HybridIngestionSensorTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write(self, path: str, content: str = "") -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    def test_holdout_test_directory_is_ignored_by_doc_and_output_sensors(self):
        self.write("holdout_test/client_tb.pdf", "pdf")
        self.write("holdout_test/Tally Data 25-26/100004/Index.1800", "tally")
        self.write("docs/references/hybrid_ingestion_v2.md", "# spec")
        (self.root / "src").mkdir(exist_ok=True)
        guide = "```text\ndocs/\n└── references/\n    └── hybrid_ingestion_v2.md\nreports/\nsrc/\n```\n"
        self.assertEqual(tree_violations(self.root, documented_paths(guide)), [])
        self.assertEqual(allowlist_violations(self.root), [])
        self.assertEqual(output_violations(self.root), [])
        subprocess.run(["git", "init", "--quiet"], check=True, cwd=self.root)
        self.write(".gitignore", "/reports/\n/holdout_test/\n")
        self.assertEqual(hygiene_violations(self.root), [])

    def test_stage1_and_stage3_forbid_ai_cohere_and_network_imports(self):
        self.write("src/ingest/stage1_geometry.py", "import cohere\nfrom src.ai import call_ai\n")
        self.write("src/ingest/stage3_reconcile.py", "import httpx\nfrom ..ai import gateway\nfrom .stage2_schema import map_cols\n")
        self.write("src/ingest/pdf_trial_balance.py", (
            "from src.ai import call_ai\n"
            "def stage1_parse():\n    call_ai([])\n"
            "def stage3_check():\n    return 'https://api.cohere.ai'\n"
        ))
        self.write("src/export/extra.py", "from cohere import Client\n")
        violations = "\n".join(stage_import_violations(self.root))
        for expected in (
            "src/ingest/stage1_geometry.py:1",
            "src/ingest/stage1_geometry.py:2",
            "src/ingest/stage3_reconcile.py:1",
            "src/ingest/stage3_reconcile.py:2",
            "src/ingest/stage3_reconcile.py:3",
            "stage1_parse must not reference 'call_ai'",
            "stage3_check must not reference Cohere endpoint/model",
            "src/export/extra.py:1: Cohere import 'cohere'",
        ):
            self.assertIn(expected, violations)

    def test_stage2_and_stage4_gateway_imports_are_permitted(self):
        self.write("src/ingest/stage1_geometry.py", "import pymupdf\n")
        self.write("src/ingest/stage2_schema.py", "from src.ai import call_ai\n")
        self.write("src/ingest/stage3_reconcile.py", "from decimal import Decimal\n")
        self.write("src/ingest/stage4_repair.py", "from src.ai import call_ai\n")
        self.assertEqual(stage_import_violations(self.root), [])

    def test_init_offline_guard_rejects_live_flags_or_missing_mock_export(self):
        self.write("init.sh", "#!/usr/bin/env bash\nexport AI_PROVIDER=live\nuv run python -m checks.backtest --mode live\n")
        violations = "\n".join(init_offline_violations(self.root))
        self.assertIn("must explicitly export AI_PROVIDER=mock", violations)
        self.assertIn("lint_hybrid_ingestion.py", violations)
        self.assertIn("forbidden live/network token", violations)

        self.write("init.sh", "#!/usr/bin/env bash\nexport AI_PROVIDER=mock\nuv run python checks/lint_hybrid_ingestion.py\n")
        self.assertEqual(init_offline_violations(self.root), [])

    def test_spec_and_catalog_enforce_modes_and_sequential_stages(self):
        self.write(
            "docs/references/hybrid_ingestion_v2.md",
            "Stage 1 pymupdf Tesseract Stage 2 Command A Stage 3 Grand Total Decimal Stage 4 <= 5\n",
        )
        self.write("feature_list.json", json.dumps([
            {"id": "ingest-v2-stage1", "mode": "deterministic", "passes": False},
            {"id": "ingest-v2-stage2", "mode": "hybrid", "passes": True},
            {"id": "ingest-v2-stage3", "mode": "deterministic", "passes": False},
            {"id": "ingest-v2-stage4", "mode": "hybrid", "passes": False},
            {"id": "corpus-accounting", "mode": "hybrid", "passes": False},
        ]))
        violations = "\n".join(spec_and_catalog_violations(self.root))
        self.assertIn("'ingest-v2-stage2' cannot pass before 'ingest-v2-stage1'", violations)
