"""Usage-limit failover and the subscription usage meter.

Two jobs:

1. Usage meter. Reads how much of each subscription window is used, at no
   token cost:
   - Claude: the CLI's own `get_usage` control request (no prompt is sent, so
     no turn runs), plus the `rate_limit_event` every bridge turn already
     emits. The CLI handles its own login refresh; this module never reads
     credentials.
   - Codex: the `rate_limits` block Codex writes into its session files under
     ~/.codex/sessions, plus `codex login status`.

2. Failover. When a Claude CLI turn hits its usage limit, the turn is handed
   to Codex with a summary of what Claude had already done, and later turns
   go straight to Codex until Claude's window resets. Codex hitting its limit
   fails over to Claude the same way.

Spend guard: a handoff never targets a provider whose last reading shows a
window at 100%, is signed out, or is already marked limited. Codex accounts
can carry purchasable credits, so this keeps failover from pushing work onto
a provider that may only continue on paid credits. Nothing here buys,
upgrades, or enables metered billing.
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except Exception:  # pragma: no cover - Python < 3.9
    ZoneInfo = None

log = logging.getLogger("bridge")

# Reset times without an explicit zone are read in the computer's own local
# time (None = system local), so a buyer anywhere sees the right clock.
DEFAULT_TZ = None

# Which provider takes over when another hits its limit. Tiers map to tiers so
# a fast-model pane stays on a fast model after the switch.
FALLBACK = {
    "claude-cli":         "codex",
    "claude-cli-opus-5":  "codex",
    "claude-cli-opus-48": "codex",
    "claude-cli-fable":   "codex",
    "claude-cli-sonnet":  "codex-sol",
    "claude-cli-haiku":   "codex-luna",
    "codex":              "claude-cli",
    "codex-sol":          "claude-cli-sonnet",
    "codex-luna":         "claude-cli-haiku",
    "codex-mini":         "claude-cli-haiku",
}

FAMILY_LABEL = {"claude": "Claude", "codex": "Codex", "gemini": "Gemini", "grok": "Grok",
                "openrouter": "OpenRouter", "ollama": "Ollama"}

# Settings choice for the backup model. "auto" uses FALLBACK above; any other
# value is a provider id the user picked in Settings.
BACKUP_AUTO = "auto"

CLAUDE_POLL_SECS = 300      # get_usage refresh while idle
CODEX_POLL_SECS = 60        # session-file scan (cheap)
CODEX_LOGIN_POLL_SECS = 300
UNKNOWN_RESET_SECS = 15 * 60  # retry window when a reset time cannot be parsed
# Most handoffs one Auto turn may make: Claude, ChatGPT, Gemini, OpenRouter,
# local model.
MAX_HANDOFFS = 4


def family(provider_id: str) -> str | None:
    pid = provider_id or ""
    if pid.startswith("claude-cli"):
        return "claude"
    if pid.startswith("codex"):
        return "codex"
    if pid.startswith("gemini"):
        return "gemini"
    if pid.startswith("grok"):
        return "grok"     # no automatic partner; the Settings backup applies
    if pid.startswith("openrouter"):
        return "openrouter"
    if pid.startswith("ollama"):
        return "ollama"   # local and free: never limited, so a safe backup
    return None


# ── Limit-message detection ─────────────────────────────────────────────────

# Real Claude Code messages seen in the conversation archive:
#   You've hit your session limit · resets 6:10am (America/Los_Angeles)
#   You've hit your 5-hour limit · resets 2:30am (America/Los_Angeles)
#   You've hit your weekly limit · resets Jul 2, 8am (America/Los_Angeles)
#   You've hit your monthly spend limit · raise it at claude.ai/settings/usage
#     ?from=cc_cli_limit_message · your session limit resets 9:50pm (...)
_CLAUDE_LIMIT_RE = re.compile(
    r"^\s*You(?:'|’)ve hit your (?P<kind>[A-Za-z0-9 \-]{1,32}?) limit\b", re.I)
_CLAUDE_LEGACY_RE = re.compile(r"^\s*Claude AI usage limit reached\|(?P<ts>\d{9,11})", re.I)
# Codex: "You've hit your usage limit. ... try again at Nov 12th, 2026 3:45 AM."
_CODEX_LIMIT_RE = re.compile(r"You(?:'|’)ve hit your usage limit|usage_limit_reached", re.I)
_RESETS_RE = re.compile(
    r"resets\s+(?P<when>[^()·\n]+?)\s*(?:\((?P<tz>[A-Za-z_]+/[A-Za-z_/+\-]+|UTC)\))?\s*(?:$|[·\n\"])",
    re.I)
# Gemini CLI quota errors (only ever checked against a turn that produced no
# reply, so a reply that talks about quotas never trips failover):
#   You have reached your daily gemini-2.5-pro quota limit
#   Usage limit reached for all Pro models.
#   Quota exceeded for quota metric 'Gemini 2.5 Pro Requests' ...
#   [API Error: ... RESOURCE_EXHAUSTED ...]
# Antigravity CLI (DATA's Gemini brain since 2026-11-29): the free tier has a
# weekly quota and rate limit. Its wording is not documented, so this also
# takes the generic quota / rate-limit / HTTP 429 phrasings.
_GEMINI_LIMIT_RE = re.compile(
    r"reached your daily [^\n]{0,60}?quota|usage limit reached for all|quota exceeded for quota metric"
    r"|RESOURCE_EXHAUSTED|quota (?:exceeded|exhausted|reached|limit)|exhausted (?:your|the) [^\n]{0,40}?quota"
    r"|(?:weekly|daily) (?:limit|quota)|rate[ _-]?limit(?:ed)?|too many requests|\b429\b", re.I)
# Grok Build plan limits (checked only against a turn that produced no reply):
#   rate limit / usage limit reached / quota exceeded / HTTP 429
_GROK_LIMIT_RE = re.compile(
    r"usage limit|rate[ _-]?limit(?:ed)?|quota (?:exceeded|reached)|too many requests|\b429\b",
    re.I)
_TRY_AGAIN_AT_RE = re.compile(r"try again at (?P<when>[^\n]+?)\.?\s*$", re.I)
_TRY_AGAIN_IN_RE = re.compile(r"try again in (?P<span>[0-9 a-z,]+)", re.I)

_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _tz(name: str | None):
    """ZoneInfo for `name`, or None (system local time) when no zone is
    given, the zone is unknown, or tz data is missing on this machine."""
    name = name or DEFAULT_TZ
    if ZoneInfo is None or not name:
        return None
    try:
        return ZoneInfo(name)
    except Exception:
        return None


def parse_reset_text(when: str, tz_name: str | None = None, now: float | None = None) -> float | None:
    """Turn '6:10am', '8am', 'Jul 2, 8am' or 'Nov 12th, 2026 3:45 AM' into an
    epoch. A bare time is the next time that clock reading comes round."""
    if not when:
        return None
    tz = _tz(tz_name)
    now_dt = datetime.datetime.fromtimestamp(now if now is not None else time.time(), tz)
    s = when.strip().lower().replace(",", " ")
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", s)
    s = re.sub(r"\bat\b", " ", s)
    m = re.search(
        r"(?:(?P<mon>[a-z]{3,9})\.?\s+(?P<day>\d{1,2})\s+(?:(?P<year>\d{4})\s+)?)?"
        r"(?P<h>\d{1,2})(?::(?P<mi>\d{2}))?\s*(?P<ap>am|pm)\b", s)
    if not m:
        return None
    hour = int(m.group("h")) % 12 + (12 if m.group("ap") == "pm" else 0)
    minute = int(m.group("mi") or 0)
    if m.group("mon"):
        mon = _MONTHS.get(m.group("mon")[:3])
        if not mon:
            return None
        year = int(m.group("year") or now_dt.year)
        try:
            cand = now_dt.replace(year=year, month=mon, day=int(m.group("day")),
                                  hour=hour, minute=minute, second=0, microsecond=0)
        except ValueError:
            return None
        if not m.group("year") and cand < now_dt - datetime.timedelta(days=2):
            cand = cand.replace(year=cand.year + 1)
    else:
        cand = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if cand <= now_dt:
            cand += datetime.timedelta(days=1)
    return cand.timestamp()


def _parse_span(span: str) -> float | None:
    total = 0
    for n, unit in re.findall(r"(\d+)\s*(day|hour|hr|minute|min|second|sec)", span.lower()):
        total += int(n) * {"day": 86400, "hour": 3600, "hr": 3600, "minute": 60,
                           "min": 60, "second": 1, "sec": 1}[unit]
    return float(total) if total else None


def match_limit(text: str, fam: str, now: float | None = None) -> dict | None:
    """Return {kind, resets_at, label} if `text` is a usage-limit message from
    that provider family, else None. Claude matches are anchored to the start
    of the text block so a reply that merely quotes the message (inside a
    longer answer) never trips failover."""
    if not text:
        return None
    now = time.time() if now is None else now
    if fam == "claude":
        legacy = _CLAUDE_LEGACY_RE.match(text)
        if legacy:
            return {"kind": "usage", "resets_at": float(legacy.group("ts")), "label": "usage limit"}
        m = _CLAUDE_LIMIT_RE.match(text)
        if not m or len(text.strip()) > 400:
            return None
        kind = m.group("kind").strip().lower()
        r = _RESETS_RE.search(text + "\n")
        resets_at = parse_reset_text(r.group("when"), r.group("tz"), now) if r else None
        return {"kind": kind, "resets_at": resets_at, "label": f"{kind} limit"}
    if fam == "codex":
        if not _CODEX_LIMIT_RE.search(text):
            return None
        resets_at = None
        at = _TRY_AGAIN_AT_RE.search(text.strip())
        if at:
            resets_at = parse_reset_text(at.group("when"), None, now)
        if resets_at is None:
            span = _TRY_AGAIN_IN_RE.search(text)
            secs = _parse_span(span.group("span")) if span else None
            if secs:
                resets_at = now + secs
        return {"kind": "usage", "resets_at": resets_at, "label": "usage limit"}
    if fam == "gemini":
        if not _GEMINI_LIMIT_RE.search(text):
            return None
        span = _TRY_AGAIN_IN_RE.search(text) or re.search(r"retry in (?P<span>[0-9 a-z,.]+)", text, re.I)
        secs = _parse_span(span.group("span")) if span else None
        return {"kind": "quota", "resets_at": now + secs if secs else None, "label": "quota limit"}
    if fam == "grok":
        if not _GROK_LIMIT_RE.search(text):
            return None
        span = _TRY_AGAIN_IN_RE.search(text) or re.search(r"retry in (?P<span>[0-9 a-z,.]+)", text, re.I)
        secs = _parse_span(span.group("span")) if span else None
        return {"kind": "usage", "resets_at": now + secs if secs else None, "label": "usage limit"}
    return None


# ── Persistent state ────────────────────────────────────────────────────────

_lock = threading.RLock()
_state_file: Path | None = None
_state = {
    "enabled": True,
    # family -> {"until": epoch, "kind": str, "since": epoch}
    "limited": {},
    "last_failover": None,
    "backup": BACKUP_AUTO,
    # Spend guard: never start or continue a Claude or Codex turn once a
    # subscription window reads at or above stop_pct, so a plan with paid
    # extra usage or workspace credits switched on never runs onto them.
    "spend_guard": True,
    "stop_pct": 100,
}
_meter = {"claude": {}, "codex": {}}


def init(state_file: Path) -> None:
    """Load persisted state. Called once at bridge startup."""
    global _state_file
    _state_file = Path(state_file)
    try:
        data = json.loads(_state_file.read_text(encoding="utf-8"))
        with _lock:
            _state["enabled"] = bool(data.get("enabled", True))
            _state["limited"] = {k: v for k, v in (data.get("limited") or {}).items()
                                 if k in FAMILY_LABEL and isinstance(v, dict)}
            _state["last_failover"] = data.get("last_failover")
            backup = data.get("backup") or BACKUP_AUTO
            _state["backup"] = backup if backup == BACKUP_AUTO or family(backup) else BACKUP_AUTO
            _state["spend_guard"] = bool(data.get("spend_guard", True))
            _state["stop_pct"] = _clean_stop_pct(data.get("stop_pct", 100))
    except FileNotFoundError:
        pass
    except Exception as e:
        log.warning(f"[FAILOVER] state load failed: {e}")


def _save() -> None:
    if not _state_file:
        return
    try:
        with _lock:
            blob = json.dumps(_state, indent=2)
        tmp = _state_file.with_suffix(".tmp")
        tmp.write_text(blob, encoding="utf-8")
        os.replace(tmp, _state_file)
    except Exception as e:
        log.warning(f"[FAILOVER] state save failed: {e}")


def enabled() -> bool:
    return bool(_state.get("enabled", True))


def set_enabled(on: bool) -> None:
    with _lock:
        _state["enabled"] = bool(on)
    _save()


# ── Spend guard ─────────────────────────────────────────────────────────────
# Stop points offered in Settings. 100 = the plan's included usage, nothing
# more. Lower values leave a margin, because a reading only updates after a
# model response, so one request can already be in flight when it lands.
STOP_PCT_CHOICES = (80, 90, 95, 100)
GUARDED_FAMILIES = ("claude", "codex")


def _clean_stop_pct(v) -> int:
    try:
        v = int(v)
    except (TypeError, ValueError):
        return 100
    return v if v in STOP_PCT_CHOICES else 100


def spend_guard_on() -> bool:
    return bool(_state.get("spend_guard", True))


def stop_pct() -> int:
    return _clean_stop_pct(_state.get("stop_pct", 100))


def set_spend_guard(on: bool | None = None, pct=None) -> None:
    with _lock:
        if on is not None:
            _state["spend_guard"] = bool(on)
        if pct is not None:
            if _clean_stop_pct(pct) != pct:
                raise ValueError(f"stop point must be one of {STOP_PCT_CHOICES}")
            _state["stop_pct"] = int(pct)
    _save()


def _limit_pct() -> int:
    """Reading at which a window counts as full: the guard's stop point when
    the guard is on, otherwise the plan's own 100%."""
    return stop_pct() if spend_guard_on() else 100


