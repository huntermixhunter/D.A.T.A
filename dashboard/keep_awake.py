"""Keep the computer awake while the bridge is working, and only then.

Why: when a computer sleeps, every desktop process freezes, including a chat
turn mid-reply. The next message then replaced the frozen turn and the work
was lost.

Windows: laptops with Modern Standby (S0 low-power idle) enter standby as soon
as the display turns off for inactivity. A system-required request alone does
not prevent that (proven by the power log on 2026-11-30: three turns frozen
within minutes of the screen timing out). Only keeping the display on does, so
the hold sets ES_DISPLAY_REQUIRED as well. SetThreadExecutionState is per
thread: a request lasts until the thread that made it changes it or exits.
Work runs on short-lived worker threads, so one long-lived keeper thread owns
the request and workers only add or remove holds.

macOS: a dark screen does not pause anything; idle system sleep does. While a
hold is active the keeper runs Apple's caffeinate with -i (no idle sleep), so
the screen may still turn off while work continues. -w ties caffeinate to the
bridge process, so it exits on its own if the bridge stops or crashes.

Other systems: no-op.

The hold is taken while a chat turn, standing order or background job runs and
dropped the moment the last one finishes. Idle sleep then behaves normally,
and closing the lid still sleeps the machine. Holds older than MAX_HOLD_SECS
are dropped, so a hung turn can never keep the computer awake forever.

Turn it off with KEEP_AWAKE_WHILE_WORKING=0 in the environment.

This file is shared verbatim between LCARS and retail DATA.
"""
from __future__ import annotations

import contextlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time

log = logging.getLogger("bridge.keep_awake")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

HOLD_FLAGS = ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED
RELEASE_FLAGS = ES_CONTINUOUS
MAX_HOLD_SECS = 6 * 3600
_POLL_SECS = 60.0
_CAFFEINATE = "/usr/bin/caffeinate"

_cond = threading.Condition()
_holds: dict[int, tuple[str, float]] = {}
_seq = 0
_thread: threading.Thread | None = None
_held = False          # what the keeper last asked the OS for
_setter = None         # tests inject a fake SetThreadExecutionState
_mac_proc = None       # the running caffeinate (macOS); keeper thread only


def enabled() -> bool:
    v = os.environ.get("KEEP_AWAKE_WHILE_WORKING", "1").strip().lower()
    return v not in ("0", "false", "no", "off")


def _is_mac() -> bool:
    return sys.platform == "darwin"


def _supported() -> bool:
    return _setter is not None or os.name == "nt" or _is_mac()


def _set_state(flags: int) -> int:
    """Apply a hold (HOLD_FLAGS) or drop it (RELEASE_FLAGS). Non-zero = OK."""
    if _setter is not None:
        return _setter(flags)
    if _is_mac():
        return _mac_set(flags != RELEASE_FLAGS)
    import ctypes
    return ctypes.windll.kernel32.SetThreadExecutionState(flags)


def _mac_set(want: bool) -> int:
    global _mac_proc
    proc = _mac_proc
    if want:
        if proc is not None and proc.poll() is None:
            return 1
        exe = _CAFFEINATE if os.path.exists(_CAFFEINATE) else shutil.which("caffeinate")
        if not exe:
            return 0
        _mac_proc = subprocess.Popen(
            [exe, "-i", "-w", str(os.getpid())],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        return 1
    _mac_proc = None
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
    return 1


def _hold_lost() -> bool:
    """True when a hold should be in force but the OS side is gone (on macOS,
    caffeinate was killed from outside). The keeper then asks again."""
    proc = _mac_proc
    return _setter is None and _is_mac() and (proc is None or proc.poll() is not None)


def acquire(label: str = "work") -> int:
    """Start a hold. Returns a token for release(); 0 means nothing was held."""
    global _seq, _thread
    if not _supported() or not enabled():
        return 0
    with _cond:
        _seq += 1
        token = _seq
        _holds[token] = (str(label or "work"), time.monotonic())
        if _thread is None or not _thread.is_alive():
            _thread = threading.Thread(target=_keeper, name="keep-awake", daemon=True)
            _thread.start()
        _cond.notify_all()
    return token


def release(token: int) -> None:
    if not token:
        return
    with _cond:
        if _holds.pop(token, None) is not None:
            _cond.notify_all()


@contextlib.contextmanager
def hold(label: str = "work"):
    token = acquire(label)
    try:
        yield token
    finally:
        release(token)


def status() -> dict:
    with _cond:
        return {"enabled": enabled(), "supported": _supported(), "held": _held,
                "holds": [label for label, _ in _holds.values()]}


def _expire_locked(now: float) -> None:
    for token, (label, since) in list(_holds.items()):
        if now - since > MAX_HOLD_SECS:
            _holds.pop(token, None)
            log.warning(f"[power] dropped stay-awake hold '{label}' after "
                        f"{MAX_HOLD_SECS // 3600}h (work never reported finishing)")


def _keeper() -> None:
    global _held
    next_retry = 0.0     # a lost hold is re-requested at most once per poll
    while True:
        with _cond:
            now = time.monotonic()
            _expire_locked(now)
            want = bool(_holds)
            lost = want and want == _held and _hold_lost()
            if want == _held and not (lost and now >= next_retry):
                _cond.wait(timeout=_POLL_SECS)
                continue
            if lost:
                next_retry = now + _POLL_SECS
            labels = ", ".join(label for label, _ in _holds.values())
        try:
            ok = _set_state(HOLD_FLAGS if want else RELEASE_FLAGS)
        except Exception as e:
            ok = 0
            log.warning(f"[power] stay-awake request failed: {e!r}")
        with _cond:
            _held = want      # record even on failure, so a broken call cannot spin
        if want:
            log.info(f"[power] staying awake while working ({labels})"
                     + ("" if ok else " - request was refused"))
        else:
            log.info("[power] work finished, normal sleep restored")
