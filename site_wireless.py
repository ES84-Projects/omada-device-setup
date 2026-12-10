"""Site-discovered AP/SSID management with complete override preservation."""
from copy import deepcopy
from dataclasses import dataclass
import hashlib
import hmac
import json
import time

from omada_api import OmadaApiError, OmadaTransportError
from wireless_management import validate_name, validate_password, validate_settings, WirelessValidation, WirelessBusy, WirelessRejected


def mac(value):
    return str(value or '').replace(':', '-').upper()


def record_id(record):
    return str(record.get('ssidId') or record.get('wlanId') or record.get('id') or '')


def override_payload(entries):
    """Translate actual UI flags, preserving every SSID's existing override mode."""
    result = []
    seen = set()
    for entry in entries:
        number = entry.get('index')
        if type(number) is not int or number <= 0 or number in seen:
            raise OmadaApiError('AP override entry IDs are incomplete or ambiguous.')
        seen.add(number)
        if any(type(entry.get(key)) is not bool for key in ('enable', 'vlanEnable', 'ssidEnable')):
            raise OmadaApiError('AP override flags are incomplete.')
        row = {'ssidEntryId': number, 'overrideSsidEnable': entry['enable'],
               'overrideVlanEnable': entry['vlanEnable'], 'ssidEnable': entry['ssidEnable']}
        if entry['enable']:
            row['overrideSsidName'] = validate_name(entry.get('ssid'))
            if entry.get('security') == 3:
                key = validate_password(entry.get('psk'))
                if set(key) <= {'*', '•'}:
                    raise OmadaApiError('An overridden password is masked and cannot be preserved safely.')
                row['overrideSsidPassword'] = key
        if entry['vlanEnable']:
            if entry.get('vlanPoolIds'):
                row['vlanPoolIds'] = entry['vlanPoolIds']
            elif type(entry.get('vlanId')) is int and 1 <= entry['vlanId'] <= 4094:
                row['vlanId'] = entry['vlanId']
            else:
                raise OmadaApiError('An AP VLAN override cannot be preserved safely.')
        result.append(row)
    return sorted(result, key=lambda row: row['ssidEntryId'])


class ReadContext:
    """Request-local inventory/shared WLAN cache; never reused for write preflight."""
    def __init__(self, reader, model, site):
        self.reader, self.model, self.site = reader, model, site
        self.devices = reader.list_site_devices(site['siteId'])
        self.groups = reader.list_wlan_groups(site['siteId'])
        self.records, self.details = {}, {}

    def ssids(self, group):
        if group not in self.records:
            self.records[group] = self.reader.list_ssids(self.site['siteId'], group)
        return self.records[group]

    def detail(self, group, ssid):
        key = group, ssid
        if key not in self.details:
            self.details[key] = self.reader.get_ssid_detail(self.site['siteId'], group, ssid)
        return deepcopy(self.details[key])


@dataclass(repr=False)
class SiteAP:
    site: dict
    device: dict
    raw: dict
    entries: list
    bases: dict

    @property
    def ready(self):
        return self.device.get('status') == 1 and self.device.get('detailStatus') in (14, 15)

    @property
    def management(self):
        return {key: self.raw.get(key) for key in ('mac','site','wlanId','mvlanEnable','mvlanNetworkId','ipSetting','ipv6Setting')}

    def revision(self, ssid, secret):
        data = {'site': self.site['siteId'], 'ap': mac(self.device['mac']), 'ssid': ssid,
                'management': self.management, 'raw': self.raw['ssidOverrides'],
                'effective': self.entries, 'bases': self.bases}
        key = secret.encode() if isinstance(secret, str) else secret
        return hmac.new(key, json.dumps(data, sort_keys=True, separators=(',', ':')).encode(), hashlib.sha256).hexdigest()

    def entry(self, ssid):
        matches = [entry for entry in self.entries if entry.get('ssidId') == ssid]
        if len(matches) != 1:
            raise OmadaApiError('The selected SSID is missing or ambiguous on this AP.')
        return matches[0]

    def effective(self, ssid):
        entry = self.entry(ssid)
        raw = next(row for row in self.raw['ssidOverrides'] if row['index'] == entry['ssidEntryId'])
        name = raw.get('ssid') if raw['enable'] else entry.get('ssidName')
        password = raw.get('psk') if raw['enable'] else entry.get('ssidPassword')
        return name, password, entry.get('ssidEnable')

    def public(self, ssid, secret):
        entry = self.entry(ssid)
        name, password, enabled = self.effective(ssid)
        raw = next(row for row in self.raw['ssidOverrides'] if row['index'] == entry['ssidEntryId'])
        base = self.bases[ssid]
        can_toggle = self.ready
        message = '' if self.ready else 'AP is disconnected or still configuring; settings are read-only.'
        try:
            override_payload(self.raw['ssidOverrides'])
        except OmadaApiError:
            can_toggle = False
            message = 'The complete AP overrides could not be preserved safely; status is read-only.'
        can_edit = can_toggle and base.get('security') == 3
        if can_edit:
            try:
                validate_password(password)
                if set(password) <= {'*', '•'}:
                    can_edit = False
            except OmadaApiError:
                can_edit = False
        if raw['vlanEnable']:
            vlan = str(raw.get('vlanPoolIds') or raw.get('vlanId') or 'VLAN override')
        elif base.get('vlanEnable'):
            vlan = str(base.get('vlanId') or 'VLAN pool')
        else:
            vlan = 'Default / untagged'
        return {'site_id': self.site['siteId'], 'site_name': self.site['name'],
                'ap_mac': mac(self.device['mac']), 'ap_name': self.device.get('name') or mac(self.device['mac']),
                'ap_state': 'Connected' if self.ready else 'Offline / configuring',
                'wlan_id': self.raw['wlanId'], 'ssid_id': ssid, 'entry_id': entry['ssidEntryId'],
                'ssid_name': name or '(unnamed SSID)', 'enabled': int(enabled) if type(enabled) is bool else None,
                'vlan_label': vlan, 'can_toggle': int(can_toggle), 'can_edit': int(can_edit),
                'protected': 0, 'revision': self.revision(ssid, secret),
                'state': 'checked', 'message': message}


