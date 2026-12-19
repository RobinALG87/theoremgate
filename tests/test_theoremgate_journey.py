"""Synthetic two-person continuation and shared-delivery journey."""

import hashlib

from theoremgate.config import Settings
from theoremgate.delivery import target_key
from theoremgate.service import TheoremGateService
from theoremgate.store import Store

SHA = "a" * 40
REV = "b" * 40


def profile(identifier):
    return {
        "id": identifier,
        "version": "1.0",
        "os": "windows",
        "toolchain": [{"name": "python", "version": "3.12"}],
        "build": ["python -m build"],
        "test": ["python -m pytest -q"],
        "limitations": [
            "Synthetic reference profile; commands are not executed by the theoremgate."
        ],
    }


def make_service(tmp_path):
    identities = {
        "admin": ("admin-token-for-synthetic-theoremgate-journey", ["alpha"], "admin"),
        "alice": ("alice-token-for-synthetic-theoremgate-journey", ["alpha"], "worker"),
        "alex": ("alex-token-for-synthetic-theoremgate-journey", ["alpha"], "worker"),
        "verifier": ("verifier-token-for-synthetic-theoremgate-journey", ["alpha"], "verifier"),
        "reviewer": ("reviewer-token-for-synthetic-theoremgate-journey", ["alpha"], "reviewer"),
    }
    settings = Settings(
        db_path=tmp_path / "journey.db",
        tokens=[
            {
                "actor": actor,
                "teams": teams,
                "role": role,
                "kind": "human",
                "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
            }
            for actor, (token, teams, role) in identities.items()
        ],
        repositories={
            "synthetic-legacy": {
                "required_checks": ["tests"],
                "test_checks": ["tests"],
                "generation": "legacy",
                "environment": profile("legacy"),
            },
            "synthetic-current": {
                "required_checks": ["tests"],
                "test_checks": ["tests"],
                "generation": "current",
                "environment": profile("current"),
            },
            "synthetic-shared": {
                "required_checks": ["tests"],
                "test_checks": ["tests"],
                "generation": "platform",
                "environment": profile("shared"),
            },
        },
    )
    return TheoremGateService(settings, Store(settings.db_path)), {
        actor: {"actor": actor, "teams": teams, "role": role, "kind": "human"}
        for actor, (_, teams, role) in identities.items()
    }


def check(service, users, actor, task):
    return service.evidence(
        users["verifier"],
        "alpha",
        task["id"],
        task["version"],
        REV,
        [
            {
                "id": "tests",
                "status": "passed",
                "exit_code": 0,
                "tests": 3,
                "failures": 0,
                "errors": 0,
                "skipped": 0,
            }
        ],
    )


def test_two_person_continuation_and_shared_matrix(tmp_path):
    service, users = make_service(tmp_path)
    task = service.create_task(
        users["alice"],
        "alpha",
        "Implement synthetic shared adapter",
        "synthetic-current",
        SHA,
        acceptance=["Preserve the adapter contract"],
    )
    receipt = service.context(users["alice"], "alpha", task["id"], persist=True)
    first = service.claim(users["alice"], "alpha", task["id"], task["version"])
    service.handover(
        users["alice"],
        "alpha",
        task["id"],
        first["version"],
        first["lease_token"],
        {
            "revision": REV,
            "recovery_url": "https://example.test/recovery/" + REV,
            "completed": ["Recorded the adapter boundary"],
            "remaining": ["Run independent checks"],
            "next_action": "Claim and submit the task",
            "context_id": receipt["id"],
            "environment_digest": receipt["environment"]["digest"],
        },
        release_claim=True,
    )
    restarted, users = make_service(tmp_path)
    task = restarted.store.get_task("alpha", task["id"])
    resumed = restarted.resume(users["alex"], "alpha", task["id"], REV)
    assert resumed["assessment_only"] is True and resumed["ready"] is True
    second = restarted.claim(users["alex"], "alpha", task["id"], task["version"])
    submitted = restarted.submit(
        users["alex"],
        "alpha",
        task["id"],
        second["version"],
        second["lease_token"],
        REV,
        "Completed the synthetic adapter journey",
    )
    verified = check(restarted, users, "verifier", submitted)
    approved = restarted.review(
        users["reviewer"],
        "alpha",
        task["id"],
        verified["version"],
        "approved",
        "Synthetic review complete",
    )
    assert approved["release_authorized"] is False
    change = restarted.change_save(
        users["alice"],
        "alpha",
        {
            "title": "Synthetic shared adapter",
            "owner": "alice",
            "targets": [
                {
                    "product": "current",
                    "repository": "synthetic-current",
                    "task_id": task["id"],
                    "disposition": "required",
                    "consumption": "adapter",
                    "supported_version": "current",
                },
                {
                    "product": "legacy",
                    "repository": "synthetic-legacy",
                    "disposition": "deferred",
                    "reason": "Compatibility check pending",
                    "consumption": "code_port",
                },
                {
                    "product": "shared",
                    "repository": "synthetic-shared",
                    "disposition": "deferred",
                    "reason": "Shared integration observation pending",
                    "consumption": "service",
                },
            ],
        },
    )
    assert change["matrix"][0]["implementation_ready"] is True
    assert change["matrix"][0]["compatibility_ready"] is False
    proof = restarted.record_compatibility(
        users["verifier"],
        "alpha",
        change["id"],
        change["version"],
        target_key(change["targets"][0]),
        REV,
        REV,
        "https://example.test/evidence",
        "passed",
    )
    assert proof["matrix"][0]["compatibility_ready"] is True
    assert proof["release_authorized"] is False


def test_resume_is_false_for_changed_revision_and_changed_profile(tmp_path):
    service, users = make_service(tmp_path)
    task = service.create_task(
        users["alice"], "alpha", "Stale synthetic context", "synthetic-current", SHA
    )
    receipt = service.context(users["alice"], "alpha", task["id"], persist=True)
    assert service.resume(users["alex"], "alpha", task["id"], "c" * 40)["ready"] is False
    service.settings.repositories["synthetic-current"]["environment"]["version"] = "2.0"
    current = service.context(users["alex"], "alpha", task["id"])
    assert current["environment"]["digest"] != receipt["environment"]["digest"]