def guard_blocks(fam: str | None) -> dict | None:
    """{reason, resets_at} when the spend guard forbids a turn on `fam` right
    now, else None. Only Claude and Codex carry paid overage, so only they
    are guarded; Gemini runs on its free tier and Ollama is local."""
    if not spend_guard_on() or fam not in GUARDED_FAMILIES:
        return None
    with _lock:
        m = dict(_meter.get(fam) or {})
    pct = stop_pct()
    full = [w for w in m.get("windows") or [] if w.get("live") and w.get("pct", 0) >= pct]
    if full:
        w = max(full, key=lambda x: x.get("pct", 0))
        return {"reason": f"{FAMILY_LABEL[fam]}'s {w['label'].lower()} window is at "
                          f"{w.get('pct', 0)}% (the spend guard stops at {pct}%)",
                "resets_at": w.get("resets_at")}
    if fam == "codex" and m.get("limit_reached"):
        return {"reason": "Codex reports its plan limit is reached", "resets_at": None}
    if fam == "claude" and m.get("using_overage"):
        return {"reason": "Claude reports it is running on paid extra usage",
                "resets_at": None}
    return None


def guard_stop_text(fam: str, block: dict) -> str:
    when = _fmt_time(block.get("resets_at"))
    reason = block.get("reason") or f"{FAMILY_LABEL.get(fam, fam)} reached the stop point"
    return (f"*Spend guard: {reason}"
            f"{', resetting ' + when if when else ''}. DATA stopped here so this reply "
            "cannot run on paid credits or extra usage. Pick another model, wait for the "
            "reset, or change the stop point in Settings, Safety.*")


