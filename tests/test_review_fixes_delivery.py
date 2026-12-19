"""Regression tests for Azure DevOps PR scoping and best-effort delivery lifecycles.

Every test here failed on ``c05aae6`` before the corresponding fix.
"""

import hashlib
import hmac
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from theoremgate.api import create_app
from theoremgate.azure_devops import AdoClient
from theoremgate.config import Settings
from theoremgate.notify import Notifier

ADO = {
    "organization_url": "https://dev.azure.com/configured-org",
    "project": "Configured Project",
    "pat": "synthetic-pat",
}
CONFIGURED_PR = (
    "https://dev.azure.com/configured-org/Configured%20Project/_git/Shared/pullrequest/7"
)


def _wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


# --- H3: PR identity is bound to the configured host, organization and project --------


@pytest.mark.parametrize(
    "foreign_url",
    [
        "https://evil.example.invalid/anything/_git/Shared/pullrequest/7",
        "https://dev.azure.com/other-org/Configured%20Project/_git/Shared/pullrequest/7",
        "https://dev.azure.com/configured-org/OtherProject/_git/Shared/pullrequest/7",
        "https://dev.azure.com/configured-org/extra/Configured%20Project/_git/Shared/pullrequest/7",
    ],
)
def test_status_is_never_posted_for_foreign_pull_request_links(foreign_url):
    calls = []
    ado = AdoClient(ADO, poster=lambda url, body, pat: calls.append(url))
    try:
        ado.emit(
            {
                "state": "ready_for_review",
                "title": "t",
                "links": [{"kind": "pull_request", "url": foreign_url}],
            }
        )
        assert ado.match_pull_request(foreign_url) is None
        assert ado.sent == []
    finally:
        ado.close()
    assert calls == []


def test_status_is_posted_for_configured_pull_request_link_case_insensitively():
    calls = []
    ado = AdoClient(ADO, poster=lambda url, body, pat: calls.append((url, body["state"])))
    try:
        upper = CONFIGURED_PR.replace(
            "dev.azure.com/configured-org", "DEV.azure.com/Configured-Org"
        )
        assert ado.match_pull_request(upper) == ("Shared", "7")
        ado.emit(
            {
                "state": "approved",
                "title": "t",
                "links": [{"kind": "pull_request", "url": CONFIGURED_PR}],
            }
        )
        assert _wait_for(lambda: len(calls) == 1)
    finally:
        ado.close()
    assert calls[0][1] == "succeeded"


def _hook_app(tmp_path, links_by_title):
    hashes = {name: hashlib.sha256((name * 40).encode()).hexdigest() for name in "AW"}
    settings = Settings.model_validate(
        {
            "db_path": str(tmp_path / "tg.db"),
            "tokens": [
                {
                    "token_sha256": hashes["A"],
                    "actor": "admin",
                    "teams": ["alpha"],
                    "role": "admin",
                },
                {
                    "token_sha256": hashes["W"],
                    "actor": "worker",
                    "teams": ["alpha"],
                    "role": "worker",
                },
            ],
            "repositories": {"demo": {"required_checks": ["pytest"]}},
            "integrations": {"azure_devops": {**ADO, "service_hook_secret": "hook-secret"}},
        }
    )
    app = create_app(settings)
    posted = []
    app.state.ado._post = lambda url, body, pat: posted.append(url)
    client = TestClient(app)
    for title, url in links_by_title.items():
        response = client.post(
            "/v1/teams/alpha/tasks",
            headers={"Authorization": "Bearer " + "W" * 40},
            json={
                "title": title,
                "repository": "demo",
                "base_revision": "a" * 40,
                "links": [{"kind": "pull_request", "url": url}],
            },
        )
        assert response.status_code in (200, 201), response.text
    return client, posted


def _hook_payload(project_name):
    return {
        "eventType": "git.pullrequest.updated",
        "resource": {
            "pullRequestId": 7,
            "repository": {"name": "Shared", "project": {"name": project_name}},
        },
    }


def test_hook_matches_only_tasks_linking_the_configured_project(tmp_path):
    client, _posted = _hook_app(
        tmp_path,
        {
            "configured": CONFIGURED_PR,
            "other-project": "https://dev.azure.com/configured-org/ProjectB/_git/Shared/pullrequest/7",
            "other-host": "https://evil.example.invalid/x/_git/Shared/pullrequest/7",
        },
    )
    with client:
        response = client.post(
            "/connectors/azure-devops/hooks",
            headers={"x-theoremgate-secret": "hook-secret"},
            json=_hook_payload("Configured Project"),
        )
    assert response.status_code == 200, response.text
    assert len(response.json()["matched_tasks"]) == 1


def test_hook_for_another_project_is_ignored_without_posting(tmp_path):
    client, posted = _hook_app(tmp_path, {"configured": CONFIGURED_PR})
    with client:
        for payload in (_hook_payload("ProjectB"), _hook_payload(None)):
            response = client.post(
                "/connectors/azure-devops/hooks",
                headers={"x-theoremgate-secret": "hook-secret"},
                json=payload,
            )
            assert response.status_code == 200, response.text
            assert response.json() == {"status": "ignored"}
    time.sleep(0.1)
    assert posted == []


