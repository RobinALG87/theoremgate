"""Real HTTP, real SQLite, signed Slack requests and an MCP subprocess."""

import hashlib
import hmac
import json
import os
import socket
import sys
import threading
import time
from concurrent.futures import ProcessPoolExecutor
from urllib.parse import urlencode

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from theoremgate.api import create_app
from theoremgate.config import Settings
from theoremgate.store import Store, TheoremGateError

TOKEN = "synthetic-integration-worker-token-0001"
SHA = "a" * 40


@pytest.fixture
def integration_settings(tmp_path):
    return Settings(
        db_path=tmp_path / "shared.db",
        tokens=[
            {
                "actor": "alice",
                "role": "worker",
                "teams": ["alpha"],
                "token_sha256": hashlib.sha256(TOKEN.encode()).hexdigest(),
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"], "test_checks": ["pytest"]}},
        slack={
            "signing_secret": "synthetic-signing-secret",
            "bindings": [
                {
                    "workspace_id": "W1",
                    "channel_id": "C1",
                    "user_id": "U1",
                    "team": "alpha",
                    "actor": "alice",
                    "role": "worker",
                },
                {
                    "workspace_id": "W1",
                    "channel_id": "C1",
                    "user_id": "U2",
                    "team": "alpha",
                    "actor": "reader",
                    "role": "reader",
                },
            ],
        },
    )


@pytest.fixture
def live_server(integration_settings):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            create_app(integration_settings),
            log_level="error",
            lifespan="off",
            ws="none",
        )
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.01)
    assert server.started
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()
        assert not thread.is_alive()


def slack_request(text="list", user="U1", stamp=None, **extra):
    stamp = str(int(time.time()) if stamp is None else stamp)
    body = urlencode(
        {
            "command": "/theoremgate",
            "team_id": "W1",
            "channel_id": "C1",
            "user_id": user,
            "text": text,
            **extra,
        }
    ).encode()
    digest = hmac.new(
        b"synthetic-signing-secret",
        b"v0:" + stamp.encode() + b":" + body,
        hashlib.sha256,
    ).hexdigest()
    return body, {
        "X-Slack-Request-Timestamp": stamp,
        "X-Slack-Signature": "v0=" + digest,
        "Content-Type": "application/x-www-form-urlencoded",
    }


def test_slack_delivery_retry_survives_restart(integration_settings):
    body, headers = slack_request(f"create demo {SHA} Regression test")
    for _ in range(2):
        with TestClient(create_app(integration_settings)) as client:
            assert (
                client.post("/connectors/slack/commands", content=body, headers=headers).status_code
                == 200
            )
    tasks = Store(integration_settings.db_path).list_tasks("alpha")["items"]
    assert len(tasks) == 1
    assert tasks[0]["created_by"] == "alice"
    assert tasks[0]["test_checks"] == ["pytest"]


@pytest.mark.parametrize(
    "kwargs,status",
    [
        ({"user": "U2", "text": f"create demo {SHA} Denied"}, 403),
        ({"team_id": "OTHER"}, 403),
        ({"channel_id": "OTHER"}, 403),
        ({"stamp": int(time.time()) + 1000}, 401),
        ({"command": "/unexpected"}, 400),
        ({"text": f"create demo {SHA} " + "x" * 241}, 400),
    ],
)
def test_slack_negative_boundaries(integration_settings, kwargs, status):
    body, headers = slack_request(**kwargs)
    with TestClient(create_app(integration_settings)) as client:
        response = client.post("/connectors/slack/commands", content=body, headers=headers)
    assert response.status_code == status, response.text


def test_slack_cannot_read_other_team_task(integration_settings):
    task = Store(integration_settings.db_path).create_task(
        "beta", "Private title", "demo", SHA, "bob"
    )
    body, headers = slack_request("status " + task["id"])
    with TestClient(create_app(integration_settings)) as client:
        response = client.post("/connectors/slack/commands", content=body, headers=headers)
    assert response.status_code == 400
    assert "Private title" not in response.text


def test_slack_tampered_body_rejected(integration_settings):
    body, headers = slack_request()
    with TestClient(create_app(integration_settings)) as client:
        assert (
            client.post(
                "/connectors/slack/commands", content=body + b"x", headers=headers
            ).status_code
            == 401
        )


def test_slack_duplicate_bindings_rejected(integration_settings):
    integration_settings.slack["bindings"].append(integration_settings.slack["bindings"][0].copy())
    with pytest.raises(ValueError, match="duplicate"):
        create_app(integration_settings)


def process_claim(path, task_id, actor):
    try:
        Store(path).claim_task("alpha", task_id, actor, 1)
        return "won"
    except TheoremGateError as exc:
        return exc.code


def test_independent_processes_cannot_double_claim(tmp_path):
    import multiprocessing

    path = tmp_path / "process.db"
    task = Store(path).create_task("alpha", "Concurrent", "demo", SHA, "owner")
    with ProcessPoolExecutor(
        max_workers=3, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        results = list(
            pool.map(
                process_claim,
                [path] * 6,
                [task["id"]] * 6,
                [f"worker-{i}" for i in range(6)],
            )
        )
    assert results.count("won") == 1
    assert results.count("stale_version") == 5


async def test_mcp_subprocess_to_real_http_service(live_server):
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "theoremgate.mcp_server"],
        env={
            "THEOREMGATE_URL": live_server,
            "THEOREMGATE_TOKEN": TOKEN,
            "PATH": os.environ.get("PATH", ""),
        },
    )
    async with stdio_client(parameters) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {tool.name for tool in tools.tools}
            assert {"theoremgate_create", "theoremgate_claim", "theoremgate_submit"} <= names
            assert not any("verif" in name or "evidence" in name for name in names)
            response = await session.call_tool(
                "theoremgate_create",
                {
                    "team": "alpha",
                    "title": "MCP integration",
                    "repository": "demo",
                    "base_revision": SHA,
                },
            )
            assert not response.isError
            task = json.loads(response.content[0].text)
            claimed = await session.call_tool(
                "theoremgate_claim",
                {"team": "alpha", "task_id": task["id"], "expected_version": 1},
            )
            assert not claimed.isError
            lease = json.loads(claimed.content[0].text)
            submitted = await session.call_tool(
                "theoremgate_submit",
                {
                    "team": "alpha",
                    "task_id": task["id"],
                    "expected_version": lease["version"],
                    "lease_token": lease["lease_token"],
                    "revision": "b" * 40,
                    "summary": "Test proposal",
                },
            )
            assert not submitted.isError
            assert json.loads(submitted.content[0].text)["state"] == "awaiting_verification"
            denied = await session.call_tool("theoremgate_list", {"team": "beta"})
            assert denied.isError
    with httpx.Client(base_url=live_server, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        assert client.get("/v1/teams/alpha/tasks").json()["tasks"][0]["release_authorized"] is False
