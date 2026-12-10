"""Manage one resident SSID on its assigned AP without modifying shared WLANs."""

from copy import deepcopy
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import time

from omada_api import OmadaApiError, OmadaTransportError


class WirelessValidation(OmadaApiError):
    pass


class WirelessBusy(OmadaApiError):
    pass


class WirelessRejected(OmadaApiError):
    """Expose numeric controller diagnostics only, never its potentially secret-bearing text."""
    def __init__(self, client=None):
        response = getattr(client, 'last_response_meta', {})
        error = getattr(client, 'last_api_error_meta', {})
        status = response.get('status_code') if isinstance(response, dict) else None
        code = error.get('error_code') if isinstance(error, dict) else None
        self.http_status = status if type(status) is int and 100 <= status <= 599 else None
        self.error_code = code if type(code) is int else None
        details = []
        if self.http_status is not None:
            details.append(f'HTTP {self.http_status}')
        if self.error_code is not None:
            details.append(f'Omada code {self.error_code}')
        suffix = f' ({", ".join(details)})' if details else ''
        super().__init__(f'The controller rejected the wireless change{suffix}. No write was replayed.')


def validate_name(name):
    if (not isinstance(name, str) or not name.strip() or len(name.encode('utf-8')) > 32
            or any(ord(char) < 32 or ord(char) == 127 for char in name)):
        raise WirelessValidation('SSID must contain 1–32 UTF-8 bytes and no control characters.')
    return name


def validate_password(password):
    if (not isinstance(password, str) or not 8 <= len(password) <= 63
            or any(not 32 <= ord(char) <= 126 for char in password)):
        raise WirelessValidation('Password must contain 8–63 printable ASCII characters.')
    return password


def validate_settings(name, password='', confirmation=''):
    validate_name(name)
    if password or confirmation:
        validate_password(password)
        if password != confirmation:
            raise WirelessValidation('The new passwords do not match.')


def _id(record):
    return str(record.get('id') or record.get('ssidId') or record.get('wlanId') or '')


def _mac(value):
    return str(value or '').replace(':', '-').upper()


@dataclass(repr=False)
class WirelessSnapshot:
    wlan_id: str
    ssid_id: str
    entry_id: int
    name: str
    enabled: bool
    password: str = field(repr=False)
    ssid: dict = field(repr=False)
    entries: list = field(repr=False)
    management: dict = field(repr=False)

    def public(self):
        return {'wlan_id': self.wlan_id, 'ssid_id': self.ssid_id, 'entry_id': self.entry_id,
                'ssid_name': self.name, 'enabled': int(self.enabled)}

    def revision(self, job, secret):
        # A keyed digest detects password/config drift without saving a password
        # or an unkeyed password hash in SQLite, HTML, or browser storage.
        value = {'site': job['site_id'], 'unit': job['unit'], 'ap': job['ap_confirmed_mac'],
                 'switch': job['switch_mac'], 'vlan': job['resident_vlan'],
                 'wlan': self.wlan_id, 'ssid': self.ssid, 'entries': self.entries,
                 'management': self.management}
        key = secret.encode() if isinstance(secret, str) else secret
        return hmac.new(key, json.dumps(value, sort_keys=True, separators=(',', ':')).encode(), hashlib.sha256).hexdigest()


