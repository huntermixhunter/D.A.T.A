"""Local-model hardening: compact soul, core tools, context window sizing, loop
guards and prompt-tools mode for the Ollama runner.

No network and no daemon: Ollama is replaced by a scripted fake, and the tool
dispatcher is stubbed. Standard-library unittest only (also runs under pytest):

    cd dashboard
    python -m unittest tests.test_local_model_hardening -v
"""
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

DASH = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DASH))
_spec = importlib.util.spec_from_file_location("bridge_server_localmodel", str(DASH / "bridge_server.py"))
bs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bs)

EM = chr(0x2014)
VALID = {"read_file", "web_search", "write_file", "run_command"}
SCHEMAS = {
    "read_file": {"properties": {"path": {"type": "string"}, "limit": {"type": "integer"}}},
    "web_search": {"properties": {"query": {"type": "string"}, "fresh": {"type": "boolean"}}},
}


def _calls(text):
    found, _ = bs._parse_tool_calls_lenient(text, VALID, SCHEMAS)
    return [(c["function"]["name"], c["function"]["arguments"]) for c in found]


def _clean(text):
    return bs._parse_tool_calls_lenient(text, VALID, SCHEMAS)[1]


class ToolCallParsing(unittest.TestCase):
    def test_canonical_json(self):
        self.assertEqual(
            _calls('<tool_call>\n{"name": "read_file", "arguments": {"path": "C:/a.txt"}}\n</tool_call>'),
            [("read_file", {"path": "C:/a.txt"})])

    def test_tag_style_inside_tool_call_is_the_shape_that_crashes_ollama(self):
        self.assertEqual(
            _calls('<tool_call>\n<function=read_file>\n<parameter=path>\nC:/t/n.txt\n'
                   '</parameter>\n</function>\n</tool_call>'),
            [("read_file", {"path": "C:/t/n.txt"})])

    def test_bare_function_tag_and_invoke_style(self):
        self.assertEqual(
            _calls('Reading.\n<function=read_file><parameter=path>C:/b.txt</parameter></function>'),
            [("read_file", {"path": "C:/b.txt"})])
        self.assertEqual(
            _calls('<function_calls>\n<invoke name="web_search">\n'
                   '<parameter name="query">gold price</parameter>\n</invoke>\n</function_calls>'),
            [("web_search", {"query": "gold price"})])

    def test_truncated_mid_tag_still_yields_the_call(self):
        self.assertEqual(_calls('<tool_call>\n<function=read_file>\n<parameter=path>C:/c.txt'),
                         [("read_file", {"path": "C:/c.txt"})])

    def test_fenced_json_and_unmarked_json(self):
        self.assertEqual(_calls('Sure.\n```json\n{"name": "web_search", "arguments": {"query": "x"}}\n```'),
                         [("web_search", {"query": "x"})])
        self.assertEqual(_calls('{"name": "read_file", "arguments": {"path": "q"}}'),
                         [("read_file", {"path": "q"})])

    def test_schema_driven_type_coercion(self):
        self.assertEqual(
            _calls('<tool_call><function=read_file><parameter=path>d</parameter>'
                   '<parameter=limit>100</parameter></function></tool_call>'),
            [("read_file", {"path": "d", "limit": 100})])
        self.assertEqual(
            _calls('<tool_call><function=web_search><parameter=query>oil</parameter>'
                   '<parameter=fresh>true</parameter></function></tool_call>'),
            [("web_search", {"query": "oil", "fresh": True})])

    def test_several_calls_and_unknown_tool_in_explicit_block(self):
        self.assertEqual(
            _calls('<tool_call>{"name":"read_file","arguments":{"path":"a"}}</tool_call>\n'
                   '<tool_call>{"name":"web_search","arguments":{"query":"b"}}</tool_call>'),
            [("read_file", {"path": "a"}), ("web_search", {"query": "b"})])
        self.assertEqual(_calls('<tool_call>{"name":"teleport","arguments":{}}</tool_call>'),
                         [("teleport", {})])

    def test_argument_aliases_and_missing_arguments(self):
        self.assertEqual(_calls('<tool_call>{"name":"read_file","parameters":{"path":"g"}}</tool_call>'),
                         [("read_file", {"path": "g"})])
        self.assertEqual(_calls('<tool_call>{"name":"read_file","arguments":"{\\"path\\":\\"h\\"}"}</tool_call>'),
                         [("read_file", {"path": "h"})])
        self.assertEqual(_calls('<tool_call>{"name":"read_file"}</tool_call>'), [("read_file", {})])

    def test_prose_is_left_alone_and_markup_never_leaks(self):
        prose = "Gold closed at 2,400 an ounce today, Captain."
        self.assertEqual(_calls(prose), [])
        self.assertEqual(_clean(prose), prose)
        self.assertEqual(
            _clean('Reading that now.\n<tool_call>\n<function=read_file>'
                   '<parameter=path>C:/e.txt</parameter></function>\n</tool_call>'),
            "Reading that now.")
        self.assertEqual(_clean("Done.\n</function_calls>\n<tool_call>"), "Done.")

    def test_unbalanced_double_close_parameter(self):
        text = ("<tool_call>\n<function=write_file>\n<parameter=path>\nC:/b.txt\n</parameter>\n"
                "</parameter>\n</function>\n</tool_call>")
        self.assertEqual(_calls(text), [("write_file", {"path": "C:/b.txt"})])
        self.assertEqual(_clean(text), "")

    def test_render_then_reparse_round_trip(self):
        rt = bs._render_tool_calls_as_text(
            [{"function": {"name": "read_file", "arguments": {"path": "C:/f.txt"}}}])
        self.assertEqual(_calls(rt), [("read_file", {"path": "C:/f.txt"})])

    def test_xml_parse_fault_detection(self):
        self.assertTrue(bs._is_xml_parse_fault("XML syntax error on line 5: element <function> closed by </parameter>"))
        self.assertFalse(bs._is_xml_parse_fault("model not found"))


