"""Replay ``derived-state-v1.json`` through a test-only reference projection.

The fixture describes idealized memory derivations (put, derive, quarantine,
restore, review, policy, check). TheoremGate does not own a memory graph, so this
module keeps a tiny *test-only* reference model: it reproduces the 29 expected
projections and then maps each projection onto the pure evaluator to show which
workflow outcome a strict transition would receive.

Labelled differences: the fixture combines revision and restoration generation in
``origin_matches_current``; ``source_revised_since_derivation=None`` is the
proposed unknown projection, not a native provider boolean. No provider release
is exercised here; this is not evidence about any memory engine version.
"""

import hashlib
import json
from pathlib import Path

import pytest

from theoremgate.input_policy import assess_inputs

FIXTURE = Path(__file__).parent / "fixtures" / "work_inputs" / "derived-state-v1.json"
FIXTURE_SHA256 = "5e9b7232b54f596c6ae9b60a1065271674006c2e4b73e9586e82de7b1297ee03"
DATA = json.loads(FIXTURE.read_text(encoding="utf-8"))
STATUS_TO_OBSERVATION = {
    "current": "current",
    "revalidated": "revalidated",
    "stale": "stale",
    "quarantined": "quarantined",
    "unknown": "unknown",
}
EXPECTED_OUTCOME = {
    "current": "eligible",
    "revalidated": "eligible",
    "stale": "hold",
    "unknown": "hold",
    "quarantined": "block",
}


class Reference:
    """Idealized single-scope derivation model; each step index is a unique version."""

    def __init__(self):
        self.rev, self.gen, self.quarantine = {}, {}, {}
        self.derived, self.review, self.policy, self.subject_rev = {}, {}, 0, {}

    def pin(self, item):
        return (self.rev[item], self.gen.get(item, 0))

    def ancestors(self, item):
        result = {}
        for parent in self.derived.get(item, {}).get("parents", []):
            result[parent] = self.pin(parent)
            result.update(self.derived[parent]["ancestors"] if parent in self.derived else {})
        return result

    def apply(self, step, position):
        op = step[0]
        if op == "put":
            self.rev[step[1]] = position
        elif op == "derive":
            item, parents = step[1], step[2]
            self.derived[item] = {"parents": parents, "ancestors": {}}
            self.derived[item]["ancestors"] = self.ancestors(item)
            self.rev[item] = position
        elif op == "quarantine":
            self.quarantine[step[1]] = step[2]
        elif op == "restore":
            self.quarantine.pop(step[1], None)
            self.gen[step[1]] = self.gen.get(step[1], 0) + 1
        elif op == "review":
            item = step[1]
            heads = {key: self.pin(key) for key in self.derived[item]["ancestors"]}
            self.review[item] = (self.rev[item], heads, self.policy)
        elif op == "policy":
            self.policy += 1

    def check(self, item, subset=None):
        pinned = self.derived[item]["ancestors"]
        required = sorted(pinned)
        checked = sorted(set(subset)) if subset is not None else required
        unchecked = [key for key in required if key not in checked]
        changed = [key for key in checked if self.pin(key) != pinned[key]]
        quarantined = [key for key in checked if key in self.quarantine]
        review = self.review.get(item)
        revalidated = (
            review is not None
            and not unchecked
            and not quarantined
            and review[0] == self.rev[item]
            and review[2] == self.policy
            and all(review[1].get(key) == self.pin(key) for key in required)
        )
        if quarantined:
            status = "quarantined"
        elif unchecked:
            status = "unknown"
        elif revalidated:
            status = "revalidated"
        elif changed:
            status = "stale"
        else:
            status = "current"
        # A known mismatch is conclusive even with gaps; otherwise gaps are unresolved.
        origin = False if changed else (None if unchecked else True)
        revised = None if status == "unknown" else status in {"stale", "quarantined"}
        result = {
            "status": status,
            "checked_count": len(checked),
            "required_count": len(required),
            "revalidated": revalidated,
            "source_revised_since_derivation": revised,
            "origin_matches_current": origin,
            "changed_ids": changed,
            "quarantined_ids": quarantined,
            "unchecked_ids": unchecked,
        }
        if quarantined:
            result["quarantine_reason"] = self.quarantine[quarantined[0]]
        return result


def replay(case):
    model, results = Reference(), []
    for position, step in enumerate(case["steps"], start=1):
        if step[0] == "check":
            results.append(model.check(step[1], step[2] if len(step) > 2 else None))
        else:
            model.apply(step, position)
    return results


def test_fixture_is_pinned():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == FIXTURE_SHA256
    assert DATA["format"] == "derived-state/1"
    assert len(DATA["cases"]) == 16
    assert sum(len(case["expect"]) for case in DATA["cases"]) == 29


@pytest.mark.parametrize("case", DATA["cases"], ids=lambda case: case["id"])
def test_reference_projection_matches_fixture(case):
    results = replay(case)
    assert len(results) == len(case["expect"])
    for result, expected in zip(results, case["expect"], strict=True):
        for key, value in expected.items():
            assert type(result[key]) is type(value), (case["id"], key)
            assert result[key] == value, (case["id"], key)


@pytest.mark.parametrize("case", DATA["cases"], ids=lambda case: case["id"])
def test_projection_maps_to_strict_workflow_outcome(case):
    binding = {"team": "demo", "repository": "example", "task": "t-1", "task_version": 1}
    requirement = {
        "id": "r1",
        "kind": "knowledge",
        "logical_id": "subject",
        "revision": "1",
        "mandatory": True,
    }
    for result in replay(case):
        observation = {
            "id": "r1",
            "status": STATUS_TO_OBSERVATION[result["status"]],
            "observed_at": 10.0,
        }
        decision = assess_inputs(binding, [requirement], [observation], "submit", 10.0)
        assert decision["outcome"] == EXPECTED_OUTCOME[result["status"]]
        assert decision["release_authorized"] is False