def backup_choice() -> str:
    return _state.get("backup") or BACKUP_AUTO


def set_backup(choice: str) -> None:
    """Save the Settings choice: BACKUP_AUTO or a provider id. The bridge
    checks the id against its provider list before calling this."""
    choice = choice or BACKUP_AUTO
    if choice != BACKUP_AUTO and not family(choice):
        raise ValueError(f"cannot fail over to {choice!r}")
    with _lock:
        _state["backup"] = choice
    _save()


def backup_for(provider_id: str, default_provider: str | None = None) -> str | None:
    """Which provider takes a turn over when `provider_id` hits its limit.

    A backup picked in Settings wins, unless it shares the limited provider's
    account (same family), which would be out of quota too. In that case the
    window is already running on the backup, so the default model takes over
    instead. Otherwise the automatic tier table applies."""
    fam = family(provider_id)
    choice = backup_choice()
    if choice != BACKUP_AUTO:
        if family(choice) != fam:
            return choice
        if default_provider and family(default_provider) not in (None, fam):
            return default_provider
    return FALLBACK.get(provider_id)


def mark_limited(fam: str, kind: str, resets_at: float | None) -> None:
    now = time.time()
    until = resets_at if resets_at and resets_at > now else now + UNKNOWN_RESET_SECS
    with _lock:
        _state["limited"][fam] = {"until": until, "kind": kind, "since": now,
                                  "reset_known": bool(resets_at)}
    log.warning(f"[FAILOVER] {fam} limited ({kind}) until {until:.0f}")
    _save()


def clear_limited(fam: str, why: str = "") -> None:
    with _lock:
        if _state["limited"].pop(fam, None) is None:
            return
    log.info(f"[FAILOVER] {fam} limit cleared {why}".rstrip())
    _save()


def limited_until(fam: str, now: float | None = None) -> float | None:
    """Epoch until which the family is known to be limited, or None. An
    expired entry is cleared as a side effect."""
    now = time.time() if now is None else now
    with _lock:
        entry = _state["limited"].get(fam)
    if not entry:
        return None
    until = float(entry.get("until") or 0)
    if until <= now:
        clear_limited(fam, "(reset time passed)")
        return None
    return until