def read_wireless(reader, model, job, binding=None):
    """Resolve stable IDs and inspect only the exact AP's effective resident SSID."""
    model.validate_unit_network(job['resident_vlan'], job['uplink_port'])
    site = str(job.get('site_id') or '')
    ap_mac = _mac(job.get('ap_confirmed_mac'))
    if not site or not ap_mac:
        raise OmadaApiError('A verified site and assigned AP are required for wireless management.')
    sites = [row for row in reader.list_sites()
             if str(row.get('name') or '').casefold() == str(job['site_name']).casefold()]
    if len(sites) != 1 or sites[0].get('siteId') != site:
        raise OmadaApiError('The saved site identity changed. Recheck it before managing wireless.')
    devices = [row for row in reader.list_site_devices(site) if _mac(row.get('mac')) == ap_mac]
    if len(devices) != 1 or 'ap' not in str(devices[0].get('type', '')).casefold():
        raise OmadaApiError('The assigned AP is missing or ambiguous at this site.')
    if devices[0].get('status') != 1 or devices[0].get('detailStatus') not in (14, 15):
        raise WirelessBusy('Wait for the assigned AP to finish adopting/upgrading/configuring.')
    groups = reader.list_wlan_groups(site)
    if binding and binding.get('wlan_id'):
        if binding.get('site_id') != site or _mac(binding.get('ap_mac')) != ap_mac:
            raise OmadaApiError('The saved wireless binding no longer matches this site/AP. Review the assignment.')
        matches = [group for group in groups if _id(group) == binding['wlan_id']]
    else:
        matches = [group for group in groups if group.get('name') == job['unit']]
    if len(matches) != 1 or not _id(matches[0]):
        raise OmadaApiError('The unit WLAN group is missing or ambiguous. Wireless management does not create or move groups.')
    wlan_id = _id(matches[0])
    ap = reader.get_ap_detail(site, ap_mac)
    if model.ap_wlan_group_reference(ap)[0] != wlan_id:
        raise OmadaApiError('The assigned AP is using another WLAN group. No reassignment was attempted.')
    records = reader.list_ssids(site, wlan_id)
    if len(records) != 1 or not _id(records[0]):
        raise OmadaApiError('Wireless management requires exactly one resident SSID in the unit WLAN group.')
    ssid_id = _id(records[0])
    if binding and binding.get('ssid_id') and binding['ssid_id'] != ssid_id:
        raise OmadaApiError('The resident SSID ID changed. Review the WLAN before applying changes.')
    ssid = reader.get_ssid_detail(site, wlan_id, ssid_id)
    if (ssid.get('security') != 3 or ssid.get('vlanEnable') is not True
            or model._ssid_vlan(ssid) != int(job['resident_vlan'])):
        raise OmadaApiError('The resident SSID must retain WPA-Personal security and its assigned resident VLAN.')
    entries = model.ap_wlan_override_entries(reader.get_ap_wlan_override_config(site, ap_mac))
    if len(entries) != 1 or str(entries[0].get('ssidId') or '') != ssid_id:
        raise OmadaApiError('The AP must expose exactly the assigned resident SSID; extra or ambiguous entries require review.')
    entry = entries[0]
    entry_id = entry.get('ssidEntryId')
    if type(entry_id) is not int or entry_id <= 0 or type(entry.get('ssidEnable')) is not bool:
        raise OmadaApiError('The AP SSID entry ID or enabled state is unreadable.')
    if binding and binding.get('entry_id') and binding['entry_id'] != entry_id:
        raise OmadaApiError('The AP SSID entry ID changed. Review the AP before applying changes.')
    # This API's vlanEnable is the AP override flag, not the inherited WLAN's
    # VLAN status. False/omitted vlanId inherits the already-verified global VLAN.
    vlan_override = entry.get('overrideVlanEnable', entry.get('vlanEnable'))
    if (entry.get('security') != 3 or type(vlan_override) is not bool
            or (vlan_override and entry.get('vlanId') != int(job['resident_vlan']))
            or entry.get('vlanPoolIds')):
        raise OmadaApiError('The AP SSID VLAN/security differs from the assigned resident network; no override was applied.')
    name = entry.get('overrideSsidName') if entry.get('overrideSsidEnable') is True else None
    name = name or entry.get('ssidName')
    password = entry.get('overrideSsidPassword') if entry.get('overrideSsidEnable') is True else None
    password = password or entry.get('ssidPassword')
    try:
        validate_name(name)
        validate_password(password)
    except WirelessValidation:
        raise OmadaApiError('The effective AP SSID name/password could not be read safely. No change was submitted.') from None
    if set(password) <= {'*', '•'}:
        raise OmadaApiError('The controller masked the current AP password; it cannot be safely preserved or verified.')
    management = {key: deepcopy(ap.get(key)) for key in
                  ('managementVlan', 'managementVlanEnable', 'managementVlanId', 'ipSetting', 'ipv6Setting')}
    return WirelessSnapshot(wlan_id, ssid_id, entry_id, name, entry['ssidEnable'], password,
                            deepcopy(ssid), deepcopy(entries), management)


