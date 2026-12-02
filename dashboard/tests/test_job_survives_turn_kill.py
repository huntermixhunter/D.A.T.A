"""Proves the premise of the background-job feature on Windows.

The old failure: a long task started during a chat turn was a DESCENDANT of the
provider CLI subprocess. When the turn ended, the bridge ran
`taskkill /F /T /PID <cli pid>` (_kill_proc_tree), and /T takes the whole
descendant tree with it, so the work died silently.

The fix re-parents the work onto the bridge process, which is long-lived and is
not in the CLI's tree at all. This test shows both halves side by side under a
real taskkill /T:

  A. old style: grandchild of a stand-in "CLI" process  -> must DIE
  B. new style: child of this process (stand-in bridge) -> must SURVIVE

Standard-library unittest only (Windows only, skipped elsewhere):

    cd dashboard
    python -m unittest tests.test_job_survives_turn_kill -v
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
assert _i != -1 and _j > _i, "job engine block not found"
ENGINE = SRC[SRC.rfind("# ═", 0, _i):_j]


class _Log:
    def info(self, m): pass
    def warning(self, m): pass
    def exception(self, m): pass
    def debug(self, m): pass


def _kill_proc_tree(proc):
    """Same taskkill /F /T the bridge uses at the end of a turn."""
    if proc is None:
        return
    try:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    except Exception:
        pass


def _alive(pid):
    if pid is None:
        return False
    out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"],
                         capture_output=True, text=True).stdout
    return str(pid) in out


@unittest.skipUnless(os.name == "nt", "taskkill /T proof is Windows-specific")
class JobSurvivesTurnKill(unittest.TestCase):
    def test_bridge_owned_job_outlives_the_turn_but_a_cli_descendant_does_not(self):
        tmp = Path(tempfile.mkdtemp(prefix="bgkill_"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        ns = {
            "PROJECT_DIR": tmp, "log": _Log(),
            "json": json, "os": os, "time": time, "threading": threading,
            "subprocess": subprocess, "Path": Path, "collections": collections,
            "_push_ui_event": lambda t, p: None, "_kill_proc_tree": _kill_proc_tree,
            "_keep_awake": type("_NoAwake", (), {
                "acquire": staticmethod(lambda *a, **k: 0),
                "release": staticmethod(lambda *a, **k: None)}),
            "_active_cwd": lambda: str(DASH),
            "_active_cli_procs": {}, "_active_cli_procs_lock": threading.Lock(),
            "_history_state": threading.local(),
            "ACTIVE_PROVIDER": "claude-cli", "_ACTIVE_USER": "captain",
            "_dispatch_with_provider": lambda *a, **k: "",
        }
        exec(compile(ENGINE, "bridge_server.py:jobs", "exec"), ns)

        # A: the OLD way. A stand-in "CLI" that spawns a long-running grandchild,
        # exactly like backgrounding work inside a turn.
        cli = subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             "$p = Start-Process powershell -WindowStyle Hidden "
             "-ArgumentList '-NoProfile','-Command','Start-Sleep -Seconds 300' "
             "-PassThru; Write-Output $p.Id; Start-Sleep -Seconds 300"],
            stdout=subprocess.PIPE, text=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        grandchild_pid = int(cli.stdout.readline().strip())

        # B: the NEW way. Owned by THIS process, standing in for the bridge.
        job = ns["_bg_start"](command="Start-Sleep -Seconds 300", label="bridge-owned job")
        self.addCleanup(_kill_proc_tree, job["proc"])
        self.addCleanup(_kill_proc_tree, cli)
        self.addCleanup(lambda: subprocess.run(
            ["taskkill", "/F", "/PID", str(grandchild_pid)], capture_output=True))

        time.sleep(2)
        self.assertTrue(_alive(grandchild_pid), "old-style task should run before the kill")
        self.assertTrue(_alive(job["pid"]), "bridge-owned job should run before the kill")

        _kill_proc_tree(cli)           # the turn ends
        time.sleep(3)

        self.assertFalse(_alive(grandchild_pid), "old-style task dies with the turn (the original bug)")
        self.assertTrue(_alive(job["pid"]), "bridge-owned job survives the turn-end kill (the fix)")


if __name__ == "__main__":
    unittest.main()
