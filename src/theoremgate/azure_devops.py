"""Azure DevOps integration: outbound PR status posting and an inbound service hook.

Schemas follow Microsoft's documented PR Status API (``POST .../pullRequests/{id}
/statuses``) and the service hook payload for ``git.pullrequest.*`` events. Delivery
is best effort from a background thread and never affects a stored transaction,
mirroring ``notify.py``. The receiver never runs theoremgate authentication: it is
protected by a shared secret configured as a custom header on the Azure DevOps
webhook subscription, because a PR event carries no theoremgate identity.
"""

from __future__ import annotations

import base64
import hmac
import json
import logging
import re
from typing import Any, Callable
from urllib.parse import quote, unquote, urlparse

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .dispatch import BoundedDispatcher

logger = logging.getLogger(__name__)

# Repository names become a URL path segment of the status endpoint.
_REPOSITORY_NAME = re.compile(r"[^/\\?#%\x00-\x1f\x7f]{1,256}")
_PULL_REQUEST_ID = re.compile(r"[1-9][0-9]{0,9}")
_MAX_SENT = 1000
_DEFAULT_MAX_WORKERS = 4
_DEFAULT_MAX_PENDING = 64

# The theoremgate records a verification/review outcome as one of these PR states.
# "pending" is used for the receiver's acknowledgement, not a task transition.
STATE_FOR_TASK_STATE = {
    "ready_for_review": "succeeded",
    "approved": "succeeded",
    "blocked": "failed",
}
PULL_REQUEST_PATH = re.compile(
    r"(?:^|/)_git/([^/]+)/pullrequest/([1-9][0-9]{0,9})(?:/|$)", re.IGNORECASE
)


def _valid_repository_name(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and value not in {".", ".."}
        and bool(_REPOSITORY_NAME.fullmatch(value))
    )


def basic_auth_header(pat: str) -> str:
    return "Basic " + base64.b64encode(f":{pat}".encode()).decode()


def parse_pull_request_url(url: str) -> tuple[str, str] | None:
    """Extract ``(repository_name, pull_request_id)`` from a standard HTTPS ADO PR URL.

    Azure DevOps accepts a repository name in place of its GUID on this endpoint,
    so no separate repository lookup call is needed.
    """
    if not isinstance(url, str) or "\\" in url or any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        return None
    try:
        parsed = urlparse(url)
        _ = parsed.port
    except ValueError:
        return None
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or "@" in parsed.netloc
        or parsed.username
        or parsed.password
    ):
        return None
    if re.search(r"%(?:2f|5c|2e)", parsed.path, re.IGNORECASE):
        return None
    match = PULL_REQUEST_PATH.search(parsed.path)
    if not match:
        return None
    repository = unquote(match.group(1))
    pull_request_id = match.group(2)
    if not _valid_repository_name(repository) or not _PULL_REQUEST_ID.fullmatch(pull_request_id):
        return None
    return (repository, pull_request_id)


def match_pull_request(url: str, config: dict[str, Any] | None) -> tuple[str, str] | None:
    """Return ``(repository, pull_request_id)`` only for a PR in the configured
    organization and project; links to any other host, organization or project never
    select tasks or receive a status."""
    if not config:
        return None
    parsed = parse_pull_request_url(url)
    if parsed is None:
        return None
    link = urlparse(url)
    org = urlparse(config["organization_url"])
    if (link.hostname or "").lower() != (org.hostname or "").lower() or link.port != org.port:
        return None
    org_segments = [unquote(seg).casefold() for seg in org.path.split("/") if seg]
    link_segments = link.path.split("/")[1:]
    try:
        git_index = [seg.lower() for seg in link_segments].index("_git")
    except ValueError:
        return None
    prefix = [unquote(seg).casefold() for seg in link_segments[:git_index]]
    if prefix != [*org_segments, str(config["project"]).strip().casefold()]:
        return None
    return parsed


