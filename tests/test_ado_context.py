import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import httpx
import pytest

from theoremgate.ado_context import AdoContextService
from theoremgate.config import Settings
from theoremgate.service import TheoremGateService
from theoremgate.store import Store


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "theoremgate.db")


def settings(path):
    token = "synthetic-admin-token-for-ado-context-tests"
    return Settings(
        db_path=path,
        tokens=[
            {
                "token_sha256": hashlib.sha256(value.encode()).hexdigest(),
                "actor": actor,
                "teams": teams,
                "role": role,
            }
            for actor, value, teams, role in (
                ("admin", token, ["alpha"], "admin"),
                (
                    "worker",
                    "synthetic-worker-token-for-ado-context-tests",
                    ["alpha"],
                    "worker",
                ),
                (
                    "reader",
                    "synthetic-reader-token-for-ado-context-tests",
                    ["alpha"],
                    "reader",
                ),
                (
                    "verifier",
                    "synthetic-verifier-token-for-ado-context-tests",
                    ["alpha"],
                    "verifier",
                ),
                (
                    "foreign",
                    "synthetic-foreign-token-for-ado-context-tests",
                    ["beta"],
                    "admin",
                ),
            )
        ],
        repositories={"demo": {"required_checks": ["check"], "test_checks": ["check"]}},
        integrations={
            "azure_devops": {
                "organization_url": "https://dev.azure.com/example",
                "project": "Synthetic Project",
                "pat": "synthetic-pat",
            }
        },
    )


@pytest.fixture
def theoremgate(store):
    return TheoremGateService(settings(store.path), store)


def task(store, links):
    return store.create_task(
        "alpha",
        "Synthetic",
        "demo",
        "a" * 40,
        "admin",
        [],
        None,
        ["check"],
        ["check"],
        links=links,
    )


def response(request):
    assert request.url.host == "dev.azure.com"
    assert request.url.path.endswith("/_apis/wit/workitems/42")
    assert request.headers["Authorization"].startswith("Basic ")
    return httpx.Response(
        200,
        json={
            "id": 42,
            "rev": 3,
            "fields": {
                "System.Title": "Synthetic item",
                "System.State": "Active",
                "System.TeamProject": "Synthetic Project",
            },
        },
    )


def test_refresh_projects_fixed_endpoint_and_gets_cached_result(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    service = AdoContextService(theoremgate, httpx.MockTransport(response))
    result = service.refresh(
        {"actor": "admin", "role": "admin", "teams": ["alpha"]}, "alpha", item["id"]
    )
    assert result["id"] == 42 and result["title"] == "Synthetic item"
    assert result["freshness"] == "fresh"
    assert service.get({"teams": ["alpha"]}, "alpha", item["id"])["state"] == "Active"


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.dev.azure.com/example/Synthetic Project/_workitems/edit/42",
        "https://dev.azure.com/example/Other/_workitems/edit/42",
        "https://dev.azure.com/example/Synthetic Project/_workitems/edit/0",
        "https://dev.azure.com/example/Synthetic%2FProject/_workitems/edit/42",
    ],
)
def test_malicious_links_make_no_transport_call(store, theoremgate, url):
    item = task(store, [{"kind": "work_item", "url": url}])
    calls = []
    service = AdoContextService(
        theoremgate,
        httpx.MockTransport(lambda request: calls.append(request) or response(request)),
    )
    result = service.refresh(
        {"actor": "admin", "role": "admin", "teams": ["alpha"]}, "alpha", item["id"]
    )
    assert result["error"] in {"invalid_work_item_link", "work_item_link_mismatch"}
    assert calls == []


def test_missing_and_ambiguous_links_are_rejected(store, theoremgate):
    for links, error in [
        ([], "work_item_link_required"),
        (
            [
                {
                    "kind": "work_item",
                    "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
                },
                {
                    "kind": "work_item",
                    "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/43",
                },
            ],
            "ambiguous_work_item",
        ),
    ]:
        item = task(store, links)
        result = AdoContextService(theoremgate, httpx.MockTransport(response)).refresh(
            {"actor": "admin", "role": "admin", "teams": ["alpha"]}, "alpha", item["id"]
        )
        assert result["error"] == error


