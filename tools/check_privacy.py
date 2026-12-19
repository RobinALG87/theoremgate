#!/usr/bin/env python3
"""Scan public-candidate files and paths for confined or personal markers.

This is a conservative publication aid, not a guarantee of privacy. Local
handover files, VCS data, virtual environments, and build output are excluded.
"""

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


# Runtime joins keep this scanner from matching its own source code, including
# after formatters normalize string literals.
def _join(*parts: str) -> str:
    return "".join(parts)


MARKERS = [
    _join("op", "us"),
    # Previous candidate identity must not leak into a future publication.
    _join("hand", "offgate"),
    _join("hand", "off-gate"),
    _join("hand", "off gate"),
    _join("har", "ness"),
    _join("Hel", "seID"),
    _join("Förs", "äkringskassan"),
    _join("Norsk Hel", "senett"),
    _join("Customer", "sPortal"),
    _join("InternetTime", "Book"),
    _join("Plan", "meca"),
    _join("Conflu", "ence"),
    _join("Aeg", "is"),
    _join("Sent", "inel"),
    _join("est", "ate"),
    _join("clone the private rep", "ository"),
]
WORD_MARKERS = [
    _join("V", "7"),
    _join("V", "8"),
    _join("K", "PR"),
    _join("11", "77"),
    _join("N", "HN"),
    _join("C", "TO"),
    _join("P", "HI"),
    _join("pat", "ient"),
    _join("den", "tal"),
]
MARKER_RE = re.compile("|".join(re.escape(marker) for marker in MARKERS), re.IGNORECASE)
WORD_MARKER_RE = re.compile(
    r"\b(?:" + "|".join(re.escape(marker) for marker in WORD_MARKERS) + r")\b",
    re.IGNORECASE,
)
# Match the old short product marker except when it is part of GitHub.
LEGACY_SHORT_RE = re.compile(r"(?<!git)" + _join("h", "ub"), re.IGNORECASE)
USER_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[\\/](?:Users|Documents and Settings)[\\/][^\s/\\]+"
    r"|/(?:home|Users)/[^\s/]+)"
)
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
ALLOWED_EMAIL_DOMAINS = {
    "users.noreply.github.com",
    "example.com",
    "example.org",
    "example.net",
    "example.test",
    "example.invalid",
}


def _allowed_email_domain(domain: str) -> bool:
    domain = domain.lower()
    return any(
        domain == allowed or domain.endswith(f".{allowed}") for allowed in ALLOWED_EMAIL_DOMAINS
    )


CONTENT_PATTERNS = (
    ("confined marker", MARKER_RE),
    ("confined term", WORD_MARKER_RE),
    ("legacy product marker", LEGACY_SHORT_RE),
    ("user path", USER_PATH_RE),
)


def findings_for(path: Path, text: str) -> list[str]:
    findings: list[str] = []
    rel = path.relative_to(ROOT).as_posix()
    for label, pattern in CONTENT_PATTERNS:
        for match in pattern.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            findings.append(f"{rel}:{line}: {label}: {match.group(0)!r}")
    for match in EMAIL_RE.finditer(text):
        if not _allowed_email_domain(match.group(1)):
            line = text.count("\n", 0, match.start()) + 1
            findings.append(f"{rel}:{line}: non-public email domain: {match.group(1)!r}")
    for _, pattern in CONTENT_PATTERNS:
        match = pattern.search(rel)
        if match:
            findings.append(f"{rel}: confined path marker: {match.group(0)!r}")
    return findings


def main() -> int:
    findings: list[str] = []
    scanned = 0
    for path in sorted(ROOT.rglob("*")):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(ROOT).parts):
            continue
        data = path.read_bytes()
        if b"\x00" in data[:4096]:
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            continue
        scanned += 1
        findings.extend(findings_for(path, text))
    if findings:
        print("Privacy scan failed:", file=sys.stderr)
        for finding in findings:
            print(f"  {finding}", file=sys.stderr)
        return 1
    print(
        f"Privacy scan passed: {scanned} text files; no confined markers, "
        "user paths, or non-public email domains found."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
