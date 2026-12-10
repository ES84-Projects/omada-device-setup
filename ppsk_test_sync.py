"""Explicit one-off test credentials and a single full PPSK reconciliation."""
from copy import deepcopy
from dataclasses import dataclass
import secrets
import time

from omada_api import OmadaApiError,OmadaTransportError
from ppsk_bootstrap import PRESERVE_VLANS,BootstrapModel,digest
from ppsk_seed import sources,write_payload,normalize
from ppsk_sync import PpskMirror
from profile_inventory import collect
from profile_password import ProfilePasswordChange,REQUIRED_FIELDS,resident_vlan
from site_wireless import ReadContext,read_site_ap,mac,record_id,override_payload,apply_site_change
from wireless_management import WirelessValidation,WirelessRejected,validate_password


@dataclass(repr=False)
class TestTarget:
    binding: dict
    before: object
    password: str
    preserve: bool


@dataclass(repr=False)
class TestSyncPlan:
    public: dict
    site: dict
    before_profile: dict
    profile_inventory: list
    targets: list
    payload: dict


def prepare(reader,config,secret):
    sites=[s for s in reader.list_sites() if s.get('siteId')==config['site_id'] and s.get('name')=='Bayswater']
    if len(sites)!=1:
        raise WirelessValidation('This explicit test run requires the configured Bayswater site.')
    site=sites[0]
    mirror=PpskMirror(reader,lambda:None,config)
    inventory,profile=mirror.read()
    aps={}
    rows,_,skipped=sources(reader,site,secret,on_ap=lambda ap:aps.__setitem__(mac(ap.device['mac']),ap))
    if skipped:
        raise WirelessValidation('Resolve every apartment label/VLAN ambiguity before this test run.')
    groups=reader.list_wlan_groups(site['siteId'])
    groups_by_id={record_id(g):g for g in groups}
    ownership=collect(reader,site['siteId'],groups)
    membership={g:sorted(record_id(r) for r in records) for g,records in ownership['ssids'].items()}
    if any(not all(ids) or len(ids)!=len(set(ids)) for ids in membership.values()):
        raise WirelessValidation('The complete SSID inventory is ambiguous.')
    owners={}
    for device in ownership['devices']:
        if str(device.get('type','')).casefold()!='ap':continue
        key=mac(device.get('mac'))
        if key in owners:raise WirelessValidation('Duplicate AP ownership identity.')
        group,_=BootstrapModel.ap_wlan_group_reference(ownership['aps'][key])
        if group not in membership:raise WirelessValidation('An AP group assignment is unreadable.')
        owners[key]=group
    desired=deepcopy(profile['ppsk'])
    targets=[]
    retained_constraints=[]
    for row in rows:
        vlan,ssid=row['vlan'],row['ssid_id']
        ap=aps[row['ap_mac']]
        binding=ap.public(ssid,secret)
        binding['vlan']=vlan
        current=ap.effective(ssid)
        validate_password(current[1])
        if set(current[1]) <= {'*','\u2022'}:
            raise WirelessValidation('A private key is unreadable; no test credentials were applied.')
        preserve=vlan in PRESERVE_VLANS or current[2] is True
        password=current[1] if preserve else 'password'+str(vlan)
        matching=[r for r in desired if r.get('vlan')==vlan]
        if len(matching)!=1 or matching[0].get('mac') not in ('',None):
            raise WirelessValidation('Each apartment needs exactly one existing unbound PPSK entry.')
        matching[0]['psk']=password
        if password!=current[1]:
            if current[2] is not False or not ap.ready:
                raise WirelessValidation('Only ready, disabled apartments may receive a test private password.')
            override_payload(ap.raw['ssidOverrides'])
            base=ap.bases[ssid]
            raw=next(r for r in ap.raw['ssidOverrides'] if r['index']==binding['entry_id'])
            if current[0]==base.get('name'):
                group=binding['wlan_id']
                psk=base.get('pskSetting') or {}
                if (raw.get('enable') is not False or groups_by_id[group].get('resource')!=0
                        or type(groups_by_id[group].get('resource')) is not int
                        or membership[group]!=[ssid]
                        or any(ssid in ids for g,ids in membership.items() if g!=group)
                        or {key for key,g in owners.items() if g==group}!={binding['ap_mac']}
                        or any(k not in base for k in REQUIRED_FIELDS)
                        or type(psk.get('versionPsk')) is not int or type(psk.get('encryptionPsk')) is not int
                        or type(psk.get('gikRekeyPskEnable')) is not bool
                        or resident_vlan(base)!=vlan):
                    reasons=[]
                    if raw.get('enable') is not False:reasons.append('existing name/key override')
                    if groups_by_id[group].get('resource')!=0:reasons.append('non-local profile')
                    if membership[group]!=[ssid]:reasons.append('multiple SSIDs in group')
                    if any(ssid in ids for g,ids in membership.items() if g!=group):reasons.append('SSID shared across groups')
                    if {key for key,g in owners.items() if g==group}!={binding['ap_mac']}:reasons.append('profile shared across APs')
                    if any(k not in base for k in REQUIRED_FIELDS):reasons.append('incomplete basic settings')
                    if type(psk.get('versionPsk')) is not int or type(psk.get('encryptionPsk')) is not int or type(psk.get('gikRekeyPskEnable')) is not bool:reasons.append('incomplete security settings')
                    if reasons==['non-local profile'] and type(groups_by_id[group].get('resource')) is int and groups_by_id[group]['resource'] in (1,2):
                        # A template-derived credential can still be mirrored as-is.
                        # Never promote/edit that shared policy just for a test key.
                        preserve=True
                        password=current[1]
                        matching[0]['psk']=password
                        retained_constraints.append({'vlan':vlan,'reason':'Template-derived private profile; current key retained and mirrored.'})
                    else:
                        raise WirelessValidation(f'VLAN {vlan} lacks an exclusive readable inherited profile: '+', '.join(reasons)+'.')
        targets.append(TestTarget(binding,ap,password,preserve))
    if not targets or len({r['psk'] for r in desired})!=len(desired):
        raise WirelessValidation('The final test/retained credentials would collide; no writes were sent.')
    public={'site_id':site['siteId'],'profile_id':profile['id'],'profile_name':profile['profileName'],
            'bound_ssids':profile['ssid'],'policy':'simple_vlan_test_credentials',
            'preserve_vlans':sorted(PRESERVE_VLANS),'target_count':len(targets),
            'private_changes':sum(t.password!=t.before.effective(t.binding['ssid_id'])[1] for t in targets),
            'preserved_passwords':sum(t.preserve for t in targets),
            'retained_constraints':retained_constraints,
            'targets':[{**{k:t.binding[k] for k in ('ap_mac','ssid_id','wlan_id','entry_id','ssid_name','vlan')},
                        'enabled':t.before.effective(t.binding['ssid_id'])[2],
                        'preserve_password':t.preserve,
                        'private_change':t.password!=t.before.effective(t.binding['ssid_id'])[1]}
                       for t in targets]}
    return TestSyncPlan(public,site,profile,inventory,targets,write_payload(profile,desired))


