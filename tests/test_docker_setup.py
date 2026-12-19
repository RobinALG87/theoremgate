import json
import tomllib
import zipfile

import pytest

from theoremgate.clients import ClientConflict, visualstudio_entry, write_client
from theoremgate.docker_setup import client_archive
from theoremgate.onboarding import OnboardingConflict


def test_archive_contains_distinct_client_configs_and_no_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("THEOREMGATE_TOKEN", "synthetic-secret-must-not-be-exported")
    path = tmp_path / "clients.zip"
    client_archive(path, "https://theoremgate.example.test")
    with zipfile.ZipFile(path) as archive:
        claude = json.loads(archive.read(".mcp.json"))
        assert claude["mcpServers"]["theoremgate"]["url"] == "https://theoremgate.example.test/mcp"
        codex = tomllib.loads(archive.read(".codex/config.toml").decode())
        assert codex["mcp_servers"]["theoremgate"]["bearer_token_env_var"] == "THEOREMGATE_TOKEN"
        vs = json.loads(archive.read(".vs/mcp.json"))
        assert vs["servers"]["theoremgate"]["command"] == "docker"
        vscode = json.loads(archive.read(".vscode/mcp.json"))
        assert vscode["inputs"][0]["password"] is True
        assert ".agents/skills/theoremgate-delivery/SKILL.md" in archive.namelist()
        assert ".github/copilot-instructions.md" in archive.namelist()
        for name in archive.namelist():
            assert "synthetic-secret-must-not-be-exported" not in archive.read(name).decode()
            assert not name.endswith(".token")
    client_archive(path, "https://new.example.test")
    with zipfile.ZipFile(path) as archive:
        assert b"https://new.example.test/mcp" in archive.read(".mcp.json")


def test_visualstudio_preserves_other_servers_and_refuses_conflict(tmp_path):
    path = tmp_path / ".vs/mcp.json"
    path.parent.mkdir()
    path.write_text(json.dumps({"servers": {"other": {"command": "other"}}}))
    write_client("visualstudio", tmp_path, "https://theoremgate.example.test", "theoremgate")
    assert "other" in json.loads(path.read_text())["servers"]
    before = path.read_bytes()
    with pytest.raises(ClientConflict):
        write_client("visualstudio", tmp_path, "https://different.example.test", "theoremgate")
    assert path.read_bytes() == before
    assert (
        write_client("visualstudio", tmp_path, "https://theoremgate.example.test", "theoremgate")[
            "changed"
        ]
        is False
    )


def test_visualstudio_docker_bridge_rewrites_only_loopback():
    assert (
        visualstudio_entry("http://localhost:8080")["args"][-1]
        == "http://host.docker.internal:8080"
    )
    assert (
        visualstudio_entry("https://theoremgate.example.test")["args"][-1]
        == "https://theoremgate.example.test"
    )


def test_invalid_url_does_not_replace_existing_archive(tmp_path):
    path = tmp_path / "clients.zip"
    path.write_bytes(b"previous")
    with pytest.raises(OnboardingConflict):
        client_archive(path, "file:///private")
    assert path.read_bytes() == b"previous"
