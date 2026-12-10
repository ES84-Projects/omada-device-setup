"""One-off PPSK bootstrap planning; secret-bearing objects stay in memory."""
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import hmac
import json
import re
import time

from omada_api import OmadaApiError, OmadaTransportError
from profile_password import REQUIRED_FIELDS, resident_vlan
from site_wireless import ReadContext, read_site_ap, record_id, mac, override_payload
from vlan_wireless import LookupModel, VlanOmadaReader, effective_vlans
from wireless_management import validate_password, WirelessRejected


PROFILE = 'Bayswater_Roaming'
PUBLIC_SSID = 'BW_Resident_Roaming'
PRESERVE_VLANS = frozenset((1045, 1048))
ADDRESSES = {'1': '4128', '2': '4140', '3': '4142', '4': '4146', '5': '4144'}


def apartment_label(*values):
    """Normalize recognized current labels; saved historical unit names are not used."""
    names = set()
    for value in values:
        value = str(value or '')
        current = re.fullmatch(r'(?:B[1-5]_)?(4[0-9]{3})_APT-([0-9]+)(?:_AP)?', value)
        old = re.fullmatch(r'BLDG-([1-5])_APT-([0-9]+)(?:_AP)?', value)
        if current:
            names.add(f'{current[1]}_APT-{current[2]}')
        elif old:
            names.add(f'{ADDRESSES[old[1]]}_APT-{old[2]}')
    if len(names) != 1:
        raise OmadaApiError('The standard apartment label is missing or conflicting; no name was guessed.')
    return names.pop()


class BootstrapReader(VlanOmadaReader):
    def ppsk_profiles(self, site_id):
        response = self._request('GET', f'{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/ppsk-profiles',
                                 token=self._access_token())
        result = response.get('result')
        if not isinstance(result, list) or any(not isinstance(row, dict) for row in result):
            raise OmadaApiError('PPSK profile inventory is incomplete.')
        return result

    def ppsk_profile(self, site_id, profile_id):
        response = self._request('GET', f'{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/ppsk-profile/{profile_id}',
                                 token=self._access_token())
        result = response.get('result')
        if not isinstance(result, dict) or not isinstance(result.get('ppsk'), list):
            raise OmadaApiError('The complete PPSK profile is unreadable.')
        return result


class BootstrapModel(LookupModel):
    @staticmethod
    def ap_wlan_group_reference(record):
        for key in ('wlanGroupId', 'wlanId', 'wlanGroupName', 'wlanGroup'):
            value = record.get(key)
            if isinstance(value, dict):
                return str(value.get('id') or value.get('wlanGroupId') or value.get('wlanId') or ''), ''
            if value:
                return ('', str(value)) if key.endswith('Name') else (str(value), '')
        return '', ''

def digest(value, secret):
    return hmac.new(secret, json.dumps(value, sort_keys=True, separators=(',', ':')).encode(),
                    hashlib.sha256).hexdigest()


@dataclass(repr=False)
class Credential:
    public: dict
    password: str
    eligible_change: bool
    reason: str = ''
    snapshot: object = None


@dataclass(repr=False)
class BootstrapPlan:
    public: dict
    credentials: list
    replacements: dict

    def entries(self):
        return [{'name': c.public.get('ppsk_name', c.public['entry_name']),
                 'psk': self.replacements.get(c.public['entry_name'], c.password),
                 'vlan': c.public['vlan']} for c in self.credentials]