def verify_private_targets(reader,plan,secret,expected):
    context=ReadContext(reader,BootstrapModel,plan.site)
    for target in plan.targets:
        b=target.binding
        ap=read_site_ap(reader,BootstrapModel,plan.site,b['ap_mac'],context=context,require_ready=not target.preserve)
        prior=expected[b['vlan']]
        if (ap.raw['wlanId']!=b['wlan_id'] or ap.entry(b['ssid_id'])['ssidEntryId']!=b['entry_id']
                or ap.management!=prior.management or ap.bases!=prior.bases
                or override_payload(ap.raw['ssidOverrides'])!=override_payload(prior.raw['ssidOverrides'])
                or ap.effective(b['ssid_id'])!=(target.before.effective(b['ssid_id'])[0],target.password,target.before.effective(b['ssid_id'])[2])):
            raise OmadaApiError('A private target drifted; no stale bulk roaming update is allowed.')


def apply(reader,writer_factory,plan,secret,*,window,on_private_submit,save_state,journal,
          assert_idle=lambda:None,pause_requested=lambda:False,progress=lambda _:None,
          sleep=time.sleep,clock=time.monotonic,private_verifier=verify_private_targets):
    """Caller holds the whole-site window. Partial progress is retained, never replayed."""
    config={'site_id':plan.site['siteId'],'profile_id':plan.before_profile['id'],
            'profile_name':plan.before_profile['profileName'],'public_ssid':plan.before_profile['ssid'][0]}
    mirror=PpskMirror(reader,writer_factory,config,sleep=sleep,clock=clock)
    reconstructed=deepcopy(plan.before_profile['ppsk'])
    for target in plan.targets:
        matches=[r for r in reconstructed if r.get('vlan')==target.binding['vlan']]
        if len(matches)!=1:raise WirelessValidation('A prepared test target became ambiguous.')
        matches[0]['psk']=target.password
    if plan.payload!=write_payload(plan.before_profile,reconstructed):
        raise WirelessValidation('The prepared bulk payload was modified; no write was sent.')
    for _ in range(2):
        inventory,before=mirror.read()
        if inventory!=plan.profile_inventory or before!=plan.before_profile:
            raise OmadaApiError('Roaming profile drifted before the test run; no write was sent.')
    expected,completed,public_rows={},[],[]
    operation=secrets.token_hex(16)
    change=ProfilePasswordChange(reader,writer_factory,BootstrapModel,secret,
                                  configuration_window=window,on_submit=on_private_submit,sleep=sleep,clock=clock)
    for index,target in enumerate(plan.targets,1):
        if pause_requested():raise OmadaApiError('The test sync paused before its next private write. Generate fresh state before resuming.')
        assert_idle()
        b=target.binding
        public={k:b[k] for k in ('site_id','ap_mac','ssid_id','vlan')}
        public.update(profile_id=plan.before_profile['id'],operation_id=operation)
        key_digest=digest({'identity':public,'key':target.password},secret)
        save_state(public,'prepared',key_digest)
        public_rows.append((public,key_digest))
        journal({'state':'private_pending','current_vlan':b['vlan'],'verified_private_vlans':completed})
        def submitted():
            on_private_submit({**b,'profile_vlan':b['vlan']})
        try:
            if target.password==target.before.effective(b['ssid_id'])[1]:
                # Preserved/no-op targets must never clear a redundant override.
                ap=read_site_ap(reader,BootstrapModel,plan.site,b['ap_mac'],require_ready=not target.preserve)
                if ap.revision(b['ssid_id'],secret)!=b['revision']:
                    raise WirelessValidation('A retained private target changed after preview.')
                if not target.preserve:submitted()
            else:
                ap,_=apply_site_change(reader,writer_factory,BootstrapModel,b,b['revision'],secret,
                    operation='settings',name=target.before.effective(b['ssid_id'])[0],
                    password=target.password,confirmation=target.password,on_submit=submitted,
                    profile_password_change=change,sleep=sleep,clock=clock)
        except BaseException:
            save_state(public,'private_unverified',key_digest)
            raise
        expected[b['vlan']]=ap
        save_state(public,'private_verified',key_digest)
        completed.append(b['vlan'])
        journal({'state':'private_verified','verified_private_vlans':list(completed)})
        progress(f'Verified private credential {index}/{len(plan.targets)}')
    if pause_requested():raise OmadaApiError('The test sync paused before its roaming write; private changes remain verified.')
    private_verifier(reader,plan,secret,expected)
    for _ in range(2):
        inventory,before=mirror.read()
        if inventory!=plan.profile_inventory or before!=plan.before_profile:
            raise OmadaApiError('Roaming profile changed during private sync; no bulk roaming write was sent.')
    desired=deepcopy(plan.before_profile);desired['ppsk']=deepcopy(plan.payload['ppsk'])
    writes=0
    if normalize(desired)!=normalize(plan.before_profile):
        assert_idle()
        journal({'state':'roaming_submitted','verified_private_vlans':completed})
        writer=writer_factory()
        try:
            writer._write('POST',f'/openapi/v1/{writer.omadac_id}/sites/{plan.site["siteId"]}/ppsk-profile/{plan.before_profile["id"]}',plan.payload)
        except OmadaTransportError:
            pass
        except OmadaApiError:
            raise WirelessRejected(writer) from None
        writes=1
    deadline,count=clock()+60,0
    while True:
        try:
            inventory,after=mirror.read()
            if inventory!=plan.profile_inventory or normalize(after)!=normalize(desired):
                raise OmadaApiError('Bulk roaming verification did not match; no write was replayed.')
            count+=1
            if count>=2:break
        except OmadaTransportError:
            count=0
        if clock()>=deadline:raise OmadaApiError('Bulk roaming may have applied but did not verify; no write was replayed.')
        sleep(min(2,deadline-clock()))
    private_verifier(reader,plan,secret,expected)
    for public,key_digest in public_rows:save_state(public,'verified',key_digest)
    result={'state':'verified','target_count':len(plan.targets),'private_changes':plan.public['private_changes'],
            'preserved_passwords':plan.public['preserved_passwords'],'ppsk_writes':writes,'profile_id':plan.before_profile['id']}
    journal(result)
    return result
