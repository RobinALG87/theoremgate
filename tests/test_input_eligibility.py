"""P1: strict, shadow and legacy input eligibility in one local workflow.

Synthetic identities and sources only. Each test uses fresh SQLite storage and a
controllable clock. IDs refer to the acceptance matrix (T01-T15, R03-R06, U03).
"""

import hashlib
import json
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from theoremgate.api import create_app
from theoremgate.config import Settings
from theoremgate.input_store import SCHEMA_VERSION
from theoremgate.mcp_http import ServiceAdapter
from theoremgate.mcp_tools import dispatch
from theoremgate.service import TheoremGateService
from theoremgate.store import Store, TheoremGateError

SHA = "a" * 40
REV = "b" * 40
REV2 = "c" * 40
ROLES = {
    "alice": "worker",
    "bob": "worker",
    "owner": "worker",
    "verifier": "verifier",
    "reviewer": "reviewer",
    "admin": "admin",
}
TOKENS = {actor: f"{actor}-synthetic-input-eligibility-token" for actor in ROLES}
CHECKS = [
    {
        "id": "pytest",
        "status": "passed",
        "exit_code": 0,
        "tests": 4,
        "failures": 0,
        "errors": 0,
        "skipped": 0,
    }
]


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def repositories(mode="strict", guidance="Guidance A."):
    policy = {"required_checks": ["pytest"], "test_checks": ["pytest"], "guidance": guidance}
    if mode is not None:
        policy["input_policy"] = {"version": 1, "mode": mode}
    return {"demo": policy, "legacy": {"required_checks": ["pytest"]}}


def make(tmp_path, mode="strict", clock=None, guidance="Guidance A.", db="flow.db"):
    settings = Settings(
        db_path=tmp_path / db,
        tokens=[
            {
                "actor": actor,
                "teams": ["alpha"],
                "role": role,
                "kind": "human",
                "token_sha256": hashlib.sha256(TOKENS[actor].encode()).hexdigest(),
            }
            for actor, role in ROLES.items()
        ],
        repositories=repositories(mode, guidance),
    )
    clock = clock or Clock()
    service = TheoremGateService(settings, Store(settings.db_path, clock=clock))
    users = {
        actor: {"actor": actor, "teams": ["alpha"], "role": role, "kind": "human"}
        for actor, role in ROLES.items()
    }
    return service, users, clock


def knowledge(service, content, document_id=None, version=None, status="published"):
    body = {
        "title": "Synthetic port runbook",
        "kind": "runbook",
        "content": content,
        "status": status,
        "provenance": {
            "source_url": "https://example.test/synthetic-source",
            "source_version": "v1",
            "owner": "admin",
            "repositories": ["demo"],
        },
    }
    return service.store.save_knowledge(
        "alpha", "admin", "admin", body, document_id, version, repositories={"demo": {}}
    )


def create(service, users, repository="demo", owner="owner"):
    return service.create_task(users[owner], "alpha", "Synthetic task", repository, SHA)


def claim(service, users, task, actor="alice"):
    current = service.store.get_task("alpha", task["id"])
    return service.claim(users[actor], "alpha", task["id"], current["version"])


def submit(service, users, claimed, actor="alice", revision=REV):
    return service.submit(
        users[actor],
        "alpha",
        claimed["id"],
        claimed["version"],
        claimed["lease_token"],
        revision,
        "Synthetic change.",
    )


def verify(service, users, task, actor="verifier", revision=REV):
    current = service.store.get_task("alpha", task["id"])
    return service.evidence(users[actor], "alpha", task["id"], current["version"], revision, CHECKS)


def approve(service, users, task, actor="reviewer", decision="approved"):
    current = service.store.get_task("alpha", task["id"])
    return service.review(users[actor], "alpha", task["id"], current["version"], decision)


