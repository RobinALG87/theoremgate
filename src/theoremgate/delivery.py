"""Durable, metadata-only shared delivery changes.

This module deliberately stores no product source, deployment state, or release
authority.  The service layer supplies all task-derived status.
"""

import hashlib
import json
import re
import uuid
from urllib.parse import urlparse

from .store import TheoremGateError

REVISION = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})$")
PRODUCTS = {"legacy", "current", "shared"}
DISPOSITIONS = {"required", "not_applicable", "deferred"}
CONSUMPTIONS = {"package", "service", "adapter", "code_port"}


def target_key(target: dict) -> str:
    """Return the stable identity of a delivery target."""
    return ":".join((target["product"], target["repository"], target["supported_version"]))


def _https(value: object, code: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 500
        or "\\" in value
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise TheoremGateError(422, code)
    try:
        parsed = urlparse(value)
        _ = parsed.port
    except ValueError as exc:
        raise TheoremGateError(422, code) from exc
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or "@" in parsed.netloc
        or parsed.username
        or parsed.password
    ):
        raise TheoremGateError(422, code)
    return value


def _text(value: object, code: str, maximum: int) -> str:
    if not isinstance(value, str) or not (value := value.strip()) or len(value) > maximum:
        raise TheoremGateError(422, code)
    return value


def normalize_content(content: object, repositories: set[str]) -> dict:
    """Strictly normalize user-editable fields; authority arrives elsewhere."""
    if not isinstance(content, dict) or set(content) - {"title", "owner", "targets"}:
        raise TheoremGateError(422, "invalid_change")
    title = _text(content.get("title"), "invalid_change", 200)
    owner = _text(content.get("owner"), "invalid_change", 80)
    targets = content.get("targets")
    if not isinstance(targets, list) or not 1 <= len(targets) <= 32:
        raise TheoremGateError(422, "invalid_targets")
    normalized, seen = [], set()
    allowed = {
        "product",
        "repository",
        "disposition",
        "reason",
        "task_id",
        "consumption",
        "supported_version",
        "release_reference",
    }
    for raw in targets:
        if not isinstance(raw, dict) or set(raw) - allowed:
            raise TheoremGateError(422, "invalid_target")
        product = raw.get("product")
        repository = raw.get("repository")
        disposition = raw.get("disposition")
        if (
            not isinstance(product, str)
            or product not in PRODUCTS
            or not isinstance(repository, str)
            or repository not in repositories
        ):
            raise TheoremGateError(422, "repository_not_registered")
        if not isinstance(disposition, str) or disposition not in DISPOSITIONS:
            raise TheoremGateError(422, "invalid_target")
        supported_version = raw.get("supported_version", "current")
        if (
            not isinstance(supported_version, str)
            or not (supported_version := supported_version.strip())
            or len(supported_version) > 80
        ):
            raise TheoremGateError(422, "invalid_target")
        consumption = raw.get("consumption", "adapter")
        target = {
            "product": product,
            "repository": repository,
            "disposition": disposition,
            "consumption": consumption,
            "supported_version": supported_version,
        }
        if not isinstance(consumption, str) or target["consumption"] not in CONSUMPTIONS:
            raise TheoremGateError(422, "invalid_target")
        reason = raw.get("reason")
        if disposition == "required":
            if reason is not None:
                raise TheoremGateError(422, "invalid_target")
        else:
            target["reason"] = _text(reason, "disposition_reason_required", 1000)
        task_id = raw.get("task_id")
        if task_id is not None:
            target["task_id"] = _text(task_id, "invalid_target", 120)
        if raw.get("release_reference") is not None:
            target["release_reference"] = _https(
                raw["release_reference"], "invalid_release_reference"
            )
        key = target_key(target)
        if key in seen:
            raise TheoremGateError(422, "duplicate_target")
        seen.add(key)
        normalized.append(target)
    return {"title": title, "owner": owner, "targets": normalized}


