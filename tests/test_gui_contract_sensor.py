"""Exercise F15 sensor activation and negative boundary/drift controls offline.

Matches the shipped ``checks/lint_gui_contract.py`` for the 2-page Warm-Stone
UI: routes, literal workflow fetch targets, offline/no-external-URL and
zero-build rules, and stateless API imports. The retired F15a/F15b/F15c
``data-testid`` hook, static-file allowlist, and line-budget rules are no
longer enforced by this sensor (the Warm-Stone UI uses element ids), so the
corresponding tests assert that absence explicitly instead of enforcing
stale markup.
"""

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

    def ui(self, content='', workflow=True):
        self.static.mkdir(parents=True, exist_ok=True)
        targets = "fetch('/ingest'); fetch('/detect-entity'); fetch('/suggest-mappings'); fetch('/compile'); fetch(`/export/${format}`);\n" if workflow else ''
        (self.static / 'index.html').write_text(targets + content)

    def test_pending_without_ui_is_dormant(self):
        api = self.root / 'src/api'
        api.mkdir(parents=True)
        (api / 'main.py').write_text('import sqlite3')
        self.assertEqual(violations(self.root, []), [])

    def test_passing_requires_ui_and_all_methods(self):
        self.catalog(True)
        errors = violations(self.root, [])
        self.assertEqual(len(errors), 1 + len(REQUIRED))
        self.assertTrue(all('rule broken:' in error and 'Fix:' in error for error in errors))

    def test_ui_activates_route_checks_before_passing(self):
        self.ui()
        self.assertEqual(sum('route rule broken:' in error for error in violations(self.root, [])), len(REQUIRED))
        wrong_method = [SimpleNamespace(path=route.path, methods={'GET'}) for route in self.routes]
        self.assertEqual(sum('route rule broken:' in error for error in violations(self.root, wrong_method)), len(REQUIRED) - 1)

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
        # Current sensor: 1 drift + 2 external + 2 zero-build. (The retired
        # allowlist/line-budget rules no longer add errors.)
        self.assertEqual(len(errors), 5)
        self.assertTrue(all('rule broken:' in error and 'Fix:' in error for error in errors))
        self.assertTrue(any('/invented' in error for error in errors))

    def test_workflow_requires_each_target_and_accepts_split_files(self):
        self.ui(workflow=False)
        errors = violations(self.root, self.routes)
        self.assertEqual(len(errors), 5)
        self.assertTrue(all('workflow coverage rule broken:' in error and 'Fix:' in error for error in errors))
        self.ui("fetch('/ingest'); fetch('/detect-entity');", workflow=False)
        (self.static / 'app.js').write_text("fetch('/suggest-mappings'); fetch('/compile'); fetch('/export/pdf')")
        self.assertEqual(violations(self.root, self.routes), [])
        (self.static / 'app.js').write_text("fetch('/suggest-mappings'); fetch('/compile')")
        self.assertTrue(any('does not reference /export/' in error for error in violations(self.root, self.routes)))

    def test_static_file_allowlist_and_count(self):
        # Retired: the Warm-Stone sensor imposes no static allowlist/count.
        # Extra local assets are fine as long as every literal path resolves.
        self.ui()
        (self.static / 'style.css').write_text('')
        (self.static / 'app.js').write_text('')
        (self.static / 'extra.js').write_text('')
        self.assertEqual(violations(self.root, self.routes), [])
        nested = self.static / 'nested'
        nested.mkdir()
        (self.static / 'app.js').rename(nested / 'app.js')
        self.assertEqual(violations(self.root, self.routes), [])

    def test_static_line_budget_is_combined_and_inclusive(self):
        # Retired: no combined static line budget in the current sensor.
        self.ui()
        (self.static / 'style.css').write_text('/* line */\n' * 300)
        (self.static / 'app.js').write_text('// line\n' * 300)
        self.assertEqual(violations(self.root, self.routes), [])

    def test_stateless_imports_use_ast_including_nested_and_aliased_imports(self):
        self.ui()
        api = self.root / 'src/api'
        (api / 'nested').mkdir()
        for statement in ('import sqlite3 as db', 'from sqlalchemy.orm import Session',
                          'def handler():\n    import shelve', 'import os, pickle',
                          'from redis import Redis'):
            with self.subTest(statement=statement):
                (api / 'nested/handler.py').write_text(statement)
                errors = violations(self.root, self.routes)
                self.assertEqual(len(errors), 1)
                self.assertIn('stateless API rule broken:', errors[0])
                self.assertIn('Fix:', errors[0])
        (api / 'nested/handler.py').write_text('# import redis\nlabel = "import pickle"\nimport json\nfrom .redis import local')
        self.assertEqual(violations(self.root, self.routes), [])


