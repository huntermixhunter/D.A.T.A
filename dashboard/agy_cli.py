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
HYDROGEN_EFFORTS = ("low", "medium", "high", "xhigh")
HYDROGEN_RE = re.compile(r"^gemini-(\d+(?:\.\d+)*)-hydrogen-(" + "|".join(HYDROGEN_EFFORTS) + r")$")
# When the effort dial is on Auto, take the first of these that is listed.
_DEFAULT_EFFORT_ORDER = ("high", "medium", "xhigh", "low")
# The display-name form, in case a build reports "Gemini 4 Hydrogen (High)".
_HYDROGEN_NAME_RE = re.compile(
    r"^gemini\s+\d+(?:\.\d+)*\s+hydrogen(?:\s*\((?:" + "|".join(HYDROGEN_EFFORTS) + r")\))?$", re.I)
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


def model_problem(reported: str) -> str:
    """'' when the model agy reports on its init event is Gemini Hydrogen,
    else a one-line reason. The runner checks this before it sends the
    prompt, so a renamed slug that makes agy fall back to its own default
    (Neon or Carbon on a paid plan) never answers a turn. An empty report
    fails too: with --model set, init always names the model (v1.5.20)."""
    m = (reported or "").strip()
    if not m:
        return "Antigravity did not say which model it started on"
    if is_hydrogen(m.lower()) or _HYDROGEN_NAME_RE.match(m):
        return ""
    return f"Antigravity started on {m[:80]} instead of Gemini Hydrogen"


# agy logs the sign-in it is using near the start of every run, before its
# init event (checked live on v1.5.20, 2026-11-29):
#   server_oauth.go:221] applyAuthResult: email=..., authMethod=consumer, quotaProject=
# "consumer" is the free personal Google sign-in. The binary also knows API
# key, Cloud pay-as-you-go, enterprise gateway and licensed-business modes,
# and a quota project means a Google Cloud project is attached; all of those
# can bill. DATA passes --log-file per turn and reads this line at init.
_AUTH_RESULT_RE = re.compile(
    r"applyAuthResult:[^\n]*?\bauthMethod=([^,\s]*)[ \t]*,[ \t]*quotaProject=([^,\s]*)")
FREE_AUTH_METHODS = ("consumer",)


def auth_problem(log_text: str):
    """Check the sign-in agy logged for this run. None when no sign-in line
    has been logged yet (the caller waits, then refuses), '' when every
    sign-in line is the free consumer sign-in with no Cloud quota project,
    else a one-line reason."""
    hits = _AUTH_RESULT_RE.findall(log_text or "")
    if not hits:
        return None
    for method, project in hits:
        if method.strip().lower() not in FREE_AUTH_METHODS:
            return f'Antigravity signed in with "{method[:40]}" instead of the free Google sign-in'
        if project.strip():
            return f'Antigravity attached Google Cloud project "{project[:60]}" to this run'
    return ""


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
# Credentials on a Google Cloud project, Vertex or enterprise mode, a paid
# LLM gateway, or a custom Gemini-compatible endpoint. Stripped from every
# agy child process. The names come from the docs and from the v1.5.20
# binary; the prefixes below also cover whole families, so a variable a
# later release adds is stripped too.
BILLING_ENV = (
    "GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_API_KEY",
    "AGY_ADC_AUTH", "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_QUOTA_PROJECT", "GOOGLE_CLOUD_LOCATION",
    "GOOGLE_GEMINI_BASE_URL", "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_GENAI_USE_ENTERPRISE", "GOOGLE_VERTEX_BASE_URL", "GOOGLE_END_USER_CREDENTIAL",
    "AGY_LLM_GATEWAY_URL", "AGY_LLM_GATEWAY_API_KEY", "AGY_BUSINESS_PAYGO_TIER",
    "CLOUDSDK_CORE_PROJECT", "GEMINI_DEFAULT_PROJECT",
)
BILLING_ENV_PREFIXES = ("AGY_", "GEMINI_", "GOOGLE_", "CLOUDSDK_", "GCLOUD_", "VERTEX")


