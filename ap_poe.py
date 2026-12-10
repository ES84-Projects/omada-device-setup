"""One durable, controller-managed AP PoE recovery after switch VLAN verification."""
from datetime import datetime, timezone
import json
import time

from controller_coordination import site_configuration_lock
from omada_api import OmadaApiError, OmadaTransportError
from provisioning import ProvisioningSkip, ProvisioningWait
from switch_vlans import index_ports, vlan_state, validate_ap_port


def initialize_schema(db):
    # Intentionally retained if an intake row is deleted: deletion must not replay a cycle.
    db.execute('''CREATE TABLE IF NOT EXISTS ap_poe_cycles (
        site_id TEXT NOT NULL, switch_mac TEXT NOT NULL, ap_port INTEGER NOT NULL,
        job_id INTEGER NOT NULL, state TEXT NOT NULL, baseline TEXT NOT NULL,
        submitted_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        PRIMARY KEY(site_id,switch_mac,ap_port))''')


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def snapshot(rows):
    result = {}
    for number, row in index_ports(rows).items():
        identity, native, tags, untagged, mode, override = vlan_state(row)
        result[str(number)] = [identity, native, sorted(tags), sorted(untagged), mode, override]
    return result


def identity(model, job, port):
    with model.db_connection() as db:
        current = db.execute('SELECT * FROM unit_jobs WHERE id=?', (job['id'],)).fetchone()
        if current is None or any(current[k] != job[k] for k in ('site_id','switch_mac','resident_vlan','uplink_port')) or int(current['ap_port']) != port:
            raise OmadaApiError('The unit/AP port identity changed before its PoE cycle; recheck the unit.')
        completed = db.execute("SELECT 1 FROM provision_runs WHERE job_id=? AND status='complete'", (job['id'],)).fetchone()
        managed = db.execute('SELECT 1 FROM unit_wireless WHERE job_id=? AND managed=1', (job['id'],)).fetchone()
        if completed or managed:
            raise ProvisioningSkip('Existing completed or customized unit retained; no AP PoE cycle requested.')
        if db.execute('''SELECT 1 FROM unit_jobs j JOIN provision_runs r ON r.job_id=j.id
                WHERE j.id!=? AND j.switch_mac=? AND r.status IN ('queued','running')''', (job['id'], job['switch_mac'])).fetchone():
            raise OmadaApiError('Another active unit owns this switch; AP PoE cycle blocked.')


def receipt_confirmed(response, mac, port):
    result = response.get('result') if isinstance(response, dict) else None
    if not isinstance(result, dict) or type(result.get('process')) is not int or result['process'] != 100:
        return False
    device = result.get('deviceResult')
    if not isinstance(device, dict) or type(device.get('status')) is not int or device['status'] != 0:
        return False
    return (str(device.get('mac') or '').upper().replace(':','-') == mac
        and device.get('successPorts') == [str(port)]
        and device.get('selectPorts') == [str(port)] and device.get('failPorts') == {})


def receipt_accepted(response, mac, port):
    """An explicit successful envelope can acknowledge an asynchronous cycle."""
    if not isinstance(response,dict) or type(response.get('errorCode')) is not int or response['errorCode']!=0:
        return False
    result=response.get('result')
    if result is None:
        return True
    if not isinstance(result,dict):
        return False
    progress=result.get('process')
    if progress is not None and (type(progress) is not int or not 0<=progress<=100):
        return False
    device=result.get('deviceResult')
    if device is None:
        return True
    if not isinstance(device,dict) or device.get('failPorts'):
        return False
    if device.get('mac') and str(device['mac']).upper().replace(':','-')!=mac:
        return False
    if device.get('status') is not None and (type(device['status']) is not int or device['status']!=0):
        return False
    for field in ('selectPorts','successPorts'):
        values=device.get(field)
        if values is not None and (not isinstance(values,list) or values not in ([],[str(port)],[port])):
            return False
    return True


