import zipfile

import pytest

from theoremgate.docker_setup import client_archive
from theoremgate.onboarding import OnboardingConflict, onboard_repository

NAMES = (
    "theoremgate-task-entry",
    "theoremgate-handover",
    "theoremgate-test-preparation",
    "theoremgate-knowledge-proposal",
)


def test_onboarding_installs_relevant_skills_for_both_clients(tmp_path):
    result = onboard_repository(tmp_path, "https://theoremgate.test", "delivery", "current-demo")
    assert result["changed"]
    for client in (".agents", ".claude"):
        for name in NAMES:
            text = (tmp_path / client / "skills" / name / "SKILL.md").read_text()
            assert f"name: {name}" in text
            assert "{{" not in text
            assert "delivery" in text and "current-demo" in text
    assert not onboard_repository(tmp_path, "https://theoremgate.test", "delivery", "current-demo")[
        "changed"
    ]


def test_custom_skill_is_not_overwritten_or_partially_onboarded(tmp_path):
    custom = tmp_path / ".agents/skills/theoremgate-task-entry/SKILL.md"
    custom.parent.mkdir(parents=True)
    custom.write_text("Custom team-owned instructions")
    with pytest.raises(OnboardingConflict):
        onboard_repository(tmp_path, "https://theoremgate.test", "delivery", "current-demo")
    assert custom.read_text() == "Custom team-owned instructions"
    assert not (tmp_path / ".mcp.json").exists()


def test_archive_uses_selected_team_repository_and_includes_test_workflow(tmp_path):
    archive = tmp_path / "setup.zip"
    client_archive(archive, "https://theoremgate.test", team="delivery", repository="legacy-demo")
    with zipfile.ZipFile(archive) as reader:
        entry = reader.read(".agents/skills/theoremgate-task-entry/SKILL.md").decode()
        assert "delivery" in entry and "legacy-demo" in entry
        assert "repository demo" not in reader.read("READ-ME-FIRST.md").decode()
        testing = reader.read(".agents/skills/theoremgate-test-preparation/SKILL.md").decode()
        assert "not run" in testing
        assert "legacy" in testing and "current" in testing
