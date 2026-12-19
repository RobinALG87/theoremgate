"""Regression tests for Wave 4 pre-launch polish: bounded webhook executors,
WAL journal limit, webhook rate limits, hash-chained audit verification,
read-only compose hardening, and CI/Dependabot hygiene."""

import hashlib
import sqlite3
import threading
import time
from pathlib import Path

import yaml
from fastapi.testclient import TestClient
from test_service import SHA

from theoremgate.api import create_app
from theoremgate.azure_devops import AdoClient
from theoremgate.cli import main as cli_main
from theoremgate.config import Settings, bootstrap
from theoremgate.notify import Notifier
from theoremgate.store import Store

# --- 1. Bounded webhook executor & backpressure ----------------------------------------


def test_notifier_and_ado_client_bound_concurrent_threads_and_log_on_drop(caplog):
    gate = threading.Event()
    active = 0
    peak = 0
    lock = threading.Lock()

    def slow_post(*args):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        gate.wait(timeout=5.0)
        with lock:
            active -= 1

    webhook = "https://hooks.example.invalid/services/synthetic-pool-test"
    notifier = Notifier(webhook, poster=slow_post, max_workers=2, max_pending=4)
    ado = AdoClient(
        {"organization_url": "https://dev.azure.com/x", "project": "P", "pat": "synthetic-pat"},
        poster=slow_post,
        max_workers=2,
        max_pending=4,
    )
    try:
        with caplog.at_level("WARNING"):
            for i in range(12):
                notifier.emit("blocked", {"id": f"t-{i}", "title": "x", "state": "blocked"})
                ado.acknowledge("Repo", str(i + 1))
        time.sleep(0.15)
        assert 1 <= peak <= 4  # 2 workers per client max, at least one active
        messages = " ".join(r.getMessage() for r in caplog.records)
        assert "dropped" in messages
        assert webhook not in messages
        assert "synthetic-pat" not in messages
    finally:
        gate.set()
        notifier.close()
        ado.close()


# --- 2. SQLite WAL journal_size_limit --------------------------------------------------


def test_store_sets_bounded_wal_journal_size_limit(tmp_path):
    store = Store(tmp_path / "wal.db")
    with store._connection() as conn:
        limit = conn.execute("PRAGMA journal_size_limit").fetchone()[0]
    assert 0 < limit <= 67_108_864


# --- 3. Inbound ADO & Slack webhook rate limiting --------------------------------------


def test_ado_hook_enforces_rate_limit(tmp_path):
    settings = Settings(
        db_path=tmp_path / "ado_rl.db",
        tokens=[
            {
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
                "token_sha256": hashlib.sha256(b"t" * 40).hexdigest(),
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
        integrations={
            "azure_devops": {
                "organization_url": "https://dev.azure.com/x",
                "project": "P",
                "pat": "synthetic-pat",
                "service_hook_secret": "hook-secret",
            }
        },
        rate_limits={"per_identity_per_minute": 2},
    )
    app = create_app(settings)
    app.state.ado._post = lambda *a: None
    payload = {
        "eventType": "git.pullrequest.updated",
        "resource": {"repository": {"name": "Repo"}, "pullRequestId": 7},
    }
    headers = {"x-theoremgate-secret": "hook-secret"}
    with TestClient(app) as client:
        assert (
            client.post("/connectors/azure-devops/hooks", json=payload, headers=headers).status_code
            == 200
        )
        assert (
            client.post("/connectors/azure-devops/hooks", json=payload, headers=headers).status_code
            == 200
        )
        third = client.post("/connectors/azure-devops/hooks", json=payload, headers=headers)
        assert third.status_code == 429
        assert third.json() == {"detail": "rate_limited"}


def test_slack_command_enforces_rate_limit(tmp_path):
    import hmac
    from urllib.parse import urlencode

    secret = "synthetic-slack-signing-secret"
    settings = Settings(
        db_path=tmp_path / "slack_rl.db",
        tokens=[
            {
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
                "token_sha256": hashlib.sha256(b"s" * 40).hexdigest(),
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
        slack={
            "signing_secret": secret,
            "bindings": [
                {
                    "workspace_id": "T1",
                    "channel_id": "C1",
                    "user_id": "U1",
                    "team": "alpha",
                    "actor": "alice",
                    "role": "worker",
                }
            ],
        },
        rate_limits={"per_identity_per_minute": 2},
    )
    body = urlencode(
        {
            "team_id": "T1",
            "channel_id": "C1",
            "user_id": "U1",
            "command": "/theoremgate",
            "text": "list",
        }
    ).encode("utf-8")
    ts = str(int(time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:".encode() + body, hashlib.sha256).hexdigest()
    hdrs = {
        "x-slack-request-timestamp": ts,
        "x-slack-signature": sig,
        "content-type": "application/x-www-form-urlencoded",
    }
    with TestClient(create_app(settings)) as client:
        assert (
            client.post("/connectors/slack/commands", content=body, headers=hdrs).status_code == 200
        )
        assert (
            client.post("/connectors/slack/commands", content=body, headers=hdrs).status_code == 200
        )
        third = client.post("/connectors/slack/commands", content=body, headers=hdrs)
        assert third.status_code == 429
        assert "Rate limit" in third.json()["text"]


# --- 4. Hash-chained audit log & CLI audit-verify --------------------------------------


def test_audit_chain_verifies_valid_history_and_detects_tampering(tmp_path):
    state_dir = tmp_path / "state"
    boot = bootstrap(state_dir, teams=["alpha"])
    config_path = Path(boot["config"])
    store = Store(state_dir / "theoremgate.db")

    task = store.create_task("alpha", "Audit test", "demo", SHA, "alice")
    claimed = store.claim_task("alpha", task["id"], "alice", task["version"])
    store.submit_task(
        "alpha",
        task["id"],
        "alice",
        claimed["version"],
        claimed["lease_token"],
        "b" * 40,
        "done",
    )

    ok_report = store.verify_audit_chain()
    assert ok_report["ok"] is True
    assert ok_report["events_checked"] == 3
    assert len(ok_report["head_hash"]) == 64
    assert cli_main(["--config", str(config_path), "audit-verify"]) == 0

    # Tamper directly with an event row in SQLite
    with sqlite3.connect(store.path) as conn:
        conn.execute("UPDATE events SET actor='mallory' WHERE seq=2")
        conn.commit()

    bad_report = store.verify_audit_chain()
    assert bad_report["ok"] is False
    assert bad_report["first_bad_seq"] == 2
    assert cli_main(["--config", str(config_path), "audit-verify"]) == 1


# --- 5. Read-only compose hardening, CI wheel smoke & Dependabot -----------------------


def test_compose_files_enable_read_only_root_and_tmpfs():
    root = Path(__file__).resolve().parents[1]
    for rel in ("compose.yaml", "deploy/compose.easy.yaml"):
        data = yaml.safe_load((root / rel).read_text(encoding="utf-8"))
        svc = data["services"]["theoremgate"]
        assert svc.get("read_only") is True, rel
        tmpfs = svc.get("tmpfs") or []
        assert any(str(entry).startswith("/tmp") for entry in tmpfs), rel


def test_ci_has_wheel_smoke_and_dependabot_exists():
    root = Path(__file__).resolve().parents[1]
    ci = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "site-packages" in ci or "theoremgate.cli" in ci
    dependabot = root / ".github/dependabot.yml"
    assert dependabot.is_file()
    parsed = yaml.safe_load(dependabot.read_text(encoding="utf-8"))
    ecosystems = {u["package-ecosystem"] for u in parsed["updates"]}
    assert {"github-actions", "uv"} <= ecosystems
