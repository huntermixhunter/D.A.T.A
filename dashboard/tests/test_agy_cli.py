"""Tests for DATA's Gemini brain on Google's Antigravity CLI (`agy`):

  * agy_cli          model-list parsing, the Hydrogen-only pick, effort
                     slugs, the init-model check, the money guards (billing
                     env, saved API-key settings read the forgiving way and
                     failing closed, per-run AI-credit override), argv, and
                     the stream-json parser against the documented samples.
  * cli_console      `agy` / `antigravity` aliases, status, the official
                     Google installer, logged-out detection, the sign-in
                     terminal (credit override, Windows quoting, POSIX env).
  * bridge_server    the proven-state sign-in record, the Hydrogen refresh,
                     the effort dial, the login watcher, the POSIX
                     process-group kill, and ask_gemini_cli_stream end to end
                     against a fake agy that, like the real one, prints init
                     before it reads stdin: a normal reply, a sign-in prompt
                     (stopped at once, prompt never sent, no history), a
                     non-Hydrogen model (stopped before the prompt), the
                     watchdog (no start, idle, hard cap), a partial reply
                     then an error, a quota error (handed to failover), and
                     the refusal paths that never spawn anything.

Standard library only, like the rest of the suite:

    cd dashboard
    python -m unittest tests.test_agy_cli -v
"""

import contextlib
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
_DASH = _HERE.parent
if str(_DASH) not in sys.path:
    sys.path.insert(0, str(_DASH))

import agy_cli as agy  # noqa: E402
import cli_console as cc  # noqa: E402


