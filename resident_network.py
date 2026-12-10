"""Create missing resident VLAN networks without renaming or rebinding existing ones."""

from contextlib import contextmanager
from dataclasses import dataclass
import re
import threading
import time

from omada_api import OmadaApiError, OmadaTransportError
from switch_vlans import index_ports, validate_unit_network, vlan_state
from controller_coordination import site_configuration_lock


_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


@dataclass(frozen=True)
class ResidentNetworkPlan:
    action: str
    vlan: int
    name: str
    network_id: str = ''
    current_name: str = ''

    def create_payload(self):
        if self.action != 'create':
            raise OmadaApiError('An existing resident network must be reused, not recreated.')
        return {
            'lanNetwork': {'name':self.name, 'vlanType':0, 'vlan':self.vlan, 'deviceType':3, 'igmpSnoopEnable':False},
            'deviceConfig': {'deviceList':[], 'tagIds':[], 'internetPorts':[]},
        }


def plan_resident_network(networks, vlan, name, *, vlan_values):
    vlan, _ = validate_unit_network(vlan, 1)
    if not name or len(name.encode('utf-8')) > 128:
        raise OmadaApiError('The resident network name must contain 1-128 UTF-8 bytes.')
    ids = [str(row.get('id') or row.get('networkId') or '') for row in networks]
    if any(not value for value in ids) or len(ids) != len(set(ids)):
        raise OmadaApiError('LAN inventory IDs are missing or ambiguous; creation/reuse is blocked.')
    matching, names = [], []
    for network in networks:
        # Include interfaces when checking occupancy; never create a duplicate
        # VLAN merely because the existing object has a different purpose.
        values = vlan_values({**network, 'purpose':0})
        if not values:
            raise OmadaApiError('LAN inventory contains an unreadable VLAN assignment; creation is blocked.')
        if vlan in values:
            matching.append((network, values))
        if str(network.get('name') or '').strip().casefold() == name.strip().casefold():
            names.append(network)
    if len(matching) > 1:
        raise OmadaApiError(f'Resident VLAN {vlan} matches multiple LAN networks; review the conflict.')
    if not matching:
        if names:
            raise OmadaApiError('The requested resident network name belongs to a different VLAN.')
        return ResidentNetworkPlan('create', vlan, name)
    network, values = matching[0]
    network_id = str(network.get('id') or network.get('networkId') or '')
    if values != {vlan} or network.get('purpose') != 0 or network.get('vlanType') != 0:
        raise OmadaApiError(f'Resident VLAN {vlan} must be a standalone VLAN network, not an interface or VLAN range.')
    if not network_id or sum(str(row.get('id') or row.get('networkId') or '') == network_id for row in networks) != 1:
        raise OmadaApiError('Resident network ID is missing or ambiguous.')
    current_name = str(network.get('name') or '')
    # The actual VLAN identifies an existing network. Display names may reflect
    # older intake conventions; reuse the verified ID without renaming it.
    return ResidentNetworkPlan('reuse', vlan, name, network_id, current_name)


@contextmanager
def resident_network_lock(site_id, vlan, name):
    # Lock both identities so concurrent jobs cannot create the same VLAN or name.
    keys = [(str(site_id), 'vlan', str(vlan)), (str(site_id), 'name', name.casefold())]
    acquired = []
    try:
        with _LOCKS_GUARD:
            locks = [_LOCKS.setdefault(key, threading.Lock()) for key in keys]
        for lock in locks:
            if not lock.acquire(blocking=False):
                raise OmadaApiError('A resident network operation for this VLAN or name is already running.')
            acquired.append(lock)
        yield
    finally:
        for lock in reversed(acquired):
            lock.release()


def verify_create_check(response, plan):
    result = response.get('result')
    if not isinstance(result, dict):
        raise OmadaApiError('Network creation check omitted its review result; no creation was confirmed.')
    network, devices = result.get('lanNetwork'), result.get('deviceConfig')
    if not isinstance(network, dict) or not isinstance(devices, dict):
        raise OmadaApiError('Network creation check omitted network or port-binding data; no creation was confirmed.')
    for key, value in plan.create_payload()['lanNetwork'].items():
        if network.get(key) != value:
            raise OmadaApiError(f'Network creation check changed {key}; no creation was confirmed.')
    if result.get('networkSegmentChanged') is True:
        raise OmadaApiError('Network creation check reports a segment change; no creation was confirmed.')
    if result.get('affectedStackList') or result.get('totalAffectedDeviceNum') not in (None, 0):
        raise OmadaApiError('Network creation check reports device impact; no creation was confirmed.')
    for key, value in devices.items():
        if value:
            raise OmadaApiError(f'Network creation check selected device setting {key}; no creation was confirmed.')
    candidates = {}
    for device in result.get('affectedDeviceList') or []:
        # On this controller this list also contains eligible, unselected ports.
        # Only accept that specific shape, then independently audit those ports.
        mac = str(device.get('mac') or '').upper().replace(':','-')
        ports = device.get('ports')
        if not re.fullmatch(r'(?:[0-9A-F]{2}-){5}[0-9A-F]{2}', mac) or device.get('type') != 'switch' or device.get('lags') or not isinstance(ports, list) or not ports or mac in candidates:
            raise OmadaApiError('Network creation impact cannot be verified as unselected switch ports; no creation was confirmed.')
        numbers = set()
        for port in ports:
            if not isinstance(port, dict) or type(port.get('id')) is not int or port['id'] < 1:
                raise OmadaApiError('Network creation check returned an unreadable candidate port; no creation was confirmed.')
            if port.get('selectByUser') is True or port.get('selected') is True or port.get('checked') is True:
                raise OmadaApiError('Network creation check selected a candidate port; no creation was confirmed.')
            if port.get('enable') is not False and port.get('selectByUser') is not False:
                raise OmadaApiError('Network creation check did not confirm a candidate port as unselected.')
            numbers.add(port['id'])
        candidates[mac] = numbers
    return candidates


