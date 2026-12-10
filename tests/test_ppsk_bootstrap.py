import json
from copy import deepcopy
from types import SimpleNamespace
import sqlite3
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaTransportError
from ppsk_bootstrap import Credential, plan_credentials, create_unassigned_profile, apply_reviewed_plan, scan, PROFILE
from test_profile_password import ProfileController
from test_wireless_management import Clock
from wireless_management import WirelessRejected


def credential(vlan, password='offline-test-key', *, enabled=False, change=True):
    return Credential({'entry_name': f'BW_VLAN_{vlan}', 'vlan': vlan, 'enabled': enabled}, password,
                      change, 'Offline or shared profile.')


class PpskBootstrapTests(unittest.TestCase):
    def plan(self, *credentials, **kwargs):
        return plan_credentials(credentials, b'isolated-test-server-key', **kwargs)

    def test_protected_vlans_keep_keys_even_disabled_and_other_duplicates_rotate(self):
        p = self.plan(credential(1045), credential(1048, 'other-private-test-key'), credential(1049), credential(1050))
        self.assertEqual(p.replacements, {'BW_VLAN_1049': 'offline-test-key1', 'BW_VLAN_1050': 'offline-test-key2'})
        self.assertFalse(p.public['blockers'])
        self.assertEqual(p.entries()[0]['psk'], 'offline-test-key')
        self.assertEqual(p.entries()[1]['psk'], 'other-private-test-key')

    def test_suffixes_reserve_existing_unique_and_external_keys(self):
        p = self.plan(credential(1100), credential(1101), credential(1102, 'offline-test-key1'),
                      reserved=['offline-test-key2'])
        self.assertEqual(list(p.replacements.values()), ['offline-test-key3', 'offline-test-key4'])

    def test_enabled_and_unique_credentials_remain_unchanged(self):
        p = self.plan(credential(1100, enabled=True), credential(1101), credential(1102, 'a-unique-test-key'))
        self.assertEqual(p.replacements, {'BW_VLAN_1101': 'offline-test-key1'})
        self.assertFalse(p.public['blockers'])

    def test_two_fixed_keys_in_conflict_block_all_apply(self):
        for fixed in ((credential(1045), credential(1048)),
                      (credential(1100, enabled=True), credential(1101, enabled=True)),
                      (credential(1045), credential(1100, enabled=True))):
            with self.subTest(fixed=fixed):
                self.assertTrue(self.plan(*fixed).public['blockers'])

    def test_shared_offline_or_custom_duplicate_blocks(self):
        p = self.plan(credential(1100, change=False), credential(1101))
        self.assertTrue(p.public['blockers'])

    def test_long_key_blocks_without_truncation(self):
        p = self.plan(credential(1100, 'x' * 63), credential(1101, 'x' * 63))
        self.assertTrue(p.public['blockers'])
        self.assertFalse(p.replacements)

    def test_suffix_width_and_no_silent_truncation(self):
        p = self.plan(*(credential(1100+n, 'x'*62) for n in range(11)))
        self.assertEqual(len(p.replacements), 9)
        self.assertTrue(p.public['blockers'])

    def test_keys_do_not_appear_in_public_plan_or_repr(self):
        c = credential(1100)
        p = self.plan(c, credential(1101))
        public = json.dumps(p.public) + repr(p) + repr(c)
        self.assertNotIn('offline-test-key', public)

    def test_invalid_vlans_duplicate_identity_and_masked_keys_block(self):
        for values in ((credential(102),), (credential(112),), (credential(1),),
                       (credential(1100), credential(1100)), (credential(1100, '********'),)):
            with self.subTest(values=values), self.assertRaises(OmadaApiError):
                self.plan(*values)

    def test_plan_is_stable_with_reordered_inputs_and_revisions_change_with_keys(self):
        a, b = credential(1100), credential(1101)
        self.assertEqual(self.plan(a,b).public, self.plan(b,a).public)
        changed = self.plan(a, credential(1101, 'new-private-test-key'))
        self.assertNotEqual(self.plan(a,b).public['plan_id'], changed.public['plan_id'])


