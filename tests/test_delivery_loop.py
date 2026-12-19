"""Claude tags, notes, review gate, briefs, metrics and notifications."""

import hashlib

import pytest
from fastapi.testclient import TestClient
from test_service import REV, SHA, TOKENS, create, headers, submitted

from theoremgate.api import create_app
from theoremgate.config import Settings
from theoremgate.notify import Notifier, render
from theoremgate.store import Store, TheoremGateError, normalize_tags

TOKENS["reviewer"] = hashlib.sha256(b"reviewer").hexdigest()


@pytest.fixture
def reviewed_client(settings):
    # The shared settings fixture maps unknown actors to workers; promote this one.
    for record in settings.tokens:
        if record["actor"] == "reviewer":
            record["role"] = "reviewer"
    with TestClient(create_app(settings)) as client:
        yield client


def verify(client, url, task):
    return client.post(
        url + "/evidence",
        headers=headers("verifier"),
        json={
            "expected_version": task["version"],
            "revision": REV,
            "checks": [
                {
                    "id": "pytest",
                    "status": "passed",
                    "exit_code": 0,
                    "tests": 3,
                    "failures": 0,
                    "errors": 0,
                    "skipped": 0,
                }
            ],
        },
    ).json()


def test_tag_normalisation_and_reserved_namespace():
    assert normalize_tags([" a ", "b", "a", "claude:ready"]) == [
        "a",
        "b",
        "claude:ready",
    ]
    with pytest.raises(TheoremGateError, match="invalid_claude_tag"):
        normalize_tags(["claude:autopilot"])
    with pytest.raises(TheoremGateError, match="invalid_tags"):
        normalize_tags(["bad tag"])
    with pytest.raises(TheoremGateError, match="invalid_tags"):
        normalize_tags(["a:b:c"])
    with pytest.raises(TheoremGateError, match="conflicting_claude_tags"):
        normalize_tags(["claude:ready", "claude:human-only"])
    assert normalize_tags(["claude:ready", "claude:review"]) == [
        "claude:ready",
        "claude:review",
    ]


def test_default_tags_and_tag_updates_bump_version(settings):
    settings.repositories["demo"]["default_tags"] = ["gen:other", "claude:assist"]
    with TestClient(create_app(settings)) as client:
        task = create(client)
        assert task["tags"] == ["gen:other", "claude:assist", "regression", "pilot"]
        overridden = client.post(
            "/v1/teams/alpha/tasks",
            headers=headers(),
            json={
                "title": "Autonomous",
                "repository": "demo",
                "base_revision": SHA,
                "tags": ["claude:ready"],
            },
        ).json()
        assert overridden["tags"] == ["gen:other", "claude:ready"]
        url = f"/v1/teams/alpha/tasks/{task['id']}"
        assert (
            client.post(
                url + "/tags",
                headers=headers("reader"),
                json={"expected_version": 1, "add": ["x"]},
            ).status_code
            == 403
        )
        updated = client.post(
            url + "/tags",
            headers=headers(),
            json={
                "expected_version": 1,
                "add": ["claude:ready"],
                "remove": ["pilot", "claude:assist"],
            },
        )
        assert updated.status_code == 200
        assert updated.json()["version"] == 2
        assert "pilot" not in updated.json()["tags"]
        assert "claude:ready" in updated.json()["tags"]
        assert (
            client.post(
                url + "/tags",
                headers=headers(),
                json={"expected_version": 1, "add": ["claude:bogus"]},
            ).status_code
            == 422
        )
        listed = client.get("/v1/teams/alpha/tasks?tag=claude:ready", headers=headers()).json()[
            "tasks"
        ]
        assert {t["id"] for t in listed} == {task["id"], overridden["id"]}
        assert (
            client.get("/v1/teams/alpha/tasks?tag=nothing", headers=headers()).json()["tasks"] == []
        )


def test_notes_do_not_change_version_and_readers_cannot_post(client):
    task = create(client)
    url = f"/v1/teams/alpha/tasks/{task['id']}"
    assert (
        client.post(url + "/notes", headers=headers("reader"), json={"text": "hi"}).status_code
        == 403
    )
    for kind, actor in [("progress", "alice"), ("question", "verifier")]:
        response = client.post(
            url + "/notes", headers=headers(actor), json={"kind": kind, "text": "note"}
        )
        assert response.status_code == 200, response.text
    fetched = client.get(url, headers=headers("reader")).json()
    assert fetched["version"] == 1
    assert [n["actor"] for n in fetched["notes"]] == ["alice", "verifier"]
    assert (
        client.post(
            url + "/notes",
            headers=headers(),
            json={"kind": "review", "text": "x" * 4001},
        ).status_code
        == 422
    )


