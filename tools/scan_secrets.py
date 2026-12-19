#!/usr/bin/env python3
"""High-confidence secret and runtime-artifact scan for publication candidates."""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {
    ".git",
    ".venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "handoffs",
    "dist",
    "build",
    "htmlcov",
}
PATTERNS = {
    "private key": re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    "GitHub token": re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),
    "Slack token": re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    "AWS access key": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "Stripe live key": re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}\b"),
    "Google API key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
}
FORBIDDEN_NAMES = {".env", "admin.token"}
FORBIDDEN_SUFFIXES = {".token", ".db", ".sqlite", ".sqlite3", ".pfx", ".p12", ".key", ".pem"}


def main() -> int:
    findings: list[str] = []
    scanned = 0
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        rel_path = path.relative_to(ROOT)
        if any(part in SKIP_DIRS for part in rel_path.parts):
            continue
        rel = rel_path.as_posix()
        if path.name in FORBIDDEN_NAMES or path.suffix.lower() in FORBIDDEN_SUFFIXES:
            findings.append(f"{rel}: runtime or credential artifact must not be published")
            continue
        # Example configuration is explicitly named config-full.json; runtime
        # config.json files are forbidden everywhere except synthetic tests.
        if path.name == "config.json" and "tests" not in rel_path.parts:
            findings.append(f"{rel}: runtime configuration may contain credentials")
            continue
        data = path.read_bytes()
        if b"\x00" in data[:4096]:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        scanned += 1
        for label, pattern in PATTERNS.items():
            for match in pattern.finditer(text):
                line = text.count("\n", 0, match.start()) + 1
                findings.append(f"{rel}:{line}: possible {label}")
    if findings:
        print("Secret scan failed:", file=sys.stderr)
        for finding in findings:
            print(f"  {finding}", file=sys.stderr)
        return 1
    print(
        f"Secret scan passed: {scanned} text files; no high-confidence secret patterns or runtime credential artifacts found."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
