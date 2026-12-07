// Dashboard themes: Terminal (default for new profiles), Minimal, Cyber, and Event Horizon, all available from the start.
// Terminal layers on Minimal's flat layout, so both body classes are set for it. Each dashboard profile
// keeps its own choice, plus optional per-theme color and font overrides from the Settings customizer.
// The RewardThemes name dates from when Event Horizon was a Void Patrol reward; app.js and the arcade
// host still call it to re-apply a profile's theme.
const EVENT_HORIZON = 'event-horizon';
const THEMES = ['minimal', 'terminal', 'cyber', EVENT_HORIZON];
const DEFAULT_THEME = 'terminal'; // what a profile with no saved choice gets
const names = { minimal: 'MINIMAL', terminal: 'TERMINAL', cyber: 'CYBER', [EVENT_HORIZON]: 'EVENT HORIZON' };
const selections = new Map();
let profile = '';

// ── Customizer model ─────────────────────────────────────────
// Each field writes one value into every semantic token that plays that role across the four themes.
// The first token listed is the one read back as the theme's default.
const COLOR_FIELDS = [
  { id: 'bg', label: 'Background', vars: ['--data-bg', '--p-bg', '--surf-ctl', '--surf-well', '--surf-field',
    '--surf-deep', '--surf-media', '--surf-sunken', '--min-input'] },
  { id: 'surface', label: 'Panels', vars: ['--min-surface', '--p-surface', '--surf-card', '--data-bg2',
    '--surf-bubble', '--surf-ctl2'] },
  { id: 'border', label: 'Borders', vars: ['--min-border', '--p-edge', '--edge-cool-1', '--edge-0', '--edge-black',
    '--edge-1', '--edge-2', '--edge-3', '--edge-4', '--edge-cool-2', '--edge-5', '--edge-deep', '--edge-deep-2',
    '--min-scroll'] },
  { id: 'text', label: 'Text', vars: ['--data-text', '--p-ink', '--ink-1', '--ink-2', '--ink-3', '--min-text2'] },
  { id: 'dim', label: 'Muted text', vars: ['--data-text-dim', '--p-muted', '--ink-4', '--ink-5', '--ink-6'] },
  { id: 'accent', label: 'Accent', vars: ['--data-orange', '--p-accent', '--data-blue2'] },
  // Terminal only: colors just the sidebar nav buttons, never the chat panes.
  { id: 'nav', label: 'Nav color', vars: ['--nav-color'], themes: ['terminal'] },
];
const RAISED_VARS = ['--min-surface2', '--min-surface3', '--surf-raised', '--surf-ctl-hi', '--surf-track', '--p-raised'];
const ACCENT_RGB_VARS = ['--accent-rgb', '--min-accent-rgb', '--p-rgb'];
const FONTS = [
  ['', 'Theme default'],
  ["'JetBrains Mono', 'Cascadia Code', Consolas, monospace", 'JetBrains Mono'],
  ["'Share Tech Mono', Consolas, monospace", 'Share Tech Mono'],
  ["Consolas, Menlo, 'Courier New', monospace", 'Consolas / Menlo'],
  ["'Inter', -apple-system, 'Segoe UI', system-ui, sans-serif", 'Inter'],
  ["system-ui, -apple-system, 'Segoe UI', sans-serif", 'System UI'],
  ["'Antonio', sans-serif", 'Antonio'],
  ["'Orbitron', 'Antonio', sans-serif", 'Orbitron'],
  ["Georgia, 'Times New Roman', serif", 'Georgia'],
];
const FONT_FIELDS = [
  { id: 'fontMain', label: 'Interface font', variable: '--font-main' },
  { id: 'fontMono', label: 'Code and numbers font', variable: '--font-mono' },
];
const FONT_VALUES = new Set(FONTS.map(([value]) => value).filter(Boolean));
// Terminal only: how the sidebar nav buttons are drawn. '' is the theme default (every button in Nav color).
const NAV_STYLES = [['', 'One color (Nav color)'], ['coded', 'Color-coded'], ['plain', 'Plain rows']];
const CHOICE_FIELDS = [{ id: 'navStyle', label: 'Nav buttons', options: NAV_STYLES, themes: ['terminal'] }];
const shownFor = (f, theme) => !f.themes || f.themes.includes(theme);
let custom = {};           // this profile's overrides, keyed by theme then field id
const applied = new Set(); // properties the customizer has set inline on <body>

