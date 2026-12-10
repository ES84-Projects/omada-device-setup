(() => {
  const queue = document.getElementById('unit-queue');
  if (!queue) return;

  const storageKey = 'omada.queue.details.v1';
  const markup = new WeakMap();
  let pending = false;
  let revision = 0;
  let polling = false;

  function rememberRows(root) {
    root.querySelectorAll('.unit-summary-row, .unit-details-row').forEach(row => {
      if (!markup.has(row)) markup.set(row, row.outerHTML);
    });
  }

  function setExpanded(row, expanded) {
    const detail = document.getElementById(row.getAttribute('aria-controls'));
    row.setAttribute('aria-expanded', String(expanded));
    const button = row.querySelector('.details-toggle');
    button.setAttribute('aria-expanded', String(expanded));
    button.textContent = expanded ? 'Hide details' : 'Details';
    if (detail) detail.hidden = !expanded;
  }

  function saveExpansion() {
    const expanded = [...queue.querySelectorAll('.unit-summary-row[aria-expanded="true"]')]
      .map(row => row.dataset.jobId);
    const reviews = [...queue.querySelectorAll('.unit-details-row details[open]')]
      .map(detail => [detail.closest('.unit-details-row').id, detail.dataset.reviewKey]);
    try { sessionStorage.setItem(storageKey, JSON.stringify({ expanded, reviews, workersOpen: queue.querySelector('.worker-panel')?.open })); } catch (_) { /* Storage is optional. */ }
  }

  rememberRows(queue);
  try {
    const saved = JSON.parse(sessionStorage.getItem(storageKey) || 'null');
    if (saved) {
      const workerPanel = queue.querySelector('.worker-panel');
      if (workerPanel && typeof saved.workersOpen === 'boolean') workerPanel.open = saved.workersOpen;
      queue.querySelectorAll('.unit-summary-row').forEach(row => {
        setExpanded(row, saved.expanded.includes(row.dataset.jobId));
      });
      for (const [id, key] of saved.reviews) {
        const row = document.getElementById(id);
        const review = row && [...row.querySelectorAll('details')].find(item => item.dataset.reviewKey === key);
        if (review) review.open = true;
      }
    }
  } catch (_) { /* A stale or unavailable session store must not prevent queue actions. */ }

  queue.addEventListener('click', event => {
    const jump = event.target.closest('[data-worker-job]');
    if (jump) {
      const summary = queue.querySelector(`.unit-summary-row[data-job-id="${jump.dataset.workerJob}"]`);
      if (summary) {
        setExpanded(summary, true);
        saveExpansion();
        document.getElementById(summary.getAttribute('aria-controls'))?.scrollIntoView({ block: 'start', behavior: 'smooth' });
        summary.querySelector('.details-toggle')?.focus({ preventScroll: true });
      }
      return;
    }
    const row = event.target.closest('.unit-summary-row');
    if (!row) return;
    if (event.target.closest('a, input, select, textarea, button:not(.details-toggle)')) return;
    if (window.getSelection()?.toString()) return;
    setExpanded(row, row.getAttribute('aria-expanded') !== 'true');
    saveExpansion();
  });

  queue.addEventListener('keydown', event => {
    if (!event.target.matches('.unit-summary-row') || !['Enter', ' '].includes(event.key)) return;
    event.preventDefault();
    setExpanded(event.target, event.target.getAttribute('aria-expanded') !== 'true');
    saveExpansion();
  });
  queue.addEventListener('toggle', saveExpansion, true);

  function viewport(surviving) {
    const row = [...queue.querySelectorAll('.unit-summary-row')].find(item => (!surviving || surviving.has(item.dataset.jobId)) && item.getBoundingClientRect().bottom > 0);
    return { x: window.scrollX, y: window.scrollY, id: row?.dataset.jobId, top: row?.getBoundingClientRect().top };
  }

  function restoreViewport(state) {
    const row = [...queue.querySelectorAll('.unit-summary-row')].find(item => item.dataset.jobId === state.id);
    const y = row ? window.scrollY + row.getBoundingClientRect().top - state.top : state.y;
    window.scrollTo({ left: state.x, top: y, behavior: 'instant' });
  }

  function showFeedback(message, error = false) {
    const feedback = document.getElementById('queue-feedback');
    feedback.textContent = message;
    feedback.dataset.error = String(error);
  }

  function refreshQueue(incoming, submittedForm = null, submittedBody = null) {
    // Capture at response time: operators can keep opening rows and editing while waiting.
    const position = viewport(new Set([...incoming.querySelectorAll('.unit-summary-row')].map(row => row.dataset.jobId)));
    const workerPanel = queue.querySelector('.worker-panel');
    const nextWorkerPanel = incoming.querySelector('.worker-panel');
    if (workerPanel && nextWorkerPanel) nextWorkerPanel.open = workerPanel.open;
    const focused = document.activeElement;
    const focusedJob = focused.closest('.unit-details-row')?.id;
    const selection = typeof focused.selectionStart === 'number' ? [focused.selectionStart, focused.selectionEnd] : null;
    const existing = new Map([...queue.querySelectorAll('.unit-summary-row')].map(row => [row.dataset.jobId, row]));
    const scrollPositions = [];
    const tableScroll = new Map([...queue.querySelectorAll('.site-group')].map(group => {
      const table = group.querySelector('.table-wrap');
      return [group.dataset.siteName, [table.scrollLeft, table.scrollTop]];
    }));
    queue.querySelectorAll('.review-details pre').forEach(element => {
      scrollPositions.push([element, element.scrollLeft, element.scrollTop]);
    });
    rememberRows(incoming);

    for (const newSummary of [...incoming.querySelectorAll('.unit-summary-row')]) {
      const oldSummary = existing.get(newSummary.dataset.jobId);
      if (!oldSummary) continue;
      const oldDetail = document.getElementById(oldSummary.getAttribute('aria-controls'));
      const newDetail = incoming.querySelector(`#${newSummary.getAttribute('aria-controls')}`);
      const expanded = oldSummary.getAttribute('aria-expanded') === 'true';
      const reviews = new Map([...oldDetail.querySelectorAll('details')].map(item => [item.dataset.reviewKey, item.open]));
      const drafts = [...oldDetail.querySelectorAll('input:not([type="hidden"]), textarea, select')]
        .filter(input => input.value !== (input.form === submittedForm ? String(submittedBody?.get(input.name) ?? '') :
          (input instanceof HTMLSelectElement ? [...input.options].find(option => option.defaultSelected)?.value ?? input.options[0]?.value : input.defaultValue)))
        .map(input => ({ name: input.name, value: input.value }));

      if (markup.get(oldSummary) === markup.get(newSummary)) newSummary.replaceWith(oldSummary);
      if (markup.get(oldDetail) === markup.get(newDetail)) {
        newDetail.replaceWith(oldDetail);
      } else {
        newDetail.hidden = !expanded;
        newDetail.querySelectorAll('details').forEach(item => {
          if (reviews.has(item.dataset.reviewKey)) item.open = reviews.get(item.dataset.reviewKey);
        });
        for (const draft of drafts) {
          const input = [...newDetail.querySelectorAll('input, textarea, select')].find(item => item.name === draft.name);
          if (input) input.value = draft.value;
        }
        oldDetail.querySelectorAll('.review-details pre').forEach(element => {
          const key = element.closest('details').dataset.reviewKey;
          const replacement = [...newDetail.querySelectorAll('details')].find(item => item.dataset.reviewKey === key)?.querySelector('pre');
          if (replacement) scrollPositions.push([replacement, element.scrollLeft, element.scrollTop]);
        });
      }
      // setExpanded needs connected rows; apply it after installing the updated queue.
      newSummary.dataset.restoreExpanded = String(expanded);
      oldSummary.dataset.restoreExpanded = String(expanded);
    }

    // Reuse unchanged unit nodes, including their inputs and nested details, within the new grouping.
    queue.dataset.activeRuns = incoming.dataset.activeRuns || 'false';
    queue.replaceChildren(...incoming.childNodes);
    queue.querySelectorAll('.unit-summary-row').forEach(row => {
      setExpanded(row, row.dataset.restoreExpanded === 'true');
      delete row.dataset.restoreExpanded;
    });
    for (const [element, left, top] of scrollPositions) {
      if (element.isConnected) { element.scrollLeft = left; element.scrollTop = top; }
    }
    queue.querySelectorAll('.site-group').forEach(group => {
      const position = tableScroll.get(group.dataset.siteName);
      if (position) {
        const table = group.querySelector('.table-wrap');
        [table.scrollLeft, table.scrollTop] = position;
      }
    });
    if (focused.isConnected) {
      focused.focus({ preventScroll: true });
    } else {
      const replacement = focused.id && document.getElementById(focused.id);
      const fallback = focusedJob && queue.querySelector(`[aria-controls="${focusedJob}"] .details-toggle`);
      (replacement || fallback)?.focus({ preventScroll: true });
      if (replacement && selection) {
        replacement.setSelectionRange(...selection);
      }
    }
    restoreViewport(position);
    saveExpansion();
  }

  // Let the existing inline confirmation run first, and respect a cancelled confirmation.
  queue.addEventListener('submit', async event => {
    if (event.defaultPrevented || !window.fetch || !window.DOMParser) return;
    const form = event.target;
    if (!(form instanceof HTMLFormElement) || form.method.toLowerCase() !== 'post') return;
    event.preventDefault();
    if (pending) return;
    pending = true;
    revision++;
    const body = new FormData(form);
    if (event.submitter?.name) body.append(event.submitter.name, event.submitter.value);
    const buttons = [...queue.querySelectorAll('button[type="submit"]')].map(button => [button, button.disabled]);
    buttons.forEach(([button]) => { button.disabled = true; });
    const label = event.submitter?.textContent.trim() || 'Queue action';
    showFeedback(`${label} in progress…`);
    queue.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(form.action, { method: 'POST', body, credentials: 'same-origin' });
      if (!response.ok) throw new Error('Queue action failed');
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const incoming = page.getElementById('unit-queue');
      if (!incoming) throw new Error('Updated queue missing');
      refreshQueue(incoming, form, body);
      if (!document.getElementById('queue-feedback').textContent.trim()) showFeedback(`${label} finished. Updated results are shown in the queue.`);
    } catch (_) {
      // Never resend a POST automatically: a controller write may already have completed.
      showFeedback('Could not load the updated queue. The action may have completed. Reload and check its status before trying again.', true);
    } finally {
      buttons.forEach(([button, disabled]) => { button.disabled = disabled; });
      queue.removeAttribute('aria-busy');
      pending = false;
    }
  });

  function updateWorkerClocks() {
    queue.querySelectorAll('[data-worker-elapsed]').forEach(element => {
      const start = Date.parse(element.dataset.workerElapsed);
      if (!Number.isFinite(start)) return;
      const age = Math.max(0, Math.floor((Date.now() - start) / 1000));
      const hours = Math.floor(age / 3600), minutes = Math.floor((age % 3600) / 60), seconds = age % 60;
      element.textContent = hours ? `${hours}h ${minutes}m` : (minutes ? `${minutes}m ${seconds}s` : `${seconds}s`);
      if (element.dataset.progressAge) element.closest('.worker-update')?.classList.toggle('worker-quiet', age >= 120);
    });
  }
  updateWorkerClocks();
  setInterval(updateWorkerClocks, 1000);

  setInterval(async () => {
    if (queue.dataset.activeRuns !== 'true' || pending || polling || document.hidden) return;
    polling = true;
    const version = revision;
    try {
      const response = await fetch(window.location.pathname, { credentials: 'same-origin', cache: 'no-store' });
      if (!response.ok) return;
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const incoming = page.getElementById('unit-queue');
      if (!incoming || pending || revision !== version) return;
      const feedback = incoming.querySelector('#queue-feedback');
      if (feedback && !feedback.textContent.trim()) {
        const count = root => Number(root.querySelector('a[data-view="summary"] span')?.textContent || 0);
        const completed = count(incoming) - count(queue);
        feedback.textContent = completed > 0 ? `${completed} ${completed === 1 ? 'unit completed' : 'units completed'} and moved to Summary.` : document.getElementById('queue-feedback').textContent;
      }
      refreshQueue(incoming);
    } catch (_) { /* Keep the current view and try another read on the next interval. */ }
    finally { polling = false; }
  }, 2500);
})();
