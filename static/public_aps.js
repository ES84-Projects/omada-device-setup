(() => {
  document.querySelectorAll('.public-ap-verified-time').forEach(el=>{const date=new Date(el.dateTime);if(!Number.isNaN(date.getTime()))el.textContent=new Intl.DateTimeFormat('en-US',{timeZone:'America/New_York',year:'numeric',month:'short',day:'numeric',hour:'numeric',minute:'2-digit',timeZoneName:'short'}).format(date);});
  const root=document.getElementById('public-ap-list');if(!root)return;
  let busy=false;
  const feedback=root.querySelector('#ap-batch-feedback');
  function lock(value){root.querySelectorAll('button').forEach(b=>{if(value){b.dataset.wasDisabled=String(b.disabled);b.disabled=true;}else{b.disabled=b.dataset.wasDisabled==='true';delete b.dataset.wasDisabled;}});}
  function drafts(except=''){return new Map([...root.querySelectorAll('.public-ap-row')].filter(r=>r.dataset.id!==except).map(r=>[r.dataset.id,{profile:r.querySelector('select')?.value,keep:[...r.querySelectorAll('[name="keep_ssid"]:checked')].map(c=>c.value),open:r.querySelector('details')?.open}]));}
  function restore(saved){for(const row of root.querySelectorAll('.public-ap-row')){const d=saved.get(row.dataset.id);if(!d)continue;const select=row.querySelector('select');if(select&&[...select.options].some(o=>o.value===d.profile))select.value=d.profile;row.querySelectorAll('[name="keep_ssid"]').forEach(c=>c.checked=d.keep.includes(c.value));if(row.querySelector('details'))row.querySelector('details').open=d.open;}}
  async function send(form){
    const row=form.closest('.public-ap-row'),id=row.dataset.id,action=form.dataset.apAction;
    const saved=drafts(id),position={x:scrollX,y:scrollY};
    feedback.textContent=action==='adopt'?'Adopting AP and waiting for ready connectivity…':action==='apply'?'Applying reviewed AP settings and verifying…':'Reading AP status…';
    try{
      const response=await fetch(form.action,{method:'POST',body:new FormData(form),credentials:'same-origin',cache:'no-store'});
      if(!response.ok)throw new Error();
      const page=new DOMParser().parseFromString(await response.text(),'text/html');
      const incoming=page.querySelector(`.public-ap-row[data-id="${id}"]`);
      const receipt=page.querySelector(`#public-ap-action-result[data-id="${id}"][data-state="verified"]`);
      if(incoming){row.replaceWith(incoming);incoming.querySelectorAll('button').forEach(b=>{b.dataset.wasDisabled=String(b.disabled);b.disabled=true;});}else if(receipt||action==='remove'){row.remove();}else throw new Error();
      document.querySelectorAll('[data-public-ap-count]').forEach(el=>{const value=page.querySelector(`[data-public-ap-count="${el.dataset.publicApCount}"]`);if(value)el.textContent=value.textContent;});
      if(!root.querySelector('.public-ap-row')&&!root.querySelector('.public-ap-empty')){const empty=document.createElement('p');empty.className='empty-state public-ap-empty';empty.textContent='No unfinished public APs. Verified APs are saved in Summary.';root.querySelector('#public-ap-rows').append(empty);}
      restore(saved);window.scrollTo(position.x,position.y);
      const state=incoming?.dataset.state||receipt?.dataset.state;
      feedback.textContent=receipt?.dataset.message||incoming?.querySelector('p[role="status"]')?.textContent||'Local row removed.';
      return action==='review'?['reviewed','pending'].includes(state):action==='adopt'?state==='adopted':action==='apply'?state==='verified':true;
    }catch(_){feedback.textContent='The result could not be loaded. A change may have applied. Review current state before continuing; no request was replayed.';return false;}
  }
  root.addEventListener('change',e=>{if(!e.target.matches('select[name="profile_id"]'))return;const row=e.target.closest('.public-ap-row');row.dataset.profileDirty='1';row.querySelectorAll('[data-ap-action="apply"] button,[data-ap-action="apply"] input').forEach(el=>el.disabled=true);});
  root.addEventListener('submit',async e=>{
    const form=e.target;if(!form.matches('[data-ap-action]'))return;e.preventDefault();if(busy)return;
    const action=form.dataset.apAction;
    if(['adopt','apply'].includes(action)&&!confirm(action==='adopt'?'Adopt this exact AP using factory defaults and wait for it to become ready?':'Apply the reviewed profile, keep/discard choices and AP name? Connected clients may need to reconnect.'))return;
    busy=true;lock(true);
    // FormData must retain choices while buttons are disabled; inputs stay enabled.
    try{await send(form);}finally{busy=false;lock(false);}
  });
  async function batch(action){
    if(busy)return;
    const query=action==='adopt'?'.public-ap-row[data-state="pending"]':action==='apply'?'.public-ap-row[data-state="reviewed"]':'.public-ap-row';
    const ids=[...root.querySelectorAll(query)].filter(r=>!r.dataset.profileDirty||action==='review').map(r=>r.dataset.id);
    if(!ids.length){feedback.textContent='No eligible APs for this action.';return;}
    if(action!=='review'&&!confirm(`${action==='adopt'?'Adopt':'Apply reviewed settings to'} ${ids.length} AP(s)? Each AP is verified before continuing.`))return;
    busy=true;lock(true);let done=0;
    try{for(const id of ids){const row=root.querySelector(`.public-ap-row[data-id="${id}"]`);const form=row?.querySelector(`[data-ap-action="${action}"]`);if(!form||!await send(form))break;done++;}}finally{busy=false;lock(false);feedback.textContent=`${done}/${ids.length} AP(s) finished. ${feedback.textContent}`;}
  }
  root.querySelector('#ap-review-all').addEventListener('click',()=>void batch('review'));
  root.querySelector('#ap-adopt-pending')?.addEventListener('click',()=>void batch('adopt'));
  root.querySelector('#ap-apply-reviewed')?.addEventListener('click',()=>void batch('apply'));
  document.querySelector('#public-ap-file')?.addEventListener('change',async e=>{const file=e.target.files[0];if(!file)return;if(file.size>512000){feedback.textContent='Import at most 500 rows in a CSV smaller than 512 KB.';return;}document.querySelector('textarea[name="csv_text"]').value=await file.text();});
})();
