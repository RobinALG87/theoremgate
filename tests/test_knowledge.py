from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient
from test_service import headers

from theoremgate.api import create_app


def test_published_knowledge_through_real_mcp(live_server, integration_settings):
    import asyncio
    import sys

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from test_integration import TOKEN

    from theoremgate.store import Store

    store = Store(integration_settings.db_path)
    published = store.save_knowledge("alpha", "reviewer", "admin", document(status="published"))
    draft = store.save_knowledge("alpha", "alice", "worker", document())

    async def read():
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["-m", "theoremgate.mcp_server"],
            env={"THEOREMGATE_URL": live_server, "THEOREMGATE_TOKEN": TOKEN},
        )
        async with stdio_client(parameters) as (incoming, outgoing):
            async with ClientSession(incoming, outgoing) as session:
                await session.initialize()
                found = await session.call_tool(
                    "theoremgate_knowledge_search", {"team": "alpha", "query": "acceptance"}
                )
                assert not found.isError
                assert [d["id"] for d in found.structuredContent["documents"]] == [published["id"]]
                result = await session.call_tool(
                    "theoremgate_knowledge_get",
                    {"team": "alpha", "document_id": published["id"]},
                )
                assert result.structuredContent["document"]["version"] == 1
                assert "history" not in result.structuredContent["document"]
                rejected = await session.call_tool(
                    "theoremgate_knowledge_get",
                    {"team": "alpha", "document_id": draft["id"]},
                )
                assert rejected.isError
                denied = await session.call_tool("theoremgate_knowledge_search", {"team": "beta"})
                assert denied.isError

    asyncio.run(read())


def document(**overrides):
    return {
        "title": "Shared delivery method",
        "kind": "standard",
        "content": "Review the acceptance example before implementation.",
        "source_note": "Team proposal, not a claim about local product code.",
        "status": "draft",
        **overrides,
    }


PATH = "/v1/teams/alpha/knowledge"


def test_knowledge_roles_publication_and_team_isolation(client):
    assert client.get(PATH).status_code == 401
    assert client.post(PATH, headers=headers("reader"), json=document()).status_code == 403
    assert (
        client.post(PATH, headers=headers(), json=document(status="published")).status_code == 403
    )
    created = client.post(PATH, headers=headers(), json=document())
    assert created.status_code == 201
    item = created.json()
    assert client.get(PATH + "?status=published", headers=headers()).json()["documents"] == []
    assert client.get(PATH, headers=headers("bob")).status_code == 403
    assert (
        client.get(f"/v1/teams/beta/knowledge/{item['id']}", headers=headers("bob")).status_code
        == 404
    )
    url = f"{PATH}/{item['id']}"
    body = document(status="published", expected_version=1)
    published = client.post(url, headers=headers("admin"), json=body)
    assert published.status_code == 200
    assert published.json()["version"] == 2
    assert client.post(url, headers=headers(), json=document(expected_version=2)).status_code == 403
    assert client.post(url, headers=headers("admin"), json=body).status_code == 409
    found = client.get(PATH + "?status=published&q=acceptance", headers=headers("reader")).json()
    assert len(found["documents"]) == 1
    history = client.get(url, headers=headers()).json()["history"]
    assert [entry["version"] for entry in history] == [2, 1]
    assert history[0]["actor"] == "admin" and history[1]["actor"] == "alice"
    assert history[1]["status"] == "draft"


def test_concurrent_knowledge_edits_preserve_one_winner_and_history(settings):
    app = create_app(settings)
    with TestClient(app) as first:
        item = first.post(PATH, headers=headers(), json=document()).json()

    def edit(title):
        with TestClient(app) as peer:
            return peer.post(
                f"{PATH}/{item['id']}",
                headers=headers(),
                json=document(title=title, expected_version=1),
            ).status_code

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(edit, ["First edit", "Second edit"])) == [200, 409]
    with TestClient(create_app(settings)) as restarted:
        saved = restarted.get(f"{PATH}/{item['id']}", headers=headers()).json()
        assert saved["version"] == 2 and len(saved["history"]) == 2


def test_knowledge_rejects_unknown_fields_and_blank_content(client):
    assert client.post(PATH, headers=headers(), json=document(content="  ")).status_code == 422
    assert (
        client.post(
            PATH, headers=headers(), json=document(local_source_path="X:/private")
        ).status_code
        == 422
    )
