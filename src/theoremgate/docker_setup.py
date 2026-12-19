"""First-run Docker state plus a regenerated, secret-free onboarding archive."""

from __future__ import annotations

import os
import tempfile
import zipfile
from pathlib import Path

from .config import bootstrap
from .onboarding import guidance_block, onboard_repository, skill_document


def client_archive(destination: Path, url: str, *, team="theoremgate", repository="demo") -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        (root / "AGENTS.md").write_text("# TheoremGate task guidance\n", encoding="utf-8")
        onboard_repository(
            root,
            url,
            team,
            repository,
            transport="http",
            clients=("claude", "codex", "visualstudio", "vscode"),
        )
        skill = root / ".agents/skills/theoremgate-delivery/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(skill_document(team, repository), encoding="utf-8")
        copilot = root / ".github/copilot-instructions.md"
        copilot.parent.mkdir(parents=True)
        copilot.write_text(guidance_block(team, repository), encoding="utf-8")
        (root / "READ-ME-FIRST.md").write_text(
            "# Personal client setup\n\n"
            f"TheoremGate URL: {url}\n\n"
            f"These templates target team {team} and repository {repository}. "
            "Update the repository mapping for the actual task. Extract into a new "
            "folder and merge the selected client files into your project; never "
            "overwrite existing MCP servers or repository instructions.\n\n"
            "Claude: .mcp.json and CLAUDE.md. Codex: .codex/config.toml and "
            "AGENTS.md, plus .agents/skills. Visual Studio: .vs/mcp.json beside "
            "the solution and .github/copilot-instructions.md. VS Code: "
            ".vscode/mcp.json and .github/copilot-instructions.md.\n\n"
            "Claude, Codex and Visual Studio need THEOREMGATE_TOKEN in the client "
            "process environment. Use an individually assigned worker/agent "
            "credential, never the administrator token. VS Code prompts for it. "
            "Launch the editor from that environment; restarting only its chat "
            "may not refresh environment variables. Visual Studio also requires "
            "Docker with Linux containers and the same reviewed TheoremGate "
            "image version on the developer machine. Localhost is translated to "
            "host.docker.internal for that bridge; Docker networking must reach "
            "the host port. Remote clients need a reachable HTTPS theoremgate URL.\n\n"
            "Trust the project/server and enable MCP tools when prompted. Ask "
            "the AI to call theoremgate_teams, then theoremgate_brief for an assigned "
            "task. A configuration file does not prove an IDE session connected. "
            "If .mcp.json or .vscode/mcp.json already defines this server, avoid "
            "duplicate discovery in Visual Studio and select one definition.\n",
            encoding="utf-8",
        )
        staging = destination.with_suffix(".tmp")
        with zipfile.ZipFile(staging, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(root.rglob("*")):
                if path.is_file():
                    archive.write(path, path.relative_to(root).as_posix())
        staging.replace(destination)


def main() -> None:
    directory = Path("/data/state")
    if directory.exists():
        if not (directory / "config.json").is_file():
            raise SystemExit("Incomplete existing setup; no state overwritten.")
    else:
        bootstrap(directory, teams=["theoremgate"])
    client_archive(
        Path("/data/client-setup.zip"),
        os.environ.get("THEOREMGATE_PUBLIC_URL", "http://localhost:8080"),
        team=os.environ.get("THEOREMGATE_CLIENT_TEAM", "theoremgate"),
        repository=os.environ.get("THEOREMGATE_CLIENT_REPOSITORY", "demo"),
    )
    print("State retained; secret-free client setup ready at /data/client-setup.zip")


if __name__ == "__main__":
    main()
