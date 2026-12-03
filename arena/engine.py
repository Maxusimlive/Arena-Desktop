"""
Embedded arena.ai engine.

A hidden WebView2 window stays on https://arena.ai. Chats are sent from that
page, so arena's own reCAPTCHA and Cloudflare checks run in a real browser with
the user's real session. When arena asks for a visible check (reCAPTCHA
checkbox, Cloudflare "Just a moment..."), the window is shown to the human.
Nothing here solves, mints or fakes a challenge.

Rotation resilience: only endpoint paths from arena.contracts are used, and the
reCAPTCHA key is read from the live page's <script src="...render=KEY"> tag.
"""

import base64
import json
import logging
import queue
import re
import threading
import time
import uuid
from typing import Dict, Optional, Tuple

from arena import contracts

LOG = logging.getLogger("arena.desktop")

# Runs inside arena.ai. Each push carries a sequence number because pywebview
# dispatches every js_api call on its own thread, so arrival order is not guaranteed.
_FETCH_JS = r"""
(function (rid, path, method, body, v3key, action, extraHeaders, wantCx, cxModuleId) {
  var seq = 0;
  function push(kind, data) { window.pywebview.api.push(rid, seq++, kind, data); }
  function wait(ms) { return new Promise(function (ok) { setTimeout(ok, ms); }); }
  function cxIdFromChunk(text) {
    if (!text || text.indexOf('"programmatic"') === -1 || text.indexOf('"enter"') === -1) return null;
    var re = /(?:^|[,\[])\s*(\d{2,9})\s*,\s*(?:function|\([^)]*\)\s*=>)/g, hit;
    var best = null, idx = text.indexOf('"programmatic"');
    while ((hit = re.exec(text))) {
      if (hit.index < idx && idx - hit.index < 12000) best = parseInt(hit[1], 10);
      if (hit.index > idx) break;
    }
    return best;
  }
  async function discoverCxModuleId() {
    if (window.__arenaCxModId) return window.__arenaCxModId;
    var seen = {}, urls = [];
    function add(u) {
      if (u && u.indexOf('/chunks/') !== -1 && u.slice(-3) === '.js' && !seen[u]) { seen[u] = 1; urls.push(u); }
    }
    try { performance.getEntriesByType('resource').forEach(function (e) { add(e.name); }); } catch (e) {}
    try { Array.prototype.forEach.call(document.scripts, function (s) { add(s.src); }); } catch (e) {}
    for (var i = 0; i < urls.length; i++) {
      try {
        var txt = await (await fetch(urls[i])).text();
        var id = cxIdFromChunk(txt);
        if (id) { window.__arenaCxModId = id; return id; }
      } catch (e) {}
    }
    return null;
  }
  function installCx(modId) {
    var T = globalThis.TURBOPACK;
    if (!T || Array.isArray(T) || typeof T.push !== 'function') return;
    var PID = 987654321;
    var targetId = modId || window.__arenaCxModId || cxModuleId;
    try {
      T.push(['arena-personal-probe', PID, function (ctx) {
        try {
          window.__arenaCxCtx = ctx;
          var imp = typeof ctx.i === 'function' ? ctx.i : ctx.r;
          var m = imp.call(ctx, targetId);
          if (m && typeof m.a === 'function' && typeof m.k === 'function') {
            window.__arenaCx = function () { return m.a(m.k()); };
          } else {
            window.__arenaCxErr = 'invalid_cx_mod:' + targetId;
          }
        } catch (e) { window.__arenaCxErr = String(e); }
      }]);
      T.push(['arena-personal-probe', {otherChunks: [], runtimeModuleIds: [PID]}]);
    } catch (e) {}
  }
  async function acquireCx() {
    if (typeof window.__arenaCx !== 'function') {
      installCx(cxModuleId);
      for (var i = 0; i < 15 && typeof window.__arenaCx !== 'function'; i++) await wait(150);
    }
    if (typeof window.__arenaCx !== 'function') {
      var dynId = await discoverCxModuleId();
      if (dynId && dynId !== cxModuleId) {
        installCx(dynId);
        for (var j = 0; j < 15 && typeof window.__arenaCx !== 'function'; j++) await wait(150);
      }
    }
    if (typeof window.__arenaCx !== 'function') return null;
    try {
      var v = window.__arenaCx();
      return typeof v === 'string' && v.length > 0 ? v : null;
    } catch (e) { return null; }
  }
  (async function () {
    for (var i = 0; i < 50 && !(window.pywebview && window.pywebview.api && window.pywebview.api.push); i++) await wait(100);
    try {
      if (body && wantCx) {
        try {
          var cxv = await Promise.race([acquireCx(), wait(6000).then(function () { return null; })]);
          if (cxv) body.cx = cxv;
        } catch (e) {}
      }
      if (body && 'recaptchaV3Token' in body && !body.recaptchaV2Token) {
        var tag = document.querySelector('script[src*="recaptcha"][src*="render="]');
        var key = (tag && new URL(tag.src).searchParams.get('render')) || v3key;
        if (!window.grecaptcha && key) {
          await Promise.race([wait(8000), new Promise(function (ok) {
            var s = document.createElement('script');
            s.src = 'https://www.google.com/recaptcha/enterprise.js?render=' + key;
            s.onload = ok; s.onerror = ok; document.head.appendChild(s);
          })]);
        }
        var g = window.grecaptcha && (window.grecaptcha.enterprise || window.grecaptcha);
        if (g && g.execute) {
          await Promise.race([wait(8000), new Promise(function (ok) { g.ready ? g.ready(ok) : ok(); })]);
          try { body.recaptchaV3Token = await Promise.race([g.execute(key, {action: action}), wait(15000).then(function () { return null; })]); } catch (e) {}
        }
      }
      var res = await fetch(path, {method: method, credentials: 'include',
        headers: Object.assign({}, body ? {'Content-Type': 'application/json'} : {}, extraHeaders || {}),
        body: body ? JSON.stringify(body) : undefined});
      var hdrs = {};
      try {
        ['ratelimit-modality', 'ratelimit-reset', 'retry-after', 'ratelimit-remaining'].forEach(function (k) {
          var v = res.headers.get(k);
          if (v != null) hdrs[k] = v;
        });
      } catch (e) {}
      push('status', res.status + '|' + JSON.stringify(hdrs));
      if (res.body) {
        var rd = res.body.getReader(), dec = new TextDecoder();
        for (;;) {
          var r = await rd.read();
          if (r.done) break;
          push('chunk', dec.decode(r.value, {stream: true}));
        }
      }
      push('end', null);
    } catch (e) { push('error', String(e)); }
  })();
  return 1;
})(%s);
"""

# Shows arena's own reCAPTCHA v2 checkbox over the arena.ai page for the human to tick.
# The panel stays below Google's picture popup (z-index 2000000000) and is never removed while a check
# runs: removing the checkbox orphans the popup, and Verify then does nothing.
_CHECK_JS = r"""
(function (v2key, action) {
  if (document.getElementById('arena-desktop-check')) return 1;
  var box = document.createElement('div');
  box.id = 'arena-desktop-check';
  box.style.cssText = 'position:fixed;inset:0;z-index:1999999999;background:rgba(20,20,19,.88);' +
    'display:flex;align-items:center;justify-content:center;font:14px system-ui,sans-serif;color:#F4F0EB';
  box.innerHTML = '<div style="background:#2C2B28;padding:24px 28px;border-radius:12px;max-width:440px;text-align:center">' +
    '<h3 style="margin:0 0 8px;font-size:18px">Quick human check</h3>' +
    '<p style="margin:0 0 16px;opacity:.8">arena.ai asked for verification before sending your message. ' +
    'Tick the box. Arena Desktop resends your message when you are done.</p>' +
    '<div id="arena-desktop-v2" style="display:inline-block;min-height:78px"></div>' +
    '<p style="margin:14px 0 0;opacity:.6;font-size:12px">If pictures appear, pick them and press Verify. ' +
    'This pane closes by itself once arena.ai accepts the check.</p></div>';
  document.body.appendChild(box);
  if (!window.grecaptcha) {
    var s = document.createElement('script');
    s.src = 'https://www.google.com/recaptcha/enterprise.js?render=explicit';
    document.head.appendChild(s);
  }
  var tries = 0;
  (function render() {
    var g = window.grecaptcha && (window.grecaptcha.enterprise || window.grecaptcha);
    if (!g || !g.render) { if (++tries < 60) setTimeout(render, 250); return; }
    g.ready(function () {
      try {
        g.render('arena-desktop-v2', {sitekey: v2key, action: action, theme: 'dark',
          callback: function (t) { window.pywebview.api.challenge_solved(t); box.remove(); }});
      } catch (e) { document.getElementById('arena-desktop-v2').textContent = 'Checkbox unavailable: ' + e; }
    });
  })();
  return 1;
})(%s);
"""

_KEY_JS = ("(function(){var t=document.querySelector('script[src*=\"recaptcha\"][src*=\"render=\"]');"
           "return t?new URL(t.src).searchParams.get('render'):null})()")

# --- native Agent preflight ---------------------------------------------------
# Arena validates agent session creation with an encoded client-interaction
# blob (Field "cx": versioned bit-packed behavioral telemetry with integrity
# bits) that only the website's own client code can honestly produce.  The
# preflight probe asks the page's own client-interaction module (imported
# through the page's Turbopack chunk runtime, the same loader the site's
# chunks use) to compute a genuine blob for this submission — the exact
# `a(k())` pair the site's evaluation submit runs, which truthfully labels
# the submit kind "programmatic".  We never synthesize, patch or replay the
# blob; the page computes it from its own current state.
_CX_MODULE_ID = 385144  # client-interaction module in arena.ai's bundle

# Battle pairwise voting on arena.ai is a React Server Action
# (createPairwiseFeedback) guarded by a reCAPTCHA v3 token for the
# "pairwise_feedback" action.  The vote probe below recreates the site's
# own server reference through the page's React flight module and calls
# it with the vote arguments — the exact call the website's vote bar
# makes, token minted in-page — and reports the decoded result
# ({success, data:{modelAId, modelBId, revealedModels}}).
_VOTE_MODULE_ID = 29948  # React flight client module (createServerReference)
_VOTE_ACTION_ID = "40410101b9fb1de8f7427f592c96885daf01b02445"  # fallback; probe rediscovers it
_VOTE_RECAPTCHA_ACTION = "pairwise_feedback"
# The vote is a Server Action on the chat route: the website POSTs to
# /c/<evaluationSessionId> with its router state tree attached. Dispatching it
# against whatever page the hidden window sits on answers "{}" (field log of
# 2026-11-30) and the page's own callServer then raises "An unexpected response
# was received from the server". Tree captured from a real accepted vote.
_VOTE_PATH = "/c/{session_id}"
_VOTE_ROUTER_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%5B%22locale%22%2C%22en%22%2C%22d%22%2Cnull%5D%2C%7B"
    "%22children%22%3A%5B%22(app)%22%2C%7B%22children%22%3A%5B%22(chat-shell)%22%2C%7B%22"
    "children%22%3A%5B%22(with-sidebar)%22%2C%7B%22children%22%3A%5B%22(fade)%22%2C%7B%22"
    "children%22%3A%5B%22(evaluation)%22%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D"
    "%2Cnull%2Cnull%2C49312%5D%7D%2Cnull%2Cnull%2C49248%5D%7D%2Cnull%2Cnull%2C49248%5D%7D"
    "%2Cnull%2Cnull%2C49248%5D%7D%2Cnull%2Cnull%2C49216%5D%7D%2Cnull%2Cnull%2C49200%5D%7D"
    "%2Cnull%2Cnull%2C49264%5D%7D%2Cnull%2Cnull%2C49232%5D"
)
# Archiving a chat in Arena's own sidebar calls the archiveEvaluationSession
# Server Action with the session id (no reCAPTCHA); agentic sessions use
# POST /api/chat/{id}/archive instead (see contracts.PATHS["chat_archive"]).
_ARCHIVE_ACTION_ID = "60c49d7488128c7ec8bcbf1d90f8c7d124cfb82e91"  # fallback; probe rediscovers it
_ARCHIVE_ACTION_NAME = "archiveEvaluationSession"

