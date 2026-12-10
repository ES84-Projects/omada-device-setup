"""Offline VLAN planning and guarded execution for eight-port unit switches."""

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
import threading
import time

from omada_api import OmadaApiError, OmadaTransportError
from controller_coordination import site_configuration_lock


_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def validate_ap_port(ap_port, uplink_port):
    try:
        port = int(str(ap_port).strip())
        uplink = int(uplink_port)
    except (TypeError, ValueError) as exc:
        raise OmadaApiError("AP port must be an integer from 1 to 8.") from exc
    if port not in range(1, 9):
        raise OmadaApiError("AP port must be an integer from 1 to 8.")
    if port == uplink:
        raise OmadaApiError("AP port must differ from the uplink port.")
    return port


def validate_unit_network(resident_vlan, uplink_port, ap_port=8):
    try:
        vlan = int(resident_vlan)
        uplink = int(uplink_port)
    except (TypeError, ValueError) as exc:
        raise OmadaApiError("Resident VLAN and uplink port must be integers.") from exc
    if not 1 <= vlan <= 4094 or vlan in (102, 112):
        raise OmadaApiError("Resident VLAN must be 1-4094, excluding management VLANs 102 and 112.")
    if uplink not in range(1, 8):
        raise OmadaApiError("Uplink must be port 1-7; port 8 is reserved for the AP.")
    validate_ap_port(ap_port, uplink)
    return vlan, uplink


@contextmanager
def switch_apply_lock(site_id, switch_mac):
    """Reject overlapping applies to the same switch in this server process."""
    key = (str(site_id), str(switch_mac).upper())
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(key, threading.Lock())
    if not lock.acquire(blocking=False):
        raise OmadaApiError("This switch already has a VLAN apply running; wait for its result.")
    try:
        yield
    finally:
        lock.release()


def index_ports(rows):
    result = {}
    for row in rows:
        try:
            number = int(row.get("port"))
        except (TypeError, ValueError):
            continue
        if number in result:
            raise OmadaApiError(f"Port {number} appeared more than once in read-back.")
        result[number] = deepcopy(row)
    return result


def vlan_state(row):
    """Require explicit lists; missing data must never look like an empty list."""
    lists = []
    for field in ("tagNetworkIds", "untagNetworkIds"):
        values = row.get(field)
        if not isinstance(values, list) or any(not isinstance(v, str) or not v.strip() for v in values):
            raise OmadaApiError(f"Port {row.get('port', '?')} has incomplete {field} read-back.")
        lists.append(frozenset(values))
    native = str(row.get("nativeNetworkId") or "")
    if not native:
        raise OmadaApiError(f"Port {row.get('port', '?')} omitted its native network ID.")
    return (
        str(row.get("id") or ""), native, *lists,
        row.get("networkTagsSetting"), row.get("profileVlanOverrideEnable"),
    )


@dataclass
class PortChange:
    number: int
    port_id: str
    payload: dict
    phase: str = 'configure'


@dataclass
class SwitchPlan:
    uplink: int
    management_id: str
    baseline: dict
    changes: list[PortChange]