def cycle_ap_power(model, reader, writer_factory, job, emit, *, sleep=time.sleep, clock=time.monotonic):
    port = validate_ap_port(job.get('ap_port',8), job['uplink_port'])
    site, mac = job['site_id'], job['switch_mac']
    if not site or not mac:
        raise OmadaApiError('Verify the switch and site before cycling AP PoE.')
    key = (site, mac, port)
    with site_configuration_lock(site):
        identity(model,job,port)
        with model.db_connection() as db:
            record = db.execute('SELECT * FROM ap_poe_cycles WHERE site_id=? AND switch_mac=? AND ap_port=?',key).fetchone()
        if record is not None and record['state']=='verified':
            return f'AP port {port} startup PoE cycle already verified; not repeated.'
        if record is not None and record['state']=='accepted_ready':
            raise ProvisioningSkip(f'Earlier AP port {port} PoE recovery was accepted and restored power checked; no repeat. Continuing AP discovery without claiming a completed-cycle receipt.')

        devices = reader.list_site_devices(site)
        switches = [d for d in devices if model.normalize_mac(str(d.get('mac') or ''))==mac]
        if len(switches)!=1 or switches[0].get('type')!='switch' or switches[0].get('detailStatus')!=14 or model.device_state(switches[0])[0]!='connected':
            raise ProvisioningWait('The switch must be uniquely connected and ready before AP PoE recovery.')
        plan = model.build_unit_switch_plan(reader,site,mac,job)
        if plan.changes:
            raise OmadaApiError('Switch port VLANs no longer match the verified plan; AP PoE cycle blocked.')
        baseline = json.loads(record['baseline']) if record is not None else snapshot(list(plan.baseline.values()))

        def read_port():
            rows = reader.get_switch_port_configuration(site,mac)
            if snapshot(rows)!=baseline:
                raise OmadaApiError('Switch VLAN settings drifted around AP PoE recovery; stopped without replay.')
            uplink = index_ports(rows)[int(job['uplink_port'])]
            if uplink.get('portStatus',{}).get('linkStatus')!=1 or uplink.get('disable') is not False:
                raise ProvisioningWait('The physical uplink must remain enabled and linked before AP PoE recovery.')
            row = reader.get_switch_poe_port(site,mac,port)
            if (str(row.get('switchMac') or '').upper().replace(':','-')!=mac or row.get('port')!=port
                    or row.get('switchStatusCategory')!=1 or row.get('supportPoe') is not True
                    or row.get('disable') is not False or type(row.get('poe')) is not int or row['poe']!=1
                    or row.get('operation')!='switching'
                    or any(row.get(field) is not False for field in ('configStack','configMlagPeerLink','configMlagDad'))):
                raise OmadaApiError('The AP port is not a unique enabled standalone PoE switching port; cycle blocked.')
            status = row.get('portStatus')
            if not isinstance(status,dict) or type(status.get('poe')) is not bool:
                raise OmadaApiError('AP port power status is unreadable; cycle blocked.')
            neighbor = ''
            if status.get('chassisIdSubtype')=='MAC address':
                try: neighbor = model.normalize_mac(str(status.get('chassisId') or ''))
                except ValueError: raise OmadaApiError('AP port neighbor identity is unreadable.') from None
            if neighbor:
                peers = [d for d in devices if model.normalize_mac(str(d.get('mac') or ''))==neighbor]
                if len(peers)>1 or (peers and peers[0].get('type')!='ap'):
                    raise OmadaApiError('The selected PoE port reports a conflicting non-AP neighbor.')
                with model.db_connection() as db:
                    other = db.execute('SELECT 1 FROM unit_jobs WHERE id!=? AND ap_confirmed_mac=?',(job['id'],neighbor)).fetchone()
                if other:
                    raise OmadaApiError('The AP port neighbor belongs to another saved unit; cycle blocked.')
            return status['poe']

        powered = read_port()
        if record is None and not powered:
            raise ProvisioningSkip(f'AP port {port} has no powered device yet; no PoE cycle submitted. Continuing AP discovery.')
        confirmed = record is not None and record['state']=='acknowledged'
        if record is None:
            if not read_port():  # Repeat drift, power and ownership checks before intent.
                raise ProvisioningWait('AP port power changed before submission; no cycle requested.')
            identity(model,job,port)
            with model.db_connection() as db:
                db.execute('BEGIN IMMEDIATE')
                claimed = db.execute('''INSERT OR IGNORE INTO ap_poe_cycles
                    (site_id,switch_mac,ap_port,job_id,state,baseline,submitted_at,updated_at)
                    VALUES (?,?,?,?,'submitted',?,?,?)''',(*key,job['id'],json.dumps(baseline,sort_keys=True),now(),now())).rowcount
            if not claimed:
                raise ProvisioningWait('Another AP PoE request was recorded; continue from a fresh read without replay.')
            emit('ap_poe','running',f'Cycling PoE once on AP port {port}; controller restores power automatically. Uplink and VLAN settings stay unchanged.')
            try:
                response = writer_factory().cycle_switch_port_poe(site,mac,port)
                confirmed = receipt_confirmed(response,mac,port)
                state = 'acknowledged' if confirmed else ('accepted' if receipt_accepted(response,mac,port) else 'unverified')
            except OmadaTransportError:
                state = 'unverified'
            except OmadaApiError:
                state = 'rejected'
            with model.db_connection() as db:
                db.execute('UPDATE ap_poe_cycles SET state=?,updated_at=? WHERE site_id=? AND switch_mac=? AND ap_port=?',(state,now(),*key))
            if state=='rejected':
                raise ProvisioningWait('Controller rejected the AP PoE recovery request. No fallback or repeat was sent; cycle the AP manually if needed, then continue.')
        else:
            state=record['state']
            emit('ap_poe','running',f'An earlier AP port {port} PoE request is retained; checking restored power without repeating it.')
            # A submitted action can outlive its HTTP response. Allow a settling
            # interval before a later explicit Continue proceeds on fresh reads.
            if not confirmed:
                age = (datetime.now(timezone.utc)-datetime.fromisoformat(record['submitted_at'])).total_seconds()
                sleep(max(0,min(60,60-age)))

        # A fresh power/link check verifies restoration, not an unobserved power interruption.
        sleep(30 if state=='accepted' else 10)
        deadline = clock()+60
        stable = 0
        while True:
            powered = read_port()
            stable = stable+1 if powered else 0
            if stable>=2:
                break
            if clock()>=deadline:
                raise ProvisioningWait('AP PoE recovery was already submitted, but restored power is unverified. Inspect the port; no automatic repeat or off/on fallback will be sent.')
            emit('ap_poe','waiting_device',f'Waiting for AP port {port} power after its startup cycle; no repeat request will be sent.')
            sleep(5)
        if confirmed:
            with model.db_connection() as db:
                db.execute("UPDATE ap_poe_cycles SET state='verified',updated_at=? WHERE site_id=? AND switch_mac=? AND ap_port=?",(now(),*key))
            return f'AP port {port} PoE recovery confirmed by the controller; power restored on two reads, all port VLAN settings unchanged. Continuing AP discovery.'
        if state=='accepted':
            with model.db_connection() as db:
                db.execute("UPDATE ap_poe_cycles SET state='accepted_ready',updated_at=? WHERE site_id=? AND switch_mac=? AND ap_port=?",(now(),*key))
            raise ProvisioningSkip(f'Controller accepted AP port {port} PoE recovery; power is present on two reads and all VLAN settings are unchanged. A completed-cycle receipt was not provided. Continuing AP discovery automatically without another cycle.')
        if record is None:
            raise ProvisioningWait(f'AP port {port} power is present and VLANs are unchanged, but the submitted cycle outcome is uncertain. No repeat was sent. Inspect the AP, then Continue for fresh checks without another cycle.')
        raise ProvisioningSkip(f'AP port {port} power and unchanged VLANs verified, but the earlier cycle outcome is unconfirmed. No repeat was sent; continuing AP discovery.')
