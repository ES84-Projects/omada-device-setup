"""Approved single-AP profile key changes, opt-in from the local Wireless route.

The normal wireless path remains AP-only. Callers must explicitly authorize this
separate profile operation and supply the site/active-job maintenance window and
durable customization callback. No passwords are persisted or made public here.
"""
from copy import deepcopy
from dataclasses import dataclass
import hmac
import re
import time

from omada_api import OmadaApiError, OmadaTransportError
from site_wireless import read_site_ap, record_id, mac, override_payload
from wireless_management import WirelessValidation, WirelessBusy, WirelessRejected, validate_settings
from profile_inventory import collect as collect_profile_inventory


BASIC_FIELDS = ('name', 'band', 'autoWanAccess', 'guestNetEnable', 'security', 'oweEnable',
                'broadcast', 'vlanEnable', 'vlanId', 'pskSetting', 'mloEnable', 'pmfMode',
                'enable11r', 'greEnable', 'vlanSetting', 'prohibitWifiShare')
REQUIRED_FIELDS = ('name', 'band', 'broadcast', 'enable11r', 'guestNetEnable', 'mloEnable',
                   'pmfMode', 'security', 'vlanEnable')


def resident_vlan(base):
    value = base.get('vlanId')
    if value is None:
        setting = base.get('vlanSetting') or {}
        if setting.get('mode') == 1:
            value = (setting.get('customConfig') or {}).get('vlanId')
    if base.get('vlanEnable') is not True or type(value) is not int or value in (1, 102, 112) or not 1 < value <= 4094:
        raise WirelessValidation('Profile password editing requires a single non-management resident VLAN.')
    return value


def identity(value):
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', value):
        raise OmadaApiError('Profile resource identity is invalid.')
    return value


def audit_private_profile(reader, model, binding):
    """Fresh complete ownership audit; returns server-only configuration objects."""
    site_id, group_id, ssid_id = (identity(binding[k]) for k in ('site_id', 'wlan_id', 'ssid_id'))
    sites = [s for s in reader.list_sites() if s.get('siteId') == site_id]
    if len(sites) != 1:
        raise OmadaApiError('The selected site is missing or ambiguous.')
    ap = read_site_ap(reader, model, sites[0], binding['ap_mac'], require_ready=True)
    if ap.raw['wlanId'] != group_id or ap.entry(ssid_id)['ssidEntryId'] != binding['entry_id']:
        raise OmadaApiError('The selected AP/profile/SSID binding changed.')
    target = next(e for e in ap.raw['ssidOverrides'] if e['index'] == binding['entry_id'])
    if target['enable'] is not False:
        raise WirelessValidation('An existing AP name/password override requires separate review; this path only edits an inherited profile key.')
    base = ap.bases[ssid_id]
    if base.get('security') != 3 or any(k not in base for k in REQUIRED_FIELDS):
        raise WirelessValidation('The complete WPA-Personal profile settings must be readable.')
    resident_vlan(base)
    psk = base.get('pskSetting')
    if (not isinstance(psk, dict) or type(psk.get('versionPsk')) is not int
            or type(psk.get('encryptionPsk')) is not int or type(psk.get('gikRekeyPskEnable')) is not bool):
        raise WirelessValidation('The profile WPA/encryption/rekey settings are incomplete; no change can be prepared.')
    current_key = psk.get('securityKey')
    validate_settings(base['name'], current_key, current_key)
    if not current_key or set(current_key) <= {'*', '\u2022'}:
        raise WirelessValidation('The current profile key is missing or masked.')
    if ap.effective(ssid_id)[:2] != (base['name'], current_key):
        raise WirelessBusy('The AP/profile effective settings disagree; wait and refresh.')

    groups = reader.list_wlan_groups(site_id)
    selected = [g for g in groups if record_id(g) == group_id]
    if len(selected) != 1 or type(selected[0].get('resource')) is not int or selected[0]['resource'] != 0:
        raise WirelessValidation('Only a locally owned WLAN profile can use this path; template/unknown ownership is blocked.')
    group_ids = [record_id(g) for g in groups]
    if not all(group_ids) or len(group_ids) != len(set(group_ids)):
        raise OmadaApiError('WLAN group inventory is incomplete or ambiguous.')
    membership = {}
    inventory = collect_profile_inventory(reader,site_id,groups)
    for group in groups:
        group_key = record_id(group)
        ids = sorted(record_id(row) for row in inventory['ssids'][group_key])
        if not all(ids) or len(ids) != len(set(ids)):
            raise OmadaApiError('SSID inventory is incomplete or ambiguous.')
        membership[group_key] = ids
    if membership[group_id] != [ssid_id] or any(ssid_id in ids for key, ids in membership.items() if key != group_id):
        raise WirelessValidation('The profile must contain only this SSID and cannot share its SSID with another group.')

    owners = {}
    for device in inventory['devices']:
        if str(device.get('type') or '').casefold() != 'ap':
            continue
        key = mac(device.get('mac'))
        if not re.fullmatch(r'(?:[0-9A-F]{2}-){5}[0-9A-F]{2}', key) or key in owners:
            raise OmadaApiError('AP inventory identity is incomplete or ambiguous.')
        detail = inventory['aps'][key]
        if detail.get('mac') and mac(detail['mac']) != key:
            raise OmadaApiError('An AP detail identity changed.')
        owner_group, _ = model.ap_wlan_group_reference(detail)
        if not owner_group or owner_group not in membership:
            raise OmadaApiError('An AP profile assignment is unreadable; exclusive ownership cannot be proved.')
        owners[key] = owner_group
    if {key for key, group in owners.items() if group == group_id} != {binding['ap_mac']}:
        raise WirelessValidation('This WLAN profile is used by another AP; profile password editing is blocked.')
    return ap, {'owners': owners, 'membership': membership, 'group': deepcopy(selected[0])}


