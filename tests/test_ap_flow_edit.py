"""Successful PoE acceptance and timeout-gated AP-port editing, entirely offline."""
from copy import deepcopy
from pathlib import Path
import re
import tempfile
from unittest import TestCase
from unittest.mock import Mock, patch

import test_app_safety as safety
import test_ap_poe as poe_tests
from ap_poe import receipt_accepted
from omada_api import OmadaApiError
from provisioning import ProvisioningSkip, ProvisioningWait, provision_unit
from switch_vlans import plan_switch_vlans, execute_switch_plan
from test_switch_vlans import Controller

module=safety.module


class AcceptedPoeFlowTests(TestCase):
    setUp=poe_tests.PoeWorkflowTests.setUp
    saved_job=poe_tests.PoeWorkflowTests.saved_job
    state=poe_tests.PoeWorkflowTests.state
    cycle=poe_tests.PoeWorkflowTests.cycle
    sleep=poe_tests.PoeWorkflowTests.sleep

    def test_full_workflow_ignores_cycle_acceptance_and_journal(self):
        self.writer.cycle_switch_port_poe.return_value={'errorCode':0,'result':{'process':0}}
        services=Mock();services.cycle_ap_power.side_effect=lambda job:self.cycle()
        events=[]
        provision_unit(self.saved_job(),services,lambda *e:events.append(e))
        services.match_ap.assert_called_once();services.ensure_ap.assert_called_once();services.verify_unit.assert_called_once()
        services.cycle_ap_power.assert_not_called()
        self.assertIsNone(self.state())
        self.assertFalse(any(e[0]=='ap_poe' for e in events))
        self.assertEqual(self.elapsed,0)
        self.writer.cycle_switch_port_poe.assert_not_called()

    def test_accepted_without_completion_body_still_checks_power_and_never_replays(self):
        self.writer.cycle_switch_port_poe.return_value={'errorCode':0,'result':None}
        with self.assertRaisesRegex(ProvisioningSkip,'Continuing AP discovery automatically'):self.cycle()
        with self.assertRaises(ProvisioningSkip):self.cycle()
        self.writer.cycle_switch_port_poe.assert_called_once()

    def test_retired_cycle_cannot_stop_provisioning_for_missing_power(self):
        def write(*args):
            self.port['portStatus']['poe']=False
            return {'errorCode':0,'result':{'process':0}}
        self.writer.cycle_switch_port_poe.side_effect=write
        services=Mock();services.cycle_ap_power.side_effect=lambda job:self.cycle()
        provision_unit(self.saved_job(),services,Mock())
        services.match_ap.assert_called_once()
        services.cycle_ap_power.assert_not_called()
        self.writer.cycle_switch_port_poe.assert_not_called()

    def test_explicit_failures_and_wrong_port_are_not_async_acceptance(self):
        good={'errorCode':0,'result':{'process':20}}
        self.assertTrue(receipt_accepted(good,safety.job()['switch_mac'],8))
        for body in ({'errorCode':1},{'result':{'process':0}}, {'errorCode':False},
                {'errorCode':0,'result':{'process':-1}},
                {'errorCode':0,'result':{'deviceResult':{'status':1}}},
                {'errorCode':0,'result':{'deviceResult':{'selectPorts':['1']}}},
                {'errorCode':0,'result':{'deviceResult':{'mac':'wrong'}}},
                {'errorCode':0,'result':{'deviceResult':{'failPorts':{'8':'failed'}}}}):
            with self.subTest(body=body):self.assertFalse(receipt_accepted(body,safety.job()['switch_mac'],8))