def _read_candidate_ports(reader, site_id, candidates):
    snapshots = {}
    for mac, expected in candidates.items():
        ports = index_ports(reader.get_switch_port_configuration(site_id, mac))
        if not ports or not expected <= set(ports):
            raise OmadaApiError('Candidate switch port read-back is incomplete; network creation stopped.')
        snapshots[mac] = {number:vlan_state(port) for number, port in ports.items()}
    return snapshots


def _changed_candidate_ports(before, after):
    changed=[]
    for mac in sorted(set(before)|set(after)):
        for port in sorted(set(before.get(mac,{}))|set(after.get(mac,{}))):
            if before.get(mac,{}).get(port)!=after.get(mac,{}).get(port):changed.append(f'{mac} port {port}')
    return ', '.join(changed[:5])


def ensure_resident_network(reader, writer_factory, site_id, vlan, name, *, vlan_values, sleep=time.sleep):
    with site_configuration_lock(site_id), resident_network_lock(site_id, vlan, name):
        before = reader.list_lan_networks(site_id)
        plan = plan_resident_network(before, vlan, name, vlan_values=vlan_values)
        if plan.action == 'reuse':
            return f'Reused resident VLAN {plan.vlan}: {plan.current_name} (network {plan.network_id}). Existing name, ID, and settings were preserved. No write was needed.'
        writer = writer_factory()
        checked = writer.check_create_lan_network(site_id, plan.create_payload())
        candidates = verify_create_check(checked, plan)
        port_snapshots = _read_candidate_ports(reader, site_id, candidates)
        # Check again after the staged check: another operator may have created
        # the VLAN meanwhile. Never confirm against an outdated absence check.
        current = plan_resident_network(reader.list_lan_networks(site_id), vlan, name, vlan_values=vlan_values)
        if current.action == 'reuse':
            return f'Reused resident VLAN {current.vlan}: {current.current_name}; it appeared during preflight. No creation was confirmed.'
        changed=_changed_candidate_ports(port_snapshots,_read_candidate_ports(reader,site_id,candidates))
        if changed:
            raise OmadaApiError(f'Candidate switch ports changed during preflight ({changed}); no creation was confirmed.')
        response_lost=False
        try:
            writer.confirm_create_lan_network(site_id, plan.create_payload())
        except OmadaTransportError:
            response_lost=True
        for attempt in range(5):
            after = reader.list_lan_networks(site_id)
            created = plan_resident_network(after, vlan, name, vlan_values=vlan_values)
            if created.action == 'reuse':
                if created.current_name != name:
                    raise OmadaApiError('Creation returned but the target name did not verify. Inspect the network before retrying.')
                # Inventory rows are configuration records. Concurrent edits to
                # unrelated networks must remain visible rather than look like success.
                previous = {str(row.get('id') or row.get('networkId') or ''):row for row in before}
                latest = {str(row.get('id') or row.get('networkId') or ''):row for row in after}
                if any(latest.get(key) != row for key, row in previous.items()):
                    raise OmadaApiError('The resident network was created, but another LAN network changed during verification. Inspect the controller; do not recreate automatically.')
                changed=_changed_candidate_ports(port_snapshots,_read_candidate_ports(reader,site_id,candidates))
                if changed:
                    raise OmadaApiError(f'The resident network was created, but a candidate switch port changed ({changed}). Inspect its native/tagged/untagged settings before continuing.')
                detail = reader.get_lan_network_detail(site_id, created.network_id)
                verified = plan_resident_network([detail], vlan, name, vlan_values=vlan_values)
                if verified.action != 'reuse' or verified.network_id != created.network_id or verified.current_name != name or detail.get('deviceType') != 3 or detail.get('igmpSnoopEnable') is not False:
                    raise OmadaApiError('The resident network was created, but its final settings did not verify. Inspect the controller before retrying.')
                return f'Created and verified resident VLAN {vlan}: {name} (network {created.network_id}). No ports were selected; existing LAN networks were preserved.'+(' Confirmation response was lost; verified by read-back without resubmitting.' if response_lost else '')
            if attempt < 4:
                sleep(1)
        raise OmadaApiError('Network creation was submitted'+(' but its response was lost' if response_lost else '')+' and did not verify. Check the controller before retrying; no automatic retry or deletion was performed.')
