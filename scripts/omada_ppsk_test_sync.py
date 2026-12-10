"""Preview/apply test credentials and synchronize the existing roaming profile."""
import argparse
from contextlib import contextmanager,closing
from datetime import datetime,timezone
import json
import os
from pathlib import Path
import sqlite3
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
from building_rename import connect_database,dump_public
from controller_coordination import site_configuration_lock
from omada_api import OmadaApiError,OmadaWriteClient
from ppsk_bootstrap import BootstrapReader,digest
from ppsk_sync import initialize_schema,record,state_secret
from ppsk_test_sync import prepare,apply
from scripts.omada_ppsk_bootstrap import idle
from wireless_management import WirelessRejected,WirelessValidation
from atomic_report import save as save_report


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--database',type=Path)
    parser.add_argument('--pause-file',type=Path,default=ROOT/'instance'/'ppsk-test-sync.pause')
    args=parser.parse_args(argv)
    load_dotenv(ROOT/'.env')
    database=(args.database or Path(os.getenv('OMADA_SETUP_DB_PATH') or ROOT/'instance'/'omada_setup.sqlite3')).resolve()
    configs=json.loads((database.parent/'ppsk-sync.json').read_text(encoding='utf-8'))
    sites=[{'site_id':s,**b} for s,b in configs.items() if b.get('profile_name')=='Bayswater_Roaming']
    if len(sites)!=1:raise OmadaApiError('One exact configured Bayswater roaming profile is required.')
    config=sites[0]
    reader=BootstrapReader();secret=state_secret(database)
    stamp=datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    output=ROOT/'instance'/('ppsk-test-sync-'+stamp+'.json')
    with connect_database(database,writable=args.apply) as db,site_configuration_lock(config['site_id']):
        idle(db)
        if args.pause_file.exists():raise OmadaApiError('The explicit pause file is present; no writes were sent.')
        plan=prepare(reader,config,secret)
        def links(binding):
            rows=[dict(r) for r in db.execute("SELECT * FROM unit_jobs WHERE UPPER(REPLACE(ap_confirmed_mac,':','-'))=?",(binding['ap_mac'],))]
            if len(rows)>1 or any(j['site_id']!=binding['site_id'] or j['resident_vlan']!=binding['vlan'] for j in rows):
                raise OmadaApiError('A saved AP/site/VLAN assignment conflicts with the sync target.')
            return rows
        for target in plan.targets:links(target.binding)
        state={'state':'preview',**plan.public}
        def journal(values):
            state.update(values)
            save_report(output,state)
        journal({})
        print(json.dumps({k:plan.public[k] for k in ('target_count','private_changes','preserved_passwords','preserve_vlans','bound_ssids')}),flush=True)
        if not args.apply:
            print('Read-only preview:',output)
            return
        backup=output.with_suffix('.sqlite3')
        with closing(sqlite3.connect(backup)) as destination:db.backup(destination)
        with db:initialize_schema(db)
        def history():
            return {t:digest([dict(r) for r in db.execute(f'SELECT * FROM {t} ORDER BY id')],secret)
                    for t in ('unit_jobs','provision_runs','provision_events')}
        before=history();journal({'history_before':before})
        @contextmanager
        def window(site_id,ap_mac):
            if site_id!=config['site_id']:raise OmadaApiError('Private site identity changed.')
            idle(db)
            if args.pause_file.exists():raise OmadaApiError('Paused before a new private write.')
            yield
        def mark(binding):
            if args.pause_file.exists():raise OmadaApiError('Paused before a new private write.')
            db.execute('BEGIN IMMEDIATE')
            try:
                idle(db)
                for job in links(binding):
                    b={**binding,'job_id':job['id']}
                    values={k:b[k] for k in ('site_id','ap_mac','wlan_id','ssid_id','entry_id','ssid_name')}
                    values.update(managed=1,revision='',state='needs_review',message='Test credential sync; refresh current unit wireless status before provisioning.')
                    columns=','.join(values)
                    db.execute(f"INSERT INTO unit_wireless(job_id,{columns}) VALUES (?,{','.join('?' for _ in values)}) "
                               f"ON CONFLICT(job_id) DO UPDATE SET {','.join(f'{k}=excluded.{k}' for k in values)}",(job['id'],*values.values()))
                db.execute("UPDATE site_wireless SET revision='',can_edit=0,can_toggle=0,state='needs_review',message='Test credential sync; reload current site status.' WHERE site_id=? AND ap_mac=?",(binding['site_id'],binding['ap_mac']))
                db.commit()
            except BaseException:
                db.rollback();raise
        def save(public,status,key_digest):
            with db:record(db,public,status,key_digest)
        try:
            result=apply(reader,OmadaWriteClient,plan,secret,window=window,on_private_submit=mark,
                         save_state=save,journal=journal,assert_idle=lambda:idle(db),pause_requested=args.pause_file.exists,
                         progress=lambda m:print(m,flush=True))
            after=history()
            if before!=after:raise OmadaApiError('Provisioning history changed during sync; stop and review.')
            journal({'history_after':after,'history_unchanged':True})
        except BaseException as exc:
            journal({'state':'stopped','error_type':type(exc).__name__,'http_status':getattr(exc,'http_status',None),
                     'error_code':getattr(exc,'error_code',None),'note':'Read current state before an explicit fresh run. No write was replayed.'})
            print('Stopped; password-free report:',output,file=sys.stderr)
            raise
        print(json.dumps(result))
        print('Password-free report:',output)
        print('SSID names, enable states, AP assignments, switch/port/VLAN settings and provisioning history preserved.')


if __name__=='__main__':
    try:main()
    except Exception as exc:
        print('Test credential sync stopped:',type(exc).__name__,file=sys.stderr)
        if isinstance(exc,(WirelessRejected,WirelessValidation)):print(str(exc),file=sys.stderr)
        import traceback
        for frame in traceback.extract_tb(exc.__traceback__):print(f'{Path(frame.filename).name}:{frame.lineno} ({frame.name})',file=sys.stderr)
        raise SystemExit(1)
