"""App integration checks use an isolated SQLite queue and block all networking."""

from copy import deepcopy
import importlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError
from omada_provisioner import OmadaProvisioningServices
from provisioning import ProvisioningWait, ProvisioningSkip
from test_switch_vlans import Controller, ports


_TEMP = tempfile.TemporaryDirectory(prefix="omada-tests-")
with patch.dict(os.environ, {"OMADA_SETUP_DB_PATH": str(Path(_TEMP.name) / "queue.sqlite3")}):
    module = importlib.import_module("app")


def tearDownModule():
    _TEMP.cleanup()


def job():
    return {
        "site_name": "Test", "site_id": "site", "building": "2", "apartment": "102",
        "unit": "BLDG-2_APT-102", "switch_name": "BLDG-2_APT-102",
        "switch_mac": "AA-BB-CC-DD-EE-FF", "ap_name": "BLDG-2_APT-102_AP",
        "resident_vlan": 1043, "uplink_port": "1", "check_state": "connected",
        "ap_candidate_mac": "11-22-33-44-55-66", "ap_confirmed_mac": "11-22-33-44-55-66",
        "created_at": "2026-11-16", "reviewed_at": "2026-11-16",
    }


def reader(controller):
    fake = Mock()
    fake.list_sites.return_value = [{"name": "Test", "siteId": "site"}]
    fake.list_site_devices.return_value = [
        {"type": "switch", "name": "BLDG-2_APT-102", "mac": job()["switch_mac"], "status": 1,"detailStatus":14},
        {"type": "ap", "name": "BLDG-2_APT-102_AP", "mac": job()["ap_confirmed_mac"], "status": 1,"detailStatus":14},
    ]
    fake.list_lan_networks.return_value = [
        {"id": network_id, "name": name, "purpose": 0, "vlanType": 0, "vlan": vlan}
        for network_id, name, vlan in (("mgmt102", "Management", 102), ("mgmt112", "AP Management", 112), ("resident", "Resident", 1043))
    ]
    fake.get_switch_port_configuration.side_effect = controller.get_switch_port_configuration
    fake.list_switch_network_inventory.return_value = [{'id':'default','vlan':1,'vlanType':0},{'id':'mgmt102','vlan':102,'vlanType':0},{'id':'mgmt112','vlan':112,'vlanType':0}]
    fake.list_wlan_groups.return_value = []
    fake.list_site_ssids.return_value = []
    fake.get_ap_detail.return_value = {}
    fake.get_ap_wlan_override_config.return_value = {}
    fake.last_site_ssid_source = {}
    return fake


