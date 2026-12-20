"""Pure input-eligibility evaluation over a server-owned manifest and observations.

Nothing in this module reads a clock, a database, the network, payload roles or
display text. The caller supplies the trusted binding, the frozen requirement
manifest, conclusive or inconclusive observations, transition-level findings and
the trusted check time. The result is a ``work-input-decision/1`` projection.

An assessment describes one check for one action. It is never a reusable
permission: every protected transition asks for a fresh assessment.
"""

from __future__ import annotations

import math
import re
from typing import Any

SCHEMA = "work-input-decision/1"
POLICY_VERSION = 1
POLICY_VERSIONS = (1, 2)
MODES = ("off", "shadow", "strict")
ASSURANCES = frozenset({"local_atomic", "observed"})
ACTIONS = {"claim", "submit", "verify", "approve", "act_on_approval", "view"}
OUTCOMES = ("eligible", "hold", "block")

# Observation vocabulary. ``expired`` and ``unknown`` are inconclusive.
STATES = {
    "current",
    "revalidated",
    "stale",
    "quarantined",
    "revoked",
    "conflict",
    "expired",
    "inactive",
    "unknown",
}
CONCLUSIVE = STATES - {"expired", "unknown"}
STATE_SEVERITY = {
    "current": "eligible",
    "revalidated": "eligible",
    "stale": "hold",
    "expired": "hold",
    "unknown": "hold",
    "quarantined": "block",
    "revoked": "block",
    "conflict": "block",
    "inactive": "block",
}
STATE_REASON = {
    "stale": "SOURCE_REVISED",
    "expired": "EVIDENCE_EXPIRED",
    "unknown": "SOURCE_UNAVAILABLE",
    "quarantined": "SOURCE_QUARANTINED",
    "revoked": "SOURCE_WITHDRAWN",
    "conflict": "SOURCE_CONFLICT",
    "inactive": "SOURCE_INACTIVE",
}

# Stable reason codes. Message text never controls a branch; severity does.
BLOCK_REASONS = {
    "BINDING_MISMATCH",
    "POLICY_PROHIBITS",
    "SEPARATION_OF_DUTIES",
    "SOURCE_CONFLICT",
    "SOURCE_INACTIVE",
    "SOURCE_QUARANTINED",
    "SOURCE_WITHDRAWN",
}
HOLD_REASONS = {
    "ASSURANCE_INSUFFICIENT",
    "ATTEMPT_UNBOUND",
    "COVERAGE_INCOMPLETE",
    "EVIDENCE_EXPIRED",
    "INPUT_CONTRACT_INVALID",
    "MEMBERSHIP_CHANGED",
    "OBSERVATION_FUTURE",
    "POLICY_GENERATION_CHANGED",
    "POLICY_GENERATION_UNKNOWN",
    "PROVIDER_UNAVAILABLE",
    "REQUIREMENTS_CHANGED",
    "SOURCE_REVISED",
    "SOURCE_UNAVAILABLE",
}
REASONS = BLOCK_REASONS | HOLD_REASONS

REQUIREMENT_KINDS = {"task", "policy", "catalog", "knowledge", "memory"}
REQUIREMENT_FIELDS = {"id", "kind", "logical_id", "revision", "mandatory"}
REQUIREMENT_FIELDS_V2 = REQUIREMENT_FIELDS | {"provider", "scope", "source_kind", "source_id"}
OPTIONAL_REQUIREMENT_V2_FIELDS = {
    "eligibility_generation",
    "origin_ref",
    "dependency_revision",
    "review_ref",
    "journal_seq",
    "max_observation_age_seconds",
    "required_assurance",
}
OBSERVATION_FIELDS = {
    "id",
    "status",
    "reason",
    "observed_at",
    "valid_until",
    "assurance",
    "quarantine_reason",
}
QUARANTINE_REASONS = frozenset(
    {
        "withdrawn",
        "disputed",
        "incorrect",
        "expired",
        "unsafe",
        "security",
        "privacy",
        "unspecified",
    }
)
MAX_MEMORY_SOURCES = 16
MAX_OBSERVATION_AGE_SECONDS = 86400.0
MEMORY_SOURCE_FIELDS = {
    "provider",
    "purpose",
    "mandatory",
    "required_assurance",
    "max_observation_age_seconds",
    "on_unavailable",
}
REQUIRED_MEMORY_SOURCE_FIELDS = {
    "provider",
    "purpose",
    "mandatory",
    "required_assurance",
    "max_observation_age_seconds",
}
BINDING_FIELDS = {
    "team",
    "repository",
    "task",
    "attempt",
    "context_id",
    "manifest_id",
    "policy_generation",
    "task_version",
}
REQUIRED_BINDING_FIELDS = {"team", "repository", "task", "task_version"}
MAX_REQUIREMENTS = 2000
CLOCK_TOLERANCE_SECONDS = 5.0
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}")
SOURCE_ID_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,160}")


