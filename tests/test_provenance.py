"""Transactional provenance and catalog relationship validation."""

import hashlib

import pytest
from fastapi.testclient import TestClient

from theoremgate.api import create_app
from theoremgate.config import Settings
from theoremgate.service import TheoremGateService
from theoremgate.store import Store, TheoremGateError


def make_service(tmp_path):
    settings = Settings(
        db_path=tmp_path / "provenance.db",
        tokens=[
            {
                "token_sha256": hashlib.sha256(b"synthetic-provenance-token-for-tests").hexdigest(),
                "actor": "admin",
                "teams": ["alpha"],
                "role": "admin",
            }
        ],
        repositories={"demo": {"required_checks": ["pytest"]}},
    )
    return settings, TheoremGateService(settings, Store(settings.db_path))


ADMIN = {"actor": "admin", "teams": ["alpha"], "role": "admin", "kind": "human"}


def provenance(**changes):
    return {
        "source_url": "https://reference.example.test/record",
        "source_version": "2026.09",
        "owner": "architecture",
        "repositories": ["demo"],
        **changes,
    }


def document(title="Synthetic knowledge", provenance_value=None, **changes):
    return {
        "title": title,
        "kind": "decision",
        "content": "Synthetic record only.",
        "status": "draft",
        **({"provenance": provenance_value} if provenance_value is not None else {}),
        **changes,
    }


def catalog(name="Synthetic catalog", **changes):
    return {"name": name, "kind": "service", "status": "draft", **changes}


@pytest.mark.parametrize(
    "bad",
    [
        {"source_url": "https://reference.example.test", "unexpected": "field"},
        provenance(source_url="http://reference.example.test/record"),
        provenance(source_url="https://user@reference.example.test/record"),
        provenance(source_url="https://reference.example.test/with space"),
        provenance(repositories=["unknown"]),
        provenance(next_review_at=True),
        provenance(
            reuse=[
                {
                    "repository_url": "https://repo.example.test",
                    "revision": "a" * 40,
                    "paths": ["../secret"],
                    "concept": "reuse",
                    "limitations": "synthetic",
                }
            ]
        ),
    ],
)
def test_service_rejects_malformed_provenance_and_unknown_fields(tmp_path, bad):
    _, service = make_service(tmp_path)
    with pytest.raises(TheoremGateError) as error:
        service.save_knowledge(ADMIN, "alpha", document(provenance_value=bad))
    assert error.value.status == 422


def test_provenance_dangling_and_two_node_cycle_are_transactional(tmp_path):
    _, service = make_service(tmp_path)
    first = service.save_knowledge(ADMIN, "alpha", document("first"))
    with pytest.raises(TheoremGateError) as error:
        service.save_knowledge(
            ADMIN,
            "alpha",
            document("missing", provenance(supersedes=["knowledge-missing"])),
        )
    assert error.value.code == "invalid_provenance"
    second = service.save_knowledge(
        ADMIN, "alpha", document("second", provenance(supersedes=[first["id"]]))
    )
    with pytest.raises(TheoremGateError) as error:
        service.save_knowledge(
            ADMIN,
            "alpha",
            document("first", provenance(supersedes=[second["id"]])),
            first["id"],
            first["version"],
        )
    assert error.value.code == "invalid_provenance"


def test_catalog_relationships_require_registered_org_published_knowledge(tmp_path):
    _, service = make_service(tmp_path)
    private = service.save_knowledge(ADMIN, "alpha", document("private"))
    published = service.save_knowledge(
        ADMIN,
        "alpha",
        document("published", visibility="org", status="published"),
    )
    org_draft = service.save_knowledge(ADMIN, "alpha", document("org draft", visibility="org"))
    for relationships in (
        {"repositories": ["unknown"]},
        {"knowledge": ["knowledge-missing"]},
        {"knowledge": [private["id"]]},
        {"knowledge": [org_draft["id"]]},
    ):
        with pytest.raises(TheoremGateError) as error:
            service.save_catalog_entry(ADMIN, "alpha", catalog(relationships=relationships))
        assert error.value.status == 422
    saved = service.save_catalog_entry(
        ADMIN,
        "alpha",
        catalog(relationships={"repositories": ["demo"], "knowledge": [published["id"]]}),
    )
    assert saved["relationships"]["knowledge"] == [published["id"]]


def test_catalog_dependency_cycle_and_restart_are_rejected(tmp_path):
    settings, service = make_service(tmp_path)
    first = service.save_catalog_entry(ADMIN, "alpha", catalog("first"))
    second = service.save_catalog_entry(
        ADMIN,
        "alpha",
        catalog("second", relationships={"dependencies": [first["id"]]}),
    )
    with pytest.raises(TheoremGateError) as error:
        service.save_catalog_entry(
            ADMIN,
            "alpha",
            catalog("first", relationships={"dependencies": [second["id"]]}),
            first["id"],
            first["version"],
        )
    assert error.value.code == "invalid_catalog_relationships"
    with pytest.raises(TheoremGateError) as error:
        service.save_catalog_entry(
            ADMIN,
            "alpha",
            catalog("second", relationships={"dependencies": [second["id"]]}),
            second["id"],
            second["version"],
        )
    assert error.value.code == "invalid_catalog_relationships"
    restarted = TheoremGateService(settings, Store(settings.db_path))
    assert restarted.get_catalog_entry(ADMIN, second["id"])["relationships"]["dependencies"] == [
        first["id"]
    ]


def test_store_rejects_unknown_catalog_content_with_422(tmp_path):
    _, service = make_service(tmp_path)
    with pytest.raises(TheoremGateError) as error:
        service.save_catalog_entry(ADMIN, "alpha", catalog(unexpected="field"))
    assert error.value.status == 422


def test_api_null_defaults_support_catalog_links_and_provenance_cycles(tmp_path):
    settings, _ = make_service(tmp_path)
    headers = {"Authorization": "Bearer synthetic-provenance-token-for-tests"}
    with TestClient(create_app(settings)) as client:
        first = client.post("/v1/teams/alpha/knowledge", headers=headers, json=document("first"))
        assert first.status_code == 201
        second = client.post(
            "/v1/teams/alpha/knowledge",
            headers=headers,
            json=document("second", provenance_value=provenance(supersedes=[first.json()["id"]])),
        )
        assert second.status_code == 201
        cycle = client.post(
            f"/v1/teams/alpha/knowledge/{first.json()['id']}",
            headers=headers,
            json={
                **document(
                    "first",
                    provenance_value=provenance(supersedes=[second.json()["id"]]),
                ),
                "expected_version": first.json()["version"],
            },
        )
        assert cycle.status_code == 422

        root = client.post("/v1/catalog", headers=headers, json=catalog("root", owner_team="alpha"))
        assert root.status_code == 201
        linked = client.post(
            "/v1/catalog",
            headers=headers,
            json=catalog(
                "linked",
                owner_team="alpha",
                relationships={"dependencies": [root.json()["id"]]},
            ),
        )
        assert linked.status_code == 201
