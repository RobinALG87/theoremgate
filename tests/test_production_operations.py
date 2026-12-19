"""Regression tests for token lifecycle (expiry, restart-free revocation, rotation) and observability."""

import hashlib
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from theoremgate.api import create_app
from theoremgate.cli import main as cli_main
from theoremgate.config import Settings, bootstrap, load_settings


def _make_settings(
    tmp_path: Path, extra_tokens: list[dict] | None = None
) -> tuple[Settings, dict[str, str]]:
    tokens_plain = {
        "admin": "synthetic-admin-token-for-prod-ops-tests",
        "alice": "synthetic-alice-token-for-prod-ops-tests",
        "agent": "synthetic-agent-token-for-prod-ops-tests",
    }
    records = [
        {
            "actor": "admin",
            "teams": ["alpha"],
            "role": "admin",
            "kind": "human",
            "token_sha256": hashlib.sha256(tokens_plain["admin"].encode()).hexdigest(),
        },
        {
            "actor": "alice",
            "teams": ["alpha"],
            "role": "worker",
            "kind": "human",
            "token_sha256": hashlib.sha256(tokens_plain["alice"].encode()).hexdigest(),
        },
        {
            "actor": "alpha-agent",
            "teams": ["alpha"],
            "role": "worker",
            "kind": "agent",
            "token_sha256": hashlib.sha256(tokens_plain["agent"].encode()).hexdigest(),
        },
    ]
    if extra_tokens:
        records.extend(extra_tokens)
    settings = Settings(
        db_path=tmp_path / "ops.db",
        tokens=records,
        repositories={"demo": {"required_checks": ["pytest"]}},
    )
    return settings, tokens_plain


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# --- Token expiry ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_expires", [True, False, 0, -10, float("inf"), float("nan"), "2030-01-01"]
)
def test_config_rejects_invalid_token_expires_at(tmp_path, bad_expires):
    with pytest.raises(ValueError, match="expires_at"):
        Settings(
            db_path=tmp_path / "x.db",
            tokens=[
                {
                    "actor": "alice",
                    "teams": ["alpha"],
                    "role": "worker",
                    "token_sha256": hashlib.sha256(b"t" * 40).hexdigest(),
                    "expires_at": bad_expires,
                }
            ],
            repositories={"demo": {"required_checks": ["pytest"]}},
        )


def test_expired_token_is_rejected_on_http_and_mcp_while_future_token_succeeds(tmp_path):
    expired_plain = "synthetic-expired-token-for-lifecycle-test"
    valid_plain = "synthetic-future-token-for-lifecycle-test"
    settings, _ = _make_settings(
        tmp_path,
        extra_tokens=[
            {
                "actor": "expired-user",
                "teams": ["alpha"],
                "role": "worker",
                "kind": "human",
                "token_sha256": hashlib.sha256(expired_plain.encode()).hexdigest(),
                "expires_at": time.time() - 60,
            },
            {
                "actor": "valid-user",
                "teams": ["alpha"],
                "role": "worker",
                "kind": "human",
                "token_sha256": hashlib.sha256(valid_plain.encode()).hexdigest(),
                "expires_at": time.time() + 3600,
            },
        ],
    )
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/me", headers=_auth(expired_plain)).status_code == 401
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers=_auth(expired_plain),
            ).status_code
            == 401
        )
        assert client.get("/v1/me", headers=_auth(valid_plain)).status_code == 200
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
                headers=_auth(valid_plain),
            ).status_code
            == 200
        )


# --- Restart-free revocation (API + CLI) -----------------------------------------------


