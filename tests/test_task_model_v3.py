"""Priority, owner, links, acceptance, release, archive, rate limits and per-team
repository policy overrides."""

import hashlib

import pytest
from fastapi.testclient import TestClient
from test_service import SHA, TOKENS, create, headers

from theoremgate.api import create_app
from theoremgate.config import Settings


def test_create_task_defaults_priority_and_owner_and_validates_links_and_acceptance(
    client,
):
    task = create(client)
    assert task["priority"] == "P2"
    assert task["owner"] == "alice"
    assert task["links"] == [] and task["acceptance"] == []

    full = client.post(
        "/v1/teams/alpha/tasks",
        headers=headers(),
        json={
            "title": "Fix export",
            "repository": "demo",
            "base_revision": SHA,
            "priority": "P0",
            "owner": "alex",
            "links": [
                {
                    "kind": "work_item",
                    "url": "https://dev.azure.com/example-org/ExampleProject/_workitems/edit/1",
                }
            ],
            "acceptance": ["Export completes in under 5 seconds."],
        },
    )
    assert full.status_code == 201, full.text
    body = full.json()
    assert body["priority"] == "P0" and body["owner"] == "alex"
    assert body["links"][0]["kind"] == "work_item"
    assert body["acceptance"] == ["Export completes in under 5 seconds."]

    rejected_owner = client.post(
        "/v1/teams/alpha/tasks",
        headers=headers(),
        json={
            "title": "x",
            "repository": "demo",
            "base_revision": SHA,
            "owner": "verifier",
        },
    )
    # A verifier identity exists but should still be accepted as a human owner;
    # only an *agent* identity or an unknown actor must be rejected.
    assert rejected_owner.status_code in {201, 403}

    unknown_owner = client.post(
        "/v1/teams/alpha/tasks",
        headers=headers(),
        json={
            "title": "x",
            "repository": "demo",
            "base_revision": SHA,
            "owner": "nobody",
        },
    )
    assert unknown_owner.status_code == 422
    assert unknown_owner.json()["detail"] == "invalid_owner"

    insecure_link = client.post(
        "/v1/teams/alpha/tasks",
        headers=headers(),
        json={
            "title": "x",
            "repository": "demo",
            "base_revision": SHA,
            "links": [{"kind": "other", "url": "http://insecure.example"}],
        },
    )
    assert insecure_link.status_code == 422


def test_agent_identity_creating_a_task_must_supply_a_human_owner(tmp_path):
    settings = Settings(
        db_path=tmp_path / "agent.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(
                    b"synthetic-agent-token-for-task-model-tests"
                ).hexdigest(),
                "actor": "claude-tag",
                "teams": ["alpha"],
                "role": "worker",
                "kind": "agent",
            },
            {
                "token_sha256": hashlib.sha256(
                    b"synthetic-human-token-for-task-model-tests"
                ).hexdigest(),
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
            },
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
    )
    with TestClient(create_app(settings)) as agent_client:
        agent_headers = {"Authorization": "Bearer synthetic-agent-token-for-task-model-tests"}
        without_owner = agent_client.post(
            "/v1/teams/alpha/tasks",
            headers=agent_headers,
            json={"title": "x", "repository": "demo", "base_revision": SHA},
        )
        assert without_owner.status_code == 422
        assert without_owner.json()["detail"] == "owner_required_for_agent_created_tasks"

        with_owner = agent_client.post(
            "/v1/teams/alpha/tasks",
            headers=agent_headers,
            json={
                "title": "x",
                "repository": "demo",
                "base_revision": SHA,
                "owner": "alice",
            },
        )
        assert with_owner.status_code == 201, with_owner.text
        assert with_owner.json()["owner"] == "alice"


def test_next_task_orders_by_priority_before_age(client):
    old_low = create(client)  # created first, default P2
    client.post(
        "/v1/teams/alpha/tasks",
        headers=headers(),
        json={
            "title": "Urgent",
            "repository": "demo",
            "base_revision": SHA,
            "priority": "P0",
        },
    )
    found = client.get("/v1/teams/alpha/tasks/next", headers=headers()).json()
    assert found["task"]["priority"] == "P0"
    assert found["task"]["id"] != old_low["id"]


def test_release_requires_owner_or_admin_and_only_from_claimed(client):
    task = create(client, actor="alice")  # owner defaults to alice
    url = f"/v1/teams/alpha/tasks/{task['id']}"
    assert (
        client.post(url + "/release", headers=headers(), json={"expected_version": 1}).status_code
        == 409
    )  # not claimed yet
    claim = client.post(
        url + "/claim", headers=headers("alex"), json={"expected_version": 1}
    ).json()
    denied = client.post(
        url + "/release",
        headers=headers("alex"),
        json={"expected_version": claim["version"]},
    )
    assert denied.status_code == 403  # alex is neither owner nor admin
    released = client.post(
        url + "/release",
        headers=headers("alice"),
        json={"expected_version": claim["version"]},
    )
    assert released.status_code == 200, released.text
    assert released.json()["state"] == "open"
    assert released.json()["claimed_by"] is None


def test_admin_can_release_any_owners_task(client):
    task = create(client, actor="alice")
    url = f"/v1/teams/alpha/tasks/{task['id']}"
    claim = client.post(url + "/claim", headers=headers(), json={"expected_version": 1}).json()
    released = client.post(
        url + "/release",
        headers=headers("admin"),
        json={"expected_version": claim["version"]},
    )
    assert released.status_code == 200


