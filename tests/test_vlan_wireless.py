"""One-off VLAN lookup/update coverage using fake controllers and isolated SQLite only."""
from contextlib import closing, contextmanager
from copy import deepcopy
from io import StringIO
import json
import os
from pathlib import Path
import socket
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaTransportError
from vlan_wireless import VlanWireless, VlanOmadaReader, resident_vlan
from scripts.omada_vlan_wireless import LocalMaintenance
from scripts import omada_vlan_wireless as runner
from wireless_management import WirelessRejected
from test_site_wireless import SiteController, SITE, MAC
from test_wireless_management import Clock
from test_app_safety import module, job


class VlanWirelessTests(unittest.TestCase):
    def setUp(self):
        self.network = patch('requests.Session.request', side_effect=AssertionError('No live controller access'))
        self.network.start(); self.addCleanup(self.network.stop)
        self.controller = SiteController()
        self.controller.sites = deepcopy(self.controller.sites)
        # Guest traffic is distinct from the resident VLAN in the normal fixture.
        self.controller.raws[MAC]['ssidOverrides'][1]['vlanPoolIds'] = '2000,2001'
        self.clock = Clock()
        self.mark, self.verified = Mock(), Mock()
        self.in_window = False
        @contextmanager
        def window(site, ap):
            self.assertEqual((site, ap), ('site', MAC))
            self.in_window = True
            try: yield
            finally: self.in_window = False
        self.service = VlanWireless(self.controller, lambda: self.controller, 'test-key',
                                   configuration_window=window, on_submit=self.mark, on_verified=self.verified,
                                   sleep=self.clock.sleep, clock=self.clock.now)

    def lookup(self, **options): return self.service.lookup('site', 1043, **options)
    def target(self): return self.lookup()['matches'][0]
    def apply(self, target=None, **changes): return self.service.apply('site', 1043, target or self.target(), **changes)

    def test_signup_configure_resolves_and_applies_in_one_call_without_review(self):
        result = self.service.configure('', 1043, site_name='Test', enabled=True,
                                        name='Signup resident', password='signup-test-password')
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(len(self.controller.writes), 1)
        self.assertEqual(result['target']['ssid_name'], 'Signup resident')
        self.assertEqual(result['target']['enabled'], 1)
        self.assertNotIn('signup-test-password', json.dumps(result))
        self.service.configure('site', 1043, enabled=True, name='Signup resident', password='signup-test-password')
        self.assertEqual(len(self.controller.writes), 1)

    def test_signup_ambiguous_or_missing_target_stops_without_mutation(self):
        self.controller.raws[MAC]['ssidOverrides'][1]['vlanPoolIds'] = '1043,1044'
        with self.assertRaisesRegex(OmadaApiError, 'operator attention'):
            self.service.configure('site', 1043, enabled=True)
        with self.assertRaisesRegex(OmadaApiError, 'operator attention'):
            self.service.configure('site', 2050, enabled=True)
        self.assertEqual(self.controller.writes, [])
        self.mark.assert_not_called()

    def test_signup_target_authorization_denial_prevents_write(self):
        denied = Mock(side_effect=OmadaApiError('Denied target'))
        with self.assertRaisesRegex(OmadaApiError, 'Denied target'):
            self.service.configure('site', 1043, enabled=True, authorize_target=denied)
        denied.assert_called_once()
        self.assertEqual(self.controller.writes, [])

    def test_signup_uncertain_patch_is_not_replayed(self):
        self.controller.after_write = lambda _: (_ for _ in ()).throw(OmadaTransportError('lost'))
        self.assertEqual(self.service.configure('site', 1043, enabled=True)['status'], 'verified')
        self.assertEqual(len(self.controller.writes), 1)

    def test_signup_can_restore_shared_name_and_password_after_customization(self):
        peer = deepcopy(self.controller.raws[MAC]['ssidOverrides'][1])
        bases = deepcopy(self.controller.bases)
        self.service.configure('site', 1043, name='Signup custom', password='custom-signup-password', enabled=True)
        restored = self.service.configure('site', 1043, name='Existing network', password='base-test-password')
        payload = self.controller.writes[-1][2][0]
        self.assertFalse(payload['overrideSsidEnable'])
        self.assertNotIn('overrideSsidName', payload)
        self.assertNotIn('overrideSsidPassword', payload)
        self.assertFalse(payload['overrideVlanEnable'])
        self.assertEqual(restored['target']['ssid_name'], 'Existing network')
        self.assertEqual(restored['target']['enabled'], 1)
        self.assertEqual(self.controller.raws[MAC]['ssidOverrides'][1], peer)
        self.assertEqual(self.controller.bases, bases)
        self.service.configure('site', 1043, name='Existing network', password='base-test-password')
        self.assertEqual(len(self.controller.writes), 2)

    def test_restore_name_only_retains_override_when_custom_password_differs(self):
        self.service.configure('site', 1043, name='Signup custom', password='custom-signup-password')
        self.service.configure('site', 1043, name='Existing network')
        payload = self.controller.writes[-1][2][0]
        self.assertTrue(payload['overrideSsidEnable'])
        self.assertEqual(payload['overrideSsidPassword'], 'custom-signup-password')

    def test_matching_explicit_values_reset_only_for_settings_not_toggle(self):
        raw = self.controller.raws[MAC]['ssidOverrides'][0]
        raw.update(enable=True, ssid='Existing network', psk='base-test-password')
        self.service.configure('site', 1043, enabled=True)
        self.assertTrue(self.controller.writes[-1][2][0]['overrideSsidEnable'])
        self.service.configure('site', 1043, name='Existing network')
        self.assertFalse(self.controller.writes[-1][2][0]['overrideSsidEnable'])
        self.assertEqual(len(self.controller.writes), 2)

    def test_controller_rejection_exposes_numbers_but_never_controller_text_or_password(self):
        writer = Mock()
        writer.last_response_meta = {'status_code': 200}
        writer.last_api_error_meta = {'error_code': -1001, 'message': 'echoed custom-signup-password'}
        writer.patch_ap_wlan_override_config.side_effect = OmadaApiError('echoed custom-signup-password')
        self.service.writer_factory = lambda: writer
        with self.assertRaises(WirelessRejected) as error:
            self.service.configure('site', 1043, name='Signup custom', password='custom-signup-password')
        self.assertEqual((error.exception.http_status, error.exception.error_code), (200, -1001))
        self.assertNotIn('custom-signup-password', str(error.exception))
        self.assertIn('Omada code -1001', str(error.exception))
        writer.patch_ap_wlan_override_config.assert_called_once()
        writer.last_api_error_meta = {'error_code': 'echoed custom-signup-password'}
        self.assertIsNone(WirelessRejected(writer).error_code)

    def test_signup_rechecks_full_vlan_uniqueness_inside_configuration_window(self):
        @contextmanager
        def competing_ap(site, ap):
            second = '11-22-33-44-55-77'
            self.controller.devices.append(dict(self.controller.devices[0], mac=second))
            self.controller.raws[second] = deepcopy(self.controller.raws[MAC])
            self.controller.raws[second]['mac'] = second
            yield
        self.service.configuration_window = competing_ap
        with self.assertRaisesRegex(OmadaApiError, 'unique effective VLAN'):
            self.service.configure('site', 1043, enabled=True)
        self.assertEqual(self.controller.writes, [])
        self.mark.assert_not_called()

    def test_site_name_resolves_to_same_canonical_target_as_id(self):
        by_name = self.service.lookup('', 1043, site_name='Test')
        self.assertEqual(by_name, self.lookup())
        self.assertEqual(self.service.resolve_site(site_name='Test')['siteId'], 'site')
        self.assertEqual(self.service.lookup('site', 1043, site_name='Test'), by_name)

    def test_site_name_supports_apply_with_id_based_lock_and_target(self):
        target = self.service.lookup('', 1043, site_name='Test')['matches'][0]
        result = self.service.apply('', 1043, target, site_name='Test', enabled=True)
        self.assertEqual(result['target']['site_id'], 'site')
        self.assertEqual(self.controller.writes[0][0], 'site')

    def test_missing_or_duplicate_site_names_do_not_read_devices_or_write(self):
        self.controller.list_site_devices = Mock(side_effect=AssertionError('No AP reads before unique site resolution'))
        for name in ('Missing', 'test', 'Tes', 'Test '):
            with self.subTest(name=name), self.assertRaises(OmadaApiError):
                self.service.lookup('', 1043, site_name=name)
        self.controller.sites.append({'siteId': 'duplicate', 'name': 'Test'})
        with self.assertRaises(OmadaApiError): self.service.lookup('', 1043, site_name='Test')
        # An explicit ID still works even if names are duplicated.
        self.assertEqual(self.service.resolve_site('site')['siteId'], 'site')
        self.controller.list_site_devices.assert_not_called()

    def test_conflicting_site_name_and_id_or_duplicate_id_are_rejected(self):
        with self.assertRaisesRegex(OmadaApiError, 'same site'):
            self.service.lookup('other', 1043, site_name='Test')
        with self.assertRaises(OmadaApiError): self.service.lookup('missing', 1043, site_name='Test')
        self.controller.sites.append({'siteId': 'site', 'name': 'Another label'})
        with self.assertRaises(OmadaApiError): self.service.lookup('', 1043, site_name='Test')

    def test_site_name_reassigned_after_lookup_cannot_retarget_apply(self):
        target = self.target()
        self.controller.sites[0]['name'] = 'Renamed'
        self.controller.sites[1]['name'] = 'Test'
        with self.assertRaises(OmadaApiError):
            self.service.apply('', 1043, target, site_name='Test', enabled=True)
        self.assertEqual(self.controller.writes, [])
        self.mark.assert_not_called()

    def test_site_name_change_while_waiting_for_lock_blocks_apply(self):
        target = self.target()
        @contextmanager
        def change_while_waiting(site, ap):
            self.controller.sites[0]['name'] = 'Renamed'
            self.controller.sites[1]['name'] = 'Test'
            yield
        self.service.configuration_window = change_while_waiting
        with self.assertRaisesRegex(OmadaApiError, 'another site'):
            self.service.apply('', 1043, target, site_name='Test', enabled=True)
        self.assertEqual(self.controller.writes, [])
        self.mark.assert_not_called()

    def test_lookup_uses_effective_vlan_not_names_or_unused_pool_fields(self):
        self.controller.devices[0]['name'] = 'Whatever the portal calls this unit'
        self.controller.bases['ssid-a']['name'] = 'Different SSID convention'
        self.controller.raws[MAC]['ssidOverrides'][0]['vlanPoolIds'] = '3000'
        result = self.lookup()
        self.assertEqual(result['status'], 'resolved')
        self.assertEqual(result['matches'][0]['ssid_name'], 'Different SSID convention')
        self.assertEqual(self.controller.writes, [])
        text = json.dumps(result)
        self.assertNotIn('base-test-password', text)
        self.assertNotIn('custom-guest-password', text)

    def test_combined_update_is_one_patch_preserving_peer_vlan_and_management(self):
        original = deepcopy(self.controller.raws[MAC])
        bases = deepcopy(self.controller.bases)
        self.mark.side_effect = lambda binding: self.assertTrue(self.in_window)
        result = self.apply(enabled=True, name='Portal resident', password='replacement-password')
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(len(self.controller.writes), 1)
        self.assertEqual(self.controller.raws[MAC]['ssidOverrides'][1], original['ssidOverrides'][1])
        self.assertFalse(self.controller.raws[MAC]['ssidOverrides'][0]['vlanEnable'])
        self.assertEqual(self.controller.raws[MAC]['ipSetting'], original['ipSetting'])
        self.assertEqual(self.controller.bases, bases)
        self.assertTrue(self.controller.raws[MAC]['ssidOverrides'][0]['ssidEnable'])
        self.mark.assert_called_once(); self.verified.assert_called_once()
        self.assertNotIn('replacement-password', json.dumps(result))

    def test_toggle_preserves_inheritance_and_repeat_needs_no_write(self):
        result = self.apply(enabled=True)
        self.assertFalse(self.controller.writes[0][2][0]['overrideSsidEnable'])
        self.apply(target=result['target'], enabled=True)
        self.assertEqual(len(self.controller.writes), 1)
        self.assertEqual(self.verified.call_count, 2)

    def test_password_only_preserves_name_and_enabled(self):
        before = self.target()
        result = self.apply(target=before, password='replacement-password')
        self.assertEqual(result['target']['ssid_name'], before['ssid_name'])
        self.assertEqual(result['target']['enabled'], before['enabled'])

    def test_explicit_vlan_overrides_shared_vlan(self):
        raw = self.controller.raws[MAC]['ssidOverrides'][0]
        raw.update(vlanEnable=True, vlanId=2050, vlanPoolIds='')
        self.assertEqual(self.lookup()['status'], 'not_found')
        self.assertEqual(self.service.lookup('site', 2050)['status'], 'resolved')

    def test_multiple_aps_require_explicit_identity_not_first_match(self):
        second = '11-22-33-44-55-77'
        self.controller.devices.append(dict(self.controller.devices[0], mac=second))
        self.controller.raws[second] = deepcopy(self.controller.raws[MAC])
        self.controller.raws[second]['mac'] = second
        result = self.lookup()
        self.assertEqual(result['status'], 'ambiguous')
        self.assertEqual(len(result['matches']), 2)
        self.assertEqual(self.lookup(ap_mac=MAC)['status'], 'resolved')

    def test_multiple_ssids_and_multi_vlan_pool_are_ambiguous(self):
        self.controller.raws[MAC]['ssidOverrides'][1]['vlanPoolIds'] = '1043,1044'
        self.assertEqual(self.lookup()['status'], 'ambiguous')
        self.assertEqual(self.lookup(ap_mac=MAC, ssid_id='ssid-b')['status'], 'ambiguous')
        self.assertEqual(self.lookup(ap_mac=MAC, ssid_id='ssid-a')['status'], 'resolved')

    def test_unknown_active_pool_blocks_incomplete_lookup(self):
        self.controller.raws[MAC]['ssidOverrides'][1]['vlanPoolIds'] = 'opaque-pool-id'
        with self.assertRaisesRegex(OmadaApiError, 'numeric VLANs'):
            self.lookup()

    def test_unreadable_ap_does_not_become_a_unique_match(self):
        second = '11-22-33-44-55-77'
        self.controller.devices.append(dict(self.controller.devices[0], mac=second))
        original = self.controller.get_ap_wireless_settings
        def read(site, ap):
            if ap == second: raise OmadaApiError('Unreadable AP')
            return original(site, ap)
        self.controller.get_ap_wireless_settings = read
        with self.assertRaisesRegex(OmadaApiError, 'Unreadable'):
            self.lookup()
        self.assertEqual(self.lookup(ap_mac=MAC)['status'], 'resolved')

    def test_restricted_and_invalid_vlans_and_wrong_site_are_rejected(self):
        for value in (1, 102, 112, 0, 4095, True, '1043', 1043.0):
            with self.subTest(value=value), self.assertRaises(OmadaApiError): resident_vlan(value)
        self.assertEqual(self.service.lookup('other', 1043)['status'], 'not_found')
        with self.assertRaises(OmadaApiError): self.service.lookup('', 1043)

    def test_drift_vlan_and_forged_binding_block_write(self):
        for key, value in [('revision', 'forged'), ('entry_id', 999), ('wlan_id', 'wrong')]:
            target = self.target(); target[key] = value
            with self.assertRaises(OmadaApiError): self.apply(target=target, enabled=True)
        target = self.target()
        self.controller.bases['ssid-a']['vlanId'] = 2050
        with self.assertRaises(OmadaApiError): self.apply(target=target, enabled=True)
        self.assertEqual(self.controller.writes, [])
        self.mark.assert_not_called()

    def test_second_preflight_drift_and_persistence_failure_send_no_patch(self):
        target = self.target(); real = self.controller.get_ap_wireless_settings; calls = 0
        def drift(site, ap):
            nonlocal calls
            calls += 1
            if calls == 3: self.controller.raws[MAC]['ssidOverrides'][1]['ssidEnable'] = False
            return real(site, ap)
        self.controller.get_ap_wireless_settings = drift
        with self.assertRaisesRegex(OmadaApiError, 'during preflight'):
            self.apply(target=target, enabled=True)
        self.assertEqual(self.controller.writes, [])
        self.controller.get_ap_wireless_settings = real
        self.mark.side_effect = OmadaApiError('Persistence failed')
        with self.assertRaisesRegex(OmadaApiError, 'Persistence failed'):
            self.apply(enabled=True)
        self.assertEqual(self.controller.writes, [])

    def test_lost_response_is_read_back_without_replay(self):
        self.controller.after_write = lambda _: (_ for _ in ()).throw(OmadaTransportError('lost'))
        self.assertEqual(self.apply(enabled=True)['status'], 'verified')
        self.assertEqual(len(self.controller.writes), 1)

    def test_after_write_peer_drift_stops_and_keeps_managed_marker(self):
        self.controller.after_write = lambda c: c.raws[MAC]['ssidOverrides'][1].update(ssidEnable=False)
        with self.assertRaisesRegex(OmadaApiError, 'Another SSID'):
            self.apply(enabled=True)
        self.assertEqual(len(self.controller.writes), 1)
        self.mark.assert_called_once(); self.verified.assert_not_called()

    def test_no_coordination_or_bad_inputs_or_offline_ap_blocks_apply(self):
        target = self.target()
        bare = VlanWireless(self.controller, lambda: self.controller, 'test-key')
        with self.assertRaisesRegex(OmadaApiError, 'hooks'):
            bare.apply('site', 1043, target, enabled=True)
        for options in ({'enabled': 'false'}, {'password': ''}, {'name': 'x' * 33}, {}):
            with self.subTest(options=options), self.assertRaises(OmadaApiError): self.apply(target=target, **options)
        self.controller.devices[0].update(status=0, detailStatus=0)
        with self.assertRaises(OmadaApiError): self.apply(enabled=True)
        self.assertEqual(self.controller.writes, [])

    def test_two_consecutive_verifications_are_required(self):
        original = self.controller.get_ap_wireless_settings
        reads_after_write = []
        def record(site, ap):
            if self.controller.writes: reads_after_write.append(ap)
            return original(site, ap)
        self.controller.get_ap_wireless_settings = record
        self.apply(enabled=True)
        self.assertEqual(len(reads_after_write), 2)


