"""Stateful offline profile/adoption tests; never use production SQLite or Omada."""
from copy import deepcopy
import json
from pathlib import Path
import re
import tempfile
from unittest import TestCase
from unittest.mock import Mock,patch

import ap_profiles as profiles
from omada_api import OmadaApiError,OmadaTransportError
from provisioning import ProvisioningWait
from test_app_safety import module
from test_site_wireless import SiteController,MAC,SITE
from test_wireless_management import Clock


class ProfileController(SiteController):
    def __init__(self):
        super().__init__()
        self.groups=[{'wlanId':'group','name':'Apartment','primary':False},
                     {'wlanId':'public','name':'Public area','primary':True}]
        for base in self.bases.values():base['band']=3
        self.group_bases={'group':deepcopy(self.bases),'public':{k+'-new':deepcopy(v) for k,v in self.bases.items()}}
        for key,row in self.group_bases['public'].items():
            row['ssidId']=key
            if row['security']==3:row['pskSetting']['securityKey']='destination-test-password'
        self.current='group';self.lost=None;self.before_read=None;self.inprogress=False

    def list_ssids(self,site,group):return [{'ssidId':key} for key in self.group_bases[group]]
    def get_ssid_detail(self,site,group,ssid):return deepcopy(self.group_bases[group][ssid])
    def get_ap_detail(self,site,mac):return {'wlanId':self.raws[mac]['wlanId'],'mac':mac}
    def get_ap_wireless_settings(self,site,mac):
        if self.before_read:self.before_read(self)
        return super().get_ap_wireless_settings(site,mac)
    def assign_ap_wlan_group(self,site,mac,target):
        self.writes.append(('group',target))
        if self.lost=='group-not-applied':raise OmadaTransportError('Response lost')
        self.current=target;self.raws[mac]['wlanId']=target
        self.bases=deepcopy(self.group_bases[target]);self.indices={100+i:ssid for i,ssid in enumerate(self.bases)}
        self.raws[mac]['ssidOverrides']=[{'index':i,'enable':False,'vlanEnable':False,'ssidEnable':True,
            'ssid':self.bases[ssid]['name'],'security':self.bases[ssid]['security'],
            'psk':self.bases[ssid].get('pskSetting',{}).get('securityKey','')} for i,ssid in self.indices.items()]
        if self.lost=='group-applied':raise OmadaTransportError('Response lost')
    def patch_ap_wlan_override_config(self,site,mac,payload):
        if self.lost=='overrides-not-applied':
            self.writes.append(('overrides',deepcopy(payload)));raise OmadaTransportError('Response lost')
        super().patch_ap_wlan_override_config(site,mac,payload)
        if self.lost=='overrides-applied':raise OmadaTransportError('Response lost')
    def list_pending_devices(self,site):return deepcopy([d for d in self.devices if d['status']==2])
    def list_unassigned_devices(self):return []
    def start_adopt_device(self,site,mac,**kwargs):
        self.writes.append(('adopt',site,mac,kwargs))
        if self.lost=='adopt-not-applied':raise OmadaTransportError('Response lost')
        self.devices[0].update(status=1,detailStatus=14)
        if self.lost=='adopt-applied':raise OmadaTransportError('Response lost')
    def get_adopt_result(self,*_):return {'adoptErrorCode':0}
    def rename_device(self,site,mac,name,*,kind):
        self.writes.append(('name',name));self.devices[0]['name']=name


class Fixture(TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='ap-profile-tests-')
        self.previous=module.DB_PATH;module.DB_PATH=str(Path(self.temp.name)/'queue.sqlite3')
        module.initialize_db();module.app.config.update(TESTING=True,SECRET_KEY='profile-test-only',CAPABILITY_CHECKER=None)
        self.controller=ProfileController();self.clock=Clock();self.secret=b'test-profile-key'
        self.network=patch('requests.Session.request',side_effect=AssertionError('No live controller access'))
        self.network.start()

    def tearDown(self):
        manager=module._PROVISIONERS.pop(module.DB_PATH,None)
        if manager:manager.pool.shutdown(wait=True)
        module.app.config['CAPABILITY_CHECKER']=None;module.DB_PATH=self.previous
        self.network.stop();self.temp.cleanup()

    def snapshot(self,target='public'):
        return profiles.read_snapshot(self.controller,module,'site',MAC,target)

    def apply(self,*,target='public',keep=(),revision=None):
        return profiles.apply_profile(self.controller,lambda:self.controller,module,'site',MAC,target,
            revision or self.snapshot(target).revision(self.secret),self.secret,keep=keep,sleep=self.clock.sleep,clock=self.clock.now)


