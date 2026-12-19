"""Regression tests for production-readiness hardening findings."""

import hashlib
import json
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path

import httpx
import pytest
from test_azure_devops import hook_client
from test_service import SHA, headers

from theoremgate.azure_devops import AdoClient, parse_pull_request_url
from theoremgate.cli import main as cli_main
from theoremgate.config import Settings, bootstrap
from theoremgate.notify import Notifier
from theoremgate.onboarding import OnboardingConflict, onboard_repository, onboarding_lock
from theoremgate.service import RateLimiter, TheoremGateService
from theoremgate.store import Store

URL = "https://theoremgate.test"
SECRET_TOKEN = "synthetic-secret-must-never-leak"


def _base_settings_kwargs(tmp_path: Path) -> dict:
    return dict(
        db_path=tmp_path / "tg.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(
                    b"synthetic-test-token-for-config-checks"
                ).hexdigest(),
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
    )


# --- H1: Azure DevOps URL validation, encoding and task lookup -------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://dev.azure.com/org/proj/_git/repo/pullrequest/42",
        "https://dev.azure.com/org/proj/_git/..%2f..%2f_apis%2fother/pullrequest/42",
        "https://dev.azure.com/org/proj/_git/repo?foo=bar/pullrequest/42",
        "https://dev.azure.com/org/proj/_git/../pullrequest/42",
        "https://dev.azure.com/org/proj/_git/%2e%2e/pullrequest/42",
        "https://dev.azure.com/org/proj/_git/repo/pullrequest/0",
    ],
)
def test_parse_pull_request_url_rejects_traversal_query_and_non_https(bad_url):
    assert parse_pull_request_url(bad_url) is None


def test_ado_spaces_in_project_and_repository_roundtrip_and_encode(tmp_path):
    pr_url = "https://dev.azure.com/example-org/Synthetic%20Project/_git/My%20Repo/pullrequest/42"
    assert parse_pull_request_url(pr_url) == ("My Repo", "42")

    calls = []
    ado_client = AdoClient(
        {
            "organization_url": "https://dev.azure.com/example-org",
            "project": "Synthetic Project",
            "pat": "synthetic-pat",
        },
        poster=lambda url, body, pat: calls.append((url, body, pat)),
    )
    ado_client.emit(
        {
            "title": "Fix spaces",
            "state": "ready_for_review",
            "links": [{"kind": "pull_request", "url": pr_url}],
        }
    )
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        time.sleep(0.02)
    assert len(calls) == 1
    assert calls[0][0] == (
        "https://dev.azure.com/example-org/Synthetic%20Project/_apis/git/repositories/"
        "My%20Repo/pullRequests/42/statuses?api-version=7.1"
    )

    store = Store(tmp_path / "lookup.db")
    kwargs = _base_settings_kwargs(tmp_path)
    # The hook lookup only matches PRs in the configured organization and project.
    kwargs["integrations"] = {
        "azure_devops": {
            "organization_url": "https://dev.azure.com/example-org",
            "project": "Synthetic Project",
            "pat": "synthetic-pat",
        }
    }
    settings = Settings(**kwargs)
    service = TheoremGateService(settings, store)
    actor = settings.tokens[0]
    created = service.create_task(
        actor,
        "alpha",
        "PR with spaces",
        "demo",
        SHA,
        links=[{"kind": "pull_request", "url": pr_url}],
    )
    matched = service.find_tasks_by_pull_request("My Repo", "42")
    assert [task["id"] for task in matched] == [created["id"]]


def test_ado_emit_ignores_malicious_pr_url_without_posting():
    calls = []
    ado_client = AdoClient(
        {
            "organization_url": "https://dev.azure.com/example-org",
            "project": "ExampleProject",
            "pat": "synthetic-pat",
        },
        poster=lambda url, body, pat: calls.append((url, body, pat)),
    )
    ado_client.emit(
        {
            "title": "Hostile link",
            "state": "ready_for_review",
            "links": [
                {
                    "kind": "pull_request",
                    "url": "https://dev.azure.com/example-org/ExampleProject/_git/..%2f..%2f_apis/pullrequest/42",
                }
            ],
        }
    )
    time.sleep(0.1)
    assert calls == []