def plan_credentials(credentials, secret, *, reserved=(), site_id='', scan_revision=''):
    """Keep enabled/unique keys; suffix every disabled member of a duplicate set.

    Reserve ALL original keys first, so a suffix cannot steal a later unit's key.
    A blocked/too-long duplicate blocks the whole bootstrap before any mutation.
    """
    credentials = sorted(credentials, key=lambda c: (c.public['vlan'], c.public['entry_name']))
    names = [c.public['entry_name'] for c in credentials]
    vlans = [c.public['vlan'] for c in credentials]
    if not credentials or len(names) != len(set(names)) or len(vlans) != len(set(vlans)):
        raise OmadaApiError('PPSK bootstrap needs one unambiguous saved apartment credential per resident VLAN.')
    counts = Counter(c.password for c in credentials)
    occupied = set(reserved) | set(counts)
    replacements, blockers, rows = {}, [], []
    fixed_counts = Counter(c.password for c in credentials
                           if c.public['enabled'] is True or c.public['vlan'] in PRESERVE_VLANS)
    for c in credentials:
        validate_password(c.password)
        if set(c.password) <= {'*', '\u2022'} or type(c.public['enabled']) is not bool:
            raise OmadaApiError('A credential is masked or its enable state is unknown.')
        vlan = c.public['vlan']
        if type(vlan) is not int or vlan in (1, 102, 112) or not 1 < vlan <= 4094:
            raise OmadaApiError('A credential lacks a single resident VLAN.')
        row = deepcopy(c.public)
        fixed = c.public['enabled'] is True or c.public['vlan'] in PRESERVE_VLANS
        row.update(duplicate=counts[c.password] > 1, password_change=False, preserve_password=fixed)
        if fixed_counts[c.password] > 1:
            blockers.append({'entry_name': c.public['entry_name'],
                             'reason': 'Multiple preserved apartments share this key; their keys cannot be changed by this one-off.'})
        if counts[c.password] > 1 and not fixed:
            if not c.eligible_change:
                blockers.append({'entry_name': c.public['entry_name'], 'reason': c.reason})
            else:
                number = 1
                while number <= 100000:
                    candidate = c.password + str(number)
                    if len(candidate) > 63:
                        blockers.append({'entry_name': c.public['entry_name'],
                                         'reason': 'Appending a number would exceed the password limit; no truncation is allowed.'})
                        break
                    if candidate not in occupied:
                        replacements[c.public['entry_name']] = candidate
                        occupied.add(candidate)
                        row['password_change'] = True
                        break
                    number += 1
                else:
                    raise OmadaApiError('The bounded numeric suffix search was exhausted.')
        rows.append(row)
    final = [replacements.get(c.public['entry_name'], c.password) for c in credentials]
    if not blockers and len(final) != len(set(final)):
        raise OmadaApiError('The proposed profile still contains duplicate keys.')
    public = {'version': 1, 'site_name': 'Bayswater', 'site_id': site_id,
              'profile_name': PROFILE, 'public_ssid': PUBLIC_SSID,
              'scan_revision': scan_revision, 'entries': rows, 'blockers': blockers,
              'entry_count': len(rows), 'password_changes': len(replacements),
              'enabled_preserved': sum(c.public['enabled'] is True for c in credentials),
              'preserve_vlans': sorted(PRESERVE_VLANS),
              'disabled_preserved': True, 'creates_unassigned_profile_only': True}
    public['plan_id'] = digest({'public': public, 'entries': final}, secret)
    return BootstrapPlan(public, credentials, replacements)


