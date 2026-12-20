"""P0 characterization of legacy (unconfigured) input behaviour.

These tests pin what TheoremGate does when no ``input_policy`` is configured.
They are deliberately not protective: ``resume`` and receipt reads are advisory
and never gate claim, submission, verification or review. Strict enforcement is
opt-in and covered in ``test_input_eligibility.py``.
"""

import pytest
from test_context import SHA, published

from theoremgate.store import Store, TheoremGateError
from theoremgate.theoremgate_service import ContextService

REVISION = "b" * 40
PROVENANCE = {"repositories": ["demo"]}


def _service(store, guidance="Mandatory guidance A."):
    policies = {"demo": {"required_checks": ["pytest"], "guidance": guidance}}
    return ContextService(store, policies), policies


def test_knowledge_aba_stays_stale_in_legacy_receipt(tmp_path):
    """8080 -> 9090 -> 8080: equal bytes, new version; the old receipt remains stale."""
    store = Store(tmp_path / "aba.db")
    task = store.create_task("alpha", "ABA", "demo", SHA, "alice")
    document = published(store, "Port", "Use port 8080.", PROVENANCE)
    service, _ = _service(store)
    receipt = service.context("alpha", task["id"], persist=True)
    for content, version in (("Use port 9090.", 1), ("Use port 8080.", 2)):
        store.save_knowledge(
            "alpha",
            "admin",
            "admin",
            {
                "title": "Port",
                "kind": "runbook",
                "content": content,
                "status": "published",
                "provenance": {
                    "source_url": "https://example.test/synthetic-source",
                    "source_version": "v1",
                    "owner": "admin",
                    **PROVENANCE,
                },
            },
            document["id"],
            version,
            repositories={"demo": {}},
        )
    read = service.get("alpha", task["id"], receipt["id"])
    assert read["stale"] is True
    assert read["knowledge"][0]["redacted"] is True
    assert "content" not in read["knowledge"][0]


def test_guidance_aba_returns_ready_in_legacy_signature(tmp_path):
    """Legacy semantic signature compares content only: A -> B -> A looks unchanged."""
    store = Store(tmp_path / "guidance.db")
    task = store.create_task("alpha", "Guidance ABA", "demo", SHA, "alice")
    service, policies = _service(store)
    receipt = service.context("alpha", task["id"], persist=True)
    policies["demo"]["guidance"] = "Mandatory guidance B."
    assert service.get("alpha", task["id"], receipt["id"])["stale"] is True
    policies["demo"]["guidance"] = "Mandatory guidance A."
    assert service.get("alpha", task["id"], receipt["id"])["stale"] is False


def test_stale_resume_does_not_gate_claim_or_submit_in_legacy(tmp_path):
    store = Store(tmp_path / "resume.db")
    task = store.create_task("alpha", "Resume", "demo", SHA, "alice")
    published(store, "Port", "Use port 8080.", PROVENANCE)
    service, policies = _service(store)
    receipt = service.context("alpha", task["id"], persist=True)
    claim = store.claim_task("alpha", task["id"], "alice", task["version"])
    store.save_handover(
        "alpha",
        task["id"],
        "alice",
        claim["version"],
        claim["lease_token"],
        {
            "revision": REVISION,
            "recovery_url": "https://example.test/synthetic/recovery",
            "completed": ["Started."],
            "remaining": ["Finish."],
            "next_action": "Resume.",
            "context_id": receipt["id"],
        },
        release_claim=True,
    )
    policies["demo"]["guidance"] = "Changed guidance."
    assessment = service.resume("alpha", task["id"], REVISION)
    assert assessment["ready"] is False and assessment["assessment_only"] is True
    current = store.get_task("alpha", task["id"])
    again = store.claim_task("alpha", task["id"], "bob", current["version"])
    submitted = store.submit_task(
        "alpha", task["id"], "bob", again["version"], again["lease_token"], REVISION, "Done."
    )
    assert submitted["state"] == "awaiting_verification"
    assert submitted["release_authorized"] is False


def test_admin_role_overlap_can_claim_verify_and_review_own_attempt_in_legacy(tmp_path):
    """Store-level role overlap: the same stable identity performs every duty."""
    store = Store(tmp_path / "overlap.db")
    task = store.create_task("alpha", "Overlap", "demo", SHA, "admin")
    claim = store.claim_task("alpha", task["id"], "admin", task["version"])
    submitted = store.submit_task(
        "alpha", task["id"], "admin", claim["version"], claim["lease_token"], REVISION, "Done."
    )
    verified = store.record_evidence(
        "alpha",
        task["id"],
        "admin",
        submitted["version"],
        REVISION,
        [
            {
                "id": "pytest",
                "status": "passed",
                "exit_code": 0,
                "tests": 1,
                "failures": 0,
                "errors": 0,
                "skipped": 0,
            }
        ],
    )
    approved = store.review_task("alpha", task["id"], "admin", verified["version"], "approved", "")
    assert approved["state"] == "approved"
    assert approved["release_authorized"] is False


@pytest.mark.xfail(strict=True, reason="Legacy mode is advisory; strict mode is opt-in.")
def test_expected_failure_old_bound_context_blocks_positive_progress_in_legacy(tmp_path):
    """Demonstration: legacy mode lets an attempt submit after a required source changed."""
    store = Store(tmp_path / "demo.db")
    task = store.create_task("alpha", "Expected failure", "demo", SHA, "alice")
    document = published(store, "Port", "Use port 8080.", PROVENANCE)
    claim = store.claim_task("alpha", task["id"], "alice", task["version"])
    store.save_knowledge(
        "alpha",
        "admin",
        "admin",
        {
            "title": "Port",
            "kind": "runbook",
            "content": "Use port 9090.",
            "status": "published",
            "provenance": {
                "source_url": "https://example.test/synthetic-source",
                "source_version": "v2",
                "owner": "admin",
                **PROVENANCE,
            },
        },
        document["id"],
        1,
        repositories={"demo": {}},
    )
    with pytest.raises(TheoremGateError):
        store.submit_task(
            "alpha", task["id"], "alice", claim["version"], claim["lease_token"], REVISION, "Done."
        )
