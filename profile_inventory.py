"""Fresh parallel GET-only ownership inventories inside the caller's site gate."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import threading

from omada_api import OmadaClient, OmadaApiError
from site_wireless import record_id, mac
from vlan_wireless import VlanOmadaReader


def collect(reader, site_id, groups, *, worker_factory=None, workers=8):
    """No cache across audits, no shared requests sessions, no mutation methods.

    Fake controllers retain the sequential path unless a factory is supplied.
    Production clones use strict paginated inventory reads and the same read token.
    """
    group_ids = [record_id(g) for g in groups]
    if not all(group_ids) or len(group_ids)!=len(set(group_ids)):
        raise OmadaApiError('WLAN group inventory is incomplete or ambiguous.')
    real = isinstance(reader,OmadaClient)
    if worker_factory is None and not real:
        devices = reader.list_site_devices(site_id)
        return {'devices':devices,'ssids':{g:reader.list_ssids(site_id,g) for g in group_ids},
                'aps':{mac(d.get('mac')):reader.get_ap_detail(site_id,mac(d.get('mac')))
                       for d in devices if str(d.get('type','')).casefold()=='ap'}}
    token = reader._access_token() if real else None
    def clone():
        client = VlanOmadaReader()
        for key in ('base_url','omadac_id','client_id','client_secret','read_only_username',
                    'read_only_password','verify_tls','timeout'):
            setattr(client,key,getattr(reader,key))
        client._token = token
        return client
    factory = worker_factory or clone
    inventory_reader = factory()
    try:
        devices = inventory_reader.list_site_devices(site_id)
    finally:
        if real:
            inventory_reader.session.close(); inventory_reader._web_session.close()
    ap_ids = [mac(d.get('mac')) for d in devices if str(d.get('type','')).casefold()=='ap']
    if len(ap_ids)!=len(set(ap_ids)) or any(not key for key in ap_ids):
        raise OmadaApiError('AP inventory is incomplete or ambiguous.')
    local, clients, guard = threading.local(), [], threading.Lock()
    def read(kind, identity):
        if not hasattr(local,'reader'):
            local.reader = factory()
            with guard:
                clients.append(local.reader)
        if kind=='ssid':
            return local.reader.list_ssids(site_id,identity)
        return local.reader.get_ap_detail(site_id,identity)
    result = {'devices':devices,'ssids':{},'aps':{}}
    try:
        with ThreadPoolExecutor(max_workers=max(1,min(workers,8))) as pool:
            pending = {pool.submit(read,'ssid',g):('ssids',g) for g in group_ids}
            pending.update({pool.submit(read,'ap',key):('aps',key) for key in ap_ids})
            for future in as_completed(pending):
                kind, identity = pending[future]
                result[kind][identity] = future.result()  # Any failed GET rejects the whole audit.
    finally:
        if real:
            for client in clients:
                client.session.close(); client._web_session.close()
    return result