_PREFLIGHT_JS = r"""
(function (opts) {
  var trace = [];
  function push(obj) {
    try { window.pywebview.api.drive_event('preflight', JSON.stringify(obj)); } catch (e) {}
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function describeCtx(ctx) {
    try {
      var names = [];
      for (var k in ctx) names.push(k);
      return names.slice(0, 12).join(',');
    } catch (e) { return '?'; }
  }
  async function tokenProbe() {
    try {
      var tag = document.querySelector('script[src*="recaptcha"][src*="render="]');
      var key = (tag && new URL(tag.src).searchParams.get('render')) || opts.v3key;
      trace.push('v3key=' + (key ? 'page' : 'none'));
      if (!window.grecaptcha && key) {
        await Promise.race([sleep(8000), new Promise(function (ok) {
          var s = document.createElement('script');
          s.src = 'https://www.google.com/recaptcha/enterprise.js?render=' + key;
          s.onload = ok; s.onerror = ok; document.head.appendChild(s);
        })]);
      }
      var g = window.grecaptcha && (window.grecaptcha.enterprise || window.grecaptcha);
      trace.push('grecaptcha=' + (!!g));
      if (g && g.execute && key) {
        await Promise.race([sleep(8000), new Promise(function (ok) { g.ready ? g.ready(ok) : ok(); })]);
        var t = await Promise.race([g.execute(key, {action: opts.action}),
                                     sleep(15000).then(function () { return null; })]);
        return t ? t.length : 0;
      }
    } catch (e) { trace.push('token_err=' + String(e).slice(0, 80)); }
    return 0;
  }
  function cxIdFromChunk(text) {
    if (!text || text.indexOf('"programmatic"') === -1 || text.indexOf('"enter"') === -1) return null;
    var re = /(?:^|[,\[])\s*(\d{2,9})\s*,\s*(?:function|\([^)]*\)\s*=>)/g, hit;
    var best = null, idx = text.indexOf('"programmatic"');
    while ((hit = re.exec(text))) {
      if (hit.index < idx && idx - hit.index < 12000) best = parseInt(hit[1], 10);
      if (hit.index > idx) break;
    }
    return best;
  }
  async function discoverCxModuleId() {
    if (window.__arenaCxModId) return window.__arenaCxModId;
    var seen = {}, urls = [];
    function add(u) {
      if (u && u.indexOf('/chunks/') !== -1 && u.slice(-3) === '.js' && !seen[u]) { seen[u] = 1; urls.push(u); }
    }
    try { performance.getEntriesByType('resource').forEach(function (e) { add(e.name); }); } catch (e) {}
    try { Array.prototype.forEach.call(document.scripts, function (s) { add(s.src); }); } catch (e) {}
    for (var i = 0; i < urls.length; i++) {
      try {
        var txt = await (await fetch(urls[i])).text();
        var id = cxIdFromChunk(txt);
        if (id) { window.__arenaCxModId = id; trace.push('cx_mod=discovered:' + id); return id; }
      } catch (e) {}
    }
    return null;
  }
  function installCx(modId) {
    var T = globalThis.TURBOPACK;
    if (!T) { trace.push('turbopack=absent'); return; }
    if (Array.isArray(T)) { trace.push('turbopack=array_pending'); return; }
    if (typeof T.push !== 'function') { trace.push('turbopack=no_push'); return; }
    var PID = 987654321;
    var targetId = modId || window.__arenaCxModId || opts.moduleId;
    try {
      T.push(['arena-personal-probe', PID, function (ctx) {
        try {
          window.__arenaCxCtx = ctx;
          var imp = typeof ctx.i === 'function' ? ctx.i : ctx.r;
          var m = imp.call(ctx, targetId);
          if (m && typeof m.a === 'function' && typeof m.k === 'function') {
            window.__arenaCx = function () { return m.a(m.k()); };
          } else {
            window.__arenaCxErr = 'invalid_cx_mod:' + targetId;
          }
        } catch (e) { window.__arenaCxErr = String(e); }
      }]);
      trace.push('probe_registered');
    } catch (e) { trace.push('reg_err=' + String(e).slice(0, 80)); return; }
    try {
      T.push(['arena-personal-probe', {otherChunks: [], runtimeModuleIds: [PID]}]);
      trace.push('probe_exec_pushed');
    } catch (e) { trace.push('exec_err=' + String(e).slice(0, 80)); }
  }
  async function acquireCx() {
    if (typeof window.__arenaCx !== 'function') {
      installCx(opts.moduleId);
      for (var i = 0; i < 15 && typeof window.__arenaCx !== 'function'; i++) await sleep(150);
    }
    if (typeof window.__arenaCx !== 'function') {
      var dynId = await discoverCxModuleId();
      if (dynId && dynId !== opts.moduleId) {
        installCx(dynId);
        for (var j = 0; j < 15 && typeof window.__arenaCx !== 'function'; j++) await sleep(150);
      }
    }
    if (typeof window.__arenaCx !== 'function') {
      trace.push('cx_fn=missing' + (window.__arenaCxErr ? ':' + String(window.__arenaCxErr).slice(0, 80) : ''));
      return null;
    }
    trace.push('ctx_keys=' + describeCtx(window.__arenaCxCtx || {}));
    try {
      var v = window.__arenaCx();
      trace.push('cx_type=' + typeof v);
      return typeof v === 'string' && v.length > 0 ? v : null;
    } catch (e) {
      trace.push('cx_call_err=' + String(e).slice(0, 120));
      return null;
    }
  }
  (async function () {
    var tokenLen = 0, cx = null;
    try { tokenLen = await tokenProbe(); } catch (e) { trace.push('token_outer=' + String(e).slice(0, 60)); }
    try { cx = await acquireCx(); } catch (e) { trace.push('cx_outer=' + String(e).slice(0, 60)); }
    push({cx: cx, cxLen: cx ? cx.length : 0, tokenLen: tokenLen, trace: trace});
  })();
  return 1;
})(__ARENA_OPTS__)
"""

