"""Pure evaluator contract: closed shapes, coverage, precedence and display."""

import copy
import json
from pathlib import Path

import pytest

from theoremgate.input_policy import (
    InputContractError,
    assess_inputs,
    status_markdown,
    status_text,
    validate_input_policy,
)

FIXTURES = Path(__file__).parent / "fixtures" / "work_inputs"
DECISIONS = json.loads((FIXTURES / "decisions-v1.json").read_text(encoding="utf-8"))
BINDING = DECISIONS["binding"]
NOW = DECISIONS["now"]


def requirement(identifier, mandatory=True, kind="knowledge"):
    return {
        "id": identifier,
        "kind": kind,
        "logical_id": "source-" + identifier,
        "revision": "1",
        "mandatory": mandatory,
    }


def observed(items):
    return [{"observed_at": NOW, **item} for item in items]


@pytest.mark.parametrize("case", DECISIONS["cases"], ids=lambda case: case["id"])
def test_decision_fixture_cases(case):
    result = assess_inputs(
        BINDING,
        [requirement(identifier) for identifier in case["requirements"]],
        observed(case["observations"]),
        case["action"],
        NOW,
    )
    coverage = result["coverage"]
    expect = case["expect"]
    assert result["outcome"] == expect["outcome"]
    assert coverage["required_count"] == expect["required_count"]
    assert coverage["checked_count"] == expect["checked_count"]
    assert coverage["coverage_complete"] is expect["coverage_complete"]
    assert coverage["unchecked_ids"] == expect["unchecked_ids"]
    assert result["reason_codes"] == expect["reason_codes"]
    assert result["release_authorized"] is False
    assert result["schema"] == "work-input-decision/1"


def test_incomplete_enumeration_reports_unknown_total():
    result = assess_inputs(
        BINDING,
        [requirement("r1")],
        observed([{"id": "r1", "status": "current"}]),
        "submit",
        NOW,
        enumeration_complete=False,
    )
    assert result["coverage"]["required_count"] is None
    assert result["coverage"]["coverage_complete"] is False
    assert result["outcome"] == "hold"
    assert "could not be fully enumerated" in status_text(result)[1]


def test_optional_warning_stays_visible_without_holding():
    result = assess_inputs(
        BINDING,
        [requirement("r1"), requirement("r2", mandatory=False)],
        observed([{"id": "r1", "status": "current"}, {"id": "r2", "status": "stale"}]),
        "submit",
        NOW,
    )
    assert result["outcome"] == "eligible"
    assert result["warnings"] == ["SOURCE_REVISED"]
    assert result["coverage"]["optional_count"] == 1


def test_findings_participate_in_precedence():
    current = observed([{"id": "r1", "status": "current"}])
    held = assess_inputs(
        BINDING, [requirement("r1")], current, "submit", NOW, findings=["POLICY_GENERATION_CHANGED"]
    )
    blocked = assess_inputs(
        BINDING,
        [requirement("r1")],
        current,
        "approve",
        NOW,
        findings=["POLICY_GENERATION_CHANGED", "SEPARATION_OF_DUTIES"],
    )
    assert held["outcome"] == "hold"
    assert blocked["outcome"] == "block"
    assert blocked["reason_codes"][0] == "SEPARATION_OF_DUTIES"


def test_future_observation_is_not_conclusive():
    result = assess_inputs(
        BINDING,
        [requirement("r1")],
        [{"id": "r1", "status": "current", "observed_at": NOW + 60}],
        "submit",
        NOW,
    )
    assert result["outcome"] == "hold"
    assert "OBSERVATION_FUTURE" in result["reason_codes"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b, r, o: r.append(copy.deepcopy(r[0])),  # duplicate requirement ID
        lambda b, r, o: o.append(copy.deepcopy(o[0])),  # duplicate observation
        lambda b, r, o: o[0].update(status="green"),  # unknown vocabulary
        lambda b, r, o: o[0].update(id="r9"),  # undeclared requirement
        lambda b, r, o: o[0].update(extra=True),  # unknown observation field
        lambda b, r, o: r[0].update(mandatory=1),  # non-boolean flag
        lambda b, r, o: r[0].pop("revision"),  # missing field
        lambda b, r, o: b.update(task_version=True),  # boolean count
        lambda b, r, o: b.update(release_authorized=True),  # unexpected identity field
        lambda b, r, o: o[0].update(reason="LOOKS_FINE"),  # unknown reason code
        lambda b, r, o: o[0].update(observed_at=float("nan")),
    ],
)
def test_malformed_envelopes_are_rejected(mutate):
    binding = copy.deepcopy(BINDING)
    requirements = [requirement("r1")]
    observations = observed([{"id": "r1", "status": "current"}])
    mutate(binding, requirements, observations)
    with pytest.raises(InputContractError):
        assess_inputs(binding, requirements, observations, "submit", NOW)


def test_unknown_action_and_finding_are_rejected():
    with pytest.raises(InputContractError):
        assess_inputs(BINDING, [], [], "release", NOW)
    with pytest.raises(InputContractError):
        assess_inputs(BINDING, [], [], "submit", NOW, findings=["ALL_GOOD"])


def test_evaluator_is_deterministic_and_does_not_mutate_inputs():
    requirements = [requirement("r2"), requirement("r1")]
    observations = observed([{"id": "r2", "status": "stale"}, {"id": "r1", "status": "current"}])
    snapshot = copy.deepcopy((requirements, observations))
    first = assess_inputs(BINDING, requirements, observations, "submit", NOW)
    second = assess_inputs(
        BINDING, list(reversed(requirements)), list(reversed(observations)), "submit", NOW
    )
    assert first == second
    assert (requirements, observations) == snapshot
    assert [item["id"] for item in first["observations"]] == ["r1", "r2"]


def test_status_markdown_puts_status_first_and_uses_codes_only():
    result = assess_inputs(
        BINDING,
        [requirement("r1")],
        observed([{"id": "r1", "status": "quarantined", "reason": "SOURCE_WITHDRAWN"}]),
        "approve",
        NOW,
    )
    markdown = status_markdown(result)
    assert markdown.startswith("## Input eligibility\n\n**BLOCK**")
    assert "Stop. A source was withdrawn." in markdown
    assert "Release authorized: no." in markdown
    shadow = status_text({**result, "mode": "shadow"})
    assert shadow[0].startswith("Shadow mode") and "NOT enforced" in shadow[0]


@pytest.mark.parametrize(
    "value",
    [
        {"version": 1, "mode": "strict", "extra": 1},
        {"version": 2, "mode": "strict"},
        {"version": True, "mode": "strict"},
        {"version": 1, "mode": "enforce"},
        {"mode": "strict"},
        "strict",
    ],
)
def test_input_policy_config_is_closed_and_versioned(value):
    with pytest.raises(ValueError):
        validate_input_policy(value)


def test_input_policy_config_accepts_supported_modes():
    for mode in ("off", "shadow", "strict"):
        assert validate_input_policy({"version": 1, "mode": mode}) == {"version": 1, "mode": mode}
