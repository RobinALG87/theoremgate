import hashlib
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from theoremgate.api import create_app
from theoremgate.config import Settings, bootstrap, load_settings
from theoremgate.store import Store, TheoremGateError

SHA = "a" * 40
REV = "b" * 40
TOKENS = {
    name: hashlib.sha256(name.encode()).hexdigest()
    for name in ("alice", "alex", "bob", "verifier", "reader", "admin")
}


@pytest.fixture
def settings(tmp_path):
    return Settings(
        db_path=tmp_path / "service.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
                "actor": actor,
                "teams": ["beta" if actor == "bob" else "alpha"],
                "role": actor if actor in {"verifier", "reader", "admin"} else "worker",
            }
            for actor, token in TOKENS.items()
        ],
        repositories={"demo": {"required_checks": ["pytest"], "test_checks": ["pytest"]}},
    )


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as client:
        yield client


def headers(actor="alice"):
    return {"Authorization": f"Bearer {TOKENS[actor]}"}


def create(client, actor="alice", team="alpha"):
    response = client.post(
        f"/v1/teams/{team}/tasks",
        headers=headers(actor),
        json={
            "title": "Add a regression test",
            "repository": "demo",
            "base_revision": SHA,
            "tags": ["regression", "pilot"],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def submitted(client):
    task = create(client)
    url = f"/v1/teams/alpha/tasks/{task['id']}"
    claim = client.post(url + "/claim", headers=headers(), json={"expected_version": 1}).json()
    response = client.post(
        url + "/submit",
        headers=headers(),
        json={
            "expected_version": claim["version"],
            "lease_token": claim["lease_token"],
            "revision": REV,
            "summary": "Added a failing-before/fixed-after test",
        },
    )
    assert response.status_code == 200, response.text
    return url, response.json()


def test_auth_team_boundary_and_read_only(client):
    assert client.get("/v1/teams/alpha/tasks").status_code == 401
    assert client.get("/v1/teams/alpha/tasks", headers=headers("bob")).status_code == 403
    task = create(client)
    assert (
        client.get(f"/v1/teams/beta/tasks/{task['id']}", headers=headers("bob")).status_code == 404
    )
    assert client.get("/v1/teams/alpha/tasks", headers=headers("reader")).status_code == 200
    assert (
        client.post(
            "/v1/teams/alpha/tasks",
            headers=headers("reader"),
            json={
                "title": "Denied",
                "repository": "demo",
                "base_revision": SHA,
            },
        ).status_code
        == 403
    )


def test_create_validation_and_idempotency(client):
    payload = {"title": "One", "repository": "demo", "base_revision": SHA}
    h = headers() | {"Idempotency-Key": "request-1"}
    first = client.post("/v1/teams/alpha/tasks", headers=h, json=payload).json()
    second = client.post("/v1/teams/alpha/tasks", headers=h, json=payload).json()
    assert first["id"] == second["id"]
    payload["title"] = "Different"
    assert client.post("/v1/teams/alpha/tasks", headers=h, json=payload).status_code == 409
    payload["repository"] = "unregistered"
    assert client.post("/v1/teams/alpha/tasks", headers=headers(), json=payload).status_code == 422
    payload.update(repository="demo", base_revision="main")
    assert client.post("/v1/teams/alpha/tasks", headers=headers(), json=payload).status_code == 422


def test_claim_race_has_exactly_one_winner(client):
    task = create(client)
    url = f"/v1/teams/alpha/tasks/{task['id']}/claim"

    def attempt(actor):
        return client.post(url, headers=headers(actor), json={"expected_version": 1})

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, ["alice", "alex"] * 4))
    assert sorted(r.status_code for r in results) == [200] + [409] * 7
    listed = client.get("/v1/teams/alpha/tasks", headers=headers()).json()["tasks"][0]
    assert "lease_token" not in listed and "lease_hash" not in listed


def test_wrong_actor_and_stale_version_cannot_submit(client):
    task = create(client)
    url = f"/v1/teams/alpha/tasks/{task['id']}"
    claim = client.post(url + "/claim", headers=headers(), json={"expected_version": 1}).json()
    payload = {
        "expected_version": 2,
        "lease_token": claim["lease_token"],
        "revision": REV,
        "summary": "Fix",
    }
    assert client.post(url + "/submit", headers=headers("alex"), json=payload).status_code == 409
    payload["expected_version"] = 1
    assert client.post(url + "/submit", headers=headers(), json=payload).status_code == 409