class FakePpsk:
    omadac_id = 'controller'

    def __init__(self):
        self.profiles = [{'id': 'other', 'profileName': 'Existing', 'ssid': ['Guest']}]
        self.details = {}
        self.writes = []
        self.after_write = None

    def ppsk_profiles(self, site):
        return deepcopy(self.profiles)

    def ppsk_profile(self, site, profile_id):
        return deepcopy(self.details[profile_id])

    def _write(self, method, path, payload):
        self.writes.append((method, path, deepcopy(payload)))
        self.profiles.append({'id': 'new', 'profileName': PROFILE, 'ssid': []})
        self.details['new'] = {'id': 'new', 'ssid': [], **deepcopy(payload)}
        if self.after_write:
            self.after_write(self)


class PpskCreationTests(unittest.TestCase):
    def setUp(self):
        p = patch('requests.Session.request', side_effect=AssertionError('No live controller access'))
        p.start(); self.addCleanup(p.stop)
        self.controller = FakePpsk()
        self.clock = Clock()
        self.entries = [{'name': '4140_APT-104', 'psk': 'private-test-key-a', 'vlan': 1045},
                        {'name': '4140_APT-114', 'psk': 'private-test-key-b', 'vlan': 1048}]

    def create(self):
        return create_unassigned_profile(self.controller, lambda: self.controller, 'site', self.entries,
                                         sleep=self.clock.sleep, clock=self.clock.now)

    def test_create_one_unassigned_profile_and_preserve_peers(self):
        result = self.create()
        self.assertEqual(len(self.controller.writes), 1)
        method, path, payload = self.controller.writes[0]
        self.assertEqual(method, 'POST')
        self.assertTrue(path.endswith('/sites/site/ppsk-profile'))
        self.assertEqual(payload['ppsk'], self.entries)
        self.assertEqual(result['assigned_ssids'], [])
        self.assertNotIn('private-test-key', json.dumps(result))
        self.assertEqual(self.controller.profiles[0]['ssid'], ['Guest'])

    def test_existing_profile_blocks_without_replacement(self):
        self.controller.profiles.append({'id': 'existing', 'profileName': PROFILE, 'ssid': []})
        with self.assertRaisesRegex(OmadaApiError, 'already exists'):
            self.create()
        self.assertEqual(self.controller.writes, [])

    def test_create_lost_response_reconciles_once(self):
        self.controller.after_write = lambda _: (_ for _ in ()).throw(OmadaTransportError('timeout'))
        self.assertTrue(self.create()['verified'])
        self.assertEqual(len(self.controller.writes), 1)

    def test_uncertain_unapplied_create_is_not_replayed(self):
        def lost(*args):
            self.controller.writes.append(('lost',))
            raise OmadaTransportError('timeout')
        self.controller._write = lost
        with self.assertRaisesRegex(OmadaApiError, 'did not verify'):
            self.create()
        self.assertEqual(len(self.controller.writes), 1)

    def test_key_vlan_binding_or_peer_drift_stops_without_rollback(self):
        for mutation in (
            lambda c: c.details['new']['ppsk'][0].update(psk='unexpected-test-key'),
            lambda c: c.details['new']['ppsk'][0].update(vlan=1100),
            lambda c: c.details['new'].update(ssid=['Unexpected binding']),
            lambda c: c.profiles[0].update(profileName='Renamed'),
        ):
            with self.subTest(mutation=mutation):
                self.controller = FakePpsk(); self.controller.after_write = mutation
                with self.assertRaises(OmadaApiError): self.create()
                self.assertEqual(len(self.controller.writes), 1)

    def test_duplicate_keys_masked_keys_and_management_vlans_block_before_write(self):
        original = deepcopy(self.entries)
        for changes in ({'psk': original[0]['psk']}, {'psk': '********'}, {'vlan': 102}):
            self.entries = deepcopy(original); self.entries[1].update(changes)
            with self.subTest(changes=changes), self.assertRaises(OmadaApiError): self.create()
        self.assertEqual(self.controller.writes, [])

    def test_rejected_create_is_numeric_and_secret_safe(self):
        self.controller.last_response_meta = {'status_code': 200}
        self.controller.last_api_error_meta = {'error_code': -1001, 'message': 'private-test-key-a'}
        self.controller._write = Mock(side_effect=OmadaApiError('private-test-key-a'))
        with self.assertRaises(WirelessRejected) as result: self.create()
        self.assertNotIn('private-test-key', str(result.exception))
        self.assertIn('-1001', str(result.exception))


