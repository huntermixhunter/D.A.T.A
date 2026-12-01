"""'continue' reopens a Claude Code session cut off at the usage limit (cli_resume.py)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import cli_resume as cr  # noqa: E402

SID = "323fc409-40d9-4480-9084-48eca57870a4"
PANE = r"c:\users\me\documents\project::pane1"
CWD = r"C:\Users\me\Documents\Project"
REPLY = "Editing the router now..."


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    cfg = tmp_path / "claude"
    (cfg / "projects" / "C--Users-me-Documents-Project").mkdir(parents=True)
    (cfg / "projects" / "C--Users-me-Documents-Project" / f"{SID}.jsonl").write_text("{}\n")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    cr.init(tmp_path / "state.json")
    return tmp_path


@pytest.mark.parametrize("msg", ["continue", "Continue.", "ok continue", "keep going", "go on",
                                 "yes, carry on", "the limit reset, continue", "try again",
                                 "pick up where you left off", "continue and also fix the header"])
def test_continue_shaped(msg):
    assert cr.is_continue(msg)


@pytest.mark.parametrize("msg", ["", "fix the header on index.html", "what did you continue with?",
                                 "can you finish the website", "continue " + "x" * 400])
def test_not_continue_shaped(msg):
    assert not cr.is_continue(msg)


def test_resumes_once_and_survives_restart(fresh):
    cr.remember(PANE, SID, CWD, REPLY + "  \n")
    cr.init(fresh / "state.json")                      # bridge restarted during the wait
    assert cr.take(PANE, "continue", CWD.lower(), REPLY) == SID
    assert cr.take(PANE, "continue", CWD, REPLY) is None  # used up


@pytest.mark.parametrize("message,cwd,reply,age,why", [
    ("fix the footer", CWD, REPLY, 0, "new request"),
    ("continue", r"C:\Users\me\Documents\Other", REPLY, 0, "other folder"),
    ("continue", CWD, "a later reply from another model", 0, "pane moved on"),
    ("continue", CWD, REPLY, cr.MAX_AGE_SECS + 1, "too old"),
])
def test_does_not_resume(message, cwd, reply, age, why):
    cr.remember(PANE, SID, CWD, REPLY, now=1000.0)
    assert cr.take(PANE, message, cwd, reply, now=1000.0 + age) is None, why
    assert cr.take(PANE, "continue", CWD, REPLY, now=1000.0) is None, "any turn uses it up"


def test_missing_session_file_or_bad_id():
    cr.remember(PANE, "11111111-2222-3333-4444-555555555555", CWD, REPLY)
    assert cr.take(PANE, "continue", CWD, REPLY) is None
    cr.remember(PANE, "../../etc", CWD, REPLY)        # never stored, never globbed
    assert cr.take(PANE, "continue", CWD, REPLY) is None
    assert cr.session_file("*") is None


def test_panes_are_separate():
    cr.remember(PANE, SID, CWD, REPLY)
    assert cr.take(PANE + "x", "continue", CWD, REPLY) is None
    assert cr.take(PANE, "continue", CWD, REPLY) == SID
