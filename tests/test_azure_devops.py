"""Azure DevOps PR status posting and the inbound service hook receiver."""

import base64
import hashlib

from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_service import SHA

from theoremgate.api import create_app
from theoremgate.azure_devops import (
    AdoClient,
    basic_auth_header,
    build_router,
    parse_pull_request_url,
)
from theoremgate.config import Settings

PR_URL = "https://dev.azure.com/example-org/ExampleProject/_git/Example.Architecture/pullrequest/42"


def test_parse_pull_request_url_extracts_repository_and_id():
    assert parse_pull_request_url(PR_URL) == ("Example.Architecture", "42")
    assert parse_pull_request_url("https://example.com/not-a-pr") is None


def test_basic_auth_header_encodes_pat_as_password_with_empty_username():
    header = basic_auth_header("secret-pat")
    assert header.startswith("Basic ")
    decoded = base64.b64decode(header[len("Basic ") :]).decode()
    assert decoded == ":secret-pat"


def test_ado_client_posts_state_for_each_pull_request_link_and_ignores_others():
    calls = []
    client = AdoClient(
        {
            "organization_url": "https://dev.azure.com/example-org",
            "project": "ExampleProject",
            "pat": "secret-pat",
            "status_context": "ai-verify-theoremgate",
        },
        poster=lambda url, body, pat: calls.append((url, body, pat)),
    )
    task = {
        "title": "Fix export",
        "state": "ready_for_review",
        "links": [
            {"kind": "pull_request", "url": PR_URL},
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example-org/x/_workitems/edit/1",
            },
        ],
    }
    client.emit(task)
    client.close()
    assert len(calls) == 1
    url, body, pat = calls[0]
    assert url == (
        "https://dev.azure.com/example-org/ExampleProject/_apis/git/repositories/"
        "Example.Architecture/pullRequests/42/statuses?api-version=7.1"
    )
    assert body["state"] == "succeeded"
    assert body["context"] == {"name": "ai-verify-theoremgate", "genre": "theoremgate"}
    assert pat == "secret-pat"


def test_ado_client_maps_blocked_to_failed_and_ignores_unmapped_states():
    sent = []
    client = AdoClient(
        {
            "organization_url": "https://dev.azure.com/example-org",
            "project": "ExampleProject",
            "pat": "t",
        },
        poster=lambda url, body, pat: sent.append(body["state"]),
    )
    client.emit(
        {
            "title": "t",
            "state": "blocked",
            "links": [{"kind": "pull_request", "url": PR_URL}],
        }
    )
    client.emit(
        {
            "title": "t",
            "state": "claimed",
            "links": [{"kind": "pull_request", "url": PR_URL}],
        }
    )
    client.close()  # drains in-flight deliveries: a happens-before edge for the assert
    assert sent == ["failed"]


def test_ado_client_is_a_no_op_without_configuration():
    client = AdoClient(
        None, poster=lambda *a: (_ for _ in ()).throw(AssertionError("should not post"))
    )
    client.emit(
        {
            "state": "ready_for_review",
            "links": [{"kind": "pull_request", "url": PR_URL}],
        }
    )
    client.acknowledge("Example.Architecture", "42")


class FakeService:
    def __init__(self, matches):
        self._matches = matches

    def find_tasks_by_pull_request(self, repository, pull_request_id):
        return self._matches


def hook_client(secret="hook-secret", matches=None, poster=None):
    app = FastAPI()
    ado_client = AdoClient(
        {
            "organization_url": "https://dev.azure.com/example-org",
            "project": "ExampleProject",
            "pat": "t",
        },
        poster=poster or (lambda *a: None),
    )
    app.include_router(
        build_router(FakeService(matches or []), {"service_hook_secret": secret}, ado_client)
    )
    return TestClient(app), ado_client


def test_webhook_rejects_missing_or_wrong_secret():
    client, _ = hook_client()
    payload = {"eventType": "git.pullrequest.updated", "resource": {}}
    assert client.post("/connectors/azure-devops/hooks", json=payload).status_code == 401
    assert (
        client.post(
            "/connectors/azure-devops/hooks",
            json=payload,
            headers={"x-theoremgate-secret": "wrong"},
        ).status_code
        == 401
    )


