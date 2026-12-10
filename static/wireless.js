(() => {
  const root = document.getElementById('wireless-management');
  if (!root) return;
  const search = root.querySelector('#wireless-search');
  const filter = root.querySelector('#wireless-filter');
  const scan = root.querySelector('#wireless-refresh-visible');
  const feedback = root.querySelector('#wireless-feedback');
  const siteSelect = root.querySelector('#wireless-site');
  const reload = root.querySelector('#wireless-reload-site');
  const storageKey = 'omada.wireless.site-view.v2';
  let pending = false;
  let scanning = false;
  let stopScan = false;
  let loading = false;
  let pendingOpen = [];

  function rememberView() {
    const open = [...root.querySelectorAll('.wireless-edit[aria-expanded="true"]')]
      .map(button => button.closest('.wireless-row').dataset.jobId);
    // Store view state only. SSID drafts and passwords never enter storage.
    try { sessionStorage.setItem(storageKey, JSON.stringify({ search: search.value, filter: filter.value, open, siteId: root.dataset.siteId })); } catch (_) {}
  }

  function applyFilter() {
    const query = search.value.toLocaleLowerCase().trim();
    const rows = [...root.querySelectorAll('.wireless-row')];
    let count = 0;
    rows.forEach(row => {
      const visible = row.dataset.search.toLocaleLowerCase().includes(query)
        && (filter.value === 'all' || row.dataset.wifiStatus === filter.value);
      row.hidden = !visible;
      const detail = document.getElementById(`wireless-details-${row.dataset.jobId}`);
      detail.hidden = !visible || row.querySelector('.wireless-edit')?.getAttribute('aria-expanded') !== 'true';
      if (visible) count++;
    });
    root.querySelector('#wireless-filter-count').textContent = `${count} of ${rows.length} SSIDs shown`;
    rememberView();
  }

  function setOpen(row, open) {
    const button = row.querySelector('.wireless-edit');
    if (!button) return;
    button.setAttribute('aria-expanded', String(open));
    document.getElementById(button.getAttribute('aria-controls')).hidden = !open || row.hidden;
  }

  function setBusy() {
    root.querySelectorAll('button[type="submit"]').forEach(button => {
      button.disabled = pending || scanning || loading || (root.dataset.loadFailed === '1' && button.closest('form').dataset.operation !== 'refresh');
    });
    scan.disabled = loading || (pending && !scanning);
    scan.textContent = scanning ? (stopScan ? 'Stopping refresh…' : 'Stop refresh after this AP') : 'Refresh visible';
    reload.disabled = loading || pending || scanning;
    siteSelect.disabled = loading || pending || scanning;
  }

  function captureRows(rows, submittedId = '') {
    return new Map(rows.map(row => {
      const detail = document.getElementById(`wireless-details-${row.dataset.jobId}`);
      const drafts = row.dataset.jobId !== submittedId ? [...detail.querySelectorAll('input:not([type="hidden"])')]
        .filter(input => input.value !== input.defaultValue).map(input => [input.name, input.value]) : [];
      return [row.dataset.jobId, { open: row.querySelector('.wireless-edit')?.getAttribute('aria-expanded') === 'true', drafts }];
    }));
  }

  function restoreRows(saved) {
    for (const row of root.querySelectorAll('.wireless-row')) {
      const state = saved.get(row.dataset.jobId);
      if (!state) continue;
      const detail = document.getElementById(`wireless-details-${row.dataset.jobId}`);
      for (const [name, value] of state.drafts) {
        const input = [...detail.querySelectorAll('input')].find(input => input.name === name);
        if (input) input.value = value;
      }
      setOpen(row, state.open);
    }
  }

  async function loadSite(selected = '', keepDrafts = true) {
    if (loading || pending || scanning) return;
    const saved = keepDrafts ? captureRows([...root.querySelectorAll('.wireless-row')]) : new Map();
    const position = { x: scrollX, y: scrollY };
    loading = true; setBusy();
    feedback.textContent = 'Loading current AP and SSID status from the controller…';
    const data = new FormData();
    data.set('csrf_token', root.dataset.token);
    data.set('site_id', selected);
    try {
      const response = await fetch(root.dataset.loadUrl, { method: 'POST', body: data, credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok) throw new Error('Unexpected response');
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const incoming = page.getElementById('wireless-management');
      if (!incoming) throw new Error('Unexpected page');
      root.querySelector('tbody').replaceChildren(...incoming.querySelector('tbody').childNodes);
      siteSelect.replaceChildren(...incoming.querySelector('#wireless-site').childNodes);
      root.dataset.siteId = incoming.dataset.siteId;
      siteSelect.value = root.dataset.siteId;
      root.dataset.autoLoad = '0';
      root.dataset.loadFailed = '0';
      root.querySelector('.wireless-unit-count').textContent = incoming.querySelector('.wireless-unit-count').textContent;
      feedback.textContent = incoming.querySelector('#wireless-feedback').textContent;
      restoreRows(saved);
      for (const id of pendingOpen) {
        const row = [...root.querySelectorAll('.wireless-row')].find(row => row.dataset.jobId === id);
        if (row) setOpen(row, true);
      }
      pendingOpen = [];
      applyFilter();
      window.scrollTo(position.x, position.y);
    } catch (_) {
      root.dataset.loadFailed = '1';
      feedback.textContent = 'Current site status could not be loaded. Any rows still shown are from the earlier load; editing is blocked until Reload site succeeds.';
    } finally {
      loading = false; setBusy();
    }
  }

  async function submit(form, scanLabel = '') {
    if (pending) return false;
    const oldRow = form.closest('.wireless-row, .wireless-details');
    const id = oldRow.dataset.jobId;
    const summary = root.querySelector(`.wireless-row[data-job-id="${id}"]`);
    const operation = form.dataset.operation;
    const apMac = summary.dataset.apMac;
    const peers = [...root.querySelectorAll('.wireless-row')].filter(row => row.dataset.apMac === apMac);
    const saved = captureRows(peers, operation === 'settings' ? id : '');
    const data = new FormData(form);
    const position = { x: window.scrollX, y: window.scrollY };
    const tableScroll = root.querySelector('.table-wrap').scrollLeft;
    pending = true;
    setBusy();
    feedback.textContent = `${scanLabel}${operation === 'refresh' ? 'Reading wireless status…' : 'Applying wireless settings and checking read-back…'}`;
    try {
      const response = await fetch(form.action, { method: 'POST', body: data, credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok) throw new Error('Unexpected response');
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const incoming = page.getElementById('wireless-management');
      const newRows = incoming ? [...incoming.querySelectorAll('.wireless-row')].filter(row => row.dataset.apMac === apMac) : [];
      if (!incoming || !newRows.length) throw new Error('Unexpected page');
      const oldDetails = peers.map(row => document.getElementById(`wireless-details-${row.dataset.jobId}`));
      const fragment = document.createDocumentFragment();
      for (const row of newRows) {
        fragment.append(row, page.getElementById(`wireless-details-${row.dataset.jobId}`));
      }
      peers[0].before(fragment);
      oldDetails.forEach(detail => detail.remove());
      peers.forEach(row => row.remove());
      restoreRows(saved);
      feedback.textContent = scanLabel + (incoming.querySelector('#wireless-feedback')?.textContent || 'Wireless status updated.');
      applyFilter();
      root.querySelector('.table-wrap').scrollLeft = tableScroll;
      window.scrollTo(position.x, position.y);
      return true;
    } catch (_) {
      // Leave the current DOM/drafts intact. Never replay a configuration POST.
      feedback.textContent = 'The result could not be loaded. A change may already have applied. Refresh this unit before retrying; nothing was automatically resubmitted.';
      return false;
    } finally {
      pending = false;
      setBusy();
    }
  }

  root.addEventListener('submit', event => {
    const form = event.target;
    if (!form.matches('form[data-operation]')) return;
    event.preventDefault();
    if (!pending && !scanning && !loading) void submit(form);
  });
  root.addEventListener('click', event => {
    const button = event.target.closest('.wireless-edit');
    if (!button) return;
    const row = button.closest('.wireless-row');
    setOpen(row, button.getAttribute('aria-expanded') !== 'true');
    rememberView();
  });
  search.addEventListener('input', applyFilter);
  filter.addEventListener('change', applyFilter);
  scan.addEventListener('click', async () => {
    if (scanning) { stopScan = true; setBusy(); return; }
    if (pending || loading) return;
    const ids = [...new Map([...root.querySelectorAll('.wireless-row')].filter(row => !row.hidden)
      .map(row => [row.dataset.apMac, row.dataset.jobId])).values()];
    scanning = true; stopScan = false; setBusy();
    let checked = 0;
    for (const id of ids) {
      if (stopScan) break;
      const form = root.querySelector(`.wireless-row[data-job-id="${id}"] form[data-operation="refresh"]`);
      if (!form || !await submit(form, `${checked + 1}/${ids.length} · `)) break;
      checked++;
    }
    scanning = false;
    feedback.textContent = `${stopScan ? 'Refresh stopped' : 'Refresh finished'} after ${checked} AP${checked === 1 ? '' : 's'}. ${feedback.textContent}`;
    setBusy();
  });

  let rememberedSite = '';
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
    if (saved) {
      search.value = saved.search || '';
      filter.value = saved.filter || 'all';
      rememberedSite = saved.siteId || '';
      pendingOpen = saved.open || [];
      for (const id of saved.open || []) {
        const row = [...root.querySelectorAll('.wireless-row')].find(row => row.dataset.jobId === id);
        if (row) setOpen(row, true);
      }
    }
  } catch (_) {}
  applyFilter();
  siteSelect.addEventListener('change', () => {
    search.value = ''; filter.value = 'all'; pendingOpen = [];
    void loadSite(siteSelect.value, false);
  });
  reload.addEventListener('click', () => { void loadSite(root.dataset.siteId || siteSelect.value); });
  if (root.dataset.autoLoad === '1') void loadSite(root.dataset.siteId || rememberedSite);
})();