def test_ado_hook_rejects_whitespace_only_repository():
    calls = []
    client, _ = hook_client(poster=lambda *args: calls.append(args))
    reply = client.post(
        "/connectors/azure-devops/hooks",
        json={
            "eventType": "git.pullrequest.updated",
            "resource": {"repository": {"name": "   "}, "pullRequestId": 42},
        },
        headers={"x-theoremgate-secret": "hook-secret"},
    )
    assert reply.status_code == 400
    assert reply.json() == {"detail": "invalid_payload"}
    time.sleep(0.1)
    assert calls == []


# --- H2: Parent-directory symlink enforcement in onboarding & clients ------------------


@pytest.mark.parametrize(
    ("client_name", "symlink_parent"),
    [
        ("claude", ".claude"),
        ("vscode", ".vscode"),
        ("visualstudio", ".vs"),
        ("codex", ".codex"),
        ("junie", ".junie"),
    ],
)
def test_onboarding_refuses_symlinked_intermediate_parent_directories(
    tmp_path, monkeypatch, client_name, symlink_parent
):
    symlink_target = tmp_path / symlink_parent
    symlink_target.mkdir(parents=True, exist_ok=True)
    real_is_symlink = Path.is_symlink

    def fake_is_symlink(self: Path) -> bool:
        if self == symlink_target:
            return True
        return real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", fake_is_symlink)
    clients = ("claude",) if client_name == "claude" else ("claude", client_name)
    with pytest.raises(OnboardingConflict, match="symlink"):
        onboard_repository(tmp_path, URL, "alpha", "demo", clients=clients)


# --- H3: Remote MCP NaN/Infinity, method validation, null id, null args, batch cap -----


@pytest.mark.parametrize(
    "bad_body",
    [
        b'{"jsonrpc":"2.0","id":NaN,"method":"ping"}',
        b'{"jsonrpc":"2.0","id":Infinity,"method":"ping"}',
    ],
)
def test_mcp_rejects_nan_and_infinity_json_without_500(client, bad_body):
    reply = client.post(
        "/mcp",
        content=bad_body,
        headers={**headers("alice"), "content-type": "application/json"},
    )
    assert reply.status_code == 400
    assert reply.json()["error"]["code"] == -32700


@pytest.mark.parametrize(
    "payload",
    [
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": 1, "method": 123},
        {"jsonrpc": "2.0", "id": 1, "method": ""},
    ],
)
def test_mcp_rejects_missing_or_non_string_method_with_invalid_request(client, payload):
    reply = client.post("/mcp", json=payload, headers=headers("alice"))
    assert reply.status_code == 400
    assert reply.json()["error"]["code"] == -32600


def test_mcp_null_id_is_not_dropped_as_notification(client):
    reply = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": None, "method": "ping"},
        headers=headers("alice"),
    )
    assert reply.status_code == 200
    assert reply.json() == {"jsonrpc": "2.0", "id": None, "result": {}}

    notif = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=headers("alice"),
    )
    assert notif.status_code == 202


def test_mcp_tools_call_accepts_null_arguments_and_rejects_non_object_arguments(client):
    ok = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "theoremgate_teams", "arguments": None},
        },
        headers=headers("alice"),
    )
    assert ok.status_code == 200
    assert ok.json()["result"]["isError"] is False

    bad = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "theoremgate_teams", "arguments": []},
        },
        headers=headers("alice"),
    )
    assert bad.status_code == 200
    assert bad.json()["error"] == {"code": -32602, "message": "Invalid params"}


def test_mcp_rejects_oversized_batch(client):
    batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(50)]
    reply = client.post("/mcp", json=batch, headers=headers("alice"))
    assert reply.status_code == 400
    assert reply.json()["error"]["code"] == -32600


# --- H4: Fail-closed configuration validation ------------------------------------------


