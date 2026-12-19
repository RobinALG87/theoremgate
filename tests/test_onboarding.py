import json
import os
from pathlib import Path

import pytest

from theoremgate.onboarding import OnboardingConflict, onboard_repository


def test_onboarding_writes_guidance_and_valid_mcp_config_without_secret(tmp_path):
    result = onboard_repository(tmp_path, "https://theoremgate.test", "alpha", "demo")
    config = json.loads((tmp_path / ".mcp.json").read_text())
    assert result["changed"] is True
    assert config["mcpServers"]["theoremgate"]["type"] == "stdio"
    assert "THEOREMGATE_TOKEN" not in (tmp_path / ".mcp.json").read_text()
    assert "source revision" in (tmp_path / "CLAUDE.md").read_text().lower()
    assert config["mcpServers"]["theoremgate"]["command"] == "theoremgate-mcp"
    descriptor = json.loads((tmp_path / ".theoremgate/project.json").read_text())
    assert descriptor == {
        "schema_version": "1.1",
        "team": "alpha",
        "repository": "demo",
        "transport": "stdio",
    }
    skill = (tmp_path / ".claude/skills/theoremgate-delivery/SKILL.md").read_text()
    assert skill.startswith("---" + chr(10) + "name: theoremgate-delivery")
    assert "claude:human-only" in skill


def test_onboarding_http_transport_and_agents_md(tmp_path):
    (tmp_path / "AGENTS.md").write_text("# Rules" + chr(10), encoding="utf-8")
    result = onboard_repository(
        tmp_path, "https://theoremgate.test", "alpha", "demo", transport="http"
    )
    entry = json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]["theoremgate"]
    assert entry == {
        "type": "http",
        "url": "https://theoremgate.test/mcp",
        "headers": {"Authorization": "Bearer ${THEOREMGATE_TOKEN}"},
    }
    assert result["agents_changed"] is True
    agents = (tmp_path / "AGENTS.md").read_text()
    assert agents.startswith("# Rules") and "TheoremGate delivery" in agents
    again = onboard_repository(
        tmp_path, "https://theoremgate.test", "alpha", "demo", transport="http"
    )
    assert again["changed"] is False
    with pytest.raises(OnboardingConflict):
        onboard_repository(tmp_path, "https://theoremgate.test", "alpha", "demo")


def test_onboarding_is_idempotent_and_preserves_custom_config(tmp_path):
    onboard_repository(tmp_path, "https://theoremgate.test", "alpha", "demo")
    before = (tmp_path / ".mcp.json").read_text()
    second = onboard_repository(tmp_path, "https://theoremgate.test", "alpha", "demo")
    assert second["changed"] is False
    assert (tmp_path / ".mcp.json").read_text() == before
    custom = json.loads(before)
    custom["customServer"] = {"type": "stdio", "command": "custom"}
    (tmp_path / ".mcp.json").write_text(json.dumps(custom))
    onboard_repository(tmp_path, "https://theoremgate.test", "alpha", "demo")
    assert json.loads((tmp_path / ".mcp.json").read_text())["customServer"]["command"] == "custom"


def test_onboarding_refuses_conflicting_server_without_overwrite(tmp_path):
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"theoremgate": {"command": "other"}}})
    )
    with pytest.raises(OnboardingConflict):
        onboard_repository(tmp_path, "https://theoremgate.test", "alpha", "demo")
    assert (
        json.loads((tmp_path / ".mcp.json").read_text())["mcpServers"]["theoremgate"]["command"]
        == "other"
    )


def test_onboarding_rejects_changed_team_and_supports_dry_run(tmp_path):
    onboard_repository(tmp_path, "https://theoremgate.test", "alpha", "demo")
    with pytest.raises(OnboardingConflict):
        onboard_repository(tmp_path, "https://theoremgate.test", "beta", "demo")
    preview = onboard_repository(
        tmp_path / "preview", "http://127.0.0.1:8000", "alpha", "demo", dry_run=True
    )
    assert preview["dry_run"] is True
    assert not (tmp_path / "preview/.mcp.json").exists()


@pytest.mark.parametrize("url", ["http://theoremgate.test", "ftp://theoremgate.test", "not-a-url"])
def test_onboarding_rejects_non_loopback_urls(tmp_path, url):
    with pytest.raises(OnboardingConflict):
        onboard_repository(tmp_path, url, "alpha", "demo")


def test_client_conflict_does_not_leave_partial_core_files(tmp_path):
    codex = tmp_path / ".codex" / "config.toml"
    codex.parent.mkdir()
    codex.write_text('[mcp_servers.theoremgate]\ncommand = "other"\n', encoding="utf-8")

    with pytest.raises(OnboardingConflict):
        onboard_repository(
            tmp_path,
            "https://theoremgate.test",
            "alpha",
            "demo",
            clients=("codex",),
        )

    assert not (tmp_path / ".mcp.json").exists()
    assert not (tmp_path / "CLAUDE.md").exists()
    assert not (tmp_path / ".theoremgate" / "project.json").exists()


def test_write_failure_rolls_back_existing_and_new_files(tmp_path, monkeypatch):
    config_path = tmp_path / ".mcp.json"
    config_path.write_text('{"mcpServers": {}}\n', encoding="utf-8")
    agents_path = tmp_path / "AGENTS.md"
    agents_path.write_text("# Rules\n", encoding="utf-8")
    original_config = config_path.read_bytes()
    original_agents = agents_path.read_bytes()
    real_replace = os.replace
    failed = False

    def fail_agents_once(source, destination):
        nonlocal failed
        if not failed and Path(destination).name == "AGENTS.md":
            failed = True
            raise OSError("simulated write failure")
        real_replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_agents_once)
    with pytest.raises(OnboardingConflict, match="rolled back"):
        onboard_repository(tmp_path, "https://theoremgate.test", "alpha", "demo")

    assert failed is True
    assert config_path.read_bytes() == original_config
    assert agents_path.read_bytes() == original_agents
    assert not (tmp_path / ".theoremgate" / "project.json").exists()
    assert not (tmp_path / ".claude" / "skills" / "theoremgate-delivery" / "SKILL.md").exists()
