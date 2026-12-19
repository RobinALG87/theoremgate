"""Strict, server-owned environment profiles used as reference material."""

import hashlib
import json
import re
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

_IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_OS = {"windows", "linux", "macos"}


def _strict_list(value, field: str):
    if not isinstance(value, list):
        raise ValueError(f"{field} must be a list")
    if len(value) > 16:
        raise ValueError(f"{field} has too many entries")
    return value


class ToolchainRequirement(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    name: StrictStr
    version: StrictStr

    @field_validator("name", "version")
    @classmethod
    def valid_text(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > 80 or "\x00" in value:
            raise ValueError("toolchain fields must be non-blank text of at most 80 characters")
        return value


class EnvironmentProfile(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    id: StrictStr
    version: StrictStr
    os: StrictStr
    toolchain: list[ToolchainRequirement] = Field(max_length=16)
    build: Annotated[list[StrictStr], Field(min_length=1, max_length=16)]
    test: Annotated[list[StrictStr], Field(min_length=1, max_length=16)]
    start: Annotated[list[StrictStr], Field(max_length=16)] = Field(default_factory=list)
    limitations: Annotated[list[StrictStr], Field(max_length=16)] = Field(default_factory=list)

    @field_validator("toolchain", "build", "test", "start", "limitations", mode="before")
    @classmethod
    def strict_lists(cls, value, info):
        return _strict_list(value, info.field_name)

    @field_validator("id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        if not _IDENTIFIER.fullmatch(value):
            raise ValueError("profile id must be an identifier of at most 80 characters")
        return value

    @field_validator("version")
    @classmethod
    def valid_version(cls, value: str) -> str:
        if not value.strip() or len(value) > 80 or "\x00" in value:
            raise ValueError("profile version must be non-blank text of at most 80 characters")
        return value.strip()

    @field_validator("os")
    @classmethod
    def valid_os(cls, value: str) -> str:
        if value not in _OS:
            raise ValueError("profile os must be windows, linux or macos")
        return value

    @field_validator("build", "test", "start", "limitations")
    @classmethod
    def valid_commands(cls, values: list[str]) -> list[str]:
        result = []
        for value in values:
            value = value.strip()
            if not value or len(value) > 2000 or "\x00" in value:
                raise ValueError(
                    "profile commands must be non-blank text of at most 2000 characters"
                )
            result.append(value)
        return result


def validate_environment(value: dict) -> dict:
    """Validate and normalize a repository environment profile."""
    if not isinstance(value, dict):
        raise ValueError("environment profile must be an object")
    try:
        return EnvironmentProfile.model_validate(value).model_dump(mode="python")
    except ValueError as exc:
        raise ValueError("Invalid environment profile") from exc


def environment_digest(value: dict) -> str:
    """Return the SHA-256 digest of the canonical normalized profile JSON."""
    normalized = validate_environment(value)
    encoded = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
