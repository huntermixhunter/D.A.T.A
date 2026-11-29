"""Tests for DATA's Gemini brain on Google's Antigravity CLI (`agy`):

  * agy_cli          model-list parsing, the Hydrogen-only pick, effort
                     slugs, the money guards (billing env, saved API-key
                     settings, per-run AI-credit override), argv, and the
                     stream-json parser against the documented event samples.
  * cli_console      `agy` / `antigravity` aliases, status, the official
                     Google installer, logged-out detection.
  * bridge_server    the proven-state sign-in record, the Hydrogen refresh,
                     the effort dial, and ask_gemini_cli_stream end to end
                     against a fake agy: a normal reply, a sign-in prompt
                     mid-turn (stopped at once, no history), a quota error
                     (handed to failover), and the refusal paths that never
                     spawn anything.

Standard library only, like the rest of the suite:

    cd dashboard
    python -m unittest tests.test_agy_cli -v
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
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
        for k in ("GEMINI_API_KEY", "AGY_ADC_AUTH", "GOOGLE_CLOUD_PROJECT"):
            self.assertIn(k, agy.BILLING_ENV)

    def test_settings_ok_cases(self):
        self.assertEqual(agy.settings_problem(self.path), "")       # no file
        self._write({"useG1Credits": True, "agentMode": "auto"})    # overridden per run
        self.assertEqual(agy.settings_problem(self.path), "")
        self._write("{ not json")
        self.assertEqual(agy.settings_problem(self.path), "")

    def test_api_key_mode_is_refused(self):
        self._write({"modelProvider": "gemini"})
        self.assertIn("API key", agy.settings_problem(self.path))
        self._write({"mcp": {"server": {"apiKey": "abc123"}}})
        self.assertIn("API key", agy.settings_problem(self.path))

    def test_argv(self):
        argv = agy.build_argv("agy.exe", "gemini-4-hydrogen-high")
        self.assertEqual(argv[0], "agy.exe")
        self.assertNotIn("-p", argv)
        for pair in (("--input-format", "stream-json"), ("--output-format", "stream-json"),
                     ("--model", "gemini-4-hydrogen-high")):
            i = argv.index(pair[0])
            self.assertEqual(argv[i + 1], pair[1])
        settings = json.loads(argv[argv.index("--settings") + 1])
        self.assertIs(settings["useG1Credits"], False)
        self.assertIn("--disable-slash-commands", argv)
        self.assertIn("--dangerously-skip-permissions", argv)
        self.assertNotIn("--dangerously-skip-permissions",
                         agy.build_argv("agy.exe", "gemini-4-hydrogen-high", read_only=True))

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
        with mock.patch.dict(os.environ, {"GEMINI_API_KEY": "k", "AGY_ADC_AUTH": "true"}):
            env = cc.child_env()
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertNotIn("AGY_ADC_AUTH", env)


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


# ── Fake agy for the runner tests ────────────────────────────────────────────
_FAKE_AGY = textwrap.dedent(r'''
    import json, sys, time
    mode = sys.argv[1]
    if mode == "auth":
        sys.stderr.write(__AUTH__)
        sys.stderr.flush()
        time.sleep(60)
        sys.exit(1)
    line = sys.stdin.readline()
    msg = json.loads(line)
    assert msg["event"] == "user", msg
    with open(sys.argv[2], "w", encoding="utf-8") as fh:
        fh.write(msg["message"]["content"])
    events = json.loads(sys.argv[3])
    for ev in events:
        print(json.dumps(ev), flush=True)
    sys.stdin.read()      # a real agy session ends when stdin closes
''').replace("__AUTH__", repr(SIGNED_OUT_TURN))


class Runner(BridgeBase):
    def setUp(self):
        super().setUp()
        self.fake = self.dir / "fake_agy.py"
        self.fake.write_text(_FAKE_AGY, encoding="utf-8")
        self.prompt_out = self.dir / "prompt.txt"
        self.argv_seen = []

    def _run(self, mode="ok", events=(EV_INIT, EV_ACTIVE, EV_DONE, EV_TOOL, EV_RESULT),
             claim_limit=False):
        real_popen = bs.subprocess.Popen
        test = self

        def fake_popen(argv, *a, **kw):
            test.argv_seen.append(list(argv))
            return real_popen([sys.executable, str(test.fake), mode, str(test.prompt_out),
                               json.dumps(list(events))], *a, **kw)

        events_out, history = [], []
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

    def test_sign_in_prompt_mid_turn_is_stopped_at_once(self):
        bs._agy_record_session(True, "test")
        events, history = self._run(mode="auth")
        self.assertLess(self.elapsed, 20)          # not the CLI's 60 s wait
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

    def test_quota_error_hands_off_without_history(self):
        bs._agy_record_session(True, "test")
        err = {"event": "result", "result": {"status": "ERROR", "response": "",
                                             "error": "You have exhausted your weekly quota.",
                                             "usage": {}}}
        events, history = self._run(events=(EV_INIT, err), claim_limit=True)
        self.assertIn("exhausted your weekly quota", self.limit.call_args.args[0])
        self.assertEqual(history, [])
        self.assertEqual(events[-1], ("done", ""))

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
