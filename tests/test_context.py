import json

import pytest
from test_service import create, headers

from theoremgate.profiles import environment_digest
from theoremgate.service import TheoremGateService
from theoremgate.store import Store, TheoremGateError
from theoremgate.theoremgate_service import ContextService, context_markdown

SHA = "a" * 40
REVISION = "b" * 40


def profile(version="1"):
    return {
        "id": "synthetic-windows",
        "version": version,
        "os": "windows",
        "toolchain": [{"name": "dotnet", "version": "8"}],
        "build": ["dotnet build"],
        "test": ["dotnet test"],
    }


def policy(environment=None):
    return {
        "required_checks": ["pytest"],
        "guidance": "Mandatory guidance.",
        "environment": environment,
    }


def published(store, title, content, provenance=None, visibility="team"):
    body = {
        "title": title,
        "kind": "runbook",
        "content": content,
        "status": "published",
        "visibility": visibility,
    }
    if provenance is not None:
        body["provenance"] = {
            "source_url": "https://example.test/synthetic-source",
            "source_version": "v1",
            "owner": "admin",
            **provenance,
        }
    return store.save_knowledge(
        "alpha", "admin", "admin", body, repositories={"demo": {}, "other": {}}
    )


def save_handover(store, task, context_id, release_claim=True, environment=None):
    claim = store.claim_task("alpha", task["id"], "alice", task["version"])
    return store.save_handover(
        "alpha",
        task["id"],
        "alice",
        claim["version"],
        claim["lease_token"],
        {
            "revision": REVISION,
            "recovery_url": "https://example.test/synthetic/recovery",
            "completed": ["Captured synthetic context."],
            "remaining": ["Resume the synthetic task."],
            "next_action": "Read the context and claim separately.",
            "context_id": context_id,
            **({"environment_digest": environment_digest(environment)} if environment else {}),
        },
        release_claim=release_claim,
    )


