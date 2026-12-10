"""Seed missing PPSK entries without changing private Wi-Fi passwords."""
from copy import deepcopy
from dataclasses import dataclass
import secrets
import time

from omada_api import OmadaApiError, OmadaTransportError
from ppsk_bootstrap import PROFILE, PRESERVE_VLANS, apartment_label, digest
from site_wireless import ReadContext, read_site_ap, mac
from vlan_wireless import LookupModel, effective_vlans
from wireless_management import validate_password, WirelessRejected


def sources(reader, site, secret, *, on_ap=None):
    context = ReadContext(reader, LookupModel, site)
    by_vlan, skipped, evidence = {}, [], []
    for device in context.devices:
        if str(device.get('type', '')).casefold() != 'ap':
            continue
        key = mac(device.get('mac'))
        ap = read_site_ap(reader, LookupModel, site, key, context=context)
        if on_ap is not None:
            on_ap(ap)
        for ssid, base in ap.bases.items():
            if base.get('security') != 3:
                continue
            values = effective_vlans(ap, ssid)
            if len(values) != 1 or next(iter(values)) in (1,102,112):
                skipped.append({'ap_mac':key,'ssid_id':ssid,'reason':'Not a single resident VLAN.'})
                continue
            vlan = next(iter(values))
            name, password, enabled = ap.effective(ssid)
            try:
                label = apartment_label(name, device.get('name'))
            except OmadaApiError:
                skipped.append({'ap_mac':key,'ssid_id':ssid,'vlan':vlan,'reason':'Standard apartment label is missing or conflicting.'})
                continue
            row = {'name':label,'vlan':vlan,'enabled':enabled,'ap_mac':key,'ssid_id':ssid}
            if vlan in PRESERVE_VLANS:
                validate_password(password)
                if set(password) <= {'*','\u2022'}:
                    raise OmadaApiError('A preserved private password is masked.')
                row['private_key'] = password
            by_vlan.setdefault(vlan, []).append(row)
    targets = []
    for vlan, rows in sorted(by_vlan.items()):
        active = [r for r in rows if r['enabled'] is True]
        chosen = active[0] if len(active) == 1 else rows[0]
        if len(active) > 1 or (not active and len({r['name'] for r in rows}) != 1):
            raise OmadaApiError('Multiple apartment credentials share a VLAN; select its public label explicitly.')
        if vlan in PRESERVE_VLANS and len(rows) > 1 and len(active) != 1:
            raise OmadaApiError('The preserved private credential is ambiguous.')
        targets.append(chosen)
        evidence.append(sorted(rows,key=lambda r:(r['ap_mac'],r['ssid_id'])))
    if not PRESERVE_VLANS.issubset(by_vlan):
        raise OmadaApiError('Both preserved apartment VLANs must be readable.')
    if len({r['name'] for r in targets}) != len(targets):
        raise OmadaApiError('Standard apartment labels are duplicated across resident VLANs.')
    return targets, digest(evidence,secret), skipped


def clean_entries(entries):
    entries = deepcopy(entries)
    for row in entries:
        if row.get('mac') in ('',None):
            row.pop('mac',None)
    return entries


def write_payload(before, entries):
    payload = {k:deepcopy(before[k]) for k in ('profileName','type','rateLimit','expiration') if k in before}
    rate = payload.get('rateLimit')
    if isinstance(rate,dict) and ('rateLimitId' in rate or 'rateLimitProfileId' in rate):
        value = rate.get('rateLimitId',rate.get('rateLimitProfileId'))
        if 'rateLimitProfileId' in rate and rate['rateLimitProfileId'] != value:
            raise OmadaApiError('The rate-limit profile identity is conflicting.')
        # This controller GET uses rateLimitId; the cached OpenAPI schema calls
        # it rateLimitProfileId. Sending only the documented alias was accepted
        # but dropped the saved profile reference. Preserve the native field and
        # supply its documented alias with the same ID; strict read-back follows.
        rate['rateLimitId'] = value
        rate['rateLimitProfileId'] = value
    if isinstance(rate,dict) and set(rate)-{'rateLimitId','rateLimitProfileId','downLimitEnable','downLimit','downLimitType',
                                          'upLimitEnable','upLimit','upLimitType'}:
        raise OmadaApiError('Unknown PPSK rate-limit settings cannot be serialized safely.')
    payload['ppsk'] = clean_entries(entries)
    return payload


def normalize(detail):
    value = deepcopy(detail)
    value['ppsk'] = clean_entries(value['ppsk'])
    if isinstance(value.get('rateLimit'),dict) and 'rateLimitId' in value['rateLimit']:
        value['rateLimit']['rateLimitProfileId'] = value['rateLimit'].pop('rateLimitId')
    value['ppsk'].sort(key=lambda row: row['name'])
    return value


@dataclass(repr=False)
class SeedPlan:
    public: dict
    before: dict
    inventory: list
    payload: dict
    source_revision: str


