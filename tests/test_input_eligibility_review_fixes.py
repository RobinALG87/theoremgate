"""Regression tests for independent review findings on Input Eligibility P0 + P1.

Every test here was verified to fail for the actual defect on ``797657b`` before
the corresponding fix and pass afterward.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from theoremgate.client import TheoremGateClient, TheoremGateClientError
from theoremgate.config import Settings
from theoremgate.input_policy import assess_inputs
from theoremgate.input_store import SCHEMA_VERSION, InputEligibilityError
from theoremgate.service import TheoremGateService
from theoremgate.store import Store, TheoremGateError

SHA = "a" * 40
SHA2 = "b" * 40


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _settings(tmp_path: Path, *, mode: str = "strict", guidance: str | None = None):
    repo: dict = {"required_checks": ["pytest"]}
    if guidance is not None:
        repo["guidance"] = guidance
    if mode != "none":
        repo["input_policy"] = {"version": 1, "mode": mode}
    return Settings(
        db_path=tmp_path / "theoremgate.db",
        tokens=[
            {
                "token_sha256": _sha("tok-worker-" + "1" * 24),
                "actor": "worker1",
                "teams": ["alpha"],
                "role": "worker",
                "kind": "human",
            },
            {
                "token_sha256": _sha("tok-verifier-" + "2" * 24),
                "actor": "verifier1",
                "teams": ["alpha"],
                "role": "verifier",
                "kind": "human",
            },
            {
                "token_sha256": _sha("tok-admin-" + "3" * 24),
                "actor": "admin1",
                "teams": ["alpha"],
                "role": "admin",
                "kind": "human",
            },
        ],
        repositories={"demo": repo},
    )


def _svc(cfg: Settings) -> TheoremGateService:
    return TheoremGateService(cfg, Store(cfg.db_path))


def _user(actor: str, role: str):
    return {"actor": actor, "teams": ["alpha"], "role": role, "kind": "human"}


def test_f1_optional_to_mandatory_knowledge_promotion_triggers_membership_changed(tmp_path: Path):
    """Promoting a legacy optional doc to repository-applicable mandatory must hold submit."""
    svc = _svc(_settings(tmp_path, mode="strict"))
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")

    legacy = svc.save_knowledge(
        admin,
        "alpha",
        {
            "title": "Legacy TLS note",
            "kind": "standard",
            "content": "Use TLS 1.2.",
            "visibility": "org",
            "status": "published",
        },
    )
    other = svc.save_knowledge(
        admin,
        "alpha",
        {
            "title": "Other note",
            "kind": "standard",
            "content": "Baseline.",
            "visibility": "org",
            "status": "published",
        },
    )
    task = svc.create_task(admin, "alpha", "Implement transport", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])

    # Promote legacy doc to mandatory for repo "demo" (and add conflict).
    svc.save_knowledge(
        admin,
        "alpha",
        {
            "title": "Legacy TLS note",
            "kind": "standard",
            "content": "MUST use mTLS 1.3.",
            "visibility": "org",
            "status": "published",
            "provenance": {
                "owner": "admin1",
                "source_url": "https://docs.example.invalid/tls",
                "source_version": "v2",
                "repositories": ["demo"],
                "conflicts_with": [other["id"]],
            },
        },
        document_id=legacy["id"],
        expected_version=legacy["version"],
    )

    with pytest.raises(InputEligibilityError) as exc_info:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert "MEMBERSHIP_CHANGED" in exc_info.value.decision["reason_codes"]


def test_f2_malformed_manifest_records_input_contract_invalid_instead_of_500(tmp_path: Path):
    """Corrupted manifest JSON or missing requirement keys must fail closed with 409 + decision."""
    svc = _svc(_settings(tmp_path, mode="strict"))
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Corrupt manifest test", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])

    # Corrupt requirement in manifest (missing "kind")
    with svc.store._connection(write=True) as conn:
        row = conn.execute("SELECT id, body FROM input_manifests LIMIT 1").fetchone()
        manifest = json.loads(row["body"])
        manifest["requirements"][0].pop("kind")
        conn.execute(
            "UPDATE input_manifests SET body=? WHERE id=?",
            (json.dumps(manifest), row["id"]),
        )

    with pytest.raises(InputEligibilityError) as exc_info:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert exc_info.value.status == 409
    assert "INPUT_CONTRACT_INVALID" in exc_info.value.decision["reason_codes"]

    # Corrupt manifest body with invalid JSON
    with svc.store._connection(write=True) as conn:
        conn.execute("UPDATE input_manifests SET body='{not-valid-json'")

    with pytest.raises(InputEligibilityError) as exc_info2:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert exc_info2.value.status == 409
    assert "INPUT_CONTRACT_INVALID" in exc_info2.value.decision["reason_codes"]


def test_f3_view_does_not_report_false_eligible_on_unobserved_aba_revert(tmp_path: Path):
    """After A (g1) -> B (g2, observed) -> A (unobserved), view() must NOT report eligible."""
    cfg = _settings(tmp_path, mode="strict", guidance="Rule A")
    svc = _svc(cfg)
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")

    task = svc.create_task(admin, "alpha", "ABA view test", "demo", SHA)
    svc.claim(worker, "alpha", task["id"], task["version"])

    # Move to B and activate (creates g2)
    cfg.repositories["demo"]["guidance"] = "Rule B"
    svc.input_gate.activate()

    # Revert config to A without activating
    cfg.repositories["demo"]["guidance"] = "Rule A"

    view = svc.eligibility(worker, "alpha", task["id"])
    assert view["decision"]["outcome"] == "hold"
    assert "POLICY_GENERATION_UNKNOWN" in view["decision"]["reason_codes"]


def test_f4_incompatible_schema_refuses_off_config_when_recorded_mode_is_strict(tmp_path: Path):
    """If DB recorded strict mode and schema_version is incompatible, downgrading config to off must still 503."""
    svc1 = _svc(_settings(tmp_path, mode="strict"))
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc1.create_task(admin, "alpha", "Strict DB task", "demo", SHA)

    with svc1.store._connection(write=True) as conn:
        conn.execute(
            "UPDATE input_eligibility_meta SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION + 1),),
        )

    svc2 = _svc(_settings(tmp_path, mode="off"))
    assert svc2.input_gate.available is False
    with pytest.raises(TheoremGateError) as exc_info:
        svc2.claim(worker, "alpha", task["id"], task["version"])
    assert exc_info.value.status == 503
    assert exc_info.value.code == "input_gate_unavailable"


def test_f5_assess_inputs_preserves_block_when_valid_until_expired():
    """Expired valid_until must NOT downgrade a conclusive block (revoked/conflict) to hold."""
    binding = {"team": "alpha", "repository": "demo", "task": "t1", "task_version": 1}
    requirements = [
        {"id": "r1", "kind": "knowledge", "logical_id": "k1", "revision": "v1", "mandatory": True}
    ]
    observations = [{"id": "r1", "status": "revoked", "observed_at": 100.0, "valid_until": 150.0}]
    decision = assess_inputs(binding, requirements, observations, "submit", 200.0)
    assert decision["outcome"] == "block"
    assert "SOURCE_WITHDRAWN" in decision["reason_codes"]


def test_f6_view_on_off_repo_does_not_503_or_fake_policy_hold(tmp_path: Path):
    """In off mode, view() should not report POLICY_GENERATION_UNKNOWN hold or 503 on schema mismatch."""
    svc = _svc(_settings(tmp_path, mode="off"))
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Off repo task", "demo", SHA)

    view = svc.eligibility(worker, "alpha", task["id"])
    assert view["mode"] == "off"
    assert "POLICY_GENERATION_UNKNOWN" not in view["decision"]["reason_codes"]

    with svc.store._connection(write=True) as conn:
        conn.execute(
            "UPDATE input_eligibility_meta SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION + 1),),
        )
    svc2 = _svc(_settings(tmp_path, mode="off"))
    view2 = svc2.eligibility(worker, "alpha", task["id"])
    assert view2["mode"] == "off"


def test_f7_held_evidence_is_capped_under_repeated_refusals(tmp_path: Path):
    """Repeated refused verifications must cap held_evidence entries per attempt."""
    svc = _svc(_settings(tmp_path, mode="strict"))
    admin = _user("admin1", "admin")
    verifier = _user("verifier1", "verifier")
    task = svc.create_task(admin, "alpha", "Capped held evidence test", "demo", SHA)
    claimed = svc.claim(admin, "alpha", task["id"], task["version"])
    submitted = svc.submit(
        admin, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
    )

    checks = [
        {
            "id": "pytest",
            "status": "passed",
            "exit_code": 0,
            "tests": 2,
            "failures": 0,
            "errors": 0,
            "skipped": 0,
        }
    ]
    svc.settings.repositories["demo"]["guidance"] = "Updated rule"
    for _ in range(25):
        with pytest.raises(InputEligibilityError):
            svc.evidence(verifier, "alpha", task["id"], submitted["version"], SHA2, checks)
    attempts = svc.attempts(admin, "alpha", task["id"])["items"]
    assert len(attempts[-1]["held_evidence"]) == 20


def test_f8_unregistered_repo_fails_closed_cleanly_without_keyerror(tmp_path: Path):
    """Removing a strict repo from settings.repositories must raise 503, not KeyError."""
    cfg = _settings(tmp_path, mode="strict")
    svc = _svc(cfg)
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Removed repo task", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])

    del cfg.repositories["demo"]

    with pytest.raises(TheoremGateError) as exc_view:
        svc.eligibility(worker, "alpha", task["id"])
    assert exc_view.value.status == 503
    assert exc_view.value.code == "input_gate_unavailable"

    with pytest.raises(TheoremGateError) as exc_sub:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert exc_sub.value.status == 503
    assert exc_sub.value.code == "input_gate_unavailable"


def test_f9_http_client_error_preserves_input_decision_projection():
    """TheoremGateClientError must expose input_decision when returned on HTTP 409."""
    decision = {
        "schema": "input-decision/1",
        "outcome": "hold",
        "reason_codes": ["POLICY_GENERATION_CHANGED"],
        "mode": "strict",
        "enforced": True,
    }
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            409,
            json={"detail": "input_eligibility_hold", "input_decision": decision},
        )
    )
    with TheoremGateClient(
        "http://testserver", "tok-worker-" + "1" * 24, transport=transport, team="alpha"
    ) as client:
        with pytest.raises(TheoremGateClientError) as exc_info:
            client._request("POST", "/v1/teams/alpha/tasks/t1/submit", json={})
        assert exc_info.value.status == 409
        assert exc_info.value.input_decision == decision
