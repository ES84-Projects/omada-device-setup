"""Public AP intake and explicit per-AP profile comparison/apply routes."""
from datetime import datetime,timezone
import json
import secrets

from flask import Blueprint,abort,redirect,render_template,request,session,url_for

import ap_profiles as profiles
from omada_api import OmadaApiError
from provisioning import ProvisioningWait,safe_message
from provisioning_queue import now


public_ap_views=Blueprint('public_aps',__name__,url_prefix='/public-aps')


def register_routes(model,wireless_views):
    def secret():return model.ppsk_state_secret(model.DB_PATH)

    def require_token():
        if not model.valid_action_token():abort(400,'The form expired. Reload and compare again.')

    def public_job(row_id):
        with model.db_connection() as db:row=db.execute('SELECT * FROM public_ap_jobs WHERE id=?',(row_id,)).fetchone()
        if row is None:abort(404)
        return dict(row)

    def store_catalog(site,items):
        with model.db_connection() as db:
            db.execute('INSERT INTO ap_profile_catalog VALUES (?,?,?,?) ON CONFLICT(site_id) DO UPDATE SET site_name=excluded.site_name,profiles=excluded.profiles,checked_at=excluded.checked_at',
                (site['siteId'],site['name'],json.dumps(items),now()))

    def store_preview(public):
        token=secrets.token_urlsafe(24)
        with model.db_connection() as db:
            db.execute('INSERT INTO ap_profile_previews(token,site_id,ap_mac,target_id,revision,public_json,created_at) VALUES (?,?,?,?,?,?,?)',
                (token,public['site_id'],public['ap_mac'],public['target_id'],public['revision'],json.dumps(public),now()))
        return token

    def preview_record(token,*,consume=False):
        with model.db_connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM ap_profile_previews WHERE token=?',(token,)).fetchone()
            if row is None or row['consumed'] or (datetime.now(timezone.utc)-datetime.fromisoformat(row['created_at'])).total_seconds()>1800:
                raise OmadaApiError('This comparison expired or was already used. Compare current settings again.')
            if consume:db.execute('UPDATE ap_profile_previews SET consumed=1 WHERE token=?',(token,))
            return dict(row)

    def clear_cached_ap(site,mac):
        with model.db_connection() as db:
            db.execute('DELETE FROM site_wireless WHERE site_id=? AND ap_mac=?',(site,mac))

    def mark_customized(site,mac):
        with model.db_connection() as db:
            db.execute("UPDATE site_wireless SET revision='',can_toggle=0,can_edit=0,state='needs_review',message='AP profile change pending verification.' WHERE site_id=? AND ap_mac=?",(site,mac))
            links=db.execute('SELECT id FROM unit_jobs WHERE site_id=? AND ap_confirmed_mac=?',(site,mac)).fetchall()
            for row in links:
                db.execute("INSERT INTO unit_wireless(job_id,managed,state,message) VALUES (?,1,'needs_review','Operator selected a different AP profile.') ON CONFLICT(job_id) DO UPDATE SET managed=1,revision='',state='needs_review',message=excluded.message",(row['id'],))

    def no_resident_claim(mac):
        with model.db_connection() as db:
            row=db.execute("SELECT 1 FROM unit_jobs WHERE ap_confirmed_mac=? OR ap_candidate_mac=?",(mac,mac)).fetchone()
        if row:raise OmadaApiError('This AP is assigned to a resident unit. Use Change profile in Wireless for an intentional resident AP change.')

    def public_status(row_id,state,message,**fields):
        with model.db_connection() as db:
            values={'status':state,'message':message,'updated_at':now(),**fields}
            db.execute('UPDATE public_ap_jobs SET '+','.join(k+'=?' for k in values)+' WHERE id=?',(*values.values(),row_id))

    def render_public(message='',sites=None,selected_site='',selected_profile='',csv_text='',action_result=None):
        with model.db_connection() as db:
            catalogs=[dict(r) for r in db.execute('SELECT * FROM ap_profile_catalog ORDER BY site_name')]
            all_jobs=[dict(r) for r in db.execute('SELECT * FROM public_ap_jobs ORDER BY id')]
            jobs=[job for job in all_jobs if job['status']!='verified']
            for job in jobs:
                record=next((c for c in catalogs if c['site_id']==job['site_id']),None)
                job['profiles']=json.loads(record['profiles']) if record else []
                job['preview']=None
                if job['preview_token']:
                    row=db.execute('SELECT public_json,consumed FROM ap_profile_previews WHERE token=?',(job['preview_token'],)).fetchone()
                    if row and not row['consumed']:job['preview']=json.loads(row['public_json'])
            paused=bool(db.execute('SELECT paused FROM provision_queue_control WHERE id=1').fetchone()[0])
        if sites is None:sites=[{'siteId':c['site_id'],'name':c['site_name']} for c in catalogs]
        selected_site=selected_site or session.get('public_ap_site','')
        record=next((c for c in catalogs if c['site_id']==selected_site),None)
        items=json.loads(record['profiles']) if record else []
        selected_profile=selected_profile or next((p['id'] for p in items if p['default']),'')
        return render_template('public_aps.html',jobs=jobs,notice=message,sites=sites,site_id=selected_site,
            profiles=items,profile_id=selected_profile,queue_paused=paused,csv_text=csv_text,
            public_work_count=len(jobs),public_summary_count=len(all_jobs)-len(jobs),action_result=action_result)

    def archived_response(job):
        message=f"{job['ap_name']} is verified and saved in Public APs Summary."
        return render_public(message,action_result={'id':job['id'],'state':'verified','message':message})

    @public_ap_views.get('')
    def index():
        model.get_provisioner()
        session.setdefault('csrf_token',secrets.token_hex(24))
        return render_public(request.args.get('notice',''))

    @public_ap_views.get('/summary')
    def summary():
        session.setdefault('csrf_token',secrets.token_hex(24))
        with model.db_connection() as db:
            all_jobs=[dict(row) for row in db.execute('SELECT * FROM public_ap_jobs ORDER BY updated_at DESC,id DESC')]
        verified=[job for job in all_jobs if job['status']=='verified']
        return render_template('public_ap_summary.html',jobs=verified,public_summary_count=len(verified),
            public_work_count=len(all_jobs)-len(verified))

    @public_ap_views.post('/load')
    def load():
        require_token()
        try:
            reader=model.OmadaClient();sites=[s for s in reader.list_sites() if s.get('siteId') and s.get('name')]
            site=request.form.get('site_id') or session.get('public_ap_site') or (sites[0]['siteId'] if sites else '')
            selected,items=profiles.catalog(reader,site);store_catalog(selected,items);session['public_ap_site']=site
            return render_public('Wireless profiles loaded. The site default is selected.',sites=sites,selected_site=site)
        except OmadaApiError:
            return render_public('Profiles could not be loaded. Check controller connectivity and permissions.')

    @public_ap_views.post('/import')
    def import_csv():
        require_token();text=request.form.get('csv_text','')
        try:
            rows=profiles.parse_csv(text,model);reader=model.OmadaClient();sites=reader.list_sites();catalogs={};prepared=[]
            for row in rows:
                no_resident_claim(row['ap_mac'])
                matches=[s for s in sites if str(s.get('name') or '').strip().casefold()==row['site_name'].casefold()]
                if len(matches)!=1 or not matches[0].get('siteId'):raise OmadaApiError('Each CSV site must match exactly one controller site.')
                site=matches[0]['siteId']
                if site not in catalogs:catalogs[site]=profiles.catalog(reader,site)
                _,items=catalogs[site]
                if row['profile']:
                    chosen=[p for p in items if p['id']==row['profile'] or p['name']==row['profile']]
                elif site==request.form.get('site_id') and request.form.get('profile_id'):
                    chosen=[p for p in items if p['id']==request.form['profile_id']]
                else:chosen=[p for p in items if p['default']]
                if len(chosen)!=1:raise OmadaApiError('Select a unique profile for each site; a missing/ambiguous default cannot be guessed.')
                prepared.append({**row,'site_id':site,'site_name':matches[0]['name'],'target_id':chosen[0]['id'],'target_name':chosen[0]['name']})
            manager=model.get_provisioner()
            with manager.lock,model.db_connection() as db:
                db.execute('BEGIN IMMEDIATE')
                for row in prepared:
                    if db.execute('SELECT 1 FROM public_ap_jobs WHERE ap_mac=? OR (site_id=? AND lower(ap_name)=lower(?))',
                            (row['ap_mac'],row['site_id'],row['ap_name'])).fetchone():raise OmadaApiError('An AP MAC or name is already saved in Public APs, including Summary. No rows were imported.')
                    if db.execute('SELECT 1 FROM unit_jobs WHERE ap_confirmed_mac=? OR ap_candidate_mac=?',(row['ap_mac'],row['ap_mac'])).fetchone():raise OmadaApiError('A resident unit claimed this AP during import.')
                    db.execute('INSERT INTO public_ap_jobs(site_id,site_name,ap_mac,ap_name,target_id,target_name,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',
                        (row['site_id'],row['site_name'],row['ap_mac'],row['ap_name'],row['target_id'],row['target_name'],now(),now()))
            for selected,items in catalogs.values():store_catalog(selected,items)
            return render_public(f'Saved {len(prepared)} public APs locally. Review before adoption or configuration.')
        except OmadaApiError as exc:return render_public(safe_message(exc),csv_text=text)

    @public_ap_views.post('/<int:row_id>/review')
    def review(row_id):
        require_token();job=public_job(row_id)
        if job['status']=='verified':return archived_response(job)
        try:
            with model.profile_password_window(job['site_id'],job['ap_mac']):
                job=public_job(row_id)
                if job['status']=='verified':return archived_response(job)
                target=request.form.get('profile_id') or job['target_id']
                reader=model.OmadaClient();site,items=profiles.catalog(reader,job['site_id'])
                chosen=[p for p in items if p['id']==target]
                if len(chosen)!=1:raise OmadaApiError('Select a profile belonging to this AP site.')
                store_catalog(site,items);no_resident_claim(job['ap_mac'])
                device=profiles.find_ap(reader,model,job['site_id'],job['ap_mac'],pending=True)
                if not device:raise ProvisioningWait('The AP is not discoverable yet; no action was submitted.')
                state=model.device_state(device)[0]
                if state=='pending':
                    public_status(row_id,'pending','Exact Pending AP found. Adopt it first, then compare its actual overrides.',target_id=target,target_name=chosen[0]['name'],preview_token='')
                elif state=='connected':
                    public=profiles.public_plan(profiles.read_snapshot(reader,model,job['site_id'],job['ap_mac'],target),secret())
                    token=store_preview(public)
                    public_status(row_id,'reviewed','Comparison is ready. Choose which compatible overrides to keep.',target_id=target,target_name=chosen[0]['name'],preview_token=token)
                else:raise ProvisioningWait('The AP is listed but not connected; restore connectivity before continuing.')
        except OmadaApiError as exc:public_status(row_id,'needs_review',safe_message(exc),preview_token='')
        return render_public()

    @public_ap_views.post('/<int:row_id>/adopt')
    def adopt(row_id):
        require_token();job=public_job(row_id)
        if job['status']=='verified':return archived_response(job)
        try:
            with model.profile_password_window(job['site_id'],job['ap_mac']):
                job=public_job(row_id)
                if job['status']=='verified':return archived_response(job)
                no_resident_claim(job['ap_mac'])
                with model.db_connection() as db:
                    if db.execute('SELECT paused FROM provision_queue_control WHERE id=1').fetchone()[0]:raise OmadaApiError('Resume the provisioning queue before adopting public APs.')
                public_status(row_id,'adopting','Waiting for factory adoption and ready connectivity.',preview_token='')
                message=profiles.adopt_pending(model.OmadaClient(),model.OmadaWriteClient,model,job['site_id'],job['ap_mac'],secret())
                public_status(row_id,'adopted',message)
        except OmadaApiError as exc:public_status(row_id,'needs_review',safe_message(exc),preview_token='')
        except Exception:public_status(row_id,'needs_review','Adoption outcome is uncertain. Review current state before continuing.',preview_token='')
        return render_public()

    @public_ap_views.post('/<int:row_id>/apply')
    def apply(row_id):
        require_token();job=public_job(row_id)
        if job['status']=='verified':return archived_response(job)
        try:
            with model.profile_password_window(job['site_id'],job['ap_mac']):
                job=public_job(row_id)
                if job['status']=='verified':return archived_response(job)
                no_resident_claim(job['ap_mac'])
                with model.db_connection() as db:
                    if db.execute('SELECT paused FROM provision_queue_control WHERE id=1').fetchone()[0]:raise OmadaApiError('Resume the provisioning queue before applying public AP changes.')
                token=request.form.get('preview_token','')
                if token!=job['preview_token']:raise OmadaApiError('This public AP comparison is stale. Review again.')
                saved=preview_record(token)
                if (saved['site_id'],saved['ap_mac'],saved['target_id'])!=(job['site_id'],job['ap_mac'],job['target_id']):raise OmadaApiError('The saved AP selection changed. Compare again.')
                reader=model.OmadaClient()
                # Catch naming conflicts before any profile mutation.
                devices=reader.list_site_devices(job['site_id'])
                if any(str(d.get('name') or '').casefold()==job['ap_name'].casefold() and model.normalize_mac(str(d.get('mac') or ''))!=job['ap_mac'] for d in devices):raise OmadaApiError('The requested AP name belongs to another site device.')
                preview_record(token,consume=True)
                public_status(row_id,'applying','Applying reviewed profile, override choices and AP name.',preview_token='')
                _,message=profiles.apply_profile(reader,model.OmadaWriteClient,model,job['site_id'],job['ap_mac'],job['target_id'],saved['revision'],secret(),keep=request.form.getlist('keep_ssid'))
                profiles.rename_ap(reader,model.OmadaWriteClient,model,job['site_id'],job['ap_mac'],job['ap_name'],secret())
                public_status(row_id,'verified',message+' AP name verified.')
                return archived_response(public_job(row_id))
        except OmadaApiError as exc:public_status(row_id,'needs_review',safe_message(exc),preview_token='')
        except Exception:public_status(row_id,'needs_review','A change may have applied but did not verify. Review current state before continuing.',preview_token='')
        return render_public()

    @public_ap_views.post('/<int:row_id>/remove')
    def remove(row_id):
        require_token();job=public_job(row_id)
        if job['status']=='verified':return archived_response(job)
        with model.profile_password_window(job['site_id'],job['ap_mac']):
            job=public_job(row_id)
            if job['status']=='verified':return archived_response(job)
            with model.db_connection() as db:db.execute('DELETE FROM public_ap_jobs WHERE id=?',(row_id,))
        return render_public('Removed the local public AP row. Controller configuration and action history were preserved.')

    def render_profile(public=None,token='',message='',site='',mac='',items=None):
        return render_template('ap_profile.html',preview=public,preview_token=token,notice=message,
            site_id=site,ap_mac=mac,profiles=items or (public['profiles'] if public else []))

    @wireless_views.get('/profile')
    def profile_page():
        model.get_provisioner();session.setdefault('csrf_token',secrets.token_hex(24))
        site=request.args.get('site_id','')
        try:mac=model.normalize_mac(request.args.get('ap_mac',''))
        except ValueError:abort(400)
        try:
            reader=model.OmadaClient();_,items=profiles.catalog(reader,site)
            device=profiles.find_ap(reader,model,site,mac)
            if not device:raise OmadaApiError('The selected AP is unavailable in this site.')
            raw=reader.get_ap_wireless_settings(site,mac)
            current=str(raw.get('wlanId') or '')
            snapshot=profiles.read_snapshot(reader,model,site,mac,current)
            public=profiles.public_plan(snapshot,secret())
            return render_profile(public,site=site,mac=mac,message='Choose a profile, then compare current settings.')
        except OmadaApiError as exc:return render_profile(message=safe_message(exc),site=site,mac=mac)

    @wireless_views.post('/profile/compare')
    def profile_compare():
        require_token();site=request.form.get('site_id','')
        try:
            mac=model.normalize_mac(request.form.get('ap_mac',''));target=request.form.get('profile_id','')
            public=profiles.public_plan(profiles.read_snapshot(model.OmadaClient(),model,site,mac,target),secret())
            return render_profile(public,store_preview(public),site=site,mac=mac)
        except (OmadaApiError,ValueError) as exc:
            return render_profile(message=safe_message(exc),site=site,mac=request.form.get('ap_mac',''))

    @wireless_views.post('/profile/apply')
    def profile_apply():
        require_token();saved=None
        try:
            saved=preview_record(request.form.get('preview_token',''))
            with model.profile_password_window(saved['site_id'],saved['ap_mac']):
                preview_record(saved['token'],consume=True)
                public,message=profiles.apply_profile(model.OmadaClient(),model.OmadaWriteClient,model,
                    saved['site_id'],saved['ap_mac'],saved['target_id'],saved['revision'],secret(),keep=request.form.getlist('keep_ssid'),
                    on_submit=lambda:mark_customized(saved['site_id'],saved['ap_mac']))
                clear_cached_ap(saved['site_id'],saved['ap_mac'])
                return render_profile(public,site=saved['site_id'],mac=saved['ap_mac'],message=message)
        except OmadaApiError as exc:message=safe_message(exc)
        except Exception:message='A change may have applied but did not verify. Compare current settings before continuing.'
        return render_profile(message=message,site=saved['site_id'] if saved else '',mac=saved['ap_mac'] if saved else '')
