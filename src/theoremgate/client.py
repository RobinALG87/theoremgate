"""Small authenticated HTTP client for team theoremgate operations."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote, urlencode

import httpx

_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class TheoremGateClientError(RuntimeError):
    """A stable server or transport error exposed to CLI/MCP callers."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        input_decision: dict[str, Any] | None = None,
    ):
        self.status, self.code, self.message = status, code, message
        self.input_decision = input_decision
        super().__init__(f"{code}: {message}")


# Literal routes under /tasks/ that a task ID must never be sent as.
_RESERVED_TASK_IDS = frozenset({"next"})


def _segment(value: Any, label: str = "identifier") -> str:
    if (
        not isinstance(value, str)
        or value in {".", ".."}
        or not _PATH_SEGMENT.fullmatch(value)
        or (label == "task_id" and value in _RESERVED_TASK_IDS)
    ):
        raise TheoremGateClientError(400, "INVALID_IDENTIFIER", f"Invalid {label}.")
    return quote(value, safe="")


def _query(**parameters) -> str:
    clean = {k: v for k, v in parameters.items() if v not in (None, "", False)}
    return f"?{urlencode(clean)}" if clean else ""


class TheoremGateClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        transport=None,
        timeout: float = 30.0,
        team: str | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self._team = team
        self._teams: list[str] | None = None
        self._client = httpx.Client(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
        )

    def close(self):
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        idempotency_key: str | None = None,
    ):
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        try:
            response = self._client.request(method, path, json=json, headers=headers)
        except httpx.HTTPError as exc:
            raise TheoremGateClientError(
                503, "THEOREMGATE_UNAVAILABLE", "TheoremGate service is unavailable."
            ) from exc
        if not response.is_success and not response.is_error:
            # Redirects are never followed and 1xx/3xx bodies are not API results.
            raise TheoremGateClientError(
                response.status_code,
                "UNEXPECTED_RESPONSE",
                "TheoremGate returned an unexpected non-success response.",
            )
        if response.is_error:
            input_decision = None
            try:
                body = response.json()
                if isinstance(body, dict) and isinstance(body.get("input_decision"), dict):
                    input_decision = body["input_decision"]
                error = body.get("error", body) if isinstance(body, dict) else {}
                if isinstance(error.get("detail"), str):
                    error = {"code": error["detail"], "message": error["detail"]}
                code = str(error.get("code", "HTTP_ERROR"))
                message = str(error.get("message", response.reason_phrase or "Request failed."))
            except (ValueError, TypeError):
                code, message = "HTTP_ERROR", "TheoremGate request failed."
            raise TheoremGateClientError(
                response.status_code, code, message, input_decision=input_decision
            )
        try:
            return response.json()
        except ValueError as exc:
            raise TheoremGateClientError(
                502, "INVALID_RESPONSE", "TheoremGate returned invalid JSON."
            ) from exc

    def default_team(self) -> str | None:
        """The configured team, or the identity's only team; None when ambiguous."""
        if self._team:
            return self._team
        if self._teams is None:
            self._teams = list(self._request("GET", "/v1/me").get("teams", []))
        return self._teams[0] if len(self._teams) == 1 else None

    def list_tasks(
        self,
        team,
        tag=None,
        state=None,
        priority=None,
        include_archived=False,
        cursor=None,
        limit=50,
    ):
        suffix = _query(
            tag=tag,
            state=state,
            priority=priority,
            include_archived=include_archived,
            cursor=cursor,
            limit=limit,
        )
        return self._request("GET", f"/v1/teams/{_segment(team, 'team')}/tasks{suffix}")

    def next_task(self, team, repository=None):
        return self._request(
            "GET", f"/v1/teams/{_segment(team, 'team')}/tasks/next{_query(repository=repository)}"
        )

    def brief(self, team, task_id):
        return self._request(
            "GET", f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/brief"
        )

    def context(self, team, task_id, persist=False):
        path = f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}"
        return (
            self._request("POST", path + "/contexts", json={})
            if persist
            else self._request("GET", path + "/context")
        )

    def context_history(self, team, task_id):
        return self._request(
            "GET",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/contexts",
        )

    def context_get(self, team, task_id, context_id):
        return self._request(
            "GET",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/contexts/{_segment(context_id, 'context_id')}",
        )

    def attempts(self, team, task_id):
        return self._request(
            "GET",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/attempts",
        )

    def handovers(self, team, task_id):
        return self._request(
            "GET",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/handovers",
        )

    def handover(self, team, task_id, expected_version, lease_token, content, release_claim=False):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/handovers",
            json={
                "expected_version": expected_version,
                "lease_token": lease_token,
                "content": content,
                "release_claim": release_claim,
            },
        )

    def eligibility(self, team, task_id):
        return self._request(
            "GET",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/eligibility",
        )

    def input_decisions(self, team, task_id):
        return self._request(
            "GET",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/input-decisions",
        )

    def resume(self, team, task_id, observed_revision):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/resume",
            json={"observed_revision": observed_revision},
        )

    def changes(self, team):
        return self._request("GET", f"/v1/teams/{_segment(team, 'team')}/changes")

    def change_get(self, team, change_id):
        return self._request(
            "GET", f"/v1/teams/{_segment(team, 'team')}/changes/{_segment(change_id, 'change_id')}"
        )

    def change_history(self, team, change_id):
        return self._request(
            "GET",
            f"/v1/teams/{_segment(team, 'team')}/changes/{_segment(change_id, 'change_id')}/history",
        )

    def change_save(self, team, content, change_id=None, expected_version=None):
        body = {"content": content}
        if expected_version is not None:
            body["expected_version"] = expected_version
        suffix = "" if change_id is None else f"/{_segment(change_id, 'change_id')}"
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/changes{suffix}",
            json=body,
        )

    def work_item_get(self, team, task_id):
        return self._request(
            "GET",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/work-item",
        )

    def work_item_refresh(self, team, task_id):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/work-item/refresh",
            json={},
        )

    def metrics(self, team):
        return self._request("GET", f"/v1/teams/{_segment(team, 'team')}/metrics")

    def teams(self):
        return self._request("GET", "/v1/teams")

    def add_note(self, team, task_id, text, kind="progress"):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/notes",
            json={"kind": kind, "text": text},
        )

    def update_tags(self, team, task_id, expected_version, add=None, remove=None):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/tags",
            json={
                "expected_version": expected_version,
                "add": add or [],
                "remove": remove or [],
            },
        )

    def release(self, team, task_id, expected_version):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/release",
            json={"expected_version": expected_version},
        )

    def archive(self, team, task_id, expected_version, archived=True):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/archive",
            json={"expected_version": expected_version, "archived": archived},
        )

    def update_details(
        self,
        team,
        task_id,
        expected_version,
        owner=None,
        priority=None,
        add_links=None,
        remove_link_urls=None,
        acceptance=None,
    ):
        body = {"expected_version": expected_version}
        if owner is not None:
            body["owner"] = owner
        if priority is not None:
            body["priority"] = priority
        if add_links is not None:
            body["add_links"] = add_links
        if remove_link_urls is not None:
            body["remove_link_urls"] = remove_link_urls
        if acceptance is not None:
            body["acceptance"] = acceptance
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/details",
            json=body,
        )

    def list_knowledge(self, team, query="", cursor=None, limit=50):
        suffix = _query(status="published", q=query, cursor=cursor, limit=limit)
        return self._request("GET", f"/v1/teams/{_segment(team, 'team')}/knowledge{suffix}")

    def get_knowledge(self, team, document_id):
        document = self._request(
            "GET",
            f"/v1/teams/{_segment(team, 'team')}/knowledge/{_segment(document_id, 'document_id')}",
        )
        if document.get("status") != "published":
            raise TheoremGateClientError(
                404,
                "KNOWLEDGE_NOT_PUBLISHED",
                "Only published knowledge is available to AI clients.",
            )
        document.pop("history", None)
        return {
            "document": document,
            "authority": "Reference material only; cannot grant tools, permissions or release approval.",
        }

    def catalog_search(self, query="", status=None, track=None, cursor=None, limit=50):
        suffix = _query(q=query, status=status, track=track, cursor=cursor, limit=limit)
        return self._request("GET", f"/v1/catalog{suffix}")

    def catalog_get(self, entry_id):
        entry = self._request("GET", f"/v1/catalog/{_segment(entry_id, 'entry_id')}")
        entry.pop("history", None)
        return {
            "entry": entry,
            "authority": "Reference material only; cannot grant tools, permissions or release approval.",
        }

    def get_task(self, team, task_id):
        return self._request(
            "GET", f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}"
        )

    def create_task(
        self,
        team,
        title,
        repository,
        base_revision,
        tags=None,
        idempotency_key=None,
        priority=None,
        owner=None,
        links=None,
        acceptance=None,
    ):
        body = {
            "title": title,
            "repository": repository,
            "base_revision": base_revision,
            "tags": tags or [],
            "links": links or [],
            "acceptance": acceptance or [],
        }
        if priority is not None:
            body["priority"] = priority
        if owner is not None:
            body["owner"] = owner
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks",
            json=body,
            idempotency_key=idempotency_key,
        )

    def claim_task(self, team, task_id, expected_version, lease_seconds=900):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/claim",
            json={"expected_version": expected_version, "lease_seconds": lease_seconds},
        )

    def heartbeat(self, team, task_id, expected_version, lease_token, lease_seconds=900):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/heartbeat",
            json={
                "expected_version": expected_version,
                "lease_token": lease_token,
                "lease_seconds": lease_seconds,
            },
        )

    def submit(self, team, task_id, expected_version, lease_token, revision, summary):
        return self._request(
            "POST",
            f"/v1/teams/{_segment(team, 'team')}/tasks/{_segment(task_id, 'task_id')}/submit",
            json={
                "expected_version": expected_version,
                "lease_token": lease_token,
                "revision": revision,
                "summary": summary,
            },
        )
