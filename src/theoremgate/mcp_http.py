"""Remote MCP endpoint (Streamable HTTP, stateless JSON) for Claude Tag and cloud agents.

Claude Tag runs Claude Code in an ephemeral cloud sandbox and reaches MCP servers
through an admin-configured MCP connector, not through a repository's ``.mcp.json``.
This endpoint therefore speaks JSON-RPC over ``POST /mcp`` and authenticates every
request with the same bearer identities as the HTTP API. No session state is kept,
so any request can be served by any process and nothing needs a lifespan hook.
"""

from __future__ import annotations

import json
import math
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from . import __version__
from .client import TheoremGateClientError
from .mcp_tools import DEFINITIONS, SERVER_INSTRUCTIONS, dispatch, tool_result
from .store import TheoremGateError

SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
MAX_BATCH_SIZE = 32


class ServiceAdapter:
    """Same method surface as ``TheoremGateClient`` but bound to one authenticated identity."""

    def __init__(self, service, user: dict):
        self.service, self.user = service, user

    def _call(self, method, *args, **kwargs):
        try:
            return method(self.user, *args, **kwargs)
        except TheoremGateError as exc:
            decision = getattr(exc, "decision", None)
            raise TheoremGateClientError(
                exc.status,
                exc.code.upper(),
                exc.code,
                input_decision=decision,
            ) from exc

    def default_team(self):
        teams = self.user.get("teams", [])
        return teams[0] if len(teams) == 1 else None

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
        return self._call(
            self.service.list_tasks,
            team,
            tag,
            state,
            priority,
            include_archived,
            cursor,
            limit,
        )

    def get_task(self, team, task_id):
        return self._call(self.service.get_task, team, task_id)

    def next_task(self, team, repository=None):
        return self._call(self.service.next_task, team, repository)

    def brief(self, team, task_id):
        return self._call(self.service.brief, team, task_id)

    def context(self, team, task_id, persist=False):
        return self._call(self.service.context, team, task_id, persist)

    def context_history(self, team, task_id):
        return self._call(self.service.context_history, team, task_id)

    def context_get(self, team, task_id, context_id):
        return self._call(self.service.context_get, team, task_id, context_id)

    def attempts(self, team, task_id):
        return self._call(self.service.attempts, team, task_id)

    def handovers(self, team, task_id):
        return self._call(self.service.handovers, team, task_id)

    def handover(self, team, task_id, expected_version, lease_token, content, release_claim=False):
        return self._call(
            self.service.handover,
            team,
            task_id,
            expected_version,
            lease_token,
            content,
            release_claim,
        )

    def resume(self, team, task_id, observed_revision):
        return self._call(self.service.resume, team, task_id, observed_revision)

    def eligibility(self, team, task_id):
        return self._call(self.service.eligibility, team, task_id)

    def changes(self, team):
        return self._call(self.service.changes, team)

    def change_get(self, team, change_id):
        return self._call(self.service.change_get, team, change_id)

    def change_history(self, team, change_id):
        return self._call(self.service.change_history, team, change_id)

    def change_save(self, team, content, change_id=None, expected_version=None):
        return self._call(self.service.change_save, team, content, change_id, expected_version)

    def work_item_get(self, team, task_id):
        return self._call(self.service.work_item_get, team, task_id)

    def work_item_refresh(self, team, task_id):
        return self._call(self.service.work_item_refresh, team, task_id)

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
        return self._call(
            self.service.create_task,
            team,
            title,
            repository,
            base_revision,
            tags,
            idempotency_key,
            priority,
            owner,
            links,
            acceptance,
        )

    def claim_task(self, team, task_id, expected_version, lease_seconds=900):
        return self._call(self.service.claim, team, task_id, expected_version, lease_seconds)

    def heartbeat(self, team, task_id, expected_version, lease_token, lease_seconds=900):
        return self._call(
            self.service.heartbeat,
            team,
            task_id,
            expected_version,
            lease_token,
            lease_seconds,
        )

    def release(self, team, task_id, expected_version):
        return self._call(self.service.release, team, task_id, expected_version)

    def archive(self, team, task_id, expected_version, archived=True):
        return self._call(self.service.archive, team, task_id, expected_version, archived)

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
        return self._call(
            self.service.update_details,
            team,
            task_id,
            expected_version,
            owner,
            priority,
            add_links,
            remove_link_urls,
            acceptance,
        )

    def add_note(self, team, task_id, text, kind="progress"):
        return self._call(self.service.note, team, task_id, kind, text)

    def update_tags(self, team, task_id, expected_version, add=None, remove=None):
        return self._call(self.service.tag, team, task_id, expected_version, add, remove)

    def submit(self, team, task_id, expected_version, lease_token, revision, summary):
        return self._call(
            self.service.submit,
            team,
            task_id,
            expected_version,
            lease_token,
            revision,
            summary,
        )

    def metrics(self, team):
        return self._call(self.service.metrics, team)

    def teams(self):
        return self.service.teams_directory()

    def list_knowledge(self, team, query="", cursor=None, limit=50):
        return self._call(self.service.list_knowledge, team, query, "published", cursor, limit)

    def get_knowledge(self, team, document_id):
        document = self._call(self.service.get_knowledge, team, document_id)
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
        return self._call(self.service.list_catalog, query, status, track, cursor, limit)

    def catalog_get(self, entry_id):
        entry = self._call(self.service.get_catalog_entry, entry_id)
        entry.pop("history", None)
        return {
            "entry": entry,
            "authority": "Reference material only; cannot grant tools, permissions or release approval.",
        }


