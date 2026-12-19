"""Fail-closed local verification runner for reviewed command profiles."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException

from .process_tree import ContainmentError, run_contained

_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


def _safe_segment(value: str, label: str) -> str:
    if not isinstance(value, str) or value in {".", ".."} or not _PATH_SEGMENT.fullmatch(value):
        raise RuntimeError(f"invalid {label}")
    return quote(value, safe="")


# Runtime variables a test toolchain needs. Windows tools expand %SystemDrive%,
# %ProgramData% and %USERNAME% literally when they are missing, which creates stray
# directories inside the checkout and fails the clean-checkout control. Nothing here
# carries a credential; THEOREMGATE_TOKEN is always removed.
CHILD_ENVIRONMENT = {
    "PATH",
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "USERNAME",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "ALLUSERSPROFILE",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "LANG",
    "LC_ALL",
    "DOTNET_CLI_HOME",
    "DOTNET_CLI_TELEMETRY_OPTOUT",
    "NUGET_PACKAGES",
}


@dataclass(frozen=True)
class CheckResult:
    id: str
    status: str
    exit_code: int | None
    tests: int | None
    details: str = ""
    failures: int | None = None
    errors: int | None = None
    skipped: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def _git(root: Path, *args: str) -> str:
    child_env = {
        key: value for key, value in os.environ.items() if key.upper() in CHILD_ENVIRONMENT
    }
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
        env=child_env,
    )
    if result.returncode:
        raise RuntimeError("git command failed")
    return result.stdout.strip()


def _clean_revision(root: Path, revision: str) -> None:
    if _git(root, "rev-parse", "HEAD") != revision:
        raise RuntimeError("stale revision")
    if _git(root, "status", "--porcelain"):
        raise RuntimeError("dirty checkout")


def _check_assisted_by(root: Path, revision: str, claimed_by_kind: str | None) -> None:
    """Agent-claimed commits must disclose the tool and must never self-sign-off.

    Mirrors the emerging ``Assisted-by:`` trailer convention (Linux kernel, Apache,
    LLVM): the tool discloses itself, but only a human accepts the change with
    ``Signed-off-by:``. A human's own commits are never inspected for this.
    """
    if claimed_by_kind != "agent":
        return
    message = _git(root, "log", "-1", "--format=%B", revision)
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    if not any(line.startswith("Assisted-by:") for line in lines):
        raise RuntimeError("agent-claimed commit is missing an Assisted-by: trailer")
    if any(line.startswith("Signed-off-by:") for line in lines):
        raise RuntimeError("agent-claimed commit must not carry Signed-off-by:")


def _pytest_stats(path: Path) -> tuple[int, int, int, int, str] | None:
    try:
        if path.stat().st_size > 5_000_000:
            return None
        root = ET.parse(path).getroot()
        if root is None:
            return None
        suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
        if any(list(s.iter("testsuite"))[1:] for s in suites):
            return None
        counts = [
            [int(s.attrib[key]) for key in ("tests", "failures", "errors", "skipped")]
            for s in suites
        ]
        if any(any(value < 0 for value in row) or sum(row[1:]) > row[0] for row in counts):
            return None
        tests, failures, errors, skipped = [sum(row[i] for row in counts) for i in range(4)]
    except (ET.ParseError, DefusedXmlException, OSError, ValueError, KeyError):
        return None
    if tests == 0:
        return 0, failures, errors, skipped, "zero tests"
    if failures or errors:
        return (
            tests,
            failures,
            errors,
            skipped,
            f"tests={tests}, failures={failures}, errors={errors}, skipped={skipped}",
        )
    if skipped == tests:
        return tests, failures, errors, skipped, f"all {tests} tests skipped"
    return tests, failures, errors, skipped, f"tests={tests}, skipped={skipped}"


def _trx_stats(path: Path) -> tuple[int, int, int, int, str] | None:
    try:
        if path.stat().st_size > 5_000_000:
            return None
        root = ET.parse(path).getroot()
        if root is None:
            return None
        counters = next(
            element for element in root.iter() if element.tag.rsplit("}", 1)[-1] == "Counters"
        )
        values = {key.lower(): int(value) for key, value in counters.attrib.items()}
        if not {
            "total",
            "executed",
            "passed",
            "failed",
            "error",
            "notexecuted",
        } <= values.keys() or any(v < 0 for v in values.values()):
            return None
    except (ET.ParseError, DefusedXmlException, OSError, StopIteration, ValueError):
        return None
    total = values.get("total", 0)
    executed = values.get("executed", 0)
    passed = values.get("passed", 0)
    failed = values.get("failed", 0) + values.get("error", 0)
    skipped = values.get("notexecuted", 0)
    if total != executed + skipped or passed + failed != executed:
        return None
    details = (
        f"tests={total}, executed={executed}, passed={passed}, failures={failed}, skipped={skipped}"
    )
    return executed, failed, 0, skipped, details


def _run_check(root: Path, check: dict[str, Any]) -> CheckResult:
    check_id = check["id"]
    argv = check["argv"]
    if not isinstance(argv, list) or not argv or not all(isinstance(x, str) for x in argv):
        return CheckResult(check_id, "failed", None, None, "invalid argv")
    kind = check.get("kind")
    if kind not in {"pytest", "dotnet", "command"}:
        return CheckResult(check_id, "failed", None, None, "invalid kind")
    try:
        timeout = float(check.get("timeout_seconds", 60))
    except (TypeError, ValueError):
        return CheckResult(check_id, "failed", None, None, "invalid timeout")
    if not math.isfinite(timeout) or timeout <= 0 or timeout > 3600:
        return CheckResult(check_id, "failed", None, None, "invalid timeout")
    with tempfile.TemporaryDirectory(prefix="theoremgate-junit-") as temp_dir:
        junit = Path(temp_dir) / "results.xml"
        trx = Path(temp_dir) / "results.trx"
        if kind == "pytest":
            command = [*argv, f"--junitxml={junit}"]
        elif kind == "dotnet":
            command = [
                *argv,
                "--logger",
                "trx;LogFileName=results.trx",
                "--results-directory",
                temp_dir,
            ]
        else:
            command = argv
        child_env = {
            key: value for key, value in os.environ.items() if key.upper() in CHILD_ENVIRONMENT
        }
        child_env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
        child_env.pop("THEOREMGATE_TOKEN", None)
        try:
            completed = run_contained(command, cwd=root, env=child_env, timeout=timeout)
        except ContainmentError:
            return CheckResult(check_id, "failed", None, None, "process containment failed")
        except OSError:
            return CheckResult(check_id, "failed", None, None, "executable unavailable")
        if completed.timed_out or completed.returncode is None:
            return CheckResult(check_id, "failed", None, None, "timeout")
        if kind == "command":
            status = "passed" if completed.returncode == 0 else "failed"
            return CheckResult(check_id, status, completed.returncode, None, "command completed")
        stats = _pytest_stats(junit) if kind == "pytest" else _trx_stats(trx)
        if stats is None:
            return CheckResult(
                check_id,
                "failed",
                completed.returncode,
                None,
                "missing or invalid test report",
            )
        tests, failures, errors, skipped, details = stats
        status = (
            "passed"
            if completed.returncode == 0
            and tests > 0
            and not failures
            and not errors
            and not skipped
            else "failed"
        )
        return CheckResult(
            check_id,
            status,
            completed.returncode,
            tests,
            details,
            failures,
            errors,
            skipped,
        )


def verify(
    profile_path: Path, team: str, task_id: str, base_url: str, token: str
) -> dict[str, Any]:
    safe_team = _safe_segment(team, "team")
    safe_task_id = _safe_segment(task_id, "task_id")
    profile = json.loads(profile_path.read_text(encoding="utf-8"))
    profile_root = Path(profile["root"])
    root = (
        (profile_path.parent / profile_root).resolve()
        if not profile_root.is_absolute()
        else profile_root.resolve()
    )
    with httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
        follow_redirects=False,
    ) as client:
        task_response = client.get(f"/v1/teams/{safe_team}/tasks/{safe_task_id}")
        task_response.raise_for_status()
        task = task_response.json()
    revision = task.get("revision")
    required = task.get("required_checks")
    checks = profile.get("checks")
    if (
        profile.get("repository") != task.get("repository")
        or not revision
        or not isinstance(required, list)
        or not isinstance(checks, list)
    ):
        raise RuntimeError("profile/task mismatch")
    test_checks = task.get("test_checks", required)
    if [c.get("id") for c in checks] != required or len({c.get("id") for c in checks}) != len(
        checks
    ):
        raise RuntimeError("required check ids do not exactly match profile")
    if any(check.get("kind") not in {"pytest", "dotnet", "command"} for check in checks):
        raise RuntimeError("invalid check kind")
    if any(check.get("kind") == "command" and check.get("id") in test_checks for check in checks):
        raise RuntimeError("command kind cannot satisfy test control")
    _clean_revision(root, revision)
    results = []
    try:
        _check_assisted_by(root, revision, task.get("claimed_by_kind"))
        for check in checks:
            results.append(_run_check(root, check))
    except RuntimeError as exc:
        results = [
            CheckResult(c.get("id"), "failed", None, None, "commit policy: " + str(exc))
            for c in checks
        ]
    try:
        _clean_revision(root, revision)
    except RuntimeError as exc:
        results = [
            CheckResult(r.id, "failed", r.exit_code, r.tests, "checkout changed: " + str(exc))
            for r in results
        ]
    evidence = {
        "revision": revision,
        "checks": [result.as_dict() for result in results],
    }
    with httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={"Authorization": f"Bearer {token}"},
        timeout=30.0,
        follow_redirects=False,
    ) as client:
        response = client.post(
            f"/v1/teams/{safe_team}/tasks/{safe_task_id}/evidence",
            json={"expected_version": task["version"], **evidence},
        )
        response.raise_for_status()
    return evidence


def _protect_verifier_credential() -> str | None:
    """Take the verifier token out of the environment and shield this process.

    Check commands run repository code chosen by a worker. Removing the token from the
    child environment is not enough when the check runs as the same OS user: it can
    read the parent's environment or memory. This removes ``THEOREMGATE_TOKEN`` from
    this process's live environment and, on Linux, marks the runner non-dumpable so
    same-user processes cannot read ``/proc/<runner>/environ``, ``mem`` or ptrace it.
    It does not replace running checks as a different OS user or in a separate
    container (see docs/RUNNER-VERIFICATION.md); on Windows it is only a mitigation.
    """
    token = os.environ.pop("THEOREMGATE_TOKEN", None)
    if sys.platform.startswith("linux"):
        import ctypes

        pr_set_dumpable = 4
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(pr_set_dumpable, 0, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "prctl(PR_SET_DUMPABLE, 0) failed")
    return token


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile", type=Path, required=True)
    parser.add_argument("--team", required=True)
    parser.add_argument("--task", required=True)
    args = parser.parse_args()
    base_url = os.environ.get("THEOREMGATE_URL")
    try:
        token = _protect_verifier_credential()
    except OSError as exc:
        print(f"verification failed: cannot protect verifier credential ({exc})")
        return 1
    if not base_url or not token:
        parser.error("THEOREMGATE_URL and THEOREMGATE_TOKEN are required")
    try:
        evidence = verify(args.profile, args.team, args.task, base_url, token)
    except (OSError, RuntimeError, httpx.HTTPError, json.JSONDecodeError) as exc:
        print(f"verification failed: {exc}")
        return 1
    return 0 if all(item["status"] == "passed" for item in evidence["checks"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
