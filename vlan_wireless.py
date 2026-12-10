"""One-off site/VLAN lookup; resolve site names to stable IDs before use.

Write callers must supply a configuration window which excludes provisioning
and an on_submit callback which durably preserves known-unit customizations.
"""
import re

from omada_api import OmadaApiError, OmadaClient
from site_wireless import ReadContext, read_site_ap, apply_site_change, mac
from wireless_management import WirelessValidation


class LookupModel:
    @staticmethod
    def ap_wlan_override_entries(payload):
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ('ssidOverrides', 'ssidOverrideList', 'overrideList', 'data', 'list'):
                if isinstance(payload.get(key), list):
                    return payload[key]
        raise OmadaApiError('AP override entries are unavailable.')


class VlanOmadaReader(OmadaClient):
    """Require complete inventory for one-off VLAN uniqueness checks."""
    def _get_pages(self, path):
        items, previous, expected = [], None, None
        for page in range(1, 101):
            payload = self._request('GET', f'{self.base_url}{path}', token=self._access_token(),
                                    params={'page': page, 'pageSize': 100})
            result = payload.get('result')
            if not isinstance(result, dict) or not isinstance(result.get('data'), list):
                raise OmadaApiError('Inventory is unreadable; lookup is incomplete.')
            rows, total = result['data'], result.get('totalRows')
            if any(not isinstance(row, dict) for row in rows) or type(total) is not int or total < 0:
                raise OmadaApiError('Inventory completeness could not be verified.')
            if expected is not None and total != expected:
                raise OmadaApiError('Inventory changed while paging; repeat the lookup.')
            expected = total
            if rows and rows == previous:
                raise OmadaApiError('Inventory paging did not advance.')
            items.extend(rows)
            if len(items) == total:
                return items
            if not rows or len(items) > total:
                raise OmadaApiError('Inventory ended before its reported count.')
            previous = rows
        raise OmadaApiError('Inventory exceeds the bounded lookup page limit.')


def resident_vlan(value):
    if type(value) is not int or not 1 <= value <= 4094 or value in (1, 102, 112):
        raise WirelessValidation('Use an integer resident VLAN from 2 to 4094, excluding 102 and 112.')
    return value


def vlan_values(record):
    """Parse actual numeric VLANs, refusing unknown pool IDs and malformed data."""
    if record.get('vlanEnable') is False:
        return set()
    if record.get('vlanEnable') is not True:
        raise OmadaApiError('Effective VLAN inheritance is unavailable; lookup is incomplete.')
    pool = record.get('vlanPoolIds')
    value = pool if pool else record.get('vlanId')
    values = value if isinstance(value, list) else str(value).split(',')
    result = set()
    for item in values:
        if type(item) not in (int, str) or not re.fullmatch(r'[0-9]{1,4}', str(item)):
            raise OmadaApiError('An active VLAN/pool cannot be resolved to numeric VLANs; lookup is incomplete.')
        number = int(item)
        if not 1 <= number <= 4094:
            raise OmadaApiError('An active VLAN is outside the supported range.')
        result.add(number)
    if not result:
        raise OmadaApiError('An active VLAN/pool is empty; lookup is incomplete.')
    return result


def effective_vlans(ap, ssid):
    entry = ap.entry(ssid)
    raw = next(row for row in ap.raw['ssidOverrides'] if row['index'] == entry['ssidEntryId'])
    if type(raw.get('vlanEnable')) is not bool:
        raise OmadaApiError('AP VLAN override flags are unavailable.')
    return vlan_values(raw if raw['vlanEnable'] else ap.bases[ssid])


