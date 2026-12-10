"""One-off rename checks: isolated SQLite and fake controllers only."""
from copy import deepcopy
import json
from io import StringIO
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from building_rename import BuildingRename, PREFIXES, replacement
from omada_api import OmadaApiError, OmadaTransportError


SWITCH = 'AA-BB-CC-DD-EE-01'
AP = 'AA-BB-CC-DD-EE-02'
OLD = 'BLDG-2_APT-103'
NEW = 'B2_4140_APT-103'
WIFI = '4140_APT-103'


class Controller:
    omadac_id = 'controller'

    def __init__(self):
        self.devices = [{'type': 'switch', 'mac': SWITCH, 'name': OLD, 'status': 1, 'detailStatus': 14, 'model': 'ES208GP'},
                        {'type': 'ap', 'mac': AP, 'name': OLD + '_AP', 'status': 1, 'detailStatus': 14}]
        self.networks = [{'id': 'network', 'name': OLD + '_VLAN', 'vlan': 1044, 'purpose': 0,
                          'vlanType': 0, 'deviceType': 3, 'igmpSnoopEnable': False}]
        self.groups = [{'id': 'group', 'name': OLD}]
        self.ssids = {'ssid': {'id': 'ssid', 'name': OLD, 'vlanId': 1044, 'vlanEnable': True, 'security': 3,
                              'band': 3, 'broadcast': True, 'enable11r': False, 'guestNetEnable': False,
                              'mloEnable': False, 'pmfMode': 3, 'pskSetting': {'securityKey': 'secret-test-key'}},
                      'guest': {'id': 'guest', 'name': 'Manually named guest', 'vlanId': 1044}}
        self.raws = {AP: {'mac': AP, 'site': 'site', 'wlanId': 'group', 'ipSetting': {'mode': 'dhcp'},
                         'mvlanEnable': True, 'mvlanNetworkId': 'management112', 'ssidOverrides': [
                             {'index': 1, 'enable': False, 'ssid': OLD, 'security': 3, 'psk': 'secret-test-key',
                              'vlanEnable': False, 'vlanPoolIds': '1044', 'ssidEnable': False},
                             {'index': 2, 'enable': True, 'ssid': 'Custom resident Wi-Fi', 'security': 3,
                              'psk': 'other-secret-key', 'vlanEnable': True, 'vlanId': 1044, 'ssidEnable': True}]}}
        self.port_rows = [{'id': str(n), 'port': n, 'nativeNetworkId': 'management102' if n == 1 else 'resident',
                           'tagNetworkIds': ['resident', 'management112'] if n == 1 else [],
                           'untagNetworkIds': ['management102' if n == 1 else 'resident'],
                           'networkTagsSetting': 2, 'profileVlanOverrideEnable': True} for n in range(1, 9)]
        self.writes = []
        self.uncertain = False
        self.drift_ports = False
        self.impact = False

    def list_sites(self): return [{'name': 'Bayswater', 'siteId': 'site'}]
    def list_site_devices(self, site): return deepcopy(self.devices)
    def list_lan_networks(self, site): return deepcopy(self.networks)
    def list_wlan_groups(self, site): return deepcopy(self.groups)
    def list_ssids(self, site, group): return deepcopy(list(self.ssids.values()))
    def get_ssid_detail(self, site, group, ssid): return deepcopy(self.ssids[ssid])
    def get_lan_network_detail(self, site, network): return deepcopy(self.networks[0])
    def get_ap_wireless_settings(self, site, key): return deepcopy(self.raws[key])
    def get_ap_wlan_override_config(self, site, key):
        result = []
        for raw in self.raws[key]['ssidOverrides']:
            ssid = 'ssid' if raw['index'] == 1 else 'guest'
            result.append({'ssidId': ssid, 'ssidEntryId': raw['index'],
                           'ssidName': raw['ssid'] if raw['enable'] else self.ssids[ssid]['name'],
                           'ssidPassword': raw['psk'], 'ssidEnable': raw['ssidEnable']})
        return {'ssidOverrides': result}
    def get_switch_port_configuration(self, site, key): return deepcopy(self.port_rows)

    def finish(self):
        if self.drift_ports:
            self.port_rows[0]['nativeNetworkId'] = 'incorrect'
        if self.uncertain:
            raise OmadaTransportError('Lost response')

    def rename_device(self, site, key, name, **kwargs):
        self.writes.append(('device', key, name))
        next(d for d in self.devices if d['mac'] == key)['name'] = name
        self.finish()

    def _write(self, method, path, payload):
        self.writes.append((method, path))
        if path.endswith('/update-basic-config'):
            row = self.ssids[path.split('/')[-2]]
            old = row['name']
            row.update(deepcopy(payload))
            for raw in self.raws.values():
                for entry in raw['ssidOverrides']:
                    if not entry['enable'] and entry['ssid'] == old:
                        entry['ssid'] = payload['name']
        else:
            self.groups[0]['name'] = payload['name']
        self.finish()

    def check_lan_network(self, site, key, payload):
        self.writes.append(('check', key))
        return {'result': {**deepcopy(payload), 'totalAffectedDeviceNum': 1 if self.impact else 0,
                           'affectedDeviceList': [], 'affectedStackList': [], 'networkSegmentChanged': False}}

    def confirm_lan_network(self, site, key, payload):
        self.writes.append(('confirm', key))
        self.networks[0].update(payload['lanNetwork'])
        self.finish()

    def patch_ap_wlan_override_config(self, site, key, entries):
        self.writes.append(('override', key))
        for change in entries:
            row = next(e for e in self.raws[key]['ssidOverrides'] if e['index'] == change['ssidEntryId'])
            if 'overrideSsidName' in change:
                row['ssid'] = change['overrideSsidName']
        self.finish()