# --- M6: integration secrets must be non-empty strings ---------------------------------


@pytest.mark.parametrize("bad", [123, True, ["x"], {"a": 1}, "", "   "])
def test_service_hook_secret_must_be_a_non_empty_string(bad):
    with pytest.raises(ValueError):
        Settings.model_validate(
            {
                "db_path": "tg.db",
                "tokens": [
                    {
                        "token_sha256": "a" * 64,
                        "actor": "admin",
                        "teams": ["alpha"],
                        "role": "admin",
                    }
                ],
                "repositories": {"demo": {"required_checks": ["pytest"]}},
                "integrations": {"azure_devops": {**ADO, "service_hook_secret": bad}},
            }
        )


# --- M2: the application owns and terminally closes its delivery pools -----------------


@pytest.mark.parametrize("factory", ["notifier", "ado"])
def test_close_is_terminal_and_drains_workers(factory):
    gate = threading.Event()
    posted = []

    def slow(*args):
        gate.wait(timeout=5.0)
        posted.append(args)

    if factory == "notifier":
        client = Notifier("https://hooks.example.invalid/x", poster=slow, max_workers=1)

        def emit():
            client.emit("submitted", {"id": "t", "title": "x", "state": "ready_for_review"})
    else:
        client = AdoClient(ADO, poster=slow, max_workers=1)

        def emit():
            client.emit(
                {
                    "state": "approved",
                    "title": "x",
                    "links": [{"kind": "pull_request", "url": CONFIGURED_PR}],
                }
            )

    existing = set(threading.enumerate())
    emit()
    gate.set()
    client.close()
    emit()  # after close: must not create a new pool or thread
    assert client.closed is True
    leaked = [
        t
        for t in threading.enumerate()
        if t not in existing and t.name.startswith("theoremgate-") and t.is_alive()
    ]
    assert leaked == []
    assert client._dispatcher._executor is None


def test_app_shutdown_closes_delivery_pools(tmp_path):
    settings = Settings.model_validate(
        {
            "db_path": str(tmp_path / "tg.db"),
            "tokens": [
                {"token_sha256": "a" * 64, "actor": "admin", "teams": ["alpha"], "role": "admin"}
            ],
            "repositories": {"demo": {"required_checks": ["pytest"]}},
            "notifications": {"slack_webhook": "https://hooks.example.invalid/services/x"},
        }
    )
    app = create_app(settings)
    existing = set(threading.enumerate())
    with TestClient(app):
        app.state.notifier._post = lambda text: None
        app.state.notifier.emit("submitted", {"id": "t", "title": "x", "state": "ready_for_review"})
    assert app.state.notifier.closed is True
    assert app.state.ado.closed is True
    assert _wait_for(
        lambda: (
            not [
                t
                for t in threading.enumerate()
                if t not in existing and t.name.startswith("theoremgate-") and t.is_alive()
            ]
        )
    )


# --- M3: submission failures release exactly one permit and never escape ---------------


@pytest.mark.parametrize("error", [OSError, MemoryError, RuntimeError])
def test_submission_failure_releases_permit_and_is_swallowed(error, monkeypatch):
    notifier = Notifier("https://hooks.example.invalid/x", poster=lambda text: None, max_pending=2)

    def broken_pool():
        raise error("injected")

    monkeypatch.setattr(notifier._dispatcher, "_pool", broken_pool)
    for _ in range(5):
        notifier.emit("submitted", {"id": "t", "title": "x", "state": "ready_for_review"})
    assert notifier._dispatcher.available_permits() == 2
    notifier.close()


def test_thread_start_failure_after_enqueue_does_not_double_release(monkeypatch):
    notifier = Notifier("https://hooks.example.invalid/x", poster=lambda text: None, max_pending=2)
    pool = notifier._dispatcher._pool()
    real_submit = pool.submit

    def submit_then_fail(fn, *args, **kwargs):
        real_submit(fn, *args, **kwargs)  # work is queued and will run
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(pool, "submit", submit_then_fail)
    for _ in range(3):
        notifier.emit("submitted", {"id": "t", "title": "x", "state": "ready_for_review"})
    notifier.close()
    assert notifier._dispatcher.available_permits() == 2


def test_service_notify_never_turns_committed_write_into_error(tmp_path):
    settings = Settings.model_validate(
        {
            "db_path": str(tmp_path / "tg.db"),
            "tokens": [
                {
                    "token_sha256": hashlib.sha256(("W" * 40).encode()).hexdigest(),
                    "actor": "worker",
                    "teams": ["alpha"],
                    "role": "worker",
                }
            ],
            "repositories": {"demo": {"required_checks": ["pytest"]}},
        }
    )
    app = create_app(settings)

    def explode(*args, **kwargs):
        raise MemoryError("injected")

    app.state.notifier.emit = explode
    with TestClient(app) as client:
        response = client.post(
            "/v1/teams/alpha/tasks",
            headers={"Authorization": "Bearer " + "W" * 40},
            json={"title": "x", "repository": "demo", "base_revision": "a" * 40},
        )
    assert response.status_code in (200, 201), response.text
    assert json.loads(response.text)["id"]
    assert hmac.compare_digest("a", "a")