@pytest.mark.parametrize(
    "checks,expected",
    [
        (
            [{"id": "pytest", "status": "passed", "exit_code": 0, "tests": 2}],
            "ready_for_review",
        ),
        ([{"id": "pytest", "status": "passed", "exit_code": 0, "tests": 0}], "blocked"),
        ([{"id": "pytest", "status": "passed", "exit_code": 1, "tests": 2}], "blocked"),
        ([{"id": "pytest", "status": "failed", "exit_code": 1, "tests": 2}], "blocked"),
        ([], "blocked"),
    ],
)
def test_only_verifier_can_record_actual_evidence(client, checks, expected):
    checks = [{"failures": 0, "errors": 0, "skipped": 0, **check} for check in checks]
    url, task = submitted(client)
    body = {"expected_version": task["version"], "revision": REV, "checks": checks}
    assert client.post(url + "/evidence", headers=headers(), json=body).status_code == 403
    response = client.post(url + "/evidence", headers=headers("verifier"), json=body)
    assert response.status_code == 200, response.text
    assert response.json()["state"] == expected
    assert response.json()["release_authorized"] is False
    assert client.post(url + "/evidence", headers=headers("verifier"), json=body).status_code == 409


def test_evidence_wrong_revision_rejected(client):
    url, task = submitted(client)
    assert (
        client.post(
            url + "/evidence",
            headers=headers("verifier"),
            json={
                "expected_version": task["version"],
                "revision": SHA,
                "checks": [],
            },
        ).status_code
        == 409
    )


def test_request_body_is_bounded(client):
    assert (
        client.post(
            "/v1/teams/alpha/tasks",
            headers=headers() | {"Content-Type": "application/json"},
            content=b"x" * 70000,
        ).status_code
        == 413
    )


def test_heartbeat_fences_previous_version(client):
    task = create(client)
    url = f"/v1/teams/alpha/tasks/{task['id']}"
    lease = client.post(url + "/claim", headers=headers(), json={"expected_version": 1}).json()
    payload = {
        "expected_version": lease["version"],
        "lease_token": lease["lease_token"],
    }
    renewed = client.post(url + "/heartbeat", headers=headers(), json=payload)
    assert renewed.status_code == 200
    assert renewed.json()["version"] == lease["version"] + 1
    assert client.post(url + "/heartbeat", headers=headers(), json=payload).status_code == 409


def test_worker_cannot_assign_required_checks(client):
    response = client.post(
        "/v1/teams/alpha/tasks",
        headers=headers(),
        json={
            "title": "Bypass",
            "repository": "demo",
            "base_revision": SHA,
            "required_checks": [],
        },
    )
    assert response.status_code == 422


@pytest.mark.parametrize(
    "counts",
    [
        {},
        {"failures": 1, "errors": 0, "skipped": 0},
        {"failures": 0, "errors": 0, "skipped": 1},
    ],
)
def test_missing_or_failed_test_counts_cannot_be_ready(client, counts):
    url, task = submitted(client)
    response = client.post(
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
                    "tests": 2,
                    **counts,
                }
            ],
        },
    )
    assert response.status_code == 200
    assert response.json()["state"] == "blocked"


def test_teams_create_in_parallel_without_lost_tasks(client):
    def make(i):
        return create(client, "bob" if i % 2 else "alice", "beta" if i % 2 else "alpha")

    with ThreadPoolExecutor(max_workers=8) as pool:
        tasks = list(pool.map(make, range(24)))
    assert len({t["id"] for t in tasks}) == 24
    for team, actor in [("alpha", "alice"), ("beta", "bob")]:
        assert (
            len(client.get(f"/v1/teams/{team}/tasks", headers=headers(actor)).json()["tasks"]) == 12
        )


def test_restart_and_expired_lease_are_fenced(tmp_path):
    now = [100.0]
    path = tmp_path / "db.sqlite"
    store = Store(path, clock=lambda: now[0])
    task = store.create_task("alpha", "Task", "demo", SHA, "alice", required_checks=["pytest"])
    first = store.claim_task("alpha", task["id"], "alice", 1, 30)
    now[0] += 31
    restarted = Store(path, clock=lambda: now[0])
    second = restarted.claim_task("alpha", task["id"], "alex", first["version"], 30)
    with pytest.raises(TheoremGateError):
        restarted.submit_task(
            "alpha",
            task["id"],
            "alice",
            second["version"],
            first["lease_token"],
            REV,
            "late",
        )
    assert restarted.get_task("alpha", task["id"])["claimed_by"] == "alex"


def test_bootstrap_secrets_not_in_config_and_no_overwrite(tmp_path):
    directory = tmp_path / "state"
    result = bootstrap(directory)
    settings = load_settings(directory / "config.json")
    config_text = (directory / "config.json").read_text()
    assert len(settings.tokens) >= 5
    assert result
    for token_file in directory.glob("*.token"):
        assert token_file.read_text().strip() not in config_text
    with pytest.raises((ValueError, FileExistsError)):
        bootstrap(directory)


def test_add_personal_identity_preserves_existing_keys(tmp_path):
    from theoremgate.config import add_identity

    directory = tmp_path / "state"
    bootstrap(directory)
    config = directory / "config.json"
    previous = load_settings(config).tokens
    token_file = directory / "new-person.token"
    add_identity(config, "new-person", ["alpha"], "worker", token_file)
    new = load_settings(config)
    assert new.tokens[:-1] == previous
    assert new.tokens[-1]["actor"] == "new-person"
    assert token_file.read_text().strip() not in config.read_text()
    with pytest.raises(FileExistsError):
        add_identity(config, "another", ["alpha"], "worker", token_file)