class BuildingRenameTests(unittest.TestCase):
    def setUp(self):
        self.network = patch('requests.Session.request', side_effect=AssertionError('No live controller access'))
        self.network.start()
        self.addCleanup(self.network.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = sqlite3.connect(Path(self.temp.name) / 'isolated.sqlite3')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.executescript('''
            CREATE TABLE unit_jobs(id INTEGER PRIMARY KEY,site_name TEXT,site_id TEXT,unit TEXT,building TEXT,apartment TEXT,
                resident_vlan INTEGER,status TEXT,switch_mac TEXT,ap_confirmed_mac TEXT,ap_candidate_mac TEXT,
                switch_name TEXT,ap_name TEXT,ap_candidate_name TEXT,review_summary TEXT,reviewed_at TEXT);
            CREATE TABLE provision_runs(id INTEGER PRIMARY KEY,status TEXT,message TEXT);
            CREATE TABLE provision_events(id INTEGER PRIMARY KEY,message TEXT);
            CREATE TABLE unit_wireless(job_id INTEGER PRIMARY KEY,ssid_name TEXT,revision TEXT,state TEXT,message TEXT,managed INTEGER,
                site_id TEXT,ap_mac TEXT,wlan_id TEXT,ssid_id TEXT,entry_id INTEGER,enabled INTEGER);
            CREATE TABLE site_wireless(site_id TEXT,revision TEXT,can_edit INTEGER,can_toggle INTEGER,state TEXT,message TEXT);
        ''')
        self.db.execute('INSERT INTO unit_jobs VALUES (1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        ('Bayswater', 'site', OLD, '2', '103', 1044, 'complete', SWITCH, AP, AP, OLD, OLD + '_AP', OLD + '_AP', 'old review', 'yesterday'))
        self.db.execute("INSERT INTO provision_runs VALUES(1,'complete','historical name')")
        self.db.execute("INSERT INTO provision_events VALUES(1,'verified old name')")
        self.db.execute("INSERT INTO unit_wireless(job_id,ssid_name,revision,state,message,managed) VALUES(1,?,'old revision','verified','history',1)", (OLD,))
        self.db.commit()
        self.controller = Controller()
        self.time = 0
        def sleep(seconds): self.time += seconds
        self.service = BuildingRename(self.controller, lambda: self.controller, self.db, sleep=sleep, clock=lambda: self.time)
        self.journal = Path(self.temp.name) / 'public-journal.json'

    def apply(self, plan=None):
        plan = plan or self.service.plan()
        self.db.execute('BEGIN IMMEDIATE')
        try:
            journal = self.service.apply(plan, self.journal)
            self.db.commit()
            return journal
        except BaseException:
            self.db.rollback()
            raise

    def test_exact_mapping_and_suffixes(self):
        for number, prefix in PREFIXES.items():
            for kind, suffix in [('switch', ''), ('ap', '_AP'), ('network', '_VLAN'), ('group', ''), ('ssid', '')]:
                target_prefix = prefix.split('_', 1)[1] if kind == 'ssid' else prefix
                self.assertEqual(replacement(f'BLDG-{number}_APT-001{suffix}', kind), f'{target_prefix}_APT-001{suffix}')
            self.assertEqual(replacement(prefix + '_APT-001', 'ssid'), prefix.split('_', 1)[1] + '_APT-001')
            self.assertEqual(replacement(prefix + '_APT-001', 'override'), prefix.split('_', 1)[1] + '_APT-001')
        for name in ('BLDG-2_APT-114', 'BLDG-2_APT-0114', 'BLDG-6_APT-101', 'BLDG-2_APT-103 custom',
                     ' BLDG-2_APT-103', 'bldg-2_APT-103', NEW, 'BLDG-2_APT-x'):
            self.assertIsNone(replacement(name, 'switch'))
        self.assertIsNone(replacement(OLD + '_AP', 'switch'))
        self.assertIsNone(replacement('BLDG-2_APT-114_AP', 'ap'))

    def test_preview_public_read_only(self):
        before = [tuple(r) for r in self.db.execute('SELECT * FROM unit_jobs')]
        plan = self.service.plan()
        self.assertEqual({a['kind'] for a in plan['actions']}, {'switch', 'ap', 'network', 'group', 'ssid'})
        self.assertEqual(len(plan['saved_units']), 1)
        self.assertEqual(self.controller.writes, [])
        self.assertNotIn('secret', json.dumps(plan))
        self.assertTrue(any(s['name'] == 'Custom resident Wi-Fi' for s in plan['skips']))
        self.assertEqual(before, [tuple(r) for r in self.db.execute('SELECT * FROM unit_jobs')])

    def test_apply_all_preserves_vlan_passwords_enables_manual_names_and_history(self):
        ports = deepcopy(self.controller.port_rows)
        raw = deepcopy(self.controller.raws[AP])
        history = [tuple(r) for r in self.db.execute('SELECT * FROM provision_events')]
        runs = [tuple(r) for r in self.db.execute('SELECT * FROM provision_runs')]
        result = self.apply()
        self.assertTrue(all(a['state'] == 'verified' for a in result['actions']))
        self.assertEqual(self.controller.devices[0]['name'], NEW)
        self.assertEqual(self.controller.devices[1]['name'], NEW + '_AP')
        self.assertEqual(self.controller.networks[0]['name'], NEW + '_VLAN')
        self.assertEqual(self.controller.groups[0]['name'], NEW)
        self.assertEqual(self.controller.ssids['ssid']['name'], WIFI)
        self.assertEqual(self.controller.raws[AP]['ssidOverrides'][1], raw['ssidOverrides'][1])
        self.assertEqual(self.controller.raws[AP]['ssidOverrides'][0]['psk'], 'secret-test-key')
        self.assertFalse(self.controller.raws[AP]['ssidOverrides'][0]['ssidEnable'])
        self.assertEqual(self.controller.port_rows, ports)
        row = self.db.execute('SELECT * FROM unit_jobs').fetchone()
        self.assertEqual((row['unit'], row['building'], row['ap_name'], row['status']), (NEW, 'B2_4140', NEW + '_AP', 'complete'))
        self.assertEqual(self.db.execute('SELECT managed FROM unit_wireless').fetchone()[0], 1)
        self.assertEqual(history, [tuple(r) for r in self.db.execute('SELECT * FROM provision_events')])
        self.assertEqual(runs, [tuple(r) for r in self.db.execute('SELECT * FROM provision_runs')])
        self.assertNotIn('secret', self.journal.read_text())
        self.assertEqual(self.service.plan()['actions'], [])
        self.assertEqual(self.service.plan()['saved_units'], [])

    def test_explicit_original_ap_override_is_renamed_and_other_fields_preserved(self):
        target = self.controller.raws[AP]['ssidOverrides'][0]
        target['enable'] = True
        before = deepcopy(target)
        self.assertIn('override', {a['kind'] for a in self.service.plan()['actions']})
        self.apply()
        before['ssid'] = WIFI
        self.assertEqual(target, before)

    def test_114_excluded_by_saved_identity_despite_manual_names(self):
        self.db.execute("UPDATE unit_jobs SET unit='BLDG-2_APT-114',apartment='114'")
        self.db.commit()
        for d in self.controller.devices: d['name'] = 'Customer manually named device'
        plan = self.service.plan()
        self.assertEqual(plan['actions'], [])
        self.assertEqual(plan['saved_units'], [])
        self.assertTrue(all(s['reason'] == 'excluded_customer_114' for s in plan['skips']))

    def test_114_without_saved_jobs_protects_its_group_and_ssids(self):
        self.db.execute('DELETE FROM unit_jobs'); self.db.commit()
        self.controller.devices[1]['name'] = 'BLDG-2_APT-114_AP'
        plan = self.service.plan()
        self.assertFalse(any(a['kind'] in ('ap', 'group', 'ssid', 'override') for a in plan['actions']))

    def test_101_is_normal_eligible_unit(self):
        self.assertEqual(replacement('BLDG-2_APT-101', 'switch'), 'B2_4140_APT-101')

    def test_active_queue_blocks_preview_and_apply(self):
        plan = self.service.plan()
        self.db.execute("INSERT INTO provision_runs VALUES(2,'queued','held')"); self.db.commit()
        with self.assertRaises(OmadaApiError): self.service.plan()
        with self.assertRaises(OmadaApiError): self.apply(plan)
        self.assertEqual(self.controller.writes, [])

    def test_drift_since_preview_stops_before_writes(self):
        plan = self.service.plan()
        self.controller.devices[0]['name'] = 'Manual edit after preview'
        with self.assertRaisesRegex(OmadaApiError, 'plan changed'): self.apply(plan)
        self.assertEqual(self.controller.writes, [])

    def test_name_collision_blocks(self):
        self.controller.devices.append({'type': 'switch', 'mac': 'AA-BB-CC-DD-EE-03', 'name': NEW})
        with self.assertRaisesRegex(OmadaApiError, 'already exists'): self.service.plan()
        self.assertEqual(self.controller.writes, [])

    def test_duplicate_destinations_block(self):
        self.controller.devices.append({**self.controller.devices[0], 'mac': 'AA-BB-CC-DD-EE-03'})
        with self.assertRaises(OmadaApiError): self.service.plan()

    def test_management_vlan_rejected(self):
        for vlan in (102, 112):
            self.controller.networks[0]['vlan'] = vlan
            with self.assertRaises(OmadaApiError): self.service.plan()
        self.assertEqual(self.controller.writes, [])

    def test_uncertain_writes_reconciled_without_replay(self):
        self.controller.uncertain = True
        self.apply()
        self.assertEqual(len(self.controller.writes), 6)  # LAN check+confirm and four name writes
        self.assertEqual(sum(w[0] == 'confirm' for w in self.controller.writes), 1)

    def test_port_drift_stops_partial_apply_and_preserves_saved_targets(self):
        self.controller.drift_ports = True
        with self.assertRaisesRegex(OmadaApiError, 'VLAN state changed'): self.apply()
        self.assertEqual(self.controller.writes, [('check', 'network'), ('confirm', 'network')])
        self.assertEqual(self.db.execute('SELECT unit FROM unit_jobs').fetchone()[0], OLD)
        self.assertEqual(json.loads(self.journal.read_text())['actions'][0]['state'], 'submitted_unverified')

    def test_network_impact_blocks_confirmation(self):
        self.controller.impact = True
        with self.assertRaisesRegex(OmadaApiError, 'device impact'): self.apply()
        self.assertEqual(self.controller.writes, [('check', 'network')])

    def test_saved_manual_fields_preserved(self):
        self.db.execute("UPDATE unit_jobs SET ap_name='Resident custom AP',ap_candidate_name='Resident custom AP'")
        self.controller.raws[AP]['ssidOverrides'][0].update(enable=True, ssid='Resident custom SSID')
        self.db.execute("UPDATE unit_wireless SET ssid_name='Resident custom SSID'"); self.db.commit()
        self.apply()
        self.assertEqual(self.db.execute('SELECT ap_name FROM unit_jobs').fetchone()[0], 'Resident custom AP')
        self.assertEqual(self.db.execute('SELECT ssid_name FROM unit_wireless').fetchone()[0], 'Resident custom SSID')

    def test_preservation_guard_survives_partial_failure(self):
        self.db.execute('UPDATE unit_wireless SET managed=0'); self.db.commit()
        self.controller.drift_ports = True
        with self.assertRaises(OmadaApiError): self.apply()
        row = self.db.execute('SELECT * FROM unit_wireless').fetchone()
        self.assertEqual(row['managed'], 1)
        self.assertEqual(row['revision'], '')
        self.assertEqual(self.db.execute('SELECT unit FROM unit_jobs').fetchone()[0], OLD)

    def test_inventory_counters_can_change_without_blocking_name_write(self):
        original = self.controller.list_site_devices
        calls = [0]
        def dynamic(site):
            calls[0] += 1
            rows = original(site)
            for row in rows: row['uptime'] = calls[0]
            return rows
        self.controller.list_site_devices = dynamic
        self.apply()
        self.assertEqual(self.controller.devices[0]['name'], NEW)

    def test_inherited_raw_name_can_stay_stored_after_base_rename(self):
        original = self.controller._write
        def unchanged_unused_name(method, path, payload):
            original(method, path, payload)
            if path.endswith('/update-basic-config'):
                self.controller.raws[AP]['ssidOverrides'][0]['ssid'] = OLD
        self.controller._write = unchanged_unused_name
        self.apply()
        self.assertEqual(self.controller.ssids['ssid']['name'], WIFI)
        self.assertEqual(self.controller.raws[AP]['ssidOverrides'][0]['ssid'], OLD)

    def test_lost_unapplied_write_is_never_replayed(self):
        def lost(site, key, payload):
            self.controller.writes.append(('confirm-lost', key))
            raise OmadaTransportError('Lost response without observable success')
        self.controller.confirm_lan_network = lost
        with self.assertRaisesRegex(OmadaApiError, 'did not verify twice'): self.apply()
        self.assertEqual(self.controller.writes, [('check', 'network'), ('confirm-lost', 'network')])
        self.assertEqual(self.db.execute('SELECT unit FROM unit_jobs').fetchone()[0], OLD)

    def test_configuring_after_device_rename_waits_for_ready(self):
        original_devices = self.controller.list_site_devices
        original_rename = self.controller.rename_device
        settling = [0]
        def rename(*args, **kwargs):
            original_rename(*args, **kwargs)
            settling[0] = 4
        def devices(site):
            rows = original_devices(site)
            if settling[0]:
                settling[0] -= 1
                for row in rows: row['detailStatus'] = 11
            return rows
        self.controller.list_site_devices = devices
        self.controller.rename_device = rename
        self.apply()
        self.assertEqual(self.controller.devices[1]['name'], NEW + '_AP')

    def test_non_target_override_drift_stops(self):
        original = self.controller._write
        def drift(method, path, payload):
            original(method, path, payload)
            self.controller.raws[AP]['ssidOverrides'][1]['ssidEnable'] = False
        self.controller._write = drift
        with self.assertRaisesRegex(OmadaApiError, 'AP overrides or management settings changed'): self.apply()
        self.assertEqual(self.db.execute('SELECT unit FROM unit_jobs').fetchone()[0], OLD)

    def test_incomplete_network_impact_check_does_not_confirm(self):
        original = self.controller.check_lan_network
        def incomplete(*args):
            result = original(*args)
            del result['result']['totalAffectedDeviceNum']
            return result
        self.controller.check_lan_network = incomplete
        with self.assertRaisesRegex(OmadaApiError, 'device impact'): self.apply()
        self.assertEqual(self.controller.writes, [('check', 'network')])

    def test_cli_preview_never_creates_writer_or_changes_saved_database(self):
        from scripts import omada_rename_buildings as runner
        output = Path(self.temp.name) / 'preview.json'
        database = Path(self.temp.name) / 'isolated.sqlite3'
        before = [tuple(r) for r in self.db.execute('SELECT * FROM unit_jobs')]
        writer = Mock(side_effect=AssertionError('Preview must never create a writer'))
        with patch.object(runner, 'load_dotenv'), patch.object(runner, 'OmadaClient', return_value=self.controller), \
                patch.object(runner, 'OmadaWriteClient', writer), patch('sys.stdout', new_callable=StringIO):
            runner.main(['--database', str(database), '--preview', str(output)])
        writer.assert_not_called()
        self.assertEqual(before, [tuple(r) for r in self.db.execute('SELECT * FROM unit_jobs')])
        self.assertNotIn('secret', output.read_text())
        self.assertEqual(self.controller.writes, [])

    def test_nested_custom_vlan_is_supported_and_preserved(self):
        row = self.controller.ssids['ssid']
        del row['vlanId']
        row['vlanSetting'] = {'mode': 1, 'customConfig': {'vlanId': 1044}}
        self.apply()
        self.assertEqual(row['vlanSetting'], {'mode': 1, 'customConfig': {'vlanId': 1044}})
        self.assertEqual(row['name'], WIFI)

    def test_disabled_resident_vlan_is_not_treated_as_ownership_proof(self):
        self.controller.ssids['ssid']['vlanEnable'] = False
        with self.assertRaisesRegex(OmadaApiError, 'VLAN enabled'): self.service.plan()
        self.assertEqual(self.controller.writes, [])

    def test_already_converted_ssids_are_shortened_without_renaming_other_resources(self):
        self.controller.devices[0]['name'] = NEW
        self.controller.devices[1]['name'] = NEW + '_AP'
        self.controller.networks[0]['name'] = NEW + '_VLAN'
        self.controller.groups[0]['name'] = NEW
        self.controller.ssids['ssid']['name'] = NEW
        self.controller.raws[AP]['ssidOverrides'][0]['ssid'] = NEW
        self.db.execute('UPDATE unit_jobs SET unit=?,switch_name=?,building=?,ap_name=?,ap_candidate_name=?',
                        (NEW, NEW, 'B2_4140', NEW + '_AP', NEW + '_AP'))
        self.db.commit()
        plan = self.service.plan()
        self.assertEqual([a['kind'] for a in plan['actions']], ['ssid'])
        self.assertEqual(plan['saved_units'], [])
        self.assertEqual(len(plan['wireless_guards']), 1)
        self.apply(plan)
        self.assertEqual(self.controller.ssids['ssid']['name'], WIFI)
        self.assertEqual(self.db.execute('SELECT ssid_name FROM unit_wireless').fetchone()[0], WIFI)
        self.assertEqual(self.db.execute('SELECT unit FROM unit_jobs').fetchone()[0], NEW)
        self.assertEqual(self.service.plan()['actions'], [])

    def test_shortened_ssid_customer_exclusion_and_custom_names(self):
        from building_rename import excluded_name
        for kind in ('ssid', 'override'):
            self.assertIsNone(replacement('B2_4140_APT-114', kind))
            self.assertIsNone(replacement('4140_APT-114', kind))
            self.assertIsNone(replacement('Resident B2_4140_APT-103 Wi-Fi', kind))
            self.assertIsNone(replacement('B2_9999_APT-103', kind))
        self.assertTrue(excluded_name('4140_APT-114'))
        self.assertEqual(replacement(OLD, 'ssid'), WIFI)
        self.assertEqual(replacement(OLD, 'group'), NEW)
        self.assertEqual(replacement(OLD, 'switch'), NEW)


if __name__ == '__main__':
    unittest.main()
