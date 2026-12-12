// Settings > Safety panel (rules in safety_guard.py, spend guard in provider_failover.py).
// Loaded after app.js. Uses API_BASE, addLog, fetchUsage when available.
(function () {
  'use strict';

  const LEVEL_NOTES = {
    standard: 'Standard: scans web pages, search results, downloads and connected tools.',
    strict: 'Strict: also scans local files and command output, and sends longer reads to the small AI reviewer.',
  };
  const KIND_LABELS = {
    injection: 'INJECTION',
    blocked: 'BLOCKED',
    refused: 'REFUSED',
  };

  let _state = null;
  let _busy = false;
  let _flashTimer = null;

  const $ = (id) => document.getElementById(id);
  const base = () => (typeof API_BASE !== 'undefined' ? API_BASE : '');
  const note = (msg) => { if (typeof addLog === 'function') addLog(msg); };

  function setStatus(msg, tone) {
    const el = $('safety-status');
    if (!el) return;
    clearTimeout(_flashTimer);
    el.textContent = msg || '';
    el.className = 'settings-sub' + (tone ? ` safety-status-${tone}` : '');
    if (msg && tone === 'ok') {
      _flashTimer = setTimeout(() => {
        if (el.textContent === msg) {
          el.textContent = '';
          el.className = 'settings-sub';
        }
      }, 3500);
    }
  }

  function renderStopChoices(sg) {
    const row = $('safety-stop-row');
    if (!row) return;
    row.textContent = '';
    const choices = Array.isArray(sg.choices) && sg.choices.length ? sg.choices : [80, 90, 95, 100];
    const on = !!sg.enabled;
    row.setAttribute('role', 'radiogroup');
    row.setAttribute('aria-label', 'Spend guard stop point');
    for (const pct of choices) {
      const btn = document.createElement('button');
      btn.type = 'button';
      const active = Number(sg.stop_pct) === Number(pct);
      btn.className = 'settings-opt' + (active ? ' active' : '');
      btn.setAttribute('role', 'radio');
      btn.setAttribute('aria-checked', String(active));
      btn.dataset.stopPct = String(pct);
      btn.disabled = !on;
      btn.textContent = `${pct}%`;
      btn.addEventListener('click', () => {
        if (Number(sg.stop_pct) !== Number(pct)) save({ stop_pct: Number(pct) });
      });
      row.appendChild(btn);
    }
  }

  function renderSpendStatus(sg, usage) {
    const el = $('safety-spend-status');
    if (!el) return;
    if (!sg.enabled) {
      el.className = 'settings-sub safety-status-warn';
      el.textContent = 'Spend guard is off. Claude and ChatGPT can run onto paid extra usage or workspace credits if enabled on the account.';
      return;
    }
    const blocks = [];
    const readings = [];
    for (const [fam, label] of [['claude', 'Claude'], ['codex', 'ChatGPT']]) {
      const m = (usage && usage[fam]) || {};
      if (m.guard_block && m.guard_block.reason) {
        blocks.push(m.guard_block.reason);
      } else {
        const live = (m.windows || []).filter((w) => w && w.live !== false);
        if (live.length) {
          const top = Math.max(...live.map((w) => Number(w.pct) || 0));
          readings.push(`${label} ${top}%`);
        }
      }
    }
    if (blocks.length) {
      el.className = 'settings-sub safety-status-warn';
      el.textContent = 'Active stop: ' + blocks.join(' ');
      return;
    }
    el.className = 'settings-sub';
    const tail = readings.length ? ` (${readings.join(', ')} used now).` : '.';
    el.textContent = `Spend guard is on: stops Claude and ChatGPT at ${sg.stop_pct || 100}%${tail}`;
  }

  function renderLevels(s) {
    const row = $('safety-level-row');
    const noteEl = $('safety-level-note');
    if (!row) return;
    row.textContent = '';
    const on = !!s.sentinel;
    const cur = s.sentinel_level || 'standard';
    row.setAttribute('role', 'radiogroup');
    row.setAttribute('aria-label', 'Sentinel scan level');
    for (const [val, label] of [['standard', 'STANDARD'], ['strict', 'STRICT']]) {
      const btn = document.createElement('button');
      btn.type = 'button';
      const active = cur === val;
      btn.className = 'settings-opt' + (active ? ' active' : '');
      btn.setAttribute('role', 'radio');
      btn.setAttribute('aria-checked', String(active));
      btn.dataset.sentinelLevel = val;
      btn.disabled = !on;
      btn.textContent = label;
      btn.addEventListener('click', () => {
        if (cur !== val) save({ sentinel_level: val });
      });
      row.appendChild(btn);
    }
    if (noteEl) {
      noteEl.textContent = on
        ? (LEVEL_NOTES[cur] || LEVEL_NOTES.standard)
        : 'Sentinel is off. Web results and connected tools are not scanned for prompt injection.';
    }
  }

  function renderSecure() {
    const btn = $('safety-secure-btn');
    const st = $('safety-secure-status');
    const sec = (_state && _state.secure) || {};
    if (!btn) return;
    const on = !!sec.on;
    const box = $('safety-secure');
    if (box) box.classList.toggle('is-on', on);
    btn.textContent = on ? 'TURN OFF SECURE MODE' : 'TURN ON SECURE MODE';
    btn.classList.toggle('active', on);
    if (st) {
      st.textContent = on
        ? 'Secure Mode is on.'
        : 'Secure Mode is off. Individual guards below may still be on.';
    }
  }

  // Off sets every Secure Mode setting back to its plain default (the
  // spend guard stays on, since it only ever protects the account).
  const SECURE_OFF = { folder_lock: false, allow_shell: false, sentinel_level: 'standard', lockdown: false };

  function toggleSecureMode() {
    const sec = (_state && _state.secure) || {};
    if (sec.on) {
      save({ ...SECURE_OFF, __note: 'Secure Mode off' });
    } else if (sec.preset) {
      save({ ...sec.preset, __note: 'Secure Mode on' });
    }
  }

  function formatWhen(ts) {
    if (!ts) return '';
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return '';
    return d.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  }

  function renderLog(entries) {
    const box = $('safety-log');
    if (!box) return;
    box.textContent = '';
    const rows = Array.isArray(entries) ? entries : [];
    if (!rows.length) {
      const empty = document.createElement('div');
      empty.className = 'safety-log-empty';
      empty.textContent = 'Nothing blocked or flagged yet.';
      box.appendChild(empty);
      return;
    }
    for (const ev of rows) {
      const row = document.createElement('div');
      row.className = 'safety-log-row';

      const head = document.createElement('div');
      head.className = 'safety-log-head';

      const kindRaw = String(ev.kind || 'blocked').toLowerCase();
      const kind = document.createElement('span');
      kind.className = `safety-log-kind ${kindRaw}`;
      kind.textContent = KIND_LABELS[kindRaw] || kindRaw.toUpperCase();
      head.appendChild(kind);

      const meta = document.createElement('span');
      meta.className = 'safety-log-meta';
      const bits = [];
      if (ev.engine) bits.push(String(ev.engine));
      if (ev.tool) bits.push(String(ev.tool));
      meta.textContent = bits.join(' / ') || 'safety';
      head.appendChild(meta);

      const when = document.createElement('span');
      when.className = 'safety-log-time';
      when.textContent = formatWhen(ev.at);
      head.appendChild(when);

      const detail = document.createElement('div');
      detail.className = 'safety-log-detail';
      detail.textContent = String(ev.detail || '');

      row.appendChild(head);
      row.appendChild(detail);
      box.appendChild(row);
    }
  }

  function render() {
    if (!_state) return;
    const s = _state.settings || {};
    const sg = _state.spend_guard || {};

    const spendTog = $('safety-spend-toggle');
    if (spendTog) spendTog.checked = !!sg.enabled;
    renderStopChoices(sg);
    renderSpendStatus(sg, _state.usage);

    const lockTog = $('safety-lock-toggle');
    if (lockTog) lockTog.checked = !!s.folder_lock;
    const shellTog = $('safety-shell-toggle');
    if (shellTog) {
      shellTog.checked = !!s.allow_shell;
      shellTog.disabled = !s.folder_lock;
      const wrap = shellTog.closest('.safety-sub-toggle');
      if (wrap) wrap.classList.toggle('is-disabled', !s.folder_lock);
    }

    const sentTog = $('safety-sentinel-toggle');
    if (sentTog) sentTog.checked = !!s.sentinel;
    const lockdownTog = $('safety-lockdown-toggle');
    if (lockdownTog) lockdownTog.checked = !!s.lockdown;
    const localTog = $('safety-local-toggle');
    if (localTog) localTog.checked = !!s.local_only;
    const archiveTog = $('safety-archive-toggle');
    if (archiveTog) archiveTog.checked = !!s.no_archive;
    renderSecure();
    renderLevels(s);
    renderLog(_state.log);
  }

  async function load() {
    if (!$('safety-spend-toggle')) return null;
    try {
      const res = await fetch(`${base()}/safety`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      _state = await res.json();
      render();
      return _state;
    } catch (e) {
      setStatus(`Could not load safety settings: ${e.message || e}`, 'err');
      return null;
    }
  }

  async function save(patch) {
    if (!patch || typeof patch !== 'object') return;
    if (_busy) return;
    _busy = true;
    setStatus('Saving...', '');
    const logNote = patch.__note;
    if ('__note' in patch) { patch = { ...patch }; delete patch.__note; }
    try {
      const res = await fetch(`${base()}/safety`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Data-Request': '1' },
        body: JSON.stringify(patch),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok || data.error) {
        await load();
        setStatus(`Not saved: ${data.error || `HTTP ${res.status}`}`, 'err');
        return;
      }
      const prevUsage = _state ? _state.usage : null;
      _state = {
        settings: data.settings || {},
        spend_guard: data.spend_guard || {},
        usage: data.usage || prevUsage || {},
        secure: data.secure || {},
        log: data.log || [],
      };
      render();
      setStatus('Saved.', 'ok');
      if ('spend_guard' in patch || 'stop_pct' in patch) {
        note(`Spend guard ${_state.spend_guard.enabled ? `on (${_state.spend_guard.stop_pct}%)` : 'off'}`);
        if (typeof fetchUsage === 'function') fetchUsage();
      }
      if (logNote) note(logNote);
      if ('lockdown' in patch) note(`Lockdown ${_state.settings.lockdown ? 'on' : 'off'}`);
      if ('local_only' in patch) note(`Local only ${_state.settings.local_only ? 'on' : 'off'}`);
      if ('no_archive' in patch) note(`No chat archive ${_state.settings.no_archive ? 'on' : 'off'}`);
      if ('folder_lock' in patch) {
        note(`Folder lock ${_state.settings.folder_lock ? 'on' : 'off'}`);
      }
      if ('sentinel' in patch || 'sentinel_level' in patch) {
        note(`Sentinel ${_state.settings.sentinel ? _state.settings.sentinel_level : 'off'}`);
      }
    } catch (e) {
      await load();
      setStatus(`Not saved: ${e.message || e}`, 'err');
    } finally {
      _busy = false;
    }
  }

  window.loadSafety = load;
  window.saveSafety = save;
  window.toggleSecureMode = toggleSecureMode;
  window.SafetySettings = { load, save };
})();
