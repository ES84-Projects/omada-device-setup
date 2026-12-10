import sqlite3
import unittest
from datetime import datetime,timezone

from provisioning_queue import initialize_run_schema
from worker_activity import duration,worker_snapshot


class WorkerSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory=sqlite3.Row
        self.db.execute('CREATE TABLE unit_jobs(id INTEGER PRIMARY KEY,unit TEXT,site_name TEXT)')
        initialize_run_schema(self.db)
        self.current=datetime(2026,11,16,18,0,0,tzinfo=timezone.utc)

    def run_record(self,identity,status='running',slot=1,activity='working',**fields):
        self.db.execute('INSERT INTO unit_jobs VALUES (?,?,?)',(identity,f'Unit-{identity}','Test site'))
        values=dict(id=identity,job_id=identity,status=status,worker_slot=slot,stage='ports',activity=activity,message='Port verification',created_at='2026-11-16T17:00:00+00:00',started_at='2026-11-16T17:58:00+00:00',stage_started_at='2026-11-16T17:59:30+00:00',last_progress_at='2026-11-16T17:59:55+00:00',**fields)
        self.db.execute(f"INSERT INTO provision_runs ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",tuple(values.values()))

    def test_idle_slots_and_active_owner_have_elapsed_stage_and_progress_times(self):
        self.run_record(1,slot=2,activity='blocked')
        snapshot=worker_snapshot(self.db,3,current=self.current)
        self.assertEqual(snapshot['busy'],1)
        self.assertEqual([w['slot'] for w in snapshot['workers']],[1,2,3])
        active=snapshot['workers'][1]
        self.assertEqual(active['unit'],'Unit-1')
        self.assertEqual(active['activity_label'],'Waiting for site slot')
        self.assertEqual((active['elapsed_seconds'],active['stage_elapsed_seconds'],active['quiet_seconds']),(120,30,5))
        self.assertFalse(active['quiet_notice'])
        self.assertFalse(snapshot['workers'][0]['active'])

    def test_finished_waiting_and_queued_units_do_not_occupy_a_worker(self):
        for identity,state in enumerate(('queued','waiting','complete','failed','cancelled'),1):self.run_record(identity,status=state)
        snapshot=worker_snapshot(self.db,2,current=self.current)
        self.assertEqual(snapshot['busy'],0)
        self.assertTrue(all(not row['active'] for row in snapshot['workers']))

    def test_missing_worker_id_remains_visible_without_inventing_an_assignment(self):
        self.run_record(1,slot=0)
        snapshot=worker_snapshot(self.db,1,current=self.current)
        self.assertEqual(snapshot['busy'],1)
        self.assertIsNone(snapshot['workers'][-1]['slot'])
        self.assertEqual(snapshot['workers'][-1]['unit'],'Unit-1')

    def test_quiet_notice_does_not_change_run_status_or_declare_failure(self):
        self.run_record(1)
        self.db.execute("UPDATE provision_runs SET last_progress_at='2026-11-16T17:57:50+00:00'")
        active=worker_snapshot(self.db,1,current=self.current)['workers'][0]
        self.assertTrue(active['quiet_notice'])
        self.assertEqual(active['quiet_label'],'2m 10s')
        self.assertEqual(self.db.execute('SELECT status FROM provision_runs').fetchone()[0],'running')

    def test_bad_timestamps_render_unavailable_and_future_clock_is_clamped(self):
        self.run_record(1)
        self.db.execute("UPDATE provision_runs SET started_at='bad',last_progress_at='2026-11-16T18:05:00+00:00'")
        active=worker_snapshot(self.db,1,current=self.current)['workers'][0]
        self.assertEqual(active['elapsed_label'],'Unavailable')
        self.assertEqual(active['quiet_seconds'],0)
        self.assertEqual(duration(3662),'1h 1m')

    def test_schema_upgrade_is_repeatable_and_keeps_existing_runs(self):
        self.run_record(1)
        initialize_run_schema(self.db)
        self.assertEqual(self.db.execute('SELECT COUNT(*) FROM provision_runs').fetchone()[0],1)


if __name__=='__main__':unittest.main()