class InputContractError(ValueError):
    """A manifest, observation or binding violates the closed contract."""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_time(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(IDENTIFIER.fullmatch(value))


def _source_id(value: Any) -> bool:
    return isinstance(value, str) and bool(SOURCE_ID_PATTERN.fullmatch(value))


def _validate_memory_sources(sources: Any) -> list[dict[str, Any]]:
    if not isinstance(sources, list) or len(sources) > MAX_MEMORY_SOURCES:
        raise ValueError("input_policy.memory_sources must be a bounded list")
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for raw in sources:
        if not isinstance(raw, dict):
            raise ValueError("input_policy.memory_sources entries must be objects")
        if set(raw) - MEMORY_SOURCE_FIELDS:
            raise ValueError("Unknown input_policy.memory_sources fields")
        if not REQUIRED_MEMORY_SOURCE_FIELDS.issubset(raw):
            raise ValueError("Incomplete input_policy.memory_sources entry")
        provider = raw["provider"]
        purpose = raw["purpose"]
        if not _identifier(provider) or provider == "theoremgate":
            raise ValueError("Invalid memory source provider")
        if not _identifier(purpose):
            raise ValueError("Invalid memory source purpose")
        if not isinstance(raw["mandatory"], bool):
            raise ValueError("memory_sources.mandatory must be a boolean")
        assurance = raw["required_assurance"]
        if assurance not in ASSURANCES:
            raise ValueError("memory_sources.required_assurance must be observed or local_atomic")
        max_age = raw["max_observation_age_seconds"]
        if not _is_time(max_age) or max_age <= 0 or max_age > MAX_OBSERVATION_AGE_SECONDS:
            raise ValueError("memory_sources.max_observation_age_seconds must be in (0, 86400]")
        on_unavail = raw.get("on_unavailable", "hold")
        if on_unavail != "hold":
            raise ValueError("memory_sources.on_unavailable may only be 'hold'")
        key = (provider, purpose)
        if key in seen:
            raise ValueError("Duplicate memory source (provider, purpose)")
        seen.add(key)
        entry: dict[str, Any] = {
            "provider": provider,
            "purpose": purpose,
            "mandatory": raw["mandatory"],
            "required_assurance": assurance,
            "max_observation_age_seconds": float(max_age),
        }
        if "on_unavailable" in raw:
            entry["on_unavailable"] = on_unavail
        normalized.append(entry)
    return normalized


def validate_input_policy(value: Any) -> dict[str, Any]:
    """Validate the versioned, opt-in repository ``input_policy`` block."""
    if not isinstance(value, dict):
        raise ValueError("input_policy must be an object")
    version = value.get("version")
    if not _is_int(version) or version not in POLICY_VERSIONS:
        raise ValueError("Unsupported input_policy version")
    if version == 1:
        if set(value) - {"version", "mode"}:
            raise ValueError("Unknown input_policy fields")
        if value.get("mode") not in MODES:
            raise ValueError("input_policy.mode must be off, shadow or strict")
        return {"version": 1, "mode": value["mode"]}
    if set(value) - {"version", "mode", "memory_sources"}:
        raise ValueError("Unknown input_policy fields")
    if value.get("mode") not in MODES:
        raise ValueError("input_policy.mode must be off, shadow or strict")
    if "memory_sources" not in value:
        raise ValueError("input_policy version 2 requires memory_sources")
    sources = _validate_memory_sources(value["memory_sources"])
    if not sources:
        raise ValueError("input_policy.memory_sources must be non-empty for version 2")
    return {"version": 2, "mode": value["mode"], "memory_sources": sources}


def _validate_binding(binding: Any) -> None:
    if not isinstance(binding, dict) or set(binding) - BINDING_FIELDS:
        raise InputContractError("invalid binding fields")
    if not REQUIRED_BINDING_FIELDS.issubset(binding):
        raise InputContractError("incomplete binding")
    for key in ("team", "repository", "task"):
        if not _identifier(binding[key]):
            raise InputContractError("invalid binding identity")
    if not _is_int(binding["task_version"]) or binding["task_version"] < 1:
        raise InputContractError("invalid task version")
    attempt = binding.get("attempt")
    if attempt is not None and (not _is_int(attempt) or attempt < 1):
        raise InputContractError("invalid attempt")
    for key in ("context_id", "manifest_id", "policy_generation"):
        if binding.get(key) is not None and not _identifier(binding[key]):
            raise InputContractError("invalid binding reference")


def _validate_requirements(requirements: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(requirements, list) or len(requirements) > MAX_REQUIREMENTS:
        raise InputContractError("invalid requirement list")
    indexed: dict[str, dict[str, Any]] = {}
    identities: list[tuple[str, ...]] = []
    for item in requirements:
        if not isinstance(item, dict):
            raise InputContractError("invalid requirement fields")
        keys = set(item)
        if keys == REQUIREMENT_FIELDS:
            is_v2 = False
        elif REQUIREMENT_FIELDS_V2.issubset(keys) and not (
            keys - REQUIREMENT_FIELDS_V2 - OPTIONAL_REQUIREMENT_V2_FIELDS
        ):
            is_v2 = True
        else:
            raise InputContractError("invalid requirement fields")
        if (
            not _identifier(item["id"])
            or item["kind"] not in REQUIREMENT_KINDS
            or not _identifier(item["logical_id"])
            or not isinstance(item["revision"], str)
            or not item["revision"]
            or len(item["revision"]) > 200
            or not isinstance(item["mandatory"], bool)
        ):
            raise InputContractError("invalid requirement")
        if is_v2:
            if (
                not _identifier(item["provider"])
                or not _identifier(item["scope"])
                or not _identifier(item["source_kind"])
                or not _source_id(item["source_id"])
            ):
                raise InputContractError("invalid requirement identity")
            if item.get("required_assurance") is not None and (
                item["required_assurance"] not in ASSURANCES
            ):
                raise InputContractError("invalid required_assurance")
            max_age = item.get("max_observation_age_seconds")
            if max_age is not None and (
                not _is_time(max_age) or max_age <= 0 or max_age > MAX_OBSERVATION_AGE_SECONDS
            ):
                raise InputContractError("invalid max_observation_age_seconds")
            for int_key in ("journal_seq", "eligibility_generation"):
                val = item.get(int_key)
                if val is not None and (not _is_int(val) or val < 0):
                    raise InputContractError(f"invalid {int_key}")
            for str_key in ("origin_ref", "dependency_revision", "review_ref"):
                val = item.get(str_key)
                if val is not None and (
                    not isinstance(val, str) or "\x00" in val or len(val) > 256
                ):
                    raise InputContractError(f"invalid {str_key}")
            identities.append(
                (
                    item["provider"],
                    item["scope"],
                    item["kind"],
                    item["source_kind"],
                    item["source_id"],
                )
            )
        else:
            if item["kind"] == "memory":
                raise InputContractError("memory requirement requires v2 identity fields")
            identities.append((item["kind"], item["logical_id"]))
        if item["id"] in indexed:
            raise InputContractError("duplicate requirement")
        indexed[item["id"]] = item
    if len(set(identities)) != len(identities):
        raise InputContractError("duplicate requirement identity")
    return indexed


def _validate_observations(observations: Any, requirements: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(observations, list) or len(observations) > MAX_REQUIREMENTS:
        raise InputContractError("invalid observation list")
    indexed: dict[str, dict[str, Any]] = {}
    for item in observations:
        if not isinstance(item, dict) or set(item) - OBSERVATION_FIELDS:
            raise InputContractError("invalid observation fields")
        if not {"id", "status", "observed_at"}.issubset(item):
            raise InputContractError("incomplete observation")
        if item["id"] not in requirements:
            raise InputContractError("observation for an undeclared requirement")
        if item["id"] in indexed:
            raise InputContractError("duplicate observation")
        if item["status"] not in STATES:
            raise InputContractError("unknown observation status")
        if not _is_time(item["observed_at"]):
            raise InputContractError("invalid observation time")
        if "valid_until" in item and item["valid_until"] is not None:
            if not _is_time(item["valid_until"]):
                raise InputContractError("invalid observation expiry")
            if item["valid_until"] < item["observed_at"]:
                raise InputContractError("observation expires before observed_at")
        assurance = item.get("assurance")
        if assurance is not None and assurance not in ASSURANCES:
            raise InputContractError("unknown observation assurance")
        quarantine_reason = item.get("quarantine_reason")
        if quarantine_reason is not None and quarantine_reason not in QUARANTINE_REASONS:
            raise InputContractError("unknown quarantine reason")
        reason = item.get("reason")
        if reason is not None and reason not in REASONS:
            raise InputContractError("unknown reason code")
        indexed[item["id"]] = item
    return indexed


def _sorted_reasons(reasons: set[str]) -> list[str]:
    return sorted(reasons, key=lambda code: (code not in BLOCK_REASONS, code))


def assess_inputs(
    binding: dict[str, Any],
    requirements: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    action: str,
    now: float,
    *,
    enumeration_complete: bool = True,
    findings: list[str] | tuple[str, ...] = (),
) -> dict[str, Any]:
    """Apply observations to one action. Raises :class:`InputContractError` on bad shape.

    ``findings`` are transition-level reason codes computed by the trusted caller,
    for example a policy generation change or a separation-of-duties violation.
    """
    if action not in ACTIONS:
        raise InputContractError("unknown action")
    if not _is_time(now):
        raise InputContractError("invalid check time")
    if not isinstance(enumeration_complete, bool):
        raise InputContractError("invalid enumeration flag")
    if not isinstance(findings, list | tuple) or any(code not in REASONS for code in findings):
        raise InputContractError("unknown finding")
    _validate_binding(binding)
    required = _validate_requirements(requirements)
    observed = _validate_observations(observations, required)

    reasons: set[str] = set(findings)
    warnings: set[str] = set()
    projected: list[dict[str, Any]] = []
    checked: set[str] = set()
    unchecked: list[str] = []
    optional_total = 0
    optional_checked = 0
    mandatory_assurances: list[str] = []
    mandatory_expiries: list[float] = []
    saw_assurance_or_expiry = False
    for requirement_id in sorted(required):
        requirement = required[requirement_id]
        observation = observed.get(requirement_id)
        status = observation["status"] if observation else "unknown"
        reason = observation.get("reason") if observation else None
        extra_reasons: list[str] = []
        assurance = observation.get("assurance") if observation else None
        valid_until = observation.get("valid_until") if observation else None
        quarantine_reason = observation.get("quarantine_reason") if observation else None
        if assurance is not None or valid_until is not None:
            saw_assurance_or_expiry = True
        if observation is not None:
            is_block = status in {"quarantined", "revoked", "conflict", "inactive"} or (
                reason in BLOCK_REASONS
            )
            if observation["observed_at"] > now + CLOCK_TOLERANCE_SECONDS:
                if is_block:
                    extra_reasons.append("OBSERVATION_FUTURE")
                else:
                    status, reason = "unknown", "OBSERVATION_FUTURE"
            elif (
                valid_until is not None
                and valid_until <= now
                and status in {"current", "revalidated"}
            ):
                status, reason = "expired", None
            elif (
                requirement.get("max_observation_age_seconds") is not None
                and (now - observation["observed_at"]) > requirement["max_observation_age_seconds"]
                and status in {"current", "revalidated"}
            ):
                status, reason = "expired", None
            if (
                requirement.get("required_assurance") == "local_atomic"
                and assurance != "local_atomic"
            ):
                extra_reasons.append("ASSURANCE_INSUFFICIENT")
        # A requirement nobody observed is a coverage gap, not a provider verdict.
        code = reason or (STATE_REASON.get(status) if observation is not None else None)
        entry: dict[str, Any] = {"id": requirement_id, "kind": requirement["kind"]}
        entry["status"] = status
        if code:
            entry["reason"] = code
        if quarantine_reason is not None:
            entry["quarantine_reason"] = quarantine_reason
        if assurance is not None:
            entry["assurance"] = assurance
        if valid_until is not None:
            entry["valid_until"] = float(valid_until)
        if requirement["mandatory"]:
            projected.append(entry)
            if status in CONCLUSIVE and "ASSURANCE_INSUFFICIENT" not in extra_reasons:
                checked.add(requirement_id)
            else:
                unchecked.append(requirement_id)
            if code:
                reasons.add(code)
            reasons.update(extra_reasons)
            if assurance is not None:
                mandatory_assurances.append(assurance)
            if valid_until is not None:
                mandatory_expiries.append(float(valid_until))
        else:
            optional_total += 1
            optional_checked += status in CONCLUSIVE
            if code:
                warnings.add(code)
            warnings.update(extra_reasons)
            projected.append({**entry, "optional": True})

    mandatory_total = sum(1 for item in required.values() if item["mandatory"])
    coverage_complete = enumeration_complete and len(checked) == mandatory_total
    if not coverage_complete:
        reasons.add("COVERAGE_INCOMPLETE")
    if any(code in BLOCK_REASONS for code in reasons):
        outcome = "block"
    elif reasons:
        outcome = "hold"
    else:
        outcome = "eligible"
    result: dict[str, Any] = {
        "schema": SCHEMA,
        "binding": dict(binding),
        "action": action,
        "checked_at": float(now),
        "coverage": {
            "unit": "required_reference",
            "required_count": mandatory_total if enumeration_complete else None,
            "checked_count": len(checked),
            "coverage_complete": coverage_complete,
            "unchecked_ids": unchecked,
            "optional_count": optional_total,
            "optional_checked_count": optional_checked,
        },
        "observations": projected,
        "reason_codes": _sorted_reasons(reasons),
        "warnings": sorted(warnings),
        "outcome": outcome,
        "release_authorized": False,
    }
    if saw_assurance_or_expiry:
        if mandatory_assurances:
            result["assurance"] = (
                "observed" if "observed" in mandatory_assurances else "local_atomic"
            )
        if mandatory_expiries:
            result["valid_until"] = min(mandatory_expiries)
    return result


# --------------------------------------------------------------------- display

_HEADLINES = {
    "SOURCE_WITHDRAWN": "Stop. A source was withdrawn.",
    "SOURCE_QUARANTINED": "Stop. A source is quarantined.",
    "SOURCE_CONFLICT": "Stop. A source is in conflict with another record.",
    "SOURCE_INACTIVE": "Stop. A required component is no longer active.",
    "SEPARATION_OF_DUTIES": "Stop. The same identity cannot perform this step for its own attempt.",
    "BINDING_MISMATCH": "Stop. The attempt binding does not match this task.",
    "POLICY_PROHIBITS": "Stop. Repository policy prohibits this action.",
    "ASSURANCE_INSUFFICIENT": "Held. Provider assurance is weaker than repository policy requires.",
    "ATTEMPT_UNBOUND": "Held. This attempt has no input binding.",
    "POLICY_GENERATION_CHANGED": "Held. Repository policy changed after this attempt started.",
    "POLICY_GENERATION_UNKNOWN": "Held. The repository policy generation cannot be established.",
    "REQUIREMENTS_CHANGED": "Held. Task requirements changed after this attempt started.",
    "MEMBERSHIP_CHANGED": "Held. A new required source was added after this attempt started.",
    "SOURCE_REVISED": "Held. A required source changed after this attempt started.",
    "SOURCE_UNAVAILABLE": "Held. A required source is unavailable.",
    "EVIDENCE_EXPIRED": "Held. A required observation has expired.",
    "PROVIDER_UNAVAILABLE": "Held. Current status unavailable. Retry the source check.",
    "INPUT_CONTRACT_INVALID": "Held. The input record is malformed.",
    "OBSERVATION_FUTURE": "Held. An observation carries an untrusted time.",
    "COVERAGE_INCOMPLETE": "Held. Not every required source could be checked.",
}
_NEXT_STEPS = {
    "block": "Ask the source owner or an administrator to repair or replace it, then start a new attempt.",
    "hold": "Save a handover or request rework, then claim a new attempt against current inputs.",
    "eligible": "Proceed with this step only; it is not release approval.",
}


def status_text(decision: dict[str, Any]) -> list[str]:
    """Plain status lines built only from codes and counts, never stored prose."""
    coverage = decision["coverage"]
    outcome = decision["outcome"]
    if outcome == "eligible":
        headline = "Eligible."
    else:
        headline = _HEADLINES.get(decision["reason_codes"][0], "Held.")
    required = coverage["required_count"]
    if required is None:
        counted = (
            f"{coverage['checked_count']} required references were checked; "
            "the required set could not be fully enumerated."
        )
    elif outcome == "eligible":
        counted = f"All {required} required references matched."
    else:
        counted = f"{coverage['checked_count']} of {required} required references were checked."
    mode = decision.get("mode")
    lines = [headline, counted, _NEXT_STEPS[outcome]]
    if mode == "shadow":
        lines.insert(0, "Shadow mode: this assessment is recorded but NOT enforced.")
    lines.append("Release authorized: no.")
    return lines


def status_markdown(decision: dict[str, Any]) -> str:
    """Render the trusted status header ahead of any optional content."""
    lines = [
        "## Input eligibility",
        "",
        f"**{decision['outcome'].upper()}** for `{decision['action']}`",
        "",
    ]
    lines.extend(f"- {line}" for line in status_text(decision))
    if decision["reason_codes"]:
        lines.append("- Reasons: " + ", ".join(f"`{code}`" for code in decision["reason_codes"]))
    return "\n".join(lines) + "\n"
