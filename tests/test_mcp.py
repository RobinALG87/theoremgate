import asyncio
import sys
from datetime import timedelta

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def _roundtrip():
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "theoremgate.mcp_server"],
        env={"THEOREMGATE_URL": "http://127.0.0.1:9", "THEOREMGATE_TOKEN": "test-token"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(
            read, write, read_timeout_seconds=timedelta(seconds=10)
        ) as session:
            await session.initialize()
            tools = (await session.list_tools()).tools
            assert {tool.name for tool in tools} == {
                "theoremgate_list",
                "theoremgate_get",
                "theoremgate_create",
                "theoremgate_claim",
                "theoremgate_heartbeat",
                "theoremgate_submit",
                "theoremgate_knowledge_search",
                "theoremgate_knowledge_get",
                "theoremgate_next",
                "theoremgate_brief",
                "theoremgate_note",
                "theoremgate_tag",
                "theoremgate_metrics",
                "theoremgate_teams",
                "theoremgate_release",
                "theoremgate_archive",
                "theoremgate_details",
                "theoremgate_catalog_search",
                "theoremgate_catalog_get",
                "theoremgate_context",
                "theoremgate_context_history",
                "theoremgate_context_get",
                "theoremgate_attempts",
                "theoremgate_handovers",
                "theoremgate_handover",
                "theoremgate_resume",
                "theoremgate_eligibility",
                "theoremgate_changes",
                "theoremgate_change_get",
                "theoremgate_change_history",
                "theoremgate_change_save",
                "theoremgate_work_item_get",
                "theoremgate_work_item_refresh",
            }
            assert all(
                "verif" not in t.name and "review" not in t.name and "evidence" not in t.name
                for t in tools
            )
            invalid = await session.call_tool(
                "theoremgate_get", {"team": "alpha", "task_id": "x", "unexpected": True}
            )
            assert (
                invalid.isError and invalid.structuredContent["error"]["code"] == "SCHEMA_INVALID"
            )


def test_real_mcp_stdio_exposes_worker_tools_only():
    asyncio.run(_roundtrip())