# ── Usage meter ─────────────────────────────────────────────────────────────

def _no_window_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _iso_to_epoch(v) -> float | None:
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


_CLAUDE_WINDOW_LABELS = [
    ("five_hour", "5-HOUR"), ("seven_day", "WEEKLY"),
    ("seven_day_opus", "OPUS WK"), ("seven_day_sonnet", "SONNET WK"),
]


def _set_meter(fam: str, **fields) -> None:
    with _lock:
        _meter[fam] = {**_meter.get(fam, {}), **fields}


def _maybe_clear_from_meter(fam: str) -> None:
    """Switch back automatically once a fresh reading taken after the limit
    shows every window under 100%."""
    with _lock:
        entry = _state["limited"].get(fam)
        m = dict(_meter.get(fam) or {})
    if not entry or not m.get("windows"):
        return
    if float(m.get("updated_at") or 0) <= float(entry.get("since") or 0):
        return
    if all(not w.get("live") or w.get("pct", 0) < _limit_pct() for w in m["windows"]):
        clear_limited(fam, "(meter shows room again)")


def note_claude_usage(rate_limits: dict, *, extra_usage: dict | None = None,
                      source: str = "cli") -> None:
    """Record Claude windows from a get_usage answer (`rate_limits`)."""
    windows = []
    for key, label in _CLAUDE_WINDOW_LABELS:
        w = (rate_limits or {}).get(key)
        if not isinstance(w, dict) or w.get("utilization") is None:
            continue
        windows.append({"id": key, "label": label, "pct": round(float(w["utilization"])),
                        "resets_at": _iso_to_epoch(w.get("resets_at")), "live": True})
    fields = {"windows": windows, "updated_at": time.time(), "source": source,
              "signed_in": True, "error": None}
    if extra_usage is not None:
        fields["extra_usage_enabled"] = bool(extra_usage.get("is_enabled"))
    _set_meter("claude", **fields)
    _maybe_clear_from_meter("claude")


def note_claude_rate_event(info: dict) -> dict | None:
    """Record a `rate_limit_event` from a live Claude turn. Returns a limit
    dict when the event says the request was rejected."""
    if not isinstance(info, dict):
        return None
    uw = info.get("unifiedWindows") or {}
    if uw:
        windows = []
        for key, label in _CLAUDE_WINDOW_LABELS:
            w = uw.get(key)
            if not isinstance(w, dict) or w.get("utilization") is None:
                continue
            u = float(w["utilization"])
            pct = u * 100 if u <= 1.0 else u   # events report 0-1, get_usage 0-100
            windows.append({"id": key, "label": label, "pct": round(pct),
                            "resets_at": _iso_to_epoch(w.get("resetsAt")), "live": True})
        if windows:
            _set_meter("claude", windows=windows, updated_at=time.time(), source="turn",
                       signed_in=True, error=None)
    elif info.get("utilization") is not None and info.get("rateLimitType") in dict(_CLAUDE_WINDOW_LABELS):
        # Older event shape: one window per event, utilization 0-1.
        u = float(info["utilization"])
        key = info["rateLimitType"]
        with _lock:
            prev = [w for w in (_meter.get("claude") or {}).get("windows") or [] if w.get("id") != key]
        prev.append({"id": key, "label": dict(_CLAUDE_WINDOW_LABELS)[key],
                     "pct": round(u * 100 if u <= 1.0 else u),
                     "resets_at": _iso_to_epoch(info.get("resetsAt")), "live": True})
        _set_meter("claude", windows=prev, updated_at=time.time(), source="turn",
                   signed_in=True, error=None)
    if "isUsingOverage" in info or "overageInUse" in info:
        # Paid extra usage covering the turn (the plan limit is used up and
        # extra usage is switched on): the spend guard stops the turn on this.
        _set_meter("claude", using_overage=bool(info.get("isUsingOverage") or info.get("overageInUse")))
    if str(info.get("status", "")).lower() == "rejected":
        kind = str(info.get("rateLimitType") or "usage").replace("_", "-")
        kind = {"five-hour": "5-hour", "seven-day": "weekly"}.get(kind, kind)
        return {"kind": kind, "resets_at": _iso_to_epoch(info.get("resetsAt")),
                "label": f"{kind} limit"}
    _maybe_clear_from_meter("claude")
    return None


def guard_limit(block: dict) -> dict:
    """A limit record for a spend-guard stop, in the shape TurnCtx takes."""
    return {"kind": "spend guard", "resets_at": block.get("resets_at"),
            "label": "spend guard stop point", "reason": block.get("reason", "")}


def refresh_claude(exe: str | None = None, timeout: float = 25.0) -> dict:
    """Ask the Claude CLI for usage via its control protocol. No prompt is
    sent, so no turn runs and no tokens are spent."""
    exe = exe or shutil.which("claude") or "claude"
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    proc = None
    try:
        proc = subprocess.Popen(
            [exe, "--print", "--input-format", "stream-json",
             "--output-format", "stream-json", "--verbose"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            cwd=tempfile.gettempdir(), env=env, creationflags=_no_window_flags())
        killer = threading.Timer(timeout, lambda: proc.kill())
        killer.daemon = True
        killer.start()
        try:
            for rid, req in (("data-u1", {"subtype": "initialize"}),
                             ("data-u2", {"subtype": "get_usage", "skip_behaviors": True})):
                proc.stdin.write(json.dumps({"type": "control_request", "request_id": rid,
                                             "request": req}) + "\n")
            proc.stdin.flush()
            answer = None
            for line in proc.stdout:
                try:
                    ev = json.loads(line)
                except ValueError:
                    continue
                if ev.get("type") != "control_response":
                    continue
                resp = ev.get("response") or {}
                if resp.get("request_id") == "data-u2":
                    answer = resp
                    break
        finally:
            killer.cancel()
        if not answer or answer.get("subtype") != "success":
            err = (answer or {}).get("error") or "no usage answer from the Claude CLI"
            _set_meter("claude", error=str(err)[:200], checked_at=time.time())
            return snapshot()["claude"]
        body = answer.get("response") or {}
        if not body.get("rate_limits_available", True) or not body.get("rate_limits"):
            _set_meter("claude", windows=[], updated_at=time.time(), source="cli",
                       error="this login has no subscription limits to read")
        else:
            note_claude_usage(body["rate_limits"], extra_usage=body["rate_limits"].get("extra_usage"))
        _set_meter("claude", plan=body.get("subscription_type") or "", checked_at=time.time())
    except FileNotFoundError:
        _set_meter("claude", error="Claude CLI not installed", signed_in=False, checked_at=time.time())
    except Exception as e:
        log.warning(f"[FAILOVER] claude usage refresh failed: {e}")
        _set_meter("claude", error=str(e)[:200], checked_at=time.time())
    finally:
        if proc:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
    return snapshot()["claude"]


def _codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))


