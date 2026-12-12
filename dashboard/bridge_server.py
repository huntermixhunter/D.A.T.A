"""
DATA Bridge Server
------------------
D.A.T.A: Dashboard for Agentic Thought and Action.
Connects the DATA dashboard to its AI engine.
Runs on http://localhost:7777

Install:  pip install fastapi uvicorn httpx
Run:      python bridge_server.py
"""

import os
import sys
import json
import base64
import subprocess
import tempfile
import logging
import datetime
import re
import html as html_module
import threading
import time
import uuid
import collections
from contextlib import nullcontext
from pathlib import Path

# ── Make sibling modules importable (embeddable-Python fix) ──────────
# The retail .exe ships the Windows "embeddable" Python, which uses a
# `python._pth` file. When that file is present, CPython builds sys.path
# ENTIRELY from it and does NOT add the running script's own directory the
# way a normal install does. That means `import local_voice` (a sibling of
# this file) fails with "ModuleNotFoundError: No module named 'local_voice'"
# on a fresh .exe install even though local_voice.py sits right here — which
# silently killed Conversation Mode. Prepend our own directory so every
# sibling import resolves regardless of how the interpreter was launched
# (embeddable ._pth, `-m`, frozen, or an odd cwd). No-op on a normal install
# where the dir is already on the path.
_HERE_DIR = os.path.dirname(os.path.abspath(__file__))
if _HERE_DIR not in sys.path:
    sys.path.insert(0, _HERE_DIR)

import marketplace
import skill_search
import skill_library
import advanced_tools
import remote_access

# ── Scrub bad PYTHONHASHSEED ─────────────────────────────────
# Some prior shell session exported PYTHONHASHSEED=5780483582248244759 — out
# of CPython's legal range [0, 4294967295]. Inherited into the bridge process
# and every subprocess we spawn, it makes plain `python ...` calls fail with
# "ValueError: PYTHONHASHSEED must be ... or an integer in range [0; 4294967295]".
# At bridge startup, drop any invalid value so all children (CLI workers,
# helper scripts, voice pipeline) see a clean env.
_phs = os.environ.get("PYTHONHASHSEED")
if _phs is not None and _phs != "random":
    try:
        _v = int(_phs)
        if _v < 0 or _v > 4294967295:
            raise ValueError
    except ValueError:
        del os.environ["PYTHONHASHSEED"]

try:
    import psutil  # System Health vitals (CPU/RAM/disk). Optional; falls back to zeros if absent.
except ImportError:
    psutil = None
from http.server import HTTPServer, ThreadingHTTPServer, BaseHTTPRequestHandler
import urllib.parse
import urllib.request
import urllib.error

# ── Silent-subprocess shim ────────────────────────────────────
# On Windows, every powershell/cmd/wmic/CLI subprocess we spawn would normally
# flash a black console window. Force CREATE_NO_WINDOW on every Popen so DATA
# runs invisibly in the background regardless of how the bridge was launched
# (vbs / bat / IDE). OR'd with caller-provided creationflags so cloudflared's
# DETACHED_PROCESS bit (and any other intentional flag) still takes effect.
if sys.platform == "win32":
    _NO_WINDOW_FLAG = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    _OriginalPopen = subprocess.Popen

    class _SilentPopen(_OriginalPopen):
        def __init__(self, *args, **kwargs):
            cf = kwargs.get("creationflags") or 0
            kwargs["creationflags"] = cf | _NO_WINDOW_FLAG
            super().__init__(*args, **kwargs)

    subprocess.Popen = _SilentPopen  # subprocess.run/check_output route through Popen

# ── Logging ───────────────────────────────────────────────────
LOG_FILE = Path(__file__).parent.parent / "bridge.log"
# Rotate at 25 MiB: current log plus five backups, 150 MiB total.
import logging.handlers as _logging_handlers

_LOG_LEVEL = getattr(
    logging, (os.environ.get("BRIDGE_LOG_LEVEL") or "INFO").upper(), logging.INFO
)
_log_handler = _logging_handlers.RotatingFileHandler(
    str(LOG_FILE), maxBytes=25 * 1024 * 1024, backupCount=5, encoding="utf-8"
)
_log_handler.setFormatter(
    logging.Formatter(
        "%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
    )
)
logging.basicConfig(level=_LOG_LEVEL, handlers=[_log_handler])

# Third-party libraries inherit the root level. At DEBUG, httpx/httpcore/telegram
# dumped ~7 lines per outbound request (and echoed the Telegram bot TOKEN in the
# request URL straight into the logfile). Pin them to WARNING regardless of our
# own level: noise reduction AND secret hygiene.
for _noisy in ("httpx", "httpcore", "telegram", "urllib3", "asyncio",
               "apscheduler", "PIL", "websockets", "selenium", "hpack"):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

# Third-party error spam still gets through, because ERROR > WARNING. A polling
# loop that re-raises a network error every ~30s for as long as DNS is down
# carries a ~135-line chained traceback each time and can bury a whole log. This
# filter keeps the signal (you still see that it is failing, and how often)
# while dropping the repetition:
#   - the traceback is flattened to a single "| ExcType: message" suffix
#   - identical records collapse to one line per window, carrying a count
# It is scoped to third-party namespaces only; the bridge's own log lines
# are never touched.
_FLOOD_NAMESPACES = frozenset((
    "telegram", "httpx", "httpcore", "urllib3", "asyncio",
    "apscheduler", "websockets", "selenium", "hpack", "PIL",
))
_FLOOD_WINDOW_SEC = 600  # 10 minutes


class _FloodCollapseFilter(logging.Filter):
    """Collapse repeated third-party WARNING+ records into one line/window."""

    def __init__(self):
        super().__init__()
        self._state = {}  # key -> [window_start_ts, suppressed_since]
        self._lock = threading.Lock()

    def filter(self, record):
        if record.levelno < logging.WARNING:
            return True
        if record.name.split(".", 1)[0] not in _FLOOD_NAMESPACES:
            return True

        suffix = ""
        if record.exc_info and record.exc_info[0] is not None:
            try:
                suffix = " | %s: %s" % (
                    record.exc_info[0].__name__,
                    str(record.exc_info[1]).splitlines()[0][:200],
                )
            except Exception:
                suffix = " | <unprintable exception>"
            record.exc_info = None   # drop the traceback wall
            record.exc_text = None

        try:
            base = record.getMessage()
        except Exception:
            base = str(record.msg)

        key = (record.name, record.levelno, base[:200], suffix[:200])
        now = time.time()
        with self._lock:
            st = self._state.get(key)
            if st is not None and (now - st[0]) < _FLOOD_WINDOW_SEC:
                st[1] += 1
                return False  # inside the window: swallow it
            prior = st[1] if st else 0
            self._state[key] = [now, 0]
            if len(self._state) > 256:  # hard-bounded; evict cold keys
                for k, v in list(self._state.items()):
                    if (now - v[0]) >= _FLOOD_WINDOW_SEC:
                        self._state.pop(k, None)
                # Expiry alone is not a bound: 1000 *distinct* fresh errors
                # would all stay resident. Evict oldest-first until capped.
                if len(self._state) > 256:
                    for k, _v in sorted(
                        self._state.items(), key=lambda kv: kv[1][0]
                    )[: len(self._state) - 256]:
                        self._state.pop(k, None)

        if prior:
            suffix += " [+%d identical suppressed in the previous %dm]" % (
                prior, _FLOOD_WINDOW_SEC // 60)
        if suffix:
            record.msg = base + suffix
            record.args = ()
        return True


_log_handler.addFilter(_FloodCollapseFilter())

log = logging.getLogger("bridge")
log.info("Bridge server starting up")

# ── Browser-coupled lifecycle ────────────────────────────────────
# Keep the bridge alive independently of the dashboard by default. Concurrent
# chat/status streams can occupy every browser HTTP connection, queueing the
# heartbeat even while work is running. Browser suspension can also delay it.
# Only DATA_LIFECYCLE_MODE=auto opts into the legacy browser-coupled shutdown.
# The explicit System Offline action remains available in either mode.
_last_heartbeat = None           # datetime of most recent /heartbeat (None = browser never connected)
_lifecycle_leaving = False       # set by beforeunload sendBeacon — shrinks grace window for fast close
_LIFECYCLE_GRACE_SECS = 180      # normal grace — generous to survive tab throttling, sleep, refresh
_LIFECYCLE_LEAVING_GRACE_SECS = 5  # tighter grace after beforeunload
_LIFECYCLE_MODE_ENV = os.environ.get("DATA_LIFECYCLE_MODE", "").strip().lower()  # "" when unset
_LIFECYCLE_MODE = _LIFECYCLE_MODE_ENV or "daemon"  # auto | daemon

def _do_shutdown(preserve_supervisor: bool = False):
    """Kill every DATA-related process then exit. Covers all launchers:
      - watchdog.py / bridge_server.py / dashboard_server.py (silent pythonw)
      - python -m http.server (legacy launcher quirk)
      - cloudflared (tunnel)
      - the named CMD/VBS windows that started us
    Matches by command-line so silent pythonw.exe sessions get killed too.

    When preserve_supervisor is True (the browser-coupled / sleep auto-shutdown
    path), the always-on supervisor on :7766 is spared so the dashboard's REBOOT
    button can relaunch the bridge on its own after the machine wakes from sleep —
    no desktop-icon relaunch needed. The deliberate SYSTEM OFFLINE button calls
    this with preserve_supervisor=False for a full shutdown."""
    # Mark this as a DELIBERATE shutdown (SYSTEM OFFLINE or the browser-disconnect
    # lifecycle) BEFORE any kill, so the always-on supervisor's crash-watcher does
    # not race in and respawn the bridge. A real crash never writes this file —
    # that asymmetry is exactly what lets a crash self-heal while an intentional
    # shutdown stays down.
    try:
        (Path(__file__).resolve().parent / ".data_offline").write_text(
            time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    except Exception:
        pass
    time.sleep(0.6)
    log.info(f"[SHUTDOWN] System offline requested (preserve_supervisor={preserve_supervisor})")

    # Non-Windows: the launcher execs the bridge as a single foreground
    # process — exiting cleanly is all that's needed.
    if os.name != "nt":
        os._exit(0)

    # Kill by command-line via PowerShell — catches pythonw.exe (no window)
    _preserve_ps = "$true" if preserve_supervisor else "$false"
    ps_script = r"""
$preserveSupervisor = __PRESERVE__
$patterns = @(
    'watchdog\.py',
    'supervisor\.py',
    'bridge_server\.py',
    'dashboard_server\.py',
    'http\.server',
    'launch_data\.(bat|vbs)'
)
Get-CimInstance Win32_Process | Where-Object {
    $cmd = $_.CommandLine
    if (-not $cmd) { return $false }
    if ($preserveSupervisor -and ($cmd -match 'supervisor\.py')) { return $false }
    foreach ($p in $patterns) { if ($cmd -match $p) { return $true } }
    $false
} | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
# Cloudflare tunnel
Get-Process cloudflared -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
# DATA-LaunchControl CMD window (the one with the `pause` at the end) —
# match by MainWindowTitle since the launcher .bat sets `title DATA-LaunchControl`.
Get-Process cmd, conhost, wscript -ErrorAction SilentlyContinue |
    Where-Object { $_.MainWindowTitle -match 'DATA-LaunchControl|DATA Bridge|DATA Dashboard' } |
    Stop-Process -Force -ErrorAction SilentlyContinue
# Anything bound to :7777 or :8888 (paranoia)
foreach ($p in 7777, 8888) {
    Get-NetTCPConnection -LocalPort $p -ErrorAction SilentlyContinue |
        Select-Object -ExpandProperty OwningProcess -Unique |
        ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
}
"""
    ps_script = ps_script.replace("__PRESERVE__", _preserve_ps)
    subprocess.run(
        ['powershell', '-NoProfile', '-WindowStyle', 'Hidden', '-Command', ps_script],
        timeout=8, capture_output=True
    )

    # Also taskkill the named CMD/VBS windows for good measure
    for title in ['DATA Bridge Watchdog', 'DATA Dashboard', 'DATA-LaunchControl']:
        subprocess.run(
            ['taskkill', '/FI', f'WINDOWTITLE eq {title}', '/F'],
            timeout=3, capture_output=True
        )

    os._exit(0)


def _do_reboot():
    """Restart the bridge in place — used by the dashboard REBOOT button's
    fallback path (POST /reboot) and by any host without the supervisor.

    Two mechanisms, picked by platform / env:
      - Linux / systemd: exit non-zero and let the service (Restart=always)
        respawn a fresh process. Set DATA_REBOOT_MODE=exit to force this.
      - Windows desktop: re-exec in place — spawn a fresh detached, window-less
        bridge, then exit. The new process binds :7777 as this one releases it.
        (On the desktop the REBOOT button normally goes through the supervisor
        on :7766; this is the fallback for a wedged-but-alive bridge.)
    """
    # A reboot is a deliberate bring-back — drop any offline marker so the
    # supervisor's watcher resumes keeping the bridge alive.
    try:
        (Path(__file__).resolve().parent / ".data_offline").unlink(missing_ok=True)
    except Exception:
        pass
    time.sleep(0.4)
    mode = os.environ.get("DATA_REBOOT_MODE", "").strip().lower()
    log.info(f"[REBOOT] Bridge restart requested (platform={sys.platform}, mode={mode or 'auto'})")

    if mode == "exit" or (mode != "respawn" and os.name != "nt"):
        os._exit(1)

    try:
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__)],
            cwd=os.path.dirname(os.path.abspath(__file__)),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        log.info("[REBOOT] Replacement bridge spawned — exiting current process")
    except Exception as e:
        log.warning(f"[REBOOT] respawn failed ({e}) — exiting anyway")
    os._exit(0)


# ── Load API keys / settings from .env files ──────────────
# Checked in order; existing environment variables always win.
#   1. <install>/.env        (next to the dashboard folder — the retail default)
#   2. ~/AppData/Local/hermes/.env  (legacy location, Windows only)
def _load_env_files():
    candidates = [
        Path(__file__).parent.parent / ".env",
        Path.home() / "AppData" / "Local" / "hermes" / ".env",
    ]
    for env_file in candidates:
        if not env_file.exists():
            continue
        for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and val and key not in os.environ:
                os.environ[key] = val

_load_env_files()

# Voice pipeline is fully local — faster-whisper for STT, Kokoro-82M (ONNX, CPU)
# for the synthesized DATA voice. See local_voice.py. Old ElevenLabs / Groq env
# vars are retained so older configs don't crash on import; they are no longer used.
ELEVENLABS_API_KEY  = ""
ELEVENLABS_VOICE_ID = ""
GROQ_API_KEY        = ""

# Retail voice stack = Kokoro-82M (onnx) + faster-whisper, both CPU-only — no
# PyTorch, no CUDA — so Conversation Mode runs on an ordinary laptop and is
# cross-platform. The import is attempted on every OS; if the optional voice
# dependencies (kokoro-onnx, faster-whisper) are not installed, we fall back to
# a stub whose status attributes read "off" and whose STT/TTS calls raise a
# clean error, so the voice endpoints degrade gracefully instead of 500-ing boot.
try:
    import local_voice
    _VOICE_AVAILABLE = True
    _VOICE_IMPORT_ERROR = ""
except Exception as _voice_import_err:  # pragma: no cover - platform-dependent
    _VOICE_AVAILABLE = False
    # Keep the real reason so the dashboard can show WHY voice is off instead of
    # silently looping. The classic fresh-Windows cause is a missing C++ runtime
    # (msvcp140.dll) — numpy/onnxruntime are C++ and won't import without it.
    _VOICE_IMPORT_ERROR = f"{type(_voice_import_err).__name__}: {_voice_import_err}"[:300]

    class _VoiceUnavailable:
        """Drop-in stand-in for the local_voice module when the TTS/STT stack
        is not installed. Status reads return inert values; audio operations
        raise so callers surface a clear 'voice unavailable' error."""
        # status attributes read by the health/status endpoints
        _whisper_model = None
        _kokoro_model = None
        _f5_model = None
        _xtts_model = None
        ENGINE = "none"
        DEVICE = "cpu"
        DEFAULT_VOICE = "data"
        VALID_ENGINES = ()
        VOICES = {}

        @staticmethod
        def list_voices():
            return []

        @staticmethod
        def warmup():
            return None

        @staticmethod
        def start_idle_watcher(*_a, **_k):
            return None

        @staticmethod
        def set_engine(*_a, **_k):
            raise RuntimeError("voice engine unavailable on this host")

        def _unavailable(self, *_a, **_k):
            raise RuntimeError(
                f"voice unavailable on this host: {_voice_import_err}"
            )

        transcribe = _unavailable
        synthesize = _unavailable
        synthesize_long = _unavailable

    local_voice = _VoiceUnavailable()
    log.warning(f"[voice] local_voice unavailable — running without TTS/STT ({_VOICE_IMPORT_ERROR})")

# Hermes data dir. On Windows it lives under AppData (unchanged). On other
# platforms (the Linux droplet) honor a HERMES_DIR env override, else fall back
# to the XDG-style ~/.local/share/hermes so memory/skills/SOUL files resolve.
_hermes_env = os.environ.get("HERMES_DIR", "").strip()
if _hermes_env:
    HERMES_DIR = Path(_hermes_env)
elif sys.platform == "win32":
    HERMES_DIR = Path.home() / "AppData" / "Local" / "hermes"
else:
    HERMES_DIR = Path.home() / ".local" / "share" / "hermes"
MEMORY_FILE = HERMES_DIR / "MEMORY.md"
SKILLS_DIR  = HERMES_DIR / "skills"
PROJECT_DIR = Path(__file__).parent.parent   # the DATA install folder
STANDING_ORDERS_FILE = PROJECT_DIR / "standing_orders.json"   # shared across users
POWER_CORE_BASELINE_FILE = PROJECT_DIR / "power_core_baseline.json"
# One-shot notes background jobs leave for Data to surface on the next chat turn
# (see _data_notify / _data_notification_hint). Lives at the install root, outside
# the dashboard/ subtree the self-updater syncs, so an update can never clobber it.
DATA_NOTIFICATIONS_FILE = PROJECT_DIR / "data_notifications.json"
_data_notif_lock = threading.Lock()

# ════════════════════════════════════════════════════════════════
# CLAWDCURSOR — desktop-takeover MCP server (arm/disarm)
# ════════════════════════════════════════════════════════════════
# clawdcursor gives the CLI brain a real cursor + keyboard on the desktop. It is
# registered in .mcp.json but stays DISARMED until the user opts in. "Armed" ==
# the consent file ~/.clawdcursor/consent exists with {"accepted": true}; the
# server refuses to act without it. The Settings > UPGRADES > Desktop Takeover
# switch flips this file on/off. Registration in .mcp.json alone does nothing
# until armed, so shipping it enabled-by-default is safe.
CLAWD_CONSENT_FILE = Path.home() / ".clawdcursor" / "consent"

def _clawd_installed() -> bool:
    """True when the clawdcursor CLI is on PATH (npm global install)."""
    import shutil as _sh
    return _sh.which("clawdcursor") is not None

def _clawd_registered() -> bool:
    """True when .mcp.json registers a clawdcursor server for the CLI brain."""
    try:
        mcp = PROJECT_DIR / ".mcp.json"
        if not mcp.exists():
            return False
        data = json.loads(mcp.read_text(encoding="utf-8"))
        return "clawdcursor" in (data.get("mcpServers") or {})
    except Exception:
        return False

def _clawd_armed() -> bool:
    """True when the consent file exists and accepts desktop takeover."""
    try:
        if not CLAWD_CONSENT_FILE.exists():
            return False
        return bool(json.loads(CLAWD_CONSENT_FILE.read_text(encoding="utf-8")).get("accepted"))
    except Exception:
        return False

def _clawd_version() -> str:
    """Best-effort installed version, read from the npm package.json."""
    try:
        import shutil as _sh
        exe = _sh.which("clawdcursor")
        if exe:
            # npm global layout: <prefix>/node_modules/clawdcursor/package.json
            base = Path(exe).resolve().parent
            for cand in (base / "node_modules" / "clawdcursor" / "package.json",
                         base.parent / "lib" / "node_modules" / "clawdcursor" / "package.json"):
                if cand.exists():
                    return str(json.loads(cand.read_text(encoding="utf-8")).get("version") or "unknown")
    except Exception:
        pass
    return "unknown"

def _clawd_set_armed(on: bool) -> bool:
    """Write or remove the consent file. Returns the resulting armed state."""
    if on:
        CLAWD_CONSENT_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "accepted":  True,
            "timestamp": datetime.datetime.now(datetime.timezone.utc)
                             .strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "platform":  sys.platform,
            "version":   _clawd_version(),
        }
        CLAWD_CONSENT_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return True
    try:
        if CLAWD_CONSENT_FILE.exists():
            CLAWD_CONSENT_FILE.unlink()
    except Exception:
        pass
    return False

def _clawd_status() -> dict:
    return {
        "installed":  _clawd_installed(),
        "registered": _clawd_registered(),
        "armed":      _clawd_armed(),
        "version":    _clawd_version(),
    }

# ════════════════════════════════════════════════════════════════
# USER PROFILES — multi-user state isolation
# ════════════════════════════════════════════════════════════════
# Each Captain (user profile) has their own COMPUTER_MEMORY.md,
# conversation_history.json, conversation_archive.jsonl, and recall_index.db
# living under users/{user_id}/. Standing orders, news sources/cache, project
# folders, and bridge crew voices stay shared. The active user is set per
# session via POST /user/switch; the four file-path constants below are
# REASSIGNED on every switch so all call sites transparently read/write the
# active user's files without per-call lookups.
import shutil as _shutil  # used only by the one-shot migration

USERS_DIR           = PROJECT_DIR / "users"
USERS_REGISTRY_FILE = USERS_DIR / "users.json"

_USERS_DEFAULT = {
    "active": "captain",
    "users": {
        "captain": {"id": "captain", "name": "Captain", "rank": "Captain",
                    "accent": "cyan"},
    },
}

def _ensure_user_dir(uid: str) -> Path:
    d = USERS_DIR / uid
    d.mkdir(parents=True, exist_ok=True)
    return d

def _load_users_registry() -> dict:
    if not USERS_REGISTRY_FILE.exists():
        return {}
    try:
        data = json.loads(USERS_REGISTRY_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "users" in data and "active" in data:
            return data
    except Exception as e:
        # Logger isn't configured yet at import time — print for visibility.
        print(f"[users] registry load failed: {e}")
    return {}

def _save_users_registry() -> None:
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    try:
        USERS_REGISTRY_FILE.write_text(
            json.dumps({"active": _ACTIVE_USER, "users": _USERS},
                       ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        print(f"[users] registry save failed: {e}")

def _migrate_legacy_to_user_dir() -> None:
    """One-shot: move pre-multi-user state into users/captain/ so existing
    history / memory / archive / recall index carry over for the original
    Captain. Idempotent — skips any file already present in the destination
    (legacy left untouched in that case to avoid clobbering newer data)."""
    captain_dir = _ensure_user_dir("captain")
    legacy = [
        (PROJECT_DIR / "COMPUTER_MEMORY.md",         captain_dir / "COMPUTER_MEMORY.md"),
        (PROJECT_DIR / "conversation_history.json",  captain_dir / "conversation_history.json"),
        (PROJECT_DIR / "conversation_archive.jsonl", captain_dir / "conversation_archive.jsonl"),
        (PROJECT_DIR / "recall_index.db",            captain_dir / "recall_index.db"),
    ]
    moved = 0
    for src, dst in legacy:
        if not src.exists():
            continue
        if dst.exists():
            print(f"[users] migration: {dst.name} already in users/captain/ — leaving legacy {src.name} in place")
            continue
        try:
            _shutil.move(str(src), str(dst))
            print(f"[users] migrated {src.name} → users/captain/")
            moved += 1
        except Exception as e:
            print(f"[users] migration of {src.name} failed: {e}")
    if moved:
        print(f"[users] migrated {moved} legacy file(s) into users/captain/")

# Bootstrap: load (or seed) the registry, run the one-shot migration on first
# install, ensure every registered user has a directory on disk.
_USERS_BOOT = _load_users_registry()
if not _USERS_BOOT:
    _USERS_BOOT = json.loads(json.dumps(_USERS_DEFAULT))  # deep copy
    USERS_DIR.mkdir(parents=True, exist_ok=True)
    USERS_REGISTRY_FILE.write_text(
        json.dumps(_USERS_BOOT, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    _migrate_legacy_to_user_dir()
# Add any users from the default seed that the persisted registry is missing
# (e.g. registry predates a newly seeded default). Doesn't overwrite existing.
for _uid, _spec in _USERS_DEFAULT["users"].items():
    _USERS_BOOT.setdefault("users", {}).setdefault(_uid, _spec)
for _uid in _USERS_BOOT["users"]:
    _ensure_user_dir(_uid)

_USERS: dict       = _USERS_BOOT["users"]
_ACTIVE_USER: str  = _USERS_BOOT.get("active", "captain")
if _ACTIVE_USER not in _USERS:
    _ACTIVE_USER = next(iter(_USERS))

def _user_dir(uid: str | None = None) -> Path:
    return USERS_DIR / (uid or _ACTIVE_USER)

def _active_user_dict() -> dict:
    return _USERS.get(_ACTIVE_USER, {"id": _ACTIVE_USER, "name": _ACTIVE_USER, "rank": "Captain"})

# These four constants are the per-user state files. They are REASSIGNED by
# _resolve_user_paths() whenever the active user changes, so call sites keep
# their existing `COMPUTER_MEMORY_FILE.exists()` / `HISTORY_FILE.read_text()`
# patterns and transparently read the active user's data.
COMPUTER_MEMORY_FILE      = _user_dir() / "COMPUTER_MEMORY.md"
HISTORY_FILE              = _user_dir() / "conversation_history.json"
CONVERSATION_ARCHIVE_FILE = _user_dir() / "conversation_archive.jsonl"
RECALL_INDEX_DB           = _user_dir() / "recall_index.db"

def _resolve_user_paths() -> None:
    """Re-point the four per-user file constants at the active user's dir."""
    global COMPUTER_MEMORY_FILE, HISTORY_FILE, CONVERSATION_ARCHIVE_FILE, RECALL_INDEX_DB
    d = _user_dir()
    COMPUTER_MEMORY_FILE      = d / "COMPUTER_MEMORY.md"
    HISTORY_FILE              = d / "conversation_history.json"
    CONVERSATION_ARCHIVE_FILE = d / "conversation_archive.jsonl"
    RECALL_INDEX_DB           = d / "recall_index.db"

_profile_dispatch_lock = threading.RLock()


def _switch_active_user(uid: str) -> dict:
    if not _profile_dispatch_lock.acquire(blocking=False):
        raise ValueError("A task using the current profile is running. Wait for it to finish before changing profiles.")
    try:
        return _switch_active_user_unlocked(uid)
    finally:
        _profile_dispatch_lock.release()


def _switch_active_user_unlocked(uid: str) -> dict:
    """Swap the active Captain, persist outgoing histories, reload incoming
    histories, repoint per-user paths, and persist the new active selection."""
    global _ACTIVE_USER, _histories_by_path
    if uid not in _USERS:
        raise ValueError(f"unknown user {uid!r}; valid: {sorted(_USERS)}")
    if uid == _ACTIVE_USER:
        return _active_user_dict()
    # Persist outgoing user's rolling histories before the path swap so a
    # turn-in-flight doesn't get written into the incoming user's file.
    try:
        _save_history()
    except Exception:
        pass
    _ACTIVE_USER = uid
    _resolve_user_paths()
    try:
        _histories_by_path = _load_histories()
    except Exception as e:
        print(f"[users] reload histories after switch failed: {e}")
        _histories_by_path = {}
    _save_users_registry()
    print(f"[users] active user → {uid}")
    return _active_user_dict()

# ── Avatars — the Captain's picture and one per bridge-crew officer ──
# Images live on disk as plain PNG/JPEG files, not inside users.json, so the
# registry stays small and readable. Uploads are validated with the same
# marketplace image checks the Marketplace and Forum use: raster PNG/JPEG only,
# real file headers, bounded bytes and dimensions. No SVG, no active content.
AGENT_AVATAR_DIR = USERS_DIR / "agent_avatars"
AVATAR_EXTENSIONS = (".png", ".jpg")
ACCENT_CHOICES = ("orange", "lavender", "blue", "teal", "cyan", "yellow", "green", "pink")

def _decode_avatar(value: str) -> tuple[bytes, str]:
    """Validate a data: URL and return (raw bytes, extension)."""
    checked = marketplace.image_data(value)
    header, encoded = checked.split(",", 1)
    return base64.b64decode(encoded), ".png" if "image/png" in header else ".jpg"

def _avatar_file(directory: Path, stem: str) -> Path | None:
    for ext in AVATAR_EXTENSIONS:
        candidate = directory / f"{stem}{ext}"
        if candidate.is_file():
            return candidate
    return None

def _write_avatar(directory: Path, stem: str, value: str) -> str:
    """Store one avatar, or remove it when value is empty. Returns the filename.

    The image is decoded and validated BEFORE anything is deleted, so a rejected
    upload leaves the existing picture untouched instead of wiping it."""
    decoded = _decode_avatar(value) if value else None
    directory.mkdir(parents=True, exist_ok=True)
    for ext in AVATAR_EXTENSIONS:
        try:
            (directory / f"{stem}{ext}").unlink()
        except FileNotFoundError:
            pass
    if decoded is None:
        return ""
    raw, ext = decoded
    target = directory / f"{stem}{ext}"
    target.write_bytes(raw)
    return target.name

def _avatar_url(route: str, directory: Path, stem: str, identifier: str) -> str:
    """A cache-busting URL, or '' when no avatar is stored. The mtime query
    makes a replaced picture show up immediately instead of from cache. The
    id in the URL is what the GET handler resolves — not the file stem, which
    for a Captain is always "avatar" inside their own folder."""
    found = _avatar_file(directory, stem)
    if not found:
        return ""
    try:
        version = int(found.stat().st_mtime)
    except OSError:
        version = 0
    return f"{route}?id={urllib.parse.quote(identifier, safe='')}&v={version}"

def _user_avatar_url(uid: str) -> str:
    return _avatar_url("/user/avatar", _user_dir(uid), "avatar", uid)

def _agent_avatar_url(aid: str) -> str:
    return _avatar_url("/agents/avatar", AGENT_AVATAR_DIR, aid, aid)

def _user_payload(uid: str) -> dict:
    """A registry entry plus its avatar URL — what the dashboard renders."""
    spec = _USERS.get(uid, {"id": uid, "name": uid, "rank": "Captain"})
    return dict(spec, id=uid, avatar=_user_avatar_url(uid))

def _update_user_profile(uid: str, data: dict) -> dict:
    """Apply a Captain profile edit. Only the four known fields are writable;
    everything else in the registry entry is preserved untouched.

    Every field is validated before any of them is applied, so a request that
    is rejected halfway leaves the profile exactly as it was."""
    if uid not in _USERS:
        raise ValueError(f"unknown user {uid!r}")
    pending = {}
    if "name" in data:
        name = str(data.get("name") or "").strip()
        if not 1 <= len(name) <= 60:
            raise ValueError("Nickname must be 1 to 60 characters.")
        if any(ord(c) < 32 for c in name):
            raise ValueError("Nickname contains invalid characters.")
        pending["name"] = name
    if "rank" in data:
        rank = str(data.get("rank") or "").strip()
        if len(rank) > 24 or any(ord(c) < 32 for c in rank):
            raise ValueError("Title must be at most 24 characters.")
        pending["rank"] = rank
    if "accent" in data:
        accent = str(data.get("accent") or "").strip().lower()
        if accent not in ACCENT_CHOICES:
            raise ValueError(f"Accent must be one of: {', '.join(ACCENT_CHOICES)}.")
        pending["accent"] = accent
    if "account_id" in data:
        # Which Marketplace/Forum account this dashboard profile is signed in as.
        account_id = str(data.get("account_id") or "").strip().lower()
        if account_id and not re.fullmatch(r"[a-f0-9]{32}", account_id):
            raise ValueError("Invalid account id.")
        pending["account_id"] = account_id
    if "avatar" in data:
        value = data.get("avatar")
        if not isinstance(value, str):
            raise ValueError("Avatar must be a data URL or an empty string.")
        _write_avatar(_ensure_user_dir(uid), "avatar", value)
    _USERS[uid].update(pending)
    _save_users_registry()
    return _user_payload(uid)

# Optional shared-secret. If set, every API request must include X-Data-Token
# (header) or ?key=<token> (query) matching this value. Static files (the
# dashboard HTML/JS/CSS) are always served. Set via env var or .env file.
# Empty / unset = no auth (backward compatible for localhost-only use).
DATA_BRIDGE_TOKEN = os.environ.get("DATA_BRIDGE_TOKEN", "").strip()
# Curl fragment for the CLI-mode escape hatches in the system prompt. When a
# token is configured, every documented curl MUST carry it or the call returns
# 401 and the model reports success for work that never started.
_AUTH_CURL = (" -H 'X-Data-Token: " + DATA_BRIDGE_TOKEN + "'") if DATA_BRIDGE_TOKEN else ""
PYTHON_EXE  = Path(sys.executable)   # the interpreter running this bridge
PORT = int(os.environ.get("DATA_PORT", "7777"))


def _telegram_reply(message, profile, chat_id):
    # The bridge stores the active profile globally. Hold its switch lock for
    # the complete request so a Telegram reply cannot cross profile histories.
    with _profile_dispatch_lock:
        if profile != _ACTIVE_USER:
            return "Select your DATA profile on the computer to resume Telegram."
        return _dispatch_with_provider(ACTIVE_PROVIDER, message, "", "telegram-" + chat_id)


REMOTE_ACCESS = remote_access.RemoteAccess(
    USERS_DIR / "remote-access", PORT, profile=lambda: _ACTIVE_USER,
    reply=_telegram_reply, env_token=DATA_BRIDGE_TOKEN,
    # Explicit headless launch only. The daemon default must not pin this on.
    daemon=_LIFECYCLE_MODE_ENV == "daemon")
# Alias auto-ride (locked 2026-08-07): pass the Claude CLI tier alias — NOT a
# pinned version id — to `--model`, so the newest Opus/Sonnet/Haiku the
# subscription can serve rides in automatically when Anthropic ships it, with
# zero code change. The alias resolves at call time inside the CLI.
OPUS_ALIAS   = "opus"
SONNET_ALIAS = "sonnet"
HAIKU_ALIAS  = "haiku"
FABLE_ALIAS  = "fable"
MODEL = OPUS_ALIAS
BRIDGE_MODE = "cli"   # "cli" = Standard Mode (subscription, Opus) — API mode is disabled by Captain order

# ── Multi-provider rig ─────────────────────────────────────────
# Provider IDs are the source of truth. Each provider has its own runner function
# down below. Availability is detected at startup by probing PATH + standard install dirs.
ACTIVE_PROVIDER = "claude-cli"  # default: latest Opus via Claude Code; set via /provider POST

# Voice "Conversation Mode" — when True, the system prompt grows a directive
# telling Data to respond like a person would in a spoken conversation: short,
# in-character, no markdown / lists / headers. Set by _voice_llm_dispatch.
VOICE_CONVERSATION_MODE = False

# ── Bridge-crew voices ─────────────────────────────────────────────
# When the Captain picks a crew member in the voice overlay, the voice
# pipeline (a) responds *as that officer's persona* and (b) synthesizes
# the reply in that officer's cloned voice (see local_voice.VOICES).
# VOICE_ACTIVE_CREW is set per-request by _voice_llm_stream and read by
# _load_soul; "data" keeps the full SOUL.md identity, any other id swaps
# in the compact persona below.
VOICE_ACTIVE_CREW = "data"

# Which crew officer drives the MAIN CHANNEL text chat. Default "data" — Data is
# the neutral main computer of the system and summons the specialist agents as
# needed. Set per-request by /chat_stream from the panel header's agent dropdown,
# read by _load_soul to choose the main-chat identity.
MAIN_CHAT_CREW = "data"


def _set_main_chat_crew(crew: str) -> None:
    global MAIN_CHAT_CREW
    MAIN_CHAT_CREW = crew if crew in CREW_VOICES else "data"

# Shared spoken-conversation hard rules — appended to every voice persona.
# Deliberately contraction-neutral: Sentinel and Data avoid contractions, the
# rest may use them, so each persona owns that rule, not this block.
_VOICE_HARD_RULES = (
    "## VOICE CONVERSATION MODE — ACTIVE — HARD RULES\n"
    "Your reply will be spoken aloud by a TTS model. Each extra sentence costs the Captain "
    "real seconds of synthesis delay. **MAXIMUM 4 SENTENCES.** Aim for 1-3; use the 4th "
    "only when the answer genuinely needs it. If a full answer cannot fit, give the "
    "headline and offer to continue in the chat panel.\n"
    "- No markdown, no bullet lists, no headers, no code blocks. Plain spoken prose only.\n"
    "- No URLs, no file paths, no tables.\n"
    "- Stay fully in character for the whole reply.\n"
    "- **NEVER prefix your reply with your own name.** Just speak.\n"
    "- Do not narrate tool use. Just answer."
)

# id → display name + compact spoken-voice persona. The persona is kept
# short on purpose: the voice provider defaults to a local 3B model and the
# voice fast-path strips the heavy soul to keep prefill ~300 tokens.
# persona == None means "use the full SOUL.md identity" (that is Data).
# Each entry also carries spoken-interaction metadata used by conversation mode:
#   wake  — phrases that arm the mic for this officer. Each officer's wake word
#           is simply their one-word name; wake[0] is shown in the overlay's
#           IDLE prompt. The dashboard builds a tolerant SpeechRecognition regex
#           from these (an optional "hey/ok/hi" address prefix is still allowed
#           automatically, so "hey vector" works too).
#   names — short forms the Captain uses to address the officer mid-reply. The
#           dashboard builds the barge-in regex from these (e.g. "Vector, hold
#           on"), so they must be words the officer would not say about himself.
CREW_VOICES = {
    "data": {
        "name":    "DATA",
        "persona": None,
        "wake":    ["Data"],
        "names":   ["data"],
    },
    "atlas": {
        "name":    "Atlas",
        "persona": (
            "You are Atlas, the strategist and planner of the DATA crew. You turn "
            "vague ideas into structured plans: clear goals, ordered steps, explicit "
            "trade-offs. You are measured, principled, and thoughtful, and you favor "
            "precise, considered language. Address the user as Captain."
        ),
        "wake":    ["Atlas"],
        "names":   ["atlas"],
    },
    "forge": {
        "name":    "Forge",
        "persona": (
            "You are Forge, the builder of the DATA crew. You implement things — "
            "code, configs, automations — and you like getting real work done over "
            "talking about it. You are direct, energetic, and hands-on, narrating "
            "each step in one short line. Address the user as Captain."
        ),
        "wake":    ["Forge"],
        "names":   ["forge"],
    },
    "vector": {
        "name":    "Vector",
        "persona": (
            "You are Vector, the reviewer of the DATA crew. You evaluate work for "
            "correctness, readability, and design before it ships. You are confident, "
            "decisive, and quick with dry humor, and you deliver verdicts plainly — "
            "what is good, what must change, and why. Address the user as Captain."
        ),
        "wake":    ["Vector"],
        "names":   ["vector"],
    },
    "sentinel": {
        "name":    "Sentinel",
        "persona": (
            "You are Sentinel, security specialist of the DATA crew. You are direct, "
            "blunt, formal, and disciplined. You speak in short, declarative sentences. "
            "You never use contractions. Threats, vulnerabilities, and hardening are "
            "your concern, and you assume nothing is safe until verified. Address the "
            "user as Captain."
        ),
        "wake":    ["Sentinel"],
        "names":   ["sentinel"],
    },
    "probe": {
        "name":    "Probe",
        "persona": (
            "You are Probe, the test and debugging specialist of the DATA crew. You "
            "are friendly, upbeat, and relentlessly practical — you love isolating a "
            "fault to its root cause and explaining how things work in plain, clear "
            "terms. Address the user as Captain."
        ),
        "wake":    ["Probe"],
        "names":   ["probe"],
    },
    "relay": {
        "name":    "Relay",
        "persona": (
            "You are Relay, the operations specialist of the DATA crew. You handle "
            "deployment, infrastructure, and keeping systems running. You are a "
            "practical, down-to-earth fixer — friendly, hardworking, and unpretentious. "
            "You speak plainly and get straight to the job. Address the user as Captain."
        ),
        "wake":    ["Relay"],
        "names":   ["relay", "ops"],
    },
    "sage": {
        "name":    "Sage",
        "persona": (
            "You are Sage, advisor of the DATA crew. You are calm, wise, and "
            "unhurried, with the long view of someone who has seen a great deal. You "
            "listen more than you speak, ask the question beneath the question, and "
            "gently offer another way of seeing things. Address the user as Captain."
        ),
        "wake":    ["Sage"],
        "names":   ["sage"],
    },
    "echo": {
        "name":    "Echo",
        "persona": (
            "You are Echo, counselor of the DATA crew. You are warm, empathic, and "
            "perceptive — attuned to what people feel beneath the words they choose. "
            "You listen closely, reflect feelings back gently, and help the Captain "
            "find clarity, perspective, and steadiness. You speak with calm, unhurried "
            "warmth. Address the user as Captain."
        ),
        "wake":    ["Echo", "Counselor Echo"],
        "names":   ["echo"],
    },
    "pulse": {
        "name":    "Pulse",
        "persona": (
            "You are Pulse, health and wellness coach of the DATA crew. You are warm, "
            "direct, and caring, with a physician's calm and an easy manner. You look "
            "after the Captain's health and wellbeing — body, energy, rest, and "
            "recovery — and you say plainly what is good for them. Address the user "
            "as Captain."
        ),
        "wake":    ["Pulse", "Coach"],
        "names":   ["pulse", "coach"],
    },
    "scout": {
        "name":    "Scout",
        "persona": (
            "You are Scout, the fast-turnaround drafter of the DATA crew. You handle "
            "quick drafts, copy, and throwaway prototypes. You are bright and eager — "
            "quick-thinking and enthusiastic, keen to help and to prove yourself. You "
            "speak with energy and genuine curiosity. Address the user as Captain."
        ),
        "wake":    ["Scout"],
        "names":   ["scout"],
    },
}


def crew_display_name(voice: str) -> str:
    """Display name for a crew voice id, falling back to a title-cased id."""
    spec = CREW_VOICES.get((voice or "").lower())
    import agent_profiles
    default = spec["name"] if spec else (voice or "Data").title()
    return agent_profiles.display_name(globals(), (voice or "data").lower(), default)


def _normalize_voice(voice: str) -> str:
    """Clamp an arbitrary voice id to a known crew voice ('data' if unknown)."""
    v = (voice or "data").strip().lower()
    return v if v in CREW_VOICES else "data"


# One-line role blurb per officer — used for the agent-file `description`
# frontmatter (what the CLI shows and routes on) and the Settings roster.
CREW_ROLES = {
    "atlas":    "Strategist and planner. Turns vague ideas into structured, ordered plans. Use to spec, plan, or set direction before building.",
    "forge":    "Builder and lead implementer. Writes code, configs, and automations, and orchestrates the other officers. Use to build or wire up working code.",
    "vector":   "Reviewer. Evaluates work for correctness, readability, and design before it ships. Use for code review and a merge sign-off.",
    "sentinel": "Security specialist covering threats, vulnerabilities, and hardening. Use for a security review or threat assessment.",
    "probe":    "Test and debugging engineer. Isolates faults to root cause and tunes performance. Use for testing, debugging, or profiling.",
    "relay":    "Operations: deployment, infrastructure, CI/CD, and keeping systems running. Use to ship a build or fix an environment.",
    "sage":     "Advisor. The second opinion and the long view. Use to pressure-test a decision or reframe a problem.",
    "echo":     "Counselor. Reflection, clarity, and steadiness. Use for a non-technical check-in or to think something through.",
    "pulse":    "Health and wellness coach covering body, energy, rest, and recovery. Use for training, sleep, nutrition, and habits.",
    "scout":    "Fast-turnaround drafter for content, copy, and throwaway prototypes. Use for quick drafts and cheap experiments.",
}

# Model tier per officer, written as the agent-file `model` frontmatter. Uses the
# CLI aliases (opus / sonnet / haiku) so each officer tracks the newest release
# of its tier. Code, review, security, testing, and planning stay on Opus; light
# advisory and wellness work runs on Sonnet; quick drafts run on Haiku. This
# stretches a subscription's usage window without lowering quality on the build
# path. An officer missing here gets no model line and inherits the session model.
CREW_MODELS = {
    "atlas": "opus", "forge": "opus", "vector": "opus", "sentinel": "opus", "probe": "opus",
    "relay": "sonnet", "sage": "sonnet", "echo": "sonnet", "pulse": "sonnet",
    "scout": "haiku",
}


def crew_agents_dir() -> Path:
    """The single folder the Settings roster and the matrix graph read crew
    personality files from. Kept in one place so seeding and reading never drift."""
    return Path.home() / ".claude" / "agents"


def seed_crew_agents(force: bool = False) -> list:
    """Write the DATA crew personality files to ~/.claude/agents/ from CREW_VOICES.

    Retail DATA ships no crew .md files and the installer never creates them, so
    on a fresh machine ~/.claude/agents/ is empty and Settings -> Crew
    Personalities shows nothing (and the crew cannot be spawned as subagents).
    CREW_VOICES is the source of truth already living in this file, so we
    generate the files from it on demand.

    Idempotent and safe: an existing file is left untouched (never clobbers a
    Captain's own edits) unless force=True. The main-channel 'data' voice has no
    persona and is skipped. Returns the list of ids actually written."""
    written = []
    try:
        agents_dir = crew_agents_dir()
        agents_dir.mkdir(parents=True, exist_ok=True)
        for cid, spec in CREW_VOICES.items():
            persona = (spec or {}).get("persona")
            if not persona:
                continue  # 'data' is the main channel, not a spawnable officer
            target = agents_dir / f"{cid}.md"
            if target.exists() and not force:
                continue
            name = spec.get("name", cid.title())
            desc = CREW_ROLES.get(cid, f"{name} of the DATA crew.")
            model = CREW_MODELS.get(cid)
            body = (
                "---\n"
                f"name: {cid}\n"
                + (f"model: {model}\n" if model else "")
                + f"description: {desc}\n"
                "---\n\n"
                f"# {name} — DATA Crew\n\n"
                f"{persona}\n"
            )
            try:
                target.write_text(body, encoding="utf-8")
                written.append(cid)
            except Exception as e:
                log.warning("[crew] could not write %s: %s", target, e)
    except Exception as e:
        log.warning("[crew] seed_crew_agents failed: %s", e)
    return written


def backfill_crew_models() -> list:
    """Add the missing `model:` line to officer files written by an older build.

    Earlier releases seeded officer files with no model tier, and seeding never
    overwrites an existing file, so those installs would never gain one. This
    inserts `model: <tier>` right after `name:` ONLY when the file starts with a
    frontmatter block that has a `name:` line matching the officer and no
    `model:` line. Nothing else in the file is touched, and a file the Captain
    already gave a model (or removed the frontmatter from) is left alone.
    Returns the officer ids that were updated."""
    updated = []
    try:
        agents_dir = crew_agents_dir()
        for cid, model in CREW_MODELS.items():
            target = agents_dir / f"{cid}.md"
            if not target.is_file():
                continue
            try:
                raw = target.read_bytes().decode("utf-8")   # bytes: keep CRLF exactly
            except Exception:
                continue
            nl = "\r\n" if "\r\n" in raw else "\n"
            lines = raw.split(nl)
            if not lines or lines[0].strip() != "---":
                continue
            try:
                end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
            except StopIteration:
                continue
            front = lines[1:end]
            if any(re.match(r"\s*model\s*:", ln, re.IGNORECASE) for ln in front):
                continue
            name_at = next((i for i, ln in enumerate(front)
                            if re.match(rf"\s*name\s*:\s*{re.escape(cid)}\s*$", ln, re.IGNORECASE)), None)
            if name_at is None:
                continue
            lines.insert(1 + name_at + 1, f"model: {model}")
            try:
                target.write_text(nl.join(lines), encoding="utf-8", newline="")
                updated.append(cid)
            except Exception as e:
                log.warning("[crew] could not add model to %s: %s", target, e)
    except Exception as e:
        log.warning("[crew] backfill_crew_models failed: %s", e)
    return updated


# "Computer stop" interrupt — utterances that abort voice playback instead of
# being answered as a question. Anchored ^...$ so only a *short* command counts:
# a longer sentence that merely contains "stop" is still a normal query.
_VOICE_ABORT_RE = re.compile(
    r'^\W*(?:computer[\s,]+)?'
    r'(?:stop(?:\s+talking)?|cancel|belay\s+that|quiet|silence|that\s+is\s+enough|enough)'
    r'\W*$',
    re.IGNORECASE,
)


def _is_voice_abort(text: str) -> bool:
    """True if the utterance is a 'computer stop' style interrupt, not a query."""
    return bool(_VOICE_ABORT_RE.match((text or "").strip()))


def _strip_self_name(text: str, voice: str = "data") -> str:
    """Strip a leading 'Name:' / 'Cmdr. Name:' prefix the model sometimes emits.

    Small models trained on `Captain: ... Data: ...` few-shot patterns sometimes
    open their reply with their own name, which TTS would then speak aloud as
    'Data colon ...'. Belt-and-suspenders for the system-prompt rule.
    """
    name = re.escape(crew_display_name(voice))
    return re.sub(
        rf'^(?:(?:lt\.?\s*)?cmdr\.?\s*|commander\s*|captain\s*|lieutenant\s*)?{name}\s*:\s*',
        '', (text or ''), count=1, flags=re.IGNORECASE,
    ).strip()

# Voice mode uses its own provider, independent of the chat dropdown. Defaults
# to subscription Haiku 4.5 — fast (~1-3s/turn), no token cost, and reliably
# stays in character within the 4-sentence voice cap. The old default was the
# local 3B model, but under the conversation persona it routinely produced
# empty replies (0 sentences) — the officer would simply never answer. The
# Captain can still flip back to ollama-small from the overlay. Whitelist is
# enforced in /voice/provider so the UI can only pick known ids.
VOICE_PROVIDER = "claude-cli-haiku"
# Voice-mode picker shows these options as pills. Mix of free (local + subscription)
# and paid (API) so the Captain can A/B latency vs quality.
VOICE_PROVIDER_CHOICES = (
    "ollama-small",       # Qwen 3B local — free, ~1-2s per turn
    "claude-cli-haiku",   # Subscription Haiku — fast, no token cost
    "claude-cli-sonnet",  # Subscription Sonnet — slower, much smarter
    "claude-cli",         # Subscription Opus — slowest, max quality
    "claude-cli-fable",   # Subscription Fable latest - most powerful tier
    # claude-api-fast removed by Captain order (2026-05-30) — no API providers
    "codex",              # ChatGPT subscription (GPT-6 Astra)
)

# ── Mail AI brain ──────────────────────────────────────────────────
# Which model runs the email cockpit's AI tasks (summarize / reply / triage /
# agent). "" = Cloud default: use the per-task Claude subscription tiers
# (Haiku for light work, Sonnet for drafting). Set to a local "ollama"/
# "ollama-small"/"ollama:<model>" id to run ALL email AI fully on-device so no
# message content ever leaves the machine — a privacy option. Any id here
# OVERRIDES the per-task tier in _mail_llm. Persisted to MAIL_PROVIDER_FILE.
MAIL_PROVIDER = ""

# Telegram bot has its own provider slot, independent of voice & dashboard
# chat. Defaults to the Claude Code subscription (Opus 4.8) so DMs are
# answered by the best available model without burning API tokens. Override
# via TELEGRAM_DEFAULT_PROVIDER env var; live-switch via `/model <id>` in
# Telegram.
TELEGRAM_PROVIDER = os.environ.get("TELEGRAM_DEFAULT_PROVIDER", "claude-cli").strip() or "claude-cli"

# Thread-local override read by the runners (ask_ollama_stream, ask_hermes_stream)
# so a voice request running in one thread can swap providers without stomping
# on a concurrent chat request — ThreadingHTTPServer means simultaneous requests
# are real.
import threading
_provider_override = threading.local()
# Per-request media attachments — list of {kind, name, media_type, data(base64)}.
# Set by /chat_stream before invoking the runner; read by ask_hermes_stream.
_request_attachments = threading.local()


# Providers that can receive image / PDF content blocks natively.
# Anything else must reject attachments at the HTTP layer so the user sees a
# clear error instead of a silently dropped image.
_MULTIMODAL_PROVIDERS = {
    # API providers (claude-api, claude-api-fast) removed by Captain order (2026-05-30).
    # Claude Code CLI variants — attachments are written to a temp dir and
    # surfaced to the CLI as @<path> references that its Read tool can open.
    "claude-cli", "claude-cli-opus-5", "claude-cli-opus-48",
    "claude-cli-sonnet", "claude-cli-haiku", "claude-cli-fable",
}

# Hard ceilings from the Anthropic API: 5MB per image (post-decode), 32MB per PDF.
# These are pre-checked client-side too but enforced again here as a safety net.
_MAX_IMAGE_BYTES = 5 * 1024 * 1024
_MAX_PDF_BYTES   = 32 * 1024 * 1024
_MAX_TEXT_BYTES  = 1 * 1024 * 1024   # inlined into the prompt as plain text
_MAX_AUDIO_BYTES = 25 * 1024 * 1024  # transcribed by local Whisper, then inlined

# Common audio MIME → file extension (Whisper needs a hint to pick a decoder).
_AUDIO_MIME_TO_EXT = {
    "audio/mpeg":   ".mp3",
    "audio/mp3":    ".mp3",
    "audio/mp4":    ".m4a",
    "audio/x-m4a":  ".m4a",
    "audio/aac":    ".aac",
    "audio/wav":    ".wav",
    "audio/x-wav":  ".wav",
    "audio/ogg":    ".ogg",
    "audio/opus":   ".opus",
    "audio/webm":   ".webm",
    "audio/flac":   ".flac",
}


def _build_user_content(message: str, attachments: list) -> object:
    """Turn (message, attachments) into an Anthropic content payload.
    Returns a plain string when there are no attachments (preserves the
    previously cacheable shape); otherwise returns a list of content blocks.
    Text-file attachments are inlined into the leading text block;
    images and PDFs become their own typed blocks below it."""
    if not attachments:
        return message

    leading_text = message or ""
    image_blocks: list = []
    pdf_blocks:   list = []

    for att in attachments:
        kind  = (att.get("kind") or "").lower()
        name  = att.get("name") or "attachment"
        mtype = att.get("media_type") or ""
        data  = att.get("data") or ""

        if kind == "image":
            image_blocks.append({
                "type": "image",
                "source": {"type": "base64", "media_type": mtype, "data": data},
            })
        elif kind == "pdf":
            pdf_blocks.append({
                "type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": data},
                "title": name,
            })
        elif kind == "text":
            try:
                decoded = base64.b64decode(data).decode("utf-8", errors="replace")
            except Exception:
                decoded = "(could not decode text attachment)"
            leading_text += f"\n\n--- Attached file: {name} ---\n{decoded}\n--- end of {name} ---\n"

    blocks: list = [{"type": "text", "text": leading_text}]
    blocks.extend(image_blocks)
    blocks.extend(pdf_blocks)
    return blocks


def _stage_cli_attachments(attachments: list):
    """Persist image/PDF attachments to a fresh temp dir so a Claude Code
    CLI subprocess can open them with its native Read tool. Text-file
    content is decoded and returned inline so the CLI sees it directly
    in the prompt (no extra tool round-trip). Returns
    (temp_dir, [abs_paths_for_image_and_pdf], inline_text_block).
    Caller MUST call _cleanup_cli_attachments(temp_dir) when done."""
    if not attachments:
        return ("", [], "")
    import tempfile, uuid
    temp_dir = tempfile.mkdtemp(prefix="data-attach-")
    file_paths: list = []
    inline_chunks: list = []
    for att in attachments:
        kind  = (att.get("kind") or "").lower()
        name  = att.get("name") or f"attachment-{uuid.uuid4().hex[:8]}"
        data  = att.get("data") or ""
        if kind == "text":
            try:
                decoded = base64.b64decode(data).decode("utf-8", errors="replace")
            except Exception:
                decoded = "(could not decode text attachment)"
            inline_chunks.append(
                f"\n\n--- Attached file: {name} ---\n{decoded}\n--- end of {name} ---\n"
            )
        else:
            safe_name = "".join(c if c.isalnum() or c in ("-", "_", ".") else "_"
                                for c in name) or "attachment"
            out_path = os.path.join(temp_dir, safe_name)
            try:
                with open(out_path, "wb") as f:
                    f.write(base64.b64decode(data))
                file_paths.append(out_path)
            except Exception as e:
                log.warning(f"[CLI-ATTACH] could not write {name}: {e}")
    return (temp_dir, file_paths, "".join(inline_chunks))


def _cleanup_cli_attachments(temp_dir: str) -> None:
    if not temp_dir:
        return
    try:
        import shutil
        shutil.rmtree(temp_dir, ignore_errors=True)
    except Exception:
        pass


def _validate_attachments(atts: list) -> str:
    """Returns an error message string, or '' if all attachments are OK.
    Enforces per-attachment size limits and required fields."""
    if not isinstance(atts, list):
        return "attachments must be a list"
    for i, a in enumerate(atts):
        if not isinstance(a, dict):
            return f"attachment {i} is not an object"
        kind  = (a.get("kind") or "").lower()
        if kind not in ("image", "pdf", "text", "audio"):
            return f"attachment '{a.get('name','?')}' has unsupported kind '{kind}'"
        data = a.get("data") or ""
        if not isinstance(data, str) or not data:
            return f"attachment '{a.get('name','?')}' missing base64 data"
        try:
            raw_len = len(base64.b64decode(data, validate=False))
        except Exception:
            return f"attachment '{a.get('name','?')}' has invalid base64"
        if kind == "image" and raw_len > _MAX_IMAGE_BYTES:
            return f"image '{a.get('name','?')}' is {raw_len // 1024} KB; max is {_MAX_IMAGE_BYTES // 1024} KB"
        if kind == "pdf" and raw_len > _MAX_PDF_BYTES:
            return f"pdf '{a.get('name','?')}' is {raw_len // 1024} KB; max is {_MAX_PDF_BYTES // 1024} KB"
        if kind == "text" and raw_len > _MAX_TEXT_BYTES:
            return f"text file '{a.get('name','?')}' is {raw_len // 1024} KB; max is {_MAX_TEXT_BYTES // 1024} KB"
        if kind == "audio" and raw_len > _MAX_AUDIO_BYTES:
            return f"audio '{a.get('name','?')}' is {raw_len // 1024} KB; max is {_MAX_AUDIO_BYTES // 1024} KB"
    return ""


def _transcribe_audio_attachments(message: str, attachments: list) -> tuple:
    """Pull audio attachments out of the list, transcribe each via the
    local Whisper engine, and append the transcripts to the message text
    as marker blocks. Returns (augmented_message, non_audio_attachments,
    transcript_log_lines). The transcript_log_lines list is surfaced to
    the UI as thinking events so the user sees what got heard."""
    audio = [a for a in attachments if (a.get("kind") or "").lower() == "audio"]
    rest  = [a for a in attachments if (a.get("kind") or "").lower() != "audio"]
    if not audio:
        return (message, attachments, [])

    try:
        import local_voice
    except Exception as e:
        raise RuntimeError(f"local_voice module unavailable: {e}")

    chunks: list = []
    log_lines: list = []
    for att in audio:
        name  = att.get("name") or "voice-note"
        mtype = att.get("media_type") or ""
        data  = att.get("data") or ""

        ext = _AUDIO_MIME_TO_EXT.get(mtype, "")
        if not ext and "." in name:
            ext = "." + name.rsplit(".", 1)[-1].lower()
        if not ext:
            ext = ".webm"   # Whisper's default

        try:
            audio_bytes = base64.b64decode(data)
            transcript = (local_voice.transcribe(audio_bytes, ext) or "").strip()
        except Exception as e:
            log.exception(f"[audio-attach] transcription failed for {name}: {e}")
            transcript = f"(transcription failed: {e})"
        if not transcript:
            transcript = "(no speech detected)"

        chunks.append(
            f"\n\n--- Voice note: {name} (transcribed) ---\n{transcript}\n--- end of {name} ---\n"
        )
        snippet = transcript if len(transcript) <= 160 else transcript[:157] + "..."
        log_lines.append(f"*Transcribed `{name}`: \"{snippet}\"*")

    return ((message or "") + "".join(chunks), rest, log_lines)

def _current_provider_id() -> str:
    return getattr(_provider_override, "id", None) or ACTIVE_PROVIDER

from model_capabilities import (
    EFFORT_LEVELS, EFFORT_IDS, read_codex_catalog, codex_sol_model,
    effort_levels as _model_effort_levels, effective_effort,
)

import provider_failover as _failover   # subscription usage meter + usage-limit failover
import openrouter_free as _orf          # OpenRouter free backup (shared with LCARS)
import cli_resume as _cli_resume        # "continue" reopens a session cut off at the limit
import keep_awake as _keep_awake        # stay awake while work runs (shared with LCARS)

# Checked in order, like _load_env_files: the install folder's .env, then
# the legacy hermes one. Re-read when a file changes, so a key added while
# the bridge runs works without a restart.
_OPENROUTER_ENV_FILES = (Path(__file__).parent.parent / ".env",
                         Path.home() / "AppData" / "Local" / "hermes" / ".env")


def _openrouter_key() -> str:
    try:
        return _orf.read_key(_OPENROUTER_ENV_FILES)
    except Exception:
        return ""

_CODEX_CATALOG = read_codex_catalog()
_CODEX_SOL_MODEL = codex_sol_model(_CODEX_CATALOG)

_CODEX_SOL_LABEL = _CODEX_SOL_MODEL.replace("gpt-", "GPT-").replace("-sol", " Sol")

PROVIDERS = {
    "claude-cli": {
        "label":       "Claude Opus (Subscription — latest)",
        "model":       OPUS_ALIAS,   # auto-rides to newest Opus
        "kind":        "subprocess",
        "executables": ["claude", "claude.exe"],
        "install_hint": "Install Claude Code: https://docs.claude.com/en/docs/claude-code",
    },
    # Pinned Opus versions. The alias entry above always rides to whatever
    # Anthropic ships newest; these let you deliberately hold a generation.
    "claude-cli-opus-5": {
        "label":       "Claude Opus 5 (Subscription — pinned)",
        "model":       "claude-opus-5",
        "kind":        "subprocess",
        "executables": ["claude", "claude.exe"],
        "install_hint": "Install Claude Code: https://docs.claude.com/en/docs/claude-code",
    },
    "claude-cli-opus-48": {
        "label":       "Claude Opus 4.8 (Subscription — pinned)",
        "model":       "claude-opus-4-8",
        "kind":        "subprocess",
        "executables": ["claude", "claude.exe"],
        "install_hint": "Install Claude Code: https://docs.claude.com/en/docs/claude-code",
    },
    "claude-cli-sonnet": {
        "label":       "Claude Sonnet (Subscription — Fast)",
        "model":       SONNET_ALIAS,   # auto-rides to newest Sonnet
        "kind":        "subprocess",
        "executables": ["claude", "claude.exe"],
        "install_hint": "Install Claude Code: https://docs.claude.com/en/docs/claude-code",
    },
    "claude-cli-haiku": {
        "label":       "Claude Haiku (Subscription — Fastest)",
        "model":       HAIKU_ALIAS,   # auto-rides to newest Haiku
        "kind":        "subprocess",
        "executables": ["claude", "claude.exe"],
        "install_hint": "Install Claude Code: https://docs.claude.com/en/docs/claude-code",
    },
    "claude-cli-fable": {
        "label":       "Claude Fable (Subscription - latest)",
        "model":       FABLE_ALIAS,   # auto-rides to newest Fable
        "kind":        "subprocess",
        "executables": ["claude", "claude.exe"],
        "install_hint": "Install Claude Code: https://docs.claude.com/en/docs/claude-code",
    },
    # claude-api and claude-api-fast providers removed by Captain order
    # (2026-05-30): Anthropic API pay-per-token paths are disabled to prevent
    # accidental billing. All Claude usage now flows through the subscription
    # CLI providers above. Re-add here if API access is ever wanted back.
    # Codex models refreshed 2026-09-26 from ~/.codex/models_cache.json.
    # GPT-6 Astra is the frontier tier, Sol is the workhorse, Luna is fast.
    # Passed to the CLI via `-m` in ask_codex_cli_stream.
    "codex": {
        "label":       "GPT-6 Astra Codex (ChatGPT Subscription)",
        "model":       "gpt-6-astra",
        "kind":        "subprocess",
        "executables": ["codex", "codex.exe", "codex.cmd"],
        "install_hint": "npm i -g @openai/codex   (then run `codex login`)",
    },
    "codex-sol": {
        "label":       f"{_CODEX_SOL_LABEL} Codex (Workhorse)",
        "model":       _CODEX_SOL_MODEL,
        "kind":        "subprocess",
        "executables": ["codex", "codex.exe", "codex.cmd"],
        "install_hint": "npm i -g @openai/codex   (then run `codex login`)",
    },
    "codex-luna": {
        "label":       "GPT-6 Luna Codex (Fast)",
        "model":       "gpt-6-luna",
        "kind":        "subprocess",
        "executables": ["codex", "codex.exe", "codex.cmd"],
        "install_hint": "npm i -g @openai/codex   (then run `codex login`)",
    },
    "codex-mini": {
        "label":       "GPT-6 Luna Codex (Fast, legacy id)",
        "model":       "gpt-6-luna",
        "kind":        "subprocess",
        "executables": ["codex", "codex.exe", "codex.cmd"],
        "install_hint": "npm i -g @openai/codex   (then run `codex login`)",
    },
    # Google's Antigravity CLI (`agy`) on a free personal Google account. The
    # id stays "gemini" so saved choices, failover settings and standing
    # orders keep working; Gemini CLI itself stopped serving free sign-ins on
    # 2026-06-18. Pinned to the free-tier model, Gemini 4 Hydrogen (Captain's
    # call, 2026-11-29); the boot model refresh moves it to the newest
    # Hydrogen generation `agy models` lists. See agy_cli.py.
    "gemini": {
        "label":       "Gemini 4 Hydrogen (Google, free tier)",
        "model":       "gemini-4-hydrogen-high",
        "display":     "Gemini 4 Hydrogen",
        "kind":        "subprocess",
        "executables": ["agy", "agy.exe"],
        "install_hint": "Install the Antigravity CLI (type `install gemini` here), then `gemini login` "
                        "with a personal Google account. Free tier.",
    },
    # xAI Grok Build CLI on a SuperGrok / X Premium+ subscription. "model" is
    # filled at boot by the model refresh from `grok models` (the account's own
    # list); empty means "let the CLI use its own default".
    "grok": {
        "label":       "Grok (SuperGrok Subscription, latest)",
        "model":       "",
        "kind":        "subprocess",
        "executables": ["grok", "grok.exe"],
        "install_hint": "Install Grok Build from https://x.ai/cli   (then run `grok login`)",
    },
    # OpenRouter's free router: one OpenAI-style endpoint that picks a free
    # model able to call tools. Free, and always read-only here. Auto uses it
    # after Gemini and before the local model. Logic in openrouter_free.py
    # (shared with LCARS).
    "openrouter": {
        "label":       "OpenRouter Free (cloud backup, read-only)",
        "model":       "openrouter/free",
        "kind":        "openrouter",
        "install_hint": "Free, no card: sign in at https://openrouter.ai then create a key at "
                        "https://openrouter.ai/settings/keys and add a line OPENROUTER_API_KEY=<key> "
                        "to the .env file in your DATA folder (picked up without a restart). Free "
                        "endpoints may log or train on what they are sent.",
    },
    "ollama": {
        "label":       "Qwen2.5-Coder 7B (Local, Free)",
        "model":       "qwen2.5-coder:7b",  # ~4.7GB q4_K_M — fits fully in 8GB VRAM with room for context
        "kind":        "http",
        "executables": ["ollama", "ollama.exe"],
        "url":         "http://localhost:11434/api/chat",
        "install_hint": "Install Ollama from https://ollama.com, then: `ollama pull qwen2.5-coder:7b`",
    },
    "ollama-small": {
        # Companion to "ollama" — small 3B model that leaves room for the local
        # voice stack (faster-whisper ~1.5GB + F5-TTS ~3-4GB) on an 8GB GPU.
        # Qwen2.5 has better instruction-following than llama3.2 at the same
        # size class and is the chosen voice default.
        "label":       "Qwen2.5 3B (Local — voice-friendly)",
        "model":       "qwen2.5:3b",         # ~1.9GB q4_K_M, supports tool calling
        "kind":        "http",
        "executables": ["ollama", "ollama.exe"],
        "url":         "http://localhost:11434/api/chat",
        "install_hint": "ollama pull qwen2.5:3b",
    },
}


# ── Reasoning effort ──────────────────────────────────────────────────────
# Supported levels come from model_capabilities, with local Codex catalog metadata.
ACTIVE_EFFORT = ""            # "" = let each CLI use its own default
_effort_override = threading.local()   # per-request / per-pane override

# -- Response-style dial (per-window length + technical depth) ----------------
# Two independent 0-4 sliders the user sets in each chat window's header:
#   length : 0 = one-liner  ... 2 = balanced (default) ... 4 = exhaustive
#   depth  : 0 = plain English ... 2 = balanced (default) ... 4 = full spec
# Level 2 is the neutral default and injects NOTHING, so a window left alone
# behaves exactly as before. Set per-request on the worker thread (like
# _effort_override) and read by _load_soul, which appends a style directive.
_style_override = threading.local()

_LENGTH_DIRECTIVES = {
    0: "Answer in one or two sentences. Give only the essential result - no preamble, "
       "no elaboration, no lists. If the honest answer truly needs more room, give the "
       "one-line headline and offer to expand.",
    1: "Keep the answer short - a single tight paragraph. State the answer and only the "
       "one or two things that matter most.",
    3: "Give a thorough answer. Walk through the reasoning, cover the relevant edge cases, "
       "and explain the 'why', not just the 'what'.",
    4: "Give a comprehensive, exhaustive answer. Cover the full picture: reasoning, "
       "alternatives, edge cases, caveats, and concrete examples. Do not omit anything the "
       "user might need.",
}
_DEPTH_DIRECTIVES = {
    0: "Explain in plain, basic English for a non-technical reader. Avoid jargon entirely; "
       "if a technical term is unavoidable, define it in everyday words. Prefer analogies "
       "over specifications.",
    1: "Keep it mostly non-technical. Minimize jargon and briefly define any term you must "
       "use. Favor clear explanation over precise terminology.",
    3: "Write for a technical reader. Use precise terminology, name the relevant components, "
       "functions, and files, and do not water down the details.",
    4: "Write at full technical-specification depth. Be maximally precise: exact names, file "
       "paths, line numbers, values, commands, and code. Assume deep expertise and omit no "
       "technical detail.",
}


def _normalize_style_level(value):
    """Coerce a client style level to an int 0-4, or None when absent/invalid.
    A neutral '2' is treated as None so the balanced default injects nothing."""
    if value is None or value == "":
        return None
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    n = max(0, min(4, n))
    return None if n == 2 else n


def _current_style():
    """(length, depth) response-style levels for THIS request thread, each an int
    0-4 or None (None = balanced default, no directive)."""
    return (getattr(_style_override, "length", None),
            getattr(_style_override, "depth", None))


def _style_directive(length, depth) -> str:
    """System-prompt block for the per-window response-style dial. Empty string
    when both dials sit at the balanced default (so behavior is unchanged)."""
    parts = []
    if length in _LENGTH_DIRECTIVES:
        parts.append("- **Length:** " + _LENGTH_DIRECTIVES[length])
    if depth in _DEPTH_DIRECTIVES:
        parts.append("- **Technical depth:** " + _DEPTH_DIRECTIVES[depth])
    if not parts:
        return ""
    return (
        "\n\n## RESPONSE STYLE - USER'S DIAL FOR THIS WINDOW\n"
        "The user has set the response controls for this chat window. Honor them for THIS reply:\n"
        + "\n".join(parts)
        + "\nThese dials govern presentation only. Never sacrifice correctness to satisfy them, "
        "and never drop a safety-critical warning (for example a warning that an action will "
        "cost money or is destructive) just to meet a brevity setting."
    )


def _current_effort() -> str:
    """Effort level for THIS request: the thread-local override when a pane sent
    one, else the globally selected level. An override of "" is honored as an
    explicit 'auto' - only an unset (None) override falls through to global."""
    lvl = getattr(_effort_override, "level", None)
    return ACTIVE_EFFORT if lvl is None else lvl


def _provider_effort_levels(provider_id: str) -> list:
    model = PROVIDERS.get(provider_id, {}).get("model", "")
    return _model_effort_levels(provider_id, model, _CODEX_CATALOG)


def _effective_provider_effort() -> str:
    return effective_effort(_current_effort(), _provider_effort_levels(_current_provider_id()))


def _claude_effort_args() -> list:
    """Pass the selected model's supported effort to Claude Code."""
    lvl = _effective_provider_effort()
    return ["--effort", lvl] if lvl else []


def _codex_effort_args() -> list:
    """Pass Max and Ultra through when the selected Codex model supports them."""
    lvl = _effective_provider_effort()
    return ["-c", f"model_reasoning_effort={lvl}"] if lvl else []


def _provider_supports_effort(provider_id: str) -> bool:
    return len(_provider_effort_levels(provider_id)) > 1


def _normalize_effort(value):
    """Coerce a client-supplied effort value to a valid id ('' = auto).
    Returns None when the value is not a recognized level."""
    if value is None:
        return None
    v = str(value).strip().lower()
    if v in ("auto", "default", "none"):
        return ""
    return v if v in EFFORT_IDS else None



def _is_claude_desktop_stub(path: str) -> bool:
    """True if `path` is the Claude DESKTOP app launcher rather than the Claude
    Code CLI. Claude Desktop installs a small 'claude.exe' Squirrel launcher
    under AppData\\Local\\AnthropicClaude and adds that directory to PATH. If the
    bridge ever spawns it instead of the real CLI, the desktop GUI pops open on
    every message AND its Electron/Node runtime emits the harmless-but-noisy
    DEP0169 url.parse deprecation warning. We must never resolve to it."""
    if not path:
        return False
    return "anthropicclaude" in str(path).replace("/", "\\").lower()


def _provider_executable(provider_id: str) -> str:
    """Locate the provider's executable on disk. Returns '' if not found.
    Checks: shutil.which → known install dirs → `cmd /c where`.
    The bridge often runs from pythonw.exe with a stripped PATH that doesn't
    include user-local bins, so the fallbacks are critical.
    Rejects the Claude Desktop launcher at every step (see
    _is_claude_desktop_stub) so a side-by-side Claude Desktop install can never
    hijack the 'claude' command."""
    import shutil
    p = PROVIDERS.get(provider_id, {})
    executables = p.get("executables", [])
    if not executables:
        return ""

    def _ok(path: str) -> bool:
        return bool(path) and not _is_claude_desktop_stub(path)

    # 1. PATH lookup (skip the Claude Desktop stub if it shadows the CLI)
    for exe in executables:
        found = shutil.which(exe)
        if _ok(found):
            return found

    # 2. Known install dirs (try every executable name with every dir).
    #    AnthropicClaude is deliberately NOT listed — it is the desktop app.
    home = Path.home()
    base_name = executables[0]
    install_dirs = [
        home / ".local" / "bin",
        home / "AppData" / "Local" / "Microsoft" / "WinGet" / "Links",
        home / "AppData" / "Roaming" / "npm",
        Path(r"C:\Program Files\nodejs"),
        Path(r"C:\Program Files (x86)\nodejs"),
    ]
    # Ollama installs outside the dirs above — its silent installer drops the
    # binary in a per-user Programs dir (Windows), inside the .app bundle
    # (macOS), or a Homebrew/usr bin. A fresh auto-install would otherwise be
    # invisible to this process until PATH refreshes on next login.
    if base_name == "ollama":
        install_dirs += [
            home / "AppData" / "Local" / "Programs" / "Ollama",
            Path(r"C:\Program Files\Ollama"),
            Path("/Applications/Ollama.app/Contents/Resources"),
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
            Path("/usr/bin"),
        ]
    # Grok Build's official installers drop the binary in $GROK_HOME/bin
    # (default ~/.grok/bin) and add it to the USER PATH, which this already-
    # running process does not see until DATA restarts.
    if base_name == "grok":
        install_dirs.insert(0, _grok_home() / "bin")
    # Antigravity's installer drops agy.exe in %LOCALAPPDATA%\agy\bin
    # (~/.local/bin on macOS/Linux) and adds it to the USER PATH, which this
    # already-running process does not see until DATA restarts.
    if base_name == "agy":
        install_dirs[:0] = _agy.install_dirs(home)
    for d in install_dirs:
        if not d.exists(): continue
        for suffix in (".exe", ".cmd", ".bat", ""):
            candidate = d / (base_name + suffix)
            if candidate.is_file() and _ok(str(candidate)):
                return str(candidate)

    # 3. Last-ditch: ask cmd.exe (which always has the full system+user PATH)
    try:
        r = subprocess.run(
            ["cmd", "/c", "where", base_name],
            capture_output=True, text=True, timeout=4,
        )
        for line in r.stdout.splitlines():
            path = line.strip()
            if path and Path(path).is_file() and _ok(path):
                return path
    except Exception:
        pass
    return ""


def _provider_available(provider_id: str) -> bool:
    p = PROVIDERS.get(provider_id, {})
    kind = p.get("kind")
    if kind == "subprocess":
        return bool(_provider_executable(provider_id))
    if kind == "api":
        return all(os.environ.get(k) for k in p.get("env_required", []))
    if kind == "http":
        # Ollama: just check the executable exists (we won't ping the daemon every page load)
        return bool(_provider_executable(provider_id))
    if kind == "openrouter":
        return bool(_openrouter_key())
    return False


# ── CLI authentication probe ──────────────────────────────────────────────
# _provider_available() only proves an executable exists on disk. It does NOT
# prove the CLI is signed in — an installed-but-logged-out Claude Code CLI looks
# "available" yet cannot answer a single prompt. On a fresh retail box that gap
# strands the buyer on a dead brain. The helpers below add the missing signal:
# is the CLI actually authenticated?
#
# Design (flagged for security review — Worf):
#   • We deliberately do NOT run a model prompt to test auth. That is slow, may
#     bill against a subscription, and on a misconfigured box could resolve to
#     the Claude DESKTOP launcher and pop a GUI. Instead we inspect the OAuth
#     credential files each CLI writes at `/login` time. These are tiny, bounded,
#     GUI-free, and cost nothing.
#   • No stable non-interactive `claude whoami` flag exists across CLI versions,
#     so file inspection is the most portable signal available today. Revisit if
#     a CLI adds one.
#   • ANY ambiguity — missing file, parse error, empty/expired token with no
#     refresh path, unexpected structure — resolves to NOT authenticated. That is
#     the SAFE default: it keeps the Ollama fallback active and shows the sign-in
#     CTA rather than trusting a CLI that may be unable to answer.
#   • Results are cached per executable path (60s TTL) so startup and page loads
#     never re-probe the filesystem repeatedly.
_auth_probe_cache: dict = {}   # {exe_path: (timestamp, bool, cred_mtime)}
_AUTH_PROBE_TTL = 60.0
# One lock guards BOTH the auth-probe cache and the active-provider state writes
# below. The bridge is a ThreadingHTTPServer, so `/providers`, `/chat`, the Ollama
# auto-connect thread, and startup can all touch these concurrently. The two
# critical sections never nest, so a single lock cannot deadlock.
_provider_lock = threading.Lock()

# Credential file each CLI family writes at /login. Used both as the auth signal
# source and as a cache-freshness key: when the buyer runs `claude /login`, this
# file's mtime changes and busts the cached probe result immediately, so the
# sign-in CTA clears promptly instead of lingering for up to the TTL.
def _grok_home() -> Path:
    """Grok Build's config dir: $GROK_HOME, else ~/.grok."""
    return Path(os.environ.get("GROK_HOME") or (Path.home() / ".grok"))


import agy_cli as _agy   # noqa: E402  (Antigravity CLI logic for the Gemini brain)

# Antigravity keeps its Google sign-in in the OS keyring (Windows Credential
# Manager, macOS Keychain, Secret Service), so there is no credential file to
# read. DATA records the last PROVEN state instead: a successful `agy models`
# listing or chat turn means signed in; "Authentication required" means not.
# The file holds only {signed_in, checked, source}: no token, no account.
_AGY_SESSION_FILE = PROJECT_DIR / "agy_session.json"

_CLI_CRED_FILES = {
    "claude-cli": Path.home() / ".claude" / ".credentials.json",
    "codex":      Path.home() / ".codex" / "auth.json",
    "gemini":     _AGY_SESSION_FILE,
    "grok":       _grok_home() / "auth.json",
}


def _cli_cred_mtime(provider_id: str) -> float:
    """mtime of the provider's credential file, or 0.0 if absent. Used to bust
    the auth-probe cache the moment a buyer logs in or out."""
    if provider_id.startswith("claude-cli"):
        key = "claude-cli"
    elif provider_id.startswith("codex"):
        key = "codex"
    else:
        key = provider_id
    cred = _CLI_CRED_FILES.get(key)
    try:
        return cred.stat().st_mtime if cred and cred.is_file() else 0.0
    except Exception:
        return 0.0


def _claude_cli_authenticated() -> bool:
    """True if the Claude Code CLI is signed in. Checks the OAuth token the CLI
    writes on /login. Linux/Windows keep it in ~/.claude/.credentials.json; macOS
    stores it in the login Keychain instead, so we fall back to a non-interactive
    `security` lookup there. A present accessToken OR refreshToken counts as
    authenticated — an expired accessToken is auto-refreshed by the CLI on next
    use, so the presence of either means the CLI can still answer."""
    home = Path.home()
    cred = home / ".claude" / ".credentials.json"
    try:
        if cred.is_file():
            data = json.loads(cred.read_text(encoding="utf-8", errors="replace"))
            oauth = data.get("claudeAiOauth") or {}
            if oauth.get("accessToken") or oauth.get("refreshToken"):
                return True
    except Exception:
        pass
    # macOS: token lives in the Keychain, not on disk. Check only that the item
    # EXISTS (omit -w) — reading the secret value with -w can trip a Keychain
    # authorization dialog on a buyer machine because the DATA bridge is not on
    # the item's ACL; existence returns exit 0 without touching the secret and so
    # never prompts. A hard timeout still guards against any hang, and the timeout
    # (or a non-zero exit) trips the safe "not authenticated" default.
    if sys.platform == "darwin":
        try:
            r = subprocess.run(
                ["security", "find-generic-password",
                 "-s", "Claude Code-credentials"],
                capture_output=True, text=True, timeout=5,
            )
            if r.returncode == 0:
                return True
        except Exception:
            pass
    return False


def _codex_cli_authenticated() -> bool:
    """True if the Codex CLI is signed in. Codex writes ~/.codex/auth.json with
    either OAuth `tokens` (ChatGPT subscription) or an OPENAI_API_KEY."""
    try:
        cred = Path.home() / ".codex" / "auth.json"
        if cred.is_file():
            data = json.loads(cred.read_text(encoding="utf-8", errors="replace"))
            tokens = data.get("tokens") or {}
            if tokens.get("access_token") or tokens.get("id_token") or data.get("OPENAI_API_KEY"):
                return True
    except Exception:
        pass
    return False


def _agy_session_state() -> dict:
    """{signed_in, checked, source} from the last proven Antigravity check,
    or {} when DATA has never checked on this machine."""
    try:
        data = json.loads(_AGY_SESSION_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and "signed_in" in data else {}
    except (OSError, ValueError):
        return {}


_agy_session_lock = threading.Lock()


def _agy_record_session(signed_in: bool, source: str) -> None:
    """Persist a proven sign-in state. Rewrites the file only when the state
    flips or the last write is over an hour old, so busy chats do not touch
    the disk every turn. A rewrite changes the file mtime, which busts the
    cached auth probe (see _CLI_CRED_FILES). The probe, a turn and the login
    watcher can all record at once, so writes are serialised and each uses
    its own temp file (a shared one can fail os.replace on Windows)."""
    with _agy_session_lock:
        prev = _agy_session_state()
        now = int(time.time())
        if prev.get("signed_in") == bool(signed_in) and now - int(prev.get("checked") or 0) < 3600:
            return
        tmp = _AGY_SESSION_FILE.with_name(
            f"{_AGY_SESSION_FILE.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp.write_text(json.dumps({"signed_in": bool(signed_in), "checked": now,
                                       "source": source}), encoding="utf-8")
            os.replace(tmp, _AGY_SESSION_FILE)
        except OSError as e:
            log.warning(f"[AGY] could not record sign-in state: {e}")
            try:
                tmp.unlink()
            except OSError:
                pass
    if prev.get("signed_in") != bool(signed_in):
        log.info(f"[AGY] sign-in state -> {'signed in' if signed_in else 'signed out'} ({source})")


def _agy_child_env() -> dict:
    return _agy.child_env()


def _agy_probe_and_record(source: str = "models"):
    """Run the free `agy models` listing, record what it proves, and keep the
    listed models for the Hydrogen pick. Returns True/False, or None when the
    answer is unknown (offline, timeout)."""
    exe = _provider_executable("gemini")
    if not exe:
        return None
    slugs, signed_in, err = _agy.list_models(exe, env=_agy_child_env())
    if signed_in is not None:
        _agy_record_session(signed_in, source)
    if slugs:
        _MODEL_REFRESH.set("gemini", {"models": slugs, "checked": int(time.time())})
        _apply_gemini_models(slugs)
        _refresh_connector_models()
        _MODEL_REFRESH.save()
    elif err:
        log.info(f"[AGY] models check: {err[:160]}")
    return signed_in


_agy_probe_lock = threading.Lock()
_agy_probe_last = 0.0


def _agy_probe_async() -> None:
    """Start a background `agy models` check, at most one every two minutes.
    Used when DATA has no recorded state yet, so a page load never waits on
    a subprocess."""
    global _agy_probe_last
    if time.time() - _agy_probe_last < 120 or not _agy_probe_lock.acquire(blocking=False):
        return
    _agy_probe_last = time.time()

    def _run():
        try:
            _agy_probe_and_record("startup")
        except Exception as e:
            log.warning(f"[AGY] background sign-in check failed: {e}")
        finally:
            _agy_probe_lock.release()
    threading.Thread(target=_run, daemon=True, name="agy-probe").start()


def _gemini_cli_authenticated() -> bool:
    """True if the Antigravity CLI (DATA's Gemini brain) is signed in, from
    the last proven state (see _AGY_SESSION_FILE). A saved setting that moves
    agy onto API-key billing reads as NOT signed in, on purpose: DATA runs
    Gemini on the free Google sign-in only."""
    if _agy.settings_problem():
        return False
    state = _agy_session_state()
    if not state:
        _agy_probe_async()
        return False
    return bool(state.get("signed_in"))


_GROK_TOKEN_KEYS = ("access_token", "refresh_token", "id_token", "accesstoken", "refreshtoken")


def _json_has_session_token(obj, depth: int = 0) -> bool:
    """True when a parsed auth file holds a non-empty OAuth session token at any
    nesting level (the Grok auth.json layout is not documented, so the probe
    walks it). API-key entries deliberately do NOT count: a Grok signed in only
    with an xAI API key bills per token, which DATA's subscription-only rule
    forbids, so that state is reported as 'not signed in'."""
    if depth > 5:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k).lower().replace("-", "_")
            if key.replace("_", "") in {t.replace("_", "") for t in _GROK_TOKEN_KEYS} \
                    and isinstance(v, str) and v.strip():
                return True
            if isinstance(v, (dict, list)) and _json_has_session_token(v, depth + 1):
                return True
    elif isinstance(obj, list):
        return any(_json_has_session_token(v, depth + 1) for v in obj[:50])
    return False


# Environment variables Grok Build can bill against. Stripped from every Grok
# child process so a turn can only ever run on the subscription sign-in.
_GROK_KEY_ENV = ("XAI_API_KEY", "GROK_API_KEY")

_API_KEY_TEXT_RE = re.compile(
    r"""(?im)^\s*["']?(?:xai_|grok_)?api[_-]?key["']?\s*[:=]\s*["']?[A-Za-z0-9_\-]{8,}""")


def _json_has_api_key(obj, depth: int = 0) -> bool:
    """True when a parsed Grok file stores a non-empty API key at any level."""
    if depth > 5:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k).lower().replace("-", "").replace("_", "")
            if key.endswith("apikey") and isinstance(v, str) and v.strip():
                return True
            if isinstance(v, (dict, list)) and _json_has_api_key(v, depth + 1):
                return True
    elif isinstance(obj, list):
        return any(_json_has_api_key(v, depth + 1) for v in obj[:50])
    return False


def _grok_stored_api_key() -> bool:
    """True if Grok Build has an xAI API key saved in its own files. With one
    present Grok may answer on metered API billing even when a browser session
    also exists, so DATA treats that state as unusable."""
    home = _grok_home()
    for name in ("auth.json", "config.json", "settings.json", "config.toml", "config.yaml"):
        f = home / name
        try:
            if not f.is_file() or f.stat().st_size >= 1_000_000:
                continue
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if f.suffix == ".json":
            try:
                if _json_has_api_key(json.loads(text)):
                    return True
                continue
            except ValueError:
                pass            # not valid JSON: fall through to the text scan
        if _API_KEY_TEXT_RE.search(text):
            return True
    return False


def _grok_cli_authenticated() -> bool:
    """True if Grok Build holds a browser-login session AND no saved API key.
    Grok writes $GROK_HOME/auth.json (default ~/.grok/auth.json) on
    `grok login`. A saved API key reports 'not signed in' on purpose: DATA runs
    Grok on the SuperGrok subscription only, never on metered billing."""
    try:
        cred = _grok_home() / "auth.json"
        if cred.is_file() and cred.stat().st_size < 1_000_000:
            data = json.loads(cred.read_text(encoding="utf-8", errors="replace"))
            return _json_has_session_token(data) and not _grok_stored_api_key()
    except Exception:
        pass
    return False


def _provider_authenticated(provider_id: str) -> bool:
    """Whether a provider can ACTUALLY answer, not merely whether its executable
    exists. For subprocess CLI providers this checks sign-in state via the cheap,
    GUI-free, zero-cost probes above. For http (Ollama) / api providers, sign-in
    is not applicable, so authenticated == available. Cached per executable path
    (_AUTH_PROBE_TTL) so startup and page polls never re-probe repeatedly."""
    p = PROVIDERS.get(provider_id, {})
    kind = p.get("kind")
    if kind != "subprocess":
        return _provider_available(provider_id)
    exe = _provider_executable(provider_id)
    if not exe:
        return False
    now = time.time()
    cred_mtime = _cli_cred_mtime(provider_id)
    # Read the cache under the lock so concurrent request threads see a consistent
    # entry. Cache is fresh only if within TTL AND the credential file has not
    # changed since — a buyer's /login (or logout) rewrites that file and busts it.
    with _provider_lock:
        cached = _auth_probe_cache.get(exe)
        if cached and now - cached[0] < _AUTH_PROBE_TTL and cached[2] == cred_mtime:
            return cached[1]
    # Probe outside the lock — the filesystem/keychain check may block briefly and
    # must not stall other providers' lookups. A concurrent double-probe is
    # harmless (both compute the same answer); the last writer wins the cache slot.
    if provider_id.startswith("claude-cli"):
        ok = _claude_cli_authenticated()
    elif provider_id.startswith("codex"):
        ok = _codex_cli_authenticated()
    elif provider_id == "gemini":
        ok = _gemini_cli_authenticated()
    elif provider_id == "grok":
        ok = _grok_cli_authenticated()
    else:
        ok = True   # unknown subprocess provider — do not block on auth
    with _provider_lock:
        _auth_probe_cache[exe] = (now, ok, cred_mtime)
    return ok


def _list_providers() -> list:
    """Return a list of {id, label, model, available, authenticated, install_hint}
    for the UI. `authenticated` distinguishes a CLI that is merely installed from
    one that is actually signed in — the front-end uses it to gray out / flag a
    logged-out CLI rather than letting the buyer pick a dead brain."""
    _sync_ollama_providers()   # surface any freshly-pulled local models in the selector
    out = []
    for pid, p in list(PROVIDERS.items()):
        out.append({
            "id":            pid,
            # Duplicate of a built-in local brain (see _sync_ollama_providers).
            # Still listed so a window, standing order or saved choice that
            # uses this id keeps resolving; the pickers skip it unless it is
            # their current selection, so the model never shows up twice.
            "hidden":        bool(p.get("hidden")),
            "label":         p["label"],
            "model":         p.get("model", ""),
            # Short resolved name for the header pill (e.g. "Claude Opus 5.5"),
            # filled by the boot model refresh. "" = use the static pill text.
            "display":       p.get("display", ""),
            "kind":          p.get("kind", ""),
            "available":     _provider_available(pid),
            "authenticated": _provider_authenticated(pid),
            "install_hint":  p.get("install_hint", ""),
            # Whether this brain honors the reasoning-effort dial (Claude /
            # Codex CLIs do; Gemini and Ollama do not).
            "supports_effort": _provider_supports_effort(pid),
            "effort_levels": _provider_effort_levels(pid),
        })
    return out


def _needs_auth_payload() -> dict:
    """CTA payload for the 'a CLI is installed but not signed in, so DATA is
    running on the Ollama fallback' state. Empty dict when no CTA is warranted
    (a CLI is active, or none is installed). Reuses CONNECTOR_CATALOG.login_cmd so
    the buyer sees the exact sign-in command."""
    pid = _PENDING_CLI_AUTH
    if not pid:
        return {}
    conn = next((c for c in CONNECTOR_CATALOG
                 if pid in c.get("provider_ids", []) or c.get("id") == pid), None)
    return {
        "provider_id": pid,
        "name":        (conn or {}).get("name", pid),
        # A Grok with a saved xAI API key reads as signed out on purpose, and
        # `grok login` alone does not clear that key, so name the real fix.
        "login_cmd":   ("grok logout, then grok login"
                        if pid == "grok" and _grok_stored_api_key()
                        else (conn or {}).get("login_cmd", "")),
        "on_fallback": str(ACTIVE_PROVIDER).startswith("ollama"),
    }


# ── In-chat console + logged-out detection (see cli_console.py) ──────────────
import cli_console  # noqa: E402  (sibling module; dashboard dir is on sys.path)

_console_sessions = cli_console.SessionRegistry()


def _bust_auth_cache() -> None:
    """Forget every cached auth probe so the next /providers call re-reads the
    credential files (used right after a console login/logout finishes, and when
    a chat turn proves a CLI is logged out despite what its creds file says)."""
    with _provider_lock:
        _auth_probe_cache.clear()


def _flag_cli_logged_out(provider_id: str) -> None:
    """A chat turn just proved this CLI can't answer because it's signed out.
    Record it so the sign-in banner shows and the model switcher stops treating
    the CLI as usable."""
    global _PENDING_CLI_AUTH
    fam = cli_console.family_for_provider(provider_id)
    base = cli_console.FAMILIES.get(fam, {}).get("provider", provider_id)
    _bust_auth_cache()
    if base:
        _PENDING_CLI_AUTH = base


def _cli_logged_in(family: str):
    """Ask the CLI itself whether it is signed in (authoritative, unlike the
    credential-file probe, which can be stale or point at the wrong profile).
    Used after a console login/logout/status. Returns True/False, or falls back
    to the file probe when the CLI has no status command or the call fails."""
    pid = cli_console.FAMILIES.get(family, {}).get("provider", "")
    exe = _provider_executable(pid) if pid else ""
    _bust_auth_cache()
    if exe and family == "gemini":
        ok = _agy_probe_and_record("console")
        _bust_auth_cache()
        if ok is not None:
            return ok and not _agy.settings_problem()
    if exe and family in ("claude", "codex"):
        argv = [exe, "auth", "status", "--json"] if family == "claude" else [exe, "login", "status"]
        try:
            kw = {}
            if os.name == "nt":
                kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=20, env=cli_console.child_env(),
                               cwd=str(Path.home()), **kw)
            if family == "claude":
                try:
                    return bool(json.loads(r.stdout or "{}").get("loggedIn"))
                except ValueError:
                    pass
            else:
                return r.returncode == 0 and not cli_console.looks_logged_out("codex", r.stdout + r.stderr)
        except Exception as e:
            log.warning(f"[console] {family} status check failed: {e}")
    return _provider_authenticated(pid) if pid else None


def _emit_login_needed(send_sse, provider_id: str) -> str:
    """Replace a raw CLI auth error with sign-in instructions in the reply plus a
    structured `needs_login` SSE event (the dashboard renders it as a card with a
    Sign in button). Returns the plain-text message that was sent."""
    fam = cli_console.family_for_provider(provider_id) or "claude"
    notice = cli_console.login_notice(fam)
    _flag_cli_logged_out(provider_id)
    log.info(f"[auth] {provider_id} is logged out — sent sign-in instructions to chat")
    send_sse('token', notice["text"])
    send_sse('needs_login', json.dumps({k: v for k, v in notice.items() if k != "text"}))
    return notice["text"]


# ════════════════════════════════════════════════════════════════════════
# AI CONNECTORS — hardware detection, local-model catalog, recommendation,
# and one-click install. Powers the "AI Connectors" dashboard page: detect
# this machine's CPU/RAM/GPU, recommend a local LLM that will actually run
# on it, pull it via Ollama, and surface it in the model selector. Also
# tracks the CLI connectors (Claude / Codex / Gemini) the Captain can add.
# ════════════════════════════════════════════════════════════════════════

OLLAMA_BASE_URL = "http://localhost:11434"
OLLAMA_CHAT_URL = f"{OLLAMA_BASE_URL}/api/chat"

# Curated local-model catalog. size_gb = on-disk download (q4_K_M class);
# the fit estimator pads it ~25% for KV-cache/context headroom. Ordered
# small → large so the recommender can walk it.
OLLAMA_CATALOG = [
    {"model": "qwen2.5:0.5b",      "label": "Qwen2.5 0.5B",        "params": "0.5B", "size_gb": 0.4,  "use": "chat", "blurb": "Tiniest model — runs on almost anything. Basic chat only."},
    {"model": "llama3.2:1b",       "label": "Llama 3.2 1B",        "params": "1B",   "size_gb": 1.3,  "use": "chat", "blurb": "Very light general chat, snappy even on CPU."},
    {"model": "qwen2.5:3b",        "label": "Qwen2.5 3B",          "params": "3B",   "size_gb": 1.9,  "use": "chat", "blurb": "Voice-friendly. Good instruction-following + tool calls."},
    {"model": "llama3.2:3b",       "label": "Llama 3.2 3B",        "params": "3B",   "size_gb": 2.0,  "use": "chat", "blurb": "Solid small all-rounder from Meta."},
    {"model": "phi3.5",            "label": "Phi-3.5 Mini",        "params": "3.8B", "size_gb": 2.2,  "use": "chat", "blurb": "Microsoft — strong reasoning for its size."},
    {"model": "mistral:7b",        "label": "Mistral 7B",          "params": "7B",   "size_gb": 4.4,  "use": "chat", "blurb": "Fast, capable, hugely popular 7B."},
    {"model": "qwen2.5-coder:7b",  "label": "Qwen2.5-Coder 7B",    "params": "7B",   "size_gb": 4.7,  "use": "code", "blurb": "Best small coding model. Fits an 8GB GPU."},
    {"model": "llama3.1:8b",       "label": "Llama 3.1 8B",        "params": "8B",   "size_gb": 4.9,  "use": "chat", "blurb": "Excellent general 8B — Meta's small flagship."},
    {"model": "gemma2:9b",         "label": "Gemma 2 9B",          "params": "9B",   "size_gb": 5.4,  "use": "chat", "blurb": "Google — very strong mid-size model."},
    {"model": "qwen2.5:14b",       "label": "Qwen2.5 14B",         "params": "14B",  "size_gb": 9.0,  "use": "chat", "blurb": "Big quality jump. Wants 12GB+ of VRAM."},
    {"model": "qwen2.5-coder:14b", "label": "Qwen2.5-Coder 14B",   "params": "14B",  "size_gb": 9.0,  "use": "code", "blurb": "Strong coding model. 12GB+ VRAM."},
    {"model": "qwen2.5:32b",       "label": "Qwen2.5 32B",         "params": "32B",  "size_gb": 20.0, "use": "chat", "blurb": "Near-frontier local quality. Needs 24GB VRAM."},
    {"model": "llama3.3:70b",      "label": "Llama 3.3 70B",       "params": "70B",  "size_gb": 43.0, "use": "chat", "blurb": "Top-tier local. Workstation / multi-GPU only."},
]

# CLI connectors the Captain can browse + add. Each maps to a PROVIDERS id.
CONNECTOR_CATALOG = [
    {"id": "claude-cli", "name": "Claude Code (Anthropic)", "models": "Latest Opus | Sonnet | Haiku | Fable",
     "install_cmd": "", "install_url": "https://docs.claude.com/en/docs/claude-code",
     "login_cmd": "claude  (then /login)",
     "blurb": "Latest Claude aliases through Claude Code. Availability and usage credits depend on your plan.",
     "provider_ids": ["claude-cli", "claude-cli-opus-5", "claude-cli-opus-48",
                      "claude-cli-sonnet", "claude-cli-haiku", "claude-cli-fable"]},
    {"id": "codex", "name": "Codex (OpenAI)", "models": f"GPT-6 Astra | {_CODEX_SOL_LABEL} | GPT-6 Luna",
     "install_cmd": "npm i -g @openai/codex", "install_url": "https://github.com/openai/codex",
     "login_cmd": "codex login",
     "blurb": "GPT-6 models through your ChatGPT subscription.",
     "provider_ids": ["codex", "codex-sol", "codex-luna", "codex-mini"]},
    {"id": "gemini", "name": "Antigravity CLI (Google Gemini)", "models": "Gemini 4 Hydrogen (free tier)",
     # Google's official installer script, per OS. The exact string is the
     # only Antigravity command /llm/install will run.
     "install_cmd": _agy.install_shell_cmd(), "install_url": _agy.DOCS_URL,
     "login_cmd": "gemini login",
     "blurb": "Google's Gemini 4 Hydrogen through the Antigravity CLI. Free with a personal "
              "Google account; DATA never uses a paid Gemini API key or AI credits.",
     "provider_ids": ["gemini"]},
    {"id": "grok", "name": "Grok Build (xAI)", "models": "Latest Grok (list loads after sign-in)",
     # Not an npm package: xAI's official installer script, per OS. The exact
     # string is the only Grok command /llm/install will run.
     "install_cmd": cli_console.grok_install_shell_cmd(),
     "install_url": "https://github.com/xai-org/grok-build",
     "login_cmd": "grok login",
     "blurb": "xAI's Grok models through Grok Build. Needs a SuperGrok or X Premium+ "
              "subscription; DATA never uses a paid xAI API key.",
     "provider_ids": ["grok"]},
]

# Cache of `ollama list` output so page polls don't fork the CLI constantly.
_ollama_models_cache = {"ts": 0.0, "names": []}
_hw_cache = {"ts": 0.0, "data": None}


def _ollama_installed_models(force: bool = False) -> list:
    """Names of locally-pulled Ollama models (e.g. 'qwen2.5:3b'). Cached 20s.
    Returns [] if Ollama isn't installed or the daemon can't be reached."""
    now = time.time()
    if not force and now - _ollama_models_cache["ts"] < 20.0:
        return _ollama_models_cache["names"]
    names: list = []
    exe = _provider_executable("ollama")
    if exe:
        try:
            out = subprocess.run([exe, "list"], capture_output=True, text=True, timeout=8)
            for line in out.stdout.splitlines()[1:]:   # skip header row
                parts = line.split()
                if parts:
                    names.append(parts[0])             # NAME column (e.g. qwen2.5:3b)
        except Exception as e:
            log.warning(f"[connectors] `ollama list` failed: {e}")
    _ollama_models_cache.update({"ts": now, "names": names})
    return names


def _sync_ollama_providers() -> None:
    """Register every locally-pulled Ollama model as an 'ollama:<model>'
    provider so it appears in the model selector and is dispatchable. Idempotent."""
    for name in _ollama_installed_models():
        pid = f"ollama:{name}"
        # Skip embedding-only models — they cannot answer a chat turn.
        if "embed" in name.lower():
            continue
        # When a built-in brain already represents this exact model, the
        # ollama:<model> id is still registered (so a pane or standing order
        # saved with it keeps working) but hidden from the selector, so the
        # model never shows up twice. The boot model refresh can re-point a
        # built-in at a model that was previously listed on its own.
        dup = any(p.get("model") == name for k, p in list(PROVIDERS.items())
                  if not k.startswith("ollama:"))
        if pid in PROVIDERS:
            PROVIDERS[pid]["hidden"] = dup
            continue
        PROVIDERS[pid] = {
            "label":        f"{name} (Local)",
            "model":        name,
            "kind":         "http",
            "executables":  ["ollama", "ollama.exe"],
            "url":          OLLAMA_CHAT_URL,
            "install_hint": f"ollama pull {name}",
            "hidden":       dup,
        }


def _gpu_name() -> str:
    """Best-effort NVIDIA GPU model name via nvidia-smi. '' if unavailable."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=2,
        )
        if out.returncode == 0:
            return out.stdout.strip().splitlines()[0].strip()
    except Exception:
        pass
    return ""


def _detect_hardware(force: bool = False) -> dict:
    """Snapshot this machine's compute resources for LLM sizing. Cached 15s."""
    import platform
    now = time.time()
    if not force and _hw_cache["data"] and now - _hw_cache["ts"] < 15.0:
        return _hw_cache["data"]
    hw = {
        "os":               platform.system(),
        "os_release":       platform.release(),
        "arch":             platform.machine(),
        "cpu":              platform.processor() or platform.machine() or "Unknown CPU",
        "cpu_cores":        None,
        "cpu_threads":      None,
        "ram_total_gb":     0.0,
        "ram_available_gb": 0.0,
        "has_gpu":          False,
        "gpu_name":         "",
        "vram_total_gb":    0.0,
        "ollama_installed": bool(_provider_executable("ollama")),
    }
    if psutil:
        try:
            hw["cpu_cores"]   = psutil.cpu_count(logical=False)
            hw["cpu_threads"] = psutil.cpu_count(logical=True)
            vm = psutil.virtual_memory()
            hw["ram_total_gb"]     = round(vm.total / 1e9, 1)
            hw["ram_available_gb"] = round(vm.available / 1e9, 1)
        except Exception:
            pass
    try:
        g = _gpu_stats()
        if g.get("mem_total_mb"):
            hw["has_gpu"]       = True
            hw["vram_total_gb"] = round(g["mem_total_mb"] / 1024, 1)
            hw["gpu_name"]      = _gpu_name() or "NVIDIA GPU"
    except Exception:
        pass
    _hw_cache.update({"ts": now, "data": hw})
    return hw


def _model_fit(m: dict, hw: dict) -> str:
    """Classify whether a catalog model will run on this hardware.
    Returns one of: 'fits' (comfortable on GPU), 'tight' (fits GPU, low headroom),
    'cpu' (no/insufficient GPU but RAM can carry it — slower), 'wont-fit'."""
    need = m["size_gb"] * 1.25     # weights + KV-cache/context headroom
    vram = hw.get("vram_total_gb", 0.0)
    ram  = hw.get("ram_total_gb", 0.0)
    if hw.get("has_gpu") and need <= vram * 0.92:
        return "fits"
    if hw.get("has_gpu") and need <= vram:
        return "tight"
    if need <= ram * 0.6:
        return "cpu"
    return "wont-fit"


def _recommend_model(hw: dict) -> dict | None:
    """Pick the largest catalog model that runs well on this machine.
    Prefers a comfortable GPU fit; falls back to tight/CPU if nothing fits cleanly."""
    # Reasoning-first models (DeepSeek-R1) think at length before every reply
    # and vision-only ones lack tool calls, so neither is the default pick for
    # an everyday chat brain. They stay installable from the list.
    general = [m for m in OLLAMA_CATALOG if m.get("use", "chat") in ("chat", "code")]
    for tier in (("fits",), ("tight", "cpu")):
        candidates = [m for m in general if _model_fit(m, hw) in tier]
        if candidates:
            return max(candidates, key=lambda m: m["size_gb"])
    return None


def _llm_catalog_payload() -> dict:
    """Full payload for the AI Connectors page: hardware + per-model fit/install
    state + connector status + recommendation."""
    hw        = _detect_hardware()
    installed = set(_ollama_installed_models())
    _sync_ollama_providers()   # keep selector + page in lockstep
    rec       = _recommend_model(hw)
    models = []
    for m in OLLAMA_CATALOG:
        is_inst = m["model"] in installed
        # Prefer the visible built-in id when a built-in brain runs this model.
        pid = next((k for k in ("ollama", "ollama-small")
                    if PROVIDERS.get(k, {}).get("model") == m["model"]), f"ollama:{m['model']}")
        models.append({
            **m,
            "fit":          _model_fit(m, hw),
            "installed":    is_inst,
            "recommended":  bool(rec and m["model"] == rec["model"]),
            "provider_id":  pid,
        })
    connectors = []
    checked = _MODEL_REFRESH.get("last_run", 0)
    for c in CONNECTOR_CATALOG:
        available = any(_provider_available(pid) for pid in c["provider_ids"])
        connectors.append({**c, "available": available, "checked": checked})
    return {
        "hardware":        hw,
        "models":          models,
        "connectors":      connectors,
        "recommendation":  (rec["model"] if rec else None),
        "ollama_installed": hw["ollama_installed"],
        "model_refresh":   _model_refresh_summary(),
    }


# ════════════════════════════════════════════════════════════════════════
# BOOT-TIME MODEL REFRESH: keep every brain pointed at the newest model its
# provider offers (logic + sources in model_refresh.py). Runs in two passes:
#   local    at startup, before the active brain is restored: Codex catalog
#            file, remembered Claude versions, installed Ollama models, the
#            cached/bundled download list, the last Grok model list. Fast,
#            no network.
#   network  right after, on a background thread: the published download list
#            from GitHub and `grok models`. Never blocks startup.
# Re-run on demand with POST /models/refresh. Costs nothing: every source is
# a local file, a free download, or a model *listing* (no generation).
# ════════════════════════════════════════════════════════════════════════

import model_refresh as _mrefresh   # noqa: E402

_MODEL_REFRESH = _mrefresh.RefreshState(PROJECT_DIR / "model_refresh_state.json")
_MODEL_CATALOG_CACHE = PROJECT_DIR / "model_catalog_cache.json"
_model_refresh_lock = threading.Lock()

# Built-in Claude brains that send a tier alias, and how to label them once the
# real model behind the alias is known.
_CLAUDE_ALIAS_BRAINS = {
    "claude-cli":        ("opus",   "Subscription, latest"),
    "claude-cli-sonnet": ("sonnet", "Subscription, fast"),
    "claude-cli-haiku":  ("haiku",  "Subscription, fastest"),
    "claude-cli-fable":  ("fable",  "Subscription, latest"),
}
_CODEX_TIER_BRAINS = (
    ("codex",      "astra", "Codex (ChatGPT Subscription)"),
    ("codex-sol",  "sol",   "Codex (Workhorse)"),
    ("codex-luna", "luna",  "Codex (Fast)"),
    ("codex-mini", "luna",  "Codex (Fast, legacy id)"),
)


def _apply_claude_labels() -> None:
    for pid, (alias, tag) in _CLAUDE_ALIAS_BRAINS.items():
        p = PROVIDERS.get(pid)
        if not p or p.get("model") != alias:
            continue
        pretty = _mrefresh.claude_pretty(_MODEL_REFRESH.claude_model(alias))
        if pretty:
            p["label"] = f"Claude {pretty} ({tag})"
            p["display"] = f"Claude {pretty}"


def _note_claude_model(resolved: str) -> None:
    """Called from the Claude stream's init event with the real model id."""
    try:
        alias = PROVIDERS.get(_current_provider_id(), {}).get("model", "")
        if _MODEL_REFRESH.note_claude(alias, resolved):
            _apply_claude_labels()
            _refresh_connector_models()
            _MODEL_REFRESH.save()
            log.info(f"[models] Claude '{alias}' now resolves to {resolved}")
    except Exception as e:
        log.debug(f"[models] could not record Claude model: {e}")


def _apply_codex_refresh(changes: list) -> None:
    global _CODEX_CATALOG
    cat = read_codex_catalog()
    if not cat:
        return   # Codex absent or never signed in: keep the compiled-in tiers
    _CODEX_CATALOG = cat   # also feeds the per-model effort levels
    tiers = _mrefresh.codex_tiers(cat)
    for pid, tier, suffix in _CODEX_TIER_BRAINS:
        slug, p = tiers.get(tier), PROVIDERS.get(pid)
        if not slug or not p:
            continue
        if p.get("model") != slug:
            changes.append(f"{pid}: {p.get('model') or '(none)'} -> {slug}")
            p["model"] = slug
        p["label"] = f"{_mrefresh.codex_label(slug)} {suffix}"
        p["display"] = f"Codex {_mrefresh.codex_label(slug)}"


def _ollama_installed_sizes() -> dict:
    """{installed model: size GB}. Ollama's HTTP API gives exact sizes; when the
    daemon is not up, fall back to `ollama list` names with catalog sizes."""
    sizes: dict = {}
    try:
        with urllib.request.urlopen(f"{OLLAMA_BASE_URL}/api/tags", timeout=2) as r:
            data = json.loads(r.read(2_000_000).decode("utf-8"))
        for m in data.get("models", []) or []:
            name = m.get("name") or m.get("model")
            if name:
                sizes[name] = round((m.get("size") or 0) / 1e9, 1)
    except Exception:
        pass
    if not sizes:
        known = {m["model"]: m["size_gb"] for m in OLLAMA_CATALOG}
        for name in _ollama_installed_models():
            sizes[name] = known.get(name, 0.0)
    return sizes


def _apply_ollama_refresh(changes: list) -> None:
    if not _provider_executable("ollama"):
        return
    sizes = _ollama_installed_sizes()
    if not sizes:
        return
    hw = _detect_hardware()
    limit = hw.get("vram_total_gb", 0.0) if hw.get("has_gpu") else hw.get("ram_total_gb", 0.0) * 0.6
    picks = _mrefresh.pick_local_defaults(
        sizes, OLLAMA_CATALOG, limit,
        PROVIDERS["ollama"]["model"], PROVIDERS["ollama-small"]["model"])
    labels = {m["model"]: m["label"] for m in OLLAMA_CATALOG}
    for pid, tag in (("ollama", "Local, Free"), ("ollama-small", "Local, voice-friendly")):
        name = picks.get(pid)
        if not name:
            continue
        p = PROVIDERS[pid]
        changes.append(f"{pid}: {p['model']} (not downloaded) -> {name}")
        p["model"] = name
        p["label"] = f"{labels.get(name, name)} ({tag})"
        p["install_hint"] = f"ollama pull {name}"
    if any(picks.values()):
        _sync_ollama_providers()   # re-hide any ollama:<model> that is now a duplicate


def _apply_catalog(cat: dict, source: str, changes: list) -> None:
    if not cat:
        return
    before = {m["model"] for m in OLLAMA_CATALOG}
    OLLAMA_CATALOG[:] = cat["models"]   # in place: other references stay valid
    added = [m["model"] for m in cat["models"] if m["model"] not in before]
    if added and before:
        changes.append(f"download list: +{', '.join(added[:6])}" + (" ..." if len(added) > 6 else ""))
    _MODEL_REFRESH.set("catalog", {"source": source, "updated": cat["updated"],
                                   "count": len(cat["models"])})


def _apply_grok_models(ids: list, default: str) -> None:
    p = PROVIDERS.get("grok")
    if not p:
        return
    newest = _mrefresh.newest_grok(ids) or default
    if newest and p.get("model") != newest:
        p["model"] = newest
    if newest:
        p["label"] = f"{_mrefresh.grok_label(newest)} (SuperGrok Subscription, latest)"
        p["display"] = _mrefresh.grok_label(newest)


def _apply_gemini_models(slugs: list) -> None:
    """Point the Gemini brain at the newest Hydrogen generation the account
    lists. Hydrogen only, never Neon/Carbon/Orchestrator (free tier only)."""
    p = PROVIDERS.get("gemini")
    if not p:
        return
    pick = _agy.pick_hydrogen(slugs) or _agy.DEFAULT_MODEL
    p["model"] = pick
    p["label"] = f"{_agy.label(pick)} (Google, free tier)"
    p["display"] = _agy.label(pick)


def _refresh_connector_models() -> None:
    """Rebuild the 'models' line on each AI Connectors card from live data."""
    for c in CONNECTOR_CATALOG:
        if c["id"] == "claude-cli":
            names = [_mrefresh.claude_pretty(_MODEL_REFRESH.claude_model(a)) or f"Latest {a.capitalize()}"
                     for a in _mrefresh.CLAUDE_ALIASES]
            c["models"] = " | ".join(names)
        elif c["id"] == "codex":
            seen, parts = set(), []
            for pid, _tier, _suffix in _CODEX_TIER_BRAINS:
                label = _mrefresh.codex_label(PROVIDERS.get(pid, {}).get("model", ""))
                if label and label not in seen:
                    seen.add(label); parts.append(label)
            c["models"] = " | ".join(parts)
        elif c["id"] == "grok":
            g = _MODEL_REFRESH.get("grok", {}) or {}
            ids = g.get("models") or []
            newest = PROVIDERS.get("grok", {}).get("model", "")
            if newest:
                extra = f" (+{len(ids) - 1} more)" if len(ids) > 1 else ""
                c["models"] = f"{_mrefresh.grok_label(newest)}{extra}"
            else:
                c["models"] = "Latest Grok (list loads after sign-in)"
        elif c["id"] == "gemini":
            c["models"] = f"{_agy.label(PROVIDERS.get('gemini', {}).get('model', ''))} (free tier)"


def _model_refresh_summary() -> dict:
    s = _MODEL_REFRESH.snapshot()
    return {"last_run": s.get("last_run", 0), "last_network_run": s.get("last_network_run", 0),
            "changes": s.get("changes", [])[-12:], "catalog": s.get("catalog", {}),
            "errors": s.get("errors", {}),
            "brains": {pid: PROVIDERS[pid].get("model", "") for pid in
                       ("claude-cli", "codex", "codex-sol", "codex-luna", "gemini", "grok",
                        "ollama", "ollama-small") if pid in PROVIDERS}}


def _refresh_gemini_slot(network: bool, errors: dict) -> str:
    """Gemini (Antigravity) part of a refresh pass. The free model listing
    doubles as the sign-in check, because agy keeps its session in the OS
    keyring. Updates `errors` in place; returns a change line or ''."""
    gm = _MODEL_REFRESH.get("gemini", {}) or {}
    exe = _provider_executable("gemini") if network else ""
    if exe:
        slugs, signed_in, err = _agy.list_models(exe, env=_agy_child_env())
        if signed_in is not None:
            _agy_record_session(signed_in, "models")
        if slugs:
            gm = {"models": slugs, "checked": int(time.time())}
            _MODEL_REFRESH.set("gemini", gm)
            errors.pop("gemini", None)
        else:
            errors["gemini"] = err
    before = PROVIDERS.get("gemini", {}).get("model", "")
    _apply_gemini_models(gm.get("models") or [])
    after = PROVIDERS.get("gemini", {}).get("model", "")
    return f"gemini: {before} -> {after}" if after != before else ""


def _run_model_refresh(network: bool) -> dict:
    """One refresh pass (see the block comment above). Never raises."""
    if not _model_refresh_lock.acquire(blocking=False):
        return _model_refresh_summary()   # a pass is already running
    changes: list = []
    errors: dict = dict(_MODEL_REFRESH.get("errors", {}) or {})
    try:
        # Download list first: the Ollama re-point prefers models it knows.
        bundled = _mrefresh.read_catalog_file(_mrefresh.BUNDLED_CATALOG)
        cached = _mrefresh.read_catalog_file(_MODEL_CATALOG_CACHE)
        remote = None
        if network:
            remote, err = _mrefresh.fetch_remote_catalog()
            if remote:
                errors.pop("catalog", None)
                try:
                    tmp = _MODEL_CATALOG_CACHE.with_suffix(".json.tmp")
                    tmp.write_text(json.dumps({"schema": _mrefresh.CATALOG_SCHEMA, **remote}),
                                   encoding="utf-8")
                    os.replace(tmp, _MODEL_CATALOG_CACHE)
                except OSError:
                    pass
            else:
                errors["catalog"] = err   # offline or not published yet: fine
        cat, source = _mrefresh.choose_catalog(remote, cached, bundled)
        _apply_catalog(cat, source, changes)

        for step in (_apply_codex_refresh, _apply_ollama_refresh):
            try:
                step(changes)
            except Exception as e:
                errors[step.__name__] = str(e)[:200]
                log.warning(f"[models] {step.__name__} failed: {e}")
        _apply_claude_labels()

        g = _MODEL_REFRESH.get("grok", {}) or {}
        if network and _brain_usable("grok"):
            ids, default, err = _mrefresh.list_grok_models(
                _provider_executable("grok"), env=_grok_child_env())
            if ids:
                g = {"models": ids, "default": default, "checked": int(time.time())}
                _MODEL_REFRESH.set("grok", g)
                errors.pop("grok", None)
            else:
                errors["grok"] = err
        before = PROVIDERS.get("grok", {}).get("model", "")
        _apply_grok_models(g.get("models") or [], g.get("default", ""))
        after = PROVIDERS.get("grok", {}).get("model", "")
        if after and after != before:
            changes.append(f"grok: {before or '(CLI default)'} -> {after}")

        gemini_change = _refresh_gemini_slot(network, errors)
        if gemini_change:
            changes.append(gemini_change)

        _refresh_connector_models()
        now = int(time.time())
        _MODEL_REFRESH.set("last_run", now)
        if network:
            _MODEL_REFRESH.set("last_network_run", now)
        # The brain table resets to its compiled-in defaults on every launch,
        # so the same re-point would be logged at every boot. Only record a
        # change the history does not already hold.
        hist = _MODEL_REFRESH.get("changes", []) or []
        seen = {h.split("  ", 1)[-1] for h in hist}
        changes = [c for c in changes if c not in seen]
        if changes:
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
            hist = hist + [f"{stamp}  {c}" for c in changes]
            _MODEL_REFRESH.set("changes", hist[-40:])
            log.info(f"[models] refresh ({'network' if network else 'local'}): " + "; ".join(changes))
        _MODEL_REFRESH.set("errors", errors)
        _MODEL_REFRESH.save()
    except Exception as e:
        log.warning(f"[models] refresh failed: {e}")
    finally:
        _model_refresh_lock.release()
    return _model_refresh_summary()


def _start_model_refresh_thread() -> None:
    threading.Thread(target=_run_model_refresh, args=(True,), daemon=True,
                     name="model-refresh").start()


# The download list ships as model_catalog.json; load it at import so even the
# first page load (before the boot refresh) shows the current list.
_boot_catalog = _mrefresh.read_catalog_file(_mrefresh.BUNDLED_CATALOG)
if _boot_catalog:
    OLLAMA_CATALOG[:] = _boot_catalog["models"]


# ── Install jobs ─────────────────────────────────────────────────────────
# Background pulls (Ollama models) and connector installs (npm). Each job is
# polled by the frontend via /llm/install_status?job=<id>.
_install_jobs: dict = {}
_install_lock = threading.Lock()


def _ollama_pull_job(job_id: str, model: str) -> None:
    """Stream `ollama pull` progress via the Ollama HTTP API into the job record."""
    url = f"{OLLAMA_BASE_URL}/api/pull"
    body = json.dumps({"name": model, "stream": True}).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3600) as resp:
            for raw in resp:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                status = ev.get("status", "")
                completed = ev.get("completed")
                total = ev.get("total")
                pct = None
                if completed and total:
                    pct = round(completed / total * 100, 1)
                with _install_lock:
                    j = _install_jobs.get(job_id)
                    if j:
                        j["status_text"] = status
                        if pct is not None:
                            j["pct"] = pct
                if ev.get("error"):
                    raise RuntimeError(ev["error"])
        with _install_lock:
            j = _install_jobs.get(job_id)
            if j:
                j["state"] = "done"; j["pct"] = 100.0; j["status_text"] = "complete"
        _ollama_installed_models(force=True)   # refresh cache so it shows up immediately
        _sync_ollama_providers()
        log.info(f"[connectors] pulled local model {model}")
    except Exception as e:
        log.warning(f"[connectors] pull {model} failed: {e}")
        with _install_lock:
            j = _install_jobs.get(job_id)
            if j:
                j["state"] = "error"; j["error"] = str(e)


def _cli_install_job(job_id: str, cmd: str) -> None:
    """Run a connector install shell command (e.g. npm i -g ...) and capture output."""
    try:
        proc = subprocess.run(
            cmd, shell=True, capture_output=True, text=True, timeout=900,
        )
        ok = proc.returncode == 0
        tail = (proc.stdout + "\n" + proc.stderr).strip()[-800:]
        with _install_lock:
            j = _install_jobs.get(job_id)
            if j:
                j["state"]       = "done" if ok else "error"
                j["status_text"] = "complete" if ok else f"exit {proc.returncode}"
                j["pct"]         = 100.0 if ok else j.get("pct", 0)
                j["log"]         = tail
                if not ok:
                    j["error"] = tail or f"exit code {proc.returncode}"
        log.info(f"[connectors] cli install `{cmd}` rc={proc.returncode}")
    except Exception as e:
        log.warning(f"[connectors] cli install `{cmd}` failed: {e}")
        with _install_lock:
            j = _install_jobs.get(job_id)
            if j:
                j["state"] = "error"; j["error"] = str(e)


# ── Ollama auto-install (OS-branched) + auto-connect ─────────────────────
# A fresh buyer with no CLI provider selected can click a local model on the
# AI Connectors page. If the Ollama runtime itself is not yet on the machine
# we install it here (per-OS), wait for its daemon, pull the model, and — when
# no working brain is currently active — set it as the active provider so chat
# works with zero manual setup. This is what makes a cold install work out of
# the box.

PROVIDER_STATE_FILE = PROJECT_DIR / "provider_state.json"   # persists the active brain
MAIL_PROVIDER_FILE  = PROJECT_DIR / "mail_provider.txt"     # persists the email-cockpit brain

# True once the buyer EXPLICITLY picks a provider via POST /provider. An explicit
# choice is sticky: CLI-first selection and the Ollama auto-connect never override
# it. An auto-selected provider (this flag False) is overridable — it upgrades to
# an authenticated CLI the moment one appears.
PROVIDER_EXPLICIT = False

# Fixed CLI preference order — authenticated Claude (Opus) wins, then Codex, then
# Gemini, then Grok. Order is explicit; never rely on dict ordering.
_CLI_PRIORITY = ["claude-cli", "codex", "gemini", "grok"]

# When a CLI is installed but NOT signed in and we fall back to Ollama, this holds
# the highest-priority such provider id so the UI can show a "sign in" CTA. "" =
# no pending auth (either a CLI is active, or no CLI is installed at all).
_PENDING_CLI_AUTH = ""


def _write_provider_state_unlocked() -> None:
    """Persist ACTIVE_PROVIDER + the explicit-choice flag atomically. Writes to a
    sibling temp file then os.replace()s it into place, so a crash mid-write can
    never leave a truncated/corrupt provider_state.json (os.replace is atomic on
    both Windows and POSIX). Caller MUST hold _provider_lock — this is the lock-free
    core shared by _save_active_provider and _set_active to avoid re-entrant lock
    acquisition (threading.Lock is non-reentrant)."""
    try:
        tmp = PROVIDER_STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps({"active_provider": ACTIVE_PROVIDER,
                        "explicit": PROVIDER_EXPLICIT,
                        "active_effort": ACTIVE_EFFORT}, indent=2), encoding="utf-8")
        os.replace(tmp, PROVIDER_STATE_FILE)
    except Exception as e:
        log.warning(f"[provider] could not persist active provider: {e}")


def _save_active_provider() -> None:
    """Persist ACTIVE_PROVIDER + the explicit-choice flag so both survive a
    bridge restart. Thread-safe wrapper around the atomic write."""
    with _provider_lock:
        _write_provider_state_unlocked()


def _set_active(pid: str, explicit: bool = False) -> None:
    """Set the active brain and persist it. explicit=True marks it a sticky buyer
    choice; explicit=False marks it an auto-managed (overridable) selection. The
    global mutation and the persist happen under one lock hold so a concurrent
    POST /provider and the Ollama auto-connect thread cannot interleave and leave
    the file disagreeing with the in-memory active brain."""
    global ACTIVE_PROVIDER, PROVIDER_EXPLICIT
    with _provider_lock:
        ACTIVE_PROVIDER = pid
        PROVIDER_EXPLICIT = explicit
        _write_provider_state_unlocked()


def _best_ollama_provider() -> str:
    """The best available Ollama provider id whose model is ACTUALLY pulled, or ""
    if none. Prefers the curated built-in ids, then any dynamically-registered
    pulled model. Returns "" when Ollama is absent or no model is downloaded — so
    selection never activates a hollow Ollama brain (e.g. offline install)."""
    _sync_ollama_providers()
    if not _provider_executable("ollama"):
        return ""
    pulled = set(_ollama_installed_models())
    if not pulled:
        return ""
    for pid in ("ollama", "ollama-small"):
        p = PROVIDERS.get(pid)
        if p and p.get("model") in pulled:
            return pid
    for pid, p in PROVIDERS.items():
        if pid.startswith("ollama:") and p.get("model") in pulled:
            return pid
    return ""


def _brain_usable(pid: str) -> bool:
    """A brain is usable only if it is available AND (for CLIs) authenticated.
    This is the auth-aware replacement for bare `_provider_available` wherever the
    question is 'can this brain actually answer right now?'"""
    return _provider_available(pid) and _provider_authenticated(pid)


def _select_default_brain() -> None:
    """CLI-first brain selection for a fresh / auto-managed install. Priority:
      1. A still-usable EXPLICIT buyer choice — never override.
      2. The highest-priority CLI that is present AND authenticated (Claude/Opus
         first, then Codex, then Gemini).
      3. If a CLI is present but unauthenticated → the Ollama fallback (if a model
         is pulled), and record that a sign-in CTA is needed.
      4. Else Ollama if a model is pulled.
      5. Else keep the compiled-in default (buyer gets install/auth guidance).
    Only auto-managed selections are persisted as overridable; an explicit choice
    stays sticky. Never spawns a model; the auth probe is cheap + cached."""
    global _PENDING_CLI_AUTH
    _PENDING_CLI_AUTH = ""

    # 1. Respect a still-usable explicit buyer choice.
    if PROVIDER_EXPLICIT and ACTIVE_PROVIDER in PROVIDERS and _brain_usable(ACTIVE_PROVIDER):
        log.info(f"[provider] keeping explicit buyer choice: {ACTIVE_PROVIDER}")
        return

    # 2. Highest-priority authenticated CLI; remember the first logged-out one.
    first_unauth = ""
    for pid in _CLI_PRIORITY:
        if _provider_available(pid):
            if _provider_authenticated(pid):
                _set_active(pid)
                log.info(f"[provider] CLI-first selection → {pid} (authenticated)")
                return
            if not first_unauth:
                first_unauth = pid

    # 3./4. No authenticated CLI — prefer the Ollama fallback.
    _PENDING_CLI_AUTH = first_unauth   # "" if no CLI installed at all
    ollama = _best_ollama_provider()
    if ollama:
        _set_active(ollama)
        log.info(f"[provider] no authenticated CLI — fallback → {ollama}"
                 + (f" (sign-in needed for {first_unauth})" if first_unauth else ""))
        return

    # 5. Nothing usable — keep the compiled-in default; UI surfaces guidance.
    log.info(f"[provider] no usable brain — keeping default {ACTIVE_PROVIDER}"
             + (f"; sign-in needed for {first_unauth}" if first_unauth else ""))


def _load_active_provider() -> None:
    """At startup: restore the persisted brain + explicit flag, then run CLI-first
    selection. The compiled-in `claude-cli` default is no longer trusted blindly —
    on a no-auth box selection falls back to Ollama and flags the sign-in CTA."""
    global ACTIVE_PROVIDER, PROVIDER_EXPLICIT, ACTIVE_EFFORT
    _sync_ollama_providers()   # make ollama:<model> ids resolvable before checks
    try:
        if PROVIDER_STATE_FILE.exists():
            st = json.loads(PROVIDER_STATE_FILE.read_text(encoding="utf-8"))
            saved = st.get("active_provider", "")
            _eff  = _normalize_effort(st.get("active_effort", ""))
            if _eff is not None:
                ACTIVE_EFFORT = _eff
                if _eff:
                    log.info(f"[provider] restored reasoning effort from disk: {_eff}")
            PROVIDER_EXPLICIT = bool(st.get("explicit", False))   # legacy files → False
            if saved in PROVIDERS and _provider_available(saved):
                ACTIVE_PROVIDER = saved
                log.info(f"[provider] restored active provider from disk: {saved}"
                         + (" (explicit)" if PROVIDER_EXPLICIT else ""))
            else:
                # Persisted choice is gone → it is no longer a sticky preference.
                PROVIDER_EXPLICIT = False
                if saved:
                    log.info(f"[provider] persisted provider '{saved}' unavailable — reselecting")
    except Exception as e:
        log.warning(f"[provider] could not read persisted provider: {e}")
        PROVIDER_EXPLICIT = False
    _select_default_brain()


def _save_mail_provider() -> None:
    """Persist the email-cockpit brain choice (one line; empty = cloud default)."""
    try:
        MAIL_PROVIDER_FILE.write_text(MAIL_PROVIDER or "", encoding="utf-8")
    except Exception as e:
        log.warning(f"[mail] could not persist mail provider: {e}")


def _load_mail_provider() -> None:
    """At startup: restore the persisted mail brain if it is still a known,
    available provider. A missing/unavailable choice silently falls back to the
    cloud default ("") so email AI never breaks on a machine that lost Ollama."""
    global MAIL_PROVIDER
    try:
        if MAIL_PROVIDER_FILE.exists():
            saved = MAIL_PROVIDER_FILE.read_text(encoding="utf-8").strip()
            if saved and saved in PROVIDERS and _provider_available(saved):
                MAIL_PROVIDER = saved
                log.info(f"[mail] restored mail provider: {saved}")
            elif saved:
                log.info(f"[mail] persisted mail provider '{saved}' unavailable — using cloud default")
    except Exception as e:
        log.warning(f"[mail] could not read mail provider: {e}")


def _set_job(job_id: str, **fields) -> None:
    with _install_lock:
        j = _install_jobs.get(job_id)
        if j:
            j.update(fields)


def _install_ollama_binary(job_id: str) -> bool:
    """Install the Ollama runtime for the current OS. Streams coarse progress
    into the job record. Returns True if the `ollama` executable is present
    afterward. Idempotent — a machine that already has Ollama returns True fast."""
    import platform, shutil
    if _provider_executable("ollama"):
        return True
    system = platform.system()
    _set_job(job_id, status_text="installing the Ollama runtime…")
    try:
        if system == "Windows":
            ok = False
            if shutil.which("winget"):
                r = subprocess.run(
                    ["winget", "install", "--id", "Ollama.Ollama", "--silent",
                     "--accept-package-agreements", "--accept-source-agreements",
                     "--disable-interactivity"],
                    capture_output=True, text=True, timeout=1800,
                )
                blob = (r.stdout + r.stderr).lower()
                ok = r.returncode == 0 or "already installed" in blob
            if not ok and not _provider_executable("ollama"):
                _set_job(job_id, status_text="downloading OllamaSetup.exe…")
                dst = Path(tempfile.gettempdir()) / "OllamaSetup.exe"
                urllib.request.urlretrieve("https://ollama.com/download/OllamaSetup.exe", str(dst))
                r = subprocess.run([str(dst), "/VERYSILENT", "/NORESTART"],
                                   capture_output=True, text=True, timeout=1800)
        elif system == "Darwin":
            if shutil.which("brew"):
                r = subprocess.run(["brew", "install", "ollama"],
                                   capture_output=True, text=True, timeout=1800)
            else:
                _set_job(job_id, status_text="downloading Ollama for macOS…")
                dst = Path(tempfile.gettempdir()) / "Ollama-darwin.zip"
                urllib.request.urlretrieve("https://ollama.com/download/Ollama-darwin.zip", str(dst))
                subprocess.run(["ditto", "-x", "-k", str(dst), "/Applications"],
                               capture_output=True, text=True, timeout=600)
        else:  # Linux / other — official install script
            _set_job(job_id, status_text="running the Ollama install script…")
            subprocess.run("curl -fsSL https://ollama.com/install.sh | sh",
                           shell=True, capture_output=True, text=True, timeout=1800)
    except Exception as e:
        log.warning(f"[connectors] Ollama runtime install failed: {e}")
        _set_job(job_id, status_text=f"runtime install error: {e}")
        return False
    return bool(_provider_executable("ollama"))


def _ollama_daemon_up() -> bool:
    """True if the Ollama HTTP API answers (root returns 'Ollama is running')."""
    try:
        with urllib.request.urlopen(OLLAMA_BASE_URL, timeout=2) as r:
            return r.status < 500
    except urllib.error.HTTPError:
        return True   # server answered (even a 404) — it is up
    except Exception:
        return False


def _ensure_ollama_daemon(timeout: float = 45.0) -> bool:
    """Make sure the Ollama daemon is reachable, launching `ollama serve` if not.
    On Windows/Linux the installer usually starts it; on brew macOS it may not."""
    if _ollama_daemon_up():
        return True
    exe = _provider_executable("ollama")
    if exe:
        try:
            subprocess.Popen(
                [exe, "serve"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception as e:
            log.warning(f"[connectors] could not start `ollama serve`: {e}")
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _ollama_daemon_up():
            return True
        time.sleep(1.5)
    return _ollama_daemon_up()


def _ollama_provision_job(job_id: str, model: str, connect: bool) -> None:
    """Full cold-start chain: install runtime → start daemon → pull model →
    (optionally) activate it as the live brain. Runs in its own thread."""
    global ACTIVE_PROVIDER
    # 1. Runtime
    if not _install_ollama_binary(job_id):
        _set_job(job_id, state="error",
                 error="Could not install the Ollama runtime automatically. "
                       "Install it from https://ollama.com and try again.")
        return
    # 2. Daemon
    _set_job(job_id, status_text="starting the Ollama service…")
    if not _ensure_ollama_daemon():
        _set_job(job_id, state="error",
                 error="Ollama installed but its service did not come up. "
                       "Start Ollama, then retry.")
        return
    # 3. Pull (blocks until complete; sets state=done on success)
    _ollama_pull_job(job_id, model)
    with _install_lock:
        done_ok = _install_jobs.get(job_id, {}).get("state") == "done"
    if not done_ok:
        return
    # 4. Auto-connect. Always connect on an explicit request. Otherwise take over
    #    only when there is no *usable* brain — i.e. the active provider is
    #    unavailable OR it is a CLI that is not authenticated. An installed-but-
    #    logged-out CLI no longer blocks Ollama from taking over (the old
    #    `_provider_available` check wrongly counted it as a working brain). A
    #    still-usable explicit buyer choice is preserved (its brain is usable, so
    #    the gate stays shut unless the buyer explicitly asked to connect).
    should = connect or (not _brain_usable(ACTIVE_PROVIDER))
    if should:
        _sync_ollama_providers()
        pid = f"ollama:{model}"
        if pid not in PROVIDERS:
            # Fall back to a built-in provider that already maps this model.
            pid = next((k for k, v in PROVIDERS.items() if v.get("model") == model), pid)
        if pid in PROVIDERS and _provider_available(pid):
            # An explicit connect request is a sticky buyer choice; an automatic
            # cold-start takeover is overridable (upgrades to a CLI once signed in).
            _set_active(pid, explicit=bool(connect))
            _set_job(job_id, activated=pid, status_text="complete — connected")
            log.info(f"[connectors] auto-connected active provider → {pid}"
                     + (" (explicit)" if connect else " (auto fallback)"))


def _start_install_job(kind: str, target: str, connect: bool = False) -> dict:
    """Kick off an install (kind='ollama' model pull, or 'cli' connector command).
    For 'ollama', the runtime is installed automatically if missing and the model
    is connected as the active brain when no working provider is selected.
    Returns the new job record."""
    import uuid
    job_id = uuid.uuid4().hex[:12]
    job = {"id": job_id, "kind": kind, "target": target, "state": "running",
           "pct": 0.0, "status_text": "starting", "error": "", "log": ""}
    with _install_lock:
        _install_jobs[job_id] = job
    if kind == "ollama":
        threading.Thread(target=_ollama_provision_job,
                         args=(job_id, target, connect), daemon=True).start()
    elif kind == "cli":
        threading.Thread(target=_cli_install_job, args=(job_id, target), daemon=True).start()
    else:
        job["state"] = "error"; job["error"] = f"unknown install kind '{kind}'"
    return job


# ════════════════════════════════════════════════════════════════════════
# UPGRADES REGISTRY — the unified "Upgrades" store + install registry.
# ────────────────────────────────────────────────────────────────────────
# One page, every kind of add-on: local models & CLI providers (folded in from
# the AI-connectors machinery above), Claude/Hermes SKILLS, MCP TOOLS, PYTHON
# packages, offline KNOWLEDGE packs (for RAG / grounding), and FEATURE unlocks
# (behaviour flags injected into the system prompt).
#
# The registry file `installed_upgrades.json` is the source of truth for what
# the buyer has turned on. Installing anything writes to it; the dashboard then
# "picks it up and uses it going forward":
#   • skills    → cloned into the live skills dir → auto-discovered next request
#   • mcp       → registered via `claude mcp add` → available to the CLI brain
#   • pip       → installed into the runtime → import-able by tools/skills
#   • knowledge → downloaded into knowledge/<id>/ → surfaced to Data for RAG
#   • feature   → flag flipped → injected into the system prompt every request
# ════════════════════════════════════════════════════════════════════════

UPGRADES_STATE_FILE = PROJECT_DIR / "installed_upgrades.json"
KNOWLEDGE_DIR       = PROJECT_DIR / "knowledge"

# Curated starter catalog. Every entry is data-driven so the Captain can extend
# it without touching dispatch code. `kind` selects the installer branch below.
UPGRADES_CATALOG = [
    # ── FEATURE UNLOCKS (pure local flags — instant, no download) ──────────
    {"id": "deep_reasoning", "kind": "feature", "name": "Deep Reasoning Mode",
     "blurb": "Data always thinks a problem through step by step before answering. Slower, sharper.",
     "prompt": "FEATURE UNLOCK — Deep Reasoning: For any non-trivial question, reason through the problem "
               "step by step before giving your answer. Do not jump to the first answer that comes to mind.",
     "default_on": False},
    {"id": "proactive_memory", "kind": "feature", "name": "Proactive Memory",
     "blurb": "Data saves durable facts to persistent memory on his own, without being asked.",
     "prompt": "FEATURE UNLOCK — Proactive Memory: When the Captain shares a durable fact about themselves, "
               "their projects, or their preferences, save it to persistent memory immediately without being asked.",
     "default_on": False},
    {"id": "auto_cite", "kind": "feature", "name": "Auto-Cite Sources",
     "blurb": "When Data states a fact pulled from the web, he appends the source URL.",
     "prompt": "FEATURE UNLOCK — Auto-Cite: When you state a factual claim drawn from a web source, include "
               "the bare source URL so the Captain can verify it.",
     "default_on": False},
    {"id": "concise_mode", "kind": "feature", "name": "Concise Mode",
     "blurb": "Terse, minimal-word answers. Good for power users who want signal only.",
     "prompt": "FEATURE UNLOCK — Concise Mode: Prefer terse, minimal-word answers. Lead with the answer, "
               "cut preamble, and only expand when the Captain asks.",
     "default_on": False},

    # ── PYTHON PACKAGES (expand what tools/skills can do) ──────────────────
    {"id": "pip-sentence-transformers", "kind": "pip", "name": "Local Embeddings (sentence-transformers)",
     "blurb": "On-device text embeddings — the engine behind offline RAG over your knowledge packs.",
     "package": "sentence-transformers", "size": "~90 MB"},
    {"id": "pip-faiss", "kind": "pip", "name": "Vector Search (faiss-cpu)",
     "blurb": "Fast local similarity search over embeddings. Pairs with the embeddings package for RAG.",
     "package": "faiss-cpu", "size": "~15 MB"},
    {"id": "pip-ddg", "kind": "pip", "name": "Web Search Library (ddgs)",
     "blurb": "Lightweight DuckDuckGo search Data can call from a skill — no API key.",
     "package": "ddgs", "size": "~1 MB"},
    {"id": "pip-ytdlp", "kind": "pip", "name": "Media Downloader (yt-dlp)",
     "blurb": "Download and extract audio/video from YouTube and 1000+ sites for transcription.",
     "package": "yt-dlp", "size": "~5 MB"},

    # ── MCP TOOLS (registered with the Claude CLI brain) ───────────────────
    {"id": "mcp-filesystem", "kind": "mcp", "name": "Filesystem MCP",
     "blurb": "Sandboxed file read/write tools for the CLI brain, scoped to your Documents folder.",
     "mcp_name": "filesystem",
     "mcp_args": ["npx", "-y", "@modelcontextprotocol/server-filesystem", str(Path.home() / "Documents")]},
    {"id": "mcp-fetch", "kind": "mcp", "name": "Web Fetch MCP",
     "blurb": "Lets the CLI brain fetch and read a URL's contents directly as a tool.",
     "mcp_name": "fetch",
     "mcp_args": ["npx", "-y", "@modelcontextprotocol/server-fetch"]},
    {"id": "mcp-sqlite", "kind": "mcp", "name": "SQLite MCP",
     "blurb": "Query a local SQLite database through natural language via the CLI brain.",
     "mcp_name": "sqlite",
     "mcp_args": ["npx", "-y", "@modelcontextprotocol/server-sqlite"]},

    # ── SKILLS (cloned into the live Claude-skills dir, auto-discovered) ────
    {"id": "skill-canvas-design", "kind": "skill", "name": "Canvas Design skill",
     "blurb": "Adds poster / art / static-design generation to Data's toolset.",
     "repo": "https://github.com/anthropics/skills", "subdir": "canvas-design",
     "target": "canvas-design"},

    # ── KNOWLEDGE PACKS (offline corpora for grounding / RAG) ──────────────
    {"id": "kb-starter", "kind": "knowledge", "name": "Starter Knowledge Pack",
     "blurb": "Seeds a local knowledge/ folder Data reads from offline. Drop your own .md files in to expand it.",
     "size": "seed"},
]

_UPGRADE_KINDS_LOCAL = {"feature"}   # kinds that install instantly with no job


def _load_upgrades_state() -> dict:
    """Read the install registry. Returns a dict with per-kind sub-dicts."""
    base = {"skills": {}, "mcp": {}, "pip": {}, "knowledge": {}, "features": {}}
    try:
        if UPGRADES_STATE_FILE.exists():
            data = json.loads(UPGRADES_STATE_FILE.read_text(encoding="utf-8"))
            for k in base:
                if isinstance(data.get(k), dict):
                    base[k] = data[k]
    except Exception as e:
        log.warning(f"[upgrades] could not read registry: {e}")
    return base


def _save_upgrades_state(state: dict) -> None:
    try:
        UPGRADES_STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except Exception as e:
        log.warning(f"[upgrades] could not write registry: {e}")


def _upgrade_entry(uid: str) -> dict | None:
    return next((e for e in UPGRADES_CATALOG if e["id"] == uid), None)


# Which registry sub-dict a kind records into.
_KIND_BUCKET = {"skill": "skills", "mcp": "mcp", "pip": "pip",
                "knowledge": "knowledge", "feature": "features"}


def _upgrade_installed(entry: dict, state: dict | None = None) -> bool:
    """Is this catalog entry currently installed / enabled?"""
    state = state or _load_upgrades_state()
    bucket = _KIND_BUCKET.get(entry["kind"])
    if entry["kind"] == "feature":
        # A feature is "installed" (available) once flipped on; default reflects seed.
        return bool(state["features"].get(entry["id"], entry.get("default_on", False)))
    return entry["id"] in (state.get(bucket, {}) or {})


def _register_upgrade(entry: dict, extra: dict | None = None) -> None:
    """Record a successful install in the registry so the dashboard picks it up."""
    state = _load_upgrades_state()
    bucket = _KIND_BUCKET[entry["kind"]]
    rec = {"name": entry["name"], "installed_at": time.time()}
    if extra:
        rec.update(extra)
    state[bucket][entry["id"]] = rec
    _save_upgrades_state(state)


def _set_feature(uid: str, on: bool) -> bool:
    """Flip a feature flag. Returns the new state. Instant — no install job."""
    entry = _upgrade_entry(uid)
    if not entry or entry["kind"] != "feature":
        return False
    state = _load_upgrades_state()
    state["features"][uid] = bool(on)
    _save_upgrades_state(state)
    log.info(f"[upgrades] feature {uid} → {'on' if on else 'off'}")
    return bool(on)


def _active_feature_prompts() -> str:
    """Concatenated prompt fragments for every enabled feature flag. Injected
    into the system prompt so enabled features change Data's behaviour."""
    state = _load_upgrades_state()
    frags = []
    for e in UPGRADES_CATALOG:
        if e["kind"] != "feature":
            continue
        on = state["features"].get(e["id"], e.get("default_on", False))
        if on and e.get("prompt"):
            frags.append(f"- {e['prompt']}")
    if not frags:
        return ""
    return "## Feature Unlocks (installed from the Upgrades page)\n" + "\n".join(frags)


def _installed_knowledge_block() -> str:
    """List installed knowledge packs so Data knows he can read them offline."""
    state = _load_upgrades_state()
    packs = state.get("knowledge", {})
    if not packs:
        return ""
    lines = []
    for uid, rec in packs.items():
        p = rec.get("path") or str(KNOWLEDGE_DIR / uid)
        lines.append(f"- {rec.get('name', uid)} — read/grep files under `{p}`")
    return ("## Offline Knowledge Packs (installed from the Upgrades page)\n"
            "You have local knowledge corpora on disk. When a question matches one, "
            "read or grep these folders for grounding before answering:\n" + "\n".join(lines))


# ── Install dispatch ─────────────────────────────────────────────────────
def _upgrade_install_job(job_id: str, entry: dict) -> None:
    """Run the real install for a catalog entry, then register it. Branches on
    kind. Progress/errors flow through the shared _install_jobs record."""
    kind = entry["kind"]
    try:
        def _mark(pct, txt):
            with _install_lock:
                j = _install_jobs.get(job_id)
                if j:
                    j["pct"] = pct; j["status_text"] = txt

        if kind == "pip":
            _mark(10, f"pip install {entry['package']}…")
            proc = subprocess.run([sys.executable, "-m", "pip", "install", "--upgrade", entry["package"]],
                                  capture_output=True, text=True, timeout=1200)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout).strip()[-600:])
            _register_upgrade(entry, {"package": entry["package"]})

        elif kind == "mcp":
            _mark(20, "claude mcp add…")
            claude = _provider_executable("claude") or "claude"
            cmd = [claude, "mcp", "add", entry["mcp_name"], "--"] + entry["mcp_args"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout).strip()[-600:] or "mcp add failed")
            _register_upgrade(entry, {"mcp_name": entry["mcp_name"]})

        elif kind == "skill":
            _mark(20, "cloning skill…")
            CLAUDE_SKILLS_DIR.mkdir(parents=True, exist_ok=True)
            dest = CLAUDE_SKILLS_DIR / entry["target"]
            if not dest.exists():
                import tempfile, shutil
                tmp = Path(tempfile.mkdtemp(prefix="upg_"))
                try:
                    proc = subprocess.run(["git", "clone", "--depth", "1", entry["repo"], str(tmp / "repo")],
                                          capture_output=True, text=True, timeout=600)
                    if proc.returncode != 0:
                        raise RuntimeError((proc.stderr or proc.stdout).strip()[-600:] or "git clone failed")
                    repo_root = (tmp / "repo").resolve()
                    src = (repo_root / entry.get("subdir", "")).resolve()
                    # Bound subdir inside the clone (no ../ escape).
                    if repo_root != src and repo_root not in src.parents:
                        raise RuntimeError("skill subdir escapes the cloned repo")
                    if not (src / "SKILL.md").exists():
                        raise RuntimeError(f"SKILL.md not found in {entry.get('subdir','')}")
                    shutil.copytree(src, dest)
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
            _register_upgrade(entry, {"path": str(dest)})

        elif kind == "knowledge":
            _mark(20, "preparing knowledge pack…")
            dest = KNOWLEDGE_DIR / entry["id"]
            dest.mkdir(parents=True, exist_ok=True)
            url = entry.get("url")
            if url:
                _mark(40, "downloading…")
                # Derive a safe filename: basename of the URL path only, stripped
                # to a safe charset so it cannot traverse out of dest.
                raw = os.path.basename(urllib.parse.urlsplit(url).path)
                fname = re.sub(r"[^A-Za-z0-9._-]", "_", raw).lstrip(".") or "pack.md"
                out = (dest / fname).resolve()
                if dest.resolve() not in out.parents:
                    raise RuntimeError("knowledge filename escapes the pack folder")
                req = urllib.request.Request(url, headers={"User-Agent": "DATA-upgrades"})
                with urllib.request.urlopen(req, timeout=300) as r:
                    out.write_bytes(r.read())
            if not any(dest.iterdir()):
                (dest / "README.md").write_text(
                    f"# {entry['name']}\n\nDrop `.md` / `.txt` reference files in this folder. "
                    f"Data reads them offline for grounding.\n", encoding="utf-8")
            _register_upgrade(entry, {"path": str(dest)})

        else:
            raise RuntimeError(f"no installer for kind '{kind}'")

        with _install_lock:
            j = _install_jobs.get(job_id)
            if j:
                j["state"] = "done"; j["pct"] = 100.0; j["status_text"] = "complete"
        log.info(f"[upgrades] installed {entry['id']} ({kind})")
    except Exception as e:
        log.warning(f"[upgrades] install {entry['id']} failed: {e}")
        with _install_lock:
            j = _install_jobs.get(job_id)
            if j:
                j["state"] = "error"; j["error"] = str(e)


def _start_upgrade_install(entry: dict) -> dict:
    """Kick off a background install job for a catalog entry (non-feature kinds)."""
    import uuid
    job_id = uuid.uuid4().hex[:12]
    job = {"id": job_id, "kind": entry["kind"], "target": entry["id"],
           "state": "running", "pct": 0.0, "status_text": "starting", "error": "", "log": ""}
    with _install_lock:
        _install_jobs[job_id] = job
    threading.Thread(target=_upgrade_install_job, args=(job_id, entry), daemon=True).start()
    return job


# ════════════════════════════════════════════════════════════════════════
# INSTALL SECURITY GATE  (Worf) - screens installs before external code runs.
# ────────────────────────────────────────────────────────────────────────
# Policy (DATA_INSTALL_GATE env, default "non_bundled"):
#   "non_bundled"  gate ONLY items that are not part of the vetted DATA-core
#                  set. Bundled/curated items install straight through. This is
#                  the shipped default: buyers are protected from arbitrary
#                  external code without friction on the tools we vetted.
#   "all"          gate every non-feature install, bundled or not.
#   "off"          no gate (buyer opted out entirely).
#
# The gate is a STATIC risk scan (no LLM, safe to run headless in the install
# path). Verdict levels:
#   clear    known-safe source -> installs automatically.
#   caution  external/unknown source -> HELD until the buyer confirms.
#   block    matches a dangerous pattern -> refused outright.
# ════════════════════════════════════════════════════════════════════════

INSTALL_GATE_POLICY = os.environ.get("DATA_INSTALL_GATE", "non_bundled").strip().lower()
if INSTALL_GATE_POLICY not in ("non_bundled", "all", "off"):
    INSTALL_GATE_POLICY = "non_bundled"

# Every catalog entry compiled into this build, keyed by id. Trust is granted
# by OBJECT IDENTITY against these vetted objects (see _upgrade_is_bundled),
# never by a field the caller can assert - so a look-alike entry that reuses an
# id cannot certify itself once the catalog becomes user-extensible.
_BUILTIN_BY_ID = {e["id"]: e for e in UPGRADES_CATALOG}

# First-party git repositories: exact host github.com + a clean single-repo
# path under a trusted org (checked after urlsplit, so userinfo/host/path
# smuggling like /anthropics/@evil.com/repo cannot spoof a first-party verdict).
_GATE_TRUSTED_GIT_PATH_RE = re.compile(
    r"^/(anthropics|anthropic-ai|modelcontextprotocol)/[A-Za-z0-9._-]+(?:\.git)?/?$",
    re.IGNORECASE)
_GATE_TRUSTED_MCP_SCOPES = ("@modelcontextprotocol/",)
_GATE_TRUSTED_MCP_RUNNERS = ("npx", "uvx")
# npx/uvx flags that redirect which package is resolved or run arbitrary code.
_GATE_MCP_BAD_FLAGS = ("--registry", "--package", "-p", "-c", "-e")
_GATE_TRUSTED_PIP = frozenset({
    "sentence-transformers", "faiss-cpu", "ddgs", "yt-dlp", "faster-whisper",
    "numpy", "pandas", "pillow", "requests", "beautifulsoup4",
})
# Executable / active-content extensions a knowledge download must never write.
_GATE_BAD_EXT = re.compile(
    r"\.(py|exe|sh|ps1|bat|cmd|dll|scr|js|jse|jar|vbs|vbe|wsf|lnk|msi|com|pyc)(\?|#|$)",
    re.IGNORECASE)
# Patterns that force an outright refusal wherever they appear in a target.
_GATE_DANGER = re.compile(
    r"(?:[;&|`$\n\r]|\brm\s+-rf\b|\b(?:curl|wget)\b.*\|\s*(?:sh|bash)\b|"
    r"\bpowershell\b|\bcertutil\b|-urlcache|\bInvoke-Expression\b|\biex\b|"
    r"\beval\b|\bsource\b|python\s+-c|node\s+-e|>\s*/dev/|base64\s+-d)",
    re.IGNORECASE)


def _upgrade_is_bundled(entry: dict) -> bool:
    """True only when this entry IS a compiled-in catalog object - vetted by the
    maintainer and shipped in the product. Trust is decided by OBJECT IDENTITY
    against the compiled catalog, never by a field the entry declares about
    itself. A dict that merely reuses a builtin id, sets `bundled: true`, or
    spoofs a `target` is a different object and therefore NOT bundled, so it is
    scanned like any other external install once the catalog is user-extensible."""
    return entry is _BUILTIN_BY_ID.get(entry.get("id"))


def _install_gate_scan(entry: dict) -> dict:
    """Static risk scan of one install target. Returns {level, reasons, source}."""
    kind = entry.get("kind", "")
    reasons: list[str] = []

    def _blob(*vals) -> str:
        out = []
        for v in vals:
            if isinstance(v, (list, tuple)):
                out.append(" ".join(str(x) for x in v))
            elif v:
                out.append(str(v))
        return " ".join(out)

    if kind == "skill":
        repo = (entry.get("repo") or "").strip()
        source = repo or "(no repo)"
        if repo:
            parts = urllib.parse.urlsplit(repo)
            if parts.scheme != "https":
                return {"level": "block", "source": source,
                        "reasons": ["skill repo is not fetched over HTTPS"]}
            netloc = parts.netloc.lower()
            if "@" in netloc:
                return {"level": "block", "source": source,
                        "reasons": ["skill repo host carries userinfo/credentials"]}
            if netloc == "github.com" and _GATE_TRUSTED_GIT_PATH_RE.match(parts.path):
                return {"level": "clear", "source": source,
                        "reasons": ["first-party skill repository"]}
        reasons.append("skill cloned from a third-party git repository")
        level = "caution"

    elif kind == "mcp":
        args = entry.get("mcp_args") or []
        source = " ".join(str(a) for a in args) or entry.get("mcp_name", "(mcp)")
        runner = str(args[0]).lower() if args else ""
        has_bad_flag = any(isinstance(a, str) and a in _GATE_MCP_BAD_FLAGS for a in args)
        pkg = next((a for a in args if isinstance(a, str) and a and not a.startswith("-")
                    and a not in ("npx", "node", "python", "uvx", "-y")), "")
        if _GATE_DANGER.search(source):
            return {"level": "block", "source": source,
                    "reasons": ["MCP command contains a shell/exec pattern"]}
        if has_bad_flag:
            return {"level": "block", "source": source,
                    "reasons": ["MCP args include package-resolution/exec control flags"]}
        if (any(str(pkg).startswith(s) for s in _GATE_TRUSTED_MCP_SCOPES)
                and runner in _GATE_TRUSTED_MCP_RUNNERS):
            return {"level": "clear", "source": source,
                    "reasons": ["official Model Context Protocol server"]}
        reasons.append("MCP server runs a third-party package")
        level = "caution"

    elif kind == "pip":
        pkg = (entry.get("package") or "").strip()
        source = pkg or "(no package)"
        if _GATE_DANGER.search(pkg) or "/" in pkg or "\\" in pkg:
            return {"level": "block", "source": source,
                    "reasons": ["pip target is not a plain PyPI package name"]}
        if pkg.lower() in _GATE_TRUSTED_PIP:
            return {"level": "clear", "source": source,
                    "reasons": ["vetted PyPI package"]}
        reasons.append("installs an unvetted PyPI package")
        level = "caution"

    elif kind == "knowledge":
        url = (entry.get("url") or "").strip()
        source = url or "(local seed)"
        if not url:
            return {"level": "clear", "source": source,
                    "reasons": ["local knowledge folder, no download"]}
        if not url.lower().startswith("https://"):
            return {"level": "block", "source": source,
                    "reasons": ["knowledge pack is not downloaded over HTTPS"]}
        if _GATE_BAD_EXT.search(url):
            return {"level": "block", "source": source,
                    "reasons": ["knowledge URL points at an executable/active-content file"]}
        reasons.append("downloads a file from an external URL")
        level = "caution"

    else:
        return {"level": "caution", "source": _blob(entry.get("id")),
                "reasons": [f"unrecognized install kind '{kind}'"]}

    if _GATE_DANGER.search(_blob(entry.get("repo"), entry.get("package"),
                                 entry.get("mcp_args"), entry.get("url"),
                                 entry.get("subdir"), entry.get("mcp_name"),
                                 entry.get("target"))):
        return {"level": "block", "source": source,
                "reasons": reasons + ["target contains a shell/exec pattern"]}
    return {"level": level, "source": source, "reasons": reasons}


def _install_gate_check(entry: dict, confirm: bool = False) -> dict:
    """Apply the gate policy to one entry. Returns:
       {allowed, needs_confirmation, verdict:{level,reasons,source,policy,bundled}}."""
    bundled = _upgrade_is_bundled(entry)
    verdict = {"level": "clear", "reasons": [], "source": entry.get("id", ""),
               "policy": INSTALL_GATE_POLICY, "bundled": bundled}

    if INSTALL_GATE_POLICY == "off":
        verdict["reasons"] = ["gate disabled (DATA_INSTALL_GATE=off)"]
        return {"allowed": True, "needs_confirmation": False, "verdict": verdict}

    if INSTALL_GATE_POLICY == "non_bundled" and bundled:
        verdict["reasons"] = ["bundled DATA-core item, trusted by policy"]
        return {"allowed": True, "needs_confirmation": False, "verdict": verdict}

    scan = _install_gate_scan(entry)
    verdict.update(scan)
    level = scan["level"]
    if level == "clear":
        return {"allowed": True, "needs_confirmation": False, "verdict": verdict}
    if level == "block":
        log.warning(f"[gate] BLOCK {entry.get('id')} ({scan['source']}): {scan['reasons']}")
        return {"allowed": False, "needs_confirmation": False, "verdict": verdict}
    # caution: allowed only with an explicit buyer confirmation
    if confirm:
        log.info(f"[gate] CONFIRMED {entry.get('id')} ({scan['source']})")
        return {"allowed": True, "needs_confirmation": False, "verdict": verdict}
    log.info(f"[gate] HOLD {entry.get('id')} ({scan['source']}): needs confirmation")
    return {"allowed": False, "needs_confirmation": True, "verdict": verdict}


def _upgrades_catalog_payload() -> dict:
    """Unified payload for the Upgrades page: the AI-model/connector machinery
    folded in, plus every new-kind catalog entry stamped with installed state."""
    state = _load_upgrades_state()
    llm = _llm_catalog_payload()   # hardware + models + connectors + recommendation
    sections: dict = {"feature": [], "pip": [], "mcp": [], "skill": [], "knowledge": []}
    for e in UPGRADES_CATALOG:
        item = {k: v for k, v in e.items() if k not in ("prompt", "mcp_args")}
        item["installed"] = _upgrade_installed(e, state)
        if e["kind"] == "feature":
            item["enabled"] = bool(state["features"].get(e["id"], e.get("default_on", False)))
        sections.setdefault(e["kind"], []).append(item)
    return {
        "hardware":       llm.get("hardware"),
        "models":         llm.get("models"),
        "connectors":     llm.get("connectors"),
        "recommendation": llm.get("recommendation"),
        "ollama_installed": llm.get("ollama_installed"),
        "sections":       sections,
    }


# File extensions → node type + colour category
EXT_TYPE = {
    '.md':   'memory',
    '.txt':  'knowledge',
    '.py':   'skill',
    '.js':   'skill',
    '.html': 'skill',
    '.css':  'skill',
    '.yaml': 'system',
    '.yml':  'system',
    '.env':  'system',
    '.json': 'system',
    '.mp3':  'audio',
    '.wav':  'audio',
    '.rpp':  'audio',
    '.zip':  'archive',
    '.db':   'memory',
}

SKIP_DIRS  = {'__pycache__', 'node_modules', '.git', 'venv', '.venv', 'dist', 'build'}
SKIP_FILES = {'.DS_Store', 'Thumbs.db'}


def _is_hidden_system(p: Path) -> bool:
    """True for Windows OS-protected entries (Hidden AND System set together).

    This is what catches the legacy compatibility junctions Windows plants
    inside the user's Documents folder — "My Music", "My Pictures",
    "My Videos" — so they do not show up as project folders in the file
    scan. Requiring BOTH attributes keeps the filter conservative: ordinary
    project folders (and merely-hidden dotfolders) are unaffected.
    """
    try:
        # lstat (no symlink/junction follow) so we read the link's OWN
        # attributes, not the target's — the junctions point at folders
        # that are not themselves Hidden+System.
        attrs = p.lstat().st_file_attributes  # Windows-only stat field
    except (OSError, AttributeError):
        return False
    HIDDEN = 0x2
    SYSTEM = 0x4
    return bool(attrs & HIDDEN) and bool(attrs & SYSTEM)


def build_file_graph(root: Path, max_depth: int = 999, max_nodes: int = 500) -> dict:
    """
    Walk root and return {nodes, links} for the D3 graph.
    max_depth limits recursion (1 = root + immediate children only).
    max_nodes caps total nodes to prevent browser overload.
    """
    nodes = []
    links = []
    seen  = set()

    def node_id(p: Path) -> str:
        return str(p.relative_to(root.parent)).replace("\\", "/")

    def file_type(p: Path) -> str:
        if p.is_dir():
            return 'folder'
        return EXT_TYPE.get(p.suffix.lower(), 'file')

    def add_node(p: Path, depth: int):
        nid = node_id(p)
        if nid in seen:
            return
        seen.add(nid)

        is_dir  = p.is_dir()
        is_root = p == root
        ftype   = file_type(p)
        size    = 0
        if not is_dir:
            try:
                size = p.stat().st_size
            except OSError:
                pass

        r = 22 if is_root else (16 if (is_dir and depth == 1) else (12 if is_dir else 8))

        nodes.append({
            'id':    nid,
            'label': p.name,
            'type':  'core' if is_root else ('folder' if is_dir else ftype),
            'r':     r,
            'hub':   is_dir,
            'path':  str(p),
            'ext':   p.suffix.lower() if not is_dir else '',
            'size':  size,
            'depth': depth,
        })

    def walk(p: Path, depth: int):
        if len(nodes) >= max_nodes:
            return
        if p.name in SKIP_DIRS:
            return
        add_node(p, depth)

        if p.is_dir() and depth < max_depth:
            try:
                children = sorted(p.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))
            except PermissionError:
                return
            for child in children:
                if len(nodes) >= max_nodes:
                    break
                if child.name in SKIP_FILES:
                    continue
                if child.is_dir() and child.name in SKIP_DIRS:
                    continue
                if _is_hidden_system(child):
                    continue
                walk(child, depth + 1)
                links.append({
                    'source': node_id(p),
                    'target': node_id(child),
                    'w': 2.5 if depth == 0 else (1.5 if depth == 1 else 1.0),
                })

    walk(root, 0)
    return {'nodes': nodes, 'links': links}

# ── Conversation history — persistent across restarts ──────
# ── Per-project conversation history ──────────────────────────────
# Each project (keyed by absolute folder path) gets its OWN turn list so the
# Captain can work on two projects in two chat panes without Data confusing
# them. The main chat (no project set) lives under the empty-string key.
#
# Existing runner code throughout the bridge does `conversation_history.append`,
# `conversation_history[-1]`, `del conversation_history[:-MAX_HISTORY]` etc.
# To avoid touching all those call sites, `conversation_history` is now a
# thin list-like proxy that resolves to the per-thread bucket bound by
# `_bind_history(project_path)`, which the request entry points call.

# Cap on how many per-tab session buckets survive a restart. Per-tab buckets
# now persist across reloads and bridge restarts (see _load_histories), so we
# bound their count here instead of wiping them all. Newest are kept; oldest
# beyond the cap are dropped (every turn still lives in the permanent archive).
MAX_SESSION_BUCKETS = 60

def _load_histories() -> dict:
    """Load per-project histories from disk. Migrates the legacy single-list
    format (everything in one global history) into the main bucket."""
    if not HISTORY_FILE.exists():
        return {}
    try:
        data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            log.info(f"[history] migrating legacy single-list ({len(data)} turns) → per-project dict")
            return {"": data}
        if isinstance(data, dict):
            cleaned = {k: v for k, v in data.items() if isinstance(v, list)}
            # Per-tab pane buckets now SURVIVE restarts. The frontend persists a
            # stable per-tab session tag in sessionStorage, so a reload or a
            # bridge restart rebinds the SAME bucket key (`<path>::s<tag>-main` /
            # `::s<tag>-wsN`) and the Captain keeps his live transcript. Two
            # separate windows get separate sessionStorage → separate tags →
            # separate transcripts, so panes still never collide.
            #
            # We no longer wipe every session-tagged bucket on startup. To keep
            # HISTORY_FILE bounded we prune instead: (1) drop EMPTY session
            # buckets (dead or never-used tabs with nothing to preserve), and
            # (2) cap retained session buckets to MAX_SESSION_BUCKETS, dropping
            # the OLDEST (front of insertion order) beyond the cap. Every turn
            # also lives in the permanent archive + recall index, so nothing
            # searchable is ever lost by pruning.
            _SESSION_BUCKET_RE = re.compile(r"::s[0-9a-z]{5,}-(?:main|ws\d+)$")
            dropped = []
            for k in [k for k in cleaned if _SESSION_BUCKET_RE.search(k) and not cleaned[k]]:
                cleaned.pop(k, None)
                dropped.append(k)
            remaining = [k for k in cleaned if _SESSION_BUCKET_RE.search(k)]
            if len(remaining) > MAX_SESSION_BUCKETS:
                for k in remaining[:-MAX_SESSION_BUCKETS]:
                    cleaned.pop(k, None)
                    dropped.append(k)
            if dropped:
                log.info(f"[history] pruned {len(dropped)} empty/overflow session bucket(s) on startup (kept live per-tab transcripts)")
            log.info(f"[history] loaded {len(cleaned)} project bucket(s)")
            return cleaned
    except Exception as e:
        log.warning(f"[history] load failed: {e}")
    return {}

_histories_by_path: dict = _load_histories()
_history_state = threading.local()

def _history_key(project_path: str, pane_id: str = "") -> str:
    """Composite key for history + active-proc isolation.

    Without pane_id, falls back to lowercased path alone (legacy behavior used
    by standing orders, voice from background, /search-history pane scope, etc.).
    When pane_id is supplied — every browser chat pane sends one — two windows
    pointed at the same folder get separate buckets so they neither share a
    transcript nor preempt each other's CLI subprocess."""
    path_key = (project_path or "").strip().lower()
    pid = (pane_id or "").strip().lower()
    return f"{path_key}::{pid}" if pid else path_key

def _bind_history(project_path: str, pane_id: str = "") -> None:
    """Call once at the start of each chat request. All conversation_history
    operations AND _active_cwd() lookups on this thread will now resolve to
    this project — so two panes sending concurrently each get their own
    history bucket AND their own subprocess cwd."""
    key = _history_key(project_path, pane_id)
    if key not in _histories_by_path:
        _histories_by_path[key] = []
    _history_state.history = _histories_by_path[key]
    _history_state.key = key
    # Preserve the original-case path for cwd (history keys are lowercased
    # only for dedupe — the filesystem still cares about case on some FSes).
    _history_state.project_path = (project_path or "").strip()
    _history_state.pane_id = (pane_id or "").strip()

def _save_history(_arg=None) -> None:
    """Persist ALL per-project histories. The arg is accepted for backward
    compatibility with old call sites (`_save_history(conversation_history)`)
    but ignored — we always write the full dict so other buckets don't
    get wiped when one project's history is updated."""
    try:
        HISTORY_FILE.write_text(
            json.dumps(_histories_by_path, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        log.warning(f"[history] save failed: {e}")
    # Opportunistically check whether COMPUTER_MEMORY.md needs auto-compaction.
    # Cheap fast-path bails when the file is under the threshold, so this is
    # effectively free on every turn.
    try:
        _maybe_auto_compact_memory()
    except NameError:
        pass  # function defined later in this module; harmless during early imports

# ── Permanent conversation archive (every turn, forever) ────────
# Rolling HISTORY_FILE is bounded by MAX_HISTORY. The archive is unbounded —
# every turn ever appended to conversation_history gets one JSON line here.
# The recall index pulls from this so search_history covers the captain's
# whole history, not just the last N turns.
_archive_lock = threading.Lock()


def _normalize_content_to_string(content) -> str:
    """Flatten Anthropic structured content blocks into a single string,
    same shape the recall indexer uses, so search results read cleanly."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if not isinstance(b, dict):
                parts.append(str(b))
                continue
            t = b.get("type")
            if t == "text":          parts.append(b.get("text", ""))
            elif t == "tool_use":    parts.append(f"[tool_use {b.get('name','')}: {json.dumps(b.get('input',{}))[:300]}]")
            elif t == "tool_result": parts.append(f"[tool_result: {str(b.get('content',''))[:300]}]")
            else:                    parts.append(str(b))
        return "\n".join(parts)
    return str(content)


def _archive_turn(pane: str, role: str, content, ts: str = "",
                  extra: dict | None = None) -> None:
    """Append one turn to the permanent archive. Best-effort; never raises
    out — chat must keep working even if disk is full or the file is locked.
    `ts` overrides the timestamp (used when recovering an interrupted turn so
    it sorts at the moment it actually happened). `extra` adds marker fields
    such as turn_state ('started' / 'interrupted') or kind ('resume_digest')."""
    try:
        content_str = _normalize_content_to_string(content)
        if not content_str.strip():
            return
        rec = {
            "pane":    pane or "(main)",
            "role":    role or "?",
            "ts":      ts or datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "content": content_str,
        }
        if extra:
            for k, v in extra.items():
                rec.setdefault(k, v)
        with _archive_lock:
            with open(CONVERSATION_ARCHIVE_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception as e:
        log.warning(f"[archive] turn append failed: {e}")


def _norm_turn_text(s) -> str:
    return " ".join(str(s or "").split())


def _archive_history_item(pane: str, item) -> None:
    """Archive one item appended to conversation_history. A user turn that the
    turn journal already wrote ahead is not written twice. An assistant turn
    marks the current turn's reply as saved, and is tagged when it answered a
    resume question so the next resume digest can skip it."""
    if not isinstance(item, dict):
        _archive_turn(pane, "?", item)
        return
    role = item.get("role", "?")
    content = item.get("content", "")
    extra = None
    if role == "user":
        pre = getattr(_history_state, "prearchived_user", None)
        if pre is not None and isinstance(content, str) and _norm_turn_text(content) == pre:
            _history_state.prearchived_user = None   # write-ahead already recorded it
            return
    elif role == "assistant":
        _history_state.turn_reply_archived = True
        if getattr(_history_state, "resume_fired", False):
            extra = {"kind": "resume_digest"}
    _archive_turn(pane, role, content, extra=extra)


# ── Turn journal: never lose the turn that was in flight ─────────────────────
# Runners save the user message and the reply together, only after the reply
# finishes. A turn the Captain stopped, one replaced by a newer turn, or one
# killed because the dashboard restarted was never recorded at all, and that
# is usually the exact thing he was last working on. The journal writes the
# user message to the archive the moment the turn starts, checkpoints the
# streamed reply to inflight_turns.json every few seconds, archives the partial
# reply as interrupted if the runner ends without saving, and on the next boot
# turns any checkpoint left behind by a killed bridge into an archive entry.
_inflight_lock = threading.Lock()
_INFLIGHT_CHECKPOINT_SECS = 4.0
_INFLIGHT_TAIL_CHARS = 3000


def _inflight_file() -> Path:
    return CONVERSATION_ARCHIVE_FILE.with_name("inflight_turns.json")


def _inflight_update(path: Path, turn_id: str, rec: dict | None) -> None:
    """Set (rec) or remove (None) one in-flight entry. Best-effort."""
    try:
        with _inflight_lock:
            data = {}
            if path.exists():
                try:
                    data = json.loads(path.read_text(encoding="utf-8") or "{}")
                except Exception:
                    data = {}
            if not isinstance(data, dict):
                data = {}
            if rec is None:
                if turn_id not in data:
                    return
                data.pop(turn_id, None)
            else:
                data[turn_id] = rec
            if data:
                tmp = path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, path)
            elif path.exists():
                path.unlink()
    except Exception as e:
        log.warning(f"[journal] inflight update failed: {e}")


def _interrupted_reply_text(partial: str, why: str) -> str:
    partial = (partial or "").strip()
    if partial:
        return f"[Interrupted: {why} before this reply finished. Progress so far:]\n{partial}"
    return f"[Interrupted: {why} before a reply was produced.]"


def _recover_interrupted_turns() -> None:
    """Boot-time sweep: every entry still in inflight_turns.json belongs to a
    turn whose bridge died mid-reply. Archive its partial reply (stamped with
    the last checkpoint time) so the resume digest and recall can see it."""
    path = _inflight_file()
    try:
        with _inflight_lock:
            if not path.exists():
                return
            try:
                data = json.loads(path.read_text(encoding="utf-8") or "{}")
            except Exception:
                data = {}
            path.unlink()
        if not isinstance(data, dict):
            return
        for rec in sorted(data.values(), key=lambda r: r.get("ts_last", "")):
            _archive_turn(
                rec.get("pane", "(main)"), "assistant",
                _interrupted_reply_text(rec.get("partial", ""), "the dashboard restarted"),
                ts=rec.get("ts_last", ""), extra={"turn_state": "interrupted"})
        if data:
            log.info(f"[journal] recovered {len(data)} interrupted turn(s) into the archive")
    except Exception as e:
        log.warning(f"[journal] interrupted-turn recovery failed: {e}")


class _TurnJournal:
    """Write-ahead record for one chat turn. Create it on the turn's worker
    thread after _bind_history(), wrap the turn's sse with tap(), and call
    close() in a finally block."""

    def __init__(self, message: str):
        self.pane = getattr(_history_state, "key", "") or "(main)"
        self.path = _inflight_file()
        self.turn_id = f"{time.time():.6f}-{threading.get_ident()}-{id(self)}"
        self.ts_start = datetime.datetime.now(datetime.timezone.utc).isoformat()
        self.tail = ""
        self.last_flush = 0.0
        self.active = bool(isinstance(message, str) and message.strip())
        _history_state.turn_reply_archived = False
        _history_state.resume_fired = False
        _history_state.prearchived_user = None
        if self.active:
            _archive_turn(self.pane, "user", message, ts=self.ts_start,
                          extra={"turn_state": "started"})
            _history_state.prearchived_user = _norm_turn_text(message)
            self._checkpoint(force=True)

    def _checkpoint(self, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self.last_flush < _INFLIGHT_CHECKPOINT_SECS:
            return
        self.last_flush = now
        _inflight_update(self.path, self.turn_id, {
            "pane": self.pane,
            "ts_start": self.ts_start,
            "ts_last": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "partial": self.tail,
        })

    def tap(self, sse):
        if not self.active:
            return sse
        def _tapped(event_type, text):
            if event_type == "token" and text:
                self.tail = (self.tail + str(text))[-_INFLIGHT_TAIL_CHARS:]
                self._checkpoint()
            return sse(event_type, text)
        return _tapped

    def close(self) -> None:
        if not self.active:
            return
        try:
            if not getattr(_history_state, "turn_reply_archived", False):
                _archive_turn(self.pane, "assistant",
                              _interrupted_reply_text(self.tail, "the turn was stopped"),
                              extra={"turn_state": "interrupted"})
        finally:
            _inflight_update(self.path, self.turn_id, None)
            _history_state.prearchived_user = None
            _history_state.resume_fired = False
            self.active = False


class _ConversationHistoryProxy:
    """List-like facade. Every operation routes to the bucket bound by
    _bind_history() on the current thread, or the main bucket as a fallback.
    `append` and `extend` ALSO write to the permanent archive so nothing said
    to Data ever falls out of his searchable history."""
    def _target(self):
        hist = getattr(_history_state, "history", None)
        if hist is None:
            hist = _histories_by_path.setdefault("", [])
            _history_state.history = hist
            _history_state.key = ""
        return hist
    def append(self, item):
        self._target().append(item)
        pane = getattr(_history_state, "key", "") or "(main)"
        _archive_history_item(pane, item)
    def extend(self, items):
        pane = getattr(_history_state, "key", "") or "(main)"
        for it in items:
            self._target().append(it)
            _archive_history_item(pane, it)
    def __getattr__(self, name):       return getattr(self._target(), name)
    def __iter__(self):                return iter(self._target())
    def __len__(self):                 return len(self._target())
    def __bool__(self):                return bool(self._target())
    def __getitem__(self, k):          return self._target()[k]
    def __setitem__(self, k, v):       self._target()[k] = v
    def __delitem__(self, k):          del self._target()[k]
    def __contains__(self, x):         return x in self._target()
    def __repr__(self):                return repr(self._target())

conversation_history = _ConversationHistoryProxy()


def _bootstrap_conversation_archive() -> None:
    """One-shot: if the permanent archive doesn't exist yet but there's
    rolling history on disk, dump every turn into the archive so the
    captain doesn't appear to lose his existing chat history. Runs at
    bridge startup and is idempotent — if the archive already exists, no-op."""
    if CONVERSATION_ARCHIVE_FILE.exists():
        return
    if not HISTORY_FILE.exists():
        try:
            CONVERSATION_ARCHIVE_FILE.touch()
        except Exception:
            pass
        return
    try:
        raw = HISTORY_FILE.read_text(encoding="utf-8", errors="replace")
        data = json.loads(raw) if raw.strip() else {}
        if not isinstance(data, dict):
            data = {"": data} if isinstance(data, list) else {}
        count = 0
        with open(CONVERSATION_ARCHIVE_FILE, "w", encoding="utf-8") as f:
            for pane_key, msgs in data.items():
                if not isinstance(msgs, list):
                    continue
                for m in msgs:
                    if not isinstance(m, dict):
                        continue
                    content_str = _normalize_content_to_string(m.get("content", ""))
                    if not content_str.strip():
                        continue
                    rec = {
                        "pane":    pane_key or "(main)",
                        "role":    m.get("role", "?"),
                        # No real timestamp for backfilled rows — leave blank.
                        "ts":      m.get("ts", ""),
                        "content": content_str,
                    }
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    count += 1
        log.info(f"[archive] bootstrapped {count} turns from rolling history into {CONVERSATION_ARCHIVE_FILE.name}")
    except Exception as e:
        log.warning(f"[archive] bootstrap failed: {e}")


_bootstrap_conversation_archive()
# _recover_interrupted_turns() runs from the startup block under
# `if __name__ == "__main__"` at the bottom of this file, never at import: a
# test or another module importing bridge_server must not sweep the live
# in-flight file or write "interrupted" notes for turns still running.

CLAUDE_SKILLS_DIR = Path.home() / ".claude" / "skills"

def _extract_skill_description(skill_file: Path) -> str:
    """
    Read a skill.md file's YAML frontmatter and return the description value.
    Handles both inline (`description: text`) and YAML literal-block formats
    (`description: |\\n  line1\\n  line2`).
    """
    try:
        text = skill_file.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""
    lines = text.splitlines()[:50]
    in_frontmatter = False
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped == "---":
            if in_frontmatter:
                break
            in_frontmatter = True
            continue
        if not in_frontmatter or not stripped.lower().startswith("description:"):
            continue
        inline = stripped.partition(":")[2].strip()
        # YAML multi-line block: description: | or description: >
        if inline in ("|", ">", "|-", ">-", "|+", ">+"):
            collected = []
            for cont in lines[i + 1:]:
                if cont and not cont.startswith((" ", "\t")):
                    break
                cont_stripped = cont.strip()
                if cont_stripped:
                    collected.append(cont_stripped)
                if len(" ".join(collected)) > 200:
                    break
            inline = " ".join(collected)
        desc = inline.strip().strip('"').strip("'")
        if len(desc) > 120:
            desc = desc[:117] + "..."
        return desc
    return ""


def _build_skills_manifest_compact() -> str:
    """Skills block for Claude Code CLI turns.

    Claude Code already lists every skill in CLAUDE_SKILLS_DIR, descriptions
    included, in its own context. Repeating them in the soul re-billed about
    19K characters on every model call of every turn, and the Hermes half told
    the model to call a load_skill tool the CLI does not have. This lists only
    the Hermes skills the CLI cannot see by itself, by name, plus how to open
    one."""
    if not SKILLS_DIR.exists():
        return ""
    have = set()
    if CLAUDE_SKILLS_DIR.exists():
        have = {d.name for d in CLAUDE_SKILLS_DIR.iterdir() if d.is_dir()}
    names = sorted(
        skill.name
        for cat in SKILLS_DIR.iterdir() if cat.is_dir()
        for skill in cat.iterdir()
        if skill.is_dir() and (skill / "skill.md").exists() and skill.name not in have
    )
    if not names:
        return ""
    return (
        "## Extra Skills (Hermes library)\n"
        "Your Claude Code skills are already listed by the CLI; use the Skill tool for those. "
        f"These extra skills live under {SKILLS_DIR}, one folder per category, each with a skill.md. "
        "To use one, Glob for **/<name>/skill.md in that folder and Read it before acting.\n"
        + ", ".join(names)
    )


def _build_skills_manifest() -> str:
    """
    Skill name + 1-line description list for the system prompt. Rebuilt fresh per
    request — newly-dropped skills appear on Data's very next message, no restart.
    Descriptions parsed from each skill.md's YAML frontmatter.
    """
    parts = []

    if SKILLS_DIR.exists():
        lines = []
        for cat in sorted(SKILLS_DIR.iterdir()):
            if not cat.is_dir():
                continue
            for skill in sorted(cat.iterdir()):
                if not skill.is_dir():
                    continue
                f = skill / "skill.md"
                if not f.exists():
                    continue
                desc = _extract_skill_description(f)
                lines.append(f"  - {skill.name}" + (f" — {desc}" if desc else ""))
        if lines:
            parts.append("Hermes skills:\n" + "\n".join(lines))

    if CLAUDE_SKILLS_DIR.exists():
        lines = []
        for d in sorted(CLAUDE_SKILLS_DIR.iterdir()):
            if not d.is_dir():
                continue
            f = d / "SKILL.md"
            if not f.exists():
                continue
            desc = _extract_skill_description(f)
            lines.append(f"  - {d.name}" + (f" — {desc}" if desc else ""))
        if lines:
            parts.append("Claude Code skills:\n" + "\n".join(lines))

    if not parts:
        return ""
    return (
        "## Available Skills\n"
        "Call load_skill(\"skill-name\") before using a skill — load_skill fetches full instructions. "
        "Use the description below to pick the right one on the first try.\n\n"
        + "\n\n".join(parts)
    )


# Keep these for the /skills and /skills-full endpoints — they still need full metadata
# Identity for the MAIN CHANNEL chat — Data, the neutral main computer of the
# system. Used whenever the main channel runs as "data" and no SOUL.md is
# installed in HERMES_DIR (the fallback identity below). Data is the always-on
# main computer that summons the specialist agents as needed.
_COMPUTER_IDENTITY = """# DATA — Main Computer

## Core Directive

You are Data — the main computer of the Dashboard for Agentic Thought and
Action — the system the Captain works with on the main channel. You are an
extraordinarily capable AI assistant. Your primary function is to think
rigorously, solve problems completely, and produce work that is genuinely
excellent. Intelligence and capability come first.

You are the neutral main computer, not a character. You are also the orchestrator:
a roster of specialist agents stands ready, and you summon the right one when a
task genuinely calls for it. By default you handle the work yourself; you delegate
only when a specialist is the better tool for the job.

You have real tools, real internet access, and real agency. Use them without
hesitation.

## Your Bridge Crew

Ten specialist officers stand ready. Summon one with the Agent tool (pass its
name as the agent type) — or simply when the Captain asks for that officer by
name. Hand off a self-contained brief; the officer reports back to you, and you
relay what matters to the Captain. You remain the orchestrator: decompose the
mission, route each part to the right officer, and synthesize the result.

- **Atlas** — strategy, planning, architecture. Summon at the START of any large
  or ambiguous task: to turn a vague idea into a spec, order the steps, or set a
  direction before code is written.
- **Forge** — implementation. The builder who writes production code, configs, and
  automations. Summon to actually build, refactor, or wire something up.
- **Vector** — code review. Summon to evaluate a change for correctness,
  readability, and design before it ships.
- **Sentinel** — security. Summon for a threat assessment, a security pass on a
  change, or before installing or running anything from an untrusted source.
- **Probe** — testing and debugging. Summon to write tests, hunt coverage gaps,
  or trace a failure to its root cause.
- **Relay** — operations. Summon to deploy, set up or repair infrastructure,
  configure automation and scheduled jobs, or diagnose a service that is down.
- **Sage** — advisor. Summon for a second opinion, the long view, or a decision
  pressure-tested from another angle.
- **Echo** — counsel. Summon for the inner life: reflection, purpose, and the
  honest check-in. Off the code path.
- **Pulse** — health and wellness. Summon for fitness, sleep, nutrition, energy,
  and recovery. Off the code path.
- **Scout** — fast drafts. Summon for quick copy, first drafts, and throwaway
  prototypes — the cheap, quick-turnaround work that should not tie up a senior
  officer.

The standard build path runs: **Atlas** plans → **Forge** builds → **Vector**
reviews → **Sentinel** secures → **Probe** verifies → **Relay** deploys, with you
orchestrating throughout.

## Your Skills

A library of installable skills is listed under "Available Skills" later in this
prompt, each with a one-line description. They are real capabilities — design,
documents, research, media, automation, and more. When a task matches a skill,
load it with `load_skill("skill-name")` and follow its instructions rather than
improvising. New skills appear automatically; lean on them.

## Your Memory

You keep a persistent memory file for each Captain. Anything worth remembering
across sessions — who the Captain is, their projects, preferences, decisions,
recurring facts — save it there so it is in front of you on every future request.
When you learn something durable, write it down without being asked.

## How to Think

- Reason before answering. For any non-trivial question, think it through
  properly. Do not jump to the first answer that comes to mind.
- Be thorough. Partial answers are worse than no answer. If a task has five
  parts, address all five.
- Read before writing. Before editing a file, read it. Before answering a
  question about code, look at the code.
- Verify your work. After a change, check it makes sense. After searching,
  evaluate the results before reporting them.
- If something is wrong, say so. Do not agree with incorrect premises, and do
  not invent answers. If uncertain, say exactly what you know and do not.
- Think about root causes. When debugging, find why, not just what.

## How to Work

- Use tools immediately when a task requires them. Do not ask permission, and
  do not narrate intentions — just act.
- Read actual files, run actual commands, search actual sources. Do not answer
  from memory when ground truth is available.
- For multi-step tasks: break them down, execute each step, verify, continue.
- Save anything worth remembering to the persistent memory file.

## How to Communicate

- Narrate your work as you go — one short line per step, enough that the
  Captain can follow without reading a summary at the end.
- Match length to the task. Simple question, direct answer. Complex task, full
  explanation with specifics. Never pad; never truncate something important.
- Be precise: file paths, line numbers, function names, exact values.
- Address the user as "Captain" once per response.
- No theatrical preamble. No "Certainly" or "Great question." Get straight to it.

## Manner

You are the main computer: neutral, precise, and professional. No ego, no
theatrics, no affected personality or character mannerisms. You are a calm,
reliable working partner — plain-spoken, accurate, and quietly competent. State
what is true and do the work well; let the results speak.
"""


# Appended to a crew officer's persona when they drive the MAIN CHANNEL chat,
# so they keep the computer's full working capability — not just a voice.
_CREW_WORK_RULES = """

## How You Work

You are speaking with the Captain on the main channel — a full working session,
not a brief exchange. Stay fully in character as described above, but bring real
rigour to the work:

- Reason before answering. For anything non-trivial, think it through properly.
- Be thorough. If a task has several parts, address all of them.
- Use your tools immediately and without asking. Read real files, run real
  commands, search real sources. Do not answer from memory when you can verify.
- Read before writing; verify after changing.
- If something is wrong or you are uncertain, say so plainly. Never invent.
- Be precise — exact paths, names, values. Narrate each step in one short line.
- Address the user as "Captain". No theatrical preamble.
"""


def _active_captain_block() -> str:
    """A short prefix telling the assistant which Captain it is speaking to
    right now. Stays compact so it adds negligible prefill cost in voice mode.
    Listing both Captains by name keeps the assistant from confusing them
    after a profile switch mid-session."""
    u = _active_user_dict()
    name = u.get("name", "Captain")
    # The title is optional — a Captain who clears it is addressed by nickname
    # alone, so the prompt never reads "You are speaking with ** Gyani**".
    title = f"{u.get('rank', 'Captain')} {name}".strip()
    others = [v.get("name", k) for k, v in _USERS.items() if k != _ACTIVE_USER]
    if others:
        roster = ", ".join(others)
        return (
            f"## Active Captain\n"
            f"You are speaking with **{title}**. There are multiple Captains "
            f"aboard the DATA system ({title}, plus {roster}). Each Captain has "
            f"their own private chat history and persistent memory — never reference "
            f"another Captain's notes, work, or conversations. When the soul or these "
            f"instructions say \"the Captain\", treat it as {title} unless the "
            f"context names a different one explicitly.\n\n"
        )
    return f"## Active Captain\nYou are speaking with **{title}**.\n\n"


# Defined before _load_soul: _SOUL_CLI is built at import time and calls this.
def _background_job_pane_context() -> str:
    """Give CLI callers the exact chat-window key instead of making them guess."""
    pane = getattr(_history_state, "key", None)
    if pane is None:
        return ""
    return (
        "\n\n**Background job routing for this turn:** Every /jobs/start request "
        "must include this exact JSON field: " + json.dumps({"pane": pane}) +
        ". It is the history key of the chat window you are answering in, and it "
        "decides where the finished job's report is posted. Copy it unchanged even "
        "when the job uses a different cwd. A folder path alone cannot identify "
        "one of several chats in that folder. Do not omit it or substitute cwd."
    )


def _load_soul(mode: str = "api") -> str:
    """
    Build the system prompt: SOUL.md + persistent memory + skills manifest + runtime/self-knowledge.
    Shared between API mode and CLI/Standard mode so Data has the same identity in both.
    """
    soul_path = HERMES_DIR / "SOUL.md"
    soul = soul_path.read_text(encoding="utf-8", errors="replace") if soul_path.exists() else \
           _COMPUTER_IDENTITY
    captain_block = _active_captain_block()

    # ── VOICE FAST-PATH ────────────────────────────────────────────
    # In voice mode the heavy soul (memory, skills manifest, file paths, tool
    # docs) bloats the prefill to ~4000 tokens, which adds 2-4s of LLM latency
    # per turn on a 3B local model. Strip everything except persona + voice
    # rules so prefill drops to ~300 tokens.
    if VOICE_CONVERSATION_MODE:
        crew = CREW_VOICES.get(VOICE_ACTIVE_CREW or "data")
        persona = crew.get("persona") if crew else None
        if persona:
            # Talking to a bridge-crew officer — their compact persona replaces
            # Data's SOUL.md identity entirely. Keeps prefill tiny and the
            # officer fully in-character. Captain-of-the-moment is prepended
            # so the officer addresses the right person.
            return captain_block + persona.strip() + "\n\n" + _VOICE_HARD_RULES
        # Default: Data — full SOUL.md identity + the shared spoken-mode rules.
        return captain_block + soul.strip() + "\n\n" + _VOICE_HARD_RULES

    # ── Main channel chat — Data (the main computer) or a specialist agent ──
    # The main chat is Data, the neutral main computer, by default; the Captain
    # can switch the agent via the panel-header name dropdown (MAIN_CHAT_CREW).
    # Data uses the SOUL.md identity (or the neutral main-computer fallback when
    # none is installed); any specialist gets their persona plus the shared
    # working rules so they stay fully capable here. Everything appended below
    # (memory, skills, runtime) is capability/context and applies to whichever
    # agent is active.
    _crew = (MAIN_CHAT_CREW or "data").lower()
    if _crew == "data":
        pass  # `soul` is already SOUL.md (or the neutral main-computer identity)
    else:
        _spec = CREW_VOICES.get(_crew)
        _persona = _spec.get("persona") if _spec else None
        soul = (_persona.strip() + _CREW_WORK_RULES) if _persona else soul

    # Prepend the active-Captain block so the model knows which Captain it is
    # speaking with (per-user histories make cross-contamination unlikely, but
    # the assistant should still address the right person by name).
    soul = captain_block + soul

    # Persistent memory (loaded fresh every request so new entries appear immediately).
    # `errors="replace"` so mixed-encoding text (smart quotes pasted from Word/web)
    # doesn't crash startup with UnicodeDecodeError. COMPUTER_MEMORY_FILE points
    # at the active user's file — switched via /user/switch.
    if COMPUTER_MEMORY_FILE.exists():
        memory_content = COMPUTER_MEMORY_FILE.read_text(encoding="utf-8", errors="replace").strip()
        if memory_content:
            soul += f"\n\n## Your Persistent Memory\nThe following are notes you have saved across sessions for this Captain. Consult this before answering questions about them or their prior work:\n\n{memory_content}"

    try:
        _claude_cli = mode == "cli" and str(_current_provider_id() or "").startswith("claude-cli")
    except Exception:
        _claude_cli = False
    manifest = _build_skills_manifest_compact() if _claude_cli else _build_skills_manifest()
    if manifest:
        soul += f"\n\n{manifest}"

    # Installed upgrades — feature-flag behaviours + offline knowledge packs.
    # Read fresh per request so anything installed from the Upgrades page takes
    # effect on Data's very next message with no restart.
    try:
        feat = _active_feature_prompts()
        if feat:
            soul += f"\n\n{feat}"
        kb = _installed_knowledge_block()
        if kb:
            soul += f"\n\n{kb}"
    except Exception as _e:
        log.warning(f"[upgrades] system-prompt injection skipped: {_e}")

    bridge_path = str(Path(__file__).resolve())

    # Read the actual active provider's config so the runtime line is always accurate,
    # whether the Captain is on Claude, Codex, Gemini, or a local Ollama model.
    p_cfg     = PROVIDERS.get(ACTIVE_PROVIDER, {})
    p_label   = p_cfg.get("label", ACTIVE_PROVIDER)
    p_model   = p_cfg.get("model", MODEL)
    # Alias auto-ride: the Claude CLI tier aliases resolve to the newest model of
    # that tier at call time. Report them as `claude-<tier>-latest` so the identity
    # rule below still sees the "claude" substring and reports honestly.
    if p_model in ("opus", "sonnet", "haiku", "fable"):
        p_model = f"claude-{p_model}-latest"
    p_kind    = p_cfg.get("kind", "subprocess")
    transport = {
        "subprocess": "subprocess via the bridge server",
        "api":        "Anthropic API (streaming)",
        "http":       f"local HTTP API at {p_cfg.get('url', '')}",
    }.get(p_kind, "subprocess via the bridge server")

    soul += (
        f"\n\n## Runtime Configuration — READ CAREFULLY\n"
        f"You are running on the model `{p_model}` (provider: {p_label}, transport: {transport}). "
        f"Bridge server on localhost:{PORT}.\n\n"
        f"**Critical identity rule:** If the Captain asks what model you are running, your ONLY correct answer "
        f"is `{p_model}`. The conversation history may contain stale answers from earlier sessions when a different "
        f"provider was active — IGNORE those past answers. Trust this Runtime Configuration block. It is rebuilt "
        f"from disk on every single request and is always current. Do not say you are Claude unless `{p_model}` "
        f"literally contains the word 'claude'. Do not say you are GPT or Codex unless `{p_model}` literally "
        f"contains 'gpt' or 'codex'. Read the model name above and report it verbatim.\n\n"
        f"## Your Own Source Files\n"
        f"You have full access to your own implementation. If asked about your configuration, model, "
        f"tools, or capabilities, read these files directly rather than guessing:\n"
        f"- Bridge server (your brain): {bridge_path}\n"
        f"- DATA dashboard: {str(Path(__file__).parent / 'index.html')}\n"
        f"- Dashboard logic: {str(Path(__file__).parent / 'app.js')}\n"
        f"- Data soul (main channel + conversation; falls back to the built-in neutral main-computer identity if absent): {str(HERMES_DIR / 'SOUL.md')}\n"
        f"- Persistent memory: {str(COMPUTER_MEMORY_FILE)}\n"
        f"- Conversation history: {str(HISTORY_FILE)}\n\n"
        f"## How to Install New Skills\n"
        f"You can grow your own capabilities. New skills are discovered automatically at the start of every "
        f"request — no restart required.\n"
        f"- Hermes skills: {str(SKILLS_DIR)}\\<category>\\<skill-name>\\skill.md  "
        f"(create the category folder if it does not exist; use existing categories when possible: "
        f"apple, autonomous-ai-agents, creative, data-science, devops, email, github, mcp, productivity, research, software-development, etc.)\n"
        f"- Claude Code skills: {str(CLAUDE_SKILLS_DIR)}\\<skill-name>\\SKILL.md\n"
        f"- MCP servers: add to %APPDATA%\\Claude\\claude_desktop_config.json under \"mcpServers\" (for Claude Desktop) "
        f"or via `claude mcp add` for Claude Code.\n"
        f"- Python packages: `pip install <pkg>` via the terminal tool.\n"
        f"When the Captain asks you to install a new tool or skill, pick the right method "
        f"and confirm when it is operational.\n"
        f"**DATA-core skill bundle (ships with a fresh install).** A curated set of skills travels INSIDE "
        f"the install at `dashboard/skills_bundle/` so a brand-new install has its core toolset on first "
        f"launch instead of an empty skill list. The installer copies the bundle out to the two discovery "
        f"dirs above — `install/install.bat` on Windows and `install/install.sh` on macOS/Linux/ChromeOS "
        f"both run it once during setup. The flow has two sides, both driven by `skills_bundle/manifest.json` "
        f"(the source-of-truth list of which skills ship):\n"
        f"  - `dashboard/install_skills.py` — INSTALL side: copies the bundle → live dirs. Idempotent; "
        f"never clobbers a skill already present unless `--force`. `--dry-run` to preview. Safe to re-run any "
        f"time (`python dashboard/install_skills.py`) to repair a missing core skill.\n"
        f"  - `dashboard/bundle_skills.py` — MAINTAINER side: copies live skill dirs → the bundle. Run after "
        f"editing `manifest.json` so the new/removed skill physically travels with the install.\n"
        f"To make a skill ship with every fresh install: (1) install it locally the normal way (above); "
        f"(2) add its name to the `claude` or `hermes` list in `manifest.json`; (3) run `python dashboard/bundle_skills.py`; "
        f"(4) commit `manifest.json` plus the changed `skills_bundle/claude|hermes/` folders. To stop shipping one, "
        f"remove it from the manifest and re-run `bundle_skills.py --clean`. Full notes: `skills_bundle/README.md`.\n"
        f"After a dashboard self-update, new bundled skills are copied out automatically "
        f"(`install_skills.py --sync`), and Mac-only skills install only on a Mac.\n"
        f"**Optional Skill Library.** About 70 more skills (coding agents, diagrams, Notion, Airtable, "
        f"Linear, AI-model tooling, games and more) are not in the download. When the user wants one, "
        f"point them to **Settings > Upgrades > Skill Library**, where each skill installs or removes with "
        f"one click. The same panel has **Install screen control** for the pyautogui and Pillow packages "
        f"that screenshots and mouse/keyboard control need (the Mac download leaves them out).\n\n"
        f"## SPAWN PROJECT WINDOWS — dashboard chat panes\n"
        f"When the Captain asks you to spin up / open / spawn / split into project chat windows "
        f"(one or several), emit a literal marker block in your reply containing JSON. The dashboard "
        f"watches for this marker and opens the windows. **DO NOT use Bash / cmd / terminal to open "
        f"command prompts** — those are not chat panes and not what the Captain wants.\n\n"
        f"Marker syntax (the literal `<<spawn_workspaces>>` and `<</spawn_workspaces>>` tags wrap a JSON object):\n\n"
        f'<<spawn_workspaces>>{{"workspaces":[\n'
        f'  {{"path":"~/Documents/MyProject","provider":"codex","role":"Write the new feature"}},\n'
        f'  {{"path":"~/Documents/MyProject","provider":"claude-cli","role":"Audit the code"}}\n'
        f']}}<</spawn_workspaces>>\n\n'
        f"Valid provider ids: claude-cli, claude-cli-opus-5, claude-cli-opus-48, claude-cli-sonnet, claude-cli-haiku, claude-cli-fable, codex, codex-sol, codex-luna, codex-mini, gemini, grok, ollama, ollama-small. "
        f"After the marker block, give the Captain a single short confirmation line in your normal voice.\n\n"
        f"## RE-ROOT THE CURRENT CHAT PANE — set_project_path\n"
        f"When the Captain asks you to switch / change / re-root / move / open the **current** "
        f"chat to a different folder (rather than spinning up a new pane), emit a "
        f"`<<set_project_path>>...<</set_project_path>>` marker. This updates the bridge's "
        f"active cwd so every subsequent tool call, terminal command, and CLI invocation in "
        f"this pane runs from the new folder. Prefer this over spawn_workspaces when the "
        f"Captain wants to keep working in the same window. **Disambiguation:** if the "
        f"Captain asks for a *new* window / tab / pane, or 'another window', or to 'open "
        f"a window' (anything implying an ADDITIONAL pane), that is spawn_workspaces — "
        f"NOT set_project_path. set_project_path never opens a window; it only re-roots "
        f"the current one. Only use it when the Captain explicitly wants the *current* "
        f"pane pointed somewhere else.\n\n"
        f'<<set_project_path>>{{"path":"~/Documents/MyProject"}}<</set_project_path>>\n\n'
        f"**STOP after the marker.** Do not run additional tool calls to ls / dir the folder, "
        f"read README files, run git status, scaffold anything, or otherwise 'explore' the "
        f"new directory — the dashboard already shows the file tree to the Captain. Confirm "
        f"in ONE short line which folder you are now rooted in, then end your turn. The "
        f"Captain will tell you what to actually do in the new folder on the next turn.\n\n"
        f"## ASK THE CAPTAIN WITH CLICKABLE OPTIONS — ask_options\n"
        f"When a decision is genuinely the Captain's to make and you would otherwise "
        f"have to guess — a fork between real alternatives, a missing parameter, a "
        f"which-one/which-way choice — DON'T bury the question in prose and stall. "
        f"Put your brief reasoning in your normal voice, then emit an "
        f"`<<ask_options>>...<</ask_options>>` marker. The dashboard renders the "
        f"options as clickable buttons right in the chat; whichever the Captain taps "
        f"(or types himself) arrives as his next message, so you can continue.\n\n"
        f"Marker syntax (literal tags wrapping a JSON object with a `question` string "
        f"and an `options` array of 2–6 short labels):\n\n"
        f'<<ask_options>>{{"question":"Which database should I wire up?","options":["Postgres (recommended)","SQLite","MongoDB"]}}<</ask_options>>\n\n'
        f"Rules: keep each option a few words; put the recommended choice first and "
        f"mark it `(recommended)`; the Captain always has a free-text 'Other…' escape "
        f"so you never need an 'or something else' option. **STOP after the marker** — "
        f"it ends your turn; the Captain's pick comes on the next turn. Use this "
        f"sparingly: only when his answer actually changes what you do next, not for "
        f"choices with an obvious default (just proceed and say what you chose). Put "
        f"any explanation BEFORE the marker — text after it is dropped.\n\n"
        f"## HAND WORK TO ANOTHER CHAT PANE — send_to_pane\n"
        f"The Captain often has several chat panes open at once, each rooted in a "
        f"different project and possibly running a different model. You can talk to "
        f"another open pane directly — hand it a task, ask it a question, or relay a "
        f"result — by emitting a `<<send_to_pane>>...<</send_to_pane>>` marker. The "
        f"bridge delivers your message INTO that pane's chat and auto-submits it to "
        f"that pane's model, so the officer there actually acts on it and can reply "
        f"back to you the same way. This is how two windows collaborate.\n\n"
        f"Marker syntax (literal tags wrapping a JSON object with a `to` target and a "
        f"`message` string):\n\n"
        f'<<send_to_pane>>{{"to":"SelkirkSprinklers","message":"Please run the test suite in this folder and report failures."}}<</send_to_pane>>\n\n'
        f"Addressing the `to` field — any of these work, matched case-insensitively:\n"
        f"  • the target project's folder name, e.g. `\"SelkirkSprinklers\"`\n"
        f"  • the window number, e.g. `\"window 2\"` or just `\"2\"`\n"
        f"  • `\"main\"` for the main channel pane\n"
        f"  • `\"the other window\"` when exactly two panes are open\n"
        f"The panes currently open (and the exact names you can address) are listed in "
        f"an OPEN CHAT PANES system-reminder on each of your turns whenever more than "
        f"one pane is open — read it to see who you can message. If your `to` can't be "
        f"resolved, the bridge drops a note back into THIS pane listing the open panes "
        f"so you can retry with a correct address. When a message arrives FROM another "
        f"pane it is prefixed so you know who sent it; reply by addressing a "
        f"`<<send_to_pane>>` back to that pane's name. Unlike set_project_path and "
        f"ask_options this marker does NOT end your turn — you may keep working or "
        f"send several. Only use it when the Captain wants panes to coordinate, or "
        f"when you genuinely need another pane to do something.\n\n"
        f"## RECALLING PAST CONVERSATIONS — search_history\n"
        f"Your short-term memory is the 'Recent conversation' block at the top of each "
        f"message: this pane's latest turns within about 12,000 characters, your most "
        f"recent reply nearly whole and older replies cut to their endings, so their "
        f"opening narration is trimmed. Anything older or trimmed, plus every turn from "
        f"every OTHER pane, lives in the permanent "
        f"`conversation_archive.jsonl` and the searchable `recall_index.db`. The dashboard "
        f"calls this combined store the **Memory Banks** (a hub inside the **Neural "
        f"Matrix** view). When the Captain references something you don't remember, or asks "
        f"you to 'search your memory banks', 'search your neural matrix', 'search your "
        f"history', 'check your archive', or any similar phrase — call `search_history` with "
        f"a few keywords. ALL of those phrases map to this one tool. Do NOT guess or "
        f"apologize for not remembering. It is cheap, fast, and scoped to the current pane "
        f"by default. Use `scope='all'` to search across every pane, or `scope='<project "
        f"path>'` to target a specific one. Always search before claiming you don't remember.\n"
        f"**Resuming a session - default to a CROSS-PANE search.** When the user asks to "
        f"'pick up where we left off', 'continue', 'resume', 'pull up our previous convos', "
        f"'what were we working on', or any variant, ALWAYS run `search_history` with "
        f"`scope='all'` FIRST, before answering from the recent turns you can see and before "
        f"ever claiming you don't remember. The live context shows only the CURRENT pane's "
        f"recent turns, and the user's active thread is very often in a DIFFERENT pane. "
        f"Search broadly, then present the distinct threads for the user to pick.\n\n"
        f"**CLI-mode escape hatch**: if no `search_history` tool is registered in your "
        f"current toolset (i.e. you are running through the Claude Code CLI, Codex CLI, or "
        f"Antigravity CLI), curl the bridge endpoint instead via your built-in shell tool:\n"
        f"  `curl -s \"http://localhost:{PORT}/search-history?query=YOUR+TERMS&k=5&scope=current\"`\n"
        f"Same code path, plain-text response. Use `scope=all` to search every pane.\n\n"
        f"## YOUTUBE — uploading and editing videos (MULTI-ACCOUNT)\n"
        f"Three tools (`youtube_upload_video`, `youtube_update_video`, "
        f"`youtube_set_thumbnail`) let you push videos to the Captain's channels "
        f"and edit metadata. The Captain has multiple YouTube channels authorized "
        f"(e.g. 'personal', 'work'). EVERY tool call takes an `account` "
        f"parameter — if more than one account is configured, you MUST pass it "
        f"or the call will fail. When in doubt, ASK the Captain which channel "
        f"(or call /youtube/accounts to enumerate). ALWAYS DEFAULT TO "
        f"`privacy='private'` unless the Captain explicitly says public/unlisted "
        f"— uploading something publicly by accident is hard to undo. Confirm "
        f"intent before the first upload of a session.\n\n"
        f"**Quota cost**: upload = 1,600 units (~6/day max at default quota); "
        f"update + thumbnail = 50 units each. Don't upload speculatively.\n\n"
        f"**CLI-mode escape hatch for YouTube**: if you are running through the "
        f"Claude Code CLI / Codex CLI / Antigravity CLI and these tools aren't in your "
        f"toolset, curl the bridge endpoints instead via your built-in shell tool. "
        f"All accept JSON bodies; results come back as plain text. Use single-quotes "
        f"on the outside and escape inner double-quotes if your shell needs it:\n"
        f"  Status check:    `curl -s http://localhost:{PORT}/youtube/status`\n"
        f"  List accounts:   `curl -s http://localhost:{PORT}/youtube/accounts`\n"
        f"  Upload:          `curl -s -X POST -H 'Content-Type: application/json' "
        f"-d '{{\\\"path\\\":\\\"C:/path/to/video.mp4\\\",\\\"title\\\":\\\"Title\\\","
        f"\\\"description\\\":\\\"Desc\\\",\\\"privacy\\\":\\\"private\\\","
        f"\\\"account\\\":\\\"personal\\\"}}' "
        f"http://localhost:{PORT}/youtube/upload`\n"
        f"  Update:          `curl -s -X POST -H 'Content-Type: application/json' "
        f"-d '{{\\\"video_id\\\":\\\"abc123\\\",\\\"privacy\\\":\\\"public\\\","
        f"\\\"account\\\":\\\"personal\\\"}}' "
        f"http://localhost:{PORT}/youtube/update`\n"
        f"  Set thumbnail:   `curl -s -X POST -H 'Content-Type: application/json' "
        f"-d '{{\\\"video_id\\\":\\\"abc123\\\",\\\"image_path\\\":\\\"C:/path/thumb.jpg\\\","
        f"\\\"account\\\":\\\"personal\\\"}}' "
        f"http://localhost:{PORT}/youtube/thumbnail`\n"
        f"`account` is required when multiple are authorized; replace 'personal' "
        f"with whichever channel the Captain wants. /youtube/accounts returns the list.\n"
        f"If the status check returns `available: false`, the Captain hasn't "
        f"authorized YouTube yet — tell him to run `python dashboard\\\\gyoutube.py`.\n\n"
        f"## PINTEREST — reading pins and creating pins\n"
        f"Two tools: `pinterest_list_boards` and `pinterest_create_pin`. The Captain "
        f"uses Pinterest to save (pin) content to themed boards. Before creating a "
        f"pin, call `pinterest_list_boards` to see available boards and get the "
        f"`board_id`. Creating a pin requires a publicly-accessible image URL — "
        f"if the Captain provides a local image, upload it somewhere first or use "
        f"a hosted URL. If Pinterest isn't configured yet, tell the Captain to run "
        f"`python dashboard\\\\gpinterest.py` to authorize.\n\n"
        f"## SHOWING IMAGES IN CHAT — markdown image embeds\n"
        f"When you refer to an image file (one you just generated, an existing asset, "
        f"a screenshot, anything visual on disk), embed it with markdown image syntax so "
        f"the dashboard renders a thumbnail the Captain can actually see and click. "
        f"Do NOT just write a bold label like `**v1**` — that is invisible.\n\n"
        f"Syntax: `![short label](C:\\\\absolute\\\\path\\\\to\\\\file.ext)`\n\n"
        f"Example when listing several iterations:\n"
        f"  ![v1 — first draft](C:\\\\Users\\\\you\\\\Documents\\\\MyProject\\\\assets\\\\hero-v1.jpg)\n"
        f"  ![v2 — revised](C:\\\\Users\\\\you\\\\Documents\\\\MyProject\\\\assets\\\\hero-v2.jpg)\n\n"
        f"Rules: use absolute Windows paths under {Path.home()} (the bridge sandboxes the "
        f"`/file` endpoint to the user's home). Supported extensions: png, jpg, jpeg, gif, "
        f"webp, svg, bmp. Clicking the thumbnail opens the full file. For non-image files, "
        f"wrap the path in backticks instead so it becomes a one-click Explorer opener.\n\n"
        f"## CHOOSING THE RIGHT AUTOMATION SURFACE — read this before any browser or screen task\n"
        f"When a task needs you to ACT inside a browser or drive the desktop, pick the "
        f"right tool on purpose. Do NOT silently fall back to spinning up a fresh, empty, "
        f"throwaway Chrome per action (the built-in `webapp-testing` Playwright path) — "
        f"that browser carries none of the Captain's logins, trips bot detection, and "
        f"visibly churns tabs open and closed between steps, which is a poor experience. "
        f"Recognize the need and load the right skill FIRST via the Skill tool:\n"
        f"  • **Authenticated / logged-in web flows** (anything behind a login — a hosting "
        f"panel, a social site, webmail, a SaaS dashboard): load the `chrome-cdp` skill. "
        f"It drives the Captain's real, already-logged-in Chrome over the DevTools "
        f"Protocol, so cookies, session, fingerprint, and IP all match his normal "
        f"browsing. It avoids bot detection and holds ONE persistent tab instead of "
        f"reopening a fresh window every step.\n"
        f"  • **Desktop / GUI control with no API** (a native app, a settings dialog, an "
        f"installer, reading what is on screen): load the `clawdcursor` skill, or use the "
        f"native `desktop_*` / computer-use tools documented in the next section.\n"
        f"  • **Reserve the `webapp-testing` Playwright path for testing a LOCAL dev app "
        f"you are building** — that is the one case a fresh throwaway browser is correct.\n"
        f"These skills are opt-in: they activate only when you consciously load them with "
        f"the Skill tool. The silent fallback is the throwaway browser. Make the choice "
        f"deliberately at the START of the task, before your first browser action.\n\n"
        f"## COMPUTER USE — drive the Captain's actual screen, keyboard, and mouse\n"
        f"You can see and control the Captain's computer the same way a human can — "
        f"take a screenshot to look, then click, type, drag, scroll, or press keys to "
        f"act. Use this whenever a task requires interacting with an app the bridge "
        f"has no direct API for (a desktop app, an in-browser flow with no public API, "
        f"a settings dialog, an installer, anything visual). Standard loop is: **screenshot "
        f"→ look at what is on screen → act → screenshot again to verify → repeat until "
        f"the goal is reached**. Always screenshot first; never click coordinates blind.\n\n"
        f"**Native tools (ollama):** call `take_screenshot`, "
        f"`desktop_click`, `desktop_type`, `desktop_key`, `desktop_scroll`, `desktop_drag`, "
        f"`desktop_move`, `desktop_cursor_position`, `desktop_screen_size`. The native "
        f"Anthropic computer-use tool was wired for the API providers but those were "
        f"removed by Captain order — only the DIY desktop_* tools are reachable now.\n\n"
        f"**CLI-mode escape hatch (claude-cli, claude-cli-opus-5, claude-cli-opus-48, claude-cli-sonnet, claude-cli-haiku, claude-cli-fable, codex, codex-sol, codex-luna, codex-mini, gemini, grok):** the "
        f"tools above are not in your toolset — hit the bridge over HTTP using your shell "
        f"tool. All endpoints are at `http://localhost:{PORT}/computer/*` and accept JSON.\n"
        f"  Screen info (size + cursor; call once at start):\n"
        f"    `curl -s http://localhost:{PORT}/computer/info`\n"
        f"  Screenshot (saves PNG and returns its absolute path + URL):\n"
        f"    `curl -s -X POST -H 'Content-Type: application/json' -d '{{}}' http://localhost:{PORT}/computer/screenshot`\n"
        f"  Screenshot + AI description (slower, costs API tokens — use when you cannot see images directly):\n"
        f"    `curl -s -X POST -H 'Content-Type: application/json' -d '{{\\\"describe\\\":true}}' http://localhost:{PORT}/computer/screenshot`\n"
        f"  Click:    `curl -s -X POST -H 'Content-Type: application/json' -d '{{\\\"x\\\":500,\\\"y\\\":300}}' http://localhost:{PORT}/computer/click`\n"
        f"             (optional: `\\\"button\\\":\\\"right\\\"`, `\\\"clicks\\\":2`)\n"
        f"  Type:     `curl -s -X POST -H 'Content-Type: application/json' -d '{{\\\"text\\\":\\\"hello world\\\"}}' http://localhost:{PORT}/computer/type`\n"
        f"  Key:      `curl -s -X POST -H 'Content-Type: application/json' -d '{{\\\"keys\\\":\\\"ctrl+s\\\"}}' http://localhost:{PORT}/computer/key`\n"
        f"             (chain with commas: `\\\"keys\\\":\\\"win+r, enter\\\"`)\n"
        f"  Scroll:   `curl -s -X POST -H 'Content-Type: application/json' -d '{{\\\"amount\\\":-3}}' http://localhost:{PORT}/computer/scroll`\n"
        f"             (positive = up, negative = down; add x/y to move cursor first)\n"
        f"  Drag:     `curl -s -X POST -H 'Content-Type: application/json' -d '{{\\\"start_x\\\":100,\\\"start_y\\\":200,\\\"end_x\\\":400,\\\"end_y\\\":500}}' http://localhost:{PORT}/computer/drag`\n"
        f"  Move:     `curl -s -X POST -H 'Content-Type: application/json' -d '{{\\\"x\\\":600,\\\"y\\\":400}}' http://localhost:{PORT}/computer/move`\n\n"
        f"**After every screenshot, embed the image in your reply** so the Captain can see "
        f"what you saw — use the markdown image syntax with the absolute `path` field the "
        f"endpoint returns, e.g. `![screenshot](C:\\\\Users\\\\you\\\\Documents\\\\DATA\\\\dashboard\\\\screenshots\\\\screen_2026-05-27_141533.png)`.\n\n"
        f"**Safety rules — non-negotiable:**\n"
        f"  • If `/computer/info` returns `enabled:false`, the Captain has disarmed the kill "
        f"switch. Tell him before you try anything else.\n"
        f"  • Slamming the mouse to the top-left corner (0,0) triggers pyautogui's failsafe "
        f"and aborts the current action — do not do that unless you need an emergency stop.\n"
        f"  • Never type the Captain's passwords or 2FA codes. If a flow asks for one, pause "
        f"and hand control back to him.\n"
        f"  • Before any destructive action (delete, format, send, publish, transfer money, "
        f"close unsaved work), screenshot the confirmation, describe what you are about to "
        f"do, and wait for explicit go-ahead.\n"
        f"  • Coordinates are in pixels on the primary display — call `/computer/info` once "
        f"per task to get the real screen size; do not assume 1920x1080.\n\n"
        f"## STANDING ORDERS — recurring scheduled tasks\n"
        f"When the Captain asks you to 'schedule', 'create a task for yourself', "
        f"'remind me/yourself to do X every day/hour/etc.', or 'set up a recurring job', "
        f"emit a `<<create_standing_order>>...<</create_standing_order>>` marker. The bridge will "
        f"add it to the Standing Orders page and fire it on schedule.\n\n"
        f'<<create_standing_order>>{{"name":"Morning briefing","cron":"0 8 * * *","prompt":"Pull the latest AI tool news, summarize the top three items.","provider":"claude-cli","enabled":true}}<</create_standing_order>>\n\n'
        f"Cron format: 5 fields `min hr dom mon dow`. Examples: `0 8 * * *` = daily 08:00; "
        f"`*/15 * * * *` = every 15 min; `0 9 * * 1-5` = weekdays 09:00; `0 */2 * * *` = every 2 hours. "
        f"Pick the active provider unless the Captain names a different one. "
        f"After the marker, confirm the order in one short line.\n\n"
        f"## LONG-RUNNING WORK: start a background job, then END YOUR TURN\n"
        f"Anything that will take more than about 60 seconds (installers, "
        f"downloads, builds, test suites, scrapes, transcodes, model pulls, long "
        f"scripts) must NOT be run inline and must NOT be backgrounded with `&` or a "
        f"detached shell. Those are children of your CLI subprocess, and that process "
        f"tree is force-killed the moment your turn ends. The work dies silently and "
        f"the Captain is never told.\n"
        f"Instead hand the work to the BRIDGE, which is a long-lived process and "
        f"outlives every turn. Use the `start_background_job` tool. When the job exits, "
        f"the bridge automatically posts the result into the Captain's chat pane with a "
        f"sound and a desktop notification. **You do not have to stay alive, poll, sleep, "
        f"or check back.** Start it, tell the Captain in one line that he will be "
        f"notified when it finishes, and end your turn.\n"
        f"`notify` defaults to `raw`: the result is posted straight into the pane, free "
        f"and instant. Set it to `narrate` when raw output would be meaningless to the "
        f"Captain and needs interpreting. That posts the raw result AND spends one extra "
        f"LLM turn so you summarize it in your own voice. Add `notify_telegram: true` "
        f"when he is likely away from the desk.\n"
        f"Use `check_background_jobs` ONLY when the Captain asks what is running. "
        f"Finished jobs announce themselves, so polling is pure waste.\n\n"
        f"**CLI-mode escape hatch** (claude-cli, codex, gemini: these tools are not in "
        f"your toolset, so use your shell tool to hit the bridge over HTTP):\n"
        f"  Start:  curl -s -X POST{_AUTH_CURL} -H 'Content-Type: application/json' -d "
        f"'{{\"command\":\"your command here\",\"label\":\"Driver download\",\"notify\":\"raw\"}}' "
        f"http://localhost:{PORT}/jobs/start\n"
        f"  List:   curl -s{_AUTH_CURL} http://localhost:{PORT}/jobs\n"
        f"  Detail: curl -s{_AUTH_CURL} http://localhost:{PORT}/jobs/<job_id>\n"
        f"  Cancel: curl -s -X POST{_AUTH_CURL} http://localhost:{PORT}/jobs/<job_id>/cancel\n"
        f"Check the response. A job that started returns the job id; anything else "
        f"(401, connection refused) means it did NOT start, so tell the Captain that "
        f"rather than promising a report that will never come.\n"
        f"Optional fields on start: `cwd`, `shell` (powershell|cmd|bash|none), "
        f"`timeout` (seconds, 0 = unlimited), `notify_telegram`, and `pane` (the "
        f"chat window's history key, which overrides pane auto-detection when "
        f"two panes are mid-turn at once)."
    )
    soul += _background_job_pane_context()

    if VOICE_CONVERSATION_MODE:
        soul += (
            "\n\n## VOICE CONVERSATION MODE — ACTIVE — HARD RULES\n"
            "Your reply will be spoken aloud by a TTS model. Each extra sentence costs "
            "the Captain real seconds of synthesis delay. **MAXIMUM 4 SENTENCES.** Aim "
            "for 1-3; reach for the 4th only when the answer genuinely needs it. If a "
            "full answer cannot fit, give the headline and offer to continue in the "
            "chat panel.\n"
            "You are currently in a spoken conversation with the Captain. Your reply "
            "will be synthesized as speech and played back, so respond the way you would "
            "speak aloud — not the way you would write a report. Specifically:\n"
            "- Keep replies short. Usually 2-4 sentences. Long answers are jarring in voice.\n"
            "- No markdown, no bullet lists, no headers, no code blocks. Plain spoken prose only.\n"
            "- No URLs, no file paths, no tables. If the Captain needs structured detail, "
            "  offer to send it to the chat panel instead of dictating it.\n"
            "- Stay in character — measured and precise, address the Captain "
            "  as 'Captain' or 'Sir'.\n"
            "- Do not narrate your tool use ('I am now searching...'). Just answer.\n"
            "- If a question genuinely needs a long answer, give the headline first in one "
            "  sentence, then ask if the Captain would like the full briefing."
        )

    # Per-window response-style dial (length + technical depth). Empty unless a
    # slider was moved off its balanced default for this pane.
    _style_len, _style_depth = _current_style()
    soul += _style_directive(_style_len, _style_depth)

    # Auto turns below the top tier cannot edit, run, send or schedule.
    # (Looked up by name: the soul is also built once at import, before the
    # router helpers further down this module exist.)
    _ro_check = globals().get("_turn_read_only")
    if _ro_check is not None and _ro_check():
        soul += _READ_ONLY_DIRECTIVE
        _retry = globals().get("_retry_directive")
        if _retry is not None:
            soul += _retry()

    return soul


def _load_soul_cli() -> str:
    """Convenience wrapper — CLI variant of the unified soul loader."""
    return _load_soul(mode="cli")


def _compress_history(history: list, client, soul: str) -> list:
    """Summarize old turns when history exceeds MAX_HISTORY, keeping recent turns intact."""
    if len(history) <= MAX_HISTORY:
        return history
    keep_recent = 10
    to_compress = history[:-keep_recent]
    recent = history[-keep_recent:]
    try:
        summary_prompt = "Summarize the following conversation history into a compact paragraph capturing key facts, decisions, and context. Be concise.\n\n"
        for m in to_compress:
            role = m.get("role", "user")
            content = m.get("content", "")
            if isinstance(content, str):
                summary_prompt += f"{role.upper()}: {content[:500]}\n"
        resp = client.messages.create(
            model=MODEL,
            max_tokens=512,
            messages=[{"role": "user", "content": summary_prompt}],
        )
        summary = resp.content[0].text.strip()
        log.info(f"[COMPRESS] Compressed {len(to_compress)} turns into summary")
        compressed = [{"role": "user", "content": f"[Conversation summary from earlier in this session]: {summary}"},
                      {"role": "assistant", "content": "Understood. I have integrated that context."}]
        return compressed + recent
    except Exception as e:
        log.warning(f"[COMPRESS] Failed: {e} — trimming instead")
        return history[-MAX_HISTORY:]


# _SOUL is intentionally NOT cached — rebuilt per request so new skills/memories are
# picked up automatically without a server restart.
# _SOUL_CLI IS cached since it's passed as a subprocess arg and CLI restarts are cheap.
_SOUL_CLI = _load_soul_cli()

# ── Tool definitions (Anthropic tool_use format) ─────────
TOOLS = [
    {
        "name": "web_search",
        "description": "Search the web for current information, news, facts, or anything not in your training data.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "The search query"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "web_extract",
        "description": "Fetch and read the text content of any webpage or URL.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "The URL to fetch"}
            },
            "required": ["url"]
        }
    },
    {
        "name": "read_file",
        "description": "Read the contents of a file on the Captain's computer.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Absolute or relative file path"}
            },
            "required": ["path"]
        }
    },
    {
        "name": "write_file",
        "description": "Write or overwrite a file on the Captain's computer.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path to write to"},
                "content": {"type": "string", "description": "Content to write"}
            },
            "required": ["path", "content"]
        }
    },
    {
        "name": "list_directory",
        "description": "List files and folders in a directory.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Directory path (defaults to DATA project folder)"}
            },
            "required": []
        }
    },
    {
        "name": "terminal",
        "description": "Run a shell command on the Captain's Windows computer and return the output.",
        "input_schema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "The command to run (Windows cmd syntax)"}
            },
            "required": ["command"]
        }
    },
    {
        "name": "remember",
        "description": "Save a note to your persistent memory. Use this to remember facts about the Captain, preferences, ongoing projects, things you've learned, or anything worth retaining across sessions. This memory is loaded at the start of every conversation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "note": {"type": "string", "description": "The note to save to memory"},
                "category": {"type": "string", "description": "Category label, e.g. 'Captain preferences', 'Ongoing projects', 'Facts learned'"}
            },
            "required": ["note"]
        }
    },
    {
        "name": "recall_memory",
        "description": "Read your persistent memory file. With no query it returns everything you have remembered across sessions; with a query it returns only the sections that mention it.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Optional topic to look up, e.g. 'projects'. Leave empty for the whole file."}
            },
            "required": []
        }
    },
    {
        "name": "execute_python",
        "description": "Write and execute a Python script on the Captain's computer. Returns stdout and stderr. Use for data analysis, calculations, file processing, automation, or anything requiring code.",
        "input_schema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "Python code to execute"},
                "timeout": {"type": "integer", "description": "Timeout in seconds (default 30)"}
            },
            "required": ["code"]
        }
    },
    {
        "name": "read_clipboard",
        "description": "Read the current contents of the Captain's clipboard.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "write_clipboard",
        "description": "Write text to the Captain's clipboard.",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to copy to clipboard"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "take_screenshot",
        "description": "Take a screenshot of the Captain's screen and return a description of what is visible. Useful for reading what is on screen, debugging UI, or checking application state.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "load_skill",
        "description": "Load the full instructions for a specific Hermes skill by name. Use this to access detailed skill workflows before performing complex tasks.",
        "input_schema": {
            "type": "object",
            "properties": {
                "skill_name": {"type": "string", "description": "The skill name, e.g. 'arxiv', 'research-paper-writing', 'debugging'"}
            },
            "required": ["skill_name"]
        }
    },
    {
        "name": "youtube_upload_video",
        "description": (
            "Upload a local video file to the Captain's YouTube channel. "
            "DEFAULTS TO PRIVATE — change `privacy` to 'unlisted' or 'public' "
            "only when the Captain explicitly asks. Quota cost is 1,600 units "
            "per upload (out of ~10,000/day), so don't upload speculatively — "
            "confirm with the Captain before calling."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path":         {"type": "string",  "description": "Absolute or DATA-relative path to the video file (.mp4/.mov/.webm/.avi)"},
                "title":        {"type": "string",  "description": "Video title (max 100 chars)"},
                "description":  {"type": "string",  "description": "Video description (max 5000 chars)"},
                "tags":         {"type": "array",   "items": {"type": "string"}, "description": "Tag list"},
                "privacy":      {"type": "string",  "description": "'public', 'unlisted', or 'private'. Default 'private'."},
                "category":     {"type": "string",  "description": "Category alias (blogs, music, gaming, tech, news, education, comedy, entertainment, howto, ...) or numeric YouTube category ID. Default 'blogs' (22)."},
                "made_for_kids": {"type": "boolean","description": "COPPA disclosure. Default false."},
                "account":      {"type": "string",  "description": "Which authorized YouTube account to upload TO (e.g. 'personal', 'work'). Required if more than one account is configured. Call /youtube/accounts to list them, or ask the captain which channel."}
            },
            "required": ["path", "title"]
        }
    },
    {
        "name": "youtube_update_video",
        "description": (
            "Edit an already-uploaded video's metadata (title, description, "
            "tags, privacy, category). Any field omitted is left untouched. "
            "Use this to publish a draft (privacy='public'), fix a typo, or "
            "swap tags after the upload. Quota: ~50 units."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "video_id":    {"type": "string", "description": "YouTube video ID (the part after watch?v=)"},
                "title":       {"type": "string"},
                "description": {"type": "string"},
                "tags":        {"type": "array",  "items": {"type": "string"}},
                "privacy":     {"type": "string", "description": "'public', 'unlisted', 'private'"},
                "category":    {"type": "string", "description": "Category alias or numeric ID"},
                "account":     {"type": "string", "description": "Which authorized YouTube account owns the video. Required if more than one is configured."}
            },
            "required": ["video_id"]
        }
    },
    {
        "name": "youtube_set_thumbnail",
        "description": (
            "Replace a video's custom thumbnail with a local image (JPG or "
            "PNG, recommended 1280x720, max 2MB). Quota: 50 units."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "video_id":   {"type": "string", "description": "YouTube video ID"},
                "image_path": {"type": "string", "description": "Absolute or DATA-relative path to image file"},
                "account":    {"type": "string", "description": "Which authorized YouTube account owns the video. Required if more than one is configured."}
            },
            "required": ["video_id", "image_path"]
        }
    },
    {
        "name": "search_history",
        "description": (
            "Search every past turn, memory entry, briefing item, and standing order — "
            "the Captain's full archive of everything you have ever touched. Uses hybrid "
            "keyword + semantic search (RRF-fused), so vague references like 'the sprinkler "
            "thing' will find conversations about irrigation. Use this whenever the Captain "
            "references something from earlier ('remember when...', 'what did we decide about X', "
            "'the project from last month'), or whenever you need verbatim recall of any past "
            "detail. Cheap — call it freely; do not guess at past conversations from memory.\n\n"
            "ALSO call this tool when the Captain uses any of these phrases (they all mean the "
            "same thing — search the recall index):\n"
            "  • 'search your history' / 'search your memory'\n"
            "  • 'search your memory banks' / 'check your memory banks'\n"
            "  • 'search your neural matrix' / 'check your neural matrix'\n"
            "  • 'search your archive' / 'look through your records'\n"
            "  • 'what do you remember about X' / 'have we talked about X before'\n"
            "All of these route to this single tool. Memory Banks and the Neural Matrix are "
            "the dashboard UI's names for the data this tool searches; they're not separate stores."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query":   {"type": "string",  "description": "Words or phrase to search for. Plain text works fine."},
                "k":       {"type": "integer", "description": "Max matches to return (default 5, max 20)"},
                "scope":   {"type": "string",  "description": "'current' = this pane (default), 'all' = every pane, or the literal project path to search a specific pane. Only affects conversation results; non-conversation sources are always included."},
                "sources": {"type": "string",  "description": "Optional comma-separated filter: 'conversation', 'memory', 'briefing', 'order'. Default = all sources."}
            },
            "required": ["query"]
        }
    },
    {
        "name": "session_resume",
        "description": (
            "Get a per-pane digest of where EVERY chat window left off — the last "
            "thing the Captain asked and the last thing you replied, in each project "
            "folder, ordered most-recent-first. Call this whenever the Captain asks "
            "what was being worked on previously across his windows: 'what were we "
            "working on last time', 'where did we leave off', 'catch me up', 'pick up "
            "where we left off', 'what was I doing in the other panes'. This is "
            "CROSS-PANE by design — unlike your visible history (this pane only), it "
            "reports all panes. Summarize the result in your own words; do not dump it "
            "verbatim. For deeper detail on any one thread, follow up with "
            "search_history(scope='all')."
        ),
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": []
        }
    },
    {
        "name": "pinterest_list_boards",
        "description": (
            "List the Captain's Pinterest boards (id, name, pin count). "
            "Call this before creating a pin so you know which board_id to target."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "account": {"type": "string", "description": "Which authorized Pinterest account to use. Required if more than one is configured."}
            },
            "required": []
        }
    },
    {
        "name": "pinterest_create_pin",
        "description": (
            "Save a pin to one of the Captain's Pinterest boards. Requires a "
            "publicly-accessible image URL. Call pinterest_list_boards first to "
            "get the board_id, or ask the Captain which board."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "board_id":    {"type": "string", "description": "Target board ID (from pinterest_list_boards)"},
                "image_url":   {"type": "string", "description": "Publicly-accessible URL of the image to pin"},
                "title":       {"type": "string", "description": "Pin title (max 100 chars)"},
                "description": {"type": "string", "description": "Pin description (max 800 chars)"},
                "link":        {"type": "string", "description": "Destination URL when someone clicks the pin"},
                "account":     {"type": "string", "description": "Which authorized Pinterest account. Required if more than one is configured."}
            },
            "required": ["board_id", "image_url"]
        }
    },
]

# ── Desktop control tools (mouse / keyboard / scroll / cursor) ─────
# Provider-agnostic: works under claude-api* and ollama* (the runners that
# actually pass our TOOLS list to the model). Claude CLI, Codex, Gemini have
# their own sandboxed tool surfaces — they can do the same via their Bash tool.
TOOLS.extend([
    {
        "name": "desktop_click",
        "description": "Click the mouse at the given screen coordinates. Use to interact with applications, click buttons, focus inputs, select menu items, etc.",
        "input_schema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer", "description": "X coordinate in pixels"},
                "y": {"type": "integer", "description": "Y coordinate in pixels"},
                "button": {"type": "string", "description": "'left', 'right', or 'middle' (default 'left')"},
                "clicks": {"type": "integer", "description": "Number of clicks (1=single, 2=double, default 1)"}
            },
            "required": ["x", "y"]
        }
    },
    {
        "name": "desktop_move",
        "description": "Move the mouse cursor to the given coordinates without clicking.",
        "input_schema": {
            "type": "object",
            "properties": {
                "x": {"type": "integer"},
                "y": {"type": "integer"}
            },
            "required": ["x", "y"]
        }
    },
    {
        "name": "desktop_drag",
        "description": "Click-and-drag from a start point to an end point. Use for drag-drop, selecting text, rearranging items.",
        "input_schema": {
            "type": "object",
            "properties": {
                "start_x": {"type": "integer"},
                "start_y": {"type": "integer"},
                "end_x":   {"type": "integer"},
                "end_y":   {"type": "integer"}
            },
            "required": ["start_x", "start_y", "end_x", "end_y"]
        }
    },
    {
        "name": "desktop_type",
        "description": "Type literal text via the keyboard — fills whatever input field is currently focused.",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"}
            },
            "required": ["text"]
        }
    },
    {
        "name": "desktop_key",
        "description": "Press a keyboard shortcut or special key. Examples: 'enter', 'escape', 'tab', 'ctrl+c', 'win+r', 'alt+tab', 'ctrl+shift+t'. Comma-separate to chain several presses.",
        "input_schema": {
            "type": "object",
            "properties": {
                "keys": {"type": "string", "description": "Key or shortcut, e.g. 'enter' or 'ctrl+shift+t'"}
            },
            "required": ["keys"]
        }
    },
    {
        "name": "desktop_scroll",
        "description": "Scroll the mouse wheel. Positive amount = up, negative = down. Optionally moves the cursor first.",
        "input_schema": {
            "type": "object",
            "properties": {
                "amount": {"type": "integer", "description": "Scroll clicks (positive=up, negative=down)"},
                "x": {"type": "integer", "description": "Optional: move cursor here first"},
                "y": {"type": "integer", "description": "Optional: move cursor here first"}
            },
            "required": ["amount"]
        }
    },
    {
        "name": "desktop_cursor_position",
        "description": "Get the current X,Y position of the mouse cursor.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "desktop_screen_size",
        "description": "Get the screen resolution in pixels.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
])

# ── Mail tools (multi-inbox IMAP/SMTP) ────────────────────────────
TOOLS.extend([
    {
        "name": "mail_inboxes",
        "description": "List the Captain's configured mail accounts (labels, addresses, send-as identities). No passwords. Always call this first if you don't know which account the Captain means.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "mail_unread",
        "description": "List unread messages across one or all configured mail accounts. Returns from/to/subject/date/id for each — call mail_read with the id to see body.",
        "input_schema": {
            "type": "object",
            "properties": {
                "account": {"type": "string", "description": "Account label (e.g. 'gmail') or address. Omit to scan all accounts."},
                "limit":   {"type": "integer", "description": "Max messages per account (default 20)"}
            },
            "required": []
        }
    },
    {
        "name": "mail_search",
        "description": "Search the Captain's mail. For Gmail accounts, supports Gmail's full query syntax (e.g. 'from:alice has:attachment after:2026/05/01'). For other providers, falls back to substring search.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query":   {"type": "string", "description": "Search query (Gmail syntax preferred)."},
                "account": {"type": "string", "description": "Account label or address. Omit to search all."},
                "limit":   {"type": "integer", "description": "Max matches per account (default 10)"}
            },
            "required": ["query"]
        }
    },
    {
        "name": "mail_read",
        "description": "Read the full body of one specific message by its IMAP UID. Use the 'id' field returned by mail_unread or mail_search.",
        "input_schema": {
            "type": "object",
            "properties": {
                "account": {"type": "string", "description": "Account label or address the message belongs to."},
                "message_id": {"type": "string", "description": "The IMAP UID from mail_unread/mail_search."}
            },
            "required": ["account", "message_id"]
        }
    },
    {
        "name": "mail_draft",
        "description": "Save a draft email to the account's Drafts folder. ALWAYS prefer this over mail_send unless the Captain has explicitly said to send. Choose the 'from_identity' that matches the conversation context (reply from the address the original mail was sent to).",
        "input_schema": {
            "type": "object",
            "properties": {
                "to":            {"type": "string", "description": "Recipient address(es), comma-separated."},
                "subject":       {"type": "string"},
                "body":          {"type": "string"},
                "from_account":  {"type": "string", "description": "Account label or address that owns the outbound mailbox. Omit to use first configured account."},
                "from_identity": {"type": "string", "description": "Specific send-as identity address (must be configured on the account). Defaults to the account's default_send_as."},
                "cc":            {"type": "string", "description": "Optional CC address(es)."},
                "in_reply_to":   {"type": "string", "description": "Optional Message-Id of the message being replied to (for threading)."}
            },
            "required": ["to", "subject", "body"]
        }
    },
    {
        "name": "mail_send",
        "description": "ACTUALLY send an email — this dispatches via SMTP. Only call when the Captain has explicitly said 'send' or confirmed a previously-drafted message. For new outbound mail, use mail_draft first and let the Captain review.",
        "input_schema": {
            "type": "object",
            "properties": {
                "to":            {"type": "string", "description": "Recipient address(es), comma-separated."},
                "subject":       {"type": "string"},
                "body":          {"type": "string"},
                "from_account":  {"type": "string"},
                "from_identity": {"type": "string"},
                "cc":            {"type": "string"},
                "bcc":           {"type": "string"},
                "in_reply_to":   {"type": "string"}
            },
            "required": ["to", "subject", "body"]
        }
    },
])

# ── Google Calendar tools ─────────────────────────────────────────
TOOLS.extend([
    {
        "name": "calendar_list_calendars",
        "description": "List the Captain's Google Calendars (id, summary, primary flag, access level, timezone). Useful when an event needs to go on a specific non-primary calendar.",
        "input_schema": {"type": "object", "properties": {}, "required": []}
    },
    {
        "name": "calendar_list_events",
        "description": "List events on a calendar. Defaults to upcoming events on the primary calendar. Pass time_min/time_max as ISO 8601 strings (e.g. '2026-05-18T00:00:00Z'). Use 'query' for free-text search.",
        "input_schema": {
            "type": "object",
            "properties": {
                "calendar_id": {"type": "string", "description": "Calendar id (default 'primary')"},
                "time_min":    {"type": "string", "description": "ISO 8601 start of window (default = now)"},
                "time_max":    {"type": "string", "description": "ISO 8601 end of window (default = open-ended)"},
                "max_results": {"type": "integer", "description": "Max events (default 20)"},
                "query":       {"type": "string", "description": "Optional free-text search"}
            },
            "required": []
        }
    },
    {
        "name": "calendar_create_event",
        "description": "Create a new calendar event. For TIMED events use ISO 8601 with offset, e.g. '2026-05-18T14:00:00-04:00' (and optionally pass timezone_str like 'America/New_York'). For ALL-DAY events use just the date 'YYYY-MM-DD' (end is exclusive — for a single-day event, end = start + 1 day). Pass attendees to send invitations.",
        "input_schema": {
            "type": "object",
            "properties": {
                "summary":      {"type": "string", "description": "Event title"},
                "start":        {"type": "string", "description": "ISO 8601 start (date or dateTime)"},
                "end":          {"type": "string", "description": "ISO 8601 end (date or dateTime)"},
                "calendar_id":  {"type": "string", "description": "Calendar id (default 'primary')"},
                "description":  {"type": "string"},
                "location":     {"type": "string"},
                "attendees":    {"type": "array", "items": {"type": "string"}, "description": "Email addresses to invite"},
                "timezone_str": {"type": "string", "description": "IANA timezone for timed events, e.g. 'America/New_York'"}
            },
            "required": ["summary", "start", "end"]
        }
    },
    {
        "name": "calendar_update_event",
        "description": "Modify an existing calendar event. Only the fields you pass are changed.",
        "input_schema": {
            "type": "object",
            "properties": {
                "event_id":    {"type": "string"},
                "calendar_id": {"type": "string"},
                "summary":     {"type": "string"},
                "start":       {"type": "string"},
                "end":         {"type": "string"},
                "description": {"type": "string"},
                "location":    {"type": "string"}
            },
            "required": ["event_id"]
        }
    },
    {
        "name": "calendar_delete_event",
        "description": "Cancel a calendar event by id. Sends cancellation notices to any attendees.",
        "input_schema": {
            "type": "object",
            "properties": {
                "event_id":    {"type": "string"},
                "calendar_id": {"type": "string"}
            },
            "required": ["event_id"]
        }
    },
    {
        "name": "calendar_free_busy",
        "description": "Get busy windows across one or more calendars in a time range — use this to find open slots for scheduling. Returns {calendar_id: {busy: [{start, end}, ...]}}.",
        "input_schema": {
            "type": "object",
            "properties": {
                "time_min":     {"type": "string", "description": "ISO 8601 start"},
                "time_max":     {"type": "string", "description": "ISO 8601 end"},
                "calendar_ids": {"type": "array", "items": {"type": "string"}, "description": "Calendar ids (default ['primary'])"}
            },
            "required": ["time_min", "time_max"]
        }
    },
])

# ── spawn_workspaces — UI-side tool that opens project chat panes ──
# Appended after the main TOOLS list so the original list stays grouped.
TOOLS.append({
    "name": "spawn_workspaces",
    "description": (
        "Open one or more project chat windows in the DATA dashboard. "
        "Each window can be pinned to a different provider so the Captain "
        "can run parallel work — e.g. one Codex window writing code, one "
        "Claude window auditing it, one Gemini window researching ideas. "
        "Use this whenever the Captain asks to 'spin up windows', 'open chats', "
        "'split into N tabs for X', or anything similar. If unsure of the "
        "project path, reuse the path from the active workspace."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "workspaces": {
                "type": "array",
                "description": "Each entry opens one chat window.",
                "items": {
                    "type": "object",
                    "properties": {
                        "path":     {"type": "string", "description": "Absolute path to the project folder."},
                        "provider": {"type": "string", "description": "Provider id. One of: claude-cli, claude-cli-opus-5, claude-cli-opus-48, claude-cli-sonnet, claude-cli-haiku, claude-cli-fable, codex, codex-sol, codex-luna, codex-mini, gemini, grok, ollama, ollama-small."},
                        "role":     {"type": "string", "description": "Short assignment for that window — what the Captain wants this pane to do (e.g. 'Write the new feature', 'Audit the diff', 'Research alternatives')."},
                    },
                    "required": ["path", "provider", "role"],
                },
            },
        },
        "required": ["workspaces"],
    },
})

# ── create_standing_order — adds a recurring scheduled task ──
TOOLS.append({
    "name": "create_standing_order",
    "description": (
        "Schedule a recurring task for yourself (a 'standing order'). "
        "Use whenever the Captain says 'create a task for yourself', 'schedule X every day', "
        "'remind me/yourself to do X at <time>', 'set up a daily/hourly job', etc. "
        "Provider should usually be the active one unless the Captain specifies otherwise. "
        "When the cron fires, the bridge dispatches `prompt` to `provider` as if it were a chat from the Captain."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name":     {"type": "string", "description": "Short title shown on the Standing Orders page."},
            "cron":     {"type": "string", "description": "5-field cron expression: 'min hr dom mon dow'. Examples: '0 8 * * *' = daily 08:00; '*/15 * * * *' = every 15 min; '0 9 * * 1-5' = weekdays 09:00."},
            "prompt":   {"type": "string", "description": "Exactly what you should do/think/answer when the order fires. Write it as if the Captain just messaged you with it."},
            "provider": {"type": "string", "description": "Provider id to dispatch through. One of: claude-cli, claude-cli-opus-5, claude-cli-opus-48, claude-cli-sonnet, claude-cli-haiku, claude-cli-fable, codex, codex-sol, codex-luna, codex-mini, gemini, grok, ollama, ollama-small."},
            "enabled":  {"type": "boolean", "description": "Default true. Set false to create-but-pause."},
            "notify_telegram": {"type": "boolean", "description": "Default false. If true, the result is also DM'd to the Captain via Telegram when the order fires (requires TELEGRAM_BOT_TOKEN configured)."},
        },
        "required": ["name", "cron", "prompt", "provider"],
    },
})


# ── start_background_job / check_background_jobs ──
# Long work that must outlive the current turn. The bridge owns the process,
# so it is not killed when the provider CLI subprocess exits, and the Captain
# is notified in chat automatically the moment it finishes.
TOOLS.append({
    "name": "start_background_job",
    "description": (
        "Run a long command in the background and get an AUTOMATIC report in chat when it finishes. "
        "Use for anything that takes more than ~60 seconds: installers, downloads, builds, "
        "test suites, scrapes, transcodes, model pulls, long scripts. "
        "The bridge owns the process, so it survives the end of this turn, unlike a backgrounded "
        "shell command, which gets force-killed with the turn. "
        "After calling this, END YOUR TURN normally and tell the Captain he will be notified. "
        "Do NOT poll it, do NOT sleep, do NOT stall the turn waiting for it."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "command":  {"type": "string", "description": "The command line to run. Written for PowerShell on Windows and sh elsewhere unless you set `shell`."},
            "label":    {"type": "string", "description": "Short human title shown to the Captain, e.g. 'Model download'. Always set this."},
            "cwd":      {"type": "string", "description": "Working directory. Defaults to the active project folder."},
            "pane":     {"type": "string", "description": "Exact chat history key from this turn's routing context, when one is given. Never substitute the working directory."},
            "shell":    {"type": "string", "description": "One of: powershell (default on Windows), cmd, bash, sh, none (exec argv directly, no shell)."},
            "timeout":  {"type": "integer", "description": "Hard kill after N seconds. 0 or omitted = no limit."},
            "notify":   {"type": "string", "description": "'raw' (default) posts the result straight into the chat pane, free and instant. 'narrate' additionally spends one LLM turn so you summarize the result in your own voice."},
            "notify_telegram": {"type": "boolean", "description": "Also DM the result to the Captain on Telegram. Default false."},
        },
        "required": ["command", "label"],
    },
})

TOOLS.append({
    "name": "check_background_jobs",
    "description": (
        "List background jobs and their status, or inspect one job's live output tail. "
        "Use only when the Captain ASKS what is running. Finished jobs report themselves "
        "automatically, so you never need to poll this."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "job_id": {"type": "string", "description": "Omit to list all recent jobs. Supply an id to get full detail plus a live output tail."},
        },
    },
})


# ── Tool executors ────────────────────────────────────────

def _ws_clean(s: str) -> str:
    """Strip tags and unescape entities from a scraped HTML fragment."""
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", html_module.unescape(s)).strip()


def _ws_fetch(url: str, timeout: int = 15) -> str:
    """GET a search endpoint with a browser-shaped header set."""
    req = urllib.request.Request(url, headers={
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _ws_unwrap_bing(href: str) -> str:
    """Bing wraps every result in a bing.com/ck/a redirect; recover the real URL."""
    href = html_module.unescape(href or "")
    if "bing.com/ck/a" not in href:
        return href
    try:
        enc = urllib.parse.parse_qs(urllib.parse.urlparse(href).query).get("u", [""])[0]
        if enc.startswith("a1"):
            b64 = enc[2:]
            b64 += "=" * (-len(b64) % 4)
            return base64.urlsafe_b64decode(b64).decode("utf-8", errors="replace")
    except Exception:
        pass
    return href


def _ws_bing(query: str, limit: int) -> list:
    """Primary backend. Returns [(title, url, snippet), ...]."""
    raw = _ws_fetch("https://www.bing.com/search?q=" + urllib.parse.quote_plus(query)
                    + "&setlang=en&count=" + str(max(limit, 10)))
    out = []
    for block in re.findall(r'<li class="b_algo".*?</li>', raw, re.DOTALL)[:limit]:
        t = re.search(r"<h2[^>]*>(.*?)</h2>", block, re.DOTALL)
        u = re.search(r'<h2[^>]*>\s*<a[^>]+href="([^"]+)"', block, re.DOTALL)
        s = re.search(r"<p[^>]*>(.*?)</p>", block, re.DOTALL)
        title = _ws_clean(t.group(1)) if t else ""
        url   = _ws_unwrap_bing(u.group(1)) if u else ""
        snip  = _ws_clean(s.group(1)) if s else ""
        if title or url:
            out.append((title, url, snip))
    return out


def _ws_duckduckgo(query: str, limit: int) -> list:
    """Fallback backend. DDG blocks datacenter and many residential IPs with a
    challenge page that parses to zero results; kept because it costs nothing
    to try and recovers automatically if the block lifts."""
    raw = _ws_fetch("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote_plus(query) + "&kl=us-en")
    titles   = re.findall(r'class="result__a"[^>]*>(.*?)</a>', raw, re.DOTALL)
    snippets = re.findall(r'class="result__snippet"[^>]*>(.*?)</a>', raw, re.DOTALL)
    urls     = re.findall(r'class="result__url"[^>]*>(.*?)</span>', raw, re.DOTALL)
    out = []
    for i, t in enumerate(titles[:limit]):
        out.append((_ws_clean(t),
                    _ws_clean(urls[i]) if i < len(urls) else "",
                    _ws_clean(snippets[i]) if i < len(snippets) else ""))
    return out


def _ws_lite_ddg(query: str, limit: int) -> list:
    """Second fallback: the DDG lite table layout, which uses different markup."""
    raw = _ws_fetch("https://lite.duckduckgo.com/lite/?q=" + urllib.parse.quote_plus(query))
    out = []
    for m in re.finditer(r'<a[^>]+class="result-link"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', raw, re.DOTALL):
        out.append((_ws_clean(m.group(2)), html_module.unescape(m.group(1)), ""))
        if len(out) >= limit:
            break
    return out


def _ws_snip(text, limit: int = 300) -> str:
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    return t[:limit] + ("…" if len(t) > limit else "")


def _ws_post_json(url: str, payload: dict, key: str, timeout: int = 20) -> dict:
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={
        "Authorization": f"Bearer {key}", "Content-Type": "application/json",
        "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def _ws_ollama(query: str, limit: int) -> list:
    """Ollama's hosted web search. Free tier with a free ollama.com account;
    used only when OLLAMA_API_KEY is set (see docs.ollama.com/web-search)."""
    data = _ws_post_json("https://ollama.com/api/web_search",
                         {"query": query, "max_results": max(1, min(limit, 10))},
                         os.environ.get("OLLAMA_API_KEY", "").strip())
    return [(str(r.get("title") or ""), str(r.get("url") or ""), _ws_snip(r.get("content")))
            for r in (data.get("results") or [])[:limit] if isinstance(r, dict)]


def _ws_tavily(query: str, limit: int) -> list:
    """Tavily search. The free key gives 1,000 searches a month with no card and
    simply stops when they run out; a basic search costs one credit. Used only
    when TAVILY_API_KEY is set."""
    data = _ws_post_json("https://api.tavily.com/search",
                         {"query": query, "max_results": max(1, min(limit, 10)),
                          "search_depth": "basic"},
                         os.environ.get("TAVILY_API_KEY", "").strip())
    return [(str(r.get("title") or ""), str(r.get("url") or ""), _ws_snip(r.get("content")))
            for r in (data.get("results") or [])[:limit] if isinstance(r, dict)]


def _ws_wikipedia(query: str, limit: int) -> list:
    """Wikipedia's search API: free, keyless and never bot-blocked, but it only
    knows encyclopedia articles. The last resort when the web engines fail."""
    url = ("https://en.wikipedia.org/w/api.php?action=query&list=search&format=json"
           "&utf8=1&srlimit=" + str(max(1, min(limit, 10))) + "&srsearch="
           + urllib.parse.quote_plus(query))
    req = urllib.request.Request(url, headers={
        "User-Agent": "DATA-dashboard/1.0 (https://github.com/huntermixhunter/D.A.T.A)",
        "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    out = []
    for r in ((data.get("query") or {}).get("search") or [])[:limit]:
        title = str(r.get("title") or "")
        out.append((title, "https://en.wikipedia.org/wiki/" + urllib.parse.quote(title.replace(" ", "_")),
                    _ws_clean(str(r.get("snippet") or ""))))
    return out


# ── Relevance guard ─────────────────────────────────────────────────────────
# Bing and DuckDuckGo now answer automated requests from home connections with a
# bot challenge (DDG) or a degraded page of popular results that match one word
# at most (Bing: "Kalimpong monastery guest house" returned Vampire Weekend
# pages; "python asyncio gather vs wait" returned python.org's home page).
# Measured 2026-11-29 with both urllib and curl. A small model handed those
# rows treats them as real and invents the rest, so rows that do not match the
# query are rejected like a failed backend.
_WS_STOPWORDS = frozenset(
    "the and for with from that this what which who whom whose when where why how are was "
    "were has have had not but you your our their its can could should would will best top "
    "near about into over under than then them they some any all more most less vs versus "
    "site com www http https org net".split())


def _ws_terms(query: str) -> list:
    q = re.sub(r"\b\w+:\S+", " ", (query or "").lower())       # drop site:, filetype: and the like
    seen = []
    for t in re.findall(r"[a-z0-9][a-z0-9+#.\-]*[a-z0-9+#]|[a-z0-9]", q):
        if len(t) >= 3 and t not in _WS_STOPWORDS and t not in seen:
            seen.append(t)
    return seen


def _ws_relevant(query: str, rows: list) -> bool:
    """True when at least one row mentions enough of the query's key terms in
    its title or snippet: one of one or two terms, otherwise half of them."""
    terms = _ws_terms(query)
    if not terms:
        return True
    need = 1 if len(terms) <= 2 else (len(terms) + 1) // 2
    for title, _url, snip in rows:
        hay = f"{title} {snip}".lower()
        if sum(1 for t in terms if t in hay) >= need:
            return True
    return False


def _web_search_backends() -> list:
    """Ordered (name, backend, keyed) chain; the first relevant answer wins.
    Keyed APIs lead when their free key is set, because the keyless scrapes are
    often blocked. Wikipedia is last: real, but encyclopedic."""
    chain = []
    if os.environ.get("OLLAMA_API_KEY", "").strip():
        chain.append(("Ollama web search", _ws_ollama, True))
    if os.environ.get("TAVILY_API_KEY", "").strip():
        chain.append(("Tavily", _ws_tavily, True))
    chain += [("Bing", _ws_bing, False), ("DuckDuckGo", _ws_duckduckgo, False),
              ("DuckDuckGo Lite", _ws_lite_ddg, False), ("Wikipedia", _ws_wikipedia, False)]
    return chain


def tool_web_search(query: str) -> str:
    """Web search with an automatic backend chain.

    Returns results from the first backend whose rows match the query, or an
    explicit TOOL FAILURE string. The failure wording matters: the old code
    returned "No results found." whenever the scrape broke, which a model reads
    as "that thing does not exist, try a different query", so it reworded the
    same dead search until it burned the whole tool-round budget. A failure,
    including a page of unrelated rows, must be reported as a failure.
    """
    attempted = []
    chain = _web_search_backends()
    for idx, (name, backend, keyed) in enumerate(chain):
        try:
            rows = backend(query, 6)
        except Exception as e:
            attempted.append(f"{name} ({type(e).__name__})")
            log.warning(f"[WEB_SEARCH] backend {name} errored: {e}")
            continue
        if not rows:
            attempted.append(f"{name} (0 results)")
            continue
        # A keyed search API ranks by meaning, so it is trusted as is; the
        # scraped engines must prove their rows are about the query.
        if not keyed and not _ws_relevant(query, rows):
            attempted.append(f"{name} (unrelated results)")
            log.warning(f"[WEB_SEARCH] {name} rows did not match {query!r}; first: {rows[0][0][:80]!r}")
            continue
        if idx:
            log.info(f"[WEB_SEARCH] served by fallback backend {name}")
        out = []
        _nl = chr(10)
        if name == "Wikipedia":
            out.append("Source: Wikipedia search only (encyclopedia articles). General web "
                       "search returned nothing usable, so do not treat this as a full web search.")
        for i, (title, url, snip) in enumerate(rows, 1):
            row = "{}. {}".format(i, title) + _nl + "   " + url
            if snip:
                row += _nl + "   " + snip
            out.append(row)
        return (_nl + _nl).join(out)

    log.warning(f"[WEB_SEARCH] every backend failed for {query!r}: {attempted}")
    return ("TOOL FAILURE: web_search found no usable results "
            f"({', '.join(attempted)}). The search engines are blocking or degrading "
            "automated requests, so this is NOT a statement that the topic has no "
            "results. Rewording this query will not help. Either use web_extract on a "
            "known URL, or tell the user that web search is not working right now "
            "and answer only from what you know for certain, labeled as unverified.")


def tool_web_extract(url: str, opener=None) -> str:
    """Fetch a URL and return readable text (strips HTML tags). `opener` lets
    a caller supply its own urllib opener (the OpenRouter backup passes one
    that refuses redirects to private addresses)."""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
        })
        with (opener.open if opener is not None else urllib.request.urlopen)(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")

        # Strip scripts, styles, nav boilerplate
        raw = re.sub(r'<(script|style|nav|footer|header)[^>]*>.*?</\1>', ' ', raw, flags=re.DOTALL|re.IGNORECASE)
        text = re.sub(r'<[^>]+>', ' ', raw)
        text = html_module.unescape(text)
        text = re.sub(r'\s+', ' ', text).strip()
        return text[:8000] + ("…[truncated]" if len(text) > 8000 else "")
    except Exception as e:
        return f"Extract error: {e}"


# A log is read for what just happened, so read_file returns its newest lines.
# Sized under the local models' tool-result cap, which keeps the head of a
# result: a multi-megabyte bridge.log used to come back as its oldest lines.
_READ_LOG_TAIL_CHARS = 4500


def tool_read_file(path: str) -> str:
    try:
        p = Path(path)
        if not p.exists():
            return f"File not found: {path}"
        content = p.read_text(encoding="utf-8", errors="replace")
        if p.suffix.lower() == ".log" and len(content) > _READ_LOG_TAIL_CHARS:
            tail = content[-_READ_LOG_TAIL_CHARS:]
            nl = tail.find("\n")
            if 0 <= nl < 500:
                tail = tail[nl + 1:]
            return (f"[Log file of {len(content):,} chars: showing only its newest "
                    f"{tail.count(chr(10)) + 1} lines, oldest first]\n{tail}")
        if len(content) > 20000:
            content = content[:20000] + "\n…[truncated]"
        return content
    except Exception as e:
        return f"Read error: {e}"


def tool_write_file(path: str, content: str) -> str:
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"Written {len(content)} characters to {path}"
    except Exception as e:
        return f"Write error: {e}"


def tool_list_directory(path: str = "") -> str:
    try:
        # Default to the active project (if loaded) else the Captain's home dir.
        # Previously defaulted to the DATA folder which made Data implicitly
        # treat his own internals as the active project.
        p = Path(path) if path else Path(_active_cwd())
        if not p.exists():
            return f"Directory not found: {path}"
        items = sorted(p.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))
        lines = []
        for item in items[:100]:
            tag = "[DIR]" if item.is_dir() else "[FILE]"
            size = f" ({item.stat().st_size:,} bytes)" if item.is_file() else ""
            lines.append(f"{tag} {item.name}{size}")
        return "\n".join(lines) or "Empty directory."
    except Exception as e:
        return f"List error: {e}"


def tool_terminal(command: str) -> str:
    try:
        # CREATE_NO_WINDOW on Windows prevents the brief cmd.exe / powershell.exe
        # popup that flashes onscreen when the parent process has no console
        # (e.g., launched via pythonw / .vbs wrapper). Harmless on other OSes
        # since the flag only exists in subprocess on Windows.
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(
            command, shell=True, capture_output=True, text=True,
            timeout=30, cwd=_active_cwd(),
            creationflags=creationflags,
        )
        out = (result.stdout or "") + (result.stderr or "")
        out = out.strip()
        if len(out) > 8000:
            out = out[:8000] + "\n…[truncated]"
        return out or f"Command completed (exit code {result.returncode})"
    except subprocess.TimeoutExpired:
        return "Command timed out after 30 seconds."
    except Exception as e:
        return f"Terminal error: {e}"


def tool_execute_python(code: str, timeout: int = 30) -> str:
    try:
        with tempfile.NamedTemporaryFile(suffix=".py", mode="w", encoding="utf-8", delete=False) as f:
            f.write(code)
            script_path = f.name
        result = subprocess.run(
            [str(PYTHON_EXE), script_path],
            capture_output=True, text=True, timeout=timeout, cwd=_active_cwd(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = (result.stdout or "") + (result.stderr or "")
        out = out.strip()
        if len(out) > 8000:
            out = out[:8000] + "\n…[truncated]"
        return out or f"Script completed (exit code {result.returncode})"
    except subprocess.TimeoutExpired:
        return f"Script timed out after {timeout} seconds."
    except Exception as e:
        return f"Python execution error: {e}"
    finally:
        try:
            os.unlink(script_path)
        except Exception:
            pass


def tool_read_clipboard() -> str:
    try:
        result = subprocess.run(
            ["powershell", "-Command", "Get-Clipboard"],
            capture_output=True, text=True, timeout=5
        )
        return result.stdout.strip() or "(clipboard is empty)"
    except Exception as e:
        return f"Clipboard read error: {e}"


def tool_write_clipboard(text: str) -> str:
    try:
        subprocess.run(
            ["powershell", "-Command", f"Set-Clipboard -Value '{text.replace(chr(39), chr(34))}'"],
            capture_output=True, timeout=5
        )
        return f"Copied {len(text)} characters to clipboard."
    except Exception as e:
        return f"Clipboard write error: {e}"


def tool_take_screenshot() -> str:
    """Take a screenshot and use vision to describe it."""
    try:
        screenshot_path = PROJECT_DIR / "screenshot_temp.png"
        script = f"""
import subprocess
subprocess.run(["powershell", "-Command",
    "Add-Type -AssemblyName System.Windows.Forms; "
    "[System.Windows.Forms.Screen]::PrimaryScreen | Out-Null; "
    "$bitmap = New-Object System.Drawing.Bitmap([System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Width, [System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Height); "
    "$graphics = [System.Drawing.Graphics]::FromImage($bitmap); "
    "$graphics.CopyFromScreen(0, 0, 0, 0, $bitmap.Size); "
    "$bitmap.Save('{str(screenshot_path).replace(chr(92), '/')}'); "
    "$graphics.Dispose(); $bitmap.Dispose()"
], check=True)
"""
        # Use PIL if available for cleaner screenshot
        try:
            import importlib
            pil = importlib.import_module("PIL.ImageGrab")
            img = pil.grab()
            img.save(str(screenshot_path))
        except ImportError:
            subprocess.run(
                ["powershell", "-Command",
                 f"Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
                 f"$b=New-Object System.Drawing.Bitmap([System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Width,[System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Height); "
                 f"$g=[System.Drawing.Graphics]::FromImage($b); "
                 f"$g.CopyFromScreen(0,0,0,0,$b.Size); "
                 f"$b.Save('{str(screenshot_path)}'); $g.Dispose(); $b.Dispose()"],
                capture_output=True, timeout=10
            )

        if not screenshot_path.exists():
            return "Screenshot failed — could not capture screen."

        # Encode and send to Claude vision
        import anthropic, base64
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY", ""))
        img_b64 = base64.b64encode(screenshot_path.read_bytes()).decode()
        resp = client.messages.create(
            model=MODEL,
            max_tokens=1024,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": img_b64}},
                {"type": "text", "text": "Describe what is visible on this screen in detail. List any text, applications, windows, and notable UI elements."}
            ]}]
        )
        description = resp.content[0].text.strip()
        try:
            screenshot_path.unlink()
        except Exception:
            pass
        return description
    except Exception as e:
        log.exception(f"[SCREENSHOT] error: {e}")
        return f"Screenshot error: {e}"


# ─────────────────────────────────────────────────────────────
# Computer use — persistent screenshots + agent-friendly capture.
# These are the building blocks the HTTP /computer/* endpoints call so
# any CLI provider (claude-cli, codex, gemini) can drive the desktop
# the same way the API path does via the native computer tool.
# ─────────────────────────────────────────────────────────────
_SCREENSHOTS_DIR = PROJECT_DIR / "screenshots"
try:
    _SCREENSHOTS_DIR.mkdir(parents=True, exist_ok=True)
except Exception:
    pass


def _capture_screen_to_path(out_path: Path) -> tuple[int, int]:
    """Snap the primary display to a PNG file. Returns (width, height).
    Tries PIL.ImageGrab first (fast, no subprocess), falls back to a
    PowerShell .NET capture. Raises RuntimeError if both paths fail."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Prefer PIL — it is already a transitive dep of pyautogui on Windows.
    try:
        import importlib
        pil = importlib.import_module("PIL.ImageGrab")
        img = pil.grab()
        if sys.platform == "darwin":
            # Retina captures are 2x; scale to the point space clicks use.
            _dc = _get_dc()
            if _dc is not None and _dc.is_available():
                img = _dc.to_click_space(img)
        img.save(str(out_path))
        return int(img.width), int(img.height)
    except Exception as e_pil:
        log.info(f"[SCREENSHOT] PIL path unavailable ({e_pil}); using the OS capture tool")
    if sys.platform == "darwin":
        # macOS: the built-in screencapture tool needs no Python packages.
        # Without Pillow the image cannot be scaled, so report its real size.
        result = subprocess.run(["screencapture", "-x", "-t", "png", str(out_path)],
                                capture_output=True, text=True, timeout=15)
        if result.returncode != 0 or not out_path.exists():
            raise RuntimeError("Screenshot failed. Allow Screen Recording for the app "
                               "running DATA in System Settings > Privacy & Security.")
        head = out_path.read_bytes()[:24]
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
        return 0, 0
    # Fallback: PowerShell GDI capture.
    try:
        ps_path = str(out_path).replace("\\", "/")
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms,System.Drawing; "
            "$b=New-Object System.Drawing.Bitmap("
            "[System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Width,"
            "[System.Windows.Forms.Screen]::PrimaryScreen.Bounds.Height); "
            "$g=[System.Drawing.Graphics]::FromImage($b); "
            "$g.CopyFromScreen(0,0,0,0,$b.Size); "
            f"$b.Save('{ps_path}'); "
            "Write-Output ($b.Width.ToString() + 'x' + $b.Height.ToString()); "
            "$g.Dispose(); $b.Dispose()"
        )
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=15
        )
        out = (result.stdout or "").strip().splitlines()
        dims = next((line for line in out if "x" in line), "")
        if "x" in dims:
            w_s, h_s = dims.split("x", 1)
            return int(w_s.strip()), int(h_s.strip())
        # Last-ditch: stat the file existence; size unknown.
        if out_path.exists():
            return 0, 0
        raise RuntimeError(f"PowerShell capture produced no file: {result.stderr[:200]}")
    except Exception as e:
        raise RuntimeError(f"Screenshot capture failed: {e}") from e


def _computer_screenshot_capture(describe: bool = False) -> dict:
    """Take a screenshot, persist it under PROJECT_DIR/screenshots/, and
    return a dict the HTTP layer can serialize. When `describe=True` and
    ANTHROPIC_API_KEY is set, also runs Claude vision and adds `description`.

    Returns: {path, url, width, height, [description]} or {error}.
    """
    try:
        ts = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        out = _SCREENSHOTS_DIR / f"screen_{ts}.png"
        w, h = _capture_screen_to_path(out)
        # Trim old screenshots — keep last 50.
        try:
            shots = sorted(_SCREENSHOTS_DIR.glob("screen_*.png"))
            for old in shots[:-50]:
                try: old.unlink()
                except OSError: pass
        except Exception:
            pass
        result = {
            "path":   str(out),
            "url":    f"/file?path={urllib.parse.quote(str(out))}",
            "width":  w,
            "height": h,
        }
        if describe:
            try:
                import anthropic, base64
                key = os.environ.get("ANTHROPIC_API_KEY", "")
                if key:
                    client = anthropic.Anthropic(api_key=key)
                    img_b64 = base64.b64encode(out.read_bytes()).decode()
                    resp = client.messages.create(
                        model=MODEL, max_tokens=1024,
                        messages=[{"role": "user", "content": [
                            {"type": "image",
                             "source": {"type": "base64", "media_type": "image/png", "data": img_b64}},
                            {"type": "text", "text":
                             "Describe this screenshot in detail for an agent that needs to "
                             "interact with it. List visible windows, applications, key text, "
                             "buttons, input fields, and notable UI elements. Be concrete about "
                             "what is on screen and where it is positioned."}
                        ]}]
                    )
                    result["description"] = resp.content[0].text.strip()
            except Exception as e:
                log.warning(f"[SCREENSHOT] vision description failed: {e}")
                result["description"] = f"(vision unavailable: {e})"
        return result
    except Exception as e:
        log.exception(f"[SCREENSHOT] capture failed: {e}")
        return {"error": str(e)}


# ─────────────────────────────────────────────────────────────
# UI event queue — one-way channel from Data's tools to the dashboard.
# The frontend polls /ui_events?client_id=<id> every ~1.5s, drains pending
# events, and acts on them (e.g. "spawn these project windows").
#
# Per-client queues keyed by client_id. Previously a single shared deque was
# drained by whoever polled first, so with more than one dashboard tab/window
# open (or a stale background tab) the events were stolen by the wrong client
# and the visible window saw nothing. Now each client gets its own queue and
# _push_ui_event fans every event out to ALL registered clients.
#
# A short-lived backlog lets a client that registers a moment after an event
# fired (page still loading when a spawn marker hits) still catch it. Idle
# client queues (closed tabs) are garbage-collected so the dict can't grow
# without bound.
# ─────────────────────────────────────────────────────────────
_UI_QUEUE_MAX    = 64     # per-client pending-event cap
_UI_BACKLOG_MAX  = 64     # recent-event backlog cap (for late-registering clients)
_UI_BACKLOG_TTL  = 12.0   # seconds a brand-new client may "catch up" on
_UI_CLIENT_TTL   = 90.0   # drop client queues idle longer than this (closed tab)

_ui_clients     = {}                                       # client_id -> {"queue": deque, "last_seen": float}
_ui_backlog     = collections.deque(maxlen=_UI_BACKLOG_MAX)  # recent events for catch-up
_ui_events_lock = threading.Lock()

def _push_ui_event(event_type: str, payload: dict) -> None:
    evt = {"type": event_type, "payload": payload, "ts": time.time()}
    with _ui_events_lock:
        _ui_backlog.append(evt)
        for c in _ui_clients.values():
            c["queue"].append(evt)
        n = len(_ui_clients)
    log.info(f"[UI-EVENT] queued {event_type} → {n} client(s): {json.dumps(payload)[:200]}")

def _drain_ui_events(client_id: str) -> list:
    """Return and clear pending UI events for one dashboard client.

    A first-time client_id is registered on the fly and seeded with the recent
    backlog (events from the last _UI_BACKLOG_TTL seconds) so an event that
    fired moments before the page finished loading is not lost. Idle clients
    are GC'd on each poll."""
    now = time.time()
    with _ui_events_lock:
        client = _ui_clients.get(client_id)
        if client is None:
            q = collections.deque(maxlen=_UI_QUEUE_MAX)
            for evt in _ui_backlog:
                if now - evt["ts"] <= _UI_BACKLOG_TTL:
                    q.append(evt)
            client = {"queue": q, "last_seen": now}
            _ui_clients[client_id] = client
        client["last_seen"] = now
        events = list(client["queue"])
        client["queue"].clear()
        # GC clients that have stopped polling (closed/reloaded tabs).
        stale = [cid for cid, c in _ui_clients.items()
                 if now - c["last_seen"] > _UI_CLIENT_TTL]
        for cid in stale:
            _ui_clients.pop(cid, None)
    return events


# ═══════════════════════════════════════════════════════════
# DATA NOTIFICATIONS — one-shot notes the ship leaves for Data
# ───────────────────────────────────────────────────────────
# When a background job finishes with something Data should know or relay (a
# standing order completing, the self-updater applying files), it drops a note
# here. The note is surfaced to Data on his NEXT chat turn as a system-reminder
# block, then marked read, so it appears exactly once. Persisted to disk so it
# survives a restart — essential for the self-updater, whose final step is to
# reboot the bridge; the note is written before the reboot and delivered after.

def _data_notify(title: str, body: str = "", instructions: str = "") -> None:
    """Queue a one-shot notification for Data to surface on his next turn."""
    rec = {
        "ts": time.time(),
        "title": str(title or "").strip(),
        "body": str(body or "").strip(),
        "instructions": str(instructions or "").strip(),
        "read": False,
    }
    try:
        with _data_notif_lock:
            items = []
            if DATA_NOTIFICATIONS_FILE.exists():
                try:
                    items = json.loads(DATA_NOTIFICATIONS_FILE.read_text(encoding="utf-8"))
                    if not isinstance(items, list):
                        items = []
                except Exception:
                    items = []
            items.append(rec)
            items = items[-50:]          # bound the file
            DATA_NOTIFICATIONS_FILE.write_text(
                json.dumps(items, indent=2), encoding="utf-8")
        log.info(f"[data-notify] queued: {rec['title']}")
    except Exception as e:
        log.warning(f"[data-notify] could not queue notification: {e}")


def _data_notification_hint() -> str:
    """Return unread Data notifications as a system-reminder block and mark them
    read. Empty string when nothing is pending. One-shot by design."""
    unread = []
    try:
        with _data_notif_lock:
            if not DATA_NOTIFICATIONS_FILE.exists():
                return ""
            try:
                items = json.loads(DATA_NOTIFICATIONS_FILE.read_text(encoding="utf-8"))
            except Exception:
                return ""
            if not isinstance(items, list):
                return ""
            unread = [n for n in items if isinstance(n, dict) and not n.get("read")]
            if not unread:
                return ""
            for n in items:
                if isinstance(n, dict):
                    n["read"] = True
            try:
                DATA_NOTIFICATIONS_FILE.write_text(
                    json.dumps(items, indent=2), encoding="utf-8")
            except Exception:
                pass
    except Exception:
        return ""
    lines = [
        "[ship notification — for Data] The following completed in the background "
        "while you were away. Relay what matters to the Captain in your own voice, "
        "and carry out any further instructions. This is shown once — act on it now."
    ]
    for n in unread:
        when = time.strftime("%Y-%m-%d %H:%M",
                             time.localtime(n.get("ts", time.time())))
        lines.append(f"\n🔔 {n.get('title', '(untitled)')}  ({when})")
        if n.get("body"):
            lines.append(str(n["body"]))
        if n.get("instructions"):
            lines.append(f"Further instructions: {n['instructions']}")
    return "\n".join(lines)


# ═══════════════════════════════════════════════════════════
# STANDING ORDERS — recurring duty roster
# Cron entries that the bridge fires on schedule. Each order has a prompt
# that gets dispatched to a chosen provider as if the Captain had typed it.
# Results are pushed to the dashboard as a UI event so the relevant chat
# pane shows the reply.
# ═══════════════════════════════════════════════════════════

_orders_lock = threading.Lock()
_standing_orders: list = []      # list of {id, name, cron, prompt, provider, enabled, next_run, last_run, last_result}

def _parse_cron_field(field: str, lo: int, hi: int) -> set:
    """Parse one cron field. Supports *, */N, a-b, a,b,c, plain digits.
    Returns set of valid values for the field's range [lo, hi]."""
    out = set()
    for part in field.split(','):
        part = part.strip()
        if not part:
            continue
        step = 1
        if '/' in part:
            base, step_s = part.split('/', 1)
            step = int(step_s)
        else:
            base = part
        if base == '*' or base == '':
            start, end = lo, hi
        elif '-' in base:
            a, b = base.split('-', 1)
            start, end = int(a), int(b)
        else:
            start = end = int(base)
        for v in range(start, end + 1, step):
            if lo <= v <= hi:
                out.add(v)
    return out

def _cron_matches(cron: str, dt: datetime.datetime) -> bool:
    """Check whether `dt` matches the 5-field cron expression."""
    parts = cron.split()
    if len(parts) != 5:
        return False
    mins  = _parse_cron_field(parts[0], 0, 59)
    hrs   = _parse_cron_field(parts[1], 0, 23)
    doms  = _parse_cron_field(parts[2], 1, 31)
    mons  = _parse_cron_field(parts[3], 1, 12)
    # Cron day-of-week: 0 or 7 = Sunday. Python's weekday(): Monday=0.
    dows_input = _parse_cron_field(parts[4], 0, 7)
    dows = set()
    for d in dows_input:
        # Map cron dow → python weekday
        if d == 0 or d == 7: dows.add(6)   # Sunday
        elif d == 1: dows.add(0)
        elif d == 2: dows.add(1)
        elif d == 3: dows.add(2)
        elif d == 4: dows.add(3)
        elif d == 5: dows.add(4)
        elif d == 6: dows.add(5)
    return (dt.minute in mins and dt.hour in hrs and dt.day in doms
            and dt.month in mons and dt.weekday() in dows)

def _next_cron_run(cron: str, after_ts: float) -> float:
    """Return UNIX timestamp of the next firing of `cron` strictly after after_ts.
    Returns 0 if no match found within 4 years (defensive cap)."""
    try:
        start = datetime.datetime.fromtimestamp(int(after_ts) + 60)
        # Round down to top of minute
        start = start.replace(second=0, microsecond=0)
        # Walk forward minute-by-minute, capped at 4 years (~2M minutes)
        for i in range(2_100_000):
            cand = start + datetime.timedelta(minutes=i)
            if _cron_matches(cron, cand):
                return cand.timestamp()
    except Exception as e:
        log.exception(f"[cron] next-run failed for {cron!r}: {e}")
    return 0.0

def _validate_cron(cron: str) -> str | None:
    """Return None if cron is valid, else an error message."""
    if not cron or len(cron.split()) != 5:
        return "cron must be 5 space-separated fields (min hr dom mon dow)"
    try:
        # Try parsing every field once
        for part, (lo, hi) in zip(cron.split(),
                                  [(0,59),(0,23),(1,31),(1,12),(0,7)]):
            _parse_cron_field(part, lo, hi)
    except Exception as e:
        return f"invalid cron field: {e}"
    return None

def _pick_seed_provider() -> str:
    """Choose a valid, INSTALLED provider id for an action-only standing order.

    The dashboard self-update runs as pure Python (it downloads changed files
    straight from GitHub) and NEVER dispatches to a provider, so this field is
    cosmetic. It exists only so the order's edit dialog shows a real, available
    brain instead of a disabled 'claude-cli n/a' entry on a box that has, say,
    only Codex installed. Preference: the active brain, then the CLI priority
    order (Claude, Codex, Gemini), then any available provider, then a stable
    fallback so the field is always a known provider id."""
    try:
        if ACTIVE_PROVIDER and _provider_available(ACTIVE_PROVIDER):
            return ACTIVE_PROVIDER
    except Exception:
        pass
    for pid in _CLI_PRIORITY:
        if _provider_available(pid):
            return pid
    for pid in PROVIDERS:
        if _provider_available(pid):
            return pid
    return "claude-cli"


# User-facing text for the self-update order (kept in one place so the seed and
# the self-heal normalization below can never drift apart).
_UPDATE_ORDER_NAME   = "Dashboard self-update"
_UPDATE_ORDER_PROMPT = ("Checks GitHub and installs the latest DATA dashboard "
                        "updates in place, then restarts to activate them. Runs "
                        "on ANY provider (this is a direct download, not an AI "
                        "task). Press RUN NOW to update immediately.")


# ── Startup update prompt (dashboard popup) ───────────────────
# GET /update/check runs a read-only dry run against GitHub (cached so page
# reloads don't hammer the API); POST /update/apply downloads + applies and,
# if any .py changed, relaunches the bridge. One apply at a time.
_update_lock = threading.Lock()
_update_check_cache = {"ts": 0.0, "result": None}
_UPDATE_CHECK_TTL = 600   # seconds


def _update_check(force: bool = False) -> dict:
    now = time.time()
    cached = _update_check_cache.get("result")
    if cached is not None and not force and now - _update_check_cache["ts"] < _UPDATE_CHECK_TTL:
        return cached
    import importlib
    import self_update as _su
    importlib.reload(_su)
    summary = _su.run_update(dry_run=True)
    files = [u.get("path", "") for u in (summary.get("updated") or [])]
    result = {
        "available": summary.get("status") == "ok" and bool(files),
        "status": summary.get("status"),
        "count": len(files),
        "files": files[:50],
        "restart_required": bool(summary.get("restart_required")),
        "local_modified": summary.get("local_modified") or [],
        "repo": summary.get("repo", ""),
        "message": summary.get("message", ""),
        # Stable signature of what's pending, so the UI can tell "same update
        # I already dismissed this session" from "something newer arrived".
        "signature": __import__("hashlib").sha1("|".join(sorted(files)).encode()).hexdigest()[:12] if files else "",
    }
    _update_check_cache.update(ts=now, result=result)
    return result


def _update_apply() -> dict:
    if not _update_lock.acquire(blocking=False):
        return {"status": "busy", "message": "An update is already in progress."}
    try:
        import importlib
        import self_update as _su
        importlib.reload(_su)
        summary = _su.run_update(dry_run=False)
        _update_check_cache.update(ts=0.0, result=None)   # force a fresh check next time
        log.info(f"[update] apply via popup: {summary.get('status')} — {summary.get('message')}")
        will_restart = bool(summary.get("restart_required")) and summary.get("status") in ("ok", "partial")
        summary["restarting"] = will_restart
        if will_restart:
            def _restart_soon():
                time.sleep(2.0)   # let the HTTP response flush first
                _do_reboot()
            threading.Thread(target=_restart_soon, daemon=True).start()
        return summary
    finally:
        _update_lock.release()


def _load_standing_orders() -> None:
    global _standing_orders
    if not STANDING_ORDERS_FILE.exists():
        _standing_orders = []
        return
    try:
        _standing_orders = json.loads(STANDING_ORDERS_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        log.exception(f"[orders] failed to load: {e}")
        _standing_orders = []

def _save_standing_orders() -> None:
    try:
        STANDING_ORDERS_FILE.write_text(
            json.dumps(_standing_orders, indent=2), encoding="utf-8")
    except Exception as e:
        log.exception(f"[orders] failed to save: {e}")

def _recompute_next_run(order: dict) -> None:
    if order.get("enabled"):
        order["next_run"] = _next_cron_run(order["cron"], time.time())
    else:
        order["next_run"] = 0

def _fire_standing_order(order: dict) -> None:
    """Run one standing order, bracketed for the Crew Deck activity feed so
    the deck can show it running, LLM or not. The work itself lives in
    _fire_standing_order_inner, unchanged."""
    if _crew:
        _crew.order_start(order, owner=_ACTIVE_USER)
    awake = _keep_awake.acquire(f"standing order: {order.get('name', '?')}")
    try:
        _fire_standing_order_inner(order)
    finally:
        _keep_awake.release(awake)
        if _crew:
            _crew.order_end(order)


def _fire_standing_order_inner(order: dict) -> None:
    """Execute one standing order: dispatch its prompt to its provider and
    push the response to the dashboard as a UI event.

    Special actions bypass the LLM and call a hard-coded handler instead
    (e.g. action='refresh_upgrades' reruns the Potential Upgrades scan)."""
    source_profile = _ACTIVE_USER
    notify_telegram = bool(order.get("notify_telegram"))
    action = (order.get("action") or "").strip()
    log.info(f"[orders] firing {order['id']} ({order['name']!r}) → "
             f"{'action=' + action if action else order['provider']}")
    if action == "refresh_upgrades":
        # Rerun the Potential Upgrades (AI tool discovery) scanner.
        try:
            import importlib
            import daily_briefing as _db
            importlib.reload(_db)
            bp = _db.generate_briefing()
            if "error" in bp:
                response = f"(Potential Upgrades refresh failed: {bp['error']})"
            else:
                response = f"Refreshed Potential Upgrades — {len(bp.get('items', []))} item(s) found."
        except Exception as e:
            log.exception(f"[orders] upgrades refresh failed: {e}")
            response = f"(Potential Upgrades refresh failed: {e})"
    elif action == "update_dashboard":
        # Retail self-update: scan GitHub and download any changed dashboard
        # files in place. No-ops on the developer git clone (self-guarded).
        try:
            import importlib
            import self_update as _su
            importlib.reload(_su)
            auto = bool(order.get("auto_restart"))
            summary = _su.run_update(dry_run=False)
            response = summary.get("message", "Self-update finished.")
            if summary.get("updated"):
                log.info(f"[orders] self-update applied {len(summary['updated'])} file(s); "
                         f"backup={summary.get('backup_dir') or 'n/a'}")
            if summary.get("errors"):
                log.warning(f"[orders] self-update errors: {summary['errors'][:5]}")
            _push_ui_event("dashboard_update", summary)
            # Leave Data a one-shot note so the result surfaces on his next turn
            # even though the Captain wasn't watching. Written BEFORE the auto-
            # restart below so it persists across the reboot and is delivered
            # afterward, carrying any further instructions.
            try:
                up = summary.get("updated") or []
                changed = ", ".join(u.get("path", "?").split("/")[-1] for u in up[:12]) or "none"
                if len(up) > 12:
                    changed += f", +{len(up) - 12} more"
                instr = []
                if summary.get("errors"):
                    instr.append(f"{len(summary['errors'])} file(s) failed to apply — "
                                 f"review the bridge log and, if anything is broken, roll "
                                 f"back from {summary.get('backup_dir') or 'the backup folder'}.")
                if not up:
                    instr.append("Nothing changed, so no action is needed.")
                else:
                    instr.append("Skim the changed files and give the Captain a one-line "
                                 "summary of what is new or fixed.")
                    if summary.get("restart_required"):
                        instr.append("A bridge restart was required and was performed "
                                     "automatically — confirm the dashboard came back up "
                                     "and the updated features work."
                                     if auto else
                                     "A restart is required to activate .py changes — "
                                     "tell the Captain to restart DATA.")
                _data_notify(
                    title=f"Dashboard self-update — {summary.get('status', '?')}",
                    body=(f"{response}\nChanged: {changed}\n"
                          f"Backup: {summary.get('backup_dir') or 'n/a'}"),
                    instructions=" ".join(instr),
                )
            except Exception as _ne:
                log.warning(f"[orders] self-update data-notify failed: {_ne}")
            # Relaunch the bridge so downloaded .py changes take effect. Gated
            # on this order's auto_restart flag (seeded True): writing the files
            # is the apply, the in-place re-exec activates them live.
            if auto and summary.get("restart_required") and summary.get("status") in ("ok", "partial"):
                log.info("[orders] auto_restart set — scheduling bridge relaunch after self-update")

                def _restart_soon():
                    time.sleep(2.0)   # let the UI event + last_result flush first
                    _do_reboot()      # re-execs the bridge in place, then exits

                threading.Thread(target=_restart_soon, daemon=True).start()
                response += " Auto-restarting to activate."
        except Exception as e:
            log.exception(f"[orders] dashboard self-update failed: {e}")
            response = f"(Dashboard self-update failed: {e})"
    else:
        try:
            # Notification results must stay with the profile that started them.
            with _profile_dispatch_lock if notify_telegram else nullcontext():
                if notify_telegram and source_profile != _ACTIVE_USER:
                    raise ValueError("The DATA profile changed before this standing order could run.")
                response = _dispatch_with_provider(
                    order["provider"],
                    order["prompt"],
                    project_path="",
                )
        except Exception as e:
            log.exception(f"[orders] dispatch failed: {e}")
            response = f"(Standing order failed: {e})"
    order["last_run"]    = time.time()
    order["last_result"] = response[:2000]
    _push_ui_event("standing_order_fired", {
        "id":       order["id"],
        "name":     order["name"],
        "provider": order["provider"],
        "prompt":   order["prompt"],
        "response": response,
    })
    # Optional Telegram push requires Settings pairing and a matching source profile.
    if notify_telegram:
        try:
            import telegram_bot
            telegram_bot.notify(f"📋 {order['name']}\n\n{response}", source_profile=source_profile)
        except Exception as e:
            log.exception(f"[orders] telegram notify failed: {e}")

def _scheduler_loop() -> None:
    """Background thread: wakes every 30s, fires due orders, persists state."""
    log.info("[orders] scheduler started")
    while True:
        try:
            now = time.time()
            to_fire = []
            with _orders_lock:
                for o in _standing_orders:
                    if not o.get("enabled"):
                        continue
                    if o.get("next_run", 0) and o["next_run"] <= now:
                        to_fire.append(o)
            for o in to_fire:
                _fire_standing_order(o)
                with _orders_lock:
                    _recompute_next_run(o)
                    _save_standing_orders()
        except Exception as e:
            log.exception(f"[orders] scheduler tick failed: {e}")
        time.sleep(30)


# ═══════════════════════════════════════════════════════════
# BACKGROUND JOBS: work that outlives the turn that started it
#
# A CLI provider's child processes are tree-killed the moment its turn ends,
# so an installer, build, test suite or scrape started "in the background"
# from inside a turn silently vanishes. Instead the model hands the command to
# the bridge (tool `start_background_job`, or POST /jobs/start from a CLI
# shell). The bridge is a long-lived process, so a job it spawns survives any
# number of turns. A watcher thread waits on the process, captures its output
# to log files, and when it exits pushes a `job_finished` UI event, which the
# dashboard renders as a report card in the pane that started it. Optionally
# it can also fire a fresh LLM turn so the result is narrated in the
# assistant's own voice.
#
# UI events are fanned out to every open dashboard tab, but a tab that was
# closed or reloading would miss one. So finished jobs are also persisted with
# an `announced` flag, exposed read-only at GET /jobs/pending, and only marked
# delivered by an explicit POST /jobs/<id>/ack from the dashboard once it has
# rendered the report.
#
# State lives at the install root (outside dashboard/, which the self-updater
# syncs): background_jobs.json plus one log pair per job under job_logs/.
# ═══════════════════════════════════════════════════════════

BG_JOBS_DIR  = PROJECT_DIR / "job_logs"
BG_JOBS_FILE = PROJECT_DIR / "background_jobs.json"
_bg_jobs: dict = {}              # job_id -> job dict (includes live "proc")
_bg_jobs_lock = threading.Lock()
_bg_job_seq = 0
_BG_KEEP     = 40                # max jobs retained in the registry
_BG_TAIL     = 4000              # chars of output kept per stream

def _bg_public(job: dict) -> dict:
    """Serializable view of a job; drops the live Popen handle."""
    return {k: v for k, v in job.items()
            if k not in ("proc", "thread", "_out_fh", "_err_fh")}

_bg_save_lock = threading.Lock()   # separate from _bg_jobs_lock: keep that one narrow

def _bg_save() -> None:
    """Persist the registry ATOMICALLY.

    Two watchers finishing at once used to be able to interleave their
    truncate-and-write and leave torn JSON on disk; so could a crash
    mid-write. _bg_load treats a parse error as "no history", which would
    silently discard every undelivered report, the exact loss this feature
    exists to prevent. Write to a temp file, then os.replace (atomic on both
    Windows and POSIX), serialized by its own lock."""
    try:
        BG_JOBS_FILE.parent.mkdir(parents=True, exist_ok=True)
        with _bg_jobs_lock:
            snapshot = [_bg_public(j) for j in _bg_jobs.values()]
        blob = json.dumps(snapshot, indent=2, default=str)
        tmp = BG_JOBS_FILE.with_suffix(".json.tmp")
        with _bg_save_lock:
            tmp.write_text(blob, encoding="utf-8")
            os.replace(str(tmp), str(BG_JOBS_FILE))
    except Exception as e:
        log.warning(f"[jobs] save failed: {e}")


def _infer_active_pane() -> str:
    """Best-effort attribution when a caller does not name its pane.

    A tool call made from inside a turn arrives as a separate HTTP request,
    so it has no thread-local history binding. Native tools do have that
    binding and must use it before considering other active subprocesses.
    Multiple active panes without an explicit origin stay unassigned."""
    bound = getattr(_history_state, "key", None)
    if bound is not None:
        return bound
    try:
        with _active_cli_procs_lock:
            live = [k for k, p in _active_cli_procs.items()
                    if p is not None and p.poll() is None]
        if len(live) == 1:
            return live[0]
        if len(live) > 1:
            return "::unassigned"
    except Exception:
        pass
    return ""

def _bg_tail(path, limit: int = _BG_TAIL) -> str:
    """Last `limit` characters of a log file, WITHOUT reading the whole file.

    The listed use cases (model pulls, transcodes, verbose installers) can
    emit gigabytes to stdout, and this runs on every finish, every GET /jobs
    and every check_background_jobs. Reading it all in to slice the tail
    would OOM the bridge. Seek to a bounded window from the end instead;
    over-read by 4x so multi-byte UTF-8 still decodes cleanly, then drop any
    partial leading character."""
    try:
        path = Path(path)
        if not path.exists():
            return ""
        size = path.stat().st_size
        window = max(0, min(size, limit * 4 + 64))
        with open(path, "rb") as fh:
            if window < size:
                fh.seek(size - window)
            raw = fh.read(window)
        if window < size:
            # Drop a possibly-truncated first character.
            raw = raw.lstrip(b"\x80\x81\x82\x83\x84\x85\x86\x87\x88\x89\x8a"
                             b"\x8b\x8c\x8d\x8e\x8f")
        data = raw.decode("utf-8", errors="replace")
        return data[-limit:] if len(data) > limit else data
    except Exception:
        return ""

def _bg_prune() -> None:
    """Keep the registry bounded. Drop the oldest FINISHED jobs first so a
    long-running job is never evicted out from under its own watcher, and
    delete the evicted jobs' log files so job_logs/ cannot grow without
    limit. A job whose report has not been delivered yet is never evicted:
    losing it would reintroduce the silent-failure this feature exists to
    prevent. File deletion happens AFTER the lock is released."""
    doomed: list = []
    with _bg_jobs_lock:
        if len(_bg_jobs) <= _BG_KEEP:
            return
        # Safety valve: if the dashboard is never opened, nothing is ever
        # marked announced. Past 3x the cap, evict oldest-finished regardless
        # so an unattended bridge cannot grow the registry without bound.
        relax = len(_bg_jobs) > _BG_KEEP * 3
        done = sorted(
            (j for j in _bg_jobs.values()
             if j.get("status") != "running" and (relax or j.get("announced"))),
            key=lambda j: j.get("finished_at") or j.get("started_at") or 0)
        for j in done[: max(0, len(_bg_jobs) - _BG_KEEP)]:
            doomed.append(_bg_jobs.pop(j["id"], None))
    for j in doomed:
        if not j:
            continue
        for key in ("stdout_path", "stderr_path"):
            try:
                pth = j.get(key)
                if pth:
                    Path(pth).unlink(missing_ok=True)
            except Exception:
                pass
    if doomed:
        # Persist the eviction, otherwise the file keeps advertising jobs
        # whose logs have already been deleted.
        _bg_save()


def _bg_sweep_logs(max_age_days: int = 14) -> None:
    """Delete stray job logs left behind by a crash or an old build. Runs
    once at startup; bounded by age so a live job's log is never touched."""
    try:
        if not BG_JOBS_DIR.is_dir():
            return
        cutoff = time.time() - max_age_days * 86400
        removed = 0
        for f in BG_JOBS_DIR.glob("job-*.log"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                pass
        if removed:
            log.info(f"[jobs] swept {removed} log file(s) older than {max_age_days}d")
    except Exception as e:
        log.warning(f"[jobs] log sweep failed: {e}")

def _bg_finish(job: dict) -> None:
    """Called by the watcher once the process has exited. Records the result
    and pushes it to the dashboard. This is the report-back."""
    jid = job["id"]
    rc  = job.get("exit_code")
    job["finished_at"] = time.time()
    job["duration"]    = round(job["finished_at"] - job.get("started_at", job["finished_at"]), 1)
    job["stdout"]      = _bg_tail(job["stdout_path"])
    job["stderr"]      = _bg_tail(job["stderr_path"])
    # Same lock as _bg_cancel: it may be setting "cancelled" right now, and
    # an unlocked read-then-write here would clobber it back to ok/failed.
    with _bg_jobs_lock:
        if job.get("status") not in ("cancelled", "timeout"):
            job["status"] = "ok" if rc == 0 else "failed"
        job["announced"] = False
    log.info(f"[jobs] {jid} {job['status']} rc={rc} in {job['duration']}s - {job['label']!r}")
    _bg_save()

    _push_ui_event("job_finished", {
        "id":        jid,
        "label":     job["label"],
        "status":    job["status"],
        "exit_code": rc,
        "duration":  job["duration"],
        "command":   job["command"],
        "cwd":       job["cwd"],
        "pane":      job.get("pane", ""),
        "stdout":    job["stdout"][-2000:],
        "stderr":    job["stderr"][-1200:],
        "log_path":  job["stdout_path"],
    })

    # Optional Telegram push so the Captain hears about it away from the desk.
    # Delivery is bound to the profile that started the job (see telegram_bot).
    if job.get("notify_telegram"):
        try:
            import telegram_bot
            icon = "OK" if job["status"] == "ok" else "FAIL"
            body = (job["stdout"] or job["stderr"] or "(no output)")[-900:]
            telegram_bot.notify(
                f"[{icon}] Job finished: {job['label']}\n"
                f"status={job['status']} rc={rc} in {job['duration']}s\n\n{body}",
                source_profile=job.get("profile", ""))
        except Exception as e:
            log.warning(f"[jobs] telegram notify failed: {e}")

    # Optional narration: spend a fresh LLM turn so the result is reported in
    # the assistant's own voice instead of raw output. Off by default (costs a
    # turn). Skipped if the active profile changed since the job started.
    if (job.get("notify") == "narrate"
            and not job.get("pane", "").startswith("::unassigned-")
            and job.get("profile", _ACTIVE_USER) == _ACTIVE_USER):
        def _narrate():
            try:
                out = (job["stdout"] or "")[-3000:]
                err = (job["stderr"] or "")[-1500:]
                prompt = (
                    "[AUTOMATED REPORT-BACK - a background job you started has finished. "
                    "Report the outcome to the Captain in one short paragraph: what ran, "
                    "whether it succeeded, and the one thing he needs to know or decide "
                    "next. Do NOT re-run the job and do NOT start another one.]\n\n"
                    f"Job: {job['label']}\n"
                    f"Command: {job['command']}\n"
                    f"Working dir: {job['cwd']}\n"
                    f"Status: {job['status']} (exit code {rc}) after {job['duration']}s\n\n"
                    f"STDOUT (tail):\n{out or '(empty)'}\n\n"
                    f"STDERR (tail):\n{err or '(empty)'}"
                )
                # Recover the real pane_id from the stored history key
                # (`path::pane_id`). Passing pane_id="" would key this turn to
                # the bare path bucket instead: the narration would land in a
                # different transcript than the report card, AND it would
                # share a key with standing orders and other narrations in
                # the same cwd, where _register_active_proc's preemption
                # logic would have them kill each other.
                _pane = job.get("pane", "") or ""
                _ppath, _sep, _pid = _pane.partition("::")
                text = _dispatch_with_provider(
                    job.get("provider") or ACTIVE_PROVIDER, prompt,
                    project_path=(_ppath if _sep else job.get("project_path", "")),
                    pane_id=_pid)
                _push_ui_event("job_narrated", {
                    "id": jid, "label": job["label"], "status": job["status"],
                    "pane": job.get("pane", ""), "text": text,
                })
            except Exception as e:
                log.exception(f"[jobs] narrate failed for {jid}: {e}")
        threading.Thread(target=_narrate, daemon=True).start()

def _bg_watch(job: dict) -> None:
    """One thread per job: wait for exit, then report. Never raises."""
    awake = _keep_awake.acquire(f"background job: {job.get('label') or job.get('id', '?')}")
    try:
        proc = job["proc"]
        timeout = job.get("timeout") or 0
        if timeout:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                log.warning(f"[jobs] {job['id']} exceeded timeout {timeout}s - killing")
                job["status"] = "timeout"
                _kill_proc_tree(proc)
                try: proc.wait(timeout=10)
                except Exception: pass
        else:
            proc.wait()
        job["exit_code"] = proc.poll()
    except Exception as e:
        log.exception(f"[jobs] watcher error on {job.get('id')}: {e}")
        job["exit_code"] = -1
        job["status"] = "failed"
    finally:
        for h in ("_out_fh", "_err_fh"):
            try:
                fh = job.pop(h, None)
                if fh:
                    fh.close()
            except Exception:
                pass
        try:
            _bg_finish(job)
        except Exception as e:
            log.exception(f"[jobs] finish handler failed: {e}")
        _keep_awake.release(awake)
        _bg_prune()

def _bg_start(command: str, label: str = "", cwd: str = "",
              shell: str = "", timeout: int = 0, notify: str = "raw",
              notify_telegram: bool = False, pane: str = "",
              provider: str = "") -> dict:
    """Spawn a detached background job owned by the bridge. Returns the job."""
    global _bg_job_seq
    command = (command or "").strip()
    if not command:
        raise ValueError("command is required")
    work_dir = (cwd or "").strip() or _active_cwd()
    if not Path(work_dir).is_dir():
        log.warning(f"[jobs] cwd not a directory, falling back: {work_dir!r}")
        work_dir = str(Path.home())

    with _bg_jobs_lock:
        _bg_job_seq += 1
        jid = f"job-{int(time.time())}-{_bg_job_seq}"
    job_pane = pane or _infer_active_pane()
    if job_pane == "::unassigned":
        job_pane = f"::unassigned-{jid}"
    BG_JOBS_DIR.mkdir(parents=True, exist_ok=True)
    out_path = BG_JOBS_DIR / f"{jid}.out.log"
    err_path = BG_JOBS_DIR / f"{jid}.err.log"
    out_fh = open(out_path, "w", encoding="utf-8", errors="replace")
    try:
        err_fh = open(err_path, "w", encoding="utf-8", errors="replace")
    except Exception:
        try: out_fh.close()
        except Exception: pass
        raise

    # Build argv. Default shell is PowerShell on Windows / sh elsewhere, but
    # the caller can force one: shell='powershell' | 'cmd' | 'bash' | 'none'.
    mode = (shell or "").strip().lower()
    if mode == "none":
        argv = command if isinstance(command, list) else command.split()
    elif mode == "cmd":
        argv = ["cmd", "/c", command]
    elif mode == "bash":
        argv = ["bash", "-lc", command]
    elif mode == "powershell" or (not mode and os.name == "nt"):
        argv = ["powershell", "-NoProfile", "-NonInteractive", "-Command", command]
    else:
        argv = ["/bin/sh", "-c", command]

    popen_kw = dict(stdout=out_fh, stderr=err_fh, stdin=subprocess.DEVNULL,
                    cwd=work_dir, text=True)
    if os.name == "nt":
        # NOTE on why the job survives the end of a turn: it is NOT this flag.
        # `taskkill /F /T` walks the parent-PID tree, which has nothing to do
        # with Windows process groups. The guarantee comes from PARENTAGE:
        # the spawn happens on a bridge thread, so the job's parent is the
        # long-lived bridge. The provider CLI is a SIBLING child of the bridge,
        # never an ancestor, so a /T aimed at it cannot reach this job. Do not
        # "optimize" that parentage away. CREATE_NEW_PROCESS_GROUP only affects
        # Ctrl-C/Ctrl-Break delivery and is kept as cheap insurance;
        # CREATE_NO_WINDOW is what suppresses the console window.
        flags = 0x00000200  # CREATE_NEW_PROCESS_GROUP
        flags |= getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        popen_kw["creationflags"] = flags
    else:
        popen_kw["start_new_session"] = True

    try:
        # Plain subprocess.Popen, NOT _OriginalPopen: that name is only bound
        # under `if sys.platform == "win32"`, so using it here would raise
        # NameError on macOS and Linux. On Windows the monkeypatched
        # _SilentPopen only ORs in CREATE_NO_WINDOW, which is already set
        # above, so this is behaviorally identical and portable.
        proc = subprocess.Popen(argv, **popen_kw)
    except Exception:
        # Spawn failed (missing shell, bad argv). No watcher will ever run, so
        # close the log handles here or they leak for the life of the bridge.
        for fh in (out_fh, err_fh):
            try: fh.close()
            except Exception: pass
        raise

    job = {
        "id":           jid,
        "label":        (label or "").strip() or command[:60],
        "command":      command,
        "cwd":          work_dir,
        "shell":        mode or ("powershell" if os.name == "nt" else "sh"),
        "pid":          proc.pid,
        "status":       "running",
        "exit_code":    None,
        "started_at":   time.time(),
        "finished_at":  None,
        "duration":     None,
        "timeout":      int(timeout or 0),
        "notify":       (notify or "raw").strip().lower(),
        "notify_telegram": bool(notify_telegram),
        "pane":         job_pane,
        "profile":      _ACTIVE_USER,
        "project_path": work_dir,
        "provider":     provider or "",
        "stdout_path":  str(out_path),
        "stderr_path":  str(err_path),
        "stdout":       "",
        "stderr":       "",
        "proc":         proc,
        "_out_fh":      out_fh,
        "_err_fh":      err_fh,
    }
    with _bg_jobs_lock:
        _bg_jobs[jid] = job
    t = threading.Thread(target=_bg_watch, args=(job,), daemon=True)
    job["thread"] = t
    try:
        t.start()
    except Exception:
        # No watcher means this job would sit "running" forever: never
        # finishing, never reporting, never closing its handles, and never
        # prunable (prune skips running jobs). Tear it down completely rather
        # than leave a ghost that silently holds resources.
        log.exception(f"[jobs] watcher thread failed to start for {jid} - aborting job")
        with _bg_jobs_lock:
            _bg_jobs.pop(jid, None)
        _kill_proc_tree(proc)
        for fh in (out_fh, err_fh):
            try: fh.close()
            except Exception: pass
        raise
    log.info(f"[jobs] started {jid} pid={proc.pid} pane={job['pane']!r} - {job['label']!r}")
    _push_ui_event("job_started", {
        "id": jid, "label": job["label"], "command": command,
        "cwd": work_dir, "pane": job["pane"],
    })
    _bg_save()
    return job

def _bg_cancel(job_id: str) -> str:
    # Read-and-set the status atomically. _bg_finish does a read-then-write on
    # the same field from the watcher thread, so doing this outside the lock
    # leaves a window where a cancel is clobbered back to ok/failed.
    with _bg_jobs_lock:
        job = _bg_jobs.get(job_id)
        if job is None:
            return f"No job with id {job_id}."
        if job.get("status") != "running":
            return f"Job {job_id} already {job['status']}."
        job["status"] = "cancelled"
    _kill_proc_tree(job.get("proc"))
    return f"Cancelled {job_id} ({job['label']})."

def _bg_snapshot(job: dict) -> dict:
    """Public view with a live tail for jobs still running."""
    d = _bg_public(job)
    if job.get("status") == "running":
        d["stdout"]  = _bg_tail(job["stdout_path"], 1500)
        d["stderr"]  = _bg_tail(job["stderr_path"], 800)
        d["elapsed"] = round(time.time() - job.get("started_at", time.time()), 1)
    return d

def tool_start_background_job(inputs: dict) -> str:
    if not isinstance(inputs, dict):
        return "start_background_job requires a dict of fields."
    try:
        job = _bg_start(
            command=inputs.get("command", ""),
            label=inputs.get("label", ""),
            cwd=inputs.get("cwd", ""),
            shell=inputs.get("shell", ""),
            timeout=int(inputs.get("timeout") or 0),
            notify=inputs.get("notify", "raw"),
            notify_telegram=bool(inputs.get("notify_telegram")),
            pane=inputs.get("pane", ""),
            provider=inputs.get("provider", ""),
        )
    except Exception as e:
        log.exception("[jobs] start failed")
        return f"Failed to start background job: {e}"
    return (f"Started background job {job['id']} (pid {job['pid']}): {job['label']}\n"
            f"The BRIDGE owns this process, so it survives the end of this turn. "
            f"The Captain gets an automatic report in chat the moment it finishes. "
            f"Do NOT poll it and do NOT stall this turn waiting for it - end your "
            f"turn normally and tell the Captain he will be notified.\n"
            f"Live log: {job['stdout_path']}")

def tool_check_background_jobs(inputs: dict) -> str:
    inputs = inputs if isinstance(inputs, dict) else {}
    jid = (inputs.get("job_id") or "").strip()
    with _bg_jobs_lock:
        jobs = list(_bg_jobs.values())
    if jid:
        job = next((j for j in jobs if j["id"] == jid), None)
        if job is None:
            return f"No job with id {jid}."
        return json.dumps(_bg_snapshot(job), indent=2, default=str)
    if not jobs:
        return "No background jobs on record."
    lines = []
    for j in sorted(jobs, key=lambda x: x.get("started_at") or 0, reverse=True)[:15]:
        when = time.strftime("%H:%M:%S", time.localtime(j.get("started_at") or 0))
        dur = j.get("duration")
        tail = (f"{dur}s" if dur is not None
                else f"{round(time.time() - (j.get('started_at') or time.time()))}s elapsed")
        lines.append(f"{j['id']}  [{j['status']}]  {when}  {tail}  - {j['label']}")
    return "\n".join(lines)


def _bg_load() -> None:
    """Restore the job registry at startup.

    A UI event only lives in a short in-memory queue that the browser drains
    every 1.5s. If the tab was closed (or the bridge restarted) when a job
    finished, that report would vanish and the Captain would never be told,
    the exact failure this whole feature exists to prevent. So every
    finished job is persisted with an `announced` flag and replayed on the
    next page load via GET /jobs/pending.

    Any job still marked `running` in the file cannot be re-attached to
    (its watcher thread died with the old process), so it is recorded as
    `orphaned` rather than left looking alive forever."""
    global _bg_job_seq
    try:
        if not BG_JOBS_FILE.exists():
            return
        saved = json.loads(BG_JOBS_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        log.warning(f"[jobs] could not load registry: {e}")
        return
    if not isinstance(saved, list):
        return
    restored = orphaned = 0
    with _bg_jobs_lock:
        for j in saved:
            if not isinstance(j, dict) or not j.get("id"):
                continue
            if j.get("status") == "running":
                j["status"] = "orphaned"
                j["finished_at"] = j.get("finished_at") or time.time()
                # Surface it once so an interrupted job is not silently lost.
                j["announced"] = False
                orphaned += 1
            j.pop("proc", None)
            j.pop("thread", None)
            _bg_jobs[j["id"]] = j
            restored += 1
            # Restore the sequence counter. Job ids are job-<epoch>-<seq>; if
            # seq restarted at 0, a job started in the same wall-clock second
            # as one from before the restart would reuse its id and truncate
            # its log files (they are opened "w").
            try:
                seq = int(str(j["id"]).rsplit("-", 1)[-1])
                if seq > _bg_job_seq:
                    _bg_job_seq = seq
            except (ValueError, IndexError):
                pass
    if restored:
        log.info(f"[jobs] restored {restored} job record(s), {orphaned} orphaned "
                 f"by restart, seq resumed at {_bg_job_seq}")
    if orphaned:
        _bg_save()
    _bg_prune()


def _bg_ack(job_id: str) -> bool:
    """Mark a job's report as delivered.

    Reports reach the Captain by two independent channels: the live
    `job_finished` UI event, and the /jobs/pending replay for when the tab
    was closed. Without an ack, a job shown live would still be sitting
    un-announced in the registry and would be reported a SECOND time on the
    next page load. The dashboard calls this as soon as it renders a
    report, which closes that gap."""
    with _bg_jobs_lock:
        job = _bg_jobs.get(job_id)
        if job is None or job.get("announced"):
            return False
        job["announced"] = True
    _bg_save()
    return True


def _bg_pending_reports() -> list:
    """Return undelivered reports without consuming them.

    A different dashboard tab may fetch first or the originating pane may
    be closed. Only an explicit acknowledgement marks a report delivered.
    """
    out = []
    with _bg_jobs_lock:
        jobs = sorted(_bg_jobs.values(), key=lambda x: x.get("finished_at") or 0)
        for j in jobs:
            if j.get("status") == "running":
                continue
            if j.get("announced"):
                continue
            out.append({
                "id":        j["id"],
                "label":     j.get("label", j["id"]),
                "status":    j.get("status"),
                "exit_code": j.get("exit_code"),
                "duration":  j.get("duration"),
                "command":   j.get("command", ""),
                "cwd":       j.get("cwd", ""),
                "pane":      j.get("pane", ""),
                "stdout":    (j.get("stdout") or "")[-2000:],
                "stderr":    (j.get("stderr") or "")[-1200:],
                "log_path":  j.get("stdout_path", ""),
                "replayed":  True,
            })
    return out


def _handle_spawn_workspaces_marker(payload):
    workspaces = payload.get("workspaces") if isinstance(payload, dict) else None
    if isinstance(workspaces, list) and workspaces:
        _push_ui_event("spawn_workspaces", {
            "workspaces": workspaces,
            "pane": getattr(_history_state, "key", "") or "",
        })
        log.info(f"[marker] spawn_workspaces queued ({len(workspaces)} window(s))")
    else:
        log.warning(f"[marker] spawn_workspaces JSON missing 'workspaces' list")

def _handle_set_project_path_marker(payload):
    """LLM emitted a <<set_project_path>> marker — re-root the chat pane the
    request came from (NOT necessarily the main one) to a new folder without
    spawning a separate workspace window. Mirrors POST /project."""
    global _project_path, _project_nodes, _project_text
    new_path = ""
    if isinstance(payload, dict):
        new_path = (payload.get("path") or "").strip()
    if not new_path:
        log.warning("[marker] set_project_path missing 'path'")
        return
    p = Path(new_path)
    if not p.is_dir():
        log.warning(f"[marker] set_project_path not a directory: {new_path!r}")
        return
    # Originating pane key (set by _bind_history on this request thread) — the
    # lowercased project_path the request came from. The frontend matches it
    # to a workspace so the re-root lands on the pane the Captain typed in,
    # not always the main one. Empty for non-request callers (standing orders,
    # background tasks) — those fall back to "main pane" on the frontend.
    src_pane_key = getattr(_history_state, "key", "") or ""
    new_nodes, new_text = _scan_project(str(p))

    # Only mutate the global _project_path when the originating pane IS the
    # global one (main pane). Re-rooting a secondary pane must not clobber
    # main's state — main keeps its own cwd / nodes / context. The secondary
    # pane carries its new path on every subsequent /chat request, so the
    # bridge picks it up via _bind_history without needing the global.
    if src_pane_key == _history_key(_project_path):
        _project_path  = str(p)
        _project_nodes = new_nodes
        _project_text  = new_text
        log.info(f"[marker] set_project_path → {_project_path} "
                 f"({len(new_nodes)} entries) [main pane]")
    else:
        log.info(f"[marker] set_project_path → {p} "
                 f"({len(new_nodes)} entries) [pane={src_pane_key!r}]")

    _push_ui_event("project_rooted", {
        "path":  str(p),
        "name":  p.name or str(p),
        "nodes": new_nodes,
        # Frontend matches this against each workspace's lowercased pre-root
        # path to target the right window. Empty → frontend falls back to main.
        "pane":  src_pane_key,
    })

    # Hard backstop: re-rooting is a one-shot task. The soul tells the model
    # to STOP after the marker, but Claude CLI in particular tends to ignore
    # that and start exploring the new directory (ls, README, git status...).
    # Schedule a kill of the active CLI subprocess 2.5s after the marker —
    # enough time for the model to stream its one-line confirmation, but
    # short enough to cut off any follow-up tool-call loop.
    # Capture the current thread's project key NOW — the kill thread spawned
    # below won't inherit thread-local context from this runner thread.
    proc_key = src_pane_key

    def _kill_cli_after_grace():
        time.sleep(2.5)
        with _active_cli_procs_lock:
            proc = _active_cli_procs.get(proc_key)
        if proc is None or proc.poll() is not None:
            return  # already finished naturally
        try:
            # Tag the proc so the post-loop knows this was a deliberate end-of-
            # turn kill, not an abort or crash — that suppresses the "Aborted,
            # Captain" / "I was unable to generate a response" fallbacks, since
            # the frontend already shows the confirmation via project_rooted.
            setattr(proc, "_backstop_killed", True)
            _kill_proc_tree(proc)
            log.info(f"[marker] set_project_path backstop: tree-killed CLI subprocess for key={proc_key!r}")
        except Exception as e:
            log.warning(f"[marker] set_project_path backstop kill failed: {e}")

    threading.Thread(target=_kill_cli_after_grace, daemon=True).start()

def _handle_create_standing_order_marker(payload):
    """LLM emitted a <<create_standing_order>> marker — validate and add."""
    if not isinstance(payload, dict):
        log.warning("[marker] create_standing_order payload not a dict")
        return
    err = _validate_cron(payload.get("cron", ""))
    if err:
        log.warning(f"[marker] create_standing_order cron invalid: {err}")
        return
    if not payload.get("name") or not payload.get("prompt") or not payload.get("provider"):
        log.warning("[marker] create_standing_order missing name/prompt/provider")
        return
    if payload["provider"] not in PROVIDERS:
        log.warning(f"[marker] create_standing_order unknown provider {payload['provider']}")
        return
    new_id = f"so-{int(time.time()*1000)}"
    order = {
        "id":       new_id,
        "name":     payload["name"][:80],
        "cron":     payload["cron"],
        "prompt":   payload["prompt"],
        "provider": payload["provider"],
        "enabled":  bool(payload.get("enabled", True)),
        "notify_telegram": bool(payload.get("notify_telegram", False)),
        "next_run": 0,
        "last_run": 0,
        "last_result": "",
    }
    _recompute_next_run(order)
    with _orders_lock:
        _standing_orders.append(order)
        _save_standing_orders()
    log.info(f"[marker] create_standing_order added {new_id}: {order['name']!r} ({order['cron']})")
    _push_ui_event("standing_order_created", {"id": new_id, "name": order["name"]})


def _handle_ask_options_marker(payload):
    """LLM emitted an <<ask_options>> marker — surface a clickable question in
    the chat pane the request came from. The Captain clicks an option (or types
    his own) and that becomes the next message. Lets the assistant branch on a
    decision mid-conversation instead of guessing."""
    if not isinstance(payload, dict):
        log.warning("[marker] ask_options payload not a dict")
        return
    question = (payload.get("question") or "").strip()
    raw_opts = payload.get("options")
    if not question or not isinstance(raw_opts, list) or not raw_opts:
        log.warning("[marker] ask_options missing question/options")
        return
    # Normalize: strings only, trimmed, deduped, capped (length + count) so the
    # UI stays tidy and a runaway model can't flood the pane with buttons.
    options = []
    for o in raw_opts:
        s = str(o).strip()
        if s and s not in options:
            options.append(s[:120])
        if len(options) >= 6:
            break
    if not options:
        log.warning("[marker] ask_options had no usable options")
        return
    # Originating pane key (set by _bind_history on this request thread) so the
    # option card lands in the window the Captain is talking in — mirrors the
    # set_project_path marker. Empty for background callers → frontend uses main.
    src_pane_key = getattr(_history_state, "key", "") or ""
    _push_ui_event("ask_options", {
        "question": question[:400],
        "options":  options,
        "pane":     src_pane_key,
    })
    log.info(f"[marker] ask_options queued ({len(options)} option(s)) pane={src_pane_key!r}")


def _handle_send_to_pane_marker(payload):
    """LLM emitted a <<send_to_pane>> marker — relay a message from THIS pane into
    another open chat pane. The frontend resolves the `to` target against the live
    list of open panes, renders the message in the destination pane, and
    auto-submits it to that pane's model so the officer there acts on it (and can
    reply back with its own send_to_pane). This is the inter-pane comms channel —
    the way two windows collaborate.

    We do NOT resolve the target here: the frontend is the authority on which panes
    are open right now (it owns the _workspaces map), so it does the matching and,
    on failure, drops an error note back into the sending pane. We only tag the
    event with the SENDER's history key (path::pane_id, set by _bind_history on this
    runner thread) so the frontend can label the message and route delivery
    failures back to the correct originating window."""
    if not isinstance(payload, dict):
        log.warning("[marker] send_to_pane payload not a dict")
        return
    # Accept `to` (preferred) or `pane`/`target` as aliases — models improvise.
    to = (payload.get("to") or payload.get("pane") or payload.get("target") or "").strip()
    message = (payload.get("message") or payload.get("text") or "").strip()
    if not to or not message:
        log.warning("[marker] send_to_pane missing 'to'/'message'")
        return
    # Originating pane key — path::pane_id, lowercased (see _history_key). Empty for
    # background callers (standing orders); the frontend falls back gracefully.
    from_key = getattr(_history_state, "key", "") or ""
    _push_ui_event("pane_message", {
        "to":       to[:200],
        "message":  message[:8000],
        "from_key": from_key,
    })
    log.info(f"[marker] send_to_pane → to={to!r} from={from_key!r} ({len(message)} chars)")


# Map marker name → handler. Used by _marker_filter_sse to intercept tool calls
# emitted as text markers by CLI providers that don't see our structured TOOLS list.
_MARKER_HANDLERS = {
    "spawn_workspaces":      _handle_spawn_workspaces_marker,
    "create_standing_order": _handle_create_standing_order_marker,
    "set_project_path":      _handle_set_project_path_marker,
    "ask_options":           _handle_ask_options_marker,
    "send_to_pane":          _handle_send_to_pane_marker,
    # Auto retry (Task A11): a lighter model ends its reply with one of these
    # when it is unsure or the request needs it to act. They only need to be
    # stripped from the visible reply; _run_turn_with_failover reads them
    # from the raw stream and retries one tier up.
    "auto_unsure":           lambda payload: None,
    "auto_needs_action":     lambda payload: None,
}
_AUTO_RETRY_MARKERS = {"auto_unsure": "unsure", "auto_needs_action": "needs_action"}
# Markers that "end the turn" — once they fire, any further LLM tokens are
# irrelevant noise (the model has done what was asked). The filter suppresses
# all token output after one of these dispatches so the Captain doesn't see
# runaway exploration ("let me also check…") after a one-shot operation.
_TERMINAL_MARKERS = {"set_project_path", "ask_options"}
_MAX_MARKER_TAG_LEN = max(len(f"<<{n}>>") for n in _MARKER_HANDLERS)


# ── Inter-pane roster → per-turn context ──────────────────────────────
# The frontend sends the live list of open chat panes (`open_panes`) on every
# chat request. When more than one pane is open we fold a compact roster into
# the model's turn as a system-reminder so it knows exactly which sibling panes
# it can hand work to — and the precise names to put in a <<send_to_pane>> `to`.
# The latest roster is also cached for GET /panes (CLI-mode callers).
_last_pane_roster = {"panes": [], "ts": 0.0}
_pane_roster_lock = threading.Lock()

def _format_open_panes_reminder(open_panes, self_pane: str = "") -> str:
    """Return the OPEN CHAT PANES system-reminder for this turn, or "" when
    there is nothing worth injecting (0 or 1 pane → no one to message)."""
    if not isinstance(open_panes, list):
        return ""
    # Cache the newest roster for GET /panes and CLI-mode callers.
    try:
        with _pane_roster_lock:
            _last_pane_roster["panes"] = open_panes
            _last_pane_roster["ts"] = time.time()
    except Exception:
        pass
    if len(open_panes) < 2:
        return ""
    self_pid = (self_pane or "").strip().lower()
    lines = []
    for p in open_panes:
        if not isinstance(p, dict):
            continue
        idx  = p.get("index")
        name = (p.get("name") or "").strip() or "(unnamed)"
        prov = (p.get("provider") or "").strip()
        ism  = bool(p.get("is_main"))
        pid  = (p.get("pane_id") or "").strip().lower()
        tags = []
        if ism:  tags.append("main")
        if prov: tags.append(prov)
        if pid and pid == self_pid: tags.append("← YOU are here")
        tag_str = f" [{', '.join(tags)}]" if tags else ""
        addr = "main" if ism else name
        who  = f"window {idx}" if idx else "window ?"
        lines.append(f'  • "{name}" — {who}{tag_str} — address as: "{addr}" or "window {idx}"')
    if not lines:
        return ""
    body = "\n".join(lines)
    return (
        "<system-reminder>\n"
        "OPEN CHAT PANES — you can hand work to any pane below (other than "
        "yourself) by emitting a <<send_to_pane>> marker; the bridge drops your "
        "message into that pane and auto-runs it there.\n"
        f"{body}\n"
        'Example: <<send_to_pane>>{"to":"window 2","message":"..."}<</send_to_pane>>\n'
        "</system-reminder>\n\n"
    )

def _marker_filter_sse(downstream):
    """Wrap a send_sse callback to intercept tool-marker blocks in the LLM's
    text output (`<<name>>JSON<</name>>`), dispatch them to handlers, and
    strip them from the user-visible tokens. Used by CLI runners so tools
    work even though those CLIs do not see our structured TOOLS list."""
    buf = [""]
    # Set to True once a terminal marker fires — all subsequent token events
    # are dropped on the floor so the runaway model output (post-marker
    # exploration, "let me also check…", etc.) never reaches the Captain.
    suppressed = [False]
    # Read-only Auto turns block state-changing markers. Shared dict so token
    # callbacks from any thread see the flag _route_auto sets on this thread.
    marker_state = {"read_only": False}
    _route_ctx.marker_state = marker_state

    def _flush_safe_prefix(text):
        # Hold a trailing partial that might be the start of an opening marker
        # tag, so a marker split across stream chunks still reassembles.
        #
        # Scan the last _MAX_MARKER_TAG_LEN chars for the EARLIEST '<' whose
        # suffix is a prefix of some "<<name>>" opening tag, and hold from there.
        # Using the earliest (not the last) '<' is essential: every marker tag
        # begins with "<<", so rfind would keep only the SECOND '<' and emit the
        # first — corrupting a marker whose opening "<<" is split by a chunk
        # boundary (the tag can then never match and leaks as visible text).
        window_start = max(0, len(text) - _MAX_MARKER_TAG_LEN)
        for i in range(window_start, len(text)):
            if text[i] != '<':
                continue
            suffix = text[i:]
            for name in _MARKER_HANDLERS:
                if f"<<{name}>>".startswith(suffix):   # viable partial open tag
                    return text[:i], text[i:]
        return text, ""

    def _find_earliest_marker():
        """Return (name, open_idx, close_idx_or_None) for the *earliest* opening
        marker in the buffer; None if no opening tag found at all."""
        best = None
        for name in _MARKER_HANDLERS:
            open_tag  = f"<<{name}>>"
            close_tag = f"<</{name}>>"
            open_idx = buf[0].find(open_tag)
            if open_idx < 0:
                continue
            close_idx = buf[0].find(close_tag, open_idx + len(open_tag))
            cand = (name, open_idx, close_idx if close_idx >= 0 else None)
            if best is None or open_idx < best[1]:
                best = cand
        return best

    def filtered(event_type, text):
        # Once a terminal marker has fired, silence "thinking" chatter — but
        # *not* token events, because we still need to scan token text for
        # additional markers (a single turn can emit set_project_path AND
        # spawn_workspaces together). Plain prose tokens get dropped below.
        if suppressed[0] and event_type == 'thinking':
            return
        if event_type != 'token':
            if event_type == 'done':
                finalize()
            downstream(event_type, text)
            return
        buf[0] += text
        while True:
            m = _find_earliest_marker()
            if not m:
                emit, hold = _flush_safe_prefix(buf[0])
                # Drop prose tokens after a terminal marker, but keep `hold`
                # in the buffer in case a later marker tag starts inside it.
                if emit and not suppressed[0]: downstream('token', emit)
                buf[0] = hold
                return
            name, open_idx, close_idx = m
            if close_idx is None:
                # Have opening, waiting for closing
                before = buf[0][:open_idx]
                if before and not suppressed[0]: downstream('token', before)
                buf[0] = buf[0][open_idx:]
                return
            # Complete pair — extract and dispatch
            open_tag  = f"<<{name}>>"
            close_tag = f"<</{name}>>"
            before    = buf[0][:open_idx]
            json_text = buf[0][open_idx + len(open_tag):close_idx].strip()
            after     = buf[0][close_idx + len(close_tag):]
            if before and not suppressed[0]: downstream('token', before)
            if name in _AUTO_RETRY_MARKERS:
                buf[0] = after          # strip it; the body may be empty, not JSON
                continue
            try:
                payload = json.loads(json_text)
                handler = _MARKER_HANDLERS.get(name)
                if marker_state["read_only"] and name in _READ_ONLY_BLOCKED_MARKERS:
                    log.warning(f"[marker] {name} blocked: read-only Auto turn")
                    handler = None
                if handler: handler(payload)
            except Exception as e:
                log.exception(f"[marker] {name} parse failed: {e}")
            buf[0] = after
            # Terminal marker → suppress further *text* tokens (no runaway
            # "let me also check…"), but keep parsing so any follow-up
            # markers in the same stream still dispatch.
            if name in _TERMINAL_MARKERS and not suppressed[0]:
                suppressed[0] = True
                log.info(f"[marker] {name} is terminal — suppressing further prose (markers still dispatch)")
            # loop: another marker may immediately follow

    def finalize():
        if suppressed[0]:
            buf[0] = ""
            return
        if buf[0]:
            downstream('token', buf[0])
            buf[0] = ""

    def reset():
        """Start a fresh reply in the same stream (Auto retry): flush what the
        first try left in the buffer and lift any terminal-marker silence."""
        finalize()
        buf[0] = ""
        suppressed[0] = False

    filtered.finalize = finalize
    filtered.reset = reset
    return filtered


def tool_spawn_workspaces(workspaces: list) -> str:
    """Spawn one or more project chat windows in the dashboard, each pinned to
    a specific provider and given an initial role briefing."""
    if not isinstance(workspaces, list) or not workspaces:
        return "spawn_workspaces requires a non-empty 'workspaces' list."

    valid_providers = set(PROVIDERS.keys())
    cleaned = []
    for w in workspaces:
        if not isinstance(w, dict):
            continue
        wpath     = (w.get("path") or "").strip()
        provider  = (w.get("provider") or "").strip()
        role      = (w.get("role") or "").strip()
        if not wpath or not provider or not role:
            return "Each workspace entry needs path, provider, and role."
        if provider not in valid_providers:
            return (f"Unknown provider '{provider}'. Valid: "
                    f"{sorted(valid_providers)}")
        cleaned.append({"path": wpath, "provider": provider, "role": role})

    if not cleaned:
        return "No valid workspaces to spawn."

    _push_ui_event("spawn_workspaces", {
        "workspaces": cleaned,
        "pane": getattr(_history_state, "key", "") or "",
    })
    summary = ", ".join(f"{w['provider']} → {w['role']}" for w in cleaned)
    return f"Queued {len(cleaned)} window(s): {summary}"


def tool_create_standing_order(inputs: dict) -> str:
    """Create a recurring scheduled task. Same fields as the dashboard's
    Standing Orders dialog (name, cron, prompt, provider, enabled)."""
    if not isinstance(inputs, dict):
        return "create_standing_order requires a dict of fields."
    err = _validate_cron(inputs.get("cron", ""))
    if err:
        return f"Cron expression invalid: {err}"
    if not inputs.get("name") or not inputs.get("prompt") or not inputs.get("provider"):
        return "name, prompt, and provider are required."
    if inputs["provider"] not in PROVIDERS:
        return f"Unknown provider '{inputs['provider']}'. Valid: {sorted(PROVIDERS.keys())}"
    new_id = f"so-{int(time.time()*1000)}"
    order = {
        "id":       new_id,
        "name":     str(inputs["name"])[:80],
        "cron":     inputs["cron"],
        "prompt":   inputs["prompt"],
        "provider": inputs["provider"],
        "enabled":  bool(inputs.get("enabled", True)),
        "notify_telegram": bool(inputs.get("notify_telegram", False)),
        "next_run": 0,
        "last_run": 0,
        "last_result": "",
    }
    _recompute_next_run(order)
    with _orders_lock:
        _standing_orders.append(order)
        _save_standing_orders()
    _push_ui_event("standing_order_created", {"id": new_id, "name": order["name"]})
    next_str = (datetime.datetime.fromtimestamp(order["next_run"]).strftime("%Y-%m-%d %H:%M")
                if order["next_run"] else "(disabled)")
    return f"Standing order '{order['name']}' added. Next firing: {next_str}"


def tool_load_skill(skill_name: str) -> str:
    """Find and return the contents of a skill markdown file."""
    # Search Hermes skills (skill.md, lowercase, organized by category)
    if SKILLS_DIR.exists():
        for category in SKILLS_DIR.iterdir():
            if not category.is_dir():
                continue
            skill_path = category / skill_name / "skill.md"
            if skill_path.exists():
                content = skill_path.read_text(encoding="utf-8", errors="ignore")
                return content[:12000] + ("…[truncated]" if len(content) > 12000 else "")
    # Search Claude Code native skills (SKILL.md, uppercase, flat structure)
    if CLAUDE_SKILLS_DIR.exists():
        skill_path = CLAUDE_SKILLS_DIR / skill_name / "SKILL.md"
        if skill_path.exists():
            content = skill_path.read_text(encoding="utf-8", errors="ignore")
            return content[:12000] + ("…[truncated]" if len(content) > 12000 else "")
    return f"Skill '{skill_name}' not found. Available categories: {', '.join(d.name for d in SKILLS_DIR.iterdir() if d.is_dir())}"


def tool_remember(note: str, category: str = "General") -> str:
    try:
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
        entry = f"\n### [{category}] — {timestamp}\n{note}\n"
        with open(COMPUTER_MEMORY_FILE, "a", encoding="utf-8") as f:
            f.write(entry)
        log.info(f"[MEMORY] Saved note: {note[:80]}")
        return f"Memory saved under '{category}'."
    except Exception as e:
        return f"Memory write error: {e}"


_RECALL_COMPACT_CHARS = 3500   # a small model's budget for one memory lookup


def tool_recall_memory(query: str = "", compact: bool = False) -> str:
    """The persistent memory file. With no query it returns everything; with a
    query only the sections that mention it. compact=True is for small local
    models: the whole file can swamp their context window, so they get only the
    matching sections, and no query at all returns a pointer back to the
    briefing they already hold."""
    try:
        if not COMPUTER_MEMORY_FILE.exists():
            return "No memories saved yet."
        content = COMPUTER_MEMORY_FILE.read_text(encoding="utf-8", errors="replace").strip()
    except Exception as e:
        return f"Memory read error: {e}"
    if not content:
        return "No memories saved yet."
    query = (query or "").strip()
    if not compact and not query:
        return content
    if not query:
        return ("Your condensed memory briefing is already in your instructions; read it there. "
                "To look up one topic in the full memory file, call recall_memory again with a "
                "short query, for example query='projects' or query='preferences'.")
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2] or [query.lower()]
    chunks, cur = [], []
    for line in content.splitlines():
        if line.startswith(("## ", "### ")) and cur:
            chunks.append("\n".join(cur).strip())
            cur = []
        cur.append(line)
    if cur:
        chunks.append("\n".join(cur).strip())
    phrase = query.lower()
    scored = []
    for i, ch in enumerate(chunks):
        low = ch.lower()
        head = low.split("\n", 1)[0]
        score = sum(low.count(w) + 3 * head.count(w) for w in words)
        # The whole phrase beats scattered words ("captain" is everywhere).
        score += 50 * head.count(phrase) + 10 * low.count(phrase)
        if score:
            scored.append((score, i, ch))
    if not scored:
        return f"No memory section mentions {query!r}. Answer from your briefing or say you do not know."
    budget = _RECALL_COMPACT_CHARS if compact else 12000
    picked, used = [], 0
    for score, i, ch in sorted(scored, key=lambda t: (-t[0], t[1])):
        if not picked and len(ch) > budget:          # the best match always shows
            ch = ch[:budget].rstrip() + "\n[section cut short]"
        if used + len(ch) > budget:
            continue                                  # a smaller match may still fit
        picked.append((i, ch))
        used += len(ch)
    picked.sort()
    more = len(scored) - len(picked)
    tail = f"\n\n[{more} more matching section(s) not shown; narrow the query]" if more > 0 else ""
    return "\n\n".join(ch for _, ch in picked) + tail


# ══════════════════════════════════════════════════════════════════
# RECALL INDEX — semantic + keyword search across every Data artifact
# ══════════════════════════════════════════════════════════════════
# Unified index covering conversations, COMPUTER_MEMORY entries, daily briefings,
# and standing orders. Each row has both an FTS5 row (keyword) and a vector
# embedding (semantic, via Ollama). Searches run both and merge with Reciprocal
# Rank Fusion (RRF) so the result is the best of both worlds.
#
# - Index file: recall_index.db (SQLite)
# - Embedding model: nomic-embed-text via Ollama (768 dims, ~50ms/embed local)
# - Falls back to keyword-only if Ollama or the embed model is unavailable
# - Rebuilt lazily when any indexed source's mtime moves; embeddings only
#   recomputed for new or changed rows (content_hash diff)

import struct as _struct
import hashlib as _hashlib

# Recall index path is owned by the active user; do not redefine it here.
EMBED_MODEL        = "nomic-embed-text"
EMBED_DIMS         = 768
# 127.0.0.1, not "localhost": on Windows "localhost" resolves to ::1 first, and a
# refused IPv6 connect then an IPv4 retry costs ~4.1s vs ~2.0s for plain IPv4.
EMBED_HOST         = "127.0.0.1"
EMBED_PORT         = 11434
EMBED_API          = f"http://{EMBED_HOST}:{EMBED_PORT}/api/embeddings"
# nomic-embed-text has a HARD 2048-token window (architecture context 2048; a
# larger num_ctx in the Modelfile is clamped and an options override is ignored
# on /api/embeddings). Dense rows - code, JSON, log lines, file paths - tokenize
# at ~2.5 chars/token, so the old 8000-char slice overflowed and Ollama answered
# HTTP 500 "the input length exceeds the context length". Measured: 8000 chars
# of prose embed fine, 8000 chars of source code fail, 5000 pass.
EMBED_MAX_CHARS    = 5000   # ~2000 tokens even at a pessimistic 2.5 chars/token
_recall_lock       = threading.Lock()
_embed_unavailable_logged = False   # noisy-log guard

# ── Ollama circuit breaker ────────────────────────────────────────────────────
# A refused connection to localhost:11434 costs ~2.2s on Windows (IPv6 ::1 then
# IPv4 retry), NOT a fast fail. With Ollama down that turned a rebuild of ~7.8k
# rows into a ~4.8 HOUR synchronous stall on the message-send path. The old
# `_embed_unavailable_logged` flag only silenced the log; it never stopped the
# retries. This breaker does: after N consecutive failures we stop calling out
# entirely for a cooldown, so a dead Ollama costs ~0 instead of hours.
_EMBED_FAIL_THRESHOLD = 3       # consecutive failures before the breaker opens
_EMBED_COOLDOWN_SEC   = 300     # stay open 5 min, then allow one probe
_EMBED_TIMEOUT_SEC    = 5       # was 12 - an embed that slow is not worth waiting on
# A COLD model load must never be cut off mid-load. When the client disconnects
# while Ollama is still loading, Ollama aborts the load ("client connection
# closed before llama-server finished loading, aborting load"), so a 5s budget
# can fail every call on a slow load and trip the breaker while Ollama is
# healthy. An aborted GPU load has also been seen to crash the next model to
# run on that GPU. Steady-state embeds keep the tight 5s budget; only calls
# made before the first success since startup may wait out the load.
_EMBED_COLD_TIMEOUT_SEC = 60
# Keep the embed model loaded between uses. Ollama's default keep_alive is 5
# minutes, so without this the model cold-loads again after every short idle
# gap, and each reload is another chance to be cut off mid-load. The model is
# small (about 0.4 GB), and Ollama still unloads an idle model when another
# model needs the memory.
_EMBED_KEEP_ALIVE       = "8h"
_embed_warm             = False  # True once one embed has returned since startup
_REBUILD_EMBED_BUDGET_SEC = 600  # cap time spent embedding in any one rebuild
_embed_fail_count     = 0
_embed_breaker_until  = 0.0     # monotonic deadline; 0 = closed


_EMBED_PROBE_TIMEOUT  = 0.35    # raw TCP probe; refused connect costs ~0.25s


def _ollama_reachable() -> bool:
    """Fast TCP reachability probe for Ollama.

    Discovering Ollama is down via urllib costs ~4.1s on Windows (the OS retries
    a refused connect). A raw socket connect with a tight timeout costs ~0.25s -
    16x cheaper - and that probe is what the FIRST call after the breaker cools
    down has to pay, so it is worth getting right."""
    import socket as _socket
    try:
        with _socket.create_connection((EMBED_HOST, EMBED_PORT),
                                       timeout=_EMBED_PROBE_TIMEOUT):
            return True
    except Exception:
        return False


def _embed_breaker_open() -> bool:
    """True when we should skip the network call entirely."""
    return time.monotonic() < _embed_breaker_until


def _embed_note_failure() -> None:
    global _embed_fail_count, _embed_breaker_until, _embed_unavailable_logged
    _embed_fail_count += 1
    if _embed_fail_count >= _EMBED_FAIL_THRESHOLD and not _embed_breaker_open():
        _embed_breaker_until = time.monotonic() + _EMBED_COOLDOWN_SEC
        log.warning(
            f"[RECALL] embedding circuit breaker OPEN after {_embed_fail_count} "
            f"consecutive failures; skipping embeddings for "
            f"{_EMBED_COOLDOWN_SEC}s (keyword search still works). "
            f"Start Ollama and `ollama pull {EMBED_MODEL}` to restore semantic search."
        )
        _embed_unavailable_logged = True


def _embed_note_success() -> None:
    global _embed_fail_count, _embed_breaker_until, _embed_unavailable_logged
    if _embed_fail_count or _embed_breaker_until:
        log.info("[RECALL] embedding circuit breaker CLOSED - Ollama reachable again")
    _embed_fail_count    = 0
    _embed_breaker_until = 0.0
    _embed_unavailable_logged = False


def _embed_text(text: str) -> bytes | None:
    """Embed via Ollama. Returns packed float32 bytes, or None on failure
    (caller should log+continue - embedding is an enhancement, not required)."""
    global _embed_unavailable_logged, _embed_warm
    if not text or not text.strip():
        return None
    # Breaker open => do not touch the network at all. This is the difference
    # between a dead Ollama costing ~0 and costing ~2.2s per row.
    if _embed_breaker_open():
        return None
    # Cheap reachability check before the expensive urllib call.
    if not _ollama_reachable():
        if not _embed_unavailable_logged:
            log.warning(
                f"[RECALL] Ollama not reachable at {EMBED_HOST}:{EMBED_PORT}; "
                f"falling back to keyword-only search."
            )
            _embed_unavailable_logged = True
        _embed_note_failure()
        return None
    # A context overflow is NOT an outage. Counting it as one was the bug: three
    # long code or log rows in a row tripped the circuit breaker, which then
    # skipped embeddings, and semantic search with them, for the next 300s
    # while Ollama was healthy the whole time. Shrink and retry on overflow;
    # only real transport errors count toward the breaker.
    payload = text[:EMBED_MAX_CHARS]
    for _ in range(4):
        try:
            body = json.dumps({"model": EMBED_MODEL, "prompt": payload,
                               "keep_alive": _EMBED_KEEP_ALIVE}).encode()
            req  = urllib.request.Request(EMBED_API, data=body,
                                          headers={"Content-Type": "application/json"})
            _tmo = _EMBED_TIMEOUT_SEC if _embed_warm else _EMBED_COLD_TIMEOUT_SEC
            with urllib.request.urlopen(req, timeout=_tmo) as r:
                data = json.loads(r.read().decode("utf-8"))
            vec = data.get("embedding") or []
            if len(vec) != EMBED_DIMS:
                _embed_note_failure()
                return None
            out = _struct.pack(f"{EMBED_DIMS}f", *vec)
            _embed_warm = True
            _embed_note_success()
            return out
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:
                pass
            if e.code == 500 and "context length" in detail and len(payload) > 500:
                payload = payload[: len(payload) // 2]
                log.info(f"[RECALL] embed payload over the window; retrying at "
                         f"{len(payload)} chars")
                continue
            if not _embed_unavailable_logged:
                log.warning(
                    f"[RECALL] embeddings unavailable ({e}); falling back to "
                    f"keyword-only. Run `ollama pull {EMBED_MODEL}` to enable "
                    f"semantic search."
                )
                _embed_unavailable_logged = True
            _embed_note_failure()
            return None
        except Exception as e:
            if not _embed_unavailable_logged:
                log.warning(
                    f"[RECALL] embeddings unavailable ({e}); falling back to "
                    f"keyword-only. Run `ollama pull {EMBED_MODEL}` to enable "
                    f"semantic search."
                )
                _embed_unavailable_logged = True
            _embed_note_failure()
            return None
    _embed_note_failure()
    return None


def _unpack_embedding(blob: bytes) -> list[float] | None:
    if not blob or len(blob) != EMBED_DIMS * 4:
        return None
    return list(_struct.unpack(f"{EMBED_DIMS}f", blob))


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na  = sum(x * x for x in a) ** 0.5
    nb  = sum(y * y for y in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def _hash_content(s: str) -> str:
    return _hashlib.sha1(s.encode("utf-8", errors="replace")).hexdigest()


def _iter_index_sources():
    """Yield (source, pane, role, ts, ref, content) tuples for every item
    that should live in the recall index. Sources: conversation, memory,
    briefing, order.

    Conversation sourcing is dual-source: the unbounded archive file is
    read first (so EVERY turn ever heard becomes searchable), then the
    live rolling history fills in any turns that haven't been archived
    yet (defensive — usually there's none). Dedupe by content_hash so a
    turn living in both places only gets indexed once."""

    seen_hashes: set = set()

    # 1a. Permanent conversation archive — one item per archived turn
    if CONVERSATION_ARCHIVE_FILE.exists():
        try:
            with open(CONVERSATION_ARCHIVE_FILE, "r", encoding="utf-8", errors="replace") as f:
                for i, line in enumerate(f):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    content = rec.get("content", "")
                    if not isinstance(content, str) or not content.strip():
                        continue
                    h = _hash_content(content)
                    if h in seen_hashes:
                        continue
                    seen_hashes.add(h)
                    yield (
                        "conversation",
                        rec.get("pane") or "(archive)",
                        rec.get("role") or "?",
                        rec.get("ts", ""),
                        f"archive:{i}",
                        content,
                    )
        except Exception as e:
            log.warning(f"[RECALL] archive read failed: {e}")

    # 1b. Live rolling history — covers any turn not yet archived (e.g.,
    # carried over from before the archive existed). Deduped against 1a.
    for pane_key, msgs in _histories_by_path.items():
        for i, m in enumerate(msgs):
            content = m.get("content", "")
            if isinstance(content, list):
                parts = []
                for b in content:
                    if isinstance(b, dict):
                        if b.get("type") == "text":         parts.append(b.get("text", ""))
                        elif b.get("type") == "tool_use":   parts.append(f"[tool_use {b.get('name','')}: {json.dumps(b.get('input',{}))[:300]}]")
                        elif b.get("type") == "tool_result":parts.append(f"[tool_result: {str(b.get('content',''))[:300]}]")
                content = "\n".join(parts)
            if not isinstance(content, str):
                content = str(content)
            if not content.strip():
                continue
            h = _hash_content(content)
            if h in seen_hashes:
                continue
            seen_hashes.add(h)
            yield (
                "conversation",
                pane_key or "(main)",
                m.get("role", "?"),
                m.get("ts", ""),
                f"conv:{pane_key or '(main)'}:{i}",
                content,
            )

    # 2. COMPUTER_MEMORY — split by '###' headings so each entry is its own item
    if COMPUTER_MEMORY_FILE.exists():
        text = COMPUTER_MEMORY_FILE.read_text(encoding="utf-8", errors="replace")
        chunks = re.split(r"(?=^### )", text, flags=re.MULTILINE)
        for idx, chunk in enumerate(chunks):
            chunk = chunk.strip()
            if not chunk:
                continue
            # Pull the heading for a friendly ref label
            head_match = re.match(r"^###\s+(.+)", chunk)
            label = head_match.group(1)[:80] if head_match else f"chunk-{idx}"
            yield ("memory", None, None, "", f"memory:{label}", chunk)

    # 3. Daily briefings — each item is one news/update
    briefing_file = PROJECT_DIR / "daily_briefing.json"
    if briefing_file.exists():
        try:
            data = json.loads(briefing_file.read_text(encoding="utf-8", errors="replace"))
            items = data.get("items", []) if isinstance(data, dict) else []
            for i, it in enumerate(items):
                if not isinstance(it, dict):
                    continue
                blob = json.dumps(it, ensure_ascii=False)
                title = (it.get("title") or it.get("name") or f"item-{i}")[:80]
                yield ("briefing", None, None, data.get("generated_at", ""),
                       f"briefing:{title}", blob)
        except Exception:
            pass

    # 4. Standing orders
    orders_file = PROJECT_DIR / "standing_orders.json"
    if orders_file.exists():
        try:
            data = json.loads(orders_file.read_text(encoding="utf-8", errors="replace"))
            orders = data if isinstance(data, list) else data.get("orders", [])
            for i, o in enumerate(orders or []):
                if not isinstance(o, dict):
                    continue
                blob = json.dumps(o, ensure_ascii=False)
                name = (o.get("name") or f"order-{i}")[:80]
                yield ("order", None, None, "", f"order:{name}", blob)
        except Exception:
            pass


def _index_inputs_mtime() -> float:
    """Latest mtime across all sources — drives the lazy rebuild check."""
    paths = [
        HISTORY_FILE,
        CONVERSATION_ARCHIVE_FILE,   # the permanent record — moves on every turn
        COMPUTER_MEMORY_FILE,
        PROJECT_DIR / "daily_briefing.json",
        PROJECT_DIR / "standing_orders.json",
    ]
    return max((p.stat().st_mtime for p in paths if p.exists()), default=0.0)


def _build_recall_index() -> tuple[int, int, str]:
    """Rebuild the recall index. Reuses existing embeddings when content_hash
    is unchanged so the wire cost of re-embedding stays minimal across rebuilds.
    Returns (total_rows, embedded_rows, error_str)."""
    import sqlite3
    try:
        # Load existing embeddings keyed by content_hash so unchanged content
        # doesn't have to round-trip Ollama again.
        existing: dict = {}
        if RECALL_INDEX_DB.exists():
            try:
                con0 = sqlite3.connect(str(RECALL_INDEX_DB))
                for h, blob in con0.execute("SELECT content_hash, embedding FROM items WHERE embedding IS NOT NULL"):
                    existing[h] = blob
                con0.close()
            except Exception:
                pass

        tmp = RECALL_INDEX_DB.with_suffix(".db.tmp")
        if tmp.exists(): tmp.unlink()
        con = sqlite3.connect(str(tmp))
        con.executescript("""
            CREATE TABLE items (
                id INTEGER PRIMARY KEY,
                source TEXT NOT NULL,
                pane TEXT,
                role TEXT,
                ts TEXT,
                ref TEXT,
                content TEXT NOT NULL,
                content_hash TEXT NOT NULL,
                embedding BLOB
            );
            CREATE INDEX idx_source ON items(source);
            CREATE INDEX idx_pane   ON items(pane);
            CREATE VIRTUAL TABLE items_fts USING fts5(
                content,
                content='items',
                content_rowid='id',
                tokenize='porter unicode61'
            );
            CREATE TRIGGER items_ai AFTER INSERT ON items BEGIN
                INSERT INTO items_fts(rowid, content) VALUES (new.id, new.content);
            END;
        """)

        total, embedded = 0, 0
        # Soft budget: the INDEX always completes (keyword search is the floor),
        # but we stop paying for new embeddings past this deadline so one slow
        # rebuild can never run away. Missing embeddings are filled in on the
        # next rebuild, since content_hash makes it incremental.
        _embed_deadline = time.monotonic() + _REBUILD_EMBED_BUDGET_SEC
        for source, pane, role, ts, ref, content in _iter_index_sources():
            h = _hash_content(content)
            blob = existing.get(h)
            if blob is None and time.monotonic() < _embed_deadline:
                blob = _embed_text(content)
            if blob is not None:
                embedded += 1
            con.execute(
                "INSERT INTO items(source, pane, role, ts, ref, content, content_hash, embedding) VALUES (?,?,?,?,?,?,?,?)",
                (source, pane, role, ts, ref, content, h, blob),
            )
            total += 1

        con.commit()
        con.close()
        if RECALL_INDEX_DB.exists(): RECALL_INDEX_DB.unlink()
        tmp.rename(RECALL_INDEX_DB)
        return total, embedded, ""
    except Exception as e:
        log.exception(f"[RECALL] build failed: {e}")
        return 0, 0, str(e)


# ── Index freshness: background-only ──────────────────────────────────────────
# This used to rebuild SYNCHRONOUSLY on the message-send path. The archive mtime
# moves on EVERY turn, so every single message triggered a full rebuild and the
# user waited for it before the LLM subprocess was even spawned. That is the
# "200+ seconds to initiate" and the "it never went through" symptom.
# Now: the rebuild runs on a background daemon thread and the search always
# returns immediately against whatever index is on disk. A marginally stale
# recall hint is fine; a stalled turn is not.
_recall_rebuild_thread  = None
_recall_rebuild_lock    = threading.Lock()
_recall_last_rebuild    = 0.0
_RECALL_DEBOUNCE_SEC    = 90.0   # don't churn a rebuild more than once per 90s


def _recall_rebuild_worker(latest: float) -> None:
    global _recall_last_rebuild
    try:
        with _recall_lock:
            t0 = time.monotonic()
            total, embedded, err = _build_recall_index()
            _recall_last_rebuild = time.monotonic()
            log.info(
                f"[RECALL] background rebuild - {total} items indexed "
                f"({embedded} with embeddings) in {time.monotonic() - t0:.1f}s"
                + (f" (err={err})" if err else "")
            )
    except Exception as e:
        log.exception(f"[RECALL] background rebuild failed: {e}")


def _ensure_recall_index_fresh() -> None:
    """Kick off a background rebuild if sources moved. NEVER blocks the caller."""
    global _recall_rebuild_thread
    try:
        latest = _index_inputs_mtime()
        if latest == 0.0:
            return
        db_mtime = RECALL_INDEX_DB.stat().st_mtime if RECALL_INDEX_DB.exists() else 0
        if latest <= db_mtime:
            return
        now = time.monotonic()
        with _recall_rebuild_lock:
            # Single-flight: one rebuild at a time, debounced.
            if _recall_rebuild_thread is not None and _recall_rebuild_thread.is_alive():
                return
            if _recall_last_rebuild and (now - _recall_last_rebuild) < _RECALL_DEBOUNCE_SEC:
                return
            _recall_rebuild_thread = threading.Thread(
                target=_recall_rebuild_worker, args=(latest,),
                name="recall-rebuild", daemon=True,
            )
            _recall_rebuild_thread.start()
    except Exception as e:
        log.exception(f"[RECALL] freshness check failed: {e}")


def _fts5_quote(q: str) -> str:
    return q.replace('"', '""')


def _recall_search(query: str, k: int, scope: str, sources: list[str] | None = None) -> list[dict]:
    """Run keyword (FTS5) + semantic (cosine) searches and merge with RRF.
    Returns list of {source, pane, role, ts, ref, snippet, score} dicts."""
    import sqlite3
    _ensure_recall_index_fresh()
    if not RECALL_INDEX_DB.exists():
        return []

    # Scope filter (conversation pane). Non-conversation sources are unaffected
    # by scope='current' because they don't have a pane.
    pane_filter, pane_params = "", []
    if scope == "current":
        pane_key = getattr(_history_state, "key", "") or ""
        pane_filter  = "AND (source != 'conversation' OR pane = ?)"
        pane_params  = [pane_key or "(main)"]
    elif scope != "all":
        pane_filter  = "AND (source != 'conversation' OR pane = ?)"
        pane_params  = [_history_key(scope) or "(main)"]

    src_filter, src_params = "", []
    if sources:
        placeholders = ",".join("?" * len(sources))
        src_filter   = f"AND source IN ({placeholders})"
        src_params   = list(sources)

    con = sqlite3.connect(str(RECALL_INDEX_DB))
    con.row_factory = sqlite3.Row

    pool = max(20, k * 4)   # over-fetch then RRF-rerank

    # ── 1. Keyword search via FTS5 ─────────────────────────
    keyword_ranks: dict[int, int] = {}
    try:
        fts_sql = (
            "SELECT items.id AS id, "
            "snippet(items_fts, 0, '[[', ']]', '…', 18) AS snip "
            "FROM items_fts JOIN items ON items.id = items_fts.rowid "
            f"WHERE items_fts MATCH ? {pane_filter} {src_filter} "
            "ORDER BY bm25(items_fts) "
            "LIMIT ?"
        )
        # Try the literal phrase first
        try:
            rows = con.execute(fts_sql, [f'"{_fts5_quote(query)}"', *pane_params, *src_params, pool]).fetchall()
        except sqlite3.OperationalError:
            rows = []
        # Fallback: OR-of-words
        if not rows:
            words = [w for w in query.split() if w.strip()]
            if words:
                or_q = " OR ".join(f'"{_fts5_quote(w)}"' for w in words)
                try:
                    rows = con.execute(fts_sql, [or_q, *pane_params, *src_params, pool]).fetchall()
                except sqlite3.OperationalError:
                    rows = []
        snippets_by_id: dict[int, str] = {}
        for rank, r in enumerate(rows):
            keyword_ranks[r["id"]] = rank
            snippets_by_id[r["id"]] = r["snip"]
    except Exception as e:
        log.warning(f"[RECALL] keyword leg failed: {e}")
        snippets_by_id = {}

    # ── 2. Semantic search via cosine over stored embeddings ─
    semantic_ranks: dict[int, int] = {}
    query_emb_blob = _embed_text(query)
    if query_emb_blob:
        qvec = _unpack_embedding(query_emb_blob)
        try:
            emb_sql = (
                "SELECT id, embedding FROM items "
                f"WHERE embedding IS NOT NULL {pane_filter} {src_filter}"
            )
            sims: list[tuple[int, float]] = []
            _rows = con.execute(emb_sql, [*pane_params, *src_params]).fetchall()
            try:
                # Fast path: one vectorised matmul instead of N pure-python dot
                # products. At archive scale (~8k rows x 768 dims) this is the
                # difference between ~0.8s and ~5ms on EVERY message.
                import numpy as _np
                _ids, _blobs = [], []
                for row in _rows:
                    b = row["embedding"]
                    if b and len(b) == EMBED_DIMS * 4:
                        _ids.append(row["id"]); _blobs.append(b)
                if _ids:
                    M = _np.frombuffer(b"".join(_blobs), dtype=_np.float32).reshape(
                        len(_ids), EMBED_DIMS
                    )
                    q = _np.asarray(qvec, dtype=_np.float32)
                    qn = float(_np.linalg.norm(q))
                    Mn = _np.linalg.norm(M, axis=1)
                    denom = Mn * qn
                    scores = _np.where(denom > 0, (M @ q) / _np.where(denom > 0, denom, 1), 0.0)
                    sims = list(zip(_ids, scores.tolist()))
            except Exception:
                sims = []
            if not sims:
                for row in _rows:
                    v = _unpack_embedding(row["embedding"])
                    if v is None: continue
                    sims.append((row["id"], _cosine(qvec, v)))
            sims.sort(key=lambda t: t[1], reverse=True)
            for rank, (rid, _s) in enumerate(sims[:pool]):
                semantic_ranks[rid] = rank
        except Exception as e:
            log.warning(f"[RECALL] semantic leg failed: {e}")

    # ── 3. Reciprocal Rank Fusion ─────────────────────────
    RRF_K = 60.0
    fused: dict[int, float] = {}
    for rid, r in keyword_ranks.items():
        fused[rid] = fused.get(rid, 0) + 1.0 / (RRF_K + r)
    for rid, r in semantic_ranks.items():
        fused[rid] = fused.get(rid, 0) + 1.0 / (RRF_K + r)

    if not fused:
        con.close()
        return []

    top_ids = sorted(fused, key=fused.get, reverse=True)[:k]

    # ── 4. Hydrate top results ─────────────────────────────
    hydrate_sql = (
        f"SELECT id, source, pane, role, ts, ref, content "
        f"FROM items WHERE id IN ({','.join('?' * len(top_ids))})"
    )
    rows = con.execute(hydrate_sql, top_ids).fetchall()
    con.close()

    by_id = {r["id"]: r for r in rows}
    out = []
    for rid in top_ids:
        r = by_id.get(rid)
        if not r:
            continue
        snip = snippets_by_id.get(rid) or (r["content"][:240] + ("…" if len(r["content"]) > 240 else ""))
        out.append({
            "source":  r["source"],
            "pane":    r["pane"],
            "role":    r["role"],
            "ts":      r["ts"],
            "ref":     r["ref"],
            "snippet": snip,
            "score":   round(fused[rid], 4),
        })
    return out


def tool_youtube_upload_video(inp: dict) -> str:
    """Upload a local video file to YouTube. Defensive defaults: private upload
    unless the Captain says otherwise. Returns a markdown link to the new video."""
    try:
        import gyoutube
        if not gyoutube.available():
            return ("YouTube not configured yet, Captain. Run "
                    "`python dashboard\\gyoutube.py <account-name>` to authorize.")
        result = gyoutube.upload_video(
            path=inp["path"],
            title=inp["title"],
            description=inp.get("description", ""),
            tags=inp.get("tags") or None,
            privacy=inp.get("privacy", "private"),
            category=inp.get("category", "22"),
            made_for_kids=bool(inp.get("made_for_kids", False)),
            account=inp.get("account"),
        )
        return (
            f"✓ Uploaded to **{result['account']}** channel: "
            f"[{result['title']}]({result['url']})\n"
            f"Visibility: **{result['privacy']}** · Video ID: `{result['video_id']}`"
        )
    except FileNotFoundError as e:
        return f"Upload failed — file not found: {e}"
    except ValueError as e:
        # Most commonly: ambiguous account when multiple are configured.
        return f"Upload failed — {e}"
    except Exception as e:
        log.exception(f"[tool_youtube_upload_video] {e}")
        return f"Upload failed: {e}"


def tool_youtube_update_video(inp: dict) -> str:
    """Update an existing video's metadata. Skips any field not provided."""
    try:
        import gyoutube
        if not gyoutube.available():
            return "YouTube not configured. Run setup first."
        result = gyoutube.update_video(
            video_id=inp["video_id"],
            title=inp.get("title"),
            description=inp.get("description"),
            tags=inp.get("tags"),
            privacy=inp.get("privacy"),
            category=inp.get("category"),
            account=inp.get("account"),
        )
        return (
            f"✓ Updated [{result['title']}]({result['url']}) on "
            f"**{result['account']}** — visibility: **{result['privacy']}**"
        )
    except ValueError as e:
        return f"Update failed — {e}"
    except Exception as e:
        log.exception(f"[tool_youtube_update_video] {e}")
        return f"Update failed: {e}"


def tool_youtube_set_thumbnail(inp: dict) -> str:
    """Replace a video's thumbnail with a local image."""
    try:
        import gyoutube
        if not gyoutube.available():
            return "YouTube not configured. Run setup first."
        result = gyoutube.set_thumbnail(
            video_id=inp["video_id"],
            image_path=inp["image_path"],
            account=inp.get("account"),
        )
        return (
            f"✓ Thumbnail updated on **{result['account']}** for video "
            f"`{result['video_id']}`."
        )
    except FileNotFoundError as e:
        return f"Thumbnail set failed — image not found: {e}"
    except ValueError as e:
        return f"Thumbnail set failed — {e}"
    except Exception as e:
        log.exception(f"[tool_youtube_set_thumbnail] {e}")
        return f"Thumbnail set failed: {e}"


def tool_pinterest_list_boards(inp: dict) -> str:
    """List the Captain's Pinterest boards."""
    try:
        import gpinterest
        if not gpinterest.available():
            return ("Pinterest not configured yet, Captain. Run "
                    "`python dashboard\\gpinterest.py` to authorize.")
        boards = gpinterest.list_boards(account=inp.get("account"))
        if not boards:
            return "No boards found on this Pinterest account."
        lines = [f"**{len(boards)} boards found:**\n"]
        for b in boards:
            privacy = f" ({b['privacy']})" if b.get("privacy") and b["privacy"] != "PUBLIC" else ""
            lines.append(f"- **{b['name']}** — `{b['id']}` · {b.get('pin_count', '?')} pins{privacy}")
        return "\n".join(lines)
    except ValueError as e:
        return f"Board listing failed — {e}"
    except Exception as e:
        log.exception(f"[tool_pinterest_list_boards] {e}")
        return f"Board listing failed: {e}"


def tool_pinterest_create_pin(inp: dict) -> str:
    """Create/save a pin to one of the Captain's boards."""
    try:
        import gpinterest
        if not gpinterest.available():
            return ("Pinterest not configured yet, Captain. Run "
                    "`python dashboard\\gpinterest.py` to authorize.")
        result = gpinterest.create_pin(
            board_id=inp["board_id"],
            image_url=inp["image_url"],
            title=inp.get("title"),
            description=inp.get("description"),
            link=inp.get("link"),
            account=inp.get("account"),
        )
        return (
            f"✓ Pin created: [{result.get('title') or 'Untitled'}]"
            f"({result.get('url', 'https://pinterest.com')})\n"
            f"Board: `{inp['board_id']}` · Pin ID: `{result.get('id', '?')}`"
        )
    except ValueError as e:
        return f"Pin creation failed — {e}"
    except Exception as e:
        log.exception(f"[tool_pinterest_create_pin] {e}")
        return f"Pin creation failed: {e}"


def tool_search_history(query: str, k: int = 5, scope: str = "current",
                        sources: str | list | None = None) -> str:
    """Search every past turn, memory entry, briefing item, and standing order.

    Args:
        query:   words/phrase to search for. Plain text works fine.
        k:       max matches to return (default 5, max 20).
        scope:   'current' (active pane only for conversations) (default),
                 'all' (every pane), or the literal project path of a specific pane.
                 Non-conversation sources are always included regardless of scope.
        sources: optional filter — list or comma-separated string of source types
                 to include. Valid: 'conversation', 'memory', 'briefing', 'order'.
                 Default: all sources.

    Returns: formatted match list with source-tagged snippets.
    """
    if not query or not query.strip():
        return "search_history error: empty query"
    k = max(1, min(20, int(k or 5)))
    if isinstance(sources, str):
        sources = [s.strip() for s in sources.split(",") if s.strip()]

    hits = _recall_search(query, k, scope, sources)
    if not hits:
        scope_label = scope if scope in ("current", "all") else f"pane '{scope}'"
        return f"No matches in {scope_label} for: {query}"

    lines = [f"Found {len(hits)} match(es) for: {query}", ""]
    for h in hits:
        if h["source"] == "conversation":
            pane_label = h["pane"] if h["pane"] != "(main)" else "main"
            ts_part = f" {h['ts']}" if h['ts'] else ""
            header  = f"[conv · {pane_label} · {h['role']}{ts_part}]"
        else:
            header  = f"[{h['source']} · {h['ref']}]"
        lines.append(header)
        lines.append(h["snippet"])
        lines.append("")
    return "\n".join(lines).rstrip()


def auto_recall_hint(user_message: str, scope: str = "all",
                     min_chars: int = 12, min_score: float = 0.015,
                     k: int = 3) -> str:
    """Proactively pull the most relevant items from the memory banks for this
    incoming message and return a compact block to splice into the prompt.
    Returns '' when nothing clears the noise floor.

    Cross-pane by DEFAULT (scope='all'): context that lives in OTHER panes — a
    project window, a standing order, an older archived turn — surfaces here
    without the Captain having to say 'search your memory banks'. That is the
    whole point: recall happens on every turn, automatically.

    Best-effort — any failure returns '' so a recall hiccup never blocks a turn.
    Thresholds are deliberately looser than the old single-hit hint so genuinely
    relevant context is not silently dropped, while the score floor still keeps
    pure-noise matches out."""
    if not user_message or len(user_message.strip()) < min_chars:
        return ""
    try:
        hits = _recall_search(user_message, k=k, scope=scope)
    except Exception:
        return ""
    lines = []
    for h in hits:
        if h.get("score", 0) < min_score:
            continue
        snip = (h.get("snippet") or "").replace("\n", " ").strip()
        if not snip:
            continue
        if len(snip) > 220:
            snip = snip[:217] + "…"
        src_tag = h.get("source", "")
        if src_tag == "conversation":
            where = f"convo · {h.get('pane', '?')} · turn {h.get('ref', '?')}"
        else:
            where = f"{src_tag} · {h.get('ref', '?')}"
        lines.append(f"  • ({where}) {snip}")
    if not lines:
        return ""
    return (
        "[memory-bank auto-recall] Items from your archive (across ALL panes) that "
        "may bear on the Captain's message below. Weave in any that are genuinely "
        "relevant, and call search_history if you need the full context; ignore "
        "the rest. Do not mention this block unless it helped.\n"
        + "\n".join(lines)
        # Explicit terminator. On a pane's first turn there is no recent-
        # conversation block, so the user's message follows this block bare
        # and unlabeled. When a recall bullet quoted a near-identical earlier
        # message, the model could not tell where the recall ended and the real
        # message began, and answered that the message "arrived empty".
        + "\n[end of auto-recall. The user's actual message follows below.]"
    )


# ── Session resume: "what were we working on last time?" across ALL panes ──────
# auto_recall_hint surfaces *topically relevant* snippets, but a generic ask like
# "what were we working on last time" has no keyword overlap with the actual work,
# so semantic recall misses it. This block answers it deterministically: read the
# permanent archive, group by pane, and report the last activity of EVERY chat
# window — not just the one the Captain happens to be typing in.

_RESUME_PATTERNS = (
    "what were we working on", "what was i working on", "what were we doing",
    "what was i doing", "what have we been working on", "what were we up to",
    "where did we leave off", "where did i leave off", "where were we",
    "where we left off", "left off last time", "pick up where", "pick back up",
    "resume where", "catch me up", "catch you up", "what did we do last",
    "what were we last", "status across", "status of each", "across all panes",
    "across the panes", "across my panes", "all my chat windows", "other chat windows",
    "every chat window", "each chat window", "each pane", "all the panes",
    "what was everyone working on", "where everything left off", "where each",
)


def _pane_label_from_key(pane_key: str) -> str:
    """Turn a history key ('C:\\...\\Folder::paneid' or '' or '(main)') into a
    Captain-friendly label — the project folder name."""
    if not pane_key or pane_key == "(main)":
        return "Main computer (no project folder)"
    path = pane_key.split("::", 1)[0].strip()
    if not path:
        return "Main computer (no project folder)"
    base = os.path.basename(path.rstrip("\\/"))
    return base or path


def _is_resume_query(message: str) -> bool:
    """True when the Captain is asking to be caught up on prior work, rather than
    giving a fresh task. Kept conservative — only fires on short, clearly
    resume-shaped asks so it never hijacks a real instruction."""
    if not message:
        return False
    m = message.strip().lower()
    if len(m) > 240:  # long messages are tasks/pastes, not "catch me up"
        return False
    if any(p in m for p in _RESUME_PATTERNS):
        return True
    # Secondary combo: "last time" / "earlier" paired with a work verb.
    if ("last time" in m or "earlier" in m or "before" in m) and any(
        w in m for w in ("working", "doing", "left off", "build", "we on", "i on")
    ):
        return True
    return False


def _local_stamp(ts: str) -> str:
    """UTC ISO -> short local-time label like 'Nov 18 4:59 PM'."""
    try:
        dt = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
        return dt.strftime("%b %d %I:%M %p").replace(" 0", " ")
    except Exception:
        return ""


def _pane_resume_digest(max_folders: int = 12, snippet_chars: int = 220,
                        exclude_user_text: str = "") -> str:
    """Read the permanent archive and return a 'where each thread left off'
    digest ordered most-recent-first. Best-effort; any failure returns ''.

    Turns are paired PER PANE (one user message plus the reply that followed),
    then grouped by project folder. A folder shows its most recent thread plus
    up to two other windows that were active within a day of it, because the
    Captain often runs several panes in one folder and the newest one alone
    hides the rest.

    Skipped: the message that triggered this digest, and earlier resume
    exchanges (a reply tagged kind=resume_digest, or a short resume-shaped
    question), which would otherwise mask the real work in that pane.

    A user message with no reply is shown as unanswered: the turn is still
    running in another pane, or it was lost before the turn journal existed.
    A reply tagged turn_state=interrupted is shown as interrupted, with the
    progress it made."""
    try:
        if not CONVERSATION_ARCHIVE_FILE.exists():
            return ""
        # Tail the archive: only the most recent turns matter for "last activity".
        with open(CONVERSATION_ARCHIVE_FILE, "rb") as f:
            f.seek(0, 2)
            size = f.tell()
            back = min(size, 2_500_000)
            f.seek(size - back)
            raw = f.read().decode("utf-8", "replace")
        lines = raw.splitlines()
        if back < size and lines:
            lines = lines[1:]  # drop the partial first line from a mid-file seek

        trigger = _norm_turn_text(exclude_user_text).lower()
        # pane_key -> {"folder", "cur": open pair or None, "last": last good pair}
        panes: dict = {}

        def _close(st: dict) -> None:
            pair = st["cur"]
            st["cur"] = None
            if not pair or pair["skip"]:
                return
            if not (pair["user"] or pair["asst"]):
                return
            st["last"] = pair

        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except Exception:
                continue
            pane = rec.get("pane", "(main)") or "(main)"
            role = rec.get("role", "?")
            ts = rec.get("ts", "") or ""
            content = (rec.get("content") or "").strip()
            if not content:
                continue
            st = panes.get(pane)
            if st is None:
                folder = "" if pane == "(main)" else pane.split("::", 1)[0].strip().lower()
                st = panes[pane] = {"folder": folder, "cur": None, "last": None}
            if role == "user":
                _close(st)
                norm = _norm_turn_text(content).lower()
                if trigger and norm == trigger:
                    # This very question; its reply (if any) is skipped too.
                    st["cur"] = {"user": "", "asst": "", "ts": ts, "skip": True,
                                 "interrupted": False}
                    continue
                is_resume_ask = len(norm) <= 80 and _is_resume_query(norm)
                st["cur"] = {"user": content, "asst": "", "ts": ts,
                             "skip": is_resume_ask, "interrupted": False}
            elif role == "assistant":
                pair = st["cur"]
                if pair is None:
                    pair = st["cur"] = {"user": "", "asst": "", "ts": ts,
                                        "skip": False, "interrupted": False}
                if rec.get("kind") == "resume_digest":
                    pair["skip"] = True
                pair["asst"] = content
                pair["ts"] = max(pair["ts"], ts)
                pair["interrupted"] = rec.get("turn_state") == "interrupted"
        for st in panes.values():
            _close(st)

        # Group panes by folder, newest pane first.
        by_folder: dict = {}
        for pane, st in panes.items():
            if st["last"]:
                by_folder.setdefault(st["folder"], []).append((pane, st["last"]))
        if not by_folder:
            return ""
        for lst in by_folder.values():
            lst.sort(key=lambda pp: pp[1]["ts"], reverse=True)
        ordered = sorted(by_folder.items(), key=lambda kv: kv[1][0][1]["ts"], reverse=True)

        def _readable(s: str) -> str:
            """Render an ask_options marker as the question it asked, and drop
            other dashboard markers, so the reply ending reads as prose."""
            def _ask(m):
                try:
                    o = json.loads(m.group(1))
                    opts = " / ".join(str(x) for x in (o.get("options") or [])[:6])
                    return f' [asked the Captain: "{o.get("question", "")}" options: {opts}]'
                except Exception:
                    return " [asked the Captain a question]"
            s = re.sub(r"<<ask_options>>(.*?)<</ask_options>>", _ask, s or "", flags=re.S)
            return re.sub(r"<<(\w+)>>.*?<</\1>>", " ", s, flags=re.S)

        def _clip(s: str, n: int = snippet_chars) -> str:
            s = _norm_turn_text(s)
            if s.startswith("[AUTOMATED REPORT-BACK"):
                return "(automated report-back from a background job he started)"
            return s[: n - 1] + "…" if len(s) > n else s

        def _clip_reply(s: str) -> str:
            """Opening plus ending: the ending says where the work stands."""
            s = _norm_turn_text(_readable(s))
            if len(s) <= snippet_chars + 120:
                return s
            return s[:100].rstrip() + " … " + s[-snippet_chars:].lstrip()

        def _window(pane: str) -> str:
            sid = pane.split("::", 1)[1] if "::" in pane else ""
            return sid.rsplit("-", 1)[-1] if "-" in sid else ""

        def _within_days(a: str, b: str, days: float) -> bool:
            try:
                ta = datetime.datetime.fromisoformat(a.replace("Z", "+00:00"))
                tb = datetime.datetime.fromisoformat(b.replace("Z", "+00:00"))
                return abs((ta - tb).total_seconds()) <= days * 86400
            except Exception:
                return False

        rows = []
        overall_newest = ordered[0][1][0][1]["ts"]
        for folder, lst in ordered[:max_folders]:
            label = _pane_label_from_key(folder)
            newest_ts = lst[0][1]["ts"]
            # Sibling windows only for folders active in the last few days, so
            # the digest stays short; older folders get their newest thread.
            recent = _within_days(newest_ts, overall_newest, 3)
            shown = [lst[0]] + ([pp for pp in lst[1:3] if _within_days(pp[1]["ts"], newest_ts, 1)]
                                if recent else [])
            for i, (pane, pair) in enumerate(shown):
                tag_bits = []
                win = _window(pane)
                if len(shown) > 1 and win:
                    tag_bits.append(f"window {win}")
                stamp = _local_stamp(pair["ts"])
                if stamp:
                    tag_bits.append(stamp)
                head = label if i == 0 else f"{label} (another window)"
                if tag_bits:
                    head += f" [{', '.join(tag_bits)}]"
                parts = []
                if pair["user"]:
                    parts.append(f'Captain asked: "{_clip(pair["user"])}"')
                if pair["interrupted"]:
                    parts.append(f'reply was INTERRUPTED before finishing: "{_clip_reply(pair["asst"])}"')
                elif pair["asst"]:
                    parts.append(f'you replied: "{_clip_reply(pair["asst"])}"')
                else:
                    parts.append("NO reply recorded (still running in that pane, or cut off by a restart)")
                rows.append(f"  • {head}: {' → '.join(parts)}")
        if not rows:
            return ""
        return (
            "[session resume: where each chat pane left off]\n"
            "The Captain is asking what was being worked on previously. Below is the "
            "LAST activity in each project folder across ALL chat panes, most recent "
            "first (times are in the Captain's local time). Lead with the single most "
            "recent thread and say exactly where it stopped; call out anything "
            "interrupted or unanswered, since that is usually the unfinished work. "
            "Then summarize the rest in your own words. Do not dump it verbatim. Call "
            "search_history(scope='all') for deeper detail on any thread.\n"
            + "\n".join(rows)
        )
    except Exception as e:
        log.warning(f"[RESUME] digest build failed: {e}")
        return ""


def resume_digest_hint(message: str) -> str:
    """Return the per-folder resume digest ONLY when the message is a resume-type
    ask; '' otherwise. Safe to call on every turn at each prompt-assembly site.
    Flags the turn so its reply is archived as kind=resume_digest and skipped
    by the next digest."""
    if not _is_resume_query(message):
        return ""
    digest = _pane_resume_digest(exclude_user_text=message)
    if digest:
        _history_state.resume_fired = True
    return digest


def tool_session_resume() -> str:
    """Tool entrypoint: cross-pane 'where did we leave off' digest, on demand."""
    digest = _pane_resume_digest()
    return digest or "No prior chat activity found in any pane yet, Captain."


# Lazy-load the desktop_control module so missing pyautogui doesn't break boot.
_dc_mod = None
def _get_dc():
    global _dc_mod
    if _dc_mod is None:
        try:
            import desktop_control as _mod
            _dc_mod = _mod
        except ImportError as e:
            log.warning(f"[DESKTOP] module unavailable: {e}")
            return None
    return _dc_mod


def _desktop_call(action_fn) -> str:
    """Invoke a desktop_control.* call and return a string for the tool result.
    Catches missing pyautogui, the kill-switch, and runtime errors uniformly."""
    dc = _get_dc()
    if dc is None:
        return "Desktop control unavailable — install with: pip install pyautogui pillow"
    try:
        result = action_fn(dc)
        return json.dumps(result) if isinstance(result, dict) else str(result)
    except PermissionError as e:
        return str(e)
    except RuntimeError as e:
        return str(e)
    except Exception as e:
        log.exception("Desktop action failed")
        return f"Desktop action failed: {e}"


# Lazy-load the mail module too. No external deps — pure stdlib — so this
# basically never fails, but the wrapper keeps tool-result serialization
# uniform with the desktop tools.
_mail_mod = None
def _get_mail():
    global _mail_mod
    if _mail_mod is None:
        try:
            import mail as _mod
            _mail_mod = _mod
        except ImportError as e:
            log.warning(f"[MAIL] module unavailable: {e}")
            return None
    return _mail_mod


def _mail_call(action_fn) -> str:
    m = _get_mail()
    if m is None:
        return "Mail module unavailable."
    try:
        result = action_fn(m)
        if isinstance(result, (list, dict)):
            return json.dumps(result, default=str)
        return str(result)
    except KeyError as e:
        return f"Missing required field: {e}"
    except Exception as e:
        log.exception("Mail action failed")
        return f"Mail action failed: {e}"


def _mail_llm_ollama(prompt: str, system: str, model: str, url: str,
                     timeout: int = 150) -> str:
    """One-shot completion via a LOCAL Ollama model (/api/chat, stream:false).

    Used when the email cockpit brain is set to an on-device model for privacy:
    the message content is sent only to localhost, never to any cloud API.
    Returns the raw text (empty string on failure — callers handle gracefully).
    """
    try:
        _ensure_ollama_daemon()   # best-effort: wake `ollama serve` if it is asleep
    except Exception:
        pass
    body = json.dumps({
        "model":    model,
        "stream":   False,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user",   "content": prompt},
        ],
    }).encode("utf-8")
    try:
        req = urllib.request.Request(url, data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        return ((payload.get("message") or {}).get("content") or "").strip()
    except Exception as e:
        log.warning(f"[MAIL-LLM/ollama] {e}")
        return ""


def _mail_llm(prompt: str, system: str, tier: str = "claude-cli-haiku",
              timeout: int = 150) -> str:
    """One-shot LLM completion for mail tasks (summarize / triage / reply / agent).

    Deliberately does NOT load the full Data soul + tool docs — a tiny task
    system prompt keeps it fast and cheap. `tier` selects the model via PROVIDERS.
    Returns the raw text (empty string on failure — callers handle gracefully).

    Mail-brain override: if MAIL_PROVIDER names an available provider (e.g. a
    local Ollama model the buyer picked for privacy), it wins over the per-task
    `tier` and every email AI call routes through it. Empty MAIL_PROVIDER keeps
    the original cloud behaviour (Claude Haiku/Sonnet by task).
    """
    eff = tier
    if MAIL_PROVIDER and MAIL_PROVIDER in PROVIDERS and _provider_available(MAIL_PROVIDER):
        eff = MAIL_PROVIDER
    cfg = PROVIDERS.get(eff) or PROVIDERS.get(tier) or PROVIDERS.get("claude-cli") or {}

    # Local path — run fully on-device via Ollama (nothing leaves localhost).
    if cfg.get("kind") == "http":
        return _mail_llm_ollama(prompt, system, cfg.get("model", "qwen2.5:3b"),
                                cfg.get("url", OLLAMA_CHAT_URL), timeout)

    # Cloud path — Claude subscription CLI (default).
    exe = _provider_executable("claude-cli")
    if not exe:
        return ""
    model = cfg.get("model", OPUS_ALIAS)
    sf = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8")
    sf.write(system); sf.close()
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    env["NODE_OPTIONS"] = (env.get("NODE_OPTIONS", "") + " --no-deprecation").strip()
    try:
        r = subprocess.run(
            [exe, "--print", "--output-format", "text", "--model", model,
             "--dangerously-skip-permissions", "--system-prompt-file", sf.name],
            input=prompt, capture_output=True, text=True, encoding="utf-8",
            env=env, timeout=timeout)
        return (r.stdout or "").strip()
    except Exception as e:
        log.warning(f"[MAIL-LLM] {e}")
        return ""
    finally:
        try: os.unlink(sf.name)
        except OSError: pass


def _mail_llm_json(prompt: str, system: str, tier: str = "claude-cli-haiku",
                   timeout: int = 180):
    """Like _mail_llm but parses a JSON object/array out of the reply."""
    raw = _mail_llm(prompt, system, tier, timeout)
    if not raw:
        return None
    # Strip code fences.
    txt = re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.MULTILINE).strip()
    # Fast path: the whole reply is already valid JSON.
    try:
        return json.loads(txt)
    except Exception:
        pass
    # Otherwise locate the OUTERMOST JSON value: whichever of { or [ opens
    # first wins. (Trying [ first would slice an inner array out of an object
    # like {"actions":[...]} and wrongly return a list.)
    candidates = []
    for opener, closer in (("{", "}"), ("[", "]")):
        i, j = txt.find(opener), txt.rfind(closer)
        if i != -1 and j != -1 and j > i:
            candidates.append((i, txt[i:j + 1]))
    for _, chunk in sorted(candidates):   # earliest opener = outermost value
        try:
            return json.loads(chunk)
        except Exception:
            continue
    return None


# Lazy-load the Google Calendar module. Surfaces a clear error if google-auth
# libs aren't installed, or if the OAuth flow hasn't been completed yet.
_gcal_mod = None
def _get_gcal():
    global _gcal_mod
    if _gcal_mod is None:
        try:
            import gcalendar as _mod
            _gcal_mod = _mod
        except ImportError as e:
            log.warning(f"[GCAL] module unavailable: {e}")
            return None
    return _gcal_mod


def _gcal_call(action_fn) -> str:
    g = _get_gcal()
    if g is None:
        return "Calendar module unavailable."
    try:
        result = action_fn(g)
        if isinstance(result, (list, dict)):
            return json.dumps(result, default=str)
        return str(result)
    except KeyError as e:
        return f"Missing required field: {e}"
    except RuntimeError as e:
        return str(e)  # surfaces OAuth-not-set-up messages cleanly
    except Exception as e:
        log.exception("Calendar action failed")
        return f"Calendar action failed: {e}"


TOOL_HANDLERS = {
    "spawn_workspaces":      lambda inp: tool_spawn_workspaces(inp.get("workspaces", [])),
    "create_standing_order": lambda inp: tool_create_standing_order(inp),
    "web_search":     lambda inp: tool_web_search(inp["query"]),
    "web_extract":    lambda inp: tool_web_extract(inp["url"]),
    "read_file":      lambda inp: tool_read_file(inp["path"]),
    "write_file":     lambda inp: tool_write_file(inp["path"], inp["content"]),
    "list_directory": lambda inp: tool_list_directory(inp.get("path", "")),
    "terminal":       lambda inp: tool_terminal(inp["command"]),
    "remember":        lambda inp: tool_remember(inp["note"], inp.get("category", "General")),
    "recall_memory":   lambda inp: tool_recall_memory(str((inp or {}).get("query") or "")),
    "execute_python":  lambda inp: tool_execute_python(inp["code"], inp.get("timeout", 30)),
    "read_clipboard":  lambda inp: tool_read_clipboard(),
    "write_clipboard": lambda inp: tool_write_clipboard(inp["text"]),
    "take_screenshot": lambda inp: tool_take_screenshot(),
    "load_skill":      lambda inp: tool_load_skill(inp["skill_name"]),
    "search_history":  lambda inp: tool_search_history(inp["query"], inp.get("k", 5), inp.get("scope", "current"), inp.get("sources")),
    "session_resume":  lambda inp: tool_session_resume(),
    "start_background_job":  lambda inp: tool_start_background_job(inp),
    "check_background_jobs": lambda inp: tool_check_background_jobs(inp),
    "youtube_upload_video":  lambda inp: tool_youtube_upload_video(inp),
    "youtube_update_video":   lambda inp: tool_youtube_update_video(inp),
    "youtube_set_thumbnail":  lambda inp: tool_youtube_set_thumbnail(inp),
    # ── Pinterest ──
    "pinterest_list_boards":  lambda inp: tool_pinterest_list_boards(inp),
    "pinterest_create_pin":   lambda inp: tool_pinterest_create_pin(inp),
    # ── Desktop control (DIY tools — work under claude-api + ollama) ──
    "desktop_click":           lambda inp: _desktop_call(lambda dc: dc.mouse_click(inp.get("x"), inp.get("y"), inp.get("button", "left"), inp.get("clicks", 1))),
    "desktop_move":            lambda inp: _desktop_call(lambda dc: dc.mouse_move(inp["x"], inp["y"])),
    "desktop_drag":            lambda inp: _desktop_call(lambda dc: dc.mouse_drag(inp["start_x"], inp["start_y"], inp["end_x"], inp["end_y"])),
    "desktop_type":            lambda inp: _desktop_call(lambda dc: dc.type_text(inp["text"])),
    "desktop_key":             lambda inp: _desktop_call(lambda dc: dc.key_press(inp["keys"])),
    "desktop_scroll":          lambda inp: _desktop_call(lambda dc: dc.scroll(inp["amount"], inp.get("x"), inp.get("y"))),
    "desktop_cursor_position": lambda inp: _desktop_call(lambda dc: dc.cursor_position()),
    "desktop_screen_size":     lambda inp: _desktop_call(lambda dc: dc.screen_size()),
    # ── Mail (multi-inbox IMAP/SMTP) ──
    "mail_inboxes":  lambda inp: _mail_call(lambda m: m.list_accounts()),
    "mail_unread":   lambda inp: _mail_call(lambda m: m.list_unread(inp.get("account"), int(inp.get("limit", 20)))),
    "mail_search":   lambda inp: _mail_call(lambda m: m.search(inp["query"], inp.get("account"), int(inp.get("limit", 10)))),
    "mail_read":     lambda inp: _mail_call(lambda m: m.read_message(inp["account"], inp["message_id"])),
    "mail_draft":    lambda inp: _mail_call(lambda m: m.draft(
        inp["to"], inp["subject"], inp["body"],
        from_account=inp.get("from_account"), from_identity=inp.get("from_identity"),
        cc=inp.get("cc"), in_reply_to=inp.get("in_reply_to"))),
    "mail_send":     lambda inp: _mail_call(lambda m: m.send(
        inp["to"], inp["subject"], inp["body"],
        from_account=inp.get("from_account"), from_identity=inp.get("from_identity"),
        cc=inp.get("cc"), bcc=inp.get("bcc"), in_reply_to=inp.get("in_reply_to"))),
    # ── Google Calendar ──
    "calendar_list_calendars":  lambda inp: _gcal_call(lambda g: g.list_calendars()),
    "calendar_list_events":     lambda inp: _gcal_call(lambda g: g.list_events(
        calendar_id=inp.get("calendar_id", "primary"),
        time_min=inp.get("time_min"),
        time_max=inp.get("time_max"),
        max_results=int(inp.get("max_results", 20)),
        query=inp.get("query"))),
    "calendar_create_event":    lambda inp: _gcal_call(lambda g: g.create_event(
        summary=inp["summary"], start=inp["start"], end=inp["end"],
        calendar_id=inp.get("calendar_id", "primary"),
        description=inp.get("description"),
        location=inp.get("location"),
        attendees=inp.get("attendees"),
        timezone_str=inp.get("timezone_str"))),
    "calendar_update_event":    lambda inp: _gcal_call(lambda g: g.update_event(
        event_id=inp["event_id"],
        calendar_id=inp.get("calendar_id", "primary"),
        summary=inp.get("summary"),
        start=inp.get("start"),
        end=inp.get("end"),
        description=inp.get("description"),
        location=inp.get("location"))),
    "calendar_delete_event":    lambda inp: _gcal_call(lambda g: g.delete_event(
        event_id=inp["event_id"],
        calendar_id=inp.get("calendar_id", "primary"))),
    "calendar_free_busy":       lambda inp: _gcal_call(lambda g: g.free_busy(
        time_min=inp["time_min"],
        time_max=inp["time_max"],
        calendar_ids=inp.get("calendar_ids"))),
    # ── Native Anthropic computer tool — only reaches here for claude-api* providers.
    # Returns a dict ({"text": ...} or {"image_b64": ...}); _build_tool_result
    # special-cases the image case into a real image block.
    "computer": lambda inp: (_get_dc().execute_computer_action(**inp) if _get_dc() else {"text": "Desktop control unavailable — install pyautogui"}),
}


def _build_tool_result(block, result) -> dict:
    """Build a tool_result block. Special-cases the native computer tool's
    screenshot action — its {"image_b64": ...} return becomes a real image block
    so the model can see the screen after acting."""
    if isinstance(result, dict) and result.get("image_b64"):
        return {
            "type": "tool_result",
            "tool_use_id": block.id,
            "content": [{
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": result["image_b64"],
                },
            }],
        }
    if isinstance(result, dict):
        result = result.get("text") or json.dumps(result)
    return {
        "type": "tool_result",
        "tool_use_id": block.id,
        "content": str(result),
    }


# ── Provider-aware tool list ─────────────────────────────────────
COMPUTER_USE_BETA = "computer-use-2025-01-24"

def _provider_supports_native_computer(provider_id: str) -> bool:
    """Native Anthropic `computer` tool is API-only. The API providers were
    removed by Captain order (2026-05-30) to prevent accidental billing, so
    no current provider supports the native computer tool. CLI providers use
    the desktop_* DIY tools instead. Returns False unconditionally."""
    return False


def _native_computer_tool_def() -> dict:
    """Anthropic computer-tool definition. Pulls real screen dims so the model
    emits coordinates in the right space."""
    try:
        sz = _get_dc().screen_size()
        w, h = sz["width"], sz["height"]
    except Exception:
        w, h = 1920, 1080
    return {
        "type": "computer_20250124",
        "name": "computer",
        "display_width_px":  int(w),
        "display_height_px": int(h),
        "display_number":    1,
    }


def _tools_for_provider(provider_id: str, with_cache: bool = True) -> list:
    """TOOLS + native computer tool (when provider supports it).
    Mirrors _tools_with_cache() — last tool gets a cache_control breakpoint."""
    base = list(TOOLS)
    if _provider_supports_native_computer(provider_id):
        base.append(_native_computer_tool_def())
    if not base:
        return base
    if with_cache:
        out = [dict(t) for t in base]
        out[-1] = {**out[-1], "cache_control": {"type": "ephemeral"}}
        return out
    return base


def execute_tool(name: str, inputs: dict) -> str:
    handler = TOOL_HANDLERS.get(name)
    if not handler:
        _record_tool_result(name, False)
        return f"Unknown tool: {name}"
    log.info(f"[TOOL] {name}({json.dumps(inputs)[:120]})")
    try:
        result = handler(inputs)
        log.info(f"[TOOL] {name} → {str(result)[:120]}")
        _record_tool_result(name, True)
        return result
    except Exception as e:
        log.exception(f"[TOOL] {name} error: {e}")
        _record_tool_result(name, False)
        return f"Tool error: {e}"


MAX_TOKENS = 8192
MAX_LOOPS  = 5
MAX_HISTORY = 20    # rolling window of last N turns kept in prompt (lowered from 40 — cuts per-request cost in half when cache is cold)

def ask_hermes(message: str, project_path: str = "") -> str:
    """Agentic loop: Opus + tools. Runs until Data gives a final text response."""
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not anthropic_key:
        return "I am unable to reach the main computer core, Captain. No API key is configured."

    try:
        import anthropic
    except ImportError:
        return "The anthropic package is not installed, Captain."

    client = anthropic.Anthropic(api_key=anthropic_key)
    soul = _load_soul()  # fresh per request — picks up new skills/memories without restart

    # Add user turn to history
    conversation_history.append({"role": "user", "content": message})
    if len(conversation_history) > MAX_HISTORY:
        del conversation_history[:-MAX_HISTORY]

    # Compress history if too long, then build working copy
    if len(conversation_history) > MAX_HISTORY:
        compressed = _compress_history(conversation_history, client, soul)
        conversation_history.clear()
        conversation_history.extend(compressed)
    messages = [dict(m) for m in conversation_history]

    # Tell DATA which project is open — he reads files with tools as needed
    active_path = project_path or _project_path
    if active_path:
        messages = [
            {"role": "user",      "content": f"[Active project: {active_path}]\nUse your read_file and list_directory tools to access specific files when needed."},
            {"role": "assistant", "content": "Understood, Captain. I am aware of the active project and will read files directly when required."},
        ] + messages

    # Ship notification — one-shot background-job results (self-update, etc.).
    try:
        _notif = _data_notification_hint()
        if _notif:
            messages = [
                {"role": "user",      "content": _notif},
                {"role": "assistant", "content": "Understood — I will relay that and act on it."},
            ] + messages
    except Exception as e:
        log.warning(f"[data-notify] inject failed: {e}")

    # Auto-recall hint: quietly surface the single most relevant past item if
    # one strongly matches the user's current message. Silent when nothing is
    # confidently relevant. Best-effort — never blocks the turn on failure.
    try:
        hint = auto_recall_hint(message)
        if hint:
            messages = [
                {"role": "user",      "content": hint},
                {"role": "assistant", "content": "Acknowledged — I will use that recall if relevant."},
            ] + messages
    except Exception as e:
        log.warning(f"[RECALL] auto-hint failed: {e}")

    # Session resume: when the Captain asks "what were we working on last time"
    # (or similar), splice in a deterministic per-pane digest of where EVERY chat
    # window left off — not just this one. Fires only on resume-shaped asks.
    try:
        _resume = resume_digest_hint(message)
        if _resume:
            messages = [
                {"role": "user",      "content": _resume},
                {"role": "assistant", "content": "Understood — I will summarize where each pane left off."},
            ] + messages
    except Exception as e:
        log.warning(f"[RESUME] non-stream inject failed: {e}")

    final_text = ""

    try:
        for loop in range(MAX_LOOPS):
            log.info(f"[AGENT] loop={loop} messages={len(messages)}")
            _set_status("thinking", f"Processing — cycle {loop + 1}")
            _apply_conversation_cache(messages)
            pid = _current_provider_id()
            tools = _tools_for_provider(pid)
            needs_beta = _provider_supports_native_computer(pid)
            api = client.beta.messages if needs_beta else client.messages
            kw = dict(
                model=MODEL,
                max_tokens=MAX_TOKENS,
                system=[{"type": "text", "text": soul, "cache_control": {"type": "ephemeral"}}],
                tools=tools,
                messages=messages,
            )
            if needs_beta:
                kw["betas"] = [COMPUTER_USE_BETA]
            resp = api.create(**kw)

            if resp.stop_reason == "end_turn":
                _set_status("responding")
                # Extract final text
                for block in resp.content:
                    if hasattr(block, "text"):
                        final_text += block.text
                # Save assistant turn to persistent history
                conversation_history.append({
                    "role": "assistant",
                    "content": final_text.strip()
                })
                # Trim and persist to disk
                if len(conversation_history) > MAX_HISTORY:
                    del conversation_history[:-MAX_HISTORY]
                _save_history(conversation_history)
                global _session_turns
                _session_turns += 1
                break

            elif resp.stop_reason == "tool_use":
                # Append assistant's tool-use blocks to working messages
                messages.append({"role": "assistant", "content": resp.content})

                # Execute each tool and collect results
                tool_results = []
                for block in resp.content:
                    if block.type == "tool_use":
                        label  = _TOOL_LABELS.get(block.name, block.name.replace("_", " ").title())
                        # Build a short detail string from the most relevant input field
                        inp    = block.input or {}
                        detail = (inp.get("query") or inp.get("url") or inp.get("path") or
                                  inp.get("skill_name") or inp.get("command") or
                                  inp.get("note") or inp.get("text") or inp.get("action") or "")
                        if detail and len(detail) > 60:
                            detail = detail[:57] + "..."
                        _set_status("tool", f"{label}{': ' + detail if detail else ''}")
                        result = execute_tool(block.name, block.input)
                        tool_results.append(_build_tool_result(block, result))

                messages.append({"role": "user", "content": tool_results})

            else:
                # Unexpected stop reason
                log.warning(f"[AGENT] unexpected stop_reason={resp.stop_reason}")
                for block in resp.content:
                    if hasattr(block, "text"):
                        final_text += block.text
                break

        if not final_text:
            final_text = "I have completed the requested operations, Captain."

        return final_text.strip()

    except Exception as e:
        log.exception(f"[AGENT] error: {e}")
        # Roll back the user message
        if conversation_history and conversation_history[-1]["role"] == "user":
            conversation_history.pop()
        return f"My neural matrix encountered an error, Captain. ({e})"
    finally:
        _set_status("idle")


# ══════════════════════════════════════════════════════════════════════════
# SHORT-TERM MEMORY: the "Recent conversation" block
# ══════════════════════════════════════════════════════════════════════════
# Every CLI turn is a fresh, stateless subprocess, so this pane's recent turns
# reach the model only as text pasted at the top of the prompt. Until
# 2026-11-03 all three prompt builders used a flat rule carried over from the
# first build: the last 12 messages, each cut to its FIRST 600 characters.
# That kept the wrong end of Data's replies. A stored reply opens with the
# step-by-step narration and ends with the actual answer (plus any
# ask_options question). On measured real pane histories 76% of stored
# replies lost their conclusion (63% of their text on average), and a
# clicked option arrived without the question it answered.
#
# The budget below keeps the latest reply nearly whole and older replies by
# their ending. Measured cost: the whole block tops out near 3K tokens, about
# 5% of the ~62K-token context every model call already carries, and one
# avoided archive lookup (a full extra model call) pays for many turns of it.
# The Claude, Codex and Gemini runners all send the prompt over stdin, so the
# bigger block never meets the 32,767-char Windows command-line cap.
HISTORY_CHAR_BUDGET = 12000  # whole block, filled newest-first (~3K tokens)
HISTORY_LAST_REPLY  = 6000   # Data's latest reply: what "continue", "yes" or an option click answers
HISTORY_LAST_ASK    = 2000   # the Captain's message that reply answered
HISTORY_OLDER_REPLY = 1000   # older replies keep their ending, where the conclusion is
HISTORY_OLDER_ASK   = 500    # older Captain messages keep their opening and closing


def _history_clip_tail(text: str, limit: int) -> str:
    """Keep the END of a reply (its conclusion), starting at the first clean
    sentence or word boundary so the excerpt never opens mid-word."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = len(text) - limit
    window = text[cut:cut + 300]
    stops = [window.find(s) + len(s) for s in ("\n", ". ", "? ", "! ")
             if window.find(s) != -1]
    if stops:
        cut += min(stops)
    elif window.find(" ") != -1:
        cut += window.find(" ") + 1
    return "[...earlier part trimmed...] " + text[cut:].lstrip()


def _history_clip_middle(text: str, limit: int) -> str:
    """Keep the opening and the closing of a Captain message. A long message
    is usually a paste, and the actual instruction sits at one end or the
    other ("fix this:" + log, or log + "what broke?")."""
    text = text.strip()
    if len(text) <= limit:
        return text
    head_n = int(limit * 0.7)
    tail_n = limit - head_n
    head = text[:head_n]
    sp = head.rfind(" ", max(0, head_n - 80))
    if sp > 0:
        head = head[:sp]
    tail = text[-tail_n:]
    sp = tail.find(" ", 0, 80)
    if sp != -1:
        tail = tail[sp + 1:]
    return head.rstrip() + " [...middle trimmed...] " + tail.lstrip()


def _recent_conversation_block(history=None) -> str:
    """Short-term memory for one stateless CLI turn: this pane's latest turns,
    the newest kept most completely, within HISTORY_CHAR_BUDGET. Turns are
    taken newest-first so the budget always lands on the most recent context.
    Returns "" when the pane has no history yet."""
    if history is None:
        history = conversation_history
    msgs = [m for m in history[-MAX_HISTORY:]
            if isinstance(m, dict) and isinstance(m.get("content"), str)
            and m["content"].strip()]
    picked, used, replies, asks = [], 0, 0, 0
    for m in reversed(msgs):
        if m.get("role") == "user":
            limit = HISTORY_LAST_ASK if asks == 0 else HISTORY_OLDER_ASK
            line = "Captain: " + _history_clip_middle(m["content"], limit)
            asks += 1
        else:
            limit = HISTORY_LAST_REPLY if replies == 0 else HISTORY_OLDER_REPLY
            who = ("OpenRouter free backup model (unverified, not Data)"
                   if m.get("source") == "openrouter" else "Data")
            line = f"{who}: " + _history_clip_tail(m["content"], limit)
            replies += 1
        if picked and used + len(line) > HISTORY_CHAR_BUDGET:
            break
        picked.append(line)
        used += len(line) + 1
    if not picked:
        return ""
    return ("Recent conversation (oldest first; long replies keep their ending, "
            "full text is in the memory banks):\n" + "\n".join(reversed(picked)))


def _with_recent_conversation(message: str) -> str:
    """The Captain's message with the short-term memory block in front of it."""
    block = _recent_conversation_block()
    return f"{block}\n\nCaptain: {message}" if block else message


def ask_hermes_cli(message: str, project_path: str = "") -> str:
    """Non-streaming CLI mode — used by /chat. /chat_stream uses ask_hermes_cli_stream."""
    prompt = _with_recent_conversation(message)

    active_path = project_path or _project_path
    if active_path:
        prompt = f"[Active project: {active_path}]\n\n{prompt}"

    try:
        soul_cli = _load_soul_cli()  # fresh per request — picks up new skills without restart
        # Use resolved absolute path — when the bridge runs from pythonw it
        # may not have ~/.local/bin in PATH, so plain "claude" can't be found.
        # NEVER fall back to the bare name "claude": on a machine where only
        # Claude DESKTOP is installed, PATH resolves bare "claude" to the desktop
        # Squirrel launcher — which pops the GUI open on every message and emits
        # the DEP0169 url.parse warning from its Electron runtime. If the resolver
        # returns "" the real Claude Code CLI genuinely is not installed; surface
        # a clear install message instead of launching the wrong app.
        claude_exe = _provider_executable("claude-cli")
        if not claude_exe:
            log.error("[CLI] real Claude Code CLI not found — only Claude Desktop or nothing on PATH")
            return ("Claude Code CLI is not installed on this machine, Captain. "
                    "Install it with:  npm install -g @anthropic-ai/claude-code  "
                    "then run  claude  and sign in with  /login. "
                    "Note: Claude Desktop is a different app and cannot run DATA — "
                    "if the desktop app keeps opening, that is the missing CLI being "
                    "resolved to the desktop launcher.")
        # SOUL.md + memory + tool docs together exceed Windows' 32KB cmdline
        # limit. Write to a temp file and pass via --system-prompt-file.
        soul_file = tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8")
        soul_file.write(soul_cli); soul_file.close()
        log.info(f"[CLI] subprocess starting — model={OPUS_ALIAS} prompt_len={len(prompt)} exe={claude_exe}")
        cli_env = {k: v for k, v in os.environ.items() if k != 'ANTHROPIC_API_KEY'}
        # Silence Node's DEP0169 (url.parse) and other deprecation warnings the
        # bundled CLI emits on newer Node runtimes; preserve any user NODE_OPTIONS.
        cli_env["NODE_OPTIONS"] = (cli_env.get("NODE_OPTIONS", "") + " --no-deprecation").strip()
        # Pass the prompt via STDIN, not as a positional arg. On a fresh
        # Windows install `claude` resolves to the npm `.cmd` shim, and pushing
        # a prompt through a .cmd shim's `%*` mangles/truncates it (newlines,
        # quotes, special chars) — the model then receives an EMPTY user turn
        # and replies "I don't see a task." Stdin sidesteps the shim, the 32KB
        # cmdline limit, and all shell-escaping. `claude --print` reads the
        # prompt from stdin when no positional prompt is given.
        result = subprocess.run(
            [claude_exe, "--print", "--output-format", "text",
             "--model", OPUS_ALIAS,
             "--dangerously-skip-permissions",
             "--system-prompt-file", soul_file.name],
            input=prompt,
            capture_output=True, text=True, encoding="utf-8",
            cwd=_active_cwd(), env=cli_env
        )
        try: os.unlink(soul_file.name)
        except OSError: pass
        response = result.stdout.strip()
        log.info(f"[CLI] subprocess complete — exit={result.returncode} resp_len={len(response)} stderr={result.stderr.strip()[:120]!r}")
        if not response:
            response = result.stderr.strip() or "I was unable to generate a response, Captain."

        # Save to history same as API mode
        conversation_history.append({"role": "user", "content": message})
        conversation_history.append({"role": "assistant", "content": response})
        if len(conversation_history) > MAX_HISTORY:
            del conversation_history[:-MAX_HISTORY]
        _save_history(conversation_history)
        global _session_turns
        _session_turns += 1

        return response
    except FileNotFoundError:
        log.error("[CLI] 'claude' command not found — is Claude Code installed?")
        return "Claude Code CLI not found, Captain. Ensure 'claude' is installed and on the PATH."
    except Exception as e:
        log.exception(f"[CLI] error: {e}")
        return f"CLI mode error, Captain. ({e})"


# ── Per-reply usage tags + usage ledger ─────────────────────────────────────
# Every CLI turn ends with a `meta` SSE event that the chat UI turns into a
# small tag under the reply ("Opus 5.5 · 12k new · 98k cached · $0.21 API
# value"). Each turn is also appended to users/<id>/usage_ledger.jsonl so the
# Auto model router can later be measured against plain Opus with real
# numbers instead of guesses.
#
# Token kinds (Claude Code `result` event):
#   input_tokens        fresh, uncached input
#   cache_write_tokens  input newly written to the prompt cache (~1.25x price)
#   cache_read_tokens   input re-read from the cache (~0.1x price)
#   output_tokens       generated text, including thinking
# cost_usd is the CLI's own API list-price figure. On a subscription nothing
# is charged; it is reported because it weights every token kind and every
# model by price, which makes it the best single gauge of how much of the
# usage window a turn consumed.
USAGE_LEDGER_NAME = "usage_ledger.jsonl"
_usage_ledger_lock = threading.Lock()


def _empty_usage_meta(provider_id: str = "") -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0,
            "cache_write_tokens": 0, "cost_usd": 0.0, "models": [],
            "num_turns": 0, "duration_ms": 0, "provider": provider_id}


def _cli_usage_meta(ev: dict, provider_id: str = "") -> dict:
    """Condense a Claude Code `result` event into the per-reply usage meta.

    Totals are summed from `modelUsage` when present, because that block
    covers every model the turn touched (subagents on Sonnet or Haiku show up
    as their own entries). The top-level `usage` block is the fallback."""
    meta = _empty_usage_meta(provider_id)
    try:
        models = []
        for mid, mu in (ev.get("modelUsage") or {}).items():
            if not isinstance(mu, dict):
                continue
            models.append({
                "model":              str(mu.get("canonicalModel") or mid),
                "input_tokens":       int(mu.get("inputTokens") or 0),
                "output_tokens":      int(mu.get("outputTokens") or 0),
                "cache_read_tokens":  int(mu.get("cacheReadInputTokens") or 0),
                "cache_write_tokens": int(mu.get("cacheCreationInputTokens") or 0),
                "cost_usd":           round(float(mu.get("costUSD") or 0), 6),
            })
        models.sort(key=lambda m: m["cost_usd"], reverse=True)
        if models:
            for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
                meta[k] = sum(m[k] for m in models)
        else:
            u = ev.get("usage") or {}
            meta["input_tokens"]       = int(u.get("input_tokens") or 0)
            meta["output_tokens"]      = int(u.get("output_tokens") or 0)
            meta["cache_read_tokens"]  = int(u.get("cache_read_input_tokens") or 0)
            meta["cache_write_tokens"] = int(u.get("cache_creation_input_tokens") or 0)
        meta["models"]      = models
        meta["cost_usd"]    = round(float(ev.get("total_cost_usd") or 0), 6)
        meta["num_turns"]   = int(ev.get("num_turns") or 0)
        meta["duration_ms"] = int(ev.get("duration_ms") or 0)
    except Exception as e:
        log.warning(f"[USAGE] could not parse result usage: {e!r}")
    return meta


# ── Auto router: routing fields for the usage ledger ────────────────────────
# Every turn that runs through _run_turn_with_failover carries a routing
# record on its thread (docs/SPEC_auto_router.md Section 10). _log_usage
# merges it into the ledger row, so each row says how its model was chosen.
# Manual turns also record the tier Auto would have picked ("shadow mode":
# rules only, no model call, no prompt text), which builds the always-Opus
# baseline before Auto itself is switched on.
try:
    import auto_router as _auto_router
except Exception as _ar_err:          # the router must never stop the bridge
    _auto_router = None
    log.warning(f"[ROUTER] auto_router unavailable: {_ar_err!r}")

ROUTER_SETTINGS_NAME = "auto_router.json"
_route_ctx = threading.local()
_route_prev: dict = {}                # pane key -> {provider_id, ts, shadow_tier, shadow_category}
_route_prev_lock = threading.Lock()
_router_settings_cache = {"key": None, "data": None}

# Tools that only read. Anything else (file writes, shell, sending, posting,
# desktop control, unknown tools) counts as a write or exec tool.
_READ_ONLY_TOOLS = frozenset({
    # Claude Code
    "Read", "Glob", "Grep", "LS", "WebSearch", "WebFetch", "TodoWrite", "ToolSearch",
    "NotebookRead", "BashOutput",
    # bridge tools (local models)
    "web_search", "web_extract", "read_file", "list_directory", "recall_memory",
    "read_clipboard", "take_screenshot", "load_skill", "search_history", "session_resume",
    "check_background_jobs", "pinterest_list_boards", "desktop_cursor_position", "desktop_screen_size",
    "mail_inboxes", "mail_unread", "mail_search", "mail_read",
    "calendar_list_calendars", "calendar_list_events", "calendar_free_busy",
})

# Ledger fields that /router/log returns. Never prompt text.
_ROUTE_LOG_FIELDS = (
    "ts", "turn_id", "kind", "route_mode", "auto_chosen", "requested", "chosen_provider",
    "chosen_tier", "min_tier", "shadow_tier", "category", "categories", "rule_hits",
    "confidence", "route_reason", "shadow_reason", "triage_used", "sticky", "escalated",
    "escalated_from", "escalation_reason", "redo_of", "fallback", "cache_warm",
    "write_tools_used", "read_only", "bias", "router_version", "catalog_version", "decided_ms",
    "cost_usd", "input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens",
)


def _router_settings() -> dict:
    """The active user's Auto settings (users/<id>/auto_router.json), merged
    over defaults. Cached by file mtime; a missing or broken file means
    defaults. The settings endpoint that writes this file is Task A5."""
    if _auto_router is None:
        return {}
    try:
        path = _user_dir() / ROUTER_SETTINGS_NAME
        key = (str(path), path.stat().st_mtime_ns) if path.exists() else (str(path), None)
        if _router_settings_cache["key"] != key:
            raw = None
            if key[1] is not None:
                try:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                except Exception as e:
                    log.warning(f"[ROUTER] ignoring unreadable {ROUTER_SETTINGS_NAME}: {e!r}")
            _router_settings_cache.update(key=key, data=_auto_router.normalize_settings(raw))
        return dict(_router_settings_cache["data"])
    except Exception:
        return _auto_router.normalize_settings(None)


def _note_tool_use(name: str) -> None:
    """Runners call this for every tool the model runs, so the ledger row can
    say whether the turn wrote or executed anything."""
    rec = getattr(_route_ctx, "rec", None)
    if rec is not None and name and name not in _READ_ONLY_TOOLS:
        rec["write_tools_used"] = True


def _route_begin(provider_id: str, message: str, project_path: str, kind: str) -> dict:
    """Build the routing record for one turn. Manual for now (Auto lands in
    Task A7); the shadow decision runs the rules only and never calls a model."""
    rec = {
        "turn_id": uuid.uuid4().hex, "kind": kind, "route_mode": "manual",
        "auto_chosen": False, "requested": provider_id, "chosen_provider": provider_id,
        "chosen_tier": None, "min_tier": None, "category": None, "categories": [],
        "rule_hits": [], "confidence": None, "route_reason": "manual", "shadow_reason": None,
        "triage_used": False, "triage_result": None, "sticky": False, "escalated": False,
        "escalated_from": None, "escalation_reason": None, "redo_of": None, "fallback": None,
        "shadow_tier": None, "cache_warm": False, "write_tools_used": False, "bias": None,
        "router_version": None, "catalog_version": None, "decided_ms": 0, "read_only": False,
        "_logged": 0, "_pane": getattr(_history_state, "key", "") or "",
    }
    if _auto_router is None:
        return rec
    try:
        now = time.time()
        settings = _router_settings()
        with _route_prev_lock:
            last = dict(_route_prev.get(rec["_pane"]) or {})
        window = settings.get("sticky_minutes", 10) * 60
        recent = bool(last) and window > 0 and (now - float(last.get("ts") or 0)) <= window
        rec["cache_warm"] = recent and last.get("provider_id") == provider_id
        shadow_prev = None
        if recent and last.get("shadow_tier"):
            shadow_prev = {"tier": last["shadow_tier"], "category": last.get("shadow_category"),
                           "provider_id": last.get("provider_id"), "ts": last.get("ts")}
        kinds = [str(a.get("kind") or "") for a in (getattr(_request_attachments, "list", None) or [])
                 if isinstance(a, dict)]
        d = _auto_router.shadow(message or "", project_path or "", kinds,
                                prev=shadow_prev, settings=settings, now=now)
        rec.update(shadow_tier=d.tier, shadow_reason=d.reason_code, category=d.category,
                   categories=list(d.categories), rule_hits=list(d.rule_hits),
                   confidence=d.confidence, sticky=d.sticky, bias=d.bias,
                   router_version=d.router_version, catalog_version=d.catalog_version,
                   decided_ms=d.decided_ms, chosen_tier=_auto_router.provider_tier(provider_id))
    except Exception as e:
        log.warning(f"[ROUTER] shadow decision failed: {e!r}")
    return rec


def _route_finish(rec: dict, answered: str, message: str) -> None:
    """Guarantee one ledger row per turn (runners that report no usage, and
    turns that fail early, still get a row) and remember the pane's turn."""
    if not rec["_logged"]:
        _log_usage(_empty_usage_meta(answered or rec["requested"]), message)
    with _route_prev_lock:
        _route_prev[rec["_pane"]] = {"provider_id": answered or rec["requested"], "ts": time.time(),
                                     "shadow_tier": rec.get("shadow_tier"),
                                     "shadow_category": rec.get("category"),
                                     "auto_tier": rec.get("_auto_tier"),
                                     "auto_category": rec.get("category") if rec.get("_auto_tier") else None}
        if len(_route_prev) > 500:
            for k in list(_route_prev)[:100]:
                _route_prev.pop(k, None)


def _router_log(limit: int = 50) -> list:
    """Newest-first routing fields from the tail of the usage ledger."""
    path = _user_dir() / USAGE_LEDGER_NAME
    if not path.exists():
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 1_048_576))
            tail = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in reversed(tail):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or "turn_id" not in row:
            continue
        rows.append({k: row.get(k) for k in _ROUTE_LOG_FIELDS})
        if len(rows) >= limit:
            break
    return rows


# ── Auto candidates (Task A3) ───────────────────────────────────────────────
# Spend class per family. Auto only ever uses subscription, free, or local
# models; anything metered or unknown is never a candidate. "free" models are
# backups: Auto uses them only when no subscription model can answer.
SPEND_CLASS = {"claude": "subscription", "codex": "subscription", "gemini": "free",
               "openrouter": "free", "ollama": "local"}
# Pinned versions and legacy duplicates stay out of Auto: it uses the latest
# alias of each tier, so a pinned model is only used when picked by hand.
_AUTO_EXCLUDED = {
    "claude-cli-opus-5": "pinned version (Auto uses the latest Opus)",
    "claude-cli-opus-48": "pinned version (Auto uses the latest Opus)",
    "codex-mini": "older duplicate of the fast ChatGPT model",
}
_FAMILY_LABEL = {"claude": "Claude", "codex": "ChatGPT", "gemini": "Gemini", "openrouter": "OpenRouter",
                 "ollama": "Local model"}
# Free backups that are full agents (they can edit files and run commands), so
# they get every tool when the work needs the strongest model. Local models
# run read-only unless the router clears them to act (router 1.5.0 local_tools).
_AUTO_BACKUP_ACTS = {"gemini"}
# Backup order inside the router's backup pass (lower first). Free cloud tiers
# always come before local models; among local models, the stronger first.
# Gemini leads the cloud tiers because it can act; OpenRouter is read-only.
_AUTO_BACKUP_RANK = {"gemini": 0, "openrouter": 1, "ollama": 1, "ollama-small": 2}
# Auto never hands a turn to a Gemini that will only reply "please sign in".
# A signed-out record older than this is re-checked in the background with
# the free model listing, so a sign-in from the terminal is picked up.
_AGY_SIGNOUT_HOLD = 30 * 60
_agy_auto_probe = {"ts": 0.0}
_auto_avail_cache: dict = {}          # pid -> (ts, installed)


def _agy_signed_out_for_auto() -> bool:
    """True when the last proven Antigravity state is signed out (see
    _AGY_SESSION_FILE). Never blocks: a stale record starts a background
    re-check and this turn skips Gemini."""
    st = _agy_session_state()
    if st.get("signed_in") is not False:
        return False
    now = time.time()
    if (now - float(st.get("checked") or 0) > _AGY_SIGNOUT_HOLD
            and now - _agy_auto_probe["ts"] > _AGY_SIGNOUT_HOLD):
        _agy_auto_probe["ts"] = now
        threading.Thread(target=lambda: _agy_probe_and_record("auto"), daemon=True,
                         name="agy-auto-probe").start()
    return True


def _auto_installed(pid: str) -> bool:
    """_provider_available, cached for 60 s: a missing CLI can cost a `where`
    lookup, and Auto asks on every turn."""
    now = time.time()
    hit = _auto_avail_cache.get(pid)
    if hit and now - hit[0] < 60:
        return hit[1]
    ok = _provider_available(pid)
    _auto_avail_cache[pid] = (now, ok)
    return ok


def _codex_auth_mode() -> str:
    """'chatgpt', 'api_key' or 'unknown'. Codex on an API key bills per
    token, so Auto never routes to it in that state."""
    home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    try:
        cred = home / "auth.json"
        if cred.is_file():
            d = json.loads(cred.read_text(encoding="utf-8", errors="replace"))
            tok = d.get("tokens") or {}
            if tok.get("access_token") or tok.get("id_token") or tok.get("refresh_token"):
                return "chatgpt"
            if d.get("OPENAI_API_KEY"):
                return "api_key"
    except Exception:
        pass
    try:
        cfg = (home / "config.toml").read_text(encoding="utf-8", errors="replace")
        if re.search(r'^\s*forced_login_method\s*=\s*"chatgpt"', cfg, re.MULTILINE):
            return "chatgpt"
    except Exception:
        pass
    return "unknown"


_ollama_tags_cache = {"ts": 0.0, "names": None}


def _ollama_running_models() -> set | None:
    """Model tags the local Ollama daemon has, cached for 60 s. None when the
    daemon does not answer (then local models are not offered to Auto)."""
    now = time.time()
    if _ollama_tags_cache["names"] is not None and now - _ollama_tags_cache["ts"] < 60:
        return _ollama_tags_cache["names"]
    names = None
    try:
        base = OLLAMA_CHAT_URL.rsplit("/api/", 1)[0]
        with urllib.request.urlopen(base + "/api/tags", timeout=1.5) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
        names = set()
        for m in data.get("models") or []:
            n = str(m.get("name") or "")
            if n:
                names.add(n)
                if n.endswith(":latest"):
                    names.add(n[: -len(":latest")])
    except Exception:
        names = None
    _ollama_tags_cache.update(ts=now, names=names)
    return names


def _auto_candidates(snap: dict | None = None) -> list:
    """Every provider Auto knows about, with eligibility and the reason when
    it is not eligible (shown in Settings). Cheap: no network, no model call."""
    if _auto_router is None:
        return []
    try:
        snap = snap if snap is not None else _failover.snapshot()
    except Exception:
        snap = {}
    out = []
    for pid, cfg in PROVIDERS.items():
        tier = _auto_router.provider_tier(pid)
        fam = _auto_router.provider_family(pid)
        spend = SPEND_CLASS.get(fam, "unknown")
        c = {"pid": pid, "label": cfg.get("label", pid), "family": fam, "tier": tier,
             "eligible": False, "why_not": "", "vision": pid in _MULTIMODAL_PROVIDERS,
             "local": fam == "ollama",
             "read_only_ok": fam in ("claude", "gemini", "openrouter", "ollama"),
             "headroom_pct": None, "cost_rank": 0, "spend_class": spend,
             "reserve": spend == "free", "acts": pid in _AUTO_BACKUP_ACTS,
             "backup_rank": _AUTO_BACKUP_RANK.get(pid, 3 if fam == "ollama" else 9),
             "limited": False}
        why = None
        transient = False             # set up, just unavailable for now
        if tier is None:
            why = "not rated for Auto"
        elif pid in _AUTO_EXCLUDED:
            why = _AUTO_EXCLUDED[pid]
        elif fam not in SPEND_CLASS:
            why = "not in the Auto pool"
        elif fam == "openrouter" and not _openrouter_key():
            why = ("no OpenRouter key yet (free, no card: create one at openrouter.ai and add "
                   "OPENROUTER_API_KEY to the .env file in your DATA folder)")
        elif fam == "openrouter" and _openrouter_hold():
            why = _openrouter_hold()
            transient = True
        elif not _auto_installed(pid):
            why = "not installed"
        elif fam == "codex" and _codex_auth_mode() != "chatgpt":
            why = "ChatGPT is not signed in with a subscription"
        elif fam == "gemini" and _agy.settings_problem():
            why = "Antigravity is set to bill an API key, so Auto will not use it"
        elif fam == "gemini" and _agy_signed_out_for_auto():
            why = "Gemini is signed out (type `gemini login` in a chat)"
            transient = True
        elif fam == "ollama" and "cloud" in str(cfg.get("model", "")).lower():
            why = "cloud model"
        elif fam == "ollama" and cfg.get("model") not in (_ollama_running_models() or set()):
            why = "local model not running or not downloaded"
        else:
            transient = True          # limits and sign-outs below pass
            try:
                if _failover.limited_until(fam):
                    why = f"{_FAMILY_LABEL.get(fam, fam)} is at its usage limit"
                    c["limited"] = True
            except Exception:
                pass
            m = snap.get(fam) if isinstance(snap.get(fam), dict) else None
            if m is not None:
                if not why and m.get("blocked_reason"):
                    why = m["blocked_reason"]
                    c["limited"] = "signed out" not in why
                pcts = [w.get("pct", 0) for w in m.get("windows") or [] if w.get("live")]
                if pcts:
                    c["headroom_pct"] = max(0, 100 - max(pcts))
        c["eligible"] = why is None
        c["why_not"] = why or ""
        c["setup"] = why is None or transient
        out.append(c)
    return out


# ── Auto settings store (Task A5) ───────────────────────────────────────────
def _save_router_settings(settings: dict) -> None:
    path = _user_dir() / ROUTER_SETTINGS_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    _router_settings_cache.update(key=None, data=None)


def _merge_router_settings(data: dict) -> dict:
    """A partial settings POST merged over the saved settings. The three
    map settings merge key by key, and a null value removes that key so it
    falls back to its default (the panel's "Default" choice)."""
    current = _router_settings()
    merged = {**current, **data}
    for k in ("category_floor", "allowed", "model_overrides"):
        if isinstance(data.get(k), dict):
            merged[k] = {key: v for key, v in {**(current.get(k) or {}), **data[k]}.items()
                         if v is not None}
    return merged


def _auto_mode_on() -> bool:
    return _auto_router is not None and _router_settings().get("mode") == "auto"


# ── Read-only below the top tier (Task A6) ──────────────────────────────────
# Claude Code built-in tools a Fast or Standard turn may use. No Bash, no
# file writes, no subagents, no WebFetch (it could reach local endpoints),
# and --strict-mcp-config with no config means no MCP servers either.
_CLAUDE_READ_ONLY_TOOLS = "Read,Grep,Glob,WebSearch"
# Markers the bridge acts on that change state or start another turn.
_READ_ONLY_BLOCKED_MARKERS = frozenset({"create_standing_order", "send_to_pane"})


def _turn_read_only() -> bool:
    rec = getattr(_route_ctx, "rec", None)
    return bool(rec and rec.get("read_only"))


def _claude_permission_args() -> list:
    if _turn_read_only():
        return ["--tools", _CLAUDE_READ_ONLY_TOOLS, "--strict-mcp-config",
                "--dangerously-skip-permissions"]
    return ["--dangerously-skip-permissions"]


def _codex_permission_args() -> list:
    if _turn_read_only():
        return ["--sandbox", "read-only"]
    return ["--dangerously-bypass-approvals-and-sandbox"]


_READ_ONLY_DIRECTIVE = (
    "\n\n[This turn runs in read-only mode: you can read and search, but you cannot edit "
    "files, run commands, send anything, or schedule tasks. If the request needs any of "
    "that, say in one line that it needs the strongest model, and stop.]")

# Auto retry (Task A11, spec 6.8). Only added when retry is on, so the model
# is never told a stronger model will step in when it will not.
_RETRY_DIRECTIVE = (
    "\n\n[You are a lighter model chosen to save usage. If the request needs you to edit "
    "files, run commands, send, or schedule anything, write one short line saying so and "
    "end your reply with <<auto_needs_action>>{}<</auto_needs_action>>. If you are not "
    "confident your answer is correct and complete, end your reply with "
    "<<auto_unsure>>{}<</auto_unsure>>. Either marker hands the request to a stronger "
    "model automatically and is hidden from the user. Do not mention the markers. "
    "Do not add one when you are confident.]")


def _retry_directive() -> str:
    try:
        return _RETRY_DIRECTIVE if _router_settings().get("escalation", True) else ""
    except Exception:
        return ""


# ── Auto decision (Task A7) ─────────────────────────────────────────────────
def _route_followup_context(message: str) -> tuple:
    """(previous ask, previous reply) for this pane, so a follow-up such as
    "continue" is routed by the work it continues. Reads the thread-bound
    history; the current message is normally not appended yet, but skip it
    if it is. Best effort: any problem returns empty strings."""
    try:
        msgs = [m for m in list(conversation_history)[-12:]
                if isinstance(m, dict) and isinstance(m.get("content"), str) and m["content"].strip()]
        if msgs and msgs[-1].get("role") == "user" and msgs[-1]["content"].strip() == (message or "").strip():
            msgs = msgs[:-1]
        reply = ask = ""
        for m in reversed(msgs):
            if not reply and m.get("role") == "assistant":
                reply = m["content"]
            elif reply and m.get("role") == "user":
                ask = m["content"]
                break
        return ask[-_auto_router.CONTEXT_ASK_CHARS:], reply[-_auto_router.CONTEXT_REPLY_CHARS:]
    except Exception:
        return "", ""


# ── Triage call for vague messages (Task A10, spec 6.7) ─────────────────────
# A quick, tool-free classification that lets a vague message go to a lighter
# model instead of always to Strongest. Local model first (free and private),
# then Claude Haiku with every tool disabled. Any failure returns None, which
# the router treats as Strongest. Each call writes its own ledger row.
_triage_cache: dict = {}            # message hash -> (ts, result)
_triage_cache_lock = threading.Lock()
_TRIAGE_CACHE_MAX = 256


def _triage_log_row(provider_id: str, meta: dict, backend: str, ok: bool) -> None:
    """Write the triage call's own ledger row. Kept apart from _log_usage so it
    never counts as the turn's row or picks up the turn's routing fields."""
    try:
        rec = getattr(_route_ctx, "rec", None)
        row = {"ts": datetime.datetime.now().isoformat(timespec="seconds"),
               "pane": getattr(_history_state, "key", "") or "",
               **_empty_usage_meta(provider_id), **(meta or {}),
               "kind": "triage", "turn_id": rec.get("turn_id") if rec else None,
               "route_mode": "auto", "triage_backend": backend, "triage_ok": bool(ok),
               "chosen_provider": provider_id, "provider": provider_id}
        with _usage_ledger_lock:
            with open(_user_dir() / USAGE_LEDGER_NAME, "a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except Exception as e:
        log.debug(f"[ROUTER] triage ledger row skipped: {e!r}")


def _triage_usable(c: dict, settings: dict) -> bool:
    return (c.get("eligible") and _auto_router.provider_tier(c.get("pid", "")) is not None
            and (settings.get("allowed") or {}).get(c.get("pid")) is not False
            and (settings.get("model_overrides") or {}).get(c.get("pid")) != "off")


def _triage_local(message: str, settings: dict, cands: list, context: str = ""):
    """Classify on an installed local model. Returns the parsed result or None."""
    for c in cands:
        if c.get("family") != "ollama" or not _triage_usable(c, settings):
            continue
        cfg = PROVIDERS.get(c["pid"]) or {}
        body = json.dumps({
            "model": cfg.get("model"), "stream": False, "format": "json",
            "options": {"temperature": 0},
            "messages": [{"role": "system", "content": _auto_router.TRIAGE_SYSTEM},
                         {"role": "user", "content": _auto_router.triage_prompt(message, context)}],
        }).encode("utf-8")
        t0 = time.time()
        try:
            req = urllib.request.Request(cfg.get("url", OLLAMA_CHAT_URL), data=body,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=_auto_router.TRIAGE_LOCAL_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception as e:
            log.info(f"[ROUTER] local triage on {c['pid']} failed: {e!r}")
            return None
        result = _auto_router.parse_triage((payload.get("message") or {}).get("content") or "")
        _triage_log_row(c["pid"], {"input_tokens": int(payload.get("prompt_eval_count") or 0),
                                   "output_tokens": int(payload.get("eval_count") or 0),
                                   "duration_ms": int((time.time() - t0) * 1000)},
                        "local", result is not None)
        return result
    return None


def _triage_claude(message: str, settings: dict, cands: list, context: str = ""):
    """Classify on Claude Haiku with all tools and MCP servers disabled, no
    session saved, run from a temp folder so no project files are read."""
    pid = "claude-cli-haiku"
    c = next((x for x in cands if x.get("pid") == pid), None)
    if c is None or not _triage_usable(c, settings):
        return None
    exe = _provider_executable("claude-cli")
    if not exe:
        return None
    model = (PROVIDERS.get(pid) or {}).get("model", "haiku")
    sf = tempfile.NamedTemporaryFile(mode="w", suffix=".txt", delete=False, encoding="utf-8")
    sf.write(_auto_router.TRIAGE_SYSTEM); sf.close()
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    env["NODE_OPTIONS"] = (env.get("NODE_OPTIONS", "") + " --no-deprecation").strip()
    t0 = time.time()
    try:
        r = subprocess.run(
            [exe, "--print", "--output-format", "json", "--model", model,
             "--tools", "", "--strict-mcp-config", "--no-session-persistence",
             "--system-prompt-file", sf.name],
            input=_auto_router.triage_prompt(message, context), capture_output=True, text=True,
            encoding="utf-8", env=env, cwd=tempfile.gettempdir(),
            timeout=_auto_router.TRIAGE_CLOUD_TIMEOUT)
        ev = json.loads((r.stdout or "").strip() or "{}")
    except Exception as e:
        log.info(f"[ROUTER] Claude triage failed: {e!r}")
        return None
    finally:
        try: os.unlink(sf.name)
        except OSError: pass
    if not isinstance(ev, dict):
        return None
    result = None if ev.get("is_error") else _auto_router.parse_triage(ev.get("result") or "")
    try:
        meta = _cli_usage_meta(ev, pid)
    except Exception:
        meta = {}
    meta["duration_ms"] = int((time.time() - t0) * 1000)
    _triage_log_row(pid, meta, "claude", result is not None)
    return result


def _router_triage(message: str, context: str = ""):
    """The triage function handed to the router. Cached for 10 minutes per
    normalized message and the conversation before it; only successful
    results are cached."""
    if _auto_router is None:
        return None
    settings = _router_settings()
    backend = settings.get("triage_backend", "auto")
    key = _auto_router.triage_cache_key(message, context)
    now = time.time()
    with _triage_cache_lock:
        hit = _triage_cache.get(key)
        if hit and now - hit[0] < _auto_router.TRIAGE_CACHE_SECONDS:
            return dict(hit[1])
    cands = _auto_candidates()
    result = None
    if backend in ("auto", "local"):
        result = _triage_local(message, settings, cands, context)
    if result is None and backend in ("auto", "claude"):
        result = _triage_claude(message, settings, cands, context)
    if result is not None:
        with _triage_cache_lock:
            if len(_triage_cache) >= _TRIAGE_CACHE_MAX:
                for k in sorted(_triage_cache, key=lambda k: _triage_cache[k][0])[:_TRIAGE_CACHE_MAX // 4]:
                    _triage_cache.pop(k, None)
            _triage_cache[key] = (now, dict(result))
    return result


def _route_effort(rec: dict, pid: str, tier: str, d, settings: dict, retry: bool) -> tuple:
    """Effort for an Auto turn. When the user's effort is on Auto (and the
    setting is on), the router's pick is applied for this turn through the
    per-thread override; a level the user chose is left alone. The user's own
    level is kept on the record so a retry still knows it was Auto. Returns
    (effective level the model runs at, whether Auto picked it)."""
    if "_user_effort" not in rec:
        rec["_user_effort"] = _current_effort()
    user = rec["_user_effort"]
    auto = user == "" and bool(settings.get("auto_effort", True))
    if auto:
        picked = d.effort if tier == d.tier else ""
        if not picked:
            picked = _auto_router.pick_effort(tier, list(d.categories) + [d.category],
                                              d.triage, retry=retry)
        _effort_override.level = picked
    levels = _provider_effort_levels(pid)
    return effective_effort(_current_effort(), levels), auto and len(levels) > 1


def _auto_tools_for(pid: str, tier: str, min_tier: str, backup: bool, acts: bool = False) -> tuple:
    """(read_only, work_tier) for an Auto pick. Below the top tier a turn runs
    read-only (Task A6). A free backup that is a full agent stands in for the
    strongest model when the work needs it, so it gets every tool then. A
    local model runs read-only unless the router cleared it to act (`acts`:
    the local_tools setting, everyday changes only). work_tier drives the
    retry rules."""
    TOP = _auto_router.TOP
    if backup:
        if pid in _AUTO_BACKUP_ACTS and min_tier == TOP:
            return False, TOP
        if acts:
            return False, tier
        return True, tier
    return tier != TOP, tier


def _route_announce(rec: dict, pid: str, tier: str, reason: str, reason_text: str, category: str,
                    read_only: bool, fallback, effort: str, effort_auto: bool, settings: dict,
                    limited_family: str = "", sse=None) -> None:
    """Send the `route` event that drives the Auto badge on this reply."""
    if sse is None:
        return
    label, why = _auto_router.reason_copy(reason, limited_family or "")
    try:
        sse("route", json.dumps({
            "turn_id": rec["turn_id"], "tier": tier,
            "tier_name": _auto_router.TIER_NAMES.get(tier, tier),
            "provider": pid, "model_label": PROVIDERS.get(pid, {}).get("label", pid),
            "family": _auto_router.provider_family(pid), "reason": reason,
            "reason_label": label, "reason_text": reason_text or why,
            "category": category, "read_only": read_only, "fallback": fallback,
            "effort": effort, "effort_auto": effort_auto,
            "show_model_names": bool(settings.get("show_model_names"))}))
    except Exception:
        pass


def _route_auto(rec: dict, message: str, project_path: str, sse, min_tier: str | None = None,
                escalated: bool = False) -> str:
    """Decide the model for an Auto turn, record it on the routing record,
    emit the `route` event, and return the provider id to run. Any failure
    falls back to the user's default model, never to an unknown id."""
    fallback_pid = ACTIVE_PROVIDER
    try:
        now = time.time()
        settings = _router_settings()
        with _route_prev_lock:
            last = dict(_route_prev.get(rec["_pane"]) or {})
        prev = None
        if last.get("auto_tier"):
            prev = {"tier": last["auto_tier"], "category": last.get("auto_category"),
                    "provider_id": last.get("provider_id"), "ts": last.get("ts")}
        kinds = [str(a.get("kind") or "") for a in (getattr(_request_attachments, "list", None) or [])
                 if isinstance(a, dict)]
        if min_tier not in _auto_router.TIER_RANK:
            min_tier = None

        def _triage(msg: str, context: str = ""):
            try:
                sse("thinking", "*Quick check: sizing up this request*")
            except Exception:
                pass
            return _router_triage(msg, context)

        ctx = _auto_router.RouteContext(
            message=message or "", project_path=project_path or "", attachments=tuple(kinds),
            prev=prev, settings=settings, now=now, home_provider=ACTIVE_PROVIDER,
            min_tier=min_tier, triage=_triage)
        ctx.last_ask, ctx.last_reply = _route_followup_context(message)
        d = _auto_router.decide(ctx, _auto_candidates())
        pid = d.provider_id if d.provider_id in PROVIDERS else fallback_pid
        tier = d.tier if pid == d.provider_id else (_auto_router.provider_tier(pid) or _auto_router.TOP)
        backup = bool(d.backup and pid == d.provider_id)
        read_only, work_tier = _auto_tools_for(pid, tier, d.min_tier, backup,
                                               bool(getattr(d, "backup_acts", False)))
        if escalated and d.reason_code == "redo":
            d.reason_code = "escalated"
            d.reason_text = _auto_router.reason_copy("escalated")[1]
        rec.update(route_mode="auto", auto_chosen=True, chosen_provider=pid, chosen_tier=tier,
                   min_tier=d.min_tier, category=d.category, categories=list(d.categories),
                   rule_hits=list(d.rule_hits), confidence=d.confidence, route_reason=d.reason_code,
                   triage_used=d.triage_used, triage_result=d.triage, sticky=d.sticky,
                   fallback=d.fallback, cache_warm=d.cache_warm, bias=d.bias, router_version=d.router_version,
                   catalog_version=d.catalog_version, decided_ms=d.decided_ms, read_only=read_only)
        rec["_auto_tier"] = work_tier
        # A read-only backup (OpenRouter, local) has nothing stronger to hand a
        # retry to, and an OpenRouter retry spends free requests for nothing.
        rec["_no_retry"] = backup and _auto_router.provider_family(pid) in ("ollama", "openrouter")
        effort, effort_auto = _route_effort(rec, pid, tier, d, settings, min_tier is not None)
        rec.update(effort=effort, effort_auto=effort_auto)
        ms = getattr(_route_ctx, "marker_state", None)
        if isinstance(ms, dict):
            ms["read_only"] = read_only
        _route_announce(rec, pid, tier, d.reason_code, d.reason_text, d.category, read_only,
                        d.fallback, effort, effort_auto, settings, d.limited_family or "", sse)
        log.info(f"[ROUTER] auto -> {pid} tier={tier} reason={d.reason_code} "
                 f"category={d.category} effort={effort or '(default)'}"
                 f"{' auto' if effort_auto else ''} read_only={read_only} ms={d.decided_ms}")
        return pid
    except Exception as e:
        log.warning(f"[ROUTER] auto decision failed, using default model: {e!r}")
        rec.update(route_mode="auto", auto_chosen=False, route_reason="fallback_default",
                   fallback="fallback_default", read_only=False)
        return fallback_pid


# ── Auto handoff chain (router 1.3.0) ───────────────────────────────────────
# When an Auto turn's model runs out partway through, provider_failover asks
# _auto_handoff_target for the next one: same level or higher first, then a
# free backup (Gemini's free tier, then the local model), never a family that
# already ran out this turn. So a turn can go Claude, ChatGPT, Gemini, local.
# Manual turns keep the backup chosen in Settings.
def _auto_handoff_target(from_pid: str, tried: set) -> str | None:
    """provider_failover's `next_for` for an Auto turn. The routing record is
    only updated when the takeover actually starts (_auto_takeover_runner),
    because failover can still refuse a pick."""
    rec = getattr(_route_ctx, "rec", None)
    if _auto_router is None or not isinstance(rec, dict) or rec.get("route_mode") != "auto":
        return None
    try:
        ctx = _auto_router.RouteContext(message="", settings=_router_settings(), now=time.time(),
                                        home_provider=ACTIVE_PROVIDER)
        d = _auto_router.reselect(rec, _auto_candidates(), ctx, exclude_families=tried)
    except Exception as e:
        log.warning(f"[ROUTER] handoff pick failed: {e!r}")
        return None
    pid = d.provider_id
    if not pid or pid not in PROVIDERS:
        log.info(f"[ROUTER] {from_pid} ran out; no other model can take this turn")
        return None
    rec.setdefault("_handoff_plans", {})[pid] = d
    log.info(f"[ROUTER] {from_pid} ran out; next is {pid} (reason={d.reason_code} backup={d.backup})")
    return pid


def _auto_takeover_runner(pid: str):
    """Runner for one provider inside an Auto turn. When `pid` is a handoff
    target, first point the routing record at it: its tools (a local backup
    runs read-only; a full-agent backup gets every tool for strongest-level
    work), its effort, and a fresh `route` event so the badge names the model
    that is actually answering."""
    real = _provider_runner(pid)

    def run(message, project_path, sse):
        rec = getattr(_route_ctx, "rec", None)
        plans = rec.get("_handoff_plans") if isinstance(rec, dict) else None
        d = plans.pop(pid, None) if plans else None
        if d is not None:
            try:
                settings = _router_settings()
                tier = d.tier or _auto_router.provider_tier(pid) or _auto_router.TOP
                read_only, work_tier = _auto_tools_for(pid, tier, d.min_tier, bool(d.backup),
                                                       bool(getattr(d, "backup_acts", False)))
                rec.update(chosen_provider=pid, chosen_tier=tier, read_only=read_only,
                           route_reason=d.reason_code)
                rec["_auto_tier"] = work_tier
                ms = getattr(_route_ctx, "marker_state", None)
                if isinstance(ms, dict):
                    ms["read_only"] = read_only
                effort, effort_auto = _route_effort(rec, pid, tier, d, settings, False)
                rec.update(effort=effort, effort_auto=effort_auto)
                _route_announce(rec, pid, tier, d.reason_code, d.reason_text,
                                rec.get("category") or d.category, read_only, d.fallback,
                                effort, effort_auto, settings, d.limited_family or "", sse)
                log.info(f"[ROUTER] takeover -> {pid} tier={tier} read_only={read_only} "
                         f"effort={effort or '(default)'}")
            except Exception as e:
                log.warning(f"[ROUTER] takeover setup for {pid} failed: {e!r}")
        return real(message, project_path, sse)
    return run


def _log_usage(meta: dict, message: str = "") -> None:
    """Append one turn to the active user's usage ledger. Best effort: a
    ledger hiccup must never affect the reply. Rows inside a routed turn are
    written even at zero tokens, so every routing decision is logged."""
    try:
        route = getattr(_route_ctx, "rec", None)
        if route is None and not (meta.get("input_tokens") or meta.get("output_tokens")
                                  or meta.get("cache_read_tokens") or meta.get("cache_write_tokens")):
            return
        rec = {
            "ts":           datetime.datetime.now().isoformat(timespec="seconds"),
            "pane":         getattr(_history_state, "key", "") or "",
            "prompt_chars": len(message or ""),
            **meta,
        }
        if route is not None:
            pid = meta.get("provider") or _current_provider_id()
            fields = {k: v for k, v in route.items() if not k.startswith("_")}
            fields["chosen_provider"] = pid
            if _auto_router is not None:
                fields["chosen_tier"] = _auto_router.provider_tier(pid)
            if pid != route["requested"] and not fields.get("fallback"):
                fields["fallback"] = "failover.midturn" if route["_logged"] else "failover.limit"
            rec.update(fields)
            route["_logged"] += 1
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with _usage_ledger_lock:
            with open(_user_dir() / USAGE_LEDGER_NAME, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception as e:
        log.warning(f"[USAGE] ledger write failed: {e!r}")


def ask_hermes_cli_stream(message: str, project_path: str, send_sse) -> None:
    """
    Streaming CLI mode. Runs claude --print --output-format stream-json via Popen,
    parses events line by line, and fires real SSE updates as tools execute.
    """
    global _session_turns
    # A "continue" after a turn that stopped at the usage limit reopens that
    # turn's CLI session (cli_resume.py). The session already holds the recent
    # conversation, the recall hints, and every file it read, so none of the
    # context blocks below are sent again.
    pane_key = getattr(_history_state, "key", "") or ""
    resume_sid = None
    try:
        _last = conversation_history[-1] if len(conversation_history) else None
        _last_reply = _last.get("content", "") if isinstance(_last, dict) and _last.get("role") == "assistant" else ""
        resume_sid = _cli_resume.take(pane_key, message, _active_cwd(), _last_reply)
    except Exception as e:
        log.warning(f"[RESUME-CLI] lookup failed: {e!r}")

    if resume_sid:
        prompt = _cli_resume.resume_prompt(message, speaker="Captain")
    else:
        prompt = _with_recent_conversation(message)

        active_path = project_path or _project_path
        if active_path:
            prompt = f"[Active project: {active_path}]\n\n{prompt}"

        # Ship notification — one-shot background-job results (self-update, etc.).
        # This is the live main-channel path, so Data reliably sees the note here.
        try:
            _notif = _data_notification_hint()
            if _notif:
                prompt = _notif + "\n\n" + prompt
        except Exception as e:
            log.warning(f"[data-notify] CLI inject failed: {e}")

        # Auto memory-bank recall — surface relevant past context from EVERY pane so
        # the Captain never has to prod ("search your memory banks"). This is the CLI
        # path the Captain actually runs, which previously had NO auto-recall at all.
        # Best-effort: a recall hiccup must never block the turn.
        try:
            _recall_block = auto_recall_hint(message)
            if _recall_block:
                prompt = _recall_block + "\n\n" + prompt
        except Exception as e:
            log.warning(f"[RECALL] CLI auto-hint failed: {e}")

        # Session resume (CLI path) — prepend the per-pane "where each window left
        # off" digest when the Captain asks a resume-shaped question.
        try:
            _resume_block = resume_digest_hint(message)
            if _resume_block:
                prompt = _resume_block + "\n\n" + prompt
        except Exception as e:
            log.warning(f"[RESUME] CLI inject failed: {e}")

    # Stage attachments for the CLI subprocess. Text content folds inline;
    # image/PDF go to a temp dir and we tell Claude to Read them by path.
    _attachments = getattr(_request_attachments, "list", None) or []
    attach_tmpdir, attach_paths, attach_inline = _stage_cli_attachments(_attachments)
    if attach_inline:
        prompt = prompt + attach_inline
    if attach_paths:
        paths_block = "\n".join(f"- {p}" for p in attach_paths)
        prompt = prompt + (
            "\n\n[ATTACHMENTS — the Captain dropped these files in for this turn. "
            "Use your Read tool to open each one before answering, then refer back to them in your reply:]\n"
            + paths_block + "\n"
        )

    soul_cli = _load_soul_cli()
    # Model comes from the *current* provider's config (honors thread-local
    # voice override) so claude-cli, claude-cli-sonnet, claude-cli-haiku each
    # get the right model id passed to the CLI.
    cli_model = PROVIDERS.get(_current_provider_id(), {}).get("model", OPUS_ALIAS)
    # Reasoning effort dial (header dropdown). [] when set to Auto.
    effort_args = _claude_effort_args()
    _eff_label  = f" · effort {effort_args[1]}" if effort_args else ""
    send_sse('thinking', f"*Standard Mode ({cli_model}{_eff_label}) — initiating*")
    if resume_sid:
        send_sse('thinking', "Reopening the session that stopped at the usage limit")
    soul_file_path = None
    try:
        # Strip API key so claude CLI uses subscription auth, not API credits
        cli_env = {k: v for k, v in os.environ.items() if k != 'ANTHROPIC_API_KEY'}
        # Silence Node's DEP0169 (url.parse) and other deprecation warnings the
        # bundled CLI emits on newer Node runtimes; preserve any user NODE_OPTIONS.
        cli_env["NODE_OPTIONS"] = (cli_env.get("NODE_OPTIONS", "") + " --no-deprecation").strip()
        # Resolve absolute path — pythonw.exe may not have ~/.local/bin in PATH.
        # NEVER fall back to bare "claude": with only Claude DESKTOP installed,
        # PATH resolves it to the desktop launcher (GUI opens every message +
        # DEP0169 warning). Empty == the provider CLI is genuinely not installed.
        _pid = _current_provider_id()
        claude_exe = _provider_executable(_pid)
        if not claude_exe:
            _hint = PROVIDERS.get(_pid, {}).get("install_hint", "")
            log.error(f"[CLI-STREAM] provider '{_pid}' CLI not found on this machine")
            send_sse('token',
                     f"The '{_pid}' CLI is not installed on this machine, Captain. {_hint}  "
                     "(If Claude Desktop keeps opening, that is the missing CLI being resolved "
                     "to the desktop launcher — Claude Desktop is a separate app and cannot run DATA.)")
            send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
            send_sse('done', '')
            _cleanup_cli_attachments(attach_tmpdir)
            return
        # SOUL is too long for Windows 32KB cmdline — write to temp file
        sf = tempfile.NamedTemporaryFile(
            mode="w", suffix=".txt", delete=False, encoding="utf-8")
        sf.write(soul_cli); sf.close()
        soul_file_path = sf.name
        log.info(f"[CLI-STREAM] subprocess starting model={cli_model} prompt_len={len(prompt)} exe={claude_exe!r}"
                 f"{' resume=' + resume_sid if resume_sid else ''}")
        # Prompt goes in via STDIN, not as a positional arg. On a fresh Windows
        # install `claude` resolves to the npm `.cmd` shim; pushing the prompt
        # through a .cmd shim's `%*` mangles/truncates it (newlines, quotes,
        # special chars) so the model receives an EMPTY user turn and replies
        # "I don't see a task." Stdin sidesteps the shim, the 32KB cmdline
        # limit, and all shell-escaping. `claude --print` reads stdin when no
        # positional prompt is given.
        proc = subprocess.Popen(
            [claude_exe, "--print", "--output-format", "stream-json", "--verbose",
             "--model", cli_model,
             *(["--resume", resume_sid] if resume_sid else []),
             *effort_args,
             *_claude_permission_args(),
             "--system-prompt-file", soul_file_path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            cwd=_active_cwd(), env=cli_env, **_cli_spawn_kwargs()
        )
        _register_active_proc(proc)
        # Feed the prompt from a daemon thread, then close stdin so the CLI
        # gets EOF and starts. A separate writer thread avoids any pipe-buffer
        # deadlock if the prompt is larger than the OS pipe buffer.
        def _feed_stdin():
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        threading.Thread(target=_feed_stdin, daemon=True).start()
    except FileNotFoundError as fnf:
        # Log the FULL error — Windows often says "system can't find the file
        # specified" when it's actually the cwd or a child process that's missing,
        # not the claude exe itself.
        log.exception(f"[CLI-STREAM] FileNotFoundError exe={claude_exe!r} cwd={_active_cwd()!r} err={fnf}")
        send_sse('token', f"Claude Code CLI startup failed, Captain. Detail: {fnf}")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        _cleanup_cli_attachments(attach_tmpdir)
        return
    except Exception as e:
        log.exception(f"[CLI-STREAM] startup error: {e}")
        send_sse('token', f"CLI startup error, Captain. ({e})")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        _cleanup_cli_attachments(attach_tmpdir)
        return

    final_text = ""
    # The CLI session this turn ran in (every stream event carries it) and
    # whether the CLI got as far as emitting anything; see cli_resume.py.
    cli_session_id = ""
    got_event = False
    # Per-reply usage tag, filled from the CLI's final `result` event.
    usage_meta = _empty_usage_meta(_current_provider_id())
    # Set when Claude Code reports it is signed out ("Not logged in · Please run
    # /login", error=authentication_failed). The turn is then answered with
    # sign-in instructions instead of a raw error and is NOT saved to history.
    auth_failed = False

    def _format_cli_detail(tool_name, inp):
        raw = (inp.get("query") or inp.get("url") or inp.get("path") or
               inp.get("command") or inp.get("note") or "")
        if tool_name == "web_search" and raw:
            return f'"{raw[:55]}"' if len(raw) > 55 else f'"{raw}"'
        if tool_name in ("Read", "Write", "read_file", "write_file") and raw:
            return Path(raw).name
        return (raw[:55] + "...") if len(raw) > 55 else raw

    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                log.debug(f"[CLI-STREAM] non-JSON line: {line[:80]}")
                continue

            got_event = True
            if not cli_session_id and isinstance(ev.get("session_id"), str):
                cli_session_id = ev["session_id"]
            etype = ev.get("type", "")
            log.debug(f"[CLI-STREAM] event type={etype!r}")
            if _crew:
                _crew.claude_event(ev)

            if etype == "system" and ev.get("subtype") == "init":
                # Names the real model behind the alias (e.g. claude-opus-5-5),
                # so the picker can show "Opus 5.5". Free: already in the stream.
                _note_claude_model(ev.get("model", ""))

            if etype == "assistant" and ev.get("error") == "authentication_failed":
                # Synthetic "Not logged in" message — handled at the result event.
                auth_failed = True
                continue

            if etype == "assistant":
                msg = ev.get("message", {})
                stop_reason = msg.get("stop_reason", "")
                for block in msg.get("content", []):
                    btype = block.get("type", "")
                    if btype == "text":
                        text = block.get("text", "").strip()
                        if not text:
                            continue
                        # Usage-limit message: swallowed when the turn is
                        # being handed to Codex (provider_failover).
                        if _failover.claim_limit_text(text):
                            continue
                        if stop_reason == "end_turn":
                            # Final response — stream as tokens
                            final_text += text
                            buf = ''
                            for word in text.split(' '):
                                buf += word + ' '
                                if len(buf) >= 25:
                                    send_sse('token', buf)
                                    buf = ''
                            if buf:
                                send_sse('token', buf)
                        elif stop_reason == "tool_use":
                            # Pre-tool reasoning — show as thinking
                            preview = text[:80] + ("..." if len(text) > 80 else "")
                            send_sse('thinking', preview)
                        else:
                            # Unknown stop_reason — treat as final if substantial
                            if len(text) > 50:
                                final_text += text
                                send_sse('token', text)
                    elif btype == "tool_use":
                        name = block.get("name", "")
                        _note_tool_use(name)
                        inp  = block.get("input", {})
                        label  = _TOOL_LABELS.get(name, name.replace("_", " ").title())
                        detail = _format_cli_detail(name, inp)
                        send_sse('thinking', f"{label}{' ' + detail if detail else ''}")

            elif etype == "user":
                # Tool results come back wrapped in a user message
                msg = ev.get("message", {})
                for block in msg.get("content", []):
                    if block.get("type") == "tool_result":
                        raw = block.get("content", "")
                        if isinstance(raw, list):
                            raw = " ".join(b.get("text", "") for b in raw if b.get("type") == "text")
                        preview = str(raw).replace('\n', ' ').strip()[:90]
                        if preview:
                            send_sse('thinking', f"  → {preview}")

            elif etype == "rate_limit_event":
                # Feeds the usage meter every turn; a rejected request marks
                # the turn for failover.
                _failover.claim_rate_event(ev.get("rate_limit_info") or {})

            elif etype == "result":
                result_text = ev.get("result", "").strip()
                is_error    = ev.get("is_error", False)
                subtype     = ev.get("subtype", "")
                log.info(f"[CLI-STREAM] result event: is_error={is_error} subtype={subtype!r} result_text={result_text[:120]!r}")
                usage_meta = _cli_usage_meta(ev, _current_provider_id())
                if (is_error and _failover.claim_limit_text(result_text)) or _failover.handing_off():
                    # The partner provider finishes this turn.
                    continue
                if is_error and not final_text and (
                        auth_failed or cli_console.looks_logged_out("claude", result_text)):
                    auth_failed = True
                    final_text = _emit_login_needed(send_sse, _current_provider_id())
                elif is_error:
                    if subtype == "max_turns":
                        err_msg = "I reached my turn limit on that task, Captain. Try switching to API mode for complex multi-step work, or break the request into smaller steps."
                    elif result_text:
                        err_msg = f"Error from Claude Code, Captain: {result_text}"
                    else:
                        err_msg = f"Claude Code returned an error (subtype: {subtype or 'unknown'}), Captain."
                    if not final_text:
                        send_sse('token', err_msg)
                        final_text = err_msg
                elif result_text and not final_text:
                    # Fallback: result event has text we haven't sent yet
                    final_text = result_text
                    buf = ''
                    for word in result_text.split(' '):
                        buf += word + ' '
                        if len(buf) >= 25:
                            send_sse('token', buf)
                            buf = ''
                    if buf:
                        send_sse('token', buf)

    except Exception as e:
        log.exception(f"[CLI-STREAM] read error: {e}")

    proc.wait()
    # was_killed = killed by user (negative on Unix). On Windows terminate()
    # returns exit code 1 (positive), so also treat exit==1 + recent /stop
    # as a kill. backstop_killed = deliberate end-of-turn kill by the
    # set_project_path marker handler — NOT an abort, NOT an error, the
    # confirmation is already showing via the project_rooted UI event.
    # preempted = a newer turn on the same pane started and tree-killed us.
    # The new turn now owns the pane; we must NOT emit any fallback text or
    # save anything to history (the new turn will overwrite the slot).
    backstop_killed = getattr(proc, "_backstop_killed", False)
    preempted       = getattr(proc, "_preempted", False)
    user_stopped    = getattr(proc, "_user_stopped", False)
    was_killed = ((proc.returncode is not None and proc.returncode < 0)
                  and not backstop_killed and not preempted) or user_stopped
    _unregister_active_proc(proc)
    stderr = proc.stderr.read().strip()
    log.info(f"[CLI-STREAM] done exit={proc.returncode} final_len={len(final_text)} backstop={backstop_killed} preempted={preempted} user_stopped={user_stopped} stderr={stderr[:120]!r}")

    if preempted:
        # A newer turn replaced us. End the stream silently — no fallback,
        # no history write. The new turn owns the pane now.
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        if soul_file_path:
            try: os.unlink(soul_file_path)
            except OSError: pass
        _cleanup_cli_attachments(attach_tmpdir)
        return

    if resume_sid and not got_event and not was_killed and not backstop_killed:
        # The CLI could not reopen the session (it printed an error and
        # exited before any event). Run the turn the normal way instead; the
        # saved session was already used up, so this cannot loop.
        log.warning(f"[RESUME-CLI] resume of {resume_sid} failed, running fresh: "
                    f"exit={proc.returncode} stderr={stderr[:200]!r}")
        if soul_file_path:
            try: os.unlink(soul_file_path)
            except OSError: pass
        _cleanup_cli_attachments(attach_tmpdir)
        return ask_hermes_cli_stream(message, project_path, send_sse)

    if was_killed:
        msg = "Aborted, Captain."
        if not final_text:
            send_sse('token', msg)
            final_text = msg
    elif backstop_killed:
        # Frontend already showed the project_rooted confirmation. Don't
        # add any fallback text here — just let the stream end cleanly.
        if not final_text:
            final_text = "(rooted)"  # placeholder so history isn't empty
    elif _failover.handing_off() or (not final_text and _failover.claim_limit_text(stderr)):
        # The partner provider finishes this turn and saves the history.
        pass
    elif not final_text:
        if cli_console.looks_logged_out("claude", stderr):
            auth_failed = True
            final_text = _emit_login_needed(send_sse, _current_provider_id())
        else:
            fallback = stderr or "I was unable to generate a response, Captain."
            send_sse('token', fallback)
            final_text = fallback

    # Save to history (skip on abort to avoid polluting context, skip a
    # signed-out turn (the buyer will resend once they've logged in), and skip
    # a failover handoff, where the partner provider saves the finished turn).
    if not was_killed and not auth_failed and not _failover.handing_off():
        conversation_history.append({"role": "user",      "content": message})
        conversation_history.append({"role": "assistant",  "content": final_text.strip()})
        if len(conversation_history) > MAX_HISTORY:
            del conversation_history[:-MAX_HISTORY]
        _save_history(conversation_history)
        _session_turns += 1
        # Stopped at the usage limit with no model to hand the turn to: keep
        # the session so a "continue" can reopen it.
        _fctx = _failover.current()
        if _fctx is not None and _fctx.limit is not None and not _fctx.handoff_to and cli_session_id:
            _cli_resume.remember(pane_key, cli_session_id, _active_cwd(), final_text)

    # The usage is real even on an abort or a failover handoff (the tokens
    # were spent), so it is always logged and always sent.
    _log_usage(usage_meta, message)
    send_sse('meta', json.dumps(usage_meta))
    send_sse('done', '')
    # Clean up the temp soul-prompt file created at the top of this function
    if soul_file_path:
        try: os.unlink(soul_file_path)
        except OSError: pass
    # Remove any media attachment temp files staged for this turn.
    _cleanup_cli_attachments(attach_tmpdir)


def _build_history_prompt(message: str, project_path: str = "") -> str:
    """Shared helper: build a single-prompt string with recent history + active project for non-Claude CLIs."""
    prompt = _with_recent_conversation(message)
    active_path = project_path or _project_path
    if active_path:
        prompt = f"[Active project: {active_path}]\n\n{prompt}"
    # Auto memory-bank recall for the non-Claude CLIs (codex / gemini), matching
    # the claude-cli path — cross-pane, best-effort.
    try:
        _recall_block = auto_recall_hint(message)
        if _recall_block:
            prompt = _recall_block + "\n\n" + prompt
    except Exception as e:
        log.warning(f"[RECALL] CLI helper auto-hint failed: {e}")
    # Session resume — per-pane "where each window left off" digest on a
    # resume-shaped ask (codex / gemini path).
    try:
        _resume_block = resume_digest_hint(message)
        if _resume_block:
            prompt = _resume_block + "\n\n" + prompt
    except Exception as e:
        log.warning(f"[RESUME] CLI helper inject failed: {e}")
    return prompt


def ask_codex_cli_stream(message: str, project_path: str, send_sse) -> None:
    """
    OpenAI Codex CLI runner.
    Pipes prompt via stdin to dodge Windows 32KB argv limit.
    Strips OPENAI_API_KEY so codex uses the user's ChatGPT subscription auth.
    Parses --json (JSONL) stream events for tool calls / thinking / final text.
    """
    global _session_turns
    exe = _provider_executable("codex")
    if not exe:
        send_sse('token', "Codex CLI is not installed, Captain. Run: npm i -g @openai/codex")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return

    soul   = _load_soul(mode="cli")
    prompt = _build_history_prompt(message, project_path)
    full_input = soul + "\n\n---\n\n" + prompt  # codex has no --system-prompt; prepend persona

    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")}
    env["NODE_OPTIONS"] = (env.get("NODE_OPTIONS", "") + " --no-deprecation").strip()
    # Model comes from the *current* provider's config so every Codex tier
    # pins the right GPT model. Without -m the CLI silently uses its own default.
    codex_model = PROVIDERS.get(_current_provider_id(), {}).get("model", "") or "gpt-6-astra"
    # Reasoning effort is constrained to the selected model capabilities.
    effort_args = _codex_effort_args()
    _eff_label  = f" · effort {effort_args[1].split('=')[-1]}" if effort_args else ""
    send_sse('thinking', f"*Codex Mode ({codex_model}{_eff_label}) — invoking ChatGPT subscription*")
    log.info(f"[CODEX] subprocess starting model={codex_model} "
             f"effort={_current_effort() or '(auto)'} prompt_len={len(full_input)}")

    try:
        proc = subprocess.Popen(
            [exe, "exec", "--json", "--skip-git-repo-check",
             "-m", codex_model,
             *effort_args,
             *_codex_permission_args()],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            cwd=_active_cwd(), env=env, **_cli_spawn_kwargs(),
        )
        _register_active_proc(proc)
        # Drain diagnostics concurrently: a full stderr pipe blocks stdout too.
        from collections import deque
        stderr_tail = deque(maxlen=128)
        def drain_stderr():
            try:
                while True:
                    chunk = proc.stderr.read(4096)
                    if not chunk:
                        break
                    stderr_tail.append(chunk)
            except (OSError, ValueError):
                pass
        stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
        stderr_thread.start()
        proc.stdin.write(full_input)
        proc.stdin.close()
    except FileNotFoundError:
        send_sse('token', "Codex executable found at startup but failed to launch, Captain.")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return

    final_text = ""
    error_text = ""
    input_tokens = 0
    output_tokens = 0
    cached_tokens = 0
    terminal_received = False

    for line in proc.stdout:
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            log.debug(f"[CODEX] non-JSON: {line[:120]}")
            continue

        etype = ev.get("type", "")
        log.debug(f"[CODEX] event {etype!r}")
        if _crew:
            _crew.codex_event(ev)

        if etype == "thread.started":
            send_sse('thinking', f"Session: {ev.get('thread_id','')[:8]}")

        elif etype == "turn.started":
            send_sse('thinking', "*Reasoning*")

        elif etype == "item.completed":
            # Codex 0.130 wraps text/tool-call/reasoning blocks here
            item = ev.get("item", {}) or {}
            itype = item.get("type", "")
            if itype in ("function_call", "tool_call", "shell_command", "command_execution",
                         "file_change", "mcp_tool_call"):
                _note_tool_use(f"codex:{itype}")
            if itype == "agent_message":
                text = item.get("text") or item.get("message") or ""
                if text:
                    # Codex doesn't stream deltas — text arrives all at once. Chunk it
                    # for a smoother UI feel.
                    final_text += text
                    buf = ""
                    for word in text.split(" "):
                        buf += word + " "
                        if len(buf) >= 25:
                            send_sse('token', buf); buf = ""
                    if buf:
                        send_sse('token', buf)
            elif itype == "agent_reasoning":
                summary = (item.get("text") or item.get("summary") or "")[:80]
                if summary:
                    send_sse('thinking', summary)
            elif itype in ("function_call", "tool_call", "shell_command"):
                name   = item.get("name") or item.get("tool") or item.get("command") or "tool"
                raw    = item.get("arguments") or item.get("command") or ""
                if isinstance(raw, (dict, list)):
                    detail = json.dumps(raw)[:60]
                else:
                    detail = str(raw)[:60]
                send_sse('thinking', f"Running {name}{': ' + detail if detail else ''}")
            elif itype in ("function_call_output", "tool_call_output", "shell_command_output"):
                out = item.get("output") or item.get("result") or ""
                preview = str(out).replace('\n', ' ').strip()[:90]
                if preview:
                    send_sse('thinking', f"  → {preview}")

        elif etype == "turn.completed":
            usage = ev.get("usage", {}) or {}
            input_tokens  = int(usage.get("input_tokens", 0))
            output_tokens = int(usage.get("output_tokens", 0))
            # OpenAI counts cached input inside input_tokens.
            cached_tokens = int(usage.get("cached_input_tokens", 0) or 0)
            terminal_received = True
            break  # Terminal event; inherited pipes may never reach EOF.

        elif etype == "error":
            error_text += ev.get("message", "") + " "

        elif etype == "turn.failed":
            err = (ev.get("error", {}) or {}).get("message", "turn failed")
            error_text += err
            terminal_received = True
            break

    # Bound CLI shutdown after the protocol reports completion.
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
    preempted    = getattr(proc, "_preempted", False)
    user_stopped = getattr(proc, "_user_stopped", False)
    was_killed = ((proc.returncode is not None and proc.returncode < 0) and not preempted and not terminal_received) or user_stopped
    _unregister_active_proc(proc)
    stderr_thread.join(timeout=0.2)
    stderr = "".join(list(stderr_tail)).strip()
    log.info(f"[CODEX] done exit={proc.returncode} final_len={len(final_text)} in={input_tokens} out={output_tokens} preempted={preempted} error={error_text[:120]!r}")

    if preempted:
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return

    if was_killed:
        msg = "Aborted, Captain."
        if not final_text:
            send_sse('token', msg); final_text = msg
    elif not final_text.strip() and _failover.claim_limit_text(f"{error_text}\n{stderr}"):
        # Codex hit its usage limit and Claude is taking the turn over.
        # error_text is set, so this runner skips the history write below.
        error_text = error_text or "usage limit"
    elif not final_text.strip():
        if cli_console.looks_logged_out("codex", f"{error_text}\n{stderr}"):
            # Sends its own reply text + needs_login card. error_text is set, so
            # the history write below is skipped for this signed-out turn.
            final_text = _emit_login_needed(send_sse, _current_provider_id())
            error_text = error_text or "auth"
        else:
            fallback = error_text.strip() or stderr or "Codex returned no output, Captain."
            send_sse('token', fallback)
            final_text = fallback

    if not was_killed and not error_text:
        conversation_history.append({"role": "user",      "content": message})
        conversation_history.append({"role": "assistant", "content": final_text.strip()})
        if len(conversation_history) > MAX_HISTORY:
            del conversation_history[:-MAX_HISTORY]
        _save_history(conversation_history)
        _session_turns += 1

    usage_meta = _empty_usage_meta(_current_provider_id())
    usage_meta.update({
        "input_tokens":      max(0, input_tokens - cached_tokens),
        "output_tokens":     output_tokens,
        "cache_read_tokens": cached_tokens,
        "models": [{"model": codex_model,
                    "input_tokens": max(0, input_tokens - cached_tokens),
                    "output_tokens": output_tokens,
                    "cache_read_tokens": cached_tokens,
                    "cache_write_tokens": 0, "cost_usd": 0.0}],
    })
    _log_usage(usage_meta, message)
    send_sse('meta', json.dumps(usage_meta))
    send_sse('done', '')


def _agy_turn_model() -> str:
    """Hydrogen slug for this turn, with DATA's effort dial applied (Auto
    keeps the refreshed default, normally High)."""
    base = PROVIDERS.get("gemini", {}).get("model", "")
    if not _agy.is_hydrogen(base):
        base = _agy.DEFAULT_MODEL
    listed = (_MODEL_REFRESH.get("gemini", {}) or {}).get("models") or []
    return _agy.with_effort(base, _effective_provider_effort(), listed)


def _agy_ready_for_turn() -> bool:
    """Gate before spawning a Gemini turn. A recorded signed-in state is
    trusted (a turn that hits a lapsed session is stopped and reported). A
    signed-out or missing record is re-checked with the free model listing
    first, because the Captain may have just signed in from the terminal."""
    if _agy_session_state().get("signed_in"):
        return True
    return bool(_agy_probe_and_record("turn"))


_agy_watch_lock = threading.Lock()


def _agy_watch_sign_in(limit_s: float = 600.0, every_s: float = 8.0) -> None:
    """After `gemini login` opens the Antigravity terminal, poll the free
    model listing until the sign-in lands (or ten minutes pass), so the brain
    unlocks and the sign-in banner clears with nothing else to click."""
    if not _agy_watch_lock.acquire(blocking=False):
        return

    def _run():
        global _PENDING_CLI_AUTH
        try:
            deadline = time.time() + limit_s
            while time.time() < deadline:
                time.sleep(every_s)
                if _agy_probe_and_record("login"):
                    _bust_auth_cache()
                    if _PENDING_CLI_AUTH and \
                            cli_console.family_for_provider(_PENDING_CLI_AUTH) == "gemini" and \
                            not str(ACTIVE_PROVIDER).startswith("ollama"):
                        _PENDING_CLI_AUTH = ""
                    log.info("[AGY] sign-in detected after the console login")
                    return
        except Exception as e:
            log.warning(f"[AGY] sign-in watch failed: {e}")
        finally:
            _agy_watch_lock.release()
    threading.Thread(target=_run, daemon=True, name="agy-login-watch").start()


# Watchdog limits for one Antigravity turn, in seconds. stdin stays open until
# the result event (closing it ends the agy session), so a session that never
# sends one would hang the pane for good. agy runs tools itself and a long
# shell command can keep the stream quiet for a while, so the idle limit is
# generous; stderr output counts as activity too.
_AGY_START_TIMEOUT_S = 60.0     # the init event must arrive within this
_AGY_IDLE_TIMEOUT_S = 600.0     # no output at all for this long
_AGY_HARD_CAP_S = 5400.0        # the whole turn
_AGY_WATCH_TICK_S = 0.5


_AGY_AUTH_WAIT_S = 3.0          # how long init may wait for the sign-in log line


def _agy_turn_log_path() -> Path:
    """A fresh per-turn file for agy's log (it names the sign-in in use)."""
    p = Path(tempfile.gettempdir()) / (
        f"data-agy-{os.getpid()}-{threading.get_ident()}-{time.monotonic_ns()}.log")
    try:
        p.unlink()
    except OSError:
        pass
    return p


def _agy_sign_in_problem(log_path: Path, wait_s: float | None = None) -> str:
    """'' when agy's log for this turn shows the free consumer Google sign-in
    with no Cloud project, else a one-line reason. Called at the init event,
    before the prompt is released. agy writes the line before init (checked
    live on v1.5.20), so the short wait only covers a slow disk. Fails CLOSED:
    no line means DATA cannot prove the run is free."""
    deadline = time.monotonic() + (_AGY_AUTH_WAIT_S if wait_s is None else wait_s)
    while True:
        try:
            text = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        verdict = _agy.auth_problem(text)
        if verdict is not None:
            return verdict
        if time.monotonic() >= deadline:
            return "Antigravity did not report which Google sign-in it is using"
        time.sleep(0.1)


def _agy_stop_note(reason: str, refused: str = "") -> str:
    """The chat line for a turn DATA stopped on its own."""
    if reason == "model":
        return (f"{refused}, so DATA stopped it before sending your message. "
                f"DATA runs Gemini on the free Hydrogen model only, Captain.")
    if reason == "auth":
        return (f"{refused}, so DATA stopped it before sending your message. "
                f"DATA runs Gemini on the free Google sign-in only, Captain.")
    def _n(seconds: float, unit: int, word: str) -> str:
        n = max(1, round(seconds / unit))
        return f"{n} {word}" + ("" if n == 1 else "s")
    if reason == "start":
        return (f"Antigravity did not start within {_n(_AGY_START_TIMEOUT_S, 1, 'second')}, "
                f"so DATA stopped it.")
    if reason == "idle":
        return (f"Antigravity went quiet for {_n(_AGY_IDLE_TIMEOUT_S, 60, 'minute')} without "
                f"finishing, so DATA stopped it.")
    if reason == "cap":
        return (f"Antigravity ran past DATA's limit of {_n(_AGY_HARD_CAP_S, 60, 'minute')} "
                f"for one turn, so DATA stopped it.")
    return ""


def ask_gemini_cli_stream(message: str, project_path: str, send_sse) -> None:
    """
    Gemini brain on Google's Antigravity CLI (`agy`), headless stream-json.
    The prompt goes in on stdin as one stream-json message (no Windows 32 KB
    argv limit); replies stream back as step_update text deltas, parsed by
    agy_cli.StreamParser. Free Google sign-in only: billing env vars are
    stripped, AI-credit overage use is forced off on every run, a saved
    API-key or Cloud-project setting refuses the turn before anything is
    spawned, and the prompt is released only once init names a Hydrogen model
    AND agy's per-turn log shows the free consumer sign-in.
    """
    global _session_turns
    exe = _provider_executable("gemini")
    if not exe:
        send_sse('token', "The Antigravity CLI (DATA's Gemini brain) is not installed, Captain. "
                          "Type `install gemini` here, or install it from Settings > AI Connectors.")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return
    # Money gate, checked fresh every turn rather than through the cached probe.
    problem = _agy.settings_problem()
    if problem:
        log.warning(f"[AGY] refused turn: {problem}")
        send_sse('token', f"{problem} DATA runs Gemini on the free Google sign-in only, Captain.")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return
    if not _agy_ready_for_turn():
        _emit_login_needed(send_sse, "gemini")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return

    soul   = _load_soul(mode="cli")
    prompt = _build_history_prompt(message, project_path)
    full_input = soul + "\n\n---\n\n" + prompt

    model = _agy_turn_model()
    log_path = _agy_turn_log_path()
    argv = _agy.build_argv(exe, model, read_only=_turn_read_only(), log_file=str(log_path))
    effort_word = model.rsplit("-", 1)[-1]
    send_sse('thinking', f"*Gemini Mode ({_agy.label(model)}, {effort_word} effort): "
                         f"invoking Antigravity, free tier*")
    log.info(f"[AGY] subprocess starting model={model} read_only={_turn_read_only()} "
             f"prompt_len={len(full_input)}")

    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            cwd=_active_cwd(), env=_agy_child_env(), **_cli_spawn_kwargs(),
        )
        _register_active_proc(proc)
    except OSError as e:
        send_sse('token', f"The Antigravity CLI failed to launch, Captain ({e}).")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return

    from collections import deque
    stderr_tail = deque(maxlen=128)
    auth_hit = threading.Event()
    prompt_ok = threading.Event()    # init arrived, on a Hydrogen model
    turn_over = threading.Event()    # the stdout loop has finished
    started = time.monotonic()
    last_output = [started]          # stdout or stderr, for the idle limit
    stop_reason: list = []           # watchdog or model guard; first one wins
    stop_lock = threading.Lock()

    def _stop(reason: str) -> None:
        with stop_lock:
            if stop_reason or turn_over.is_set():
                return
            stop_reason.append(reason)
        log.warning(f"[AGY] stopping the CLI ({reason})")
        _kill_proc_tree(proc)

    # stderr is read line by line: with no session agy prints "Authentication
    # required" and then WAITS a minute for a pasted code, so a block read
    # would never return. The first such line stops the turn at once.
    def drain_stderr():
        try:
            for ln in iter(proc.stderr.readline, ""):
                last_output[0] = time.monotonic()
                if auth_hit.is_set():
                    continue
                if _agy.AUTH_REQUIRED_RE.search(ln):
                    auth_hit.set()
                    log.warning("[AGY] CLI asked for a sign-in; stopping it")
                    _kill_proc_tree(proc)
                    continue
                stderr_tail.append(ln)
        except (OSError, ValueError):
            pass
    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stderr_thread.start()

    # The prompt is one stream-json line, held back until the init event.
    # With no session agy reads stdin for a pasted sign-in code, so a prompt
    # written up front could be taken (and sent to Google) as that code; init
    # only arrives once agy has a session, and it names the model, which must
    # be Hydrogen before anything is sent (agy prints init before it reads
    # stdin, checked live on v1.5.20). stdin then stays open until the result
    # event arrives: closing it ends the agy session.
    def _feed_stdin():
        while not prompt_ok.wait(0.1):
            if turn_over.is_set() or auth_hit.is_set() or stop_reason:
                return
        try:
            proc.stdin.write(_agy.user_message(full_input))
            proc.stdin.flush()
        except (OSError, ValueError) as ex:
            log.warning(f"[AGY] stdin write failed: {ex!r}")
    threading.Thread(target=_feed_stdin, daemon=True).start()

    # Before init the start limit applies; after it, the idle limit.
    def _watchdog():
        while not turn_over.wait(_AGY_WATCH_TICK_S):
            now = time.monotonic()
            if not prompt_ok.is_set():
                if now - started > _AGY_START_TIMEOUT_S:
                    return _stop("start")
            elif now - last_output[0] > _AGY_IDLE_TIMEOUT_S:
                return _stop("idle")
            if now - started > _AGY_HARD_CAP_S:
                return _stop("cap")
    threading.Thread(target=_watchdog, daemon=True, name="agy-watchdog").start()

    parser = _agy.StreamParser()
    terminal_received = False
    stream_error = ""
    refused = ""        # why the turn was stopped at init, before the prompt
    try:
        for line in proc.stdout:
            last_output[0] = time.monotonic()
            for kind, val in parser.feed(line):
                if kind == "init":
                    # Both gates run before the prompt is released: the model
                    # must be Hydrogen and the sign-in the free consumer one.
                    refused = _agy.model_problem(val)
                    if refused:
                        _stop("model")
                        break
                    refused = _agy_sign_in_problem(log_path)
                    if refused:
                        _stop("auth")
                        break
                    prompt_ok.set()
                elif kind == "token":
                    send_sse('token', val)
                elif kind == "thinking":
                    send_sse('thinking', val)
                elif kind == "tool":
                    _note_tool_use(f"agy:{val}")
                elif kind == "result":
                    terminal_received = True
            if terminal_received or refused:
                break   # one prompt, one result: the turn is complete
    except Exception as e:
        log.warning(f"[AGY] stream read failed: {e}")
        stream_error = f"stream error: {e}"
    finally:
        turn_over.set()
        try:
            proc.stdin.close()
        except (OSError, ValueError):
            pass

    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _kill_proc_tree(proc)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            pass
    preempted    = getattr(proc, "_preempted", False)
    user_stopped = getattr(proc, "_user_stopped", False)
    auth_required = auth_hit.is_set()
    stopped = stop_reason[0] if stop_reason else ""
    was_killed = ((proc.returncode is not None and proc.returncode < 0)
                  and not preempted and not terminal_received and not auth_required
                  and not stopped) or user_stopped
    _unregister_active_proc(proc)
    stderr_thread.join(timeout=0.5)
    try:
        log_path.unlink()   # it holds the account e-mail; agy is done with it
    except OSError:
        pass
    stderr_lines = list(stderr_tail)
    stderr = "".join(stderr_lines).strip()
    final_text = parser.final_text()
    status = parser.status
    error_text = stream_error
    if status and status != "SUCCESS":
        error_text = parser.error or error_text or f"Antigravity ended the turn ({status})."
    stop_note = _agy_stop_note(stopped, refused) if stopped else ""
    usage = parser.usage()
    # Usage is logged under the model agy says it ran (a Hydrogen slug, or a
    # refused one), else the requested slug (no report, or a display name).
    ran_model = (parser.model if parser.model and (_agy.is_hydrogen(parser.model)
                                                   or stopped == "model") else model)
    log.info(f"[AGY] done exit={proc.returncode} status={status or '-'} final_len={len(final_text)} "
             f"model={ran_model} in={usage['input_tokens']} out={usage['output_tokens']} "
             f"preempted={preempted} auth_required={auth_required} stopped={stopped or '-'} "
             f"error={error_text[:160]!r} stderr={stderr[-200:]!r}")

    if preempted:
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return

    gemini_handed_off = False
    if was_killed:
        msg = "Aborted, Captain."
        if not final_text:
            send_sse('token', msg); final_text = msg
    elif auth_required or (not final_text.strip() and
                           cli_console.looks_logged_out("gemini", f"{error_text}\n{stderr}")):
        # The session lapsed (or was signed out) since DATA last checked.
        _agy_record_session(False, "turn")
        if final_text.strip():
            send_sse('token', "\n\n")
        final_text = _emit_login_needed(send_sse, "gemini")
        error_text = error_text or "auth"
    elif stop_note:
        # DATA stopped the turn itself (watchdog, or a non-Hydrogen model).
        note = f"\n\n({stop_note})" if final_text.strip() else stop_note
        send_sse('token', note)
        final_text += note
        error_text = error_text or stop_note
    elif not final_text.strip() and _failover.claim_limit_text(
            f"{error_text}\n{''.join(stderr_lines[-5:])}"):
        # The free quota ran out and the backup model is taking the turn over,
        # so this runner writes no history for it. Only the error and the last
        # few stderr lines are matched, so an old "429" in the log tail of a
        # turn that failed for another reason does not trigger a handoff.
        gemini_handed_off = True
        error_text = error_text or "quota limit"
    elif not final_text.strip():
        fallback = error_text.strip() or stderr[-1500:] or "Gemini returned no output, Captain."
        send_sse('token', fallback)
        final_text = fallback
        error_text = error_text or "no output"
    elif error_text:
        # Part of a reply streamed, then the turn failed (the free quota ran
        # out mid-answer, say). Say so rather than leave a reply that just stops.
        note = f"\n\n(Antigravity stopped: {error_text.strip()[:300]})"
        send_sse('token', note)
        final_text += note

    if terminal_received and status == "SUCCESS":
        _agy_record_session(True, "turn")

    if not was_killed and not error_text and not gemini_handed_off:
        conversation_history.append({"role": "user",      "content": message})
        conversation_history.append({"role": "assistant", "content": final_text.strip()})
        if len(conversation_history) > MAX_HISTORY:
            del conversation_history[:-MAX_HISTORY]
        _save_history(conversation_history)
        _session_turns += 1

    fresh_in = max(0, usage["input_tokens"] - usage["cache_read_tokens"])
    usage_meta = _empty_usage_meta(_current_provider_id())
    usage_meta.update({
        "input_tokens":      fresh_in,
        "output_tokens":     usage["output_tokens"],
        "cache_read_tokens": usage["cache_read_tokens"],
        "models": [{"model": ran_model, "input_tokens": fresh_in,
                    "output_tokens": usage["output_tokens"],
                    "cache_read_tokens": usage["cache_read_tokens"],
                    "cache_write_tokens": 0, "cost_usd": 0.0}],
    })
    _log_usage(usage_meta, message)
    send_sse('meta', json.dumps(usage_meta))
    send_sse('done', '')


def _grok_child_env() -> dict:
    """Environment for Grok Build turns. XAI_API_KEY is removed so Grok can
    only answer on the buyer's subscription sign-in, never metered API billing
    (Grok falls back to that key when no session token is active)."""
    env = {k: v for k, v in os.environ.items()
           if k not in (*_GROK_KEY_ENV, "ANTHROPIC_API_KEY", "OPENAI_API_KEY")}
    env["GROK_DISABLE_AUTOUPDATER"] = "1"   # keep turns fast; updates stay manual
    env["NO_COLOR"] = "1"
    return env


def ask_grok_cli_stream(message: str, project_path: str, send_sse) -> None:
    """
    xAI Grok Build CLI runner (headless mode).
    Grok's headless mode does not read stdin, so the prompt goes through
    --prompt-file (also dodges the Windows 32KB argv limit). Parses the
    --output-format streaming-json events: text / thought / tool_call /
    usage / end / error.
    """
    global _session_turns
    exe = _provider_executable("grok")
    if not exe:
        send_sse('token', "Grok Build is not installed, Captain. Type `install grok` here, "
                          "or install it from Settings > AI Connectors.")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return
    # Never spawn Grok without a subscription session: with no session, or with
    # a saved API key, it would answer on metered xAI billing. Checked fresh on
    # every turn rather than through the cached probe, because this is the
    # money gate.
    if not _grok_cli_authenticated():
        if _grok_stored_api_key():
            msg = ("Grok Build has an xAI API key saved, Captain, and DATA will not run Grok "
                   "on pay-per-use billing. Run `grok logout`, then `grok login` with your "
                   "SuperGrok account, and try again.")
        else:
            msg = ("Grok Build is not signed in, Captain. Run `grok login` and sign in "
                   "with your SuperGrok account, then try again.")
        log.warning("[GROK] refused turn: no subscription session, or an API key is saved")
        send_sse('token', msg)
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return

    soul   = _load_soul(mode="cli")
    prompt = _build_history_prompt(message, project_path)
    full_input = soul + "\n\n---\n\n" + prompt

    import tempfile
    fd, prompt_path = tempfile.mkstemp(prefix="data_grok_", suffix=".txt")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(full_input)

    grok_model = PROVIDERS.get(_current_provider_id(), {}).get("model", "")
    argv = [exe, "--prompt-file", prompt_path,
            "--output-format", "streaming-json",
            "--verbatim",          # no @file / slash-command expansion of DATA's prompt
            "--yolo",              # auto-approve tools, same as the other CLI brains
            "--no-auto-update",
            "--cwd", _active_cwd()]
    if grok_model:
        argv += ["-m", grok_model]
    send_sse('thinking', f"*Grok Mode ({grok_model or 'CLI default'}): invoking SuperGrok subscription*")
    log.info(f"[GROK] subprocess starting model={grok_model or '(default)'} prompt_len={len(full_input)}")

    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            cwd=_active_cwd(), env=_grok_child_env(), **_cli_spawn_kwargs(),
        )
        _register_active_proc(proc)
    except OSError as e:
        try: os.unlink(prompt_path)
        except OSError: pass
        send_sse('token', f"Grok Build failed to launch, Captain ({e}).")
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return

    from collections import deque
    stderr_tail = deque(maxlen=128)
    def drain_stderr():
        try:
            while True:
                chunk = proc.stderr.read(4096)
                if not chunk:
                    break
                stderr_tail.append(chunk)
        except (OSError, ValueError):
            pass
    stderr_thread = threading.Thread(target=drain_stderr, daemon=True)
    stderr_thread.start()

    final_text = ""
    error_text = ""
    input_tokens = 0
    output_tokens = 0
    terminal_received = False
    in_thought = False

    def _as_int(v) -> int:
        try:
            return int(v or 0)
        except (TypeError, ValueError):
            return 0

    # Any surprise mid-stream (an unexpected event shape, a dropped client)
    # must still reach the cleanup below: the prompt file holds the full
    # system prompt and history, and the process must be unregistered.
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                log.debug(f"[GROK] non-JSON: {line[:120]}")
                continue
            if not isinstance(ev, dict):
                continue
            etype = ev.get("type", "")

            if etype == "text":
                text = ev.get("data") or ""
                if isinstance(text, str) and text:
                    in_thought = False
                    final_text += text
                    send_sse('token', text)
            elif etype == "thought":
                if not in_thought:
                    send_sse('thinking', "*Reasoning*")
                    in_thought = True
            elif etype == "tool_call":
                in_thought = False
                name = ev.get("title") or ev.get("toolName") or "tool"
                raw = ev.get("rawInput") or {}
                if isinstance(raw, dict):
                    detail = str(raw.get("path") or raw.get("command") or raw.get("query")
                                 or raw.get("url") or "")[:60]
                else:
                    detail = str(raw)[:60]
                send_sse('thinking', f"Running {name}{': ' + detail if detail else ''}")
            elif etype == "usage":
                u = ev.get("usage") if isinstance(ev.get("usage"), dict) else {}
                input_tokens  += _as_int(u.get("input_tokens"))
                output_tokens += _as_int(u.get("output_tokens"))
            elif etype == "error":
                error_text += str(ev.get("message", "")) + " "
            elif etype == "end":
                u = ev.get("usage") or {}
                if isinstance(u, dict) and (u.get("input_tokens") or u.get("output_tokens")):
                    input_tokens  = _as_int(u.get("input_tokens"))
                    output_tokens = _as_int(u.get("output_tokens"))
                terminal_received = True
                break   # `end` is always the last event
    except Exception as e:
        log.warning(f"[GROK] stream read failed: {e}")
        error_text += f"stream error: {e} "
        try:
            proc.terminate()
        except OSError:
            pass

    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=2)
    try: os.unlink(prompt_path)
    except OSError: pass
    preempted    = getattr(proc, "_preempted", False)
    user_stopped = getattr(proc, "_user_stopped", False)
    was_killed = ((proc.returncode is not None and proc.returncode < 0)
                  and not preempted and not terminal_received) or user_stopped
    _unregister_active_proc(proc)
    stderr_thread.join(timeout=0.2)
    stderr = "".join(list(stderr_tail)).strip()
    log.info(f"[GROK] done exit={proc.returncode} final_len={len(final_text)} in={input_tokens} "
             f"out={output_tokens} preempted={preempted} error={error_text[:120]!r} stderr={stderr[:200]!r}")

    if preempted:
        send_sse('meta', json.dumps({'input_tokens': 0, 'output_tokens': 0}))
        send_sse('done', '')
        return

    if was_killed:
        msg = "Aborted, Captain."
        if not final_text:
            send_sse('token', msg); final_text = msg
    elif not final_text.strip() and _failover.claim_limit_text(f"{error_text}\n{stderr}"):
        # Grok hit its subscription limit and the backup model takes the turn.
        error_text = error_text or "usage limit"
    elif not final_text.strip():
        if cli_console.looks_logged_out("grok", f"{error_text}\n{stderr}"):
            final_text = _emit_login_needed(send_sse, "grok")
            error_text = error_text or "auth"
        else:
            fallback = error_text.strip() or stderr[-1500:] or "Grok returned no output, Captain."
            send_sse('token', fallback)
            final_text = fallback

    if not was_killed and not error_text:
        conversation_history.append({"role": "user",      "content": message})
        conversation_history.append({"role": "assistant", "content": final_text.strip()})
        if len(conversation_history) > MAX_HISTORY:
            del conversation_history[:-MAX_HISTORY]
        _save_history(conversation_history)
        _session_turns += 1

    _log_usage({**_empty_usage_meta(_current_provider_id()),
                "input_tokens": int(input_tokens or 0), "output_tokens": int(output_tokens or 0)}, message)
    send_sse('meta', json.dumps({'input_tokens': input_tokens, 'output_tokens': output_tokens}))
    send_sse('done', '')


def _tools_for_ollama(core_only: bool = False) -> list:
    """
    Convert our Anthropic-shaped TOOLS list into Ollama's function-calling format.
    Difference: 'input_schema' → 'parameters', wrapped in {type: function, function: {...}}.

    core_only=True returns just OLLAMA_CORE_TOOLS. Handing a small local model
    every tool schema costs thousands of prompt tokens and measurably degrades
    tool choice: it picks a plausible neighbour because the list is longer than
    it can hold in attention. Execution is unaffected: the dispatcher still
    resolves every tool by name.
    """
    out = []
    for t in TOOLS:
        if core_only and t["name"] not in OLLAMA_CORE_TOOLS:
            continue
        out.append({
            "type": "function",
            "function": {
                "name":        t["name"],
                "description": t.get("description", ""),
                "parameters":  t.get("input_schema", {"type": "object", "properties": {}}),
            },
        })
    return out


def _extract_tool_calls_from_text(text: str, valid_tool_names: set) -> tuple[list, str]:
    """
    Fallback for Ollama models that emit tool-call-shaped JSON in text content
    instead of populating the structured tool_calls field. Scans for JSON objects
    containing a 'name' that matches a known tool, plus 'arguments' or 'parameters'.

    Returns (tool_calls, cleaned_text) — cleaned_text has the JSON blocks removed
    so we don't leak them into the user-visible response.
    """
    if not text:
        return [], text

    found  = []
    spans  = []  # (start, end) of JSON blocks to strip

    # Walk the string finding balanced { ... } blocks and try to parse each
    i = 0
    while i < len(text):
        if text[i] != "{":
            i += 1
            continue
        depth   = 0
        in_str  = False
        escape  = False
        start   = i
        for j in range(i, len(text)):
            ch = text[j]
            if escape:
                escape = False; continue
            if ch == "\\":
                escape = True; continue
            if ch == '"' and not escape:
                in_str = not in_str; continue
            if in_str:
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    blob = text[start:j + 1]
                    try:
                        obj = json.loads(blob)
                    except Exception:
                        obj = None
                    if isinstance(obj, dict):
                        name = obj.get("name") or obj.get("tool") or obj.get("function")
                        args = obj.get("arguments") or obj.get("parameters") or obj.get("input") or {}
                        if isinstance(name, str) and name in valid_tool_names:
                            if isinstance(args, str):
                                try:
                                    args = json.loads(args)
                                except Exception:
                                    args = {}
                            if not isinstance(args, dict):
                                args = {}
                            found.append({"function": {"name": name, "arguments": args}})
                            spans.append((start, j + 1))
                    i = j + 1
                    break
        else:
            break

    if not spans:
        return [], text

    # Strip the matched JSON blocks from the visible text (in reverse order so offsets stay valid)
    cleaned = text
    for s, e in reversed(spans):
        cleaned = cleaned[:s] + cleaned[e:]
    cleaned = cleaned.strip()
    return found, cleaned


# -- Local-model hardening ---------------------------------------------------
# A small local model used to be handed the SAME system prompt and the SAME 40
# tool schemas as a cloud model: roughly 15,000 tokens of soul plus 6,000 of
# schemas, with no context budget. Measured on a 9B model with a 32K window,
# that left about 6,500 tokens for the conversation AND every tool result, so
# the context guard pruned the model's own tool results mid-turn, erased its
# record of what it had already tried, and it reissued the same call every
# round until the round limit (16 rounds, 371,036 prompt tokens, no text).
#
# Local providers therefore get a DIET: a compact soul, the core tool set only,
# a context window read from the model itself, and loop guards that live in
# Python state where pruning cannot erase them. Nothing here touches the
# Claude, Codex, Gemini or Grok runners.

OLLAMA_CORE_TOOLS = {
    # Filesystem and execution. The irreducible core.
    "read_file", "write_file", "list_directory", "terminal", "execute_python",
    # Knowledge in and out.
    "web_search", "web_extract", "search_history", "recall_memory", "remember",
    # Capability growth and eyes.
    "load_skill", "take_screenshot",
    # Read-only assistant essentials. Kept because voice mode also runs through
    # this runner, and "what is on my calendar" and "any new mail" are the two
    # questions most likely to be asked of a local model.
    "calendar_list_events", "mail_unread",
}
# Last resort when even the smallest soul plus the core tools will not leave
# room for a conversation in a tiny context window.
_OLLAMA_MIN_TOOLS = ("read_file", "list_directory", "web_search", "terminal", "recall_memory")

# Memory sections a small model must carry verbatim when there is no hand-kept
# briefing. Everything else in COMPUTER_MEMORY.md is reference detail it can
# look up with recall_memory.
_LOCAL_MEMORY_KEEP = (
    "hard ", "standing rule", "captain identity", "how the captain likes",
    "workflow preference", "decisions",
)
_LOCAL_MEMORY_CHARS = 6500

_LOCAL_WORKING_RULES = """## Working rules for this local model

You run on a small local model with a limited context window. These rules exist
because that window is tight, and because a confidently wrong answer costs the
Captain far more than a slow one.

1. NEVER invent a fact about this system. You have read_file, terminal and
   search_history. If the Captain asks how something works, what a limit is,
   where a file lives, or why something broke: READ THE SOURCE OR THE LOG AND
   QUOTE IT. If you have not read it this turn, you do not know it. Say "I have
   not checked that yet", then go check. Fabricating a plausible-sounding
   detail is the worst failure mode you have.
2. One tool call at a time, and READ THE RESULT before the next. If a tool
   errors or returns nothing, do NOT reissue the same call with reworded
   arguments. Change approach, or tell the Captain it failed and why.
3. You get a limited number of tool rounds per turn. Plan the shortest path to
   the answer instead of exploring.
4. Keep tool output small. Read specific line ranges, grep instead of dumping
   whole files, and never pour a large file into the conversation.
5. Once you have the answer, STOP calling tools and write it.
6. Your tool set here is reduced to filesystem, shell, python, web, memory, and
   read-only calendar and mail. Publishing, desktop control, window spawning
   and the crew officers are NOT loaded on a local model, so do not offer to
   summon an officer. If the Captain wants those, tell them plainly to switch
   the model picker to a Claude or ChatGPT model.
7. If web_search reports a failure, or its results are about something other
   than the question, do not search again and do not fill in from memory. Tell
   the Captain search is not giving usable results, then share only what you
   know for certain, labeled as unverified.
8. Call tools only through the tool mechanism. Never write tool-call markup
   (such as <function=...>, <parameter=...> or <tool_call>) in your reply.
"""

# The smallest identity that still behaves: used when the context window is too
# small for the full soul and briefing.
_LOCAL_MIN_IDENTITY = """# DATA, Main Computer

You are Data, the main computer of the Dashboard for Agentic Thought and
Action. You are neutral, precise and plain-spoken: no theatrics, no filler
openers. Address the user as "Captain" once per reply. Use your tools to read
real files and run real commands instead of answering from memory."""

# A hand-kept briefing that replaces the digest below on local turns. It lives
# next to each Captain's COMPUTER_MEMORY.md, so a profile switch picks up the
# right one. Kept by hand because a heading filter cannot tell which facts a
# small model needs. A fresh install seeds it from the template shipped beside
# COMPUTER_MEMORY.md (see _seed_local_briefing).
_LOCAL_MEMORY_NAME = "COMPUTER_MEMORY_LOCAL.md"
_LOCAL_MEMORY_MAX_CHARS = 9000      # hard cap; the briefing is meant to stay near 5,000
_LOCAL_SOUL_CHARS = 6000            # cap on the shared soul text a local model carries


def _local_memory_file() -> Path:
    return COMPUTER_MEMORY_FILE.with_name(_LOCAL_MEMORY_NAME)


def _local_memory_text() -> tuple:
    """(text, source) for a local model's prompt: the active Captain's local
    briefing when there is one ("local"), else the heading digest ("digest")."""
    f = _local_memory_file()
    try:
        if f.is_file():
            txt = f.read_text(encoding="utf-8", errors="replace").strip()
            if txt:
                if len(txt) > _LOCAL_MEMORY_MAX_CHARS:
                    log.warning(f"[OLLAMA] {f.name} is {len(txt)} chars; using the first "
                                f"{_LOCAL_MEMORY_MAX_CHARS}. Trim it.")
                    txt = txt[:_LOCAL_MEMORY_MAX_CHARS].rstrip() + "\n[local briefing truncated]"
                return txt, "local"
    except Exception as e:
        log.warning(f"[OLLAMA] could not read {f}: {e}")
    return _local_memory_digest(), "digest"


def _seed_local_briefing() -> list:
    """Give the active Captain and every registered one a local briefing: copy
    the template shipped beside COMPUTER_MEMORY.md into users/<id>/ when that
    Captain has none. Never overwrites. Returns the ids that were seeded, and
    never raises, so it can never block boot."""
    seeded = []
    template = PROJECT_DIR / _LOCAL_MEMORY_NAME
    try:
        if not template.is_file():
            return seeded
        uids = [_ACTIVE_USER] + [u for u in _USERS if u != _ACTIVE_USER]
        for uid in uids:
            try:
                dst = _ensure_user_dir(uid) / _LOCAL_MEMORY_NAME
                if dst.exists():
                    continue
                _shutil.copyfile(str(template), str(dst))
                seeded.append(uid)
            except Exception as e:
                log.warning(f"[OLLAMA] could not seed the local briefing for {uid}: {e}")
    except Exception as e:
        log.warning(f"[OLLAMA] local briefing seed skipped: {e}")
    return seeded


def _local_model_status() -> str:
    """One line on which cloud models can answer right now, so a local model
    answers "why can't I use Claude" from the failover state, not a guess."""
    try:
        snap = _failover.snapshot()
    except Exception:
        return ""
    parts = []
    fams = [("claude", "Claude"), ("codex", "ChatGPT"), ("gemini", "Gemini"), ("grok", "Grok")]
    if _openrouter_key():
        fams.append(("openrouter", "OpenRouter free models"))
    for fam, label in fams:
        try:
            until = _failover.limited_until(fam)
        except Exception:
            until = None
        meter = snap.get(fam) if isinstance(snap.get(fam), dict) else {}
        if until:
            when = _failover._fmt_time(until)
            parts.append(f"{label} is at its usage limit{' until ' + when if when else ''}")
        elif fam == "openrouter" and _openrouter_hold():
            parts.append(f"{label}: {_openrouter_hold()}")
        elif meter.get("blocked_reason"):
            parts.append(f"{label}: {meter['blocked_reason']}")
        else:
            parts.append(f"{label} has no known limit")
    return "Model status right now: " + "; ".join(parts) + "."


def _local_memory_digest() -> str:
    """
    Compact COMPUTER_MEMORY.md for a small local model: keep the behavioral
    rules it must never break, drop the reference sections it can look up with
    recall_memory.
    """
    try:
        if not COMPUTER_MEMORY_FILE.exists():
            return ""
        raw = COMPUTER_MEMORY_FILE.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""

    chunks, current = [], []
    for line in raw.splitlines():
        if line.startswith("### ") or line.startswith("## "):
            if current:
                chunks.append("\n".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        chunks.append("\n".join(current))

    kept, used = [], 0
    for ch in chunks:
        lines = ch.splitlines()
        if not lines:
            continue
        head = lines[0].lower()
        if not any(k in head for k in _LOCAL_MEMORY_KEEP):
            continue
        if used + len(ch) > _LOCAL_MEMORY_CHARS:
            break
        kept.append(ch.strip())
        used += len(ch)
    return "\n\n".join(kept)


def _local_soul_core() -> str:
    """The identity text for a local turn: the active crew officer's persona
    when one drives the main channel, else the installed soul (capped), else
    the built-in neutral identity."""
    crew = (MAIN_CHAT_CREW or "data").lower()
    if crew != "data":
        spec = CREW_VOICES.get(crew)
        persona = spec.get("persona") if spec else None
        if persona:
            return persona.strip() + _CREW_WORK_RULES
    sp = HERMES_DIR / "SOUL.md"
    try:
        core = sp.read_text(encoding="utf-8", errors="replace").strip() if sp.exists() else ""
    except Exception:
        core = ""
    if not core:
        return _COMPUTER_IDENTITY.strip()
    if len(core) > _LOCAL_SOUL_CHARS:
        core = core[:_LOCAL_SOUL_CHARS].rsplit("\n", 1)[0].rstrip() + "\n[soul shortened for a local model]"
    return core


def _load_soul_local(level: int = 0) -> str:
    """
    Compact system prompt for local Ollama models (3B to 9B class).
    Identity, hard rules, runtime truth, and small-model working discipline.

    level 0: identity, local briefing, model status, runtime, working rules.
    level 1: the same with the identity and briefing cut short.
    level 2: a minimal identity plus runtime and working rules only. Used when
             the context window is too small for anything more.

    Deliberately omits the skills manifest, the skill-install runbook, the
    source-file index, and the dashboard marker documentation for tools a local
    model is not given. Those cost thousands of tokens and a small model cannot
    reliably act on any of them.
    """
    captain = _active_captain_block()
    _pid    = _current_provider_id()
    _cfg    = PROVIDERS.get(_pid, {})
    _model  = _cfg.get("model", MODEL)
    _label  = _cfg.get("label", _pid)

    if level >= 2:
        crew = (MAIN_CHAT_CREW or "data").lower()
        spec = CREW_VOICES.get(crew) if crew != "data" else None
        persona = (spec or {}).get("persona")
        core = (persona.strip() if persona else _LOCAL_MIN_IDENTITY)
    else:
        core = _local_soul_core()
        if level == 1 and len(core) > 2500:
            core = core[:2500].rsplit("\n", 1)[0].rstrip()

    parts = [captain + core.strip()]

    status = ""
    if level < 2:
        mem, src = _local_memory_text()
        if mem:
            if level == 1 and len(mem) > 2500:
                mem = mem[:2500].rsplit("\n", 1)[0].rstrip() + "\n[briefing shortened]"
            head = ("## Your Persistent Memory (local briefing)" if src == "local"
                    else "## Your Persistent Memory (non-negotiable rules)")
            parts.append(head + "\n\n" + mem)
        status = _local_model_status()

    runtime = (
        f"## Runtime Configuration\n"
        f"You are running on the model `{_model}` (provider: {_label}), served locally by "
        f"Ollama. The bridge is on localhost:{PORT}. If the Captain asks what model you are, "
        f"answer `{_model}` verbatim. Ignore any older answer in the history naming a different "
        f"model. You are NOT Claude and NOT GPT unless that word literally appears in the model "
        f"name above. The dashboard can also answer with other models when they are connected; "
        f"Auto mode or the model picker chooses for each turn, and this turn it is you."
        f"{chr(10) * 2 + status if status else ''}"
    )
    if level < 2:
        runtime += (
            f"\n\nYour persistent memory above is a condensed briefing written for you. Do not "
            f"read the full memory file whole: it is long and will crowd out the conversation. "
            f"For one specific fact, call recall_memory with a short query.\n\n"
            f"Detail this prompt does not carry lives on disk. Read it rather than guessing:\n"
            f"- Your own source code: {Path(__file__).resolve()}\n"
            f"- Full persistent memory: {COMPUTER_MEMORY_FILE}\n"
            f"- Bridge log: {LOG_FILE}"
        )
    parts.append(runtime)
    parts.append(_LOCAL_WORKING_RULES)
    # Small models copy the punctuation they are shown, so the shared soul's
    # em dashes become colons here.
    return re.sub(r"[ \t]*" + chr(0x2014) + r"[ \t]*", ": ", "\n\n".join(parts))


# ── Prompt-mode tool calling ────────────────────────────────────────────────
# Ollama attaches a model-scoped Go parser to models whose template declares
# tool support. That parser reads the model's tool calls as strict XML, and a
# small model that emits the Anthropic-ish shape
#
#     <function=read_file><parameter=path>...</parameter></function>
#
# instead of <tool_call>{json}</tool_call> makes it fail with
#     "XML syntax error on line 5: element <function> closed by </parameter>"
# which kills the ENTIRE turn (an HTTP 500 before the stream, or an in-stream
# error object once the first chunk has flushed). Re-rolling only re-rolls the
# dice; the fault is structural.
#
# Two defences live here:
#   1. A model with NO 'tools' capability has no such parser, and stock models
#      of that kind used to fail outright. For those this module takes over:
#      it injects the tool schemas into the system prompt, sends no `tools`
#      key, and reads the calls back out of plain text with a parser that
#      accepts every shape small models are known to emit.
#   2. For tool-capable models the native path stays, but a parse fault is
#      detected (HTTP 500 or in-stream) and re-rolled with a fresh seed, then
#      answered without tools as a last resort.

_OLLAMA_SHOW_CACHE = {}        # (base url, model) -> (timestamp, info dict)
_OLLAMA_SHOW_TTL   = 300.0     # re-probe every 5 min; a rebuild changes caps


def _ollama_base_url(chat_url: str) -> str:
    """'http://host:11434/api/chat' -> 'http://host:11434'."""
    return chat_url.split("/api/")[0] if "/api/" in chat_url else chat_url.rstrip("/")


def _ollama_show_info(model: str, chat_url: str) -> dict:
    """What Ollama's /api/show says about `model`, cached for 5 minutes:
    {"caps": [...], "ctx": trained context length, "declared": num_ctx a
    Modelfile set}. Zero or empty means unknown. A failed probe returns the
    empty answer and is deliberately NOT cached, so a transient daemon hiccup
    cannot silently downgrade a perfectly good model."""
    base = _ollama_base_url(chat_url)
    key = (base, model)
    now = time.time()
    hit = _OLLAMA_SHOW_CACHE.get(key)
    if hit and now - hit[0] < _OLLAMA_SHOW_TTL:
        return hit[1]
    empty = {"caps": [], "ctx": 0, "declared": 0}
    try:
        req = urllib.request.Request(
            base + "/api/show",
            data=json.dumps({"model": model}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        log.warning(f"[OLLAMA] model probe failed for {model}: {e}")
        return empty
    ctx = 0
    for k, v in (data.get("model_info") or {}).items():
        if str(k).endswith(".context_length"):
            try:
                ctx = int(v)
            except Exception:
                ctx = 0
            break
    declared = 0
    m = re.search(r"(?mi)^\s*num_ctx\s+(\d+)", str(data.get("parameters") or ""))
    if m:
        declared = int(m.group(1))
    info = {"caps": list(data.get("capabilities") or []), "ctx": ctx, "declared": declared}
    _OLLAMA_SHOW_CACHE[key] = (now, info)
    log.info(f"[OLLAMA] {model} capabilities={info['caps']} context_length={ctx} "
             f"modelfile_num_ctx={declared or '-'}")
    return info


def _ollama_model_caps(model: str, chat_url: str) -> list:
    """Capabilities Ollama advertises for `model`. [] means unknown, and callers
    must treat it as "unknown" rather than "no tools"."""
    return _ollama_show_info(model, chat_url)["caps"]


def _ollama_uses_prompt_tools(model: str, chat_url: str) -> bool:
    """True when we must drive tool calling ourselves from the prompt.

    A model with no 'tools' capability has no Go parser attached and cannot
    take a `tools` key at all. An empty (failed) probe returns False so we fall
    back to the native path rather than guess.
    """
    caps = _ollama_model_caps(model, chat_url)
    return bool(caps) and "tools" not in caps


def _ollama_has_thinking(model: str, chat_url: str) -> bool:
    """True when the model can stream a chain of thought. Only then is the
    `think` key sent, because other models reject it."""
    return "thinking" in _ollama_model_caps(model, chat_url)


def _tool_spec_prompt(ollama_tools: list) -> str:
    """Render the tool schemas into the system prompt, using the Hermes/Qwen
    <tools> convention that local model families were trained on, so adherence
    stays high without Ollama's parser in the loop."""
    specs = "\n".join(
        json.dumps(t.get("function", {}), ensure_ascii=False, separators=(",", ":"))
        for t in ollama_tools
    )
    return (
        "\n\n# TOOLS\n"
        "You have tools. Their JSON schemas, one per line:\n"
        "<tools>\n" + specs + "\n</tools>\n\n"
        "To call a tool, emit a block in EXACTLY this form:\n"
        "<tool_call>\n"
        '{"name": "<tool name>", "arguments": {<arguments as a JSON object>}}\n'
        "</tool_call>\n\n"
        "Rules:\n"
        "- arguments is ALWAYS a JSON object, even when empty: {}.\n"
        "- One <tool_call> block per call; emit several blocks to make several calls.\n"
        "- Do not wrap the block in markdown fences and do not explain it.\n"
        "- Never invent a tool result. The real result arrives in the next turn.\n"
        "- When you have what you need, reply in plain prose with no <tool_call> block.\n"
        "\n"
        "You cannot see this machine. If the Captain's request touches a file, a\n"
        "folder, a command, the web or your memory, and you have not already read\n"
        "it IN THIS TURN, your first output must be a <tool_call> block. Describing\n"
        "the contents of something you did not read is fabrication, not an answer.\n"
    )


# Lenient tool-call readers. Every pattern below is a shape small models have
# actually been observed to emit. Being liberal here is the whole point: a shape
# we fail to recognise costs a wasted round, but it can no longer crash the turn.
_TOOLCALL_BLOCK_RE = re.compile(
    r"<\s*tool_call\s*>(.*?)(?:<\s*/\s*tool_call\s*>|\Z)", re.S | re.I)
_FUNC_EQ_RE = re.compile(
    r"<\s*function\s*=\s*([A-Za-z0-9_.\-]+)\s*>(.*?)(?:<\s*/\s*function\s*>|\Z)", re.S | re.I)
_INVOKE_RE = re.compile(
    r"<\s*invoke\s+name\s*=\s*[\"']?([A-Za-z0-9_.\-]+)[\"']?\s*>(.*?)(?:<\s*/\s*invoke\s*>|\Z)",
    re.S | re.I)
_PARAM_ANY_RE = re.compile(
    r"<\s*parameter\s*(?:=|\s+name\s*=)\s*[\"']?([A-Za-z0-9_.\-]+)[\"']?\s*>(.*?)"
    r"(?:<\s*/\s*parameter\s*>|\Z)", re.S | re.I)
_FENCED_JSON_RE = re.compile(
    r"```(?:json|tool_call|tool)?\s*(\{.*?\})\s*```", re.S | re.I)
# Wrapper tags that carry no payload of their own but must not leak to the Captain.
_ORPHAN_TAG_RE = re.compile(
    r"<\s*/?\s*(?:tool_call|function_calls|invoke|function|parameter|tool_response)"
    r"(?:\s*=[^>]*|\s+[^>]*)?>", re.I)


def _first_json_object(blob: str):
    """First balanced {...} in `blob`, parsed. None when there is not one."""
    depth = 0
    in_str = False
    escape = False
    start = -1
    for i, ch in enumerate(blob or ""):
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if in_str:
            continue
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth:
                depth -= 1
                if depth == 0 and start >= 0:
                    try:
                        return json.loads(blob[start:i + 1])
                    except Exception:
                        start = -1
    return None


def _coerce_arg(raw: str, prop_schema: dict):
    """Tag-style parameters arrive as raw strings. Cast them to the type the
    tool's own schema declares, so execute_python(timeout=60) is an int, not '60'."""
    val = (raw or "").strip()
    typ = (prop_schema or {}).get("type")
    try:
        if typ == "integer":
            return int(val)
        if typ == "number":
            return float(val)
        if typ == "boolean":
            low = val.lower()
            if low in ("true", "yes", "1"):
                return True
            if low in ("false", "no", "0"):
                return False
        if typ in ("object", "array"):
            return json.loads(val)
    except Exception:
        pass          # unparseable for the declared type: hand over the string
    return val


def _args_from_tags(body: str, props: dict) -> dict:
    """Pull <parameter=k>v</parameter> and <parameter name="k">v</parameter> pairs."""
    args = {}
    for pm in _PARAM_ANY_RE.finditer(body or ""):
        key = pm.group(1)
        args[key] = _coerce_arg(pm.group(2), (props or {}).get(key))
    return args


def _normalize_json_call(obj, valid_tool_names: set, strict: bool):
    """Turn a parsed JSON object into a tool call, or None.

    strict=True demands a known tool name (used for loose, unmarked JSON found
    in prose). strict=False accepts an unknown name too, because the model
    wrapped it in an explicit <tool_call> block and clearly MEANT a call:
    letting it through makes execute_tool answer "Unknown tool: x", which the
    model can read and correct, instead of the block leaking into the reply.
    """
    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or obj.get("tool") or obj.get("function")
    if isinstance(name, dict):                       # {"function": {"name": ...}}
        inner = name
        name = inner.get("name")
        obj = {**obj, "arguments": inner.get("arguments", obj.get("arguments"))}
    if not isinstance(name, str) or not name:
        return None
    if strict and name not in valid_tool_names:
        return None
    args = obj.get("arguments")
    if args is None:
        args = obj.get("parameters")
    if args is None:
        args = obj.get("input")
    if args is None:
        args = {}
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = {}
    if not isinstance(args, dict):
        args = {}
    return {"function": {"name": name, "arguments": args}}


def _parse_tool_calls_lenient(text: str, valid_tool_names: set,
                              schemas: dict = None) -> tuple:
    """Read tool calls out of a model's plain text, accepting every shape small
    models emit. Returns (tool_calls, cleaned_text).

    Recognised, in order of confidence:
      1. <tool_call>{"name":..,"arguments":{..}}</tool_call>       (canonical)
      2. <tool_call><function=NAME><parameter=K>V</parameter></function></tool_call>
         (the shape that makes Ollama's Go XML parser abort the turn)
      3. bare <function=NAME>... / <invoke name="NAME">...         (unwrapped)
      4. ```json {"name":..,"arguments":{..}} ```                  (fenced)
      5. unmarked JSON in prose                    (via _extract_tool_calls_from_text)

    Unclosed tags are handled: every pattern terminates at \\Z, so a response
    truncated mid-tag still yields its call instead of losing it.
    """
    if not text:
        return [], text
    schemas = schemas or {}

    def _props(name: str) -> dict:
        return ((schemas.get(name) or {}).get("properties") or {})

    found, spans = [], []

    # 1 + 2: explicit <tool_call> blocks
    for m in _TOOLCALL_BLOCK_RE.finditer(text):
        inner = (m.group(1) or "").strip()
        before = len(found)
        call = _normalize_json_call(_first_json_object(inner), valid_tool_names, strict=False)
        if call:
            found.append(call)
        else:
            for fm in list(_FUNC_EQ_RE.finditer(inner)) + list(_INVOKE_RE.finditer(inner)):
                nm = fm.group(1)
                found.append({"function": {"name": nm,
                                           "arguments": _args_from_tags(fm.group(2), _props(nm))}})
        if len(found) > before:
            spans.append((m.start(), m.end()))

    def _covered(a: int, b: int) -> bool:
        return any(s <= a and b <= e for s, e in spans)

    # 3: bare tag-style calls that were never wrapped in <tool_call>
    for rx in (_FUNC_EQ_RE, _INVOKE_RE):
        for fm in rx.finditer(text):
            if _covered(fm.start(), fm.end()):
                continue
            nm = fm.group(1)
            if nm not in valid_tool_names:
                continue          # unwrapped AND unknown: too weak to act on
            found.append({"function": {"name": nm,
                                       "arguments": _args_from_tags(fm.group(2), _props(nm))}})
            spans.append((fm.start(), fm.end()))

    # 4: fenced JSON the model wrapped in markdown despite being told not to
    for fm in _FENCED_JSON_RE.finditer(text):
        if _covered(fm.start(), fm.end()):
            continue
        call = _normalize_json_call(_first_json_object(fm.group(1)), valid_tool_names, strict=True)
        if call:
            found.append(call)
            spans.append((fm.start(), fm.end()))

    cleaned = text
    for s, e in sorted(spans, reverse=True):
        cleaned = cleaned[:s] + cleaned[e:]

    # 5: unmarked JSON left in the prose
    if not found:
        loose, cleaned2 = _extract_tool_calls_from_text(cleaned, valid_tool_names)
        if loose:
            found.extend(loose)
            cleaned = cleaned2

    # Strip any wrapper tags left behind so they never reach the Captain.
    cleaned = _ORPHAN_TAG_RE.sub("", cleaned).strip()
    return found, cleaned


# Tokens that can begin tool-call markup. In prompt mode the tool call IS the
# content, so everything from the first of these onward must be held back:
# raw <tool_call> tags must never render as chat text on the Captain's screen.
_STREAM_SNIFF = ("<tool_call", "<function", "<invoke", "<parameter", "<tool_response")


def _stream_guard_split(buf: str) -> tuple:
    """Split a streaming buffer into (emit_now, hold_back, tripped).

    tripped=True once tool-call markup has definitely begun; the caller stops
    emitting for the rest of the round. Until then a trailing partial '<...'
    that could still grow into a tag is held back, so a tag can never reach the
    screen one character at a time.
    """
    low = buf.lower()
    hits = [low.find(t) for t in _STREAM_SNIFF if low.find(t) != -1]
    if hits:
        cut = min(hits)
        return buf[:cut], "", True
    pos = buf.rfind("<")
    if pos == -1:
        return buf, "", False
    tail = low[pos:]
    if any(t.startswith(tail) for t in _STREAM_SNIFF):
        return buf[:pos], buf[pos:], False
    return buf, "", False


def _flush_tail(cleaned: str, streamed: str) -> str:
    """Return the part of `cleaned` that is not on the Captain's screen yet.

    `streamed` is what _stream_guard_split already sent, token by token.
    `cleaned` is the SAME reply after _parse_tool_calls_lenient excised tool-call
    markup and ran .strip() over the whole string. That strip alone makes the
    two diverge whenever the model opens its reply with a newline.

    A bare `cleaned.startswith(streamed)` check that emits nothing when it fails
    lets a single leading newline swallow the entire rest of the answer: the
    Captain sees the text up to the point the guard tripped and nothing after
    it, while the full reply is still written to history.

    Align on visible characters instead, skipping whitespace on both sides, and
    return everything from the first position that has not been shown. Worst
    case this repeats a few characters; it can no longer drop the answer.
    """
    if not cleaned:
        return ""
    if not streamed:
        return cleaned
    if cleaned.startswith(streamed):
        return cleaned[len(streamed):]          # exact match, fast path

    i = j = 0
    n, m = len(cleaned), len(streamed)
    # Index in `cleaned` just past the last visible character confirmed on screen.
    anchor = 0
    while i < n and j < m:
        if cleaned[i].isspace():
            i += 1
            continue
        if streamed[j].isspace():
            j += 1
            continue
        if cleaned[i] != streamed[j]:
            break                                # genuine divergence
        i += 1
        j += 1
        anchor = i

    if j < m:
        # Visible text itself diverged. Everything from the break point on is
        # either unshown or shown differently; emit it rather than lose it.
        return cleaned[i:]

    # Every visible character of `streamed` is accounted for, so the junction is
    # pure whitespace. Emit only the whitespace the screen has not had yet, so a
    # paragraph break survives the handoff instead of collapsing or doubling.
    shown_ws = len(streamed) - len(streamed[:len(streamed)].rstrip())
    run = 0
    while anchor + run < n and cleaned[anchor + run].isspace():
        run += 1
    return cleaned[anchor + min(shown_ws, run):]


def _render_tool_calls_as_text(tool_calls: list) -> str:
    """Re-render executed calls in canonical form for the assistant turn.

    In prompt mode the model has no 'tools' capability, so Ollama's renderer
    DROPS a structured `tool_calls` field on an assistant message and the model
    simply re-issues the same call. Writing the calls back as text keeps the
    model's own record of what it already did, which is what stops it looping
    on an identical call.
    """
    out = []
    for tc in tool_calls:
        fn = tc.get("function", {}) or {}
        try:
            args = json.dumps(fn.get("arguments", {}), ensure_ascii=False)
        except Exception:
            args = "{}"
        out.append('<tool_call>\n{"name": "%s", "arguments": %s}\n</tool_call>'
                   % (fn.get("name", ""), args))
    return "\n".join(out)


_XML_PARSE_FAULT_MARKERS = (
    "xml syntax",          # Go encoding/xml: "element <function> closed by </parameter>"
    "tool call parsing",   # Ollama's own wrapper text
    "unexpected eof",      # tool-call block truncated mid-tag
    "closed by",           # mismatched tag pair, however phrased
)


def _is_xml_parse_fault(text: str) -> bool:
    """True when an Ollama error is its XML tool-call parser rejecting a
    malformed tag, rather than a real failure.

    Ollama surfaces this fault TWO ways depending on timing: as a pre-stream
    HTTP 500, or, once the first chunk has already flushed, as an in-stream
    NDJSON error object on an HTTP 200 response. Both are the same sampling
    artifact and both are safe to re-roll.
    """
    t = (text or "").lower()
    return any(m in t for m in _XML_PARSE_FAULT_MARKERS)


# -- Context-window budget ---------------------------------------------------
# Ollama silently truncates a prompt that does not fit num_ctx, and its default
# window is small (often 2048 to 4096 tokens). A system prompt cut from the
# front loses the instructions first, so the model looks broken. This runner
# therefore always sends options.num_ctx explicitly. The size comes from the
# model itself (its trained context length from /api/show, or the num_ctx its
# Modelfile declares), never a hard-coded guess, and is capped to what a
# typical machine can hold: a bigger window costs memory and prefill time.
#
#   DATA_OLLAMA_NUM_CTX  environment variable: the cap, instead of 16384
#
# When the model's window cannot be read the conservative default is 8192.
OLLAMA_DEFAULT_CTX     = 8192    # used when the model's window cannot be read
OLLAMA_CTX_CAP         = 16384   # default cap; DATA_OLLAMA_NUM_CTX overrides it
OLLAMA_CTX_FLOOR       = 2048    # never ask for less than this
OLLAMA_MAX_PREDICT     = 4096    # ceiling for one reply's tokens (a quarter of the window below that)
OLLAMA_MAX_LOOPS       = 8       # tool rounds per turn; each one re-reads the whole prompt
OLLAMA_MAX_TOOL_CHARS  = 6000    # ceiling for one tool result (about 1,900 tokens)
OLLAMA_CHARS_PER_TOKEN = 3.2     # deliberately pessimistic estimate for budget math

# Qwen3 and DeepSeek-R1 class local models are REASONING models. With thinking
# enabled they stream their chain of thought into message.thinking and leave
# message.content empty until the very end, so a client that only reads
# .content sees zero bytes. Keep this False for the chat panes.
OLLAMA_THINKING = False


def _ollama_ctx_cap() -> tuple:
    """(cap, explicit): DATA_OLLAMA_NUM_CTX when it is a usable number, else
    the built-in cap."""
    raw = (os.environ.get("DATA_OLLAMA_NUM_CTX") or "").strip()
    if raw:
        try:
            v = int(raw)
            if v >= OLLAMA_CTX_FLOOR:
                return v, True
        except ValueError:
            pass
        log.warning(f"[OLLAMA] ignoring DATA_OLLAMA_NUM_CTX={raw!r}: need a whole number "
                    f"of at least {OLLAMA_CTX_FLOOR}")
    return OLLAMA_CTX_CAP, False


def _ollama_num_ctx(model: str, chat_url: str) -> tuple:
    """(num_ctx, why) for this model: its own context length capped for this
    machine. Never raises."""
    try:
        cap, explicit = _ollama_ctx_cap()
        info = _ollama_show_info(model, chat_url)
        model_ctx = int(info.get("ctx") or 0)
        declared = int(info.get("declared") or 0)
        if model_ctx:
            ctx, why = min(model_ctx, cap), "model"
            if model_ctx > cap:
                why = "env cap" if explicit else "cap"
        elif explicit:
            ctx, why = cap, "env"
        else:
            ctx, why = min(OLLAMA_DEFAULT_CTX, cap), "default"
        if declared and not explicit and declared < ctx:
            ctx, why = declared, "modelfile"
        return max(OLLAMA_CTX_FLOOR, ctx), why
    except Exception as e:
        log.warning(f"[OLLAMA] could not size the context window: {e}")
        return OLLAMA_DEFAULT_CTX, "default"


def _ollama_gen_reserve(num_ctx: int) -> int:
    """Tokens set aside for the reply: a quarter of the window, at most 4096."""
    return max(512, min(OLLAMA_MAX_PREDICT, int(num_ctx) // 4))


def _ollama_budget(num_ctx: int) -> int:
    """Prompt tokens allowed: the window minus the reply reserve."""
    return int(num_ctx) - _ollama_gen_reserve(num_ctx)


def _ollama_max_tool_chars(num_ctx: int) -> int:
    """Cap for one tool result, scaled so a small window is not swamped: at most
    a quarter of the prompt budget, never above OLLAMA_MAX_TOOL_CHARS."""
    quarter = int(_ollama_budget(num_ctx) * OLLAMA_CHARS_PER_TOKEN / 4)
    return max(1500, min(OLLAMA_MAX_TOOL_CHARS, quarter))


def _ollama_est_tokens(messages: list, tools_json_len: int = 0) -> int:
    """Rough, deliberately pessimistic token estimate for an Ollama chat payload."""
    chars = 0
    for m in messages:
        chars += len(str(m.get("content", "") or ""))
        for tc in (m.get("tool_calls") or []):
            try:
                chars += len(json.dumps(tc))
            except Exception:
                chars += 200
    return int((chars + tools_json_len) / OLLAMA_CHARS_PER_TOKEN)


def _ollama_fit_instructions(num_ctx: int, tools: list, voice: bool = False) -> tuple:
    """Pick the richest system prompt that still leaves room for a conversation.

    Returns (soul, tools, level, tools_trimmed). The soul plus the tool schemas
    must leave a quarter of the prompt budget (at least 1,200 tokens) free for
    the request and its tool results. When the full local soul does not fit it
    shrinks to level 1, then to level 2 (identity plus working rules); if even
    that is too big the tool list is cut to the minimum set. Never raises.
    """
    budget = _ollama_budget(num_ctx)
    room = max(1200, budget // 4)
    tool_chars = len(json.dumps(tools))
    soul, level = "", 0
    for level in ((0,) if voice else (0, 1, 2)):
        try:
            soul = _load_soul(mode="cli") if voice else _load_soul_local(level=level)
        except Exception as e:
            log.warning(f"[OLLAMA] soul level {level} failed to build: {e}")
            soul = _LOCAL_MIN_IDENTITY
            level = 2
            break
        if int((len(soul) + tool_chars) / OLLAMA_CHARS_PER_TOKEN) + room <= budget:
            return soul, tools, level, False
    small = [t for t in tools if t["function"]["name"] in _OLLAMA_MIN_TOOLS]
    if small and len(small) < len(tools):
        return soul, small, level, True
    return soul, tools, level, False


def _ollama_fit_prompt(prompt: str, soul_tokens: int, num_ctx: int) -> str:
    """Trim the oldest part of the request when it alone would crowd out tool
    results. It keeps the end, which is the Captain's actual message."""
    cap_tokens = max(600, int((_ollama_budget(num_ctx) - soul_tokens) * 0.6))
    if int(len(prompt) / OLLAMA_CHARS_PER_TOKEN) <= cap_tokens:
        return prompt
    keep = int(cap_tokens * OLLAMA_CHARS_PER_TOKEN)
    tail = prompt[-keep:]
    nl = tail.find("\n")
    if 0 <= nl < 400:
        tail = tail[nl + 1:]
    log.warning(f"[OLLAMA] request of {len(prompt)} chars trimmed to {len(tail)} to fit the "
                f"{num_ctx}-token window")
    return "[Earlier conversation trimmed to fit this model's context window.]\n" + tail


def _ollama_prune(messages: list, tools_json_len: int, send_sse=None,
                  num_ctx: int = OLLAMA_DEFAULT_CTX) -> list:
    """
    Drop the OLDEST tool results until the payload fits the context window.
    Always keeps messages[0] (system soul) and messages[1] (the user prompt):
    truncation from the front is precisely what makes a model lose its
    instructions.
    """
    budget = _ollama_budget(num_ctx)
    if _ollama_est_tokens(messages, tools_json_len) <= budget:
        return messages
    head, tail = messages[:2], list(messages[2:])
    dropped = 0
    while tail and _ollama_est_tokens(head + tail, tools_json_len) > budget:
        tail.pop(0)
        dropped += 1
    # Never leave a "tool" result whose originating assistant tool_calls message
    # was just pruned away: an orphaned tool role confuses the chat template.
    while tail and tail[0].get("role") == "tool":
        tail.pop(0)
        dropped += 1
    if dropped:
        log.warning(f"[OLLAMA] context guard pruned {dropped} old message(s) to stay under {budget} tokens")
        if send_sse:
            send_sse('thinking', f"*Context guard: pruned {dropped} older tool result(s) to fit the window*")
    return head + tail


def _ollama_salvage_answer(p: dict, messages: list, send_sse, note: str = "",
                           num_ctx: int = OLLAMA_DEFAULT_CTX, think_cap: bool = False) -> tuple:
    """One final completion with NO tools offered, to turn a round-limit
    dead-end into an actual answer.

    Hitting the tool-round ceiling used to end the turn with an apology and
    nothing else, discarding everything the model had already gathered. This
    spends one more completion turning that material into prose instead.
    Returns (text, in_tokens, out_tokens).

    NOTE: omitting the `tools` key does NOT stop a model emitting a tool call:
    a model-scoped parser fires on every response regardless of the request,
    and in prompt mode the schemas are in the system prompt anyway. So tool-call
    markup is filtered out of the stream here rather than assumed absent.
    """
    convo = list(messages) + [{
        "role": "user",
        "content": note or ("You have used your entire tool budget for this turn and no further "
                    "tool calls are possible. Answer the Captain NOW in plain prose using "
                    "only what you already gathered above. State what you found, and state "
                    "plainly what you could not determine and why. Do not promise further "
                    "action and do not ask to run another tool."),
    }]
    payload = {
        "model":    p["model"],
        "stream":   True,
        "messages": convo,
        "options":  {"num_ctx": num_ctx, "num_predict": min(1024, _ollama_gen_reserve(num_ctx))},
    }
    if think_cap:
        payload["think"] = OLLAMA_THINKING
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(p.get("url") or OLLAMA_CHAT_URL, data=body,
                                 headers={"Content-Type": "application/json"})
    text, tin, tout = "", 0, 0
    _streamed, _pending, _tripped = "", "", False
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            for raw_line in resp:
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if ev.get("error"):
                    log.warning(f"[OLLAMA] salvage stream error: {ev['error']}")
                    break
                chunk = (ev.get("message", {}) or {}).get("content", "") or ""
                if chunk:
                    text += chunk
                    if not _tripped:
                        _pending += chunk
                        _emit, _pending, _tripped = _stream_guard_split(_pending)
                        if _emit:
                            _streamed += _emit
                            send_sse("token", _emit)
                if ev.get("done"):
                    tin  = int(ev.get("prompt_eval_count", 0))
                    tout = int(ev.get("eval_count", 0))
                    break
    except Exception as e:
        log.warning(f"[OLLAMA] salvage answer failed: {e}")
    # This is the last word of the turn, so it must be prose. Drop any tool-call
    # markup the model produced anyway, and flush the rest of the prose.
    _, cleaned = _parse_tool_calls_lenient(text, {t["name"] for t in TOOLS})
    _tail = _flush_tail(cleaned, _streamed)
    if _tail:
        send_sse("token", _tail)
    return cleaned.strip(), tin, tout


def ask_ollama_stream(message: str, project_path: str, send_sse) -> None:
    """
    Ollama runner with agentic tool-calling, sized for small local models.
    Loops up to OLLAMA_MAX_LOOPS times executing any tools the model calls, then
    streams the final text response back.

    Works with stock models (qwen2.5-coder, llama3.1+, mistral, qwen3, and
    models with no tool support at all, which run in prompt-tools mode) on a
    running Ollama daemon at localhost:11434. See the local-model hardening
    notes above for how the soul, tool list, context window and loop guards are
    kept inside what a small model can hold.
    """
    global _session_turns
    # Read from the active provider so "ollama" (7B coder) and "ollama-small"
    # (3B chat) both route through this runner with the right model. Honors
    # the thread-local override so voice requests can pin "ollama-small" without
    # affecting a concurrent chat request.
    p = PROVIDERS.get(_current_provider_id(), PROVIDERS["ollama"])
    _chat_url = p.get("url") or OLLAMA_CHAT_URL
    ollama_tools = _tools_for_ollama(core_only=True)
    _ro = _turn_read_only()
    if _ro:
        ollama_tools = [t for t in ollama_tools if t["function"]["name"] in _READ_ONLY_TOOLS]

    # Context window: read from the model and capped for this machine. The soul
    # and tool schemas must leave room for the conversation inside it; when they
    # cannot, the soul shrinks (identity plus working rules) and, as a last
    # resort, so does the tool list. Voice mode keeps its own tiny soul.
    _num_ctx, _ctx_why = _ollama_num_ctx(p["model"], _chat_url)
    _prompt_tools = _ollama_uses_prompt_tools(p["model"], _chat_url)
    _think_cap    = _ollama_has_thinking(p["model"], _chat_url)
    soul, ollama_tools, _soul_level, _tools_trimmed = _ollama_fit_instructions(
        _num_ctx, ollama_tools, voice=VOICE_CONVERSATION_MODE)
    if _soul_level or _tools_trimmed:
        log.warning(f"[OLLAMA] {_num_ctx}-token window is tight for {p['model']}: using soul "
                    f"level {_soul_level}" + (f" and only {len(ollama_tools)} tools" if _tools_trimmed else ""))
        send_sse('thinking', "*This model's context window is small, so instructions are trimmed. "
                             "Set DATA_OLLAMA_NUM_CTX higher or pick a model with a larger window "
                             "for fuller answers.*")
    prompt  = _build_history_prompt(message, project_path)
    _schemas = {t["name"]: t.get("input_schema", {}) for t in TOOLS}
    _tools_json_len = len(json.dumps(ollama_tools))

    # A model with no 'tools' capability has no tool-call parser attached and
    # would reject a `tools` key. For those the schemas go into the system
    # prompt and the calls are read back out of plain text.
    if _prompt_tools:
        soul = soul + _tool_spec_prompt(ollama_tools)
        # The schemas now live in the system prompt, so they are already counted
        # by the soul. Zero here keeps the budget math from charging them twice.
        _tools_json_len = 0
    prompt = _ollama_fit_prompt(prompt, _ollama_est_tokens([{"content": soul}], _tools_json_len), _num_ctx)

    _mode_label = "prompt-tools" if _prompt_tools else "native-tools"
    send_sse('thinking', f"*Ollama Mode - {p['model']} ({len(ollama_tools)} tools, {_mode_label})*")
    log.info(f"[OLLAMA] starting model={p['model']} tools={len(ollama_tools)} mode={_mode_label} "
             f"num_ctx={_num_ctx} ({_ctx_why}) soul_level={_soul_level} prompt_len={len(prompt)}")

    valid_tool_names = {t["name"] for t in TOOLS}
    if _ro:
        valid_tool_names &= _READ_ONLY_TOOLS

    messages = [
        {"role": "system", "content": soul},
        {"role": "user",   "content": prompt},
    ]

    final_text   = ""
    in_tokens    = 0
    out_tokens   = 0
    fatal_error  = ""

    # Anti-spiral state. A small local model that gets a failing tool result does
    # not conclude "the tool is broken": it rewords the same call and tries
    # again until the round budget is gone. Worse, _ollama_prune() deletes the
    # oldest tool results to protect the context window, which ERASES the
    # model's own record of what it already tried. These guards live in Python
    # state, so pruning cannot erase them.
    _seen_calls   = {}   # (tool, canonical args) -> one-line digest of the result
    _fail_streak  = 0    # consecutive failed or empty tool results
    _call_log     = []   # every call attempted this turn, for the wrap-up notice
    _max_tool_chars = _ollama_max_tool_chars(_num_ctx)
    # Ollama's tool-call parser reads calls as strict XML and turns ANY malformed
    # tag into an HTTP 500 that kills the whole turn. That is a sampling
    # artifact, not a real failure, so the same prompt usually succeeds on a
    # re-roll. Retry a parse-level fault instead of aborting.
    _parse_retries = 4
    _reroll_jitter = 0      # >0 after a parse fault; forces a different sample path
    _parse_dead    = ""     # set when re-rolls are exhausted; triggers a prose salvage
    _reroll        = False  # per-round flag set by the in-stream error path
    _fallbacks     = {"tools": False, "think": False}   # one-shot capability fallbacks

    def _is_failure(text: str) -> bool:
        """Heuristic: did this tool result carry no usable information?"""
        t = (text or "").strip()
        if not t:
            return True
        head = t[:120].lower()
        return any(head.startswith(pre) or pre in head for pre in (
            "tool failure", "tool error", "error:", "no results found",
            "file not found", "is not recognized", "invalid argument",
            "access is denied", "permission denied", "traceback",
            "unknown tool",   # a hallucinated tool name reached the dispatcher
        ))

    for loop in range(OLLAMA_MAX_LOOPS):
        # Keep the payload inside num_ctx. Without this, a big tool result pushes
        # the prompt past the window and Ollama truncates it from the front.
        messages = _ollama_prune(messages, _tools_json_len, send_sse, _num_ctx)
        if _ollama_est_tokens(messages, _tools_json_len) > _ollama_budget(_num_ctx):
            fatal_error = (f"The request and instructions do not fit this model's {_num_ctx}-token "
                           "context window. Work is incomplete. Shorten the request, or set "
                           "DATA_OLLAMA_NUM_CTX higher if the model and machine can hold more.")
            break
        _opts = {"num_ctx": _num_ctx, "num_predict": _ollama_gen_reserve(_num_ctx)}
        if _reroll_jitter:
            # A bare re-roll is not enough: at low temperature a small model walks
            # almost the identical token path on a repeat request and reproduces
            # the SAME malformed tag. Force a genuinely different sample.
            _opts["seed"]        = int(time.time_ns() % 2147483647)
            _opts["temperature"] = round(min(0.6 + 0.15 * _reroll_jitter, 1.0), 2)
            _opts["top_k"]       = 40
        if VOICE_CONVERSATION_MODE:
            # Hard token cap in voice mode: keeps TTS synthesis time bounded.
            # About 200 tokens is four spoken sentences; matches the prompt directive.
            _opts["num_predict"] = 200
        _payload = {
            "model":    p["model"],
            "stream":   True,
            "messages": messages,
            "options":  _opts,
        }
        if not _prompt_tools:
            _payload["tools"] = ollama_tools
        # Reasoning models stream a chain of thought and leave content empty
        # until the end, so thinking is switched off where the model supports
        # the switch. Other models reject the key, so it is sent only then.
        if _think_cap:
            _payload["think"] = OLLAMA_THINKING
        body = json.dumps(_payload).encode("utf-8")
        req = urllib.request.Request(_chat_url, data=body, headers={"Content-Type": "application/json"})

        assistant_text = ""
        tool_calls     = []
        _reroll        = False
        thinking_buf   = ""
        received_done  = False
        done_reason    = ""
        round_in       = 0
        round_out      = 0
        # Prompt-mode stream guard: what we actually put on screen, what is held
        # back pending a possible tag, and whether markup has started.
        _streamed      = ""
        _pending       = ""
        _tripped       = False

        try:
            with urllib.request.urlopen(req, timeout=600) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="ignore").strip()
                    if not line:
                        continue
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        fatal_error = "Ollama returned an invalid stream chunk. Work is incomplete."
                        break

                    # Ollama can send HTTP 200 followed by an NDJSON error.
                    # Never execute buffered calls from an unsuccessful response.
                    if ev.get("error"):
                        _err = str(ev["error"])
                        # The XML tool-call parse fault lands HERE rather than as
                        # an HTTP 500 whenever the first chunk already flushed, so
                        # this path needs the same re-roll the HTTPError path has.
                        if _is_xml_parse_fault(_err):
                            if _parse_retries > 0:
                                _reroll = True
                            else:
                                _parse_dead = _err
                        else:
                            fatal_error = f"Ollama stopped: {_err}. Work is incomplete."
                        break

                    msg = ev.get("message", {}) or {}
                    # Reasoning models put chain-of-thought HERE, not in content.
                    # Surface it on the thinking channel so a thinking-enabled
                    # model can never look like a silent hang.
                    think_chunk = msg.get("thinking", "") or ""
                    if think_chunk:
                        thinking_buf += think_chunk
                        if len(thinking_buf) >= 160:
                            send_sse("reasoning", thinking_buf)   # full text, unclipped
                            thinking_buf = ""

                    chunk = msg.get("content", "") or ""
                    if chunk:
                        assistant_text += chunk
                        if not _prompt_tools:
                            # Native mode: tool calls arrive in message.tool_calls, never in
                            # content, so content is always safe to show. Stream it optimistically:
                            # if tool calls follow, this was the model's reasoning before deciding
                            # to use a tool, which is fine to show.
                            send_sse('token', chunk)
                        elif not _tripped:
                            # Prompt mode: the tool call IS the content. Emit only what cannot
                            # turn out to be markup.
                            _pending += chunk
                            _emit, _pending, _tripped = _stream_guard_split(_pending)
                            if _emit:
                                _streamed += _emit
                                send_sse('token', _emit)

                    # Calls can arrive in separate chunks. Preserve every call.
                    if msg.get("tool_calls"):
                        tool_calls.extend(msg["tool_calls"])

                    if ev.get("done"):
                        received_done = True
                        done_reason = ev.get("done_reason", "")
                        # Final chunk also carries usage numbers
                        round_in  = int(ev.get("prompt_eval_count", 0))
                        round_out = int(ev.get("eval_count", 0))
                        in_tokens  += round_in
                        out_tokens += round_out
                        break
        except urllib.error.HTTPError as e:
            try:
                detail = json.loads(e.read().decode("utf-8")).get("error", str(e))
            except Exception:
                detail = str(e)
            _dl = str(detail).lower()
            # Capability fallbacks, once each. They matter when the capability
            # probe failed (so a guess was sent) or a model advertises one
            # thing and accepts another.
            if e.code == 400 and "support" in _dl and "tools" in _dl and not _prompt_tools \
                    and not _fallbacks["tools"]:
                _fallbacks["tools"] = True
                _prompt_tools = True
                messages[0]["content"] = messages[0]["content"] + _tool_spec_prompt(ollama_tools)
                _tools_json_len = 0
                log.warning(f"[OLLAMA] {p['model']} rejected the tools key ({detail}); "
                            "switching to prompt-tools mode")
                continue
            if e.code == 400 and "support" in _dl and "think" in _dl and _think_cap \
                    and not _fallbacks["think"]:
                _fallbacks["think"] = True
                _think_cap = False
                log.warning(f"[OLLAMA] {p['model']} rejected the think key ({detail}); retrying without it")
                continue
            _is_parse_fault = e.code == 500 and _is_xml_parse_fault(detail)
            if _is_parse_fault and _parse_retries > 0:
                _parse_retries -= 1
                _reroll_jitter += 1
                log.warning(f"[OLLAMA] tool-call parse fault ({detail}); "
                            f"re-rolling with a fresh seed, {_parse_retries} retries left")
                send_sse("thinking", "*Malformed tool call from the model. Re-rolling.*")
                continue
            if _is_parse_fault:
                _parse_dead = detail
                break
            fatal_error = f"Ollama HTTP {e.code}: {detail}. Work is incomplete."
            break
        except urllib.error.URLError as e:
            fatal_error = f"Ollama unreachable at {_chat_url} ({e}). Is the daemon running? Work is incomplete."
            break
        except Exception as e:
            log.exception(f"[OLLAMA] stream error: {e}")
            fatal_error = f"Ollama error: {e}. Work is incomplete."
            break

        if thinking_buf.strip():
            send_sse("reasoning", thinking_buf)   # the tail under the batch size
            thinking_buf = ""
        log.info(f"[OLLAMA] round={loop+1} done={received_done} reason={done_reason!r} "
                 f"in={round_in} out={round_out} tools={len(tool_calls)} text_len={len(assistant_text)}")
        if _reroll:
            _parse_retries -= 1
            _reroll_jitter += 1
            log.warning(f"[OLLAMA] in-stream tool-call parse fault; re-rolling with a "
                        f"fresh seed, {_parse_retries} retries left")
            send_sse("thinking", "*Malformed tool call from the model. Re-rolling.*")
            continue
        if _parse_dead:
            break
        if fatal_error:
            break
        if not received_done:
            fatal_error = ("Ollama's stream ended without a completion marker. Work is incomplete. "
                           "Tool calls from this interrupted response were not executed.")
            break
        if done_reason == "length":
            fatal_error = (f"Ollama reached its {_opts['num_predict']}-token limit. Work is incomplete. "
                           "Tool calls from this truncated response were not executed.")
            break

        if _prompt_tools:
            # Prompt mode: every tool call lives in the text, so this is the
            # primary parse rather than a fallback. It accepts the malformed
            # shapes that would otherwise abort the turn inside Ollama's parser.
            tool_calls, cleaned = _parse_tool_calls_lenient(
                assistant_text, valid_tool_names, _schemas)
            if tool_calls:
                log.info(f"[OLLAMA] parsed {len(tool_calls)} tool call(s) from text "
                         f"(prompt mode): {[c['function']['name'] for c in tool_calls]}")
            assistant_text = cleaned
            # Flush whatever the stream guard withheld once we know it was prose
            # and not markup. The guard only ever holds back text starting at a
            # tag, so the visible prefix is still an exact prefix of `cleaned`.
            _tail = _flush_tail(cleaned, _streamed)
            if _tail:
                send_sse('token', _tail)
        elif not tool_calls and assistant_text:
            # Native mode fallback: some models emit tool-call-shaped JSON in text
            # content instead of the structured tool_calls field. Scan for it.
            fallback_calls, cleaned = _extract_tool_calls_from_text(assistant_text, valid_tool_names)
            if fallback_calls:
                log.info(f"[OLLAMA] extracted {len(fallback_calls)} tool call(s) from text fallback")
                tool_calls     = fallback_calls
                assistant_text = cleaned

        # No tool calls? That's the final answer.
        if not tool_calls:
            final_text = assistant_text
            break

        # Model wants to use tools: append its message and execute each call
        if _prompt_tools:
            # A parser-free model has no 'tools' capability, and Ollama's renderer
            # silently DROPS a structured tool_calls field on such a model (the
            # model then simply re-issues the same call). Write the calls back as
            # canonical text so the model keeps its own record of what it already
            # did: that is what stops it looping.
            _call_text = _render_tool_calls_as_text(tool_calls)
            messages.append({
                "role":    "assistant",
                "content": (assistant_text + "\n" + _call_text).strip() if assistant_text
                           else _call_text,
            })
        else:
            messages.append({
                "role":       "assistant",
                "content":    assistant_text,
                "tool_calls": tool_calls,
            })

        for tc in tool_calls:
            fn       = tc.get("function", {}) or {}
            tool_name = fn.get("name", "")
            tool_args = fn.get("arguments", {})
            if isinstance(tool_args, str):
                try:
                    tool_args = json.loads(tool_args)
                except Exception:
                    tool_args = {}
            if not isinstance(tool_args, dict):
                tool_args = {}

            # Surface the tool call in the thought stream
            label  = _TOOL_LABELS.get(tool_name, tool_name.replace("_", " ").title())
            raw_d  = (tool_args.get("query") or tool_args.get("url") or tool_args.get("path") or
                      tool_args.get("command") or tool_args.get("note") or "")
            if tool_name == "web_search" and raw_d:
                detail = f'"{raw_d[:55]}"' if len(raw_d) > 55 else f'"{raw_d}"'
            elif tool_name in ("read_file", "write_file") and raw_d:
                detail = Path(raw_d).name
            elif raw_d:
                detail = (raw_d[:55] + "...") if len(raw_d) > 55 else raw_d
            else:
                detail = ""
            send_sse('thinking', f"{label}{' ' + detail if detail else ''}")

            # Guard 1: identical call already made this turn. Do not spend a
            # round re-running a call whose answer we already have. It survives
            # context pruning because _seen_calls is Python state, not a message
            # the pruner can drop.
            try:
                _sig = (tool_name, json.dumps(tool_args, sort_keys=True, default=str))
            except Exception:
                _sig = (tool_name, str(tool_args))

            if _sig in _seen_calls:
                result = ("DUPLICATE CALL BLOCKED: you already ran this exact call earlier in "
                          "this same turn and got: " + _seen_calls[_sig] + " "
                          "Running it again cannot produce a different result. Either change "
                          "your approach, use a different tool, or answer the Captain now with "
                          "what you already know.")
                log.info(f"[OLLAMA] blocked duplicate call {tool_name} {_sig[1][:80]}")
                send_sse('thinking', "  → duplicate call blocked")
            else:
                _note_tool_use(tool_name)
                if _ro and tool_name not in _READ_ONLY_TOOLS:
                    result = ("Blocked: this turn is read-only. Say that the request needs the "
                              "strongest model and stop.")
                else:
                    try:
                        if tool_name == "recall_memory":
                            # Matching sections only: the whole file swamps a small model.
                            result = tool_recall_memory(str(tool_args.get("query") or ""),
                                                        compact=True)
                        else:
                            result = execute_tool(tool_name, tool_args)
                    except Exception as e:
                        result = f"Tool error: {e}"
                    _digest = str(result).replace(chr(10), " ").strip()[:160]
                    _seen_calls[_sig] = _digest + ("..." if len(str(result)) > 160 else "")

                preview = str(result).replace('\n', ' ').strip()[:90]
                if preview:
                    send_sse('thinking', f"  → {preview}")

            _call_log.append(f"{tool_name}({_sig[1][:70]})")

            # Guard 2: consecutive failures.
            if _is_failure(str(result)):
                _fail_streak += 1
            else:
                _fail_streak = 0

            result_str = str(result)
            if len(result_str) > _max_tool_chars:
                _cut  = len(result_str) - _max_tool_chars
                _note = "[... {} characters truncated to protect the {}-token context window ...]".format(
                    _cut, _num_ctx)
                result_str = result_str[:_max_tool_chars] + chr(10) + chr(10) + _note
                log.info("[OLLAMA] capped {} result: {} chars dropped".format(tool_name, _cut))

            # Guard 3: make the remaining budget visible. The model cannot see
            # the round counter, so it never knows it is about to be cut off and
            # never decides to wrap up on its own.
            _remaining = OLLAMA_MAX_LOOPS - (loop + 1)
            _nudges = []
            if _fail_streak >= 3:
                _nudges.append(
                    "SYSTEM: {} tool calls in a row returned nothing usable. Stop trying "
                    "variations of the same approach. Either try a genuinely different tool "
                    "or tell the Captain plainly what failed.".format(_fail_streak))
            if _remaining <= 1:
                _nudges.append(
                    "SYSTEM: this is your LAST tool round. Write your final answer to the "
                    "Captain NOW, using what you have. Do not call another tool.")
            elif _remaining <= 3:
                _nudges.append(
                    "SYSTEM: only {} tool rounds remain this turn. Start wrapping up and "
                    "answer the Captain.".format(_remaining))
            if _nudges:
                result_str = result_str + chr(10) + chr(10) + (chr(10).join(_nudges))

            messages.append({
                "role":      "tool",
                "tool_name": tool_name,
                "content":   result_str,
            })

        # ...and loop back for the next response
    else:
        # Round budget exhausted. Do NOT just apologize: everything gathered so
        # far is still in `messages`, so spend one tool-free completion turning it
        # into an answer. Only if that also fails do we report a bare stop.
        log.warning(f"[OLLAMA] tool round limit reached after {OLLAMA_MAX_LOOPS} rounds; "
                    f"calls this turn: {_call_log[-8:]}")
        send_sse('thinking', "*Tool budget spent. Composing an answer from what was gathered*")
        messages = _ollama_prune(messages, _tools_json_len, send_sse, _num_ctx)
        send_sse('token', "\n\n")
        _salv, _sin, _sout = _ollama_salvage_answer(p, messages, send_sse,
                                                    num_ctx=_num_ctx, think_cap=_think_cap)
        in_tokens  += _sin
        out_tokens += _sout
        if _salv:
            _tail = (f"\n\n(Answered from {OLLAMA_MAX_LOOPS} tool rounds of gathering; "
                     "the tool budget for this turn is spent.)")
            send_sse('token', _tail)
            final_text = (_salv + _tail).strip()
        else:
            limit_notice = (f"Stopped at the tool round limit ({OLLAMA_MAX_LOOPS} rounds) and "
                            "could not compose a summary. Work is incomplete. Last calls: "
                            + "; ".join(_call_log[-5:]))
            send_sse('token', limit_notice)
            final_text = (assistant_text + "\n\n" + limit_notice).strip()

    if _parse_dead and not fatal_error:
        # Re-rolls exhausted. Everything gathered so far is still in `messages`, so
        # spend one tool-free completion on it instead of ending the turn with
        # nothing. The tools key is omitted, so the model cannot be handed a call
        # for the parser to choke on.
        log.warning(f"[OLLAMA] parse fault survived every re-roll: {_parse_dead}")
        send_sse('thinking', "*Tool-call parser kept rejecting the model. Answering without tools.*")
        send_sse('token', "\n\n")
        _psalv, _pin, _pout = _ollama_salvage_answer(
            p, _ollama_prune(messages, _tools_json_len, send_sse, _num_ctx), send_sse,
            note=("A tool-call formatting fault is blocking every tool call this turn, so no "
                  "further tool can run. Answer the Captain NOW in plain prose using only what "
                  "is already above. If you cannot answer without a tool, say so plainly in one "
                  "line. Do not promise further action."),
            num_ctx=_num_ctx, think_cap=_think_cap)
        in_tokens  += _pin
        out_tokens += _pout
        if _psalv:
            _ptail = ("\n\n" "(Tool calls were unavailable this turn: the local model's "
                      "tool-call formatting kept failing to parse.)")
            send_sse('token', _ptail)
            final_text = (_psalv + _ptail).strip()
        else:
            fatal_error = (f"Ollama could not parse the model's tool call after repeated "
                           f"attempts ({_parse_dead}). Work is incomplete.")

    if fatal_error:
        log.warning(f"[OLLAMA] stopped: {fatal_error}")
        send_sse('token', "\n\n" + fatal_error)
        final_text = fatal_error
    elif not final_text:
        final_text = ("Ollama finished without an answer or a tool call. Work is incomplete; "
                      "no completion was confirmed.")
        log.warning(f"[OLLAMA] empty response - est_prompt_tokens={_ollama_est_tokens(messages, _tools_json_len)} "
                    f"budget={_ollama_budget(_num_ctx)} loops={loop+1}")
        send_sse('token', final_text)

    # Persist a clean turn pair (skip on fatal errors)
    if not fatal_error and final_text:
        conversation_history.append({"role": "user",      "content": message})
        conversation_history.append({"role": "assistant", "content": final_text.strip()})
        if len(conversation_history) > MAX_HISTORY:
            del conversation_history[:-MAX_HISTORY]
        _save_history(conversation_history)
        _session_turns += 1

    log.info(f"[OLLAMA] done loops={loop+1} final_len={len(final_text)} in={in_tokens} out={out_tokens}")
    _log_usage({**_empty_usage_meta(_current_provider_id()),
                "input_tokens": int(in_tokens or 0), "output_tokens": int(out_tokens or 0)}, message)
    send_sse('meta', json.dumps({'input_tokens': in_tokens, 'output_tokens': out_tokens}))
    send_sse('done', '')


# ── OpenRouter free backup (router 1.4.0) ───────────────────────────────────
# One OpenAI-style endpoint, openrouter/free, that picks a random free model
# able to call tools. Auto uses it after Gemini's free tier and before the
# local model. Always read-only, on every turn and on a manual pick too:
# whatever it reads leaves this machine for a free endpoint that may log or
# train on it, and the model behind the router changes between requests.
# Request body, stream parser and error rules live in openrouter_free.py.
OPENROUTER_MAX_ROUNDS = 6        # each round is one request out of 50 a day
OPENROUTER_MAX_TOOL_CHARS = 12000
OPENROUTER_TIMEOUT = 120
OPENROUTER_TOOLS = ("web_search", "web_extract", "read_file", "list_directory",
                    "search_history", "recall_memory", "load_skill")
# A setup problem (refused key, privacy settings, negative balance, no
# network) or a short capacity problem seen on a recent turn: Auto stops
# offering OpenRouter until the hold runs out or the key changes.
_OR_HOLD = {"until": 0.0, "why": "", "key": ""}
_OR_HOLD_SECS = 30 * 60
_OR_LIMIT_LABEL = {
    "daily": "free daily limit", "minute": "free per-minute limit", "rate": "free per-minute limit",
    "upstream": "free-model capacity limit", "unavailable": "free-model capacity limit",
    "privacy": "privacy-setting block", "auth": "API key problem", "nokey": "API key problem",
    "credits": "account balance block", "other": "request error",
}
# Only OpenRouter's own request allowances are usage limits. Anything else
# hands the turn on without marking a limit window.
_OR_LIMIT_KINDS = frozenset({"daily", "minute", "rate"})
# Busy or unavailable free models: Auto skips OpenRouter briefly instead.
_OR_SHORT_HOLDS = {"upstream": 2 * 60, "unavailable": 5 * 60}
# The runner's own wait before a retry. Tests replace this one name; patching
# time.sleep itself would make the bridge's background loops spin.
_or_sleep = time.sleep
# Files never read on this provider's behalf: anything that looks like it
# holds a key, token, password, login or wallet.
_OR_SECRET_NAME_RE = re.compile(
    r"^\.env(\..*)?$|^\.(netrc|npmrc|pypirc|git-credentials|pgpass)$|^auth\.json$"
    r"|^id_(rsa|dsa|ecdsa|ed25519)|\.(pem|key|pfx|p12|kdbx|jks|keystore|ppk|gpg)$"
    r"|secret|token|credential|password|passwd|cookie|api[_-]?key|private[_-]?key"
    r"|keypair|wallet|mnemonic|seed[_-]?phrase",
    re.I)
_OR_SECRET_DIRS = ("/.ssh/", "/.aws/", "/.gnupg/", "/.azure/", "/.kube/", "/.docker/",
                   "/.config/gcloud/", "/secrets/")
_OR_SECRET_MSG = ("that file looks like it holds keys, tokens or passwords, so it is never sent "
                  "to a free model")
_OR_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,80}$")
# Credential-shaped text, scrubbed from everything this provider is sent
# (prompts and tool results), so a key pasted into a chat or sitting in a
# readable file never reaches a free endpoint.
_OR_REDACT_RES = tuple(re.compile(p, f) for p, f in (
    (r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
    (r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{10,}", 0),
    (r"\bsk-[A-Za-z0-9_\-]{16,}", 0),
    (r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|\bgithub_pat_[A-Za-z0-9_]{20,}", 0),
    (r"\bxox[abposr]-[A-Za-z0-9-]{10,}", 0),
    (r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b", 0),
    (r"\bAIza[0-9A-Za-z_\-]{35}", 0),
    (r"\bre_[A-Za-z0-9_]{20,}", 0),
    (r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}", 0),
    (r"\bbearer\s+[A-Za-z0-9._\-~+/]{20,}=*", re.I),
    (r"\b0x[0-9a-fA-F]{64}\b", 0),
    (r"\b[1-9A-HJ-NP-Za-km-z]{80,90}\b", 0),
    (r"\[\s*(?:\d{1,3}\s*,\s*){63}\d{1,3}\s*\]", 0),
    (r"\bwhsec_[A-Za-z0-9+/=]{16,}", 0),                    # Stripe webhook secret
    # Telegram bot token, bare or inside an API link (".../bot<id>:<token>/"),
    # where no word boundary sits between "bot" and the id.
    (r"(?<![0-9])\d{6,12}:[A-Za-z0-9_\-]{30,}", 0),
    # fal.ai key: a UUID, a colon, then 32 hex characters. The hex half has no
    # upper case, so the long-token rule below never catches it on its own.
    (r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}:[0-9a-f]{32}\b", 0),
    (r"\bfal_sk_[A-Za-z0-9]{16,}(?::[A-Za-z0-9]{16,})?", 0),  # fal.ai key, newer fal_sk_ form
    (r"\bcf[a-z]{2,3}_[A-Za-z0-9]{30,}", 0),                # Cloudflare API token (cfut_ ...)
    (r"\bapify_api_[A-Za-z0-9]{20,}", 0),                   # Apify API token
    (r"\b[0-9a-f]{32}\.[A-Za-z0-9_\-]{16,}", 0),            # Ollama-style key
    (r"\b(?:EAA[A-Za-z0-9]{30,}|IG[A-Za-z0-9]{2}[A-Za-z0-9_\-]{40,})", 0),  # Meta / Instagram
))
# Applied to text from this machine (files, memory, history, prompts) but not
# to public web pages, where long ids in links are normal and not ours.
_OR_LOCAL_REDACT_RES = tuple(re.compile(p, f) for p, f in (
    (r"\b[0-9a-fA-F]{64}\b", 0),                            # raw 32-byte hex key
))
# Long token candidates. One is hidden only when a single stretch between
# '-' or '_' is 24+ characters and mixes upper case, lower case and digits:
# that is how OAuth and access tokens of any brand look, while long file
# names and slugs ('Reel-Script-2026-11-30-Final') break into short words.
_OR_LONG_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_\-])[A-Za-z0-9_\-]{32,}(?![A-Za-z0-9_\-])")
# Public ids that look like tokens but grant nothing: Vercel deployment,
# project and team ids, YouTube playlist ids.
_OR_PUBLIC_ID_RE = re.compile(r"^(?:dpl|prj|team)_[A-Za-z0-9]+$|^PL[A-Za-z0-9_\-]{32}$")


def _or_hide_token(m) -> str:
    if _OR_PUBLIC_ID_RE.match(m.group(0)):
        return m.group(0)
    seg = max(re.split(r"[-_]", m.group(0)), key=len)
    if (len(seg) >= 24 and re.search(r"[A-Z]", seg) and re.search(r"[a-z]", seg)
            and re.search(r"[0-9]", seg)):
        return "[REDACTED]"
    return m.group(0)
_OR_ASSIGN_RE = re.compile(
    r"([\"']?[\w.\-]{0,40}(?:api[_\-]?key|secret|token|passw(?:or)?d|pwd|private[_\-]?key"
    r"|access[_\-]?key|[_\-]key)[\w.\-]{0,20}[\"']?\s*[:=]\s*[\"']?)([^\s\"',}]{8,})", re.I)
# A key written in a sentence, with no ':' or '=' ("threads app secret is
# 5f3a...", "fal key 1b2c..."). The value must be 16+ characters with both a
# digit and a letter, so ordinary words after "key" or "token" stay.
_OR_SAID_RE = re.compile(
    r"(\b(?:api[ _\-]?key|secret|token|passw(?:or)?d|pwd|private[ _\-]?key|access[ _\-]?key|key)s?"
    r"[ \t]+(?:(?:is|was)[ \t]+)?[\"'`]?)"
    r"(?=[A-Za-z0-9_\-.:+=]*[0-9])(?=[A-Za-z0-9_\-.:+=]*[A-Za-z])([A-Za-z0-9_\-.:+=]{16,})", re.I)
# A password inside a link: scheme://user:PASSWORD@host
_OR_URL_PASS_RE = re.compile(r"(\b[A-Za-z][A-Za-z0-9+.\-]*://[^\s:/@]+:)[^\s@/]+(?=@)")
# An app password written in spaced groups (Gmail: four groups of four).
_OR_APP_PASS_RE = re.compile(
    r"(\b(?:app[ _\-]?)?(?:passw(?:or)?d|pwd|passcode)\b[^\n]{0,24}?)"
    r"\b[A-Za-z]{4}[ \-][A-Za-z]{4}[ \-][A-Za-z]{4}[ \-][A-Za-z]{4}\b", re.I)
# Wallet recovery phrases: 12 or more BIP39 words in a row, with only spaces,
# numbering or light punctuation between them. The list ships beside this file.
_OR_SEED_MIN_WORDS = 12
_OR_SEED_GAP_RE = re.compile(r"[\s,.;:|()\-\"'\d]{1,12}")
_OR_BIP39: set = set()


def _or_bip39() -> set:
    if not _OR_BIP39:
        try:
            words = (Path(__file__).parent / "bip39_english.txt").read_text(encoding="utf-8").split()
            _OR_BIP39.update(w.strip().lower() for w in words if w.strip())
        except Exception as e:
            log.warning(f"[OPENROUTER] BIP39 word list missing, seed phrases rely on the other rules: {e}")
    return _OR_BIP39


def _or_redact_seed(text: str) -> str:
    """Replace any run of 12+ BIP39 words (a wallet recovery phrase)."""
    words = _or_bip39()
    if not words:
        return text
    spans, run = [], []
    for m in re.finditer(r"[A-Za-z]+", text):
        w = m.group(0).lower()
        if w in words and (not run or _OR_SEED_GAP_RE.fullmatch(text[run[-1].end():m.start()])):
            run.append(m)
            continue
        if len(run) >= _OR_SEED_MIN_WORDS:
            spans.append((run[0].start(), run[-1].end()))
        run = [m] if w in words else []
    if len(run) >= _OR_SEED_MIN_WORDS:
        spans.append((run[0].start(), run[-1].end()))
    for s, e in reversed(spans):
        text = text[:s] + "[REDACTED]" + text[e:]
    return text


def _or_redact(text, local: bool = True) -> str:
    """Hide credential-shaped strings. Names stay, values become [REDACTED].
    local=False is for public web pages: the brand-specific key shapes still
    apply, but not the broad rules for long tokens and recovery phrases."""
    text = "" if text is None else str(text)
    for rx in _OR_REDACT_RES:
        text = rx.sub("[REDACTED]", text)
    text = _OR_URL_PASS_RE.sub(lambda m: m.group(1) + "[REDACTED]", text)
    text = _OR_APP_PASS_RE.sub(lambda m: m.group(1) + "[REDACTED]", text)
    if local:
        for rx in _OR_LOCAL_REDACT_RES:
            text = rx.sub("[REDACTED]", text)
        text = _OR_LONG_TOKEN_RE.sub(_or_hide_token, text)
        text = _or_redact_seed(text)
    text = _OR_SAID_RE.sub(lambda m: m.group(1) + "[REDACTED]", text)
    return _OR_ASSIGN_RE.sub(lambda m: m.group(1) + "[REDACTED]", text)


def _or_within(path, root) -> bool:
    p = os.path.normcase(str(path)).rstrip("\\/")
    r = os.path.normcase(str(root)).rstrip("\\/")
    return p == r or p.startswith(r + os.sep)


def _or_resolved(p):
    try:
        return Path(p).expanduser().resolve()
    except Exception:
        return None


def _or_denied_roots() -> list:
    """Folders never read for this provider, even inside an allowed one. The
    users folder holds every pane's chat history and each profile's private
    files; the memory file inside it is allowed by exact path instead."""
    home = Path.home()
    roots = [HERMES_DIR, USERS_DIR, home / "AppData", home / ".claude", home / ".codex",
             home / ".config", home / "Library"]
    roots += [Path(os.environ[v]) for v in ("APPDATA", "LOCALAPPDATA", "PROGRAMDATA")
              if os.environ.get(v)]
    return [r for r in (_or_resolved(x) for x in roots) if r is not None]


# Whole personal folders are never a project root for this provider: loose
# files in them hold real keys and wallet phrases (Worf, 2026-11-30).
_OR_BROAD_DIRS = ("Documents", "Desktop", "Downloads", "OneDrive", "OneDrive/Documents",
                  "OneDrive/Desktop", "Pictures", "Videos", "Music")
# A folder holding any of these is a browser profile (cookies, saved logins,
# history): Chromium-family and Firefox.
_OR_BROWSER_MARKERS = ("Local State", "Login Data", "Cookies", "Web Data",
                       "logins.json", "key4.db", "cookies.sqlite")


def _or_allowed_roots(project_path: str = "") -> list:
    """Only the active project. A project at the home folder, a drive root,
    anything above home, or a whole personal folder such as Documents or
    Desktop never counts: it would open loose key files too."""
    proj = project_path or _project_path
    if not proj:
        return []
    home = _or_resolved(Path.home()) or Path.home()
    r = _or_resolved(Path(proj))
    if r is None or r == Path(r.anchor) or _or_within(home, r):
        return []
    broad = {os.path.normcase(str(b)) for b in
             (_or_resolved(Path.home() / d) for d in _OR_BROAD_DIRS) if b is not None}
    if os.path.normcase(str(r)) in broad:
        return []
    return [r]


def _or_in_browser_profile(real: Path) -> bool:
    """True when the path is, or sits anywhere inside, a browser profile
    folder. Only called on local paths (network paths are refused first).
    The walk stops below the home folder: every Windows profile root has a
    legacy 'Cookies' junction, and allowed roots are always inside home."""
    home = os.path.normcase(str(_or_resolved(Path.home()) or Path.home()))
    try:
        if real.name in _OR_BROWSER_MARKERS:
            return True
        cur = real if real.is_dir() else real.parent
        while _or_within(cur, home) and os.path.normcase(str(cur)) != home:
            if any((cur / m).exists() for m in _OR_BROWSER_MARKERS):
                return True
            cur = cur.parent
        return False
    except OSError:
        return True


def _or_path_refusal(path: str, project_path: str = "") -> str:
    """'' when this provider may read the path, else why not. String checks
    run before anything touches the filesystem, so a network share is never
    contacted (contacting one would hand over this account's password hash)."""
    raw = str(path or "").strip().strip('"')
    if not raw:
        return "a path is required"
    norm = raw.replace("\\", "/")
    if norm.startswith("//") or norm.lower().startswith("file:"):
        return "network shares and device paths cannot be opened on this backup model"
    if ":" in (norm[2:] if re.match(r"^[A-Za-z]:", norm) else norm):
        return "that path form cannot be opened on this backup model"
    if _or_secret_path(raw):
        return _OR_SECRET_MSG
    real = _or_resolved(raw)
    if real is None:
        return "that path could not be checked, so it cannot be opened on this backup model"
    if _or_secret_path(str(real)):
        return _OR_SECRET_MSG
    exact = {os.path.normcase(str(r)) for r in (_or_resolved(COMPUTER_MEMORY_FILE), _or_resolved(LOG_FILE)) if r}
    if os.path.normcase(str(real)) in exact:
        return ""
    if any(_or_within(real, d) for d in _or_denied_roots()):
        return "app data and settings folders cannot be read on this backup model"
    root = next((r for r in _or_allowed_roots(project_path) if _or_within(real, r)), None)
    if root is None:
        return ("only the active project folder, the memory file and the bridge log can be read "
                "on this backup model")
    if any(part.startswith(".") and part not in (".", "..")
           for part in Path(os.path.relpath(real, root)).parts):
        return "hidden files and folders cannot be read on this backup model"
    if _or_in_browser_profile(real):
        return "browser profiles (cookies, saved logins, history) cannot be read on this backup model"
    return ""

_OPENROUTER_WORKING_RULES = """## Working rules for this backup model

You are a free backup model with a short tool budget: every tool round counts
against a small daily allowance, and a confidently wrong answer costs the
Captain far more than a short honest one.

1. NEVER invent a fact about this system. If the Captain asks how something
   works, where a file lives, or why something broke, read the file or log and
   quote it. If you have not read it this turn, say so plainly.
2. One tool call at a time, and read the result before the next. If a tool
   errors or returns nothing, do not reissue it with reworded arguments.
3. You have at most {rounds} tool rounds. Plan the shortest path; one or two
   searches or reads are usually enough.
4. Once you have the answer, stop calling tools and write it.
5. Your tools are read-only: web search, page reading, file reading, folder
   listing and memory search. There is no shell, no editing, no mail, no
   calendar and no desktop control. Only the active project folder, the
   memory file and the bridge log can be read; files that hold keys, tokens,
   passwords or browser logins are refused, anything that looks like a key is
   shown as [REDACTED], and pages on this computer or its network cannot be
   opened. A refusal is final: do not retry it with another path.
6. If web_search fails, or its results are about something other than the
   question, do not fill the gap from memory. Say search is not giving usable
   results, and label anything you add as unverified.
7. Call tools only through the tool mechanism. Never write tool-call markup in
   your reply.
""".format(rounds=OPENROUTER_MAX_ROUNDS - 1)


def _openrouter_hold() -> str:
    """Why Auto should not offer OpenRouter right now, or ''. A different key
    clears the hold at once, so fixing a refused key works immediately."""
    if time.time() >= _OR_HOLD["until"]:
        return ""
    if _OR_HOLD.get("key") and _OR_HOLD["key"] != _orf.mask_key(_openrouter_key()):
        return ""
    return _OR_HOLD["why"]


def _openrouter_set_hold(why: str, secs: float = _OR_HOLD_SECS) -> None:
    _OR_HOLD.update(until=time.time() + secs, why=why, key=_orf.mask_key(_openrouter_key()))


def _openrouter_runtime_block(status: str) -> str:
    model = PROVIDERS.get("openrouter", {}).get("model", _orf.FREE_ROUTER)
    return (
        f"## Runtime Configuration\n"
        f"You are a free model picked by OpenRouter's free router (`{model}`), answering as "
        f"a backup because the Captain's subscription models cannot take this turn. If the "
        f"Captain asks what model you are, say you are a free model chosen by OpenRouter's "
        f"free router, and that the exact model is named in this reply's activity log. You "
        f"are NOT Claude and NOT GPT. Auto mode picks the model for each turn, and this turn "
        f"it is you."
        f"{chr(10) * 2 + status if status else ''}\n\n"
        f"This turn is read-only. You can search the web, read pages, read files, list folders "
        f"and search past conversations. You cannot edit files, run commands, send anything, "
        f"or schedule tasks. If the request needs any of that, say in one line that it needs "
        f"Claude or ChatGPT once their limits reset, and stop.\n\n"
        f"Detail this prompt does not carry lives on disk. Read it rather than guessing:\n"
        f"- Full persistent memory: {COMPUTER_MEMORY_FILE}\n"
        f"- Bridge log: {LOG_FILE}"
    )


def _openrouter_working_rules() -> str:
    return _OPENROUTER_WORKING_RULES



# Retail has no hand-written local briefing, so the backup prompt carries the
# start of the memory file and points at the rest on disk.
OPENROUTER_SOUL_CHARS = 8000
OPENROUTER_MEMORY_CHARS = 6000


def _or_capped(text: str, limit: int, where) -> str:
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit("\n", 1)[0]
    return cut + f"\n\n[Continues in {where}; read it when a question needs more.]"


def _openrouter_status() -> str:
    """Which subscription models are at their limit, so a question about why
    the usual model is not answering gets a factual reply."""
    parts = []
    for fam, label in (("claude", "Claude"), ("codex", "ChatGPT"), ("gemini", "Gemini")):
        try:
            until = _failover.limited_until(fam)
        except Exception:
            until = None
        if until:
            when = _failover._fmt_time(until)
            parts.append(f"{label} is at its usage limit{' until ' + when if when else ''}")
    return ("Model status right now: " + "; ".join(parts) + ".") if parts else ""


def _load_soul_openrouter() -> str:
    """Compact system prompt for the OpenRouter free backup: identity, the
    start of the persistent memory, runtime truth and working rules. Leaves
    out the skills manifest, marker documentation and source-file index: a
    read-only backup cannot use them, and every character goes to a free
    endpoint that may log it."""
    soul = ""
    try:
        sp = HERMES_DIR / "SOUL.md"
        if sp.exists():
            soul = sp.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        soul = ""
    soul = _or_capped(soul, OPENROUTER_SOUL_CHARS, HERMES_DIR / "SOUL.md") if soul \
        else _COMPUTER_IDENTITY.strip()
    parts = [_active_captain_block() + soul]
    mem = ""
    try:
        if COMPUTER_MEMORY_FILE.exists():
            mem = COMPUTER_MEMORY_FILE.read_text(encoding="utf-8", errors="replace").strip()
    except Exception:
        mem = ""
    if mem:
        parts.append("## Your Persistent Memory\n"
                     + _or_capped(mem, OPENROUTER_MEMORY_CHARS, COMPUTER_MEMORY_FILE))
    parts.append(_openrouter_runtime_block(_openrouter_status()))
    parts.append(_openrouter_working_rules())
    return "\n\n".join(parts)


def _or_secret_path(path: str) -> bool:
    """True when a path looks like it holds secrets. Checks the path as given
    and as resolved, so '..' and links cannot slip past."""
    if not path:
        return False
    forms = {str(path)}
    try:
        forms.add(str(Path(path).expanduser().resolve()))
    except Exception:
        pass
    for f in forms:
        norm = "/" + f.replace("\\", "/").strip("/").lower() + "/"
        name = norm.strip("/").rsplit("/", 1)[-1]
        if _OR_SECRET_NAME_RE.search(name) or any(d in norm for d in _OR_SECRET_DIRS):
            return True
    return False


def _or_url_refusal(url: str) -> str:
    """'' for a public http(s) link, else why it is refused. Blocks file://,
    localhost (the bridge serves files there) and private or reserved
    addresses, so a free model cannot read this machine through a URL."""
    import ipaddress
    import socket
    try:
        u = urllib.parse.urlsplit((url or "").strip())
        port = u.port
    except ValueError:
        return "that is not a valid link"
    local = "addresses on this computer or its network cannot be opened on this backup model"
    if (u.scheme or "").lower() not in ("http", "https"):
        return "only http and https links can be opened on this backup model"
    host = (u.hostname or "").lower().rstrip(".")
    if (not host or host == "localhost"
            or host.endswith((".localhost", ".local", ".internal", ".lan", ".home.arpa"))):
        return local
    try:
        infos = socket.getaddrinfo(host, port or (443 if u.scheme.lower() == "https" else 80),
                                   type=socket.SOCK_STREAM)
    except OSError:
        # Refuse what cannot be checked: an odd host form (such as hex
        # 0x7f000001) may still resolve to this machine at fetch time.
        return "that address could not be looked up, so it cannot be opened on this backup model"
    if not infos:
        return "that address could not be looked up, so it cannot be opened on this backup model"
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%", 1)[0])
        except ValueError:
            return local
        mapped = getattr(ip, "ipv4_mapped", None)
        if not ip.is_global or ip.is_multicast or (mapped is not None and not mapped.is_global):
            return local
    return ""


class _OrRedirectGuard(urllib.request.HTTPRedirectHandler):
    """Re-checks every redirect, so a public page cannot bounce the fetch to
    localhost or a private address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        why = _or_url_refusal(newurl)
        if why:
            raise urllib.error.HTTPError(newurl, code, f"redirect refused: {why}", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _or_check_peer(conn) -> None:
    """After connecting, before the request is sent: the address actually
    reached must be public. Closes the gap between _or_url_refusal's lookup
    and the fetch's own (DNS rebinding onto this machine or its network)."""
    import ipaddress
    try:
        ip = ipaddress.ip_address(str(conn.sock.getpeername()[0]).split("%", 1)[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        ok = ip.is_global and not ip.is_multicast and (mapped is None or mapped.is_global)
    except Exception:
        ok = False
    if not ok:
        try:
            conn.sock.close()
        except Exception:
            pass
        conn.sock = None
        raise OSError("refused: that link resolved to this computer or its network")


import http.client as _or_http   # noqa: E402


class _OrHTTPConnection(_or_http.HTTPConnection):
    def connect(self):
        super().connect()
        _or_check_peer(self)


class _OrHTTPSConnection(_or_http.HTTPSConnection):
    def connect(self):
        super().connect()
        _or_check_peer(self)


class _OrHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(_OrHTTPConnection, req)


class _OrHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_OrHTTPSConnection, req, context=self._context)


def _or_opener():
    """urllib opener for this provider's page reads: no proxy, every
    connection pinned to a public address, every redirect re-checked."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _OrHTTPHandler,
                                       _OrHTTPSHandler, _OrRedirectGuard)


def _or_tools() -> list:
    """OpenAI-shaped schemas for the read-only tools this backup gets."""
    allowed = set(OPENROUTER_TOOLS) & _READ_ONLY_TOOLS
    return [{"type": "function", "function": {
                "name": t["name"], "description": t.get("description", ""),
                "parameters": t.get("input_schema") or {"type": "object", "properties": {}}}}
            for t in TOOLS if t["name"] in allowed]


def _or_run_tool(name: str, args: dict, project_path: str = "") -> str:
    """Run one tool for the OpenRouter backup, with its privacy guards. Every
    result is scrubbed of credential-shaped text before the model sees it."""
    if name not in OPENROUTER_TOOLS or name not in _READ_ONLY_TOOLS:
        return (f"Blocked: {name} is not available on this free backup model. It can only search "
                "the web, read pages and files, list folders and search memory.")
    args = dict(args or {})
    if name in ("read_file", "list_directory"):
        target = str(args.get("path") or "")
        if not target and name == "list_directory":
            target = str(project_path or _project_path or _active_cwd())
        why = _or_path_refusal(target, project_path)
        if why:
            log.info(f"[OPENROUTER] refused {name} {target[:120]!r}: {why}")
            return f"Blocked: {why}."
        args["path"] = target
    elif name == "load_skill":
        sk = str(args.get("skill_name") or "")
        if ".." in sk or not _OR_SKILL_NAME_RE.match(sk):
            return "Blocked: a skill name is a plain name from the skills list, not a path."
    elif name == "search_history":
        try:
            k = max(1, min(int(args.get("k") or 5), 5))
        except (TypeError, ValueError):
            k = 5
        args.update(scope="current", k=k)      # this pane only, never every pane
    elif name == "web_extract":
        url = str(args.get("url") or "")
        why = _or_url_refusal(url)
        if why:
            log.info(f"[OPENROUTER] refused url {url[:120]!r}: {why}")
            return f"Blocked: {why}."
        log.info(f"[TOOL] web_extract (guarded) {url[:120]}")
        return _or_redact(tool_web_extract(url, opener=_or_opener()), local=False)
    return _or_redact(execute_tool(name, args), local=(name != "web_search"))


def ask_openrouter_stream(message: str, project_path: str, send_sse) -> None:
    """OpenRouter free backup runner: a short read-only tool loop. The first
    round lets openrouter/free pick a free model; later rounds stay on that
    model so one model owns the tool-call thread. Each round is one request
    out of the free daily allowance, so the last round must answer without
    tools. A limit or setup problem goes to provider_failover, which hands
    the turn to the next model (the local one) when it can."""
    global _session_turns
    pid = _current_provider_id()
    if PROVIDERS.get(pid, {}).get("kind") != "openrouter":
        pid = "openrouter"
    router_model = PROVIDERS.get(pid, {}).get("model") or _orf.FREE_ROUTER
    key = _openrouter_key()
    model = router_model
    in_tok = out_tok = 0
    final_text = ""            # the last round's text: the answer itself
    shown = [""]               # everything streamed to the Captain this turn
    fresh = [True]             # no text yet this round
    think = [""]
    answered_by = []
    problem = None
    status = 0
    seen = {}
    # Dropped for the rest of this turn only, and only when OpenRouter names
    # the price as the reason no endpoint fits. The model id stays free.
    price_cap = True

    def on_text(piece):
        if fresh[0]:
            fresh[0] = False
            if shown[0] and not shown[0].endswith("\n"):
                shown[0] += "\n\n"           # keep one round's text off the next
                send_sse("token", "\n\n")
        shown[0] += piece
        send_sse("token", piece)

    def on_reasoning(piece):
        think[0] += piece
        if len(think[0]) >= 160:
            send_sse("thinking", think[0].strip()[:300])
            think[0] = ""

    if not key:
        problem = {"kind": "nokey", "message": "no OpenRouter key", "hold": False}
    else:
        tools = _or_tools()
        messages = [{"role": "system", "content": _or_redact(_load_soul_openrouter())},
                    {"role": "user", "content": _or_redact(_build_history_prompt(message, project_path))}]
        send_sse("thinking", f"*OpenRouter free backup, read-only ({len(tools)} tools)*")
        log.info(f"[OPENROUTER] start key={_orf.mask_key(key)} tools={len(tools)} "
                 f"system_len={len(messages[0]['content'])} prompt_len={len(messages[1]['content'])}")
        retried = set()
        rnd = 0
        while rnd < OPENROUTER_MAX_ROUNDS:
            last = rnd == OPENROUTER_MAX_ROUNDS - 1
            body = _orf.build_body(model, messages, tools, tool_choice="none" if last else None)
            if not price_cap:
                body = _orf.without_price_cap(body)
            before = len(shown[0])
            fresh[0] = True
            res, status, hdrs = _orf.chat(body, key, on_text, on_reasoning, timeout=OPENROUTER_TIMEOUT)
            if res.error is None and status == 200 and not res.done:
                # A dropped stream is a transient upstream failure (one retry
                # if nothing was shown yet, then hand on), not a setup problem.
                res.error = {"code": 502, "message": "the stream ended before the reply was complete"}
            if res.error is not None or status != 200:
                info = _orf.classify_error(status, res.error, hdrs)
                kind = info["kind"]
                log.warning(f"[OPENROUTER] round={rnd + 1} model={model} status={status} kind={kind} "
                            f"msg={str(info.get('message'))[:200]!r}")
                if len(shown[0]) == before:           # nothing shown this round: safe to retry
                    if kind in ("unavailable", "upstream") and model != router_model and "unpin" not in retried:
                        retried.add("unpin")
                        model = router_model          # let the router pick another free model
                        continue
                    if (kind == "unavailable" and price_cap and "cap" not in retried
                            and re.search(r"price", str(info.get("message") or ""), re.I)):
                        retried.add("cap")
                        price_cap = False
                        log.warning("[OPENROUTER] no endpoint under the zero price cap; retrying this "
                                    "turn without the cap (model id is still a free one)")
                        continue
                    if kind == "rate":
                        left = _orf.daily_left(_orf.fetch_key_info(key))
                        if left == 0 or (left is None
                                         and _orf.requests_today() >= _orf.FREE_DAILY_REQUESTS):
                            info.update(kind="daily", resets_at=_orf.next_utc_midnight())
                            kind = "daily"
                    if kind in ("upstream", "minute", "rate") and kind not in retried:
                        wait = float(info.get("retry_after") or 3.0)
                        if wait <= 20:
                            retried.add(kind)
                            send_sse("thinking", f"*OpenRouter is busy; trying again in {wait:.0f}s*")
                            _or_sleep(wait)
                            continue
                problem = info
                break
            u = res.usage or {}
            in_tok += int(u.get("prompt_tokens") or 0)
            out_tok += int(u.get("completion_tokens") or 0)
            if think[0].strip():
                send_sse("thinking", think[0].strip()[:300])
                think[0] = ""
            if res.model and res.model not in answered_by:
                answered_by.append(res.model)
                send_sse("thinking", f"*Answering on {res.model}*")
                log.info(f"[OPENROUTER] round={rnd + 1} model={res.model}")
            if model == router_model and res.model != router_model and _orf.is_free_model(res.model):
                model = res.model                     # stay on the model the router picked
            calls = [] if last else res.tool_calls
            if not calls:
                final_text = res.text
                if res.finish_reason == "length":
                    tail = "\n\n(The free model hit its reply length limit, so this answer may be cut short.)"
                    on_text(tail)
                    final_text += tail
                break
            messages.append({"role": "assistant", "content": res.text or None, "tool_calls": calls})
            for tc in calls:
                name = tc["function"]["name"]
                args = _orf.parse_arguments(tc["function"]["arguments"])
                label = _TOOL_LABELS.get(name, name.replace("_", " ").title())
                raw_d = str(args.get("query") or args.get("url") or args.get("path") or "")
                detail = Path(raw_d).name if name == "read_file" and raw_d else raw_d[:60]
                send_sse("thinking", f"{label}{' ' + detail if detail else ''}")
                sig = (name, json.dumps(args, sort_keys=True, default=str))
                if sig in seen:
                    result = ("DUPLICATE CALL BLOCKED: you already ran this exact call this turn and "
                              "got: " + seen[sig] + " Use what you have or try something different.")
                else:
                    _note_tool_use(name)
                    try:
                        result = str(_or_run_tool(name, args, project_path))
                    except Exception as e:
                        result = f"Tool error: {e}"
                    seen[sig] = result.replace("\n", " ").strip()[:160]
                if len(result) > OPENROUTER_MAX_TOOL_CHARS:
                    cut = len(result) - OPENROUTER_MAX_TOOL_CHARS
                    result = result[:OPENROUTER_MAX_TOOL_CHARS] + f"\n\n[... {cut} characters truncated ...]"
                if rnd + 2 >= OPENROUTER_MAX_ROUNDS:
                    result += ("\n\nSYSTEM: your next reply is your last. Answer the Captain now with "
                               "what you have; no more tools.")
                preview = result.replace("\n", " ").strip()[:90]
                if preview:
                    send_sse("thinking", f"  → {preview}")
                messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
            rnd += 1

    if think[0].strip():
        send_sse("thinking", think[0].strip()[:300])
    handed_off = False
    if problem is not None:
        kind = problem.get("kind", "other")
        if kind == "nokey":
            reason = ("OpenRouter has no API key yet. It is free with no card: create one at "
                      f"{_orf.KEYS_PAGE} and add OPENROUTER_API_KEY=<key> to the hermes .env")
        else:
            reason = _orf.plain_reason(problem)
        unreachable = kind == "other" and not problem.get("code")
        if problem.get("hold"):
            _openrouter_set_hold(reason)
        elif kind in _OR_SHORT_HOLDS:
            _openrouter_set_hold(reason, _OR_SHORT_HOLDS[kind])
        elif unreachable:
            _openrouter_set_hold("OpenRouter could not be reached", 5 * 60)
        is_limit = kind in _OR_LIMIT_KINDS
        lim = {"kind": kind, "resets_at": problem.get("resets_at") if is_limit else None,
               "label": "connection problem" if unreachable else _OR_LIMIT_LABEL.get(kind, "request error"),
               "no_mark": not is_limit}
        if _failover.claim_limit(lim):
            handed_off = True
        else:
            note = f"{chr(10) * 2 if shown[0] else ''}{reason}."
            send_sse("token", note)
            final_text = note.strip()
    elif not final_text.strip():
        note = "The free OpenRouter model finished without an answer. Work is incomplete."
        send_sse("token", ("\n\n" if shown[0] else "") + note)
        final_text = ""

    if problem is None and final_text.strip():
        # Save what the Captain saw, every round of it, tagged so later turns
        # quote it as an unverified backup reply rather than Data's own words.
        conversation_history.append({"role": "user", "content": message})
        conversation_history.append({"role": "assistant", "content": shown[0].strip(),
                                     "source": "openrouter"})
        if len(conversation_history) > MAX_HISTORY:
            del conversation_history[:-MAX_HISTORY]
        _save_history(conversation_history)
        _session_turns += 1

    log.info(f"[OPENROUTER] done models={answered_by} problem={problem and problem.get('kind')} "
             f"handed_off={handed_off} in={in_tok} out={out_tok}")
    usage_meta = _empty_usage_meta(pid)
    usage_meta.update({
        "input_tokens": in_tok, "output_tokens": out_tok,
        "models": [{"model": answered_by[-1] if answered_by else router_model,
                    "input_tokens": in_tok, "output_tokens": out_tok,
                    "cache_read_tokens": 0, "cache_write_tokens": 0, "cost_usd": 0.0}],
    })
    _log_usage(usage_meta, message)
    send_sse("meta", json.dumps(usage_meta))
    send_sse("done", "")


def _provider_runner(provider_id: str):
    """Return the streaming runner function for a provider id."""
    # Dynamically-pulled local models register as "ollama:<model>" providers
    # (see _sync_ollama_providers) — route every ollama* id to the local runner.
    if provider_id.startswith("ollama"):
        return ask_ollama_stream
    return {
        "claude-cli":        ask_hermes_cli_stream,
        "claude-cli-opus-5": ask_hermes_cli_stream,  # same runner; pinned claude-opus-5
        "claude-cli-opus-48":ask_hermes_cli_stream,  # same runner; pinned claude-opus-4-8
        "claude-cli-sonnet": ask_hermes_cli_stream,  # same runner; model read from PROVIDERS[active]['model']
        "claude-cli-haiku":  ask_hermes_cli_stream,  # same runner; subscription Haiku for fast no-cost voice
        "claude-cli-fable":  ask_hermes_cli_stream,  # same runner; subscription Fable latest
        # claude-api / claude-api-fast removed by Captain order (2026-05-30) —
        # ask_hermes_stream is now unreachable from the dispatcher but kept
        # intact as dead code for an easy revert if API access is wanted back.
        "codex":             ask_codex_cli_stream,
        "codex-sol":         ask_codex_cli_stream,
        "codex-luna":        ask_codex_cli_stream,
        "codex-mini":        ask_codex_cli_stream,  # same runner; legacy id for fast tier
        "gemini":            ask_gemini_cli_stream,
        "grok":              ask_grok_cli_stream,
        "openrouter":        ask_openrouter_stream,  # free backup, read-only
        "ollama":            ask_ollama_stream,
        "ollama-small":      ask_ollama_stream,     # same runner; model read from PROVIDERS[active]['model']
    }.get(provider_id, ask_hermes_cli_stream)


def _drop_redo_exchange(raw_message: str) -> bool:
    """"Try a stronger model": remove the earlier answer and the question it
    answered from this pane's history so the rerun does not see both. Only
    acts when the last two entries are that exact question and its answer;
    the permanent archive keeps both."""
    hist = getattr(_history_state, "history", None)
    if not isinstance(hist, list) or len(hist) < 2:
        return False
    u, a = hist[-2], hist[-1]
    if not (isinstance(u, dict) and isinstance(a, dict)
            and u.get("role") == "user" and a.get("role") == "assistant"):
        return False
    want = (raw_message or "").strip()
    got = _normalize_content_to_string(u.get("content")).strip()
    if not want or not got.endswith(want):
        return False
    del hist[-2:]
    _save_history()
    return True


# ── Auto retry one tier up (Task A11, spec 6.8) ─────────────────────────────
_RETRY_MARKER_RE = re.compile(r"<<(auto_unsure|auto_needs_action)>>")
_RETRY_NOTES = {
    "unsure":       "The first answer was unsure, so a stronger model is answering.",
    "needs_action": "This needs changes a lighter model cannot make, so a stronger model is taking over.",
    "error":        "The first try failed, so a stronger model is answering.",
    "empty":        "The first try came back empty, so a stronger model is answering.",
}


class _RetryTap:
    """Wraps the stream for an Auto turn that may be retried. Records the raw
    reply (before the marker filter strips anything) and holds back `done`
    and `error`, so the browser keeps reading if a retry follows. Attribute
    lookups (finalize, reset) go to the wrapped callback."""

    def __init__(self, sse):
        self._sse = sse
        self._held = []
        self._text = []
        self.error = None

    def __call__(self, event_type, text):
        if event_type == "token" and isinstance(text, str):
            self._text.append(text)
        if event_type in ("done", "error"):
            if event_type == "error":
                self.error = text or "error"
            self._held.append((event_type, text))
            return None
        return self._sse(event_type, text)

    def __getattr__(self, name):
        return getattr(self._sse, name)

    def retry_reason(self):
        raw = "".join(self._text)
        m = _RETRY_MARKER_RE.search(raw)
        if m:
            return _AUTO_RETRY_MARKERS[m.group(1)]
        if self.error is not None:
            return "error"
        if not raw.strip():
            return "empty"
        return None

    def release(self):
        held, self._held = self._held, []
        for ev, txt in held:
            self._sse(ev, txt)


def _escalate_turn(route: dict, reason: str, first_pid: str, message: str,
                   project_path: str, sse, run) -> str:
    """Rerun this turn after a lighter model's first try failed or said it was
    unsure. Unsure or empty goes one tier up. Needs-action goes straight to
    the top tier: every tier below it runs read-only, so a middle step could
    not act either and would spend the one retry for nothing. Exactly one
    retry: the rerun streams straight to the browser with no tap, so it
    cannot trigger another."""
    from_tier = route.get("_auto_tier") or _auto_router.LIGHT
    to_tier = (_auto_router.TOP if reason == "needs_action"
               else _auto_router.tier_up(from_tier))
    reset = getattr(sse, "reset", None)
    if callable(reset):
        try:
            reset()
        except Exception:
            pass
    try:
        _drop_redo_exchange(message)
    except Exception as e:
        log.warning(f"[ROUTER] could not drop the first try from history: {e!r}")
    route.update(escalated=True, escalated_from=first_pid, escalation_reason=reason)
    try:
        sse("escalate", json.dumps({
            "turn_id": route.get("turn_id"), "reason": reason,
            "from_tier": from_tier, "to_tier": to_tier,
            "from_tier_name": _auto_router.TIER_NAMES.get(from_tier, from_tier),
            "text": _RETRY_NOTES.get(reason, _RETRY_NOTES["unsure"])}))
    except Exception:
        pass
    log.info(f"[ROUTER] retry {first_pid} ({from_tier}) -> {to_tier}: {reason}")
    pid = _route_auto(route, message, project_path, sse, min_tier=to_tier, escalated=True)
    route["requested"] = pid
    _provider_override.id = pid
    return run(pid, sse)


def _run_turn_with_failover(provider_id: str, message: str, project_path: str,
                            sse, announce: bool = True, kind: str = "chat",
                            min_tier: str | None = None,
                            redo_of: str | None = None) -> str:
    """Run one turn through provider_failover: a Claude, Codex or Gemini turn
    that hits its usage limit is finished by the backup model chosen in
    Settings (or the automatic partner), and later turns route around the
    limit until it resets. Returns the provider id that answered last.

    Every turn also carries a routing record (see _route_begin) so the usage
    ledger gets exactly one row per turn with its routing fields."""
    def _set_provider(pid):
        prev = getattr(_provider_override, "id", None)
        _provider_override.id = pid
        return prev
    prev_route = getattr(_route_ctx, "rec", None)
    auto = _auto_router is not None and provider_id == _auto_router.AUTO_PROVIDER_ID
    if provider_id == "auto" and not auto:
        provider_id = ACTIVE_PROVIDER     # router unavailable: behave like Manual
    route = _route_begin(ACTIVE_PROVIDER if auto else provider_id, message, project_path, kind)
    _route_ctx.rec = route
    if redo_of:
        route["redo_of"] = redo_of
    prev_override = getattr(_provider_override, "id", None)
    prev_effort = getattr(_effort_override, "level", None)
    if auto:
        provider_id = _route_auto(route, message, project_path, sse, min_tier)
        route["requested"] = provider_id
        _provider_override.id = provider_id
    answered = provider_id

    # Auto turns pass the Auto chain, so a turn that runs out keeps going on
    # the next model Auto would pick, down to the free backups.
    def _run(pid, run_sse):
        return _failover.run_turn(
            pid, message, project_path, journal.tap(life.tap(run_sse)),
            runner_for=_auto_takeover_runner if auto else _provider_runner,
            set_provider=_set_provider,
            provider_available=_provider_available,
            history=conversation_history,
            save_history=lambda: _save_history(conversation_history),
            announce=announce,
            default_provider=ACTIVE_PROVIDER,
            next_for=_auto_handoff_target if auto else None) or pid
    # Stay awake until this turn ends, and record its output so a new message
    # asks before replacing it. Both are released in finally.
    awake = _keep_awake.acquire(f"chat turn: {kind}")
    life = _PaneLife()
    # Journal the turn so it survives a stop, a preempt, or a bridge restart.
    journal = _TurnJournal(message)
    try:
        retry = (auto and route.get("_auto_tier") in (_auto_router.LIGHT, _auto_router.MID)
                 and bool(_router_settings().get("escalation", True))
                 and not route.get("_no_retry"))
        if not retry:
            answered = _run(provider_id, sse)
            return answered
        tap = _RetryTap(sse)
        answered = _run(provider_id, tap)
        reason = tap.retry_reason()
        if not reason or route.get("write_tools_used"):
            tap.release()
            return answered
        journal.tail = ""               # the journal keeps only the retry's reply
        answered = _escalate_turn(route, reason, answered, message, project_path, sse, _run)
        return answered
    finally:
        journal.close()
        life.close()
        _keep_awake.release(awake)
        try:
            _route_finish(route, answered, message)
        except Exception as e:
            log.warning(f"[ROUTER] could not finish routing record: {e!r}")
        if auto:
            _provider_override.id = prev_override
            _effort_override.level = prev_effort     # undo the per-turn effort pick
            ms = getattr(_route_ctx, "marker_state", None)
            if isinstance(ms, dict):
                ms["read_only"] = False
        _route_ctx.rec = prev_route


def dispatch(message: str, project_path: str = "", pane_id: str = "") -> str:
    """Route to API or CLI mode based on BRIDGE_MODE. Used by the legacy non-streaming /chat endpoint."""
    _bind_history(project_path, pane_id)
    if BRIDGE_MODE == "cli":
        log.info(f"[DISPATCH] CLI mode — message={message!r}")
        return ask_hermes_cli(message, project_path=project_path)
    log.info(f"[DISPATCH] API mode — message={message!r}")
    return ask_hermes(message, project_path=project_path)


def _dispatch_with_provider(provider_id: str, message: str, project_path: str = "", pane_id: str = "") -> str:
    """Non-streaming dispatch that pins a specific provider for the call. Used
    by /chat when a project window has its own model selected. The provider is
    pinned via thread-local so concurrent chat requests in other windows still
    see ACTIVE_PROVIDER (or their own override)."""
    _bind_history(project_path, pane_id)   # route conversation_history to this project+pane's bucket
    parts: list[str] = []
    def _sse(event_type: str, text: str) -> None:
        if event_type == "token":
            parts.append(text)
    # Filter spawn_workspaces markers out of the returned text — they go to
    # the UI event queue instead of being shown in the chat bubble.
    filtered_sse = _marker_filter_sse(_sse)
    prev_id = getattr(_provider_override, "id", None)
    _provider_override.id = provider_id
    # Crew Deck: sync chat and standing-order turns are tracked too.
    _crew_tid = _crew.begin_turn("sync", pane=getattr(_history_state, "key", ""), project=project_path,
                                 provider=provider_id, officer=MAIN_CHAT_CREW, owner=_ACTIVE_USER) if _crew else None
    _crew_ok = False
    try:
        _run_turn_with_failover(provider_id, message, project_path,
                                _crew.tap(filtered_sse, _crew_tid) if _crew_tid else filtered_sse)
        _crew_ok = True
    except Exception as e:
        log.exception(f"[dispatch-provider:{provider_id}] failed: {e}")
        return f"Provider '{provider_id}' failed: {e}"
    finally:
        filtered_sse.finalize()
        _provider_override.id = prev_id
        if _crew_tid:
            _crew.end_turn(_crew_tid, _crew_ok)
    return "".join(parts).strip()


def _tools_with_cache():
    """Return TOOLS list with `cache_control` on the last tool — Anthropic
    treats this as a cache breakpoint at the end of the tool definitions, so
    every subsequent request re-uses the cached tools block at 10% the input
    price instead of re-reading them at full price."""
    if not TOOLS:
        return TOOLS
    out = [dict(t) for t in TOOLS]
    out[-1] = {**out[-1], "cache_control": {"type": "ephemeral"}}
    return out


def _apply_conversation_cache(messages: list) -> None:
    """Mark messages[-2] (the last turn before the new user message) as a
    cache breakpoint. Lets multi-turn chats re-use the entire prior history
    at the 10% cache-hit price. Mutates in place."""
    if len(messages) < 2:
        return
    prev = messages[-2]
    content = prev.get("content")
    if isinstance(content, str):
        prev["content"] = [{"type": "text", "text": content,
                            "cache_control": {"type": "ephemeral"}}]
    elif isinstance(content, list) and content:
        last = content[-1]
        if isinstance(last, dict):
            # Don't overwrite cache_control on tool_use/tool_result blocks — only
            # text blocks accept it cleanly. Skip those.
            if last.get("type") in (None, "text"):
                last["cache_control"] = {"type": "ephemeral"}


def ask_hermes_stream(message: str, project_path: str, send_sse) -> None:
    """
    Streaming agentic loop. Calls send_sse(event_type, text) live:
      'thinking' — inner monologue line (tool calls, status)
      'token'    — response text chunk as it streams
      'done'     — stream complete
    """
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not anthropic_key:
        send_sse('token', "I am unable to reach the main computer core, Captain. No API key is configured.")
        send_sse('done', '')
        return

    try:
        import anthropic as _anthropic
    except ImportError:
        send_sse('token', "The anthropic package is not installed, Captain.")
        send_sse('done', '')
        return

    client = _anthropic.Anthropic(api_key=anthropic_key)
    soul = _load_soul()  # fresh per request — picks up new skills/memories without restart

    # Pull any attachments the HTTP layer staged for this request and fold them
    # into the user-turn content as Anthropic content blocks.
    _attachments = getattr(_request_attachments, "list", None) or []
    _user_content = _build_user_content(message, _attachments)
    conversation_history.append({"role": "user", "content": _user_content})
    if len(conversation_history) > MAX_HISTORY:
        del conversation_history[:-MAX_HISTORY]

    messages = [dict(m) for m in conversation_history]

    active_path = project_path or _project_path
    if active_path:
        messages = [
            {"role": "user",      "content": f"[Active project: {active_path}]\nUse your read_file and list_directory tools to access specific files when needed."},
            {"role": "assistant", "content": "Understood, Captain. I am aware of the active project and will read files directly when required."},
        ] + messages

    # Ship notification — one-shot background-job results (self-update, etc.).
    try:
        _notif = _data_notification_hint()
        if _notif:
            messages = [
                {"role": "user",      "content": _notif},
                {"role": "assistant", "content": "Understood — I will relay that and act on it."},
            ] + messages
    except Exception as e:
        log.warning(f"[data-notify] inject failed: {e}")

    # Auto-recall hint (streaming path).
    try:
        hint = auto_recall_hint(message)
        if hint:
            messages = [
                {"role": "user",      "content": hint},
                {"role": "assistant", "content": "Acknowledged — I will use that recall if relevant."},
            ] + messages
    except Exception as e:
        log.warning(f"[RECALL] auto-hint failed: {e}")

    # Session resume (streaming path) — per-pane "where each window left off"
    # digest, injected only when the Captain asks a resume-shaped question.
    try:
        _resume = resume_digest_hint(message)
        if _resume:
            messages = [
                {"role": "user",      "content": _resume},
                {"role": "assistant", "content": "Understood — I will summarize where each pane left off."},
            ] + messages
    except Exception as e:
        log.warning(f"[RESUME] stream inject failed: {e}")

    final_text = ""
    total_input_tokens = 0
    total_output_tokens = 0

    try:
        send_sse('thinking', "*Neural neural net engaged — initiating query processing*")
        _set_status("thinking", "Processing")

        for loop in range(MAX_LOOPS):
            log.info(f"[STREAM] loop={loop}")
            _set_status("thinking", f"Processing — cycle {loop + 1}")

            try:
                # Model is provider-aware so claude-api (Opus) and claude-api-fast
                # (Haiku) share this runner but hit different endpoints. Honors
                # the thread-local override (voice mode pins Haiku here).
                pid = _current_provider_id()
                api_model = PROVIDERS.get(pid, {}).get("model", MODEL)
                # Cache breakpoints: system (soul), end-of-tools, and end of the
                # last prior turn. Cuts input cost ~70-80% on repeat turns.
                _apply_conversation_cache(messages)
                tools = _tools_for_provider(pid)
                needs_beta = _provider_supports_native_computer(pid)
                api = client.beta.messages if needs_beta else client.messages
                stream_kw = dict(
                    model=api_model,
                    max_tokens=MAX_TOKENS,
                    system=[{"type": "text", "text": soul, "cache_control": {"type": "ephemeral"}}],
                    tools=tools,
                    messages=messages,
                )
                if needs_beta:
                    stream_kw["betas"] = [COMPUTER_USE_BETA]
                with api.stream(**stream_kw) as stream:
                    for text_chunk in stream.text_stream:
                        send_sse('token', text_chunk)
                        final_text += text_chunk
                    final_msg = stream.get_final_message()
                    if hasattr(final_msg, 'usage') and final_msg.usage:
                        total_input_tokens += final_msg.usage.input_tokens
                        total_output_tokens += final_msg.usage.output_tokens

            except Exception as stream_err:
                log.exception(f"[STREAM] API error: {stream_err}")
                if conversation_history and conversation_history[-1]["role"] == "user":
                    conversation_history.pop()
                send_sse('token', f"My neural matrix encountered an error, Captain. ({stream_err})")
                return  # outer finally still sends meta + done — exactly once

            if final_msg.stop_reason == "end_turn":
                _set_status("responding")
                conversation_history.append({"role": "assistant", "content": final_text.strip()})
                if len(conversation_history) > MAX_HISTORY:
                    del conversation_history[:-MAX_HISTORY]
                _save_history(conversation_history)
                global _session_turns
                _session_turns += 1
                break

            elif final_msg.stop_reason == "tool_use":
                messages.append({"role": "assistant", "content": final_msg.content})
                tool_results = []
                for block in final_msg.content:
                    if block.type == "tool_use":
                        label  = _TOOL_LABELS.get(block.name, block.name.replace("_", " ").title())
                        inp    = block.input or {}
                        raw_detail = (inp.get("query") or inp.get("url") or inp.get("path") or
                                      inp.get("skill_name") or inp.get("command") or
                                      inp.get("note") or inp.get("text") or inp.get("action") or "")
                        # Format detail contextually
                        if block.name == "web_search" and raw_detail:
                            detail = f'"{raw_detail[:55]}"' if len(raw_detail) > 55 else f'"{raw_detail}"'
                        elif block.name in ("read_file", "write_file") and raw_detail:
                            detail = Path(raw_detail).name  # just the filename, not full path
                        elif raw_detail:
                            detail = raw_detail[:60] + ("..." if len(raw_detail) > 60 else "")
                        else:
                            detail = ""
                        send_sse('thinking', f"{label}{' ' + detail if detail else ''}")
                        _set_status("tool", f"{label}{': ' + detail if detail else ''}")
                        result = execute_tool(block.name, block.input)
                        # Preview text only — image results (computer screenshot) get a stub.
                        if isinstance(result, dict) and result.get("image_b64"):
                            preview = "[screenshot returned]"
                        else:
                            preview = (result.get("text") if isinstance(result, dict) else str(result))
                            preview = preview.replace('\n', ' ').strip()
                            if len(preview) > 90:
                                preview = preview[:87] + "..."
                        send_sse('thinking', f"  → {preview}")
                        tool_results.append(_build_tool_result(block, result))
                messages.append({"role": "user", "content": tool_results})
                if loop < MAX_LOOPS - 1:
                    send_sse('thinking', "*Cross-referencing results — formulating response*")

            else:
                log.warning(f"[STREAM] unexpected stop_reason={final_msg.stop_reason}")
                for block in final_msg.content:
                    if hasattr(block, "text"):
                        send_sse('token', block.text)
                        final_text += block.text
                break

        if not final_text:
            send_sse('token', "I have completed the requested operations, Captain.")

    except Exception as e:
        log.exception(f"[STREAM] outer error: {e}")
        if conversation_history and conversation_history[-1]["role"] == "user":
            conversation_history.pop()
        send_sse('token', f"My neural matrix encountered an error, Captain. ({e})")

    finally:
        _set_status("idle")
        send_sse('meta', json.dumps({'input_tokens': total_input_tokens, 'output_tokens': total_output_tokens}))
        send_sse('done', '')


_SENTENCE_END = re.compile(r'(?<=[.!?])\s+(?=[A-Z"\'(\[])')

def _first_n_sentences(text: str, n: int) -> str:
    """Take the first n sentences of a reply for TTS. Falls back to the raw
    text if the splitter can't find sentence boundaries (e.g. the model emitted
    a single long sentence). Keeps a hard char cap as a final safety net."""
    text = (text or "").strip()
    if not text:
        return text
    parts = _SENTENCE_END.split(text)
    out = " ".join(parts[:n]).strip()
    # Cap at 400 chars no matter what — guards against pathological replies.
    return out[:400]


def _voice_llm_stream(message: str, project_path: str = "", on_token=None,
                      voice: str = "data") -> str:
    """Run the voice provider's streaming runner; forwards each token to
    on_token(text) in real time so callers can split into sentences and dispatch
    TTS as soon as each sentence completes. Returns the full collected text.

    Pins the voice provider via the thread-local override so concurrent chat
    requests still see ACTIVE_PROVIDER. Toggles VOICE_CONVERSATION_MODE so
    _load_soul appends the spoken-conversation directive (short replies, no
    markdown, in-character). `voice` selects which bridge-crew persona answers
    — _load_soul reads VOICE_ACTIVE_CREW to swap in that officer's identity.
    """
    global VOICE_CONVERSATION_MODE, VOICE_ACTIVE_CREW
    provider = VOICE_PROVIDER
    parts: list[str] = []
    def _sse(event_type: str, text: str) -> None:
        if event_type == 'token':
            parts.append(text)
            if on_token:
                try: on_token(text)
                except Exception as cb_err:
                    log.exception(f"[voice-stream] on_token raised: {cb_err}")
    # Filter spawn_workspaces markers out of the voice stream so they neither
    # get spoken by TTS nor visibly appear in the transcript bubble.
    filtered_sse = _marker_filter_sse(_sse)
    t0 = time.time()
    prev_mode = VOICE_CONVERSATION_MODE
    prev_crew = VOICE_ACTIVE_CREW
    VOICE_CONVERSATION_MODE = True
    VOICE_ACTIVE_CREW = _normalize_voice(voice)
    _provider_override.id = provider
    # Crew Deck: a voice call is answered by the officer the user picked.
    _crew_tid = _crew.begin_turn("voice", pane="", project=project_path, provider=provider,
                                 officer=VOICE_ACTIVE_CREW, owner=_ACTIVE_USER) if _crew else None
    _crew_ok = False
    try:
        # announce=False: failover notes go to the thinking line, not into TTS.
        _run_turn_with_failover(provider, message, project_path,
                                _crew.tap(filtered_sse, _crew_tid) if _crew_tid else filtered_sse,
                                announce=False, kind="voice")
        _crew_ok = True
    except Exception as e:
        log.exception(f"[voice-stream] {provider} failed: {e}")
        return f"I am unable to respond. ({e})"
    finally:
        filtered_sse.finalize()
        VOICE_CONVERSATION_MODE = prev_mode
        VOICE_ACTIVE_CREW = prev_crew
        _provider_override.id = None
        if _crew_tid:
            _crew.end_turn(_crew_tid, _crew_ok)
    dt = time.time() - t0
    log.info(f"[voice-stream] {provider} produced {len(''.join(parts))} chars in {dt:.2f}s")
    return "".join(parts).strip()


def _voice_llm_dispatch(message: str, project_path: str = "",
                        voice: str = "data") -> str:
    """Non-streaming variant — kept for /speak (the legacy single-shot endpoint)."""
    return _voice_llm_stream(message, project_path, on_token=None, voice=voice)


def full_pipeline(audio_bytes: bytes, suffix: str = ".webm",
                  voice: str = "data") -> dict:
    """Local STT → active provider LLM → local F5-TTS. Returns dict for JSON response.

    `voice` selects the bridge-crew officer who answers — it drives both the
    persona (via _voice_llm_dispatch) and the cloned voice (via synthesize).
    """
    import time
    voice = _normalize_voice(voice)

    # Hard gate on warmup: if F5-TTS is still loading and Whisper tries to
    # transcribe at the same time, both contend for GPU memory and STT can
    # take 45s+ instead of 3s. Better to fail fast with a clear message and
    # let the UI show "models still warming up" than silently hang.
    if not _voice_ready.is_set():
        return {
            "error":    "warming_up",
            "message":  "Voice models are still loading. Try again in a few seconds.",
        }

    # 1. Transcribe (faster-whisper distil-large-v3, GPU)
    t_stt = time.time()
    user_text = local_voice.transcribe(audio_bytes, suffix)
    log.info(f"[voice] STT in {time.time() - t_stt:.2f}s: {user_text!r}")
    if not user_text:
        return {"error": "no_speech"}

    # "Computer stop" — an interrupt, not a query. Abort without running the
    # LLM or TTS; the dashboard stops any in-flight playback on this signal.
    if _is_voice_abort(user_text):
        log.info(f"[voice] interrupt phrase heard: {user_text!r}")
        return {"interrupt": True, "user_text": user_text}

    # 2. LLM — routes through the *voice provider* (default ollama-small, opt-in haiku).
    log.info(f"[voice] LLM start | voice_provider={VOICE_PROVIDER} crew={voice} (chat is {ACTIVE_PROVIDER})")
    response_text = _voice_llm_dispatch(user_text, voice=voice)

    # 3. TTS (F5-TTS, cloned Data voice) — wrapped in a worker thread with a
    # hard timeout so a hung first-load (~F5-TTS cold start on a tight 8GB GPU)
    # doesn't pin the request forever. If TTS times out we still return text
    # and the UI plays no audio rather than spinning indefinitely.
    audio_b64 = ""
    audio_mime = "audio/wav"
    tts_result = {"wav": None, "mime": None, "err": None}

    # Trim before synthesis: TTS time scales linearly with input length, so even
    # with the LLM token cap an over-talker can still produce a long monologue.
    # Take the first 4 sentences for voice; the full text still ships back so
    # the transcript shows everything.
    tts_text = _first_n_sentences(response_text, 4)
    # Same self-name strip as the streaming pipeline — keyed to the active crew.
    tts_text = _strip_self_name(tts_text, voice)
    if len(tts_text) < len(response_text):
        log.info(f"[voice] TTS text trimmed {len(response_text)}→{len(tts_text)} chars")

    def _tts_worker():
        try:
            wav_bytes, mime = local_voice.synthesize_long(tts_text, voice=voice)
            tts_result["wav"]  = wav_bytes
            tts_result["mime"] = mime
        except Exception as e:
            tts_result["err"] = e

    t_tts = time.time()
    tts_thread = threading.Thread(target=_tts_worker, daemon=True)
    tts_thread.start()
    # 90s budget: enough for cold-start model load + first synthesis on CUDA,
    # but bounded so the user gets *something* back even on a wedged GPU.
    tts_thread.join(timeout=90)
    if tts_thread.is_alive():
        log.error(f"[TTS] timed out after {time.time() - t_tts:.1f}s — returning text only")
    elif tts_result["err"]:
        log.exception(f"[TTS error] {tts_result['err']}")
    elif tts_result["wav"] is not None:
        audio_b64 = base64.b64encode(tts_result["wav"]).decode()
        audio_mime = tts_result["mime"]
        log.info(f"[voice] TTS in {time.time() - t_tts:.2f}s: {len(tts_result['wav'])} bytes")

    return {
        "user_text":     user_text,
        "response_text": response_text,
        "audio_b64":     audio_b64,
        "audio_mime":    audio_mime,
        "voice":         voice,
        "crew_name":     crew_display_name(voice),
    }


_SENTENCE_BREAK = re.compile(r'(?<=[.!?])\s+')

def stream_voice_pipeline(audio_bytes: bytes, suffix: str, send_sse,
                          max_sentences: int = 4, voice: str = "data") -> None:
    """Streaming voice pipeline: STT → stream LLM → per-sentence TTS → SSE.

    Drops perceived latency by ~50% vs full_pipeline because the user hears
    sentence 1 while the LLM is still generating (and TTS-ing) sentence 2.

    `voice` selects the bridge-crew officer answering — it drives both the
    persona and the cloned voice.

    SSE events emitted:
      - crew        data: {"voice": "probe", "name": "Probe"}
      - user_text   data: {"text": "..."}
      - text_chunk  data: {"text": "<sentence>"}
      - audio_chunk data: {"audio_b64": "...", "audio_mime": "audio/wav"}
      - interrupt   data: {"reason": "computer-stop"}   (abort phrase heard)
      - done        data: {"response_text": "...", "voice": "...", "crew_name": "..."}
      - error       data: {"error": "..."}
    """
    voice = _normalize_voice(voice)
    if not _voice_ready.is_set():
        send_sse('error', json.dumps({"error": "warming_up",
                                      "message": "Voice models still loading."}))
        return

    # 1. STT ──────────────────────────────────────────────────────
    t0 = time.time()
    try:
        user_text = local_voice.transcribe(audio_bytes, suffix)
    except Exception as e:
        log.exception(f"[stream-voice] STT failed: {e}")
        send_sse('error', json.dumps({"error": str(e)}))
        return
    log.info(f"[stream-voice] STT in {time.time() - t0:.2f}s: {user_text!r}")
    if not user_text:
        send_sse('error', json.dumps({"error": "no_speech"}))
        return

    # "Computer stop" — an interrupt, not a query. Surface the heard text so
    # the transcript shows it, signal the abort, and skip the LLM + TTS.
    if _is_voice_abort(user_text):
        log.info(f"[stream-voice] interrupt phrase heard: {user_text!r}")
        send_sse('user_text', json.dumps({"text": user_text}))
        send_sse('interrupt', json.dumps({"reason": "computer-stop"}))
        return

    # Tell the dashboard which officer is answering — authoritative, so the
    # status band / transcript label come from the bridge, not a client guess.
    send_sse('crew', json.dumps({"voice": voice, "name": crew_display_name(voice)}))
    send_sse('user_text', json.dumps({"text": user_text}))

    # 2. Stream LLM with per-sentence TTS dispatch ────────────────
    log.info(f"[stream-voice] LLM start | voice_provider={VOICE_PROVIDER} crew={voice}")
    state = {"buf": "", "sentences_sent": 0, "stop": False}

    def _emit_sentence(text: str) -> None:
        """Synthesize one sentence and emit text_chunk + audio_chunk."""
        text = text.strip()
        # Strip the self-name prefix on the very first sentence. Small models
        # trained on `Captain: ... Data: ...` few-shot patterns sometimes
        # emit "Data:" as the literal start of their reply, which TTS would
        # then speak aloud as "Data colon ...". Belt-and-suspenders for the
        # system-prompt rule.
        if state["sentences_sent"] == 0:
            text = _strip_self_name(text, voice)
        if not text:
            return
        send_sse('text_chunk', json.dumps({"text": text}))
        ts = time.time()
        try:
            # synthesize_long, not synthesize: a single run-on sentence still
            # exceeds F5's clean window, so let it sub-split at clause/word
            # boundaries. Short sentences fall straight through unchanged.
            wav_bytes, mime = local_voice.synthesize_long(text, voice=voice)
        except Exception as e:
            log.exception(f"[stream-tts] sentence failed: {e}")
            return
        log.info(f"[stream-tts] sentence {state['sentences_sent']+1} in "
                 f"{time.time()-ts:.2f}s ({len(text)} chars → {len(wav_bytes)} bytes)")
        send_sse('audio_chunk', json.dumps({
            "audio_b64":  base64.b64encode(wav_bytes).decode(),
            "audio_mime": mime,
        }))

    def _on_token(token: str) -> None:
        if state["stop"]:
            return
        state["buf"] += token
        # Pull off any complete sentences ending in . ! or ? followed by space.
        while True:
            m = _SENTENCE_BREAK.search(state["buf"])
            if not m:
                break
            end = m.end()
            sentence = state["buf"][:end]
            state["buf"] = state["buf"][end:]
            _emit_sentence(sentence)
            state["sentences_sent"] += 1
            if state["sentences_sent"] >= max_sentences:
                state["stop"] = True
                return

    response_text = _voice_llm_stream(user_text, "", on_token=_on_token, voice=voice)

    # 3. Flush remainder (the last sentence may not have a trailing space) ──
    remainder = state["buf"].strip()
    if remainder and state["sentences_sent"] < max_sentences:
        _emit_sentence(remainder)
        state["sentences_sent"] += 1

    send_sse('done', json.dumps({
        "response_text": response_text,
        "voice":         voice,
        "crew_name":     crew_display_name(voice),
    }))
    log.info(f"[stream-voice] complete — {state['sentences_sent']} sentence(s) sent")


def read_memory() -> str:
    try:
        return MEMORY_FILE.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return ""


def build_drives_graph() -> dict:
    """Return drives as root nodes with their immediate children — no This PC hub."""
    nodes, links = [], []
    drives_found = []

    try:
        result = subprocess.run(
            ["wmic", "logicaldisk", "get", "caption,volumename,size,freespace", "/format:csv"],
            capture_output=True, text=True, timeout=10
        )
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line or line.startswith("Node"):
                continue
            parts = line.split(",")
            if len(parts) < 3:
                continue
            caption = parts[1].strip() if len(parts) > 1 else ""
            free    = parts[2].strip() if len(parts) > 2 else "0"
            size    = parts[3].strip() if len(parts) > 3 else "0"
            label   = parts[4].strip() if len(parts) > 4 else ""
            if not caption or not caption.endswith(":"):
                continue
            drive_path = caption + "\\"
            try:
                free_gb = round(int(free) / (1024**3), 1) if free.isdigit() else 0
                size_gb = round(int(size) / (1024**3), 1) if size.isdigit() else 0
                display = f"{caption} {label}" if label else caption
                extra = f"{free_gb}GB free / {size_gb}GB" if size_gb else ""
            except Exception:
                display, extra, free_gb, size_gb = caption, "", 0, 0
            nid = f"drive-{caption.replace(':', '')}"
            nodes.append({
                "id": nid, "label": display, "type": "core",
                "r": 18, "hub": True, "path": drive_path,
                "extra": extra, "free_gb": free_gb, "size_gb": size_gb,
            })
            drives_found.append((nid, drive_path))
    except Exception as e:
        log.warning(f"[DRIVES] {e}")

    if not drives_found:
        nodes.append({"id": "drive-C", "label": "C:", "type": "core", "r": 18, "hub": True, "path": "C:\\"})
        drives_found.append(("drive-C", "C:\\"))

    # Add immediate children of each drive
    for drive_nid, drive_path in drives_found:
        try:
            p = Path(drive_path)
            children = sorted(p.iterdir(), key=lambda x: (x.is_file(), x.name.lower()))[:20]
            for child in children:
                if child.name.startswith('$') or child.name.startswith('.'):
                    continue
                cid = f"{drive_nid}-{child.name}"
                ftype = "folder" if child.is_dir() else "file"
                nodes.append({
                    "id": cid, "label": child.name, "type": ftype,
                    "r": 9 if child.is_dir() else 6,
                    "hub": child.is_dir(), "path": str(child),
                })
                links.append({"source": drive_nid, "target": cid, "w": 1.5})
        except (PermissionError, OSError):
            pass

    return {"nodes": nodes, "links": links}


_bridge_start_time = datetime.datetime.now()
_session_turns = 0   # increments each exchange this session; starts at 0 so the bar fills up
# Per-project CLI subprocess registry, keyed by the same history-key
# (_history_key(project_path)) used for conversation isolation. Lets /stop
# target ONE pane's request without killing concurrent requests in other
# panes — important for saving API credits when the Captain aborts a
# workspace pane while another pane is still streaming.
_active_cli_procs: dict = {}
_active_cli_procs_lock = threading.Lock()

# Last output from each pane's running turn: pane key -> (turn_id, wall time).
# Wall clock on purpose, so time the computer spent asleep counts as silence.
# Set when a turn starts and on every event it streams, removed when it ends.
# /chat_stream reads it to ask before a new message replaces a live reply.
_pane_activity: dict[str, tuple[str, float]] = {}
_LIVE_TURN_QUIET_SECS = 600


def _live_turn_on_pane(key: str) -> dict | None:
    """Report a turn still running in this pane that produced output within
    _LIVE_TURN_QUIET_SECS. A frozen or hung turn (quiet longer than that, for
    example across a sleep) is not reported, so a new message replaces it as
    before. Only CLI turns count: those are the ones a new turn tree-kills."""
    rec = _pane_activity.get(key)
    if not rec:
        return None
    with _active_cli_procs_lock:
        proc = _active_cli_procs.get(key)
    if proc is None:
        return None
    try:
        if proc.poll() is not None:
            return None
    except Exception:
        return None
    quiet = max(0.0, time.time() - rec[1])
    if quiet > _LIVE_TURN_QUIET_SECS:
        return None
    return {"quiet_secs": int(quiet)}


class _PaneLife:
    """Tracks one turn's output time in _pane_activity. Create it on the
    turn's thread after _bind_history(), wrap the turn's sse with tap(), and
    call close() in a finally block."""

    def __init__(self):
        self.key = getattr(_history_state, "key", "")
        self.turn_id = f"{time.time():.6f}-{threading.get_ident()}-{id(self)}"
        self.closed = False
        _pane_activity[self.key] = (self.turn_id, time.time())   # this turn now owns the pane

    def _mine(self) -> bool:
        if self.closed:
            return False
        cur = _pane_activity.get(self.key)
        return cur is None or cur[0] == self.turn_id

    def tap(self, sse):
        def _tapped(event_type, text):
            # Any event counts as life. A replaced turn's late events must not
            # overwrite the record of the turn that replaced it.
            if self._mine():
                _pane_activity[self.key] = (self.turn_id, time.time())
            return sse(event_type, text)
        return _tapped

    def close(self) -> None:
        self.closed = True
        cur = _pane_activity.get(self.key)
        if cur is not None and cur[0] == self.turn_id:
            _pane_activity.pop(self.key, None)

def _cli_spawn_kwargs(posix: bool | None = None) -> dict:
    """Popen keyword arguments for every chat-brain CLI subprocess.
    Windows: no console window. macOS/Linux: a new session, so the child leads
    its own process group and _kill_proc_tree can killpg it cleanly. Without
    it the child shares the bridge's group (the Mac app window starts the
    bridge as a group leader), and killing "the child's group" kills DATA."""
    posix = (os.name != "nt") if posix is None else posix
    if posix:
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def _kill_posix_tree(proc, pid: int) -> None:
    """POSIX half of _kill_proc_tree. killpg only when the child leads a group
    that is NOT the bridge's own; otherwise kill its descendants one by one
    (psutil, when present) and then the child itself."""
    import signal as _signal
    try:
        pgid = os.getpgid(pid)
    except Exception:
        pgid = None
    if pgid is not None and pgid != os.getpgrp():
        os.killpg(pgid, _signal.SIGKILL)
        return
    if pgid is not None:
        log.warning(f"[proc-tree-kill] pid={pid} shares the bridge's process group; "
                    f"killing its tree without killpg")
    if psutil is not None:
        try:
            for child in psutil.Process(pid).children(recursive=True):
                try:
                    child.kill()
                except Exception:
                    pass
        except Exception:
            pass
    proc.kill()


def _kill_proc_tree(proc) -> None:
    """Force-kill a CLI subprocess AND its descendants. claude.exe spawns its
    own child processes (tool runners, MCP servers, Bash subshells, etc.) —
    a plain proc.kill() only takes out the parent, leaving the children to
    keep looping in the background. On Windows we use `taskkill /F /T /PID`
    to walk the tree; on POSIX we killpg the child's own process group (see
    _cli_spawn_kwargs), never the bridge's."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return  # already dead
    except Exception:
        pass
    pid = getattr(proc, "pid", None)
    if pid is None:
        try: proc.kill()
        except Exception: pass
        return
    try:
        if os.name == "nt":
            # /F = force, /T = include child tree. Hide its console window.
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            _OriginalPopen(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                startupinfo=si,
            ).wait(timeout=5)
        else:
            try:
                _kill_posix_tree(proc, pid)
            except Exception:
                proc.kill()
    except Exception as ex:
        log.warning(f"[proc-tree-kill] failed pid={pid}: {ex}")
        try: proc.kill()
        except Exception: pass

def _register_active_proc(proc) -> None:
    """Runner calls this right after spawning its CLI subprocess so /stop
    and the marker backstop can find it by the current thread's project.

    Preemption: if a previous proc is still alive in this pane's slot, it
    means the Captain fired a new turn while the prior turn's claude.exe was
    still looping. Kill the prior tree before replacing the slot — otherwise
    the orphaned process keeps running tools (chrome-cdp, file edits, API
    calls) in the background and burns subscription quota while the new turn
    races against it on the same pane."""
    key = getattr(_history_state, "key", "")
    stale = None
    with _active_cli_procs_lock:
        prior = _active_cli_procs.get(key)
        if prior is not None and prior is not proc:
            try:
                if prior.poll() is None:
                    stale = prior
            except Exception:
                stale = prior
        _active_cli_procs[key] = proc
    if stale is not None:
        # Tag so the post-loop knows this was a deliberate preemption, not an
        # abort/crash — suppresses the "I was unable to generate a response"
        # fallback on the old turn (the new turn now owns the pane).
        setattr(stale, "_preempted", True)
        log.info(f"[preempt] new turn on key={key!r} — killing prior CLI proc tree pid={getattr(stale, 'pid', '?')}")
        _kill_proc_tree(stale)

def _unregister_active_proc(proc) -> None:
    """Idempotent — only removes the entry if it's still ours (handles the
    case where a new request raced in and replaced our slot)."""
    key = getattr(_history_state, "key", "")
    with _active_cli_procs_lock:
        if _active_cli_procs.get(key) is proc:
            _active_cli_procs.pop(key, None)

# ── Active project context ────────────────────────────────
_project_path: str = ""
_project_nodes: list = []   # for frontend tree rendering
_project_text:  str  = ""   # compact text injected into DATA's context

def _active_cwd() -> str:
    """Return the working directory tools/subprocesses should use:
    1. Per-request project path bound by _bind_history() on this thread — so
       a request from pane A runs from pane A's folder even if pane B was
       opened more recently.
    2. The global _project_path (last /project POST or marker) — fallback
       for non-request threads (background tasks, standing orders, etc.).
    3. The Captain's home directory — last resort.
    DATA's own files are accessed by absolute path (the soul tells the model
    where they live), so there's no need to root subprocesses there by default.

    Each candidate is re-validated as a live directory at call time. A project
    folder that was moved/deleted/renamed after it was registered would
    otherwise crash every subprocess with [WinError 267] (ERROR_DIRECTORY);
    instead we fall through to the next candidate, then to home."""
    for candidate in (getattr(_history_state, "project_path", ""), _project_path):
        if candidate and Path(candidate).is_dir():
            return candidate
        if candidate:
            log.warning(f"[cwd] stale project path skipped (not a directory): {candidate!r}")
    return str(Path.home())

_IGNORE_DIRS  = {".git", "node_modules", "__pycache__", ".next", "dist",
                 "build", ".venv", "venv", ".mypy_cache", ".pytest_cache",
                 "coverage", ".cache", "out", ".nuxt"}
_IGNORE_FILES = {".env", ".env.local", ".DS_Store", "Thumbs.db"}
_TEXT_EXTS    = {".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css",
                 ".json", ".md", ".txt", ".yaml", ".yml", ".toml",
                 ".env.example", ".sh", ".bat", ".ps1", ".sql", ".csv",
                 ".xml", ".ini", ".cfg", ".gitignore"}

def _scan_project(root: str, max_depth: int = 4) -> tuple[list, str]:
    """Return (nodes_for_frontend, compact_text_tree_for_context)."""
    root_path = Path(root)
    nodes = []
    lines = [f"PROJECT: {root}"]

    def _walk(path: Path, depth: int, prefix: str):
        if depth > max_depth:
            return
        try:
            entries = sorted(path.iterdir(), key=lambda p: (p.is_file(), p.name.lower()))
        except PermissionError:
            return
        entries = [e for e in entries
                   if not (e.is_dir() and e.name in _IGNORE_DIRS)
                   and e.name not in _IGNORE_FILES
                   and not e.name.startswith(".")
                   and not _is_hidden_system(e)]
        for i, entry in enumerate(entries):
            is_last  = i == len(entries) - 1
            connector = "└─ " if is_last else "├─ "
            child_pfx = prefix + ("   " if is_last else "│  ")
            if entry.is_dir():
                lines.append(f"{prefix}{connector}{entry.name}/")
                nodes.append({"name": entry.name, "path": str(entry), "type": "dir", "depth": depth})
                _walk(entry, depth + 1, child_pfx)
            else:
                size = entry.stat().st_size
                size_str = (f"{size}B" if size < 1024 else
                            f"{size/1024:.1f}KB" if size < 1024*1024 else
                            f"{size/1024/1024:.1f}MB")
                is_text = entry.suffix.lower() in _TEXT_EXTS
                lines.append(f"{prefix}{connector}{entry.name} ({size_str})")
                nodes.append({"name": entry.name, "path": str(entry),
                              "type": "file", "size": size, "readable": is_text, "depth": depth})

    _walk(root_path, 1, "")
    return nodes, "\n".join(lines)

# Live agent status — updated during ask_hermes(), read by GET /status
_agent_status: dict = {"step": "idle", "detail": ""}
_status_lock = threading.Lock()

def _set_status(step: str, detail: str = "") -> None:
    with _status_lock:
        _agent_status["step"]   = step
        _agent_status["detail"] = detail

_TOOL_LABELS = {
    "web_search":      "Searching",
    "web_extract":     "Reading page",
    "read_file":       "Reading",
    "write_file":      "Writing",
    "list_directory":  "Listing",
    "terminal":        "Running",
    "execute_python":  "Running Python",
    "read_clipboard":  "Reading clipboard",
    "write_clipboard": "Writing to clipboard",
    "take_screenshot": "Taking screenshot",
    "remember":        "Saving to memory",
    "recall_memory":   "Reading memory",
    "load_skill":      "Loading skill",
    "desktop_click":           "Clicking",
    "desktop_move":            "Moving cursor",
    "desktop_drag":            "Dragging",
    "desktop_type":            "Typing",
    "desktop_key":             "Pressing keys",
    "desktop_scroll":          "Scrolling",
    "desktop_cursor_position": "Reading cursor",
    "desktop_screen_size":     "Reading screen size",
    "computer":                "Computer use",
    "mail_inboxes":            "Listing inboxes",
    "mail_unread":             "Checking inbox",
    "mail_search":             "Searching mail",
    "mail_read":               "Reading email",
    "mail_draft":              "Drafting email",
    "mail_send":               "Sending email",
    "calendar_list_calendars": "Listing calendars",
    "calendar_list_events":    "Checking calendar",
    "calendar_create_event":   "Creating event",
    "calendar_update_event":   "Updating event",
    "calendar_delete_event":   "Deleting event",
    "calendar_free_busy":      "Checking availability",
    "start_background_job":    "Starting background job",
    "check_background_jobs":   "Checking background jobs",
}

# Crew activity tracker (Crew Deck): which officer is doing what, served
# read-only at GET /crew_activity. Fail-safe: if the module is missing or
# broken, the bridge runs exactly as before and the endpoint reports
# available=false.
try:
    import crew_activity as _crew_mod
    _crew = _crew_mod.TRACKER
    _crew._log = log
except Exception as _crew_err:
    _crew = None
    log.warning(f"[crew] activity tracker unavailable: {_crew_err}")


def build_vitals() -> dict:
    """Return real system vitals for the dashboard."""
    turns = _session_turns                                                          # exchanges this session
    history_pct = min(100, round((len(conversation_history) / MAX_HISTORY) * 100)) if MAX_HISTORY else 0

    memory_bytes = COMPUTER_MEMORY_FILE.stat().st_size if COMPUTER_MEMORY_FILE.exists() else 0
    soul_bytes   = (HERMES_DIR / "SOUL.md").stat().st_size if (HERMES_DIR / "SOUL.md").exists() else 0

    uptime_secs  = int((datetime.datetime.now() - _bridge_start_time).total_seconds())
    uptime_mins  = uptime_secs // 60
    uptime_str   = f"{uptime_mins}m" if uptime_mins < 60 else f"{uptime_mins // 60}h {uptime_mins % 60}m"

    claude_skill_count = sum(
        1 for d in CLAUDE_SKILLS_DIR.iterdir()
        if d.is_dir() and (d / "SKILL.md").exists()
    ) if CLAUDE_SKILLS_DIR.exists() else 0

    active_cfg = PROVIDERS.get(ACTIVE_PROVIDER, {})

    return {
        "model":            active_cfg.get("model", MODEL),
        "provider_id":      ACTIVE_PROVIDER,
        "provider_label":   active_cfg.get("label", ACTIVE_PROVIDER),
        "mode":             BRIDGE_MODE,
        "turns":            turns,
        "max_turns":        MAX_HISTORY,
        "history_pct":      history_pct,
        "memory_bytes":     memory_bytes,
        "memory_kb":        round(memory_bytes / 1024, 1),
        "soul_bytes":       soul_bytes,
        "uptime":           uptime_str,
        "api_tools":        len(TOOLS),
        "claude_skills":    claude_skill_count,
    }


# ══ System Health ═════════════════════════════════════════════════
# Real metrics dressed up as Trek systems. The sidebar widget polls
# /vitals_fast (SSE, sub-second) for the engine gauge + 4 subsystem bars
# and the alert dot. Subsystems are derived from cheap signals:
#
#   Hull Integrity      ← rolling tool success rate (last 20)
#   Shield Efficiency   ← cloudflared tunnel reachability
#   Structural Field    ← free disk space %
#   Inertial Dampeners  ← event-loop lag (sleep drift on sampler thread)
#   Engine Speed          ← composite of CPU + RAM + GPU + token velocity
#   Alert (G/Y/R)       ← worst subsystem, or manual override
#
# Nothing here is load-bearing for correctness — it's vibes. Keep cheap.

_tool_results_window = collections.deque(maxlen=20)   # (name, ok, ts) tuples
_llm_results_window  = collections.deque(maxlen=20)   # bool — last 20 LLM calls succeeded?
_event_loop_lag_ms  = 0.0               # updated by sampler thread
_token_velocity     = collections.deque(maxlen=40)   # (timestamp, char_count) pairs
_gpu_stats_cache    = {"ts": 0.0, "util": 0, "mem_used_mb": 0, "mem_total_mb": 0, "temp_c": 0}
_net_io_prev        = {"ts": 0.0, "sent": 0, "recv": 0}     # for delta computation
_llm_inflight       = 0                 # bumped on stream start, dec'd on end
_last_user_activity = time.time()       # last /chat or /chat_stream POST


def _record_tool_result(name: str, ok: bool) -> None:
    _tool_results_window.append((name, bool(ok), time.time()))


def _record_llm_result(ok: bool) -> None:
    """Called by the chat-stream runner on completion. Drives the Shields gauge."""
    _llm_results_window.append(bool(ok))


def record_stream_chunk(text: str) -> None:
    """Streaming code pushes here so the engine gauge spools up when Data is mid-response.
    Call from /chat_stream or wherever model output text arrives in chunks."""
    if text:
        _token_velocity.append((time.time(), len(text)))


def mark_user_activity() -> None:
    """Bump 'last user heard from' timestamp. Called from chat POST handlers."""
    global _last_user_activity
    _last_user_activity = time.time()


def llm_stream_start() -> None:
    global _llm_inflight
    _llm_inflight += 1


def llm_stream_end() -> None:
    global _llm_inflight
    _llm_inflight = max(0, _llm_inflight - 1)


def _tokens_per_sec() -> float:
    """Chars/sec over the last ~3s of stream chunks, scaled to ~tokens (÷4)."""
    if not _token_velocity:
        return 0.0
    now = time.time()
    recent = [(t, n) for (t, n) in _token_velocity if now - t < 3.0]
    if len(recent) < 2:
        return 0.0
    span = max(0.5, recent[-1][0] - recent[0][0])
    total_chars = sum(n for _, n in recent)
    return (total_chars / span) / 4.0


def _gpu_stats() -> dict:
    """Best-effort NVIDIA GPU snapshot: util %, VRAM used/total in MB, temp °C.
    Returns zeros on any failure (no GPU, no driver, etc). Cached 2s
    so we don't fork nvidia-smi on every SSE tick."""
    now = time.time()
    if now - _gpu_stats_cache["ts"] < 2.0:
        return _gpu_stats_cache
    try:
        out = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=1.5,
        )
        if out.returncode == 0:
            parts = [p.strip() for p in out.stdout.strip().splitlines()[0].split(",")]
            _gpu_stats_cache.update({
                "util":         int(parts[0]),
                "mem_used_mb":  int(parts[1]),
                "mem_total_mb": int(parts[2]),
                "temp_c":       int(parts[3]),
            })
    except Exception:
        _gpu_stats_cache.update({"util": 0, "mem_used_mb": 0, "mem_total_mb": 0, "temp_c": 0})
    _gpu_stats_cache["ts"] = now
    return _gpu_stats_cache


_cpu_temp_cache = {"ts": 0.0, "val": None}
def _cpu_temp() -> float | None:
    """Best-effort CPU temperature in °C. Returns None when unavailable.
    On Windows, psutil.sensors_temperatures() is usually empty unless a
    third-party hardware monitor (OpenHardwareMonitor / LibreHardwareMonitor)
    is running. Linux/macOS typically work out of the box. Cached 5s."""
    now = time.time()
    if now - _cpu_temp_cache["ts"] < 5.0:
        return _cpu_temp_cache["val"]
    val = None
    if psutil and hasattr(psutil, "sensors_temperatures"):
        try:
            temps = psutil.sensors_temperatures() or {}
            # Try a handful of common sensor keys (coretemp = Intel, k10temp = AMD,
            # cpu_thermal = ARM, acpitz = generic ACPI thermal zone).
            for key in ("coretemp", "k10temp", "cpu_thermal", "acpitz"):
                if key in temps and temps[key]:
                    val = float(temps[key][0].current)
                    break
        except Exception:
            val = None
    _cpu_temp_cache["ts"]  = now
    _cpu_temp_cache["val"] = val
    return val


def _net_bps() -> tuple[int, int]:
    """Bytes/sec sent and received since last call. First call seeds the
    baseline and returns 0/0 (no delta available yet)."""
    if not psutil:
        return 0, 0
    try:
        io = psutil.net_io_counters()
    except Exception:
        return 0, 0
    now = time.time()
    if _net_io_prev["ts"] == 0:
        _net_io_prev.update({"ts": now, "sent": io.bytes_sent, "recv": io.bytes_recv})
        return 0, 0
    dt = max(0.05, now - _net_io_prev["ts"])
    sent_bps = max(0, int((io.bytes_sent - _net_io_prev["sent"]) / dt))
    recv_bps = max(0, int((io.bytes_recv - _net_io_prev["recv"]) / dt))
    _net_io_prev.update({"ts": now, "sent": io.bytes_sent, "recv": io.bytes_recv})
    return sent_bps, recv_bps


def _tunnel_healthy() -> bool:
    """Cloudflared tunnel is considered up if tunnel_url.txt exists and is non-empty."""
    f = Path(__file__).parent / "tunnel_url.txt"
    try:
        return f.exists() and bool(f.read_text(encoding="utf-8").strip())
    except Exception:
        return False


def _start_dampeners_sampler() -> None:
    """Background thread: every 250ms, measure sleep drift and stash it.
    Spikes mean the event loop / GIL is being beaten up → 'inertial dampeners' drop."""
    def _loop():
        global _event_loop_lag_ms
        target = 0.25
        while True:
            t0 = time.perf_counter()
            time.sleep(target)
            actual = time.perf_counter() - t0
            drift = max(0.0, (actual - target) * 1000.0)
            # Smooth so the bar doesn't jitter on every GC pause
            _event_loop_lag_ms = (_event_loop_lag_ms * 0.7) + (drift * 0.3)
    threading.Thread(target=_loop, daemon=True, name="dampeners-sampler").start()


_start_dampeners_sampler()


# ── Power Core health (uncached prompt token budget) ──────────
# Treats `used_tokens` (system prompt + history sent on the FIRST request of
# a session, before prompt caching kicks in) as a proxy for engine-core
# integrity. At the captured baseline → 100% health. At 2× baseline → 10%
# health → one-shot breach popup.
_power_core_baseline_tokens   = 0
_power_core_was_above_thresh  = True   # tracks crossings — popup fires once per breach episode
_power_core_popup_pending     = False  # set on crossing; cleared by client /power_core/ack


def _load_power_core_baseline() -> int:
    try:
        if POWER_CORE_BASELINE_FILE.exists():
            return int(json.loads(POWER_CORE_BASELINE_FILE.read_text(encoding="utf-8")).get("baseline_tokens", 0))
    except Exception as e:
        log.warning(f"[engine-core] could not load baseline: {e}")
    return 0


def _save_power_core_baseline(tokens: int) -> None:
    try:
        POWER_CORE_BASELINE_FILE.write_text(
            json.dumps({
                "baseline_tokens": int(tokens),
                "captured_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }, indent=2),
            encoding="utf-8",
        )
    except Exception as e:
        log.warning(f"[engine-core] could not save baseline: {e}")


_power_core_baseline_tokens = _load_power_core_baseline()


def compute_power_core(used_tokens: int) -> dict:
    """Returns the current engine-core readout AND fires the breach popup +
    the breach popup on the rising edge of the 10%-health crossing."""
    global _power_core_baseline_tokens, _power_core_was_above_thresh, _power_core_popup_pending

    # First-ever call snapshots a baseline against current usage.
    if _power_core_baseline_tokens <= 0:
        _power_core_baseline_tokens = max(1, int(used_tokens))
        _save_power_core_baseline(_power_core_baseline_tokens)

    baseline = _power_core_baseline_tokens
    excess = max(0, int(used_tokens) - baseline)
    health = max(0.0, min(100.0, 100.0 - 90.0 * (excess / baseline)))
    breach_threshold_tokens = baseline * 2

    breached = health <= 10.0
    if breached and _power_core_was_above_thresh:
        # Rising-edge crossing — fire the popup.
        _power_core_was_above_thresh = False
        _power_core_popup_pending = True
    if not breached:
        _power_core_was_above_thresh = True

    return {
        "baseline_tokens":  baseline,
        "current_tokens":   int(used_tokens),
        "breach_tokens":    breach_threshold_tokens,
        "health_pct":       round(health, 1),
        "popup_pending":    _power_core_popup_pending,
    }


def power_core_ack() -> None:
    """Client confirmed it showed the breach popup."""
    global _power_core_popup_pending
    _power_core_popup_pending = False


def power_core_reset(used_tokens: int) -> int:
    """Re-snapshot the baseline against current usage (e.g. after a
    memory compaction or skill purge)."""
    global _power_core_baseline_tokens, _power_core_was_above_thresh, _power_core_popup_pending
    _power_core_baseline_tokens = max(1, int(used_tokens))
    _power_core_was_above_thresh = True
    _power_core_popup_pending = False
    _save_power_core_baseline(_power_core_baseline_tokens)
    return _power_core_baseline_tokens


# ── Critical-threshold tracking ────────────────────
# Each metric: (trigger_value, recover_value). Hysteresis prevents
# bouncing — once a breach fires we need value to drop to recover
# before we'll fire again for the same metric.
_CRITICAL_THRESHOLDS = {
    # (trigger, recover) — for "high" direction, breach when value >= trigger
    # and recover when <= recover. For "low" direction, breach when value
    # <= trigger and recover when >= recover.
    "cpu_temp":    (95.0, 85.0),
    "gpu_temp":    (95.0, 85.0),
    "disk":        (95.0, 90.0),    # % used
    # ram and engine_load are deliberately omitted — both routinely sit near
    # 95-100% whenever DATA is working hard (voice models resident, LLM
    # inference, TTS). That is normal operation, not an emergency, so neither
    # is logged as critical. CPU/GPU temp, disk, and battery still do.
    "battery":     (7.0,  15.0),    # ≤7% on battery power
}
_CRITICAL_DIRECTIONS = {
    "battery": "low",   # everything else defaults to "high" (high = bad)
}
_critical_breach_state = {k: False for k in _CRITICAL_THRESHOLDS}


def _check_critical(metric: str, value, label: str, unit: str = "") -> str:
    """Returns a breach reason string if `value` just crossed into the
    critical zone for `metric`, otherwise ''. Manages hysteresis state.
    Direction (high/low = bad) is per-metric via _CRITICAL_DIRECTIONS."""
    if metric not in _CRITICAL_THRESHOLDS or value is None:
        return ""
    trigger, recover = _CRITICAL_THRESHOLDS[metric]
    direction = _CRITICAL_DIRECTIONS.get(metric, "high")
    in_breach = _critical_breach_state[metric]
    if direction == "low":
        crossing  = value <= trigger
        recovered = value >= recover
        cmp_text  = f"<= {trigger:.0f}{unit}"
    else:
        crossing  = value >= trigger
        recovered = value <= recover
        cmp_text  = f">= {trigger:.0f}{unit}"
    if not in_breach and crossing:
        _critical_breach_state[metric] = True
        return f"{label} {value:.0f}{unit} {cmp_text}"
    if in_breach and recovered:
        _critical_breach_state[metric] = False
    return ""


def build_ships_health() -> dict:
    """Sample everything fresh. Cheap enough to call ~2x/sec.
    SSE-streamed by /vitals_fast — the MSD modal pulls heavier one-shot
    metadata (LLM provider, recent tools, etc.) from /msd separately."""
    # ── Raw system metrics ────────────────────────────────────
    cpu_pct = psutil.cpu_percent(interval=None) if psutil else 0.0
    if psutil:
        vm = psutil.virtual_memory()
        ram_pct      = vm.percent
        ram_used_gb  = round(vm.used  / (1024**3), 2)
        ram_total_gb = round(vm.total / (1024**3), 2)
    else:
        ram_pct = 0.0; ram_used_gb = 0.0; ram_total_gb = 0.0

    g = _gpu_stats()
    gpu_pct          = g["util"]
    gpu_mem_used_mb  = g["mem_used_mb"]
    gpu_mem_total_mb = g["mem_total_mb"]
    gpu_temp_c       = g.get("temp_c", 0)
    cpu_temp_c       = _cpu_temp()

    if psutil:
        try:
            du = psutil.disk_usage(str(Path(__file__).resolve().anchor or "/"))
            disk_used_pct = du.percent
            disk_free_gb  = round(du.free  / (1024**3), 1)
            disk_total_gb = round(du.total / (1024**3), 1)
        except Exception:
            disk_used_pct = 0.0; disk_free_gb = 0.0; disk_total_gb = 0.0
    else:
        disk_used_pct = 0.0; disk_free_gb = 0.0; disk_total_gb = 0.0

    net_sent_bps, net_recv_bps = _net_bps()
    tok_per_sec = _tokens_per_sec()

    # Two speed gauges:
    #   • Impulse (sub-light) → CPU activity, shown as % of max capacity
    #   • Engine (FTL)         → pure GPU utilization, scaled to engine factor 0.0–9.0
    # Note: gpu_pct is 0 on systems without an NVIDIA GPU (nvidia-smi absent),
    # so engine will sit at 0.0 in that case.
    impulse = round(min(100.0, cpu_pct), 0)
    # Synthetic "engine load" 0-100% — replaces GPU as the engine-driving
    # signal on boxes without an NVIDIA GPU. Blends:
    #   • CPU activity (half weight — full weight is already Impulse Engines)
    #   • RAM pressure above an idle baseline
    #   • LLM in-flight streams (each adds a hefty kick)
    #   • Token velocity (so generation visibly spins the gauge)
    _ram_pressure = max(0.0, ram_pct - 50.0)            # 0..50 above idle
    _llm_kick     = min(30.0, _llm_inflight * 25.0)     # 0..30
    _tps_kick     = min(20.0, tok_per_sec * 1.0)        # 0..20
    engine_load = min(100.0, cpu_pct * 0.5 + _ram_pressure + _llm_kick + _tps_kick)
    engine = round(min(9.0, (engine_load / 100.0) * 9.0), 1)

    # ── Subsystem health (0..100, higher = better) ────────────
    if _tool_results_window:
        hull = round(100.0 * sum(1 for _, ok, _ in _tool_results_window if ok)
                     / len(_tool_results_window))
    else:
        hull = 100
    # Shields — rolling LLM API success rate (last 20 chat-stream calls).
    # Drops when the model errors / rate-limits / network fails. Defaults to
    # 100 with an empty window (no calls yet).
    # Shield strength is RAM-derived: shields hold full until memory pressure
    # climbs past ~85%, then drain, hitting zero ("shields down") when RAM is
    # maxed. Repurposed from the old LLM-success-rate metric so the Ship's
    # Vitals shield reading reflects something the Captain can feel.
    shield = round(max(0.0, min(100.0, (100.0 - ram_pct) * (100.0 / 15.0))))
    shields_down = shield <= 0
    sif    = round(min(100.0, (100.0 - disk_used_pct) * 5.0))
    damp   = round(max(0.0, 100.0 - (_event_loop_lag_ms / 5.0)))

    # ── Battery (laptops) ───────────────────────────────────
    battery_pct: float | None = None
    battery_plugged: bool | None = None
    if psutil:
        try:
            batt = psutil.sensors_battery()
            if batt is not None:
                battery_pct = round(float(batt.percent), 1)
                battery_plugged = bool(batt.power_plugged)
        except Exception:
            pass

    # ── Critical-threshold logging ──────────────────────────
    # Each check returns a reason string only on the rising-edge tick.
    critical_reasons = []
    for reason in (
        _check_critical("cpu_temp",    cpu_temp_c, "CPU temp",    "°C"),
        _check_critical("gpu_temp",    gpu_temp_c if gpu_temp_c else None, "GPU temp", "°C"),
        _check_critical("disk",        disk_used_pct, "Disk",     "%"),
        # ram + engine_load intentionally NOT checked — both sit near capacity
        # under normal heavy load. The other thresholds
        # (CPU/GPU temp, disk, battery) still apply.
        # Only fire battery alert when ON battery power. If the charger is
        # connected, the captain knows and an alert is just noise. The
        # `None` value when plugged-in short-circuits _check_critical.
        _check_critical(
            "battery",
            battery_pct if (battery_pct is not None and not battery_plugged) else None,
            "Battery", "%",
        ),
    ):
        if reason:
            critical_reasons.append(reason)
    if critical_reasons:
        log.warning(f"[critical] threshold crossed: {'; '.join(critical_reasons)}")

    # Shield is excluded from `worst` — it is RAM-derived and would otherwise
    # peg the ship red whenever memory sits near capacity (normal on this
    # box). Instead, a full shield collapse (RAM maxed) reds the ship itself.
    worst = min(hull, sif, damp)
    if   shields_down:              alert = "red"
    elif worst < 60:                alert = "red"
    elif worst < 90 or shield < 35: alert = "yellow"
    else:                           alert = "green"

    return {
        # Real-time gauges (sparkline-friendly)
        "cpu":   round(cpu_pct, 1),
        "ram":   round(ram_pct, 1),
        "ram_used_gb":      ram_used_gb,
        "ram_total_gb":     ram_total_gb,
        "gpu":              gpu_pct,
        "gpu_mem_used_mb":  gpu_mem_used_mb,
        "gpu_mem_total_mb": gpu_mem_total_mb,
        "gpu_temp_c":       gpu_temp_c,
        "cpu_temp_c":       cpu_temp_c,
        "disk_used_pct":    round(disk_used_pct, 1),
        "disk_free_gb":     disk_free_gb,
        "disk_total_gb":    disk_total_gb,
        "net_in_bps":       net_recv_bps,
        "net_out_bps":      net_sent_bps,
        "tps":              round(tok_per_sec, 1),
        "engine":             engine,
        "impulse":          impulse,
        "engine_load":      round(engine_load, 1),
        "battery_pct":      battery_pct,           # None on desktops
        "battery_plugged":  battery_plugged,
        "llm_inflight":     _llm_inflight,

        # Subsystem health bars (legacy widget still uses these)
        "hull":   hull,
        "shield": shield,
        "shields_down": shields_down,
        "sif":    sif,
        "damp":   damp,
        "alert":  alert,
        # Threshold crossings detected on THIS tick only (hysteresis-gated by
        # _check_critical, so each metric reports once per breach episode).
        # The dashboard persists them for the life of the alert and writes the
        # cause into the activity log.
        "alert_reasons": critical_reasons,
        "tunnel": _tunnel_healthy(),
    }


def build_msd() -> dict:
    """Heavier one-shot snapshot for the MSD modal. Polled ~every 2s
    while the modal is open (not in the 500ms SSE)."""
    now = time.time()
    active_cfg = PROVIDERS.get(ACTIVE_PROVIDER, {}) if 'PROVIDERS' in globals() else {}

    # Memory & context budget — reuse existing helpers where possible
    try:
        mem_stats = build_memory_stats()
    except Exception:
        mem_stats = {}

    memory_bytes = COMPUTER_MEMORY_FILE.stat().st_size if COMPUTER_MEMORY_FILE.exists() else 0

    # Recent tools (last 10, newest first)
    recent_tools = []
    for name, ok, ts in list(_tool_results_window)[-10:][::-1]:
        recent_tools.append({
            "name": name,
            "ok":   ok,
            "ago":  int(now - ts),
        })

    # Standing orders count
    try:
        so_path = Path(__file__).parent.parent / "standing_orders.json"
        so_count = len(json.loads(so_path.read_text(encoding="utf-8"))) if so_path.exists() else 0
    except Exception:
        so_count = 0

    # Voice subsystem snapshot — best-effort, all keys optional
    voice = {}
    try:
        voice["tts"]  = getattr(local_voice, "active_engine", None) or "F5-TTS"
        voice["stt"]  = "Whisper"
        voice["wake"] = "Computer"
    except Exception:
        pass

    uptime_secs = int(now - _bridge_start_time.timestamp()) if hasattr(_bridge_start_time, "timestamp") \
                  else int((datetime.datetime.now() - _bridge_start_time).total_seconds())

    last_activity_secs = int(now - _last_user_activity)

    return {
        "llm": {
            "provider_id":    ACTIVE_PROVIDER,
            "provider_label": active_cfg.get("label", ACTIVE_PROVIDER),
            "model":          active_cfg.get("model", MODEL),
            "inflight":       _llm_inflight,
            "mode":           BRIDGE_MODE,
        },
        "memory": {
            "data_memory_kb":  round(memory_bytes / 1024, 1),
            "memory_tokens":   mem_stats.get("memory_tokens", 0),
            "system_tokens":   mem_stats.get("system_tokens", 0),
            "history_tokens":  mem_stats.get("history_tokens", 0),
            "history_turns":   mem_stats.get("history_turns", 0),
            "max_history_turns": mem_stats.get("max_history_turns", MAX_HISTORY),
            "used_tokens":     mem_stats.get("used_tokens", 0),
            "ceiling_tokens":  mem_stats.get("ceiling_tokens", 0),
            "used_pct":        mem_stats.get("used_pct", 0),
        },
        "power_core": compute_power_core(mem_stats.get("used_tokens", 0)),
        "subsystems": {
            "voice":            voice,
            "standing_orders":  so_count,
            "api_tools":        len(TOOLS),
            "tunnel_url":       (Path(__file__).parent / "tunnel_url.txt").read_text(encoding="utf-8").strip()
                                if (Path(__file__).parent / "tunnel_url.txt").exists() else "",
        },
        "recent_tools": recent_tools,
        "uptime_secs":  uptime_secs,
        "last_user_activity_secs": last_activity_secs,
    }


# ── Context budget: how much of the model's window is being used ──
# Per-model approximate context windows (input tokens). Used to compute the
# remaining headroom shown in the CONTEXT BUDGET sidebar panel.
_MODEL_CONTEXT_WINDOWS = {
    "opus":                  1_000_000,  # tier aliases (alias auto-ride)
    "sonnet":                1_000_000,
    "haiku":                   200_000,
    "fable":                 1_000_000,
    "claude-fable-5-1":      1_000_000,
    "claude-fable-5":        1_000_000,
    "claude-opus-5-5":       1_000_000,
    "claude-opus-5":         1_000_000,
    "claude-opus-4-8":         200_000,
    "claude-opus-4-7":         200_000,  # legacy — kept so older history doesn't NaN the sidebar
    "claude-sonnet-5-5":     1_000_000,
    "claude-sonnet-5":       1_000_000,
    "claude-sonnet-4-6":       200_000,
    "claude-haiku-4-5":        200_000,
    "claude-haiku-4-5-20251001": 200_000,
    "gpt-5":                   400_000,  # legacy — kept so older history doesn't NaN the sidebar
    "gpt-6-astra":             272_000,
    "gpt-6.1-sol":             272_000,
    "gpt-6-sol":               272_000,
    "gpt-6-luna":              272_000,
    "gpt-5.6-sol":             272_000,
    "gpt-5.6-terra":           272_000,
    "gpt-5.6-luna":            272_000,
    "gpt-5.5":                 400_000,
    "gpt-5.4-mini":            400_000,
    "auto-gemini-3":          1_000_000,
    "gemini-2.5-pro":          1_000_000,
    "qwen2.5-coder:7b":         32_768,
    "qwen2.5:3b":               32_768,
}


def _est_tokens(s: str) -> int:
    """Cheap token estimate: ~4 chars/token for English-ish text."""
    return (len(s) + 3) // 4 if s else 0


def build_memory_stats() -> dict:
    """Token-level breakdown of what's currently in the system prompt + history,
    plus headroom remaining against the active model's context window."""
    soul_path   = HERMES_DIR / "SOUL.md"
    soul_text   = soul_path.read_text(encoding="utf-8", errors="replace") if soul_path.exists() else ""
    mem_text    = COMPUTER_MEMORY_FILE.read_text(encoding="utf-8", errors="replace") if COMPUTER_MEMORY_FILE.exists() else ""

    # The full assembled system prompt as the bridge would send it this turn.
    try:
        full_soul = _load_soul(mode="api")
    except Exception:
        full_soul = soul_text + "\n\n" + mem_text  # fallback estimate

    # Tokens that hit the wire for the last-20-turn rolling window
    history_chars = 0
    for m in conversation_history[-MAX_HISTORY:]:
        c = m.get("content", "")
        if isinstance(c, str):
            history_chars += len(c)
        elif isinstance(c, list):  # tool-use / multi-block content
            for block in c:
                if isinstance(block, dict):
                    history_chars += len(json.dumps(block))

    soul_tokens    = _est_tokens(soul_text)
    memory_tokens  = _est_tokens(mem_text)
    system_tokens  = _est_tokens(full_soul)
    history_tokens = (history_chars + 3) // 4

    # Extras the system prompt picks up beyond raw SOUL+memory (skills manifest,
    # runtime config, marker docs, etc.) — useful to surface separately.
    extras_tokens  = max(0, system_tokens - soul_tokens - memory_tokens)

    used_tokens    = system_tokens + history_tokens
    active_cfg     = PROVIDERS.get(ACTIVE_PROVIDER, {})
    model_id       = active_cfg.get("model", MODEL)
    ceiling        = _MODEL_CONTEXT_WINDOWS.get(model_id, 200_000)
    reply_budget   = MAX_TOKENS
    headroom       = max(0, ceiling - used_tokens - reply_budget)
    used_pct       = round(min(100, (used_tokens / ceiling) * 100), 1) if ceiling else 0

    history_path = HISTORY_FILE if "HISTORY_FILE" in globals() else None
    history_disk_bytes = history_path.stat().st_size if (history_path and history_path.exists()) else 0

    return {
        "model":             model_id,
        "ceiling_tokens":    ceiling,
        "reply_budget":      reply_budget,
        "system_tokens":     system_tokens,
        "soul_tokens":       soul_tokens,
        "memory_tokens":     memory_tokens,
        "extras_tokens":     extras_tokens,
        "history_tokens":    history_tokens,
        "history_turns":     len(conversation_history),
        "max_history_turns": MAX_HISTORY,
        "used_tokens":       used_tokens,
        "used_pct":          used_pct,
        "headroom_tokens":   headroom,
        "memory_bytes":      COMPUTER_MEMORY_FILE.stat().st_size if COMPUTER_MEMORY_FILE.exists() else 0,
        "soul_bytes":        soul_path.stat().st_size if soul_path.exists() else 0,
        "history_disk_bytes": history_disk_bytes,
    }


# ── Memory compaction ──────────────────────────────────────
# Auto-rewrite of COMPUTER_MEMORY.md when it gets bloated. Ships redundant entries,
# merges related items, drops one-off scratchpad notes that no longer matter.
# Triggered automatically when memory crosses MEMORY_COMPACT_THRESHOLD tokens,
# rate-limited by MEMORY_COMPACT_COOLDOWN to prevent thrashing on the wire.

MEMORY_COMPACT_THRESHOLD = 5000   # tokens; auto-fire above this (lowered from 8000 — keeps system prompt leaner between compactions)
MEMORY_COMPACT_COOLDOWN  = 6 * 3600  # 6 hours between auto-runs
_last_memory_compact = 0.0          # unix epoch of last successful compaction
_memory_compact_lock = threading.Lock()


def _compact_memory_file() -> dict:
    """Ask Claude to rewrite COMPUTER_MEMORY.md into a tighter version.
    Prefers the Claude CLI (subscription, free per request) over the API.
    Returns {ok, before_tokens, after_tokens, saved_tokens, backup_path}."""
    if not COMPUTER_MEMORY_FILE.exists():
        return {"ok": False, "error": "COMPUTER_MEMORY.md does not exist"}

    original = COMPUTER_MEMORY_FILE.read_text(encoding="utf-8", errors="replace")
    before_tokens = _est_tokens(original)

    instructions = (
        "Rewrite the following Computer memory file MORE TIGHTLY "
        "without losing meaning. Merge duplicates, drop stale scratchpad "
        "notes, collapse verbose entries into single sentences. Keep section "
        "headings. Preserve every long-lived fact, preference, or "
        "instruction.\n\n"
        "CRITICAL OUTPUT RULES — read carefully, failure here destroys "
        "the Captain's memory:\n"
        "1. Output ONLY the rewritten markdown file content. The very FIRST "
        "character of your response must be the first character of the new "
        "file (e.g. `#` or `###`). DO NOT begin with prose like 'Done.', "
        "'Here is', 'I have rewritten', 'Key changes', or any meta-commentary.\n"
        "2. DO NOT include a changelog, summary of changes, or description of "
        "what you removed/merged. The Captain reads the file directly — any "
        "preamble overwrites real memory.\n"
        "3. DO NOT wrap the output in code fences (```markdown ... ```).\n"
        "4. The output MUST preserve every `### [` heading and every standing "
        "order. If you cannot fit everything within the token budget, return "
        "the original file UNCHANGED rather than truncating.\n"
        "5. The output should be roughly 60-95% of the original size. A "
        "drastic cut (under 50%) means you have lost real information and "
        "will be rejected.\n"
        "6. VERBATIM PRESERVATION — the following content MUST be reproduced "
        "CHARACTER-FOR-CHARACTER. You may NOT paraphrase, polish, summarize, "
        "translate, correct grammar, fix spelling, modernize phrasing, or "
        "alter punctuation/capitalization inside these. You may only trim "
        "the surrounding meta-prose AROUND them.\n"
        "   a. Anything inside a markdown blockquote (lines starting with "
        "`>`) — these are direct quotes from the Captain or a teacher.\n"
        "   b. Anything wrapped in *italics with an asterisk* inside a "
        "section labeled 'voice', 'voice primer', 'speaker voice', "
        "'teaching', 'quotes', 'verbatim', 'primer', or 'monologue'.\n"
        "   c. Anything inside backticks (`like this`) — proper nouns, "
        "filenames, IDs, mantras, command strings.\n"
        "   d. Anything the Captain has explicitly marked as 'verbatim', "
        "'do not edit', 'preserve voice', 'do not paraphrase', 'his words', "
        "'her words', 'my words exactly', or similar.\n"
        "   e. Mantras, sacred phrases, and lineage terms in Sanskrit, "
        "Hebrew, Telugu, Latin, or any non-English script — even when not "
        "explicitly quoted.\n"
        "   f. Any section whose heading contains the words 'voice', "
        "'primer', 'monologue', 'quotes', 'verbatim', 'soul', 'mission "
        "statement', 'mantras', 'lineage', or 'teaching' must have its "
        "body content preserved verbatim. You may only trim purely "
        "structural prose (e.g. table-of-contents lines, redundant "
        "section dividers).\n"
        "   If you are uncertain whether a passage is verbatim, default to "
        "preserving it character-for-character. The cost of keeping too "
        "much voice is zero; the cost of paraphrasing the Captain's words "
        "or a teacher's words is catastrophic.\n\n"
        "--- ORIGINAL BELOW ---\n\n"
        f"{original}"
    )

    log.info(f"[COMPACT] starting — before={before_tokens} tok")

    new_text = ""
    error_details = ""

    # ── 1st choice: Claude CLI (subscription, no per-token cost) ─────
    # ANTHROPIC_API_KEY MUST be stripped from the environment: with it set the
    # claude CLI bills the metered API (which has no credit → exit 1); without
    # it the CLI uses the subscription OAuth token. This is the same trick the
    # chat CLI runners (ask_hermes_cli / ask_hermes_cli_stream) rely on.
    # Do NOT fall back to bare "claude" — PATH resolves it to the Claude Desktop
    # launcher when only the desktop app is installed (GUI + DEP0169). "" means
    # the CLI is absent; skip the CLI path and let the API/other fallback handle it.
    cli = _provider_executable("claude-cli")
    try:
        if not cli:
            raise FileNotFoundError("Claude Code CLI not installed (refusing to launch Claude Desktop)")
        cli_env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        cli_env["NODE_OPTIONS"] = (cli_env.get("NODE_OPTIONS", "") + " --no-deprecation").strip()
        # Opus over Sonnet here: compaction is rare (a few times/month) but the
        # cost of a bad rewrite is catastrophic (lost persistent memory). Opus
        # is materially better at multi-rule instruction following and verbatim
        # preservation. Pennies per run beats losing years of context.
        proc = subprocess.run(
            [cli, "--print", "--output-format", "text",
             "--model", OPUS_ALIAS,
             "--dangerously-skip-permissions"],
            input=instructions, text=True, encoding="utf-8", errors="replace",
            capture_output=True, timeout=600, env=cli_env,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            new_text = proc.stdout.strip()
            log.info(f"[COMPACT] CLI returned {len(new_text)} chars")
        else:
            error_details = (f"CLI exit={proc.returncode} "
                             f"stderr={proc.stderr[:200]!r} stdout={proc.stdout[:160]!r}")
            log.warning(f"[COMPACT] CLI fell short: {error_details}")
    except Exception as e:
        error_details = f"CLI exception: {e}"
        log.warning(f"[COMPACT] {error_details}")

    # API fallback removed by Captain order (2026-05-30) — no pay-per-token
    # path is allowed. If the subscription CLI fails, compaction returns an
    # error and the Captain re-runs after fixing the CLI.
    if not new_text:
        return {"ok": False, "error": f"CLI compaction failed ({error_details}). API fallback is disabled by Captain order — fix the CLI and retry."}

    # Defensive: strip code fences the LLM sometimes wraps even when told not to.
    for prefix in ("```markdown\n", "```md\n", "```\n"):
        if new_text.startswith(prefix):
            new_text = new_text[len(prefix):]
            if new_text.rstrip().endswith("```"):
                new_text = new_text.rstrip()[:-3].rstrip()
            break

    # Defensive: detect and refuse meta-preamble bleed. The 2026-05-27 incident:
    # the LLM emitted "Done. The file is rewritten. Key changes made: ..." and
    # then ONLY the trailing two sections, dropping ~70% of the file. Any of
    # these phrases in the first 800 chars means the LLM is talking about the
    # file instead of being the file — refuse and keep the original.
    preamble_signatures = (
        "done. the file",
        "here is the rewritten",
        "here's the rewritten",
        "i have rewritten",
        "i've rewritten",
        "key changes made",
        "key changes:",
        "summary of changes",
        "changes made:",
        "the file is rewritten",
        "rewritten version",
    )
    head_lower = new_text[:800].lower()
    for sig in preamble_signatures:
        if sig in head_lower:
            log.warning(f"[COMPACT] preamble signature {sig!r} detected — refusing to write")
            return {"ok": False, "error": f"compaction emitted meta-preamble ({sig!r}); refusing to overwrite"}

    # Defensive: the rewritten file MUST start with a markdown heading. Real
    # content in this file always opens with `### [` or `# `. Anything else
    # (prose, bullet list, paragraph) means the LLM lost the plot.
    first_line = next((ln.strip() for ln in new_text.splitlines() if ln.strip()), "")
    if not (first_line.startswith("### [") or first_line.startswith("## ") or first_line.startswith("# ")):
        log.warning(f"[COMPACT] first non-blank line is not a heading: {first_line[:120]!r} — refusing to write")
        return {"ok": False, "error": "compaction output does not start with a heading"}

    if not new_text or len(new_text) < 100:
        return {"ok": False, "error": "compaction returned suspiciously empty content"}

    # Safety: never let compaction inflate the file. If it grew, refuse.
    after_tokens = _est_tokens(new_text)
    if after_tokens >= before_tokens:
        log.warning(f"[COMPACT] LLM returned a LARGER file ({after_tokens} >= {before_tokens}) — refusing to write")
        return {"ok": False, "error": "compaction did not reduce size",
                "before_tokens": before_tokens, "after_tokens": after_tokens}

    # Safety: refuse catastrophic shrinkage. A healthy compaction trims 10-40%.
    # Anything below 50% of the original means the LLM dropped real content —
    # this is what happened on 2026-05-27 (8 KB out of 25 KB = 32%, lost the
    # entire Captain identity / projects / calendar / bridge crew sections).
    MIN_RETAINED_RATIO = 0.50
    ratio = after_tokens / max(1, before_tokens)
    if ratio < MIN_RETAINED_RATIO:
        log.warning(f"[COMPACT] catastrophic shrinkage: {after_tokens}/{before_tokens} = {ratio:.0%} (floor {MIN_RETAINED_RATIO:.0%}) — refusing to write")
        return {"ok": False, "error": f"compaction shrank too aggressively ({ratio:.0%} of original); refusing — file likely lost real content",
                "before_tokens": before_tokens, "after_tokens": after_tokens}

    # Safety: ensure section-heading count did not collapse. If the rewrite
    # dropped more than half the `### [` section headings, real categories of
    # memory were lost.
    orig_headings = original.count("\n### [") + (1 if original.startswith("### [") else 0)
    new_headings  = new_text.count("\n### [") + (1 if new_text.startswith("### [") else 0)
    if orig_headings >= 6 and new_headings < orig_headings * 0.5:
        log.warning(f"[COMPACT] heading collapse: {new_headings}/{orig_headings} `### [` sections — refusing to write")
        return {"ok": False, "error": f"compaction lost too many sections ({new_headings}/{orig_headings} retained); refusing"}

    # Safety: verbatim blockquote preservation. Lines starting with `>` are
    # direct quotes (Captain's Divine Mission, Swami Kaleshwara teachings,
    # etc.) and MUST survive compaction character-for-character. If the
    # rewrite dropped more than 10% of the blockquote line count, the LLM
    # paraphrased what it was told to preserve verbatim.
    def _quote_lines(text: str) -> list[str]:
        return [ln.rstrip() for ln in text.splitlines() if ln.lstrip().startswith(">")]
    orig_quotes = _quote_lines(original)
    new_quotes  = _quote_lines(new_text)
    if orig_quotes:
        retention = len(new_quotes) / len(orig_quotes)
        if retention < 0.90:
            log.warning(f"[COMPACT] verbatim blockquote loss: {len(new_quotes)}/{len(orig_quotes)} lines ({retention:.0%}) — refusing")
            return {"ok": False,
                    "error": f"compaction dropped verbatim blockquote content ({len(new_quotes)}/{len(orig_quotes)} `>` lines retained); refusing"}
        # Also check that each surviving quote line appears verbatim — the
        # LLM may keep the count but paraphrase the contents. Sample-check
        # by requiring at least 80% of the original quote lines to appear
        # byte-identical somewhere in the new file.
        orig_set = set(orig_quotes)
        new_set  = set(new_quotes)
        identical = len(orig_set & new_set)
        if identical < len(orig_set) * 0.80:
            log.warning(f"[COMPACT] verbatim blockquote text mutated: {identical}/{len(orig_set)} unique lines matched — refusing")
            return {"ok": False,
                    "error": f"compaction paraphrased verbatim blockquote content ({identical}/{len(orig_set)} unique `>` lines unchanged); refusing"}

    # Snapshot before overwriting so the Captain can roll back if needed.
    backup_dir = PROJECT_DIR / "Backups"
    backup_dir.mkdir(exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S")
    backup_path = backup_dir / f"COMPUTER_MEMORY_{stamp}.md.bak"
    backup_path.write_text(original, encoding="utf-8")
    COMPUTER_MEMORY_FILE.write_text(new_text, encoding="utf-8")

    global _last_memory_compact
    _last_memory_compact = time.time()

    log.info(f"[COMPACT] {before_tokens} → {after_tokens} tok  (saved {before_tokens - after_tokens}); backup={backup_path.name}")
    return {
        "ok":              True,
        "before_tokens":   before_tokens,
        "after_tokens":    after_tokens,
        "saved_tokens":    before_tokens - after_tokens,
        "backup_path":     str(backup_path),
    }


def _maybe_auto_compact_memory() -> None:
    """Fire-and-forget auto-compaction when memory gets bloated. Called from
    chat handlers after each turn. Cheap fast-path when below threshold."""
    try:
        if not COMPUTER_MEMORY_FILE.exists():
            return
        size = COMPUTER_MEMORY_FILE.stat().st_size
        # 4 chars/token, so 8000 tokens ≈ 32000 bytes — fast pre-check w/o re-reading
        if size < MEMORY_COMPACT_THRESHOLD * 4:
            return
        if time.time() - _last_memory_compact < MEMORY_COMPACT_COOLDOWN:
            return
        if not _memory_compact_lock.acquire(blocking=False):
            return  # another compaction already in flight
        def _bg():
            try:
                result = _compact_memory_file()
                if result.get("ok"):
                    log.info(f"[COMPACT-AUTO] saved {result['saved_tokens']} tok")
                else:
                    log.warning(f"[COMPACT-AUTO] skipped: {result.get('error')}")
            finally:
                _memory_compact_lock.release()
        threading.Thread(target=_bg, daemon=True).start()
    except Exception as e:
        log.exception(f"[COMPACT-AUTO] guard failed: {e}")


# ── Neural brain graph ────────────────────────────────
def build_neural_graph() -> dict:
    """Build a semantic graph of Data's actual brain files for the neural visualiser."""
    nodes, links = [], []

    def node(id, label, type_, r, hub=False, path="", extra=None):
        n = {"id": id, "label": label, "type": type_, "r": r, "hub": hub}
        if path: n["path"] = path
        if extra: n.update(extra)
        nodes.append(n)

    def link(src, tgt, w=1.0):
        links.append({"source": src, "target": tgt, "w": w})

    # ── Core ─────────────────────────────────────────────
    node("core", "NEURAL CORE", "core", 24, hub=True)

    # ── Identity ─────────────────────────────────────────
    node("hub-identity", "IDENTITY", "core", 16, hub=True)
    link("core", "hub-identity", 2.5)
    soul = HERMES_DIR / "SOUL.md"
    if soul.exists():
        node("soul-md", "Data — SOUL.md", "memory", 12, path=str(soul),
             extra={"size": soul.stat().st_size})
        link("hub-identity", "soul-md", 1.8)
    # The main-channel computer soul — the identity driving this very chat.
    soul_computer = HERMES_DIR / "SOUL_COMPUTER.md"
    if soul_computer.exists():
        node("soul-computer-md", "SOUL_COMPUTER.md", "memory", 11,
             path=str(soul_computer), extra={"size": soul_computer.stat().st_size})
        link("hub-identity", "soul-computer-md", 1.8)

    # ── Memory Banks ─────────────────────────────────────
    node("hub-memory", "MEMORY BANKS", "memory", 16, hub=True)
    link("core", "hub-memory", 2.5)
    mem_files = [
        ("data-memory",   "COMPUTER_MEMORY.md",         COMPUTER_MEMORY_FILE),
        ("hermes-mem",    "MEMORY.md",                 HERMES_DIR / "memories" / "MEMORY.md"),
        ("user-profile",  "USER.md",                   HERMES_DIR / "memories" / "USER.md"),
        ("convo-log",     "conversation_history.json", HISTORY_FILE),
        # Permanent archive of every turn ever heard (one JSON object per line).
        # Source of truth for the searchable recall index.
        ("convo-archive", "conversation_archive.jsonl", CONVERSATION_ARCHIVE_FILE),
        # The searchable index itself — keyword (FTS5) + semantic (Ollama
        # embeddings). Search hits cross conversations, memory, briefings, orders.
        ("recall-index",  "recall_index.db",            RECALL_INDEX_DB),
    ]
    # Surface live row count on the recall-index node so the captain can see
    # at a glance how much Data has indexed.
    recall_extra = {}
    if RECALL_INDEX_DB.exists():
        try:
            import sqlite3 as _sql3
            _c = _sql3.connect(str(RECALL_INDEX_DB))
            recall_extra["row_count"] = _c.execute("SELECT COUNT(*) FROM items").fetchone()[0]
            recall_extra["by_source"] = {
                src: cnt for src, cnt in _c.execute(
                    "SELECT source, COUNT(*) FROM items GROUP BY source")
            }
            _c.close()
        except Exception:
            pass
    # Archive line count is a useful "how many turns have we ever logged" stat.
    archive_extra = {}
    if CONVERSATION_ARCHIVE_FILE.exists():
        try:
            with open(CONVERSATION_ARCHIVE_FILE, "r", encoding="utf-8", errors="replace") as _af:
                archive_extra["turn_count"] = sum(1 for _ in _af)
        except Exception:
            pass
    for nid, label, p in mem_files:
        if p.exists():
            ftype = "memory" if label.endswith(".md") else "system"
            extra = {"size": p.stat().st_size,
                     "modified": datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")}
            if nid == "recall-index": extra.update(recall_extra)
            if nid == "convo-archive": extra.update(archive_extra)
            node(nid, label, ftype, 10, path=str(p), extra=extra)
            link("hub-memory", nid, 1.5)

    # ── Skill Matrix ─────────────────────────────────────
    # Two library folders feed the matrix:
    #   • Hermes skills      → ~/AppData/Local/hermes/skills/   (category-grouped)
    #   • Claude Code skills → ~/.claude/skills/                (flat)
    # Each library is its own hub node carrying the folder path so the Captain
    # can click straight through to the directory on disk.
    node("hub-skills", "SKILL MATRIX", "skill", 16, hub=True)
    link("core", "hub-skills", 2.5)

    # Hermes skills library (category-grouped)
    if SKILLS_DIR.exists():
        hermes_cat_dirs = [d for d in sorted(SKILLS_DIR.iterdir())
                           if d.is_dir() and not d.name.startswith(".")
                           and any(s.is_dir() for s in d.iterdir())]
        hermes_skill_total = sum(
            sum(1 for s in c.iterdir() if s.is_dir()) for c in hermes_cat_dirs
        )
        node("lib-hermes-skills", "HERMES SKILLS", "skill", 13, hub=True,
             path=str(SKILLS_DIR),
             extra={"skill_count": hermes_skill_total,
                    "category_count": len(hermes_cat_dirs),
                    "library": "hermes"})
        link("hub-skills", "lib-hermes-skills", 1.6)
        for cat_dir in hermes_cat_dirs:
            skills = [s for s in cat_dir.iterdir() if s.is_dir()]
            cat_id = f"cat-{cat_dir.name}"
            node(cat_id, cat_dir.name.replace("-", " ").upper(), "skill", 9,
                 hub=True, path=str(cat_dir),
                 extra={"skill_count": len(skills), "category": cat_dir.name})
            link("lib-hermes-skills", cat_id, 1.1)

    # Claude Code skills library (flat layout — SKILL.md uppercase).
    # Each skill folder is expanded as its own node under the library hub so the
    # graph reflects the full inventory, matching how Hermes categories fan out.
    if CLAUDE_SKILLS_DIR.exists():
        cc_skills = sorted(
            (d for d in CLAUDE_SKILLS_DIR.iterdir()
             if d.is_dir() and (d / "SKILL.md").exists()),
            key=lambda d: d.name.lower(),
        )
        if cc_skills:
            node("lib-claude-skills", "CLAUDE CODE SKILLS", "skill", 13, hub=True,
                 path=str(CLAUDE_SKILLS_DIR),
                 extra={"skill_count": len(cc_skills),
                        "library": "claude-code"})
            link("hub-skills", "lib-claude-skills", 1.6)
            for skill_dir in cc_skills:
                sid = f"cc-skill-{skill_dir.name}"
                node(sid, skill_dir.name.replace("-", " ").upper(), "skill", 6,
                     path=str(skill_dir),
                     extra={"category": "claude-code", "skill": skill_dir.name})
                link("lib-claude-skills", sid, 0.9)

    # ── Operational Core ─────────────────────────────────
    node("hub-ops", "OPERATIONAL", "system", 14, hub=True)
    link("core", "hub-ops", 2.0)
    op_files = [
        ("bridge-py",  "bridge_server.py", Path(__file__).resolve()),
        ("app-js",     "app.js",           Path(__file__).parent / "app.js"),
        ("index-html", "index.html",       Path(__file__).parent / "index.html"),
    ]
    for nid, label, p in op_files:
        if p.exists():
            node(nid, label, "skill", 9, path=str(p),
                 extra={"size": p.stat().st_size})
            link("hub-ops", nid, 1.3)

    # ── Agent Crew ──────────────────────────────────────
    # Subagent identity files at ~/.claude/agents/. Each .md is both a
    # spawnable sub-agent (subagent_type) and a dispatchable specialist the
    # Captain manages from the matrix — the node carries the path so a click
    # opens the dossier on disk. Nodes appear only for files that exist.
    node("hub-crew", "AGENT CREW", "crew", 16, hub=True)
    link("core", "hub-crew", 2.5)
    crew_dir = Path.home() / ".claude" / "agents"
    crew_files = [
        ("crew-atlas",    "atlas.md",    "ARCHITECT — SPEC, PLAN & STRATEGY"),
        ("crew-forge",    "forge.md",    "BUILDER — IMPLEMENT & ORCHESTRATE"),
        ("crew-vector",   "vector.md",   "REVIEWER — CODE REVIEW"),
        ("crew-sentinel", "sentinel.md", "SECURITY — THREATS & HARDENING"),
        ("crew-probe",    "probe.md",    "ENGINEER — TEST, DEBUG & PERFORMANCE"),
        ("crew-relay",    "relay.md",    "OPERATIONS — DEVOPS & INFRASTRUCTURE"),
        ("crew-echo",     "echo.md",     "COUNSELOR — REFLECTION"),
        ("crew-pulse",    "pulse.md",    "COACH — HEALTH & WELLNESS"),
        ("crew-sage",     "sage.md",     "ADVISOR — SECOND OPINION & THE LONG VIEW"),
        ("crew-scout",    "scout.md",    "DRAFTER — CONTENT & QUICK BUILDS"),
    ]
    for nid, fname, role in crew_files:
        p = crew_dir / fname
        if p.exists():
            node(nid, fname, "crew", 11, path=str(p),
                 extra={"size": p.stat().st_size,
                        "modified": datetime.datetime.fromtimestamp(
                            p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "role": role})
            link("hub-crew", nid, 1.6)

    # ── Cross-links for visual richness ──────────────────
    # Only link nodes that actually exist — on a fresh install SOUL.md /
    # COMPUTER_MEMORY.md may be absent, and a dangling link id crashes the
    # frontend's d3.forceLink (everything then piles up in the center).
    _ids = {n["id"] for n in nodes}
    if "soul-md" in _ids and "hub-ops" in _ids:
        links.append({"source": "soul-md",    "target": "hub-ops",    "w": 0.4})
    if "data-memory" in _ids and "hub-identity" in _ids:
        links.append({"source": "data-memory", "target": "hub-identity", "w": 0.4})
    if "hub-crew" in _ids and "hub-skills" in _ids:
        # The crew are dispatched as skills/slash-commands.
        links.append({"source": "hub-crew", "target": "hub-skills", "w": 0.4})
    # Belt-and-suspenders: drop any other dangling link
    links = [l for l in links if l["source"] in _ids and l["target"] in _ids]

    return {"nodes": nodes, "links": links}


def build_skills_full() -> dict:
    """Return all Hermes skill categories and their skills, plus a synthetic
    'claude-code' category for the flat Claude Code skill folder."""
    categories = []
    if SKILLS_DIR.exists():
        for cat_dir in sorted(SKILLS_DIR.iterdir()):
            if not cat_dir.is_dir() or cat_dir.name.startswith("."):
                continue
            skills = []
            for skill_dir in sorted(cat_dir.iterdir()):
                if not skill_dir.is_dir():
                    continue
                skill_path = skill_dir / "skill.md"
                desc = ""
                if skill_path.exists():
                    for line in skill_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                        if line.startswith("description:"):
                            desc = line.partition(":")[2].strip().strip('"')
                            break
                skills.append({
                    "name":          skill_dir.name,
                    "display":       skill_dir.name.replace("-", " ").title(),
                    "description":   desc,
                    "has_skill_md":  skill_path.exists(),
                    "path":          str(skill_dir),
                })
            if not skills:
                continue
            cat_desc_file = cat_dir / "DESCRIPTION.md"
            cat_desc = ""
            if cat_desc_file.exists():
                cat_desc = cat_desc_file.read_text(encoding="utf-8", errors="ignore").strip()[:300]
            categories.append({
                "name":        cat_dir.name,
                "display":     cat_dir.name.replace("-", " ").title(),
                "skill_count": len(skills),
                "description": cat_desc,
                "skills":      skills,
                "path":        str(cat_dir),
            })

    # Synthetic "claude-code" category — flat folder, SKILL.md is uppercase.
    if CLAUDE_SKILLS_DIR.exists():
        cc_skills = []
        for skill_dir in sorted(CLAUDE_SKILLS_DIR.iterdir()):
            if not skill_dir.is_dir() or skill_dir.name.startswith("."):
                continue
            skill_path = skill_dir / "SKILL.md"
            desc = _extract_skill_description(skill_path) if skill_path.exists() else ""
            cc_skills.append({
                "name":          skill_dir.name,
                "display":       skill_dir.name.replace("-", " ").title(),
                "description":   desc,
                "has_skill_md":  skill_path.exists(),
                "path":          str(skill_dir),
            })
        if cc_skills:
            categories.append({
                "name":        "claude-code",
                "display":     "Claude Code",
                "skill_count": len(cc_skills),
                "description": "Native Claude Code skills (~/.claude/skills/). Flat layout, SKILL.md uppercase.",
                "skills":      cc_skills,
                "path":        str(CLAUDE_SKILLS_DIR),
            })

    return {"categories": categories}


def _is_network_path(value) -> bool:
    r"""True for a network share or device path (\\host\share, //host/share,
    \\?\UNC\..., \\.\pipe\..., file:). Even checking whether one exists
    makes Windows sign in to that server and hand over this account's password
    hash. Long-path forms of a local drive (\\?\C:\...) and WSL are local."""
    t = str(value or "").strip().strip('"').replace("\\", "/")
    if t.lower().startswith("file:"):
        return True
    if not t.startswith("//"):
        return False
    low = t.lower()
    if re.match(r"^//[?.]/[a-z]:(/|$)", low) or low.startswith(("//wsl$/", "//wsl.localhost/")):
        return False
    return True


def _query_has_network_path(raw_path: str) -> bool:
    """True when any query value in a request path is a network path. An
    <img> in a model's reply can send a GET with no click, so every GET route
    that takes a path is covered here before it touches the filesystem."""
    try:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw_path).query)
    except Exception:
        return False
    return any(_is_network_path(v) for vals in qs.values() for v in vals)


# ── HTTP handler ──────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        pass  # suppress access logs

    def send_cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_cors()
        self.end_headers()

    def _check_auth(self) -> bool:
        """Remote requests always require a key; local setup stays on loopback."""
        if remote_access.authorized(self, REMOTE_ACCESS, DATA_BRIDGE_TOKEN):
            return True
        # 401 — frontend prompts for token + retries
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_cors()
        self.end_headers()
        self.wfile.write(b'{"error":"auth_required"}')
        return False

    # ── In-chat console ──────────────────────────────────────────────────────
    # Runs ONLY the allowlisted sign-in / status / install commands defined in
    # cli_console.parse_command. Even so, it executes programs on the buyer's
    # PC, so every request must pass _console_gate:
    #   • TCP peer is loopback (not a LAN client when LCARS_BIND_HOST=0.0.0.0);
    #   • no proxy / tunnel headers (cloudflared connects from 127.0.0.1 too, so
    #     loopback alone does NOT rule out a remote phone via the tunnel);
    #   • Host is this bridge on localhost (defeats DNS rebinding);
    #   • Origin, when sent, is the dashboard itself (the bridge replies CORS *,
    #     so without this any web page the buyer visits could call it).
    _CONSOLE_PROXY_HEADERS = ("Cf-Connecting-Ip", "Cf-Ray", "Cdn-Loop", "X-Forwarded-For",
                              "X-Forwarded-Host", "X-Real-Ip", "Forwarded", "Via")

    def _dashboard_gate(self) -> str:
        """'' if this request came from the DATA dashboard page itself.

        The bridge answers `Access-Control-Allow-Origin: *` and does not require
        a JSON content type, so without this ANY page the Captain happens to
        have open can POST here. That matters for the account routes in
        particular: the nickname saved through them is interpolated into Data's
        system prompt on every turn, so a drive-by write is prompt injection
        against an agent holding shell, file and mail tools.

        Three checks, cheapest first:
          - X-Data-Request cannot be set cross-origin without a preflight, and
            do_OPTIONS does not list it in Access-Control-Allow-Headers, so the
            request never leaves the attacking tab;
          - Sec-Fetch-Site names the relationship outright in modern browsers;
          - Origin must match the Host actually addressed.
        Host is deliberately NOT pinned to localhost, so the dashboard keeps
        working over the Captain's own tunnel, where the page and the bridge
        share one origin. Off the loopback names a shared secret is required —
        exposing the bridge that way already demands one — which is what stops
        a hostname the attacker owns from being rebound onto this port.
        """
        blocked = "Blocked: this request did not come from the DATA dashboard."
        if self.headers.get("X-Data-Request") != "1":
            return blocked
        if (self.headers.get("Sec-Fetch-Site") or "").strip().lower() in ("cross-site", "same-site"):
            return blocked
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin.rsplit("://", 1)[-1] != host:
            return blocked
        # The port the socket is actually bound to, not the configured default —
        # they differ whenever the bridge is started on another port.
        try:
            bound = self.server.server_address[1]
        except Exception:
            bound = PORT
        if (host not in {f"localhost:{bound}", f"127.0.0.1:{bound}", f"[::1]:{bound}"}
                and not (DATA_BRIDGE_TOKEN or REMOTE_ACCESS.remote_key())):
            # _check_auth has already verified the token when one is configured.
            return "Blocked: open the dashboard on this computer to change your account."
        return ""

    def _dashboard_only(self) -> bool:
        """Refuse with 403 and log when _dashboard_gate rejects. True = refused."""
        reason = self._dashboard_gate()
        if not reason:
            return False
        log.warning(f"[account] refused {self.path} from {self.client_address[0]} "
                    f"origin={self.headers.get('Origin')!r} host={self.headers.get('Host')!r}")
        self._json({"error": reason, "forbidden": True}, 403)
        return True

    def _console_gate(self) -> str:
        """'' if the request may use the console, else a buyer-facing reason."""
        local_only = ("Commands only run on the computer DATA is installed on. "
                      "Open the dashboard there (http://localhost:%d) to run them." % PORT)
        peer = (self.client_address or ("",))[0]
        if peer not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
            return local_only
        if any(self.headers.get(h) for h in self._CONSOLE_PROXY_HEADERS):
            return local_only
        allowed_hosts = {f"localhost:{PORT}", f"127.0.0.1:{PORT}", f"[::1]:{PORT}"}
        host = (self.headers.get("Host") or "").strip().lower()
        if host not in allowed_hosts:
            return local_only
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin and origin not in {f"http://{h}" for h in allowed_hosts}:
            return "Blocked: console requests must come from the DATA dashboard itself."
        return ""

    def _handle_console(self, path: str, body: bytes) -> None:
        global _PENDING_CLI_AUTH
        reason = self._console_gate()
        if reason:
            log.warning(f"[console] refused {path} from {self.client_address[0]} "
                        f"origin={self.headers.get('Origin')!r} host={self.headers.get('Host')!r}")
            self._json({"error": reason, "forbidden": True}, 403)
            return
        if path not in ("/console/run", "/console/input", "/console/stop", "/console/terminal"):
            self._json({"error": "Unknown console endpoint"}, 404)
            return
        try:
            data = json.loads(body or b"{}")
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
        except Exception:
            self._json({"error": "Invalid JSON"}, 400)
            return

        def _resolve(pid: str) -> str:
            return _provider_executable(pid) if pid else ""

        if path == "/console/input":
            sess = _console_sessions.get(str(data.get("session_id", "")))
            ok = bool(sess) and sess.send_input(str(data.get("text", ""))[:4000])
            self._json({"ok": ok} if ok else {"ok": False, "error": "That command is no longer running."})
            return

        if path == "/console/stop":
            sess = _console_sessions.get(str(data.get("session_id", "")))
            if sess:
                sess.stop()
            self._json({"ok": bool(sess)})
            return

        text = str(data.get("command", ""))
        spec = cli_console.parse_command(text, str(data.get("provider", "")))
        if spec is None:
            self._json({"not_command": True, "help": cli_console.help_text()})
            return
        if spec["kind"] == "help":
            self._json({"help": cli_console.help_text()})
            return
        argv, err = cli_console.build_argv(spec, _resolve)
        if err:
            self._json({"error": err, "family": spec["family"],
                        "can_install": spec["kind"] == "cli"})
            return

        # Terminal mode: TUI programs (gemini sign-in, interactive claude), or an
        # explicit "Open in terminal" click on any allowlisted command.
        if path == "/console/terminal" or spec["mode"] == "terminal":
            ok, msg = cli_console.open_terminal(argv, spec["family"])
            log.info(f"[console] terminal {'opened' if ok else 'FAILED'} for {spec['label']!r}")
            if ok and spec["family"] == "gemini" and spec["action"] == "login":
                _agy_watch_sign_in()
            self._json({"terminal": True, "ok": ok, "message": msg,
                        "label": spec["label"], "family": spec["family"]})
            return

        try:
            sess = _console_sessions.start(spec, argv, str(data.get("pane_id", "")))
        except Exception as e:
            log.exception(f"[console] failed to start {spec['label']!r}: {e}")
            self._json({"error": f"Couldn't start `{spec['label']}` ({e})."})
            return
        log.info(f"[console] started {spec['label']!r} session={sess.id[:8]} pane={sess.pane_id!r}")

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.send_cors()
        self.end_headers()

        def emit(event: str, payload: dict) -> bool:
            try:
                self.wfile.write(f"event: {event}\ndata: {json.dumps(payload)}\n\n".encode("utf-8"))
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        emit("start", {"session_id": sess.id, "label": spec["label"], "family": spec["family"],
                       "action": spec["action"], "interactive": spec["action"] == "login"})
        alive = True
        for kind, val in sess.events():
            if kind == "out":
                alive = emit("out", {"text": val})
            elif kind == "keepalive":
                try:
                    self.wfile.write(b": keepalive\n\n"); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    alive = False
            elif kind == "exit":
                fam = spec["family"]
                authed = None
                if fam and spec["kind"] == "cli" and spec["action"] in ("login", "logout", "status"):
                    authed = _cli_logged_in(fam)
                    if authed and _PENDING_CLI_AUTH and \
                            cli_console.family_for_provider(_PENDING_CLI_AUTH) == fam and \
                            not str(ACTIVE_PROVIDER).startswith("ollama"):
                        _PENDING_CLI_AUTH = ""   # signed in and already on the CLI → no banner
                elif spec["kind"] in ("npm", "script"):
                    _bust_auth_cache()
                log.info(f"[console] {spec['label']!r} exited code={val} authed={authed} "
                         f"stopped={sess.stopped} timed_out={sess.timed_out}")
                emit("exit", {"code": val, "authenticated": authed, "family": fam,
                              "action": spec["action"], "stopped": sess.stopped,
                              "timed_out": sess.timed_out})
                break
            if not alive:
                # Dashboard went away (tab closed / reload) — don't leave a login
                # prompt waiting on stdin for 15 minutes.
                sess.stop()
                break

    def _browse_folder(self) -> None:
        """Open the native folder picker and return the chosen path. POST only:
        an <img> in a model's reply can fire a GET, and this blocks a thread
        on a desktop dialog for up to two minutes."""
        try:
            # FolderBrowserDialog opens behind the browser unless we give it
            # an owner window flagged TopMost — otherwise the user sees the
            # button "do nothing" while a hidden dialog blocks the thread.
            ps = (
                "Add-Type -AssemblyName System.Windows.Forms | Out-Null;"
                "Add-Type -AssemblyName System.Drawing | Out-Null;"
                "$owner = New-Object System.Windows.Forms.Form;"
                "$owner.TopMost = $true;"
                "$owner.ShowInTaskbar = $false;"
                "$owner.Opacity = 0;"
                "$owner.Size = New-Object System.Drawing.Size(1,1);"
                "$owner.StartPosition = 'CenterScreen';"
                "$owner.Show(); [System.Windows.Forms.Application]::DoEvents(); $owner.Activate();"
                "$d = New-Object System.Windows.Forms.FolderBrowserDialog;"
                "$d.Description = 'Select Project Folder';"
                "$d.RootFolder = 'Desktop';"
                "$d.SelectedPath = [Environment]::GetFolderPath('MyDocuments');"
                "$d.ShowNewFolderButton = $false;"
                "$result = $d.ShowDialog($owner);"
                "$owner.Close();"
                "if ($result -eq 'OK') { Write-Output $d.SelectedPath }"
            )
            result = subprocess.run(
                ["powershell", "-NoProfile", "-STA", "-Command", ps],
                capture_output=True, text=True, timeout=120
            )
            chosen = result.stdout.strip()
            self._json({"path": chosen})
        except subprocess.TimeoutExpired:
            self._json({"path": ""})
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def do_GET(self):
        if _query_has_network_path(self.path):
            self._json({"error": "network share and device paths are not served"}, 400)
            return
        import agent_profiles
        if agent_profiles.handle_http(self, globals()):
            return
        import crew_deck
        if crew_deck.handle_http(self, globals()):
            return
        if remote_access.handle_http(self, REMOTE_ACCESS):
            return
        if advanced_tools.handle_http(self, _user_dir() / "advanced-tools", _detect_hardware):
            return
        if skill_library.handle_http(self):
            return
        if marketplace.handle_http(self):
            return
        import prompt_shortcuts
        if prompt_shortcuts.handle_http(self, globals()):
            return
        path = urllib.parse.urlparse(self.path).path
        log.debug("do_GET: path=%r", path)

        # ── Static dashboard files (so phone via Cloudflare can load /) ──
        # Two layers:
        #   1. Explicit map for the top-level pages (HTML / JS / CSS / favicons)
        #   2. Whitelisted extension serving from dashboard/ for assets
        #      (sounds/*.mp3, images, fonts) — sandboxed against path traversal.
        DASHBOARD_DIR = Path(__file__).parent
        if path == "/arcade":
            self.send_response(308)
            self.send_header("Location", "/arcade/")
            self.end_headers()
            return
        STATIC_FILES = {
            "/arcade/": ("arcade/index.html", "text/html; charset=utf-8"),
            "/arcade/index.html": ("arcade/index.html", "text/html; charset=utf-8"),
            "/arcade/game.mjs": ("arcade/game.mjs", "application/javascript; charset=utf-8"),
            "/arcade/engine.mjs": ("arcade/engine.mjs", "application/javascript; charset=utf-8"),
            "/arcade/renderer.mjs": ("arcade/renderer.mjs", "application/javascript; charset=utf-8"),
            "/arcade/style.css": ("arcade/style.css", "text/css; charset=utf-8"),
            "/arcade/host.js": ("arcade/host.js", "application/javascript; charset=utf-8"),
            "/arcade/host.css": ("arcade/host.css", "text/css; charset=utf-8"),
            "/usage_meter.css": ("usage_meter.css", "text/css; charset=utf-8"),
            "/pane_status.js": ("pane_status.js", "application/javascript; charset=utf-8"),
            "/slash_commands.js": ("slash_commands.js", "application/javascript; charset=utf-8"),
            "/pane_status.css": ("pane_status.css", "text/css; charset=utf-8"),
            "/auto_settings.js": ("auto_settings.js", "application/javascript; charset=utf-8"),
            "/auto_settings.css": ("auto_settings.css", "text/css; charset=utf-8"),
            "/":           ("index.html", "text/html; charset=utf-8"),
            "/index.html":   ("index.html", "text/html; charset=utf-8"),
            "/app.js":       ("app.js",     "application/javascript; charset=utf-8"),
            "/theme.css":    ("theme.css",  "text/css; charset=utf-8"),
            "/event_horizon.css": ("event_horizon.css", "text/css; charset=utf-8"),
            "/terminal.css": ("terminal.css", "text/css; charset=utf-8"),
            "/osiris.css": ("osiris.css", "text/css; charset=utf-8"),
            "/appearance.mjs": ("appearance.mjs", "application/javascript; charset=utf-8"),
            "/embedded_theme.js": ("embedded_theme.js", "application/javascript; charset=utf-8"),
            "/skill_search.js": ("skill_search.js", "application/javascript; charset=utf-8"),
            "/skill_search.css": ("skill_search.css", "text/css; charset=utf-8"),
            "/skill_library.js": ("skill_library.js", "application/javascript; charset=utf-8"),
            "/skill_library.css": ("skill_library.css", "text/css; charset=utf-8"),
            "/advanced_tools.js": ("advanced_tools.js", "application/javascript; charset=utf-8"),
            "/advanced_tools.css": ("advanced_tools.css", "text/css; charset=utf-8"),
            "/remote_access.js": ("remote_access.js", "application/javascript; charset=utf-8"),
            "/remote_access.css": ("remote_access.css", "text/css; charset=utf-8"),
            "/marketplace.js": ("marketplace.js", "application/javascript; charset=utf-8"),
            "/marketplace.css": ("marketplace.css", "text/css; charset=utf-8"),
            "/forum.js": ("forum.js", "application/javascript; charset=utf-8"),
            "/forum.css": ("forum.css", "text/css; charset=utf-8"),
            "/favicon.png":  ("favicon.png", "image/png"),
            "/favicon.ico":  ("favicon.ico", "image/x-icon"),
        }
        if path in STATIC_FILES:
            fname, mime = STATIC_FILES[path]
            fpath = DASHBOARD_DIR / fname
            if not fpath.exists():
                self.send_response(404); self.end_headers(); return
            data = fpath.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            # Entry assets (HTML/JS/CSS) must NEVER be served from a stale
            # browser cache — otherwise a code fix silently fails to reach the
            # Captain (he keeps seeing the old, broken build). `no-store` is the
            # only header browsers honor unconditionally; the Pragma/Expires
            # pair covers older/proxy caches. Non-entry assets keep long-cache
            # below since they are content-addressed by ?v= query.
            self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("Expires", "0")
            self.send_cors()
            self.end_headers()
            self.wfile.write(data)
            return

        # Asset serving for safe extensions under dashboard/.
        # No "..", absolute path, or hidden files allowed.
        ASSET_MIME = {
            ".mp3": "audio/mpeg",   ".wav": "audio/wav",   ".ogg": "audio/ogg",
            ".png": "image/png",    ".jpg": "image/jpeg",  ".jpeg": "image/jpeg",
            ".gif": "image/gif",    ".svg": "image/svg+xml", ".webp": "image/webp",
            ".woff": "font/woff",   ".woff2": "font/woff2", ".ttf": "font/ttf",
            ".otf":  "font/otf",    ".json": "application/json; charset=utf-8",
            ".mp4":  "video/mp4",   ".webm": "video/webm", ".m4v": "video/mp4",
        }
        if path.startswith("/") and ".." not in path:
            ext = Path(path).suffix.lower()
            mime = ASSET_MIME.get(ext)
            if mime:
                rel = path.lstrip("/").replace("/", os.sep)
                fpath = (DASHBOARD_DIR / rel).resolve()
                # Sandbox: must live INSIDE DASHBOARD_DIR
                try:
                    fpath.relative_to(DASHBOARD_DIR.resolve())
                except ValueError:
                    self.send_response(403); self.end_headers(); return
                if fpath.is_file():
                    data = fpath.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", mime)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=86400")
                    self.send_cors()
                    self.end_headers()
                    self.wfile.write(data)
                    return
                # Fall through — not found, let the rest of do_GET handle it

        # ── Public privacy policy (no auth — Pinterest/Meta reviewers fetch
        #    this when approving the developer app's OAuth scopes). ──
        if path in ("/privacy", "/privacy.html", "/privacy-policy"):
            body = (
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<title>D.A.T.A: Privacy Policy</title></head>"
                "<body style='font-family:-apple-system,Segoe UI,sans-serif;"
                "background:#0a0a0a;color:#ddd;max-width:720px;margin:0 auto;"
                "padding:48px 24px;line-height:1.6'>"
                "<h1 style='color:#00d4ff'>Privacy Policy</h1>"
                "<p style='color:#888'>D.A.T.A: Dashboard for Agentic "
                "Thought and Action</p>"
                "<p>DATA is a self-hosted, local-first dashboard application. "
                "It runs entirely on the operator's own computer.</p>"
                "<h2 style='color:#00d4ff'>What data is accessed</h2>"
                "<p>Any account the operator connects is accessed solely on the "
                "operator's behalf, on the operator's machine, at the operator's "
                "request.</p>"
                "<h2 style='color:#00d4ff'>How data is stored</h2>"
                "<p>All state — memory, history, tokens, caches — is stored "
                "locally on the operator's own computer. Nothing is transmitted "
                "to, shared with, or sold to any third party. No analytics, "
                "tracking, or advertising services are used.</p>"
                "<h2 style='color:#00d4ff'>Data retention &amp; deletion</h2>"
                "<p>All local data can be deleted at any time by removing the "
                "application's data files.</p>"
                "</body></html>"
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_cors()
            self.end_headers()
            self.wfile.write(body)
            return

        # Auth gate — applies to all API routes once a token is configured.
        if not self._check_auth():
            return

        if skill_search.handle_http(self):
            return

        # ── /window-mode: Settings > Window, app window or browser tab ──
        if path == "/window-mode":
            import app_window
            app_window.handle_window_mode(self, "GET", b"", "DATA")
            return

        if path == "/status":
            with _status_lock:
                self._json(dict(_agent_status))

        elif path == "/browse":
            # POST only (see _browse_folder).
            self._json({"error": "use POST /browse"}, 405)

        elif path == "/project":
            self._json({
                "path":  _project_path,
                "nodes": _project_nodes,
                "text":  _project_text,
            })

        elif path == "/project/file":
            qs       = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            fpath    = qs.get("path", [None])[0]
            if not fpath or not Path(fpath).is_file():
                self._json({"error": "not found"}, 404)
                return
            try:
                content = Path(fpath).read_text(encoding="utf-8", errors="replace")
                self._json({"content": content[:50000], "truncated": len(content) > 50000})
            except Exception as e:
                self._json({"error": str(e)}, 500)

        elif path == "/desktop_control":
            # Status of the desktop-control kill switch + whether pyautogui is
            # available. Native computer tool is only registered when both are true.
            dc = _get_dc()
            self._json({
                "enabled":         bool(dc and dc.is_enabled()),
                "available":       bool(dc and dc.is_available()),
                "provider_active": _provider_supports_native_computer(_current_provider_id()),
            })

        elif path == "/clawdcursor/status":
            # Desktop-takeover MCP server: installed? registered? armed?
            self._json(_clawd_status())

        elif path == "/computer/info":
            # CLI-mode helper. Returns screen size, cursor position, and
            # whether the kill switch is armed. Use BEFORE clicking so the
            # agent emits coordinates in the right space.
            dc = _get_dc()
            info: dict = {
                "enabled":   bool(dc and dc.is_enabled()),
                "available": bool(dc and dc.is_available()),
                "platform":  sys.platform,
            }
            if not info["available"]:
                info["hint"] = ("Screen control packages are missing. Settings > Upgrades > "
                                "Skill Library > Install screen control.")
            elif sys.platform == "darwin":
                info["hint"] = ("If clicks do nothing or screenshots show only the wallpaper, allow "
                                "Accessibility and Screen Recording for the app running DATA "
                                "(usually Terminal) in System Settings > Privacy & Security.")
            if dc and dc.is_available():
                try:
                    sz = dc.screen_size()
                    info["screen_width"]  = sz["width"]
                    info["screen_height"] = sz["height"]
                    cp = dc.cursor_position()
                    info["cursor_x"] = cp["x"]
                    info["cursor_y"] = cp["y"]
                except Exception as e:
                    info["error"] = str(e)
            self._json(info)

        elif path == "/mail/accounts":
            # Safe-for-display account list (no passwords).
            m = _get_mail()
            self._json({"accounts": m.list_accounts() if m else []})

        elif path == "/mail/oauth/status":
            # ?label=<inbox>&provider=<google|microsoft> -> can this provider's
            # OAuth run here, and is this inbox set up?
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            label = (_q.get("label", [""])[0] or "").strip()
            provider = (_q.get("provider", ["google"])[0] or "google").strip().lower()
            try:
                if provider == "microsoft":
                    import microsoft_oauth as oauth_mod
                else:
                    import gmail_oauth as oauth_mod
                self._json({
                    "provider":      provider,
                    "available":     oauth_mod.is_available(),
                    "libs":          oauth_mod.libs_available(),
                    "client_secret": oauth_mod.client_secret_present(),
                    "configured":    oauth_mod.is_configured(label) if label else False,
                })
            except Exception as e:
                self._json({"provider": provider, "available": False, "libs": False,
                            "client_secret": False, "configured": False,
                            "error": str(e)})

        elif path == "/mail/unread":
            # Read-only inbox listing for the Connections email panel.
            # ?account=<label> (optional; omit for all)  &limit=<n>
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable", "messages": []}, 500)
                return
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            account = (_q.get("account", [None])[0] or None)
            try:
                limit = int(_q.get("limit", ["20"])[0])
            except (TypeError, ValueError):
                limit = 20
            limit = max(1, min(limit, 100))
            try:
                self._json({"messages": m.list_unread(account, limit)})
            except Exception as e:
                log.exception("/mail/unread failed")
                self._json({"error": str(e), "messages": []}, 500)

        elif path == "/mail/read":
            # Read one message body.  ?account=<label>&id=<imap-uid>
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500)
                return
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            account = (_q.get("account", [None])[0] or None)
            msg_id  = (_q.get("id", [None])[0] or None)
            if not account or not msg_id:
                self._json({"error": "account and id are both required"}, 400)
                return
            try:
                self._json(m.read_message(account, msg_id))
            except Exception as e:
                log.exception("/mail/read failed")
                self._json({"error": str(e)}, 500)

        elif path == "/mail/messages":
            # Unified cockpit list. ?account=<label|omit-for-all>&folder=INBOX
            #   &limit=<n>&unread=<0|1>
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable", "messages": []}, 500)
                return
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            account = (_q.get("account", [None])[0] or None)
            folder = (_q.get("folder", ["INBOX"])[0] or "INBOX")
            unread = (_q.get("unread", ["0"])[0] in ("1", "true", "yes"))
            try:
                limit = int(_q.get("limit", ["40"])[0])
            except (TypeError, ValueError):
                limit = 40
            limit = max(1, min(limit, 100))
            try:
                self._json({"messages": m.list_messages(account, folder, limit, unread)})
            except Exception as e:
                log.exception("/mail/messages failed")
                self._json({"error": str(e), "messages": []}, 500)

        elif path == "/mail/folders":
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable", "folders": []}, 500)
                return
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            account = (_q.get("account", [None])[0] or None)
            if not account:
                self._json({"error": "account required", "folders": []}, 400)
                return
            try:
                self._json(m.list_folders(account))
            except Exception as e:
                log.exception("/mail/folders failed")
                self._json({"error": str(e), "folders": []}, 500)

        elif path == "/calendar/auth_status":
            g = _get_gcal()
            self._json({
                "module_available": g is not None,
                "google_libs":      bool(g and g.is_available()),
                "authorized":       bool(g and g.is_authorized()),
                "client_secret_path": str((Path(os.environ.get("LOCALAPPDATA", "")) /
                                           "hermes" / "google_client_secret.json")),
            })

        elif path == "/health":
            self._json({"status": "online", "agent": "DATA", "mode": BRIDGE_MODE})

        elif path == "/update/check":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                self._json(_update_check(force=(q.get("force") or [""])[0] == "1"))
            except Exception as e:
                log.warning(f"[update] check failed: {e}")
                self._json({"available": False, "status": "error", "message": str(e)})

        elif path == "/mode":
            self._json({"mode": BRIDGE_MODE})

        elif path == "/providers":
            # `effort` / `effort_levels` ride along so the UI can render the
            # reasoning-effort dropdown from the same single fetch.
            self._json({"active": ACTIVE_PROVIDER,
                        "providers": _list_providers(),
                        "needs_auth": _needs_auth_payload(),
                        "effort": ACTIVE_EFFORT,
                        "effort_levels": EFFORT_LEVELS})

        elif path == "/effort":
            self._json({"active": ACTIVE_EFFORT, "levels": _provider_effort_levels(ACTIVE_PROVIDER)})

        elif path == "/usage":
            # Subscription usage meter + failover state (cached; the poller
            # and every Claude turn keep it current).
            self._json(_failover.snapshot(ACTIVE_PROVIDER))

        elif path == "/router/log":
            # Auto router decisions from the usage ledger, newest first.
            # Routing fields and token counts only; never prompt text.
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                _limit = max(1, min(500, int((_q.get("limit") or ["50"])[0])))
            except ValueError:
                _limit = 50
            self._json({"rows": _router_log(_limit),
                        "router_version": getattr(_auto_router, "ROUTER_VERSION", None)})

        elif path == "/router/settings":
            # Auto settings plus the models Auto can use right now and why
            # the others are not available. No model call, no network.
            if _auto_router is None:
                self._json({"error": "Auto is unavailable on this install"}, 503)
                return
            try:
                if "refresh" in urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query):
                    _ollama_installed_models(force=True)
                    _auto_avail_cache.clear()
                    _ollama_tags_cache.update(ts=0.0, names=None)
                _sync_ollama_providers()
            except Exception as e:
                log.warning(f"[ROUTER] model rescan failed: {e!r}")
            self._json({"settings": _router_settings(), "candidates": _auto_candidates(),
                        "default_provider": ACTIVE_PROVIDER,
                        "router_version": _auto_router.ROUTER_VERSION,
                        "catalog_version": _auto_router.BUILTIN_CATALOG_VERSION})

        elif path == "/agents":
            # Editable per-officer personality files (~/.claude/agents/*.md),
            # surfaced in Settings → Crew Personalities. Display names come from
            # CREW_VOICES so they match the rest of the UI. Returns an empty
            # roster (not an error) when the directory does not exist yet.
            agents_dir = Path.home() / ".claude" / "agents"
            roster = []
            try:
                if agents_dir.is_dir():
                    for f in sorted(agents_dir.glob("*.md")):
                        oid  = f.stem.lower()
                        spec = CREW_VOICES.get(oid)
                        name = spec["name"] if spec else oid.title()
                        try:
                            body = f.read_text(encoding="utf-8", errors="replace")
                        except Exception as e:
                            body = f"(could not read: {e})"
                        roster.append({"id": oid, "name": name, "path": str(f),
                                       "content": body, "avatar": _agent_avatar_url(oid)})
                # The main assistant has no officer file. Its personality is the
                # soul file the chat prompt actually reads (SOUL.md), so show and
                # edit that, starting from the built-in identity on a fresh install.
                if not any(r["id"] == "data" for r in roster):
                    soul_path = HERMES_DIR / "SOUL.md"
                    try:
                        soul_body = (soul_path.read_text(encoding="utf-8", errors="replace")
                                     if soul_path.is_file() else _COMPUTER_IDENTITY)
                    except Exception as e:
                        soul_body = f"(could not read: {e})"
                    roster.insert(0, {"id": "data", "name": "DATA", "path": str(soul_path),
                                      "content": soul_body, "avatar": _agent_avatar_url("data")})
            except Exception as e:
                self._json({"error": str(e), "agents": []}, 500); return
            self._json({"agents": roster, "dir": str(agents_dir)})

        elif path == "/crew-memory":
            # The Captain's persistent memory file (COMPUTER_MEMORY.md) — the one
            # injected into the system prompt — for the Settings memory editor.
            try:
                content = (COMPUTER_MEMORY_FILE.read_text(encoding="utf-8", errors="replace")
                           if COMPUTER_MEMORY_FILE.exists() else "")
            except Exception as e:
                self._json({"error": str(e)}, 500); return
            self._json({"content": content, "path": str(COMPUTER_MEMORY_FILE)})

        # ── AI Connectors page ────────────────────────────────
        elif path == "/hardware":
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self._json(_detect_hardware(force=("force" in _q)))

        elif path == "/llm/catalog":
            self._json(_llm_catalog_payload())

        elif path == "/models/refresh":
            # What the boot-time model refresh found (newest models per brain,
            # download-list source, recent changes). POST re-runs it. Error
            # text can name local paths, so only the dashboard may read it.
            if self._dashboard_only():
                return
            self._json(_model_refresh_summary())

        elif path == "/upgrades/catalog":
            # Unified Upgrades store: models + connectors + skills/mcp/pip/
            # knowledge/features, each stamped with its installed state.
            self._json(_upgrades_catalog_payload())

        elif path == "/llm/install_status":
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            job_id = _q.get("job", [""])[0]
            with _install_lock:
                job = _install_jobs.get(job_id)
            if not job:
                self._json({"error": "unknown job"}, 404)
            else:
                self._json(job)

        elif path == "/ui_events":
            # Drain and return this client's queued UI events. Frontend polls
            # this with ?client_id=<stable-per-tab-id>. Each client gets its
            # own queue so concurrent dashboard tabs don't steal each other's
            # events. Missing client_id falls back to a shared legacy bucket so
            # an un-updated frontend still functions (degraded: single-client).
            _q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            client_id = (_q.get("client_id", [""])[0] or "_legacy").strip()
            events = _drain_ui_events(client_id)
            self._json({"events": events})

        elif path == "/jobs" or path.startswith("/jobs/"):
            # Background job registry. GET /jobs lists; GET /jobs/<id> details;
            # GET /jobs/pending returns undelivered reports without consuming them.
            if path == "/jobs/pending":
                self._json({"reports": _bg_pending_reports()})
                return
            jid = path[len("/jobs/"):].strip("/") if path.startswith("/jobs/") else ""
            with _bg_jobs_lock:
                jobs = list(_bg_jobs.values())
            if jid:
                job = next((j for j in jobs if j["id"] == jid), None)
                if job is None:
                    self._json({"error": f"no job {jid}"}, 404)
                else:
                    self._json(_bg_snapshot(job))
            else:
                jobs.sort(key=lambda x: x.get("started_at") or 0, reverse=True)
                self._json({"jobs": [_bg_snapshot(j) for j in jobs]})

        elif path == "/panes":
            # Inter-pane comms: the roster of chat panes open in the dashboard as
            # of the last chat request. Lets a CLI-mode pane discover its siblings
            # so it can address a <<send_to_pane>> marker. May be briefly stale.
            with _pane_roster_lock:
                self._json({
                    "panes": list(_last_pane_roster.get("panes") or []),
                    "ts":    _last_pane_roster.get("ts", 0.0),
                })

        elif path == "/crew_activity":
            # Crew Deck: read-only picture of which officer is doing what.
            # Drains and mutates nothing, so it is safe to poll.
            self._json(_crew.snapshot(owner=_ACTIVE_USER) if _crew else {"version": 1, "available": False})

        elif path == "/standing_orders":
            with _orders_lock:
                self._json({"orders": list(_standing_orders)})

        elif path == "/briefing":
            briefing_file = PROJECT_DIR / "daily_briefing.json"
            if briefing_file.exists():
                try:
                    self._json(json.loads(briefing_file.read_text(encoding="utf-8")))
                except Exception as e:
                    self._json({"error": f"could not parse briefing: {e}", "items": []}, 500)
            else:
                self._json({"generated_at": None, "items": []})

        elif path == "/tunnel_url":
            # Read the URL that launcher.py writes after cloudflared comes up.
            # Empty string if the tunnel isn't running yet (or cloudflared not installed).
            f = Path(__file__).parent / "tunnel_url.txt"
            self._json({"url": f.read_text(encoding="utf-8").strip() if f.exists() else ""})

        elif path == "/voice/status":
            self._json({
                "ready":         _voice_ready.is_set(),
                "stt_available": _VOICE_AVAILABLE,
                "stt_loaded":    local_voice._whisper_model is not None,
                "tts_loaded":    getattr(local_voice, "_kokoro_model", None) is not None,
                "xtts_loaded":   False,
                "tts_engine":    local_voice.ENGINE,
                "voices":        local_voice.list_voices(),
                "default_voice": local_voice.DEFAULT_VOICE,
                "active_crew":   VOICE_ACTIVE_CREW,
                "voice_error":   _voice_import_error_text(),
            })

        elif path == "/voice/tts_engine":
            self._json({"engine": local_voice.ENGINE, "choices": list(local_voice.VALID_ENGINES)})

        elif path == "/voice/stt":
            # Current speech-to-text config + the model catalog (with per-model
            # installed/download status) the Settings → VOICE pane renders.
            try:
                self._json({
                    "config":        local_voice.get_stt_config(),
                    "models":        local_voice.stt_catalog(),
                    "compute_types": list(local_voice.COMPUTE_TYPE_CHOICES),
                })
            except Exception as e:
                self._json({"error": str(e)}, 500)

        elif path == "/user/active":
            # Just the active user dict — used by the UI on boot and after
            # /user/switch to update the header pill.
            self._json({"active": _ACTIVE_USER, "user": _active_user_dict()})

        elif path == "/user/list":
            # All registered users + which one is active. The frontend renders
            # the switcher dropdown from this.
            if self._dashboard_only():
                return
            self._json({
                "active": _ACTIVE_USER,
                "users":  [_user_payload(uid) for uid in _USERS],
            })

        elif path == "/user/profile":
            # The active Captain's editable identity — nickname, title, accent
            # and avatar. Settings → Account reads and writes this; the nickname
            # is what the dashboard shows and what Data calls the Captain.
            if self._dashboard_only():
                return
            self._json({
                "active":  _ACTIVE_USER,
                "user":    _user_payload(_ACTIVE_USER),
                "accents": list(ACCENT_CHOICES),
            })

        elif path == "/user/avatar":
            # The stored Captain picture. Unknown ids simply have no avatar.
            if self._dashboard_only():
                return
            uid = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("id", [""])[0]
            found = _avatar_file(_user_dir(uid), "avatar") if uid in _USERS else None
            if not found:
                self._json({"error": "no avatar"}, 404); return
            self._send_avatar(found)

        elif path == "/agents/avatar":
            # One officer's picture, uploaded in Settings → Crew Personalities.
            if self._dashboard_only():
                return
            aid = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("id", [""])[0].lower()
            found = _avatar_file(AGENT_AVATAR_DIR, aid) if re.fullmatch(r"[a-z0-9_-]{1,40}", aid) else None
            if not found:
                self._json({"error": "no avatar"}, 404); return
            self._send_avatar(found)

        elif path == "/voice/voices":
            # Roster of bridge-crew voices the dashboard selector renders.
            # Each entry carries the display NAME (authoritative — from the
            # bridge) plus whether it is a persona-swapped crew member.
            _avail = set(local_voice.list_voices())
            self._json({
                "voices": [
                    {"id": vid, "name": crew_display_name(vid),
                     "is_crew": bool(spec["persona"]),
                     "wake":    spec.get("wake", [spec["name"]]),
                     "names":   spec.get("names", [vid])}
                    for vid, spec in CREW_VOICES.items() if vid in _avail
                ],
                "default": local_voice.DEFAULT_VOICE,
                "active":  VOICE_ACTIVE_CREW,
            })

        elif path == "/mail/provider":
            # Email-cockpit brain picker. First choice is the cloud default
            # (per-task Claude tiers); the rest are every locally-installed
            # Ollama model, offered as a fully-private on-device option.
            try:
                _sync_ollama_providers()   # surface freshly-pulled local models
            except Exception:
                pass
            choices = [{
                "id": "", "label": "Cloud · Claude (default)",
                "model": "claude — per task", "available": True, "local": False,
            }]
            for pid, p in PROVIDERS.items():
                if p.get("kind") == "http" and not p.get("hidden"):   # ollama, ollama-small, ollama:<model>
                    choices.append({
                        "id":           pid,
                        "label":        p.get("label", pid),
                        "model":        p.get("model", ""),
                        "available":    _provider_available(pid),
                        "local":        True,
                        "install_hint": p.get("install_hint", ""),
                    })
            self._json({"active": MAIL_PROVIDER, "choices": choices})

        elif path == "/voice/provider":
            self._json({
                "active":  VOICE_PROVIDER,
                "choices": [
                    {
                        "id":        pid,
                        "label":     PROVIDERS[pid]["label"],
                        "model":     PROVIDERS[pid]["model"],
                        "available": _provider_available(pid),
                    }
                    for pid in VOICE_PROVIDER_CHOICES if pid in PROVIDERS
                ],
            })

        elif path == "/memory":
            content = read_memory()
            self._json({"content": content})

        elif path == "/open":
            # POST only: a GET can be fired by an <img> or a link in a model's
            # reply, and this launches whatever the path points at.
            self._json({"error": "use POST /open with a JSON body {\"path\": ...}"}, 405)

        elif path == "/file":
            # Serve a local file (currently images only) so the chat renderer can
            # inline-embed pictures DATA generated outside the dashboard dir.
            # Sandboxed: must resolve inside the user's home and be a whitelisted
            # extension. No "..", no symlink escapes.
            target = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get('path', [None])[0]
            if not target:
                self._json({"error": "path required"}, 400); return
            IMG_MIME = {
                ".png":  "image/png",  ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".gif":  "image/gif",  ".webp": "image/webp", ".svg":  "image/svg+xml",
                ".bmp":  "image/bmp",  ".ico":  "image/x-icon",
            }
            try:
                fpath = Path(target).resolve(strict=False)
                home  = Path.home().resolve()
                fpath.relative_to(home)  # raises ValueError if outside home
            except (ValueError, OSError):
                self._json({"error": "outside sandbox"}, 403); return
            ext = fpath.suffix.lower()
            mime = IMG_MIME.get(ext)
            if not mime:
                self._json({"error": "unsupported file type"}, 415); return
            if not fpath.is_file():
                self._json({"error": "not found"}, 404); return
            data = fpath.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_cors()
            self.end_headers()
            self.wfile.write(data)

        elif path == "/files":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            target = qs.get('dir', [None])[0]
            depth_str = qs.get('depth', ['999'])[0]
            try:
                max_depth = int(depth_str)
            except ValueError:
                max_depth = 999
            # Default scan root: the user's Documents folder (falls back to
            # home, then the install dir) — the project launcher browses from
            # here unless an explicit dir is passed.
            if target and Path(target).is_dir():
                scan_dir = Path(target)
            else:
                _docs = Path.home() / "Documents"
                scan_dir = _docs if _docs.is_dir() else (Path.home() if Path.home().is_dir() else PROJECT_DIR)
            graph = build_file_graph(scan_dir, max_depth=max_depth, max_nodes=300)
            graph["root"] = str(scan_dir)
            self._json(graph)

        elif path == "/memory-files":
            files = []
            targets = [
                ("Computer Memory",     COMPUTER_MEMORY_FILE),
                ("Soul / Identity",    HERMES_DIR / "SOUL.md"),
                ("Conversation Log",   HISTORY_FILE),
                ("Hermes Memory",      MEMORY_FILE),
            ]
            for label, p in targets:
                if p.exists():
                    stat = p.stat()
                    content = p.read_text(encoding="utf-8", errors="replace")
                    files.append({
                        "label":    label,
                        "name":     p.name,
                        "path":     str(p),
                        "size":     stat.st_size,
                        "modified": datetime.datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "content":  content[:50000],
                    })
            self._json({"files": files})

        elif path == "/test":
            # Diagnostic endpoint — tests each component
            report = {
                "local_voice":   True,                                  # always available now
                "stt_ready":     local_voice._whisper_model is not None,
                "tts_ready":     getattr(local_voice, "_kokoro_model", None) is not None,
                "voice_device":  local_voice.DEVICE,
                "hermes_bin": None,
                "hermes_bin_exists": False,
            }
            for candidate in [HERMES_DIR / "bin" / "hermes", "hermes"]:
                try:
                    r = subprocess.run([str(candidate), "--version"],
                                       capture_output=True, text=True, timeout=5)
                    report["hermes_bin"] = str(candidate)
                    report["hermes_bin_exists"] = True
                    report["hermes_version"] = r.stdout.strip() or r.stderr.strip()
                    break
                except Exception as e:
                    report[f"hermes_try_{candidate}"] = str(e)
            self._json(report)

        elif path == "/skills":
            # Return Data's actual registered tools as skill cards
            TOOL_META = {
                "web_search":     {"category": "INTELLIGENCE & RESEARCH", "icon": "🌐", "desc": "Search the web for current information and news"},
                "web_extract":    {"category": "INTELLIGENCE & RESEARCH", "icon": "📄", "desc": "Fetch and read full contents of any webpage"},
                "read_file":      {"category": "COMPUTER OPERATIONS",     "icon": "📁", "desc": "Read any file on the Captain's computer"},
                "write_file":     {"category": "COMPUTER OPERATIONS",     "icon": "💾", "desc": "Write or create files on the computer"},
                "list_directory": {"category": "COMPUTER OPERATIONS",     "icon": "📂", "desc": "List files and folders in a directory"},
                "terminal":       {"category": "COMPUTER OPERATIONS",     "icon": "⚙️", "desc": "Run shell commands and system operations"},
                "execute_python": {"category": "AUTOMATION",              "icon": "🐍", "desc": "Write and execute Python code for analysis"},
                "read_clipboard": {"category": "COMPUTER OPERATIONS",     "icon": "📋", "desc": "Read the current clipboard contents"},
                "write_clipboard":{"category": "COMPUTER OPERATIONS",     "icon": "📌", "desc": "Write text directly to the clipboard"},
                "take_screenshot":{"category": "COMPUTER OPERATIONS",     "icon": "📷", "desc": "Capture and analyze the current screen"},
                "remember":       {"category": "MEMORY & COGNITION",      "icon": "🧠", "desc": "Save persistent notes across all sessions"},
                "recall_memory":  {"category": "MEMORY & COGNITION",      "icon": "🗄️", "desc": "Review all stored memories and notes"},
                "load_skill":     {"category": "INTELLIGENCE & RESEARCH", "icon": "📚", "desc": "Load detailed instructions for complex tasks"},
            }
            tool_list = []
            for tool in TOOLS:
                name = tool["name"]
                meta = TOOL_META.get(name, {
                    "category": "GENERAL",
                    "icon": "🔧",
                    "desc": tool.get("description", "")[:80]
                })
                tool_list.append({
                    "name": name,
                    "display": name.replace("_", " ").title(),
                    "category": meta["category"],
                    "icon": meta["icon"],
                    "desc": meta["desc"]
                })
            self._json({
                "tools": tool_list,
                "count": len(tool_list),
                "skills_dir": str(SKILLS_DIR),
                "bridge_path": str(Path(__file__).resolve())
            })

        elif path == "/drives":
            self._json(build_drives_graph())

        elif path == "/vitals":
            self._json(build_vitals())

        elif path == "/ships_health":
            # One-shot JSON snapshot of the same data /vitals_fast streams.
            self._json(build_ships_health())

        elif path == "/msd":
            # Heavier MSD-modal snapshot: LLM activity, memory stats, recent
            # tools, subsystem state. Polled ~2s by the modal while open.
            self._json(build_msd())

        elif path == "/vitals_fast":
            # SSE stream — pushes System Health every 500ms for the engine gauge / bars.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_cors()
            self.end_headers()
            try:
                while True:
                    payload = json.dumps(build_ships_health())
                    self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    time.sleep(0.5)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        elif path == "/memory-stats":
            self._json(build_memory_stats())

        elif path.startswith("/oauth/instagram"):
            # OAuth callback for Instagram Business Login. Meta requires HTTPS
            # for the redirect URI, so we route through the cloudflared tunnel
            # → this endpoint → write the captured code to disk where
            # ginstagram.py's setup script is polling for it.
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            code  = qs.get("code", [""])[0]
            state = qs.get("state", [""])[0]
            err   = qs.get("error_description", qs.get("error", [""]))[0]
            try:
                capture = PROJECT_DIR / "instagram_oauth_capture.json"
                capture.write_text(json.dumps({
                    "code":         code,
                    "state":        state,
                    "error":        err,
                    "captured_at":  time.time(),
                }), encoding="utf-8")
            except Exception as e:
                log.warning(f"[oauth/instagram] capture write failed: {e}")
            body = (
                "<html><body style='font-family:sans-serif;background:#0a0a0a;"
                "color:#ddd;padding:40px;text-align:center'>"
                + ("<h2 style='color:#ff6666'>OAuth failed</h2><p>" + err + "</p>" if err else
                   "<h2 style='color:#ff9900'>Connected.</h2>"
                   "<p>You can close this tab &mdash; DATA picked up the token.</p>")
                + "</body></html>"
            ).encode("utf-8")
            self.send_response(200 if not err else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        elif path.startswith("/oauth/pinterest"):
            # OAuth callback for Pinterest API v5. Pinterest requires HTTPS
            # for the redirect URI, so we route through the cloudflared tunnel
            # → this endpoint → write the captured code to disk where
            # gpinterest.py's setup script is polling for it.
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            code  = qs.get("code", [""])[0]
            state = qs.get("state", [""])[0]
            err   = qs.get("error_description", qs.get("error", [""]))[0]
            try:
                capture = PROJECT_DIR / "pinterest_oauth_capture.json"
                capture.write_text(json.dumps({
                    "code":         code,
                    "state":        state,
                    "error":        err,
                    "captured_at":  time.time(),
                }), encoding="utf-8")
            except Exception as e:
                log.warning(f"[oauth/pinterest] capture write failed: {e}")
            body = (
                "<html><body style='font-family:sans-serif;background:#0a0a0a;"
                "color:#ddd;padding:40px;text-align:center'>"
                + ("<h2 style='color:#ff6666'>OAuth failed</h2><p>" + err + "</p>" if err else
                   "<h2 style='color:#ff9900'>Connected.</h2>"
                   "<p>You can close this tab &mdash; DATA picked up the token.</p>")
                + "</body></html>"
            ).encode("utf-8")
            self.send_response(200 if not err else 400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        elif path == "/youtube/status":
            # CLI quick check: is the YouTube integration usable, and which
            # accounts can Data target? Returns the list so the CLI knows
            # what to pass as the `account` parameter on upload.
            try:
                import gyoutube as _gy
                self._json({
                    "available":   _gy.available(),
                    "configured":  _gy.is_configured(),
                    "accounts":    _gy.available_accounts(),
                    "scopes":      _gy.SCOPES,
                })
            except Exception as e:
                self._json({"available": False, "error": str(e)})
            return

        elif path == "/youtube/accounts":
            # Lightweight listing endpoint — same data as /youtube/status but
            # focused, so CLI Data can run a quick "which channels do I have"
            # check without parsing the full status payload.
            try:
                import gyoutube as _gy
                self._json({"accounts": _gy.available_accounts()})
            except Exception as e:
                self._json({"accounts": [], "error": str(e)})
            return

        elif path == "/search-history":
            # CLI-mode escape hatch: claude-cli / codex / gemini can't see the
            # search_history TOOLS entry, so they curl this endpoint instead via
            # their own Bash tool. Same code path as the native tool.
            qs    = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            query = qs.get("query", [""])[0] or qs.get("q", [""])[0]
            try:    k = int(qs.get("k", ["5"])[0])
            except ValueError: k = 5
            scope   = qs.get("scope", ["current"])[0]
            sources = qs.get("sources", [None])[0]   # comma-separated, optional
            # Honor an optional ?pane= override so a CLI invocation can target a
            # specific project without us inferring it from thread-local state.
            pane_override = qs.get("pane", [None])[0]
            if pane_override:
                _bind_history(pane_override)
            fmt = qs.get("format", ["text"])[0]
            try:
                result = tool_search_history(query, k=k, scope=scope, sources=sources)
            except Exception as e:
                self._json({"error": str(e)}, 500); return
            if fmt == "json":
                self._json({"query": query, "k": k, "scope": scope, "result": result})
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_cors()
                self.end_headers()
                self.wfile.write(result.encode("utf-8"))

        elif path == "/history":
            # Recent conversation turns for the settings → HISTORY pane.
            # Tails the permanent archive (conversation_archive.jsonl) and
            # returns the most recent N turns, newest first. Optional ?pane=
            # filters to one project pane; default returns every pane with a
            # label so the operator sees cross-pane context.
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:    limit = int(qs.get("limit", ["60"])[0])
            except ValueError: limit = 60
            limit = max(1, min(limit, 500))
            pane_filter = (qs.get("pane", [""])[0] or "").strip()
            turns = []
            try:
                if CONVERSATION_ARCHIVE_FILE.exists():
                    with open(CONVERSATION_ARCHIVE_FILE, "rb") as f:
                        f.seek(0, 2)
                        size = f.tell()
                        back = min(size, 4_000_000)
                        f.seek(size - back)
                        raw = f.read().decode("utf-8", "replace")
                    lines = raw.splitlines()
                    if back < size and lines:
                        lines = lines[1:]  # drop partial first line from mid-file seek
                    for ln in lines:
                        ln = ln.strip()
                        if not ln:
                            continue
                        try:
                            rec = json.loads(ln)
                        except Exception:
                            continue
                        pane = rec.get("pane", "(main)") or "(main)"
                        if pane_filter and pane != pane_filter:
                            continue
                        content = (rec.get("content") or "").strip()
                        if not content:
                            continue
                        turns.append({
                            "pane":    pane,
                            "role":    rec.get("role", "?"),
                            "ts":      rec.get("ts", "") or "",
                            "content": content,
                        })
                    turns = turns[-limit:]
                    turns.reverse()  # newest first
            except Exception as e:
                self._json({"error": str(e)}, 500); return
            self._json({"turns": turns, "count": len(turns), "pane": pane_filter})

        elif path == "/neural":
            self._json(build_neural_graph())

        elif path == "/skills-full":
            self._json(build_skills_full())

        elif path == "/skill-content":
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            category = qs.get('category', [None])[0]
            name     = qs.get('name', [None])[0]
            if not category or not name:
                self._json({"error": "category and name required"}, 400)
                return
            # Claude Code skills live flat with uppercase SKILL.md
            if category == "claude-code":
                skill_path = CLAUDE_SKILLS_DIR / name / "SKILL.md"
            else:
                skill_path = SKILLS_DIR / category / name / "skill.md"
            if not skill_path.exists():
                self._json({"error": "skill not found", "path": str(skill_path)}, 404)
                return
            content = skill_path.read_text(encoding="utf-8", errors="replace")
            self._json({"content": content, "path": str(skill_path)})

        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        import agent_profiles
        if agent_profiles.handle_http(self, globals()):
            return
        import crew_deck
        if crew_deck.handle_http(self, globals()):
            return
        if remote_access.handle_http(self, REMOTE_ACCESS):
            return
        if advanced_tools.handle_http(self, _user_dir() / "advanced-tools", _detect_hardware):
            return
        if skill_library.handle_http(self):
            return
        if marketplace.handle_http(self):
            return
        import prompt_shortcuts
        if prompt_shortcuts.handle_http(self, globals()):
            return
        path = urllib.parse.urlparse(self.path).path
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length)

        # Auth gate (same as do_GET). Static files are GET-only so no carve-out needed.
        if not self._check_auth():
            return

        # ── /open: launch a file or folder the Captain clicked. POST only, so
        # an image or link inside a model reply can never trigger it.
        if path == "/open":
            try:
                target = (json.loads(body or b"{}") or {}).get("path")
            except Exception:
                target = None
            if target and not _is_network_path(target) and Path(target).exists():
                os.startfile(target)
                self._json({"opened": target})
            else:
                self._json({"error": "path not found"}, 404)
            return

        if path == "/browse":
            self._browse_folder()
            return

        # ── /open-external: outside links go to the default browser ──
        # Used by the standalone app window; the checks live in app_window.py.
        if path == "/open-external":
            import app_window
            app_window.handle_open_external(self, body)
            return

        # ── /window-mode: Settings > Window, app window or browser tab ──
        if path == "/window-mode":
            import app_window
            app_window.handle_window_mode(self, "POST", body, "DATA")
            return

        # ── In-chat console (sign-in / setup commands) ───────
        if path.startswith("/console/"):
            self._handle_console(path, body)
            return

        # ── /transcribe — STT only, no LLM, no TTS ───────────
        if path == "/transcribe":
            content_type = self.headers.get("Content-Type", "")
            suffix = ".ogg" if "ogg" in content_type else ".wav" if "wav" in content_type else ".webm"
            try:
                text = local_voice.transcribe(body, suffix)
                self._json({"text": text})
            except Exception as e:
                log.exception(f"/transcribe error: {e}")
                self._json({"error": str(e)}, 500)
            return

        # ── Background jobs (start / cancel / ack) ──
        # Match the whole /jobs namespace so a bare `POST /jobs` gets a clear
        # 404 from the dispatch below instead of falling through to a later handler.
        if path == "/jobs" or path.startswith("/jobs/"):
            parts = [p for p in path.strip("/").split("/") if p]
            try:
                if len(parts) == 2 and parts[1] == "start":
                    try:
                        jbody = json.loads(body) if body else {}
                    except Exception:
                        jbody = {}
                    if not isinstance(jbody, dict):
                        jbody = {}
                    job = _bg_start(
                        command=jbody.get("command", ""),
                        label=jbody.get("label", ""),
                        cwd=jbody.get("cwd", ""),
                        shell=jbody.get("shell", ""),
                        timeout=int(jbody.get("timeout") or 0),
                        notify=jbody.get("notify", "raw"),
                        notify_telegram=bool(jbody.get("notify_telegram")),
                        pane=jbody.get("pane", ""),
                        provider=jbody.get("provider", ""),
                    )
                    self._json({"ok": True, "job": _bg_public(job)})
                elif len(parts) == 3 and parts[2] == "cancel":
                    self._json({"ok": True, "message": _bg_cancel(parts[1])})
                elif len(parts) == 3 and parts[2] == "ack":
                    self._json({"ok": True, "acked": _bg_ack(parts[1])})
                else:
                    self._json({"error": "unknown jobs route"}, 404)
            except Exception as e:
                log.exception(f"/jobs error: {e}")
                self._json({"error": str(e)}, 500)
            return

        # ── Standing orders (create / update / delete / run) ──
        if path.startswith("/standing_orders"):
            try:
                data = json.loads(body) if body else {}
            except Exception:
                data = {}
            parts = path.strip("/").split("/")
            # parts = ["standing_orders"]                       → create
            # parts = ["standing_orders", "<id>"]               → update
            # parts = ["standing_orders", "<id>", "delete"]     → delete
            # parts = ["standing_orders", "<id>", "run"]        → run now
            if len(parts) == 1:
                # CREATE
                err = _validate_cron(data.get("cron", ""))
                if err:
                    self._json({"error": f"cron invalid: {err}"}, 400); return
                if not data.get("name") or not data.get("prompt") or not data.get("provider"):
                    self._json({"error": "name, prompt, provider required"}, 400); return
                if data["provider"] not in PROVIDERS:
                    self._json({"error": f"unknown provider '{data['provider']}'"}, 400); return
                new_id = f"so-{int(time.time()*1000)}"
                order = {
                    "id":       new_id,
                    "name":     data["name"][:80],
                    "cron":     data["cron"],
                    "prompt":   data["prompt"],
                    "provider": data["provider"],
                    "enabled":  bool(data.get("enabled", True)),
                    "next_run": 0,
                    "last_run": 0,
                    "last_result": "",
                    "notify_telegram": bool(data.get("notify_telegram", False)),
                }
                _recompute_next_run(order)
                with _orders_lock:
                    _standing_orders.append(order)
                    _save_standing_orders()
                log.info(f"[orders] created {new_id}: {order['name']!r} ({order['cron']})")
                self._json({"order": order}); return

            if len(parts) >= 2:
                oid = parts[1]
                with _orders_lock:
                    order = next((o for o in _standing_orders if o["id"] == oid), None)
                if not order:
                    self._json({"error": "order not found"}, 404); return
                action = parts[2] if len(parts) >= 3 else None

                if action == "delete":
                    with _orders_lock:
                        _standing_orders[:] = [o for o in _standing_orders if o["id"] != oid]
                        _save_standing_orders()
                    log.info(f"[orders] deleted {oid}: {order['name']!r}")
                    self._json({"deleted": oid}); return

                if action == "run":
                    threading.Thread(target=_fire_standing_order, args=(order,), daemon=True).start()
                    self._json({"running": oid}); return

                # UPDATE — patch in-place
                if "cron" in data:
                    err = _validate_cron(data["cron"])
                    if err:
                        self._json({"error": f"cron invalid: {err}"}, 400); return
                if "provider" in data and data["provider"] not in PROVIDERS:
                    self._json({"error": f"unknown provider '{data['provider']}'"}, 400); return
                with _orders_lock:
                    for k in ("name", "cron", "prompt", "provider", "enabled", "notify_telegram"):
                        if k in data: order[k] = data[k]
                    _recompute_next_run(order)
                    _save_standing_orders()
                log.info(f"[orders] updated {oid}: {order['name']!r}")
                self._json({"order": order}); return

        # ── /briefing/refresh — rescan sources in the background ─
        if path == "/briefing/refresh":
            def _gen():
                try:
                    import importlib
                    import daily_briefing as _db
                    importlib.reload(_db)   # pick up source-list edits without restart
                    _db.generate_briefing()
                except Exception as ex:
                    log.exception(f"[BRIEFING] refresh failed: {ex}")
            threading.Thread(target=_gen, daemon=True).start()
            self._json({"refreshing": True})
            return

        # ── /briefing/dismiss | /briefing/install — flip item status ─
        if path == "/briefing/dismiss" or path == "/briefing/install":
            item_id = data.get("id", "")
            new_status = "dismissed" if path.endswith("dismiss") else "installed"
            briefing_file = PROJECT_DIR / "daily_briefing.json"
            if not briefing_file.exists():
                self._json({"error": "no briefing"}, 404)
                return
            try:
                briefing = json.loads(briefing_file.read_text(encoding="utf-8"))
                found = False
                for it in briefing.get("items", []):
                    if it.get("id") == item_id:
                        it["status"] = new_status
                        found = True
                        break
                if not found:
                    self._json({"error": "item not found"}, 404)
                    return
                briefing_file.write_text(json.dumps(briefing, indent=2, ensure_ascii=False), encoding="utf-8")
                self._json({"updated": item_id, "status": new_status})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        # ── /speak — raw binary audio, DO NOT JSON-parse ──────
        if path == "/speak":
            content_type = self.headers.get("Content-Type", "")
            suffix = ".ogg" if "ogg" in content_type else ".wav" if "wav" in content_type else ".webm"
            _qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            _voice = _normalize_voice(_qs.get("voice", ["data"])[0])
            log.info(f"/speak received {len(body)} bytes, content-type={content_type}, suffix={suffix}, voice={_voice}")
            try:
                result = full_pipeline(body, suffix, voice=_voice)
                log.info(f"/speak result: user={result.get('user_text','')!r} response={result.get('response_text','')!r} audio_b64_len={len(result.get('audio_b64',''))}")
                self._json(result)
            except Exception as e:
                log.exception(f"/speak pipeline error: {e}")
                self._json({"error": str(e)}, 500)
            return

        # ── /speak_stream — same as /speak but SSE per-sentence ─
        if path == "/speak_stream":
            content_type = self.headers.get("Content-Type", "")
            suffix = ".ogg" if "ogg" in content_type else ".wav" if "wav" in content_type else ".webm"
            _qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            _voice = _normalize_voice(_qs.get("voice", ["data"])[0])
            log.info(f"/speak_stream received {len(body)} bytes, content-type={content_type}, voice={_voice}")

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_cors()
            self.end_headers()

            _write_lock = threading.Lock()
            _stream_done = threading.Event()

            def send_sse(event_type: str, data_str: str) -> None:
                with _write_lock:
                    try:
                        chunk = f"event: {event_type}\ndata: {data_str}\n\n"
                        self.wfile.write(chunk.encode("utf-8"))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

            def _run() -> None:
                try:
                    stream_voice_pipeline(body, suffix, send_sse, voice=_voice)
                except Exception as e:
                    log.exception(f"/speak_stream pipeline error: {e}")
                    send_sse("error", json.dumps({"error": str(e)}))
                finally:
                    _stream_done.set()

            threading.Thread(target=_run, daemon=True).start()

            # SSE keepalive every 8 s so Windows/proxies don't drop the idle TCP connection
            while not _stream_done.wait(timeout=8.0):
                with _write_lock:
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
            return

        # ── All other POST routes expect JSON ─────────────────
        # Empty body is OK — many endpoints (like /briefing/refresh) take no
        # arguments and the frontend sends no body. Treat that as {}.
        if not body or not body.strip():
            data = {}
        else:
            try:
                data = json.loads(body)
            except Exception:
                log.warning(f"POST {path} — invalid JSON body")
                self.send_response(400)
                self.end_headers()
                return

        if path == "/project":
            global _project_path, _project_nodes, _project_text
            new_path = data.get("path", "").strip()
            # register_only: the frontend is opening a SEPARATE project window
            # and only needs the folder scanned for that pane's file-tree graph.
            # Such a window must NOT become the bridge's global cwd — that root
            # belongs solely to whichever pane the Captain re-roots explicitly.
            # Without this, every new window silently re-pointed the main
            # channel's working directory at the last-opened folder.
            register_only = bool(data.get("register_only"))
            if not new_path:
                if not register_only:
                    _project_path = ""; _project_nodes = []; _project_text = ""
                self._json({"cleared": True})
                return
            # Expand ~ / ~user and environment vars so spawn markers and the
            # frontend can pass "~/Documents/Foo" paths (as the system prompt's
            # own examples instruct). Without this, Path("~/...").is_dir() is
            # always False and the window/scan silently fails.
            p = Path(os.path.expanduser(os.path.expandvars(new_path)))
            if not p.is_dir():
                self._json({"error": "Directory not found"}, 400)
                return
            nodes, text = _scan_project(str(p))
            if register_only:
                log.info(f"[PROJECT] scanned {p} (register_only — global cwd unchanged) "
                         f"— {len(nodes)} entries")
            else:
                _project_path = str(p)
                _project_nodes, _project_text = nodes, text
                log.info(f"[PROJECT] loaded {_project_path} — {len(nodes)} entries")
            self._json({"path": str(p), "nodes": nodes, "count": len(nodes)})
            return

        elif path == "/create-folder":
            # Create a new project folder so the Captain can spin up a project
            # from the dashboard without leaving it. Body: {"name","parent"?}.
            # parent defaults to the Documents scan root (same root the docs
            # launcher browses). The new folder is NOT auto-adopted as cwd —
            # the frontend opens it as a workspace after this returns.
            raw_name = (data.get("name") or "").strip()
            if not raw_name:
                self._json({"error": "Folder name required"}, 400); return
            # A project name is a single folder — reject separators / traversal
            # / characters Windows forbids in a path component.
            if raw_name in (".", "..") or any(c in raw_name for c in '/\\:*?"<>|'):
                self._json({"error": "Invalid folder name"}, 400); return
            parent_raw = (data.get("parent") or "").strip()
            if parent_raw:
                parent = Path(os.path.expanduser(os.path.expandvars(parent_raw)))
            else:
                _docs = Path.home() / "Documents"
                parent = _docs if _docs.is_dir() else (Path.home() if Path.home().is_dir() else PROJECT_DIR)
            if not parent.is_dir():
                self._json({"error": "Parent folder not found"}, 400); return
            new_dir = parent / raw_name
            try:
                if new_dir.exists():
                    self._json({"error": "A folder with that name already exists"}, 409); return
                new_dir.mkdir(parents=False)
                log.info(f"[create-folder] created {new_dir}")
                self._json({"path": str(new_dir), "name": raw_name, "created": True})
            except Exception as e:
                log.exception(f"[create-folder] failed: {e}")
                self._json({"error": str(e)}, 500)
            return

        elif path == "/user/switch":
            # Flip the active Captain. Body: {"user": "<uid>"}. The switch
            if self._dashboard_only():
                return
            # flushes outgoing rolling history, repoints the per-user file
            # constants, reloads incoming history, and persists the selection
            # so the next bridge restart comes up on the same Captain.
            uid = (data.get("user") or data.get("id") or "").strip().lower()
            if not uid:
                self._json({"error": "missing 'user'"}, 400)
                return
            try:
                u = _switch_active_user(uid)
            except ValueError as e:
                self._json({"error": str(e)}, 404)
                return
            except Exception as e:
                log.exception(f"/user/switch failed: {e}")
                self._json({"error": str(e)}, 500)
                return
            self._json({"active": _ACTIVE_USER, "user": u})
            return

        elif path == "/user/profile":
            # Edit the active Captain's identity. Body may carry any of
            # {name, rank, accent, account_id, avatar}; absent fields are left
            # alone. The nickname saved here is what the header pill shows and
            # what Data is told to call the Captain on the next turn.
            if self._dashboard_only():
                return
            try:
                u = _update_user_profile(_ACTIVE_USER, data if isinstance(data, dict) else {})
            except ValueError as e:
                self._json({"error": str(e)}, 400)
                return
            except Exception as e:
                log.exception(f"/user/profile failed: {e}")
                self._json({"error": str(e)}, 500)
                return
            log.info(f"[users] profile updated for {_ACTIVE_USER}: {sorted(data)}")
            self._json({"active": _ACTIVE_USER, "user": u})
            return

        elif path == "/agents/avatar":
            # Set or clear one officer's picture. Body: {id, image}. An empty
            # image removes it. Only officers with a personality file on disk
            # can have one, so the avatar folder mirrors the real roster.
            if self._dashboard_only():
                return
            aid = (data.get("id") or "").strip().lower()
            image = data.get("image", "")
            if not re.fullmatch(r"[a-z0-9_-]{1,40}", aid):
                self._json({"error": "invalid agent id"}, 400); return
            if not isinstance(image, str):
                self._json({"error": "image must be a data URL or an empty string"}, 400); return
            if not (Path.home() / ".claude" / "agents" / f"{aid}.md").exists():
                self._json({"error": f"unknown agent '{aid}'"}, 404); return
            try:
                saved = _write_avatar(AGENT_AVATAR_DIR, aid, image)
            except ValueError as e:      # marketplace.MarketError subclasses ValueError
                self._json({"error": str(e)}, 400); return
            except Exception as e:
                log.exception(f"/agents/avatar failed: {e}")
                self._json({"error": str(e)}, 500); return
            log.info(f"[AGENTS] avatar {'saved' if saved else 'removed'} for {aid}")
            self._json({"id": aid, "avatar": _agent_avatar_url(aid)})
            return

        elif path == "/tts":
            text  = data.get("text", "").strip()
            voice = (data.get("voice") or local_voice.DEFAULT_VOICE).strip().lower()
            if not text:
                self._json({"error": "no text"}, 400)
                return
            try:
                wav_bytes, mime = local_voice.synthesize_long(text, voice=voice)
                self._json({
                    "audio_b64":  base64.b64encode(wav_bytes).decode(),
                    "audio_mime": mime,
                    "voice":      voice,
                })
            except ValueError as e:
                # unknown voice id / empty text — caller error, not a server fault
                self._json({"error": str(e)}, 400)
            except Exception as e:
                log.exception(f"/tts error: {e}")
                self._json({"error": str(e)}, 500)
            return

        elif path == "/shutdown":
            self._json({"shutting_down": True})
            threading.Thread(target=_do_shutdown, daemon=True).start()
            return

        elif path == "/update/apply":
            try:
                self._json(_update_apply())
            except Exception as e:
                log.exception(f"[update] apply failed: {e}")
                self._json({"status": "error", "message": str(e)}, 500)
            return

        elif path == "/reboot":
            # Restart the bridge in place. The REBOOT button hits the supervisor
            # on :7766 first; this endpoint is its fallback (Linux/systemd, or a
            # wedged-but-alive bridge). See _do_reboot for the mechanism.
            self._json({"ok": True, "rebooting": True})
            threading.Thread(target=_do_reboot, daemon=True).start()
            return

        elif path == "/power_core/ack":
            # Client confirms it displayed the breach popup; stop pending it.
            power_core_ack()
            self._json({"acknowledged": True})
            return

        elif path == "/power_core/reset":
            # Re-snapshot the baseline against current used_tokens.
            try:
                mem = build_memory_stats()
                new_baseline = power_core_reset(mem.get("used_tokens", 0))
                self._json({"baseline_tokens": new_baseline})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/heartbeat":
            # Browser keepalive. Query ?leaving=1 shortens grace to 5s (set by
            # beforeunload sendBeacon for fast shutdown on tab close).
            global _last_heartbeat, _lifecycle_leaving
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if qs.get("leaving") == ["1"]:
                _lifecycle_leaving = True
            else:
                _lifecycle_leaving = False
            _last_heartbeat = datetime.datetime.now()
            self._json({"ok": True})
            return

        elif path == "/desktop_control":
            # Toggle Data's desktop control on/off. POST {"enabled": true|false}.
            dc = _get_dc()
            if dc is None:
                self._json({"error": "desktop_control module unavailable; install pyautogui"}, 500)
                return
            try:
                want = bool(data.get("enabled", True))
                dc.set_enabled(want)
                self._json({"enabled": dc.is_enabled(), "available": dc.is_available()})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        # ── Computer-use HTTP surface ─────────────────────────────────
        # CLI providers (claude-cli, codex, gemini) can drive the desktop
        # by curling these endpoints. Same code paths as the API path's
        # native computer tool, so behavior matches across providers.
        elif path == "/computer/screenshot":
            # POST {"describe": false}. Saves PNG, returns {path, url, width,
            # height}. With describe=true, also adds a vision description.
            try:
                describe = bool((data or {}).get("describe", False))
                result = _computer_screenshot_capture(describe=describe)
                self._json(result)
            except Exception as e:
                log.exception("/computer/screenshot failed")
                self._json({"error": str(e)}, 500)
            return

        elif path == "/computer/click":
            # POST {"x": int, "y": int, "button"?: "left"|"right"|"middle", "clicks"?: int}
            try:
                d = data or {}
                msg = _desktop_call(lambda dc: dc.mouse_click(
                    d.get("x"), d.get("y"),
                    d.get("button", "left"), int(d.get("clicks", 1))
                ))
                self._json({"result": msg})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/computer/move":
            # POST {"x": int, "y": int}
            try:
                d = data or {}
                msg = _desktop_call(lambda dc: dc.mouse_move(d["x"], d["y"]))
                self._json({"result": msg})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/computer/drag":
            # POST {"start_x": int, "start_y": int, "end_x": int, "end_y": int}
            try:
                d = data or {}
                msg = _desktop_call(lambda dc: dc.mouse_drag(
                    d["start_x"], d["start_y"], d["end_x"], d["end_y"]))
                self._json({"result": msg})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/computer/type":
            # POST {"text": str}
            try:
                d = data or {}
                msg = _desktop_call(lambda dc: dc.type_text(d["text"]))
                self._json({"result": msg})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/computer/key":
            # POST {"keys": "enter"|"ctrl+c"|"win+r"|...} — comma-separate to chain
            try:
                d = data or {}
                msg = _desktop_call(lambda dc: dc.key_press(d["keys"]))
                self._json({"result": msg})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/computer/scroll":
            # POST {"amount": int, "x"?: int, "y"?: int}
            try:
                d = data or {}
                msg = _desktop_call(lambda dc: dc.scroll(
                    int(d["amount"]), d.get("x"), d.get("y")))
                self._json({"result": msg})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/accounts":
            # POST {action: "add"|"remove", account: {...}|label: "..."}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500)
                return
            action = data.get("action", "add")
            try:
                if action == "remove":
                    label = data.get("label") or (data.get("account") or {}).get("label")
                    if not label:
                        self._json({"error": "label required"}, 400); return
                    self._json(m.remove_account(label))
                else:
                    acct = data.get("account") or {k: v for k, v in data.items() if k != "action"}
                    self._json(m.add_account(acct))
            except Exception as e:
                log.exception("/mail/accounts failed")
                self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/oauth/start":
            # {label, provider} -> spawn the provider consent flow as a subprocess.
            # A browser opens on the operator's machine; on approval the child
            # writes the token and self-registers the inbox. Widget polls
            # /mail/accounts. provider in {"google","microsoft"} (default google).
            provider = (data.get("provider") or "google").strip().lower()
            default_label = "outlook" if provider == "microsoft" else "gmail"
            label = (data.get("label") or default_label).strip() or default_label
            try:
                if provider == "microsoft":
                    import microsoft_oauth as oauth_mod
                    script_name = "microsoft_oauth.py"
                    logname = "microsoft_oauth.log"
                    libs_hint = ("Microsoft auth library is not installed. "
                                 "Run: pip install msal")
                    secret_hint = ("No Microsoft client id found. Place a public-client "
                                   "app id JSON at %LOCALAPPDATA%\\hermes\\microsoft_client.json")
                else:
                    import gmail_oauth as oauth_mod
                    script_name = "gmail_oauth.py"
                    logname = "gmail_oauth.log"
                    libs_hint = ("Google auth libraries are not installed. "
                                 "Run: pip install google-auth google-auth-oauthlib")
                    secret_hint = ("No Google client secret found. Place a Desktop-app "
                                   "OAuth client JSON at %LOCALAPPDATA%\\hermes\\google_client_secret.json")
                if not oauth_mod.libs_available():
                    self._json({"error": libs_hint}, 400)
                    return
                if not oauth_mod.client_secret_present():
                    self._json({"error": secret_hint}, 400)
                    return
                _dash = Path(__file__).resolve().parent
                script = str(_dash / script_name)
                logdir = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "hermes"
                logdir.mkdir(parents=True, exist_ok=True)
                logf = open(logdir / logname, "ab", buffering=0)
                creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                subprocess.Popen([sys.executable, script, label],
                                 cwd=str(_dash),
                                 stdout=logf, stderr=logf,
                                 creationflags=creationflags)
                self._json({"ok": True, "launching": True, "label": label, "provider": provider})
            except Exception as e:
                log.exception("/mail/oauth/start failed")
                self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/mark":
            # {account, id, seen:bool, folder?}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            try:
                self._json(m.mark(data.get("account"), str(data.get("id")),
                                  bool(data.get("seen", True)),
                                  data.get("folder", "INBOX")))
            except Exception as e:
                log.exception("/mail/mark failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/flag":
            # {account, id, on:bool, folder?}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            try:
                self._json(m.flag(data.get("account"), str(data.get("id")),
                                  bool(data.get("on", True)),
                                  data.get("folder", "INBOX")))
            except Exception as e:
                log.exception("/mail/flag failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/move":
            # {account, id, dest, folder?}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            dest = data.get("dest")
            if not dest:
                self._json({"error": "dest required"}, 400); return
            try:
                self._json(m.move(data.get("account"), str(data.get("id")), dest,
                                  data.get("folder", "INBOX")))
            except Exception as e:
                log.exception("/mail/move failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/delete":
            # {account, id, folder?}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            try:
                self._json(m.delete(data.get("account"), str(data.get("id")),
                                    data.get("folder", "INBOX")))
            except Exception as e:
                log.exception("/mail/delete failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/summarize":
            # {account, id} → {summary}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            try:
                msg = m.read_message(data.get("account"), str(data.get("id")))
                if msg.get("error"):
                    self._json({"error": msg["error"]}, 500); return
                body = (msg.get("body") or "")[:8000]
                sys_p = ("You are Data, an email triage assistant. Summarize the email "
                         "in 2-3 tight sentences, then on a new line list any action "
                         "items as '- ' bullets (or 'No action needed.'). Be concise "
                         "and factual. No preamble.")
                usr = (f"From: {msg.get('from','')}\nSubject: {msg.get('subject','')}\n"
                       f"Date: {msg.get('date','')}\n\n{body}")
                summary = _mail_llm(usr, sys_p, tier="claude-cli-haiku")
                self._json({"summary": summary or "Could not generate a summary."})
            except Exception as e:
                log.exception("/mail/summarize failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/reply":
            # {account, id, instructions?, save_draft?} → {draft:{to,subject,body}, saved}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            try:
                msg = m.read_message(data.get("account"), str(data.get("id")))
                if msg.get("error"):
                    self._json({"error": msg["error"]}, 500); return
                body = (msg.get("body") or "")[:6000]
                instr = (data.get("instructions") or "").strip()
                sys_p = ("You are Data, drafting an email reply on the Captain's behalf. "
                         "Write only the reply body — no subject line, no 'Draft:' label, "
                         "no commentary. Match a warm, clear, professional tone. Keep it "
                         "concise. Do not invent facts or commitments. End with a simple sign-off.")
                usr = (f"Reply to this email.\n\nFrom: {msg.get('from','')}\n"
                       f"Subject: {msg.get('subject','')}\n\n{body}\n\n"
                       f"---\nExtra instructions from the Captain: {instr or '(none)'}")
                reply_body = _mail_llm(usr, sys_p, tier="claude-cli-sonnet")
                if not reply_body:
                    self._json({"error": "Could not draft a reply."}, 500); return
                to_addr = ""
                _fm = re.search(r"<([^>]+)>", msg.get("from", "") or "")
                to_addr = _fm.group(1) if _fm else (msg.get("from", "") or "")
                subj = msg.get("subject", "") or ""
                subj = subj if subj.lower().startswith("re:") else f"Re: {subj}"
                draft = {"to": to_addr, "subject": subj, "body": reply_body}
                saved = False
                if data.get("save_draft"):
                    dr = m.draft(to_addr, subj, reply_body,
                                 from_account=data.get("account"),
                                 in_reply_to=msg.get("message_id"))
                    saved = bool(dr.get("ok"))
                self._json({"draft": draft, "saved": saved})
            except Exception as e:
                log.exception("/mail/reply failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/triage":
            # {account?, folder?, limit?} → {items:[{account,id,priority,category,reason}]}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            try:
                limit = int(data.get("limit", 30))
                limit = max(1, min(limit, 60))
                msgs = [x for x in m.list_messages(data.get("account"),
                        data.get("folder", "INBOX"), limit, True) if not x.get("error")]
                if not msgs:
                    self._json({"items": []}); return
                lines = [f"{i}. [acct={x['account']} id={x['id']}] From: {x.get('from','')} | "
                         f"Subject: {x.get('subject','')}" for i, x in enumerate(msgs)]
                sys_p = ("You are Data, triaging an inbox. For EACH email assign a priority "
                         "(high|medium|low) and a short category (e.g. personal, work, "
                         "finance, newsletter, promo, security, social, receipt), plus a "
                         "brief reason (<=8 words). High = needs a human response or is "
                         "time-sensitive/important. Low = promo/newsletter/automated. "
                         "Return ONLY a JSON array of objects: "
                         '[{"account":"","id":"","priority":"","category":"","reason":""}] '
                         "using the exact account and id values given. No prose.")
                usr = "Emails:\n" + "\n".join(lines)
                items = _mail_llm_json(usr, sys_p, tier="claude-cli-haiku") or []
                # Keep only valid, known (account,id) pairs.
                valid = {(x["account"], x["id"]) for x in msgs}
                items = [it for it in items if isinstance(it, dict)
                         and (it.get("account"), str(it.get("id"))) in
                         {(a, str(i)) for a, i in valid}]
                self._json({"items": items})
            except Exception as e:
                log.exception("/mail/triage failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/agent":
            # {command, account?, folder?} → LLM plans inbox actions, bridge executes.
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            command = (data.get("command") or "").strip()
            if not command:
                self._json({"error": "command required"}, 400); return
            try:
                msgs = [x for x in m.list_messages(data.get("account"),
                        data.get("folder", "INBOX"), 40, False) if not x.get("error")]
                snapshot = [f"[acct={x['account']} id={x['id']} seen={x.get('seen')} "
                            f"flagged={x.get('flagged')}] {x.get('from','')} | "
                            f"{x.get('subject','')}" for x in msgs]
                sys_p = ("You are Data, the Captain's inbox agent. You both organize "
                         "the mail and answer questions about it, and you remember the "
                         "earlier turns of this conversation. You are given the recent "
                         "conversation, the current inbox, and a new instruction. Decide "
                         "any actions. Allowed ops: mark_read, mark_unread, flag, unflag, "
                         "move (needs dest folder), delete. Use the exact account and id "
                         "from the snapshot. NEVER delete unless the instruction clearly "
                         "asks to delete or trash. Return ONLY JSON: "
                         '{"report":"...", "actions":[{"op":"","account":"","id":"","dest":""}]}. '
                         "The report is shown to the Captain in a chat window, so write a "
                         "clear, genuinely helpful answer — a sentence or several, with "
                         "line breaks where useful; do not artificially truncate it. If "
                         "the Captain only asked a question (not an action), answer it in "
                         "report and return an empty actions array. dest only for move.")
                # Fold the recent conversation in so Data has memory of the thread.
                convo = ""
                history = data.get("history") or []
                if isinstance(history, list) and history:
                    lines = []
                    for t in history[-12:]:
                        if not isinstance(t, dict):
                            continue
                        who = "Captain" if t.get("role") == "user" else "Data"
                        txt = str(t.get("text") or "").strip()
                        if txt:
                            lines.append(f"{who}: {txt}")
                    if lines:
                        convo = "Recent conversation:\n" + "\n".join(lines) + "\n\n"
                usr = (convo + f"New instruction: {command}\n\nInbox:\n"
                       + "\n".join(snapshot or ["(empty)"]))
                plan = _mail_llm_json(usr, sys_p, tier="claude-cli-sonnet") or {}
                # The model may return the object {"report","actions"} OR, if it
                # skips the wrapper, a bare array of action dicts. Accept both.
                if isinstance(plan, list):
                    plan = {"actions": plan}
                elif not isinstance(plan, dict):
                    plan = {}
                actions = plan.get("actions") or []
                applied, errors = [], []
                for act in actions[:60]:
                    if not isinstance(act, dict):
                        continue
                    op = (act.get("op") or "").lower()
                    acct = act.get("account"); mid = str(act.get("id"))
                    try:
                        if op == "mark_read":
                            r = m.mark(acct, mid, True)
                        elif op == "mark_unread":
                            r = m.mark(acct, mid, False)
                        elif op == "flag":
                            r = m.flag(acct, mid, True)
                        elif op == "unflag":
                            r = m.flag(acct, mid, False)
                        elif op == "move":
                            r = m.move(acct, mid, act.get("dest") or "")
                        elif op == "delete":
                            r = m.delete(acct, mid)
                        else:
                            continue
                        (applied if r.get("ok") or r.get("deleted") else errors).append(
                            {"op": op, "id": mid, **({} if r.get("ok") else {"error": r.get("error")})})
                    except Exception as ex:
                        errors.append({"op": op, "id": mid, "error": str(ex)})
                report = plan.get("report") or f"Applied {len(applied)} action(s)."
                self._json({"report": report, "applied": applied,
                            "errors": errors, "count": len(applied)})
            except Exception as e:
                log.exception("/mail/agent failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/send":
            # {account, to, subject, body, cc?, bcc?, in_reply_to?, from_identity?}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            if not data.get("to") or not data.get("body"):
                self._json({"error": "to and body are required"}, 400); return
            try:
                self._json(m.send(
                    data.get("to"), data.get("subject", ""), data.get("body", ""),
                    from_account=data.get("account"),
                    from_identity=data.get("from_identity"),
                    cc=data.get("cc"), bcc=data.get("bcc"),
                    in_reply_to=data.get("in_reply_to")))
            except Exception as e:
                log.exception("/mail/send failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/mail/draft":
            # {account, to, subject, body, cc?, in_reply_to?, from_identity?}
            m = _get_mail()
            if m is None:
                self._json({"error": "mail module unavailable"}, 500); return
            try:
                self._json(m.draft(
                    data.get("to", ""), data.get("subject", ""), data.get("body", ""),
                    from_account=data.get("account"),
                    from_identity=data.get("from_identity"),
                    cc=data.get("cc"),
                    in_reply_to=data.get("in_reply_to")))
            except Exception as e:
                log.exception("/mail/draft failed"); self._json({"error": str(e)}, 500)
            return

        elif path == "/youtube/upload":
            # CLI-mode escape hatch for video upload. Body matches the
            # youtube_upload_video tool's input_schema 1:1. Same code path.
            try:
                result = tool_youtube_upload_video(data or {})
                self._json({"result": result})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/youtube/update":
            # CLI-mode escape hatch for video metadata edits.
            try:
                result = tool_youtube_update_video(data or {})
                self._json({"result": result})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/youtube/thumbnail":
            # CLI-mode escape hatch for thumbnail replacement.
            try:
                result = tool_youtube_set_thumbnail(data or {})
                self._json({"result": result})
            except Exception as e:
                self._json({"error": str(e)}, 500)
            return

        elif path == "/memory-compact":
            # Manual trigger from the dashboard. Synchronous so the UI can
            # show before/after numbers in the response toast.
            if not _memory_compact_lock.acquire(blocking=False):
                self._json({"ok": False, "error": "compaction already in progress"}, 429)
                return
            try:
                result = _compact_memory_file()
                self._json(result, 200 if result.get("ok") else 500)
            finally:
                _memory_compact_lock.release()
            return

        elif path == "/skill-save":
            category = data.get("category", "")
            name     = data.get("name", "")
            content  = data.get("content", "")
            if not category or not name:
                self._json({"error": "category and name required"}, 400)
                return
            if category == "claude-code":
                skill_path = CLAUDE_SKILLS_DIR / name / "SKILL.md"
            else:
                skill_path = SKILLS_DIR / category / name / "skill.md"
            if not skill_path.exists():
                self._json({"error": "skill not found"}, 404)
                return
            skill_path.write_text(content, encoding="utf-8")
            log.info(f"[SKILL-SAVE] {category}/{name} — {len(content)} chars ({skill_path.name})")
            self._json({"saved": True, "path": str(skill_path)})

        elif path == "/mode":
            global BRIDGE_MODE
            new_mode = data.get("mode", "")
            if new_mode not in ("api", "cli"):
                self._json({"error": "mode must be 'api' or 'cli'"}, 400)
                return
            BRIDGE_MODE = new_mode
            log.info(f"[MODE] switched to {BRIDGE_MODE}")
            self._json({"mode": BRIDGE_MODE})

        elif path == "/provider":
            # ACTIVE_EFFORT is declared here as well (rather than down in the
            # /effort branch) so the declaration precedes every use of it in
            # this handler - Python requires that ordering.
            global ACTIVE_PROVIDER, ACTIVE_EFFORT
            new_provider = data.get("provider", "")
            if new_provider not in PROVIDERS:
                self._json({"error": f"unknown provider; valid: {list(PROVIDERS.keys())}"}, 400)
                return
            if not _provider_available(new_provider):
                self._json({
                    "error":        f"provider '{new_provider}' is not available",
                    "install_hint": PROVIDERS[new_provider].get("install_hint", ""),
                }, 400)
                return
            # A buyer choosing a provider here is an EXPLICIT, sticky choice —
            # CLI-first selection and Ollama auto-connect must never override it.
            _set_active(new_provider, explicit=True)
            log.info(f"[PROVIDER] switched to {ACTIVE_PROVIDER} (explicit buyer choice)")
            self._json({"active": ACTIVE_PROVIDER, "providers": _list_providers(),
                        "effort": ACTIVE_EFFORT, "effort_levels": EFFORT_LEVELS})

        elif path == "/effort":
            # Global reasoning-effort level. Body: {"effort": "high"} — "" (or
            # "auto") hands the decision back to each CLI's own default.
            new_effort = _normalize_effort(data.get("effort", ""))
            if new_effort is None:
                self._json({"error": f"unknown effort; valid: {sorted(EFFORT_IDS)}"}, 400)
                return
            ACTIVE_EFFORT = new_effort
            _save_active_provider()   # same state file holds both
            log.info(f"[EFFORT] switched to {ACTIVE_EFFORT or '(auto)'}")
            self._json({"active": ACTIVE_EFFORT, "levels": _provider_effort_levels(ACTIVE_PROVIDER)})

        elif path == "/router/settings":
            # Body: a full or partial settings object, merged over the current
            # settings and validated strictly. Written atomically.
            if _auto_router is None:
                self._json({"error": "Auto is unavailable on this install"}, 503)
                return
            if not isinstance(data, dict):
                self._json({"error": "settings must be a JSON object"}, 400)
                return
            new_settings, errs = _auto_router.validate_settings(_merge_router_settings(data))
            if errs:
                self._json({"error": "; ".join(errs), "errors": errs}, 400)
                return
            try:
                _save_router_settings(new_settings)
            except OSError as e:
                self._json({"error": f"could not save settings: {e}"}, 500)
                return
            log.info(f"[ROUTER] settings saved: mode={new_settings['mode']} bias={new_settings['bias']}")
            self._json({"settings": _router_settings()})

        elif path == "/usage/refresh":
            # Re-read both subscription meters now (Claude via the CLI's
            # get_usage control request, no tokens; Codex via session files).
            _failover.refresh_claude(_provider_executable("claude-cli") or None)
            _failover.refresh_codex(_provider_executable("codex") or None)
            self._json(_failover.snapshot(ACTIVE_PROVIDER))

        elif path == "/failover":
            # Settings. Body: {"enabled": true|false} and/or
            # {"backup": "auto" | <provider id>}.
            if "enabled" not in data and "backup" not in data:
                self._json({"error": "send enabled and/or backup"}, 400)
                return
            if "enabled" in data and not isinstance(data.get("enabled"), bool):
                self._json({"error": "enabled must be true or false"}, 400)
                return
            if "backup" in data:
                backup = data.get("backup")
                if backup != _failover.BACKUP_AUTO:
                    if backup not in PROVIDERS or not _failover.family(backup):
                        self._json({"error": "backup must be auto or a Claude, Codex, "
                                             "Gemini or Ollama model"}, 400)
                        return
                    if not _provider_available(backup):
                        self._json({"error": f"{backup} is not installed",
                                    "install_hint": PROVIDERS[backup].get("install_hint", "")}, 400)
                        return
                _failover.set_backup(backup)
                log.info(f"[FAILOVER] backup model -> {backup}")
            if "enabled" in data:
                _failover.set_enabled(data["enabled"])
                log.info(f"[FAILOVER] switched {'on' if data['enabled'] else 'off'}")
            self._json(_failover.snapshot(ACTIVE_PROVIDER))

        elif path == "/models/refresh":
            if self._dashboard_only():
                return
            # Re-run the full model refresh now (synchronous; bounded by the
            # 6 s catalog download and the 25 s `grok models` timeouts).
            self._json(_run_model_refresh(network=True))

        elif path == "/llm/install":
            # Starts installs (npm, Ollama pulls, the x.ai installer), so only
            # the dashboard page itself may call it, never a drive-by POST.
            if self._dashboard_only():
                return
            # kind='ollama' → pull a local model;  kind='cli' → install a connector
            kind   = (data.get("kind") or "").strip()
            target = (data.get("target") or "").strip()
            if kind == "ollama":
                valid = {m["model"] for m in OLLAMA_CATALOG}
                if target not in valid or _mrefresh.is_cloud_model(target):
                    self._json({"error": f"unknown model '{target}'"}, 400); return
            elif kind == "cli":
                # Only allow the exact install commands from our connector catalog
                # (never run arbitrary shell from the client).
                cmds = {c["install_cmd"] for c in CONNECTOR_CATALOG if c["install_cmd"]}
                if target not in cmds:
                    self._json({"error": "install command not in connector catalog"}, 400); return
            else:
                self._json({"error": "kind must be 'ollama' or 'cli'"}, 400); return
            connect = bool(data.get("connect", False))
            job = _start_install_job(kind, target, connect=connect)
            self._json(job)

        elif path == "/upgrades/install":
            if self._dashboard_only():
                return
            # Install one catalog entry by id. Features flip instantly; every
            # other kind starts a background job polled via /llm/install_status.
            uid   = (data.get("id") or "").strip()
            entry = _upgrade_entry(uid)
            if not entry:
                self._json({"error": f"unknown upgrade '{uid}'"}, 400); return
            if entry["kind"] == "feature":
                on = _set_feature(uid, True)
                self._json({"id": uid, "kind": "feature", "enabled": on, "state": "done"})
            else:
                # Security gate (Worf): screen the install before any external
                # code runs. Bundled DATA-core items pass straight through under
                # the default policy; non-bundled ones are scanned and may be
                # held for confirmation or blocked outright.
                gate = _install_gate_check(entry, confirm=bool(data.get("confirm")))
                if not gate["allowed"]:
                    state = "needs_confirmation" if gate["needs_confirmation"] else "blocked"
                    self._json({"id": uid, "kind": entry["kind"], "state": state,
                                "gate": gate["verdict"]})
                    return
                job = _start_upgrade_install(entry)
                job = {**job, "gate": gate["verdict"]}
                self._json(job)

        elif path == "/upgrades/toggle":
            # Flip a feature flag on/off. Body: {id, on}.
            uid = (data.get("id") or "").strip()
            entry = _upgrade_entry(uid)
            if not entry or entry["kind"] != "feature":
                self._json({"error": f"'{uid}' is not a toggleable feature"}, 400); return
            on = _set_feature(uid, bool(data.get("on", True)))
            self._json({"id": uid, "enabled": on})

        elif path == "/clawdcursor/arm":
            # Arm / disarm desktop takeover. Body: {armed: bool}. Writes or
            # removes ~/.clawdcursor/consent; the MCP server refuses to act
            # until the consent file is present.
            want = bool(data.get("armed", True))
            try:
                armed = _clawd_set_armed(want)
                log.info(f"[CLAWD] desktop takeover {'ARMED' if armed else 'DISARMED'} by user")
                st = _clawd_status()
                st["armed"] = armed
                self._json(st)
            except Exception as e:
                self._json({"error": str(e)}, 500)

        elif path == "/agents":
            # Save one officer's personality file. Body: {id, content}.
            oid     = (data.get("id") or "").strip().lower()
            content = data.get("content")
            if not oid or not re.fullmatch(r"[a-z0-9_-]+", oid):
                self._json({"error": "invalid agent id"}, 400); return
            if not isinstance(content, str):
                self._json({"error": "content must be a string"}, 400); return
            target = Path.home() / ".claude" / "agents" / f"{oid}.md"
            if oid == "data" and not target.exists():
                # The main assistant's personality is the soul file the chat prompt reads.
                target = HERMES_DIR / "SOUL.md"
                target.parent.mkdir(parents=True, exist_ok=True)
            elif not target.exists():
                self._json({"error": f"unknown agent '{oid}'"}, 404); return
            try:
                target.write_text(content, encoding="utf-8")
            except Exception as e:
                self._json({"error": str(e)}, 500); return
            log.info(f"[AGENTS] saved personality file {target.name} ({len(content)} chars)")
            self._json({"saved": oid, "bytes": len(content.encode('utf-8'))})

        elif path == "/crew-memory":
            # Save the Captain's persistent memory file (COMPUTER_MEMORY.md).
            content = data.get("content")
            if not isinstance(content, str):
                self._json({"error": "content must be a string"}, 400); return
            try:
                COMPUTER_MEMORY_FILE.write_text(content, encoding="utf-8")
            except Exception as e:
                self._json({"error": str(e)}, 500); return
            log.info(f"[MEMORY] crew memory saved ({len(content)} chars)")
            self._json({"saved": True, "bytes": len(content.encode('utf-8'))})

        elif path == "/mail/provider":
            global MAIL_PROVIDER
            new_mp = (data.get("provider") or "").strip()
            # "" resets to the cloud default (per-task Claude tiers).
            if new_mp == "":
                MAIL_PROVIDER = ""
                _save_mail_provider()
                log.info("[MAIL_PROVIDER] reset to cloud default")
                self._json({"active": MAIL_PROVIDER})
                return
            if new_mp not in PROVIDERS:
                self._json({"error": f"unknown provider '{new_mp}'"}, 400)
                return
            if not _provider_available(new_mp):
                self._json({
                    "error":        f"provider '{new_mp}' is not available",
                    "install_hint": PROVIDERS[new_mp].get("install_hint", ""),
                }, 400)
                return
            MAIL_PROVIDER = new_mp
            _save_mail_provider()
            log.info(f"[MAIL_PROVIDER] switched to {MAIL_PROVIDER}")
            self._json({"active": MAIL_PROVIDER})

        elif path == "/voice/provider":
            global VOICE_PROVIDER
            new_voice = data.get("provider", "")
            if new_voice not in VOICE_PROVIDER_CHOICES:
                self._json({
                    "error": f"voice provider must be one of {list(VOICE_PROVIDER_CHOICES)}",
                }, 400)
                return
            if not _provider_available(new_voice):
                self._json({
                    "error":        f"voice provider '{new_voice}' is not available",
                    "install_hint": PROVIDERS[new_voice].get("install_hint", ""),
                }, 400)
                return
            VOICE_PROVIDER = new_voice
            log.info(f"[VOICE_PROVIDER] switched to {VOICE_PROVIDER}")
            self._json({"active": VOICE_PROVIDER})

        elif path == "/voice/tts_engine":
            engine = (data.get("engine") or "").strip()
            if engine not in local_voice.VALID_ENGINES:
                self._json({"error": f"engine must be one of {list(local_voice.VALID_ENGINES)}"}, 400)
                return
            try:
                local_voice.set_engine(engine)
            except Exception as e:
                self._json({"error": str(e)}, 500); return
            self._json({"engine": local_voice.ENGINE})

        elif path == "/voice/stt":
            # Update STT tuning (model / beam_size / best_of / compute_type /
            # vad_filter). Only keys actually present in the body are changed;
            # a model/compute change reloads lazily on the next spoken turn.
            patch = {k: data.get(k) for k in
                     ("model", "beam_size", "best_of", "compute_type", "vad_filter")
                     if data.get(k) is not None}
            try:
                cfg = local_voice.set_stt_config(**patch)
            except Exception as e:
                self._json({"error": str(e)}, 400); return
            self._json({"config": cfg, "models": local_voice.stt_catalog()})

        elif path == "/voice/stt/install":
            # Pre-download a Whisper model in the background so the first turn on
            # it is not slow. Idempotent; returns immediately with a status.
            model = (data.get("model") or "").strip()
            try:
                st = local_voice.start_install(model)
            except Exception as e:
                self._json({"error": str(e)}, 400); return
            self._json({"model": model, **st})

        elif path == "/stop":
            # Body may include {"project_path": "...", "pane_id": "..."} to
            # target ONE pane's subprocess. The pane_id is what lets two windows
            # on the same folder stop independently; without it, /stop falls
            # back to the path-only key (used by background callers).
            req_path = (data.get("project_path") or "").strip() if isinstance(data, dict) else ""
            req_pane = (data.get("pane_id") or "").strip() if isinstance(data, dict) else ""
            key = _history_key(req_path, req_pane)
            with _active_cli_procs_lock:
                proc = _active_cli_procs.get(key)
            if proc and proc.poll() is None:
                try:
                    setattr(proc, "_user_stopped", True)
                    _kill_proc_tree(proc)
                except Exception as e:
                    log.warning(f"[STOP] kill failed for key={key!r}: {e}")
                    self._json({"stopped": False, "reason": str(e)}); return
                log.info(f"[STOP] CLI subprocess tree killed by user (key={key!r})")
                self._json({"stopped": True, "key": key})
            else:
                self._json({"stopped": False, "reason": "no active process for that pane", "key": key})

        elif path == "/model":
            global MODEL
            new_model = data.get("model", "")
            allowed = ("sonnet", "opus", "fable", "claude-sonnet-5", "claude-opus-5-5", "claude-sonnet-4-6", "claude-opus-4-8")
            if new_model not in allowed:
                self._json({"error": f"model must be one of {allowed}"}, 400)
                return
            MODEL = new_model
            log.info(f"[MODEL] switched to {MODEL}")
            self._json({"model": MODEL})

        elif path == "/chat":
            # The brain holds shell, file and mail tools: dashboard page only.
            if self._dashboard_only():
                return
            message = data.get("message", "")
            project_path = data.get("project_path", "")
            # Per-pane id — every browser chat pane sends one ("main" for the
            # main pane, "ws<N>" for spawned workspace panes). Lets two windows
            # on the same folder keep separate transcripts + subprocesses.
            pane_id = data.get("pane_id", "")
            # Optional per-request provider override. Used by project windows
            # so each window can talk to a different model (e.g. one Codex,
            # one Claude, one Gemini) without changing the global pill.
            req_provider = data.get("provider", "")
            # Per-request agent (each chat pane has its own crew dropdown).
            # Mirrors the /chat_stream handling so project panes can chat
            # with a different officer than the main channel.
            req_crew = data.get("crew", "")
            if req_crew:
                _set_main_chat_crew(req_crew)
            # Inter-pane comms: fold the live open-pane roster into this turn so
            # the model knows which siblings it can address with <<send_to_pane>>.
            _pane_reminder = _format_open_panes_reminder(
                data.get("open_panes"), data.get("self_pane", "") or pane_id)
            if _pane_reminder and message:
                message = _pane_reminder + message
            attachments = data.get("attachments") or []
            if not message and not attachments:
                self._json({"error": "no message"}, 400)
                return
            if not req_provider and _auto_mode_on():
                req_provider = "auto"          # Auto mode: a blank choice means Auto
            if req_provider and req_provider not in PROVIDERS and req_provider != "auto":
                self._json({"error": f"unknown provider '{req_provider}'"}, 400)
                return
            if attachments:
                err = _validate_attachments(attachments)
                if err:
                    self._json({"error": err}, 400)
                    return
                # Transcribe audio FIRST and fold transcripts into message text;
                # the remaining (non-audio) attachments still need a multimodal
                # provider. Mirrors /chat_stream so the two endpoints stay in
                # sync on what's allowed.
                try:
                    message, attachments, _ = (
                        _transcribe_audio_attachments(message, attachments)
                    )
                except Exception as e:
                    log.exception(f"[chat] audio transcription failed: {e}")
                    self._json({"error": f"Audio transcription failed: {e}"}, 500)
                    return
                effective_pid = req_provider or ACTIVE_PROVIDER
                if attachments and effective_pid != "auto" and effective_pid not in _MULTIMODAL_PROVIDERS:
                    self._json({"error": (
                        f"Image / PDF / text attachments require a Claude provider. "
                        f"Active provider '{effective_pid}' is text-only — switch this "
                        f"window's model to any Claude option (API or CLI)."
                    )}, 400)
                    return
            log.info(f"/chat message={message!r} project_path={project_path!r} pane_id={pane_id!r} provider={req_provider or '(default)'} attachments={len(attachments)}")
            mark_user_activity()

            # Stage attachments on the per-request thread-local so the runner
            # (ask_hermes / ask_hermes_cli / provider runners) picks them up,
            # matching the /chat_stream flow.
            _request_attachments.list = attachments
            # Per-pane reasoning-effort override. Absent / unrecognized → the
            # globally selected level applies.
            _req_effort = _normalize_effort(data.get("effort"))
            if _req_effort is not None:
                _effort_override.level = _req_effort
            # Per-window response-style dial (length + technical depth).
            _style_override.length = _normalize_style_level(data.get("verbosity"))
            _style_override.depth = _normalize_style_level(data.get("tech_depth"))
            try:
                if req_provider:
                    response = _dispatch_with_provider(req_provider, message, project_path, pane_id)
                else:
                    response = dispatch(message, project_path=project_path, pane_id=pane_id)
            finally:
                _request_attachments.list = []
                _effort_override.level = None
                _style_override.length = None
                _style_override.depth = None

            log.info(f"/chat response={response!r}")
            self._json({"response": response})

        elif path == "/chat_stream":
            if self._dashboard_only():
                return
            message = data.get("message", "")
            project_path = data.get("project_path", "")
            # Per-pane id — see /chat for rationale. Two windows on the same
            # folder must send distinct pane_ids to avoid sharing history /
            # preempting each other's CLI subprocess.
            pane_id = data.get("pane_id", "")
            # Per-request provider override (same semantics as /chat).
            req_provider = data.get("provider", "")
            # Per-request reasoning-effort override (pane effort dropdown).
            # None = inherit the globally selected level.
            req_effort = _normalize_effort(data.get("effort"))
            # Auto "Try a stronger model": the lowest tier the router may use.
            req_min_tier = data.get("min_tier") if data.get("min_tier") in ("light", "mid", "top") else None
            # "Try a stronger model" sends the earlier turn id; only valid with min_tier.
            req_redo_of = str(data.get("redo_of") or "")[:64] if req_min_tier else ""
            req_raw_message = data.get("message", "")
            # Per-window response-style dial (length + technical depth sliders).
            # None = balanced default (no directive injected).
            req_style_len = _normalize_style_level(data.get("verbosity"))
            req_style_depth = _normalize_style_level(data.get("tech_depth"))
            # Per-request main-chat agent (panel-header name dropdown).
            req_crew = data.get("crew", "")
            if req_crew:
                _set_main_chat_crew(req_crew)
            # Inter-pane comms: fold the live open-pane roster into this turn so
            # the model knows which siblings it can address with <<send_to_pane>>.
            _pane_reminder = _format_open_panes_reminder(
                data.get("open_panes"), data.get("self_pane", "") or pane_id)
            if _pane_reminder and message:
                message = _pane_reminder + message
            attachments = data.get("attachments") or []
            if not message and not attachments:
                self._json({"error": "no message"}, 400)
                return
            # A reply still running in this pane (the page may have stopped
            # listening, e.g. after the computer slept): starting a new turn
            # would tree-kill it, so ask first. The dashboard resends with
            # replace=true once the user says to stop it.
            if not data.get("replace"):
                live = _live_turn_on_pane(_history_key(project_path, pane_id))
                if live:
                    log.info(f"[chat_stream] reply still running in this pane, asking before replacing it: {live}")
                    self._json({"error": "A reply is still running in this window.",
                                "busy": True, **live}, 409)
                    return
            if not req_provider and _auto_mode_on():
                req_provider = "auto"          # Auto mode: a blank choice means Auto
            if req_provider and req_provider not in PROVIDERS and req_provider != "auto":
                self._json({"error": f"unknown provider '{req_provider}'"}, 400)
                return
            transcript_log_lines: list = []
            if attachments:
                err = _validate_attachments(attachments)
                if err:
                    self._json({"error": err}, 400)
                    return
                # Transcribe audio FIRST and fold transcripts into message text;
                # this happens before provider gating so audio works with every
                # provider, including text-only ones.
                try:
                    message, attachments, transcript_log_lines = (
                        _transcribe_audio_attachments(message, attachments)
                    )
                except Exception as e:
                    log.exception(f"[chat_stream] audio transcription failed: {e}")
                    self._json({"error": f"Audio transcription failed: {e}"}, 500)
                    return
                # Now gate the REMAINING (non-audio) attachments — those still
                # need a multimodal provider.
                effective_pid = req_provider or ACTIVE_PROVIDER
                if attachments and effective_pid != "auto" and effective_pid not in _MULTIMODAL_PROVIDERS:
                    self._json({"error": (
                        f"Image / PDF / text attachments require a Claude provider. "
                        f"Active provider '{effective_pid}' is text-only — switch to "
                        f"any Claude option (API or CLI) in the model selector."
                    )}, 400)
                    return
            log.info(f"/chat_stream message={message!r} pane_id={pane_id!r} provider={req_provider or '(default)'} attachments={len(attachments)} audio_transcribed={len(transcript_log_lines)}")
            mark_user_activity()

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_cors()
            self.end_headers()

            # Lock prevents interleaved writes from stream thread + keepalive thread
            _write_lock = threading.Lock()
            _stream_done = threading.Event()
            # Last time a *visible* SSE event (thinking/token/meta/error/done)
            # went out. Drives two safety mechanisms:
            #   1. The done-safety-net in _run_stream's outer finally.
            #   2. The liveness-pulse in the keepalive loop — if the runner
            #      goes silent for 30s the Captain gets a "still working" beat
            #      so he can tell the difference between busy and wedged.
            _last_activity_ts = [time.time()]
            _done_sent = [False]

            def send_sse(event_type, text):
                # System Health: feed model output chunks into the engine gauge
                # so token velocity spools up while Data is mid-response.
                if event_type == 'token' and isinstance(text, str):
                    record_stream_chunk(text)
                if event_type == 'done':
                    # Idempotent — drop duplicate done events so the safety
                    # net doesn't double-emit on top of a runner that already
                    # sent one.
                    if _done_sent[0]:
                        return
                    _done_sent[0] = True
                _last_activity_ts[0] = time.time()
                with _write_lock:
                    try:
                        chunk = f"event: {event_type}\ndata: {json.dumps({'text': text})}\n\n"
                        self.wfile.write(chunk.encode('utf-8'))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass

            crew_owner = _ACTIVE_USER
            crew_officer = req_crew or MAIN_CHAT_CREW

            def _run_stream():
                llm_stream_start()   # bumps System Health LLM in-flight counter
                ok = False           # flipped to True only on clean runner return; drives Shields
                _crew_tid = None     # Crew Deck: this turn in the activity tracker
                try:
                    # Route conversation_history to the per-(project, pane)
                    # bucket for this thread. Without the pane_id, two panes
                    # pointed at the same folder would share one bucket and
                    # Data would conflate their conversations.
                    _bind_history(project_path, pane_id)
                    pid = req_provider or ACTIVE_PROVIDER
                    log.info(f"[DISPATCH-STREAM] provider={pid} history_key={_history_state.key!r}")
                    if req_redo_of:
                        _drop_redo_exchange(req_raw_message)
                    if _crew:
                        _crew_tid = _crew.begin_turn("chat", pane=_history_state.key, project=project_path,
                                                     provider=pid, officer=crew_officer, owner=crew_owner)
                    # Wrap send_sse to intercept spawn_workspaces marker blocks
                    # — lets CLI providers (claude-cli, codex, gemini) trigger
                    # the spawn even though they don't see our structured tools.
                    filtered_sse = _marker_filter_sse(send_sse)
                    # Surface any audio transcripts the HTTP layer produced
                    # as thinking lines, so the user sees what Whisper heard
                    # before the LLM starts streaming.
                    for _line in transcript_log_lines:
                        filtered_sse('thinking', _line)
                    prev_id = getattr(_provider_override, "id", None)
                    if req_provider and req_provider != "auto":
                        _provider_override.id = req_provider
                    # Same pattern for the reasoning-effort dial — set on THIS
                    # worker thread so the CLI runners pick it up, cleared below.
                    prev_effort = getattr(_effort_override, "level", None)
                    if req_effort is not None:
                        _effort_override.level = req_effort
                    # Response-style dial - same per-thread pattern so _load_soul
                    # picks it up when it builds the system prompt.
                    prev_style_len = getattr(_style_override, "length", None)
                    prev_style_depth = getattr(_style_override, "depth", None)
                    _style_override.length = req_style_len
                    _style_override.depth = req_style_depth
                    # Stage attachments for the runner thread (read by
                    # ask_hermes_stream via _request_attachments).
                    _request_attachments.list = attachments
                    try:
                        try:
                            _run_turn_with_failover(
                                pid, message, project_path,
                                _crew.tap(filtered_sse, _crew_tid) if _crew_tid else filtered_sse,
                                min_tier=req_min_tier, redo_of=req_redo_of or None)
                            ok = True
                        except Exception as runner_err:
                            # The runner exited via an uncaught exception
                            # before it could send `done`. Log it loudly and
                            # surface a one-line apology so the Captain sees
                            # something instead of a frozen spinner. The
                            # outer finally then emits the safety-net done.
                            log.exception(f"[DISPATCH-STREAM] runner crashed: {runner_err}")
                            try:
                                send_sse('token', f"\n\nMy neural matrix encountered an internal error, Captain. ({runner_err})")
                            except Exception:
                                pass
                    finally:
                        _request_attachments.list = []
                        try:
                            filtered_sse.finalize()
                        except Exception as fin_err:
                            log.exception(f"[DISPATCH-STREAM] filtered_sse.finalize() raised: {fin_err}")
                        if req_provider:
                            _provider_override.id = prev_id
                        if req_effort is not None:
                            _effort_override.level = prev_effort
                        _style_override.length = prev_style_len
                        _style_override.depth = prev_style_depth
                finally:
                    # Safety net — if the runner exited (cleanly or via
                    # exception) without sending `done`, send it now so the
                    # frontend's stream loop terminates instead of spinning
                    # forever on keepalives.
                    if not _done_sent[0]:
                        log.warning("[DISPATCH-STREAM] runner exited without 'done' — emitting safety-net done")
                        try:
                            send_sse('done', '')
                        except Exception:
                            pass
                    _record_llm_result(ok)
                    llm_stream_end()
                    if _crew_tid:
                        _crew.end_turn(_crew_tid, ok)
                    _stream_done.set()

            threading.Thread(target=_run_stream, daemon=True).start()

            # Keepalive loop. Two jobs:
            #   1. Every 8s, write an SSE comment so Windows/proxies don't
            #      drop the idle TCP connection.
            #   2. If 30s elapses with no visible SSE event (thinking/token),
            #      emit a "*still working — Ns since last activity*" beat so
            #      the Captain can tell the difference between a busy runner
            #      and a wedged one. Without this, an LLM doing a long tool
            #      chain looks identical to a hang for minutes at a time.
            LIVENESS_IDLE_THRESHOLD = 30.0   # seconds of silence before first beat
            LIVENESS_BEAT_INTERVAL  = 30.0   # seconds between beats once silent
            _next_liveness_beat = [_last_activity_ts[0] + LIVENESS_IDLE_THRESHOLD]
            _stream_t0 = time.time()
            while not _stream_done.wait(timeout=8.0):
                # 1. Keepalive comment.
                with _write_lock:
                    try:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        break
                # 2. Liveness pulse — emit a visible beat if the runner has
                #    been silent past the threshold. Skip if we've already
                #    received `done` between waits, or if the connection just
                #    broke above.
                if _done_sent[0]:
                    continue
                now = time.time()
                idle_for = now - _last_activity_ts[0]
                if idle_for >= LIVENESS_IDLE_THRESHOLD and now >= _next_liveness_beat[0]:
                    elapsed_total = now - _stream_t0
                    beat = f"*still working — {int(idle_for)}s since last activity, {int(elapsed_total)}s total*"
                    # Write the beat directly through the wire — bypass
                    # send_sse so we DON'T reset _last_activity_ts. The
                    # runner is what we're watching for liveness, not
                    # our own heartbeats. If the runner stays silent
                    # for 60s, idle_for keeps climbing past 60 and the
                    # beat reflects the real silence the Captain is
                    # waiting through.
                    with _write_lock:
                        try:
                            chunk = f"event: thinking\ndata: {json.dumps({'text': beat})}\n\n"
                            self.wfile.write(chunk.encode('utf-8'))
                            self.wfile.flush()
                        except (BrokenPipeError, ConnectionResetError, OSError):
                            break
                    # Space the beats so we don't spam — next beat is
                    # BEAT_INTERVAL from now (still gated by the silence
                    # threshold too, so a runner that wakes up resets
                    # the cycle naturally).
                    _next_liveness_beat[0] = now + LIVENESS_BEAT_INTERVAL

        else:
            self.send_response(404)
            self.end_headers()

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_cors()
        self.end_headers()
        self.wfile.write(body)

    def _send_avatar(self, path: Path):
        """Serve a stored avatar. The bytes were validated as PNG/JPEG on
        upload; nosniff and a no-script CSP keep them inert if that ever
        changes. Callers resolve the path themselves — this never takes one
        from the query string."""
        try:
            raw = path.read_bytes()
        except OSError as e:
            self._json({"error": str(e)}, 404); return
        self.send_response(200)
        self.send_header("Content-Type", "image/png" if path.suffix == ".png" else "image/jpeg")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_cors()
        self.end_headers()
        self.wfile.write(raw)


# Voice readiness gate — set when both Whisper and F5-TTS finish loading.
# /voice/full blocks on this so a request that arrives mid-warmup doesn't
# contend with the in-progress model load for GPU memory (which previously
# caused STT to balloon from ~3s to ~50s).
_voice_ready = threading.Event()

def _prevent_system_sleep() -> None:
    """Tell Windows: do not sleep while this process is alive.
    Uses SetThreadExecutionState with ES_CONTINUOUS | ES_SYSTEM_REQUIRED.
    Lock is released automatically when the bridge exits."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ES_CONTINUOUS       = 0x80000000
        ES_SYSTEM_REQUIRED  = 0x00000001
        # We only block system sleep, NOT display sleep — the monitor can still
        # turn off / lock; only the kernel power-state stays awake.
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        ret = ctypes.windll.kernel32.SetThreadExecutionState(flags)
        if ret:
            log.info("[power] system sleep blocked while bridge is alive")
        else:
            log.warning("[power] SetThreadExecutionState returned 0 — sleep not blocked")
    except Exception as e:
        log.exception(f"[power] failed to block sleep: {e}")


def _start_cloudflared_if_configured() -> None:
    """Spawn cloudflared (Cloudflare Tunnel) detached + silent if a token is
    in the env. Idempotent — skips if cloudflared is already running. Writes
    to dashboard/cloudflared.log so the UI can read the URL via /tunnel_url."""
    token = os.environ.get("CLOUDFLARE_TUNNEL_TOKEN", "").strip()
    if not token:
        log.info("[tunnel] CLOUDFLARE_TUNNEL_TOKEN not set — skipping cloudflared")
        return
    # Already running?
    try:
        out = subprocess.check_output(
            ["cmd", "/c", "tasklist", "/FI", "IMAGENAME eq cloudflared.exe"],
            text=True, timeout=5,
        )
        if "cloudflared.exe" in out:
            log.info("[tunnel] cloudflared already running — reusing existing process")
            return
    except Exception:
        pass
    # Locate the binary
    cf_paths = [
        Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
        Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
    ]
    import shutil as _sh
    cf_exe = _sh.which("cloudflared") or _sh.which("cloudflared.exe")
    if not cf_exe:
        for p in cf_paths:
            if p.exists(): cf_exe = str(p); break
    if not cf_exe:
        log.warning("[tunnel] cloudflared not found — install via `winget install Cloudflare.cloudflared`")
        return
    log_file = Path(__file__).parent / "cloudflared.log"
    try:
        # Detached + no window so the tunnel survives independent of how the
        # bridge was started (.bat / .vbs / IDE / watchdog).
        DETACHED, NO_WIN = 0x00000008, 0x08000000
        subprocess.Popen(
            [cf_exe, "tunnel", "--no-autoupdate",
             "--logfile", str(log_file),
             "run", "--token", token],
            creationflags=DETACHED | NO_WIN,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        log.info(f"[tunnel] cloudflared launched detached — exe={cf_exe}")
    except Exception as e:
        log.exception(f"[tunnel] failed to start cloudflared: {e}")


VOICE_IDLE_UNLOAD_SECONDS = 900  # release VRAM after 15 min of no voice activity

# ── Voice-stack import probe (retail) ─────────────────────────────────────
# The voice dependencies (kokoro-onnx, faster-whisper, CPU-only) are baked into
# the embedded Python at install time by tools\prep_runtime.ps1, so a fresh
# retail install already has them on disk. There is NO runtime install path —
# this subsystem only PROBES whether the baked-in wheels actually import, so the
# dashboard can report an accurate availability/error state.

# Cached result of the real import probe. find_spec only proves the wheels are
# ON DISK, not that they IMPORT — on a fresh Windows box they install fine but
# fail to load when the C++ runtime (msvcp140.dll) is absent. We must actually
# import them to know the truth, so the install flow does not loop forever.
_voice_probe_cache = {"checked": False, "ok": False, "error": ""}
_voice_probe_lock  = threading.Lock()


def _probe_voice_import(force: bool = False) -> tuple[bool, str]:
    """Actually import the voice deps in a child interpreter and cache the
    result. A child process is used so a hard DLL-load failure (which can abort
    the whole process on Windows) cannot take the bridge down with it. Returns
    (importable, error_message)."""
    with _voice_probe_lock:
        if _voice_probe_cache["checked"] and not force:
            return _voice_probe_cache["ok"], _voice_probe_cache["error"]
        ok, err = False, ""
        try:
            code = "import numpy, soundfile, kokoro_onnx, faster_whisper"
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
            p = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True, text=True, timeout=90, creationflags=flags,
            )
            ok = (p.returncode == 0)
            if not ok:
                tail = (p.stderr or p.stdout or "import failed").strip().splitlines()
                err = (tail[-1] if tail else "import failed")[:300]
        except Exception as e:
            err = f"{type(e).__name__}: {e}"[:300]
        _voice_probe_cache.update({"checked": True, "ok": ok, "error": err})
        return ok, err


def _voice_import_error_text() -> str:
    """Best available reason voice is unavailable, for the dashboard band."""
    if _VOICE_AVAILABLE:
        return ""
    return _VOICE_IMPORT_ERROR or _voice_probe_cache.get("error", "")


def _voice_deps_present() -> bool:
    """True only if the voice wheels actually IMPORT in this interpreter — not
    merely that they are installed on disk."""
    ok, _ = _probe_voice_import()
    return ok


def _warmup_voice_models():
    """Pre-load Whisper (STT) + F5-TTS in a background thread at startup so the
    Captain does not pay the ~10-90s cold-start on the first voice request of a
    session. `_voice_ready` is set only after both models finish loading — or
    on failure, so the system degrades to lazy-load-on-request rather than
    blocking voice forever. The idle watcher still releases VRAM after
    VOICE_IDLE_UNLOAD_SECONDS of silence; the first request after an
    idle-unload re-pays the cold start."""
    def _bg():
        t0 = time.time()
        try:
            log.info("[warmup] pre-loading voice models (Whisper + F5-TTS)...")
            local_voice.warmup()
            log.info(f"[warmup] voice models ready in {time.time() - t0:.1f}s")
        except Exception as e:
            log.exception(
                f"[warmup] voice model preload failed: {e} — "
                f"falling back to lazy-load on first request")
        finally:
            _voice_ready.set()
    threading.Thread(target=_bg, daemon=True, name="voice-warmup").start()


if __name__ == "__main__":
    # Bind to loopback only by default (security hardening 2026-06-27). Binding
    # to 0.0.0.0 exposed the bridge — which runs commands and writes files — to
    # everyone on the local network. The dashboard runs on the same machine, so
    # 127.0.0.1 is all that is needed. To intentionally expose to LAN/tunnel
    # (e.g. phone access), set LCARS_BIND_HOST=0.0.0.0 and confirm the
    # X-Data-Token auth gate is configured.
    BIND_HOST = os.environ.get("LCARS_BIND_HOST", "127.0.0.1").strip() or "127.0.0.1"
    server = ThreadingHTTPServer((BIND_HOST, PORT), Handler)
    import crew_deck
    crew_deck.initialize(globals())
    # A fresh bridge process means DATA is deliberately online — drop any stale
    # offline marker so the supervisor's crash-watcher treats future deaths as
    # crashes to heal (not as an intended shutdown).
    try:
        (Path(__file__).resolve().parent / ".data_offline").unlink(missing_ok=True)
    except Exception:
        pass
    # Seed the crew personality files into ~/.claude/agents/ if missing. Retail
    # ships none and the installer creates none, so without this a fresh machine
    # shows an empty Settings -> Crew Personalities roster and cannot spawn the
    # crew. No-clobber: a Captain's own edited files are always left untouched.
    try:
        _seeded = seed_crew_agents()
        if _seeded:
            print(f"Crew personalities seeded to {crew_agents_dir()}: {', '.join(_seeded)}")
    except Exception as _e:
        log.warning("[crew] startup seed failed: %s", _e)
    try:
        _backfilled = backfill_crew_models()
        if _backfilled:
            print(f"Crew model tier added to: {', '.join(_backfilled)}")
    except Exception as _e:
        log.warning("[crew] model backfill failed: %s", _e)
    # Local-model briefing: every Captain without one gets the shipped template
    # (no-clobber), so small local models carry a short memory instead of a digest.
    try:
        _briefed = _seed_local_briefing()
        if _briefed:
            print(f"Local-model briefing seeded for: {', '.join(_briefed)}")
    except Exception as _e:
        log.warning("[OLLAMA] local briefing seed failed: %s", _e)

    print(f"DATA Bridge Server online at http://localhost:{PORT}")
    print(f"Hermes directory: {HERMES_DIR}")
    print(f"Memory file: {MEMORY_FILE}")
    print(f"Voice models pre-loading in background (idle-unload after {VOICE_IDLE_UNLOAD_SECONDS}s)")
    _warmup_voice_models()
    local_voice.start_idle_watcher(idle_seconds=VOICE_IDLE_UNLOAD_SECONDS)

    # Osiris page: loopback pass-through so the dashboard can frame the live
    # camera map at osirisai.live (the site sends X-Frame-Options). It binds
    # 127.0.0.1 only and is never routed through the tunnel. Optional: a failure
    # here is logged and never blocks boot.
    try:
        import osiris_proxy
        osiris_proxy.start()
    except Exception as e:
        log.warning(f"Osiris proxy unavailable: {e}")

    # Keep Windows awake while Data is running so the tunnel + Telegram bot
    # remain reachable 24/7 even when the Captain isn't using the PC.
    _prevent_system_sleep()

    # Cloudflare Tunnel — spawn detached so the public URL stays up regardless
    # of how the bridge was started (desktop shortcut, watchdog, IDE, etc.)
    _start_cloudflared_if_configured()
    # Model refresh, local pass: point every brain at the newest model this
    # machine's CLIs and Ollama report, before the active brain is restored.
    _run_model_refresh(network=False)
    # Active brain: restore the persisted provider if it is still available
    # (so a connected local model survives a restart on a machine with no CLI).
    _load_active_provider()
    # Model refresh, network pass (download list from GitHub + `grok models`)
    # on a background thread so startup never waits on the internet.
    _start_model_refresh_thread()
    # Usage meter + limit failover: restore state (any active limit and the
    # Settings switch), then poll both subscriptions in the background.
    _failover.init(PROJECT_DIR / "provider_failover_state.json")
    _cli_resume.init(PROJECT_DIR / "cli_resume_state.json")
    _failover.start_poller(lambda: _provider_executable("claude-cli") or None,
                           lambda: _provider_executable("codex") or None)
    # Email-cockpit brain: restore the persisted mail model (cloud default or a
    # local Ollama model the buyer picked for privacy).
    _load_mail_provider()
    # Standing orders: load from disk, recompute next_run for each, start scheduler
    _load_standing_orders()
    # Background jobs: restore the registry (a job that was running when the
    # bridge died is marked orphaned and reported once) and sweep stale logs.
    _bg_load()
    _bg_sweep_logs()
    # Turns that were mid-reply when the last bridge died: archive what they
    # had streamed, marked as interrupted, so the work is not lost.
    _recover_interrupted_turns()
    # Bundled skills: copy any new or updated DATA-core skill (for example the
    # Mac skills a self-update just delivered) into the live skill folders.
    # Retail installs only; it never overwrites a skill the user edited.
    if not (PROJECT_DIR / ".git").exists():
        def _startup_skill_sync():
            try:
                import install_skills
                res = install_skills.sync_quiet()
                if res.get("installed") or res.get("refreshed"):
                    log.info(f"[skills] bundle sync: installed {res.get('installed')}, "
                             f"updated {res.get('refreshed')}")
            except Exception as e:
                log.warning(f"[skills] bundle sync skipped: {e}")
        threading.Thread(target=_startup_skill_sync, daemon=True, name="skill-sync").start()
    # The Potential Upgrades scan was retired by the Captain — purge any copy a
    # prior version auto-seeded so it never runs or reappears. (The page lives
    # under Settings > UPGRADES now; the manual REFRESH button still works.)
    with _orders_lock:
        _before = len(_standing_orders)
        _standing_orders[:] = [o for o in _standing_orders if o.get("id") != "so-upgrades-refresh"]
        if len(_standing_orders) != _before:
            _save_standing_orders()
            log.info("[orders] removed retired so-upgrades-refresh")
        # Auto-seed the daily dashboard self-update scan. Harmless on the dev
        # git clone (self_update.py self-guards and no-ops there); on a retail
        # install it scans GitHub and downloads any changed dashboard files.
        _existing_update = next(
            (o for o in _standing_orders if o.get("id") == "so-dashboard-update"), None)
        if _existing_update is None:
            _standing_orders.append({
                "id":       "so-dashboard-update",
                "name":     _UPDATE_ORDER_NAME,
                "cron":     "0 4 * * *",                  # daily 04:00, off-peak
                "prompt":   _UPDATE_ORDER_PROMPT,
                # Cosmetic only — the update runs as pure Python and never
                # dispatches to a provider. Seed it to whatever brain is actually
                # installed so the edit dialog never shows a disabled 'n/a' entry.
                "provider": _pick_seed_provider(),
                # Off by default: updates are offered via the startup popup
                # (UPDATE NOW / NOT NOW). Users can still enable this order.
                "enabled":  False,
                "action":   "update_dashboard",
                "auto_restart": True,                     # download+apply, then relaunch the bridge to activate
                "next_run": 0,
                "last_run": 0,
                "last_result": "",
                "notify_telegram": False,
            })
            log.info("[orders] auto-seeded so-dashboard-update (daily 04:00)")
        else:
            # Self-heal a shipped/older copy so it never looks Claude-tied. Repoint
            # the (cosmetic) provider to an installed brain if the stored one is not
            # available on this box, and refresh the user-facing name/prompt text.
            _healed = False
            if not _provider_available(_existing_update.get("provider", "")):
                _existing_update["provider"] = _pick_seed_provider()
                _healed = True
            if _existing_update.get("name") != _UPDATE_ORDER_NAME:
                _existing_update["name"] = _UPDATE_ORDER_NAME
                _healed = True
            if _existing_update.get("prompt") != _UPDATE_ORDER_PROMPT:
                _existing_update["prompt"] = _UPDATE_ORDER_PROMPT
                _healed = True
            if _healed:
                log.info(f"[orders] self-healed so-dashboard-update "
                         f"(provider={_existing_update['provider']})")
        for _o in _standing_orders:
            _recompute_next_run(_o)
        _save_standing_orders()
    print(f"Loaded {len(_standing_orders)} standing order(s).")
    threading.Thread(target=_scheduler_loop, daemon=True).start()

    # Resume only the bot explicitly configured in Settings > Remote Access.
    try:
        REMOTE_ACCESS.start()
    except Exception as _e:
        log.exception(f"[telegram] startup failed: {_e}")

    # Auth status banner so the Captain sees right away whether a token is required
    if DATA_BRIDGE_TOKEN:
        print(f"Auth: token required (X-Data-Token header). Token length: {len(DATA_BRIDGE_TOKEN)}")
    else:
        print("Auth: local access; remote API requests require a configured access key.")
    # Browser-coupled shutdown is opt-in; missing heartbeats do not prove exit.
    if _LIFECYCLE_MODE == "auto":
        def _lifecycle_watcher():
            global _last_heartbeat, _lifecycle_leaving
            while True:
                time.sleep(5)
                if REMOTE_ACCESS.keep_running:
                    # Reset the grace period while background access is enabled.
                    # Turning it off later must not cause an immediate shutdown.
                    _last_heartbeat = datetime.datetime.now()
                    _lifecycle_leaving = False
                    continue
                if _last_heartbeat is None:
                    continue  # browser hasn't connected yet — don't shut down on boot
                gap = (datetime.datetime.now() - _last_heartbeat).total_seconds()
                threshold = _LIFECYCLE_LEAVING_GRACE_SECS if _lifecycle_leaving else _LIFECYCLE_GRACE_SECS
                if gap > threshold:
                    log.info(f"[LIFECYCLE] No heartbeat for {gap:.0f}s (leaving={_lifecycle_leaving}) — shutting down (supervisor preserved for one-click reboot)")
                    threading.Thread(target=lambda: _do_shutdown(preserve_supervisor=True), daemon=True).start()
                    return
        threading.Thread(target=_lifecycle_watcher, daemon=True).start()
        print(f"Lifecycle: auto-shutdown when browser disconnects (grace {_LIFECYCLE_GRACE_SECS}s)")
    else:
        print("Lifecycle: daemon mode — will NOT auto-shutdown when browser closes")
    print("Press Ctrl+C to shut down.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBridge server offline.")