_VOTE_JS = r"""
(function (opts) {
  var trace = [];
  function push(obj) {
    try { window.pywebview.api.drive_event('vote', JSON.stringify(obj)); } catch (e) {}
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  async function mintToken() {
    var tag = null;
    try { tag = document.querySelector('script[src*="recaptcha"][src*="render="]'); } catch (e) {}
    var key = (tag && new URL(tag.src).searchParams.get('render')) || opts.v3key;
    if (!key) { trace.push('v3key=none'); return null; }
    if (!window.grecaptcha) {
      await Promise.race([sleep(8000), new Promise(function (ok) {
        var s = document.createElement('script');
        s.src = 'https://www.google.com/recaptcha/enterprise.js?render=' + key;
        s.onload = ok; s.onerror = ok; document.head.appendChild(s);
      })]);
    }
    var g = window.grecaptcha && (window.grecaptcha.enterprise || window.grecaptcha);
    if (!g || !g.execute) { trace.push('grecaptcha=missing'); return null; }
    await Promise.race([sleep(8000), new Promise(function (ok) { g.ready ? g.ready(ok) : ok(); })]);
    try {
      var t = await Promise.race([g.execute(key, {action: opts.recaptchaAction}),
                                  sleep(15000).then(function () { return null; })]);
      trace.push('token=' + (t ? t.length : 0));
      return t || null;
    } catch (e) { trace.push('token_err=' + String(e).slice(0, 60)); return null; }
  }
  function actionInfoFromChunk(text) {
    // Turbopack wraps the binding: (0,s.createServerReference)("40ab…",
    // s.callServer,void 0,s.findSourceMapURL,"createPairwiseFeedback").
    // Older bundles called createServerReference("40ab…", …) directly.
    if (text.indexOf('createPairwiseFeedback') === -1) return null;
    var m = /createServerReference\)\("([0-9a-f]{32,64})"[^)]*?"createPairwiseFeedback"/.exec(text)
      || /createServerReference\("([0-9a-f]{32,64})"[^)]*?"createPairwiseFeedback"/.exec(text);
    if (!m) return null;
    var cands = [], seen = {};
    function pushId(n) { var v = parseInt(n, 10); if (v && !seen[v]) { seen[v] = 1; cands.push(v); } }
    var near = text.slice(Math.max(0, m.index - 1500), m.index + 300);
    var rm = /\.\s*[ir]\((\d+)\)/g, hit;
    while ((hit = rm.exec(near))) pushId(hit[1]);
    var rmAll = /\.\s*[ir]\((\d+)\)/g;
    while ((hit = rmAll.exec(text)) && cands.length < 30) pushId(hit[1]);
    return {id: m[1], modCands: cands};
  }
  async function chunkUrls() {
    var seen = {}, urls = [];
    function add(u) {
      if (u && u.indexOf('/chunks/') !== -1 && u.slice(-3) === '.js' && !seen[u]) { seen[u] = 1; urls.push(u); }
    }
    try {
      performance.getEntriesByType('resource').forEach(function (e) { add(e.name); });
    } catch (e) {}
    try {
      Array.prototype.forEach.call(document.scripts, function (s) { add(s.src); });
    } catch (e) {}
    // The vote chunk may not be loaded on the current page yet; the home
    // document lists every chunk the current deployment can serve.
    try {
      var html = await (await fetch('/', {credentials: 'include'})).text();
      var re = /\/_next\/static\/[A-Za-z0-9_./-]*?\.js/g, hit;
      while ((hit = re.exec(html))) add(location.origin + hit[0]);
    } catch (e) { trace.push('html_chunks_err=' + String(e).slice(0, 40)); }
    return urls;
  }
  async function ensureChunkScript(url) {
    if (!url || !document || typeof document.createElement !== 'function' || !document.head) return;
    try {
      var exists = Array.prototype.some.call(document.scripts || [], function (s) { return s && s.src === url; });
      if (exists) return;
      await Promise.race([sleep(4000), new Promise(function (ok) {
        var s = document.createElement('script');
        s.src = url;
        s.onload = ok; s.onerror = ok;
        document.head.appendChild(s);
      })]);
    } catch (e) {}
  }
  async function discoverActionId(force) {
    if (!force && window.__arenaVoteActionId) return window.__arenaVoteActionId;
    try {
      var urls = await chunkUrls();
      for (var i = 0; i < urls.length; i++) {
        try {
          var text = await (await fetch(urls[i])).text();
          var info = actionInfoFromChunk(text);
          if (info && info.id) {
            window.__arenaVoteActionId = info.id;
            window.__arenaVoteModCands = info.modCands || [];
            window.__arenaVoteChunkUrl = urls[i];
            trace.push('action=discovered');
            return info.id;
          }
        } catch (e) {}
      }
    } catch (e) { trace.push('discover_err=' + String(e).slice(0, 60)); }
    trace.push('action=fallback');
    return opts.actionId;
  }
  function resolveServerRefModule(ctx) {
    var imp = typeof ctx.i === 'function' ? ctx.i : ctx.r;
    var ids = [opts.moduleId];
    if (window.__arenaServerRefModId) ids.push(window.__arenaServerRefModId);
    var extra = window.__arenaVoteModCands || [];
    for (var i = 0; i < extra.length; i++) ids.push(extra[i]);
    var lastErr = null;
    for (var j = 0; j < ids.length; j++) {
      try {
        var m = imp.call(ctx, ids[j]);
        if (m && typeof m.createServerReference === 'function') {
          window.__arenaServerRefModId = ids[j];
          return m;
        }
      } catch (e) { lastErr = e; }
    }
    if (lastErr) throw lastErr;
    throw new Error('createServerReference module not found');
  }
  function installVote(actionId) {
    var T = globalThis.TURBOPACK;
    if (!T || Array.isArray(T) || typeof T.push !== 'function') { trace.push('turbopack=missing'); return; }
    var PID = 987654322;
    try {
      T.push(['arena-personal-vote-probe', PID, function (ctx) {
        try {
          var m = resolveServerRefModule(ctx);
          var ref = m.createServerReference(actionId, m.callServer, undefined,
                                            m.findSourceMapURL, 'createPairwiseFeedback');
          window.__arenaVote = function (args) { return ref(args); };
        } catch (e) { window.__arenaVoteErr = String(e); }
      }]);
      T.push(['arena-personal-vote-probe', {otherChunks: [], runtimeModuleIds: [PID]}]);
      trace.push('vote_probe_pushed');
    } catch (e) { trace.push('install_err=' + String(e).slice(0, 80)); }
  }
  function routerStateTree() {
    // The website sends its own router state tree with every Server Action.
    // Read the live one when this page really is the chat route; otherwise use
    // the captured tree for /c/<id>, which is identical for every session.
    try {
      var tree = window.next && window.next.router && window.next.router.state && window.next.router.state.tree;
      if (tree) {
        var encoded = encodeURIComponent(JSON.stringify(tree));
        if (encoded.indexOf('(evaluation)') !== -1) return encoded;
      }
    } catch (e) { trace.push('tree_read_err=' + String(e).slice(0, 60)); }
    return opts.routerTree || '';
  }
  async function deploymentId() {
    // Every request the website makes carries the deployment it was served
    // from; a Server Action answered by another deployment is not recognised.
    // The id is not in the HTML, but any RSC prefetch answers with it.
    if (window.__arenaDeploymentId) return window.__arenaDeploymentId;
    try {
      var probe = await fetch((opts.votePath || '/') + '?_rsc=' +
                              Math.random().toString(36).slice(2, 14), {
        credentials: 'include', headers: {'RSC': '1', 'Next-Router-Prefetch': '1'}
      });
      var id = probe.headers.get('x-nextjs-deployment-id');
      if (id) { window.__arenaDeploymentId = id; return id; }
      trace.push('deployment=absent');
    } catch (e) { trace.push('deployment_err=' + String(e).slice(0, 60)); }
    return null;
  }
  async function callFlightAction(actionId, argList, withDeployment) {
    var target = opts.votePath || ((typeof location !== 'undefined' && location.pathname) ? location.pathname : '/');
    var headers = {
      'Accept': 'text/x-component',
      'Next-Action': actionId,
      'Content-Type': 'text/plain;charset=UTF-8'
    };
    var tree = routerStateTree();
    if (tree) headers['Next-Router-State-Tree'] = tree;
    if (withDeployment) {
      var dep = await deploymentId();
      if (dep) { headers['x-arena-web-deployment'] = dep; headers['x-deployment-id'] = dep; }
      trace.push('flight_deployment=' + (dep || 'none'));
    }
    trace.push('flight_target=' + target + '; tree_len=' + (tree ? tree.length : 0) +
               '; page=' + (typeof location !== 'undefined' ? location.pathname : '?'));
    var res = await fetch(target, {
      method: 'POST',
      credentials: 'include',
      headers: headers,
      body: JSON.stringify(argList)
    });
    var raw = await res.text();
    // Diagnostics first: the raw reply is the only evidence of why Arena
    // rejects a vote, and it exists for a few milliseconds. Keep the
    // status, the content type and the head of the body in the trace.
    var ctype = 'none';
    try { ctype = String(res.headers.get('content-type') || 'none').slice(0, 60); } catch (e) {}
    trace.push('flight_status=' + res.status + '; flight_ctype=' + ctype +
               '; flight_len=' + String(raw || '').length +
               '; flight_head=' + String(raw || '').replace(/\s+/g, ' ').slice(0, 220));
    if (res.status >= 400) {
      throw new Error('HTTP ' + res.status + ': ' + String(raw || '').slice(0, 200));
    }
    var lines = String(raw || '').split(/\r?\n/);
    for (var i = 0; i < lines.length; i++) {
      var line = lines[i];
      var colon = line.indexOf(':');
      if (colon <= 0) continue;
      var tag = line.slice(0, colon);
      var payload = line.slice(colon + 1);
      if (tag === '1' || tag === '0') {
        try {
          var parsed = JSON.parse(payload);
          if (parsed && typeof parsed === 'object' && ('success' in parsed || 'data' in parsed || 'error' in parsed)) {
            return parsed;
          }
        } catch (e) {}
      }
      if (payload.indexOf('UnrecognizedAction') !== -1 || payload.indexOf('was not found on the server') !== -1) {
        throw new Error('UnrecognizedActionError: ' + payload.slice(0, 160));
      }
    }
    if (String(raw || '').trim() === '{}') {
      var err = new Error('Route answered {} instead of a flight stream: the action did not run on ' + target);
      err.emptyReply = true;
      throw err;
    }
    throw new Error('Unparsed flight reply: ' + String(raw || '').slice(0, 180));
  }
  function isStaleAction(text) {
    return /UnrecognizedAction|was not found on the server|failed-to-find-server-action/.test(String(text || ''));
  }
  async function attempt(forceRediscover) {
    var actionId = await discoverActionId(forceRediscover);
    if (typeof window.__arenaVote !== 'function' || window.__arenaVoteIdFor !== actionId) {
      installVote(actionId);
      window.__arenaVoteIdFor = actionId;
      for (var i = 0; i < 15 && typeof window.__arenaVote !== 'function'; i++) await sleep(150);
      if (typeof window.__arenaVote !== 'function' && window.__arenaVoteChunkUrl) {
        await ensureChunkScript(window.__arenaVoteChunkUrl);
        installVote(actionId);
        for (var j = 0; j < 12 && typeof window.__arenaVote !== 'function'; j++) await sleep(150);
      }
    }
    var token = null;
    try { token = await mintToken(); } catch (e) { trace.push('mint_outer=' + String(e).slice(0, 60)); }
    var args = {};
    for (var k in opts.args) args[k] = opts.args[k];
    if (args.didInspectBothMobileHorizontalResponses === undefined) {
      args.didInspectBothMobileHorizontalResponses = false;
    }
    args.recaptchaV3Token = token || null;
    // What exactly is being submitted: ids, value and token length. Never
    // the token itself.
    trace.push('args=' + JSON.stringify({
      evaluationSessionId: args.evaluationSessionId || null,
      messageAId: args.messageAId || null, messageBId: args.messageBId || null,
      modelAId: args.modelAId || null, modelBId: args.modelBId || null,
      value: args.value || null,
      didInspectBothMobileHorizontalResponses:
        args.didInspectBothMobileHorizontalResponses === undefined ? null : !!args.didInspectBothMobileHorizontalResponses,
      tokenLen: token ? String(token).length : 0, argKeys: Object.keys(args).length
    }));
    trace.push('ref_module=' + (window.__arenaServerRefModId || 'none') +
               '; mod_cands=' + ((window.__arenaVoteModCands || []).slice(0, 12).join(',') || 'none') +
               '; chunk=' + String(window.__arenaVoteChunkUrl || 'none').slice(-60) +
               '; install_err=' + String(window.__arenaVoteErr || 'none').slice(0, 80));
    var here = (typeof location !== 'undefined' && location.pathname) || '/';
    var onVoteRoute = !opts.votePath || here === opts.votePath;
    // The website's own callServer posts to the page it runs on. Off the chat
    // route that always answers "{}", so there is nothing to gain by trying it
    // first: post straight to /c/<session> instead (and say why in the trace).
    if (typeof window.__arenaVote === 'function' && onVoteRoute) {
      try {
        var res = await window.__arenaVote(args);
        trace.push('vote_via=page_ref');
        return {res: res};
      } catch (e) {
        // React's flight client raises this when the POST does not come back
        // as a flight stream (wrong page, redirect, HTML error, stale action).
        // Replay the very same submission by hand and keep the raw reply:
        // that both gives the vote a second chance and names the real cause.
        var msg = String((e && e.message) || e);
        trace.push('page_ref_err=' + ((e && e.name) || 'Error') + ':' + msg.slice(0, 140));
        trace.push('vote_via=flight_fetch_after_page_ref_err');
        return flightAttempts(actionId, args, 'page_ref:' + msg.slice(0, 140));
      }
    }
    if (!onVoteRoute) trace.push('vote_via=flight_fetch (page is ' + here + ', not ' + opts.votePath + ')');
    else trace.push('vote_via=flight_fetch' + (typeof window.__arenaVote === 'function' ? '' :
                    ' (vote_fn_missing' + (window.__arenaVoteErr ? ':' + String(window.__arenaVoteErr).slice(0, 80) : '') + ')'));
    return flightAttempts(actionId, args, null);
  }
  async function flightAttempts(actionId, args, prefix) {
    // 1) the chat route with the router state tree, exactly like the website;
    // 2) the same post with the deployment headers, in case another
    //    deployment served this window and does not know the action id.
    var last = null;
    for (var pass = 0; pass < 2; pass++) {
      try {
        var parsed = await callFlightAction(actionId, [args], pass === 1);
        return {res: parsed};
      } catch (fe) {
        last = fe;
        trace.push('flight_pass' + (pass + 1) + '_err=' + String((fe && fe.message) || fe).slice(0, 160));
        if (!fe || !fe.emptyReply) break;  // a real answer or a hard error: stop
      }
    }
    var text = String((last && last.message) || last || 'flight failed').slice(0, 200);
    return {error: (prefix ? prefix + '|' : '') + (prefix === null && typeof window.__arenaVote !== 'function'
                    ? 'vote_fn_missing:' : '') + text};
  }
  var __arenaVoteSettled = false;
  setTimeout(function () {
    if (!__arenaVoteSettled) {
      __arenaVoteSettled = true;
      trace.push('vote_watchdog=timed_out');
      push({ok: false, error: 'vote_timeout', trace: trace});
    }
  }, (opts.timeoutMs || 40000));
  (async function () {
    try {
      var out = await attempt(false);
      if (isStaleAction(out.error) || (out.res && isStaleAction(out.res.error))) {
        // Arena redeployed and the action id rotated: drop every cached
        // reference, rediscover from the fresh deployment, retry once.
        trace.push('action=stale_retry');
        window.__arenaVoteActionId = null;
        window.__arenaVote = undefined;
        window.__arenaVoteIdFor = null;
        out = await attempt(true);
      }
      if (__arenaVoteSettled) return;
      __arenaVoteSettled = true;
      if (out.error) {
        push({ok: false, error: out.error, trace: trace});
        return;
      }
      var res = out.res;
      var slim = {success: false, error: null, modelAId: null, modelBId: null, arenaId: null, revealed: []};
      try {
        slim.success = !!(res && res.success);
        slim.error = res && res.error ? String(res.error).slice(0, 200) : null;
        if (res && res.data) {
          slim.modelAId = res.data.modelAId || res.data.model_a_id || null;
          slim.modelBId = res.data.modelBId || res.data.model_b_id || null;
          slim.arenaId = res.data.arenaId || res.data.arena_id || null;
          var revList = res.data.revealedModels || res.data.revealed_models || res.data.models;
          if (Array.isArray(revList)) {
            slim.revealed = revList.slice(0, 8).map(function (mm) {
              return {id: mm && (mm.id || mm.model_id || mm.modelId) || null,
                      name: mm && (mm.name || mm.publicName || mm.public_name
                                   || mm.displayName || mm.display_name
                                   || mm.model_name || mm.modelName) || null,
                      org: mm && (mm.organization || mm.org_display || mm.org || mm.provider) || null};
            });
          }
        }
      } catch (e) { slim.error = 'shape:' + String(e).slice(0, 100); }
      trace.push('success=' + slim.success);
      trace.push('reply_keys=' + (res && typeof res === 'object' ? Object.keys(res).slice(0, 12).join(',') : typeof res));
      push({ok: true, result: slim, trace: trace});
    } catch (e) {
      if (__arenaVoteSettled) return;
      __arenaVoteSettled = true;
      trace.push('outer_err=' + ((e && e.name) || 'Error'));
      push({ok: false, error: String((e && e.message) || e).slice(0, 200), trace: trace});
    }
  })();
  return 1;
})(__ARENA_OPTS__)
"""

