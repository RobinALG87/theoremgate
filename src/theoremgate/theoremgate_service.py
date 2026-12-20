"""Deterministic, bounded context compilation over one Store snapshot."""

import json
import re
from typing import Any

from .profiles import environment_digest
from .store import TheoremGateError
from .theoremgate_models import CONTEXT_LIMIT, canonical, digest
from .theoremgate_store import TheoremGateStore

SOURCE_CAP = 200
OMISSION_ID_CAP = 32
REVISION = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})$")


def _markdown_text(value):
    """Render reference text literally; context never emits executable HTML."""
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def context_markdown(packet):
    """Export a compiled packet as plain Markdown with curated references quoted."""
    task = packet["task"]
    lines = [
        f"# Context: {_markdown_text(task['id'])}",
        "",
        f"Repository: `{_markdown_text(task['repository'])}`",
        f"Base revision: `{_markdown_text(task['base_revision'])}`",
        "",
        "## Mandatory guidance",
        _markdown_text(packet["mandatory"].get("guidance") or "No additional guidance."),
    ]
    if task.get("acceptance"):
        lines.extend(["", "## Acceptance criteria"])
        lines.extend(f"- {_markdown_text(item)}" for item in task["acceptance"])
    lines.extend(["", "## Curated knowledge"])
    for source in packet.get("knowledge", []):
        lines.append(
            f"### {_markdown_text(source.get('title', source['id']))} "
            f"(`{_markdown_text(source['id'])}` v{source.get('version')})"
        )
        if source.get("redacted"):
            lines.append("Reference unavailable in the current source state.")
        else:
            lines.extend(
                "> " + _markdown_text(line) for line in str(source.get("content", "")).splitlines()
            )
    if not packet.get("knowledge"):
        lines.append("No applicable published knowledge was selected.")
    lines.extend(["", "## Context status"])
    lines.append(f"Digest: `{_markdown_text(packet.get('recorded_digest', packet['digest']))}`")
    lines.append(f"Budget: {packet['budget']['limit']} {packet['budget']['unit']}")
    if packet.get("warnings"):
        lines.extend(f"- Warning: `{_markdown_text(warning)}`" for warning in packet["warnings"])
    return "\n".join(lines) + "\n"


