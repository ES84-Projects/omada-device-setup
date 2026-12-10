"""Fill the existing Bayswater PPSK profile; never change private passwords."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from dotenv import load_dotenv
from building_rename import connect_database, dump_public
from controller_coordination import site_configuration_lock
from omada_api import OmadaApiError, OmadaWriteClient
from ppsk_bootstrap import BootstrapReader, digest
from ppsk_seed import prepare, apply
from wireless_management import WirelessRejected
from scripts.omada_ppsk_bootstrap import idle, server_key


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true',help='Add missing PPSK entries after fresh preflight.')
    parser.add_argument('--database',type=Path)
    args = parser.parse_args(argv)
    load_dotenv(ROOT/'.env')
    database = args.database or Path(os.getenv('OMADA_SETUP_DB_PATH') or ROOT/'instance'/'omada_setup.sqlite3')
    secret = server_key()
    reader = BootstrapReader()
    sites = [s for s in reader.list_sites() if s.get('name')=='Bayswater']
    if len(sites)!=1:
        raise OmadaApiError('Bayswater is missing or ambiguous.')
    site = sites[0]
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    output = ROOT/'instance'/('ppsk-seed-'+stamp+'.json')
    with connect_database(database) as db, site_configuration_lock(site['siteId']):
        idle(db)
        history = lambda: {t:digest([dict(r) for r in db.execute(f'SELECT * FROM {t} ORDER BY id')],secret)
                           for t in ('unit_jobs','provision_runs','provision_events')}
        before = history()
        plan = prepare(reader,site,secret)
        dump_public(output,{'state':'preview','history_before':before,**plan.public})
        print(json.dumps({'existing_entries':len(plan.public['existing_entries']),
                          'additions':len(plan.public['additions']),'entry_count':plan.public['entry_count'],
                          'bound_ssids':plan.public['bound_ssids'],'private_password_writes':0}),flush=True)
        if args.apply:
            def submit(public):
                idle(db)
                dump_public(output,{'state':'submitted','history_before':before,**public})
            try:
                result = apply(reader,OmadaWriteClient,site,secret,plan,on_submit=submit)
                after = history()
                if before != after:
                    raise OmadaApiError('Provisioning history changed during PPSK seeding.')
                dump_public(output,{'state':'verified','history_before':before,'history_after':after,
                                    'history_unchanged':True,**result})
            except BaseException as exc:
                dump_public(output,{'state':'stopped','error_type':type(exc).__name__,
                                    'http_status':getattr(exc,'http_status',None),'error_code':getattr(exc,'error_code',None),
                                    'note':'Read current state before any explicit retry; no write was replayed.',**plan.public})
                raise
            print('PPSK profile verified twice. Existing entries, keys, settings and SSID bindings preserved.')
        print('Password-free report:',output)
        print('No private Wi-Fi password, AP assignment, switch, port or VLAN setting was changed.')


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        print('PPSK seed stopped:',type(exc).__name__,file=sys.stderr)
        if isinstance(exc,WirelessRejected):
            print(str(exc),file=sys.stderr)
        # File/function locations are safe; exception messages/locals may contain keys.
        import traceback
        for frame in traceback.extract_tb(exc.__traceback__):
            print(f'{Path(frame.filename).name}:{frame.lineno} ({frame.name})',file=sys.stderr)
        raise SystemExit(1)
