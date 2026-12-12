/* ═══════════════════════════════════════════════════════════
   DATA DATA Dashboard — Main Application Logic
   ═══════════════════════════════════════════════════════════ */

// ── Config ────────────────────────────────────────────────
// API base resolves at runtime:
//   - When the dashboard is opened as a file:// URL → fall back to localhost
//   - When served by the bridge (via Cloudflare Tunnel, LAN, etc.) → use the
//     origin we were served from so phones / remote browsers reach the same host
const API_BASE = (location.protocol === 'file:' || !location.origin || location.origin === 'null')
  ? 'http://localhost:7777'
  : location.origin;

/* User-scoped agent appearance. Names are text; portraits are validated raster data. */
window.AgentProfiles = (() => {
  let profiles = new Map(), owner = '', generation = 0;
  const escape = value => String(value ?? '').replace(/[&<>"']/g, char =>
    ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[char]));
  const raster = value => typeof value === 'string' && /^data:image\/(png|jpeg);base64,[A-Za-z0-9+/=]+$/.test(value) ? value : '';
  const name = (id, fallback) => profiles.get(id)?.name || fallback || id;
  function label(id, fallback) {
    const custom = profiles.get(id)?.custom_name;
    if (!custom) return fallback || name(id);
    const role = (fallback || '').indexOf(' - ');
    return custom + (role < 0 ? '' : fallback.slice(role));
  }
  function portrait(id, fallback) {
    const src = raster(profiles.get(id)?.avatar);
    return src ? `<img src="${src}" alt="" class="agent-portrait">` : escape(fallback);
  }
  function avatarHTML(id, fallback) {
    const initial = profiles.get(id)?.custom_name ? Array.from(name(id))[0].toUpperCase() : fallback;
    return `<span class="agent-avatar-content" data-agent-avatar="${escape(id)}" data-agent-fallback="${escape(fallback)}">${portrait(id, initial)}</span>`;
  }
  function senderHTML(id, fallback) {
    return `<span data-agent-label="${escape(id)}" data-agent-default="${escape(fallback)}">${escape(label(id, fallback).toUpperCase())}</span>`;
  }
  function refresh() {
    document.querySelectorAll('[data-agent-avatar]').forEach(el => {
      const id = el.dataset.agentAvatar;
      const fallback = profiles.get(id)?.custom_name ? Array.from(name(id))[0].toUpperCase() : el.dataset.agentFallback;
      el.innerHTML = portrait(id, fallback);
    });
    document.querySelectorAll('[data-agent-label]').forEach(el => {
      el.textContent = label(el.dataset.agentLabel, el.dataset.agentDefault).toUpperCase();
    });
    document.querySelectorAll('.pane-crew-select').forEach(select => {
      const selected = select.value;
      if (typeof _crewSelectOptionsHTML === 'function') select.innerHTML = _crewSelectOptionsHTML(selected);
    });
    if (typeof _paintCrewToggle === 'function') _paintCrewToggle();
    if (typeof _settingsPaintVoiceRow === 'function') _settingsPaintVoiceRow();
    refreshFace();
    window.dispatchEvent(new Event('agent-profiles-changed'));
  }
  function refreshFace() {
    const face = document.getElementById('convo-face-idle');
    if (!face || face.tagName !== 'IMG') return;
    if (!face.dataset.defaultPortrait) face.dataset.defaultPortrait = face.getAttribute('src');
    const id = typeof CREW_VOICE === 'string' ? CREW_VOICE : 'data';
    const src = raster(profiles.get(id)?.avatar);
    const target = src || face.dataset.defaultPortrait;
    if (face.getAttribute('src') !== target) face.src = target;
    face.classList.toggle('agent-custom-face', !!src);
  }
  function apply(result) {
    if (!result || !Array.isArray(result.agents) || !result.owner) throw new Error('The profile service returned an invalid response.');
    owner = result.owner;
    profiles = new Map(result.agents.map(agent => [agent.id, agent]));
    refresh();
    return result.agents;
  }
  async function load() {
    const request = ++generation;
    const headers = { 'X-Data-Request': '1' };
    if (typeof _activeCaptain === 'string' && _activeCaptain) headers['X-Agent-Profile-Owner'] = _activeCaptain;
    const response = await fetch(`${API_BASE}/agent-profiles`, { cache: 'no-store', headers });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'Profiles are unavailable. Restart the dashboard to load the update.');
    if (request !== generation) return [...profiles.values()];
    return apply(result);
  }
  function clear() {
    generation++;
    profiles = new Map(); owner = '';
    refresh();
    document.getElementById('settings-crew-avatar')?.replaceChildren();
  }
  function node(tag, className, text) {
    const el = document.createElement(tag);
    if (className) el.className = className;
    if (text !== undefined) el.textContent = text;
    return el;
  }
  async function readPicture(file) {
    if (!file || !/^image\/(png|jpeg|webp|gif)$/.test(file.type)) throw new Error('Choose a PNG, JPEG, WebP, or GIF picture.');
    if (file.size > 8 * 1024 * 1024) throw new Error('Choose a picture smaller than 8 MB.');
    const url = URL.createObjectURL(file);
    try {
      const img = new Image(); img.src = url;
      await img.decode();
      if (!img.width || !img.height || img.width * img.height > 32000000) throw new Error('Choose a picture no larger than 32 megapixels.');
      const size = Math.min(img.width, img.height);
      const canvas = document.createElement('canvas'); canvas.width = canvas.height = 256;
      canvas.getContext('2d').drawImage(img, (img.width - size) / 2, (img.height - size) / 2, size, size, 0, 0, 256, 256);
      return canvas.toDataURL('image/png');
    } finally { URL.revokeObjectURL(url); }
  }
  function renderEditor(agent) {
    const host = document.getElementById('settings-crew-avatar');
    if (!host) return;
    host.replaceChildren();
    const profile = profiles.get(agent?.id);
    if (!profile) return;
    const editOwner = owner;
    let pendingAvatar = null, working = false;
    const form = node('form', 'agent-profile-form');
    const preview = node('div', 'agent-profile-preview');
    preview.setAttribute('aria-label', 'Profile picture preview');
    const fields = node('div', 'agent-profile-fields');
    const labelEl = node('label', '', 'Display name'); labelEl.htmlFor = 'agent-display-name';
    const input = node('input'); input.id = 'agent-display-name'; input.maxLength = 60;
    input.value = profile.name; input.placeholder = profile.default_name; input.autocomplete = 'off';
    const hint = node('p', 'settings-sub', 'Shown in chats and crew selectors. Saved for your current profile.');
    const actions = node('div', 'agent-profile-actions');
    const picker = node('input'); picker.type = 'file'; picker.accept = 'image/png,image/jpeg,image/webp,image/gif';
    picker.hidden = true; picker.id = 'agent-picture-file';
    const choose = node('button', 'settings-opt', 'Choose picture'); choose.type = 'button';
    const remove = node('button', 'settings-opt', 'Remove picture'); remove.type = 'button';
    const reset = node('button', 'settings-opt', 'Reset to default'); reset.type = 'button';
    const save = node('button', 'settings-save', 'Save profile'); save.type = 'submit';
    const status = node('p', 'agent-profile-status'); status.setAttribute('role', 'status'); status.setAttribute('aria-live', 'polite');
    function show(text, error = false) { status.textContent = text; status.classList.toggle('error', error); }
    function draw() {
      preview.replaceChildren();
      const src = raster(pendingAvatar === null ? profile.avatar : pendingAvatar);
      if (src) { const img = node('img'); img.src = src; img.alt = ''; preview.append(img); }
      else preview.textContent = Array.from(input.value || profile.default_name)[0].toUpperCase();
      remove.disabled = working || !src;
    }
    function busy(value) {
      working = value;
      [input, choose, reset, save, picker].forEach(el => { el.disabled = value; });
      draw();
    }
    choose.onclick = () => picker.click();
    input.addEventListener('input', () => { draw(); show('Unsaved changes.'); });
    picker.addEventListener('change', async () => {
      const file = picker.files?.[0]; if (!file) return;
      busy(true); show('Preparing picture...');
      try { pendingAvatar = await readPicture(file); show('Picture ready. Save profile to apply it.'); }
      catch (error) { show(error.message || 'That picture could not be read.', true); }
      finally { picker.value = ''; busy(false); }
    });
    remove.onclick = () => { pendingAvatar = ''; draw(); show('Picture removed from preview. Save profile to apply.'); };
    reset.onclick = () => { input.value = profile.default_name; pendingAvatar = ''; draw(); show('Default appearance ready. Save profile to apply.'); };
    form.addEventListener('submit', async event => {
      event.preventDefault(); if (working) return;
      const proposed = input.value.trim();
      if (!proposed) { show('Enter a display name, or use Reset to default.', true); input.focus(); return; }
      busy(true); show('Saving profile...');
      try {
        const body = { owner: editOwner, id: agent.id, name: proposed === profile.default_name ? '' : proposed };
        if (pendingAvatar !== null) body.avatar = pendingAvatar;
        const response = await fetch(`${API_BASE}/agent-profiles`, {
          method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Data-Request': '1' }, body: JSON.stringify(body),
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || 'The profile could not be saved.');
        if (owner !== editOwner) return;
        generation++; apply(result);
        Object.assign(profile, profiles.get(agent.id));
        Object.assign(agent, profile); pendingAvatar = null;
        document.querySelectorAll('#settings-crew-pick [data-agent]').forEach(button => {
          button.textContent = name(button.dataset.agent, button.dataset.agent).toUpperCase();
        });
        try { localStorage.setItem('agent-profiles-updated', String(Date.now())); } catch (_) { /* Browser storage is optional. */ }
        show('Profile saved.');
      } catch (error) { show(error.message || 'The profile could not be saved.', true); }
      finally { busy(false); }
    });
    actions.append(choose, remove, reset, save, picker);
    fields.append(labelEl, input, hint, actions, status); form.append(preview, fields); host.append(form); draw();
  }
  window.addEventListener('storage', event => {
    if (event.key === 'agent-profiles-updated') load().catch(() => {});
  });
  return { name, label, avatarHTML, senderHTML, refreshFace, load, clear, renderEditor,
    get: id => profiles.get(id), get owner() { return owner; } };
})();


// Sidebar visibility is stored separately for each dashboard and profile.
const SidebarView = (() => {
  const sidebar = document.querySelector('[data-sidebar-view]');
  const navigation = document.getElementById('sidebar-navigation');
  const requiredPanels = new Set(['chat', 'matrix']);
  const hiddenClass = 'sidebar-view-hidden';
  let profile = 'default';
  let preferences = {};
  let entries = [];

  function storageKey() {
    return sidebar.dataset.sidebarView + '-sidebar-view-v1:' + profile;
  }

  function readPreferences() {
    try {
      const saved = JSON.parse(localStorage.getItem(storageKey()) || '{}');
      if (!saved || typeof saved !== 'object' || Array.isArray(saved)) return {};
      // Pages that no longer exist (Maps, Offline Library) are dropped so an
      // old saved choice can never affect the sidebar or Settings > View.
      const removed = new Set(['nav:maps', 'nav:offline']);
      return Object.fromEntries(Object.entries(saved).filter(([key, value]) =>
        typeof value === 'boolean' && !removed.has(key)));
    } catch (_) { return {}; }
  }

  function status(message) {
    const el = document.getElementById('settings-view-status');
    if (el) el.textContent = message;
  }

  function savePreferences() {
    try {
      localStorage.setItem(storageKey(), JSON.stringify(preferences));
      status('Saved for this profile in this browser.');
    } catch (_) {
      status('Applied for this session. Browser storage is unavailable.');
    }
  }

  function isVisible(entry) {
    return entry.required || (preferences[entry.key] ?? entry.defaultVisible);
  }

  function apply() {
    entries.forEach(entry => {
      entry.element.classList.toggle(hiddenClass, !isVisible(entry));
    });
    if (entries.some(entry => entry.panel === 'forum' && !isVisible(entry))) window.ForumUI?.close?.();
    // Collapse empty widget groups and their separators.
    sidebar.querySelectorAll(':scope > .sidebar-section').forEach(section => {
      if (section === navigation) return;
      const widgets = entries.filter(entry => entry.group === 'widgets' &&
        (entry.element === section || section.contains(entry.element)));
      const empty = widgets.length > 0 && !widgets.some(entry =>
        isVisible(entry) && !entry.element.hidden &&
        getComputedStyle(entry.element).display !== 'none');
      section.classList.toggle(hiddenClass, empty);
      const divider = section.previousElementSibling;
      if (divider && divider.classList.contains('sidebar-divider')) {
        divider.classList.toggle(hiddenClass, empty);
      }
    });
    // Hiding the current navigation entry returns to the main page.
    const active = document.querySelector('.panel.active');
    if (active && entries.some(entry => entry.panel &&
        active.id === 'panel-' + entry.panel && !isVisible(entry)) &&
        typeof showPanel === 'function') {
      showPanel('chat');
    }
  }

  const availabilityObserver = new MutationObserver(apply);
  const observedWidgets = new WeakSet();

  function discover() {
    entries = [];
    navigation.querySelectorAll('button, a').forEach(element => {
      const handler = element.getAttribute('onclick') || '';
      const match = handler.match(/\bshowPanel\(\s*['"]([^'"]+)['"]/);
      const panel = element.dataset.navPanel || (match && match[1]);
      if (!panel) return;
      if (element.dataset.navPanel !== panel) element.dataset.navPanel = panel;
      entries.push({
        key: 'nav:' + panel,
        panel,
        group: 'navigation',
        label: element.dataset.sidebarLabel || element.textContent.trim(),
        required: requiredPanels.has(panel),
        defaultVisible: element.dataset.defaultVisible !== 'false',
        element,
      });
    });
    sidebar.querySelectorAll('[data-sidebar-item]').forEach(element => {
      entries.push({
        key: 'widget:' + element.dataset.sidebarItem,
        group: 'widgets',
        label: element.dataset.sidebarLabel ||
          element.querySelector('.section-label')?.textContent.trim() ||
          element.dataset.sidebarItem,
        required: false,
        defaultVisible: true,
        element,
      });
      if (!observedWidgets.has(element)) {
        // Availability changes, such as a remote-access link appearing,
        // must not override the user's visibility preference.
        availabilityObserver.observe(element, { attributes: true, attributeFilter: ['style', 'hidden'] });
        observedWidgets.add(element);
      }
    });
  }

  function paintControls() {
    const groups = {
      navigation: document.getElementById('settings-view-navigation'),
      widgets: document.getElementById('settings-view-widgets'),
    };
    // Preserve keyboard focus when a new navigation entry is added.
    const focusedKey = document.activeElement?.dataset.sidebarControl;
    Object.values(groups).forEach(group => { if (group) group.replaceChildren(); });
    entries.forEach(entry => {
      const group = groups[entry.group];
      if (!group) return;
      const label = document.createElement('label');
      label.className = 'settings-view-option';
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = isVisible(entry);
      input.disabled = entry.required;
      input.dataset.sidebarControl = entry.key;
      input.addEventListener('change', () => {
        if (entry.required) return;
        preferences[entry.key] = input.checked;
        apply();
        savePreferences();
      });
      const text = document.createElement('span');
      text.className = 'settings-view-label';
      text.textContent = entry.label;
      label.append(input, text);
      if (entry.required) {
        const note = document.createElement('span');
        note.className = 'settings-view-required';
        note.textContent = 'Always shown';
        label.append(note);
      }
      group.append(label);
      if (entry.key === focusedKey) input.focus({ preventScroll: true });
    });
  }

  function render() {
    discover();
    apply();
    paintControls();
  }

  function refresh() {
    discover();
    apply();
    if (document.querySelector('.settings-pane[data-pane="view"].active')) paintControls();
  }

  function setProfile(id) {
    const next = String(id || 'default');
    if (next === profile) return;
    profile = next;
    window.dispatchEvent(new Event('dashboard-profile-changed'));
    preferences = readPreferences();
    refresh();
    status('');
  }

  function showAll() {
    preferences = Object.fromEntries(entries.map(entry => [entry.key, true]));
    render();
    savePreferences();
  }

  if (sidebar && navigation) {
    preferences = readPreferences();
    refresh();
    // New links, including future modules, become options without a second list.
    new MutationObserver(records => {
      const selector = '[data-nav-panel], [data-sidebar-item], .sidebar-section';
      if (records.some(record => navigation.contains(record.target) ||
          [...record.addedNodes, ...record.removedNodes].some(node =>
            node.nodeType === 1 && (node.matches(selector) || node.querySelector(selector))))) {
        refresh();
      }
    }).observe(sidebar, { childList: true, subtree: true });
    new MutationObserver(refresh).observe(navigation, {
      attributes: true, subtree: true,
      attributeFilter: ['onclick', 'data-nav-panel', 'data-sidebar-label'],
    });
    window.addEventListener('storage', event => {
      if (event.storageArea === localStorage && (event.key === storageKey() || event.key === null)) {
        preferences = readPreferences();
        refresh();
      }
    });
  }

  function visible(panel) {
    const entry = entries.find(item => item.panel === panel);
    return !entry || isVisible(entry);
  }

  return { render, refresh, setProfile, showAll, visible };
})();


// ── Mobile nav + vitals toggles ──────────────────────────────────────────
function toggleMobileNav() {
  document.body.classList.toggle('mobile-nav-open');
  // Only one panel open at a time
  document.body.classList.remove('mobile-vitals-open');
}
function toggleMobileVitals() {
  document.body.classList.toggle('mobile-vitals-open');
  document.body.classList.remove('mobile-nav-open');
}
// Close any open mobile panel when:
//   - a nav button is tapped (so the user lands on the page)
//   - the user taps outside the slide-in panel (backdrop dismiss)
document.addEventListener('click', (e) => {
  const navOpen = document.body.classList.contains('mobile-nav-open');
  const vitOpen = document.body.classList.contains('mobile-vitals-open');
  if (!navOpen && !vitOpen) return;
  if (e.target.closest('.data-btn')) {
    document.body.classList.remove('mobile-nav-open');
    document.body.classList.remove('mobile-vitals-open');
    return;
  }
  // Backdrop dismiss: tap outside the panel AND outside the toggle buttons
  if (e.target.closest('.data-sidebar') || e.target.closest('.data-right')) return;
  if (e.target.closest('.mobile-nav-toggle') ||
      e.target.closest('.mobile-vitals-toggle') ||
      e.target.closest('.mobile-theme-toggle')) return;
  document.body.classList.remove('mobile-nav-open');
  document.body.classList.remove('mobile-vitals-open');
});

// ── Tunnel URL widget (Cloudflare phone access) ──────────────────────────
let _tunnelUrl = '';
async function _pollTunnelUrl() {
  try {
    const res  = await fetch(`${API_BASE}/tunnel_url`);
    const data = await res.json();
    _tunnelUrl = (data.url || '').trim();
    const row = document.getElementById('tunnel-row');
    if (row) row.style.display = _tunnelUrl ? 'flex' : 'none';
  } catch (e) { /* bridge offline — silent */ }
}
setInterval(_pollTunnelUrl, 4000);
setTimeout(_pollTunnelUrl, 800);

function openTunnel() {
  if (!_tunnelUrl) { addLog('No tunnel URL yet — cloudflared still starting?'); return; }
  window.open(_tunnelUrl, '_blank');
}

function copyPhoneLink() {
  if (!_tunnelUrl) { addLog('No tunnel URL yet — cloudflared still starting?'); return; }
  const tok = localStorage.getItem('data-bridge-token') || '';
  const link = tok ? `${_tunnelUrl}/?key=${encodeURIComponent(tok)}` : _tunnelUrl;
  navigator.clipboard.writeText(link).then(
    () => addLog(`Phone link copied (${link.length} chars)`),
    () => addLog('Copy failed — clipboard blocked')
  );
}

// ── Auth token (X-Data-Token header) ─────────────────────────────────────
// If the bridge has DATA_BRIDGE_TOKEN set, every API request needs this
// header. Stored in localStorage so it survives reloads. First visit on a
// tunneled URL: bridge returns 401 → we prompt for the token and retry.
function _getAuthToken() {
  // Phone links use a fragment, so the private key never reaches HTTP logs.
  try {
    const params = new URLSearchParams(location.search);
    const fragment = new URLSearchParams(location.hash.slice(1));
    const k = fragment.get('access') || params.get('key');
    if (k) {
      localStorage.setItem('data-bridge-token', k);
      params.delete('key');
      const query = params.toString();
      history.replaceState({}, '', location.pathname + (query ? '?' + query : '') +
        (fragment.has('access') ? '' : location.hash));
      return k;
    }
  } catch {}
  return localStorage.getItem('data-bridge-token') || '';
}

let _authToken = _getAuthToken();
let _authPromptDeclined = false;

// Wrap window.fetch so every API call carries the auth header automatically.
// Prompt only for an explicit bridge authentication error.
const _rawFetch = window.fetch.bind(window);
window.fetch = async function(input, init) {
  init = init || {};
  const headers = new Headers(init.headers || {});
  let bridgeRequest = false;
  // Mark calls to our own bridge. A page on another origin cannot set this
  // header without a preflight the bridge refuses, so endpoints that check it
  // (the account and profile routes) cannot be driven by a drive-by POST.
  // Scoped to bridge URLs so third-party requests are not made preflighted.
  try {
    if (new URL(input instanceof Request ? input.url : input, location.href).origin
        === new URL(API_BASE, location.href).origin) {
      bridgeRequest = true;
      headers.set('X-Data-Request', '1');
      if (_authToken) headers.set('X-Data-Token', _authToken);
    }
  } catch (_) { /* Opaque input: leave the request untouched. */ }
  init.headers = headers;
  const requestedToken = _authToken;
  let res = await _rawFetch(input, init);
  if (res.status === 401 && bridgeRequest) {
    let error;
    try { error = (await res.clone().json()).error; } catch (_) { return res; }
    if (error !== 'auth_required') return res;
    if (_authToken && _authToken !== requestedToken) {
      headers.set('X-Data-Token', _authToken);
      return _rawFetch(input, init);
    }
    if (_authPromptDeclined) return res;
    const tok = prompt('Open the private phone link from Settings > Remote Access, or paste your DATA access key:');
    if (tok) {
      _authToken = tok.trim();
      localStorage.setItem('data-bridge-token', _authToken);
      headers.set('X-Data-Token', _authToken);
      res = await _rawFetch(input, init);
    } else _authPromptDeclined = true;
  }
  return res;
};

// ── Per-tab pane identity ─────────────────────────────────────────
// STABLE per browser tab, persisted in sessionStorage. Chat panes fold this
// into the `pane_id` they send to the bridge, so the bridge's history bucket
// key (`path::<pane_id>`) is unique to THIS tab and stable across reloads.
// Result: reloading the page — or the bridge restarting underneath a live
// tab — rebinds the SAME history buckets, so the Captain keeps his running
// transcript instead of dropping into fresh, empty context.
//
// Two windows on the same machine each get their OWN sessionStorage, hence
// their own tag, so their transcripts stay separate and panes never collide
// (`ws1` of tab A ≠ `ws1` of tab B). sessionStorage survives reloads and
// clears when the tab is truly closed — exactly per-tab identity.
//
// The backend (see _load_histories) keeps these tagged buckets across
// restarts and only prunes empty/overflow ones, so the two halves match.
// Every turn also lives in the permanent archive + Memory Banks regardless.
const _SESSION_TAG = (() => {
  const mint = () => 's' + Date.now().toString(36) + Math.random().toString(36).slice(2, 6);
  try {
    let t = sessionStorage.getItem('dataPaneSessionTag');
    if (!t) { t = mint(); sessionStorage.setItem('dataPaneSessionTag', t); }
    return t;
  } catch (e) {
    // Private-mode / storage-disabled fallback: fresh tag per load (old behavior).
    return mint();
  }
})();
function _paneId(base) { return `${_SESSION_TAG}-${base}`; }

// DATA UI sound palette. These audio assets ship with the dashboard.
const DATA_SOUNDS = {
  transmit:   { src: 'sounds/transmit.mp3',     volume: 0.44, cooldown: 120 },
  confirm:    { src: 'sounds/confirm.mp3',      volume: 0.24, cooldown: 80 },
  receive:    { src: 'sounds/receive.mp3',      volume: 0.34, cooldown: 220 },
  engage:     { src: 'sounds/panel.mp3',        volume: 0.30, cooldown: 180 },
  error:      { src: 'sounds/error.mp3',        volume: 0.44, cooldown: 1000 },
  processing: { src: 'sounds/processing.mp3',   volume: 0.26, cooldown: 280 },
  doorbell:   { src: 'sounds/notification.mp3', volume: 0.40, cooldown: 1200 },
};

const _dataSoundCache = new Map();
const _dataSoundLastPlayed = {};

function initDataSounds() {
  for (const [name, cfg] of Object.entries(DATA_SOUNDS)) {
    if (_dataSoundCache.has(name)) continue;
    const audio = new Audio(cfg.src);
    audio.preload = 'auto';
    audio.volume = cfg.volume;
    _dataSoundCache.set(name, audio);
  }
}

function playDataSound(name) {
  const cfg = DATA_SOUNDS[name];
  if (!cfg) return;

  const now = performance.now();
  const last = _dataSoundLastPlayed[name] || 0;
  if (now - last < (cfg.cooldown || 120)) return;
  _dataSoundLastPlayed[name] = now;

  initDataSounds();
  const cached = _dataSoundCache.get(name);
  if (!cached) return;

  const audio = cached.cloneNode();
  audio.volume = cfg.volume;
  audio.play().catch(() => {});
}

document.addEventListener('pointerdown', initDataSounds, { once: true, capture: true });
document.addEventListener('keydown', initDataSounds, { once: true, capture: true });

// Delegated click handler — any element rendered with [data-open-path] (file
// paths inside backticks in chat bubbles) opens that path in File Explorer
// via the bridge's /open endpoint, the same way mini-matrix nodes do.
document.addEventListener('click', (e) => {
  const el = e.target.closest('[data-open-path]');
  if (!el) return;
  e.preventDefault();
  const p = el.getAttribute('data-open-path');
  if (p) openPath(p);
});

// Esc cascade — handles ONE job per press, in priority order:
//   1. Cancel any active dictation (wake-dictation or manual mic recording).
//   2. Else if last-active window had a queued follow-up, unsend it.
//   3. Else if last-active window has an in-flight request, abort ONLY that
//      window's request — never bleed into other panes.
// Conversation mode has its own Esc handler so we don't touch it here.
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;

  if (typeof BRAIN !== 'undefined' && BRAIN.active) return;

  // 1. Cancel listening (always global — only one mic stream at a time).
  let handled = false;
  if (typeof WAKE_DICTATION !== 'undefined' && WAKE_DICTATION.active && WAKE_DICTATION.recorder) {
    WAKE_DICTATION.aborted = true;
    try { WAKE_DICTATION.recorder.stop(); } catch {}
    handled = true;
  }
  if (_dictActive && _dictRecorder) {
    _dictAborted = true;
    try { _dictRecorder.stop(); } catch {}
    handled = true;
  }

  // 2 + 3. Route to whichever window the Captain last interacted with.
  if (!handled) {
    if (_lastActiveWsId === null) {
      // ── MAIN PANE ──
      // 2a. Pop the most recently queued main-pane follow-up.
      if (_messageQueue.length) {
        const popped = _messageQueue.pop();
        try { popped.bubble?.remove(); } catch {}
        _updateQueueBadge();
        addLog(`Unsent queued message (${_messageQueue.length} still queued)`);
        handled = true;
      } else if (isThinking) {
        // 3a. Abort the in-flight main-pane prompt and remove its bubble.
        // Calls stopData() which aborts the fetch + tells the bridge to stop
        // its CLI subprocess. Workspace pane requests are NOT touched here.
        const inflight = _inFlightUserBubble;
        _inFlightUserBubble = null;
        stopData();
        try { inflight?.remove(); } catch {}
        addLog('Unsent in-flight prompt (main pane)');
        handled = true;
      }
    } else {
      // ── WORKSPACE PANE ──
      const ws = _workspaces.get(_lastActiveWsId);
      if (ws && ws.isThinking && ws.abortController) {
        try { ws.abortController.abort(); } catch {}
        // Tell the bridge to kill the CLI subprocess for THIS pane's path —
        // saves API credits / compute by stopping the model immediately
        // instead of letting it run to completion with output nobody reads.
        // No-op for other panes' subprocesses thanks to per-project tracking.
        fetch(`${API_BASE}/stop`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            project_path: ws.path || '',
            pane_id:      _paneId(`ws${_lastActiveWsId}`),
          }),
        }).catch(() => {});
        ws.isThinking = false;
        ws.abortController = null;
        globalThis.PaneStatus?.stopped(globalThis.PaneStatus.keyForWs(_lastActiveWsId));
        // Strip the "thinking" indicator from this pane's chat window.
        const winEl = document.getElementById(`chat-win-ws${_lastActiveWsId}`);
        if (winEl) removeThinkingFromPane(winEl);
        addLog(`Aborted in-flight prompt in pane "${ws.name || _lastActiveWsId}"`);
        handled = true;
      }
    }
  }

  if (handled) e.preventDefault();
});

// ── Stardate ──────────────────────────────────────────────
// Format: MM.DD.YYYY.HH:MM:SS — real local date + time, ticking every second.
function updateStardate() {
  const now = new Date();
  const p = n => String(n).padStart(2, '0');
  const stamp =
    `${p(now.getMonth() + 1)}.${p(now.getDate())}.${now.getFullYear()}.` +
    `${p(now.getHours())}:${p(now.getMinutes())}:${p(now.getSeconds())}`;
  const el = document.getElementById('stardate');
  if (el) el.textContent = stamp;
}
updateStardate();
setInterval(updateStardate, 1000);

// Set init timestamp
document.getElementById('init-timestamp').textContent =
  new Date().toLocaleTimeString('en-US', { hour12: false });

// ── Panel navigation ──────────────────────────────────────
window.getCrewDeckContext = () => ({ scope: _activeCaptain, token: _authToken, base: API_BASE });

// ── Crew Deck: jump to the work an officer is on ─────────────
// The deck sends plain identifiers (see crew-deck/host.js). Pane ids carry this
// page's session tag, so a pane from an earlier dashboard load falls back to an
// open pane on the same project folder, and otherwise says it is closed.
function _crewFlash(el) {
  if (!el) return;
  el.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  el.classList.remove('crew-jump-flash');
  void el.offsetWidth;
  el.classList.add('crew-jump-flash');
  setTimeout(() => el.classList.remove('crew-jump-flash'), 2600);
}
function _crewFindPane(pane, project) {
  const id = String(pane || '').trim().toLowerCase().split('::').pop();
  const visible = el => (el && !el.hidden ? el : null);
  if (id) {
    if (id === _paneId('main').toLowerCase()) return visible(document.getElementById('pane-main'));
    for (const [wsId, w] of _workspaces.entries()) {
      if (_paneId(w.isMain ? 'main' : `ws${wsId}`).toLowerCase() === id) {
        return visible(document.getElementById(w.isMain ? 'pane-main' : `pane-ws${wsId}`));
      }
    }
  }
  const folder = String(project || '').trim().toLowerCase();
  if (folder) {
    for (const [wsId, w] of _workspaces.entries()) {
      const base = String(w.path || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop().toLowerCase();
      if (!w.isMain && base === folder) return visible(document.getElementById(`pane-ws${wsId}`));
    }
  }
  // No pane and no project, or a main-channel id from an earlier page load,
  // means the work came from the main channel.
  if ((!id && !folder) || (/-main$/.test(id) && !folder)) return visible(document.getElementById('pane-main'));
  return null;
}
function _crewFocusPane(pane, project) {
  const el = _crewFindPane(pane, project);
  if (!el) {
    addLog(`Crew Deck: that chat${project ? ' in ' + project : ''} is not open in this dashboard window.`);
    playDataSound('error');
    return false;
  }
  showPanel('chat');
  _crewFlash(el);
  el.querySelector('textarea')?.focus({ preventScroll: true });
  return true;
}
async function _crewOpenOrder(id) {
  showPanel('orders');
  const sel = `.order-row[data-order-id="${CSS.escape(String(id))}"]`;
  for (let i = 0; i < 30; i++) {
    const row = document.querySelector(sel);
    if (row) { _crewFlash(row); return; }
    await new Promise(r => setTimeout(r, 100));
  }
  addLog('Crew Deck: that standing order no longer exists.');
}
async function openCrewTarget(target) {
  if (!target || typeof target !== 'object') return;
  if (target.kind === 'pane') { _crewFocusPane(target.pane, target.project); return; }
  if (target.kind === 'order' && target.id) { await _crewOpenOrder(target.id); return; }
  if (target.kind !== 'job' || !target.id) return;
  let job = null;
  try {
    const r = await fetch(`${API_BASE}/jobs/${encodeURIComponent(target.id)}`);
    if (r.ok) job = await r.json();
  } catch (_) { /* reported below */ }
  if (!job || job.error) { addLog('Crew Deck: that background job is no longer on record.'); return; }
  if (target.log) {
    const p = String(job.stderr || '').trim() ? job.stderr_path : job.stdout_path;
    if (p) openPath(p);
    return;
  }
  const folder = String(job.project_path || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop();
  _crewFocusPane(job.pane || '', folder);
}
window.openCrewTarget = openCrewTarget;
window.getArcadeProfile = () => _activeCaptain;

// Osiris page: frames https://osirisai.live through the loopback relay in
// osiris_proxy.py (the site refuses to be framed directly). The relay only
// exists on this computer, so remote sessions get the open-in-browser link.
window.OsirisHost = (() => {
  const OSIRIS_PORT = 7792;
  const OSIRIS_URL = `http://osiris.localhost:${OSIRIS_PORT}/`;
  const panel = document.getElementById('panel-osiris');
  const frame = document.getElementById('osiris-frame');
  if (!panel || !frame) return null;
  const status = panel.querySelector('.osiris-loading');
  const local = /^(localhost|127\.0\.0\.1|\[::1\])$/.test(location.hostname);
  let loading = false;
  const say = text => { status.textContent = text; status.hidden = false; frame.hidden = true; };
  frame.addEventListener('load', () => {
    if (!frame.getAttribute('src')) return;
    loading = false; status.hidden = true; frame.hidden = false;
  });
  async function load(force) {
    if (!local) { say('The Osiris relay runs on the home computer only. Use OPEN IN BROWSER to view the live map.'); return; }
    if (loading || (frame.getAttribute('src') && !force)) return;
    loading = true;
    say('Connecting to the Osiris live map...');
    try {
      // Opaque no-cors probe: resolves when the relay answers, rejects when the port is closed.
      await fetch(`${OSIRIS_URL}favicon.ico`, { mode: 'no-cors', cache: 'no-store' });
    } catch (e) {
      loading = false;
      say('The Osiris relay is offline. It starts with the bridge, so a bridge restart brings it up. OPEN IN BROWSER works in the meantime.');
      return;
    }
    frame.src = OSIRIS_URL;
  }
  document.getElementById('osiris-reload')?.addEventListener('click', () => {
    frame.removeAttribute('src'); loading = false; load(true);
  });
  return { show: name => { if (name === 'osiris') load(false); } };
})();

function showPanel(name) {
  const panel = document.getElementById(`panel-${name}`);
  if (!panel || (name === 'forum' && !SidebarView.visible(name))) return;
  window.CrewDeckHost?.show(name);
  window.ArcadeHost?.show(name);
  window.OsirisHost?.show(name);
  playDataSound('confirm');
  document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));

  panel.classList.add('active');

  document.querySelectorAll('#sidebar-navigation [data-nav-panel]').forEach(button => {
    const selected = button.dataset.navPanel === name;
    button.classList.toggle('active', selected);
    if (selected) button.setAttribute('aria-current', 'page');
    else button.removeAttribute('aria-current');
  });

  // Lazy-init panels
  if (name === 'matrix' && !matrixInitialized) initMatrix();
  if (name === 'orders') refreshStandingOrders();
  if (name === 'widgets') renderWidgetsGrid();
  if (name === 'forum' && window.ForumUI) {
    window.ForumUI.refresh();
  }
}

// ── Open a path in Windows Explorer ──────────────────────
function openPath(path) {
  if (!path) return;
  // POST only: the bridge refuses GET /open, so an image or link inside a
  // reply can never launch anything.
  fetch(`${API_BASE}/open`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path }),
  })
    .then(r => r.json())
    .then(d => { if (d.error) addLog(`Open failed: ${d.error}`); })
    .catch(() => addLog('Bridge offline — cannot open path'));
}

// ── Activity log ──────────────────────────────────────────
function addLog(text) {
  const log = document.getElementById('activity-log');
  const entry = document.createElement('div');
  entry.className = 'log-entry new';
  entry.textContent = text;
  log.insertBefore(entry, log.firstChild);
  // Previously auto-played the error sound on text-pattern matches, but that
  // misfired constantly on mobile where background polls (tunnel offline,
  // wake-word events, voice dictation aborts) push routine log lines through
  // every couple seconds. Sounds are now triggered only by explicit callers.
  setTimeout(() => entry.classList.remove('new'), 1000);
  // Keep max 20 entries
  while (log.children.length > 20) log.removeChild(log.lastChild);
}

// ── Chat ──────────────────────────────────────────────────
let isThinking = false;
let _abortController = null;

function stopData() {
  if (isThinking) globalThis.PaneStatus?.stopped('main');
  if (_abortController) _abortController.abort();
  // Target only the main pane's bridge subprocess. The bridge now tracks
  // procs per-project so this won't kill workspace pane requests.
  const mainWs = [..._workspaces.values()].find(w => w.isMain);
  fetch(`${API_BASE}/stop`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      project_path: mainWs?.path || '',
      pane_id:      _paneId('main'),
    }),
  }).catch(() => {});
  // ABORT also discards any queued follow-ups — if the Captain wants to stop,
  // they don't want their queued messages auto-firing right after.
  if (_messageQueue.length) {
    addLog(`Dropped ${_messageQueue.length} queued message(s)`);
    _messageQueue = [];
    _updateQueueBadge();
  }
}

// Messages typed while Data is still processing the previous one. Drained
// FIFO from the trailing finally-block of sendMessage(). Each item is
// { text, bubble } so Esc can pop the latest and remove its bubble.
let _messageQueue = [];
// DOM node for the user bubble whose response is currently streaming. Set
// when a dispatch starts; cleared when isThinking flips back to false. Esc
// uses this to "unsend" the in-flight message.
let _inFlightUserBubble = null;

function _updateQueueBadge() {
  const btn = document.getElementById('stop-btn');
  if (!btn) return;
  const n = _messageQueue.length;
  btn.textContent = n > 0 ? `ABORT (+${n})` : 'ABORT';
}

function handleInputKey(e) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    sendMessage();
  }
}

// Tracks the currently playing TTS audio + its button
let _ttsAudio    = null;
let _ttsBtn      = null;
// One-shot: when true, the next assistant reply auto-plays its TTS. Set by the
// wake-dictation path so spoken prompts get spoken replies hands-free.
let _autoSpeakNextReply = false;

// The agent you are chatting with on the main channel. Drives the persona
// (sent to /chat_stream as `crew`), the bubble name + avatar, and the TTS
// voice. Switchable from the panel-header name dropdown. Default: Data, the
// neutral main computer that summons the specialist agents as needed.
let MAIN_CHAT_CREW = localStorage.getItem('main-chat-crew') || 'data';
// Migrate the retired "computer" agent onto Data (Data is now the main computer).
if (MAIN_CHAT_CREW === 'computer') { MAIN_CHAT_CREW = 'data'; localStorage.setItem('main-chat-crew', 'data'); }
const CREW_LABELS = {
  data:     'Data',
  atlas:   'Atlas - Plan/Architect',
  forge:    'Forge - Build/Code',
  vector:    'Vector - Review',
  sentinel:     'Sentinel - Security',
  probe:   'Probe - Debug/Test',
  relay:   "Relay - DevOps",
  echo:     'Echo - Spirituality',
  pulse:  'Pulse - Health',
  sage:   'Sage - Advisor',
  scout:   'Scout - Content',
};
function crewLabel(id) { return AgentProfiles.label(id, CREW_LABELS[id] || 'Data'); }
function _crewAvatar(id) {
  const fallback = id === 'data' ? '◉' : (CREW_LABELS[id]?.[0] || '◉').toUpperCase();
  return AgentProfiles.avatarHTML(id, fallback);
}
function _crewSender(id) { return AgentProfiles.senderHTML(id, CREW_LABELS[id] || 'Data'); }

// Crew wake words carried over from Conversation Mode into the global comms
// listener. The whole finalized utterance must BE the wake word (optionally
// "hey"-prefixed) — anchored, so "the data looks fine" never false-triggers.
const CREW_WAKE = {
  data:     ['data'],
  atlas:    ['atlas'],
  forge:    ['forge'],
  vector:   ['vector'],
  sentinel: ['sentinel'],
  probe:    ['probe'],
  relay:    ['relay'],
  echo:     ['echo', 'counselor echo'],
  pulse:    ['pulse'],
  sage:     ['sage'],
  scout:    ['scout'],
};
function _crewWakeMatch(heard) {
  const h = (heard || '').toLowerCase().trim()
    .replace(/[.,!?;:'"]+$/g, '')
    .replace(/^(?:hey|hi|hello|ok|okay|yo)\s+/, '')
    .trim();
  for (const id in CREW_WAKE) {
    if (CREW_WAKE[id].indexOf(h) !== -1 || AgentProfiles.get(id)?.custom_name?.toLowerCase() === h) return id;
  }
  return null;
}

// Per-pane crew dropdown — every chat window owns its own agent. The MAIN
// pane uses MAIN_CHAT_CREW (which also persists to localStorage), and each
// project workspace stores its own `crew` field on the workspace record.
function _crewSelectOptionsHTML(selectedId) {
  return Object.keys(CREW_LABELS).map(id =>
    `<option value="${id}"${id === selectedId ? ' selected' : ''}>${escapeHtml(crewLabel(id).toUpperCase())}</option>`
  ).join('');
}

function _crewSelectHTML(wsKey, selectedId) {
  return `<select class="pane-crew-select" id="pane-crew-${wsKey}"
              title="Agent for this chat window"
              onchange="setPaneCrew('${wsKey}', this.value)">${_crewSelectOptionsHTML(selectedId)}</select>`;
}

function _populatePaneCrewSelect(wsKey, selectedId) {
  const sel = document.getElementById(`pane-crew-${wsKey}`);
  if (!sel) return;
  sel.innerHTML = _crewSelectOptionsHTML(selectedId);
}

function setPaneCrew(wsKey, id) {
  if (!CREW_LABELS[id]) return;
  if (wsKey === 'main') {
    MAIN_CHAT_CREW = id;
    localStorage.setItem('main-chat-crew', id);
    _populatePaneCrewSelect('main', id);
    addLog('Main channel agent → ' + crewLabel(id));
    return;
  }
  // wsKey is "ws<N>" — match it against the workspaces map.
  const wsId = parseInt(wsKey.replace(/^ws/, ''), 10);
  const ws = _workspaces.get(wsId);
  if (!ws) return;
  ws.crew = id;
  _populatePaneCrewSelect(wsKey, id);
  addLog(`[${ws.name}] agent → ${crewLabel(id)}`);
}

// Legacy entry-point — wake-word handler still calls this to switch the main
// channel agent on "computer / data / atlas / …".
function setMainChatCrew(id) { setPaneCrew('main', id); }

window.addEventListener('DOMContentLoaded', () => {
  _populatePaneCrewSelect('main', MAIN_CHAT_CREW);
  bootCaptains();
  initChatInputResizer();
  _loadChatFontScale();
  initJumpLatest();
  initChatDraft();
  initChatDropzone();
  // A fresh dashboard load means no project is attached to the main pane.
  // Clear any stale project cwd the bridge kept in memory from a prior
  // set_project_path / project load so the default first window opens with
  // NO folder. Symmetric with what closeProjectWorkspace() POSTs on close.
  fetch(`${API_BASE}/project`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ path: '' }),
  }).catch(() => {});
});

// ── Drag-and-drop attachments ──────────────────────────────────────
// Let the Captain drag files straight from the desktop onto the main channel
// instead of hunting for the "+" button. Files route through the exact same
// handleAttachmentFiles() pipeline (classify → size-gate → base64 → tray), so
// server handling, provider gating, and the removable chips are all inherited.
//
// Scoped to the main pane. A drag-counter tracks enter/leave so the overlay
// doesn't flicker as the pointer crosses child elements, and we only react to
// drags that actually carry files (not text selections). A window-level guard
// swallows misdrops elsewhere in the page so the browser never navigates away
// to open the dropped file.
function _dragHasFiles(e) {
  const dt = e.dataTransfer;
  if (!dt) return false;
  // types is a DOMStringList; 'Files' appears for OS file drags.
  const types = dt.types;
  if (!types) return false;
  return Array.from(types).includes('Files');
}

function initChatDropzone() {
  const pane = document.getElementById('pane-main');
  const overlay = document.getElementById('chat-dropzone');
  if (!pane || !overlay) return;

  let depth = 0;
  const show = () => {
    overlay.hidden = false;
    overlay.setAttribute('aria-hidden', 'false');
    overlay.classList.add('active');
  };
  const hide = () => {
    depth = 0;
    overlay.classList.remove('active');
    overlay.hidden = true;
    overlay.setAttribute('aria-hidden', 'true');
  };

  pane.addEventListener('dragenter', (e) => {
    if (!_dragHasFiles(e)) return;
    e.preventDefault();
    depth++;
    show();
  });
  pane.addEventListener('dragover', (e) => {
    if (!_dragHasFiles(e)) return;
    // Must preventDefault on dragover or the browser rejects the drop.
    e.preventDefault();
    if (e.dataTransfer) e.dataTransfer.dropEffect = 'copy';
  });
  pane.addEventListener('dragleave', (e) => {
    if (!_dragHasFiles(e)) return;
    depth = Math.max(0, depth - 1);
    if (depth === 0) hide();
  });
  pane.addEventListener('drop', (e) => {
    if (!_dragHasFiles(e)) return;
    e.preventDefault();
    hide();
    const files = e.dataTransfer && e.dataTransfer.files;
    if (files && files.length) {
      handleAttachmentFiles(files, 'main');
      const input = document.getElementById('chat-input');
      if (input) input.focus();
    }
  });

  // Guard the rest of the page: without this, dropping a file anywhere outside
  // the pane makes the browser open it and blow away the dashboard.
  window.addEventListener('dragover', (e) => {
    if (_dragHasFiles(e)) e.preventDefault();
  });
  window.addEventListener('drop', (e) => {
    if (_dragHasFiles(e) && !pane.contains(e.target)) e.preventDefault();
  });
}

// ── Resizable prompt box ───────────────────────────────────────────
// The handle above the main chat textarea lets the Captain drag the prompt
// area taller (to see a long message while typing) or shorter. The chosen
// height persists across reloads in localStorage. Dragging UP grows the box.
const _CHAT_INPUT_HEIGHT_KEY = 'data.chatInputHeight';
const _CHAT_INPUT_MIN_PX = 38;
function _chatInputMaxPx() {
  // Never let the box swallow the whole window — cap at 60% of viewport.
  return Math.max(120, Math.round(window.innerHeight * 0.6));
}
function _applyChatInputHeight(px) {
  return _clampChatInputHeight(px);
}
function _clampChatInputHeight(px) {
  return Math.min(_chatInputMaxPx(), Math.max(_CHAT_INPUT_MIN_PX, Math.round(px)));
}
// Wire a drag handle to a textarea so the Captain can resize the prompt box.
// Generic on purpose: the same function serves the main pane AND every spawned
// project pane. Each pane persists its own height under its own storage key,
// so resizing one window no longer depends on hardcoded main-pane element ids.
function _wireInputResizer(handle, ta, storageKey) {
  if (!handle || !ta) return;
  const applyH = (px) => { ta.style.height = _clampChatInputHeight(px) + 'px'; };

  // Restore a previously saved height.
  const saved = parseInt(localStorage.getItem(storageKey) || '', 10);
  if (!isNaN(saved)) applyH(saved);

  let startY = 0, startH = 0, dragging = false;
  const onMove = (e) => {
    if (!dragging) return;
    const y = (e.touches ? e.touches[0].clientY : e.clientY);
    // Handle is ABOVE the textarea, so dragging up (smaller Y) grows it.
    applyH(startH + (startY - y));
    e.preventDefault();
  };
  const onUp = () => {
    if (!dragging) return;
    dragging = false;
    handle.classList.remove('dragging');
    document.body.style.userSelect = '';
    window.removeEventListener('pointermove', onMove);
    window.removeEventListener('pointerup', onUp);
    localStorage.setItem(storageKey, String(parseInt(ta.style.height, 10) || _CHAT_INPUT_MIN_PX));
  };
  handle.addEventListener('pointerdown', (e) => {
    dragging = true;
    startY = e.clientY;
    startH = ta.getBoundingClientRect().height;
    handle.classList.add('dragging');
    document.body.style.userSelect = 'none';
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    e.preventDefault();
  });
  // Double-click the handle to reset to the default two-row height.
  handle.addEventListener('dblclick', () => {
    ta.style.height = '';
    localStorage.removeItem(storageKey);
  });
}
function initChatInputResizer() {
  _wireInputResizer(
    document.getElementById('chat-input-resizer'),
    document.getElementById('chat-input'),
    _CHAT_INPUT_HEIGHT_KEY
  );
}

// ══════════════════════════════════════════════════════════════════
// MAIN-CHAT DRAFT AUTO-SAVE — never lose a half-typed transmission
// ══════════════════════════════════════════════════════════════════
// A long prompt can vanish in an instant: an accidental Ctrl+R, a tab
// close, a laptop sleep that drops the tab, a crash mid-thought. Here we
// mirror the main chat textarea into localStorage as the Captain types
// (debounced) and restore it on the next load, so an unsent message
// survives a reload. Cleared the moment it is actually transmitted.
const _CHAT_DRAFT_KEY = 'data.chatDraft';
let _chatDraftTimer = null;
// Guard so restoring a draft (which fires no user keystroke) doesn't itself
// re-trigger a save, and so we can suppress the "restored" notice once the
// Captain starts editing.
let _chatDraftRestored = false;

function _saveChatDraft(value) {
  try {
    if (value && value.trim()) localStorage.setItem(_CHAT_DRAFT_KEY, value);
    else localStorage.removeItem(_CHAT_DRAFT_KEY);
  } catch (e) { /* storage full / disabled — best-effort only */ }
}

// Wipe the persisted draft. Called on a successful send and on explicit
// discard so a stale draft never reappears on the next reload.
function clearChatDraft() {
  _chatDraftRestored = false;
  if (_chatDraftTimer) { clearTimeout(_chatDraftTimer); _chatDraftTimer = null; }
  try { localStorage.removeItem(_CHAT_DRAFT_KEY); } catch (e) {}
  _hideDraftNotice();
}

function _hideDraftNotice() {
  const n = document.getElementById('draft-notice');
  if (n) n.hidden = true;
}

// Captain clicked DISCARD on the restored-draft banner: empty the box and
// forget the draft entirely.
function discardChatDraft() {
  const input = document.getElementById('chat-input');
  if (input) { input.value = ''; input.focus(); }
  clearChatDraft();
}

function initChatDraft() {
  const input = document.getElementById('chat-input');
  if (!input) return;

  // Restore a draft from a previous session — but only into an empty box, so
  // we never clobber text the Captain has already begun typing this load.
  try {
    const saved = localStorage.getItem(_CHAT_DRAFT_KEY);
    if (saved && !input.value) {
      input.value = saved;
      _chatDraftRestored = true;
      const notice = document.getElementById('draft-notice');
      if (notice) notice.hidden = false;
      // Park the cursor at the end so the Captain can keep typing.
      try { input.setSelectionRange(saved.length, saved.length); } catch (e) {}
    }
  } catch (e) { /* ignore */ }

  // Debounced mirror-to-storage on every edit. 400ms keeps writes cheap
  // during fast typing while still capturing the latest text well before a
  // reload could lose it.
  input.addEventListener('input', () => {
    if (_chatDraftRestored) { _chatDraftRestored = false; _hideDraftNotice(); }
    if (_chatDraftTimer) clearTimeout(_chatDraftTimer);
    _chatDraftTimer = setTimeout(() => _saveChatDraft(input.value), 400);
  });
}

// ══════════════════════════════════════════════════════════════════
// CAPTAIN SWITCHER — selects which Captain (user profile) is active
// ══════════════════════════════════════════════════════════════════
// Each Captain has private per-user state on the backend
// (COMPUTER_MEMORY.md, conversation_history.json, conversation_archive.jsonl,
// recall_index.db). Switching is a POST /user/switch which repoints the
// bridge's per-user file constants and reloads rolling histories. After
// switching, the dashboard clears the visible chat-window so the prior
// Captain's transcript is not displayed under the new identity.
let _captains = [];      // [{id, name, rank, accent}, …]
let _activeCaptain = ''; // uid string

async function bootCaptains() {
  try {
    const res = await fetch(`${API_BASE}/user/list`);
    if (!res.ok) return;
    const data = await res.json();
    _captains = Array.isArray(data.users) ? data.users : [];
    _activeCaptain = data.active || (_captains[0] && _captains[0].id) || '';
    window.RewardThemes?.setProfile(_activeCaptain);
    SidebarView.setProfile(_activeCaptain);
    AgentProfiles.clear();
    await AgentProfiles.load().catch(error => addLog(error.message));
    window.CrewDeckHost?.reset();
    loadMatrixViewPreference();
    // With a single unnamed Captain there is nothing worth showing, so the
    // pill stays hidden. Once a nickname or picture is set in Settings →
    // Account it becomes the identity chip, and clicking it goes back there.
    const wrap = document.getElementById('captain-switch-wrap');
    if (!wrap) return;
    const active = _captainById(_activeCaptain) || _captains[0];
    const named = active && ((active.name && active.name !== 'Captain') || active.avatar);
    if (_captains.length < 2 && !named) { wrap.hidden = true; return; }
    wrap.hidden = false;
    renderCaptainSwitcher();
  } catch (e) {
    console.warn('bootCaptains failed:', e);
  }
}

function _captainById(uid) { return _captains.find(c => c.id === uid); }
function _accentColor(c) {
  // Map a registry accent token to a CSS color. Extend here when new
  // accents are added to users.json.
  const palette = {
    orange:   '#ff9933',
    lavender: '#b794f6',
    blue:     '#5599ff',
    teal:     '#33ccaa',
    cyan:     '#33ddff',
    yellow:   '#ffcc33',
    green:    '#66cc66',
    pink:     '#ff66aa',
  };
  return palette[(c && c.accent) || 'orange'] || palette.orange;
}

function renderCaptainSwitcher() {
  const wrap   = document.getElementById('captain-switch-wrap');
  const btn    = document.getElementById('captain-switch-btn');
  const av     = document.getElementById('captain-avatar');
  const nameEl = document.getElementById('captain-name');
  const menu   = document.getElementById('captain-menu');
  if (!wrap || !btn || !av || !nameEl || !menu) return;

  const active = _captainById(_activeCaptain) || _captains[0];
  if (!active) return;
  const accent = _accentColor(active);
  wrap.style.setProperty('--captain-accent', accent);
  _paintCaptainAvatar(av, active);
  nameEl.textContent = (active.name || active.id).toUpperCase();
  const rankLine = wrap.querySelector('.captain-rank-line');
  if (rankLine) rankLine.textContent = (active.rank || '').toUpperCase() || 'ACCOUNT';
  btn.title = _captains.length > 1
    ? `Active Captain: ${[active.rank, active.name].filter(Boolean).join(' ')}. Click to switch.`
    : `${[active.rank, active.name].filter(Boolean).join(' ')} — click to open account settings.`;

  // Build dropdown — every Captain (active row highlighted, click is a no-op).
  menu.replaceChildren();
  _captains.forEach(c => {
    const item = document.createElement('button');
    item.className = 'captain-menu-item' + (c.id === _activeCaptain ? ' active' : '');
    item.style.setProperty('--row-accent', _accentColor(c));
    const rowAv = document.createElement('span');
    rowAv.className = 'captain-menu-av';
    _paintCaptainAvatar(rowAv, c);
    const rowName = document.createElement('span');
    rowName.textContent = c.name || c.id;
    const rowRank = document.createElement('span');
    rowRank.className = 'captain-menu-rank';
    rowRank.textContent = (c.rank || 'CAPTAIN').toUpperCase();
    item.append(rowAv, rowName, rowRank);
    item.addEventListener('click', () => switchCaptain(c.id));
    menu.appendChild(item);
  });
  const settings = document.createElement('button');
  settings.className = 'captain-menu-item captain-menu-settings';
  settings.textContent = '⚙  Account settings';
  settings.addEventListener('click', () => {
    menu.hidden = true;
    openSettingsTab('account');
  });
  menu.appendChild(settings);
}

// The bridge may require an auth header, which an <img src> cannot send, so
// the picture is fetched and swapped in as a blob. Initial = fallback.
function _paintCaptainAvatar(host, captain) {
  if (!host) return;
  host.replaceChildren();
  host.textContent = ((captain && captain.name) || '?').slice(0, 1).toUpperCase();
  if (!captain || !captain.avatar) return;
  fetch(`${API_BASE}${captain.avatar}`).then(async res => {
    if (!res.ok) return;
    const blob = await res.blob();
    if (!['image/png', 'image/jpeg'].includes(blob.type)) return;
    const obj = URL.createObjectURL(blob);
    const img = document.createElement('img');
    img.alt = '';
    img.addEventListener('load', () => { host.replaceChildren(img); URL.revokeObjectURL(obj); }, { once: true });
    img.addEventListener('error', () => URL.revokeObjectURL(obj), { once: true });
    img.src = obj;
  }).catch(() => { /* Fall back to the initial. */ });
}

function toggleCaptainMenu(ev) {
  if (ev) ev.stopPropagation();
  // A single-Captain install has nothing to switch between — the pill is an
  // identity chip, so it opens the account settings directly.
  if (_captains.length < 2) { openSettingsTab('account'); return; }
  const menu = document.getElementById('captain-menu');
  if (!menu) return;
  const willShow = menu.hidden;
  menu.hidden = !menu.hidden;
  if (willShow) {
    // Dismiss on next outside click.
    setTimeout(() => {
      const onDoc = (e) => {
        const btn = document.getElementById('captain-switch-btn');
        if (!menu.contains(e.target) && (!btn || !btn.contains(e.target))) {
          menu.hidden = true;
          document.removeEventListener('click', onDoc);
        }
      };
      document.addEventListener('click', onDoc);
    }, 0);
  }
}

async function switchCaptain(uid) {
  if (!uid || uid === _activeCaptain) {
    const menu = document.getElementById('captain-menu');
    if (menu) menu.hidden = true;
    return;
  }
  const target = _captainById(uid);
  if (!target) return;
  window.CrewDeckHost?.reset();
  window.ArcadeHost?.reset();
  try {
    const res = await fetch(`${API_BASE}/user/switch`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ user: uid }),
    });
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      addLog(`Captain switch failed: ${err.error || res.status}`);
      playDataSound('error');
      return;
    }
    const data = await res.json();
    _activeCaptain = data.active || uid;
    window.RewardThemes?.setProfile(_activeCaptain);
    window.ArcadeHost?.reset();
    SidebarView.setProfile(_activeCaptain);
    AgentProfiles.clear();
    await AgentProfiles.load().catch(error => addLog(error.message));
    window.CrewDeckHost?.reset();
    loadMatrixViewPreference();
    renderCaptainSwitcher();
    const menu = document.getElementById('captain-menu');
    if (menu) menu.hidden = true;

    // Wipe the visible main chat so the prior Captain's transcript is not
    // shown under the new identity. The backend has already swapped to the
    // incoming Captain's rolling history (used as model context, not for
    // DOM rendering). Announce the switch as a fresh COMPUTER greeting.
    const win = document.getElementById('chat-window');
    if (win) {
      win.innerHTML = '';
      // The name is Captain-supplied, so it must not reach the markdown
      // renderer. Strip the characters markdown reacts to and leave the rest
      // as plain text in the sentence.
      const who = [target.rank || 'Captain', target.name].join(' ').replace(/[*_`[\]()<>"&]/g, '').trim();
      appendMessage(
        'data',
        `Captain identity updated. Welcome aboard, ${who}. Your private memory and history are loaded. How may I assist you?`
      );
    }
    playDataSound('engage');
    addLog(`Active Captain → ${target.name}`);
  } catch (e) {
    console.warn('switchCaptain failed:', e);
    addLog(`Captain switch error: ${e.message || e}`);
    playDataSound('error');
  }
}

// ── Streaming per-sentence speech for the global comm channel ──────────────
// When a reply is armed for auto-speak (wake-word dictation), each sentence is
// sent to /tts the moment it completes and queued for playback — so the
// Computer starts speaking sentence one while the model is still generating
// the rest, instead of waiting for the whole reply to finish.
const _speakStream = { active: false, buf: '', queue: [], pumping: false, cancelled: false };

// Strip markdown so the Computer does not read out "asterisk", backticks, etc.
function _ttsClean(s) {
  return String(s || '')
    .replace(/```[\s\S]*?```/g, ' ')          // drop fenced code blocks
    .replace(/`([^`]*)`/g, '$1')              // inline code → bare text
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')  // [label](url) → label
    .replace(/[*_#>~]+/g, '')                 // bold / italic / heading / quote marks
    .replace(/\s+/g, ' ')
    .trim();
}

function _speakStreamBegin() {
  _speakStream.active = true;
  _speakStream.cancelled = false;
  _speakStream.buf = '';
  _speakStream.queue = [];
  clearTtsQueue();   // stop any prior playback before this reply starts
}

function _speakStreamFeed(token) {
  if (!_speakStream.active) return;
  _speakStream.buf += token;
  // Dispatch every complete sentence — punctuation followed by whitespace.
  const RE = /[.!?]+(?:["'’”)\]]+)?\s+/g;
  let lastEnd = 0, m;
  while ((m = RE.exec(_speakStream.buf))) {
    const sentence = _speakStream.buf.slice(lastEnd, m.index + m[0].length).trim();
    if (sentence) _speakStream.queue.push(sentence);
    lastEnd = m.index + m[0].length;
  }
  if (lastEnd) _speakStream.buf = _speakStream.buf.slice(lastEnd);
  _speakStreamPump();
}

function _speakStreamEnd() {
  if (!_speakStream.active) return;
  _speakStream.active = false;
  const tail = _speakStream.buf.trim();
  _speakStream.buf = '';
  if (tail) _speakStream.queue.push(tail);
  _speakStreamPump();
}

async function _speakStreamPump() {
  if (_speakStream.pumping) return;
  _speakStream.pumping = true;
  while (_speakStream.queue.length && !_speakStream.cancelled) {
    const sentence = _ttsClean(_speakStream.queue.shift());
    if (!sentence) continue;
    try {
      const res = await fetch(`${API_BASE}/tts`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: sentence, voice: MAIN_CHAT_CREW }),
      });
      const data = await res.json();
      if (data && data.audio_b64 && !_speakStream.cancelled) enqueueTtsChunk(data.audio_b64, data.audio_mime);
    } catch (e) {
      // One sentence failing must not abort the rest of the reply.
    }
  }
  _speakStream.pumping = false;
}

function stopTts() {
  if (_ttsAudio) { _ttsAudio.pause(); _ttsAudio = null; }
  if (_ttsBtn)   { _ttsBtn.textContent = '▶'; _ttsBtn.classList.remove('speaking'); _ttsBtn = null; }
}

// Surface a per-message voice-playback failure where the Captain will actually
// see it: a warning glyph on the play button (the reason as its tooltip) plus a
// plain, actionable line in the activity log. The most common cause on a fresh
// install is the optional voice stack (Kokoro / faster-whisper) not being
// present, or its native runtime (msvcp140.dll / onnxruntime) failing to load,
// so detect that and say so instead of dumping a raw error string.
function _ttsShowError(btn, rawMsg) {
  const notInstalled = /unavailable|not installed|no module|msvcp|onnxruntime|kokoro|whisper|import/i.test(rawMsg);
  const friendly = notInstalled
    ? 'Voice playback unavailable. The voice components are not installed on this machine.'
    : ('Voice playback failed. ' + rawMsg);
  addLog('TTS error: ' + friendly);
  if (btn) {
    btn.textContent = '⚠';
    btn.title = friendly;
    setTimeout(() => {
      if (btn.textContent === '⚠') { btn.textContent = '▶'; btn.title = 'Speak'; }
    }, 4000);
  }
}

async function toggleTts(btn, text) {
  // If this button is already playing, stop it
  if (_ttsBtn === btn) { stopTts(); return; }
  // Stop whatever was playing before
  stopTts();

  btn.textContent = '...';
  btn.disabled = true;

  try {
    const res  = await fetch(`${API_BASE}/tts`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text: _ttsClean(text), voice: MAIN_CHAT_CREW }),
    });
    // Parse defensively: a 500 from the voice stack returns JSON {error}, but a
    // failure further upstream can return a non-JSON body. Never let res.json()
    // throw a cryptic SyntaxError that masks the real reason.
    let data = {};
    try { data = await res.json(); }
    catch (_) { throw new Error(`voice server returned HTTP ${res.status} ${res.statusText || ''}`.trim()); }
    if (!res.ok || !data.audio_b64) throw new Error(data.error || `no audio (HTTP ${res.status})`);

    const bytes = Uint8Array.from(atob(data.audio_b64), c => c.charCodeAt(0));
    const mime  = data.audio_mime || 'audio/wav';
    const url   = URL.createObjectURL(new Blob([bytes], { type: mime }));
    const audio = new Audio(url);
    audio.playbackRate = PLAYBACK_RATE;

    // Route through a GainNode so we can amplify above 1.0 (audio.volume cap).
    try {
      const ctx = BRAIN.getAudioCtx();
      if (ctx) {
        if (ctx.state === 'suspended') ctx.resume();   // mobile: graph is muted while suspended
        const src  = ctx.createMediaElementSource(audio);
        const gain = ctx.createGain();
        gain.gain.value = TTS_GAIN;
        src.connect(gain).connect(ctx.destination);
      }
    } catch (_) { /* gain optional */ }

    _ttsAudio = audio;
    _ttsBtn   = btn;
    btn.textContent = '■';
    btn.classList.add('speaking');
    btn.disabled = false;

    audio.onended = () => { URL.revokeObjectURL(url); stopTts(); };
    audio.onerror = () => { URL.revokeObjectURL(url); stopTts(); };
    audio.play().catch(() => stopTts());
  } catch (e) {
    btn.disabled = false;
    _ttsShowError(btn, String((e && e.message) || e));
  }
}

// Returns true if the chat window is scrolled near its bottom (or has no
// scrollbar yet). Used to gate auto-scroll so the Captain does not get yanked
// back to the bottom while reading earlier messages. Threshold defaults to
// 120px which forgives small rendering jitter from images/markdown reflows.
function _isPinnedToBottom(winEl, threshold) {
  if (!winEl) return true;
  threshold = (typeof threshold === 'number') ? threshold : 120;
  const remaining = winEl.scrollHeight - winEl.scrollTop - winEl.clientHeight;
  return remaining <= threshold;
}

// ── Jump to latest ─────────────────────────────────────────────────
// A floating pill over the main chat that surfaces only when the Captain
// has scrolled up away from the newest message. While scrolled away, any
// fresh content (a new bubble or streaming tokens) lights a "new" dot so
// long replies don't silently pile up below the fold. Clicking (or scrolling
// back to the bottom) clears it. Uses a wider threshold than the auto-scroll
// gate so the pill only appears once the Captain has meaningfully scrolled up.
const _JUMP_LATEST_THRESHOLD = 160;
function _jumpLatestEls() {
  return {
    win: document.getElementById('chat-window'),
    btn: document.getElementById('jump-latest'),
  };
}
// Refresh the pill's visibility from the current scroll position. Pass
// hasNew=true when called because content just arrived, so we can flag it
// only in the case where the Captain isn't already at the bottom.
function _updateJumpLatest(hasNew) {
  const { win, btn } = _jumpLatestEls();
  if (!win || !btn) return;
  const pinned = _isPinnedToBottom(win, _JUMP_LATEST_THRESHOLD);
  if (pinned) {
    btn.classList.remove('visible', 'has-new');
    btn.hidden = true;
    return;
  }
  btn.hidden = false;
  // Force reflow so the entry transition runs the first time it un-hides.
  void btn.offsetWidth;
  btn.classList.add('visible');
  if (hasNew) btn.classList.add('has-new');
}
// Smoothly return to the newest message and clear the "new" flag.
function jumpToLatest() {
  const { win, btn } = _jumpLatestEls();
  if (!win) return;
  win.scrollTo({ top: win.scrollHeight, behavior: 'smooth' });
  if (btn) btn.classList.remove('has-new');
}
function initJumpLatest() {
  const { win } = _jumpLatestEls();
  if (!win) return;
  // Manual scroll toward the bottom should retire the pill immediately.
  win.addEventListener('scroll', () => _updateJumpLatest(false), { passive: true });
  _updateJumpLatest(false);
}

function appendMessage(role, text) {
  const win = document.getElementById('chat-window');
  const msg = document.createElement('div');
  msg.className = `chat-message ${role}`;

  const isData = role === 'data';
  const avatarLetter = isData ? _crewAvatar(MAIN_CHAT_CREW) : 'C';
  const senderLabel = isData ? _crewSender(MAIN_CHAT_CREW) : 'CAPTAIN';
  const ts = new Date().toLocaleTimeString('en-US', { hour12: false });

  msg.innerHTML = `
    <div class="avatar">${avatarLetter}</div>
    <div class="bubble">
      ${isData ? '<button class="tts-btn" title="Speak">▶</button>' : ''}
      <button class="copy-btn" title="Copy">⧉</button>
      <div class="sender">${senderLabel}</div>
      <div class="text md-content">${renderMarkdown(text)}</div>
      <div class="timestamp">${ts}</div>
    </div>
  `;

  if (isData) {
    msg.querySelector('.tts-btn').addEventListener('click', function() {
      toggleTts(this, text);
    });
  }

  msg.querySelector('.copy-btn').addEventListener('click', function() {
    navigator.clipboard.writeText(text).then(() => {
      this.textContent = '✓';
      this.classList.add('copied');
      setTimeout(() => { this.textContent = '⧉'; this.classList.remove('copied'); }, 1500);
    }).catch(() => {
      this.textContent = '!';
      setTimeout(() => { this.textContent = '⧉'; }, 1500);
    });
  });

  const wasPinned = _isPinnedToBottom(win);
  win.appendChild(msg);
  if (wasPinned) win.scrollTop = win.scrollHeight;
  else _updateJumpLatest(true);
  return msg;
}

function appendThinking() {
  const win = document.getElementById('chat-window');
  const msg = document.createElement('div');
  msg.className = 'chat-message data';
  msg.id = 'thinking-msg';
  msg.innerHTML = `
    <div class="avatar">${_crewAvatar(MAIN_CHAT_CREW)}</div>
    <div class="bubble">
      <div class="sender">${_crewSender(MAIN_CHAT_CREW)}</div>
      <div class="text thinking-dots" id="thinking-step">
        Processing<span>.</span><span>.</span><span>.</span>
      </div>
      <div class="thinking-detail" id="thinking-detail"></div>
    </div>
  `;
  const wasPinned = _isPinnedToBottom(win);
  win.appendChild(msg);
  if (wasPinned) win.scrollTop = win.scrollHeight;
}

function removeThinking() {
  const el = document.getElementById('thinking-msg');
  if (el) el.remove();
}

function setStatus(text) {
  // Status line was retired from the chat input area; keep a hook so existing
  // callers still work and surface the message in the activity log instead.
  const el = document.getElementById('input-status');
  if (el) el.textContent = text;
}

// Track which textarea should receive dictated text. Updated whenever the user
// focuses an input (main pane or any project pane).
let _activeInputId = 'chat-input';
// Which window the Captain last interacted with: null = main pane, otherwise
// a workspace id. Esc routes its abort/unsend to ONLY this window so action
// in one pane doesn't bleed into another pane's in-flight request.
let _lastActiveWsId = null;
function setActiveInput(id) {
  if (id) _activeInputId = id;
  // Infer the window from the input id: 'chat-input' = main pane,
  // 'pane-input-ws<N>' = workspace N.
  if (id === 'chat-input') {
    _lastActiveWsId = null;
  } else {
    const m = (id || '').match(/^pane-input-ws(\d+)$/);
    if (m) _lastActiveWsId = parseInt(m[1], 10);
  }
}

let _statusPoller = null;

function startStatusPolling() {
  _statusPoller = setInterval(async () => {
    try {
      const r = await fetch(`${API_BASE}/status`);
      if (!r.ok) return;
      const s = await r.json();
      const stepEl   = document.getElementById('thinking-step');
      const detailEl = document.getElementById('thinking-detail');
      if (!stepEl) return;
      if (s.step === 'thinking') {
        stepEl.innerHTML = `Processing<span>.</span><span>.</span><span>.</span>`;
        detailEl.textContent = s.detail || '';
      } else if (s.step === 'tool') {
        stepEl.innerHTML = ``;
        stepEl.textContent = '▸ ' + (s.detail || 'Working...');
        detailEl.textContent = '';
      } else if (s.step === 'responding') {
        stepEl.textContent = '◆ Composing response...';
        detailEl.textContent = '';
      }
    } catch { /* bridge busy — silently skip */ }
  }, 600);
}

function stopStatusPolling() {
  if (_statusPoller) { clearInterval(_statusPoller); _statusPoller = null; }
}

// ── Media attachments (image / PDF / text) ───────────────────────
// User picks files via the [+] button next to the dictate mic. Files are
// staged per-pane in _pendingAttachmentsByPane and shipped with the next
// /chat_stream (main) or /chat (project pane) POST. Server gates by
// provider — attachments only work with claude-api* (or claude-cli).
// Pane keys: 'main' for the main channel, `ws<id>` for project workspaces.
const _pendingAttachmentsByPane = new Map();   // key -> [{name, kind, media_type, size, data(base64)}]
function _getPendingForPane(paneKey) {
  let list = _pendingAttachmentsByPane.get(paneKey);
  if (!list) { list = []; _pendingAttachmentsByPane.set(paneKey, list); }
  return list;
}
function _trayIdForPane(paneKey) {
  return paneKey === 'main' ? 'attachment-tray' : `attachment-tray-${paneKey}`;
}
function _fileInputIdForPane(paneKey) {
  return paneKey === 'main' ? 'attach-file-input' : `attach-file-input-${paneKey}`;
}
const _ATTACH_MAX = {
  image: 5 * 1024 * 1024,
  pdf:   32 * 1024 * 1024,
  text:  1 * 1024 * 1024,
  audio: 25 * 1024 * 1024,
};

function _classifyFile(file) {
  const t = file.type || '';
  const name = (file.name || '').toLowerCase();
  if (t.startsWith('image/')) {
    // Anthropic accepts jpeg, png, gif, webp.
    if (['image/jpeg','image/png','image/gif','image/webp'].includes(t)) return 'image';
    return null;
  }
  if (t === 'application/pdf' || name.endsWith('.pdf')) return 'pdf';
  // Audio — Whisper transcribes server-side, then result is folded into the prompt.
  const audioExts = ['.mp3','.m4a','.m4r','.wav','.ogg','.webm','.aac','.flac','.opus'];
  if (t.startsWith('audio/') || audioExts.some(e => name.endsWith(e))) return 'audio';
  // Text-ish — anything with text/* MIME OR a known code/text extension.
  const textExts = ['.md','.markdown','.txt','.py','.js','.ts','.jsx','.tsx','.json',
                    '.yaml','.yml','.toml','.html','.css','.sh','.bat','.ps1','.csv','.log'];
  if (t.startsWith('text/') || textExts.some(e => name.endsWith(e))) return 'text';
  return null;
}

function _readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      // FileReader gives "data:<mime>;base64,<data>" — strip the prefix.
      const res = reader.result || '';
      const comma = res.indexOf(',');
      resolve(comma >= 0 ? res.slice(comma + 1) : res);
    };
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

async function handleAttachmentFiles(fileList, paneKey) {
  if (!fileList || !fileList.length) return;
  paneKey = paneKey || 'main';
  // Snapshot into a real array NOW, before the first `await` below. The input's
  // onchange clears the field (this.value='') synchronously right after calling
  // us, and a FileList is a *live* view of input.files — so once we suspend on
  // the first await, the live list empties and only file #1 survives the loop.
  // Array.from copies the File references out, decoupling us from the input.
  const files = Array.from(fileList);
  const bucket = _getPendingForPane(paneKey);
  for (const file of files) {
    const kind = _classifyFile(file);
    if (!kind) {
      addLog(`Skipped ${file.name} — unsupported file type`);
      continue;
    }
    if (file.size > _ATTACH_MAX[kind]) {
      addLog(`Skipped ${file.name} — exceeds ${Math.round(_ATTACH_MAX[kind]/1024/1024)} MB limit for ${kind}`);
      continue;
    }
    try {
      const data = await _readFileAsBase64(file);
      bucket.push({
        name: file.name,
        kind,
        media_type: file.type || (kind === 'pdf' ? 'application/pdf' : 'text/plain'),
        size: file.size,
        data,
      });
    } catch (e) {
      addLog(`Could not read ${file.name}: ${e.message || e}`);
    }
  }
  _renderAttachmentTray(paneKey);
}

function _removePendingAttachment(idx, paneKey) {
  paneKey = paneKey || 'main';
  const bucket = _getPendingForPane(paneKey);
  if (idx >= 0 && idx < bucket.length) {
    bucket.splice(idx, 1);
    _renderAttachmentTray(paneKey);
  }
}

function _renderAttachmentTray(paneKey) {
  paneKey = paneKey || 'main';
  const tray = document.getElementById(_trayIdForPane(paneKey));
  if (!tray) return;
  const bucket = _getPendingForPane(paneKey);
  if (bucket.length === 0) {
    tray.hidden = true;
    tray.innerHTML = '';
    return;
  }
  tray.hidden = false;
  tray.innerHTML = bucket.map((a, i) => {
    const icon = a.kind === 'image' ? '🖼' :
                 a.kind === 'pdf'   ? '📄' :
                 a.kind === 'audio' ? '🎤' : '📝';
    const sizeKb = (a.size / 1024).toFixed(0);
    const safeName = a.name.replace(/[<>&"]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;','"':'&quot;'}[c]));
    return `
      <div class="attachment-chip" data-kind="${a.kind}" title="${safeName} (${sizeKb} KB)">
        <span class="attachment-chip-icon">${icon}</span>
        <span class="attachment-chip-name">${safeName}</span>
        <span class="attachment-chip-size">${sizeKb} KB</span>
        <button type="button" class="attachment-chip-remove" onclick="_removePendingAttachment(${i}, '${paneKey}')" aria-label="Remove ${safeName}">✕</button>
      </div>`;
  }).join('');
}

// A reply can still be running in a window on the bridge after this page
// stopped listening to it (most often after the computer slept). Starting a new
// turn there would kill it, so the bridge answers 409 instead of starting one.
// Ask the user: OK resends with replace:true, Cancel returns null (nothing sent).
const _KEPT_RUNNING_NOTE = 'Not sent: the earlier reply in this window is still running. '
  + 'Your message is back in the box. Send it again once that reply is done, '
  + 'or send it now and choose to stop the running reply.';

async function _postChatStream(payload, signal, onResend) {
  const post = (body) => fetch(`${API_BASE}/chat_stream`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    signal,
    body: JSON.stringify(body),
  });
  const res = await post(payload);
  if (res.status !== 409) return res;
  let info = {};
  try { info = await res.clone().json(); } catch {}
  if (!info || !info.busy) return res;
  const q = Math.max(0, Number(info.quiet_secs) || 0);
  const ago = q < 60 ? `${q} seconds ago` : `${Math.round(q / 60)} min ago`;
  const stop = confirm(
    `A reply is still running in this window (last output ${ago}).\n\n`
    + `OK: stop that reply and send your new message.\n`
    + `Cancel: let it keep running. Your message goes back in the box, unsent.`);
  if (!stop) return null;
  if (onResend) onResend();   // the dialog may have outlasted the idle watchdog
  return post({ ...payload, replace: true });
}

async function sendMessage() {
  const input = document.getElementById('chat-input');
  const text = input.value.trim();
  const mainBucket = _getPendingForPane('main');
  // Dashboard slash commands (/new, /model, /effort, /help... see
  // slash_commands.js). They act on the dashboard and never reach the AI, and
  // run even while a reply is streaming so /stop works.
  if (text && globalThis.DashSlash?.handles(text)) {
    input.value = '';
    clearChatDraft();
    globalThis.DashSlash.run({ main: true }, text);
    return;
  }
  // Allow sending with only attachments (no text) — like ChatGPT/Gemini.
  if (!text && mainBucket.length === 0) return;

  _mainChatUsed = true;

  // In-chat console: sign-in/setup commands (`claude login`, `!codex status`,
  // `/login`), or input for a sign-in command that is waiting on the Captain.
  if (text && mainBucket.length === 0) {
    input.value = '';
    if (await _consoleIntercept(_mainConsoleCtx(), text)) { clearChatDraft(); return; }
  }

  // Snapshot + clear the staged attachments now so a fast second submit
  // can't double-send them.
  const attachments = mainBucket.splice(0);
  _renderAttachmentTray('main');

  input.value = '';
  clearChatDraft();        // transmitted — the saved draft is no longer needed
  _lastActiveWsId = null;  // sending into main pane = main pane is last-active

  // Bubble preview — show the text plus a small list of attached files.
  let bubbleText = text;
  if (attachments.length) {
    const list = attachments.map(a => `📎 ${a.name}`).join('\n');
    bubbleText = text ? `${text}\n\n${list}` : list;
  }
  const bubble = appendMessage('user', bubbleText);
  addLog(`Captain: ${(text || `[${attachments.length} attachment(s)]`).substring(0, 30)}...`);

  if (isThinking) {
    _messageQueue.push({ text, bubble, attachments });
    _updateQueueBadge();
    addLog(`Queued (#${_messageQueue.length}) — will send when Data finishes`);
    return;
  }

  _inFlightUserBubble = bubble;
  _dispatchChatMessage(text, attachments);
}

async function _dispatchChatMessage(text, attachments) {
  attachments = attachments || [];
  playDataSound('transmit');
  // Speak this reply sentence-by-sentence in the Computer voice if the
  // wake-word dictation path armed it. Captured + cleared here so it can
  // never leak onto a later turn.
  const speakReply = _autoSpeakNextReply;
  _autoSpeakNextReply = false;
  isThinking = true;
  globalThis.PaneStatus?.start('main');
  _abortController = new AbortController();
  // Keep the send button visible while thinking — relabel it QUEUE so the
  // Captain can stack follow-ups (Enter or click) mid-turn instead of only
  // seeing ABORT. sendMessage() already routes these into _messageQueue.
  const _sendBtn = document.getElementById('send-btn');
  _sendBtn.textContent = 'QUEUE';
  _sendBtn.title = 'Send a follow-up now — it queues and fires when Data finishes';
  _sendBtn.classList.add('queue-mode');
  document.getElementById('stop-btn').style.display = '';
  setStatus('TRANSMITTING...');

  const chatWin = document.getElementById('chat-window');
  const thoughtEl = _createThoughtStream(chatWin);
  let streamMsg = null;
  let streamEnded = false;   // set true when the `done` (or `error`) SSE event arrives
  let serverError = '';      // text from an `error` event, if any
  let loginInfo = null;      // `needs_login` payload when the CLI is signed out
  let caughtError = '';      // fetch/stream exception text, for the status badge
  let keptRunning = false;   // the user declined to replace a reply still running here

  // IDLE WATCHDOG (heartbeat-driven) — mirrors the project-pane path. A healthy
  // stream is NEVER silent: tokens, thinking lines, and a `: keepalive` SSE
  // comment every 8s keep bytes flowing. So we don't cap total elapsed time; we
  // cap silence. If no bytes arrive for IDLE_LIMIT_MS the tunnel or worker has
  // stalled (slow-link buffering, TCP drop, child crash) — abort so the UI can
  // recover instead of hanging on "Processing" forever. Reset on every read.
  let watchdogFired = false;
  const IDLE_LIMIT_MS = 90 * 1000;
  let idleTimer = null;
  const resetIdle = () => {
    if (idleTimer) clearTimeout(idleTimer);
    idleTimer = setTimeout(() => {
      watchdogFired = true;
      try { _abortController?.abort(); } catch {}
    }, IDLE_LIMIT_MS);
  };

  try {
    resetIdle();
    // Honor the main pane's per-window provider override if a project is
    // active; otherwise fall through to the global ACTIVE_PROVIDER.
    const mainWs = [..._workspaces.values()].find(w => w.isMain);
    const res = await _postChatStream({
        message:      text,
        project_path: mainWs?.path || '',
        pane_id:      _paneId('main'),
        provider:     mainWs?.provider || '',
        // Reasoning effort: the main pane's own level when a project is
        // loaded, otherwise the bridge-wide default already stored server-side.
        effort:       mainWs ? (mainWs.effort || '') : (_lastKnownActiveEffort || ''),
        // Per-window response-style dial (length + technical depth).
        ..._paneStyleWire('main'),
        ..._takeRedoWire('main'),   // Try a stronger model
        crew:         MAIN_CHAT_CREW,
        attachments:  attachments,
        ..._buildPaneRoster('main'),   // open_panes + self_pane for inter-pane comms
      }, _abortController.signal, resetIdle);
    if (!res) {
      const e = new Error(_KEPT_RUNNING_NOTE);
      e.keptRunning = true;
      throw e;
    }

    // Server returns 400 with {"error": "..."} when attachments are sent to
    // a non-multimodal provider, or when a file is too large. Surface that
    // clearly instead of pretending the message was sent.
    if (res.status === 400) {
      let errMsg = `HTTP 400`;
      try { const j = await res.json(); if (j && j.error) errMsg = j.error; } catch (_) {}
      throw new Error(errMsg);
    }
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      resetIdle();   // ← heartbeat: any byte (incl. `: keepalive`) = stream still alive
      buffer += decoder.decode(value, { stream: true });

      // SSE events are separated by \n\n
      const events = buffer.split('\n\n');
      buffer = events.pop();

      for (const eventStr of events) {
        if (!eventStr.trim()) continue;
        let evType = 'message', evData = '';
        for (const line of eventStr.split('\n')) {
          if (line.startsWith('event: ')) evType = line.slice(7).trim();
          else if (line.startsWith('data: '))  evData = line.slice(6).trim();
        }
        if (!evData) continue;
        try {
          const payload = JSON.parse(evData);
          if (evType === 'thinking') {
            _addThoughtLine(thoughtEl, payload.text);
          } else if (evType === 'token') {
            if (!streamMsg) {
              thoughtEl.classList.add('done');
              streamMsg = _startStreamBubble(chatWin);
              if (speakReply) _speakStreamBegin();
            }
            _appendStreamToken(streamMsg, payload.text);
            if (speakReply) _speakStreamFeed(payload.text);
          } else if (evType === 'route') {
            try { _streamRoute = JSON.parse(payload.text); } catch { _streamRoute = null; }
            _noteAutoEffort('main', _streamRoute);
          } else if (evType === 'escalate') {
            let info = null;
            try { info = JSON.parse(payload.text); } catch { info = null; }
            if (streamMsg) {
              _finalizeStreamBubble(streamMsg);
              _markFirstTry(streamMsg, info);
              streamMsg = null;
            }
            _streamMeta = null;
            thoughtEl.classList.remove('done');
            _addThoughtLine(thoughtEl, (info && info.text) || 'Trying again with a stronger model');
          } else if (evType === 'meta') {
            try { _streamMeta = JSON.parse(payload.text); } catch { _streamMeta = null; }
          } else if (evType === 'needs_login') {
            try { loginInfo = JSON.parse(payload.text); } catch { loginInfo = null; }
          } else if (evType === 'error') {
            // Server surfaced a hard error mid-stream. Capture it, end the loop.
            serverError = payload.text || 'Unknown error';
            streamEnded = true;
          } else if (evType === 'done') {
            streamEnded = true;
            clearInterval(_streamTimerInterval); _streamTimerInterval = null;
            if (speakReply) _speakStreamEnd();
            const elapsed = ((Date.now() - _streamStartTime) / 1000).toFixed(1);
            if (streamMsg) _finalizeStreamBubble(streamMsg);
            if (streamMsg) _attachUsageTag(streamMsg, _streamMeta);
            if (streamMsg) _attachRouteBadge(streamMsg, _streamRoute,
              { pane: 'main', text, hasFiles: attachments.length > 0 });
            const timerEl = thoughtEl.querySelector('.thought-timer');
            if (timerEl) {
              const fmt = n => n >= 1000 ? (n / 1000).toFixed(1) + 'k' : String(n);
              const hasTokens = _streamMeta &&
                (_streamMeta.input_tokens > 0 || _streamMeta.output_tokens > 0);
              // Fold token stats into the timer chip so the reasoning trail
              // below stays intact and readable while it lingers.
              timerEl.textContent = hasTokens
                ? `${elapsed}s · ${fmt(_streamMeta.input_tokens)}↓ ${fmt(_streamMeta.output_tokens)}↑`
                : `${elapsed}s`;
            }
            // Dim the trail and keep it visible for 2s so the Captain can see
            // what Data did, then clear it.
            thoughtEl.classList.add('done');
            setTimeout(() => thoughtEl.remove(), 2000);
            playDataSound('receive');
            addLog('Data responded');
          }
        } catch { /* ignore malformed SSE lines */ }
      }
      // Don't wait for the HTTP body to physically close — through the
      // cloudflared tunnel on a slow link that close can be buffered or lost,
      // leaving the loop blocked on reader.read() forever (the 8s keepalive
      // keeps the socket alive so it never errors out). Break as soon as we've
      // seen `done`/`error`, and cancel the reader to release the connection.
      if (streamEnded) { reader.cancel().catch(() => {}); break; }
    }

    // An `error` event ends the stream with no bubble — surface it plainly.
    if (serverError && !streamMsg) {
      clearInterval(_streamTimerInterval); _streamTimerInterval = null;
      thoughtEl.remove();   // don't strand the thought card when no reply followed
      _attachRegenButton(appendMessage('data', `⚠ ${serverError}`), text, attachments);
      setStatus('STREAM ERROR');
      addLog(`Stream error: ${serverError}`);
    }
    if (loginInfo) _renderLoginNeededCard(_mainConsoleCtx(), loginInfo);

  } catch (e) {
    keptRunning = !!(e && e.keptRunning);
    caughtError = keptRunning ? '' : ((e && e.message) || String(e || 'request failed'));
    clearInterval(_streamTimerInterval); _streamTimerInterval = null;
    if (speakReply) _speakStreamEnd();
    thoughtEl.remove();
    if (keptRunning) {
      // The user chose to let the running reply finish: nothing was sent.
      appendMessage('data', _KEPT_RUNNING_NOTE);
      const inp = document.getElementById('chat-input');
      if (inp && !inp.value.trim()) inp.value = text;
      addLog('Not sent: a reply is still running in the main window');
    } else if (streamMsg) {
      // Partial reply already on screen — keep what arrived rather than discard.
      _finalizeStreamBubble(streamMsg);
      if (watchdogFired) {
        setStatus('STREAM STALLED');
        addLog(`Stream went silent for ${IDLE_LIMIT_MS / 1000}s — aborted by watchdog (partial reply kept; reload to see full saved reply)`);
      }
    } else if (watchdogFired) {
      // No bytes for IDLE_LIMIT_MS — tunnel/worker stalled. The reply is saved
      // to conversation_history.json before `done` is sent, so Data retains the
      // context even though this window can't repaint it (no history rehydrate).
      _attachRegenButton(appendMessage('data', `⏱ The connection went silent for ${IDLE_LIMIT_MS / 1000}s and was aborted, Captain. The reply likely completed server-side — I've kept it in memory, so just continue the conversation (the exact text is in conversation_history.json if you need it).`), text, attachments);
      setStatus('STREAM STALLED');
      addLog('Stream went silent — aborted by idle watchdog');
    } else {
      _attachRegenButton(appendMessage('data', offlineResponse(text)), text, attachments);
      setStatus('BRIDGE OFFLINE — LOCAL MODE');
      addLog('Bridge server not connected');
    }
  } finally {
    if (idleTimer) clearTimeout(idleTimer);
  }

  isThinking = false;
  _abortController = null;
  _inFlightUserBubble = null;
  // Status badge. A queued follow-up keeps the window WORKING, since the next
  // dispatch starts right away.
  if (keptRunning) {
    globalThis.PaneStatus?.stopped('main');
  } else if (!_messageQueue.length) {
    const psError = watchdogFired ? 'The connection went silent and was aborted'
      : serverError ? serverError
      : caughtError ? (streamMsg ? `Interrupted: ${caughtError}` : 'No reply arrived (bridge offline or request failed)')
      : (!streamMsg && !loginInfo) ? 'The reply ended with no text'
      : '';
    globalThis.PaneStatus?.finish('main',
      loginInfo ? { needs: 'The model is signed out. Sign in to continue.' }
      : psError ? { error: psError }
      : { text: _streamAccum || '' });
  }
  const _sendBtnDone = document.getElementById('send-btn');
  _sendBtnDone.textContent = 'TRANSMIT';
  _sendBtnDone.title = '';
  _sendBtnDone.classList.remove('queue-mode');
  _sendBtnDone.style.display = '';
  document.getElementById('stop-btn').style.display = 'none';
  setStatus('AWAITING INPUT');
  fetchVitals();

  // Drain one queued message — re-enter via setTimeout so this stack unwinds
  // and the DOM finishes painting before the next request takes over.
  // Wrap the queued text with a context hint so Data knows it arrived while
  // he was still responding to the previous turn and can decide whether to
  // fold it into the next reply or change the plan.
  if (_messageQueue.length) {
    const next = _messageQueue.shift();
    _updateQueueBadge();
    addLog(`Dispatching queued message (${_messageQueue.length} remaining)`);
    const wrapped =
      "[QUEUED FOLLOW-UP — the Captain sent this while you were still " +
      "responding to the previous turn. If it changes the plan, fold it " +
      "into your reply; otherwise address it directly now.]\n\n" + next.text;
    _inFlightUserBubble = next.bubble;
    setTimeout(() => _dispatchChatMessage(wrapped, next.attachments || []), 50);
  }
}

// ── Streaming thought stream + bubble helpers ─────────────

function _activeMainProviderLabel() {
  // Best-effort label for the model about to answer the main pane, so the
  // thought stream can open with something concrete instead of a blank line.
  const mainWs = [..._workspaces.values()].find(w => w.isMain);
  const id = mainWs?.provider || _lastKnownActiveProvider;
  const p = (_providersCache || []).find(x => x.id === id);
  return (p && p.label) ? p.label : 'the main computer core';
}

function _createThoughtStream(winEl) {
  playDataSound('processing');
  _streamStartTime = Date.now();
  _streamMeta = null;
  _streamRoute = null;
  const el = document.createElement('div');
  el.className = 'thought-stream';
  el.innerHTML =
    '<div class="thought-stream-top">' +
      '<div class="thought-stream-header">NEURAL INNER MONOLOGUE</div>' +
      '<span class="thought-timer">0.0s</span>' +
    '</div>' +
    '<div class="thought-lines"></div>';
  // Seed line — the stream is never blank, even before the first SSE event,
  // and a fast text-only reply (no `thinking` events) still shows context.
  _addThoughtLine(el, `*Engaging ${_activeMainProviderLabel()}…*`);
  const wasPinned = _isPinnedToBottom(winEl);
  winEl.appendChild(el);
  if (wasPinned) winEl.scrollTop = winEl.scrollHeight;
  const timerEl = el.querySelector('.thought-timer');
  _streamTimerInterval = setInterval(() => {
    timerEl.textContent = ((Date.now() - _streamStartTime) / 1000).toFixed(1) + 's';
  }, 100);
  return el;
}

// Rolling log of what Data is doing — each `thinking` event APPENDS a step
// (mode banner, tool call, tool result, reasoning preview) rather than
// overwriting, capped to the last N so a long agentic turn stays compact.
const _THOUGHT_MAX_LINES = 6;
function _addThoughtLine(thoughtEl, text) {
  const container = thoughtEl.querySelector('.thought-lines') || thoughtEl;
  const win = thoughtEl.closest('.chat-window');
  const wasPinned = win ? _isPinnedToBottom(win) : false;
  const line = document.createElement('div');
  line.className = 'thought-line' + (
    text.startsWith('  →') ? ' tool-result' :
    text.startsWith('*')   ? ' status' : ' tool-call'
  );
  line.textContent = text;
  container.appendChild(line);
  while (container.children.length > _THOUGHT_MAX_LINES) {
    container.removeChild(container.firstChild);
  }
  if (win && wasPinned) win.scrollTop = win.scrollHeight;
}

let _streamAccum = '';
let _streamStartTime = 0;
let _streamTimerInterval = null;
let _streamMeta = null;
let _streamRoute = null;

function _startStreamBubble(winEl) {
  _streamAccum = '';
  const ts = new Date().toLocaleTimeString('en-US', { hour12: false });
  const msg = document.createElement('div');
  msg.className = 'chat-message data';
  msg.innerHTML = `
    <div class="avatar">${_crewAvatar(MAIN_CHAT_CREW)}</div>
    <div class="bubble">
      <div class="sender">${_crewSender(MAIN_CHAT_CREW)}</div>
      <div class="text streaming"></div>
      <div class="timestamp">${ts}</div>
    </div>
  `;
  const wasPinned = _isPinnedToBottom(winEl);
  winEl.appendChild(msg);
  if (wasPinned) winEl.scrollTop = winEl.scrollHeight;
  return msg;
}

function _appendStreamToken(streamMsg, token) {
  _streamAccum += token;
  const textEl = streamMsg.querySelector('.text');
  const win = streamMsg.closest('.chat-window');
  // Capture pin-state BEFORE mutating textContent so growing content doesn't
  // spuriously flip us out of "pinned" each token.
  const wasPinned = _isPinnedToBottom(win);
  if (textEl) textEl.textContent = _streamAccum;
  if (win && wasPinned) win.scrollTop = win.scrollHeight;
  else if (win === document.getElementById('chat-window')) _updateJumpLatest(true);
}

// ── Per-reply usage tag ──────────────────────────────────
// The bridge ends every CLI turn with a `meta` event carrying the real token
// counts and model(s) for that reply. This turns it into a small persistent
// line under the reply, e.g. "Opus 5.5 · 12.4k new · 98k cached · $0.21 API
// value". "API value" is the pay-per-token list price of the same reply: a
// subscription is not charged it, but it weights cache reads, output and each
// model by price, so it is the fairest gauge of how much of the usage window
// a reply used. Older bridges send only input/output; the tag still works.
function _shortModelName(id) {
  const m = /claude-(opus|sonnet|haiku|fable)-(\d+)(?:-(\d{1,2}))?(?!\d)/i.exec(id || '');
  if (m) return m[1][0].toUpperCase() + m[1].slice(1).toLowerCase() + ' ' + m[2] + (m[3] ? '.' + m[3] : '');
  return String(id || '').replace(/^claude-/, '');
}

function _fmtTokens(n) {
  n = Number(n) || 0;
  if (n >= 1e6) return (n / 1e6).toFixed(1).replace(/\.0$/, '') + 'M';
  if (n >= 1000) return (n / 1000).toFixed(n >= 1e5 ? 0 : 1).replace(/\.0$/, '') + 'k';
  return String(n);
}

function _fmtUsd(c) {
  c = Number(c) || 0;
  return '$' + (c > 0 && c < 0.01 ? c.toFixed(3) : c.toFixed(2));
}

// ── Auto model choice (spec Tasks A8, A9) ──────────────────────────────────
// _autoAvailable: the bridge has the router. _autoMode: the main chat (with no
// project loaded) lets Auto pick the model. Panes opt in with provider 'auto'.
let _autoAvailable = false;
let _autoMode = false;
let _autoEffortOn = true;   // router setting "Pick the effort level for each request"

async function _loadAutoMode() {
  try {
    const res = await fetch(`${API_BASE}/router/settings`);
    if (!res.ok) { _autoAvailable = false; _autoMode = false; return; }
    const data = await res.json();
    _autoAvailable = true;
    _autoMode = data?.settings?.mode === 'auto';
    _autoEffortOn = data?.settings?.auto_effort !== false;
  } catch { _autoAvailable = false; }
}

// Auto picks the effort only while the chat's own effort is blank ("AUTO").
// A level saved before Auto existed would silently block that, so turning
// Auto on clears the main chat's saved level. A level chosen afterwards sticks.
async function _clearGlobalEffortForAuto() {
  if (!_lastKnownActiveEffort) return;
  try {
    const res = await fetch(`${API_BASE}/effort`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ effort: '' }),
    });
    const data = await res.json();
    if (data.error) { addLog(`Effort reset failed: ${data.error}`); return; }
    _lastKnownActiveEffort = data.active || '';
    addLog('Reasoning effort → auto (Auto picks it per request)');
  } catch (e) {
    addLog(`Effort reset error: ${e.message || e}`);
  }
  _populateMainEffortSelect();
}

async function _setAutoMode(on) {
  try {
    const res = await fetch(`${API_BASE}/router/settings`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode: on ? 'auto' : 'manual' }),
    });
    const data = await res.json();
    if (data.error) { addLog(`Auto switch failed: ${data.error}`); return false; }
    _autoMode = data?.settings?.mode === 'auto';
    addLog(_autoMode ? 'Auto model choice on' : 'Auto model choice off');
    return true;
  } catch (e) {
    addLog(`Auto switch error: ${e.message || e}`);
    return false;
  }
}

function _escOpt(s) {
  return String(s ?? '').replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
}

function _providerOptionsHTML(opts, selected) {
  const rest = opts.filter(p => p.id !== 'auto').map(p => {
    const off = p.available === false;
    return `<option value="${_escOpt(p.id)}"${off ? ' disabled' : ''}${p.id === selected ? ' selected' : ''}>`
      + `${_escOpt(p.label)}${off ? ' (n/a)' : ''}</option>`;
  }).join('');
  if (!_autoAvailable) return rest;
  return `<option value="auto"${selected === 'auto' ? ' selected' : ''}>Auto (picks the model for you)</option>`
    + `<optgroup label="Choose a model yourself">${rest}</optgroup>`;
}

// A real provider id for features that need one (console, effort list).
function _realProvider(pid) {
  return (pid && pid !== 'auto') ? pid : (_lastKnownActiveProvider || '');
}

const _EFFORT_WORDS = { low: 'Low', medium: 'Medium', high: 'High', xhigh: 'Extra high', max: 'Max', ultra: 'Ultra' };

// The level Auto picked for each chat's latest request, shown in that chat's
// Effort dropdown as "EFFORT: AUTO · HIGH". Keyed 'main' or the workspace id.
const _autoEffortPick = new Map();
function _noteAutoEffort(paneKey, route) {
  if (!route) return;
  if (route.effort_auto && route.effort) _autoEffortPick.set(paneKey, route.effort);
  else _autoEffortPick.delete(paneKey);
  if (paneKey === 'main') _populateMainEffortSelect();
  else _populateWindowEffortSelect(paneKey);
}

// Auto retry: a lighter model's first try was unsure, needed to act, or
// failed, so the bridge is rerunning the turn one tier up in the same stream.
// The first try stays on screen, dimmed, like "Try a stronger model".
function _markFirstTry(msgEl, info) {
  if (!msgEl) return;
  msgEl.classList.add('route-superseded');
  const bubble = msgEl.querySelector('.bubble');
  if (!bubble || bubble.querySelector('.route-redo-note')) return;
  const note = document.createElement('span');
  note.className = 'route-redo-note';
  note.textContent = `First try, ${String((info && info.from_tier_name) || 'fast').toLowerCase()} model`;
  bubble.appendChild(note);
}

function _attachRouteBadge(msgEl, route, redoCtx) {
  if (!msgEl || !route || !route.tier_name) return;
  const bubble = msgEl.querySelector('.bubble');
  if (!bubble || bubble.querySelector('.route-badge')) return;
  const b = document.createElement('div');
  b.className = `route-badge route-${route.tier || 'top'}`;
  b.textContent = `AUTO · ${String(route.tier_name).toUpperCase()}`
    + (route.reason_label ? ` · ${route.reason_label}` : '');
  const tip = [];
  if (route.reason_text) tip.push(route.reason_text);
  if (route.model_label) tip.push(`Answered by: ${route.model_label}`);
  if (route.effort) tip.push(`Effort: ${_EFFORT_WORDS[route.effort] || route.effort}`
    + (route.effort_auto ? ', picked by Auto for this request' : ', your setting'));
  if (route.read_only) tip.push('This answer could read and search but not change anything. '
    + 'If you need it to act, ask again and say "use the strongest model".');
  b.title = tip.join('\n');
  const tag = bubble.querySelector('.usage-tag');
  const ts = bubble.querySelector('.timestamp');
  if (tag) tag.insertAdjacentElement('beforebegin', b);
  else if (ts) ts.insertAdjacentElement('afterend', b);
  else bubble.appendChild(b);
  _attachRedoLink(b, msgEl, route, redoCtx);
}

// "Try a stronger model" under an Auto reply below the strongest tier.
// Resends the same question one tier up; the bridge drops the earlier
// question and answer from this pane's history before rerunning, and the
// earlier answer stays on screen, dimmed.
const _redoPending = new Map();   // pane ('main' or wsId) -> {min_tier, redo_of}
const _NEXT_TIER = { light: 'mid', mid: 'top' };

function _takeRedoWire(pane) {
  const r = _redoPending.get(pane);
  if (!r) return {};
  _redoPending.delete(pane);
  return r;
}

function _attachRedoLink(badge, msgEl, route, ctx) {
  const next = _NEXT_TIER[route && route.tier];
  if (!badge || !next || !ctx || !ctx.text || ctx.hasFiles) return;
  const btn = document.createElement('button');
  btn.type = 'button';
  btn.className = 'route-redo';
  btn.textContent = 'Try a stronger model';
  btn.title = 'Ask the same question again with a stronger model. This answer stays here, dimmed.';
  btn.addEventListener('click', () => _redoStronger(msgEl, route, ctx, next, btn));
  badge.insertAdjacentElement('afterend', btn);
}

function _redoNotice(btn, msg) {
  const label = 'Try a stronger model';
  btn.textContent = msg;
  setTimeout(() => { if (btn.isConnected) btn.textContent = label; }, 3000);
}

function _redoStronger(msgEl, route, ctx, nextTier, btn) {
  const isMain = ctx.pane === 'main';
  const ws = isMain ? null : _workspaces.get(ctx.pane);
  if (!isMain && !ws) return;
  if (isMain ? isThinking : ws.isThinking) { _redoNotice(btn, 'Wait for the reply to finish'); return; }
  const input = isMain ? document.getElementById('chat-input')
                       : document.getElementById(`pane-input-ws${ctx.pane}`);
  if (!input) return;
  const bucketKey = isMain ? 'main' : `ws${ctx.pane}`;
  if (input.value.trim() || _getPendingForPane(bucketKey).length) {
    _redoNotice(btn, 'Clear the message box first');
    return;
  }
  _redoPending.set(ctx.pane, { min_tier: nextTier, redo_of: String(route.turn_id || '') });
  msgEl.classList.add('route-superseded');
  const note = document.createElement('span');
  note.className = 'route-redo-note';
  note.textContent = `Earlier answer, ${String(route.tier_name || 'fast').toLowerCase()} model`;
  btn.replaceWith(note);
  input.value = ctx.text;
  if (isMain) sendMessage(); else sendProjectMessage(ctx.pane);
}

function _attachUsageTag(msgEl, meta) {
  if (!msgEl || !meta) return;
  const bubble = msgEl.querySelector('.bubble');
  if (!bubble || bubble.querySelector('.usage-tag')) return;
  const inp = meta.input_tokens || 0, out = meta.output_tokens || 0;
  const cw = meta.cache_write_tokens || 0, cr = meta.cache_read_tokens || 0;
  const fresh = inp + cw + out;
  if (!fresh && !cr) return;
  const models = Array.isArray(meta.models) ? meta.models : [];
  const names = [...new Set(models.map(m => _shortModelName(m.model)).filter(Boolean))];
  const parts = [];
  if (names.length) parts.push(names.slice(0, 2).join(' + ') + (names.length > 2 ? ` +${names.length - 2}` : ''));
  parts.push(`${_fmtTokens(fresh)} new`);
  if (cr) parts.push(`${_fmtTokens(cr)} cached`);
  if (meta.cost_usd > 0) parts.push(`${_fmtUsd(meta.cost_usd)} API value`);

  const tip = ['Usage for this reply'];
  for (const m of models) {
    const bits = [`${_fmtTokens(m.input_tokens)} in`, `${_fmtTokens(m.output_tokens)} out`];
    if (m.cache_read_tokens)  bits.push(`${_fmtTokens(m.cache_read_tokens)} cache read`);
    if (m.cache_write_tokens) bits.push(`${_fmtTokens(m.cache_write_tokens)} cache write`);
    tip.push(`${_shortModelName(m.model)}: ${bits.join(', ')}${m.cost_usd > 0 ? ` (${_fmtUsd(m.cost_usd)})` : ''}`);
  }
  tip.push(`Fresh input ${_fmtTokens(inp)} · output ${_fmtTokens(out)} · cache write ${_fmtTokens(cw)} · cache read ${_fmtTokens(cr)}`);
  const extra = [];
  if (meta.num_turns) extra.push(`${meta.num_turns} step${meta.num_turns === 1 ? '' : 's'}`);
  if (meta.duration_ms) extra.push(`${(meta.duration_ms / 1000).toFixed(1)}s`);
  if (extra.length) tip.push(extra.join(' · '));
  tip.push('"New" is text the model had to read or write fresh. "Cached" is context it re-read cheaply (about a tenth of the cost).');
  if (meta.cost_usd > 0) tip.push('"API value" is what this reply would cost on the pay-per-token API. Your subscription is not charged this; it is a rough gauge of how much of your usage window the reply used.');

  const tag = document.createElement('div');
  tag.className = 'usage-tag';
  tag.textContent = parts.join(' · ');
  tag.title = tip.join('\n');
  const win = msgEl.parentElement;
  const wasPinned = win ? _isPinnedToBottom(win) : false;
  const ts = bubble.querySelector('.timestamp');
  if (ts) ts.insertAdjacentElement('afterend', tag); else bubble.appendChild(tag);
  if (win && wasPinned) win.scrollTop = win.scrollHeight;
}

function _finalizeStreamBubble(streamMsg) {
  const finalText = _streamAccum;
  const textEl = streamMsg.querySelector('.text');
  if (textEl) {
    textEl.className = 'text md-content';
    textEl.innerHTML = renderMarkdown(finalText);
  }
  const bubble = streamMsg.querySelector('.bubble');
  if (bubble) {
    const ttsBtn = document.createElement('button');
    ttsBtn.className = 'tts-btn';
    ttsBtn.title = 'Speak';
    ttsBtn.textContent = '▶';
    ttsBtn.addEventListener('click', function() { toggleTts(this, finalText); });

    const copyBtn = document.createElement('button');
    copyBtn.className = 'copy-btn';
    copyBtn.title = 'Copy';
    copyBtn.textContent = '⧉';
    copyBtn.addEventListener('click', function() {
      navigator.clipboard.writeText(finalText).then(() => {
        this.textContent = '✓'; this.classList.add('copied');
        setTimeout(() => { this.textContent = '⧉'; this.classList.remove('copied'); }, 1500);
      }).catch(() => { this.textContent = '!'; setTimeout(() => { this.textContent = '⧉'; }, 1500); });
    });

    bubble.insertBefore(copyBtn, bubble.firstChild);
    bubble.insertBefore(ttsBtn, bubble.firstChild);
  }
}

// ── Ask again (retry a failed reply) ──────────────────────────────
// Only failed turns get the ↻ button: a stream error, a stalled connection,
// or the bridge being offline. It re-submits the exact prompt and attachments
// as a fresh turn. Normal replies stay uncluttered (Speak + Copy only).
function _attachRegenButton(msgEl, prompt, attachments) {
  if (!msgEl) return;
  const bubble = msgEl.querySelector('.bubble');
  if (!bubble || bubble.querySelector('.regen-btn')) return;
  const text = (prompt == null) ? '' : String(prompt);
  const att = Array.isArray(attachments) ? attachments.slice() : [];
  if (!text.trim() && att.length === 0) return;   // nothing to resend
  const btn = document.createElement('button');
  btn.className = 'regen-btn';
  btn.title = 'Ask again — resend this prompt for a fresh reply';
  btn.textContent = '↻';
  btn.addEventListener('click', () => _askAgain(text, att));
  bubble.insertBefore(btn, bubble.firstChild);
}

// Re-submit a prompt exactly as if the Captain had transmitted it again. If
// Data is mid-reply the retry is queued (same path as a manual follow-up), so
// it never collides with an in-flight stream.
function _askAgain(prompt, attachments) {
  const att = Array.isArray(attachments) ? attachments.slice() : [];
  const text = (prompt == null) ? '' : String(prompt);
  if (!text.trim() && att.length === 0) return;
  _mainChatUsed = true;
  _lastActiveWsId = null;
  let bubbleText = text;
  if (att.length) {
    const list = att.map(a => `📎 ${a.name}`).join('\n');
    bubbleText = text ? `${text}\n\n${list}` : list;
  }
  const bubble = appendMessage('user', bubbleText);
  addLog(`Captain (retry): ${(text || `[${att.length} attachment(s)]`).substring(0, 30)}...`);
  if (isThinking) {
    _messageQueue.push({ text, bubble, attachments: att });
    _updateQueueBadge();
    addLog(`Queued retry (#${_messageQueue.length}) — will send when Data finishes`);
    return;
  }
  _inFlightUserBubble = bubble;
  _dispatchChatMessage(text, att);
}

function offlineResponse(text) {
  const responses = [
    "I am processing your inquiry, Captain. However, my connection to the primary computer core appears to be experiencing intermittent disruptions. I recommend ensuring the bridge server is online on port 7777.",
    "Fascinating query, Captain. My neural matrix is functioning within normal parameters, however the main computer interface is currently unavailable. Please verify the DATA bridge server is running.",
    "Captain, I must inform you that my sub-processor subroutines are unable to reach the primary inference core at this time. The bridge server on port 7777 does not appear to be responding.",
    "I am unable to provide a full analysis at this moment, Sir. The communication link between this interface and my primary neural net appears to be offline. Please start the bridge server.",
  ];
  return responses[Math.floor(Math.random() * responses.length)];
}

function escapeHtml(text) {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/\n/g, '<br>');
}

// Match a Windows absolute path (e.g. C:\Users\you\Documents\MyProject) or
// a POSIX absolute path (/home/...). Used inside code spans so the bridge's
// `Rooted in C:\...\MyProject` style messages become one-click openable.
const _PATH_RE = /^([A-Za-z]:[\\/][^\s"<>]+|\/(?:[^\s"<>/]+\/?)+)$/;

// Local Markdown previews need bridge headers; remote images keep their normal URLs.
(() => {
  const selector = 'img.md-img[data-md-local-src]';
  const previews = new Map();

  function sync(img) {
    const source = img.getAttribute('data-md-local-src');
    const previous = previews.get(img);
    if (previous && img.isConnected && previous.source === source) return;
    if (previous) {
      previous.controller.abort();
      if (previous.url) {
        if (img.getAttribute('src') === previous.url) img.removeAttribute('src');
        URL.revokeObjectURL(previous.url);
      }
      previews.delete(img);
    }
    if (!img.isConnected || !source) return;
    let url;
    try {
      url = new URL(source, location.href);
      if (url.origin !== new URL(API_BASE, location.href).origin || url.pathname !== '/file') return;
    } catch (_) { return; }
    const preview = { source, controller: new AbortController(), url: '' };
    previews.set(img, preview);
    fetch(url, { signal: preview.controller.signal, cache: 'no-store' })
      .then(response => {
        if (!response.ok) throw new Error('Image preview unavailable');
        return response.blob();
      })
      .then(blob => {
        if (previews.get(img) !== preview || !img.isConnected ||
            img.getAttribute('data-md-local-src') !== source) return;
        preview.url = URL.createObjectURL(blob);
        img.src = preview.url;
      })
      .catch(() => { /* Keep the image's alt text on failure or cancellation. */ });
  }

  function visit(node) {
    if (node.nodeType !== 1) return;
    if (node.matches(selector)) sync(node);
    node.querySelectorAll(selector).forEach(sync);
  }

  new MutationObserver(records => {
    records.forEach(record => {
      if (record.type === 'attributes') sync(record.target);
      else {
        record.removedNodes.forEach(visit);
        record.addedNodes.forEach(visit);
      }
    });
  }).observe(document.body, {
    childList: true, subtree: true, attributes: true, attributeFilter: ['data-md-local-src'],
  });
  visit(document.body);
})();

function _inlineMd(text) {
  // Extract markdown links + bare URLs to placeholders first, so the bold /
  // italic / code regexes below don't chew up URL characters.
  const slots = [];
  const stash = (html) => {
    slots.push(html);
    return `L${slots.length - 1}`;
  };

  // 0. ![alt](path) — markdown image embed. Two forms:
  //      ![alt](http(s)://...)            → straight remote <img>
  //      ![alt](C:\path\to\file.png)      → routed through /file?path= so the
  //                                          bridge serves it from the sandbox.
  //    Click opens the full file in Explorer/default viewer via openPath().
  const IMG_EXT_RE = /\.(png|jpe?g|gif|webp|svg|bmp|ico)$/i;
  // A quote inside a URL would close the attribute it is interpolated into and
  // let the rest of the URL become new attributes (src="x" onerror="…").
  // The surrounding escape pass handles & < > but not " — so do it here.
  const attr = (value) => String(value).replace(/"/g, '&quot;');
  text = text.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, (_m, alt, url) => {
    const safeAlt = alt.replace(/"/g, '&quot;');
    if (/^https?:\/\//i.test(url)) {
      return stash(`<img class="md-img" src="${attr(url)}" alt="${safeAlt}" loading="lazy">`);
    }
    if (!IMG_EXT_RE.test(url)) {
      const safe = url.replace(/"/g, '&quot;');
      return stash(`<code class="md-code md-path" data-open-path="${safe}" title="Open ${safe}">${url}</code>`);
    }
    const safePath = url.replace(/"/g, '&quot;');
    const src      = `${API_BASE}/file?path=${encodeURIComponent(url)}`;
    return stash(
      `<img class="md-img" data-md-local-src="${src}" alt="${safeAlt}" title="${safePath}" ` +
      `data-open-path="${safePath}" loading="lazy">`
    );
  });

  // 1. [label](url)   — full markdown link
  text = text.replace(/\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)/g, (_m, label, url) =>
    stash(`<a class="md-link" href="${attr(url)}" target="_blank" rel="noopener noreferrer">${label}</a>`));

  // 2. Bare http(s) URLs — but only when not already inside a stashed link
  //     Exclude '*' from the URL so a bold/italic wrapper (**url** / *url*)
  //     is not swallowed into the href — the trailing markers stay outside and
  //     the bold/italic pass below wraps a working link instead of breaking it.
  text = text.replace(/(^|[^"=>])(https?:\/\/[^\s<>"*]+[^\s<>".,;:!?)\]'*])/g,
    (_m, lead, url) => `${lead}${stash(`<a class="md-link" href="${url}" target="_blank" rel="noopener noreferrer">${url}</a>`)}`);

  // 3. Inline code — and if the code is an absolute path, make it clickable.
  text = text.replace(/`([^`]+)`/g, (_m, inner) => {
    if (_PATH_RE.test(inner)) {
      const safe = inner.replace(/"/g, '&quot;');
      return stash(`<code class="md-code md-path" data-open-path="${safe}" title="Open ${safe}">${inner}</code>`);
    }
    return stash(`<code class="md-code">${inner}</code>`);
  });

  // 4. Now run bold / italic on the placeholderized text. Placeholders are
  //    L<idx> — no markdown chars, won't be touched.
  text = text
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/\*([^*\n]+?)\*/g, '<em>$1</em>');

  // 5. Restore the link/code placeholders.
  return text.replace(/L(\d+)/g, (_m, i) => slots[+i]);
}

// ── GitHub-flavored markdown tables ────────────────────────────────────────
// DATA frequently answers with pipe tables (comparisons, schedules, specs).
// These helpers turn a  header / |---| divider / rows  block into a real
// <table>, honouring per-column :--: alignment. Called from renderMarkdown.

// True when a line is a table delimiter row: cells of optional-colon dashes,
// e.g.  | --- | :--: | ---: |   (surrounding pipes optional). Must contain a
// dash so a bare paragraph never trips it.
function _isTableDivider(line) {
  const t = line.trim();
  if (t.indexOf('-') === -1) return false;
  return /^\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?$/.test(t);
}

// Split one table row into trimmed cell strings. Drops the optional leading /
// trailing pipe and treats a backslash-escaped \| as a literal pipe.
function _splitTableRow(line) {
  const t = line.trim().replace(/^\|/, '').replace(/\|\s*$/, '');
  const cells = [];
  let cur = '';
  for (let k = 0; k < t.length; k++) {
    if (t[k] === '\\' && t[k + 1] === '|') { cur += '|'; k++; continue; }
    if (t[k] === '|') { cells.push(cur.trim()); cur = ''; continue; }
    cur += t[k];
  }
  cells.push(cur.trim());
  return cells;
}

// Map a delimiter cell (":--", "--:", ":-:") to a CSS text-align value.
function _cellAlign(cell) {
  const c = cell.trim();
  const l = c.startsWith(':'), r = c.endsWith(':');
  if (l && r) return 'center';
  if (r) return 'right';
  if (l) return 'left';
  return '';
}

function _renderTable(header, aligns, rows) {
  const cols = header.length;
  const at = (i) => aligns[i] ? ` style="text-align:${aligns[i]}"` : '';
  let html = '<div class="md-table-wrap"><table class="md-table"><thead><tr>';
  for (let c = 0; c < cols; c++) html += `<th${at(c)}>${_inlineMd(header[c] || '')}</th>`;
  html += '</tr></thead><tbody>';
  for (const row of rows) {
    html += '<tr>';
    for (let c = 0; c < cols; c++) html += `<td${at(c)}>${_inlineMd(row[c] || '')}</td>`;
    html += '</tr>';
  }
  return html + '</tbody></table></div>';
}

// Private-use sentinels for placeholders. Stripped from incoming text first, so
// nothing a model writes can forge or collide with a placeholder.
const _MD_SENTINEL_RE = /[-]/g;

function renderMarkdown(raw) {
  raw = String(raw == null ? '' : raw).replace(_MD_SENTINEL_RE, '');

  // Pull fenced code blocks (```lang\n…\n```) out first so their contents are
  // never touched by the inline/line passes below. Each becomes a one-line
  // placeholder rendered afterwards by _renderCodeBlock(). An unclosed fence
  // (mid-stream) stays plain text until the closing ``` arrives.
  const codeBlocks = [];
  const preExtracted = raw.replace(
    /```[ \t]*([\w+.#-]*)[ \t]*\r?\n([\s\S]*?)```/g,
    (_m, lang, code) => {
      codeBlocks.push({ lang: (lang || '').trim(), code: code.replace(/\r?\n$/, '') });
      return `\n${codeBlocks.length - 1}\n`;
    }
  );

  const escaped = preExtracted
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');

  const lines = escaped.split('\n');
  const out = [];
  // Block-level state: bullet list, numbered list and blockquote can each stay
  // open across consecutive lines. flushBlocks() closes whichever are open.
  let inList = false, inOList = false, inQuote = false;
  const flushBlocks = () => {
    if (inList)  { out.push('</ul>');         inList  = false; }
    if (inOList) { out.push('</ol>');         inOList = false; }
    if (inQuote) { out.push('</blockquote>'); inQuote = false; }
  };

  let i = 0;
  while (i < lines.length) {
    const line = lines[i];

    // Fenced code block placeholder.
    const cb = /^(\d+)$/.exec(line);
    if (cb && codeBlocks[+cb[1]]) {
      flushBlocks();
      out.push(_renderCodeBlock(codeBlocks[+cb[1]]));
      i++; continue;
    }

    // Table: a header row with a pipe, immediately followed by a delimiter row
    // with the same cell count. Otherwise falls through, so stray pipes in
    // prose are left alone.
    if (line.indexOf('|') !== -1 && i + 1 < lines.length && _isTableDivider(lines[i + 1])) {
      const header = _splitTableRow(line);
      const aligns = _splitTableRow(lines[i + 1]).map(_cellAlign);
      if (header.length > 0 && header.length === aligns.length) {
        flushBlocks();
        const rows = [];
        let j = i + 2;
        while (j < lines.length && lines[j].trim() !== '' && lines[j].indexOf('|') !== -1) {
          rows.push(_splitTableRow(lines[j]));
          j++;
        }
        out.push(_renderTable(header, aligns, rows));
        i = j; continue;
      }
    }

    // Horizontal rule, checked before lists so "---" is not read as a bullet.
    if (/^-{3,}$/.test(line.trim())) {
      flushBlocks();
      out.push('<hr class="md-hr">');
      i++; continue;
    }

    // Heading: "# " through "###### ", clamped to three visual levels.
    const heading = /^(#{1,6})\s+(.*)$/.exec(line);
    if (heading) {
      flushBlocks();
      const level = Math.min(heading[1].length, 3);
      out.push(`<div class="md-h md-h${level}">${_inlineMd(heading[2].trim())}</div>`);
      i++; continue;
    }

    // Blockquote: "> text". The '>' was escaped to "&gt;" above.
    const quote = /^&gt;\s?(.*)$/.exec(line);
    if (quote) {
      if (inList)  { out.push('</ul>'); inList  = false; }
      if (inOList) { out.push('</ol>'); inOList = false; }
      if (!inQuote) { out.push('<blockquote class="md-quote">'); inQuote = true; }
      const inner = quote[1].trim();
      out.push(inner === '' ? '<div class="md-gap"></div>'
                            : '<p class="md-p">' + _inlineMd(inner) + '</p>');
      i++; continue;
    }

    // Numbered list: "1. " or "2) ". The first number is kept as the start so
    // a list interrupted by a paragraph keeps counting correctly.
    const ordered = /^(\d{1,3})[.)]\s+(.*)$/.exec(line);
    if (ordered) {
      if (inList)  { out.push('</ul>');         inList  = false; }
      if (inQuote) { out.push('</blockquote>'); inQuote = false; }
      if (!inOList) {
        const start = parseInt(ordered[1], 10);
        out.push(start > 1 ? `<ol class="md-olist" start="${start}">` : '<ol class="md-olist">');
        inOList = true;
      }
      out.push('<li>' + _inlineMd(ordered[2]) + '</li>');
      i++; continue;
    }

    // Bullet list: "- " or "* ".
    if (/^[-*] /.test(line)) {
      if (inOList) { out.push('</ol>');         inOList = false; }
      if (inQuote) { out.push('</blockquote>'); inQuote = false; }
      if (!inList) { out.push('<ul class="md-list">'); inList = true; }
      out.push('<li>' + _inlineMd(line.replace(/^[-*] /, '')) + '</li>');
      i++; continue;
    }

    // Plain line: close any open block, then a paragraph or a gap.
    flushBlocks();
    if (line.trim() !== '') out.push('<p class="md-p">' + _inlineMd(line) + '</p>');
    else out.push('<div class="md-gap"></div>');
    i++;
  }
  flushBlocks();
  return out.join('');
}

// Build the HTML for one fenced code block: a header carrying the language
// label (falling back to "code") plus a copy button, and a <pre><code> body
// with the raw source HTML-escaped. The un-escaped source is stashed on a data
// attribute so copyCodeBlock() copies exactly what DATA emitted.
function _renderCodeBlock(block) {
  const src  = (block && block.code) || '';
  const lang = (block && block.lang) || '';
  const bodyHtml = src
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
  const langLabel = (lang || 'code')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');
  // Stash the exact source for copy — base64 keeps quotes/newlines/markup out
  // of the attribute entirely, so no escaping edge case can corrupt it.
  let payload = '';
  try { payload = btoa(unescape(encodeURIComponent(src))); }
  catch (_e) { payload = ''; }
  return (
    '<div class="md-codeblock">' +
      '<div class="md-codeblock-head">' +
        '<span class="md-codeblock-lang">' + langLabel + '</span>' +
        '<button class="md-codeblock-copy" type="button" ' +
                'onclick="copyCodeBlock(this)" title="Copy code" ' +
                'data-code="' + payload + '">⧉ Copy</button>' +
      '</div>' +
      '<pre class="md-codeblock-body"><code>' + bodyHtml + '</code></pre>' +
    '</div>'
  );
}

// Copy a fenced code block's exact source to the clipboard and flash the
// button. Reads the base64 payload stashed by _renderCodeBlock() and falls
// back to the visible <code> text if that is somehow missing.
function copyCodeBlock(btn) {
  let text = '';
  const payload = btn.getAttribute('data-code');
  if (payload) {
    try { text = decodeURIComponent(escape(atob(payload))); }
    catch (_e) { text = ''; }
  }
  if (!text) {
    const wrap = btn.closest('.md-codeblock');
    const codeEl = wrap && wrap.querySelector('pre code');
    text = codeEl ? codeEl.textContent : '';
  }
  const ok = () => {
    btn.textContent = '✓ Copied';
    btn.classList.add('copied');
    setTimeout(() => { btn.textContent = '⧉ Copy'; btn.classList.remove('copied'); }, 1500);
  };
  const fail = () => {
    btn.textContent = '! Failed';
    setTimeout(() => { btn.textContent = '⧉ Copy'; }, 1500);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(ok).catch(fail);
  } else {
    // Legacy fallback for non-secure contexts without the async clipboard API.
    try {
      const ta = document.createElement('textarea');
      ta.value = text;
      ta.style.position = 'fixed';
      ta.style.opacity = '0';
      document.body.appendChild(ta);
      ta.select();
      document.execCommand('copy');
      document.body.removeChild(ta);
      ok();
    } catch (_e) { fail(); }
  }
}

// ═══════════════════════════════════════════════════════════
// NEURAL MATRIX — Obsidian-style zoomable graph
// ═══════════════════════════════════════════════════════════

let matrixInitialized = false;
let simulation = null;
let matrixNodes = [];
let matrixLinks = [];
let matrixZoom = null;
let matrixSvg = null;

// Graph palettes. CLASSIC is the original look and applies to every theme
// except Terminal, which gets one phosphor green plus a few quiet accents
// and neutral greys (no navy backgrounds or blue-grey links).
const GRAPH_CLASSIC = {
  type: {
    core:      '#FF9900',   // root folder
    folder:    '#FC6600',   // subfolders
    memory:    '#FFCC00',   // .md .db
    skill:     '#99AAFF',   // .py .js .html .css
    knowledge: '#44FF99',   // .txt
    system:    '#CC88FF',   // .yaml .env .json
    audio:     '#FF88CC',   // .mp3 .wav .rpp
    archive:   '#888888',   // .zip
    file:      '#555577',   // unknown
    crew:      '#00CCFF',   // bridge crew officers
  },
  // Ship's Computer file browser
  computer: {
    core: '#FF9900', folder: '#FFCC00', file: '#9999FF',
    memory: '#CC88FF', skill: '#44FF88', system: '#4488FF',
    audio: '#FF88AA', archive: '#FF4444', knowledge: '#99CCFF',
  },
  bg: '#020208', bgFlat: '#050505',
  arrow: '#2a2a4a', miniLink: '#2a2a4a',
  link: ['#3a3a5a', '#252535', '#181825'],   // heavy, medium, light
  docsLink: '#FF990033', computerLink: '#222',
  docsHub: '#FF9900', docsNode: '#FFCC00', docsLabel: '#9a9aae',
  computerHubLabel: '#FFCC00', computerLabel: '#666',
  legendBg: 'rgba(2,2,8,0.85)', legendEdge: '#1a1a2a',
  legend: {
    core: '#FF9900', folder: '#FC6600', memory: '#FFCC00', skill: '#99AAFF',
    knowledge: '#44FF99', system: '#CC88FF', audio: '#FF88CC',
  },
};
const GRAPH_TERMINAL = {
  type: {
    core:      '#4ade80',
    folder:    '#22c55e',
    memory:    '#fbbf24',
    skill:     '#7dd3fc',
    knowledge: '#5eead4',
    system:    '#c4b5fd',
    audio:     '#f9a8d4',
    archive:   '#6e6e6e',
    file:      '#3b3b3b',
    crew:      '#5eead4',
  },
  computer: {
    core: '#4ade80', folder: '#22c55e', file: '#b8b8b8',
    memory: '#fbbf24', skill: '#7dd3fc', system: '#c4b5fd',
    audio: '#f9a8d4', archive: '#f87171', knowledge: '#5eead4',
  },
  bg: '#000000', bgFlat: '#000000',
  arrow: '#3b3b3b', miniLink: '#2b2b2b',
  link: ['#3b3b3b', '#2b2b2b', '#1f1f1f'],
  docsLink: '#22c55e55', computerLink: '#2b2b2b',
  docsHub: '#4ade80', docsNode: '#22c55e', docsLabel: '#b8b8b8',
  computerHubLabel: '#4ade80', computerLabel: '#6e6e6e',
  legendBg: 'rgba(0,0,0,0.9)', legendEdge: '#1f1f1f',
  legend: {
    core: '#4ade80', folder: '#22c55e', memory: '#fbbf24', skill: '#7dd3fc',
    knowledge: '#5eead4', system: '#c4b5fd', audio: '#f9a8d4',
  },
};
function graphTheme() {
  return document.body && document.body.classList.contains('theme-terminal')
    ? GRAPH_TERMINAL : GRAPH_CLASSIC;
}
// TYPE_COLOR stays a plain object so the many `TYPE_COLOR[d.type]` reads and
// Object.entries() calls keep working; it is re-synced whenever the theme
// class on <body> changes. Graphs already on screen repaint on their next draw.
const TYPE_COLOR = Object.assign({}, GRAPH_CLASSIC.type);
function syncGraphPalette() { Object.assign(TYPE_COLOR, graphTheme().type); }
syncGraphPalette();
if (document.body) {
  new MutationObserver(syncGraphPalette)
    .observe(document.body, { attributes: true, attributeFilter: ['class'] });
}

// Hub nodes are the cluster centres — larger, pinned loosely to sectors
const SEED_NODES = [
  // ── Root ───────────────────────────────────────────────
  { id: 'neural-core', label: 'NEURAL CORE',    type: 'core',      r: 22, hub: true },

  // ── Hub tier (branches off root) ───────────────────────
  { id: 'memory-banks',    label: 'MEMORY BANKS',       type: 'memory',    r: 16, hub: true },
  { id: 'skill-net',       label: 'SKILL NET',          type: 'skill',     r: 16, hub: true },
  { id: 'logic-engine',    label: 'LOGIC ENGINE',       type: 'core',      r: 15, hub: true },
  { id: 'identity',        label: 'IDENTITY',           type: 'core',      r: 15, hub: true },
  { id: 'emotion-chip',    label: 'EMOTION CHIP',       type: 'emotion',   r: 14, hub: true },

  // ── Memory cluster ─────────────────────────────────────
  { id: 'captain-profile', label: 'CAPTAIN PROFILE',   type: 'memory',    r: 10 },
  { id: 'atlas-profile',   label: 'ATLAS',             type: 'memory',    r: 9  },
  { id: 'ops-manual',      label: 'OPS MANUAL',        type: 'knowledge', r: 9  },
  { id: 'system-specs',    label: 'SYSTEM SPECS',      type: 'memory',    r: 9  },
  { id: 'crew-profiles',   label: 'CREW PROFILES',     type: 'memory',    r: 8  },

  // ── Skill cluster ──────────────────────────────────────
  { id: 'web-search',      label: 'WEB SEARCH',        type: 'skill',     r: 10 },
  { id: 'computer-access', label: 'COMPUTER ACCESS',   type: 'skill',     r: 10 },
  { id: 'file-ops',        label: 'FILE OPS',          type: 'skill',     r: 9  },
  { id: 'calendar',        label: 'SCHEDULING',        type: 'skill',     r: 9  },
  { id: 'research',        label: 'RESEARCH',          type: 'skill',     r: 9  },
  { id: 'browser-auto',    label: 'BROWSER AUTO',      type: 'skill',     r: 8  },

  // ── Identity / System cluster ──────────────────────────
  { id: 'tts-module',      label: 'VOICE TTS',         type: 'system',    r: 10 },
  { id: 'stt-module',      label: 'VOICE STT',         type: 'system',    r: 10 },
  { id: 'wake-word',       label: '"COMPUTER"',        type: 'system',    r: 8  },
  { id: 'data-ui',        label: 'DATA INTERFACE',   type: 'system',    r: 8  },

  // ── Logic / Knowledge cluster ──────────────────────────
  { id: 'language-matrix', label: 'LANGUAGE',          type: 'knowledge', r: 10 },
  { id: 'math-engine',     label: 'MATHEMATICS',       type: 'knowledge', r: 9  },
  { id: 'science-db',      label: 'SCIENCE DATABASE',  type: 'knowledge', r: 9  },
  { id: 'reasoning',       label: 'REASONING',         type: 'core',      r: 9  },

  // ── Emotion cluster ────────────────────────────────────
  { id: 'spot',            label: 'WONDER',            type: 'emotion',   r: 9  },
  { id: 'curiosity',       label: 'CURIOSITY',         type: 'emotion',   r: 8  },
  { id: 'friendship',      label: 'FRIENDSHIP',        type: 'emotion',   r: 8  },

  // -- Agent Crew cluster
  { id: 'bridge-crew',     label: 'AGENT CREW',        type: 'crew',      r: 16, hub: true },
  { id: 'atlas-crew',      label: 'ATLAS',             type: 'crew',      r: 11 },
  { id: 'vector-crew',     label: 'VECTOR',            type: 'crew',      r: 10 },
  { id: 'sentinel-crew',   label: 'SENTINEL',          type: 'crew',      r: 10 },
  { id: 'probe-crew',      label: 'PROBE',             type: 'crew',      r: 10 },
];

const SEED_LINKS = [
  // Root → hubs
  { source: 'neural-core', target: 'memory-banks',    w: 2.5 },
  { source: 'neural-core', target: 'skill-net',       w: 2.5 },
  { source: 'neural-core', target: 'logic-engine',    w: 2.5 },
  { source: 'neural-core', target: 'identity',        w: 2.5 },
  { source: 'neural-core', target: 'emotion-chip',    w: 2.0 },

  // Memory cluster
  { source: 'memory-banks',    target: 'captain-profile', w: 1.5 },
  { source: 'memory-banks',    target: 'atlas-profile',  w: 1.2 },
  { source: 'memory-banks',    target: 'ops-manual',      w: 1.2 },
  { source: 'memory-banks',    target: 'system-specs',    w: 1.2 },
  { source: 'memory-banks',    target: 'crew-profiles',   w: 1.0 },
  { source: 'crew-profiles',   target: 'atlas-profile',  w: 0.8 },

  // Skill cluster
  { source: 'skill-net',       target: 'web-search',      w: 1.5 },
  { source: 'skill-net',       target: 'computer-access', w: 1.5 },
  { source: 'skill-net',       target: 'file-ops',        w: 1.2 },
  { source: 'skill-net',       target: 'calendar',        w: 1.2 },
  { source: 'skill-net',       target: 'research',        w: 1.2 },
  { source: 'skill-net',       target: 'browser-auto',    w: 1.0 },
  { source: 'web-search',      target: 'research',        w: 0.8 },
  { source: 'computer-access', target: 'file-ops',        w: 0.8 },

  // Identity / system
  { source: 'identity',        target: 'tts-module',      w: 1.5 },
  { source: 'identity',        target: 'stt-module',      w: 1.5 },
  { source: 'stt-module',      target: 'wake-word',       w: 1.2 },
  { source: 'identity',        target: 'data-ui',        w: 1.0 },

  // Logic / knowledge
  { source: 'logic-engine',    target: 'language-matrix', w: 1.5 },
  { source: 'logic-engine',    target: 'math-engine',     w: 1.2 },
  { source: 'logic-engine',    target: 'science-db',      w: 1.2 },
  { source: 'logic-engine',    target: 'reasoning',       w: 1.5 },
  { source: 'language-matrix', target: 'reasoning',       w: 0.8 },

  // Emotion cluster
  { source: 'emotion-chip',    target: 'spot',            w: 1.5 },
  { source: 'emotion-chip',    target: 'curiosity',       w: 1.2 },
  { source: 'emotion-chip',    target: 'friendship',      w: 1.2 },

  // Cross-cluster (makes it feel like Obsidian)
  { source: 'captain-profile', target: 'tts-module',      w: 0.6 },
  { source: 'research',        target: 'science-db',      w: 0.7 },
  { source: 'language-matrix', target: 'captain-profile', w: 0.6 },
  { source: 'reasoning',       target: 'skill-net',       w: 0.7 },
  { source: 'curiosity',       target: 'research',        w: 0.6 },
  { source: 'friendship',      target: 'captain-profile', w: 0.7 },

  // Bridge Crew
  { source: 'neural-core', target: 'bridge-crew',   w: 2.0 },
  { source: 'bridge-crew',     target: 'atlas-crew',   w: 1.5 },
  { source: 'bridge-crew',     target: 'vector-crew',    w: 1.5 },
  { source: 'bridge-crew',     target: 'sentinel-crew',     w: 1.5 },
  { source: 'bridge-crew',     target: 'probe-crew',   w: 1.5 },
  { source: 'crew-profiles',   target: 'bridge-crew',   w: 0.8 },
];

async function initMatrix() {
  matrixInitialized = true;
  playDataSound('engage');

  // Show loading state
  const graphEl = document.getElementById('matrix-graph');
  graphEl.innerHTML = `
    <div style="display:flex;align-items:center;justify-content:center;height:100%;
                font-family:var(--font-mono);font-size:13px;color:var(--data-orange2);
                letter-spacing:0.15em;flex-direction:column;gap:12px;">
      <div style="animation:blink 1.2s infinite">SCANNING FILE SYSTEM...</div>
      <div style="font-size:10px;color:#444">Accessing main computer core on port 7777</div>
    </div>`;

  try {
    const res = await fetch(`${API_BASE}/neural`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    matrixNodes = data.nodes;
    // Drop links whose endpoints don't exist — a single dangling id makes
    // d3.forceLink throw and the whole graph collapses into the center.
    const _nodeIds = new Set(matrixNodes.map(n => n.id));
    matrixLinks = (data.links || []).filter(l => _nodeIds.has(l.source) && _nodeIds.has(l.target));
    addLog('Neural matrix mapped');
  } catch (e) {
    // Bridge offline — fall back to neural map
    addLog('Bridge offline — using neural map');
    matrixNodes = SEED_NODES.map(n => ({ ...n }));
    matrixLinks = SEED_LINKS.map(l => ({ ...l }));

    // Show offline notice briefly
    graphEl.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:center;height:100%;
                  font-family:var(--font-mono);font-size:12px;color:#444;
                  flex-direction:column;gap:8px;">
        <div>BRIDGE SERVER OFFLINE</div>
        <div style="font-size:10px">Start bridge_server.py to see your project files</div>
        <div style="font-size:10px;color:#333">Showing neural map instead</div>
      </div>`;
    await new Promise(r => setTimeout(r, 1800));
  }

  document.getElementById('node-count').textContent = `${matrixNodes.length} NODES`;
  document.getElementById('edge-count').textContent = `${matrixLinks.length} CONNECTIONS`;

  renderMainMatrix();
  renderMiniMatrix();

  // DOCUMENTS is the default sub-tab — populate its project grid so it is
  // ready the moment the Captain opens the Neural Matrix panel.
  loadDocsProjects();
}

// Scan a specific directory
async function scanDir() {
  const dir = prompt('Directory path to scan:',
    '');
  if (!dir) return;
  playDataSound('engage');
  try {
    const res = await fetch(`${API_BASE}/files?dir=${encodeURIComponent(dir)}`);
    const data = await res.json();
    matrixNodes = data.nodes;
    matrixLinks = data.links;
    document.getElementById('node-count').textContent = `${matrixNodes.length} NODES`;
    document.getElementById('edge-count').textContent = `${matrixLinks.length} CONNECTIONS`;
    renderMainMatrix();
    renderMiniMatrix();
    addLog(`Scanned: ${dir}`);
  } catch {
    addLog('Scan failed — bridge offline?');
  }
}

function renderMainMatrix() {
  const container = document.getElementById('matrix-graph');
  if (simulation) simulation.stop();
  if (_matrixPulseTimer) clearInterval(_matrixPulseTimer);
  container.classList.toggle('matrix-card-grid', getMatrixView('graph') === 'grid');
  if (getMatrixView('graph') === 'grid') {
    renderMatrixCards(container, matrixNodes, node => {
      if (node.path) openPath(node.path);
    });
    return;
  }
  container.innerHTML = '';
  const w = container.clientWidth || 900;
  const h = container.clientHeight || 520;

  matrixSvg = d3.select('#matrix-graph')
    .append('svg')
    .attr('width', '100%')
    .attr('height', '100%')
    .style('background', graphTheme().bg);

  const defs = matrixSvg.append('defs');

  // Glow filters per type
  Object.entries(TYPE_COLOR).forEach(([type, color]) => {
    const f = defs.append('filter')
      .attr('id', `glow-${type}`)
      .attr('x', '-50%').attr('y', '-50%')
      .attr('width', '200%').attr('height', '200%');
    f.append('feGaussianBlur').attr('in', 'SourceGraphic').attr('stdDeviation', '4').attr('result', 'blur');
    const merge = f.append('feMerge');
    merge.append('feMergeNode').attr('in', 'blur');
    merge.append('feMergeNode').attr('in', 'SourceGraphic');
  });

  // Arrowhead marker
  defs.append('marker')
    .attr('id', 'arrow')
    .attr('viewBox', '0 -4 8 8')
    .attr('refX', 8).attr('refY', 0)
    .attr('markerWidth', 4).attr('markerHeight', 4)
    .attr('orient', 'auto')
    .append('path')
    .attr('d', 'M0,-4L8,0L0,4')
    .attr('fill', graphTheme().arrow);

  // Zoomable canvas
  const canvas = matrixSvg.append('g').attr('class', 'canvas');

  matrixZoom = d3.zoom()
    .scaleExtent([0.15, 4])
    .on('zoom', (event) => canvas.attr('transform', event.transform));

  matrixSvg.call(matrixZoom)
    .on('dblclick.zoom', null); // disable dblclick zoom

  // Start centered
  matrixSvg.call(matrixZoom.transform,
    d3.zoomIdentity.translate(w / 2, h / 2).scale(0.75));

  // Links — curved paths
  const linkG = canvas.append('g').attr('class', 'links');
  const nodeG = canvas.append('g').attr('class', 'nodes');

  const linkSel = linkG.selectAll('path')
    .data(matrixLinks)
    .enter().append('path')
    .attr('fill', 'none')
    .attr('stroke', d => { const L = graphTheme().link; return d.w > 2 ? L[0] : d.w > 1 ? L[1] : L[2]; })
    .attr('stroke-width', d => d.w * 0.9)
    .attr('stroke-opacity', d => d.w > 2 ? 0.9 : d.w > 1 ? 0.7 : 0.45)
    .attr('marker-end', d => d.w < 1 ? 'url(#arrow)' : null);

  // Node groups
  const nodeSel = nodeG.selectAll('g')
    .data(matrixNodes)
    .enter().append('g')
    .attr('class', 'node')
    .style('cursor', 'pointer')
    .call(d3.drag()
      .on('start', (event, d) => {
        if (!event.active) simulation.alphaTarget(0.25).restart();
        d.fx = d.x; d.fy = d.y;
      })
      .on('drag', (event, d) => { d.fx = event.x; d.fy = event.y; })
      .on('end', (event, d) => {
        if (!event.active) simulation.alphaTarget(0);
        d.fx = d.x; d.fy = d.y; // keep pinned where dropped
      })
    )
    .on('click', (event, d) => {
      event.stopPropagation();
      highlightNode(d, nodeSel, linkSel);
      if (!d.path) return;
      openPath(d.path);
      addLog(`Opening: ${d.label}`);
    });

  // Outer glow ring
  nodeSel.append('circle')
    .attr('r', d => (d.r || 10) + 5)
    .attr('fill', 'none')
    .attr('stroke', d => TYPE_COLOR[d.type] || '#FF9900')
    .attr('stroke-opacity', 0.15)
    .attr('stroke-width', 1);

  // Main circle
  nodeSel.append('circle')
    .attr('r', d => d.r || 10)
    .attr('fill', d => TYPE_COLOR[d.type] || '#FF9900')
    .attr('fill-opacity', d => d.hub ? 0.25 : 0.15)
    .attr('stroke', d => TYPE_COLOR[d.type] || '#FF9900')
    .attr('stroke-width', d => d.hub ? 2 : 1.2)
    .attr('filter', d => `url(#glow-${d.type})`);

  // Labels — always visible
  nodeSel.append('text')
    .attr('dy', d => (d.r || 10) + 13)
    .attr('text-anchor', 'middle')
    .attr('fill', d => TYPE_COLOR[d.type] || '#FF9900')
    .attr('fill-opacity', d => d.hub ? 1 : 0.8)
    .attr('font-family', "'Share Tech Mono', monospace")
    .attr('font-size', d => d.hub ? '10px' : '9px')
    .attr('font-weight', d => d.hub ? 'bold' : 'normal')
    .attr('pointer-events', 'none')
    .text(d => d.label);

  // Force simulation — strong repulsion so clusters spread out clearly
  simulation = d3.forceSimulation(matrixNodes)
    .force('link', d3.forceLink(matrixLinks)
      .id(d => d.id)
      .distance(d => {
        const isHubLink = d.w >= 2;
        return isHubLink ? 160 : 100;
      })
      .strength(d => d.w >= 2 ? 0.7 : 0.4)
    )
    .force('charge', d3.forceManyBody()
      .strength(d => d.hub ? -600 : -200)
      .distanceMax(400)
    )
    .force('center', d3.forceCenter(0, 0))
    .force('collision', d3.forceCollide().radius(d => (d.r || 10) + 20).strength(0.8))
    .alphaDecay(0.02)
    .velocityDecay(0.3);

  // Curved path generator (quadratic bezier)
  function linkPath(d) {
    const dx = d.target.x - d.source.x;
    const dy = d.target.y - d.source.y;
    const dr = Math.sqrt(dx * dx + dy * dy);
    // cross-cluster links get a slight curve, hub links are straight
    const curve = d.w < 1 ? dr * 0.3 : 0;
    if (curve === 0) {
      return `M${d.source.x},${d.source.y}L${d.target.x},${d.target.y}`;
    }
    const mx = (d.source.x + d.target.x) / 2 - dy * (curve / dr);
    const my = (d.source.y + d.target.y) / 2 + dx * (curve / dr);
    return `M${d.source.x},${d.source.y}Q${mx},${my} ${d.target.x},${d.target.y}`;
  }

  simulation.on('tick', () => {
    linkSel.attr('d', linkPath);
    nodeSel.attr('transform', d => `translate(${d.x ?? 0},${d.y ?? 0})`);
  });

  // Pulse core node
  _matrixPulseTimer = setInterval(() => {
    nodeSel.filter(d => d.id === 'neural-core')
      .select('circle:last-of-type')
      .transition().duration(900)
      .attr('fill-opacity', 0.5)
      .transition().duration(900)
      .attr('fill-opacity', 0.25);
  }, 2200);

  // Click on background to clear highlights
  matrixSvg.on('click', () => clearHighlight(nodeSel, linkSel));

  // Legend
  addMatrixLegend(matrixSvg, w);
}

function highlightNode(d, nodeSel, linkSel) {
  const connectedIds = new Set([d.id]);
  matrixLinks.forEach(l => {
    const sid = typeof l.source === 'object' ? l.source.id : l.source;
    const tid = typeof l.target === 'object' ? l.target.id : l.target;
    if (sid === d.id) connectedIds.add(tid);
    if (tid === d.id) connectedIds.add(sid);
  });

  nodeSel.select('circle:last-of-type')
    .attr('fill-opacity', n => connectedIds.has(n.id) ? 0.5 : 0.05)
    .attr('stroke-opacity', n => connectedIds.has(n.id) ? 1 : 0.1);
  nodeSel.select('text')
    .attr('fill-opacity', n => connectedIds.has(n.id) ? 1 : 0.15);
  linkSel
    .attr('stroke-opacity', l => {
      const s = typeof l.source === 'object' ? l.source.id : l.source;
      const t = typeof l.target === 'object' ? l.target.id : l.target;
      return (s === d.id || t === d.id) ? 1 : 0.05;
    });
}

function clearHighlight(nodeSel, linkSel) {
  nodeSel.select('circle:last-of-type')
    .attr('fill-opacity', d => d.hub ? 0.25 : 0.15)
    .attr('stroke-opacity', 1);
  nodeSel.select('text')
    .attr('fill-opacity', d => d.hub ? 1 : 0.8);
  linkSel
    .attr('stroke-opacity', d => d.w > 2 ? 0.9 : d.w > 1 ? 0.7 : 0.45);
}

function addMatrixLegend(svg, w) {
  const LC = graphTheme().legend;
  const entries = [
    ['core',      LC.core,      'ROOT FOLDER'],
    ['folder',    LC.folder,    'FOLDER'],
    ['memory',    LC.memory,    '.md / .db'],
    ['skill',     LC.skill,     '.py / .js / .html'],
    ['knowledge', LC.knowledge, '.txt'],
    ['system',    LC.system,    '.yaml / .env / .json'],
    ['audio',     LC.audio,     '.mp3 / .wav'],
  ];

  const leg = svg.append('g')
    .attr('transform', 'translate(12, 12)')
    .attr('pointer-events', 'none');

  leg.append('rect')
    .attr('width', 160).attr('height', entries.length * 18 + 14)
    .attr('rx', 4).attr('fill', graphTheme().legendBg)
    .attr('stroke', graphTheme().legendEdge).attr('stroke-width', 1);

  entries.forEach(([type, color, label], i) => {
    const row = leg.append('g').attr('transform', `translate(8, ${i * 18 + 12})`);
    row.append('circle').attr('r', 4).attr('fill', color).attr('fill-opacity', 0.3)
      .attr('stroke', color).attr('cx', 4).attr('cy', 1);
    row.append('text')
      .attr('x', 14).attr('y', 5)
      .attr('fill', color).attr('font-size', '9px')
      .attr('font-family', "'Share Tech Mono', monospace")
      .text(label);
  });
}

function renderMiniMatrix() {
  const container = document.getElementById('mini-matrix');
  if (!container) return;
  container.innerHTML = '';
  // Mark the placeholder render so the fullscreen button knows to attach
  // itself here too (called once at the end of this function).
  const w = container.clientWidth || 180;
  const h = container.clientHeight || 100;

  const miniNodes = matrixNodes.filter(n => n.hub || n.id === 'neural-core').map(n => ({...n}));
  const ids = new Set(miniNodes.map(n => n.id));
  const miniLinks = SEED_LINKS.filter(l => ids.has(l.source) && ids.has(l.target) && l.w >= 2).map(l => ({...l}));

  const svg = d3.select('#mini-matrix').append('svg').attr('width', '100%').attr('height', '100%').style('background', graphTheme().bg);
  const canvas = svg.append('g');

  const zoom = d3.zoom().scaleExtent([0.2, 8]).on('zoom', e => canvas.attr('transform', e.transform));
  svg.call(zoom).on('dblclick.zoom', null);

  const linkSel = canvas.append('g').selectAll('line')
    .data(miniLinks).enter().append('line')
    .attr('stroke', graphTheme().miniLink).attr('stroke-width', 1).attr('stroke-opacity', 0.7);

  const nodeSel = canvas.append('g').selectAll('g')
    .data(miniNodes).enter().append('g')
    .style('cursor', 'pointer')
    .on('click', (event, d) => { event.stopPropagation(); _handleMiniNodeClick(d); });

  // Tooltip — tells the Captain the node is clickable and what will happen.
  nodeSel.append('title').text(d => d.path ? `Open: ${d.path}` : `${d.label} — expand full Neural Matrix`);

  // Larger transparent hit target — the rendered circle is tiny so we widen
  // the clickable area so it's not fiddly to hit while the simulation moves.
  nodeSel.append('circle')
    .attr('class', 'hit-target')
    .attr('r', d => Math.max(3, (d.r || 10) * 0.4) + 10)
    .attr('fill', 'transparent');

  nodeSel.append('circle')
    .attr('r', d => Math.max(3, (d.r || 10) * 0.4))
    .attr('fill', d => TYPE_COLOR[d.type]).attr('fill-opacity', 0.4)
    .attr('stroke', d => TYPE_COLOR[d.type]).attr('stroke-width', 0.8)
    .attr('pointer-events', 'none');   // hit-target above already catches clicks

  nodeSel.append('text')
    .attr('dy', d => Math.max(3, (d.r || 10) * 0.4) + 9)
    .attr('text-anchor', 'middle')
    .attr('fill', d => TYPE_COLOR[d.type])
    .attr('fill-opacity', 0.85)
    .attr('font-family', "'Share Tech Mono', monospace")
    .attr('font-size', '7px')
    .attr('pointer-events', 'none')
    .text(d => d.label.length > 12 ? d.label.slice(0, 11) + '…' : d.label);

  const sim = d3.forceSimulation(miniNodes)
    .force('link', d3.forceLink(miniLinks).id(d => d.id).distance(70).strength(0.5))
    .force('charge', d3.forceManyBody().strength(-220))
    .force('center', d3.forceCenter(w / 2, h / 2))
    .force('collide', d3.forceCollide(d => Math.max(3, (d.r || 10) * 0.4) + 22));

  sim.on('tick', () => {
    linkSel.attr('x1', d => d.source.x).attr('y1', d => d.source.y)
           .attr('x2', d => d.target.x).attr('y2', d => d.target.y);
    nodeSel.attr('transform', d => `translate(${d.x ?? 0},${d.y ?? 0})`);
  });

  // Fullscreen toggle is available in the placeholder render too, so the
  // Captain can blow up the matrix even before a project is loaded.
  _addMiniMatrixFullscreenBtn(container);
}

function _miniFileType(name) {
  const ext = name.slice(name.lastIndexOf('.')).toLowerCase();
  const MAP = {
    '.md': 'memory', '.db': 'memory',
    '.txt': 'knowledge',
    '.py': 'skill', '.js': 'skill', '.html': 'skill', '.css': 'skill',
    '.yaml': 'system', '.yml': 'system', '.env': 'system', '.json': 'system',
    '.mp3': 'audio', '.wav': 'audio', '.rpp': 'audio',
    '.zip': 'archive',
  };
  return MAP[ext] || 'file';
}

// Most-recent inputs to renderProjectMiniMatrix — used by the fullscreen
// toggle so we can re-run with the new container dimensions and let the
// force layout spread the nodes out for the bigger viewport.
let _lastMiniProjectNodes = null;
let _lastMiniRootPath = '';

// Unified click action for any mini-matrix node, in either renderer.
// Files / folders open in Explorer. Structural hubs / category nodes (no path)
// expand into the full Neural Matrix panel for proper exploration. If the
// mini is in fullscreen mode, exit it first so the destination panel is visible.
function _handleMiniNodeClick(d) {
  if (d && d.path) { openPath(d.path); return; }
  const c = document.getElementById('mini-matrix');
  if (c && c.classList.contains('mini-matrix-fullscreen')) {
    c.classList.remove('mini-matrix-fullscreen');
  }
  showPanel('matrix');
}

function toggleMiniMatrixFullscreen() {
  const c = document.getElementById('mini-matrix');
  if (!c) return;
  c.classList.toggle('mini-matrix-fullscreen');
  if (_lastMiniProjectNodes) {
    renderProjectMiniMatrix(_lastMiniProjectNodes, _lastMiniRootPath);
  }
}

function _addMiniMatrixFullscreenBtn(container) {
  const btn = document.createElement('button');
  btn.className = 'mini-matrix-fullscreen-btn';
  const isFull = container.classList.contains('mini-matrix-fullscreen');
  btn.textContent = isFull ? '✕ EXIT' : '⛶';
  btn.title = isFull ? 'Exit fullscreen' : 'Fullscreen project matrix';
  btn.addEventListener('click', (e) => {
    e.stopPropagation();
    toggleMiniMatrixFullscreen();
  });
  container.appendChild(btn);
}

function renderProjectMiniMatrix(projectNodes, rootPath) {
  const container = document.getElementById('mini-matrix');
  if (!container) return;
  _lastMiniProjectNodes = projectNodes;
  _lastMiniRootPath = rootPath || '';
  container.innerHTML = '';
  // Use the *live* container size so fullscreen mode gets the full viewport.
  const w = container.clientWidth || 180;
  const h = container.clientHeight || 100;

  if (!projectNodes || !projectNodes.length) { renderMiniMatrix(); _addMiniMatrixFullscreenBtn(container); return; }

  // Limit to depth ≤ 2, cap at 80 nodes
  const filtered = projectNodes.filter(n => n.depth <= 2).slice(0, 80);

  // Synthetic root node
  const rootName = (rootPath || '').split(/[/\\]/).pop() || 'PROJECT';
  const nodes = [
    { id: '__root__', label: rootName, type: 'core', r: 7, hub: true, path: rootPath },
    ...filtered.map((n, i) => ({
      id: `p-${i}`,
      label: n.name,
      type: n.type === 'dir' ? 'folder' : _miniFileType(n.name),
      r: n.type === 'dir' ? 5 : 3,
      hub: n.type === 'dir',
      path: n.path,
      depth: n.depth,
    })),
  ];

  // Build links: for each node, find closest ancestor in the array
  const links = [];
  for (let i = 1; i < nodes.length; i++) {
    const d = nodes[i].depth;
    if (d === 1) {
      links.push({ source: '__root__', target: nodes[i].id, w: 1.5 });
    } else {
      for (let j = i - 1; j >= 1; j--) {
        if (nodes[j].depth === d - 1) {
          links.push({ source: nodes[j].id, target: nodes[i].id, w: 1 });
          break;
        }
      }
    }
  }

  const svg = d3.select('#mini-matrix').append('svg')
    .attr('width', '100%').attr('height', '100%')
    .style('background', graphTheme().bg);
  const canvas = svg.append('g');

  const zoom = d3.zoom().scaleExtent([0.2, 8]).on('zoom', e => canvas.attr('transform', e.transform));
  svg.call(zoom).on('dblclick.zoom', null);

  const linkSel = canvas.append('g').selectAll('line')
    .data(links).enter().append('line')
    .attr('stroke', graphTheme().miniLink).attr('stroke-width', 0.8).attr('stroke-opacity', 0.7);

  const nodeSel = canvas.append('g').selectAll('g')
    .data(nodes).enter().append('g')
    .style('cursor', 'pointer')
    .on('click', (event, d) => { event.stopPropagation(); _handleMiniNodeClick(d); });

  // Native SVG tooltip — hovering a node tells the Captain it's clickable
  // and shows the full path, since the rendered label is truncated to ~14 chars.
  nodeSel.append('title').text(d => d.path ? `Open: ${d.path}` : `${d.label} — expand full Neural Matrix`);

  // Larger transparent hit target so file nodes (r=3) aren't fiddly to click
  // while the simulation is moving them around.
  nodeSel.append('circle')
    .attr('class', 'hit-target')
    .attr('r', d => d.r + 6)
    .attr('fill', 'transparent')
    .attr('stroke', 'none');

  nodeSel.append('circle')
    .attr('r', d => d.r)
    .attr('fill', d => TYPE_COLOR[d.type] || '#FF9900')
    .attr('fill-opacity', 0.4)
    .attr('stroke', d => TYPE_COLOR[d.type] || '#FF9900')
    .attr('stroke-width', 0.8)
    .attr('pointer-events', 'none');   // hit-target above already catches clicks

  nodeSel.append('text')
    .attr('dy', d => d.r + 9)
    .attr('text-anchor', 'middle')
    .attr('fill', d => TYPE_COLOR[d.type] || '#FF9900')
    .attr('fill-opacity', 0.85)
    .attr('font-family', "'Share Tech Mono', monospace")
    .attr('font-size', d => d.hub ? '7px' : '6px')
    .attr('pointer-events', 'none')
    .text(d => d.label.length > 14 ? d.label.slice(0, 13) + '…' : d.label);

  // Drop the fullscreen toggle on top of the SVG, after rendering so it
  // survives the container.innerHTML = '' at the top of this function.
  _addMiniMatrixFullscreenBtn(container);

  const sim = d3.forceSimulation(nodes)
    .force('link', d3.forceLink(links).id(d => d.id).distance(55).strength(0.5))
    .force('charge', d3.forceManyBody().strength(d => d.hub ? -180 : -80))
    .force('center', d3.forceCenter(w / 2, h / 2))
    .force('collide', d3.forceCollide(d => d.r + 22));

  sim.on('tick', () => {
    linkSel.attr('x1', d => d.source.x).attr('y1', d => d.source.y)
           .attr('x2', d => d.target.x).attr('y2', d => d.target.y);
    nodeSel.attr('transform', d => `translate(${d.x ?? 0},${d.y ?? 0})`);
  });
}

function resetMatrix() {
  playDataSound('engage');
  matrixNodes.forEach(n => { delete n.fx; delete n.fy; delete n.x; delete n.y; delete n.vx; delete n.vy; });
  initMatrix();
}

function zoomMatrix(factor) {
  const state = activeFileGraph();
  if (state?.svg && state.zoom) {
    state.svg.transition().duration(300).call(state.zoom.scaleBy, factor);
    return;
  }
  if (currentMatrixTab !== 'graph') return;
  if (!matrixSvg || !matrixZoom) return;
  matrixSvg.transition().duration(300).call(matrixZoom.scaleBy, factor);
}

function fitMatrix() {
  const state = activeFileGraph();
  if (state?.fit) { state.fit(); return; }
  if (currentMatrixTab !== 'graph') return;
  if (!matrixSvg || !matrixZoom) return;
  const container = document.getElementById('matrix-graph');
  const w = container.clientWidth;
  const h = container.clientHeight;
  matrixSvg.transition().duration(500)
    .call(matrixZoom.transform, d3.zoomIdentity.translate(w / 2, h / 2).scale(0.7));
}

function addMemoryNode() {
  const label = prompt('New memory node label:');
  if (!label) return;
  const id = `mem-${Date.now()}`;
  matrixNodes.push({ id, label: label.toUpperCase(), type: 'memory', r: 9 });
  matrixLinks.push({ source: 'memory-banks', target: id, w: 1.2 });
  document.getElementById('node-count').textContent = `${matrixNodes.length} NODES`;
  document.getElementById('edge-count').textContent = `${matrixLinks.length} CONNECTIONS`;
  renderMainMatrix();
  addLog(`Memory node added: ${label}`);
}

let forceEnabled = true;
function toggleForce() {
  playDataSound('confirm');
  const state = activeFileGraph();
  if (state?.simulation) {
    state.frozen = !state.frozen;
    if (state.frozen) state.simulation.stop();
    else state.simulation.alpha(0.3).restart();
    return;
  }
  if (currentMatrixTab !== 'graph') return;
  forceEnabled = !forceEnabled;
  if (simulation) {
    if (forceEnabled) simulation.alpha(0.3).restart();
    else simulation.stop();
  }
}

// ═══════════════════════════════════════════════════════════
// SKILLS TREE
// ═══════════════════════════════════════════════════════════

// ═══════════════════════════════════════════════════════════
// STANDING ORDERS — recurring duty roster (cron jobs)
// ═══════════════════════════════════════════════════════════
let _editingOrderId = null;

async function refreshStandingOrders() {
  const list = document.getElementById('orders-list');
  if (!list) return;
  list.innerHTML = '<div class="orders-empty">LOADING...</div>';
  try {
    const res = await fetch(`${API_BASE}/standing_orders`);
    const data = await res.json();
    const orders = data.orders || [];
    const countEl = document.getElementById('orders-count');
    if (countEl) countEl.textContent = `${orders.length} ORDER${orders.length === 1 ? '' : 'S'}`;
    if (!orders.length) {
      list.innerHTML = '<div class="orders-empty">NO STANDING ORDERS. Press + NEW ORDER or ask Data to add one.</div>';
      return;
    }
    list.innerHTML = '';
    for (const o of orders) {
      const row = document.createElement('div');
      row.className = 'order-row' + (o.enabled ? '' : ' disabled');
      row.dataset.orderId = o.id;
      const nextTxt = o.next_run ? `NEXT ${new Date(o.next_run * 1000).toLocaleString()}` : '';
      const cronHuman = describeCron(o.cron);
      const hasResult = !!(o.last_result && String(o.last_result).trim());
      const lastTxt = o.last_run
        ? `LAST ${_orderRelTime(o.last_run)}`
        : 'NEVER RUN';
      row.innerHTML = `
        <div class="order-info">
          <div class="order-name">${escapeHtml(o.name)}</div>
          <div class="order-prompt">${escapeHtml(o.prompt)}</div>
        </div>
        <div class="order-cron" title="${escapeHtml(o.cron)}">${escapeHtml(cronHuman.ok ? cronHuman.text.replace(/\.$/, '') : o.cron)}</div>
        <div class="order-next">
          <div>${nextTxt}</div>
          <div class="order-last${o.last_run ? '' : ' never'}"
               ${o.last_run ? `title="${escapeHtml(new Date(o.last_run * 1000).toLocaleString())}"` : ''}>${lastTxt}</div>
        </div>
        <div class="order-actions">
          <button class="order-btn" data-action="toggle">${o.enabled ? 'PAUSE' : 'ENABLE'}</button>
          <button class="order-btn" data-action="run">RUN NOW</button>
          ${hasResult ? '<button class="order-btn" data-action="output">OUTPUT</button>' : ''}
          <button class="order-btn" data-action="edit">EDIT</button>
          <button class="order-btn danger" data-action="delete">DELETE</button>
        </div>
      `;
      row.querySelector('[data-action="toggle"]').onclick = () => _toggleStandingOrder(o.id, !o.enabled);
      row.querySelector('[data-action="run"]').onclick    = () => _runStandingOrderNow(o.id);
      row.querySelector('[data-action="edit"]').onclick   = () => openNewStandingOrderDialog(o);
      row.querySelector('[data-action="delete"]').onclick = () => _deleteStandingOrder(o.id, o.name);
      const outBtn = row.querySelector('[data-action="output"]');
      if (outBtn) outBtn.onclick = () => _showStandingOrderOutput(o);
      list.appendChild(row);
    }
  } catch (e) {
    list.innerHTML = `<div class="orders-empty">ERROR: ${escapeHtml(e.message || String(e))}</div>`;
  }
}

function escapeHtml(s) {
  return String(s || '').replace(/[&<>"']/g, c => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
}

// ── Human-readable cron preview ─────────────────────────────
// Translates a standard 5-field cron expression (min hr dom mon dow)
// into plain English so users don't have to decode raw cron syntax.
const _CRON_DOW  = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const _CRON_MON  = ['January', 'February', 'March', 'April', 'May', 'June',
                    'July', 'August', 'September', 'October', 'November', 'December'];
const _CRON_MACROS = {
  '@yearly':   '0 0 1 1 *',  '@annually': '0 0 1 1 *',
  '@monthly':  '0 0 1 * *',  '@weekly':   '0 0 * * 0',
  '@daily':    '0 0 * * *',  '@midnight': '0 0 * * *',
  '@hourly':   '0 * * * *',
};

function _cronPad(n) { return String(n).padStart(2, '0'); }
function _cronOrdinal(n) {
  const s = ['th', 'st', 'nd', 'rd'], v = n % 100;
  return n + (s[(v - 20) % 10] || s[v] || s[0]);
}
function _cronList(items) {
  if (items.length <= 1) return items.join('');
  return items.slice(0, -1).join(', ') + ' and ' + items[items.length - 1];
}

// Expand one cron field into its matching values, or null if malformed.
function _cronField(raw, min, max, names) {
  let f = String(raw).trim();
  if (!f) return null;
  // Allow three-letter names (JAN, MON, …) in month / weekday fields.
  if (names) {
    f = f.replace(/[a-z]{3,}/gi, (m) => {
      const i = names.findIndex((n) => n.toLowerCase().startsWith(m.toLowerCase()));
      return i === -1 ? m : String(i);
    });
  }
  const values = new Set();
  let stepEvery = null;
  const starStep = f.match(/^\*\/(\d+)$/);
  if (starStep) stepEvery = parseInt(starStep[1], 10);
  for (const part of f.split(',')) {
    if (!part) return null;
    let step = 1, range = part;
    const slash = part.split('/');
    if (slash.length === 2) {
      step = parseInt(slash[1], 10);
      range = slash[0];
      if (!(step >= 1)) return null;
    } else if (slash.length > 2) return null;
    let lo, hi;
    if (range === '*') { lo = min; hi = max; }
    else if (range.includes('-')) {
      const [a, b] = range.split('-');
      lo = parseInt(a, 10); hi = parseInt(b, 10);
    } else {
      lo = parseInt(range, 10);
      hi = slash.length === 2 ? max : lo;   // "5/10" = 5 to max, step 10
    }
    if (!Number.isInteger(lo) || !Number.isInteger(hi)) return null;
    if (lo < min || hi > max || lo > hi) return null;
    for (let v = lo; v <= hi; v += step) values.add(v);
  }
  if (!values.size) return null;
  return { values: [...values].sort((a, b) => a - b), isAll: values.size === (max - min + 1), stepEvery };
}

function describeCron(expr) {
  let s = String(expr || '').trim().toLowerCase();
  if (!s) return { ok: false, text: 'Enter a schedule — e.g. 0 8 * * * (daily at 08:00)' };
  if (_CRON_MACROS[s]) s = _CRON_MACROS[s];
  const parts = s.split(/\s+/);
  if (parts.length !== 5) {
    return { ok: false, text: 'Need 5 fields: minute hour day-of-month month day-of-week' };
  }
  const [minF, hourF, domF, monF, dowF] = parts;
  const mn  = _cronField(minF, 0, 59);
  const hr  = _cronField(hourF, 0, 23);
  const dom = _cronField(domF, 1, 31);
  const mon = _cronField(monF, 1, 12, ['', ..._CRON_MON]);
  let   dow = _cronField(dowF, 0, 7, _CRON_DOW.concat('Sunday'));
  if (!mn || !hr || !dom || !mon || !dow) {
    return { ok: false, text: 'Invalid schedule — check the field values and ranges' };
  }
  // Normalise weekday 7 → 0 (both mean Sunday).
  const dowVals = [...new Set(dow.values.map((d) => d % 7))].sort((a, b) => a - b);
  const dowAll  = dowVals.length === 7;

  // Day-of-week phrase (e.g. "on weekdays", "every Monday").
  const dowPhrase = () => {
    const set = dowVals.join(',');
    if (set === '1,2,3,4,5') return 'on weekdays';
    if (set === '0,6') return 'on weekends';
    return 'on ' + _cronList(dowVals.map((d) => _CRON_DOW[d]));
  };
  const domPhrase = () => 'on the ' + _cronList(dom.values.map(_cronOrdinal)) + ' of the month';
  const monPhrase = () => ' in ' + _cronList(mon.values.map((m) => _CRON_MON[m - 1]));

  const dayBits = [];
  if (!dowAll) dayBits.push(dowPhrase());
  if (!dom.isAll) dayBits.push(domPhrase());
  const daySuffix = (dayBits.length ? ' ' + dayBits.join(' and ') : '') + (mon.isAll ? '' : monPhrase());

  let base;
  if (hr.isAll) {
    // Sub-hourly / hourly schedules.
    if (mn.isAll) base = 'Every minute';
    else if (mn.stepEvery) base = `Every ${mn.stepEvery} minutes`;
    else if (mn.values.length === 1) {
      base = mn.values[0] === 0 ? 'Every hour, on the hour'
                                : `At ${_cronPad(mn.values[0])} minutes past every hour`;
    } else base = `At minutes ${_cronList(mn.values.map(_cronPad))} past every hour`;
    return { ok: true, text: base + daySuffix + '.' };
  }

  // Specific hour(s).
  if (mn.values.length === 1 && !mn.stepEvery) {
    const m = mn.values[0];
    const times = hr.values.map((h) => `${_cronPad(h)}:${_cronPad(m)}`);
    const lead = dayBits.length ? '' : 'Every day ';
    base = `${lead}at ${_cronList(times)}`;
    // When a day constraint exists, phrase it as the subject: "On weekdays at 08:30".
    if (dayBits.length) {
      base = _cronList(dayBits) + ' at ' + _cronList(times);
      base = base.charAt(0).toUpperCase() + base.slice(1);
    } else {
      base = base.charAt(0).toUpperCase() + base.slice(1);
    }
    return { ok: true, text: base + (mon.isAll ? '' : monPhrase()) + '.' };
  }

  // Fallback: minute + hour both multi-valued.
  const mDesc = mn.isAll ? 'every minute' : (mn.stepEvery ? `every ${mn.stepEvery} min` : `minutes ${_cronList(mn.values.map(_cronPad))}`);
  const hDesc = `hours ${_cronList(hr.values.map(_cronPad))}`;
  base = `At ${mDesc} of ${hDesc}`;
  return { ok: true, text: base + daySuffix + (mon.isAll ? '' : monPhrase()) + '.' };
}

function _updateCronPreview() {
  const el = document.getElementById('orders-cron-preview');
  const input = document.getElementById('orders-field-cron');
  if (!el || !input) return;
  const res = describeCron(input.value);
  el.textContent = res.text;
  el.classList.toggle('invalid', !res.ok);
  el.classList.toggle('valid', res.ok);
}

function openNewStandingOrderDialog(existing) {
  _editingOrderId = existing?.id || null;
  document.getElementById('orders-dialog-title').textContent =
    existing ? `EDIT ORDER — ${existing.name}` : 'NEW STANDING ORDER';
  document.getElementById('orders-field-name').value     = existing?.name    || '';
  document.getElementById('orders-field-cron').value     = existing?.cron    || '0 8 * * *';
  document.getElementById('orders-field-prompt').value   = existing?.prompt  || '';
  document.getElementById('orders-field-enabled').checked = existing ? !!existing.enabled : true;
  document.getElementById('orders-field-notify').checked  = existing ? !!existing.notify_telegram : false;
  const provSel = document.getElementById('orders-field-provider');
  const orderSel = existing?.provider || _lastKnownActiveProvider;
  provSel.innerHTML = (_providersCache.length ? _providersCache.filter(p => !p.hidden || p.id === orderSel)
                                              : [{ id: 'claude-cli', label: 'claude-cli', available: true }])
    .map(p => `<option value="${p.id}"${(existing?.provider || _lastKnownActiveProvider) === p.id ? ' selected' : ''}${p.available ? '' : ' disabled'}>${p.available ? p.label : p.label + ' — n/a'}</option>`)
    .join('');
  document.getElementById('orders-dialog').classList.remove('hidden');

  // Wire the live cron preview + quick presets (once).
  const cronInput = document.getElementById('orders-field-cron');
  if (cronInput && !cronInput._cronPreviewWired) {
    cronInput._cronPreviewWired = true;
    cronInput.addEventListener('input', _updateCronPreview);
    const presets = document.getElementById('orders-cron-presets');
    if (presets) {
      presets.addEventListener('click', (e) => {
        const btn = e.target.closest('.orders-cron-preset');
        if (!btn) return;
        cronInput.value = btn.dataset.cron;
        _updateCronPreview();
        cronInput.focus();
      });
    }
  }
  _updateCronPreview();
}

function closeStandingOrderDialog() {
  document.getElementById('orders-dialog').classList.add('hidden');
  _editingOrderId = null;
}

async function saveStandingOrderDialog() {
  const payload = {
    name:            document.getElementById('orders-field-name').value.trim(),
    cron:            document.getElementById('orders-field-cron').value.trim(),
    prompt:          document.getElementById('orders-field-prompt').value.trim(),
    provider:        document.getElementById('orders-field-provider').value,
    enabled:         document.getElementById('orders-field-enabled').checked,
    notify_telegram: document.getElementById('orders-field-notify').checked,
  };
  if (!payload.name || !payload.cron || !payload.prompt) {
    addLog('Standing order: name, cron, and prompt are required.');
    return;
  }
  const url = _editingOrderId
    ? `${API_BASE}/standing_orders/${encodeURIComponent(_editingOrderId)}`
    : `${API_BASE}/standing_orders`;
  try {
    const res = await fetch(url, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (data.error) { addLog('Standing order save failed: ' + data.error); return; }
    addLog(`Standing order ${_editingOrderId ? 'updated' : 'created'}: ${payload.name}`);
    closeStandingOrderDialog();
    refreshStandingOrders();
  } catch (e) {
    addLog('Standing order save error: ' + e.message);
  }
}

async function _toggleStandingOrder(id, enabled) {
  await fetch(`${API_BASE}/standing_orders/${encodeURIComponent(id)}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ enabled }),
  });
  refreshStandingOrders();
}

async function _runStandingOrderNow(id) {
  addLog('Running standing order now...');
  await fetch(`${API_BASE}/standing_orders/${encodeURIComponent(id)}/run`, { method: 'POST' });
  refreshStandingOrders();
}

// Compact relative time for a standing order's last run (e.g. "3m ago", "2h ago").
function _orderRelTime(epochSec) {
  if (!epochSec) return '';
  const diff = Date.now() / 1000 - epochSec;
  if (diff < 0) return 'just now';
  if (diff < 60) return 'just now';
  if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
  if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
  if (diff < 604800) return `${Math.floor(diff / 86400)}d ago`;
  return new Date(epochSec * 1000).toLocaleDateString();
}

// Show the most recent output captured from a standing order's last run.
function _showStandingOrderOutput(order) {
  document.getElementById('order-output-dialog')?.remove();
  const when = order.last_run
    ? new Date(order.last_run * 1000).toLocaleString()
    : 'unknown time';
  const result = String(order.last_result || '').trim() || '(no output captured)';
  const overlay = document.createElement('div');
  overlay.id = 'order-output-dialog';
  overlay.className = 'orders-dialog';
  overlay.innerHTML = `
    <div class="orders-dialog-card order-output-card">
      <div class="orders-dialog-title">LAST OUTPUT — ${escapeHtml(order.name)}</div>
      <div class="order-output-meta">RAN ${escapeHtml(when)}</div>
      <pre class="order-output-body"></pre>
      <div class="orders-dialog-actions">
        <button class="data-btn-sm blue" data-action="copy">COPY</button>
        <button class="data-btn-sm orange" data-action="close">CLOSE</button>
      </div>
    </div>
  `;
  overlay.querySelector('.order-output-body').textContent = result;
  const close = () => overlay.remove();
  overlay.addEventListener('click', (e) => { if (e.target === overlay) close(); });
  overlay.querySelector('[data-action="close"]').onclick = close;
  overlay.querySelector('[data-action="copy"]').onclick = async (e) => {
    try {
      await navigator.clipboard.writeText(result);
      e.target.textContent = 'COPIED';
      setTimeout(() => { if (e.target) e.target.textContent = 'COPY'; }, 1200);
    } catch (_) { /* clipboard unavailable */ }
  };
  const onKey = (e) => { if (e.key === 'Escape') { close(); document.removeEventListener('keydown', onKey); } };
  document.addEventListener('keydown', onKey);
  (document.querySelector('#panel-orders') || document.body).appendChild(overlay);
}

async function _deleteStandingOrder(id, name) {
  if (!confirm(`Delete standing order "${name}"?`)) return;
  await fetch(`${API_BASE}/standing_orders/${encodeURIComponent(id)}/delete`, { method: 'POST' });
  addLog(`Standing order deleted: ${name}`);
  refreshStandingOrders();
}

// ═══════════════════════════════════════════════════════════
// SKILLS PANEL (legacy — page removed from nav, function kept for safety)
// ═══════════════════════════════════════════════════════════

let skillsInitialized = false;

async function initSkills() {
  skillsInitialized = true;
  const container = document.getElementById('skills-tree');
  container.innerHTML = '<div class="memory-loading">SCANNING NEURAL SUBROUTINES...</div>';

  let toolData = null, cliData = null;
  try {
    const [r1, r2] = await Promise.all([
      fetch(`${API_BASE}/skills`),
      fetch(`${API_BASE}/skills-full`),
    ]);
    toolData = await r1.json();
    cliData  = await r2.json();
  } catch (e) {
    container.innerHTML = '<div class="memory-loading">BRIDGE OFFLINE — CANNOT LOAD SKILLS</div>';
    return;
  }

  container.innerHTML = '';

  // ── Controls bar ───────────────────────────────────────
  const controls = document.createElement('div');
  controls.className = 'matrix-controls';
  const btnFolder  = document.createElement('button');
  btnFolder.className = 'data-btn-sm orange';
  btnFolder.textContent = '📂 SKILLS FOLDER';
  btnFolder.onclick = () => openPath(toolData.skills_dir || '');
  const btnBridge  = document.createElement('button');
  btnBridge.className = 'data-btn-sm yellow';
  btnBridge.textContent = '⚙️ BRIDGE CODE';
  btnBridge.onclick = () => openPath(toolData.bridge_path || '');
  const btnRefresh = document.createElement('button');
  btnRefresh.className = 'data-btn-sm blue';
  btnRefresh.textContent = '↺ REFRESH';
  btnRefresh.onclick = () => initSkills();
  controls.append(btnFolder, btnBridge, btnRefresh);
  container.appendChild(controls);

  // ── Section: API Mode Tools ────────────────────────────
  const apiHeader = document.createElement('div');
  apiHeader.className = 'skills-section-header';
  apiHeader.innerHTML = '<span class="pill orange" style="font-size:11px;padding:3px 10px;">API MODE</span> ACTIVE BRIDGE TOOLS';
  container.appendChild(apiHeader);

  const toolList = toolData.tools || [];
  const apiCats = {};
  toolList.forEach(t => {
    if (!apiCats[t.category]) apiCats[t.category] = [];
    apiCats[t.category].push(t);
  });
  const apiGrid = document.createElement('div');
  apiGrid.className = 'skills-grid';
  let delay = 0;
  Object.entries(apiCats).forEach(([cat, tools]) => {
    const h = document.createElement('div');
    h.className = 'skill-category-header';
    h.textContent = `◆ ${cat}`;
    apiGrid.appendChild(h);
    tools.forEach(tool => {
      const card = document.createElement('div');
      card.className = 'skill-card';
      card.style.animationDelay = `${delay}ms`;
      card.innerHTML = `<div class="skill-icon">${tool.icon}</div>
        <div class="skill-name">${tool.display}</div>
        <div class="skill-desc">${tool.desc}</div>`;
      card.onclick = () => {
        showPanel('chat');
        document.getElementById('chat-input').value = `Tell me about your ${tool.display} capability and how I can use it.`;
        setTimeout(sendMessage, 100);
      };
      apiGrid.appendChild(card);
      delay += 40;
    });
  });
  container.appendChild(apiGrid);

  // ── Section: CLI Skill Library ─────────────────────────
  const cliHeader = document.createElement('div');
  cliHeader.className = 'skills-section-header';
  cliHeader.style.marginTop = '24px';
  const categories = cliData.categories || [];
  const totalCli = categories.reduce((s, c) => s + c.skill_count, 0);
  cliHeader.innerHTML = `<span class="pill blue" style="font-size:11px;padding:3px 10px;">CLI MODE</span> HERMES SKILL LIBRARY — ${categories.length} CATEGORIES · ${totalCli} SKILLS`;
  container.appendChild(cliHeader);

  const cliContainer = document.createElement('div');
  cliContainer.className = 'cli-skills-container';

  categories.forEach(cat => {
    const catBlock = document.createElement('div');
    catBlock.className = 'cli-category-block';

    const catHeader = document.createElement('div');
    catHeader.className = 'cli-category-header';
    catHeader.innerHTML = `
      <span class="cli-cat-name">◆ ${cat.display.toUpperCase()}</span>
      <span class="cli-cat-count">${cat.skill_count} skills</span>
      <span class="cli-cat-chevron">▶</span>`;
    catBlock.appendChild(catHeader);

    const skillList = document.createElement('div');
    skillList.className = 'cli-skill-list hidden';
    cat.skills.forEach(skill => {
      const row = document.createElement('div');
      row.className = 'cli-skill-row';
      row.innerHTML = `
        <span class="cli-skill-name">${skill.display}</span>
        <span class="cli-skill-desc">${skill.description || '—'}</span>
        ${skill.has_skill_md ? '<span class="cli-skill-badge">SKILL.MD</span>' : ''}`;
      row.onclick = () => openSkillViewer(cat.name, skill);
      skillList.appendChild(row);
    });
    catBlock.appendChild(skillList);

    catHeader.onclick = () => {
      const open = !skillList.classList.contains('hidden');
      skillList.classList.toggle('hidden', open);
      catHeader.querySelector('.cli-cat-chevron').textContent = open ? '▶' : '▼';
      catBlock.classList.toggle('open', !open);
    };

    cliContainer.appendChild(catBlock);
  });
  container.appendChild(cliContainer);

  const totalTools = toolList.length;
  document.getElementById('skill-count').textContent = `${totalTools} TOOLS · ${totalCli} CLI`;
  // skill-pct lived in the removed right-rail SYSTEM VITALS widget; guard it.
  const skillPctEl = document.getElementById('skill-pct');
  if (skillPctEl) skillPctEl.textContent = totalTools;
  addLog(`Skills loaded: ${totalTools} API tools, ${totalCli} CLI skills`);
}

// ── Skill viewer / editor ─────────────────────────────────
let _skillViewerCat = '', _skillViewerName = '';

async function openSkillViewer(category, skill) {
  const viewer = document.getElementById('skill-viewer');
  const title  = document.getElementById('skill-viewer-title');
  const content = document.getElementById('skill-viewer-content');
  const textarea = document.getElementById('skill-viewer-editor');
  const saveBtn  = document.getElementById('skill-viewer-save');
  const editBtn  = document.getElementById('skill-viewer-edit');

  title.textContent = `◆ ${category.toUpperCase()} / ${skill.display.toUpperCase()}`;
  content.textContent = 'LOADING...';
  textarea.classList.add('hidden');
  saveBtn.classList.add('hidden');
  editBtn.textContent = 'EDIT';
  viewer.classList.remove('hidden');
  document.getElementById('skills-tree').style.display = 'none';

  _skillViewerCat  = category;
  _skillViewerName = skill.name;

  if (!skill.has_skill_md) {
    content.textContent = '(No skill.md found for this skill)';
    return;
  }

  try {
    const res = await fetch(`${API_BASE}/skill-content?category=${encodeURIComponent(category)}&name=${encodeURIComponent(skill.name)}`);
    const data = await res.json();
    content.textContent = data.content || '(empty)';
    textarea.value = data.content || '';
  } catch (e) {
    content.textContent = 'Error loading skill content.';
  }
}

function closeSkillViewer() {
  document.getElementById('skill-viewer').classList.add('hidden');
  document.getElementById('skills-tree').style.display = '';
}

function toggleSkillEdit() {
  const content  = document.getElementById('skill-viewer-content');
  const textarea = document.getElementById('skill-viewer-editor');
  const saveBtn  = document.getElementById('skill-viewer-save');
  const editBtn  = document.getElementById('skill-viewer-edit');
  const editing  = !textarea.classList.contains('hidden');
  if (editing) {
    // Switch back to view
    content.textContent = textarea.value;
    content.classList.remove('hidden');
    textarea.classList.add('hidden');
    saveBtn.classList.add('hidden');
    editBtn.textContent = 'EDIT';
  } else {
    // Switch to edit
    textarea.value = content.textContent;
    content.classList.add('hidden');
    textarea.classList.remove('hidden');
    saveBtn.classList.remove('hidden');
    editBtn.textContent = 'CANCEL';
  }
}

async function saveSkillContent() {
  const textarea = document.getElementById('skill-viewer-editor');
  const content  = document.getElementById('skill-viewer-content');
  const saveBtn  = document.getElementById('skill-viewer-save');
  saveBtn.textContent = 'SAVING...';
  saveBtn.disabled = true;
  try {
    const res = await fetch(`${API_BASE}/skill-save`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ category: _skillViewerCat, name: _skillViewerName, content: textarea.value }),
    });
    const data = await res.json();
    if (data.saved) {
      content.textContent = textarea.value;
      content.classList.remove('hidden');
      textarea.classList.add('hidden');
      saveBtn.classList.add('hidden');
      document.getElementById('skill-viewer-edit').textContent = 'EDIT';
      addLog(`Skill saved: ${_skillViewerCat}/${_skillViewerName}`);
    } else {
      addLog('Save failed: ' + (data.error || 'unknown error'));
    }
  } catch (e) {
    addLog('Save error: ' + e.message);
  }
  saveBtn.textContent = 'SAVE';
  saveBtn.disabled = false;
}

// ═══════════════════════════════════════════════════════════
// MEMORY PANEL
// ═══════════════════════════════════════════════════════════

let memoryInitialized = false;

const MEMORY_DATA = [
  {
    section: 'IDENTITY',
    entries: [
      'Designation: D.A.T.A, Dashboard for Agentic Thought and Action',
      'Role: self-hosted AI operations dashboard',
      'Primary directive: Assist the Captain with rigorous, complete work',
    ]
  },
  {
    section: 'CAPTAIN PROFILE',
    entries: [
      'Address as: Captain (primary), Sir (alternate)',
      'Prefers concise, actionable responses',
      'Profile and preferences live in persistent memory',
    ]
  },
  {
    section: 'OPERATING PROTOCOLS',
    entries: [
      'Verify before answering — read real files, run real commands',
      'Reference past sessions via the Memory Banks recall index',
      'Say plainly what is known and what is not',
    ]
  },
  {
    section: 'SYSTEM CONFIGURATION',
    entries: [
      'LLM: your configured provider (Claude CLI by default)',
      'Memory: per-user persistent memory + searchable archive',
      'Crew: Data (the main computer) + 10 specialist agents it can summon',
    ]
  },
];

function initMemory() {
  memoryInitialized = true;
  const container = document.getElementById('memory-content');
  container.innerHTML = '';

  MEMORY_DATA.forEach(section => {
    const title = document.createElement('div');
    title.className = 'memory-section-title';
    title.textContent = `◆ ${section.section}`;
    container.appendChild(title);

    section.entries.forEach(entry => {
      const el = document.createElement('div');
      el.className = 'memory-entry';
      el.textContent = `▸ ${entry}`;
      container.appendChild(el);
    });
  });

  // Try to load live memory from bridge
  fetch(`${API_BASE}/memory`)
    .then(r => r.json())
    .then(data => {
      if (data.content) {
        const liveTitle = document.createElement('div');
        liveTitle.className = 'memory-section-title';
        liveTitle.textContent = '◆ LIVE NEURAL LOGS';
        container.appendChild(liveTitle);

        const pre = document.createElement('div');
        pre.className = 'memory-entry';
        pre.style.whiteSpace = 'pre-wrap';
        pre.textContent = data.content;
        container.appendChild(pre);
      }
    })
    .catch(() => {/* bridge offline, local data only */});
}

// ═══════════════════════════════════════════════════════════
// MATRIX SUB-TABS
// ═══════════════════════════════════════════════════════════

let currentMatrixTab = 'docs';
let computerInitialized = false;
let computerStack = [];  // directory history for "UP" navigation
let _computerLoadId = 0;
let _matrixPulseTimer = null;
let _matrixViewPreference = null;
const _fileGraphStates = new WeakMap();

function getMatrixView(tab = currentMatrixTab) {
  return _matrixViewPreference || (tab === 'docs' ? 'grid' : 'graph');
}

function matrixViewStorageKey() {
  return 'data.matrixView.v1:' + (_activeCaptain || 'default');
}

function loadMatrixViewPreference() {
  try {
    const saved = localStorage.getItem(matrixViewStorageKey());
    _matrixViewPreference = ['grid', 'graph'].includes(saved) ? saved : null;
  } catch (_) { _matrixViewPreference = null; }
  applyMatrixView();
}

function setMatrixView(view) {
  if (!['grid', 'graph'].includes(view)) return;
  _matrixViewPreference = view;
  try { localStorage.setItem(matrixViewStorageKey(), view); } catch (_) {}
  playDataSound('confirm');
  applyMatrixView();
}

function activeFileGraph() {
  const container = document.querySelector(`#msub-${currentMatrixTab} [data-file-graph]`);
  return container && _fileGraphStates.get(container);
}

function stopFileGraph(container) {
  const state = _fileGraphStates.get(container);
  if (state?.simulation) state.simulation.stop();
  if (state?.timer) clearTimeout(state.timer);
  if (state?.svg) state.svg.interrupt();
}

function applyMatrixView() {
  const tab = currentMatrixTab;
  const view = getMatrixView(tab);
  const panel = document.getElementById(`msub-${tab}`);
  if (!panel) return;
  panel.dataset.matrixView = view;
  document.querySelectorAll('button[data-matrix-view]').forEach(button => {
    button.setAttribute('aria-pressed', String(button.dataset.matrixView === view));
  });
  if (tab === 'docs') {
    document.getElementById('docs-project-grid').style.display = view === 'grid' ? '' : 'none';
    document.getElementById('docs-graph').style.display = view === 'graph' ? '' : 'none';
    if (docsSimulation) docsSimulation.stop();
    if (view === 'graph' && docsLoaded) renderDocsGraph();
  } else if (tab === 'graph') {
    if (matrixInitialized && matrixNodes.length) renderMainMatrix();
  } else {
    const container = panel.querySelector('[data-file-graph]');
    const state = container && _fileGraphStates.get(container);
    if (state) renderComputerGraph(state.nodes, state.links, state.path, container, state.highlightName);
  }
}

function renderMatrixCards(container, nodes, onOpen, highlightName = null) {
  container.replaceChildren();
  const entries = [...nodes].sort((a, b) => Number(!!b.hub) - Number(!!a.hub) ||
    String(a.label).localeCompare(String(b.label), undefined, { numeric: true, sensitivity: 'base' }));
  if (!entries.length) {
    const empty = document.createElement('div');
    empty.className = 'matrix-grid-empty';
    empty.textContent = 'No items to display.';
    container.appendChild(empty);
    return;
  }
  entries.forEach(node => {
    const card = document.createElement(node.path ? 'button' : 'div');
    card.className = 'matrix-file-card';
    card.dataset.nodeId = node.id;
    if (node.path) {
      card.type = 'button';
      card.title = node.path;
      card.addEventListener('click', () => onOpen(node));
    }
    const kind = document.createElement('span');
    kind.className = 'matrix-file-kind';
    kind.textContent = node.hub
      ? (String(node.id).startsWith('drive-') ? 'DRIVE' : node.type === 'core' ? 'ROOT' : 'FOLDER')
      : (node.ext || node.type || 'FILE').toUpperCase();
    const name = document.createElement('span');
    name.className = 'matrix-file-name';
    name.textContent = node.label;
    const detail = document.createElement('span');
    detail.className = 'matrix-file-path';
    detail.textContent = node.extra || node.path || '';
    card.append(kind, name, detail);
    if (highlightName && (node.label === highlightName || node.path?.split(/[/\\]/).pop() === highlightName)) {
      card.classList.add('is-highlighted');
      requestAnimationFrame(() => card.scrollIntoView({ block: 'nearest' }));
    }
    container.appendChild(card);
  });
}

function openMatrixFileNode(node) {
  if (!node.path) return;
  if (node.hub) {
    computerInitialized = true;
    if (currentMatrixTab !== 'computer') switchMatrixTab('computer');
    loadComputerDir(node.path);
  } else {
    openPath(node.path);
    addLog(`Opening: ${node.label}`);
  }
}

function switchMatrixTab(tab) {
  playDataSound('confirm');
  currentMatrixTab = tab;
  document.querySelectorAll('.matrix-tab').forEach(t => t.classList.remove('active'));
  document.querySelectorAll('.matrix-subpanel').forEach(p => p.classList.remove('active'));
  document.getElementById(`mtab-${tab}`)?.classList.add('active');
  document.getElementById(`msub-${tab}`)?.classList.add('active');

  const titles = {
    docs:     'COMPUTER CORES — DOCUMENTS · PROJECT LAUNCHER',
    graph:    'COMPUTER CORES — NEURAL MATRIX',
    computer: 'COMPUTER CORES — SHIP\'S COMPUTER',
  };
  let title = titles[tab];
  if (!title && tab.startsWith('ws')) {
    const wsId = parseInt(tab.slice(2));
    const ws = _workspaces.get(wsId);
    title = ws ? `COMPUTER CORES — ${ws.name.toUpperCase()}` : 'COMPUTER CORES — PROJECT';
  }
  document.getElementById('matrix-panel-title').textContent = title || 'COMPUTER CORES';

  if (tab === 'docs') loadDocsProjects();
  if (tab === 'computer' && !computerInitialized) initShipsComputer();
  // The Neural Matrix graph is often first built while its tab is
  // hidden, so its force layout settles unseen. Re-seed node positions and
  // redraw on entry so the nodes visibly fan out, like the other graphs.
  if (tab === 'graph' && matrixNodes.length) {
    matrixNodes.forEach(n => { delete n.fx; delete n.fy; delete n.x; delete n.y; delete n.vx; delete n.vy; });
  }
  applyMatrixView();
}


// ── DOCUMENTS — project launcher (default matrix tab) ────────
// Lists the project folders under the Captain's Documents directory as
// clickable cards. Selecting one opens a fresh workspace tab rooted in
// that folder plus a new com window — via openProjectWorkspace().
// Empty = let the bridge fall back to its project dir (the DATA install folder).
const DOCS_ROOT = '';
let docsLoaded = false;
let docsFolders = [];

async function loadDocsProjects(force = false) {
  if (docsLoaded && !force) return;
  const grid = document.getElementById('docs-project-grid');
  if (!grid) return;
  grid.innerHTML = '<div class="docs-empty">SCANNING DOCUMENTS…</div>';
  try {
    const res = await fetch(`${API_BASE}/files?dir=${encodeURIComponent(DOCS_ROOT)}&depth=1`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    // Show the actual scan root the bridge resolved (defaults to ~/Documents)
    const pathLbl = document.getElementById('docs-path-label');
    if (pathLbl && data.root) pathLbl.textContent = data.root;
    const folders = (data.nodes || [])
      .filter(n => n.type === 'folder' && n.depth === 1)
      .sort((a, b) => a.label.toLowerCase().localeCompare(b.label.toLowerCase()));
    docsFolders = folders;
    docsLoaded = true;
    if (!folders.length) {
      grid.innerHTML = '<div class="docs-empty">No project folders found.</div>';
      if (getMatrixView('docs') === 'graph') renderDocsGraph();
      return;
    }
    grid.innerHTML = '';
    folders.forEach(f => {
      const card = document.createElement('button');
      card.className = 'docs-project-card';
      card.title = f.path;
      card.innerHTML = `
        <span class="docs-card-name"><span class="docs-card-icon">▣</span>${escapeHtml(f.label)}</span>
        <span class="docs-card-path">${escapeHtml(f.path)}</span>`;
      card.addEventListener('click', () => openDocsProject(f.path, f.label));
      grid.appendChild(card);
    });
    docsLoaded = true;
    if (getMatrixView('docs') === 'graph') renderDocsGraph();
    addLog(`Documents: ${folders.length} projects available`);
  } catch (e) {
    grid.innerHTML = '<div class="docs-empty">Could not scan Documents — bridge offline?</div>';
    document.getElementById('docs-graph').innerHTML = grid.innerHTML;
    docsLoaded = false;
    addLog('Documents scan failed: ' + e.message);
  }
}


// -- DOCUMENTS -- view toggle: card grid <-> node graph -----
// The card grid stays the default. The graph is the same force-directed
// style as the Neural Matrix / Ship's Computer graphs: a central
// DOCUMENTS hub with every project folder fanned out around it.
let docsSvg = null, docsZoom = null, docsSimulation = null;

function toggleDocsView() {
  setMatrixView(getMatrixView('docs') === 'grid' ? 'graph' : 'grid');
}

function renderDocsGraph() {
  const container = document.getElementById('docs-graph');
  if (!container) return;
  if (docsSimulation) docsSimulation.stop();
  const folders = docsFolders;
  if (!folders.length) {
    container.innerHTML = '<div class="docs-empty">No project folders found.</div>';
    return;
  }
  container.innerHTML = '';

  // Central DOCUMENTS hub + one node per project folder.
  const nodes = [{ id: '__docs_root__', label: 'DOCUMENTS', hub: true, r: 20 }];
  const links = [];
  folders.forEach((f, i) => {
    const id = `docnode-${i}`;
    nodes.push({ id, label: f.label, path: f.path, r: 11 });
    links.push({ source: '__docs_root__', target: id });
  });

  const W = container.clientWidth  || 900;
  const H = container.clientHeight || 500;

  docsSvg = d3.select(container).append('svg')
    .attr('width', '100%').attr('height', '100%')
    .style('background', graphTheme().bgFlat);
  const g = docsSvg.append('g');
  docsZoom = d3.zoom().scaleExtent([0.15, 6])
    .on('zoom', e => g.attr('transform', e.transform));
  docsSvg.call(docsZoom).on('dblclick.zoom', null);

  docsSimulation = d3.forceSimulation(nodes)
    .force('link',   d3.forceLink(links).id(d => d.id).distance(d => d.source.hub ? 150 : 110))
    .force('charge', d3.forceManyBody().strength(d => d.hub ? -900 : -340).distanceMax(600))
    .force('center', d3.forceCenter(W / 2, H / 2))
    .force('collide', d3.forceCollide(d => (d.r || 10) + 20));

  const link = g.append('g').selectAll('line').data(links).join('line')
    .attr('stroke', graphTheme().docsLink).attr('stroke-width', 1.4);

  const node = g.append('g').selectAll('g').data(nodes).join('g')
    .style('cursor', d => d.hub ? 'default' : 'pointer')
    .call(d3.drag()
      .on('start', (e, d) => { if (!e.active) docsSimulation.alphaTarget(0.3).restart(); d.fx = d.x; d.fy = d.y; })
      .on('drag',  (e, d) => { d.fx = e.x; d.fy = e.y; })
      .on('end',   (e, d) => { if (!e.active) docsSimulation.alphaTarget(0); d.fx = null; d.fy = null; }))
    .on('click', (e, d) => {
      e.stopPropagation();
      if (!d.hub && d.path) openDocsProject(d.path, d.label);
    });

  node.append('circle')
    .attr('r', d => d.r || 10)
    .attr('fill', d => (d.hub ? graphTheme().docsHub : graphTheme().docsNode) + '22')
    .attr('stroke', d => d.hub ? graphTheme().docsHub : graphTheme().docsNode)
    .attr('stroke-width', 1.5);

  node.append('text')
    .attr('dy', d => (d.r || 10) + 12)
    .attr('text-anchor', 'middle')
    .attr('font-family', 'Share Tech Mono, monospace')
    .attr('font-size', d => d.hub ? '10px' : '8px')
    .attr('fill', d => d.hub ? graphTheme().docsHub : graphTheme().docsLabel)
    .text(d => d.label.length > 18 ? d.label.slice(0, 16) + '…' : d.label);

  docsSimulation.on('tick', () => {
    link.attr('x1', d => d.source.x).attr('y1', d => d.source.y)
        .attr('x2', d => d.target.x).attr('y2', d => d.target.y);
    node.attr('transform', d => `translate(${d.x},${d.y})`);
  });

  addLog(`Documents graph: ${folders.length} projects mapped`);
}

function openDocsProject(path, name) {
  playDataSound('engage');
  addLog(`Opening project: ${name}`);
  // A pristine main channel (no project attached, nothing sent yet) adopts
  // the first DOCUMENTS click — the main window re-roots to that folder
  // instead of spawning a second pane. Once the main chat has been used or
  // a project already owns it, every click opens a new window as before.
  const adoptMain = !_mainProjectSet && !_mainChatUsed;
  openProjectWorkspace(path, { forceNewPane: !adoptMain });
}

// ── DOCUMENTS — create a new project folder from the dashboard ──
// Prompts for a name, asks the bridge to mkdir it under the Documents scan
// root, then refreshes the grid and opens the fresh folder as a workspace.
async function createDocsFolder() {
  const name = (prompt('New project folder name:') || '').trim();
  if (!name) return;
  if (name === '.' || name === '..' || /[/\\:*?"<>|]/.test(name)) {
    addLog('Invalid folder name — no slashes or special characters.');
    return;
  }
  playDataSound('engage');
  addLog(`Creating project folder: ${name}`);
  try {
    const res = await fetch(`${API_BASE}/create-folder`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, parent: DOCS_ROOT }),
    });
    const data = await res.json();
    if (!res.ok || data.error) {
      addLog('Create folder failed: ' + (data.error || `HTTP ${res.status}`));
      return;
    }
    addLog(`Created ${data.path}`);
    await loadDocsProjects(true);            // refresh grid so the new card shows
    openDocsProject(data.path, data.name);   // open it as a workspace
  } catch (e) {
    addLog('Create folder failed: ' + e.message);
  }
}

// Refresh whichever matrix sub-tab is currently active.
async function refreshCurrentMatrix() {
  const tab = currentMatrixTab;
  playDataSound('engage');
  addLog(`Refreshing matrix: ${tab}`);
  if (tab === 'docs') {
    await loadDocsProjects(true);
    return;
  }
  if (tab === 'graph') {
    await initMatrix();
    return;
  }
  if (tab === 'computer') {
    const cur = computerStack[computerStack.length - 1] || COMPUTER_HOME;
    await loadComputerDir(cur);
    return;
  }
  if (tab.startsWith('ws')) {
    const wsId = parseInt(tab.slice(2));
    const ws = _workspaces.get(wsId);
    if (!ws) return;
    try {
      const res = await fetch(`${API_BASE}/project`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ path: ws.path }),
      });
      const data = await res.json();
      if (data.error) { addLog('Refresh failed: ' + data.error); return; }
      ws.projectNodes = data.nodes || [];
      loadProjectGraph(wsId, ws.path, ws.projectNodes);
      if (ws.isMain) renderProjectMiniMatrix(ws.projectNodes, ws.path);
    } catch (e) {
      addLog('Refresh error: ' + e.message);
    }
  }
}

// ── SHIP'S COMPUTER ──────────────────────────────────────────

const COMPUTER_HOME = 'THIS_PC';

async function initShipsComputer() {
  computerInitialized = true;
  await loadComputerDir(COMPUTER_HOME);
}

async function loadComputerDir(dirPath, highlightName = null) {
  const graphEl = document.getElementById('computer-graph');
  const loadId = ++_computerLoadId;
  stopFileGraph(graphEl);
  _fileGraphStates.delete(graphEl);
  graphEl.classList.remove('matrix-card-grid');
  const label = dirPath === COMPUTER_HOME ? 'THIS PC' : dirPath;
  graphEl.innerHTML = `<div class="matrix-loading">
    <div class="loading-spinner"></div>
    <div>SCANNING ${escapeHtml(label)}...</div>
  </div>`;

  try {
    let data;
    if (dirPath === COMPUTER_HOME) {
      const res = await fetch(`${API_BASE}/drives`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      data = await res.json();
    } else {
      const res = await fetch(`${API_BASE}/files?dir=${encodeURIComponent(dirPath)}&depth=1`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      data = await res.json();
    }
    if (loadId !== _computerLoadId) return;
    if (!Array.isArray(data.nodes) || !Array.isArray(data.links)) throw new Error(data.error || 'Invalid file listing');
    const previousIndex = computerStack.lastIndexOf(dirPath);
    if (previousIndex >= 0) computerStack = computerStack.slice(0, previousIndex + 1);
    else computerStack.push(dirPath);
    updateComputerBreadcrumb(dirPath);
    renderComputerGraph(data.nodes, data.links, dirPath, graphEl, highlightName);
    addLog(`File browser: ${label}`);
  } catch (e) {
    if (loadId !== _computerLoadId) return;
    graphEl.innerHTML = `<div class="matrix-loading">SCAN ERROR: ${escapeHtml(e.message)}</div>`;
  }
}

function updateComputerBreadcrumb(path) {
  const bc = document.getElementById('computer-breadcrumb');
  if (path === COMPUTER_HOME) {
    bc.textContent = '🖥 This PC';
    return;
  }
  const parts = path.replace(/\\/g, '/').split('/').filter(Boolean);
  bc.textContent = '🖥 This PC › ' + parts.join(' › ');
}

function computerUp() {
  if (computerStack.length > 1) {
    computerStack.pop();
    loadComputerDir(computerStack[computerStack.length - 1]);
  } else {
    // Already at drive root or one level deep — go to This PC
    computerStack = [COMPUTER_HOME];
    loadComputerDir(COMPUTER_HOME);
  }
}

function renderComputerGraph(nodes, links, currentDir, container, highlightName = null) {
  stopFileGraph(container);
  container.dataset.fileGraph = '';
  const state = { nodes, links, path: currentDir, highlightName };
  _fileGraphStates.set(container, state);
  const tab = container.id === 'computer-graph' ? 'computer' : `ws${container.id.split('-').pop()}`;
  const grid = getMatrixView(tab) === 'grid';
  container.closest('.matrix-subpanel').dataset.matrixView = grid ? 'grid' : 'graph';
  container.classList.toggle('matrix-card-grid', grid);
  if (grid) {
    const entries = currentDir === COMPUTER_HOME
      ? nodes.filter(n => n.type === 'core' && n.path && n.path !== COMPUTER_HOME)
      : nodes.filter(n => n.path !== currentDir);
    renderMatrixCards(container, entries, openMatrixFileNode, highlightName);
    return;
  }
  container.innerHTML = '';
  const W = container.clientWidth || 900;
  const H = container.clientHeight || 500;

  const COLOR = graphTheme().computer;

  const computerSvg = state.svg = d3.select(container).append('svg')
    .attr('width', '100%').attr('height', '100%')
    .style('background', graphTheme().bgFlat);

  const defs = computerSvg.append('defs');
  defs.append('filter').attr('id', `comp-glow-${container.id}`)
    .append('feGaussianBlur').attr('stdDeviation', '2.5').attr('result', 'blur');

  const g = computerSvg.append('g');
  const computerZoom = state.zoom = d3.zoom().scaleExtent([0.1, 8])
    .on('zoom', e => g.attr('transform', e.transform));
  computerSvg.call(computerZoom);

  const computerSimulation = state.simulation = d3.forceSimulation(nodes)
    .force('link',   d3.forceLink(links).id(d => d.id).distance(d => d.source.hub ? 160 : 100))
    .force('charge', d3.forceManyBody().strength(d => d.hub ? -800 : -300).distanceMax(600))
    .force('center', d3.forceCenter(W / 2, H / 2))
    .force('collide', d3.forceCollide(d => (d.r || 8) + 18));

  const link = g.append('g').selectAll('line').data(links).join('line')
    .attr('stroke', graphTheme().computerLink).attr('stroke-width', d => d.w || 1);

  const node = g.append('g').selectAll('g').data(nodes).join('g')
    .style('cursor', d => d.hub ? 'pointer' : 'default')
    .call(d3.drag()
      .on('start', (e, d) => { if (!e.active) computerSimulation.alphaTarget(0.3).restart(); d.fx = d.x; d.fy = d.y; })
      .on('drag',  (e, d) => { d.fx = e.x; d.fy = e.y; })
      .on('end',   (e, d) => { if (!e.active) computerSimulation.alphaTarget(0); d.fx = null; d.fy = null; }))
    .on('click', (e, d) => {
      e.stopPropagation();
      openMatrixFileNode(d);
    });

  node.append('circle')
    .attr('r', d => d.r || 8)
    .attr('fill', d => (COLOR[d.type] || '#555') + '22')
    .attr('stroke', d => COLOR[d.type] || '#555')
    .attr('stroke-width', 1.5);

  node.append('text')
    .attr('dy', d => (d.r || 8) + 10)
    .attr('text-anchor', 'middle')
    .attr('font-family', 'Share Tech Mono, monospace')
    .attr('font-size', d => d.hub ? '9px' : '7px')
    .attr('fill', d => d.hub ? graphTheme().computerHubLabel : graphTheme().computerLabel)
    .text(d => d.label.length > 16 ? d.label.slice(0, 14) + '…' : d.label);

  computerSimulation.on('tick', () => {
    link.attr('x1', d => d.source.x).attr('y1', d => d.source.y)
        .attr('x2', d => d.target.x).attr('y2', d => d.target.y);
    node.attr('transform', d => `translate(${d.x},${d.y})`);
  });

  state.fit = () => {
    if (!container.isConnected || _fileGraphStates.get(container) !== state) return;
    const bounds = g.node().getBBox();
    if (bounds.width && bounds.height) {
      const scale = Math.min(0.85, Math.min(W / bounds.width, H / bounds.height));
      const tx = W/2 - scale*(bounds.x + bounds.width/2);
      const ty = H/2 - scale*(bounds.y + bounds.height/2);
      computerSvg.transition().duration(600)
        .call(computerZoom.transform, d3.zoomIdentity.translate(tx, ty).scale(scale));
    }
  };

  // Fit only this graph after settling, then highlight the requested item.
  state.timer = setTimeout(() => {
    if (!container.isConnected || _fileGraphStates.get(container) !== state) return;
    state.fit();
    if (!highlightName) return;
    const targetNode = nodes.find(n =>
      n.label === highlightName ||
      (n.path && n.path.split(/[/\\]/).pop() === highlightName)
    );
    if (!targetNode) return;

    // Highlight the matching node
    node.filter(d => d === targetNode)
      .select('circle')
      .transition().duration(300)
      .attr('stroke', '#ffffff')
      .attr('stroke-width', 3)
      .attr('r', d => (d.r || 8) * 1.5);

    // Pulse ring
    node.filter(d => d === targetNode)
      .append('circle')
      .attr('class', 'highlight-pulse')
      .attr('r', (targetNode.r || 8) * 2)
      .attr('fill', 'none')
      .attr('stroke', '#ffffff')
      .attr('stroke-width', 1.5)
      .attr('stroke-opacity', 0.8)
      .transition().duration(1200).ease(d3.easeSinOut)
      .attr('r', (targetNode.r || 8) * 4)
      .attr('stroke-opacity', 0)
      .on('end', function() { d3.select(this).remove(); });

    // Pan to center on the highlighted node
    if (targetNode.x != null && targetNode.y != null) {
      const scale = 1.8;
      const tx = W/2 - scale * targetNode.x;
      const ty = H/2 - scale * targetNode.y;
      computerSvg.transition().delay(300).duration(700)
        .call(computerZoom.transform, d3.zoomIdentity.translate(tx, ty).scale(scale));
    }
  }, 1500);
}

// ═══════════════════════════════════════════════════════════
// NEURAL BAR ANIMATION
// ═══════════════════════════════════════════════════════════

function animateBars() {
  const bars = document.querySelectorAll('.bar-fill');
  bars.forEach(bar => {
    if (bar.id) return; // skip data-driven bars (history, memory)
    const base = parseInt(bar.style.width);
    const jitter = (Math.random() - 0.5) * 6;
    bar.style.width = Math.min(100, Math.max(40, base + jitter)) + '%';
  });
}
setInterval(animateBars, 3000);

// ═══════════════════════════════════════════════════════════
// VOICE CONVERSATION ENGINE
// ═══════════════════════════════════════════════════════════

// ═══════════════════════════════════════════════════════════
// CONVERSATION MODE — Jarvis-style brain visualization
// ═══════════════════════════════════════════════════════════
const BRAIN = {
  // Audio reactivity inputs (set elsewhere — read every frame)
  inputRms:  0,   // mic level (during user speech)
  outputRms: 0,   // TTS playback level (during Data speech)
  // Frequency-domain data, Uint8Array 0..255. Whichever side is louder wins.
  inputFreq:  null,
  outputFreq: null,
  state:     'idle', // 'idle' | 'listening' | 'recording' | 'thinking' | 'speaking'

  // Mesh geometry
  NUM_VERTS:    110,    // sphere vertices
  NN_K:         3,      // edges per vertex to its K nearest neighbors

  // Internals
  active:        false,
  canvas:        null,
  ctx:           null,
  raf:           null,
  verts:         null,  // Float32Array of unit-sphere XYZ, length = NUM_VERTS*3
  edges:         null,  // Uint16Array pairs [a,b,a,b,...]
  vertBinIdx:    null,  // Uint8Array — which freq bin drives each vertex
  vertAmp:       null,  // Float32Array — smoothed per-vertex amplitude
  rotY:          0,
  rotX:          0,
  time:          0,
  smoothedRms:   0,
  audioCtx:      null,
  // Screen-space scratch buffers for projected coords (avoid per-frame alloc)
  _sx: null, _sy: null, _depth: null,

  getAudioCtx() {
    if (CONVO.audioCtx) return CONVO.audioCtx;
    if (this.audioCtx)  return this.audioCtx;
    try {
      this.audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      return this.audioCtx;
    } catch { return null; }
  },

  // Read the active theme's primary + secondary tokens. In DATA those resolve
  // to orange + yellow; in cyberpunk they resolve to cyan + magenta. Either way
  // the sphere automatically matches the theme without any branching here.
  themePalette() {
    const css = getComputedStyle(document.body);
    const parse = (varName, fallback) => {
      const v = css.getPropertyValue(varName).trim() || fallback;
      // Accept either #RRGGBB or rgb(...)
      if (v.startsWith('#')) {
        const n = v.length === 4
          ? v.slice(1).split('').map(c => parseInt(c + c, 16))
          : [parseInt(v.slice(1,3),16), parseInt(v.slice(3,5),16), parseInt(v.slice(5,7),16)];
        return { r: n[0], g: n[1], b: n[2] };
      }
      const m = v.match(/(\d+)\D+(\d+)\D+(\d+)/);
      return m ? { r:+m[1], g:+m[2], b:+m[3] } : { r:255, g:153, b:0 };
    };
    return {
      primary:   parse('--data-orange', '#FF9900'),  // → cyan in cyberpunk
      secondary: parse('--data-yellow', '#FFCC00'),  // → magenta in cyberpunk
    };
  },

  init() {
    // Sphere visualization retired (2026-06-28, full port from LCARS). BRAIN
    // remains the conversation-mode state machine — its `active` flag and
    // `state` are read all over the voice loop — but it no longer builds
    // geometry or paints the canvas. The framed face video is the focal point
    // now; the canvas competing for the main thread was part of the old chop.
    // Everything below this guard is dead unless the sphere is re-enabled.
    this.canvas = document.getElementById('convo-canvas');
    return;
    // eslint-disable-next-line no-unreachable
    if (!this.canvas) return;
    this.ctx = this.canvas.getContext('2d');
    this._resize();
    window.addEventListener('resize', this._resizeHandler = () => this._resize());

    // Fibonacci sphere — even point distribution, no clustering at poles.
    const N = this.NUM_VERTS;
    this.verts      = new Float32Array(N * 3);
    this.vertAmp    = new Float32Array(N);
    this.vertBinIdx = new Uint8Array(N);
    this._sx        = new Float32Array(N);
    this._sy        = new Float32Array(N);
    this._depth     = new Float32Array(N);
    const phi = Math.PI * (3 - Math.sqrt(5));   // golden angle
    for (let i = 0; i < N; i++) {
      const y = 1 - (i / (N - 1)) * 2;
      const r = Math.sqrt(1 - y * y);
      const th = phi * i;
      this.verts[i*3+0] = Math.cos(th) * r;
      this.verts[i*3+1] = y;
      this.verts[i*3+2] = Math.sin(th) * r;
      // Assign each vertex a frequency bin based on latitude — poles map to
      // low (bass) bins, equator to high (treble). This makes the sphere
      // deform asymmetrically per voice rather than uniformly pulsing.
      const lat = Math.abs(y);                  // 0 equator .. 1 pole
      // 128 bins (mic) or 256 (TTS); we keep the index in 0..127 and clamp
      // when reading so it works with either.
      this.vertBinIdx[i] = Math.min(127, Math.floor(lat * 127));
    }

    // Edge list: each vertex connects to its K nearest neighbors. Deduplicate
    // by storing pairs with a < b. ~110 verts × 3 ≈ 200 unique edges, cheap.
    const seen = new Set();
    const edges = [];
    for (let i = 0; i < N; i++) {
      const ix = this.verts[i*3], iy = this.verts[i*3+1], iz = this.verts[i*3+2];
      // Build a list of [j, dist²] and pick the K smallest.
      const dists = [];
      for (let j = 0; j < N; j++) {
        if (j === i) continue;
        const dx = ix - this.verts[j*3];
        const dy = iy - this.verts[j*3+1];
        const dz = iz - this.verts[j*3+2];
        dists.push([j, dx*dx + dy*dy + dz*dz]);
      }
      dists.sort((a, b) => a[1] - b[1]);
      for (let k = 0; k < this.NN_K; k++) {
        const j = dists[k][0];
        const a = Math.min(i, j), b = Math.max(i, j);
        const key = a * 1024 + b;
        if (seen.has(key)) continue;
        seen.add(key);
        edges.push(a, b);
      }
    }
    this.edges = new Uint16Array(edges);

    this.rotX = 0; this.rotY = 0; this.time = 0;
  },

  _resize() {
    // Cap internal render resolution. The brain repaints the full viewport with
    // radial gradients every frame; at devicePixelRatio 2 that is ~4x the fill
    // rate for a soft neon sphere no one reads pixel-sharp. Capping at 1.5 frees
    // GPU budget so the face video stops dropping frames.
    const dpr = Math.min(1.5, window.devicePixelRatio || 1);
    this.canvas.width  = this.canvas.clientWidth  * dpr;
    this.canvas.height = this.canvas.clientHeight * dpr;
  },

  start() {
    // Sphere render loop removed — just flip the state machine on. No RAF, no
    // canvas painting (that competed with the face video for the main thread).
    this.active = true;
  },

  stop() {
    this.active = false;
    if (this.raf) cancelAnimationFrame(this.raf);
    this.raf = null;
    if (this._resizeHandler) window.removeEventListener('resize', this._resizeHandler);
    if (this.ctx) this.ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
  },

  _activeFreq() {
    const outActive = this.outputRms * 1.4 >= this.inputRms;
    return outActive ? (this.outputFreq || this.inputFreq)
                     : (this.inputFreq  || this.outputFreq);
  },

  _frame(dt, t) {
    const ctx = this.ctx;
    const W = this.canvas.width, H = this.canvas.height;
    const cx = W / 2, cy = H / 2;
    const minDim = Math.min(W, H);
    const dpr = window.devicePixelRatio || 1;
    this.time += dt;

    // ── Audio reactivity ──────────────────────────────────────────────
    const rawRms = Math.max(this.outputRms * 1.6, this.inputRms);
    this.smoothedRms += (rawRms - this.smoothedRms) * 0.22;
    const audio  = Math.min(1.2, this.smoothedRms * 5);
    const breath = 0.5 + 0.5 * Math.sin(this.time * 0.9);

    // Update per-vertex morph targets from the active analyser; idle fallback
    // uses a soft sinusoidal pattern so the mesh always breathes.
    const N = this.NUM_VERTS;
    const freq = this._activeFreq();
    const attack = 0.45, decay = 0.10;
    if (freq && freq.length) {
      const binMax = freq.length - 1;
      for (let i = 0; i < N; i++) {
        const bin = Math.min(binMax, this.vertBinIdx[i]);
        const tgt = freq[bin] / 255;
        const cur = this.vertAmp[i];
        const k = tgt > cur ? attack : decay;
        this.vertAmp[i] = cur + (tgt - cur) * k;
      }
    } else {
      for (let i = 0; i < N; i++) {
        const phase = i * 0.21 + this.time * 1.1;
        const tgt = 0.08 + 0.06 * (0.5 + 0.5 * Math.sin(phase));
        this.vertAmp[i] = this.vertAmp[i] + (tgt - this.vertAmp[i]) * 0.10;
      }
    }

    // ── Hard clear (no trail — would smear the neon lines) ───────────
    ctx.globalCompositeOperation = 'source-over';
    ctx.fillStyle = '#000';
    ctx.fillRect(0, 0, W, H);

    const pal = this.themePalette();
    const cP = pal.primary, cS = pal.secondary;

    // Outer atmospheric halo — grows with overall loudness. Adds depth and a
    // sense of energy spilling off the sphere.
    {
      const sphereR = minDim * 0.24;
      const haloR   = sphereR * (1.6 + audio * 0.5);
      const g = ctx.createRadialGradient(cx, cy, sphereR * 0.6, cx, cy, haloR);
      g.addColorStop(0,   `rgba(${cP.r},${cP.g},${cP.b},${0.10 + audio * 0.15})`);
      g.addColorStop(0.6, `rgba(${cP.r},${cP.g},${cP.b},${0.03 + audio * 0.05})`);
      g.addColorStop(1,   `rgba(${cP.r},${cP.g},${cP.b},0)`);
      ctx.fillStyle = g;
      ctx.fillRect(0, 0, W, H);
    }

    // ── 3D rotation matrices (X tilt + Y spin) ───────────────────────
    // Spin speed slightly amplified by audio so the mesh feels more alive
    // when Data is talking.
    this.rotY += dt * (0.35 + audio * 0.25);
    this.rotX  = Math.sin(this.time * 0.35) * 0.45;   // gentle nod
    const cy_ = Math.cos(this.rotY), sy_ = Math.sin(this.rotY);
    const cx_ = Math.cos(this.rotX), sx_ = Math.sin(this.rotX);

    // Perspective: small focal length → exaggerated front/back size delta,
    // large focal length → flatter. We want some depth so the mesh reads as 3D.
    const sphereR = minDim * 0.24;
    const focal   = 2.2;     // higher = less perspective
    const sx = this._sx, sy = this._sy, depth = this._depth;

    // Project all vertices once; pull each one outward by its bar amplitude
    // plus a small Perlin-ish wobble for organic morphing.
    for (let i = 0; i < N; i++) {
      // Base unit sphere coords
      let x = this.verts[i*3];
      let y = this.verts[i*3+1];
      let z = this.verts[i*3+2];

      // Per-vertex radial morph: audio amplitude + slow per-vertex sine
      const wob = 0.04 * Math.sin(this.time * 1.4 + i * 0.91)
                + 0.03 * Math.sin(this.time * 2.3 + i * 0.43);
      const rMul = 1 + this.vertAmp[i] * (0.22 + audio * 0.10) + wob + breath * 0.015;
      x *= rMul; y *= rMul; z *= rMul;

      // Rotate around Y, then around X
      const x1 = x * cy_ + z * sy_;
      const z1 = -x * sy_ + z * cy_;
      const y2 = y * cx_ - z1 * sx_;
      const z2 = y * sx_ + z1 * cx_;

      // Perspective project (z2 in -1..1 roughly; map to 2D)
      const zp = focal / (focal + z2);
      sx[i] = cx + x1 * sphereR * zp;
      sy[i] = cy + y2 * sphereR * zp;
      depth[i] = (z2 + 1) * 0.5;   // 0 back ... 1 front
    }

    // ── Mesh edges (additive blending = neon glow buildup) ───────────
    ctx.globalCompositeOperation = 'lighter';
    ctx.lineCap = 'round';
    const E = this.edges.length;
    for (let e = 0; e < E; e += 2) {
      const a = this.edges[e], b = this.edges[e+1];
      const d  = (depth[a] + depth[b]) * 0.5;   // edge depth 0..1
      const amp = Math.max(this.vertAmp[a], this.vertAmp[b]);

      // Front-facing edges brighter; loud edges brighter still.
      const alpha = (0.10 + 0.45 * d) * (0.6 + 0.8 * amp + audio * 0.4);
      // Crossfade primary→secondary based on amplitude so loud parts shift
      // toward the secondary color (DATA yellow / cyberpunk magenta).
      const mix = Math.min(1, amp * 1.6);
      const r = cP.r * (1 - mix) + cS.r * mix;
      const g = cP.g * (1 - mix) + cS.g * mix;
      const bb = cP.b * (1 - mix) + cS.b * mix;

      ctx.strokeStyle = `rgba(${r|0},${g|0},${bb|0},${Math.min(1, alpha)})`;
      ctx.lineWidth = (0.6 + d * 1.4) * dpr;
      ctx.beginPath();
      ctx.moveTo(sx[a], sy[a]);
      ctx.lineTo(sx[b], sy[b]);
      ctx.stroke();
    }

    // ── Vertex nodes (small bright neon dots) ────────────────────────
    for (let i = 0; i < N; i++) {
      const d = depth[i];
      const amp = this.vertAmp[i];
      const size = (1.2 + d * 2.0 + amp * 2.5) * dpr;
      const alpha = (0.45 + 0.45 * d) * (0.5 + amp * 1.2 + audio * 0.3);
      // Hot nodes (loud bin) glow secondary color
      const mix = Math.min(1, amp * 1.8);
      const r = cP.r * (1 - mix) + cS.r * mix;
      const g = cP.g * (1 - mix) + cS.g * mix;
      const bb = cP.b * (1 - mix) + cS.b * mix;
      // Soft radial dot
      const rg = ctx.createRadialGradient(sx[i], sy[i], 0, sx[i], sy[i], size * 2.5);
      rg.addColorStop(0,    `rgba(255,255,255,${Math.min(1, alpha)})`);
      rg.addColorStop(0.4,  `rgba(${r|0},${g|0},${bb|0},${alpha * 0.7})`);
      rg.addColorStop(1,    `rgba(${r|0},${g|0},${bb|0},0)`);
      ctx.fillStyle = rg;
      ctx.beginPath();
      ctx.arc(sx[i], sy[i], size * 2.5, 0, Math.PI * 2);
      ctx.fill();
    }

    // ── Central soft glow (the "consciousness" at the sphere's core) ──
    {
      const coreR = sphereR * (0.50 + audio * 0.18 + breath * 0.04);
      const g = ctx.createRadialGradient(cx, cy, 0, cx, cy, coreR);
      g.addColorStop(0,    `rgba(255,255,255,${0.45 + audio * 0.30})`);
      g.addColorStop(0.4,  `rgba(${cS.r},${cS.g},${cS.b},${0.30 + audio * 0.25})`);
      g.addColorStop(1,    `rgba(${cP.r},${cP.g},${cP.b},0)`);
      ctx.fillStyle = g;
      ctx.beginPath();
      ctx.arc(cx, cy, coreR, 0, Math.PI * 2);
      ctx.fill();
    }

    ctx.globalCompositeOperation = 'source-over';
  },
};

async function enterConvoMode() {
  // Conversation Mode runs on the local Kokoro voice engine (CPU, offline).
  // If the optional voice dependencies are not installed, /voice/status reports
  // stt_available:false and warmup fails cleanly — the overlay still opens and
  // shows a clear "voice unavailable" status rather than silently doing nothing.
  const overlay = document.getElementById('convo-overlay');
  if (!overlay) return;
  if (BRAIN.active) return; // already in convo mode

  // Free the mic from the global dashboard wake-word listener so conversation
  // mode owns it. exitConvoMode restarts it if the Captain had it on.
  _stopWakeListener();

  // Voice uses its own provider, independent of the chat pill. Sync the toggle
  // UI; await the crew sync so each officer's wake words / barge-in names are
  // loaded from the bridge before the IDLE listener arms.
  syncVoiceProviderToggle();
  syncTtsEngineToggle();
  await syncCrewVoiceToggle();

  document.getElementById('convo-transcript').innerHTML = '';
  overlay.classList.remove('hidden');
  document.body.classList.add('convo-mode-active');

  BRAIN.init();
  BRAIN.start();
  _convoFaceSync('idle');   // start ONLY the idle loop (autoplay removed from markup)
  _prefetchSpeakingFace();  // warm the speaking clip so the first swap is instant
  document.addEventListener('keydown', _convoKeyHandler);

  CONVO.state  = 'idle';
  CONVO.active = true;

  // The voice stack (STT/TTS) is baked into the runtime at install time, so a
  // fresh machine already has the wheels. If they still report unavailable, the
  // baked-in deps failed to import (e.g. a missing C++ runtime) — surface the
  // reason and bail rather than looping on a silent failure.
  setConvoBrainState('thinking', 'CHECKING VOICE COMPONENTS...');
  try {
    const vstat = await (await fetch(`${API_BASE}/voice/status`)).json();
    if (!BRAIN.active) return;
    if (vstat && vstat.stt_available === false) {
      setConvoBrainState('idle', `VOICE UNAVAILABLE - ${(vstat.voice_error || 'see bridge log').slice(0, 90)}`);
      return;
    }
  } catch (_) { /* status fetch failed — fall through to warmup */ }

  // Block the mic until the voice models are loaded — otherwise STT contends
  // with the in-progress TTS load and a 3s transcription balloons to ~50s. The
  // ceiling is generous because the first run still lazy-downloads the model
  // assets (Kokoro ~340MB + Whisper) even though the wheels are baked in.
  setConvoBrainState('thinking', 'WARMING UP VOICE MODELS...');
  const ready = await _waitForVoiceReady(360);
  if (!BRAIN.active) return;  // Captain closed the overlay during warmup
  if (!ready) {
    setConvoBrainState('idle', 'WARMUP FAILED — CHECK BRIDGE LOG');
    return;
  }

  // Armed, but hands-off: the Captain must say the officer's wake word
  // ("Vector", …) or tap the sphere to begin.
  convoGoIdle();
}

// Polls /voice/status until ready (or hits a hard ceiling). Updates the
// status band with a countdown so the user knows the wait is bounded.
async function _waitForVoiceReady(maxSeconds = 180) {
  const start = Date.now();
  while (Date.now() - start < maxSeconds * 1000) {
    if (!BRAIN.active) return false;
    try {
      const r = await fetch(`${API_BASE}/voice/status`);
      const d = await r.json();
      if (d.ready) return true;
      const elapsed = ((Date.now() - start) / 1000).toFixed(0);
      const parts = [];
      if (!d.stt_loaded) parts.push('STT');
      if (!d.tts_loaded) parts.push('TTS');
      setConvoBrainState('thinking', `WARMING UP ${parts.join(' + ')}  (${elapsed}s)`);
    } catch (e) {
      setConvoBrainState('thinking', `WAITING FOR BRIDGE  (${((Date.now()-start)/1000).toFixed(0)}s)`);
    }
    await new Promise(res => setTimeout(res, 1000));
  }
  return false;
}

function exitConvoMode() {
  if (!BRAIN.active) return;
  document.getElementById('convo-overlay').classList.add('hidden');
  document.body.classList.remove('convo-mode-active');
  BRAIN.stop();
  _convoFaceStop();   // stop both 720p face loops decoding while overlay hidden
  document.removeEventListener('keydown', _convoKeyHandler);

  convoTeardown();   // stop every recognizer, the recorder, playback + the mic

  // Re-arm the global dashboard wake-word listener if the Captain had it on.
  if (WAKE.enabled) _startWakeListener();
}

// ═══════════════════════════════════════════════════════════
// WAKE WORD — passive listener on browser-side SpeechRecognition.
// "Computer" / "Wake up" → arms wake dictation into the active input.
// Uses Chrome's built-in Web Speech API (sends audio to Google for
// recognition), so it costs nothing and runs all the time.
// ═══════════════════════════════════════════════════════════
const WAKE = {
  enabled:    false,           // user-facing on/off
  recognizer: null,            // current SpeechRecognition instance
  // Wake phrases: an address prefix ("hey", "hi", "hello", "ok", "okay",
  // "yo") + the assistant name, OR bare "computer" said on its own, OR the
  // explicit "data start listening" / "wake up" commands. Bare "data" still
  // does not count — it triggered constantly in normal speech.
  words:      ['hey data', 'hi data', 'hello data', 'yo data',
               'hey computer', 'hi computer', 'hello computer',
               'ok data', 'okay data', 'ok computer', 'okay computer',
               'computer', 'data start listening', 'wake up'],
  cooldownUntil: 0,            // ms timestamp; ignore matches before this
};

function _wakeWordRegex() {
  // Four branches:
  //   1. addressing prefix + name — "hey data", "yo computer", "okay data"
  //   2. bare "computer" — but ONLY as a whole standalone utterance (^…$),
  //      so "computer" buried in a normal sentence does not fire. The wake
  //      listener acts on finalized segments, so saying "Computer" and then
  //      pausing makes it its own segment. Unanchored bare "computer" was
  //      removed precisely because it triggered constantly mid-speech.
  //   3. explicit command — "data start listening" (comma optional)
  //   4. standalone wake — "wake up"
  return /(?:\b(?:hey|hi|hello|ok|okay|yo)[\s,]+(?:data|computer)\b)|(?:^\W*computer\W*$)|(?:\bdata[,\s]+start\s+listening\b)|(?:\bwake[\s-]?up\b)/i;
}

// ── Voice shutdown command — "Computer, shut down" ─────────────────────────
// Heard by the wake listener; powers DATA down entirely (bridge, voice,
// tunnel, and dashboard) after a short cancellable countdown.
let _shutdownPending = false;

function _shutdownRegex() {
  // "computer" + optional "please" / "perform (a/an)" / "emergency" +
  // shut down | shutdown | power down | power off. Anchored ^…$ so the whole
  // utterance must BE the command — "my computer shut down overnight" said in
  // normal conversation does not trigger it.
  return /^\W*computer[\s,]+(?:please[\s,]+)?(?:perform[\s,]+(?:an?[\s,]+)?)?(?:emergency[\s,]+)?(?:shut[\s,]*down|power[\s,]*(?:down|off))\W*$/i;
}

function initiateDataShutdown() {
  if (_shutdownPending) return;
  _shutdownPending = true;
  try { playDataSound('error'); } catch (e) {}
  addLog('Shutdown command accepted — 5s to cancel');

  const overlay = document.createElement('div');
  overlay.id = 'data-shutdown-overlay';
  overlay.style.cssText =
    'position:fixed;inset:0;z-index:99999;display:flex;flex-direction:column;' +
    'align-items:center;justify-content:center;gap:26px;text-align:center;' +
    'background:rgba(10,0,0,0.95);font-family:inherit;';
  overlay.innerHTML =
    '<div style="color:#ff5544;font-size:40px;font-weight:bold;letter-spacing:3px;">' +
      '⚠ DATA SHUTDOWN INITIATED</div>' +
    '<div style="color:#ffb08a;font-size:17px;max-width:560px;">' +
      'Powering down all systems — bridge, voice, tunnel, and dashboard.</div>' +
    '<div id="data-shutdown-count" style="color:#ff5544;font-size:104px;' +
      'font-weight:bold;line-height:1;">5</div>' +
    '<button id="data-shutdown-cancel" style="font-size:19px;padding:14px 44px;' +
      'cursor:pointer;background:#ff9966;color:#160500;border:none;' +
      'border-radius:24px;font-weight:bold;letter-spacing:2px;">CANCEL  ·  ESC</button>';
  document.body.appendChild(overlay);

  const countEl = overlay.querySelector('#data-shutdown-count');
  let remaining = 5;
  const tick = setInterval(() => {
    remaining -= 1;
    if (remaining > 0) { countEl.textContent = String(remaining); return; }
    clearInterval(tick);
    document.removeEventListener('keydown', onKey);
    _performDataShutdown(overlay);
  }, 1000);

  const cancel = () => {
    clearInterval(tick);
    document.removeEventListener('keydown', onKey);
    overlay.remove();
    _shutdownPending = false;
    addLog('Shutdown cancelled');
    _restartWakeIfEnabled();
  };
  const onKey = (e) => { if (e.key === 'Escape') { e.preventDefault(); cancel(); } };
  overlay.querySelector('#data-shutdown-cancel').addEventListener('click', cancel);
  document.addEventListener('keydown', onKey);
}

async function _performDataShutdown(overlay) {
  const countEl = overlay.querySelector('#data-shutdown-count');
  if (countEl) countEl.textContent = '·';
  const btn = overlay.querySelector('#data-shutdown-cancel');
  if (btn) btn.remove();
  try {
    await fetch(`${API_BASE}/shutdown`, { method: 'POST' });
  } catch (e) {
    // Expected — the bridge kills itself mid-response.
  }
  overlay.innerHTML =
    '<div style="color:#ff5544;font-size:46px;font-weight:bold;letter-spacing:4px;">' +
      'DATA OFFLINE</div>' +
    '<div style="color:#ffb08a;font-size:16px;max-width:560px;">' +
      'All systems powered down. You may close this window — ' +
      'relaunch any time with launch_data.bat.</div>';
  setTimeout(() => { try { window.close(); } catch (e) {} }, 900);
}

// ── Voice command — "Computer, what can you do?" ──────────────────────────
// Heard by the wake listener; speaks a short spoken rundown of the voice
// commands. Anchored ^…$ so the whole utterance must BE the question.
function _capabilitiesRegex() {
  return /^\W*computer[\s,]+(?:what[\s,]+can[\s,]+you[\s,]+do(?:[\s,]+for[\s,]+me)?|what[\s,]+do[\s,]+you[\s,]+do|what[\s,]+are[\s,]+your[\s,]+(?:commands|capabilities)|list[\s,]+(?:your[\s,]+)?commands|help)\W*$/i;
}

function _speakCapabilities() {
  addLog('Voice command: capabilities');
  // Long spoken reply — hold the wake echo off so it does not re-trigger.
  WAKE.cooldownUntil = Date.now() + 12000;
  try { playDataSound('confirm'); } catch (e) {}
  const lines = [
    'I am DATA, your hands-free command deck.',
    'Say "computer", "hey data", or "wake up" to start talking, and I will listen, then reply out loud.',
    'While I am speaking, say "computer stop" to cut the reply short.',
    'Say the name of a crew member to route the chat to that officer, then speak.',
    'Say "computer, voice off" to switch the wake word off.',
    'Say "computer, shut down" to power everything down.',
    'Otherwise, just ask me anything and I will get to work.',
  ];
  _speakStreamBegin();
  _speakStreamFeed(lines.join(' '));
  _speakStreamEnd();
}

// ── Voice command — "Computer, voice off" ─────────────────────────────────
// Heard by the wake listener; switches hands-free listening off until the
// Captain taps the WAKE pill (or reloads) to turn it back on. Anchored ^…$.
function _voiceOffRegex() {
  return /^\W*computer[\s,]+(?:please[\s,]+)?(?:(?:turn|switch|shut)[\s,]+off[\s,]+(?:the[\s,]+)?(?:voice|wake(?:[\s,]+word)?|listening)|(?:voice|wake(?:[\s,]+word)?)[\s,]+off|stop[\s,]+listening|disable[\s,]+(?:voice|wake(?:[\s,]+word)?)|go[\s,]+to[\s,]+sleep|sleep)\W*$/i;
}

function disableWakeByVoice() {
  addLog('Voice command: wake word OFF');
  try { playDataSound('error'); } catch (e) {}
  WAKE.enabled = false;
  localStorage.setItem('wake-enabled', '0');
  _stopWakeListener();   // aborts this recognizer; onend is nulled so no restart
  _updateWakeButton();
}

function toggleWakeListener() {
  // On mobile, the pill cannot enable wake listening — keep it pinned off.
  if (_isMobileDevice()) {
    _stopWakeListener();
    WAKE.enabled = false;
    localStorage.setItem('wake-enabled', '0');
    addLog('Wake word: unavailable on mobile view');
    _updateWakeButton();
    return;
  }
  if (WAKE.enabled) {
    _stopWakeListener();
    WAKE.enabled = false;
    localStorage.setItem('wake-enabled', '0');
  } else {
    WAKE.enabled = true;
    localStorage.setItem('wake-enabled', '1');
    _startWakeListener();
  }
  _updateWakeButton();
}

function _updateWakeButton() {
  const btn = document.getElementById('wake-toggle-btn');
  if (!btn) return;
  // The WAKE pill ships hidden in index.html. Reveal it here — and ONLY here —
  // once we know wake word can actually work: desktop Chrome with the Web
  // Speech API. On an unsupported browser (Firefox/Safari) it stays hidden so
  // nobody taps a dead control. This is the entry point that lets a fresh
  // install turn wake listening on; without it the pill was invisible and the
  // feature was unreachable on any machine with no stored wake-enabled choice.
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { btn.hidden = true; return; }
  btn.hidden = false;
  // Mobile view: wake listening is disabled — show it plainly, not as "ON".
  if (_isMobileDevice()) {
    btn.textContent = '◌ WAKE: N/A';
    btn.classList.remove('active');
    btn.title = 'Wake word listening is disabled on mobile view';
    return;
  }
  const listening = WAKE.enabled && !BRAIN.active;
  btn.textContent = WAKE.enabled
    ? (listening ? '◉ WAKE: ON' : '◌ WAKE: PAUSED')
    : '◌ WAKE: OFF';
  btn.title = 'Wake word — tap to toggle hands-free listening. Then say ' +
    '"computer", "hey data", "ok computer", "data start listening", or ' +
    '"wake up" to talk. "Computer, what can you do" lists the commands; ' +
    '"computer, stop" cuts playback; "computer, voice off" turns the wake ' +
    'word off; "computer, shut down" powers DATA off.';
  btn.classList.toggle('active', listening);
}

function _startWakeListener() {
  // Hard block on mobile/tablet. Mobile Chrome ignores
  // SpeechRecognition.continuous, so the recognizer ends every few seconds and
  // auto-restarts — thrashing the mic and triggering a perpetual OS
  // "site is using your microphone" notification. Every start path (page-load
  // init, WAKE pill tap, onend restart, _restartWakeIfEnabled) funnels through
  // here, so this single guard disables wake-word listening on mobile view
  // completely. The Captain uses the dictation button there instead.
  if (_isMobileDevice()) {
    WAKE.enabled = false;
    addLog('Wake word: disabled on mobile view');
    _updateWakeButton();
    return;
  }
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) {
    addLog('Wake word: SpeechRecognition not supported (Chrome required)');
    return;
  }
  // Don't compete with conversation mode, active wake-dictation, or a
  // browser-STT dictation session for the mic / recognizer slot
  if (BRAIN.active || WAKE_DICTATION.active || (typeof _browserRec !== 'undefined' && _browserRec)) { _updateWakeButton(); return; }

  if (WAKE.recognizer) { try { WAKE.recognizer.stop(); } catch {} WAKE.recognizer = null; }

  const rec = new SR();
  rec.continuous     = true;
  rec.interimResults = true;
  rec.lang           = 'en-US';

  rec.onresult = (event) => {
    for (let i = event.resultIndex; i < event.results.length; i++) {
      const heard = (event.results[i][0].transcript || '').toLowerCase();
      // Shutdown command — checked on interim results too (it is a long,
      // distinctive, anchored phrase) and ignores the wake cooldown, so
      // "Computer, shut down" always lands. The cancellable countdown in
      // initiateDataShutdown() guards against a mis-hear.
      if (_shutdownRegex().test(heard)) {
        addLog(`Shutdown command heard: "${heard.trim().slice(0, 48)}"`);
        _stopWakeListener();
        initiateDataShutdown();
        return;
      }
      // Voice stop — "<officer> stop" / "computer stop" halts all playback.
      // The wake listener keeps running, so it is already waiting for the
      // next wake word. Checked on interim results for a fast cut-off.
      if (_stopPhraseRegex().test(heard)) {
        addLog('Voice stop — playback halted, awaiting wake word');
        _stopAllVoice();
        WAKE.cooldownUntil = Date.now() + 1500;
        return;
      }
      // Wake word — finalized segments only (a real pause after the word),
      // and not during the post-wake echo cooldown.
      if (!event.results[i].isFinal) continue;
      if (Date.now() < WAKE.cooldownUntil) continue;
      // Voice command — "Computer, what can you do?" — speaks the command list.
      if (_capabilitiesRegex().test(heard)) {
        _speakCapabilities();
        return;
      }
      // Voice command — "Computer, voice off" — switches the wake word off.
      if (_voiceOffRegex().test(heard)) {
        disableWakeByVoice();
        return;
      }
      // Crew wake word (carried over from Conversation Mode) — saying an
      // officer's name switches the main-channel agent to them, then dictates.
      const crewHit = _crewWakeMatch(heard);
      if (crewHit) {
        addLog(`Crew wake: ${crewLabel(crewHit)}`);
        WAKE.cooldownUntil = Date.now() + 5000;
        if (typeof setMainChatCrew === 'function') setMainChatCrew(crewHit);
        _stopWakeListener();
        startWakeDictation();
        return;
      }
      if (_wakeWordRegex().test(heard)) {
        addLog(`Wake word heard: "${heard.trim().slice(0, 40)}"`);
        WAKE.cooldownUntil = Date.now() + 5000;  // 5s lockout against echo
        _stopWakeListener();
        startWakeDictation();
        return;
      }
    }
  };

  rec.onerror = (e) => {
    // "no-speech" and "aborted" are normal; only complain about real failures
    if (e.error && !['no-speech', 'aborted', 'audio-capture'].includes(e.error)) {
      console.warn('[wake] error:', e.error);
    }
    // not-allowed = mic denied; turn off so we don't keep retrying
    if (e.error === 'not-allowed') {
      WAKE.enabled = false;
      addLog('Wake word: mic permission denied — disabling');
      _updateWakeButton();
    }
  };

  rec.onend = () => {
    // Web Speech API auto-stops after ~60s of silence; restart if still on.
    // Skip during dictation / conversation mode so we don't grab the mic
    // while another path owns it.
    if (WAKE.enabled && !BRAIN.active && !WAKE_DICTATION.active &&
        !(typeof _browserRec !== 'undefined' && _browserRec)) {
      setTimeout(_startWakeListener, 250);
    }
  };

  try {
    rec.start();
    WAKE.recognizer = rec;
    _updateWakeButton();
  } catch (e) {
    // start() throws if the recognizer is already running; just ignore.
    console.warn('[wake] start failed:', e);
  }
}

function _stopWakeListener() {
  if (WAKE.recognizer) {
    // Null the onend handler BEFORE abort — otherwise the recognizer's
    // built-in onend fires and schedules a racing _startWakeListener that
    // would try to grab the mic while wake-dictation owns it. That race
    // was what made wake stop responding after the first reply.
    WAKE.recognizer.onend = null;
    WAKE.recognizer.onerror = null;
    try { WAKE.recognizer.abort(); } catch {}
    WAKE.recognizer = null;
  }
  _updateWakeButton();
}

// ── Wake → dictate-into-last-input → auto-send after 5s silence ─────────
// Records audio with WebAudio VAD. When the Captain has been silent for 5s,
// stops recording, transcribes via /transcribe, injects into whichever input
// they last interacted with, then submits that pane's chat.
const WAKE_DICTATION = {
  active:   false,
  stream:   null,
  ctx:      null,
  recorder: null,
  aborted:  false,   // set true by Esc to skip transcribe + auto-submit
};

const WAKE_DICT_SILENCE_THRESHOLD = 0.012;
const WAKE_DICT_SILENCE_MS        = 1500;     // silence after speech that ends + sends — 1.5s cutoff (was 2s)
const WAKE_DICT_MAX_MS            = 3600000;  // 60 minutes (ceiling; the silence cutoff above ends it earlier)

function _resolveActiveInput() {
  const id = _activeInputId || 'chat-input';
  return { id, el: document.getElementById(id) };
}

function _autoSubmitFromInput(inputId) {
  if (inputId === 'chat-input') {
    sendMessage();
    return;
  }
  const m = inputId.match(/^pane-input-ws(\d+)$/);
  if (m) {
    const wsId = parseInt(m[1]);
    if (!isNaN(wsId)) sendProjectMessage(wsId);
  }
}

async function startWakeDictation() {
  if (WAKE_DICTATION.active) return;
  const { id: targetId, el: targetInput } = _resolveActiveInput();
  if (!targetInput) {
    addLog('Wake dictation: no active input found');
    _restartWakeIfEnabled();
    return;
  }

  // No server Whisper (core build) — route to the browser-STT fallback.
  // Wake-initiated, so run it hands-free (wakeMode=true): the recognizer stops
  // at the first natural pause, then auto-submits and re-arms the wake listener.
  if (!(await _serverSttAvailable())) {
    const btn = document.querySelector(`.dictate-btn[data-target-input="${targetId}"]`)
             || document.getElementById('dictate-btn');
    _browserDictationToggle(btn, targetId, true);
    return;
  }

  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (e) {
    addLog('Wake dictation: mic denied');
    _restartWakeIfEnabled();
    return;
  }

  WAKE_DICTATION.active = true;
  WAKE_DICTATION.stream = stream;
  // Sweep any stale highlight off other inputs (in case a prior dictation
  // targeted a different element and cleanup missed it).
  document.querySelectorAll('.wake-dictating').forEach(el => el.classList.remove('wake-dictating'));
  // Force a clean class toggle: remove first, force layout reflow to commit
  // the removal, then re-add. Without the reflow, browsers may skip the
  // animation restart when the class is added back too quickly.
  void targetInput.offsetWidth;
  targetInput.classList.add('wake-dictating');
  targetInput.focus();
  addLog(`Wake dictation → ${targetId} — speak after the tone`);

  // WebAudio VAD
  const ctx = new (window.AudioContext || window.webkitAudioContext)();
  WAKE_DICTATION.ctx = ctx;
  await ctx.resume();
  const src = ctx.createMediaStreamSource(stream);
  const proc = ctx.createScriptProcessor(2048, 1, 1);
  const silentSink = ctx.createGain();
  silentSink.gain.value = 0;
  silentSink.connect(ctx.destination);
  src.connect(proc);
  proc.connect(silentSink);

  const mimeType = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
    ? 'audio/webm;codecs=opus' : 'audio/ogg;codecs=opus';
  const chunks = [];
  const recorder = new MediaRecorder(stream, { mimeType });
  WAKE_DICTATION.recorder = recorder;
  recorder.ondataavailable = e => { if (e.data.size > 0) chunks.push(e.data); };

  const startTime = Date.now();
  let lastSpeechTime = startTime;
  let everSpoke = false;
  let stopped = false;

  const _stop = (reason) => {
    if (stopped) return;
    stopped = true;
    try { proc.disconnect(); } catch {}
    proc.onaudioprocess = null;
    if (recorder.state !== 'inactive') recorder.stop();
    addLog(`Wake dictation: stopping (${reason})`);
  };

  proc.onaudioprocess = e => {
    if (stopped) return;
    const data = e.inputBuffer.getChannelData(0);
    let s = 0; for (let i = 0; i < data.length; i++) s += data[i] * data[i];
    const rms = Math.sqrt(s / data.length);
    const now = Date.now();
    if (rms > WAKE_DICT_SILENCE_THRESHOLD) {
      lastSpeechTime = now;
      everSpoke = true;
    }
    if (everSpoke && (now - lastSpeechTime) > WAKE_DICT_SILENCE_MS) {
      _stop('4s silence');
    }
    if (now - startTime > WAKE_DICT_MAX_MS) {
      _stop(`${Math.round(WAKE_DICT_MAX_MS / 1000)}s max`);
    }
  };

  recorder.onstop = async () => {
    stream.getTracks().forEach(t => t.stop());
    try { ctx.close(); } catch {}
    targetInput.classList.remove('wake-dictating');
    const wasAborted = WAKE_DICTATION.aborted;
    WAKE_DICTATION.active = false;
    WAKE_DICTATION.stream = null;
    WAKE_DICTATION.ctx = null;
    WAKE_DICTATION.recorder = null;
    WAKE_DICTATION.aborted = false;

    if (wasAborted) {
      addLog('Wake dictation: cancelled (Esc)');
      _restartWakeIfEnabled();
      return;
    }

    if (!everSpoke) {
      addLog('Wake dictation: no speech detected');
      _restartWakeIfEnabled();
      return;
    }

    const blob = new Blob(chunks, { type: mimeType });
    try {
      const res  = await fetch(`${API_BASE}/transcribe`, {
        method:  'POST',
        headers: { 'Content-Type': mimeType },
        body:    blob,
      });
      const data = await res.json();
      if (data.text) {
        const existing = targetInput.value.trimEnd();
        targetInput.value = (existing ? existing + ' ' : '') + data.text;
        addLog(`Wake dictation: ${data.text.substring(0, 60)}`);
        // Spoken prompt → spoken reply: arm auto-speak so the Computer reads
        // the response back sentence-by-sentence, hands-free. Main comm
        // channel only (chat-input); project panes stay silent.
        if (targetId === 'chat-input') _autoSpeakNextReply = true;
        _autoSubmitFromInput(targetId);
      } else {
        addLog('Wake dictation: empty transcript');
      }
    } catch (e) {
      addLog('Wake dictation error: ' + e.message);
    }
    _restartWakeIfEnabled();
  };

  recorder.start(100);
  // Audible + visual "go" cue. The Captain speaks AFTER this tone, so the
  // recorder is already capturing (first words are not clipped) and they
  // speak fluently in one breath instead of hesitating — hesitation pauses
  // were tripping the silence cutoff and chopping the prompt into fragments.
  playDataSound('confirm');
  setStatus('◉ LISTENING — SPEAK YOUR MESSAGE NOW');
}

function _restartWakeIfEnabled() {
  if (WAKE.enabled && !BRAIN.active) setTimeout(_startWakeListener, 500);
}

// Restore wake state on page load.
//   - Desktop: defaults to ON (must explicitly disable to keep off). On a
//     Web-Speech-capable desktop browser the WAKE pill arms itself so the
//     Captain can talk to DATA hands-free out of the box — say the wake word,
//     then speak. Tap the WAKE pill any time to turn it off.
//   - Mobile/tablet: defaults to OFF. Phones keep the mic open for wake-word
//     recognition, which makes Android show constant "site using microphone"
//     system notifications. The Captain can still tap the WAKE pill manually.
// Either way, an explicit user choice (localStorage 'wake-enabled' = '0' or '1')
// overrides the default, so a turned-off (or turned-on) state sticks across reloads.
function _isMobileDevice() {
  return /Mobi|Android|iPhone|iPad|iPod/i.test(navigator.userAgent) ||
         (window.matchMedia && window.matchMedia('(max-width: 900px)').matches);
}
(function _initWake() {
  setTimeout(() => {
    const stored = localStorage.getItem('wake-enabled');
    let enabled;
    // Mobile/tablet: always off, regardless of any stored choice. Mobile
    // Chrome ignores SpeechRecognition.continuous, so the wake listener ends
    // every few seconds and auto-restarts — thrashing the mic and making the
    // OS show a perpetual "site is using your microphone" notification.
    // A stale wake-enabled=1 from an earlier session must not re-arm it.
    if (_isMobileDevice()) enabled = false;
    else if (stored === '0') enabled = false;
    else if (stored === '1') enabled = true;
    // No explicit choice yet: desktop defaults ON.
    else enabled = true;
    if (enabled) {
      WAKE.enabled = true;
      _startWakeListener();
    }
    _updateWakeButton();
  }, 500);
})();

// ── Voice provider toggle (LOCAL · 3B / HAIKU · API) ───────────────────────
async function syncVoiceProviderToggle() {
  try {
    const res = await fetch(`${API_BASE}/voice/provider`);
    const data = await res.json();
    _paintVoiceToggle(data.active, data.choices || []);
  } catch (e) {
    addLog(`Voice provider fetch failed: ${e.message || e}`);
  }
}

// Compact label/title for each voice provider id, shown on the pill.
const _VOICE_PROVIDER_LABELS = {
  'ollama-small':      { short: 'LOCAL · 3B',       title: 'Qwen 2.5 3B — local on your GPU, no token cost, ~1-2s/turn' },
  'claude-cli-haiku':  { short: 'HAIKU · SUB',      title: 'Claude Haiku (latest) via your Code subscription, no token cost' },
  'claude-cli-sonnet': { short: 'SONNET · SUB',     title: 'Claude Sonnet (latest) via your Code subscription, slower / smarter' },
  'claude-cli':        { short: 'OPUS · SUB',       title: 'Claude Opus (latest) via your Code subscription, slowest / max quality' },
  'claude-cli-opus-48':{ short: 'OPUS 4.8 · SUB',   title: 'Claude Opus 4.8 pinned via your Code subscription' },
  'claude-api-fast':   { short: 'HAIKU · API',      title: 'Claude Haiku 4.5 via API (pay per token, fast)' },
  'codex':             { short: 'GPT-6 ASTRA · SUB', title: 'OpenAI Codex (GPT-6 Astra) via your ChatGPT subscription' },
};

function _paintVoiceToggle(activeId, choices) {
  const row = document.getElementById('convo-provider-toggle');
  if (!row) return;
  // Rebuild the pills each render so the order from /voice/provider drives layout
  row.innerHTML = (choices || []).map(c => {
    const meta  = _VOICE_PROVIDER_LABELS[c.id] || { short: c.id.toUpperCase(), title: c.label };
    const cls   = [
      'convo-provider-opt',
      c.id === activeId ? 'active' : '',
      c.available ? '' : 'unavailable',
    ].filter(Boolean).join(' ');
    const safeShort = meta.short.replace(/"/g, '&quot;');
    const safeTitle = meta.title.replace(/"/g, '&quot;');
    return `<button type="button" class="${cls}"
              data-provider="${c.id}"
              onclick="setVoiceProvider('${c.id}')"
              title="${safeTitle}">${safeShort}</button>`;
  }).join('');
}

async function setVoiceProvider(providerId) {
  try {
    const res = await fetch(`${API_BASE}/voice/provider`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ provider: providerId }),
    });
    const data = await res.json();
    if (data.error) {
      addLog(`Voice provider switch failed: ${data.error}`);
      if (data.install_hint) addLog(`Install hint: ${data.install_hint}`);
      return;
    }
    addLog(`Voice provider → ${providerId}`);
    syncVoiceProviderToggle();
  } catch (e) {
    addLog(`Voice provider switch error: ${e.message || e}`);
  }
}

// ── TTS engine toggle (F5 / XTTS) ─────────────────────────────────────────
async function syncTtsEngineToggle() {
  try {
    const res = await fetch(`${API_BASE}/voice/tts_engine`);
    const data = await res.json();
    _paintTtsToggle(data.engine);
  } catch (e) {
    addLog(`TTS engine fetch failed: ${e.message || e}`);
  }
}

function _paintTtsToggle(engineId) {
  document.querySelectorAll('.convo-tts-opt').forEach(btn => {
    btn.classList.toggle('active', btn.dataset.engine === engineId);
  });
}

async function setTtsEngine(engineId) {
  try {
    const res = await fetch(`${API_BASE}/voice/tts_engine`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ engine: engineId }),
    });
    const data = await res.json();
    if (data.error) {
      addLog(`TTS engine switch failed: ${data.error}`);
      return;
    }
    addLog(`TTS engine → ${engineId} (next reply uses this)`);
    _paintTtsToggle(data.engine || engineId);
  } catch (e) {
    addLog(`TTS engine switch error: ${e.message || e}`);
  }
}

// ── Crew voice selector — which officer the Captain talks to ───────────────
// The roster + display names come from the bridge (/voice/voices) so the
// names are authoritative. CREW_VOICE is the chosen officer id; it is sent
// to /speak_stream as ?voice= and drives both the persona and the cloned
// voice the reply is synthesized in.
let CREW_VOICE = localStorage.getItem('crew-voice') || 'data';
let CREW_VOICES_LIST = [];   // [{id, name, is_crew}] — populated from the bridge

function crewName(id) {
  const v = CREW_VOICES_LIST.find(x => x.id === (id || CREW_VOICE));
  return AgentProfiles.name(id || CREW_VOICE, v ? v.name : 'Data');
}

async function syncCrewVoiceToggle() {
  try {
    const res  = await fetch(`${API_BASE}/voice/voices`);
    const data = await res.json();
    CREW_VOICES_LIST = data.voices || [];
    // Fall back to the bridge default if the saved choice is no longer valid.
    if (!CREW_VOICES_LIST.some(v => v.id === CREW_VOICE))
      CREW_VOICE = (data.default || 'data');
    _paintCrewToggle();
  } catch (e) {
    addLog(`Crew voices fetch failed: ${e.message || e}`);
  }
}

function _paintCrewToggle() {
  const row = document.getElementById('convo-crew-toggle');
  if (!row) return;
  if (!CREW_VOICES_LIST.length) { row.innerHTML = ''; return; }
  row.innerHTML = CREW_VOICES_LIST.map(v => {
    const cls = 'convo-crew-opt' + (v.id === CREW_VOICE ? ' active' : '');
    const nm = escapeHtml(AgentProfiles.name(v.id, v.name || v.id));
    return `<button type="button" class="${cls}" data-voice="${v.id}"
              onclick="setCrewVoice('${v.id}')"
              title="Talk to ${nm}">${nm.toUpperCase()}</button>`;
  }).join('');
}

function setCrewVoice(id) {
  CREW_VOICE = id;
  localStorage.setItem('crew-voice', id);
  AgentProfiles.refreshFace();
  _paintCrewToggle();
  const nm = crewName(id);
  addLog(`Voice → ${nm}`);
  // If conversation mode is idle, re-arm the wake listener for the newly
  // selected officer and refresh the IDLE prompt with his wake phrase.
  if (BRAIN.active && CONVO.state === 'idle') {
    _convoStopWakeListener();
    convoState('idle');
    _convoLabel(_convoIdlePrompt(id));
    _convoStartWakeListener();
  }
}

function setConvoBrainState(state, label) {
  BRAIN.state = state;
  const lbl = document.getElementById('convo-status-label');
  if (lbl) lbl.textContent = label || state.toUpperCase();
}

function _convoOverlayClick(evt) {
  // The sphere is a universal button — tap to start, force-submit, or barge
  // in, depending on the state. Clicks on the toggle pills / exit button reach
  // their own handlers (their ids do not match), so this only acts on a tap on
  // the backdrop, the canvas, or the status label.
  const id = evt.target.id;
  if (id !== 'convo-overlay' && id !== 'convo-canvas' && id !== 'convo-status-label') return;
  if      (CONVO.state === 'idle')      convoStartListening();
  else if (CONVO.state === 'speaking')  convoBargeIn();
  else if (CONVO.state === 'listening') {
    if (CONVO.speechDetected) convoFlush();   // force-submit what is recorded
    else convoGoIdle();                       // nothing said yet — stand down
  }
  // 'thinking' → ignore; a tap cannot help mid-request
}

function _convoKeyHandler(e) {
  if (e.key === 'Escape') exitConvoMode();
}

function _convoAppendTurn(role, text) {
  if (!BRAIN.active) return;
  const t = document.getElementById('convo-transcript');
  if (!t) return;
  const div = document.createElement('div');
  div.className = role === 'user' ? 'convo-turn-user' : 'convo-turn-data';
  div.textContent = (role === 'user' ? 'You: ' : '') + text;
  t.appendChild(div);
  while (t.children.length > 6) t.removeChild(t.firstChild);
}

// CONVO.state drives the whole conversation loop. CONVO.active mirrors
// (state !== 'off') for the few legacy callers (STOP_LISTENER, _convoAppendTurn)
// that still read a boolean.
const CONVO = {
  state:  'off',     // 'off' | 'idle' | 'listening' | 'thinking' | 'speaking'
  active: false,
  gen:    0,         // turn counter — guards a stale turn against re-listening

  // Mic graph — built once per overlay session by _convoEnsureMic, reused.
  stream:      null,
  audioCtx:    null,
  source:      null,
  processor:   null,
  micAnalyser: null,
  threshold:   0.018,
  calibrated:  false,

  // Per-turn recorder
  mediaRecorder: null,
  chunks:        [],

  // VAD bookkeeping
  speechDetected: false,
  speechStart:    null,
  silenceStart:   null,
  aboveStart:     null,

  // Recognizers — at most one runs at a time (wake in IDLE, barge-in otherwise)
  wakeRec:      null,
  interruptRec: null,

  // Playback + in-flight request
  currentAudio: null,
  abort:        null,   // AbortController for the active /speak_stream fetch

  // Timers
  maxTimer:  null,
  idleTimer: null,

  // ── Tuning ────────────────────────────────────────────────
  SILENCE_HOLD_MS: 1500,   // sustained silence that ends an utterance (1.5s = ~500ms faster than old 2s)
  SPEECH_HOLD_MS:  200,    // sustained energy before it counts as real speech
  MIN_SPEECH_MS:   400,    // discard utterances shorter than this
  MAX_SPEECH_MS:   30000,  // hard cap — submit at 30s regardless
  IDLE_TIMEOUT_MS: 15000,  // no speech in LISTENING this long → drop to IDLE
};

// Central transition — sets the logical state, the brain visualization state,
// the status-band label, and the (optional) footer button.
function convoState(state, label) {
  CONVO.state  = state;
  CONVO.active = (state !== 'off');
  if (typeof BRAIN !== 'undefined' && BRAIN) {
    const brainMap = { idle: 'idle', listening: 'listening', recording: 'recording',
                       thinking: 'thinking', speaking: 'speaking' };
    BRAIN.state = brainMap[state] || 'idle';
  }
  _convoFaceSync(state);
  if (label) _convoLabel(label);
  const btn = document.getElementById('voice-toggle-btn');
  if (btn) {
    const icons = { idle: '◌', listening: '◉', recording: '⏺',
                    thinking: '…', speaking: '▶', off: '🗣️' };
    btn.textContent = icons[state] || '🗣️';
    btn.className = 'voice-toggle-btn' + (state !== 'off' ? ` voice-${state}` : '');
  }
}

// ── DATA face — SINGLE-STREAM SOURCE SWAP (idle ↔ speaking) ───────────
// One <video> element, one decoder, ever. When Data speaks we swap the element's
// src to the speaking loop; when he stops we swap back to the idle loop. Because
// only ONE 720p stream is ever decoding, this carries NO added main-thread cost
// over the plain idle loop — the chop only ever came from running TWO loops at
// once (the retired crossfade). The CSS "speaking" glow rides along on top.
// Single chokepoint: convoState() → _convoFaceSync().
const _FACE_SRC = {
  idle:     'assets/faces/daita_face_idle.opt.mp4',
  speaking: 'assets/faces/daita_face_loop.opt.mp4',
};
let _faceMode = 'idle';   // which clip the single element is currently playing

// Warm the speaking clip into the HTTP cache once, so the first idle→speaking
// swap decodes from disk instead of stalling on a network/disk fetch. This does
// NOT create a second decoder — it is a byte prefetch only.
let _facePrefetched = false;
function _prefetchSpeakingFace() {
  if (_facePrefetched) return;
  _facePrefetched = true;
  try { fetch(_FACE_SRC.speaking, { cache: 'force-cache' }).catch(() => {}); } catch (e) {}
}

function _convoFaceSwap(mode) {
  const vid = document.getElementById('convo-face-idle');
  if (!vid) return;
  // Still-image wireframe face (locked 2026-06-30): there is no video to swap —
  // the idle/speaking cue is carried entirely by the CSS .speaking class (faster
  // breathe + brighter glow). Never assign an .mp4 to an <img>. No-op here.
  if (vid.tagName !== 'VIDEO') return;
  if (_faceMode === mode) {                       // already on the right clip
    if (vid.paused) { try { vid.play(); } catch (e) {} }
    return;
  }
  _faceMode = mode;
  const src = _FACE_SRC[mode] || _FACE_SRC.idle;
  // Resolve against the current URL so a bare relative path compares cleanly
  // and we never reload the same file we are already playing.
  try {
    if (vid.src && vid.src.indexOf(src) !== -1) {
      if (vid.paused) { try { vid.play(); } catch (e) {} }
      return;
    }
    vid.src = src;            // assigning src triggers the load of the new clip
    const p = vid.play();     // loop/muted/playsinline attributes persist
    if (p && p.catch) p.catch(() => {});
  } catch (e) {}
}

function _convoFaceSync(state) {
  const face = document.getElementById('convo-face');
  if (!face) return;
  const speaking = (state === 'speaking');
  face.classList.toggle('speaking', speaking);     // glow cue
  _convoFaceSwap(speaking ? 'speaking' : 'idle');  // swap the single decoder
}

// Pause the single loop on exit so a hidden overlay is not decoding in the
// background (saves GPU/battery when conversation mode is closed). Reset to idle
// so the next entry starts on the idle clip.
function _convoFaceStop() {
  const face = document.getElementById('convo-face');
  if (face) face.classList.remove('speaking');
  const vid = document.getElementById('convo-face-idle');
  if (vid) { try { vid.pause(); } catch (e) {} }
  _faceMode = null;   // force the next sync to re-evaluate the clip on re-entry
}

function _convoLabel(text) {
  const lbl = document.getElementById('convo-status-label');
  if (lbl) lbl.textContent = text;
}

// ── Per-officer wake words + barge-in names ────────────────────────────────
// Metadata comes from the bridge (/voice/voices). _crewEntry resolves the
// roster row; the builders turn its `wake` / `names` lists into tolerant
// matchers for Chrome SpeechRecognition transcripts.
function _crewEntry(id) {
  return CREW_VOICES_LIST.find(x => x.id === (id || CREW_VOICE)) || null;
}

// Canonical wake phrase for the IDLE prompt, e.g. "Vector".
function convoWakePhrase(id) {
  const e = _crewEntry(id);
  return (e && e.wake && e.wake[0]) || crewName(id);
}

// IDLE status prompt — the selected officer's own wake phrase. (Bare
// "Computer" is a ship-wide wake word for the comm chat, not for this loop.)
// On mobile we skip SpeechRecognition entirely (see _convoStartWakeListener),
// so the prompt reflects tap-only interaction.
function _convoIdlePrompt(id) {
  if (_isMobileDevice()) return 'TAP THE AVATAR TO SPEAK';
  return `SAY "${convoWakePhrase(id).toUpperCase()}" — OR TAP THE AVATAR`;
}

function _convoEsc(s) {
  return String(s).toLowerCase().trim()
                  .replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
                  .replace(/\s+/g, '[\\s,]+');
}

// Wake regex — the selected officer's own wake phrases, with an optional
// "hey/hi/hello/ok/okay/yo" address prefix. (Bare "Computer" wakes the
// ship-wide comm chat instead — see _wakeWordRegex — not this loop.)
function _convoWakeRegex(id) {
  const e = _crewEntry(id);
  const phrases = (e && e.wake && e.wake.length) ? e.wake : [crewName(id)];
  const body = phrases.map(_convoEsc).join('|');
  return new RegExp(`\\b(?:hey|hi|hello|ok|okay|yo)?[\\s,]*(?:${body})\\b`, 'i');
}

// Barge-in regex — the officer's name + an interrupt verb (either order), a
// bare "hey <officer>", or any "computer stop"-style command.
function _convoInterruptRegex(id) {
  const e = _crewEntry(id);
  const names = (e && e.names && e.names.length) ? e.names : [(id || CREW_VOICE)];
  const n = names.map(_convoEsc).join('|');
  const verb = '(?:stop|hold[\\s,]*on|hold[\\s,]*up|wait|hang[\\s,]*on|' +
               'one[\\s,]*(?:second|moment)|enough|that[\\s,]*is[\\s,]*enough|' +
               'stop[\\s,]*talking|shut[\\s,]*up|quiet|cancel|belay[\\s,]*that)';
  return new RegExp(
    `\\b(?:${n})\\b[\\s,]*${verb}` +           // "vector, hold on"
    `|\\b${verb}[\\s,]+(?:${n})\\b` +          // "hold on vector"
    `|\\b(?:hey|ok|okay)[\\s,]+(?:${n})\\b` +  // "hey vector"
    `|\\bcomputer[\\s,]*${verb}`,              // "computer stop"
    'i');
}

// ── IDLE — armed, waiting for the officer's wake word or a tap ─────────────
function convoGoIdle() {
  CONVO.gen++;   // invalidate any in-flight turn so it cannot re-open the mic
  _convoClearIdleTimer();
  clearTimeout(CONVO.maxTimer);
  _convoStopInterruptListener();
  _convoReleaseMic();              // hand the mic to the wake-word recognizer
  convoState('idle');
  _convoLabel(_convoIdlePrompt(CREW_VOICE));
  _convoStartWakeListener();
}

// Full teardown — every recognizer, the recorder, playback, and the mic graph.
function convoTeardown() {
  _convoClearIdleTimer();
  clearTimeout(CONVO.maxTimer);
  _convoStopWakeListener();
  _convoStopInterruptListener();
  if (CONVO.abort)        { try { CONVO.abort.abort(); } catch (e) {} CONVO.abort = null; }
  clearTtsQueue();
  if (CONVO.currentAudio) { try { CONVO.currentAudio.pause(); } catch (e) {} CONVO.currentAudio = null; }
  _convoReleaseMic();
  if (CONVO.audioCtx)     { try { CONVO.audioCtx.close(); } catch (e) {} CONVO.audioCtx = null; }
  CONVO.calibrated = false;
  convoState('off');
}

// ── Voice stop — "<officer> stop" / "computer stop" ────────────────────────
// _stopPhraseRegex matches a hard stop addressed to an officer or the
// computer. It is name-anchored, so a bare "stop" mid-sentence never halts
// playback. _stopAllVoice() then kills every playback path — the streaming
// per-sentence speech, the audio-chunk queue, per-bubble 🔊, and any
// conversation-mode reply + its in-flight fetch.
function _stopPhraseRegex() {
  const names = 'computer|data|vector|probe|atlas|sentinel|echo'
              + '|counselor[\\s,]+echo|number[\\s,]+one|la[\\s,]+forge';
  const verb  = '(?:stop|stop[\\s,]+talking|cancel|quiet|silence|enough'
              + '|that[\\s,]+is[\\s,]+enough|belay[\\s,]+that|shut[\\s,]+up)';
  return new RegExp(
    `\\b(?:${names})\\b[\\s,]*${verb}\\b|\\b${verb}[\\s,]+(?:${names})\\b`, 'i');
}

function _stopAllVoice() {
  _speakStream.cancelled = true;
  _speakStream.active = false;
  _speakStream.queue.length = 0;
  clearTtsQueue();                                // streaming + conversation audio queue
  if (typeof stopTts === 'function') stopTts();   // per-bubble 🔊 playback
  if (CONVO.currentAudio) { try { CONVO.currentAudio.pause(); } catch (e) {} CONVO.currentAudio = null; }
  if (CONVO.abort) { try { CONVO.abort.abort(); } catch (e) {} CONVO.abort = null; }
  BRAIN.outputRms = 0;
  BRAIN.outputFreq = null;
}

// Kept for the STOP_LISTENER barge-in recognizer (per-bubble 🔊 playback).
function abortAllSpeech() {
  _stopAllVoice();
  addLog('Speech aborted — "computer stop"');
}

// Dedicated barge-in recognizer. Runs only while TTS audio is playing AND
// conversation mode is OFF — conversation mode already barges in on any voice
// via its VAD loop, and the bridge catches "computer stop" server-side there.
// On hearing the stop phrase it aborts playback instantly, with no server trip.
const STOP_LISTENER = {
  rec:    null,
  active: false,
  phrase: /\b(?:computer[\s,]*)?stop\b|\bbelay that\b|\bstop talking\b|\bcomputer cancel\b/i,
};

function _startStopListener() {
  // Hard block on mobile/tablet. Mobile Chrome ignores
  // SpeechRecognition.continuous, so this barge-in recognizer ends every few
  // seconds and onend (below) restarts it — re-grabbing the mic during every
  // TTS playback and triggering a perpetual OS "site is using your microphone"
  // notification that thrashes audio output. On mobile view the Captain taps
  // to stop playback instead; voice input there runs ONLY from the dictation
  // button. This guard, paired with the one in _startWakeListener(), means no
  // recognizer auto-grabs the mic on a phone.
  if (_isMobileDevice()) return;
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR || STOP_LISTENER.active || CONVO.active) return;
  _stopWakeListener();                   // never run two recognizers at once
  let rec;
  try { rec = new SR(); } catch (e) { _restartWakeIfEnabled(); return; }
  rec.continuous     = true;
  rec.interimResults = true;             // interim → catch "stop" before the pause
  rec.lang           = 'en-US';
  rec.onresult = (event) => {
    for (let i = event.resultIndex; i < event.results.length; i++) {
      const heard = event.results[i][0].transcript || '';
      if (_stopPhraseRegex().test(heard)) {
        addLog(`Voice stop heard: "${heard.trim().slice(0, 40)}"`);
        abortAllSpeech();
        _stopStopListener();
        return;
      }
    }
  };
  rec.onerror = (e) => {
    if (e.error === 'not-allowed') _stopStopListener();
  };
  rec.onend = () => {
    // Web Speech auto-stops periodically; restart while playback is still live.
    if (STOP_LISTENER.active) { try { rec.start(); } catch (e) {} }
  };
  try {
    rec.start();
    STOP_LISTENER.rec    = rec;
    STOP_LISTENER.active = true;
  } catch (e) { /* already running */ }
}

function _stopStopListener() {
  if (!STOP_LISTENER.active && !STOP_LISTENER.rec) return;
  STOP_LISTENER.active = false;
  if (STOP_LISTENER.rec) {
    STOP_LISTENER.rec.onend   = null;
    STOP_LISTENER.rec.onerror = null;
    try { STOP_LISTENER.rec.abort(); } catch (e) {}
    STOP_LISTENER.rec = null;
  }
  _restartWakeIfEnabled();                // hand the mic back to the wake listener
}

// ── Mic graph ──────────────────────────────────────────────────────────────
// The AudioContext lives for the whole overlay session; the mic STREAM is
// (re)acquired only for LISTENING and released in every other state, so the
// VAD recorder and a SpeechRecognition instance never own the mic at once —
// the old design's hard-won rule. Re-acquiring getUserMedia after the first
// grant costs ~150ms and never re-prompts.
async function _convoEnsureMic() {
  if (!CONVO.audioCtx) {
    CONVO.audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  }
  try { await CONVO.audioCtx.resume(); } catch (e) {}
  if (CONVO.stream && CONVO.processor) return true;
  try {
    CONVO.stream = await navigator.mediaDevices.getUserMedia({
      audio: {
        echoCancellation: true,   // reject the officer's own TTS coming back in
        noiseSuppression: true,   // reject steady room noise
        autoGainControl:  true,
      },
      video: false,
    });
  } catch (e) {
    addLog('Convo mic denied: ' + (e.message || e));
    return false;
  }
  const ctx = CONVO.audioCtx;
  const source = ctx.createMediaStreamSource(CONVO.stream);

  // Silent sink — runs the processor without echoing the mic to the speakers.
  const sink = ctx.createGain();
  sink.gain.value = 0;
  sink.connect(ctx.destination);
  const proc = ctx.createScriptProcessor(2048, 1, 1);
  source.connect(proc);
  proc.connect(sink);

  try {
    const analyser = ctx.createAnalyser();
    analyser.fftSize = 256;
    analyser.smoothingTimeConstant = 0.5;
    source.connect(analyser);
    BRAIN.inputFreq = new Uint8Array(analyser.frequencyBinCount);
    CONVO.micAnalyser = analyser;
  } catch (e) { CONVO.micAnalyser = null; }

  CONVO.source    = source;
  CONVO.processor = proc;
  return true;
}

// Stop the mic stream + per-turn nodes; keep CONVO.audioCtx alive.
function _convoReleaseMic() {
  clearTimeout(CONVO.maxTimer);
  if (CONVO.mediaRecorder) {
    CONVO.mediaRecorder.ondataavailable = null;
    CONVO.mediaRecorder.onstop = null;
    if (CONVO.mediaRecorder.state !== 'inactive') {
      try { CONVO.mediaRecorder.stop(); } catch (e) {}
    }
    CONVO.mediaRecorder = null;
  }
  if (CONVO.processor) {
    CONVO.processor.onaudioprocess = null;
    try { CONVO.processor.disconnect(); } catch (e) {}
    CONVO.processor = null;
  }
  if (CONVO.source) { try { CONVO.source.disconnect(); } catch (e) {} CONVO.source = null; }
  if (CONVO.stream) { CONVO.stream.getTracks().forEach(t => t.stop()); CONVO.stream = null; }
  CONVO.micAnalyser = null;
}

// One-time ambient-noise calibration. The threshold is deliberately less
// sensitive than the old design (which tripped on background noise): the old
// floor was 0.003, the new floor is 0.014, multiplier 4×.
async function _convoCalibrate() {
  if (CONVO.calibrated || !CONVO.processor) return;
  _convoLabel('CALIBRATING…');
  const samples = [];
  await new Promise(resolve => {
    let n = 0;
    CONVO.processor.onaudioprocess = e => {
      const d = e.inputBuffer.getChannelData(0);
      let s = 0; for (let i = 0; i < d.length; i++) s += d[i] * d[i];
      samples.push(Math.sqrt(s / d.length));
      if (++n >= 24) resolve();          // ~24 buffers ≈ 1.1s
    };
  });
  CONVO.processor.onaudioprocess = null;
  const ambient = samples.reduce((a, b) => a + b, 0) / (samples.length || 1);
  CONVO.threshold  = Math.min(0.05, Math.max(0.014, ambient * 4));
  CONVO.calibrated = true;
  addLog(`Convo calibrated — ambient=${ambient.toFixed(4)} threshold=${CONVO.threshold.toFixed(4)}`);
}

// ── LISTENING — open the mic, record, watch for 2.5s of sustained silence ──
async function convoStartListening() {
  if (!BRAIN.active) return;
  const gen = ++CONVO.gen;               // stale turns compare against this
  _convoStopWakeListener();
  _convoStopInterruptListener();
  if (CONVO.abort) { try { CONVO.abort.abort(); } catch (e) {} CONVO.abort = null; }

  const ok = await _convoEnsureMic();
  if (!ok || !BRAIN.active || CONVO.gen !== gen) {
    if (!ok && BRAIN.active && CONVO.gen === gen) {
      convoState('idle');
      _convoLabel('MIC ACCESS DENIED — ENABLE IT, THEN TAP THE AVATAR');
    }
    return;
  }
  await _convoCalibrate();
  if (!BRAIN.active || CONVO.gen !== gen) return;

  CONVO.speechDetected = false;
  CONVO.speechStart    = null;
  CONVO.silenceStart   = null;
  CONVO.aboveStart     = null;
  clearTimeout(CONVO.maxTimer);

  // Fresh recorder each turn so the first chunk carries the WebM container header.
  const mime = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
    ? 'audio/webm;codecs=opus' : 'audio/ogg;codecs=opus';
  CONVO.chunks = [];
  CONVO.mediaRecorder = new MediaRecorder(CONVO.stream, { mimeType: mime });
  CONVO.mediaRecorder.ondataavailable = e => { if (e.data.size > 0) CONVO.chunks.push(e.data); };
  CONVO.mediaRecorder.start(100);

  CONVO.processor.onaudioprocess = _convoVadTick;
  convoState('listening', 'LISTENING — SPEAK NOW');
  _convoArmIdleTimer();
}

// If the Captain says nothing at all, drop back to the wake-word IDLE state
// instead of recording background noise forever.
function _convoArmIdleTimer() {
  _convoClearIdleTimer();
  CONVO.idleTimer = setTimeout(() => {
    if (CONVO.state === 'listening' && !CONVO.speechDetected) {
      addLog('Convo idle — no speech; re-armed for wake word');
      convoGoIdle();
    }
  }, CONVO.IDLE_TIMEOUT_MS);
}
function _convoClearIdleTimer() {
  if (CONVO.idleTimer) { clearTimeout(CONVO.idleTimer); CONVO.idleTimer = null; }
}

// VAD — runs on every audio buffer while state === 'listening'.
function _convoVadTick(e) {
  if (CONVO.state !== 'listening') return;
  const d = e.inputBuffer.getChannelData(0);
  let s = 0; for (let i = 0; i < d.length; i++) s += d[i] * d[i];
  const rms = Math.sqrt(s / d.length);

  BRAIN.inputRms = rms;
  if (CONVO.micAnalyser && BRAIN.inputFreq) CONVO.micAnalyser.getByteFrequencyData(BRAIN.inputFreq);

  const micBar = document.getElementById('mic-bar');
  if (micBar) {
    micBar.style.width = Math.min(100, rms * 2000) + '%';
    micBar.style.background = rms > CONVO.threshold ? 'var(--data-red)' : 'var(--data-green)';
  }

  if (!CONVO.speechDetected) {
    // Waiting for speech — require sustained energy so a click cannot trigger.
    if (rms > CONVO.threshold) {
      if (!CONVO.aboveStart) CONVO.aboveStart = Date.now();
      if (Date.now() - CONVO.aboveStart >= CONVO.SPEECH_HOLD_MS) {
        CONVO.speechDetected = true;
        CONVO.speechStart    = Date.now();
        CONVO.silenceStart   = null;
        CONVO.aboveStart     = null;
        _convoClearIdleTimer();            // real speech — cancel the idle drop
        BRAIN.state = 'recording';
        _convoLabel('RECORDING…');
        CONVO.maxTimer = setTimeout(convoFlush, CONVO.MAX_SPEECH_MS);
      }
    } else {
      CONVO.aboveStart = null;
    }
  } else {
    // Speech in progress — submit after SILENCE_HOLD_MS of sustained quiet.
    if (rms < CONVO.threshold) {
      if (!CONVO.silenceStart) CONVO.silenceStart = Date.now();
      const left = (CONVO.SILENCE_HOLD_MS - (Date.now() - CONVO.silenceStart)) / 1000;
      _convoLabel(`RECORDING…  ${left > 0 ? left.toFixed(1) : '0.0'}s`);
      if (left <= 0) convoFlush();
    } else {
      CONVO.silenceStart = null;
      _convoLabel('RECORDING…');
    }
  }
}

// End the current utterance and hand the recorded audio to the bridge. The
// chunk snapshot is taken inside onstop so it includes the final flushed
// chunk, then the mic is released before the SpeechRecognition-owned states.
function convoFlush() {
  if (CONVO.state !== 'listening' || !CONVO.speechDetected) return;
  clearTimeout(CONVO.maxTimer);
  _convoClearIdleTimer();
  if (CONVO.processor) CONVO.processor.onaudioprocess = null;
  const duration = Date.now() - (CONVO.speechStart || Date.now());
  const gen = CONVO.gen;
  const rec = CONVO.mediaRecorder;
  if (!rec) { convoStartListening(); return; }
  rec.onstop = () => {
    const captured = [...CONVO.chunks];   // includes the final flushed chunk
    _convoReleaseMic();                   // free the mic for the barge-in recognizer
    if (CONVO.gen !== gen || !BRAIN.active) return;
    if (duration < CONVO.MIN_SPEECH_MS) { convoStartListening(); return; }
    convoProcess(captured, gen);
  };
  if (rec.state !== 'inactive') { try { rec.stop(); } catch (e) { rec.onstop(); } }
  else rec.onstop();
}

// Barge-in — abort the in-flight reply + playback, then loop straight back to
// LISTENING. Fired by the barge-in recognizer on "Vector, hold on" /
// "computer stop" / etc., and by a tap on the sphere while the officer speaks.
function convoBargeIn() {
  if (CONVO.abort) { try { CONVO.abort.abort(); } catch (e) {} CONVO.abort = null; }
  clearTtsQueue();
  if (CONVO.currentAudio) { try { CONVO.currentAudio.pause(); } catch (e) {} CONVO.currentAudio = null; }
  BRAIN.outputRms = 0; BRAIN.outputFreq = null;
  _convoStopInterruptListener();
  addLog('Convo barge-in — listening again');
  convoStartListening();
}

// ── Wake-word recognizer — runs only in IDLE ───────────────────────────────
function _convoStartWakeListener() {
  // Hard block on mobile/tablet. Mobile Chrome ignores SpeechRecognition.continuous,
  // so the recognizer ends every few seconds and rec.onend restarts it — thrashing
  // the mic and triggering a perpetual OS "site is using your microphone" notification.
  // On mobile the Captain taps the sphere to start each turn instead of speaking a
  // wake phrase. _convoOverlayClick already calls convoStartListening() on an idle tap.
  if (_isMobileDevice()) return;
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR || CONVO.wakeRec) return;
  let rec;
  try { rec = new SR(); } catch (e) { return; }
  rec.continuous     = true;
  rec.interimResults = false;     // a finalized phrase = a real pause after the word
  rec.lang           = 'en-US';
  const re = _convoWakeRegex(CREW_VOICE);
  rec.onresult = (ev) => {
    for (let i = ev.resultIndex; i < ev.results.length; i++) {
      if (!ev.results[i].isFinal) continue;
      const heard = (ev.results[i][0].transcript || '').toLowerCase();
      if (re.test(heard)) {
        addLog(`Convo wake: "${heard.trim().slice(0, 40)}"`);
        _convoStopWakeListener();
        convoStartListening();
        return;
      }
    }
  };
  rec.onerror = (e) => {
    if (e.error === 'not-allowed') {
      _convoStopWakeListener();
      convoState('idle');
      _convoLabel('MIC ACCESS DENIED — ENABLE IT, THEN TAP THE AVATAR');
    }
  };
  rec.onend = () => {
    // Chrome auto-stops the recognizer every ~60s; restart while still idle.
    if (CONVO.wakeRec === rec && CONVO.state === 'idle') {
      try { rec.start(); } catch (e) {}
    }
  };
  try { rec.start(); CONVO.wakeRec = rec; } catch (e) {}
}

function _convoStopWakeListener() {
  const rec = CONVO.wakeRec;
  if (!rec) return;
  CONVO.wakeRec = null;
  rec.onend = null; rec.onerror = null; rec.onresult = null;
  try { rec.abort(); } catch (e) {}
}

// ── Barge-in recognizer — runs in THINKING + SPEAKING ──────────────────────
function _convoStartInterruptListener() {
  // Hard block on mobile/tablet — same reason as _convoStartWakeListener above.
  // On mobile the Captain taps the sphere to barge in instead (handled by
  // _convoOverlayClick → convoBargeIn() when state is 'speaking').
  if (_isMobileDevice()) return;
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR || CONVO.interruptRec) return;
  let rec;
  try { rec = new SR(); } catch (e) { return; }
  rec.continuous     = true;
  rec.interimResults = true;      // catch the interrupt before the user pauses
  rec.lang           = 'en-US';
  const re = _convoInterruptRegex(CREW_VOICE);
  rec.onresult = (ev) => {
    for (let i = ev.resultIndex; i < ev.results.length; i++) {
      const heard = ev.results[i][0].transcript || '';
      // Hard stop — "<officer> stop" / "computer stop": halt playback and
      // drop to IDLE so the Captain must say a wake word to resume.
      if (_stopPhraseRegex().test(heard)) {
        addLog(`Convo stop: "${heard.trim().slice(0, 40)}" — standing by for wake word`);
        _stopAllVoice();
        convoGoIdle();
        return;
      }
      // Conversational barge-in ("Vector, hold on") — cut in and resume listening.
      if (re.test(heard)) {
        addLog(`Convo interrupt: "${heard.trim().slice(0, 40)}"`);
        convoBargeIn();
        return;
      }
    }
  };
  rec.onerror = () => {};
  rec.onend = () => {
    if (CONVO.interruptRec === rec &&
        (CONVO.state === 'thinking' || CONVO.state === 'speaking')) {
      try { rec.start(); } catch (e) {}
    }
  };
  try { rec.start(); CONVO.interruptRec = rec; } catch (e) {}
}

function _convoStopInterruptListener() {
  const rec = CONVO.interruptRec;
  if (!rec) return;
  CONVO.interruptRec = null;
  rec.onend = null; rec.onerror = null; rec.onresult = null;
  try { rec.abort(); } catch (e) {}
}

// ── TTS audio queue — plays sentence chunks back-to-back so the user hears
// Data start talking as soon as sentence 1 is synthesized, while sentence 2
// is still being generated. Drops perceived latency by ~50% vs the old
// full-pipeline-then-play approach.
const _ttsQueue = { items: [], playing: false, current: null, analyser: null, sampleTimer: null };

function enqueueTtsChunk(b64, mime) {
  _ttsQueue.items.push({ b64, mime });
  if (!_ttsQueue.playing) _playNextTtsChunk();
}

function clearTtsQueue() {
  _ttsQueue.items.length = 0;
  if (_ttsQueue.sampleTimer) { clearInterval(_ttsQueue.sampleTimer); _ttsQueue.sampleTimer = null; }
  if (_ttsQueue.current) { try { _ttsQueue.current.pause(); } catch {} _ttsQueue.current = null; }
  _ttsQueue.playing = false;
  BRAIN.outputRms = 0;
  BRAIN.outputFreq = null;
  _stopStopListener();   // playback over — release the barge-in recognizer
}

function _playNextTtsChunk() {
  const next = _ttsQueue.items.shift();
  if (!next) {
    _ttsQueue.playing = false;
    BRAIN.outputRms = 0;
    BRAIN.outputFreq = null;
    _stopStopListener();   // queue drained — release the barge-in recognizer
    return;
  }
  _ttsQueue.playing = true;
  // Arm the voice barge-in recognizer for global-comms playback so the
  // Captain can cut it off by saying "computer stop". Conversation mode runs
  // its own interrupt listener, so skip it there. _startStopListener()
  // self-guards, so calling it on every chunk is harmless.
  if (!CONVO.active) _startStopListener();

  const bytes = Uint8Array.from(atob(next.b64), c => c.charCodeAt(0));
  const url   = URL.createObjectURL(new Blob([bytes], { type: next.mime || 'audio/wav' }));
  const audio = new Audio(url);
  audio.playbackRate = PLAYBACK_RATE;
  _ttsQueue.current = audio;
  CONVO.currentAudio = audio;       // so convoBargeIn()/convoTeardown() can kill it

  // Per-chunk analyser feed for the BRAIN visualization
  let sampleTimer = null;
  try {
    const ctx = BRAIN.getAudioCtx();
    if (ctx) {
      if (ctx.state === 'suspended') ctx.resume();   // mobile: graph is muted while suspended
      const src = ctx.createMediaElementSource(audio);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 512;
      analyser.smoothingTimeConstant = 0.6;
      const gain = ctx.createGain();
      gain.gain.value = TTS_GAIN;
      src.connect(analyser);
      analyser.connect(gain);
      gain.connect(ctx.destination);
      const buf     = new Uint8Array(analyser.frequencyBinCount);
      const freqBuf = new Uint8Array(analyser.frequencyBinCount);
      BRAIN.outputFreq = freqBuf;
      sampleTimer = setInterval(() => {
        analyser.getByteTimeDomainData(buf);
        analyser.getByteFrequencyData(freqBuf);
        let sum = 0;
        for (let i = 0; i < buf.length; i++) {
          const v = (buf[i] - 128) / 128;
          sum += v * v;
        }
        BRAIN.outputRms = Math.sqrt(sum / buf.length);
      }, 33);
      _ttsQueue.sampleTimer = sampleTimer;
    }
  } catch (e) { /* analyser optional */ }

  const cleanup = () => {
    URL.revokeObjectURL(url);
    if (sampleTimer) clearInterval(sampleTimer);
    _ttsQueue.sampleTimer = null;
    _ttsQueue.current = null;
    // Hand off to the next chunk (or stop if queue drained)
    _playNextTtsChunk();
  };
  audio.onended = cleanup;
  audio.onerror = cleanup;
  audio.play().catch(cleanup);
}

// ── THINKING → SPEAKING — upload the audio, stream the reply, play it back ─
// `gen` is the turn token captured at convoFlush. If a barge-in starts a new
// turn (bumping CONVO.gen) this run becomes stale and bows out without looping.
async function convoProcess(chunks, gen) {
  if (!BRAIN.active || CONVO.gen !== gen) return;
  convoState('thinking', `${crewName(CREW_VOICE).toUpperCase()} IS THINKING…`);
  _convoStartInterruptListener();           // "computer stop" works during the wait
  addLog('Transcribing…');

  const mime = chunks[0]?.type || 'audio/webm';
  const blob = new Blob(chunks, { type: mime });

  // One growing assistant bubble — sentences stream in but render into it.
  let dataMsgEl = null, dataConvoTurn = null, fullResponse = '', spoke = false;
  let crewTurnName = crewName(CREW_VOICE);
  let convoVoiceErr = '';
  CONVO.abort = new AbortController();

  try {
    const res = await fetch(`${API_BASE}/speak_stream?voice=${encodeURIComponent(CREW_VOICE)}`, {
      method:  'POST',
      headers: { 'Content-Type': mime },
      body:    blob,
      signal:  CONVO.abort.signal,
    });
    if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);

    const reader  = res.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '', stop = false;

    while (!stop) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let sep;                              // SSE events end with a blank line
      while ((sep = buffer.indexOf('\n\n')) >= 0) {
        const raw = buffer.slice(0, sep);
        buffer = buffer.slice(sep + 2);
        if (raw.startsWith(':')) continue;  // keepalive comment
        let evt = 'message', dataLine = '';
        for (const line of raw.split('\n')) {
          if      (line.startsWith('event: ')) evt = line.slice(7).trim();
          else if (line.startsWith('data: '))  dataLine = line.slice(6);
        }
        if (!dataLine) continue;
        let payload = {};
        try { payload = JSON.parse(dataLine); } catch { continue; }

        if (evt === 'crew') {
          if (payload.name) crewTurnName = payload.name;
        } else if (evt === 'interrupt') {
          // Server STT heard "computer stop" — discard, no reply expected.
          addLog('Voice interrupt — message discarded');
          stop = true;
          break;
        } else if (evt === 'user_text') {
          appendMessage('user', payload.text);
          _convoAppendTurn('user', payload.text);
        } else if (evt === 'text_chunk') {
          fullResponse = (fullResponse + ' ' + payload.text).trim();
          const shown = (crewTurnName && crewTurnName !== 'Data')
            ? `${crewTurnName}: ${fullResponse}` : fullResponse;
          if (!dataMsgEl) {
            dataMsgEl = appendMessage('data', fullResponse);
            if (BRAIN.active) {
              const t = document.getElementById('convo-transcript');
              if (t) {
                dataConvoTurn = document.createElement('div');
                dataConvoTurn.className = 'convo-turn-data';
                dataConvoTurn.textContent = shown;
                t.appendChild(dataConvoTurn);
                while (t.children.length > 6) t.removeChild(t.firstChild);
              }
            }
          } else {
            const el = dataMsgEl.querySelector('.text.md-content');
            if (el) el.innerHTML = renderMarkdown(fullResponse);
            if (dataConvoTurn) dataConvoTurn.textContent = shown;
          }
        } else if (evt === 'audio_chunk') {
          if (!spoke) {
            spoke = true;
            convoState('speaking',
              `${crewTurnName.toUpperCase()} SPEAKING — SAY "${crewTurnName.toUpperCase()}, HOLD ON" TO CUT IN`);
          }
          enqueueTtsChunk(payload.audio_b64, payload.audio_mime);
        } else if (evt === 'done') {
          addLog(`${crewTurnName}: ${(payload.response_text || '').substring(0, 40)}…`);
        } else if (evt === 'error') {
          const err = payload.error || 'unknown';
          if (err === 'no_speech') {
            addLog('No speech detected');
          } else if (err === 'warming_up') {
            addLog(payload.message || 'Voice models warming up');
            if (BRAIN.active) _convoLabel('VOICE MODELS WARMING UP — ONE MOMENT…');
          } else {
            // Never silently loop on a hard error — surface why.
            addLog(`Voice error: ${err}`);
            convoVoiceErr = err;
            if (BRAIN.active) {
              _convoLabel(/unavailable/i.test(err)
                ? 'VOICE COMPONENTS NOT INSTALLED'
                : `VOICE ERROR — ${String(err).slice(0, 40)}`);
            }
          }
        }
      }
    }
  } catch (e) {
    if (e.name === 'AbortError') return;    // convoBargeIn owns the next transition
    addLog(`Bridge error: ${e.message || e}`);
  }
  CONVO.abort = null;

  // Wait for queued sentences to finish before re-opening the mic, so it does
  // not capture the officer's own voice as the next utterance.
  while (_ttsQueue.playing && BRAIN.active && CONVO.gen === gen) {
    await new Promise(r => setTimeout(r, 100));
  }
  if (!spoke && CONVO.gen === gen) addLog('No spoken reply received');

  // Voice stack reported unavailable mid-conversation. The deps are baked into
  // the runtime, so this means the baked-in wheels failed to import — surface
  // the reason and stop looping rather than re-opening the mic on silence.
  if (convoVoiceErr && /unavailable/i.test(convoVoiceErr) && BRAIN.active && CONVO.gen === gen) {
    setConvoBrainState('idle', `VOICE UNAVAILABLE - ${convoVoiceErr.slice(0, 90)}`);
    return;
  }

  // Loop — unless a barge-in (which bumps CONVO.gen) already moved us on.
  if (BRAIN.active && CONVO.gen === gen) convoStartListening();
}

const PLAYBACK_RATE = 1.0;   // natural pace. 1.15 was 15% faster than Data should sound.
// >1.0 amplifies via WebAudio GainNode (HTMLAudio.volume caps at 1.0). 1.5 ≈
// +3.5 dB; F5/XTTS output is conservative so this stays clean of clipping.
const TTS_GAIN = 1.5;

function playBase64Audio(b64, mime) {
  return new Promise(resolve => {
    const bytes  = Uint8Array.from(atob(b64), c => c.charCodeAt(0));
    const blob   = new Blob([bytes], { type: mime || 'audio/wav' });
    const url    = URL.createObjectURL(blob);
    const audio  = new Audio(url);
    audio.playbackRate = PLAYBACK_RATE;
    CONVO.currentAudio = audio;
    _startStopListener();   // arm "computer stop" barge-in for this playback

    // Brain visualization: route playback through an AnalyserNode so the
    // Jarvis-style sphere pulses with Data's voice while he is speaking.
    let analyser = null, sampleTimer = null;
    try {
      const ctx = BRAIN.getAudioCtx();
      if (ctx) {
        if (ctx.state === 'suspended') ctx.resume();   // mobile: graph is muted while suspended
        const src = ctx.createMediaElementSource(audio);
        analyser = ctx.createAnalyser();
        analyser.fftSize = 512;
        analyser.smoothingTimeConstant = 0.6;
        const gain = ctx.createGain();
        gain.gain.value = TTS_GAIN;
        src.connect(analyser);
        analyser.connect(gain);
        gain.connect(ctx.destination);
        const buf      = new Uint8Array(analyser.frequencyBinCount);
        const freqBuf  = new Uint8Array(analyser.frequencyBinCount);
        BRAIN.outputFreq = freqBuf;
        sampleTimer = setInterval(() => {
          analyser.getByteTimeDomainData(buf);
          analyser.getByteFrequencyData(freqBuf);
          let sum = 0;
          for (let i = 0; i < buf.length; i++) {
            const v = (buf[i] - 128) / 128;
            sum += v * v;
          }
          BRAIN.outputRms = Math.sqrt(sum / buf.length);
        }, 33);
      }
    } catch (e) { /* analyser optional — playback still works without it */ }

    const cleanup = () => {
      URL.revokeObjectURL(url);
      if (sampleTimer) clearInterval(sampleTimer);
      BRAIN.outputRms = 0;
      BRAIN.outputFreq = null;
      _stopStopListener();   // playback finished — release the recognizer
      resolve();
    };
    audio.onended = cleanup;
    audio.onerror = cleanup;
    audio.play().catch(cleanup);
  });
}

// ── Mobile audio unlock ────────────────────────────────────────────────────
// Browsers create AudioContexts in the "suspended" state until a user gesture
// resumes them. Every TTS path routes its <audio> element through
// BRAIN.getAudioCtx() via createMediaElementSource(), so a suspended context
// means total silence even though audio.play() resolves. Resume the context on
// the first tap / click / key anywhere on the dashboard — one gesture unlocks
// audio for the whole session. Critical on mobile, harmless on desktop.
let _audioUnlocked = false;
const _AUDIO_UNLOCK_EVENTS = ['pointerdown', 'touchend', 'click', 'keydown'];
function _unlockAudio() {
  if (_audioUnlocked) return;
  const ctx = BRAIN.getAudioCtx();
  if (!ctx) return;
  const finish = () => {
    _audioUnlocked = true;
    _AUDIO_UNLOCK_EVENTS.forEach(ev =>
      window.removeEventListener(ev, _unlockAudio, true));
  };
  if (ctx.state === 'suspended') {
    ctx.resume().then(() => {
      // iOS Safari needs a real buffer played during the gesture to fully unlock.
      try {
        const src = ctx.createBufferSource();
        src.buffer = ctx.createBuffer(1, 1, 22050);
        src.connect(ctx.destination);
        src.start(0);
      } catch (_) {}
      finish();
    }).catch(() => {});
  } else {
    finish();
  }
}
_AUDIO_UNLOCK_EVENTS.forEach(ev =>
  window.addEventListener(ev, _unlockAudio, true));

// ── Test Record (bypass VAD) ──────────────────────────────
async function testRecord() {
  const btn = document.getElementById('test-record-btn');
  btn.disabled = true;
  btn.textContent = '⏺ 3...';
  addLog('TEST: recording 3 seconds...');

  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (e) {
    addLog('TEST: mic denied — ' + e.message);
    btn.disabled = false;
    btn.textContent = '⏺ TEST 3s';
    return;
  }

  const mimeType = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
    ? 'audio/webm;codecs=opus' : 'audio/ogg;codecs=opus';
  const recorder = new MediaRecorder(stream, { mimeType });
  const chunks = [];
  recorder.ondataavailable = e => { if (e.data.size > 0) chunks.push(e.data); };

  recorder.start(100);

  for (let i = 2; i >= 0; i--) {
    await new Promise(r => setTimeout(r, 1000));
    btn.textContent = `⏺ ${i}...`;
  }

  recorder.onstop = async () => {
    stream.getTracks().forEach(t => t.stop());
    btn.textContent = 'SENDING...';
    addLog(`TEST: captured ${chunks.length} chunks`);

    const blob = new Blob(chunks, { type: mimeType });
    addLog(`TEST: blob size=${blob.size} bytes, type=${mimeType}`);
    console.log('[TEST] blob:', blob.size, 'bytes', mimeType);

    try {
      const res = await fetch(`${API_BASE}/speak`, {
        method: 'POST',
        headers: { 'Content-Type': mimeType },
        body: blob,
      });
      console.log('[TEST] /speak HTTP', res.status);
      const data = await res.json();
      console.log('[TEST] response:', data);
      addLog(`TEST: transcribed="${data.user_text}"`);
      addLog(`TEST: Data said="${(data.response_text||'').substring(0,50)}"`);
      if (data.user_text)     appendMessage('user', data.user_text);
      if (data.response_text) appendMessage('data', data.response_text);
      if (data.audio_b64) {
        addLog('TEST: playing audio...');
        await playBase64Audio(data.audio_b64, data.audio_mime);
        addLog('TEST: audio done');
      }
      if (data.error) addLog(`TEST ERROR: ${data.error}`);
    } catch (e) {
      console.error('[TEST] fetch error:', e);
      addLog('TEST: fetch failed — ' + e.message);
    }

    btn.disabled = false;
    btn.textContent = '⏺ TEST 3s';
  };

  recorder.stop();
}

// ── Dictation (mic → text box) ────────────────────────────
let _dictRecorder = null;
let _dictChunks   = [];
let _dictActive   = false;
let _dictAborted  = false;   // set true by Esc to skip transcribe on stop

// ── Browser-STT fallback (Web Speech API) ──────────────────
// The core build ships without the server Whisper stack, so /transcribe is
// unavailable. When the bridge reports no server STT, dictation runs on the
// browser's own SpeechRecognition (Chrome/Edge) and feeds final transcripts
// straight into the target input.
let _sttServerAvailable = null;   // null = not probed yet
let _browserRec = null;           // active SpeechRecognition session

async function _serverSttAvailable() {
  if (_sttServerAvailable !== null) return _sttServerAvailable;
  try {
    const r = await fetch(`${API_BASE}/voice/status`);
    const d = await r.json();
    _sttServerAvailable = !!(d.stt_available ?? d.stt_loaded);
  } catch {
    _sttServerAvailable = false;
  }
  return _sttServerAvailable;
}

function _browserDictationToggle(btn, targetId, wakeMode = false) {
  if (_browserRec) { try { _browserRec.stop(); } catch {} return; }
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) {
    addLog('Dictation unavailable: no server STT and this browser has no SpeechRecognition (use Chrome/Edge)');
    return;
  }
  const input = document.getElementById(targetId) || document.getElementById('chat-input');
  if (!input) { addLog('Dictation: no input found'); return; }

  const rec = new SR();
  rec.lang = navigator.language || 'en-US';
  // Wake-initiated dictation is hands-free: continuous=false makes the
  // recognizer auto-stop at the first natural pause so it can submit on its
  // own. Manual (button) dictation stays continuous until the Captain hits ⏹.
  rec.continuous = !wakeMode;
  rec.interimResults = false;
  let _heardText = false;
  rec.onresult = (e) => {
    for (let i = e.resultIndex; i < e.results.length; i++) {
      if (e.results[i].isFinal) {
        const txt = e.results[i][0].transcript.trim();
        if (txt) {
          input.value = (input.value.trimEnd() ? input.value.trimEnd() + ' ' : '') + txt;
          input.dispatchEvent(new Event('input', { bubbles: true }));  // let autogrow resize
          _heardText = true;
        }
      }
    }
  };
  rec.onerror = (e) => {
    if (e.error !== 'no-speech' && e.error !== 'aborted') addLog('Dictation error: ' + e.error);
  };
  rec.onend = () => {
    _browserRec = null;
    if (btn) { btn.textContent = '🎙'; btn.classList.remove('dictating'); }
    input.focus();
    addLog('Dictation complete (browser STT)');
    // Hands-free wake path: speak the reply back and auto-submit the dictated
    // prompt. sendMessage() flips BRAIN.active, which gates the wake re-arm
    // below so the mic does not immediately reopen mid-reply.
    if (wakeMode && _heardText) {
      if (targetId === 'chat-input') _autoSpeakNextReply = true;
      if (typeof _autoSubmitFromInput === 'function') _autoSubmitFromInput(targetId);
    }
    // Hand the recognizer slot back to the wake-word listener
    if (typeof _restartWakeIfEnabled === 'function') _restartWakeIfEnabled();
  };

  _browserRec = rec;
  if (btn) { btn.textContent = '⏹'; btn.classList.add('dictating'); }
  addLog(wakeMode
    ? 'Wake dictation (browser STT) — speak; stops automatically at a pause'
    : 'Dictation (browser STT) — speak, click ⏹ to finish');
  rec.start();
}

async function toggleDictation(btnFromEvent) {
  if (_browserRec) {                 // browser-STT session in flight — stop it
    try { _browserRec.stop(); } catch {}
    return;
  }
  if (_dictActive) {
    _dictRecorder?.stop();
    return;
  }

  // btn may be the button that fired the click (per-pane), or fall back to the
  // main pane button if invoked without an argument.
  const btn = btnFromEvent || document.getElementById('dictate-btn');
  const targetId = btn?.dataset?.targetInput || _activeInputId || 'chat-input';

  // No server Whisper? Run dictation on the browser's own recognizer.
  if (!(await _serverSttAvailable())) {
    _browserDictationToggle(btn, targetId);
    return;
  }

  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (e) {
    addLog('Mic access denied');
    return;
  }

  const mimeType = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
    ? 'audio/webm;codecs=opus' : 'audio/ogg;codecs=opus';

  _dictChunks  = [];
  _dictActive  = true;
  btn.textContent = '⏹';
  btn.classList.add('dictating');

  _dictRecorder = new MediaRecorder(stream, { mimeType });
  _dictRecorder.ondataavailable = e => { if (e.data.size > 0) _dictChunks.push(e.data); };
  _dictRecorder.onstop = async () => {
    _dictActive = false;
    btn.textContent = '🎙';
    btn.classList.remove('dictating');
    stream.getTracks().forEach(t => t.stop());

    if (_dictAborted) {
      _dictAborted = false;
      addLog('Dictation: cancelled (Esc)');
      btn.disabled = false;
      return;
    }

    btn.disabled = true;
    btn.textContent = '…';

    const blob = new Blob(_dictChunks, { type: mimeType });
    try {
      const res  = await fetch(`${API_BASE}/transcribe`, {
        method: 'POST',
        headers: { 'Content-Type': mimeType },
        body: blob,
      });
      const data = await res.json();
      if (data.text) {
        const input = document.getElementById(targetId) || document.getElementById('chat-input');
        if (input) {
          input.value = (input.value.trimEnd() ? input.value.trimEnd() + ' ' : '') + data.text;
          input.focus();
          input.dispatchEvent(new Event('input', { bubbles: true }));  // let autogrow resize
        }
        addLog('Dictation complete');
      } else {
        addLog('Dictation: no speech detected');
      }
    } catch (e) {
      addLog('Dictation error: ' + e.message);
    }
    btn.disabled = false;
    btn.textContent = '🎙';
  };

  _dictRecorder.start();
}

// ── Backend Mode Toggle ───────────────────────────────────
async function fetchMode() {
  try {
    const res = await fetch(`${API_BASE}/mode`);
    const data = await res.json();
    updateModeUI(data.mode);
  } catch (e) { /* bridge not yet up */ }
}

async function setMode(mode) {
  try {
    const res = await fetch(`${API_BASE}/mode`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode })
    });
    const data = await res.json();
    updateModeUI(data.mode);
    addLog(`Mode: ${data.mode === 'cli' ? 'STANDARD' : 'EXPERIMENTAL (API)'}`);
  } catch (e) {
    addLog('Mode switch failed');
  }
}

async function setModel(model) {
  try {
    const res = await fetch(`${API_BASE}/model`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ model })
    });
    const data = await res.json();
    updateModelUI(data.model);
    addLog(`Model: ${data.model.includes('sonnet') ? 'Sonnet (fast)' : 'Opus (quality)'}`);
  } catch (e) {
    addLog('Model switch failed — API mode only');
  }
}

// Sidebar mode/model widgets were removed in favor of the comms-page provider
// dropdown. These functions stay as null-safe no-ops so callers (fetchVitals)
// don't blow up. The provider dropdown is now the source of truth.
function updateModelUI(_model) { /* widget removed */ }
function updateModeUI(_mode)   { /* widget removed */ }

// ── Provider pill (top-bar clickable selector) ────────────
const PROVIDER_PILL_MAP = {
  'claude-cli':        { text: 'CLAUDE OPUS (LATEST)', cls: 'orange' },
  'claude-cli-opus-5': { text: 'CLAUDE OPUS 5',        cls: 'orange' },
  'claude-cli-opus-48':{ text: 'CLAUDE OPUS 4.8',      cls: 'orange' },
  'claude-cli-sonnet': { text: 'CLAUDE SONNET (LATEST)', cls: 'teal' },
  'claude-cli-haiku':  { text: 'CLAUDE HAIKU (LATEST)',  cls: 'yellow' },
  'claude-cli-fable':  { text: 'CLAUDE FABLE (LATEST)', cls: 'purple' },
  'claude-api':        { text: 'CLAUDE (API)',         cls: 'orange' },
  'claude-api-fast':   { text: '⚡ HAIKU 4.5 (FAST)',  cls: 'yellow' },
  'codex':             { text: 'OPENAI CODEX (GPT-6 ASTRA)', cls: 'green' },
  'codex-sol':         { text: 'CODEX GPT-6 SOL',      cls: 'green'  },
  'codex-luna':        { text: 'CODEX GPT-6 LUNA',     cls: 'green'  },
  'codex-mini':        { text: 'CODEX GPT-6 LUNA',     cls: 'green'  },
  'gemini':            { text: 'GEMINI 4 HYDROGEN',    cls: 'blue'   },
  'grok':              { text: 'XAI GROK (LATEST)',    cls: 'orange' },
  'openrouter':        { text: 'OPENROUTER FREE',      cls: 'blue'   },
  'ollama':            { text: 'OLLAMA',               cls: 'purple' },
  'ollama-small':      { text: 'QWEN 3B (LOCAL)',      cls: 'teal'   },
};

function _providerPillCfg(provider) {
  const base = PROVIDER_PILL_MAP[provider.id]
    || { text: (provider.label || provider.id).toUpperCase(), cls: 'orange' };
  // For ollama, prefer the running model name in the pill text
  if ((provider.id === 'ollama' || provider.id === 'ollama-small') && provider.model) {
    return { text: provider.model.toUpperCase(), cls: base.cls };
  }
  // The boot model refresh names the real model behind "latest" aliases
  // (e.g. CLAUDE OPUS 5.5, CODEX GPT-6 ASTRA, GROK 4.7).
  if (provider.display) {
    return { text: String(provider.display).toUpperCase(), cls: base.cls };
  }
  return base;
}

function _updateProviderPill(provider) {
  if (!provider) return;
  const pill  = document.getElementById('provider-pill');
  const label = document.getElementById('provider-pill-label');
  if (!pill || !label) return;
  const cfg = _providerPillCfg(provider);
  label.textContent = cfg.text;
  pill.className    = `pill ${cfg.cls} provider-pill-btn`;
}

function toggleProviderMenu(evt) {
  if (evt) evt.stopPropagation();
  const menu = document.getElementById('provider-menu');
  if (!menu) return;
  menu.classList.toggle('hidden');
}

function _closeProviderMenuOnOutsideClick(e) {
  const menu = document.getElementById('provider-menu');
  const pill = document.getElementById('provider-pill');
  if (!menu || menu.classList.contains('hidden')) return;
  if (menu.contains(e.target) || pill?.contains(e.target)) return;
  menu.classList.add('hidden');
}
document.addEventListener('click', _closeProviderMenuOnOutsideClick);

function _updateVitalsModelLine(provider) {
  const el = document.getElementById('vitals-model');
  if (!el || !provider) return;
  // Compact display: just the model name (truncated if long)
  const m = provider.model || provider.id || '—';
  el.textContent = m.length > 24 ? m.slice(0, 21) + '...' : m;
  el.title = `${provider.label || ''} (${m})`;
}

// Cache of /providers — used by per-window dropdowns so they don't each
// hit the bridge separately. Refreshed by loadProviders().
let _providersCache = [];
let _lastKnownActiveProvider = null;

// Reasoning-effort ladder. The bridge is the source of truth (it rides along on
// /providers); this list only covers the window before the first fetch lands.
const EFFORT_LEVELS_FALLBACK = [
  { id: '',       short: 'AUTO'    },
  { id: 'low',    short: 'LOW'   },
  { id: 'medium', short: 'MEDIUM'  },
  { id: 'high',   short: 'HIGH'   },
  { id: 'xhigh',  short: 'XHIGH' },
  { id: 'max',    short: 'MAX'     },
];
let _effortLevelsCache = [];
let _lastKnownActiveEffort = '';

async function loadProviders() {
  try {
    const res = await fetch(`${API_BASE}/providers`);
    const data = await res.json();
    _providersCache = data.providers || [];
    _lastKnownActiveProvider = data.active;
    await _loadAutoMode();
    if (Array.isArray(data.effort_levels) && data.effort_levels.length) {
      _effortLevelsCache = data.effort_levels;
    }
    if (typeof data.effort === 'string') _lastKnownActiveEffort = data.effort;
    // One time per install: a main-chat effort saved before Auto could pick
    // effort is cleared, so Auto mode starts on AUTO effort.
    if (_autoMode && _lastKnownActiveEffort && !localStorage.getItem('data-auto-effort-reset-v1')) {
      localStorage.setItem('data-auto-effort-reset-v1', '1');
      _clearGlobalEffortForAuto();
    }
    // Sign-in CTA: render BEFORE any early return so it shows even when the
    // provider dropdown menu is not mounted in the current view.
    _renderAuthCta(data.needs_auth, data.providers || [], data.active);
    // Refresh any per-window dropdowns that are already mounted
    _refreshAllWindowProviderDropdowns();
    _refreshAllEffortDropdowns();
    const menu = document.getElementById('provider-menu');
    if (!menu) return;
    menu.innerHTML = '';
    let activeProvider = null;
    // Selector shows ONLY connected/installed models. Discovery + install of
    // new ones lives on the AI Connectors page.
    const connected = data.providers.filter(p => p.available && (!p.hidden || p.id === data.active));
    if (_autoAvailable) {
      const autoItem = document.createElement('button');
      autoItem.type = 'button';
      autoItem.className = 'provider-menu-item' + (_autoMode ? ' active' : '');
      autoItem.textContent = 'Auto (picks the model for you)';
      autoItem.addEventListener('click', () => {
        document.getElementById('provider-menu')?.classList.add('hidden');
        setProvider('auto');
      });
      menu.appendChild(autoItem);
    }
    for (const p of connected) {
      const item = document.createElement('button');
      item.type = 'button';
      item.className = 'provider-menu-item';
      item.textContent = p.label;
      if (p.id === data.active) {
        if (!_autoMode) item.classList.add('active');
        activeProvider = p;
      }
      item.addEventListener('click', () => {
        document.getElementById('provider-menu')?.classList.add('hidden');
        setProvider(p.id);
      });
      menu.appendChild(item);
    }
    // Footer link into the unified Upgrades store
    const add = document.createElement('button');
    add.type = 'button';
    add.className = 'provider-menu-item provider-menu-add';
    add.textContent = '+ Add / manage models…';
    add.addEventListener('click', () => {
      document.getElementById('provider-menu')?.classList.add('hidden');
      openSettingsTab('upgrades');
    });
    menu.appendChild(add);
    if (!activeProvider) activeProvider = connected.find(p => p.id === data.active) || null;
    // Sync the title-bar pill and the sidebar model line
    _updateProviderPill(activeProvider);
    _updateVitalsModelLine(activeProvider);
    if (_autoMode) {
      const pillLabel = document.getElementById('provider-pill-label');
      if (pillLabel) pillLabel.textContent = 'AUTO';
    }
  } catch (e) {
    addLog(`Could not load providers: ${e.message || e}`);
  }
}

// ══ In-chat console ═════════════════════════════════════════
// Lets a buyer run the CLI sign-in / status / install commands right from a chat
// pane: `claude login`, `codex login`, `gemini login`, `install codex`, `/login`,
// or anything prefixed with `!`. The bridge (/console/*) owns the allowlist and
// refuses anything else; it also refuses requests that don't come from this
// machine. Output streams into a console card; while a sign-in command waits for
// input (e.g. "Paste code here if prompted >"), the next thing typed in that
// pane's chat box goes to the command instead of the AI.

// paneKey → { sessionId, card, interactive }
const _consoleActive = new Map();
// Cheap client-side pre-filter. The bridge does the real parsing; anything it
// doesn't recognise comes back `not_command` and (without `!`) goes to the AI.
const _CONSOLE_CANDIDATE =
  /^\s*(!\S|\/(login|logout|status)\s*$|(claude|codex|gemini|agy|antigravity|grok|npm|install)(\s|$))/i;

function _consoleEsc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function _consoleLinkify(text) {
  return _consoleEsc(text).replace(/https?:\/\/[^\s<>"']+/g,
    u => `<a href="${u}" target="_blank" rel="noopener noreferrer">${u}</a>`);
}

function _consoleScroll(winEl, wasPinned) {
  if (wasPinned) winEl.scrollTop = winEl.scrollHeight;
}

// Build an empty console card in a chat window and return its handle.
function _consoleCard(winEl, label) {
  const wasPinned = _isPinnedToBottom(winEl);
  const msg = document.createElement('div');
  msg.className = 'chat-message data console-msg';
  msg.innerHTML = `
    <div class="avatar console-avatar">&gt;_</div>
    <div class="bubble console-card">
      <div class="console-head">
        <span class="console-label">${_consoleEsc(label ? '$ ' + label : 'CONSOLE')}</span>
        <span class="console-state"></span>
        <button type="button" class="console-stop hidden" title="Stop this command">STOP</button>
      </div>
      <pre class="console-out hidden"></pre>
      <div class="console-hint hidden"></div>
      <div class="console-actions hidden"></div>
    </div>`;
  winEl.appendChild(msg);
  _consoleScroll(winEl, wasPinned);
  const card = {
    el: msg, winEl, text: '',
    out: msg.querySelector('.console-out'),
    hint: msg.querySelector('.console-hint'),
    actions: msg.querySelector('.console-actions'),
    state: msg.querySelector('.console-state'),
    stop: msg.querySelector('.console-stop'),
  };
  return card;
}

function _consoleAppend(card, text) {
  if (!text) return;
  const pinned = _isPinnedToBottom(card.winEl);
  card.text = (card.text + text).slice(-100000);
  card.out.classList.remove('hidden');
  card.out.innerHTML = _consoleLinkify(card.text);
  card.out.scrollTop = card.out.scrollHeight;
  _consoleScroll(card.winEl, pinned);
}

function _consoleSetState(card, label, cls) {
  card.state.textContent = label || '';
  card.state.className = `console-state ${cls || ''}`;
}

const _CONSOLE_NAMES = { claude: 'Claude Code', codex: 'Codex', gemini: 'Antigravity CLI', grok: 'Grok Build' };

function _consoleHint(card, html) {
  const pinned = _isPinnedToBottom(card.winEl);
  card.hint.innerHTML = html || '';
  card.hint.classList.toggle('hidden', !html);
  _consoleScroll(card.winEl, pinned);
}

function _consoleButton(card, label, onClick, primary) {
  card.actions.classList.remove('hidden');
  const b = document.createElement('button');
  b.type = 'button';
  b.className = 'console-btn' + (primary ? ' primary' : '');
  b.textContent = label;
  b.addEventListener('click', () => { b.disabled = true; onClick(); });
  const pinned = _isPinnedToBottom(card.winEl);
  card.actions.appendChild(b);
  _consoleScroll(card.winEl, pinned);
  return b;
}

async function _consolePost(endpoint, payload) {
  return fetch(`${API_BASE}/console/${endpoint}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload || {}),
  });
}

// Open an allowlisted command in a real terminal window on this machine.
async function _consoleOpenTerminal(ctx, command) {
  const card = _consoleCard(ctx.winEl, command);
  try {
    const res = await _consolePost('terminal', { command, provider: ctx.provider });
    const j = await res.json();
    _consoleRenderJson(ctx, card, j, command);
  } catch (e) {
    _consoleSetState(card, 'OFFLINE', 'err');
    _consoleHint(card, 'The DATA bridge is not responding.');
  }
}

// Render a non-streaming /console reply (help, refusal, error, terminal opened).
function _consoleRenderJson(ctx, card, j, command) {
  if (j.help && !j.not_command) {
    _consoleSetState(card, 'HELP', 'ok');
    _consoleAppend(card, j.help);
  } else if (j.not_command) {
    _consoleSetState(card, 'NOT ALLOWED', 'err');
    _consoleAppend(card, `"${command}" isn't one of the commands this chat can run.\n\n${j.help || ''}`);
  } else if (j.terminal) {
    _consoleSetState(card, j.ok ? 'TERMINAL OPENED' : 'FAILED', j.ok ? 'ok' : 'err');
    _consoleHint(card, renderMarkdown(j.message || ''));
    if (j.ok && j.family) {
      // The banner/model switcher re-check sign-in state while the buyer works
      // in the terminal window (the banner poll also catches it).
      _startAuthCtaPoll();
      _consoleButton(card, "I'm signed in. Check now", async () => {
        await _consoleRun(ctx, `${j.family} status`);
        loadProviders();
      });
    }
  } else if (j.error) {
    _consoleSetState(card, j.forbidden ? 'LOCAL ONLY' : 'ERROR', 'err');
    _consoleHint(card, renderMarkdown(j.error));
    if (j.can_install && j.family) {
      _consoleButton(card, `Install ${_CONSOLE_NAMES[j.family] || j.family}`, () => _consoleRun(ctx, `install ${j.family}`), true);
    }
  }
}

// Run a command in a pane. Resolves true once the command was handled (the
// output keeps streaming in the background), false if the text should go to
// the AI instead. `explicit` = the buyer typed `!` or clicked a button.
function _consoleEcho(ctx) {
  // Show the typed command as the Captain's bubble, once, and only after we
  // know the console is handling it (so a fall-through to the AI isn't doubled).
  if (ctx.pendingEcho) { ctx.appendUser(ctx.pendingEcho); ctx.pendingEcho = ''; }
}

async function _consoleRun(ctx, text, explicit = true) {
  let res;
  try {
    res = await _consolePost('run', { command: text, provider: ctx.provider, pane_id: ctx.paneId });
  } catch (e) {
    if (!explicit) return false;
    _consoleEcho(ctx);
    const card = _consoleCard(ctx.winEl, text.replace(/^!/, ''));
    _consoleSetState(card, 'OFFLINE', 'err');
    _consoleHint(card, 'The DATA bridge is not responding.');
    return true;
  }
  const ctype = res.headers.get('Content-Type') || '';
  if (!ctype.includes('text/event-stream')) {
    let j = {};
    try { j = await res.json(); } catch (_) {}
    // Not a command, or console unavailable here (e.g. phone via tunnel) →
    // let a plain message fall through to the AI.
    if (!explicit && (j.not_command || j.forbidden)) return false;
    _consoleEcho(ctx);
    const card = _consoleCard(ctx.winEl, text.replace(/^!/, '').trim());
    _consoleRenderJson(ctx, card, j, text.replace(/^!/, '').trim());
    return true;
  }
  _consoleEcho(ctx);
  _consoleStream(ctx, res);   // fire-and-forget; the card updates live
  return true;
}

async function _consoleStream(ctx, res) {
  let card = null;
  let sessionId = '';
  let info = {};
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let exited = null;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const events = buffer.split('\n\n');
      buffer = events.pop();
      for (const evStr of events) {
        if (!evStr.trim() || evStr.startsWith(':')) continue;
        let evType = 'message', evData = '';
        for (const line of evStr.split('\n')) {
          if (line.startsWith('event: ')) evType = line.slice(7).trim();
          else if (line.startsWith('data: ')) evData = line.slice(6);
        }
        let p = {};
        try { p = JSON.parse(evData || '{}'); } catch (_) { continue; }
        if (evType === 'start') {
          info = p;
          sessionId = p.session_id;
          card = _consoleCard(ctx.winEl, p.label);
          _consoleSetState(card, 'RUNNING', 'run');
          card.stop.classList.remove('hidden');
          card.stop.addEventListener('click', () => {
            _consolePost('stop', { session_id: sessionId }).catch(() => {});
          });
          if (p.interactive) {
            _consoleActive.set(ctx.key, { sessionId, card, interactive: true });
            _consoleHint(card,
              p.family === 'claude'
                ? 'Your browser should open to the sign-in page. If it shows a code, paste it into the chat box below and press Enter. It goes to this command, not the AI.'
                : 'Finish signing in in your browser. Anything you type in the chat box below goes to this command until it finishes.');
          }
        } else if (evType === 'out' && card) {
          _consoleAppend(card, p.text);
        } else if (evType === 'exit') {
          exited = p;
        }
      }
      if (exited) { reader.cancel().catch(() => {}); break; }
    }
  } catch (_) { /* connection dropped; fall through to finalize */ }

  if (_consoleActive.get(ctx.key)?.sessionId === sessionId) _consoleActive.delete(ctx.key);
  if (!card) return;
  card.stop.classList.add('hidden');
  if (!exited) {
    _consoleSetState(card, 'DISCONNECTED', 'err');
    _consoleHint(card, 'Lost contact with the command. Run it again if it did not finish.');
    return;
  }
  const fam = exited.family || info.family || '';
  const ok = exited.code === 0;
  if (exited.stopped && !exited.timed_out) _consoleSetState(card, 'STOPPED', 'err');
  else _consoleSetState(card, ok ? 'DONE' : `EXIT ${exited.code}`, ok ? 'ok' : 'err');
  _consoleHint(card, '');

  if (exited.action === 'login' || exited.action === 'status') {
    if (exited.authenticated === true) {
      _consoleHint(card, `✓ <strong>${_consoleEsc(_CONSOLE_NAMES[fam] || fam)}</strong> is signed in. Send your message again and it will answer.`);
      card.el.classList.add('console-success');
    } else if (exited.action === 'login' && !exited.stopped) {
      _consoleHint(card, "Sign-in didn't finish. You can try again, or do it in a terminal window.");
      _consoleButton(card, 'Try again', () => _consoleRun(ctx, `${fam} login`), true);
      _consoleButton(card, 'Open in terminal', () => _consoleOpenTerminal(ctx, `${fam} login`));
    }
    loadProviders();
  } else if (exited.action === 'logout') {
    loadProviders();
  } else if (exited.action === 'install') {
    if (ok) {
      _consoleHint(card, `✓ Installed. Next, sign in:`);
      _consoleButton(card, `Sign in to ${_CONSOLE_NAMES[fam] || fam}`, () => _consoleRun(ctx, `${fam} login`), true);
    } else {
      _consoleHint(card, 'The install did not finish. The output above says why.');
    }
    loadProviders();
  }
}

// Entry point from both send paths. Returns true when the text was consumed by
// the console (command started, or input sent to a waiting command).
async function _consoleIntercept(ctx, text) {
  const active = _consoleActive.get(ctx.key);
  if (active && active.interactive) {
    const r = await _consolePost('input', { session_id: active.sessionId, text })
      .then(r => r.json()).catch(() => ({ ok: false }));
    if (r.ok) {
      _consoleAppend(active.card, '\n› (sent)\n');
      return true;
    }
    _consoleActive.delete(ctx.key);   // command already ended; treat as normal text
  }
  if (!text || text.length > 160 || text.includes('\n') || !_CONSOLE_CANDIDATE.test(text)) return false;
  const explicit = text.trim().startsWith('!');
  ctx.pendingEcho = text;
  return _consoleRun(ctx, text.trim(), explicit);
}

// Sign-in card shown when a chat turn proves the CLI is logged out.
function _renderLoginNeededCard(ctx, info) {
  if (!info || !info.family) return;
  const card = _consoleCard(ctx.winEl, `${info.family} login`);
  _consoleSetState(card, 'SIGN-IN NEEDED', 'warn');
  _consoleHint(card, `<strong>${_consoleEsc(info.name)}</strong> isn't signed in on this computer.`);
  _consoleButton(card, 'Sign in', () => _consoleRun(ctx, `${info.family} login`), true);
  if (!info.terminal_only) {
    _consoleButton(card, 'Open in terminal', () => _consoleOpenTerminal(ctx, `${info.family} login`));
  }
  loadProviders();
}

function _mainConsoleCtx() {
  const mainWs = [..._workspaces.values()].find(w => w.isMain);
  return {
    key: 'main',
    winEl: document.getElementById('chat-window'),
    provider: _realProvider(mainWs?.provider),
    paneId: _paneId('main'),
    appendUser: (t) => { appendMessage('user', t); },
  };
}

function _paneConsoleCtx(wsId) {
  const ws = _workspaces.get(wsId);
  const winEl = document.getElementById(`chat-win-ws${wsId}`);
  return {
    key: `ws${wsId}`,
    winEl,
    provider: _realProvider(ws?.provider),
    paneId: _paneId(`ws${wsId}`),
    appendUser: (t) => { appendMessageToPane(winEl, 'user', t, ws?.crew); },
  };
}

// ══ CLI sign-in call-to-action ══════════════════════════════
// Shown when a CLI (e.g. Claude Code) is installed but NOT signed in, so DATA is
// running on the local Ollama fallback brain. The backend flags this via the
// `needs_auth` payload on /providers. We ALSO consult the live per-provider
// `authenticated` flag so the banner self-clears the instant the buyer signs in
// (via `claude` → /login in their terminal) — no bridge restart required. While
// the banner is up we poll /providers lightly so that flip is picked up promptly.
let _authCtaPollTimer = null;
let _authCtaDismissed = '';   // provider_id the buyer dismissed this session

function _ctaEsc(s) {
  return String(s == null ? '' : s).replace(/[&<>"']/g,
    c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}

function _startAuthCtaPoll() {
  if (_authCtaPollTimer) return;
  _authCtaPollTimer = setInterval(loadProviders, 15000);
}
function _stopAuthCtaPoll() {
  if (_authCtaPollTimer) { clearInterval(_authCtaPollTimer); _authCtaPollTimer = null; }
}

function _renderAuthCta(needsAuth, providers, active) {
  const el = document.getElementById('auth-cta');
  if (!el) return;
  const pid = needsAuth && needsAuth.provider_id;
  // No pending CLI auth, or buyer dismissed it this session → hide + stop polling.
  if (!pid || _authCtaDismissed === pid) {
    el.classList.add('hidden');
    el.innerHTML = '';
    _stopAuthCtaPoll();
    return;
  }
  const name = needsAuth.name || 'Your CLI';
  const cmd = needsAuth.login_cmd || '';
  // Has that CLI just been signed in? (live probe from _list_providers)
  const prov = (providers || []).find(p => p.id === pid);
  const nowAuthed = !!(prov && prov.authenticated);

  if (nowAuthed) {
    _stopAuthCtaPoll();
    // Already switched over → nothing to show.
    if (active === pid) { el.classList.add('hidden'); el.innerHTML = ''; return; }
    el.classList.remove('hidden');
    el.classList.add('ready');
    el.innerHTML =
      `<div class="auth-cta-body">
         <span class="auth-cta-icon">✓</span>
         <span class="auth-cta-text"><strong>${_ctaEsc(name)}</strong> is signed in. Switch DATA's brain from the local fallback?</span>
         <button type="button" class="auth-cta-btn" id="auth-cta-switch">Switch to ${_ctaEsc(name)}</button>
         <button type="button" class="auth-cta-x" id="auth-cta-close" title="Dismiss">✕</button>
       </div>`;
    document.getElementById('auth-cta-switch')?.addEventListener('click', () => { setProvider(pid); });
    document.getElementById('auth-cta-close')?.addEventListener('click', () => {
      _authCtaDismissed = pid; _renderAuthCta({}, providers, active);
    });
    return;
  }

  // Still not signed in → show the sign-in instructions with the exact command.
  el.classList.remove('hidden');
  el.classList.remove('ready');
  const onFallback = needsAuth.on_fallback
    ? ', so DATA is running on the local fallback brain' : '';
  el.innerHTML =
    `<div class="auth-cta-body">
       <span class="auth-cta-icon">◎</span>
       <span class="auth-cta-text"><strong>${_ctaEsc(name)}</strong> is installed but not signed in${onFallback}. Sign in right here, or run the command in a terminal:</span>
       <button type="button" class="auth-cta-btn" id="auth-cta-signin">Sign in here</button>
       ${cmd ? `<code class="auth-cta-cmd" id="auth-cta-cmd" title="Click to copy">${_ctaEsc(cmd)}</code>` : ''}
       <button type="button" class="auth-cta-x" id="auth-cta-close" title="Dismiss until restart">✕</button>
     </div>`;
  document.getElementById('auth-cta-signin')?.addEventListener('click', () => {
    const fam = String(pid).startsWith('codex') ? 'codex'
              : String(pid).startsWith('gemini') ? 'gemini'
              : String(pid).startsWith('grok') ? 'grok' : 'claude';
    _consoleRun(_mainConsoleCtx(), `${fam} login`);
  });
  const cmdEl = document.getElementById('auth-cta-cmd');
  if (cmdEl) cmdEl.addEventListener('click', () => {
    navigator.clipboard?.writeText(cmd)
      .then(() => { cmdEl.classList.add('copied'); setTimeout(() => cmdEl.classList.remove('copied'), 1200); })
      .catch(() => {});
  });
  document.getElementById('auth-cta-close')?.addEventListener('click', () => {
    _authCtaDismissed = pid; _renderAuthCta({}, providers, active);
  });
  _startAuthCtaPoll();
}

async function setProvider(providerId) {
  if (providerId === 'auto') {
    const wasAuto = _autoMode;
    await _setAutoMode(true);
    if (!wasAuto && _autoMode) await _clearGlobalEffortForAuto();
    loadProviders();
    return;
  }
  if (_autoMode) await _setAutoMode(false);
  try {
    const res = await fetch(`${API_BASE}/provider`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider: providerId }),
    });
    const data = await res.json();
    if (data.error) {
      addLog(`Provider switch failed: ${data.error}`);
      if (data.install_hint) addLog(`Install hint: ${data.install_hint}`);
      loadProviders();
      return;
    }
    addLog(`Provider → ${providerId}`);
    // Refresh menu + pill + sidebar from the fresh /providers response
    loadProviders();
  } catch (e) {
    addLog(`Provider switch error: ${e.message || e}`);
  }
}

// ══ AI Connectors ═══════════════════════════════════════════
// Hardware scan → local-model catalog with fit badges → one-click install
// (Ollama pull / CLI connector) → newly-installed models appear in the
// model selector. Active install polls are tracked here.
let _connectorsLoaded = false;
const _installPolls = {};   // model/connector id → interval handle

const _FIT_META = {
  'fits':     { cls: 'green',  label: 'RUNS GREAT' },
  'tight':    { cls: 'yellow', label: 'TIGHT FIT' },
  'cpu':      { cls: 'orange', label: 'CPU / SLOW' },
  'wont-fit': { cls: 'red',    label: "WON'T FIT" },
};

async function loadConnectors(force = false) {
  const btn = document.getElementById('connectors-refresh-btn');
  if (btn) { btn.disabled = true; btn.textContent = 'SCANNING…'; }
  try {
    // Force a fresh hardware read on explicit rescan
    if (force) await fetch(`${API_BASE}/hardware?force=1`).catch(() => {});
    const res  = await fetch(`${API_BASE}/llm/catalog`);
    const data = await res.json();
    _renderHardware(data.hardware);
    _renderRecommendation(data);
    _renderModels(data.models, data.ollama_installed, data.model_refresh);
    _renderConnectors(data.connectors);
    const pill = document.getElementById('connectors-active-pill');
    if (pill) pill.textContent = (_lastKnownActiveProvider || '—').toUpperCase();
    _connectorsLoaded = true;
  } catch (e) {
    addLog(`Connectors load failed: ${e.message || e}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'RESCAN'; }
  }
}

// ── Unified Upgrades store ───────────────────────────────────
// One fetch drives the whole page: hardware + local models + CLI providers
// (reusing the connector renderers) PLUS the new kinds — feature unlocks,
// skills, MCP tools, python packages, knowledge packs. Installing anything
// writes the backend registry so the dashboard uses it going forward.
async function loadUpgrades(force = false) {
  if (window.AdvancedToolsUI) window.AdvancedToolsUI.load(force);
  if (window.SkillLibraryUI) window.SkillLibraryUI.load(force);
  const btn = document.getElementById('connectors-refresh-btn');
  if (btn) { btn.disabled = true; btn.textContent = 'SCANNING…'; }
  try {
    if (force) await fetch(`${API_BASE}/hardware?force=1`).catch(() => {});
    const res  = await fetch(`${API_BASE}/upgrades/catalog`);
    const data = await res.json();
    // Reuse the existing connector renderers for the shared sections
    _renderHardware(data.hardware);
    _renderRecommendation(data);
    _renderModels(data.models, data.ollama_installed, data.model_refresh);
    _renderConnectors(data.connectors);
    const pill = document.getElementById('connectors-active-pill');
    if (pill) pill.textContent = (_lastKnownActiveProvider || '—').toUpperCase();
    // New-kind sections
    const s = data.sections || {};
    _renderFeatures(s.feature || []);
    _renderUpgradeCards('upg-skills',    s.skill     || [], 'skill');
    _renderUpgradeCards('upg-mcp',       s.mcp       || [], 'mcp');
    _renderUpgradeCards('upg-pip',       s.pip       || [], 'pip');
    _renderUpgradeCards('upg-knowledge', s.knowledge || [], 'knowledge');
    _connectorsLoaded = true;
  } catch (e) {
    addLog(`Upgrades load failed: ${e.message || e}`);
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'RESCAN'; }
  }
  // Desktop-takeover arm switch reflects its own live state.
  if (typeof refreshClawd === 'function') refreshClawd();
}

// ── Desktop Takeover (clawdcursor) — arm/disarm ─────────────────────────────
let _clawdBusy = false;
function _paintClawd(st) {
  const card   = document.getElementById('clawd-card');
  const sw      = document.getElementById('clawd-switch');
  const pill    = document.getElementById('clawd-state-pill');
  const label   = document.getElementById('clawd-switch-label');
  const note    = document.getElementById('clawd-card-note');
  if (!card || !sw) return;
  const installed = !!(st && st.installed);
  const armed     = !!(st && st.armed);
  sw.setAttribute('aria-checked', armed ? 'true' : 'false');
  card.classList.toggle('armed', armed);
  card.classList.toggle('unavailable', !installed);
  if (label) label.textContent = armed ? 'ARMED' : 'DISARMED';
  if (pill) {
    pill.textContent = installed ? (armed ? 'ARMED' : 'READY') : 'NOT INSTALLED';
    pill.className = 'pill ' + (installed ? (armed ? 'orange' : 'teal') : 'blue');
  }
  if (note) {
    if (!installed) {
      note.textContent = 'clawdcursor is not installed. Install Node.js, then run  npm install -g clawdcursor  and reopen this panel.';
      note.className = 'clawd-card-note warn';
    } else if (armed) {
      note.textContent = 'ARMED — DATA can now control your mouse and keyboard. Disarm when you are done.';
      note.className = 'clawd-card-note warn';
    } else {
      note.textContent = st && st.version && st.version !== 'unknown' ? `Installed v${st.version} · disarmed.` : 'Installed · disarmed.';
      note.className = 'clawd-card-note';
    }
  }
  sw.disabled = !installed || _clawdBusy;
}
async function refreshClawd() {
  try {
    const res = await fetch(`${API_BASE}/clawdcursor/status`);
    _paintClawd(await res.json());
  } catch (e) { /* panel just shows last state */ }
}
async function toggleClawd() {
  if (_clawdBusy) return;
  const sw = document.getElementById('clawd-switch');
  const want = !(sw && sw.getAttribute('aria-checked') === 'true');
  if (want && !confirm('Arm desktop takeover?\n\nWhen ARMED, DATA can move your mouse, type, and read your screen to finish GUI tasks. Only arm this when you want DATA acting on your desktop. You can disarm any time.')) return;
  _clawdBusy = true;
  if (sw) sw.disabled = true;
  try {
    const res = await fetch(`${API_BASE}/clawdcursor/arm`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ armed: want }),
    });
    const st = await res.json();
    if (st.error) { addLog(`Desktop takeover: ${st.error}`); }
    else { addLog(`Desktop takeover ${st.armed ? 'ARMED' : 'DISARMED'}.`); }
    _clawdBusy = false;
    _paintClawd(st);
  } catch (e) {
    _clawdBusy = false;
    addLog(`Desktop takeover toggle failed: ${e.message || e}`);
    refreshClawd();
  }
}

function _renderFeatures(features) {
  const el = document.getElementById('upg-features');
  if (!el) return;
  if (!features.length) { el.innerHTML = '<div class="briefing-empty">No feature unlocks available.</div>'; return; }
  el.innerHTML = features.map(f => {
    const on = !!f.enabled;
    const toggle = `<button class="data-btn-sm ${on ? 'green' : ''}" onclick="toggleFeature('${f.id}', ${on ? 'false' : 'true'})">${on ? 'ON ✓' : 'ENABLE'}</button>`;
    return `
      <div class="conn-card" id="card-${_cssId(f.id)}">
        <div class="conn-card-main">
          <div class="conn-card-title">${_esc(f.name)} ${on ? '<span class="conn-pill green">ENABLED</span>' : ''}</div>
          <div class="conn-card-blurb">${_esc(f.blurb || '')}</div>
        </div>
        <div class="conn-card-action" id="action-${_cssId(f.id)}">${toggle}</div>
      </div>`;
  }).join('');
}

// Generic card renderer for skill / mcp / pip / knowledge entries.
function _renderUpgradeCards(containerId, items, kind) {
  const el = document.getElementById(containerId);
  if (!el) return;
  if (!items.length) { el.innerHTML = '<div class="briefing-empty">Nothing here yet.</div>'; return; }
  el.innerHTML = items.map(it => {
    const action = it.installed
      ? `<span class="conn-pill green">INSTALLED</span>`
      : `<button class="data-btn-sm orange" id="install-btn-${_cssId(it.id)}" onclick="installUpgrade('${it.id}')">INSTALL</button>`;
    const meta = [it.size, it.package, it.mcp_name].filter(Boolean).map(_esc).join(' · ');
    return `
      <div class="conn-card" id="card-${_cssId(it.id)}">
        <div class="conn-card-main">
          <div class="conn-card-title">${_esc(it.name)}${it.installed ? ' <span class="conn-pill teal">INSTALLED</span>' : ''}</div>
          <div class="conn-card-blurb">${_esc(it.blurb || '')}</div>
          ${meta ? `<div class="conn-card-meta">${meta}</div>` : ''}
        </div>
        <div class="conn-card-action" id="action-${_cssId(it.id)}">${action}</div>
      </div>`;
  }).join('');
}

async function toggleFeature(id, on) {
  try {
    const res = await fetch(`${API_BASE}/upgrades/toggle`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id, on: (on === true || on === 'true') }),
    });
    const j = await res.json();
    if (j.error) { addLog(`Toggle failed: ${j.error}`); return; }
    addLog(`Feature ${id} → ${j.enabled ? 'ON' : 'OFF'}`);
    loadUpgrades();
  } catch (e) { addLog(`Toggle failed: ${e.message || e}`); }
}

async function installUpgrade(id) {
  const actionEl = document.getElementById(`action-${_cssId(id)}`);
  if (actionEl) actionEl.innerHTML = `<span class="conn-progress-txt">installing…</span>`;
  try {
    const res = await fetch(`${API_BASE}/upgrades/install`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id }),
    });
    const job = await res.json();
    if (job.error) { _installFailed(id, job.error); return; }
    if (job.state === 'done') {            // features install instantly
      addLog(`Enabled ${id} ✓`);
      loadUpgrades();
      return;
    }
    addLog(`Installing ${id}…`);
    _pollInstall(job.id, id, false);       // reuse the connector poller
  } catch (e) { _installFailed(id, e.message || e); }
}

function _renderHardware(hw) {
  const el = document.getElementById('conn-hw-grid');
  if (!el || !hw) return;
  const cells = [
    ['CPU',  hw.cpu || '—'],
    ['CORES', (hw.cpu_cores != null ? `${hw.cpu_cores}c` : '—') + (hw.cpu_threads != null ? ` / ${hw.cpu_threads}t` : '')],
    ['RAM',  hw.ram_total_gb ? `${hw.ram_total_gb} GB` : '—'],
    ['FREE RAM', hw.ram_available_gb ? `${hw.ram_available_gb} GB` : '—'],
    ['GPU',  hw.has_gpu ? (hw.gpu_name || 'GPU') : 'None detected'],
    ['VRAM', hw.has_gpu ? `${hw.vram_total_gb} GB` : '—'],
    ['OS',   `${hw.os || ''} ${hw.os_release || ''}`.trim() || '—'],
    ['OLLAMA', hw.ollama_installed ? 'Installed ✓' : 'Not installed'],
  ];
  el.innerHTML = cells.map(([k, v]) =>
    `<div class="conn-hw-cell"><div class="conn-hw-k">${k}</div><div class="conn-hw-v">${_esc(String(v))}</div></div>`
  ).join('');
}

function _renderRecommendation(data) {
  const sec  = document.getElementById('conn-rec-section');
  const card = document.getElementById('conn-rec-card');
  if (!sec || !card) return;
  const rec = data.models.find(m => m.recommended);
  if (!rec) { sec.style.display = 'none'; return; }
  sec.style.display = '';
  const action = rec.installed
    ? `<button class="data-btn-sm green" onclick="useModel('${rec.provider_id}')">USE NOW</button>`
    : `<button class="data-btn-sm orange" id="install-btn-${_cssId(rec.model)}" onclick="installModel('${rec.model}')">INSTALL</button>`;
  card.innerHTML = `
    <div class="conn-card conn-card-rec">
      <div class="conn-card-main">
        <div class="conn-card-title">★ ${_esc(rec.label)} <span class="conn-pill ${_FIT_META[rec.fit]?.cls||'blue'}">${_FIT_META[rec.fit]?.label||rec.fit}</span></div>
        <div class="conn-card-blurb">${_esc(rec.blurb)} — best fit for your ${data.hardware.has_gpu ? `${data.hardware.vram_total_gb} GB GPU` : 'CPU'}.</div>
        <div class="conn-card-meta">${rec.params} · ${rec.size_gb} GB download</div>
      </div>
      <div class="conn-card-action" id="action-${_cssId(rec.model)}">${action}</div>
    </div>`;
}

// What a catalog model is best at, for the card's meta line.
const _MODEL_USE_LABEL = { code: 'coding', reason: 'reasoning', vision: 'images', chat: 'general' };

// "checked 9:41 AM" style stamp from a unix time (seconds); '' when unknown.
function _checkedStamp(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000);
  const sameDay = d.toDateString() === new Date().toDateString();
  return 'checked ' + (sameDay
    ? d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
    : d.toLocaleDateString([], { month: 'short', day: 'numeric' }));
}

function _renderModels(models, ollamaInstalled, refresh) {
  const el = document.getElementById('conn-models');
  if (!el) return;
  let head = '';
  const cat = (refresh && refresh.catalog) || {};
  if (cat.updated) {
    const src = cat.source === 'remote' ? 'downloaded fresh from GitHub'
              : cat.source === 'cache' ? 'last download from GitHub' : 'built into this version';
    head += `<div class="conn-card-meta" style="margin-bottom:8px">Model list updated ${_esc(cat.updated)} (${src}). DATA checks for a newer list every time it starts.</div>`;
  }
  if (!ollamaInstalled) {
    head += `<div class="conn-warn">Ollama (the free local-model runtime) is not installed yet — but you do not need to install it by hand.
      Click <b>INSTALL</b> on any model below and DATA sets up Ollama automatically, then downloads the model and connects it.
      <a href="https://ollama.com" target="_blank" rel="noopener">Learn more</a></div>`;
  }
  el.innerHTML = head + models.map(m => {
    const fit = _FIT_META[m.fit] || { cls: 'blue', label: m.fit };
    let action;
    if (m.installed) {
      action = `<button class="data-btn-sm green" onclick="useModel('${m.provider_id}')">USE</button>`;
    } else if (m.fit === 'wont-fit') {
      action = `<button class="data-btn-sm" disabled title="Exceeds this machine's memory">TOO BIG</button>`;
    } else {
      // The backend installs the Ollama runtime automatically on first pull, so
      // this button is always live — even when Ollama is not yet on the machine.
      const tip = ollamaInstalled
        ? 'Download and run this model locally'
        : 'Installs the Ollama runtime automatically, then downloads this model';
      action = `<button class="data-btn-sm orange" id="install-btn-${_cssId(m.model)}" onclick="installModel('${m.model}')" title="${tip}">INSTALL</button>`;
    }
    return `
      <div class="conn-card" id="card-${_cssId(m.model)}">
        <div class="conn-card-main">
          <div class="conn-card-title">${_esc(m.label)}
            <span class="conn-pill ${fit.cls}">${fit.label}</span>
            ${m.installed ? '<span class="conn-pill teal">INSTALLED</span>' : ''}
          </div>
          <div class="conn-card-blurb">${_esc(m.blurb)}</div>
          <div class="conn-card-meta">${_esc(m.params)} · ${_esc(m.size_gb)} GB · ${_MODEL_USE_LABEL[m.use] || 'general'}</div>
        </div>
        <div class="conn-card-action" id="action-${_cssId(m.model)}">${action}</div>
      </div>`;
  }).join('');
}

function _renderConnectors(connectors) {
  const el = document.getElementById('conn-connectors');
  if (!el) return;
  el.innerHTML = (connectors || []).map(c => {
    let action;
    if (c.available) {
      action = `<span class="conn-pill green">CONNECTED</span>`;
    } else if (c.install_cmd) {
      action = `<button class="data-btn-sm orange" id="install-btn-${_cssId(c.id)}" onclick="installConnector('${c.id}', '${_esc(c.install_cmd)}')">INSTALL</button>`;
    } else {
      action = `<a class="data-btn-sm blue" href="${c.install_url}" target="_blank" rel="noopener" style="text-decoration:none">GET IT</a>`;
    }
    return `
      <div class="conn-card" id="card-${_cssId(c.id)}">
        <div class="conn-card-main">
          <div class="conn-card-title">${_esc(c.name)}</div>
          <div class="conn-card-blurb">${_esc(c.blurb)}</div>
          <div class="conn-card-meta">${_esc(c.models)}${c.available && c.checked ? ` · ${_checkedStamp(c.checked)}` : ''}${c.available ? '' : ` · after install: <code>${_esc(c.login_cmd)}</code>`}</div>
        </div>
        <div class="conn-card-action" id="action-${_cssId(c.id)}">${action}</div>
      </div>`;
  }).join('');
}

async function installModel(model) {
  const actionEl = document.getElementById(`action-${_cssId(model)}`);
  if (actionEl) actionEl.innerHTML = `<div class="conn-progress"><div class="conn-progress-bar" id="bar-${_cssId(model)}"></div><span class="conn-progress-txt" id="txt-${_cssId(model)}">starting…</span></div>`;
  try {
    const res = await fetch(`${API_BASE}/llm/install`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ kind: 'ollama', target: model }),
    });
    const job = await res.json();
    if (job.error) { _installFailed(model, job.error); return; }
    addLog(`Pulling local model ${model}…`);
    _pollInstall(job.id, model, true);
  } catch (e) { _installFailed(model, e.message || e); }
}

async function installConnector(id, cmd) {
  const actionEl = document.getElementById(`action-${_cssId(id)}`);
  if (actionEl) actionEl.innerHTML = `<span class="conn-progress-txt">installing…</span>`;
  try {
    const res = await fetch(`${API_BASE}/llm/install`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ kind: 'cli', target: cmd }),
    });
    const job = await res.json();
    if (job.error) { _installFailed(id, job.error); return; }
    addLog(`Installing connector ${id}…`);
    _pollInstall(job.id, id, false);
  } catch (e) { _installFailed(id, e.message || e); }
}

function _pollInstall(jobId, key, isModel) {
  if (_installPolls[key]) clearInterval(_installPolls[key]);
  _installPolls[key] = setInterval(async () => {
    try {
      const res = await fetch(`${API_BASE}/llm/install_status?job=${jobId}`);
      const j = await res.json();
      if (j.error) return;
      if (isModel) {
        const bar = document.getElementById(`bar-${_cssId(key)}`);
        const txt = document.getElementById(`txt-${_cssId(key)}`);
        if (bar) bar.style.width = `${j.pct || 0}%`;
        if (txt) txt.textContent = `${j.status_text || ''} ${j.pct ? Math.round(j.pct) + '%' : ''}`.trim();
      }
      if (j.state === 'done') {
        clearInterval(_installPolls[key]); delete _installPolls[key];
        addLog(`Installed ${key} ✓`);
        loadProviders();              // refresh the selector with the new model
        // Repaint the store — loadUpgrades is the superset (also renders the
        // skills/tools/pip/knowledge sections); fall back to loadConnectors.
        if (typeof loadUpgrades === 'function') loadUpgrades();
        else loadConnectors();
      } else if (j.state === 'error') {
        clearInterval(_installPolls[key]); delete _installPolls[key];
        _installFailed(key, j.error || 'install failed');
      }
    } catch (_) { /* transient — keep polling */ }
  }, 1200);
}

function _installFailed(key, msg) {
  addLog(`Install failed (${key}): ${msg}`);
  const actionEl = document.getElementById(`action-${_cssId(key)}`);
  if (actionEl) actionEl.innerHTML = `<span class="conn-pill red" title="${_esc(String(msg))}">FAILED</span>`;
}

async function useModel(providerId) {
  await setProvider(providerId);
  addLog(`Active model → ${providerId}`);
  const pill = document.getElementById('connectors-active-pill');
  if (pill) pill.textContent = providerId.toUpperCase();
  if (typeof loadUpgrades === 'function') loadUpgrades();
  else loadConnectors();
}

// CSS-safe id from a model name (qwen2.5:3b → qwen2-5_3b)
function _cssId(s) { return String(s).replace(/[^a-zA-Z0-9]/g, '_'); }
function _esc(s) {
  return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;')
                  .replace(/>/g, '&gt;').replace(/"/g, '&quot;')
                  .replace(/'/g, '&#39;');
}

// ── Vitals ────────────────────────────────────────────────
async function fetchVitals() {
  // Null-safe setter — the right-rail SYSTEM VITALS widget (vitals-turns,
  // vitals-memory, skill-pct, vitals-status) was removed, so these IDs may
  // no longer exist. Left-sidebar vitals-uptime is still present.
  const setTxt = (id, val) => { const el = document.getElementById(id); if (el) el.textContent = val; };
  try {
    const res  = await fetch(`${API_BASE}/vitals`);
    const v    = await res.json();

    // Right panel (removed widget — guarded)
    setTxt('vitals-turns',  v.turns);
    setTxt('vitals-memory', v.memory_kb);
    setTxt('skill-pct',     `${v.api_tools}+${v.claude_skills}`);
    setTxt('vitals-status', 'ONLINE');
    document.getElementById('reboot-btn')?.classList.remove('reboot-attention');

    // (Left sidebar HISTORY/MEMORY bars were replaced by SYSTEM HEALTH —
    // live-updated from /vitals_fast SSE in subscribeShipsHealth(). The
    // memory_kb / history_pct fields are still surfaced in the CONTEXT
    // BUDGET panel via fetchMemoryStats below.)
    document.getElementById('vitals-uptime').textContent = v.uptime;
    // Keep the provider pill / per-pane dropdowns synced from the bridge state
    loadProviders();
  } catch (e) {
    setTxt('vitals-status', 'OFFLINE');
    // Surface the recovery path: pulse the REBOOT button so the user knows how
    // to bring the bridge back without closing the dashboard.
    if (!_rebooting) document.getElementById('reboot-btn')?.classList.add('reboot-attention');
  }
  fetchMemoryStats();  // independent endpoint, separate try/catch
}

// ══ System Health ══════════════════════════════════════════════
// Subscribes to /vitals_fast SSE (every 500ms) and updates the
// sidebar widget + (if open) the fullscreen MSD modal readouts.
// Auto-reconnects on disconnect.
let _shipsHealthSSE   = null;
let _shipsModalOpen   = false;
let _lastShipsHealth  = null;

// Threshold reasons (CPU/GPU temp, disk, battery) arrive from the bridge ONLY
// on the rising-edge tick a metric crosses critical, so they are persisted here
// for the duration of the alert and cleared when the condition clears. Powers
// the activity-log line that explains WHY the ship went to CONDITION RED.
let _alertReasonStore = [];

// Build the human-readable list of reasons the ship is at CONDITION RED right
// now. Combines the persisted threshold reasons with the conditions derivable
// on every tick — mirrors the backend `shields_down || worst < 60` rule in
// build_ships_health().
function _composeAlertReasons(h) {
  const reasons = [];
  if (h.shields_down) reasons.push('Shields down, system memory (RAM) at full capacity.');
  if (typeof h.hull === 'number' && h.hull < 60) reasons.push(`Recent tools: only ${Math.round(h.hull)}% succeeded.`);
  if (typeof h.sif  === 'number' && h.sif  < 60) reasons.push(`Storage low (${h.disk_free_gb} GB free).`);
  if (typeof h.damp === 'number' && h.damp < 60) reasons.push('System sampling is delayed under load.');
  for (const r of _alertReasonStore) if (!reasons.includes(r)) reasons.push(r);
  return reasons;
}

/* Hardware readouts. Kept identical in both dashboard distributions. */
// Opt-in local preview: only hardware telemetry uses the running local server.
const _vitalsPreview = document.body.hasAttribute('data-marketplace-preview') &&
  ['localhost', '127.0.0.1'].includes(location.hostname) &&
  new URLSearchParams(location.search).get('vitals') === '1';
document.body.classList.toggle('vitals-preview', _vitalsPreview);
const HEALTH_API_BASE = _vitalsPreview ? 'http://127.0.0.1:7777' : API_BASE;

function describeHealthReadouts(h = {}, response = { state: 'waiting' }, batteryFull = 100) {
  const number = value => typeof value === 'number' && Number.isFinite(value);
  const percent = value => number(value) && value >= 0 && value <= 100;
  const missing = help => ({ value: 'N/A', percent: null, severity: 'unknown', help });
  const metrics = {
    memory: missing('RAM is the working memory available for apps on the computer running the dashboard. No memory reading is available.'),
    battery: missing('Battery charge on the computer running the dashboard. No battery sensor is available; this is normal on a desktop.'),
    disk: missing('Free storage on the drive containing the dashboard. No storage reading is available.'),
    response: missing('Time for this browser to get a reply from the dashboard server. Waiting for the first response check.'),
  };
  if (percent(h.ram) && number(h.ram_total_gb) && h.ram_total_gb > 0) {
    const freePct = 100 - h.ram;
    const free = h.ram_total_gb * freePct / 100;
    metrics.memory = {
      value: `${free.toFixed(1)} GB`, percent: freePct,
      severity: freePct < 3 ? 'critical' : freePct < 10 ? 'warning' : 'good',
      help: `${free.toFixed(1)} GB of ${h.ram_total_gb.toFixed(1)} GB of RAM available for apps on the computer running the dashboard. The bar shows available working memory. Below 10% free warns; below 3% is critical. Close unused apps if low.`,
    };
  }
  if (percent(h.disk_used_pct) && number(h.disk_total_gb) && h.disk_total_gb > 0 &&
      number(h.disk_free_gb) && h.disk_free_gb >= 0 && h.disk_free_gb <= h.disk_total_gb) {
    const freePct = 100 - h.disk_used_pct;
    metrics.disk = {
      value: `${h.disk_free_gb.toFixed(1)} GB`, percent: freePct,
      severity: freePct < 8 ? 'critical' : freePct < 20 ? 'warning' : 'good',
      help: `${h.disk_free_gb.toFixed(1)} GB free of ${h.disk_total_gb.toFixed(1)} GB on the drive containing the dashboard. The bar shows actual free space. Below 20% free warns; below 8% is critical. Free space before large downloads or installs.`,
    };
  }
  if (percent(h.battery_pct)) {
    const reserve = Math.min(100, h.battery_pct / batteryFull * 100);
    const power = h.battery_plugged === true ? 'Connected to power.'
      : h.battery_plugged === false ? 'Running on battery.' : 'Power connection unknown.';
    metrics.battery = {
      value: `${Math.round(reserve)}%`, percent: reserve,
      severity: h.battery_plugged !== false ? 'good'
        : h.battery_pct <= 7 ? 'critical' : h.battery_pct <= 20 ? 'warning' : 'good',
      help: `${Math.round(h.battery_pct)}% actual battery charge on the computer running the dashboard. ${power} ` +
        (batteryFull < 100 ? `The reserve bar reaches 100% at ${batteryFull}% charge to match the charging limit. ` : 'The bar shows actual charge. ') +
        'Low-charge warnings apply when unplugged. No battery time estimate is assumed.',
    };
  }
  if (response.state === 'ready' && number(response.ms) && response.ms >= 0) {
    metrics.response = {
      value: response.ms < 1 ? '<1 ms' : `${Math.round(response.ms)} ms`,
      percent: Math.min(100, response.ms / 10),
      severity: response.ms >= 1000 ? 'critical' : response.ms >= 250 ? 'warning' : 'good',
      help: `Time to get a reply from the dashboard server, checked about every 5 seconds. Includes network delay on remote connections. Lower is better; the bar fills at 1,000 ms. Amber starts at 250 ms, red at 1,000 ms. This measures dashboard connectivity.`,
    };
  } else if (response.state === 'offline') {
    metrics.response = {
      value: 'NO REPLY', percent: null, severity: 'critical',
      help: 'The dashboard server did not return a successful health check. Check that it is running and your connection is available. Retrying automatically.',
    };
  } else if (response.state === 'timeout') {
    metrics.response = {
      value: 'TIMEOUT', percent: null, severity: 'warning',
      help: 'The response check took more than 4 seconds. A busy browser or slow connection can delay this check even while live readings are arriving. Retrying automatically.',
    };
  } else if (response.state === 'waiting') {
    metrics.response.value = 'WAIT';
  }
  return metrics;
}

const HealthReadouts = (() => {
  const group = document.querySelector('[data-health-readouts]');
  if (!group) return { update() {}, disconnect() {}, start() {} };
  const rows = Array.from(group.querySelectorAll('[data-health-metric]'));
  const batteryFull = Number(group.dataset.batteryFull) || 100;
  let snapshot = null, receivedAt = 0, disconnected = false, started = false;
  let response = { state: 'waiting' }, metrics = {}, activeRow = null, closeTimer;
  const tip = document.createElement('div');
  tip.id = 'health-readout-tooltip';
  tip.className = 'health-readout-tooltip';
  tip.setAttribute('role', 'tooltip');
  tip.hidden = true;
  document.body.appendChild(tip);

  function hideTip() {
    clearTimeout(closeTimer);
    if (activeRow) activeRow.removeAttribute('aria-describedby');
    activeRow = null;
    tip.hidden = true;
  }
  function showTip(row, refresh = false) {
    if (!refresh) clearTimeout(closeTimer);
    if (activeRow && activeRow !== row) activeRow.removeAttribute('aria-describedby');
    activeRow = row;
    row.setAttribute('aria-describedby', tip.id);
    tip.textContent = metrics[row.dataset.healthMetric]?.help || '';
    tip.hidden = false;
    const rect = row.getBoundingClientRect();
    const width = tip.offsetWidth, height = tip.offsetHeight;
    let left = rect.right + 12;
    if (left + width > innerWidth - 10) left = rect.left - width - 12;
    tip.style.left = `${Math.max(10, Math.min(left, innerWidth - width - 10))}px`;
    tip.style.top = `${Math.max(10, Math.min(rect.top, innerHeight - height - 10))}px`;
  }
  function scheduleHide() {
    clearTimeout(closeTimer);
    closeTimer = setTimeout(() => {
      if (document.activeElement !== activeRow) hideTip();
    }, 150);
  }
  for (const row of rows) {
    row.addEventListener('mouseenter', () => showTip(row));
    row.addEventListener('mouseleave', scheduleHide);
    row.addEventListener('focus', () => showTip(row));
    row.addEventListener('blur', hideTip);
    row.addEventListener('click', () => showTip(row));
  }
  tip.addEventListener('mouseenter', () => clearTimeout(closeTimer));
  tip.addEventListener('mouseleave', scheduleHide);
  document.addEventListener('pointerdown', event => {
    if (!group.contains(event.target) && !tip.contains(event.target)) hideTip();
  });
  document.addEventListener('keydown', event => { if (event.key === 'Escape') hideTip(); });
  document.addEventListener('scroll', hideTip, true);
  window.addEventListener('resize', hideTip);

  function render() {
    metrics = describeHealthReadouts(snapshot || {}, response, batteryFull);
    const stale = disconnected || (snapshot && performance.now() - receivedAt > 8000);
    for (const row of rows) {
      const key = row.dataset.healthMetric;
      let metric = metrics[key];
      if (key !== 'response' && (!snapshot || stale)) {
        metric = { ...metric, value: stale ? 'STALE' : 'WAIT', percent: null, severity: 'unknown',
          help: `${stale ? 'Live readings are disconnected or more than 8 seconds old. Reconnecting automatically. Last reading details: ' : 'Waiting for live readings from the dashboard server. '}${metric.help}` };
        metrics[key] = metric;
      }
      row.hidden = key === 'battery' && snapshot?.battery_pct === null;
      if (row.hidden && activeRow === row) hideTip();
      row.dataset.severity = metric.severity;
      row.querySelector('.health-readout-value').textContent = metric.value;
      row.querySelector('.health-readout-fill').style.width = `${metric.percent ?? 0}%`;
      row.setAttribute('aria-label', `${row.querySelector('.health-readout-label').textContent}: ${metric.value}. Show explanation.`);
    }
    if (activeRow) showTip(activeRow, true);
  }
  async function probe() {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 4000);
    const began = performance.now();
    try {
      const result = await fetch(`${HEALTH_API_BASE}/health`, { cache: 'no-store', signal: controller.signal });
      if (!result.ok || (await result.json()).status !== 'online') throw new Error('Unavailable');
      response = { state: 'ready', ms: performance.now() - began };
    } catch (_) {
      response = { state: controller.signal.aborted ? 'timeout' : 'offline' };
    } finally {
      clearTimeout(timeout);
      render();
      setTimeout(probe, 5000);
    }
  }
  render();
  return {
    update(h) { snapshot = h; receivedAt = performance.now(); disconnected = false; render(); },
    disconnect() { disconnected = true; render(); },
    start() {
      if (started) return;
      started = true;
      probe();
      setInterval(render, 1000);
    },
  };
})();

// End hardware readouts.

// ── Sparkline ring buffers ─────────────────────────────────────
// Each metric keeps the last SPARK_LEN samples. Buffers fill regardless
// of whether the modal is open so opening it shows instant history.
const SPARK_LEN = 120;                    // 60s of history at 2Hz SSE
const _sparkBufs = {
  cpu: [], ram: [], gpu: [], net: [], tps: [], battery: [],
};
// Highest CPU temperature seen this page-session — surfaced in the Engine
// Nacelle card as the PEAK reading. Resets on reload.
let _cpuTempPeak = 0;
function _pushSpark(key, val) {
  const buf = _sparkBufs[key];
  if (!buf) return;
  buf.push(val);
  if (buf.length > SPARK_LEN) buf.shift();
}
function _drawSpark(svg, buf, max) {
  if (!svg || !buf || buf.length < 2) return;
  const poly = svg.querySelector('polyline');
  if (!poly) return;
  const W = 120, H = 24;
  const m = Math.max(max || 1, ...buf, 0.0001);
  const dx = W / (SPARK_LEN - 1);
  const offset = SPARK_LEN - buf.length;
  const ptArr = buf.map((v, i) => {
    const x = (i + offset) * dx;
    const y = H - (Math.max(0, v) / m) * (H - 2) - 1;
    return `${x.toFixed(1)},${y.toFixed(1)}`;
  });
  poly.setAttribute('points', ptArr.join(' '));

  // Area-fill polygon underneath the line — created lazily, then updated.
  // Sits visually behind the polyline so the bright stroke reads on top.
  let area = svg.querySelector('polygon.area');
  if (!area) {
    area = document.createElementNS('http://www.w3.org/2000/svg', 'polygon');
    area.setAttribute('class', 'area');
    svg.insertBefore(area, poly);
  }
  const firstX = (offset) * dx;
  const lastX  = (SPARK_LEN - 1) * dx;
  area.setAttribute('points', `${firstX.toFixed(1)},${H} ${ptArr.join(' ')} ${lastX.toFixed(1)},${H}`);
}
function _fmtBytes(bps) {
  if (bps < 1024)        return `${bps} B/s`;
  if (bps < 1024 * 1024) return `${(bps / 1024).toFixed(1)} KB/s`;
  return `${(bps / (1024 * 1024)).toFixed(2)} MB/s`;
}
function _setValSev(el, pct, warn, crit) {
  if (!el) return;
  el.classList.remove('warn', 'crit');
  if      (pct >= crit) el.classList.add('crit');
  else if (pct >= warn) el.classList.add('warn');
}

// Actual battery charge; unavailable on computers without a battery sensor.
const BATTERY_FULL_PCT = 100;
function _batteryShield(batteryPct) {
  if (typeof batteryPct !== 'number') return null;
  return Math.min(100, Math.max(0, Math.round(batteryPct / BATTERY_FULL_PCT * 100)));
}

function _applyShipsHealth(h, live = true) {
  _lastShipsHealth = h;
  if (live) HealthReadouts.update(h);

  // ── Sidebar widget (impulse + engine values, hardware readouts, alert dot) ──
  const engineEl = document.getElementById('engine-value');
  if (engineEl) engineEl.textContent = Math.round(h.engine ?? 0);
  const impEl = document.getElementById('impulse-value');
  if (impEl) impEl.textContent = `${Math.round(h.impulse ?? 0)}%`;

  const dot    = document.getElementById('alert-dot');
  const widget = document.getElementById('ships-health-widget');
  if (dot) {
    dot.classList.remove('green', 'yellow', 'red');
    dot.classList.add(h.alert);
  }
  if (widget) {
    widget.classList.remove('alert-green', 'alert-yellow', 'alert-red');
    widget.classList.add(`alert-${h.alert}`);
  }
  // Shields down (RAM maxed) — collapses the shield ring around the ship.
  document.body.classList.toggle('shields-down', !!h.shields_down);

  // ── Condition-RED cause reporting (activity log, right-hand column) ─────
  // The alert dot and the MSD pill say THAT the ship went red; the activity
  // log says WHY. Three distinct events get logged:
  //   • rising edge — one summary line naming every active trigger
  //   • escalation  — a new metric crosses critical while already red
  //   • all clear   — the condition drops back out of red
  // The bridge sends alert_reasons[] only on the tick a metric crosses its
  // critical threshold, so they are persisted in _alertReasonStore for the
  // life of the alert.
  const _nowRed       = (h.alert === 'red');
  const _wasRed       = !!window._prevConditionRed;
  const _newReasons   = Array.isArray(h.alert_reasons) ? h.alert_reasons : [];
  const _freshReasons = _newReasons.filter(r => !_alertReasonStore.includes(r));
  for (const r of _freshReasons) _alertReasonStore.push(r);

  if (_nowRed && !_wasRed) {
    // Rising edge — compose the cause list AFTER the store is updated so this
    // tick's threshold crossings are included in the single summary line.
    const _rs  = _composeAlertReasons(h);
    const _why = _rs.length ? _rs.join(' ') : 'Cause unspecified.';
    addLog(`🚨 CONDITION RED. Triggered by: ${_why}`);
  } else if (_nowRed) {
    // Already red and something ELSE just went critical — log the escalation.
    for (const r of _freshReasons) addLog(`🚨 CRITICAL: ${r}`);
  } else if (_wasRed) {
    addLog('🟢 Condition red cleared. All systems nominal.');
  }
  if (!_nowRed) _alertReasonStore = [];
  window._prevConditionRed = _nowRed;

  // ── Sparkline buffers — always push so opening the modal shows history ──
  _pushSpark('cpu', h.cpu);
  _pushSpark('ram', h.ram);
  // 'gpu' buffer now stores engine_load% — feeds the Engine Nacelle sparkline.
  _pushSpark('gpu', (typeof h.engine_load === 'number') ? h.engine_load : 0);
  _pushSpark('net', Math.max(h.net_in_bps || 0, h.net_out_bps || 0));
  _pushSpark('tps', h.tps);
  // Battery charge as reported by the system.
  const _shieldPct = _batteryShield(h.battery_pct);
  _pushSpark('battery', _shieldPct == null ? 0 : _shieldPct);

  // ── MSD modal (only update DOM when visible) ──
  if (_shipsModalOpen) {
    const set = (id, val) => { const e = document.getElementById(id); if (e) e.textContent = val; };

    // Speed gauges (bottom-center): Impulse (CPU %) + Engine (GPU/tok 0.0–9.9)
    set('msd-engine',    Math.round(h.engine ?? 0));
    set('msd-impulse', `${Math.round(h.impulse ?? 0)}%`);

    // CPU + temp (CPU temp is null on Windows without a hardware sensor app running)
    set('msd-cpu', `${h.cpu}%`);
    _setValSev(document.getElementById('msd-cpu'), h.cpu, 70, 90);
    set('msd-cpu-temp', h.cpu_temp_c != null ? `TEMP ${Math.round(h.cpu_temp_c)}°C` : 'TEMP —');

    // RAM (used GB / total GB + % below)
    set('msd-ram',    `${h.ram_used_gb} / ${h.ram_total_gb} GB`);
    set('msd-ram-pct', `${h.ram}%`);
    _setValSev(document.getElementById('msd-ram'), h.ram, 80, 92);

    // Engine Nacelle — synthetic "engine load" 0-100%. Blends CPU load,
    // RAM pressure, in-flight LLM streams, and token velocity. Replaces
    // the GPU reading (always 0 here — no NVIDIA card).
    const eload = (typeof h.engine_load === 'number') ? h.engine_load : 0;
    if (eload > _cpuTempPeak) _cpuTempPeak = eload;     // reusing the peak slot
    set('msd-gpu', `${Math.round(eload)}%`);
    set('msd-vram', `CPU ${Math.round(h.cpu ?? 0)}% · STREAMS ${h.llm_inflight ?? 0}`);
    set('msd-gpu-temp', `PEAK ${Math.round(_cpuTempPeak)}%`);
    _setValSev(document.getElementById('msd-gpu'), eload, 70, 90);

    // Network
    set('msd-net', `↓ ${_fmtBytes(h.net_in_bps)}   ↑ ${_fmtBytes(h.net_out_bps)}`);

    // Shield strength — laptop battery scaled to a 0-100% shield reading
    const shieldEl = document.getElementById('msd-shield-batt');
    if (shieldEl) {
      shieldEl.textContent = _shieldPct == null ? 'N/A' : `${_shieldPct}%`;
      shieldEl.classList.remove('warn', 'crit');
      if      (_shieldPct != null && _shieldPct <= 25) shieldEl.classList.add('crit');
      else if (_shieldPct != null && _shieldPct <= 50) shieldEl.classList.add('warn');
    }
    set('msd-batt-state', h.battery_pct == null
      ? 'NO BATTERY SENSOR'
      : `${Math.round(h.battery_pct)}% CELL · ${h.battery_plugged ? 'CHARGING' : 'ON BATTERY'}`);

    // Disk
    set('msd-disk',     `${h.disk_free_gb} GB free`);
    set('msd-disk-pct', `${h.disk_used_pct}% used of ${h.disk_total_gb} GB`);
    _setValSev(document.getElementById('msd-disk'), h.disk_used_pct, 80, 92);

    // Subsystem pills — tunnel status from fast-vitals
    const tunnelPill = document.getElementById('msd-sub-tunnel');
    if (tunnelPill) {
      tunnelPill.textContent = h.tunnel ? 'TUNNEL ●' : 'TUNNEL ✗';
      tunnelPill.classList.toggle('ok',  !!h.tunnel);
      tunnelPill.classList.toggle('warn', !h.tunnel);
    }

    // Alert pill (top bar)
    const pill = document.getElementById('msd-alert-pill');
    if (pill) {
      pill.classList.remove('yellow', 'red');
      if (h.alert === 'yellow') pill.classList.add('yellow');
      if (h.alert === 'red')    pill.classList.add('red');
      pill.textContent = `CONDITION ${h.alert.toUpperCase()}`;
    }

    // Sparklines — % metrics max=100, network auto-scales, tps autoscales
    _drawSpark(document.querySelector('[data-spark="cpu"]'), _sparkBufs.cpu, 100);
    _drawSpark(document.querySelector('[data-spark="ram"]'), _sparkBufs.ram, 100);
    _drawSpark(document.querySelector('[data-spark="gpu"]'), _sparkBufs.gpu, 100);
    _drawSpark(document.querySelector('[data-spark="net"]'), _sparkBufs.net);
    _drawSpark(document.querySelector('[data-spark="battery"]'), _sparkBufs.battery, 100);
  }
}

// ── MSD heavy-poll: LLM info, memory, recent tools, subsystems ──
let _msdPollTimer = null;
function _startMsdPoll() {
  _refreshMsd();   // immediate paint
  _msdPollTimer = setInterval(_refreshMsd, 2000);
}
function _stopMsdPoll() {
  if (_msdPollTimer) { clearInterval(_msdPollTimer); _msdPollTimer = null; }
}
function _fmtUptime(s) {
  if (s < 60)   return `${s}s`;
  if (s < 3600) return `${Math.floor(s/60)}m`;
  const h = Math.floor(s/3600), m = Math.floor((s%3600)/60);
  return `${h}h ${m}m`;
}
function _fmtAgo(s) {
  if (s < 5)    return 'just now';
  if (s < 60)   return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s/60)}m ago`;
  return `${Math.floor(s/3600)}h ago`;
}
async function _refreshMsd() {
  try {
    const r = await fetch(`${API_BASE}/msd`);
    if (!r.ok) return;
    const d = await r.json();
    const set = (id, val) => { const e = document.getElementById(id); if (e) e.textContent = val; };

    // Top bar
    const sd = new Date();
    const day = String(Math.floor((sd - new Date(sd.getFullYear(), 0, 0)) / 86400000)).padStart(3, '0');
    set('msd-stardate', `${sd.getFullYear()}.${day}`);
    set('msd-uptime',   _fmtUptime(d.uptime_secs || 0));
    set('msd-last-cmd', _fmtAgo(d.last_user_activity_secs || 0));
    set('msd-llm-summary', `${d.llm.provider_label} · ${d.llm.model}`);

    // Power Core health (uncached prompt token budget). Baseline is the
    // first-ever used_tokens reading; at 2× baseline the core is at 10%
    // health, which triggers a one-shot breach popup.
    const wc = d.power_core || {};
    const health = (typeof wc.health_pct === 'number') ? wc.health_pct : null;
    set('msd-ctx', health === null ? '—' : `${health.toFixed(0)}% HEALTH`);
    set('msd-ctx-detail',
      `${((wc.current_tokens||0)/1000).toFixed(1)}k / ${((wc.breach_tokens||0)/1000).toFixed(1)}k tok`);
    // Severity inverts the health score: low health = high severity (red).
    _setValSev(document.getElementById('msd-ctx'),
               health === null ? 0 : (100 - health), 70, 90);

    if (wc.popup_pending) _showEngineCoreBreach(wc);

    // Subsystem pills
    const voice = d.subsystems.voice || {};
    const vp = document.getElementById('msd-sub-voice');
    if (vp) { vp.textContent = `VOICE ${voice.tts || '—'}`; vp.classList.toggle('ok', !!voice.tts); }
    const op = document.getElementById('msd-sub-orders');
    if (op) op.textContent = `ORDERS ${d.subsystems.standing_orders}`;
    const tp = document.getElementById('msd-sub-tools');
    if (tp) tp.textContent = `TOOLS ${d.subsystems.api_tools}`;

    // (Recent-tools ledger removed by request — recent_tools field is still
    // returned by /msd in case the side widget surfaces it later.)
  } catch (_) { /* swallow — modal stays on last-good snapshot */ }
}

// ── Leader lines (cards ↔ ship anatomy) ────────────────────────
// Each metric card has data-zone="<key>" pointing at one of these
// normalized (0..1) coordinates within the ship image's rendered rect.
// A full-frame SVG overlay (`.msd-leaders-global`) draws a dashed line
// from the card's inner edge to the anatomy point and dots both ends.
// Coords are normalized to the rendered ship image rect (object-fit: contain).
// Calibrated against the actual visible features in the source PNG so the
// leader-line dots land on real structures, not empty hull/black space.
// Leader-line anatomy anchors — normalized (0..1) coords on the rendered
// ship-image rect, calibrated to the DATA-Class Starfighter schematic.
const SHIP_ZONES = {
  'saucer':            { x: 0.60, y: 0.43 },
  'engineering':       { x: 0.45, y: 0.50 },
  'engine-core':         { x: 0.62, y: 0.50 },
  'bridge':            { x: 0.30, y: 0.49 },
  'starboard-nacelle': { x: 0.76, y: 0.40 },
  'port-nacelle':      { x: 0.75, y: 0.60 },
  'deflector':         { x: 0.70, y: 0.50 },
  'aft':               { x: 0.55, y: 0.50 },
  'neural':        { x: 0.50, y: 0.50 },
  'comms':             { x: 0.62, y: 0.70 },
};
function _shipZones() {
  return SHIP_ZONES;
}

// Lock the in-stage overlay (shield bubble, radar cone, engine glows) to the
// ship image's ACTUAL rendered rect. The image uses object-fit: contain and is
// centered in .msd-stage-inner, so on a screen whose aspect differs from the
// calibration machine it gets letterboxed. The overlay's viewBox coords
// (cx=50,cy=24 ship center, engine glows at 78%, etc.) are calibrated to the
// ship pixels — so the overlay element must cover exactly the image rect, not
// the whole stage box. Without this, the cone apex and shields drift off-ship.
function _positionShipOverlay() {
  const overlay = document.querySelector('.msd-overlay');
  const inner   = document.querySelector('.msd-stage-inner');
  const img     = document.getElementById('ship-schematic-img');
  if (!overlay || !inner || !img || !img.naturalWidth) return;

  const innerRect = inner.getBoundingClientRect();
  if (innerRect.width === 0 || innerRect.height === 0) return;

  // Compute the object-fit: contain rect of the image inside stage-inner.
  const aspect = img.naturalWidth / img.naturalHeight;
  let rW = innerRect.width, rH = innerRect.height;
  if (rW / rH > aspect) rW = rH * aspect;   // limited by height → shrink width
  else                  rH = rW / aspect;   // limited by width  → shrink height
  const offX = (innerRect.width  - rW) / 2;
  const offY = (innerRect.height - rH) / 2;

  // Pin the overlay to that rect (offset parent is .msd-stage-inner).
  overlay.style.left   = offX + 'px';
  overlay.style.top    = offY + 'px';
  overlay.style.right  = 'auto';
  overlay.style.bottom = 'auto';
  overlay.style.width  = rW + 'px';
  overlay.style.height = rH + 'px';
}

function _drawLeaderLines() {
  _positionShipOverlay();   // keep shields/cone/engine glows locked to the ship
  const svg = document.querySelector('.msd-leaders-global');
  const img = document.getElementById('ship-schematic-img');
  if (!svg || !img || !img.naturalWidth) return;

  const svgRect = svg.getBoundingClientRect();
  const imgRect = img.getBoundingClientRect();
  if (imgRect.width === 0 || imgRect.height === 0) return;

  // object-fit: contain may letterbox — compute the actual rendered image rect.
  const aspect = img.naturalWidth / img.naturalHeight;
  let rW = imgRect.width, rH = imgRect.height;
  if (rW / rH > aspect) rW = rH * aspect;
  else                  rH = rW / aspect;
  const rX = imgRect.left + (imgRect.width  - rW) / 2 - svgRect.left;
  const rY = imgRect.top  + (imgRect.height - rH) / 2 - svgRect.top;
  const shipCx = rX + rW / 2;
  const shipCy = rY + rH / 2;

  // Clear and redraw
  while (svg.firstChild) svg.removeChild(svg.firstChild);

  const zones = _shipZones();
  document.querySelectorAll('.msd-metric[data-zone]').forEach(card => {
    const zone = zones[card.dataset.zone];
    if (!zone) return;
    const r = card.getBoundingClientRect();

    // Card anchor point: midpoint of the edge facing the ship center.
    const cardCx = r.left + r.width  / 2;
    const cardCy = r.top  + r.height / 2;
    let cardAnchorX;
    if (cardCx < shipCx) cardAnchorX = r.right - svgRect.left;     // exit right edge
    else                 cardAnchorX = r.left  - svgRect.left;     // exit left edge
    const cardAnchorY = r.top + r.height / 2 - svgRect.top;

    const zoneX = rX + zone.x * rW;
    const zoneY = rY + zone.y * rH;

    const NS = 'http://www.w3.org/2000/svg';
    const line = document.createElementNS(NS, 'line');
    line.setAttribute('x1', cardAnchorX);
    line.setAttribute('y1', cardAnchorY);
    line.setAttribute('x2', zoneX);
    line.setAttribute('y2', zoneY);
    svg.appendChild(line);

    const cardDot = document.createElementNS(NS, 'circle');
    cardDot.setAttribute('class', 'card');
    cardDot.setAttribute('cx', cardAnchorX);
    cardDot.setAttribute('cy', cardAnchorY);
    cardDot.setAttribute('r', 2.5);
    svg.appendChild(cardDot);

    const zoneDot = document.createElementNS(NS, 'circle');
    zoneDot.setAttribute('class', 'zone');
    zoneDot.setAttribute('cx', zoneX);
    zoneDot.setAttribute('cy', zoneY);
    zoneDot.setAttribute('r', 3);
    svg.appendChild(zoneDot);
  });
}

// Recompute leaders on window resize while the modal is open.
window.addEventListener('resize', () => {
  if (_shipsModalOpen) requestAnimationFrame(_drawLeaderLines);
});

// ── MSD card placement ─────────────────────────────────────────
// Each corner cluster holds two metric cards, tuned to the DATA-Class
// Starfighter anchors. Cards are moved between clusters by data-zone,
// so this stays correct if the markup changes.
const MSD_LAYOUT = {
  'cluster-tl': ['saucer', 'engineering'],        // IMPULSE ENGINES, MAIN DEFLECTOR
  'cluster-tr': ['starboard-nacelle', 'aft'],     // ENGINE NACELLE, CARGO HOLD
  'cluster-bl': ['bridge', 'neural'],         // SHIELD STRENGTH, SUBSPACE BANDWIDTH
  'cluster-br': ['engine-core', 'comms'],           // POWER CORE, AUX SYSTEMS
};
function _arrangeMsdCards() {
  const layout = MSD_LAYOUT;
  const cards = {};
  document.querySelectorAll('.msd-metric[data-zone]').forEach(c => { cards[c.dataset.zone] = c; });
  for (const cls in layout) {
    const cluster = document.querySelector('.msd-cluster.' + cls);
    if (!cluster) continue;
    layout[cls].forEach(z => { if (cards[z]) cluster.appendChild(cards[z]); });
  }
  if (_shipsModalOpen) requestAnimationFrame(_drawLeaderLines);
}
_arrangeMsdCards();   // place cards for the theme active at load

async function subscribeShipsHealth() {
  HealthReadouts.start();
  if (_shipsHealthSSE) { try { _shipsHealthSSE.close(); } catch (_) {} }
  const controller = new AbortController();
  _shipsHealthSSE = { close: () => controller.abort() };
  try {
    // Fetch carries the access-key header. Native EventSource cannot set it.
    const response = await fetch(`${HEALTH_API_BASE}/vitals_fast`, { signal: controller.signal });
    if (!response.ok || !response.body) throw new Error('Status stream unavailable');
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (!controller.signal.aborted) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let end;
      while ((end = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, end).trim();
        buffer = buffer.slice(end + 1);
        if (!line.startsWith('data:')) continue;
        try { _applyShipsHealth(JSON.parse(line.slice(5).trim())); } catch (_) {}
      }
    }
  } catch (_) { /* Offline connections retry below. */ }
  finally {
    if (!controller.signal.aborted) {
      HealthReadouts.disconnect();
      setTimeout(subscribeShipsHealth, 3000);
    }
  }
}

function openShipModal() {
  const m = document.getElementById('ship-modal');
  if (!m) return;
  m.classList.add('open');
  m.setAttribute('aria-hidden', 'false');
  _shipsModalOpen = true;
  if (_lastShipsHealth) _applyShipsHealth(_lastShipsHealth, false); // Repaint without refreshing the telemetry timestamp.
  _startMsdPoll();                                            // begin /msd polling for heavy data

  // Leader lines: defer one frame so the grid lays out before we measure.
  // If the image is still loading on first open, hook a one-shot load too.
  requestAnimationFrame(() => requestAnimationFrame(_drawLeaderLines));
  const img = document.getElementById('ship-schematic-img');
  if (img && !img.complete) img.addEventListener('load', _drawLeaderLines, { once: true });
}
function closeShipModal(ev) {
  // Only close on backdrop click, close button, or Esc — not on inner clicks.
  if (ev && ev.target && ev.target.id !== 'ship-modal' && ev.type !== 'keydown' && !ev._fromCloseBtn) {
    if (ev.currentTarget && ev.currentTarget.id !== 'ship-modal') return;
  }
  const m = document.getElementById('ship-modal');
  if (!m) return;
  m.classList.remove('open');
  m.setAttribute('aria-hidden', 'true');
  _shipsModalOpen = false;
  _stopMsdPoll();
}
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && _shipsModalOpen) closeShipModal();
});

// ── Power Core breach popup — fires once per breach episode ──
// Server sets power_core.popup_pending=true on the rising-edge crossing
// of the 10%-health threshold. We display the modal exactly once and
// ack the server so it doesn't re-send.
function _showEngineCoreBreach(wc) {
  const modal = document.getElementById('engine-core-breach-modal');
  if (!modal || !modal.hidden) return;        // already shown
  const tEl = document.getElementById('engine-core-breach-tokens');
  const pEl = document.getElementById('engine-core-breach-pct');
  if (tEl) tEl.textContent = (wc.current_tokens || 0).toLocaleString();
  if (pEl) pEl.textContent = (typeof wc.health_pct === 'number')
                              ? wc.health_pct.toFixed(0) : '—';
  modal.hidden = false;
  // Fire-and-forget ack so the server doesn't keep flagging popup_pending.
  fetch(`${API_BASE}/power_core/ack`, { method: 'POST' }).catch(() => {});
}

function closeEngineCoreBreach() {
  const modal = document.getElementById('engine-core-breach-modal');
  if (modal) modal.hidden = true;
}

// ── Context budget readout (CONTEXT BUDGET sidebar panel) ──
// Polled with /vitals. Computes used / ceiling, colours the bar by severity,
// and fills the per-segment numeric breakdown. Tokens are bridge-side estimates
// (~4 chars/token), so treat as ±10% accurate, not exact.
function _fmtTok(n) {
  if (n == null) return '—';
  if (n >= 1000) return (n / 1000).toFixed(n >= 10000 ? 0 : 1) + 'k';
  return String(n);
}
async function fetchMemoryStats() {
  try {
    const res = await fetch(`${API_BASE}/memory-stats`);
    const s   = await res.json();
    const pct = s.used_pct || 0;

    const fill = document.getElementById('ctx-budget-fill');
    fill.style.width = `${Math.min(100, pct)}%`;
    fill.classList.remove('warn', 'alert', 'crit');
    if      (pct >= 90) fill.classList.add('crit');
    else if (pct >= 70) fill.classList.add('alert');
    else if (pct >= 40) fill.classList.add('warn');

    document.getElementById('ctx-budget-pct').textContent = `${pct.toFixed(1)}%`;
    document.getElementById('ctx-system').textContent     = _fmtTok(s.system_tokens);
    document.getElementById('ctx-memory').textContent     = _fmtTok(s.memory_tokens);
    // Memory threshold pulse — keep DATA_MEMORY.md lean. Warn ≥8k, alarm ≥10k.
    const memRow = document.getElementById('ctx-memory').parentElement;
    memRow.classList.remove('mem-warn', 'mem-alert');
    if      (s.memory_tokens >= 10000) memRow.classList.add('mem-alert');
    else if (s.memory_tokens >=  8000) memRow.classList.add('mem-warn');
    document.getElementById('ctx-history').textContent    =
      `${_fmtTok(s.history_tokens)} (${s.history_turns}/${s.max_history_turns})`;
    document.getElementById('ctx-used').textContent       = _fmtTok(s.used_tokens);
    document.getElementById('ctx-headroom').textContent   = _fmtTok(s.headroom_tokens);
    document.getElementById('ctx-ceiling').textContent    = _fmtTok(s.ceiling_tokens);
  } catch (e) {
    document.getElementById('ctx-budget-pct').textContent = 'OFF';
  }
}

// ── Manual memory compaction trigger ─────────────────────
async function compactMemory() {
  const btn = document.getElementById('memory-compact-btn');
  if (!btn || btn.disabled) return;
  if (!confirm('Ask Data to compact DATA_MEMORY.md? A backup is saved to /Backups before the file is overwritten.')) return;
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = 'COMPACTING…';
  try {
    const res = await fetch(`${API_BASE}/memory-compact`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}'
    });
    const r = await res.json();
    if (r.ok) {
      addLog(`Memory compacted: ${r.before_tokens} → ${r.after_tokens} tok (saved ${r.saved_tokens})`);
      fetchMemoryStats();  // refresh panel immediately
    } else {
      addLog(`Compact failed: ${r.error || 'unknown'}`);
    }
  } catch (e) {
    addLog(`Compact request error: ${e.message || e}`);
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}

// ── Lifecycle heartbeat ───────────────────────────────────
// Browser pulses /heartbeat every 25s so the bridge knows a dashboard is
// connected. By default a missing beat proves nothing and the bridge keeps
// running; use System Offline to stop DATA on purpose. Only a bridge started
// with DATA_LIFECYCLE_MODE=auto acts on the gap, shutting down after 180s
// without a beat (5s after a beforeunload "leaving" signal), with a refresh
// recovering inside the grace window.
//
// IMPORTANT: Uses a Web Worker for the timer so Chrome/Edge don't throttle
// the interval when the tab is in the background (browsers reduce setInterval
// to ~1/min on background tabs, which was causing Data to go offline).
let _lifecycleWorker = null;
let _lifecycleFallback = null;
function startLifecycleHeartbeat() {
  if (_lifecycleWorker || _lifecycleFallback) return;
  const beat = () => {
    fetch(`${API_BASE}/heartbeat`, { method: 'POST', keepalive: true }).catch(() => {});
  };
  beat();  // immediate pulse so the bridge marks the browser as connected

  // Web Worker approach — immune to background-tab throttling
  try {
    const workerCode = `setInterval(() => postMessage('beat'), 25000);`;
    const blob = new Blob([workerCode], { type: 'application/javascript' });
    _lifecycleWorker = new Worker(URL.createObjectURL(blob));
    _lifecycleWorker.onmessage = beat;
  } catch (_) {
    // Fallback for environments where Workers aren't available
    _lifecycleFallback = setInterval(beat, 25000);
  }

  window.addEventListener('beforeunload', () => {
    // sendBeacon is the only reliable way to fire a request as the page unloads.
    // The ?leaving=1 query drops the bridge's grace period to 5s for fast shutdown.
    try { navigator.sendBeacon(`${API_BASE}/heartbeat?leaving=1`, ''); } catch (e) {}
  });
}
startLifecycleHeartbeat();

// ── System Shutdown ───────────────────────────────────────
async function systemShutdown() {
  const btn = document.getElementById('shutdown-btn');
  if (!confirm('Take DATA offline and close all windows?')) return;
  btn.textContent = 'SHUTTING DOWN...';
  btn.disabled = true;
  try {
    await fetch(`${API_BASE}/shutdown`, { method: 'POST',
      headers: { 'Content-Type': 'application/json' }, body: '{}' });
  } catch (e) { /* expected — server dies mid-response */ }
  btn.textContent = 'OFFLINE';
  addLog('System offline');
  window.close();
}

// ── System Reboot ─────────────────────────────────────────
// Brings the bridge back online WITHOUT closing the dashboard windows. The
// bridge serves this very page on :7777, so when it dies the page can't
// relaunch it. The supervisor (supervisor.py) is a tiny always-on process on
// :7766 whose only job is to (re)start the bridge — the REBOOT button hits the
// supervisor, then waits for :7777 to answer again and refreshes the panes.
// Falls back to the bridge's own /reboot endpoint (Linux/systemd, or a wedged-
// but-alive bridge). Localhost target so reboot works from this machine.
const SUPERVISOR_BASE = 'http://127.0.0.1:7766';
let _rebooting = false;

async function systemReboot() {
  if (_rebooting) return;
  const btn = document.getElementById('reboot-btn');

  const looksOnline = document.getElementById('vitals-status')?.textContent === 'ONLINE';
  if (looksOnline && !confirm('Restart the DATA bridge now? This relaunches the server and ends any in-flight reply. Your open windows stay open.')) {
    return;
  }

  _rebooting = true;
  const original = btn.textContent;
  btn.disabled = true;
  btn.classList.remove('reboot-attention');
  btn.textContent = '⟳ REBOOTING…';
  addLog('Reboot requested — relaunching bridge');

  // 1. Supervisor first (desktop). If unreachable, fall back to the bridge's
  //    own /reboot (droplet/systemd, or a wedged-but-alive bridge).
  let issued = false;
  try {
    await fetch(`${SUPERVISOR_BASE}/reboot`, { method: 'POST' });
    issued = true;
  } catch (e) {
    try {
      await fetch(`${API_BASE}/reboot`, { method: 'POST',
        headers: { 'Content-Type': 'application/json' }, body: '{}' });
      issued = true;
    } catch (e2) { /* both failed — handled below */ }
  }

  if (!issued) {
    _rebooting = false;
    btn.disabled = false;
    btn.textContent = original;
    addLog('Reboot could not be issued (supervisor :7766 and bridge both unreachable)');
    appendMessage('data',
      'I could not reach a reboot service, Captain. On the desktop the supervisor runs ' +
      'on `127.0.0.1:7766` and starts with the bridge — if this session predates it, ' +
      'relaunch via **start_data.bat** (or the DATA desktop shortcut) to enable one-click ' +
      'reboot. If the bridge process is fully stopped, it must be started from outside the browser.');
    return;
  }

  // 2. Poll /health (same-origin) until the fresh bridge answers. Cap ~60s.
  setStatus('REBOOTING BRIDGE…');
  const deadline = Date.now() + 60000;
  let back = false;
  while (Date.now() < deadline) {
    await new Promise(r => setTimeout(r, 1500));
    try {
      const res = await fetch(`${API_BASE}/health`, { cache: 'no-store' });
      if (res.ok) { back = true; break; }
    } catch (_) { /* still down — keep polling */ }
  }

  _rebooting = false;
  btn.disabled = false;

  if (back) {
    btn.textContent = '✓ BACK ONLINE';
    addLog('Bridge back online');
    playDataSound('engage');
    setStatus('BRIDGE ONLINE');
    try { fetchVitals(); } catch (_) {}
    try { subscribeShipsHealth(); } catch (_) {}
    try { _pollUiEvents(); } catch (_) {}
    setTimeout(() => { btn.textContent = '⟳ REBOOT BRIDGE'; }, 4000);
  } else {
    btn.textContent = '⟳ REBOOT BRIDGE';
    setStatus('REBOOT TIMED OUT');
    addLog('Bridge did not come back within 60s');
    appendMessage('data',
      'The bridge did not answer within 60 seconds, Captain. The relaunch was issued — ' +
      'check `bridge.log` for a startup error, or try once more.');
  }
}

// ═══════════════════════════════════════════════════════════
// MULTI-PROJECT WORKSPACE
// ═══════════════════════════════════════════════════════════

let _wsCounter = 0;
let _mainProjectSet = false;
// True once the user has sent anything through the main channel this
// session. A pristine main chat lets the first DOCUMENTS project click
// re-root the main window instead of spawning a second pane.
let _mainChatUsed = false;
const _workspaces = new Map();  // wsId → { path, name, isThinking, projectNodes, isMain, provider }

// ── Per-window provider dropdown ────────────────────────────
function _windowProviderSelectHTML(wsId, selected) {
  // Empty options to start — _populateWindowProviderSelect fills them after
  // the providers cache loads. Keeps the markup short and avoids stale state.
  return `<select class="pane-provider-select" id="pane-provider-ws${wsId}"
              title="Model for this window"
              onchange="setWindowProvider(${wsId}, this.value)"></select>`;
}

function _populateWindowProviderSelect(wsId) {
  const sel = document.getElementById(`pane-provider-ws${wsId}`);
  const ws  = _workspaces.get(wsId);
  if (!sel || !ws) return;
  const opts = (_providersCache.length ? _providersCache.filter(p => p.available && (!p.hidden || p.id === ws.provider))
                                       : [{ id: ws.provider, label: ws.provider, available: true }]);
  sel.innerHTML = _providerOptionsHTML(opts, ws.provider);
}

function _refreshAllWindowProviderDropdowns() {
  for (const wsId of _workspaces.keys()) _populateWindowProviderSelect(wsId);
  _populateMainProviderSelect();
}

function setWindowProvider(wsId, providerId) {
  const ws = _workspaces.get(wsId);
  if (!ws) return;
  if (providerId === 'auto' && ws.provider !== 'auto') ws.effort = '';   // Auto picks effort too
  else if (providerId !== 'auto') _autoEffortPick.delete(wsId);
  ws.provider = providerId;
  addLog(`[${ws.name}] provider → ${providerId}`);
  // The effort dial is only live for Claude / Codex - re-evaluate on switch.
  _populateWindowEffortSelect(wsId);
}

// -- Reasoning effort dropdown (Claude + Codex) -----------------------------
// Each provider advertises the reasoning levels its selected model supports.
// Every pane carries its own level; the main pane with no project loaded
// writes the global default through POST /effort.
function _effortSelectHTML(elId, onchangeJs) {
  return `<select class="pane-effort-select" id="${elId}"
              title="Reasoning effort for this window"
              onchange="${onchangeJs}"></select>`;
}

function _windowEffortSelectHTML(wsId) {
  return _effortSelectHTML(`pane-effort-ws${wsId}`, `setWindowEffort(${wsId}, this.value)`);
}

function _fillEffortSelect(sel, selected, providerId, autoPick) {
  if (!sel) return;
  // On Auto the level list comes from Auto's home model.
  const isAuto = providerId === 'auto';
  const p = (_providersCache || []).find(x => x.id === (isAuto ? _realProvider(providerId) : providerId));
  const levels = p?.effort_levels?.length ? p.effort_levels
    : (_effortLevelsCache.length ? _effortLevelsCache : EFFORT_LEVELS_FALLBACK);
  const supported = p ? p.supports_effort !== false : true;
  // A saved Ultra preference becomes Max on Luna, and returns on Astra.
  const order = ['', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra'];
  const ceiling = Math.max(0, order.indexOf(selected || ''));
  const effective = order.slice(0, ceiling + 1).reverse()
    .find(id => levels.some(l => l.id === id)) || '';
  sel.replaceChildren(...levels.map(l => {
    const option = document.createElement('option');
    option.value = l.id;
    const picked = isAuto && l.id === '' && autoPick
      ? (levels.find(x => x.id === autoPick)?.short || String(autoPick).toUpperCase()) : '';
    option.textContent = picked ? `EFFORT: AUTO · ${picked}` : `EFFORT: ${l.short}`;
    option.selected = l.id === effective;
    return option;
  }));
  sel.disabled = !supported;
  sel.setAttribute('aria-label', 'Reasoning effort');
  sel.title = !supported
    ? 'This model does not offer a reasoning effort control.'
    : (isAuto && _autoEffortOn)
      ? 'Reasoning effort: how deeply the model thinks. On Auto it is picked for each request: quick ones think briefly, hard or risky ones think longer. Choose a level to pin it for this chat.'
        + (effective === '' && autoPick ? ` Last request: ${_EFFORT_WORDS[autoPick] || autoPick}.` : '')
      : 'Reasoning effort: how deeply the model thinks. Auto uses CLI settings or its model default. Higher levels use more time and allowance. Ultra uses parallel agents.';
  if (supported && effective !== (selected || '')) {
    sel.title += ` Saved ${selected} runs as ${effective || 'auto'} on this model.`;
  }
}

function _populateWindowEffortSelect(wsId) {
  const ws = _workspaces.get(wsId);
  if (!ws) return;
  _fillEffortSelect(document.getElementById(`pane-effort-ws${wsId}`), ws.effort || '', ws.provider,
    _autoEffortPick.get(wsId));
}

function _populateMainEffortSelect() {
  const sel = document.getElementById('main-effort-select');
  if (!sel) return;
  const mainWs = [..._workspaces.values()].find(w => w.isMain);
  const selected = mainWs ? (mainWs.effort || '') : (_lastKnownActiveEffort || '');
  _fillEffortSelect(sel, selected, mainWs?.provider || (_autoMode ? 'auto' : _lastKnownActiveProvider),
    _autoEffortPick.get('main'));
}

function _refreshAllEffortDropdowns() {
  for (const wsId of _workspaces.keys()) _populateWindowEffortSelect(wsId);
  _populateMainEffortSelect();
}

function setWindowEffort(wsId, level) {
  const ws = _workspaces.get(wsId);
  if (!ws) return;
  ws.effort = level;
  _populateWindowEffortSelect(wsId);
  addLog(`[${ws.name}] effort → ${level || 'auto'}`);
}

async function setMainEffort(level) {
  const mainWs = [..._workspaces.values()].find(w => w.isMain);
  if (mainWs) {
    mainWs.effort = level;
    _populateMainEffortSelect();
    addLog(`Main pane effort → ${level || 'auto'}`);
    return;
  }
  // No project loaded - set the bridge-wide default. It applies to the next
  // chat turn and to standing orders, and it survives a bridge restart.
  try {
    const res = await fetch(`${API_BASE}/effort`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ effort: level }),
    });
    const data = await res.json();
    if (data.error) { addLog(`Effort switch failed: ${data.error}`); return; }
    _lastKnownActiveEffort = data.active || '';
    addLog(`Reasoning effort → ${_lastKnownActiveEffort || 'auto'}`);
  } catch (e) {
    addLog(`Effort switch error: ${e.message || e}`);
  } finally {
    _populateMainEffortSelect();
  }
}

// Main pane's always-visible provider dropdown. When a project is loaded
// into the main pane, this still works — it updates the main workspace's
// provider. When no project is loaded, it updates the global ACTIVE_PROVIDER
// so the next chat message routes through the chosen model.
function _populateMainProviderSelect() {
  const sel = document.getElementById('main-provider-select');
  if (!sel) return;
  const mainWs = [..._workspaces.values()].find(w => w.isMain);
  const selected = mainWs?.provider || (_autoMode ? 'auto' : (_lastKnownActiveProvider || 'claude-cli'));
  const opts = _providersCache.length
    ? _providersCache.filter(p => p.available && (!p.hidden || p.id === selected))
    : [{ id: selected, label: selected, available: true }];
  sel.innerHTML = _providerOptionsHTML(opts, selected);
}

async function setMainProvider(providerId) {
  const mainWs = [..._workspaces.values()].find(w => w.isMain);
  if (mainWs) {
    // Per-workspace override — same as the inline dropdown when a project is loaded
    if (providerId === 'auto' && mainWs.provider !== 'auto') mainWs.effort = '';
    else if (providerId !== 'auto') _autoEffortPick.delete('main');
    mainWs.provider = providerId;
    addLog(`Main pane provider → ${providerId}`);
    _populateMainEffortSelect();
    return;
  }
  // No project loaded: Auto is a mode, not a provider. ACTIVE_PROVIDER stays
  // a real model (Auto's home model); picking a real model turns Auto off.
  if (providerId === 'auto') {
    const wasAuto = _autoMode;
    await _setAutoMode(true);
    if (!wasAuto && _autoMode) await _clearGlobalEffortForAuto();
    _populateMainProviderSelect();
    loadProviders();
    return;
  }
  if (_autoMode) await _setAutoMode(false);
  try {
    const res = await fetch(`${API_BASE}/provider`, {
      method:  'POST',
      headers: { 'Content-Type': 'application/json' },
      body:    JSON.stringify({ provider: providerId }),
    });
    const data = await res.json();
    if (data.error) { addLog(`Provider switch failed: ${data.error}`); return; }
    addLog(`Active provider → ${providerId}`);
    loadProviders();
  } catch (e) {
    addLog(`Provider switch error: ${e.message || e}`);
  }
}

// -- Response-style dials (per-window length + technical depth) ---------------
// Each chat window carries two 0-4 sliders in its header:
//   LENGTH : 0 Brief ... 2 Balanced (default) ... 4 Full
//   DETAIL : 0 Plain English ... 2 Balanced (default) ... 4 Full spec
// Level 2 is the neutral default - the wire sends '' for it so the bridge
// injects no directive and behavior is unchanged. Keyed by pane key ('main' or
// 'ws<id>') and persisted so each window's preference survives a reload.
const _PANE_STYLE_KEY = 'data_pane_style_v1';
const _STYLE_LEN_LABELS   = ['Brief', 'Short', 'Balanced', 'Detailed', 'Full'];
const _STYLE_DEPTH_LABELS = ['Plain', 'Light', 'Balanced', 'Technical', 'Full spec'];
let _paneStyle = {};
try { _paneStyle = JSON.parse(localStorage.getItem(_PANE_STYLE_KEY) || '{}') || {}; }
catch { _paneStyle = {}; }

function _getPaneStyle(key) {
  const s = _paneStyle[key] || {};
  const clamp = v => (Number.isInteger(v) && v >= 0 && v <= 4) ? v : 2;
  return { length: clamp(s.length), depth: clamp(s.depth) };
}
function _setPaneStyle(key, length, depth) {
  _paneStyle[key] = { length, depth };
  try { localStorage.setItem(_PANE_STYLE_KEY, JSON.stringify(_paneStyle)); } catch {}
}
// Wire payload - '' at the balanced default so the bridge stays hands-off.
function _paneStyleWire(key) {
  const s = _getPaneStyle(key);
  return {
    verbosity:  s.length === 2 ? '' : String(s.length),
    tech_depth: s.depth  === 2 ? '' : String(s.depth),
  };
}
function _detailTagText(s) {
  return (s.length === 2 && s.depth === 2) ? 'STYLE' : `L${s.length}/D${s.depth}`;
}
// Header control markup - a pill that opens a two-slider popover. Used by both
// the main pane and every spawned workspace pane.
function _detailControlHTML(key) {
  const s = _getPaneStyle(key);
  const active = (s.length !== 2 || s.depth !== 2);
  return `
    <div class="pane-detail" data-style-key="${key}">
      <button type="button" class="pane-detail-btn${active ? ' active' : ''}"
              title="Response style - how long and how technical the answers are for this window"
              aria-haspopup="true" aria-expanded="false"
              onclick="togglePaneDetail('${key}')">
        <span class="pane-detail-ico" aria-hidden="true">◑</span>
        <span class="pane-detail-tag" id="pane-detail-tag-${key}">${_detailTagText(s)}</span>
      </button>
      <div class="pane-detail-pop" id="pane-detail-pop-${key}" hidden role="group"
           aria-label="Response style controls for this window">
        <div class="pane-detail-title">RESPONSE STYLE</div>
        <div class="pane-detail-row">
          <label for="pane-detail-len-${key}">LENGTH</label>
          <input type="range" min="0" max="4" step="1" value="${s.length}"
                 id="pane-detail-len-${key}"
                 aria-label="Response length"
                 oninput="setPaneStyleLength('${key}', this.value)">
          <span class="pane-detail-val" id="pane-detail-lenval-${key}">${_STYLE_LEN_LABELS[s.length]}</span>
        </div>
        <div class="pane-detail-row">
          <label for="pane-detail-dep-${key}">DETAIL</label>
          <input type="range" min="0" max="4" step="1" value="${s.depth}"
                 id="pane-detail-dep-${key}"
                 aria-label="Technical depth"
                 oninput="setPaneStyleDepth('${key}', this.value)">
          <span class="pane-detail-val" id="pane-detail-depval-${key}">${_STYLE_DEPTH_LABELS[s.depth]}</span>
        </div>
        <div class="pane-detail-foot">
          <span class="pane-detail-hint">Length and detail. Reasoning is set with EFFORT.</span>
          <button type="button" class="pane-detail-reset"
                  onclick="resetPaneStyle('${key}')">RESET</button>
        </div>
      </div>
    </div>`;
}
function togglePaneDetail(key) {
  const pop = document.getElementById(`pane-detail-pop-${key}`);
  if (!pop) return;
  const willOpen = pop.hidden;
  document.querySelectorAll('.pane-detail-pop').forEach(p => { if (p !== pop) p.hidden = true; });
  pop.hidden = !willOpen;
  const btn = pop.parentElement?.querySelector('.pane-detail-btn');
  if (btn) btn.setAttribute('aria-expanded', String(willOpen));
}
function _applyPaneStyleUI(key) {
  const s = _getPaneStyle(key);
  const tag = document.getElementById(`pane-detail-tag-${key}`);
  if (tag) tag.textContent = _detailTagText(s);
  const lv = document.getElementById(`pane-detail-lenval-${key}`);
  if (lv) lv.textContent = _STYLE_LEN_LABELS[s.length];
  const dv = document.getElementById(`pane-detail-depval-${key}`);
  if (dv) dv.textContent = _STYLE_DEPTH_LABELS[s.depth];
  const btn = document.querySelector(`.pane-detail[data-style-key="${key}"] .pane-detail-btn`);
  if (btn) btn.classList.toggle('active', s.length !== 2 || s.depth !== 2);
}
function setPaneStyleLength(key, v) {
  const s = _getPaneStyle(key);
  _setPaneStyle(key, parseInt(v, 10), s.depth);
  _applyPaneStyleUI(key);
}
function setPaneStyleDepth(key, v) {
  const s = _getPaneStyle(key);
  _setPaneStyle(key, s.length, parseInt(v, 10));
  _applyPaneStyleUI(key);
}
function resetPaneStyle(key) {
  _setPaneStyle(key, 2, 2);
  const l = document.getElementById(`pane-detail-len-${key}`); if (l) l.value = 2;
  const d = document.getElementById(`pane-detail-dep-${key}`); if (d) d.value = 2;
  _applyPaneStyleUI(key);
}
// Sync the static main-pane control (rendered in index.html) from storage on
// load, and wire a one-time outside-click that closes any open style popover.
function _initPaneStyleControls() {
  const s = _getPaneStyle('main');
  const l = document.getElementById('pane-detail-len-main'); if (l) l.value = s.length;
  const d = document.getElementById('pane-detail-dep-main'); if (d) d.value = s.depth;
  _applyPaneStyleUI('main');
  if (!_initPaneStyleControls._wired) {
    document.addEventListener('click', (e) => {
      if (e.target.closest && e.target.closest('.pane-detail')) return;
      document.querySelectorAll('.pane-detail-pop').forEach(p => { p.hidden = true; });
      document.querySelectorAll('.pane-detail-btn[aria-expanded="true"]')
        .forEach(b => b.setAttribute('aria-expanded', 'false'));
    });
    _initPaneStyleControls._wired = true;
  }
}
document.addEventListener('DOMContentLoaded', _initPaneStyleControls);

function _showPaneHeaders(visible) {
  // Spawned-pane headers toggle with workspace presence. The MAIN pane header
  // stays visible at all times — it hosts the always-on model selector.
  document.querySelectorAll('.chat-pane-header').forEach(h => {
    if (h.id === 'pane-main-header') return;
    h.classList.toggle('hidden', !visible);
  });
}

// Drag-resize state for the chat pane grid. Each axis holds an array of
// track fractions (they sum to 1), so an arbitrary number of column and
// row boundaries can each be dragged independently.
let _paneColFracs = [1];    // width fraction of each grid column
let _paneRowFracs = [1];    // height fraction of each grid row
let _paneGridCols = 1;      // current column-track count
let _paneGridRows = 1;      // current row-track count
const _PANE_MIN_TRACK = 0.08;   // a track never collapses below 8% of the axis

function _equalFracs(n) { return Array.from({ length: Math.max(1, n) }, () => 1 / Math.max(1, n)); }

// Balanced grid that GROWS COLUMNS as panes are added (landscape-friendly)
// rather than the old fixed 2-wide stack: cols = ceil(sqrt(N)), rows fill.
//   2→2×1  3→2×2  4→2×2  5→3×2  6→3×2  7→3×3  9→3×3  10→4×3 …
function _computeGridDims(count) {
  if (count <= 1) return { cols: 1, rows: 1 };
  const cols = Math.ceil(Math.sqrt(count));
  const rows = Math.ceil(count / cols);
  return { cols, rows };
}

function _fracsToTemplate(fracs) { return fracs.map(f => `${f}fr`).join(' '); }

// Move the existing pane so its inputs, stream handlers and identity stay intact.
function _moveChatPane(pane, target) {
  const wrapper = document.getElementById('chats-wrapper');
  const panes = [...wrapper.querySelectorAll('.chat-pane:not([hidden])')];
  const from = panes.indexOf(pane), to = panes.indexOf(target);
  if (from < 0 || to < 0 || from === to) return;
  const focused = document.activeElement;
  const scroll = [...wrapper.querySelectorAll('.chat-window, textarea')]
    .map(el => ({ el, top: el.scrollTop, left: el.scrollLeft,
      bottom: el.classList.contains('chat-window') && _isPinnedToBottom(el) }));
  const before = from < to ? target.nextSibling : target;
  // Modern browsers preserve focus, embedded media and iframe state on a move.
  if (wrapper.moveBefore) wrapper.moveBefore(pane, before);
  else wrapper.insertBefore(pane, before);
  _updateChatGrid();
  if (pane.contains(focused)) focused.focus({ preventScroll: true });
  scroll.forEach(({ el, top, left, bottom }) =>
    el.scrollTo({ top: bottom ? el.scrollHeight : top, left, behavior: 'instant' }));
  const status = document.getElementById('pane-move-status');
  const name = pane.querySelector('.pane-name')?.textContent || 'Chat';
  if (status) status.textContent = `${name} moved to position ${to + 1} of ${panes.length}.`;
}

function _initPaneReorder() {
  const wrapper = document.getElementById('chats-wrapper');
  if (!wrapper || wrapper.dataset.reorderReady) return;
  wrapper.dataset.reorderReady = 'true';
  let drag = null;

  const clearTarget = () => {
    drag?.target?.classList.remove('pane-drop-target');
    if (drag) drag.target = null;
  };
  const finish = (commit = false) => {
    if (!drag) return;
    const { pane, target, header, pointerId, active } = drag;
    clearTarget();
    drag = null;
    pane.classList.remove('pane-moving');
    document.body.classList.remove('chat-pane-moving');
    try { header.releasePointerCapture(pointerId); } catch (_) {}
    if (commit && active && target) _moveChatPane(pane, target);
  };
  const updateTarget = (event) => {
    clearTarget();
    const target = document.elementFromPoint(event.clientX, event.clientY)?.closest('.chat-pane');
    if (target && target !== drag.pane && !target.hidden && target.parentElement === wrapper) {
      drag.target = target;
      target.classList.add('pane-drop-target');
    }
  };

  wrapper.addEventListener('pointerdown', event => {
    if (drag || !event.isPrimary || event.button !== 0) return;
    const header = event.target.closest('.chat-pane-header');
    if (!header || !wrapper.classList.contains('chats-reorderable')) return;
    // Keep selectors, response controls, links and close buttons fully usable.
    if (!event.target.closest('.pane-move-handle') &&
        event.target.closest('button, select, input, textarea, a, [contenteditable], .pane-detail')) return;
    const pane = header.closest('.chat-pane');
    event.preventDefault();
    header.querySelector('.pane-move-handle')?.focus({ preventScroll: true });
    drag = { pane, header, pointerId: event.pointerId, x: event.clientX, y: event.clientY,
      active: false, target: null };
    header.setPointerCapture(event.pointerId);
  });
  wrapper.addEventListener('pointermove', event => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    if (!drag.active) {
      if (Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 6) return;
      drag.active = true;
      drag.pane.classList.add('pane-moving');
      document.body.classList.add('chat-pane-moving');
    }
    event.preventDefault();
    updateTarget(event);
  });
  wrapper.addEventListener('pointerup', event => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    if (drag.active) updateTarget(event);
    finish(true);
  });
  const cancelPointer = event => {
    if (drag && event.pointerId === drag.pointerId) finish();
  };
  document.addEventListener('pointercancel', cancelPointer, true);
  document.addEventListener('lostpointercapture', cancelPointer, true);
  // Capture Escape before the chat shortcut can cancel an in-flight response.
  document.addEventListener('keydown', event => {
    if (!drag || event.key !== 'Escape') return;
    event.preventDefault();
    event.stopImmediatePropagation();
    finish();
  }, true);
  window.addEventListener('blur', () => finish());
  window.addEventListener('resize', () => finish());
  document.addEventListener('visibilitychange', () => { if (document.hidden) finish(); });
  wrapper.addEventListener('keydown', event => {
    if (drag || !event.target.closest('.pane-move-handle')) return;
    const panes = [...wrapper.querySelectorAll('.chat-pane:not([hidden])')];
    const pane = event.target.closest('.chat-pane');
    const from = panes.indexOf(pane);
    const offsets = { ArrowLeft: -1, ArrowRight: 1, ArrowUp: -_paneGridCols, ArrowDown: _paneGridCols };
    let to;
    if (event.key in offsets) to = from + offsets[event.key];
    else if (event.key === 'Home') to = 0;
    else if (event.key === 'End') to = panes.length - 1;
    else return;
    event.preventDefault();
    event.stopPropagation();
    _moveChatPane(pane, panes[Math.max(0, Math.min(panes.length - 1, to))]);
  });
  _updateChatGrid();
}
document.addEventListener('DOMContentLoaded', _initPaneReorder);

function _updateChatGrid() {
  const wrapper = document.getElementById('chats-wrapper');
  // Hidden panes (e.g. pane-main after the Captain closes it while project
  // panes are still open) must not reserve a grid column — count only
  // visible panes so the leftmost project pane truly becomes "the first".
  const panes   = wrapper.querySelectorAll('.chat-pane:not([hidden])');
  const count   = panes.length;
  wrapper.classList.toggle('chats-reorderable', count > 1);
  panes.forEach(pane => {
    const header = pane.querySelector('.chat-pane-header');
    if (!header) return;
    let handle = header.querySelector('.pane-move-handle');
    if (!handle) {
      handle = document.createElement('button');
      handle.type = 'button';
      handle.className = 'pane-move-handle';
      handle.title = 'Drag to rearrange. Use arrow keys when focused.';
      handle.setAttribute('aria-label', 'Move chat window. Drag or use arrow keys.');
      handle.innerHTML = '<svg width="12" height="16" viewBox="0 0 12 16" fill="currentColor" aria-hidden="true"><circle cx="3" cy="3" r="1.5"/><circle cx="9" cy="3" r="1.5"/><circle cx="3" cy="8" r="1.5"/><circle cx="9" cy="8" r="1.5"/><circle cx="3" cy="13" r="1.5"/><circle cx="9" cy="13" r="1.5"/></svg>';
      header.prepend(handle);
    }
    handle.disabled = count < 2;
  });
  // The pristine main pane's CLOSE button only makes sense when there is
  // another window to promote in its place — hide it when main stands alone.
  const mainCloseEmpty = document.getElementById('main-close-empty');
  if (mainCloseEmpty) mainCloseEmpty.style.display = count > 1 ? '' : 'none';
  const isMobile = window.matchMedia('(max-width: 900px)').matches;

  // Reset any per-pane grid spans we may have set before
  panes.forEach(p => { p.style.gridColumn = ''; p.style.gridRow = ''; });

  // Mobile: single column, one row per pane (vertical stack).
  const dims = isMobile ? { cols: 1, rows: Math.max(1, count) } : _computeGridDims(count);
  const { cols, rows } = dims;

  // Regenerate fractions to equal shares only when a track count changes, so
  // the Captain's manual sizing survives adding/removing panes when possible.
  if (cols !== _paneGridCols) { _paneColFracs = _equalFracs(cols); _paneGridCols = cols; }
  if (rows !== _paneGridRows) { _paneRowFracs = _equalFracs(rows); _paneGridRows = rows; }

  wrapper.style.gridTemplateColumns = _fracsToTemplate(_paneColFracs);
  wrapper.style.gridTemplateRows    = _fracsToTemplate(_paneRowFracs);

  // When the final row is not completely filled, let the last pane span the
  // remaining trailing columns so there is never an empty cell.
  if (!isMobile && cols > 1) {
    const remainder = count % cols;
    if (remainder !== 0 && panes[count - 1]) {
      panes[count - 1].style.gridColumn = `${remainder} / -1`;
    }
  }

  _renderChatSplitters(wrapper, count, isMobile);
}

function _renderChatSplitters(wrapper, count, isMobile) {
  // Clear out any existing splitters before re-drawing for the new layout.
  wrapper.querySelectorAll('.chat-splitter').forEach(el => el.remove());
  if (count < 2) return;

  // One horizontal handle at every internal ROW boundary — works for the
  // mobile stack AND every desktop grid row (this is what was missing past
  // 4 panes). Positions are percentage-based so they render correctly even
  // before the wrapper has been measured.
  const addHorizontals = () => {
    let acc = 0;
    for (let i = 0; i < _paneRowFracs.length - 1; i++) {
      acc += _paneRowFracs[i];
      const h = document.createElement('div');
      h.className = 'chat-splitter horizontal';
      h.style.top = (acc * 100).toFixed(3) + '%';
      wrapper.appendChild(h);
      _setupSplitterDrag(h, 'horizontal', i);
    }
  };

  if (isMobile) { addHorizontals(); return; }

  // One vertical handle at every internal COLUMN boundary. With the grid now
  // growing to 3+ columns, this yields multiple column resizers instead of a
  // single mid-line bar.
  let cacc = 0;
  for (let i = 0; i < _paneColFracs.length - 1; i++) {
    cacc += _paneColFracs[i];
    const v = document.createElement('div');
    v.className = 'chat-splitter vertical';
    v.style.left = (cacc * 100).toFixed(3) + '%';
    wrapper.appendChild(v);
    _setupSplitterDrag(v, 'vertical', i);
  }

  addHorizontals();
}

// A splitter drags the boundary between track `index` and `index + 1` on its
// axis, redistributing space between just those two neighbours (the rest of
// the grid holds still). Neither track collapses below _PANE_MIN_TRACK.
function _setupSplitterDrag(splitter, axis, index) {
  const wrapper = document.getElementById('chats-wrapper');
  splitter.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    splitter.setPointerCapture(e.pointerId);
    splitter.classList.add('dragging');

    const fracs   = axis === 'vertical' ? _paneColFracs : _paneRowFracs;
    const pairSum = fracs[index] + fracs[index + 1];
    let startFrac = 0;
    for (let k = 0; k < index; k++) startFrac += fracs[k];

    const onMove = (ev) => {
      const rect = wrapper.getBoundingClientRect();
      const pos  = axis === 'vertical'
        ? (ev.clientX - rect.left) / rect.width
        : (ev.clientY - rect.top)  / rect.height;
      // Offset within the two-track pair, clamped so neither collapses.
      let within = pos - startFrac;
      within = Math.min(pairSum - _PANE_MIN_TRACK, Math.max(_PANE_MIN_TRACK, within));
      fracs[index]     = within;
      fracs[index + 1] = pairSum - within;

      if (axis === 'vertical') {
        wrapper.style.gridTemplateColumns = _fracsToTemplate(_paneColFracs);
        splitter.style.left = ((startFrac + within) * 100).toFixed(3) + '%';
      } else {
        wrapper.style.gridTemplateRows = _fracsToTemplate(_paneRowFracs);
        splitter.style.top = ((startFrac + within) * 100).toFixed(3) + '%';
      }
    };

    const onUp = () => {
      splitter.classList.remove('dragging');
      try { splitter.releasePointerCapture(e.pointerId); } catch {}
      splitter.removeEventListener('pointermove', onMove);
      splitter.removeEventListener('pointerup',   onUp);
      splitter.removeEventListener('pointercancel', onUp);
    };

    splitter.addEventListener('pointermove',   onMove);
    splitter.addEventListener('pointerup',     onUp);
    splitter.addEventListener('pointercancel', onUp);
  });
}

// Re-position splitters when the wrapper resizes (window resize, panel
// transitions, mobile rotation, etc.) — the ratio stays but the pixel
// offsets need recomputing.
window.addEventListener('resize', () => {
  const wrapper = document.getElementById('chats-wrapper');
  if (!wrapper) return;
  // Recompute the whole grid: a desktop↔mobile crossing changes the column
  // and row track counts, and the splitter positions follow from those. The
  // fraction arrays are preserved unless a track count actually changes.
  _updateChatGrid();
});

function addProjectTab() {
  fetch(`${API_BASE}/browse`, { method: 'POST' })
    .then(r => r.json())
    .then(data => {
      if (data.path) {
        playDataSound('engage');
        openProjectWorkspace(data.path, { forceNewPane: true });
      }
    })
    .catch(() => addLog('Browse failed — bridge offline?'));
}

async function openProjectWorkspace(path, opts = {}) {
  // forceNewPane: the caller is an explicit "open a new window/tab" action
  // (the matrix + button, or Data's spawn_workspaces marker). Those must
  // ALWAYS create a separate pane — never silently adopt the main channel,
  // which the Captain reads as "you re-rooted my current window". Adoption
  // is allowed only for the project_rooted fallback (re-root with no main
  // yet) and a DOCUMENTS click on a pristine main chat (openDocsProject).
  const forceNewPane = opts.forceNewPane === true;
  const wsId = ++_wsCounter;
  const name = path.split(/[/\\]/).pop() || `PROJECT ${wsId}`;
  // Decided up front: this project only becomes the bridge's global cwd when
  // it adopts the main channel. A separate window registers register_only so
  // the bridge scans its file tree WITHOUT re-pointing the main channel.
  const isMain = !forceNewPane && !_mainProjectSet;

  // Register project with bridge server
  let projectNodes = [];
  try {
    const res = await fetch(`${API_BASE}/project`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path, register_only: !isMain }),
    });
    const data = await res.json();
    if (data.error) { addLog('Project error: ' + data.error); _wsCounter--; return; }
    projectNodes = data.nodes || [];
  } catch (e) {
    addLog('Could not register project: ' + e.message);
  }

  // Each workspace gets its own provider slot. Defaults to whatever the global
  // pill is currently set to; user can change it from the in-pane dropdown so
  // multiple windows can talk to different models simultaneously.
  // `role` is set when Data spawns the pane via spawn_workspaces; it gets
  // prepended to every user message from that pane so the LLM stays in role.
  const defaultProvider = _autoMode ? 'auto' : (_lastKnownActiveProvider || 'claude-cli');
  // Each pane gets its own agent — inherits whatever the main channel is set
  // to right now, then can be flipped independently from the pane's header.
  // `effort` inherits the bridge-wide reasoning level and can then be dialed
  // per window from the pane header.
  _workspaces.set(wsId, { path, name, isThinking: false, projectNodes, isMain, provider: defaultProvider, effort: defaultProvider === 'auto' ? '' : (_lastKnownActiveEffort || ''), role: '', crew: MAIN_CHAT_CREW });

  addMatrixProjectTab(wsId, name, path, projectNodes);

  if (isMain) {
    _mainProjectSet = true;
    // If the main pane was hidden by a previous close, bring it back so
    // its chat-window is visible again before we attach the project to it.
    const mainPane = document.getElementById('pane-main');
    if (mainPane && mainPane.hidden) mainPane.hidden = false;
    _setMainPaneProject(wsId, name, path);
    _updateChatGrid();
  } else {
    addChatPane(wsId, name, path);
    _showPaneHeaders(true);
    _updateChatGrid();
  }

  renderProjectMiniMatrix(projectNodes, path);
  playDataSound('engage');
  addLog(`Workspace: ${name}`);
  showPanel('chat');
  return wsId;
}

function addMatrixProjectTab(wsId, name, path, projectNodes) {
  const tabsEl = document.querySelector('.matrix-tabs');
  const addBtn = document.getElementById('mtab-add');

  const tab = document.createElement('button');
  tab.className = 'matrix-tab matrix-tab-project';
  tab.id = `mtab-ws${wsId}`;
  tab.innerHTML = `${escapeHtml(name)} <button class="tab-close-x" title="Close workspace">✕</button>`;
  tab.querySelector('.tab-close-x').addEventListener('click', e => {
    e.stopPropagation();
    closeProjectWorkspace(wsId);
  });
  tab.addEventListener('click', () => switchMatrixTab(`ws${wsId}`));
  tabsEl.insertBefore(tab, addBtn);

  // Create subpanel
  const sub = document.createElement('div');
  sub.className = 'matrix-subpanel';
  sub.id = `msub-ws${wsId}`;

  const controls = document.createElement('div');
  controls.className = 'matrix-controls';
  controls.innerHTML = `
    <span style="font-family:var(--font-mono);font-size:10px;color:var(--data-teal);flex:1;
      overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">${escapeHtml(path)}</span>
    <button class="data-btn-sm blue" data-matrix-graph-only onclick="fitMatrix()">FIT</button>
    <button class="data-btn-sm orange" data-matrix-graph-only onclick="zoomMatrix(1.4)">+</button>
    <button class="data-btn-sm orange" data-matrix-graph-only onclick="zoomMatrix(0.7)">−</button>
  `;
  sub.appendChild(controls);

  const graphDiv = document.createElement('div');
  graphDiv.id = `ws-graph-${wsId}`;
  graphDiv.className = 'matrix-file-content';
  graphDiv.dataset.fileGraph = '';
  sub.appendChild(graphDiv);

  // Insert subpanel into the matrix panel area
  const msub_computer = document.getElementById('msub-computer');
  msub_computer.parentElement.appendChild(sub);

  loadProjectGraph(wsId, path, projectNodes || []);
}

function loadProjectGraph(wsId, path, nodes) {
  const container = document.getElementById(`ws-graph-${wsId}`);
  if (!container) return;

  const rootName = path.split(/[/\\]/).pop() || 'PROJECT';
  const rootId = `ws${wsId}-root`;
  const d3nodes = [{ id: rootId, label: rootName, type: 'core', r: 18, hub: true, path }];
  const d3links = [];

  // Track the last dir node seen at each depth so files link to their parent
  const parentAtDepth = { 0: rootId };

  nodes.slice(0, 300).forEach((n, i) => {
    const nid = `ws${wsId}-n${i}`;
    const ftype = n.type === 'dir' ? 'folder' : _miniFileType(n.name);
    d3nodes.push({
      id: nid, label: n.name, type: ftype,
      r: n.type === 'dir' ? 10 : 6, hub: n.type === 'dir', path: n.path,
    });
    const parentId = parentAtDepth[n.depth - 1] || rootId;
    d3links.push({ source: parentId, target: nid, w: n.depth <= 1 ? 1.5 : 1 });
    if (n.type === 'dir') parentAtDepth[n.depth] = nid;
  });

  renderComputerGraph(d3nodes, d3links, path, container);
}

function _setMainPaneProject(wsId, name, path) {
  const header = document.getElementById('pane-main-header');
  if (!header) return;

  // The main pane's crew dropdown stays driven by MAIN_CHAT_CREW even when a
  // project is loaded — its onchange still routes through setPaneCrew('main', ...).
  header.innerHTML = `
    <span class="pane-name">${name.toUpperCase()}</span>
    <span class="pane-path">${path}</span>
    <select class="pane-crew-select" id="pane-crew-main"
            title="Agent for this chat window"
            onchange="setPaneCrew('main', this.value)">${_crewSelectOptionsHTML(MAIN_CHAT_CREW)}</select>
    ${_windowProviderSelectHTML(wsId)}
    ${_windowEffortSelectHTML(wsId)}
    ${_detailControlHTML('main')}
    <button class="chat-pane-close">✕ CLOSE</button>
  `;
  header.querySelector('.chat-pane-close').addEventListener('click', () => closeProjectWorkspace(wsId));
  header.classList.remove('hidden');
  _populateWindowProviderSelect(wsId);
  _populateWindowEffortSelect(wsId);
  globalThis.PaneStatus?.refreshAll();   // the rebuilt header lost its status badge

  // Announce in main chat
  const winEl = document.getElementById('chat-window');
  if (winEl) {
    appendMessage('data', `Project workspace initialized for **${name}**. I am now monitoring \`${path}\` and will read files on demand. How may I assist you with this project, Captain?`);
  }
}

function addChatPane(wsId, name, path) {
  const wrapper = document.getElementById('chats-wrapper');
  const pane = document.createElement('div');
  pane.className = 'chat-pane';
  pane.id = `pane-ws${wsId}`;

  const inputId = `pane-input-ws${wsId}`;
  const paneKey = `ws${wsId}`;
  const trayId = _trayIdForPane(paneKey);
  const fileInputId = _fileInputIdForPane(paneKey);
  const ws = _workspaces.get(wsId);
  const paneCrew = ws?.crew || MAIN_CHAT_CREW;
  pane.innerHTML = `
    <div class="chat-pane-header" id="pane-ws${wsId}-header">
      <span class="pane-name">${name.toUpperCase()}</span>
      <span class="pane-path">${path}</span>
      ${_crewSelectHTML(`ws${wsId}`, paneCrew)}
      ${_windowProviderSelectHTML(wsId)}
      ${_windowEffortSelectHTML(wsId)}
      ${_detailControlHTML(`ws${wsId}`)}
      <button class="chat-pane-close">✕ CLOSE</button>
    </div>
    <div class="chat-window" id="chat-win-ws${wsId}"></div>
    <div class="chat-input-area">
      <!-- Drag up/down to resize this pane's prompt box. Height persists per project. -->
      <div class="input-resize-handle" id="pane-resizer-ws${wsId}"
           title="Drag to resize the prompt area" role="separator"
           aria-orientation="horizontal"></div>
      <div class="attachment-tray" id="${trayId}" hidden></div>
      <div class="input-row">
        <div class="input-prefix">CAPTAIN ›</div>
        <div class="input-wrapper has-attach">
          <textarea class="data-input" id="${inputId}" rows="2"
            placeholder="${name} — type or use voice..."
            onfocus="setActiveInput(this.id)"></textarea>
          <div class="input-right-btns">
            <button class="dictate-btn" data-target-input="${inputId}" onclick="toggleDictation(this)" title="Dictate to text box">🎙</button>
            <button class="attach-btn" type="button"
                    onclick="document.getElementById('${fileInputId}').click()"
                    title="Attach files (images, PDFs, text, audio)">+</button>
            <input type="file" id="${fileInputId}" multiple hidden
                   accept="image/*,application/pdf,audio/*,text/*,.md,.markdown,.py,.js,.ts,.jsx,.tsx,.json,.yaml,.yml,.toml,.html,.css,.sh,.bat,.ps1,.csv,.log,.mp3,.m4a,.m4r,.wav,.ogg,.webm,.aac,.flac,.opus"
                   onchange="handleAttachmentFiles(this.files, '${paneKey}'); this.value=''"/>
          </div>
        </div>
        <button class="send-btn" id="pane-send-ws${wsId}">TRANSMIT</button>
      </div>
    </div>
  `;

  pane.querySelector('.chat-pane-close').addEventListener('click', () => closeProjectWorkspace(wsId));
  pane.querySelector(`#${inputId}`).addEventListener('keydown', e => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); sendProjectMessage(wsId); }
  });
  pane.querySelector(`#pane-send-ws${wsId}`).addEventListener('click', () => sendProjectMessage(wsId));
  // Wire this pane's prompt-box resize handle. Persist height per project path
  // so reopening the same project restores its chosen size.
  _wireInputResizer(
    pane.querySelector(`#pane-resizer-ws${wsId}`),
    pane.querySelector(`#${inputId}`),
    `${_CHAT_INPUT_HEIGHT_KEY}:${path || `ws${wsId}`}`
  );

  wrapper.appendChild(pane);
  _populateWindowProviderSelect(wsId);
  _populateWindowEffortSelect(wsId);

  appendMessageToPane(
    document.getElementById(`chat-win-ws${wsId}`),
    'data',
    `Project workspace initialized for **${name}**. I am monitoring \`${path}\` and will read files on demand. How may I assist you with this project, Captain?`,
    paneCrew
  );
}

function closeMainPane() {
  // The pristine MAIN CHANNEL pane (no project loaded) is not in _workspaces,
  // so it has no wsId. Closing it just hides pane-main so the next open pane
  // becomes the leftmost ("first") window — the same promote behavior as
  // closing a rooted main pane. Never leave zero visible panes: if main is the
  // only one, do nothing (the button is hidden in that state anyway).
  const wrapper = document.getElementById('chats-wrapper');
  const visible = wrapper.querySelectorAll('.chat-pane:not([hidden])').length;
  if (visible <= 1) { addLog('Main channel is the only window — nothing to promote'); return; }
  // Stop any in-flight main-pane turn before closing — otherwise the bridge's
  // claude --print subprocess keeps running to completion in the background,
  // burning compute/quota on a response no window will read. stopData() aborts
  // the fetch AND tells the bridge to tree-kill this pane's CLI subprocess.
  if (isThinking) stopData();
  const mainPane = document.getElementById('pane-main');
  if (mainPane) mainPane.hidden = true;
  _showPaneHeaders(true);
  _updateChatGrid();
  addLog('Main channel closed — next window promoted');
}

function closeProjectWorkspace(wsId) {
  const ws = _workspaces.get(wsId);
  // Stop any in-flight turn BEFORE tearing down the pane. Without this the
  // frontend removes the window but the bridge's claude --print subprocess
  // (and its MCP node children) keep running to completion in the background —
  // computing output nobody will ever read and burning subscription quota.
  // Mirrors the Escape/Stop key handler's per-pane /stop call; the bridge
  // tree-kills only THIS pane's subprocess thanks to per-project tracking.
  if (ws?.isMain) {
    // The rooted main pane is driven by the global in-flight state.
    if (isThinking) stopData();
  } else if (ws?.isThinking && ws.abortController) {
    try { ws.abortController.abort(); } catch {}
    fetch(`${API_BASE}/stop`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        project_path: ws.path || '',
        pane_id:      _paneId(`ws${wsId}`),
      }),
    }).catch(() => {});
    ws.isThinking = false;
    ws.abortController = null;
  }
  _workspaces.delete(wsId);
  if (!ws?.isMain) globalThis.PaneStatus?.remove(`ws${wsId}`);

  const graph = document.getElementById(`ws-graph-${wsId}`);
  if (graph) { stopFileGraph(graph); _fileGraphStates.delete(graph); }
  document.getElementById(`mtab-ws${wsId}`)?.remove();
  document.getElementById(`msub-ws${wsId}`)?.remove();

  if (ws?.isMain) {
    // Reset the main pane header to the default no-project state so that if
    // the pane is restored later (next project load, or last pane closed)
    // it comes back clean instead of with a stale project name.
    const header = document.getElementById('pane-main-header');
    if (header) {
      header.innerHTML = `
        <span class="pane-name">MAIN CHANNEL</span>
        <span class="pane-path"></span>
        <select class="pane-crew-select" id="pane-crew-main"
                title="Agent for this chat window"
                onchange="setPaneCrew('main', this.value)">${_crewSelectOptionsHTML(MAIN_CHAT_CREW)}</select>
        <select class="pane-provider-select" id="main-provider-select"
                title="Model for the main chat"
                onchange="setMainProvider(this.value)"></select>
        <select class="pane-effort-select" id="main-effort-select"
                title="Reasoning effort for the main chat"
                onchange="setMainEffort(this.value)"></select>
        ${_detailControlHTML('main')}
        <button class="chat-pane-close" id="main-close-empty"
                style="display:none" title="Close — promote the next window"
                onclick="closeMainPane()">✕ CLOSE</button>
      `;
      header.classList.remove('hidden');
      _populateMainProviderSelect();
      _populateMainEffortSelect();
      _applyPaneStyleUI('main');
      globalThis.PaneStatus?.refreshAll();   // the rebuilt header lost its status badge
    }
    _mainProjectSet = false;
    fetch(`${API_BASE}/project`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: '' }),
    }).catch(() => {});
    renderMiniMatrix();

    // If there are other workspaces still open, fully hide the main pane so
    // the next pane visually becomes the leftmost ("first") pane. We hide
    // rather than remove because the static IDs inside pane-main (chat-window,
    // chat-input, send-btn) are referenced from many places — keeping the
    // DOM around lets us simply unhide it when a new project loads or when
    // every other pane is closed. (Project panes are still removed outright
    // in the else-branch below — they have unique per-workspace IDs.)
    const mainPane = document.getElementById('pane-main');
    if (mainPane && _workspaces.size > 0) mainPane.hidden = true;
  } else {
    document.getElementById(`pane-ws${wsId}`)?.remove();
    _pendingAttachmentsByPane.delete(`ws${wsId}`);
  }

  // Safety net — never leave the Captain with zero visible panes. If main
  // was hidden by a previous close and the last project pane just went
  // away, bring main back so there's always something to chat with.
  const wrapper = document.getElementById('chats-wrapper');
  const visibleCount = wrapper.querySelectorAll('.chat-pane:not([hidden])').length;
  if (visibleCount === 0) {
    const mainPane = document.getElementById('pane-main');
    if (mainPane) mainPane.hidden = false;
  }

  // Hide spawned-pane headers if only main pane remains and no project is set
  if (_workspaces.size === 0) _showPaneHeaders(false);
  _updateChatGrid();
  if (currentMatrixTab === `ws${wsId}`) switchMatrixTab('graph');

  addLog(`Workspace closed`);
}

async function sendProjectMessage(wsId) {
  const ws = _workspaces.get(wsId);
  // Dashboard slash commands run before the busy check so /stop, /model and
  // /new still work while this window is mid-reply (see slash_commands.js).
  const slashInput = document.getElementById(`pane-input-ws${wsId}`);
  const slashText = slashInput?.value.trim() || '';
  if (ws && slashText && globalThis.DashSlash?.handles(slashText)) {
    slashInput.value = '';
    globalThis.DashSlash.run({ wsId }, slashText);
    return;
  }
  if (!ws || ws.isThinking) return;
  const input = document.getElementById(`pane-input-ws${wsId}`);
  const text = input?.value.trim() || '';
  const paneKey = `ws${wsId}`;
  const paneBucket = _getPendingForPane(paneKey);
  // Allow sending with only attachments (no text) — matches main pane.
  if (!text && paneBucket.length === 0) return;
  const winEl = document.getElementById(`chat-win-ws${wsId}`);
  if (!winEl) return;

  // In-chat console (see _consoleIntercept) — sign-in/setup commands and input
  // for a waiting sign-in command never reach the AI.
  if (text && paneBucket.length === 0) {
    if (input) input.value = '';
    if (await _consoleIntercept(_paneConsoleCtx(wsId), text)) return;
  }

  // Snapshot + clear staged attachments now so a fast second submit
  // can't double-send them.
  const attachments = paneBucket.splice(0);
  _renderAttachmentTray(paneKey);

  if (input) input.value = '';
  ws.isThinking = true;
  const psKey = globalThis.PaneStatus?.keyForWs(wsId);
  globalThis.PaneStatus?.start(psKey);
  let psOutcome = null;   // status-badge outcome, settled in the finally block
  // Esc routes to whoever was last interacted with; sending counts.
  _lastActiveWsId = wsId;
  // Per-window abort controller so Esc on this pane only cancels THIS fetch.
  // Capture a local ref too — the watchdog needs a stable handle even if
  // ws.abortController gets nulled out by another code path mid-flight.
  const controller = new AbortController();
  ws.abortController = controller;
  // IDLE WATCHDOG (heartbeat-driven): a long Codex/Claude build can take
  // 30 + minutes, but a healthy worker is NEVER silent — the bridge streams
  // thinking lines, tool calls, and token chunks throughout, plus a
  // `: keepalive` SSE comment every 8 s when the runner is between events.
  // So we don't cap total elapsed time; we cap silence. If no bytes arrive
  // for IDLE_LIMIT_MS, the worker is dead (TCP drop, child crash, OS kill,
  // backgrounded-tab throttle) — abort. The timer is reset on every read.
  // 90 s = ~11 missed keepalives → definitely not just a slow tool call.
  let watchdogFired = false;
  const IDLE_LIMIT_MS = 90 * 1000;
  let idleTimer = null;
  const resetIdle = () => {
    if (idleTimer) clearTimeout(idleTimer);
    idleTimer = setTimeout(() => {
      watchdogFired = true;
      try { controller.abort(); } catch {}
    }, IDLE_LIMIT_MS);
  };
  playDataSound('transmit');
  let bubbleText = text;
  if (attachments.length) {
    const list = attachments.map(a => `📎 ${a.name}`).join('\n');
    bubbleText = text ? `${text}\n\n${list}` : list;
  }
  appendMessageToPane(winEl, 'user', bubbleText, ws.crew);
  const thoughtEl = _createPaneThoughtStream(winEl, ws.crew, ws);

  // Per-window role: when Data spawned this pane with an assignment, prepend
  // it to every message so the LLM stays in character across turns. The user
  // sees their plain text in the chat bubble — only the wire payload carries
  // the [Assignment: ...] prefix.
  const wireText = ws.role
    ? `[Assignment for this window: ${ws.role}]\n\n${text}`
    : text;

  let keptRunning = false;   // the user declined to replace a reply still running here
  try {
    resetIdle();
    const res = await _postChatStream({
        message:      wireText,
        project_path: ws.path,
        pane_id:      _paneId(`ws${wsId}`),   // per-tab tag: isolates this pane from sibling tabs, stable across reloads/restarts
        provider:     ws.provider,   // per-window model override
        effort:       ws.effort || '',   // per-window reasoning-effort override
        ..._paneStyleWire(`ws${wsId}`),  // per-window response-style dial
        ..._takeRedoWire(wsId),   // Try a stronger model
        crew:         ws.crew,       // per-window agent (officer persona)
        attachments,
        ..._buildPaneRoster(`ws${wsId}`),   // open_panes + self_pane for inter-pane comms
      }, controller.signal, resetIdle);
    if (!res) {
      // The user chose to let the running reply finish: nothing was sent.
      keptRunning = true;
      removeThinkingFromPane(winEl);
      appendMessageToPane(winEl, 'data', _KEPT_RUNNING_NOTE, ws.crew);
      if (input && !input.value.trim()) input.value = text;
    // Surface 400s (e.g. attachments + text-only provider) before stream parse.
    } else if (res.status === 400) {
      removeThinkingFromPane(winEl);
      let errMsg = `HTTP 400`;
      try { const j = await res.json(); if (j && j.error) errMsg = j.error; } catch {}
      appendMessageToPane(winEl, 'data', errMsg, ws.crew);
      playDataSound('error');
      psOutcome = { error: errMsg };
    } else if (!res.ok || !res.body) {
      removeThinkingFromPane(winEl);
      appendMessageToPane(winEl, 'data', offlineResponse(text), ws.crew);
      playDataSound('error');
      psOutcome = { error: `Bridge returned HTTP ${res.status}` };
    } else {
      // Stream the SSE response. Every chunk (event OR `: keepalive`) resets
      // the idle watchdog. Token events accumulate into one final bubble so
      // the pane UX matches the previous single-bubble behavior.
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let answer = '';
      let serverError = '';
      let streamDone = false;
      let paneMeta = null;
      let paneRoute = null;
      let loginInfo = null;   // `needs_login` payload when the CLI is signed out
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        resetIdle();  // ← heartbeat: any byte = worker still alive
        buffer += decoder.decode(value, { stream: true });
        const events = buffer.split('\n\n');
        buffer = events.pop();
        for (const eventStr of events) {
          if (!eventStr.trim() || eventStr.startsWith(':')) continue;  // skip keepalives
          let evType = 'message', evData = '';
          for (const line of eventStr.split('\n')) {
            if      (line.startsWith('event: ')) evType = line.slice(7).trim();
            else if (line.startsWith('data: '))  evData = line.slice(6).trim();
          }
          if (!evData) continue;
          try {
            const payload = JSON.parse(evData);
            if (evType === 'token')        answer += payload.text || '';
            else if (evType === 'thinking') _addThoughtLine(thoughtEl, payload.text);
            else if (evType === 'route')   { try { paneRoute = JSON.parse(payload.text); } catch { paneRoute = null; } _noteAutoEffort(wsId, paneRoute); }
            else if (evType === 'escalate') {
              let info = null;
              try { info = JSON.parse(payload.text); } catch { info = null; }
              if (answer) _markFirstTry(appendMessageToPane(winEl, 'data', answer, ws.crew), info);
              answer = '';
              paneMeta = null;
              _addThoughtLine(thoughtEl, (info && info.text) || 'Trying again with a stronger model');
            }
            else if (evType === 'meta')    { try { paneMeta = JSON.parse(payload.text); } catch { paneMeta = null; } }
            else if (evType === 'needs_login') { try { loginInfo = JSON.parse(payload.text); } catch { loginInfo = null; } }
            else if (evType === 'error')   { serverError = payload.text || ''; streamDone = true; }
            else if (evType === 'done')    streamDone = true;
          } catch { /* malformed SSE line, skip */ }
        }
        if (streamDone) { reader.cancel().catch(() => {}); break; }
      }
      const finalText = answer || serverError || offlineResponse(text);
      if (answer) {
        // Clean reply — dim the reasoning trail and let it linger ~2s.
        _finalizePaneThoughtStream(thoughtEl, paneMeta);
      } else {
        // No answer (error/empty) — pull the trail immediately, no fake history.
        removeThinkingFromPane(winEl);
      }
      const _replyEl = appendMessageToPane(winEl, 'data', finalText, ws.crew);
      if (answer) _attachUsageTag(_replyEl, paneMeta);
      if (answer) _attachRouteBadge(_replyEl, paneRoute,
        { pane: wsId, text, hasFiles: attachments.length > 0 });
      if (loginInfo) _renderLoginNeededCard(_paneConsoleCtx(wsId), loginInfo);
      psOutcome = loginInfo ? { needs: 'The model is signed out. Sign in to continue.' }
        : serverError ? { error: serverError }
        : answer ? { text: answer }
        : { error: 'The reply ended with no text' };
      if (streamDone && answer) {
        playDataSound('receive');
        addLog(`[${ws.name}] ${crewLabel(ws.crew)} responded`);
      } else {
        playDataSound('error');
      }
    }
  } catch {
    removeThinkingFromPane(winEl);
    // Distinguish an idle-watchdog abort (worker went silent — likely dead)
    // from a user Esc or bridge-offline failure, so the Captain knows the
    // pane stalled rather than thinking the bridge is offline.
    const msg = watchdogFired
      ? `⏱ Worker stalled — no output for ${IDLE_LIMIT_MS / 1000}s. The CLI process likely crashed. The pane is unlocked; try resending, or check the bridge logs.`
      : offlineResponse(text);
    appendMessageToPane(winEl, 'data', msg, ws.crew);
    playDataSound('error');
    psOutcome = { error: watchdogFired ? 'Worker stalled with no output and was aborted'
                                       : 'No reply arrived (bridge offline or request failed)' };
    if (watchdogFired) addLog(`[${ws.name}] Worker went silent — aborted by idle watchdog`);
  } finally {
    // GUARANTEED cleanup — runs on success, error, abort, and watchdog fire.
    // The previous version reset state OUTSIDE the try, so if the await ever
    // resolved to neither value nor exception, the pane locked permanently.
    if (idleTimer) clearTimeout(idleTimer);
    ws.isThinking = false;
    ws.abortController = null;
    if (keptRunning) globalThis.PaneStatus?.stopped(psKey);
    else globalThis.PaneStatus?.finish(psKey, psOutcome || { error: 'The reply ended with no text' });
    fetchVitals();
  }
}

// ═══════════════════════════════════════════════════════════
// UI EVENTS — bridge → dashboard side channel
// Lets Data's tools push commands to the UI (e.g. spawn N project
// windows). Frontend polls /ui_events every ~1.5s and dispatches.
// ═══════════════════════════════════════════════════════════
// Stable per-tab client id so the bridge can keep a private event queue for
// THIS dashboard instead of a single shared deque that concurrent tabs would
// race to drain. Persisted in sessionStorage so a reload reuses the same id
// (one tab == one client); each separate tab/window gets its own.
const _UI_CLIENT_ID = (() => {
  try {
    let id = sessionStorage.getItem('dataUiClientId');
    if (!id) {
      id = (crypto?.randomUUID?.() ||
            `c${Date.now()}-${Math.random().toString(36).slice(2)}`);
      sessionStorage.setItem('dataUiClientId', id);
    }
    return id;
  } catch (_) {
    return `c${Date.now()}-${Math.random().toString(36).slice(2)}`;
  }
})();

async function _pollUiEvents() {
  try {
    const res = await fetch(`${API_BASE}/ui_events?client_id=${encodeURIComponent(_UI_CLIENT_ID)}`);
    const { events } = await res.json();
    for (const evt of (events || [])) _handleUiEvent(evt);
  } catch (e) { /* bridge offline — silent */ }
}
setInterval(_pollUiEvents, 1500);

// Scoped events belong to one exact conversation. A folder or stale pane key
// cannot identify an owner, even when only one chat currently uses that folder.
function _resolvePaneTarget(paneKey) {
  if (paneKey != null && typeof paneKey !== 'string') return null;
  const key = (paneKey || '').trim().toLowerCase();
  let hasMain = false;
  for (const [id, ws] of _workspaces.entries()) {
    if (ws.isMain) hasMain = true;
    if (key ? key !== _paneCompositeKey(id, ws) : !ws.isMain) continue;
    const isMain = !!ws.isMain;
    const container = document.getElementById(isMain ? 'pane-main' : `pane-ws${id}`);
    const winEl = document.getElementById(isMain ? 'chat-window' : `chat-win-ws${id}`);
    if (!winEl || container?.hidden) return null;
    return { wsId: id, ws, isMain, winEl };
  }
  // The initial main chat has a pane ID before it has a project workspace.
  if (!hasMain && (!key || key === `::${_paneId('main').toLowerCase()}`)) {
    const winEl = document.getElementById('chat-window');
    if (winEl && !document.getElementById('pane-main')?.hidden) {
      return { wsId: null, ws: null, isMain: true, winEl };
    }
  }
  return null;
}

// ── Background jobs: the automatic report-back ───────────────────────
// A long command the bridge started on the assistant's behalf (installer,
// build, test run, scrape) has exited. The bridge pushes a `job_finished` UI
// event, and also keeps the report as "pending" on disk until the dashboard
// acknowledges it, so a tab that was closed or reloading when the job ended
// still gets told. Each report renders once, in the chat window that started
// the job, and is acknowledged only after it is actually shown.

// Return false when the owning window is unavailable or ambiguous, so the
// report stays pending instead of landing in another conversation.
function _postToPane(paneKey, text) {
  const live = _resolvePaneTarget(paneKey);
  if (!live) return false;
  if (live.isMain) appendMessage('data', text);
  else appendMessageToPane(live.winEl, 'data', text, live.ws?.crew);
  globalThis.PaneStatus?.pushed(globalThis.PaneStatus.keyForBridgePane(paneKey));
  return true;
}

function _fmtDuration(secs) {
  secs = Math.max(0, Math.round(Number(secs) || 0));
  if (secs < 60) return `${secs}s`;
  const m = Math.floor(secs / 60), s = secs % 60;
  if (m < 60) return s ? `${m}m ${s}s` : `${m}m`;
  const h = Math.floor(m / 60);
  return `${h}h ${m % 60}m`;
}

// Desktop notification so the Captain is told even with the tab in the
// background. Silently no-ops if permission was never granted.
function _notifyDesktop(title, body, tag) {
  try {
    if (!('Notification' in window)) return;
    // `tag` lets the OS collapse duplicates the way _seenJobReports collapses
    // chat bubbles, so a replayed report cannot stack a second toast.
    const opts = { body, icon: 'favicon.ico' };
    if (tag) opts.tag = tag;
    if (Notification.permission === 'granted') {
      new Notification(title, opts);
    } else if (Notification.permission !== 'denied') {
      Notification.requestPermission().then(perm => {
        if (perm === 'granted') new Notification(title, opts);
      });
    }
  } catch (e) { /* notifications unavailable; the chat message still landed */ }
}

const _seenJobReports = new Set();
const _unroutedJobReports = new Set();
function _renderJobFinished(p) {
  if (!p || !p.id) return false;
  // A report reaches us by two channels: the live push, and the /jobs/pending
  // replay for when this tab was closed. Render once, then tell the bridge it
  // was delivered so the replay channel does not repeat it on the next load.
  if (_seenJobReports.has(p.id)) return false;
  const ok       = p.status === 'ok';
  const orphaned = p.status === 'orphaned';
  const icon = ok ? '✅'
             : p.status === 'cancelled' ? '⏹'
             : orphaned ? '⚠️' : '❌';
  const label = p.label || p.id;
  const out   = (p.stdout || '').trim();
  const err   = (p.stderr || '').trim();

  // An orphaned job was still running when the bridge restarted, so its exit
  // code and duration are genuinely unknown. Printing "exit null, 0s" would
  // read like a zero-second failure, which is actively misleading.
  let head, metaBits = [`\`${p.status}\``];
  if (orphaned) {
    head = `${icon} **Background job interrupted: ${label}**`;
    metaBits.push('outcome unknown, the bridge restarted while it was running');
  } else {
    head = `${icon} **Background job finished: ${label}**`;
    if (p.exit_code !== null && p.exit_code !== undefined) metaBits.push(`exit ${p.exit_code}`);
    if (p.duration !== null && p.duration !== undefined) metaBits.push(_fmtDuration(p.duration));
  }

  // Fence commands and output in a run of backticks longer than any inside
  // them, so content containing ``` cannot break out of the code block.
  const fence = (s) => {
    const longest = Math.max(0, ...String(s).match(/`+/g)?.map(m => m.length) || [0]);
    const bars = '`'.repeat(Math.max(3, longest + 1));
    return `${bars}\n${s}\n${bars}`;
  };

  let body = `${head}\n\n${metaBits.join(' · ')}\n\n${fence(p.command || '')}\n`;
  if (out) body += `\n**Output**\n${fence(out.slice(-1800))}\n`;
  if (err) body += `\n**Errors**\n${fence(err.slice(-1000))}\n`;
  if (!out && !err) body += `\n(no output)\n`;
  if (p.log_path) body += `\nFull log: \`${p.log_path}\``;
  if (!_postToPane(p.pane, body)) {
    if (!_unroutedJobReports.has(p.id)) {
      _unroutedJobReports.add(p.id);
      addLog(`Job report waiting for its original chat: ${label} (${p.id})`);
      _notifyDesktop(`Job ${p.status}: ${label}`,
        'The original chat is unavailable or ambiguous. The report is saved in background jobs.', p.id);
    }
    return false;
  }
  _unroutedJobReports.delete(p.id);
  _seenJobReports.add(p.id);
  // Acknowledge live and replayed reports only after successful delivery.
  fetch(`${API_BASE}/jobs/${encodeURIComponent(p.id)}/ack`, { method: 'POST' })
    .catch(() => { /* A failed acknowledgement leaves the durable report pending. */ });
  addLog(`Job ${p.status}: ${label}`);
  playDataSound(ok ? 'doorbell' : 'error');
  _notifyDesktop(
    ok ? `Job finished: ${label}`
       : orphaned ? `Job interrupted: ${label}` : `Job FAILED: ${label}`,
    (out || err || '').slice(0, 180) || metaBits.join(' · '),
    p.id);
  return true;
}

// Replay job reports the dashboard missed. UI events live in a short
// in-memory queue on the bridge; if this tab was closed when a job finished,
// the report would be lost. The bridge keeps finished jobs flagged
// un-announced until their owner renders them, so ask on load and whenever
// the tab returns to the foreground.
async function _replayMissedJobReports() {
  try {
    const res = await fetch(`${API_BASE}/jobs/pending`);
    if (!res.ok) return;
    const { reports } = await res.json();
    for (const r of (reports || [])) {
      if (_renderJobFinished(r)) addLog(`Replayed missed job report: ${r.label || r.id}`);
    }
  } catch (e) { /* bridge offline; it will replay on the next load */ }
}

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') _replayMissedJobReports();
});

// Catch up on anything that finished while this tab was away.
setTimeout(_replayMissedJobReports, 2500);
// Another dashboard tab can drain the live event first. Unacknowledged job
// reports stay available until their owning pane actually renders them.
setInterval(() => {
  if (document.visibilityState === 'visible') _replayMissedJobReports();
}, 15000);

// Point an existing chat pane (main or secondary) at a new project folder.
// Shared by the bridge's project_rooted event (the assistant's set_project_path
// marker) and the PROJECT button's changePaneProject(). `nodes` is the scanned
// file tree for the new folder (optional).
function _applyPaneReroot(wsId, ws, newPath, newName, nodes) {
  const isMain = !!ws?.isMain;

  // 1. Update the in-memory workspace so the next /chat request
  //    sends the NEW project_path rather than the old one.
  ws.path = newPath;
  ws.name = newName;
  if (Array.isArray(nodes)) ws.projectNodes = nodes;

  // 2. Refresh the pane header. The main pane's header has a fixed id;
  //    secondary panes use the per-workspace id pattern.
  const header = document.getElementById(isMain ? 'pane-main-header' : `pane-ws${wsId}-header`);
  if (header) {
    const nameEl = header.querySelector('.pane-name');
    const pathEl = header.querySelector('.pane-path');
    if (nameEl) nameEl.textContent = newName.toUpperCase();
    if (pathEl) pathEl.textContent = newPath;
  }

  // 3. Refresh the matrix tab label (preserves the close button).
  const tab = document.getElementById(`mtab-ws${wsId}`);
  if (tab) {
    const closeBtn = tab.querySelector('.tab-close-x');
    tab.textContent = newName + ' ';
    if (closeBtn) tab.appendChild(closeBtn);
  }

  // 4. Refresh the path label inside the matrix subpanel controls.
  const sub = document.getElementById(`msub-ws${wsId}`);
  if (sub) {
    const pathSpan = sub.querySelector('.matrix-controls span');
    if (pathSpan) pathSpan.textContent = newPath;
  }

  // 5. Rebuild the d3 project graph for the matrix tab with new nodes.
  if (Array.isArray(nodes)) loadProjectGraph(wsId, newPath, nodes);

  // 6. Refresh the project mini-matrix only when the re-root affected main,
  //    otherwise we would overwrite main's tree with a secondary pane's nodes.
  if (isMain && Array.isArray(nodes)) renderProjectMiniMatrix(nodes, newPath);
}

// PROJECT button (next to + NEW CHAT): pick a folder and re-root the chat
// window the user was last typing in, instead of opening a new window.
// The pristine MAIN CHANNEL (no project yet) simply adopts the folder.
async function changePaneProject() {
  const wsId = _lastActiveWsId;   // null = main pane
  let ws = null;
  if (wsId !== null) {
    ws = _workspaces.get(wsId) || null;
  } else {
    for (const w of _workspaces.values()) { if (w.isMain) { ws = w; break; } }
  }
  const busy = ws ? (ws.isMain ? isThinking : ws.isThinking) : (wsId === null && isThinking);
  if (busy) { addLog('Wait for this window to finish its reply before changing its project'); return; }

  let picked = '';
  try {
    const r = await fetch(`${API_BASE}/browse`, { method: 'POST' });
    picked = (await r.json()).path || '';
  } catch (e) {
    addLog('Browse failed. Bridge offline?');
    return;
  }
  if (!picked) return;   // dialog cancelled

  // Main pane with no project loaded yet: same flow as the first folder pick.
  if (!ws) {
    playDataSound('engage');
    openProjectWorkspace(picked);
    return;
  }

  // Scan the new folder. The main pane owns the bridge's global cwd, so it
  // registers for real; secondary panes register_only (global cwd untouched).
  let data;
  try {
    const res = await fetch(`${API_BASE}/project`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: picked, register_only: !ws.isMain }),
    });
    data = await res.json();
  } catch (e) {
    addLog('Could not load project: ' + e.message);
    return;
  }
  if (data.error) { addLog('Project error: ' + data.error); return; }

  const newPath = data.path || picked;
  const newName = newPath.split(/[/\\]/).filter(Boolean).pop() || newPath;
  const targetWsId = ws.isMain ? _mainWsId() : wsId;
  _applyPaneReroot(targetWsId, ws, newPath, newName, data.nodes);
  playDataSound('engage');
  addLog(`Rooted ${ws.isMain ? 'main pane' : `pane ${newName}`} → ${newName}`);
  const note = `Folder changed to **${newName}**. \`${newPath}\``;
  const win = ws.isMain ? null : document.getElementById(`chat-win-ws${wsId}`);
  if (win) appendMessageToPane(win, 'data', note, ws.crew);
  else appendMessage('data', note);
}

function _mainWsId() {
  for (const [id, w] of _workspaces.entries()) { if (w.isMain) return id; }
  return null;
}

function _handleUiEvent(evt) {
  if (evt.type === 'spawn_workspaces') {
    if (!_resolvePaneTarget(evt.payload?.pane)) return;
    _spawnWorkspacesFromEvent(evt.payload?.workspaces || []);
  } else if (evt.type === 'project_rooted') {
    const p = evt.payload || {};
    const newPath = p.path || '';
    const newName = p.name || (newPath.split(/[/\\]/).pop()) || '(unknown)';
    const target = _resolvePaneTarget(p.pane);
    if (!target) return;
    const { wsId: targetWsId, ws: targetWs, isMain: targetIsMain } = target;

    addLog(`Rooted ${targetIsMain ? 'main pane' : `pane ${targetWs?.name || targetWsId}`} → ${newName}`);
    playDataSound('engage');
    // Always drop a visible confirmation bubble in the chat that asked. The
    // LLM's own post-marker confirmation often gets cut off by the backstop
    // kill (or never streams at all if the model jumped into another tool
    // call), so this guarantees the Captain sees what happened — and in the
    // window they were typing in, not always the main one.
    const confirmation = `Folder changed to **${newName}**. \`${newPath}\``;
    if (targetIsMain) appendMessage('data', confirmation);
    else appendMessageToPane(target.winEl, 'data', confirmation, targetWs?.crew);

    // The initial main chat needs a workspace when its first project opens.
    if (!targetWs && newPath) {
      openProjectWorkspace(newPath);
      return;
    }

    if (targetWs && newPath) _applyPaneReroot(targetWsId, targetWs, newPath, newName, p.nodes);
  } else if (evt.type === 'ask_options') {
    _renderAskOptions(evt.payload || {});
  } else if (evt.type === 'pane_message') {
    _deliverPaneMessage(evt.payload || {});
  } else if (evt.type === 'job_started') {
    // Quiet: the Captain already saw the assistant say it started the job.
    const p = evt.payload || {};
    addLog(`Job started: ${p.label || p.id}`);
  } else if (evt.type === 'job_finished') {
    _renderJobFinished(evt.payload || {});
  } else if (evt.type === 'job_narrated') {
    const p = evt.payload || {};
    if ((p.text || '').trim()) _postToPane(p.pane, p.text.trim());
  } else {
    addLog(`Unknown UI event: ${evt.type}`);
  }
}

// ── ask_options — the assistant poses a clickable choice in the chat ──
// Emitted via an <<ask_options>> marker when a decision is the Captain's to
// make; the bridge forwards it here. We render the question with option
// buttons in the pane that asked. Tapping one (or typing via "Other…") sends
// it as the Captain's next message, so the conversation continues in place.
function _renderAskOptions(payload) {
  const question = (payload.question || '').trim();
  const options  = Array.isArray(payload.options) ? payload.options : [];
  if (!question || !options.length) return;

  const target = _resolvePaneTarget(payload.pane);
  if (!target) return;
  const { wsId: targetWsId, ws: targetWs, isMain: targetIsMain, winEl: chatWin } = target;

  playDataSound('doorbell');

  const crewId = targetIsMain ? MAIN_CHAT_CREW : (targetWs?.crew || MAIN_CHAT_CREW);
  const card = document.createElement('div');
  card.className = 'chat-message data ask-options-card';
  const optBtns = options.map((o, i) =>
    `<button class="ask-opt-btn" data-idx="${i}">${escapeHtml(o)}</button>`).join('');
  card.innerHTML = `
    <div class="avatar">${_crewAvatar(crewId)}</div>
    <div class="bubble ask-options-bubble">
      <div class="ask-options-q">${escapeHtml(question)}</div>
      <div class="ask-options-row">
        ${optBtns}
        <button class="ask-opt-btn ask-opt-other">✎ Other…</button>
      </div>
    </div>`;

  card.querySelectorAll('.ask-opt-btn').forEach(btn => {
    btn.addEventListener('click', () => {
      if (card.classList.contains('answered')) return;
      if (btn.classList.contains('ask-opt-other')) {
        _focusPaneInput(targetWsId, targetIsMain);
        return;
      }
      _answerAskOptions(card, options[parseInt(btn.dataset.idx, 10)], targetWsId, targetIsMain);
    });
  });

  const wasPinned = _isPinnedToBottom(chatWin);
  chatWin.appendChild(card);
  if (wasPinned) chatWin.scrollTop = chatWin.scrollHeight;
  addLog(`Asking: ${question.substring(0, 40)}…`);
  globalThis.PaneStatus?.ask(globalThis.PaneStatus.keyForWs(targetIsMain ? null : targetWsId), question);
}

function _answerAskOptions(card, choice, wsId, isMain) {
  card.classList.add('answered');
  card.querySelectorAll('.ask-opt-btn').forEach(b => {
    b.disabled = true;
    if (b.textContent === choice) b.classList.add('chosen');
  });
  if (isMain || wsId == null) {
    const input = document.getElementById('chat-input');
    if (input) input.value = choice;
    sendMessage();
  } else {
    const input = document.getElementById(`pane-input-ws${wsId}`);
    if (input) input.value = choice;
    sendProjectMessage(wsId);
  }
}

function _focusPaneInput(wsId, isMain) {
  const id = (isMain || wsId == null) ? 'chat-input' : `pane-input-ws${wsId}`;
  document.getElementById(id)?.focus();
}

async function _spawnWorkspacesFromEvent(specs) {
  if (!specs.length) return;
  playDataSound('doorbell');
  addLog(`Spawning ${specs.length} project window(s) on Data's order...`);
  for (const spec of specs) {
    const wsId = await openProjectWorkspace(spec.path, { forceNewPane: true });
    if (!wsId) {
      addLog(`Could not open ${spec.path}`);
      continue;
    }
    const ws = _workspaces.get(wsId);
    if (!ws) continue;

    // Pin the provider this window will use
    ws.provider = spec.provider;
    ws.role     = spec.role;
    _populateWindowProviderSelect(wsId);
    _populateWindowEffortSelect(wsId);

    // Drop the role briefing into the pane chat so the Captain (and the LLM
    // when the user sends a follow-up) sees the assignment up front.
    const briefing =
      `**ASSIGNMENT** — *${spec.role}*\n\n` +
      `This window is running **${spec.provider}**. ` +
      `Every message you send here will be prefixed with this assignment so I stay in role.`;
    if (ws.isMain) {
      appendMessage('data', briefing);
    } else {
      const winEl = document.getElementById(`chat-win-ws${wsId}`);
      if (winEl) appendMessageToPane(winEl, 'data', briefing, ws.crew);
    }
  }
}

// ═══════════════════════════════════════════════════════════
// INTER-PANE MESSAGING — panes hand work to one another
// A pane's model emits a <<send_to_pane>> marker; the bridge relays it as a
// `pane_message` UI event. The frontend (authority on which panes are open)
// resolves the target, drops the message into that pane, and auto-submits it
// so the officer there acts on it — and can reply back the same way.
// ═══════════════════════════════════════════════════════════
function _paneBase(id, w) { return w.isMain ? 'main' : `ws${id}`; }

// Composite history key path::pane_id (lowercased) — mirrors _history_key on
// the backend so the same pane resolves identically on both sides.
function _paneCompositeKey(id, w) {
  const wsPath = (w.path || '').trim().toLowerCase();
  return `${wsPath}::${_paneId(_paneBase(id, w)).toLowerCase()}`;
}

// Window numbers follow the visible grid, including a main chat with no project.
// Stable pane IDs still identify the same conversation after a rearrangement.
function _orderedPanes() {
  const wrapper = document.getElementById('chats-wrapper');
  if (!wrapper) return [];
  const byPane = new Map([..._workspaces.entries()].map(([id, w]) =>
    [w.isMain ? 'pane-main' : `pane-ws${id}`, [id, w]]));
  const entries = [...wrapper.querySelectorAll('.chat-pane:not([hidden])')]
    .map(pane => byPane.get(pane.id) || (pane.id === 'pane-main'
      ? [null, { isMain: true, name: 'Main Channel', provider: _lastKnownActiveProvider }]
      : null)).filter(Boolean);
  return entries.map(([id, w], i) => ({
    wsId: id, w, index: i + 1,
    paneId: _paneId(_paneBase(id, w)),
    key: _paneCompositeKey(id, w),
    name: w.isMain
      ? (w.name || 'Main Channel')
      : (w.name || (w.path || '').split(/[/\\]/).pop() || `Window ${i + 1}`),
    path: w.path || '', provider: w.provider || '', isMain: !!w.isMain,
  }));
}

// Roster + self tag folded into every chat body so the backend can tell the
// model which siblings it may address with <<send_to_pane>>.
function _buildPaneRoster(selfBase) {
  return {
    open_panes: _orderedPanes().map(p => ({
      index: p.index, name: p.name, path: p.path,
      provider: p.provider, is_main: p.isMain, pane_id: p.paneId,
    })),
    self_pane: _paneId(selfBase),
  };
}

// Resolve a model-supplied `to` string to an open pane (or null). Accepts a
// folder name, a window number, "main", "the other window" (when 2 panes), a
// pane_id echo, or a substring of a name/path.
function _resolveTargetPane(toStr, fromKey) {
  const ordered = _orderedPanes();
  if (!ordered.length) return null;
  let q = (toStr || '').trim().toLowerCase().replace(/^["'`]+|["'`]+$/g, '').trim();
  if (!q) return null;
  const from = (fromKey || '').toLowerCase();
  // 1. exact pane_id or composite-key echo
  for (const p of ordered) if (q === p.paneId.toLowerCase() || q === p.key) return p;
  // An unavailable exact identity must never become a name or window number.
  if (q.includes('::') || /^s\S*-(?:main|ws\d+)$/.test(q)) return null;
  // 2. main channel
  if (/^(the\s+)?(main|main channel|main pane|computer|the computer)$/.test(q)) {
    const m = ordered.find(p => p.isMain); if (m) return m;
  }
  // 3. window / pane number
  const num = q.match(/^(?:(?:window|win|ws|pane|#|number|no\.?)\s*)?(\d{1,3})$/);
  if (num) { const byIdx = ordered.find(p => p.index === parseInt(num[1], 10)); if (byIdx) return byIdx; }
  // 4. "the other window" — unambiguous only with exactly two panes
  if (/^(the\s+)?other(\s+(window|pane|one))?$/.test(q) && ordered.length === 2) {
    const other = ordered.find(p => p.key !== from); if (other) return other;
  }
  // 5. exact name or folder basename
  const exact = ordered.filter(p => {
    const base = (p.path.split(/[/\\]/).pop() || '').toLowerCase();
    return q === p.name.toLowerCase() || q === base;
  });
  if (exact.length) return exact.length === 1 ? exact[0] : null;
  // 6. substring fallback on name / path
  const partial = ordered.filter(p =>
    p.name.toLowerCase().includes(q) || p.path.toLowerCase().includes(q));
  return partial.length === 1 ? partial[0] : null;
}

function _senderFromKey(fromKey) {
  const from = (fromKey || '').toLowerCase();
  const s = _orderedPanes().find(p => p.key === from);
  if (s) return { name: s.name, index: s.index, isMain: s.isMain };
  const base = ((fromKey || '').split('::')[0] || '').split(/[/\\]/).pop();
  return { name: base || 'another pane', index: null, isMain: false };
}

function _renderInPane(target, text) {
  const live = _resolvePaneTarget(target.key);
  if (!live) return false;
  if (live.isMain) appendMessage('data', text);
  else appendMessageToPane(live.winEl, 'data', text, live.ws?.crew);
  return true;
}

// Push text into a pane's input and fire its send. Main queues internally when
// busy (no drop); project panes bail while thinking, so we retry briefly.
function _submitToPane(target, text, attempt) {
  attempt = attempt || 0;
  // A busy pane can close or change projects before a queued retry runs.
  if (!_resolvePaneTarget(target.key)) return;
  if (target.isMain) {
    const input = document.getElementById('chat-input');
    if (input) input.value = text;
    sendMessage();
    return;
  }
  const ws = _workspaces.get(target.wsId);
  const input = document.getElementById(`pane-input-ws${target.wsId}`);
  if (!ws || !input) return;
  if (ws.isThinking) {
    if (attempt >= 20) {   // ~30s of retries, then give up rather than hang
      _renderInPane(target, `⏳ Held an inter-pane message but this pane stayed busy — dropping it. The sender can resend.`);
      return;
    }
    setTimeout(() => _submitToPane(target, text, attempt + 1), 1500);
    return;
  }
  input.value = text;
  sendProjectMessage(target.wsId);
}

function _deliverPaneMessage(payload) {
  const to = payload?.to || '';
  const message = payload?.message || '';
  const fromKey = payload?.from_key || '';
  if (!to || !message) return;

  // Multi-tab safety: sender and target live in the SAME dashboard instance.
  // Only the tab that owns the sending pane should deliver; if this tab has no
  // such pane, another tab does — ignore to avoid double/mis-delivery.
  if (fromKey && !_orderedPanes().some(p => p.key === fromKey.toLowerCase())) return;

  const sender = _senderFromKey(fromKey);
  const target = _resolveTargetPane(to, fromKey);

  // Unresolved, or a pane addressing itself → note back to the SENDER so its
  // model can retry with a valid address.
  if (!target || target.key === fromKey.toLowerCase()) {
    const openList = _orderedPanes()
      .map(p => `• "${p.name}" (window ${p.index}${p.isMain ? ', main' : ''})`).join('\n');
    const why = (target && target.key === fromKey.toLowerCase())
      ? `A pane cannot message itself.`
      : `I could not identify one open pane matching "${to}". Use its exact pane ID or window number.`;
    const senderPane = _orderedPanes().find(p => p.key === fromKey.toLowerCase());
    const note = `📨 **Undeliverable** — ${why}\n\nOpen panes right now:\n${openList}`;
    if (senderPane) _renderInPane(senderPane, note); else appendMessage('data', note);
    playDataSound('error');
    addLog(`Inter-pane message to "${to}" undeliverable`);
    return;
  }

  const fromName = sender.isMain ? 'the main channel' : `the "${sender.name}" pane`;
  const idxTag = sender.index ? ` (window ${sender.index})` : '';
  if (!_renderInPane(target, `Incoming from ${fromName}${idxTag}. Relaying to this chat.`)) return;

  const replyName = fromKey || (sender.isMain ? 'main' : sender.name);
  const submitText =
    `[📨 Inter-pane message from ${fromName}${idxTag}. Treat this as a request from a teammate officer. `
    + `If you need to reply, emit a <<send_to_pane>> marker addressed to "${replyName}".]\n\n${message}`;
  _submitToPane(target, submitText);
  playDataSound('doorbell');
  addLog(`Relayed message → ${target.isMain ? 'main channel' : `"${target.name}"`} (window ${target.index})`);
}

function appendMessageToPane(winEl, role, text, crewId) {
  const msg = document.createElement('div');
  msg.className = `chat-message ${role}`;
  const isData = role === 'data';
  const crew = crewId || 'data';
  const avatar = isData ? _crewAvatar(crew) : 'C';
  const sender = isData ? _crewSender(crew) : 'CAPTAIN';
  const ts = new Date().toLocaleTimeString('en-US', { hour12: false });
  msg.innerHTML = `
    <div class="avatar">${avatar}</div>
    <div class="bubble">
      ${isData ? '<button class="tts-btn" title="Speak">▶</button>' : ''}
      <button class="copy-btn" title="Copy">⧉</button>
      <div class="sender">${sender}</div>
      <div class="text md-content">${renderMarkdown(text)}</div>
      <div class="timestamp">${ts}</div>
    </div>
  `;
  if (isData) {
    msg.querySelector('.tts-btn').addEventListener('click', function() {
      toggleTts(this, text);
    });
  }
  msg.querySelector('.copy-btn').addEventListener('click', function() {
    navigator.clipboard.writeText(text).then(() => {
      this.textContent = '✓'; this.classList.add('copied');
      setTimeout(() => { this.textContent = '⧉'; this.classList.remove('copied'); }, 1500);
    }).catch(() => { this.textContent = '!'; setTimeout(() => { this.textContent = '⧉'; }, 1500); });
  });
  const wasPinned = _isPinnedToBottom(winEl);
  winEl.appendChild(msg);
  if (wasPinned) winEl.scrollTop = winEl.scrollHeight;
  return msg;
}

function appendThinkingToPane(winEl, crewId) {
  playDataSound('processing');
  const crew = crewId || MAIN_CHAT_CREW;
  const msg = document.createElement('div');
  msg.className = 'chat-message data';
  msg.dataset.thinking = '1';
  msg.innerHTML = `
    <div class="avatar">${_crewAvatar(crew)}</div>
    <div class="bubble">
      <div class="sender">${_crewSender(crew)}</div>
      <div class="text thinking-dots">Processing<span>.</span><span>.</span><span>.</span></div>
    </div>
  `;
  const wasPinned = _isPinnedToBottom(winEl);
  winEl.appendChild(msg);
  if (wasPinned) winEl.scrollTop = winEl.scrollHeight;
}

// Best-effort model label for a project pane, so its thought stream can open
// with something concrete instead of a blank line.
function _paneProviderLabel(ws) {
  const id = ws?.provider || _lastKnownActiveProvider;
  const p = (_providersCache || []).find(x => x.id === id);
  return (p && p.label) ? p.label : 'the main computer core';
}

// Per-pane rolling thought stream — the project-pane equivalent of the main
// chat's _createThoughtStream. State (start time, timer interval) lives ON the
// element, NOT in globals, so multiple panes can stream concurrently without
// clobbering each other's timer. Reuses the generic _addThoughtLine for steps.
function _createPaneThoughtStream(winEl, crewId, ws) {
  playDataSound('processing');
  const el = document.createElement('div');
  el.className = 'thought-stream';
  el.dataset.thinking = '1';   // so removeThinkingFromPane() clears it on error paths
  el.innerHTML =
    '<div class="thought-stream-top">' +
      '<div class="thought-stream-header">NEURAL INNER MONOLOGUE</div>' +
      '<span class="thought-timer">0.0s</span>' +
    '</div>' +
    '<div class="thought-lines"></div>';
  el._tsStart = Date.now();
  _addThoughtLine(el, `*Engaging ${_paneProviderLabel(ws)}…*`);
  const wasPinned = _isPinnedToBottom(winEl);
  winEl.appendChild(el);
  if (wasPinned) winEl.scrollTop = winEl.scrollHeight;
  const timerEl = el.querySelector('.thought-timer');
  el._tsTimer = setInterval(() => {
    timerEl.textContent = ((Date.now() - el._tsStart) / 1000).toFixed(1) + 's';
  }, 100);
  return el;
}

// Dim the trail, fold token stats into the timer chip, and remove after ~2s —
// mirrors the main chat's `done` handling. Called only on clean completion;
// error paths use removeThinkingFromPane() for immediate removal.
function _finalizePaneThoughtStream(el, meta) {
  if (!el) return;
  if (el._tsTimer) { clearInterval(el._tsTimer); el._tsTimer = null; }
  const timerEl = el.querySelector('.thought-timer');
  if (timerEl) {
    const elapsed = ((Date.now() - (el._tsStart || Date.now())) / 1000).toFixed(1);
    const fmt = n => n >= 1000 ? (n / 1000).toFixed(1) + 'k' : String(n);
    const hasTokens = meta && (meta.input_tokens > 0 || meta.output_tokens > 0);
    timerEl.textContent = hasTokens
      ? `${elapsed}s · ${fmt(meta.input_tokens)}↓ ${fmt(meta.output_tokens)}↑`
      : `${elapsed}s`;
  }
  el.removeAttribute('data-thinking');   // we own removal now
  el.classList.add('done');
  setTimeout(() => el.remove(), 2000);
}

function removeThinkingFromPane(winEl) {
  winEl.querySelectorAll('[data-thinking]').forEach(el => {
    if (el._tsTimer) clearInterval(el._tsTimer);   // stop the thought-stream ticker if present
    el.remove();
  });
}

// Collapsible communications title bar. Keep a restore control available.
function toggleChatHeader(collapse) {
  const panel = document.getElementById('panel-chat');
  if (!panel) return;
  const next = collapse === undefined
    ? !panel.classList.contains('header-collapsed') : !!collapse;
  const header = document.getElementById('chat-panel-header');
  const restore = document.getElementById('chat-header-restore');
  const button = document.getElementById('chat-minimize-btn');
  const moveFocus = next
    ? header?.contains(document.activeElement) : document.activeElement === restore;
  panel.classList.toggle('header-collapsed', next);
  if (restore) restore.hidden = !next;
  if (button) button.setAttribute('aria-expanded', String(!next));
  if (moveFocus) (next ? restore : button)?.focus();
  try { localStorage.setItem('chat-header-collapsed', next ? '1' : '0'); } catch (_) {}
}

function _initChatHeaderState() {
  try {
    if (localStorage.getItem('chat-header-collapsed') === '1') toggleChatHeader(true);
  } catch (_) {}
}
if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', _initChatHeaderState);
} else {
  _initChatHeaderState();
}

function toggleChatFullscreen() {
  playDataSound('confirm');
  const panel = document.getElementById('panel-chat');
  const btn = document.getElementById('fullscreen-btn');
  panel.classList.toggle('fullscreen');
  btn.textContent = panel.classList.contains('fullscreen') ? '⊡' : '⛶';
}

// ── Conversation text size (readability zoom) ────────────
// Scales every message's text across all chat panes by driving the CSS
// variable --chat-font-scale on #chats-wrapper. The choice persists in
// localStorage so the Captain's preferred size survives reloads.
const _CHAT_SCALE_KEY   = 'chat-font-scale';
const _CHAT_SCALE_MIN   = 0.8;
const _CHAT_SCALE_MAX   = 1.6;
const _CHAT_SCALE_STEP  = 0.1;
let _chatFontScale = 1;

function _loadChatFontScale() {
  const raw = parseFloat(localStorage.getItem(_CHAT_SCALE_KEY));
  if (!isNaN(raw) && raw >= _CHAT_SCALE_MIN && raw <= _CHAT_SCALE_MAX) {
    _chatFontScale = Math.round(raw * 10) / 10;
  }
  applyChatTextSize();
}

function applyChatTextSize() {
  const wrap = document.getElementById('chats-wrapper');
  if (wrap) wrap.style.setProperty('--chat-font-scale', String(_chatFontScale));
  const label = document.getElementById('chat-textsize-value');
  if (label) label.textContent = Math.round(_chatFontScale * 100) + '%';
}

function stepChatTextSize(dir) {
  const next = Math.round((_chatFontScale + dir * _CHAT_SCALE_STEP) * 10) / 10;
  if (next < _CHAT_SCALE_MIN || next > _CHAT_SCALE_MAX) {
    playDataSound('error');
    return;                                 // already at a limit — nudge feedback
  }
  _chatFontScale = next;
  try { localStorage.setItem(_CHAT_SCALE_KEY, String(_chatFontScale)); } catch (e) {}
  applyChatTextSize();
  playDataSound('confirm');
}

function resetChatTextSize() {
  _chatFontScale = 1;
  try { localStorage.removeItem(_CHAT_SCALE_KEY); } catch (e) {}
  applyChatTextSize();
  playDataSound('confirm');
}

function toggleTextSizeMenu(force) {
  const menu = document.getElementById('chat-textsize-menu');
  const btn  = document.getElementById('chat-textsize-btn');
  if (!menu) return;
  const show = (typeof force === 'boolean') ? force : menu.hidden;
  menu.hidden = !show;
  if (btn) {
    btn.classList.toggle('active', show);
    btn.setAttribute('aria-expanded', show ? 'true' : 'false');
  }
  if (show) {
    applyChatTextSize();
    // Dismiss on the next outside click or Escape.
    setTimeout(() => {
      document.addEventListener('click', _closeTextSizeOnOutside);
      document.addEventListener('keydown', _closeTextSizeOnEsc);
    }, 0);
  } else {
    document.removeEventListener('click', _closeTextSizeOnOutside);
    document.removeEventListener('keydown', _closeTextSizeOnEsc);
  }
}

function _closeTextSizeOnOutside(e) {
  const menu = document.getElementById('chat-textsize-menu');
  const btn  = document.getElementById('chat-textsize-btn');
  if (!menu || menu.hidden) return;
  if (menu.contains(e.target) || (btn && btn.contains(e.target))) return;
  toggleTextSizeMenu(false);
}

function _closeTextSizeOnEsc(e) {
  if (e.key === 'Escape') toggleTextSizeMenu(false);
}

// ── Export conversation ──────────────────────────────────
// Walks the main channel's rendered messages and builds a plain-text Markdown
// transcript, then triggers a browser download. Reads straight from the DOM so
// it captures every message type (Captain, Data, streamed, system notices)
// without needing a parallel data store. The in-flight "thinking" bubble and
// any interactive option cards carry no real transcript text and are skipped.
function exportConversation(btn) {
  const win = document.getElementById('chat-window');
  if (!win) return;

  const msgs = win.querySelectorAll('.chat-message');
  const lines = [];
  let exported = 0;

  msgs.forEach(msg => {
    if (msg.id === 'thinking-msg') return;                 // live status bubble
    const textEl = msg.querySelector('.text');
    if (!textEl) return;
    const body = (textEl.innerText || textEl.textContent || '').trim();
    if (!body) return;

    const senderEl = msg.querySelector('.sender');
    const sender = senderEl
      ? senderEl.textContent.trim()
      : (msg.classList.contains('captain') ? 'CAPTAIN' : 'DATA');
    const tsEl = msg.querySelector('.timestamp');
    const ts = tsEl ? tsEl.textContent.trim() : '';

    lines.push(ts ? `**${sender}** · ${ts}` : `**${sender}**`);
    lines.push('');
    lines.push(body);
    lines.push('');
    lines.push('---');
    lines.push('');
    exported++;
  });

  if (!exported) {
    if (btn) _flashExportBtn(btn, '∅');
    return;
  }

  const now = new Date();
  const pad = n => String(n).padStart(2, '0');
  const stamp = `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}` +
                `-${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  const header = [
    `# D.A.T.A. — Conversation Transcript`,
    ``,
    `_Exported ${now.toLocaleString('en-US', { hour12: false })} · ${exported} message${exported === 1 ? '' : 's'}_`,
    ``,
    `---`,
    ``,
  ].join('\n');

  const md = header + lines.join('\n');
  const blob = new Blob([md], { type: 'text/markdown;charset=utf-8' });
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = `data-conversation-${stamp}.md`;
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  setTimeout(() => URL.revokeObjectURL(url), 1000);

  playDataSound('confirm');
  if (btn) _flashExportBtn(btn, '✓');
}

// Brief visual acknowledgement on the export pill, mirroring the copy-button
// pattern so the click always produces feedback even though the download itself
// is handled by the browser chrome.
function _flashExportBtn(btn, glyph) {
  const original = '⭳';
  btn.textContent = glyph;
  btn.classList.add('copied');
  setTimeout(() => { btn.textContent = original; btn.classList.remove('copied'); }, 1400);
}

// ── Find in conversation ─────────────────────────────────
// Client-side search over the main channel's rendered messages. Matches are
// wrapped in <mark class="chat-find-hl"> spans (walking text nodes only, so the
// rendered markdown/HTML is never corrupted) and can be stepped through. The
// highlights are fully removed when the bar closes or the query is cleared, so
// the message DOM always returns to its original state.
let _chatFindMarks = [];      // <mark> elements for the current query, in order
let _chatFindIdx   = -1;      // index of the currently-focused match
let _chatFindDebounce = null;

function toggleChatFind(force) {
  const bar = document.getElementById('chat-find-bar');
  if (!bar) return;
  const show = (force === undefined) ? bar.hidden : force;
  bar.hidden = !show;
  if (show) {
    playDataSound('confirm');
    const input = document.getElementById('chat-find-input');
    input.focus();
    input.select();
    if (input.value.trim()) chatFindRun(input.value);
  } else {
    _chatFindClearHighlights();
    _chatFindIdx = -1;
    _updateChatFindCount();
  }
}

function chatFindKey(e) {
  if (e.key === 'Escape') { e.preventDefault(); toggleChatFind(false); return; }
  if (e.key === 'Enter')  { e.preventDefault(); chatFindStep(e.shiftKey ? -1 : 1); }
}

// Remove every highlight span, restoring the original text nodes. Idempotent.
function _chatFindClearHighlights() {
  const win = document.getElementById('chat-window');
  if (win) {
    win.querySelectorAll('mark.chat-find-hl').forEach(m => {
      const parent = m.parentNode;
      if (!parent) return;
      parent.replaceChild(document.createTextNode(m.textContent), m);
      parent.normalize();   // merge the split text nodes back together
    });
  }
  _chatFindMarks = [];
}

function chatFindRun(query) {
  clearTimeout(_chatFindDebounce);
  _chatFindDebounce = setTimeout(() => _chatFindApply(query), 90);
}

function _chatFindApply(query) {
  _chatFindClearHighlights();
  _chatFindIdx = -1;
  const q = (query || '').trim();
  const win = document.getElementById('chat-window');
  if (!win || q.length < 1) { _updateChatFindCount(); return; }

  const needle = q.toLowerCase();
  // Only search inside the rendered message text, never sender/timestamp/buttons.
  const textBlocks = win.querySelectorAll('.chat-message .text');
  textBlocks.forEach(block => {
    const walker = document.createTreeWalker(block, NodeFilter.SHOW_TEXT, null);
    const targets = [];
    let node;
    while ((node = walker.nextNode())) {
      if (node.nodeValue && node.nodeValue.toLowerCase().includes(needle)) {
        targets.push(node);
      }
    }
    targets.forEach(textNode => _chatFindHighlightNode(textNode, needle));
  });

  _chatFindMarks = Array.from(win.querySelectorAll('mark.chat-find-hl'));
  if (_chatFindMarks.length) chatFindStep(1);
  _updateChatFindCount();
}

// Split one text node into [before][mark][before][mark]… for each match.
function _chatFindHighlightNode(textNode, needle) {
  const text = textNode.nodeValue;
  const lower = text.toLowerCase();
  const frag = document.createDocumentFragment();
  let pos = 0, hit;
  while ((hit = lower.indexOf(needle, pos)) !== -1) {
    if (hit > pos) frag.appendChild(document.createTextNode(text.slice(pos, hit)));
    const mark = document.createElement('mark');
    mark.className = 'chat-find-hl';
    mark.textContent = text.slice(hit, hit + needle.length);
    frag.appendChild(mark);
    pos = hit + needle.length;
  }
  if (pos < text.length) frag.appendChild(document.createTextNode(text.slice(pos)));
  textNode.parentNode.replaceChild(frag, textNode);
}

function chatFindStep(dir) {
  if (!_chatFindMarks.length) return;
  if (_chatFindIdx >= 0 && _chatFindMarks[_chatFindIdx]) {
    _chatFindMarks[_chatFindIdx].classList.remove('active');
  }
  _chatFindIdx = (_chatFindIdx + dir + _chatFindMarks.length) % _chatFindMarks.length;
  const cur = _chatFindMarks[_chatFindIdx];
  cur.classList.add('active');
  cur.scrollIntoView({ block: 'center', behavior: 'smooth' });
  _updateChatFindCount();
}

function _updateChatFindCount() {
  const el = document.getElementById('chat-find-count');
  if (!el) return;
  const total = _chatFindMarks.length;
  el.textContent = total ? `${_chatFindIdx + 1}/${total}` : '0/0';
  el.classList.toggle('no-match', !total && !!document.getElementById('chat-find-input')?.value.trim());
}

// Ctrl/Cmd+F opens the conversation find bar while the Bridge (chat) panel is
// active, replacing the browser's native page find with an in-app search that
// understands the message list. Ignored elsewhere so other panels keep the
// native find.
document.addEventListener('keydown', (e) => {
  if (e.key !== 'f' || !(e.ctrlKey || e.metaKey) || e.shiftKey || e.altKey) return;
  const chatPanel = document.getElementById('panel-chat');
  if (!chatPanel || !chatPanel.classList.contains('active')) return;
  e.preventDefault();
  toggleChatFind(true);
});

// ── Prompt library ───────────────────────────────────────
// Saved, reusable prompts the Captain can insert into the main channel with a
// single click — handy for recurring instructions ("summarise this", "review
// for bugs", a standing report format) without retyping them. Stored as a
// JSON array of strings in localStorage so the library persists across
// reloads. Surfaced via the 📋 pill in the chat header or Ctrl/Cmd+Shift+P.
const PROMPT_LIB_KEY = 'data-prompt-library';
// Seeded on first use so the library is never empty on a fresh install. These
// are generic, broadly-useful prompts; the Captain can delete or replace them.
const PROMPT_LIB_DEFAULTS = [
  'Summarize our conversation so far into a short brief.',
  'Review the latest changes for bugs and security issues.',
  "Draft a concise Captain's log entry for what we just did.",
  'Explain your last response in simpler terms.',
];

function _loadPromptLibrary() {
  try {
    const raw = localStorage.getItem(PROMPT_LIB_KEY);
    if (raw === null) return PROMPT_LIB_DEFAULTS.slice();
    const arr = JSON.parse(raw);
    return Array.isArray(arr) ? arr.filter(p => typeof p === 'string' && p.trim()) : [];
  } catch (_) { return []; }
}

function _savePromptLibrary(list) {
  try { localStorage.setItem(PROMPT_LIB_KEY, JSON.stringify(list)); } catch (_) {}
}

// Toggle the prompt-library bar. Pass true/false to force a state; omit to flip.
function togglePromptLibrary(force) {
  const bar = document.getElementById('prompt-lib-bar');
  const btn = document.getElementById('chat-prompts-btn');
  if (!bar) return;
  const show = (force === undefined) ? bar.hidden : !!force;
  bar.hidden = !show;
  if (btn) btn.classList.toggle('active', show);
  if (show) renderPromptLibrary();
}

function renderPromptLibrary() {
  const list = document.getElementById('prompt-lib-list');
  if (!list) return;
  const prompts = _loadPromptLibrary();
  list.innerHTML = '';
  if (!prompts.length) {
    const empty = document.createElement('span');
    empty.className = 'prompt-lib-empty';
    empty.textContent = 'No saved prompts — type one below and press ＋ SAVE.';
    list.appendChild(empty);
    return;
  }
  prompts.forEach((text, i) => {
    const chip = document.createElement('span');
    chip.className = 'prompt-lib-chip';
    chip.title = text;

    const label = document.createElement('button');
    label.type = 'button';
    label.className = 'prompt-lib-chip-label';
    label.textContent = text.length > 42 ? text.slice(0, 41) + '…' : text;
    label.addEventListener('click', () => insertPromptIntoInput(text));

    const del = document.createElement('button');
    del.type = 'button';
    del.className = 'prompt-lib-chip-del';
    del.title = 'Delete this prompt';
    del.setAttribute('aria-label', 'Delete prompt');
    del.textContent = '✕';
    del.addEventListener('click', (e) => { e.stopPropagation(); deleteSavedPrompt(i); });

    chip.appendChild(label);
    chip.appendChild(del);
    list.appendChild(chip);
  });
}

// Insert a saved prompt at the caret in the main prompt box (appending on a new
// line if we're at the end of existing text), then focus so the Captain can
// tweak and send. Fires an `input` event so any autosize / draft-save listeners
// stay in sync.
function insertPromptIntoInput(text) {
  const input = document.getElementById('chat-input');
  if (!input) return;
  const cur = input.value;
  const start = (typeof input.selectionStart === 'number') ? input.selectionStart : cur.length;
  const end   = (typeof input.selectionEnd   === 'number') ? input.selectionEnd   : cur.length;
  const before = cur.slice(0, start);
  const after  = cur.slice(end);
  let insert = text;
  if (before && !before.endsWith('\n') && start === cur.length) insert = '\n' + insert;
  input.value = before + insert + after;
  const caret = before.length + insert.length;
  try { input.setSelectionRange(caret, caret); } catch (_) {}
  input.focus();
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

// Save whatever is currently typed in the main prompt box as a new library
// entry (newest first). No-op on empty; silently skips exact duplicates.
function savePromptFromInput() {
  const input = document.getElementById('chat-input');
  if (!input) return;
  const text = (input.value || '').trim();
  if (!text) { _flashPromptSave(false); return; }
  const list = _loadPromptLibrary();
  if (!list.includes(text)) {
    list.unshift(text);
    _savePromptLibrary(list);
    renderPromptLibrary();
  }
  _flashPromptSave(true);
}

function _flashPromptSave(ok) {
  const btn = document.getElementById('prompt-lib-save');
  if (!btn) return;
  const orig = '＋ SAVE';
  btn.textContent = ok ? '✓ SAVED' : '✕ EMPTY';
  btn.classList.toggle('flash', ok);
  setTimeout(() => { btn.textContent = orig; btn.classList.remove('flash'); }, 1200);
}

function deleteSavedPrompt(i) {
  const list = _loadPromptLibrary();
  if (i < 0 || i >= list.length) return;
  list.splice(i, 1);
  _savePromptLibrary(list);
  renderPromptLibrary();
}

// Ctrl/Cmd+Shift+P toggles the prompt library while the Bridge (chat) panel is
// active. Esc closes it when open.
document.addEventListener('keydown', (e) => {
  const chatPanel = document.getElementById('panel-chat');
  const active = chatPanel && chatPanel.classList.contains('active');
  if (e.key === 'Escape') {
    const bar = document.getElementById('prompt-lib-bar');
    if (bar && !bar.hidden) { e.preventDefault(); togglePromptLibrary(false); }
    return;
  }
  if ((e.key === 'p' || e.key === 'P') && (e.ctrlKey || e.metaKey) && e.shiftKey && !e.altKey) {
    if (!active) return;
    e.preventDefault();
    togglePromptLibrary();
  }
});

// ── Potential Upgrades (AI tool discovery) ───────────────
let _briefingRefreshing = false;
let _lastBriefingBadge = 0;

function _briefingTypeLabel(t) {
  return {
    'mcp-server':   'MCP SERVER',
    'claude-skill': 'CLAUDE SKILL',
    'hermes-skill': 'HERMES SKILL',
    'pip-package':  'PYTHON PKG',
    'link':         'LINK',
  }[t] || (t || 'ITEM').toUpperCase();
}

function _briefingTypeColor(t) {
  return {
    'mcp-server':   'teal',
    'claude-skill': 'purple',
    'hermes-skill': 'blue',
    'pip-package':  'yellow',
    'link':         'orange',
  }[t] || 'orange';
}

async function loadBriefing() {
  const listEl = document.getElementById('briefing-list');
  const tsEl   = document.getElementById('briefing-timestamp');
  try {
    const res = await fetch(`${API_BASE}/briefing`);
    const data = await res.json();
    _renderBriefing(data);
    if (data.generated_at) {
      const d = new Date(data.generated_at);
      tsEl.textContent = d.toLocaleString('en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    } else {
      tsEl.textContent = 'NEVER';
    }
  } catch (e) {
    listEl.innerHTML = '<div class="briefing-empty">Bridge offline — cannot load briefing.</div>';
  }
}

function _renderBriefing(data) {
  const listEl = document.getElementById('briefing-list');
  const items = (data.items || []).filter(it => it.status !== 'dismissed');
  if (!items.length) {
    listEl.innerHTML = data.generated_at
      ? '<div class="briefing-empty">All caught up — no new items. Click REFRESH to scan again.</div>'
      : '<div class="briefing-empty">No briefing yet. Click REFRESH to generate one.</div>';
    _updateBriefingBadge(0);
    return;
  }
  const newCount = items.filter(it => it.status === 'new').length;
  _updateBriefingBadge(newCount);

  listEl.innerHTML = items.map(it => {
    const typeColor = _briefingTypeColor(it.install_type);
    const statusBadge = it.status === 'installed' ? '<span class="briefing-status installed">✓ INSTALLED</span>' : '';
    const safeTitle   = (it.title || 'Untitled').replace(/[<>&]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;'})[c]);
    const safeSummary = (it.summary || '').replace(/[<>&]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;'})[c]);
    const safeWhy     = (it.why_relevant || '').replace(/[<>&]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;'})[c]);
    const safeSource  = (it.source || '').replace(/[<>&]/g, c => ({'<':'&lt;','>':'&gt;','&':'&amp;'})[c]);
    const url         = it.url || '#';
    return `
      <div class="briefing-card ${it.status}" data-id="${it.id}">
        <div class="briefing-card-header">
          <span class="pill ${typeColor}">${_briefingTypeLabel(it.install_type)}</span>
          <span class="briefing-source">${safeSource}</span>
          ${statusBadge}
        </div>
        <div class="briefing-card-title">${safeTitle}</div>
        <div class="briefing-card-summary">${safeSummary}</div>
        <div class="briefing-card-why"><span class="briefing-why-label">RELEVANCE:</span> ${safeWhy}</div>
        <div class="briefing-card-actions">
          <a href="${url}" target="_blank" rel="noopener" class="lcars-btn-sm teal">↗ OPEN</a>
          <button class="lcars-btn-sm orange" onclick="installBriefingItem('${it.id}')">INSTALL</button>
          <button class="lcars-btn-sm" onclick="dismissBriefingItem('${it.id}')">DISMISS</button>
        </div>
      </div>
    `;
  }).join('');
}

function _updateBriefingBadge(n) {
  const badge = document.getElementById('briefing-badge');
  if (!badge) return;
  if (n > _lastBriefingBadge) playDataSound('doorbell');
  _lastBriefingBadge = n;
  if (n > 0) {
    badge.textContent = n;
    badge.style.display = '';
  } else {
    badge.style.display = 'none';
  }
}

async function refreshBriefing() {
  if (_briefingRefreshing) return;
  _briefingRefreshing = true;
  const btn = document.getElementById('briefing-refresh-btn');
  if (btn) { btn.textContent = 'SCANNING…'; btn.disabled = true; }
  try {
    await fetch(`${API_BASE}/briefing/refresh`, { method: 'POST' });
    addLog('Daily briefing refresh triggered');
    // Poll the file for ~60s
    for (let i = 0; i < 30; i++) {
      await new Promise(r => setTimeout(r, 2000));
      const res = await fetch(`${API_BASE}/briefing`);
      const data = await res.json();
      const ts = data.generated_at ? new Date(data.generated_at).getTime() : 0;
      if (ts > Date.now() - 90 * 1000) {
        _renderBriefing(data);
        const d = new Date(data.generated_at);
        document.getElementById('briefing-timestamp').textContent =
          d.toLocaleString('en-US', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
        addLog(`Briefing updated — ${(data.items || []).length} items`);
        break;
      }
    }
  } catch (e) {
    addLog(`Briefing refresh failed: ${e.message || e}`);
  } finally {
    _briefingRefreshing = false;
    if (btn) { btn.textContent = 'REFRESH'; btn.disabled = false; }
  }
}

async function dismissBriefingItem(id) {
  try {
    await fetch(`${API_BASE}/briefing/dismiss`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ id }),
    });
    loadBriefing();
  } catch (e) {
    addLog(`Dismiss failed: ${e.message || e}`);
  }
}

async function installBriefingItem(id) {
  const card = document.querySelector(`.briefing-card[data-id="${id}"]`);
  if (!card) return;
  const title   = card.querySelector('.briefing-card-title')?.textContent || '';
  const summary = card.querySelector('.briefing-card-summary')?.textContent || '';
  const url     = card.querySelector('a')?.href || '';
  const type    = card.querySelector('.pill')?.textContent || '';

  // Mark installed in storage
  await fetch(`${API_BASE}/briefing/install`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ id }),
  });

  // Hand the actual install work to Data — he uses his tools to set it up
  showPanel('chat');
  const inputEl = document.getElementById('chat-input');
  inputEl.value = `Install "${title}" for me. Type: ${type}. URL: ${url}. ${summary}\n\nFigure out the right way to add it to my system (MCP server config, Hermes skill folder, pip install, etc.) and confirm when it is operational.`;
  setTimeout(sendMessage, 100);
  loadBriefing();
}

// ── Subscription usage meter + limit failover ─────────────
// Backed by provider_failover.py (styles in usage_meter.css). GET /usage is
// a cached read (the bridge polls both CLIs itself and updates Claude on
// every turn); the refresh button asks the bridge to re-read both now,
// which spends no tokens.
let _usageLastFailoverAt = null;

function _usageClock(ts) {
  if (!ts) return '';
  const d = new Date(ts * 1000), now = new Date();
  const clock = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  const days = Math.round((new Date(d.toDateString()) - new Date(now.toDateString())) / 86400000);
  if (days === 0) return clock;
  if (days === 1) return `tomorrow ${clock}`;
  return `${d.toLocaleDateString([], { weekday: 'short', month: 'short', day: 'numeric' })} ${clock}`;
}

function _usageAgo(ts) {
  if (!ts) return 'never';
  const s = Math.max(0, Date.now() / 1000 - ts);
  if (s < 90) return 'just now';
  if (s < 5400) return `${Math.round(s / 60)} min ago`;
  if (s < 172800) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}

function _usageProviderHtml(name, m) {
  m = m || {};
  let state = 'OK', cls = 'ok';
  if (m.limited) { state = 'LIMITED'; cls = 'bad'; }
  else if (m.signed_in === false) { state = 'SIGNED OUT'; cls = 'bad'; }
  else if (m.blocked_reason) { state = 'FULL'; cls = 'warn'; }
  else if (m.guard_block) { state = 'GUARD STOP'; cls = 'warn'; }
  else if (!m.windows || !m.windows.length) { state = m.error ? 'NO DATA' : '...'; cls = 'dim'; }
  // Signed out: old readings would only mislead, so show just the hint.
  const rows = (m.signed_in === false ? [] : (m.windows || [])).map(w => {
    const pct = Math.max(0, Math.min(100, Number(w.pct) || 0));
    const tone = pct >= 90 ? 'bad' : pct >= 70 ? 'warn' : 'ok';
    const tip = w.live === false
      ? `${w.label}: this window has reset since the last reading`
      : `${w.label}: ${pct}% used${w.resets_at ? ', resets ' + _usageClock(w.resets_at) : ''}`;
    return `<div class="usage-win" title="${escapeHtml(tip)}">
        <span class="usage-win-label">${escapeHtml(w.label)}</span>
        <span class="usage-bar"><i class="${tone}" style="width:${pct}%"></i></span>
        <span class="usage-pct">${w.live === false ? '0%*' : pct + '%'}</span>
      </div>`;
  }).join('');
  // The window closest to full decides which reset time is worth showing.
  const live = (m.windows || []).filter(w => w.live !== false && w.resets_at);
  const worst = live.sort((a, b) => (b.pct || 0) - (a.pct || 0))[0];
  let foot = '';
  if (m.limited) {
    foot = m.limited.reset_known
      ? `At its ${escapeHtml(m.limited.kind)} limit until ${_usageClock(m.limited.until)}`
      : `At its ${escapeHtml(m.limited.kind)} limit, retrying ${_usageClock(m.limited.until)}`;
  } else if (m.signed_in === false) {
    foot = name === 'CODEX' ? 'Run <code>codex login</code> to enable failover' : 'Signed out';
  } else if (worst) {
    foot = `${escapeHtml(worst.label.toLowerCase())} resets ${_usageClock(worst.resets_at)}`;
  } else if (m.error) {
    foot = escapeHtml(m.error);
  }
  const seen = m.updated_at ? `Read ${_usageAgo(m.updated_at)}` : '';
  return `<div class="usage-prov">
      <div class="usage-prov-head"><span>${name}</span>
        <span class="usage-state ${cls}" title="${escapeHtml(seen)}">${state}</span></div>
      ${rows}
      ${foot ? `<div class="usage-foot">${foot}</div>` : ''}
    </div>`;
}

function _renderUsage(u) {
  const rows = document.getElementById('usage-rows');
  const fo = document.getElementById('usage-failover');
  if (!rows || !u) return;
  rows.innerHTML = _usageProviderHtml('CLAUDE', u.claude) + _usageProviderHtml('CODEX', u.codex);
  // Pairing named from the Settings choice: default model -> backup model.
  const famName = _llmFamilyLabel;
  const defName = famName(u.default_family), bakName = famName(u.backup_family);
  const limited = u.limited || {};
  let line;
  if (!u.enabled) {
    line = '<div><span class="usage-state dim">FAILOVER OFF</span></div>';
  } else if (u.default && !u.backup_target) {
    line = `<div><span class="usage-state dim">NO BACKUP</span>Pick a backup for ${escapeHtml(defName)} in Settings</div>`;
  } else if (u.default_family && limited[u.default_family]) {
    line = `<div><span class="usage-state warn">FAILOVER</span>${escapeHtml(defName)} limited, sending to ${escapeHtml(bakName)}</div>`;
  } else if (u.backup_family && limited[u.backup_family]) {
    line = `<div><span class="usage-state warn">FAILOVER ON</span>${escapeHtml(defName)} &rarr; ${escapeHtml(bakName)} (backup limited)</div>`;
  } else if (u.default) {
    line = `<div><span class="usage-state ok">FAILOVER ON</span>${escapeHtml(defName)} &rarr; ${escapeHtml(bakName)}</div>`;
  } else {
    line = '<div><span class="usage-state ok">FAILOVER ON</span>Claude &harr; Codex</div>';
  }
  const lf = u.last_failover;
  if (lf && lf.at) {
    line += `<div class="usage-foot">Last switch: ${escapeHtml(lf.from)} &rarr; ${escapeHtml(lf.to)}, ${_usageAgo(lf.at)}</div>`;
    if (_usageLastFailoverAt !== null && lf.at !== _usageLastFailoverAt) {
      addLog(`Failover: ${lf.from} → ${lf.to} (${lf.why})`);
    }
    _usageLastFailoverAt = lf.at;
  } else if (_usageLastFailoverAt === null) {
    _usageLastFailoverAt = 0;
  }
  const sg = u.spend_guard;
  if (sg) {
    const pct = Number(sg.stop_pct) || 100;
    const stopped = !!((u.claude && u.claude.guard_block) || (u.codex && u.codex.guard_block));
    if (sg.enabled) {
      const tone = stopped ? 'warn' : 'ok';
      const label = stopped ? `SPEND GUARD · STOP (${pct}%)` : `SPEND GUARD ON · ${pct}%`;
      line += `<div class="usage-guard-row"><button type="button" class="usage-guard-btn ${tone}" onclick="openSettingsTab('safety')" title="Spend guard stops Claude and ChatGPT at ${pct}% usage so they cannot run on paid credits. Click to open Settings, Safety.">${escapeHtml(label)}</button></div>`;
    } else {
      line += `<div class="usage-guard-row"><button type="button" class="usage-guard-btn off" onclick="toggleSpendGuardQuick(true)" title="Turn on Spend guard so Claude and ChatGPT stop at ${pct}% usage instead of spending paid credits.">TURN ON SPEND GUARD</button></div>`;
    }
  }
  fo.innerHTML = line;
  const tog = document.getElementById('failover-toggle');
  if (tog) tog.checked = !!u.enabled;
  const st = document.getElementById('failover-settings-status');
  if (st) {
    const codex = u.codex || {};
    const choice = u.backup || 'auto';
    let msg = '';
    if (u.default && !u.backup_target) {
      msg = `${defName} has no automatic partner, so failover cannot help it yet. Pick a backup model above.`;
    } else if (choice !== 'auto' && _llmFamily(choice) === u.default_family) {
      msg = 'Your backup shares the default model\'s account and would run out at the same time, so Automatic is used instead. Pick a different backup above.';
    } else if (u.backup_family === 'codex' && codex.signed_in === false) {
      msg = 'Codex is signed out, so it cannot take over yet. Run "codex login" in a terminal once.';
    }
    st.textContent = msg;
  }
  // Keep the Backup LLM row in step when the choice changes elsewhere.
  document.querySelectorAll('#settings-backup-row .settings-opt').forEach(b =>
    b.classList.toggle('active', b.dataset.backup === (u.backup || 'auto')));
}

async function fetchUsage() {
  try {
    const res = await fetch(`${API_BASE}/usage`);
    if (res.ok) _renderUsage(await res.json());
  } catch (e) { /* bridge offline: fetchVitals already flags it */ }
}

async function refreshUsage(manual) {
  const btn = document.getElementById('usage-refresh-btn');
  if (btn) btn.classList.add('spinning');
  try {
    const res = await fetch(`${API_BASE}/usage/refresh`, { method: 'POST' });
    if (res.ok) _renderUsage(await res.json());
    if (manual) addLog('Usage meter refreshed');
  } catch (e) {
    if (manual) addLog(`Usage refresh failed: ${e.message || e}`);
  } finally {
    if (btn) btn.classList.remove('spinning');
  }
}

async function setFailover(on) {
  try {
    const res = await fetch(`${API_BASE}/failover`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: !!on }),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    _renderUsage(await res.json());
    addLog(`Usage-limit failover ${on ? 'on' : 'off'}`);
  } catch (e) {
    addLog(`Failover switch failed: ${e.message || e}`);
    fetchUsage();
  }
}

async function toggleSpendGuardQuick(on) {
  try {
    const res = await fetch(`${API_BASE}/safety`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Data-Request': '1' },
      body: JSON.stringify({ spend_guard: !!on }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
    await fetchUsage();
    if (typeof loadSafety === 'function') loadSafety();
    addLog(`Spend guard ${on ? 'on' : 'off'}`);
  } catch (e) {
    addLog(`Spend guard switch failed: ${e.message || e}`);
    fetchUsage();
  }
}

// ── Init ──────────────────────────────────────────────────
addLog('Dashboard initialized');
addLog('DATA interface online');
fetchMode();
fetchVitals();
setInterval(fetchVitals, 30000);
fetchUsage();                       // subscription usage meter (cached read)
setInterval(fetchUsage, 60000);
subscribeShipsHealth();   // /vitals_fast SSE → engine gauge + hardware readouts + alert dot
// Quietly load the upgrades briefing on startup so the badge is correct
loadBriefing();
// Populate provider dropdown
loadProviders();


// ════════════════════════════════════════════════════════════════════════
// SETTINGS PANEL — themes, voice, default LLM, crew personalities, memory,
// conversation tuning. Opened from the footer Settings button (replaced the
// old theme-cycle cap). Ported from LCARS and adapted to retail: 2 themes
// (MINIMAL/CYBER via the inline toggleTheme system), Kokoro-only voice (crew
// selector, no F5/XTTS/tier rows). Reuses existing globals: _themeLabel,
// setProvider/loadProviders, setCrewVoice/syncCrewVoiceToggle,
// toggleWakeListener/WAKE, CONVO.
// ════════════════════════════════════════════════════════════════════════
let _settingsAgents = [];        // [{id,name,path,content}] from /agents
let _settingsActiveAgent = null;
let _sttState = {};              // {config, models, compute_types} from /voice/stt
let _sttPollTimer = null;        // polls while a model is downloading

function openSettings() {
  const ov = document.getElementById('settings-overlay');
  if (!ov) return;
  ov.classList.remove('hidden');
  document.addEventListener('keydown', _settingsKey);
  settingsTab('appearance');
  _settingsPaintTheme();
  if (typeof _railPaint === 'function') _railPaint();
  _settingsLoadVoice();
  _settingsLoadModel();
  _settingsLoadCrew();
  _settingsLoadMemory();
  _settingsLoadConvo();
  if (typeof loadSafety === 'function') loadSafety();
}
function closeSettings() {
  if (typeof RemoteAccessUI !== 'undefined') RemoteAccessUI.hide();
  const ov = document.getElementById('settings-overlay');
  if (ov) ov.classList.add('hidden');
  document.removeEventListener('keydown', _settingsKey);
  if (_sttPollTimer) { clearInterval(_sttPollTimer); _sttPollTimer = null; }
}
function _settingsBackdrop(evt) { if (evt.target.id === 'settings-overlay') closeSettings(); }
function _settingsKey(e) { if (e.key === 'Escape') { e.stopPropagation(); closeSettings(); } }

function settingsTab(name) {
  if (typeof RemoteAccessUI !== 'undefined') {
    if (name === 'remote-access') RemoteAccessUI.load();
    else RemoteAccessUI.hide();
  }
  if (name === 'view') SidebarView.render();
  document.querySelectorAll('.settings-tab').forEach(t =>
    t.classList.toggle('active', t.dataset.tab === name));
  document.querySelectorAll('.settings-pane').forEach(p =>
    p.classList.toggle('active', p.dataset.pane === name));
  // Lazy-load the unified Upgrades store (hardware + models + providers +
  // skills/tools/pip/knowledge/features) and the discovery briefing.
  if (name === 'upgrades') {
    if (typeof loadUpgrades === 'function') loadUpgrades();
    if (typeof loadBriefing === 'function') loadBriefing();
  }
  // Account state is fetched when the tab is opened, not on every Settings
  // open, so a signed-out dashboard never makes the request at all.
  if (name === 'account') _settingsLoadAccount();
  if (name === 'safety' && typeof loadSafety === 'function') loadSafety();
}

// Open Settings directly on a given tab (e.g. from the provider menu)
function openSettingsTab(tab) {
  openSettings();
  if (tab) settingsTab(tab);
}

// ══════════════════════════════════════════════════════════════════
// ACCOUNT — one identity for the dashboard, Marketplace and Forum
// ══════════════════════════════════════════════════════════════════
// Two records sit behind this pane and they are deliberately different:
//
//   • The ACCOUNT (users/marketplace/marketplace.sqlite3, via
//     /marketplace/account/*) — username, password, email, avatar, nickname
//     and wallet addresses. This is the same account the Marketplace and the
//     local Forum use, so a post signed here is signed there.
//   • The CAPTAIN PROFILE (users/users.json, via /user/profile) — the local
//     dashboard identity. Its nickname is what the header pill shows and what
//     Data is told to call you in every system prompt.
//
// Saving the nickname or the picture writes BOTH, so there is one name and one
// face everywhere. The profile half still works signed out, so a single-user
// install can set what Data calls them without creating an account at all.
let _acct = { account: null, profile: null, scope: null, error: '', mode: 'login', busy: false, rerender: false, flash: null };

async function _acctApi(action, data) {
  const res = await fetch(`${API_BASE}/marketplace/account/${action}`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json', 'X-Marketplace-Request': '1' },
    body: JSON.stringify(data || {}),
  });
  let out;
  try { out = await res.json(); }
  catch (_) { throw new Error('Accounts are unavailable. Restart DATA and reload.'); }
  if (!res.ok) {
    const error = new Error(out.error || 'That did not go through. Please try again.');
    error.status = res.status;
    throw error;
  }
  if (out.identity_scope) _acct.scope = out;
  return out;
}

// The bridge needs the X-Data-Token header when one is configured, and an
// <img src> cannot carry it — so avatars are fetched and shown as blob URLs.
function _acctAvatarImg(url, cls, fallbackText) {
  const wrap = document.createElement('span');
  wrap.className = cls;
  wrap.textContent = (fallbackText || '?').slice(0, 1).toUpperCase();
  if (!url) return wrap;
  fetch(url).then(async res => {
    if (!res.ok) return;
    const blob = await res.blob();
    if (!['image/png', 'image/jpeg'].includes(blob.type) || blob.size > 512 * 1024) return;
    const obj = URL.createObjectURL(blob);
    const img = document.createElement('img');
    img.alt = '';
    img.addEventListener('load', () => { wrap.textContent = ''; wrap.appendChild(img); URL.revokeObjectURL(obj); }, { once: true });
    img.addEventListener('error', () => URL.revokeObjectURL(obj), { once: true });
    img.src = obj;
  }).catch(() => { /* No picture is not an error. */ });
  return wrap;
}

function _acctReadImage(input) {
  const file = input.files && input.files[0];
  if (!file) return Promise.resolve('');
  if (!['image/png', 'image/jpeg'].includes(file.type)) return Promise.reject(new Error('Choose a PNG or JPEG image.'));
  if (file.size > 512 * 1024) return Promise.reject(new Error('Pictures must be under 512 KB.'));
  return new Promise((ok, fail) => {
    const reader = new FileReader();
    reader.onload = () => ok(String(reader.result));
    reader.onerror = () => fail(new Error('Could not read that file.'));
    reader.readAsDataURL(file);
  });
}

// ── Small DOM builders, so member text is never parsed as markup ────────────
function _acctEl(tag, attrs, children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === 'class') el.className = v;
    else if (k === 'text') el.textContent = v;
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (v !== null && v !== undefined && v !== false) el.setAttribute(k, v === true ? '' : String(v));
  }
  for (const child of [].concat(children || [])) if (child) el.append(child);
  return el;
}
let _acctFieldSeq = 0;
function _acctInput(attrs) { return _acctEl('input', Object.assign({ class: 'settings-input' }, attrs)); }
function _acctField(label, input, hint) {
  const id = 'acct-f' + (++_acctFieldSeq);
  input.id = id;
  return _acctEl('div', { class: 'settings-field' }, [
    _acctEl('label', { class: 'settings-field-label', for: id, text: label }),
    input,
    hint ? _acctEl('small', { class: 'settings-field-hint', text: hint }) : null,
  ]);
}
function _acctCard(title, subtitle, children) {
  return _acctEl('section', { class: 'settings-card' }, [
    _acctEl('h3', { class: 'settings-h', text: title }),
    subtitle ? _acctEl('p', { class: 'settings-sub', text: subtitle }) : null,
  ].concat(children || []));
}
// A save usually rebuilds the pane (a new username changes three cards at
// once), which would detach the very element holding the confirmation. So the
// outcome is parked on _acct.flash and painted into the FRESH card afterwards,
// addressed by key rather than by element reference.
function _acctStatus(key) { return _acctEl('p', { class: 'settings-status', role: 'status', 'data-acct-status': key }); }
function _acctPaintStatus(key, tone, text) {
  const node = document.querySelector(`[data-acct-status="${key}"]`);
  if (!node) return;
  node.className = 'settings-status' + (tone ? ' ' + tone : '');
  node.textContent = text;
}
function _acctApplyFlash() {
  const flash = _acct.flash;
  _acct.flash = null;
  if (flash) _acctPaintStatus(flash.key, flash.ok ? 'ok' : 'err', flash.text);
}
function _acctSubmit(label, key, run) {
  const btn = _acctEl('button', { type: 'button', class: 'settings-save', text: label });
  btn.addEventListener('click', async () => {
    if (_acct.busy) return;
    _acct.busy = true;
    btn.disabled = true;
    _acctPaintStatus(key, '', 'Working…');
    try {
      // A run may hand back {key, text} to put its confirmation on a different
      // card — signing in replaces this one, so the message would vanish.
      const done = await run();
      const where = (done && done.key) || key;
      _acct.flash = { key: where, ok: true, text: (done && done.text) || done || 'Saved.' };
    } catch (e) {
      _acct.flash = { key, ok: false, text: e.message || 'That did not go through.' };
    } finally {
      _acct.busy = false;
      btn.disabled = false;
      if (_acct.rerender) { _acct.rerender = false; _settingsRenderAccount(); }
      else _acctApplyFlash();
    }
  });
  return btn;
}

async function _settingsLoadAccount() {
  const root = document.getElementById('settings-account-root');
  if (!root) return;
  try {
    const profile = await (await fetch(`${API_BASE}/user/profile`)).json();
    _acct.profile = profile.user || null;
  } catch (e) { _acct.profile = null; }
  _acct.error = '';
  try {
    const response = await fetch(`${API_BASE}/marketplace/session`, { credentials: 'same-origin' });
    const session = await response.json();
    if (!response.ok) throw new Error(session.error || 'Accounts are unavailable. Please retry.');
    _acct.scope = session;
    _acct.account = session.account ? (await _acctApi('me', {})).account : null;
  } catch (e) { _acct.account = null; _acct.error = e.message; }
  _settingsRenderAccount();
}

function _settingsRenderAccount() {
  const root = document.getElementById('settings-account-root');
  if (!root) return;
  root.replaceChildren();
  if (_acct.error) {
    root.append(_acctEl('p', { class: 'settings-sub', role: 'alert', text: _acct.error }),
      _acctEl('button', { class: 'settings-save', type: 'button', text: 'TRY AGAIN', onclick: _settingsLoadAccount }));
    return;
  }
  // A connected community keeps its own accounts on the service, so this page
  // is not the place to change those. Only shown when one is actually wired up.
  if (window.ForumUI?.hosted?.()) {
    root.append(_acctEl('p', { class: 'settings-sub', text:
      'Sign in to your community account from the Forum page. The account below is separate and belongs to this dashboard.' }));
  } else if (_acct.scope?.identity_scope === 'shared') {
    root.append(_acctEl('p', { class: 'settings-sub', text:
      'One shared account for Marketplace and Forum. Account changes are saved online. Your private chats, memory, files and installed extensions stay on this device.' }),
      _acctEl('p', { class: 'settings-sub', text: _acct.scope.service_url || '' }));
  } else if (window.ForumUI && typeof window.ForumUI.shared === 'function' && window.ForumUI.shared()) {
    root.append(_acctEl('p', { class: 'settings-sub', text:
      'This dashboard is connected to a shared community. The account below is the one on this computer. Your community sign-in is separate and is managed from the Forum page.' }));
  }
  root.append(_acct.account ? _acctIdentityCard() : _acctSignInCard());
  root.append(_acctProfileCard());
  if (_acct.account) {
    root.append(_acctCredentialsCard());
    root.append(_acctWalletsCard());
    root.append(_acctDangerCard());
  }
  _acctApplyFlash();
}

// ── Signed out: sign in, or create the account ──────────────────────────────
function _acctSignInCard() {
  const register = _acct.mode === 'register';
  const key = 'signin';
  const status = _acctStatus(key);
  const username = _acctInput({ autocomplete: 'username', maxlength: 32, placeholder: 'your.username' });
  const password = _acctInput({ type: 'password', autocomplete: register ? 'new-password' : 'current-password', maxlength: 128 });
  const nickname = _acctInput({ autocomplete: 'nickname', maxlength: 60, placeholder: 'What should Data call you?' });
  const email = _acctInput({ type: 'email', autocomplete: 'email', maxlength: 254, placeholder: 'optional' });

  const toggle = _acctEl('div', { class: 'settings-opt-row' }, [
    _acctEl('button', {
      class: 'settings-opt' + (register ? '' : ' active'), type: 'button', text: 'SIGN IN',
      onclick: () => { _acct.mode = 'login'; _settingsRenderAccount(); },
    }),
    _acctEl('button', {
      class: 'settings-opt' + (register ? ' active' : ''), type: 'button', text: 'CREATE ACCOUNT',
      onclick: () => { _acct.mode = 'register'; _settingsRenderAccount(); },
    }),
  ]);

  const fields = [
    _acctField('Username', username, 'Letters, numbers, dots, hyphens or underscores.'),
    _acctField('Password', password, '12 to 128 characters.'),
  ];
  if (register) {
    fields.push(_acctField('Nickname', nickname, 'Shown on your posts, and what Data calls you. You can change it later.'));
    fields.push(_acctField('Email (optional)', email, 'Saved privately with your account. It is never verified, never emailed, and cannot recover a lost password.'));
  }

  const submit = _acctSubmit(register ? 'CREATE ACCOUNT' : 'SIGN IN', key, async () => {
    const body = { username: username.value, password: password.value };
    if (register) {
      body.name = nickname.value.trim();
      if (email.value.trim()) body.email = email.value.trim();
      if (!body.name) throw new Error('Pick a nickname.');
    }
    const out = await _acctApi(register ? 'register' : 'login', body);
    _acct.account = (await _acctApi('me', {})).account || out.account;
    // Adopt the account's nickname and picture as this dashboard's identity,
    // so signing in on a fresh machine carries your name and face across.
    await _acctSyncProfile({ name: _acct.account.name, account_id: _acct.account.id });
    window.dispatchEvent(new CustomEvent('data-account-changed', { detail: _acct.account }));
    _acct.rerender = true;
    addLog(`Signed in as ${_acct.account.name}`);
    return { key: 'profile', text: register ? 'Account created. You are signed in.' : 'Signed in.' };
  });

  return _acctCard(
    register ? 'Create your DATA account' : 'Sign in to DATA',
    _acct.scope?.identity_scope === 'shared' ? 'One online account for Marketplace, Forum and Account settings across connected devices.' : 'One account for the Marketplace, the local Forum and this dashboard, stored on this computer.',
    [toggle].concat(fields, [_acctEl('div', { class: 'settings-editor-bar' }, [status, submit])]),
  );
}

// ── Signed in: who you are ──────────────────────────────────────────────────
function _acctIdentityCard() {
  const a = _acct.account;
  const avatarUrl = (_acct.profile && _acct.profile.avatar) || (a.avatar ? `${API_BASE}${a.avatar}` : '');
  const created = a.created ? new Date(a.created * 1000).toLocaleDateString() : '';
  return _acctEl('section', { class: 'settings-card settings-identity' }, [
    _acctAvatarImg(avatarUrl, 'settings-identity-av', a.name),
    _acctEl('div', { class: 'settings-identity-text' }, [
      _acctEl('div', { class: 'settings-identity-name', text: a.name }),
      _acctEl('div', { class: 'settings-identity-meta', text: '@' + a.username + (a.email ? ' · ' + a.email : '') }),
      _acctEl('div', { class: 'settings-identity-meta', text: created ? 'Member since ' + created : '' }),
    ]),
    _acctEl('span', { class: 'settings-identity-pill', text: 'SIGNED IN' }),
  ]);
}

// ── Nickname + picture: the two things that change what you are called ──────
function _acctProfileCard() {
  const key = 'profile';
  const status = _acctStatus(key);
  const current = (_acct.account && _acct.account.name) || (_acct.profile && _acct.profile.name) || '';
  const nickname = _acctInput({ maxlength: 60, autocomplete: 'nickname', value: current });
  const title = _acctInput({ maxlength: 24, value: (_acct.profile && _acct.profile.rank) || '' });
  const picker = _acctEl('input', { type: 'file', class: 'settings-file', accept: 'image/png,image/jpeg' });
  const avatarUrl = (_acct.profile && _acct.profile.avatar) || (_acct.account && _acct.account.avatar ? `${API_BASE}${_acct.account.avatar}` : '');
  const preview = _acctAvatarImg(avatarUrl, 'settings-identity-av', current || 'C');
  let pendingImage = null;        // null = unchanged, '' = remove, string = new

  picker.addEventListener('change', async () => {
    status.className = 'settings-status';
    status.textContent = '';
    try {
      const data = await _acctReadImage(picker);
      if (!data) return;
      pendingImage = data;
      preview.textContent = '';
      const img = document.createElement('img');
      img.alt = '';
      img.src = data;
      preview.appendChild(img);
      status.textContent = 'Picture ready — press SAVE to keep it.';
    } catch (e) {
      picker.value = '';
      status.className = 'settings-status err';
      status.textContent = e.message;
    }
  });

  const remove = _acctEl('button', {
    class: 'settings-opt', type: 'button', text: 'REMOVE PICTURE',
    onclick: () => {
      pendingImage = '';
      picker.value = '';
      preview.replaceChildren();
      preview.textContent = (nickname.value || '?').slice(0, 1).toUpperCase();
      status.className = 'settings-status';
      status.textContent = 'Picture will be removed on SAVE.';
    },
  });

  const save = _acctSubmit('SAVE', key, async () => {
    const name = nickname.value.trim();
    if (!name) throw new Error('Pick a nickname.');
    if (_acct.account) {
      const body = { name };
      if (pendingImage !== null) body.avatar = pendingImage;
      _acct.account = Object.assign({}, _acct.account, (await _acctApi('profile', body)).account);
    }
    const profileBody = { name, rank: title.value.trim() };
    if (pendingImage !== null) profileBody.avatar = pendingImage;
    await _acctSyncProfile(profileBody);
    pendingImage = null;
    picker.value = '';
    window.dispatchEvent(new CustomEvent('data-account-changed', { detail: _acct.account }));
    addLog(`Nickname → ${name}`);
    return `Saved. Data will call you ${[title.value.trim(), name].filter(Boolean).join(' ')} from your next message.`;
  });

  return _acctCard('Nickname and picture',
    _acct.account
      ? 'Your nickname is what the dashboard shows, what Data calls you, and the name on your Marketplace and Forum posts. The picture goes with it.'
      : 'Your nickname is what the dashboard shows and what Data calls you. Sign in above to use the same name and picture on your Marketplace and Forum posts.',
    [
      _acctEl('div', { class: 'settings-avatar-row' }, [
        preview,
        _acctEl('div', { class: 'settings-avatar-actions' }, [
          _acctEl('label', { class: 'settings-opt settings-opt-file', text: 'CHOOSE PICTURE' }, [picker]),
          remove,
        ]),
      ]),
      _acctField('Nickname', nickname, 'For example: Gyani. 1 to 60 characters.'),
      _acctField('Title (optional)', title, 'Goes in front of your nickname — "Captain", "Dr.", or leave it empty for no title.'),
      _acctEl('div', { class: 'settings-editor-bar' }, [status, save]),
    ]);
}

async function _acctSyncProfile(body) {
  const res = await fetch(`${API_BASE}/user/profile`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  const out = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(out.error || 'Could not save your dashboard profile.');
  _acct.profile = out.user || _acct.profile;
  if (typeof bootCaptains === 'function') bootCaptains();   // repaint the header pill
  return _acct.profile;
}

// ── Sign-in details: username, email, password ──────────────────────────────
function _acctCredentialsCard() {
  const a = _acct.account;
  const key = 'credentials';
  const status = _acctStatus(key);
  const username = _acctInput({ maxlength: 32, autocomplete: 'username', value: a.username });
  const email = _acctInput({ type: 'email', maxlength: 254, autocomplete: 'email', value: a.email || '', placeholder: 'you@example.com' });
  const next = _acctInput({ type: 'password', maxlength: 128, autocomplete: 'new-password', placeholder: 'leave empty to keep it' });
  const confirm = _acctInput({ type: 'password', maxlength: 128, autocomplete: 'new-password', placeholder: 'repeat the new password' });
  const currentPassword = _acctInput({ type: 'password', maxlength: 128, autocomplete: 'current-password' });

  const save = _acctSubmit('UPDATE SIGN-IN DETAILS', key, async () => {
    const body = { current_password: currentPassword.value };
    const changes = [];
    if (username.value.trim().toLowerCase() !== a.username) { body.username = username.value.trim(); changes.push('username'); }
    if (email.value.trim() !== (a.email || '')) { body.email = email.value.trim(); changes.push('email'); }
    if (next.value) {
      if (next.value !== confirm.value) throw new Error('The two new passwords do not match.');
      body.password = next.value;
      changes.push('password');
    }
    if (!changes.length) throw new Error('Change a field first, then save.');
    if (!currentPassword.value) throw new Error('Enter your current password to confirm.');
    const out = await _acctApi('credentials', body);
    _acct.account = out.account;
    currentPassword.value = next.value = confirm.value = '';
    _acct.rerender = true;
    addLog(`Account updated: ${changes.join(', ')}`);
    return changes.includes('password')
      ? 'Updated. Every other signed-in device was signed out.'
      : `Updated your ${changes.join(' and ')}.`;
  });

  return _acctCard('Sign-in details',
    'Your current password confirms each of these changes, so a browser someone else left open cannot take the account over.',
    [
      _acctField('Username', username, 'You sign in with this. It also appears on your posts as @' + a.username + '.'),
      _acctField('Email', email, 'Optional, saved privately with your account. Never verified, never emailed, and it cannot recover a lost password.'),
      _acctField('New password', next, '12 to 128 characters. Leave empty to keep your current one.'),
      _acctField('Repeat new password', confirm),
      _acctField('Current password', currentPassword, 'Required to save anything in this section.'),
      _acctEl('div', { class: 'settings-editor-bar' }, [status, save]),
    ]);
}

// ── Crypto wallet addresses ─────────────────────────────────────────────────
// Receiving addresses only, recorded for the Captain's own reference. DATA
// never holds a key, signs a transaction or sends to them.
const ACCT_CHAINS = [
  ['bitcoin', 'Bitcoin'], ['ethereum', 'Ethereum'], ['solana', 'Solana'], ['base', 'Base'],
  ['polygon', 'Polygon'], ['arbitrum', 'Arbitrum'], ['optimism', 'Optimism'],
  ['bnb', 'BNB Smart Chain'], ['avalanche', 'Avalanche'], ['litecoin', 'Litecoin'],
  ['dogecoin', 'Dogecoin'], ['monero', 'Monero'], ['cardano', 'Cardano'],
  ['tron', 'Tron'], ['other', 'Other'],
];

function _acctWalletsCard() {
  const key = 'wallets';
  const status = _acctStatus(key);
  const list = _acctEl('div', { class: 'settings-wallets' });
  const rows = [];

  function addRow(wallet) {
    if (rows.length >= 12) {
      status.className = 'settings-status err';
      status.textContent = 'Twelve addresses is the limit.';
      return;
    }
    const chain = _acctEl('select', { class: 'settings-input settings-wallet-chain' });
    for (const [id, label] of ACCT_CHAINS) {
      const option = _acctEl('option', { value: id, text: label });
      if (wallet && wallet.chain === id) option.selected = true;
      chain.append(option);
    }
    const address = _acctInput({ class: 'settings-input settings-wallet-address', maxlength: 128, spellcheck: 'false', placeholder: 'receiving address', value: (wallet && wallet.address) || '' });
    const label = _acctInput({ class: 'settings-input settings-wallet-label', maxlength: 40, placeholder: 'label (optional)', value: (wallet && wallet.label) || '' });
    const row = _acctEl('div', { class: 'settings-wallet-row' }, [chain, address, label]);
    // A stored row the server could not re-validate is shown and flagged, not
    // hidden. Hiding it would drop the address from the next save silently.
    if (wallet && wallet.invalid) {
      row.classList.add('settings-wallet-bad');
      address.setAttribute('aria-invalid', 'true');
      row.append(_acctEl('small', { class: 'settings-field-hint settings-wallet-warning',
        text: 'Needs attention: ' + wallet.invalid + ' Fix or remove it before saving.' }));
    }
    const entry = { row, chain, address, label };
    row.append(_acctEl('button', {
      class: 'settings-wallet-remove', type: 'button', text: '✕', title: 'Remove this address',
      onclick: () => { row.remove(); rows.splice(rows.indexOf(entry), 1); if (!rows.length) list.append(empty); },
    }));
    rows.push(entry);
    empty.remove();
    list.append(row);
  }

  const empty = _acctEl('p', { class: 'settings-sub', text: 'No addresses saved.' });
  list.append(empty);
  for (const wallet of (_acct.account.wallets || [])) addRow(wallet);

  const add = _acctEl('button', { class: 'settings-opt', type: 'button', text: '+ ADD ADDRESS', onclick: () => addRow(null) });
  const currentPassword = _acctInput({ type: 'password', maxlength: 128, autocomplete: 'current-password' });

  const save = _acctSubmit('SAVE ADDRESSES', key, async () => {
    if (!currentPassword.value) throw new Error('Enter your current password to confirm.');
    const wallets = rows
      .filter(r => r.address.value.trim())
      .map(r => ({ chain: r.chain.value, address: r.address.value.trim(), label: r.label.value.trim() }));
    const out = await _acctApi('wallets', { current_password: currentPassword.value, wallets });
    _acct.account = out.account;
    currentPassword.value = '';
    _acct.rerender = true;
    addLog(`Wallet addresses saved (${wallets.length})`);
    return wallets.length ? `Saved ${wallets.length} address${wallets.length === 1 ? '' : 'es'}.` : 'All addresses removed.';
  });

  return _acctCard('Crypto wallet addresses',
    'Your own receiving addresses, saved privately with your account for your reference. DATA never holds a key, signs a transaction, or sends anything to them. Format checks cannot verify ownership or guarantee that an address is correct.',
    [
      list,
      _acctEl('div', { class: 'settings-opt-row' }, [add]),
      _acctField('Current password', currentPassword, 'Required — changing a payout address is exactly what someone else would try to do.'),
      _acctEl('div', { class: 'settings-editor-bar' }, [status, save]),
    ]);
}

function _acctDangerCard() {
  const key = 'session';
  const status = _acctStatus(key);
  const out = _acctSubmit('SIGN OUT', key, async () => {
    await _acctApi('logout', {});
    _acct.account = null;
    _acct.mode = 'login';
    window.dispatchEvent(new CustomEvent('data-account-changed', { detail: null }));
    _acct.rerender = true;
    addLog('Signed out of your DATA account');
    return { key: 'signin', text: 'Signed out.' };
  });
  return _acctCard('Session',
    'Signing out ends this browser\'s session. Your nickname and picture stay on the dashboard, and nothing on this computer is deleted.',
    [_acctEl('div', { class: 'settings-editor-bar' }, [status, out])]);
}

// Appearance: dark Minimal (default) and Cyber.
function _settingsCurrentTheme() {
  // Use the same theme selection as the bootstrap in index.html.
  return (typeof currentTheme === 'function') ? currentTheme() : 'minimal';
}
function _settingsPaintTheme() {
  const cur = _settingsCurrentTheme();
  document.querySelectorAll('#settings-theme-row .settings-opt').forEach(b =>
    b.classList.toggle('active', b.dataset.theme === cur));
  window.RewardThemes?.paint();
}
function settingsSetTheme(t) {
  if (typeof applyTheme === 'function') applyTheme(t);
  _settingsPaintTheme();
}

// ── Voice — retail ships a single engine (Kokoro); only the crew voice (which
//    officer answers) is user-selectable. F5/XTTS + model-tier rows are
//    intentionally omitted (they do not exist in retail). ─────────────────────
async function _settingsLoadVoice() {
  if (!CREW_VOICES_LIST.length) { try { await syncCrewVoiceToggle(); } catch (e) {} }
  _settingsPaintVoiceRow();
  _settingsLoadStt();
}
function _settingsPaintVoiceRow() {
  const row = document.getElementById('settings-voice-row');
  if (!row) return;
  if (!CREW_VOICES_LIST.length) { row.innerHTML = '<span class="settings-sub">No crew voices available.</span>'; return; }
  row.innerHTML = (CREW_VOICES_LIST || []).map(v =>
    `<button class="settings-opt${v.id === CREW_VOICE ? ' active' : ''}" data-voice="${v.id}" onclick="settingsSetCrewVoice('${v.id}')">${escapeHtml(AgentProfiles.name(v.id, v.name || v.id).toUpperCase())}</button>`).join('');
}
function settingsSetCrewVoice(id) { if (typeof setCrewVoice === 'function') setCrewVoice(id); _settingsPaintVoiceRow(); }

// ── STT (speech-to-text) tuning — model / beam size / compute precision ──────
// The retail Whisper engine. Lets the Captain trade accuracy for speed on a
// GPU-less machine and download new models on demand.
async function _settingsLoadStt() {
  try {
    const d = await (await fetch(`${API_BASE}/voice/stt`)).json();
    if (d && !d.error) { _sttState = d; _settingsPaintStt(); }
  } catch (e) { /* voice engine may be absent — silently skip */ }
}
function _settingsPaintStt() {
  const d = _sttState; if (!d || !d.config) return;
  // model row — each model is a button; ⤓ = not installed, ⏳ = downloading
  const mrow = document.getElementById('settings-stt-model-row');
  if (mrow) {
    mrow.innerHTML = (d.models || []).map(m => {
      const active = m.id === d.config.model;
      const dl = m.status === 'downloading';
      const err = m.status === 'error';
      const tag = dl ? ' ⏳' : (err ? ' ⚠' : (m.installed ? '' : ' ⤓'));
      const state = dl ? 'downloading…' : (err ? ('error: ' + (m.error || 'failed')) : (m.installed ? 'installed' : 'click to install'));
      const title = `${m.note} · ~${m.size_mb} MB · ${state}`;
      return `<button class="settings-opt${active ? ' active' : ''}${dl ? ' busy' : ''}" title="${title}" onclick="settingsSetSttModel('${m.id}')">${(m.label || m.id).toUpperCase()}${tag}</button>`;
    }).join('');
  }
  // beam slider
  const beam = document.getElementById('settings-stt-beam');
  const beamv = document.getElementById('settings-stt-beam-val');
  if (beam) beam.value = d.config.beam_size;
  if (beamv) beamv.textContent = `${d.config.beam_size} ${d.config.beam_size === 1 ? '(fastest, default)' : '(slower, more accurate)'}`;
  // compute precision row
  const crow = document.getElementById('settings-stt-compute-row');
  if (crow) {
    crow.innerHTML = (d.compute_types || []).map(c =>
      `<button class="settings-opt${c === d.config.compute_type ? ' active' : ''}" onclick="settingsSetCompute('${c}')">${c.toUpperCase()}</button>`).join('');
  }
  // poll while anything is downloading; stop when idle
  const anyDl = (d.models || []).some(m => m.status === 'downloading');
  if (anyDl && !_sttPollTimer) {
    _sttPollTimer = setInterval(_settingsLoadStt, 2000);
  } else if (!anyDl && _sttPollTimer) {
    clearInterval(_sttPollTimer); _sttPollTimer = null;
  }
}
async function _sttPost(body) {
  try {
    const d = await (await fetch(`${API_BASE}/voice/stt`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })).json();
    if (d.error) { addLog(`STT setting failed: ${d.error}`); return null; }
    if (d.config) { _sttState = Object.assign({}, _sttState, { config: d.config, models: d.models || _sttState.models }); _settingsPaintStt(); }
    return d;
  } catch (e) { addLog(`STT setting error: ${e.message || e}`); return null; }
}
async function settingsSetSttModel(id) {
  const m = (_sttState.models || []).find(x => x.id === id);
  await _sttPost({ model: id });
  if (m && !m.installed && m.status !== 'downloading') {
    try {
      await fetch(`${API_BASE}/voice/stt/install`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model: id }) });
      addLog(`Downloading STT model ${id} (~${m.size_mb} MB)…`);
    } catch (e) { addLog(`STT install error: ${e.message || e}`); }
    _settingsLoadStt();   // refresh → shows ⏳ and starts the poll
  } else {
    addLog(`STT model → ${id}`);
  }
}
function settingsSetBeam(v) {
  const n = parseInt(v);
  const beamv = document.getElementById('settings-stt-beam-val');
  if (beamv) beamv.textContent = `${n} ${n === 1 ? '(fastest, default)' : '(slower, more accurate)'}`;
  _sttPost({ beam_size: n, best_of: n });
}
function settingsSetCompute(c) { _sttPost({ compute_type: c }); }

// ── Default LLM ─────────────────────────────────────────────
async function _settingsLoadModel() {
  try {
    const [d, u] = await Promise.all([
      fetch(`${API_BASE}/providers`).then(r => r.json()),
      fetch(`${API_BASE}/usage`).then(r => r.ok ? r.json() : null).catch(() => null),
    ]);
    const row = document.getElementById('settings-model-row');
    if (!row) return;
    row.innerHTML = (d.providers || []).map(p =>
      `<button class="settings-opt${p.id === d.active ? ' active' : ''}" ${p.available ? '' : 'disabled'} data-prov="${p.id}" onclick="settingsSetModel('${p.id}')" title="${(p.model || '')}${p.available ? '' : ' — not installed'}">${(p.label || p.id).toUpperCase()}</button>`).join('');
    _settingsRenderBackup(d.providers || [], d.active, u);
  } catch (e) { addLog(`Providers load failed: ${e.message || e}`); }
}
async function settingsSetModel(id) {
  if (typeof setProvider === 'function') { await setProvider(id); }
  _settingsLoadModel();
  fetchUsage();   // the failover line names the default model
}

// ── Backup LLM (usage-limit failover target) ────────────────
// Families share one account, so a backup in the default's family would run
// out at the same moment. Mirrors provider_failover.family().
function _llmFamily(id) {
  id = id || '';
  for (const f of ['claude', 'codex', 'gemini', 'grok', 'ollama']) {
    if (id.startsWith(f)) return f;
  }
  return null;
}
function _llmFamilyLabel(f) {
  return ({ claude: 'Claude', codex: 'Codex', gemini: 'Gemini', grok: 'Grok', ollama: 'Ollama' })[f] || f || '';
}

function _settingsRenderBackup(providers, active, u) {
  const row = document.getElementById('settings-backup-row');
  if (!row) return;
  const choice = (u && u.backup) || 'auto';
  const defFam = _llmFamily(active);
  const auto = `<button class="settings-opt${choice === 'auto' ? ' active' : ''}" data-backup="auto" onclick="settingsSetBackup('auto')" title="Claude and Codex cover each other, matching speed tiers">AUTOMATIC</button>`;
  row.innerHTML = auto + providers.filter(p => _llmFamily(p.id) && (!p.hidden || p.id === choice)).map(p => {
    const same = _llmFamily(p.id) === defFam;
    const why = !p.available ? ' (not installed)' : same ? ' (same account as the default model)' : '';
    return `<button class="settings-opt${p.id === choice ? ' active' : ''}" ${p.available && !same ? '' : 'disabled'} data-backup="${p.id}" onclick="settingsSetBackup('${p.id}')" title="${escapeHtml((p.model || '') + why)}">${escapeHtml((p.label || p.id).toUpperCase())}</button>`;
  }).join('');
}

async function settingsSetBackup(id) {
  try {
    const res = await fetch(`${API_BASE}/failover`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ backup: id }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    _renderUsage(data);
    addLog(`Backup LLM → ${id === 'auto' ? 'automatic' : id}`);
  } catch (e) {
    addLog(`Backup LLM change failed: ${e.message || e}`);
  }
  _settingsLoadModel();
}

// ── Crew personalities ──────────────────────────────────────
async function _settingsLoadCrew() {
  try {
    const [response, profiles] = await Promise.all([
      fetch(`${API_BASE}/agents`), AgentProfiles.load(),
    ]);
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || 'Could not load personalities.');
    const files = new Map((data.agents || []).map(agent => [agent.id, agent]));
    _settingsAgents = profiles.map(profile => ({ ...files.get(profile.id), ...profile }));
    const pick = document.getElementById('settings-crew-pick');
    if (pick) pick.replaceChildren(..._settingsAgents.map(agent => {
      const button = document.createElement('button');
      button.type = 'button'; button.className = 'settings-opt'; button.dataset.agent = agent.id;
      button.textContent = agent.name.toUpperCase();
      button.addEventListener('click', () => settingsPickAgent(agent.id));
      return button;
    }));
    const selected = _settingsAgents.some(agent => agent.id === _settingsActiveAgent) ? _settingsActiveAgent : 'data';
    settingsPickAgent(selected);
  } catch (error) {
    const host = document.getElementById('settings-crew-avatar');
    if (host) host.textContent = 'Profiles could not be loaded. Restart the dashboard if it has not loaded the update. ' + (error.message || '');
    addLog(`Crew profiles load failed: ${error.message || error}`);
  }
}
function settingsPickAgent(id) {
  _settingsActiveAgent = id;
  const agent = _settingsAgents.find(item => item.id === id);
  const editor = document.getElementById('settings-crew-editor');
  const path = document.getElementById('settings-crew-path');
  const save = document.getElementById('settings-crew-save');
  if (editor) {
    editor.value = agent?.content || '';
    editor.disabled = !agent?.path;
    editor.placeholder = agent?.path ? 'Edit the personality instructions.' : 'This agent uses its built-in personality. Its display name and picture can be edited above.';
  }
  if (path) path.textContent = agent?.path || '';
  if (save) save.disabled = !agent?.path;
  document.querySelectorAll('#settings-crew-pick .settings-opt').forEach(button =>
    button.classList.toggle('active', button.dataset.agent === id));
  AgentProfiles.renderEditor(agent);
}
async function settingsSaveAgent() {
  if (!_settingsActiveAgent) { addLog('Pick an officer first'); return; }
  const ed = document.getElementById('settings-crew-editor');
  const btn = document.getElementById('settings-crew-save');
  try {
    const d = await (await fetch(`${API_BASE}/agents`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: _settingsActiveAgent, content: ed.value }) })).json();
    if (d.error) { addLog(`Save failed: ${d.error}`); return; }
    const a = _settingsAgents.find(x => x.id === _settingsActiveAgent); if (a) a.content = ed.value;
    addLog(`Personality saved → ${_settingsActiveAgent} (${d.bytes} bytes)`);
    _flashSaved(btn);
  } catch (e) { addLog(`Save error: ${e.message || e}`); }
}

// ── Memory ──────────────────────────────────────────────────
async function _settingsLoadMemory() {
  try {
    const d = await (await fetch(`${API_BASE}/crew-memory`)).json();
    const ed = document.getElementById('settings-memory-editor');
    const pa = document.getElementById('settings-memory-path');
    if (ed) ed.value = d.content || '';
    if (pa) pa.textContent = d.path || '';
  } catch (e) { addLog(`Memory load failed: ${e.message || e}`); }
}
async function settingsSaveMemory() {
  const ed = document.getElementById('settings-memory-editor');
  const btn = document.getElementById('settings-memory-save');
  try {
    const d = await (await fetch(`${API_BASE}/crew-memory`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ content: ed.value }) })).json();
    if (d.error) { addLog(`Memory save failed: ${d.error}`); return; }
    addLog(`Memory saved (${d.bytes} bytes)`);
    _flashSaved(btn);
  } catch (e) { addLog(`Memory save error: ${e.message || e}`); }
}

// ── Conversation history (Memory Banks) ─────────────────────
function _settingsHistEscape(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}
function _settingsHistTime(ts) {
  if (!ts) return '';
  try {
    const d = new Date(ts);
    if (isNaN(d.getTime())) return '';
    return d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  } catch (e) { return ''; }
}
function _settingsHistPane(p) {
  if (!p || p === '(main)') return 'MAIN';
  // pane looks like "C:\path\to\project::sessionid" — show the folder leaf.
  const folder = String(p).split('::', 1)[0];
  const leaf = folder.split(/[\\/]/).filter(Boolean).pop();
  return (leaf || folder || 'MAIN').toUpperCase();
}
function _settingsRenderTurns(turns) {
  const list = document.getElementById('settings-history-list');
  if (!list) return;
  if (!turns || !turns.length) {
    list.innerHTML = '<div class="settings-history-empty">No conversation turns found.</div>';
    return;
  }
  list.innerHTML = turns.map(t => {
    const role = (t.role === 'user') ? 'CAPTAIN' : 'DATA';
    const roleCls = (t.role === 'user') ? 'user' : 'data';
    const body = _settingsHistEscape(t.content);
    return `<div class="settings-history-item ${roleCls}">
      <div class="settings-history-meta">
        <span class="settings-history-role">${role}</span>
        <span class="settings-history-pane">${_settingsHistEscape(_settingsHistPane(t.pane))}</span>
        <span class="settings-history-ts">${_settingsHistEscape(_settingsHistTime(t.ts))}</span>
      </div>
      <div class="settings-history-text">${body}</div>
    </div>`;
  }).join('');
}
async function _settingsLoadConvo() {
  const list = document.getElementById('settings-history-list');
  if (list) list.innerHTML = '<div class="settings-history-empty">Loading recent turns…</div>';
  const q = document.getElementById('settings-history-q');
  if (q) q.value = '';
  try {
    const d = await (await fetch(`${API_BASE}/history?limit=60`)).json();
    if (d.error) { if (list) list.innerHTML = `<div class="settings-history-empty">Error: ${_settingsHistEscape(d.error)}</div>`; return; }
    _settingsRenderTurns(d.turns || []);
  } catch (e) {
    if (list) list.innerHTML = `<div class="settings-history-empty">Failed to load history: ${_settingsHistEscape(e.message || e)}</div>`;
  }
}
async function settingsSearchHistory() {
  const q = document.getElementById('settings-history-q');
  const list = document.getElementById('settings-history-list');
  const query = (q && q.value || '').trim();
  if (!query) { _settingsLoadConvo(); return; }
  if (list) list.innerHTML = '<div class="settings-history-empty">Searching the Memory Banks…</div>';
  try {
    const url = `${API_BASE}/search-history?query=${encodeURIComponent(query)}&k=20&scope=all&format=text`;
    const txt = await (await fetch(url)).text();
    if (list) list.innerHTML = `<pre class="settings-history-results">${_settingsHistEscape(txt)}</pre>`;
  } catch (e) {
    if (list) list.innerHTML = `<div class="settings-history-empty">Search failed: ${_settingsHistEscape(e.message || e)}</div>`;
  }
}

function _flashSaved(btn) {
  if (!btn) return;
  const old = btn.textContent;
  btn.textContent = '✓ SAVED';
  btn.classList.add('saved');
  setTimeout(() => { btn.textContent = old; btn.classList.remove('saved'); }, 1400);
}

// Apply persisted conversation-tuning overrides at startup (no-op unless the
// Captain has moved the sliders before — so zero impact on defaults).
(function _settingsApplyConvoOverrides() {
  try {
    const m = parseFloat(localStorage.getItem('convo-mic-threshold'));
    const s = parseInt(localStorage.getItem('convo-silence-hold'));
    if (typeof CONVO !== 'undefined') {
      if (!isNaN(m)) { CONVO.threshold = m; CONVO.calibrated = true; }
      if (!isNaN(s)) CONVO.SILENCE_HOLD_MS = s;
    }
  } catch (e) {}
})();

// ═══════════════════════════════════════════════════════════════
//  CONNECTIONS HUB — data-driven widget grid + reusable slide-in
//  (panel id stays "widgets"; visible caption is "CONNECTIONS")
// ═══════════════════════════════════════════════════════════════

// Small local HTML escaper (avoids depending on escapeHtml's arg name).
function _wEsc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// ── Widget registry (append entries here; nothing else changes) ──
const WIDGETS = [
  {
    id: 'email-inboxes',
    title: 'Email Inboxes',
    icon: '✉',
    desc: 'Connect and manage your email accounts.',
    open: openEmailInboxesWidget,
    statusProbe: async () => {
      try {
        const r = await fetch(`${API_BASE}/mail/accounts`);
        const d = await r.json();
        return (d.accounts && d.accounts.length) ? 'connected' : 'available';
      } catch { return 'available'; }
    },
  },
];

// ── Grid renderer (maps registry → cards; never hard-codes a widget) ──
async function renderWidgetsGrid(force = false) {
  const grid = document.getElementById('widgets-grid');
  if (!grid) return;
  if (force) playDataSound && playDataSound('confirm');

  // Resolve statuses in parallel; default 'available'.
  const statuses = await Promise.all(WIDGETS.map(async w => {
    if (typeof w.statusProbe === 'function') {
      try { return await w.statusProbe(); } catch { return 'available'; }
    }
    return 'available';
  }));

  const label = { connected: 'Connected', available: 'Available', setup: 'Needs setup' };
  const builtinCards = WIDGETS.map((w, i) => {
    const st = statuses[i] || 'available';
    return `<button class="widget-card" data-widget-id="${_wEsc(w.id)}" onclick="openWidget('${_wEsc(w.id)}')">
      <span class="widget-card-icon">${_wEsc(w.icon)}</span>
      <span class="widget-card-title">${_wEsc(w.title)}</span>
      <span class="widget-card-desc">${_wEsc(w.desc)}</span>
      <span class="widget-card-status status-${st}">${label[st] || 'Available'}</span>
    </button>`;
  }).join('');

  // Custom (user-defined) app launchers — stored locally, added by the Captain.
  const customs = loadCustomApps();
  const customCards = customs.map(c => `
    <button class="widget-card" data-widget-id="custom:${_wEsc(c.id)}" onclick="openCustomApp('${_wEsc(c.id)}')">
      <span class="widget-card-icon">${_wEsc(c.icon || '🔗')}</span>
      <span class="widget-card-title">${_wEsc(c.title)}</span>
      <span class="widget-card-desc">${_wEsc(c.desc || c.url)}</span>
      <span class="widget-card-status status-connected">Custom</span>
    </button>`).join('');

  // Always-last "add your own" tile.
  const addCard = `
    <button class="widget-card widget-card-add" onclick="openCustomAppForm()">
      <span class="widget-card-icon">➕</span>
      <span class="widget-card-title">Add your own</span>
      <span class="widget-card-desc">Create a custom app that opens any link or tool you use.</span>
      <span class="widget-card-status status-available">New</span>
    </button>`;

  grid.innerHTML = builtinCards + customCards + addCard;

  const connected = statuses.filter(s => s === 'connected').length + customs.length;
  const total = WIDGETS.length + customs.length;
  const pill = document.getElementById('widgets-count-pill');
  if (pill) pill.textContent = `${connected}/${total} connected`;
}

// ── Custom apps (user-defined launchers, persisted in localStorage) ──
function loadCustomApps() {
  try { return JSON.parse(localStorage.getItem('data-custom-apps') || '[]'); }
  catch { return []; }
}
function saveCustomApps(list) {
  localStorage.setItem('data-custom-apps', JSON.stringify(list));
}
function openCustomApp(id) {
  const c = loadCustomApps().find(x => x.id === id);
  if (!c) return;
  playDataSound && playDataSound('confirm');
  openSlideIn(c.title || 'Custom app',
    `<div class="widget-section-label">Custom app</div>
     <div class="inbox-row"><span class="widget-card-icon" style="font-size:22px">${_wEsc(c.icon || '🔗')}</span>
       <div class="inbox-row-main">
         <div class="inbox-row-label">${_wEsc(c.title)}</div>
         <div class="inbox-row-addr">${_wEsc(c.url)}</div>
         ${c.desc ? `<div class="inbox-row-host">${_wEsc(c.desc)}</div>` : ''}
       </div>
     </div>
     <div class="widget-actions">
       <a class="data-btn-sm teal" href="${_wEsc(c.url)}" target="_blank" rel="noopener">OPEN ↗</a>
       <button class="data-btn-sm orange" onclick="removeCustomApp('${_wEsc(c.id)}')">REMOVE</button>
     </div>`);
}
function openCustomAppForm() {
  playDataSound && playDataSound('confirm');
  openSlideIn('Add a custom app',
    `<form class="widget-form" id="custom-app-form" onsubmit="return addCustomAppSubmit(event)">
       <label>App name</label>
       <input id="ca-title" type="text" autocomplete="off" placeholder="e.g. Notion" required />
       <label>Link (URL)</label>
       <input id="ca-url" type="text" autocomplete="off" placeholder="https://…" required />
       <label>Icon <span style="opacity:.6">(an emoji, optional)</span></label>
       <input id="ca-icon" type="text" maxlength="4" autocomplete="off" placeholder="🔗" />
       <label>Description <span style="opacity:.6">(optional)</span></label>
       <input id="ca-desc" type="text" autocomplete="off" placeholder="What this app is for" />
       <div class="widget-error" id="ca-error"></div>
       <div class="widget-actions">
         <button type="submit" class="data-btn-sm teal">ADD APP</button>
       </div>
     </form>`);
}
function addCustomAppSubmit(ev) {
  ev.preventDefault();
  const err = document.getElementById('ca-error');
  err.textContent = '';
  const val = id => (document.getElementById(id).value || '').trim();
  const title = val('ca-title');
  let url = val('ca-url');
  if (!title || !url) { err.textContent = 'Name and link are both required.'; return false; }
  if (!/^[a-z]+:\/\//i.test(url)) url = 'https://' + url;
  const list = loadCustomApps();
  list.push({ id: 'ca_' + Date.now().toString(36), title, url, icon: val('ca-icon') || '🔗', desc: val('ca-desc') });
  saveCustomApps(list);
  addLog && addLog(`Custom app added: ${title}`);
  closeSlideIn();
  renderWidgetsGrid();
  return false;
}
function removeCustomApp(id) {
  if (!confirm('Remove this custom app?')) return;
  saveCustomApps(loadCustomApps().filter(x => x.id !== id));
  addLog && addLog('Custom app removed');
  closeSlideIn();
  renderWidgetsGrid();
}

// ── Reusable slide-in open/close API (any widget calls these) ──
function openSlideIn(title, bodyHtml) {
  document.getElementById('slidein-title').textContent = title;
  document.getElementById('slidein-body').innerHTML = bodyHtml;
  document.getElementById('slidein').classList.add('open');
  document.getElementById('slidein-backdrop').classList.add('open');
  document.getElementById('slidein').setAttribute('aria-hidden', 'false');
}
function closeSlideIn() {
  const el = document.getElementById('slidein');
  if (!el || !el.classList.contains('open')) return;
  el.classList.remove('open');
  document.getElementById('slidein-backdrop').classList.remove('open');
  el.setAttribute('aria-hidden', 'true');
}
function openWidget(id) {
  const w = WIDGETS.find(x => x.id === id);
  if (!w) return;
  playDataSound && playDataSound('confirm');
  openSlideIn(w.title, '<div class="slidein-loading">Loading…</div>');
  try { w.open(); } catch (e) {
    document.getElementById('slidein-body').innerHTML =
      `<div class="widget-error">Failed to open: ${_wEsc(e.message || e)}</div>`;
  }
}
// "+ ADD" → picker of registry widgets (connect the ones not yet connected).
async function openAddWidgetPicker() {
  playDataSound && playDataSound('confirm');
  openSlideIn('Add a connection', '<div class="slidein-loading">Loading…</div>');
  const rows = await Promise.all(WIDGETS.map(async w => {
    let st = 'available';
    if (typeof w.statusProbe === 'function') { try { st = await w.statusProbe(); } catch (e) {} }
    return { w, st };
  }));
  const items = rows.map(({ w, st }) => `
    <div class="inbox-row">
      <span class="widget-card-icon" style="font-size:20px">${_wEsc(w.icon)}</span>
      <div class="inbox-row-main">
        <div class="inbox-row-label">${_wEsc(w.title)}</div>
        <div class="inbox-row-addr">${_wEsc(w.desc)}</div>
      </div>
      <button class="data-btn-sm ${st === 'connected' ? 'teal' : 'orange'}"
        onclick="openWidget('${_wEsc(w.id)}')">${st === 'connected' ? 'MANAGE' : 'CONNECT'}</button>
    </div>`).join('');
  document.getElementById('slidein-body').innerHTML =
    `<div class="widget-section-label">Available connections</div>${items}`;
}
// One slide-in only → Esc closes it. (Registered once.)
if (!window.__slideinEscBound) {
  window.__slideinEscBound = true;
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeSlideIn(); });
}

// ── Widget #1: Email Inboxes ────────────────────────────────────
// Providers with an `oauth` key connect through that provider's consent screen
// (no password stored). Everything else uses the manual IMAP / app-password lane.
const MAIL_PRESETS = {
  gmail:    { oauth: 'google', imap_host: 'imap.gmail.com', imap_port: 993, smtp_host: 'smtp.gmail.com', smtp_port: 465 },
  outlook:  { oauth: 'microsoft', imap_host: 'outlook.office365.com', imap_port: 993, smtp_host: 'smtp.office365.com', smtp_port: 587 },
  icloud:   { imap_host: 'imap.mail.me.com',    imap_port: 993, smtp_host: 'smtp.mail.me.com',    smtp_port: 587 },
  fastmail: { imap_host: 'imap.fastmail.com',   imap_port: 993, smtp_host: 'smtp.fastmail.com',   smtp_port: 465 },
  yahoo:    { imap_host: 'imap.mail.yahoo.com', imap_port: 993, smtp_host: 'smtp.mail.yahoo.com', smtp_port: 465 },
  custom:   { imap_host: '', imap_port: 993, smtp_host: '', smtp_port: 465 },
};

// Per-provider copy for the OAuth connect lane.
const OAUTH_PROVIDERS = {
  google: {
    label: 'CONNECT WITH GOOGLE',
    hint: `Sign in through Google. DATA never sees or stores your password —
      Google issues a limited token you can revoke anytime at
      <a href="https://myaccount.google.com/permissions" target="_blank" rel="noopener">myaccount.google.com/permissions</a>.
      Your email address is read from Google automatically.`,
  },
  microsoft: {
    label: 'CONNECT WITH MICROSOFT',
    hint: `Sign in through Microsoft (Outlook, Office 365, Hotmail). DATA never sees or stores
      your password — Microsoft issues a limited token you can revoke anytime at
      <a href="https://account.live.com/consent/Manage" target="_blank" rel="noopener">account.live.com</a>.
      Your email address is read from Microsoft automatically.`,
  },
};

// Entry point from the CONNECTIONS grid. If ≥1 inbox is connected we open
// straight into the reader (real messages); otherwise we open the manage view
// so the Captain can connect one.
function openEmailInboxesWidget() {
  // Full-screen cockpit (unified inboxes, triage, read/reply, agent overlay).
  openEmailCockpit();
}

async function emailHome() {
  const body = document.getElementById('slidein-body');
  let accts = [];
  try {
    const r = await fetch(`${API_BASE}/mail/accounts`);
    accts = (await r.json()).accounts || [];
  } catch (e) {
    body.innerHTML = `<div class="widget-error">Could not reach the bridge: ${_wEsc(e.message || e)}
      (is the server running on :7777?)</div>`;
    return;
  }
  if (!accts.length) { emailManageView(); return; }
  emailInboxView(accts[0].label);
}

// ── Reader: unread message list for one account ──────────────────
async function emailInboxView(account) {
  const body = document.getElementById('slidein-body');
  // Re-fetch accounts so the selector is always accurate (cheap local read).
  let accts = [];
  try { accts = (await (await fetch(`${API_BASE}/mail/accounts`)).json()).accounts || []; } catch (e) {}
  if (!account && accts[0]) account = accts[0].label;
  window.__emailActiveAcct = account;
  document.getElementById('slidein-title').textContent = `Email — ${account || ''}`;

  const selector = (accts.length > 1)
    ? `<select id="email-acct-sel" onchange="emailInboxView(this.value)">` +
      accts.map(a => `<option value="${_wEsc(a.label)}" ${a.label === account ? 'selected' : ''}>${_wEsc(a.label)}</option>`).join('') +
      `</select>`
    : `<span class="email-acct-name">${_wEsc(account || '')}</span>`;

  body.innerHTML =
    `<div class="email-toolbar">
       ${selector}
       <div class="email-toolbar-actions">
         <button class="data-btn-sm yellow" title="Refresh" onclick="emailInboxView('${_wEsc(account)}')">↻</button>
         <button class="data-btn-sm blue" onclick="emailManageView()">Manage</button>
       </div>
     </div>
     <div id="email-list"><div class="slidein-loading">Loading inbox…</div></div>`;

  const list = document.getElementById('email-list');
  try {
    const r = await fetch(`${API_BASE}/mail/unread?account=${encodeURIComponent(account)}&limit=30`);
    const d = await r.json();
    const all = d.messages || [];
    const msgs = all.filter(m => !m.error);
    const errs = all.filter(m => m.error);
    if (!msgs.length && errs.length) {
      list.innerHTML = `<div class="widget-error">Could not open this inbox: ${_wEsc(errs[0].error)}</div>`;
      return;
    }
    if (!msgs.length) {
      list.innerHTML = `<div class="widget-empty">No unread messages. Inbox zero, Captain. ✨</div>`;
      return;
    }
    list.innerHTML = `<div class="widget-section-label">${msgs.length} unread</div>` + msgs.map(m => `
      <button class="email-msg" onclick="emailReadView('${_wEsc(account)}','${_wEsc(m.id)}')">
        <div class="email-msg-top">
          <span class="email-msg-from">${_wEsc(_emailName(m.from))}</span>
          <span class="email-msg-date">${_wEsc(_emailDate(m.date))}</span>
        </div>
        <div class="email-msg-subj">${_wEsc(m.subject || '(no subject)')}</div>
      </button>`).join('');
  } catch (e) {
    list.innerHTML = `<div class="widget-error">Could not load inbox: ${_wEsc(e.message || e)}</div>`;
  }
}

// ── Reader: one message body ─────────────────────────────────────
async function emailReadView(account, id) {
  const body = document.getElementById('slidein-body');
  document.getElementById('slidein-title').textContent = `Email — ${account}`;
  body.innerHTML =
    `<div class="email-toolbar">
       <button class="data-btn-sm blue" onclick="emailInboxView('${_wEsc(account)}')">← Inbox</button>
     </div>
     <div id="email-read"><div class="slidein-loading">Opening message…</div></div>`;
  const box = document.getElementById('email-read');
  try {
    const r = await fetch(`${API_BASE}/mail/read?account=${encodeURIComponent(account)}&id=${encodeURIComponent(id)}`);
    const m = await r.json();
    if (m.error) { box.innerHTML = `<div class="widget-error">${_wEsc(m.error)}</div>`; return; }
    const replyAddr = _emailAddr(m.from);
    const replySubj = /^re:/i.test(m.subject || '') ? m.subject : `Re: ${m.subject || ''}`;
    const mailto = replyAddr
      ? `mailto:${encodeURIComponent(replyAddr)}?subject=${encodeURIComponent(replySubj)}`
      : '';
    box.innerHTML =
      `<div class="email-read-subj">${_wEsc(m.subject || '(no subject)')}</div>
       <div class="email-read-meta"><span class="email-k">From</span><span>${_wEsc(m.from || '')}</span></div>
       ${m.to ? `<div class="email-read-meta"><span class="email-k">To</span><span>${_wEsc(m.to)}</span></div>` : ''}
       ${m.cc ? `<div class="email-read-meta"><span class="email-k">Cc</span><span>${_wEsc(m.cc)}</span></div>` : ''}
       <div class="email-read-meta"><span class="email-k">Date</span><span>${_wEsc(m.date || '')}</span></div>
       <div class="email-read-body">${_wEsc(m.body || '(no readable text body)')}</div>
       ${m.truncated ? `<div class="widget-note">Message truncated for display.</div>` : ''}
       ${mailto ? `<div class="widget-actions"><a class="data-btn-sm teal" href="${mailto}">REPLY ↗</a></div>` : ''}`;
  } catch (e) {
    box.innerHTML = `<div class="widget-error">Could not open message: ${_wEsc(e.message || e)}</div>`;
  }
}

// ── Manage view: connected inboxes + add form (the old default) ──
function emailManageView() {
  const body = document.getElementById('slidein-body');
  document.getElementById('slidein-title').textContent = 'Email — Manage inboxes';
  body.innerHTML =
    `<div class="email-toolbar">
       <button class="data-btn-sm blue" onclick="emailHome()">← Back to inbox</button>
     </div>
     <div id="inbox-list"><div class="slidein-loading">Loading inboxes…</div></div>
     <div class="widget-section-label">Add an inbox</div>
     ${_inboxFormHtml()}`;
  refreshInboxList();
  _bindPreset();
}

// Pull a friendly display name out of a "Name <addr>" From header.
function _emailName(from) {
  if (!from) return '(unknown sender)';
  const m = from.match(/^\s*"?([^"<]+?)"?\s*<[^>]+>\s*$/);
  if (m && m[1].trim()) return m[1].trim();
  return from.trim();
}
// Pull the bare address out of a "Name <addr>" From header.
function _emailAddr(from) {
  if (!from) return '';
  const m = from.match(/<([^>]+)>/);
  if (m) return m[1].trim();
  const bare = from.match(/[^\s<>@]+@[^\s<>@]+/);
  return bare ? bare[0] : '';
}
// Compact date: keep the "Wed, 2 Jul 2026 14:33" part, drop the timezone tail.
function _emailDate(d) {
  if (!d) return '';
  const s = String(d).replace(/\s*\([^)]*\)\s*$/, '').trim();
  const parts = s.split(/\s+/);
  if (parts.length >= 5) return `${parts.slice(0, 4).join(' ')} ${parts[4].slice(0, 5)}`;
  return s;
}

function _inboxFormHtml() {
  return `<form class="widget-form" id="inbox-form" onsubmit="return addInboxSubmit(event)">
    <label>Provider</label>
    <select id="inbox-preset">
      <option value="gmail">Gmail</option>
      <option value="icloud">iCloud</option>
      <option value="fastmail">Fastmail</option>
      <option value="yahoo">Yahoo</option>
      <option value="outlook">Outlook / Microsoft 365</option>
      <option value="custom">Custom (other)</option>
    </select>
    <div id="inbox-outlook-note"></div>
    <label>Label <span style="opacity:.6">(a short name, e.g. "personal")</span></label>
    <input id="inbox-label" type="text" autocomplete="off" placeholder="personal" required />

    <!-- Connection method — shown only for providers that support BOTH lanes (Gmail, Outlook). -->
    <div id="inbox-method-row" style="display:none">
      <label>Connection method</label>
      <div class="inbox-method-toggle">
        <label class="inbox-method-opt"><input type="radio" name="inbox-method" value="oauth" checked onchange="_applyInboxPreset()"> One-click sign-in <span style="opacity:.6">(recommended, no password)</span></label>
        <label class="inbox-method-opt"><input type="radio" name="inbox-method" value="manual" onchange="_applyInboxPreset()"> App password (IMAP)</label>
      </div>
    </div>

    <!-- OAuth block — shown for Gmail (Google) and Outlook (Microsoft). No password stored. -->
    <div id="inbox-oauth-block" style="display:none">
      <div class="widget-form-hint" id="inbox-oauth-hint"></div>
      <div class="widget-error" id="inbox-oauth-error"></div>
      <div class="widget-note" id="inbox-oauth-status" style="display:none"></div>
      <div class="widget-actions">
        <button type="button" class="data-btn-sm teal" id="inbox-oauth-btn" data-provider="google" onclick="connectOAuth()">CONNECT WITH GOOGLE</button>
      </div>
    </div>

    <!-- Manual block — app password / IMAP, for every non-OAuth provider. -->
    <div id="inbox-manual-block">
      <div class="widget-note" id="inbox-manual-note" style="display:none"></div>
      <label>Email address</label>
      <input id="inbox-address" type="email" autocomplete="off" placeholder="you@example.com" />
      <label>App password</label>
      <input id="inbox-password" type="password" autocomplete="new-password" placeholder="app-specific password" />
      <div class="widget-form-hint">This is <strong>not</strong> your normal login password. It is an app-specific
        password you generate in your email provider's security settings.</div>
      <label>Display name <span style="opacity:.6">(optional)</span></label>
      <input id="inbox-name" type="text" autocomplete="off" placeholder="Your Name" />
      <div class="form-row2">
        <div><label>IMAP host</label><input id="inbox-imap-host" type="text" /></div>
        <div><label>IMAP port</label><input id="inbox-imap-port" type="number" value="993" /></div>
      </div>
      <div class="form-row2">
        <div><label>SMTP host</label><input id="inbox-smtp-host" type="text" /></div>
        <div><label>SMTP port</label><input id="inbox-smtp-port" type="number" value="465" /></div>
      </div>
      <div class="widget-error" id="inbox-error"></div>
      <div class="widget-actions">
        <button type="submit" class="data-btn-sm teal" id="inbox-submit">CONNECT INBOX</button>
      </div>
    </div>
  </form>`;
}

// Manual-lane app-password copy for the OAuth providers (shown when the Captain
// picks "App password (IMAP)" instead of one-click sign-in).
const MANUAL_NOTES = {
  gmail: `Generate a Gmail <strong>app password</strong> at
    <a href="https://myaccount.google.com/apppasswords" target="_blank" rel="noopener">myaccount.google.com/apppasswords</a>
    (requires 2-Step Verification). Paste it below — it is stored locally, never your normal password.`,
  outlook: `Most Microsoft accounts now <strong>require</strong> one-click sign-in — app passwords only work if
    your account still allows IMAP/basic auth. If this fails, switch back to one-click sign-in above.`,
};

// Applies the current provider + connection-method selection to the form.
// Exposed at module scope so the method radios can re-run it on change.
function _applyInboxPreset() {
  const sel = document.getElementById('inbox-preset');
  if (!sel) return;
  const p = MAIL_PRESETS[sel.value] || MAIL_PRESETS.custom;
  const note = document.getElementById('inbox-outlook-note');
  const submit = document.getElementById('inbox-submit');
  const oauthBlock = document.getElementById('inbox-oauth-block');
  const manualBlock = document.getElementById('inbox-manual-block');
  const methodRow = document.getElementById('inbox-method-row');
  const manualNote = document.getElementById('inbox-manual-note');

  // A provider with an `oauth` key supports BOTH lanes → show the method chooser.
  // Everything else is manual-only (no method row).
  const chosen = document.querySelector('input[name="inbox-method"]:checked');
  const method = chosen ? chosen.value : 'oauth';
  if (methodRow) methodRow.style.display = p.oauth ? '' : 'none';

  // OAuth lane: provider supports it AND the Captain chose one-click.
  if (p.oauth && method === 'oauth') {
    if (note) note.innerHTML = '';
    if (oauthBlock) oauthBlock.style.display = '';
    if (manualBlock) manualBlock.style.display = 'none';
    const cfg = OAUTH_PROVIDERS[p.oauth] || OAUTH_PROVIDERS.google;
    const hint = document.getElementById('inbox-oauth-hint');
    const btn = document.getElementById('inbox-oauth-btn');
    if (hint) hint.innerHTML = cfg.hint;
    if (btn) { btn.dataset.provider = p.oauth; btn.textContent = cfg.label; btn.disabled = false; }
    const oe = document.getElementById('inbox-oauth-error');
    const os = document.getElementById('inbox-oauth-status');
    if (oe) oe.textContent = '';
    if (os) { os.style.display = 'none'; os.textContent = ''; }
    return;
  }

  // Manual lane: either a manual-only provider, or an OAuth provider where the
  // Captain chose "App password (IMAP)".
  if (oauthBlock) oauthBlock.style.display = 'none';
  if (manualBlock) manualBlock.style.display = '';
  if (note) note.innerHTML = '';
  if (submit) submit.disabled = false;

  // Provider-specific app-password guidance for the OAuth providers.
  if (manualNote) {
    const copy = p.oauth ? MANUAL_NOTES[sel.value] : '';
    if (copy) { manualNote.innerHTML = copy; manualNote.style.display = ''; }
    else { manualNote.innerHTML = ''; manualNote.style.display = 'none'; }
  }

  const ih = document.getElementById('inbox-imap-host');
  const ip = document.getElementById('inbox-imap-port');
  const sh = document.getElementById('inbox-smtp-host');
  const sp = document.getElementById('inbox-smtp-port');
  // Prefill host/port for every known provider (gmail/outlook/icloud/…); only
  // the free-form "custom" option starts blank.
  if (sel.value !== 'custom') {
    ih.value = p.imap_host; ip.value = p.imap_port;
    sh.value = p.smtp_host; sp.value = p.smtp_port;
  } else {
    ih.value = ''; sh.value = '';
  }
}

function _bindPreset() {
  const sel = document.getElementById('inbox-preset');
  if (!sel) return;
  // Changing provider resets the method back to the recommended one-click lane.
  sel.addEventListener('change', () => {
    const oauthRadio = document.querySelector('input[name="inbox-method"][value="oauth"]');
    if (oauthRadio) oauthRadio.checked = true;
    _applyInboxPreset();
  });
  _applyInboxPreset();
}

// ── OAuth connect (Google or Microsoft): kick off the consent flow, poll for the inbox ──
async function connectOAuth(provider) {
  const btn = document.getElementById('inbox-oauth-btn');
  provider = (provider || (btn && btn.dataset.provider) || 'google').toLowerCase();
  const cfg = OAUTH_PROVIDERS[provider] || OAUTH_PROVIDERS.google;
  const brand = provider === 'microsoft' ? 'Microsoft' : 'Google';
  const err = document.getElementById('inbox-oauth-error');
  const status = document.getElementById('inbox-oauth-status');
  if (err) err.textContent = '';
  const fallbackLabel = provider === 'microsoft' ? 'outlook' : 'gmail';
  const label = (document.getElementById('inbox-label').value || fallbackLabel).trim() || fallbackLabel;

  // Remember which labels exist now, so we can detect the NEW one.
  let before = [];
  try { before = ((await (await fetch(`${API_BASE}/mail/accounts`)).json()).accounts || []).map(a => a.label); } catch (e) {}

  if (btn) { btn.disabled = true; btn.textContent = `OPENING ${brand.toUpperCase()}…`; }
  try {
    const r = await fetch(`${API_BASE}/mail/oauth/start`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ label, provider }),
    });
    const d = await r.json();
    if (d.error) {
      if (err) err.textContent = d.error;
      if (btn) { btn.disabled = false; btn.textContent = cfg.label; }
      return;
    }
  } catch (e) {
    if (err) err.textContent = `Could not start sign-in: ${e.message || e}`;
    if (btn) { btn.disabled = false; btn.textContent = cfg.label; }
    return;
  }

  if (status) {
    status.style.display = '';
    status.textContent = `A ${brand} sign-in window is opening in your browser. Approve access, then this list updates automatically…`;
  }

  // Poll /mail/accounts for up to ~3 minutes for the new inbox to appear.
  const deadline = Date.now() + 180000;
  const poll = async () => {
    let accts = [];
    try { accts = (await (await fetch(`${API_BASE}/mail/accounts`)).json()).accounts || []; } catch (e) {}
    const match = accts.find(a => a.label === label && (a.auth_type === 'oauth' || !before.includes(a.label)));
    if (match) {
      addLog && addLog(`${brand} inbox connected: ${label} (${match.address || ''})`);
      if (status) status.textContent = `Connected as ${match.address || label}.`;
      if (btn) { btn.disabled = false; btn.textContent = cfg.label; }
      await refreshInboxList();
      renderWidgetsGrid();
      return;
    }
    if (Date.now() < deadline) {
      setTimeout(poll, 2500);
    } else {
      if (err) err.textContent = `Timed out waiting for ${brand} sign-in. If you approved access, click REFRESH; otherwise try again.`;
      if (status) status.style.display = 'none';
      if (btn) { btn.disabled = false; btn.textContent = cfg.label; }
    }
  };
  setTimeout(poll, 3000);
}
// Back-compat alias — earlier builds called this directly.
function connectGmailOAuth() { return connectOAuth('google'); }

async function refreshInboxList() {
  const box = document.getElementById('inbox-list');
  if (!box) return;
  try {
    const r = await fetch(`${API_BASE}/mail/accounts`);
    const d = await r.json();
    const accts = d.accounts || [];
    if (!accts.length) {
      box.innerHTML = `<div class="widget-section-label">Connected inboxes</div>
        <div class="widget-empty">No inboxes connected yet — add one below.</div>`;
      return;
    }
    box.innerHTML = `<div class="widget-section-label">Connected inboxes</div>` + accts.map(a => `
      <div class="inbox-row">
        <div class="inbox-row-main">
          <div class="inbox-row-label">${_wEsc(a.label)} <span class="conn-pill green">${a.auth_type === 'oauth' ? ((a.oauth_provider === 'microsoft' ? 'Microsoft' : 'Google') + ' OAuth') : 'Connected'}</span></div>
          <div class="inbox-row-addr">${_wEsc(a.address || '')}</div>
          <div class="inbox-row-host">${_wEsc(a.imap_host || '')}</div>
        </div>
        <button class="data-btn-sm orange" onclick="removeInbox('${_wEsc(a.label)}')">REMOVE</button>
      </div>`).join('');
  } catch (e) {
    box.innerHTML = `<div class="widget-error">Could not load inboxes: ${_wEsc(e.message || e)}
      (is the bridge running?)</div>`;
  }
}

async function addInboxSubmit(ev) {
  ev.preventDefault();
  const err = document.getElementById('inbox-error');
  err.textContent = '';
  const val = id => (document.getElementById(id).value || '').trim();
  const imapHost = val('inbox-imap-host');
  const account = {
    label:     val('inbox-label'),
    address:   val('inbox-address'),
    imap_user: val('inbox-address'),
    password:  document.getElementById('inbox-password').value,  // not trimmed
    imap_host: imapHost,
    imap_port: parseInt(val('inbox-imap-port') || '993', 10),
    smtp_host: val('inbox-smtp-host') || imapHost.replace('imap', 'smtp'),
    smtp_port: parseInt(val('inbox-smtp-port') || '465', 10),
  };
  const dispName = val('inbox-name');
  if (dispName) {
    account.send_as = [{ name: dispName, address: account.address }];
    account.default_send_as = account.address;
  }
  if (!account.label || !account.address || !account.password || !account.imap_host) {
    err.textContent = 'Label, email, app password, and IMAP host are all required.';
    return false;
  }
  const submit = document.getElementById('inbox-submit');
  if (submit) { submit.disabled = true; submit.textContent = 'CONNECTING…'; }
  try {
    const r = await fetch(`${API_BASE}/mail/accounts`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'add', account }),
    });
    const d = await r.json();
    if (d.error) {
      err.textContent = d.error;                       // keep the app-password field intact
    } else {
      addLog && addLog(`Inbox connected: ${account.label}`);
      ['inbox-label', 'inbox-address', 'inbox-password', 'inbox-name'].forEach(id => {
        const el = document.getElementById(id); if (el) el.value = '';
      });
      await refreshInboxList();
      renderWidgetsGrid();   // flip the card status to Connected
    }
  } catch (e) {
    err.textContent = `Request failed: ${e.message || e}`;
  } finally {
    if (submit) { submit.disabled = false; submit.textContent = 'CONNECT INBOX'; }
  }
  return false;
}

async function removeInbox(label) {
  if (!confirm(`Remove inbox "${label}"? You can re-add it anytime.`)) return;
  try {
    const r = await fetch(`${API_BASE}/mail/accounts`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ action: 'remove', label }),
    });
    const d = await r.json();
    if (d.error) { alert(d.error); return; }
    addLog && addLog(`Inbox removed: ${label}`);
    await refreshInboxList();
    renderWidgetsGrid();   // update the card status pill
  } catch (e) {
    alert(`Request failed: ${e.message || e}`);
  }
}

// ════════════════════════════════════════════════════════════════
// EMAIL COCKPIT — full-screen 3-pane mail client + Data agent overlay
// Unified multi-inbox view · priority triage · read/reply · move/delete
// · summarize · agent overlay that organizes the inbox (reflected live).
// ════════════════════════════════════════════════════════════════
const EC = {
  account: null,     // null = all inboxes (unified view)
  folder: 'INBOX',
  messages: [],
  errors: [],
  triage: {},        // "acct|id" -> {priority,category,reason}
  accounts: [],
  selected: null,    // {account,id}
  current: null,     // full read message
  draft: null,       // {account,id,to,subject,body}
  filter: 'all',
  search: '',
  folders: {},       // account -> [folder names]
};
function ecKey(account, id) { return account + '|' + id; }

async function openEmailCockpit() {
  const host = document.getElementById('email-cockpit');
  if (!host) return;
  playDataSound && playDataSound('confirm');
  host.classList.add('open');
  host.setAttribute('aria-hidden', 'false');
  document.body.style.overflow = 'hidden';
  host.innerHTML = ecShellHtml();
  ecWireAgentResizer();
  ecLoadBrain();   // populate the email-AI model picker (cloud + local models)
  // Reopening the cockpit rebuilds the shell HTML, but the conversation memory
  // lives on EC.agentHistory — restore the visible transcript so nothing is lost.
  if (EC.agentHistory && EC.agentHistory.length) {
    const chat = document.getElementById('ec-agent-chat');
    const handle = document.getElementById('ec-agent-chat-resizer');
    if (chat) chat.style.display = '';
    if (handle) handle.style.display = '';
    ecRenderAgentChat();
  }
  try {
    EC.accounts = (await (await fetch(`${API_BASE}/mail/accounts`)).json()).accounts || [];
  } catch { EC.accounts = []; }
  ecPopulateAccountSelect();
  if (!EC.accounts.length) {
    const rows = document.getElementById('ec-rows');
    if (rows) rows.innerHTML = `<div class="ec-spin">No inboxes connected yet.<br>Add one on the right to get started. →</div>`;
    ecShowManage();
    return;
  }
  await ecLoad();
}

function ecClose() {
  const host = document.getElementById('email-cockpit');
  if (!host) return;
  host.classList.remove('open');
  host.setAttribute('aria-hidden', 'true');
  document.body.style.overflow = '';
  host.innerHTML = '';
  EC.selected = null; EC.current = null;
}

function ecShellHtml() {
  return `
    <div class="ec-head">
      <span class="ec-title">✉ EMAIL</span>
      <select id="ec-acct" onchange="ecSetAccount(this.value)" title="Inbox"></select>
      <input class="ec-search" id="ec-search" type="search" placeholder="Filter messages…"
        oninput="ecSearch(this.value)" />
      <div class="ec-head-actions">
        <select id="ec-brain" onchange="ecSetBrain(this.value)"
          title="Which model runs the email AI (summarize, reply, triage). Pick a local model to keep everything on your machine.">
          <option value="">Cloud · Claude</option>
        </select>
        <button class="data-btn-sm yellow" onclick="ecLoad(true)" title="Refresh">↻</button>
        <button class="data-btn-sm teal" onclick="ecTriage()" title="Let Data rank by priority">⚡ TRIAGE</button>
        <button class="data-btn-sm blue" onclick="ecShowManage()">INBOXES</button>
        <button class="data-btn-sm orange" onclick="ecClose()">✕ CLOSE</button>
      </div>
    </div>
    <div class="ec-body" id="ec-body">
      <div class="ec-list">
        <div class="ec-filters" id="ec-filters"></div>
        <div class="ec-rows" id="ec-rows"><div class="ec-spin">Loading…</div></div>
      </div>
      <div class="ec-reader" id="ec-reader">
        <div class="ec-empty">Select a message to read. Data can summarize it or draft a reply — and you can flag, move, or delete it. Use the agent bar below to organize the whole inbox at once.</div>
      </div>
    </div>
    <div class="ec-agent" id="ec-agent">
      <!-- Conversation transcript with Data. Doubles as his short-term memory of
           this inbox thread and is drag-resizable, like the bridge chat. Hidden
           until the first exchange so the widget stays compact. -->
      <div class="input-resize-handle" id="ec-agent-chat-resizer"
           title="Drag to resize the conversation area" role="separator"
           aria-orientation="horizontal" style="display:none"></div>
      <div class="ec-agent-chat" id="ec-agent-chat" style="display:none"></div>
      <!-- Drag up/down to resize the prompt box, like the bridge chat. Height persists. -->
      <div class="input-resize-handle" id="ec-agent-resizer"
           title="Drag to resize the prompt area" role="separator"
           aria-orientation="horizontal"></div>
      <div class="ec-agent-row">
        <span class="ec-agent-icon">DATA ▸</span>
        <textarea id="ec-agent-input" rows="1"
          placeholder="Tell Data to organize your inbox — e.g. 'archive all newsletters, flag anything from my bank, mark receipts read'"
          onkeydown="ecAgentKey(event)" oninput="ecAutoGrow(this)"></textarea>
        <button class="dictate-btn" data-target-input="ec-agent-input"
          onclick="toggleDictation(this)" title="Dictate — speak your instruction, click the stop icon to finish">🎙</button>
        <button class="data-btn-sm blue" id="ec-agent-max" onclick="ecToggleAgentMax(this)"
          title="Expand the conversation and prompt box">⤢</button>
        <button class="data-btn-sm teal" onclick="ecAgent()">RUN</button>
      </div>
      <div class="ec-agent-report" id="ec-agent-report"></div>
    </div>`;
}

function ecPopulateAccountSelect() {
  const sel = document.getElementById('ec-acct');
  if (!sel) return;
  sel.innerHTML = [`<option value="__all__">All inboxes</option>`]
    .concat(EC.accounts.map(a => `<option value="${_wEsc(a.label)}">${_wEsc(a.label)}</option>`))
    .join('');
  sel.value = EC.account || '__all__';
}
function ecSetAccount(v) {
  EC.account = (v === '__all__') ? null : v;
  EC.selected = null;
  ecLoad(true);
}

// ── Email-AI brain picker ──────────────────────────────────────────
// Lets the user route all email AI (summarize / reply / triage / agent)
// through a LOCAL model for privacy, so message content never leaves the
// machine. "" = cloud default (per-task Claude tiers).
async function ecLoadBrain() {
  const sel = document.getElementById('ec-brain');
  if (!sel) return;
  let d = { active: '', choices: [] };
  try { d = await (await fetch(`${API_BASE}/mail/provider`)).json(); } catch (e) { return; }
  const opts = (d.choices || []).map(c => {
    const tag  = c.local ? '🔒 ' : '';
    const na   = c.available ? '' : ' — install first';
    const lbl  = c.id === '' ? 'Cloud · Claude' : `${tag}${c.label}${na}`;
    return `<option value="${_wEsc(c.id)}"${c.available ? '' : ' disabled'}>${_wEsc(lbl)}</option>`;
  });
  sel.innerHTML = opts.join('') || `<option value="">Cloud · Claude</option>`;
  sel.value = d.active || '';
  // Flag the selector when a private/local brain is active.
  sel.classList.toggle('ec-brain-local', !!(d.active && d.active.startsWith('ollama')));
}

async function ecSetBrain(v) {
  const sel = document.getElementById('ec-brain');
  try {
    const r = await fetch(`${API_BASE}/mail/provider`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider: v }),
    });
    const d = await r.json();
    if (!r.ok || d.error) {
      addLog && addLog(`Email brain switch failed: ${d.error || r.status}`);
      if (d.install_hint) addLog && addLog(`Hint: ${d.install_hint}`);
      ecLoadBrain();   // revert the dropdown to the real active value
      return;
    }
    if (sel) sel.classList.toggle('ec-brain-local', !!(d.active && d.active.startsWith('ollama')));
    playDataSound && playDataSound('confirm');
    addLog && addLog(d.active ? `Email brain → ${d.active} (local, private)` : 'Email brain → Cloud · Claude');
  } catch (e) {
    addLog && addLog(`Email brain switch error: ${e.message || e}`);
    ecLoadBrain();
  }
}
function ecSearch(v) { EC.search = (v || '').toLowerCase().trim(); ecRenderRows(); }
function ecSetFilter(k) { EC.filter = k; ecRenderFilters(); ecRenderRows(); }

async function ecLoad(force) {
  const rows = document.getElementById('ec-rows');
  if (rows) rows.innerHTML = `<div class="ec-spin">Loading messages…</div>`;
  if (force) playDataSound && playDataSound('confirm');
  const acctQ = EC.account ? `account=${encodeURIComponent(EC.account)}&` : '';
  try {
    const r = await fetch(`${API_BASE}/mail/messages?${acctQ}folder=${encodeURIComponent(EC.folder)}&limit=60`);
    const d = await r.json();
    const all = d.messages || [];
    EC.errors = all.filter(m => m.error);
    EC.messages = all.filter(m => !m.error);
  } catch (e) {
    EC.messages = []; EC.errors = [{ error: e.message || e }];
  }
  ecRenderFilters();
  ecRenderRows();
}

function ecRenderFilters() {
  const f = document.getElementById('ec-filters');
  if (!f) return;
  const chips = [['all', 'All'], ['unread', 'Unread'], ['high', 'High'], ['medium', 'Med'], ['low', 'Low'], ['flagged', '★']];
  f.innerHTML = chips.map(([k, lbl]) =>
    `<button class="ec-chip ${EC.filter === k ? 'active' : ''}" onclick="ecSetFilter('${k}')">${lbl}</button>`).join('');
}

function ecFilteredMessages() {
  let ms = EC.messages.slice();
  if (EC.search) ms = ms.filter(m => ((m.from || '') + ' ' + (m.subject || '')).toLowerCase().includes(EC.search));
  const f = EC.filter;
  if (f === 'unread') ms = ms.filter(m => !m.seen);
  else if (f === 'flagged') ms = ms.filter(m => m.flagged);
  else if (f === 'high' || f === 'medium' || f === 'low')
    ms = ms.filter(m => (EC.triage[ecKey(m.account, m.id)] || {}).priority === f);
  return ms;
}

function ecRenderRows() {
  const box = document.getElementById('ec-rows');
  if (!box) return;
  const ms = ecFilteredMessages();
  if (!ms.length) {
    box.innerHTML = (EC.errors && EC.errors.length)
      ? `<div class="ec-spin" style="color:var(--data-red)">Could not open inbox: ${_wEsc(EC.errors[0].error)}</div>`
      : `<div class="ec-spin">No messages match.</div>`;
    return;
  }
  box.innerHTML = ms.map(m => {
    const t = EC.triage[ecKey(m.account, m.id)] || {};
    const sel = EC.selected && EC.selected.account === m.account && EC.selected.id === m.id;
    const pri = t.priority ? `<span class="ec-pri ${_wEsc(t.priority)}" title="${_wEsc(t.reason || '')}">${_wEsc(t.priority)}</span>` : '';
    const cat = t.category ? `<span class="ec-cat">${_wEsc(t.category)}</span>` : '';
    const acctTag = (!EC.account && EC.accounts.length > 1) ? `<span class="ec-acct-tag">${_wEsc(m.account)}</span>` : '';
    const flagStar = m.flagged ? `<span class="ec-cat" style="color:var(--data-yellow)">★</span>` : '';
    const dot = m.seen ? '' : `<span class="ec-dot"></span> `;
    return `<button class="ec-row ${m.seen ? '' : 'unseen'} ${sel ? 'sel' : ''}"
      onclick="ecSelect('${_wEsc(m.account)}','${_wEsc(m.id)}')">
      <div class="ec-row-top">
        <span class="ec-row-from">${dot}${_wEsc(_emailName(m.from))}</span>
        <span class="ec-row-date">${_wEsc(_emailDate(m.date))}</span>
      </div>
      <div class="ec-row-subj">${_wEsc(m.subject || '(no subject)')}</div>
      ${(pri || cat || flagStar || acctTag) ? `<div class="ec-row-badges">${pri}${cat}${flagStar}${acctTag}</div>` : ''}
    </button>`;
  }).join('');
}

async function ecSelect(account, id) {
  EC.selected = { account, id };
  document.getElementById('ec-body') && document.getElementById('ec-body').classList.add('reading');
  ecRenderRows();
  const reader = document.getElementById('ec-reader');
  reader.innerHTML = `<div class="ec-spin">Opening message…</div>`;
  let m;
  try {
    m = await (await fetch(`${API_BASE}/mail/read?account=${encodeURIComponent(account)}&id=${encodeURIComponent(id)}`)).json();
  } catch (e) { reader.innerHTML = `<div class="ec-empty">Could not open: ${_wEsc(e.message || e)}</div>`; return; }
  if (m.error) { reader.innerHTML = `<div class="ec-empty">${_wEsc(m.error)}</div>`; return; }
  EC.current = m;
  reader.innerHTML = ecReaderHtml(m);
  ecLoadFolders(account);
  // Mark read (server + local) so the list reflects it live.
  const msg = EC.messages.find(x => x.account === account && x.id === id);
  if (msg && !msg.seen) {
    msg.seen = true;
    ecRenderRows();
    fetch(`${API_BASE}/mail/mark`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ account, id, seen: true }),
    }).catch(() => { });
  }
}

function ecReaderHtml(m) {
  return `
    <div class="ec-actionrail">
      <button class="data-btn-sm blue" onclick="ecBack()" title="Back">←</button>
      <button class="data-btn-sm teal" onclick="ecSummarize()">✦ SUMMARIZE</button>
      <button class="data-btn-sm teal" onclick="ecReply()">✎ DRAFT REPLY</button>
      <button class="data-btn-sm yellow" onclick="ecToggleSeen()">MARK UNREAD</button>
      <button class="data-btn-sm yellow" onclick="ecToggleFlag()">★ FLAG</button>
      <select class="data-btn-sm" id="ec-move-sel" onchange="ecMove(this.value)">
        <option value="">Move to…</option></select>
      <button class="data-btn-sm orange" onclick="ecDelete()">🗑 DELETE</button>
    </div>
    <div class="ec-reader-scroll">
      <div class="ec-subj">${_wEsc(m.subject || '(no subject)')}</div>
      <div class="ec-meta"><span class="k">From</span><span class="v">${_wEsc(m.from || '')}</span></div>
      ${m.to ? `<div class="ec-meta"><span class="k">To</span><span class="v">${_wEsc(m.to)}</span></div>` : ''}
      ${m.cc ? `<div class="ec-meta"><span class="k">Cc</span><span class="v">${_wEsc(m.cc)}</span></div>` : ''}
      <div class="ec-meta"><span class="k">Date</span><span class="v">${_wEsc(m.date || '')}</span></div>
      <div id="ec-ai-slot"></div>
      <div class="ec-msgbody">${_wEsc(m.body || '(no readable text body)')}</div>
      ${m.truncated ? `<div class="ec-cat" style="margin-top:12px">Message truncated for display.</div>` : ''}
    </div>`;
}

async function ecLoadFolders(account) {
  const sel = document.getElementById('ec-move-sel');
  if (!sel) return;
  let folders = EC.folders[account];
  if (!folders) {
    try {
      folders = (await (await fetch(`${API_BASE}/mail/folders?account=${encodeURIComponent(account)}`)).json()).folders || [];
    } catch { folders = []; }
    EC.folders[account] = folders;
  }
  const hide = /^(INBOX)$/i;
  sel.innerHTML = `<option value="">Move to…</option>` +
    folders.filter(f => !hide.test(f)).map(f => `<option value="${_wEsc(f)}">${_wEsc(f)}</option>`).join('');
}

async function ecBack() {
  EC.selected = null; EC.current = null;
  const body = document.getElementById('ec-body');
  if (body) body.classList.remove('reading');
  // Refresh accounts (in case Manage changed them), then reload.
  try { EC.accounts = (await (await fetch(`${API_BASE}/mail/accounts`)).json()).accounts || []; } catch { }
  ecPopulateAccountSelect();
  if (!EC.accounts.length) {
    const rows = document.getElementById('ec-rows');
    if (rows) rows.innerHTML = `<div class="ec-spin">No inboxes connected yet.<br>Add one on the right to get started. →</div>`;
    ecShowManage();
    return;
  }
  await ecLoad();
}

function ecRemoveFromList(account, id) {
  EC.messages = EC.messages.filter(x => !(x.account === account && x.id === id));
}

async function ecToggleSeen() {
  const s = EC.selected; if (!s) return;
  const msg = EC.messages.find(x => x.account === s.account && x.id === s.id);
  const newSeen = msg ? !msg.seen : false;
  if (msg) { msg.seen = newSeen; ecRenderRows(); }
  await fetch(`${API_BASE}/mail/mark`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account: s.account, id: s.id, seen: newSeen }),
  }).catch(() => { });
}
async function ecToggleFlag() {
  const s = EC.selected; if (!s) return;
  const msg = EC.messages.find(x => x.account === s.account && x.id === s.id);
  const on = msg ? !msg.flagged : true;
  if (msg) { msg.flagged = on; ecRenderRows(); }
  await fetch(`${API_BASE}/mail/flag`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account: s.account, id: s.id, on }),
  }).catch(() => { });
}
async function ecMove(dest) {
  if (!dest) return;
  const s = EC.selected; if (!s) return;
  const r = await fetch(`${API_BASE}/mail/move`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account: s.account, id: s.id, dest }),
  }).then(r => r.json()).catch(e => ({ error: e.message || e }));
  if (r.error) { alert('Move failed: ' + r.error); return; }
  ecRemoveFromList(s.account, s.id);
  addLog && addLog(`Email moved to ${dest}`);
  EC.selected = null; EC.current = null;
  const body = document.getElementById('ec-body'); if (body) body.classList.remove('reading');
  const reader = document.getElementById('ec-reader');
  if (reader) reader.innerHTML = `<div class="ec-empty">Moved to ${_wEsc(dest)}. ✅</div>`;
  ecRenderRows();
}
async function ecDelete() {
  const s = EC.selected; if (!s) return;
  if (!confirm('Move this message to Trash?')) return;
  const r = await fetch(`${API_BASE}/mail/delete`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account: s.account, id: s.id }),
  }).then(r => r.json()).catch(e => ({ error: e.message || e }));
  if (r.error) { alert('Delete failed: ' + r.error); return; }
  ecRemoveFromList(s.account, s.id);
  addLog && addLog('Email moved to Trash');
  EC.selected = null; EC.current = null;
  const body = document.getElementById('ec-body'); if (body) body.classList.remove('reading');
  const reader = document.getElementById('ec-reader');
  if (reader) reader.innerHTML = `<div class="ec-empty">Moved to Trash. 🗑</div>`;
  ecRenderRows();
}

async function ecSummarize() {
  const s = EC.selected; if (!s) return;
  const slot = document.getElementById('ec-ai-slot'); if (!slot) return;
  slot.innerHTML = `<div class="ec-ai"><div class="ec-ai-label">Data · Summary</div><div class="ec-ai-body ec-spin">Reading and summarizing…</div></div>`;
  const r = await fetch(`${API_BASE}/mail/summarize`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account: s.account, id: s.id }),
  }).then(r => r.json()).catch(e => ({ error: e.message || e }));
  slot.innerHTML = `<div class="ec-ai"><div class="ec-ai-label">Data · Summary</div>
    <div class="ec-ai-body">${_wEsc(r.summary || r.error || 'No summary available.')}</div></div>`;
}

function ecReply() {
  const s = EC.selected; if (!s) return;
  const slot = document.getElementById('ec-ai-slot'); if (!slot) return;
  slot.innerHTML = `<div class="ec-ai"><div class="ec-ai-label">Data · Draft reply</div>
    <input id="ec-reply-instr" type="text" placeholder="Optional — how should I reply? (e.g. 'politely decline', 'confirm and ask for a date')"
      style="width:100%;margin-bottom:10px;background:var(--data-bg);color:var(--data-text);border:1px solid var(--min-border,rgba(255,153,0,.3));border-radius:var(--radius-sm);padding:9px 11px;font-size:13px" />
    <div class="ec-ai-actions"><button class="data-btn-sm teal" onclick="ecReplyGenerate()">GENERATE DRAFT</button></div></div>`;
}
async function ecReplyGenerate() {
  const s = EC.selected; if (!s) return;
  const instr = (document.getElementById('ec-reply-instr') && document.getElementById('ec-reply-instr').value || '').trim();
  const slot = document.getElementById('ec-ai-slot');
  slot.innerHTML = `<div class="ec-ai"><div class="ec-ai-label">Data · Draft reply</div><div class="ec-ai-body ec-spin">Drafting a reply…</div></div>`;
  const r = await fetch(`${API_BASE}/mail/reply`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account: s.account, id: s.id, instructions: instr }),
  }).then(r => r.json()).catch(e => ({ error: e.message || e }));
  if (r.error || !r.draft) {
    slot.innerHTML = `<div class="ec-ai"><div class="ec-ai-body" style="color:var(--data-red)">${_wEsc(r.error || 'Could not draft a reply.')}</div></div>`;
    return;
  }
  EC.draft = Object.assign({}, r.draft, { account: s.account, id: s.id });
  slot.innerHTML = `<div class="ec-ai"><div class="ec-ai-label">Data · Draft reply to ${_wEsc(r.draft.to)}</div>
    <textarea id="ec-draft-body">${_wEsc(r.draft.body)}</textarea>
    <div class="ec-ai-actions">
      <button class="data-btn-sm blue" onclick="ecSaveDraft()">SAVE TO DRAFTS</button>
      <button class="data-btn-sm teal" onclick="ecSendReply()">SEND ↗</button>
      <button class="data-btn-sm yellow" onclick="ecReplyGenerate()">↻ REGENERATE</button>
    </div></div>`;
}
async function ecSaveDraft() {
  const d = EC.draft; if (!d) return;
  const body = document.getElementById('ec-draft-body').value;
  const r = await fetch(`${API_BASE}/mail/draft`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account: d.account, to: d.to, subject: d.subject, body, in_reply_to: EC.current && EC.current.message_id }),
  }).then(r => r.json()).catch(e => ({ error: e.message || e }));
  alert(r.error ? ('Draft failed: ' + r.error) : 'Saved to your Drafts folder.');
}
async function ecSendReply() {
  const d = EC.draft; if (!d) return;
  if (!confirm('Send this reply to ' + d.to + '?')) return;
  const body = document.getElementById('ec-draft-body').value;
  const r = await fetch(`${API_BASE}/mail/send`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ account: d.account, to: d.to, subject: d.subject, body, in_reply_to: EC.current && EC.current.message_id }),
  }).then(r => r.json()).catch(e => ({ error: e.message || e }));
  if (r.error) { alert('Send failed: ' + r.error); return; }
  addLog && addLog('Reply sent to ' + d.to);
  const slot = document.getElementById('ec-ai-slot');
  if (slot) slot.innerHTML = `<div class="ec-ai"><div class="ec-ai-body">✓ Reply sent to ${_wEsc(d.to)}.</div></div>`;
}

async function ecTriage() {
  ecSetReport('Data is triaging…');
  playDataSound && playDataSound('confirm');
  const payload = { folder: EC.folder, limit: 40 };
  if (EC.account) payload.account = EC.account;
  const r = await fetch(`${API_BASE}/mail/triage`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }).then(r => r.json()).catch(e => ({ error: e.message || e }));
  if (r.error) { ecSetReport('Triage failed.'); return; }
  (r.items || []).forEach(it => { EC.triage[ecKey(it.account, String(it.id))] = it; });
  ecSetReport(`Triaged ${(r.items || []).length} message(s).`);
  ecRenderRows();
}

// Enter runs the agent; Shift+Enter inserts a newline for multi-line commands.
function ecAgentKey(ev) {
  if (ev.key === 'Enter' && !ev.shiftKey) { ev.preventDefault(); ecAgent(); }
}
// Grow the prompt textarea to fit its content (bounded by the CSS max-height).
// Yields once the Captain has dragged the box to a manual height so autogrow
// never fights the drag handle.
function ecAutoGrow(el) {
  if (!el) return;
  if (el.dataset.manualHeight) return;
  el.style.height = 'auto';
  el.style.height = Math.min(el.scrollHeight, 220) + 'px';
}
// Wire the drag handle above the prompt box, reusing the same generic resizer
// the bridge chat uses. Dragging up grows the box; the height persists per
// browser; double-clicking the handle resets it to autogrow.
function ecWireAgentResizer() {
  const handle = document.getElementById('ec-agent-resizer');
  const ta = document.getElementById('ec-agent-input');
  if (!handle || !ta || typeof _wireInputResizer !== 'function') return;
  const KEY = 'data.ecAgentInputHeight';
  _wireInputResizer(handle, ta, KEY);
  // Once dragged, mark the box manual so autogrow yields to the chosen height.
  handle.addEventListener('pointerdown', () => { ta.dataset.manualHeight = '1'; });
  handle.addEventListener('dblclick',   () => { delete ta.dataset.manualHeight; ecAutoGrow(ta); });
  if (localStorage.getItem(KEY)) ta.dataset.manualHeight = '1';

  // The conversation transcript is resizable too — same drag handle the bridge
  // chat uses, so the Captain can pull it open to read a long reply in full.
  const chatHandle = document.getElementById('ec-agent-chat-resizer');
  const chat = document.getElementById('ec-agent-chat');
  if (chatHandle && chat && typeof _wireInputResizer === 'function') {
    _wireInputResizer(chatHandle, chat, 'data.ecAgentChatHeight');
  }
}
// Maximize toggle: pull the conversation transcript + prompt box open to a big
// height so the Captain can read long replies and write long instructions in
// full, then restore. Complements the drag handles (which persist per browser).
function ecToggleAgentMax(btn) {
  const bar = document.getElementById('ec-agent');
  const chat = document.getElementById('ec-agent-chat');
  const chatHandle = document.getElementById('ec-agent-chat-resizer');
  const ta = document.getElementById('ec-agent-input');
  if (!bar) return;
  const on = bar.classList.toggle('agent-max');
  if (chat) {
    if (on) {
      chat.dataset.prevHeight = chat.style.height || '';
      chat.style.display = '';
      if (chatHandle) chatHandle.style.display = '';
      chat.style.height = '55vh';
      ecRenderAgentChat();
    } else {
      chat.style.height = chat.dataset.prevHeight || '';
      if (!(EC.agentHistory && EC.agentHistory.length)) {
        chat.style.display = 'none';
        if (chatHandle) chatHandle.style.display = 'none';
      }
    }
  }
  if (ta) {
    if (on) { ta.dataset.prevHeight = ta.style.height || ''; ta.dataset.manualHeight = '1'; ta.style.height = '160px'; }
    else {
      ta.style.height = ta.dataset.prevHeight || '';
      if (!localStorage.getItem('data.ecAgentInputHeight')) { delete ta.dataset.manualHeight; ecAutoGrow(ta); }
    }
  }
  if (btn) { btn.textContent = on ? '⤡' : '⤢'; btn.title = on ? 'Restore size' : 'Expand the conversation and prompt box'; }
}

// Write a transient one-line status under the compose box (e.g. "Data is
// working…" or a triage summary). The persistent conversation lives in the
// transcript above; this line is only for short, replaceable status.
function ecSetReport(text) {
  const rep = document.getElementById('ec-agent-report');
  if (!rep) return;
  rep.textContent = text || '';
  const bar = document.getElementById('ec-agent');
  if (bar) bar.classList.toggle('expanded', (text || '').length > 80);
}

// Append one turn to the conversation transcript. The transcript is Data's
// short-term memory of this inbox thread: every bubble here is replayed to the
// backend so he remembers what was said. Reveals the (resizable) log on first use.
function ecAgentAppend(role, text) {
  if (!EC.agentHistory) EC.agentHistory = [];
  EC.agentHistory.push({ role, text: text || '' });
  const chat = document.getElementById('ec-agent-chat');
  const handle = document.getElementById('ec-agent-chat-resizer');
  if (chat) { chat.style.display = ''; if (handle) handle.style.display = ''; }
  ecRenderAgentChat();
}

// Render the full transcript and pin the view to the newest message.
function ecRenderAgentChat() {
  const chat = document.getElementById('ec-agent-chat');
  if (!chat) return;
  chat.innerHTML = (EC.agentHistory || []).map(t =>
    `<div class="ec-msg ${t.role === 'user' ? 'me' : 'data'}">
       <span class="ec-msg-who">${t.role === 'user' ? 'YOU' : 'DATA'}</span>
       <div class="ec-msg-text">${_wEsc(t.text)}</div>
     </div>`).join('');
  chat.scrollTop = chat.scrollHeight;
}

async function ecAgent() {
  const inp = document.getElementById('ec-agent-input'); if (!inp) return;
  const command = (inp.value || '').trim(); if (!command) return;
  // Clear the box the instant we send — the Captain's words should not linger
  // while Data works, and an early return on error must never strand the text.
  inp.value = ''; ecAutoGrow(inp);
  // Capture the prior thread BEFORE adding this turn, so history is context and
  // `command` is the current instruction (no duplication of the live command).
  if (!EC.agentHistory) EC.agentHistory = [];
  const priorHistory = EC.agentHistory.slice(-12);
  ecAgentAppend('user', command);
  ecSetReport('Data is working the inbox…');
  playDataSound && playDataSound('confirm');
  const payload = { folder: EC.folder, command, history: priorHistory };
  if (EC.account) payload.account = EC.account;
  const r = await fetch(`${API_BASE}/mail/agent`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }).then(r => r.json()).catch(e => ({ error: e.message || e }));
  ecSetReport('');
  if (r.error) { ecAgentAppend('data', 'Agent error: ' + r.error); return; }
  ecAgentAppend('data', r.report || `Applied ${r.count || 0} action(s).`);
  addLog && addLog(`Inbox agent: ${r.report || ''} (${r.count || 0} applied)`);
  await ecLoad(true);   // reflect the agent's changes live
}

function ecShowManage() {
  const reader = document.getElementById('ec-reader');
  const body = document.getElementById('ec-body');
  if (body) body.classList.add('reading');
  if (!reader) return;
  reader.innerHTML = `<div class="ec-reader-scroll">
    <div class="ec-actionrail" style="border-top:0;padding-left:0;padding-right:0;background:transparent">
      <button class="data-btn-sm blue" onclick="ecBack()">← Back to inbox</button>
    </div>
    <div class="ec-subj">Connected inboxes</div>
    <div id="inbox-list"><div class="ec-spin">Loading…</div></div>
    <div class="ec-subj" style="font-size:15px;margin-top:24px">Add an inbox</div>
    ${_inboxFormHtml()}
  </div>`;
  refreshInboxList();
  _bindPreset();
}

// Esc: back out of a message, else close the cockpit.
document.addEventListener('keydown', e => {
  if (e.key !== 'Escape') return;
  const host = document.getElementById('email-cockpit');
  if (!host || !host.classList.contains('open')) return;
  e.stopPropagation();
  if (EC.selected) ecBack(); else ecClose();
}, true);

// ── Widget #2: System Vitals (second-widget proof, reuses /hardware) ──
async function openSystemVitalsWidget() {
  openSlideIn('System Vitals', '<div class="slidein-loading">Reading hardware…</div>');
  const body = document.getElementById('slidein-body');
  try {
    const r = await fetch(`${API_BASE}/hardware`);
    const h = await r.json();
    const row = (k, v) => `<div class="inbox-row"><div class="inbox-row-main">
      <div class="inbox-row-label">${_wEsc(k)}</div>
      <div class="inbox-row-addr">${_wEsc(v)}</div></div></div>`;
    body.innerHTML =
      `<div class="widget-section-label">This machine</div>` +
      row('CPU', h.cpu || '—') +
      row('Cores / threads', `${h.cpu_cores ?? '—'} cores · ${h.cpu_threads ?? '—'} threads`) +
      row('Memory', `${h.ram_available_gb ?? '—'} GB free of ${h.ram_total_gb ?? '—'} GB`) +
      row('GPU', h.has_gpu ? `${h.gpu_name || 'Detected'}${h.vram_total_gb ? ` · ${h.vram_total_gb} GB VRAM` : ''}` : 'None detected') +
      row('OS', `${h.os || '—'} ${h.os_release || ''}`.trim());
  } catch (e) {
    body.innerHTML = `<div class="widget-error">Could not read hardware: ${_wEsc(e.message || e)}</div>`;
  }
}

// ── Startup update prompt ──────────────────────────────────────────
// On each dashboard launch, ask the bridge whether GitHub has a newer
// dashboard than this install (GET /update/check — a read-only dry run).
// If so, show a popup: UPDATE NOW applies it (POST /update/apply), restarts
// the bridge if Python files changed, then reloads the page; NOT NOW hides it
// for this session only — it asks again the next time DATA starts. Local
// customizations are never treated as updates (self_update.py baseline).
const _UPDATE_DISMISS_KEY = 'data.updateDismissedSig';
let _pendingUpdate = null;
let _updateApplying = false;
let _settingsUpdateChecking = false;
let _updateCheckId = 0;

async function settingsCheckForDashboardUpdates() {
  if (_settingsUpdateChecking || _updateApplying) return;
  const button = document.getElementById('settings-update-check');
  const status = document.getElementById('settings-update-status');
  if (!button || !status) return;
  _settingsUpdateChecking = true;
  button.disabled = true;
  button.textContent = 'CHECKING...';
  status.classList.remove('ok', 'err');
  status.textContent = 'Checking for dashboard updates...';
  try {
    const info = await checkForDashboardUpdate(true);
    if (!info || !['ok', 'skipped'].includes(info.status)) {
      status.classList.add('err');
      status.textContent = info?.message || 'Could not check for updates. Check your connection and make sure DATA is running, then try again.';
    } else if (info.status === 'skipped') {
      status.textContent = info.message || 'Automatic updates are unavailable for this installation.';
    } else if (info.available) {
      status.classList.add('ok');
      status.textContent = 'Dashboard updates are available. Choose Update Now in the update notice to download and apply them.';
    } else {
      status.classList.add('ok');
      status.textContent = 'Your DATA dashboard is up to date. No new updates were found.';
    }
  } finally {
    _settingsUpdateChecking = false;
    button.disabled = _updateApplying;
    button.textContent = 'CHECK FOR UPDATES';
  }
}

async function checkForDashboardUpdate(force = false) {
  if (_updateApplying || (!force && _settingsUpdateChecking)) return null;
  const checkId = ++_updateCheckId;
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 45000);
  try {
    const res = await fetch(`${API_BASE}/update/check${force ? '?force=1' : ''}`, {
      cache: 'no-store', signal: controller.signal,
    });
    if (!res.ok) return null;
    const info = await res.json();
    if (!info || info.status !== 'ok' || !info.available) return info;
    if (checkId !== _updateCheckId || _updateApplying) return info;
    try {
      if (!force && sessionStorage.getItem(_UPDATE_DISMISS_KEY) === info.signature) return info;
    } catch (_) { /* Storage restrictions must not prevent update checks. */ }
    _showUpdateModal(info);
    return info;
  } catch (_) {
    return null;   // offline / bridge not ready — never block startup
  } finally {
    clearTimeout(timeout);
  }
}

function _showUpdateModal(info) {
  if (_updateApplying) return;
  _pendingUpdate = info;
  const modal = document.getElementById('update-modal');
  if (!modal) return;
  const n = info.count || 0;
  let body = `A new version of DATA is available on GitHub. ${n} file${n === 1 ? '' : 's'} changed.`;
  body += info.restart_required
    ? ' Updating will briefly restart DATA; your open windows stay open.'
    : ' Updating just reloads the dashboard.';
  document.getElementById('update-modal-body').textContent = body;
  const list = document.getElementById('update-modal-files');
  list.replaceChildren(...(info.files || []).map(p => {
    const li = document.createElement('li');
    li.textContent = String(p).replace(/^dashboard\//, '');
    return li;
  }));
  document.getElementById('update-modal-files-wrap').hidden = !(info.files || []).length;
  _setUpdateStatus('');
  _setUpdateButtons(false);
  modal.hidden = false;
  try { addLog(`Update available: ${n} file(s)`); } catch (_) {}
  try { document.getElementById('update-btn-apply').focus(); } catch (_) {}
}

function _setUpdateStatus(text, isError = false) {
  const el = document.getElementById('update-modal-status');
  if (!el) return;
  el.textContent = text;
  el.classList.toggle('is-error', !!isError);
}

function _setUpdateButtons(busy) {
  const a = document.getElementById('update-btn-apply');
  const c = document.getElementById('update-btn-cancel');
  const check = document.getElementById('settings-update-check');
  if (a) a.disabled = busy;
  if (c) c.disabled = busy;
  if (check) check.disabled = busy || _settingsUpdateChecking;
}

function dismissDashboardUpdate() {
  if (_updateApplying) return;
  if (_pendingUpdate && _pendingUpdate.signature) {
    try { sessionStorage.setItem(_UPDATE_DISMISS_KEY, _pendingUpdate.signature); } catch (_) {}
  }
  const modal = document.getElementById('update-modal');
  if (modal) modal.hidden = true;
  const check = document.getElementById('settings-update-check');
  if (check && check.getClientRects().length) check.focus();
}

async function applyDashboardUpdate() {
  if (_updateApplying) return;
  _updateApplying = true;
  _setUpdateButtons(true);
  _setUpdateStatus('Downloading and verifying update…');
  let result;
  try {
    const res = await fetch(`${API_BASE}/update/apply`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    });
    result = await res.json();
  } catch (e) {
    result = { status: 'error', message: 'Could not reach the DATA bridge.' };
  }

  if (!result || result.status === 'error' || result.status === 'busy' || result.status === 'skipped') {
    _updateApplying = false;
    _setUpdateButtons(false);
    _setUpdateStatus(result?.message || 'Update failed.', true);
    return;
  }

  try { sessionStorage.removeItem(_UPDATE_DISMISS_KEY); } catch (_) {}
  if (result.status === 'partial') {
    _setUpdateStatus(`${result.message} Continuing…`, true);
  }

  if (result.restarting) {
    _setUpdateStatus('Update applied. Restarting DATA…');
    await new Promise(r => setTimeout(r, 4500));   // let the old bridge exit
    const deadline = Date.now() + 60000;
    while (Date.now() < deadline) {
      try {
        const h = await fetch(`${API_BASE}/health`, { cache: 'no-store' });
        if (h.ok) break;
      } catch (_) { /* still restarting */ }
      await new Promise(r => setTimeout(r, 1500));
    }
  } else {
    _setUpdateStatus('Update applied. Reloading…');
    await new Promise(r => setTimeout(r, 1000));
  }
  location.reload();
}

document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  const modal = document.getElementById('update-modal');
  if (modal && !modal.hidden) {
    e.preventDefault();
    e.stopImmediatePropagation();
    dismissDashboardUpdate();
  }
});

// Check a few seconds after load so the update scan never competes with
// first paint / captain boot. Once per page load = once per program start.
window.addEventListener('load', () => setTimeout(() => checkForDashboardUpdate(), 3000));