def fingerprint(target: dict, task: dict | None) -> str:
    """Bind an attestation to target configuration and current linked-task state."""
    material = {
        "target": target,
        "task_revision": task.get("revision") if task else None,
        "attempt_no": task.get("current_attempt_no") if task else None,
        "required_checks": task.get("required_checks") if task else None,
        "test_checks": task.get("test_checks") if task else None,
        "acceptance": task.get("acceptance") if task else None,
    }
    return hashlib.sha256(
        json.dumps(material, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class DeliveryStore:
    def __init__(self, store):
        self.store = store
        with store._connection(write=True) as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS delivery_changes (id TEXT PRIMARY KEY, team TEXT NOT NULL, body TEXT NOT NULL, version INTEGER NOT NULL, UNIQUE(team, id))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS delivery_change_history (id TEXT NOT NULL, team TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(team, id, version))"
            )

    def list_changes(self, team):
        with self.store._connection() as conn:
            rows = conn.execute(
                "SELECT body FROM delivery_changes WHERE team=? ORDER BY rowid DESC",
                (team,),
            ).fetchall()
        return {"items": [json.loads(row["body"]) for row in rows]}

    def get_change(self, team, change_id):
        with self.store._connection() as conn:
            row = conn.execute(
                "SELECT body FROM delivery_changes WHERE team=? AND id=?",
                (team, change_id),
            ).fetchone()
        if row is None:
            raise TheoremGateError(404, "change_not_found")
        return json.loads(row["body"])

    def change_history(self, team, change_id):
        self.get_change(team, change_id)
        with self.store._connection() as conn:
            rows = conn.execute(
                "SELECT body FROM delivery_change_history WHERE team=? AND id=? ORDER BY version DESC",
                (team, change_id),
            ).fetchall()
        return {"items": [json.loads(row["body"]) for row in rows]}

    def snapshot(self, team, change_id):
        """Read a change and all linked task projections on one SQLite snapshot."""
        with self.store._connection() as conn:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT body FROM delivery_changes WHERE team=? AND id=?",
                (team, change_id),
            ).fetchone()
            if row is None:
                raise TheoremGateError(404, "change_not_found")
            value = json.loads(row["body"])
            tasks = {}
            for target in value["targets"]:
                if target.get("task_id"):
                    tasks[target["task_id"]] = self.store._fetch(conn, team, target["task_id"])[1]
            return value, tasks

    def save_change(self, team, actor, content, change_id=None, expected_version=None):
        if expected_version is not None and (
            not isinstance(expected_version, int)
            or isinstance(expected_version, bool)
            or expected_version < 1
        ):
            raise TheoremGateError(422, "invalid_expected_version")
        with self.store._connection(write=True) as conn:
            version, proofs = 1, []
            created_at = self.store.clock()
            if change_id is not None:
                row = conn.execute(
                    "SELECT body FROM delivery_changes WHERE team=? AND id=?",
                    (team, change_id),
                ).fetchone()
                if row is None:
                    raise TheoremGateError(404, "change_not_found")
                previous = json.loads(row["body"])
                if expected_version != previous["version"]:
                    raise TheoremGateError(409, "stale_version")
                version, proofs = previous["version"] + 1, previous.get("proofs", [])
                created_at = previous["created_at"]
            elif expected_version is not None:
                raise TheoremGateError(422, "expected_version_not_allowed")
            else:
                change_id = "change-" + uuid.uuid4().hex
            value = {
                **content,
                "id": change_id,
                "team": team,
                "version": version,
                "actor": actor,
                "proofs": proofs,
                "release_authorized": False,
                "created_at": created_at,
                "updated_at": self.store.clock(),
            }
            encoded = json.dumps(value, sort_keys=True)
            conn.execute(
                "INSERT INTO delivery_changes(id,team,body,version) VALUES(?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET body=excluded.body, version=excluded.version",
                (change_id, team, encoded, version),
            )
            conn.execute(
                "INSERT INTO delivery_change_history(id,team,version,body) VALUES(?,?,?,?)",
                (change_id, team, version, encoded),
            )
            return value

    def add_proof(self, team, actor, change_id, expected_version, proof):
        if (
            not isinstance(expected_version, int)
            or isinstance(expected_version, bool)
            or expected_version < 1
        ):
            raise TheoremGateError(422, "invalid_expected_version")
        with self.store._connection(write=True) as conn:
            row = conn.execute(
                "SELECT body FROM delivery_changes WHERE team=? AND id=?",
                (team, change_id),
            ).fetchone()
            if row is None:
                raise TheoremGateError(404, "change_not_found")
            value = json.loads(row["body"])
            if value["version"] != expected_version:
                raise TheoremGateError(409, "stale_version")
            if callable(proof):
                proof = proof(value, conn)
            value["version"] += 1
            value["actor"] = actor
            value["updated_at"] = self.store.clock()
            value.setdefault("proofs", []).append(proof)
            value["release_authorized"] = False
            encoded = json.dumps(value, sort_keys=True)
            conn.execute(
                "UPDATE delivery_changes SET body=?, version=? WHERE id=?",
                (encoded, value["version"], change_id),
            )
            conn.execute(
                "INSERT INTO delivery_change_history(id,team,version,body) VALUES(?,?,?,?)",
                (change_id, team, value["version"], encoded),
            )
            return value
