"""Startup PoE recovery tests: isolated SQLite, fake controllers, no networking."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import Mock

import test_app_safety as safety
from ap_poe import cycle_ap_power, receipt_confirmed
from omada_api import OmadaApiError, OmadaTransportError, OmadaClient, OmadaWriteClient
from provisioning import ProvisioningSkip, ProvisioningWait, provision_unit
from switch_vlans import execute_switch_plan, plan_switch_vlans
from test_switch_vlans import Controller

module=safety.module


def receipt(port=8):
    return {'result':{'process':100,'deviceResult':{'mac':safety.job()['switch_mac'],
        'status':0,'selectPorts':[str(port)],'successPorts':[str(port)],'failPorts':{}}}}


def poe_row(port=8):
    return {'switchMac':safety.job()['switch_mac'],'port':port,'switchStatusCategory':1,
        'supportPoe':True,'disable':False,'poe':1,'operation':'switching',
        'configStack':False,'configMlagPeerLink':False,'configMlagDad':False,
        'portStatus':{'poe':True,'linkStatus':1}}


class PoeWorkflowTests(TestCase):
    saved_job=safety.AppSafetyTests.saved_job

    def setUp(self):
        safety.AppSafetyTests.setUp(self)
        with module.db_connection() as db:db.execute('DELETE FROM ap_poe_cycles')
        self.controller=Controller()
        execute_switch_plan(self.controller,self.controller,'site','mac',plan_switch_vlans(
            self.controller.rows,resident_id='resident',management_ids={102:'mgmt102',112:'mgmt112'},uplink=1),sleep=lambda _:None)
        for row in self.controller.rows:
            row.update(disable=False,portStatus={'linkStatus':1})
        self.reader=safety.reader(self.controller)
        self.port=poe_row()
        self.reader.get_switch_poe_port.side_effect=lambda *args:deepcopy(self.port)
        self.writer=Mock();self.writer.cycle_switch_port_poe.return_value=receipt()
        self.elapsed=0;self.events=[]

    def sleep(self,seconds):self.elapsed+=seconds

    def cycle(self):
        return cycle_ap_power(module,self.reader,lambda:self.writer,self.saved_job(),
            lambda *e:self.events.append(e),sleep=self.sleep,clock=lambda:self.elapsed)

    def state(self):
        with module.db_connection() as db:
            row=db.execute('SELECT * FROM ap_poe_cycles').fetchone()
            return dict(row) if row else None

    def test_one_native_cycle_after_verified_ports_with_durable_intent_and_preservation(self):
        original=deepcopy(self.controller.rows)
        def write(*args):
            self.assertEqual(self.state()['state'],'submitted')
            self.assertEqual(args,('site',safety.job()['switch_mac'],8))
            return receipt()
        self.writer.cycle_switch_port_poe.side_effect=write
        self.assertIn('confirmed by the controller',self.cycle())
        self.assertEqual(self.state()['state'],'verified')
        self.assertEqual(self.controller.rows,original)
        self.assertGreaterEqual(self.elapsed,15)
        self.assertIn('not repeated',self.cycle())
        self.writer.cycle_switch_port_poe.assert_called_once()

    def test_override_cycles_only_its_selected_port(self):
        with module.db_connection() as db:db.execute('UPDATE unit_jobs SET ap_port=6 WHERE id=?',(self.job_id,))
        self.controller.rows[5].update(nativeNetworkId='mgmt112',tagNetworkIds=['resident'],untagNetworkIds=['mgmt112'])
        self.port=poe_row(6);self.writer.cycle_switch_port_poe.return_value=receipt(6)
        self.cycle()
        self.writer.cycle_switch_port_poe.assert_called_once_with('site',safety.job()['switch_mac'],6)

    def test_uplink_collision_and_vlan_drift_block_before_any_intent(self):
        with module.db_connection() as db:db.execute('UPDATE unit_jobs SET ap_port=1 WHERE id=?',(self.job_id,))
        with self.assertRaises(OmadaApiError):self.cycle()
        self.assertIsNone(self.state());self.writer.cycle_switch_port_poe.assert_not_called()

    def test_changed_target_plan_blocks_before_native_post(self):
        self.controller.rows[7]['tagNetworkIds'].remove('resident')
        with self.assertRaisesRegex(OmadaApiError,'no longer match'):self.cycle()
        self.assertIsNone(self.state());self.writer.cycle_switch_port_poe.assert_not_called()

    def test_second_preflight_drift_blocks_entire_cycle(self):
        count=0
        def rows(*args):
            nonlocal count
            count+=1
            if count==3:self.controller.rows[0]['nativeNetworkId']='changed'
            return deepcopy(self.controller.rows)
        self.reader.get_switch_port_configuration.side_effect=rows
        with self.assertRaisesRegex(OmadaApiError,'drifted'):self.cycle()
        self.assertIsNone(self.state());self.writer.cycle_switch_port_poe.assert_not_called()

    def test_missing_powered_device_skips_without_intent_or_write(self):
        self.port['portStatus']['poe']=False
        with self.assertRaisesRegex(ProvisioningSkip,'no powered device'):self.cycle()
        self.assertIsNone(self.state());self.writer.cycle_switch_port_poe.assert_not_called()

    def test_disabled_poe_stack_or_unreadable_status_never_enables_or_cycles(self):
        for changes in ({'poe':0},{'disable':True},{'configStack':True},{'configMlagPeerLink':True},
                {'configMlagDad':True},{'supportPoe':False},{'portStatus':{}},{'operation':'aggregating'},
                {'switchMac':'AA-BB-CC-DD-EE-00'},{'port':7}):
            self.port={**poe_row(),**changes}
            with self.subTest(changes=changes),self.assertRaises(OmadaApiError):self.cycle()
            self.assertIsNone(self.state())
        self.writer.cycle_switch_port_poe.assert_not_called()

    def test_completed_or_customized_units_are_not_power_cycled(self):
        safety.AppSafetyTests.saved_run(self,self.job_id,'complete')
        with self.assertRaisesRegex(ProvisioningSkip,'completed or customized'):self.cycle()
        self.reader.list_site_devices.assert_not_called();self.writer.cycle_switch_port_poe.assert_not_called()

    def test_customized_wireless_is_not_power_cycled(self):
        with module.db_connection() as db:
            db.execute('INSERT INTO unit_wireless(job_id,managed) VALUES (?,1)',(self.job_id,))
        with self.assertRaisesRegex(ProvisioningSkip,'customized'):self.cycle()
        self.writer.cycle_switch_port_poe.assert_not_called()

    def test_uplink_down_or_vlan102_on_ap_port_blocks_before_cycle(self):
        self.controller.rows[0]['portStatus']['linkStatus']=0
        with self.assertRaisesRegex(ProvisioningWait,'physical uplink'):self.cycle()
        self.controller.rows[0]['portStatus']['linkStatus']=1
        self.controller.rows[7]['tagNetworkIds'].append('mgmt102')
        with self.assertRaisesRegex(OmadaApiError,'VLAN 102'):self.cycle()
        self.assertIsNone(self.state());self.writer.cycle_switch_port_poe.assert_not_called()

    def test_progress_view_and_confirmations_explain_startup_cycle(self):
        safety.AppSafetyTests.saved_run(self,self.job_id,'waiting',verified=False)
        with module.db_connection() as db:
            run=db.execute('SELECT id FROM provision_runs WHERE job_id=?',(self.job_id,)).fetchone()[0]
            db.execute("UPDATE provision_runs SET stage='ap_poe' WHERE id=?",(run,))
            db.execute("INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,'ap_poe','waiting_device','Waiting for restored AP power','test')",(run,))
        page=self.client.get('/provisioning/').data
        self.assertIn(b'AP port startup PoE cycle',page)
        self.assertIn(b'Waiting for restored AP power',page)
        self.assertIn(b'one startup PoE cycle',page)

    def test_known_neighbor_owned_by_other_unit_is_blocked(self):
        with module.db_connection() as db:
            values={**safety.job(),'unit':'Other','apartment':'Other','switch_mac':'AA-BB-CC-DD-EE-00'}
            db.execute(f"INSERT INTO unit_jobs ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",tuple(values.values()))
        self.port['portStatus'].update(chassisIdSubtype='MAC address',chassisId=safety.job()['ap_confirmed_mac'])
        with self.assertRaisesRegex(OmadaApiError,'another saved unit'):self.cycle()
        self.writer.cycle_switch_port_poe.assert_not_called()

    def test_uncertain_post_is_not_replayed_on_same_or_reconstructed_service(self):
        self.writer.cycle_switch_port_poe.side_effect=OmadaTransportError('Response lost')
        with self.assertRaisesRegex(ProvisioningWait,'uncertain'):self.cycle()
        self.assertEqual(self.state()['state'],'unverified')
        with self.assertRaises(ProvisioningSkip):self.cycle()
        self.writer.cycle_switch_port_poe.assert_called_once()

    def test_incomplete_receipt_is_unverified_not_claimed_success(self):
        self.writer.cycle_switch_port_poe.return_value={'result':{'process':0}}
        with self.assertRaisesRegex(ProvisioningWait,'uncertain'):self.cycle()
        with self.assertRaises(ProvisioningSkip):self.cycle()
        self.writer.cycle_switch_port_poe.assert_called_once()

    def test_rejected_native_action_has_no_off_on_fallback_or_repeat(self):
        self.writer.cycle_switch_port_poe.side_effect=OmadaApiError('Rejected')
        with self.assertRaisesRegex(ProvisioningWait,'rejected'):self.cycle()
        self.assertEqual(self.state()['state'],'rejected')
        with self.assertRaises(ProvisioningSkip):self.cycle()
        self.writer.cycle_switch_port_poe.assert_called_once()
        self.writer.patch_switch_port.assert_not_called()

    def test_power_not_restored_stops_and_fresh_retry_does_not_cycle_again(self):
        def write(*args):
            self.port['portStatus']['poe']=False
            return receipt()
        self.writer.cycle_switch_port_poe.side_effect=write
        with self.assertRaisesRegex(ProvisioningWait,'restored power'):self.cycle()
        self.assertEqual(self.state()['state'],'acknowledged')
        self.port['portStatus']['poe']=True
        self.assertIn('confirmed by the controller',self.cycle())
        self.writer.cycle_switch_port_poe.assert_called_once()

    def test_post_cycle_vlan_drift_stops_without_more_mutations(self):
        def write(*args):
            self.controller.rows[0]['nativeNetworkId']='changed'
            return receipt()
        self.writer.cycle_switch_port_poe.side_effect=write
        with self.assertRaisesRegex(OmadaApiError,'drifted'):self.cycle()
        self.writer.cycle_switch_port_poe.assert_called_once()

    def test_intent_survives_crash_before_write_and_never_replays(self):
        self.writer.cycle_switch_port_poe.side_effect=RuntimeError('Process interrupted')
        with self.assertRaises(RuntimeError):self.cycle()
        self.assertEqual(self.state()['state'],'submitted')
        self.writer.reset_mock()
        with self.assertRaisesRegex(ProvisioningSkip,'unconfirmed'):self.cycle()
        self.writer.cycle_switch_port_poe.assert_not_called()


class PoeContractTests(TestCase):
    def client(self,pages):
        client=object.__new__(OmadaClient);client.base_url='https://fixture';client.omadac_id='controller'
        client._access_token=Mock(return_value='test-token');client._request=Mock(side_effect=pages)
        return client

    def test_native_write_is_exactly_one_port_and_one_post(self):
        writer=object.__new__(OmadaWriteClient);writer.omadac_id='controller';writer._write=Mock()
        writer.cycle_switch_port_poe('site','mac',6)
        writer._write.assert_called_once_with('POST','/openapi/v1/controller/sites/site/switches/mac/multi-ports/poe-recovery',{'ports':[6]})
        for value in (0,9,'8',True):
            with self.assertRaises(OmadaApiError):writer.cycle_switch_port_poe('site','mac',value)

    def test_complete_poe_pagination_and_exact_match(self):
        client=self.client([{'result':{'totalRows':2,'data':[poe_row(1)]}}, {'result':{'totalRows':2,'data':[poe_row(8)]}}])
        self.assertEqual(client.get_switch_poe_port('site',safety.job()['switch_mac'],8),poe_row())
        self.assertEqual(client._request.call_args.kwargs['params'],{'page':2,'pageSize':1000})

    def test_ambiguous_changed_or_truncated_poe_inventory_blocks(self):
        for pages in (
            [{'result':{'totalRows':2,'data':[poe_row(),poe_row()]}}],
            [{'result':{'totalRows':2,'data':[poe_row(1)]}},{'result':{'totalRows':1,'data':[poe_row()]}}],
            [{'result':{'totalRows':2,'data':[poe_row(1)]}},{'result':{'totalRows':2,'data':[]}}],
            [{'result':{'totalRows':1,'data':[{**poe_row(),'switchMac':'invalid'}]}}],
            [{'result':{'totalRows':1,'data':[poe_row(1)]}}]):
            with self.subTest(pages=pages),self.assertRaises(OmadaApiError):
                self.client(pages).get_switch_poe_port('site',safety.job()['switch_mac'],8)

    def test_receipt_must_confirm_exact_device_port_and_completion(self):
        self.assertTrue(receipt_confirmed(receipt(),safety.job()['switch_mac'],8))
        for change in ({'mac':'wrong'},{'successPorts':['1']},{'selectPorts':['1','8']},{'failPorts':{'8':'failed'}},{'status':1}):
            value=receipt();value['result']['deviceResult'].update(change)
            self.assertFalse(receipt_confirmed(value,safety.job()['switch_mac'],8))

    def test_provisioning_never_calls_retired_startup_cycle(self):
        service=Mock();events=[]
        provision_unit({'site_id':'site'},service,lambda *e:events.append(e))
        calls=[call[0] for call in service.mock_calls]
        self.assertLess(calls.index('configure_ports'),calls.index('match_ap'))
        service.cycle_ap_power.assert_not_called()
        service.cycle_ap_power.side_effect=ProvisioningSkip('Earlier cycle unconfirmed; no replay')
        events.clear();provision_unit({'site_id':'site'},service,lambda *e:events.append(e))
        service.cycle_ap_power.assert_not_called()
        self.assertFalse(any(e[0]=='ap_poe' for e in events))
