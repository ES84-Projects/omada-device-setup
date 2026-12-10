"""Password-free, input-scoped progress carried between explicit provisioning runs."""
import json

from provisioning import WORKFLOW_STAGES


# Each input change invalidates its first dependent stage and everything after it.
DEPENDENCIES = {
    'site_name': 'site', 'site_id': 'site', 'switch_mac': 'switch',
    'resident_vlan': 'management', 'uplink_port': 'management',
    'unit': 'network', 'ap_port': 'ports', 'ap_confirmed_mac': 'ap_match',
}


def initialize_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS provision_checkpoints (
        run_id INTEGER PRIMARY KEY, inputs TEXT NOT NULL, completed TEXT NOT NULL)''')
    db.execute('''CREATE TRIGGER IF NOT EXISTS remove_provision_checkpoint AFTER DELETE ON provision_runs
        BEGIN DELETE FROM provision_checkpoints WHERE run_id=OLD.id; END''')


def inputs(job):
    return {key: str(job.get(key, 8 if key == 'ap_port' else '') or '') for key in DEPENDENCIES}


def prefix(stages):
    result = []
    for key in WORKFLOW_STAGES:
        if key not in stages:
            break
        result.append(key)
    return result


def reconcile(completed, saved_inputs, job):
    # Final verification belongs to this attempt, even if a process died after
    # its verified event but before committing the terminal complete status.
    completed = [stage for stage in prefix(completed) if stage != 'verify']
    current = inputs(job)
    for key, stage in DEPENDENCIES.items():
        if saved_inputs.get(key) != current[key]:
            completed = completed[:min(len(completed), WORKFLOW_STAGES.index(stage))]
    return completed


def load(db, run, job):
    """New contexts survive cancelled/interrupted retries; legacy history is read only."""
    if run is None or run['status'] == 'complete':
        return []
    row = db.execute('SELECT * FROM provision_checkpoints WHERE run_id=?', (run['id'],)).fetchone()
    if row is not None:
        try:
            saved, completed = json.loads(row['inputs']), json.loads(row['completed'])
            if not isinstance(saved, dict) or not isinstance(completed, list):
                return []
            return reconcile(completed, saved, job)
        except (ValueError, TypeError):
            return []
    # Old runs always started from the beginning. Only their contiguous verified
    # prefix is usable; a polling/failed/waiting event never completes a stage.
    completed = []
    for event in db.execute('SELECT stage,state FROM provision_events WHERE run_id=? ORDER BY id', (run['id'],)):
        if event['stage'] in WORKFLOW_STAGES and (event['state'] == 'verified'
                or (event['stage'] == 'hostname' and event['state'] == 'skipped')):
            completed.append(event['stage'])
    completed = [stage for stage in prefix(completed) if stage != 'verify']
    # AP-port edits predate contexts. Their durable timestamp invalidates ports.
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='unit_ap_port_settings'").fetchone():
        edit = db.execute('SELECT updated_at FROM unit_ap_port_settings WHERE job_id=?', (job['id'],)).fetchone()
        if edit and edit['updated_at'] > (run['finished_at'] or run['created_at']):
            completed = completed[:WORKFLOW_STAGES.index('ports')]
    return completed


def save(db, run_id, job, completed):
    db.execute('''INSERT INTO provision_checkpoints(run_id,inputs,completed) VALUES (?,?,?)
        ON CONFLICT(run_id) DO UPDATE SET inputs=excluded.inputs,completed=excluded.completed''',
        (run_id, json.dumps(inputs(job), sort_keys=True), json.dumps(prefix(completed))))
