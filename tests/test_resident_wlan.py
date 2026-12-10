"""Reference-free creation uses an isolated database and a stateful fake controller."""

from copy import deepcopy
from pathlib import Path
import os
import tempfile
import unittest
from unittest.mock import patch

from omada_api import OmadaApiError, OmadaTransportError
from resident_wlan import resident_ssid_payload
from test_app_safety import module, job


PASSWORD = 'resident-test-key'


class EmptySiteController:
    def __init__(self, selected):
        self.job = selected
        self.groups, self.ssid, self.entries, self.writes, self.detail_reads = [], None, [], [], 0
        self.ap_group = 'default-group'
        self.on_create = self.on_detail = None
        self.networks = [{'id':'resident', 'purpose':0, 'vlanType':0,
                          'vlan':selected['resident_vlan'], 'name':selected['unit'] + '_VLAN'}]
        self.devices = [{'type':kind, 'mac':selected[field], 'status':1, 'detailStatus':14,
                         'name':selected['unit'] + suffix}
                        for kind, field, suffix in (('switch','switch_mac',''), ('ap','ap_confirmed_mac','_AP'))]

    def list_sites(self):
        return [{'siteId':self.job['site_id'], 'name':self.job['site_name']}]

    def list_site_devices(self, site):
        assert site == self.job['site_id']
        return deepcopy(self.devices)

    def list_lan_networks(self, site):
        assert site == self.job['site_id']
        return deepcopy(self.networks)

    def list_wlan_groups(self, site):
        assert site == self.job['site_id']
        return deepcopy(self.groups)

    def list_site_ssids(self, site):
        assert site == self.job['site_id']
        return self.list_ssids(site, 'new-group') if self.ssid else []

    def list_ssids(self, site, group):
        assert (site, group) == (self.job['site_id'], 'new-group')
        return [{'ssidId':'new-ssid', 'name':self.ssid['name'], 'wlanId':group}] if self.ssid else []

    def create_wlan_group(self, site, name):
        assert (site, name) == (self.job['site_id'], self.job['unit'])
        self.writes.append('create group')
        self.groups.append({'wlanId':'new-group', 'name':name})

    def create_ssid(self, site, group, payload):
        assert (site, group) == (self.job['site_id'], 'new-group')
        self.writes.append('create SSID')
        self.ssid = deepcopy(payload)
        self.ssid.update(ssidId='new-ssid', wlanId=group)
        # These create flags are not exposed by the actual SSID detail resource.
        self.ssid.pop('enable')
        self.ssid.pop('hidePwd')
        if self.on_create:
            self.on_create(self)

    def get_ssid_detail(self, site, group, ssid):
        assert (site, group, ssid) == (self.job['site_id'], 'new-group', 'new-ssid')
        self.detail_reads += 1
        if self.on_detail:
            self.on_detail(self)
        return deepcopy(self.ssid)

    def get_ap_detail(self, site, ap):
        assert (site, ap) == (self.job['site_id'], self.job['ap_confirmed_mac'])
        return {'wlanId':self.ap_group, 'managementVlan':112}

    def assign_ap_wlan_group(self, site, ap, group):
        assert (site, ap, group) == (self.job['site_id'], self.job['ap_confirmed_mac'], 'new-group')
        self.writes.append('assign AP')
        self.ap_group = group
        self.entries = [{'ssidEntryId':7, 'ssidName':self.ssid['name'], 'ssidEnable':True,
                         'overrideSsidEnable':False, 'overrideVlanEnable':False}]

    def get_ap_wlan_override_config(self, site, ap):
        assert (site, ap) == (self.job['site_id'], self.job['ap_confirmed_mac'])
        return {'ssidOverrides':deepcopy(self.entries)}

    def patch_ap_wlan_override_config(self, site, ap, entries):
        assert (site, ap) == (self.job['site_id'], self.job['ap_confirmed_mac'])
        assert entries == [{'ssidEntryId':7, 'overrideSsidEnable':False,
                            'overrideVlanEnable':False, 'ssidEnable':False}]
        self.writes.append('disable AP SSID')
        self.entries[0]['ssidEnable'] = False


class ResidentWlanTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='resident-wlan-tests-')
        self.addCleanup(self.temp.cleanup)
        self.selected = {**job(), 'id':1, 'site_name':'New site', 'site_id':'new-site',
                         'building':'FLOOR-3', 'apartment':'301', 'unit':'FLOOR-3_APT-301',
                         'switch_name':'FLOOR-3_APT-301', 'ap_name':'FLOOR-3_APT-301_AP'}
        self.controller = EmptySiteController(self.selected)
        for guard in (
            patch.object(module, 'DB_PATH', str(Path(self.temp.name) / 'queue.sqlite3')),
            patch('controller_coordination.LOCK_DIRECTORY', Path(self.temp.name) / 'locks'),
            patch('requests.Session.request', side_effect=AssertionError('No live controller calls')),
            patch.object(module, 'OmadaClient', return_value=self.controller),
            patch.object(module, 'OmadaWriteClient', return_value=self.controller),
            patch.dict(os.environ, {'DEFAULT_RESIDENT_WIFI_PASSWORD':PASSWORD}),
        ):
            guard.start()
            self.addCleanup(guard.stop)
        module.initialize_db()

    def apply(self):
        return module.apply_unit_wireless(self.selected)

    def test_empty_site_creates_and_verifies_without_reference_or_naming_dependencies(self):
        original = deepcopy((self.controller.networks, self.controller.devices))
        summary = self.apply()
        self.assertEqual(self.controller.writes, ['create group', 'create SSID', 'assign AP', 'disable AP SSID'])
        self.assertEqual(self.controller.detail_reads, 2)
        self.assertEqual(self.controller.ssid['name'], 'FLOOR-3_APT-301')
        self.assertEqual(self.controller.ssid['pskSetting'], {
            'securityKey':PASSWORD, 'versionPsk':2, 'encryptionPsk':3, 'gikRekeyPskEnable':False})
        self.assertEqual((self.controller.ssid['pmfMode'], self.controller.ssid['band']), (3, 3))
        self.assertFalse(self.controller.entries[0]['ssidEnable'])
        self.assertEqual((self.controller.networks, self.controller.devices), original)
        self.assertNotIn(PASSWORD, summary)
        with module.db_connection() as db:
            self.assertNotIn(PASSWORD, '\n'.join(db.iterdump()))

    def test_repeat_reuses_existing_settings_without_default_password_or_new_writes(self):
        self.apply()
        # Deliberate existing settings need not match the creation-only profile.
        self.controller.ssid['pskSetting'].update(versionPsk=4, securityKey='different-resident-key')
        self.controller.ssid.update(pmfMode=1)
        before = deepcopy(self.controller.ssid)
        with patch.dict(os.environ, {'DEFAULT_RESIDENT_WIFI_PASSWORD':''}):
            self.assertIn('No changes were needed', self.apply())
        self.assertEqual(self.controller.ssid, before)
        self.assertEqual(len(self.controller.writes), 4)

    def test_invalid_password_or_long_name_stop_before_group_creation(self):
        for password in ('', 'short', 'x' * 64):
            with self.subTest(password_length=len(password)), patch.dict(os.environ, {'DEFAULT_RESIDENT_WIFI_PASSWORD':password}):
                with self.assertRaises(OmadaApiError) as error:
                    self.apply()
                self.assertNotIn(PASSWORD, str(error.exception))
                self.assertEqual(self.controller.writes, [])
        self.selected['unit'] = 'x' * 33
        with self.assertRaisesRegex(OmadaApiError, '1-32 UTF-8 bytes'):
            self.apply()
        self.assertEqual(self.controller.writes, [])

    def test_reserved_management_vlans_stop_before_controller_writes(self):
        for vlan in (102,112):
            self.selected['resident_vlan'] = vlan
            with self.subTest(vlan=vlan), self.assertRaises(OmadaApiError):
                self.apply()
        self.assertEqual(self.controller.writes, [])

    def test_new_profile_mismatch_stops_before_ap_assignment_without_password_leak(self):
        mutations = (
            lambda ssid:ssid['pskSetting'].update(encryptionPsk=1),
            lambda ssid:ssid['pskSetting'].update(securityKey='masked-or-wrong-key'),
            lambda ssid:ssid.pop('pskSetting'),
            lambda ssid:ssid.update(pmfMode=1),
            lambda ssid:ssid.update(mloEnable=True),
            lambda ssid:ssid.update(band=7),
        )
        for mutate in mutations:
            self.controller = EmptySiteController(self.selected)
            self.controller.on_create = lambda controller:mutate(controller.ssid)
            with self.subTest(mutate=mutate), patch.object(module, 'OmadaClient', return_value=self.controller), patch.object(module, 'OmadaWriteClient', return_value=self.controller):
                with self.assertRaises(OmadaApiError) as error:
                    self.apply()
                self.assertNotIn(PASSWORD, str(error.exception))
                self.assertEqual(self.controller.writes, ['create group','create SSID'])

    def test_second_profile_read_must_match_before_ap_assignment(self):
        def drift(controller):
            if controller.detail_reads == 2:
                controller.ssid['pskSetting']['versionPsk'] = 1
        self.controller.on_detail = drift
        with self.assertRaisesRegex(OmadaApiError, 'AP assignment stopped'):
            self.apply()
        self.assertEqual(self.controller.detail_reads, 2)
        self.assertEqual(self.controller.writes, ['create group','create SSID'])

    def test_uncertain_create_is_not_replayed_or_rolled_back(self):
        def lost_response(controller):
            raise OmadaTransportError('Uncertain SSID creation transport')
        self.controller.on_create = lost_response
        with self.assertRaises(OmadaTransportError):
            self.apply()
        self.assertIsNotNone(self.controller.ssid)
        self.assertEqual(self.controller.writes, ['create group','create SSID'])

    def test_existing_empty_group_needs_no_reference_group(self):
        self.controller.groups = [{'wlanId':'new-group', 'name':self.selected['unit']}]
        self.apply()
        self.assertEqual(self.controller.writes, ['create SSID','assign AP','disable AP SSID'])

    def test_utf8_name_limit_is_checked_in_bytes(self):
        with self.assertRaisesRegex(OmadaApiError, '1-32 UTF-8 bytes'):
            resident_ssid_payload('\u00e9' * 17,1043,PASSWORD)

    def test_nested_vlan_detail_shape_is_verified_without_a_reference(self):
        def nested(controller):
            controller.ssid['vlanSetting'] = {'customConfig':{'vlanId':controller.ssid.pop('vlanId')}}
        self.controller.on_create = nested
        self.apply()
        self.assertEqual(self.controller.detail_reads, 2)
        self.assertFalse(self.controller.entries[0]['ssidEnable'])
