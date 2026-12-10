"""Local AP-port edits after discovery timeout; no controller mutations."""
from datetime import datetime, timezone
import json
import re

from omada_api import OmadaApiError
from switch_vlans import validate_ap_port, index_ports, vlan_state


def initialize_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS unit_ap_port_settings (
        job_id INTEGER PRIMARY KEY, site_id TEXT NOT NULL, switch_mac TEXT NOT NULL,
        resident_vlan INTEGER NOT NULL, retained_ports TEXT NOT NULL, updated_at TEXT NOT NULL)''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS remove_unit_ap_port_settings AFTER DELETE ON unit_jobs
        BEGIN DELETE FROM unit_ap_port_settings WHERE job_id=OLD.id; END''')


def edit_reason(job, events):
    if job.get('run_active') or job.get('run_status') in ('queued','running'):
        return 'Wait for this queued or running unit to stop before changing its AP port.'
    if job.get('ever_completed') or job.get('wireless_managed') or job.get('run_status')=='complete':
        return 'Completed or customized units require a separate maintenance change.'
    if not job.get('site_id') or not job.get('switch_mac') or job.get('check_state')!='connected':
        return 'The switch must be adopted and checked before changing its AP port.'
    expired = any(e.get('stage')=='ap_match' and e.get('state')=='discovery_timeout' for e in events)
    # Older runs already recorded the deadline in their terminal waiting message.
    historical = (job.get('run_stage')=='ap_match' and job.get('run_status')=='waiting'
        and re.match(r'^AP discovery is still unverified after \d+s\.',job.get('run_message') or ''))
    if not expired and not historical:
        return 'Available after AP discovery times out (normally five minutes) and the run stops.'
    return ''


def read_edit_job(model, db, job_id):
    row=db.execute('''SELECT j.*,r.id AS run_id,r.status AS run_status,r.stage AS run_stage,r.message AS run_message,
        EXISTS(SELECT 1 FROM provision_runs WHERE job_id=j.id AND status='complete') AS ever_completed,
        EXISTS(SELECT 1 FROM unit_wireless WHERE job_id=j.id AND managed=1) AS wireless_managed
        FROM unit_jobs j LEFT JOIN provision_runs r ON r.id=(SELECT MAX(id) FROM provision_runs WHERE job_id=j.id)
        WHERE j.id=?''',(job_id,)).fetchone()
    if row is None:
        raise OmadaApiError('That queue item no longer exists.')
    job=dict(row)
    job['run_active']=bool(db.execute("SELECT 1 FROM provision_runs WHERE job_id=? AND status IN ('queued','running')",(job_id,)).fetchone())
    events=[dict(e) for e in db.execute('SELECT stage,state FROM provision_events WHERE run_id=?',(job['run_id'],))]
    reason=edit_reason(job,events)
    if reason:
        raise OmadaApiError(reason)
    if db.execute('''SELECT 1 FROM unit_jobs j JOIN provision_runs r ON r.job_id=j.id
            WHERE j.id!=? AND j.switch_mac=? AND r.status IN ('queued','running')''',(job_id,job['switch_mac'])).fetchone():
        raise OmadaApiError('Another queued/running unit owns this switch; AP port edit blocked.')
    return job


def retained_ports(model,job):
    if not job.get('id'):
        return []
    with model.db_connection() as db:
        row=db.execute('SELECT * FROM unit_ap_port_settings WHERE job_id=?',(job['id'],)).fetchone()
    if row is None or any(row[k]!=job[k] for k in ('site_id','switch_mac','resident_vlan')):
        return []
    values=json.loads(row['retained_ports'])
    if not isinstance(values,list) or any(type(v) is not int for v in values):
        raise OmadaApiError('Saved previous AP-port settings are unreadable.')
    return [validate_ap_port(v,job['uplink_port']) for v in values]


def save_ap_port(model, reader, job_id, new_port, expected_port, expected_run):
    """Caller holds the queue enqueue lock; serialize reads with site configuration."""
    from controller_coordination import site_configuration_lock
    with model.db_connection() as db:
        job=read_edit_job(model,db,job_id)
    port=validate_ap_port(new_port,job['uplink_port'])
    if str(job['ap_port'])!=str(expected_port) or str(job['run_id'])!=str(expected_run):
        raise OmadaApiError('The AP-port form is stale. Reload the current unit details before saving.')
    if port==job['ap_port']:
        return f'AP port {port} is already selected; no settings changed.'
    site,mac=job['site_id'],job['switch_mac']
    with site_configuration_lock(site):
        def ready():
            devices=reader.list_site_devices(site)
            matches=[d for d in devices if model.normalize_mac(str(d.get('mac') or ''))==mac]
            if len(matches)!=1 or matches[0].get('type')!='switch' or matches[0].get('detailStatus')!=14 or model.device_state(matches[0])[0]!='connected':
                raise OmadaApiError('The adopted switch must be uniquely connected and ready before editing its AP port.')
        ready()
        networks=reader.list_lan_networks(site)
        def network_id(vlan):
            matches=[n for n in networks if vlan in model.network_vlan_values(n)]
            if len(matches)!=1 or model.network_vlan_values(matches[0])!={vlan}:
                raise OmadaApiError('AP port edit requires unique management and resident VLAN networks.')
            value=matches[0].get('id') or matches[0].get('networkId')
            if not value:
                raise OmadaApiError('AP port edit requires readable VLAN network IDs.')
            return value
        mgmt,ap_mgmt,resident=network_id(102),network_id(112),network_id(job['resident_vlan'])
        original=reader.get_switch_port_configuration(site,mac)
        ports=index_ports(original)
        if set(range(1,9))-set(ports):
            raise OmadaApiError('Complete switch port read-back is required before an AP port edit.')
        retained=set(retained_ports(model,job))
        old=int(job['ap_port'])
        if old not in (8,port):
            _,native,tags,untagged,mode,override=vlan_state(ports[old])
            if native==ap_mgmt and resident in tags and untagged<={ap_mgmt} and mgmt not in tags and mode==2 and override is True:
                retained.add(old)
        proposed={**job,'ap_port':port}
        expected={n:vlan_state(p) for n,p in ports.items()}
        def verify_plan():
            plan=model.build_unit_switch_plan(reader,site,mac,proposed,networks=networks,retained_ap_ports=retained)
            if {n:vlan_state(p) for n,p in plan.baseline.items()}!=expected:
                raise OmadaApiError('Switch VLANs changed during the AP port check; no local edit was saved.')
        verify_plan()
        ready()
        current=reader.get_switch_port_configuration(site,mac)
        if {n:vlan_state(p) for n,p in ports.items()}!={n:vlan_state(p) for n,p in index_ports(current).items()}:
            raise OmadaApiError('Switch VLANs changed during the AP port check; no local edit was saved.')
        verify_plan()
        with model.db_connection() as db:
            db.execute('BEGIN IMMEDIATE')
            fresh=read_edit_job(model,db,job_id)
            if any(fresh[k]!=job[k] for k in ('site_id','switch_mac','resident_vlan','uplink_port','ap_port','run_id')):
                raise OmadaApiError('The unit changed during the AP port check; no edit was saved.')
            db.execute('''UPDATE unit_jobs SET ap_port=?,ap_check_state='',ap_candidate_mac='',ap_candidate_name='',
                ap_confirmed_mac='',ap_check_message='AP port changed; run a fresh discovery before assigning an AP.',
                ap_checked_at='',review_summary='',reviewed_at='' WHERE id=?''',(port,job_id))
            db.execute('''INSERT INTO unit_ap_port_settings(job_id,site_id,switch_mac,resident_vlan,retained_ports,updated_at)
                VALUES (?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET site_id=excluded.site_id,
                switch_mac=excluded.switch_mac,resident_vlan=excluded.resident_vlan,
                retained_ports=excluded.retained_ports,updated_at=excluded.updated_at''',
                (job_id,site,mac,job['resident_vlan'],json.dumps(sorted(retained)),datetime.now(timezone.utc).isoformat()))
        return f'AP port changed from {old} to {port}. Saved locally; previous AP trunks stay ready. Continue provisioning to verify/configure the selected port and rediscover the AP.'