def plan_switch_vlans(rows, *, resident_id, management_ids, uplink, ap_port=8, retained_ap_ports=(), default_network_id=None, prepare_allow_all=False):
    """Build the whole plan before any write. Uplink native/untagged are immutable."""
    if uplink not in range(1, 8):
        raise OmadaApiError("Uplink must be port 1-7; port 8 is reserved for the AP.")
    ap_port = validate_ap_port(ap_port, uplink)
    retained_ap_ports={validate_ap_port(port,uplink) for port in retained_ap_ports}
    management = str(management_ids.get(102) or "")
    ap_management = str(management_ids.get(112) or "")
    if not all((resident_id, management, ap_management)) or len({resident_id, management, ap_management}) != 3:
        raise OmadaApiError("Resident VLAN and management VLANs 102/112 must resolve to distinct network IDs.")
    configs = index_ports(rows)
    # Include all eight ports so an incorrectly selected uplink cannot hide port 1.
    if set(range(1, 9)) - set(configs):
        raise OmadaApiError("Complete read-back of all eight switch ports is required before applying VLANs.")
    changes = []
    preparation = []
    # Establish the resident trunk before changing access ports.
    # Keep port 8 ready for the eventual move; the override adds a temporary AP trunk.
    order = list(dict.fromkeys([uplink, 8, ap_port] + [n for n in range(2, 8) if n != uplink] + sorted(retained_ap_ports)))
    for number in order:
        config = configs[number]
        port_id, native, tags, untagged, mode, override = vlan_state(config)
        if number in retained_ap_ports and number not in (8,ap_port):
            if (native!=ap_management or resident_id not in tags or untagged-{ap_management}
                    or management in tags or mode!=2 or override is not True or tags&untagged or native in tags):
                raise OmadaApiError(f'Previous AP port {number} drifted from its verified AP trunk; review before continuing.')
            continue  # Retain the exact previous trunk; no automatic access conversion.
        default_access = (
            number not in (uplink, 8)
            and bool(default_network_id)
            and default_network_id not in (management, ap_management)
            and native == default_network_id
            and not tags and not untagged
            and mode == 0
        )
        if override is not True or (mode != 2 and not default_access):
            raise OmadaApiError(f"Port {number} must already use explicit custom VLAN settings; review its profile first.")
        if tags & untagged or native in tags:
            raise OmadaApiError(f"Port {number} has conflicting tagged/native/untagged memberships; review before applying.")
        if default_access and prepare_allow_all:
            if not port_id:raise OmadaApiError(f'Port {number} omitted its controller port ID; no VLAN changes were made.')
            preparation.append(PortChange(number,str(number),{
                'nativeNetworkId':native, 'networkTagsSetting':2,
                'tagNetworkIds':[], 'untagNetworkIds':[native],
                'profileVlanOverrideEnable':True},'restrict_allow_all'))
        desired_native = native
        desired_tags = list(config["tagNetworkIds"])
        desired_untagged = list(config["untagNetworkIds"])
        if number == uplink:
            if native != management:
                raise OmadaApiError(f"Uplink port {number} native VLAN is not VLAN 102; no VLAN changes were made.")
            if resident_id in untagged or ap_management in untagged:
                raise OmadaApiError(f"Uplink port {number} has a required tagged VLAN untagged; review before applying.")
            desired_tags = list(dict.fromkeys(desired_tags + [ap_management, resident_id]))
            # Never add, remove, or rewrite VLAN 102's native/untagged membership.
        elif number in (8, ap_port):
            if management == native or management in tags or management in untagged:
                raise OmadaApiError(f"AP port {number} carries management VLAN 102; it cannot be changed.")
            if number != 8 and ap_port != 8:
                allowed = {ap_management, resident_id}
                if default_network_id:
                    allowed.add(default_network_id)
                if native not in allowed or untagged - {native} or ap_management in tags or resident_id in untagged - {native}:
                    raise OmadaApiError(f"AP override port {number} has conflicting VLAN memberships; review before applying.")
                desired_native = ap_management
                desired_untagged = [ap_management] if untagged else []
            elif native != ap_management or resident_id in untagged:
                raise OmadaApiError("AP port 8 must retain native VLAN 112 with the resident VLAN tagged.")
            desired_tags = list(dict.fromkeys(desired_tags + [resident_id]))
        else:
            # Also protect a second uplink or an incorrectly entered uplink port.
            if native == management or management in untagged or management in tags:
                raise OmadaApiError(f"Port {number} carries management VLAN 102; it cannot be converted to a resident access port.")
            if resident_id in tags or any(value != resident_id for value in untagged):
                raise OmadaApiError(f"Access port {number} has conflicting VLAN memberships; review before applying.")
            desired_native = resident_id
            desired_untagged = list(dict.fromkeys(desired_untagged + [resident_id]))
        payload = {
            "nativeNetworkId": desired_native,
            "networkTagsSetting": 2 if default_access else mode,
            "tagNetworkIds": desired_tags,
            "untagNetworkIds": desired_untagged,
            "profileVlanOverrideEnable": True,
        }
        if vlan_state({**config, **payload}) != vlan_state(config):
            if not port_id:
                raise OmadaApiError(f"Port {number} omitted its controller port ID; no VLAN changes were made.")
            # The web Ports view's `id` is a database record ID, not the Open API
            # path identifier. These eight-port Agile switches route by port number.
            changes.append(PortChange(number, str(number), payload))
    # Capture even ports outside the target set to detect management-path changes.
    for config in configs.values():
        vlan_state(config)
    return SwitchPlan(uplink, management, configs, preparation + changes)