def test_restart_free_token_revocation_via_admin_api_takes_immediate_effect(tmp_path):
    settings, tokens = _make_settings(tmp_path)
    alice_hash = hashlib.sha256(tokens["alice"].encode()).hexdigest()

    with TestClient(create_app(settings)) as client:
        # Before revocation: alice works on HTTP and MCP
        assert client.get("/v1/me", headers=_auth(tokens["alice"])).status_code == 200
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers=_auth(tokens["alice"]),
            ).status_code
            == 200
        )

        # Non-admin & agent cannot revoke or list revoked tokens
        for caller in (tokens["alice"], tokens["agent"]):
            assert (
                client.post(
                    "/v1/admin/tokens/revoke",
                    json={"token_sha256": alice_hash, "reason": "unauthorised"},
                    headers=_auth(caller),
                ).status_code
                == 403
            )
            assert client.get("/v1/admin/tokens/revoked", headers=_auth(caller)).status_code == 403

        # Admin revokes alice's token without restarting the service
        revoked = client.post(
            "/v1/admin/tokens/revoke",
            json={"token_sha256": alice_hash, "reason": "suspected leak"},
            headers=_auth(tokens["admin"]),
        )
        assert revoked.status_code == 200
        assert revoked.json()["token_sha256"] == alice_hash
        assert revoked.json()["revoked_by"] == "admin"

        # Immediate effect across HTTP and remote MCP without restart
        assert client.get("/v1/me", headers=_auth(tokens["alice"])).status_code == 401
        assert (
            client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
                headers=_auth(tokens["alice"]),
            ).status_code
            == 401
        )

        # Admin can audit revocations; raw token never appears
        listed = client.get("/v1/admin/tokens/revoked", headers=_auth(tokens["admin"]))
        assert listed.status_code == 200
        assert any(item["token_sha256"] == alice_hash for item in listed.json()["revoked"])
        assert tokens["alice"] not in listed.text


def test_cli_user_revoke_revokes_live_server_without_restart_and_removes_from_config(tmp_path):
    state_dir = tmp_path / "state"
    boot = bootstrap(state_dir, teams=["alpha"])
    config_path = Path(boot["config"])
    dev_token = (state_dir / "alpha-developer-1.token").read_text(encoding="utf-8").strip()

    settings = load_settings(config_path)
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/me", headers=_auth(dev_token)).status_code == 200

        # Revoke via CLI while server is already running
        rc = cli_main(
            [
                "--config",
                str(config_path),
                "user-revoke",
                "--actor",
                "alpha-developer-1",
                "--reason",
                "compromised laptop",
            ]
        )
        assert rc == 0

        # Immediately rejected by running server without restart
        assert client.get("/v1/me", headers=_auth(dev_token)).status_code == 401

    # Also removed from config.json for future restarts
    updated = json.loads(config_path.read_text(encoding="utf-8"))
    assert all(rec["actor"] != "alpha-developer-1" for rec in updated["tokens"])


def test_cli_user_add_with_expiry_and_user_rotate_with_optional_grace(tmp_path):
    state_dir = tmp_path / "state"
    boot = bootstrap(state_dir, teams=["alpha"])
    config_path = Path(boot["config"])

    added_token_file = tmp_path / "bob.token"
    rc = cli_main(
        [
            "user-add",
            "--config-file",
            str(config_path),
            "--actor",
            "bob",
            "--team",
            "alpha",
            "--role",
            "worker",
            "--expires-in-days",
            "30",
            "--token-file",
            str(added_token_file),
        ]
    )
    assert rc == 0
    bob_tok_1 = added_token_file.read_text(encoding="utf-8").strip()
    cfg_after_add = json.loads(config_path.read_text(encoding="utf-8"))
    bob_rec = next(r for r in cfg_after_add["tokens"] if r["actor"] == "bob")
    assert bob_rec["expires_at"] > time.time() + 29 * 86400

    # Zero-downtime rotation with --keep-previous keeps both hashes until old is revoked
    bob_tok_2_file = tmp_path / "bob-v2.token"
    rc2 = cli_main(
        [
            "--config",
            str(config_path),
            "user-rotate",
            "--actor",
            "bob",
            "--token-file",
            str(bob_tok_2_file),
            "--keep-previous",
            "--expires-in-days",
            "60",
        ]
    )
    assert rc2 == 0
    bob_tok_2 = bob_tok_2_file.read_text(encoding="utf-8").strip()
    assert bob_tok_2 != bob_tok_1
    cfg_after_keep = json.loads(config_path.read_text(encoding="utf-8"))
    bob_records = [r for r in cfg_after_keep["tokens"] if r["actor"] == "bob"]
    assert len(bob_records) == 2

    # Hard rotation without --keep-previous replaces all previous hashes for bob
    bob_tok_3_file = tmp_path / "bob-v3.token"
    rc3 = cli_main(
        [
            "--config",
            str(config_path),
            "user-rotate",
            "--actor",
            "bob",
            "--token-file",
            str(bob_tok_3_file),
        ]
    )
    assert rc3 == 0
    bob_tok_3 = bob_tok_3_file.read_text(encoding="utf-8").strip()
    cfg_after_replace = json.loads(config_path.read_text(encoding="utf-8"))
    bob_records_final = [r for r in cfg_after_replace["tokens"] if r["actor"] == "bob"]
    assert len(bob_records_final) == 1
    assert bob_records_final[0]["token_sha256"] == hashlib.sha256(bob_tok_3.encode()).hexdigest()