def read_site_ap(reader, model, site, ap_mac, *, context=None, require_ready=False):
    context = context or ReadContext(reader, model, site)
    matches = [device for device in context.devices if mac(device.get('mac')) == ap_mac
               and 'ap' in str(device.get('type', '')).casefold()]
    if len(matches) != 1:
        raise OmadaApiError('The selected AP is missing or ambiguous in this site.')
    device = matches[0]
    raw = reader.get_ap_wireless_settings(site['siteId'], ap_mac)
    if mac(raw.get('mac')) != ap_mac or raw.get('site') != site['siteId']:
        raise OmadaApiError('The AP/site identity did not verify.')
    group = str(raw.get('wlanId') or '')
    if len([row for row in context.groups if record_id(row) == group]) != 1:
        raise OmadaApiError('The AP WLAN group is missing or ambiguous.')
    entries = model.ap_wlan_override_entries(reader.get_ap_wlan_override_config(site['siteId'], ap_mac))
    raw_entries = raw.get('ssidOverrides')
    if not isinstance(raw_entries, list) or not entries:
        raise OmadaApiError('The controller did not expose this AP’s SSID entries.')
    ids = [entry.get('ssidEntryId') for entry in entries]
    ssids = [entry.get('ssidId') for entry in entries]
    raw_ids = [entry.get('index') for entry in raw_entries]
    if (any(type(value) is not int or value <= 0 for value in ids)
            or len(set(ids)) != len(ids) or len(set(ssids)) != len(ssids)
            or len(raw_ids) != len(ids) or set(raw_ids) != set(ids)):
        raise OmadaApiError('The AP override list is incomplete or ambiguous.')
    records = context.ssids(group)
    bases = {}
    for entry in entries:
        ssid = entry['ssidId']
        if len([row for row in records if record_id(row) == ssid]) != 1:
            raise OmadaApiError('An AP SSID could not be tied to its WLAN group.')
        row = next(row for row in raw_entries if row['index'] == entry['ssidEntryId'])
        if type(entry.get('ssidEnable')) is not bool or row.get('ssidEnable') != entry['ssidEnable']:
            raise WirelessBusy('The controller’s AP SSID views are still updating.')
        bases[ssid] = context.detail(group, ssid)
    result = SiteAP(site, device, raw, deepcopy(entries), bases)
    if require_ready and not result.ready:
        raise WirelessBusy('Wait until the AP is connected and finished configuring.')
    return result


