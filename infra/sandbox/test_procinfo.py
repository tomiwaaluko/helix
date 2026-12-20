"""Real-process liveness checks against the local OS only (no network, no Docker)."""

import os
import subprocess
import sys

import procinfo
import pytest


def test_current_process_is_present_with_a_stable_start_token():
    first = procinfo.probe_process(os.getpid())
    second = procinfo.probe_process(os.getpid())
    assert first.state == "present" and first.start
    assert first == second


def test_a_running_child_is_present_and_an_exited_one_is_missing():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        alive = procinfo.probe_process(child.pid)
        assert alive.state == "present" and alive.start
    finally:
        child.kill()
        child.wait(timeout=20)
    assert procinfo.probe_process(child.pid).state == "missing"


def test_two_different_processes_have_different_identities():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        mine = procinfo.probe_process(os.getpid())
        theirs = procinfo.probe_process(child.pid)
        assert mine.start != theirs.start or mine != theirs
        assert (os.getpid(), mine.start) != (child.pid, theirs.start)
    finally:
        child.kill()
        child.wait(timeout=20)


@pytest.mark.parametrize("pid", [0, -1, -999, True, "123", None, 1.5])
def test_invalid_pids_are_unknown_never_signalled(pid):
    assert procinfo.probe_process(pid) == procinfo.ProcState("unknown")  # type: ignore[arg-type]


def test_a_pid_that_cannot_exist_is_missing():
    assert procinfo.probe_process(2**22 + 12345).state in ("missing", "unknown")
