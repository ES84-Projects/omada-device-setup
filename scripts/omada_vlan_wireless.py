"""Automatic wireless signup: load settings, resolve site/VLAN, apply and verify."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import sqlite3
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
from omada_api import OmadaApiError, OmadaWriteClient
from controller_coordination import site_configuration_lock
from vlan_wireless import VlanWireless, VlanOmadaReader, resident_vlan
from wireless_management import WirelessRejected


SETTINGS_PATH = ROOT / 'examples/vlan-wireless/settings.local.json'
ENV_KEYS = {
    'base_url': 'OMADA_API_BASE_URL', 'controller_id': 'OMADA_CONTROLLER_ID',
    'read_client_id': 'OMADA_CLIENT_ID', 'read_client_secret': 'OMADA_CLIENT_SECRET',
    'write_client_id': 'OMADA_WRITE_CLIENT_ID', 'write_client_secret': 'OMADA_WRITE_CLIENT_SECRET',
    'viewer_username': 'READ_ONLY_USERNAME', 'viewer_password': 'READ_ONLY_PASSWORD',
    'ca_bundle': 'OMADA_CA_BUNDLE', 'revision_key': 'OMADA_WIRELESS_REVISION_KEY',
    'read_timeout': 'OMADA_READ_TIMEOUT_SECONDS', 'write_timeout': 'OMADA_WRITE_TIMEOUT_SECONDS',
}
REQUEST_KEYS = {'site_id', 'site_name', 'vlan', 'enabled', 'ssid_name', 'password', 'ap_mac', 'ssid_id'}


def load_settings(path, *, app_controller=False):
    settings = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if (not isinstance(settings, dict) or set(settings) - {'controller', 'defaults', 'database_path'}
            or not isinstance(settings.get('controller'), dict) or not isinstance(settings.get('defaults'), dict)
            or set(settings['controller']) - ENV_KEYS.keys() or set(settings['defaults']) - REQUEST_KEYS):
        raise OmadaApiError('Settings must contain controller variables and signup defaults from the template.')
    for key, value in settings['controller'].items():
        if key.endswith('_timeout'):
            if type(value) is not int or value <= 0:
                raise OmadaApiError('Controller timeouts must be positive integer seconds.')
        elif not isinstance(value, str):
            raise OmadaApiError('Controller settings must be strings; leave unused values blank.')
    base_url = '' if app_controller else settings['controller'].get('base_url', '').strip()
    if base_url:
        try:
            parsed = urlsplit(base_url)
            valid = (parsed.scheme == 'https' and parsed.hostname and parsed.port != 0
                     and not any(character.isspace() for character in base_url)
                     and not (parsed.username or parsed.password or parsed.query or parsed.fragment))
        except ValueError:
            valid = False
        if not valid:
            raise OmadaApiError('controller.base_url must be a full HTTPS URL, including https:// '
                                'and the controller port, or blank to use .env.')
    database = settings.get('database_path')
    if database is not None and not isinstance(database, str):
        raise OmadaApiError('Database path must be a string.')
    return settings


def merge_request(defaults, supplied, *, validate=True):
    if not isinstance(supplied, dict) or set(supplied) - REQUEST_KEYS:
        raise OmadaApiError('Signup input contains unsupported fields.')
    request = {**defaults, **supplied}
    # A per-customer site selector replaces the default selector, not its identity.
    if supplied.get('site_id') and 'site_name' not in supplied:
        request['site_name'] = ''
    if supplied.get('site_name') and 'site_id' not in supplied:
        request['site_id'] = ''
    if not validate:
        return request
    resident_vlan(request.get('vlan'))
    for key in ('site_id', 'site_name', 'ap_mac', 'ssid_id'):
        if not isinstance(request.get(key, ''), str):
            raise OmadaApiError('Site and AP/SSID selectors must be strings.')
    if not (request.get('site_id') or request.get('site_name')):
        raise OmadaApiError('Supply a site name or site ID in settings or signup input.')
    if request.get('enabled') is not None and type(request['enabled']) is not bool:
        raise OmadaApiError('Enabled must be true, false, or null to retain it.')
    return request


class LocalMaintenance:
    """Share the app's local site gate and preserve queue/customization safeguards."""
    def __init__(self, database):
        self.database, self.db, self.links = Path(database), None, []

    @contextmanager
    def window(self, site_id, ap_mac):
        with site_configuration_lock(site_id):
            try:
                self.db = sqlite3.connect(self.database.resolve().as_uri() + '?mode=rw', uri=True, timeout=5)
                self.db.row_factory = sqlite3.Row
                self.assert_idle()
                self.links = [dict(row) for row in self.db.execute(
                    "SELECT * FROM unit_jobs WHERE site_id=? AND UPPER(REPLACE(ap_confirmed_mac,':','-'))=?", (site_id, ap_mac))]
                if len(self.links) > 1:
                    raise OmadaApiError('Conflicting saved AP assignments block this change.')
                yield
            finally:
                if self.db:
                    self.db.close()
                    self.db = None

    def assert_idle(self):
        if self.db.execute("SELECT 1 FROM provision_runs WHERE status IN ('queued','running') LIMIT 1").fetchone():
            raise OmadaApiError('Queued/running provisioning work blocks one-off apply. Drain it first.')

    def mark(self, binding):
        with self.db:
            self.assert_idle()
            if any(job['resident_vlan'] != binding['vlan'] for job in self.links):
                raise OmadaApiError('The saved resident VLAN conflicts with this AP target.')
            for job in self.links:
                self.db.execute("""INSERT INTO unit_wireless(job_id,managed,state,message) VALUES (?,1,'needs_review',?)
                    ON CONFLICT(job_id) DO UPDATE SET managed=1,revision='',state='needs_review',message=excluded.message""",
                    (job['id'], 'One-off wireless selection; verification pending.'))
            self.db.execute("""UPDATE site_wireless SET revision='',can_toggle=0,can_edit=0,state='needs_review',
                message='One-off wireless selection; reload current status.' WHERE site_id=? AND ap_mac=?""",
                (binding['site_id'], binding['ap_mac']))

    def verified(self, binding):
        # Mark no-ops as deliberate customizations too; no intake/history records are inserted.
        self.mark(binding)
        values = {key: binding[key] for key in ('site_id', 'ap_mac', 'wlan_id', 'ssid_id', 'entry_id', 'ssid_name', 'enabled')}
        values.update(revision=binding['revision'], managed=1, state='verified',
                      message='One-off wireless configuration verified.', checked_at=datetime.now(timezone.utc).isoformat())
        with self.db:
            for job in self.links:
                columns = ','.join(values)
                updates = ','.join(f'{key}=excluded.{key}' for key in values)
                self.db.execute(f"INSERT INTO unit_wireless(job_id,{columns}) VALUES (?,{','.join('?' for _ in values)}) "
                                f'ON CONFLICT(job_id) DO UPDATE SET {updates}', (job['id'], *values.values()))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', nargs='?', default='apply', choices=('lookup', 'apply'))
    parser.add_argument('--config', type=Path, default=SETTINGS_PATH, help='Private settings JSON file.')
    parser.add_argument('--app-controller', action='store_true',
                        help="Use the app's .env/process controller settings instead of JSON controller overrides.")
    parser.add_argument('--request-stdin', action='store_true', help='Read customer signup JSON privately from stdin.')
    site_selector = parser.add_mutually_exclusive_group()
    site_selector.add_argument('--site-id', default=None)
    site_selector.add_argument('--site-name', default=None)
    parser.add_argument('--vlan', type=int)
    parser.add_argument('--ap-mac', default=None)
    parser.add_argument('--ssid-id', default=None)
    parser.add_argument('--ssid-name', default=None)
    parser.add_argument('--enabled', choices=('true', 'false'))
    args = parser.parse_args(argv)
    load_dotenv(ROOT / '.env')
    try:
        settings = load_settings(args.config, app_controller=args.app_controller)
        for key, value in ({} if args.app_controller else settings['controller']).items():
            if value != '':
                os.environ[ENV_KEYS[key]] = str(value)
        supplied = {}
        if args.request_stdin:
            raw = sys.stdin.read(65537)
            if len(raw) > 65536:
                raise OmadaApiError('Signup input is too large.')
            supplied = json.loads(raw)
        request = merge_request(settings['defaults'], supplied, validate=False)
        overrides = {key: value for key, value in {
            'site_id': args.site_id, 'site_name': args.site_name, 'vlan': args.vlan,
            'ap_mac': args.ap_mac, 'ssid_id': args.ssid_id, 'ssid_name': args.ssid_name,
            'enabled': None if args.enabled is None else args.enabled == 'true',
        }.items() if value is not None}
        request = merge_request(request, overrides)
        secret = os.getenv('OMADA_WIRELESS_REVISION_KEY') or os.getenv('FLASK_SECRET_KEY') or secrets.token_hex(32)
        database = settings.get('database_path') or os.getenv('OMADA_SETUP_DB_PATH') or str(ROOT / 'instance/omada_setup.sqlite3')
        if not Path(database).is_absolute():
            database = args.config.resolve().parent / database
        maintenance = LocalMaintenance(database)
        service = VlanWireless(VlanOmadaReader(), OmadaWriteClient, secret,
                               configuration_window=maintenance.window, on_submit=maintenance.mark,
                               on_verified=maintenance.verified)
        selectors = {key: request.get(key, '') for key in ('site_name', 'ap_mac', 'ssid_id')}
        if args.action == 'lookup':
            result = service.lookup(request.get('site_id', ''), request['vlan'], **selectors)
        else:
            result = service.configure(request.get('site_id', ''), request['vlan'], **selectors,
                                       name=request.get('ssid_name'), password=request.get('password'), enabled=request.get('enabled'))
        print(json.dumps(result, ensure_ascii=True, indent=2))
        return 0
    except OmadaApiError as exc:
        result = {'status': 'stopped', 'needs_attention': True, 'message': str(exc)}
        if isinstance(exc, WirelessRejected):
            result.update(http_status=exc.http_status, error_code=exc.error_code)
        print(json.dumps(result))
        return 2
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error):
        print(json.dumps({'status': 'stopped', 'needs_attention': True,
                          'message': 'Input, local database, or configuration could not be read. No automatic retry was sent.'}))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