class AdoClient:
    """Posts a pull request status for every ``pull_request`` link on a task."""

    def __init__(
        self,
        config: dict[str, Any] | None,
        poster: Callable | None = None,
        *,
        max_workers: int = _DEFAULT_MAX_WORKERS,
        max_pending: int = _DEFAULT_MAX_PENDING,
    ):
        self.config = config or {}
        self._post = poster or self._http_post
        self.sent: list[dict[str, Any]] = []
        self._dispatcher = BoundedDispatcher(
            "Azure DevOps status", "theoremgate-ado", max_workers, max_pending, logger
        )

    @property
    def closed(self) -> bool:
        return self._dispatcher.closed

    def close(self) -> None:
        self._dispatcher.close()

    def match_pull_request(self, url: str) -> tuple[str, str] | None:
        return match_pull_request(url, self.config)

    def _http_post(self, url: str, body: dict[str, Any], pat: str) -> None:
        with httpx.Client(timeout=8.0, follow_redirects=False) as client:
            response = client.post(
                url,
                json=body,
                headers={"Authorization": basic_auth_header(pat)},
            )
            response.raise_for_status()

    def _status_url(self, repository: str, pull_request_id: str) -> str:
        if not _valid_repository_name(repository) or not _PULL_REQUEST_ID.fullmatch(
            pull_request_id
        ):
            raise ValueError("Invalid Azure DevOps repository or pull request identifier.")
        organization = self.config["organization_url"].rstrip("/")
        project = quote(self.config["project"], safe="")
        encoded_repo = quote(repository, safe="")
        return (
            f"{organization}/{project}/_apis/git/repositories/{encoded_repo}"
            f"/pullRequests/{pull_request_id}/statuses?api-version=7.1"
        )

    def _post_state(self, url: str, state: str, description: str) -> None:
        body = {
            "state": state,
            "description": description[:250],
            "context": {
                "name": self.config.get("status_context", "ai-verify-theoremgate"),
                "genre": "theoremgate",
            },
        }
        self.sent.append({"url": url, **body})
        if len(self.sent) > _MAX_SENT:
            del self.sent[:-_MAX_SENT]
        pat = self.config["pat"]
        self._dispatcher.submit(lambda: self._post(url, body, pat))

    def emit(self, task: dict[str, Any]) -> None:
        if not self.config:
            return
        state = STATE_FOR_TASK_STATE.get(task.get("state", ""))
        if state is None:
            return
        description = (
            f"TheoremGate: {task.get('title', '')[:150]} is {task['state'].replace('_', ' ')}"
        )
        for link in task.get("links", []):
            if link.get("kind") != "pull_request":
                continue
            parsed = self.match_pull_request(link.get("url", ""))
            if parsed is None:
                continue
            repository, pull_request_id = parsed
            self._post_state(self._status_url(repository, pull_request_id), state, description)

    def acknowledge(self, repository: str, pull_request_id: str) -> None:
        """Post a ``pending`` status so the PR shows the theoremgate is watching it."""
        if not self.config:
            return
        self._post_state(
            self._status_url(repository, pull_request_id),
            "pending",
            "TheoremGate is tracking this pull request.",
        )


def build_router(service, ado_settings: dict[str, Any] | None, ado_client: AdoClient) -> APIRouter:
    router = APIRouter()
    secret = (ado_settings or {}).get("service_hook_secret")
    if not secret:
        return router

    @router.post("/connectors/azure-devops/hooks")
    async def hook(request: Request) -> JSONResponse:
        raw = await request.body()
        if len(raw) > 65536:
            return JSONResponse({"detail": "request_too_large"}, status_code=413)
        header = request.headers.get("x-theoremgate-secret", "")
        if not hmac.compare_digest(header, secret):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        limiter = getattr(service, "rate_limiter", None)
        if limiter is not None and not limiter.allow("connector:azure_devops"):
            return JSONResponse({"detail": "rate_limited"}, status_code=429)
        try:
            payload = json.loads(raw)
        except ValueError:
            return JSONResponse({"detail": "invalid_payload"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"detail": "invalid_payload"}, status_code=400)
        if payload.get("eventType") not in {
            "git.pullrequest.created",
            "git.pullrequest.updated",
        }:
            return JSONResponse({"status": "ignored"})
        resource = payload.get("resource")
        resource = {} if resource is None else resource
        if not isinstance(resource, dict):
            return JSONResponse({"detail": "invalid_payload"}, status_code=400)
        repository_object = resource.get("repository")
        repository_object = {} if repository_object is None else repository_object
        if not isinstance(repository_object, dict):
            return JSONResponse({"detail": "invalid_payload"}, status_code=400)
        repository = repository_object.get("name")
        pull_request_id = resource.get("pullRequestId")
        if repository in (None, "") or pull_request_id is None:
            return JSONResponse({"status": "ignored"})
        if isinstance(pull_request_id, int) and not isinstance(pull_request_id, bool):
            pull_request_id = str(pull_request_id)
        if (
            not _valid_repository_name(repository)
            or not isinstance(pull_request_id, str)
            or not _PULL_REQUEST_ID.fullmatch(pull_request_id)
        ):
            return JSONResponse({"detail": "invalid_payload"}, status_code=400)
        project_object = repository_object.get("project")
        project_name = project_object.get("name") if isinstance(project_object, dict) else None
        configured_project = str(ado_client.config.get("project", "")).strip().casefold()
        if not isinstance(project_name, str) or project_name.strip().casefold() != (
            configured_project
        ):
            # Events from another project (or without one) never select tasks or post.
            return JSONResponse({"status": "ignored"})
        matched = service.find_tasks_by_pull_request(str(repository), str(pull_request_id))
        ado_client.acknowledge(str(repository), str(pull_request_id))
        return JSONResponse({"status": "ok", "matched_tasks": [t["id"] for t in matched]})

    return router
