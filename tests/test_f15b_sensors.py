"""Pending F15b contracts tested offline, without starting Chrome or an API."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from checks import check_ui_legibility as live
from checks.lint_gui_contract import F15B_HOOKS, REQUIRED, violations


class F15bMarkupTests(unittest.TestCase):
    def test_gate_activation_and_each_hook_contract(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            static = root / 'src/api/static'
            static.mkdir(parents=True)
            routes = [SimpleNamespace(path=path, methods={method}) for method, path in REQUIRED]
            workflow = "fetch('/ingest');fetch('/detect-entity');fetch('/suggest-mappings');fetch('/compile');fetch('/export/pdf');"
            def inspect(markup, passing, feature_id='15b'):
                (root / 'feature_list.json').write_text(json.dumps([
                    {'id': 15, 'passes': True}, {'id': feature_id, 'passes': passing}]))
                (static / 'index.html').write_text(workflow + markup)
                return violations(root, routes)
            valid = '<p data-testid="attention-strip"></p><section data-testid="attention-list"></section>'
            self.assertEqual(inspect('', False), [])
            self.assertEqual(len(inspect('', True)), 2)
            self.assertEqual(inspect(valid, True, 'F15b'), [])
            for hook in F15B_HOOKS:
                for bad in (valid.replace(f'data-testid="{hook}"', ''),
                            valid + f'<div data-testid="{hook}"></div>',
                            valid.replace(f'<p data-testid="{hook}"></p>', f'<input data-testid="{hook}">') if hook == 'attention-strip'
                            else valid.replace('<section', '<input').replace('</section>', ''),
                            f'<!-- {valid} -->',
                            f'const fake = \'data-testid="{hook}"\';'):
                    with self.subTest(hook=hook, markup=bad):
                        self.assertTrue(inspect(bad, True))
            for hook, tags in F15B_HOOKS.items():
                for tag in tags:
                    markup = ''.join(f'<{tag if h == hook else "div"} data-testid="{h}"></{tag if h == hook else "div"}>' for h in F15B_HOOKS)
                    self.assertEqual(inspect(markup, True), [])


class F15bLegibilityTests(unittest.TestCase):
    def setUp(self):
        self.trace = {'console_errors': [], 'page_errors': [], 'http_errors': [],
                      'f15b': {name: True for name in ('grouped-attention', 'refresh-click', 'auto-refresh-toggle', 'jump-to-line')}}
        self.dom = {'text': '3 items need your attention', 'hooks': {
            hook: {'count': 1, 'visible': True, 'typed': True} for hook in F15B_HOOKS}}

    def test_pending_is_dormant_and_catalog_activation_is_independent(self):
        self.assertTrue(live.assess(self.trace, {}, False))
        for feature_id in ('15b', 'F15b'):
            self.assertTrue(live.strict_enabled([{'id': feature_id, 'passes': True}], '15b'))
            self.assertFalse(live.strict_enabled([{'id': feature_id, 'passes': False}], '15b'))
            self.assertFalse(live.strict_enabled([{'id': feature_id, 'passes': True}]))
        self.assertFalse(live.strict_enabled([{'id': '15a', 'passes': True}], '15b'))

    def test_complete_attention_and_interactions_pass(self):
        self.assertTrue(live.assess(self.trace, self.dom, False, True))

    def test_each_missing_or_failed_behavior_rejects(self):
        for name in self.trace['f15b']:
            for missing in (False, True):
                with self.subTest(name=name, missing=missing):
                    trace = deepcopy(self.trace)
                    if missing:
                        del trace['f15b'][name]
                    else:
                        trace['f15b'][name] = False
                    self.assertFalse(live.assess(trace, self.dom, False, True))
                    self.assertEqual([c['name'] for c in trace['dom_checks'] if c['status'] == 'fail'], [name])

    def test_each_hook_rejects_hidden_duplicate_wrong_type_and_absent(self):
        for hook in F15B_HOOKS:
            for field, value in [('visible', False), ('count', 2), ('typed', False), ('count', 0)]:
                dom = deepcopy(self.dom)
                dom['hooks'][hook][field] = value
                self.assertFalse(live.assess(self.trace, dom, False, True))
            dom = deepcopy(self.dom)
            del dom['hooks'][hook]
            self.assertFalse(live.assess(self.trace, dom, False, True))

    def test_browser_driver_clicks_and_waits_for_both_pdf_replacements(self):
        cdp = Mock()
        cdp.js.side_effect = [True, 'blob:one', None, True, False, None, True,
                              'blob:two', None, True, None, False, True]
        live.exercise_f15b(cdp, self.trace)
        self.assertTrue(all(self.trace['f15b'].values()))
        self.assertEqual(cdp.wait.call_count, 2)
        commands = [call.args[0] for call in cdp.js.call_args_list]
        self.assertIn("document.querySelector('[data-testid=refresh-pdf]').click()", commands)
        self.assertEqual(commands.count("document.querySelector('[data-testid=auto-refresh-pdf]').click()"), 2)

    def test_cli_explicit_and_catalog_activation(self):
        for arguments, passing in [(['--strict-f15b'], False), ([], True), ([], False)]:
            with TemporaryDirectory() as directory:
                root = Path(directory)
                (root / 'feature_list.json').write_text(json.dumps([{'id': '15b', 'passes': passing}]))
                with patch.object(live, 'ROOT', root), patch.object(live, 'OUT', root / 'evidence'), patch.object(live, 'run') as run:
                    live.main(arguments)
                    self.assertEqual(run.call_args.args[3], passing or bool(arguments))