def scan(reader, db, secret, *, progress=lambda _: None):
    """Read every site AP; select only an exact saved AP+resident-VLAN assignment.

    Unsupported/unassigned SSIDs are not silently made apartment credentials.
    Their readable keys are reserved to avoid suffix collisions.
    """
    sites = [s for s in reader.list_sites() if s.get('name') == 'Bayswater']
    if len(sites) != 1 or not sites[0].get('siteId'):
        raise OmadaApiError('Bayswater must resolve to one exact site.')
    site = sites[0]
    context = ReadContext(reader, LookupModel, site)
    groups = {record_id(g): g for g in context.groups}
    if len(groups) != len(context.groups) or '' in groups:
        raise OmadaApiError('WLAN group identities are incomplete or ambiguous.')
    membership = {g: [record_id(s) for s in context.ssids(g)] for g in groups}
    if any(not all(ids) or len(ids) != len(set(ids)) for ids in membership.values()):
        raise OmadaApiError('WLAN SSID membership is incomplete or ambiguous.')
    jobs = [dict(r) for r in db.execute('SELECT * FROM unit_jobs')]
    aps, reserved, credentials, skipped, scan_blockers = {}, [], [], [], []
    devices = [d for d in context.devices if str(d.get('type', '')).casefold() == 'ap']
    for n, device in enumerate(devices, 1):
        key = mac(device.get('mac'))
        if key in aps:
            raise OmadaApiError('An AP identity is duplicated.')
        ap = read_site_ap(reader, LookupModel, site, key, context=context)
        aps[key] = ap
        progress(f'Read AP {n}/{len(devices)}')
        links = [j for j in jobs if mac(j.get('ap_confirmed_mac')) == key]
        if len(links) > 1 or any(j['site_id'] != site['siteId'] for j in links):
            raise OmadaApiError('An AP has conflicting or cross-site saved assignments.')
        candidates = []
        for ssid, base in ap.bases.items():
            if base.get('security') != 3:
                skipped.append({'ap_mac': key, 'ssid_id': ssid, 'reason': 'Not a private WPA-Personal credential.'})
                continue
            name, password, enabled = ap.effective(ssid)
            validate_password(password)
            if set(password) <= {'*', '\u2022'} or type(enabled) is not bool:
                raise OmadaApiError('A site credential/enable state is masked or unreadable; scan stopped.')
            reserved.append(password)
            values = effective_vlans(ap, ssid)
            if not links or values != {links[0]['resident_vlan']}:
                skipped.append({'ap_mac': key, 'ssid_id': ssid,
                                'reason': 'No unique saved apartment AP/resident-VLAN mapping.'})
                continue
            binding = ap.public(ssid, secret)
            binding['enabled'] = enabled
            binding.update(job_id=links[0]['id'], unit=links[0]['unit'], vlan=links[0]['resident_vlan'],
                           entry_name=f'BW_VLAN_{links[0]["resident_vlan"]}')
            binding['ppsk_name'] = apartment_label(name, device.get('name'))
            candidates.append(Credential(binding, password, False, snapshot=ap))
        if len(candidates) > 1:
            active = [c for c in candidates if c.public['enabled'] is True]
            if links[0]['resident_vlan'] in PRESERVE_VLANS and len(active) == 1:
                credentials.extend(active)
                skipped.extend({'ap_mac': key, 'ssid_id': c.public['ssid_id'],
                                'reason': 'Retained disabled peer; the preserved VLAN uses its sole enabled private SSID.'}
                               for c in candidates if c not in active)
            else:
                scan_blockers.append({'ap_mac': key, 'vlan': links[0]['resident_vlan'],
                                  'reason': 'Multiple private SSIDs match this apartment VLAN; choose its credential explicitly.',
                                  'candidates': [{k: c.public[k] for k in ('ssid_id', 'ssid_name', 'enabled')}
                                                 for c in candidates]})
        else:
            credentials.extend(candidates)
    for c in credentials:
        ap, p = c.snapshot, c.public
        ssid, group = p['ssid_id'], p['wlan_id']
        base = ap.bases[ssid]
        raw = next(r for r in ap.raw['ssidOverrides'] if r['index'] == p['entry_id'])
        owners = [a for a in aps.values() if a.raw['wlanId'] == group]
        psk = base.get('pskSetting') or {}
        supported = (ap.ready and groups[group].get('resource') == 0
                     and type(groups[group].get('resource')) is int
                     and membership[group] == [ssid] and len(owners) == 1
                     and not any(ssid in ids for g, ids in membership.items() if g != group)
                     and raw.get('enable') is False and raw.get('vlanEnable') is False
                     and all(k in base for k in REQUIRED_FIELDS)
                     and type(psk.get('versionPsk')) is int and type(psk.get('encryptionPsk')) is int
                     and type(psk.get('gikRekeyPskEnable')) is bool)
        if supported:
            resident_vlan(base)
        c.eligible_change = bool(supported)
        c.reason = 'Disabled duplicate needs a ready, exclusive local profile with inherited name/key/VLAN and complete security settings.'
    fingerprint = {'aps': {key: [ap.revision(ssid, secret) for ssid in sorted(ap.bases)]
                            for key, ap in sorted(aps.items())},
                   'jobs': jobs, 'groups': context.groups, 'membership': membership}
    plan = plan_credentials(credentials, secret, reserved=reserved, site_id=site['siteId'],
                            scan_revision=digest(fingerprint, secret))
    plan.public['blockers'].extend(scan_blockers)
    for vlan in PRESERVE_VLANS:
        if not any(c.public['vlan'] == vlan for c in credentials):
            plan.public['blockers'].append({'vlan': vlan, 'reason': 'The preserved apartment credential was not uniquely resolved.'})
    plan.public.update(scanned_aps=len(aps), skipped=skipped)
    if hasattr(reader, 'ppsk_profiles'):
        profiles = reader.ppsk_profiles(site['siteId'])
        matches = [p for p in profiles if p.get('profileName') == PROFILE]
        plan.public['existing_profile_count'] = len(matches)
        plan.public['existing_profiles'] = []
        for row in matches:
            detail = reader.ppsk_profile(site['siteId'], row['id'])
            plan.public['existing_profiles'].append({k: detail.get(k) for k in ('id', 'profileName', 'type', 'ssid')})
            plan.public['existing_profiles'][-1]['entry_count'] = len(detail['ppsk'])
            plan.public['existing_profiles'][-1]['revision'] = digest(detail, secret)
    # Bind the entire public plan, including skip coverage, to the server key.
    plan.public['plan_id'] = digest({k: v for k, v in plan.public.items() if k != 'plan_id'}, secret)
    return plan


