import csv
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from io import StringIO
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, abort, redirect, render_template, request, session, url_for

from omada_api import OmadaApiError, OmadaClient, OmadaWriteClient
from review_plan import present_review_plan
from resident_network import ensure_resident_network, plan_resident_network
from resident_wlan import resident_ssid_payload, verify_created_resident_ssid
from provisioning import STAGES, provision_unit, ProvisioningSkip, safe_message
from provisioning_queue import ProvisioningQueue, initialize_run_schema
from omada_provisioner import OmadaProvisioningServices
from ap_discovery import select_ap_evidence, topology_ap_links
from ap_poe import initialize_schema as initialize_ap_poe_schema
from ap_port_settings import initialize_schema as initialize_ap_port_schema, edit_reason as ap_port_edit_reason, retained_ports as retained_ap_ports_for_job, save_ap_port
from controller_coordination import site_configuration_lock
from worker_activity import EVENT_STATES, worker_snapshot
from wireless_management import read_wireless, apply_wireless_change, WirelessValidation, WirelessRejected, validate_settings
from site_wireless import ReadContext, read_site_ap, apply_site_change, mac as wireless_mac
from profile_password import ProfilePasswordChange
from ppsk_sync import (PpskMirror, RoamingPending, coordinated_change, verify_private_key, private_vlan,
                       initialize_schema as initialize_ppsk_schema, record as record_ppsk_sync,
                       state_secret as ppsk_state_secret)
from ppsk_bootstrap import BootstrapReader as PpskReader
from vlan_wireless import effective_vlans
from app_sections import provisioning_views, wireless_views, install_sections
from ap_views import register_routes as register_ap_routes
from ap_profiles import initialize_schema as initialize_ap_profile_schema, verify_binding as verify_ap_profile_binding
from switch_vlans import (
    execute_switch_plan, plan_switch_vlans, switch_apply_lock, validate_unit_network, validate_ap_port,
)

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY") or secrets.token_hex(32)
DB_PATH = os.getenv("OMADA_SETUP_DB_PATH") or os.path.join(app.instance_path, "omada_setup.sqlite3")
try:
    MAX_CONCURRENT_UNITS = max(1, min(int(os.getenv("MAX_CONCURRENT_UNITS", "8")), 8))
except ValueError:
    MAX_CONCURRENT_UNITS = 8

_PROVISIONERS = {}
_PROVISIONERS_LOCK = threading.Lock()


def get_provisioner():
    with _PROVISIONERS_LOCK:
        if DB_PATH not in _PROVISIONERS:
            def run(job, emit):
                provision_unit(job, OmadaProvisioningServices(sys.modules[__name__], emit), emit)
            _PROVISIONERS[DB_PATH] = ProvisioningQueue(DB_PATH, run, MAX_CONCURRENT_UNITS)
        return _PROVISIONERS[DB_PATH]