def _verify_unrelated(before, after):
    if ((before.wlan_id, before.ssid_id, before.entry_id) != (after.wlan_id, after.ssid_id, after.entry_id)
            or before.ssid != after.ssid or before.management != after.management):
        raise OmadaApiError('WLAN assignment, shared SSID settings, or AP management settings changed. Stop and review before retrying.')
    allowed = {'ssidName', 'ssidPassword', 'ssidEnable', 'overrideSsidEnable',
               'overrideSsidName', 'overrideSsidPassword'}
    original = {key: value for key, value in before.entries[0].items() if key not in allowed}
    current = {key: value for key, value in after.entries[0].items() if key not in allowed}
    if original != current:
        raise OmadaApiError('Unrelated AP SSID settings changed. Stop and review before retrying.')


def apply_wireless_change(reader, writer_factory, model, job, binding, revision, secret,
                          *, operation, name='', password='', confirmation='', enabled=None,
                          on_submit=lambda: None, sleep=None, clock=None):
    """One AP-only PATCH, fresh drift checks, then two verified effective reads."""
    sleep = time.sleep if sleep is None else sleep
    clock = time.monotonic if clock is None else clock
    if operation not in ('settings', 'toggle'):
        raise WirelessValidation('Choose wireless settings or an explicit enabled/disabled state.')
    if operation == 'settings':
        validate_settings(name, password, confirmation)
    elif type(enabled) is not bool:
        raise WirelessValidation('Choose an explicit enabled or disabled state.')
    if not binding or not revision or not hmac.compare_digest(str(binding.get('revision') or ''), revision):
        raise OmadaApiError('Refresh this unit’s wireless status before applying changes.')
    before = read_wireless(reader, model, job, binding)
    if not hmac.compare_digest(before.revision(job, secret), revision):
        raise OmadaApiError('Wireless settings changed since the last status check. Refresh and review before applying.')
    target = (name, password or before.password, before.enabled) if operation == 'settings' else (before.name, before.password, enabled)
    if target == (before.name, before.password, before.enabled):
        return before, 'Wireless settings already match; no configuration write was needed.'
    fresh = read_wireless(reader, model, job, binding)
    if not hmac.compare_digest(before.revision(job, secret), fresh.revision(job, secret)):
        raise OmadaApiError('Wireless settings changed during preflight; no write was sent. Refresh and review.')
    vlan_override = before.entries[0].get('overrideVlanEnable', before.entries[0]['vlanEnable'])
    payload = {'ssidEntryId': before.entry_id, 'overrideSsidEnable': True,
               'overrideSsidName': target[0], 'overrideSsidPassword': target[1],
               'overrideVlanEnable': vlan_override, 'ssidEnable': target[2]}
    if vlan_override:
        payload['vlanId'] = before.entries[0]['vlanId']
    on_submit()  # Mark this unit managed before an uncertain write can occur.
    writer = writer_factory()
    try:
        writer.patch_ap_wlan_override_config(job['site_id'], job['ap_confirmed_mac'], [payload])
    except OmadaTransportError:
        pass  # Reconcile read-back; never replay an uncertain PATCH.
    except OmadaApiError:
        # Controller messages may echo a custom password; do not retain them.
        raise OmadaApiError('Omada rejected the wireless change. Refresh to inspect the current settings; no automatic retry was sent.') from None
    deadline = clock() + 45
    consecutive = 0
    while True:
        try:
            current = read_wireless(reader, model, job, binding)
            _verify_unrelated(before, current)
            consecutive = consecutive + 1 if (current.name, current.password, current.enabled) == target else 0
            if consecutive >= 2:
                return current, 'Wireless settings verified on the assigned AP. Resident VLAN, WLAN group and AP management settings were preserved.'
        except (OmadaTransportError, WirelessBusy):
            consecutive = 0
        remaining = deadline - clock()
        if remaining <= 0:
            raise OmadaApiError('The wireless write may have applied, but read-back did not verify. Refresh before retrying; nothing was automatically resubmitted.')
        sleep(min(2, remaining))
