"""Remote MCP endpoint used by Claude Tag: real SDK client over Streamable HTTP."""

import asyncio
import hashlib
import json

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from test_integration import SHA, TOKEN

AGENT_TOKEN = "synthetic-agent-identity-token-for-claude-tag"


def add_agent(settings):
    settings.tokens.append(
        {
            "actor": "claude-tag",
            "role": "worker",
            "kind": "agent",
            "teams": ["alpha"],
            "token_sha256": hashlib.sha256(AGENT_TOKEN.encode()).hexdigest(),
        }
    )


def rpc(url, token, method, params=None, request_id=1):
    body = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        body["params"] = params
    return httpx.post(
        f"{url}/mcp",
        json=body,
        headers={"Authorization": f"Bearer {token}"} if token else {},
        timeout=10,
    )


def test_remote_mcp_requires_bearer_identity(live_server):
    assert rpc(live_server, None, "tools/list").status_code == 401
    assert rpc(live_server, "x" * 40, "tools/list").status_code == 401
    assert httpx.get(f"{live_server}/mcp").status_code == 405
    bad = httpx.post(
        f"{live_server}/mcp",
        content=b"not json",
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert bad.status_code == 400
    unknown = rpc(live_server, TOKEN, "resources/list")
    assert unknown.json()["error"]["code"] == -32601
    notification = httpx.post(
        f"{url(live_server)}",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers={"Authorization": f"Bearer {TOKEN}"},
    )
    assert notification.status_code == 202


def url(base):
    return f"{base}/mcp"


def test_remote_mcp_full_worker_loop_with_sdk_client(live_server, integration_settings):
    add_agent(integration_settings)

    async def run():
        async with streamablehttp_client(
            url(live_server), headers={"Authorization": f"Bearer {TOKEN}"}
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                assert init.serverInfo.name == "theoremgate"
                assert "theoremgate_brief" in init.instructions
                names = {t.name for t in (await session.list_tools()).tools}
                assert {"theoremgate_next", "theoremgate_brief", "theoremgate_note"} <= names
                assert not any("evidence" in n or "review" in n for n in names)
                created = await session.call_tool(
                    "theoremgate_create",
                    {
                        "team": "alpha",
                        "title": "Remote MCP regression",
                        "repository": "demo",
                        "base_revision": SHA,
                        "tags": ["claude:ready", "gen:current"],
                    },
                )
                assert not created.isError, created.content
                task = created.structuredContent
                assert task["tags"] == ["claude:ready", "gen:current"]
                brief = await session.call_tool(
                    "theoremgate_brief", {"team": "alpha", "task_id": task["id"]}
                )
                assert "Definition of done" in brief.structuredContent["prompt"]
                assert brief.structuredContent["slack_mention"].startswith("@Claude")
                claimed = await session.call_tool(
                    "theoremgate_claim",
                    {"team": "alpha", "task_id": task["id"], "expected_version": 1},
                )
                lease = claimed.structuredContent
                note = await session.call_tool(
                    "theoremgate_note",
                    {
                        "team": "alpha",
                        "task_id": task["id"],
                        "kind": "progress",
                        "text": "Added failing regression test.",
                    },
                )
                assert note.structuredContent["notes"][-1]["actor"] == "alice"
                submitted = await session.call_tool(
                    "theoremgate_submit",
                    {
                        "team": "alpha",
                        "task_id": task["id"],
                        "expected_version": lease["version"],
                        "lease_token": lease["lease_token"],
                        "revision": "c" * 40,
                        "summary": "Regression test and minimal fix.",
                    },
                )
                assert submitted.structuredContent["state"] == "awaiting_verification"
                denied = await session.call_tool("theoremgate_list", {"team": "beta"})
                assert denied.isError
                invalid = await session.call_tool(
                    "theoremgate_get", {"team": "alpha", "task_id": "x", "extra": 1}
                )
                assert invalid.structuredContent["error"]["code"] == "SCHEMA_INVALID"
                return task["id"]

    task_id = asyncio.run(run())
    with httpx.Client(base_url=live_server, headers={"Authorization": f"Bearer {TOKEN}"}) as client:
        stored = client.get(f"/v1/teams/alpha/tasks/{task_id}").json()
        assert stored["notes"][0]["text"] == "Added failing regression test."
        assert stored["release_authorized"] is False


def test_agent_identity_only_sees_claude_ready_and_never_human_only(
    live_server, integration_settings
):
    add_agent(integration_settings)
    human = httpx.Client(base_url=live_server, headers={"Authorization": f"Bearer {TOKEN}"})
    human_only = human.post(
        "/v1/teams/alpha/tasks",
        json={
            "title": "Sensitive migration",
            "repository": "demo",
            "base_revision": SHA,
            "tags": ["claude:human-only"],
        },
    ).json()
    assisted = human.post(
        "/v1/teams/alpha/tasks",
        json={
            "title": "Assist",
            "repository": "demo",
            "base_revision": SHA,
            "tags": ["claude:assist"],
        },
    ).json()
    ready = human.post(
        "/v1/teams/alpha/tasks",
        json={
            "title": "Ready",
            "repository": "demo",
            "base_revision": SHA,
            "tags": ["claude:ready"],
        },
    ).json()
    result = rpc(
        live_server,
        AGENT_TOKEN,
        "tools/call",
        {"name": "theoremgate_next", "arguments": {"team": "alpha"}},
    ).json()["result"]["structuredContent"]
    assert result["task"]["id"] == ready["id"]
    forbidden = rpc(
        live_server,
        AGENT_TOKEN,
        "tools/call",
        {
            "name": "theoremgate_claim",
            "arguments": {
                "team": "alpha",
                "task_id": human_only["id"],
                "expected_version": 1,
            },
        },
    ).json()["result"]
    assert forbidden["isError"]
    assert forbidden["structuredContent"]["error"]["code"] == "AGENT_CLAIM_FORBIDDEN"
    allowed = rpc(
        live_server,
        AGENT_TOKEN,
        "tools/call",
        {
            "name": "theoremgate_claim",
            "arguments": {
                "team": "alpha",
                "task_id": assisted["id"],
                "expected_version": 1,
            },
        },
    ).json()["result"]
    assert not allowed["isError"]
    assert allowed["structuredContent"]["claimed_by_kind"] == "agent"
    # A person can still claim the human-only task through the same path.
    assert (
        human.post(
            f"/v1/teams/alpha/tasks/{human_only['id']}/claim",
            json={"expected_version": 1},
        ).status_code
        == 200
    )
    me = json.loads(human.get("/v1/me").text)
    assert me["kind"] == "human"
    human.close()
