"""Locally owned skill templates shared by repository and Docker onboarding."""

from pathlib import Path


def plan_skills(directory: Path, team: str, repository: str) -> dict[Path, str]:
    planned = {}
    for template in sorted((Path(__file__).parent / "skills").glob("*/SKILL.md")):
        content = (
            template.read_text(encoding="utf-8")
            .replace("{{TEAM}}", team)
            .replace("{{REPOSITORY}}", repository)
        )
        for client in (".agents", ".claude"):
            target = directory / client / "skills" / template.parent.name / "SKILL.md"
            current = target
            while current != directory:
                if current.is_symlink():
                    raise ValueError("Refusing a symlink in skill installation path.")
                current = current.parent
            if target.exists() and target.read_text(encoding="utf-8") != content:
                raise ValueError(
                    f"Existing {template.parent.name} skill differs; review it before replacing."
                )
            if not target.exists():
                planned[target] = content
    if not any((Path(__file__).parent / "skills").glob("*/SKILL.md")):
        raise ValueError("Skill templates missing from installed package.")
    return planned