def handover_release(service, users, claimed, actor="alice"):
    current = service.store.get_task("alpha", claimed["id"])
    return service.handover(
        users[actor],
        "alpha",
        claimed["id"],
        current["version"],
        claimed["lease_token"],
        {
            "revision": REV,
            "recovery_url": "https://example.test/synthetic/recovery",
            "completed": ["Partial work."],
            "remaining": ["Repair inputs."],
            "next_action": "Reclaim against current inputs.",
        },
        release_claim=True,
    )


def decisions(service, task_id):
    with sqlite3.connect(service.store.path) as conn:
        return [
            json.loads(row[0])
            for row in conn.execute(
                "SELECT body FROM input_assessments WHERE task_id=? ORDER BY seq", (task_id,)
            )
        ]


def refusal(excinfo):
    error = excinfo.value
    assert error.status == 409
    assert error.code in {"input_eligibility_hold", "input_eligibility_block"}
    return error.decision


# --------------------------------------------------------------------- T01


def test_t01_clean_strict_workflow_binds_attempt_and_keeps_release_false(tmp_path):
    service, users, _ = make(tmp_path)
    knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    assert claimed["input_decision"]["outcome"] == "eligible"
    assert claimed["input_decision"]["enforced"] is True
    attempt = service.attempts(users["alice"], "alpha", task["id"])["items"][-1]
    binding = attempt["input_binding"]
    assert binding["manifest_id"].startswith("manifest-")
    assert binding["context_id"].startswith("context-")
    submitted = submit(service, users, claimed)
    assert submitted["state"] == "awaiting_verification"
    verified = verify(service, users, task)
    assert verified["state"] == "ready_for_review"
    approved = approve(service, users, task)
    assert approved["state"] == "approved"
    assert approved["release_authorized"] is False
    recorded = decisions(service, task["id"])
    assert [item["action"] for item in recorded] == ["claim", "submit", "verify", "approve"]
    assert all(item["outcome"] == "eligible" for item in recorded)
    assert all(item["release_authorized"] is False for item in recorded)
    assert {item["binding"]["manifest_id"] for item in recorded[1:]} == {binding["manifest_id"]}


# --------------------------------------------------------------------- T03


def test_t03_knowledge_aba_after_claim_holds_submission_and_repair_succeeds(tmp_path):
    service, users, _ = make(tmp_path)
    document = knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    changed = knowledge(service, "Use port 9090.", document["id"], 1)
    knowledge(service, "Use port 8080.", document["id"], changed["version"])
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    decision = refusal(excinfo)
    assert decision["outcome"] == "hold"
    assert "SOURCE_REVISED" in decision["reason_codes"]
    assert service.store.get_task("alpha", task["id"])["state"] == "claimed"
    assert decisions(service, task["id"])[-1]["outcome"] == "hold"
    # Safe exit, then a new attempt bound to the current inputs.
    handover_release(service, users, claimed)
    again = claim(service, users, task, "bob")
    assert again["current_attempt_no"] == 2
    submit(service, users, again, "bob")
    verify(service, users, task)
    assert approve(service, users, task)["state"] == "approved"
    attempts = service.attempts(users["alice"], "alpha", task["id"])["items"]
    assert attempts[0]["outcome"] == "released"
    assert (
        attempts[0]["input_binding"]["manifest_id"] != attempts[1]["input_binding"]["manifest_id"]
    )


# --------------------------------------------------------------------- T02


