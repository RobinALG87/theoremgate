"""Regression tests for runner credential exposure and fail-closed group draining.

Every test here failed on ``c05aae6`` before the corresponding fix. The Linux tests
need a real ``/proc`` and run in the Linux CI matrix and container verification.
"""

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from theoremgate import process_tree, runner

linux_only = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="needs Linux /proc")


def test_runner_removes_verifier_token_from_its_own_environment(monkeypatch, tmp_path):
    seen = {}

    def fake_verify(profile, team, task, base_url, token):
        seen["token"] = token
        seen["env_has_token"] = "THEOREMGATE_TOKEN" in os.environ
        return {"checks": [{"status": "passed"}]}

    monkeypatch.setenv("THEOREMGATE_URL", "https://theoremgate.example.invalid")
    monkeypatch.setenv("THEOREMGATE_TOKEN", "synthetic-verifier-token-" + "x" * 20)
    monkeypatch.setattr(runner, "verify", fake_verify)
    if sys.platform.startswith("linux"):
        # Do not make the pytest process itself non-dumpable.
        monkeypatch.setattr(runner, "_protect_verifier_credential", _pop_only, raising=False)
    monkeypatch.setattr(
        sys,
        "argv",
        ["runner", "--profile", str(tmp_path / "p.json"), "--team", "alpha", "--task", "task-1"],
    )
    assert runner.main() == 0
    assert seen == {"token": "synthetic-verifier-token-" + "x" * 20, "env_has_token": False}


def _pop_only():
    return os.environ.pop("THEOREMGATE_TOKEN", None)


@linux_only
@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0,
    reason="root (CAP_SYS_PTRACE) bypasses PR_SET_DUMPABLE=0 by kernel design",
)
def test_check_process_cannot_read_verifier_token_from_runner(tmp_path):
    out = tmp_path / "child.txt"
    child = textwrap.dedent(
        f"""
        import os
        try:
            data = open(f"/proc/{{os.getppid()}}/environ", "rb").read()
            result = "LEAK" if b"synthetic-verifier-secret" in data else "no-token"
        except OSError as exc:
            result = "denied:" + type(exc).__name__
        open({str(out)!r}, "w").write(result)
        """
    )
    parent = textwrap.dedent(
        f"""
        import os, sys
        from pathlib import Path
        from theoremgate import runner
        from theoremgate.process_tree import run_contained
        os.environ["THEOREMGATE_TOKEN"] = "synthetic-verifier-secret"
        getattr(runner, "_protect_verifier_credential", lambda: None)()
        env = {{k: v for k, v in os.environ.items() if k != "THEOREMGATE_TOKEN"}}
        run_contained([sys.executable, "-c", {child!r}], cwd=Path("."), env=env, timeout=20)
        """
    )
    # The token starts in the runner's initial environment block, exactly as in CI.
    env = {**os.environ, "THEOREMGATE_TOKEN": "synthetic-verifier-secret"}
    subprocess.run([sys.executable, "-c", parent], check=True, env=env, timeout=60)
    result = out.read_text()
    assert result != "LEAK", result


@linux_only
def test_unreadable_proc_never_proves_group_drained(monkeypatch):
    victim = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True
    )
    real_read_text = Path.read_text

    def deny_stat(self, *args, **kwargs):
        if self.parts[:2] == ("/", "proc") and self.name == "stat":
            raise PermissionError(13, "denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", deny_stat)
    monkeypatch.setattr(process_tree, "_TREE_EXIT_WAIT_SECONDS", 0.5)
    try:
        assert process_tree._live_group_member_in_proc(victim.pid) is None
        started = time.monotonic()
        with pytest.raises(process_tree.ContainmentError):
            process_tree._wait_group_exit(victim.pid)
        assert time.monotonic() - started >= 0.4
        # Survivors are re-signalled while the outcome is unknown.
        assert victim.wait(timeout=5) == -9
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.wait(timeout=5)