def create_unassigned_profile(reader, writer_factory, site_id, entries, *,
                              sleep=time.sleep, clock=time.monotonic, on_submit=lambda: None):
    """One create POST; strict read-back after success or uncertain transport.

    Never replaces an existing profile or assigns this profile to an SSID/AP.
    """
    names, keys, vlans = set(), set(), set()
    for entry in entries:
        if set(entry) != {'name', 'psk', 'vlan'}:
            raise OmadaApiError('A bootstrap entry contains unsupported fields.')
        if not isinstance(entry['name'], str) or not re.fullmatch(r'4[0-9]{3}_APT-[0-9]+', entry['name']):
            raise OmadaApiError('A bootstrap entry identity is invalid.')
        validate_password(entry['psk'])
        if set(entry['psk']) <= {'*', '\u2022'}:
            raise OmadaApiError('A bootstrap key is masked.')
        if entry['vlan'] in (1, 102, 112) or type(entry['vlan']) is not int or not 1 < entry['vlan'] <= 4094:
            raise OmadaApiError('A bootstrap entry has an invalid resident VLAN.')
        names.add(entry['name']); keys.add(entry['psk']); vlans.add(entry['vlan'])
    if not entries or len(names) != len(entries) or len(keys) != len(entries) or len(vlans) != len(entries):
        raise OmadaApiError('Bootstrap entries must have unique names, keys and resident VLANs.')
    baseline = reader.ppsk_profiles(site_id)
    if any(p.get('profileName') == PROFILE for p in baseline):
        raise OmadaApiError('Bayswater_Roaming already exists; this utility never replaces an existing profile.')
    if sorted(baseline, key=lambda p: p['id']) != sorted(reader.ppsk_profiles(site_id), key=lambda p: p['id']):
        raise OmadaApiError('PPSK inventory changed during preflight.')
    on_submit()
    writer = writer_factory()
    try:
        writer._write('POST', f'/openapi/v1/{writer.omadac_id}/sites/{site_id}/ppsk-profile',
                      {'profileName': PROFILE, 'type': 0, 'ppsk': deepcopy(entries)})
    except OmadaTransportError:
        pass
    except OmadaApiError:
        raise WirelessRejected(writer) from None
    deadline, verified, profile_id = clock() + 60, 0, None
    while True:
        try:
            profiles = reader.ppsk_profiles(site_id)
            matches = [p for p in profiles if p.get('profileName') == PROFILE]
            peers = [p for p in profiles if p.get('profileName') != PROFILE]
            if sorted(peers, key=lambda p: p['id']) != sorted(baseline, key=lambda p: p['id']):
                raise OmadaApiError('Other PPSK profiles changed; stop and review without rollback.')
            if len(matches) > 1:
                raise OmadaApiError('The created profile identity is ambiguous; no request was replayed.')
            if matches:
                selected = matches[0]
                if not selected.get('id') or (profile_id and selected['id'] != profile_id):
                    raise OmadaApiError('The created PPSK identity changed.')
                profile_id = selected['id']
                detail = reader.ppsk_profile(site_id, profile_id)
                if (detail.get('id') != profile_id or detail.get('profileName') != PROFILE
                        or detail.get('type') != 0 or detail.get('ssid') != [] or selected.get('ssid') != []):
                    raise OmadaApiError('The new profile identity, mode or unassigned state did not verify.')
                normalized = []
                for row in detail['ppsk']:
                    if row.get('mac') not in (None, ''):
                        raise OmadaApiError('An unexpected MAC binding appeared in the PPSK profile.')
                    normalized.append({k: row.get(k) for k in ('name', 'psk', 'vlan')})
                if sorted(normalized, key=lambda p: p['name']) != sorted(entries, key=lambda p: p['name']):
                    raise OmadaApiError('The created PPSK keys/VLANs did not match; no request was replayed.')
                verified += 1
                if verified >= 2:
                    return {'profile_id': profile_id, 'profile_name': PROFILE, 'entry_count': len(entries),
                            'verified': True, 'assigned_ssids': []}
            else:
                verified = 0
        except OmadaTransportError:
            verified = 0
        if clock() >= deadline:
            raise OmadaApiError('PPSK creation may have applied but did not verify; no request was replayed.')
        sleep(min(2, deadline - clock()))


