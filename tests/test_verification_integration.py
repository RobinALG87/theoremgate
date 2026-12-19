import hashlib
import json
import os
import shutil
import subprocess
import sys

import httpx
import pytest

# Reuse the live HTTP fixture; subprocesses interact with the actual service.
from test_integration import TOKEN

from theoremgate.runner import _pytest_stats, _run_check, _trx_stats, verify


def git(root, *args):
    return subprocess.check_output(
        ["git", *args], cwd=root, text=True, stderr=subprocess.DEVNULL
    ).strip()


def make_repo(root, body):
    root.mkdir()
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\nbin/\nobj/\n", encoding="utf-8")
    (root / "test_regression.py").write_text(body, encoding="utf-8")
    git(root, "init", "-q")
    git(root, "config", "user.email", "fixture@example.invalid")
    git(root, "config", "user.name", "TheoremGate test")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Synthetic baseline")
    return git(root, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "body,state",
    [
        (
            "import os\ndef test_regression():\n    assert 'THEOREMGATE_TOKEN' not in os.environ\n",
            "ready_for_review",
        ),
        ("def test_regression():\n    assert False\n", "blocked"),
        ("# No tests discovered\n", "blocked"),
        (
            "from pathlib import Path\ndef test_regression():\n    Path('mutation.txt').write_text('changed')\n",
            "blocked",
        ),
    ],
)
def test_actual_runner_posts_revision_bound_results(
    tmp_path, integration_settings, live_server, monkeypatch, body, state
):
    verifier_token = "synthetic-independent-verifier-token-1"
    # The live app references this server-owned settings object, not request input.
    integration_settings.tokens.append(
        {
            "actor": "ci",
            "role": "verifier",
            "teams": ["alpha"],
            "token_sha256": hashlib.sha256(verifier_token.encode()).hexdigest(),
        }
    )
    root = tmp_path / "source"
    revision = make_repo(root, body)
    profile = tmp_path / "reviewed-profile.json"
    profile.write_text(
        json.dumps(
            {
                "repository": "demo",
                "root": "source",
                "checks": [
                    {
                        "id": "pytest",
                        "kind": "pytest",
                        "argv": [sys.executable, "-m", "pytest"],
                        "timeout_seconds": 30,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with httpx.Client(base_url=live_server, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        task = client.post(
            "/v1/teams/alpha/tasks",
            json={
                "title": "Runner test",
                "repository": "demo",
                "base_revision": revision,
            },
        ).json()
        path = "/v1/teams/alpha/tasks/" + task["id"]
        lease = client.post(path + "/claim", json={"expected_version": 1}).json()
        response = client.post(
            path + "/submit",
            json={
                "expected_version": lease["version"],
                "lease_token": lease["lease_token"],
                "revision": revision,
                "summary": "Synthetic test revision",
            },
        )
        assert response.status_code == 200
        monkeypatch.setenv("THEOREMGATE_TOKEN", "must-not-reach-test-process")
        verify(profile, "alpha", task["id"], live_server, verifier_token)
        final = client.get(path).json()
        assert final["state"] == state
        assert final["revision"] == revision
        assert final["events"][-1]["actor"] == "ci"
        assert not final["release_authorized"]


def test_malformed_junit_counters_rejected(tmp_path):
    report = tmp_path / "junit.xml"
    report.write_text('<testsuite tests="1" failures="banana" errors="0" skipped="0"/>')
    assert _pytest_stats(report) is None


def test_inconclusive_trx_does_not_pass(tmp_path):
    report = tmp_path / "result.trx"
    report.write_text(
        '<TestRun><ResultSummary><Counters total="1" executed="1" passed="0" failed="0" error="0" notExecuted="0" inconclusive="1"/></ResultSummary></TestRun>'
    )
    stats = _trx_stats(report)
    assert stats is None or stats[1] > 0 or stats[2] > 0 or stats[3] > 0


def test_live_dotnet_adapter(tmp_path, monkeypatch):
    dotnet = shutil.which("dotnet")
    if not dotnet:
        if os.environ.get("THEOREMGATE_REQUIRE_DOTNET"):
            pytest.fail("CI requires the .NET SDK; skipping would hide missing coverage")
        pytest.skip(".NET SDK unavailable locally; required in GitHub CI")
    root = tmp_path / "dotnet-sample"
    root.mkdir()
    (root / "global.json").write_text(
        '{"sdk":{"version":"8.0.100","rollForward":"latestFeature"}}',
        encoding="utf-8",
    )
    (root / "Sample.csproj").write_text(
        """<Project Sdk="Microsoft.NET.Sdk">
      <PropertyGroup><TargetFramework>net8.0</TargetFramework><IsTestProject>true</IsTestProject><IsPackable>false</IsPackable></PropertyGroup>
      <ItemGroup><PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.12.0"/>
      <PackageReference Include="xunit" Version="2.9.2"/>
      <PackageReference Include="xunit.runner.visualstudio" Version="2.8.2"/></ItemGroup>
      </Project>""",
        encoding="utf-8",
    )
    test_file = root / "Regression.cs"
    test_file.write_text(
        "using Xunit; public class Regression { [Fact] public void HandlesBoundary() { Assert.Equal(2, 1 + 1); } }",
        encoding="utf-8",
    )
    restore = subprocess.run(
        [dotnet, "restore", "Sample.csproj"], cwd=root, capture_output=True, timeout=180
    )
    assert restore.returncode == 0, "Synthetic .NET fixture restore failed"
    # Only this synthetic fixture captures diagnostics; production runner output
    # remains suppressed because arbitrary project output may contain secrets.
    run_process = subprocess.run
    diagnostics = []

    def capture_fixture_output(*args, **kwargs):
        kwargs["stdout"] = subprocess.PIPE
        result = run_process(*args, **kwargs)
        diagnostics.append((result.stdout or "") + (result.stderr or ""))
        return result

    monkeypatch.setattr(subprocess, "run", capture_fixture_output)
    check = {
        "id": "dotnet.tests",
        "kind": "dotnet",
        "argv": [dotnet, "test", "Sample.csproj", "--no-restore"],
        "timeout_seconds": 120,
    }
    result = _run_check(root, check)
    if result.status != "passed" and diagnostics:
        print(diagnostics[-1][-5000:])
    assert result.status == "passed", result
    assert result.tests == 1 and result.failures == 0 and result.skipped == 0
    test_file.write_text(
        "using Xunit; public class Regression { [Fact] public void HandlesBoundary() { Assert.Equal(3, 1 + 1); } }",
        encoding="utf-8",
    )
    failed = _run_check(root, check)
    assert failed.status == "failed" and failed.failures >= 1
