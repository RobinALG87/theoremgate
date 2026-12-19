import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"


def test_json_examples_parse_and_use_unique_placeholders():
    for path in EXAMPLES.rglob("*.json"):
        json.loads(path.read_text(encoding="utf-8"))
    for name in ("config-full.json", "config-with-agent-and-notifications.json"):
        config = json.loads((EXAMPLES / name).read_text(encoding="utf-8"))
        hashes = [record["token_sha256"] for record in config["tokens"]]
        assert len(hashes) == len(set(hashes))


def test_example_skill_references_are_packaged():
    config = json.loads((EXAMPLES / "config-full.json").read_text(encoding="utf-8"))
    for policy in config["repositories"].values():
        for skill in policy.get("skills", []):
            assert (ROOT / "src" / "theoremgate" / "skills" / skill / "SKILL.md").is_file()


def test_catalog_seed_is_explicitly_synthetic():
    entries = json.loads((EXAMPLES / "catalog-seed.json").read_text(encoding="utf-8"))
    assert entries
    for entry in entries:
        assert entry["_comment"].startswith("Synthetic example")
        assert entry["ado"]["organization"] == "example-org"
        assert "Synthetic fixture" in entry["source_note"]


def test_azure_templates_parse_and_use_supported_verifier_interface():
    paths = sorted((EXAMPLES / "azure-pipelines").glob("*.yml"))
    assert {path.name for path in paths} == {"verify-python.yml", "verify-dotnet9.yml"}
    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert isinstance(yaml.safe_load(text), dict)
        assert "persistCredentials: false" in text
        assert "THEOREMGATE_PROFILE_PATH" in text
        assert "theoremgate-verify" in text
        assert "pip install theoremgate-verify" not in text
        assert '-- "$THEOREMGATE_URL"' not in text