class PpskBatchTests(unittest.TestCase):
    def setUp(self):
        p = patch('requests.Session.request', side_effect=AssertionError('No live controller access'))
        p.start(); self.addCleanup(p.stop)
        self.a, self.b = credential(1100), credential(1101)
        for c in (self.a,self.b):
            c.public['ssid_id'] = 'ssid'
            c.snapshot = SimpleNamespace(bases={'ssid': {'pskSetting': {'securityKey': c.password}}},
                                         management={'wlanId': c.public['entry_name']},
                                         raw={'ssidOverrides': []})
        self.plan = plan_credentials([self.a,self.b], b'test-only-key')
        self.plan.public.update(existing_profile_count=0, blockers=[])
        self.journal, self.rotate, self.creator = Mock(), Mock(), Mock(return_value={'verified': True})

    def final(self):
        rows = deepcopy(self.plan.credentials)
        for c in rows:
            c.password = self.plan.replacements[c.public['entry_name']]
            c.snapshot.bases['ssid']['pskSetting']['securityKey'] = c.password
        result = plan_credentials(rows, b'test-only-key')
        result.public['blockers'] = []
        return result

    def apply(self, scans=None):
        return apply_reviewed_plan(None,None,None,b'test-only-key',deepcopy(self.plan.public),
                                  rotate=self.rotate,journal=self.journal,creator=self.creator,
                                  scanner=Mock(side_effect=scans or [self.plan,self.plan,self.final()]))

    def test_verify_private_before_creating_and_journal_contains_no_keys(self):
        self.assertTrue(self.apply()['verified'])
        self.assertEqual(self.rotate.call_count, 2)
        self.creator.assert_called_once()
        self.assertNotIn('offline-test-key', repr(self.journal.call_args_list))

    def test_stale_reviewed_plan_blocks_before_any_write(self):
        stale = deepcopy(self.plan); stale.public['scan_revision'] = 'changed'
        with self.assertRaisesRegex(OmadaApiError, 'stale'):
            self.apply([stale])
        self.rotate.assert_not_called(); self.creator.assert_not_called()

    def test_private_failure_stops_without_creating_or_replaying(self):
        self.rotate.side_effect = OmadaApiError('Private write uncertain')
        with self.assertRaises(OmadaApiError): self.apply()
        self.assertEqual(self.rotate.call_count, 1); self.creator.assert_not_called()

    def test_final_key_or_management_drift_blocks_profile_creation(self):
        for mutate in (lambda p: setattr(p.credentials[0], 'password', 'unexpected-test-key'),
                       lambda p: p.credentials[0].snapshot.management.update(wlanId='other')):
            final = self.final(); mutate(final)
            with self.subTest(mutate=mutate), self.assertRaises(OmadaApiError):
                self.apply([self.plan,self.plan,final])
        self.creator.assert_not_called()

    def test_existing_profile_or_blockers_block_all_writes(self):
        for change in ({'existing_profile_count': 1}, {'blockers': [{'reason': 'blocked'}]}):
            self.plan.public.update(change)
            with self.subTest(change=change), self.assertRaises(OmadaApiError): self.apply()
        self.rotate.assert_not_called(); self.creator.assert_not_called()


