"""TheoremGate transport boundaries and a portable handover over real service methods."""

import pytest
from fastapi.testclient import TestClient
from test_service import create, headers, settings  # noqa: F401

from theoremgate.api import create_app


@pytest.fixture
def client(settings):  # noqa: F811
    with TestClient(create_app(settings)) as value:
        yield value


def test_http_handover_attempts_context_and_resume(client):
    task = create(client)
    path = f"/v1/teams/alpha/tasks/{task['id']}"
    receipt = client.post(path + "/contexts", headers=headers(), json={})
    assert receipt.status_code == 201, receipt.text
    exported = client.get(
        path + "/contexts/" + receipt.json()["id"] + "/markdown", headers=headers()
    )
    assert exported.status_code == 200
    assert "# Context:" in exported.text and "attachment" in exported.headers["content-disposition"]
    claim = client.post(path + "/claim", headers=headers(), json={"expected_version": 1}).json()
    response = client.post(
        path + "/handovers",
        headers=headers(),
        json={
            "expected_version": claim["version"],
            "lease_token": claim["lease_token"],
            "release_claim": True,
            "content": {
                "revision": "a" * 40,
                "recovery_url": "https://example.test/repository/commit/" + "a" * 40,
                "completed": ["Prepared tests"],
                "remaining": ["Implement change"],
                "next_action": "Implement the failing test",
                "context_id": receipt.json()["id"],
            },
        },
    )
    assert response.status_code == 201, response.text
    assert (
        client.get(path + "/attempts", headers=headers()).json()["items"][0]["outcome"]
        == "released"
    )
    assert len(client.get(path + "/handovers", headers=headers()).json()["items"]) == 1
    resumed = client.post(
        path + "/resume", headers=headers("alex"), json={"observed_revision": "a" * 40}
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["assessment_only"] is True
    assert "lease_token" not in str(client.get(path + "/contexts", headers=headers()).json())


@pytest.mark.parametrize(
    "suffix", ["/attempts", "/handovers", "/context", "/contexts", "/work-item"]
)
def test_theoremgate_reads_require_identity_and_team(client, suffix):
    task = create(client)
    path = f"/v1/teams/alpha/tasks/{task['id']}{suffix}"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=headers("bob")).status_code == 403


def test_theoremgate_writes_fail_closed(client):
    task = create(client)
    path = f"/v1/teams/alpha/tasks/{task['id']}"
    assert client.post(path + "/contexts", headers=headers("reader"), json={}).status_code == 403
    assert (
        client.post(path + "/contexts", headers=headers(), json={"role": "admin"}).status_code
        == 422
    )
    assert (
        client.post(
            path + "/resume", headers=headers(), json={"observed_revision": True}
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/teams/alpha/changes",
            headers=headers(),
            json={
                "content": {
                    "title": "x",
                    "owner": "alice",
                    "targets": [],
                    "release_authorized": True,
                }
            },
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/teams/alpha/changes/missing/compatibility",
            headers=headers(),
            json={
                "expected_version": 1,
                "target_key_value": "x",
                "consumer_revision": "a" * 40,
                "provider_revision": "b" * 40,
                "evidence_url": "https://example.test/run/1",
                "result": "passed",
            },
        ).status_code
        == 403
    )