def test_config_fails_closed_on_unknown_fields_and_invalid_types(tmp_path):
    base = _base_settings_kwargs(tmp_path)

    bad_token = {**base, "tokens": [{**base["tokens"][0], "release_authorized": True}]}
    with pytest.raises(ValueError, match="Unknown"):
        Settings(**bad_token)

    with pytest.raises(ValueError, match="Unknown"):
        Settings(**{**base, "notifications": {"slack_webhook_url": "https://hooks.example.test/x"}})

    with pytest.raises(ValueError, match="Unknown"):
        Settings(**{**base, "integrations": {"azuredevops": {}}})

    with pytest.raises(ValueError, match="Unknown"):
        Settings(**{**base, "rate_limits": {"per_minute": 10}})

    with pytest.raises(ValueError, match="positive integer"):
        Settings(**{**base, "rate_limits": {"per_identity_per_minute": True}})

    with pytest.raises(ValueError, match="Unknown"):
        Settings(**{**base, "slack": {"unknown_key": "x"}})

    with pytest.raises(ValueError, match="binding"):
        Settings(
            **{
                **base,
                "slack": {
                    "signing_secret": "synthetic-secret",
                    "bindings": [
                        {
                            "workspace_id": "T1",
                            "channel_id": "C1",
                            "user_id": "U1",
                            "team": "alpha",
                            "actor": "alice",
                            "role": "admin",
                        }
                    ],
                },
            }
        )


# --- M1: Process-tree containment hardening --------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object path")
def test_windows_terminate_job_fails_fast_when_terminate_returns_zero(monkeypatch):
    from theoremgate import process_tree

    monkeypatch.setattr(process_tree._kernel32, "TerminateJobObject", lambda job, code: 0)
    started = time.monotonic()
    with pytest.raises(process_tree.ContainmentError, match="TerminateJobObject"):
        process_tree._terminate_job(12345)
    assert time.monotonic() - started < 1.0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object path")
def test_windows_interrupt_during_assign_kills_suspended_child(tmp_path, monkeypatch):
    from theoremgate import process_tree

    killed = []
    real_popen = process_tree.subprocess.Popen

    class TrackedPopen(real_popen):  # type: ignore[misc]
        def kill(self):
            killed.append(self.pid)
            return super().kill()

    monkeypatch.setattr(process_tree.subprocess, "Popen", TrackedPopen)
    monkeypatch.setattr(
        process_tree,
        "_assign",
        lambda job, pid: (_ for _ in ()).throw(KeyboardInterrupt("simulated")),
    )
    with pytest.raises(KeyboardInterrupt):
        process_tree.run_contained(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            cwd=tmp_path,
            env=dict(os.environ),
            timeout=5.0,
        )
    assert len(killed) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object path")
def test_windows_terminate_job_failure_uses_bounded_process_wait(tmp_path, monkeypatch):
    from theoremgate import process_tree

    wait_timeouts: list[float | None] = []
    real_popen = process_tree.subprocess.Popen

    class TrackedPopen(real_popen):  # type: ignore[misc]
        def wait(self, timeout=None):
            wait_timeouts.append(timeout)
            return super().wait(timeout=timeout)

    monkeypatch.setattr(process_tree.subprocess, "Popen", TrackedPopen)
    monkeypatch.setattr(
        process_tree,
        "_terminate_job",
        lambda job: (_ for _ in ()).throw(process_tree.ContainmentError("stuck")),
    )
    with pytest.raises(process_tree.ContainmentError, match="stuck"):
        process_tree.run_contained(
            [sys.executable, "-c", "pass"],
            cwd=tmp_path,
            env=dict(os.environ),
            timeout=5.0,
        )
    assert len(wait_timeouts) >= 2
    assert wait_timeouts[-1] is not None


# --- M2: Onboarding lock cleanup, AGENTS.md conflict, non-dict descriptor, UTF-8/TOML --


