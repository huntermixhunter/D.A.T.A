"""End-to-end tests for the background-job engine (work that outlives a turn).

A CLI provider's child processes are tree-killed when its turn ends, so a long
install, build or scrape started from inside a turn used to vanish silently.
The bridge now owns such jobs. These tests exec the real engine source out of
bridge_server.py into a stub namespace (job files go to a temp directory), so
they exercise the shipping code path rather than a copy.

Standard-library unittest only:

    cd dashboard
    python -m unittest tests.test_background_jobs -v
"""
import collections
import io
import json
import os
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

DASH = Path(__file__).resolve().parent.parent
SRC = io.open(DASH / "bridge_server.py", encoding="utf-8").read()

_START = "# BACKGROUND JOBS: work that outlives the turn that started it"
_END = "def _handle_spawn_workspaces_marker(payload):"
_i, _j = SRC.find(_START), SRC.find(_END)
assert _i != -1 and _j > _i, "job engine block not found in bridge_server.py"
ENGINE = SRC[SRC.rfind("# \u2550", 0, _i):_j]
_k = SRC.find("def _background_job_pane_context")
_l = SRC.find("def _load_soul(", _k)
assert _k != -1 and _l > _k, "pane context helper not found in bridge_server.py"
PANE_CONTEXT = SRC[_k:_l]

IS_WIN = os.name == "nt"
ECHO = "Write-Output 'hello from the job'" if IS_WIN else "echo 'hello from the job'"
SLEEPER = "Start-Sleep -Seconds 120" if IS_WIN else "sleep 120"


class _Log:
    def info(self, m): pass
    def warning(self, m): pass
    def exception(self, m): pass
    def debug(self, m): pass


def _kill_proc_tree(proc):
    if proc is None:
        return
    try:
        if IS_WIN:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        else:
            proc.kill()
    except Exception:
        pass


class _LiveProc:
    def poll(self):
        return None


