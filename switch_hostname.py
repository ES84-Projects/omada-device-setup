"""Read-only DHCP hostname checks for controller-managed Agile switches.

The generic switch-interface POST briefly echoed Option 12 but did not persist
it on ES208GP firmware 1.0.6. It must never be used as a hostname write path.
"""

from omada_api import OmadaApiError


HOSTNAME_UNAVAILABLE = (
    'Automatic DHCP hostname changes are unavailable for this controller/Agile switch combination. '
    'No persistent controller-mode write is verified. No switch settings were changed.'
)


def ready_switch(reader, job):
    if not job.get('site_id') or not job.get('switch_mac'):
        raise OmadaApiError('Check the site and switch identity before checking its DHCP hostname.')
    matches = [row for row in reader.list_site_devices(job['site_id'])
               if str(row.get('mac') or '').replace(':', '-').upper() == job['switch_mac']]
    if (len(matches) != 1 or 'switch' not in str(matches[0].get('type', '')).lower()
            or matches[0].get('status') != 1 or matches[0].get('detailStatus') != 14):
        raise OmadaApiError('Wait for the switch to finish upgrading/configuring before checking its DHCP hostname.')
    return matches[0]


def inspect_switch_hostname(reader, job):
    """Inspect actual Agile IP settings; never create a writer or change IPs."""
    ready_switch(reader, job)
    settings = reader.get_switch_management_settings(job['site_id'], job['switch_mac'])
    mac = str(settings.get('mac') or '').replace(':', '-').upper()
    if mac != job['switch_mac'] or settings.get('site') != job['site_id']:
        raise OmadaApiError('The management settings did not verify the selected switch and site.')
    ip = settings.get('ipSetting')
    if not isinstance(ip, dict) or ip.get('mode') != 'dhcp':
        raise OmadaApiError('The Agile management DHCP settings are unreadable or use static addressing.')
    # Presence in the generic /switches/{mac}/networks record is not evidence.
    hostname = ip.get('option12')
    if not isinstance(hostname, str) or not hostname.strip():
        return 'unavailable', HOSTNAME_UNAVAILABLE
    if hostname != job['unit']:
        return 'mismatch', (
            f'The Agile configuration reports DHCP hostname {hostname[:64]}; expected {job["unit"]}. '
            'Automatic hostname writes are disabled. No switch settings were changed.'
        )
    return 'observed', (
        f'The Agile configuration reports DHCP hostname {job["unit"]}. '
        'The MikroTik lease hostname has not been verified. No switch settings were changed.'
    )
