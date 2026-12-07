"""Exercise F15 sensor activation and negative boundary/drift controls offline."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace

from checks.lint_gui_contract import F15A_HOOKS, REQUIRED, violations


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
        self.assertEqual(len(errors), 7)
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
        self.ui()
        (self.static / 'style.css').write_text('')
        (self.static / 'app.js').write_text('')
        self.assertEqual(violations(self.root, self.routes), [])
        (self.static / 'extra.js').write_text('')
        errors = violations(self.root, self.routes)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all('Fix:' in error for error in errors))
        (self.static / 'extra.js').unlink()
        nested = self.static / 'nested'
        nested.mkdir()
        (self.static / 'app.js').rename(nested / 'app.js')
        self.assertTrue(any('allowlist rule broken:' in error for error in violations(self.root, self.routes)))

    def test_static_line_budget_is_combined_and_inclusive(self):
        self.ui()
        (self.static / 'style.css').write_text('/* line */\n' * 300)
        (self.static / 'app.js').write_text('// line\n' * 299)
        self.assertEqual(violations(self.root, self.routes), [])
        (self.static / 'app.js').write_text('// line\n' * 300)
        errors = violations(self.root, self.routes)
        self.assertEqual(len(errors), 1)
        self.assertIn('601 lines', errors[0])
        self.assertIn('Fix:', errors[0])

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
    catalog = GUIContractSensorTests.catalog
    ui = GUIContractSensorTests.ui

    def setUp(self):
        GUIContractSensorTests.setUp(self)
        self.catalog(True)
        self.markup = '''<div data-testid="drop-zone"></div>
<section data-testid='statement-pane'></section>
<iframe data-testid="pdf-preview"></iframe>
<button data-testid="refresh-pdf">Refresh PDF</button>
<input type="checkbox" data-testid="auto-refresh-pdf">'''

    def shell_catalog(self, passing, feature_id='15a'):
        (self.root / 'feature_list.json').write_text(json.dumps([
            {'id': 15, 'passes': True}, {'id': feature_id, 'passes': passing}]))

    def test_f15a_pending_keeps_existing_ui_green(self):
        self.shell_catalog(False)
        self.ui('<input name="source_doc_id" required>')
        self.assertEqual(violations(self.root, self.routes), [])

    def test_f15a_active_requires_every_hook_even_without_static_directory(self):
        self.shell_catalog(True)
        errors = violations(self.root, self.routes)
        self.assertEqual(sum('F15a shell hook' in error for error in errors), 5)
        self.assertTrue(all('Fix:' in error for error in errors))

    def test_f15a_accepts_valid_markup_and_catalog_alias(self):
        for feature_id in ('15a', 'F15a'):
            with self.subTest(feature_id=feature_id):
                self.shell_catalog(True, feature_id)
                self.ui(self.markup + '<input name="source_doc_id">')
                self.assertEqual(violations(self.root, self.routes), [])

    def test_f15a_each_missing_hook_has_positive_fix(self):
        self.shell_catalog(True)
        for hook in F15A_HOOKS:
            with self.subTest(hook=hook):
                self.ui(self.markup.replace(f'data-testid="{hook}"', '').replace(f"data-testid='{hook}'", ''))
                errors = violations(self.root, self.routes)
                self.assertEqual(len(errors), 1)
                self.assertIn(hook, errors[0])
                self.assertIn('Fix: add', errors[0])

    def test_f15a_rejects_wrong_tags_duplicate_hooks_and_comment_placeholders(self):
        self.shell_catalog(True)
        for markup in (
            self.markup.replace('<iframe', '<div').replace('</iframe>', '</div>'),
            self.markup.replace('<button', '<span').replace('</button>', '</span>'),
            self.markup.replace('type="checkbox"', 'type="text"'),
            self.markup + '<div data-testid="drop-zone"></div>',
            '<!--' + self.markup + '-->',
            'const hookNames = ' + json.dumps(list(F15A_HOOKS)),
        ):
            with self.subTest(markup=markup):
                self.ui(markup)
                errors = violations(self.root, self.routes)
                self.assertTrue(errors)
                self.assertTrue(all('F15a shell hook rule broken:' in e and 'Fix: add' in e for e in errors))

    def test_f15a_required_source_input_boolean_forms_and_attribute_order(self):
        self.shell_catalog(True)
        for field in ('<input required name="source_doc_id">',
                      "<INPUT REQUIRED='false' ID='source_doc_id'>",
                      '<input name=source_doc_id required="">'):
            with self.subTest(field=field):
                self.ui(self.markup + field)
                errors = violations(self.root, self.routes)
                self.assertEqual(len(errors), 1)
                self.assertIn('Fix: remove the required attribute', errors[0])

    def test_f15a_hidden_source_and_required_file_are_allowed(self):
        self.shell_catalog(True)
        self.ui(self.markup + '<input name="source_doc_id" type="hidden" required><input type="file" required>')
        self.assertEqual(violations(self.root, self.routes), [])

    def test_f15a_hooks_in_js_templates_and_switch_role(self):
        self.shell_catalog(True)
        self.ui()
        (self.static / 'app.js').write_text('const shell = `' + self.markup.replace(
            '<input type="checkbox" data-testid="auto-refresh-pdf">',
            '<button role="switch" data-testid="auto-refresh-pdf">Auto-refresh PDF</button>') + '`;')
        self.assertEqual(violations(self.root, self.routes), [])

if __name__ == '__main__':
    unittest.main()