class AppSafetyTests(unittest.TestCase):
    def setUp(self):
        self.network_block = patch("requests.Session.request", side_effect=AssertionError("Tests must never access Omada"))
        self.network_block.start()
        self.addCleanup(self.network_block.stop)
        sleeper=patch('switch_vlans.time.sleep',return_value=None)
        sleeper.start();self.addCleanup(sleeper.stop)
        wireless_sleep = patch('wireless_management.time.sleep', return_value=None)
        wireless_sleep.start();self.addCleanup(wireless_sleep.stop)
        module.app.config.update(TESTING=True, SECRET_KEY="test-only-secret")
        self.client = module.app.test_client()
        with module.db_connection() as db:
            db.execute('UPDATE provision_queue_control SET paused=0 WHERE id=1')
            db.execute('DELETE FROM provision_events')
            db.execute('DELETE FROM provision_runs')
            db.execute("DELETE FROM unit_jobs")
            values = job()
            columns = ", ".join(values)
            placeholders = ", ".join("?" for _ in values)
            cursor = db.execute(f"INSERT INTO unit_jobs ({columns}) VALUES ({placeholders})", tuple(values.values()))
            self.job_id = cursor.lastrowid

    def test_adoption_requires_connected_inventory_not_just_success_result(self):
        fake=reader(Controller());writer=Mock()
        pending={'mac':job()['switch_mac'],'type':'switch','status':2}
        connected={**pending,'status':1}
        fake.list_site_devices.side_effect=[[],[connected]]
        fake.list_pending_devices.return_value=[pending]
        writer.get_adopt_result.return_value={'adoptErrorCode':0}
        service=OmadaProvisioningServices(module,Mock(),reader=fake,writer=writer,sleep=Mock())
        with patch.dict(os.environ,{'DEFAULT_RESIDENT_WIFI_PASSWORD':'test-password'}):
            self.assertEqual(service._connect(job(),pending,'switch','switch'),connected)
        writer.start_adopt_device.assert_called_once_with('site',pending['mac'])
        writer.get_adopt_result.assert_called_once()

    def saved_run(self, job_id, status, *, verified=True):
        with module.db_connection() as db:
            cursor=db.execute('''INSERT INTO provision_runs(job_id,status,stage,message,created_at,finished_at)
                VALUES (?,?,'verify','Saved result','test','2026-11-16T16:00:00+00:00')''',(job_id,status))
            db.execute('UPDATE unit_jobs SET status=? WHERE id=?',(status,job_id))
            if verified:
                db.execute("INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,'verify','verified','Final read-back verified','test')",(cursor.lastrowid,))

    def test_complete_moves_from_queue_to_summary_with_saved_verification(self):
        self.saved_run(self.job_id,'complete')
        queue=self.client.get('/')
        summary=self.client.get('/summary')
        self.assertNotIn(f'data-job-id="{self.job_id}"'.encode(),queue.data)
        self.assertIn(f'data-job-id="{self.job_id}"'.encode(),summary.data)
        self.assertIn('✓ Uplink VLAN 102'.encode(),summary.data)
        self.assertIn('✓ VLAN 1043'.encode(),summary.data)
        self.assertIn(b'2026-11-16 16:00:00 UTC',summary.data)
        self.assertIn(b'BLDG-2_APT-102_AP',summary.data)
        self.assertIn(b'Check DHCP hostname',summary.data)
        self.assertNotIn(b'/provision"',summary.data)
        self.assertEqual(len(module.list_jobs()),0)
        self.assertEqual(len(module.list_jobs(include_completed=True)),1)

    def ap_scan_reader(self, *, reverse=False, switch_port='8'):
        fake=reader(Controller())
        switch={'mac':job()['switch_mac'],'type':'switch','disconnected':False}
        ap={'mac':job()['ap_confirmed_mac'],'type':'ap','disconnected':False}
        if reverse:
            switch.update(type='other',omadaDeviceType='switch',wiredUpInfo={})
            ap['successors']=[switch];roots=[ap]
        else:
            ap['wiredUpInfo']={'upLinkPort':{'port':switch_port}}
            switch['successors']=[ap];roots=[switch]
        fake.get_site_topology.return_value={'topologyArray':roots}
        fake.list_switch_port_details.return_value=[]
        return fake

    def saved_job(self):
        with module.db_connection() as db:
            return dict(db.execute('SELECT * FROM unit_jobs WHERE id=?',(self.job_id,)).fetchone())

    def test_hostname_action_rejects_missing_csrf_and_active_jobs(self):
        with patch.object(module, 'OmadaProvisioningServices') as services:
            response = self.client.post(f'/queue/{self.job_id}/sync-hostname', data={'return_to': 'summary'})
            self.assertIn('/summary?', response.location)
            services.assert_not_called()
            with self.client.session_transaction() as session:
                session['csrf_token'] = 'hostname-token'
            self.saved_run(self.job_id, 'queued', verified=False)
            self.client.post(f'/queue/{self.job_id}/sync-hostname', data={'csrf_token': 'hostname-token'})
            services.assert_not_called()

    def hostname_service(self):
        from test_switch_hostname import Controller as HostnameController
        controller = HostnameController()
        fake = reader(Controller())
        fake.list_site_devices.side_effect = controller.list_site_devices
        fake.get_switch_management_settings.side_effect = controller.get_switch_management_settings
        fake.list_switch_interfaces = controller.list_switch_interfaces
        return OmadaProvisioningServices(module, Mock(), reader=fake, writer=controller, sleep=Mock()), controller

    def test_hostname_check_and_legacy_sync_keep_history_without_any_writes(self):
        self.saved_run(self.job_id, 'complete')
        with module.db_connection() as db:
            before = [tuple(row) for row in db.execute('SELECT * FROM provision_runs')]
            events = [tuple(row) for row in db.execute('SELECT * FROM provision_events')]
        service, controller = self.hostname_service()
        self.client.get('/summary')  # A direct Summary visit creates the CSRF token.
        with self.client.session_transaction() as session:
            token = session['csrf_token']
        with patch.object(module, 'OmadaProvisioningServices', return_value=service), patch('omada_provisioner.OmadaWriteClient', side_effect=AssertionError('Hostname check must never create a writer')):
            for action in ('check-hostname', 'sync-hostname'):
                response = self.client.post(f'/queue/{self.job_id}/{action}',
                                            data={'csrf_token': token, 'return_to': 'summary'}, follow_redirects=True)
                self.assertIn(b'Automatic DHCP hostname changes are unavailable', response.data)
                self.assertNotIn(b'Controller verified', response.data)
        self.assertEqual(controller.calls, ['inventory GET', 'Agile settings GET'] * 2)
        controller.list_switch_interfaces.assert_not_called()
        self.assertEqual(self.saved_job()['hostname_state'], 'unavailable')
        self.assertEqual(self.saved_job()['status'], 'complete')
        with module.db_connection() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM provision_runs')], before)
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM provision_events')], events)
        self.assertEqual(module.list_jobs(), [])

    def test_hostname_workflow_skips_without_reads_or_writes(self):
        service, controller = self.hostname_service()
        with self.assertRaisesRegex(ProvisioningSkip, 'unavailable'):
            service.configure_hostname(self.saved_job())
        self.assertEqual(self.saved_job()['hostname_state'], 'unavailable')
        self.assertEqual(controller.calls, [])

    def test_upgrading_hostname_switch_is_unverified_without_writes(self):
        service, controller = self.hostname_service()
        controller.device['detailStatus'] = 12
        with self.assertRaisesRegex(OmadaApiError, 'finish upgrading/configuring'):
            service.check_hostname(self.saved_job())
        self.assertEqual(self.saved_job()['hostname_state'], 'unverified')
        self.assertEqual(controller.calls, ['inventory GET'])

    def test_old_hostname_success_is_invalidated_without_changing_completion(self):
        self.saved_run(self.job_id, 'complete')
        with module.db_connection() as db:
            db.execute("UPDATE unit_jobs SET hostname_state='configured' WHERE id=?", (self.job_id,))
            before = [tuple(row) for row in db.execute('SELECT * FROM provision_events')]
        module.initialize_db()
        module.initialize_db()  # Repeatable migration.
        saved = self.saved_job()
        self.assertEqual(saved['hostname_state'], 'unverified')
        self.assertEqual(saved['status'], 'complete')
        with module.db_connection() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM provision_events')], before)

    def wireless_controller(self):
        from test_wireless_management import FakeWirelessController
        self.saved_run(self.job_id, 'complete')
        return FakeWirelessController(self.saved_job())

    def wireless_token(self):
        self.client.get('/wireless')
        with self.client.session_transaction() as session:
            return session['csrf_token']

    def refresh_wireless(self, controller):
        token = self.wireless_token()
        with patch.object(module, 'OmadaClient', return_value=controller), patch.object(module, 'OmadaWriteClient', side_effect=AssertionError('A status refresh must not create a writer')):
            response = self.client.post(f'/wireless/{self.job_id}/refresh', data={'csrf_token': token}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        binding = module.wireless_binding(self.saved_job())
        self.assertTrue(binding['revision'])
        return token, binding, response

    def test_wireless_page_lists_completed_units_without_controller_calls(self):
        self.saved_run(self.job_id, 'complete')
        with patch.object(module, 'OmadaClient', side_effect=AssertionError('Opening Wireless must be local only')):
            response = self.client.get('/wireless')
        self.assertIn(b'Manage site Wi-Fi', response.data)
        self.assertIn(b'data-auto-load="1"', response.data)
        self.assertIn(b'Loading current site status', response.data)
        self.assertIn(b'href="/wireless" aria-current="page"', response.data)
        self.assertNotIn(b'Enable Wi-Fi', response.data)
        self.assertEqual(response.status_code, 200)

    def test_wireless_refresh_and_page_never_return_or_store_passwords(self):
        from test_wireless_management import OLD_PASSWORD
        controller = self.wireless_controller()
        token, binding, response = self.refresh_wireless(controller)
        self.assertEqual(binding['enabled'], 0)
        self.assertNotIn(OLD_PASSWORD.encode(), response.data)
        self.assertNotIn(OLD_PASSWORD, str(binding))
        self.assertNotIn('password', ','.join(binding))
        self.assertEqual(controller.writes, [])

    def test_wireless_toggle_preserves_completion_and_provisioning_reruns(self):
        controller = self.wireless_controller()
        token, binding, _ = self.refresh_wireless(controller)
        with module.db_connection() as db:
            before = [tuple(row) for row in db.execute('SELECT * FROM provision_events')]
        with patch.object(module, 'OmadaClient', return_value=controller), patch.object(module, 'OmadaWriteClient', return_value=controller):
            response = self.client.post(f'/wireless/{self.job_id}/apply', data={
                'csrf_token': token, 'revision': binding['revision'], 'operation': 'toggle', 'enabled': '1'}, follow_redirects=True)
        self.assertEqual(module.wireless_binding(self.saved_job())['enabled'], 1)
        self.assertEqual(module.wireless_binding(self.saved_job())['managed'], 1)
        self.assertEqual(self.saved_job()['status'], 'complete')
        self.assertEqual(len(controller.writes), 1)
        with patch.object(module, 'OmadaClient', return_value=controller), patch.object(module, 'OmadaWriteClient', side_effect=AssertionError('A rerun must preserve managed Wi-Fi')):
            result = module.apply_unit_wireless(self.saved_job())
        self.assertIn('preserved without configuration writes', result)
        self.assertTrue(controller.entries[0]['ssidEnable'])
        with module.db_connection() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM provision_events')], before)

    def test_wireless_name_and_password_are_ap_only_and_secret_safe(self):
        from test_wireless_management import NEW_PASSWORD
        controller = self.wireless_controller()
        token, binding, _ = self.refresh_wireless(controller)
        base = deepcopy(controller.ssid)
        with patch.object(module, 'OmadaClient', return_value=controller), patch.object(module, 'OmadaWriteClient', return_value=controller):
            response = self.client.post(f'/wireless/{self.job_id}/apply', data={
                'csrf_token': token, 'revision': binding['revision'], 'operation': 'settings',
                'ssid_name': 'Apartment network', 'password': NEW_PASSWORD, 'password_confirm': NEW_PASSWORD}, follow_redirects=True)
        self.assertEqual(module.wireless_binding(self.saved_job())['ssid_name'], 'Apartment network')
        self.assertNotIn(NEW_PASSWORD.encode(), response.data)
        self.assertNotIn(NEW_PASSWORD, str(module.wireless_binding(self.saved_job())))
        self.assertEqual(controller.ssid, base)
        self.assertFalse(controller.entries[0]['ssidEnable'])
        self.assertEqual(controller.entries[0]['ssidPassword'], NEW_PASSWORD)
        self.assertEqual(self.saved_job()['unit'], 'BLDG-2_APT-102')

    def test_wireless_validation_csrf_and_unfinished_units_block_controller_access(self):
        with patch.object(module, 'OmadaClient') as reader, patch.object(module, 'OmadaWriteClient') as writer:
            self.client.post(f'/wireless/{self.job_id}/refresh')
            token = self.wireless_token()
            self.client.post(f'/wireless/{self.job_id}/apply', data={'csrf_token': token, 'operation': 'settings',
                             'ssid_name': 'Name', 'password': 'short', 'password_confirm': 'short'})
            self.client.post(f'/wireless/{self.job_id}/refresh', data={'csrf_token': token})
            reader.assert_not_called()
            writer.assert_not_called()

    def test_former_control_wireless_endpoint_allows_a_verified_change(self):
        with module.db_connection() as db:
            db.execute("UPDATE unit_jobs SET site_name='Bayswater',apartment='101',unit='BLDG-2_APT-101',switch_name='BLDG-2_APT-101',resident_vlan=1042 WHERE id=?",(self.job_id,))
        controller=self.wireless_controller()
        token,binding,_=self.refresh_wireless(controller)
        with patch.object(module,'OmadaClient',return_value=controller),patch.object(module,'OmadaWriteClient',return_value=controller):
            self.client.post(f'/wireless/{self.job_id}/apply',data={'csrf_token':token,'revision':binding['revision'],'operation':'toggle','enabled':'1'})
        self.assertEqual(module.wireless_binding(self.saved_job())['enabled'],1)
        self.assertEqual(len(controller.writes),1)

    def test_wireless_active_job_blocks_manual_controller_access(self):
        controller = self.wireless_controller()
        token = self.wireless_token()
        self.saved_run(self.job_id, 'running', verified=False)
        with patch.object(module, 'OmadaClient') as reader, patch.object(module, 'OmadaWriteClient') as writer:
            self.client.post(f'/wireless/{self.job_id}/refresh', data={'csrf_token': token})
            self.client.post(f'/wireless/{self.job_id}/apply', data={'csrf_token': token, 'operation': 'toggle', 'enabled': '1'})
            reader.assert_not_called()
            writer.assert_not_called()

    def test_wireless_drift_clears_revision_without_sending_write(self):
        controller = self.wireless_controller()
        token, binding, _ = self.refresh_wireless(controller)
        controller.entries[0]['ssidEnable'] = True
        with patch.object(module, 'OmadaClient', return_value=controller), patch.object(module, 'OmadaWriteClient', return_value=controller):
            self.client.post(f'/wireless/{self.job_id}/apply', data={'csrf_token': token, 'operation': 'toggle',
                             'enabled': '1', 'revision': binding['revision']})
        self.assertEqual(controller.writes, [])
        self.assertEqual(module.wireless_binding(self.saved_job())['revision'], '')

    def test_wireless_partial_write_prevents_provisioning_reset_until_review(self):
        controller = self.wireless_controller()
        token, binding, _ = self.refresh_wireless(controller)
        controller.on_write = lambda c: c.ap.update(managementVlan=102)
        with patch.object(module, 'OmadaClient', return_value=controller), patch.object(module, 'OmadaWriteClient', return_value=controller):
            response = self.client.post(f'/wireless/{self.job_id}/apply', data={'csrf_token': token,
                'revision': binding['revision'], 'operation': 'toggle', 'enabled': '1'}, follow_redirects=True)
        self.assertIn(b'may have applied', response.data)
        saved = module.wireless_binding(self.saved_job())
        self.assertEqual((saved['managed'], saved['revision']), (1, ''))
        with self.assertRaisesRegex(OmadaApiError, 'need review'):
            module.apply_unit_wireless(self.saved_job())

    def test_wireless_refresh_can_relearn_entry_id_without_rebinding_ap_or_ssid(self):
        controller = self.wireless_controller()
        self.refresh_wireless(controller)
        controller.entries[0]['ssidEntryId'] = 99
        _, binding, _ = self.refresh_wireless(controller)
        self.assertEqual(binding['entry_id'], 99)
        self.assertEqual(controller.writes, [])

    def test_final_verification_accepts_managed_wireless_enabled_and_renamed(self):
        controller = self.wireless_controller()
        token, binding, _ = self.refresh_wireless(controller)
        controller.entries[0].update(ssidName='Custom resident Wi-Fi', ssidEnable=True)
        from wireless_management import read_wireless
        snapshot = read_wireless(controller, module, self.saved_job(), binding)
        module.save_wireless_snapshot(self.saved_job(), snapshot, 'Verified custom settings', managed=True)
        service = OmadaProvisioningServices(module, Mock(), reader=controller, writer=Mock())
        state = ('port-1', 'mgmt102', frozenset({'mgmt112'}), frozenset({'mgmt102'}), 2, True)
        service.management = state
        service._management = Mock(return_value=state)
        with patch.object(module, 'build_unit_switch_plan', return_value=Mock(changes=[])):
            result = service.verify_unit(self.saved_job())
        self.assertIn('managed resident wireless', result)
        self.assertEqual(controller.writes, [])

    def test_topology_port8_discovers_ap_without_switch_downlink_data(self):
        fake=self.ap_scan_reader()
        module.scan_ap_site(fake,'site',[self.saved_job()])
        saved=self.saved_job()
        self.assertEqual(saved['ap_check_state'],'ap_candidate_connected')
        self.assertEqual(saved['ap_candidate_mac'],job()['ap_confirmed_mac'])
        self.assertIn('topology port 8',saved['ap_check_message'])
        self.assertEqual(saved['ap_confirmed_mac'],job()['ap_confirmed_mac'])

    def test_reverse_topology_association_selects_ap_automatically_without_claiming_port(self):
        fake=self.ap_scan_reader(reverse=True)
        with module.db_connection() as db:db.execute("UPDATE unit_jobs SET ap_confirmed_mac='' WHERE id=?",(self.job_id,))
        module.scan_ap_site(fake,'site',[self.saved_job()])
        saved=self.saved_job()
        self.assertEqual(saved['ap_check_state'],'ap_candidate_topology')
        self.assertEqual(saved['ap_confirmed_mac'],job()['ap_confirmed_mac'])
        self.assertIn('switch port is not reported',saved['ap_check_message'])
        page=self.client.get('/')
        self.assertNotIn(b'Confirm AP match',page.data)
        self.assertNotIn(b'Confirm AP + continue',page.data)

    def test_topology_failure_preserves_usable_switch_port8_evidence(self):
        fake=self.ap_scan_reader()
        fake.get_site_topology.side_effect=OmadaApiError('Permission denied')
        fake.list_switch_port_details.return_value=[{'mac':job()['switch_mac'],'type':'switch','downlinkList':[{'mac':job()['ap_confirmed_mac'],'port':8}]}]
        module.scan_ap_site(fake,'site',[self.saved_job()])
        self.assertEqual(self.saved_job()['ap_check_state'],'ap_candidate_connected')

    def test_conflicting_topology_clears_confirmation_and_stops(self):
        fake=self.ap_scan_reader(switch_port='1')
        fake.list_switch_port_details.return_value=[{'mac':job()['switch_mac'],'type':'switch','downlinkList':[{'mac':job()['ap_confirmed_mac'],'port':8}]}]
        module.scan_ap_site(fake,'site',[self.saved_job()])
        saved=self.saved_job()
        self.assertEqual(saved['ap_check_state'],'ap_match_conflict')
        self.assertEqual(saved['ap_confirmed_mac'],'')

    def test_topology_can_work_when_switch_detail_endpoint_is_unavailable(self):
        fake=self.ap_scan_reader()
        fake.list_switch_port_details.side_effect=OmadaApiError('Not ready')
        module.scan_ap_site(fake,'site',[self.saved_job()])
        self.assertEqual(self.saved_job()['ap_check_state'],'ap_candidate_connected')

    def test_both_discovery_endpoints_unavailable_is_retryable_not_empty_success(self):
        fake=self.ap_scan_reader()
        fake.list_switch_port_details.side_effect=OmadaApiError('Not ready')
        fake.get_site_topology.side_effect=OmadaApiError('Not ready')
        module.scan_ap_site(fake,'site',[self.saved_job()])
        self.assertEqual(self.saved_job()['ap_check_state'],'ap_discovery_wait')

    def test_discovery_keeps_polling_for_ap_that_takes_three_minutes(self):
        elapsed=[0];events=[];sleeps=[]
        def sleep(seconds):sleeps.append(seconds);elapsed[0]+=seconds
        def scan(*args):
            if elapsed[0]>=180:
                module.set_ap_check_result(self.job_id,'ap_candidate_connected','Found',job()['ap_confirmed_mac'],'AP')
            else:module.set_ap_check_result(self.job_id,'port8_empty','Not ready')
        service=OmadaProvisioningServices(module,lambda *e:events.append(e),reader=Mock(),sleep=sleep,clock=lambda:elapsed[0])
        with patch.dict(os.environ,{'OMADA_AP_WAIT_SECONDS':'300','OMADA_AP_POLL_INTERVAL_SECONDS':'10'}),patch.object(module,'scan_ap_site',side_effect=scan) as scanned:
            self.assertIn('Automatically selected AP',service.match_ap(self.saved_job()))
        self.assertEqual(elapsed[0],180)
        self.assertEqual(scanned.call_count,19)
        self.assertEqual(sleeps,[10]*18)
        self.assertTrue(any('180s elapsed' in e[2] for e in events))

    def test_discovery_deadline_uses_real_elapsed_time_and_caps_last_sleep(self):
        elapsed=[0];sleeps=[]
        def sleep(seconds):sleeps.append(seconds);elapsed[0]+=seconds
        def scan(*args):module.set_ap_check_result(self.job_id,'ap_not_in_inventory','Device inventory still populating')
        service=OmadaProvisioningServices(module,Mock(),reader=Mock(),sleep=sleep,clock=lambda:elapsed[0])
        with patch.dict(os.environ,{'OMADA_AP_WAIT_SECONDS':'25','OMADA_AP_POLL_INTERVAL_SECONDS':'10'}),patch.object(module,'scan_ap_site',side_effect=scan):
            with self.assertRaisesRegex(ProvisioningWait,'after 25s'):service.match_ap(self.saved_job())
        self.assertEqual(sleeps,[10,10,5])

    def test_confirmed_topology_match_can_continue_without_claiming_port_data(self):
        def scan(*args):module.set_ap_check_result(self.job_id,'ap_candidate_topology','Switch port unreported',job()['ap_confirmed_mac'],'AP')
        service=OmadaProvisioningServices(module,Mock(),reader=Mock(),sleep=Mock())
        with patch.object(module,'scan_ap_site',side_effect=scan):result=service.match_ap(self.saved_job())
        self.assertIn('switch port unreported',result)
        self.assertIn('Automatically selected AP',result)
        service.sleep.assert_not_called()

    def test_pending_port8_ap_is_selected_without_a_confirmation_post(self):
        fake=self.ap_scan_reader()
        fake.list_site_devices.return_value=[fake.list_site_devices.return_value[0]]
        fake.list_pending_devices.return_value=[{'mac':job()['ap_candidate_mac'],'type':'ap','status':2}]
        with module.db_connection() as db:db.execute("UPDATE unit_jobs SET ap_confirmed_mac='' WHERE id=?",(self.job_id,))
        module.scan_ap_site(fake,'site',[self.saved_job()])
        self.assertEqual(self.saved_job()['ap_check_state'],'ap_candidate_pending')
        self.assertEqual(self.saved_job()['ap_confirmed_mac'],job()['ap_candidate_mac'])

    def test_ambiguous_discovery_stops_without_assigning_any_ap(self):
        fake=self.ap_scan_reader()
        fake.get_site_topology.return_value={'topologyArray':[]}
        fake.list_switch_port_details.return_value=[{'mac':job()['switch_mac'],'type':'switch','downlinkList':[
            {'mac':job()['ap_candidate_mac'],'port':8},{'mac':'11-22-33-44-55-77','port':8}]}]
        module.scan_ap_site(fake,'site',[self.saved_job()])
        self.assertEqual(self.saved_job()['ap_check_state'],'port8_ambiguous')
        self.assertEqual(self.saved_job()['ap_confirmed_mac'],'')

    def test_auto_selection_rejects_stale_candidate_site_and_switch(self):
        for fields,options in (({'ap_candidate_mac':'11-22-33-44-55-77'},{}),({'site_id':'changed'},{'site_id':'site'}),({'switch_mac':'AA-BB-CC-DD-EE-00'},{'switch_mac':job()['switch_mac']})):
            with self.subTest(fields=fields):
                with module.db_connection() as db:
                    db.execute("UPDATE unit_jobs SET ap_check_state='ap_candidate_connected',ap_confirmed_mac='',ap_candidate_mac=?,site_id='site',switch_mac=? WHERE id=?",(job()['ap_candidate_mac'],job()['switch_mac'],self.job_id))
                    db.execute('UPDATE unit_jobs SET '+','.join(f'{k}=?' for k in fields)+' WHERE id=?',(*fields.values(),self.job_id))
                with self.assertRaises(OmadaApiError):module.select_ap_match(self.job_id,job()['ap_candidate_mac'],**options)
                self.assertEqual(self.saved_job()['ap_confirmed_mac'],'')

    def test_concurrent_units_cannot_auto_select_the_same_ap(self):
        import threading
        with module.db_connection() as db:
            db.execute("UPDATE unit_jobs SET ap_check_state='ap_candidate_connected',ap_confirmed_mac='' WHERE id=?",(self.job_id,))
            values={**job(),'unit':'BLDG-2_APT-103','apartment':'103','ap_check_state':'ap_candidate_connected','ap_confirmed_mac':''}
            other=db.execute(f"INSERT INTO unit_jobs ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",tuple(values.values())).lastrowid
        outcomes=[];barrier=threading.Barrier(2)
        def claim(identity):
            barrier.wait(timeout=3)
            try:module.select_ap_match(identity,job()['ap_candidate_mac']);outcomes.append('selected')
            except OmadaApiError:outcomes.append('conflict')
        threads=[threading.Thread(target=claim,args=(identity,)) for identity in (self.job_id,other)]
        for thread in threads:thread.start()
        for thread in threads:thread.join(4)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertCountEqual(outcomes,['selected','conflict'])
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM unit_jobs WHERE ap_confirmed_mac=?',(job()['ap_candidate_mac'],)).fetchone()[0],1)

    def test_connected_ap_does_not_turn_unreported_port_into_claimed_port8(self):
        saved=self.saved_job();saved['ap_check_state']='ap_candidate_topology'
        service=OmadaProvisioningServices(module,Mock(),reader=reader(Controller()))
        service.ensure_ap(saved)
        self.assertEqual(self.saved_job()['ap_check_state'],'ap_candidate_topology')

    def test_switch_readiness_waits_for_initial_configuration_and_stable_ports(self):
        elapsed=[0];fake=reader(Controller());writer=Mock();events=[]
        fake.list_site_devices.side_effect=lambda *args:[{'mac':job()['switch_mac'],'type':'switch','status':1,'detailStatus':10 if elapsed[0]<10 else 14}]
        def sleep(seconds):elapsed[0]+=seconds
        service=OmadaProvisioningServices(module,lambda *e:events.append(e),reader=fake,writer=writer,sleep=sleep,clock=lambda:elapsed[0])
        service._wait_device_ready(job(),job()['switch_mac'],'switch',quiet_seconds=10)
        self.assertEqual(elapsed[0],20)
        self.assertTrue(any('status 10' in event[2] for event in events))
        self.assertEqual(fake.get_switch_port_configuration.call_count,3)
        self.assertEqual(writer.mock_calls,[])

    def test_switch_quiet_period_restarts_when_initial_port_config_changes(self):
        elapsed=[0];controller=Controller();fake=reader(controller)
        def ports(*args):
            if elapsed[0]>=5:controller.rows[2]['nativeNetworkId']='initial-config'
            return controller.get_switch_port_configuration(*args)
        fake.get_switch_port_configuration.side_effect=ports
        def sleep(seconds):elapsed[0]+=seconds
        service=OmadaProvisioningServices(module,Mock(),reader=fake,sleep=sleep,clock=lambda:elapsed[0])
        service._wait_device_ready(job(),job()['switch_mac'],'switch',quiet_seconds=10)
        self.assertEqual(elapsed[0],15)
        self.assertEqual(controller.calls,[])

    def test_device_that_remains_configuring_pauses_without_overrides(self):
        elapsed=[0];fake=reader(Controller());writer=Mock()
        fake.list_site_devices.return_value=[{'mac':job()['switch_mac'],'type':'switch','status':1,'detailStatus':11}]
        def sleep(seconds):elapsed[0]+=seconds
        service=OmadaProvisioningServices(module,Mock(),reader=fake,writer=writer,sleep=sleep,clock=lambda:elapsed[0])
        with self.assertRaisesRegex(ProvisioningWait,'no override was submitted'):
            service._wait_device_ready(job(),job()['switch_mac'],'switch',quiet_seconds=10)
        self.assertEqual(elapsed[0],180)
        self.assertEqual(writer.mock_calls,[])

    def test_ap_status_connected_but_configuring_is_not_ready_for_wlan_override(self):
        elapsed=[0];fake=reader(Controller())
        fake.list_site_devices.side_effect=lambda *args:[{'mac':job()['ap_confirmed_mac'],'type':'ap','status':1,'detailStatus':11 if elapsed[0]<5 else 14}]
        def sleep(seconds):elapsed[0]+=seconds
        service=OmadaProvisioningServices(module,Mock(),reader=fake,sleep=sleep,clock=lambda:elapsed[0])
        service._wait_device_ready(job(),job()['ap_confirmed_mac'],'ap')
        self.assertEqual(elapsed[0],5)

    def test_ap_result_shows_when_topology_and_port_table_agree(self):
        fake=self.ap_scan_reader()
        fake.list_switch_port_details.return_value=[{'mac':job()['switch_mac'],'type':'switch','downlinkList':[{'mac':job()['ap_confirmed_mac'],'port':8}]}]
        module.scan_ap_site(fake,'site',[self.saved_job()])
        message=self.saved_job()['ap_check_message']
        self.assertIn('Omada downlink + topology port 8',message)
        self.assertIn('topology checked',message)

    def test_summary_never_claims_verified_values_without_final_readback(self):
        self.saved_run(self.job_id,'complete',verified=False)
        page=self.client.get('/summary')
        self.assertIn(b'Verification record unavailable',page.data)
        self.assertNotIn('✓'.encode(),page.data)

    def test_waiting_and_failed_stay_in_queue_and_out_of_summary(self):
        for state in ('waiting','failed','interrupted','cancelled'):
            with self.subTest(state=state):
                self.saved_run(self.job_id,state)
                self.assertIn(f'data-job-id="{self.job_id}"'.encode(),self.client.get('/').data)
                self.assertNotIn(f'data-job-id="{self.job_id}"'.encode(),self.client.get('/summary').data)

    def test_clear_removes_all_idle_states_but_preserves_active_and_summary(self):
        # Initialize recovery before constructing deliberately active fake runs.
        self.client.get('/')
        ids={}
        for n,state in enumerate(('prepared','waiting','failed','interrupted','cancelled','complete','queued','running')):
            with module.db_connection() as db:
                values={**job(),'unit':f'Test-{n}','apartment':str(200+n),'switch_mac':f'AA-BB-CC-DD-EE-{n:02X}'}
                cursor=db.execute(f"INSERT INTO unit_jobs ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",tuple(values.values()))
                ids[state]=cursor.lastrowid
            if state!='prepared':self.saved_run(ids[state],state)
        with self.client.session_transaction() as session:session['csrf_token']='test-token'
        with patch.object(module,'OmadaWriteClient') as writer:
            page=self.client.post('/queue/clear',data={'csrf_token':'test-token'},follow_redirects=True)
        self.assertIn(b'Cleared 6 queue entries',page.data)
        self.assertIn(b'Kept 2 queued or running units',page.data)
        writer.assert_not_called()
        with module.db_connection() as db:
            remaining={r['id'] for r in db.execute('SELECT id FROM unit_jobs')}
        self.assertEqual(remaining,{ids[s] for s in ('complete','queued','running')})
        self.assertIn(f'data-job-id="{ids["complete"]}"'.encode(),self.client.get('/summary').data)

    def test_worker_panel_reads_local_progress_without_controller_calls(self):
        self.client.get('/')
        self.saved_run(self.job_id,'running')
        with module.db_connection() as db:
            db.execute("UPDATE provision_runs SET worker_slot=1,activity='blocked',message='Waiting for the site configuration slot' WHERE job_id=?",(self.job_id,))
        with patch.object(module,'OmadaClient') as reader,patch.object(module,'OmadaWriteClient') as writer:
            page=self.client.get('/')
        self.assertIn(b'aria-label="Worker activity"',page.data)
        self.assertIn(b'Waiting for site slot',page.data)
        self.assertIn(f'data-worker-job="{self.job_id}"'.encode(),page.data)
        reader.assert_not_called();writer.assert_not_called()

    def test_stop_resume_controls_hold_dispatch_without_controller_requests(self):
        self.client.get('/')
        with self.client.session_transaction() as session:session['csrf_token']='test-token'
        with patch.object(module,'OmadaWriteClient') as writer:
            page=self.client.post('/queue/stop-after-current',data={'csrf_token':'test-token'},follow_redirects=True)
            self.assertIn(b'Queue paused',page.data)
            self.assertIn(b'Resume queue',page.data)
            blocked=self.client.post(f'/queue/{self.job_id}/provision',data={'csrf_token':'test-token'},follow_redirects=True)
            self.assertIn(b'The queue is paused',blocked.data)
            self.assertFalse(module.get_provisioner().snapshot()['running'])
            page=self.client.post('/queue/resume',data={'csrf_token':'test-token'},follow_redirects=True)
            self.assertIn(b'Queue resumed',page.data)
            self.assertFalse(module.get_provisioner().snapshot()['paused'])
        writer.assert_not_called()

    def test_stop_and_resume_require_current_csrf_token(self):
        self.client.post('/queue/stop-after-current')
        self.assertFalse(module.get_provisioner().snapshot()['paused'])
        module.get_provisioner().stop_after_current()
        self.client.post('/queue/resume')
        self.assertTrue(module.get_provisioner().snapshot()['paused'])

    def test_clear_without_token_preserves_entries(self):
        self.saved_run(self.job_id,'waiting')
        self.client.post('/queue/clear')
        self.assertEqual(len(module.list_jobs()),1)

    def test_completed_device_is_still_protected_against_duplicate_intake(self):
        self.saved_run(self.job_id,'complete')
        page=self.client.post('/queue',data={'batch':'Test,2,102,1043,1,AA-BB-CC-DD-EE-FF'})
        self.assertEqual(page.status_code,400)
        self.assertIn(b'Check the Queue or Summary tab',page.data)
        self.assertEqual(len(module.list_jobs(include_completed=True)),1)

    def test_adoption_in_progress_is_observed_without_resubmitting(self):
        fake=reader(Controller());writer=Mock()
        pending={'mac':job()['ap_confirmed_mac'],'type':'ap','status':2,'detailStatus':22}
        fake.list_site_devices.return_value=[{**pending,'status':1}]
        service=OmadaProvisioningServices(module,Mock(),reader=fake,writer=writer,sleep=Mock())
        service._connect(job(),pending,'ap','ap')
        writer.start_adopt_device.assert_not_called()

    def test_disconnected_device_is_never_readopted(self):
        writer=Mock()
        service=OmadaProvisioningServices(module,Mock(),reader=reader(Controller()),writer=writer)
        with self.assertRaises(ProvisioningWait):
            service._connect(job(),{'mac':job()['switch_mac'],'type':'switch','status':0},'switch','switch')
        writer.start_adopt_device.assert_not_called()

    def test_rename_sends_name_only_and_verifies_preserved_ports(self):
        fake=reader(Controller());writer=Mock()
        current={'mac':job()['switch_mac'],'type':'switch','status':1,'model':'ES208GP','name':'Old'}
        fake.list_site_devices.side_effect=[[current],[{**current,'name':job()['unit']}]]
        service=OmadaProvisioningServices(module,Mock(),reader=fake,writer=writer,sleep=Mock())
        self.assertIn('Renamed and verified',service.rename_switch(job()))
        writer.rename_device.assert_called_once_with('site',current['mac'],job()['unit'],kind='switch',agile=True)
        self.assertEqual(fake.get_switch_port_configuration.call_count,2)

    def test_rescan_preserves_same_confirmed_ap_and_clears_changed_match(self):
        module.set_ap_check_result(self.job_id,'ap_candidate_connected','Same',job()['ap_confirmed_mac'],'AP')
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT ap_confirmed_mac FROM unit_jobs WHERE id=?',(self.job_id,)).fetchone()[0],job()['ap_confirmed_mac'])
        module.set_ap_check_result(self.job_id,'ap_candidate_pending','Changed','11-22-33-44-55-77','New AP')
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT ap_confirmed_mac FROM unit_jobs WHERE id=?',(self.job_id,)).fetchone()[0],'')

    def test_confirm_pending_ap_resumes_waiting_workflow_once(self):
        with self.client.session_transaction() as session:session['csrf_token']='test-token'
        with module.db_connection() as db:
            db.execute("UPDATE unit_jobs SET ap_check_state='ap_candidate_pending',ap_confirmed_mac='' WHERE id=?",(self.job_id,))
            db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (?,'waiting','ap_match','Confirm AP','test')",(self.job_id,))
        manager=Mock()
        with patch.object(module,'get_provisioner',return_value=manager):
            self.client.post(f'/queue/{self.job_id}/confirm-ap',data={'csrf_token':'test-token'})
        manager.enqueue.assert_called_once_with([self.job_id])

    def test_active_unit_rejects_removal_and_manual_writes(self):
        with module.db_connection() as db:
            db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (?,'running','ports','Working','test')",(self.job_id,))
        with patch.object(module,'get_provisioner'),patch.object(module,'apply_unit_switch_vlans') as apply:
            for action in ('remove','apply-switch-vlans'):
                response=self.client.post(f'/queue/{self.job_id}/{action}')
                self.assertIn('queued+or+running',response.location)
        apply.assert_not_called()
        with module.db_connection() as db:
            self.assertIsNotNone(db.execute('SELECT id FROM unit_jobs WHERE id=?',(self.job_id,)).fetchone())

    def test_intake_rejects_reserved_vlans_and_invalid_uplink(self):
        for vlan, uplink in ((102, 1), (112, 1), (1043, 8), (1043, "unknown")):
            with self.subTest(vlan=vlan, uplink=uplink):
                jobs, errors = module.parse_batch(f"Test,2,102,{vlan},{uplink}")
                self.assertEqual(jobs, [])
                self.assertTrue(errors)

    def test_intake_copies_location_and_apartment_literally(self):
        for prefix in ('FLOOR-3', 'BLDG-2', 'East Wing', 'Level-03', '2'):
            for apartment in ('003', 'APT-003', 'Suite-A', 'Unit 7B'):
                with self.subTest(prefix=prefix, apartment=apartment):
                    jobs, errors = module.parse_batch(f'Test, {prefix} , {apartment} ,1402,1')
                    self.assertEqual(errors, [])
                    self.assertEqual(jobs[0]['unit'], f'{prefix}_{apartment}')
                    self.assertEqual(jobs[0]['switch_name'], f'{prefix}_{apartment}')
                    self.assertEqual(jobs[0]['building'], prefix)
                    self.assertEqual(jobs[0]['apartment'], apartment)

    def test_location_and_legacy_csv_headers_and_missing_site_are_recognized(self):
        for label in ('Location', 'Prefix', 'Floor', 'Building'):
            for optional in ('', ',optionalMAC', ',optionalMAC,optionalAPName'):
                with self.subTest(label=label, optional=optional):
                    header = f'{label},Apartment,ResidentVLAN,UplinkPort{optional}'
                    jobs, errors = module.parse_batch(f'Site,{header}\nTest,FLOOR-3,301,1402,1')
                    self.assertEqual(errors, [])
                    self.assertEqual(jobs[0]['unit'], 'FLOOR-3_301')
                    _, errors = module.parse_batch(header)
                    self.assertIn('no Site column', errors[0])

    def test_floor_intake_renders_all_targets_and_preserves_saved_legacy_job(self):
        before = self.saved_job()
        with patch.object(module, 'OmadaClient') as client, patch.object(module, 'OmadaWriteClient') as writer:
            page = self.client.post('/provisioning/queue', data={'batch':'Test,FLOOR-3,Suite-A,1402,1'}, follow_redirects=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn(b'FLOOR-3_Suite-A_VLAN', page.data)
        self.assertIn(b'Target: FLOOR-3_Suite-A_AP', page.data)
        self.assertIn(b'data-label="SSID">FLOOR-3_Suite-A', page.data)
        self.assertIn(b'BLDG-2_APT-102_VLAN', page.data)
        self.assertNotIn(b'BLDG-FLOOR-', page.data)
        self.assertEqual(self.saved_job(), before)
        client.assert_not_called()
        writer.assert_not_called()

    def test_explicit_building_prefix_still_matches_completed_history_without_mac(self):
        self.saved_run(self.job_id, 'complete')
        page = self.client.post('/provisioning/queue', data={'batch':'Test,BLDG-2,APT-102,1043,1'})
        self.assertEqual(page.status_code, 400)
        self.assertIn(b'BLDG-2_APT-102 is already saved', page.data)
        self.assertEqual(len(module.list_jobs(include_completed=True)), 1)

    def test_duplicate_location_and_apartment_are_site_scoped(self):
        _, errors = module.parse_batch('Test,FLOOR-3,301,1402,1\ntest,floor-3,301,1403,1')
        self.assertIn('more than once', errors[0])
        jobs, errors = module.parse_batch('Test,FLOOR-3,301,1402,1\nOther,FLOOR-3,301,1403,1')
        self.assertEqual(errors, [])
        self.assertEqual(len(jobs), 2)

    def test_network_helpers_use_saved_unit_for_floor_and_legacy_jobs(self):
        for selected in (job(), {**job(), 'building':'FLOOR-3', 'apartment':'Suite-A', 'unit':'FLOOR-3_Suite-A'}):
            with self.subTest(unit=selected['unit']):
                fake = reader(Controller())
                with patch.object(module, 'OmadaClient', return_value=fake), patch.object(module, 'ensure_resident_network') as ensure:
                    module.ensure_unit_resident_network(selected)
                self.assertEqual(ensure.call_args.args[4], selected['unit'] + '_VLAN')
                fake.get_lan_network_detail.return_value = {
                    **fake.list_lan_networks.return_value[-1], 'name':selected['unit'] + '_VLAN', 'igmpSnoopEnable':False}
                with patch.object(module, 'OmadaClient', return_value=fake), patch.object(module, 'OmadaWriteClient') as writer:
                    self.assertIn('No write was needed', module.apply_unit_resident_vlan_name(selected))
                writer.assert_not_called()

    def test_review_and_workflow_reuse_existing_vlan_with_old_unit_name(self):
        fake=reader(Controller())
        old_name='Old-Building_APT-102_VLAN'
        fake.list_lan_networks.return_value[-1]['name']=old_name
        before=deepcopy(fake.list_lan_networks.return_value)
        with patch.object(module,'OmadaClient',return_value=fake), patch.object(module,'OmadaWriteClient') as writer:
            page=self.client.post(f'/queue/{self.job_id}/review',follow_redirects=True)
            summary=OmadaProvisioningServices(module,Mock(),reader=fake).ensure_network(self.saved_job())
        self.assertIn(f'Reuse resident network {old_name} for VLAN 1043'.encode(),page.data)
        self.assertNotIn(b'Resident network plan blocked:',page.data)
        self.assertIn(f'Reused resident VLAN 1043: {old_name}',summary)
        self.assertEqual(fake.list_lan_networks.return_value,before)
        writer.assert_not_called()

    def test_floor_review_uses_same_network_name_as_workflow(self):
        with module.db_connection() as db:
            db.execute("UPDATE unit_jobs SET building='FLOOR-3',apartment='301',unit='FLOOR-3_APT-301',switch_name='FLOOR-3_APT-301' WHERE id=?", (self.job_id,))
        fake = reader(Controller())
        fake.list_lan_networks.return_value = fake.list_lan_networks.return_value[:2]
        with patch.object(module, 'OmadaClient', return_value=fake), patch.object(module, 'OmadaWriteClient') as writer:
            page = self.client.post(f'/queue/{self.job_id}/review', follow_redirects=True)
        self.assertIn(b'Create resident network FLOOR-3_APT-301_VLAN', page.data)
        self.assertNotIn(b'BLDG-FLOOR-', page.data)
        writer.assert_not_called()

    def test_floor_summary_preserves_saved_verification_and_names(self):
        with module.db_connection() as db:
            db.execute("UPDATE unit_jobs SET building='FLOOR-3',apartment='301',unit='FLOOR-3_APT-301',switch_name='FLOOR-3_APT-301' WHERE id=?", (self.job_id,))
        self.saved_run(self.job_id, 'complete')
        page = self.client.get('/provisioning/summary')
        self.assertIn(b'FLOOR-3_APT-301_AP', page.data)
        self.assertIn(b'Uplink VLAN 102', page.data)
        self.assertNotIn(b'BLDG-FLOOR-', page.data)

    def test_location_quotes_remain_literal_in_action_confirmation(self):
        import html
        import json
        import re
        name = "O'Brien_APT-301"
        with module.db_connection() as db:
            db.execute('UPDATE unit_jobs SET unit=?,switch_name=? WHERE id=?', (name, name, self.job_id))
        page = self.client.get('/provisioning/').data.decode()
        handlers = [html.unescape(value) for value in re.findall(r'onsubmit="([^"]*)"', page)]
        messages = [json.loads(value[len('return confirm('):-2]) for value in handlers
                    if value.startswith('return confirm("')]
        self.assertTrue(any(message.startswith('Provision ' + name + '?') for message in messages))
        self.assertTrue(any(name + '_VLAN' in message for message in messages))

    def test_packaged_intake_example_preserves_literal_location_and_apartment(self):
        text = (Path(module.__file__).parent / 'examples/resident-intake.csv').read_text(encoding='utf-8')
        jobs, errors = module.parse_batch(text)
        self.assertEqual(errors, [])
        self.assertTrue(jobs)
        self.assertTrue(all(selected['building'].startswith('BLDG-') for selected in jobs))
        import csv
        first = next(row for row in csv.reader(text.splitlines()) if row and row[0] != 'Site' and not row[0].startswith('#'))
        self.assertEqual(jobs[0]['unit'], first[1].strip() + '_' + first[2].strip())

    def test_discovery_skips_fallbacks_when_selected_site_has_switch(self):
        fake = reader(Controller())
        matches, source, errors = module.discover_switch(fake, job(), 'site', fake.list_site_devices(), {})
        self.assertEqual(source, 'site')
        self.assertEqual(len(matches), 1)
        self.assertEqual(errors, [])
        fake.list_pending_devices.assert_not_called()
        fake.list_unassigned_devices.assert_not_called()

    def test_pending_global_switch_is_not_treated_as_connected_or_adopted(self):
        fake = reader(Controller())
        fake.list_site_devices.return_value = []
        fake.list_pending_devices.return_value = []
        fake.list_unassigned_devices.return_value = [{'mac':job()['switch_mac'],'type':'switch','name':'Pending pilot','status':2}]
        with patch.object(module, 'OmadaClient', return_value=fake), patch.object(module, 'OmadaWriteClient') as writer:
            response = self.client.post(f'/queue/{self.job_id}/check', follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        with module.db_connection() as db:
            saved = db.execute('SELECT * FROM unit_jobs WHERE id=?', (self.job_id,)).fetchone()
        self.assertEqual(saved['check_state'], 'global_pending')
        self.assertEqual(saved['site_id'], 'site')
        self.assertIn(b'Switch pending in Global View', response.data)
        self.assertNotIn(b'Apply switch VLANs', response.data)
        writer.assert_not_called()

    def test_site_pending_inventory_takes_precedence_over_global(self):
        fake = reader(Controller())
        fake.list_pending_devices.return_value = [{'mac':job()['switch_mac'],'type':'switch','status':2}]
        matches, source, errors = module.discover_switch(fake, job(), 'site', [], {})
        self.assertEqual(source, 'pending')
        fake.list_unassigned_devices.assert_not_called()

    def test_pending_default_name_can_supply_missing_mac_but_never_override_one(self):
        named = {'name':job()['switch_mac'],'type':'switch','status':2}
        self.assertEqual(module.matches_job_device(job(),[named]),[named])
        for changed in ({'mac':'11-22-33-44-55-66'},{'status':1}):
            self.assertEqual(module.matches_job_device(job(),[{**named,**changed}]),[])

    def test_failed_global_lookup_reports_incomplete_discovery(self):
        fake = reader(Controller())
        fake.list_site_devices.return_value = []
        fake.list_pending_devices.return_value = []
        fake.list_unassigned_devices.side_effect = OmadaApiError('Global endpoint rejected request')
        fake.last_api_error_meta = {'error_code':-1001}
        with patch.object(module, 'OmadaClient', return_value=fake):
            response = self.client.post(f'/queue/{self.job_id}/check', follow_redirects=True)
        self.assertIn(b'Discovery is incomplete', response.data)
        self.assertIn(b'controller code -1001', response.data)
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT check_state FROM unit_jobs WHERE id=?',(self.job_id,)).fetchone()[0], 'check_error')

    def test_batch_discovery_reuses_empty_pending_and_global_inventory(self):
        second = job()
        second.update(id=self.job_id+1, apartment='103',unit='BLDG-2_APT-103',switch_name='BLDG-2_APT-103',switch_mac='AA-BB-CC-DD-EE-01',resident_vlan=1044)
        with module.db_connection() as db:
            db.execute(f"INSERT INTO unit_jobs ({', '.join(second)}) VALUES ({', '.join('?' for _ in second)})", tuple(second.values()))
        fake = reader(Controller())
        fake.list_site_devices.return_value = []
        fake.list_pending_devices.return_value = []
        fake.list_unassigned_devices.return_value = [{'mac':j['switch_mac'],'type':'switch','status':2} for j in (job(),second)]
        with patch.object(module, 'OmadaClient', return_value=fake):
            response = self.client.post('/queue/check-all', follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        fake.list_pending_devices.assert_called_once_with('site')
        fake.list_unassigned_devices.assert_called_once_with()
        self.assertEqual(response.data.count(b'Switch pending in Global View'),2)

    def test_global_assigned_or_nonpending_device_never_becomes_connected(self):
        for extra in ({'status':1}, {'status':2,'siteId':'another-site'}):
            device = {'mac':job()['switch_mac'],'type':'switch',**extra}
            module.record_switch_discovery({**job(),'id':self.job_id},'site','Test',[device],'global',[])
            with module.db_connection() as db:
                self.assertEqual(db.execute('SELECT check_state FROM unit_jobs WHERE id=?',(self.job_id,)).fetchone()[0], 'check_error')

    def test_existing_unsafe_rows_cannot_reach_any_write_stage(self):
        unsafe = job()
        unsafe["resident_vlan"] = 102
        with patch.object(module, "OmadaClient") as read_client, patch.object(module, "OmadaWriteClient") as write_client:
            for apply in (module.apply_unit_wireless, module.apply_unit_resident_vlan_name, module.apply_unit_switch_vlans):
                with self.subTest(stage=apply.__name__), self.assertRaises(OmadaApiError):
                    apply(unsafe)
            read_client.assert_not_called()
            write_client.assert_not_called()

    def test_app_apply_reconciles_switch_and_repeat_sends_no_writes(self):
        controller = Controller()
        fake = reader(controller)
        with patch.object(module, "OmadaClient", return_value=fake), patch.object(module, "OmadaWriteClient", return_value=controller):
            summary = module.apply_unit_switch_vlans(job())
            self.assertIn("Uplink VLAN 102", summary)
            self.assertEqual(len(controller.calls), 8)
            self.assertIn("No write was needed", module.apply_unit_switch_vlans(job()))
            self.assertEqual(len(controller.calls), 8)

    def test_default_interface_network_resolves_factory_access_ports(self):
        rows = ports()
        for row in rows[1:7]:
            row['networkTagsSetting'] = 0
        fake = reader(Controller(rows))
        fake.list_lan_networks.return_value.append({'id':'default','name':'Default','purpose':1,'vlanType':0,'vlan':1})
        result = module.build_unit_switch_plan(fake, 'site', job()['switch_mac'], job())
        self.assertEqual([change.number for change in result.changes], [1,8,2,3,4,5,6,7])
        self.assertEqual(result.changes[0].payload['nativeNetworkId'], 'mgmt102')
        self.assertEqual(result.changes[-1].payload['networkTagsSetting'], 2)

    def test_capacity_check_prepares_allow_all_before_new_resident_tag(self):
        rows=ports()
        for row in rows[1:7]:row['networkTagsSetting']=0
        fake=reader(Controller(rows))
        fake.list_lan_networks.return_value.append({'id':'default','name':'Default','purpose':1,'vlanType':0,'vlan':1})
        fake.list_switch_network_inventory.return_value=[{'vlan':vlan,'vlanType':0} for vlan in [1,102,112,*range(2000,2029)]]
        result=module.build_unit_switch_plan(fake,'site',job()['switch_mac'],job())
        self.assertEqual([c.phase for c in result.changes[:6]],['restrict_allow_all']*6)
        self.assertEqual(result.changes[6].number,1)
        self.assertEqual(result.changes[6].payload['nativeNetworkId'],'mgmt102')

    def test_duplicate_or_multi_vlan_networks_cannot_plan_writes(self):
        for kind in ("duplicate", "multi"):
            fake = reader(Controller())
            if kind == "duplicate":
                fake.list_lan_networks.return_value.append(deepcopy(fake.list_lan_networks.return_value[2]))
            else:
                fake.list_lan_networks.return_value[2].update(vlanType=1, vlans="102,1043")
            with self.subTest(kind=kind), self.assertRaises(OmadaApiError):
                module.build_unit_switch_plan(fake, "site", job()["switch_mac"], job())

    def test_changed_site_stops_before_writer(self):
        fake = reader(Controller())
        fake.list_sites.return_value = [{"name": "Test", "siteId": "different-site"}]
        with patch.object(module, "OmadaClient", return_value=fake), patch.object(module, "OmadaWriteClient") as writer:
            with self.assertRaisesRegex(OmadaApiError, "site ID changed"):
                module.apply_unit_switch_vlans(job())
            writer.assert_not_called()

    def test_review_renders_shared_plan_and_never_constructs_writer(self):
        fake = reader(Controller())
        with patch.object(module, "OmadaClient", return_value=fake), patch.object(module, "OmadaWriteClient") as writer:
            response = self.client.post(f"/queue/{self.job_id}/review", follow_redirects=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Protected uplink port 1", response.data)
            self.assertIn(b"Update port 1 (uplink)", response.data)
            self.assertIn(b"Update port 8 (AP)", response.data)
            writer.assert_not_called()
            fake.list_switch_ports_overview.assert_not_called()

    def test_blocked_switch_plan_is_visible_in_review(self):
        rows = ports()
        rows[0]["nativeNetworkId"] = "wrong"
        fake = reader(Controller(rows))
        with patch.object(module, "OmadaClient", return_value=fake):
            response = self.client.post(f"/queue/{self.job_id}/review", follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Switch VLAN plan blocked", response.data)
        self.assertNotIn(b"Update port 1 (uplink)", response.data)

    def test_apply_without_csrf_token_never_calls_controller(self):
        with patch.object(module, "OmadaClient") as fake:
            response = self.client.post(f"/queue/{self.job_id}/apply-switch-vlans", follow_redirects=True)
        self.assertIn(b"apply form expired", response.data)
        fake.assert_not_called()

    def test_missing_resident_network_review_proposes_creation_before_ports(self):
        fake = reader(Controller())
        fake.list_lan_networks.return_value = fake.list_lan_networks.return_value[:2]
        with patch.object(module,'OmadaClient',return_value=fake),patch.object(module,'OmadaWriteClient') as writer:
            response=self.client.post(f'/queue/{self.job_id}/review',follow_redirects=True)
        self.assertEqual(response.status_code,200)
        self.assertIn(b'Create resident network BLDG-2_APT-102_VLAN with VLAN 1043 and no port bindings.',response.data)
        self.assertIn(b'<td>Create</td>',response.data)
        self.assertIn(b'Switch port preview is deferred',response.data)
        self.assertNotIn(b'Resident network plan blocked',response.data)
        fake.get_switch_port_configuration.assert_not_called()
        writer.assert_not_called()

    def test_existing_resident_network_review_reuses_without_proposing_rename(self):
        fake=reader(Controller())
        with patch.object(module,'OmadaClient',return_value=fake):
            response=self.client.post(f'/queue/{self.job_id}/review',follow_redirects=True)
        self.assertIn(b'<td>Reuse</td>',response.data)
        self.assertNotIn(b'Rename resident network',response.data)

    def test_ensure_route_needs_csrf_before_contacting_controller(self):
        with patch.object(module,'ensure_unit_resident_network') as ensure:
            response=self.client.post(f'/queue/{self.job_id}/ensure-resident-network',follow_redirects=True)
        self.assertIn(b'apply form expired',response.data)
        ensure.assert_not_called()

    def test_site_verified_pending_switch_can_prepare_network_without_ap_match(self):
        with module.db_connection() as db:
            db.execute("UPDATE unit_jobs SET check_state='pending',ap_confirmed_mac='',ap_candidate_mac='' WHERE id=?",(self.job_id,))
        with self.client.session_transaction() as session:
            session['csrf_token']='ensure-token'
        with patch.object(module,'ensure_unit_resident_network',return_value='Created and verified resident VLAN 1043') as ensure:
            response=self.client.post(f'/queue/{self.job_id}/ensure-resident-network',data={'csrf_token':'ensure-token'},follow_redirects=True)
        self.assertEqual(response.status_code,200)
        self.assertIn(b'Created and verified resident VLAN 1043',response.data)
        self.assertIn(b'Latest result',response.data)
        self.assertIn(b'Ensure resident VLAN',response.data)
        ensure.assert_called_once()

    def test_ensure_helper_reuses_existing_network_without_writer(self):
        fake=reader(Controller())
        with patch.object(module,'OmadaClient',return_value=fake),patch.object(module,'OmadaWriteClient') as writer:
            summary=module.ensure_unit_resident_network(job())
        self.assertIn('Reused resident VLAN 1043',summary)
        writer.assert_not_called()

    def test_ensure_helper_rejects_changed_site_before_network_operation(self):
        fake=reader(Controller())
        fake.list_sites.return_value=[{'name':'Test','siteId':'changed'}]
        with patch.object(module,'OmadaClient',return_value=fake),patch.object(module,'OmadaWriteClient') as writer:
            with self.assertRaisesRegex(OmadaApiError,'site ID did not verify'):
                module.ensure_unit_resident_network(job())
        writer.assert_not_called()

    def test_http_apply_uses_live_recheck_and_reports_verified_result(self):
        controller = Controller()
        fake = reader(controller)
        with self.client.session_transaction() as session:
            session["csrf_token"] = "test-token"
        with patch.object(module, "OmadaClient", return_value=fake), patch.object(module, "OmadaWriteClient", return_value=controller):
            response = self.client.post(f"/queue/{self.job_id}/apply-switch-vlans", data={"csrf_token": "test-token"}, follow_redirects=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Switch VLANs applied and verified", response.data)
        self.assertEqual(controller.rows[0]["nativeNetworkId"], "mgmt102")


if __name__ == "__main__":
    unittest.main()
