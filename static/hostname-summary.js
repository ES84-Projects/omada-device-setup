(() => {
  const summary = document.getElementById('completed-summary');
  if (!summary) return;
  let pending = false;
  summary.addEventListener('submit', async event => {
    const form = event.target;
    if (!/\/(sync|check)-hostname$/.test(new URL(form.action).pathname)) return;
    event.preventDefault();
    if (pending) return;
    pending = true;
    const feedback = summary.querySelector('#hostname-feedback');
    feedback.textContent = 'Reading the switch’s DHCP hostname settings…';
    const position = { x: window.scrollX, y: window.scrollY };
    const scrolls = [...summary.querySelectorAll('.table-wrap')].map(el => el.scrollLeft);
    // Capture CSRF/form data before disabling controls.
    const data = new FormData(form);
    summary.querySelectorAll('button').forEach(button => { button.disabled = true; });
    try {
      const response = await fetch(form.action, { method: 'POST', body: data, credentials: 'same-origin' });
      if (!response.ok) throw new Error('Unexpected server response');
      const page = new DOMParser().parseFromString(await response.text(), 'text/html');
      const incoming = page.getElementById('completed-summary');
      if (!incoming) throw new Error('Unexpected page');
      summary.innerHTML = incoming.innerHTML;
      summary.querySelectorAll('.table-wrap').forEach((el, i) => { el.scrollLeft = scrolls[i] || 0; });
      window.scrollTo(position.x, position.y);
    } catch (_) {
      feedback.textContent = 'The hostname check result could not be loaded. No switch configuration was submitted. Reload and check again.';
    } finally {
      pending = false;
      summary.querySelectorAll('button').forEach(button => { button.disabled = false; });
    }
  });
})();