class StreamGuard(unittest.TestCase):
    def test_guard_never_puts_markup_on_screen(self):
        g = bs._stream_guard_split
        self.assertEqual(g("Reading that now. <tool_call>"), ("Reading that now. ", "", True))
        self.assertEqual(g("All done, Captain."), ("All done, Captain.", "", False))
        self.assertEqual(g("thinking <too"), ("thinking ", "<too", False))
        self.assertEqual(g("5 < 7 is true"), ("5 < 7 is true", "", False))

    def test_flush_tail_survives_a_leading_newline(self):
        # The model opened with a newline; the cleaned reply was stripped.
        self.assertEqual(bs._flush_tail("Hello there. Done.", "\nHello there."), " Done.")
        self.assertEqual(bs._flush_tail("Hello", ""), "Hello")
        self.assertEqual(bs._flush_tail("", "x"), "")


class ContextWindow(unittest.TestCase):
    URL = "http://localhost:11434/api/chat"

    def _num_ctx(self, info, env=None):
        full = {"caps": ["completion", "tools"], "ctx": 0, "declared": 0}
        full.update(info)
        envs = {"DATA_OLLAMA_NUM_CTX": env} if env is not None else {}
        with mock.patch.dict(os.environ, envs, clear=False), \
                mock.patch.object(bs, "_ollama_show_info", return_value=full):
            if env is None:
                os.environ.pop("DATA_OLLAMA_NUM_CTX", None)
            return bs._ollama_num_ctx("m", self.URL)

    def test_comes_from_the_model_and_is_capped(self):
        self.assertEqual(self._num_ctx({"ctx": 32768}), (16384, "cap"))
        self.assertEqual(self._num_ctx({"ctx": 131072}), (16384, "cap"))
        self.assertEqual(self._num_ctx({"ctx": 8192}), (8192, "model"))
        self.assertEqual(self._num_ctx({"ctx": 4096}), (4096, "model"))

    def test_unreadable_window_defaults_to_8192(self):
        self.assertEqual(self._num_ctx({"ctx": 0}), (8192, "default"))

    def test_env_overrides_the_cap(self):
        self.assertEqual(self._num_ctx({"ctx": 131072}, env="32768"), (32768, "env cap"))
        self.assertEqual(self._num_ctx({"ctx": 8192}, env="32768"), (8192, "model"))   # never above the model
        self.assertEqual(self._num_ctx({"ctx": 0}, env="12000"), (12000, "env"))
        self.assertEqual(self._num_ctx({"ctx": 32768}, env="nonsense"), (16384, "cap"))
        self.assertEqual(self._num_ctx({"ctx": 32768}, env="100"), (16384, "cap"))     # below the floor

    def test_modelfile_num_ctx_is_respected(self):
        self.assertEqual(self._num_ctx({"ctx": 32768, "declared": 4096}), (4096, "modelfile"))

    def test_show_info_reads_the_context_length_and_modelfile_value(self):
        payload = {"capabilities": ["completion", "tools"],
                   "model_info": {"general.architecture": "qwen2", "qwen2.context_length": 32768},
                   "parameters": "temperature 0.7\nnum_ctx 4096\nstop <|im_end|>"}

        class _R(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        bs._OLLAMA_SHOW_CACHE.clear()
        with mock.patch("urllib.request.urlopen", return_value=_R(json.dumps(payload).encode())):
            info = bs._ollama_show_info("qwen-test", self.URL)
        bs._OLLAMA_SHOW_CACHE.clear()
        self.assertEqual(info, {"caps": ["completion", "tools"], "ctx": 32768, "declared": 4096})

    def test_failed_probe_is_unknown_and_not_cached(self):
        bs._OLLAMA_SHOW_CACHE.clear()
        with mock.patch("urllib.request.urlopen", side_effect=OSError("down")):
            info = bs._ollama_show_info("gone", self.URL)
        self.assertEqual(info, {"caps": [], "ctx": 0, "declared": 0})
        self.assertFalse(bs._OLLAMA_SHOW_CACHE)

    def test_prompt_tools_only_when_the_model_lacks_the_tools_capability(self):
        with mock.patch.object(bs, "_ollama_show_info", return_value={"caps": ["completion"], "ctx": 0, "declared": 0}):
            self.assertTrue(bs._ollama_uses_prompt_tools("m", self.URL))
        with mock.patch.object(bs, "_ollama_show_info", return_value={"caps": ["completion", "tools"], "ctx": 0, "declared": 0}):
            self.assertFalse(bs._ollama_uses_prompt_tools("m", self.URL))
        with mock.patch.object(bs, "_ollama_show_info", return_value={"caps": [], "ctx": 0, "declared": 0}):
            self.assertFalse(bs._ollama_uses_prompt_tools("m", self.URL))      # unknown is not "no tools"

    def test_budget_reserves_room_for_the_reply(self):
        self.assertEqual(bs._ollama_budget(8192), 8192 - 2048)
        self.assertEqual(bs._ollama_budget(16384), 16384 - 4096)
        self.assertEqual(bs._ollama_budget(2048), 2048 - 512)
        self.assertLessEqual(bs._ollama_max_tool_chars(8192), bs.OLLAMA_MAX_TOOL_CHARS)
        self.assertGreaterEqual(bs._ollama_max_tool_chars(2048), 1500)

    def test_prune_keeps_head_and_never_orphans_a_tool_result(self):
        msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"},
                {"role": "assistant", "content": "a" * 3000, "tool_calls": [{"function": {"name": "x"}}]},
                {"role": "tool", "content": "t" * 12000},
                {"role": "assistant", "content": "b"},
                {"role": "tool", "content": "short"}]
        out = bs._ollama_prune(msgs, 0, None, 4096)
        self.assertEqual(out[:2], msgs[:2])
        self.assertTrue(len(out) == 2 or out[2].get("role") != "tool")
        self.assertLessEqual(bs._ollama_est_tokens(out), bs._ollama_budget(4096))


