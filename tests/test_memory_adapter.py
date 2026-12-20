"""P3 optional memory adapter tests: v2 contract, MnemoCore mapper, isolation, and migration."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from theoremgate.api import create_app
from theoremgate.config import Settings
from theoremgate.input_policy import (
    InputContractError,
    assess_inputs,
    validate_input_policy,
)
from theoremgate.input_store import (
    MANIFEST_V2,
    SCHEMA_VERSION,
    InputEligibilityError,
    ensure_schema,
)
from theoremgate.memory_adapter import (
    MNEMOCORE_OBSERVATION_SCHEMA,
    MemoryBatchResult,
    MemoryObservation,
    MemoryScopeConfig,
    MemoryScopeRequest,
    MnemoCoreObservationAdapter,
    build_memory_adapters,
    map_mnemocore_batch,
    map_mnemocore_observation,
)
from theoremgate.service import TheoremGateService
from theoremgate.store import Store

SHA = "a" * 40
SHA2 = "b" * 40
NOW = 1_767_225_600.0


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _user(actor: str, role: str) -> dict[str, Any]:
    return {"actor": actor, "teams": ["alpha"], "role": role, "kind": "human"}


def _raw_mc_obs(memory_id: str, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "memory_id": memory_id,
        "available": True,
        "status": "current",
        "record_status": "active",
        "current_revision_id": "rev-1",
        "derived": False,
        "origin_matches_current": True,
        "eligibility_changed_since_derivation": False,
        "source_revised_since_derivation": False,
        "stale_source_ids": [],
        "unavailable_source_ids": [],
        "revalidated": False,
        "review_recorded": False,
        "review_ref": None,
        "review_current": False,
        "eligibility_changed_since_review": None,
        "eligibility_generation": 0,
        "lineage_complete": True,
        "required_count": 0,
        "checked_count": 0,
        "unchecked_ids": [],
        "changed_ids": [],
        "quarantined_ids": [],
        "revoked_ids": [],
        "conflicted_ids": [],
        "truncated_at_ids": [],
        "cycle_detected": False,
        "quarantine_reason": None,
        "origin_ref": "orig-1",
        "dependency_revision": "dep-1" + "0" * 16,
        "reason_codes": [],
        "sources": [],
    }
    base.update(overrides)
    return base


class _FakeMemoryAdapter:
    def __init__(self, provider_id: str, observations: dict[str, MemoryObservation] | None = None):
        self.provider_id = provider_id
        self.observations: dict[str, MemoryObservation] = dict(observations or {})
        self.enumeration_complete = True
        self.provider_error: str | None = None
        self.journal_seq: int | None = 1
        self.raise_exc: Exception | None = None
        self.claim_assurance = "observed"
        self.calls: list[tuple[str, str, int | None]] = []
        self.closed = False

    def _build_obs(self, req: MemoryScopeRequest, item: MemoryObservation) -> MemoryObservation:
        return MemoryObservation(
            source_kind=item.source_kind,
            source_id=item.source_id,
            revision=item.revision,
            status=item.status,
            observed_at=req.now,
            valid_until=req.now + req.max_age_seconds,
            assurance=self.claim_assurance,
            reason=item.reason,
            quarantine_reason=item.quarantine_reason,
            eligibility_generation=item.eligibility_generation,
            origin_ref=item.origin_ref,
            dependency_revision=item.dependency_revision,
            review_ref=item.review_ref,
            journal_seq=self.journal_seq if item.journal_seq is None else item.journal_seq,
            origin_matches_current=item.origin_matches_current,
            lineage_complete=item.lineage_complete,
            review_current=item.review_current,
        )

    def enumerate_and_observe(self, request: MemoryScopeRequest) -> MemoryBatchResult:
        self.calls.append(("enumerate", request.scope, request.attempt_no))
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.provider_error is not None:
            return MemoryBatchResult(
                enumeration_complete=False,
                observations=(),
                assurance=self.claim_assurance,
                provider_error=self.provider_error,
            )
        return MemoryBatchResult(
            enumeration_complete=self.enumeration_complete,
            observations=tuple(self._build_obs(request, o) for o in self.observations.values()),
            assurance=self.claim_assurance,
            journal_seq=self.journal_seq,
        )

    def observe_pinned(
        self, request: MemoryScopeRequest, pinned: tuple[dict[str, Any], ...]
    ) -> MemoryBatchResult:
        self.calls.append(("pinned", request.scope, request.attempt_no))
        if self.raise_exc is not None:
            raise self.raise_exc
        if self.provider_error is not None:
            return MemoryBatchResult(
                enumeration_complete=False,
                observations=(),
                assurance=self.claim_assurance,
                provider_error=self.provider_error,
            )
        items = []
        for pin in pinned:
            sid = pin["source_id"]
            if sid in self.observations:
                items.append(self._build_obs(request, self.observations[sid]))
        return MemoryBatchResult(
            enumeration_complete=True,
            observations=tuple(items),
            assurance=self.claim_assurance,
            journal_seq=self.journal_seq,
        )

    def close(self) -> None:
        self.closed = True


def _v2_settings(
    tmp_path: Path,
    *,
    mode: str = "strict",
    required_assurance: str = "observed",
    mandatory: bool = True,
    max_age: float = 60.0,
    provider_enabled: bool = True,
    extra_providers: dict[str, Any] | None = None,
    extra_sources: list[dict[str, Any]] | None = None,
    scope_entry: Any = None,
) -> Settings:
    providers: dict[str, Any] = {
        "mem": {
            "adapter": "mnemocore_readonly",
            "enabled": provider_enabled,
            "db_path": str(tmp_path / "secret-vault-path" / "mnemo.db"),
            "timeout_seconds": 2.0,
            "max_depth": 16,
            "scopes": {
                "alpha": {
                    "demo": {
                        "task_context": scope_entry
                        if scope_entry is not None
                        else {
                            "scope_id": "alpha-demo-ctx",
                            "user_id": "u1",
                            "agent_id": "a1",
                            "tenant_id": "local",
                            "project_id": "demo",
                            "memory_ids": ["mem-1"],
                        }
                    }
                }
            },
        }
    }
    if extra_providers:
        providers.update(extra_providers)
    sources = [
        {
            "provider": "mem",
            "purpose": "task_context",
            "mandatory": mandatory,
            "required_assurance": required_assurance,
            "max_observation_age_seconds": max_age,
        }
    ]
    if extra_sources:
        sources.extend(extra_sources)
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
                "token_sha256": _sha("tok-reviewer-" + "3" * 24),
                "actor": "reviewer1",
                "teams": ["alpha"],
                "role": "reviewer",
                "kind": "human",
            },
            {
                "token_sha256": _sha("tok-admin-" + "4" * 24),
                "actor": "admin1",
                "teams": ["alpha"],
                "role": "admin",
                "kind": "human",
            },
        ],
        repositories={
            "demo": {
                "required_checks": ["pytest"],
                "input_policy": {
                    "version": 2,
                    "mode": mode,
                    "memory_sources": sources,
                },
            }
        },
        integrations={"memory_providers": providers},
    )


def _ok_obs(source_id: str = "mem-1", **overrides: Any) -> MemoryObservation:
    base = dict(
        source_kind="memory",
        source_id=source_id,
        revision="rev-1:e0:dep1",
        status="current",
        observed_at=NOW,
        valid_until=NOW + 60.0,
        assurance="observed",
        eligibility_generation=0,
        origin_ref="orig-1",
        dependency_revision="dep-1",
        review_ref=None,
        journal_seq=1,
        origin_matches_current=True,
        lineage_complete=True,
        review_current=False,
    )
    base.update(overrides)
    return MemoryObservation(**base)


def _pass_checks() -> list[dict[str, Any]]:
    return [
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


# ---------------------------------------------------------- lazy loading tests


def test_unconfigured_repo_never_imports_mnemocore(tmp_path: Path):
    cfg = Settings(
        db_path=tmp_path / "theoremgate.db",
        tokens=[
            {
                "token_sha256": _sha("tok-worker-" + "1" * 24),
                "actor": "worker1",
                "teams": ["alpha"],
                "role": "worker",
                "kind": "human",
            }
        ],
        repositories={
            "demo": {
                "required_checks": ["pytest"],
                "input_policy": {"version": 1, "mode": "strict"},
            }
        },
    )
    adapters = build_memory_adapters(cfg)
    assert adapters == {}
    assert "mnemocore" not in sys.modules
    assert "mnemocore.agent_memory" not in sys.modules


def test_missing_optional_mnemocore_does_not_crash_startup_and_holds_strict(
    tmp_path: Path, monkeypatch
):
    # Ensure a real non-empty db file exists so import is attempted lazily at check time.
    db_file = tmp_path / "secret-vault-path" / "mnemo.db"
    db_file.parent.mkdir(parents=True, exist_ok=True)
    db_file.write_bytes(b"placeholder-sqlite-bytes")

    import importlib

    real_import = importlib.import_module

    def block_mnemocore(name: str, package: str | None = None):
        if name.startswith("mnemocore"):
            raise ModuleNotFoundError("No module named 'mnemocore'")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", block_mnemocore)
    cfg = _v2_settings(tmp_path, mode="strict")
    store = Store(cfg.db_path)
    svc = TheoremGateService(cfg, store)
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Needs memory", "demo", SHA)
    with pytest.raises(InputEligibilityError) as exc_info:
        svc.claim(worker, "alpha", task["id"], task["version"])
    decision = exc_info.value.decision
    assert decision["outcome"] == "hold"
    assert "PROVIDER_UNAVAILABLE" in decision["reason_codes"]
    assert "MEMBERSHIP_CHANGED" not in decision["reason_codes"]
    assert "secret-vault-path" not in json.dumps(decision)


# ----------------------------------------------------------- mapper unit tests


def test_mnemocore_mapper_rejects_unknown_schema_and_regressing_cursor():
    bad_schema = {"schema": "wrong/99", "journal_seq": 1, "observations": []}
    res = map_mnemocore_batch(bad_schema, ["m1"], now=NOW, max_age_seconds=60.0)
    assert res.provider_error == "INPUT_CONTRACT_INVALID"

    regressed = {
        "schema": MNEMOCORE_OBSERVATION_SCHEMA,
        "journal_seq": 4,
        "observations": [_raw_mc_obs("m1")],
    }
    res2 = map_mnemocore_batch(
        regressed, ["m1"], now=NOW, max_age_seconds=60.0, previous_journal_seq=5
    )
    assert res2.provider_error == "PROVIDER_UNAVAILABLE"

    duped = {
        "schema": MNEMOCORE_OBSERVATION_SCHEMA,
        "journal_seq": 5,
        "observations": [_raw_mc_obs("m1"), _raw_mc_obs("m1")],
    }
    res3 = map_mnemocore_batch(duped, ["m1"], now=NOW, max_age_seconds=60.0)
    assert res3.provider_error == "INPUT_CONTRACT_INVALID"


@pytest.mark.parametrize(
    ("overrides", "expected_status", "expected_reason"),
    [
        (
            {
                "available": False,
                "status": "unknown",
                "record_status": None,
                "reason_codes": ["RECORD_UNAVAILABLE"],
            },
            "unknown",
            "SOURCE_UNAVAILABLE",
        ),
        ({"status": "super_clean_future"}, "unknown", "INPUT_CONTRACT_INVALID"),
        ({"reason_codes": ["FUTURE_REASON_CODE"]}, "unknown", "INPUT_CONTRACT_INVALID"),
        ({"quarantine_reason": "free-text-leak"}, "unknown", "INPUT_CONTRACT_INVALID"),
        ({"origin_matches_current": "yes"}, "unknown", "INPUT_CONTRACT_INVALID"),
        (
            {"status": "quarantined", "quarantine_reason": "withdrawn", "lineage_complete": False},
            "quarantined",
            "SOURCE_QUARANTINED",
        ),
        ({"status": "revoked"}, "revoked", "SOURCE_WITHDRAWN"),
        ({"status": "conflict"}, "conflict", "SOURCE_CONFLICT"),
        ({"status": "inactive", "record_status": "superseded"}, "inactive", "SOURCE_INACTIVE"),
        (
            {
                "status": "revalidated",
                "revalidated": True,
                "review_current": False,
                "eligibility_changed_since_review": True,
            },
            "stale",
            "SOURCE_REVISED",
        ),
        (
            {
                "status": "revalidated",
                "revalidated": True,
                "review_current": True,
                "eligibility_changed_since_review": False,
            },
            "revalidated",
            None,
        ),
        (
            {"status": "current", "eligibility_changed_since_derivation": True},
            "stale",
            "SOURCE_REVISED",
        ),
        ({"status": "current", "lineage_complete": False}, "unknown", "SOURCE_UNAVAILABLE"),
        ({"status": "current", "cycle_detected": True}, "unknown", "SOURCE_UNAVAILABLE"),
        ({"status": "current", "eligibility_generation": None}, "unknown", "SOURCE_UNAVAILABLE"),
        ({"status": "current", "origin_matches_current": False}, "stale", "SOURCE_REVISED"),
        ({"status": "current", "origin_matches_current": None}, "unknown", "SOURCE_UNAVAILABLE"),
        (
            {"status": "current", "eligibility_changed_since_derivation": None},
            "unknown",
            "SOURCE_UNAVAILABLE",
        ),
    ],
)
def test_mnemocore_mapper_strict_semantics(overrides, expected_status, expected_reason):
    raw = _raw_mc_obs("mem-1", **overrides)
    obs = map_mnemocore_observation(raw, now=NOW, valid_until=NOW + 60.0, journal_seq=7)
    assert obs.status == expected_status
    assert obs.reason == expected_reason
    assert obs.assurance == "observed"
    assert obs.observed_at == NOW
    assert obs.valid_until == NOW + 60.0


def test_mnemocore_mapper_detects_drift_via_pinned_comparison_and_blocks_null_gen():
    # Null eligibility_generation (e.g. imported legacy item) must fail closed as unknown.
    raw_null = _raw_mc_obs("mem-1", eligibility_generation=None, dependency_revision="dep-new")
    obs_null = map_mnemocore_observation(
        raw_null, now=NOW, valid_until=NOW + 60.0, journal_seq=8, pinned=None
    )
    assert obs_null.status == "unknown"
    assert obs_null.reason == "SOURCE_UNAVAILABLE"

    # With a valid eligibility_generation, pinned comparison still catches dependency/ref drift.
    raw = _raw_mc_obs("mem-1", eligibility_generation=0, dependency_revision="dep-new")
    pinned = {
        "source_id": "mem-1",
        "revision": "rev-1:e0:" + "dep-1" + "0" * 11,
        "eligibility_generation": 0,
        "dependency_revision": "dep-1" + "0" * 16,
        "origin_ref": "orig-1",
        "review_ref": None,
    }
    obs = map_mnemocore_observation(
        raw, now=NOW, valid_until=NOW + 60.0, journal_seq=8, pinned=pinned
    )
    assert obs.status == "stale"
    assert obs.reason == "SOURCE_REVISED"


# ------------------------------------------------------- evaluator edge cases


def test_evaluator_enforces_expiry_max_age_future_block_and_assurance():
    binding = {"team": "alpha", "repository": "demo", "task": "t1", "task_version": 1}
    req = {
        "id": "r1",
        "kind": "memory",
        "logical_id": "mem:scope:m1",
        "revision": "rev-1",
        "mandatory": True,
        "provider": "mem",
        "scope": "scope",
        "source_kind": "memory",
        "source_id": "m1",
        "required_assurance": "local_atomic",
        "max_observation_age_seconds": 30.0,
    }
    # valid_until < observed_at rejected
    with pytest.raises(InputContractError):
        assess_inputs(
            binding,
            [req],
            [
                {
                    "id": "r1",
                    "status": "current",
                    "observed_at": NOW,
                    "valid_until": NOW - 1,
                    "assurance": "observed",
                }
            ],
            "submit",
            NOW,
        )
    # required_assurance=local_atomic with observed fails closed
    weak = assess_inputs(
        binding,
        [req],
        [
            {
                "id": "r1",
                "status": "current",
                "observed_at": NOW,
                "valid_until": NOW + 60,
                "assurance": "observed",
            }
        ],
        "submit",
        NOW,
    )
    assert weak["outcome"] == "hold"
    assert "ASSURANCE_INSUFFICIENT" in weak["reason_codes"]
    assert weak["assurance"] == "observed"
    assert weak["valid_until"] == NOW + 60.0

    # max_observation_age_seconds exceeded turns current into expired
    aged = assess_inputs(
        binding,
        [{**req, "required_assurance": "observed"}],
        [
            {
                "id": "r1",
                "status": "current",
                "observed_at": NOW - 31.0,
                "valid_until": NOW + 60,
                "assurance": "observed",
            }
        ],
        "submit",
        NOW,
    )
    assert aged["outcome"] == "hold"
    assert "EVIDENCE_EXPIRED" in aged["reason_codes"]

    # Future timestamp does NOT downgrade a block (revoked/quarantined)
    future_block = assess_inputs(
        binding,
        [{**req, "required_assurance": "observed"}],
        [{"id": "r1", "status": "revoked", "observed_at": NOW + 60.0, "assurance": "observed"}],
        "submit",
        NOW,
    )
    assert future_block["outcome"] == "block"
    assert "SOURCE_WITHDRAWN" in future_block["reason_codes"]
    assert "OBSERVATION_FUTURE" in future_block["reason_codes"]


def test_config_rejects_bad_memory_policy_and_hides_paths_from_repositories_api(tmp_path: Path):
    # v2 without memory_sources still rejected
    with pytest.raises(ValueError):
        validate_input_policy({"version": 2, "mode": "strict"})
    # path/scope/on_unavailable=ignore rejected in memory_sources
    with pytest.raises(ValueError):
        validate_input_policy(
            {
                "version": 2,
                "mode": "strict",
                "memory_sources": [
                    {
                        "provider": "mem",
                        "purpose": "ctx",
                        "mandatory": True,
                        "required_assurance": "observed",
                        "max_observation_age_seconds": 60,
                        "on_unavailable": "ignore",
                    }
                ],
            }
        )
    # GET /v1/repositories never leaks db_path or raw scope config
    cfg = _v2_settings(tmp_path, mode="strict")
    with TestClient(create_app(cfg)) as client:
        resp = client.get(
            "/v1/repositories",
            headers={"Authorization": "Bearer tok-worker-" + "1" * 24},
        )
        assert resp.status_code == 200
        dumped = json.dumps(resp.json())
        assert "secret-vault-path" not in dumped
        assert "mnemo.db" not in dumped
        assert "alpha-demo-ctx" not in dumped


# ----------------------------------------------------------- workflow tests


def test_p3_full_happy_path_and_spoofed_local_atomic_rejected(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict", required_assurance="observed")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    clock = [NOW]
    store = Store(cfg.db_path, clock=lambda: clock[0])
    svc = TheoremGateService(cfg, store, memory_adapters={"mem": adapter})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    verifier = _user("verifier1", "verifier")
    reviewer = _user("reviewer1", "reviewer")

    task = svc.create_task(admin, "alpha", "Memory-bound task", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])
    assert claimed["input_decision"]["outcome"] == "eligible"
    assert claimed["input_decision"]["assurance"] == "observed"
    assert claimed["input_decision"]["valid_until"] == NOW + 60.0
    assert claimed["release_authorized"] is False

    # Confirm manifest schema is input-manifest/2 and columns persisted
    with store._connection() as conn:
        mrow = conn.execute("SELECT body FROM input_manifests LIMIT 1").fetchone()
        manifest = json.loads(mrow["body"])
        assert manifest["schema"] == MANIFEST_V2
        rrow = conn.execute(
            "SELECT provider, scope, source_kind, source_id FROM manifest_requirements WHERE kind='memory'"
        ).fetchone()
        assert dict(rrow) == {
            "provider": "mem",
            "scope": "alpha-demo-ctx",
            "source_kind": "memory",
            "source_id": "mem-1",
        }

    # Complete workflow
    submitted = svc.submit(
        worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
    )
    verified = svc.evidence(
        verifier, "alpha", task["id"], submitted["version"], SHA2, _pass_checks()
    )
    approved = svc.review(reviewer, "alpha", task["id"], verified["version"], "approved", "lgtm")
    assert approved["state"] == "approved"
    assert approved["release_authorized"] is False

    # Spoofed local_atomic from external adapter must still be treated as observed and held
    # when policy requires local_atomic.
    cfg2 = _v2_settings(
        tmp_path / "strict_atomic", mode="strict", required_assurance="local_atomic"
    )
    (tmp_path / "strict_atomic").mkdir(exist_ok=True)
    spoof = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    spoof.claim_assurance = "local_atomic"
    svc2 = TheoremGateService(
        cfg2, Store(cfg2.db_path, clock=lambda: clock[0]), memory_adapters={"mem": spoof}
    )
    t2 = svc2.create_task(admin, "alpha", "Atomic required", "demo", SHA)
    with pytest.raises(InputEligibilityError) as exc_info:
        svc2.claim(worker, "alpha", t2["id"], t2["version"])
    assert "ASSURANCE_INSUFFICIENT" in exc_info.value.decision["reason_codes"]


def test_p3_memory_drift_quarantine_membership_and_safe_exits(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict", required_assurance="observed")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    clock = [NOW]
    store = Store(cfg.db_path, clock=lambda: clock[0])
    svc = TheoremGateService(cfg, store, memory_adapters={"mem": adapter})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")

    task = svc.create_task(admin, "alpha", "Memory drift", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])

    # 1. Provider exception -> PROVIDER_UNAVAILABLE hold, no exception leak
    adapter.raise_exc = RuntimeError("secret db path /internal/vault.db")
    with pytest.raises(InputEligibilityError) as exc_down:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert "PROVIDER_UNAVAILABLE" in exc_down.value.decision["reason_codes"]
    assert "vault.db" not in json.dumps(exc_down.value.decision)
    adapter.raise_exc = None

    # 2. Quarantine -> SOURCE_QUARANTINED block
    adapter.observations["mem-1"] = _ok_obs(
        "mem-1", status="quarantined", reason="SOURCE_QUARANTINED", quarantine_reason="withdrawn"
    )
    with pytest.raises(InputEligibilityError) as exc_q:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert exc_q.value.decision["outcome"] == "block"
    assert "SOURCE_QUARANTINED" in exc_q.value.decision["reason_codes"]

    # 3. Newly added mandatory memory source -> MEMBERSHIP_CHANGED hold
    adapter.observations["mem-1"] = _ok_obs("mem-1")
    adapter.observations["mem-2"] = _ok_obs("mem-2")
    with pytest.raises(InputEligibilityError) as exc_mem:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert "MEMBERSHIP_CHANGED" in exc_mem.value.decision["reason_codes"]

    # 4. Safe exit (release by admin/owner) works even while memory provider is completely down
    adapter.raise_exc = RuntimeError("still down")
    released = svc.release(admin, "alpha", task["id"], claimed["version"])
    assert released["state"] == "open"


def test_p3_distinct_scopes_with_same_source_id_do_not_collide(tmp_path: Path):
    cfg = _v2_settings(
        tmp_path,
        mode="strict",
        extra_providers={
            "mem2": {
                "adapter": "mnemocore_readonly",
                "enabled": True,
                "db_path": str(tmp_path / "secret-vault-path" / "mnemo2.db"),
                "scopes": {
                    "alpha": {
                        "demo": {
                            "secondary_ctx": {
                                "scope_id": "alpha-demo-ctx-2",
                                "user_id": "u1",
                                "agent_id": "a1",
                                "memory_ids": ["mem-1"],
                            }
                        }
                    }
                },
            }
        },
        extra_sources=[
            {
                "provider": "mem2",
                "purpose": "secondary_ctx",
                "mandatory": True,
                "required_assurance": "observed",
                "max_observation_age_seconds": 60.0,
            }
        ],
    )
    a1 = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    a2 = _FakeMemoryAdapter("mem2", {"mem-1": _ok_obs("mem-1", revision="rev-2:e1:dep2")})
    clock = [NOW]
    store = Store(cfg.db_path, clock=lambda: clock[0])
    svc = TheoremGateService(cfg, store, memory_adapters={"mem": a1, "mem2": a2})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")

    task = svc.create_task(admin, "alpha", "Two scopes same ID", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])
    assert claimed["input_decision"]["outcome"] == "eligible"
    assert (
        claimed["input_decision"]["coverage"]["required_count"] == 4
    )  # task, policy, mem:mem-1, mem2:mem-1


def test_p3_v1_to_v2_schema_migration_preserves_existing_manifest(tmp_path: Path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(
            "CREATE TABLE input_eligibility_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute("INSERT INTO input_eligibility_meta VALUES ('schema_version', '1')")
        conn.execute("INSERT INTO input_eligibility_meta VALUES ('authority_epoch', 'ep1')")
        conn.execute(
            "CREATE TABLE manifest_requirements ("
            "manifest_id TEXT NOT NULL, requirement_id TEXT NOT NULL, kind TEXT NOT NULL, "
            "logical_id TEXT NOT NULL, revision TEXT NOT NULL, mandatory INTEGER NOT NULL, "
            "PRIMARY KEY(manifest_id, requirement_id))"
        )
        conn.execute(
            "INSERT INTO manifest_requirements VALUES ('m1', 'r1', 'task', 't1', 'rev1', 1)"
        )
        assert ensure_schema(conn) is True
        row = conn.execute(
            "SELECT value FROM input_eligibility_meta WHERE key='schema_version'"
        ).fetchone()
        assert row["value"] == str(SCHEMA_VERSION)
        req = conn.execute(
            "SELECT manifest_id, provider, scope, source_kind, source_id FROM manifest_requirements"
        ).fetchone()
        assert dict(req) == {
            "manifest_id": "m1",
            "provider": None,
            "scope": None,
            "source_kind": None,
            "source_id": None,
        }
    finally:
        conn.close()


def test_p3_remote_mcp_adapter_preserves_input_decision_on_refusal(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    store = Store(cfg.db_path, clock=lambda: NOW)
    svc = TheoremGateService(cfg, store, memory_adapters={"mem": adapter})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "MCP parity", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])
    adapter.observations["mem-1"] = _ok_obs("mem-1", status="revoked", reason="SOURCE_WITHDRAWN")

    from theoremgate.client import TheoremGateClientError
    from theoremgate.mcp_http import ServiceAdapter

    mcp_adapter = ServiceAdapter(svc, worker)
    with pytest.raises(TheoremGateClientError) as exc_info:
        mcp_adapter.submit(
            "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert exc_info.value.status == 409
    assert exc_info.value.input_decision is not None
    assert exc_info.value.input_decision["outcome"] == "block"
    assert "SOURCE_WITHDRAWN" in exc_info.value.input_decision["reason_codes"]


def test_p3_no_external_adapter_call_runs_inside_write_transaction(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict")
    store = Store(cfg.db_path, clock=lambda: NOW)
    observed_in_tx: list[bool] = []

    class _TxCheckingAdapter(_FakeMemoryAdapter):
        def enumerate_and_observe(self, request: MemoryScopeRequest) -> MemoryBatchResult:
            # A second writer connection must be able to acquire BEGIN IMMEDIATE while
            # the external memory adapter executes.
            probe = sqlite3.connect(cfg.db_path, timeout=0.5, isolation_level=None)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.execute("ROLLBACK")
                observed_in_tx.append(False)
            except sqlite3.OperationalError:
                observed_in_tx.append(True)
            finally:
                probe.close()
            return super().enumerate_and_observe(request)

    adapter = _TxCheckingAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    svc = TheoremGateService(cfg, store, memory_adapters={"mem": adapter})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "No write lock during IO", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])
    assert claimed["state"] == "claimed"
    assert observed_in_tx and all(flag is False for flag in observed_in_tx)


def test_p3_real_mnemocore_dual_sqlite_integration(tmp_path: Path):
    """End-to-end test against actual MnemoCore observe_memory_inputs()."""
    am = pytest.importorskip("mnemocore.agent_memory")
    mnemo_db = tmp_path / "mnemo.db"
    scope = am.MemoryScope(
        user_id="alice",
        agent_id="worker-agent",
        tenant_id="local",
        project_id="demo",
    )
    mem = am.SyncAgentMemory.open(mnemo_db, scope=scope)
    try:
        root = mem.remember("Use TLS 1.3 for all external calls.", kind=am.MemoryKind.FACT)
        derived = mem.remember_derived(
            "Service checklist: verify TLS 1.3.",
            source_memory_ids=[root.id],
            kind=am.MemoryKind.SUMMARY,
        )
        cfg = _v2_settings(
            tmp_path,
            mode="strict",
            scope_entry={
                "scope_id": "alpha-demo-real-mnemo",
                "user_id": "alice",
                "agent_id": "worker-agent",
                "tenant_id": "local",
                "project_id": "demo",
                "memory_ids": [derived.id],
            },
        )
        cfg.integrations["memory_providers"]["mem"]["db_path"] = str(mnemo_db)
        adapter = MnemoCoreObservationAdapter(
            "mem", db_path=mnemo_db, max_depth=16, timeout_seconds=2.0
        )
        svc = TheoremGateService(
            cfg, Store(cfg.db_path, clock=lambda: NOW), memory_adapters={"mem": adapter}
        )
        admin = _user("admin1", "admin")
        worker = _user("worker1", "worker")
        task = svc.create_task(admin, "alpha", "Real MnemoCore task", "demo", SHA)
        claimed = svc.claim(worker, "alpha", task["id"], task["version"])
        assert claimed["input_decision"]["outcome"] == "eligible"
        assert claimed["input_decision"]["assurance"] == "observed"

        # Mutate MnemoCore DB: quarantine root -> submit must BLOCK with SOURCE_QUARANTINED
        mem.quarantine(root.id, reason="withdrawn")
        with pytest.raises(InputEligibilityError) as exc_q:
            svc.submit(
                worker,
                "alpha",
                task["id"],
                claimed["version"],
                claimed["lease_token"],
                SHA2,
                "done",
            )
        assert exc_q.value.decision["outcome"] == "block"
        assert "SOURCE_QUARANTINED" in exc_q.value.decision["reason_codes"]
        # Ensure private memory content never leaks into TheoremGate decision body
        assert "Use TLS 1.3" not in json.dumps(exc_q.value.decision)

        # Restore root -> eligibility_generation bumped -> submit must HOLD with SOURCE_REVISED
        mem.restore(root.id)
        with pytest.raises(InputEligibilityError) as exc_r:
            svc.submit(
                worker,
                "alpha",
                task["id"],
                claimed["version"],
                claimed["lease_token"],
                SHA2,
                "done",
            )
        assert exc_r.value.decision["outcome"] == "hold"
        assert "SOURCE_REVISED" in exc_r.value.decision["reason_codes"]
    finally:
        mem.close()


# ----------------------------------------- review-finding regression tests


def test_p3_multichunk_rejects_intrabatch_journal_seq_mismatch():
    ids = [f"m-{i}" for i in range(1005)]
    calls = 0

    class _ShiftingClient:
        def observe_memory_inputs(self, chunk, *, max_depth=16):
            nonlocal calls
            calls += 1
            seq = 10 if calls == 1 else 11
            return {
                "schema": MNEMOCORE_OBSERVATION_SCHEMA,
                "journal_seq": seq,
                "observations": [_raw_mc_obs(mid) for mid in chunk],
            }

    adapter = MnemoCoreObservationAdapter("mem", client=_ShiftingClient())
    req = MemoryScopeRequest(
        team="alpha",
        repository="demo",
        purpose="task_context",
        scope="s1",
        scope_config=MemoryScopeConfig(
            scope_id="s1", memory_ids=tuple(ids), enumeration_declared=True
        ),
        task_id="t1",
        attempt_no=1,
        action="claim",
        now=NOW,
        timeout_seconds=2.0,
        max_age_seconds=60.0,
    )
    res = adapter.enumerate_and_observe(req)
    assert calls == 2
    assert res.provider_error == "PROVIDER_UNAVAILABLE"


def test_p3_request_max_depth_zero_and_false_rejected_not_defaulted():
    class _Client:
        def __init__(self):
            self.called = False

        def observe_memory_inputs(self, chunk, *, max_depth=16):
            self.called = True
            return {
                "schema": MNEMOCORE_OBSERVATION_SCHEMA,
                "journal_seq": 1,
                "observations": [_raw_mc_obs(mid) for mid in chunk],
            }

    for bad_depth in (0, False):
        client = _Client()
        adapter = MnemoCoreObservationAdapter("mem", client=client)
        req = MemoryScopeRequest(
            team="alpha",
            repository="demo",
            purpose="task_context",
            scope="s1",
            scope_config=MemoryScopeConfig(
                scope_id="s1", memory_ids=("m1",), enumeration_declared=True
            ),
            task_id="t1",
            attempt_no=1,
            action="claim",
            now=NOW,
            timeout_seconds=2.0,
            max_age_seconds=60.0,
            max_depth=bad_depth,  # type: ignore[arg-type]
        )
        res = adapter.enumerate_and_observe(req)
        assert res.provider_error == "INPUT_CONTRACT_INVALID"
        assert client.called is False


def test_p3_async_client_in_running_event_loop_fails_closed_without_warning():
    import asyncio
    import warnings

    class _AsyncClient:
        async def observe_memory_inputs(self, chunk, *, max_depth=16):
            return {
                "schema": MNEMOCORE_OBSERVATION_SCHEMA,
                "journal_seq": 1,
                "observations": [_raw_mc_obs(mid) for mid in chunk],
            }

        async def close(self):
            return None

    async def _run():
        adapter = MnemoCoreObservationAdapter("mem", client=_AsyncClient())
        req = MemoryScopeRequest(
            team="alpha",
            repository="demo",
            purpose="task_context",
            scope="s1",
            scope_config=MemoryScopeConfig(
                scope_id="s1", memory_ids=("m1",), enumeration_declared=True
            ),
            task_id="t1",
            attempt_no=1,
            action="claim",
            now=NOW,
            timeout_seconds=2.0,
            max_age_seconds=60.0,
        )
        res = adapter.enumerate_and_observe(req)
        adapter.close()
        return res

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        res = asyncio.run(_run())
    assert res.provider_error == "PROVIDER_UNAVAILABLE"
    assert not [w for w in caught if "never awaited" in str(w.message)]


def test_p3_config_relative_db_path_enabled_missing_path_disabled_skip_and_bounds(tmp_path: Path):
    from theoremgate.config import load_settings

    # 1. load_settings resolves relative db_path against config.json parent directory.
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    raw_cfg = {
        "db_path": str(tmp_path / "theoremgate.db"),
        "tokens": [
            {
                "token_sha256": _sha("tok-worker-" + "1" * 24),
                "actor": "worker1",
                "teams": ["alpha"],
                "role": "worker",
                "kind": "human",
            }
        ],
        "repositories": {
            "demo": {
                "required_checks": ["pytest"],
                "input_policy": {
                    "version": 2,
                    "mode": "strict",
                    "memory_sources": [
                        {
                            "provider": "mem",
                            "purpose": "task_context",
                            "mandatory": True,
                            "required_assurance": "observed",
                            "max_observation_age_seconds": 60.0,
                        }
                    ],
                },
            }
        },
        "integrations": {
            "memory_providers": {
                "mem": {
                    "adapter": "mnemocore_readonly",
                    "enabled": True,
                    "db_path": "data/mnemo.db",
                    "scopes": {"alpha": {"demo": {"task_context": {"scope_id": "s1"}}}},
                }
            }
        },
    }
    cfg_path = cfg_dir / "config.json"
    cfg_path.write_text(json.dumps(raw_cfg), encoding="utf-8")
    loaded = load_settings(cfg_path)
    expected_db = str((cfg_dir / "data" / "mnemo.db").resolve())
    assert loaded.integrations["memory_providers"]["mem"]["db_path"] == expected_db

    # 2. Enabled mnemocore_readonly without db_path is rejected.
    bad_no_path = _v2_settings(tmp_path, mode="strict")
    del bad_no_path.integrations["memory_providers"]["mem"]["db_path"]
    with pytest.raises(ValueError, match="db_path"):
        Settings.model_validate(bad_no_path.model_dump())

    # 3. Disabled provider without db_path is accepted and skipped by build_memory_adapters.
    disabled_cfg = _v2_settings(tmp_path, mode="strict", provider_enabled=False)
    del disabled_cfg.integrations["memory_providers"]["mem"]["db_path"]
    validated = Settings.model_validate(disabled_cfg.model_dump())
    assert build_memory_adapters(validated) == {}

    # 4. NUL bytes and >256-char strings rejected in scope fields and memory_ids.
    for bad_val in ("abc\x00def", "x" * 257):
        with pytest.raises(ValueError):
            _v2_settings(
                tmp_path,
                scope_entry={"scope_id": "s1", "user_id": bad_val, "memory_ids": ["m1"]},
            )
        with pytest.raises(ValueError):
            _v2_settings(
                tmp_path,
                scope_entry={"scope_id": "s1", "user_id": "u1", "memory_ids": [bad_val]},
            )


def test_p3_http_remote_mcp_submit_preserves_input_decision_in_error_body(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    app = create_app(cfg)
    app.state.store.clock = lambda: NOW
    app.state.memory_adapters = {"mem": adapter}
    app.state.service.memory_adapters = {"mem": adapter}
    app.state.service.input_gate.memory_adapters = {"mem": adapter}
    admin_hdr = {"Authorization": "Bearer tok-admin-" + "4" * 24}
    worker_hdr = {"Authorization": "Bearer tok-worker-" + "1" * 24}
    with TestClient(app) as client:
        created = client.post(
            "/v1/teams/alpha/tasks",
            headers=admin_hdr,
            json={"title": "HTTP MCP parity", "repository": "demo", "base_revision": SHA},
        )
        assert created.status_code == 201
        task = created.json()
        claimed = client.post(
            f"/v1/teams/alpha/tasks/{task['id']}/claim",
            headers=worker_hdr,
            json={"expected_version": task["version"]},
        )
        assert claimed.status_code == 200
        cdata = claimed.json()
        # Withdraw memory source before MCP submit call.
        adapter.observations["mem-1"] = _ok_obs(
            "mem-1", status="revoked", reason="SOURCE_WITHDRAWN"
        )
        rpc = client.post(
            "/mcp",
            headers=worker_hdr,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "theoremgate_submit",
                    "arguments": {
                        "team": "alpha",
                        "task_id": task["id"],
                        "expected_version": cdata["version"],
                        "lease_token": cdata["lease_token"],
                        "revision": SHA2,
                        "summary": "done",
                    },
                },
            },
        )
        assert rpc.status_code == 200
        result = rpc.json()["result"]
        assert result["isError"] is True
        err = result["structuredContent"]["error"]
        assert err["input_decision"]["outcome"] == "block"
        assert "SOURCE_WITHDRAWN" in err["input_decision"]["reason_codes"]


def test_p3_real_mnemocore_imported_non_derived_fails_closed(tmp_path: Path):
    """Imported/legacy non-derived rows with null eligibility_generation fail closed."""
    am = pytest.importorskip("mnemocore.agent_memory")
    src_db = tmp_path / "mnemo_src.db"
    mnemo_db = tmp_path / "mnemo_imported.db"
    scope = am.MemoryScope(
        user_id="alice",
        agent_id="worker-agent",
        tenant_id="local",
        project_id="demo",
    )
    src_mem = am.SyncAgentMemory.open(src_db, scope=scope)
    try:
        root = src_mem.remember("Imported fact.", kind=am.MemoryKind.FACT)
        bundle = src_mem.export_bundle()
    finally:
        src_mem.close()

    dst_mem = am.SyncAgentMemory.open(mnemo_db, scope=scope)
    try:
        dst_mem.import_bundle(bundle)
    finally:
        dst_mem.close()

    cfg = _v2_settings(
        tmp_path,
        mode="strict",
        scope_entry={
            "scope_id": "alpha-demo-legacy",
            "user_id": "alice",
            "agent_id": "worker-agent",
            "tenant_id": "local",
            "project_id": "demo",
            "memory_ids": [root.id],
        },
    )
    cfg.integrations["memory_providers"]["mem"]["db_path"] = str(mnemo_db)
    adapter = MnemoCoreObservationAdapter(
        "mem", db_path=mnemo_db, max_depth=16, timeout_seconds=2.0
    )
    svc = TheoremGateService(
        cfg, Store(cfg.db_path, clock=lambda: NOW), memory_adapters={"mem": adapter}
    )
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Legacy memory", "demo", SHA)
    with pytest.raises(InputEligibilityError) as exc_info:
        svc.claim(worker, "alpha", task["id"], task["version"])
    assert exc_info.value.decision["outcome"] == "hold"
    assert "SOURCE_UNAVAILABLE" in exc_info.value.decision["reason_codes"]


# ------------------------------------------- Neon validation regression tests


def test_neon_h1_clock_advancing_during_prefetch_triggers_evidence_expired(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict", max_age=5.0)
    clock = [NOW]

    class _SlowAdapter(_FakeMemoryAdapter):
        def enumerate_and_observe(self, request: MemoryScopeRequest) -> MemoryBatchResult:
            res = super().enumerate_and_observe(request)
            clock[0] += 120.0
            return res

    adapter = _SlowAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    store = Store(cfg.db_path, clock=lambda: clock[0])
    svc = TheoremGateService(cfg, store, memory_adapters={"mem": adapter})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Slow prefetch", "demo", SHA)
    with pytest.raises(InputEligibilityError) as exc_info:
        svc.claim(worker, "alpha", task["id"], task["version"])
    decision = exc_info.value.decision
    assert decision["outcome"] == "hold"
    assert "EVIDENCE_EXPIRED" in decision["reason_codes"]
    assert decision["checked_at"] == NOW + 120.0


def test_neon_h2_stale_prefetched_snapshot_across_attempts_rejected(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    store = Store(cfg.db_path, clock=lambda: NOW)
    svc = TheoremGateService(cfg, store, memory_adapters={"mem": adapter})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Attempt swap", "demo", SHA)
    c1 = svc.claim(worker, "alpha", task["id"], task["version"])
    stale_snap = svc.input_gate.prefetch_memory("alpha", task["id"], "submit")
    assert stale_snap is not None and stale_snap["attempt_no"] == 1
    svc.release(admin, "alpha", task["id"], c1["version"])
    c2 = svc.claim(worker, "alpha", task["id"], c1["version"] + 1)
    assert c2["input_decision"]["binding"]["attempt"] == 2
    from theoremgate.attempts import latest_attempt

    with store._connection() as conn:
        t_row = store._fetch(conn, "alpha", task["id"])[1]
        a2 = latest_attempt(conn, "alpha", task["id"])
        decision = svc.input_gate.evaluate(
            conn, t_row, a2, "submit", "worker1", None, memory_snapshots=stale_snap
        )
    assert decision["outcome"] == "hold"
    assert "PROVIDER_UNAVAILABLE" in decision["reason_codes"]
    assert "MEMBERSHIP_CHANGED" not in decision["reason_codes"]


@pytest.mark.parametrize(
    ("overrides", "expected_status", "expected_reason"),
    [
        ({"status": "current", "current_revision_id": None}, "unknown", "INPUT_CONTRACT_INVALID"),
        (
            {"status": "current", "source_revised_since_derivation": True},
            "stale",
            "SOURCE_REVISED",
        ),
        (
            {
                "status": "current",
                "revalidated": True,
                "review_current": False,
                "eligibility_changed_since_review": True,
            },
            "stale",
            "SOURCE_REVISED",
        ),
        (
            {"status": "current", "reason_codes": ["SOURCE_QUARANTINED"]},
            "unknown",
            "INPUT_CONTRACT_INVALID",
        ),
        (
            {
                "status": "revalidated",
                "revalidated": False,
                "review_current": True,
                "eligibility_changed_since_review": False,
            },
            "unknown",
            "INPUT_CONTRACT_INVALID",
        ),
        ({"status": "current", "origin_ref": 12345}, "unknown", "INPUT_CONTRACT_INVALID"),
        (
            {"status": "current", "dependency_revision": ["bad"]},
            "unknown",
            "INPUT_CONTRACT_INVALID",
        ),
    ],
)
def test_neon_h3_contradictory_clean_payloads_fail_closed(
    overrides, expected_status, expected_reason
):
    raw = _raw_mc_obs("mem-1", **overrides)
    obs = map_mnemocore_observation(raw, now=NOW, valid_until=NOW + 60.0, journal_seq=1)
    assert obs.status == expected_status
    assert obs.reason == expected_reason


def test_neon_h5_tampered_manifest_optional_v2_field_returns_contract_invalid(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    store = Store(cfg.db_path, clock=lambda: NOW)
    svc = TheoremGateService(cfg, store, memory_adapters={"mem": adapter})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Tampered manifest", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])
    with store._connection() as conn:
        row = conn.execute("SELECT id, body FROM input_manifests LIMIT 1").fetchone()
        manifest = json.loads(row["body"])
        for req in manifest["requirements"]:
            if req["kind"] == "memory":
                req["journal_seq"] = "bad_seq"
        conn.execute(
            "UPDATE input_manifests SET body=? WHERE id=?",
            (json.dumps(manifest), row["id"]),
        )
    with pytest.raises(InputEligibilityError) as exc_info:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert exc_info.value.decision["outcome"] == "hold"
    assert "INPUT_CONTRACT_INVALID" in exc_info.value.decision["reason_codes"]


def test_neon_m1_missing_assurance_fails_local_atomic_requirement():
    binding = {"team": "alpha", "repository": "demo", "task": "t1", "task_version": 1}
    req = {
        "id": "r1",
        "kind": "memory",
        "logical_id": "mem:s1:m1",
        "revision": "rev-1",
        "mandatory": True,
        "provider": "mem",
        "scope": "s1",
        "source_kind": "memory",
        "source_id": "m1",
        "required_assurance": "local_atomic",
        "max_observation_age_seconds": 60.0,
    }
    decision = assess_inputs(
        binding,
        [req],
        [{"id": "r1", "status": "current", "observed_at": NOW}],
        "submit",
        NOW,
    )
    assert decision["outcome"] == "hold"
    assert "ASSURANCE_INSUFFICIENT" in decision["reason_codes"]


def test_neon_m2_regressing_journal_seq_preserves_block_and_respects_optional(tmp_path: Path):
    # 1. Mandatory quarantined item with regressed journal_seq stays BLOCK.
    cfg = _v2_settings(tmp_path / "mand", mode="strict", mandatory=True)
    (tmp_path / "mand").mkdir(exist_ok=True)
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1", journal_seq=5)})
    adapter.journal_seq = 5
    svc = TheoremGateService(
        cfg, Store(cfg.db_path, clock=lambda: NOW), memory_adapters={"mem": adapter}
    )
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Regress block", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])
    adapter.journal_seq = 2
    adapter.observations["mem-1"] = _ok_obs(
        "mem-1",
        status="quarantined",
        reason="SOURCE_QUARANTINED",
        quarantine_reason="withdrawn",
        journal_seq=2,
    )
    with pytest.raises(InputEligibilityError) as exc_info:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert exc_info.value.decision["outcome"] == "block"
    assert "SOURCE_QUARANTINED" in exc_info.value.decision["reason_codes"]

    # 2. Optional source with regressed journal_seq does NOT hold submit.
    cfg2 = _v2_settings(tmp_path / "opt", mode="strict", mandatory=False)
    (tmp_path / "opt").mkdir(exist_ok=True)
    adapter2 = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1", journal_seq=5)})
    adapter2.journal_seq = 5
    svc2 = TheoremGateService(
        cfg2, Store(cfg2.db_path, clock=lambda: NOW), memory_adapters={"mem": adapter2}
    )
    t2 = svc2.create_task(admin, "alpha", "Regress optional", "demo", SHA)
    c2 = svc2.claim(worker, "alpha", t2["id"], t2["version"])
    adapter2.journal_seq = 2
    adapter2.observations["mem-1"] = _ok_obs("mem-1", journal_seq=2)
    submitted = svc2.submit(
        worker, "alpha", t2["id"], c2["version"], c2["lease_token"], SHA2, "done"
    )
    assert submitted["state"] == "awaiting_verification"


def test_neon_m3_view_in_mode_off_never_calls_memory_adapter(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="off")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    svc = TheoremGateService(
        cfg, Store(cfg.db_path, clock=lambda: NOW), memory_adapters={"mem": adapter}
    )
    admin = _user("admin1", "admin")
    task = svc.create_task(admin, "alpha", "Mode off view", "demo", SHA)
    result = svc.eligibility(_user("worker1", "worker"), "alpha", task["id"])
    assert result["mode"] == "off"
    assert adapter.calls == []


def test_neon_m4_duplicate_scope_id_across_purposes_rejected(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict")
    cfg.integrations["memory_providers"]["mem"]["scopes"]["alpha"]["demo"]["other_purpose"] = {
        "scope_id": "alpha-demo-ctx",
        "user_id": "u1",
        "agent_id": "a1",
        "memory_ids": ["mem-2"],
    }
    with pytest.raises(ValueError, match="Duplicate scope_id"):
        Settings.model_validate(cfg.model_dump())


def test_neon_m5_symlinked_or_junctioned_parent_dir_rejected(tmp_path: Path):
    import os
    import subprocess

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    db_file = real_dir / "mnemo.db"
    db_file.write_bytes(b"placeholder")
    link_dir = tmp_path / "link_dir"
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip("NTFS junction creation unavailable")
    else:
        os.symlink(real_dir, link_dir)

    adapter = MnemoCoreObservationAdapter("mem", db_path=link_dir / "mnemo.db")
    with pytest.raises(FileNotFoundError):
        adapter._open_readonly_sqlite(
            MemoryScopeConfig(
                scope_id="s1",
                user_id="u1",
                agent_id="a1",
                memory_ids=("m1",),
                enumeration_declared=True,
            ),
            2.0,
        )


def test_neon_m6_leading_underscore_memory_id_accepted_end_to_end(tmp_path: Path):
    cfg = _v2_settings(
        tmp_path,
        mode="strict",
        scope_entry={
            "scope_id": "alpha-demo-ctx",
            "user_id": "u1",
            "agent_id": "a1",
            "memory_ids": ["_leading_underscore_id"],
        },
    )
    adapter = _FakeMemoryAdapter(
        "mem", {"_leading_underscore_id": _ok_obs("_leading_underscore_id")}
    )
    svc = TheoremGateService(
        cfg, Store(cfg.db_path, clock=lambda: NOW), memory_adapters={"mem": adapter}
    )
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Leading underscore", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])
    assert claimed["input_decision"]["outcome"] == "eligible"


def test_neon_l2_review_ref_none_to_populated_detected_as_drift(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1", review_ref=None)})
    svc = TheoremGateService(
        cfg, Store(cfg.db_path, clock=lambda: NOW), memory_adapters={"mem": adapter}
    )
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Review ref drift", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])
    adapter.observations["mem-1"] = _ok_obs("mem-1", review_ref="rev-new-99")
    with pytest.raises(InputEligibilityError) as exc_info:
        svc.submit(
            worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
        )
    assert exc_info.value.decision["outcome"] == "hold"
    assert "SOURCE_REVISED" in exc_info.value.decision["reason_codes"]


def test_neon_round2_h1_revalidated_and_restored_real_mnemocore(tmp_path: Path):
    """Valid MnemoCore revalidated and restored current records with historical reason_codes pass."""
    am = pytest.importorskip("mnemocore.agent_memory")
    mnemo_db = tmp_path / "mnemo_reval.db"
    scope = am.MemoryScope(
        user_id="alice",
        agent_id="worker-agent",
        tenant_id="local",
        project_id="demo",
    )
    mem = am.SyncAgentMemory.open(mnemo_db, scope=scope)
    try:
        r_root = mem.remember("TLS 1.2 policy.", kind=am.MemoryKind.FACT)
        d_sum = mem.remember_derived(
            "Checklist referencing TLS 1.2.",
            source_memory_ids=[r_root.id],
            kind=am.MemoryKind.SUMMARY,
        )
        mem.supersede(r_root.id, "TLS 1.3 policy.", effective_at="2026-12-20T00:00:00Z")
        mem.revalidate(d_sum.id, reason="checked", actor="reviewer1")

        r_restored = mem.remember("Temporary rule.", kind=am.MemoryKind.FACT)
        mem.quarantine(r_restored.id, reason="disputed")
        mem.restore(r_restored.id)

        cfg = _v2_settings(
            tmp_path,
            mode="strict",
            scope_entry={
                "scope_id": "alpha-demo-reval",
                "user_id": "alice",
                "agent_id": "worker-agent",
                "tenant_id": "local",
                "project_id": "demo",
                "memory_ids": [d_sum.id, r_restored.id],
            },
        )
        cfg.integrations["memory_providers"]["mem"]["db_path"] = str(mnemo_db)
        adapter = MnemoCoreObservationAdapter(
            "mem", db_path=mnemo_db, max_depth=16, timeout_seconds=2.0
        )
        svc = TheoremGateService(
            cfg, Store(cfg.db_path, clock=lambda: NOW), memory_adapters={"mem": adapter}
        )
        admin = _user("admin1", "admin")
        worker = _user("worker1", "worker")
        task = svc.create_task(admin, "alpha", "Revalidated and restored", "demo", SHA)
        claimed = svc.claim(worker, "alpha", task["id"], task["version"])
        assert claimed["input_decision"]["outcome"] == "eligible"
    finally:
        mem.close()


def test_neon_round2_h2_tampered_null_journal_seq_no_500(tmp_path: Path):
    cfg = _v2_settings(tmp_path, mode="strict")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    store = Store(cfg.db_path, clock=lambda: NOW)
    svc = TheoremGateService(cfg, store, memory_adapters={"mem": adapter})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc.create_task(admin, "alpha", "Null journal_seq", "demo", SHA)
    claimed = svc.claim(worker, "alpha", task["id"], task["version"])
    with store._connection() as conn:
        row = conn.execute("SELECT id, body FROM input_manifests LIMIT 1").fetchone()
        manifest = json.loads(row["body"])
        for req in manifest["requirements"]:
            if req["kind"] == "memory":
                req["journal_seq"] = None
        conn.execute(
            "UPDATE input_manifests SET body=? WHERE id=?",
            (json.dumps(manifest), row["id"]),
        )
    # Must NOT raise TypeError; evaluates cleanly.
    submitted = svc.submit(
        worker, "alpha", task["id"], claimed["version"], claimed["lease_token"], SHA2, "done"
    )
    assert submitted["state"] == "awaiting_verification"


def test_neon_round2_m1_load_settings_preserves_junction_for_adapter_guard(tmp_path: Path):
    import os
    import subprocess

    from theoremgate.config import load_settings

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    real_dir = cfg_dir / "real_vault"
    real_dir.mkdir()
    (real_dir / "mc.db").write_bytes(b"placeholder")
    link_dir = cfg_dir / "junc_vault"
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_dir), str(real_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.skip("NTFS junction creation unavailable")
    else:
        os.symlink(real_dir, link_dir)

    raw_cfg = {
        "db_path": str(tmp_path / "theoremgate.db"),
        "tokens": [
            {
                "token_sha256": _sha("tok-worker-" + "1" * 24),
                "actor": "worker1",
                "teams": ["alpha"],
                "role": "worker",
                "kind": "human",
            }
        ],
        "repositories": {
            "demo": {
                "required_checks": ["pytest"],
                "input_policy": {
                    "version": 2,
                    "mode": "strict",
                    "memory_sources": [
                        {
                            "provider": "mem",
                            "purpose": "task_context",
                            "mandatory": True,
                            "required_assurance": "observed",
                            "max_observation_age_seconds": 60.0,
                        }
                    ],
                },
            }
        },
        "integrations": {
            "memory_providers": {
                "mem": {
                    "adapter": "mnemocore_readonly",
                    "enabled": True,
                    "db_path": "junc_vault/mc.db",
                    "scopes": {
                        "alpha": {
                            "demo": {
                                "task_context": {
                                    "scope_id": "s1",
                                    "user_id": "u1",
                                    "agent_id": "a1",
                                    "memory_ids": ["m1"],
                                }
                            }
                        }
                    },
                }
            }
        },
    }
    cfg_path = cfg_dir / "config.json"
    cfg_path.write_text(json.dumps(raw_cfg), encoding="utf-8")
    loaded = load_settings(cfg_path)
    assert "junc_vault" in loaded.integrations["memory_providers"]["mem"]["db_path"]
    adapter = build_memory_adapters(loaded)["mem"]
    req = MemoryScopeRequest(
        team="alpha",
        repository="demo",
        purpose="task_context",
        scope="s1",
        scope_config=MemoryScopeConfig(
            scope_id="s1",
            user_id="u1",
            agent_id="a1",
            memory_ids=("m1",),
            enumeration_declared=True,
        ),
        task_id="t1",
        attempt_no=1,
        action="claim",
        now=NOW,
        timeout_seconds=2.0,
        max_age_seconds=60.0,
    )
    res = adapter.enumerate_and_observe(req)
    assert res.provider_error == "PROVIDER_UNAVAILABLE"


def test_neon_round2_m2_view_mode_off_on_claimed_task_skips_adapter(tmp_path: Path):
    cfg_strict = _v2_settings(tmp_path, mode="strict")
    adapter = _FakeMemoryAdapter("mem", {"mem-1": _ok_obs("mem-1")})
    store = Store(cfg_strict.db_path, clock=lambda: NOW)
    svc_strict = TheoremGateService(cfg_strict, store, memory_adapters={"mem": adapter})
    admin = _user("admin1", "admin")
    worker = _user("worker1", "worker")
    task = svc_strict.create_task(admin, "alpha", "Claimed then mode off", "demo", SHA)
    svc_strict.claim(worker, "alpha", task["id"], task["version"])
    adapter.calls.clear()

    cfg_off = _v2_settings(tmp_path, mode="off")
    svc_off = TheoremGateService(cfg_off, store, memory_adapters={"mem": adapter})
    view = svc_off.eligibility(worker, "alpha", task["id"])
    assert view["mode"] == "off"
    assert adapter.calls == []
