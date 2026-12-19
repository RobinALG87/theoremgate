"""Authorised shared-delivery operations composed around ``TheoremGateService``."""

from .delivery import (
    REVISION,
    DeliveryStore,
    _https,
    fingerprint,
    normalize_content,
    target_key,
)
from .store import TheoremGateError


class DeliveryService:
    def __init__(self, theoremgate_service, store: DeliveryStore):
        self.theoremgate = theoremgate_service
        self.store = store

    def changes(self, user, team):
        self.theoremgate._member(user, team)
        return {
            "changes": [
                self._derive(*self.store.snapshot(team, change["id"]))
                for change in self.store.list_changes(team)["items"]
            ]
        }

    def change_get(self, user, team, change_id):
        self.theoremgate._member(user, team)
        return self._derive(*self.store.snapshot(team, change_id))

    def change_history(self, user, team, change_id):
        self.theoremgate._member(user, team)
        return self.store.change_history(team, change_id)

    def change_save(self, user, team, content, change_id=None, expected_version=None):
        self.theoremgate._role(user, team, {"worker", "admin"}, "delivery_editor_required")
        self.theoremgate._throttle(user)
        content = normalize_content(content, set(self.theoremgate.settings.repositories))
        self._human_owner(team, content["owner"])
        self._validate_targets(team, content["targets"])
        saved = self.store.save_change(team, user["actor"], content, change_id, expected_version)
        return self._derive(*self.store.snapshot(team, saved["id"]))

    def record_compatibility(
        self,
        user,
        team,
        change_id,
        expected_version,
        target_key_value,
        consumer_revision,
        provider_revision,
        evidence_url,
        result,
    ):
        self.theoremgate._role(user, team, {"verifier", "admin"}, "verifier_role_required")
        self.theoremgate._throttle(user)
        if user.get("kind", "human") != "human":
            raise TheoremGateError(403, "human_verifier_required")
        if (
            not isinstance(consumer_revision, str)
            or not isinstance(provider_revision, str)
            or not REVISION.fullmatch(consumer_revision)
            or not REVISION.fullmatch(provider_revision)
        ):
            raise TheoremGateError(422, "invalid_compatibility_revision")
        if not isinstance(result, str) or result not in {"passed", "failed"}:
            raise TheoremGateError(422, "invalid_compatibility_result")

        def proof(value, conn):
            target = next(
                (item for item in value["targets"] if target_key(item) == target_key_value),
                None,
            )
            if target is None:
                raise TheoremGateError(404, "target_not_found")
            task = None
            if target.get("task_id"):
                task = self.theoremgate.store._fetch(conn, team, target["task_id"])[1]
            if task is None or task.get("revision") != consumer_revision:
                raise TheoremGateError(409, "stale_consumer_revision")
            return {
                "target_key": target_key_value,
                "consumer_revision": consumer_revision,
                "provider_revision": provider_revision,
                "evidence_url": _https(evidence_url, "invalid_evidence_url"),
                "result": result,
                "actor": user["actor"],
                "at": self.theoremgate.store.clock(),
                "target_fingerprint": fingerprint(target, task),
            }

        saved = self.store.add_proof(team, user["actor"], change_id, expected_version, proof)
        return self._derive(*self.store.snapshot(team, saved["id"]))

    def _human_owner(self, team, owner):
        if self.theoremgate.settings.identity_kind(owner) != "human":
            raise TheoremGateError(422, "human_owner_required")
        record = next(
            (item for item in self.theoremgate.settings.tokens if item["actor"] == owner),
            None,
        )
        if record is None or team not in record["teams"]:
            raise TheoremGateError(422, "owner_not_in_team")

    def _validate_targets(self, team, targets):
        for target in targets:
            generation = self.theoremgate.settings.repository_policy(
                target["repository"], team
            ).get("generation", "other")
            if generation in {"legacy", "current"} and target["product"] != generation:
                raise TheoremGateError(422, "target_generation_mismatch")
            task_id = target.get("task_id")
            if task_id is None:
                continue
            task = self.theoremgate.store.get_task(team, task_id)
            if task["repository"] != target["repository"]:
                raise TheoremGateError(422, "target_repository_mismatch")

    def _derive(self, value, tasks=None):
        matrix, outstanding = [], []
        for target in value["targets"]:
            key = target_key(target)
            task = (
                tasks.get(target["task_id"])
                if tasks and target.get("task_id")
                else (
                    self.theoremgate.store.get_task(value["team"], target["task_id"])
                    if target.get("task_id")
                    else None
                )
            )
            issues = []
            if task is not None and not task.get("acceptance"):
                issues.append("acceptance_missing")
            implementation_ready = bool(
                task
                and task.get("state") == "approved"
                and task.get("review", {}).get("decision") == "approved"
                and not issues
            )
            current = fingerprint(target, task)
            applicable = next(
                (
                    proof
                    for proof in reversed(value.get("proofs", []))
                    if proof.get("target_key") == key and proof.get("target_fingerprint") == current
                ),
                None,
            )
            compatibility_ready = bool(applicable and applicable.get("result") == "passed")
            observations = [
                {**proof, "stale": proof.get("target_fingerprint") != current}
                for proof in value.get("proofs", [])
                if proof.get("target_key") == key
            ]
            row = {
                **target,
                "target_key": key,
                "implementation_ready": implementation_ready,
                "issues": issues,
                "compatibility_ready": compatibility_ready,
                "compatibility_observation": applicable,
                "compatibility_history": observations,
                "release": "reported" if target.get("release_reference") else "unknown",
                "linked_task_revision": task.get("revision") if task else None,
                "linked_task_state": task.get("state") if task else None,
                "current_attempt_no": task.get("current_attempt_no") if task else None,
            }
            matrix.append(row)
            if target["disposition"] == "deferred" or (
                target["disposition"] == "required"
                and not (implementation_ready and compatibility_ready)
            ):
                outstanding.append(key)
        return {
            **value,
            "matrix": matrix,
            "outstanding": outstanding,
            "release_authorized": False,
        }
