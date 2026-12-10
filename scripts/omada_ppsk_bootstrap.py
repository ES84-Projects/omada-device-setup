"""Preview/apply the one-off Bayswater PPSK bootstrap; previews contain no keys."""
import argparse
from contextlib import contextmanager, closing
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import secrets
import sqlite3
import sys
import traceback

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
from building_rename import connect_database, dump_public
from controller_coordination import site_configuration_lock
from omada_api import OmadaApiError, OmadaWriteClient
from ppsk_bootstrap import scan, BootstrapReader, BootstrapModel, apply_reviewed_plan, digest
from profile_password import ProfilePasswordChange


def server_key():
    path = ROOT / 'instance' / 'ppsk-bootstrap.key'
    try:
        with path.open('xb') as stream:
            stream.write(secrets.token_bytes(32))
    except FileExistsError:
        pass
    key = path.read_bytes()
    if len(key) != 32:
        raise OmadaApiError('The server-side PPSK plan key is invalid.')
    return key


def idle(db):
    for table in ('unit_jobs', 'provision_runs'):
        if db.execute(f"SELECT 1 FROM {table} WHERE status IN ('queued','running') LIMIT 1").fetchone():
            raise OmadaApiError('Drain queued/running provisioning before PPSK maintenance.')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview', type=Path)
    parser.add_argument('--apply-plan', type=Path, help='Apply exactly this reviewed password-free preview after fresh audits.')
    parser.add_argument('--database', type=Path)
    args = parser.parse_args(argv)
    if args.preview and args.apply_plan:
        parser.error('Choose preview or apply-plan.')
    load_dotenv(ROOT / '.env')
    database = args.database or Path(os.getenv('OMADA_SETUP_DB_PATH') or ROOT / 'instance' / 'omada_setup.sqlite3')
    output = args.preview or ROOT / 'instance' / ('ppsk-bootstrap-preview-' +
                datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ') + '.json')
    if output.exists():
        raise OmadaApiError('Preview output already exists; choose a new file.')
    reader = BootstrapReader()
    with connect_database(database, writable=bool(args.apply_plan)) as db:
        idle(db)
        sites = [s for s in reader.list_sites() if s.get('name') == 'Bayswater']
        if len(sites) != 1:
            raise OmadaApiError('Bayswater is missing or ambiguous.')
        with site_configuration_lock(sites[0]['siteId'], on_wait=lambda: print('Waiting for site configuration window.', flush=True)):
            idle(db)
            if args.apply_plan:
                reviewed = json.loads(args.apply_plan.read_text(encoding='utf-8'))
                if not re.fullmatch(r'[a-f0-9]{64}', str(reviewed.get('plan_id', ''))):
                    raise OmadaApiError('The reviewed plan identity is invalid.')
                journal_path = ROOT / 'instance' / ('ppsk-bootstrap-journal-' + reviewed['plan_id'] + '.json')
                # A plan may be submitted only once, including after uncertain writes.
                # Partial progress requires a fresh read-only preview before resuming.
                with journal_path.open('x', encoding='utf-8') as stream:
                    json.dump({'state': 'starting', 'plan_id': reviewed['plan_id']}, stream)
                backup = journal_path.with_suffix('.sqlite3')
                with closing(sqlite3.connect(backup)) as target:
                    db.backup(target)
                state = {'plan_id': reviewed['plan_id']}
                def journal(value):
                    state.update(value)
                    temporary = journal_path.with_suffix('.tmp')
                    dump_public(temporary, state)
                    temporary.replace(journal_path)
                @contextmanager
                def window(site_id, ap_mac):
                    if site_id != sites[0]['siteId']:
                        raise OmadaApiError('The profile site identity changed.')
                    idle(db)
                    yield
                def mark(binding):
                    db.execute('BEGIN IMMEDIATE')
                    try:
                        idle(db)
                        links = [dict(r) for r in db.execute(
                            "SELECT * FROM unit_jobs WHERE UPPER(REPLACE(ap_confirmed_mac,':','-'))=?", (binding['ap_mac'],))]
                        if (len(links) != 1 or links[0]['site_id'] != binding['site_id']
                                or links[0]['resident_vlan'] != binding['profile_vlan']):
                            raise OmadaApiError('The saved AP/site/resident-VLAN assignment changed.')
                        db.execute("""INSERT INTO unit_wireless(job_id,managed,state,message) VALUES (?,1,'needs_review',?)
                            ON CONFLICT(job_id) DO UPDATE SET managed=1,revision='',state='needs_review',message=excluded.message""",
                            (links[0]['id'], 'PPSK bootstrap password change submitted; reload current state.'))
                        db.execute("""UPDATE site_wireless SET revision='',can_edit=0,can_toggle=0,state='needs_review',
                            message='PPSK bootstrap; reload current state.' WHERE site_id=? AND ap_mac=?""",
                            (binding['site_id'],binding['ap_mac']))
                        db.commit()  # Durable managed intent BEFORE the controller write.
                    except BaseException:
                        db.rollback()
                        raise
                secret = server_key()
                def history_fingerprint():
                    return {table: digest([dict(row) for row in db.execute(f'SELECT * FROM {table} ORDER BY id')], secret)
                            for table in ('unit_jobs', 'provision_runs', 'provision_events')}
                before_history = history_fingerprint()
                journal({'history_before': before_history})
                change = ProfilePasswordChange(reader, OmadaWriteClient, BootstrapModel, secret,
                                               configuration_window=window, on_submit=mark)
                def rotate(c, replacement):
                    idle(db)
                    p = change.prepare(c.public, c.public['revision'], replacement, replacement)
                    change.apply(p, allow_profile_update=True)
                def create_checked(reader, factory, site_id, entries, *, on_submit):
                    from ppsk_bootstrap import create_unassigned_profile
                    def guarded_submit():
                        idle(db)
                        on_submit()
                    return create_unassigned_profile(reader, factory, site_id, entries, on_submit=guarded_submit)
                try:
                    result = apply_reviewed_plan(reader, OmadaWriteClient, db, secret, reviewed,
                        rotate=rotate, journal=journal, progress=lambda m: print(m, flush=True), creator=create_checked)
                    after_history = history_fingerprint()
                    if before_history != after_history:
                        raise OmadaApiError('Provisioning history changed during maintenance; stop and review.')
                    journal({'history_after': after_history, 'history_unchanged': True})
                except BaseException as exc:
                    journal({'state': 'stopped', 'error_type': type(exc).__name__,
                             'note': 'Do not replay this plan. Read current state and generate a fresh preview.'})
                    print('Stopped; inspect password-free journal:', journal_path, file=sys.stderr)
                    raise
                print(json.dumps(result))
                print('Journal:', journal_path)
                print('Database backup:', backup)
                print('Private passwords were changed as planned. The new profile is unassigned; AP assignments, public SSIDs, switches and VLAN settings were preserved.')
                return
            plan = scan(reader, db, server_key(), progress=lambda message: print(message, flush=True))
            idle(db)
        dump_public(output, plan.public)
    print(json.dumps({k: plan.public[k] for k in ('entry_count', 'password_changes', 'enabled_preserved', 'preserve_vlans')}))
    print('Blockers:', len(plan.public['blockers']))
    print('Password-free plan:', output)
    print('No controller configuration or saved unit metadata was changed.')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        # Never echo controller errors, raw responses or arbitrary exception values.
        print('PPSK bootstrap stopped:', type(exc).__name__, file=sys.stderr)
        for frame in traceback.extract_tb(exc.__traceback__):
            print(f'  {Path(frame.filename).name}:{frame.lineno} ({frame.name})', file=sys.stderr)
        sys.exit(1)
