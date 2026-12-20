"""Authenticated API. Client-supplied roles and verification authority are rejected."""

import hashlib
import hmac
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from theoremgate import __version__
from theoremgate.azure_devops import AdoClient
from theoremgate.azure_devops import build_router as build_ado_router
from theoremgate.config import Settings
from theoremgate.middleware import RequestLimit, RequestMetrics
from theoremgate.notify import Notifier
from theoremgate.service import TheoremGateService
from theoremgate.store import Store, TheoremGateError

Revision = Annotated[str, Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
Tag = Annotated[
    str,
    Field(
        pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*(?::[A-Za-z0-9][A-Za-z0-9_.-]*)?$",
        max_length=80,
    ),
]
Priority = Annotated[str, Field(pattern=r"^P[0-2]$")]
AcceptanceItem = Annotated[str, Field(max_length=300)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Link(Input):
    kind: Literal["work_item", "pull_request", "pipeline_run", "other"]
    url: str = Field(min_length=1, max_length=500)
    label: str = Field(default="", max_length=120)


class CreateTask(Input):
    title: str = Field(min_length=1, max_length=240)
    repository: Identifier
    base_revision: Revision
    tags: list[Tag] = Field(default_factory=list, max_length=16)
    priority: Priority | None = None
    owner: Identifier | None = None
    links: list[Link] = Field(default_factory=list, max_length=8)
    acceptance: list[AcceptanceItem] = Field(default_factory=list, max_length=12)


class Knowledge(Input):
    title: str = Field(min_length=1, max_length=240)
    kind: Literal["standard", "decision", "runbook", "lesson"]
    content: str = Field(min_length=1, max_length=20000)
    source_note: str = Field(default="", max_length=1000)
    status: Literal["draft", "published", "archived"] = "draft"
    visibility: Literal["team", "org"] = "team"
    provenance: dict | None = None


class KnowledgeUpdate(Knowledge):
    expected_version: int = Field(ge=1)


class Claim(Input):
    expected_version: int = Field(ge=1)
    lease_seconds: int = Field(default=900, ge=30, le=3600)


class Heartbeat(Claim):
    lease_token: str = Field(min_length=1, max_length=128)


class Submit(Input):
    expected_version: int = Field(ge=1)
    lease_token: str = Field(min_length=1, max_length=128)
    revision: Revision
    summary: str = Field(min_length=1, max_length=8000)


class Note(Input):
    kind: Literal["progress", "question", "blocker", "handoff", "review"] = "progress"
    text: str = Field(min_length=1, max_length=4000)


class Tags(Input):
    expected_version: int = Field(ge=1)
    add: list[Tag] = Field(default_factory=list, max_length=16)
    remove: list[Tag] = Field(default_factory=list, max_length=16)


class Review(Input):
    expected_version: int = Field(ge=1)
    decision: Literal["approved", "changes_requested"]
    comment: str = Field(default="", max_length=4000)


class Release(Input):
    expected_version: int = Field(ge=1)


class Archive(Input):
    expected_version: int = Field(ge=1)
    archived: bool = True


class Details(Input):
    expected_version: int = Field(ge=1)
    owner: Identifier | None = None
    priority: Priority | None = None
    add_links: list[Link] = Field(default_factory=list, max_length=8)
    remove_link_urls: list[str] = Field(default_factory=list, max_length=8)
    acceptance: list[AcceptanceItem] | None = None


class Check(Input):
    id: Identifier
    status: str = Field(pattern=r"^(passed|failed|not_run)$")
    exit_code: int | None = None
    tests: int | None = Field(default=None, ge=0)
    failures: int | None = Field(default=None, ge=0)
    errors: int | None = Field(default=None, ge=0)
    skipped: int | None = Field(default=None, ge=0)
    details: str = Field(default="", max_length=2000)


class Evidence(Input):
    expected_version: int = Field(ge=1)
    revision: Revision
    checks: list[Check] = Field(max_length=32)


class CatalogAdo(Input):
    organization: str = Field(default="", max_length=200)
    project: str = Field(default="", max_length=200)
    repository_url: str = Field(default="", max_length=500)


class CatalogEntry(Input):
    name: str = Field(min_length=1, max_length=200)
    kind: Literal["repository", "service", "integration"]
    generation: Literal["legacy", "current", "platform", "other"] = "other"
    track: Identifier | None = None
    owner_team: Identifier
    description: str = Field(default="", max_length=2000)
    status: Literal["draft", "active", "archived"] = "draft"
    tags: list[Tag] = Field(default_factory=list, max_length=16)
    ado: CatalogAdo | None = None
    links: list[Link] = Field(default_factory=list, max_length=8)
    source_note: str = Field(default="", max_length=1000)
    next_review_at: float | None = None
    relationships: dict | None = None


class CatalogUpdate(CatalogEntry):
    expected_version: int = Field(ge=1)


class RevokeToken(Input):
    token_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(default="", max_length=500)


def authenticate(settings: Settings, authorization: str | None, store: Store | None = None) -> dict:
    """Resolve a bearer token to its server-owned identity record or raise 401."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Bearer token required")
    token = authorization[7:]
    if not 32 <= len(token) <= 256:
        raise HTTPException(401, "Invalid credentials")
    digest = hashlib.sha256(token.encode()).hexdigest()
    matched = None
    for record in settings.tokens:
        if hmac.compare_digest(record["token_sha256"], digest):
            matched = record
            break
    if matched is None:
        raise HTTPException(401, "Invalid credentials")
    expires_at = matched.get("expires_at")
    if expires_at is not None and expires_at <= time.time():
        raise HTTPException(401, "Invalid credentials")
    if store is not None and store.is_token_revoked(matched["token_sha256"]):
        raise HTTPException(401, "Invalid credentials")
    return matched


def create_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(owned: FastAPI):
        try:
            yield
        finally:
            # The app owns its delivery pools and optional memory adapters.
            try:
                owned.state.notifier.close()
            finally:
                try:
                    owned.state.ado.close()
                finally:
                    for adapter in getattr(owned.state, "memory_adapters", {}).values():
                        try:
                            adapter.close()
                        except Exception as exc:
                            logging.getLogger(__name__).warning(
                                "memory adapter close failed (%s)", type(exc).__name__
                            )

    app = FastAPI(
        lifespan=lifespan,
        title="TheoremGate",
        version=__version__,
        docs_url=None,
        redoc_url=None,
    )
    request_metrics = RequestMetrics()
    app.add_middleware(RequestLimit, metrics=request_metrics)
    store = Store(settings.db_path)
    notifier = Notifier(settings.notifications.get("slack_webhook"))
    ado_config = settings.integrations.get("azure_devops")
    ado_client = AdoClient(ado_config)
    service = TheoremGateService(settings, store, notifier, ado_client)
    app.state.store = store
    app.state.service = service
    app.state.notifier = notifier
    app.state.ado = ado_client
    app.state.memory_adapters = service.memory_adapters
    app.state.request_metrics = request_metrics

    @app.exception_handler(TheoremGateError)
    async def handle_error(request, exc):
        body = {"detail": exc.code}
        decision = getattr(exc, "decision", None)
        if decision is not None:
            # The same trusted projection the eligibility read returns; never a credential.
            body["input_decision"] = decision
        return JSONResponse(body, status_code=exc.status)

    def identity(authorization: str | None = Header(default=None)):
        return authenticate(settings, authorization, store=store)

    def admin(user=Depends(identity)):
        if user["role"] != "admin":
            raise HTTPException(403, "Admin role required")
        return user

    def member(team: str, user=Depends(identity)):
        if team not in user["teams"]:
            raise HTTPException(403, "Team access denied")
        return user

    def worker(user=Depends(member)):
        if user["role"] not in {"worker", "admin"}:
            raise HTTPException(403, "Worker role required")
        return user

    def verifier(user=Depends(member)):
        if user["role"] not in {"verifier", "admin"}:
            raise HTTPException(403, "Verifier role required")
        return user

    def reviewer(user=Depends(member)):
        if user["role"] not in {"reviewer", "admin"}:
            raise HTTPException(403, "Reviewer role required")
        return user

    @app.get("/healthz")
    def health():
        return {"status": "ok", "version": __version__}

    @app.get("/readyz")
    def ready():
        if not store.is_ready():
            raise HTTPException(503, "Database is not ready")
        return {"status": "ready"}

    @app.get("/v1/metrics")
    def operational_metrics(user=Depends(admin)):
        requests_total, errors_total = request_metrics.snapshot()
        db_ready = 1 if store.is_ready() else 0
        revoked_total = store.revoked_token_count()
        lines = [
            "# HELP theoremgate_ready Whether the SQLite store is ready (1=ready, 0=not ready).",
            "# TYPE theoremgate_ready gauge",
            f"theoremgate_ready {db_ready}",
            "# HELP theoremgate_http_requests_total Total HTTP requests handled since startup.",
            "# TYPE theoremgate_http_requests_total counter",
            f"theoremgate_http_requests_total {requests_total}",
            "# HELP theoremgate_http_errors_total Total HTTP 5xx responses since startup.",
            "# TYPE theoremgate_http_errors_total counter",
            f"theoremgate_http_errors_total {errors_total}",
            "# HELP theoremgate_revoked_tokens_total Total revoked bearer token hashes persisted.",
            "# TYPE theoremgate_revoked_tokens_total gauge",
            f"theoremgate_revoked_tokens_total {revoked_total}",
            "",
        ]
        return PlainTextResponse(
            "\n".join(lines),
            media_type="text/plain; version=0.0.4; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/v1/admin/tokens/revoke")
    def revoke_token(body: RevokeToken, user=Depends(admin)):
        return store.revoke_token(body.token_sha256, user["actor"], body.reason)

    @app.get("/v1/admin/tokens/revoked")
    def list_revoked_tokens(user=Depends(admin)):
        return {"revoked": store.list_revoked_tokens()}

    @app.get("/v1/me")
    def me(user=Depends(identity)):
        return service.me(user)

    @app.get("/v1/repositories")
    def repositories(user=Depends(identity)):
        return service.repositories(user)

    @app.get("/v1/teams")
    def teams(user=Depends(identity)):
        """The organisation's team directory: source of truth for how work is split."""
        return service.teams_directory()

    @app.get("/v1/teams/{team}/tasks")
    def list_tasks(
        team: str,
        tag: Tag | None = None,
        state: str | None = Query(default=None, max_length=40),
        priority: Literal["P0", "P1", "P2"] | None = None,
        include_archived: bool = False,
        cursor: str | None = Query(default=None, max_length=128),
        limit: int = Query(default=50, ge=1, le=200),
        user=Depends(member),
    ):
        return service.list_tasks(user, team, tag, state, priority, include_archived, cursor, limit)

    @app.get("/v1/teams/{team}/tasks/next")
    def next_task(team: str, repository: Identifier | None = None, user=Depends(member)):
        return service.next_task(user, team, repository)

    @app.get("/v1/teams/{team}/metrics")
    def metrics(team: str, user=Depends(member)):
        return service.metrics(user, team)

    @app.get("/v1/teams/{team}/knowledge")
    def knowledge_list(
        team: str,
        q: str = Query(default="", max_length=200),
        status: Literal["draft", "published", "archived"] | None = None,
        cursor: str | None = Query(default=None, max_length=128),
        limit: int = Query(default=50, ge=1, le=200),
        user=Depends(member),
    ):
        return service.list_knowledge(user, team, q, status, cursor, limit)

    @app.get("/v1/teams/{team}/knowledge/{document_id}")
    def knowledge_get(team: str, document_id: str, user=Depends(member)):
        return service.get_knowledge(user, team, document_id)

    @app.post("/v1/teams/{team}/knowledge", status_code=201)
    def knowledge_create(team: str, body: Knowledge, user=Depends(worker)):
        return service.save_knowledge(user, team, body.model_dump())

    @app.post("/v1/teams/{team}/knowledge/{document_id}")
    def knowledge_update(team: str, document_id: str, body: KnowledgeUpdate, user=Depends(worker)):
        return service.save_knowledge(
            user,
            team,
            body.model_dump(exclude={"expected_version"}),
            document_id,
            body.expected_version,
        )

    @app.post("/v1/teams/{team}/tasks", status_code=201)
    def create(
        team: str,
        body: CreateTask,
        user=Depends(worker),
        idempotency_key: Annotated[str | None, Header(max_length=128)] = None,
    ):
        if body.repository not in settings.repositories:
            raise HTTPException(422, "Repository is not registered")
        return service.create_task(
            user,
            team,
            body.title,
            body.repository,
            body.base_revision,
            body.tags,
            idempotency_key,
            body.priority,
            body.owner,
            [link.model_dump() for link in body.links],
            body.acceptance,
        )

    @app.get("/v1/teams/{team}/tasks/{task_id}")
    def get(team: str, task_id: str, user=Depends(member)):
        return service.get_task(user, team, task_id)

    @app.get("/v1/teams/{team}/tasks/{task_id}/brief")
    def brief(team: str, task_id: str, user=Depends(member)):
        return service.brief(user, team, task_id)

    @app.post("/v1/teams/{team}/tasks/{task_id}/claim")
    def claim(team: str, task_id: str, body: Claim, user=Depends(worker)):
        return service.claim(user, team, task_id, body.expected_version, body.lease_seconds)

    @app.post("/v1/teams/{team}/tasks/{task_id}/heartbeat")
    def heartbeat(team: str, task_id: str, body: Heartbeat, user=Depends(worker)):
        return service.heartbeat(
            user,
            team,
            task_id,
            body.expected_version,
            body.lease_token,
            body.lease_seconds,
        )

    @app.post("/v1/teams/{team}/tasks/{task_id}/submit")
    def submit(team: str, task_id: str, body: Submit, user=Depends(worker)):
        return service.submit(
            user,
            team,
            task_id,
            body.expected_version,
            body.lease_token,
            body.revision,
            body.summary,
        )

    @app.post("/v1/teams/{team}/tasks/{task_id}/release")
    def release(team: str, task_id: str, body: Release, user=Depends(worker)):
        return service.release(user, team, task_id, body.expected_version)

    @app.post("/v1/teams/{team}/tasks/{task_id}/archive")
    def archive(team: str, task_id: str, body: Archive, user=Depends(worker)):
        return service.archive(user, team, task_id, body.expected_version, body.archived)

    @app.post("/v1/teams/{team}/tasks/{task_id}/details")
    def details(team: str, task_id: str, body: Details, user=Depends(worker)):
        return service.update_details(
            user,
            team,
            task_id,
            body.expected_version,
            body.owner,
            body.priority,
            [link.model_dump() for link in body.add_links],
            body.remove_link_urls,
            body.acceptance,
        )

    @app.post("/v1/teams/{team}/tasks/{task_id}/notes")
    def note(team: str, task_id: str, body: Note, user=Depends(member)):
        return service.note(user, team, task_id, body.kind, body.text)

    @app.post("/v1/teams/{team}/tasks/{task_id}/tags")
    def tags(team: str, task_id: str, body: Tags, user=Depends(worker)):
        return service.tag(user, team, task_id, body.expected_version, body.add, body.remove)

    @app.post("/v1/teams/{team}/tasks/{task_id}/review")
    def review(team: str, task_id: str, body: Review, user=Depends(reviewer)):
        return service.review(
            user, team, task_id, body.expected_version, body.decision, body.comment
        )

    @app.post("/v1/teams/{team}/tasks/{task_id}/evidence")
    def evidence(team: str, task_id: str, body: Evidence, user=Depends(verifier)):
        return service.evidence(
            user,
            team,
            task_id,
            body.expected_version,
            body.revision,
            [c.model_dump() for c in body.checks],
        )

    @app.get("/v1/catalog")
    def catalog_list(
        q: str = Query(default="", max_length=200),
        status: Literal["draft", "active", "needs_review", "archived"] | None = None,
        track: Identifier | None = None,
        cursor: str | None = Query(default=None, max_length=128),
        limit: int = Query(default=50, ge=1, le=200),
        user=Depends(identity),
    ):
        """The cross-team service directory: every developer's source of truth."""
        return service.list_catalog(user, q, status, track, cursor, limit)

    @app.get("/v1/catalog/{entry_id}")
    def catalog_get(entry_id: str, user=Depends(identity)):
        return service.get_catalog_entry(user, entry_id)

    @app.post("/v1/catalog", status_code=201)
    def catalog_create(body: CatalogEntry, user=Depends(identity)):
        return service.save_catalog_entry(
            user, body.owner_team, body.model_dump(exclude={"owner_team"})
        )

    @app.post("/v1/catalog/{entry_id}")
    def catalog_update(entry_id: str, body: CatalogUpdate, user=Depends(identity)):
        return service.save_catalog_entry(
            user,
            body.owner_team,
            body.model_dump(exclude={"owner_team", "expected_version"}),
            entry_id,
            body.expected_version,
        )

    from theoremgate.mcp_http import build_mcp_router
    from theoremgate.theoremgate_api import build_theoremgate_router

    app.include_router(build_theoremgate_router(service, identity))
    app.include_router(build_mcp_router(settings, service))
    app.include_router(build_ado_router(service, ado_config, ado_client))

    if settings.slack:
        from theoremgate.slack import build_router

        app.include_router(build_router(service, settings.slack, settings.repositories))

    assets = Path(__file__).parent / "assets"
    if assets.exists():
        app.mount("/assets", StaticFiles(directory=assets), name="assets")

        @app.get("/", include_in_schema=False)
        def dashboard():
            return FileResponse(
                assets / "index.html",
                headers={
                    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; base-uri 'none'",
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                },
            )

    return app
