import httpx
import pytest

from theoremgate.client import TheoremGateClient, TheoremGateClientError


class MockTransport(httpx.MockTransport):
    pass


def client(handler):
    return TheoremGateClient(
        "https://theoremgate.test", "secret", transport=httpx.MockTransport(handler)
    )


def test_client_sends_bearer_and_maps_task_routes():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        assert request.url.path == "/v1/teams/alpha/tasks"
        return httpx.Response(200, json={"tasks": []})

    assert client(handler).list_tasks("alpha") == {"tasks": []}
    assert seen["auth"] == "Bearer secret"


def test_client_maps_http_error_to_helpful_stable_error():
    def handler(request):
        return httpx.Response(409, json={"error": {"code": "STALE_VERSION", "message": "retry"}})

    with pytest.raises(TheoremGateClientError) as raised:
        client(handler).get_task("alpha", "task-1")
    assert raised.value.status == 409
    assert raised.value.code == "STALE_VERSION"
    assert "retry" in str(raised.value)


def test_client_create_uses_idempotency_and_claim_submit_evidence_routes():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, request.headers.get("idempotency-key")))
        return httpx.Response(200, json={"ok": True})

    c = client(handler)
    c.create_task("alpha", "Title", "demo", "a" * 40, ["x"], "req-1")
    c.claim_task("alpha", "task-1", 1, 60)
    c.heartbeat("alpha", "task-1", 2, "lease", 60)
    c.submit("alpha", "task-1", 3, "lease", "b" * 40, "summary")
    assert [call[1] for call in calls] == [
        "/v1/teams/alpha/tasks",
        "/v1/teams/alpha/tasks/task-1/claim",
        "/v1/teams/alpha/tasks/task-1/heartbeat",
        "/v1/teams/alpha/tasks/task-1/submit",
    ]
    assert calls[0][2] == "req-1"