@contextmanager
def db_connection():
    os.makedirs(app.instance_path, exist_ok=True)
    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_db():
    with db_connection() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS unit_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                site_name TEXT NOT NULL DEFAULT '',
                site_id TEXT NOT NULL DEFAULT '',
                building TEXT NOT NULL,
                apartment TEXT NOT NULL,
                unit TEXT NOT NULL,
                switch_name TEXT NOT NULL,
                switch_mac TEXT NOT NULL DEFAULT '',
                ap_name TEXT NOT NULL DEFAULT '',
                resident_vlan INTEGER NOT NULL,
                uplink_port TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'prepared',
                check_state TEXT NOT NULL DEFAULT '',
                check_message TEXT NOT NULL DEFAULT '',
                checked_at TEXT NOT NULL DEFAULT '',
                ap_check_state TEXT NOT NULL DEFAULT '',
                ap_candidate_mac TEXT NOT NULL DEFAULT '',
                ap_candidate_name TEXT NOT NULL DEFAULT '',
                ap_confirmed_mac TEXT NOT NULL DEFAULT '',
                ap_check_message TEXT NOT NULL DEFAULT '',
                ap_checked_at TEXT NOT NULL DEFAULT '',
                review_summary TEXT NOT NULL DEFAULT '',
                reviewed_at TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            )"""
        )
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(unit_jobs)")
        }
        if "ap_port" not in columns:
            connection.execute("ALTER TABLE unit_jobs ADD COLUMN ap_port INTEGER NOT NULL DEFAULT 8")
        if "switch_mac" not in columns:
            connection.execute(
                "ALTER TABLE unit_jobs ADD COLUMN switch_mac TEXT NOT NULL DEFAULT ''"
            )
        if "site_name" not in columns:
            connection.execute(
                "ALTER TABLE unit_jobs ADD COLUMN site_name TEXT NOT NULL DEFAULT ''"
            )
        if "site_id" not in columns:
            connection.execute(
                "ALTER TABLE unit_jobs ADD COLUMN site_id TEXT NOT NULL DEFAULT ''"
            )
        for column in (
            "check_state", "check_message", "checked_at", "ap_check_state",
            "ap_candidate_mac", "ap_candidate_name", "ap_confirmed_mac", "ap_check_message", "ap_checked_at",
            "review_summary", "reviewed_at", "hostname_state", "hostname_message", "hostname_checked_at",
        ):
            if column not in columns:
                connection.execute(
                    f"ALTER TABLE unit_jobs ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        connection.execute("UPDATE unit_jobs SET switch_name = unit")
        connection.execute("""UPDATE unit_jobs SET hostname_state='unverified',
            hostname_message='Previous interface read-back did not confirm a persistent DHCP hostname. Use Check DHCP hostname for the actual Agile settings.'
            WHERE hostname_state='configured'""")
        initialize_run_schema(connection)
        initialize_ap_poe_schema(connection)
        initialize_ap_port_schema(connection)
        connection.execute('''CREATE TABLE IF NOT EXISTS unit_wireless (
            job_id INTEGER PRIMARY KEY REFERENCES unit_jobs(id),
            site_id TEXT NOT NULL DEFAULT '', ap_mac TEXT NOT NULL DEFAULT '',
            wlan_id TEXT NOT NULL DEFAULT '', ssid_id TEXT NOT NULL DEFAULT '', entry_id INTEGER NOT NULL DEFAULT 0,
            ssid_name TEXT NOT NULL DEFAULT '', enabled INTEGER,
            revision TEXT NOT NULL DEFAULT '', managed INTEGER NOT NULL DEFAULT 0,
            state TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '', checked_at TEXT NOT NULL DEFAULT ''
        )''')
        connection.execute('''CREATE TRIGGER IF NOT EXISTS remove_unit_wireless AFTER DELETE ON unit_jobs
            BEGIN DELETE FROM unit_wireless WHERE job_id=OLD.id; END''')
        connection.execute('''CREATE TABLE IF NOT EXISTS site_wireless (
            id INTEGER PRIMARY KEY AUTOINCREMENT, site_id TEXT NOT NULL, site_name TEXT NOT NULL,
            ap_mac TEXT NOT NULL, ap_name TEXT NOT NULL, ap_state TEXT NOT NULL DEFAULT '',
            wlan_id TEXT NOT NULL DEFAULT '', ssid_id TEXT NOT NULL DEFAULT '', entry_id INTEGER NOT NULL DEFAULT 0,
            ssid_name TEXT NOT NULL DEFAULT '', enabled INTEGER, vlan_label TEXT NOT NULL DEFAULT '',
            can_toggle INTEGER NOT NULL DEFAULT 0, can_edit INTEGER NOT NULL DEFAULT 0,
            protected INTEGER NOT NULL DEFAULT 0, revision TEXT NOT NULL DEFAULT '',
            state TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '', checked_at TEXT NOT NULL DEFAULT '',
            UNIQUE(site_id,ap_mac,ssid_id)
        )''')
        initialize_ppsk_schema(connection)
        initialize_ap_profile_schema(connection)
        connection.execute("""UPDATE site_wireless SET protected=0,can_toggle=0,can_edit=0,revision='',
            state='needs_review',message='Reload current site status.' WHERE protected!=0""")


def normalize_mac(value):
    value = value.strip()
    if not value:
        return ""
    octets = re.split(r"[:-]", value)
    if len(octets) != 6 or any(not re.fullmatch(r"[0-9a-fA-F]{2}", part) for part in octets):
        raise ValueError("Enter a MAC as six hexadecimal pairs, separated by colons or hyphens.")
    return "-".join(part.upper() for part in octets)


def parse_batch(text):
    """Parse rows: site, location prefix, apartment, VLAN, uplink, optional MAC/AP."""
    jobs = []
    errors = []
    for line_number, row in enumerate(csv.reader(StringIO(text)), start=1):
        if not row or not any(cell.strip() for cell in row):
            continue
        if row[0].strip().startswith("#"):
            continue
        normalized = [cell.strip().casefold() for cell in row]
        header = normalized[1:] if normalized[:1] == ['site'] else normalized
        is_header = (len(header) in (4, 5, 6, 7) and header[0] in ('location', 'prefix', 'building', 'floor')
                     and header[1:4] == ['apartment', 'residentvlan', 'uplinkport']
                     and header[4:] == ['optionalmac', 'optionalapname', 'optionalapport'][:len(header) - 4])
        if is_header and normalized[0] == 'site':
            continue
        if is_header:
            errors.append(f"Line {line_number}: this template has no Site column. Add Site as the first column.")
            continue
        if len(row) not in (5, 6, 7, 8):
            errors.append(f"Line {line_number}: enter Site, location prefix, apartment, VLAN, and uplink, then optional switch MAC, AP name, and AP port (default 8).")
            continue

        site_name, building, apartment, vlan_text, uplink_port = [cell.strip() for cell in row[:5]]
        switch_mac_text = row[5].strip() if len(row) >= 6 else ""
        ap_name = row[6].strip() if len(row) >= 7 else ""
        ap_port = row[7].strip() if len(row) == 8 and row[7].strip() else "8"
        if not all((site_name, building, apartment, vlan_text, uplink_port)):
            errors.append(f"Line {line_number}: Site, location prefix, apartment, VLAN, and uplink are required.")
            continue
        try:
            vlan = int(vlan_text)
            if not 1 <= vlan <= 4094:
                raise ValueError
        except ValueError:
            errors.append(f"Line {line_number}: VLAN must be an integer from 1 to 4094.")
            continue
        try:
            vlan, uplink = validate_unit_network(vlan, uplink_port, ap_port)
            ap_port = validate_ap_port(ap_port, uplink)
        except OmadaApiError as exc:
            errors.append(f"Line {line_number}: {exc}")
            continue
        uplink_port = str(uplink)
        try:
            switch_mac = normalize_mac(switch_mac_text)
        except ValueError as exc:
            errors.append(f"Line {line_number}: {exc}")
            continue

        unit = f"{building}_{apartment}"
        jobs.append({
            "site_name": site_name,
            "building": building,
            "apartment": apartment,
            "unit": unit,
            "switch_name": unit,
            "switch_mac": switch_mac,
            "ap_name": ap_name,
            "resident_vlan": vlan,
            "uplink_port": uplink_port,
            "ap_port": ap_port,
        })

    if not jobs and not errors:
        errors.append("Add at least one unit row.")

    macs = [job["switch_mac"] for job in jobs if job["switch_mac"]]
    if len(macs) != len(set(macs)):
        errors.append("A switch MAC appears more than once in this batch.")
    units = [(job["site_name"].casefold(), job["unit"].casefold()) for job in jobs]
    if len(units) != len(set(units)):
        errors.append("A location prefix and apartment combination appears more than once for the same site.")
    return jobs, errors


def condense_progress_events(events):
    """Group consecutive AP polling reads for display, preserving the durable events."""
    result = []
    for event in events:
        if event['stage'] == 'ap_match' and event['state'] == 'polling':
            if result and result[-1].get('polls'):
                group = result[-1]
                group['polls'].append(event)
                group['message'] = event['message']
            else:
                result.append({**event, 'polls': [event], 'group_key': f"ap-polls-{event['id']}"})
        else:
            result.append(event)
    return result


def list_jobs(*, include_completed=False):
    with db_connection() as connection:
        rows = connection.execute(
            """SELECT j.*, r.id AS run_id,r.status AS run_status,r.stage AS run_stage,r.message AS run_message,r.finished_at AS run_finished_at,
               EXISTS(SELECT 1 FROM provision_runs WHERE job_id=j.id AND status='complete') AS ever_completed,
               EXISTS(SELECT 1 FROM unit_wireless WHERE job_id=j.id AND managed=1) AS wireless_managed
               FROM unit_jobs j LEFT JOIN provision_runs r ON r.id=(SELECT MAX(id) FROM provision_runs WHERE job_id=j.id)
               WHERE (? OR r.status IS NULL OR r.status!='complete')
               ORDER BY j.id ASC""", (include_completed,)
        ).fetchall()
        events = connection.execute('''SELECT r.job_id,e.* FROM provision_events e JOIN provision_runs r ON e.run_id=r.id
            WHERE r.id=(SELECT MAX(id) FROM provision_runs WHERE job_id=r.job_id)
            AND (? OR r.status!='complete') ORDER BY e.id''',(include_completed,)).fetchall()
    labels = {
        "pending": "Switch pending",
        "global_pending": "Switch pending in Global View",
        "connected": "Switch connected",
        "disconnected": "Switch listed · disconnected",
        "heartbeat_missed": "Switch heartbeat missed",
        "isolated": "Switch isolated",
        "listed": "Switch found",
        "wrong_device_type": "MAC is not a switch",
        "not_found": "Switch not found in site",
        "site_not_found": "Site not found",
        "site_ambiguous": "Site name is ambiguous",
        "site_required": "Site required",
        "check_error": "Check failed",
        "ap_candidate_pending": "AP pending adoption on port 8",
        "ap_candidate_connected": "AP connected on port 8",
        "ap_candidate_topology": "AP matched by topology; switch port unreported",
        "ap_match_conflict": "AP connection evidence conflicts",
        "ap_discovery_wait": "Waiting for AP discovery data",
        "ap_candidate_other_state": "AP found on port 8",
        "ap_not_in_inventory": "Omada device on port 8; not in site inventory",
        "port8_empty": "No client MAC reported on port 8",
        "port8_ambiguous": "Multiple MACs reported on port 8",
        "port8_not_ap": "Port 8 device is not an AP",
        "port8_no_mac": "Port 8 device has no MAC in response",
        "switch_not_connected": "Switch must be connected before port 8 check",
    }
    jobs = [dict(row) for row in rows]
    events_by_job = {}
    for event in events:
        events_by_job.setdefault(event['job_id'], []).append({**dict(event),'stage_label':STAGES.get(event['stage'],event['stage']),'state_label':EVENT_STATES.get(event['state'],event['state'].capitalize())})
    for job in jobs:
        job["check_label"] = labels.get(job["check_state"], "")
        job["ap_check_label"] = labels.get(job["ap_check_state"], "").replace("port 8", f"port {job['ap_port']}").replace("Port 8", f"Port {job['ap_port']}")
        job.update(present_review_plan(job))
        job['run_active'] = job.get('run_status') in ('queued','running')
        job['run_stage_label'] = STAGES.get(job.get('run_stage'),job.get('run_stage') or '')
        job['run_events'] = events_by_job.get(job['id'], [])
        job['progress_events'] = condense_progress_events(job['run_events'])
        job['ap_port_edit_reason'] = ap_port_edit_reason(job,job['run_events'])
        job['ap_port_editable'] = not job['ap_port_edit_reason']
        job['completion_verified'] = job.get('run_status')=='complete' and any(event['stage']=='verify' and event['state']=='verified' for event in job['run_events'])
    return jobs


@app.context_processor
def queue_navigation_counts():
    with db_connection() as db:
        counts=db.execute('''SELECT COUNT(*) AS total,
            COALESCE(SUM(r.status='complete'),0) AS completed
            FROM unit_jobs j LEFT JOIN provision_runs r
            ON r.id=(SELECT MAX(id) FROM provision_runs WHERE job_id=j.id)''').fetchone()
        paused=bool(db.execute('SELECT paused FROM provision_queue_control WHERE id=1').fetchone()[0])
        active=dict(db.execute("SELECT status,COUNT(*) FROM provision_runs WHERE status IN ('queued','running') GROUP BY status").fetchall())
        workers=worker_snapshot(db,MAX_CONCURRENT_UNITS)
    return {'queue_count':counts['total']-counts['completed'], 'completed_count':counts['completed'],
        'queue_paused':paused, 'running_count':active.get('running',0), 'queued_count':active.get('queued',0),
        'worker_activity':workers}


def set_check_result(job_id, state, message, site_id=None):
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with db_connection() as connection:
        if site_id is None:
            connection.execute(
                "UPDATE unit_jobs SET check_state=?, check_message=?, checked_at=? WHERE id=?",
                (state, message, checked_at, job_id),
            )
        else:
            connection.execute(
                "UPDATE unit_jobs SET site_id=?, check_state=?, check_message=?, checked_at=? WHERE id=?",
                (site_id, state, message, checked_at, job_id),
            )


def set_ap_check_result(job_id, state, message, candidate_mac="", candidate_name=""):
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with db_connection() as connection:
        connection.execute(
            """UPDATE unit_jobs
               SET ap_check_state=?, ap_candidate_mac=?, ap_candidate_name=?,
                   ap_confirmed_mac=CASE WHEN ap_confirmed_mac=? AND ? IN ('ap_candidate_connected','ap_candidate_pending','ap_candidate_topology') THEN ap_confirmed_mac ELSE '' END,
                   ap_check_message=?, ap_checked_at=?
               WHERE id=?""",
            (state, candidate_mac, candidate_name, candidate_mac, state, message, checked_at, job_id),
        )


def select_ap_match(job_id, expected_mac, *, site_id=None, switch_mac=None):
    """Atomically claim one freshly discovered AP, including across workers."""
    expected_mac=normalize_mac(expected_mac)
    if not expected_mac:raise OmadaApiError('AP discovery did not return a valid MAC.')
    with db_connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT * FROM unit_jobs WHERE id=?',(job_id,)).fetchone()
        if row is None:raise OmadaApiError('This queue entry no longer exists.')
        job=dict(row)
        if (job['check_state']!='connected' or not job['site_id']
                or (site_id is not None and job['site_id']!=site_id)
                or (switch_mac is not None and job['switch_mac']!=switch_mac)):
            raise OmadaApiError('The switch/site changed during AP discovery. Recheck before continuing.')
        if job['ap_check_state'] not in ('ap_candidate_connected','ap_candidate_pending','ap_candidate_topology') or job['ap_candidate_mac']!=expected_mac:
            raise OmadaApiError('The AP candidate changed or is ambiguous. Rescan before continuing.')
        other=db.execute('SELECT unit FROM unit_jobs WHERE id!=? AND ap_confirmed_mac=?',(job_id,expected_mac)).fetchone()
        if other:raise OmadaApiError(f"This AP is already assigned to {other['unit']}. Resolve that association before continuing.")
        if db.execute('SELECT 1 FROM public_ap_jobs WHERE ap_mac=?',(expected_mac,)).fetchone():
            raise OmadaApiError('This AP is saved in Public APs. Resolve that assignment before assigning it to a resident unit.')
        db.execute('UPDATE unit_jobs SET ap_confirmed_mac=? WHERE id=?',(expected_mac,job_id))
    return expected_mac


def omada_check_error_detail(client, exc, stage):
    """Add safe controller response metadata to a failed read-only check."""
    message = f"{stage}: {exc}"
    if client is None:
        return message
    api_error = getattr(client, "last_api_error_meta", {}) or {}
    response_meta = getattr(client, "last_response_meta", {}) or {}
    if api_error:
        message += (
            f" API error: code={api_error.get('error_code')}; "
            f"message={api_error.get('message') or '(empty)'}; "
            f"response fields={api_error.get('response_fields') or 'none'}."
        )
    elif response_meta:
        message += (
            f" Response: HTTP {response_meta.get('status_code')}, "
            f"{response_meta.get('content_type') or 'unknown content type'}."
        )
    return message


def set_review_summary(job_id, summary):
    reviewed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with db_connection() as connection:
        connection.execute(
            "UPDATE unit_jobs SET review_summary = ?, reviewed_at = ? WHERE id = ?",
            (summary, reviewed_at, job_id),
        )


def device_state(device):
    try:
        status = int(device.get("status"))
    except (TypeError, ValueError):
        status = None
    labels = {
        0: ("disconnected", "Listed in site; disconnected"),
        1: ("connected", "Connected (adopted)"),
        2: ("pending", "Pending adoption"),
        3: ("heartbeat_missed", "Heartbeat missed"),
        4: ("isolated", "Isolated"),
    }
    return labels.get(status, ("listed", f"Found in site (status {status if status is not None else 'unknown'})"))


def matches_job_device(job, devices):
    if job["switch_mac"]:
        expected_mac = normalize_mac(job["switch_mac"])
        matches = []
        for device in devices:
            raw_mac = device.get("mac") or device.get("deviceMac") or ""
            try:
                if normalize_mac(str(raw_mac)) == expected_mac:
                    matches.append(device)
            except ValueError:
                continue
            # Some pending inventory shapes expose the dashed MAC only as the
            # default name. Never override a different explicit MAC or apply
            # this fallback to an adopted device.
            if not raw_mac and device_state(device)[0] == "pending":
                try:
                    if normalize_mac(str(device.get("name") or "")) == expected_mac:
                        matches.append(device)
                except ValueError:
                    continue
        return matches
    expected_name = job["switch_name"].strip().casefold()
    return [
        device for device in devices
        if str(device.get("name", "")).strip().casefold() == expected_name
    ]


def discover_switch(client, job, site_id, devices, cache):
    """Selected inventory, selected pending, then exact-MAC global discovery."""
    matches = matches_job_device(job, devices)
    if matches:
        return matches, "site", []
    errors = []

    def inventory(key, loader, label):
        if key not in cache:
            try:
                cache[key] = (loader(), "")
            except OmadaApiError as exc:
                meta = getattr(client, "last_api_error_meta", {})
                code = meta.get("error_code") if isinstance(meta, dict) else None
                cache[key] = ([], f"{label} lookup failed: {exc}" + (f" (controller code {code})" if code is not None else ""))
        rows, error = cache[key]
        if error:
            errors.append(error)
        return rows

    pending = inventory(("pending", site_id), lambda: client.list_pending_devices(site_id), "Site pending-device")
    matches = matches_job_device(job, pending)
    if matches:
        return matches, "pending", []
    if job.get("switch_mac"):
        unassigned = inventory(("global",), client.list_unassigned_devices, "Global unassigned-device")
        matches = matches_job_device(job, unassigned)
        if matches:
            return matches, "global", []
    else:
        errors.append("Supply the switch MAC to search the global unassigned inventory.")
    return [], "", errors


def record_switch_discovery(job, site_id, site_label, matches, source, errors):
    if not matches:
        identifier = job["switch_mac"] or job["switch_name"]
        message = f'Site "{site_label}" verified; switch {identifier} was not found in the available site or global inventories.'
        if errors:
            message += " Discovery is incomplete. " + " ".join(errors)
        set_check_result(job["id"], "check_error" if errors else "not_found", message, site_id=site_id)
        return
    if len(matches) != 1:
        set_check_result(job["id"], "check_error", "More than one device matched. Check the MAC and site assignment.", site_id=site_id)
        return
    device = matches[0]
    kind = str(device.get("type") or "").strip().casefold()
    if "switch" not in kind:
        set_check_result(job["id"], "wrong_device_type", f'The matched MAC belongs to "{kind or "unknown"}", not a switch.', site_id=site_id)
        return
    state, label = device_state(device)
    mac = normalize_mac(str(device.get("mac") or job["switch_mac"]))
    name = str(device.get("name") or job["switch_name"])
    if source == "global":
        if state != "pending" or device.get("siteId"):
            set_check_result(job["id"], "check_error", f'{name} ({mac}) was found globally but is not confirmed as an unassigned Pending switch. No adoption or site move was attempted.', site_id=site_id)
            return
        state = "global_pending"
        message = f'{name} ({mac}) is Pending in the global unassigned inventory. Target site: "{site_label}". Adopt it into this site, then recheck. No adoption or configuration was performed by this check.'
    else:
        message = f'Site "{site_label}" verified; {name} ({mac}): {label}.'
    set_check_result(job["id"], state, message, site_id=site_id)


def port_number(downlink):
    value = downlink.get("port")
    try:
        if int(value) > 0:
            return int(value)
    except (TypeError, ValueError):
        pass
    standard_port = str(downlink.get("stPort", "")).strip()
    match = re.search(r"(?:^|[/.-])(\d+)$", standard_port)
    return int(match.group(1)) if match else None


@app.before_request
def protect_running_unit():
    if request.method != 'POST' or not request.view_args or 'job_id' not in request.view_args:
        return None
    view_name = (request.endpoint or '').split('.')[-1]
    if view_name == 'cancel_queued_run':
        return None
    get_provisioner()
    destination = 'wireless.wireless_page' if view_name in ('wireless_refresh', 'wireless_apply') else 'provisioning.index'
    with db_connection() as db:
        row=db.execute('SELECT * FROM unit_jobs WHERE id=?',(request.view_args['job_id'],)).fetchone()
        active=db.execute("SELECT 1 FROM provision_runs WHERE job_id=? AND status IN ('queued','running')",(request.view_args['job_id'],)).fetchone()
    if active:
        return redirect(url_for(destination,notice='This unit is queued or running. Wait for its result before editing or submitting another action.'))
    return None


def valid_action_token():
    submitted=request.form.get('csrf_token','')
    expected=session.get('csrf_token','')
    return bool(expected and secrets.compare_digest(submitted,expected))


@provisioning_views.post('/queue/<int:job_id>/provision')
def start_provisioning(job_id):
    if not valid_action_token():
        return redirect(url_for('provisioning.index',notice='The apply form expired. Reload the page and try again.'))
    try:
        runs=get_provisioner().enqueue([job_id])
        message='Provisioning queued. Progress updates below.' if runs else 'No provisioning run was queued.'
    except OmadaApiError as exc:
        message=str(exc)
    return redirect(url_for('provisioning.index',notice=message))


@provisioning_views.post('/queue/provision-all')
def start_all_provisioning():
    if not valid_action_token():
        return redirect(url_for('provisioning.index',notice='The apply form expired. Reload the page and try again.'))
    jobs=[job for job in list_jobs() if not job['run_active'] and job.get('run_status')!='complete']
    if not jobs:
        return redirect(url_for('provisioning.index',notice='No idle unfinished units are ready to queue.'))
    try:
        runs=get_provisioner().enqueue([job['id'] for job in jobs])
        message=f'Queued {len(runs)} units FIFO. Unique AP matches are selected automatically.'
    except OmadaApiError as exc:
        message=str(exc)
    return redirect(url_for('provisioning.index',notice=message))


@provisioning_views.post('/queue/stop-after-current')
def stop_after_current():
    if not valid_action_token():
        return redirect(url_for('provisioning.index',notice='The stop form expired. Reload the page and try again.'))
    state=get_provisioner().stop_after_current()
    return redirect(url_for('provisioning.index',notice=f"Queue paused for new starts. {state['running']} running unit(s) will finish; {state['queued']} queued unit(s) are held for Resume queue."))


@provisioning_views.post('/queue/resume')
def resume_queue():
    if not valid_action_token():
        return redirect(url_for('provisioning.index',notice='The resume form expired. Reload the page and try again.'))
    get_provisioner().resume()
    return redirect(url_for('provisioning.index',notice='Queue resumed. Remaining queued units continue FIFO; finished units are not rerun.'))


@provisioning_views.post('/queue/<int:job_id>/cancel-queued')
def cancel_queued_run(job_id):
    if not valid_action_token():
        return redirect(url_for('provisioning.index',notice='The apply form expired. Reload the page and try again.'))
    cancelled=get_provisioner().cancel_queued(job_id)
    return redirect(url_for('provisioning.index',notice='Queued run cancelled before starting.' if cancelled else 'The run has already started or finished; it was not interrupted.'))


@provisioning_views.get('/')
def index():
    get_provisioner()  # Recover interrupted metadata without replaying any writes.
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return render_template(
        "index.html",
        jobs=list_jobs(),
        errors=[],
        batch_text="",
        max_concurrent_units=MAX_CONCURRENT_UNITS,
        notice=request.args.get("notice", ""),
    )


@provisioning_views.get('/summary')
def completed_summary():
    get_provisioner()
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_urlsafe(32)
    completed=[job for job in list_jobs(include_completed=True) if job.get('run_status')=='complete']
    completed.sort(key=lambda job:job.get('run_finished_at') or '', reverse=True)
    return render_template('summary.html',jobs=completed,notice=request.args.get('notice',''))


def wireless_binding(job):
    if not job.get('id'):
        return None
    with db_connection() as db:
        row = db.execute('SELECT * FROM unit_wireless WHERE job_id=?', (job['id'],)).fetchone()
    return dict(row) if row else None


def managed_wireless_binding(job):
    binding = wireless_binding(job)
    return binding if binding and binding['managed'] else None


def save_wireless_snapshot(job, snapshot, message, *, managed=False):
    values = {'job_id': job['id'], 'site_id': job['site_id'], 'ap_mac': job['ap_confirmed_mac'],
              **snapshot.public(), 'revision': snapshot.revision(job, app.secret_key), 'managed': int(managed),
              'state': 'verified' if managed else 'checked', 'message': message,
              'checked_at': datetime.now(timezone.utc).isoformat()}
    columns = ','.join(values)
    updates = ','.join(f'{key}=excluded.{key}' for key in values if key not in ('job_id', 'managed'))
    with db_connection() as db:
        db.execute(f'INSERT INTO unit_wireless ({columns}) VALUES ({",".join("?" for _ in values)}) '
                   f'ON CONFLICT(job_id) DO UPDATE SET {updates},managed=MAX(unit_wireless.managed,excluded.managed)', tuple(values.values()))


def verify_managed_wireless(job, *, reader=None):
    binding = managed_wireless_binding(job)
    if not binding:
        raise OmadaApiError('No managed wireless settings are saved for this unit.')
    if not binding['revision']:
        raise OmadaApiError('Wireless changes need review. Refresh this unit in Wireless before rerunning provisioning.')
    snapshot = read_wireless(reader or OmadaClient(), sys.modules[__name__], job, binding)
    if snapshot.name != binding['ssid_name'] or snapshot.enabled != bool(binding['enabled']):
        raise OmadaApiError('Wireless settings changed since the saved management check. Refresh and review them in Wireless.')
    return 'Verified managed resident wireless on the assigned AP; saved SSID and enabled state preserved without configuration writes.'


def completed_wireless_job(job_id):
    jobs = [job for job in list_jobs(include_completed=True) if job['id'] == job_id]
    if len(jobs) != 1 or not jobs[0]['completion_verified'] or jobs[0]['run_active']:
        raise OmadaApiError('Wireless management is available after the unit has completed provisioning and final verification.')
    job = jobs[0]
    with db_connection() as db:
        duplicate = db.execute('SELECT 1 FROM unit_jobs WHERE id!=? AND ap_confirmed_mac=?',
                               (job_id, job['ap_confirmed_mac'])).fetchone()
    if duplicate:
        raise OmadaApiError('The assigned AP is also saved for another unit. Resolve that assignment before managing wireless.')
    return job


@wireless_views.get('')
def wireless_page():
    get_provisioner()
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_urlsafe(32)
    return render_template('wireless.html', jobs=[], sites=[], site_id=request.args.get('site_id',''),
                           auto_load=True, site_mode=True, notice=request.args.get('notice', ''))


def site_wireless_jobs(site_id):
    with db_connection() as db:
        rows = [dict(row) for row in db.execute('SELECT * FROM site_wireless WHERE site_id=? ORDER BY ap_name,ssid_name', (site_id,))]
        sync = {(r['ap_mac'],r['ssid_id']):dict(r) for r in db.execute('SELECT * FROM wireless_ppsk_sync WHERE site_id=?',(site_id,))}
    for row in rows:
        status = sync.get((row['ap_mac'],row['ssid_id']))
        if status:
            row.update(roaming_state=status['state'],roaming_message=status['message'],roaming_checked_at=status['updated_at'])
    return [{'id': row['id'], 'unit': row['ap_name'], 'site_name': row['site_name'],
             'ap_confirmed_mac': row['ap_mac'], 'resident_vlan': row['vlan_label'],
             'completion_verified': True, 'run_active': False,
             'wireless': row} for row in rows]


def render_site_wireless(site_id, message='', *, sites=None):
    return render_template('wireless.html', jobs=site_wireless_jobs(site_id), sites=sites or [],
                           site_id=site_id, site_mode=True, auto_load=False, notice=message)


def ap_job_links(site_id, ap_mac):
    with db_connection() as db:
        return [dict(row) for row in db.execute('SELECT * FROM unit_jobs WHERE site_id=? AND ap_confirmed_mac=?', (site_id,ap_mac))]


def ap_has_active_job(site_id, ap_mac):
    with db_connection() as db:
        return bool(db.execute('''SELECT 1 FROM unit_jobs j JOIN provision_runs r ON r.job_id=j.id
            WHERE j.site_id=? AND (j.ap_confirmed_mac=? OR j.ap_candidate_mac=?) AND r.status IN ('queued','running')''',
            (site_id,ap_mac,ap_mac)).fetchone())


def roaming_config(site_id):
    """Server-only identity mapping, next to the selected database (isolated in tests)."""
    configs = app.config.get('PPSK_SYNC_BINDINGS')
    if configs is None:
        path = Path(DB_PATH).resolve().parent/'ppsk-sync.json'
        if not path.exists():
            return None
        try:
            configs = json.loads(path.read_text(encoding='utf-8'))
        except (OSError,ValueError):
            raise WirelessValidation('Roaming configuration is unavailable; no password change was sent.') from None
    if not isinstance(configs,dict):
        raise WirelessValidation('Roaming configuration is invalid; no password change was sent.')
    selected = configs.get(site_id)
    if selected is None:
        return None
    if not isinstance(selected,dict):
        raise WirelessValidation('The site roaming binding is invalid.')
    if set(selected)!={'profile_id','profile_name','public_ssid'}:
        raise WirelessValidation('The server-side roaming binding fields are invalid.')
    return {'site_id':site_id,**selected}


def save_ppsk_sync_state(public,state,credential_digest):
    with db_connection() as db:
        record_ppsk_sync(db,public,state,credential_digest)


def mirrored_password_change(config,reader,binding,password,private_change):
    sites = [s for s in reader.list_sites() if s.get('siteId')==binding['site_id']]
    if len(sites)!=1:
        raise WirelessValidation('The private site is unavailable.')
    ap = read_site_ap(reader,sys.modules[__name__],sites[0],binding['ap_mac'],require_ready=True)
    if ap.raw['wlanId']!=binding['wlan_id'] or ap.entry(binding['ssid_id'])['ssidEntryId']!=binding['entry_id']:
        raise WirelessValidation('The private AP/SSID binding changed.')
    vlan = private_vlan(ap,binding['ssid_id'])
    links = ap_job_links(binding['site_id'],binding['ap_mac'])
    if any(j['resident_vlan']!=vlan for j in links):
        raise WirelessValidation('The saved apartment VLAN conflicts with the private SSID.')
    roaming_reader = PpskReader()
    if (getattr(roaming_reader,'omadac_id',None)!=getattr(reader,'omadac_id',None)
            or getattr(roaming_reader,'base_url',None)!=getattr(reader,'base_url',None)):
        raise WirelessValidation('Private and roaming controller identities disagree.')
    mirror = PpskMirror(roaming_reader,OmadaWriteClient,config)
    result,message = coordinated_change(mirror,binding,vlan,password,ppsk_state_secret(DB_PATH),
        private_change=private_change,
        verify_private=lambda:verify_private_key(reader,sys.modules[__name__],binding,vlan,password),
        save_state=save_ppsk_sync_state)
    return result,message


@contextmanager
def profile_password_window(site_id, ap_mac):
    # The normal page initializes this single-process queue manager. Do not
    # instantiate/recover a queue from a direct password-change request.
    with _PROVISIONERS_LOCK:
        manager = _PROVISIONERS.get(DB_PATH)
    if manager is None:
        raise WirelessValidation('Reload the Wireless page before changing a profile password.')
    # Block new enqueue/dispatch work while ownership is audited and the profile
    # is changed. Existing queued/running work at this site must already be idle.
    with manager.lock, site_configuration_lock(site_id):
        with db_connection() as db:
            active = db.execute('''SELECT 1 FROM provision_runs r JOIN unit_jobs j ON j.id=r.job_id
                WHERE j.site_id=? AND r.status IN ('queued','running') LIMIT 1''',(site_id,)).fetchone()
            assignments = db.execute('SELECT site_id FROM unit_jobs WHERE ap_confirmed_mac=?',(ap_mac,)).fetchall()
            active_ap = db.execute('''SELECT 1 FROM unit_jobs j JOIN provision_runs r ON r.job_id=j.id
                WHERE (j.ap_confirmed_mac=? OR j.ap_candidate_mac=?) AND r.status IN ('queued','running') LIMIT 1''',
                (ap_mac,ap_mac)).fetchone()
        if active or active_ap or len(assignments)>1 or any(j['site_id']!=site_id for j in assignments):
            raise WirelessValidation('Queued/running work or conflicting AP assignments block this profile password change. Wait until this site is idle.')
        yield


def save_site_ap(ap):
    links = ap_job_links(ap.site['siteId'], wireless_mac(ap.device['mac']))
    active = ap_has_active_job(ap.site['siteId'], wireless_mac(ap.device['mac']))
    ids = []
    with db_connection() as db:
        for ssid in ap.bases:
            values = ap.public(ssid, app.secret_key)
            if active or len(links)>1:
                values.update(can_toggle=0,can_edit=0,message='This AP has active or conflicting provisioning assignments; settings are read-only.')
            values['checked_at'] = datetime.now(timezone.utc).isoformat()
            columns = ','.join(values)
            updates = ','.join(f'{key}=excluded.{key}' for key in values if key not in ('site_id','ap_mac','ssid_id'))
            db.execute(f'INSERT INTO site_wireless ({columns}) VALUES ({",".join("?" for _ in values)}) '
                       f'ON CONFLICT(site_id,ap_mac,ssid_id) DO UPDATE SET {updates}', tuple(values.values()))
            ids.append(ssid)
        db.execute(f'DELETE FROM site_wireless WHERE site_id=? AND ap_mac=? AND ssid_id NOT IN ({",".join("?" for _ in ids)})',
                   (ap.site['siteId'],wireless_mac(ap.device['mac']),*ids))


def save_site_ap_error(site, device):
    ap_mac = wireless_mac(device['mac'])
    message = 'Current SSID configuration could not be read. AP may be offline, configuring, or inaccessible to the controller account.'
    with db_connection() as db:
        count = db.execute('SELECT COUNT(*) FROM site_wireless WHERE site_id=? AND ap_mac=?', (site['siteId'],ap_mac)).fetchone()[0]
        if not count:
            db.execute('INSERT INTO site_wireless(site_id,site_name,ap_mac,ap_name) VALUES (?,?,?,?)',
                       (site['siteId'],site['name'],ap_mac,device.get('name') or ap_mac))
        db.execute("UPDATE site_wireless SET enabled=NULL,revision='',can_toggle=0,can_edit=0,state='needs_review',message=?,ap_state=?,ap_name=?,site_name=?,checked_at=? WHERE site_id=? AND ap_mac=?",
                   (message,'Unavailable',device.get('name') or ap_mac,site['name'],datetime.now(timezone.utc).isoformat(),site['siteId'],ap_mac))


@wireless_views.post('/site-load')
def wireless_site_load():
    if not valid_action_token():
        return render_site_wireless('', 'The wireless form expired. Reload the page.')
    site_id = request.form.get('site_id') or session.get('wireless_site_id','')
    try:
        reader = OmadaClient()
        sites = [site for site in reader.list_sites() if site.get('siteId') and site.get('name')]
        if not sites:
            raise OmadaApiError('No visible sites.')
        if not site_id:
            with db_connection() as db:
                preferred = db.execute("SELECT site_id FROM unit_jobs WHERE site_id!='' GROUP BY site_id ORDER BY COUNT(*) DESC LIMIT 1").fetchone()
            site_id = str(preferred[0]) if preferred else sites[0]['siteId']
        matches = [site for site in sites if site['siteId']==site_id]
        if len(matches)!=1:
            if request.form.get('site_id'):
                return render_template('wireless.html',jobs=[],sites=sites,site_id='',site_mode=True,auto_load=False,
                                       notice='The selected site is no longer visible. Choose a site from the list.')
            site_id = sites[0]['siteId']
            matches = [sites[0]]
        site = matches[0]
        context = ReadContext(reader,sys.modules[__name__],site)
        aps = [device for device in context.devices if 'ap' in str(device.get('type','')).casefold() and device.get('mac')]
        seen = set()
        errors = 0
        for device in aps:
            ap_mac = wireless_mac(device['mac'])
            if ap_mac in seen:
                continue
            seen.add(ap_mac)
            try:
                save_site_ap(read_site_ap(reader,sys.modules[__name__],site,ap_mac,context=context))
            except Exception:
                errors += 1
                save_site_ap_error(site,device)
        with db_connection() as db:
            if seen:
                db.execute(f'DELETE FROM site_wireless WHERE site_id=? AND ap_mac NOT IN ({",".join("?" for _ in seen)})', (site_id,*seen))
            else:
                db.execute('DELETE FROM site_wireless WHERE site_id=?',(site_id,))
        session['wireless_site_id'] = site_id
        message = f'Loaded current wireless status for {len(seen)} APs in {site["name"]}.'
        if errors:
            message += f' {errors} AP(s) could not be fully read and are shown as unavailable.'
        return render_site_wireless(site_id,message,sites=sites)
    except Exception:
        # Never label previously cached data as a successful live load.
        return render_template('wireless.html',jobs=[],sites=[],site_id=site_id,site_mode=True,auto_load=False,
                               notice='The site lookup failed. Check controller connectivity and permissions, then reload the site.')


def site_target(target_id):
    with db_connection() as db:
        row = db.execute('SELECT * FROM site_wireless WHERE id=?',(target_id,)).fetchone()
    if not row:
        abort(404)
    return dict(row)


@wireless_views.post('/target/<int:target_id>/refresh')
def wireless_target_refresh(target_id):
    binding = site_target(target_id)
    if not valid_action_token():
        return render_site_wireless(binding['site_id'],'The wireless form expired. Reload the site.')
    try:
        reader = OmadaClient()
        sites = [site for site in reader.list_sites() if site.get('siteId')==binding['site_id']]
        if len(sites)!=1:
            raise OmadaApiError('The site changed.')
        ap = read_site_ap(reader,sys.modules[__name__],sites[0],binding['ap_mac'])
        save_site_ap(ap)
        message = 'Current AP and SSID status refreshed. No settings were changed.'
    except Exception:
        save_site_ap_error({'siteId':binding['site_id'],'name':binding['site_name']}, {'mac':binding['ap_mac'],'name':binding['ap_name']})
        message = 'Current AP status could not be read. Settings remain unavailable until a successful live check.'
    return render_site_wireless(binding['site_id'],message)


@wireless_views.post('/target/<int:target_id>/apply')
def wireless_target_apply(target_id):
    binding = site_target(target_id)
    if not valid_action_token():
        return render_site_wireless(binding['site_id'],'The wireless form expired. Reload the site.')
    submitted = False
    try:
        password = request.form.get('password','')
        config = roaming_config(binding['site_id']) if request.form.get('operation')=='settings' and password else None
        window = profile_password_window(binding['site_id'],binding['ap_mac']) if config else site_configuration_lock(binding['site_id'])
        with window:
            binding = site_target(target_id)
            links = ap_job_links(binding['site_id'],binding['ap_mac'])
            if (ap_has_active_job(binding['site_id'],binding['ap_mac']) or len(links)>1):
                raise OmadaApiError('Active or ambiguous AP assignment.')
            reader = OmadaClient()
            def mark_submitted():
                nonlocal submitted
                with db_connection() as db:
                    db.execute("UPDATE site_wireless SET revision='',state='applying',can_toggle=0,can_edit=0 WHERE site_id=? AND ap_mac=?",(binding['site_id'],binding['ap_mac']))
                    for job in links:
                        db.execute("INSERT INTO unit_wireless(job_id,managed,state,message) VALUES (?,1,'needs_review','Site wireless change pending verification.') ON CONFLICT(job_id) DO UPDATE SET managed=1,revision='',state='needs_review'",(job['id'],))
                submitted = True
            def mark_profile_submitted(profile_binding):
                current_links = ap_job_links(binding['site_id'],binding['ap_mac'])
                identities = lambda rows: sorted((j['id'],j['site_id'],j['ap_confirmed_mac'],j['resident_vlan']) for j in rows)
                if (identities(current_links)!=identities(links)
                        or any(j['resident_vlan']!=profile_binding['profile_vlan'] for j in current_links)):
                    raise WirelessValidation('The saved unit/AP/VLAN assignment conflicts with this profile; no password change was sent.')
                mark_submitted()
            def private_change():
                ap,message = apply_site_change(
                    reader,OmadaWriteClient,sys.modules[__name__],binding,request.form.get('revision',''),app.secret_key,
                    operation=request.form.get('operation',''),name=request.form.get('ssid_name',''),
                    password=password,confirmation=request.form.get('password_confirm',''),
                    enabled={'1':True,'0':False}.get(request.form.get('enabled')),on_submit=mark_submitted,
                    profile_password_change=ProfilePasswordChange(
                        reader,OmadaWriteClient,sys.modules[__name__],app.secret_key,
                        configuration_window=profile_password_window,on_submit=mark_profile_submitted))
                save_site_ap(ap)
                for job in links:
                    if not submitted:
                        with db_connection() as db:
                            db.execute("INSERT INTO unit_wireless(job_id,managed,state,message) VALUES (?,1,'needs_review','Site wireless state selected; verification pending.') ON CONFLICT(job_id) DO UPDATE SET managed=1,revision='',state='needs_review'",(job['id'],))
                    try:
                        snapshot = read_wireless(reader,sys.modules[__name__],job,ap.public(binding['ssid_id'],app.secret_key))
                        save_wireless_snapshot(job,snapshot,message,managed=True)
                    except Exception:
                        pass  # The durable managed/review guard remains in place.
                return ap,message
            if config:
                validate_settings(request.form.get('ssid_name',''),password,request.form.get('password_confirm',''))
                result,sync_message = mirrored_password_change(config,reader,binding,password,private_change)
                ap,message = result
                message += ' '+sync_message
            else:
                ap,message = private_change()
    except RoamingPending as exc:
        message = str(exc)
        with db_connection() as db:
            db.execute("UPDATE site_wireless SET revision='',can_toggle=0,can_edit=0,state='needs_review',message=? WHERE site_id=? AND ap_mac=?",
                       (message,binding['site_id'],binding['ap_mac']))
    except WirelessValidation as exc:
        message = str(exc)
    except WirelessRejected as exc:
        # This exception contains only allowlisted numeric diagnostics, never
        # controller text or the submitted password. A rejection is distinct
        # from an uncertain transport/verification outcome.
        message = str(exc) + ' Reload current status before another attempt.'
        with db_connection() as db:
            db.execute("UPDATE site_wireless SET revision='',can_toggle=0,can_edit=0,state='needs_review',message=? WHERE site_id=? AND ap_mac=?",
                       (message,binding['site_id'],binding['ap_mac']))
    except Exception:
        message = ('The wireless change may have applied but did not verify. Reload the site before retrying; no write was replayed.'
                   if submitted else 'Wireless settings changed or the AP is unavailable. Reload the site and review before applying.')
        with db_connection() as db:
            db.execute("UPDATE site_wireless SET revision='',can_toggle=0,can_edit=0,state='needs_review',message=? WHERE site_id=? AND ap_mac=?",
                       (message,binding['site_id'],binding['ap_mac']))
    return render_site_wireless(binding['site_id'],message)


@wireless_views.post('/<int:job_id>/refresh')
def wireless_refresh(job_id):
    if not valid_action_token():
        return redirect(url_for('wireless.wireless_page', notice='The wireless form expired. Reload and try again.'))
    try:
        job = completed_wireless_job(job_id)
        with site_configuration_lock(job['site_id']):
            job = completed_wireless_job(job_id)
            binding = wireless_binding(job)
            if binding:
                binding['entry_id'] = 0  # A fresh read may learn a regenerated entry ID for the same SSID/AP.
            snapshot = read_wireless(OmadaClient(), sys.modules[__name__], job, binding)
            message = 'Wireless status refreshed from the assigned AP. No settings were changed.'
            save_wireless_snapshot(job, snapshot, message)
    except Exception:
        # Neither API response bodies nor passwords belong in redirects/logs.
        with db_connection() as db:
            db.execute("UPDATE unit_wireless SET state='needs_review',revision='',message=? WHERE job_id=?",
                       ('Wireless status could not be verified. Check the unit/AP assignment and device readiness.', job_id))
        message = 'Wireless status could not be verified. Check that provisioning is complete and the assigned AP is ready with its original resident VLAN/WLAN group.'
    return redirect(url_for('wireless.wireless_page', notice=message))


@wireless_views.post('/<int:job_id>/apply')
def wireless_apply(job_id):
    if not valid_action_token():
        return redirect(url_for('wireless.wireless_page', notice='The wireless form expired. Reload and try again.'))
    submitted = False
    operation = request.form.get('operation', '')
    password = request.form.get('password', '')
    confirmation = request.form.get('password_confirm', '')
    try:
        if operation == 'settings':
            validate_settings(request.form.get('ssid_name', ''), password, confirmation)
        job = completed_wireless_job(job_id)
        config = roaming_config(job['site_id']) if operation=='settings' and password else None
        window = profile_password_window(job['site_id'],job['ap_confirmed_mac']) if config else site_configuration_lock(job['site_id'])
        with window:
            job = completed_wireless_job(job_id)
            binding = wireless_binding(job)
            reader = OmadaClient()
            def mark_submitted():
                nonlocal submitted
                with db_connection() as db:
                    db.execute("UPDATE unit_wireless SET managed=1,state='applying',revision='',message='Applying wireless settings; read-back pending.' WHERE job_id=?", (job_id,))
                submitted = True
            def private_change():
                snapshot, message = apply_wireless_change(
                    reader, OmadaWriteClient, sys.modules[__name__], job, binding,
                    request.form.get('revision', ''), app.secret_key, operation=operation,
                    name=request.form.get('ssid_name', ''), password=password, confirmation=confirmation,
                    enabled={'1': True, '0': False}.get(request.form.get('enabled')),on_submit=mark_submitted)
                save_wireless_snapshot(job, snapshot, message, managed=True)
                return snapshot,message
            if config:
                before = read_wireless(reader,sys.modules[__name__],job,binding)
                sites = [s for s in reader.list_sites() if s.get('siteId')==job['site_id']]
                if len(sites)!=1:
                    raise WirelessValidation('The selected private site is unavailable.')
                ap = read_site_ap(reader,sys.modules[__name__],sites[0],job['ap_confirmed_mac'],require_ready=True)
                current = ap.public(before.ssid_id,app.secret_key)
                result,sync_message = mirrored_password_change(config,reader,current,password,private_change)
                snapshot,message = result
                message += ' '+sync_message
            else:
                snapshot,message = private_change()
    except RoamingPending as exc:
        message = str(exc)
        with db_connection() as db:
            db.execute("UPDATE unit_wireless SET state='needs_review',revision='',message=? WHERE job_id=?",(message,job_id))
    except WirelessValidation as exc:
        message = str(exc)  # Fixed validation text only; never echoes the input.
    except Exception:
        message = ('The wireless change may have applied, but verification did not complete. Refresh this unit before retrying; no automatic retry was sent.'
                   if submitted else 'Wireless settings could not be applied. Refresh and review the unit’s current settings and AP assignment before trying again.')
        with db_connection() as db:
            db.execute("UPDATE unit_wireless SET state='needs_review',revision='',message=? WHERE job_id=?", (message, job_id))
    return redirect(url_for('wireless.wireless_page', notice=message))


@provisioning_views.post('/queue')
def queue_batch():
    batch_text = request.form.get("batch", "")
    jobs, errors = parse_batch(batch_text)
    if not errors:
        existing = list_jobs(include_completed=True)
        existing_switches = {job["switch_mac"] for job in existing if job["switch_mac"]}
        existing_units = {
            (job["site_name"].casefold(), job["unit"].casefold())
            for job in existing if job["site_name"]
        }
        existing_unassigned_units = {
            job["unit"].casefold() for job in existing if not job["site_name"]
        }
        for job in jobs:
            if job["switch_mac"] and job["switch_mac"] in existing_switches:
                errors.append(f"Switch MAC {job['switch_mac']} is already saved. Check the Queue or Summary tab.")
            if (job["site_name"].casefold(), job["unit"].casefold()) in existing_units:
                errors.append(f"{job['unit']} is already saved for site {job['site_name']}. Check the Queue or Summary tab.")
            if job["unit"].casefold() in existing_unassigned_units:
                errors.append(f"{job['unit']} is already queued without a site. Assign a site to that row or remove it first.")

    if not errors:
        timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with db_connection() as connection:
            connection.executemany(
                """INSERT INTO unit_jobs
                   (site_name, building, apartment, unit, switch_name, switch_mac, ap_name,
                    resident_vlan, uplink_port, ap_port, status, created_at)
                   VALUES (:site_name, :building, :apartment, :unit, :switch_name, :switch_mac, :ap_name,
                           :resident_vlan, :uplink_port, :ap_port, 'prepared', :created_at)""",
                [dict(job, created_at=timestamp) for job in jobs],
            )
        return redirect(url_for("provisioning.index"))

    return render_template(
        "index.html",
        jobs=list_jobs(),
        errors=errors,
        batch_text=batch_text,
        max_concurrent_units=MAX_CONCURRENT_UNITS,
        notice="",
    ), 400


@provisioning_views.post('/queue/<int:job_id>/remove')
def remove_job(job_id):
    with db_connection() as connection:
        connection.execute("DELETE FROM unit_jobs WHERE id = ?", (job_id,))
    return redirect(url_for("provisioning.index"))


@provisioning_views.post('/queue/<int:job_id>/confirm-ap')
def confirm_ap_match(job_id):
    if not valid_action_token():
        return redirect(url_for('provisioning.index',notice='The confirmation form expired. Reload the page and try again.'))
    with db_connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        row = connection.execute("SELECT * FROM unit_jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return redirect(url_for("provisioning.index", notice="That queue item no longer exists."))
        job = dict(row)
        if (
            job["check_state"] != "connected"
            or job["ap_check_state"] not in ("ap_candidate_connected","ap_candidate_pending","ap_candidate_topology")
            or not job["ap_candidate_mac"]
        ):
            return redirect(url_for("provisioning.index", notice="Confirm the AP only after its configured-port match or topology MAC association is shown."))
        if connection.execute('SELECT 1 FROM unit_jobs WHERE id!=? AND ap_confirmed_mac=?',(job_id,job['ap_candidate_mac'])).fetchone():
            return redirect(url_for('provisioning.index',notice='This AP is already confirmed for another unit. Resolve that assignment first.'))
        latest=connection.execute('SELECT status FROM provision_runs WHERE job_id=? ORDER BY id DESC LIMIT 1',(job_id,)).fetchone()
        resume=bool(latest and latest['status']=='waiting')
        connection.execute(
            "UPDATE unit_jobs SET ap_confirmed_mac = ? WHERE id = ?",
            (job["ap_candidate_mac"], job_id),
        )
    if resume:
        try:
            get_provisioner().enqueue([job_id])
            return redirect(url_for('provisioning.index',notice=f"AP confirmed; {job['unit']} queued to continue provisioning."))
        except OmadaApiError as exc:
            return redirect(url_for('provisioning.index',notice=f'AP confirmed. Provisioning could not resume: {exc}'))
    return redirect(url_for("provisioning.index", notice=f"AP match confirmed for {job['unit']}. The next setup stage can now review this unit."))


def network_vlan_values(network):
    """Return VLAN IDs from Omada's single-VLAN or multi-VLAN LAN network fields."""
    purpose = network.get("purpose")
    try:
        if purpose is not None and int(purpose) != 0:
            return set()
    except (TypeError, ValueError):
        return set()

    def as_vlan(value):
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if 1 <= number <= 4094 else None

    vlan_type = network.get("vlanType")
    try:
        vlan_type = int(vlan_type) if vlan_type is not None else None
    except (TypeError, ValueError):
        vlan_type = None

    if vlan_type == 1:
        values = network.get("vlans") or ""
        if isinstance(values, list):
            tokens = values
        else:
            tokens = str(values).split(",")
        result = set()
        for token in tokens:
            token = str(token).strip()
            if not token:
                continue
            if "-" in token:
                parts = token.split("-", 1)
                start, end = as_vlan(parts[0].strip()), as_vlan(parts[1].strip())
                if start is not None and end is not None and start <= end:
                    result.update(range(start, end + 1))
            else:
                number = as_vlan(token)
                if number is not None:
                    result.add(number)
        return result

    for key in ("vlanId", "vlan_id", "vlan"):
        value = network.get(key)
        if isinstance(value, dict):
            value = value.get("vlanId", value.get("value"))
        number = as_vlan(value)
        if number is not None:
            return {number}
    return set()


