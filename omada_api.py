"""Read-only client for the Omada Open API discovery and preflight stages."""

import os
import re
import threading
import time

import requests


_SITE_SSID_CACHE = {}
_SITE_SSID_CACHE_LOCK = threading.Lock()
_SITE_SSID_CACHE_TTL = 30
_SITE_SSID_SCAN_GROUP_LIMIT = 250
_TOPOLOGY_CACHE = {}
_TOPOLOGY_CACHE_LOCK = threading.Lock()


class OmadaApiError(RuntimeError):
    """Safe-to-display Omada API error; never contains credentials or response bodies."""


class OmadaTransportError(OmadaApiError):
    """Transport failed; a submitted mutation may nevertheless have completed."""


class _DeviceInventoryChanged(OmadaApiError):
    """A paginated device read was not a consistent inventory; discard it."""


def configured_timeout(key, default):
    try:return max(5,min(int(os.getenv(key,str(default))),180))
    except ValueError:return default


def read_transport(request, *args, **kwargs):
    """Retry only an explicitly read-only transport call, once, with spacing."""
    for attempt in range(2):
        try:return request(*args,**kwargs)
        except requests.exceptions.SSLError:raise
        except (requests.exceptions.Timeout,requests.exceptions.ConnectionError):
            if attempt:raise
            time.sleep(2)


