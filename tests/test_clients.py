"""Multi-client onboarding, argument-driven stdio adapter and default team."""

import asyncio
import json
import sys
import tomllib
from datetime import timedelta

import httpx
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from test_integration import SHA, TOKEN

from theoremgate.client import TheoremGateClient
from theoremgate.mcp_server import parser, resolve
from theoremgate.mcp_tools import SCHEMAS
from theoremgate.onboarding import OnboardingConflict, onboard_repository

URL = "https://theoremgate.test"


def test_team_is_optional_in_every_tool_schema():
    for name, schema in SCHEMAS.items():
        assert "team" not in schema["required"]
        if "team" in schema["properties"]:
            continue
        assert name in {
            "theoremgate_teams",
            "theoremgate_catalog_search",
            "theoremgate_catalog_get",
        }


def test_all_clients_written_without_secrets(tmp_path):
    result = onboard_repository(
        tmp_path,
        URL,
        "alpha",
        "demo",
        clients=("claude", "vscode", "codex", "junie", "jetbrains"),
    )
    assert result["changed"] is True
    assert {c["client"] for c in result["clients"]} == {
        "vscode",
        "codex",
        "junie",
        "jetbrains",
    }
    vscode = json.loads((tmp_path / ".vscode/mcp.json").read_text())
    assert vscode["servers"]["theoremgate"]["env"]["THEOREMGATE_TOKEN"] == (
        "${input:theoremgate-token}"
    )
    assert vscode["inputs"][0]["password"] is True
    junie = json.loads((tmp_path / ".junie/mcp/mcp.json").read_text())
    assert junie["mcpServers"]["theoremgate"]["args"] == [
        "--url",
        URL,
        "--token-file",
        "~/.theoremgate/alpha.token",
    ]
    jetbrains = json.loads((tmp_path / ".theoremgate/jetbrains-ai-assistant.json").read_text())
    assert jetbrains["mcpServers"]["theoremgate"]["command"] == "theoremgate-mcp"
    codex = tomllib.loads((tmp_path / ".codex/config.toml").read_text())
    assert codex["mcp_servers"]["theoremgate"]["command"] == "theoremgate-mcp"
    # Only placeholders or private file paths may refer to the token.
    for path in tmp_path.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            for line in text.splitlines():
                if "THEOREMGATE_TOKEN" in line or "Bearer" in line:
                    assert "${" in line or "bearer_token_env_var" in line, line
    again = onboard_repository(
        tmp_path,
        URL,
        "alpha",
        "demo",
        clients=("claude", "vscode", "codex", "junie", "jetbrains"),
    )
    assert again["changed"] is False


def test_clients_extend_existing_files_and_refuse_conflicts(tmp_path):
    (tmp_path / ".vscode").mkdir()
    (tmp_path / ".vscode/mcp.json").write_text(
        json.dumps({"servers": {"other": {"type": "http", "url": "https://x/mcp"}}})
    )
    (tmp_path / ".codex").mkdir()
    (tmp_path / ".codex/config.toml").write_text('model = "gpt-5"\n')
    onboard_repository(
        tmp_path, URL, "alpha", "demo", clients=("vscode", "codex"), transport="http"
    )
    vscode = json.loads((tmp_path / ".vscode/mcp.json").read_text())
    assert set(vscode["servers"]) == {"other", "theoremgate"}
    assert vscode["servers"]["theoremgate"]["headers"]["Authorization"] == (
        "Bearer ${input:theoremgate-token}"
    )
    codex = tomllib.loads((tmp_path / ".codex/config.toml").read_text())
    assert codex["model"] == "gpt-5"
    assert codex["mcp_servers"]["theoremgate"]["bearer_token_env_var"] == ("THEOREMGATE_TOKEN")
    with pytest.raises(OnboardingConflict):
        onboard_repository(tmp_path, URL, "alpha", "demo", clients=("codex",))
    with pytest.raises(OnboardingConflict):
        onboard_repository(tmp_path, URL, "alpha", "demo", clients=("nonsense",))
    preview = onboard_repository(
        tmp_path / "new", URL, "alpha", "demo", clients=("junie",), dry_run=True
    )
    assert preview["clients"][0]["changed"] is True
    assert not (tmp_path / "new/.junie").exists()


def test_adapter_reads_token_file_and_refuses_symlink(tmp_path, monkeypatch):
    monkeypatch.delenv("THEOREMGATE_TOKEN", raising=False)
    monkeypatch.delenv("THEOREMGATE_URL", raising=False)
    token_file = tmp_path / "alpha.token"
    token_file.write_text("file-token\n")
    url, token, team = resolve(
        parser().parse_args(["--url", URL, "--token-file", str(token_file), "--team", "alpha"])
    )
    assert (url, token, team) == (URL, "file-token", "alpha")
    with pytest.raises(RuntimeError):
        resolve(parser().parse_args(["--url", URL]))
    monkeypatch.setenv("THEOREMGATE_URL", URL)
    monkeypatch.setenv("THEOREMGATE_TOKEN", "env-token")
    assert resolve(parser().parse_args([]))[1] == "env-token"


def test_client_default_team_resolution():
    def handler(request):
        return httpx.Response(200, json={"teams": ["alpha"]})

    single = TheoremGateClient(URL, "x" * 40, transport=httpx.MockTransport(handler))
    assert single.default_team() == "alpha"
    assert single.default_team() == "alpha"  # cached

    def many(request):
        return httpx.Response(200, json={"teams": ["alpha", "beta"]})

    ambiguous = TheoremGateClient(URL, "x" * 40, transport=httpx.MockTransport(many))
    assert ambiguous.default_team() is None
    pinned = TheoremGateClient(URL, "x" * 40, transport=httpx.MockTransport(many), team="beta")
    assert pinned.default_team() == "beta"


def test_stdio_adapter_with_arguments_omits_team(live_server, tmp_path):
    token_file = tmp_path / "alpha.token"
    token_file.write_text(TOKEN + "\n")

    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "theoremgate.mcp_server",
                "--url",
                live_server,
                "--token-file",
                str(token_file),
            ],
            env={"PATH": ""},
        )
        async with stdio_client(params) as (read, write):
            async with ClientSession(
                read, write, read_timeout_seconds=timedelta(seconds=20)
            ) as session:
                await session.initialize()
                created = await session.call_tool(
                    "theoremgate_create",
                    {
                        "title": "No team given",
                        "repository": "demo",
                        "base_revision": SHA,
                    },
                )
                assert not created.isError, created.content
                assert created.structuredContent["team"] == "alpha"
                listed = await session.call_tool("theoremgate_list", {})
                assert not listed.isError
                assert listed.structuredContent["tasks"][0]["title"] == "No team given"

    asyncio.run(run())


def test_remote_mcp_rejects_omitted_team_for_multi_team_identity(live_server, integration_settings):
    integration_settings.tokens[0]["teams"] = ["alpha", "beta"]
    response = httpx.post(
        f"{live_server}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "theoremgate_list", "arguments": {}},
        },
        headers={"Authorization": f"Bearer {TOKEN}"},
    ).json()["result"]
    assert response["isError"]
    assert response["structuredContent"]["error"]["code"] == "TEAM_REQUIRED"