# --- Observability: X-Request-Id & Prometheus /v1/metrics ------------------------------


def test_request_id_header_echoed_when_safe_and_replaced_when_unsafe(tmp_path):
    settings, tokens = _make_settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        gen = client.get("/healthz")
        assert gen.status_code == 200
        assert gen.headers.get("x-request-id")

        echoed = client.get("/healthz", headers={"X-Request-Id": "req-abc_123.45"})
        assert echoed.headers.get("x-request-id") == "req-abc_123.45"

        replaced = client.get("/healthz", headers={"X-Request-Id": "bad id with spaces;drop"})
        assert replaced.headers.get("x-request-id") != "bad id with spaces;drop"
        assert replaced.headers.get("x-request-id")

        # Authenticated admin /v1/metrics
        assert client.get("/v1/metrics").status_code == 401
        assert client.get("/v1/metrics", headers=_auth(tokens["alice"])).status_code == 403
        metrics = client.get("/v1/metrics", headers=_auth(tokens["admin"]))
        assert metrics.status_code == 200
        assert metrics.headers.get("cache-control") == "no-store"
        assert "theoremgate_ready 1" in metrics.text
        assert "theoremgate_http_requests_total" in metrics.text
        assert "theoremgate_revoked_tokens_total" in metrics.text


def test_dockerfile_copies_package_metadata_and_uses_non_editable_install():
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert "README.md" in dockerfile
    assert "LICENSE" in dockerfile
    assert "NOTICE" in dockerfile
    assert "--no-editable" in dockerfile


# --- Path-traversal & redirect hardening in MCP schemas, HTTP client, runner & UI ------


@pytest.mark.parametrize(
    "bad_id",
    [
        "../../admin/tokens/revoked",
        "../beta/tasks",
        "task/1",
        "task?foo=bar",
        "..",
        ".",
        "task\\1",
    ],
)
def test_mcp_schema_and_http_client_reject_path_traversal_identifiers(bad_id):
    from theoremgate.client import TheoremGateClient, TheoremGateClientError
    from theoremgate.mcp_tools import dispatch

    requests_seen: list[str] = []

    def handler(request):
        requests_seen.append(str(request.url))
        return httpx.Response(200, json={})

    import httpx

    with TheoremGateClient(
        "https://theoremgate.test",
        "synthetic-client-token-for-path-traversal",
        transport=httpx.MockTransport(handler),
    ) as tg_client:
        body, is_error = dispatch(
            tg_client, "theoremgate_get", {"team": "alpha", "task_id": bad_id}
        )
        assert is_error is True
        assert body["error"]["code"] == "SCHEMA_INVALID"
        assert requests_seen == []

        with pytest.raises(TheoremGateClientError) as raised:
            tg_client.get_task("alpha", bad_id)
        assert raised.value.code == "INVALID_IDENTIFIER"
        assert requests_seen == []


def test_http_client_disables_redirects_to_protect_bearer_token():
    import httpx

    from theoremgate.client import TheoremGateClient

    with TheoremGateClient(
        "https://theoremgate.test",
        "synthetic-client-token-for-redirect-check",
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={})),
    ) as tg_client:
        assert tg_client._client.follow_redirects is False


def test_runner_rejects_path_traversal_team_or_task_before_network(tmp_path):
    from theoremgate.runner import verify

    profile = tmp_path / "profile.json"
    profile.write_text(
        json.dumps({"root": ".", "repository": "demo", "checks": []}), encoding="utf-8"
    )
    with pytest.raises(RuntimeError, match="invalid"):
        verify(profile, "../other", "task-1", "https://theoremgate.test", "synthetic-token")
    with pytest.raises(RuntimeError, match="invalid"):
        verify(profile, "alpha", "../../admin", "https://theoremgate.test", "synthetic-token")


def test_dashboard_js_guards_https_links_and_non_json_responses():
    js = (Path(__file__).resolve().parents[1] / "src/theoremgate/assets/app.js").read_text(
        encoding="utf-8"
    )
    assert "noopener noreferrer" in js
    assert "safeExternalUrl" in js
    assert "response.text()" in js


def test_ci_workflow_pins_uv_python_to_matrix_version():
    ci = (Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml").read_text(
        encoding="utf-8"
    )
    assert "UV_PYTHON: ${{ matrix.python }}" in ci