class OmadaClient:
    def __init__(self):
        self.base_url = os.getenv("OMADA_API_BASE_URL", "").strip().rstrip("/")
        self.omadac_id = os.getenv("OMADA_CONTROLLER_ID", "").strip()
        self.client_id = os.getenv("OMADA_CLIENT_ID", "").strip()
        self.client_secret = os.getenv("OMADA_CLIENT_SECRET", "").strip()
        self.read_only_username = os.getenv("READ_ONLY_USERNAME", "").strip()
        self.read_only_password = os.getenv("READ_ONLY_PASSWORD", "")
        ca_bundle = os.getenv("OMADA_CA_BUNDLE", "").strip()
        self.verify_tls = ca_bundle or True
        self.timeout = configured_timeout('OMADA_READ_TIMEOUT_SECONDS',30)
        self.session = requests.Session()
        self._web_session = requests.Session()
        self._web_csrf_token = None
        self._token = None
        self._pending_reader = None
        self.last_port_select_meta = {}
        self.last_switch_detail_meta = {}
        self.last_api_error_meta = {}
        self.last_response_meta = {}
        self.last_site_ssid_source = {}
        missing = [
            label for label, value in (
                ("OMADA_API_BASE_URL", self.base_url),
                ("OMADA_CONTROLLER_ID", self.omadac_id),
                ("OMADA_CLIENT_ID", self.client_id),
                ("OMADA_CLIENT_SECRET", self.client_secret),
            ) if not value
        ]
        if missing:
            raise OmadaApiError("Configure these server-side settings first: " + ", ".join(missing))

    def _request(self, method, url, *, token=None, params=None, json=None):
        self.last_response_meta = {}
        self.last_api_error_meta = {}
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"AccessToken={token}"
        try:
            call = self.session.request if method.upper()!='GET' else lambda *a,**k:read_transport(self.session.request,*a,**k)
            response = call(
                method,
                url,
                headers=headers,
                params=params,
                json=json,
                timeout=self.timeout,
                verify=self.verify_tls,
            )
        except requests.exceptions.SSLError as exc:
            raise OmadaApiError(
                "TLS certificate validation failed. Trust the controller certificate or set OMADA_CA_BUNDLE."
            ) from exc
        except requests.exceptions.Timeout as exc:
            raise OmadaTransportError(f"The Omada controller did not respond before the {self.timeout} second timeout.") from exc
        except requests.exceptions.RequestException as exc:
            raise OmadaTransportError("Could not connect to the configured Omada API address.") from exc

        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        self.last_response_meta = {
            "status_code": response.status_code,
            "content_type": content_type or None,
        }
        # Keep controller diagnostics useful without retaining or displaying a
        # raw response body, which could contain configuration or credentials.
        try:
            error_payload = response.json()
        except ValueError:
            error_payload = None
        if isinstance(error_payload, dict):
            error_code = (
                error_payload.get("errorCode")
                or error_payload.get("code")
                or error_payload.get("status")
            )
            error_message = (
                error_payload.get("msg")
                or error_payload.get("message")
                or error_payload.get("error")
                or error_payload.get("detail")
            )
            if not response.ok or error_payload.get("errorCode") not in (None, 0):
                self.last_api_error_meta = {
                    "error_code": error_code,
                    "message": str(error_message or "")[:200],
                    "response_fields": sorted(str(key) for key in error_payload.keys())[:30],
                }
        if response.status_code in (401, 403):
            raise OmadaApiError("Omada rejected the request. Check the API credentials and site read permissions.")
        if response.status_code == 429:
            raise OmadaApiError("Omada rate-limited the read request. Wait briefly, then retry.")
        if not response.ok:
            raise OmadaApiError(f"Omada returned HTTP {response.status_code} for a read request.")
        if error_payload is None:
            status = response.status_code
            content = content_type or "unknown content type"
            raise OmadaApiError(
                f"Omada returned non-JSON content for a read request (HTTP {status}, {content})."
            )
        payload = error_payload
        if not isinstance(payload, dict):
            raise OmadaApiError("Omada returned an unexpected response format.")

        if payload.get("errorCode") not in (None, 0):
            self.last_api_error_meta = {
                "error_code": payload.get("errorCode"),
                "message": str(payload.get("msg", ""))[:200],
                "response_fields": sorted(str(key) for key in payload.keys())[:30],
            }
            raise OmadaApiError("Omada rejected the API request.")
        return payload

    def _access_token(self):
        if self._token:
            return self._token
        payload = self._request(
            "POST",
            f"{self.base_url}/openapi/authorize/token",
            params={"grant_type": "client_credentials"},
            json={
                "omadacId": self.omadac_id,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
        )
        token = (payload.get("result") or {}).get("accessToken")
        if not token:
            raise OmadaApiError("Omada did not return an access token. Check the controller ID and API credentials.")
        self._token = token
        return self._token

    def _get_pages(self, path):
        token = self._access_token()
        page = 1
        page_size = 100
        items = []
        total_rows = None
        while total_rows is None or len(items) < total_rows:
            payload = self._request(
                "GET",
                f"{self.base_url}{path}",
                token=token,
                params={"page": page, "pageSize": page_size},
            )
            result = payload.get("result") or {}
            if not isinstance(result, dict):
                raise OmadaApiError("Omada returned an unexpected list response.")
            data = result.get("data") or []
            if not isinstance(data, list):
                raise OmadaApiError("Omada returned an unexpected list response.")
            items.extend(item for item in data if isinstance(item, dict))
            if total_rows is None:
                total_rows = result.get("totalRows")
            if not data or len(data) < page_size:
                break
            page += 1
            if page > 100:
                raise OmadaApiError("Omada returned too many pages for a single read check.")
        return items

    def list_sites(self):
        return self._get_pages(f"/openapi/v1/{self.omadac_id}/sites")

    def list_site_devices(self, site_id):
        # The controller can reorder devices during adoption/rename. Never merge
        # overlapping pages or choose one duplicate: that can also hide a peer.
        # This endpoint documents up to 1000 rows, avoiding page boundaries for
        # ordinary sites. Larger sites still require complete, unique pages.
        for attempt in range(3):
            try:
                return self._read_site_device_pages(site_id)
            except _DeviceInventoryChanged:
                if attempt == 2:
                    raise _DeviceInventoryChanged(
                        'Device inventory changed between pages in the selected site. '
                        'A complete unique inventory could not be verified; check current state before retrying.'
                    ) from None
                time.sleep(0.25)

    def _read_site_device_pages(self, site_id):
        token = self._access_token()
        items = []
        seen = set()
        total_rows = None
        page_size = 1000
        for page in range(1, 101):
            payload = self._request(
                'GET', f'{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/devices',
                token=token, params={'page': page, 'pageSize': page_size},
            )
            result = payload.get('result')
            if not isinstance(result, dict):
                raise OmadaApiError('Omada returned an unreadable device inventory.')
            data, total = result.get('data'), result.get('totalRows')
            if (not isinstance(data, list) or type(total) is not int or total < 0
                    or any(not isinstance(row, dict) for row in data)):
                raise OmadaApiError('Omada returned an unreadable device inventory.')
            if total_rows is None:
                total_rows = total
            if total != total_rows:
                raise _DeviceInventoryChanged('Device inventory size changed between pages.')
            page_macs = set()
            for row in data:
                mac = str(row.get('mac') or row.get('deviceMac') or '').upper().replace(':', '').replace('-', '')
                if len(mac) != 12 or any(c not in '0123456789ABCDEF' for c in mac):
                    raise OmadaApiError('Omada device inventory contains an unreadable MAC.')
                if mac in page_macs:
                    raise OmadaApiError('Device MAC is ambiguous in the selected site.')
                page_macs.add(mac)
            if seen & page_macs:
                raise _DeviceInventoryChanged('Device inventory pages overlap.')
            seen.update(page_macs)
            items.extend(data)
            if len(items) == total_rows:
                return items
            if len(items) > total_rows or not data:
                raise _DeviceInventoryChanged('Device inventory is incomplete.')
        raise OmadaApiError('Omada returned too many pages for a device inventory read.')

    def get_site_topology(self, site_id, *, fresh=False):
        """Read connected topology; share successful reads across unit workers."""
        key=(self.base_url,self.omadac_id,self.client_id,str(site_id))
        with _TOPOLOGY_CACHE_LOCK:
            cached=_TOPOLOGY_CACHE.get(key)
            if not fresh and cached and time.monotonic()-cached[0]<10:
                return cached[1]
            payload=self._request('GET',f'{self.base_url}/openapi/v3/{self.omadac_id}/sites/{site_id}/topology',
                params={'filters.deviceStatus':'0'},token=self._access_token())
            result=payload.get('result')
            if not isinstance(result,dict) or not isinstance(result.get('topologyArray'),list):
                raise OmadaApiError('Omada returned an unexpected topology response.')
            _TOPOLOGY_CACHE[key]=(time.monotonic(),result)
            return result

    def list_pending_devices(self, site_id):
        """Viewer roles hide Pending devices; use provisioning auth for this GET."""
        return self._get_pending_pages(
            f"/openapi/v1/{self.omadac_id}/sites/{site_id}/grid/devices/pending"
        )

    def list_unassigned_devices(self):
        """Read the documented global unknown/unassigned inventory (not other sites' adopted devices)."""
        return self._get_pending_pages(f"/openapi/v1/{self.omadac_id}/devices/unknown-devices")

    def _get_pending_pages(self, path):
        self.last_api_error_meta = {}
        self.last_response_meta = {}
        if self._pending_reader is None:
            self._pending_reader = OmadaPendingReader()
        try:
            return self._pending_reader.read_inventory(path)
        finally:
            self.last_api_error_meta = dict(self._pending_reader.auth.last_api_error_meta)
            self.last_response_meta = dict(self._pending_reader.auth.last_response_meta)

    def list_lan_networks(self, site_id):
        return self._get_pages(f"/openapi/v2/{self.omadac_id}/sites/{site_id}/lan-networks")

    def get_lan_network_detail(self, site_id, network_id):
        payload = self._request(
            "GET",
            f"{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/lan-networks/{network_id}",
            token=self._access_token(),
        )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise OmadaApiError("Omada returned an unexpected LAN network detail response.")
        return result

    def list_lan_profiles(self, site_id):
        """Read site LAN/port profiles, including VLAN membership where exposed."""
        return self._get_pages(f"/openapi/v2/{self.omadac_id}/sites/{site_id}/lan-profiles")

    def list_wlan_groups(self, site_id):
        payload = self._request(
            "GET",
            f"{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/wireless-network/wlans",
            token=self._access_token(),
        )
        result = payload.get("result") or []
        if not isinstance(result, list):
            raise OmadaApiError("Omada returned an unexpected WLAN group list response.")
        return [item for item in result if isinstance(item, dict)]

    def list_ssids(self, site_id, wlan_id):
        return self._get_pages(
            f"/openapi/v1/{self.omadac_id}/sites/{site_id}/wireless-network/wlans/{wlan_id}/ssids"
        )

    def get_ssid_detail(self, site_id, wlan_id, ssid_id):
        payload = self._request(
            "GET",
            f"{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/wireless-network/"
            f"wlans/{wlan_id}/ssids/{ssid_id}",
            token=self._access_token(),
        )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise OmadaApiError("Omada returned an unexpected SSID detail response.")
        return result

    def list_site_ssids(self, site_id):
        """Read a site-wide SSID inventory, falling back to each WLAN group."""
        cache_key = (self.base_url, self.omadac_id, str(site_id))
        now = time.monotonic()
        with _SITE_SSID_CACHE_LOCK:
            cached = _SITE_SSID_CACHE.get(cache_key)
            if cached and now - cached["created"] < _SITE_SSID_CACHE_TTL:
                self.last_site_ssid_source = dict(cached["source"])
                self.last_api_error_meta = {}
                self.last_response_meta = {}
                return [dict(item) for item in cached["items"]]

            try:
                items = self._get_pages(
                    f"/openapi/v1/{self.omadac_id}/sites/{site_id}/wireless-network/ssids"
                )
                source = {"method": "site-wide endpoint", "group_count": None}
            except OmadaApiError as site_error:
                if self.last_response_meta.get("status_code") != 400:
                    raise
                groups = self.list_wlan_groups(site_id)
                if len(groups) > _SITE_SSID_SCAN_GROUP_LIMIT:
                    raise OmadaApiError(
                        "The site-wide SSID endpoint returned HTTP 400, and the fallback scan exceeds "
                        f"the safe limit of {_SITE_SSID_SCAN_GROUP_LIMIT} WLAN groups."
                    ) from site_error
                items = []
                for group in groups:
                    group_id = str(
                        group.get("id") or group.get("wlanId") or group.get("wlanGroupId") or ""
                    )
                    if not group_id:
                        raise OmadaApiError(
                            "The site-wide SSID endpoint returned HTTP 400, and a WLAN group lacked an ID; "
                            "the duplicate-name scan is incomplete."
                        ) from site_error
                    try:
                        group_items = self.list_ssids(site_id, group_id)
                    except OmadaApiError as group_error:
                        raise OmadaApiError(
                            "The site-wide SSID endpoint returned HTTP 400, and the per-group fallback "
                            "could not read every WLAN group."
                        ) from group_error
                    for item in group_items:
                        enriched = dict(item)
                        enriched.setdefault("wlanId", group_id)
                        items.append(enriched)
                source = {"method": "per-group fallback", "group_count": len(groups)}

            _SITE_SSID_CACHE[cache_key] = {
                "created": time.monotonic(),
                "items": [dict(item) for item in items],
                "source": dict(source),
            }
            self.last_site_ssid_source = source
            self.last_api_error_meta = {}
            return items

    def get_ap_detail(self, site_id, ap_mac):
        """Read one AP's Open API detail record without exposing it to the browser."""
        payload = self._request(
            "GET",
            f"{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/aps/{ap_mac}",
            token=self._access_token(),
        )
        result = payload.get("result")
        if not isinstance(result, dict):
            raise OmadaApiError("Omada returned an unexpected AP detail response.")
        return result

    def get_ap_wlan_override_config(self, site_id, ap_mac):
        """Read the per-AP WLAN override entries, including SSID entry IDs."""
        payload = self._request(
            "GET",
            f"{self.base_url}/openapi/v2/{self.omadac_id}/sites/{site_id}/aps/{ap_mac}/override",
            token=self._access_token(),
        )
        return payload.get("result")

    def list_switch_ports_overview(self, site_id):
        return self._get_pages(
            f"/openapi/v1/{self.omadac_id}/sites/{site_id}/switches/ports/overview"
        )

    def select_switch_port_details(self, site_id, switch_mac, ports):
        """Read detailed configuration for selected physical switch ports."""
        port_list = []
        seen = set()
        for port in ports:
            if isinstance(port, dict):
                item = {
                    "unit": int(port.get("unit", 0)),
                    "slot": int(port.get("slot", 0)),
                    "port": int(port["port"]),
                }
            else:
                item = {"unit": 0, "slot": 0, "port": int(port)}
            key = (item["unit"], item["slot"], item["port"])
            if key not in seen:
                seen.add(key)
                port_list.append(item)
        if not port_list:
            raise OmadaApiError("No switch port identifiers were available for the detail read.")
        payload = self._request(
            "POST",
            f"{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/switches/ports/select",
            token=self._access_token(),
            json={
                "switchList": [{"mac": switch_mac, "portList": port_list, "lagList": [], "stackId": "", "unit": 0}],
                "selectAll": False,
                "searchKey": "",
                "filters": {},
            },
        )
        result = payload.get("result") or []
        if not isinstance(result, list):
            raise OmadaApiError("Omada returned an unexpected selected switch port detail response.")
        self.last_port_select_meta = {
            "envelope_fields": sorted(str(key) for key in payload.keys()),
            "error_code": payload.get("errorCode"),
            "message": str(payload.get("msg", ""))[:160],
            "result_type": type(payload.get("result")).__name__,
            "result_count": len(result),
            "item_fields": sorted(str(key) for key in result[0].keys()) if result and isinstance(result[0], dict) else [],
        }
        return [item for item in result if isinstance(item, dict)]

    def list_switch_network_inventory(self, site_id, switch_mac):
        """Read VLANs present on the switch, including implicit Allow All members."""
        payload=self._request('GET',f'{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/switches/{switch_mac}/exist-network',token=self._access_token())
        result=payload.get('result')
        if not isinstance(result,dict) or not isinstance(result.get('data'),list):
            raise OmadaApiError('Switch VLAN inventory is unreadable; capacity cannot be verified.')
        rows=result['data']
        if type(result.get('totalRows')) is not int or result['totalRows']!=len(rows) or any(not isinstance(row,dict) for row in rows):
            raise OmadaApiError('Switch VLAN inventory is incomplete; capacity cannot be verified.')
        return rows

    def list_switch_interfaces(self, site_id, switch_mac):
        """Read the complete IP/interface configuration, not the VLAN inventory."""
        payload = self._request(
            'GET', f'{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/switches/{switch_mac}/networks',
            token=self._access_token(), params={'page': 1, 'pageSize': 100},
        )
        result = payload.get('result')
        if (not isinstance(result, dict) or not isinstance(result.get('data'), list)
                or type(result.get('totalRows')) is not int
                or result['totalRows'] != len(result['data'])
                or any(not isinstance(row, dict) for row in result['data'])):
            raise OmadaApiError('Switch interface read-back is incomplete; hostname was not changed.')
        return result['data']

    def get_switch_management_settings(self, site_id, switch_mac):
        """Read the actual Agile management settings used by the controller UI."""
        self._login_web_api()
        url = f'{self.base_url}/{self.omadac_id}/api/v2/sites/{site_id}/switches/es/{switch_mac}'
        try:
            response = read_transport(
                self._web_session.get, url,
                headers={'Csrf-Token': self._web_csrf_token, 'Content-Type': 'application/json'},
                timeout=self.timeout, verify=self.verify_tls,
            )
        except requests.exceptions.SSLError as exc:
            raise OmadaApiError('TLS certificate validation failed for the controller.') from exc
        except requests.exceptions.RequestException as exc:
            raise OmadaTransportError('Could not read the Agile switch management settings.') from exc
        self._parse_web_response(response)
        payload = response.json()
        result = payload.get('result')
        if payload.get('errorCode') != 0 or not isinstance(result, dict):
            raise OmadaApiError('Omada rejected the read-only Agile management settings request.')
        return {key: result[key] for key in ('mac', 'site', 'ipSetting', 'mvlanNetworkId') if key in result}

    def get_ap_wireless_settings(self, site_id, ap_mac):
        """Read complete AP override flags; secrets must remain server-side."""
        self._login_web_api()
        try:
            response = read_transport(
                self._web_session.get,
                f'{self.base_url}/{self.omadac_id}/api/v2/sites/{site_id}/eaps/{ap_mac}',
                headers={'Csrf-Token': self._web_csrf_token, 'Content-Type': 'application/json'},
                timeout=self.timeout, verify=self.verify_tls,
            )
        except requests.exceptions.SSLError:
            raise OmadaApiError('TLS certificate validation failed for the AP configuration read.') from None
        except requests.exceptions.RequestException:
            raise OmadaTransportError('Could not read the AP wireless configuration.') from None
        self._parse_web_response(response)
        payload = response.json()
        result = payload.get('result')
        if payload.get('errorCode') != 0 or not isinstance(result, dict):
            raise OmadaApiError('The controller could not provide the AP wireless configuration.')
        fields = ('mac','site','wlanId','ssidOverrides','mvlanEnable','mvlanNetworkId','ipSetting','ipv6Setting')
        return {key: result[key] for key in fields if key in result}

    def get_switch_detail(self, site_id, switch_mac):
        """Read the documented Agile Series switch detail resource without changing configuration."""
        self.last_api_error_meta = {}
        payload = self._request(
            "GET",
            f"{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/switches/es/{switch_mac}",
            token=self._access_token(),
        )
        result = payload.get("result")
        if isinstance(result, dict):
            result_fields = sorted(str(key) for key in result.keys())
            port_list = result.get("portList")
            port_count = len(port_list) if isinstance(port_list, list) else None
            port_fields = (
                sorted(str(key) for key in port_list[0].keys())
                if isinstance(port_list, list) and port_list and isinstance(port_list[0], dict)
                else []
            )
            port_records = [
                {
                    "port": item.get("port"),
                    "name": item.get("name"),
                    "profile_id": item.get("profileId"),
                    "profile_name": item.get("profileName"),
                    "profile_override": item.get("profileOverrideEnable"),
                    "lag_port": item.get("lagPort"),
                    "status": item.get("status"),
                }
                for item in port_list
                if isinstance(port_list, list) and isinstance(item, dict)
            ] if isinstance(port_list, list) else []
        elif isinstance(result, list):
            result_fields = []
            port_count = None
            port_fields = []
            port_records = []
        else:
            result_fields = []
            port_count = None
            port_fields = []
            port_records = []
        self.last_switch_detail_meta = {
            "message": str(payload.get("msg", ""))[:160],
            "result_type": type(result).__name__,
            "result_fields": result_fields,
            "port_count": port_count,
            "port_fields": port_fields,
            "port_records": port_records,
        }
        return result

    def get_switch_poe_port(self, site_id, switch_mac, port):
        """Read a unique physical port from the complete documented PoE grid."""
        wanted_mac = str(switch_mac).upper().replace(':', '-')
        records = {}
        expected_total = None
        for page in range(1, 101):
            payload = self._request('GET',
                f'{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/switches/ports/poe-info',
                token=self._access_token(), params={'page': page, 'pageSize': 1000})
            result = payload.get('result')
            if not isinstance(result, dict) or not isinstance(result.get('data'), list):
                raise OmadaApiError('PoE port inventory is unreadable; no cycle submitted.')
            total = result.get('totalRows')
            if type(total) is not int or total < 0 or (expected_total is not None and total != expected_total):
                raise OmadaApiError('PoE port inventory changed during pagination; no cycle submitted.')
            expected_total = total
            for row in result['data']:
                if not isinstance(row, dict):
                    raise OmadaApiError('PoE port inventory contains an invalid record.')
                mac = str(row.get('switchMac') or '').upper().replace(':', '-')
                number = row.get('port')
                if not re.fullmatch(r'(?:[0-9A-F]{2}-){5}[0-9A-F]{2}', mac) or type(number) is not int or number < 1:
                    raise OmadaApiError('PoE port inventory contains an invalid identity.')
                key = (mac, number)
                if key in records:
                    raise OmadaApiError('PoE port inventory is ambiguous; no cycle submitted.')
                records[key] = row
            if len(records) > total or (not result['data'] and len(records) != total):
                raise OmadaApiError('PoE port inventory is incomplete; no cycle submitted.')
            if len(records) == total:
                target = records.get((wanted_mac, port))
                if target is None:
                    raise OmadaApiError('The selected AP PoE port is missing from inventory.')
                return target
        raise OmadaApiError('PoE port inventory exceeded the page limit.')

    def list_switch_port_details(self, site_id):
        """Read switch detail, including Omada-managed devices linked downstream."""
        payload = self._request(
            "GET",
            f"{self.base_url}/openapi/v1/{self.omadac_id}/sites/{site_id}/switches/ports/switch-detail",
            token=self._access_token(),
        )
        result = payload.get("result") or []
        if not isinstance(result, list):
            raise OmadaApiError("Omada returned an unexpected switch port detail response.")
        return [item for item in result if isinstance(item, dict)]

    def get_switch_port_configuration(self, site_id, switch_mac):
        """Read Agile switch port VLAN configuration through the controller web API."""
        self._login_web_api()
        # The web UI routes the port list under switches/{mac}; the Open API's
        # Agile-specific /switches/es/{mac} route is a different resource.
        url = f"{self.base_url}/{self.omadac_id}/api/v2/sites/{site_id}/switches/{switch_mac}/ports"
        try:
            response = read_transport(self._web_session.get,
                url,
                params={"token": self._web_csrf_token},
                headers={"Csrf-Token": self._web_csrf_token, "Content-Type": "application/json"},
                timeout=self.timeout,
                verify=self.verify_tls,
            )
        except requests.exceptions.SSLError as exc:
            raise OmadaApiError(
                "TLS certificate validation failed. Trust the controller certificate or set OMADA_CA_BUNDLE."
            ) from exc
        except requests.exceptions.Timeout as exc:
            raise OmadaTransportError(f"The Omada controller did not respond before the {self.timeout} second timeout.") from exc
        except requests.exceptions.RequestException as exc:
            raise OmadaTransportError("Could not connect to the configured Omada API address.") from exc
        self._parse_web_response(response)
        payload = response.json()
        if payload.get("errorCode") not in (None, 0):
            self.last_api_error_meta = {
                "error_code": payload.get("errorCode"),
                "message": str(payload.get("msg", ""))[:200],
            }
            raise OmadaApiError("Omada rejected the read-only switch-port request.")
        result = payload.get("result") or []
        if not isinstance(result, list):
            raise OmadaApiError("Omada returned an unexpected switch port configuration response.")
        return [item for item in result if isinstance(item, dict)]

    def _login_web_api(self):
        """Create an authenticated, read-only controller web API session."""
        if self._web_csrf_token:
            return
        if not self.read_only_username or not self.read_only_password:
            raise OmadaApiError(
                "Configure READ_ONLY_USERNAME and READ_ONLY_PASSWORD in the local .env for switch-port reads."
            )
        self.last_api_error_meta = {}
        self.last_response_meta = {}
        try:
            response = self._web_session.post(
                f"{self.base_url}/{self.omadac_id}/api/v2/login",
                json={"username": self.read_only_username, "password": self.read_only_password},
                headers={"Content-Type": "application/json"},
                timeout=self.timeout,
                verify=self.verify_tls,
            )
        except requests.exceptions.SSLError as exc:
            raise OmadaApiError(
                "TLS certificate validation failed. Trust the controller certificate or set OMADA_CA_BUNDLE."
            ) from exc
        except requests.exceptions.Timeout as exc:
            raise OmadaTransportError(f"The Omada controller did not respond before the {self.timeout} second timeout.") from exc
        except requests.exceptions.RequestException as exc:
            raise OmadaTransportError("Could not connect to the configured Omada API address.") from exc
        self._parse_web_response(response)
        token = (response.json().get("result") or {}).get("token")
        if not token:
            raise OmadaApiError("Omada login did not return a session token. Check the read-only account.")
        self._web_csrf_token = token

    def _parse_web_response(self, response):
        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        self.last_response_meta = {"status_code": response.status_code, "content_type": content_type or None}
        if response.status_code in (401, 403):
            raise OmadaApiError("Omada rejected the read-only account or its site permissions.")
        if response.status_code == 429:
            raise OmadaApiError("Omada rate-limited the read request. Wait briefly, then retry.")
        if not response.ok:
            raise OmadaApiError(f"Omada returned HTTP {response.status_code} for a read request.")
        try:
            payload = response.json()
        except ValueError as exc:
            status = response.status_code
            content = content_type or "unknown content type"
            raise OmadaApiError(
                f"Omada returned non-JSON content for a read request (HTTP {status}, {content})."
            ) from exc
        if not isinstance(payload, dict):
            raise OmadaApiError("Omada returned an unexpected response format.")


class OmadaPendingReader:
    """GET-only adapter for the provisioning app's pending-device visibility.

    A Viewer can receive an empty inventory even when Pending devices exist.
    This adapter permits only the two pending-discovery resources and offers no
    adopt/configuration operation. The provisioning app's token stays server-side.
    """

    def __init__(self):
        self.auth = OmadaWriteClient()

    def read_inventory(self, path):
        prefix = f"/openapi/v1/{self.auth.omadac_id}"
        is_global = path == prefix + "/devices/unknown-devices"
        is_site = path.startswith(prefix + "/sites/") and path.endswith("/grid/devices/pending")
        site_part = path[len(prefix + "/sites/"):-len("/grid/devices/pending")] if is_site else ""
        if not is_global and not (is_site and site_part and "/" not in site_part and "?" not in site_part and "#" not in site_part):
            raise OmadaApiError("Pending discovery accepts only pending-inventory read resources.")
        items = []
        previous = None
        for page in range(1, 101):
            payload = self.auth._send("GET", path, params={"page": page, "pageSize": 100})
            result = payload.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("data"), list):
                raise OmadaApiError("Omada returned an unexpected pending-inventory response.")
            data = result["data"]
            if any(not isinstance(row, dict) for row in data):
                raise OmadaApiError("Omada returned an invalid pending-inventory record.")
            total = result.get("totalRows")
            if total is not None and (type(total) is not int or total < 0):
                raise OmadaApiError("Omada returned an invalid pending-inventory count.")
            if data and data == previous:
                raise OmadaApiError("Pending-inventory pagination did not advance; discovery is incomplete.")
            items.extend(data)
            if total is not None and len(items) >= total:
                return items
            if not data:
                if total is not None and len(items) < total:
                    raise OmadaApiError("Pending inventory ended before its reported count; discovery is incomplete.")
                return items
            if total is None and len(data) < 100:
                return items
            previous = data
        raise OmadaApiError("Pending inventory exceeded the page limit; discovery is incomplete.")


