"""Live Omada operations used by the unit provisioning state machine."""

import os
import time

from omada_api import OmadaApiError, OmadaClient, OmadaWriteClient, OmadaTransportError
from provisioning import ProvisioningWait, ProvisioningSkip, safe_message
from resident_network import plan_resident_network
from switch_vlans import index_ports, vlan_state
from switch_hostname import HOSTNAME_UNAVAILABLE, inspect_switch_hostname


class OmadaProvisioningServices:
    def __init__(self, model, emit, *, reader=None, writer=None, sleep=time.sleep, clock=time.monotonic):
        self.model=model
        self.emit=emit
        self.reader=reader or OmadaClient()
        self._writer=writer
        self.sleep=sleep
        self.clock=clock
        self.management=None

    @property
    def writer(self):
        if self._writer is None:
            self._writer=OmadaWriteClient()
        return self._writer

    def _save(self, job, **fields):
        allowed={'site_id','switch_mac','check_state','check_message','ap_check_state','ap_candidate_mac','ap_candidate_name',
                 'hostname_state','hostname_message','hostname_checked_at'}
        if not set(fields)<=allowed:
            raise OmadaApiError('Unsupported provisioning metadata field.')
        with self.model.db_connection() as db:
            db.execute('UPDATE unit_jobs SET '+','.join(f'{key}=?' for key in fields)+' WHERE id=?',(*fields.values(),job['id']))
        job.update(fields)

    def _reload(self, job):
        with self.model.db_connection() as db:
            row=db.execute('SELECT * FROM unit_jobs WHERE id=?',(job['id'],)).fetchone()
        if row is None:
            raise OmadaApiError('This unit was removed while provisioning.')
        job.update(dict(row))

    def _mac(self, record):
        raw=record.get('mac') or record.get('deviceMac')
        if not raw and self.model.device_state(record)[0]=='pending':
            raw=record.get('name')
        try:return self.model.normalize_mac(str(raw or ''))
        except ValueError:return ''

    def _find(self, records, mac, kind):
        matches=[record for record in records if self._mac(record)==mac]
        if len(matches)>1:
            raise OmadaApiError('Device MAC is ambiguous in the selected site.')
        if matches and kind not in str(matches[0].get('type') or '').casefold():
            raise OmadaApiError(f'The selected {kind} MAC belongs to another device type.')
        return matches[0] if matches else None

    def resolve_site(self, job):
        self.model.validate_unit_network(job['resident_vlan'],job['uplink_port'],job.get('ap_port',8))
        matches=[site for site in self.reader.list_sites() if str(site.get('name') or '').strip().casefold()==str(job['site_name']).strip().casefold()]
        if len(matches)!=1 or not matches[0].get('siteId'):
            raise OmadaApiError('The unit site must resolve uniquely before provisioning.')
        site=str(matches[0]['siteId'])
        if job.get('site_id') and job['site_id']!=site:
            raise OmadaApiError('The site ID changed; check the unit site before retrying.')
        self._save(job,site_id=site)
        return f"Verified site {job['site_name']}."

    def _connect(self, job, device, kind, stage):
        state=self.model.device_state(device)[0]
        mac=self._mac(device) or self.model.normalize_mac(str(device.get('name') or ''))
        if not mac:
            raise OmadaApiError('An exact device MAC is required before adoption.')
        if state=='connected':
            return device
        if state!='pending':
            raise ProvisioningWait(f'The {kind} is already listed but not connected. Restore connectivity, then retry; no reset or re-adoption was attempted.')
        # An in-progress adoption is observed rather than submitted a second time.
        submitted_default=False
        if device.get('detailStatus') not in (22,23):
            self.emit(stage,'running',f'Starting {kind} adoption for {mac}; checking the result before continuing.')
            self.writer.start_adopt_device(job['site_id'],mac)
            submitted_default=kind=='switch'
        try:timeout=max(10,min(int(os.getenv('OMADA_ADOPT_TIMEOUT_SECONDS','120')),600))
        except ValueError:timeout=120
        failures={-39002:'Device did not respond to adoption',-39003:'Device adoption credentials were rejected',-39004:'Device adoption failed',-39005:'Device is not connected',-39329:'AP uplink adoption failed'}
        for attempt in range(max(1,timeout//2)):
            current=self._find(self.reader.list_site_devices(job['site_id']),mac,kind)
            if current and self.model.device_state(current)[0]=='connected':
                return current
            if current is None:
                current=self._find(self.reader.list_pending_devices(job['site_id']),mac,kind)
            result=self.writer.get_adopt_result(job['site_id'],mac)
            code=result.get('adoptErrorCode') if isinstance(result,dict) else None
            if code in failures and (not current or current.get('detailStatus') not in (22,23)):
                password=os.getenv('DEFAULT_RESIDENT_WIFI_PASSWORD','') if submitted_default and code==-39003 else ''
                if password and password!='replace-this-placeholder':
                    # Only our own confirmed default-credential rejection may
                    # submit one different attempt. Recheck exact identity/state
                    # and the rejection; missing/in-progress/uncertain is not permission.
                    fresh=self._find(self.reader.list_site_devices(job['site_id']),mac,kind)
                    if fresh and self.model.device_state(fresh)[0]=='connected':
                        return fresh
                    if fresh is None:
                        fresh=self._find(self.reader.list_pending_devices(job['site_id']),mac,kind)
                    if not fresh or self.model.device_state(fresh)[0]!='pending' or fresh.get('siteId') not in (None,'',job['site_id']):
                        raise ProvisioningWait('Switch adoption credentials were rejected, but the device is not confirmed Pending in this site. Inspect its current state before retrying.')
                    if fresh.get('detailStatus') in (22,23):
                        self.sleep(2)
                        continue
                    confirmation=self.writer.get_adopt_result(job['site_id'],mac)
                    if not isinstance(confirmation,dict) or confirmation.get('adoptErrorCode')!=-39003:
                        self.sleep(2)
                        continue
                    submitted_default=False
                    self.emit(stage,'running','Factory-default switch adoption credentials were rejected; trying the configured switch credentials once.')
                    self.writer.start_adopt_device(job['site_id'],mac,password=password,
                        username=os.getenv('OMADA_SWITCH_ADOPT_USERNAME','admin').strip())
                    self.sleep(2)
                    continue
                raise OmadaApiError(f'{failures[code]}. Inspect the device/server-side adoption settings before retrying.')
            if attempt%5==0:
                self.emit(stage,'running',f'Waiting for {kind} {mac} to become connected ({attempt*2}s).')
            self.sleep(2)
        raise ProvisioningWait(f'{kind.capitalize()} adoption is still unverified. Check connectivity and retry; the next run will inspect current state before submitting anything.')

    def ensure_switch(self, job):
        matches,source,errors=self.model.discover_switch(self.reader,job,job['site_id'],self.reader.list_site_devices(job['site_id']),{})
        if not matches:
            if errors:raise OmadaApiError('Switch discovery is incomplete. '+' '.join(errors))
            raise ProvisioningWait('Switch not found yet. Power it and confirm controller reachability, then retry.')
        if len(matches)!=1 or 'switch' not in str(matches[0].get('type') or '').casefold():
            raise OmadaApiError('The switch did not resolve to one unique switch device.')
        if source=='global' and (matches[0].get('siteId') or self.model.device_state(matches[0])[0]!='pending'):
            raise OmadaApiError('Global discovery did not return an unassigned Pending switch; no site move was attempted.')
        already_connected=self.model.device_state(matches[0])[0]=='connected'
        current=self._connect(job,matches[0],'switch','switch')
        self._wait_device_ready(job,self._mac(current),'switch',quiet_seconds=10)
        self._save(job,switch_mac=self._mac(current),check_state='connected',check_message='Switch connected and verified by provisioning.')
        return f"Switch {job['switch_mac']} connected and verified; " + ('already adopted, no adoption request needed.' if already_connected else 'adoption completed.')

    def _wait_device_ready(self, job, mac, kind, *, quiet_seconds=0, stage=None):
        # status=1 includes detailStatus 10 Provisioning / 11 Configuring.
        # Do not layer overrides on those controller configuration pushes.
        started=self.clock();deadline=started+180
        stable_since=None;previous=None
        stage=stage or ('switch' if kind=='switch' else 'ap')
        while True:
            try:device=self._find(self.reader.list_site_devices(job['site_id']),mac,kind)
            except OmadaTransportError:device=None
            detail=device.get('detailStatus') if device else None
            ready=bool(device and self.model.device_state(device)[0]=='connected' and detail in ((14,) if kind=='switch' else (14,15)))
            snapshot=None
            if ready and kind=='switch':
                try:
                    ports=index_ports(self.reader.get_switch_port_configuration(job['site_id'],mac))
                    ready=not (set(range(1,9))-set(ports))
                    snapshot={number:vlan_state(port) for number,port in ports.items()}
                except OmadaApiError:ready=False
            if ready:
                if stable_since is None or snapshot!=previous:stable_since=self.clock()
                previous=snapshot
                if self.clock()-stable_since>=quiet_seconds:
                    self.emit(stage,'running',f'{kind.capitalize()} configuration ready; '+(f'all port VLAN settings stable for {quiet_seconds}s.' if kind=='switch' else 'initial controller provisioning/configuration finished.'))
                    return
            else:stable_since=None;previous=None
            remaining=deadline-self.clock()
            if remaining<=0:raise ProvisioningWait(f'{kind.capitalize()} has not finished controller provisioning/configuration or stable read-back. Retry after it settles; no override was submitted.')
            self.emit(stage,'waiting_device',f'Waiting for {kind} initial configuration / stable ports ({int(self.clock()-started)}s elapsed; controller detail status {detail}).')
            self.sleep(min(5,remaining))

    def _management(self, job):
        networks=self.reader.list_lan_networks(job['site_id'])
        matches=[n for n in networks if self.model.network_vlan_values(n)=={102}]
        if len(matches)!=1:
            raise OmadaApiError('Management VLAN 102 did not resolve uniquely.')
        network_id=str(matches[0].get('id') or matches[0].get('networkId') or '')
        ports=index_ports(self.reader.get_switch_port_configuration(job['site_id'],job['switch_mac']))
        if set(range(1,9))-set(ports):
            raise OmadaApiError('All eight unit switch ports must be readable after adoption.')
        row=ports[int(job['uplink_port'])]
        state=vlan_state(row)
        if not network_id or state[1]!=network_id or network_id in state[2]:
            raise OmadaApiError('The switch uplink is not confirmed native/untagged VLAN 102. No automatic management VLAN repair was attempted.')
        return state

    def verify_management(self, job):
        self.management=self._management(job)
        return 'Uplink native VLAN 102 verified; native/untagged settings will be preserved.'

    def ensure_network(self, job):
        return self.model.ensure_unit_resident_network(job)

    def configure_ports(self, job):
        return self.model.apply_unit_switch_vlans(job,emit=self.emit)

    def validate_resume(self, job, completed):
        """GET-only controller checks; retained stages never replay their writes."""
        self.resolve_site(job)
        if 'switch' in completed:
            device=self._find(self.reader.list_site_devices(job['site_id']),job['switch_mac'],'switch')
            if not device or self.model.device_state(device)[0]!='connected':
                raise ProvisioningWait('The previously verified switch must be connected before resuming. No adoption or configuration was repeated.')
            self._wait_device_ready(job,job['switch_mac'],'switch',quiet_seconds=10,stage='resume')
        if 'management' in completed:
            self.management=self._management(job)
        if 'network' in completed:
            plan=plan_resident_network(self.reader.list_lan_networks(job['site_id']),job['resident_vlan'],job['unit']+'_VLAN',vlan_values=self.model.network_vlan_values)
            if plan.action!='reuse':
                raise OmadaApiError('The previously verified resident VLAN is missing; inspect it before resuming.')
        if 'ports' in completed and self.model.build_unit_switch_plan(self.reader,job['site_id'],job['switch_mac'],job).changes:
            raise OmadaApiError('Previously verified switch ports have drifted. Inspect the VLAN plan before resuming; no configuration was repeated.')
        if 'ap_match' in completed:
            mac=job.get('ap_confirmed_mac')
            if not mac:
                raise OmadaApiError('The saved AP selection is missing; rediscover the AP before resuming.')
            self.model.select_ap_match(job['id'],mac,site_id=job['site_id'],switch_mac=job['switch_mac'])
            devices=self.reader.list_site_devices(job['site_id'])
            device=self._find(devices,mac,'ap')
            if device is None and 'ap' not in completed:
                device=self._find(self.reader.list_pending_devices(job['site_id']),mac,'ap')
            if device is None or ('ap' in completed and self.model.device_state(device)[0]!='connected'):
                raise ProvisioningWait('The previously selected AP is unavailable in the selected site; restore connectivity before resuming.')
            if 'ap' in completed:
                self._wait_device_ready(job,mac,'ap',stage='resume')

    def _rename(self, job, mac, kind, name):
        devices=self.reader.list_site_devices(job['site_id'])
        current=self._find(devices,mac,kind)
        if not current or self.model.device_state(current)[0]!='connected':
            raise ProvisioningWait(f'The {kind} must be connected before its name can be verified.')
        if str(current.get('name') or '')==name:
            return f'{kind.capitalize()} already named {name}; no write needed.'
        if any(str(d.get('name') or '').strip().casefold()==name.casefold() and self._mac(d)!=mac for d in devices):
            raise OmadaApiError(f'The requested {kind} name belongs to another site device.')
        limit=32 if kind=='switch' else 128
        if len(name)>limit:
            raise OmadaApiError(f'The requested {kind} name exceeds the controller length limit.')
        before=None
        if kind=='switch':
            before={n:vlan_state(p) for n,p in index_ports(self.reader.get_switch_port_configuration(job['site_id'],mac)).items()}
        agile=str(current.get('subtype') or '').casefold()=='es' or str(current.get('model') or '').upper().startswith(('ES','IES'))
        self.writer.rename_device(job['site_id'],mac,name,kind=kind,agile=agile)
        for attempt in range(10):
            updated=self._find(self.reader.list_site_devices(job['site_id']),mac,kind)
            if updated and updated.get('name')==name:
                if before is not None:
                    after={n:vlan_state(p) for n,p in index_ports(self.reader.get_switch_port_configuration(job['site_id'],mac)).items()}
                    if before!=after:raise OmadaApiError('Switch name changed but port VLAN settings drifted; inspect before continuing.')
                return f'Renamed and verified {kind}: {name}.'
            self.sleep(1)
        raise OmadaApiError(f'{kind.capitalize()} rename was submitted but did not verify. Check current state before retrying.')

    def rename_switch(self, job):
        return self._rename(job,job['switch_mac'],'switch',job['unit'])

    def match_ap(self, job):
        try:timeout=max(0,min(int(os.getenv('OMADA_AP_WAIT_SECONDS','300')),1800))
        except ValueError:timeout=300
        try:interval=max(5,min(int(os.getenv('OMADA_AP_POLL_INTERVAL_SECONDS','10')),60))
        except ValueError:interval=10
        ap_port=self.model.validate_ap_port(job.get('ap_port',8),job['uplink_port'])
        started=self.clock()
        deadline=started+timeout
        attempt=0
        retryable={'port8_empty','ap_discovery_wait','ap_not_in_inventory','ap_candidate_other_state','switch_not_connected'}
        while True:
            attempt+=1
            elapsed=int(self.clock()-started)
            self.emit('ap_match','polling',f'Checking topology / port {ap_port} for the unit AP (attempt {attempt}, {elapsed}s elapsed; up to {timeout}s).')
            try:
                self.model.scan_ap_site(self.reader,job['site_id'],[job])
            except OmadaTransportError:
                # A temporary GET failure must not turn a five-minute discovery
                # window into a failed run, or select a stale saved candidate.
                state='ap_discovery_wait'
                message='Temporary AP discovery read failure; waiting for a fresh successful scan.'
            else:
                self._reload(job)
                state=job['ap_check_state']
                message=job.get('ap_check_message') or 'No AP connection appeared yet.'
            if state in ('ap_candidate_connected','ap_candidate_pending','ap_candidate_topology'):
                mac=job['ap_candidate_mac']
                self.model.select_ap_match(job['id'],mac,site_id=job['site_id'],switch_mac=job['switch_mac'])
                self._reload(job)
                evidence='unique direct topology MAC association (switch port unreported)' if state=='ap_candidate_topology' else f'port-{ap_port} evidence'
                return f'Automatically selected AP {mac} using fresh {evidence}; exclusive unit assignment verified.'
            if state not in retryable:
                raise ProvisioningWait(message)
            remaining=deadline-self.clock()
            if remaining<=0:
                self.emit('ap_match','discovery_timeout',f'AP discovery deadline expired after {int(self.clock()-started)}s on port {ap_port}. The inactive unit AP port can now be edited.')
                raise ProvisioningWait(f'AP discovery is still unverified after {int(self.clock()-started)}s. '+message+' Check the physical connection, then continue this unit.')
            wait=min(interval,remaining)
            self.emit('ap_match','polling',f'Waiting for topology / port-{ap_port} discovery; next check in {wait:g}s ({int(self.clock()-started)}s elapsed).')
            self.sleep(wait)

    def ensure_ap(self, job):
        mac=job['ap_confirmed_mac']
        device=self._find(self.reader.list_site_devices(job['site_id']),mac,'ap')
        if device is None:device=self._find(self.reader.list_pending_devices(job['site_id']),mac,'ap')
        if device is None:raise ProvisioningWait('The selected AP is no longer discoverable in the selected site.')
        already_connected=self.model.device_state(device)[0]=='connected'
        current=self._connect(job,device,'ap','ap')
        self._wait_device_ready(job,mac,'ap')
        self._save(job,ap_check_state='ap_candidate_topology' if job.get('ap_check_state')=='ap_candidate_topology' else 'ap_candidate_connected',ap_candidate_name=str(current.get('name') or mac))
        return f'AP {mac} connected and verified; ' + ('already adopted, no adoption request needed.' if already_connected else 'factory AP adoption completed.')

    def rename_ap(self, job):
        result=self._rename(job,job['ap_confirmed_mac'],'ap',job['unit']+'_AP')
        self._save(job,ap_candidate_name=job['unit']+'_AP')
        return result

    def configure_wireless(self, job):
        return self.model.apply_unit_wireless(job)

    def configure_hostname(self, job):
        # Record the optional skip without retrying the ineffective interface
        # write or making a new controller probe for each provisioning run.
        from datetime import datetime, timezone
        self._save(job, hostname_state='unavailable', hostname_message=HOSTNAME_UNAVAILABLE,
                   hostname_checked_at=datetime.now(timezone.utc).isoformat())
        raise ProvisioningSkip(HOSTNAME_UNAVAILABLE)

    def check_hostname(self, job):
        from datetime import datetime, timezone
        try:
            state, message = inspect_switch_hostname(self.reader, job)
        except OmadaApiError as exc:
            self._save(job, hostname_state='unverified', hostname_message=safe_message(exc),
                       hostname_checked_at=datetime.now(timezone.utc).isoformat())
            raise
        self._save(job, hostname_state=state, hostname_message=message,
                   hostname_checked_at=datetime.now(timezone.utc).isoformat())
        return message

    def verify_unit(self, job):
        devices=self.reader.list_site_devices(job['site_id'])
        for kind,mac,name in (('switch',job['switch_mac'],job['unit']),('ap',job['ap_confirmed_mac'],job['unit']+'_AP')):
            device=self._find(devices,mac,kind)
            if not device or self.model.device_state(device)[0]!='connected' or device.get('name')!=name:
                raise OmadaApiError(f'Final {kind} name/connectivity did not verify.')
        current=self._management(job)
        if self.management is None or self.management[:2]!=current[:2] or self.management[3:]!=current[3:] or not self.management[2]<=current[2]:
            raise OmadaApiError('Final management VLAN 102 read-back differs from the verified baseline.')
        plan=plan_resident_network(self.reader.list_lan_networks(job['site_id']),job['resident_vlan'],job['unit']+'_VLAN',vlan_values=self.model.network_vlan_values)
        if plan.action!='reuse':raise OmadaApiError('Final resident VLAN is missing.')
        if self.model.build_unit_switch_plan(self.reader,job['site_id'],job['switch_mac'],job).changes:
            raise OmadaApiError('Final switch-port read-back still proposes changes.')
        custom=self.model.verify_custom_ap_profile(job,reader=self.reader)
        if custom:
            return 'Verified device names/connectivity, resident VLAN, all switch ports and uplink VLAN 102. '+custom
        if self.model.managed_wireless_binding(job):
            wireless = self.model.verify_managed_wireless(job, reader=self.reader)
            return ('Verified device names/connectivity, resident VLAN, all switch ports and uplink VLAN 102. '
                    + wireless + ' DHCP hostname automation remains unavailable.')
        groups=[g for g in self.reader.list_wlan_groups(job['site_id']) if g.get('name')==job['unit']]
        if len(groups)!=1:raise OmadaApiError('Final WLAN group is missing or ambiguous.')
        group_id=self.model._wlan_group_id(groups[0])
        ssids=[s for s in self.reader.list_ssids(job['site_id'],group_id) if self.model.ssid_name(s)==job['unit']]
        if len(ssids)!=1:raise OmadaApiError('Final unit SSID is missing or ambiguous.')
        ssid=self.reader.get_ssid_detail(job['site_id'],group_id,self.model._record_id(ssids[0]))
        if self.model._ssid_vlan(ssid)!=job['resident_vlan'] or ssid.get('vlanEnable') is not True or ssid.get('broadcast') is not True or ssid.get('security')!=3:
            raise OmadaApiError('Final SSID VLAN/security/broadcast settings did not verify.')
        ap=self.reader.get_ap_detail(job['site_id'],job['ap_confirmed_mac'])
        if self.model.ap_wlan_group_reference(ap)[0]!=group_id:raise OmadaApiError('Final AP WLAN group did not verify.')
        entries=self.model.ap_wlan_override_entries(self.reader.get_ap_wlan_override_config(job['site_id'],job['ap_confirmed_mac']))
        target=[entry for entry in entries if self.model.ap_wlan_override_name(entry)==job['unit']]
        if len(target)!=1 or target[0].get('ssidEnable') is not False or target[0].get('overrideVlanEnable') is True:
            raise OmadaApiError('Final AP-specific SSID disabled state did not verify.')
        hostname_note = ' DHCP hostname automation is unavailable; its optional stage was skipped.'
        return 'Verified device names/connectivity, resident VLAN, all switch ports, uplink VLAN 102, WLAN group, resident SSID VLAN/security, and AP SSID disabled.' + hostname_note
