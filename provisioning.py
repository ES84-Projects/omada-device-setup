"""Reconcile one unit through resumable, verified provisioning stages."""

import os
from omada_api import OmadaApiError
from controller_coordination import site_configuration_lock


class ProvisioningWait(OmadaApiError):
    """A human/device prerequisite is outstanding; a fresh run can resume safely."""


class ProvisioningSkip(Exception):
    """An optional feature is unsupported; record that explicitly and continue."""


def safe_message(value):
    message = str(value)
    for key in ('DEFAULT_RESIDENT_WIFI_PASSWORD','OMADA_CLIENT_SECRET','OMADA_WRITE_CLIENT_SECRET','READ_ONLY_PASSWORD'):
        secret = os.getenv(key,'')
        if secret:
            message = message.replace(secret,'[redacted]')
    return message[:4000]


def provision_unit(job, services, emit):
    completed = set(job.get('_completed_stages', ()))

    def stage(key, operation):
        if key in completed:
            return
        emit(key, 'running', STAGES[key])
        try:
            result = operation()
        except ProvisioningSkip as exc:
            if key != 'hostname':
                raise  # Required provisioning stages cannot be silently skipped.
            emit(key, 'skipped', safe_message(exc))
            return
        emit(key, 'verified', safe_message(result or 'Verified.'))
        return result

    if completed:
        next_stage = next((key for key in WORKFLOW_STAGES if key not in completed), 'verify')
        emit('resume', 'running', f'Checking current safety prerequisites before resuming at {STAGES[next_stage]}.')
        with site_configuration_lock(job.get('site_id') or job.get('site_name'),
                on_wait=lambda:emit('resume','blocked','Waiting for the site configuration slot before resume safety checks.')):
            services.validate_resume(job, completed)
        emit('resume', 'verified', f'Resuming at {STAGES[next_stage]}; {len(completed)} completed stages retained.')

    stage('site', lambda: services.resolve_site(job))
    with site_configuration_lock(job.get('site_id') or job.get('site_name'),on_wait=lambda:emit('switch','blocked','Waiting for the site configuration slot; another unit is adopting/configuring.')):
        stage('switch', lambda: services.ensure_switch(job))
        stage('management', lambda: services.verify_management(job))
        stage('network', lambda: services.ensure_network(job))
        stage('ports', lambda: services.configure_ports(job))
        stage('switch_name', lambda: services.rename_switch(job))
        stage('hostname', lambda: services.configure_hostname(job))
    stage('ap_match', lambda: services.match_ap(job))
    with site_configuration_lock(job.get('site_id') or job.get('site_name'),on_wait=lambda:emit('ap','blocked','Waiting for the site configuration slot before AP setup.')):
        stage('ap', lambda: services.ensure_ap(job))
        stage('ap_name', lambda: services.rename_ap(job))
        stage('wireless', lambda: services.configure_wireless(job))
    stage('verify', lambda: services.verify_unit(job))


STAGES = {
    'queued':'Queued', 'site':'Verify site', 'switch':'Discover / adopt switch',
    'management':'Verify management VLAN 102', 'network':'Ensure resident VLAN',
    'ports':'Configure switch ports',
    'ap_poe':'AP port startup PoE cycle',
    'switch_name':'Name switch',
    'hostname':'DHCP hostname availability',
    'ap_match':'Discover AP · topology + configured port', 'ap':'Discover / adopt AP',
    'ap_name':'Name AP', 'wireless':'Configure WLAN and disable AP SSID',
    'verify':'Final read-back',
    'resume':'Check resume prerequisites',
}

# Keep legacy PoE labels readable in history, but never run that stage again.
WORKFLOW_STAGES = tuple(key for key in STAGES if key not in ('queued', 'ap_poe', 'resume'))
