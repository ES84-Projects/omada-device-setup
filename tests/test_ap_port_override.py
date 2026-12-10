"""AP override regressions use fake controllers and the isolated app test DB."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock, patch

from ap_discovery import ApLink, select_ap_evidence
from omada_api import OmadaApiError
from omada_provisioner import OmadaProvisioningServices
from switch_vlans import plan_switch_vlans, execute_switch_plan
from test_switch_vlans import Controller, ports
import test_app_safety as safety

module=safety.module
job=safety.job
reader=safety.reader


def override_plan(rows, **kwargs):
    return plan_switch_vlans(rows, resident_id='resident',
        management_ids={102:'mgmt102',112:'mgmt112'}, uplink=1,
        ap_port=6, default_network_id='default', **kwargs)


class OverridePlannerTests(TestCase):
    def test_factory_override_and_port8_both_ready_idempotently(self):
        controller = Controller()
        original = deepcopy(controller.rows[0])
        execute_switch_plan(controller, controller, 'site', 'mac', override_plan(controller.rows), sleep=lambda _:None)
        for number in (6,8):
            self.assertEqual(controller.rows[number-1]['nativeNetworkId'],'mgmt112')
            self.assertIn('resident',controller.rows[number-1]['tagNetworkIds'])
        self.assertEqual(controller.rows[0]['nativeNetworkId'],original['nativeNetworkId'])
        self.assertEqual(controller.rows[0]['untagNetworkIds'],original['untagNetworkIds'])
        self.assertTrue(set(original['tagNetworkIds']) <= set(controller.rows[0]['tagNetworkIds']))
        self.assertEqual(override_plan(controller.rows).changes,[])

    def test_previously_configured_resident_port_becomes_ap_trunk(self):
        rows=ports(); rows[5].update(nativeNetworkId='resident',untagNetworkIds=['resident'],tagNetworkIds=['extra'])
        change=next(c for c in override_plan(rows).changes if c.number==6)
        self.assertEqual(change.payload['nativeNetworkId'],'mgmt112')
        self.assertEqual(change.payload['untagNetworkIds'],['mgmt112'])
        self.assertEqual(change.payload['tagNetworkIds'],['extra','resident'])

    def test_override_cannot_touch_any_vlan102_membership(self):
        for field,value in (('nativeNetworkId','mgmt102'),('tagNetworkIds',['mgmt102']),('untagNetworkIds',['mgmt102'])):
            rows=ports(); rows[5][field]=value
            with self.subTest(field=field), self.assertRaisesRegex(OmadaApiError,'VLAN 102'):
                override_plan(rows)

    def test_conflicting_override_memberships_block_entire_plan(self):
        for values in ({'nativeNetworkId':'unknown'},{'untagNetworkIds':['extra']},{'tagNetworkIds':['mgmt112']}):
            rows=ports(); rows[5].update(values)
            with self.subTest(values=values), self.assertRaises(OmadaApiError):override_plan(rows)

    def test_factory_allow_all_override_prepared_before_uplink(self):
        rows=ports();rows[5]['networkTagsSetting']=0
        controller=Controller(rows)
        plan=override_plan(rows,prepare_allow_all=True)
        self.assertEqual((plan.changes[0].number,plan.changes[0].phase),(6,'restrict_allow_all'))
        execute_switch_plan(controller,controller,'site','mac',plan,sleep=lambda _:None)
        self.assertEqual(controller.rows[5]['nativeNetworkId'],'mgmt112')

    def test_topology_uses_override_and_retains_conflict_guards(self):
        sw='AA-BB-CC-DD-EE-FF'; ap='11-22-33-44-55-66'
        records,proven,error=select_ap_evidence(sw,{}, {ApLink(sw,ap,6)},ap_port=6)
        self.assertEqual(set(records),{ap});self.assertTrue(proven);self.assertFalse(error)
        self.assertEqual(select_ap_evidence(sw,{}, {ApLink(sw,ap,8)},ap_port=6),({},False,''))
        self.assertTrue(select_ap_evidence(sw,{ap:{}},{ApLink(sw,ap,8)},ap_port=6)[2])

    def test_port1_override_with_alternate_uplink_preserves_management(self):
        rows=ports()
        rows[0].update(nativeNetworkId='default',tagNetworkIds=[])
        rows[2].update(nativeNetworkId='mgmt102',untagNetworkIds=['mgmt102'],tagNetworkIds=['extra'])
        controller=Controller(rows)
        plan=plan_switch_vlans(rows,resident_id='resident',management_ids={102:'mgmt102',112:'mgmt112'},uplink=3,ap_port=1,default_network_id='default')
        execute_switch_plan(controller,controller,'site','mac',plan,sleep=lambda _:None)
        self.assertEqual(controller.rows[0]['nativeNetworkId'],'mgmt112')
        self.assertEqual(controller.rows[2]['nativeNetworkId'],'mgmt102')
        self.assertEqual(controller.rows[2]['untagNetworkIds'],['mgmt102'])
        self.assertIn('extra',controller.rows[2]['tagNetworkIds'])


class OverrideAppTests(TestCase):
    setUp=safety.AppSafetyTests.setUp
    saved_job=safety.AppSafetyTests.saved_job
    ap_scan_reader=safety.AppSafetyTests.ap_scan_reader

    def test_intake_optional_eighth_column_and_backwards_compatibility(self):
        for suffix,port in (('',8),(',',8),(',,',8),(',,,',8),(',,,6',6),(',,AP name,6',6)):
            jobs,errors=module.parse_batch('Test,Floor,Suite,1402,1'+suffix)
            self.assertEqual(errors,[]);self.assertEqual(jobs[0]['ap_port'],port)
        jobs,errors=module.parse_batch('Site,Location,Apartment,ResidentVLAN,UplinkPort,OptionalMAC,OptionalAPName,OptionalAPPort\nTest,F,101,1402,1,,,6')
        self.assertEqual(errors,[]);self.assertEqual(jobs[0]['ap_port'],6)

    def test_invalid_and_uplink_override_rejected_before_intake(self):
        for port in ('0','9','1','bad','6.5'):
            jobs,errors=module.parse_batch(f'Test,F,101,1402,1,,,{port}')
            self.assertEqual(jobs,[]);self.assertTrue(errors)

    def test_invalid_saved_override_stops_before_controller_access(self):
        fake=Mock();writer=Mock()
        service=OmadaProvisioningServices(module,Mock(),reader=fake,writer=writer)
        with self.assertRaises(OmadaApiError):service.resolve_site({**self.saved_job(),'ap_port':1})
        self.assertEqual(fake.mock_calls,[]);self.assertEqual(writer.mock_calls,[])

    def test_legacy_schema_defaults_to_port8_without_changing_queue_or_history(self):
        with module.db_connection() as db:
            db.execute('ALTER TABLE unit_jobs DROP COLUMN ap_port')
            legacy_columns=[row['name'] for row in db.execute('PRAGMA table_info(unit_jobs)')]
            before=[tuple(row) for row in db.execute('SELECT * FROM unit_jobs')]
            control=[tuple(row) for row in db.execute('SELECT * FROM provision_queue_control')]
        module.initialize_db();module.initialize_db()
        with module.db_connection() as db:
            self.assertEqual([tuple(row) for row in db.execute('SELECT '+','.join(legacy_columns)+' FROM unit_jobs')],before)
            self.assertEqual([tuple(row) for row in db.execute('SELECT * FROM provision_queue_control')],control)
        self.assertEqual(self.saved_job()['ap_port'],8)

    def test_override_is_persisted_and_visible(self):
        response=self.client.post('/provisioning/queue',data={'batch':'Test,F,101,1402,1,,,6'})
        self.assertEqual(response.status_code,302)
        selected=next(j for j in module.list_jobs() if j['unit']=='F_101')
        self.assertEqual(selected['ap_port'],6)
        self.assertIn(b'AP port 6',self.client.get('/provisioning/').data)

    def test_scan_accepts_only_selected_port_and_reports_it(self):
        with module.db_connection() as db:db.execute('UPDATE unit_jobs SET ap_port=6 WHERE id=?',(self.job_id,))
        fake=self.ap_scan_reader(switch_port='6')
        module.scan_ap_site(fake,'site',[self.saved_job()])
        self.assertEqual(self.saved_job()['ap_check_state'],'ap_candidate_connected')
        self.assertIn('Port 6 MAC',self.saved_job()['ap_check_message'])
        fake=self.ap_scan_reader(switch_port='8')
        module.scan_ap_site(fake,'site',[self.saved_job()])
        self.assertEqual(self.saved_job()['ap_check_state'],'port8_empty')
        self.assertEqual(self.saved_job()['ap_confirmed_mac'],'')

    def test_switch_port_table_and_pending_ap_follow_override(self):
        with module.db_connection() as db:db.execute('UPDATE unit_jobs SET ap_port=6 WHERE id=?',(self.job_id,))
        fake=self.ap_scan_reader();fake.get_site_topology.return_value={'topologyArray':[]}
        fake.list_site_devices.return_value=[fake.list_site_devices.return_value[0]]
        fake.list_pending_devices.return_value=[{'mac':job()['ap_candidate_mac'],'type':'ap','status':2}]
        fake.list_switch_port_details.return_value=[{'mac':job()['switch_mac'],'type':'switch','downlinkList':[{'mac':job()['ap_candidate_mac'],'port':6}]}]
        module.scan_ap_site(fake,'site',[self.saved_job()])
        self.assertEqual(self.saved_job()['ap_check_state'],'ap_candidate_pending')
        self.assertEqual(self.saved_job()['ap_confirmed_mac'],job()['ap_candidate_mac'])

    def test_shared_plan_uses_override_in_preview_apply_and_verification(self):
        selected={**self.saved_job(),'ap_port':6};controller=Controller();fake=reader(controller)
        fake.list_lan_networks.return_value.append({'id':'default','vlan':1,'vlanType':0,'purpose':1})
        plan=module.build_unit_switch_plan(fake,'site',job()['switch_mac'],selected)
        self.assertEqual(next(c for c in plan.changes if c.number==6).payload['nativeNetworkId'],'mgmt112')
        execute_switch_plan(controller,controller,'site','mac',plan,sleep=lambda _:None)
        self.assertEqual(module.build_unit_switch_plan(fake,'site',job()['switch_mac'],selected).changes,[])

    def test_progress_grouping_retains_events_and_terminal_states(self):
        events=[{'id':i,'stage':'ap_match','state':state,'message':str(i)} for i,state in enumerate(('running','polling','polling','verified'),1)]
        original=deepcopy(events);display=module.condense_progress_events(events)
        self.assertEqual(events,original);self.assertEqual(len(display),3)
        self.assertEqual(len(display[1]['polls']),2);self.assertEqual(display[1]['message'],'3')
        self.assertEqual(display[-1]['state'],'verified')

    def test_progress_markup_has_single_poll_row_and_expandable_history(self):
        with module.db_connection() as db:
            run=db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (?,'waiting','ap_match','Waiting','test')",(self.job_id,)).lastrowid
            for i in range(6):
                db.execute("INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,'ap_match','polling',?,'test')",(run,f'Attempt update {i}'))
            db.execute("INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,'ap_match','waiting','Timed out','test')",(run,))
        selected=module.list_jobs()[0]
        self.assertEqual(len(selected['run_events']),7);self.assertEqual(len(selected['progress_events']),2)
        page=self.client.get('/provisioning/').data
        self.assertIn(b'6 discovery updates',page);self.assertIn(b'show attempts',page)
        self.assertIn(b'Timed out',page)
        self.assertEqual(page.count(('<td>'+module.EVENT_STATES['polling']+'</td>').encode()),1)