_ARCHIVE_JS = r"""
(function (opts) {
  var trace = [];
  function push(obj) {
    try { window.pywebview.api.drive_event('archive', JSON.stringify(obj)); } catch (e) {}
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function actionInfoFromChunk(text) {
    if (text.indexOf(opts.actionName) === -1) return null;
    var m = new RegExp('createServerReference\\)\\("([0-9a-f]{32,64})"[^)]*?"' + opts.actionName + '"').exec(text)
      || new RegExp('createServerReference\\("([0-9a-f]{32,64})"[^)]*?"' + opts.actionName + '"').exec(text);
    if (!m) return null;
    var cands = [], seen = {};
    function pushId(n) { var v = parseInt(n, 10); if (v && !seen[v]) { seen[v] = 1; cands.push(v); } }
    var near = text.slice(Math.max(0, m.index - 1500), m.index + 300);
    var rm = /\.\s*[ir]\((\d+)\)/g, hit;
    while ((hit = rm.exec(near))) pushId(hit[1]);
    return {id: m[1], modCands: cands};
  }
  async function chunkUrls() {
    var seen = {}, urls = [];
    function add(u) {
      if (u && u.indexOf('/chunks/') !== -1 && u.slice(-3) === '.js' && !seen[u]) { seen[u] = 1; urls.push(u); }
    }
    try { performance.getEntriesByType('resource').forEach(function (e) { add(e.name); }); } catch (e) {}
    try { Array.prototype.forEach.call(document.scripts, function (s) { add(s.src); }); } catch (e) {}
    try {
      var html = await (await fetch('/', {credentials: 'include'})).text();
      var re = /\/_next\/static\/[A-Za-z0-9_./-]*?\.js/g, hit;
      while ((hit = re.exec(html))) add(location.origin + hit[0]);
    } catch (e) { trace.push('html_chunks_err=' + String(e).slice(0, 40)); }
    return urls;
  }
  async function discoverActionId(force) {
    var cacheKey = '__arenaAction_' + opts.actionName;
    if (!force && window[cacheKey]) return window[cacheKey];
    try {
      var urls = await chunkUrls();
      for (var i = 0; i < urls.length; i++) {
        try {
          var text = await (await fetch(urls[i])).text();
          var info = actionInfoFromChunk(text);
          if (info && info.id) {
            window[cacheKey] = info.id;
            window.__arenaArchiveModCands = info.modCands || [];
            trace.push('action=discovered');
            return info.id;
          }
        } catch (e) {}
      }
    } catch (e) { trace.push('discover_err=' + String(e).slice(0, 60)); }
    trace.push('action=fallback');
    return opts.actionId;
  }
  function resolveServerRefModule(ctx) {
    var imp = typeof ctx.i === 'function' ? ctx.i : ctx.r;
    var ids = [opts.moduleId];
    if (window.__arenaServerRefModId) ids.push(window.__arenaServerRefModId);
    var extra = window.__arenaArchiveModCands || [];
    for (var i = 0; i < extra.length; i++) ids.push(extra[i]);
    var lastErr = null;
    for (var j = 0; j < ids.length; j++) {
      try {
        var m = imp.call(ctx, ids[j]);
        if (m && typeof m.createServerReference === 'function') {
          window.__arenaServerRefModId = ids[j];
          return m;
        }
      } catch (e) { lastErr = e; }
    }
    if (lastErr) throw lastErr;
    throw new Error('createServerReference module not found');
  }
  function install(actionId) {
    var T = globalThis.TURBOPACK;
    if (!T || Array.isArray(T) || typeof T.push !== 'function') { trace.push('turbopack=missing'); return; }
    var PID = 987654323;
    try {
      T.push(['arena-personal-archive-probe', PID, function (ctx) {
        try {
          var m = resolveServerRefModule(ctx);
          var ref = m.createServerReference(actionId, m.callServer, undefined,
                                            m.findSourceMapURL, opts.actionName);
          window.__arenaArchive = function (sessionId) { return ref(sessionId); };
        } catch (e) { window.__arenaArchiveErr = String(e); }
      }]);
      T.push(['arena-personal-archive-probe', {otherChunks: [], runtimeModuleIds: [PID]}]);
      trace.push('archive_probe_pushed');
    } catch (e) { trace.push('install_err=' + String(e).slice(0, 80)); }
  }
  async function callFlightAction(actionId, argList) {
    var target = (typeof location !== 'undefined' && location.pathname) ? location.pathname : '/';
    var res = await fetch(target, {
      method: 'POST',
      credentials: 'include',
      headers: {
        'Accept': 'text/x-component',
        'Next-Action': actionId,
        'Content-Type': 'text/plain;charset=UTF-8'
      },
      body: JSON.stringify(argList)
    });
    var raw = await res.text();
    if (res.status >= 400) throw new Error('HTTP ' + res.status);
    if (raw.indexOf('UnrecognizedAction') !== -1 || raw.indexOf('was not found on the server') !== -1) {
      throw new Error('UnrecognizedActionError');
    }
    return {success: true};
  }
  function isStaleAction(text) {
    return /UnrecognizedAction|was not found on the server|failed-to-find-server-action/.test(String(text || ''));
  }
  async function attempt(forceRediscover) {
    var actionId = await discoverActionId(forceRediscover);
    if (typeof window.__arenaArchive !== 'function' || window.__arenaArchiveIdFor !== actionId) {
      install(actionId);
      window.__arenaArchiveIdFor = actionId;
      for (var i = 0; i < 15 && typeof window.__arenaArchive !== 'function'; i++) await sleep(150);
    }
    if (typeof window.__arenaArchive === 'function') {
      try { return {res: await window.__arenaArchive(opts.sessionId)}; }
      catch (e) { return {error: String(e).slice(0, 300)}; }
    }
    try { return {res: await callFlightAction(actionId, [opts.sessionId])}; }
    catch (fe) {
      return {error: 'archive_fn_missing' + (window.__arenaArchiveErr ? ':' + String(window.__arenaArchiveErr).slice(0, 80) : '') + '|' + String(fe).slice(0, 200)};
    }
  }
  (async function () {
    try {
      var out = await attempt(false);
      if (isStaleAction(out.error) || (out.res && isStaleAction(out.res.error))) {
        trace.push('action=stale_retry');
        window['__arenaAction_' + opts.actionName] = null;
        window.__arenaArchive = undefined;
        window.__arenaArchiveIdFor = null;
        out = await attempt(true);
      }
      if (out.error) { push({ok: false, error: out.error, trace: trace}); return; }
      var res = out.res || {};
      var success = res.success === undefined ? true : !!res.success;
      push({ok: success,
            error: success ? null : String(res.error || 'archive_refused').slice(0, 200),
            trace: trace});
    } catch (e) {
      push({ok: false, error: String(e).slice(0, 200), trace: trace});
    }
  })();
  return 1;
})(__ARENA_OPTS__)
"""

# --- native Agent "page drive" (kept, currently unused by the app) -----------
# Earlier approach: type into the page's own /agent composer and click its
# send button, observing the page's fetches.  The user asked for Direct-style
# API sends instead (v4.5), so this machinery stays only as tested plumbing:
# it synthesizes and modifies nothing in the page's requests.

# Observation-only fetch wrapper: reports create/append responses to Python.
_DRIVE_HOOK_JS = r"""
(function () {
  if (window.__arenaDriveHooked) return 1;
  window.__arenaDriveHooked = true;
  var origFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    return origFetch(input, init).then(function (res) {
      try {
        var url = '';
        if (typeof input === 'string') url = input;
        else if (input && input.url) url = input.url;
        var kind = null;
        if (url.indexOf('/nextjs-api/stream/create-chat') !== -1) kind = 'create';
        else if (url.indexOf('/api/coding-agent/sessions') !== -1) kind = 'create';
        else if (url.indexOf('/in/append') !== -1) kind = 'append';
        if (kind) {
          var status = res.status;
          res.clone().text().then(function (text) {
            try {
              window.pywebview.api.drive_event(kind, JSON.stringify({
                url: url.slice(0, 200), status: status,
                text: String(text || '').slice(0, 32768)
              }));
            } catch (e) {}
          }).catch(function () {});
        }
      } catch (e) {}
      return res;
    });
  };
  return 1;
})()
"""

# One JSON snapshot of everything the drive loop polls.
_DRIVE_STATE_JS = r"""
(function () {
  function vis(el) {
    var r = el.getBoundingClientRect();
    return r.width > 30 && r.height > 10;
  }
  var tas = Array.prototype.filter.call(document.querySelectorAll('textarea'), vis);
  var ces = Array.prototype.filter.call(document.querySelectorAll('[contenteditable="true"]'), vis);
  var comp = tas.length ? tas[tas.length - 1] : (ces.length ? ces[ces.length - 1] : null);
  var val = null;
  if (comp) val = (comp.value !== undefined ? comp.value : comp.textContent) || '';
  var v2 = false;
  var frames = document.querySelectorAll('iframe[src*="recaptcha"]');
  for (var i = 0; i < frames.length; i++) {
    var r = frames[i].getBoundingClientRect();
    if (r.width > 60 && r.height > 60) { v2 = true; break; }
  }
  return JSON.stringify({
    path: location.pathname, title: document.title,
    textareas: tas.length, editables: ces.length,
    hooked: !!window.__arenaDriveHooked,
    composerEmpty: val === null ? null : val.trim() === '',
    v2: v2
  });
})()
"""