function read(key) {
  try { return localStorage.getItem(key); } catch (_) { return null; }
}
function customKey() { return profile ? 'data-theme-custom:' + profile : 'data-theme-custom'; }
function setStatus(text) {
  const status = document.getElementById('theme-status');
  if (status) status.textContent = text;
}
function toHex(value) {
  const v = String(value || '').trim().toLowerCase();
  if (/^#[0-9a-f]{6}$/.test(v)) return v;
  if (/^#[0-9a-f]{3}$/.test(v)) return '#' + [...v.slice(1)].map(c => c + c).join('');
  const m = v.match(/^rgba?\(\s*(\d+)[\s,]+(\d+)[\s,]+(\d+)/);
  if (m) return '#' + m.slice(1, 4).map(n => Math.min(255, +n).toString(16).padStart(2, '0')).join('');
  return '';
}
function channels(hex) {
  const n = parseInt(hex.slice(1), 16);
  return [(n >> 16) & 255, (n >> 8) & 255, n & 255];
}
function luminance(hex) {
  const [r, g, b] = channels(hex).map(c => {
    const s = c / 255;
    return s <= 0.03928 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
// Only canonical #rrggbb colors and fonts from the list above are accepted from storage.
function sanitize(entry) {
  const clean = {};
  if (!entry || typeof entry !== 'object') return clean;
  for (const f of COLOR_FIELDS) {
    const value = entry[f.id];
    if (typeof value === 'string' && /^#[0-9a-f]{6}$/.test(value)) clean[f.id] = value;
  }
  for (const f of FONT_FIELDS) if (FONT_VALUES.has(entry[f.id])) clean[f.id] = entry[f.id];
  for (const f of CHOICE_FIELDS) if (f.options.some(([v]) => v && v === entry[f.id])) clean[f.id] = entry[f.id];
  return clean;
}
function loadCustom() {
  custom = {};
  try {
    const parsed = JSON.parse(read(customKey()) || '{}');
    for (const theme of THEMES) {
      const entry = sanitize(parsed && parsed[theme]);
      if (Object.keys(entry).length) custom[theme] = entry;
    }
  } catch (_) { custom = {}; }
}
function persistCustom() {
  try {
    if (Object.keys(custom).length) localStorage.setItem(customKey(), JSON.stringify(custom));
    else localStorage.removeItem(customKey());
  } catch (_) {
    setStatus('Custom colors changed for this visit. Browser storage is unavailable.');
  }
}
function setVar(name, value) {
  document.body.style.setProperty(name, value);
  applied.add(name);
}
function clearCustom() {
  for (const name of applied) document.body.style.removeProperty(name);
  applied.clear();
}
function applyCustom(theme) {
  clearCustom();
  const o = custom[theme] || {};
  for (const f of COLOR_FIELDS) if (o[f.id]) f.vars.forEach(name => setVar(name, o[f.id]));
  if (o.surface) RAISED_VARS.forEach(name => setVar(name, 'color-mix(in srgb, ' + o.surface + ' 90%, var(--data-text))'));
  if (o.accent) {
    ACCENT_RGB_VARS.forEach(name => setVar(name, channels(o.accent).join(', ')));
    setVar('--data-orange2', 'color-mix(in srgb, ' + o.accent + ' 80%, #000000)');
    setVar('--min-on-accent', luminance(o.accent) > 0.4 ? '#000000' : '#ffffff');
  }
  if (o.bg) setVar('color-scheme', luminance(o.bg) > 0.45 ? 'light' : 'dark');
  for (const f of FONT_FIELDS) if (o[f.id]) setVar(f.variable, o[f.id]);
  if (o.navStyle) document.body.dataset.navStyle = o.navStyle; else delete document.body.dataset.navStyle;
  if (o.nav) setVar('--nav-on', luminance(o.nav) > 0.4 ? '#000000' : '#ffffff');
}
// Read the active theme's own values with the overrides lifted for a moment.
function themeDefaults() {
  const held = [...applied].map(name => [name, document.body.style.getPropertyValue(name)]);
  held.forEach(([name]) => document.body.style.removeProperty(name));
  const style = getComputedStyle(document.body);
  const out = {};
  for (const f of COLOR_FIELDS) {
    for (const name of f.vars) {
      const hex = toHex(style.getPropertyValue(name));
      if (hex) { out[f.id] = hex; break; }
    }
    out[f.id] = out[f.id] || '#000000';
  }
  held.forEach(([name, value]) => document.body.style.setProperty(name, value));
  return out;
}
function setField(id, value, { save = true } = {}) {
  const theme = currentTheme();
  const entry = { ...(custom[theme] || {}) };
  if (value) entry[id] = value; else delete entry[id];
  if (Object.keys(entry).length) custom[theme] = entry; else delete custom[theme];
  applyCustom(theme);
  if (save) persistCustom();
  syncCustomizer();
}
function syncCustomizer() {
  const root = document.getElementById('theme-custom');
  if (!root || !root.childElementCount) return;
  const theme = currentTheme();
  const o = custom[theme] || {};
  const defaults = themeDefaults();
  for (const f of COLOR_FIELDS) {
    const row = root.querySelector('[data-field="' + f.id + '"]');
    if (!row) continue;
    row.hidden = !shownFor(f, theme);
    const value = o[f.id] || defaults[f.id];
    const swatch = row.querySelector('input[type="color"]');
    const hex = row.querySelector('.theme-custom-hex');
    if (swatch.value !== value) swatch.value = value;
    if (document.activeElement !== hex) hex.value = value;
    row.classList.toggle('is-custom', Boolean(o[f.id]));
  }
  for (const f of CHOICE_FIELDS) {
    const row = root.querySelector('[data-field="' + f.id + '"]');
    if (!row) continue;
    row.hidden = !shownFor(f, theme);
    row.querySelector('select').value = o[f.id] || '';
    row.classList.toggle('is-custom', Boolean(o[f.id]));
  }
  for (const f of FONT_FIELDS) {
    const row = root.querySelector('[data-field="' + f.id + '"]');
    if (!row) continue;
    row.querySelector('select').value = o[f.id] || '';
    row.classList.toggle('is-custom', Boolean(o[f.id]));
  }
  const label = document.getElementById('theme-custom-theme');
  if (label) label.textContent = names[theme];
  const reset = document.getElementById('theme-custom-reset');
  if (reset) {
    reset.disabled = !custom[theme];
    reset.textContent = 'RESET ' + names[theme];
  }
}
function buildCustomizer() {
  const root = document.getElementById('theme-custom');
  if (!root || root.childElementCount) return;
  const row = (field, label) => {
    const node = document.createElement('div');
    node.className = 'theme-custom-row';
    node.dataset.field = field;
    const text = document.createElement('label');
    text.htmlFor = 'theme-custom-' + field;
    text.textContent = label;
    node.append(text);
    root.append(node);
    return node;
  };
  for (const f of COLOR_FIELDS) {
    const node = row(f.id, f.label);
    const swatch = document.createElement('input');
    swatch.type = 'color';
    swatch.id = 'theme-custom-' + f.id;
    const hex = document.createElement('input');
    hex.type = 'text';
    hex.className = 'theme-custom-hex';
    hex.maxLength = 7;
    hex.spellcheck = false;
    hex.setAttribute('aria-label', f.label + ' hex value');
    swatch.addEventListener('input', () => setField(f.id, swatch.value, { save: false }));
    swatch.addEventListener('change', () => setField(f.id, swatch.value));
    hex.addEventListener('change', () => {
      const value = toHex(hex.value.startsWith('#') ? hex.value : '#' + hex.value);
      if (value) setField(f.id, value);
      hex.value = swatch.value; // normalized on success, reverted on a bad entry
    });
    node.append(swatch, hex);
  }
  for (const f of CHOICE_FIELDS) {
    const node = row(f.id, f.label);
    const select = document.createElement('select');
    select.id = 'theme-custom-' + f.id;
    for (const [value, label] of f.options) select.add(new Option(label, value));
    select.addEventListener('change', () => setField(f.id, select.value));
    node.append(select);
  }
  for (const f of FONT_FIELDS) {
    const node = row(f.id, f.label);
    const select = document.createElement('select');
    select.id = 'theme-custom-' + f.id;
    for (const [value, label] of FONTS) select.add(new Option(label, value));
    select.addEventListener('change', () => setField(f.id, select.value));
    node.append(select);
  }
  document.getElementById('theme-custom-reset')?.addEventListener('click', () => {
    delete custom[currentTheme()];
    applyCustom(currentTheme());
    persistCustom();
    syncCustomizer();
  });
}

// ── Theme selection ──────────────────────────────────────────
function currentTheme() {
  const classes = document.body.classList;
  if (classes.contains('theme-event-horizon')) return EVENT_HORIZON;
  if (classes.contains('theme-terminal')) return 'terminal';
  return classes.contains('theme-cyberpunk') ? 'cyber' : 'minimal';
}
function paint() {
  document.querySelectorAll('#settings-theme-row [data-theme]').forEach(node => {
    node.classList.toggle('active', node.dataset.theme === currentTheme());
    node.setAttribute('aria-pressed', String(node.dataset.theme === currentTheme()));
  });
  const label = document.getElementById('theme-toggle-label');
  if (label) label.textContent = names[THEMES[(THEMES.indexOf(currentTheme()) + 1) % THEMES.length]];
  syncCustomizer();
}
function applyTheme(theme, { persist = true } = {}) {
  if (!THEMES.includes(theme)) { paint(); return false; }
  document.body.classList.toggle('theme-event-horizon', theme === EVENT_HORIZON);
  document.body.classList.toggle('theme-cyberpunk', theme === 'cyber' || theme === EVENT_HORIZON);
  document.body.classList.toggle('theme-terminal', theme === 'terminal');
  document.body.classList.toggle('theme-minimal', theme === 'minimal' || theme === 'terminal');
  document.body.classList.remove('theme-light');
  applyCustom(theme);
  if (persist) {
    selections.set(profile, theme);
    try { localStorage.setItem(profile ? 'data-theme:' + profile : 'data-theme', theme); }
    catch (_) {
      paint();
      setStatus('Appearance changed for this visit. Browser storage is unavailable.');
      return true;
    }
  }
  paint();
  return true;
}
function setProfile(id) {
  profile = typeof id === 'string' ? id : '';
  loadCustom();
  let saved = selections.get(profile) || read('data-theme:' + profile) || read('data-theme') || DEFAULT_THEME;
  if (saved === 'cyberpunk') saved = 'cyber';
  applyTheme(THEMES.includes(saved) ? saved : DEFAULT_THEME, { persist: false });
}

const orbit = '<circle cx="32" cy="32" r="11"/><ellipse cx="32" cy="32" rx="28" ry="12" transform="rotate(-30 32 32)"/><circle cx="32" cy="32" r="23" stroke-dasharray="2 7"/><circle cx="53" cy="19" r="3" fill="currentColor" stroke="none"/>';
const emblem = '<svg viewBox="0 0 64 64" fill="none" stroke="currentColor" stroke-width="1.4" aria-hidden="true">' + orbit + '</svg>';
const lockup = document.createElement('div');
lockup.className = 'event-horizon-lockup';
lockup.innerHTML = '<span class="theme-mark">' + emblem + '</span><span class="theme-lockup"><strong>EVENT HORIZON</strong><small>ORBITAL INTERFACE</small></span>';
document.querySelector('.header-left-elbow')?.append(lockup);
const atmosphere = document.createElement('div');
atmosphere.className = 'event-horizon-atmosphere';
atmosphere.setAttribute('aria-hidden', 'true');
atmosphere.innerHTML = '<svg viewBox="0 0 600 600" fill="none" stroke="currentColor"><circle cx="300" cy="300" r="205" opacity=".3"/><circle cx="300" cy="300" r="232" opacity=".25"/><circle cx="300" cy="300" r="153" stroke-width=".7"/><circle cx="300" cy="300" r="146" stroke-width="3" opacity=".4"/><ellipse cx="300" cy="300" rx="285" ry="86" transform="rotate(-28 300 300)"/><ellipse cx="300" cy="300" rx="270" ry="78" opacity=".35" transform="rotate(-28 300 300)"/><g class="orbit-motion"><circle cx="300" cy="300" r="248" stroke-dasharray="2 12"/><circle cx="300" cy="52" r="4" fill="currentColor"/><path d="M300 20v25M300 555v25M20 300h25M555 300h25"/></g></svg>';
document.querySelector('.data-main')?.prepend(atmosphere);

window.currentTheme = currentTheme;
window.applyTheme = applyTheme;
window.toggleTheme = () => applyTheme(THEMES[(THEMES.indexOf(currentTheme()) + 1) % THEMES.length]);
window._themeLabel = paint;
window.RewardThemes = { setProfile, paint };
buildCustomizer();
setProfile(window.getArcadeProfile?.() || '');
window.addEventListener('storage', event => {
  if (event.key === null || event.key === 'data-theme:' + profile) {
    selections.delete(profile);
    setProfile(profile);
  } else if (event.key === customKey()) {
    loadCustom();
    applyCustom(currentTheme());
    syncCustomizer();
  }
});
