"""Malformed-input and unexpected-failure handling for routers and connectors."""

import logging
import time

import httpx
import pytest
from test_ado_context import response as ado_response
from test_ado_context import settings as ado_settings
from test_ado_context import task as ado_task
from test_azure_devops import hook_client
from test_service import headers

from theoremgate.ado_context import AdoContextService
from theoremgate.azure_devops import AdoClient
from theoremgate.mcp_tools import dispatch
from theoremgate.notify import Notifier
from theoremgate.service import TheoremGateService
from theoremgate.store import Store

SECRET_DETAIL = "synthetic-internal-detail-must-not-leak"
WEBHOOK = "https://hooks.example.invalid/services/synthetic-webhook-path"


def rpc(client, body, actor="alice"):
    return client.post("/mcp", json=body, headers=headers(actor))


# --- remote MCP router -----------------------------------------------------------------


@pytest.mark.parametrize("params", [[1, 2], "text", 7, True])
@pytest.mark.parametrize("method", ["initialize", "tools/call", "ping"])
def test_non_object_params_are_invalid_params(client, method, params):
    reply = rpc(client, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert reply.status_code == 200
    assert reply.json() == {
        "jsonrpc": "2.0",
        "id": 1,
        "error": {"code": -32602, "message": "Invalid params"},
    }


@pytest.mark.parametrize("name", [None, 123, ["theoremgate_next"], {"x": 1}, ""])
def test_tools_call_requires_a_string_tool_name(client, name):
    params = {"arguments": {}} if name is None else {"name": name, "arguments": {}}
    reply = rpc(client, {"jsonrpc": "2.0", "id": "a", "method": "tools/call", "params": params})
    assert reply.json()["error"] == {"code": -32602, "message": "Invalid params"}


@pytest.mark.parametrize("request_id", [{"x": 1}, [1], True])
def test_request_id_must_be_a_string_number_or_null(client, request_id):
    reply = rpc(client, {"jsonrpc": "2.0", "id": request_id, "method": "ping"})
    assert reply.status_code == 400
    assert reply.json()["error"]["code"] == -32600
    assert reply.json()["id"] is None


def test_valid_requests_keep_documented_behavior(client):
    assert rpc(client, {"jsonrpc": "2.0", "id": 1, "method": "ping"}).json()["result"] == {}
    no_params = rpc(client, {"jsonrpc": "2.0", "id": 2, "method": "initialize"}).json()
    assert no_params["result"]["serverInfo"]["name"] == "theoremgate"
    unknown = rpc(
        client,
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "nope"}},
    ).json()
    assert unknown["result"]["isError"] is True
    assert unknown["result"]["structuredContent"]["error"]["code"] == "METHOD_NOT_EXPOSED"
    batch = rpc(
        client,
        [
            {"jsonrpc": "2.0", "id": 4, "method": "ping"},
            {"jsonrpc": "2.0", "id": 5, "method": "ping", "params": []},
        ],
    ).json()
    assert batch[0]["result"] == {}
    assert batch[1]["error"]["code"] == -32602


# --- shared MCP tool dispatch ----------------------------------------------------------


class BrokenClient:
    def default_team(self):
        return "alpha"

    def list_tasks(self, **kwargs):
        raise RuntimeError(SECRET_DETAIL)


def test_unexpected_tool_failure_is_logged_and_sanitized(caplog):
    with caplog.at_level(logging.ERROR, logger="theoremgate.mcp_tools"):
        body, is_error = dispatch(BrokenClient(), "theoremgate_list", {})
    assert is_error is True
    assert body == {
        "error": {
            "code": "INTERNAL_ERROR",
            "message": "TheoremGate request could not be completed.",
        }
    }
    assert SECRET_DETAIL not in str(body)
    records = [r for r in caplog.records if r.name == "theoremgate.mcp_tools"]
    assert records and records[0].exc_info is not None


# --- best-effort outbound notifications ------------------------------------------------


def _wait_for(caplog, logger_name):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        records = [r for r in caplog.records if r.name == logger_name]
        if records:
            return records
        time.sleep(0.02)
    return []


def _raise_with_url(*args):
    raise httpx.ConnectError(f"cannot reach {WEBHOOK} {SECRET_DETAIL}")


