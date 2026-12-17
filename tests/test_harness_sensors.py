import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest

from checks.lint_agent_docs import allowlist_violations, LINE_CAP, documented_paths, hygiene_violations, tree_violations
from checks.lint_backtest_isolation import fixture_terms, source_violations
from checks.lint_output_hygiene import output_violations


class HarnessSensorsTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def write(self, path, content=""):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")

    def test_output_hygiene_allows_flat_periods_fixtures_and_references(self):
        self.write("tests/fixtures/backtest/sample/manifest.json", "{}")
        self.write("tests/fixtures/input.xls")
        self.write("docs/references/template.pdf")
        self.write("docs/references/horizontal_tshape_bs.png")
        for period in ("2023-03-31", "2024-03-31"):
            for extension in ("pdf", "xlsx", "csv"):
                self.write(f"reports/backtest_drafts/sample/statement-{period}.{extension}")
        self.assertEqual(output_violations(self.root), [])

    def test_output_hygiene_rejects_duplicates_nested_empty_folders_and_strays(self):
        self.write("tests/fixtures/backtest/sample/manifest.json", "{}")
        for path in ("reports/backtest_drafts/sample/old-period/statement.pdf",
                     "reports/backtest_drafts/sample-copy/statement-2024-03-31.pdf",
                     "reports/backtest_drafts/sample/statement-2024-02-30.csv",
                     "reports/craft/statement.xlsx", "exports/statement.PDF",
                     "docs/stray.csv"):
            self.write(path)
        (self.root / "reports/backtest_drafts/sample/empty-duplicate").mkdir()
        violations = output_violations(self.root)
        for text in ("Nested/duplicate export folder", "Unknown/duplicate case folder",
                     "Noncanonical export", "Stray export: reports/craft/statement.xlsx",
                     "Stray export: exports/statement.PDF", "Stray export: docs/stray.csv",
                     "Stray export folder: exports", "empty-duplicate"):
            self.assertTrue(any(text in violation for violation in violations), (text, violations))

    def test_case_ids_and_names_are_detected_without_flagging_generic_ledgers(self):
        self.write("backtest/raw/raw_only.pdf")
        self.write("backtest/live_case/manifest.json", json.dumps({
            "entity_name": "Example Trading Ltd.",
            "party_names": ["Named Supplier"],
            "partner_ratios": {"Named Partner": "100"},
            "inputs": [{"mock_rows": [{"account_name": "Share Capital"}]}],
        }))
        self.write("backtest/archive/expected.json", json.dumps({
            "case_id": "archived_case",
            "entity_name": "Archive Company",
        }))
        self.write("src/clean.py", "HEAD = 'Share Capital'\nOTHER = 'Unnamed Supplier'")
        self.write("src/leak.py", "# Example Trading Ltd.\n"
                   "aliases = ('nAmEd-sUpPlIeR', 'NAMED PARTNER', 'Archive Company')\n"
                   "cases = ('LIVE_CASE', 'raw_only', 'archived_case')")

        case_ids, names = fixture_terms(self.root / "backtest")
        self.assertEqual(case_ids, {"live_case", "raw_only", "archived_case"})
        self.assertEqual(source_violations(self.root / "src", case_ids, names), [
            "src/leak.py: case ID 'archived_case'",
            "src/leak.py: case ID 'live_case'",
            "src/leak.py: case ID 'raw_only'",
            "src/leak.py: fixture name 'Archive Company'",
            "src/leak.py: fixture name 'Example Trading Ltd.'",
            "src/leak.py: fixture name 'Named Partner'",
            "src/leak.py: fixture name 'Named Supplier'",
        ])

    def test_map_rejects_new_and_dead_paths(self):
        self.write("src/engine/current.py")
        self.write("surprise/file.txt")
        self.write(".venv/local.py")
        guide = """```text
reports/
src/
└── engine/
    └── old.py
deleted/
```
"""
        self.assertEqual(tree_violations(self.root, documented_paths(guide)), [
            "Undocumented path: src/engine/current.py",
            "Undocumented path: surprise",
            "Documented directory is missing: deleted",
            "Documented file is missing: src/engine/old.py",
        ])
        with self.assertRaisesRegex(ValueError, f"under {LINE_CAP} lines"):
            documented_paths(guide + "\n" * LINE_CAP)

    def test_allowlist_rejects_stray_docs_and_directories(self):
        self.write("docs/old/guide.md")
        self.write("scratch/notes.markdown")
        violations = "\n".join(allowlist_violations(self.root))
        for expected in ("Unapproved top-level directory: scratch", "Unapproved docs directory: docs/old", "Unapproved Markdown document: scratch/notes.markdown"):
            self.assertIn(expected, violations)

    def test_allowlist_allows_frontend_and_prunes_node_build_dirs(self):
        self.write("frontend/AGENTS.md")
        self.write("frontend/node_modules/x/README.md")
        self.write("frontend/dist/assets/notes.md")
        self.assertEqual(allowlist_violations(self.root), [])

    def test_hygiene_checks_ignored_strays_and_tracked_reports(self):
        subprocess.run(["git", "init", "--quiet"], check=True, cwd=self.root)
        self.write(".gitignore", "/reports/\n*.log\n")
        self.write("checks/session.log")
        self.write("tests/debug/response.json")
        self.write("reports/debug/response.json")
        self.write("reports/accidentally_tracked.json")
        subprocess.run(["git", "add", "-f", "reports/accidentally_tracked.json"], check=True, cwd=self.root)
        self.assertEqual(hygiene_violations(self.root), [
            "Move generated debug/report file to reports/: checks/session.log",
            "Move generated debug/report file to reports/: tests/debug/response.json",
            "Remove generated file from the Git index: reports/accidentally_tracked.json",
        ])
        self.write(".gitignore", "*.log\n")
        self.assertIn("Git must ignore reports/. Add '/reports/' to .gitignore.", hygiene_violations(self.root))
