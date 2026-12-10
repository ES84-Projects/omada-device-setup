"""Explicit continuation preserves verified work; every controller is fake."""
from contextlib import closing
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch

import provisioning_checkpoints as checkpoints
from provisioning import provision_unit, ProvisioningWait, WORKFLOW_STAGES
from provisioning_queue import ProvisioningQueue, initialize_run_schema
from omada_api import OmadaApiError, OmadaTransportError
from omada_provisioner import OmadaProvisioningServices
from test_switch_vlans import Controller
from switch_vlans import plan_switch_vlans, execute_switch_plan
import test_app_safety as safety


OPERATIONS = ('resolve_site','ensure_switch','verify_management','ensure_network','configure_ports',
    'rename_switch','configure_hostname','match_ap','ensure_ap','rename_ap','configure_wireless','verify_unit')


class ContinuationTests(TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='resume-tests-')
        self.path=str(Path(self.temp.name)/'queue.sqlite3')
        self.queues=[]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE unit_jobs(id INTEGER PRIMARY KEY,site_name TEXT,site_id TEXT,
                unit TEXT,switch_mac TEXT,ap_confirmed_mac TEXT,resident_vlan INTEGER,uplink_port TEXT,
                ap_port INTEGER,status TEXT)''')
            db.execute("INSERT INTO unit_jobs VALUES (1,'Test','site','Unit','AA-BB-CC-DD-EE-01','11-22-33-44-55-01',1042,'1',8,'prepared')")
            initialize_run_schema(db)
        self.network=patch('requests.Session.request',side_effect=AssertionError('No live requests'))
        self.network.start()

    def tearDown(self):
        for queue in self.queues:queue.pool.shutdown(wait=True)
        self.network.stop();self.temp.cleanup()

    def queue(self, services):
        manager=ProvisioningQueue(self.path,lambda job,emit:provision_unit(job,services,emit),1)
        self.queues.append(manager)
        return manager

    def finished(self, manager, run_id):
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            with manager.connect() as db:
                row=db.execute('SELECT * FROM provision_runs WHERE id=?',(run_id,)).fetchone()
            if row['status'] not in ('queued','running'):return dict(row)
            time.sleep(.01)
        self.fail('Worker did not finish')

    def seed(self, manager, *, stage='ap_match', status='waiting'):
        with manager.connect() as db:
            run=db.execute("INSERT INTO provision_runs(job_id,status,stage,created_at,finished_at) VALUES (1,?,?,?,?)",
                (status,stage,'2026-12-09T12:00:00+00:00','2026-12-09T12:05:00+00:00')).lastrowid
            for key in WORKFLOW_STAGES[:WORKFLOW_STAGES.index(stage)]:
                db.execute("INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,?,?,'Done','test')",
                    (run,key,'skipped' if key=='hostname' else 'verified'))
            db.execute("INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,?,?,'Stopped','test')",(run,stage,status))
        return run

    def test_every_incomplete_stage_retries_only_that_stage_and_later(self):
        for index,(stage,operation) in enumerate(zip(WORKFLOW_STAGES,OPERATIONS)):
            with self.subTest(stage=stage):
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute('DELETE FROM provision_runs');db.execute('DELETE FROM provision_events')
                services=Mock()
                getattr(services,operation).side_effect=ProvisioningWait('Not ready') if index%2 else OmadaApiError('Failed')
                manager=self.queue(services)
                first=manager.enqueue([1])[0];self.finished(manager,first)
                services.reset_mock();getattr(services,operation).side_effect=None
                second=manager.enqueue([1])[0]
                self.assertEqual(self.finished(manager,second)['status'],'complete')
                expected=(['validate_resume'] if index else [])+list(OPERATIONS[index:])
                self.assertEqual([call[0] for call in services.mock_calls],expected)
                services.cycle_ap_power.assert_not_called()
                manager.pool.shutdown(wait=True)

    def test_legacy_discovery_timeout_resumes_discovery_and_preserves_old_history(self):
        services=Mock();manager=self.queue(services);previous=self.seed(manager)
        with manager.connect() as db:
            before=[tuple(row) for row in db.execute('SELECT * FROM provision_events WHERE run_id=?',(previous,))]
        current=manager.enqueue([1])[0]
        self.assertEqual(self.finished(manager,current)['status'],'complete')
        self.assertEqual([call[0] for call in services.mock_calls],['validate_resume',*OPERATIONS[7:]])
        with manager.connect() as db:
            self.assertEqual(before,[tuple(row) for row in db.execute('SELECT * FROM provision_events WHERE run_id=?',(previous,))])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM provision_events WHERE run_id=? AND stage=? AND state=?',(current,'verify','verified')).fetchone()[0],1)

    def test_second_timeout_and_process_restart_keep_the_original_checkpoint(self):
        services=Mock();services.match_ap.side_effect=ProvisioningWait('Discovery deadline')
        manager=self.queue(services);self.seed(manager)
        for _ in range(2):
            current=manager.enqueue([1])[0];self.assertEqual(self.finished(manager,current)['status'],'waiting')
        manager.pool.shutdown(wait=True)
        services.reset_mock();services.match_ap.side_effect=None
        restarted=self.queue(services)
        current=restarted.enqueue([1])[0];self.assertEqual(self.finished(restarted,current)['status'],'complete')
        services.ensure_switch.assert_not_called();services.configure_ports.assert_not_called()
        services.match_ap.assert_called_once()

    def test_failed_resume_safety_check_keeps_checkpoint_for_later_continue(self):
        services=Mock();services.validate_resume.side_effect=ProvisioningWait('Switch disconnected')
        manager=self.queue(services);self.seed(manager)
        current=manager.enqueue([1])[0];self.assertEqual(self.finished(manager,current)['status'],'waiting')
        services.match_ap.assert_not_called()
        services.reset_mock();services.validate_resume.side_effect=None
        current=manager.enqueue([1])[0];self.assertEqual(self.finished(manager,current)['status'],'complete')
        services.ensure_switch.assert_not_called();services.match_ap.assert_called_once()

    def test_changed_inputs_invalidate_only_the_dependent_suffix(self):
        for field,value,first in (('ap_port',6,'ports'),('ap_confirmed_mac','','ap_match'),
                ('switch_mac','AA-BB-CC-DD-EE-02','switch'),('site_id','other','site'),
                ('resident_vlan',1043,'management'),('uplink_port','2','management'),('unit','Other','network')):
            with self.subTest(field=field),closing(sqlite3.connect(self.path)) as db, db:
                db.row_factory=sqlite3.Row
                job=dict(db.execute('SELECT * FROM unit_jobs').fetchone())
                saved=checkpoints.inputs(job);job[field]=value
                done=checkpoints.reconcile(list(WORKFLOW_STAGES),saved,job)
                self.assertEqual(done,list(WORKFLOW_STAGES[:WORKFLOW_STAGES.index(first)]))

    def test_legacy_ap_port_edit_rewinds_to_port_configuration(self):
        services=Mock();manager=self.queue(services);self.seed(manager)
        with manager.connect() as db:
            db.execute('CREATE TABLE unit_ap_port_settings(job_id INTEGER,updated_at TEXT)')
            db.execute("INSERT INTO unit_ap_port_settings VALUES (1,'2026-12-10T12:00:00+00:00')")
            db.execute('UPDATE unit_jobs SET ap_port=6 WHERE id=1')
        current=manager.enqueue([1])[0];self.assertEqual(self.finished(manager,current)['status'],'complete')
        self.assertEqual([call[0] for call in services.mock_calls],['validate_resume',*OPERATIONS[4:]])

    def test_old_poe_wait_continues_after_ports_without_touching_cycle(self):
        services=Mock();manager=self.queue(services)
        previous=self.seed(manager,stage='switch_name')
        with manager.connect() as db:
            db.execute("UPDATE provision_runs SET stage='ap_poe' WHERE id=?",(previous,))
        current=manager.enqueue([1])[0];self.assertEqual(self.finished(manager,current)['status'],'complete')
        self.assertEqual([call[0] for call in services.mock_calls],['validate_resume',*OPERATIONS[5:]])

    def test_completed_run_explicit_rerun_starts_fresh(self):
        services=Mock();manager=self.queue(services)
        current=manager.enqueue([1])[0];self.finished(manager,current);services.reset_mock()
        current=manager.enqueue([1])[0];self.assertEqual(self.finished(manager,current)['status'],'complete')
        self.assertEqual([call[0] for call in services.mock_calls],list(OPERATIONS))

    def test_restart_preserves_checkpoint_without_automatically_replaying(self):
        services=Mock();manager=self.queue(services);previous=self.seed(manager)
        with manager.connect() as db:
            job=dict(db.execute('SELECT * FROM unit_jobs').fetchone())
            done=checkpoints.load(db,db.execute('SELECT * FROM provision_runs WHERE id=?',(previous,)).fetchone(),job)
            checkpoints.save(db,previous,job,done)
            db.execute("UPDATE provision_runs SET status='running' WHERE id=?",(previous,))
        manager.pool.shutdown(wait=True)
        restarted=self.queue(services);services.assert_not_called()
        self.assertEqual(services.mock_calls,[])
        current=restarted.enqueue([1])[0];self.assertEqual(self.finished(restarted,current)['status'],'complete')
        services.ensure_switch.assert_not_called();services.match_ap.assert_called_once()

    def test_cancelled_unstarted_continuation_retains_progress(self):
        services=Mock();manager=self.queue(services);previous=self.seed(manager)
        with patch.object(manager,'_dispatch_locked'):
            held=manager.enqueue([1])[0]
        self.assertTrue(manager.cancel_queued(1))
        current=manager.enqueue([1])[0];self.assertEqual(self.finished(manager,current)['status'],'complete')
        services.ensure_switch.assert_not_called();services.match_ap.assert_called_once()

    def test_failed_or_skipped_required_stage_is_never_treated_as_complete(self):
        services=Mock();manager=self.queue(services);previous=self.seed(manager,stage='ports')
        with manager.connect() as db:
            db.execute("INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,'ports','skipped','No','test')",(previous,))
            db.execute("INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,'ap_match','verified','Out of order','test')",(previous,))
        current=manager.enqueue([1])[0];self.assertEqual(self.finished(manager,current)['status'],'complete')
        services.configure_ports.assert_called_once()

    def test_interruption_after_verified_event_still_performs_new_final_readback(self):
        services=Mock();manager=self.queue(services)
        previous=self.seed(manager,stage='verify',status='interrupted')
        with manager.connect() as db:
            job=dict(db.execute('SELECT * FROM unit_jobs').fetchone())
            checkpoints.save(db,previous,job,list(WORKFLOW_STAGES))
        current=manager.enqueue([1])[0];self.assertEqual(self.finished(manager,current)['status'],'complete')
        self.assertEqual([call[0] for call in services.mock_calls],['validate_resume','verify_unit'])
        with manager.connect() as db:
            self.assertIsNotNone(db.execute("SELECT 1 FROM provision_events WHERE run_id=? AND stage='verify' AND state='verified'",(current,)).fetchone())


class ResumeSafetyTests(TestCase):
    def setUp(self):
        # test_app_safety cleans up its module fixture after its own suite.
        # Keep a separate database for this module regardless of discovery order.
        temp=tempfile.TemporaryDirectory(prefix='resume-safety-')
        previous=safety.module.DB_PATH
        self.addCleanup(temp.cleanup)
        self.addCleanup(setattr,safety.module,'DB_PATH',previous)
        safety.module.DB_PATH=str(Path(temp.name)/'queue.sqlite3')
        safety.module.initialize_db()
        safety.AppSafetyTests.setUp(self)

    def service_fixture(self):
        controller=Controller()
        execute_switch_plan(controller,controller,'site','mac',plan_switch_vlans(controller.rows,
            resident_id='resident',management_ids={102:'mgmt102',112:'mgmt112'},uplink=1),sleep=lambda _:None)
        controller.calls.clear()
        reader=safety.reader(controller);writer=Mock();elapsed=[0]
        def sleep(seconds):elapsed[0]+=seconds
        service=OmadaProvisioningServices(safety.module,Mock(),reader=reader,writer=writer,sleep=sleep,clock=lambda:elapsed[0])
        with safety.module.db_connection() as db:
            db.execute("UPDATE unit_jobs SET ap_check_state='ap_candidate_connected' WHERE id=?",(self.job_id,))
            job=dict(db.execute('SELECT * FROM unit_jobs WHERE id=?',(self.job_id,)).fetchone())
        return service,reader,writer,controller,job


    def test_resume_preflight_is_read_only_and_rehydrates_management_baseline(self):
        service,reader,writer,controller,job=self.service_fixture()
        with patch.object(safety.module,'apply_unit_switch_vlans') as apply:
            service.validate_resume(job,set(WORKFLOW_STAGES[:7]))
            apply.assert_not_called()
        self.assertIsNotNone(service.management)
        self.assertEqual(writer.mock_calls,[]);self.assertEqual(controller.calls,[])


    def test_resume_blocks_changed_ports_without_repair_or_power_cycle(self):
        service,reader,writer,controller,job=self.service_fixture()
        controller.rows[1]['nativeNetworkId']='default'
        with self.assertRaises(OmadaApiError):service.validate_resume(job,set(WORKFLOW_STAGES[:7]))
        self.assertEqual(writer.mock_calls,[]);self.assertEqual(controller.calls,[])


    def test_resume_blocks_management_vlan_drift(self):
        service,reader,writer,controller,job=self.service_fixture()
        controller.rows[0]['nativeNetworkId']='default'
        with self.assertRaisesRegex(OmadaApiError,'VLAN 102'):service.validate_resume(job,set(WORKFLOW_STAGES[:7]))
        self.assertEqual(writer.mock_calls,[])


    def test_resume_does_not_readopt_disconnected_switch(self):
        service,reader,writer,controller,job=self.service_fixture()
        reader.list_site_devices.return_value[0]['status']=0
        with self.assertRaises(ProvisioningWait):service.validate_resume(job,set(WORKFLOW_STAGES[:7]))
        self.assertEqual(writer.mock_calls,[])


    def test_transient_transport_failure_waits_for_fresh_discovery(self):
        service,reader,writer,controller,job=self.service_fixture()
        elapsed=[0];service.clock=lambda:elapsed[0];service.sleep=lambda seconds:elapsed.__setitem__(0,elapsed[0]+seconds)
        def scan(*args):
            if elapsed[0]<30:raise OmadaTransportError('GET lost')
            safety.module.set_ap_check_result(self.job_id,'ap_candidate_connected','Found',job['ap_confirmed_mac'],'AP')
        with patch.object(safety.module,'scan_ap_site',side_effect=scan),patch.dict(os.environ,{'OMADA_AP_WAIT_SECONDS':'60','OMADA_AP_POLL_INTERVAL_SECONDS':'10'}):
            self.assertIn('Automatically selected AP',service.match_ap(job))
        self.assertEqual(elapsed[0],30);self.assertEqual(writer.mock_calls,[])


    def test_repeated_transport_failure_uses_full_deadline_without_stale_selection(self):
        service,reader,writer,controller,job=self.service_fixture()
        elapsed=[0];service.clock=lambda:elapsed[0];service.sleep=lambda seconds:elapsed.__setitem__(0,elapsed[0]+seconds)
        with patch.object(safety.module,'scan_ap_site',side_effect=OmadaTransportError('GET lost')),patch.dict(os.environ,{'OMADA_AP_WAIT_SECONDS':'25','OMADA_AP_POLL_INTERVAL_SECONDS':'10'}),patch.object(safety.module,'select_ap_match') as select:
            with self.assertRaisesRegex(ProvisioningWait,'after 25s'):service.match_ap(job)
            select.assert_not_called()
        self.assertEqual(elapsed[0],25)