class ProfileTests(Fixture):
    def test_catalog_uses_primary_flag_instead_of_assuming_the_name_default(self):
        _,items=profiles.catalog(self.controller,'site')
        self.assertEqual(items[0],{'id':'public','name':'Public area','default':True})
        self.controller.groups.append(dict(self.controller.groups[0]))
        with self.assertRaises(OmadaApiError):profiles.catalog(self.controller,'site')

    def test_multiple_defaults_are_blocked(self):
        self.controller.groups[0]['primary']=True
        with self.assertRaisesRegex(OmadaApiError,'multiple default'):profiles.catalog(self.controller,'site')

    def test_csv_preserves_base_name_and_adds_mac_suffix_with_optional_profile(self):
        rows=profiles.parse_csv('Site,APName,MAC,Profile\n Test , Pool - East ,11:22:33:44:55:66,Public area',module)
        self.assertEqual(rows,[{'site_name':'Test','ap_name':'Pool - East_445566','ap_mac':MAC,'profile':'Public area'}])
        for text in ('Test,Pool,',f'Test,Pool,{MAC}\nTest,Other,{MAC}',f'Test,Pool,{MAC},x,extra',f'Test,Pool,{MAC}\nSite,APName,MAC'):
            with self.subTest(text=text),self.assertRaises(OmadaApiError):profiles.parse_csv(text,module)

    def test_public_name_matches_requested_example_for_colon_and_dash_mac(self):
        for mac in ('AA:BB:CC:DD:EE:FF','aa-bb-cc-dd-ee-ff'):
            self.assertEqual(profiles.parse_csv(f'Test,1st_Floor_HW,{mac}',module)[0]['ap_name'],'1st_Floor_HW_ddeeff')

    def test_same_base_name_can_identify_multiple_aps_with_different_mac_tails(self):
        rows=profiles.parse_csv('Test,Hallway,AA-BB-CC-DD-EE-FF\nTest,Hallway,AA-BB-CC-DD-EE-00',module)
        self.assertEqual([row['ap_name'] for row in rows],['Hallway_ddeeff','Hallway_ddee00'])

    def test_mac_tail_name_collisions_are_rejected(self):
        with self.assertRaisesRegex(OmadaApiError,'duplicate'):
            profiles.parse_csv('Test,Hallway,AA-BB-CC-DD-EE-FF\nTest,Hallway,11-22-33-DD-EE-FF',module)

    def test_public_name_checks_final_controller_length_without_truncation(self):
        self.assertEqual(len(profiles.public_ap_name('A'*121,'AA-BB-CC-DD-EE-FF')),128)
        with self.assertRaises(OmadaApiError):profiles.public_ap_name('A'*122,'AA-BB-CC-DD-EE-FF')

    def test_already_suffixed_public_name_is_not_suffixed_twice(self):
        for name in ('1st_Floor_HW_ddeeff','1st_Floor_HW_DDEEFF'):
            self.assertEqual(profiles.public_ap_name(name,'AA-BB-CC-DD-EE-FF'),'1st_Floor_HW_ddeeff')

    def test_preview_shows_overrides_and_destinations_without_passwords(self):
        public=profiles.public_plan(self.snapshot(),self.secret);text=json.dumps(public)
        for secret in ('base-test-password','custom-guest-password','destination-test-password'):self.assertNotIn(secret,text)
        self.assertTrue(public['rows'][1]['name_key_override']);self.assertTrue(public['rows'][1]['can_keep'])
        self.assertEqual(self.controller.writes,[])

    def test_discard_uses_new_entry_ids_enables_ssids_and_preserves_shared_profiles_and_management(self):
        bases=deepcopy(self.controller.group_bases);raw=deepcopy(self.controller.raws[MAC]);after,message=self.apply()
        self.assertEqual(self.controller.group_bases,bases)
        self.assertEqual(profiles.management(self.controller.raws[MAC]),profiles.management(raw))
        self.assertEqual(self.controller.writes[0],('group','public'))
        self.assertEqual(after['target_name'],'Public area')
        self.assertTrue(all(not r['enable'] and not r['vlanEnable'] and r['ssidEnable'] for r in self.controller.raws[MAC]['ssidOverrides']))

    def test_keep_maps_by_unique_compatible_base_ssid_and_retains_key_vlan_and_disable(self):
        original=deepcopy(self.controller.raws[MAC]['ssidOverrides'][1]);original['ssidEnable']=False
        self.controller.raws[MAC]['ssidOverrides'][1]=original
        self.apply(keep=['ssid-b'])
        row=self.controller.raws[MAC]['ssidOverrides'][1]
        self.assertEqual(row['index'],101);self.assertTrue(row['enable']);self.assertTrue(row['vlanEnable'])
        self.assertEqual(row['psk'],original['psk']);self.assertEqual(row['vlanPoolIds'],original['vlanPoolIds']);self.assertFalse(row['ssidEnable'])
        self.assertEqual(self.controller.writes[-1][2][1]['ssidEntryId'],101)

    def test_incompatible_and_masked_overrides_cannot_be_kept(self):
        for change in ('masked','security','name','duplicate'):
            with self.subTest(change=change):
                self.controller=ProfileController()
                if change=='masked':self.controller.raws[MAC]['ssidOverrides'][1]['psk']='********'
                elif change=='security':self.controller.group_bases['public']['ssid-b-new']['security']=4
                elif change=='name':self.controller.group_bases['public']['ssid-b-new']['name']='Different'
                else:self.controller.group_bases['public']['another']=deepcopy(self.controller.group_bases['public']['ssid-b-new']);self.controller.group_bases['public']['another']['ssidId']='another'
                preview=profiles.public_plan(self.snapshot(),self.secret)
                self.assertFalse(preview['rows'][1]['can_keep'])
                with self.assertRaises(OmadaApiError):self.apply(keep=['ssid-b'])
                self.assertEqual(self.controller.writes,[])

    def test_discard_can_clear_masked_override_without_reading_its_password(self):
        self.controller.raws[MAC]['ssidOverrides'][1]['psk']='********'
        self.apply();self.assertFalse(self.controller.raws[MAC]['ssidOverrides'][1]['enable'])

    def test_empty_target_profile_can_be_assigned_and_verified(self):
        self.controller.group_bases['public']={}
        self.apply();self.assertEqual(self.controller.raws[MAC]['ssidOverrides'],[])
        self.assertEqual(self.controller.writes,[('group','public')])

    def test_stale_configuration_is_rejected_before_writes(self):
        revision=self.snapshot().revision(self.secret)
        self.controller.raws[MAC]['mvlanEnable']=True
        with self.assertRaisesRegex(OmadaApiError,'Compare again'):self.apply(revision=revision)
        self.assertEqual(self.controller.writes,[])

    def test_two_preflight_reads_catch_profile_drift(self):
        revision=self.snapshot().revision(self.secret);calls=[0]
        def mutate(c):
            calls[0]+=1
            if calls[0]==2:c.group_bases['public']['ssid-a-new']['vlanId']=200
        self.controller.before_read=mutate
        with self.assertRaisesRegex(OmadaApiError,'preflight'):self.apply(revision=revision)
        self.assertEqual(self.controller.writes,[])

    def test_lost_assignment_response_reconciles_without_replay(self):
        self.controller.lost='group-applied';self.apply()
        self.assertEqual(sum(w[0]=='group' for w in self.controller.writes),1)

    def test_unconfirmed_assignment_is_durable_and_not_replayed_after_fresh_preview(self):
        self.controller.lost='group-not-applied'
        for _ in range(2):
            with self.assertRaises(OmadaApiError):self.apply()
        self.assertEqual(sum(w[0]=='group' for w in self.controller.writes),1)
        with module.db_connection() as db:self.assertEqual(db.execute('SELECT state FROM ap_action_journal').fetchone()[0],'unconfirmed')

    def test_lost_override_response_reconciles_without_replay(self):
        self.controller.lost='overrides-applied';self.apply(keep=['ssid-b'])
        self.assertEqual(len(self.controller.writes),2)

    def test_verified_changes_can_be_explicitly_repeated_after_changing_back(self):
        self.apply();self.apply(target='group');self.apply()
        self.assertEqual([w for w in self.controller.writes if w[0]=='group'],[('group','public'),('group','group'),('group','public')])

    def test_profile_binding_prevents_resident_rerun_replacement_and_detects_drift(self):
        self.apply()
        job={'site_id':'site','ap_confirmed_mac':MAC}
        self.assertIn('operator-selected',profiles.verify_binding(self.controller,module,job,self.secret))
        self.controller.raws[MAC]['ssidOverrides'][0]['ssidEnable']=False
        with self.assertRaisesRegex(OmadaApiError,'will not replace'):profiles.verify_binding(self.controller,module,job,self.secret)

    def test_noop_profile_application_has_no_controller_writes(self):
        self.apply(target='group',keep=['ssid-a','ssid-b'])
        self.assertEqual(self.controller.writes,[])

    def test_other_ap_state_and_group_settings_are_untouched(self):
        other='11-22-33-44-55-77';self.controller.raws[other]=deepcopy(self.controller.raws[MAC]);before=deepcopy(self.controller.raws[other])
        self.apply();self.assertEqual(self.controller.raws[other],before)

    def test_factory_adoption_sends_no_credentials_and_checks_ready_inventory(self):
        self.controller.devices[0].update(status=2,detailStatus=20)
        message=profiles.adopt_pending(self.controller,lambda:self.controller,module,'site',MAC,self.secret,sleep=self.clock.sleep,clock=self.clock.now)
        self.assertIn('verified',message);self.assertEqual(self.controller.writes,[('adopt','site',MAC,{})])

    def test_lost_adoption_response_reconciles_but_uncertain_pending_is_never_replayed(self):
        self.controller.devices[0].update(status=2,detailStatus=20);self.controller.lost='adopt-not-applied'
        for _ in range(2):
            with self.assertRaises(OmadaApiError):profiles.adopt_pending(self.controller,lambda:self.controller,module,'site',MAC,self.secret,sleep=self.clock.sleep,clock=self.clock.now)
        self.assertEqual(len(self.controller.writes),1)

    def test_connected_ap_does_not_repeat_adoption(self):
        profiles.adopt_pending(self.controller,lambda:self.controller,module,'site',MAC,self.secret)
        self.assertEqual(self.controller.writes,[])

    def test_wrong_type_or_site_and_same_page_duplicate_mac_block_discovery(self):
        for change in ('type','site','duplicate'):
            with self.subTest(change=change):
                self.controller=ProfileController()
                if change=='type':self.controller.devices[0]['type']='switch'
                elif change=='site':self.controller.devices[0]['siteId']='other'
                else:self.controller.devices.append(deepcopy(self.controller.devices[0]))
                with self.assertRaises(OmadaApiError):profiles.find_ap(self.controller,module,'site',MAC,pending=True)
                self.assertEqual(self.controller.writes,[])

    def test_ap_rename_preserves_management_and_is_idempotent(self):
        before=deepcopy(self.controller.raws[MAC])
        profiles.rename_ap(self.controller,lambda:self.controller,module,'site',MAC,'Pool_AP',self.secret,sleep=self.clock.sleep,clock=self.clock.now)
        profiles.rename_ap(self.controller,lambda:self.controller,module,'site',MAC,'Pool_AP',self.secret,sleep=self.clock.sleep,clock=self.clock.now)
        self.assertEqual(self.controller.writes,[('name','Pool_AP')]);self.assertEqual(self.controller.raws[MAC],before)


