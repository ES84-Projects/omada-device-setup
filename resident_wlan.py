"""Explicit profile for new resident SSIDs; no controller template is needed.

Enums come from the controller's CreateSsidOpenApiVO/SsidPskSettingOpenApiVO:
WPA-Personal=3, WPA2-PSK=2, AES=3, PMF disabled=3, 2.4/5 GHz band mask=3.
This profile is used only for creation; existing WLANs keep their settings.
"""

from omada_api import OmadaApiError
from switch_vlans import validate_unit_network


def resident_ssid_payload(name, vlan, password):
    vlan, _ = validate_unit_network(vlan, 1)
    if not isinstance(name, str) or not name or len(name.encode('utf-8')) > 32:
        raise OmadaApiError('The new resident SSID name must contain 1-32 UTF-8 bytes; no WLAN was created.')
    if (not isinstance(password, str) or not 8 <= len(password) <= 63
            or not password.isascii() or not password.isprintable()):
        raise OmadaApiError('DEFAULT_RESIDENT_WIFI_PASSWORD must be 8-63 printable ASCII characters; no SSID was created.')
    return {
        'name': name, 'security': 3,
        'pskSetting': {'securityKey': password, 'versionPsk': 2, 'encryptionPsk': 3,
                       'gikRekeyPskEnable': False},
        'guestNetEnable': False, 'vlanEnable': True, 'vlanId': vlan,
        'band': 3, 'broadcast': True, 'enable11r': False, 'deviceType': 1,
        'enable': True, 'hidePwd': True, 'mloEnable': False, 'pmfMode': 3,
    }


def verify_created_resident_ssid(actual, expected):
    """Verify readable profile fields without reporting passwords or raw values.

The API does not expose the create-only enable/hidePwd flags in detail reads.
The AP's effective ssidEnable is verified separately by the guarded AP stage.
"""
    fields = ('name', 'security', 'guestNetEnable', 'vlanEnable', 'vlanId', 'band',
              'broadcast', 'enable11r', 'mloEnable', 'pmfMode')
    if actual.get('vlanId') is None:
        setting = actual.get('vlanSetting')
        custom = setting.get('customConfig') if isinstance(setting, dict) else None
        if isinstance(custom, dict):
            actual = {**actual, 'vlanId':custom.get('vlanId')}
    actual_psk = actual.get('pskSetting')
    if not isinstance(actual_psk, dict):
        raise OmadaApiError('New SSID security settings are unreadable; AP assignment stopped.')
    matches = all(actual.get(key) == expected[key] and type(actual.get(key)) is type(expected[key])
                  for key in fields)
    matches = matches and all(actual_psk.get(key) == value and type(actual_psk.get(key)) is type(value)
                              for key, value in expected['pskSetting'].items())
    if not matches:
        raise OmadaApiError('New SSID read-back did not confirm the configured wireless profile; AP assignment stopped.')
