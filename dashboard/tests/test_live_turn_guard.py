"""A new message must not silently kill a reply that is still producing output.

_live_turn_on_pane and _PaneLife are loaded from the real bridge source into a
small namespace (importing bridge_server starts too much)."""
import ast
import os
import threading
import time
import unittest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bridge_server.py")


def _load():
    tree = ast.parse(open(SRC, encoding="utf-8").read())
    want = {"_live_turn_on_pane", "_PaneLife"}
    nodes = [n for n in tree.body
             if (isinstance(n, (ast.FunctionDef, ast.ClassDef)) and n.name in want)
             or (isinstance(n, ast.Assign)
                 and any(getattr(t, "id", "") == "_LIVE_TURN_QUIET_SECS" for t in n.targets))]
    ns = {"time": time, "threading": threading, "_pane_activity": {},
          "_active_cli_procs": {}, "_active_cli_procs_lock": threading.Lock(),
          "_history_state": threading.local()}
    exec(compile(ast.Module(body=nodes, type_ignores=[]), SRC, "exec"), ns)
    return ns


class _Proc:
    def __init__(self, code=None):
        self.code = code

    def poll(self):
        return self.code


class LiveTurnGuardTests(unittest.TestCase):
    def setUp(self):
        self.ns = _load()
        self.check = self.ns["_live_turn_on_pane"]

    def test_recent_output_on_live_proc_is_busy(self):
        self.ns["_pane_activity"]["k"] = ("t1", time.time() - 5)
        self.ns["_active_cli_procs"]["k"] = _Proc()
        live = self.check("k")
        self.assertIsNotNone(live)
        self.assertGreaterEqual(live["quiet_secs"], 4)

    def test_quiet_past_limit_is_replaceable(self):
        limit = self.ns["_LIVE_TURN_QUIET_SECS"]
        self.ns["_pane_activity"]["k"] = ("t1", time.time() - limit - 30)
        self.ns["_active_cli_procs"]["k"] = _Proc()
        self.assertIsNone(self.check("k"))

    def test_exited_proc_or_no_turn_is_not_busy(self):
        self.ns["_pane_activity"]["k"] = ("t1", time.time())
        self.ns["_active_cli_procs"]["k"] = _Proc(code=0)
        self.assertIsNone(self.check("k"))
        self.assertIsNone(self.check("other"))
        self.ns["_active_cli_procs"]["k2"] = _Proc()
        self.assertIsNone(self.check("k2"))   # proc alive but its turn already closed

    def test_replaced_turn_cannot_overwrite_or_clear_the_new_one(self):
        self.ns["_history_state"].key = "k"
        seen = []
        old = self.ns["_PaneLife"]()
        old_sse = old.tap(lambda t, x: seen.append(x))
        new = self.ns["_PaneLife"]()
        new_id = self.ns["_pane_activity"]["k"][0]
        old_sse("token", "late")            # the replaced turn's late output
        self.assertEqual(seen, ["late"])    # still delivered
        self.assertEqual(self.ns["_pane_activity"]["k"][0], new_id)
        old.close()
        self.assertIn("k", self.ns["_pane_activity"])
        new.close()
        self.assertNotIn("k", self.ns["_pane_activity"])
        old_sse("token", "after close")
        self.assertNotIn("k", self.ns["_pane_activity"])


if __name__ == "__main__":
    unittest.main()
