"""One-off Bayswater name migration. No adoption, VLAN or enable-state changes."""
from copy import deepcopy
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import re
import sqlite3
import time

from omada_api import OmadaApiError, OmadaTransportError
from site_wireless import override_payload, mac
from switch_vlans import index_ports, vlan_state


PREFIXES = {'1': 'B1_4128', '2': 'B2_4140', '3': 'B3_4142', '4': 'B4_4146', '5': 'B5_4144'}
PATTERN = re.compile(r'BLDG-([1-5])_APT-([0-9]+)(_AP|_VLAN)?', re.ASCII)
NEW_PATTERN = re.compile(r'(B[1-5]_[0-9]{4})_APT-([0-9]+)(_AP|_VLAN)?', re.ASCII)
SSID_PATTERN = re.compile(r'(4128|4140|4142|4146|4144)_APT-([0-9]+)', re.ASCII)
SUFFIX = {'switch': '', 'ap': '_AP', 'network': '_VLAN', 'group': '', 'ssid': '', 'override': ''}


def replacement(name, kind):
    """Match complete original names only; never trim or replace substrings."""
    match = PATTERN.fullmatch(str(name or ''))
    if kind in ('ssid', 'override') and not match:
        converted = NEW_PATTERN.fullmatch(str(name or ''))
        if converted and not converted[3] and converted[1] in PREFIXES.values():
            if converted[1] == PREFIXES['2'] and int(converted[2]) == 114:
                return None
            return converted[1].split('_', 1)[1] + '_APT-' + converted[2]
    if not match or (match[3] or '') != SUFFIX[kind]:
        return None
    if match[1] == '2' and int(match[2]) == 114:
        return None
    prefix = PREFIXES[match[1]]
    if kind in ('ssid', 'override'):
        prefix = prefix.split('_', 1)[1]
    return prefix + '_APT-' + match[2] + (match[3] or '')


def excluded_name(name):
    match = PATTERN.fullmatch(str(name or ''))
    if match:
        return match[1] == '2' and int(match[2]) == 114
    match = NEW_PATTERN.fullmatch(str(name or ''))
    if match:
        return match[1] == PREFIXES['2'] and int(match[2]) == 114
    match = SSID_PATTERN.fullmatch(str(name or ''))
    return bool(match and match[1] == '4140' and int(match[2]) == 114)


def unit_aliases(name, kind):
    if kind == 'network':
        name = name.removesuffix('_VLAN')
    elif kind == 'ap':
        name = name.removesuffix('_AP')
    result = {name}
    original = PATTERN.fullmatch(name)
    if original and not original[3]:
        result.add(PREFIXES[original[1]] + '_APT-' + original[2])
    converted = NEW_PATTERN.fullmatch(name)
    if converted and not converted[3] and converted[1] in PREFIXES.values():
        building = next(k for k, v in PREFIXES.items() if v == converted[1])
        result.add('BLDG-' + building + '_APT-' + converted[2])
    return result


def excluded_job(job):
    return excluded_name(job['unit']) or (str(job['building']) in ('2', 'BLDG-2', PREFIXES['2'])
                                         and str(job['apartment']).isdigit() and int(job['apartment']) == 114)


def record_id(row, kind):
    if kind in ('switch', 'ap'):
        value = mac(row.get('mac'))
        if not re.fullmatch(r'(?:[0-9A-F]{2}-){5}[0-9A-F]{2}', value):
            raise OmadaApiError('Device inventory has a missing/invalid MAC.')
        return value
    keys = {'network': ('id', 'networkId'), 'group': ('id', 'wlanId', 'wlanGroupId'),
            'ssid': ('id', 'ssidId')}[kind]
    value = next((str(row[k]) for k in keys if row.get(k)), '')
    if not value:
        raise OmadaApiError('Controller inventory has a missing resource ID.')
    return value


def vlan_number(row):
    value = row.get('vlanId', row.get('vlan'))
    setting = row.get('vlanSetting')
    if value is None and isinstance(setting, dict) and setting.get('mode') == 1:
        value = (setting.get('customConfig') or {}).get('vlanId')
    return value


def single_vlan(row):
    value = vlan_number(row)
    if type(value) is not int or not 1 < value <= 4094 or value in (102, 112):
        raise OmadaApiError('A rename target lacks a single non-management resident VLAN.')
    return value


def without_name(row):
    return {key: value for key, value in row.items() if key != 'name'}


def dump_public(path, value):
    # Callers pass only the explicit public plan/journal, never controller detail.
    path.write_text(json.dumps(value, indent=2, ensure_ascii=True) + '\n', encoding='utf-8')