@dataclass(repr=False)
class ProfilePasswordPlan:
    binding: dict
    before: object
    ownership: dict
    password: str
    payload: dict

    def public(self):
        ssid = self.binding['ssid_id']
        return {**{k: self.binding[k] for k in ('site_id', 'ap_mac', 'wlan_id', 'ssid_id', 'entry_id')},
                'operation': 'profile_password', 'ssid_name': self.before.bases[ssid]['name'],
                'vlan': resident_vlan(self.before.bases[ssid]), 'affected_ap_count': 1,
                'enabled': self.before.effective(ssid)[2], 'password_change': True}


class ProfilePasswordChange:
    def __init__(self, reader, writer_factory, model, secret, *, configuration_window,
                 on_submit, sleep=time.sleep, clock=time.monotonic):
        if not callable(configuration_window) or not callable(on_submit):
            raise ValueError('Profile changes require active-job coordination and durable customization hooks.')
        self.reader, self.writer_factory, self.model, self.secret = reader, writer_factory, model, secret
        self.window, self.on_submit, self.sleep, self.clock = configuration_window, on_submit, sleep, clock

    def prepare(self, binding, revision, password, confirmation):
        before, ownership = audit_private_profile(self.reader, self.model, binding)
        ssid = binding['ssid_id']
        if not revision or not hmac.compare_digest(revision, before.revision(ssid, self.secret)):
            raise OmadaApiError('The wireless revision changed; refresh before preparing a profile password change.')
        base = before.bases[ssid]
        validate_settings(base['name'], password, confirmation)
        if not password:
            raise WirelessValidation('Supply a new password for this explicit profile operation.')
        payload = {k: deepcopy(base[k]) for k in BASIC_FIELDS if k in base}
        payload['pskSetting']['securityKey'] = password
        return ProfilePasswordPlan(deepcopy(binding), before, ownership, password, payload)

    def apply(self, plan, *, allow_profile_update=False):
        if allow_profile_update is not True:
            raise WirelessValidation('Profile password changes are not enabled. The AP-only wireless policy remains in force.')
        binding, before, ssid = plan.binding, plan.before, plan.binding['ssid_id']
        with self.window(binding['site_id'], binding['ap_mac']):
            # Two fresh complete ownership/configuration audits, under the shared site gate.
            for _ in range(2):
                fresh, ownership = audit_private_profile(self.reader, self.model, binding)
                if ownership != plan.ownership or not hmac.compare_digest(fresh.revision(ssid, self.secret), before.revision(ssid, self.secret)):
                    raise OmadaApiError('Profile ownership/settings changed during preflight; no write was sent.')
            if plan.password == before.effective(ssid)[1]:
                return before, 'The profile password already matches; no write was needed.'
            expected = deepcopy(before.bases)
            expected[ssid]['pskSetting']['securityKey'] = plan.password
            # Reconstruct the wire object so a modified plan cannot change non-key settings.
            payload = {k: deepcopy(before.bases[ssid][k]) for k in BASIC_FIELDS if k in before.bases[ssid]}
            payload['pskSetting']['securityKey'] = plan.password
            if payload != plan.payload:
                raise OmadaApiError('Prepared profile settings were modified; no write was sent.')
            self.on_submit({**binding, 'profile_vlan': resident_vlan(before.bases[ssid])})
            writer = None
            try:
                writer = self.writer_factory()
                writer._write('PATCH', f'/openapi/v1/{writer.omadac_id}/sites/{binding["site_id"]}/wireless-network/wlans/{binding["wlan_id"]}/ssids/{ssid}/update-basic-config', payload)
            except OmadaTransportError:
                pass  # Reconcile strict read-back; never replay an uncertain mutation.
            except OmadaApiError:
                raise WirelessRejected(writer) from None
            deadline, consecutive = self.clock() + 180, 0
            while True:
                try:
                    after, ownership = audit_private_profile(self.reader, self.model, binding)
                    if ownership != plan.ownership or before.management != after.management:
                        raise OmadaApiError('Profile ownership or AP management changed after submission; stop and review.')
                    if override_payload(before.raw['ssidOverrides']) != override_payload(after.raw['ssidOverrides']):
                        raise OmadaApiError('AP override modes/VLAN/enable settings changed after submission; stop and review.')
                    observed = deepcopy(after.bases)
                    observed[ssid]['pskSetting']['securityKey'] = before.bases[ssid]['pskSetting']['securityKey']
                    if observed != before.bases:
                        raise OmadaApiError('Non-password WLAN profile settings changed; stop and review.')
                    target = (before.effective(ssid)[0], plan.password, before.effective(ssid)[2])
                    consecutive = consecutive + 1 if after.bases == expected and after.effective(ssid) == target else 0
                    if consecutive >= 2:
                        return after, 'Profile key verified twice; the SSID, VLAN, AP enable state and management settings are unchanged.'
                except (OmadaTransportError, WirelessBusy):
                    consecutive = 0
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise OmadaApiError('The profile key may have applied but did not verify; no write was replayed.')
                self.sleep(min(2, remaining))