def test_failed_refresh_preserves_last_good_cache(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    good = AdoContextService(theoremgate, httpx.MockTransport(response))
    user = {"actor": "admin", "role": "admin", "teams": ["alpha"]}
    good.refresh(user, "alpha", item["id"])
    failed = AdoContextService(
        theoremgate,
        httpx.MockTransport(lambda request: httpx.Response(503)),
    )
    result = failed.refresh(user, "alpha", item["id"])
    assert result["title"] == "Synthetic item" and result["freshness"] == "stale"


def test_older_revision_does_not_overwrite_newer_cache(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    user = {"actor": "admin", "role": "admin", "teams": ["alpha"]}
    revision = {"value": 3}

    def handler(request):
        return httpx.Response(
            200,
            json={
                "id": 42,
                "rev": revision["value"],
                "fields": {
                    "System.Title": "Synthetic item",
                    "System.State": "Active",
                    "System.TeamProject": "Synthetic Project",
                },
            },
        )

    service = AdoContextService(theoremgate, httpx.MockTransport(handler))
    service.refresh(user, "alpha", item["id"])
    revision["value"] = 2
    result = service.refresh(user, "alpha", item["id"])
    assert result["rev"] == 3 and result["error"] == "older_work_item_revision"


def test_new_work_item_source_accepts_lower_independent_revision(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    user = {"actor": "admin", "role": "admin", "teams": ["alpha"]}

    def handler(request):
        item_id = int(request.url.path.rsplit("/", 1)[1])
        return httpx.Response(
            200,
            json={
                "id": item_id,
                "rev": 100 if item_id == 42 else 1,
                "fields": {
                    "System.Title": f"Synthetic {item_id}",
                    "System.State": "Active",
                    "System.TeamProject": "Synthetic Project",
                },
            },
        )

    service = AdoContextService(theoremgate, httpx.MockTransport(handler))
    assert service.refresh(user, "alpha", item["id"])["rev"] == 100
    _change_link(store, item["id"], 43)
    result = service.refresh(user, "alpha", item["id"])
    assert (result["id"], result["rev"], result["title"]) == (43, 1, "Synthetic 43")


def test_failed_refresh_for_new_source_caches_canonical_error_only(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    user = {"actor": "admin", "role": "admin", "teams": ["alpha"]}
    good = AdoContextService(theoremgate, httpx.MockTransport(response))
    good.refresh(user, "alpha", item["id"])
    _change_link(store, item["id"], 43)
    failed = AdoContextService(
        theoremgate, httpx.MockTransport(lambda request: httpx.Response(503))
    )
    result = failed.refresh(user, "alpha", item["id"])
    assert result["work_item_url"].endswith("/43")
    assert result["error"] == "work_item_request_failed"
    assert "title" not in result and result["freshness"] == "unavailable"


@pytest.mark.parametrize(
    "value",
    ["https://dev.azure.com/example\\path", "https://dev.azure.com/example\x01"],
)
def test_configuration_rejects_raw_backslashes_and_controls(store, theoremgate, value):
    theoremgate.settings.integrations["azure_devops"]["organization_url"] = value
    with pytest.raises(Exception) as error:
        AdoContextService(theoremgate)._configuration()
    assert getattr(error.value, "code", None) == "unsupported_ado_host"


@pytest.mark.parametrize(
    "value",
    [
        "https://dev.azure.com/example\\Synthetic Project/_workitems/edit/42",
        "https://dev.azure.com/example/Synthetic Project/_workitems/edit/4\x012",
    ],
)
def test_link_parser_rejects_raw_backslashes_and_controls(store, theoremgate, value):
    service = AdoContextService(theoremgate)
    base, project, _ = service._configuration()
    with pytest.raises(Exception) as error:
        service._parse_link(value, base, project)
    assert getattr(error.value, "code", None) == "invalid_work_item_link"


def test_request_sequence_table_does_not_accumulate_rows(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    service = AdoContextService(theoremgate, httpx.MockTransport(response))
    service.refresh({"actor": "admin", "role": "admin", "teams": ["alpha"]}, "alpha", item["id"])
    with store._connection() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM theoremgate_work_item_requests").fetchone()[0] == 0
        )


@pytest.mark.parametrize(
    "payload",
    [
        {"id": 99, "rev": 1, "fields": {}},
        {"id": 42, "rev": 0, "fields": {}},
        {
            "id": 42,
            "rev": 1,
            "fields": {
                "System.Title": "x",
                "System.State": "Active",
                "System.TeamProject": "Other",
            },
        },
        {"id": 42, "rev": 1, "fields": {"System.Title": "x"}},
    ],
)
def test_malformed_response_is_not_persisted(store, theoremgate, payload):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    service = AdoContextService(
        theoremgate,
        httpx.MockTransport(lambda request: httpx.Response(200, json=payload)),
    )
    result = service.refresh(
        {"actor": "admin", "role": "admin", "teams": ["alpha"]}, "alpha", item["id"]
    )
    assert (
        result["freshness"] == "unavailable"
        and service.get({"teams": ["alpha"]}, "alpha", item["id"])["freshness"] == "unavailable"
    )


def test_same_revision_conflict_is_explicit_and_preserves_cache(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    value = {"title": "First"}
    user = {"actor": "admin", "role": "admin", "teams": ["alpha"]}

    def handler(request):
        return httpx.Response(
            200,
            json={
                "id": 42,
                "rev": 4,
                "fields": {
                    "System.Title": value["title"],
                    "System.State": "Active",
                    "System.TeamProject": "Synthetic Project",
                },
            },
        )

    service = AdoContextService(theoremgate, httpx.MockTransport(handler))
    service.refresh(user, "alpha", item["id"])
    value["title"] = "Conflict"
    result = service.refresh(user, "alpha", item["id"])
    assert result["error"] == "inconsistent_revision" and result["title"] == "First"


def test_get_invalidates_cache_after_task_link_changes(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    user = {"actor": "admin", "role": "admin", "teams": ["alpha"]}
    service = AdoContextService(theoremgate, httpx.MockTransport(response))
    service.refresh(user, "alpha", item["id"])
    with store._connection(write=True) as conn:
        row = conn.execute("SELECT body FROM tasks WHERE id=?", (item["id"],)).fetchone()
        body = json.loads(row["body"])
        body["links"][0]["url"] = (
            "https://dev.azure.com/example/Synthetic Project/_workitems/edit/43"
        )
        conn.execute("UPDATE tasks SET body=? WHERE id=?", (json.dumps(body), item["id"]))
    assert service.get({"teams": ["alpha"]}, "alpha", item["id"])["error"] == "source_mismatch"


def test_real_service_enforces_roles_and_team_boundary(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    transport = httpx.MockTransport(response)
    with pytest.raises(Exception) as denied:
        AdoContextService(theoremgate, transport).refresh(
            {"actor": "verifier", "role": "verifier", "teams": ["alpha"]},
            "alpha",
            item["id"],
        )
    assert getattr(denied.value, "code", None) == "worker_role_required"
    with pytest.raises(Exception) as foreign:
        AdoContextService(theoremgate, transport).get(
            {"actor": "foreign", "role": "admin", "teams": ["beta"]},
            "alpha",
            item["id"],
        )
    assert getattr(foreign.value, "code", None) == "team_access_denied"


@pytest.mark.parametrize("suffix", [":443", "/extra", "?x=1", "#frag", "@evil"])
def test_malformed_configuration_makes_no_network_call(store, theoremgate, suffix):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    theoremgate.settings.integrations["azure_devops"]["organization_url"] = (
        "https://dev.azure.com/example" + suffix
    )
    calls = []
    service = AdoContextService(
        theoremgate, httpx.MockTransport(lambda request: calls.append(request))
    )
    result = service.refresh(
        {"actor": "admin", "role": "admin", "teams": ["alpha"]}, "alpha", item["id"]
    )
    assert result["error"] == "unsupported_ado_host"
    assert calls == []


class OversizedStream(httpx.SyncByteStream):
    def __iter__(self):
        yield b"x" * (64 * 1024 + 1)
        raise AssertionError("stream was consumed after the limit")

    def close(self):
        pass


def test_oversized_stream_is_rejected_at_bound(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    service = AdoContextService(
        theoremgate,
        httpx.MockTransport(lambda request: httpx.Response(200, stream=OversizedStream())),
    )
    result = service.refresh(
        {"actor": "admin", "role": "admin", "teams": ["alpha"]}, "alpha", item["id"]
    )
    assert result["error"] == "work_item_response_too_large"


def _change_link(store, task_id, item_id):
    with store._connection(write=True) as conn:
        row = conn.execute("SELECT body FROM tasks WHERE id=?", (task_id,)).fetchone()
        body = json.loads(row["body"])
        body["links"][0]["url"] = (
            f"https://dev.azure.com/example/Synthetic Project/_workitems/edit/{item_id}"
        )
        conn.execute("UPDATE tasks SET body=? WHERE id=?", (json.dumps(body), task_id))


def test_inflight_success_and_failure_are_discarded_when_link_changes(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    started = Event()
    release = Event()

    def blocked(request):
        started.set()
        release.wait(2)
        return response(request)

    service = AdoContextService(theoremgate, httpx.MockTransport(blocked))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            service.refresh,
            {"actor": "admin", "role": "admin", "teams": ["alpha"]},
            "alpha",
            item["id"],
        )
        assert started.wait(2)
        _change_link(store, item["id"], 43)
        release.set()
        assert future.result()["error"] == "stale_work_item_link"
    assert service.get({"teams": ["alpha"]}, "alpha", item["id"])["freshness"] == "unavailable"


def test_late_failure_cannot_overwrite_newer_success_across_instances(store, theoremgate):
    item = task(
        store,
        [
            {
                "kind": "work_item",
                "url": "https://dev.azure.com/example/Synthetic Project/_workitems/edit/42",
            }
        ],
    )
    barrier = Barrier(2)
    calls = {"count": 0}

    def handler(request):
        calls["count"] += 1
        barrier.wait(2)
        return httpx.Response(503) if calls["count"] == 1 else response(request)

    settings_obj = theoremgate.settings
    first = AdoContextService(TheoremGateService(settings_obj, store), httpx.MockTransport(handler))
    second = AdoContextService(
        TheoremGateService(settings_obj, store), httpx.MockTransport(handler)
    )
    user = {"actor": "admin", "role": "admin", "teams": ["alpha"]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda svc: svc.refresh(user, "alpha", item["id"]), (first, second))
        )
    assert any(result.get("title") == "Synthetic item" for result in results)
    assert second.get({"teams": ["alpha"]}, "alpha", item["id"])["title"] == "Synthetic item"
