"""Single-process FIFO worker pool with durable run/event records."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
import sqlite3
import threading

from omada_api import OmadaApiError
from provisioning import ProvisioningWait, safe_message
import provisioning_checkpoints as checkpoints


ACTIVE = ('queued','running')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def initialize_run_schema(connection):
    connection.execute('''CREATE TABLE IF NOT EXISTS provision_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL,
        status TEXT NOT NULL, stage TEXT NOT NULL DEFAULT 'queued',
        message TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
        started_at TEXT NOT NULL DEFAULT '', finished_at TEXT NOT NULL DEFAULT '')''')
    connection.execute('''CREATE TABLE IF NOT EXISTS provision_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL,
        stage TEXT NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL,
        created_at TEXT NOT NULL)''')
    columns={row[1] for row in connection.execute('PRAGMA table_info(provision_runs)')}
    for name,definition in (('worker_slot','INTEGER NOT NULL DEFAULT 0'),('last_progress_at',"TEXT NOT NULL DEFAULT ''"),('stage_started_at',"TEXT NOT NULL DEFAULT ''"),('activity',"TEXT NOT NULL DEFAULT 'working'")):
        if name not in columns:connection.execute(f'ALTER TABLE provision_runs ADD COLUMN {name} {definition}')
    connection.execute('CREATE INDEX IF NOT EXISTS provision_runs_job ON provision_runs(job_id,id)')
    connection.execute('CREATE INDEX IF NOT EXISTS provision_events_run ON provision_events(run_id,id)')
    connection.execute('''CREATE TABLE IF NOT EXISTS provision_queue_control (
        id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 0)''')
    connection.execute('INSERT OR IGNORE INTO provision_queue_control(id,paused) VALUES (1,0)')
    checkpoints.initialize_schema(connection)


class ProvisioningQueue:
    def __init__(self, database, runner, max_workers=8):
        self.database = database
        self.runner = runner
        self.lock = threading.RLock()
        self.max_workers=max(1,min(int(max_workers),8))
        self.scheduled=set()
        self.worker_local=threading.local()
        self.worker_count=0
        self.pool = ThreadPoolExecutor(max_workers=self.max_workers,thread_name_prefix='omada-unit',initializer=self._initialize_worker)
        with self.connect() as db:
            initialize_run_schema(db)
            paused=bool(db.execute('SELECT paused FROM provision_queue_control WHERE id=1').fetchone()[0])
            # Intentionally held queued work survives a restart without replay.
            condition="status='running'" if paused else "status IN ('queued','running')"
            interrupted = [row['id'] for row in db.execute(f'SELECT id FROM provision_runs WHERE {condition}')]
            db.execute(f"UPDATE unit_jobs SET status='interrupted' WHERE id IN (SELECT job_id FROM provision_runs WHERE {condition})")
            db.execute(f"UPDATE provision_runs SET status='interrupted',message=?,finished_at=? WHERE {condition}",('Server restarted. Check current device state, then retry; no writes were replayed.',now()))
            for run_id in interrupted:
                db.execute('INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,?,?,?,?)',(run_id,'recovery','interrupted','Server restarted; explicit retry is required.',now()))

    def _initialize_worker(self):
        with self.lock:
            self.worker_count+=1
            self.worker_local.slot=self.worker_count

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database,timeout=30)
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def enqueue(self, job_ids):
        inserted=[]
        # Serialize enqueue/submit so executor scheduling order matches DB FIFO.
        with self.lock:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                if db.execute('SELECT paused FROM provision_queue_control WHERE id=1').fetchone()[0]:
                    raise OmadaApiError('The queue is paused. Resume the queue before adding provisioning runs.')
                for job_id in sorted(set(job_ids)):
                    row=db.execute('SELECT * FROM unit_jobs WHERE id=?',(job_id,)).fetchone()
                    if row is None:
                        raise OmadaApiError('A selected queue entry no longer exists.')
                    job=dict(row)
                    if not job.get('site_id'):
                        raise OmadaApiError(f"Check the site for {job['unit']} before starting provisioning.")
                    active=db.execute("SELECT j.* FROM unit_jobs j JOIN provision_runs r ON r.job_id=j.id WHERE r.status IN ('queued','running')").fetchall()
                    for other_row in active:
                        other=dict(other_row)
                        same_site=other.get('site_id')==job['site_id']
                        conflict = other['id']==job_id or (job.get('switch_mac') and other.get('switch_mac')==job['switch_mac']) or (job.get('ap_confirmed_mac') and other.get('ap_confirmed_mac')==job['ap_confirmed_mac'])
                        conflict = conflict or (same_site and (other['resident_vlan']==job['resident_vlan'] or other['unit'].casefold()==job['unit'].casefold()))
                        if conflict:
                            raise OmadaApiError(f"{job['unit']} conflicts with an active unit's device, resident VLAN, or name. Wait for that run first.")
                    previous=db.execute('SELECT * FROM provision_runs WHERE job_id=? ORDER BY id DESC LIMIT 1',(job_id,)).fetchone()
                    completed=checkpoints.load(db,previous,job)
                    cursor=db.execute("INSERT INTO provision_runs(job_id,status,stage,message,created_at) VALUES (?,'queued','queued','Waiting for a worker',?)",(job_id,now()))
                    run_id=cursor.lastrowid
                    checkpoints.save(db,run_id,job,completed)
                    db.execute("UPDATE unit_jobs SET status='queued' WHERE id=?",(job_id,))
                    db.execute('INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,?,?,?,?)',(run_id,'queued','queued','Waiting for a worker',now()))
                    inserted.append(run_id)
            self._dispatch_locked()
        return inserted

    def _dispatch_locked(self):
        """Submit only free worker slots, leaving the rest durably queued."""
        with self.connect() as db:
            if db.execute('SELECT paused FROM provision_queue_control WHERE id=1').fetchone()[0]:return
            queued=[row['id'] for row in db.execute("SELECT id FROM provision_runs WHERE status='queued' ORDER BY id")]
        for run_id in queued:
            if len(self.scheduled)>=self.max_workers:break
            if run_id in self.scheduled:continue
            self.scheduled.add(run_id)
            try:future=self.pool.submit(self._run,run_id)
            except RuntimeError:
                # Server/executor shutdown: preserve unstarted DB work.
                self.scheduled.discard(run_id)
                return
            future.add_done_callback(lambda future,identity=run_id:self._finished(identity))

    def _finished(self, run_id):
        with self.lock:
            self.scheduled.discard(run_id)
            self._dispatch_locked()

    def stop_after_current(self):
        with self.lock:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('UPDATE provision_queue_control SET paused=1 WHERE id=1')
        return self.snapshot()

    def resume(self):
        with self.lock:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('UPDATE provision_queue_control SET paused=0 WHERE id=1')
            self._dispatch_locked()
        return self.snapshot()

    def snapshot(self):
        with self.connect() as db:
            paused=bool(db.execute('SELECT paused FROM provision_queue_control WHERE id=1').fetchone()[0])
            counts=dict(db.execute("SELECT status,COUNT(*) FROM provision_runs WHERE status IN ('queued','running') GROUP BY status").fetchall())
        return {'paused':paused,'running':counts.get('running',0),'queued':counts.get('queued',0)}

    def _run(self, run_id):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT paused FROM provision_queue_control WHERE id=1').fetchone()[0]:return
            run=db.execute('SELECT * FROM provision_runs WHERE id=?',(run_id,)).fetchone()
            if run is None or run['status']!='queued':
                return
            row=db.execute('SELECT * FROM unit_jobs WHERE id=?',(run['job_id'],)).fetchone()
            if row is None:
                db.execute("UPDATE provision_runs SET status='cancelled',message='Queue entry was removed',finished_at=? WHERE id=?",(now(),run_id))
                return
            job=dict(row)
            completed=checkpoints.load(db,run,job)
            checkpoints.save(db,run_id,job,completed)
            job['_completed_stages']=list(completed)
            db.execute("UPDATE provision_runs SET status='running',started_at=?,stage_started_at=?,last_progress_at=?,worker_slot=?,activity='working' WHERE id=?",(now(),now(),now(),self.worker_local.slot,run_id))
            db.execute("UPDATE unit_jobs SET status='running' WHERE id=?",(job['id'],))

        def emit(stage, state, message):
            message=safe_message(message)
            with self.connect() as db:
                activity={'blocked':'blocked','polling':'polling','waiting_device':'waiting_device'}.get(state,'working')
                db.execute('''UPDATE provision_runs SET stage_started_at=CASE WHEN stage!=? OR stage_started_at='' OR (activity='blocked' AND ?!='blocked') THEN ? ELSE stage_started_at END,
                    stage=?,message=?,last_progress_at=?,activity=? WHERE id=?''',(stage,activity,now(),stage,message,now(),activity,run_id))
                db.execute('INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,?,?,?,?)',(run_id,stage,state,message,now()))
                if state=='verified' or (stage=='hostname' and state=='skipped'):
                    fresh=db.execute('SELECT * FROM unit_jobs WHERE id=?',(job['id'],)).fetchone()
                    if fresh is not None:
                        completed[:]=checkpoints.prefix([*completed,stage])
                        checkpoints.save(db,run_id,dict(fresh),completed)

        try:
            self.runner(job,emit)
            status,message='complete','Required provisioning stages verified. See progress for optional-stage results.'
        except ProvisioningWait as exc:
            status,message='waiting',safe_message(exc)
        except Exception as exc:
            # Do not retain arbitrary exception text that may include transport
            # request bodies, passwords, or implementation details.
            status='failed'
            message=safe_message(exc) if isinstance(exc,(OmadaApiError,ValueError)) else 'Unexpected provisioning failure. Inspect the server before retrying; no automatic writes were replayed.'
        with self.connect() as db:
            stage=db.execute('SELECT stage FROM provision_runs WHERE id=?',(run_id,)).fetchone()['stage']
            db.execute('UPDATE provision_runs SET status=?,message=?,finished_at=? WHERE id=?',(status,message,now(),run_id))
            db.execute('UPDATE unit_jobs SET status=? WHERE id=?',(status,job['id']))
            db.execute('INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,?,?,?,?)',(run_id,stage,status,message,now()))

    def cancel_queued(self, job_id):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            rows=db.execute("SELECT id FROM provision_runs WHERE job_id=? AND status='queued'",(job_id,)).fetchall()
            db.execute("UPDATE provision_runs SET status='cancelled',message='Cancelled before starting',finished_at=? WHERE job_id=? AND status='queued'",(now(),job_id))
            if rows:
                db.execute("UPDATE unit_jobs SET status='prepared' WHERE id=?",(job_id,))
            for row in rows:
                db.execute('INSERT INTO provision_events(run_id,stage,state,message,created_at) VALUES (?,?,?,?,?)',(row['id'],'queued','cancelled','Cancelled before starting',now()))
            return bool(rows)