class VlanWireless:
    def __init__(self, reader, writer_factory, secret, *, configuration_window=None,
                 on_submit=None, on_verified=None, sleep=None, clock=None):
        if not secret:
            raise ValueError('A server-side revision key is required.')
        self.reader, self.writer_factory, self.secret = reader, writer_factory, secret
        self.configuration_window = configuration_window
        self.on_submit, self.on_verified = on_submit, on_verified
        self.sleep, self.clock = sleep, clock

    def resolve_site(self, site_id='', *, site_name=''):
        if not isinstance(site_id, str) or not isinstance(site_name, str) or not (site_id or site_name):
            raise WirelessValidation('Supply an Omada site ID or exact site name.')
        inventory = self.reader.list_sites()
        sites = [row for row in inventory if (row.get('siteId') == site_id if site_id else row.get('name') == site_name)]
        if len(sites) != 1 or not isinstance(sites[0].get('siteId'), str) or not sites[0]['siteId']:
            raise OmadaApiError('The selected site is missing or ambiguous.')
        site = sites[0]
        if site_name and site.get('name') != site_name:
            raise OmadaApiError('The site name and site ID do not refer to the same site.')
        if len([row for row in inventory if row.get('siteId') == site['siteId']]) != 1:
            raise OmadaApiError('The resolved site ID is ambiguous.')
        return site

    def lookup(self, site_id, vlan, *, site_name='', ap_mac='', ssid_id=''):
        resident_vlan(vlan)
        site = self.resolve_site(site_id, site_name=site_name)
        site_id = site['siteId']
        if ap_mac and not re.fullmatch(r'(?:[0-9A-F]{2}-){5}[0-9A-F]{2}', mac(ap_mac)):
            raise WirelessValidation('Invalid AP MAC selector.')
        context = ReadContext(self.reader, LookupModel, site)
        devices = [row for row in context.devices if 'ap' in str(row.get('type', '')).casefold()]
        identities = [mac(row.get('mac')) for row in devices]
        if any(not re.fullmatch(r'(?:[0-9A-F]{2}-){5}[0-9A-F]{2}', value) for value in identities) or len(set(identities)) != len(identities):
            raise OmadaApiError('AP inventory identity is incomplete or ambiguous.')
        matches = []
        for device in devices:
            if ap_mac and mac(device['mac']) != mac(ap_mac):
                continue
            # Any unreadable AP within the selected scope invalidates uniqueness.
            ap = read_site_ap(self.reader, LookupModel, site, mac(device['mac']), context=context)
            for ssid in ap.bases:
                if ssid_id and ssid != ssid_id:
                    continue
                values = effective_vlans(ap, ssid)
                if vlan in values:
                    public = ap.public(ssid, self.secret)
                    public['vlan'] = vlan
                    public['exact_vlan'] = values == {vlan}
                    if not public['exact_vlan']:
                        public.update(can_toggle=0, can_edit=0, message='A multi-VLAN pool is not a unique resident VLAN.')
                    matches.append(public)
        status = 'not_found' if not matches else 'resolved' if len(matches) == 1 and matches[0]['exact_vlan'] else 'ambiguous'
        return {'status': status, 'site_id': site_id, 'site_name': site['name'],
                'vlan': vlan, 'matches': matches}

    def apply(self, site_id, vlan, target, *, site_name='', enabled=None, name=None, password=None,
              _lookup_scope=None):
        resident_vlan(vlan)
        requested_id = site_id
        if site_name:
            site_id = self.resolve_site(site_id, site_name=site_name)['siteId']
        if not isinstance(target, dict) or target.get('site_id') != site_id or target.get('vlan') != vlan:
            raise WirelessValidation('Use the target returned by lookup for this site and VLAN.')
        if enabled is not None and type(enabled) is not bool:
            raise WirelessValidation('Enabled must be true or false.')
        if name is None and password is None and enabled is None:
            raise WirelessValidation('Supply enabled, SSID name, or a new password.')
        if password is not None and not password:
            raise WirelessValidation('Omit password to retain it; an empty replacement is invalid.')
        if self.configuration_window is None or self.on_submit is None or self.on_verified is None:
            raise OmadaApiError('Write coordination and customization persistence hooks are required.')
        with self.configuration_window(site_id, target['ap_mac']):
            if site_name and self.resolve_site(requested_id, site_name=site_name)['siteId'] != site_id:
                raise OmadaApiError('The site name now resolves to another site; perform a new lookup.')
            scope = _lookup_scope if _lookup_scope is not None else {'ap_mac': target['ap_mac'], 'ssid_id': target['ssid_id']}
            current = self.lookup(site_id, vlan, **scope)
            if current['status'] != 'resolved':
                raise OmadaApiError('The selected AP/SSID no longer has this unique effective VLAN.')
            binding = current['matches'][0]
            identity = ('site_id', 'ap_mac', 'wlan_id', 'ssid_id', 'entry_id', 'revision')
            if any(binding[key] != target.get(key) for key in identity):
                raise OmadaApiError('Wireless identity or configuration changed; perform a new lookup.')
            settings = name is not None or password is not None
            ap, message = apply_site_change(
                self.reader, self.writer_factory, LookupModel, binding, target['revision'], self.secret,
                operation='settings' if settings else 'toggle',
                name=binding['ssid_name'] if name is None else name,
                password='' if password is None else password,
                confirmation='' if password is None else password, enabled=enabled,
                on_submit=lambda: self.on_submit(binding), sleep=self.sleep, clock=self.clock)
            public = ap.public(binding['ssid_id'], self.secret)
            public.update(vlan=vlan, exact_vlan=True)
            # Also persist deliberate no-op selections so future provisioning preserves them.
            if self.on_verified:
                self.on_verified(public)
            return {'status': 'verified', 'target': public, 'message': message}

    def configure(self, site_id, vlan, *, site_name='', enabled=None, name=None, password=None,
                  ap_mac='', ssid_id='', authorize_target=None):
        """Signup operation: resolve, select one target, apply and verify without a human pause."""
        lookup = self.lookup(site_id, vlan, site_name=site_name, ap_mac=ap_mac, ssid_id=ssid_id)
        if lookup['status'] != 'resolved':
            raise OmadaApiError('Wireless target is missing or ambiguous; operator attention is required.')
        target = lookup['matches'][0]
        if authorize_target:
            authorize_target(target)
        return self.apply(target['site_id'], vlan, target, site_name=site_name,
                          enabled=enabled, name=name, password=password,
                          _lookup_scope={'ap_mac': ap_mac, 'ssid_id': ssid_id})