class ProfileRouteTests(Fixture):
    def setUp(self):
        super().setUp();self.client=module.app.test_client();self.client.get('/public-aps')
        with self.client.session_transaction() as s:self.token=s['csrf_token']
        self.read=patch.object(module,'OmadaClient',return_value=self.controller);self.read.start()
        self.write=patch.object(module,'OmadaWriteClient',return_value=self.controller);self.write.start()
        self.addCleanup(self.read.stop);self.addCleanup(self.write.stop)

    def post(self,url,**fields):return self.client.post(url,data={'csrf_token':self.token,**fields})
    def import_ap(self):
        response=self.post('/public-aps/import',csv_text=f'Site,APName,MAC\nTest,Pool_AP,{MAC}')
        self.assertEqual(response.status_code,200)
        with module.db_connection() as db:return db.execute('SELECT id FROM public_ap_jobs').fetchone()[0]

    def test_csv_import_is_local_and_defaults_to_real_default_profile(self):
        row=self.import_ap()
        with module.db_connection() as db:
            saved=dict(db.execute('SELECT * FROM public_ap_jobs WHERE id=?',(row,)).fetchone())
            self.assertEqual(saved['target_id'],'public');self.assertEqual(saved['ap_name'],'Pool_AP_445566')
            self.assertEqual(db.execute('SELECT COUNT(*) FROM provision_runs').fetchone()[0],0)
        self.assertEqual(self.controller.writes,[])

    def test_public_review_then_apply_consumes_single_use_comparison_and_renames(self):
        row=self.import_ap();response=self.post(f'/public-aps/{row}/review')
        self.assertIn(b'Guest custom',response.data);self.assertNotIn(b'custom-guest-password',response.data)
        with module.db_connection() as db:token=db.execute('SELECT preview_token FROM public_ap_jobs WHERE id=?',(row,)).fetchone()[0]
        with patch.object(profiles,'_write',wraps=profiles._write):
            # Real fake writes settle immediately; patch sleeps, leaving verification intact.
            with patch.object(profiles.time,'sleep'):
                response=self.post(f'/public-aps/{row}/apply',preview_token=token,keep_ssid=['ssid-b'])
        self.assertIn(b'data-state="verified"',response.data)
        self.assertNotIn(b'class="public-ap-row"',response.data)
        self.assertEqual(self.controller.devices[0]['name'],'Pool_AP_445566')
        count=len(self.controller.writes);self.post(f'/public-aps/{row}/apply',preview_token=token)
        self.assertEqual(len(self.controller.writes),count)

    def test_csrf_and_capabilities_deny_writes_before_controller_access(self):
        self.assertEqual(self.client.post('/public-aps/import').status_code,400)
        module.app.config['CAPABILITY_CHECKER']=lambda c:c in ('public_aps.view','wireless.view')
        for path in ('/public-aps/import','/public-aps/1/adopt','/public-aps/1/apply','/wireless/profile/apply'):
            self.assertEqual(self.post(path).status_code,403)
        self.assertEqual(self.controller.writes,[])

    def test_pending_public_ap_is_adopted_before_profile_comparison(self):
        row=self.import_ap();self.controller.devices[0].update(status=2,detailStatus=20)
        response=self.post(f'/public-aps/{row}/review');self.assertIn(b'Adopt it first',response.data)
        with patch.object(profiles.time,'sleep'):
            # Functions capture time.sleep as default; connected fake only sleeps once.
            response=self.post(f'/public-aps/{row}/adopt')
        self.assertIn(b'Adopted',response.data)
        self.assertEqual(self.controller.writes,[('adopt','site',MAC,{})])
        response=self.post(f'/public-aps/{row}/review');self.assertIn(b'Profile comparison',response.data)

    def test_paused_queue_and_active_resident_work_block_public_configuration(self):
        row=self.import_ap();self.post(f'/public-aps/{row}/review')
        with module.db_connection() as db:
            token=db.execute('SELECT preview_token FROM public_ap_jobs').fetchone()[0]
            db.execute('UPDATE provision_queue_control SET paused=1 WHERE id=1')
        response=self.post(f'/public-aps/{row}/apply',preview_token=token)
        self.assertIn(b'Resume the provisioning queue',response.data);self.assertEqual(self.controller.writes,[])

    def test_wireless_profile_compare_and_apply_updates_customization_guard(self):
        response=self.client.get('/wireless/profile?site_id=site&ap_mac='+MAC)
        self.assertIn(b'Apartment',response.data)
        response=self.post('/wireless/profile/compare',site_id='site',ap_mac=MAC,profile_id='public')
        token=re.search(rb'name="preview_token" value="([^"]+)"',response.data).group(1).decode()
        response=self.post('/wireless/profile/apply',preview_token=token,keep_ssid=['ssid-b'])
        self.assertIn(b'verified',response.data)
        with module.db_connection() as db:self.assertEqual(db.execute('SELECT state FROM ap_profile_bindings').fetchone()[0],'verified')

    def test_import_is_atomic_and_rejects_resident_claims_and_duplicate_existing_rows(self):
        row=self.import_ap()
        self.post('/public-aps/import',csv_text=f'Test,Other,11-22-33-44-55-77\nTest,Pool_AP,{MAC}')
        with module.db_connection() as db:self.assertEqual(db.execute('SELECT COUNT(*) FROM public_ap_jobs').fetchone()[0],1)

    def test_public_assignment_blocks_resident_ap_selection(self):
        self.import_ap()
        from test_app_safety import job
        values=job()
        with module.db_connection() as db:
            values['ap_check_state']='ap_candidate_connected'
            row=db.execute(f"INSERT INTO unit_jobs({','.join(values)}) VALUES ({','.join('?' for _ in values)})",tuple(values.values())).lastrowid
        with self.assertRaisesRegex(OmadaApiError,'Public APs'):module.select_ap_match(row,MAC,site_id='site',switch_mac=values['switch_mac'])

    def test_actual_active_site_work_blocks_public_apply_before_writes(self):
        row=self.import_ap();self.post(f'/public-aps/{row}/review')
        from test_app_safety import job
        values=job();values['ap_confirmed_mac']='11-22-33-44-55-88';values['ap_candidate_mac']='11-22-33-44-55-88'
        with module.db_connection() as db:
            other=db.execute(f"INSERT INTO unit_jobs({','.join(values)}) VALUES ({','.join('?' for _ in values)})",tuple(values.values())).lastrowid
            db.execute("INSERT INTO provision_runs(job_id,status,stage,created_at) VALUES (?,'running','ports','test')",(other,))
            token=db.execute('SELECT preview_token FROM public_ap_jobs').fetchone()[0]
        response=self.post(f'/public-aps/{row}/apply',preview_token=token)
        self.assertIn(b'Wait until this site is idle',response.data);self.assertEqual(self.controller.writes,[])

    def test_custom_resident_profile_is_preserved_by_later_provisioning(self):
        from test_app_safety import job
        values=job()
        with module.db_connection() as db:
            identity=db.execute(f"INSERT INTO unit_jobs({','.join(values)}) VALUES ({','.join('?' for _ in values)})",tuple(values.values())).lastrowid
        response=self.post('/wireless/profile/compare',site_id='site',ap_mac=MAC,profile_id='public')
        token=re.search(rb'name="preview_token" value="([^"]+)"',response.data).group(1).decode()
        self.post('/wireless/profile/apply',preview_token=token,keep_ssid=['ssid-b'])
        writes=deepcopy(self.controller.writes)
        with module.db_connection() as db:
            saved=dict(db.execute('SELECT * FROM unit_jobs WHERE id=?',(identity,)).fetchone())
            self.assertEqual(db.execute('SELECT managed FROM unit_wireless WHERE job_id=?',(identity,)).fetchone()[0],1)
        with patch.object(module,'_apply_unit_wireless',side_effect=AssertionError('Must not reset custom profile')):
            self.assertIn('operator-selected',module.apply_unit_wireless(saved))
        self.assertEqual(self.controller.writes,writes)
