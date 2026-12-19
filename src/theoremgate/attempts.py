"""SQLite helpers for durable task attempts and structured handovers."""

import json
import re
import uuid
from typing import Any
from urllib.parse import urlsplit

REVISION = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
DIGEST = re.compile(r"[a-f0-9]{64}")
HANDOVER_FIELDS = {
    "revision",
    "recovery_url",
    "completed",
    "remaining",
    "blockers",
    "decisions",
    "next_action",
    "context_id",
    "environment_digest",
}


def latest_attempt(conn, team, task_id):
    row = conn.execute(
        "SELECT body FROM attempts WHERE team=? AND task_id=? ORDER BY attempt_no DESC LIMIT 1",
        (team, task_id),
    ).fetchone()
    return json.loads(row["body"]) if row else None


def save_attempt(conn, team, task_id, attempt):
    conn.execute(
        "UPDATE attempts SET body=? WHERE team=? AND task_id=? AND attempt_no=?",
        (json.dumps(attempt), team, task_id, attempt["attempt_no"]),
    )


def open_attempt(conn, team, task_id, actor, actor_kind, at):
    previous = latest_attempt(conn, team, task_id)
    attempt_no = (previous["attempt_no"] if previous else 0) + 1
    attempt = {
        "attempt_no": attempt_no,
        "claimed_by": actor,
        "claimed_by_kind": actor_kind,
        "claimed_at": at,
        "submitted_at": None,
        "revision": None,
        "summary": "",
        "evidence": [],
        "verifier": None,
        "verified_at": None,
        "review": None,
        "reviewed_at": None,
        "outcome": "claimed",
        "completed_at": None,
    }
    conn.execute(
        "INSERT INTO attempts(team,task_id,attempt_no,body) VALUES(?,?,?,?)",
        (team, task_id, attempt_no, json.dumps(attempt)),
    )
    return attempt


def validate_handover_content(content):
    if not isinstance(content, dict) or set(content) - HANDOVER_FIELDS:
        raise ValueError("invalid handover fields")
    required = {"revision", "recovery_url", "completed", "remaining", "next_action"}
    if not required.issubset(content):
        raise ValueError("missing handover fields")
    if not isinstance(content["revision"], str) or not REVISION.fullmatch(content["revision"]):
        raise ValueError("invalid revision")
    url = content["recovery_url"]
    if (
        not isinstance(url, str)
        or len(url) > 2000
        or "\\" in url
        or any(character.isspace() or ord(character) < 32 for character in url)
    ):
        raise ValueError("invalid recovery URL")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise ValueError("invalid recovery URL") from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise ValueError("invalid recovery URL")

    normalized: dict[str, Any] = {
        "revision": content["revision"],
        "recovery_url": url,
    }
    for key in ("completed", "remaining", "blockers", "decisions"):
        values = content.get(key, [])
        if (
            not isinstance(values, list)
            or len(values) > 32
            or any(not isinstance(value, str) for value in values)
        ):
            raise ValueError("invalid handover list")
        values = [value.strip() for value in values]
        if any(not value or len(value) > 2000 for value in values):
            raise ValueError("invalid handover list")
        normalized[key] = values
    action = content["next_action"]
    if not isinstance(action, str) or not action.strip() or len(action.strip()) > 2000:
        raise ValueError("invalid next action")
    normalized["next_action"] = action.strip()
    context_id = content.get("context_id")
    if context_id is not None:
        if not isinstance(context_id, str) or not IDENTIFIER.fullmatch(context_id):
            raise ValueError("invalid context ID")
        normalized["context_id"] = context_id
    digest = content.get("environment_digest")
    if digest is not None:
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise ValueError("invalid environment digest")
        normalized["environment_digest"] = digest
    if len(json.dumps(normalized)) > 16000:
        raise ValueError("handover too large")
    return normalized


def new_handover_id():
    return "handover-" + uuid.uuid4().hex
