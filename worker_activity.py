"""Safe, read-only worker snapshots from persisted provisioning progress."""
from datetime import datetime,timezone
from provisioning import STAGES

ACTIVITIES={'working':'Working','blocked':'Waiting for site slot','polling':'Discovering AP','waiting_device':'Waiting for device'}
EVENT_STATES={'running':'In progress','blocked':'Waiting for site slot','polling':'Discovering AP','waiting_device':'Waiting for device','discovery_timeout':'Discovery timed out'}


def elapsed_seconds(value, current):
    try:
        started=datetime.fromisoformat(value)
        if started.tzinfo is None:started=started.replace(tzinfo=timezone.utc)
        return max(0,int((current-started).total_seconds()))
    except (ValueError,TypeError):return None


def duration(seconds):
    if seconds is None:return 'Unavailable'
    hours,remainder=divmod(seconds,3600);minutes,seconds=divmod(remainder,60)
    if hours:return f'{hours}h {minutes}m'
    if minutes:return f'{minutes}m {seconds}s'
    return f'{seconds}s'


def worker_snapshot(connection, max_workers, *, current=None):
    current=current or datetime.now(timezone.utc)
    rows=connection.execute("""SELECT r.id,r.job_id,r.worker_slot,r.stage,r.activity,r.message,r.started_at,r.stage_started_at,
        COALESCE(NULLIF(r.last_progress_at,''),(SELECT created_at FROM provision_events WHERE run_id=r.id ORDER BY id DESC LIMIT 1),'') AS last_progress_at,
        j.unit,j.site_name FROM provision_runs r JOIN unit_jobs j ON j.id=r.job_id WHERE r.status='running' ORDER BY r.id""").fetchall()
    slots={slot:{'slot':slot,'active':False,'activity_label':'Idle'} for slot in range(1,max_workers+1)}
    untracked=[]
    for row in rows:
        entry=dict(row)
        entry.update(active=True,activity_label=ACTIVITIES.get(entry['activity'],'Working'),stage_label=STAGES.get(entry['stage'],entry['stage']))
        for name,column in (('elapsed','started_at'),('stage_elapsed','stage_started_at'),('quiet','last_progress_at')):
            value=elapsed_seconds(entry[column],current)
            entry[name+'_seconds']=value;entry[name+'_label']=duration(value)
        entry['quiet_notice']=entry['quiet_seconds'] is not None and entry['quiet_seconds']>=120
        if entry['worker_slot'] in slots and not slots[entry['worker_slot']]['active']:
            entry['slot']=entry['worker_slot'];slots[entry['slot']]=entry
        else:
            entry['slot']=None;untracked.append(entry)
    return {'workers':list(slots.values())+untracked,'busy':len(rows),'capacity':max_workers}
