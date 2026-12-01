"""Reopen a Claude Code session that stopped at the usage limit (2026-11-30).

Every bridge turn runs `claude --print` as a new session that sees only the
last ~12K characters of chat. When a turn ran out of usage partway through,
the user's "continue" started over: the model re-read the files it had
already read, often ran out again before finishing, and quick updates took
days. Claude Code keeps every session on disk, so this module remembers the
session a pane was in when the limit hit, and the next "continue" in that
pane reopens it with `--resume`. The model keeps everything it had already
read and done.

A saved session is used only when all of these hold:
  - the new message is continue-shaped ("continue", "keep going", ...);
  - nothing else was said in the pane since (the pane's last reply is still
    the cut-off one), so the session is not missing a turn;
  - the pane is still rooted in the same folder (sessions are per folder);
  - it is under MAX_AGE_SECS old and its session file still exists.
Any Claude turn in the pane uses up the saved session, continue or not.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

log = logging.getLogger("bridge")

MAX_AGE_SECS = 3 * 24 * 3600     # older than this, the work has moved on
MAX_MESSAGE_CHARS = 300          # a longer message is a new request

_SESSION_ID_RE = re.compile(r"^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
_CONTINUE_RE = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|yes|yeah|yep|alright|please|now|so|and|the limit (?:has )?reset)\W+)*"
    r"(?:continue|keep going|go on|carry on|resume|proceed|go ahead|retry|try (?:it |that )?again"
    r"|pick (?:it |this |that )?(?:back )?up|finish(?: up| it| that| the (?:job|task|work))?)\b",
    re.I)

_lock = threading.Lock()
_state: dict = {}
_file: Path | None = None


def init(state_file: Path) -> None:
    """Load saved sessions so a bridge restart during the wait keeps them."""
    global _file, _state
    _file = Path(state_file)
    try:
        data = json.loads(_file.read_text(encoding="utf-8"))
        _state = data if isinstance(data, dict) else {}
    except FileNotFoundError:
        _state = {}
    except Exception as e:
        log.warning(f"[RESUME-CLI] state load failed: {e!r}")
        _state = {}


def _save() -> None:
    if _file is None:
        return
    try:
        _file.write_text(json.dumps(_state, indent=2), encoding="utf-8")
    except Exception as e:
        log.warning(f"[RESUME-CLI] state save failed: {e!r}")


def fingerprint(text) -> str:
    return hashlib.sha1(str(text or "").strip().encode("utf-8", "replace")).hexdigest()


def _same_dir(a: str, b: str) -> bool:
    norm = lambda p: os.path.normcase(os.path.normpath(str(p or "").strip()))
    return bool(a) and bool(b) and norm(a) == norm(b)


def is_continue(message: str) -> bool:
    msg = str(message or "").strip()
    return 0 < len(msg) <= MAX_MESSAGE_CHARS and bool(_CONTINUE_RE.match(msg))


def session_file(session_id: str) -> Path | None:
    """The CLI's transcript for this session, or None when it is gone."""
    if not _SESSION_ID_RE.match(str(session_id or "")):
        return None
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude")) / "projects"
    try:
        return next(root.glob(f"*/{session_id}.jsonl"), None)
    except OSError:
        return None


def remember(pane: str, session_id: str, cwd: str, last_reply: str, now: float | None = None) -> None:
    """Save the session a pane's turn was in when it stopped at the limit."""
    if not _SESSION_ID_RE.match(str(session_id or "")):
        return
    with _lock:
        _state[pane or ""] = {
            "session_id": session_id,
            "cwd": str(cwd or ""),
            "reply": fingerprint(last_reply),
            "at": now if now is not None else time.time(),
        }
        _save()
    log.info(f"[RESUME-CLI] saved session {session_id} for pane {pane!r}")


def take(pane: str, message: str, cwd: str, last_reply: str, now: float | None = None) -> str | None:
    """Use up the pane's saved session. Returns its id when this message
    should reopen it, else None."""
    with _lock:
        rec = _state.pop(pane or "", None)
        if rec is not None:
            _save()
    if not isinstance(rec, dict) or not is_continue(message):
        return None
    now = now if now is not None else time.time()
    sid = str(rec.get("session_id") or "")
    try:
        age = now - float(rec.get("at") or 0)
    except (TypeError, ValueError):
        return None
    if age > MAX_AGE_SECS:
        why = "too old"
    elif not _same_dir(cwd, rec.get("cwd", "")):
        why = "pane moved to another folder"
    elif fingerprint(last_reply) != rec.get("reply"):
        why = "the pane has moved on since"
    elif session_file(sid) is None:
        why = "session file not found"
    else:
        return sid
    log.info(f"[RESUME-CLI] not resuming {sid} for pane {pane!r}: {why}")
    return None


def resume_prompt(message: str, speaker: str = "User") -> str:
    """The new user message for the reopened session. `speaker` is the label
    the build's chat history gives the person typing (this file is shared
    with the retail build, so the default is neutral)."""
    return (
        "[Resumed session: your previous turn stopped partway at the usage limit, and the "
        "user is back now that it has reset. Everything above is your own earlier work "
        "on this request. Continue the task from where it stopped. Do not redo finished "
        "steps; if a step was cut off midway, check the current state of that file or "
        "command first. Do not quote this note back to the user.]\n\n"
        f"{speaker}: {message}"
    )