def _newest_codex_sessions(limit: int = 6) -> list[Path]:
    """Newest rollout files, walking only the newest date folders."""
    root = _codex_home() / "sessions"
    out: list[Path] = []

    def _desc_dirs(p: Path):
        try:
            return sorted((d for d in p.iterdir() if d.is_dir()), key=lambda d: d.name, reverse=True)
        except OSError:
            return []

    for y in _desc_dirs(root):
        for mo in _desc_dirs(y):
            for d in _desc_dirs(mo):
                try:
                    files = sorted(d.glob("*.jsonl"), key=lambda f: f.stat().st_mtime, reverse=True)
                except OSError:
                    files = []
                out.extend(files)
                if len(out) >= limit:
                    return out[:limit]
    return out


def _last_codex_rate_limits(path: Path) -> tuple[dict | None, float | None]:
    try:
        size = path.stat().st_size
        with open(path, "rb") as fh:
            fh.seek(max(0, size - 512 * 1024))
            tail = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None, None
    for line in reversed(tail.splitlines()):
        if '"rate_limits"' not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        rl = (ev.get("payload") or {}).get("rate_limits")
        if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
            return rl, _iso_to_epoch(ev.get("timestamp"))
    return None, None


def _codex_window_label(minutes) -> str:
    try:
        m = int(minutes)
    except (TypeError, ValueError):
        return "WINDOW"
    if m == 300:
        return "5-HOUR"
    if m == 10080:
        return "WEEKLY"
    return f"{m // 60}-HOUR" if m < 1440 else f"{m // 1440}-DAY"


def note_codex_rate_limits(rl: dict, read_at: float | None, now: float | None = None) -> None:
    now = time.time() if now is None else now
    windows = []
    for key in ("primary", "secondary"):
        w = rl.get(key)
        if not isinstance(w, dict) or w.get("used_percent") is None:
            continue
        resets_at = _iso_to_epoch(w.get("resets_at"))
        if resets_at is None and w.get("resets_in_seconds") is not None and read_at:
            resets_at = read_at + float(w["resets_in_seconds"])
        live = not (resets_at and resets_at <= now)
        windows.append({"id": key, "label": _codex_window_label(w.get("window_minutes")),
                        # A window that has reset since the reading is back to 0.
                        "pct": round(float(w["used_percent"])) if live else 0,
                        "resets_at": resets_at if live else None, "live": live})
    credits = rl.get("credits") or {}
    _set_meter("codex", windows=windows, updated_at=read_at or now, source="session",
               credits_available=bool(credits.get("has_credits")),
               limit_reached=bool(rl.get("rate_limit_reached_type")))
    _maybe_clear_from_meter("codex")


def refresh_codex(exe: str | None = None, check_login: bool = True) -> dict:
    if check_login:
        exe = exe or shutil.which("codex") or shutil.which("codex.cmd")
        if not exe:
            _set_meter("codex", signed_in=False, error="Codex CLI not installed")
        else:
            try:
                r = subprocess.run([exe, "login", "status"], capture_output=True, text=True,
                                   timeout=20, encoding="utf-8", errors="replace",
                                   creationflags=_no_window_flags())
                out = (r.stdout + r.stderr).strip()
                signed_in = r.returncode == 0 and "not logged in" not in out.lower()
                _set_meter("codex", signed_in=signed_in, login_detail=out[:120],
                           error=None if signed_in else "signed out: run `codex login`",
                           login_checked_at=time.time())
            except Exception as e:
                _set_meter("codex", error=f"login check failed: {e}"[:200])
    for path in _newest_codex_sessions():
        rl, ts = _last_codex_rate_limits(path)
        if rl:
            note_codex_rate_limits(rl, ts)
            break
    _set_meter("codex", checked_at=time.time())
    return snapshot()["codex"]