def _load_bridge():
    spec = importlib.util.spec_from_file_location("bridge_server_agy_test", str(_DASH / "bridge_server.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


bs = _load_bridge()

# `agy models` output as printed by CLI v1.5.20 (docs sample, abbreviated).
MODELS_PRO = textwrap.dedent("""\
    Fetching available models...
    gemini-4-neon-xhigh            Gemini 4 Neon (XHigh)
    gemini-4-neon-high             Gemini 4 Neon (High)
    gemini-4-carbon-high           Gemini 4 Carbon (High)
    gemini-4-hydrogen-xhigh        Gemini 4 Hydrogen (XHigh)
    gemini-4-hydrogen-high         Gemini 4 Hydrogen (High)
    gemini-4-hydrogen-medium       Gemini 4 Hydrogen (Medium)
    gemini-4-hydrogen-low          Gemini 4 Hydrogen (Low)
    gemini-pro-orchestrator-neon   Orchestrator (Neon)
    gemini-3.8-flash-high          Gemini 3.8 Flash (High)
    """)
MODELS_FREE = textwrap.dedent("""\
    gemini-4-hydrogen-xhigh        Gemini 4 Hydrogen (XHigh)
    gemini-4-hydrogen-high         Gemini 4 Hydrogen (High)
    gemini-4-hydrogen-medium       Gemini 4 Hydrogen (Medium)
    gemini-4-hydrogen-low          Gemini 4 Hydrogen (Low)
    gemini-3.8-flash-high          Gemini 3.8 Flash (High)
    gemini-3.8-flash-medium        Gemini 3.8 Flash (Medium)
    """)
# Real stdout from v1.5.20 on a free personal account (captured 2026-11-29):
# slug and display name are separated by ONE TAB, not padded with spaces.
MODELS_REAL = ("gemini-4-hydrogen-high\tGemini 4 Hydrogen (High)\n"
               "gemini-4-hydrogen-xhigh\tGemini 4 Hydrogen (XHigh)\n"
               "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n"
               "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
               "gemini-3.8-flash-high\tGemini 3.8 Flash (High)\n"
               "gemini-3.8-flash-medium\tGemini 3.8 Flash (Medium)\n"
               "gemini-3.8-flash-low\tGemini 3.8 Flash (Low)\n"
               "claude-sonnet-4-6\tClaude Sonnet 4.6 (Thinking)\n"
               "claude-opus-4-6-thinking\tClaude Opus 4.6 (Thinking)\n"
               "gpt-oss-120b-medium\tGPT-OSS 120B (Medium)\n")
# Real stderr from v1.5.20 with no session (captured 2026-11-29).
SIGNED_OUT_MODELS = ("Fetching available models...\n"
                     "Error: Please sign in to view available models. "
                     "Launch the CLI without arguments to sign in.\n")
SIGNED_OUT_TURN = ("Authentication required. Please visit the URL to log in:\n"
                   "  https://accounts.google.com/o/oauth2/auth?access_type=offline\n\n"
                   "Waiting for authentication (timeout 60s)...\n")

# Documented stream-json samples (antigravity.google/docs/cli/headless).
CID = "c3b66b04-872b-4fbe-a3a4-058a026ef20a"
EV_INIT = {"event": "init", "conversation_id": CID,
           "init": {"cwd": "/home/user/project", "tools": ["run_command"],
                    "permission_mode": "always-proceed", "model": "gemini-4-hydrogen-high"}}
EV_ACTIVE = {"event": "step_update", "step_update": {
    "conversation_id": CID, "step_index": 3, "state": "ACTIVE",
    "step_type": "agent_response", "text_delta": "apple"}}
EV_DONE = {"event": "step_update", "step_update": {
    "conversation_id": CID, "step_index": 3, "state": "DONE",
    "step_type": "agent_response", "text_delta": "\n", "duration_seconds": 6.28}}
EV_TOOL = {"event": "step_update", "step_update": {
    "conversation_id": CID, "step_index": 4, "state": "DONE", "step_type": "tool",
    "tool_name": "run_command", "duration_seconds": 0.07,
    "tool_info": {"name": "run_command",
                  "parameters": {"CommandLine": "echo hello_headless_demo"},
                  "output": "hello_headless_demo\r\n"}}}
EV_RESULT = {"event": "result", "result": {
    "conversation_id": CID, "status": "SUCCESS", "response": "apple\n",
    "duration_seconds": 6.88, "num_turns": 1,
    "usage": {"input_tokens": 10418, "output_tokens": 589, "thinking_tokens": 551,
              "cache_read_tokens": 8113, "total_tokens": 11007}}}


def _lines(*events):
    return [json.dumps(e) for e in events]


# ═════════════════════════════════════════════════════════════════════════
# agy_cli: models and effort
# ═════════════════════════════════════════════════════════════════════════
class Models(unittest.TestCase):
    def test_parse_skips_progress_line(self):
        slugs = [s for s, _ in agy.parse_models(MODELS_PRO)]
        self.assertEqual(slugs[0], "gemini-4-neon-xhigh")
        self.assertIn("gemini-4-hydrogen-high", slugs)
        self.assertNotIn("fetching", " ".join(slugs))
        self.assertEqual(dict(agy.parse_models(MODELS_PRO))["gemini-4-hydrogen-low"],
                         "Gemini 4 Hydrogen (Low)")

    def test_real_tab_separated_output(self):
        models = agy.parse_models(MODELS_REAL)
        self.assertEqual(len(models), 10)
        self.assertEqual(models[0], ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"))
        self.assertEqual(agy.pick_hydrogen([s for s, _ in models]), "gemini-4-hydrogen-high")

    def test_free_tier_picks_hydrogen_high(self):
        slugs = [s for s, _ in agy.parse_models(MODELS_FREE)]
        self.assertEqual(agy.pick_hydrogen(slugs), "gemini-4-hydrogen-high")

    def test_paid_plan_still_gets_hydrogen_only(self):
        slugs = [s for s, _ in agy.parse_models(MODELS_PRO)]
        pick = agy.pick_hydrogen(slugs)
        self.assertEqual(pick, "gemini-4-hydrogen-high")
        for paid in ("neon", "carbon", "orchestrator", "argon"):
            self.assertNotIn(paid, pick)

    def test_newest_hydrogen_generation_wins(self):
        slugs = ["gemini-4-hydrogen-high", "gemini-4.5-hydrogen-medium", "gemini-4.5-hydrogen-low"]
        self.assertEqual(agy.pick_hydrogen(slugs), "gemini-4.5-hydrogen-medium")
        self.assertEqual(agy.pick_hydrogen(["gemini-4-hydrogen-low"]), "gemini-4-hydrogen-low")
        self.assertEqual(agy.pick_hydrogen(["gemini-4-neon-high"]), "")
        self.assertEqual(agy.pick_hydrogen([]), "")

    def test_effort_slug_swap(self):
        listed = [s for s, _ in agy.parse_models(MODELS_FREE)]
        base = "gemini-4-hydrogen-high"
        self.assertEqual(agy.with_effort(base, "", listed), base)          # Auto
        self.assertEqual(agy.with_effort(base, "low", listed), "gemini-4-hydrogen-low")
        self.assertEqual(agy.with_effort(base, "xhigh", listed), "gemini-4-hydrogen-xhigh")
        self.assertEqual(agy.with_effort(base, "ultra", listed), base)     # not a Hydrogen level
        self.assertEqual(agy.with_effort(base, "low", ["gemini-4-hydrogen-high"]), base)  # not listed
        self.assertEqual(agy.with_effort(base, "low", []), "gemini-4-hydrogen-low")      # no list yet
        self.assertEqual(agy.with_effort("gemini-4-neon-high", "low", listed), "gemini-4-neon-high")

    def test_max_is_not_a_hydrogen_level(self):
        self.assertFalse(agy.is_hydrogen("gemini-4-hydrogen-max"))
        self.assertEqual(agy.pick_hydrogen(["gemini-4-hydrogen-max"]), "")
        self.assertEqual(agy.pick_hydrogen(["gemini-4-hydrogen-max", "gemini-4-hydrogen-low"]),
                         "gemini-4-hydrogen-low")

    def test_init_model_check(self):
        for ok in ("gemini-4-hydrogen-high", "GEMINI-4-HYDROGEN-LOW", "gemini-4.1-hydrogen-xhigh",
                   "Gemini 4 Hydrogen (High)", "Gemini 4 Hydrogen"):
            self.assertEqual(agy.model_problem(ok), "", ok)
        for bad in ("gemini-4-neon-high", "gemini-4-carbon-high", "gemini-pro-orchestrator-neon",
                    "Gemini 4 Neon (High)", "gemini-4-hydrogen-max", "claude-opus-4-6-thinking"):
            self.assertIn("instead of Gemini Hydrogen", agy.model_problem(bad), bad)
        # With --model set, init always names the model, so silence fails closed.
        for empty in ("", "   ", None):
            self.assertIn("did not say which model", agy.model_problem(empty))

    def test_sign_in_check(self):
        self.assertIsNone(agy.auth_problem(""))                       # not logged yet
        self.assertIsNone(agy.auth_problem("I1129 server.go:1] Language server listening\n"))
        self.assertEqual(agy.auth_problem("noise\n" + auth_log() + "more\n"), "")
        self.assertEqual(agy.auth_problem(auth_log("Consumer")), "")
        self.assertIn('signed in with "gemini_api_key"', agy.auth_problem(auth_log("gemini_api_key")))
        self.assertIn('signed in with ""', agy.auth_problem(auth_log("")))
        self.assertIn('Google Cloud project "proj-1"', agy.auth_problem(auth_log("consumer", "proj-1")))
        # Any billed sign-in in the run refuses it, even after a free one.
        self.assertTrue(agy.auth_problem(auth_log() + auth_log("enterprise_gateway")))
        self.assertTrue(agy.auth_problem(auth_log("enterprise_gateway") + auth_log()))

    def test_label(self):
        self.assertEqual(agy.label("gemini-4-hydrogen-xhigh"), "Gemini 4 Hydrogen")
        self.assertEqual(agy.label("gemini-4.5-hydrogen-low"), "Gemini 4.5 Hydrogen")


class ListModels(unittest.TestCase):
    def _run(self, rc, out="", err=""):
        cp = subprocess.CompletedProcess(["agy", "models"], rc, out, err)
        with mock.patch.object(agy.subprocess, "run", return_value=cp) as run:
            res = agy.list_models("agy.exe", env={})
        argv = run.call_args.args[0]
        self.assertEqual(argv, ["agy.exe", "models"])
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        return res

    def test_signed_in(self):
        slugs, signed_in, err = self._run(0, MODELS_FREE)
        self.assertTrue(signed_in)
        self.assertIn("gemini-4-hydrogen-high", slugs)
        self.assertEqual(err, "")

    def test_signed_out(self):
        slugs, signed_in, err = self._run(1, "", SIGNED_OUT_MODELS)
        self.assertEqual((slugs, signed_in), ([], False))
        self.assertIn("sign in", err)

    def test_real_listing_and_unparseable_success(self):
        slugs, signed_in, _ = self._run(0, MODELS_REAL)
        self.assertTrue(signed_in)
        self.assertIn("gemini-4-hydrogen-low", slugs)
        # A clean exit still proves the session if the format ever changes.
        slugs, signed_in, err = self._run(0, "some new layout\n")
        self.assertEqual((slugs, signed_in), ([], True))
        self.assertTrue(err)

    def test_unknown_on_other_errors(self):
        self.assertIsNone(self._run(1, "", "dial tcp: no such host")[1])

    def test_timeout_and_missing_exe(self):
        with mock.patch.object(agy.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("agy", 25)):
            self.assertEqual(agy.list_models("agy.exe")[:2], ([], None))
        self.assertEqual(agy.list_models("")[:2], ([], None))


# ═════════════════════════════════════════════════════════════════════════
# agy_cli: money guards and argv
# ═════════════════════════════════════════════════════════════════════════
class MoneyGuards(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "settings.json"

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, obj):
        self.path.write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")

    def test_billing_env_is_stripped(self):
        base = {k: "x" for k in agy.BILLING_ENV}
        base.update({"PATH": "p", "ANTHROPIC_API_KEY": "a", "USERPROFILE": "u"})
        env = agy.child_env(base)
        for k in (*agy.BILLING_ENV, "ANTHROPIC_API_KEY"):
            self.assertNotIn(k, env)
        self.assertEqual((env["PATH"], env["USERPROFILE"], env["NO_COLOR"]), ("p", "u", "1"))
        for k in ("GEMINI_API_KEY", "AGY_ADC_AUTH", "GOOGLE_CLOUD_PROJECT",
                  "AGY_LLM_GATEWAY_URL", "AGY_BUSINESS_PAYGO_TIER", "CLOUDSDK_CORE_PROJECT"):
            self.assertIn(k, agy.BILLING_ENV)

    def test_billing_env_families_are_stripped(self):
        # Whole families go, including names agy has not shipped yet, in any case.
        billing = ("AGY_LLM_GATEWAY_TIER_PRO", "AGY_SOMETHING_NEW", "GEMINI_DEFAULT_PROJECT",
                   "google_cloud_project", "GOOGLE_VERTEX_BASE_URL", "CLOUDSDK_CORE_PROJECT",
                   "GCLOUD_PROJECT", "VERTEXAI_PROJECT")
        keep = ("PATH", "AGYX", "MY_GOOGLE_NOTE", "SYSTEMROOT", "HTTPS_PROXY")
        for name in billing:
            self.assertTrue(agy.is_billing_var(name), name)
        for name in keep:
            self.assertFalse(agy.is_billing_var(name), name)
        env = agy.child_env({k: "x" for k in (*billing, *keep)})
        self.assertEqual(sorted(k for k in env if k != "NO_COLOR"), sorted(keep))

    def test_settings_ok_cases(self):
        self.assertEqual(agy.settings_problem(self.path), "")       # no file
        self._write({"useG1Credits": True, "agentMode": "auto"})    # overridden per run
        self.assertEqual(agy.settings_problem(self.path), "")
        self._write("")                                             # empty file
        self.assertEqual(agy.settings_problem(self.path), "")
        self._write({"modelProvider": "google", "apiKey": ""})      # free path, blank key
        self.assertEqual(agy.settings_problem(self.path), "")
        # Hand-edited JSONC: a URL's // is not a comment, so this still parses.
        self._write('// my settings\n{"docs": "https://antigravity.google/x//y", /* c */\n'
                    ' "agentMode": "auto",\n}\n')
        self.assertEqual(agy.settings_problem(self.path), "")

    def test_api_key_mode_is_refused(self):
        self._write({"modelProvider": "gemini"})
        self.assertIn("API key", agy.settings_problem(self.path))
        self._write({"mcp": {"server": {"apiKey": "abc123"}}})
        self.assertIn("API key", agy.settings_problem(self.path))

    def test_forgiving_formats_still_catch_api_key_mode(self):
        # A byte-order mark (what PowerShell 5.1 writes), comments and a
        # trailing comma must not hide the paid setting.
        self.path.write_bytes(b'\xef\xbb\xbf{"modelProvider": "gemini"}')
        self.assertIn("API key", agy.settings_problem(self.path))
        for text in ('{\n  // switched to my key\n  "modelProvider": "gemini"\n}',
                     '{ /* note */ "modelProvider": "gemini" }',
                     '{"modelProvider": "gemini",}',
                     '{"note": "/* not a comment */", "modelProvider": "gemini"}',
                     '{"mcp": {"apiKey": "abc123",},}'):
            self._write(text)
            self.assertIn("API key", agy.settings_problem(self.path), text)

    def test_cloud_project_settings_are_refused(self):
        # The "Use a Google Cloud project" sign-in saves a gcp block; it bills
        # the project while init still names Hydrogen.
        for obj in ({"gcp": {"project": "my-proj", "location": "us-central1"}},
                    {"gcp": "my-proj"},
                    {"auth": {"quotaProject": "my-proj"}},
                    {"adc_auth_mode": True},
                    {"gcpProjects": ["a"]}):
            self._write(obj)
            self.assertIn("bill a Google Cloud project", agy.settings_problem(self.path), obj)
        for obj in ({"gcp": {}}, {"gcp": None}, {"gcp": ""}, {"quotaProject": "  "},
                    {"trustedWorkspaces": ["C:\\Users\\me"]}):
            self._write(obj)
            self.assertEqual(agy.settings_problem(self.path), "", obj)
        # Broken JSON that shows a gcp block is named for what it is.
        self._write('{"gcp": {"project": "my-proj"} "oops"')
        self.assertIn("bill a Google Cloud project", agy.settings_problem(self.path))

    def test_unparseable_settings_fail_closed(self):
        self._write("{ not json")
        self.assertIn("could not be read", agy.settings_problem(self.path))
        # Broken JSON that still shows a paid setting is named for what it is.
        self._write('{"modelProvider": "gemini" "oops"')
        self.assertIn('bill a "gemini" API key', agy.settings_problem(self.path))
        self._write('{"geminiApiKey": "AIza123" ]]')
        self.assertIn("API key saved", agy.settings_problem(self.path))
        self.path.write_bytes(b"x" * 1_000_001)
        self.assertIn("could not be read", agy.settings_problem(self.path))
        self.path.unlink()
        self.path.mkdir()                                           # not a file
        self.assertIn("could not be read", agy.settings_problem(self.path))

    def test_argv(self):
        argv = agy.build_argv("agy.exe", "gemini-4-hydrogen-high")
        self.assertEqual(argv[0], "agy.exe")
        self.assertNotIn("-p", argv)
        for pair in (("--input-format", "stream-json"), ("--output-format", "stream-json"),
                     ("--model", "gemini-4-hydrogen-high")):
            i = argv.index(pair[0])
            self.assertEqual(argv[i + 1], pair[1])
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertEqual(settings, {"useG1Credits": False})        # no deny rules on full turns
        self.assertIn("--disable-slash-commands", argv)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--log-file", argv)
        argv = agy.build_argv("agy.exe", "gemini-4-hydrogen-high", log_file="C:/t/turn.log")
        self.assertEqual(argv[argv.index("--log-file") + 1], "C:/t/turn.log")

    def test_read_only_argv_denies_writes_and_commands(self):
        # Headless agy auto-approves workspace edits and safe commands, so a
        # read-only turn needs explicit deny rules. These exact strings were
        # proven live on v1.5.20 (2026-11-29): with them a write_to_file and a
        # run_command were both refused ("matches a user-configured deny
        # rule") and no file appeared; without them the same write succeeded.
        # agy ignores a rule it cannot parse, so changing one needs a new
        # live check. read_url(*) and download_url(*) (added after Worf's
        # review the same day) use the same documented form but could NOT be
        # proven live: headless v1.5.20 offers no URL-reading tool at all, with
        # or without them (only search_web). They stand guard for a release
        # that adds one.
        argv = agy.build_argv("agy.exe", "gemini-4-hydrogen-high", read_only=True)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertIs(settings["useG1Credits"], False)
        self.assertEqual(settings["permissions"]["deny"],
                         ["command(*)", "write_file(*)", "execute_url(*)", "mcp(*)",
                          "read_url(*)", "download_url(*)"])
        self.assertNotIn("allow", settings["permissions"])

    def test_user_message_is_one_json_line(self):
        line = agy.user_message('line one\nline "two"')
        self.assertTrue(line.endswith("\n"))
        self.assertEqual(line.count("\n"), 1)
        self.assertEqual(json.loads(line),
                         {"event": "user", "message": {"content": 'line one\nline "two"'}})

    def test_install_commands_are_googles(self):
        self.assertIn("https://antigravity.google/cli/install.ps1", agy.install_shell_cmd()
                      if os.name == "nt" else agy.INSTALL_PS)
        self.assertEqual(agy.INSTALL_SH, "curl -fsSL https://antigravity.google/cli/install.sh | bash")


# ═════════════════════════════════════════════════════════════════════════
# agy_cli: stream parser
# ═════════════════════════════════════════════════════════════════════════
class Stream(unittest.TestCase):
    def _feed(self, lines):
        p = agy.StreamParser()
        actions = []
        for ln in lines:
            actions += p.feed(ln)
        return p, actions

    def test_documented_turn(self):
        p, actions = self._feed(_lines(EV_INIT, EV_ACTIVE, EV_DONE, EV_TOOL, EV_RESULT))
        tokens = "".join(v for k, v in actions if k == "token")
        self.assertEqual(tokens, "apple\n")
        self.assertEqual(p.final_text(), "apple\n")
        self.assertIn(("tool", "run_command"), actions)
        self.assertIn(("thinking", "Running run_command: echo hello_headless_demo"), actions)
        self.assertEqual(actions[0], ("init", "gemini-4-hydrogen-high"))
        self.assertEqual(actions[-1], ("result", ""))
        self.assertEqual(p.status, "SUCCESS")
        self.assertEqual(p.conversation_id, CID)
        self.assertEqual(p.model, "gemini-4-hydrogen-high")
        self.assertEqual(p.usage(), {"input_tokens": 10418, "output_tokens": 589,
                                     "cache_read_tokens": 8113, "thinking_tokens": 551})

    def test_cumulative_done_is_not_duplicated(self):
        done = json.loads(json.dumps(EV_DONE))
        done["step_update"]["text_delta"] = "apple pie"
        p, actions = self._feed(_lines(EV_ACTIVE, done))
        self.assertEqual(p.text, "apple pie")

    def test_separate_response_steps_get_a_gap(self):
        later = json.loads(json.dumps(EV_ACTIVE))
        later["step_update"].update({"step_index": 5, "text_delta": "Done."})
        first = json.loads(json.dumps(EV_ACTIVE))
        first["step_update"]["text_delta"] = "Checking."
        p, _ = self._feed(_lines(first, EV_TOOL, later))
        self.assertEqual(p.text, "Checking.\n\nDone.")

    def test_result_only_response_is_used(self):
        p, _ = self._feed(_lines(EV_INIT, EV_RESULT))
        self.assertEqual(p.text, "")
        self.assertEqual(p.final_text(), "apple\n")

    def test_error_result(self):
        err = {"event": "result", "result": {"status": "ERROR", "response": "",
                                             "error": "invalid model selection", "usage": {}}}
        p, _ = self._feed(_lines(err))
        self.assertEqual((p.status, p.error), ("ERROR", "invalid model selection"))
        self.assertEqual(p.usage()["input_tokens"], 0)

    def test_tool_failure_and_noise(self):
        bad = json.loads(json.dumps(EV_TOOL))
        bad["step_update"]["tool_info"]["error"] = {"type": "x", "message": "denied"}
        p, actions = self._feed(["", "not json", "[1,2]", json.dumps({"event": "future"}),
                                 json.dumps(bad), json.dumps(bad)])
        self.assertEqual([a for a in actions if a[0] == "tool"], [("tool", "run_command")])
        self.assertIn(("thinking", "  run_command failed: denied"), actions)

    def test_auth_prompt_detection(self):
        self.assertTrue(agy.AUTH_REQUIRED_RE.search(SIGNED_OUT_TURN.splitlines()[0]))
        self.assertFalse(agy.AUTH_REQUIRED_RE.search("Fetching available models..."))


# ═════════════════════════════════════════════════════════════════════════
# cli_console wiring
# ═════════════════════════════════════════════════════════════════════════
class Console(unittest.TestCase):
    def test_aliases_and_commands(self):
        for t in ("agy", "antigravity", "gemini login", "agy /login", "gemini logout"):
            spec = cc.parse_command(t)
            self.assertEqual((spec["family"], spec["mode"], spec["action"]),
                             ("gemini", "terminal", "login"), t)
        st = cc.parse_command("agy status")
        self.assertEqual((st["args"], st["mode"], st["action"]), (["models"], "pipe", "status"))
        self.assertEqual(cc.parse_command("antigravity --version")["args"], ["--version"])
        self.assertEqual(cc.parse_command("/status", "gemini")["args"], ["models"])
        self.assertIsNone(cc.parse_command("agy -p 'rm -rf /'"))

    def test_install_runs_googles_script_not_npm(self):
        for t in ("install gemini", "install agy"):
            spec = cc.parse_command(t)
            self.assertEqual(spec["kind"], "script")
            argv, err = cc.build_argv(spec, lambda pid: "")
            self.assertEqual(err, "")
            self.assertIn(argv, (agy.install_argv(),))
        self.assertIsNone(cc.parse_command("npm i -g @google/gemini-cli"))

    def test_cli_runs_resolved_agy(self):
        argv, err = cc.build_argv(cc.parse_command("gemini status"), lambda pid: "C:/x/agy.exe")
        self.assertEqual((argv, err), (["C:/x/agy.exe", "models"], ""))

    def test_logged_out_detection(self):
        self.assertTrue(cc.looks_logged_out("gemini", SIGNED_OUT_TURN))
        self.assertTrue(cc.looks_logged_out("gemini", SIGNED_OUT_MODELS))
        self.assertFalse(cc.looks_logged_out("gemini", "quota exceeded"))

    def test_child_env_strips_google_billing(self):
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k", "AGY_ADC_AUTH": "true",
                                          "AGY_LLM_GATEWAY_URL": "https://gw",
                                          "GOOGLE_SOMETHING_NEW": "x"}):
            env = cc.child_env()
        for key in ("GEMINI_API_KEY", "AGY_ADC_AUTH", "AGY_LLM_GATEWAY_URL", "GOOGLE_SOMETHING_NEW"):
            self.assertNotIn(key, env)

    def test_alias_where_a_family_name_goes(self):
        self.assertEqual(cc.parse_command("install antigravity")["family"], "gemini")
        self.assertEqual(cc.parse_command("Antigravity status")["args"], ["models"])
        self.assertEqual(cc.parse_command("AGY --version")["args"], ["--version"])

    def test_sign_in_terminal_never_uses_ai_credits(self):
        spec = cc.parse_command("gemini login")
        argv, err = cc.build_argv(spec, lambda pid: "C:/x/agy.exe")
        self.assertEqual(err, "")
        self.assertEqual(argv, ["C:/x/agy.exe", "--settings", agy.RUN_SETTINGS])
        self.assertIs(json.loads(argv[2])["useG1Credits"], False)

    def test_windows_terminal_line_survives_spaces_and_json(self):
        line = cc.windows_terminal_cmdline([r"C:\Users\Jo Smith\agy.exe", "--settings",
                                            agy.RUN_SETTINGS])
        self.assertEqual(line, r'cmd.exe /s /k ""C:\Users\Jo Smith\agy.exe" --settings '
                               r'{\"useG1Credits\":false}"')
        if os.name == "nt":
            with mock.patch.object(cc.subprocess, "Popen") as popen:
                ok, _ = cc.open_terminal(["C:/x/agy.exe", "--settings", agy.RUN_SETTINGS], "gemini")
            self.assertTrue(ok)
            self.assertTrue(popen.call_args.args[0].startswith('cmd.exe /s /k "'))
            self.assertNotIn("GEMINI_API_KEY", popen.call_args.kwargs["env"])

    def test_posix_terminal_unsets_billing_keys(self):
        argv = cc.posix_terminal_argv(["agy", "--settings", agy.RUN_SETTINGS])
        self.assertEqual(argv[0], "env")
        self.assertEqual(argv[-3:], ["agy", "--settings", agy.RUN_SETTINGS])
        unset = {argv[i + 1] for i, a in enumerate(argv[:-3]) if a == "-u"}
        for key in ("GEMINI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "AGY_ADC_AUTH",
                    "ANTHROPIC_API_KEY"):
            self.assertIn(key, unset)
        self.assertEqual(argv[-7:-3], ["sh", "-c", cc._POSIX_UNSET_FAMILIES, "sh"])

    @unittest.skipUnless(shutil.which("sh") and shutil.which("sed") and shutil.which("env"),
                         "needs a POSIX sh, sed and env")
    def test_posix_family_unset_step_runs(self):
        # Variables a login shell exports (DATA never sees them) are cleared
        # by prefix inside the command, after the profile has run.
        argv = cc.posix_terminal_argv(["env"])
        sh_part = argv[argv.index("sh"):]
        env = dict(os.environ, AGY_LLM_GATEWAY_URL="https://gw", GOOGLE_NEW_THING="x",
                   GEMINI_DEFAULT_PROJECT="p", VERTEXAI_PROJECT="v", KEEP_ME="1")
        out = subprocess.run(sh_part, capture_output=True, text=True, env=env, timeout=30).stdout
        names = {line.split("=", 1)[0] for line in out.splitlines() if "=" in line}
        self.assertIn("KEEP_ME", names)
        for gone in ("AGY_LLM_GATEWAY_URL", "GOOGLE_NEW_THING", "GEMINI_DEFAULT_PROJECT",
                     "VERTEXAI_PROJECT"):
            self.assertNotIn(gone, names)


# ═════════════════════════════════════════════════════════════════════════
# bridge_server wiring
# ═════════════════════════════════════════════════════════════════════════
class BridgeBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.state = self.dir / "agy_session.json"
        self._patches = [mock.patch.object(bs, "_AGY_SESSION_FILE", self.state),
                         mock.patch.object(bs._agy, "settings_problem", return_value="")]
        for p in self._patches:
            p.start()
        self._saved = (bs._PENDING_CLI_AUTH, dict(bs.PROVIDERS["gemini"]))

    def tearDown(self):
        for p in self._patches:
            p.stop()
        bs._PENDING_CLI_AUTH = self._saved[0]
        bs.PROVIDERS["gemini"].clear()
        bs.PROVIDERS["gemini"].update(self._saved[1])
        self._tmp.cleanup()


class BridgeState(BridgeBase):
    def test_provider_entry(self):
        p = bs.PROVIDERS["gemini"]
        self.assertEqual(p["executables"][0], "agy")
        self.assertTrue(agy.is_hydrogen(p["model"]))
        conn = next(c for c in bs.CONNECTOR_CATALOG if c["id"] == "gemini")
        self.assertEqual(conn["install_cmd"], agy.install_shell_cmd())
        self.assertEqual(conn["login_cmd"], "gemini login")

    def test_no_record_means_signed_out_and_probes_in_background(self):
        with mock.patch.object(bs, "_agy_probe_async") as probe:
            self.assertFalse(bs._gemini_cli_authenticated())
        probe.assert_called_once()

    def test_recorded_states(self):
        bs._agy_record_session(True, "test")
        self.assertTrue(bs._gemini_cli_authenticated())
        bs._agy_record_session(False, "test")
        self.assertFalse(bs._gemini_cli_authenticated())
        data = json.loads(self.state.read_text(encoding="utf-8"))
        self.assertEqual(set(data), {"signed_in", "checked", "source"})   # no token, no account

    def test_api_key_setting_reads_as_signed_out(self):
        bs._agy_record_session(True, "test")
        with mock.patch.object(bs._agy, "settings_problem", return_value="API key saved"):
            self.assertFalse(bs._gemini_cli_authenticated())

    def test_unchanged_state_is_not_rewritten_within_the_hour(self):
        bs._agy_record_session(True, "test")
        first = self.state.stat().st_mtime_ns
        time.sleep(0.02)
        bs._agy_record_session(True, "test")
        self.assertEqual(self.state.stat().st_mtime_ns, first)
        bs._agy_record_session(False, "test")
        self.assertFalse(json.loads(self.state.read_text(encoding="utf-8"))["signed_in"])

    def test_refresh_applies_hydrogen_only(self):
        bs._apply_gemini_models([s for s, _ in agy.parse_models(MODELS_PRO)])
        self.assertEqual(bs.PROVIDERS["gemini"]["model"], "gemini-4-hydrogen-high")
        self.assertEqual(bs.PROVIDERS["gemini"]["display"], "Gemini 4 Hydrogen")
        bs._apply_gemini_models([])
        self.assertEqual(bs.PROVIDERS["gemini"]["model"], agy.DEFAULT_MODEL)

    def test_effort_dial(self):
        levels = [l["id"] for l in bs._provider_effort_levels("gemini")]
        self.assertEqual(levels, ["", "low", "medium", "high", "xhigh"])
        with mock.patch.object(bs, "_current_provider_id", return_value="gemini"), \
             mock.patch.object(bs, "_current_effort", return_value="max"):
            self.assertEqual(bs._agy_turn_model(), "gemini-4-hydrogen-xhigh")   # clamps down
        with mock.patch.object(bs, "_current_provider_id", return_value="gemini"), \
             mock.patch.object(bs, "_current_effort", return_value=""):
            self.assertEqual(bs._agy_turn_model(), "gemini-4-hydrogen-high")
        bs.PROVIDERS["gemini"]["model"] = "gemini-4-neon-high"   # never runs a paid model
        with mock.patch.object(bs, "_current_provider_id", return_value="gemini"), \
             mock.patch.object(bs, "_current_effort", return_value=""):
            self.assertEqual(bs._agy_turn_model(), agy.DEFAULT_MODEL)

    def test_concurrent_records_do_not_collide(self):
        def record(i):
            for j in range(25):
                bs._agy_record_session(bool((i + j) % 2), "test")
        with mock.patch.object(bs.log, "warning") as warn:
            threads = [threading.Thread(target=record, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        warn.assert_not_called()
        self.assertIn("signed_in", json.loads(self.state.read_text(encoding="utf-8")))
        self.assertEqual(list(self.dir.glob("*.tmp")), [])

    def test_login_watcher_unlocks_the_brain_once_signed_in(self):
        bs._PENDING_CLI_AUTH = "gemini"
        with mock.patch.object(bs, "_agy_probe_and_record", side_effect=[False, None, True]) as probe, \
             mock.patch.object(bs, "_bust_auth_cache") as bust, \
             mock.patch.object(bs, "ACTIVE_PROVIDER", "gemini"):
            bs._agy_watch_sign_in(limit_s=10, every_s=0.05)
            bs._agy_watch_sign_in(limit_s=10, every_s=0.05)   # already watching: no second thread
            deadline = time.time() + 10
            while bs._agy_watch_lock.locked() and time.time() < deadline:
                time.sleep(0.02)
        self.assertEqual(probe.call_count, 3)
        bust.assert_called_once()
        self.assertEqual(bs._PENDING_CLI_AUTH, "")

    def test_login_watcher_gives_up_quietly(self):
        bs._PENDING_CLI_AUTH = "gemini"
        with mock.patch.object(bs, "_agy_probe_and_record", return_value=False), \
             mock.patch.object(bs, "_bust_auth_cache") as bust:
            bs._agy_watch_sign_in(limit_s=0.2, every_s=0.05)
            deadline = time.time() + 10
            while bs._agy_watch_lock.locked() and time.time() < deadline:
                time.sleep(0.02)
        self.assertFalse(bs._agy_watch_lock.locked())
        bust.assert_not_called()
        self.assertEqual(bs._PENDING_CLI_AUTH, "gemini")

    def test_console_status_asks_agy_itself(self):
        with mock.patch.object(bs, "_provider_executable", return_value="C:/x/agy.exe"), \
             mock.patch.object(bs, "_bust_auth_cache"), \
             mock.patch.object(bs, "_agy_probe_and_record", return_value=True) as probe:
            self.assertTrue(bs._cli_logged_in("gemini"))
            probe.assert_called_once_with("console")
            with mock.patch.object(bs._agy, "settings_problem", return_value="API key saved"):
                self.assertFalse(bs._cli_logged_in("gemini"))
            probe.return_value = False
            self.assertFalse(bs._cli_logged_in("gemini"))
            probe.return_value = None          # unknown (offline): the recorded state decides
            with mock.patch.object(bs, "_provider_authenticated", return_value=True) as fallback:
                self.assertTrue(bs._cli_logged_in("gemini"))
            fallback.assert_called_once_with("gemini")

    def test_refresh_pass_gemini_slot(self):
        class _Store(dict):
            def set(self, key, value):
                self[key] = value
        store, errors = _Store(), {"gemini": "old error"}
        listing = ([s for s, _ in agy.parse_models(MODELS_REAL)], True, "")
        with mock.patch.object(bs, "_MODEL_REFRESH", store), \
             mock.patch.object(bs, "_provider_executable", return_value="C:/x/agy.exe"), \
             mock.patch.object(bs._agy, "list_models", return_value=listing) as lm:
            bs.PROVIDERS["gemini"]["model"] = "gemini-4-hydrogen-low"
            self.assertEqual(bs._refresh_gemini_slot(True, errors),
                             "gemini: gemini-4-hydrogen-low -> gemini-4-hydrogen-high")
            self.assertNotIn("gemini", errors)
            self.assertIn("gemini-4-hydrogen-high", store["gemini"]["models"])
            self.assertTrue(bs._agy_session_state()["signed_in"])
            # Signed out: the error is kept, the record flips, the slot stays put.
            lm.return_value = ([], False, "Please sign in")
            self.assertEqual(bs._refresh_gemini_slot(True, errors), "")
            self.assertEqual(errors["gemini"], "Please sign in")
            self.assertFalse(bs._agy_session_state()["signed_in"])
            # An offline pass spawns nothing.
            lm.reset_mock()
            bs._refresh_gemini_slot(False, errors)
            lm.assert_not_called()


class KillPath(unittest.TestCase):
    """The POSIX process-tree kill, driven with mocks so it runs on Windows
    too. The bridge must never killpg its own process group."""

    def _posix(self, stack, pgid, own):
        stack.enter_context(mock.patch.object(bs.os, "getpgid", create=True, return_value=pgid))
        stack.enter_context(mock.patch.object(bs.os, "getpgrp", create=True, return_value=own))
        stack.enter_context(mock.patch.object(signal, "SIGKILL", 9, create=True))
        return stack.enter_context(mock.patch.object(bs.os, "killpg", create=True))

    def test_child_in_its_own_session_gets_killpg(self):
        proc = mock.Mock(pid=4321)
        with contextlib.ExitStack() as stack:
            killpg = self._posix(stack, pgid=4321, own=100)
            bs._kill_posix_tree(proc, 4321)
        killpg.assert_called_once_with(4321, 9)
        proc.kill.assert_not_called()

    def test_child_sharing_the_bridge_group_is_killed_without_killpg(self):
        proc, grandchild = mock.Mock(pid=4321), mock.Mock()
        fake_psutil = mock.Mock()
        fake_psutil.Process.return_value.children.return_value = [grandchild]
        with contextlib.ExitStack() as stack:
            killpg = self._posix(stack, pgid=100, own=100)
            stack.enter_context(mock.patch.object(bs, "psutil", fake_psutil))
            bs._kill_posix_tree(proc, 4321)
        killpg.assert_not_called()
        fake_psutil.Process.assert_called_once_with(4321)
        fake_psutil.Process.return_value.children.assert_called_once_with(recursive=True)
        grandchild.kill.assert_called_once()
        proc.kill.assert_called_once()

    def test_shared_group_without_psutil_still_kills_the_child(self):
        proc = mock.Mock(pid=4321)
        with contextlib.ExitStack() as stack:
            killpg = self._posix(stack, pgid=100, own=100)
            stack.enter_context(mock.patch.object(bs, "psutil", None))
            bs._kill_posix_tree(proc, 4321)
        killpg.assert_not_called()
        proc.kill.assert_called_once()

    def test_spawn_kwargs(self):
        self.assertEqual(bs._cli_spawn_kwargs(posix=True), {"start_new_session": True})
        win = bs._cli_spawn_kwargs(posix=False)
        self.assertIn("creationflags", win)
        self.assertNotIn("start_new_session", win)

    def test_every_chat_runner_spawns_in_its_own_session(self):
        src = (_DASH / "bridge_server.py").read_text(encoding="utf-8")
        calls = re.findall(r"proc = subprocess\.Popen\((.*?)\)\s*\n\s*_register_active_proc\(proc\)",
                           src, re.S)
        self.assertGreaterEqual(len(calls), 4)       # claude, codex, gemini, grok
        for call in calls:
            self.assertIn("**_cli_spawn_kwargs()", call)


# ── Fake agy for the runner tests ────────────────────────────────────────────
_FAKE_AGY = textwrap.dedent(r'''
    import json, sys, time
    mode, prompt_out, events = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
    log_file, auth_line = sys.argv[4], sys.argv[5]
    if mode == "auth":
        # Signed out: agy asks for a sign-in, then reads stdin for a pasted
        # code. Whatever arrives there is recorded, so a test can prove the
        # prompt was never offered up as a sign-in code.
        sys.stderr.write(__AUTH__)
        sys.stderr.flush()
        code = sys.stdin.readline()
        if code:
            with open(prompt_out, "w", encoding="utf-8") as fh:
                fh.write("CODE:" + code)
        time.sleep(60)
        sys.exit(1)
    if mode == "noinit":
        time.sleep(60)
        sys.exit(1)
    if mode == "noisy":
        sys.stderr.write("429 Too Many Requests (retrying)\n" + "log line\n" * 10)
        sys.stderr.flush()
    # Like agy v1.5.20: the sign-in is logged, then the init event goes out,
    # all before stdin is read.
    if log_file and auth_line:
        with open(log_file, "a", encoding="utf-8") as fh:
            fh.write(auth_line)
    for ev in events:
        if ev.get("event") == "init":
            print(json.dumps(ev), flush=True)
    line = sys.stdin.readline()
    if not line:
        sys.exit(0)
    msg = json.loads(line)
    assert msg["event"] == "user", msg
    with open(prompt_out, "w", encoding="utf-8") as fh:
        fh.write(msg["message"]["content"])
    for ev in events:
        if ev.get("event") != "init":
            print(json.dumps(ev), flush=True)
    if mode == "hang":
        time.sleep(60)    # no result: stuck, say, on a tool approval read from stdin
    elif mode == "chatty":
        for _ in range(600):
            print(json.dumps({"event": "step_update", "step_update": {
                "step_index": 3, "state": "ACTIVE", "step_type": "agent_response",
                "text_delta": "."}}), flush=True)
            time.sleep(0.1)
    sys.stdin.read()      # a real agy session ends when stdin closes
''').replace("__AUTH__", repr(SIGNED_OUT_TURN))

EV_INIT_NEON = json.loads(json.dumps(EV_INIT))
EV_INIT_NEON["init"]["model"] = "gemini-4-neon-high"
EV_INIT_NO_MODEL = json.loads(json.dumps(EV_INIT))
EV_INIT_NO_MODEL["init"]["model"] = ""


def auth_log(method="consumer", project=""):
    """agy's sign-in log line, as v1.5.20 writes it."""
    return (f"I1129 22:31:01.806007       1 server_oauth.go:221] applyAuthResult: "
            f"email=someone@example.com, authMethod={method}, quotaProject={project}\n")


AUTH_FREE = auth_log()
EV_QUOTA = {"event": "result", "result": {"status": "ERROR", "response": "",
                                          "error": "You have exhausted your weekly quota.",
                                          "usage": {}}}


class Runner(BridgeBase):
    def setUp(self):
        super().setUp()
        self.fake = self.dir / "fake_agy.py"
        self.fake.write_text(_FAKE_AGY, encoding="utf-8")
        self.prompt_out = self.dir / "prompt.txt"
        self.argv_seen = []

    def _run(self, mode="ok", events=(EV_INIT, EV_ACTIVE, EV_DONE, EV_TOOL, EV_RESULT),
             claim_limit=False, read_only=False, auth_line=AUTH_FREE, **limits):
        real_popen = bs.subprocess.Popen
        test = self
        test.popen_kw = {}
        test.log_file = ""

        def fake_popen(argv, *a, **kw):
            test.argv_seen.append(list(argv))
            test.popen_kw = dict(kw)
            test.log_file = argv[argv.index("--log-file") + 1] if "--log-file" in argv else ""
            return real_popen([sys.executable, str(test.fake), mode, str(test.prompt_out),
                               json.dumps(list(events)), test.log_file, auth_line], *a, **kw)

        events_out, history = [], []
        with contextlib.ExitStack() as stack:
            for name, value in limits.items():       # e.g. _AGY_IDLE_TIMEOUT_S=1.0
                stack.enter_context(mock.patch.object(bs, name, value))
            if limits:
                stack.enter_context(mock.patch.object(bs, "_AGY_WATCH_TICK_S", 0.05))
            stack.enter_context(mock.patch.object(bs, "_turn_read_only", return_value=read_only))
            return self._run_inner(fake_popen, events_out, history, claim_limit)

    def _run_inner(self, fake_popen, events_out, history, claim_limit):
        with mock.patch.object(bs, "_provider_executable", return_value="C:/fake/agy.exe"), \
             mock.patch.object(bs, "_current_provider_id", return_value="gemini"), \
             mock.patch.object(bs, "_current_effort", return_value=""), \
             mock.patch.object(bs.subprocess, "Popen", side_effect=fake_popen), \
             mock.patch.object(bs, "conversation_history", history), \
             mock.patch.object(bs, "_save_history") as save, \
             mock.patch.object(bs, "_log_usage"), \
             mock.patch.object(bs, "_note_tool_use") as tool, \
             mock.patch.object(bs, "auto_recall_hint", return_value=""), \
             mock.patch.object(bs, "resume_digest_hint", return_value=""), \
             mock.patch.object(bs, "_load_soul", return_value="SOUL"), \
             mock.patch.object(bs, "_active_cwd", return_value=str(self.dir)), \
             mock.patch.object(bs._failover, "claim_limit_text", return_value=claim_limit) as lim:
            t0 = time.time()
            bs.ask_gemini_cli_stream("hello there", "", lambda k, v: events_out.append((k, v)))
            self.elapsed = time.time() - t0
        self.save, self.tool, self.limit = save, tool, lim
        return events_out, history

    def test_normal_turn_streams_and_remembers(self):
        bs._agy_record_session(True, "test")
        events, history = self._run()
        tokens = "".join(v for k, v in events if k == "token")
        self.assertEqual(tokens, "apple\n")
        self.assertEqual(events[-1], ("done", ""))
        meta = json.loads([v for k, v in events if k == "meta"][-1])
        self.assertEqual(meta["input_tokens"], 10418 - 8113)
        self.assertEqual(meta["output_tokens"], 589)
        self.assertEqual(meta["models"][0]["model"], "gemini-4-hydrogen-high")
        self.assertEqual(meta["models"][0]["cost_usd"], 0.0)
        self.assertEqual([m["role"] for m in history], ["user", "assistant"])
        self.tool.assert_called_once_with("agy:run_command")
        # The whole prompt went in on stdin, never on the command line.
        sent = self.prompt_out.read_text(encoding="utf-8")
        self.assertTrue(sent.startswith("SOUL"))
        self.assertIn("hello there", sent)
        argv = self.argv_seen[0]
        self.assertNotIn("hello there", " ".join(argv))
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertIs(json.loads(argv[argv.index("--settings") + 1])["useG1Credits"], False)
        self.assertTrue(json.loads(self.state.read_text(encoding="utf-8"))["signed_in"])
        for key, value in bs._cli_spawn_kwargs().items():   # own session on POSIX
            self.assertEqual(self.popen_kw.get(key), value)
        # agy logged to a per-turn file, which is gone after the turn (it
        # holds the account e-mail).
        self.assertTrue(self.log_file)
        self.assertFalse(Path(self.log_file).exists())

    def _assert_stopped_before_prompt(self, events, history, *phrases):
        self.assertLess(self.elapsed, 20)
        self.assertFalse(self.prompt_out.exists())          # the prompt never went out
        tokens = "".join(v for k, v in events if k == "token")
        for phrase in phrases:
            self.assertIn(phrase, tokens)
        self.assertNotIn("apple", tokens)
        self.assertEqual(history, [])
        self.assertEqual(events[-1], ("done", ""))
        self.assertFalse(Path(self.log_file).exists())

    def test_paid_sign_in_is_stopped_before_the_prompt(self):
        for method in ("gemini_api_key", "business_agent_platform_paygo", "enterprise_gateway"):
            with self.subTest(method=method):
                bs._agy_record_session(True, "test")
                events, history = self._run(auth_line=auth_log(method))
                self._assert_stopped_before_prompt(
                    events, history, f'signed in with "{method}" instead of the free Google sign-in',
                    "free Google sign-in only")

    def test_cloud_project_sign_in_is_stopped_before_the_prompt(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(auth_line=auth_log("consumer", "my-billed-project"))
        self._assert_stopped_before_prompt(
            events, history, 'attached Google Cloud project "my-billed-project"')

    def test_missing_sign_in_line_fails_closed(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(auth_line="", _AGY_AUTH_WAIT_S=0.3)
        self._assert_stopped_before_prompt(
            events, history, "did not report which Google sign-in it is using")

    def test_init_without_a_model_is_stopped_before_the_prompt(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(events=(EV_INIT_NO_MODEL, EV_ACTIVE, EV_RESULT))
        self._assert_stopped_before_prompt(
            events, history, "did not say which model it started on",
            "free Hydrogen model only")

    def test_sign_in_prompt_is_stopped_and_the_prompt_never_sent(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(mode="auth")
        self.assertLess(self.elapsed, 20)          # not the CLI's 60 s wait
        # The prompt waits for init, which a signed-out agy never sends, so
        # nothing reached the stdin agy reads its sign-in code from.
        self.assertFalse(self.prompt_out.exists())
        tokens = "".join(v for k, v in events if k == "token")
        self.assertIn("isn't signed in", tokens)
        self.assertIn("gemini login", tokens)
        self.assertNotIn("accounts.google.com", tokens)
        login = [json.loads(v) for k, v in events if k == "needs_login"]
        self.assertEqual(login[0]["family"], "gemini")
        self.assertEqual(history, [])
        self.save.assert_not_called()
        self.assertFalse(json.loads(self.state.read_text(encoding="utf-8"))["signed_in"])
        self.assertEqual(bs._PENDING_CLI_AUTH, "gemini")

    def test_non_hydrogen_model_is_stopped_before_the_prompt(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(events=(EV_INIT_NEON, EV_ACTIVE, EV_RESULT))
        self.assertLess(self.elapsed, 20)
        self.assertFalse(self.prompt_out.exists())
        tokens = "".join(v for k, v in events if k == "token")
        self.assertIn("started on gemini-4-neon-high instead of Gemini Hydrogen", tokens)
        self.assertNotIn("apple", tokens)
        self.assertEqual(history, [])
        meta = json.loads([v for k, v in events if k == "meta"][-1])
        self.assertEqual(meta["models"][0]["model"], "gemini-4-neon-high")
        self.assertEqual((meta["input_tokens"], meta["output_tokens"]), (0, 0))

    def test_usage_records_the_model_agy_reports(self):
        bs._agy_record_session(True, "test")
        low = json.loads(json.dumps(EV_INIT))
        low["init"]["model"] = "gemini-4-hydrogen-low"
        events, _ = self._run(events=(low, EV_ACTIVE, EV_DONE, EV_RESULT))
        meta = json.loads([v for k, v in events if k == "meta"][-1])
        self.assertEqual(meta["models"][0]["model"], "gemini-4-hydrogen-low")

    def test_watchdog_stops_a_cli_that_never_starts(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(mode="noinit", _AGY_START_TIMEOUT_S=1.0)
        self.assertLess(self.elapsed, 20)
        self.assertIn("did not start within 1 second,", "".join(v for k, v in events if k == "token"))
        self.assertFalse(self.prompt_out.exists())
        self.assertEqual(history, [])
        self.assertEqual(events[-1], ("done", ""))

    def test_watchdog_stops_a_read_only_turn_that_goes_quiet(self):
        # A session that streams part of a reply and then never sends its
        # result (waiting on stdin for input that never comes) is ended by the
        # idle limit. Read-only turns carry the deny rules.
        bs._agy_record_session(True, "test")
        events, history = self._run(mode="hang", events=(EV_INIT, EV_ACTIVE), read_only=True,
                                    _AGY_IDLE_TIMEOUT_S=1.0)
        argv = self.argv_seen[0]
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertIn("command(*)", json.loads(argv[argv.index("--settings") + 1])["permissions"]["deny"])
        self.assertLess(self.elapsed, 20)
        tokens = "".join(v for k, v in events if k == "token")
        self.assertTrue(tokens.startswith("apple\n\n("), tokens)
        self.assertIn("went quiet", tokens)
        self.assertEqual(history, [])
        self.assertNotIn("Aborted", tokens)

    def test_watchdog_hard_cap(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(mode="chatty", events=(EV_INIT, EV_ACTIVE),
                                    _AGY_IDLE_TIMEOUT_S=1.0, _AGY_HARD_CAP_S=1.5)
        self.assertLess(self.elapsed, 20)
        tokens = "".join(v for k, v in events if k == "token")
        self.assertIn("ran past DATA's limit", tokens)
        self.assertNotIn("went quiet", tokens)
        self.assertEqual(history, [])

    def test_partial_reply_then_error_is_explained(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(events=(EV_INIT, EV_ACTIVE, EV_QUOTA))
        tokens = "".join(v for k, v in events if k == "token")
        self.assertEqual(tokens, "apple\n\n(Antigravity stopped: You have exhausted your weekly quota.)")
        self.limit.assert_not_called()            # a reply streamed, so no handoff
        self.assertEqual(history, [])
        self.assertEqual(events[-1], ("done", ""))

    def test_quota_error_hands_off_without_history(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(events=(EV_INIT, EV_QUOTA), claim_limit=True)
        self.assertIn("exhausted your weekly quota", self.limit.call_args.args[0])
        self.assertEqual(history, [])
        self.assertEqual(events[-1], ("done", ""))

    def test_quota_match_ignores_old_stderr(self):
        bs._agy_record_session(True, "test")
        bad = {"event": "result", "result": {"status": "ERROR", "response": "",
                                             "error": "invalid model selection", "usage": {}}}
        events, _ = self._run(mode="noisy", events=(EV_INIT, bad))
        matched = self.limit.call_args.args[0]
        self.assertIn("invalid model selection", matched)
        self.assertNotIn("429", matched)          # ten lines back: not this turn's error
        self.assertIn("invalid model selection", "".join(v for k, v in events if k == "token"))

    def test_saved_api_key_refuses_without_spawning(self):
        bs._agy_record_session(True, "test")
        with mock.patch.object(bs._agy, "settings_problem", return_value="Antigravity has an API key saved."):
            events, history = self._run()
        self.assertEqual(self.argv_seen, [])
        self.assertIn("free Google sign-in only", "".join(v for k, v in events if k == "token"))
        self.assertEqual(history, [])

    def test_signed_out_record_rechecks_then_shows_sign_in(self):
        bs._agy_record_session(False, "test")
        with mock.patch.object(bs, "_agy_probe_and_record", return_value=False) as probe:
            events, history = self._run()
        probe.assert_called_once()
        self.assertEqual(self.argv_seen, [])
        self.assertEqual(len([1 for k, _ in events if k == "needs_login"]), 1)

    def test_signed_out_record_proceeds_after_fresh_sign_in(self):
        bs._agy_record_session(False, "test")
        with mock.patch.object(bs, "_agy_probe_and_record", return_value=True):
            events, history = self._run()
        self.assertEqual(len(self.argv_seen), 1)
        self.assertEqual("".join(v for k, v in events if k == "token"), "apple\n")


if __name__ == "__main__":
    unittest.main()