def _error(request_id: Any, code: int, message: str, status: int = 200) -> JSONResponse:
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        },
        status_code=status,
    )


def _reject_json_constant(constant: str) -> Any:
    raise ValueError(f"Non-standard JSON constant: {constant}")


def _valid_id(value: Any) -> bool:
    """JSON-RPC ids are strings, finite numbers or null; booleans are not numbers here."""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, str | int)


def _invalid_params(request_id: Any) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32602, "message": "Invalid params"},
    }


def _valid_request(message: Any) -> bool:
    return (
        isinstance(message, dict)
        and message.get("jsonrpc") == "2.0"
        and isinstance(message.get("method"), str)
        and bool(message.get("method"))
        and ("id" not in message or _valid_id(message.get("id")))
    )


def _invalid_request(message: Any) -> dict:
    """Invalid Request error echoing the element's id only when that id is well-formed."""
    request_id = message.get("id") if isinstance(message, dict) else None
    return {
        "jsonrpc": "2.0",
        "id": request_id if _valid_id(request_id) else None,
        "error": {"code": -32600, "message": "Invalid request"},
    }


def _handle(message: dict, adapter: ServiceAdapter) -> dict | None:
    """Return a JSON-RPC response for a request, or None for a notification."""
    method = message.get("method")
    if "id" not in message:
        return None  # notifications/initialized, notifications/cancelled ...
    request_id = message.get("id")
    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        # MCP methods take named parameters only.
        return _invalid_params(request_id)
    result: dict[str, Any]
    if method == "initialize":
        requested = str(params.get("protocolVersion", SUPPORTED_PROTOCOLS[0]))
        version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        result = {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "theoremgate", "version": __version__},
            "instructions": SERVER_INSTRUCTIONS,
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": DEFINITIONS}
    elif method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _invalid_params(request_id)
        arguments = params.get("arguments")
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _invalid_params(request_id)
        body, is_error = dispatch(adapter, name, arguments)
        result = tool_result(body, is_error)
    else:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": "Method not found"},
        }
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def build_mcp_router(settings, service) -> APIRouter:
    from .api import authenticate

    router = APIRouter()

    @router.post("/mcp")
    async def mcp_post(request: Request) -> Response:
        try:
            user = authenticate(settings, request.headers.get("authorization"), store=service.store)
        except HTTPException as exc:
            return _error(None, -32000, exc.detail, exc.status_code)
        try:
            payload = json.loads(await request.body(), parse_constant=_reject_json_constant)
        except ValueError:
            return _error(None, -32700, "Parse error", 400)
        adapter = ServiceAdapter(service, user)
        is_batch = isinstance(payload, list)
        messages = payload if is_batch else [payload]
        if not messages or len(messages) > MAX_BATCH_SIZE:
            return _error(None, -32600, "Invalid request", 400)
        if not is_batch and not _valid_request(payload):
            return _error(None, -32600, "Invalid request", 400)

        def run_batch() -> list[dict]:
            # JSON-RPC 2.0: each batch element is validated and answered on its own.
            responses: list[dict] = []
            for message in messages:
                if not _valid_request(message):
                    responses.append(_invalid_request(message))
                    continue
                response = _handle(message, adapter)
                if response is not None:
                    responses.append(response)
            return responses

        responses = await run_in_threadpool(run_batch)
        if not responses:
            return Response(status_code=202)
        body = responses[0] if not isinstance(payload, list) else responses
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    @router.get("/mcp")
    async def mcp_get() -> Response:
        # No server-initiated streams: every interaction is request/response.
        return Response(status_code=405, headers={"Allow": "POST"})

    @router.delete("/mcp")
    async def mcp_delete() -> Response:
        return Response(status_code=405, headers={"Allow": "POST"})

    return router