class CodexSpendWatch:
    """Stops a running Codex turn when the spend guard trips.

    `codex exec --json` does not report rate limits on stdout, but Codex
    writes a `rate_limits` reading into the turn's session file after every
    model response. This tails that file while the turn runs, feeds the
    meter, and calls `kill` once a window reaches the stop point, before the
    next request can land on paid credits. The runner reads `tripped`
    afterwards and records the stop on its own thread."""

    def __init__(self, kill, poll: float = 1.0):
        self._kill = kill
        self._poll = poll
        self._started = time.time()
        self._thread_id: str | None = None
        self._path: Path | None = None
        self._offset = 0
        self._stop = threading.Event()
        self.tripped: dict | None = None
        self._t = threading.Thread(target=self._loop, name="codex-spend-watch", daemon=True)

    def start(self) -> "CodexSpendWatch":
        if spend_guard_on():
            self._t.start()
        return self

    def set_thread(self, thread_id: str) -> None:
        if isinstance(thread_id, str) and re.fullmatch(r"[0-9A-Za-z\-]{8,80}", thread_id):
            self._thread_id = thread_id

    def stop(self) -> None:
        self._stop.set()

    def _find(self) -> Path | None:
        for path in _newest_codex_sessions(limit=12):
            try:
                if self._thread_id:
                    if self._thread_id in path.name:
                        return path
                elif path.stat().st_mtime >= self._started - 2:
                    return path
            except OSError:
                continue
        return None

    def _read_new(self) -> None:
        try:
            with open(self._path, "rb") as fh:
                fh.seek(self._offset)
                chunk = fh.read()
        except OSError:
            return
        end = chunk.rfind(b"\n")
        if end < 0:
            return
        self._offset += end + 1
        for raw in chunk[:end].decode("utf-8", errors="replace").splitlines():
            if '"rate_limits"' not in raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            rl = (ev.get("payload") or {}).get("rate_limits")
            if isinstance(rl, dict) and (rl.get("primary") or rl.get("secondary")):
                note_codex_rate_limits(rl, _iso_to_epoch(ev.get("timestamp")))

    def _loop(self) -> None:
        while not self._stop.wait(self._poll):
            if self._path is None:
                self._path = self._find()
                if self._path is None:
                    continue
            self._read_new()
            block = guard_blocks("codex")
            if block:
                self.tripped = block
                log.warning(f"[SPEND-GUARD] stopping a running Codex turn: {block['reason']}")
                try:
                    self._kill()
                except Exception as e:
                    log.warning(f"[SPEND-GUARD] could not stop Codex: {e!r}")
                return


def _meter_blocks(fam: str) -> str | None:
    """Reason the family cannot take a handoff, or None if it can."""
    if fam not in _meter:
        return None   # Gemini, Grok and Ollama have no subscription meter
    with _lock:
        m = dict(_meter.get(fam) or {})
    if m.get("signed_in") is False:
        return f"{FAMILY_LABEL[fam]} is signed out"
    lim = _limit_pct()
    full = [w for w in m.get("windows") or [] if w.get("live") and w.get("pct", 0) >= lim]
    if full:
        return f"{FAMILY_LABEL[fam]} {full[0]['label'].lower()} window is at {full[0].get('pct', 0)}%"
    if fam == "codex" and m.get("limit_reached"):
        return "Codex reports its limit is reached"
    if fam == "claude" and spend_guard_on() and m.get("using_overage"):
        return "Claude reports it is running on paid extra usage"
    return None


def snapshot(default_provider: str | None = None) -> dict:
    now = time.time()
    with _lock:
        meter = json.loads(json.dumps(_meter))
        st = json.loads(json.dumps(_state))
    limited = {}
    for fam, entry in (st.get("limited") or {}).items():
        if float(entry.get("until") or 0) > now:
            limited[fam] = entry
    for fam in ("claude", "codex"):
        meter[fam]["limited"] = limited.get(fam)
        meter[fam]["blocked_reason"] = _meter_blocks(fam)
    for fam in GUARDED_FAMILIES:
        meter[fam]["guard_block"] = guard_blocks(fam)
    out = {"enabled": bool(st.get("enabled", True)), "claude": meter["claude"],
           "codex": meter["codex"], "last_failover": st.get("last_failover"), "now": now,
           "limited": limited, "backup": st.get("backup") or BACKUP_AUTO,
           "spend_guard": {"enabled": spend_guard_on(), "stop_pct": stop_pct(),
                           "choices": list(STOP_PCT_CHOICES)}}
    if default_provider:
        target = backup_for(default_provider, default_provider)
        out.update({"default": default_provider, "default_family": family(default_provider),
                    "backup_target": target, "backup_family": family(target) if target else None})
    return out


# ── Background poller ───────────────────────────────────────────────────────

_poller_started = False


def start_poller(claude_exe_fn=None, codex_exe_fn=None) -> None:
    global _poller_started
    if _poller_started:
        return
    _poller_started = True

    def _loop():
        last_claude = last_login = 0.0
        while True:
            now = time.time()
            try:
                c_upd = float(_meter["claude"].get("updated_at") or 0)
                if now - max(last_claude, c_upd) >= CLAUDE_POLL_SECS:
                    last_claude = now
                    refresh_claude(claude_exe_fn() if claude_exe_fn else None)
            except Exception as e:
                log.warning(f"[FAILOVER] claude poll failed: {e}")
            try:
                do_login = now - last_login >= CODEX_LOGIN_POLL_SECS
                if do_login:
                    last_login = now
                refresh_codex(codex_exe_fn() if codex_exe_fn else None, check_login=do_login)
            except Exception as e:
                log.warning(f"[FAILOVER] codex poll failed: {e}")
            for fam in list(_state["limited"]):
                limited_until(fam)   # expire passed entries
            time.sleep(CODEX_POLL_SECS)

    threading.Thread(target=_loop, name="usage-meter", daemon=True).start()


def refresh_async(fam: str, exe_fn=None) -> None:
    fn = refresh_claude if fam == "claude" else refresh_codex
    threading.Thread(target=lambda: fn(exe_fn() if exe_fn else None),
                     name=f"usage-refresh-{fam}", daemon=True).start()


# ── Per-turn context and routing ────────────────────────────────────────────

_tl = threading.local()


class TurnCtx:
    def __init__(self, provider: str, allow_handoff: bool, can_take: callable,
                 pick: callable | None = None,
                 no_target: str = "no backup model is set for it (Settings, Model)"):
        self.provider = provider
        # Chooses the takeover provider. Called after the limit is recorded, so
        # a chain that reads limited_until() already sees this family as out.
        self._pick = pick or (lambda p: None)
        self._no_target = no_target
        self.family = family(provider)
        self.allow_handoff = allow_handoff
        self._can_take = can_take
        self.limit: dict | None = None
        self.handoff_to: str | None = None
        self.skip_reason: str | None = None
        self.tokens: list[str] = []
        self.tools: list[str] = []

    def record_limit(self, lim: dict) -> None:
        if self.limit is not None:
            return
        self.limit = lim
        # no_mark: the model cannot answer this turn for a reason that is not
        # a usage limit (a setup problem the runner tracks itself), so hand
        # the turn on without recording a limit window.
        if self.family and not lim.get("no_mark"):
            mark_limited(self.family, lim.get("kind", "usage"), lim.get("resets_at"))
        if not self.allow_handoff:
            self.skip_reason = "this turn is already a failover turn"
            return
        if not enabled():
            self.skip_reason = "failover is switched off in Settings"
            return
        try:
            target = self._pick(self.provider)
        except Exception as e:
            log.warning(f"[FAILOVER] picking a takeover model failed: {e!r}")
            target = None
        if not target:
            self.skip_reason = self._no_target
            return
        reason = self._can_take(target)
        if reason:
            self.skip_reason = reason
            return
        self.handoff_to = target


