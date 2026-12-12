"""Tests for "where did we leave off" memory after a dashboard restart.

The bug: runners saved the Captain's message and the reply together, only
after the reply finished. A turn that was stopped, replaced by a newer turn,
or killed by a dashboard restart was never archived, and that turn is usually
the exact thing he was last working on. The resume digest also hid parallel
windows in the same folder, showed only the opening narration of each reply,
and let an earlier "what were we working on" exchange mask the real last task
in that pane.

The tests exec the real code blocks out of bridge_server.py into a stub
namespace (temp files only, never a real archive) and check:
  1. a normal turn archives the user message once and the reply once
  2. a stopped turn archives the message plus the partial reply, flagged
  3. a turn killed with the bridge is recovered on the next boot
  4. the digest skips old resume exchanges, shows sibling windows, flags
     interrupted and unanswered turns, and shows how a reply ended
  5. a reply to a resume question is tagged so the next digest skips it

Standard-library unittest only:

    cd dashboard
    python -m unittest tests.test_resume_memory -v
"""
import datetime
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import types
import time
import unittest
from pathlib import Path

DASH = Path(__file__).resolve().parent.parent
SRC = io.open(DASH / "bridge_server.py", encoding="utf-8").read()


def _block(start: str, end: str) -> str:
    i = SRC.find(start)
    j = SRC.find(end, i)
    assert i != -1, f"start marker not found: {start!r}"
    assert j != -1, f"end marker not found: {end!r}"
    return SRC[i:j]


ARCHIVE_SRC = _block("def _normalize_content_to_string", "def _bootstrap_conversation_archive")
RESUME_SRC = _block("_RESUME_PATTERNS = (", "def tool_session_resume()")


def fresh_ns(archive_path: Path) -> dict:
    ns = {
        "json": json, "os": os, "re": re, "datetime": datetime, "threading": threading,
        "time": time, "Path": Path, "log": logging.getLogger("test"),
        "_history_state": threading.local(), "_histories_by_path": {},
        "_archive_lock": threading.Lock(),
        "CONVERSATION_ARCHIVE_FILE": archive_path,
        "_safety": types.SimpleNamespace(no_archive=lambda: False),   # Safety, No chat archive: off
    }
    exec(compile(ARCHIVE_SRC, "bridge_server.py:archive", "exec"), ns)
    exec(compile(RESUME_SRC, "bridge_server.py:resume", "exec"), ns)
    return ns


def read_archive(p: Path) -> list:
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]


def bind(ns, key):
    ns["_history_state"].key = key
    ns["_history_state"].history = ns["_histories_by_path"].setdefault(key, [])


class _TmpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="resume_mem_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def archive(self, name="a") -> Path:
        d = self.tmp / name
        d.mkdir()
        return d / "conversation_archive.jsonl"


