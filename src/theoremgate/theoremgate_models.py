"""Canonical, bounded context packet helpers."""

import hashlib
import json
import math
import re
from urllib.parse import urlsplit

CONTEXT_LIMIT = 48000
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
REVISION = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
_PROVENANCE_FIELDS = {
    "source_url",
    "source_version",
    "owner",
    "repositories",
    "next_review_at",
    "supersedes",
    "conflicts_with",
    "reuse",
}
_REUSE_FIELDS = {"repository_url", "revision", "paths", "concept", "limitations"}
KNOWLEDGE_ID = re.compile(r"knowledge-[a-f0-9]{32}")


def _https_reference(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 1000
        or "\\" in value
        or any(
            character.isspace() or ord(character) < 32 or ord(character) == 127
            for character in value
        )
    ):
        return False
    try:
        parsed = urlsplit(value)
        # Reading port forces urlsplit to validate malformed numeric ports.
        _ = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "https"
        and bool(parsed.hostname)
        and "@" not in parsed.netloc
        and not parsed.username
        and not parsed.password
        and not parsed.fragment
    )


def validate_provenance(value, repositories, document_id=None):
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - _PROVENANCE_FIELDS:
        raise ValueError("invalid provenance")
    if not {"source_url", "source_version", "owner", "repositories"}.issubset(value):
        raise ValueError("invalid provenance")
    if (
        not _https_reference(value["source_url"])
        or not isinstance(value["source_version"], str)
        or not value["source_version"].strip()
        or len(value["source_version"]) > 120
        or not isinstance(value["owner"], str)
        or not IDENTIFIER.fullmatch(value["owner"])
    ):
        raise ValueError("invalid provenance")
    applicable = value["repositories"]
    if (
        not isinstance(applicable, list)
        or not applicable
        or len(applicable) > 32
        or any(not isinstance(item, str) or item not in repositories for item in applicable)
        or len(set(applicable)) != len(applicable)
    ):
        raise ValueError("invalid provenance")
    review = value.get("next_review_at")
    if review is not None and (
        isinstance(review, bool)
        or not isinstance(review, (int, float))
        or not math.isfinite(review)
        or review <= 0
    ):
        raise ValueError("invalid provenance")
    for key in ("supersedes", "conflicts_with"):
        items = value.get(key, [])
        if (
            not isinstance(items, list)
            or len(items) > 16
            or any(
                not isinstance(item, str) or not KNOWLEDGE_ID.fullmatch(item) or item == document_id
                for item in items
            )
        ):
            raise ValueError("invalid provenance")
    reuse = value.get("reuse", [])
    if not isinstance(reuse, list) or len(reuse) > 16:
        raise ValueError("invalid provenance")
    for item in reuse:
        if not isinstance(item, dict) or set(item) != _REUSE_FIELDS:
            raise ValueError("invalid provenance")
        url = item["repository_url"]
        paths = item["paths"]
        if (
            not _https_reference(url)
            or not isinstance(item["revision"], str)
            or not REVISION.fullmatch(item["revision"])
            or not isinstance(paths, list)
            or not paths
            or len(paths) > 32
            or any(
                not isinstance(path, str)
                or not path
                or len(path) > 500
                or path.startswith(("/", "\\\\"))
                or "\\" in path
                or ":" in path
                or any(part in {"", ".", ".."} for part in path.split("/"))
                for path in paths
            )
            or len(set(paths)) != len(paths)
            or any(
                not isinstance(item[key], str) or not item[key].strip() or len(item[key]) > 2000
                for key in ("concept", "limitations")
            )
        ):
            raise ValueError("invalid provenance")
    return value


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def bounded(packet):
    encoded = canonical(packet)
    if len(encoded) > CONTEXT_LIMIT:
        raise ValueError("context_budget_exceeded")
    return packet
