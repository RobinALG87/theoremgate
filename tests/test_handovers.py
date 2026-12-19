"""Structured handovers are append-only and lease fenced."""

import pytest

from theoremgate.store import Store, TheoremGateError

SHA = "a" * 40
REVISION = "b" * 40


def claimed(store):
    task = store.create_task(
        "alpha", "Leave a handover", "demo", SHA, "owner", required_checks=["pytest"]
    )
    return store.claim_task("alpha", task["id"], "alice", task["version"])


def handover(**overrides):
    return {
        "revision": REVISION,
        "recovery_url": "https://example.test/org/repo/pull/7",
        "completed": ["Added coverage."],
        "remaining": ["Run independent verification."],
        "blockers": [],
        "decisions": ["Keep the SQLite transaction boundary."],
        "next_action": "Claim the task and run the required checks.",
        **overrides,
    }


def test_handover_is_bound_to_attempt_and_can_atomically_release_claim(tmp_path):
    store = Store(tmp_path / "handover.db")
    claim = claimed(store)
    saved = store.save_handover(
        "alpha",
        claim["id"],
        "alice",
        claim["version"],
        claim["lease_token"],
        handover(environment_digest="d" * 64),
        release_claim=True,
    )

    assert saved["attempt_no"] == 1
    assert saved["task_version_before"] == claim["version"]
    assert saved["task_version_after"] == claim["version"] + 1
    assert store.get_task("alpha", claim["id"])["state"] == "open"
    assert store.list_handovers("alpha", claim["id"])["items"] == [saved]
    assert store.list_attempts("alpha", claim["id"])["items"][0]["outcome"] == "released"


def test_handover_keeps_claim_usable_and_history_survives_restart(tmp_path):
    path = tmp_path / "handover.db"
    store = Store(path)
    claim = claimed(store)
    first = store.save_handover(
        "alpha",
        claim["id"],
        "alice",
        claim["version"],
        claim["lease_token"],
        handover(),
    )
    renewed = store.heartbeat_task(
        "alpha", claim["id"], "alice", first["task_version_after"], claim["lease_token"]
    )
    second = store.save_handover(
        "alpha",
        claim["id"],
        "alice",
        renewed["version"],
        claim["lease_token"],
        handover(completed=[]),
    )

    restarted = Store(path)
    items = restarted.list_handovers("alpha", claim["id"])["items"]
    assert [item["id"] for item in items] == [first["id"], second["id"]]
    assert restarted.get_task("alpha", claim["id"])["state"] == "claimed"


def test_handover_rejects_stale_or_expired_leases_and_foreign_team(tmp_path):
    now = [100.0]
    store = Store(tmp_path / "handover.db", clock=lambda: now[0])
    claim = claimed(store)
    with pytest.raises(TheoremGateError) as stale:
        store.save_handover("alpha", claim["id"], "alice", 1, claim["lease_token"], handover())
    assert stale.value.code == "stale_version"
    now[0] += 901
    with pytest.raises(TheoremGateError) as expired:
        store.save_handover(
            "alpha",
            claim["id"],
            "alice",
            claim["version"],
            claim["lease_token"],
            handover(),
        )
    assert expired.value.code == "invalid_or_expired_lease"
    with pytest.raises(TheoremGateError) as foreign:
        store.list_handovers("beta", claim["id"])
    assert foreign.value.status == 404


@pytest.mark.parametrize(
    "content",
    [
        handover(recovery_url="http://example.test/branch"),
        handover(recovery_url="https://user@example.test/branch"),
        handover(recovery_url="https://example.test:bad/branch"),
        handover(recovery_url="https://example.test/branch#fragment"),
        handover(recovery_url="https://example.test/branch path"),
        handover(recovery_url="https://example.test\\branch"),
        handover(remaining=["   "]),
        handover(next_action=" "),
        handover(environment_digest="D" * 64),
        {**handover(), "unknown": "rejected"},
    ],
)
def test_handover_content_fails_closed(tmp_path, content):
    store = Store(tmp_path / "handover.db")
    claim = claimed(store)
    with pytest.raises(TheoremGateError) as error:
        store.save_handover(
            "alpha",
            claim["id"],
            "alice",
            claim["version"],
            claim["lease_token"],
            content,
        )
    assert error.value.code == "invalid_handover"


def test_handover_rejects_missing_context_receipt_and_invalid_store_arguments(tmp_path):
    store = Store(tmp_path / "handover.db")
    claim = claimed(store)
    with pytest.raises(TheoremGateError) as context:
        store.save_handover(
            "alpha",
            claim["id"],
            "alice",
            claim["version"],
            claim["lease_token"],
            handover(context_id="missing-receipt"),
        )
    assert context.value.code == "context_not_found"
    with pytest.raises(TheoremGateError) as invalid:
        store.save_handover("alpha", claim["id"], "alice", True, None, handover())
    assert invalid.value.code == "invalid_handover"
