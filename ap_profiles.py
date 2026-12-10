"""Review and assign existing WLAN groups to exact APs. Never edit a shared WLAN."""
from copy import deepcopy
from dataclasses import dataclass
import csv
import hashlib
import hmac
from io import StringIO
import json
import time

from omada_api import OmadaApiError, OmadaTransportError
from provisioning import ProvisioningWait
from provisioning_queue import now
from site_wireless import override_payload, record_id
from wireless_management import WirelessRejected


SECURITY={0:'Open',2:'Enterprise',3:'WPA-Personal',4:'PPSK',5:'PPSK / RADIUS'}


class ProfileSettling(OmadaApiError):
    pass


def initialize_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS public_ap_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,site_id TEXT NOT NULL,site_name TEXT NOT NULL,
        ap_mac TEXT NOT NULL UNIQUE,ap_name TEXT NOT NULL,target_id TEXT NOT NULL,target_name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'saved',message TEXT NOT NULL DEFAULT '',preview_token TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,updated_at TEXT NOT NULL,UNIQUE(site_id,ap_name))''')
    db.execute('''CREATE TABLE IF NOT EXISTS ap_profile_catalog (
        site_id TEXT PRIMARY KEY,site_name TEXT NOT NULL,profiles TEXT NOT NULL,checked_at TEXT NOT NULL)''')
    db.execute('''CREATE TABLE IF NOT EXISTS ap_profile_previews (
        token TEXT PRIMARY KEY,site_id TEXT NOT NULL,ap_mac TEXT NOT NULL,target_id TEXT NOT NULL,
        revision TEXT NOT NULL,public_json TEXT NOT NULL,created_at TEXT NOT NULL,consumed INTEGER NOT NULL DEFAULT 0)''')
    db.execute('''CREATE TABLE IF NOT EXISTS ap_action_journal (
        id INTEGER PRIMARY KEY AUTOINCREMENT,site_id TEXT NOT NULL,ap_mac TEXT NOT NULL,
        kind TEXT NOT NULL,request_digest TEXT NOT NULL,state TEXT NOT NULL,created_at TEXT NOT NULL,updated_at TEXT NOT NULL,
        CHECK(state IN ('submitted','verified','unconfirmed','rejected')))''')
    db.execute('CREATE INDEX IF NOT EXISTS ap_action_identity ON ap_action_journal(site_id,ap_mac,kind,request_digest)')
    db.execute('''CREATE TABLE IF NOT EXISTS ap_profile_bindings (
        site_id TEXT NOT NULL,ap_mac TEXT NOT NULL,target_id TEXT NOT NULL,state TEXT NOT NULL,
        digest TEXT NOT NULL DEFAULT '',message TEXT NOT NULL,checked_at TEXT NOT NULL,
        PRIMARY KEY(site_id,ap_mac))''')


def digest(value,secret):
    key=secret.encode() if isinstance(secret,str) else secret
    return hmac.new(key,json.dumps(value,sort_keys=True,separators=(',',':')).encode(),hashlib.sha256).hexdigest()


def catalog(reader,site_id):
    sites=[s for s in reader.list_sites() if s.get('siteId')==site_id]
    if len(sites)!=1:raise OmadaApiError('The selected site is missing or ambiguous.')
    groups=reader.list_wlan_groups(site_id)
    ids=[record_id(g) for g in groups]
    if not all(ids) or len(ids)!=len(set(ids)) or any(g.get('site') not in (None,'',site_id) for g in groups):
        raise OmadaApiError('The wireless profile inventory is incomplete or ambiguous.')
    profiles=[{'id':record_id(g),'name':str(g.get('name') or record_id(g)),
               'default':g.get('primary') is True} for g in groups]
    if sum(p['default'] for p in profiles)>1:raise OmadaApiError('The site reports multiple default wireless profiles.')
    return sites[0],sorted(profiles,key=lambda p:(not p['default'],p['name'].casefold(),p['id']))


def parse_csv(text,model):
    if len(text.encode('utf-8'))>512000:raise OmadaApiError('The public AP CSV is too large; import at most 500 rows at a time.')
    result=[];seen=set();names=set()
    try:rows=list(csv.reader(StringIO(text.lstrip('\ufeff')),strict=True))
    except csv.Error:raise OmadaApiError('The public AP CSV could not be read.') from None
    for line,fields in enumerate(rows,1):
        if not fields or not any(v.strip() for v in fields) or fields[0].lstrip().startswith('#'):continue
        if [v.strip().casefold() for v in fields[:3]]==['site','apname','mac']:
            if result or line!=next((i for i,r in enumerate(rows,1) if r and any(v.strip() for v in r) and not r[0].lstrip().startswith('#')),line):
                raise OmadaApiError('CSV headers must precede data rows.')
            continue
        if len(fields) not in (3,4):raise OmadaApiError(f'Line {line}: enter Site, APName, MAC and optionally Profile.')
        site,name,raw_mac=(v.strip() for v in fields[:3])
        try:mac=model.normalize_mac(raw_mac)
        except ValueError:raise OmadaApiError(f'Line {line}: enter a valid AP MAC.') from None
        validate_ap_name(name)
        if not site or not mac:raise OmadaApiError(f'Line {line}: Site, APName and MAC are required.')
        name=public_ap_name(name,mac)
        if mac in seen or (site.casefold(),name.casefold()) in names:raise OmadaApiError(f'Line {line}: duplicate AP MAC or name in this batch.')
        seen.add(mac);names.add((site.casefold(),name.casefold()))
        result.append({'site_name':site,'ap_name':name,'ap_mac':mac,'profile':fields[3].strip() if len(fields)==4 else ''})
    if not result:raise OmadaApiError('Enter at least one public AP row.')
    if len(result)>500:raise OmadaApiError('Import at most 500 public APs at a time.')
    return result


def public_ap_name(base_name,mac):
    """Public intake only: preserve the base and append the final three MAC octets."""
    validate_ap_name(base_name)
    suffix=mac.replace('-','').replace(':','')[-6:].lower()
    # Accept names copied from this tool without adding the suffix twice.
    name=base_name[:-6]+suffix if base_name.lower().endswith('_'+suffix) else base_name+'_'+suffix
    return validate_ap_name(name)


def validate_ap_name(name):
    if not isinstance(name,str) or not name or name!=name.strip() or len(name)>128 or any(ord(c)<32 or ord(c)==127 for c in name):
        raise OmadaApiError('AP names must contain 1-128 characters without control characters or surrounding spaces.')
    return name


def find_ap(reader,model,site_id,ap_mac,*,pending=False):
    def matches(records):
        found=[]
        for row in records:
            explicit=row.get('mac') or row.get('deviceMac')
            raw=explicit or (row.get('name') if model.device_state(row)[0]=='pending' else '')
            try:value=model.normalize_mac(str(raw or ''))
            except ValueError:continue
            if value==ap_mac:found.append(row)
        if len(found)>1:raise OmadaApiError('The AP MAC is ambiguous in the controller inventory.')
        if found and str(found[0].get('type') or '').casefold()!='ap':raise OmadaApiError('The selected MAC belongs to another device type.')
        if found and (found[0].get('siteId') or found[0].get('site')) not in (None,'',site_id):raise OmadaApiError('The AP belongs to another site; no move was attempted.')
        return found[0] if found else None
    found=matches(reader.list_site_devices(site_id))
    if found or not pending:return found
    found=matches(reader.list_pending_devices(site_id))
    if found:return found
    found=matches(reader.list_unassigned_devices())
    if found and (found.get('siteId') or found.get('site') or model.device_state(found)[0]!='pending'):
        raise OmadaApiError('Global discovery did not return an unassigned Pending AP.')
    return found


def _bases(reader,site,group):
    records=reader.list_ssids(site,group);ids=[record_id(s) for s in records]
    if not all(ids) or len(ids)!=len(set(ids)):raise OmadaApiError('The selected profile has ambiguous SSIDs.')
    result={}
    for identity in ids:
        row=reader.get_ssid_detail(site,group,identity)
        if record_id(row) not in ('',identity):raise OmadaApiError('SSID detail identity disagrees with the selected profile.')
        if type(row.get('deviceType')) is int and not row['deviceType']&1:continue
        if not row.get('name') or type(row.get('security')) is not int or type(row.get('vlanEnable')) is not bool:
            raise OmadaApiError('The selected profile SSID settings are incomplete.')
        result[identity]=row
    return result


def vlan_label(row):
    if row.get('security') in (4,5):return 'PPSK / per-key VLAN'
    if not row.get('vlanEnable'):return 'Default / untagged'
    return str(row.get('vlanPoolIds') or row.get('vlanId') or row.get('vlanSetting') or 'VLAN mapping')


def management(raw):
    if type(raw.get('mvlanEnable')) is not bool or not isinstance(raw.get('ipSetting'),dict):
        raise OmadaApiError('AP management settings are unreadable; no wireless change was sent.')
    return {k:raw.get(k) for k in ('mac','site','mvlanEnable','mvlanNetworkId','ipSetting','ipv6Setting')}


@dataclass(repr=False)
class Snapshot:
    site:dict
    device:dict
    profiles:list
    raw:dict
    bases:dict
    target_id:str
    target:dict
    entries:dict

    @property
    def source_id(self):return str(self.raw['wlanId'])

    def value(self):
        return {'site':self.site['siteId'],'mac':self.raw['mac'],'name':self.device.get('name'),
                'management':management(self.raw),'source':self.source_id,'raw':self.raw['ssidOverrides'],
                'bases':self.bases,'target_id':self.target_id,'target':self.target,'profiles':self.profiles}

    def revision(self,secret):return digest(self.value(),secret)


def read_snapshot(reader,model,site,ap_mac,target_id):
    site_record,profiles=catalog(reader,site)
    if len([p for p in profiles if p['id']==target_id])!=1:raise OmadaApiError('Choose a wireless profile from this site.')
    device=find_ap(reader,model,site,ap_mac)
    if not device or model.device_state(device)[0]!='connected' or device.get('detailStatus') not in (14,15):
        raise ProvisioningWait('The exact AP must be connected and ready before comparing profiles.')
    raw=reader.get_ap_wireless_settings(site,ap_mac)
    if model.normalize_mac(str(raw.get('mac') or ''))!=ap_mac or raw.get('site')!=site:
        raise OmadaApiError('The AP/site configuration identity did not verify.')
    management(raw)
    source=str(raw.get('wlanId') or '')
    if len([p for p in profiles if p['id']==source])!=1:raise OmadaApiError('The current AP profile is missing or ambiguous.')
    detail=reader.get_ap_detail(site,ap_mac)
    detail_group=model.ap_wlan_group_reference(detail)[0]
    if detail_group!=source:raise ProfileSettling('The AP profile views disagree; wait for the controller to settle.')
    bases=_bases(reader,site,source)
    entries=model.ap_wlan_override_entries(reader.get_ap_wlan_override_config(site,ap_mac))
    rows=raw.get('ssidOverrides')
    if not isinstance(rows,list) or any(not isinstance(r,dict) for r in rows):raise OmadaApiError('The complete AP overrides are unreadable.')
    indices=[r.get('index') for r in rows];entry_ids=[e.get('ssidEntryId') for e in entries]
    ssids=[str(e.get('ssidId') or '') for e in entries]
    if (any(type(n) is not int or n<=0 for n in indices) or len(indices)!=len(set(indices))
            or len(entry_ids)!=len(set(entry_ids)) or set(indices)!=set(entry_ids)
            or len(ssids)!=len(set(ssids)) or set(ssids)!=set(bases)):
        raise ProfileSettling('The AP/profile SSID entries are incomplete or ambiguous; wait for the controller to settle.')
    mapped={}
    for entry in entries:
        row=next(r for r in rows if r['index']==entry['ssidEntryId'])
        if any(type(row.get(k)) is not bool for k in ('enable','vlanEnable','ssidEnable')) or entry.get('ssidEnable')!=row['ssidEnable']:
            raise ProfileSettling('The AP override views disagree; compare again after they settle.')
        mapped[str(entry['ssidId'])]=row
    target=bases if target_id==source else _bases(reader,site,target_id)
    return Snapshot(site_record,device,profiles,raw,bases,target_id,target,mapped)


def compatible(snapshot,ssid):
    base=snapshot.bases[ssid];row=snapshot.entries[ssid]
    candidates=[identity for identity,dest in snapshot.target.items()
                if (identity==ssid or dest['name']==base['name']) and dest['security']==base['security']
                and dest.get('band')==base.get('band')]
    if len(candidates)!=1:return '', 'No unique destination SSID with the same base name, security and bands.'
    destination=candidates[0]
    peers=[identity for identity,source in snapshot.bases.items() if source['name']==base['name']]
    if len(peers)!=1:return '', 'The source profile has duplicate SSID names.'
    try:override_payload([row])
    except OmadaApiError:return '', 'The current override cannot be safely read and preserved.'
    if row['enable'] and base['security']==3:
        source=deepcopy(base.get('pskSetting',{}));dest=deepcopy(snapshot.target[destination].get('pskSetting',{}))
        source.pop('securityKey',None);dest.pop('securityKey',None)
        if source!=dest:return '', 'The destination uses different WPA settings.'
    return destination,''


def public_plan(snapshot,secret):
    current=next(p for p in snapshot.profiles if p['id']==snapshot.source_id)
    target=next(p for p in snapshot.profiles if p['id']==snapshot.target_id)
    rows=[]
    for ssid,base in snapshot.bases.items():
        raw=snapshot.entries[ssid];match,reason=compatible(snapshot,ssid)
        password_note=''
        if base['security']==3 and match:
            old=raw.get('psk') if raw['enable'] else base.get('pskSetting',{}).get('securityKey')
            new=snapshot.target[match].get('pskSetting',{}).get('securityKey')
            readable=lambda value:isinstance(value,str) and bool(value) and not set(value)<={'*','\u2022'}
            password_note=('Destination profile password '+('matches.' if old==new else 'differs.')
                           if readable(old) and readable(new) else 'Password comparison unavailable; values stay hidden.')
        rows.append({'ssid_id':ssid,'base_name':base['name'],'name':raw.get('ssid') if raw['enable'] else base['name'],
            'security':SECURITY.get(base['security'],'Other'),'vlan':vlan_label({**raw,'security':None} if raw['vlanEnable'] else base),
            'enabled':raw['ssidEnable'],'name_key_override':raw['enable'],'vlan_override':raw['vlanEnable'],
            'has_override':raw['enable'] or raw['vlanEnable'] or not raw['ssidEnable'],
            'target_ssid':match,'can_keep':bool(match),'keep_reason':reason,'password_note':password_note})
    return {'site_id':snapshot.site['siteId'],'site_name':snapshot.site['name'],'ap_mac':snapshot.raw['mac'],
            'ap_name':snapshot.device.get('name') or snapshot.raw['mac'],'current_id':snapshot.source_id,
            'current_name':current['name'],'target_id':target['id'],'target_name':target['name'],
            'revision':snapshot.revision(secret),'profiles':snapshot.profiles,'rows':rows,
            'target_rows':[{'ssid_id':identity,'name':row['name'],'security':SECURITY.get(row['security'],'Other'),
                'vlan':vlan_label(row)} for identity,row in snapshot.target.items()]}


def _payload(before,after,keep):
    desired={identity:{'ssidEntryId':row['index'],'overrideSsidEnable':False,'overrideVlanEnable':False,'ssidEnable':True}
             for identity,row in after.entries.items()}
    used=set()
    for ssid in keep:
        if ssid not in before.bases:raise OmadaApiError('An override choice no longer belongs to this AP.')
        target,reason=compatible(before,ssid)
        if not target or target in used:raise OmadaApiError('An override cannot be kept: '+(reason or 'ambiguous destination.'))
        used.add(target)
        row=override_payload([before.entries[ssid]])[0]
        row['ssidEntryId']=after.entries[target]['index']
        desired[target]=row
    return sorted(desired.values(),key=lambda r:r['ssidEntryId'])


def claim(model,site,mac,kind,request,secret):
    request_digest=digest(request,secret)
    with model.db_connection() as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute("SELECT 1 FROM ap_action_journal WHERE site_id=? AND ap_mac=? AND kind=? AND request_digest=? AND state IN ('submitted','unconfirmed')",
                (site,mac,kind,request_digest)).fetchone():
            raise OmadaApiError('This action was already submitted. Read its current result before continuing; it will not be replayed.')
        cursor=db.execute("INSERT INTO ap_action_journal(site_id,ap_mac,kind,request_digest,state,created_at,updated_at) VALUES (?,?,?,?,'submitted',?,?)",
            (site,mac,kind,request_digest,now(),now()))
        return cursor.lastrowid


def settle_journal(model,action,state):
    with model.db_connection() as db:db.execute('UPDATE ap_action_journal SET state=?,updated_at=? WHERE id=?',(state,now(),action))


def _write(model,reader,writer,site,mac,kind,request,secret,operation,verify,*,sleep,clock):
    action=claim(model,site,mac,kind,request,secret)
    try:operation()
    except OmadaTransportError:pass
    except OmadaApiError:
        settle_journal(model,action,'rejected');raise WirelessRejected(writer) from None
    except Exception:
        settle_journal(model,action,'unconfirmed');raise OmadaApiError('The action outcome is uncertain. Read current state before continuing; no automatic replay is allowed.') from None
    deadline=clock()+180;consecutive=0
    try:
        while True:
            try:matches=verify()
            except (OmadaTransportError,ProfileSettling,ProvisioningWait):matches=False
            consecutive=consecutive+1 if matches else 0
            if consecutive>=2:
                settle_journal(model,action,'verified');return
            remaining=deadline-clock()
            if remaining<=0:raise OmadaApiError('The submitted action did not verify. Compare current state before continuing; no write was replayed.')
            sleep(min(2,remaining))
    except Exception:
        settle_journal(model,action,'unconfirmed');raise


def apply_profile(reader,writer_factory,model,site,mac,target_id,revision,secret,*,keep=(),sleep=time.sleep,clock=time.monotonic,on_submit=lambda:None):
    """Caller holds enqueue/site gates. Every write has durable intent and read-back."""
    before=read_snapshot(reader,model,site,mac,target_id)
    if not hmac.compare_digest(before.revision(secret),revision):raise OmadaApiError('AP or profile settings changed. Compare again before applying.')
    keep=set(keep)
    _payload(before,before if before.source_id==target_id else _destination_shape(before),keep)
    fresh=read_snapshot(reader,model,site,mac,target_id)
    if fresh.revision(secret)!=revision:raise OmadaApiError('The configuration changed during preflight; no write was sent.')
    on_submit()
    with model.db_connection() as db:
        db.execute("INSERT INTO ap_profile_bindings VALUES (?,?,?,'needs_review','','Profile change pending verification.',?) ON CONFLICT(site_id,ap_mac) DO UPDATE SET target_id=excluded.target_id,state='needs_review',digest='',message=excluded.message,checked_at=excluded.checked_at",(site,mac,target_id,now()))
    writer=None
    def get_writer():
        nonlocal writer
        if writer is None:writer=writer_factory()
        return writer
    def after_read():
        after=read_snapshot(reader,model,site,mac,target_id)
        if management(after.raw)!=management(before.raw) or after.target!=before.target:
            raise OmadaApiError('AP management or shared profile settings drifted. Stop and review.')
        if after.source_id!=before.source_id and _bases(reader,site,before.source_id)!=before.bases:
            raise OmadaApiError('The original shared profile changed during assignment. Stop and review.')
        return after
    if before.source_id!=target_id:
        _write(model,reader,get_writer(),site,mac,'profile',{'source':before.source_id,'target':target_id},secret,
            lambda:get_writer().assign_ap_wlan_group(site,mac,target_id),lambda:after_read().source_id==target_id,sleep=sleep,clock=clock)
    after=after_read()
    if after.source_id!=target_id:raise OmadaApiError('The destination profile assignment is unverified; no override write was sent.')
    desired=_payload(before,after,keep)
    current=override_payload(after.raw['ssidOverrides']) if _readable_overrides(after) else None
    if current!=desired:
        expected_revision=after.revision(secret)
        fresh=after_read()
        if fresh.revision(secret)!=expected_revision:raise OmadaApiError('AP overrides changed before submission; no override write was sent.')
        def verified():
            final=after_read()
            return final.source_id==target_id and _readable_overrides(final) and override_payload(final.raw['ssidOverrides'])==desired
        _write(model,reader,get_writer(),site,mac,'overrides',{'profile':target_id,'desired':desired},secret,
            lambda:get_writer().patch_ap_wlan_override_config(site,mac,desired),verified,sleep=sleep,clock=clock)
    # Even no-op assignments require two final coherent reads.
    final=after_read();second=after_read()
    if any(s.source_id!=target_id or override_payload(s.raw['ssidOverrides'])!=desired for s in (final,second)):
        raise OmadaApiError('Final profile and AP overrides did not verify.')
    signature=binding_digest(second,secret)
    with model.db_connection() as db:
        db.execute("UPDATE ap_profile_bindings SET state='verified',digest=?,message=?,checked_at=? WHERE site_id=? AND ap_mac=?",
            (signature,'Profile and selected override choices verified.',now(),site,mac))
        db.execute('DELETE FROM site_wireless WHERE site_id=? AND ap_mac=?',(site,mac))
    return public_plan(second,secret),'Profile and override choices verified. AP management and shared profiles were preserved.'


def _readable_overrides(snapshot):
    try:override_payload(snapshot.raw['ssidOverrides']);return True
    except OmadaApiError:return False


def _destination_shape(before):
    """Validate keep choices before assignment, without reusing old entry IDs."""
    after=deepcopy(before)
    after.entries={identity:{'index':i+1} for i,identity in enumerate(before.target)}
    return after


def binding_digest(snapshot,secret):
    # Name changes are independent; protect profile, inherited settings and AP overrides.
    return digest({'site':snapshot.site['siteId'],'mac':snapshot.raw['mac'],'group':snapshot.source_id,
        'management':management(snapshot.raw),'bases':snapshot.bases,'overrides':snapshot.raw['ssidOverrides']},secret)


def verify_binding(reader,model,job,secret):
    with model.db_connection() as db:
        row=db.execute('SELECT * FROM ap_profile_bindings WHERE site_id=? AND ap_mac=?',(job['site_id'],job['ap_confirmed_mac'])).fetchone()
    if row is None:return None
    if row['state']!='verified' or not row['digest']:raise OmadaApiError('The custom AP profile needs review in Wireless before provisioning can continue.')
    snapshot=read_snapshot(reader,model,job['site_id'],job['ap_confirmed_mac'],row['target_id'])
    if snapshot.source_id!=row['target_id'] or not hmac.compare_digest(binding_digest(snapshot,secret),row['digest']):
        raise OmadaApiError('The custom AP profile changed. Review it in Wireless; provisioning will not replace it.')
    return 'Verified the operator-selected AP profile and overrides without configuration writes.'


def adopt_pending(reader,writer_factory,model,site,mac,secret,*,sleep=time.sleep,clock=time.monotonic):
    catalog(reader,site)
    device=find_ap(reader,model,site,mac,pending=True)
    if not device:raise ProvisioningWait('This AP has not appeared in the selected site or unassigned Pending inventory yet.')
    state=model.device_state(device)[0]
    if state=='connected' and device.get('detailStatus') in (14,15):return 'AP is already adopted and ready; no adoption request was sent.'
    if state not in ('pending','connected'):raise ProvisioningWait('The AP is listed but unavailable. Restore its connection before continuing.')
    action=None;writer=None
    if state=='pending' and device.get('detailStatus') not in (22,23):
        fresh=find_ap(reader,model,site,mac,pending=True)
        if not fresh or model.device_state(fresh)[0]!='pending' or fresh.get('detailStatus') in (22,23):
            raise ProvisioningWait('The AP state changed during adoption preflight. Review it again.')
        action=claim(model,site,mac,'adopt',{'factory':True},secret)
        try:
            writer=writer_factory()
            writer.start_adopt_device(site,mac)
        except OmadaTransportError:pass
        except OmadaApiError:
            settle_journal(model,action,'rejected');raise WirelessRejected(writer) from None
        except Exception:
            settle_journal(model,action,'unconfirmed');raise OmadaApiError('The adoption outcome is uncertain; inspect current state before continuing.') from None
    deadline=clock()+180;consecutive=0
    try:
        while True:
            try:current=find_ap(reader,model,site,mac)
            except OmadaTransportError:current=None
            ready=current and model.device_state(current)[0]=='connected' and current.get('detailStatus') in (14,15)
            consecutive=consecutive+1 if ready else 0
            if consecutive>=2:
                if action:settle_journal(model,action,'verified')
                return ('Factory AP adoption and ready connectivity verified. Compare the profile before applying it.' if action else
                        'AP ready connectivity verified without submitting adoption. Compare the profile before applying it.')
            if writer is not None and not ready:
                try:result=writer.get_adopt_result(site,mac)
                except OmadaTransportError:result=None
                code=result.get('adoptErrorCode') if isinstance(result,dict) else None
                if code in (-39002,-39003,-39004,-39005,-39329):
                    if action:settle_journal(model,action,'rejected')
                    action=None
                    raise OmadaApiError(f'AP adoption failed (Omada code {code}). No credential fallback or reset was attempted.')
            remaining=deadline-clock()
            if remaining<=0:raise ProvisioningWait('AP adoption/readiness is still unverified after 180s. Review current state; no adoption request will be replayed automatically.')
            sleep(min(3,remaining))
    except Exception:
        if action:settle_journal(model,action,'unconfirmed')
        raise


def rename_ap(reader,writer_factory,model,site,mac,name,secret,*,sleep=time.sleep,clock=time.monotonic):
    validate_ap_name(name)
    before=find_ap(reader,model,site,mac)
    if not before or model.device_state(before)[0]!='connected' or before.get('detailStatus') not in (14,15):
        raise ProvisioningWait('The AP must be ready before naming.')
    if before.get('name')==name:return 'AP name already matches; no write needed.'
    devices=reader.list_site_devices(site)
    if any(str(d.get('name') or '').strip().casefold()==name.casefold() and model.normalize_mac(str(d.get('mac') or ''))!=mac for d in devices):
        raise OmadaApiError('The requested AP name belongs to another site device.')
    raw=reader.get_ap_wireless_settings(site,mac);baseline=management(raw)
    if model.normalize_mac(str(raw.get('mac') or ''))!=mac or raw.get('site')!=site:raise OmadaApiError('AP identity changed before naming.')
    def verify():
        current=find_ap(reader,model,site,mac)
        actual=reader.get_ap_wireless_settings(site,mac)
        if management(actual)!=baseline:raise OmadaApiError('AP management changed during naming; stop and review.')
        return current and model.device_state(current)[0]=='connected' and current.get('name')==name
    writer=writer_factory()
    _write(model,reader,writer,site,mac,'name',{'name':name},secret,lambda:writer.rename_device(site,mac,name,kind='ap'),verify,sleep=sleep,clock=clock)
    return 'AP name and unchanged management settings verified.'