def ssid_name(record):
    return str(record.get("name") or record.get("ssidName") or record.get("ssid") or "").strip()


def ssid_enabled_state(record):
    """Read the SSID activation flag; broadcast is a separate visibility setting."""
    for key in ("status", "enable", "enabled"):
        value = record.get(key)
        if isinstance(value, bool):
            return key, value
        if isinstance(value, int) and value in (0, 1):
            return key, bool(value)
    return None, None


def safe_ssid_summary(record, wlan_group_name="(unknown group)"):
    """Return non-secret SSID fields only; never include PSK/password data."""
    vlan_setting = record.get("vlanSetting")
    safe_vlan_setting = None
    if isinstance(vlan_setting, dict):
        custom = vlan_setting.get("customConfig")
        safe_vlan_setting = {
            "mode": vlan_setting.get("mode"),
            "vlan_id": custom.get("vlanId") if isinstance(custom, dict) else None,
        }
    return {
        "name": ssid_name(record),
        "id": record.get("id") or record.get("ssidId"),
        "wlan_group": wlan_group_name,
        "security": record.get("security"),
        "vlan_enable": record.get("vlanEnable"),
        "vlan_id": record.get("vlanId"),
        "vlan_setting": safe_vlan_setting,
        "enabled": ssid_enabled_state(record)[1],
        "enable_state_field": ssid_enabled_state(record)[0],
        "status": record.get("status"),
        "broadcast": record.get("broadcast"),
    }


