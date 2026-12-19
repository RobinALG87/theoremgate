"""Real stdio and remote clients share a portable handover."""

import asyncio
import hashlib
import sys
from datetime import timedelta

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamablehttp_client
from test_integration import SHA, TOKEN


def test_stdio_handover_resumed_by_second_remote_identity(live_server, integration_settings):
    second = "synthetic-second-worker-theoremgate-token-0002"
    integration_settings.tokens.append(
        {
            "actor": "alex",
            "role": "worker",
            "kind": "human",
            "teams": ["alpha"],
            "token_sha256": hashlib.sha256(second.encode()).hexdigest(),
        }
    )

    async def call(session, name, arguments):
        response = await session.call_tool(name, arguments)
        assert not response.isError, response.content
        return response.structuredContent

    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "theoremgate.mcp_server"],
            env={
                "THEOREMGATE_URL": live_server,
                "THEOREMGATE_TOKEN": TOKEN,
                "THEOREMGATE_TEAM": "alpha",
            },
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(
                read, write, read_timeout_seconds=timedelta(seconds=20)
            ) as session:
                await session.initialize()
                task = await call(
                    session,
                    "theoremgate_create",
                    {
                        "title": "Portable work",
                        "repository": "demo",
                        "base_revision": SHA,
                    },
                )
                args = {"task_id": task["id"]}
                receipt = await call(session, "theoremgate_context", {**args, "persist": True})
                claim = await call(
                    session,
                    "theoremgate_claim",
                    {**args, "expected_version": task["version"]},
                )
                await call(
                    session,
                    "theoremgate_handover",
                    {
                        **args,
                        "expected_version": claim["version"],
                        "lease_token": claim["lease_token"],
                        "release_claim": True,
                        "content": {
                            "revision": SHA,
                            "recovery_url": "https://example.test/commit/" + SHA,
                            "completed": ["Outlined change"],
                            "remaining": ["Implement tests"],
                            "next_action": "Implement tests",
                            "context_id": receipt["id"],
                        },
                    },
                )
        async with streamablehttp_client(
            live_server + "/mcp", headers={"Authorization": "Bearer " + second}
        ) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                handovers = await call(session, "theoremgate_handovers", args)
                assert handovers["items"][0]["next_action"] == "Implement tests"
                assessment = await call(
                    session, "theoremgate_resume", {**args, "observed_revision": SHA}
                )
                assert assessment["assessment_only"]
                assert assessment["ready"] is False  # no configured environment
                assert (await call(session, "theoremgate_attempts", args))["items"][0][
                    "claimed_by"
                ] == "alice"
                history = await call(session, "theoremgate_context_history", args)
                assert history["items"][0]["id"] == receipt["id"]
                saved = await call(
                    session,
                    "theoremgate_context_get",
                    {**args, "context_id": receipt["id"]},
                )
                assert saved["recorded_digest"] == receipt["digest"]
                change = await call(
                    session,
                    "theoremgate_change_save",
                    {
                        "content": {
                            "title": "Shared behavior",
                            "owner": "alex",
                            "targets": [
                                {
                                    "product": "shared",
                                    "repository": "demo",
                                    "disposition": "required",
                                    "task_id": task["id"],
                                }
                            ],
                        }
                    },
                )
                assert change["release_authorized"] is False
                assert (await call(session, "theoremgate_change_get", {"change_id": change["id"]}))[
                    "id"
                ] == change["id"]
                bad = await session.call_tool("theoremgate_context", {**args, "persist": "true"})
                assert bad.isError and bad.structuredContent["error"]["code"] == "SCHEMA_INVALID"
                foreign = await session.call_tool("theoremgate_attempts", {**args, "team": "beta"})
                assert foreign.isError
                forbidden = await session.call_tool("theoremgate_record_compatibility", {})
                assert (
                    forbidden.isError
                    and forbidden.structuredContent["error"]["code"] == "METHOD_NOT_EXPOSED"
                )

    asyncio.run(run())


def test_theoremgate_remote_rejects_missing_and_tampered_credentials(live_server):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "theoremgate_changes", "arguments": {"team": "alpha"}},
    }
    for headers in ({}, {"Authorization": "Bearer " + "x" * 40}):
        assert httpx.post(live_server + "/mcp", json=body, headers=headers).status_code == 401