def apply_site_change(reader, writer_factory, model, binding, revision, secret, *, operation,
                      name='', password='', confirmation='', enabled=None, on_submit=lambda: None,
                      sleep=None, clock=None, profile_password_change=None):
    sleep, clock = sleep or time.sleep, clock or time.monotonic
    if operation == 'settings':
        validate_settings(name, password, confirmation)
        if enabled is not None and type(enabled) is not bool:
            raise WirelessValidation('Enabled must be an explicit boolean when supplied.')
    elif operation != 'toggle' or type(enabled) is not bool:
        raise WirelessValidation('Choose settings or an explicit enabled/disabled state.')
    if not revision or not hmac.compare_digest(str(binding.get('revision') or ''), revision):
        raise OmadaApiError('Reload the current site status before applying changes.')
    sites = [site for site in reader.list_sites() if site.get('siteId') == binding['site_id']]
    if len(sites) != 1:
        raise OmadaApiError('The selected site no longer exists or is ambiguous.')
    site, ssid = sites[0], binding['ssid_id']
    def read():
        ap = read_site_ap(reader, model, site, binding['ap_mac'], require_ready=True)
        if ap.raw['wlanId'] != binding['wlan_id'] or ap.entry(ssid)['ssidEntryId'] != binding['entry_id']:
            raise OmadaApiError('The AP/group/SSID binding changed. Reload the site.')
        return ap
    before = read()
    if not hmac.compare_digest(before.revision(ssid, secret), revision):
        raise OmadaApiError('Wireless settings changed since loading. Reload the site before applying.')
    old_name, old_password, old_enabled = before.effective(ssid)
    if operation == 'settings':
        if not before.public(ssid, secret)['can_edit']:
            raise OmadaApiError('SSID/password editing requires a readable WPA-Personal network.')
        target = name, password or old_password, old_enabled if enabled is None else enabled
    else:
        target = old_name, old_password, enabled
    base = before.bases[ssid]
    inherit_settings = (operation == 'settings' and base.get('security') == 3
                        and target[0] == base.get('name')
                        and target[1] == base.get('pskSetting', {}).get('securityKey'))
    raw_target = next(row for row in before.raw['ssidOverrides'] if row['index'] == binding['entry_id'])
    reset_override = inherit_settings and raw_target['enable']
    if target == (old_name, old_password, old_enabled) and not reset_override:
        return before, 'Wireless settings already match; no configuration write was needed.'
    if (profile_password_change is not None and operation == 'settings'
            and target[0] == base.get('name') and not inherit_settings):
        # Approved password-only path, selected before any mutation. Never retry
        # a rejected AP override using a different resource/endpoint.
        if target[0] != old_name or target[2] != old_enabled:
            raise WirelessValidation('Change the inherited profile password without changing the SSID or Wi-Fi enable state. Save other changes separately.')
        with profile_password_change.window(binding['site_id'], binding['ap_mac']):
            plan = profile_password_change.prepare(binding, revision, password, confirmation)
            return profile_password_change.apply(plan, allow_profile_update=True)
    payload = override_payload(before.raw['ssidOverrides'])
    changed = next(row for row in payload if row['ssidEntryId'] == binding['entry_id'])
    if operation == 'settings':
        if inherit_settings:
            changed['overrideSsidEnable'] = False
            changed.pop('overrideSsidName', None)
            changed.pop('overrideSsidPassword', None)
        else:
            changed.update(overrideSsidEnable=True, overrideSsidName=target[0], overrideSsidPassword=target[1])
        changed['ssidEnable'] = target[2]
    else:
        changed['ssidEnable'] = target[2]
    fresh = read()
    if not hmac.compare_digest(before.revision(ssid, secret), fresh.revision(ssid, secret)):
        raise OmadaApiError('Wireless settings changed during preflight; no write was sent.')
    on_submit()
    writer = None
    try:
        writer = writer_factory()
        writer.patch_ap_wlan_override_config(site['siteId'], binding['ap_mac'], payload)
    except OmadaTransportError:
        pass
    except OmadaApiError:
        raise WirelessRejected(writer) from None
    deadline, consecutive = clock() + 45, 0
    while True:
        try:
            after = read()
            if before.management != after.management or before.bases != after.bases:
                raise OmadaApiError('AP management/shared WLAN settings changed; stop and review.')
            actual = override_payload(after.raw['ssidOverrides'])
            # Check every non-target entry even while the target is applying.
            if [row for row in actual if row['ssidEntryId'] != binding['entry_id']] != [row for row in payload if row['ssidEntryId'] != binding['entry_id']]:
                raise OmadaApiError('Another SSID changed; stop and review before retrying.')
            effective = after.effective(ssid)
            matches = actual == payload and effective == target
            consecutive = consecutive + 1 if matches else 0
            if consecutive >= 2:
                return after, 'Wireless change verified; other SSIDs, WLAN group, VLANs and AP management settings were preserved.'
        except (OmadaTransportError, WirelessBusy):
            consecutive = 0
        remaining = deadline - clock()
        if remaining <= 0:
            raise OmadaApiError('The write may have applied but did not verify. Reload before retrying; no write was replayed.')
        sleep(min(2, remaining))
