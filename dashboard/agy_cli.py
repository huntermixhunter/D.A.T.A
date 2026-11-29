"""Google Antigravity CLI (`agy`) support for DATA's Gemini brain.

Google retired free and personal-subscription sign-ins on Gemini CLI on
2026-06-18 and moved them to the Antigravity CLI. DATA's "gemini" provider id
now runs on `agy` and is pinned to the free-tier model, Gemini 4 Hydrogen.

This module is pure logic plus two small subprocess helpers (`list_models`,
and nothing else that spawns), so the bridge can unit-test every decision:

  * the official install commands (fixed strings, never built from input)
  * `agy models` parsing and the Hydrogen pick
  * the money guards: API-key and Google Cloud billing paths are stripped from
    the environment, AI-credit overage use is forced off on every run, and a
    settings file that switches the CLI onto a paid path is refused
  * the headless argv
  * the `--output-format stream-json` event parser

Reference: https://antigravity.google/docs/cli/headless and
https://antigravity.google/docs/plans (read 2026-11-29, CLI v1.5.20).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

# ── Install ────────────────────────────────────────────────────────────────
# Google's official installers. The PowerShell script downloads agy.exe from
# Google's release service, checks its SHA-512 against the published manifest,
# places it in %LOCALAPPDATA%\agy\bin and adds that folder to the user PATH.
INSTALL_PS = "irm https://antigravity.google/cli/install.ps1 | iex"
INSTALL_SH = "curl -fsSL https://antigravity.google/cli/install.sh | bash"
DOCS_URL = "https://antigravity.google/docs/cli"


def install_argv() -> list:
    """argv that runs the official Antigravity CLI installer for this OS."""
    if os.name == "nt":
        return ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-Command", INSTALL_PS]
    return ["bash", "-c", INSTALL_SH]


def install_shell_cmd() -> str:
    """The same installer as one shell command line (AI Connectors INSTALL)."""
    if os.name == "nt":
        return f'powershell.exe -NoProfile -ExecutionPolicy Bypass -Command "{INSTALL_PS}"'
    return INSTALL_SH


def install_dirs(home: Path | None = None) -> list:
    """Where the official installers put the binary. The running bridge does
    not see the PATH change the installer makes until DATA restarts."""
    home = home or Path.home()
    dirs = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(Path(local) / "agy" / "bin")
    dirs.append(home / "AppData" / "Local" / "agy" / "bin")
    dirs.append(home / ".local" / "bin")
    return dirs


# ── Models ─────────────────────────────────────────────────────────────────
# Free tier (and Google AI Plus) get Gemini 4 Hydrogen at four effort levels.
# DATA runs Hydrogen only, by the Captain's call on 2026-11-29: no Neon,
# Carbon or Orchestrator slugs are ever picked, even on a paid Google plan.
DEFAULT_MODEL = "gemini-4-hydrogen-high"
HYDROGEN_RE = re.compile(r"^gemini-(\d+(?:\.\d+)*)-hydrogen-(low|medium|high|xhigh|max)$")
HYDROGEN_EFFORTS = ("low", "medium", "high", "xhigh")
# When the effort dial is on Auto, take the first of these that is listed.
_DEFAULT_EFFORT_ORDER = ("high", "medium", "xhigh", "low", "max")
# `agy models` prints `<slug>\t<display name>` (v1.5.20); the docs show the
# same table padded with spaces. Accept a tab or a run of two or more spaces.
_SLUG_RE = re.compile(r"^\s*([a-z0-9][a-z0-9.\-]*[a-z0-9])(?:[ ]*\t\s*|[ ]{2,})(\S.*?)\s*$", re.I)


def is_hydrogen(slug: str) -> bool:
    return bool(HYDROGEN_RE.match(slug or ""))


def parse_models(text: str) -> list:
    """Parse `agy models` output into [(slug, display name)] in listed order.
    Each model line is `<slug>  <display name>`; header and progress lines
    ("Fetching available models...") have no double-space column and are
    skipped."""
    out, seen = [], set()
    for line in (text or "").splitlines():
        m = _SLUG_RE.match(line)
        if not m:
            continue
        slug = m.group(1).lower()
        if "-" not in slug or slug in seen:
            continue
        seen.add(slug)
        out.append((slug, m.group(2)))
    return out


def _version(text: str) -> tuple:
    return tuple(int(p) for p in text.split(".") if p.isdigit())


def pick_hydrogen(slugs: list) -> str:
    """The Hydrogen slug DATA should use when the effort dial is on Auto:
    the newest Hydrogen generation listed, at High effort when offered.
    Returns '' when the list holds no Hydrogen model."""
    best_ver, by_effort = (), {}
    for slug in slugs or []:
        m = HYDROGEN_RE.match(slug)
        if not m:
            continue
        ver = _version(m.group(1))
        if ver > best_ver:
            best_ver, by_effort = ver, {}
        if ver == best_ver:
            by_effort[m.group(2)] = slug
    for effort in _DEFAULT_EFFORT_ORDER:
        if effort in by_effort:
            return by_effort[effort]
    return ""


def with_effort(slug: str, effort: str, listed: list | None = None) -> str:
    """Swap the effort suffix of a Hydrogen slug ('gemini-4-hydrogen-high' +
    'low' -> 'gemini-4-hydrogen-low'). Leaves the slug alone when effort is
    Auto (''), not a Hydrogen level, or not in the account's listed models."""
    m = HYDROGEN_RE.match(slug or "")
    if not m or not effort or effort not in HYDROGEN_EFFORTS:
        return slug
    cand = f"gemini-{m.group(1)}-hydrogen-{effort}"
    if listed and cand not in listed:
        return slug
    return cand