def ap_wlan_group_reference(record):
    """Extract likely WLAN group fields without returning unrelated AP configuration."""
    for key in ("wlanGroupId", "wlanId", "wlanGroupName", "wlanGroup"):
        value = record.get(key)
        if isinstance(value, dict):
            group_id = value.get("id") or value.get("wlanGroupId") or value.get("wlanId")
            group_name = value.get("name") or value.get("wlanGroupName")
            if group_id or group_name:
                return str(group_id or ""), str(group_name or "")
        elif value:
            if key.lower().endswith("name"):
                return "", str(value)
            return str(value), ""
    return "", ""


def ap_wlan_override_entries(payload):
    """Extract override records from the AP WLAN override response without exposing secrets."""
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if not isinstance(payload, dict):
        return []
    for key in ("ssidOverrides", "ssidOverrideList", "overrideList", "data", "list"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def ap_wlan_override_name(entry):
    for key in ("ssidName", "name", "ssid", "globalSsid", "overrideSsidName"):
        value = entry.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def safe_ap_wlan_override(entry):
    """Return AP override state without SSID passwords or other secret material."""
    return {
        "ssid_entry_id": entry.get("ssidEntryId"),
        "name": ap_wlan_override_name(entry),
        "ssid_enable": entry.get("ssidEnable"),
        "override_ssid_enable": entry.get("overrideSsidEnable"),
        "override_vlan_enable": entry.get("overrideVlanEnable"),
        "vlan_enable": entry.get("vlanEnable"),
        "vlan_id": entry.get("vlanId"),
    }


def _record_id(record):
    return str(record.get("id") or record.get("ssidId") or "")


def _wlan_group_id(group):
    return str(group.get("id") or group.get("wlanId") or group.get("wlanGroupId") or "")


def _ssid_vlan(record):
    vlan = record.get("vlanId")
    if vlan is None:
        setting = record.get("vlanSetting")
        custom = setting.get("customConfig") if isinstance(setting, dict) else None
        vlan = custom.get("vlanId") if isinstance(custom, dict) else None
    return vlan


def apply_unit_wireless(job):
    with site_configuration_lock(job.get('site_id')):
        custom=verify_custom_ap_profile(job)
        if custom:return custom
        if managed_wireless_binding(job):
            return verify_managed_wireless(job)
        return _apply_unit_wireless(job)


def verify_custom_ap_profile(job, *, reader=None):
    with db_connection() as db:
        exists=db.execute('SELECT 1 FROM ap_profile_bindings WHERE site_id=? AND ap_mac=?',(job['site_id'],job['ap_confirmed_mac'])).fetchone()
    if not exists:return None
    return verify_ap_profile_binding(reader or OmadaClient(),sys.modules[__name__],job,ppsk_state_secret(DB_PATH))


def _apply_unit_wireless(job):
    """Provision and verify this unit's WLAN/AP stage; intentionally leaves switch and LAN changes untouched."""
    validate_unit_network(job["resident_vlan"], job["uplink_port"], job.get("ap_port", 8))
    reader = OmadaClient()
    site_matches = [site for site in reader.list_sites() if str(site.get("name") or "").strip().casefold() == str(job["site_name"]).strip().casefold()]
    if len(site_matches) != 1:
        raise OmadaApiError("The selected Omada site did not resolve to exactly one controller site.")
    site_id = str(site_matches[0].get("siteId") or "")
    if not site_id:
        raise OmadaApiError("The selected Omada site did not include a site ID.")
    if str(job.get("site_id") or "") != site_id:
        raise OmadaApiError("The selected site ID changed since the last check; rerun site and switch checks before applying.")

    devices = reader.list_site_devices(site_id)
    switch_matches = []
    ap_matches = []
    for device in devices:
        kind = str(device.get("type") or "").casefold()
        try:
            mac = normalize_mac(str(device.get("mac") or ""))
        except ValueError:
            mac = ""
        if "switch" in kind and ((job.get("switch_mac") and mac == normalize_mac(job["switch_mac"])) or (not job.get("switch_mac") and str(device.get("name") or "").casefold() == str(job["switch_name"]).casefold())):
            switch_matches.append(device)
        if "ap" in kind and mac == normalize_mac(job["ap_confirmed_mac"]):
            ap_matches.append(device)
    if len(switch_matches) != 1 or device_state(switch_matches[0])[0] != "connected":
        raise OmadaApiError("The unit switch is not uniquely connected at the selected site; no WLAN changes were made.")
    if len(ap_matches) != 1 or device_state(ap_matches[0])[0] != "connected":
        raise OmadaApiError("The confirmed unit AP is not uniquely connected at the selected site; no WLAN changes were made.")

    target_group_name = str(job["unit"])
    target_ssid = str(job["unit"])
    vlan = int(job["resident_vlan"])
    networks = [network for network in reader.list_lan_networks(site_id) if vlan in network_vlan_values(network)]
    if len(networks) != 1 or not (networks[0].get("id") or networks[0].get("networkId")):
        raise OmadaApiError(f"Resident VLAN {vlan} did not resolve to exactly one LAN network with an ID.")

    groups = reader.list_wlan_groups(site_id)
    target_groups = [group for group in groups if str(group.get("name") or "").strip().casefold() == target_group_name.casefold()]
    if len(target_groups) > 1:
        raise OmadaApiError("More than one WLAN group has the unit name; no changes were made.")
    payload = None
    if not target_groups:
        payload = resident_ssid_payload(target_ssid, vlan, os.getenv('DEFAULT_RESIDENT_WIFI_PASSWORD', ''))
    writer = OmadaWriteClient()
    created_group = False
    if target_groups:
        group_id = _wlan_group_id(target_groups[0])
        if not group_id:
            raise OmadaApiError("The existing unit WLAN group did not return an ID.")
    else:
        existing_ssids = [item for item in reader.list_site_ssids(site_id) if ssid_name(item).casefold() == target_ssid.casefold()]
        if existing_ssids:
            raise OmadaApiError("The target SSID name already exists elsewhere in the site; no WLAN group was created.")
        writer.create_wlan_group(site_id, target_group_name)
        created_group = True
        groups = reader.list_wlan_groups(site_id)
        target_groups = [group for group in groups if str(group.get("name") or "").strip().casefold() == target_group_name.casefold()]
        if len(target_groups) != 1 or not _wlan_group_id(target_groups[0]):
            raise OmadaApiError("WLAN group create returned, but the unique group ID was not confirmed by read-back.")
        group_id = _wlan_group_id(target_groups[0])

    all_ssids = reader.list_site_ssids(site_id)
    matching_ssids = [item for item in all_ssids if ssid_name(item).casefold() == target_ssid.casefold()]
    group_records = reader.list_ssids(site_id, group_id)
    group_ssids = [item for item in group_records if ssid_name(item).casefold() == target_ssid.casefold()]
    if matching_ssids and not any(str(item.get("wlanId") or item.get("wlanGroupId") or "") == group_id for item in matching_ssids):
        raise OmadaApiError("The target SSID name is already used by another WLAN group; stopped before SSID creation.")
    created_ssid = False
    if len(group_records) > 1:
        raise OmadaApiError("The target WLAN group contains more than one SSID; no AP assignment was made.")
    if group_records and not group_ssids:
        raise OmadaApiError("The target WLAN group already contains a differently named SSID; no changes were made.")
    if len(group_ssids) > 1:
        raise OmadaApiError("The target WLAN group contains duplicate target SSIDs; no AP assignment was made.")
    if not group_ssids:
        if matching_ssids:
            raise OmadaApiError("The SSID inventory found a name conflict that could not be tied to this group.")
        payload = payload or resident_ssid_payload(target_ssid, vlan, os.getenv('DEFAULT_RESIDENT_WIFI_PASSWORD', ''))
        writer.create_ssid(site_id, group_id, payload)
        created_ssid = True
        group_records = reader.list_ssids(site_id, group_id)
        group_ssids = [item for item in group_records if ssid_name(item).casefold() == target_ssid.casefold()]
        if len(group_records) != 1:
            raise OmadaApiError("The new WLAN group did not read back with exactly one SSID; AP assignment stopped.")
    if len(group_ssids) != 1 or not _record_id(group_ssids[0]):
        raise OmadaApiError("SSID create returned, but exactly one target record with an ID was not confirmed.")
    ssid_detail = reader.get_ssid_detail(site_id, group_id, _record_id(group_ssids[0]))
    if (
        ssid_name(ssid_detail).casefold() != target_ssid.casefold()
        or str(_ssid_vlan(ssid_detail)) != str(vlan)
        or ssid_detail.get("vlanEnable") is not True
        or ssid_detail.get("security") != 3
        or ssid_detail.get("broadcast") is not True
    ):
        raise OmadaApiError("SSID read-back did not confirm the target name, WPA-Personal security, broadcast, and VLAN mapping; AP assignment stopped.")
    if created_ssid:
        verify_created_resident_ssid(ssid_detail, payload)
        second_read = reader.get_ssid_detail(site_id, group_id, _record_id(group_ssids[0]))
        verify_created_resident_ssid(second_read, payload)

    ap_mac = normalize_mac(job["ap_confirmed_mac"])
    ap_detail = reader.get_ap_detail(site_id, ap_mac)
    current_group_id, _ = ap_wlan_group_reference(ap_detail)
    if not current_group_id:
        raise OmadaApiError("The AP's current WLAN group ID could not be read; no group assignment was made.")
    moved_ap = current_group_id != group_id
    if moved_ap:
        writer.assign_ap_wlan_group(site_id, ap_mac, group_id)

    target_entry = None
    entries = []
    verified_group_id = ""
    for attempt in range(15):
        current_ap = reader.get_ap_detail(site_id, ap_mac)
        verified_group_id, _ = ap_wlan_group_reference(current_ap)
        entries = ap_wlan_override_entries(reader.get_ap_wlan_override_config(site_id, ap_mac))
        named = [entry for entry in entries if ap_wlan_override_name(entry).casefold() == target_ssid.casefold()]
        if verified_group_id == group_id and len(named) == 1:
            target_entry = named[0]
            break
        if attempt < 14:
            time.sleep(2)
    try:
        if verified_group_id != group_id or target_entry is None:
            raise OmadaApiError("The AP did not return the assigned WLAN group and unique target override entry.")
        if len(entries) != 1 or target_entry.get("overrideSsidEnable") is True or target_entry.get("overrideVlanEnable") is True:
            raise OmadaApiError("The AP override list has unexpected entries or active overrides; refusing to change it.")
        entry_id = target_entry.get("ssidEntryId")
        if not isinstance(entry_id, int) or entry_id <= 0:
            raise OmadaApiError("The AP target override entry did not return a valid ssidEntryId.")
        if target_entry.get("ssidEnable") is not False:
            writer.patch_ap_wlan_override_config(site_id, ap_mac, [{
                "ssidEntryId": entry_id,
                "overrideSsidEnable": False,
                "overrideVlanEnable": False,
                "ssidEnable": False,
            }])
        final_ap = reader.get_ap_detail(site_id, ap_mac)
        final_group_id, _ = ap_wlan_group_reference(final_ap)
        final_entries = ap_wlan_override_entries(reader.get_ap_wlan_override_config(site_id, ap_mac))
        final_target = [entry for entry in final_entries if ap_wlan_override_name(entry).casefold() == target_ssid.casefold()]
        if final_group_id != group_id or len(final_target) != 1 or final_target[0].get("ssidEnable") is not False:
            raise OmadaApiError("Final AP read-back did not confirm the target group and ssidEnable=false.")
    except OmadaApiError:
        if moved_ap and current_group_id:
            try:
                writer.assign_ap_wlan_group(site_id, ap_mac, current_group_id)
            except OmadaApiError:
                pass
        raise
    actions = []
    if created_group:
        actions.append("created WLAN group")
    if created_ssid:
        actions.append("created SSID")
    if moved_ap:
        actions.append("assigned AP")
    if target_entry.get("ssidEnable") is not False:
        actions.append("disabled AP SSID")
    return f"WLAN/AP stage verified for {job['unit']}: group {target_group_name}, SSID VLAN {vlan}, AP SSID disabled. " + ("Actions: " + ", ".join(actions) + "." if actions else "No changes were needed.") + " Switch ports and resident network name were not changed."


def ensure_unit_resident_network(job):
    vlan, _ = validate_unit_network(job['resident_vlan'], job['uplink_port'], job.get('ap_port', 8))
    reader = OmadaClient()
    sites = [site for site in reader.list_sites() if str(site.get('name') or '').strip().casefold() == str(job['site_name']).strip().casefold()]
    if len(sites) != 1 or not sites[0].get('siteId') or str(sites[0]['siteId']) != str(job.get('site_id') or ''):
        raise OmadaApiError('The selected site ID did not verify; check the site before ensuring its resident network.')
    name = f"{job['unit']}_VLAN"
    return ensure_resident_network(reader, OmadaWriteClient, str(sites[0]['siteId']), vlan, name, vlan_values=network_vlan_values)


def apply_unit_resident_vlan_name(job):
    with site_configuration_lock(job.get('site_id')):
        return _apply_unit_resident_vlan_name(job)


def _apply_unit_resident_vlan_name(job):
    """Rename only the unique resident LAN object, preserving its existing config."""
    validate_unit_network(job["resident_vlan"], job["uplink_port"], job.get("ap_port", 8))
    reader = OmadaClient()
    sites = [
        site for site in reader.list_sites()
        if str(site.get("name") or "").strip().casefold() == str(job["site_name"]).strip().casefold()
    ]
    if len(sites) != 1:
        raise OmadaApiError("The selected Omada site did not resolve to exactly one controller site.")
    site_id = str(sites[0].get("siteId") or "")
    if not site_id or site_id != str(job.get("site_id") or ""):
        raise OmadaApiError("The selected site ID changed since the last check; rerun site and switch checks before applying.")

    networks = reader.list_lan_networks(site_id)
    vlan = int(job["resident_vlan"])
    matching = [network for network in networks if vlan in network_vlan_values(network)]
    if len(matching) != 1:
        raise OmadaApiError(f"Resident VLAN {vlan} did not resolve to exactly one LAN network; no rename was made.")
    network_id = str(matching[0].get("id") or matching[0].get("networkId") or "")
    if not network_id:
        raise OmadaApiError("The resident LAN network did not return an ID; no rename was made.")
    desired_name = f"{job['unit']}_VLAN"
    conflicts = [
        network for network in networks
        if str(network.get("name") or "").strip().casefold() == desired_name.casefold()
        and str(network.get("id") or network.get("networkId") or "") != network_id
    ]
    if conflicts:
        raise OmadaApiError("Another LAN network already uses the target name; no rename was made.")

    current = reader.get_lan_network_detail(site_id, network_id)
    if str(current.get("id") or "") != network_id:
        raise OmadaApiError("LAN network detail did not confirm the selected network ID; no rename was made.")
    if vlan not in network_vlan_values(current):
        raise OmadaApiError(f"LAN network detail did not confirm VLAN {vlan}; no rename was made.")
    if current.get("purpose") != 0:
        raise OmadaApiError("The selected resident network is not confirmed as a VLAN network; no rename was made.")
    igmp_snoop = current.get("igmpSnoopEnable")
    if not isinstance(igmp_snoop, bool):
        raise OmadaApiError("LAN network detail omitted igmpSnoopEnable; no rename was made.")

    if str(current.get("name") or "").strip().casefold() == desired_name.casefold():
        return f"Resident VLAN name verified for {job['unit']}: {desired_name}; VLAN {vlan} and existing settings are unchanged. No write was needed."

    try:
        current_vlan_type = int(current.get("vlanType"))
        current_vlan = int(current.get("vlan"))
    except (TypeError, ValueError) as exc:
        raise OmadaApiError("The resident network did not return its single-VLAN fields; no rename was made.") from exc
    if current_vlan_type != 0 or current_vlan != vlan:
        raise OmadaApiError("The resident network is not a single-VLAN object with the expected VLAN field; no rename was made.")
    device_type = current.get("deviceType")
    if not isinstance(device_type, int):
        raise OmadaApiError("LAN network detail omitted its deviceType; no rename was made.")

    lan_network = {"name": desired_name, "deviceType": device_type, "igmpSnoopEnable": igmp_snoop}
    network_fields = (
        "vlanType", "vlans", "vlan", "gatewaySubnet", "domain", "mldSnoopEnable",
        "dhcpL2RelayEnable", "dhcpGuard", "dhcpv6Guard", "arpDetectionEnable", "isolation",
        "qosQueueEnable", "queueId", "deviceMac", "stackId", "ip", "mode", "vrfId",
        "dhcpServer", "dhcpRelay", "subnetOverrideEnable",
    )
    for field in network_fields:
        if field in current and current[field] is not None:
            lan_network[field] = current[field]
    ipv6_config = current.get("lanNetworkIpv6Config")
    if ipv6_config is None:
        ipv6_config = current.get("lanNeworkIpv6Config")
    if ipv6_config is not None:
        lan_network["lanNetworkIpv6Config"] = ipv6_config
    dhcp_settings = current.get("dhcpSettings")
    if isinstance(dhcp_settings, dict):
        allowed_dhcp_fields = {
            "enable", "ipRangePool", "dhcpns", "priDns", "sndDns", "leasetime",
            "gateway", "dhcpNextServer", "options",
        }
        lan_network["dhcpSettings"] = {
            key: value for key, value in dhcp_settings.items()
            if key in allowed_dhcp_fields and value is not None
        }

    writer = OmadaWriteClient()
    try:
        check_response = writer.check_lan_network(site_id, network_id, {
            "lanNetwork": lan_network,
            "deviceConfig": {},
        })
    except OmadaApiError as exc:
        raise OmadaApiError(f"Omada's staged network check failed: {exc}") from exc
    checked = check_response.get("result")
    if not isinstance(checked, dict):
        raise OmadaApiError("Omada's network-change check did not return a review result; no rename was confirmed.")
    checked_network = checked.get("lanNetwork")
    checked_device_config = checked.get("deviceConfig")
    if not isinstance(checked_network, dict) or not isinstance(checked_device_config, dict):
        raise OmadaApiError("Omada's network-change check omitted the LAN or device configuration; no rename was confirmed.")

    if checked_network.get("name") != desired_name or vlan not in network_vlan_values(checked_network):
        raise OmadaApiError("Omada's network-change check did not retain the target name and VLAN; no rename was confirmed.")
    affected_devices = checked.get("affectedDeviceList") or []
    affected_stacks = checked.get("affectedStackList") or []
    if affected_devices or affected_stacks or int(checked.get("totalAffectedDeviceNum") or 0) > 0:
        raise OmadaApiError("Omada's network-change check reports affected devices; review the device impact before confirming the rename.")
    if checked.get("networkSegmentChanged") is True:
        raise OmadaApiError("Omada's network-change check reports a network-segment change; no rename was confirmed.")
    for field in ("deviceList", "tagIds", "internetPorts"):
        values = checked_device_config.get(field)
        if values:
            raise OmadaApiError(
                f"Omada's network-change check returned non-empty {field}; review device bindings before confirming."
            )

    # The staged controller operation requires this second confirmation call.
    # Only send the unchanged LAN object and the controller-validated device config.
    confirm_network = {
        key: value for key, value in checked_network.items()
        if key in lan_network or key in {"name", "deviceType", "igmpSnoopEnable"}
    }
    confirm_device_config = {
        key: value for key, value in checked_device_config.items()
        if key in {"portIsolationEnable", "flowControlEnable", "tagIds", "deviceList", "internetPorts"}
    }
    try:
        writer.confirm_lan_network(site_id, network_id, {
            "lanNetwork": confirm_network,
            "deviceConfig": confirm_device_config,
        })
    except OmadaApiError as exc:
        raise OmadaApiError(f"Omada's staged network confirmation failed: {exc}") from exc
    updated = reader.get_lan_network_detail(site_id, network_id)
    if (
        str(updated.get("id") or "") != network_id
        or str(updated.get("name") or "").strip().casefold() != desired_name.casefold()
        or vlan not in network_vlan_values(updated)
    ):
        raise OmadaApiError("LAN network PATCH returned, but read-back did not confirm the new name with the same VLAN and network ID.")
    preserved_fields = (
        "purpose", "interfaceIds", "vlanType", "vlans", "application", "isolation", "vlan",
        "gatewaySubnet", "dhcpSettings", "domain", "igmpSnoopEnable", "fastLeaveEnable",
        "mldSnoopEnable", "dhcpv6Guard", "dhcpL2RelayEnable", "dhcpGuard", "lanNeworkIpv6Config",
        "allLan", "arpDetectionEnable", "qosQueueEnable", "queueId", "deviceType", "deviceMac",
        "stackId", "ip", "mode", "vrfId", "dhcpServer", "dhcpRelay", "subnetOverrideEnable",
    )
    changed_fields = [
        field for field in preserved_fields
        if field in current and updated.get(field) != current.get(field)
    ]
    if changed_fields:
        raise OmadaApiError(
            "LAN network read-back changed existing setting(s) " + ", ".join(changed_fields)
            + "; review the network before continuing."
        )
    return (
        f"Resident network renamed and verified: {desired_name}; VLAN {vlan} and network ID {network_id} are unchanged. "
        "The staged check and confirm flow reported no affected devices, and returned LAN settings were preserved."
    )


def apply_unit_switch_vlans(job, *, emit=None):
    """Apply only the target unit VLAN membership to switch ports, preserving other tags."""
    validate_unit_network(job["resident_vlan"], job["uplink_port"], job.get("ap_port", 8))
    reader = OmadaClient()
    sites = [
        site for site in reader.list_sites()
        if str(site.get("name") or "").strip().casefold() == str(job["site_name"]).strip().casefold()
    ]
    if len(sites) != 1:
        raise OmadaApiError("The selected Omada site did not resolve to exactly one controller site.")
    site_id = str(sites[0].get("siteId") or "")
    if not site_id or site_id != str(job.get("site_id") or ""):
        raise OmadaApiError("The selected site ID changed since the last check; rerun site and switch checks before applying.")

    devices = reader.list_site_devices(site_id)
    switch_matches = matches_job_device(job, [
        device for device in devices
        if "switch" in str(device.get("type") or "").casefold()
    ])
    if len(switch_matches) != 1 or device_state(switch_matches[0])[0] != "connected":
        raise OmadaApiError("The unit switch is not uniquely connected at the selected site; no VLAN changes were made.")
    switch_mac = normalize_mac(str(switch_matches[0].get("mac") or job.get("switch_mac") or ""))
    if not switch_mac:
        raise OmadaApiError("The connected switch did not return a MAC address; no VLAN changes were made.")

    # Hold the same-switch lock from the first port read through final verification.
    with site_configuration_lock(site_id), switch_apply_lock(site_id, switch_mac):
        plan = build_unit_switch_plan(reader, site_id, switch_mac, job)
        if not plan.changes:
            return f"Switch VLANs verified for {job['unit']}; all target port memberships already match. No write was needed."
        completed = execute_switch_plan(reader, OmadaWriteClient(), site_id, switch_mac, plan,emit=emit)
    return (
        f"Switch VLANs applied and verified for {job['unit']} ({switch_mac}). "
        f"Updated port(s): {', '.join(map(str, dict.fromkeys(completed)))}. "
        "Uplink VLAN 102 native/untagged settings and existing tagged memberships were preserved. "
        "Device names and resident network name were not changed."
    )


def build_unit_switch_plan(reader, site_id, switch_mac, job, *, networks=None, retained_ap_ports=None):
    """Use the same strict planner for preview and execution."""
    vlan, uplink = validate_unit_network(job["resident_vlan"], job["uplink_port"], job.get("ap_port", 8))
    if retained_ap_ports is None:
        retained_ap_ports=retained_ap_ports_for_job(sys.modules[__name__],job)
    if networks is None:
        networks = reader.list_lan_networks(site_id)

    def unique_network_id(number):
        matches = [network for network in networks if number in network_vlan_values(network)]
        if len(matches) != 1 or network_vlan_values(matches[0]) != {number}:
            raise OmadaApiError(f"VLAN {number} must resolve to exactly one single-VLAN LAN network.")
        network_id = str(matches[0].get("id") or matches[0].get("networkId") or "")
        if not network_id:
            raise OmadaApiError(f"VLAN {number} did not return a network ID.")
        return network_id

    # Default VLAN 1 is an interface network (purpose=1), so it is deliberately
    # resolved separately from resident/management VLAN-only objects.
    defaults = [
        network for network in networks
        if network.get("vlan") == 1 and network.get("vlanType") == 0
        and network.get("purpose") in (0, 1)
    ]
    default_network_id = str(defaults[0].get("id") or defaults[0].get("networkId") or "") if len(defaults) == 1 else None
    rows=reader.get_switch_port_configuration(site_id,switch_mac)
    prepare_allow_all=False
    if default_network_id and any(int(row.get('port',0)) in ({*range(2,8),int(job.get('ap_port',8))}-{uplink,8})
            and row.get('nativeNetworkId')==default_network_id and row.get('networkTagsSetting')==0
            and row.get('tagNetworkIds')==[] and row.get('untagNetworkIds')==[]
            and row.get('profileVlanOverrideEnable') is True for row in rows):
        inventory=reader.list_switch_network_inventory(site_id,switch_mac)
        if not isinstance(inventory,list):raise OmadaApiError('Switch VLAN capacity inventory is unreadable.')
        present={1}  # Agile reserves Default VLAN 1 even when inventory omits it.
        for network in inventory:
            values=network_vlan_values(network)
            if not values:raise OmadaApiError('Switch VLAN capacity inventory has an unreadable VLAN.')
            present.update(values)
        prepare_allow_all=len(present | {102,112,vlan})>32
    return plan_switch_vlans(
        rows,
        resident_id=unique_network_id(vlan),
        management_ids={number: unique_network_id(number) for number in (102, 112)},
        uplink=uplink, ap_port=job.get("ap_port", 8), retained_ap_ports=retained_ap_ports,
        default_network_id=default_network_id,prepare_allow_all=prepare_allow_all,
    )


@provisioning_views.post('/queue/<int:job_id>/review')
def review_unit_setup(job_id):
    with db_connection() as connection:
        row = connection.execute("SELECT * FROM unit_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return redirect(url_for("provisioning.index", notice="That queue item no longer exists."))
    job = dict(row)
    if job["check_state"] != "connected" or not job["site_id"]:
        return redirect(url_for("provisioning.index", notice="Check and adopt the switch before reviewing this unit."))
    if not job["ap_confirmed_mac"] or job["ap_confirmed_mac"] != job["ap_candidate_mac"]:
        return redirect(url_for("provisioning.index", notice="Discover a unique AP match before reviewing this unit."))

    try:
        validate_unit_network(job["resident_vlan"], job["uplink_port"], job.get("ap_port", 8))
        client = OmadaClient()
        devices = client.list_site_devices(job["site_id"])
        switches = matches_job_device(job, devices)
        aps = [
            device for device in devices
            if str(device.get("type", "")).strip().casefold() == "ap"
            and normalize_mac(str(device.get("mac", ""))) == job["ap_confirmed_mac"]
        ]
        if len(switches) != 1 or device_state(switches[0])[0] != "connected":
            return redirect(url_for("provisioning.index", notice="The switch is no longer uniquely connected in the selected site. Recheck it before review."))
        if len(aps) != 1 or device_state(aps[0])[0] != "connected":
            return redirect(url_for("provisioning.index", notice="The selected AP is no longer uniquely connected in the selected site. Rescan before continuing."))

        networks = client.list_lan_networks(job["site_id"])
        groups = client.list_wlan_groups(job["site_id"])
        target_group_name = job["unit"]
        matching_groups = [g for g in groups if str(g.get("name", "")).strip().casefold() == target_group_name.casefold()]
        site_ssids = None
        site_ssid_error = None
        site_ssid_error_meta = {}
        site_ssid_response_meta = {}
        try:
            site_ssids = client.list_site_ssids(job["site_id"])
        except OmadaApiError as exc:
            site_ssid_error = str(exc)
            site_ssid_error_meta = dict(client.last_api_error_meta)
            site_ssid_response_meta = dict(client.last_response_meta)
        ap_detail = None
        ap_detail_error = None
        try:
            ap_detail = client.get_ap_detail(job["site_id"], job["ap_confirmed_mac"])
        except OmadaApiError as exc:
            ap_detail_error = str(exc)
        ap_override_config = None
        ap_override_error = None
        try:
            ap_override_config = client.get_ap_wlan_override_config(job["site_id"], job["ap_confirmed_mac"])
        except OmadaApiError as exc:
            ap_override_error = str(exc)
        switch_mac = normalize_mac(str(switches[0].get("mac", "")))

        lines = [
            "Read-only preflight completed. No controller changes were made.",
            f"Switch: {switches[0].get('name') or job['switch_name']} ({switch_mac}) is connected.",
            f"AP: {aps[0].get('name') or job['ap_confirmed_mac']} ({job['ap_confirmed_mac']}) is connected and confirmed for this unit.",
        ]
        proposed_changes = []
        plan_blockers = []
        plan_name_notes = []
        resident_network_safe = False
        resident_plan = None
        desired_switch_name = str(job.get("switch_name") or job["unit"])
        current_switch_name = str(switches[0].get("name") or "").strip()
        desired_ap_name = f"{job['unit']}_AP"
        current_ap_name = str(aps[0].get("name") or "").strip()

        def other_device_name_conflicts(desired_name, device_mac):
            conflicts = []
            for device in devices:
                if str(device.get("name") or "").strip().casefold() != desired_name.casefold():
                    continue
                try:
                    candidate_mac = normalize_mac(str(device.get("mac") or ""))
                except ValueError:
                    candidate_mac = ""
                if candidate_mac != device_mac:
                    conflicts.append(device)
            return conflicts

        for label, current_name, desired_name, device_mac in (
            ("Switch", current_switch_name, desired_switch_name, switch_mac),
            ("AP", current_ap_name, desired_ap_name, job["ap_confirmed_mac"]),
        ):
            if current_name.casefold() == desired_name.casefold():
                lines.append(f"{label} name: already matches {desired_name}.")
                plan_name_notes.append(f"{label} already uses {desired_name}; no rename needed.")
                continue
            name_conflicts = other_device_name_conflicts(desired_name, device_mac)
            if name_conflicts:
                conflict_labels = ", ".join(
                    f"{item.get('name') or '(unnamed)'} ({item.get('mac') or 'MAC unknown'})"
                    for item in name_conflicts
                )
                lines.append(f"{label} name: target {desired_name} is already used by {conflict_labels}; rename blocked.")
                plan_blockers.append(f"Target {label.lower()} name is already used by another site device.")
                plan_name_notes.append(f"{label} rename to {desired_name} is blocked by a site-wide name conflict.")
                continue
            proposed_changes.append(
                f"Rename {label.lower()} {current_name or '(unnamed)'} to {desired_name}."
            )
        try:
            resident_plan = plan_resident_network(
                networks, job['resident_vlan'], f"{job['unit']}_VLAN",
                vlan_values=network_vlan_values,
            )
            resident_network_safe = True
            if resident_plan.action == 'create':
                proposed_changes.append(f"Create resident network {resident_plan.name} with VLAN {resident_plan.vlan} and no port bindings.")
                lines.append(f"Resident VLAN {resident_plan.vlan} is missing. Create its VLAN-only network with final name {resident_plan.name}; DHCP/server configuration and device-port bindings remain unset.")
                plan_blockers.append('Create the resident VLAN before applying WLAN or switch configuration.')
            else:
                proposed_changes.append(f"Reuse resident network {resident_plan.current_name} for VLAN {resident_plan.vlan}; preserve its name and settings.")
                lines.append(f"Resident VLAN {resident_plan.vlan}: reuse {resident_plan.current_name} [{resident_plan.network_id}]. Preserve its existing name, ID, and settings; no rename is part of the normal setup flow.")
        except OmadaApiError as network_error:
            lines.append(f"Resident network plan blocked: {network_error}")
            plan_blockers.append(str(network_error))

        target_group_id = ""
        target_group_ssids = []
        exact_group_ssids = []
        target_group_read_ok = False
        target_ssid_vlan_ok = None
        target_ssid_basics_ok = None
        if len(matching_groups) == 1:
            target_group = matching_groups[0]
            target_group_id = str(target_group.get("id") or target_group.get("wlanId") or target_group.get("wlanGroupId") or "")
            if not target_group_id:
                lines.append(f"WLAN group: {target_group_name} exists, but Omada did not return its group ID; SSID lookup is unavailable.")
                plan_blockers.append("Target WLAN group exists but its ID is unavailable.")
            else:
                try:
                    target_group_ssids = client.list_ssids(job["site_id"], target_group_id)
                    target_group_read_ok = True
                    lines.append(
                        f"WLAN group: {target_group_name} exists [{target_group_id}] with "
                        f"{len(target_group_ssids)} SSID record(s)."
                    )
                    exact_group_ssids = [item for item in target_group_ssids if ssid_name(item).casefold() == job["unit"].casefold()]
                    if len(exact_group_ssids) > 1:
                        plan_blockers.append("The target WLAN group contains multiple SSIDs with the unit name.")
                    if exact_group_ssids:
                        for item in exact_group_ssids:
                            lines.append(
                                "Target SSID in this group: "
                                + str(safe_ssid_summary(item, target_group_name))
                                + ". Password fields are intentionally excluded."
                            )
                            vlan_values = set()
                            for key in ("vlanId", "vlan"):
                                value = item.get(key)
                                if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
                                    vlan_values.add(int(value))
                            setting = item.get("vlanSetting")
                            if isinstance(setting, dict):
                                custom = setting.get("customConfig")
                                if isinstance(custom, dict):
                                    value = custom.get("vlanId")
                                    if isinstance(value, int) or (isinstance(value, str) and value.isdigit()):
                                        vlan_values.add(int(value))
                            target_ssid_vlan_ok = item.get("vlanEnable") is True and job["resident_vlan"] in vlan_values
                            target_ssid_basics_ok = (
                                str(item.get("security", "")) == "3"
                                and item.get("broadcast") is True
                            )
                            if item.get("vlanEnable") is False or job["resident_vlan"] not in vlan_values:
                                lines.append(
                                    f"Target SSID VLAN check: needs review; expected VLAN {job['resident_vlan']}, "
                                    f"observed VLAN field(s) {sorted(vlan_values) or 'none'} and "
                                    f"vlanEnable={item.get('vlanEnable')} (no password was read or displayed)."
                                )
                            elif item.get("vlanEnable") is not True:
                                lines.append(
                                    f"Target SSID VLAN check: VLAN {job['resident_vlan']} is present, "
                                    "but Omada did not confirm vlanEnable=true."
                                )
                            else:
                                lines.append(f"Target SSID VLAN check: VLAN {job['resident_vlan']} is present and enabled.")
                        if target_ssid_vlan_ok is None or target_ssid_basics_ok is None:
                            plan_blockers.append("Target SSID settings could not be compared safely.")
                        elif not target_ssid_vlan_ok or not target_ssid_basics_ok:
                            proposed_changes.append(
                                f"Update the existing {job['unit']} SSID to security mode 3, broadcast enabled, "
                                f"and VLAN {job['resident_vlan']}; preserve its current password."
                            )
                        lines.append(
                            "The group SSID's broadcast setting is separate from the AP's per-WLAN Enable toggle shown in device Config > Wireless."
                        )
                    else:
                        lines.append(f"Target SSID: no SSID named {job['unit']} exists inside this WLAN group.")
                except OmadaApiError as exc:
                    lines.append(f"WLAN group SSID read failed ({exc}).")
                    plan_blockers.append("Could not read SSIDs inside the target WLAN group.")
        elif not matching_groups:
            lines.append(f"WLAN group: no group named {target_group_name} exists.")
        else:
            lines.append(f"WLAN group: multiple groups named {target_group_name} exist; manual conflict review required.")
            plan_blockers.append("Multiple WLAN groups have the target unit name.")

        sitewide_name_conflicts = []
        sitewide_name_check_clear = False
        if site_ssids is not None:
            inventory_source = client.last_site_ssid_source or {}
            if inventory_source.get("method") == "per-group fallback":
                lines.append(
                    "Site-wide SSID inventory source: read each WLAN group separately "
                    f"({inventory_source.get('group_count', 0)} group(s)); no password fields were read or displayed."
                )
            sitewide_name_conflicts = [item for item in site_ssids if ssid_name(item).casefold() == job["unit"].casefold()]
            if sitewide_name_conflicts:
                group_by_id = {
                    str(group.get("id") or group.get("wlanId") or group.get("wlanGroupId") or ""): str(group.get("name") or "(unnamed group)")
                    for group in groups
                }
                for item in sitewide_name_conflicts:
                    ssid_group_id = str(item.get("wlanId") or item.get("wlanGroupId") or "")
                    lines.append(
                        "Site-wide SSID name match: "
                        + str(safe_ssid_summary(item, group_by_id.get(ssid_group_id, "(group not identified)")))
                        + ". Password fields are intentionally excluded."
                    )
                sitewide_name_check_clear = bool(
                    len(exact_group_ssids) == 1
                    and target_group_id
                    and all(
                        str(item.get("wlanId") or item.get("wlanGroupId") or "") == target_group_id
                        for item in sitewide_name_conflicts
                    )
                )
                if not sitewide_name_check_clear:
                    plan_blockers.append("An SSID with the target name exists outside the verified target WLAN group.")
            else:
                lines.append(f"Site-wide SSID name check: no existing SSID named {job['unit']} was found.")
                sitewide_name_check_clear = True
        else:
            detail = ""
            if site_ssid_response_meta:
                detail = (
                    f" Response: HTTP {site_ssid_response_meta.get('status_code')}, "
                    f"{site_ssid_response_meta.get('content_type') or 'unknown content type'}."
                )
            if site_ssid_error_meta:
                detail += (
                    f" API error: code={site_ssid_error_meta.get('error_code')}; "
                    f"message={site_ssid_error_meta.get('message') or '(empty)'}; "
                    f"JSON fields={site_ssid_error_meta.get('response_fields') or 'none'}."
                )
            lines.append(
                f"Site-wide SSID name check unavailable ({site_ssid_error}).{detail} "
                "Do not create the SSID until checked manually."
            )
            plan_blockers.append("Site-wide SSID duplicate-name check is incomplete.")

        if not matching_groups and sitewide_name_check_clear and resident_network_safe:
            proposed_changes.append(f"Create WLAN group {target_group_name} with no cloned SSIDs.")
            proposed_changes.append(
                f"Create SSID {job['unit']} in that group with WPA2-Personal/AES on 2.4/5 GHz, broadcast enabled, "
                f"resident VLAN {job['resident_vlan']}, and the server-side default password."
            )
            lines.append("The AP's per-WLAN Enable toggle is a separate setting from this group's SSID broadcast flag.")
        elif len(matching_groups) == 1 and target_group_read_ok and not exact_group_ssids and sitewide_name_check_clear and resident_network_safe:
            proposed_changes.append(
                f"Create SSID {job['unit']} in WLAN group {target_group_name} with WPA2-Personal/AES on 2.4/5 GHz, "
                f"broadcast enabled, resident VLAN {job['resident_vlan']}, and the server-side default password."
            )
            lines.append("The AP's per-WLAN Enable toggle is a separate setting from this group's SSID broadcast flag.")

        ap_group_id, ap_group_name = ap_wlan_group_reference(ap_detail or {})
        ap_override_entries = ap_wlan_override_entries(ap_override_config)
        if not ap_group_id and not ap_group_name:
            ap_group_id, ap_group_name = ap_wlan_group_reference(aps[0])
        if ap_group_id or ap_group_name:
            assigned_group = next(
                (group for group in groups if ap_group_id and str(group.get("id") or group.get("wlanId") or group.get("wlanGroupId") or "") == ap_group_id),
                None,
            )
            resolved_name = str((assigned_group or {}).get("name") or ap_group_name or "(name not returned)")
            lines.append(
                f"AP WLAN group: {resolved_name} [{ap_group_id or 'ID not returned'}]; "
                + ("matches target group." if target_group_id and ap_group_id == target_group_id else "does not match the target group or target group is unresolved.")
            )
            if target_group_id and ap_group_id != target_group_id:
                proposed_changes.append(f"Assign AP {job['ap_confirmed_mac']} to WLAN group {target_group_name}.")
                proposed_changes.append(
                    f"After assignment, read the AP's WLAN override list and set `ssidEnable: false` for {job['unit']}, preserving its other override settings."
                )
                plan_blockers.append(
                    "The target AP override entry must be read after group assignment to resolve its ssidEntryId and preserve the current override flags before PATCH."
                )
            elif target_group_id and ap_group_id == target_group_id:
                matching_override_entries = [
                    entry for entry in ap_override_entries
                    if ap_wlan_override_name(entry).casefold() == job["unit"].casefold()
                ]
                if len(matching_override_entries) == 1:
                    override_entry = matching_override_entries[0]
                    lines.append(f"AP WLAN override: {safe_ap_wlan_override(override_entry)}")
                    if override_entry.get("ssidEnable") is True:
                        proposed_changes.append(
                            f"Set `ssidEnable: false` for the {job['unit']} AP override entry on AP {job['ap_confirmed_mac']}, preserving its other override settings."
                        )
                    elif override_entry.get("ssidEnable") is False:
                        lines.append("AP-specific SSID Enable state is already off.")
                    else:
                        proposed_changes.append(
                            f"Set `ssidEnable: false` for the {job['unit']} AP override entry on AP {job['ap_confirmed_mac']}, preserving its other override settings."
                        )
                        plan_blockers.append("The AP override record did not expose a boolean ssidEnable value.")
                elif ap_override_error:
                    lines.append(f"AP WLAN override read failed ({ap_override_error}).")
                    plan_blockers.append("Could not read AP WLAN overrides to resolve the target SSID entry.")
                elif not ap_override_entries:
                    lines.append(
                        "AP WLAN override read returned no recognized SSID entries; inspect its response shape before proposing an override."
                    )
                    plan_blockers.append("AP WLAN override response did not contain a recognized entry list.")
                else:
                    lines.append(
                        "AP WLAN override entries did not contain exactly one row matching the target SSID name; "
                        f"safe entries={ [safe_ap_wlan_override(entry) for entry in ap_override_entries] }."
                    )
                    plan_blockers.append("Could not uniquely match the target SSID to one AP override entry.")
            if target_group_id and ap_group_id == target_group_id and not exact_group_ssids:
                plan_blockers.append(
                    "The AP is already assigned to the target WLAN group; create the SSID only after the per-AP WLAN Enable state can be set and verified."
                )
            elif not target_group_id and not matching_groups and sitewide_name_check_clear:
                proposed_changes.append(
                    f"After creating WLAN group {target_group_name}, assign AP {job['ap_confirmed_mac']} to it."
                )
                proposed_changes.append(
                    f"Then read the AP's WLAN override list and set `ssidEnable: false` for {job['unit']}, preserving the other override settings."
                )
                plan_blockers.append(
                    "The target AP override entry must be read after group assignment to resolve its ssidEntryId and preserve the current override flags before PATCH."
                )
            elif not target_group_id and matching_groups:
                plan_blockers.append("AP group assignment cannot be planned until the target WLAN group ID is resolved.")
        elif ap_detail_error:
            lines.append(f"AP WLAN group assignment could not be read ({ap_detail_error}); confirm it manually before applying a group change.")
            plan_blockers.append("AP WLAN group assignment could not be read.")
        else:
            ap_fields = sorted(str(key) for key in (ap_detail or aps[0]).keys())
            lines.append(
                "AP detail did not expose a recognized WLAN group field; "
                f"available AP detail fields={ap_fields}. Assignment remains unverified."
            )
            plan_blockers.append("AP WLAN group assignment is unresolved.")
        port_memberships_verified = False
        network_names = {
            str(network.get("id") or network.get("networkId")): str(network.get("name") or "(unnamed)")
            for network in networks
            if network.get("id") or network.get("networkId")
        }

        def describe_network_ids(values):
            if not isinstance(values, list):
                values = [values]
            return ", ".join(
                f"{network_names.get(str(value), 'unknown network')} [{value}]"
                for value in values
            ) or "none"

        port_preview_deferred = bool(resident_plan and resident_plan.action == 'create')
        if port_preview_deferred:
            lines.append('Switch port preview is deferred until the resident network exists. Ensure resident VLAN, then rerun this review to resolve and compare actual port memberships.')
        else:
            try:
                switch_plan = build_unit_switch_plan(client, job["site_id"], switch_mac, job, networks=networks)
                for number, config in sorted(switch_plan.baseline.items()):
                    lines.append(
                        f"Port {number}: native={describe_network_ids(config['nativeNetworkId'])}; "
                        f"tagged={describe_network_ids(config['tagNetworkIds'])}; "
                        f"additional untagged={describe_network_ids(config['untagNetworkIds'])}."
                    )
                lines.append(
                    f"Protected uplink port {switch_plan.uplink}: VLAN 102 native/untagged settings stay unchanged. "
                    "Every write is checked for port drift and verified against the management path."
                )
                for change in switch_plan.changes:
                    role = "uplink" if change.number == switch_plan.uplink else ("AP" if change.number in (8, int(job.get("ap_port", 8))) else "resident access")
                    proposed_changes.append(
                        f"Update port {change.number} ({role}): "
                        f"native={describe_network_ids(change.payload['nativeNetworkId'])}; "
                        f"tagged={describe_network_ids(change.payload['tagNetworkIds'])}; "
                        f"additional untagged={describe_network_ids(change.payload['untagNetworkIds'])}. "
                        "Preserve existing tagged memberships and uplink VLAN 102."
                    )
                port_memberships_verified = True
            except OmadaApiError as port_error:
                lines.append(f"Switch VLAN plan blocked: {port_error}")
                plan_blockers.append(str(port_error))
        if not port_memberships_verified and not port_preview_deferred:
            plan_blockers.append("Switch port membership comparison is not complete enough for a port-change plan.")
        lines.append("Proposed change plan (preview only; nothing will be written):")
        unique_proposals = list(dict.fromkeys(proposed_changes))
        if plan_name_notes:
            lines.append("Device naming checks:")
            lines.extend(f"  - {note}" for note in plan_name_notes)
        if unique_proposals:
            lines.extend(f"  {index}. {proposal}" for index, proposal in enumerate(unique_proposals, start=1))
        else:
            lines.append("  No changes were identified from the available read-back.")
        unique_blockers = list(dict.fromkeys(plan_blockers))
        if unique_blockers:
            lines.append("Plan blockers:")
            lines.extend(f"  - {blocker}" for blocker in unique_blockers)
        lines.append(
            "WLAN + AP changes can be applied separately after a fresh server-side recheck. "
            "Switch VLANs have a separate guarded apply action that rereads each target port, preserves existing tagged VLANs, and verifies every write. "
            "Ensure resident VLAN creates a missing network with no port bindings or reuses an existing network unchanged. "
            "Provision unit also adopts Pending devices and applies device names with verified read-back."
        )
        lines.append(
            "This is a read-only comparison. The report above shows the detected state and differences "
            "for the resident network, switch ports, WLAN group, site-wide SSID name, SSID settings, "
            "and AP group assignment where those reads succeeded. No controller changes were applied; "
            "a separate reviewed apply plan is the next stage."
        )
        set_review_summary(job_id, "\n".join(lines))
    except (OmadaApiError, ValueError) as exc:
        message = str(exc) if isinstance(exc, OmadaApiError) else "Omada returned a device record with an invalid MAC address."
        set_review_summary(job_id, f"Read-only preflight failed: {message}")

    return redirect(url_for("provisioning.index", notice=f"Read-only setup preflight finished for {job['unit']}."))


@provisioning_views.post('/queue/<int:job_id>/sync-hostname')  # Old forms are now read-only too.
@provisioning_views.post('/queue/<int:job_id>/check-hostname')
def sync_switch_hostname(job_id):
    destination = 'provisioning.completed_summary' if request.form.get('return_to') == 'summary' else 'provisioning.index'
    if not valid_action_token():
        return redirect(url_for(destination, notice='The hostname form expired. Reload the page and try again.'))
    with db_connection() as db:
        row = db.execute('SELECT * FROM unit_jobs WHERE id=?', (job_id,)).fetchone()
    if row is None:
        return redirect(url_for(destination, notice='That unit no longer exists.'))
    job = dict(row)
    try:
        with site_configuration_lock(job.get('site_id') or job['site_name']):
            service = OmadaProvisioningServices(sys.modules[__name__], lambda *args: None)
            service.resolve_site(job)
            message = service.check_hostname(job)
    except (OmadaApiError, ProvisioningSkip) as exc:
        message = f'DHCP hostname check did not complete for {job["unit"]}: {safe_message(exc)}'
    return redirect(url_for(destination, notice=message))


@provisioning_views.post('/queue/<int:job_id>/ensure-resident-network')
def ensure_resident_network_action(job_id):
    with db_connection() as connection:
        row = connection.execute('SELECT * FROM unit_jobs WHERE id = ?', (job_id,)).fetchone()
    if row is None:
        return redirect(url_for('provisioning.index', notice='That queue item no longer exists.'))
    job = dict(row)
    submitted = request.form.get('csrf_token', '')
    expected = session.get('csrf_token', '')
    if not expected or not secrets.compare_digest(submitted, expected):
        return redirect(url_for('provisioning.index', notice='The apply form expired. Reload the page and try again.'))
    if not job.get('site_id'):
        return redirect(url_for('provisioning.index', notice='Check the site before ensuring its resident VLAN.'))
    try:
        summary = ensure_unit_resident_network(job)
    except (OmadaApiError, ValueError) as exc:
        summary = f'Resident VLAN ensure did not complete: {exc}'
    set_review_summary(job_id, summary)
    return redirect(url_for('provisioning.index', notice=summary))


@provisioning_views.post('/queue/<int:job_id>/apply-wireless')
def apply_wireless(job_id):
    with db_connection() as connection:
        row = connection.execute("SELECT * FROM unit_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return redirect(url_for("provisioning.index", notice="That queue item no longer exists."))
    job = dict(row)
    if job.get("check_state") != "connected" or not job.get("site_id"):
        return redirect(url_for("provisioning.index", notice="Check the connected switch and site before applying WLAN changes."))
    if not job.get("ap_confirmed_mac") or job.get("ap_confirmed_mac") != job.get("ap_candidate_mac"):
        return redirect(url_for("provisioning.index", notice="Discover a unique AP match before applying WLAN changes."))
    submitted_token = request.form.get("csrf_token", "")
    expected_token = session.get("csrf_token", "")
    if not expected_token or not secrets.compare_digest(submitted_token, expected_token):
        return redirect(url_for("provisioning.index", notice="The apply form expired. Reload the page and try again."))
    try:
        summary = apply_unit_wireless(job)
    except (OmadaApiError, ValueError) as exc:
        summary = f"WLAN/AP stage did not complete: {exc}"
    set_review_summary(job_id, summary)
    return redirect(url_for("provisioning.index", notice=f"WLAN/AP apply finished for {job['unit']}. Review the result in the expanded row."))


@provisioning_views.post('/queue/<int:job_id>/apply-switch-vlans')
def apply_switch_vlans(job_id):
    with db_connection() as connection:
        row = connection.execute("SELECT * FROM unit_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return redirect(url_for("provisioning.index", notice="That queue item no longer exists."))
    job = dict(row)
    if job.get("check_state") != "connected" or not job.get("site_id"):
        return redirect(url_for("provisioning.index", notice="Check the connected switch and site before applying switch VLANs."))
    if not job.get("reviewed_at"):
        return redirect(url_for("provisioning.index", notice="Run the read-only setup review before applying switch VLANs."))
    submitted_token = request.form.get("csrf_token", "")
    expected_token = session.get("csrf_token", "")
    if not expected_token or not secrets.compare_digest(submitted_token, expected_token):
        return redirect(url_for("provisioning.index", notice="The apply form expired. Reload the page and try again."))
    try:
        summary = apply_unit_switch_vlans(job)
    except (OmadaApiError, ValueError) as exc:
        summary = f"Switch VLAN apply did not complete: {exc}"
    set_review_summary(job_id, summary)
    return redirect(url_for("provisioning.index", notice=f"Switch VLAN apply finished for {job['unit']}. Review the result in the expanded row."))


@provisioning_views.post('/queue/<int:job_id>/apply-vlan-name')
def apply_vlan_name(job_id):
    with db_connection() as connection:
        row = connection.execute("SELECT * FROM unit_jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return redirect(url_for("provisioning.index", notice="That queue item no longer exists."))
    job = dict(row)
    if job.get("check_state") != "connected" or not job.get("site_id"):
        return redirect(url_for("provisioning.index", notice="Check the connected switch and site before renaming the resident network."))
    if not job.get("reviewed_at"):
        return redirect(url_for("provisioning.index", notice="Run the read-only setup review before renaming the resident network."))
    submitted_token = request.form.get("csrf_token", "")
    expected_token = session.get("csrf_token", "")
    if not expected_token or not secrets.compare_digest(submitted_token, expected_token):
        return redirect(url_for("provisioning.index", notice="The apply form expired. Reload the page and try again."))
    try:
        summary = apply_unit_resident_vlan_name(job)
    except (OmadaApiError, ValueError) as exc:
        summary = f"Resident network rename did not complete: {exc}"
    set_review_summary(job_id, summary)
    return redirect(url_for("provisioning.index", notice=f"Resident network rename finished for {job['unit']}. Review the result in the expanded row."))


@provisioning_views.post('/queue/<int:job_id>/check')
def check_omada(job_id):
    with db_connection() as connection:
        row = connection.execute(
            "SELECT * FROM unit_jobs WHERE id = ?", (job_id,)
        ).fetchone()
    if row is None:
        return redirect(url_for("provisioning.index", notice="That queue item no longer exists."))
    job = dict(row)
    site_name = job["site_name"].strip()
    if not job["site_name"]:
        set_check_result(job_id, "site_required", "Assign an Omada site before checking this unit.", site_id="")
        return redirect(url_for("provisioning.index"))

    check_stage = "Omada site inventory"
    client = None
    try:
        client = OmadaClient()
        sites = client.list_sites()
        site_matches = [
            site for site in sites
            if str(site.get("name", "")).strip().casefold() == site_name.casefold()
        ]
        if not site_matches:
            set_check_result(
                job_id,
                "site_not_found",
                f'No Omada site exactly matches "{site_name}".',
                site_id="",
            )
            return redirect(url_for("provisioning.index"))
        if len(site_matches) > 1:
            set_check_result(
                job_id,
                "site_ambiguous",
                f'More than one Omada site matches "{site_name}". Select a unique site.',
                site_id="",
            )
            return redirect(url_for("provisioning.index"))

        site = site_matches[0]
        site_label = str(site.get("name") or site_name)
        site_id = str(site.get("siteId", "")).strip()
        if not site_id:
            raise OmadaApiError("The matched Omada site did not include a site ID.")
        check_stage = "site device inventory"
        devices = client.list_site_devices(site_id)

        matches, source, errors = discover_switch(client, job, site_id, devices, {})
        record_switch_discovery(job, site_id, site_label, matches, source, errors)
    except OmadaApiError as exc:
        message = omada_check_error_detail(client, exc, check_stage)
        set_check_result(job_id, "check_error", message)

    return redirect(url_for("provisioning.index"))


@provisioning_views.post('/queue/check-all')
def check_all_omada():
    jobs = [job for job in list_jobs() if not job['run_active']]
    if not jobs:
        return redirect(url_for("provisioning.index"))

    client = None
    check_stage = "Omada site inventory"
    try:
        client = OmadaClient()
        sites = client.list_sites()
    except OmadaApiError as exc:
        message = omada_check_error_detail(client, exc, check_stage)
        for job in jobs:
            set_check_result(job["id"], "check_error", message)
        return redirect(url_for("provisioning.index"))

    jobs_by_site = {}
    for job in jobs:
        site_name = job["site_name"].strip()
        if not site_name:
            set_check_result(
                job["id"], "site_required", "Assign an Omada site before checking this unit.", site_id=""
            )
            continue
        matches = [
            site for site in sites
            if str(site.get("name", "")).strip().casefold() == site_name.casefold()
        ]
        if not matches:
            set_check_result(
                job["id"], "site_not_found", f'No Omada site exactly matches "{site_name}".', site_id=""
            )
            continue
        if len(matches) > 1:
            set_check_result(
                job["id"], "site_ambiguous", f'More than one Omada site matches "{site_name}".', site_id=""
            )
            continue
        site = matches[0]
        site_id = str(site.get("siteId", "")).strip()
        if not site_id:
            set_check_result(job["id"], "check_error", "The matched Omada site did not include a site ID.", site_id="")
            continue
        jobs_by_site.setdefault(site_id, {"site": site, "jobs": []})["jobs"].append(job)

    discovery_cache = {}
    for site_id, group in jobs_by_site.items():
        site = group["site"]
        site_label = str(site.get("name") or "Selected site")
        check_stage = f'site device inventory for "{site_label}"'
        try:
            devices = client.list_site_devices(site_id)
        except OmadaApiError as exc:
            message = omada_check_error_detail(client, exc, check_stage)
            for job in group["jobs"]:
                set_check_result(job["id"], "check_error", message, site_id=site_id)
            continue

        for job in group["jobs"]:
            matches, source, errors = discover_switch(client, job, site_id, devices, discovery_cache)
            record_switch_discovery(job, site_id, site_label, matches, source, errors)

    return redirect(url_for("provisioning.index"))


@provisioning_views.post('/queue/<int:job_id>/check-ap')
def check_ap_on_port(job_id):
    with db_connection() as connection:
        row = connection.execute(
            "SELECT * FROM unit_jobs WHERE id = ?", (job_id,)
        ).fetchone()
    if row is None:
        return redirect(url_for("provisioning.index", notice="That queue item no longer exists."))
    job = dict(row)
    if not job["site_id"] or job["check_state"] not in ("connected", "listed"):
        set_ap_check_result(
            job_id,
            "switch_not_connected",
            "Run the site + switch check first and confirm the switch is connected before checking its AP port.",
        )
        return redirect(url_for("provisioning.index"))

    try:
        scan_ap_site(OmadaClient(), job["site_id"], [job])
    except OmadaApiError as exc:
        set_ap_check_result(job_id, "check_error", str(exc))

    return redirect(url_for("provisioning.index"))


def scan_ap_site(client, site_id, jobs):
    """Combine topology and switch-port evidence; never infer a physical port."""
    devices = client.list_site_devices(site_id)
    discovery_errors=[]
    try:
        links=topology_ap_links(client.get_site_topology(site_id))
        topology_status='topology checked'
    except OmadaApiError as exc:
        links=set()
        topology_status=f'topology unavailable ({exc})'
        discovery_errors.append(f'Topology read unavailable: {exc}')
    try:
        details = client.list_switch_port_details(site_id)
    except OmadaApiError as exc:
        details=[]
        discovery_errors.append(f'Switch port discovery unavailable: {exc}')
    inventory_by_mac = {}
    pending_loaded = False
    for device in devices:
        try:
            inventory_by_mac.setdefault(normalize_mac(str(device.get("mac", ""))), []).append(device)
        except ValueError:
            continue

    detail_by_mac = {}
    for detail in details:
        if str(detail.get("type", "")).strip().casefold() != "switch":
            continue
        try:
            detail_by_mac.setdefault(normalize_mac(str(detail.get("mac", ""))), []).append(detail)
        except ValueError:
            continue

    for job in jobs:
        job_id = job["id"]
        ap_port = validate_ap_port(job.get("ap_port", 8), job["uplink_port"])
        if job["check_state"] not in ("connected", "listed"):
            set_ap_check_result(
                job_id,
                "switch_not_connected",
                "Check this switch and confirm it is connected before scanning its AP port.",
            )
            continue
        switch_matches = matches_job_device(job, devices)
        if len(switch_matches) != 1:
            set_ap_check_result(
                job_id,
                "check_error",
                "Could not uniquely resolve this switch in the selected site's device inventory. Recheck site and switch first.",
            )
            continue
        switch = switch_matches[0]
        if device_state(switch)[0] != "connected":
            set_ap_check_result(job_id, "switch_not_connected", f"The switch is not connected in Omada yet; port {ap_port} cannot be queried.")
            continue
        try:
            switch_mac = normalize_mac(str(switch.get("mac", "")))
        except ValueError:
            set_ap_check_result(job_id, "check_error", "Omada's switch inventory record did not include a valid MAC address.")
            continue
        matching_details = detail_by_mac.get(switch_mac, [])
        if len(matching_details) > 1:
            set_ap_check_result(job_id, "check_error", "Omada did not return one unique switch detail record for this switch.")
            continue

        port_records = {}
        detail = matching_details[0] if matching_details else {}
        for field, source in (("clientList", "wired client"), ("downlinkList", "Omada downlink")):
            records = detail.get(field) or []
            if not isinstance(records, list):
                raise OmadaApiError(f"Omada returned an unexpected {field} response.")
            for item in records:
                if not isinstance(item, dict) or port_number(item) != ap_port:
                    continue
                try:
                    mac = normalize_mac(str(item.get("mac", "")))
                except ValueError:
                    continue
                if not mac:
                    continue
                port_records.setdefault(mac, {**item, "_source": source})

        port_records,port_verified,conflict=select_ap_evidence(switch_mac,port_records,links,ap_port=ap_port)
        if conflict:
            set_ap_check_result(job_id,'ap_match_conflict',conflict)
            continue
        if not port_records:
            message=f'No AP connection has appeared on port {ap_port} or in the topology MAC links yet.'
            if discovery_errors:message+=' '+' '.join(discovery_errors)
            set_ap_check_result(job_id, "ap_discovery_wait" if discovery_errors else "port8_empty", message)
            continue
        if len(port_records) > 1:
            summary = ", ".join(f'{item.get("name") or "unnamed"} ({mac})' for mac, item in list(port_records.items())[:4])
            set_ap_check_result(job_id, "port8_ambiguous", f"Multiple AP/port-{ap_port} candidate MACs are reported: {summary}. Resolve manually before assigning an AP.")
            continue

        candidate_mac, port_record = next(iter(port_records.items()))
        ap_matches = inventory_by_mac.get(candidate_mac, [])
        if not ap_matches and not pending_loaded:
            pending_loaded = True
            pending_by_mac = {}
            for pending in client.list_pending_devices(site_id):
                try:
                    mac=normalize_mac(str(pending.get('mac') or pending.get('name') or ''))
                except ValueError:
                    continue
                if mac and mac not in inventory_by_mac:
                    pending_by_mac.setdefault(mac,[]).append(pending)
            inventory_by_mac.update(pending_by_mac)
            ap_matches=inventory_by_mac.get(candidate_mac, [])
        if len(ap_matches) != 1:
            set_ap_check_result(
                job_id,
                "ap_not_in_inventory",
                f"Port {ap_port} reports {port_record.get('name') or candidate_mac} ({candidate_mac}) as a {port_record.get('_source', 'device')}, but it did not match one unique device in this site's inventory. Treat it as a candidate only.",
                candidate_mac,
                str(port_record.get("name") or ""),
            )
            continue
        ap = ap_matches[0]
        device_type = str(ap.get("type", "")).strip().casefold()
        candidate_name = str(ap.get("name") or port_record.get("name") or "")
        if device_type != "ap":
            set_ap_check_result(
                job_id,
                "port8_not_ap",
                f"Port {ap_port}'s downstream device {candidate_name or candidate_mac} ({candidate_mac}) is type {device_type or 'unknown'}, not an AP.",
                candidate_mac,
                candidate_name,
            )
            continue
        state, state_label = device_state(ap)
        ap_state = {"pending": "ap_candidate_pending", "connected": "ap_candidate_connected"}.get(state, "ap_candidate_other_state")
        if not port_verified:
            ap_state='ap_candidate_topology' if state=='connected' else 'ap_candidate_other_state'
        message=(f"Port {ap_port} MAC {candidate_mac} matched AP {candidate_name or candidate_mac} through {port_record.get('_source')} ({state_label})."
            if port_verified else f"Topology directly links switch {switch_mac} to AP {candidate_name or candidate_mac} ({candidate_mac}). The switch port is not reported yet; this match uses the unique direct MAC association.")
        message+=f' Discovery sources: {topology_status}; switch port table also checked.'
        set_ap_check_result(
            job_id,
            ap_state,
            message,
            candidate_mac,
            candidate_name,
        )
        if ap_state in ('ap_candidate_connected','ap_candidate_pending','ap_candidate_topology'):
            try:
                select_ap_match(job_id,candidate_mac,site_id=site_id,switch_mac=switch_mac)
            except OmadaApiError as exc:
                set_ap_check_result(job_id,'ap_match_conflict',str(exc),candidate_mac,candidate_name)


@provisioning_views.post('/queue/check-aps')
def check_all_aps():
    jobs = list_jobs()
    eligible = [job for job in jobs if not job['run_active'] and job["site_id"] and job["check_state"] in ("connected", "listed")]
    if not eligible:
        return redirect(url_for("provisioning.index", notice="No site-verified connected switches are ready for an AP scan."))

    groups = {}
    for job in eligible:
        groups.setdefault(job["site_id"], []).append(job)
    started = time.perf_counter()
    scanned = 0
    try:
        client = OmadaClient()
    except OmadaApiError as exc:
        return redirect(url_for("provisioning.index", notice=f"AP scan could not start: {exc}"))
    failed_sites = 0
    for site_id, site_jobs in groups.items():
        try:
            scan_ap_site(client, site_id, site_jobs)
            scanned += len(site_jobs)
        except OmadaApiError as exc:
            failed_sites += 1
            for job in site_jobs:
                set_ap_check_result(job["id"], "check_error", str(exc))
    elapsed = time.perf_counter() - started
    suffix = f" {failed_sites} site(s) could not be scanned." if failed_sites else ""
    return redirect(url_for("provisioning.index", notice=f"Scanned configured AP ports on {scanned} queued switches across {len(groups)} site(s) in {elapsed:.1f} seconds. Unique AP matches are selected automatically; conflicting matches need review.{suffix}"))


@provisioning_views.post('/queue/clear')
def clear_queue():
    if not valid_action_token():
        return redirect(url_for('provisioning.index',notice='The clear form expired. Reload the page and try again.'))
    get_provisioner()
    with db_connection() as connection:
        connection.execute('BEGIN IMMEDIATE')
        removed=connection.execute('''DELETE FROM unit_jobs
            WHERE NOT EXISTS (SELECT 1 FROM provision_runs r WHERE r.job_id=unit_jobs.id AND r.status IN ('queued','running'))
            AND COALESCE((SELECT status FROM provision_runs WHERE job_id=unit_jobs.id ORDER BY id DESC LIMIT 1),'')!='complete' ''').rowcount
        active=connection.execute("SELECT COUNT(DISTINCT job_id) FROM provision_runs WHERE status IN ('queued','running')").fetchone()[0]
    message=f"Cleared {removed} queue {'entry' if removed==1 else 'entries'}. Completed units remain in Summary."
    if active:
        message+=f" Kept {active} queued or running {'unit' if active==1 else 'units'}; cancel a queued run before removing it."
    return redirect(url_for("provisioning.index", notice=message))


@provisioning_views.post('/queue/<int:job_id>/site')
def assign_site(job_id):
    site_name = request.form.get("site_name", "").strip()
    if site_name:
        with db_connection() as connection:
            current = connection.execute(
                "SELECT unit FROM unit_jobs WHERE id = ?", (job_id,)
            ).fetchone()
            duplicate = connection.execute(
                "SELECT 1 FROM unit_jobs WHERE id != ? AND unit = ? AND lower(site_name) = lower(?)",
                (job_id, current["unit"], site_name),
            ).fetchone() if current else None
            if duplicate:
                return redirect(url_for("provisioning.index", notice="That unit is already queued for this site."))
            connection.execute(
                "UPDATE unit_jobs SET site_name = ?, site_id = '', check_state = '', check_message = '', checked_at = '' WHERE id = ?",
                (site_name, job_id),
            )
    return redirect(url_for("provisioning.index"))


@provisioning_views.post('/queue/<int:job_id>/ap-port')
def assign_ap_port(job_id):
    if not valid_action_token():
        return redirect(url_for('provisioning.index',notice='The AP-port form expired. Reload the page and try again.'))
    try:
        manager=get_provisioner()
        # Same ordering as the profile edit window: block enqueue while auditing.
        with manager.lock:
            from ap_port_settings import read_edit_job
            with db_connection() as db:
                read_edit_job(sys.modules[__name__],db,job_id)  # Deny ineligible requests before controller access.
            message=save_ap_port(sys.modules[__name__],OmadaClient(),job_id,request.form.get('ap_port',''),
                request.form.get('current_ap_port',''),request.form.get('run_id',''))
    except (OmadaApiError,ValueError) as exc:
        message=safe_message(exc) if isinstance(exc,OmadaApiError) else 'AP port must be an integer from 1 to 8.'
    return redirect(url_for('provisioning.index',notice=message))


if __name__ == '__main__':
    import socket
    with socket.socket() as listener_check:
        listener_check.settimeout(1)
        if listener_check.connect_ex(('127.0.0.1',5000))==0:
            raise SystemExit('Port 5000 is already in use. Keep one local app process running.')

register_ap_routes(sys.modules[__name__],wireless_views)
install_sections(app)
initialize_db()


if __name__ == "__main__":
    app.run(debug=False,use_reloader=False)
