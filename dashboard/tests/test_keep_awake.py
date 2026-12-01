"""keep_awake: the computer is held awake only while work runs."""
import os
import subprocess
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import keep_awake as ka  # noqa: E402


class KeepAwakeTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        ka._setter = lambda flags: self.calls.append(flags) or 1
        ka._holds.clear()
        ka._held = False
        os.environ.pop("KEEP_AWAKE_WHILE_WORKING", None)

    def tearDown(self):
        with ka._cond:
            ka._holds.clear()
            ka._cond.notify_all()
        self._wait_for(lambda: not ka._held)
        ka._setter = None

    def _wait_for(self, cond, secs=3.0):
        end = time.monotonic() + secs
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def test_hold_sets_display_flag_and_release_clears(self):
        tok = ka.acquire("chat turn")
        self.assertTrue(self._wait_for(lambda: ka.HOLD_FLAGS in self.calls))
        self.assertTrue(ka.HOLD_FLAGS & ka.ES_DISPLAY_REQUIRED)
        ka.release(tok)
        self.assertTrue(self._wait_for(lambda: self.calls[-1] == ka.RELEASE_FLAGS))

    def test_overlapping_work_keeps_hold_until_last_release(self):
        a = ka.acquire("turn")
        b = ka.acquire("job")
        self.assertTrue(self._wait_for(lambda: ka._held))
        ka.release(a)
        time.sleep(0.15)
        self.assertNotIn(ka.RELEASE_FLAGS, self.calls)
        ka.release(b)
        self.assertTrue(self._wait_for(lambda: self.calls[-1] == ka.RELEASE_FLAGS))
        self.assertEqual(self.calls.count(ka.HOLD_FLAGS), 1)

    def test_disabled_by_env(self):
        os.environ["KEEP_AWAKE_WHILE_WORKING"] = "0"
        try:
            self.assertEqual(ka.acquire("turn"), 0)
            ka.release(0)
        finally:
            os.environ.pop("KEEP_AWAKE_WHILE_WORKING", None)
        time.sleep(0.1)
        self.assertEqual(self.calls, [])

    def test_stale_hold_expires(self):
        ka._holds[999] = ("hung turn", time.monotonic() - ka.MAX_HOLD_SECS - 1)
        with ka._cond:
            ka._expire_locked(time.monotonic())
        self.assertNotIn(999, ka._holds)

    def test_mac_runs_one_caffeinate_tied_to_the_bridge(self):
        started = []

        class FakeProc:
            def __init__(self, args, **kw):
                self.args, self.code, self.terminated = args, None, False
                started.append(self)

            def poll(self):
                return self.code

            def terminate(self):
                self.terminated, self.code = True, -15

            def wait(self, timeout=None):
                return self.code

            def kill(self):
                self.code = -9

        with mock.patch.object(ka.subprocess, "Popen", FakeProc), \
                mock.patch.object(ka.os.path, "exists", return_value=True):
            self.assertEqual(ka._mac_set(True), 1)
            self.assertEqual(ka._mac_set(True), 1)      # already running: no second copy
            self.assertEqual(len(started), 1)
            self.assertEqual(started[0].args,
                             [ka._CAFFEINATE, "-i", "-w", str(os.getpid())])
            ka._mac_set(False)
        self.assertTrue(started[0].terminated)
        self.assertIsNone(ka._mac_proc)


@unittest.skipUnless(sys.platform == "darwin", "real caffeinate check runs on macOS only")
class MacCaffeinateTests(unittest.TestCase):
    def test_real_hold_registers_with_macos(self):
        ka._setter = None
        tok = ka.acquire("mac check")
        try:
            end = time.monotonic() + 5
            while time.monotonic() < end and not (ka._mac_proc and ka._mac_proc.poll() is None):
                time.sleep(0.05)
            proc = ka._mac_proc
            self.assertIsNotNone(proc, "caffeinate did not start")
            self.assertIsNone(proc.poll())
            time.sleep(0.5)
            out = subprocess.run(["pmset", "-g", "assertions"], capture_output=True,
                                 text=True, timeout=10).stdout
            self.assertIn(f"pid {proc.pid}(caffeinate)", out)
        finally:
            ka.release(tok)
        end = time.monotonic() + 5
        while time.monotonic() < end and proc.poll() is None:
            time.sleep(0.05)
        self.assertIsNotNone(proc.poll(), "caffeinate still running after release")


if __name__ == "__main__":
    unittest.main()