class TurnJournalTests(_TmpCase):
    def test_normal_turn_archives_user_once_and_reply_once(self):
        arch = self.archive()
        ns = fresh_ns(arch)
        bind(ns, r"c:\proj::s1-main")
        j = ns["_TurnJournal"]("build the thing")
        seen = []
        tap = j.tap(lambda e, t: seen.append((e, t)))
        tap("token", "Working on it. ")
        tap("token", "Done.")
        self.assertEqual(seen, [("token", "Working on it. "), ("token", "Done.")])
        self.assertTrue(ns["_inflight_file"]().exists())
        recs = read_archive(arch)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["role"], "user")
        self.assertEqual(recs[0].get("turn_state"), "started")
        h = ns["conversation_history"]
        h.append({"role": "user", "content": "build the thing"})
        h.append({"role": "assistant", "content": "Working on it. Done."})
        j.close()
        recs = read_archive(arch)
        self.assertEqual([r["role"] for r in recs], ["user", "assistant"])
        self.assertFalse(any(r.get("turn_state") == "interrupted" for r in recs))
        self.assertFalse(ns["_inflight_file"]().exists())
        self.assertEqual(len(ns["_histories_by_path"][r"c:\proj::s1-main"]), 2)

    def test_stopped_turn_archives_partial_reply_as_interrupted(self):
        arch = self.archive()
        ns = fresh_ns(arch)
        bind(ns, r"c:\proj::s1-main")
        j = ns["_TurnJournal"]("fill the signup form")
        j.tap(lambda e, t: None)("token", "Opening the form. Filled business name and address.")
        j.close()                      # the runner returned without saving a reply
        recs = read_archive(arch)
        self.assertEqual([r["role"] for r in recs], ["user", "assistant"])
        self.assertEqual(recs[-1].get("turn_state"), "interrupted")
        self.assertIn("Filled business name", recs[-1]["content"])

    def test_blank_message_is_not_journaled(self):
        arch = self.archive()
        ns = fresh_ns(arch)
        bind(ns, r"c:\proj::s1-main")
        j = ns["_TurnJournal"]("   ")
        self.assertFalse(j.active)
        j.close()
        self.assertEqual(read_archive(arch), [])
        self.assertFalse(ns["_inflight_file"]().exists())

    def test_killed_bridge_is_recovered_on_next_boot(self):
        arch = self.archive()
        ns = fresh_ns(arch)
        bind(ns, r"c:\proj::s1-ws2")
        j = ns["_TurnJournal"]("switch the domain")
        j.tap(lambda e, t: None)("token", "Editing the www DNS record.")
        j._checkpoint(force=True)
        # no close(): the process died here
        ns2 = fresh_ns(arch)           # the next boot
        ns2["_recover_interrupted_turns"]()
        recs = read_archive(arch)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[-1].get("turn_state"), "interrupted")
        self.assertIn("dashboard restarted", recs[-1]["content"])
        self.assertIn("www DNS record", recs[-1]["content"])
        self.assertEqual(recs[-1]["pane"], r"c:\proj::s1-ws2")
        self.assertFalse(ns2["_inflight_file"]().exists())
        ns2["_recover_interrupted_turns"]()
        self.assertEqual(len(read_archive(arch)), 2, "recovery must be idempotent")

    def test_recovery_survives_a_corrupt_checkpoint_file(self):
        arch = self.archive()
        ns = fresh_ns(arch)
        ns["_inflight_file"]().write_text("{ not json", encoding="utf-8")
        ns["_recover_interrupted_turns"]()          # must not raise
        self.assertEqual(read_archive(arch), [])
        self.assertFalse(ns["_inflight_file"]().exists())

    def test_tail_is_bounded(self):
        arch = self.archive()
        ns = fresh_ns(arch)
        bind(ns, r"c:\proj::s1-main")
        j = ns["_TurnJournal"]("long answer please")
        tap = j.tap(lambda e, t: None)
        for _ in range(20):
            tap("token", "x" * 500)
        self.assertLessEqual(len(j.tail), ns["_INFLIGHT_TAIL_CHARS"])
        j.close()

    def test_interrupted_text_is_honest(self):
        ns = fresh_ns(self.archive())
        with_partial = ns["_interrupted_reply_text"]("half an answer", "the turn was stopped")
        self.assertIn("Interrupted", with_partial)
        self.assertIn("half an answer", with_partial)
        empty = ns["_interrupted_reply_text"]("", "the dashboard restarted")
        self.assertIn("before a reply was produced", empty)
        self.assertNotIn("\u2014", with_partial + empty)