# Types the message into the page composer and submits it the page's own way.
# Layered heuristics (textarea or contenteditable; execCommand typing with a
# native-setter fallback; send button with an Enter fallback) and a diagnostic
# report through the bridge either way.
_DRIVE_SEND_JS = r"""
(function (text) {
  function push(kind, obj) {
    try { window.pywebview.api.drive_event(kind, JSON.stringify(obj)); } catch (e) {}
  }
  function sleep(ms) { return new Promise(function (r) { setTimeout(r, ms); }); }
  function vis(el) {
    var r = el.getBoundingClientRect();
    return r.width > 30 && r.height > 10 && !el.disabled;
  }
  function findComposer() {
    var tas = Array.prototype.filter.call(document.querySelectorAll('textarea'), vis);
    if (tas.length) return tas[tas.length - 1];
    var ces = Array.prototype.filter.call(document.querySelectorAll('[contenteditable="true"]'), vis);
    return ces.length ? ces[ces.length - 1] : null;
  }
  function getVal(el) { return (el.value !== undefined ? el.value : el.textContent) || ''; }
  function head(s) { return s.slice(0, 24); }
  function setNative(el) {
    if (el.value !== undefined) {
      var proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      var setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
      setter.call(el, text);
      el.dispatchEvent(new Event('input', {bubbles: true}));
      el.dispatchEvent(new Event('change', {bubbles: true}));
    } else {
      el.focus();
      try {
        var sel = window.getSelection();
        sel.selectAllChildren(el);
        sel.collapseToEnd();
      } catch (e) {}
      el.textContent = text;
      el.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: text}));
    }
  }
  async function typeInto(el) {
    el.focus();
    el.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, cancelable: true}));
    el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
    el.dispatchEvent(new PointerEvent('pointerup', {bubbles: true, cancelable: true}));
    el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
    el.dispatchEvent(new MouseEvent('click', {bubbles: true, cancelable: true}));
    el.focus();
    await sleep(150);
    var i = 0;
    while (i < text.length && i < 1600) {
      var chunk = text.slice(i, i + 8);
      var ch = chunk.charAt(chunk.length - 1);
      el.dispatchEvent(new KeyboardEvent('keydown', {key: ch, bubbles: true, cancelable: true}));
      var inserted = false;
      try { inserted = document.execCommand('insertText', false, chunk); } catch (e) {}
      el.dispatchEvent(new KeyboardEvent('keyup', {key: ch, bubbles: true, cancelable: true}));
      if (!inserted) break;
      i += chunk.length;
      await sleep(12);
    }
    if (i < text.length || getVal(el).indexOf(head(text)) === -1) setNative(el);
    return getVal(el).indexOf(head(text)) !== -1;
  }
  function findSend(el) {
    var scopes = [];
    var form = el.closest ? el.closest('form') : null;
    if (form) scopes.push(form);
    var node = el;
    for (var i = 0; i < 7 && node; i++) { node = node.parentElement; if (node) scopes.push(node); }
    function label(b) {
      return ((b.getAttribute('aria-label') || '') + ' ' +
              (b.getAttribute('title') || '') + ' ' + (b.textContent || '')).toLowerCase();
    }
    function buttons(scope) {
      return Array.prototype.filter.call(scope.querySelectorAll('button'), vis);
    }
    // Pass 1: an explicitly labelled send button anywhere near the composer.
    for (var s = 0; s < scopes.length; s++) {
      var btns = buttons(scopes[s]);
      for (var j = 0; j < btns.length; j++) {
        var lb = label(btns[j]);
        if (lb.indexOf('send') !== -1) return btns[j];
      }
    }
    // Pass 2: a submit button inside the composer form.
    if (form) {
      var fbtns = buttons(form);
      for (var k = 0; k < fbtns.length; k++) if (fbtns[k].type === 'submit') return fbtns[k];
      if (fbtns.length) return fbtns[fbtns.length - 1];
    }
    // Pass 3: the last button of the nearest container that has any.
    for (var s2 = 0; s2 < scopes.length; s2++) {
      var bs = buttons(scopes[s2]);
      if (bs.length) return bs[bs.length - 1];
    }
    return null;
  }
  (async function () {
    var el = null;
    for (var i = 0; i < 30 && !el; i++) { el = findComposer(); if (!el) await sleep(400); }
    if (!el) {
      push('composer', {ok: false, stage: 'find', path: location.pathname, title: document.title});
      return;
    }
    var set = await typeInto(el);
    await sleep(800);
    var btn = findSend(el);
    var via = 'none';
    if (btn) { btn.click(); via = 'button'; }
    else {
      var types = ['keydown', 'keypress', 'keyup'];
      for (var t = 0; t < types.length; t++) {
        el.dispatchEvent(new KeyboardEvent(types[t], {
          key: 'Enter', code: 'Enter', bubbles: true, cancelable: true
        }));
      }
      via = 'enter';
    }
    await sleep(1500);
    push('composer', {
      ok: true, set: set, via: via, path: location.pathname,
      cleared: getVal(el).trim() === ''
    });
  })();
  return 1;
})(__ARENA_TEXT__)
"""


class _Bridge:
    """js_api of the engine window. arena.ai's page can call only these methods."""

    def __init__(self, engine):
        self._engine = engine

    def push(self, rid, seq, kind, data):
        self._engine._deliver(rid, seq, kind, data)

    def challenge_solved(self, token):
        self._engine._on_v2(token)

    def drive_event(self, kind, payload):
        self._engine._on_drive_event(kind, payload)


class EngineResponse:
    """Duck-types the parts of requests.Response the app uses."""

    def __init__(self, engine, rid: str, q: "queue.Queue", timeout: float):
        self._engine, self._rid, self._q, self._timeout = engine, rid, q, timeout
        self._done = False
        self.error: Optional[str] = None
        self.headers: Dict[str, str] = {}
        kind, data = self._next(min(timeout, 90))
        if kind == "status":
            # The page pushes "429|{\"ratelimit-modality\": \"video\", ...}".
            text = str(data)
            status_text, _, headers_text = text.partition("|")
            try:
                self.status_code = int(status_text)
            except ValueError:
                self.status_code = 0
            if headers_text:
                try:
                    parsed = json.loads(headers_text)
                    if isinstance(parsed, dict):
                        self.headers = {str(k): str(v) for k, v in parsed.items()}
                except ValueError:
                    pass
        else:
            self.status_code = 0
            self.error = str(data)
            self._finish()

    def _next(self, timeout=None):
        try:
            return self._q.get(timeout=timeout or self._timeout)
        except queue.Empty:
            return ("error", "timed out waiting for arena.ai")

    def _finish(self):
        self._done = True
        self._engine._close(self._rid)

    @property
    def ok(self) -> bool:
        return 200 <= self.status_code < 400

    def iter_text(self):
        while not self._done:
            kind, data = self._next()
            if kind == "chunk":
                yield str(data)
            else:
                if kind == "error":
                    self.error = str(data)
                self._finish()

    def iter_content(self, chunk_size=None):
        for text in self.iter_text():
            yield text.encode("utf-8")

    @property
    def text(self) -> str:
        if not hasattr(self, "_text"):
            self._text = "".join(self.iter_text())
        return self._text

    def json(self):
        return json.loads(self.text)