def test_review_gate_requires_reviewer_and_verified_state(reviewed_client):
    client = reviewed_client
    url, task = submitted(client)
    body = {"expected_version": task["version"], "decision": "approved"}
    assert client.post(url + "/review", headers=headers(), json=body).status_code == 403
    # Not yet verified: reviewers cannot approve an unverified submission.
    assert client.post(url + "/review", headers=headers("reviewer"), json=body).status_code == 409
    verified = verify(client, url, task)
    assert verified["state"] == "ready_for_review"
    stale = client.post(url + "/review", headers=headers("reviewer"), json=body)
    assert stale.status_code == 409  # version moved on
    body["expected_version"] = verified["version"]
    body["comment"] = "Looks good."
    approved = client.post(url + "/review", headers=headers("reviewer"), json=body)
    assert approved.status_code == 200, approved.text
    assert approved.json()["state"] == "approved"
    assert approved.json()["release_authorized"] is False
    assert approved.json()["review"]["actor"] == "reviewer"
    assert approved.json()["review"]["revision"] == REV
    detail = client.get(url, headers=headers()).json()
    assert detail["notes"][-1]["kind"] == "review"
    assert detail["events"][-1]["kind"] == "reviewed"
    # Approved tasks are final for claiming.
    assert (
        client.post(
            url + "/claim",
            headers=headers(),
            json={"expected_version": approved.json()["version"]},
        ).status_code
        == 409
    )


def test_changes_requested_reopens_for_another_round(reviewed_client):
    client = reviewed_client
    url, task = submitted(client)
    verified = verify(client, url, task)
    result = client.post(
        url + "/review",
        headers=headers("admin"),
        json={
            "expected_version": verified["version"],
            "decision": "changes_requested",
            "comment": "Missing boundary test.",
        },
    ).json()
    assert result["state"] == "blocked"
    claim = client.post(
        url + "/claim",
        headers=headers("alex"),
        json={"expected_version": result["version"]},
    )
    assert claim.status_code == 200
    assert claim.json()["review"] is None
    attempts = client.app.state.store.list_attempts("alpha", task["id"])["items"]
    assert attempts[0]["review"]["decision"] == "changes_requested"


def test_brief_contains_policy_knowledge_and_prompt(settings):
    settings.repositories["demo"].update(
        generation="current",
        guidance="Use NSubstitute only. No Moq.",
        skills=["theoremgate-current-platform"],
    )
    with TestClient(create_app(settings)) as client:
        store = client.app.state.store
        store.save_knowledge(
            "alpha",
            "admin",
            "admin",
            {
                "title": "Regression test standard",
                "kind": "standard",
                "content": "Every fix ships with a failing-before test.",
                "source_note": "Team agreement",
                "status": "published",
            },
        )
        store.save_knowledge(
            "alpha",
            "alice",
            "worker",
            {
                "title": "Draft only",
                "kind": "lesson",
                "content": "Not yet reviewed.",
                "source_note": "",
                "status": "draft",
            },
        )
        task = create(client)
        brief = client.get(
            f"/v1/teams/alpha/tasks/{task['id']}/brief", headers=headers("reader")
        ).json()
        assert brief["repository_policy"]["generation"] == "current"
        assert brief["repository_policy"]["skills"] == ["theoremgate-current-platform"]
        assert [k["title"] for k in brief["knowledge"]] == ["Regression test standard"]
        prompt = brief["prompt"]
        assert "No Moq" in prompt and "theoremgate-current-platform" in prompt
        assert "Definition of done" in prompt and "theoremgate_submit" in prompt
        assert task["id"] in brief["slack_mention"]
        assert "lease_token" not in prompt
        assert (
            client.get(
                f"/v1/teams/beta/tasks/{task['id']}/brief", headers=headers("bob")
            ).status_code
            == 404
        )