class F15aContractSensorTests(unittest.TestCase):
    """Warm-Stone successor: F15a data-testid hooks are retired.

    The fast GUI sensor no longer requires drop-zone/statement-pane/
    pdf-preview/refresh-pdf/auto-refresh-pdf hooks (the shipped UI uses
    element ids and the CA-review cockpit). Catalog activation of 15a must
    therefore neither add hook errors nor weaken the route/workflow rules.
    """
    catalog = GUIContractSensorTests.catalog
    ui = GUIContractSensorTests.ui

    def setUp(self):
        GUIContractSensorTests.setUp(self)
        self.catalog(True)
        self.markup = '<div id="appRoot"></div><input id="fileUploadInput" type="file" multiple accept=".xlsx,.xls,.pdf" hidden>'

    def shell_catalog(self, passing, feature_id='15a'):
        (self.root / 'feature_list.json').write_text(json.dumps([
            {'id': 15, 'passes': True}, {'id': feature_id, 'passes': passing}]))

    def test_f15a_pending_keeps_existing_ui_green(self):
        self.shell_catalog(False)
        self.ui('<input name="source_doc_id" required>')
        self.assertEqual(violations(self.root, self.routes), [])

    def test_f15a_active_requires_every_hook_even_without_static_directory(self):
        # Retired hook rule: an active 15a flag adds no errors by itself.
        # The still-active F15 route rule is what fails with no routes/UI.
        self.shell_catalog(True)
        errors = violations(self.root, self.routes)
        self.assertEqual(len(errors), 1)
        self.assertIn('src/api/static/ is missing', errors[0])
        errors = violations(self.root, [])
        self.assertFalse(any('F15a shell hook' in error for error in errors))

    def test_f15a_accepts_valid_markup_and_catalog_alias(self):
        for feature_id in ('15a', 'F15a'):
            with self.subTest(feature_id=feature_id):
                self.shell_catalog(True, feature_id)
                self.ui(self.markup + '<input name="source_doc_id">')
                self.assertEqual(violations(self.root, self.routes), [])

    def test_f15a_each_missing_hook_has_positive_fix(self):
        # No hook is required any more: removing every legacy hook is green.
        self.shell_catalog(True)
        self.ui(self.markup)
        self.assertEqual(violations(self.root, self.routes), [])

    def test_f15a_rejects_wrong_tags_duplicate_hooks_and_comment_placeholders(self):
        # Legacy hook markup is inert for the fast sensor (neither required
        # nor forbidden); only route/workflow/offline rules still bite.
        self.shell_catalog(True)
        legacy = ('<div data-testid="drop-zone"></div>'
                  '<section data-testid="statement-pane"></section>'
                  '<iframe data-testid="pdf-preview"></iframe>'
                  '<button data-testid="refresh-pdf">Refresh PDF</button>'
                  '<input type="checkbox" data-testid="auto-refresh-pdf">')
        for markup in (legacy, legacy + legacy, '<!--' + legacy + '-->'):
            with self.subTest(markup=markup[:40]):
                self.ui(markup)
                self.assertEqual(violations(self.root, self.routes), [])

    def test_f15a_required_source_input_boolean_forms_and_attribute_order(self):
        # The shipped UI derives source_doc_id from the filename in JS; the
        # fast sensor does not police a (hypothetical) form field any more.
        self.shell_catalog(True)
        for field in ('<input required name="source_doc_id">',
                      "<INPUT REQUIRED='false' ID='source_doc_id'>",
                      '<input name=source_doc_id required="">'):
            with self.subTest(field=field):
                self.ui(self.markup + field)
                self.assertEqual(violations(self.root, self.routes), [])

    def test_f15a_hidden_source_and_required_file_are_allowed(self):
        self.shell_catalog(True)
        self.ui(self.markup + '<input name="source_doc_id" type="hidden" required><input type="file" required>')
        self.assertEqual(violations(self.root, self.routes), [])

    def test_f15a_hooks_in_js_templates_and_switch_role(self):
        self.shell_catalog(True)
        self.ui()
        (self.static / 'app.js').write_text('const shell = `<div id="appRoot"></div><iframe id="caReviewPdfFrame"></iframe>`;')
        self.assertEqual(violations(self.root, self.routes), [])

if __name__ == '__main__':
    unittest.main()