def test_t02_policy_aba_creates_new_generations_and_holds(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claimed = claim(service, users, task)
    policy = service.settings.repositories["demo"]
    policy["guidance"] = "Guidance B."
    service.input_gate.activate()  # explicit, observed activation of B
    policy["guidance"] = "Guidance A."
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    assert "POLICY_GENERATION_CHANGED" in refusal(excinfo)["reason_codes"]
    generations = service.input_gate.generations("alpha", "demo")
    assert [item["generation_no"] for item in generations] == [1, 2, 3]
    assert generations[0]["material_digest"] == generations[2]["material_digest"]


def test_t02_unobserved_policy_edit_is_a_documented_limit(tmp_path):
    """B is never activated or observed, so A -> B -> A is indistinguishable from A."""
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claimed = claim(service, users, task)
    policy = service.settings.repositories["demo"]
    policy["guidance"] = "Guidance B."
    policy["guidance"] = "Guidance A."
    assert submit(service, users, claimed)["state"] == "awaiting_verification"
    assert len(service.input_gate.generations("alpha", "demo")) == 1


def test_t02_restart_without_activation_does_not_bump_generation(tmp_path):
    service, _, clock = make(tmp_path)
    before = service.input_gate.generations("alpha", "demo")
    restarted = TheoremGateService(service.settings, Store(service.settings.db_path, clock=clock))
    restarted_again = TheoremGateService(
        service.settings, Store(service.settings.db_path, clock=clock)
    )
    assert restarted.input_gate.generations("alpha", "demo") == before
    assert restarted_again.input_gate.generations("alpha", "demo") == before
    assert len(before) == 1


# --------------------------------------------------------------------- T04


def test_t04_criteria_change_after_verification_refuses_approval_and_allows_rework(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claimed = claim(service, users, task)
    submit(service, users, claimed)
    verify(service, users, task)
    current = service.store.get_task("alpha", task["id"])
    service.update_details(
        users["owner"], "alpha", task["id"], current["version"], acceptance=["New criterion."]
    )
    with pytest.raises(TheoremGateError) as excinfo:
        approve(service, users, task)
    assert "REQUIREMENTS_CHANGED" in refusal(excinfo)["reason_codes"]
    held = service.store.get_task("alpha", task["id"])
    assert held["state"] == "ready_for_review"
    assert held["evidence"][0]["accepted"] is True
    # changes_requested remains available as its own negative path.
    current = service.store.get_task("alpha", task["id"])
    reworked = service.request_rework(
        users["reviewer"], "alpha", task["id"], current["version"], "Acceptance criteria changed."
    )
    assert reworked["state"] == "blocked"
    assert reworked["release_authorized"] is False
    attempt = service.attempts(users["alice"], "alpha", task["id"])["items"][-1]
    assert attempt["outcome"] == "rework_requested"
    assert attempt["evidence"][0]["accepted"] is True
    assert attempt["rework"]["actor"] == "reviewer"
    again = claim(service, users, task, "bob")
    submit(service, users, again, "bob")
    verify(service, users, task)
    assert approve(service, users, task)["state"] == "approved"


def test_request_rework_requires_authority_and_reviewable_state(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claimed = claim(service, users, task)
    current = service.store.get_task("alpha", task["id"])
    with pytest.raises(TheoremGateError) as excinfo:
        service.request_rework(users["reviewer"], "alpha", task["id"], current["version"], "x")
    assert excinfo.value.code == "task_not_reworkable"
    submit(service, users, claimed)
    current = service.store.get_task("alpha", task["id"])
    with pytest.raises(TheoremGateError) as excinfo:
        service.request_rework(users["bob"], "alpha", task["id"], current["version"], "x")
    assert excinfo.value.code == "rework_authority_required"
    with pytest.raises(TheoremGateError) as excinfo:
        service.request_rework(users["owner"], "alpha", task["id"], current["version"], " ")
    assert excinfo.value.code == "invalid_rework_reason"


def test_changes_requested_is_not_gated_by_inputs(tmp_path):
    service, users, _ = make(tmp_path)
    document = knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    submit(service, users, claimed)
    verify(service, users, task)
    knowledge(service, "Use port 9090.", document["id"], 1)
    reviewed = approve(service, users, task, decision="changes_requested")
    assert reviewed["state"] == "blocked"


# --------------------------------------------------------------------- T05/T06/T07


def test_t05_priority_change_is_not_semantic_invalidation(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claimed = claim(service, users, task)
    changed = service.update_details(
        users["owner"], "alpha", task["id"], claimed["version"], priority="P0"
    )
    heartbeat = service.heartbeat(
        users["alice"], "alpha", task["id"], changed["version"], claimed["lease_token"]
    )
    assert submit(service, users, heartbeat)["state"] == "awaiting_verification"


def test_t06_losing_claim_leaves_no_orphan_binding(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claim(service, users, task)
    with pytest.raises(TheoremGateError) as excinfo:
        service.claim(users["bob"], "alpha", task["id"], task["version"])
    assert excinfo.value.code == "stale_version"
    with sqlite3.connect(service.store.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM input_manifests").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM attempt_bindings").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 1


def test_t07_lease_expiry_rejects_submit_without_decision(tmp_path):
    service, users, clock = make(tmp_path)
    task = create(service, users)
    claimed = claim(service, users, task)
    clock.now += 4000
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    assert excinfo.value.code == "invalid_or_expired_lease"
    assert [item["action"] for item in decisions(service, task["id"])] == ["claim"]


# --------------------------------------------------------------------- T09


def test_t09_admin_cannot_verify_or_approve_own_attempt_in_strict(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users, owner="admin")
    claimed = claim(service, users, task, "admin")
    submit(service, users, claimed, "admin")
    with pytest.raises(TheoremGateError) as excinfo:
        verify(service, users, task, "admin")
    assert excinfo.value.code == "input_eligibility_block"
    assert "SEPARATION_OF_DUTIES" in excinfo.value.decision["reason_codes"]
    held = service.attempts(users["admin"], "alpha", task["id"])["items"][-1]["held_evidence"]
    assert held[0]["verifier"] == "admin" and held[0]["evidence"][0]["accepted"] is True
    assert held[0]["decision_id"] == excinfo.value.decision["decision_id"]
    assert service.store.get_task("alpha", task["id"])["state"] == "awaiting_verification"
    verify(service, users, task, "verifier")
    with pytest.raises(TheoremGateError) as excinfo:
        approve(service, users, task, "admin")
    assert "SEPARATION_OF_DUTIES" in excinfo.value.decision["reason_codes"]
    assert approve(service, users, task, "reviewer")["state"] == "approved"


def test_t09_verifier_cannot_also_approve_in_strict(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claimed = claim(service, users, task)
    submit(service, users, claimed)
    verify(service, users, task, "admin")
    with pytest.raises(TheoremGateError) as excinfo:
        approve(service, users, task, "admin")
    assert "SEPARATION_OF_DUTIES" in excinfo.value.decision["reason_codes"]


# --------------------------------------------------------------------- T10/T12/T13


def test_t10_worker_supplied_receipt_cannot_change_binding(tmp_path):
    service, users, _ = make(tmp_path)
    document = knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    bound = service.attempts(users["alice"], "alpha", task["id"])["items"][-1]["input_binding"]
    knowledge(service, "Use port 9090.", document["id"], 1)
    fresh = service.context(users["alice"], "alpha", task["id"], persist=True)
    current = service.store.get_task("alpha", task["id"])
    saved = service.handover(
        users["alice"],
        "alpha",
        task["id"],
        current["version"],
        claimed["lease_token"],
        {
            "revision": REV,
            "recovery_url": "https://example.test/synthetic/recovery",
            "completed": ["x"],
            "remaining": ["y"],
            "next_action": "z",
            "context_id": fresh["id"],
        },
    )
    current = service.store.get_task("alpha", task["id"])
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, {**claimed, "version": current["version"]})
    decision = refusal(excinfo)
    assert decision["binding"]["context_id"] == bound["context_id"] != saved["context_id"]
    after = service.attempts(users["alice"], "alpha", task["id"])["items"][-1]["input_binding"]
    assert after == bound


def test_t12_required_source_beyond_display_budget_is_still_checked(tmp_path):
    service, users, _ = make(tmp_path)
    documents = [
        knowledge(service, f"Large synthetic runbook {index}. " + "x" * 15000) for index in range(5)
    ]
    task = create(service, users)
    claimed = claim(service, users, task)
    receipt_id = claimed["input_decision"]["binding"]["context_id"]
    receipt = service.context_get(users["alice"], "alpha", task["id"], receipt_id)
    displayed = {item["id"] for item in receipt["knowledge"]}
    omitted = [item for item in documents if item["id"] not in displayed]
    assert omitted and receipt["budget"]["omissions"]["count"] >= 1
    assert claimed["input_decision"]["coverage"]["required_count"] == 2 + len(documents)
    knowledge(service, "Changed omitted runbook.", omitted[0]["id"], 1)
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    assert "SOURCE_REVISED" in refusal(excinfo)["reason_codes"]


def test_t13_newly_mandatory_source_is_membership_drift(tmp_path):
    service, users, _ = make(tmp_path)
    knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    knowledge(service, "New mandatory runbook.")
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    assert "MEMBERSHIP_CHANGED" in refusal(excinfo)["reason_codes"]


# --------------------------------------------------------------------- T14/T15


def test_t14_late_withdrawal_keeps_approval_history_but_current_view_blocks(tmp_path):
    service, users, _ = make(tmp_path)
    document = knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    submit(service, users, claimed)
    verify(service, users, task)
    approve(service, users, task)
    knowledge(service, "Use port 8080.", document["id"], 1, status="archived")
    current = service.eligibility(users["alice"], "alpha", task["id"])
    assert current["decision"]["action"] == "act_on_approval"
    assert current["decision"]["outcome"] == "block"
    assert "SOURCE_WITHDRAWN" in current["decision"]["reason_codes"]
    assert current["markdown"].startswith("## Input eligibility\n\n**BLOCK**")
    assert current["persisted"] is False
    history = service.store.get_task("alpha", task["id"])
    assert history["state"] == "approved"
    assert history["review"]["decision"] == "approved"
    assert history["release_authorized"] is False
    # Reading eligibility is not a mutation and does not record a decision.
    assert len(decisions(service, task["id"])) == 4


def test_t15_stale_worker_can_hand_over_and_release(tmp_path):
    service, users, _ = make(tmp_path)
    document = knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    knowledge(service, "Use port 9090.", document["id"], 1)
    released = handover_release(service, users, claimed)
    assert released["release_claim"] is True
    assert service.store.get_task("alpha", task["id"])["state"] == "open"


# --------------------------------------------------------------------- modes


def test_shadow_mode_records_but_never_enforces(tmp_path):
    service, users, _ = make(tmp_path, mode="shadow")
    document = knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    knowledge(service, "Use port 9090.", document["id"], 1)
    submitted = submit(service, users, claimed)
    assert submitted["state"] == "awaiting_verification"
    shadow = submitted["input_decision"]
    assert shadow["outcome"] == "hold" and shadow["enforced"] is False
    assert shadow["mode"] == "shadow"
    assert decisions(service, task["id"])[-1]["enforced"] is False


def test_off_mode_keeps_legacy_response_shape(tmp_path):
    service, users, _ = make(tmp_path, mode="off")
    task = create(service, users)
    claimed = claim(service, users, task)
    assert "input_decision" not in claimed
    submitted = submit(service, users, claimed)
    assert "input_decision" not in submitted
    assert decisions(service, task["id"]) == []


def test_unconfigured_repository_keeps_legacy_behaviour_next_to_strict(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users, repository="legacy", owner="admin")
    claimed = claim(service, users, task, "admin")
    submit(service, users, claimed, "admin")
    verify(service, users, task, "admin")
    assert approve(service, users, task, "admin")["state"] == "approved"


# --------------------------------------------------------------------- R03-R06


def test_r03_repeated_submit_commits_one_transition(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claimed = claim(service, users, task)
    submit(service, users, claimed)
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    assert excinfo.value.code == "stale_version"
    events = service.store.get_task("alpha", task["id"])["events"]
    assert [event["kind"] for event in events].count("submitted") == 1


def test_r04_upgrade_keeps_history_and_holds_unbound_attempts(tmp_path):
    legacy, users, clock = make(tmp_path, mode=None)
    approved_task = create(legacy, users)
    done = claim(legacy, users, approved_task)
    submit(legacy, users, done)
    verify(legacy, users, approved_task)
    approve(legacy, users, approved_task)
    task = create(legacy, users)
    claimed = claim(legacy, users, task)
    strict, _, _ = make(tmp_path, clock=clock)
    with pytest.raises(TheoremGateError) as excinfo:
        submit(strict, users, claimed)
    assert "ATTEMPT_UNBOUND" in refusal(excinfo)["reason_codes"]
    view = strict.eligibility(users["alice"], "alpha", approved_task["id"])
    assert view["decision"]["outcome"] == "hold"
    assert "ATTEMPT_UNBOUND" in view["decision"]["reason_codes"]
    assert strict.store.get_task("alpha", approved_task["id"])["state"] == "approved"
    handover_release(strict, users, claimed)
    again = claim(strict, users, task)
    assert submit(strict, users, again)["state"] == "awaiting_verification"


def test_r04_strict_database_without_gate_refuses_protected_mutations(tmp_path):
    service, users, clock = make(tmp_path)
    task = create(service, users)
    bare = Store(service.store.path, clock=clock)
    with pytest.raises(TheoremGateError) as excinfo:
        bare.claim_task("alpha", task["id"], "alice", task["version"])
    assert (excinfo.value.status, excinfo.value.code) == (503, "input_gate_unavailable")


def test_r04_unsupported_input_schema_fails_closed_for_strict_only(tmp_path):
    service, users, clock = make(tmp_path)
    with sqlite3.connect(service.store.path) as conn:
        conn.execute(
            "UPDATE input_eligibility_meta SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION + 1),),
        )
    newer, _, _ = make(tmp_path, clock=clock)
    strict_task = create(newer, users)
    with pytest.raises(TheoremGateError) as excinfo:
        claim(newer, users, strict_task)
    assert (excinfo.value.status, excinfo.value.code) == (503, "input_gate_unavailable")
    legacy_task = create(newer, users, repository="legacy")
    assert claim(newer, users, legacy_task)["state"] == "claimed"


def test_rollback_to_off_is_recorded_and_does_not_promote_history(tmp_path):
    service, users, clock = make(tmp_path)
    document = knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    knowledge(service, "Use port 9090.", document["id"], 1)
    with pytest.raises(TheoremGateError):
        submit(service, users, claimed)
    off, _, _ = make(tmp_path, mode="off", clock=clock)
    modes = [item["mode"] for item in off.input_gate.generations("alpha", "demo")]
    assert modes == ["strict", "off"]
    assert off.store.get_task("alpha", task["id"])["state"] == "claimed"
    assert decisions(off, task["id"])[-1]["outcome"] == "hold"


def test_r05_source_change_queued_before_commit_is_seen_by_the_transition(tmp_path):
    service, users, _ = make(tmp_path)
    document = knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    writer = sqlite3.connect(service.store.path, isolation_level=None, timeout=10)
    writer.execute("BEGIN IMMEDIATE")
    row = writer.execute("SELECT body FROM knowledge WHERE id=?", (document["id"],)).fetchone()
    body = json.loads(row[0])
    body.update(version=2, content="Use port 9090.")
    writer.execute("UPDATE knowledge SET body=? WHERE id=?", (json.dumps(body), document["id"]))
    outcome = {}

    def run():
        try:
            outcome["task"] = submit(service, users, claimed)
        except TheoremGateError as exc:
            outcome["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(0.3)
    assert thread.is_alive(), "submit must wait for the competing writer"
    writer.execute("COMMIT")
    writer.close()
    thread.join(10)
    assert "SOURCE_REVISED" in outcome["error"].decision["reason_codes"]


def test_r06_eligibility_read_is_deterministic_and_does_not_mutate(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claim(service, users, task)
    before = service.store.get_task("alpha", task["id"])
    first = service.eligibility(users["alice"], "alpha", task["id"])["decision"]
    second = service.eligibility(users["alice"], "alpha", task["id"])["decision"]
    assert {**first, "checked_at": 0} == {**second, "checked_at": 0}
    assert service.store.get_task("alpha", task["id"])["version"] == before["version"]


# --------------------------------------------------------------------- U03


def test_u03_http_and_mcp_return_the_same_refusal(tmp_path):
    # The app builds its own Store on the wall clock; keep leases valid for it.
    service, users, _ = make(tmp_path, clock=Clock(time.time()))
    document = knowledge(service, "Use port 8080.")
    task = create(service, users)
    claimed = claim(service, users, task)
    knowledge(service, "Use port 9090.", document["id"], 1)
    with TestClient(create_app(service.settings)) as client:
        response = client.post(
            f"/v1/teams/alpha/tasks/{task['id']}/submit",
            headers={"Authorization": f"Bearer {TOKENS['alice']}"},
            json={
                "expected_version": claimed["version"],
                "lease_token": claimed["lease_token"],
                "revision": REV,
                "summary": "Synthetic change.",
            },
        )
        assert response.status_code == 409
        body = response.json()
        assert body["detail"] == "input_eligibility_hold"
        assert body["input_decision"]["outcome"] == "hold"
        assert body["input_decision"]["release_authorized"] is False
        view = client.get(
            f"/v1/teams/alpha/tasks/{task['id']}/eligibility",
            headers={"Authorization": f"Bearer {TOKENS['alice']}"},
        )
        assert view.status_code == 200
        assert view.json()["decision"]["outcome"] == "hold"
    result, is_error = dispatch(
        ServiceAdapter(service, users["alice"]),
        "theoremgate_eligibility",
        {"team": "alpha", "task_id": task["id"]},
    )
    assert is_error is False
    assert result["decision"]["outcome"] == "hold"
    assert result["decision"]["reason_codes"] == body["input_decision"]["reason_codes"]


# --------------------------------------------------------------------- sources


def component(service, entry_id=None, version=None, status="active", description="Synthetic."):
    return service.store.save_catalog_entry(
        "admin",
        "admin",
        "alpha",
        {
            "name": "Synthetic service",
            "kind": "service",
            "status": status,
            "description": description,
            "relationships": {"repositories": ["demo"]},
        },
        entry_id,
        version,
        service.settings.repositories,
    )


def test_catalog_component_change_holds_and_retirement_blocks(tmp_path):
    service, users, _ = make(tmp_path)
    entry = component(service)
    task = create(service, users)
    claimed = claim(service, users, task)
    assert claimed["input_decision"]["coverage"]["required_count"] == 3
    changed = component(service, entry["id"], entry["version"], description="Changed.")
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    assert "SOURCE_REVISED" in refusal(excinfo)["reason_codes"]
    component(service, entry["id"], changed["version"], status="archived")
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    decision = refusal(excinfo)
    assert decision["outcome"] == "block"
    assert "SOURCE_INACTIVE" in decision["reason_codes"]


def test_missing_catalog_row_is_not_a_clean_result(tmp_path):
    service, users, _ = make(tmp_path)
    entry = component(service)
    task = create(service, users)
    claimed = claim(service, users, task)
    with sqlite3.connect(service.store.path) as conn:
        conn.execute("DELETE FROM catalog WHERE id=?", (entry["id"],))
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    decision = refusal(excinfo)
    assert decision["coverage"]["coverage_complete"] is False
    assert "SOURCE_UNAVAILABLE" in decision["reason_codes"]


def test_conflicting_source_refuses_strict_claim_without_creating_attempt(tmp_path):
    service, users, _ = make(tmp_path)
    first = knowledge(service, "Use port 8080.")
    body = {
        "title": "Contradicting runbook",
        "kind": "runbook",
        "content": "Use port 7070.",
        "status": "published",
        "provenance": {
            "source_url": "https://example.test/synthetic-source",
            "source_version": "v1",
            "owner": "admin",
            "repositories": ["demo"],
            "conflicts_with": [first["id"]],
        },
    }
    service.store.save_knowledge("alpha", "admin", "admin", body, repositories={"demo": {}})
    task = create(service, users)
    with pytest.raises(TheoremGateError) as excinfo:
        claim(service, users, task)
    decision = refusal(excinfo)
    assert decision["outcome"] == "block" and decision["action"] == "claim"
    assert decision["binding"]["manifest_id"] is None
    assert service.store.get_task("alpha", task["id"])["state"] == "open"
    with sqlite3.connect(service.store.path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM input_manifests").fetchone()[0] == 0
    history = service.input_decisions(users["alice"], "alpha", task["id"])["items"]
    assert [item["outcome"] for item in history] == ["block"]
    assert "candidate_revision" not in history[0]


def test_source_review_expiry_after_claim_holds(tmp_path):
    service, users, clock = make(tmp_path)
    body = {
        "title": "Reviewed runbook",
        "kind": "runbook",
        "content": "Use port 8080.",
        "status": "published",
        "provenance": {
            "source_url": "https://example.test/synthetic-source",
            "source_version": "v1",
            "owner": "admin",
            "repositories": ["demo"],
            "next_review_at": clock.now + 60,
        },
    }
    service.store.save_knowledge("alpha", "admin", "admin", body, repositories={"demo": {}})
    task = create(service, users)
    claimed = claim(service, users, task)
    clock.now += 120
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    assert "EVIDENCE_EXPIRED" in refusal(excinfo)["reason_codes"]


def test_tampered_manifest_fails_closed(tmp_path):
    service, users, _ = make(tmp_path)
    task = create(service, users)
    claimed = claim(service, users, task)
    with sqlite3.connect(service.store.path) as conn:
        row = conn.execute("SELECT id, body FROM input_manifests").fetchone()
        body = json.loads(row[1])
        body["requirements"].append(dict(body["requirements"][0]))  # duplicate ID
        conn.execute("UPDATE input_manifests SET body=? WHERE id=?", (json.dumps(body), row[0]))
    with pytest.raises(TheoremGateError) as excinfo:
        submit(service, users, claimed)
    assert refusal(excinfo)["reason_codes"] == ["COVERAGE_INCOMPLETE", "INPUT_CONTRACT_INVALID"]


def test_open_task_view_assesses_a_claim_without_writing(tmp_path):
    service, users, _ = make(tmp_path)
    knowledge(service, "Use port 8080.")
    task = create(service, users)
    view = service.eligibility(users["alice"], "alpha", task["id"])
    assert view["decision"]["action"] == "claim"
    assert view["decision"]["outcome"] == "eligible"
    assert view["enforced"] is True and view["persisted"] is False
    assert service.input_decisions(users["alice"], "alpha", task["id"]) == {"items": []}
    with pytest.raises(TheoremGateError) as excinfo:
        service.eligibility({**users["alice"], "teams": ["beta"]}, "alpha", task["id"])
    assert excinfo.value.code == "team_access_denied"


def test_explicit_activation_is_refused_on_unsupported_schema(tmp_path):
    service, _, clock = make(tmp_path)
    with sqlite3.connect(service.store.path) as conn:
        conn.execute("UPDATE input_eligibility_meta SET value='x' WHERE key='schema_version'")
    newer, users, _ = make(tmp_path, clock=clock)
    assert newer.input_gate.available is False
    with pytest.raises(TheoremGateError) as excinfo:
        newer.input_gate.activate()
    assert excinfo.value.code == "input_gate_unavailable"
    task = create(newer, users)
    with pytest.raises(TheoremGateError) as excinfo:
        newer.eligibility(users["alice"], "alpha", task["id"])
    assert excinfo.value.code == "input_gate_unavailable"
