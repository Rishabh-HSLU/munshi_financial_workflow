"""Exercise F15 sensor activation and negative boundary/drift controls offline."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace

from checks.lint_gui_contract import REQUIRED, violations


class GUIContractSensorTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.catalog(False)
        self.routes = [SimpleNamespace(path=path, methods={method}) for method, path in REQUIRED]
        self.static = self.root / 'src/api/static'

    def catalog(self, passing):
        (self.root / 'feature_list.json').write_text(json.dumps([{'id': 15, 'passes': passing}]))

    def ui(self, content=''):
        self.static.mkdir(parents=True, exist_ok=True)
        (self.static / 'index.html').write_text(content)

    def test_pending_without_ui_is_dormant(self):
        self.assertEqual(violations(self.root, []), [])

    def test_passing_requires_ui_and_all_methods(self):
        self.catalog(True)
        errors = violations(self.root, [])
        self.assertEqual(len(errors), 1 + len(REQUIRED))
        self.assertTrue(all('rule broken:' in error and 'Fix:' in error for error in errors))

    def test_ui_activates_route_checks_before_passing(self):
        self.ui()
        self.assertEqual(len(violations(self.root, [])), len(REQUIRED))
        wrong_method = [SimpleNamespace(path=route.path, methods={'GET'}) for route in self.routes]
        self.assertEqual(len(violations(self.root, wrong_method)), len(REQUIRED) - 1)

    def test_registered_paths_templates_queries_and_local_assets(self):
        self.ui('''<script src="/static/app.js"></script>
fetch('/detect-entity'); fetch(`/export/${ format }?allow_draft=true`);''')
        (self.static / 'app.js').write_text("fetch('/compile')")
        self.assertEqual(violations(self.root, self.routes), [])

    def test_variable_and_relative_fetch_targets_cannot_bypass_drift_check(self):
        self.ui("fetch(endpoint); fetch('compile'); axios.post(url, body)")
        errors = violations(self.root, self.routes)
        self.assertEqual(len(errors), 1)  # Same actionable rule deduplicated per file.
        self.assertIn('inspectable API rule broken:', errors[0])

    def test_nested_build_artifacts_external_links_and_path_drift(self):
        self.ui('''fetch('/invented'); <script src="https://cdn.example/a.js"></script>''')
        nested = self.static / 'nested'
        nested.mkdir()
        (nested / 'node_modules').mkdir()
        (nested / 'package.json').write_text('{}')
        (nested / 'style.css').write_text('@import url(//cdn.example/a.css);')
        errors = violations(self.root, self.routes)
        self.assertEqual(len(errors), 5)
        self.assertTrue(all('rule broken:' in error and 'Fix:' in error for error in errors))
        self.assertTrue(any('/invented' in error for error in errors))


if __name__ == '__main__':
    unittest.main()