def is_billing_var(name: str) -> bool:
    """True for an environment variable that could point agy at a billed
    path. Case-insensitive, because Windows environment names are."""
    n = (name or "").upper()
    return n in BILLING_ENV or n.startswith(BILLING_ENV_PREFIXES)
# Per-run settings override (agy --settings, "never saved"). useG1Credits is
# the CLI's "Use AI Credits" switch: false means a run that exhausts the plan
# quota stops instead of spending purchased credits.
#
# Read-only turns (DATA's light-tier Auto routes: read and search only) add
# deny rules. Leaving out --dangerously-skip-permissions is NOT enough: since
# v1.5.7 headless agy runs in `auto` mode where it is available, which
# approves workspace edits and safe commands by itself (checked live on
# v1.5.20, 2026-11-29: a "read-only" turn wrote a file). Deny rules "block an
# action in every mode" (antigravity.google/docs/settings, permissions).
# agy silently ignores a rule it cannot parse, so the live check in
# tests/test_agy_cli.py documents the syntax that was proven to work.
# read_url and download_url are denied too: DATA's read-only tier keeps web
# fetches off for every brain, since a fetched URL can carry file contents
# out or reach a local service. Headless v1.5.20 offers no URL-reading tool
# (only search_web, checked live 2026-11-29), so these two guard a later
# release; their syntax is the documented form but not yet proven live.
READ_ONLY_DENY = ("command(*)", "write_file(*)", "execute_url(*)", "mcp(*)",
                  "read_url(*)", "download_url(*)")


def run_settings(read_only: bool = False) -> str:
    """The --settings JSON for one run."""
    settings: dict = {"useG1Credits": False}
    if read_only:
        settings["permissions"] = {"deny": list(READ_ONLY_DENY)}
    return json.dumps(settings, separators=(",", ":"))


RUN_SETTINGS = run_settings()


def child_env(base: dict | None = None) -> dict:
    """Environment for agy turns, listings and console commands."""
    src = os.environ if base is None else base
    other = {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "XAI_API_KEY", "GROK_API_KEY"}
    env = {k: v for k, v in src.items() if not is_billing_var(k) and k.upper() not in other}
    env["NO_COLOR"] = "1"
    return env


def settings_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / ".gemini" / "antigravity-cli" / "settings.json"


_FREE_PROVIDERS = ("google", "antigravity", "default")
# Raw-text fallbacks for a settings file that will not parse even as JSONC.
_RAW_PROVIDER_RE = re.compile(r'"modelProvider"\s*:\s*"([^"]*)"', re.I)
_RAW_API_KEY_RE = re.compile(r'"[\w\-]*api[_\-]?key"\s*:\s*"\s*[^"\s]', re.I)
# Settings keys that attach a Google Cloud project. The "Use a Google Cloud
# project" sign-in saves "gcp": {"project", "location"}, which bills that
# project per token while init still names Hydrogen, so the model check
# cannot catch it. Matched at any depth, ignoring case, "-" and "_".
_CLOUD_KEYS = ("gcp", "gcpproject", "gcpprojects", "gcplocation", "adcauthmode",
               "wifprovider", "quotaproject")
_RAW_CLOUD_RE = re.compile(r'"(gcp[\w\-]*|adc[_\-]?auth[_\-]?mode|wif[_\-]?provider|'
                           r'quota[_\-]?project)"\s*:', re.I)