def setup(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task("alpha", "Use applicable knowledge", "demo", SHA, "alice")
    store.save_knowledge(
        "alpha",
        "admin",
        "admin",
        {
            "title": "Demo guide",
            "kind": "runbook",
            "content": "Use the demo workflow.",
            "status": "published",
        },
    )
    store.save_knowledge(
        "alpha",
        "admin",
        "admin",
        {
            "title": "Unrelated title",
            "kind": "lesson",
            "content": "Never select this.",
            "status": "draft",
        },
    )
    return store, task


def test_context_is_deterministic_persisted_and_excludes_drafts(tmp_path):
    store, task = setup(tmp_path)
    theoremgate = ContextService(
        store,
        {"demo": {"required_checks": ["pytest"], "guidance": "Mandatory guidance."}},
    )
    first = theoremgate.context("alpha", task["id"], persist=True)
    second = theoremgate.context("alpha", task["id"], persist=False)
    assert first["digest"] == second["digest"]
    assert first["mandatory"]["guidance"] == "Mandatory guidance."
    assert [item["title"] for item in first["knowledge"]] == ["Demo guide"]
    assert theoremgate.history("alpha", task["id"])["items"][0]["id"] == first["id"]


def test_saved_context_redacts_withdrawn_knowledge(tmp_path):
    store, task = setup(tmp_path)
    theoremgate = ContextService(store, {"demo": {"required_checks": ["pytest"]}})
    saved = theoremgate.context("alpha", task["id"], persist=True)
    knowledge = store.list_knowledge("alpha", status="published")["items"][0]
    store.save_knowledge(
        "alpha",
        "admin",
        "admin",
        {
            "title": "Demo guide",
            "kind": "runbook",
            "content": "Withdrawn.",
            "status": "archived",
        },
        knowledge["id"],
        knowledge["version"],
    )
    read = theoremgate.get("alpha", task["id"], saved["id"])
    assert read["recorded_digest"] == saved["digest"]
    assert read["redacted"] is True
    assert "knowledge_unavailable" in read["warnings"]


def test_catalog_link_and_repository_applicability_beat_unrelated_title(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task("alpha", "Use billing process", "demo", SHA, "alice")
    linked = published(
        store,
        "Linked standard",
        "Explicitly selected through the catalog.",
        {"repositories": ["other"]},
        visibility="org",
    )
    applicable = published(
        store,
        "Demo standard",
        "Selected for demo.",
        {"repositories": ["demo"]},
    )
    published(
        store,
        "Use billing process",
        "A title match must not make this source applicable.",
        {"repositories": ["other"]},
    )
    store.save_catalog_entry(
        "admin",
        "admin",
        "alpha",
        {
            "name": "Demo service",
            "kind": "service",
            "generation": "other",
            "status": "active",
            "relationships": {
                "repositories": ["demo"],
                "dependencies": [],
                "knowledge": [linked["id"]],
            },
        },
        repositories={"demo": {}, "other": {}},
    )
    context = ContextService(store, {"demo": policy()}).context("alpha", task["id"])
    assert [(item["id"], item["reason"]) for item in context["knowledge"]] == [
        (linked["id"], "catalog_knowledge_link"),
        (applicable["id"], "repository_applicability"),
    ]


def test_resume_uses_current_handover_and_ignores_handover_task_version(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task(
        "alpha",
        "Resume synthetic work",
        "demo",
        SHA,
        "alice",
        acceptance=["Synthetic acceptance."],
    )
    theoremgate = ContextService(store, {"demo": policy(profile())}, ["Synthetic definition."])
    receipt = theoremgate.context("alpha", task["id"], persist=True)
    handover = save_handover(store, task, receipt["id"], environment=profile())
    resumed = theoremgate.resume("alpha", task["id"], REVISION)
    assert handover["context_id"] == receipt["id"]
    assert resumed["ready"] is True
    assert resumed["next_action"] == "Read the context and claim separately."
    assert resumed["assessment_only"] is True


def test_resume_rejects_changed_handover_environment(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task("alpha", "Resume environment", "demo", SHA, "alice")
    policies = {"demo": policy(profile())}
    theoremgate = ContextService(store, policies)
    receipt = theoremgate.context("alpha", task["id"], persist=True)
    save_handover(store, task, receipt["id"], environment=profile())
    policies["demo"] = policy(profile("2"))
    result = theoremgate.resume("alpha", task["id"], REVISION)
    assert result["ready"] is False
    assert "handover_environment_differs" in result["warnings"]


def test_resume_detects_material_task_profile_and_source_changes(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task("alpha", "Resume work", "demo", SHA, "alice")
    source = published(store, "Demo guide", "Initial source.", {"repositories": ["demo"]})
    policies = {"demo": policy(profile())}
    theoremgate = ContextService(store, policies)
    receipt = theoremgate.context("alpha", task["id"], persist=True)
    save_handover(store, task, receipt["id"])
    changed = store.update_details(
        "alpha",
        task["id"],
        "alice",
        store.get_task("alpha", task["id"])["version"],
        acceptance=["Changed acceptance."],
    )
    assert "context_inputs_changed" in theoremgate.resume("alpha", task["id"], REVISION)["warnings"]
    stale_read = theoremgate.get("alpha", task["id"], receipt["id"])
    assert stale_read["stale"] is True
    assert "context_inputs_changed" in stale_read["warnings"]
    # A source version change is stale too, and the recorded prose is not returned.
    store.save_knowledge(
        "alpha",
        "admin",
        "admin",
        {
            "title": "Demo guide",
            "kind": "runbook",
            "content": "Changed source.",
            "status": "published",
            "provenance": {
                "source_url": "https://example.test/synthetic-source",
                "source_version": "v2",
                "owner": "admin",
                "repositories": ["demo"],
            },
        },
        source["id"],
        source["version"],
        {"demo": {}, "other": {}},
    )
    read = theoremgate.get("alpha", task["id"], receipt["id"])
    assert read["redacted"] is True
    assert "content" not in read["knowledge"][0]
    policies["demo"] = policy(profile("2"))
    assert "context_inputs_changed" in theoremgate.resume("alpha", task["id"], REVISION)["warnings"]
    assert changed["acceptance"] == ["Changed acceptance."]


def test_budget_reports_complete_omissions_and_rejects_oversized_core(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task("alpha", "Bounded context", "demo", SHA, "alice")
    for index in range(3):
        published(
            store,
            f"Large source {index}",
            "x" * 20000,
            {"repositories": ["demo"]},
        )
    context = ContextService(store, {"demo": policy()}).context("alpha", task["id"])
    assert context["budget"]["omissions"]["count"] + len(context["knowledge"]) == 3
    assert context["budget"]["unit"] == "characters"
    with pytest.raises(TheoremGateError) as error:
        ContextService(store, {"demo": policy()}, ["x" * 50000]).context("alpha", task["id"])
    assert error.value.code == "context_budget_exceeded"


def test_context_receipts_survive_restart_and_are_team_scoped(tmp_path):
    path = tmp_path / "context.db"
    store = Store(path)
    task = store.create_task("alpha", "Persist context", "demo", SHA, "alice")
    receipt = ContextService(store, {"demo": policy()}).context("alpha", task["id"], persist=True)
    restarted = ContextService(Store(path), {"demo": policy()})
    assert restarted.history("alpha", task["id"])["items"][0]["id"] == receipt["id"]
    with pytest.raises(TheoremGateError) as error:
        restarted.get("beta", task["id"], receipt["id"])
    assert error.value.status == 404


def test_real_theoremgate_service_enforces_context_persistence_role(settings):
    store = Store(settings.db_path)
    task = store.create_task("alpha", "Service context", "demo", SHA, "alice")
    service = TheoremGateService(settings, store)
    reader = {"actor": "reader", "role": "reader", "teams": ["alpha"]}
    worker = {"actor": "alice", "role": "worker", "teams": ["alpha"]}
    assert service.context(reader, "alpha", task["id"])["task"]["id"] == task["id"]
    with pytest.raises(TheoremGateError) as error:
        service.context(reader, "alpha", task["id"], persist=True)
    assert error.value.status == 403
    assert service.context(worker, "alpha", task["id"], persist=True)["id"].startswith("context-")


def test_context_includes_snapshot_work_item_projection_and_semantic_revision(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task("alpha", "Projected work item", "demo", SHA, "alice")
    projection = {
        "work_item_url": "https://example.test/work-items/42",
        "id": 42,
        "rev": 3,
        "title": "Synthetic item",
        "state": "Active",
        "freshness": "fresh",
        "error": None,
        "observed_at": 1,
    }
    theoremgate = ContextService(
        store,
        {"demo": policy()},
        work_item_reader=lambda conn, current: dict(projection),
    )
    first = theoremgate.context("alpha", task["id"])
    projection["rev"] = 4
    second = theoremgate.context("alpha", task["id"])
    assert first["work_item"]["id"] == 42
    assert first["semantic_signature"] != second["semantic_signature"]


def test_context_markdown_quotes_curated_references_without_html(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task("alpha", "Render context", "demo", SHA, "alice")
    published(store, "Safe guide", "<script>synthetic</script>", None)
    packet = ContextService(store, {"demo": policy()}).context("alpha", task["id"])
    rendered = context_markdown(packet)
    assert "> &lt;script&gt;synthetic&lt;/script&gt;" in rendered
    assert "<script>" not in rendered
    assert "# Context:" in rendered


def test_real_api_treats_null_provenance_as_legacy(client):
    task = create(client)
    created = client.post(
        "/v1/teams/alpha/knowledge",
        headers=headers("admin"),
        json={
            "title": "Legacy null reference",
            "kind": "runbook",
            "content": "Curated legacy reference.",
            "status": "published",
            "provenance": None,
        },
    )
    assert created.status_code == 201, created.text
    context = client.get(f"/v1/teams/alpha/tasks/{task['id']}/context", headers=headers())
    assert context.status_code == 200, context.text
    selected = {item["id"]: item for item in context.json()["knowledge"]}
    assert selected[created.json()["id"]]["reason"] == "legacy_published_reference"


def test_catalog_explicit_link_cap_is_bounded_and_truthful(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task("alpha", "Bound catalog links", "demo", SHA, "alice")
    ids = [f"knowledge-synthetic-{index:03}" for index in range(224)]
    with store._connection(write=True) as conn:
        for document_id in ids:
            conn.execute(
                "INSERT INTO knowledge(id,team,body) VALUES(?,?,?)",
                (
                    document_id,
                    "alpha",
                    json.dumps(
                        {
                            "id": document_id,
                            "team": "alpha",
                            "version": 1,
                            "title": document_id,
                            "content": "Synthetic reference.",
                            "status": "published",
                            "visibility": "org",
                        }
                    ),
                ),
            )
        for index in range(7):
            group = ids[index * 32 : (index + 1) * 32]
            entry_id = f"catalog-synthetic-{index:02}"
            conn.execute(
                "INSERT INTO catalog(id,body,version) VALUES(?,?,?)",
                (
                    entry_id,
                    json.dumps(
                        {
                            "id": entry_id,
                            "version": 1,
                            "name": entry_id,
                            "kind": "service",
                            "status": "active",
                            "relationships": {
                                "repositories": ["demo"],
                                "dependencies": [],
                                "knowledge": group,
                            },
                        }
                    ),
                    1,
                ),
            )
    context = ContextService(store, {"demo": policy()}).context("alpha", task["id"])
    assert 0 < len(context["knowledge"]) <= 200
    assert context["source_omissions"] == {
        "count": 24,
        "ids": ids[200:224],
        "overflow": 0,
    }
    assert "catalog_knowledge_enumeration_cap_reached" in context["warnings"]


def test_archived_catalog_knowledge_and_new_recovery_reference_are_reported(tmp_path):
    store = Store(tmp_path / "context.db")
    task = store.create_task("alpha", "Recovery reference", "demo", SHA, "alice")
    linked = published(
        store,
        "Archived linked standard",
        "Synthetic source.",
        {"repositories": ["demo"]},
        visibility="org",
    )
    store.save_catalog_entry(
        "admin",
        "admin",
        "alpha",
        {
            "name": "Synthetic component",
            "kind": "service",
            "generation": "other",
            "status": "active",
            "relationships": {
                "repositories": ["demo"],
                "dependencies": [],
                "knowledge": [linked["id"]],
            },
        },
        repositories={"demo": {}, "other": {}},
    )
    receipt = ContextService(store, {"demo": policy()}).context("alpha", task["id"], persist=True)
    first = save_handover(store, task, receipt["id"])
    second_receipt = ContextService(store, {"demo": policy()}).context(
        "alpha", task["id"], persist=True
    )
    second = save_handover(store, store.get_task("alpha", task["id"]), second_receipt["id"])
    store.save_knowledge(
        "alpha",
        "admin",
        "admin",
        {
            "title": "Archived linked standard",
            "kind": "runbook",
            "content": "Synthetic source.",
            "status": "archived",
            "visibility": "org",
            "provenance": {
                "source_url": "https://example.test/synthetic-source",
                "source_version": "v2",
                "owner": "admin",
                "repositories": ["demo"],
            },
        },
        linked["id"],
        linked["version"],
        {"demo": {}, "other": {}},
    )
    read = ContextService(store, {"demo": policy()}).get("alpha", task["id"], second_receipt["id"])
    assert "catalog_knowledge_unavailable:" + linked["id"] in read["warnings"]
    assert "recovery_reference_changed" in read["warnings"]
    assert read["current_handover"]["id"] == second["id"]
    assert first["id"] != second["id"]