def current() -> TurnCtx | None:
    return getattr(_tl, "ctx", None)


def claim_limit_text(text: str) -> bool:
    """Runner hook for an assistant text block or error string. Returns True
    when the text is a limit message that should be suppressed because the
    turn is being handed off."""
    ctx = current()
    if ctx is None or not ctx.family:
        return False
    lim = match_limit(text, ctx.family)
    if not lim:
        return False
    ctx.record_limit(lim)
    return ctx.handoff_to is not None


def claim_limit(lim: dict) -> bool:
    """Runner hook for a provider that reports its limits as structured
    errors (OpenRouter) rather than as text: lim is {kind, resets_at, label}
    plus optional no_mark. Returns True when the turn will be handed off, so
    the runner should stay quiet about the error."""
    ctx = current()
    if ctx is None or not isinstance(lim, dict):
        return False
    ctx.record_limit(lim)
    return ctx.handoff_to is not None


def claim_rate_event(info: dict) -> bool:
    """Runner hook for a Claude `rate_limit_event`. Returns True when the
    event rejected the request and the turn will be handed off."""
    lim = note_claude_rate_event(info)
    ctx = current()
    if lim and ctx is not None and ctx.family == "claude":
        ctx.record_limit(lim)
    return bool(ctx and ctx.handoff_to)


def handing_off() -> bool:
    ctx = current()
    return bool(ctx and ctx.handoff_to)


def _fmt_time(ts: float | None) -> str:
    if not ts:
        return ""
    tz = _tz(DEFAULT_TZ)
    dt = datetime.datetime.fromtimestamp(ts, tz)
    now = datetime.datetime.now(tz)
    clock = dt.strftime("%I:%M %p").lstrip("0")
    if dt.date() == now.date():
        return clock
    if (dt.date() - now.date()).days == 1:
        return f"tomorrow {clock}"
    return f"{dt.strftime('%a %b')} {dt.day}, {clock}"


def _handoff_message(limit_label: str, tools: list, said: str, original: str, from_label: str) -> str:
    """The takeover model's prompt: what the earlier model(s) already did this
    turn, then the user's own words. Plain original when nothing was done."""
    said = (said or "").strip()
    if not tools and not said:
        return original
    parts = [f"[FAILOVER HANDOFF: {from_label} reached its {limit_label or 'usage limit'} "
             "partway through the user's request below, so you are taking over the same task."]
    if tools:
        parts.append("Steps already taken this turn (oldest first):")
        parts.extend(f"- {t}" for t in tools[-40:])
    if said:
        parts.append("What it had already written to the user:")
        parts.append(said[-4000:])
    parts.append("Continue from where it stopped. Do not redo completed steps; check the current "
                 "state of any files or systems you rely on, then finish the task. Do not quote "
                 "this note back to the user.]")
    return "\n".join(parts) + "\n\n" + original


_SKIP_STEP_PREFIXES = ("→", "->", "Session:", "*Reasoning")


def _step_line(text) -> str | None:
    """DATA runners report each tool call as a `thinking` line ("Read
    bridge_server.py", "Running shell: ..."). Keep those for the handoff note;
    drop tool-result previews and status chatter."""
    if not isinstance(text, str):
        return None
    line = " ".join(text.split())
    if not line or line.startswith(_SKIP_STEP_PREFIXES):
        return None
    return line[:240]


def _tool_line(payload) -> str | None:
    if not isinstance(payload, dict) or payload.get("phase") != "call":
        return None
    name = payload.get("name") or "tool"
    inp = payload.get("input") or ""
    if not isinstance(inp, str):
        inp = json.dumps(inp, ensure_ascii=False, default=str)
    inp = " ".join(inp.split())
    return f"{name} {inp[:220]}" if inp else name