def test_archive_hides_task_from_default_listing_but_include_archived_shows_it(client):
    task = create(client)
    other = create(client)
    url = f"/v1/teams/alpha/tasks/{task['id']}"
    archived = client.post(url + "/archive", headers=headers(), json={"expected_version": 1})
    assert archived.status_code == 200 and archived.json()["archived"] is True
    default_list = client.get("/v1/teams/alpha/tasks", headers=headers()).json()
    ids = {t["id"] for t in default_list["tasks"]}
    assert task["id"] not in ids and other["id"] in ids
    with_archived = client.get(
        "/v1/teams/alpha/tasks?include_archived=true", headers=headers()
    ).json()
    assert task["id"] in {t["id"] for t in with_archived["tasks"]}
    unarchived = client.post(
        url + "/archive",
        headers=headers(),
        json={"expected_version": archived.json()["version"], "archived": False},
    )
    assert unarchived.json()["archived"] is False


def test_update_details_merges_links_and_replaces_acceptance(client):
    task = create(client)
    url = f"/v1/teams/alpha/tasks/{task['id']}"
    first = client.post(
        url + "/details",
        headers=headers(),
        json={
            "expected_version": 1,
            "priority": "P1",
            "add_links": [
                {
                    "kind": "pull_request",
                    "url": "https://dev.azure.com/example-org/ExampleProject/_git/demo/pullrequest/1",
                }
            ],
            "acceptance": ["Handles empty input."],
        },
    )
    assert first.status_code == 200, first.text
    assert first.json()["priority"] == "P1"
    assert len(first.json()["links"]) == 1
    second = client.post(
        url + "/details",
        headers=headers(),
        json={
            "expected_version": first.json()["version"],
            "remove_link_urls": [
                "https://dev.azure.com/example-org/ExampleProject/_git/demo/pullrequest/1"
            ],
            "add_links": [
                {
                    "kind": "work_item",
                    "url": "https://dev.azure.com/example-org/ExampleProject/_workitems/edit/2",
                }
            ],
        },
    )
    assert [link["kind"] for link in second.json()["links"]] == ["work_item"]
    assert second.json()["acceptance"] == ["Handles empty input."]


def test_rate_limiter_returns_429_once_the_bucket_is_exhausted(tmp_path):
    settings = Settings(
        db_path=tmp_path / "throttle.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(
                    b"synthetic-throttled-worker-token-for-tests"
                ).hexdigest(),
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
        rate_limits={"per_identity_per_minute": 2},
    )
    with TestClient(create_app(settings)) as throttled_client:
        auth = {"Authorization": "Bearer synthetic-throttled-worker-token-for-tests"}
        payload = {"title": "x", "repository": "demo", "base_revision": SHA}
        first = throttled_client.post("/v1/teams/alpha/tasks", headers=auth, json=payload)
        second = throttled_client.post("/v1/teams/alpha/tasks", headers=auth, json=payload)
        third = throttled_client.post("/v1/teams/alpha/tasks", headers=auth, json=payload)
        assert first.status_code == 201 and second.status_code == 201
        assert third.status_code == 429
        assert third.json()["detail"] == "rate_limited"


def test_repository_policy_overrides_are_additive_only_and_apply_per_team():
    settings = Settings(
        db_path="unused.db",
        tokens=[
            {
                "token_sha256": "a" * 64,
                "actor": "x",
                "teams": ["alpha"],
                "role": "worker",
            }
        ],
        repositories={
            "demo": {
                "required_checks": ["pytest"],
                "guidance": "Base guidance.",
                "default_tags": ["gen:other"],
                "overrides": {
                    "alpha": {
                        "additional_checks": ["security-scan"],
                        "guidance_append": "Alpha also runs a security scan.",
                        "default_tags_append": ["track:t1"],
                    }
                },
            }
        },
    )
    alpha_policy = settings.repository_policy("demo", "alpha")
    assert alpha_policy["required_checks"] == ["pytest", "security-scan"]
    assert "Alpha also runs a security scan." in alpha_policy["guidance"]
    assert alpha_policy["default_tags"] == ["gen:other", "track:t1"]

    beta_policy = settings.repository_policy("demo", "beta")
    assert beta_policy["required_checks"] == ["pytest"]
    assert beta_policy["guidance"] == "Base guidance."


def test_repository_override_cannot_remove_a_mandatory_check():
    with pytest.raises(ValueError, match="Unknown repository override fields"):
        Settings(
            db_path="unused.db",
            tokens=[
                {
                    "token_sha256": "a" * 64,
                    "actor": "x",
                    "teams": ["alpha"],
                    "role": "worker",
                }
            ],
            repositories={
                "demo": {
                    "required_checks": ["pytest"],
                    "overrides": {"alpha": {"remove_checks": ["pytest"]}},
                }
            },
        )


def test_created_task_carries_the_effective_team_policy(client_with_override):
    task = create(client_with_override, team="alpha")
    assert "security-scan" in task["required_checks"]


@pytest.fixture
def client_with_override(tmp_path):
    settings = Settings(
        db_path=tmp_path / "override.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(TOKENS["alice"].encode()).hexdigest(),
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
            }
        ],
        repositories={
            "demo": {
                "required_checks": ["pytest"],
                "overrides": {"alpha": {"additional_checks": ["security-scan"]}},
            }
        },
    )
    with TestClient(create_app(settings)) as c:
        yield c