class BuildingRename:
    def __init__(self, reader, writer_factory, db, *, sleep=time.sleep, clock=time.monotonic):
        self.reader, self.writer_factory, self.db = reader, writer_factory, db
        self.sleep, self.clock = sleep, clock
        self.site = None
        self.writer = None

    def ap_config(self, key):
        raw = deepcopy(self.reader.get_ap_wireless_settings(self.site, key))
        if mac(raw.get('mac')) != key or raw.get('site') != self.site or not raw.get('wlanId'):
            raise OmadaApiError('An AP/site/group identity is unreadable; stopped.')
        if not isinstance(raw.get('ssidOverrides'), list):
            raise OmadaApiError('An AP override list is unavailable; stopped.')
        override_payload(raw['ssidOverrides'])
        payload = self.reader.get_ap_wlan_override_config(self.site, key)
        entries = payload if isinstance(payload, list) else next(
            (payload[k] for k in ('ssidOverrides', 'ssidOverrideList', 'overrideList', 'data', 'list')
             if isinstance(payload, dict) and isinstance(payload.get(k), list)), [])
        ids = [e.get('ssidEntryId') for e in entries]
        if (len(ids) != len(set(ids)) or set(ids) != {e['index'] for e in raw['ssidOverrides']}
                or any(not e.get('ssidId') or not isinstance(e.get('ssidName'), str) for e in entries)):
            raise OmadaApiError('AP effective SSID identity is incomplete or ambiguous.')
        fields = ('ssidId', 'ssidEntryId', 'ssidName', 'ssidPassword', 'ssidEnable', 'security',
                  'overrideVlanEnable', 'vlanEnable', 'vlanId', 'vlanPoolIds')
        raw['_effective'] = sorted([{k: e[k] for k in fields if k in e} for e in entries], key=lambda e: e['ssidEntryId'])
        for entry in raw['_effective']:
            source = next(e for e in raw['ssidOverrides'] if e['index'] == entry['ssidEntryId'])
            if type(entry.get('ssidEnable')) is not bool or source['ssidEnable'] != entry['ssidEnable']:
                raise OmadaApiError('AP SSID enable views disagree; stopped.')
        return raw

    def jobs(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM unit_jobs WHERE site_name='Bayswater'")]

    def assert_idle(self):
        if self.db.execute("SELECT 1 FROM provision_runs WHERE status IN ('queued','running') LIMIT 1").fetchone():
            raise OmadaApiError('Queued/running provisioning blocks this one-off. Drain the queue first.')
        if self.db.execute("SELECT 1 FROM unit_jobs WHERE status IN ('queued','running') LIMIT 1").fetchone():
            raise OmadaApiError('An active saved unit blocks this one-off.')

    def resolve(self):
        sites = [s for s in self.reader.list_sites() if s.get('name') == 'Bayswater']
        if len(sites) != 1 or not sites[0].get('siteId'):
            raise OmadaApiError('Bayswater must resolve to one exact site.')
        site = str(sites[0]['siteId'])
        if any(j.get('site_id') and j['site_id'] != site for j in self.jobs()):
            raise OmadaApiError('Saved Bayswater site identity conflicts with the controller.')
        if self.site and self.site != site:
            raise OmadaApiError('The selected site identity changed.')
        self.site = site
        return site

    def inventory(self):
        site = self.resolve()
        devices = self.reader.list_site_devices(site)
        networks = self.reader.list_lan_networks(site)
        groups = self.reader.list_wlan_groups(site)
        rows, ssids, raws = [], {}, {}
        for device in devices:
            kind = str(device.get('type') or '').lower()
            if kind not in ('switch', 'ap'):
                continue
            rows.append((kind, '', device))
            if kind == 'ap':
                key = record_id(device, 'ap')
                raws[key] = self.ap_config(key)
        rows.extend(('network', '', row) for row in networks)
        for group in groups:
            group_id = record_id(group, 'group')
            rows.append(('group', '', group))
            for ssid in self.reader.list_ssids(site, group_id):
                ssid_id = record_id(ssid, 'ssid')
                detail = self.reader.get_ssid_detail(site, group_id, ssid_id)
                if record_id(detail, 'ssid') != ssid_id:
                    raise OmadaApiError('An SSID detail identity changed.')
                ssids[(group_id, ssid_id)] = detail
                rows.append(('ssid', group_id, detail))
        for raw in raws.values():
            group_ssids = [d for (g, _), d in ssids.items() if g == raw['wlanId']]
            if not group_ssids or {record_id(d, 'ssid') for d in group_ssids} != {e['ssidId'] for e in raw['_effective']}:
                raise OmadaApiError('AP/group SSID inventory is incomplete; scan stopped.')
        return rows, raws, ssids

    def plan(self):
        self.assert_idle()
        rows, raws, ssids = self.inventory()
        jobs = self.jobs()
        protected_jobs = [j for j in jobs if excluded_job(j)]
        protected_macs = {mac(j[k]) for j in protected_jobs for k in ('switch_mac', 'ap_confirmed_mac', 'ap_candidate_mac')
                          if j.get(k)}
        protected_vlans = {j['resident_vlan'] for j in protected_jobs}
        # A manually renamed 114 device is still protected by MAC and WLAN association.
        protected_macs.update(record_id(row, kind) for kind, _, row in rows
                              if kind in ('ap', 'switch') and excluded_name(row.get('name')))
        protected_vlans.update(single_vlan(row) for kind, _, row in rows
                               if kind == 'network' and excluded_name(row.get('name')))
        protected_groups = {raw['wlanId'] for key, raw in raws.items() if key in protected_macs}
        protected_groups.update(record_id(row, kind) for kind, _, row in rows
                                if kind == 'group' and excluded_name(row.get('name')))
        for (group, _), row in ssids.items():
            if excluded_name(row.get('name')):
                protected_groups.add(group)
        actions, skips, seen = [], [], set()
        for kind, parent, row in rows:
            key = record_id(row, kind)
            identity = (kind, parent, key)
            if identity in seen:
                raise OmadaApiError('Duplicate controller resource identity; scan stopped.')
            seen.add(identity)
            old = str(row.get('name') or '')
            new = replacement(old, kind)
            protected = excluded_name(old) or (kind in ('ap', 'switch') and key in protected_macs)
            protected |= kind == 'network' and row.get('vlan') in protected_vlans
            protected |= (kind == 'group' and key in protected_groups) or (kind == 'ssid' and parent in protected_groups)
            reason = 'excluded_customer_114' if protected else 'custom_or_already_converted'
            if new and not protected:
                namespace = 'device' if kind in ('ap', 'switch') else kind
                if any((('device' if k in ('ap', 'switch') else k) == namespace
                        and str(r.get('name') or '').casefold() == new.casefold()) for k, _, r in rows):
                    raise OmadaApiError(f'Target name already exists: {new}. Resolve the collision first.')
                action = {'kind': kind, 'id': key, 'parent': parent, 'old': old, 'new': new}
                if kind in ('ssid', 'network'):
                    action['vlan'] = single_vlan(row)
                if kind == 'ssid' and row.get('vlanEnable') is not True:
                    raise OmadaApiError('A resident SSID target does not have its resident VLAN enabled.')
                if kind == 'network' and (row.get('purpose') != 0 or row.get('vlanType') != 0):
                    raise OmadaApiError('Only standalone resident VLAN network names can be changed.')
                if kind in ('switch', 'ap') and (row.get('status') != 1 or row.get('detailStatus') not in ((14,) if kind == 'switch' else (14, 15))):
                    raise OmadaApiError(f'{old} is not connected and ready; no apply plan was produced.')
                actions.append(action)
            else:
                skips.append({'kind': kind, 'id': key, 'parent': parent, 'name': old, 'reason': reason})
        # Explicit AP name overrides need independent renames; inherited names follow the base SSID.
        for key, raw in raws.items():
            for entry in raw['ssidOverrides']:
                if entry['enable']:
                    old = str(entry.get('ssid') or '')
                    new = replacement(old, 'override')
                    if key in protected_macs or raw['wlanId'] in protected_groups or excluded_name(old):
                        skips.append({'kind': 'override', 'id': key, 'parent': str(entry['index']), 'name': old, 'reason': 'excluded_customer_114'})
                    elif new:
                        actions.append({'kind': 'override', 'id': key, 'parent': str(entry['index']), 'old': old, 'new': new})
                    else:
                        skips.append({'kind': 'override', 'id': key, 'parent': str(entry['index']), 'name': old, 'reason': 'custom_or_already_converted'})
        # Identity checks prevent accidentally renaming a different device/VLAN with a default-looking name.
        for action in actions:
            aliases = unit_aliases(action['old'], action['kind'])
            links = [j for j in jobs if j['unit'] in aliases]
            if len(links) > 1:
                raise OmadaApiError('Duplicate saved unit identity blocks this migration.')
            if links:
                job = links[0]
                if action['kind'] in ('network', 'ssid') and action['vlan'] != job['resident_vlan']:
                    raise OmadaApiError('Resident VLAN does not match the saved unit.')
                field = {'switch': 'switch_mac', 'ap': 'ap_confirmed_mac', 'override': 'ap_confirmed_mac'}.get(action['kind'])
                if field and job.get(field) and mac(job[field]) != action['id']:
                    raise OmadaApiError('Device MAC does not match the saved unit.')
        saved = []
        for job in jobs:
            new = replacement(job['unit'], 'switch')
            linked_to_customer = any(mac(job.get(k)) in protected_macs for k in ('switch_mac', 'ap_confirmed_mac', 'ap_candidate_mac') if job.get(k))
            if not new or excluded_job(job) or linked_to_customer or job['resident_vlan'] in protected_vlans:
                continue
            if any(j['id'] != job['id'] and j['unit'].casefold() == new.casefold() for j in jobs):
                raise OmadaApiError('Converted saved unit name already exists.')
            saved.append({'id': job['id'], 'old': job['unit'], 'new': new})
        destinations = [('device' if a['kind'] in ('switch', 'ap') else a['kind'], a['new'].casefold())
                        for a in actions if a['kind'] != 'override']
        if len(destinations) != len(set(destinations)):
            raise OmadaApiError('Multiple resources would receive the same name; resolve the ambiguity first.')
        guards = []
        for job in jobs:
            key = mac(job.get('ap_confirmed_mac'))
            if key not in raws or key in protected_macs or excluded_job(job):
                continue
            raw = raws[key]
            relevant = (any(j['id'] == job['id'] for j in saved)
                        or any((a['kind'] == 'ssid' and a['parent'] == raw['wlanId'])
                               or (a['kind'] == 'group' and a['id'] == raw['wlanId'])
                               or (a['kind'] == 'override' and a['id'] == key) for a in actions))
            if not relevant:
                continue
            if sum(mac(j.get('ap_confirmed_mac')) == key for j in jobs) != 1:
                raise OmadaApiError('Conflicting saved AP assignments block migration.')
            resident = [entry for entry in raw['_effective']
                        if vlan_number(ssids[(raw['wlanId'], entry['ssidId'])]) == job['resident_vlan']]
            binding = self.db.execute('SELECT * FROM unit_wireless WHERE job_id=?', (job['id'],)).fetchone()
            if binding and binding['ssid_id']:
                resident = [entry for entry in resident if entry['ssidId'] == binding['ssid_id']]
            elif len(resident) > 1:
                resident = [entry for entry in resident
                            if ssids[(raw['wlanId'], entry['ssidId'])].get('name') in
                            (job['unit'], replacement(job['unit'], 'switch'), replacement(job['unit'], 'ssid'))]
            if len(resident) != 1:
                raise OmadaApiError('The saved unit resident SSID is ambiguous; migration blocked.')
            entry = resident[0]
            guards.append({'job_id': job['id'], 'site_id': self.site, 'ap_mac': key, 'wlan_id': raw['wlanId'],
                           'ssid_id': entry['ssidId'], 'entry_id': entry['ssidEntryId'],
                           'ssid_name': entry['ssidName'], 'enabled': entry['ssidEnable']})
        order = {'network': 0, 'group': 1, 'ssid': 2, 'override': 3, 'switch': 4, 'ap': 5}
        return {'version': 1, 'site_name': 'Bayswater', 'site_id': self.site, 'prefixes': PREFIXES,
                'excluded_unit': 'BLDG-2_APT-114',
                'actions': sorted(actions, key=lambda a: (order[a['kind']], a['id'], a['parent'])),
                'wireless_guards': sorted(guards, key=lambda a: a['job_id']),
                'saved_units': sorted(saved, key=lambda a: a['id']),
                'skips': sorted(skips, key=lambda a: (a['kind'], a['id'], a['parent']))}

    def device(self, action, *, require_ready=True):
        matches = [d for d in self.reader.list_site_devices(self.site) if mac(d.get('mac')) == action['id']]
        if len(matches) != 1 or matches[0].get('type') != action['kind']:
            raise OmadaApiError('Device identity changed; stopped.')
        row = matches[0]
        if require_ready and not self.ready(action, row):
            raise OmadaApiError('Device is not ready; stopped.')
        fields = ('mac', 'type', 'name', 'status', 'detailStatus', 'subtype', 'model', 'site', 'siteId', 'firmwareVersion')
        return {k: row[k] for k in fields if k in row}

    @staticmethod
    def ready(action, row):
        return row.get('status') == 1 and row.get('detailStatus') in ((14,) if action['kind'] == 'switch' else (14, 15))

    def read(self, a, *, require_ready=True):
        kind = a['kind']
        if kind in ('switch', 'ap'):
            return self.device(a, require_ready=require_ready)
        if kind == 'network':
            row = self.reader.get_lan_network_detail(self.site, a['id'])
            if record_id(row, kind) != a['id'] or single_vlan(row) != a['vlan']:
                raise OmadaApiError('LAN identity/VLAN changed; stopped.')
            return row
        if kind == 'ssid':
            row = self.reader.get_ssid_detail(self.site, a['parent'], a['id'])
            if record_id(row, kind) != a['id'] or single_vlan(row) != a['vlan']:
                raise OmadaApiError('SSID identity/VLAN changed; stopped.')
            return row
        if kind == 'group':
            rows = [g for g in self.reader.list_wlan_groups(self.site) if record_id(g, kind) == a['id']]
            if len(rows) != 1:
                raise OmadaApiError('WLAN group identity changed; stopped.')
            return rows[0]
        return self.ap_config(a['id'])

    def name(self, a, row):
        if a['kind'] != 'override':
            return row.get('name')
        entries = [e for e in row['ssidOverrides'] if str(e.get('index')) == a['parent']]
        if len(entries) != 1 or entries[0].get('enable') is not True:
            raise OmadaApiError('AP override identity/mode changed.')
        return entries[0].get('ssid')

    def ports(self, switch):
        rows = index_ports(self.reader.get_switch_port_configuration(self.site, switch))
        if set(rows) != set(range(1, 9)):
            raise OmadaApiError('All eight switch ports must be readable.')
        return {number: vlan_state(row) for number, row in rows.items()}

    def check_destination(self, a):
        kind = a['kind']
        if kind == 'override':
            return
        if kind in ('switch', 'ap'):
            rows = [(d, 'switch' if d.get('type') == 'switch' else 'ap')
                    for d in self.reader.list_site_devices(self.site) if d.get('type') in ('switch', 'ap')]
        elif kind == 'network':
            rows = [(d, kind) for d in self.reader.list_lan_networks(self.site)]
        elif kind == 'group':
            rows = [(d, kind) for d in self.reader.list_wlan_groups(self.site)]
        else:
            # Deliberately bypass the app's site-wide SSID TTL cache for write preflight.
            rows = [(d, kind) for group in self.reader.list_wlan_groups(self.site)
                    for d in self.reader.list_ssids(self.site, record_id(group, 'group'))]
        if any(str(row.get('name') or '').casefold() == a['new'].casefold() and record_id(row, row_kind) != a['id']
               for row, row_kind in rows):
            raise OmadaApiError('Target name became occupied during preflight; stopped before write.')

    def write(self, a, before):
        kind = a['kind']
        writer = self.writer
        if kind in ('switch', 'ap'):
            agile = str(before.get('subtype') or '').lower() == 'es' or str(before.get('model') or '').upper().startswith(('ES', 'IES'))
            writer.rename_device(self.site, a['id'], a['new'], kind=kind, agile=agile)
        elif kind == 'group':
            writer._write('PATCH', f'/openapi/v1/{writer.omadac_id}/sites/{self.site}/wireless-network/wlans/{a["id"]}', {'name': a['new']})
        elif kind == 'ssid':
            fields = ('name', 'band', 'autoWanAccess', 'guestNetEnable', 'security', 'oweEnable', 'broadcast',
                      'vlanEnable', 'vlanId', 'pskSetting', 'entSetting', 'ppskSetting', 'mloEnable', 'pmfMode',
                      'enable11r', 'greEnable', 'vlanSetting', 'prohibitWifiShare')
            required = ('band', 'broadcast', 'enable11r', 'guestNetEnable', 'mloEnable', 'pmfMode', 'security', 'vlanEnable')
            if any(k not in before for k in required) or before.get('security') != 3:
                raise OmadaApiError('SSID basic settings are incomplete or not WPA-Personal; stopped.')
            psk = before.get('pskSetting', {}).get('securityKey')
            if not isinstance(psk, str) or len(psk) < 8 or set(psk) <= {'*', '\u2022'}:
                raise OmadaApiError('SSID key is unavailable/masked; cannot preserve it safely.')
            payload = {k: deepcopy(before[k]) for k in fields if k in before}
            payload['name'] = a['new']
            writer._write('PATCH', f'/openapi/v1/{writer.omadac_id}/sites/{self.site}/wireless-network/wlans/{a["parent"]}/ssids/{a["id"]}/update-basic-config', payload)
        elif kind == 'override':
            payload = override_payload(before['ssidOverrides'])
            target = next(e for e in payload if str(e['ssidEntryId']) == a['parent'])
            target['overrideSsidName'] = a['new']
            writer.patch_ap_wlan_override_config(self.site, a['id'], payload)
        else:
            self.write_network(a, before)

    def write_network(self, a, before):
        # Existing staged modify contract: single standalone VLAN, copied settings, no selected bindings.
        if before.get('purpose') != 0 or before.get('vlanType') != 0 or type(before.get('deviceType')) is not int or type(before.get('igmpSnoopEnable')) is not bool:
            raise OmadaApiError('LAN detail is incomplete; no network change was sent.')
        fields = ('deviceType', 'igmpSnoopEnable', 'vlanType', 'vlans', 'vlan', 'gatewaySubnet', 'domain',
                  'mldSnoopEnable', 'dhcpL2RelayEnable', 'dhcpGuard', 'dhcpv6Guard', 'arpDetectionEnable',
                  'isolation', 'qosQueueEnable', 'queueId', 'deviceMac', 'stackId', 'ip', 'mode', 'vrfId',
                  'dhcpServer', 'dhcpRelay', 'subnetOverrideEnable', 'dhcpSettings')
        lan = {k: deepcopy(before[k]) for k in fields if k in before and before[k] is not None}
        for field in ('lanNetworkIpv6Config', 'lanNeworkIpv6Config'):
            if field in before:
                lan['lanNetworkIpv6Config'] = deepcopy(before[field])
        lan['name'] = a['new']
        result = self.writer.check_lan_network(self.site, a['id'], {'lanNetwork': lan, 'deviceConfig': {}}).get('result')
        if not isinstance(result, dict) or not isinstance(result.get('lanNetwork'), dict) or not isinstance(result.get('deviceConfig'), dict):
            raise OmadaApiError('LAN staged check is incomplete; confirmation blocked.')
        checked, config = result['lanNetwork'], result['deviceConfig']
        if (type(result.get('totalAffectedDeviceNum')) is not int or result['totalAffectedDeviceNum'] != 0
                or result.get('networkSegmentChanged') is not False
                or result.get('affectedDeviceList') != [] or result.get('affectedStackList') != []
                or any(config.values())):
            raise OmadaApiError('LAN staged check reports possible device impact; confirmation blocked.')
        if any(checked.get(k) != v for k, v in lan.items()):
            raise OmadaApiError('LAN staged check changed requested settings; confirmation blocked.')
        if any(k not in ('portIsolationEnable', 'flowControlEnable', 'deviceList', 'tagIds', 'internetPorts') for k in config):
            raise OmadaApiError('LAN staged check has unknown device bindings; confirmation blocked.')
        if self.read(a) != before:
            raise OmadaApiError('LAN drifted during staged check; confirmation blocked.')
        self.check_destination(a)
        self.writer.confirm_lan_network(self.site, a['id'], {'lanNetwork': {k: checked[k] for k in lan}, 'deviceConfig': config})

    def apply(self, plan, journal_path):
        # Caller holds both the shared site gate and a SQLite IMMEDIATE transaction.
        fresh = self.plan()
        if fresh != plan:
            raise OmadaApiError('The live/saved plan changed. Generate and review a fresh preview.')
        journal = {'site_id': self.site, 'started_at': datetime.now(timezone.utc).isoformat(), 'actions': [], 'saved_units': 'pending'}
        dump_public(journal_path, journal)
        # Commit durable preservation markers before any uncertain controller mutation.
        # The short transaction boundary may permit a new queue claim; recheck immediately.
        for guard in plan['wireless_guards']:
            fields = {**guard, 'managed': 1, 'revision': '', 'state': 'needs_review',
                      'message': 'Building rename maintenance; refresh current wireless status before provisioning.'}
            columns = ','.join(fields)
            updates = ','.join(k + '=excluded.' + k for k in fields if k != 'job_id')
            self.db.execute(f'INSERT INTO unit_wireless({columns}) VALUES({",".join("?" for _ in fields)}) '
                            f'ON CONFLICT(job_id) DO UPDATE SET {updates}', tuple(fields.values()))
        self.db.commit()
        self.db.execute('BEGIN IMMEDIATE')
        self.assert_idle()
        if self.plan() != plan:
            raise OmadaApiError('Plan changed while saving wireless preservation guards; no controller write sent.')
        journal['wireless_preservation_guards'] = 'saved'
        dump_public(journal_path, journal)
        self.writer = self.writer_factory()
        final_ports = {}
        if any(a['kind'] == 'network' for a in plan['actions']):
            # One site baseline, then audit every switch carrying each renamed network.
            # The staged check separately rejects all device/port impact and candidates.
            final_ports = {mac(d.get('mac')): self.ports(mac(d.get('mac')))
                           for d in self.reader.list_site_devices(self.site) if d.get('type') == 'switch'}
        for a in plan['actions']:
            self.assert_idle()
            before = deepcopy(self.read(a))
            if self.name(a, before) != a['old']:
                raise OmadaApiError('A name changed since preview; stopped before write.')
            expected = deepcopy(before)
            if a['kind'] == 'override':
                next(e for e in expected['ssidOverrides'] if str(e['index']) == a['parent'])['ssid'] = a['new']
                next(e for e in expected['_effective'] if str(e['ssidEntryId']) == a['parent'])['ssidName'] = a['new']
            else:
                expected['name'] = a['new']
            # VLAN read-back on every affected switch, including uplink native/untagged 102.
            switch_macs = [a['id']] if a['kind'] == 'switch' else []
            if a['kind'] == 'network':
                switch_macs = [key for key, ports in final_ports.items()
                               if any(a['id'] == p[1] or a['id'] in p[2] or a['id'] in p[3] for p in ports.values())]
                owners = [mac(j.get('switch_mac')) for j in self.jobs() if j['resident_vlan'] == a['vlan'] and j.get('switch_mac')]
                switch_macs = sorted(set(switch_macs + owners))
            ports = {key: self.ports(key) for key in switch_macs}
            for key, value in ports.items():
                if key in final_ports and final_ports[key] != value:
                    raise OmadaApiError('Previously audited switch VLANs drifted; stopped.')
                final_ports[key] = value
            ap_before = self.ap_snapshots(a)
            if a['kind'] == 'switch':
                self.sleep(10)
            if self.read(a) != before or ports != {key: self.ports(key) for key in switch_macs} or self.ap_snapshots(a) != ap_before:
                raise OmadaApiError('Configuration drifted during preflight; stopped before write.')
            self.check_destination(a)
            status = {**a, 'state': 'submitted_unverified'}
            journal['actions'].append(status)
            dump_public(journal_path, journal)
            try:
                self.write(a, before)
            except OmadaTransportError:
                # Strict reads below can reconcile success; never replay a lost mutation.
                pass
            deadline, consecutive = self.clock() + 60, 0
            while True:
                after = self.read(a, require_ready=False)
                if ports != {key: self.ports(key) for key in switch_macs}:
                    raise OmadaApiError('Switch VLAN state changed; stopped after partial progress.')
                aps_match = self.verify_aps(a, ap_before)
                if a['kind'] in ('switch', 'ap'):
                    # Inventory contains counters/status timestamps; configuration is audited separately.
                    matches = self.name(a, after) == a['new'] and self.ready(a, after)
                else:
                    matches = after == expected
                    if without_name(after) != without_name(expected) and a['kind'] != 'override':
                        raise OmadaApiError('Non-name resource settings changed; stopped after partial progress.')
                consecutive = consecutive + 1 if matches and aps_match else 0
                if consecutive >= 2:
                    break
                if self.clock() >= deadline:
                    raise OmadaApiError('Name submission did not verify twice; inspect the journal before retrying.')
                self.sleep(2)
            status['state'] = 'verified'
            dump_public(journal_path, journal)
        if final_ports != {key: self.ports(key) for key in final_ports}:
            raise OmadaApiError('Final all-port VLAN verification failed; metadata was not updated.')
        for a in plan['actions']:
            if self.name(a, self.read(a)) != a['new']:
                raise OmadaApiError('Final name verification failed; metadata was not updated.')
        self.update_saved(plan['saved_units'], plan['wireless_guards'])
        journal['saved_units'] = 'updated'
        return journal

    def ap_snapshots(self, a, *, require_ready=True):
        kind = a['kind']
        if kind not in ('group', 'ssid', 'override', 'ap'):
            return {}
        group = a['id'] if kind == 'group' else a['parent'] if kind == 'ssid' else None
        result = {}
        for d in self.reader.list_site_devices(self.site):
            if d.get('type') != 'ap':
                continue
            key = mac(d.get('mac'))
            if group is None and key != a['id']:
                continue
            raw = self.ap_config(key)
            if group is not None and raw.get('wlanId') != group:
                continue
            if require_ready and (d.get('status') != 1 or d.get('detailStatus') not in (14, 15)):
                raise OmadaApiError('An affected AP is not ready; stopped.')
            if mac(raw.get('mac')) != key or raw.get('site') != self.site:
                raise OmadaApiError('Affected AP identity changed.')
            result[key] = raw
        if group is None and len(result) != 1:
            raise OmadaApiError('Affected AP is missing.')
        return result

    def verify_aps(self, a, before):
        after = self.ap_snapshots(a, require_ready=False)
        expected = deepcopy(before)
        if a['kind'] == 'override':
            target = next(e for e in expected[a['id']]['ssidOverrides'] if str(e['index']) == a['parent'])
            target['ssid'] = a['new']
            next(e for e in expected[a['id']]['_effective'] if str(e['ssidEntryId']) == a['parent'])['ssidName'] = a['new']
        elif a['kind'] == 'ssid':
            for key, raw in expected.items():
                for entry in raw['_effective']:
                    source = next(e for e in raw['ssidOverrides'] if e['index'] == entry['ssidEntryId'])
                    if entry['ssidId'] == a['id'] and source['enable'] is False:
                        entry['ssidName'] = a['new']
                        # The unused raw name may either follow inheritance or remain stored.
                        actual = next(e for e in after[key]['ssidOverrides'] if e['index'] == source['index'])
                        if actual.get('ssid') in (source.get('ssid'), a['new']):
                            source['ssid'] = actual.get('ssid')
        if after != expected:
            # Allow propagation of the target name while rejecting other configuration drift.
            pending = deepcopy(expected)
            if a['kind'] == 'override':
                next(e for e in pending[a['id']]['ssidOverrides'] if str(e['index']) == a['parent'])['ssid'] = a['old']
                next(e for e in pending[a['id']]['_effective'] if str(e['ssidEntryId']) == a['parent'])['ssidName'] = a['old']
            elif a['kind'] == 'ssid':
                for raw in pending.values():
                    for entry in raw['_effective']:
                        source = next(e for e in raw['ssidOverrides'] if e['index'] == entry['ssidEntryId'])
                        if entry['ssidId'] == a['id'] and source['enable'] is False:
                            entry['ssidName'] = a['old']
            if after != pending:
                raise OmadaApiError('AP overrides or management settings changed; stopped for review.')
            return False
        devices = self.reader.list_site_devices(self.site) if before else []
        return all(any(mac(d.get('mac')) == key and self.ready({'kind': 'ap'}, d) for d in devices) for key in before)

    def update_saved(self, units, guards):
        for change in units:
            row = self.db.execute('SELECT * FROM unit_jobs WHERE id=?', (change['id'],)).fetchone()
            if not row or row['unit'] != change['old'] or excluded_job(dict(row)):
                raise OmadaApiError('Saved unit identity changed; metadata update blocked.')
            updates = {'unit': change['new'], 'review_summary': '', 'reviewed_at': ''}
            for column, kind in (('switch_name', 'switch'), ('ap_name', 'ap'), ('ap_candidate_name', 'ap')):
                if row[column] == change['old'] + SUFFIX[kind]:
                    updates[column] = change['new'] + SUFFIX[kind]
            old_prefix = change['old'].split('_APT-')[0]
            if str(row['building']) in (old_prefix, old_prefix.removeprefix('BLDG-')):
                updates['building'] = change['new'].split('_APT-')[0]
            self.db.execute('UPDATE unit_jobs SET ' + ','.join(k + '=?' for k in updates) + ' WHERE id=?', (*updates.values(), change['id']))
        for guard in guards:
            raw = self.ap_config(guard['ap_mac'])
            entries = [e for e in raw['_effective'] if e['ssidId'] == guard['ssid_id'] and e['ssidEntryId'] == guard['entry_id']]
            if raw['wlanId'] != guard['wlan_id'] or len(entries) != 1 or entries[0]['ssidEnable'] != guard['enabled']:
                raise OmadaApiError('Final resident wireless binding/enable state changed; metadata update blocked.')
            self.db.execute("UPDATE unit_wireless SET ssid_name=?,revision='',state='needs_review',message='Names migrated; reload current wireless status.' WHERE job_id=?",
                            (entries[0]['ssidName'], guard['job_id']))
        self.db.execute("UPDATE site_wireless SET revision='',can_edit=0,can_toggle=0,state='needs_review',message='Names migrated; reload current site status.' WHERE site_id=?", (self.site,))


@contextmanager
def connect_database(path, *, writable=False):
    db = sqlite3.connect(path.resolve().as_uri() + ('?mode=rw' if writable else '?mode=ro'), uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        yield db
    finally:
        if db.in_transaction:
            db.rollback()
        db.close()
