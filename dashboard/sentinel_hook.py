"""Tool-call hook for DATA's Folder lock and Sentinel guards.

Claude Code and Codex run this before and after tool calls. DATA passes the
hook in for each run it launches; nothing is written to either engine's
global config. The hook forwards the call to the DATA bridge, which owns
every rule (safety_guard.py), and answers in the engine's hook format.

Usage: python sentinel_hook.py claude|codex      (tool call JSON on stdin)
       python sentinel_hook.py selftest

Environment (set by the bridge on the engine it launches):
  DATA_SAFETY_URL    bridge hook endpoint on 127.0.0.1
  DATA_SAFETY_TOKEN  per-reply token the bridge registered for this run
  DATA_SAFETY_LOCK   "1" when Folder lock is on: if the bridge cannot be
                     reached, or anything here goes wrong, the tool call is
                     refused rather than let through

Answer contract, chosen to hold under both engines' hook rules:
  refuse before a tool runs  -> exit 2, reason on stderr
  flag a result (Claude)     -> exit 0, JSON: decision "block" + reason, plus
                                additionalContext and, for web results, an
                                updatedToolOutput with the page text removed
  flag a result (Codex)      -> exit 2, notice on stderr (Codex replaces the
                                tool result with it)
Codex treats a crashed hook as "allow", so this script must never crash.

Standard library only, so it starts fast and needs nothing installed.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

TIMEOUT = 75   # the bridge may ask the Sentinel reviewer, which takes a few seconds


def _ask_bridge(payload: dict) -> dict | None:
    url = os.environ.get("DATA_SAFETY_URL", "")
    token = os.environ.get("DATA_SAFETY_TOKEN", "")
    if not url.startswith("http://127.0.0.1:") or not token:
        return None
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json", "X-Data-Safety-Token": token})
    # Never route a loopback call through a proxy from the environment.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            answer = json.loads(resp.read().decode("utf-8") or "{}")
            return answer if isinstance(answer, dict) else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def _event_kind(ev: dict) -> str:
    name = str(ev.get("hook_event_name") or ev.get("hookEventName") or "")
    return "post" if name.lower().startswith("post") else "pre"


def _refuse(reason: str) -> int:
    sys.stderr.write((reason or "Blocked by DATA safety settings.") + "\n")
    sys.stderr.flush()
    return 2


def _redacted(tool: str, resp, notice: str):
    """Claude's updatedToolOutput for a flagged web result: same shape as the
    tool's own output, with the untrusted text replaced by the notice. None
    when the shape is not one we know (Claude then keeps the original and
    relies on the warning)."""
    if not isinstance(resp, dict):
        return None
    if tool == "WebFetch" and "result" in resp:
        return {**resp, "result": notice}
    if tool == "WebSearch" and "results" in resp:
        return {**resp, "results": [notice]}
    return None


def _flag(engine: str, tool: str, resp, notice: str) -> int:
    if engine == "codex":
        return _refuse(notice)
    out = {"decision": "block", "reason": notice,
           "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": notice}}
    red = _redacted(tool, resp, notice)
    if red is not None:
        out["hookSpecificOutput"]["updatedToolOutput"] = red
    sys.stdout.write(json.dumps(out))
    sys.stdout.flush()
    return 0


def run(engine: str, raw: str) -> int:
    try:
        ev = json.loads(raw or "{}")
    except ValueError:
        ev = {}
    if not isinstance(ev, dict):
        ev = {}
    kind = _event_kind(ev)
    locked = os.environ.get("DATA_SAFETY_LOCK") == "1"
    tool = str(ev.get("tool_name") or ev.get("toolName") or "")
    resp = None
    for k in ("tool_response", "tool_output", "tool_result"):
        if k in ev:
            resp = ev[k]
            break
    payload = {
        "engine": engine, "event": kind, "tool_name": tool,
        "tool_input": ev.get("tool_input") if ev.get("tool_input") is not None else ev.get("toolInput"),
        "cwd": ev.get("cwd") or "",
        "session_id": str(ev.get("session_id") or ev.get("sessionId") or ""),
    }
    if kind == "post":
        text = resp if isinstance(resp, str) else json.dumps(resp, ensure_ascii=False, default=str)
        payload["tool_response"] = text[:400_000]
    answer = _ask_bridge(payload)
    if answer is None:
        if kind == "pre" and locked:
            return _refuse("Folder lock could not reach the DATA bridge to check this action, "
                           "so it was refused. Try again in a moment.")
        return 0
    if kind == "pre" and answer.get("decision") == "deny":
        return _refuse(str(answer.get("reason") or ""))
    if kind == "post" and answer.get("flag"):
        return _flag(engine, tool, resp, str(answer.get("notice") or "Suspected prompt injection."))
    return 0


def main(argv: list[str]) -> int:
    engine = (argv[1] if len(argv) > 1 else "claude").lower()
    if engine == "selftest":
        print("ok")
        return 0
    raw = ""
    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        return run(engine, raw)
    except BaseException as e:     # never crash: a crash counts as "allow" in Codex
        if os.environ.get("DATA_SAFETY_LOCK") == "1":
            return _refuse(f"Folder lock's safety check failed ({type(e).__name__}), "
                           "so this action was refused.")
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
