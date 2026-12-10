from pathlib import Path
from contextlib import closing
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from omada_api import OmadaApiError, OmadaWriteClient
from provisioning import ProvisioningWait, ProvisioningSkip, STAGES, WORKFLOW_STAGES, provision_unit
from provisioning_queue import ProvisioningQueue, initialize_run_schema


class WorkflowTests(unittest.TestCase):
    def test_stages_run_in_verified_order_and_stop_for_ambiguous_ap(self):
        service=Mock()
        service.match_ap.side_effect=ProvisioningWait('Multiple AP candidates; resolve connection')
        events=[]
        with self.assertRaises(ProvisioningWait):
            provision_unit({'site_name':'Test','building':'2','apartment':'104'},service,lambda *e:events.append(e))
        self.assertEqual([name for name,args,kwargs in service.mock_calls],['resolve_site','ensure_switch','verify_management','ensure_network','configure_ports','rename_switch','configure_hostname','match_ap'])
        self.assertEqual(events[-1][:2],('ap_match','running'))
        service.ensure_ap.assert_not_called()
        service.configure_wireless.assert_not_called()

    def test_complete_run_verifies_every_stage(self):
        service=Mock()
        events=[]
        provision_unit({'site_name':'Test','building':'2','apartment':'102'},service,lambda *e:events.append(e))
        self.assertEqual([e[0] for e in events if e[1]=='verified'],list(WORKFLOW_STAGES))
        service.verify_unit.assert_called_once()

    def test_former_control_runs_through_normal_provisioning(self):
        service=Mock()
        provision_unit({'site_name':'Bayswater','building':'2','apartment':'101'},service,Mock())
        service.ensure_switch.assert_called_once()
        service.configure_wireless.assert_called_once()
        service.verify_unit.assert_called_once()

    def test_unsupported_optional_hostname_is_explicitly_skipped(self):
        service = Mock()
        service.configure_hostname.side_effect = ProvisioningSkip('Upgrade firmware for DHCP hostname support.')
        events = []
        provision_unit({'site_name': 'Test', 'building': '3', 'apartment': '213'}, service, lambda *e: events.append(e))
        self.assertIn(('hostname', 'skipped', 'Upgrade firmware for DHCP hostname support.'), events)
        self.assertNotIn(('hostname', 'verified'), [e[:2] for e in events])
        service.verify_unit.assert_called_once()

    def test_required_network_stage_cannot_be_skipped(self):
        service = Mock()
        service.ensure_network.side_effect = ProvisioningSkip('Cannot ensure the resident network.')
        with self.assertRaises(ProvisioningSkip):
            provision_unit({'site_name': 'Test', 'building': '3', 'apartment': '213'}, service, Mock())
        service.configure_ports.assert_not_called()
        service.verify_unit.assert_not_called()

    def test_adoption_passwords_are_not_exposed_in_controller_errors(self):
        writer=object.__new__(OmadaWriteClient)
        writer.last_api_error_meta={'error_code':-1,'message':'password=secret-value'}
        writer._write=Mock(side_effect=OmadaApiError('password=secret-value'))
        writer.omadac_id='controller'
        with self.assertRaises(OmadaApiError) as caught:
            writer.start_adopt_device('site','mac',password='secret-value',username='admin')
        self.assertNotIn('secret-value',str(caught.exception))
        self.assertNotIn('message',writer.last_api_error_meta)

    def test_factory_ap_adoption_sends_no_switch_credentials(self):
        writer=object.__new__(OmadaWriteClient);writer.omadac_id='controller';writer._write=Mock()
        writer.start_adopt_device('site','ap-mac')
        self.assertEqual(writer._write.call_args.args[2],{})


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix='omada-workers-')
        self.path=str(Path(self.temp.name)/'queue.sqlite3')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE unit_jobs(id INTEGER PRIMARY KEY,site_name TEXT,site_id TEXT,building TEXT,apartment TEXT,unit TEXT,switch_mac TEXT,ap_confirmed_mac TEXT,resident_vlan INTEGER,status TEXT)''')
            for i in range(1,5):
                db.execute('INSERT INTO unit_jobs VALUES (?,?,?,?,?,?,?,?,?,?)',(i,'Test','site','2',str(100+i),f'BLDG-2_APT-{100+i}',f'AA-BB-CC-DD-EE-0{i}','',1041+i,'prepared'))
            initialize_run_schema(db)
        self.queues=[]
        self.release=threading.Event()

    def tearDown(self):
        self.release.set()
        for manager in self.queues:manager.pool.shutdown(wait=True)
        self.temp.cleanup()

    def queue(self,runner,workers=1):
        manager=ProvisioningQueue(self.path,runner,workers);self.queues.append(manager);return manager

    def wait(self,predicate,seconds=3):
        end=time.monotonic()+seconds
        while time.monotonic()<end:
            if predicate():return
            time.sleep(.01)
        self.fail('Worker condition did not complete in time')

    def test_former_control_is_not_skipped_by_the_worker_queue(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE unit_jobs SET site_name='Bayswater' WHERE id=1")
        runner=Mock()
        manager=self.queue(runner)
        runs=manager.enqueue([1])
        self.assertEqual(len(runs),1)
        self.wait(lambda:bool(self.rows()) and self.rows()[0]['status']=='complete')
        runner.assert_called_once()

    def rows(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory=sqlite3.Row
            return [dict(r) for r in db.execute('SELECT * FROM provision_runs ORDER BY id')]

    def test_fifo_starts_next_unit_as_soon_as_slot_is_free(self):
        order=[]
        def runner(job,emit):
            order.append(job['id']);emit('verify','verified','Verified')
            if job['id']==1:self.release.wait(2)
        manager=self.queue(runner)
        manager.enqueue([3,1,2])
        self.wait(lambda:order==[1])
        self.assertEqual([r['status'] for r in self.rows()],['running','queued','queued'])
        self.release.set();self.wait(lambda:all(r['status']=='complete' for r in self.rows()))
        self.assertEqual(order,[1,2,3])

    def test_stop_after_current_holds_unstarted_units_then_resumes_fifo(self):
        calls=[]
        def runner(job,emit):
            calls.append(job['id'])
            if job['id']==1:self.release.wait(3)
        manager=self.queue(runner);manager.enqueue([1,2,3,4]);self.wait(lambda:calls==[1])
        self.assertEqual(manager.stop_after_current(),{'paused':True,'running':1,'queued':3})
        with self.assertRaisesRegex(OmadaApiError,'paused'):manager.enqueue([4])
        self.release.set();self.wait(lambda:self.rows()[0]['status']=='complete')
        self.assertEqual(calls,[1])
        self.assertEqual([r['status'] for r in self.rows()],['complete','queued','queued','queued'])
        manager.resume();self.wait(lambda:all(r['status']=='complete' for r in self.rows()))
        self.assertEqual(calls,[1,2,3,4])

    def test_stop_wins_before_a_submitted_worker_claims_its_run(self):
        runner=Mock();manager=self.queue(runner);original=manager._run
        entered=threading.Event()
        def delayed(run_id):entered.set();self.release.wait(3);original(run_id)
        manager._run=delayed
        manager.enqueue([1,2]);self.assertTrue(entered.wait(2))
        self.assertEqual(manager.stop_after_current()['running'],0)
        self.release.set();self.wait(lambda:not manager.scheduled)
        runner.assert_not_called()
        self.assertEqual([r['status'] for r in self.rows()],['queued','queued'])
        manager.resume();self.wait(lambda:all(r['status']=='complete' for r in self.rows()))
        self.assertEqual(runner.call_count,2)

    def test_repeated_stop_resume_does_not_duplicate_work(self):
        calls=[]
        def runner(job,emit):
            calls.append(job['id'])
            if job['id']==1:self.release.wait(3)
        manager=self.queue(runner,2);manager.enqueue([1,2,3,4])
        manager.stop_after_current();manager.stop_after_current()
        manager.resume();manager.resume();self.release.set()
        self.wait(lambda:all(r['status']=='complete' for r in self.rows()))
        self.assertCountEqual(calls,[1,2,3,4])

    def test_pause_survives_restart_and_only_explicit_resume_starts_held_work(self):
        manager=self.queue(Mock());manager.stop_after_current()
        with manager.connect() as db:
            db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (1,'queued','queued','Held','test')")
            db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (2,'running','ports','In flight','test')")
        runner=Mock();restarted=self.queue(runner)
        self.assertTrue(restarted.snapshot()['paused'])
        self.assertEqual([r['status'] for r in self.rows()],['queued','interrupted'])
        runner.assert_not_called()
        restarted.resume();self.wait(lambda:self.rows()[0]['status']=='complete')
        runner.assert_called_once()

    def test_queued_cancellation_while_paused_is_not_undone_by_resume(self):
        calls=[]
        def runner(job,emit):calls.append(job['id']);self.release.wait(3)
        manager=self.queue(runner);manager.enqueue([1,2]);self.wait(lambda:calls==[1])
        manager.stop_after_current();self.assertTrue(manager.cancel_queued(2))
        self.release.set();self.wait(lambda:self.rows()[0]['status']=='complete')
        manager.resume()
        self.assertEqual(calls,[1]);self.assertEqual(self.rows()[1]['status'],'cancelled')

    def test_workers_have_distinct_stable_slots_and_persist_progress(self):
        def runner(job,emit):
            emit('switch','blocked','Waiting for the site configuration slot')
            self.release.wait(3)
            emit('ports','running','Writing port 1')
        manager=self.queue(runner,2);manager.enqueue([1,2,3,4])
        self.wait(lambda:sum(r['status']=='running' and r['activity']=='blocked' for r in self.rows())==2)
        active=[row for row in self.rows() if row['status']=='running']
        self.assertEqual({row['worker_slot'] for row in active},{1,2})
        self.assertTrue(all(row['stage_started_at'] and row['last_progress_at'] for row in active))
        self.release.set();self.wait(lambda:all(r['status']=='complete' for r in self.rows()))
        self.assertTrue(all(row['worker_slot'] in (1,2) for row in self.rows()))
        self.assertEqual(manager.worker_count,2)

    def test_stage_clock_resets_when_worker_leaves_site_slot_wait(self):
        def runner(job,emit):
            emit('switch','blocked','Waiting for site slot')
            with manager.connect() as db:
                db.execute("UPDATE provision_runs SET stage_started_at='2000-01-01T00:00:00+00:00' WHERE status='running'")
            emit('switch','running','Adopting switch')
        manager=self.queue(runner);manager.enqueue([1])
        self.wait(lambda:self.rows()[0]['status']=='complete')
        self.assertNotEqual(self.rows()[0]['stage_started_at'],'2000-01-01T00:00:00+00:00')
        self.assertEqual(self.rows()[0]['activity'],'working')

    def test_worker_limit_is_enforced(self):
        running=0;maximum=0;lock=threading.Lock()
        def runner(job,emit):
            nonlocal running,maximum
            with lock:running+=1;maximum=max(maximum,running)
            self.release.wait(2)
            with lock:running-=1
        manager=self.queue(runner,2);manager.enqueue([1,2,3,4])
        self.wait(lambda:sum(r['status']=='running' for r in self.rows())==2)
        self.assertEqual(sum(r['status']=='queued' for r in self.rows()),2)
        self.release.set();self.wait(lambda:all(r['status']=='complete' for r in self.rows()))
        self.assertEqual(maximum,2)

    def test_waiting_and_partial_failure_are_persisted_without_automatic_retry(self):
        calls=[]
        def runner(job,emit):
            calls.append(job['id']);emit('switch','verified','Switch retained')
            if job['id']==1:raise ProvisioningWait('Confirm AP before continuing')
            raise OmadaApiError('Port read-back mismatch')
        manager=self.queue(runner);manager.enqueue([1,2])
        self.wait(lambda:all(r['status'] in ('waiting','failed') for r in self.rows()))
        self.assertEqual([r['status'] for r in self.rows()],['waiting','failed'])
        with manager.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM provision_events WHERE state='verified'").fetchone()[0],2)
        self.assertEqual(calls,[1,2])

    def test_duplicate_resource_claim_rolls_back_whole_enqueue(self):
        with closing(sqlite3.connect(self.path)) as db, db:db.execute('UPDATE unit_jobs SET resident_vlan=1042 WHERE id=2')
        runner=Mock();manager=self.queue(runner)
        with self.assertRaisesRegex(OmadaApiError,'conflicts'):
            manager.enqueue([1,2])
        self.assertEqual(self.rows(),[])
        runner.assert_not_called()

    def test_cancelled_queued_run_never_starts(self):
        calls=[]
        def runner(job,emit):calls.append(job['id']);self.release.wait(2)
        manager=self.queue(runner);manager.enqueue([1,2]);self.wait(lambda:calls==[1])
        self.assertTrue(manager.cancel_queued(2))
        self.assertFalse(manager.cancel_queued(1))
        self.release.set();self.wait(lambda:self.rows()[0]['status']=='complete')
        self.assertEqual(self.rows()[1]['status'],'cancelled')
        self.assertEqual(calls,[1])

    def test_restart_interrupts_orphaned_runs_without_replaying_operations(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (1,'running','ports','Attempting write','test')")
            db.execute("UPDATE unit_jobs SET status='running' WHERE id=1")
        runner=Mock();manager=self.queue(runner)
        self.assertEqual(self.rows()[0]['status'],'interrupted')
        self.assertIn('no writes were replayed',self.rows()[0]['message'])
        runner.assert_not_called()

    def test_progress_redacts_configured_secrets(self):
        def runner(job,emit):emit('ap','running','credential secret-for-test');raise OmadaApiError('error secret-for-test')
        manager=self.queue(runner)
        with patch.dict('os.environ',{'DEFAULT_RESIDENT_WIFI_PASSWORD':'secret-for-test'}):
            manager.enqueue([1]);self.wait(lambda:self.rows()[0]['status']=='failed')
        with manager.connect() as db:
            messages=[r[0] for r in db.execute('SELECT message FROM provision_events')]
        self.assertTrue(all('secret-for-test' not in message for message in messages))


if __name__=='__main__':unittest.main()
