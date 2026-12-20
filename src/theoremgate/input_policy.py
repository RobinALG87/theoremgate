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
MODES = ("off", "shadow", "strict")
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

REQUIREMENT_KINDS = {"task", "policy", "catalog", "knowledge"}
REQUIREMENT_FIELDS = {"id", "kind", "logical_id", "revision", "mandatory"}
OBSERVATION_FIELDS = {"id", "status", "reason", "observed_at", "valid_until"}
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


def validate_input_policy(value: Any) -> dict[str, Any]:
    """Validate the versioned, opt-in repository ``input_policy`` block."""
    if not isinstance(value, dict) or set(value) - {"version", "mode"}:
        raise ValueError("Unknown input_policy fields")
    if not _is_int(value.get("version")) or value["version"] != POLICY_VERSION:
        raise ValueError("Unsupported input_policy version")
    if value.get("mode") not in MODES:
        raise ValueError("input_policy.mode must be off, shadow or strict")
    return {"version": value["version"], "mode": value["mode"]}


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
    for item in requirements:
        if not isinstance(item, dict) or set(item) != REQUIREMENT_FIELDS:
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
        if item["id"] in indexed:
            raise InputContractError("duplicate requirement")
        indexed[item["id"]] = item
    identities = [(item["kind"], item["logical_id"]) for item in indexed.values()]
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
    for requirement_id in sorted(required):
        requirement = required[requirement_id]
        observation = observed.get(requirement_id)
        status = observation["status"] if observation else "unknown"
        reason = observation.get("reason") if observation else None
        if observation is not None:
            if observation["observed_at"] > now + CLOCK_TOLERANCE_SECONDS:
                status, reason = "unknown", "OBSERVATION_FUTURE"
            elif (
                observation.get("valid_until") is not None
                and observation["valid_until"] <= now
                and status in {"current", "revalidated"}
            ):
                status, reason = "expired", None
        # A requirement nobody observed is a coverage gap, not a provider verdict.
        code = reason or (STATE_REASON.get(status) if observation is not None else None)
        entry: dict[str, Any] = {"id": requirement_id, "kind": requirement["kind"]}
        entry["status"] = status
        if code:
            entry["reason"] = code
        if requirement["mandatory"]:
            projected.append(entry)
            if status in CONCLUSIVE:
                checked.add(requirement_id)
            else:
                unchecked.append(requirement_id)
            if code:
                reasons.add(code)
        else:
            optional_total += 1
            optional_checked += status in CONCLUSIVE
            if code:
                warnings.add(code)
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
    return {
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


# --------------------------------------------------------------------- display

_HEADLINES = {
    "SOURCE_WITHDRAWN": "Stop. A source was withdrawn.",
    "SOURCE_QUARANTINED": "Stop. A source is quarantined.",
    "SOURCE_CONFLICT": "Stop. A source is in conflict with another record.",
    "SOURCE_INACTIVE": "Stop. A required component is no longer active.",
    "SEPARATION_OF_DUTIES": "Stop. The same identity cannot perform this step for its own attempt.",
    "BINDING_MISMATCH": "Stop. The attempt binding does not match this task.",
    "POLICY_PROHIBITS": "Stop. Repository policy prohibits this action.",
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