def _strip_jsonc(text: str) -> str:
    """Drop // and /* */ comments and trailing commas, leaving everything
    inside strings alone (a URL's // is not a comment). settings.json files
    are often hand-edited the way VS Code allows."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            i = n if j < 0 else j + 2
        else:
            out.append(c)
            i += 1
    s = "".join(out)
    # Trailing commas, in a second string-aware pass now that comments are gone.
    out, i, n = [], 0, len(s)
    while i < n:
        c = s[i]
        if c == '"':
            j = i + 1
            while j < n and s[j] != '"':
                j += 2 if s[j] == "\\" else 1
            out.append(s[i:j + 1])
            i = j + 1
            continue
        if c == ",":
            j = i + 1
            while j < n and s[j] in " \t\r\n":
                j += 1
            if j < n and s[j] in "}]":
                i += 1
                continue
        out.append(c)
        i += 1
    return "".join(out)


def _provider_problem(provider: str, path: Path) -> str:
    provider = (provider or "").strip().lower()
    if provider and provider not in _FREE_PROVIDERS:
        return (f'Antigravity is set to bill a "{provider[:40]}" API key '
                f'("modelProvider" in {path}). Remove that setting, then try again.')
    return ""


def settings_problem(path: Path | None = None) -> str:
    """'' when the saved CLI settings keep agy on the Google sign-in, else a
    one-line reason with the fix. `"modelProvider": "gemini"` is the
    documented API-key mode (billed per token); any non-empty api key value is
    refused too. The file is read the forgiving way (a UTF-8 byte-order mark,
    comments and trailing commas are fine). It fails CLOSED: a settings file
    that exists but cannot be read or parsed refuses the turn, because DATA
    then cannot prove it keeps Gemini on the free sign-in."""
    path = path or settings_path()
    unreadable = (f"Antigravity's settings file ({path}) could not be read, so DATA cannot "
                  f"confirm it keeps Gemini on the free Google sign-in. Fix or delete that file, "
                  f"then try again.")
    try:
        if not path.exists():
            return ""
        if not path.is_file() or path.stat().st_size > 1_000_000:
            return unreadable
        raw = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return unreadable
    if not raw.strip():
        return ""
    try:
        data = json.loads(_strip_jsonc(raw))
    except ValueError:
        # Still not JSON. Name the paid setting if the raw text shows one,
        # and refuse either way.
        m = _RAW_PROVIDER_RE.search(raw)
        problem = _provider_problem(m.group(1), path) if m else ""
        if problem:
            return problem
        if _RAW_API_KEY_RE.search(raw):
            return f"Antigravity has an API key saved in {path}. Remove it, then try again."
        m = _RAW_CLOUD_RE.search(raw)
        if m:
            return _cloud_problem(m.group(1), path)
        return unreadable
    if isinstance(data, dict):
        problem = _provider_problem(str(data.get("modelProvider") or ""), path)
        if problem:
            return problem
    if _has_api_key(data):
        return f"Antigravity has an API key saved in {path}. Remove it, then try again."
    key = _cloud_key(data)
    if key:
        return _cloud_problem(key, path)
    return ""


def _cloud_problem(key: str, path: Path) -> str:
    return (f'Antigravity is set to bill a Google Cloud project ("{key[:40]}" in {path}). '
            f'Remove that setting and sign in with a personal Google account, then try again.')


def _cloud_key(obj, depth: int = 0) -> str:
    """The first Cloud-project key (see _CLOUD_KEYS) with a non-empty value."""
    if depth > 5:
        return ""
    if isinstance(obj, dict):
        for k, v in obj.items():
            norm = str(k).lower().replace("-", "").replace("_", "")
            if norm in _CLOUD_KEYS and v not in (None, False) and (
                    v.strip() if isinstance(v, str) else v not in ({}, [])):
                return str(k)
            if isinstance(v, (dict, list)):
                found = _cloud_key(v, depth + 1)
                if found:
                    return found
    elif isinstance(obj, list):
        for v in obj[:50]:
            found = _cloud_key(v, depth + 1)
            if found:
                return found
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

def build_argv(exe: str, model: str, read_only: bool = False, log_file: str = "") -> list:
    """argv for one headless turn. The prompt goes in on stdin as one
    stream-json message (no Windows 32 KB command-line limit, nothing in the
    process list). Read-only turns leave out --dangerously-skip-permissions
    AND carry deny rules for commands, file writes, web access and MCP
    tools (see READ_ONLY_DENY: without them headless agy still edits files).
    log_file sends agy's log to a per-turn file the runner reads for the
    sign-in mode (see auth_problem)."""
    argv = [exe,
            "--input-format", "stream-json",
            "--output-format", "stream-json",
            "--model", model or DEFAULT_MODEL,
            "--settings", run_settings(read_only),
            "--disable-slash-commands"]
    if log_file:
        argv += ["--log-file", log_file]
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
        ("init", model)      the session started; model is what agy reports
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
            return [("init", self.model), ("thinking", "*Reasoning*")]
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