def test_slack_delivery_failure_is_logged_without_url_or_detail(caplog):
    notifier = Notifier(WEBHOOK, poster=_raise_with_url)
    with caplog.at_level(logging.WARNING, logger="theoremgate.notify"):
        notifier.emit("blocked", {"id": "task-1", "title": "Synthetic", "state": "x"})
        records = _wait_for(caplog, "theoremgate.notify")
    assert records, "delivery failure was silently discarded"
    text = " ".join(r.getMessage() for r in records)
    assert "ConnectError" in text
    assert WEBHOOK not in text and SECRET_DETAIL not in text
    assert all(r.exc_info is None for r in records)


def test_ado_status_failure_is_logged_without_url_or_pat(caplog):
    client = AdoClient(
        {"organization_url": "https://dev.azure.com/x", "project": "P", "pat": "synthetic-pat"},
        poster=_raise_with_url,
    )
    with caplog.at_level(logging.WARNING, logger="theoremgate.azure_devops"):
        client.acknowledge("Repo", "42")
        records = _wait_for(caplog, "theoremgate.azure_devops")
    assert records, "delivery failure was silently discarded"
    text = " ".join(r.getMessage() for r in records)
    assert "ConnectError" in text
    assert "synthetic-pat" not in text and "dev.azure.com" not in text
    assert SECRET_DETAIL not in text


# --- Azure DevOps service hook ---------------------------------------------------------


@pytest.mark.parametrize(
    "resource",
    [
        "text",
        [1],
        {"repository": "text", "pullRequestId": 1},
        {"repository": {"name": {"x": 1}}, "pullRequestId": 1},
        {"repository": {"name": "Repo"}, "pullRequestId": {"x": 1}},
        {"repository": {"name": "Repo"}, "pullRequestId": "1/../2"},
        {"repository": {"name": "Repo"}, "pullRequestId": True},
    ],
)
def test_hook_rejects_wrongly_typed_resource_fields(resource):
    calls = []
    client, _ = hook_client(poster=lambda *args: calls.append(args))
    reply = client.post(
        "/connectors/azure-devops/hooks",
        json={"eventType": "git.pullrequest.updated", "resource": resource},
        headers={"x-theoremgate-secret": "hook-secret"},
    )
    assert reply.status_code == 400
    assert reply.json() == {"detail": "invalid_payload"}
    time.sleep(0.1)
    assert calls == []


# --- Azure DevOps work-item context ----------------------------------------------------

LINK = [
    {
        "kind": "work_item",
        "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
    }
]
ADMIN = {"actor": "admin", "role": "admin", "teams": ["alpha"]}


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "theoremgate.db")


@pytest.fixture
def theoremgate(store):
    return TheoremGateService(ado_settings(store.path), store)


def test_ado_transport_failure_is_an_expected_unavailable_result(store, theoremgate):
    item = ado_task(store, LINK)

    def unreachable(request):
        raise httpx.ConnectError("synthetic outage")

    result = AdoContextService(theoremgate, httpx.MockTransport(unreachable)).refresh(
        ADMIN, "alpha", item["id"]
    )
    assert result["freshness"] == "unavailable"
    assert result["error"] == "work_item_request_failed"


def test_ado_programming_error_is_not_disguised_as_a_request_failure(store, theoremgate):
    item = ado_task(store, LINK)
    good = AdoContextService(theoremgate, httpx.MockTransport(ado_response))
    assert good.refresh(ADMIN, "alpha", item["id"])["freshness"] == "fresh"

    def broken(request):
        raise RuntimeError(SECRET_DETAIL)

    with pytest.raises(RuntimeError):
        AdoContextService(theoremgate, httpx.MockTransport(broken)).refresh(
            ADMIN, "alpha", item["id"]
        )
    cached = good.get({"teams": ["alpha"]}, "alpha", item["id"])
    assert cached["freshness"] == "fresh"
    assert cached["title"] == "Synthetic item"


def test_ado_deeply_nested_response_is_an_expected_failure(store, theoremgate):
    item = ado_task(store, LINK)
    hostile = httpx.MockTransport(lambda request: httpx.Response(200, content=b"[" * 200_000))
    result = AdoContextService(theoremgate, hostile).refresh(ADMIN, "alpha", item["id"])
    assert result["freshness"] == "unavailable"