class ContextService:
    """Compile reference material only; this object grants no work authority."""

    def __init__(self, store, repositories, definition_of_done=None, work_item_reader=None):
        self.store = store
        self.repositories = repositories
        self.definition_of_done = definition_of_done or []
        self.receipts = TheoremGateStore(store)
        self.work_item_reader = work_item_reader

    def _policy(self, task, team):
        if hasattr(self.repositories, "repository_policy"):
            repositories = self.repositories.repositories
            return (
                self.repositories.repository_policy(task["repository"], team)
                if task["repository"] in repositories
                else None
            )
        return self.repositories.get(task["repository"])

    @staticmethod
    def _visible(document, team):
        return document.get("visibility", "team") == "org" or document.get("team") == team

    @staticmethod
    def _source(item):
        return {
            "id": item["id"],
            "version": item["version"],
            "digest": digest(item.get("content", "")),
        }

    @staticmethod
    def _task_material(task):
        return {
            key: task.get(key)
            for key in (
                "id",
                "repository",
                "base_revision",
                "acceptance",
                "required_checks",
                "test_checks",
            )
        }

    def _catalog(self, conn, repository, warnings):
        roots = conn.execute(
            "SELECT body FROM catalog WHERE json_extract(body,'$.status')='active' "
            "AND EXISTS (SELECT 1 FROM json_each(json_extract(body,'$.relationships.repositories')) WHERE value=?) "
            "ORDER BY id LIMIT ?",
            (repository, SOURCE_CAP + 1),
        ).fetchall()
        if len(roots) > SOURCE_CAP:
            warnings.append("catalog_enumeration_cap_reached")
        selected: list[dict[str, Any]] = []
        explicit_knowledge: list[str] = []
        seen: set[str] = set()

        def load(entry_id):
            row = conn.execute("SELECT body FROM catalog WHERE id=?", (entry_id,)).fetchone()
            return json.loads(row["body"]) if row else None

        def add(entry, reason):
            if entry is None:
                warnings.append("catalog_dependency_missing")
                return
            if entry["id"] in seen:
                return
            if entry.get("status") != "active":
                warnings.append("catalog_dependency_inactive:" + entry["id"])
                return
            if len(selected) >= SOURCE_CAP:
                warnings.append("catalog_enumeration_cap_reached")
                return
            seen.add(entry["id"])
            selected.append(
                {
                    "id": entry["id"],
                    "version": entry["version"],
                    "digest": digest(entry),
                    "name": entry.get("name", ""),
                    "kind": entry.get("kind"),
                    "reason": reason,
                }
            )
            relationships = entry.get("relationships") or {}
            explicit_knowledge.extend(relationships.get("knowledge", []))
            for dependency in relationships.get("dependencies", []):
                add(load(dependency), "catalog_dependency")

        for row in roots[:SOURCE_CAP]:
            add(json.loads(row["body"]), "catalog_repository_link")
        explicit_knowledge = list(dict.fromkeys(explicit_knowledge))
        omitted = explicit_knowledge[SOURCE_CAP:]
        if omitted:
            warnings.append("catalog_knowledge_enumeration_cap_reached")
        return selected, explicit_knowledge[:SOURCE_CAP], self._omissions(omitted)

    def _knowledge(self, conn, team, repository, explicit_ids, warnings):
        explicit_ids = list(dict.fromkeys(explicit_ids))
        if len(explicit_ids) > SOURCE_CAP:
            warnings.append("catalog_knowledge_enumeration_cap_reached")
            explicit_ids = explicit_ids[:SOURCE_CAP]
        explicit_rows = []
        if explicit_ids:
            # JSON_EACH keeps the SQL static while bound values supply the IDs.
            explicit_rows = conn.execute(
                "SELECT body FROM knowledge WHERE id IN (SELECT value FROM json_each(?)) "
                "AND (team=? OR json_extract(body,'$.visibility')='org')",
                (json.dumps(explicit_ids), team),
            ).fetchall()
        explicit = {json.loads(row["body"])["id"]: json.loads(row["body"]) for row in explicit_rows}
        selected, selected_ids = [], set()

        def add(document, reason):
            if (
                document is None
                or document["id"] in selected_ids
                or document.get("status") != "published"
                or not self._visible(document, team)
            ):
                return
            selected_ids.add(document["id"])
            provenance = document.get("provenance")
            if not provenance:
                warnings.append("knowledge_missing_provenance:" + document["id"])
            elif (
                provenance.get("next_review_at")
                and provenance["next_review_at"] <= self.store.clock()
            ):
                warnings.append("knowledge_stale:" + document["id"])
            if provenance and provenance.get("conflicts_with"):
                warnings.append("knowledge_conflict:" + document["id"])
            selected.append(
                {
                    **self._source(document),
                    "title": document["title"],
                    "content": document["content"],
                    "reason": reason,
                    "provenance": provenance,
                }
            )

        for document_id in explicit_ids:
            document = explicit.get(document_id)
            if (
                document is None
                or document.get("visibility") != "org"
                or document.get("status") != "published"
            ):
                warnings.append("catalog_knowledge_unavailable:" + document_id)
            else:
                add(document, "catalog_knowledge_link")
        remaining = max(0, SOURCE_CAP - len(selected))
        applicable_rows = conn.execute(
            "SELECT body FROM knowledge WHERE (team=? OR json_extract(body,'$.visibility')='org') "
            "AND json_extract(body,'$.status')='published' "
            "AND EXISTS (SELECT 1 FROM json_each(json_extract(body,'$.provenance.repositories')) WHERE value=?) "
            "ORDER BY id LIMIT ?",
            (team, repository, remaining + 1),
        ).fetchall()
        if len(applicable_rows) > remaining:
            warnings.append("knowledge_enumeration_cap_reached")
        applicable = [json.loads(row["body"]) for row in applicable_rows[:remaining]]
        for document in applicable:
            add(document, "repository_applicability")
        remaining = max(0, SOURCE_CAP - len(selected))
        legacy_rows = conn.execute(
            "SELECT body FROM knowledge WHERE (team=? OR json_extract(body,'$.visibility')='org') "
            "AND json_extract(body,'$.status')='published' "
            "AND (json_type(body,'$.provenance') IS NULL OR json_type(body,'$.provenance')='null') "
            "ORDER BY id LIMIT ?",
            (team, remaining + 1),
        ).fetchall()
        if len(legacy_rows) > remaining:
            warnings.append("knowledge_enumeration_cap_reached")
        documents = applicable + [json.loads(row["body"]) for row in legacy_rows[:remaining]]
        for document in documents:
            if document.get("provenance") is None:
                add(document, "legacy_published_reference")
        superseded = {
            item
            for document in documents
            for item in (document.get("provenance") or {}).get("supersedes", [])
        }
        for item in selected:
            if item["id"] in superseded:
                warnings.append("knowledge_superseded:" + item["id"])
        return selected

    @staticmethod
    def _handover(conn, team, task_id):
        row = conn.execute(
            "SELECT body FROM handovers WHERE team=? AND task_id=? ORDER BY rowid DESC LIMIT 1",
            (team, task_id),
        ).fetchone()
        if row is None:
            return None
        handover = json.loads(row["body"])
        return {
            key: handover.get(key)
            for key in (
                "id",
                "context_id",
                "revision",
                "recovery_url",
                "next_action",
                "environment_digest",
            )
        }

    @staticmethod
    def _omissions(items):
        return {
            "count": len(items),
            "ids": [
                item if isinstance(item, str) else item["id"] for item in items[:OMISSION_ID_CAP]
            ],
            "overflow": max(0, len(items) - OMISSION_ID_CAP),
        }

    @staticmethod
    def _semantic(packet):
        return {
            "task": {
                key: packet["task"].get(key)
                for key in (
                    "id",
                    "repository",
                    "base_revision",
                    "acceptance",
                    "required_checks",
                    "test_checks",
                )
            },
            "mandatory": packet["mandatory"],
            "environment": packet["environment"],
            "components": packet["components"],
            "source_omissions": packet["source_omissions"],
            "work_item": {
                key: packet["work_item"].get(key)
                for key in (
                    "work_item_url",
                    "id",
                    "rev",
                    "title",
                    "state",
                    "freshness",
                    "error",
                )
            },
            "knowledge_sources": [
                {key: item.get(key) for key in ("id", "version", "digest", "reason")}
                for item in packet["knowledge"]
            ],
        }

    @staticmethod
    def _receipt_digest(packet):
        """Hash recorded content, never current warning or receipt annotations."""
        return digest(
            {
                key: value
                for key, value in packet.items()
                if key not in {"id", "created_at", "digest", "semantic_signature", "warnings"}
            }
        )

    @staticmethod
    def _encoded_size(packet):
        """Budget the persisted receipt and the fixed safe-read annotations."""
        return len(
            canonical(
                {
                    **packet,
                    "id": "context-" + "0" * 32,
                    "created_at": 9999999999.999999,
                    "recorded_digest": "0" * 64,
                    "redacted": False,
                }
            )
        )

    def _fit(self, packet, optional):
        included: list[dict[str, Any]] = []
        omitted: list[dict[str, Any]] = []
        for index, item in enumerate(optional):
            trial_omitted = [*omitted, *optional[index + 1 :]]
            trial = {
                **packet,
                "knowledge": [*included, item],
                "budget": {
                    **packet["budget"],
                    "omissions": self._omissions(trial_omitted),
                },
            }
            if self._encoded_size(trial) <= CONTEXT_LIMIT:
                included.append(item)
            else:
                omitted.append(item)
        packet["knowledge"] = included
        packet["budget"]["omissions"] = self._omissions(omitted)
        if self._encoded_size(packet) > CONTEXT_LIMIT:
            raise TheoremGateError(422, "context_budget_exceeded")
        return packet

    def _packet(self, conn, team, task_id, collect=None):
        """Compile one packet; ``collect`` receives sources before budget pruning."""
        task = self.store._fetch(conn, team, task_id)[1]
        policy, warnings = self._policy(task, team), []
        if policy is None:
            policy = {}
            warnings.append("repository_policy_missing")
        components, explicit_ids, source_omissions = self._catalog(
            conn, task["repository"], warnings
        )
        work_item = (
            self.work_item_reader(conn, task)
            if self.work_item_reader
            else {"freshness": "unavailable", "error": "not_configured"}
        )
        knowledge = self._knowledge(conn, team, task["repository"], explicit_ids, warnings)
        if collect is not None:
            # Mandatory inputs are enumerated independently of display budgeting.
            collect.update(
                components=list(components), knowledge=list(knowledge), warnings=list(warnings)
            )
        environment = policy.get("environment")
        packet = {
            "task": {
                **self._task_material(task),
                "version": task["version"],
                "revision": task.get("revision"),
            },
            "task_version": task["version"],
            "mandatory": {
                "guidance": policy.get("guidance", ""),
                "definition_of_done": self.definition_of_done,
                "required_checks": task.get("required_checks", []),
            },
            "environment": {
                "profile": environment,
                "digest": environment_digest(environment) if environment else None,
            },
            "components": components,
            "source_omissions": source_omissions,
            "work_item": work_item,
            "knowledge": [],
            "latest_handover": self._handover(conn, team, task_id),
            "warnings": sorted(set(warnings)),
            "budget": {
                "unit": "characters",
                "limit": CONTEXT_LIMIT,
                "omissions": self._omissions([]),
            },
            # Reserve the fixed digest fields while fitting optional material.
            "semantic_signature": "0" * 64,
            "digest": "0" * 64,
        }
        if self._encoded_size(packet) > CONTEXT_LIMIT:
            raise TheoremGateError(422, "context_budget_exceeded")
        packet = self._fit(packet, knowledge)
        packet["warnings"] = sorted(set(packet["warnings"]))
        packet["semantic_signature"] = digest(self._semantic(packet))
        packet["digest"] = self._receipt_digest(packet)
        return packet

    def context(self, team, task_id, persist=False):
        with self.store._connection(write=persist) as conn:
            if not persist:
                conn.execute("BEGIN")
            packet = self._packet(conn, team, task_id)
            if persist:
                packet = self.receipts.save(
                    conn, team, task_id, {**packet, "created_at": self.store.clock()}
                )
            return packet

    def history(self, team, task_id):
        with self.store._connection() as conn:
            conn.execute("BEGIN")
            self.store._fetch(conn, team, task_id)
            return self.receipts.history(conn, team, task_id)

    def _redact(self, conn, team, receipt):
        response, warnings, redacted, visible = (
            json.loads(json.dumps(receipt)),
            [],
            False,
            [],
        )
        for source in receipt.get("knowledge", []):
            row = conn.execute("SELECT body FROM knowledge WHERE id=?", (source["id"],)).fetchone()
            current = json.loads(row["body"]) if row else None
            valid = (
                current
                and current.get("status") == "published"
                and self._visible(current, team)
                and current.get("version") == source.get("version")
                and digest(current.get("content", "")) == source.get("digest")
            )
            if valid:
                visible.append(source)
            else:
                redacted = True
                visible.append(
                    {key: source.get(key) for key in ("id", "version", "digest", "reason")}
                    | {"redacted": True}
                )
                warnings.append("knowledge_unavailable:" + source["id"])
                warnings.append("knowledge_unavailable")
        response["knowledge"] = visible
        components = []
        for source in receipt.get("components", []):
            row = conn.execute("SELECT body FROM catalog WHERE id=?", (source["id"],)).fetchone()
            current = json.loads(row["body"]) if row else None
            valid = (
                current
                and current.get("status") == "active"
                and current.get("version") == source.get("version")
                and digest(current) == source.get("digest")
            )
            if valid:
                components.append(source)
            else:
                redacted = True
                components.append(
                    {
                        key: source.get(key)
                        for key in ("id", "version", "digest", "name", "kind", "reason")
                    }
                    | {"redacted": True}
                )
                warnings.extend(["catalog_unavailable", "catalog_unavailable:" + source["id"]])
        response["components"] = components
        response["recorded_digest"] = receipt["digest"]
        response["redacted"] = redacted
        response["warnings"] = sorted(set(response.get("warnings", []) + warnings))
        return response

    def get(self, team, task_id, context_id):
        with self.store._connection() as conn:
            conn.execute("BEGIN")
            receipt = self.receipts.get(conn, team, task_id, context_id)
            if receipt is None:
                raise TheoremGateError(404, "context_not_found")
            response = self._redact(conn, team, receipt)
            current = self._packet(conn, team, task_id)
            recorded_handover = receipt.get("latest_handover")
            current_handover = current.get("latest_handover")
            response["current_handover"] = current_handover
            if (
                recorded_handover
                and current_handover
                and recorded_handover.get("id") != current_handover.get("id")
            ):
                response["warnings"] = sorted(
                    set(response["warnings"] + ["recovery_reference_changed"])
                )
            changed = receipt.get("semantic_signature") != current["semantic_signature"]
            response["stale"] = changed or response["redacted"]
            if changed:
                response["warnings"] = sorted(
                    set(response["warnings"] + ["context_inputs_changed"])
                )
            response["warnings"] = sorted(set(response["warnings"] + current["warnings"]))
            return response

    def resume(self, team, task_id, observed_revision):
        if not isinstance(observed_revision, str) or not REVISION.fullmatch(observed_revision):
            raise TheoremGateError(422, "invalid_observed_revision")
        with self.store._connection() as conn:
            conn.execute("BEGIN")
            self.store._fetch(conn, team, task_id)
            handover, warnings = self._handover(conn, team, task_id), []
            receipt = None
            if handover is None or not handover.get("context_id"):
                warnings.append("context_unavailable")
            else:
                receipt = self.receipts.get(conn, team, task_id, handover["context_id"])
                if receipt is None:
                    warnings.append("context_unavailable")
            if handover is None:
                warnings.append("handover_unavailable")
            elif observed_revision != handover.get("revision"):
                warnings.append("observed_revision_differs")
            current = self._packet(conn, team, task_id)
            warnings.extend(current["warnings"])
            if (
                handover
                and handover.get("environment_digest")
                and handover["environment_digest"] != current["environment"].get("digest")
            ):
                warnings.append("handover_environment_differs")
            if receipt is not None:
                saved = self._redact(conn, team, receipt)
                if saved["redacted"]:
                    warnings.append("context_sources_stale")
                if receipt.get("semantic_signature") != current["semantic_signature"]:
                    warnings.append("context_inputs_changed")
            if not current["environment"].get("digest"):
                warnings.append("environment_missing")
            return {
                "ready": not warnings,
                "assessment_only": True,
                "warnings": sorted(set(warnings)),
                "next_action": handover.get("next_action")
                if handover
                else "Read current context and claim separately.",
                "recovery_url": handover.get("recovery_url") if handover else None,
            }