class CompleteInventoryTests(unittest.TestCase):
    def test_truncated_repeated_changing_and_invalid_inventory_are_rejected(self):
        scenarios = [
            [{'data': [{'id': 1}], 'totalRows': 2}, {'data': [], 'totalRows': 2}],
            [{'data': [{'id': 1}], 'totalRows': 2}] * 2,
            [{'data': [{'id': 1}], 'totalRows': 2}, {'data': [{'id': 2}], 'totalRows': 3}],
            [{'data': [None], 'totalRows': 1}],
        ]
        for results in scenarios:
            reader = object.__new__(VlanOmadaReader)
            reader.base_url = 'https://not-a-controller.invalid'
            reader._access_token = lambda: 'fake-token'
            reader._request = Mock(side_effect=[{'result': value} for value in results])
            with self.subTest(results=results), self.assertRaises(OmadaApiError): reader._get_pages('/fake')


class SignupRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='signup-cli-tests-')
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'settings.json'
        self.settings = {'controller': {'read_client_secret': 'fake-controller-secret'},
                         'defaults': {'site_name': 'Test', 'vlan': 1043, 'enabled': True,
                                      'ssid_name': 'Signup resident', 'password': 'signup-test-password'}}
        self.controller = SiteController()
        self.controller.sites = deepcopy(self.controller.sites)
        self.controller.raws[MAC]['ssidOverrides'][1]['vlanPoolIds'] = '2000,2001'
        self.clock = Clock()
        @contextmanager
        def window(site, ap): yield
        self.maintenance = Mock(window=window, mark=Mock(), verified=Mock())
        self.reader = Mock(return_value=self.controller)
        def service(reader, writer, secret, **hooks):
            return VlanWireless(reader, writer, secret, sleep=self.clock.sleep, clock=self.clock.now, **hooks)
        patches = [patch.dict(os.environ, {}, clear=True), patch.object(runner, 'load_dotenv'),
                   patch.object(runner, 'VlanOmadaReader', self.reader),
                   patch.object(runner, 'OmadaWriteClient', return_value=self.controller),
                   patch.object(runner, 'LocalMaintenance', return_value=self.maintenance),
                   patch.object(runner, 'VlanWireless', side_effect=service),
                   patch('requests.Session.request', side_effect=AssertionError('No live controller calls'))]
        for item in patches:
            item.start(); self.addCleanup(item.stop)

    def invoke(self, extra=(), customer=None):
        self.path.write_text(json.dumps(self.settings), encoding='utf-8')
        output = StringIO()
        with patch('sys.stdout', output), patch('sys.stdin', StringIO(json.dumps(customer))):
            code = runner.main(['--config', str(self.path), *extra])
        text = output.getvalue()
        self.assertNotIn('signup-test-password', text)
        self.assertNotIn('fake-controller-secret', text)
        return code, json.loads(text)

    def test_config_only_runs_automatically_and_omitted_key_is_generated_in_memory(self):
        code, result = self.invoke()
        self.assertEqual((code, result['status']), (0, 'verified'))
        self.assertEqual(result['target']['ssid_name'], 'Signup resident')
        self.assertEqual(len(self.controller.writes), 1)
        self.assertNotIn('revision_key', json.loads(self.path.read_text())['controller'])

    def test_customer_stdin_replaces_defaults_without_password_arguments_or_prompts(self):
        code, result = self.invoke(['--request-stdin'], {'vlan': 1043, 'ssid_name': 'Customer network',
                                                       'password': 'signup-test-password', 'enabled': False})
        self.assertEqual((code, result['status']), (0, 'verified'))
        self.assertEqual(result['target']['ssid_name'], 'Customer network')
        self.assertEqual(result['target']['enabled'], 0)

    def test_cli_overrides_blank_vlan_and_replaces_default_site_name(self):
        self.settings['defaults']['vlan'] = None
        self.settings['defaults']['site_name'] = 'Wrong default'
        code, result = self.invoke(['--site-id', 'site', '--vlan', '1043', '--enabled', 'false'])
        self.assertEqual((code, result['status']), (0, 'verified'))
        self.assertEqual(result['target']['enabled'], 0)

    def test_optional_lookup_remains_read_only(self):
        code, result = self.invoke(['lookup'])
        self.assertEqual((code, result['status']), (0, 'resolved'))
        self.assertEqual(self.controller.writes, [])
        self.maintenance.mark.assert_not_called()

    def test_invalid_controller_urls_stop_before_controller_access_without_echoing_values(self):
        for url in ('controller.example:8043', 'https//controller.example:8043',
                    'https://controller.example:bad', 'https://controller.example:0',
                    'https://user:signup-test-password@controller.example:8043',
                    'https://controller.example:8043/?key=signup-test-password'):
            with self.subTest(url=url):
                self.settings['controller']['base_url'] = url
                code, result = self.invoke(['lookup'])
                self.assertEqual(code, 2)
                self.assertIn('controller.base_url', result['message'])
                self.assertIn('https://', result['message'])
                self.reader.assert_not_called()

    def test_full_https_controller_url_and_blank_env_fallback_are_accepted(self):
        for url in ('https://controller.example:8043', ''):
            with self.subTest(url=url):
                self.settings['controller']['base_url'] = url
                code, result = self.invoke(['lookup'])
                self.assertEqual((code, result['status']), (0, 'resolved'))
        self.assertEqual(self.controller.writes, [])

    def test_app_controller_uses_app_credentials_and_ignores_json_endpoint(self):
        self.settings['controller']['base_url'] = 'public-controller.example:8043'
        os.environ['OMADA_API_BASE_URL'] = 'https://app-controller.example:8043'
        os.environ['OMADA_CLIENT_SECRET'] = 'app-reader-secret'
        def reader():
            self.assertEqual(os.environ['OMADA_API_BASE_URL'], 'https://app-controller.example:8043')
            self.assertEqual(os.environ['OMADA_CLIENT_SECRET'], 'app-reader-secret')
            return self.controller
        self.reader.side_effect = reader
        code, result = self.invoke(['--app-controller', 'lookup'])
        self.assertEqual((code, result['status']), (0, 'resolved'))
        self.assertEqual(self.controller.writes, [])
        self.maintenance.mark.assert_not_called()

    def test_bad_signup_and_missing_vlan_report_attention_before_controller_access(self):
        self.settings['defaults']['vlan'] = None
        code, result = self.invoke()
        self.assertEqual(code, 2)
        self.assertTrue(result['needs_attention'])
        self.reader.assert_not_called()
        code, result = self.invoke(['--request-stdin'], {'vlan': 1043, 'unexpected': 'signup-test-password'})
        self.assertEqual(code, 2)
        self.reader.assert_not_called()

    def test_ambiguous_signup_reports_attention_without_configuration_write(self):
        self.controller.raws[MAC]['ssidOverrides'][1]['vlanPoolIds'] = '1043,1044'
        code, result = self.invoke()
        self.assertEqual(code, 2)
        self.assertTrue(result['needs_attention'])
        self.assertEqual(self.controller.writes, [])

    def test_invalid_secret_file_is_rejected_without_echoing_its_contents(self):
        self.settings['controller']['read_client_secret'] = {'wrong_type': 'signup-test-password'}
        code, result = self.invoke()
        self.assertEqual(code, 2)
        self.reader.assert_not_called()

    def test_rejected_signup_returns_safe_numeric_error_metadata_without_replaying(self):
        def reject(*args):
            self.controller.last_response_meta = {'status_code': 200}
            self.controller.last_api_error_meta = {'error_code': -1001, 'message': 'signup-test-password'}
            raise OmadaApiError('signup-test-password')
        self.controller.patch_ap_wlan_override_config = Mock(side_effect=reject)
        code, result = self.invoke()
        self.assertEqual(code, 2)
        self.assertEqual((result['http_status'], result['error_code']), (200, -1001))
        self.controller.patch_ap_wlan_override_config.assert_called_once()


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='vlan-maintenance-tests-')
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'queue.sqlite3'
        previous = module.DB_PATH
        try:
            module.DB_PATH = str(self.path); module.initialize_db()
            with module.db_connection() as db:
                values = job(); columns = ','.join(values)
                db.execute(f"INSERT INTO unit_jobs({columns}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))
        finally: module.DB_PATH = previous
        self.maintenance = LocalMaintenance(self.path)
        locks = patch('controller_coordination.LOCK_DIRECTORY', Path(self.temp.name) / 'locks')
        locks.start(); self.addCleanup(locks.stop)

    def test_active_run_and_conflicting_ownership_are_rejected(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO provision_runs(job_id,status,created_at) VALUES (1,'queued','test')")
        with self.assertRaisesRegex(OmadaApiError, 'Queued/running'):
            with self.maintenance.window('site', MAC): pass
        self.assertIsNone(self.maintenance.db)

    def test_known_unit_managed_before_submission_history_unchanged_and_no_password_saved(self):
        binding = {'site_id': 'site', 'ap_mac': MAC, 'vlan': 1043, 'wlan_id': 'g', 'ssid_id': 's',
                   'entry_id': 7, 'ssid_name': 'Resident custom', 'enabled': 1, 'revision': 'fake-hmac'}
        with closing(sqlite3.connect(self.path)) as db, db:
            before = db.execute('SELECT * FROM unit_jobs').fetchall()
        with self.maintenance.window('site', MAC):
            self.maintenance.mark(binding)
            with closing(sqlite3.connect(self.path)) as db, db:
                self.assertEqual(db.execute('SELECT managed,state FROM unit_wireless').fetchone(), (1, 'needs_review'))
            self.maintenance.verified(binding)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT * FROM unit_jobs').fetchall(), before)
            self.assertEqual(db.execute('SELECT managed,state,ssid_name FROM unit_wireless').fetchone(), (1, 'verified', 'Resident custom'))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM provision_runs').fetchone()[0], 0)

    def test_idle_app_can_stay_open_without_port_probing_or_reservation(self):
        with patch('socket.socket', side_effect=AssertionError('No app port probing or reservation')):
            with self.maintenance.window('site', MAC):
                self.assertIsNotNone(self.maintenance.db)
        self.assertIsNone(self.maintenance.db)

    def test_duplicate_saved_ownership_and_mismatched_resident_vlan_block(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE unit_jobs SET resident_vlan=2050")
        with self.maintenance.window('site', MAC):
            with self.assertRaisesRegex(OmadaApiError, 'resident VLAN conflicts'):
                self.maintenance.mark({'site_id': 'site', 'ap_mac': MAC, 'vlan': 1043})
        with closing(sqlite3.connect(self.path)) as db, db:
            values = job(); values['unit'] = 'Other saved unit'
            columns = ','.join(values)
            db.execute(f"INSERT INTO unit_jobs({columns}) VALUES ({','.join('?' for _ in values)})", tuple(values.values()))
        with self.assertRaisesRegex(OmadaApiError, 'Conflicting'):
            with self.maintenance.window('site', MAC): pass

    def test_external_ap_does_not_create_unit_or_history_records(self):
        binding = {'site_id': 'site', 'ap_mac': '11-22-33-44-55-77', 'vlan': 2050, 'wlan_id': 'g',
                   'ssid_id': 's', 'entry_id': 7, 'ssid_name': 'External', 'enabled': 1, 'revision': 'fake-hmac'}
        with self.maintenance.window('site', binding['ap_mac']):
            self.maintenance.mark(binding); self.maintenance.verified(binding)
        with closing(sqlite3.connect(self.path)) as db, db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM unit_jobs').fetchone()[0], 1)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM unit_wireless').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM provision_runs').fetchone()[0], 0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM provision_events').fetchone()[0], 0)


if __name__ == '__main__': unittest.main()