def test_next_task_prefers_oldest_and_respects_repository_filter(client):
    first = create(client)
    second = create(client)
    found = client.get("/v1/teams/alpha/tasks/next", headers=headers()).json()
    assert found["task"]["id"] == first["id"]
    client.post(
        f"/v1/teams/alpha/tasks/{first['id']}/claim",
        headers=headers(),
        json={"expected_version": 1},
    )
    found = client.get("/v1/teams/alpha/tasks/next", headers=headers()).json()
    assert found["task"]["id"] == second["id"]
    assert (
        client.get("/v1/teams/alpha/tasks/next?repository=unknown", headers=headers()).status_code
        == 422
    )


def test_metrics_report_flow_not_quality(reviewed_client):
    client = reviewed_client
    url, task = submitted(client)
    verify(client, url, task)
    create(client)
    metrics = client.get("/v1/teams/alpha/metrics", headers=headers("reader")).json()
    assert metrics["tasks"] == 2
    assert metrics["by_state"] == {"ready_for_review": 1, "open": 1}
    assert metrics["verification"] == {
        "runs": 1,
        "first_pass_ready": 1,
        "first_pass_rate": 1.0,
    }
    assert metrics["cycle_seconds"]["claim_to_submit_median"] is not None
    assert metrics["claude"]["agent_claimed"] == 0
    assert "release" in metrics["note"]


def test_notifier_renders_bounded_text_and_never_raises(tmp_path):
    seen = []
    notifier = Notifier("https://hooks.slack.test/x", poster=lambda text: seen.append(text))
    task = {
        "id": "task-1",
        "title": "<script>" + "x" * 500,
        "repository": "demo",
        "tags": ["claude:ready"],
    }
    notifier.emit("created", task)
    notifier.emit("heartbeat", task)
    assert len(notifier.sent) == 1
    assert "<" not in notifier.sent[0] and "#claude:ready" in notifier.sent[0]
    assert len(notifier.sent[0]) <= 1000
    assert render("unknown", task) is None
    silent = Notifier(None)
    silent.emit("created", task)
    assert silent.sent == []
    failing = Notifier("https://hooks.slack.test/x", poster=lambda text: 1 / 0)
    try:
        failing.emit("created", task)  # background failure must not surface
    finally:
        notifier.close()
        silent.close()
        failing.close()


def test_service_emits_notifications_on_state_changes(settings):
    settings.notifications["slack_webhook"] = "https://hooks.slack.test/x"
    with TestClient(create_app(settings)) as client:
        client.app.state.notifier._post = lambda text: None
        url, task = submitted(client)
        verify(client, url, task)
        sent = client.app.state.notifier.sent
        assert sent[0].split(" ")[:2] == ["New", "task"]
        assert any("submitted" in s for s in sent)
        assert any("ready for review" in s for s in sent)


def test_settings_reject_bad_agent_roles_tags_and_webhooks(tmp_path):
    base = dict(
        db_path=tmp_path / "x.db",
        tokens=[
            {
                "token_sha256": "a" * 64,
                "actor": "bot",
                "teams": ["alpha"],
                "role": "verifier",
                "kind": "agent",
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
    )
    with pytest.raises(ValueError, match="Agent identities"):
        Settings(**base)
    base["tokens"][0]["role"] = "worker"
    Settings(**base)
    with pytest.raises(ValueError, match="default_tags"):
        Settings(
            **{
                **base,
                "repositories": {
                    "demo": {"required_checks": ["pytest"], "default_tags": ["bad tag"]}
                },
            }
        )
    with pytest.raises(ValueError, match="generation"):
        Settings(
            **{
                **base,
                "repositories": {"demo": {"required_checks": ["pytest"], "generation": "v9"}},
            }
        )
    with pytest.raises(ValueError, match="Unknown repository"):
        Settings(
            **{
                **base,
                "repositories": {"demo": {"required_checks": ["pytest"], "argv": ["rm"]}},
            }
        )
    with pytest.raises(ValueError, match="HTTPS"):
        Settings(**{**base, "notifications": {"slack_webhook": "http://hooks.slack.com/x"}})


def test_store_next_task_skips_expired_lease_for_agents(tmp_path):
    now = [100.0]
    store = Store(tmp_path / "n.db", clock=lambda: now[0])
    task = store.create_task("alpha", "T", "demo", SHA, "alice", ["claude:ready"])
    store.claim_task("alpha", task["id"], "alice", 1, 30)
    assert store.next_task("alpha", actor_kind="agent") is None
    now[0] += 31
    assert store.next_task("alpha", actor_kind="agent")["id"] == task["id"]