class FitInstructions(unittest.TestCase):
    def setUp(self):
        self.tools = bs._tools_for_ollama(core_only=True)

    def test_core_tool_set_is_a_strict_subset(self):
        names = {t["function"]["name"] for t in self.tools}
        self.assertTrue(names)
        self.assertLessEqual(names, bs.OLLAMA_CORE_TOOLS)
        self.assertLess(len(names), len(bs._tools_for_ollama()))

    def test_a_roomy_window_gets_the_full_local_soul(self):
        with mock.patch.object(bs, "_local_model_status", return_value=""):
            soul, tools, level, trimmed = bs._ollama_fit_instructions(16384, self.tools)
        self.assertEqual((level, trimmed), (0, False))
        self.assertEqual(len(tools), len(self.tools))
        self.assertIn("Working rules for this local model", soul)

    def test_a_tiny_window_shrinks_the_soul_and_never_raises(self):
        with mock.patch.object(bs, "_local_model_status", return_value=""):
            soul, tools, level, trimmed = bs._ollama_fit_instructions(2048, self.tools)
        self.assertEqual(level, 2)
        self.assertIn("Working rules for this local model", soul)
        self.assertNotIn("Your Persistent Memory", soul)
        self.assertTrue(trimmed)
        self.assertLess(len(tools), len(self.tools))

    def test_prompt_is_trimmed_from_the_front_and_keeps_the_message(self):
        long = ("old line of history\n" * 2000) + "Captain: what is 2+2?"
        out = bs._ollama_fit_prompt(long, 1500, 8192)
        self.assertLess(len(out), len(long))
        self.assertTrue(out.endswith("Captain: what is 2+2?"))
        self.assertEqual(bs._ollama_fit_prompt("short", 1500, 8192), "short")