class ApPortEditorTests(TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='ap-port-editor-')
        self.previous=module.DB_PATH;module.DB_PATH=str(Path(self.temp.name)/'queue.sqlite3')
        module.initialize_db();module.app.config.update(TESTING=True,SECRET_KEY='editor-test',CAPABILITY_CHECKER=None)
        self.block=patch('requests.Session.request',side_effect=AssertionError('No live controller access'))
        self.block.start();self.client=module.app.test_client()
        with module.db_connection() as db:
            values=safety.job()
            self.job_id=db.execute(f"INSERT INTO unit_jobs ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",tuple(values.values())).lastrowid
        self.client.get('/provisioning/')  # Initialize recovery before fake active runs.
        with self.client.session_transaction() as session:self.token=session['csrf_token']
        self.controller=Controller()
        execute_switch_plan(self.controller,self.controller,'site','mac',plan_switch_vlans(
            self.controller.rows,resident_id='resident',management_ids={102:'mgmt102',112:'mgmt112'},uplink=1),sleep=lambda _:None)
        self.controller.calls.clear();self.reader=safety.reader(self.controller)
        self.run=self.timeout()

    def tearDown(self):
        manager=module._PROVISIONERS.pop(module.DB_PATH,None)
        if manager:manager.pool.shutdown(wait=True)
        module.app.config['CAPABILITY_CHECKER']=None;module.DB_PATH=self.previous
        self.block.stop();self.temp.cleanup()

    def saved(self):
        with module.db_connection() as db:return dict(db.execute('SELECT * FROM unit_jobs WHERE id=?',(self.job_id,)).fetchone())

    def timeout(self, *, structured=True, message=None):
        with module.db_connection() as db:
            run=db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (?,'waiting','ap_match',?,'test')",
                (self.job_id,message or 'AP discovery is still unverified after 300s. No AP connection appeared.')).lastrowid
            if structured:db.execute("INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,'ap_match','discovery_timeout','Deadline expired','test')",(run,))
        return run

    def post(self,port=6,**changes):
        data={'csrf_token':self.token,'ap_port':str(port),'current_ap_port':str(self.saved()['ap_port']),'run_id':str(self.run)}
        data.update(changes)
        with patch.object(module,'OmadaClient',return_value=self.reader),patch.object(module,'OmadaWriteClient') as writer:
            response=self.client.post(f'/provisioning/queue/{self.job_id}/ap-port',data=data)
            writer.assert_not_called()
        return response

    def test_timeout_edit_is_local_clears_stale_match_and_preserves_history_and_cycle_journal(self):
        with module.db_connection() as db:
            db.execute("INSERT INTO ap_poe_cycles VALUES ('site',?,8,?,'unverified','{}','test','test')",(safety.job()['switch_mac'],self.job_id))
            before=[tuple(r) for r in db.execute('SELECT * FROM provision_runs')],[tuple(r) for r in db.execute('SELECT * FROM provision_events')],[tuple(r) for r in db.execute('SELECT * FROM ap_poe_cycles')]
        original=deepcopy(self.controller.rows)
        self.assertEqual(self.post().status_code,302)
        saved=self.saved();self.assertEqual(saved['ap_port'],6)
        for key in ('ap_candidate_mac','ap_confirmed_mac','ap_candidate_name','ap_check_state','reviewed_at','review_summary'):
            self.assertEqual(saved[key],'')
        self.assertEqual(self.controller.rows,original);self.assertEqual(self.controller.calls,[])
        with module.db_connection() as db:
            after=[tuple(r) for r in db.execute('SELECT * FROM provision_runs')],[tuple(r) for r in db.execute('SELECT * FROM provision_events')],[tuple(r) for r in db.execute('SELECT * FROM ap_poe_cycles')]
        self.assertEqual(before,after)
        self.assertEqual(module.build_unit_switch_plan(self.reader,'site',saved['switch_mac'],saved).changes[0].number,6)

    def test_legacy_timeout_message_also_unlocks_editor(self):
        self.run=self.timeout(structured=False)
        self.post();self.assertEqual(self.saved()['ap_port'],6)

    def test_no_timeout_denies_before_controller_read(self):
        self.run=self.timeout(structured=False,message='Resolve ambiguous AP evidence')
        self.post();self.assertEqual(self.saved()['ap_port'],8)
        self.reader.list_site_devices.assert_not_called()

    def test_active_or_queued_unit_remains_locked_after_prior_timeout(self):
        for status in ('queued','running'):
            with module.db_connection() as db:db.execute('UPDATE provision_runs SET status=? WHERE id=?',(status,self.run))
            self.post();self.assertEqual(self.saved()['ap_port'],8)
        self.reader.list_site_devices.assert_not_called()

    def test_bad_token_and_edit_capability_are_enforced_on_both_routes(self):
        self.post(csrf_token='bad');self.assertEqual(self.saved()['ap_port'],8)
        module.app.config['CAPABILITY_CHECKER']=lambda cap:cap=='provisioning.view'
        for prefix in ('/provisioning',''):
            response=self.client.post(f'{prefix}/queue/{self.job_id}/ap-port',data={'csrf_token':self.token,'ap_port':'6'})
            self.assertEqual(response.status_code,403)
        self.reader.list_site_devices.assert_not_called()

    def test_invalid_uplink_and_vlan102_target_are_rejected(self):
        for port in (0,9,1,'bad'):
            self.post(port);self.assertEqual(self.saved()['ap_port'],8)
        self.controller.rows[5]['tagNetworkIds'].append('mgmt102')
        self.post();self.assertEqual(self.saved()['ap_port'],8)
        self.assertEqual(self.controller.calls,[])

    def test_stale_form_and_run_id_cannot_overwrite_current_selection(self):
        self.post(current_ap_port='7');self.assertEqual(self.saved()['ap_port'],8)
        self.post(run_id=str(self.run-1));self.assertEqual(self.saved()['ap_port'],8)
        self.reader.list_site_devices.assert_not_called()

    def test_completed_or_customized_units_do_not_unlock(self):
        with module.db_connection() as db:db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (?,'complete','verify','Verified','test')",(self.job_id,))
        self.run=self.timeout();self.post();self.assertEqual(self.saved()['ap_port'],8)
        self.reader.list_site_devices.assert_not_called()

    def test_unadopted_or_conflicting_switch_blocks_local_edit(self):
        self.reader.list_site_devices.return_value[0]['detailStatus']=10
        self.post();self.assertEqual(self.saved()['ap_port'],8)

    def test_drift_during_preflight_saves_nothing(self):
        count=0
        def rows(*args):
            nonlocal count
            count+=1
            if count==4:self.controller.rows[2]['tagNetworkIds'].append('operator-tag')
            return deepcopy(self.controller.rows)
        self.reader.get_switch_port_configuration.side_effect=rows
        self.post();self.assertEqual(self.saved()['ap_port'],8)

    def test_later_port_change_retains_verified_former_ap_trunk(self):
        self.post();self.assertEqual(self.saved()['ap_port'],6)
        self.controller.rows[5].update(nativeNetworkId='mgmt112',tagNetworkIds=['resident','custom-tag'],untagNetworkIds=['mgmt112'])
        self.post(7);self.assertEqual(self.saved()['ap_port'],7)
        plan=module.build_unit_switch_plan(self.reader,'site',safety.job()['switch_mac'],self.saved())
        self.assertNotIn(6,[c.number for c in plan.changes])
        self.assertEqual([c.number for c in plan.changes],[7])
        self.assertIn('custom-tag',self.controller.rows[5]['tagNetworkIds'])
        self.controller.rows[5]['tagNetworkIds'].append('mgmt102')
        with self.assertRaises(OmadaApiError):module.build_unit_switch_plan(self.reader,'site',safety.job()['switch_mac'],self.saved())

    def test_editor_markup_disabled_until_timeout_and_restored_after_polling(self):
        html=self.client.get('/provisioning/').data.decode()
        select=re.search(r'<select id="ap-port-.*?</select>',html,re.S).group()
        self.assertNotIn('aria-describedby="ap-port-hint-1" disabled',select)
        self.assertIn('Save AP port',html)
        with module.db_connection() as db:
            db.execute('DELETE FROM provision_events')
            db.execute("UPDATE provision_runs SET message='Discovering AP' WHERE id=?",(self.run,))
        html=self.client.get('/provisioning/').data.decode()
        select=re.search(r'<select id="ap-port-.*?</select>',html,re.S).group()
        self.assertRegex(select,r'<select[^>]+disabled')
        self.assertIn('normally five minutes',html)

    def test_queue_pause_is_preserved_and_save_does_not_enqueue(self):
        with module.db_connection() as db:db.execute('UPDATE provision_queue_control SET paused=1')
        self.post();self.assertEqual(self.saved()['ap_port'],6)
        with module.db_connection() as db:
            self.assertEqual(db.execute('SELECT paused FROM provision_queue_control').fetchone()[0],1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM provision_runs WHERE status IN ('queued','running')").fetchone()[0],0)