def _assert_management_path(plan, current):
    for number, original in plan.baseline.items():
        if str(original.get("nativeNetworkId") or "") != plan.management_id:
            continue
        row = current.get(number)
        if row is None:
            raise OmadaApiError(f"Management port {number} disappeared from read-back; stopped.")
        before, after = vlan_state(original), vlan_state(row)
        # Management native, untagged membership, mode, and existing tags must survive.
        if before[:2] != after[:2] or before[3:] != after[3:] or not before[2] <= after[2]:
            raise OmadaApiError(f"Management VLAN 102 changed on port {number}; stopped. Inspect Omada before continuing.")


def execute_switch_plan(reader, writer, site_id, switch_mac, plan, *, sleep=None, emit=None):
    with site_configuration_lock(site_id):
        return _execute_switch_plan(reader,writer,site_id,switch_mac,plan,sleep=sleep or time.sleep,emit=emit)


def _execute_switch_plan(reader, writer, site_id, switch_mac, plan, *, sleep, emit):
    """Check for drift before each PATCH and verify the management path after it."""
    expected = deepcopy(plan.baseline)
    completed = []
    attempted = None
    try:
        for change in plan.changes:
            current = index_ports(reader.get_switch_port_configuration(site_id, switch_mac))
            _assert_management_path(plan, current)
            for number, row in expected.items():
                if number not in current or vlan_state(row) != vlan_state(current[number]):
                    raise OmadaApiError(f"Port {number} changed since preflight; rerun the review before applying.")
            if emit and change.phase=='restrict_allow_all':
                emit('ports','running',f'Restricting default access port {change.number} from Allow All to Custom/native VLAN 1 to release unused VLAN capacity. Uplink VLAN 102 stays unchanged.')
            attempted = change.number
            try:
                writer.patch_switch_port(site_id, switch_mac, change.port_id, deepcopy(change.payload))
            except OmadaTransportError:
                # Read back the possibly-applied write; never replay its PATCH.
                if emit:emit('ports','running',f'Port {change.number} write response was lost. Verifying current settings without resubmitting.')
            expected[change.number].update(deepcopy(change.payload))
            stable=0
            for attempt in range(10):
                current = index_ports(reader.get_switch_port_configuration(site_id, switch_mac))
                _assert_management_path(plan, current)
                # Abort immediately on unrelated-port drift, including already verified ports.
                for number, row in expected.items():
                    if number != change.number and (number not in current or vlan_state(row) != vlan_state(current[number])):
                        raise OmadaApiError(f"Port {number} changed during apply; stopped for review.")
                if change.number in current and vlan_state(current[change.number]) == vlan_state(expected[change.number]):
                    stable+=1
                    if stable>=2:break
                else:stable=0
                if attempt == 9:
                    raise OmadaApiError(f"Port {change.number} did not verify on read-back.")
                sleep(2)
            completed.append(change.number)
            attempted = None
            if emit:emit('ports','running',f'Port {change.number} verified on two consecutive reads; uplink VLAN 102 preserved.')
        # Also verify the complete final state, including the last written port.
        current=index_ports(reader.get_switch_port_configuration(site_id,switch_mac))
        _assert_management_path(plan,current)
        for number,row in expected.items():
            if number not in current or vlan_state(row)!=vlan_state(current[number]):
                raise OmadaApiError(f'Port {number} changed during final verification; stopped for review.')
    except OmadaApiError as exc:
        verified = ", ".join(map(str, completed)) or "none"
        uncertain = f" Port {attempted} was attempted and may have changed." if attempted is not None else ""
        raise OmadaApiError(f"VLAN apply stopped after verified port(s) {verified}.{uncertain} {exc}") from exc
    return completed
