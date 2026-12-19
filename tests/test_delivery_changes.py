import pytest

from theoremgate.delivery import DeliveryStore
from theoremgate.delivery_service import DeliveryService
from theoremgate.service import TheoremGateService
from theoremgate.store import Store, TheoremGateError

SHA = "a" * 40
REVISION = "b" * 40


def task(store, team="alpha", repository="demo", acceptance=None):
    return store.create_task(
        team,
        "Synthetic delivery work",
        repository,
        SHA,
        "alice",
        required_checks=["pytest"],
        acceptance=["Synthetic acceptance criterion."] if acceptance is None else acceptance,
    )


def approved_task(store, acceptance=None):
    item = task(store, acceptance=acceptance)
    claimed = store.claim_task("alpha", item["id"], "alice", item["version"])
    submitted = store.submit_task(
        "alpha",
        item["id"],
        "alice",
        claimed["version"],
        claimed["lease_token"],
        REVISION,
        "Synthetic summary",
    )
    verified = store.record_evidence(
        "alpha",
        item["id"],
        "verifier",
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
    return store.review_task(
        "alpha",
        item["id"],
        "reviewer",
        verified["version"],
        "approved",
        "Synthetic approval",
    )


def ready_task(store):
    item = task(store)
    claimed = store.claim_task("alpha", item["id"], "alice", item["version"])
    submitted = store.submit_task(
        "alpha",
        item["id"],
        "alice",
        claimed["version"],
        claimed["lease_token"],
        REVISION,
        "Synthetic summary",
    )
    return store.record_evidence(
        "alpha",
        item["id"],
        "verifier",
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


def users():
    return {
        "worker": {
            "actor": "alice",
            "role": "worker",
            "kind": "human",
            "teams": ["alpha"],
        },
        "verifier": {
            "actor": "verifier",
            "role": "verifier",
            "kind": "human",
            "teams": ["alpha"],
        },
        "agent": {
            "actor": "agent",
            "role": "worker",
            "kind": "agent",
            "teams": ["alpha"],
        },
        "foreign": {
            "actor": "bob",
            "role": "worker",
            "kind": "human",
            "teams": ["beta"],
        },
    }


def delivery(service, task_id):
    return service.change_save(
        users()["worker"],
        "alpha",
        {
            "title": "Deliver shared capability",
            "owner": "alice",
            "targets": [
                {
                    "product": "current",
                    "repository": "demo",
                    "task_id": task_id,
                    "disposition": "required",
                },
                {
                    "product": "legacy",
                    "repository": "demo",
                    "disposition": "deferred",
                    "reason": "Synthetic legacy dependency",
                    "consumption": "code_port",
                    "supported_version": "current",
                },
            ],
        },
    )


def test_change_derives_required_target_status_without_user_approval(settings, tmp_path):
    store = Store(tmp_path / "delivery.db")
    theoremgate = TheoremGateService(settings, store)
    service = DeliveryService(theoremgate, DeliveryStore(store))
    item = task(store)

    result = delivery(service, item["id"])

    required = result["matrix"][0]
    assert required["implementation_ready"] is False
    assert required["compatibility_ready"] is False
    assert required["release"] == "unknown"
    assert result["release_authorized"] is False
    assert result["outstanding"] == [required["target_key"], "legacy:demo:current"]


def test_approved_task_without_acceptance_stays_outstanding(settings, tmp_path):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = approved_task(store, acceptance=[])
    saved = delivery(service, item["id"])
    required = saved["matrix"][0]
    assert required["implementation_ready"] is False
    assert required["issues"] == ["acceptance_missing"]
    assert required["target_key"] in saved["outstanding"]


def test_rejects_wrong_team_repo_and_allows_unlinked_required_target_as_incomplete(
    settings, tmp_path
):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = task(store)
    payload = {
        "title": "Bad target",
        "owner": "alice",
        "targets": [
            {
                "product": "legacy",
                "repository": "other",
                "task_id": item["id"],
                "disposition": "required",
            }
        ],
    }
    with pytest.raises(TheoremGateError) as error:
        service.change_save(users()["worker"], "alpha", payload)
    assert error.value.code == "repository_not_registered"
    payload["targets"][0]["repository"] = "demo"
    payload["targets"][0].pop("task_id")
    result = service.change_save(users()["worker"], "alpha", payload)
    assert result["matrix"][0]["implementation_ready"] is False
    assert result["matrix"][0]["target_key"] in result["outstanding"]


def test_change_save_uses_cas_and_rejects_agent_owner(settings, tmp_path):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = task(store)
    saved = delivery(service, item["id"])
    content = {"title": "Changed title", "owner": "alice", "targets": saved["targets"]}
    with pytest.raises(TheoremGateError) as error:
        service.change_save(users()["worker"], "alpha", content, saved["id"], 99)
    assert error.value.code == "stale_version"
    content["owner"] = "agent"
    with pytest.raises(TheoremGateError) as error:
        service.change_save(users()["agent"], "alpha", content, saved["id"], saved["version"])
    assert error.value.code == "human_owner_required"


def test_compatibility_proof_requires_verifier_and_is_invalidated_by_target_change(
    settings, tmp_path
):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = approved_task(store)
    saved = delivery(service, item["id"])
    target = saved["matrix"][0]
    with pytest.raises(TheoremGateError) as error:
        service.record_compatibility(
            users()["worker"],
            "alpha",
            saved["id"],
            saved["version"],
            target["target_key"],
            REVISION,
            REVISION,
            "https://example.test/evidence",
            "passed",
        )
    assert error.value.code == "verifier_role_required"
    proof = service.record_compatibility(
        users()["verifier"],
        "alpha",
        saved["id"],
        saved["version"],
        target["target_key"],
        REVISION,
        REVISION,
        "https://example.test/evidence",
        "passed",
    )
    assert proof["matrix"][0]["compatibility_ready"] is True
    targets = [dict(target) for target in saved["targets"]]
    targets[0]["supported_version"] = "next"
    updated = service.change_save(
        users()["worker"],
        "alpha",
        {"title": saved["title"], "owner": "alice", "targets": targets},
        saved["id"],
        proof["version"],
    )
    assert updated["matrix"][0]["compatibility_ready"] is False


def test_rejects_compatibility_evidence_url_with_userinfo(settings, tmp_path):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = approved_task(store)
    saved = delivery(service, item["id"])
    target = saved["matrix"][0]
    with pytest.raises(TheoremGateError) as error:
        service.record_compatibility(
            users()["verifier"],
            "alpha",
            saved["id"],
            saved["version"],
            target["target_key"],
            REVISION,
            REVISION,
            "https://bad@example.test/evidence",
            "passed",
        )
    assert error.value.code == "invalid_evidence_url"


def test_latest_applicable_compatibility_observation_wins_and_history_is_retained(
    settings, tmp_path
):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = approved_task(store)
    saved = delivery(service, item["id"])
    target = saved["matrix"][0]
    passed = service.record_compatibility(
        users()["verifier"],
        "alpha",
        saved["id"],
        saved["version"],
        target["target_key"],
        REVISION,
        REVISION,
        "https://example.test/pass",
        "passed",
    )
    failed = service.record_compatibility(
        users()["verifier"],
        "alpha",
        passed["id"],
        passed["version"],
        target["target_key"],
        REVISION,
        REVISION,
        "https://example.test/fail",
        "failed",
    )
    assert failed["matrix"][0]["compatibility_ready"] is False
    assert failed["matrix"][0]["compatibility_observation"]["result"] == "failed"
    restored = service.record_compatibility(
        users()["verifier"],
        "alpha",
        failed["id"],
        failed["version"],
        target["target_key"],
        REVISION,
        REVISION,
        "https://example.test/pass-again",
        "passed",
    )
    assert restored["matrix"][0]["compatibility_ready"] is True
    assert len(restored["proofs"]) == 3


@pytest.mark.parametrize(
    "field,value",
    [
        ("product", []),
        ("disposition", {}),
        ("consumption", []),
        ("supported_version", {}),
        ("release_reference", "https://bad:bad@example.test"),
    ],
)
def test_rejects_malformed_target_values_as_theoremgate_errors(settings, tmp_path, field, value):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    payload = {
        "title": "Malformed",
        "owner": "alice",
        "targets": [
            {
                "product": "current",
                "repository": "demo",
                "disposition": "required",
                field: value,
            }
        ],
    }
    with pytest.raises(TheoremGateError) as error:
        service.change_save(users()["worker"], "alpha", payload)
    assert error.value.status == 422


def test_rejects_wrong_generation_and_boolean_expected_version(settings, tmp_path):
    settings.repositories["demo"]["generation"] = "legacy"
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = task(store)
    with pytest.raises(TheoremGateError) as error:
        delivery(service, item["id"])
    assert error.value.code == "target_generation_mismatch"
    settings.repositories["demo"]["generation"] = "current"
    saved = service.change_save(
        users()["worker"],
        "alpha",
        {
            "title": "current only",
            "owner": "alice",
            "targets": [
                {
                    "product": "current",
                    "repository": "demo",
                    "task_id": item["id"],
                    "disposition": "required",
                }
            ],
        },
    )
    with pytest.raises(TheoremGateError) as error:
        service.change_save(
            users()["worker"],
            "alpha",
            {"title": saved["title"], "owner": "alice", "targets": saved["targets"]},
            saved["id"],
            True,
        )
    assert error.value.code == "invalid_expected_version"


def test_change_reads_and_history_are_team_scoped_and_restart_durable(settings, tmp_path):
    path = tmp_path / "delivery.db"
    store = Store(path)
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    saved = delivery(service, task(store)["id"])
    with pytest.raises(TheoremGateError) as error:
        service.change_get(users()["foreign"], "beta", saved["id"])
    assert error.value.status == 404
    with pytest.raises(TheoremGateError) as error:
        service.change_history(users()["foreign"], "beta", saved["id"])
    assert error.value.status == 404
    restarted = DeliveryService(
        TheoremGateService(settings, Store(path)), DeliveryStore(Store(path))
    )
    assert restarted.change_get(users()["worker"], "alpha", saved["id"])["id"] == saved["id"]


def test_registered_target_repository_must_match_its_task(settings, tmp_path):
    settings.repositories["other"] = {"required_checks": ["pytest"]}
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = task(store, repository="demo")
    with pytest.raises(TheoremGateError) as error:
        service.change_save(
            users()["worker"],
            "alpha",
            {
                "title": "Wrong repo",
                "owner": "alice",
                "targets": [
                    {
                        "product": "shared",
                        "repository": "other",
                        "task_id": item["id"],
                        "disposition": "required",
                    }
                ],
            },
        )
    assert error.value.code == "target_repository_mismatch"


@pytest.mark.parametrize("value", [[], {}, None])
def test_rejects_non_scalar_compatibility_result_and_revision(settings, tmp_path, value):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    saved = delivery(service, approved_task(store)["id"])
    key = saved["matrix"][0]["target_key"]
    with pytest.raises(TheoremGateError) as error:
        service.record_compatibility(
            users()["verifier"],
            "alpha",
            saved["id"],
            saved["version"],
            key,
            value,
            REVISION,
            "https://example.test/evidence",
            "passed",
        )
    assert error.value.status == 422


def test_rejects_non_scalar_result_after_valid_revisions(settings, tmp_path):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    saved = delivery(service, approved_task(store)["id"])
    with pytest.raises(TheoremGateError) as error:
        service.record_compatibility(
            users()["verifier"],
            "alpha",
            saved["id"],
            saved["version"],
            saved["matrix"][0]["target_key"],
            REVISION,
            REVISION,
            "https://example.test/evidence",
            [],
        )
    assert error.value.code == "invalid_compatibility_result"


def test_change_timestamps_are_preserved_and_advanced(settings, tmp_path):
    now = [10]
    store = Store(tmp_path / "delivery.db", clock=lambda: now[0])
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = approved_task(store)
    saved = delivery(service, item["id"])
    assert saved["created_at"] == saved["updated_at"] == 10
    now[0] = 11
    updated = service.change_save(
        users()["worker"],
        "alpha",
        {
            "title": "Updated delivery title",
            "owner": "alice",
            "targets": [
                {
                    "product": "current",
                    "repository": "demo",
                    "task_id": item["id"],
                    "disposition": "required",
                }
            ],
        },
        saved["id"],
        saved["version"],
    )
    assert updated["created_at"] == 10
    assert updated["updated_at"] == 11


@pytest.mark.parametrize(
    "url",
    [
        " https://example.test/evidence",
        "https://example.test/internal space",
        "https://example.test/a\x00b",
        "https://example.test/a\x7fb",
        "https://@example.test/evidence",
        "https://example.test\\path",
    ],
)
def test_rejects_malformed_compatibility_urls(settings, tmp_path, url):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    saved = delivery(service, approved_task(store)["id"])
    key = saved["matrix"][0]["target_key"]
    with pytest.raises(TheoremGateError) as error:
        service.record_compatibility(
            users()["verifier"],
            "alpha",
            saved["id"],
            saved["version"],
            key,
            REVISION,
            REVISION,
            url,
            "failed",
        )
    assert error.value.code == "invalid_evidence_url"


def test_priority_change_preserves_pair_proof(settings, tmp_path):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    item = approved_task(store)
    saved = delivery(service, item["id"])
    key = saved["matrix"][0]["target_key"]
    proof = service.record_compatibility(
        users()["verifier"],
        "alpha",
        saved["id"],
        saved["version"],
        key,
        REVISION,
        REVISION,
        "https://example.test/pair",
        "passed",
    )
    reprioritized = store.update_details(
        "alpha", item["id"], "alice", item["version"], priority="P0"
    )
    assert (
        service.change_get(users()["worker"], "alpha", proof["id"])["matrix"][0][
            "compatibility_ready"
        ]
        is True
    )
    assert reprioritized["priority"] == "P0"
    assert (
        service.change_get(users()["worker"], "alpha", proof["id"])["matrix"][0][
            "compatibility_ready"
        ]
        is True
    )


def test_real_same_sha_retry_invalidates_pair_proof(settings, tmp_path):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    ready = ready_task(store)
    saved = delivery(service, ready["id"])
    proof = service.record_compatibility(
        users()["verifier"],
        "alpha",
        saved["id"],
        saved["version"],
        saved["matrix"][0]["target_key"],
        REVISION,
        REVISION,
        "https://example.test/pair",
        "passed",
    )
    changed = store.review_task(
        "alpha", ready["id"], "reviewer", ready["version"], "changes_requested", "Retry"
    )
    retry = store.claim_task("alpha", ready["id"], "alice", changed["version"])
    store.submit_task(
        "alpha",
        ready["id"],
        "alice",
        retry["version"],
        retry["lease_token"],
        REVISION,
        "Same SHA retry",
    )
    assert (
        service.change_get(users()["worker"], "alpha", proof["id"])["matrix"][0][
            "compatibility_ready"
        ]
        is False
    )


def test_foreign_team_cannot_save_or_attest_alpha_change(settings, tmp_path):
    store = Store(tmp_path / "delivery.db")
    service = DeliveryService(TheoremGateService(settings, store), DeliveryStore(store))
    saved = delivery(service, approved_task(store)["id"])
    with pytest.raises(TheoremGateError) as error:
        service.change_save(
            users()["foreign"],
            "alpha",
            {"title": "No", "owner": "alice", "targets": saved["targets"]},
        )
    assert error.value.status == 403
    beta_verifier = {
        "actor": "verifier",
        "role": "verifier",
        "kind": "human",
        "teams": ["beta"],
    }
    with pytest.raises(TheoremGateError) as error:
        service.record_compatibility(
            beta_verifier,
            "beta",
            saved["id"],
            saved["version"],
            saved["matrix"][0]["target_key"],
            REVISION,
            REVISION,
            "https://example.test/evidence",
            "passed",
        )
    assert error.value.status == 404