def apply_reviewed_plan(reader, writer_factory, db, secret, reviewed, *, rotate, journal,
                        progress=lambda _: None, scanner=scan, creator=create_unassigned_profile):
    """Caller holds the site window; callbacks durably protect unit customizations."""
    plan = None
    for _ in range(2):
        plan = scanner(reader, db, secret, progress=progress)
        if plan.public != reviewed:
            raise OmadaApiError('The reviewed plan is stale or modified; generate a new preview. No write was sent.')
    if plan.public['blockers']:
        raise OmadaApiError('Resolve every preview blocker before applying this bootstrap.')
    if plan.public.get('existing_profile_count') != 0:
        raise OmadaApiError('This bootstrap only creates a new unassigned profile; it never replaces an existing one.')
    completed = []
    for c in plan.credentials:
        replacement = plan.replacements.get(c.public['entry_name'])
        if replacement is None:
            continue
        if (c.public['enabled'] is not False or c.public['vlan'] in PRESERVE_VLANS
                or not c.eligible_change):
            raise OmadaApiError('A preserved or ineligible credential reached the mutation phase.')
        journal({'state': 'private_change_pending', 'entry_name': c.public['entry_name'],
                 'completed_private_entries': list(completed)})
        rotate(c, replacement)
        completed.append(c.public['entry_name'])
        journal({'state': 'private_change_verified', 'completed_private_entries': list(completed)})
        progress(f'Verified disabled apartment {len(completed)}/{len(plan.replacements)}')
    final = scanner(reader, db, secret, progress=progress)
    if final.public['blockers'] or final.replacements or final.entries() != plan.entries():
        raise OmadaApiError('The final private credentials drifted; PPSK creation was not submitted.')
    originals = {c.public['entry_name']: c for c in plan.credentials}
    for c in final.credentials:
        old = originals[c.public['entry_name']]
        expected = deepcopy(old.snapshot.bases)
        if c.public['entry_name'] in plan.replacements:
            expected[old.public['ssid_id']]['pskSetting']['securityKey'] = plan.replacements[c.public['entry_name']]
        if (c.public['enabled'] != old.public['enabled'] or c.snapshot.management != old.snapshot.management
                or c.snapshot.bases != expected
                or override_payload(c.snapshot.raw['ssidOverrides']) != override_payload(old.snapshot.raw['ssidOverrides'])):
            raise OmadaApiError('Private profile/AP/VLAN/enable preservation did not verify; stop without rollback.')
    def submitting():
        journal({'state': 'profile_create_pending', 'completed_private_entries': list(completed)})
    result = creator(reader, writer_factory, reviewed['site_id'], final.entries(), on_submit=submitting)
    journal({'state': 'complete', 'completed_private_entries': completed, **result})
    return result
