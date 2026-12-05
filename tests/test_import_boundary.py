import ast
import unittest
from pathlib import Path

from checks.lint_engine_imports import imports_ai


class EngineImportBoundaryTests(unittest.TestCase):
    def test_reports_absolute_ai_import(self):
        tree = ast.parse("from ai.models import Result\nimport src.ai.pipeline")
        violations = imports_ai(Path.cwd() / "src/engine/example.py", tree)

        self.assertEqual(len(violations), 2)

    def test_allows_other_imports(self):
        tree = ast.parse("from .models import Result\nimport src.export")

        self.assertEqual(imports_ai(Path.cwd() / "src/engine/example.py", tree), [])

    def test_reports_named_and_relative_ai_imports_in_exporters(self):
        tree = ast.parse("from src import ai as provider\nfrom ... import ai\nfrom ...ai import gateway")
        self.assertEqual(len(imports_ai(Path.cwd() / "src/export/nested/example.py", tree)), 3)


if __name__ == "__main__":
    unittest.main()
