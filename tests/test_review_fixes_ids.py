"""Regression tests for identifier grammar parity across MCP, client and store.

Every test here failed on ``c05aae6`` before the corresponding fix.
"""

from pathlib import Path

import pytest
import yaml

from theoremgate.client import TheoremGateClient, TheoremGateClientError
from theoremgate.mcp_tools import VALIDATORS


def _errors(tool: str, arguments: dict) -> list:
    return list(VALIDATORS[tool].iter_errors(arguments))


@pytest.mark.parametrize("bad", ["task-1\n", "alpha\n"])
def test_mcp_schemas_reject_trailing_newline_identifiers(bad):
    assert _errors("theoremgate_get", {"team": "alpha", "task_id": bad})
    assert _errors("theoremgate_get", {"team": bad, "task_id": "task-1"})


def test_mcp_schema_reserves_task_route_names():
    assert _errors("theoremgate_get", {"team": "alpha", "task_id": "next"})
    assert not _errors("theoremgate_get", {"team": "alpha", "task_id": "task-1"})


def test_client_never_sends_reserved_task_id_to_the_queue_route():
    client = TheoremGateClient("https://theoremgate.example.invalid", "x" * 40)
    with pytest.raises(TheoremGateClientError):
        client.get_task("alpha", "next")


@pytest.mark.parametrize(
    ("tool", "field", "legacy_id"),
    [
        ("theoremgate_knowledge_get", "document_id", "knowledge-synthetic-000"),
        ("theoremgate_catalog_get", "entry_id", "catalog-synthetic-00"),
    ],
)
def test_mcp_accepts_legacy_noncanonical_store_ids(tool, field, legacy_id):
    arguments = {field: legacy_id}
    if tool.startswith("theoremgate_knowledge"):
        arguments["team"] = "alpha"
    assert not _errors(tool, arguments)
    arguments[field] = legacy_id + "\n"
    assert _errors(tool, arguments)


# --- L7: CI smoke selects one interpreter explicitly; Docker base image is updated ------


def test_ci_wheel_smoke_selects_interpreter_and_checks_install_and_cli():
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    steps = [s for job in workflow["jobs"].values() for s in job.get("steps", [])]
    smoke = next(s for s in steps if s.get("name") == "Smoke-test non-editable wheel install")
    script = smoke["run"]
    assert "uv pip install --python .wheel-smoke-venv dist/*.whl" in script
    assert "'site-packages' in theoremgate.__file__" in script
    assert '"$PY" -m theoremgate.cli --help' in script
    # One interpreter is chosen up front instead of a failing probe on Windows.
    assert "||" not in script
    dependabot = yaml.safe_load((root / ".github/dependabot.yml").read_text(encoding="utf-8"))
    assert {"github-actions", "uv", "docker"} <= {
        u["package-ecosystem"] for u in dependabot["updates"]
    }
