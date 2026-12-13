import json
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
import unittest

from checks.lint_books_imports import violations
from checks.validate_books_oracles import FIXTURES, validate


class BooksImportTests(unittest.TestCase):
    def scan(self, code):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "posting.py").write_text(code)
            return violations(root)

    def test_ai_imports(self):
        for statement in ("import src.ai.gateway as g", "from src import ai",
                          "from ..ai import gateway"):
            with self.subTest(statement=statement):
                self.assertEqual(len(self.scan(statement)), 1)

    def test_float_calls(self):
        for expression in ("float('1.10')", "import builtins\nbuiltins.float('1.10')",
                           "from builtins import float as f\nf('1.10')"):
            with self.subTest(expression=expression):
                self.assertEqual(len(self.scan(expression)), 1)

    def test_clean_and_absent(self):
        self.assertEqual(self.scan("from decimal import Decimal\nx = Decimal('1.10')"), [])
        with TemporaryDirectory() as folder:
            self.assertEqual(violations(Path(folder) / "absent"), [])


class BooksOracleTests(unittest.TestCase):
    def test_corpus(self):
        validate()

    def test_corrupt_controls(self):
        for area in ("opening_balances", "vouchers", "expected_tb", "balanced_wrong_account",
                     "raw_number", "missing_hook", "missing_case", "entity_count"):
            with self.subTest(area=area), TemporaryDirectory() as folder:
                root = Path(folder)
                copytree(FIXTURES, root, dirs_exist_ok=True)
                path = root / "company_sch3_div1_ageing.json"
                case = json.loads(path.read_text())
                if area == "vouchers":
                    case[area][0]["lines"][0]["dr"] = "15000.01"
                elif area in {"opening_balances", "expected_tb"}:
                    case[area][0]["dr"] = "100000.01"
                elif area == "balanced_wrong_account":
                    case["expected_tb"][0]["account"] = "Wrong bank"
                elif area == "raw_number":
                    path.write_text(path.read_text().replace('"15000.00"', '15000.00', 1))
                elif area == "missing_hook":
                    case["as_hooks"].remove("Ageing")
                elif area == "missing_case":
                    path.unlink()
                else:
                    case["entity"] = "llp"
                if area not in {"raw_number", "missing_case"}:
                    path.write_text(json.dumps(case))
                with self.assertRaises(ValueError):
                    validate(root)
