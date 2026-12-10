from copy import deepcopy
import json
import unittest
from unittest.mock import Mock

from omada_api import OmadaApiError, OmadaTransportError
from test_app_safety import module, job
from wireless_management import (
    WirelessValidation, apply_wireless_change, read_wireless, validate_settings,
)


OLD_PASSWORD = 'old-test-password'
NEW_PASSWORD = 'new-test-password'


class FakeWirelessController:
    def __init__(self, unit=None):
        self.job = deepcopy(unit or job())
        self.groups = [{'wlanId': 'wlan-unit', 'name': self.job['unit']}]
        self.records = [{'ssidId': 'ssid-unit'}]
        self.ssid = {'ssidId': 'ssid-unit', 'name': self.job['unit'], 'security': 3,
                     'vlanEnable': True, 'vlanId': self.job['resident_vlan'], 'band': 3,
                     'broadcast': True, 'pmfMode': 3, 'mloEnable': False,
                     'pskSetting': {'securityKey': OLD_PASSWORD, 'versionPsk': 2},
                     'rateControl': {'enable': False}}
        self.ap = {'wlanId': 'wlan-unit', 'managementVlan': None, 'ipSetting': {'mode': 'dhcp'}}
        self.entries = [{'ssidId': 'ssid-unit', 'ssidEntryId': 7, 'ssidName': self.job['unit'],
                         'ssidPassword': OLD_PASSWORD, 'ssidEnable': False, 'security': 3,
                         'vlanEnable': False, 'band': 3}]
        self.devices = [
            {'mac': self.job['ap_confirmed_mac'], 'type': 'ap', 'name': self.job['unit'] + '_AP', 'status': 1, 'detailStatus': 14},
            {'mac': self.job['switch_mac'], 'type': 'switch', 'name': self.job['unit'], 'status': 1, 'detailStatus': 14},
        ]
        self.writes = []
        self.override_reads = 0
        self.on_read = None
        self.on_write = None

    def list_sites(self):
        return [{'name': self.job['site_name'], 'siteId': self.job['site_id']}]

    def list_site_devices(self, *_):
        return deepcopy(self.devices)

    def list_wlan_groups(self, *_):
        return deepcopy(self.groups)

    def get_ap_detail(self, *_):
        return deepcopy(self.ap)

    def list_ssids(self, *_):
        return deepcopy(self.records)

    def get_ssid_detail(self, *_):
        return deepcopy(self.ssid)

    def list_lan_networks(self, *_):
        return [{'id': 'resident', 'name': self.job['unit'] + '_VLAN', 'vlan': self.job['resident_vlan'],
                 'purpose': 0, 'vlanType': 0}]

    def get_ap_wlan_override_config(self, *_):
        self.override_reads += 1
        if self.on_read:
            self.on_read(self)
        return {'ssidOverrides': deepcopy(self.entries)}

    def patch_ap_wlan_override_config(self, site, ap_mac, payload):
        self.writes.append((site, ap_mac, deepcopy(payload)))
        entry = payload[0]
        self.entries[0].update(ssidName=entry['overrideSsidName'], ssidPassword=entry['overrideSsidPassword'],
                               ssidEnable=entry['ssidEnable'], vlanEnable=entry['overrideVlanEnable'])
        if entry['overrideVlanEnable']:
            self.entries[0]['vlanId'] = entry['vlanId']
        if self.on_write:
            self.on_write(self)


class Clock:
    def __init__(self):
        self.value = 0

    def now(self):
        return self.value

    def sleep(self, seconds):
        self.value += seconds


