"""Regression tests for independent audit findings on 3f2f066.

Every test here was verified to fail on ``3f2f066`` before the corresponding fix
and pass afterward.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi.testclient import TestClient

from theoremgate.api import create_app
from theoremgate.cli import main as cli_main
from theoremgate.config import Settings, revoke_identity
from theoremgate.dispatch import BoundedDispatcher
from theoremgate.mcp_tools import VALIDATORS
from theoremgate.store import Store


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _signed_slack_post(client: TestClient, secret: str, payload: dict[str, str]):
    body = urlencode(payload).encode("utf-8")
    ts = str(int(time.time()))
    sig = (
        "v0="
        + hmac.new(secret.encode("utf-8"), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    )
    return client.post(
        "/connectors/slack/commands",
        content=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Slack-Request-Timestamp": ts,
            "X-Slack-Signature": sig,
        },
    )


def test_slack_revoked_team_role_token_is_not_kept_alive_by_other_team_token(tmp_path: Path):
    """Revoking an actor's alpha/worker token must block their alpha/worker Slack binding,
    even if the same actor still holds a separate live beta/reader token."""
    token_alpha = "tok-alpha-worker-" + "a" * 24
    token_beta = "tok-beta-reader-" + "b" * 24
    admin_tok = "tok-admin-" + "c" * 24
    secret = "slack-secret-synthetic-1234567890"
    settings = Settings(
        db_path=tmp_path / "theoremgate.db",
        tokens=[
            {
                "token_sha256": _sha(token_alpha),
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
                "kind": "human",
            },
            {
                "token_sha256": _sha(token_beta),
                "actor": "alice",
                "teams": ["beta"],
                "role": "reader",
                "kind": "human",
            },
            {
                "token_sha256": _sha(admin_tok),
                "actor": "ops",
                "teams": ["alpha", "beta"],
                "role": "admin",
                "kind": "human",
            },
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
        slack={
            "signing_secret": secret,
            "bindings": [
                {
                    "workspace_id": "W1",
                    "channel_id": "C1",
                    "user_id": "U1",
                    "team": "alpha",
                    "actor": "alice",
                    "role": "worker",
                }
            ],
        },
    )
    app = create_app(settings)
    with TestClient(app) as client:
        rev = client.post(
            "/v1/admin/tokens/revoke",
            headers={"Authorization": f"Bearer {admin_tok}"},
            json={"token_sha256": _sha(token_alpha), "reason": "rotate alpha"},
        )
        assert rev.status_code == 200
        resp = _signed_slack_post(
            client,
            secret,
            {
                "team_id": "W1",
                "channel_id": "C1",
                "user_id": "U1",
                "command": "/theoremgate",
                "text": f"create demo {'a' * 40} Should be blocked",
            },
        )
        assert resp.status_code == 403


def test_revoke_identity_refuses_unrelated_sqlite_database(tmp_path: Path):
    """user-revoke must refuse a non-empty SQLite file that lacks TheoremGate schema."""
    db_path = tmp_path / "unrelated.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("CREATE TABLE unrelated(x TEXT)")
        conn.execute("INSERT INTO unrelated VALUES ('hello')")
        conn.commit()
    finally:
        conn.close()

    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "db_path": str(db_path),
                "tokens": [
                    {
                        "token_sha256": _sha("tok-a-" + "1" * 24),
                        "actor": "alice",
                        "teams": ["alpha"],
                        "role": "worker",
                        "kind": "human",
                    },
                    {
                        "token_sha256": _sha("tok-b-" + "2" * 24),
                        "actor": "bob",
                        "teams": ["alpha"],
                        "role": "admin",
                        "kind": "human",
                    },
                ],
                "repositories": {"demo": {"required_checks": ["pytest"]}},
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="schema"):
        revoke_identity(cfg, actor="alice")

    # Confirm the unrelated database was not mutated with TheoremGate tables.
    check = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in check.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert tables == {"unrelated"}
    finally:
        check.close()


def test_cli_user_revoke_handles_corrupt_database_structured(tmp_path: Path, capsys):
    """CLI must return structured JSON error + rc=2 on a non-SQLite database file."""
    db_path = tmp_path / "corrupt.db"
    db_path.write_bytes(b"not a sqlite database at all")
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "db_path": str(db_path),
                "tokens": [
                    {
                        "token_sha256": _sha("tok-a-" + "1" * 24),
                        "actor": "alice",
                        "teams": ["alpha"],
                        "role": "worker",
                        "kind": "human",
                    },
                    {
                        "token_sha256": _sha("tok-b-" + "2" * 24),
                        "actor": "bob",
                        "teams": ["alpha"],
                        "role": "admin",
                        "kind": "human",
                    },
                ],
                "repositories": {"demo": {"required_checks": ["pytest"]}},
            }
        ),
        encoding="utf-8",
    )
    rc = cli_main(["--config", str(cfg), "user-revoke", "--actor", "alice"])
    assert rc == 2
    err = json.loads(capsys.readouterr().err)
    assert err["error"]["code"] == "LOCAL_INPUT_ERROR"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows extended path prefix test")
def test_backup_refuses_windows_extended_path_sidecar(tmp_path: Path):
    """Windows \\\\?\\ extended path for a non-existing sidecar must still be refused."""
    db_path = tmp_path / "theoremgate.db"
    store = Store(db_path)
    store.create_task("alpha", "T1", "demo", "a" * 40, "alice")
    extended_journal = Path("\\\\?\\" + str(db_path.resolve()) + "-journal")
    with pytest.raises(ValueError, match="live database"):
        store.backup(extended_journal)
    assert not (tmp_path / "theoremgate.db-journal").exists()


def test_backup_closes_source_connection_on_replace_failure(tmp_path: Path, monkeypatch):
    """Store.backup must close its source SQLite connection even if os.replace fails."""
    db_path = tmp_path / "theoremgate.db"
    store = Store(db_path)
    store.create_task("alpha", "T1", "demo", "a" * 40, "alice")

    closed: list[bool] = []
    real_connect = sqlite3.connect

    class _TrackingConn:
        def __init__(self, inner: sqlite3.Connection):
            self._inner = inner

        def __getattr__(self, name: str):
            return getattr(self._inner, name)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, exc_type, exc, tb):
            return self._inner.__exit__(exc_type, exc, tb)

        def close(self) -> None:
            closed.append(True)
            self._inner.close()

    def tracking_connect(path, *args, **kwargs):
        conn = real_connect(path, *args, **kwargs)
        if Path(str(path)) == db_path:
            return _TrackingConn(conn)
        return conn

    def boom_replace(src, dst):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)
    monkeypatch.setattr("theoremgate.store.os.replace", boom_replace)

    with pytest.raises(OSError, match="simulated replace failure"):
        store.backup(tmp_path / "out.db")
    assert closed == [True]


def test_handover_and_change_save_mcp_schemas_reject_trailing_newline():
    """Handover and change_save MCP schemas must reject trailing newlines in IDs/revisions."""
    handover_bad = {
        "team": "alpha",
        "task_id": "task-1",
        "expected_version": 1,
        "lease_token": "lease-1",
        "content": {
            "revision": "a" * 40 + "\n",
            "recovery_url": "https://example.invalid/r",
            "completed": ["done"],
            "remaining": ["next"],
            "next_action": "continue",
            "context_id": "ctx-1\n",
            "environment_digest": "b" * 64 + "\n",
        },
    }
    errors = list(VALIDATORS["theoremgate_handover"].iter_errors(handover_bad))
    paths = {".".join(str(p) for p in e.path) for e in errors}
    assert "content.revision" in paths
    assert "content.context_id" in paths
    assert "content.environment_digest" in paths

    change_bad = {
        "team": "alpha",
        "content": {
            "title": "Demo change",
            "owner": "alice\n",
            "targets": [
                {
                    "product": "current",
                    "repository": "demo\n",
                    "disposition": "required",
                }
            ],
        },
    }
    change_errors = list(VALIDATORS["theoremgate_change_save"].iter_errors(change_bad))
    change_paths = {".".join(str(p) for p in e.path) for e in change_errors}
    assert "content.owner" in change_paths
    assert "content.targets.0.repository" in change_paths


def test_bounded_dispatcher_available_permits_does_not_drop_concurrent_work():
    """Polling available_permits() must never drain semaphore slots or drop concurrent submits."""
    disp = BoundedDispatcher("test", "tg-test", max_workers=2, max_pending=4)
    stop = threading.Event()
    dropped = 0

    def poller():
        while not stop.is_set():
            val = disp.available_permits()
            assert 0 <= val <= 4

    t = threading.Thread(target=poller, daemon=True)
    t.start()
    try:
        for _ in range(200):
            done = threading.Event()
            if not disp.submit(done.set):
                dropped += 1
            else:
                assert done.wait(timeout=2.0)
    finally:
        stop.set()
        t.join(timeout=2.0)
        disp.close(wait=True)

    assert dropped == 0
    assert disp.available_permits() == 4


def test_cli_backup_refuses_missing_database(tmp_path: Path, capsys):
    """CLI backup must refuse a missing database instead of creating an empty one."""
    db_path = tmp_path / "missing.db"
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "db_path": str(db_path),
                "tokens": [
                    {
                        "token_sha256": _sha("tok-a-" + "1" * 24),
                        "actor": "alice",
                        "teams": ["alpha"],
                        "role": "admin",
                        "kind": "human",
                    }
                ],
                "repositories": {"demo": {"required_checks": ["pytest"]}},
            }
        ),
        encoding="utf-8",
    )
    out = tmp_path / "backup.db"
    rc = cli_main(["--config", str(cfg), "backup", "--output", str(out)])
    assert rc == 2
    err = json.loads(capsys.readouterr().err)
    assert err["error"]["code"] == "LOCAL_INPUT_ERROR"
    assert not db_path.exists()
    assert not out.exists()


def test_lifespan_closes_ado_even_when_notifier_close_raises(tmp_path: Path):
    """App shutdown must still close the ADO dispatcher if notifier.close() raises."""
    settings = Settings(
        db_path=tmp_path / "theoremgate.db",
        tokens=[
            {
                "token_sha256": _sha("tok-admin-" + "1" * 24),
                "actor": "ops",
                "teams": ["alpha"],
                "role": "admin",
                "kind": "human",
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
    )
    app = create_app(settings)
    ado_closed: list[bool] = []
    real_ado_close = app.state.ado.close

    def boom_notifier_close(*args, **kwargs):
        raise RuntimeError("simulated notifier close failure")

    def track_ado_close(*args, **kwargs):
        ado_closed.append(True)
        return real_ado_close(*args, **kwargs)

    app.state.notifier.close = boom_notifier_close
    app.state.ado.close = track_ado_close

    with pytest.raises(RuntimeError, match="simulated notifier close failure"):
        with TestClient(app):
            pass
    assert ado_closed == [True]


def test_task_brief_and_slack_mention_have_no_duplicate_product_word(tmp_path: Path):
    """Rendered task briefs and Slack mentions must say 'TheoremGate task', not doubled."""
    tok = "tok-worker-" + "w" * 24
    settings = Settings(
        db_path=tmp_path / "theoremgate.db",
        tokens=[
            {
                "token_sha256": _sha(tok),
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
                "kind": "human",
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
    )
    with TestClient(create_app(settings)) as client:
        headers = {"Authorization": f"Bearer {tok}"}
        created = client.post(
            "/v1/teams/alpha/tasks",
            headers=headers,
            json={"title": "Clean brief", "repository": "demo", "base_revision": "a" * 40},
        )
        assert created.status_code == 201
        task_id = created.json()["id"]
        brief = client.get(f"/v1/teams/alpha/tasks/{task_id}/brief", headers=headers).json()
        assert "TheoremGate theoremgate" not in brief["prompt"]
        assert "TheoremGate theoremgate" not in brief["slack_mention"]
        assert f"# TheoremGate task {task_id}" in brief["prompt"]
        assert f"TheoremGate task {task_id}" in brief["slack_mention"]
