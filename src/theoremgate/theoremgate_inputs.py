"""Strict portable request schemas shared by HTTP and MCP."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

Revision = Annotated[str, Field(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")]
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")]
Text = Annotated[str, Field(min_length=1, max_length=2000)]


class TheoremGateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class HandoverContent(TheoremGateInput):
    revision: Revision
    recovery_url: Text
    completed: list[Text] = Field(max_length=32)
    remaining: list[Text] = Field(max_length=32)
    blockers: list[Text] = Field(default_factory=list, max_length=32)
    decisions: list[Text] = Field(default_factory=list, max_length=32)
    next_action: Text
    context_id: Identifier | None = None
    environment_digest: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = None


class HandoverInput(TheoremGateInput):
    expected_version: int = Field(ge=1)
    lease_token: str = Field(min_length=1, max_length=128)
    content: HandoverContent
    release_claim: bool = False


class ResumeInput(TheoremGateInput):
    observed_revision: Revision


class ReworkInput(TheoremGateInput):
    expected_version: int = Field(ge=1)
    reason: Text


class DeliveryTarget(TheoremGateInput):
    product: Literal["legacy", "current", "shared"]
    repository: Identifier
    disposition: Literal["required", "not_applicable", "deferred"]
    reason: Annotated[str, Field(min_length=1, max_length=1000)] | None = None
    task_id: Annotated[str, Field(min_length=1, max_length=120)] | None = None
    consumption: Literal["package", "service", "adapter", "code_port"] = "adapter"
    supported_version: Annotated[str, Field(min_length=1, max_length=80)] = "current"
    release_reference: Annotated[str, Field(min_length=1, max_length=500)] | None = None


class ChangeContent(TheoremGateInput):
    title: str = Field(min_length=1, max_length=200)
    owner: Identifier
    targets: list[DeliveryTarget] = Field(min_length=1, max_length=32)


class ChangeInput(TheoremGateInput):
    content: ChangeContent


class ChangeUpdate(ChangeInput):
    expected_version: int = Field(ge=1)


class CompatibilityInput(TheoremGateInput):
    expected_version: int = Field(ge=1)
    target_key_value: str = Field(min_length=1, max_length=300)
    consumer_revision: Revision
    provider_revision: Revision
    evidence_url: str = Field(min_length=1, max_length=500)
    result: Literal["passed", "failed"]
