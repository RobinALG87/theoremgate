"""Process-tree containment for runner checks.

A check that starts a descendant process must not leave it running after the check
ends, whether the direct child timed out or exited normally. The descendant appends
to a heartbeat file outside the checkout; if the file keeps growing after the check
returned, a process survived.
"""

import sys
import time
from pathlib import Path

from theoremgate.runner import _run_check

# The grandchild stops by itself after a bounded lifetime so a failing run cannot
# leave a long-lived process behind on the test host.
GRANDCHILD = """
import sys, time
path = sys.argv[1]
deadline = time.monotonic() + 8
while time.monotonic() < deadline:
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(".")
    time.sleep(0.05)
"""

# The direct child starts the grandchild, waits until it has written once, and then
# either hangs past the timeout or exits normally.
CHILD = """
import os, subprocess, sys, time
heartbeat, mode, grandchild = sys.argv[1], sys.argv[2], sys.argv[3]
subprocess.Popen(
    [sys.executable, "-c", grandchild, heartbeat],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
deadline = time.monotonic() + 5
while not os.path.exists(heartbeat) and time.monotonic() < deadline:
    time.sleep(0.02)
if mode == "hang":
    time.sleep(30)
"""


def _survived(heartbeat: Path) -> bool:
    assert heartbeat.exists(), "the grandchild never started; the test would be vacuous"
    time.sleep(0.5)
    before = heartbeat.stat().st_size
    time.sleep(1.0)
    return heartbeat.stat().st_size != before


def _check(heartbeat: Path, mode: str, timeout: float) -> dict[str, object]:
    return {
        "id": "tree",
        "kind": "command",
        "timeout_seconds": timeout,
        "argv": [sys.executable, "-c", CHILD, str(heartbeat), mode, GRANDCHILD],
    }


def test_timeout_kills_the_whole_process_tree(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    heartbeat = tmp_path / "heartbeat.txt"
    started = time.monotonic()
    result = _run_check(checkout, _check(heartbeat, "hang", 3))
    assert result.status == "failed"
    assert result.details == "timeout"
    assert time.monotonic() - started < 15
    assert not _survived(heartbeat)


def test_descendants_do_not_outlive_a_completed_check(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    heartbeat = tmp_path / "heartbeat.txt"
    result = _run_check(checkout, _check(heartbeat, "exit", 30))
    assert result.status == "passed"
    assert not _survived(heartbeat)


def test_containment_failure_fails_closed(tmp_path, monkeypatch):
    from theoremgate import runner
    from theoremgate.process_tree import ContainmentError

    def refuse(*args, **kwargs):
        raise ContainmentError("synthetic")

    monkeypatch.setattr(runner, "run_contained", refuse)
    result = _run_check(tmp_path, _check(tmp_path / "unused.txt", "exit", 5))
    assert result.status == "failed"
    assert result.details == "process containment failed"
    assert result.exit_code is None


def test_missing_executable_is_reported_without_containment_leak(tmp_path):
    result = _run_check(
        tmp_path,
        {"id": "x", "kind": "command", "argv": [str(tmp_path / "does-not-exist.exe")]},
    )
    assert result.status == "failed"
    assert result.details == "executable unavailable"
