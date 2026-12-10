"""One apartment's private-key/PPSK mirror; secrets remain in backend memory."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import secrets
import time

from omada_api import OmadaApiError, OmadaTransportError
from ppsk_bootstrap import digest
from ppsk_seed import clean_entries, normalize, write_payload
from site_wireless import read_site_ap
from vlan_wireless import effective_vlans
from wireless_management import WirelessValidation, WirelessRejected, validate_password


def initialize_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS wireless_ppsk_sync (
        site_id TEXT NOT NULL, ap_mac TEXT NOT NULL, ssid_id TEXT NOT NULL,
        vlan INTEGER NOT NULL, profile_id TEXT NOT NULL, operation_id TEXT NOT NULL,
        state TEXT NOT NULL, message TEXT NOT NULL, credential_digest TEXT NOT NULL,
        updated_at TEXT NOT NULL, PRIMARY KEY(site_id,ap_mac,ssid_id))''')


def state_secret(database):
    path = Path(database).resolve().parent/'ppsk-sync.key'
    try:
        descriptor = os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|getattr(os,'O_BINARY',0),0o600)
    except FileExistsError:
        pass
    else:
        try:
            os.write(descriptor,secrets.token_bytes(32))
        finally:
            os.close(descriptor)
    key = path.read_bytes()
    if len(key)!=32:
        raise WirelessValidation('The server-side roaming state key is unavailable.')
    return key


MESSAGES = {
    'prepared': 'Private and roaming password change prepared; not yet verified.',
    'private_unverified': 'Private change did not verify. No PPSK write was submitted; read current state before retrying.',
    'private_verified': 'Private password verified; roaming update pending.',
    'roaming_pending': 'Private password verified, but roaming did not verify. Reload and explicitly reconcile before retrying.',
    'verified': 'Private and roaming passwords verified together.',
}


def record(db, public, state, credential_digest):
    if state not in MESSAGES:
        raise ValueError('Invalid sync state')
    values = {k:public[k] for k in ('site_id','ap_mac','ssid_id','vlan','profile_id','operation_id')}
    values.update(state=state,message=MESSAGES[state],credential_digest=credential_digest,
                  updated_at=datetime.now(timezone.utc).isoformat())
    columns = ','.join(values)
    db.execute(f'INSERT INTO wireless_ppsk_sync ({columns}) VALUES ({",".join("?" for _ in values)}) '
               'ON CONFLICT(site_id,ap_mac,ssid_id) DO UPDATE SET '+
               ','.join(f'{k}=excluded.{k}' for k in values if k not in ('site_id','ap_mac','ssid_id')),tuple(values.values()))


@dataclass(repr=False)
class MirrorPlan:
    binding: dict
    before: dict
    inventory: list
    payload: dict
    password: str
    entry_name: str


class RoamingPending(OmadaApiError):
    def __init__(self,cause=None):
        self.http_status = getattr(cause,'http_status',None)
        self.error_code = getattr(cause,'error_code',None)
        codes = []
        if type(self.http_status) is int: codes.append(f'HTTP {self.http_status}')
        if type(self.error_code) is int: codes.append(f'Omada code {self.error_code}')
        suffix = ' ('+', '.join(codes)+')' if codes else ''
        super().__init__(MESSAGES['roaming_pending']+suffix+' No write was replayed.')


class PpskMirror:
    def __init__(self, reader, writer_factory, binding, *, sleep=time.sleep, clock=time.monotonic):
        required = {'site_id','profile_id','profile_name','public_ssid'}
        if not isinstance(binding,dict) or set(binding) != required or any(not isinstance(binding[k],str) or not binding[k] for k in required):
            raise WirelessValidation('The server-side roaming profile binding is incomplete.')
        if any(not re.fullmatch(r'[A-Za-z0-9_-]+',binding[k]) for k in ('site_id','profile_id')):
            raise WirelessValidation('The roaming resource identity is invalid.')
        self.reader, self.writer_factory, self.binding = reader, writer_factory, deepcopy(binding)
        self.sleep, self.clock = sleep, clock

    def read(self):
        b = self.binding
        inventory = self.reader.ppsk_profiles(b['site_id'])
        selected = [p for p in inventory if p.get('id') == b['profile_id']]
        if (len(selected) != 1 or selected[0].get('profileName') != b['profile_name']
                or selected[0].get('ssid') != [b['public_ssid']]):
            raise WirelessValidation('The configured roaming profile identity or public SSID binding changed.')
        detail = self.reader.ppsk_profile(b['site_id'],b['profile_id'])
        if (detail.get('id') != b['profile_id'] or detail.get('profileName') != b['profile_name']
                or detail.get('type') != 0 or detail.get('ssid') != [b['public_ssid']]
                or set(detail)-{'id','profileName','ppsk','type','rateLimit','expiration','resource','ssid'}):
            raise WirelessValidation('The complete local PPSK profile/settings could not be verified.')
        names, keys = set(), set()
        for row in detail['ppsk']:
            if set(row)-{'name','psk','vlan','mac'} or not row.get('name') or row['name'] in names:
                raise WirelessValidation('The roaming entry list is incomplete or ambiguous.')
            validate_password(row.get('psk'))
            if set(row['psk']) <= {'*','\u2022'} or row['psk'] in keys:
                raise WirelessValidation('Roaming keys are masked or duplicated; no safe update can be prepared.')
            names.add(row['name']); keys.add(row['psk'])
        return inventory, detail

    def prepare(self, site_id, vlan, password):
        validate_password(password)
        if site_id != self.binding['site_id'] or type(vlan) is not int or vlan in (1,102,112) or not 1 < vlan <= 4094:
            raise WirelessValidation('Use the authorized site and a single resident VLAN for roaming.')
        inventory, before = self.read()
        targets = [r for r in before['ppsk'] if r.get('vlan') == vlan]
        if len(targets) != 1 or targets[0].get('mac') not in ('',None):
            raise WirelessValidation('Roaming requires exactly one unbound PPSK entry for this apartment VLAN.')
        target = targets[0]
        if any(r['psk'] == password for r in before['ppsk'] if r is not target):
            raise WirelessValidation('That password is already assigned to another roaming apartment. Choose a unique password.')
        entries = deepcopy(before['ppsk'])
        next(r for r in entries if r['name'] == target['name'])['psk'] = password
        return MirrorPlan(deepcopy(self.binding),before,inventory,write_payload(before,entries),password,target['name'])

    def apply(self, plan, *, verify_private, on_submit=lambda: None):
        if plan.binding != self.binding:
            raise WirelessValidation('The prepared roaming profile binding changed.')
        # Reconstruct one owned change, so an altered plan cannot affect peers/settings.
        targets = [r for r in plan.before['ppsk'] if r['name'] == plan.entry_name]
        if len(targets) != 1:
            raise WirelessValidation('The prepared roaming entry identity changed.')
        expected = deepcopy(plan.before)
        next(r for r in expected['ppsk'] if r['name'] == plan.entry_name)['psk'] = plan.password
        if plan.payload != write_payload(plan.before,expected['ppsk']):
            raise WirelessValidation('The prepared roaming payload was modified.')
        for _ in range(2):
            verify_private()
            inventory, fresh = self.read()
            if inventory != plan.inventory or fresh != plan.before:
                raise WirelessValidation('The roaming profile changed during private verification; no roaming write was sent.')
        if normalize(expected) == normalize(plan.before):
            verify_private()
            return 'Private and roaming passwords already match; both verified.'
        on_submit()
        writer = self.writer_factory()
        try:
            writer._write('POST',f'/openapi/v1/{writer.omadac_id}/sites/{self.binding["site_id"]}/ppsk-profile/{self.binding["profile_id"]}',plan.payload)
        except OmadaTransportError:
            pass
        except OmadaApiError:
            raise WirelessRejected(writer) from None
        deadline, count = self.clock()+60, 0
        while True:
            try:
                inventory, after = self.read()
                if inventory != plan.inventory:
                    raise OmadaApiError('Roaming profile identities or SSID bindings changed; stop and review.')
                if normalize(after) != normalize(expected):
                    raise OmadaApiError('Roaming keys/settings did not verify; no write was replayed.')
                verify_private()
                count += 1
                if count >= 2:
                    return 'Private and roaming passwords verified; other residents and profile settings preserved.'
            except OmadaTransportError:
                count = 0
            if self.clock() >= deadline:
                raise OmadaApiError('Roaming may have applied but did not verify; no write was replayed.')
            self.sleep(min(2,deadline-self.clock()))


def coordinated_change(mirror, binding, vlan, password, secret, *, private_change, verify_private, save_state):
    """Caller holds the site/enqueue window over BOTH resources. No rollback/replay."""
    plan = mirror.prepare(binding['site_id'],vlan,password)  # Validate collision/ownership BEFORE private writes.
    public = {k:binding[k] for k in ('site_id','ap_mac','ssid_id')}
    public.update(vlan=vlan,profile_id=mirror.binding['profile_id'],operation_id=secrets.token_hex(16))
    credential_digest = digest({'identity':public,'key':password},secret.encode() if isinstance(secret,str) else secret)
    def status(state):
        save_state(public,state,credential_digest)
    status('prepared')
    try:
        result = private_change()
    except BaseException:
        status('private_unverified')
        raise
    status('private_verified')
    try:
        message = mirror.apply(plan,verify_private=verify_private)
    except Exception as exc:
        status('roaming_pending')
        raise RoamingPending(exc) from None
    status('verified')
    return result, message


def private_vlan(ap,ssid):
    values=effective_vlans(ap,ssid)
    if len(values)!=1 or next(iter(values)) in (1,102,112):
        raise WirelessValidation('Roaming requires a single resident VLAN.')
    candidates=[key for key,base in ap.bases.items()
                if base.get('security')==3 and effective_vlans(ap,key)==values]
    if len(candidates)>1:
        active=[key for key in candidates if ap.effective(key)[2] is True]
        if active!=[ssid]:
            raise WirelessValidation('This VLAN has multiple private SSIDs. Use its sole enabled SSID for roaming password changes.')
    return next(iter(values))


def verify_private_key(reader, model, binding, vlan, password):
    sites = [s for s in reader.list_sites() if s.get('siteId') == binding['site_id']]
    if len(sites) != 1:
        raise OmadaApiError('The private site is unavailable.')
    ap = read_site_ap(reader,model,sites[0],binding['ap_mac'],require_ready=True)
    if (ap.raw['wlanId'] != binding['wlan_id'] or ap.entry(binding['ssid_id'])['ssidEntryId'] != binding['entry_id']
            or private_vlan(ap,binding['ssid_id']) != vlan
            or ap.effective(binding['ssid_id'])[1] != password):
        raise OmadaApiError('The private credential changed; no stale roaming update is allowed.')
    return ap
