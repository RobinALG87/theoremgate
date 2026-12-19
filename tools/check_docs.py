#!/usr/bin/env python3
"""Check relative Markdown links in public documentation."""

from __future__ import annotations

import re
import sys
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "__pycache__", "handoffs", "dist", "build", "htmlcov"}
LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)]+)\)")


def broken_links(document: Path) -> list[str]:
    text = document.read_text(encoding="utf-8")
    broken = []
    for match in LINK_RE.finditer(text):
        target = match.group(1).split()[0].strip("<>")
        if "://" in target or target.startswith(("#", "mailto:")):
            continue
        target = unquote(target.split("#", 1)[0])
        if not target:
            continue
        if not (document.parent / target).resolve().exists():
            line = text.count("\n", 0, match.start()) + 1
            broken.append(f"{document}:{line}: missing link target: {target}")
    return broken


def main() -> int:
    broken = []
    documents = 0
    for document in sorted(ROOT.rglob("*.md")):
        if any(part in SKIP_DIRS for part in document.relative_to(ROOT).parts):
            continue
        documents += 1
        broken.extend(broken_links(document))
    if broken:
        print("Documentation link check failed:", file=sys.stderr)
        for finding in broken:
            print(f"  {finding}", file=sys.stderr)
        return 1
    print(
        f"Documentation link check passed: {documents} Markdown files; all relative link targets exist."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
