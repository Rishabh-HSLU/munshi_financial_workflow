"""Fast offline acceptance tests; never start an app or Chrome."""
import base64
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from checks import check_ui_legibility as sensor


class LegibilityTests(unittest.TestCase):
    def setUp(self):
        self.trace = {'layer': 'ui_legibility', 'status': 'fail', 'console_errors': [],
                      'page_errors': [], 'http_errors': [], 'http_responses': [],
                      'dom_checks': [], 'screenshots': []}
        self.cdp = sensor.CDP.__new__(sensor.CDP)
        self.cdp.trace = self.trace
        self.dom = {'text': 'Ready for CA review', 'hooks': {}}

    def test_clean_f15_passes(self):
        self.assertTrue(sensor.assess(self.trace, self.dom, False))

    def test_console_error_fails(self):
        self.cdp.event({'method': 'Runtime.consoleAPICalled', 'params': {'type': 'error', 'args': [{'value': 'broken'}]}})
        self.assertFalse(sensor.assess(self.trace, self.dom, False))
        self.assertEqual(self.trace['dom_checks'][0]['status'], 'fail')

    def test_uncaught_exception_fails(self):
        self.cdp.event({'method': 'Runtime.exceptionThrown', 'params': {'exceptionDetails': {'text': 'TypeError'}}})
        self.assertFalse(sensor.assess(self.trace, self.dom, False))

    def test_http_500_fails(self):
        self.cdp.event({'method': 'Network.responseReceived', 'params': {'response': {'url': '/compile', 'status': 500}}})
        self.assertFalse(sensor.assess(self.trace, self.dom, False))
        self.assertEqual(self.trace['http_errors'][0]['url'], '/compile')

    def test_http_404_and_transport_failures(self):
        for event in [
            {'method': 'Network.responseReceived', 'params': {'response': {'url': '/missing', 'status': 404}}},
            {'method': 'Network.loadingFailed', 'params': {'errorText': 'ERR_CONNECTION_REFUSED'}},
        ]:
            with self.subTest(event=event):
                self.cdp.event(event)
                self.assertFalse(sensor.assess(self.trace, self.dom, False))

    def test_raw_json_dump_fails(self):
        for text in ['Upload failed: {"detail":"invalid"}', 'Error: {\n "detail" : []}']:
            with self.subTest(text=text):
                self.assertFalse(sensor.assess(self.trace, {'text': text}, False))
                failed = [c for c in self.trace['dom_checks'] if c['status'] == 'fail']
                self.assertEqual(failed[0]['name'], 'raw-json')

    def test_initial_raw_json_is_not_lost_after_upload(self):
        self.trace['initial_dom'] = {'text': '{"detail":"startup failure"}'}
        self.assertFalse(sensor.assess(self.trace, self.dom, False))

    def test_missing_f15a_hooks_fail(self):
        self.assertFalse(sensor.assess(self.trace, self.dom, True))
        failed = {c['name'] for c in self.trace['dom_checks'] if c['status'] == 'fail'}
        self.assertTrue(set(sensor.F15A_HOOKS) <= failed)

    def strict_dom(self):
        dom = {'text': 'Ready', 'footers': [], 'hooks': {
            hook: {'count': 1, 'visible': True, 'typed': True, 'left': 20, 'right': 680,
                   'top': 100, 'bottom': 900,
                   'loaded_pdf': True, 'label': 'Refresh PDF' if hook == 'refresh-pdf' else 'Auto-refresh'}
            for hook in sensor.F15A_HOOKS}}
        dom['hooks']['pdf-preview'].update(left=700, right=1400)
        return dom

    def test_footer_overlap_rejects_each_pane_in_both_snapshots(self):
        for hook in ('statement-pane', 'pdf-preview'):
            for phase in ('initial', 'after-upload'):
                for element in ('#status', 'footer', '#sticky-summary'):
                    with self.subTest(hook=hook, phase=phase, element=element):
                        dom = self.strict_dom()
                        initial = self.strict_dom()
                        self.trace['initial_dom'] = initial
                        snapshot = initial if phase == 'initial' else dom
                        pane = snapshot['hooks'][hook]
                        snapshot['footers'] = [dict(element=element, visible=True,
                            left=pane['left'] + 10, right=pane['right'] - 10, top=880, bottom=930)]
                        self.assertFalse(sensor.assess(self.trace, dom, True))
                        failed = [c for c in self.trace['dom_checks'] if c['status'] == 'fail']
                        self.assertEqual([c['name'] for c in failed], [f'footer-clear-{hook}'])
                        self.assertIn(f'{phase}: {element}', failed[0]['fix'])

    def test_footer_geometry_allows_clear_edges_hidden_and_absent_footers(self):
        for geometry in (
            dict(left=0, right=1440, top=900, bottom=950),  # Touching bottom edge.
            dict(left=680, right=700, top=100, bottom=900),  # Between the panes.
            dict(left=0, right=1440, top=0, bottom=100),  # Above both panes.
            dict(left=0, right=1440, top=880, bottom=930, visible=False),
        ):
            with self.subTest(geometry=geometry):
                dom = self.strict_dom()
                dom['footers'] = [dict(element='#status', **(dict(visible=True) | geometry))]
                self.assertTrue(sensor.assess(self.trace, dom, True))

    def test_footer_overlap_checked_without_strict_mode(self):
        dom = self.strict_dom()
        dom['footers'] = [dict(element='#status', visible=True,
                               left=0, right=1440, top=880, bottom=930)]
        self.assertFalse(sensor.assess(self.trace, dom, False))

    def test_hidden_panes_do_not_overlap_footer(self):
        dom = self.strict_dom()
        for hook in ('statement-pane', 'pdf-preview'):
            dom['hooks'][hook]['visible'] = False
        dom['footers'] = [dict(element='#status', visible=True,
                               left=0, right=1440, top=880, bottom=930)]
        self.assertTrue(sensor.assess(self.trace, dom, False))

    def test_visible_loaded_split_shell_passes(self):
        self.assertTrue(sensor.assess(self.trace, self.strict_dom(), True))

    def test_hidden_wrong_type_duplicate_or_unloaded_fails(self):
        for field, value in [('visible', False), ('typed', False), ('count', 2), ('loaded_pdf', False)]:
            with self.subTest(field=field):
                dom = self.strict_dom()
                dom['hooks']['pdf-preview'][field] = value
                self.assertFalse(sensor.assess(self.trace, dom, True))

    def test_warm_stone_shell_satisfies_strict_without_f15a_hooks(self):
        dom = {'text': 'Clients Prior client Open', 'hooks': {}, 'warm_stone': True,
               'shell': {sid: {'count': 1, 'visible': sid != 'fileUploadInput'}
                         for sid in ('appRoot', 'fileUploadInput', 'navDashboardBtn',
                                     'navWorkspaceBtn', 'costPill')}}
        self.assertTrue(sensor.assess(self.trace, dom, True))
        dom['shell']['appRoot'] = {'count': 0, 'visible': False}
        self.assertFalse(sensor.assess(self.trace, dom, True))
        failed = [c['name'] for c in self.trace['dom_checks'] if c['status'] == 'fail']
        self.assertEqual(failed, ['warm-stone-appRoot'])

    def test_catalog_auto_activation(self):
        self.assertTrue(sensor.strict_enabled([{'id': 'F15a', 'passes': True}]))
        self.assertFalse(sensor.strict_enabled([{'id': 'F15a', 'passes': False}]))

    def test_mocked_cdp_collects_events_before_reply(self):
        self.cdp.sequence = 0
        self.cdp.send = Mock()
        self.cdp.receive = Mock(side_effect=[
            {'method': 'Runtime.consoleAPICalled', 'params': {'type': 'error'}},
            {'id': 1, 'result': {'result': {'value': 'Ready'}}},
        ])
        self.assertEqual(self.cdp.js('document.body.innerText'), 'Ready')
        self.assertFalse(sensor.assess(self.trace, self.dom, False))

    def test_mocked_screenshot_is_saved(self):
        self.cdp.call = Mock(return_value={'data': base64.b64encode(b'PNG evidence').decode()})
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(sensor, 'OUT', Path(folder)), patch.object(sensor, 'ROOT', Path(folder).parent):
                self.cdp.screenshot('01_initial.png')
                self.assertEqual((Path(folder) / '01_initial.png').read_bytes(), b'PNG evidence')
                self.assertEqual(len(self.trace['screenshots']), 1)

    def test_websocket_fragmentation_and_ping(self):
        payload = json.dumps({'id': 1}).encode()
        frames = bytes([1, 3]) + payload[:3] + b'\x89\x01x' + bytes([128, len(payload)-3]) + payload[3:]
        self.cdp.buffer = frames
        self.cdp.send = Mock()
        self.assertEqual(self.cdp.receive(), {'id': 1})
        self.cdp.send.assert_called_once_with(b'x', 10)


if __name__ == '__main__':
    unittest.main()
