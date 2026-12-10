"""Preview/apply the one-off Bayswater building-prefix rename; preview is read-only."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
from building_rename import BuildingRename, connect_database, dump_public
from controller_coordination import site_configuration_lock
from omada_api import OmadaApiError, OmadaClient, OmadaWriteClient


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--preview', type=Path, help='Write the public rename/skip plan here (default mode).')
    parser.add_argument('--apply-plan', type=Path, help='Apply exactly a previously reviewed preview after fresh checks.')
    parser.add_argument('--database', type=Path, help='Existing app database; defaults to app .env/process setting.')
    args = parser.parse_args(argv)
    if args.preview and args.apply_plan:
        parser.error('Choose preview or apply-plan.')
    load_dotenv(ROOT / '.env')
    database = args.database or Path(os.getenv('OMADA_SETUP_DB_PATH') or ROOT / 'instance' / 'omada_setup.sqlite3')
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    output = args.preview or ROOT / 'instance' / ('building-rename-preview-' + stamp + '.json')
    # Never import app.py: importing it initializes/migrates the saved database.
    with connect_database(database, writable=bool(args.apply_plan)) as db:
        service = BuildingRename(OmadaClient(), OmadaWriteClient, db)
        service.assert_idle()
        site = service.resolve()
        with site_configuration_lock(site):
            if not args.apply_plan:
                if output.exists():
                    raise OmadaApiError('Preview output already exists; choose a new file.')
                plan = service.plan()
                dump_public(output, plan)
                counts = {}
                for action in plan['actions']:
                    counts[action['kind']] = counts.get(action['kind'], 0) + 1
                print('Bayswater preview:', json.dumps(counts, sort_keys=True))
                print('Saved unit target updates:', len(plan['saved_units']), '| Skipped controller names:', len(plan['skips']))
                print('Review plan:', output)
                print('No controller configuration or saved metadata was changed.')
                return
            plan = json.loads(args.apply_plan.read_text(encoding='utf-8'))
            backup = ROOT / 'instance' / ('building-rename-backup-' + stamp + '.sqlite3')
            journal_path = ROOT / 'instance' / ('building-rename-journal-' + stamp + '.json')
            # Back up before the long IMMEDIATE transaction. The transaction prevents new
            # local queue claims/edits during maintenance; the OS site gate covers CLI writes.
            with closing(sqlite3.connect(backup)) as target:
                db.backup(target)
            db.execute('BEGIN IMMEDIATE')
            try:
                service.assert_idle()
                journal = service.apply(plan, journal_path)
                db.commit()
            except BaseException as exc:
                db.rollback()
                if journal_path.exists():
                    stopped = json.loads(journal_path.read_text(encoding='utf-8'))
                    stopped['state'] = 'stopped'
                    stopped['reason'] = str(exc) if isinstance(exc, OmadaApiError) else type(exc).__name__
                    dump_public(journal_path, stopped)
                print('Stopped. Controller writes may already have completed. Inspect:', journal_path, file=sys.stderr)
                print('Database backup:', backup, file=sys.stderr)
                raise
            journal['database_committed'] = True
            journal['state'] = 'complete'
            dump_public(journal_path, journal)
            print('Verified controller name changes:', len(plan['actions']))
            print('Saved unit targets updated:', len(plan['saved_units']))
            print('Journal:', journal_path)
            print('Database backup:', backup)


if __name__ == '__main__':
    try:
        main()
    except (OmadaApiError, OSError, ValueError, sqlite3.Error) as exc:
        # API exceptions are safe by contract; do not echo arbitrary file/JSON contents.
        print('Building rename stopped:', str(exc) if isinstance(exc, OmadaApiError) else type(exc).__name__, file=sys.stderr)
        sys.exit(1)
