"""Prepared profile-key path: fake controllers and isolated test fixtures only."""
from contextlib import contextmanager
from copy import deepcopy
import json
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaTransportError
from profile_password import ProfilePasswordChange, audit_private_profile
from test_site_wireless import SiteController, SITE, MAC
from test_app_safety import module
from test_wireless_management import Clock
from site_wireless import read_site_ap
from wireless_management import WirelessRejected


NEW_KEY = 'profile-new-test-key'


class ProfileController(SiteController):
    omadac_id = 'controller'

    def __init__(self):
        super().__init__(multiple=False)
        self.groups[0]['resource'] = 0
        self.bases['ssid-a'].update(band=3, broadcast=True, enable11r=False,
                                    guestNetEnable=False, mloEnable=False, pmfMode=3)
        self.bases['ssid-a']['pskSetting'].update(versionPsk=2, encryptionPsk=3, gikRekeyPskEnable=False)
        self.profile_after_write = None

    def list_ssids(self, site, group):
        return [{'ssidId': 'ssid-a'}] if group == 'group' else []

    def _write(self, method, path, payload):
        self.writes.append((method, path, deepcopy(payload)))
        self.bases['ssid-a'].update(deepcopy(payload))
        if self.profile_after_write:
            self.profile_after_write(self)


class ProfilePasswordTests(unittest.TestCase):
    def setUp(self):
        self.network = patch('requests.Session.request', side_effect=AssertionError('No live controller access'))
        self.network.start(); self.addCleanup(self.network.stop)
        self.controller = ProfileController()
        self.clock = Clock()
        self.secret = 'isolated-profile-test-secret'
        self.entered = False
        self.mark = Mock()
        @contextmanager
        def window(site, key):
            self.assertEqual((site, key), ('site', MAC))
            self.entered = True
            try: yield
            finally: self.entered = False
        self.mark.side_effect = lambda binding: self.assertTrue(self.entered)
        self.writer_factory = Mock(return_value=self.controller)
        self.change = ProfilePasswordChange(self.controller, self.writer_factory, module, self.secret,
                                            configuration_window=window, on_submit=self.mark,
                                            sleep=self.clock.sleep, clock=self.clock.now)

    def plan(self):
        ap = read_site_ap(self.controller, module, SITE, MAC)
        binding = ap.public('ssid-a', self.secret)
        return self.change.prepare(binding, binding['revision'], NEW_KEY, NEW_KEY)

    def apply(self, plan=None):
        return self.change.apply(plan or self.plan(), allow_profile_update=True)

    def test_not_enabled_by_default_and_writer_is_not_created(self):
        plan = self.plan()
        with self.assertRaisesRegex(OmadaApiError, 'not enabled'): self.change.apply(plan)
        self.writer_factory.assert_not_called()
        self.mark.assert_not_called()
        self.assertEqual(self.controller.writes, [])

    def test_public_plan_and_repr_never_expose_keys(self):
        plan = self.plan()
        public = json.dumps(plan.public())
        self.assertNotIn(NEW_KEY, public + repr(plan))
        self.assertNotIn('base-test-password', public + repr(plan))
        self.assertEqual(plan.public()['ssid_name'], 'Existing network')
        self.assertEqual(plan.public()['affected_ap_count'], 1)

    def test_single_profile_patch_changes_key_only_and_verifies_twice(self):
        before_base = deepcopy(self.controller.bases['ssid-a'])
        before_raw = deepcopy(self.controller.raws[MAC])
        after,_ = self.apply()
        expected = deepcopy(before_base); expected['pskSetting']['securityKey'] = NEW_KEY
        self.assertEqual(after.bases['ssid-a'], expected)
        self.assertEqual(after.effective('ssid-a'), ('Existing network', NEW_KEY, False))
        self.assertEqual(self.controller.raws[MAC], before_raw)
        self.assertEqual(len(self.controller.writes), 1)
        self.assertTrue(self.controller.writes[0][1].endswith('/update-basic-config'))
        self.mark.assert_called_once()

    def test_existing_enabled_state_is_retained(self):
        self.controller.raws[MAC]['ssidOverrides'][0]['ssidEnable'] = True
        after,_ = self.apply()
        self.assertTrue(after.effective('ssid-a')[2])

    def test_template_and_unknown_profile_ownership_block_prepare(self):
        for resource in (1, 2, None, False):
            self.controller.groups[0]['resource'] = resource
            with self.subTest(resource=resource), self.assertRaisesRegex(OmadaApiError, 'locally owned'): self.plan()
        self.assertEqual(self.controller.writes, [])

    def test_shared_with_a_second_ap_blocks_even_if_it_is_offline(self):
        key = '11-22-33-44-55-77'
        self.controller.devices.append({'mac': key, 'name': 'Other AP', 'type': 'ap', 'status': 0})
        self.controller.raws[key] = dict(self.controller.raws[MAC], mac=key)
        with self.assertRaisesRegex(OmadaApiError, 'another AP'): self.plan()
        self.writer_factory.assert_not_called()

    def test_an_unreadable_other_ap_assignment_blocks_exclusivity(self):
        key = '11-22-33-44-55-77'
        self.controller.devices.append({'mac': key, 'type': 'ap', 'status': 1})
        original = self.controller.get_ap_detail
        self.controller.get_ap_detail = lambda site, ap: {} if ap == key else original(site, ap)
        with self.assertRaisesRegex(OmadaApiError, 'unreadable'): self.plan()
        self.assertEqual(self.controller.writes, [])

    def test_multi_ssid_and_cross_group_ssid_membership_block(self):
        self.controller.list_ssids = lambda site, group: [{'ssidId': 'ssid-a'}, {'ssidId': 'second'}]
        with self.assertRaises(OmadaApiError): self.plan()
        self.controller.list_ssids = lambda site, group: [{'ssidId': 'ssid-a'}]
        self.controller.groups.append({'wlanId': 'other', 'resource': 0})
        with self.assertRaisesRegex(OmadaApiError, 'cannot share'): self.plan()

    def test_existing_ap_name_or_key_override_blocks(self):
        self.controller.raws[MAC]['ssidOverrides'][0]['enable'] = True
        with self.assertRaisesRegex(OmadaApiError, 'existing AP'): self.plan()
        self.assertEqual(self.controller.writes, [])

    def test_management_vlan_and_masked_key_are_blocked(self):
        for vlan in (1, 102, 112):
            self.controller.bases['ssid-a']['vlanId'] = vlan
            with self.subTest(vlan=vlan), self.assertRaises(OmadaApiError): self.plan()
        self.controller.bases['ssid-a']['vlanId'] = 1043
        self.controller.bases['ssid-a']['pskSetting']['securityKey'] = '********'
        with self.assertRaisesRegex(OmadaApiError, 'masked'): self.plan()

    def test_stale_revision_or_preflight_key_drift_blocks(self):
        plan = self.plan()
        self.controller.bases['ssid-a']['pskSetting']['securityKey'] = 'external-new-test-key'
        with self.assertRaisesRegex(OmadaApiError, 'preflight'): self.apply(plan)
        self.assertEqual(self.controller.writes, [])

    def test_new_ap_binding_after_prepare_blocks_before_write(self):
        plan = self.plan()
        key = '11-22-33-44-55-77'
        self.controller.devices.append({'mac': key, 'type': 'ap', 'status': 1})
        self.controller.raws[key] = dict(self.controller.raws[MAC], mac=key)
        with self.assertRaisesRegex(OmadaApiError, 'another AP'): self.apply(plan)
        self.mark.assert_not_called()

    def test_active_job_window_or_customization_guard_failure_sends_no_write(self):
        plan = self.plan()
        self.mark.side_effect = OmadaApiError('Durable marker unavailable')
        with self.assertRaisesRegex(OmadaApiError, 'marker'): self.apply(plan)
        self.writer_factory.assert_not_called()

    def test_lost_success_response_is_reconciled_without_replay(self):
        self.controller.profile_after_write = lambda _: (_ for _ in ()).throw(OmadaTransportError('timeout'))
        after,_ = self.apply()
        self.assertEqual(after.effective('ssid-a')[1], NEW_KEY)
        self.assertEqual(len(self.controller.writes), 1)

    def test_lost_unapplied_write_does_not_replay_or_claim_success(self):
        def lost(method, path, payload):
            self.controller.writes.append(('lost', path))
            raise OmadaTransportError('timeout')
        self.controller._write = lost
        with self.assertRaisesRegex(OmadaApiError, 'did not verify'): self.apply()
        self.assertEqual(len(self.controller.writes), 1)

    def test_non_key_profile_or_ap_drift_stops_without_rollback(self):
        self.controller.profile_after_write = lambda c: c.bases['ssid-a'].update(broadcast=False)
        with self.assertRaisesRegex(OmadaApiError, 'Non-password'): self.apply()
        self.assertEqual(len(self.controller.writes), 1)

    def test_rejection_exposes_codes_without_secret_text(self):
        self.controller.last_response_meta = {'status_code': 200}
        self.controller.last_api_error_meta = {'error_code': -1001, 'message': NEW_KEY}
        self.controller._write = Mock(side_effect=OmadaApiError(NEW_KEY))
        with self.assertRaises(WirelessRejected) as result: self.apply()
        self.assertNotIn(NEW_KEY, str(result.exception))
        self.assertIn('Omada code -1001', str(result.exception))
        self.controller._write.assert_called_once()

    def test_incomplete_security_and_modified_plan_are_blocked(self):
        del self.controller.bases['ssid-a']['pskSetting']['versionPsk']
        with self.assertRaisesRegex(OmadaApiError, 'incomplete'): self.plan()
        self.controller.bases['ssid-a']['pskSetting']['versionPsk'] = 2
        plan = self.plan()
        plan.payload['broadcast'] = False
        with self.assertRaisesRegex(OmadaApiError, 'modified'): self.apply(plan)
        self.assertEqual(self.controller.writes, [])

    def test_window_rejecting_active_work_blocks_all_writes(self):
        plan = self.plan()
        @contextmanager
        def blocked_window(*args):
            raise OmadaApiError('Active provisioning blocks profile maintenance')
            yield
        self.change.window = blocked_window
        with self.assertRaisesRegex(OmadaApiError, 'Active provisioning'): self.apply(plan)
        self.mark.assert_not_called()
        self.writer_factory.assert_not_called()


if __name__ == '__main__':
    unittest.main()
