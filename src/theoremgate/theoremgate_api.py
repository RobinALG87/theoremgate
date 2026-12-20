"""TheoremGate routes delegate all authority to TheoremGateService."""

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse

from .theoremgate_inputs import (
    ChangeInput,
    ChangeUpdate,
    CompatibilityInput,
    HandoverInput,
    ResumeInput,
    ReworkInput,
    TheoremGateInput,
)
from .theoremgate_service import context_markdown


def build_theoremgate_router(service, identity):
    router = APIRouter(prefix="/v1/teams/{team}")

    @router.get("/tasks/{task_id}/attempts")
    def attempts(team: str, task_id: str, user=Depends(identity)):
        return service.attempts(user, team, task_id)

    @router.get("/tasks/{task_id}/handovers")
    def handovers(team: str, task_id: str, user=Depends(identity)):
        return service.handovers(user, team, task_id)

    @router.post("/tasks/{task_id}/handovers", status_code=201)
    def handover(team: str, task_id: str, body: HandoverInput, user=Depends(identity)):
        return service.handover(user, team, task_id, **body.model_dump(exclude_none=True))

    @router.get("/tasks/{task_id}/context")
    def context(team: str, task_id: str, user=Depends(identity)):
        return service.context(user, team, task_id)

    @router.post("/tasks/{task_id}/contexts", status_code=201)
    def context_create(team: str, task_id: str, body: TheoremGateInput, user=Depends(identity)):
        return service.context(user, team, task_id, persist=True)

    @router.get("/tasks/{task_id}/contexts")
    def context_history(team: str, task_id: str, user=Depends(identity)):
        return service.context_history(user, team, task_id)

    @router.get("/tasks/{task_id}/contexts/{context_id}")
    def context_get(team: str, task_id: str, context_id: str, user=Depends(identity)):
        return service.context_get(user, team, task_id, context_id)

    @router.get("/tasks/{task_id}/contexts/{context_id}/markdown")
    def context_export(team: str, task_id: str, context_id: str, user=Depends(identity)):
        packet = service.context_get(user, team, task_id, context_id)
        return PlainTextResponse(
            context_markdown(packet),
            headers={
                "Content-Disposition": 'attachment; filename="context.md"',
                "Cache-Control": "no-store",
            },
        )

    @router.get("/tasks/{task_id}/eligibility")
    def eligibility(team: str, task_id: str, user=Depends(identity)):
        return service.eligibility(user, team, task_id)

    @router.get("/tasks/{task_id}/input-decisions")
    def input_decisions(team: str, task_id: str, user=Depends(identity)):
        return service.input_decisions(user, team, task_id)

    @router.post("/tasks/{task_id}/rework")
    def rework(team: str, task_id: str, body: ReworkInput, user=Depends(identity)):
        return service.request_rework(user, team, task_id, body.expected_version, body.reason)

    @router.post("/tasks/{task_id}/resume")
    def resume(team: str, task_id: str, body: ResumeInput, user=Depends(identity)):
        return service.resume(user, team, task_id, body.observed_revision)

    @router.get("/tasks/{task_id}/work-item")
    def work_item_get(team: str, task_id: str, user=Depends(identity)):
        return service.work_item_get(user, team, task_id)

    @router.post("/tasks/{task_id}/work-item/refresh")
    def work_item_refresh(team: str, task_id: str, body: TheoremGateInput, user=Depends(identity)):
        return service.work_item_refresh(user, team, task_id)

    @router.get("/changes")
    def changes(team: str, user=Depends(identity)):
        return service.changes(user, team)

    @router.post("/changes", status_code=201)
    def change_create(team: str, body: ChangeInput, user=Depends(identity)):
        return service.change_save(user, team, body.content.model_dump(exclude_none=True))

    @router.get("/changes/{change_id}")
    def change_get(team: str, change_id: str, user=Depends(identity)):
        return service.change_get(user, team, change_id)

    @router.post("/changes/{change_id}")
    def change_update(team: str, change_id: str, body: ChangeUpdate, user=Depends(identity)):
        return service.change_save(
            user,
            team,
            body.content.model_dump(exclude_none=True),
            change_id,
            body.expected_version,
        )

    @router.get("/changes/{change_id}/history")
    def change_history(team: str, change_id: str, user=Depends(identity)):
        return service.change_history(user, team, change_id)

    @router.post("/changes/{change_id}/compatibility")
    def compatibility(team: str, change_id: str, body: CompatibilityInput, user=Depends(identity)):
        return service.record_compatibility(user, team, change_id, **body.model_dump())

    return router
