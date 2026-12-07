/* The startup screen: dependencies and accounts, nothing else.
 *
 * It polls /api/bootstrap/checks, so an install that runs in the background or
 * a sign-in that finishes in its own window shows up here by itself. Leaving
 * the screen is a navigation of this same window (pywebview's boot_done, or
 * location.href in a plain browser) — the sign-in windows it opens are separate
 * top-level windows and stay open on their own.
 */
(() => {
  'use strict';

  const depsBox = document.getElementById('deps');
  const accountsBox = document.getElementById('accounts');
  const hintEl = document.getElementById('hint');
  const subEl = document.getElementById('sub');
  const fillEl = document.getElementById('fill');
  const continueBtn = document.getElementById('continue');
  const selftestBtn = document.getElementById('selftest');

  const POLL_MS = 1500;
  const AUTO_OPEN_MS = 2500;

  let state = { checks: [], all_ok: false, blocked: false, checking: true, selftest: false };
  let okSince = 0;
  let finished = false;
  let busy = false;

  const token = () => {
    const meta = document.querySelector('meta[name="api-token"]');
    return meta ? meta.getAttribute('content') || '' : '';
  };

  const api = async (path, body) => {
    const headers = { 'Content-Type': 'application/json' };
    if (token()) headers['X-Arena-Token'] = token();
    const res = await fetch(path, {
      method: body ? 'POST' : 'GET',
      headers,
      cache: 'no-store',
      body: body ? JSON.stringify(body) : undefined
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error((data && data.error) || `HTTP ${res.status}`);
    return data;
  };

  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };

  const DOT = { ok: '✓', missing: '!', warn: '?', error: '×', installing: '' };

  function rowFor(check) {
    const row = el('div', `row is-${check.state}`);
    row.dataset.rowId = check.id;
    row.appendChild(el('span', 'dot', DOT[check.state] || ''));

    const copy = el('div', 'copy');
    copy.appendChild(el('div', 'name', check.label || check.id));
    copy.appendChild(el('div', 'detail', check.detail || ''));
    row.appendChild(copy);

    const bar = el('span', 'bar');
    bar.hidden = check.state !== 'installing';
    const fill = el('i');
    fill.style.width = `${Math.max(3, Math.min(100, Number(check.progress) || 0))}%`;
    bar.appendChild(fill);
    row.appendChild(bar);

    if (check.install && check.state !== 'installing') {
      const btn = el('button', '', check.id === 'arena-selftest' ? 'Install (test)' : 'Install');
      if (check.install.source) btn.title = `From ${check.install.source}`;
      btn.addEventListener('click', () => install(check, btn));
      row.appendChild(btn);
    } else if (check.signin) {
      const label = check.id === 'google' ? 'Sign in to Google'
        : check.id === 'qwen' ? 'Sign in to Qwen' : 'Sign in to Arena';
      const btn = el('button', 'primary', label);
      btn.title = 'Opens its own window — your settings stay as they are';
      btn.addEventListener('click', () => signIn(check, btn));
      row.appendChild(btn);
    }
    return row;
  }

  function render() {
    const deps = (state.checks || []).filter((c) => c.kind === 'dependency');
    const accounts = (state.checks || []).filter((c) => c.kind === 'account');
    depsBox.textContent = '';
    accountsBox.textContent = '';
    deps.forEach((c) => depsBox.appendChild(rowFor(c)));
    accounts.forEach((c) => accountsBox.appendChild(rowFor(c)));
    if (!deps.length) depsBox.appendChild(el('div', 'detail', 'Nothing to check on this platform.'));

    const total = (state.checks || []).length;
    const done = (state.checks || []).filter((c) => c.state !== 'installing').length;
    fillEl.style.width = `${total ? Math.round((done / total) * 100) : 0}%`;

    selftestBtn.hidden = Boolean(state.selftest);

    if (state.all_ok) {
      if (!okSince) okSince = Date.now();
      const left = Math.max(0, Math.ceil((AUTO_OPEN_MS - (Date.now() - okSince)) / 1000));
      hintEl.textContent = left > 0
        ? `Everything the app needs is in place — opening in ${left}s…`
        : 'Opening Arena Desktop…';
      subEl.textContent = 'Everything the app needs is in place.';
      continueBtn.disabled = false;
      continueBtn.textContent = 'Open Arena Desktop';
      if (left <= 0) finish();
      return;
    }
    okSince = 0;

    const gaps = [];
    if ((state.attention || []).length) gaps.push(`${state.attention.length} component(s) need attention`);
    if (state.blocked) gaps.push('no working account');
    if (state.checking) {
      subEl.textContent = 'Checking the components this app runs on, and whether an account works.';
      hintEl.textContent = gaps.length ? `So far: ${gaps.join(', ')}.` : 'Checking…';
    } else {
      subEl.textContent = 'Almost there — the items marked below still need attention.';
      hintEl.textContent = gaps.length
        ? `${gaps.join(', ')}.`
        : 'Nothing is missing.';
    }
    // No working account is the one thing this screen will not wave through:
    // the app cannot do anything without a session.
    continueBtn.disabled = Boolean(state.blocked);
    continueBtn.textContent = state.blocked ? 'Sign in to continue' : 'Continue anyway';
  }

  async function refresh() {
    try {
      const data = await api('/api/bootstrap/checks');
      if (data && Array.isArray(data.checks)) {
        state = data;
        render();
      }
    } catch (error) {
      hintEl.textContent = `The local server did not answer yet (${error.message || error}) — retrying…`;
    }
    if (!finished && !busy) window.setTimeout(refresh, POLL_MS);
  }

  function openExternal(url) {
    // The desktop window can't route window.open to the system browser; the
    // pywebview bridge does. Fall back to a plain tab for browser builds.
    const bridge = window.pywebview && window.pywebview.api && window.pywebview.api.open_url;
    if (typeof bridge === 'function') {
      try { if (bridge(url)) return true; } catch (e) { /* fall through */ }
    }
    try { window.open(url, '_blank', 'noopener'); return true; } catch (e) { return false; }
  }

  async function install(check, btn) {
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Starting…';
    busy = true;
    try {
      const result = await api('/api/bootstrap/install', { id: check.install.id });
      const job = (result && result.job) || {};
      if (job.open_url) {
        // node/Python with no winget: the app hands back a download page.
        // Without opening it the button looked dead — that was the bug.
        const opened = openExternal(job.open_url);
        hintEl.textContent = opened
          ? `Opened the ${check.label || check.id} download page in your browser. Install it, then this screen detects it.`
          : `Could not open the download page automatically: ${job.open_url}`;
      } else if (job.hint) {
        hintEl.textContent = job.hint;
      } else {
        hintEl.textContent = `Installing ${check.label || check.id}. This screen updates by itself.`;
      }
    } catch (error) {
      hintEl.textContent = `The install could not be started: ${error.message || error}`;
      btn.disabled = false;
      btn.textContent = label;
    }
    busy = false;
    refresh();
  }

  async function signIn(check, btn) {
    btn.disabled = true;
    busy = true;
    hintEl.textContent = check.id === 'google'
      ? 'Opening the Google window — sign in there; this screen notices by itself.'
      : check.id === 'qwen'
        ? 'Opening the Qwen window — sign in there; the session is lifted automatically, nothing to paste.'
        : 'Opening the arena.ai window — sign in there; this screen notices by itself.';
    try {
      await api('/api/bootstrap/signin', { which: check.signin });
    } catch (error) {
      hintEl.textContent = `The sign-in window could not be opened: ${error.message || error}`;
      btn.disabled = false;
    }
    busy = false;
    refresh();
  }

  function finish() {
    if (finished) return;
    finished = true;
    hintEl.textContent = 'Opening Arena Desktop…';
    continueBtn.disabled = true;
    // pywebview injects its bridge after the page loads, so give it a moment
    // before falling back to a plain navigation (which is what a browser does).
    const started = Date.now();
    const tryBridge = () => {
      const bridge = window.pywebview && window.pywebview.api && window.pywebview.api.boot_done;
      if (typeof bridge === 'function') {
        try {
          bridge();
          return;
        } catch (error) { /* fall through to the navigation */ }
      }
      if (Date.now() - started < 4000) {
        window.setTimeout(tryBridge, 150);
        return;
      }
      window.location.href = '/';
    };
    tryBridge();
  }

  continueBtn.addEventListener('click', finish);
  selftestBtn.addEventListener('click', async () => {
    selftestBtn.disabled = true;
    busy = true;
    try {
      await api('/api/bootstrap/selftest', { on: true });
      hintEl.textContent = 'Test dependency added — install it to check this screen end to end.';
    } catch (error) {
      hintEl.textContent = `Could not add the test dependency: ${error.message || error}`;
      selftestBtn.disabled = false;
    }
    busy = false;
    refresh();
  });

  render();
  refresh();
  // The screen must not sit on a stale picture while an install runs.
  window.setInterval(() => { if (!finished && !busy) refresh(); }, 4000);
})();