class ResumeDigestTests(_TmpCase):
    BASE = datetime.datetime(2026, 11, 18, 20, 0, tzinfo=datetime.timezone.utc)

    def rec(self, minute, pane, role, content, **extra):
        r = {"pane": pane, "role": role,
             "ts": (self.BASE + datetime.timedelta(minutes=minute)).isoformat(),
             "content": content}
        r.update(extra)
        return r

    def build_archive(self) -> Path:
        long_reply = ("Reading the runbook first. " + "filler " * 80 +
                      "Step 16 is half done: promo_code.py written, tests not yet run. "
                      '<<ask_options>>{"question":"Run the tests now?",'
                      '"options":["Yes (recommended)","Later"]}<</ask_options>>')
        rows = [
            self.rec(0, r"C:\Work\Alpha::s1-main", "user", "Step 16: promo codes (recommended)"),
            self.rec(1, r"C:\Work\Alpha::s1-main", "assistant", long_reply),
            self.rec(2, r"C:\Work\Alpha::s1-ws3", "user", "gate the forum behind login"),
            self.rec(3, r"C:\Work\Alpha::s1-ws3", "assistant", "Forum gating shipped.", turn_state=None),
            self.rec(4, r"C:\Work\Beta::s1-main", "user", "add the settings nav page"),
            self.rec(5, r"C:\Work\Beta::s1-main", "assistant", "The page refuses iframes; using a webview.",
                     turn_state="interrupted"),
            self.rec(6, r"C:\Work\Beta::s1-main", "user", "what were we working on"),
            self.rec(7, r"C:\Work\Beta::s1-main", "assistant", "Here is where each pane left off...",
                     kind="resume_digest"),
            self.rec(8, r"C:\Work\Gamma::s1-main", "user", "update the newsletter wording"),
            self.rec(9, r"C:\Work\Beta::s2-main", "user", "where did we leave off?"),
        ]
        arch = self.archive("digest")
        arch.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        return arch

    def test_digest(self):
        ns = fresh_ns(self.build_archive())
        d = ns["_pane_resume_digest"](exclude_user_text="where did we leave off?")
        self.assertNotIn("where did we leave off?", d)
        self.assertNotIn("Here is where each pane left off", d)
        self.assertNotIn('"what were we working on"', d)
        self.assertIn("add the settings nav page", d)
        self.assertIn("INTERRUPTED", d)
        self.assertIn("update the newsletter wording", d)
        self.assertIn("NO reply recorded", d)
        self.assertIn("gate the forum behind login", d)       # sibling window, same folder
        self.assertIn("Step 16: promo codes", d)
        self.assertIn("tests not yet run", d)                 # how the reply ended
        self.assertIn('asked the Captain: "Run the tests now?"', d)
        self.assertNotIn("<<ask_options>>", d)
        first_row = [l for l in d.splitlines() if l.startswith("  \u2022")][0]
        self.assertIn("gamma", first_row.lower(), "most recent folder comes first")

    def test_digest_text_has_no_em_dash_in_what_we_wrote(self):
        ns = fresh_ns(self.build_archive())
        d = ns["_pane_resume_digest"]()
        self.assertNotIn("\u2014", d)

    def test_resume_reply_is_tagged_and_flag_clears(self):
        arch = self.build_archive()
        ns = fresh_ns(arch)
        bind(ns, r"c:\work\beta::s3-main")
        msg = "what were we working on last time?"
        j = ns["_TurnJournal"](msg)
        self.assertTrue(ns["resume_digest_hint"](msg))
        ns["conversation_history"].append({"role": "user", "content": msg})
        ns["conversation_history"].append({"role": "assistant", "content": "Summary of panes."})
        j.close()
        recs = read_archive(arch)
        self.assertEqual(recs[-1].get("kind"), "resume_digest")
        self.assertEqual(sum(1 for r in recs if r["content"] == msg), 1)
        bind(ns, r"c:\work\beta::s3-main")
        j = ns["_TurnJournal"]("next normal task")
        ns["conversation_history"].append({"role": "user", "content": "next normal task"})
        ns["conversation_history"].append({"role": "assistant", "content": "ok"})
        j.close()
        self.assertIsNone(read_archive(arch)[-1].get("kind"))


class WiringTests(unittest.TestCase):
    """The journal only helps if the live turn runner actually uses it, and the
    boot sweep must stay out of import-time (a test or tool importing the
    module must never touch a live checkpoint file)."""

    def test_failover_runner_creates_and_closes_a_journal(self):
        i = SRC.find("def _run_turn_with_failover(")
        j = SRC.find("\ndef dispatch(", i)
        body = SRC[i:j]
        self.assertIn("journal = _TurnJournal(message)", body)
        self.assertIn("journal.tap(", body)
        self.assertIn("journal.close()", body)

    def test_boot_sweep_runs_only_in_the_real_bridge_process(self):
        main = SRC.rfind('\nif __name__ == "__main__":')
        self.assertNotEqual(main, -1)
        self.assertIn("\n    _recover_interrupted_turns()", SRC[main:])
        self.assertNotIn("\n_recover_interrupted_turns()", SRC)    # never at import


if __name__ == "__main__":
    unittest.main()
