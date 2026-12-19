import tomllib
from pathlib import Path

from theoremgate import __version__
from theoremgate.clients import visualstudio_entry

ROOT = Path(__file__).resolve().parents[1]


def test_distribution_package_and_docker_versions_match():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    compose = (ROOT / "deploy" / "compose.easy.yaml").read_text(encoding="utf-8")
    assert project["project"]["version"] == __version__
    assert f"image: theoremgate:{__version__}" in compose
    assert (
        f"theoremgate:{__version__}"
        in visualstudio_entry("https://theoremgate.example.test")["args"]
    )
