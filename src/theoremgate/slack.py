"""Slack command intake: read tasks, create policy-bound tasks and hand work to Claude Tag.

``/theoremgate`` is the theoremgate's own slash command. Claude Tag is a separate Anthropic bot
that people mention with ``@Claude``; this connector produces the exact mention text
so a task created here can be handed to Claude Tag in one paste.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .store import TheoremGateError

logger = logging.getLogger(__name__)

USAGE = (
    "Use: list [TAG] | status TASK_ID | next [REPOSITORY] | brief TASK_ID | "
    "create REPOSITORY BASE_SHA TITLE | tag TASK_ID +tag -tag | release TASK_ID | "
    "catalog [QUERY]"
)


@dataclass(frozen=True)
class Binding:
    workspace_id: str
    channel_id: str
    user_id: str
    team: str
    actor: str
    role: str

    def user(self) -> dict[str, Any]:
        return {
            "actor": self.actor,
            "role": self.role,
            "teams": [self.team],
            "kind": "human",
        }


def _bindings(config: dict[str, Any]) -> dict[tuple[str, str, str], Binding]:
    result: dict[tuple[str, str, str], Binding] = {}
    for raw in config.get("bindings", []):
        binding = Binding(**raw)
        if binding.role not in {"reader", "worker"} or not binding.actor:
            raise ValueError("invalid Slack binding")
        key = (binding.workspace_id, binding.channel_id, binding.user_id)
        if key in result:
            raise ValueError("duplicate Slack binding")
        result[key] = binding
    return result


def _verify(raw: bytes, headers: Any, secret: str, now: int | None = None) -> bool:
    timestamp = headers.get("x-slack-request-timestamp", "")
    signature = headers.get("x-slack-signature", "")
    try:
        stamp = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs((now or int(time.time())) - stamp) > 300 or not signature.startswith("v0="):
        return False
    expected = (
        "v0="
        + hmac.new(secret.encode(), f"v0:{timestamp}:".encode() + raw, hashlib.sha256).hexdigest()
    )
    return hmac.compare_digest(expected, signature)


def _safe(value: Any) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")[:1000]


def _ephemeral(text: str, status: int = 200) -> JSONResponse:
    return JSONResponse(
        {"response_type": "ephemeral", "mrkdwn": False, "text": text[:2900]},
        status_code=status,
    )


def _task_line(task: dict[str, Any]) -> str:
    tags = " ".join(f"#{t}" for t in task.get("tags", []))
    priority = task.get("priority", "P2")
    return f"[{priority}] {_safe(task.get('id'))}: {_safe(task.get('title'))} ({_safe(task.get('state'))}) {_safe(tags)}".rstrip()


def _catalog_line(entry: dict[str, Any]) -> str:
    status = entry.get("effective_status", entry.get("status"))
    return (
        f"{_safe(entry.get('id'))}: {_safe(entry.get('name'))} "
        f"[{_safe(entry.get('owner_team'))}/{_safe(status)}] {_safe(entry.get('description', ''))[:120]}"
    )


def _actor_has_live_token(
    service,
    actor: str,
    team: str | None = None,
    role: str | None = None,
) -> bool:
    """A binding acts only while its actor holds an unexpired, unrevoked matching token."""
    now = time.time()
    for record in service.settings.tokens:
        if record.get("actor") != actor:
            continue
        if team is not None and team not in record.get("teams", ()):
            continue
        if role is not None and record.get("role") != role:
            continue
        expires_at = record.get("expires_at")
        if expires_at is not None and expires_at <= now:
            continue
        if service.store.is_token_revoked(record["token_sha256"]):
            continue
        return True
    return False


def _valid_sha(sha: str) -> bool:
    return len(sha) in {40, 64} and all(c in "0123456789abcdef" for c in sha)


def build_router(
    service,
    slack_config: dict[str, Any] | None,
    repositories: dict[str, dict[str, Any]],
) -> APIRouter:
    router = APIRouter()
    if not slack_config or not slack_config.get("signing_secret"):
        return router
    bindings = _bindings(slack_config)

    async def execute(binding: Binding, words: list[str], key: str) -> str:
        user, team, verb = binding.user(), binding.team, words[0]
        if verb == "list" and len(words) <= 2:
            tag = words[1] if len(words) == 2 else None
            result = await run_in_threadpool(service.list_tasks, user, team, tag)
            return "\n".join(_task_line(t) for t in result["tasks"][:40]) or "No tasks."
        if verb == "catalog" and len(words) <= 2:
            query = words[1] if len(words) == 2 else ""
            result = await run_in_threadpool(service.list_catalog, user, query)
            lines = [_catalog_line(e) for e in result["entries"][:20]]
            return (
                "\n".join(lines)
                or "No matching catalog entries. See the dashboard's Source of Truth tab."
            )
        if verb == "status" and len(words) == 2:
            task = await run_in_threadpool(service.get_task, user, team, words[1])
            notes = task.get("notes", [])[-3:]
            lines = [_task_line(task)]
            if task.get("claimed_by"):
                lines.append(f"Claimed by {_safe(task['claimed_by'])}")
            lines += [
                f"[{_safe(n['kind'])}] {_safe(n['actor'])}: {_safe(n['text'][:200])}" for n in notes
            ]
            return "\n".join(lines)
        if verb == "next" and len(words) <= 2:
            repository = words[1] if len(words) == 2 else None
            found = await run_in_threadpool(service.next_task, user, team, repository)
            task = found["task"]
            if not task:
                return "No claimable task."
            brief = await run_in_threadpool(service.brief, user, team, task["id"])
            return _task_line(task) + "\nHand to Claude Tag:\n" + _safe(brief["slack_mention"])
        if verb == "brief" and len(words) == 2:
            brief = await run_in_threadpool(service.brief, user, team, words[1])
            return (
                "Hand to Claude Tag:\n"
                + _safe(brief["slack_mention"])
                + "\n\n"
                + _safe(brief["prompt"][:1500])
            )
        if binding.role != "worker":
            raise PermissionError
        if verb == "create" and len(words) == 4:
            repo, sha, title = words[1:]
            if len(title) > 240 or repo not in repositories or not _valid_sha(sha):
                raise ValueError
            task = await run_in_threadpool(
                service.create_task, user, team, title, repo, sha, None, key
            )
            brief = await run_in_threadpool(service.brief, user, team, task["id"])
            return (
                f"Created {_task_line(task)}\nHand to Claude Tag:\n{_safe(brief['slack_mention'])}"
            )
        if verb == "tag" and len(words) >= 3:
            changes = " ".join(words[2:]).split()
            add = [c[1:] for c in changes if c.startswith("+")]
            remove = [c[1:] for c in changes if c.startswith("-")]
            if len(add) + len(remove) != len(changes):
                raise ValueError
            task = await run_in_threadpool(service.get_task, user, team, words[1])
            task = await run_in_threadpool(
                service.tag, user, team, words[1], task["version"], add, remove
            )
            return "Tagged " + _task_line(task)
        if verb == "release" and len(words) == 2:
            task = await run_in_threadpool(service.get_task, user, team, words[1])
            task = await run_in_threadpool(service.release, user, team, words[1], task["version"])
            return "Released " + _task_line(task)
        raise ValueError

    @router.post("/connectors/slack/commands")
    async def command(request: Request) -> JSONResponse:
        raw = await request.body()
        if len(raw) > 16_384:
            return _ephemeral("Request rejected.", 413)
        if not _verify(raw, request.headers, slack_config["signing_secret"]):
            return _ephemeral("Request rejected.", 401)
        parsed = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        if any(len(v) != 1 for v in parsed.values()):
            return _ephemeral("Request rejected.", 400)
        values = {k: v[0] for k, v in parsed.items()}
        if values.get("command") not in {"/theoremgate", ""}:
            return _ephemeral("Request rejected.", 400)
        binding = bindings.get(
            (
                values.get("team_id", ""),
                values.get("channel_id", ""),
                values.get("user_id", ""),
            )
        )
        if binding is None or not await run_in_threadpool(
            _actor_has_live_token, service, binding.actor, binding.team, binding.role
        ):
            return _ephemeral("Request rejected.", 403)
        limiter = getattr(service, "rate_limiter", None)
        if limiter is not None and not limiter.allow(f"connector:slack:{binding.actor}"):
            return _ephemeral("Rate limit exceeded.", 429)
        text = values.get("text", "").strip()
        verb = text.split(maxsplit=1)[0] if text else ""
        if verb not in {
            "list",
            "status",
            "next",
            "brief",
            "create",
            "tag",
            "release",
            "catalog",
        }:
            return _ephemeral(USAGE)
        if verb == "create":
            words = text.split(maxsplit=3)
        elif verb == "catalog":
            words = text.split(maxsplit=1)
        else:
            words = text.split()
        key = hashlib.sha256(
            request.headers.get("x-slack-request-timestamp", "").encode() + b":" + raw
        ).hexdigest()
        try:
            return _ephemeral(await execute(binding, words, key))
        except PermissionError:
            return _ephemeral("Command not permitted for a reader binding.", 403)
        except TheoremGateError as exc:
            if exc.status == 403:
                return _ephemeral("Command not permitted or malformed.", 403)
            return _ephemeral("Request could not be completed.", 400)
        except ValueError:
            return _ephemeral("Request could not be completed.", 400)
        except Exception:
            logger.exception("Unexpected Slack command failure")
            return _ephemeral("Internal connector error.", 500)

    return router