class EngineCase(unittest.TestCase):
    """Fresh engine namespace and temp job directory per test."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bgjobs_"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.events = []
        self.lock = threading.Lock()

        def push(event_type, payload):
            with self.lock:
                self.events.append({"type": event_type, "payload": payload})

        self.ns = {
            "PROJECT_DIR": self.tmp, "log": _Log(),
            "json": json, "os": os, "time": time, "threading": threading,
            "subprocess": subprocess, "Path": Path, "collections": collections,
            "_push_ui_event": push, "_kill_proc_tree": _kill_proc_tree,
            "_keep_awake": type("_NoAwake", (), {
                "acquire": staticmethod(lambda *a, **k: 0),
                "release": staticmethod(lambda *a, **k: None)}),
            "_active_cwd": lambda: str(DASH),
            "_active_cli_procs": {}, "_active_cli_procs_lock": threading.Lock(),
            "_history_state": threading.local(),
            "ACTIVE_PROVIDER": "claude-cli", "_ACTIVE_USER": "captain",
            "_dispatch_with_provider": lambda *a, **k: "(narration stub)",
        }
        exec(compile(ENGINE, "bridge_server.py:jobs", "exec"), self.ns)
        exec(compile(PANE_CONTEXT, "bridge_server.py:pane_context", "exec"), self.ns)
        self.started = []

    def tearDown(self):
        for job in list(self.ns["_bg_jobs"].values()):
            _kill_proc_tree(job.get("proc"))

    def start(self, **kw):
        job = self.ns["_bg_start"](**kw)
        self.started.append(job)
        return job

    def finished(self, job_id):
        with self.lock:
            return next((e["payload"] for e in self.events
                         if e["type"] == "job_finished" and e["payload"]["id"] == job_id), None)

    def wait_finished(self, job_id, timeout=45):
        deadline = time.time() + timeout
        while time.time() < deadline:
            p = self.finished(job_id)
            if p is not None:
                return p
            time.sleep(0.2)
        self.fail(f"job {job_id} never reported back")


class JobLifecycleTests(EngineCase):
    def test_success_reports_back_on_its_own(self):
        job = self.start(command=ECHO, label="echo test")
        self.assertEqual(job["status"], "running")
        self.assertTrue(any(e["type"] == "job_started" for e in self.events))
        p = self.wait_finished(job["id"])
        self.assertEqual(p["status"], "ok")
        self.assertEqual(p["exit_code"], 0)
        self.assertIn("hello from the job", p["stdout"])
        self.assertIsInstance(p["duration"], float)

    def test_failure_reports_failure_not_silence(self):
        job = self.start(command="exit 3", label="failing test")
        p = self.wait_finished(job["id"])
        self.assertEqual(p["status"], "failed")
        self.assertEqual(p["exit_code"], 3)

    def test_long_job_is_listed_and_cancellable(self):
        job = self.start(command=SLEEPER, label="long sleeper")
        time.sleep(1.0)
        self.assertEqual(job["status"], "running")
        self.assertIn(job["id"], self.ns["tool_check_background_jobs"]({}))
        detail = json.loads(self.ns["tool_check_background_jobs"]({"job_id": job["id"]}))
        self.assertIn("elapsed", detail)
        self.assertIn("Cancelled", self.ns["_bg_cancel"](job["id"]))
        self.assertEqual(self.wait_finished(job["id"], 25)["status"], "cancelled")

    def test_timeout_kills_and_reports(self):
        job = self.start(command=SLEEPER, label="timeout test", timeout=3)
        self.assertEqual(self.wait_finished(job["id"], 40)["status"], "timeout")

    def test_empty_command_is_rejected(self):
        with self.assertRaises(ValueError):
            self.ns["_bg_start"](command="   ", label="empty")

    def test_state_and_logs_live_under_the_install_directory(self):
        job = self.start(command=ECHO, label="where do files go")
        self.wait_finished(job["id"])
        self.assertTrue(str(self.ns["BG_JOBS_FILE"]).startswith(str(self.tmp)))
        self.assertTrue(str(job["stdout_path"]).startswith(str(self.tmp / "job_logs")))
        self.assertTrue(Path(job["stdout_path"]).exists())
        saved = json.loads(self.ns["BG_JOBS_FILE"].read_text(encoding="utf-8"))
        self.assertIn(job["id"], [j["id"] for j in saved])
        self.assertNotIn("proc", saved[0])

    def test_job_records_the_profile_that_started_it(self):
        job = self.start(command=ECHO, label="profile")
        self.assertEqual(job["profile"], "captain")
        self.wait_finished(job["id"])


class ReportDeliveryTests(EngineCase):
    def test_reports_survive_a_closed_tab_and_are_acked_once(self):
        j1 = self.start(command=ECHO, label="one")
        j2 = self.start(command="exit 1", label="two")
        self.wait_finished(j1["id"])
        self.wait_finished(j2["id"])
        pending = self.ns["_bg_pending_reports"]()
        ids = {r["id"] for r in pending}
        self.assertTrue({j1["id"], j2["id"]} <= ids)
        self.assertEqual({r["id"] for r in self.ns["_bg_pending_reports"]()}, ids,
                         "fetching must not consume reports")
        for r in pending:
            self.assertTrue(self.ns["_bg_ack"](r["id"]))
        self.assertEqual(self.ns["_bg_pending_reports"](), [])
        self.assertFalse(self.ns["_bg_ack"](j1["id"]), "ack is idempotent")
        self.assertFalse(self.ns["_bg_ack"]("job-does-not-exist"))

    def test_job_running_at_restart_is_marked_orphaned(self):
        job = self.start(command=SLEEPER, label="interrupted by restart")
        time.sleep(1.0)
        self.ns["_bg_save"]()
        self.ns["_bg_jobs"].clear()
        self.ns["_bg_load"]()
        restored = self.ns["_bg_jobs"].get(job["id"])
        self.assertIsNotNone(restored)
        self.assertEqual(restored["status"], "orphaned")
        self.assertIn(job["id"], {r["id"] for r in self.ns["_bg_pending_reports"]()})
        _kill_proc_tree(job["proc"])

    def test_new_job_after_reload_does_not_reuse_an_id(self):
        j1 = self.start(command=ECHO, label="first")
        self.wait_finished(j1["id"])
        self.ns["_bg_jobs"].clear()
        self.ns["_bg_load"]()
        existing = set(self.ns["_bg_jobs"])
        j2 = self.start(command=ECHO, label="second")
        self.assertNotIn(j2["id"], existing)
        self.wait_finished(j2["id"])


class OutputBoundTests(EngineCase):
    def test_tail_is_bounded_and_is_the_end_of_the_file(self):
        big = self.tmp / "job_logs" / "big.out.log"
        big.parent.mkdir(parents=True, exist_ok=True)
        with io.open(big, "w", encoding="utf-8") as fh:
            for n in range(200000):
                fh.write(f"line {n:08d} padding-padding-padding\n")
        self.assertGreater(big.stat().st_size, 5_000_000)
        tail = self.ns["_bg_tail"](big, 4000)
        self.assertLessEqual(len(tail), 4000)
        self.assertIn("line 00199999", tail)
        self.assertNotIn("line 00000000", tail)
        self.assertEqual(self.ns["_bg_tail"](big.parent / "nope.log"), "")

    def test_multibyte_tail_decodes(self):
        uni = self.tmp / "uni.log"
        io.open(uni, "w", encoding="utf-8").write("\u00e9" * 20000)
        ut = self.ns["_bg_tail"](uni, 100)
        self.assertTrue(ut)
        self.assertNotIn("\ufffd", ut[1:])

    def test_save_is_atomic_and_a_corrupt_registry_is_survived(self):
        self.ns["_bg_save"]()
        f = self.ns["BG_JOBS_FILE"]
        self.assertIsInstance(json.loads(f.read_text(encoding="utf-8")), list)
        self.assertFalse(f.with_suffix(".json.tmp").exists())
        f.write_text("{ this is not json", encoding="utf-8")
        self.ns["_bg_load"]()          # must not raise

    def test_prune_keeps_the_registry_bounded_and_deletes_old_logs(self):
        keep = self.ns["_BG_KEEP"]
        logdir = self.tmp / "job_logs"
        logdir.mkdir(parents=True, exist_ok=True)
        for n in range(keep + 5):
            out = logdir / f"job-1-{n}.out.log"
            out.write_text("x", encoding="utf-8")
            self.ns["_bg_jobs"][f"job-1-{n}"] = {
                "id": f"job-1-{n}", "status": "ok", "announced": True,
                "finished_at": float(n), "stdout_path": str(out), "stderr_path": ""}
        self.ns["_bg_prune"]()
        self.assertEqual(len(self.ns["_bg_jobs"]), keep)
        self.assertFalse((logdir / "job-1-0.out.log").exists())
        self.assertTrue((logdir / f"job-1-{keep + 4}.out.log").exists())

    def test_prune_never_evicts_an_undelivered_report(self):
        keep = self.ns["_BG_KEEP"]
        for n in range(keep + 5):
            self.ns["_bg_jobs"][f"job-2-{n}"] = {
                "id": f"job-2-{n}", "status": "ok", "announced": False,
                "finished_at": float(n), "stdout_path": "", "stderr_path": ""}
        self.ns["_bg_prune"]()
        self.assertEqual(len(self.ns["_bg_jobs"]), keep + 5)


class PaneRoutingTests(EngineCase):
    """Reports must land in the chat window that started the job."""

    PANE_ONE = r"c:\projects\app::s12345-ws1"
    PANE_TWO = r"c:\projects\app::s12345-ws2"

    def test_origin_inference(self):
        infer = self.ns["_infer_active_pane"]
        self.ns["_active_cli_procs"].update({self.PANE_ONE: _LiveProc(), self.PANE_TWO: _LiveProc()})
        self.assertEqual(infer(), "::unassigned")
        self.ns["_history_state"].key = self.PANE_TWO
        self.assertEqual(infer(), self.PANE_TWO, "a native tool uses its thread's exact pane")
        self.ns["_history_state"].key = ""
        self.assertEqual(infer(), "", "a bound main chat stays unscoped")
        del self.ns["_history_state"].key
        self.ns["_active_cli_procs"].pop(self.PANE_ONE)
        self.assertEqual(infer(), self.PANE_TWO, "one live pane supports legacy HTTP callers")

    def test_ambiguous_job_gets_a_unique_unassigned_key(self):
        self.ns["_active_cli_procs"].update({self.PANE_ONE: _LiveProc(), self.PANE_TWO: _LiveProc()})
        job = self.start(command=ECHO, label="unassigned")
        self.assertEqual(job["pane"], "::unassigned-" + job["id"])
        self.wait_finished(job["id"])

    def test_explicit_pane_wins_over_the_bound_one(self):
        self.ns["_history_state"].key = self.PANE_ONE
        result = self.ns["tool_start_background_job"](
            {"command": ECHO, "label": "explicit", "pane": self.PANE_TWO})
        job = next(j for j in self.ns["_bg_jobs"].values() if j["label"] == "explicit")
        self.assertEqual(job["pane"], self.PANE_TWO)
        self.assertIn(job["id"], result)
        self.wait_finished(job["id"])

    def test_prompt_context_names_the_exact_key_without_private_wording(self):
        self.ns["_history_state"].key = self.PANE_TWO
        ctx = self.ns["_background_job_pane_context"]()
        self.assertIn(json.dumps({"pane": self.PANE_TWO}), ctx)
        self.assertNotIn("\u2014", ctx)
        del self.ns["_history_state"].key
        self.assertEqual(self.ns["_background_job_pane_context"](), "")


class WiringTests(unittest.TestCase):
    """Everything a job needs must be reachable from the live bridge."""

    def test_tools_handlers_routes_and_startup_are_wired(self):
        for name in ("start_background_job", "check_background_jobs"):
            self.assertIn(f'"name": "{name}"', SRC)
            self.assertIn(f'"{name}":', SRC)
        for route in ('path == "/jobs/pending"', 'parts[2] == "cancel"',
                      'parts[2] == "ack"', 'parts[1] == "start"'):
            self.assertIn(route, SRC)
        self.assertIn("_bg_load()\n    _bg_sweep_logs()", SRC)
        self.assertIn("LONG-RUNNING WORK", SRC)
        self.assertIn("soul += _background_job_pane_context()", SRC)

    def test_dashboard_renders_and_acknowledges_reports(self):
        js = io.open(DASH / "app.js", encoding="utf-8").read()
        for needle in ("function _renderJobFinished", "function _postToPane",
                       "function _replayMissedJobReports", "function _fmtDuration",
                       "function _notifyDesktop", "evt.type === 'job_finished'",
                       "/jobs/pending", "/ack`"):
            self.assertIn(needle, js)

    def test_nothing_private_or_forbidden_leaked_into_the_engine(self):
        block = ENGINE + PANE_CONTEXT
        self.assertNotIn("\u2014", block)
        for word in ("mixma", "hunter", "lcars", "starfleet", "stardate", "picard"):
            self.assertNotIn(word, block.lower())


if __name__ == "__main__":
    unittest.main()