class OmadaWriteClient:
    """Explicit write-side Open API client, isolated from read-only credentials."""

    def __init__(self):
        self.base_url = os.getenv("OMADA_API_BASE_URL", "").strip().rstrip("/")
        self.omadac_id = os.getenv("OMADA_CONTROLLER_ID", "").strip()
        self.client_id = os.getenv("OMADA_WRITE_CLIENT_ID", "").strip()
        self.client_secret = os.getenv("OMADA_WRITE_CLIENT_SECRET", "")
        read_client_id = os.getenv("OMADA_CLIENT_ID", "").strip()
        read_client_secret = os.getenv("OMADA_CLIENT_SECRET", "")
        ca_bundle = os.getenv("OMADA_CA_BUNDLE", "").strip()
        self.verify_tls = ca_bundle or True
        self.timeout = configured_timeout('OMADA_WRITE_TIMEOUT_SECONDS',60)
        self.session = requests.Session()
        self._token = None
        self.last_response_meta = {}
        self.last_api_error_meta = {}
        missing = [
            label for label, value in (
                ("OMADA_API_BASE_URL", self.base_url),
                ("OMADA_CONTROLLER_ID", self.omadac_id),
                ("OMADA_WRITE_CLIENT_ID", self.client_id),
                ("OMADA_WRITE_CLIENT_SECRET", self.client_secret),
            ) if not value
        ]
        if missing:
            raise OmadaApiError("Configure these server-side write settings first: " + ", ".join(missing))
        if self.client_id == read_client_id or self.client_secret == read_client_secret:
            raise OmadaApiError(
                "Use a distinct write Open API app; do not reuse the read-only app credentials."
            )

    def _access_token(self):
        if self._token:
            return self._token
        response = self._send(
            "POST",
            "/openapi/authorize/token",
            params={"grant_type": "client_credentials"},
            json={
                "omadacId": self.omadac_id,
                "client_id": self.client_id,
                "client_secret": self.client_secret,
            },
            token_request=True,
        )
        token = (response.get("result") or {}).get("accessToken")
        if not token:
            raise OmadaApiError("Omada did not return a write access token. Check the write API app settings.")
        self._token = token
        return token

    def _send(self, method, path, *, params=None, json=None, token_request=False):
        self.last_response_meta = {}
        self.last_api_error_meta = {}
        headers = {"Content-Type": "application/json"}
        if not token_request:
            headers["Authorization"] = f"AccessToken={self._access_token()}"
        try:
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                headers=headers,
                params=params,
                json=json,
                timeout=self.timeout,
                verify=self.verify_tls,
            )
        except requests.exceptions.SSLError as exc:
            raise OmadaApiError(
                "TLS certificate validation failed. Trust the controller certificate or set OMADA_CA_BUNDLE."
            ) from exc
        except requests.exceptions.Timeout as exc:
            raise OmadaTransportError(f"The Omada controller did not respond before the {self.timeout} second timeout.") from exc
        except requests.exceptions.RequestException as exc:
            raise OmadaTransportError("Could not connect to the configured Omada API address.") from exc

        content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        self.last_response_meta = {"status_code": response.status_code, "content_type": content_type or None}
        try:
            payload = response.json()
        except ValueError as exc:
            if not response.ok:
                raise OmadaApiError(f"Omada rejected the write request with HTTP {response.status_code}.") from exc
            raise OmadaApiError(f"Omada returned non-JSON content for a write request ({content_type or 'unknown content type'}).") from exc
        if not isinstance(payload, dict):
            raise OmadaApiError("Omada returned an unexpected write response format.")
        if not response.ok or payload.get("errorCode") not in (None, 0):
            self.last_api_error_meta = {
                "error_code": payload.get("errorCode") or payload.get("code") or payload.get("status") or response.status_code,
                "message": str(payload.get("msg") or payload.get("message") or payload.get("error") or "")[:200],
                "response_fields": sorted(str(key) for key in payload.keys())[:30],
            }
            api_error = self.last_api_error_meta
            diagnostic = (
                f" API error: code={api_error.get('error_code')}; "
                f"message={api_error.get('message') or '(empty)'}."
            )
            if response.status_code in (401, 403):
                raise OmadaApiError("Omada rejected the write API credentials or modify permissions." + diagnostic)
            raise OmadaApiError(f"Omada rejected the write request (HTTP {response.status_code})." + diagnostic)
        return payload

    def _write(self, method, path, payload):
        return self._send(method, path, json=payload)

    def patch_lan_network(self, site_id, network_id, payload):
        return self._write(
            "PATCH",
            f"/openapi/v2/{self.omadac_id}/sites/{site_id}/lan-networks/{network_id}",
            payload,
        )

    def check_create_lan_network(self, site_id, payload):
        return self._write('POST', f'/openapi/v1/{self.omadac_id}/sites/{site_id}/networks/check', payload)

    def confirm_create_lan_network(self, site_id, payload):
        return self._write('POST', f'/openapi/v1/{self.omadac_id}/sites/{site_id}/networks/confirm', payload)

    def check_lan_network(self, site_id, network_id, payload):
        return self._write(
            "POST",
            f"/openapi/v1/{self.omadac_id}/sites/{site_id}/networks/{network_id}/check",
            payload,
        )

    def confirm_lan_network(self, site_id, network_id, payload):
        return self._write(
            "PUT",
            f"/openapi/v1/{self.omadac_id}/sites/{site_id}/networks/{network_id}/confirm",
            payload,
        )

    def create_wlan_group(self, site_id, name):
        return self._write(
            "POST",
            f"/openapi/v1/{self.omadac_id}/sites/{site_id}/wireless-network/wlans",
            {"name": name, "clone": False},
        )

    def create_ssid(self, site_id, wlan_id, payload):
        return self._write(
            "POST",
            f"/openapi/v1/{self.omadac_id}/sites/{site_id}/wireless-network/wlans/{wlan_id}/ssids",
            payload,
        )

    def assign_ap_wlan_group(self, site_id, ap_mac, wlan_group_id):
        return self._write(
            "PATCH",
            f"/openapi/v1/{self.omadac_id}/sites/{site_id}/aps/{ap_mac}/wlan-group",
            {"wlanGroupId": wlan_group_id},
        )

    def patch_ap_wlan_override_config(self, site_id, ap_mac, ssid_overrides):
        """Patch the AP's complete WLAN override list; caller must preserve other entries."""
        return self._write(
            "PATCH",
            f"/openapi/v2/{self.omadac_id}/sites/{site_id}/aps/{ap_mac}/override",
            {"ssidOverrides": ssid_overrides},
        )

    def patch_switch_port(self, site_id, switch_mac, port_id, payload):
        try:
            number = int(port_id)
        except (TypeError, ValueError) as exc:
            raise OmadaApiError('Unit-switch port must be a physical number from 1 to 8.') from exc
        if str(number) != str(port_id) or number not in range(1, 9):
            raise OmadaApiError('Unit-switch port must be a physical number from 1 to 8.')
        # Ports-view reads include the native network in effective untagged
        # memberships. OswPortSettingVO instead accepts *additional* untagged
        # networks and explicitly forbids repeating the native network there.
        # Keep the caller's effective-state payload intact for read-back checks.
        wire_payload = dict(payload)
        if "nativeNetworkId" in payload and isinstance(payload.get("untagNetworkIds"), list):
            wire_payload["untagNetworkIds"] = [
                value for value in payload["untagNetworkIds"]
                if value != payload["nativeNetworkId"]
            ]
        # Single-port scope through the documented batch resource avoids the
        # controller's broken/ambiguous slash-delimited {port} path handling.
        wire_payload['portList'] = [number]
        return self._write(
            "PATCH",
            f"/openapi/v1/{self.omadac_id}/sites/{site_id}/switches/{switch_mac}/multi-ports/config",
            wire_payload,
        )

    def cycle_switch_port_poe(self, site_id, switch_mac, port):
        """One controller-managed power cycle; never emulate it with off/on writes."""
        if type(port) is not int or port not in range(1, 9):
            raise OmadaApiError('AP PoE cycle requires one physical port from 1 to 8.')
        return self._write('POST',
            f'/openapi/v1/{self.omadac_id}/sites/{site_id}/switches/{switch_mac}/multi-ports/poe-recovery',
            {'ports': [port]})

    def start_adopt_device(self, site_id, mac, *, password=None, username=None):
        payload = {}
        if username:
            payload['username'] = username
        if password:
            payload['password'] = password
        try:
            return self._write('POST', f'/openapi/v1/{self.omadac_id}/sites/{site_id}/devices/{mac}/start-adopt', payload)
        except OmadaTransportError:
            raise
        except OmadaApiError:
            code=self.last_api_error_meta.get('error_code')
            self.last_api_error_meta={'error_code':code}
            raise OmadaApiError('Controller rejected adoption. Verify device reachability, provisioning permissions, and server-side adoption credentials.' + (f' Code: {code}.' if isinstance(code,int) else '')) from None

    def get_adopt_result(self, site_id, mac):
        return self._send('GET', f'/openapi/v1/{self.omadac_id}/sites/{site_id}/devices/{mac}/adopt-result').get('result')

    def rename_device(self, site_id, mac, name, *, kind, agile=False):
        if kind == 'ap':
            resource = f'aps/{mac}'
        elif kind == 'switch':
            resource = f'switches/es/{mac}' if agile else f'switches/{mac}'
        else:
            raise OmadaApiError('Only switch and AP names can be configured by this workflow.')
        return self._write('PATCH', f'/openapi/v1/{self.omadac_id}/sites/{site_id}/{resource}/general-config', {'name':name})
