"""Regression tests for review findings in the Slack, remote MCP, client and middleware layers."""

import asyncio
import hashlib
import hmac
import logging
import time
from urllib.parse import urlencode

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from theoremgate.api import create_app
from theoremgate.client import TheoremGateClient, TheoremGateClientError
from theoremgate.config import Settings
from theoremgate.middleware import RequestLimit, RequestMetrics

SECRET = "synthetic-review-signing-secret"
SHA = "a" * 40
ADMIN_TOKEN = "synthetic-review-admin-token-000000001"
LIVE_TOKEN = "synthetic-review-live-token-0000000001"
OLD_TOKEN = "synthetic-review-expired-token-00000001"
REVOKED_TOKEN = "synthetic-review-revoked-token-00000001"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _binding(user_id: str, actor: str) -> dict:
    return {
        "workspace_id": "W1",
        "channel_id": "C1",
        "user_id": user_id,
        "team": "alpha",
        "actor": actor,
        "role": "worker",
    }


@pytest.fixture
def slack_settings(tmp_path):
    def token(digest_of, actor, **extra):
        return {
            "token_sha256": _digest(digest_of),
            "actor": actor,
            "teams": ["alpha"],
            "role": "worker",
            **extra,
        }

    return Settings(
        db_path=tmp_path / "review.db",
        tokens=[
            {**token(ADMIN_TOKEN, "admin"), "role": "admin"},
            token(LIVE_TOKEN, "live"),
            token(OLD_TOKEN, "expired", expires_at=1000),
            token(REVOKED_TOKEN, "revoked"),
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
        slack={
            "signing_secret": SECRET,
            "bindings": [
                _binding("U_LIVE", "live"),
                _binding("U_EXPIRED", "expired"),
                _binding("U_REVOKED", "revoked"),
                _binding("U_ABSENT", "absent"),
            ],
        },
    )


def _slack(client, user_id: str, text: str):
    body = urlencode(
        {
            "command": "/theoremgate",
            "team_id": "W1",
            "channel_id": "C1",
            "user_id": user_id,
            "text": text,
        }
    ).encode()
    stamp = str(int(time.time()))
    sig = (
        "v0="
        + hmac.new(SECRET.encode(), f"v0:{stamp}:".encode() + body, hashlib.sha256).hexdigest()
    )
    return client.post(
        "/connectors/slack/commands",
        content=body,
        headers={
            "x-slack-request-timestamp": stamp,
            "x-slack-signature": sig,
            "content-type": "application/x-www-form-urlencoded",
        },
    )


ADMIN = {"Authorization": f"Bearer {ADMIN_TOKEN}"}


@pytest.mark.parametrize("user_id", ["U_EXPIRED", "U_REVOKED", "U_ABSENT"])
@pytest.mark.parametrize("verb", ["create", "list"])
def test_slack_rejects_binding_without_a_live_token(slack_settings, user_id, verb):
    text = f"create demo {SHA} Should never be created" if verb == "create" else "list"
    with TestClient(create_app(slack_settings)) as client:
        revoked = client.post(
            "/v1/admin/tokens/revoke",
            headers=ADMIN,
            json={"token_sha256": _digest(REVOKED_TOKEN), "reason": "synthetic offboarding"},
        )
        assert revoked.status_code == 200, revoked.text
        reply = _slack(client, user_id, text)
        assert reply.status_code == 403, reply.text
        assert reply.json()["text"] == "Request rejected."
        tasks = client.get("/v1/teams/alpha/tasks", headers=ADMIN).json()["tasks"]
        assert tasks == []


def test_slack_live_binding_still_works(slack_settings):
    with TestClient(create_app(slack_settings)) as client:
        created = _slack(client, "U_LIVE", f"create demo {SHA} Live actor task")
        assert created.status_code == 200, created.text
        assert created.json()["text"].startswith("Created")
        listed = _slack(client, "U_LIVE", "list")
        assert listed.status_code == 200
        assert "Live actor task" in listed.json()["text"]
        tasks = client.get("/v1/teams/alpha/tasks", headers=ADMIN).json()["tasks"]
        assert [t["created_by"] for t in tasks] == ["live"]


# --- remote MCP batches ----------------------------------------------------------------


@pytest.fixture
def mcp_client(slack_settings):
    with TestClient(create_app(slack_settings)) as client:
        yield client


def _rpc(client, body):
    return client.post("/mcp", json=body, headers={"Authorization": f"Bearer {LIVE_TOKEN}"})


def test_mcp_mixed_batch_is_validated_per_element(mcp_client):
    reply = _rpc(
        mcp_client,
        [
            {"jsonrpc": "2.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 2},
            {"jsonrpc": "1.0", "id": "x", "method": "ping"},
            {"jsonrpc": "2.0", "id": [1], "method": "ping"},
            7,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
        ],
    )
    assert reply.status_code == 200, reply.text
    invalid = {"code": -32600, "message": "Invalid request"}
    assert reply.json() == [
        {"jsonrpc": "2.0", "id": 1, "result": {}},
        {"jsonrpc": "2.0", "id": 2, "error": invalid},
        {"jsonrpc": "2.0", "id": "x", "error": invalid},
        {"jsonrpc": "2.0", "id": None, "error": invalid},
        {"jsonrpc": "2.0", "id": None, "error": invalid},
    ]


def test_mcp_all_invalid_batch_returns_one_error_per_element(mcp_client):
    reply = _rpc(mcp_client, [1, {"jsonrpc": "2.0", "id": 3, "method": ""}])
    assert reply.status_code == 200, reply.text
    assert [(r["id"], r["error"]["code"]) for r in reply.json()] == [(None, -32600), (3, -32600)]


def test_mcp_empty_and_notification_only_batches_keep_behavior(mcp_client):
    empty = _rpc(mcp_client, [])
    assert empty.status_code == 400
    assert empty.json() == {
        "jsonrpc": "2.0",
        "id": None,
        "error": {"code": -32600, "message": "Invalid request"},
    }
    notes = _rpc(mcp_client, [{"jsonrpc": "2.0", "method": "notifications/initialized"}])
    assert notes.status_code == 202
    assert notes.content == b""
    oversized = _rpc(mcp_client, [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(33)])
    assert oversized.status_code == 400
    assert oversized.json()["error"]["code"] == -32600


# --- HTTP client -----------------------------------------------------------------------


def _client(handler):
    return TheoremGateClient(
        "https://theoremgate.test", "secret", transport=httpx.MockTransport(handler)
    )


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("json_body", [True, False])
def test_client_rejects_redirect_responses(status, json_body):
    def handler(request):
        headers = {"Location": "https://elsewhere.test/v1/me"}
        if json_body:
            return httpx.Response(status, json={"actor": "forged"}, headers=headers)
        return httpx.Response(status, text="moved", headers=headers)

    with _client(handler) as client, pytest.raises(TheoremGateClientError) as raised:
        client._request("GET", "/v1/me")
    assert raised.value.status == status


@pytest.mark.parametrize("change_id", ["", "../x", ".", 0, False])
def test_change_save_validates_every_non_none_change_id(change_id):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"id": "created"})

    with _client(handler) as client, pytest.raises(TheoremGateClientError) as raised:
        client.change_save("alpha", {"title": "x"}, change_id=change_id)
    assert raised.value.code == "INVALID_IDENTIFIER"
    assert seen == []


