import json
import subprocess
import sys
from pathlib import Path

import pytest

from theoremgate.runner import _run_check, _trx_stats, verify


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


def repo(tmp_path: Path, body: str = "def test_ok():\n    assert True\n") -> Path:
    git_root = tmp_path / "repo"
    git_root.mkdir()
    (git_root / "test_sample.py").write_text(body, encoding="utf-8")
    (git_root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8")
    git(git_root, "init", "-q")
    git(git_root, "config", "user.email", "test@example.invalid")
    git(git_root, "config", "user.name", "Test")
    git(git_root, "add", ".")
    git(git_root, "commit", "-qm", "fixture")
    return git_root


def test_real_pytest_passes_and_counts(tmp_path):
    result = _run_check(
        repo(tmp_path),
        {"id": "pytest", "kind": "pytest", "argv": [sys.executable, "-m", "pytest"]},
    )
    assert result.status == "passed"
    assert result.tests == 1
    assert result.failures == 0
    assert result.errors == 0
    assert result.skipped == 0


@pytest.mark.parametrize(
    "body,expected", [("def test_bad():\n    assert False\n", "failed"), ("", "failed")]
)
def test_real_pytest_failure_and_zero_tests(tmp_path, body, expected):
    result = _run_check(
        repo(tmp_path, body),
        {"id": "pytest", "kind": "pytest", "argv": [sys.executable, "-m", "pytest"]},
    )
    assert result.status == expected


def test_command_kind_can_run_non_test_control(tmp_path):
    result = _run_check(
        repo(tmp_path),
        {"id": "pytest", "kind": "command", "argv": [sys.executable, "-c", "print(1)"]},
    )
    assert result.status == "passed"
    assert result.tests is None


def test_child_preserves_windows_runtime_environment_without_credentials(tmp_path, monkeypatch):
    import os

    expected_root = os.environ.get("SYSTEMROOT", "synthetic-system-root")
    monkeypatch.setenv("SYSTEMROOT", expected_root)
    monkeypatch.setenv("THEOREMGATE_TOKEN", "test-secret-must-not-reach-child")
    result = _run_check(
        tmp_path,
        {
            "id": "runtime-environment",
            "kind": "command",
            "argv": [
                sys.executable,
                "-c",
                "import os, sys; assert os.environ.get('SYSTEMROOT') == sys.argv[1]; "
                "assert 'THEOREMGATE_TOKEN' not in os.environ",
                expected_root,
            ],
        },
    )
    assert result.status == "passed"


def test_trx_namespace_counts_and_failure(tmp_path):
    report = tmp_path / "results.trx"
    report.write_text(
        '<TestRun xmlns="http://microsoft.com/schemas/VisualStudio/TeamTest/2010">'
        '<ResultSummary><Counters total="3" executed="3" passed="2" failed="1" error="0" notExecuted="0"/></ResultSummary>'
        "</TestRun>",
        encoding="utf-8",
    )
    stats = _trx_stats(report)
    assert stats == (3, 1, 0, 0, "tests=3, executed=3, passed=2, failures=1, skipped=0")


@pytest.mark.parametrize(
    "attrs",
    [
        'tests="2" failures="1" errors="0" skipped="0"',
        'tests="2" failures="0" errors="0" skipped="1"',
    ],
)
def test_adversarial_junit_is_not_green(tmp_path, attrs):
    xml = tmp_path / "results.xml"
    xml.write_text(f"<testsuite {attrs}></testsuite>", encoding="utf-8")
    from theoremgate.runner import _pytest_stats

    stats = _pytest_stats(xml)
    assert stats is not None
    assert stats[1] or stats[3]


@pytest.mark.parametrize(
    "parser_name,xml",
    [
        (
            "_pytest_stats",
            '<!DOCTYPE testsuite [<!ENTITY payload "1">]>'
            '<testsuite tests="&payload;" failures="0" errors="0" skipped="0"></testsuite>',
        ),
        (
            "_trx_stats",
            '<!DOCTYPE TestRun [<!ENTITY total "3">]>'
            '<TestRun><ResultSummary><Counters total="&total;" executed="3" '
            'passed="3" failed="0" error="0" notExecuted="0"/>'
            "</ResultSummary></TestRun>",
        ),
    ],
)
def test_xml_entity_declarations_are_rejected(tmp_path, parser_name, xml):
    import theoremgate.runner as runner

    report = tmp_path / "entity-report.xml"
    report.write_text(xml, encoding="utf-8")
    assert getattr(runner, parser_name)(report) is None


def test_verify_rejects_dirty_checkout(tmp_path):
    root = repo(tmp_path)
    (root / "dirty.txt").write_text("x", encoding="utf-8")
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            {
                "repository": "demo",
                "root": str(root),
                "checks": [
                    {
                        "id": "pytest",
                        "kind": "pytest",
                        "argv": [sys.executable, "-m", "pytest"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    class Response:
        def json(self):
            return {
                "repository": "demo",
                "revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=root, text=True
                ).strip(),
                "required_checks": ["pytest"],
                "version": 1,
            }

        def raise_for_status(self):
            pass

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, path):
            return Response()

        def post(self, path, json):
            return Response()

    import theoremgate.runner as runner

    original = runner.httpx.Client
    runner.httpx.Client = Client
    try:
        with pytest.raises(RuntimeError, match="dirty"):
            verify(profile, "alpha", "task", "http://example.invalid", "verifier")
    finally:
        runner.httpx.Client = original


def commit(root: Path, message: str, filename: str = "extra.py", body: str = "x = 1\n") -> str:
    (root / filename).write_text(body, encoding="utf-8")
    git(root, "add", ".")
    subprocess.run(["git", "commit", "-qm", message], cwd=root, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()


def _verify_with_fake_client(root: Path, revision: str, claimed_by_kind, tmp_path):
    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps(
            {
                "repository": "demo",
                "root": str(root),
                "checks": [
                    {
                        "id": "pytest",
                        "kind": "pytest",
                        "argv": [sys.executable, "-m", "pytest"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    posted = {}

    class Response:
        def __init__(self, payload=None):
            self._payload = payload

        def json(self):
            return self._payload or {
                "repository": "demo",
                "revision": revision,
                "required_checks": ["pytest"],
                "test_checks": ["pytest"],
                "claimed_by_kind": claimed_by_kind,
                "version": 1,
            }

        def raise_for_status(self):
            pass

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, path):
            return Response()

        def post(self, path, json):
            posted.update(json)
            return Response({})

    import theoremgate.runner as runner

    original = runner.httpx.Client
    runner.httpx.Client = Client
    try:
        verify(profile, "alpha", "task", "http://example.invalid", "verifier")
    finally:
        runner.httpx.Client = original
    return posted


def test_verify_blocks_agent_commit_missing_assisted_by_trailer(tmp_path):
    root = repo(tmp_path)
    revision = commit(root, "Add export handling")  # no trailer at all
    posted = _verify_with_fake_client(root, revision, "agent", tmp_path)
    assert posted["checks"][0]["status"] == "failed"
    assert "Assisted-by" in posted["checks"][0]["details"]


def test_verify_blocks_agent_commit_with_signed_off_by(tmp_path):
    root = repo(tmp_path)
    revision = commit(
        root,
        "Add export handling\n\nAssisted-by: claude-code:claude-fable-5-1\nSigned-off-by: agent <agent@example.invalid>",
    )
    posted = _verify_with_fake_client(root, revision, "agent", tmp_path)
    assert posted["checks"][0]["status"] == "failed"
    assert "Signed-off-by" in posted["checks"][0]["details"]


def test_verify_passes_agent_commit_with_assisted_by_trailer_and_real_tests(tmp_path):
    root = repo(tmp_path)
    revision = commit(
        root,
        "Add export handling\n\nAssisted-by: claude-code:claude-fable-5-1",
    )
    posted = _verify_with_fake_client(root, revision, "agent", tmp_path)
    assert posted["checks"][0]["status"] == "passed"


def test_verify_does_not_inspect_trailers_for_human_claimed_commits(tmp_path):
    root = repo(tmp_path)
    revision = commit(root, "Add export handling")  # no trailer, and that's fine
    posted = _verify_with_fake_client(root, revision, "human", tmp_path)
    assert posted["checks"][0]["status"] == "passed"