def prepare(reader, site, secret, *, keygen=lambda: secrets.token_urlsafe(18), source_reader=sources):
    inventory = reader.ppsk_profiles(site['siteId'])
    matches = [p for p in inventory if p.get('profileName') == PROFILE]
    if len(matches) != 1 or not matches[0].get('id'):
        raise OmadaApiError('Exactly one existing Bayswater_Roaming profile is required.')
    before = reader.ppsk_profile(site['siteId'], matches[0]['id'])
    if (before.get('id') != matches[0]['id'] or before.get('profileName') != PROFILE
            or before.get('type') != 0 or before.get('ssid') != matches[0].get('ssid')):
        raise OmadaApiError('PPSK profile identity/mode/bindings did not verify.')
    if set(before) - {'id','profileName','ppsk','type','rateLimit','expiration','resource','ssid'}:
        raise OmadaApiError('Unknown PPSK profile settings cannot be preserved safely.')
    entries = deepcopy(before['ppsk'])
    names, keys, vlans = set(), set(), set()
    for entry in entries:
        if set(entry) - {'name','psk','mac','vlan'}:
            raise OmadaApiError('Unknown existing entry settings cannot be preserved safely.')
        validate_password(entry.get('psk'))
        if not entry.get('name') or entry['name'] in names or entry['psk'] in keys or set(entry['psk']) <= {'*','\u2022'}:
            raise OmadaApiError('Existing entry names/keys are duplicate, incomplete or masked.')
        names.add(entry['name']); keys.add(entry['psk']); vlans.add(entry.get('vlan'))
    targets, source_revision, skipped = source_reader(reader,site,secret)
    additions = []
    for target in targets:
        if target['vlan'] in vlans:
            continue  # Keep the owner's existing VLAN 1042 entry/key and every other entry verbatim.
        if target['name'] in names:
            raise OmadaApiError('An existing PPSK name belongs to another VLAN.')
        preserved = target['vlan'] in PRESERVE_VLANS
        password = target['private_key'] if preserved else None
        if preserved and password in keys:
            raise OmadaApiError('A preserved private password conflicts with an existing PPSK entry.')
        if not preserved:
            for _ in range(100):
                password = keygen()
                validate_password(password)
                if password not in keys and not set(password) <= {'*','\u2022'}:
                    break
            else:
                raise OmadaApiError('Unique PPSK generation exceeded its bounded collision limit.')
        entries.append({'name':target['name'],'psk':password,'vlan':target['vlan']})
        additions.append({'name':target['name'],'vlan':target['vlan'],
                          'password_source':'current protected private key' if preserved else 'independent generated key'})
        names.add(target['name']); keys.add(password); vlans.add(target['vlan'])
    payload = write_payload(before,entries)
    public = {'profile_id':before['id'],'profile_name':PROFILE,'bound_ssids':before['ssid'],
              'existing_entries':[{k:e.get(k) for k in ('name','vlan')} for e in before['ppsk']],
              'additions':additions,'entry_count':len(entries),'private_password_writes':0,
              'preserve_vlans':sorted(PRESERVE_VLANS),'skipped':skipped,
              'profile_revision':digest(before,secret)}
    return SeedPlan(public,before,inventory,payload,source_revision)


def apply(reader, writer_factory, site, secret, plan, *, source_reader=sources,
          on_submit=lambda public: None, sleep=time.sleep, clock=time.monotonic):
    _, revision, _ = source_reader(reader,site,secret)
    if revision != plan.source_revision:
        raise OmadaApiError('Apartment source identities or protected private keys changed; no write was sent.')
    for _ in range(2):
        if (reader.ppsk_profiles(site['siteId']) != plan.inventory
                or reader.ppsk_profile(site['siteId'],plan.before['id']) != plan.before):
            raise OmadaApiError('The PPSK profile changed during preflight; no write was sent.')
    expected = deepcopy(plan.before)
    expected['ppsk'] = deepcopy(plan.payload['ppsk'])
    if clean_entries(plan.payload['ppsk']) == clean_entries(plan.before['ppsk']):
        return {**plan.public,'verified':True,'writes':0}
    # All existing entries and settings must survive even if a caller edits the plan object.
    original_payload = write_payload(plan.before,plan.payload['ppsk'])
    if plan.payload != original_payload or clean_entries(plan.payload['ppsk'][:len(plan.before['ppsk'])]) != clean_entries(plan.before['ppsk']):
        raise OmadaApiError('The prepared payload would alter existing entries/settings; no write was sent.')
    on_submit(plan.public)
    writer = writer_factory()
    try:
        writer._write('POST',f'/openapi/v1/{writer.omadac_id}/sites/{site["siteId"]}/ppsk-profile/{plan.before["id"]}',plan.payload)
    except OmadaTransportError:
        pass
    except OmadaApiError:
        raise WirelessRejected(writer) from None
    deadline, count = clock()+60, 0
    while True:
        try:
            after = reader.ppsk_profile(site['siteId'],plan.before['id'])
            if reader.ppsk_profiles(site['siteId']) != plan.inventory:
                raise OmadaApiError('PPSK profile identities/bindings changed; stop without rollback.')
            if normalize(after) != normalize(expected):
                raise OmadaApiError('The PPSK entry list/settings did not verify; no write was replayed.')
            count += 1
            if count >= 2:
                return {**plan.public,'verified':True,'writes':1}
        except OmadaTransportError:
            count = 0
        if clock() >= deadline:
            raise OmadaApiError('PPSK seeding may have applied but did not verify; no write was replayed.')
        sleep(min(2,deadline-clock()))