def test_change_save_none_still_creates():
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(200, json={"id": "created"})

    with _client(handler) as client:
        assert client.change_save("alpha", {"title": "x"})["id"] == "created"
    assert seen == ["/v1/teams/alpha/changes"]


# --- middleware ------------------------------------------------------------------------


def _middleware_app():
    inner = FastAPI()

    @inner.get("/v1/teams/{team}/tasks")
    def tasks(team: str):
        return {"team": team}

    @inner.get("/v1/boom")
    def boom():
        raise RuntimeError("synthetic unhandled failure")

    metrics = RequestMetrics()
    inner.add_middleware(RequestLimit, metrics=metrics)
    return inner, metrics


def test_logged_path_escapes_control_characters(caplog):
    app, _ = _middleware_app()
    with caplog.at_level(logging.INFO, logger="theoremgate.middleware"):
        with TestClient(app) as client:
            assert client.get("/v1/teams/alpha%0Aforged%0D%1B/tasks").status_code == 200
    records = [r.getMessage() for r in caplog.records if r.name == "theoremgate.middleware"]
    assert len(records) == 1
    message = records[0]
    assert "\n" not in message and "\r" not in message and "\x1b" not in message
    assert "path=/v1/teams/alpha\\nforged\\r\\x1b/tasks" in message


def test_client_disconnect_before_response_is_not_a_server_error(caplog):
    metrics = RequestMetrics()
    called = []

    async def app(scope, receive, send):
        called.append(scope["path"])

    middleware = RequestLimit(app, metrics=metrics)
    sent = []

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/v1/teams/alpha/tasks", "headers": []}
    with caplog.at_level(logging.INFO, logger="theoremgate.middleware"):
        asyncio.run(middleware(scope, receive, send))
        # The application itself may also return without starting a response.
        asyncio.run(middleware({**scope, "method": "GET"}, receive, send))
    assert sent == []
    assert metrics.snapshot() == (2, 0)
    messages = [r.getMessage() for r in caplog.records if r.name == "theoremgate.middleware"]
    assert len(messages) == 2 and all("status=499" in m for m in messages)


def test_unhandled_exception_500_keeps_request_id_and_security_headers(caplog):
    app, metrics = _middleware_app()
    with TestClient(app, raise_server_exceptions=False) as client:
        reply = client.get("/v1/boom", headers={"X-Request-Id": "synthetic-req-1"})
    assert reply.status_code == 500
    assert "synthetic unhandled failure" not in reply.text
    assert reply.headers["x-request-id"] == "synthetic-req-1"
    assert reply.headers["x-content-type-options"] == "nosniff"
    assert reply.headers["cache-control"] == "no-store"
    assert reply.headers["referrer-policy"] == "no-referrer"
    assert metrics.snapshot() == (1, 1)
