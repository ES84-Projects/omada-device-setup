from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaTransportError
from site_wireless import ReadContext, read_site_ap, apply_site_change, override_payload
from test_app_safety import module
from test_wireless_management import Clock


SITE = {'siteId': 'site', 'name': 'Test'}
MAC = '11-22-33-44-55-66'


class SiteController:
    def __init__(self, multiple=True):
        self.sites = [SITE, {'siteId': 'other', 'name': 'Other'}]
        self.devices = [{'mac': MAC, 'name': 'Outside-tool AP', 'type': 'ap', 'status': 1, 'detailStatus': 14}]
        self.groups = [{'wlanId': 'group', 'name': 'Existing shared group'}]
        self.bases = {'ssid-a': {'ssidId': 'ssid-a', 'name': 'Existing network', 'security': 3,
                                'vlanEnable': True, 'vlanId': 1043, 'pskSetting': {'securityKey': 'base-test-password'}}}
        self.indices = {7: 'ssid-a'}
        raw = [{'index': 7, 'enable': False, 'ssid': 'Existing network', 'psk': 'base-test-password',
                'security': 3, 'ssidEnable': False, 'vlanEnable': False, 'vlanPoolIds': '1043'}]
        if multiple:
            self.bases['ssid-b'] = {'ssidId': 'ssid-b', 'name': 'Guest', 'security': 3,
                                   'vlanEnable': False, 'pskSetting': {'securityKey': 'guest-test-password'}}
            self.indices[8] = 'ssid-b'
            raw.append({'index': 8, 'enable': True, 'ssid': 'Guest custom', 'psk': 'custom-guest-password',
                        'security': 3, 'ssidEnable': True, 'vlanEnable': True, 'vlanPoolIds': '1043,1044'})
        self.raws = {MAC: {'mac': MAC, 'site': 'site', 'wlanId': 'group', 'mvlanEnable': False,
                          'mvlanNetworkId': None, 'ipSetting': {'mode': 'dhcp'}, 'ssidOverrides': raw}}
        self.writes = []
        self.after_write = None
        self.group_reads = 0

    def list_sites(self): return deepcopy(self.sites)
    def list_site_devices(self, site): return deepcopy(self.devices if site == 'site' else [])
    def list_wlan_groups(self, site): return deepcopy(self.groups if site == 'site' else [])
    def list_ssids(self, *_):
        self.group_reads += 1
        return [{'ssidId': key} for key in self.bases]
    def get_ssid_detail(self, site, group, ssid): return deepcopy(self.bases[ssid])
    def get_ap_wireless_settings(self, site, mac): return deepcopy(self.raws[mac])
    def get_ap_detail(self, site, mac): return {'wlanId':self.raws[mac]['wlanId'],'ipSetting':{'mode':'dhcp'}}
    def get_ap_wlan_override_config(self, site, mac):
        rows = []
        for entry in self.raws[mac]['ssidOverrides']:
            ssid = self.indices[entry['index']]
            base = self.bases[ssid]
            rows.append({'ssidId': ssid, 'ssidEntryId': entry['index'],
                         'ssidName': entry['ssid'] if entry['enable'] else base['name'],
                         'ssidPassword': entry.get('psk') if entry['enable'] else base.get('pskSetting', {}).get('securityKey'),
                         'ssidEnable': entry['ssidEnable'], 'security': base['security'],
                         'vlanEnable': entry['vlanEnable']})
        return {'ssidOverrides': rows}
    def patch_ap_wlan_override_config(self, site, mac, payload):
        self.writes.append((site,mac,deepcopy(payload)))
        for change in payload:
            raw = next(row for row in self.raws[mac]['ssidOverrides'] if row['index'] == change['ssidEntryId'])
            raw.update(enable=change['overrideSsidEnable'],vlanEnable=change['overrideVlanEnable'],ssidEnable=change['ssidEnable'])
            if change['overrideSsidEnable']:
                raw['ssid'] = change['overrideSsidName']
                if 'overrideSsidPassword' in change: raw['psk'] = change['overrideSsidPassword']
            if change['overrideVlanEnable']:
                for key in ('vlanId','vlanPoolIds'):
                    if key in change: raw[key] = change[key]
        if self.after_write: self.after_write(self)