class WirelessManagementTests(unittest.TestCase):
    def setUp(self):
        self.job = job()
        self.controller = FakeWirelessController(self.job)
        self.secret = 'test-only-revision-key'
        self.clock = Clock()

    def binding(self):
        snapshot = read_wireless(self.controller, module, self.job)
        return {**snapshot.public(), 'site_id': self.job['site_id'], 'ap_mac': self.job['ap_confirmed_mac'],
                'revision': snapshot.revision(self.job, self.secret)}

    def apply(self, binding=None, **options):
        binding = binding or self.binding()
        return apply_wireless_change(self.controller, lambda: self.controller, module, self.job,
                                     binding, binding['revision'], self.secret,
                                     sleep=self.clock.sleep, clock=self.clock.now, **options)

    def test_enable_disable_affect_only_the_assigned_ap_and_are_idempotent(self):
        shared = deepcopy(self.controller.ssid)
        management = deepcopy(self.controller.ap)
        snapshot, _ = self.apply(operation='toggle', enabled=True)
        self.assertTrue(snapshot.enabled)
        self.assertEqual(self.controller.writes[0][0:2], ('site', self.job['ap_confirmed_mac']))
        self.assertEqual(self.controller.writes[0][2][0]['overrideVlanEnable'], False)
        self.assertEqual(self.controller.ssid, shared)
        self.assertEqual(self.controller.ap, management)
        self.apply(operation='toggle', enabled=True)
        self.assertEqual(len(self.controller.writes), 1)
        snapshot, _ = self.apply(operation='toggle', enabled=False)
        self.assertFalse(snapshot.enabled)
        self.assertEqual(len(self.controller.writes), 2)

    def test_rename_and_password_keep_enabled_state_and_shared_settings(self):
        before = deepcopy(self.controller.ssid)
        snapshot, _ = self.apply(operation='settings', name='Resident network', password=NEW_PASSWORD, confirmation=NEW_PASSWORD)
        self.assertEqual(snapshot.name, 'Resident network')
        self.assertEqual(snapshot.password, NEW_PASSWORD)
        self.assertFalse(snapshot.enabled)
        self.assertEqual(self.controller.ssid, before)
        public = json.dumps(snapshot.public())
        self.assertNotIn(OLD_PASSWORD, public)
        self.assertNotIn(NEW_PASSWORD, public)
        self.assertNotIn(NEW_PASSWORD, repr(snapshot))

    def test_blank_password_keeps_current_key_and_toggle_keeps_custom_name(self):
        self.apply(operation='settings', name='Custom SSID', password=NEW_PASSWORD, confirmation=NEW_PASSWORD)
        snapshot, _ = self.apply(operation='settings', name='Changed name')
        self.assertEqual(snapshot.password, NEW_PASSWORD)
        snapshot, _ = self.apply(operation='toggle', enabled=True)
        self.assertEqual((snapshot.name, snapshot.password), ('Changed name', NEW_PASSWORD))

    def test_explicit_resident_vlan_override_is_preserved(self):
        self.controller.entries[0].update(vlanEnable=True, vlanId=self.job['resident_vlan'])
        self.apply(operation='toggle', enabled=True)
        payload = self.controller.writes[0][2][0]
        self.assertIs(payload['overrideVlanEnable'], True)
        self.assertEqual(payload['vlanId'], self.job['resident_vlan'])

    def test_wrong_vlan_ap_group_and_extra_ssids_block_all_writes(self):
        cases = (
            lambda c: c.entries[0].update(vlanEnable=True, vlanId=102),
            lambda c: c.ssid.update(vlanId=112),
            lambda c: c.ap.update(wlanId='other-group'),
            lambda c: c.entries.append(dict(c.entries[0], ssidEntryId=8)),
            lambda c: c.records.append({'ssidId': 'other-ssid'}),
        )
        for change in cases:
            self.controller = FakeWirelessController(self.job)
            change(self.controller)
            with self.assertRaises(OmadaApiError):
                self.apply(operation='toggle', enabled=True)
            self.assertEqual(self.controller.writes, [])

    def test_stale_revision_detects_external_password_change(self):
        binding = self.binding()
        self.controller.entries[0]['ssidPassword'] = 'external-test-password'
        with self.assertRaisesRegex(OmadaApiError, 'changed since'):
            self.apply(binding, operation='toggle', enabled=True)
        self.assertEqual(self.controller.writes, [])

    def test_preflight_drift_blocks_write(self):
        binding = self.binding()
        def drift(controller):
            if controller.override_reads == 3:
                controller.entries[0]['ssidName'] = 'External rename'
        self.controller.on_read = drift
        with self.assertRaisesRegex(OmadaApiError, 'during preflight'):
            self.apply(binding, operation='toggle', enabled=True)
        self.assertEqual(self.controller.writes, [])

    def test_uncertain_response_is_reconciled_without_replaying_write(self):
        def timeout(_):
            raise OmadaTransportError('timeout')
        self.controller.on_write = timeout
        snapshot, _ = self.apply(operation='toggle', enabled=True)
        self.assertTrue(snapshot.enabled)
        self.assertEqual(len(self.controller.writes), 1)
        self.assertGreaterEqual(self.controller.override_reads, 5)

    def test_unapplied_write_is_not_reported_success_or_replayed(self):
        binding = self.binding()
        writer = Mock()
        writer.patch_ap_wlan_override_config.side_effect = OmadaTransportError('timeout')
        with self.assertRaisesRegex(OmadaApiError, 'may have applied'):
            apply_wireless_change(self.controller, lambda: writer, module, self.job, binding,
                                  binding['revision'], self.secret, operation='toggle', enabled=True,
                                  clock=self.clock.now, sleep=self.clock.sleep)
        writer.patch_ap_wlan_override_config.assert_called_once()

    def test_rejected_write_does_not_echo_custom_password(self):
        def reject(_):
            raise OmadaApiError('Invalid securityKey=' + NEW_PASSWORD)
        self.controller.on_write = reject
        with self.assertRaises(OmadaApiError) as caught:
            self.apply(operation='settings', name='New SSID', password=NEW_PASSWORD, confirmation=NEW_PASSWORD)
        self.assertNotIn(NEW_PASSWORD, str(caught.exception))
        self.assertEqual(len(self.controller.writes), 1)

    def test_unrelated_drift_after_write_stops_without_another_write(self):
        for change in (lambda c: c.ssid.update(broadcast=False),
                       lambda c: c.ap.update(managementVlan=102)):
            self.controller = FakeWirelessController(self.job)
            self.controller.on_write = change
            with self.assertRaisesRegex(OmadaApiError, 'changed'):
                self.apply(operation='toggle', enabled=True)
            self.assertEqual(len(self.controller.writes), 1)

    def test_former_control_uses_the_normal_wireless_guards(self):
        self.job.update(site_name='Bayswater', building='2', apartment='101',unit='BLDG-2_APT-101',resident_vlan=1042)
        self.controller=FakeWirelessController(self.job)
        snapshot,_=self.apply(operation='toggle',enabled=True)
        self.assertTrue(snapshot.enabled)
        self.assertEqual(len(self.controller.writes),1)

    def test_validation_handles_utf8_password_confirmation_and_blank_keep(self):
        validate_settings('é' * 16)
        validate_settings('Home Wi-Fi', '', '')
        for values in (('é' * 17, '', ''), ('', '', ''), ('bad\nname', '', ''),
                       ('Home', 'short', 'short'), ('Home', NEW_PASSWORD, 'different'),
                       ('Home', 'passwordé', 'passwordé')):
            with self.assertRaises(WirelessValidation):
                validate_settings(*values)


if __name__ == '__main__':
    unittest.main()
