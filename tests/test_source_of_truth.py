"""The cross-team service catalog, org-wide knowledge and cursor pagination."""

import hashlib
import time

from test_service import SHA, TOKENS, create, headers  # noqa: F401


def catalog_body(**overrides):
    return {
        "name": "Example.Architecture",
        "kind": "repository",
        "generation": "current",
        "owner_team": "alpha",
        "description": "Example Cloud current backend.",
        "status": "draft",
        "tags": ["gen:current"],
        **overrides,
    }


def test_catalog_create_read_and_effective_status(client):
    denied = client.post("/v1/catalog", headers=headers("reader"), json=catalog_body())
    assert denied.status_code == 403

    created = client.post("/v1/catalog", headers=headers(), json=catalog_body())
    assert created.status_code == 201, created.text
    entry_id = created.json()["id"]
    assert created.json()["effective_status"] == "draft"

    # Any authenticated identity can read the catalog, including bob on team beta.
    fetched = client.get(f"/v1/catalog/{entry_id}", headers=headers("bob")).json()
    assert fetched["name"] == "Example.Architecture" and fetched["history"][0]["version"] == 1

    published = client.post(
        f"/v1/catalog/{entry_id}",
        headers=headers("admin"),
        json=catalog_body(status="active", next_review_at=time.time() - 10, expected_version=1),
    )
    assert published.status_code == 200, published.text
    assert published.json()["effective_status"] == "needs_review"

    still_fresh = client.post(
        f"/v1/catalog/{entry_id}",
        headers=headers("admin"),
        json=catalog_body(status="active", next_review_at=time.time() + 100000, expected_version=2),
    )
    assert still_fresh.json()["effective_status"] == "active"

    # A worker cannot publish directly; only escalate their own draft to admin review.
    worker_publish = client.post(
        f"/v1/catalog/{entry_id}",
        headers=headers(),
        json=catalog_body(status="active", expected_version=3),
    )
    assert worker_publish.status_code == 403


def test_catalog_ownership_requires_membership_and_transfer_needs_both_teams(client):
    entry = client.post("/v1/catalog", headers=headers(), json=catalog_body()).json()
    # bob is on team beta only; cannot edit an alpha-owned entry.
    assert (
        client.post(
            f"/v1/catalog/{entry['id']}",
            headers=headers("bob"),
            json=catalog_body(owner_team="alpha", expected_version=1),
        ).status_code
        == 403
    )
    # alice (alpha) cannot transfer ownership to beta, a team she is not in.
    assert (
        client.post(
            f"/v1/catalog/{entry['id']}",
            headers=headers(),
            json=catalog_body(owner_team="beta", expected_version=1),
        ).status_code
        == 403
    )
    # admin belongs only to alpha too, so it also cannot transfer to beta here,
    # but admin CAN edit the existing alpha entry regardless of membership rules
    # for same-team edits.
    same_team_admin_edit = client.post(
        f"/v1/catalog/{entry['id']}",
        headers=headers("admin"),
        json=catalog_body(description="Updated by admin.", expected_version=1),
    )
    assert same_team_admin_edit.status_code == 200


def test_catalog_validation_rejects_bad_kind_generation_and_links(client):
    assert (
        client.post(
            "/v1/catalog", headers=headers(), json=catalog_body(kind="not-a-kind")
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/v1/catalog",
            headers=headers(),
            json=catalog_body(links=[{"kind": "other", "url": "http://insecure"}]),
        ).status_code
        == 422
    )


def test_catalog_search_finds_by_name_and_description(client):
    client.post(
        "/v1/catalog",
        headers=headers(),
        json=catalog_body(
            name="Example.Identity", description="Norwegian ExampleIdentity integration."
        ),
    )
    client.post(
        "/v1/catalog",
        headers=headers("bob"),
        json=catalog_body(
            name="Example.CustomerPortal",
            owner_team="beta",
            description="Customer web portal.",
        ),
    )
    found = client.get("/v1/catalog?q=ExampleIdentity", headers=headers("reader")).json()
    assert [e["name"] for e in found["entries"]] == ["Example.Identity"]
    everything = client.get("/v1/catalog", headers=headers("reader")).json()
    assert {e["name"] for e in everything["entries"]} == {
        "Example.Identity",
        "Example.CustomerPortal",
    }


def test_knowledge_org_visibility_is_admin_only_and_cross_team_readable(client):
    denied = client.post(
        "/v1/teams/alpha/knowledge",
        headers=headers(),
        json={
            "title": "Organization-wide SQL safety ritual",
            "kind": "standard",
            "content": "Backup, select, transact, verify.",
            "status": "draft",
            "visibility": "org",
        },
    )
    assert denied.status_code == 403

    created = client.post(
        "/v1/teams/alpha/knowledge",
        headers=headers("admin"),
        json={
            "title": "Organization-wide SQL safety ritual",
            "kind": "standard",
            "content": "Backup, select, transact, verify.",
            "status": "published",
            "visibility": "org",
        },
    )
    assert created.status_code == 201, created.text
    document_id = created.json()["id"]

    # bob is on team beta only, yet can read an org-visibility document created
    # under team alpha, and it appears in beta's own knowledge search.
    read = client.get(f"/v1/teams/beta/knowledge/{document_id}", headers=headers("bob"))
    assert read.status_code == 200
    listed = client.get("/v1/teams/beta/knowledge?status=published", headers=headers("bob")).json()
    assert document_id in {d["id"] for d in listed["documents"]}


def test_task_and_knowledge_listings_paginate_with_a_cursor(client):
    for _ in range(5):
        create(client)
    first_page = client.get("/v1/teams/alpha/tasks?limit=2", headers=headers()).json()
    assert len(first_page["tasks"]) == 2
    assert first_page["next_cursor"] is not None
    second_page = client.get(
        f"/v1/teams/alpha/tasks?limit=2&cursor={first_page['next_cursor']}",
        headers=headers(),
    ).json()
    assert len(second_page["tasks"]) == 2
    seen_ids = {t["id"] for t in first_page["tasks"]} | {t["id"] for t in second_page["tasks"]}
    assert len(seen_ids) == 4  # no overlap between pages
    remaining = client.get(
        f"/v1/teams/alpha/tasks?limit=2&cursor={second_page['next_cursor']}",
        headers=headers(),
    ).json()
    assert len(remaining["tasks"]) == 1
    assert remaining["next_cursor"] is None


def test_teams_directory_lists_registry_entries_and_membership_fallback(tmp_path):
    from theoremgate.config import Settings
    from theoremgate.service import TheoremGateService
    from theoremgate.store import Store

    settings = Settings(
        db_path=tmp_path / "teams.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(TOKENS["alice"].encode()).hexdigest(),
                "actor": "alice",
                "teams": ["alpha", "gamma"],
                "role": "worker",
            }
        ],
        teams={"alpha": {"display_name": "Track 1 Reliability", "track": "track-1"}},
        repositories={"demo": {"required_checks": ["pytest"]}},
    )
    service = TheoremGateService(settings, Store(settings.db_path))
    directory = service.teams_directory()
    ids = {t["id"]: t for t in directory["teams"]}
    assert ids["alpha"]["display_name"] == "Track 1 Reliability"
    assert ids["alpha"]["track"] == "track-1"
    assert ids["gamma"]["display_name"] == "gamma"  # fallback for an unregistered team