class PpskScanTests(unittest.TestCase):
    def setUp(self):
        p = patch('requests.Session.request', side_effect=AssertionError('No live controller access'))
        p.start(); self.addCleanup(p.stop)
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.execute('''CREATE TABLE unit_jobs(id INTEGER PRIMARY KEY,site_id TEXT,
                           resident_vlan INTEGER,ap_confirmed_mac TEXT,unit TEXT)''')
        c = self.controller = ProfileController()
        base = deepcopy(c.bases['ssid-a'])
        raw = deepcopy(next(iter(c.raws.values())))
        c.sites = [{'siteId': 'site', 'name': 'Bayswater'}]
        c.devices, c.groups, c.raws, c.bases, c.indices = [], [], {}, {}, {}
        self.membership = {}
        for n, vlan in enumerate((1045,1048,1100,1101), 1):
            key, group, ssid = f'11-22-33-44-55-{n:02X}', f'group{n}', f'ssid{n}'
            password = f'protected-test-key-{vlan}' if vlan in (1045,1048) else 'shared-offline-test-key'
            c.devices.append({'mac':key,'type':'ap','status':1,'detailStatus':14,'name':f'4140_APT-{n}'})
            c.groups.append({'wlanId':group,'resource':0})
            c.indices[n] = ssid
            c.bases[ssid] = deepcopy(base)
            c.bases[ssid].update(ssidId=ssid,vlanId=vlan)
            c.bases[ssid]['pskSetting']['securityKey'] = password
            c.raws[key] = deepcopy(raw)
            c.raws[key].update(mac=key,wlanId=group)
            c.raws[key]['ssidOverrides'] = [dict(raw['ssidOverrides'][0],index=n,
                                                ssidEnable=vlan == 1045)]
            self.membership[group] = [ssid]
            self.db.execute('INSERT INTO unit_jobs VALUES (?,?,?,?,?)',(n,'site',vlan,key,f'Unit {n}'))
        c.list_ssids = lambda site, group: [{'ssidId':ssid} for ssid in self.membership[group]]
        c.indices[99] = 'old-ssid'
        c.bases['old-ssid'] = deepcopy(c.bases['ssid1'])
        c.bases['old-ssid'].update(ssidId='old-ssid',name='Old disabled private SSID')
        c.bases['old-ssid']['pskSetting']['securityKey'] = 'old-disabled-test-key'
        c.raws['11-22-33-44-55-01']['ssidOverrides'].append(dict(raw['ssidOverrides'][0],index=99,ssidEnable=False))
        self.membership['group1'].append('old-ssid')

    def scan(self):
        return scan(self.controller,self.db,b'scanner-test-only-secret')

    def test_preserved_vlan_uses_sole_enabled_ssid_and_retains_disabled_peer(self):
        p = self.scan()
        self.assertFalse(p.public['blockers'])
        self.assertEqual(p.public['entry_count'],4)
        self.assertEqual(p.public['password_changes'],2)
        self.assertEqual(p.entries()[0]['psk'],'protected-test-key-1045')
        self.assertEqual(p.entries()[1]['psk'],'protected-test-key-1048')
        self.assertTrue(any(s['ssid_id'] == 'old-ssid' for s in p.public['skipped']))
        self.assertNotIn('shared-offline-test-key',json.dumps(p.public))
        self.assertEqual(self.controller.writes,[])

    def test_multiple_disabled_candidates_remain_ambiguous(self):
        self.controller.raws['11-22-33-44-55-01']['ssidOverrides'][0]['ssidEnable'] = False
        self.assertTrue(self.scan().public['blockers'])

    def test_unmapped_ap_is_not_inserted_or_seeded(self):
        self.db.execute('DELETE FROM unit_jobs WHERE resident_vlan=1101')
        p = self.scan()
        self.assertEqual(p.public['entry_count'],3)
        self.assertTrue(any('No unique saved' in r['reason'] for r in p.public['skipped']))
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM unit_jobs').fetchone()[0],3)

    def test_conflicting_assignment_blocks_and_masked_key_is_never_ignored(self):
        self.db.execute("INSERT INTO unit_jobs VALUES (99,'other',1101,'11-22-33-44-55-04','Conflict')")
        with self.assertRaisesRegex(OmadaApiError,'conflicting'): self.scan()
        self.db.execute('DELETE FROM unit_jobs WHERE id=99')
        self.controller.bases['ssid4']['pskSetting']['securityKey'] = '********'
        with self.assertRaisesRegex(OmadaApiError,'masked'): self.scan()


if __name__ == '__main__':
    unittest.main()