def run_turn(provider_id: str, message: str, project_path: str, sse, *,
             runner_for, set_provider, provider_available, history=None,
             save_history=None, announce: bool = True,
             default_provider: str | None = None, next_for=None) -> str:
    """Run one turn on `provider_id`, routing around a known limit first and
    handing the turn on if a limit hits mid-turn.

    `runner_for(pid)` returns the bridge runner, `set_provider(pid)` pins the
    thread's provider and returns the previous value, `provider_available(pid)`
    says whether its CLI is installed. `default_provider` is the model chosen
    as the default in Settings (see backup_for). Returns the provider that
    answered last.

    `next_for(pid, tried)` is optional. Given the provider that ran out and
    the families already tried this turn, it returns the provider to take
    over, or None. Auto passes its own chain here, so one turn can go Claude,
    ChatGPT, Gemini, OpenRouter, local model (at most MAX_HANDOFFS handoffs, never back to
    a family that already ran out). Without it the Settings backup applies,
    with one handoff at most.
    """
    fam = family(provider_id)
    if fam is None:
        runner_for(provider_id)(message, project_path, sse)
        return provider_id

    tried = {fam}
    chained = next_for is not None

    def pick(pid: str) -> str | None:
        if chained:
            return next_for(pid, set(tried))
        return backup_for(pid, default_provider)

    no_target = ("no other model can take this turn right now" if chained
                 else "no backup model is set for it (Settings, Model)")

    def label(f: str | None, pid: str = "") -> str:
        return FAMILY_LABEL.get(f or "", pid or "another model")

    def can_take(target: str) -> str | None:
        tfam = family(target)
        if not provider_available(target):
            return f"{label(tfam, target)} is not installed"
        if tfam and limited_until(tfam):
            return f"{label(tfam, target)} is also at its limit"
        return _meter_blocks(tfam) if tfam else None

    def note(text: str) -> None:
        if announce:
            sse("token", text)
        else:
            sse("thinking", text.strip().strip("*"))

    # 0. Spend guard: a window at the stop point means this provider may only
    # continue on paid credits or extra usage. Hand the turn to a backup that
    # still has room, or stop before anything runs.
    pid = provider_id
    block = guard_blocks(fam)
    if block:
        target = pick(provider_id) if enabled() else None
        reason = can_take(target) if target else None
        if target and not reason:
            note(f"*Spend guard: {block['reason']}, so {label(family(target), target)} "
                 "is answering.*\n\n")
            pid = target
            tried.add(family(target) or target)
            _record_failover(provider_id, target, "spend guard")
        else:
            log.warning(f"[SPEND-GUARD] stopped a {fam} turn: {block['reason']}")
            sse("token", guard_stop_text(fam, block))
            sse("meta", json.dumps({"input_tokens": 0, "output_tokens": 0}))
            sse("done", "")
            return provider_id

    # 1. Known limit: route straight to the takeover model until the reset.
    until = limited_until(fam) if enabled() and pid == provider_id else None
    if until:
        target = pick(provider_id)
        reason = can_take(target) if target else "no backup model"
        if target and not reason:
            entry = _state["limited"].get(fam) or {}
            when = _fmt_time(until) if entry.get("reset_known") else ""
            note(f"*{label(fam)} is at its {entry.get('kind', 'usage')} limit"
                 f"{' until ' + when if when else ''}, so {label(family(target), target)} "
                 f"is answering.*\n\n")
            pid = target
            tried.add(family(target) or target)
            _record_failover(provider_id, target, "routed (limit active)")

    # 2. Run, handing the turn on each time a limit hits mid-turn.
    prev_ctx = getattr(_tl, "ctx", None)
    run_msg = message
    hops = 0
    done_steps: list[str] = []      # every step taken so far this turn
    said: list[str] = []            # what each model that ran out had written
    joins: list[str] = []           # history segments: partial + "[X ran out; Y continued]"
    while True:
        allow = hops < MAX_HANDOFFS if chained else (hops == 0 and pid == provider_id)
        ctx = TurnCtx(pid, allow_handoff=allow, can_take=can_take, pick=pick, no_target=no_target)
        held: list[tuple[str, object]] = []

        def proxy(event_type, text, ctx=ctx, held=held):
            if event_type == "token" and isinstance(text, str):
                ctx.tokens.append(text)
            elif event_type == "tool":
                line = _tool_line(text)
                if line:
                    ctx.tools.append(line)
            elif event_type == "thinking":
                line = _step_line(text)
                if line and (not ctx.tools or ctx.tools[-1] != line):
                    ctx.tools.append(line)
            # Hold the closing events once a limit is seen so a handoff or an
            # explanation can still be appended to the same reply.
            if ctx.limit is not None and event_type in ("meta", "done"):
                held.append((event_type, text))
                return
            sse(event_type, text)

        _tl.ctx = ctx
        prev_pid = set_provider(pid)
        try:
            runner_for(pid)(run_msg, project_path, proxy)
        finally:
            set_provider(prev_pid)
            _tl.ctx = prev_ctx
        if family(pid) == "codex":
            refresh_async("codex")

        if ctx.limit is None:
            break

        from_label = label(ctx.family, pid)
        lim_label = ctx.limit.get("label", "usage limit")
        when = _fmt_time(ctx.limit.get("resets_at"))
        if not ctx.handoff_to:
            if ctx.limit.get("kind") == "spend guard" and ctx.family:
                sse("token", "\n\n" + guard_stop_text(ctx.family, ctx.limit))
            else:
                sse("token", f"\n\n*{from_label} hit its {lim_label}"
                             f"{' (resets ' + when + ')' if when else ''}. Failover skipped: "
                             f"{ctx.skip_reason}.*")
            for ev, txt in held:
                sse(ev, txt)
            break

        # Mid-turn handoff.
        target = ctx.handoff_to
        tlabel = label(family(target), target)
        partial = "".join(ctx.tokens).strip()
        note(f"{chr(10) * 2 if partial else ''}*{from_label} hit its {lim_label}"
             f"{' (resets ' + when + ')' if when else ''}. {tlabel} is picking up from here.*\n\n")
        _record_failover(pid, target, f"mid-turn {ctx.limit.get('label', 'limit')}")
        done_steps.extend(ctx.tools)
        if partial:
            said.append(partial)
            joins.append(f"{partial}\n\n[{from_label} reached its limit here; {tlabel} continued.]")
        run_msg = _handoff_message(lim_label, done_steps, "\n\n".join(said), message, from_label)
        tried.add(family(target) or target)
        pid = target
        hops += 1

    # Keep the saved history readable: the user's own words, and the partial
    # answers joined to the continuation.
    if hops and history is not None:
        try:
            if (len(history) >= 2 and isinstance(history[-2], dict)
                    and history[-2].get("role") == "user"
                    and history[-2].get("content") == run_msg):
                history[-2] = {"role": "user", "content": message}
                if joins and isinstance(history[-1], dict):
                    history[-1] = {"role": "assistant", "content":
                                   "\n\n".join(joins) + "\n\n" + str(history[-1].get("content", ""))}
                if save_history:
                    save_history()
        except Exception as e:
            log.warning(f"[FAILOVER] history tidy failed: {e}")
    return pid


def _record_failover(src: str, dst: str, why: str) -> None:
    with _lock:
        _state["last_failover"] = {"at": time.time(), "from": src, "to": dst, "why": why}
    log.warning(f"[FAILOVER] {src} -> {dst}: {why}")
    _save()
