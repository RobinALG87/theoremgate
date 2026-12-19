"""Onboarding interruption, rollback and concurrent-writer behavior."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from theoremgate.onboarding import OnboardingConflict, onboard_repository

URL = "https://theoremgate.test"
LOCK = Path(".theoremgate") / "onboarding.lock"


def _tree(root: Path) -> dict[str, bytes | None]:
    """Every file (with bytes) and directory (None) below ``root``."""
    return {
        path.relative_to(root).as_posix(): (path.read_bytes() if path.is_file() else None)
        for path in sorted(root.rglob("*"))
    }


def _existing_repo(root: Path) -> dict[str, bytes | None]:
    (root / "CLAUDE.md").write_bytes(b"# Project rules\r\nKeep CRLF bytes.\r\n")
    (root / "AGENTS.md").write_bytes(b"# Agents\n")
    (root / ".mcp.json").write_text('{"mcpServers": {"other": {"command": "x"}}}\n', "utf-8")
    return _tree(root)


def _fail_replace(monkeypatch, name: str, error: BaseException) -> list[str]:
    real_replace = os.replace
    hits: list[str] = []

    def replace(source, destination):
        if Path(destination).name == name and not hits:
            hits.append(name)
            raise error
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace)
    return hits


def test_interrupt_between_replacements_rolls_back_byte_for_byte(tmp_path, monkeypatch):
    before = _existing_repo(tmp_path)
    hits = _fail_replace(monkeypatch, "AGENTS.md", KeyboardInterrupt())

    with pytest.raises(KeyboardInterrupt):
        onboard_repository(tmp_path, URL, "alpha", "demo")

    assert hits == ["AGENTS.md"]
    assert _tree(tmp_path) == before


def test_handled_failure_removes_directories_it_created(tmp_path, monkeypatch):
    before = _existing_repo(tmp_path)
    _fail_replace(monkeypatch, "AGENTS.md", OSError("simulated write failure"))

    with pytest.raises(OnboardingConflict, match="rolled back"):
        onboard_repository(tmp_path, URL, "alpha", "demo")

    assert _tree(tmp_path) == before


def test_incomplete_rollback_names_files_and_restores_the_rest(tmp_path, monkeypatch):
    before = _existing_repo(tmp_path)
    real_replace = os.replace
    failures: list[str] = []

    def replace(source, destination):
        name = Path(destination).name
        if name == "AGENTS.md" and not failures:
            failures.append("write")
            raise OSError("simulated write failure")
        if name == ".mcp.json" and failures == ["write"]:
            failures.append("restore")
            raise OSError("simulated restore failure")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OnboardingConflict, match="rollback was incomplete") as raised:
        onboard_repository(tmp_path, URL, "alpha", "demo")

    assert failures == ["write", "restore"]
    assert ".mcp.json" in str(raised.value)
    after = _tree(tmp_path)
    assert after["CLAUDE.md"] == before["CLAUDE.md"]
    assert after["AGENTS.md"] == before["AGENTS.md"]
    assert after[".mcp.json"] != before[".mcp.json"]
    assert not (tmp_path / LOCK).exists()


def test_existing_lock_fails_closed_and_is_never_broken(tmp_path):
    before = _existing_repo(tmp_path)
    (tmp_path / LOCK).parent.mkdir()
    (tmp_path / LOCK).write_text('{"pid": 999999, "created": "2000-01-01T00:00:00Z"}', "utf-8")
    locked = _tree(tmp_path)

    with pytest.raises(OnboardingConflict, match=r"onboarding\.lock"):
        onboard_repository(tmp_path, URL, "alpha", "demo")

    assert _tree(tmp_path) == locked
    assert set(locked) - set(before) == {".theoremgate", ".theoremgate/onboarding.lock"}


def test_lock_is_released_after_success_and_failure(tmp_path, monkeypatch):
    _existing_repo(tmp_path)
    _fail_replace(monkeypatch, "AGENTS.md", OSError("simulated write failure"))
    with pytest.raises(OnboardingConflict):
        onboard_repository(tmp_path, URL, "alpha", "demo")
    assert not (tmp_path / LOCK).exists()

    monkeypatch.undo()
    result = onboard_repository(tmp_path, URL, "alpha", "demo")
    assert result["changed"] is True
    assert not (tmp_path / LOCK).exists()
    assert json.loads((tmp_path / ".theoremgate" / "project.json").read_text("utf-8"))


def test_dry_run_neither_takes_the_lock_nor_creates_directories(tmp_path):
    before = _existing_repo(tmp_path)
    onboard_repository(tmp_path, URL, "alpha", "demo", dry_run=True)
    assert _tree(tmp_path) == before


HOLDER = """
import sys, time
from pathlib import Path
from theoremgate.onboarding import onboarding_lock
root, ready, release = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
with onboarding_lock(root):
    ready.write_text("ready", encoding="utf-8")
    deadline = time.monotonic() + 30
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
"""


def test_second_process_is_refused_while_the_first_holds_the_lock(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    before = _existing_repo(repo)
    ready, release = tmp_path / "ready", tmp_path / "release"
    holder = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(repo), str(ready), str(release)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 20
        while not ready.exists():
            assert holder.poll() is None, holder.communicate()
            assert time.monotonic() < deadline
            time.sleep(0.02)

        with pytest.raises(OnboardingConflict, match="in progress"):
            onboard_repository(repo, URL, "alpha", "demo")
        assert {k: v for k, v in _tree(repo).items() if not k.startswith(".theoremgate")} == {
            k: v for k, v in before.items() if not k.startswith(".theoremgate")
        }
    finally:
        release.write_text("go", encoding="utf-8")
        holder.wait(timeout=30)
    assert holder.returncode == 0
    assert not (repo / LOCK).exists()

    assert onboard_repository(repo, URL, "alpha", "demo")["changed"] is True


def test_successful_onboarding_keeps_existing_crlf_bytes_as_prefix(tmp_path):
    original_claude = b"# Project rules\r\nKeep CRLF bytes.\r\n"
    original_agents = b"# Agents\r\n"
    (tmp_path / "CLAUDE.md").write_bytes(original_claude)
    (tmp_path / "AGENTS.md").write_bytes(original_agents)
    codex = tmp_path / ".codex" / "config.toml"
    codex.parent.mkdir()
    original_codex = b'[profile]\r\nmodel = "synthetic"\r\n'
    codex.write_bytes(original_codex)

    onboard_repository(tmp_path, URL, "alpha", "demo", clients=("claude", "codex"))

    assert (tmp_path / "CLAUDE.md").read_bytes().startswith(original_claude)
    assert (tmp_path / "AGENTS.md").read_bytes().startswith(original_agents)
    assert codex.read_bytes().startswith(original_codex)