def test_webhook_ignores_unrelated_events_and_malformed_payloads():
    client, _ = hook_client()
    auth = {"x-theoremgate-secret": "hook-secret"}
    ignored = client.post(
        "/connectors/azure-devops/hooks",
        json={"eventType": "git.push", "resource": {}},
        headers=auth,
    )
    assert ignored.status_code == 200 and ignored.json()["status"] == "ignored"
    malformed = client.post("/connectors/azure-devops/hooks", content=b"not json", headers=auth)
    assert malformed.status_code == 400


def test_webhook_acknowledges_a_matching_pull_request_and_reports_matched_tasks():
    posted = []
    matched_task = {"id": "task-xyz"}
    client, _ado_client = hook_client(
        matches=[matched_task], poster=lambda url, body, pat: posted.append((url, body))
    )
    response = client.post(
        "/connectors/azure-devops/hooks",
        json={
            "eventType": "git.pullrequest.created",
            "resource": {
                "repository": {
                    "id": "guid",
                    "name": "Example.Architecture",
                    "project": {"name": "ExampleProject"},
                },
                "pullRequestId": 42,
                "status": "active",
            },
        },
        headers={"x-theoremgate-secret": "hook-secret"},
    )
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "matched_tasks": ["task-xyz"]}
    _ado_client.close()
    assert len(posted) == 1
    assert posted[0][1]["state"] == "pending"


def test_integration_settings_reject_bad_azure_devops_integration_block(tmp_path):
    import pytest

    base = dict(
        db_path=tmp_path / "x.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(b"t").hexdigest(),
                "actor": "a",
                "teams": ["alpha"],
                "role": "worker",
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
    )
    with pytest.raises(ValueError, match="HTTPS"):
        Settings(
            **base,
            integrations={
                "azure_devops": {
                    "organization_url": "http://dev.azure.com/x",
                    "project": "P",
                    "pat": "t",
                }
            },
        )
    with pytest.raises(ValueError, match="project and a PAT"):
        Settings(
            **base,
            integrations={
                "azure_devops": {
                    "organization_url": "https://dev.azure.com/x",
                    "project": "P",
                }
            },
        )


def test_evidence_and_review_emit_ado_status_end_to_end(tmp_path):
    posted = []
    settings = Settings(
        db_path=tmp_path / "e2e.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(b"synthetic-ado-worker-token-for-tests").hexdigest(),
                "actor": "alice",
                "teams": ["alpha"],
                "role": "worker",
            },
            {
                "token_sha256": hashlib.sha256(
                    b"synthetic-ado-verifier-token-for-tests"
                ).hexdigest(),
                "actor": "verifier",
                "teams": ["alpha"],
                "role": "verifier",
            },
        ],
        repositories={"demo": {"required_checks": ["pytest"], "test_checks": ["pytest"]}},
        integrations={
            "azure_devops": {
                "organization_url": "https://dev.azure.com/example-org",
                "project": "ExampleProject",
                "pat": "secret-pat",
            }
        },
    )
    import threading

    done = threading.Event()

    def _record_post(url, body, pat):
        posted.append(body["state"])
        if body["state"] == "succeeded":
            done.set()

    with TestClient(create_app(settings)) as app_client:
        app_client.app.state.ado._post = _record_post
        task = app_client.post(
            "/v1/teams/alpha/tasks",
            headers={"Authorization": "Bearer synthetic-ado-worker-token-for-tests"},
            json={
                "title": "x",
                "repository": "demo",
                "base_revision": SHA,
                "links": [{"kind": "pull_request", "url": PR_URL}],
            },
        ).json()
        url = f"/v1/teams/alpha/tasks/{task['id']}"
        claim = app_client.post(
            url + "/claim",
            headers={"Authorization": "Bearer synthetic-ado-worker-token-for-tests"},
            json={"expected_version": 1},
        ).json()
        app_client.post(
            url + "/submit",
            headers={"Authorization": "Bearer synthetic-ado-worker-token-for-tests"},
            json={
                "expected_version": claim["version"],
                "lease_token": claim["lease_token"],
                "revision": "b" * 40,
                "summary": "s",
            },
        )
        app_client.post(
            url + "/evidence",
            headers={"Authorization": "Bearer synthetic-ado-verifier-token-for-tests"},
            json={
                "expected_version": claim["version"] + 1,
                "revision": "b" * 40,
                "checks": [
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
            },
        )
        assert done.wait(timeout=2.0)
    assert "succeeded" in posted