class SiteWirelessTests(unittest.TestCase):
    def setUp(self):
        self.controller = SiteController()
        self.clock = Clock()
        self.key = 'test-only-server-key'

    def binding(self):
        ap = read_site_ap(self.controller,module,SITE,MAC)
        return ap.public('ssid-a',self.key)

    def apply(self, binding=None, **options):
        binding = binding or self.binding()
        return apply_site_change(self.controller,lambda:self.controller,module,binding,binding['revision'],self.key,
                                 sleep=self.clock.sleep,clock=self.clock.now,**options)

    def test_external_ap_multi_ssid_toggle_preserves_other_overrides_and_shared_wlan(self):
        original = deepcopy(self.controller.raws[MAC]['ssidOverrides'][1])
        bases = deepcopy(self.controller.bases)
        after,_ = self.apply(operation='toggle',enabled=True)
        self.assertTrue(after.effective('ssid-a')[2])
        self.assertEqual(self.controller.raws[MAC]['ssidOverrides'][1],original)
        self.assertEqual(self.controller.bases,bases)
        payload = self.controller.writes[0][2]
        self.assertEqual(len(payload),2)
        self.assertFalse(payload[0]['overrideSsidEnable'])
        self.assertEqual(payload[1]['vlanPoolIds'],'1043,1044')

    def test_external_name_password_edit_changes_only_selected_ap_ssid(self):
        other = deepcopy(self.controller.raws[MAC]['ssidOverrides'][1])
        after,_ = self.apply(operation='settings',name='Custom network',password='new-site-password',confirmation='new-site-password')
        self.assertEqual(after.effective('ssid-a'),('Custom network','new-site-password',False))
        self.assertEqual(self.controller.raws[MAC]['ssidOverrides'][1],other)
        public = json.dumps(after.public('ssid-a',self.key))
        self.assertNotIn('new-site-password',public)
        self.assertNotIn('base-test-password',public)

    def test_password_only_keeps_profile_ssid_and_all_other_settings(self):
        bases = deepcopy(self.controller.bases)
        peer = deepcopy(self.controller.raws[MAC]['ssidOverrides'][1])
        after,_ = self.apply(operation='settings',name='Existing network',
                             password='password-only-new-key',confirmation='password-only-new-key')
        self.assertEqual(after.effective('ssid-a'),('Existing network','password-only-new-key',False))
        target = self.controller.writes[0][2][0]
        self.assertTrue(target['overrideSsidEnable'])
        self.assertEqual(target['overrideSsidName'],'Existing network')
        self.assertEqual(self.controller.bases,bases)
        self.assertEqual(self.controller.raws[MAC]['ssidOverrides'][1],peer)
        self.assertEqual(len(self.controller.writes),1)

    def test_shared_group_second_ap_is_unchanged(self):
        second = '11-22-33-44-55-77'
        self.controller.devices.append(dict(self.controller.devices[0],mac=second,name='Other AP'))
        self.controller.raws[second] = deepcopy(self.controller.raws[MAC])
        self.controller.raws[second]['mac'] = second
        other = deepcopy(self.controller.raws[second])
        self.apply(operation='toggle',enabled=True)
        self.assertEqual(self.controller.raws[second],other)

    def test_shared_wlan_reads_are_cached_only_within_discovery_request(self):
        context = ReadContext(self.controller,module,SITE)
        read_site_ap(self.controller,module,SITE,MAC,context=context)
        read_site_ap(self.controller,module,SITE,MAC,context=context)
        self.assertEqual(self.controller.group_reads,1)
        read_site_ap(self.controller,module,SITE,MAC)
        self.assertEqual(self.controller.group_reads,2)

    def test_stale_password_or_other_ssid_changes_prevent_write(self):
        binding = self.binding()
        self.controller.raws[MAC]['ssidOverrides'][1]['psk'] = 'externally-updated-key'
        with self.assertRaisesRegex(OmadaApiError,'changed since loading'):
            self.apply(binding,operation='toggle',enabled=True)
        self.assertEqual(self.controller.writes,[])

    def test_other_ssid_drift_after_patch_is_not_repaired_or_retried(self):
        self.controller.after_write = lambda c:c.raws[MAC]['ssidOverrides'][1].update(ssidEnable=False)
        with self.assertRaisesRegex(OmadaApiError,'Another SSID'):
            self.apply(operation='toggle',enabled=True)
        self.assertEqual(len(self.controller.writes),1)

    def test_lost_response_is_verified_without_replaying_write(self):
        def lost(_):raise OmadaTransportError('timeout')
        self.controller.after_write = lost
        ap,_ = self.apply(operation='toggle',enabled=True)
        self.assertTrue(ap.effective('ssid-a')[2])
        self.assertEqual(len(self.controller.writes),1)

    def test_offline_status_is_visible_without_write_controls(self):
        self.controller.devices[0].update(status=0,detailStatus=0)
        public = read_site_ap(self.controller,module,SITE,MAC).public('ssid-a',self.key)
        self.assertEqual(public['can_toggle'],0)
        with self.assertRaises(OmadaApiError):self.apply(operation='toggle',enabled=True)
        self.assertEqual(self.controller.writes,[])

    def test_non_psk_network_can_be_toggled_but_not_edited(self):
        self.controller.bases['ssid-a']['security'] = 2
        self.controller.raws[MAC]['ssidOverrides'][0]['security'] = 2
        public = self.binding()
        self.assertEqual((public['can_toggle'],public['can_edit']),(1,0))
        self.apply(public,operation='toggle',enabled=True)

    def test_former_control_can_be_managed_without_tool_history(self):
        site = {'siteId':'site','name':'Bayswater'}
        self.controller.sites[0] = site
        self.controller.bases['ssid-a']['name'] = 'BLDG-2_APT-101'
        binding = read_site_ap(self.controller,module,site,MAC).public('ssid-a',self.key)
        self.assertEqual((binding['protected'],binding['can_toggle']),(0,1))
        ap,_=apply_site_change(self.controller,lambda:self.controller,module,binding,binding['revision'],self.key,
                               operation='toggle',enabled=True,sleep=self.clock.sleep,clock=self.clock.now)
        self.assertTrue(ap.effective('ssid-a')[2])
        self.assertEqual(len(self.controller.writes),1)


class SiteWirelessRouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='site-wireless-tests-')
        self.previous = module.DB_PATH
        module.DB_PATH = str(Path(self.temp.name)/'queue.sqlite3')
        module.initialize_db()
        module.app.config.update(TESTING=True,SECRET_KEY='test-only-key')
        self.client = module.app.test_client()
        self.controller = SiteController()
        self.block = patch('requests.Session.request',side_effect=AssertionError('No controller access in tests'))
        self.block.start()
        self.reader = patch.object(module,'OmadaClient',return_value=self.controller)
        self.writer = patch.object(module,'OmadaWriteClient',return_value=self.controller)
        self.reader.start();self.writer.start()
        self.sleeper = patch('site_wireless.time.sleep',return_value=None)
        self.sleeper.start()
        self.client.get('/wireless')
        with self.client.session_transaction() as session:self.token=session['csrf_token']

    def tearDown(self):
        manager = module._PROVISIONERS.pop(module.DB_PATH,None)
        if manager:manager.pool.shutdown(wait=True)
        self.sleeper.stop();self.reader.stop();self.writer.stop();self.block.stop()
        module.DB_PATH = self.previous
        self.temp.cleanup()

    def load(self,site='site'):
        return self.client.post('/wireless/site-load',data={'csrf_token':self.token,'site_id':site})

    def target(self):
        with module.db_connection() as db:return dict(db.execute("SELECT * FROM site_wireless WHERE ssid_id='ssid-a'").fetchone())

    def test_auto_load_discovers_outside_tool_history_and_current_status(self):
        response = self.load()
        self.assertIn(b'Outside-tool AP',response.data)
        self.assertIn(b'Guest custom',response.data)
        self.assertIn(b'Enable Wi-Fi',response.data)
        self.assertIn(b'Disable Wi-Fi',response.data)
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM unit_jobs').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM provision_runs').fetchone()[0],0)
        self.assertNotIn(b'base-test-password',response.data)
        self.assertNotIn(b'custom-guest-password',response.data)

    def test_current_load_replaces_old_configured_state(self):
        self.load()
        self.controller.raws[MAC]['ssidOverrides'][0]['ssidEnable'] = True
        self.load()
        self.assertEqual(self.target()['enabled'],1)
        self.assertEqual(self.controller.writes,[])

    def test_external_apply_never_creates_adoption_jobs_or_exposes_password(self):
        self.load();target=self.target()
        response=self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'csrf_token':self.token,'revision':target['revision'],'operation':'settings','ssid_name':'New name',
            'password':'new-test-network-password','password_confirm':'new-test-network-password'})
        self.assertIn(b'New name',response.data)
        self.assertNotIn(b'new-test-network-password',response.data)
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM unit_jobs').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM unit_wireless').fetchone()[0],0)
            self.assertNotIn('new-test-network-password',str([tuple(row) for row in db.execute('SELECT * FROM site_wireless')]))

    def test_definite_rejection_shows_numeric_code_without_secret_or_uncertain_message(self):
        self.load();target=self.target()
        self.controller.last_response_meta = {'status_code': 200}
        self.controller.last_api_error_meta = {'error_code': -39304, 'message': 'echoed-private-password'}
        self.controller.patch_ap_wlan_override_config = Mock(side_effect=OmadaApiError('echoed-private-password'))
        response=self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'csrf_token':self.token,'revision':target['revision'],'operation':'settings',
            'ssid_name':'Different network','password':'echoed-private-password','password_confirm':'echoed-private-password'})
        self.assertIn(b'Omada code -39304',response.data)
        self.assertIn(b'HTTP 200',response.data)
        self.assertNotIn(b'may have applied',response.data)
        self.assertNotIn(b'echoed-private-password',response.data)
        self.controller.patch_ap_wlan_override_config.assert_called_once()
        self.assertEqual(self.target()['state'],'needs_review')
        self.assertEqual(self.target()['revision'],'')
        with module.db_connection() as db:
            self.assertNotIn('echoed-private-password',str([tuple(row) for row in db.execute('SELECT * FROM site_wireless')]))

    def test_uncertain_failure_keeps_review_state_and_does_not_echo_exception_text(self):
        self.load();target=self.target()
        def uncertain(*args,**kwargs):
            kwargs['on_submit']()
            raise OmadaApiError('potentially-secret-controller-text')
        with patch.object(module,'apply_site_change',side_effect=uncertain):
            response=self.client.post(f'/wireless/target/{target["id"]}/apply',data={
                'csrf_token':self.token,'revision':target['revision'],'operation':'toggle','enabled':'1'})
        self.assertIn(b'may have applied',response.data)
        self.assertNotIn(b'potentially-secret-controller-text',response.data)
        self.assertEqual(self.target()['revision'],'')
        self.assertEqual(self.target()['state'],'needs_review')
        self.assertEqual(self.controller.writes,[])

    def test_switching_sites_does_not_show_previous_sites_aps(self):
        self.load()
        response=self.load('other')
        self.assertNotIn(b'Outside-tool AP',response.data)
        self.assertIn(b'0 APs',response.data)

    def test_offline_unreadable_ap_does_not_show_cached_enabled_as_live(self):
        self.load()
        self.controller.get_ap_wireless_settings=Mock(side_effect=OmadaApiError('unavailable'))
        response=self.load()
        self.assertIn(b'Unavailable',response.data)
        self.assertEqual(self.target()['revision'],'')
        self.assertIsNone(self.target()['enabled'])

    def test_csrf_is_required_for_discovery_and_mutations(self):
        self.client.post('/wireless/site-load',data={'site_id':'site'})
        with module.db_connection() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM site_wireless').fetchone()[0],0)
        self.load();target=self.target()
        self.client.post(f'/wireless/target/{target["id"]}/apply',data={'operation':'toggle','enabled':'1','revision':target['revision']})
        self.assertEqual(self.controller.writes,[])

    def linked_unit(self):
        with module.db_connection() as db:
            cursor=db.execute("""INSERT INTO unit_jobs(site_name,site_id,building,apartment,unit,switch_name,switch_mac,
                ap_confirmed_mac,resident_vlan,uplink_port,status,created_at)
                VALUES ('Test','site','2','102','BLDG-2_APT-102','BLDG-2_APT-102','AA-BB-CC-DD-EE-FF',?,1043,'1','complete','test')""",(MAC,))
            return dict(db.execute('SELECT * FROM unit_jobs WHERE id=?',(cursor.lastrowid,)).fetchone())

    def test_active_provisioning_blocks_site_writes(self):
        self.load();target=self.target();job=self.linked_unit()
        with module.db_connection() as db:
            db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (?,'running','ap','Working','test')",(job['id'],))
        self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'csrf_token':self.token,'revision':target['revision'],'operation':'toggle','enabled':'1'})
        self.assertEqual(self.controller.writes,[])

    def test_site_noop_preserves_intent_for_linked_unit_without_reprovisioning(self):
        self.controller=SiteController(multiple=False)
        module.OmadaClient.return_value=self.controller
        module.OmadaWriteClient.return_value=self.controller
        job=self.linked_unit()
        self.controller.groups[0]['name']=job['unit']
        self.controller.bases['ssid-a']['name']=job['unit']
        self.controller.raws[MAC]['ssidOverrides'][0]['ssidEnable']=True
        self.load();target=self.target()
        self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'csrf_token':self.token,'revision':target['revision'],'operation':'toggle','enabled':'1'})
        binding=module.managed_wireless_binding(job)
        self.assertIsNotNone(binding)
        self.assertTrue(binding['revision'])
        self.assertEqual(binding['enabled'],1)
        self.assertEqual(self.controller.writes,[])

    def test_invalid_explicit_site_never_falls_back_to_another_site(self):
        response=self.load('nonexistent-site')
        self.assertNotIn(b'Outside-tool AP',response.data)
        self.assertIn(b'no longer visible',response.data)

    def test_missing_target_returns_404_without_controller_mutation(self):
        response=self.client.post('/wireless/target/999/apply',data={'csrf_token':self.token})
        self.assertEqual(response.status_code,404)
        self.assertEqual(self.controller.writes,[])

    def use_private_profile(self):
        from test_profile_password import ProfileController
        from profile_password import ProfilePasswordChange
        self.controller = ProfileController()
        module.OmadaClient.return_value = self.controller
        module.OmadaWriteClient.return_value = self.controller
        clock = Clock()
        factory = patch.object(module,'ProfilePasswordChange',side_effect=lambda *a,**kw:
                               ProfilePasswordChange(*a,**kw,sleep=clock.sleep,clock=clock.now))
        factory.start();self.addCleanup(factory.stop)
        self.load()

    def private_password_post(self):
        target=self.target()
        return self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'csrf_token':self.token,'revision':target['revision'],'operation':'settings',
            'ssid_name':target['ssid_name'],'password':'private-profile-route-key','password_confirm':'private-profile-route-key'})

    def test_password_only_routes_to_one_profile_patch_without_renaming(self):
        self.use_private_profile()
        self.controller.raws[MAC]['ssidOverrides'][0]['ssidEnable']=True
        self.load()
        response=self.private_password_post()
        self.assertIn(b'Profile key verified twice',response.data)
        self.assertEqual(len(self.controller.writes),1)
        self.assertEqual(self.controller.writes[0][0],'PATCH')
        self.assertTrue(self.controller.writes[0][1].endswith('/update-basic-config'))
        self.assertEqual(self.target()['ssid_name'],'Existing network')
        self.assertEqual(self.target()['enabled'],1)
        self.assertNotIn(b'private-profile-route-key',response.data)
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM unit_jobs').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM provision_runs').fetchone()[0],0)
            self.assertNotIn('private-profile-route-key',str([tuple(r) for r in db.execute('SELECT * FROM site_wireless')]))

    def test_private_profile_marks_known_manual_names_managed_and_saves_current_binding(self):
        self.use_private_profile();job=self.linked_unit()
        response=self.private_password_post()
        self.assertIn(b'Profile key verified twice',response.data)
        binding=module.managed_wireless_binding(job)
        self.assertIsNotNone(binding)
        self.assertEqual(binding['ssid_name'],'Existing network')
        self.assertTrue(binding['revision'])
        self.assertEqual(binding['state'],'verified')
        self.assertEqual(binding['wlan_id'],'group')
        self.assertNotIn('private-profile-route-key',str(binding))
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT status FROM unit_jobs WHERE id=?',(job['id'],)).fetchone()[0],'complete')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM provision_runs').fetchone()[0],0)

    def test_private_profile_rejects_shared_and_template_profiles_before_writes(self):
        self.use_private_profile()
        key='11-22-33-44-55-77'
        self.controller.devices.append(dict(self.controller.devices[0],mac=key,name='Other AP'))
        self.controller.raws[key]=dict(self.controller.raws[MAC],mac=key)
        response=self.private_password_post()
        self.assertIn(b'used by another AP',response.data)
        self.assertEqual(self.controller.writes,[])
        self.controller.devices.pop();del self.controller.raws[key]
        self.controller.groups[0]['resource']=1
        response=self.private_password_post()
        self.assertIn(b'locally owned WLAN profile',response.data)
        self.assertEqual(self.controller.writes,[])

    def test_private_profile_rejects_other_active_work_at_same_site(self):
        self.use_private_profile();job=self.linked_unit()
        with module.db_connection() as db:
            db.execute("UPDATE unit_jobs SET ap_confirmed_mac='11-22-33-44-55-77' WHERE id=?",(job['id'],))
            db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (?,'queued','queued','test','test')",(job['id'],))
        response=self.private_password_post()
        self.assertIn(b'Wait until this site is idle',response.data)
        self.assertEqual(self.controller.writes,[])

    def test_private_profile_holds_enqueue_lock_until_verification_finishes(self):
        import threading
        self.use_private_profile()
        manager=module._PROVISIONERS[module.DB_PATH]
        started,finished=threading.Event(),threading.Event()
        threads=[]
        def observe(_):
            def enqueue():
                started.set()
                manager.enqueue([])
                finished.set()
            thread=threading.Thread(target=enqueue)
            threads.append(thread);thread.start()
            self.assertTrue(started.wait(1))
            self.assertFalse(finished.wait(.03))
        self.controller.profile_after_write=observe
        response=self.private_password_post()
        self.assertIn(b'Profile key verified twice',response.data)
        self.assertTrue(finished.wait(2))
        for thread in threads:thread.join(2)

    def test_private_profile_requires_existing_capability_and_csrf_guards(self):
        self.use_private_profile()
        checker=module.app.config.get('CAPABILITY_CHECKER')
        module.app.config['CAPABILITY_CHECKER']=lambda c:c!='wireless.manage'
        try:
            self.assertEqual(self.private_password_post().status_code,403)
        finally:
            if checker is None:module.app.config.pop('CAPABILITY_CHECKER',None)
            else:module.app.config['CAPABILITY_CHECKER']=checker
        target=self.target()
        self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'operation':'settings','revision':target['revision'],'ssid_name':target['ssid_name'],
            'password':'private-profile-route-key','password_confirm':'private-profile-route-key'})
        self.assertEqual(self.controller.writes,[])

    def test_private_profile_uncertain_write_preserves_managed_guard_without_fallback(self):
        self.use_private_profile();job=self.linked_unit()
        def lost(method,path,payload):
            self.controller.writes.append(('lost',path))
            raise OmadaTransportError('lost response')
        self.controller._write=lost
        response=self.private_password_post()
        self.assertIn(b'may have applied',response.data)
        self.assertEqual(len(self.controller.writes),1)
        binding=module.managed_wireless_binding(job)
        self.assertEqual(binding['managed'],1)
        self.assertEqual(binding['revision'],'')
        self.assertEqual(self.target()['state'],'needs_review')

    def test_renamed_ssid_still_uses_only_ap_override(self):
        self.use_private_profile();target=self.target()
        response=self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'csrf_token':self.token,'revision':target['revision'],'operation':'settings',
            'ssid_name':'Resident custom name','password':'private-profile-route-key','password_confirm':'private-profile-route-key'})
        self.assertIn(b'Resident custom name',response.data)
        self.assertEqual(len(self.controller.writes),1)
        self.assertEqual(self.controller.writes[0][:2],('site',MAC))
        self.assertEqual(self.controller.bases['ssid-a']['name'],'Existing network')

    def test_private_profile_rejects_saved_resident_vlan_conflict(self):
        self.use_private_profile();job=self.linked_unit()
        with module.db_connection() as db:db.execute('UPDATE unit_jobs SET resident_vlan=2000 WHERE id=?',(job['id'],))
        response=self.private_password_post()
        self.assertIn(b'unit/AP/VLAN assignment conflicts',response.data)
        self.assertEqual(self.controller.writes,[])
        self.assertIsNone(module.managed_wireless_binding(job))

    def test_private_profile_rejects_cross_site_saved_ap_assignment(self):
        self.use_private_profile();job=self.linked_unit()
        with module.db_connection() as db:db.execute("UPDATE unit_jobs SET site_id='other' WHERE id=?",(job['id'],))
        response=self.private_password_post()
        self.assertIn(b'conflicting AP assignments',response.data)
        self.assertEqual(self.controller.writes,[])

    def use_roaming_sync(self):
        from test_ppsk_seed import FakeSeed
        from ppsk_sync import PpskMirror
        self.use_private_profile()
        self.roaming=FakeSeed()
        self.roaming.detail['ppsk'].append({'name':'4140_APT-102','vlan':1043,'psk':'old-roaming-test-key','mac':''})
        self.controller.ppsk_profiles=self.roaming.ppsk_profiles
        self.controller.ppsk_profile=self.roaming.ppsk_profile
        original=self.controller._write
        def write(method,path,payload):
            if '/ppsk-profile/' in path:
                self.controller.writes.append((method,path,deepcopy(payload)))
                return self.roaming._write(method,path,payload)
            return original(method,path,payload)
        self.controller._write=write
        reader=patch.object(module,'PpskReader',return_value=self.controller)
        reader.start();self.addCleanup(reader.stop)
        clock=Clock()
        factory=patch.object(module,'PpskMirror',side_effect=lambda *a,**kw:PpskMirror(*a,**kw,sleep=clock.sleep,clock=clock.now))
        factory.start();self.addCleanup(factory.stop)
        previous=module.app.config.get('PPSK_SYNC_BINDINGS')
        module.app.config['PPSK_SYNC_BINDINGS']={'site':{'profile_id':'profile','profile_name':'Bayswater_Roaming','public_ssid':'BW_Roaming'}}
        def restore():
            if previous is None:module.app.config.pop('PPSK_SYNC_BINDINGS',None)
            else:module.app.config['PPSK_SYNC_BINDINGS']=previous
        self.addCleanup(restore)

    def test_local_password_change_updates_private_and_vlan_owned_roaming_entry(self):
        self.use_roaming_sync();job=self.linked_unit()
        response=self.private_password_post()
        self.assertIn(b'Private and roaming passwords verified',response.data)
        self.assertEqual([w[0] for w in self.controller.writes],['PATCH','POST'])
        self.assertEqual(next(e['psk'] for e in self.roaming.detail['ppsk'] if e['vlan']==1043),'private-profile-route-key')
        self.assertNotIn(b'private-profile-route-key',response.data)
        with module.db_connection() as db:
            status=dict(db.execute('SELECT * FROM wireless_ppsk_sync').fetchone())
            self.assertEqual(status['state'],'verified')
            self.assertNotIn('private-profile-route-key',str(status))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM provision_runs').fetchone()[0],0)
        self.assertTrue(module.managed_wireless_binding(job)['managed'])

    def test_roaming_duplicate_password_stops_before_private_patch(self):
        self.use_roaming_sync()
        self.roaming.detail['ppsk'][0]['psk']='private-profile-route-key'
        response=self.private_password_post()
        self.assertIn(b'already assigned to another roaming apartment',response.data)
        self.assertEqual(self.controller.writes,[])

    def test_disabled_same_vlan_peer_cannot_replace_active_roaming_credential(self):
        self.use_roaming_sync()
        self.controller.bases['ssid-b']=deepcopy(self.controller.bases['ssid-a'])
        self.controller.bases['ssid-b'].update(ssidId='ssid-b',name='Active private peer')
        self.controller.indices[8]='ssid-b'
        self.controller.raws[MAC]['ssidOverrides'].append(dict(self.controller.raws[MAC]['ssidOverrides'][0],index=8,ssidEnable=True))
        self.controller.list_ssids=lambda site,group:[{'ssidId':s} for s in self.controller.bases]
        self.load();target=self.target()
        response=self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'csrf_token':self.token,'revision':target['revision'],'operation':'settings',
            'ssid_name':'Renamed disabled peer','password':'private-profile-route-key','password_confirm':'private-profile-route-key'})
        self.assertIn(b'sole enabled SSID',response.data)
        self.assertEqual(self.controller.writes,[])

    def test_private_verified_roaming_failure_is_visible_and_not_replayed(self):
        self.use_roaming_sync()
        self.roaming._write=Mock(side_effect=OmadaApiError('secret-roaming-controller-text'))
        response=self.private_password_post()
        self.assertIn(b'Private password verified, but roaming did not verify',response.data)
        self.assertNotIn(b'secret-roaming-controller-text',response.data)
        self.assertEqual(len(self.controller.writes),2)
        self.assertEqual(self.controller.bases['ssid-a']['pskSetting']['securityKey'],'private-profile-route-key')
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT state FROM wireless_ppsk_sync').fetchone()[0],'roaming_pending')
        response=self.load()
        self.assertIn(b'roaming_pending',response.data)
        self.assertIn(b'Private password verified, but roaming did not verify',response.data)

    def test_explicit_fresh_save_repairs_roaming_without_replaying_private_patch(self):
        self.use_roaming_sync()
        original=self.roaming._write
        self.roaming._write=Mock(side_effect=OmadaApiError('rejected'))
        self.private_password_post()
        self.roaming._write=original
        self.load()
        response=self.private_password_post()
        self.assertIn(b'Private and roaming passwords verified',response.data)
        self.assertEqual(len([w for w in self.controller.writes if w[0]=='PATCH']),1)
        self.assertEqual(len([w for w in self.controller.writes if w[0]=='POST']),2)

    def test_custom_ssid_password_mirrors_by_vlan_without_renaming_roaming_entry(self):
        self.use_roaming_sync();target=self.target()
        response=self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'csrf_token':self.token,'revision':target['revision'],'operation':'settings',
            'ssid_name':'Custom private network','password':'private-profile-route-key','password_confirm':'private-profile-route-key'})
        self.assertIn(b'Private and roaming passwords verified',response.data)
        entry=next(e for e in self.roaming.detail['ppsk'] if e['vlan']==1043)
        self.assertEqual(entry['name'],'4140_APT-102')
        self.assertEqual(entry['psk'],'private-profile-route-key')

    def test_toggle_does_not_change_roaming_key_or_entitlement(self):
        self.use_roaming_sync();target=self.target();before=deepcopy(self.roaming.detail)
        self.client.post(f'/wireless/target/{target["id"]}/apply',data={
            'csrf_token':self.token,'revision':target['revision'],'operation':'toggle','enabled':'1'})
        self.assertEqual(self.roaming.detail,before)
        self.assertEqual(self.roaming.writes,[])

    def test_legacy_local_password_path_also_mirrors_with_its_original_guards(self):
        self.use_roaming_sync();job=self.linked_unit()
        target=self.target()
        snapshot=module.read_wireless(self.controller,module,job,target)
        module.save_wireless_snapshot(job,snapshot,'fixture',managed=True)
        binding=module.wireless_binding(job)
        with patch.object(module,'completed_wireless_job',return_value=job):
            response=self.client.post(f'/wireless/{job["id"]}/apply',data={
                'csrf_token':self.token,'revision':binding['revision'],'operation':'settings',
                'ssid_name':'Legacy private custom','password':'private-profile-route-key','password_confirm':'private-profile-route-key'},follow_redirects=True)
        self.assertIn(b'Private and roaming passwords verified',response.data)
        self.assertEqual(next(e['psk'] for e in self.roaming.detail['ppsk'] if e['vlan']==1043),'private-profile-route-key')

    def test_roaming_enabled_route_keeps_csrf_capability_and_active_site_guards(self):
        self.use_roaming_sync()
        token=self.token;self.token='expired'
        self.private_password_post();self.token=token
        self.assertEqual(self.controller.writes,[])
        checker=module.app.config.get('CAPABILITY_CHECKER')
        module.app.config['CAPABILITY_CHECKER']=lambda c:c!='wireless.manage'
        try:self.assertEqual(self.private_password_post().status_code,403)
        finally:
            if checker is None:module.app.config.pop('CAPABILITY_CHECKER',None)
            else:module.app.config['CAPABILITY_CHECKER']=checker
        job=self.linked_unit()
        with module.db_connection() as db:
            db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (?,'queued','queued','test','test')",(job['id'],))
        response=self.private_password_post()
        self.assertIn(b'Wait until this site is idle',response.data)
        self.assertEqual(self.controller.writes,[])


if __name__=='__main__':unittest.main()
