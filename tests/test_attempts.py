"""Durable attempt records retain each claim-to-outcome cycle."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from theoremgate.store import Store, TheoremGateError

SHA = "a" * 40
REVISION_ONE = "b" * 40
REVISION_TWO = "c" * 40


def task(store):
    return store.create_task(
        "alpha", "Keep retry history", "demo", SHA, "owner", required_checks=["pytest"]
    )


def evidence(store, item, revision):
    return store.record_evidence(
        "alpha",
        item["id"],
        "verifier",
        item["version"],
        revision,
        [
            {
                "id": "pytest",
                "status": "passed",
                "exit_code": 0,
                "tests": 2,
                "failures": 0,
                "errors": 0,
                "skipped": 0,
            }
        ],
    )


def test_attempts_retain_changed_request_and_later_approval(tmp_path):
    store = Store(tmp_path / "attempts.db")
    first = store.claim_task("alpha", task(store)["id"], "alice", 1)
    submitted = store.submit_task(
        "alpha",
        first["id"],
        "alice",
        first["version"],
        first["lease_token"],
        REVISION_ONE,
        "First",
    )
    verified = evidence(store, submitted, REVISION_ONE)
    rejected = store.review_task(
        "alpha",
        first["id"],
        "reviewer",
        verified["version"],
        "changes_requested",
        "Add a boundary test",
    )
    second = store.claim_task("alpha", first["id"], "alex", rejected["version"])
    submitted_again = store.submit_task(
        "alpha",
        first["id"],
        "alex",
        second["version"],
        second["lease_token"],
        REVISION_TWO,
        "Second",
    )
    approved = store.review_task(
        "alpha",
        first["id"],
        "reviewer",
        evidence(store, submitted_again, REVISION_TWO)["version"],
        "approved",
        "Looks good",
    )

    attempts = store.list_attempts("alpha", first["id"])["items"]
    assert [(a["attempt_no"], a["outcome"], a["revision"]) for a in attempts] == [
        (1, "changes_requested", REVISION_ONE),
        (2, "approved", REVISION_TWO),
    ]
    assert attempts[0]["review"]["decision"] == "changes_requested"
    assert attempts[1]["review"]["decision"] == "approved"
    assert approved["review"]["revision"] == REVISION_TWO
    assert "lease_token" not in str(attempts) and "lease_hash" not in str(attempts)


def test_expired_claim_is_recorded_before_replacement_and_survives_restart(tmp_path):
    now = [100.0]
    path = tmp_path / "attempts.db"
    store = Store(path, clock=lambda: now[0])
    first = store.claim_task("alpha", task(store)["id"], "alice", 1, 30)
    now[0] += 31
    restarted = Store(path, clock=lambda: now[0])
    second = restarted.claim_task("alpha", first["id"], "alex", first["version"], 30)

    attempts = restarted.list_attempts("alpha", first["id"])["items"]
    assert [(a["attempt_no"], a["outcome"]) for a in attempts] == [
        (1, "expired"),
        (2, "claimed"),
    ]
    with pytest.raises(TheoremGateError):
        restarted.submit_task(
            "alpha",
            first["id"],
            "alice",
            second["version"],
            first["lease_token"],
            REVISION_ONE,
            "Late",
        )


def test_failed_verification_remains_on_attempt_after_retry_claim(tmp_path):
    store = Store(tmp_path / "attempts.db")
    first = store.claim_task("alpha", task(store)["id"], "alice", 1)
    submitted = store.submit_task(
        "alpha",
        first["id"],
        "alice",
        first["version"],
        first["lease_token"],
        REVISION_ONE,
        "First",
    )
    blocked = store.record_evidence(
        "alpha",
        first["id"],
        "verifier",
        submitted["version"],
        REVISION_ONE,
        [{"id": "pytest", "status": "failed", "exit_code": 1, "tests": 2}],
    )
    store.claim_task("alpha", first["id"], "alex", blocked["version"])

    attempts = store.list_attempts("alpha", first["id"])["items"]
    assert attempts[0]["outcome"] == "verification_failed"
    assert attempts[0]["evidence"][0]["accepted"] is False
    assert attempts[0]["verifier"] == "verifier"
    assert attempts[1]["outcome"] == "claimed"
    current = store.get_task("alpha", first["id"])
    assert current["evidence"] == [] and current["review"] is None


def test_attempt_creation_is_atomic_with_claim_race(tmp_path):
    store = Store(tmp_path / "attempts.db")
    item = task(store)

    def claim(actor):
        try:
            return store.claim_task("alpha", item["id"], actor, 1)
        except TheoremGateError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(claim, ["alice", "alex", "alice", "alex"]))
    assert sum(isinstance(result, dict) for result in results) == 1
    assert len(store.list_attempts("alpha", item["id"])["items"]) == 1


def test_attempt_reads_are_team_scoped_and_legacy_tasks_have_no_fabricated_history(
    tmp_path,
):
    store = Store(tmp_path / "attempts.db")
    item = task(store)
    assert store.list_attempts("alpha", item["id"]) == {"items": []}
    with pytest.raises(TheoremGateError) as error:
        store.list_attempts("beta", item["id"])
    assert error.value.status == 404


def test_legacy_expired_claim_has_no_attempt_until_its_replacement(tmp_path):
    path = tmp_path / "legacy.db"
    task_id = "task-legacy"
    legacy = {
        "id": task_id,
        "team": "alpha",
        "title": "Pre-attempt task",
        "repository": "demo",
        "base_revision": SHA,
        "tags": [],
        "required_checks": ["pytest"],
        "test_checks": ["pytest"],
        "version": 1,
        "state": "claimed",
        "claimed_by": "former-worker",
        "claimed_by_kind": "human",
        "lease_expires_at": 10,
        "revision": "b" * 40,
        "summary": "Historical submission is not fabricated into an attempt.",
        "evidence": [],
        "review": None,
        "archived": False,
        "release_authorized": False,
    }
    with sqlite3.connect(path) as connection:
        connection.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, team TEXT NOT NULL, body TEXT NOT NULL, "
            "version INTEGER NOT NULL, lease_hash TEXT, UNIQUE(team,id))"
        )
        connection.execute(
            "INSERT INTO tasks VALUES(?,?,?,?,?)",
            (task_id, "alpha", json.dumps(legacy), 1, "historical-lease-hash"),
        )

    store = Store(path, clock=lambda: 100.0)
    assert store.list_attempts("alpha", task_id) == {"items": []}
    replacement = store.claim_task("alpha", task_id, "alex", 1)
    attempts = store.list_attempts("alpha", task_id)["items"]
    assert [(attempt["attempt_no"], attempt["revision"]) for attempt in attempts] == [(1, None)]
    assert replacement["current_attempt_no"] == 1