class BrowserEngine:
    def __init__(self):
        self.window = None
        self.main = None
        # Set once the arena.ai window is really gone (the person closed it
        # and the toolkit destroyed it): the engine then rebuilds a fresh
        # window on the next call instead of talking to a dead one.
        self._window_closed = False
        self._window_factory = None
        self._window_builder = None
        self._window_lock = threading.Lock()
        self.loaded = False
        self.host = ""
        self.challenge: Optional[str] = None  # None | "recaptcha" | "cloudflare"
        self.v2_token: Optional[str] = None
        self.login_open = False
        self.visible = False
        self._streams: Dict[str, dict] = {}
        self._lock = threading.Lock()
        self._imported = False
        self._drive_lock = threading.Lock()
        self._drive_queue: Optional["queue.Queue"] = None

    def bridge(self) -> _Bridge:
        return _Bridge(self)

    def attach(self, window, main=None):
        self.window = window
        self.main = main
        self._window_closed = False
        window.events.loaded += lambda *a: threading.Thread(target=self._after_load, daemon=True).start()
        window.events.closing += self._on_closing
        window.events.closed += self._on_closed

    def set_window_factory(self, factory) -> None:
        """How to build a brand new arena.ai window (desktop.py provides it)."""
        self._window_factory = factory

    def set_gui_thread(self, ident: int) -> None:
        """v6.12.17: the GUI thread id (the one running webview.start).

        ensure_window must know it: the window factory is a blocking Invoke
        ONTO that thread, so the GUI thread waiting on a worker that is
        mid-Invoke is a deadlock - the hard freeze after a few open/close
        cycles of the arena.ai window."""
        self._gui_thread_ident = ident

    def ready(self) -> bool:
        return self.window is not None and not self._window_closed and self.loaded

    def window_alive(self) -> bool:
        """Is there a real window to talk to? A hidden one counts as alive."""
        return self.window is not None and not getattr(self, "_window_closed", False)

    def ensure_window(self) -> bool:
        """Rebuild the arena.ai window after it was closed or destroyed.

        Closing the verification window used to leave the engine pointing at
        a window that no longer existed (every later vote, send and cookie
        read then hung or failed). Re-creating it is cheap: the session
        cookie is imported again on load.
        """
        if self.window_alive():
            return True
        factory = getattr(self, "_window_factory", None)
        if factory is None:
            return False
        # v6.12.17: let a just-closed window finish disposing before its
        # replacement is created - create-during-destroy is where the
        # EdgeChromium backend hangs.
        grace = 0.6 - (time.time() - getattr(self, "_closed_at", 0.0))
        gui = (threading.current_thread().ident
               == getattr(self, "_gui_thread_ident", None))
        if grace > 0 and not gui:
            time.sleep(grace)
        lock = self._window_lock
        if lock.locked() and threading.current_thread() is getattr(self, "_window_builder", None):
            return self.window_alive()
        # Bounded wait, and a very short one on the GUI thread: the factory
        # blocks ONTO the GUI thread, so a GUI-thread caller (pywebview JS
        # bridge callbacks run there) queueing behind a worker mid-Invoke
        # deadlocks the whole app. Bailing out costs one failed call;
        # waiting forever costs the freeze people reported.
        if not lock.acquire(timeout=0.25 if gui else 10):
            LOG.warning("engine: window rebuild lock busy; refusing to wait "
                        "(gui_thread=%s)", gui)
            return self.window_alive()
        try:
            self._window_builder = threading.current_thread()
            try:
                if self.window_alive():
                    return True  # another thread rebuilt it while we waited
                # Creating a window is a blocking Invoke onto the GUI thread;
                # every caller here is a request/engine worker, never that one.
                window = factory()
                if window is None:
                    return False
                self.loaded = False
                self._imported = False
                self.challenge = None
                self.login_open = False
                self.visible = False
                self.attach(window, self.main)
                LOG.info("engine: arena.ai window rebuilt after being closed")
                return True
            except Exception:
                LOG.exception("engine: could not rebuild the arena.ai window")
                return False
        finally:
            self._window_builder = None
            lock.release()

    def wait_ready(self, timeout: float = 30.0) -> bool:
        self.ensure_window()
        end = time.time() + timeout
        while time.time() < end and not self.ready():
            if not self.window_alive():
                self.ensure_window()
            time.sleep(0.25)
        return self.ready()

    def state(self) -> dict:
        return {"attached": self.window_alive(), "ready": self.ready(), "challenge": self.challenge,
                "host": self.host, "login_open": self.login_open, "open": self.visible,
                "separate_window": getattr(self, "dock", None) is None}

    # -- window lifecycle -------------------------------------------------
    def _on_closing(self, *a):
        """The person pressed X on the arena.ai window.

        This handler runs on the GUI thread and the GUI thread is the one
        thread that must never be blocked: every window operation in
        pywebview/WinForms is a blocking ``Invoke`` onto it, so touching the
        window from a timer here deadlocked both windows (the app froze and
        sometimes died with it).  The close is therefore allowed to proceed
        untouched, and the work happens afterwards on a worker thread.
        """
        self.close_pane()
        return None

    def _on_closed(self, *a):
        """The window is gone: forget it so the next call rebuilds one."""
        self._window_closed = True
        self._closed_at = time.time()
        self.loaded = False
        self.visible = False
        self.login_open = False
        if self.challenge == "recaptcha":
            self.challenge = None
        LOG.info("engine: arena.ai window closed; it will be rebuilt on the next call")

    def close_pane(self):
        """The user closed the arena.ai pane: drop any open check or sign-in.

        Runs on the GUI thread while the window is closing, so it only
        clears state.  Whatever survives the close (a hidden window rather
        than a destroyed one) is hidden from a worker thread afterwards.
        """
        if self.challenge == "recaptcha":
            self.challenge = None
        self.login_open = False
        self.visible = False
        threading.Thread(target=self._after_close_pane, daemon=True).start()

    def _after_close_pane(self):
        time.sleep(0.35)
        if self._window_closed:
            return  # really gone: nothing to hide, ensure_window() rebuilds
        try:
            self.hide()
        except Exception:
            LOG.exception("engine: could not hide the arena.ai window after close")

    def _after_load(self):
        try:
            title = str(self.window.evaluate_js("document.title") or "")
            self.host = str(self.window.evaluate_js("location.host") or "")
        except Exception:
            title = ""
        if "just a moment" in title.lower():
            self.loaded = False
            self.challenge = "cloudflare"
            self._present()
            return
        if not self.host.endswith("arena.ai"):
            self.loaded = False  # e.g. Google's sign-in page during login
            return
        if self.challenge == "cloudflare":
            self.challenge = None
            if not self.login_open:
                self.hide()
        if not self._imported and not self.has_session():
            self._imported = True
            from arena.config import get_cookie
            saved = get_cookie() or ""
            if contracts.AUTH_COOKIE_PREFIX in saved and self.import_cookies(saved):
                return  # reloads; this handler runs again
        self._imported = True
        self.loaded = True

    def _present(self):
        """Show the arena.ai page: as a pane inside the app window when docking works, else over it."""
        if not self.window_alive():
            if not self.ensure_window():
                LOG.warning("engine: no arena.ai window to present")
                return
            # A brand new window loads arena.ai on its own; showing it before
            # that would flash an empty frame.
            self.wait_ready(20)
        dock = getattr(self, "dock", None)
        if dock is not None and dock.show():
            self.visible = True
            return
        w, m = self.window, getattr(self, "main", None)
        spot = None
        if m is not None:
            try:
                spot = (int(m.x) + 40, int(m.y) + 40)
                w.resize(max(int(m.width) - 80, 720), max(int(m.height) - 80, 560))
                w.move(*spot)
            except Exception:
                spot = None
        w.show()
        self.visible = True
        if spot:
            try:
                w.move(*spot)  # the first show() can re-center the window on screen
            except Exception:
                pass
        try:
            w.restore()
        except Exception:
            pass
        if self.challenge:
            # A human check is blocking the send. pywebview's show() alone
            # can open the window behind the main one on Windows, so pin
            # the checkbox window on top until the check is over (hide()
            # clears it again).
            try:
                w.on_top = True
            except Exception:
                pass

    def show(self):
        if self.ensure_window():
            self._present()

    def hide(self):
        self.visible = False
        dock = getattr(self, "dock", None)
        if dock is not None and dock.visible:
            dock.hide()
        elif self.window_alive():
            try:
                # Release the always-on-top pin set for human checks so the
                # hidden window never steals focus again.
                self.window.on_top = False
            except Exception:
                pass
            try:
                self.window.hide()
            except Exception:
                pass

    def open_login(self):
        self.login_open = True
        self.ensure_window()
        self._present()
        if not self.host.endswith("arena.ai"):
            self.window.load_url(contracts.ORIGIN)

    def finish_login(self):
        self.login_open = False
        self.hide()

    def open_path(self, path: str):
        """Show one arena.ai path in the separate engine window."""
        if not isinstance(path, str) or not path.startswith("/") or path.startswith("//"):
            return False
        if not self.ensure_window():
            return False
        self.loaded = False
        self.window.load_url(contracts.ORIGIN + path)
        self._present()
        return True

    def show_cloudflare(self):
        self.loaded = False
        self.challenge = "cloudflare"
        if not self.ensure_window():
            return
        self.window.load_url(contracts.ORIGIN)
        self._present()

    def run_script(self, script: str):
        """Evaluate JS inside the arena.ai page; returns its value or None."""
        if not self.window_alive():
            if not self.ensure_window() or not self.wait_ready(20):
                return None
        try:
            return self.window.evaluate_js(script)
        except Exception as exc:
            LOG.info("engine: script failed (%s); window alive=%s",
                     str(exc)[:80], self.window_alive())
            return None

    def page_site_key(self) -> Optional[str]:
        try:
            key = self.window.evaluate_js(_KEY_JS)
        except Exception:
            return None
        return key if isinstance(key, str) and contracts.SITE_KEY_RE.fullmatch(key) else None

    # -- cookies ----------------------------------------------------------
    def cookies(self) -> Dict[str, str]:
        out: Dict[str, str] = {}
        if not self.window_alive():
            return out  # a dead window must never be asked for cookies
        try:
            for jar in self.window.get_cookies() or []:
                for name, morsel in jar.items():
                    domain = (morsel.get("domain") or "arena.ai").lstrip(".")
                    if domain == "arena.ai" or domain.endswith(".arena.ai"):
                        out[name] = morsel.value
        except Exception:
            pass
        # Some WebView2 builds do not enumerate the page cookies through
        # pywebview. Arena's auth chunks are readable by the page itself, so
        # use document.cookie as a fallback without leaving arena.ai.
        if not any(name.startswith(contracts.AUTH_COOKIE_PREFIX) for name in out):
            host = (self.host or "").lower()
            if self.window and (host == "arena.ai" or host.endswith(".arena.ai")):
                try:
                    raw = self.window.evaluate_js("document.cookie")
                except Exception:
                    raw = None
                if isinstance(raw, str):
                    for part in raw.split(";"):
                        if "=" not in part:
                            continue
                        name, value = part.strip().split("=", 1)
                        if name.startswith(contracts.AUTH_COOKIE_PREFIX):
                            out[name] = value
        return out

    def has_session(self) -> bool:
        return any(k.startswith(contracts.AUTH_COOKIE_PREFIX) for k in self.cookies())

    def import_cookies(self, cookie_str: str) -> bool:
        """Copy auth cookies into the engine, drop stale auth chunks, then reload arena.ai.

        arena's Supabase SSR cookies are not HttpOnly, so document.cookie can set them.
        """
        pairs = [p.strip() for p in (cookie_str or "").split(";")
                 if "=" in p and p.strip().startswith(contracts.AUTH_COOKIE_PREFIX)]
        if not pairs or not self.ensure_window():
            return False
        if not self.host.endswith("arena.ai"):
            self.window.load_url(contracts.ORIGIN)
            end = time.time() + 20
            while time.time() < end and not self.host.endswith("arena.ai"):
                time.sleep(0.25)
        if not (self.host == "arena.ai" or self.host.endswith(".arena.ai")):
            return False  # Never inject account cookies into a different site.
        names = [p.split("=", 1)[0] for p in pairs]
        js = ("(function(keep,pairs,prefix){document.cookie.split(';').forEach(function(c){"
              "var n=c.split('=')[0].trim();if(n.indexOf(prefix)===0&&keep.indexOf(n)<0)"
              "document.cookie=n+'=; path=/; max-age=0; secure';});"
              "pairs.forEach(function(p){document.cookie=p+'; path=/; max-age=34560000; secure; samesite=lax';});"
              "location.reload();return 1})(%s,%s,%s)") % (
            json.dumps(names), json.dumps(pairs), json.dumps(contracts.AUTH_COOKIE_PREFIX))
        self._imported = True
        self.loaded = False
        self.window.evaluate_js(js)
        return True

    def sync_to(self, client):
        """The engine owns the refresh-token family: copy its rotated auth cookies back to the app."""
        auth = {k: v for k, v in self.cookies().items() if k.startswith(contracts.AUTH_COOKIE_PREFIX)}
        if not auth:
            return
        cookie_str = "; ".join(f"{k}={v}" for k, v in sorted(auth.items()))
        if cookie_str != client.cookie_str:
            client.set_cookie(cookie_str)
            from arena.config import save_cookie
            save_cookie(cookie_str)

    def clear_session_cookies(self):
        """Drop auth cookies locally only (no server sign-out).

        Used when adding or switching accounts: the previous account's
        stored session must stay valid on Arena's side, so nothing is
        revoked — the window simply forgets it and reloads as a guest.
        """
        if not self.window:
            return
        self._imported = True
        self.loaded = False
        js = ("(function(){document.cookie.split(';').forEach(function(c){var n=c.split('=')[0].trim();"
              "if(n.indexOf(%s)===0)document.cookie=n+'=; path=/; max-age=0; secure';});location.reload()})();1"
              ) % (json.dumps(contracts.AUTH_COOKIE_PREFIX))
        try:
            self.window.evaluate_js(js)
        except Exception:
            pass

    def logout(self):
        if not self.window:
            return
        self._imported = True
        self.loaded = False
        js = ("(async function(){try{await fetch(%s,{method:'POST',credentials:'include'})}catch(e){}"
              "document.cookie.split(';').forEach(function(c){var n=c.split('=')[0].trim();"
              "if(n.indexOf(%s)===0)document.cookie=n+'=; path=/; max-age=0; secure';});location.reload()})();1"
              ) % (json.dumps(contracts.PATHS["sign_out"]), json.dumps(contracts.AUTH_COOKIE_PREFIX))
        try:
            self.window.evaluate_js(js)
        except Exception:
            pass

    # -- requests ---------------------------------------------------------
    def request(self, path: str, body=None, method: Optional[str] = None, timeout: float = 180,
                v3_action: Optional[str] = None, headers: Optional[dict] = None,
                cx: bool = False) -> EngineResponse:
        """Run fetch() inside arena.ai's page; returns once the status line arrives.

        ``cx=True`` asks the page's own client-interaction module for a
        genuine ``cx`` blob and attaches it to the body — the same field
        the website's chat submit sends — before the fetch runs.  When the
        module is unavailable the request goes out without it, as before.
        """
        if not self.window_alive():
            if not self.ensure_window() or not self.wait_ready(25):
                # Report it the way a failed fetch is reported, so every
                # caller keeps its usual "status 0 + error" handling.
                dead: "queue.Queue" = queue.Queue()
                dead.put(("status", "0|{}"))
                LOG.warning("engine: request skipped, the arena.ai window is gone")
                return EngineResponse(self, uuid.uuid4().hex, dead, 5)
        rid = uuid.uuid4().hex
        q: "queue.Queue" = queue.Queue()
        with self._lock:
            self._streams[rid] = {"q": q, "next": 0, "held": {}}
        args = ",".join(json.dumps(a) for a in (rid, path, method or ("POST" if body is not None else "GET"),
                                               body, contracts.KEYS["v3"], v3_action or contracts.RECAPTCHA_ACTION,
                                               headers, bool(cx and body is not None), _CX_MODULE_ID))
        run = getattr(self.window, "run_js", None) or self.window.evaluate_js
        try:
            run(_FETCH_JS % args)
        except Exception as e:
            self._deliver(rid, 0, "error", f"engine script failed: {e}")
        return EngineResponse(self, rid, q, timeout)

    # -- native Agent preflight ----------------------------------------------
    def native_preflight(self, action: str, timeout: float = 45) -> dict:
        """Ask the arena.ai page for submission prerequisites.

        Returns {"cx": str|None, "token_len": int, "trace": [str, ...]} where
        ``cx`` is a genuine client-interaction blob computed by the page's own
        module for this submission and ``token_len`` proves reCAPTCHA v3
        minting works in this page for ``action`` (length only; the probe
        token itself is discarded, the real request mints its own).

        If the interaction module is not loaded on the current page, the
        engine navigates to /agent (where it definitely is) and retries once.
        """
        result = {"cx": None, "token_len": 0, "trace": []}
        if not self.ensure_window():
            result["trace"] = ["no_window"]
            return result
        if self.login_open:
            result["trace"] = ["login_open"]
            return result
        with self._drive_lock:
            for attempt in range(2):
                data = self._run_preflight_probe(action, timeout)
                if data is None:
                    result["trace"].append("probe_no_answer")
                    return result
                result["cx"] = data.get("cx") or None
                try:
                    result["token_len"] = int(data.get("tokenLen") or 0)
                except (TypeError, ValueError):
                    result["token_len"] = 0
                result["trace"] = [str(t) for t in (data.get("trace") or [])]
                if result["cx"] or attempt == 1:
                    return result
                state = self._drive_state()
                if (state.get("path") or "").startswith("/agent"):
                    return result
                LOG.info("preflight: no cx on %s; navigating to /agent to load the module",
                         state.get("path"))
                self.loaded = False
                self.window.load_url(contracts.ORIGIN + "/agent")
                if not self.wait_ready(60):
                    result["trace"].append("agent_nav_timeout")
                    return result
        return result

    def _run_preflight_probe(self, action: str, timeout: float) -> Optional[dict]:
        if not self.wait_ready(30):
            return None
        q: "queue.Queue" = queue.Queue()
        self._drive_queue = q
        try:
            opts = json.dumps({"action": action, "v3key": contracts.KEYS["v3"],
                               "moduleId": _CX_MODULE_ID})
            self.run_script(_PREFLIGHT_JS.replace("__ARENA_OPTS__", opts))
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    kind, data = q.get(timeout=2)
                except queue.Empty:
                    continue
                if kind == "preflight":
                    return data
            return None
        finally:
            self._drive_queue = None

    # -- Battle pairwise vote --------------------------------------------------
    def pairwise_vote(self, args: dict, timeout: float = 45) -> dict:
        """Submit one Battle pairwise vote through the arena.ai page.

        The page's own Server Action (createPairwiseFeedback) is called with
        a reCAPTCHA v3 token the page mints for the "pairwise_feedback"
        action — the exact submission the website's vote bar performs.
        ``args`` carries evaluationSessionId, messageAId, messageBId,
        modelAId, modelBId and value (model_a|model_b|tie|both_bad).

        The action belongs to the chat route, so it is dispatched against
        ``/c/<session>`` with the router state tree the website sends.  When
        the answer still is not a flight stream, the hidden window is
        navigated to that very chat page and the vote retried once from
        there: the page then owns the route, the tree and the deployment.

        Returns {"ok": bool, "result": {success, error, modelAId,
        modelBId, arenaId, revealed:[{id, name, org}]} | None,
        "error": str|None, "trace": [...]}.  The reCAPTCHA token never
        leaves the page.
        """
        result: dict = {"ok": False, "result": None, "error": None, "trace": []}
        if not self.ensure_window():
            result["error"] = "no_window"
            result["trace"] = ["window_closed_and_not_rebuilt"]
            return result
        if self.login_open:
            result["error"] = "login_open"
            return result
        session_id = str(args.get("evaluationSessionId") or "")
        vote_path = _VOTE_PATH.format(session_id=session_id) if session_id else None
        # Split the budget: the first dispatch usually answers in a couple of
        # seconds, and a retry from the chat page still needs room to run.
        first_budget = max(12.0, timeout * 0.55)
        with self._drive_lock:
            data = self._run_vote_probe(args, first_budget, vote_path=vote_path)
            accepted = (data is not None and data.get("ok")
                        and isinstance(data.get("result"), dict)
                        and data["result"].get("success"))
            if data is not None and not accepted and vote_path and self._vote_worth_navigating(data):
                first = data
                LOG.info("vote: dispatch was not accepted (%s); opening %s and retrying",
                         str(first.get("error") or (first.get("result") or {}).get("error"))[:120],
                         vote_path)
                if self._navigate_for_vote(vote_path, timeout):
                    retry = self._run_vote_probe(args, max(12.0, timeout - first_budget),
                                                 vote_path=vote_path)
                    if retry is not None:
                        retry["trace"] = (["retry_after_navigating_to_chat_page"]
                                          + [str(t) for t in (first.get("trace") or [])]
                                          + [str(t) for t in (retry.get("trace") or [])])
                        data = retry
            if data is None:
                result["error"] = "probe_no_answer"
                return result
            result["ok"] = bool(data.get("ok"))
            result["result"] = data.get("result") if isinstance(data.get("result"), dict) else None
            result["error"] = data.get("error")
            result["trace"] = [str(t) for t in (data.get("trace") or [])]
            return result

    @staticmethod
    def _vote_worth_navigating(data: dict) -> bool:
        """Is this a failure that standing on the right page could fix?"""
        if data.get("ok") and isinstance(data.get("result"), dict):
            # The action ran and answered; a business error (already voted,
            # unknown session) will not change on another page.
            return False
        text = str(data.get("error") or "")
        if not text or text in ("vote_timeout", "probe_no_answer", "no_window", "login_open"):
            return False
        if "UnrecognizedAction" in text or "not found on the server" in text:
            return False  # a rotated action id: navigating does not help
        return True

    def _safe_path(self) -> str:
        try:
            return str(self.run_script("location.pathname") or "?")
        except Exception:
            return "?"

    def _navigate_for_vote(self, vote_path: str, timeout: float) -> bool:
        """Put the hidden window on the chat page the vote belongs to.

        Never done while the person is looking at that window: they may be
        mid-login or mid-check there, and a visible navigation would yank the
        page away. A visible window that already sits on the chat route is
        served by the page's own callServer anyway.
        """
        if not self.window_alive():
            return False
        if self.visible:
            LOG.info("vote: not navigating — the arena.ai window is visible (%s)", self._safe_path())
            return False
        try:
            if self._safe_path() == vote_path:
                return self.wait_ready(15)
            self.loaded = False
            self.window.load_url(contracts.ORIGIN + vote_path)
        except Exception:
            LOG.exception("vote: could not open %s", vote_path)
            return False
        ready = self.wait_ready(max(10.0, min(timeout, 30.0)))
        LOG.info("vote: chat page %s ready=%s", vote_path, ready)
        return ready

    def _run_vote_probe(self, args: dict, timeout: float,
                        vote_path: Optional[str] = None) -> Optional[dict]:
        if not self.wait_ready(30):
            return None
        q: "queue.Queue" = queue.Queue()
        self._drive_queue = q
        try:
            opts = json.dumps({"args": args, "v3key": contracts.KEYS["v3"],
                               "moduleId": _VOTE_MODULE_ID, "actionId": _VOTE_ACTION_ID,
                               "recaptchaAction": _VOTE_RECAPTCHA_ACTION,
                               "votePath": vote_path, "routerTree": _VOTE_ROUTER_TREE,
                               "timeoutMs": max(5000, int((timeout - 5) * 1000))})
            self.run_script(_VOTE_JS.replace("__ARENA_OPTS__", opts))
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    kind, data = q.get(timeout=2)
                except queue.Empty:
                    continue
                if kind == "vote":
                    return data
            return None
        finally:
            self._drive_queue = None

    # -- presigned storage PUT via WebView2 ---------------------------------
    def put_bytes(self, upload_url: str, data: bytes, media_type: str,
                  headers: Optional[Dict[str, str]] = None, timeout: float = 90) -> dict:
        """PUT binary bytes to a presigned storage URL using WebView2's Chromium stack.

        Used as a fallback when Python's urllib3/OpenSSL cannot reach R2/S3
        directly (e.g. system proxy or TLS inspection differences).
        """
        if self.login_open or not self.wait_ready(20):
            return {"ok": False, "status": 0, "error": "engine_unavailable"}
        b64 = base64.b64encode(data).decode("ascii")
        hdrs = dict(headers or {})
        hdrs["Content-Type"] = media_type
        js = (
            "(function(opts){"
            "function push(o){try{window.pywebview.api.drive_event('put_bytes',JSON.stringify(o));}catch(e){}}"
            "(async function(){"
            "try{"
            "var bin=atob(opts.b64),len=bin.length,u8=new Uint8Array(len);"
            "for(var i=0;i<len;i++)u8[i]=bin.charCodeAt(i);"
            "var r=await fetch(opts.url,{method:'PUT',headers:opts.headers,body:u8,credentials:'omit'});"
            "push({ok:r.status>=200&&r.status<300,status:r.status,error:null});"
            "}catch(e){push({ok:false,status:0,error:String(e).slice(0,200)});}"
            "})();return 1;})("
            + json.dumps({"url": upload_url, "b64": b64, "headers": hdrs})
            + ")"
        )
        with self._drive_lock:
            q: "queue.Queue" = queue.Queue()
            self._drive_queue = q
            try:
                self.run_script(js)
                deadline = time.time() + timeout
                while time.time() < deadline:
                    try:
                        kind, payload = q.get(timeout=2)
                    except queue.Empty:
                        continue
                    if kind == "put_bytes" and isinstance(payload, dict):
                        return payload
                return {"ok": False, "status": 0, "error": "timeout"}
            finally:
                self._drive_queue = None

    # -- chat archive --------------------------------------------------------
    def archive_evaluation(self, session_id: str, timeout: float = 40) -> dict:
        """Archive one evaluation session on arena.ai, like its sidebar does.

        Calls the page's own archiveEvaluationSession Server Action with
        the session id.  Returns {"ok": bool, "error": str|None,
        "trace": [...]}.
        """
        result: dict = {"ok": False, "error": None, "trace": []}
        if not self.ensure_window():
            result["error"] = "no_window"
            return result
        if self.login_open:
            result["error"] = "login_open"
            return result
        with self._drive_lock:
            data = self._run_archive_probe(str(session_id or ""), timeout)
            if data is None:
                result["error"] = "probe_no_answer"
                return result
            result["ok"] = bool(data.get("ok"))
            result["error"] = data.get("error")
            result["trace"] = [str(t) for t in (data.get("trace") or [])]
            return result

    def _run_archive_probe(self, session_id: str, timeout: float) -> Optional[dict]:
        if not session_id or not self.wait_ready(30):
            return None
        q: "queue.Queue" = queue.Queue()
        self._drive_queue = q
        try:
            opts = json.dumps({"sessionId": session_id,
                               "moduleId": _VOTE_MODULE_ID,
                               "actionId": _ARCHIVE_ACTION_ID,
                               "actionName": _ARCHIVE_ACTION_NAME})
            self.run_script(_ARCHIVE_JS.replace("__ARENA_OPTS__", opts))
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    kind, data = q.get(timeout=2)
                except queue.Empty:
                    continue
                if kind == "archive":
                    return data
            return None
        finally:
            self._drive_queue = None

    # -- native Agent page drive -------------------------------------------
    def _on_drive_event(self, kind, payload):
        try:
            data = json.loads(payload) if isinstance(payload, str) else {}
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        if kind == "preflight":
            # The cx value itself is never logged, only its length and the trace.
            LOG.info("preflight: tokenLen=%s cxLen=%s trace=%s",
                     data.get("tokenLen"), data.get("cxLen"),
                     "; ".join(str(t) for t in (data.get("trace") or []))[:500])
        elif kind == "vote":
            slim = data.get("result") or {}
            LOG.info("vote: ok=%s success=%s modelA=%s modelB=%s err=%s trace=%s",
                     data.get("ok"), slim.get("success"), slim.get("modelAId"),
                     slim.get("modelBId"), data.get("error") or slim.get("error"),
                     "; ".join(str(t) for t in (data.get("trace") or []))[:300])
        elif kind == "archive":
            LOG.info("archive: ok=%s err=%s trace=%s",
                     data.get("ok"), data.get("error"),
                     "; ".join(str(t) for t in (data.get("trace") or []))[:300])
        elif kind == "create":
            sid = None
            try:
                parsed = json.loads(data.get("text") or "{}")
                if isinstance(parsed, dict):
                    sid = parsed.get("id") or parsed.get("sessionId")
            except ValueError:
                pass
            # The create JSON carries a public access token: log ids only.
            LOG.info("drive create fetch: HTTP %s session=%s", data.get("status"), sid)
        elif kind == "append":
            LOG.info("drive append fetch: HTTP %s", data.get("status"))
        elif kind == "composer":
            LOG.info("drive composer: %s", {k: data.get(k) for k in
                     ("ok", "set", "via", "cleared", "stage", "path")})
        q = self._drive_queue
        if q is not None:
            q.put((kind, data))

    def _drive_state(self) -> dict:
        raw = self.run_script(_DRIVE_STATE_JS)
        if isinstance(raw, str):
            try:
                state = json.loads(raw)
                if isinstance(state, dict):
                    return state
            except ValueError:
                pass
        return {}

    def drive_agent_send(self, text: str, chat_id: Optional[str] = None,
                         on_event=None, timeout: float = 240) -> dict:
        """Send one native Agent message through the real /agent UI in this window.

        The website's own client builds the whole submission (client-
        interaction blob, reCAPTCHA, tokens); the drive only types into its
        composer, clicks its send button and observes the create/append
        responses.  ``chat_id=None`` creates a new session on the agent
        landing; otherwise the existing chat page is driven.

        Returns {"ok": True, "payload": <create-chat JSON|None>} or
        {"ok": False, "error": str, "status": int|None, "stage": str}.
        ``on_event(kind, payload)`` receives ("stage", text) progress notes
        and ("challenge", "recaptcha"|"cloudflare") when the human is needed.
        """
        notify = on_event or (lambda kind, payload: None)
        if not self.ensure_window():
            return {"ok": False, "stage": "window", "status": None,
                    "error": "The arena.ai window is unavailable."}
        with self._drive_lock:
            return self._drive_send_locked(text, chat_id, notify, timeout)

    def _drive_send_locked(self, text, chat_id, notify, timeout) -> dict:
        q: "queue.Queue" = queue.Queue()
        self._drive_queue = q
        presented = False
        challenge_kind = None

        def present_for(kind):
            nonlocal presented, challenge_kind
            if kind == "recaptcha":
                self.challenge = "recaptcha"
            if not presented:
                presented = True
                self._present()
            if challenge_kind != kind:
                challenge_kind = kind
                notify("challenge", kind)

        def finish(result):
            if result.get("ok") and presented:
                if self.challenge == "recaptcha":
                    self.challenge = None
                if not self.login_open:
                    threading.Thread(target=self.hide, daemon=True).start()
            return result

        try:
            target = "/agent" + (f"/{chat_id}" if chat_id else "")
            state = self._drive_state()
            if (state.get("path") or "").rstrip("/") != target:
                notify("stage", "Arena Agent · opening the agent page")
                LOG.info("drive: navigating %s -> %s", state.get("path"), target)
                self.loaded = False
                self.window.load_url(contracts.ORIGIN + target)
                if not self.wait_ready(60):
                    if self.challenge == "cloudflare":
                        presented = True  # _after_load already showed the window
                        challenge_kind = "cloudflare"
                        notify("challenge", "cloudflare")
                        if not self.wait_ready(240):
                            return {"ok": False, "stage": "load", "status": None,
                                    "error": "The Cloudflare check in the Arena window is not finished."}
                    else:
                        return {"ok": False, "stage": "load", "status": None,
                                "error": "The arena.ai page did not load in the engine window."}
            self.run_script(_DRIVE_HOOK_JS)
            deadline = time.time() + 60
            state = {}
            found = False
            while time.time() < deadline:
                state = self._drive_state()
                if (state.get("textareas") or 0) + (state.get("editables") or 0) > 0:
                    found = True
                    break
                time.sleep(1)
            if not found:
                LOG.info("drive: composer not found, last state %s", state)
                return {"ok": False, "stage": "composer", "status": None,
                        "error": ("Could not find the input field on the Arena Agent page "
                                  f"({state.get('path') or '…'}). Take a look at the Arena window.")}
            if not state.get("hooked"):
                self.run_script(_DRIVE_HOOK_JS)
            notify("stage", "Arena Agent · sending the message")
            self.run_script(_DRIVE_SEND_JS.replace("__ARENA_TEXT__", json.dumps(text)))

            deadline = time.time() + timeout
            grace_deadline = None
            last_create = None
            composer = None
            sent_at = time.time()
            next_probe = sent_at + 3
            while time.time() < deadline:
                if grace_deadline and time.time() > grace_deadline:
                    break
                try:
                    kind, data = q.get(timeout=2)
                except queue.Empty:
                    kind, data = None, {}
                now = time.time()
                if kind == "composer":
                    composer = data
                    if not data.get("ok"):
                        return {"ok": False, "stage": "composer", "status": None,
                                "error": ("Could not find the input field on the Arena Agent page. "
                                          "Take a look at the Arena window.")}
                    if chat_id and data.get("cleared"):
                        return finish({"ok": True, "payload": None})
                elif kind == "create":
                    status = data.get("status")
                    if status == 200:
                        try:
                            payload = json.loads(data.get("text") or "{}")
                        except ValueError:
                            payload = {}
                        if isinstance(payload, dict) and (payload.get("id") or payload.get("sessionId")):
                            return finish({"ok": True, "payload": payload})
                        last_create = (status, "unexpected create reply")
                    else:
                        snippet = " ".join(str(data.get("text") or "").split())[:300]
                        last_create = (status, snippet)
                        if status in (401, 422, 429):
                            return {"ok": False, "stage": "create", "status": status,
                                    "error": f"arena.ai returned HTTP {status}: {snippet}"}
                        # The page itself may now show a human check and retry;
                        # give that flow a bounded grace period before failing.
                        if grace_deadline is None:
                            grace_deadline = now + 150
                elif kind == "append" and chat_id and data.get("status") == 200:
                    return finish({"ok": True, "payload": None})

                if now >= next_probe:
                    next_probe = now + 3
                    state = self._drive_state()
                    path = state.get("path") or ""
                    if not chat_id:
                        m = re.fullmatch(r"/agent/([0-9a-fA-F-]{36})", path)
                        if m:
                            LOG.info("drive: session from URL %s", m.group(1))
                            return finish({"ok": True, "payload": {"id": m.group(1)}})
                    if chat_id and composer and composer.get("ok") and state.get("composerEmpty"):
                        return finish({"ok": True, "payload": None})
                    if state.get("v2"):
                        present_for("recaptcha")
                    elif self.challenge == "cloudflare":
                        present_for("cloudflare")
                    elif not presented and now - sent_at > 25 and composer:
                        # Nothing confirmed for a while: show the page so the
                        # human can resolve whatever the site is showing.
                        present_for("recaptcha")
            if last_create:
                status, snippet = last_create
                return {"ok": False, "stage": "create", "status": status,
                        "error": f"arena.ai returned HTTP {status}: {snippet}"}
            return {"ok": False, "stage": "timeout", "status": None,
                    "error": ("Arena did not confirm the send in time. Take a look at the "
                              "Arena window — there may be a check or an error message.")}
        finally:
            self._drive_queue = None

    def get_me(self, timeout: float = 25) -> Tuple[Optional[dict], Optional[str]]:
        if not self.wait_ready(timeout):
            return None, (f"arena.ai is waiting for a {self.challenge} check" if self.challenge
                          else "arena.ai window is still loading")
        r = self.request(contracts.PATHS["me"], method="GET", timeout=timeout)
        body = r.text
        if r.status_code == 0:
            return None, f"Network error: {r.error}"
        if r.status_code == 200:
            try:
                data = json.loads(body)
            except ValueError:
                return None, "arena.ai sent an unexpected /api/me reply"
            user = data.get("user") if isinstance(data, dict) and "user" in data else data
            if isinstance(user, dict) and (user.get("email") or user.get("id")):
                return user, None
            return None, "Not signed in"
        if r.status_code == 401:
            return None, "Not signed in"
        return None, f"HTTP {r.status_code}"

    def _deliver(self, rid, seq, kind, data):
        with self._lock:
            st = self._streams.get(rid)
            if not st:
                return
            st["held"][int(seq)] = (kind, data)
            while st["next"] in st["held"]:
                st["q"].put(st["held"].pop(st["next"]))
                st["next"] += 1

    def _close(self, rid):
        with self._lock:
            self._streams.pop(rid, None)

    # -- human verification -----------------------------------------------
    def request_human_check(self):
        """Show arena.ai with its reCAPTCHA v2 checkbox; the token lands in self.v2_token."""
        if not self.ensure_window():
            return
        self.v2_token = None
        self.challenge = "recaptcha"
        LOG.info("arena.ai asked for a human check")
        self._present()
        self.window.evaluate_js(_CHECK_JS % ",".join(json.dumps(a) for a in (contracts.KEYS["v2"], contracts.RECAPTCHA_ACTION)))

    def cancel_check(self):
        self.challenge = None
        if not self.window_alive():
            return
        try:
            self.window.evaluate_js("(function(){var b=document.getElementById('arena-desktop-check');if(b)b.remove();return 1})()")
        except Exception:
            pass
        if not self.login_open:
            threading.Thread(target=self.hide, daemon=True).start()

    def _on_v2(self, token):
        self.v2_token = str(token or "") or None
        LOG.info("human check finished in the page, token %s", "received" if self.v2_token else "empty")
        self.challenge = None
        if not self.login_open:
            threading.Thread(target=self.hide, daemon=True).start()

    def take_v2_token(self) -> Optional[str]:
        token, self.v2_token = self.v2_token, None
        return token


ENGINE = BrowserEngine()