class LocalBriefingAndSoul(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.full = self.dir / "COMPUTER_MEMORY.md"
        self.full.write_text("### [Hard rule one]\nNever do X.\n\n### [Projects]\nBig table.\n", encoding="utf-8")
        p = mock.patch.object(bs, "COMPUTER_MEMORY_FILE", self.full)
        p.start()
        self.addCleanup(p.stop)

    def test_digest_when_there_is_no_local_briefing(self):
        text, src = bs._local_memory_text()
        self.assertEqual(src, "digest")
        self.assertIn("Never do X.", text)
        self.assertNotIn("Big table", text)

    def test_local_briefing_replaces_the_digest(self):
        (self.dir / "COMPUTER_MEMORY_LOCAL.md").write_text("# Briefing\nOnly what a small model needs.\n", encoding="utf-8")
        text, src = bs._local_memory_text()
        self.assertEqual(src, "local")
        self.assertTrue(text.startswith("# Briefing"))
        self.assertNotIn("Never do X.", text)

    def test_oversized_briefing_is_capped(self):
        (self.dir / "COMPUTER_MEMORY_LOCAL.md").write_text("x" * 500, encoding="utf-8")
        with mock.patch.object(bs, "_LOCAL_MEMORY_MAX_CHARS", 100):
            text, src = bs._local_memory_text()
        self.assertEqual(src, "local")
        self.assertTrue(text.endswith("[local briefing truncated]"))
        self.assertLess(len(text), 140)

    def test_recall_memory_compact_returns_matching_sections_only(self):
        self.assertIn("Big table.", bs.tool_recall_memory())
        self.assertIn("Never do X.", bs.tool_recall_memory())
        self.assertIn("short query", bs.tool_recall_memory("", compact=True))
        out = bs.tool_recall_memory("projects", compact=True)
        self.assertIn("Big table.", out)
        self.assertNotIn("Never do X.", out)
        self.assertIn("No memory section", bs.tool_recall_memory("zebra", compact=True))
        # Cloud models can pass a query too.
        self.assertNotIn("Never do X.", bs.tool_recall_memory("projects"))

    def test_status_line_names_the_limit(self):
        until = 1_795_994_400.0
        with mock.patch.object(bs._failover, "limited_until", lambda fam: until if fam == "claude" else None), \
                mock.patch.object(bs._failover, "snapshot",
                                  lambda: {"claude": {}, "codex": {"blocked_reason": "ChatGPT is signed out"}}), \
                mock.patch.object(bs, "_openrouter_key", lambda: ""):
            line = bs._local_model_status()
        self.assertTrue(line.startswith("Model status right now: Claude is at its usage limit until "))
        self.assertIn("ChatGPT: ChatGPT is signed out", line)
        self.assertIn("Gemini has no known limit", line)
        self.assertIn("Grok has no known limit", line)
        self.assertNotIn("OpenRouter", line)             # no key, so the family is not mentioned

    def test_local_soul_carries_briefing_status_and_rules_without_em_dashes(self):
        (self.dir / "COMPUTER_MEMORY_LOCAL.md").write_text("# Briefing\nSmall.\n", encoding="utf-8")
        with mock.patch.object(bs, "_local_model_status", return_value="Model status right now: test."), \
                mock.patch.object(bs, "HERMES_DIR", self.dir):          # no SOUL.md: built-in identity
            soul = bs._load_soul_local()
        self.assertIn("## Your Persistent Memory (local briefing)", soul)
        self.assertIn("Model status right now: test.", soul)
        self.assertIn("tool-call markup", soul)
        self.assertIn("do not fill in from memory", soul)
        self.assertNotIn(EM, soul)                    # the shared soul's em dashes become colons
        self.assertNotIn("hermes-abliterated", soul)

    def test_shipped_template_follows_its_own_rules(self):
        tpl = DASH.parent / "COMPUTER_MEMORY_LOCAL.md"
        if not tpl.is_file():
            self.skipTest("template not shipped in this tree")
        text = tpl.read_text(encoding="utf-8")
        self.assertNotIn(EM, text)
        self.assertLess(len(text), bs._LOCAL_MEMORY_MAX_CHARS)


class SeedLocalBriefing(unittest.TestCase):
    def test_copies_for_every_captain_and_never_overwrites(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            (root / "COMPUTER_MEMORY_LOCAL.md").write_text("template", encoding="utf-8")
            users = root / "users"
            (users / "ann").mkdir(parents=True)
            (users / "ann" / "COMPUTER_MEMORY_LOCAL.md").write_text("mine", encoding="utf-8")
            with mock.patch.object(bs, "PROJECT_DIR", root), mock.patch.object(bs, "USERS_DIR", users), \
                    mock.patch.object(bs, "_USERS", {"ann": {}, "bo": {}, "cy": {}}), \
                    mock.patch.object(bs, "_ACTIVE_USER", "bo"):
                seeded = bs._seed_local_briefing()
                again = bs._seed_local_briefing()
            self.assertEqual(seeded, ["bo", "cy"])                 # active first, ann already had one
            self.assertEqual(again, [])
            self.assertEqual((users / "ann" / "COMPUTER_MEMORY_LOCAL.md").read_text(encoding="utf-8"), "mine")
            self.assertEqual((users / "bo" / "COMPUTER_MEMORY_LOCAL.md").read_text(encoding="utf-8"), "template")

    def test_missing_template_is_a_quiet_no_op(self):
        with tempfile.TemporaryDirectory() as t:
            with mock.patch.object(bs, "PROJECT_DIR", Path(t)), mock.patch.object(bs, "USERS_DIR", Path(t) / "u"):
                self.assertEqual(bs._seed_local_briefing(), [])


class ReadFileLogTail(unittest.TestCase):
    def test_log_returns_its_newest_lines(self):
        with tempfile.TemporaryDirectory() as t:
            log = Path(t) / "bridge.log"
            log.write_text("".join(f"2026-10-03 line {i}\n" for i in range(5000)) + "2026-11-29 newest event\n",
                           encoding="utf-8")
            out = bs.tool_read_file(str(log))
            self.assertTrue(out.startswith("[Log file of "))
            self.assertTrue(out.rstrip().endswith("newest event"))
            self.assertNotIn("line 0\n", out)
            self.assertLess(len(out), bs._ollama_max_tool_chars(8192))      # survives the tool-result cap
            self.assertTrue(out.split("\n", 1)[1].startswith("2026-10-03 line "))
            small = Path(t) / "notes.txt"
            small.write_text("hello", encoding="utf-8")
            self.assertEqual(bs.tool_read_file(str(small)), "hello")


# ── The runner, against a scripted fake Ollama ──────────────────────────────

class _Resp:
    def __init__(self, events):
        self._lines = [(json.dumps(e) + "\n").encode("utf-8") for e in events]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def __iter__(self):
        return iter(self._lines)


def _done(text="", tool_calls=None, pin=40, pout=7):
    msg = {"content": text}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    return [{"message": msg, "done": False}, {"message": {}, "done": True, "done_reason": "stop",
                                              "prompt_eval_count": pin, "eval_count": pout}]


def _call(name, **args):
    return {"function": {"name": name, "arguments": args}}


class RunnerAgainstFakeOllama(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.executed = []
        self.sse = []
        self.script = []
        self.info = {"caps": ["completion", "tools"], "ctx": 0, "declared": 0}

        def fake_urlopen(req, timeout=None):
            self.requests.append(json.loads(req.data.decode("utf-8")))
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            return _Resp(step)

        def fake_exec(name, args):
            self.executed.append((name, args))
            return f"result of {name} {json.dumps(args, sort_keys=True)}"

        def send(kind, payload):
            self.sse.append((kind, payload))

        self.send = send
        patches = [
            mock.patch("urllib.request.urlopen", side_effect=fake_urlopen),
            mock.patch.object(bs, "_ollama_show_info", side_effect=lambda m, u: dict(self.info)),
            mock.patch.object(bs, "execute_tool", side_effect=fake_exec),
            mock.patch.object(bs, "_save_history", lambda *a, **k: None),
            mock.patch.object(bs, "_log_usage", lambda *a, **k: None),
            mock.patch.object(bs, "_build_history_prompt", lambda m, p="": m),
            mock.patch.object(bs, "_turn_read_only", lambda: False),
            mock.patch.object(bs, "_local_model_status", lambda: ""),
            mock.patch.object(bs, "_note_tool_use", lambda n: None),
            mock.patch.object(bs, "conversation_history", []),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        os.environ.pop("DATA_OLLAMA_NUM_CTX", None)
        self.prev = getattr(bs._provider_override, "id", None)
        bs._provider_override.id = "ollama"
        self.addCleanup(lambda: setattr(bs._provider_override, "id", self.prev))

    def _run(self, message="What is 2+2?"):
        bs.ask_ollama_stream(message, str(DASH), self.send)
        tokens = "".join(p for k, p in self.sse if k == "token")
        return tokens

    def test_native_mode_sends_num_ctx_core_tools_and_blocks_a_repeated_call(self):
        self.script = [
            _done(tool_calls=[_call("read_file", path="a.txt")]),
            _done(tool_calls=[_call("read_file", path="a.txt")]),        # identical: must not run again
            _done("It says four."),
        ]
        out = self._run()
        self.assertIn("It says four.", out)
        self.assertEqual(self.executed, [("read_file", {"path": "a.txt"})])
        first = self.requests[0]
        self.assertEqual(first["options"]["num_ctx"], 8192)             # unreadable window: conservative default
        self.assertEqual(first["options"]["num_predict"], bs._ollama_gen_reserve(8192))
        names = {t["function"]["name"] for t in first["tools"]}
        self.assertTrue(names and names <= bs.OLLAMA_CORE_TOOLS)
        self.assertNotIn("think", first)                               # model has no thinking capability
        tool_msgs = [m["content"] for m in self.requests[2]["messages"] if m["role"] == "tool"]
        self.assertTrue(any("DUPLICATE CALL BLOCKED" in c for c in tool_msgs))
        self.assertEqual(bs.conversation_history[-1]["content"], "It says four.")

    def test_model_window_and_env_cap_reach_the_request(self):
        self.info["ctx"] = 32768
        self.script = [_done("ok")]
        self._run()
        self.assertEqual(self.requests[0]["options"]["num_ctx"], 16384)
        self.requests.clear()
        self.script = [_done("ok")]
        with mock.patch.dict(os.environ, {"DATA_OLLAMA_NUM_CTX": "24576"}):
            self._run()
        self.assertEqual(self.requests[0]["options"]["num_ctx"], 24576)

    def test_thinking_is_switched_off_only_for_models_that_can_think(self):
        self.info["caps"] = ["completion", "tools", "thinking"]
        self.script = [_done("ok")]
        self._run()
        self.assertIs(self.requests[0]["think"], False)

    def test_prompt_tools_mode_for_a_model_without_tool_support(self):
        self.info["caps"] = ["completion"]
        markup = ('\n<tool_call>\n<function=read_file>\n<parameter=path>\nC:/x/log.txt\n'
                  '</parameter>\n</function>\n</tool_call>')
        self.script = [
            [{"message": {"content": "Let me look."}, "done": False},
             {"message": {"content": markup[:10]}, "done": False},
             {"message": {"content": markup[10:]}, "done": False},
             {"message": {}, "done": True, "done_reason": "stop", "prompt_eval_count": 30, "eval_count": 9}],
            _done("The log is empty."),
        ]
        out = self._run("Read the log")
        self.assertNotIn("tools", self.requests[0])                    # a tools key would be a 400
        self.assertNotIn("think", self.requests[0])
        system = self.requests[0]["messages"][0]["content"]
        self.assertIn("<tools>", system)
        self.assertIn('"name":"read_file"', system)
        self.assertEqual(self.executed, [("read_file", {"path": "C:/x/log.txt"})])
        self.assertNotIn("<tool_call", out)                            # markup never reaches the screen
        self.assertNotIn("<function", out)
        self.assertIn("Let me look.", out)
        self.assertIn("The log is empty.", out)
        replay = self.requests[1]["messages"]
        assistant = [m for m in replay if m["role"] == "assistant"][0]
        self.assertNotIn("tool_calls", assistant)                      # re-rendered as text instead
        self.assertIn("<tool_call>", assistant["content"])

    def test_xml_parse_fault_is_re_rolled_with_a_fresh_seed(self):
        err = urllib.error.HTTPError("u", 500, "err", {}, io.BytesIO(json.dumps(
            {"error": "XML syntax error on line 5: element <function> closed by </parameter>"}).encode()))
        self.script = [err, _done("Recovered.")]
        out = self._run()
        self.assertIn("Recovered.", out)
        self.assertNotIn("seed", self.requests[0]["options"])
        self.assertIn("seed", self.requests[1]["options"])
        self.assertNotIn("Work is incomplete", out)

    def test_a_400_about_tool_support_falls_back_to_prompt_mode(self):
        self.info["caps"] = []                                          # probe failed: guessed native
        err = urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(json.dumps(
            {"error": "registry.ollama.ai/library/gemma:2b does not support tools"}).encode()))
        self.script = [err, _done("Plain answer.")]
        out = self._run()
        self.assertIn("Plain answer.", out)
        self.assertIn("tools", self.requests[0])
        self.assertNotIn("tools", self.requests[1])
        self.assertIn("<tools>", self.requests[1]["messages"][0]["content"])

    def test_round_limit_is_answered_from_what_was_gathered_not_abandoned(self):
        self.script = [
            _done(tool_calls=[_call("read_file", path="a")]),
            _done(tool_calls=[_call("read_file", path="b")]),
            _done("Summary of a and b."),                               # the tool-free salvage request
        ]
        with mock.patch.object(bs, "OLLAMA_MAX_LOOPS", 2):
            out = self._run()
        self.assertIn("Summary of a and b.", out)
        self.assertNotIn("tools", self.requests[2])                    # salvage offers no tools
        self.assertEqual(len(self.executed), 2)

    def test_large_tool_result_is_capped_to_the_window(self):
        big = "z" * 50000
        self.script = [_done(tool_calls=[_call("read_file", path="big")]), _done("Done.")]
        with mock.patch.object(bs, "execute_tool", lambda n, a: big):
            self._run()
        content = [m["content"] for m in self.requests[1]["messages"] if m["role"] == "tool"][0]
        self.assertLess(len(content), bs._ollama_max_tool_chars(8192) + 400)
        self.assertIn("characters truncated to protect the 8192-token context window", content)

    def test_daemon_down_reports_instead_of_crashing(self):
        self.script = [urllib.error.URLError("refused")]
        out = self._run()
        self.assertIn("Is the daemon running?", out)
        self.assertEqual(bs.conversation_history, [])                  # a failed turn is not saved

    def test_read_only_turn_keeps_only_read_only_tools(self):
        self.script = [_done("Fine.")]
        with mock.patch.object(bs, "_turn_read_only", lambda: True):
            self._run()
        names = {t["function"]["name"] for t in self.requests[0]["tools"]}
        self.assertTrue(names <= bs._READ_ONLY_TOOLS)
        self.assertNotIn("terminal", names)

    def test_a_tiny_window_still_answers(self):
        self.info["ctx"] = 2048
        self.script = [_done("Four.")]
        out = self._run()
        self.assertIn("Four.", out)
        self.assertEqual(self.requests[0]["options"]["num_ctx"], 2048)
        self.assertTrue(any(k == "thinking" and "context window is small" in p for k, p in self.sse))


if __name__ == "__main__":
    unittest.main()