def label(slug: str) -> str:
    """'gemini-4-hydrogen-high' -> 'Gemini 4 Hydrogen'."""
    m = HYDROGEN_RE.match(slug or "")
    if not m:
        return "Gemini Hydrogen"
    return f"Gemini {m.group(1)} Hydrogen"


SIGNED_OUT_RE = re.compile(
    r"please sign in|authentication required|launch the cli without arguments to sign in|"
    r"not (?:logged|signed) in|sign in again|reauthenticat", re.I)


def list_models(exe: str, env: dict | None = None, timeout: float = 25.0):
    """Run `agy models`. Returns (slugs, signed_in, error):
         signed_in  True   the listing worked, so the CLI holds a session
                    False  the CLI says it needs a sign-in
                    None   unknown (offline, timeout, unexpected output)
    Listing models generates nothing, so it costs nothing. Never raises."""
    if not exe:
        return [], None, "Antigravity CLI is not installed"
    kw = {}
    if os.name == "nt":
        kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    try:
        r = subprocess.run([exe, "models"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           stdin=subprocess.DEVNULL, env=env, cwd=str(Path.home()), **kw)
    except subprocess.TimeoutExpired:
        return [], None, "agy models timed out"
    except OSError as e:
        return [], None, f"agy models failed to start: {e}"
    slugs = [s for s, _ in parse_models(r.stdout)]
    # The listing only works with a session, so a clean exit proves sign-in
    # even if a future output format defeats the parser (DATA then keeps its
    # default Hydrogen slug).
    if r.returncode == 0 and not SIGNED_OUT_RE.search(f"{r.stderr}\n{r.stdout}"):
        return slugs, True, "" if slugs else "agy models: no model lines recognised"
    err = (r.stderr or r.stdout or "").strip()[-300:] or f"exit {r.returncode}"
    if SIGNED_OUT_RE.search(f"{r.stderr}\n{r.stdout}"):
        return [], False, err
    return [], None, err


# ── Money guards ───────────────────────────────────────────────────────────
# Environment variables that move agy off the free Google sign-in and onto a
# billed path: a Gemini API key (pay per token), Application Default
# Credentials on a Google Cloud project, or a custom Gemini-compatible
# endpoint. Stripped from every agy child process.
BILLING_ENV = (
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY",
    "AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_GEMINI_BASE_URL", "GOOGLE_GENAI_USE_VERTEXAI",
)
# Per-run settings override (agy --settings, "never saved"). useG1Credits is
# the CLI's "Use AI Credits" switch: false means a run that exhausts the plan
# quota stops instead of spending purchased credits.
RUN_SETTINGS = json.dumps({"useG1Credits": False}, separators=(",", ":"))


def child_env(base: dict | None = None) -> dict:
    """Environment for agy turns, listings and console commands."""
    src = os.environ if base is None else base
    drop = set(BILLING_ENV) | {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY", "GROK_API_KEY"}
    env = {k: v for k, v in src.items() if k not in drop}
    env["NO_COLOR"] = "1"
    return env


def settings_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".gemini" / "antigravity-cli" / "settings.json"


def settings_problem(path: Path | None = None) -> str:
    """'' when the saved CLI settings keep agy on the Google sign-in, else a
    one-line reason. `"modelProvider": "gemini"` is the documented API-key mode
    (billed per token); any non-empty api key value is refused too. A file that
    cannot be read or parsed is not a problem: agy then uses its defaults."""
    path = path or settings_path()
    try:
        if not path.is_file() or path.stat().st_size > 1_000_000:
            return ""
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    provider = str(data.get("modelProvider") or "").strip().lower()
    if provider and provider not in ("google", "antigravity", "default"):
        return (f'Antigravity is set to bill a "{provider}" API key '
                f'("modelProvider" in {path}).')
    if _has_api_key(data):
        return f"Antigravity has an API key saved in {path}."
    return ""


def _has_api_key(obj, depth: int = 0) -> bool:
    if depth > 5:
        return False
    if isinstance(obj, dict):
        for k, v in obj.items():
            key = str(k).lower().replace("-", "").replace("_", "")
            if key.endswith("apikey") and isinstance(v, str) and v.strip():
                return True
            if isinstance(v, (dict, list)) and _has_api_key(v, depth + 1):
                return True
    elif isinstance(obj, list):
        return any(_has_api_key(v, depth + 1) for v in obj[:50])
    return False


# ── Headless turn ──────────────────────────────────────────────────────────

def build_argv(exe: str, model: str, read_only: bool = False) -> list:
    """argv for one headless turn. The prompt goes in on stdin as one
    stream-json message (no Windows 32 KB command-line limit, nothing in the
    process list). Read-only turns leave out --dangerously-skip-permissions,
    so headless agy soft-denies every tool that needs approval."""
    argv = [exe,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--model", model or DEFAULT_MODEL,
            "--settings", RUN_SETTINGS,
            "--disable-slash-commands"]
    if not read_only:
        argv.append("--dangerously-skip-permissions")
    return argv


def user_message(text: str) -> str:
    """One stream-json input line carrying the whole prompt."""
    return json.dumps({"event": "user", "message": {"content": text}},
                      ensure_ascii=False) + "\n"


# stderr line agy prints when it has no session; it then waits up to 60 s for
# a pasted code, so the runner kills it the moment this appears.
AUTH_REQUIRED_RE = re.compile(r"authentication required|please visit the url to log in", re.I)

_TOOL_DETAIL_KEYS = ("CommandLine", "command", "AbsolutePath", "TargetFile", "path",
                     "Query", "query", "Url", "url", "SearchPath", "DirectoryPath")


def _tool_detail(params) -> str:
    if not isinstance(params, dict):
        return ""
    for key in _TOOL_DETAIL_KEYS:
        val = params.get(key)
        if isinstance(val, str) and val.strip():
            return " ".join(val.split())[:60]
    return ""


class StreamParser:
    """Turns agy stream-json lines into DATA chat actions.

    Events (official schema): one `init`, any number of `step_update`, one
    `result`. Reply text arrives as `agent_response` steps carrying
    `text_delta` fragments; tools arrive as `tool` steps. `feed()` returns a
    list of (kind, value) actions:
        ("token", text)      reply text to stream to the chat
        ("thinking", text)   a status line for the thinking strip
        ("tool", name)       a tool ran (for DATA's tool-use counter)
        ("result", "")       the terminal event arrived
    """

    def __init__(self):
        self.text = ""
        self.conversation_id = ""
        self.model = ""
        self.result: dict | None = None
        self._step_text: dict = {}
        self._last_text_step = None
        self._tools_seen: set = set()

    # -- results -----------------------------------------------------------
    @property
    def status(self) -> str:
        return str((self.result or {}).get("status") or "")

    @property
    def error(self) -> str:
        return str((self.result or {}).get("error") or "")

    def usage(self) -> dict:
        u = (self.result or {}).get("usage")
        u = u if isinstance(u, dict) else {}

        def _n(key: str) -> int:
            try:
                return max(0, int(u.get(key) or 0))
            except (TypeError, ValueError):
                return 0
        # Gemini counts cached input inside input_tokens, and thinking inside
        # output_tokens (input + output == total_tokens).
        return {"input_tokens": _n("input_tokens"), "output_tokens": _n("output_tokens"),
                "cache_read_tokens": _n("cache_read_tokens"),
                "thinking_tokens": _n("thinking_tokens")}

    # -- parsing -----------------------------------------------------------
    def feed(self, line: str) -> list:
        line = (line or "").strip()
        if not line:
            return []
        try:
            ev = json.loads(line)
        except ValueError:
            return []
        if not isinstance(ev, dict):
            return []
        kind = ev.get("event")
        if kind == "init":
            self.conversation_id = str(ev.get("conversation_id") or "")
            init = ev.get("init") if isinstance(ev.get("init"), dict) else {}
            self.model = str(init.get("model") or "")
            return [("thinking", "*Reasoning*")]
        if kind == "step_update":
            su = ev.get("step_update")
            return self._step(su) if isinstance(su, dict) else []
        if kind == "result":
            res = ev.get("result")
            self.result = res if isinstance(res, dict) else {}
            if not self.conversation_id:
                self.conversation_id = str(self.result.get("conversation_id") or "")
            return [("result", "")]
        return []

    def _step(self, su: dict) -> list:
        stype = su.get("step_type")
        idx = su.get("step_index")
        if stype == "agent_response":
            delta = su.get("text_delta")
            if not isinstance(delta, str) or not delta:
                return []
            prev = self._step_text.get(idx, "")
            # Fragments are incremental per the docs. If a final DONE ever
            # repeats the whole step, emit only the part not yet streamed.
            if su.get("state") == "DONE" and prev and len(delta) > len(prev) \
                    and delta.startswith(prev):
                delta = delta[len(prev):]
            if not delta:
                return []
            out = ""
            if self.text and idx != self._last_text_step and not self.text.endswith("\n"):
                out = "\n\n"     # a new response step after a tool run
            out += delta
            self._step_text[idx] = prev + delta
            self._last_text_step = idx
            self.text += out
            return [("token", out)]
        if stype == "tool":
            info = su.get("tool_info") if isinstance(su.get("tool_info"), dict) else {}
            name = str(su.get("tool_name") or info.get("name") or "tool")
            actions = []
            if idx not in self._tools_seen:
                self._tools_seen.add(idx)
                detail = _tool_detail(info.get("parameters"))
                actions.append(("tool", name))
                actions.append(("thinking", f"Running {name}{': ' + detail if detail else ''}"))
            err = info.get("error")
            if su.get("state") == "DONE" and isinstance(err, dict) and err.get("message"):
                actions.append(("thinking", f"  {name} failed: {str(err['message'])[:90]}"))
            return actions
        return []

    def final_text(self) -> str:
        """Everything streamed, or the result's response when nothing was
        streamed (some builds may only fill the terminal event)."""
        if self.text.strip():
            return self.text
        return str((self.result or {}).get("response") or "")