def test_onboarding_lock_cleans_up_if_write_fails_before_token_persists(tmp_path, monkeypatch):
    monkeypatch.setattr(json, "dump", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        with onboarding_lock(tmp_path):
            pass
    assert not (tmp_path / ".theoremgate" / "onboarding.lock").exists()
    assert not (tmp_path / ".theoremgate").exists()


def test_onboarding_detects_agents_md_team_conflict(tmp_path):
    (tmp_path / "AGENTS.md").write_text(
        "# Agents\n<!-- theoremgate-onboarding -->\n<!-- theoremgate-team: beta -->\n",
        encoding="utf-8",
    )
    with pytest.raises(OnboardingConflict, match="another team"):
        onboard_repository(tmp_path, URL, "alpha", "demo")


def test_onboarding_rejects_non_dict_project_descriptor_with_conflict(tmp_path):
    (tmp_path / ".theoremgate").mkdir()
    (tmp_path / ".theoremgate" / "project.json").write_text("[]", encoding="utf-8")
    with pytest.raises(OnboardingConflict, match="descriptor"):
        onboard_repository(tmp_path, URL, "alpha", "demo")


def test_onboarding_and_codex_reject_invalid_utf8_and_non_table_mcp_servers(tmp_path):
    (tmp_path / "CLAUDE.md").write_bytes(b"\xff\xfe invalid utf8")
    with pytest.raises(OnboardingConflict):
        onboard_repository(tmp_path, URL, "alpha", "demo")

    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    (repo2 / ".codex").mkdir()
    (repo2 / ".codex" / "config.toml").write_text('mcp_servers = "bad"\n', encoding="utf-8")
    with pytest.raises(OnboardingConflict, match="mcp_servers"):
        onboard_repository(repo2, URL, "alpha", "demo", clients=("claude", "codex"))


# --- M3: Outbound connectors HTTP status warning & bounded .sent -----------------------


def test_slack_and_ado_log_warning_on_http_error_status_and_bound_sent_history(caplog, monkeypatch):
    transport = httpx.MockTransport(lambda request: httpx.Response(401, text=SECRET_TOKEN))
    real_client = httpx.Client

    def mock_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", mock_client)

    webhook = f"https://hooks.example.invalid/services/{SECRET_TOKEN}"
    notifier = Notifier(webhook)
    with caplog.at_level(logging.WARNING, logger="theoremgate.notify"):
        notifier.emit("blocked", {"id": "t1", "title": "Test", "state": "blocked"})
        deadline = time.monotonic() + 5
        while (
            not [r for r in caplog.records if r.name == "theoremgate.notify"]
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
    slack_logs = " ".join(r.getMessage() for r in caplog.records if r.name == "theoremgate.notify")
    assert "HTTPStatusError" in slack_logs
    assert SECRET_TOKEN not in slack_logs

    ado = AdoClient(
        {
            "organization_url": "https://dev.azure.com/example-org",
            "project": "ExampleProject",
            "pat": SECRET_TOKEN,
        }
    )
    with caplog.at_level(logging.WARNING, logger="theoremgate.azure_devops"):
        ado.acknowledge("Repo", "42")
        deadline = time.monotonic() + 5
        while (
            not [r for r in caplog.records if r.name == "theoremgate.azure_devops"]
            and time.monotonic() < deadline
        ):
            time.sleep(0.02)
    ado_logs = " ".join(
        r.getMessage() for r in caplog.records if r.name == "theoremgate.azure_devops"
    )
    assert "HTTPStatusError" in ado_logs
    assert SECRET_TOKEN not in ado_logs

    # Unbounded memory leak check on .sent
    noop_notifier = Notifier(webhook, poster=lambda text: None)
    for i in range(1100):
        noop_notifier.emit("blocked", {"id": f"t-{i}", "title": "x", "state": "blocked"})
    assert len(noop_notifier.sent) <= 1000

    noop_ado = AdoClient(
        {"organization_url": "https://dev.azure.com/x", "project": "P", "pat": "p"},
        poster=lambda url, body, pat: None,
    )
    for i in range(1, 1101):
        noop_ado.acknowledge("Repo", str(i))
    assert len(noop_ado.sent) <= 1000


# --- M4: API security headers & fast Content-Length limit ------------------------------


def test_api_responses_carry_no_store_and_nosniff_security_headers(client):
    me = client.get("/v1/me", headers=headers("alice"))
    assert me.status_code == 200
    assert me.headers.get("cache-control") == "no-store"
    assert me.headers.get("x-content-type-options") == "nosniff"
    assert me.headers.get("referrer-policy") == "no-referrer"


def test_request_limit_rejects_declared_oversized_content_length(client):
    reply = client.post(
        "/v1/teams/alpha/tasks",
        content=b"{}",
        headers={
            **headers("alice"),
            "content-type": "application/json",
            "content-length": "999999",
        },
    )
    assert reply.status_code == 413
    assert reply.json() == {"detail": "request_too_large"}


# --- M5: Monotonic clock for RateLimiter -----------------------------------------------


def test_rate_limiter_uses_monotonic_clock_immune_to_wall_clock_rollback(monkeypatch):
    limiter = RateLimiter(per_minute=2)
    assert limiter.allow("alice") is True
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now - 3600)
    assert limiter.allow("alice") is True


# --- M6: Verified online SQLite backup & CLI backup command ----------------------------


def test_store_backup_produces_verified_consistent_copy_and_refuses_symlinks(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    boot = bootstrap(state_dir)
    config_path = Path(boot["config"])
    store = Store(state_dir / "theoremgate.db")
    created = store.create_task("alpha", "Backup test", "demo", SHA, "alice")
    store.add_note("alpha", created["id"], "alice", "progress", "durable note")

    backup_path = tmp_path / "backup" / "tg-backup.db"
    rc = cli_main(["--config", str(config_path), "backup", "--output", str(backup_path)])
    assert rc == 0
    assert backup_path.is_file()

    with sqlite3.connect(backup_path) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    restored = Store(backup_path)
    task = restored.get_task("alpha", created["id"])
    assert task["title"] == "Backup test"
    assert task["notes"][0]["text"] == "durable note"

    # Symlink destination must be refused
    symlink_dest = tmp_path / "symlink.db"
    real_is_symlink = Path.is_symlink
    monkeypatch.setattr(
        Path,
        "is_symlink",
        lambda self: True if self == symlink_dest else real_is_symlink(self),
    )
    with pytest.raises(OSError, match="symlink"):
        store.backup(symlink_dest)


# --- Connector negative boundaries (unauthenticated, tampered, stale, replay, cross-team)


def test_ado_hook_negative_boundaries_unauthenticated_tampered_replayed_and_cross_team(tmp_path):
    from fastapi.testclient import TestClient

    from theoremgate.api import create_app

    alpha_tok = "synthetic-alpha-worker-token-for-ado-boundaries"
    beta_tok = "synthetic-beta-worker-token-for-ado-boundaries"
    settings = Settings(
        db_path=tmp_path / "ado_bounds.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(alpha_tok.encode()).hexdigest(),
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
            },
            {
                "token_sha256": hashlib.sha256(beta_tok.encode()).hexdigest(),
                "actor": "bob",
                "teams": ["beta"],
                "role": "worker",
            },
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
        integrations={
            "azure_devops": {
                "organization_url": "https://dev.azure.com/example-org",
                "project": "Synthetic Project",
                "pat": "synthetic-pat",
                "service_hook_secret": "synthetic-hook-secret",
            }
        },
    )
    app = create_app(settings)
    posted = []
    app.state.ado._post = lambda url, body, pat: posted.append((url, body))
    with TestClient(app) as tc:
        pr_alpha = (
            "https://dev.azure.com/example-org/Synthetic%20Project/_git/Alpha%20Repo/pullrequest/7"
        )
        pr_beta = (
            "https://dev.azure.com/example-org/Synthetic%20Project/_git/Beta%20Repo/pullrequest/9"
        )
        t_alpha = tc.post(
            "/v1/teams/alpha/tasks",
            headers={"Authorization": f"Bearer {alpha_tok}"},
            json={
                "title": "Alpha confidential title",
                "repository": "demo",
                "base_revision": SHA,
                "links": [{"kind": "pull_request", "url": pr_alpha}],
            },
        ).json()
        tc.post(
            "/v1/teams/beta/tasks",
            headers={"Authorization": f"Bearer {beta_tok}"},
            json={
                "title": "Beta confidential title",
                "repository": "demo",
                "base_revision": SHA,
                "links": [{"kind": "pull_request", "url": pr_beta}],
            },
        )
        payload = {
            "eventType": "git.pullrequest.updated",
            "resource": {
                "repository": {"name": "Alpha Repo", "project": {"name": "Synthetic Project"}},
                "pullRequestId": 7,
            },
        }
        # Unauthenticated & tampered secret
        assert tc.post("/connectors/azure-devops/hooks", json=payload).status_code == 401
        assert (
            tc.post(
                "/connectors/azure-devops/hooks",
                json=payload,
                headers={"x-theoremgate-secret": "tampered-secret"},
            ).status_code
            == 401
        )
        # Valid call + replay: idempotent, does not mutate task version or leak titles/other team
        r1 = tc.post(
            "/connectors/azure-devops/hooks",
            json=payload,
            headers={"x-theoremgate-secret": "synthetic-hook-secret"},
        )
        r2 = tc.post(
            "/connectors/azure-devops/hooks",
            json=payload,
            headers={"x-theoremgate-secret": "synthetic-hook-secret"},
        )
        assert r1.status_code == 200 and r2.status_code == 200
        assert r1.json() == {"status": "ok", "matched_tasks": [t_alpha["id"]]}
        assert r2.json() == {"status": "ok", "matched_tasks": [t_alpha["id"]]}
        assert "Alpha confidential" not in r1.text
        assert "Beta confidential" not in r1.text
        after = tc.get(
            f"/v1/teams/alpha/tasks/{t_alpha['id']}",
            headers={"Authorization": f"Bearer {alpha_tok}"},
        ).json()
        assert after["version"] == 1


def test_mcp_negative_boundaries_unauthenticated_tampered_stale_replayed_and_cross_team(client):
    # Unauthenticated & tampered token
    unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert unauth.status_code == 401
    tampered = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Authorization": "Bearer " + "x" * 40},
    )
    assert tampered.status_code == 401

    # Cross-team access denied
    cross = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "theoremgate_list", "arguments": {"team": "beta"}},
        },
        headers=headers("alice"),
    ).json()["result"]
    assert cross["isError"] is True
    assert cross["structuredContent"]["error"]["code"] == "TEAM_ACCESS_DENIED"

    # Replayed create with idempotency_key is idempotent; tampered replay conflicts
    create_args = {
        "team": "alpha",
        "title": "Idempotent MCP task",
        "repository": "demo",
        "base_revision": SHA,
        "idempotency_key": "mcp-replay-1",
    }
    first = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "theoremgate_create", "arguments": create_args},
        },
        headers=headers("alice"),
    ).json()["result"]
    replay = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "theoremgate_create", "arguments": create_args},
        },
        headers=headers("alice"),
    ).json()["result"]
    assert first["isError"] is False and replay["isError"] is False
    task_id = first["structuredContent"]["id"]
    assert replay["structuredContent"]["id"] == task_id

    tampered_replay = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "theoremgate_create",
                "arguments": {**create_args, "title": "Different title"},
            },
        },
        headers=headers("alice"),
    ).json()["result"]
    assert tampered_replay["isError"] is True
    assert tampered_replay["structuredContent"]["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # Stale version rejected
    stale = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {
                "name": "theoremgate_claim",
                "arguments": {"team": "alpha", "task_id": task_id, "expected_version": 99},
            },
        },
        headers=headers("alice"),
    ).json()["result"]
    assert stale["isError"] is True
    assert stale["structuredContent"]["error"]["code"] == "STALE_VERSION"
