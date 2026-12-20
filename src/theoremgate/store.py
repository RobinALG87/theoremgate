"""A single-host transactional authority for concurrent HTTP clients.

Use one local SQLite volume. Never put this database on a network share or use it
as a multi-host database. Each operation owns a connection and transaction.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import statistics
import tempfile
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .attempts import (
    latest_attempt,
    new_handover_id,
    open_attempt,
    save_attempt,
    validate_handover_content,
)
from .theoremgate_models import validate_provenance

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")
# Tags additionally allow one namespace separator, e.g. claude:ready or gen:current.
TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*(?::[A-Za-z0-9][A-Za-z0-9_.-]*)?")
REVISION = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")

# The reserved ``claude:`` tag namespace routes work between people and AI workers.
CLAUDE_TAGS = {
    "claude:ready": "An AI worker may claim and deliver this task autonomously.",
    "claude:assist": "A person drives the task; an AI worker may claim it to help.",
    "claude:human-only": "AI workers must not claim this task.",
    "claude:review": "An AI review of the submitted revision is requested.",
}
# Exactly one routing decision per task; claude:review may accompany any of them.
ROUTING_TAGS = {"claude:ready", "claude:assist", "claude:human-only"}
NOTE_KINDS = {"progress", "question", "blocker", "handoff", "review", "system"}
REVIEW_DECISIONS = {"approved", "changes_requested"}
CLAIMABLE = {"open", "blocked"}

# Real Example Org priority taxonomy (Azure DevOps / engineering lead delivery register), oldest
# first within a priority band. Lower rank claims before higher rank.
PRIORITIES = ("P0", "P1", "P2")
PRIORITY_RANK = {value: index for index, value in enumerate(PRIORITIES)}
DEFAULT_PRIORITY = "P2"

LINK_KINDS = {"work_item", "pull_request", "pipeline_run", "other"}
MAX_LINKS = 8
MAX_ACCEPTANCE = 12

CATALOG_KINDS = {"repository", "service", "integration"}
# A catalog entry's stored status is a lifecycle state; "needs_review" is never
# stored, it is computed from ``next_review_at`` so it can never silently go stale
# the way a hand-edited internal wiki flag can.
CATALOG_STATUSES = {"draft", "active", "archived"}
GENERATIONS = {"legacy", "current", "platform", "other"}

# A hard safety valve on unbounded internal scans (next_task, metrics, pagination
# source). Self-hosted single-team-set scale; not a design target to approach.
SCAN_CAP = 20000


class TheoremGateError(Exception):
    def __init__(self, status: int, code: str):
        super().__init__(code)
        self.status = status
        self.code = code


def normalize_tags(tags):
    """Trim, drop blanks, deduplicate case-sensitively and keep first occurrence."""
    if tags is None:
        return []
    if not isinstance(tags, list) or any(not isinstance(t, str) for t in tags):
        raise TheoremGateError(422, "invalid_tags")
    result = []
    for tag in tags:
        tag = tag.strip()
        if tag and tag not in result:
            result.append(tag)
    if len(result) > 16 or any(not TAG.fullmatch(tag) or len(tag) > 80 for tag in result):
        raise TheoremGateError(422, "invalid_tags")
    for tag in result:
        if tag.startswith("claude:") and tag not in CLAUDE_TAGS:
            raise TheoremGateError(422, "invalid_claude_tag")
    if len(set(result) & ROUTING_TAGS) > 1:
        raise TheoremGateError(422, "conflicting_claude_tags")
    return result


def normalize_priority(value):
    value = value or DEFAULT_PRIORITY
    if value not in PRIORITIES:
        raise TheoremGateError(422, "invalid_priority")
    return value


def normalize_links(links):
    """HTTPS-only, typed, deduplicated by (kind, url), first occurrence kept."""
    if links is None:
        return []
    if not isinstance(links, list) or len(links) > MAX_LINKS:
        raise TheoremGateError(422, "invalid_links")
    result, seen = [], set()
    for item in links:
        if not isinstance(item, dict):
            raise TheoremGateError(422, "invalid_links")
        kind = item.get("kind")
        url = item.get("url", "")
        label = (item.get("label") or "").strip()[:120]
        if kind not in LINK_KINDS or not isinstance(url, str) or len(url) > 500:
            raise TheoremGateError(422, "invalid_links")
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname:
            raise TheoremGateError(422, "invalid_links")
        key = (kind, url)
        if key not in seen:
            seen.add(key)
            result.append({"kind": kind, "url": url, "label": label})
    return result


def normalize_acceptance(items):
    if items is None:
        return []
    if not isinstance(items, list) or len(items) > MAX_ACCEPTANCE:
        raise TheoremGateError(422, "invalid_acceptance")
    result = []
    for item in items:
        if not isinstance(item, str):
            raise TheoremGateError(422, "invalid_acceptance")
        item = item.strip()
        if item:
            if len(item) > 300:
                raise TheoremGateError(422, "invalid_acceptance")
            result.append(item)
    return result


def _fts_match(text):
    """Build a safe FTS5 MATCH expression: every whitespace token, quoted and ANDed.

    Quoting neutralises FTS5 operator syntax (``-``, ``*``, column filters) so
    arbitrary user search text can never be interpreted as a query language.
    """
    tokens = [t for t in re.split(r"\s+", text.strip()) if t]
    if not tokens:
        return None
    return " AND ".join('"' + t.replace('"', '""') + '"' for t in tokens)


def _validate_catalog(content):
    if (
        not isinstance(content.get("name"), str)
        or not content["name"].strip()
        or len(content["name"]) > 200
    ):
        raise TheoremGateError(422, "invalid_catalog")
    if content.get("kind") not in CATALOG_KINDS:
        raise TheoremGateError(422, "invalid_catalog")
    if content.get("generation", "other") not in GENERATIONS:
        raise TheoremGateError(422, "invalid_catalog")
    if content.get("status") not in CATALOG_STATUSES:
        raise TheoremGateError(422, "invalid_catalog")
    owner_team = content.get("owner_team")
    if not isinstance(owner_team, str) or not IDENTIFIER.fullmatch(owner_team):
        raise TheoremGateError(422, "invalid_catalog")
    track = content.get("track")
    if track is not None and (not isinstance(track, str) or not IDENTIFIER.fullmatch(track)):
        raise TheoremGateError(422, "invalid_catalog")
    if (
        not isinstance(content.get("description", ""), str)
        or len(content.get("description", "")) > 2000
    ):
        raise TheoremGateError(422, "invalid_catalog")
    if (
        not isinstance(content.get("source_note", ""), str)
        or len(content.get("source_note", "")) > 1000
    ):
        raise TheoremGateError(422, "invalid_catalog")
    ado = content.get("ado")
    if ado is not None:
        if not isinstance(ado, dict) or set(ado) - {
            "organization",
            "project",
            "repository_url",
        }:
            raise TheoremGateError(422, "invalid_catalog")
        url = ado.get("repository_url")
        if url is not None and urlparse(url).scheme != "https":
            raise TheoremGateError(422, "invalid_catalog")
    review = content.get("next_review_at")
    if review is not None and (isinstance(review, bool) or not isinstance(review, (int, float))):
        raise TheoremGateError(422, "invalid_catalog")
    content["tags"] = normalize_tags(content.get("tags"))
    content["links"] = normalize_links(content.get("links"))


def _validate_relationships(conn, content, entry_id, repositories):
    relationships = content.get("relationships")
    if relationships is None:
        return
    if not isinstance(relationships, dict) or set(relationships) - {
        "repositories",
        "dependencies",
        "knowledge",
    }:
        raise TheoremGateError(422, "invalid_catalog_relationships")
    values = [relationships.get(key, []) for key in ("repositories", "dependencies", "knowledge")]
    if (
        any(not isinstance(items, list) or len(items) > 32 for items in values)
        or any(not isinstance(name, str) or name not in repositories for name in values[0])
        or any(not isinstance(item, str) for items in values[1:] for item in items)
        or any(len(set(items)) != len(items) for items in values)
        or (entry_id is not None and entry_id in values[1])
    ):
        raise TheoremGateError(422, "invalid_catalog_relationships")
    dependencies, knowledge = values[1:]
    rows = conn.execute("SELECT id, body FROM catalog").fetchall()
    graph = {
        row["id"]: (json.loads(row["body"]).get("relationships") or {}).get("dependencies", [])
        for row in rows
    }
    if any(item not in graph for item in dependencies):
        raise TheoremGateError(422, "invalid_catalog_relationships")
    if entry_id is not None:
        graph[entry_id] = dependencies

    def cyclic(node, visiting, visited):
        if node in visiting:
            return True
        if node in visited:
            return False
        return any(
            cyclic(child, visiting | {node}, visited | {node}) for child in graph.get(node, [])
        )

    if entry_id is not None and cyclic(entry_id, set(), set()):
        raise TheoremGateError(422, "invalid_catalog_relationships")
    for document_id in knowledge:
        row = conn.execute("SELECT body FROM knowledge WHERE id=?", (document_id,)).fetchone()
        if row is None:
            raise TheoremGateError(422, "invalid_catalog_relationships")
        document = json.loads(row["body"])
        if document.get("status") != "published" or document.get("visibility") != "org":
            raise TheoremGateError(422, "invalid_catalog_relationships")


class Store:
    def __init__(self, path: str | Path, clock=time.time):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        # Optional server-side input eligibility gate (see input_store.InputGate).
        self.input_gate: Any = None
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY, team TEXT NOT NULL, body TEXT NOT NULL,
                    version INTEGER NOT NULL, lease_hash TEXT,
                    UNIQUE(team,id)
                );
                CREATE INDEX IF NOT EXISTS task_team ON tasks(team);
                CREATE TABLE IF NOT EXISTS idempotency (
                    team TEXT NOT NULL, actor TEXT NOT NULL, key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL, task_id TEXT NOT NULL,
                    PRIMARY KEY(team,actor,key)
                );
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, team TEXT NOT NULL,
                    task_id TEXT NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL,
                    version INTEGER NOT NULL, at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS notes (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, team TEXT NOT NULL,
                    task_id TEXT NOT NULL, actor TEXT NOT NULL, kind TEXT NOT NULL,
                    text TEXT NOT NULL, at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS note_task ON notes(team, task_id);
                CREATE TABLE IF NOT EXISTS attempts (
                    team TEXT NOT NULL, task_id TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY(team, task_id, attempt_no)
                );
                CREATE INDEX IF NOT EXISTS attempt_task
                    ON attempts(team, task_id, attempt_no);
                CREATE TABLE IF NOT EXISTS handovers (
                    id TEXT PRIMARY KEY, team TEXT NOT NULL, task_id TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL, body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS handover_task
                    ON handovers(team, task_id, id);
                CREATE TABLE IF NOT EXISTS knowledge (
                    id TEXT PRIMARY KEY, team TEXT NOT NULL, body TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS knowledge_team ON knowledge(team);
                CREATE TABLE IF NOT EXISTS knowledge_history (
                    id TEXT NOT NULL, team TEXT NOT NULL, version INTEGER NOT NULL,
                    body TEXT NOT NULL, PRIMARY KEY(team,id,version)
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
                    id UNINDEXED, team UNINDEXED, title, content,
                    tokenize='porter unicode61'
                );
                CREATE TABLE IF NOT EXISTS catalog (
                    id TEXT PRIMARY KEY, body TEXT NOT NULL, version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS catalog_history (
                    id TEXT NOT NULL, version INTEGER NOT NULL, body TEXT NOT NULL,
                    PRIMARY KEY(id, version)
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS catalog_fts USING fts5(
                    id UNINDEXED, name, description, tags,
                    tokenize='porter unicode61'
                );
                CREATE TABLE IF NOT EXISTS revoked_tokens (
                    token_sha256 TEXT PRIMARY KEY,
                    revoked_by TEXT NOT NULL,
                    revoked_at REAL NOT NULL,
                    reason TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS event_chain (
                    seq INTEGER PRIMARY KEY,
                    prev_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL,
                    body_sha256 TEXT
                );
                CREATE TABLE IF NOT EXISTS audit_baseline (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    baseline_seq INTEGER NOT NULL,
                    legacy_events INTEGER NOT NULL,
                    created_at REAL NOT NULL
                );
            """)
        self._migrate_audit_chain()

    def _migrate_audit_chain(self) -> None:
        """Add the body digest column and record an explicit legacy baseline once.

        Databases created before the audit chain (or upgraded to ``c05aae6``, which
        chained only new events from the zero hash) hold events that were never
        chained. They are recorded as an explicit, reported legacy range; the baseline
        does not prove anything about their integrity.
        """
        with self._connection(write=True) as conn:
            columns = {row["name"] for row in conn.execute("PRAGMA table_info(event_chain)")}
            if "body_sha256" not in columns:
                conn.execute("ALTER TABLE event_chain ADD COLUMN body_sha256 TEXT")
            if conn.execute("SELECT 1 FROM audit_baseline WHERE id=1").fetchone():
                return
            first_chained = conn.execute("SELECT MIN(seq) FROM event_chain").fetchone()[0]
            if first_chained is None:
                last = conn.execute("SELECT MAX(seq) FROM events").fetchone()[0]
                baseline = (last or 0) + 1
            else:
                baseline = int(first_chained)
            legacy = conn.execute(
                "SELECT COUNT(*) FROM events WHERE seq < ?", (baseline,)
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO audit_baseline(id, baseline_seq, legacy_events, created_at) "
                "VALUES(1,?,?,?)",
                (baseline, legacy, float(self.clock())),
            )

    @staticmethod
    def _canonical_path(path: Path) -> str:
        resolved = os.path.realpath(path)
        if os.name == "nt":
            for prefix in ("\\\\?\\", "//?/"):
                if resolved.startswith(prefix):
                    resolved = resolved[len(prefix) :]
                    break
        return os.path.normcase(resolved)

    def _is_live_database_file(self, candidate: Path) -> bool:
        live = [Path(str(self.path) + suffix) for suffix in ("", "-wal", "-shm", "-journal")]
        target = self._canonical_path(candidate)
        for path in live:
            if self._canonical_path(path) == target:
                return True
            try:
                if candidate.exists() and path.exists() and os.path.samefile(candidate, path):
                    return True
            except OSError:
                return True
        return False

    @contextmanager
    def _connection(self, write=False):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_size_limit=67108864")
        try:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.commit()
        except BaseException:
            if write:
                conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def _paginate(items, cursor, limit):
        limit = max(1, min(int(limit or 50), 200))
        if cursor:
            index = next((i for i, item in enumerate(items) if item["id"] == cursor), None)
            items = items[index + 1 :] if index is not None else []
        page = items[:limit]
        next_cursor = page[-1]["id"] if len(items) > limit else None
        return {"items": page, "next_cursor": next_cursor}

    # ------------------------------------------------------------------ knowledge

    def _index_knowledge(self, conn, document):
        conn.execute("DELETE FROM knowledge_fts WHERE id=?", (document["id"],))
        conn.execute(
            "INSERT INTO knowledge_fts(id,team,title,content) VALUES(?,?,?,?)",
            (document["id"], document["team"], document["title"], document["content"]),
        )

    def list_knowledge(self, team, query="", status=None, cursor=None, limit=50):
        match = _fts_match(query)
        with self._connection() as conn:
            if match:
                rows = conn.execute(
                    "SELECT k.body FROM knowledge k "
                    "JOIN knowledge_fts f ON f.id = k.id "
                    "WHERE (k.team=? OR json_extract(k.body,'$.visibility')='org') "
                    "AND (? IS NULL OR json_extract(k.body,'$.status')=?) "
                    "AND knowledge_fts MATCH ? "
                    "ORDER BY rank LIMIT ?",
                    (team, status, status, match, SCAN_CAP),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT body FROM knowledge WHERE "
                    "(team=? OR json_extract(body,'$.visibility')='org') "
                    "AND (? IS NULL OR json_extract(body,'$.status')=?) "
                    "ORDER BY json_extract(body,'$.updated_at') DESC LIMIT ?",
                    (team, status, status, SCAN_CAP),
                ).fetchall()
            documents = [json.loads(row["body"]) for row in rows]
            for document in documents:
                document["excerpt"] = document.pop("content")[:240]
            return self._paginate(documents, cursor, limit)

    def get_knowledge(self, team, document_id):
        with self._connection() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT body FROM knowledge WHERE id=?", (document_id,)).fetchone()
            if row is None:
                raise TheoremGateError(404, "knowledge_not_found")
            document = json.loads(row["body"])
            if document.get("visibility", "team") != "org" and document["team"] != team:
                raise TheoremGateError(404, "knowledge_not_found")
            document["history"] = [
                json.loads(row["body"])
                for row in conn.execute(
                    "SELECT body FROM knowledge_history WHERE team=? AND id=? ORDER BY version DESC LIMIT 100",
                    (document["team"], document_id),
                )
            ]
            return document

    def save_knowledge(
        self,
        team,
        actor,
        role,
        content,
        document_id=None,
        expected_version=None,
        repositories=None,
    ):
        if not isinstance(content, dict) or set(content) - {
            "title",
            "kind",
            "content",
            "source_note",
            "status",
            "visibility",
            "provenance",
        }:
            raise TheoremGateError(422, "invalid_knowledge")
        if (
            not isinstance(content.get("title"), str)
            or len(content["title"]) > 240
            or content.get("kind") not in {"standard", "decision", "runbook", "lesson"}
            or not isinstance(content.get("content"), str)
            or len(content["content"]) > 20000
            or not isinstance(content.get("source_note", ""), str)
            or len(content.get("source_note", "")) > 1000
            or content.get("status") not in {"draft", "published", "archived"}
        ):
            raise TheoremGateError(422, "invalid_knowledge")
        try:
            validate_provenance(content.get("provenance"), repositories or {}, document_id)
        except (TypeError, ValueError):
            raise TheoremGateError(422, "invalid_provenance") from None
        if role not in {"worker", "admin"} or (
            role != "admin" and content.get("status") != "draft"
        ):
            raise TheoremGateError(403, "knowledge_editor_required")
        if content.get("visibility", "team") not in {"team", "org"}:
            raise TheoremGateError(422, "invalid_visibility")
        if content.get("visibility") == "org" and role != "admin":
            raise TheoremGateError(403, "org_visibility_admin_required")
        if (
            not isinstance(content.get("title"), str)
            or not isinstance(content.get("content"), str)
            or not content["title"].strip()
            or not content["content"].strip()
        ):
            raise TheoremGateError(422, "blank_knowledge")
        with self._connection(write=True) as conn:
            provenance = content.get("provenance") or {}
            for related in provenance.get("supersedes", []) + provenance.get("conflicts_with", []):
                row = conn.execute(
                    "SELECT body FROM knowledge WHERE team=? AND id=?", (team, related)
                ).fetchone()
                if row is None:
                    raise TheoremGateError(422, "invalid_provenance")

            def supersedes(node, target, seen=None):
                if node == target:
                    return True
                seen = seen or set()
                if node in seen:
                    return False
                row = conn.execute(
                    "SELECT body FROM knowledge WHERE team=? AND id=?", (team, node)
                ).fetchone()
                if row is None:
                    return False
                return any(
                    supersedes(child, target, seen | {node})
                    for child in (json.loads(row["body"]).get("provenance") or {}).get(
                        "supersedes", []
                    )
                )

            if document_id and any(
                supersedes(item, document_id) for item in provenance.get("supersedes", [])
            ):
                raise TheoremGateError(422, "invalid_provenance")
            version = 1
            if document_id:
                row = conn.execute(
                    "SELECT body FROM knowledge WHERE team=? AND id=?",
                    (team, document_id),
                ).fetchone()
                if row is None:
                    raise TheoremGateError(404, "knowledge_not_found")
                previous = json.loads(row["body"])
                if role != "admin" and previous["status"] != "draft":
                    raise TheoremGateError(403, "knowledge_publisher_required")
                self._version(previous, expected_version)
                version = previous["version"] + 1
            else:
                document_id = "knowledge-" + uuid.uuid4().hex
            document = {
                "visibility": "team",
                **content,
                "id": document_id,
                "team": team,
                "version": version,
                "actor": actor,
                "updated_at": self.clock(),
            }
            encoded = json.dumps(document)
            conn.execute(
                "INSERT INTO knowledge(id,team,body) VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET body=excluded.body",
                (document_id, team, encoded),
            )
            conn.execute(
                "INSERT INTO knowledge_history(id,team,version,body) VALUES(?,?,?,?)",
                (document_id, team, version, encoded),
            )
            self._index_knowledge(conn, document)
            return document

    # ---------------------------------------------------------------------- tasks

    def _fetch(self, conn, team, task_id):
        row = conn.execute("SELECT * FROM tasks WHERE team=? AND id=?", (team, task_id)).fetchone()
        if row is None:
            raise TheoremGateError(404, "task_not_found")
        return row, json.loads(row["body"])

    def _save(self, conn, task, actor, kind, lease_hash=None):
        task["version"] += 1
        task["updated_at"] = self.clock()
        body = json.dumps(task)
        conn.execute(
            "UPDATE tasks SET body=?,version=?,lease_hash=? WHERE team=? AND id=?",
            (body, task["version"], lease_hash, task["team"], task["id"]),
        )
        self._event(conn, task, actor, kind, body)
        return task

    @staticmethod
    def _event_digest(
        seq: int,
        team: str,
        task_id: str,
        actor: str,
        kind: str,
        version: int,
        at: float,
        prev_hash: str,
        body_sha256: str | None = None,
    ) -> str:
        record: dict[str, Any] = {
            "seq": seq,
            "team": team,
            "task_id": task_id,
            "actor": actor,
            "kind": kind,
            "version": version,
            # SQLite REAL round-trips as float; hash the same canonical type.
            "at": float(at),
            "prev_hash": prev_hash,
        }
        if body_sha256 is not None:
            record["body_sha256"] = body_sha256
        payload = json.dumps(record, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _event(self, conn, task, actor, kind, body: str):
        at = float(self.clock())
        cursor = conn.execute(
            "INSERT INTO events(team,task_id,actor,kind,version,at) VALUES(?,?,?,?,?,?)",
            (task["team"], task["id"], actor, kind, task["version"], at),
        )
        seq = int(cursor.lastrowid)
        prev = conn.execute(
            "SELECT event_hash FROM event_chain ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        prev_hash = prev["event_hash"] if prev else "0" * 64
        body_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
        event_hash = self._event_digest(
            seq, task["team"], task["id"], actor, kind, task["version"], at, prev_hash, body_sha256
        )
        conn.execute(
            "INSERT INTO event_chain(seq, prev_hash, event_hash, body_sha256) VALUES(?,?,?,?)",
            (seq, prev_hash, event_hash, body_sha256),
        )

    def verify_audit_chain(self) -> dict[str, Any]:
        """Verify the SHA-256 hash chain across all recorded audit events."""
        with self._connection() as conn:
            return _verify_audit_chain(conn)

    def _note(self, conn, team, task_id, actor, kind, text):
        conn.execute(
            "INSERT INTO notes(team,task_id,actor,kind,text,at) VALUES(?,?,?,?,?,?)",
            (team, task_id, actor, kind, text, self.clock()),
        )

    def _notes(self, conn, team, task_id):
        return [
            dict(r)
            for r in conn.execute(
                "SELECT seq,actor,kind,text,at FROM notes WHERE team=? AND task_id=? ORDER BY seq DESC LIMIT 200",
                (team, task_id),
            )
        ][::-1]

    @staticmethod
    def _attempt(conn, team, task_id):
        return latest_attempt(conn, team, task_id)

    def _finish_attempt(self, conn, team, task_id, outcome):
        attempt = self._attempt(conn, team, task_id)
        if attempt is not None:
            attempt["outcome"] = outcome
            attempt["completed_at"] = self.clock()
            save_attempt(conn, team, task_id, attempt)
        return attempt

    def _context_exists(self, conn, team, task_id, context_id):
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='theoremgate_contexts'"
        ).fetchone()
        if not exists:
            return False
        return (
            conn.execute(
                "SELECT 1 FROM theoremgate_contexts WHERE id=? AND team=? AND task_id=?",
                (context_id, team, task_id),
            ).fetchone()
            is not None
        )

    @staticmethod
    def _version(task, expected):
        if task["version"] != expected:
            raise TheoremGateError(409, "stale_version")

    def _expired(self, task):
        return (
            task["state"] == "claimed"
            and task["lease_expires_at"] is not None
            and task["lease_expires_at"] <= self.clock()
        )

    def _gate_absent(self, conn, task):
        """A strict repository recorded in this database needs its gate attached."""
        if self.input_gate is None:
            from .input_store import recorded_mode

            if recorded_mode(conn, task["team"], task["repository"]) == "strict":
                raise TheoremGateError(503, "input_gate_unavailable")
            return True
        return False

    def _prefetch_memory(self, team, task_id, action):
        """Collect external memory observations before acquiring BEGIN IMMEDIATE."""
        if self.input_gate is None:
            return None
        return self.input_gate.prefetch_memory(team, task_id, action)

    def _input_transition(self, conn, task, action, actor, candidate=None, memory_snapshots=None):
        """Assess one protected transition on this write connection.

        Returns ``(decision, refusal)``. A refusal is raised by the caller only
        after its transaction committed the denied decision and no positive state.
        """
        if self._gate_absent(conn, task):
            return None, None
        from .input_store import InputEligibilityError

        attempt = self._attempt(conn, task["team"], task["id"])
        decision, refused = self.input_gate.check_transition(
            conn, task, attempt, action, actor, candidate, memory_snapshots=memory_snapshots
        )
        return decision, (InputEligibilityError(decision) if refused else None)

    @staticmethod
    def _with_decision(result, decision):
        return {**result, "input_decision": decision} if decision is not None else result

    def create_task(
        self,
        team,
        title,
        repository,
        base_revision,
        actor,
        tags=None,
        idempotency_key=None,
        required_checks=None,
        test_checks=None,
        *,
        priority=None,
        owner=None,
        links=None,
        acceptance=None,
    ):
        if (
            not isinstance(title, str)
            or not title.strip()
            or len(title) > 240
            or not isinstance(base_revision, str)
            or not REVISION.fullmatch(base_revision)
        ):
            raise TheoremGateError(422, "invalid_task")
        tags = normalize_tags(tags)
        payload = {
            "title": title,
            "repository": repository,
            "base_revision": base_revision,
            "tags": tags,
            "required_checks": required_checks or ["pytest"],
            "test_checks": test_checks
            if test_checks is not None
            else (required_checks or ["pytest"]),
            "priority": normalize_priority(priority),
            "owner": owner or actor,
            "links": normalize_links(links),
            "acceptance": normalize_acceptance(acceptance),
        }
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        with self._connection(write=True) as conn:
            if idempotency_key:
                found = conn.execute(
                    "SELECT * FROM idempotency WHERE team=? AND actor=? AND key=?",
                    (team, actor, idempotency_key),
                ).fetchone()
                if found:
                    if found["fingerprint"] != fingerprint:
                        raise TheoremGateError(409, "idempotency_conflict")
                    return self._fetch(conn, team, found["task_id"])[1]
            task = {
                **payload,
                "id": "task-" + uuid.uuid4().hex,
                "team": team,
                "version": 1,
                "state": "open",
                "created_by": actor,
                "created_at": self.clock(),
                "updated_at": self.clock(),
                "revision": None,
                "claimed_by": None,
                "claimed_by_kind": None,
                "lease_expires_at": None,
                "summary": "",
                "evidence": [],
                "review": None,
                "current_attempt_no": None,
                "archived": False,
                "release_authorized": False,
            }
            body = json.dumps(task)
            conn.execute(
                "INSERT INTO tasks(id,team,body,version) VALUES(?,?,?,1)",
                (task["id"], team, body),
            )
            self._event(conn, task, actor, "created", body)
            if idempotency_key:
                conn.execute(
                    "INSERT INTO idempotency VALUES(?,?,?,?,?)",
                    (team, actor, idempotency_key, fingerprint, task["id"]),
                )
            return task

    def get_task(self, team, task_id):
        with self._connection() as conn:
            conn.execute("BEGIN")
            task = self._fetch(conn, team, task_id)[1]
            task["events"] = [
                dict(r)
                for r in conn.execute(
                    "SELECT actor,kind,version,at FROM events WHERE team=? AND task_id=? ORDER BY seq",
                    (team, task_id),
                )
            ]
            task["notes"] = self._notes(conn, team, task_id)
            return task

    def list_attempts(self, team, task_id):
        with self._connection() as conn:
            self._fetch(conn, team, task_id)
            items = [
                json.loads(row["body"])
                for row in conn.execute(
                    "SELECT body FROM attempts WHERE team=? AND task_id=? ORDER BY attempt_no",
                    (team, task_id),
                )
            ]
            return {"items": items}

    def list_handovers(self, team, task_id):
        with self._connection() as conn:
            self._fetch(conn, team, task_id)
            items = [
                json.loads(row["body"])
                for row in conn.execute(
                    "SELECT body FROM handovers WHERE team=? AND task_id=? ORDER BY rowid",
                    (team, task_id),
                )
            ]
            return {"items": items}

    def save_handover(
        self,
        team,
        task_id,
        actor,
        expected_version,
        lease_token,
        content,
        release_claim=False,
    ):
        if (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 1
            or not isinstance(lease_token, str)
            or not lease_token
            or len(lease_token) > 128
            or not isinstance(release_claim, bool)
        ):
            raise TheoremGateError(422, "invalid_handover")
        try:
            content = validate_handover_content(content)
        except ValueError as exc:
            raise TheoremGateError(422, "invalid_handover") from exc
        with self._connection(write=True) as conn:
            row, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            self._lease(row, task, actor, lease_token)
            if content.get("context_id") and not self._context_exists(
                conn, team, task_id, content["context_id"]
            ):
                raise TheoremGateError(422, "context_not_found")
            attempt = self._attempt(conn, team, task_id)
            if attempt is None:
                raise TheoremGateError(409, "attempt_not_found")
            before = task["version"]
            if release_claim:
                task.update(
                    state="open",
                    claimed_by=None,
                    claimed_by_kind=None,
                    lease_expires_at=None,
                    evidence=[],
                )
                event, lease_hash = "handover_released", None
            else:
                event, lease_hash = "handover_saved", row["lease_hash"]
            result = self._save(conn, task, actor, event, lease_hash)
            handover = {
                "id": new_handover_id(),
                "team": team,
                "task_id": task_id,
                "attempt_no": attempt["attempt_no"],
                "actor": actor,
                "created_at": result["updated_at"],
                "task_version_before": before,
                "task_version_after": result["version"],
                "release_claim": release_claim,
                **content,
            }
            conn.execute(
                "INSERT INTO handovers(id,team,task_id,attempt_no,body) VALUES(?,?,?,?,?)",
                (
                    handover["id"],
                    team,
                    task_id,
                    handover["attempt_no"],
                    json.dumps(handover),
                ),
            )
            if release_claim:
                self._finish_attempt(conn, team, task_id, "released")
            return handover

    def is_ready(self):
        try:
            with self._connection() as conn:
                conn.execute("SELECT version FROM tasks LIMIT 1").fetchone()
            return True
        except sqlite3.Error:
            return False

    def backup(self, destination: str | Path) -> dict[str, Any]:
        """Create a consistent, integrity-checked online SQLite backup atomically."""
        dest = Path(destination)
        if dest.is_symlink() or dest.parent.is_symlink():
            raise OSError(f"Refusing symlink backup target: {dest}")
        if self._is_live_database_file(dest):
            # Replacing the live file (or its WAL/SHM) splits open connections across
            # two inodes; each side can later checkpoint a different history.
            raise ValueError("Refusing to back up onto the live database or its WAL/SHM files")
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
        os.close(fd)
        temporary = Path(temp_name)
        try:
            src = sqlite3.connect(self.path, timeout=10)
            try:
                dst = sqlite3.connect(temporary, timeout=10)
                try:
                    src.backup(dst)
                    check = dst.execute("PRAGMA integrity_check").fetchone()
                    if not check or check[0] != "ok":
                        raise OSError("SQLite backup integrity check failed")
                finally:
                    dst.close()
            finally:
                src.close()
            temporary.chmod(0o600)
            os.replace(temporary, dest)
        finally:
            temporary.unlink(missing_ok=True)
        return {
            "source": str(self.path),
            "destination": str(dest),
            "bytes": dest.stat().st_size,
            "integrity": "ok",
        }

    def revoke_token(self, token_sha256: str, revoked_by: str, reason: str = "") -> dict[str, Any]:
        if not isinstance(token_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", token_sha256):
            raise TheoremGateError(422, "invalid_token_sha256")
        if not isinstance(reason, str) or len(reason) > 500:
            raise TheoremGateError(422, "invalid_revocation_reason")
        now = self.clock()
        clean_reason = reason.strip()
        with self._connection(write=True) as conn:
            conn.execute(
                "INSERT INTO revoked_tokens(token_sha256, revoked_by, revoked_at, reason) "
                "VALUES(?,?,?,?) ON CONFLICT(token_sha256) DO NOTHING",
                (token_sha256, revoked_by, now, clean_reason),
            )
            row = conn.execute(
                "SELECT token_sha256, revoked_by, revoked_at, reason "
                "FROM revoked_tokens WHERE token_sha256=?",
                (token_sha256,),
            ).fetchone()
        return dict(row)

    def revoke_tokens(
        self, token_hashes: list[str], revoked_by: str, reason: str = ""
    ) -> list[dict[str, Any]]:
        """Revoke several token hashes in one transaction (all or nothing)."""
        if not token_hashes:
            raise TheoremGateError(422, "invalid_token_sha256")
        for digest in token_hashes:
            if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
                raise TheoremGateError(422, "invalid_token_sha256")
        if not isinstance(reason, str) or len(reason) > 500:
            raise TheoremGateError(422, "invalid_revocation_reason")
        now = self.clock()
        clean_reason = reason.strip()
        rows = []
        with self._connection(write=True) as conn:
            for digest in token_hashes:
                conn.execute(
                    "INSERT INTO revoked_tokens(token_sha256, revoked_by, revoked_at, reason) "
                    "VALUES(?,?,?,?) ON CONFLICT(token_sha256) DO NOTHING",
                    (digest, revoked_by, now, clean_reason),
                )
            for digest in token_hashes:
                row = conn.execute(
                    "SELECT token_sha256, revoked_by, revoked_at, reason "
                    "FROM revoked_tokens WHERE token_sha256=?",
                    (digest,),
                ).fetchone()
                rows.append(dict(row))
        return rows

    def is_token_revoked(self, token_sha256: str) -> bool:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT 1 FROM revoked_tokens WHERE token_sha256=?", (token_sha256,)
            ).fetchone()
        return row is not None

    def list_revoked_tokens(self) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT token_sha256, revoked_by, revoked_at, reason "
                "FROM revoked_tokens ORDER BY revoked_at DESC LIMIT 500"
            ).fetchall()
        return [dict(row) for row in rows]

    def revoked_token_count(self) -> int:
        with self._connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS count FROM revoked_tokens").fetchone()
        return int(row["count"]) if row else 0

    def _all_tasks(self, team, tag=None, state=None, priority=None, include_archived=False):
        """Unbounded (within a safety cap) team scan for internal use.

        ``next_task`` and ``metrics`` need the whole team, not one page, to stay
        correct. The public, paginated view is :meth:`list_tasks`.
        """
        with self._connection() as conn:
            tasks = [
                json.loads(r["body"])
                for r in conn.execute(
                    "SELECT body FROM tasks WHERE team=? ORDER BY rowid DESC LIMIT ?",
                    (team, SCAN_CAP),
                )
            ]
        if tag:
            tasks = [t for t in tasks if tag in t.get("tags", [])]
        if state:
            tasks = [t for t in tasks if t["state"] == state]
        if priority:
            tasks = [t for t in tasks if t.get("priority", DEFAULT_PRIORITY) == priority]
        if not include_archived:
            tasks = [t for t in tasks if not t.get("archived")]
        return tasks

    def tasks_with_pull_request_links(self, team: str) -> list[dict[str, Any]]:
        """Return tasks in ``team`` carrying at least one pull_request link."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT body FROM tasks WHERE team=? "
                "AND EXISTS (SELECT 1 FROM json_each(body, '$.links') "
                "WHERE json_extract(value, '$.kind') = 'pull_request') "
                "ORDER BY rowid DESC LIMIT ?",
                (team, SCAN_CAP),
            ).fetchall()
        return [json.loads(r["body"]) for r in rows]

    def list_tasks(
        self,
        team,
        tag=None,
        state=None,
        priority=None,
        include_archived=False,
        cursor=None,
        limit=50,
    ):
        """Cursor-paginated task list. Returns ``{"items": [...], "next_cursor": ...}``."""
        tasks = self._all_tasks(team, tag, state, priority, include_archived)
        return self._paginate(tasks, cursor, limit)

    def next_task(self, team, repository=None, actor_kind="human"):
        """Highest-priority, oldest claimable task an actor of this kind may take."""
        # ``_all_tasks`` is newest-first; reverse so that the stable sort below keeps
        # insertion order for tasks created within the same clock tick.
        candidates = [
            t
            for t in reversed(self._all_tasks(team))
            if (t["state"] in CLAIMABLE or self._expired(t))
            and (repository is None or t["repository"] == repository)
            and "claude:human-only" not in t["tags"]
            and (actor_kind != "agent" or "claude:ready" in t["tags"])
        ]
        candidates.sort(
            key=lambda t: (
                PRIORITY_RANK.get(t.get("priority", DEFAULT_PRIORITY), 99),
                t["created_at"],
            )
        )
        return candidates[0] if candidates else None

    def claim_task(
        self,
        team,
        task_id,
        actor,
        expected_version,
        lease_seconds=900,
        actor_kind="human",
    ):
        if not 30 <= lease_seconds <= 3600:
            raise TheoremGateError(422, "invalid_lease_duration")
        memory_snapshots = self._prefetch_memory(team, task_id, "claim")
        refusal = None
        with self._connection(write=True) as conn:
            _, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            if task["state"] not in CLAIMABLE and not self._expired(task):
                raise TheoremGateError(409, "task_not_claimable")
            if actor_kind == "agent" and "claude:human-only" in task["tags"]:
                raise TheoremGateError(403, "agent_claim_forbidden")
            prepared = None
            if not self._gate_absent(conn, task):
                denied, prepared = self.input_gate.prepare_claim(
                    conn, task, actor, memory_snapshots=memory_snapshots
                )
                if denied is not None:
                    from .input_store import InputEligibilityError

                    # Commit only the denied decision: no attempt, receipt or lease.
                    refusal = InputEligibilityError(denied)
            if refusal is None:
                if self._expired(task):
                    self._finish_attempt(conn, team, task_id, "expired")
                token = secrets.token_urlsafe(32)
                task.update(
                    state="claimed",
                    claimed_by=actor,
                    claimed_by_kind=actor_kind,
                    lease_expires_at=self.clock() + lease_seconds,
                    revision=None,
                    summary="",
                    evidence=[],
                    review=None,
                )
                attempt = open_attempt(conn, team, task_id, actor, actor_kind, self.clock())
                task["current_attempt_no"] = attempt["attempt_no"]
                decision = None
                if prepared is not None:
                    decision = self.input_gate.bind_claim(conn, task, attempt, prepared)
                    save_attempt(conn, team, task_id, attempt)
                result = self._save(
                    conn, task, actor, "claimed", hashlib.sha256(token.encode()).hexdigest()
                )
                return self._with_decision({**result, "lease_token": token}, decision)
        raise refusal

    def _lease(self, row, task, actor, token):
        digest = hashlib.sha256(token.encode()).hexdigest()
        if (
            task["state"] != "claimed"
            or task["claimed_by"] != actor
            or task["lease_expires_at"] <= self.clock()
            or not hmac.compare_digest(row["lease_hash"] or "", digest)
        ):
            raise TheoremGateError(409, "invalid_or_expired_lease")

    def heartbeat_task(
        self, team, task_id, actor, expected_version, lease_token, lease_seconds=900
    ):
        if not 30 <= lease_seconds <= 3600:
            raise TheoremGateError(422, "invalid_lease_duration")
        with self._connection(write=True) as conn:
            row, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            self._lease(row, task, actor, lease_token)
            task["lease_expires_at"] = self.clock() + lease_seconds
            result = self._save(conn, task, actor, "heartbeat", row["lease_hash"])
            return {**result, "lease_token": lease_token}

    def submit_task(self, team, task_id, actor, expected_version, lease_token, revision, summary):
        memory_snapshots = self._prefetch_memory(team, task_id, "submit")
        with self._connection(write=True) as conn:
            row, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            self._lease(row, task, actor, lease_token)
            decision, refusal = self._input_transition(
                conn, task, "submit", actor, revision, memory_snapshots=memory_snapshots
            )
            if refusal is None:
                return self._with_decision(
                    self._submit_write(conn, team, task_id, task, actor, revision, summary),
                    decision,
                )
        raise refusal

    def _submit_write(self, conn, team, task_id, task, actor, revision, summary):
        task.update(
            state="awaiting_verification",
            revision=revision,
            summary=summary,
            lease_expires_at=None,
            evidence=[],
            review=None,
        )
        result = self._save(conn, task, actor, "submitted")
        attempt = self._attempt(conn, team, task_id)
        if attempt is not None:
            attempt.update(
                revision=revision,
                summary=summary,
                submitted_at=result["updated_at"],
                outcome="awaiting_verification",
            )
            save_attempt(conn, team, task_id, attempt)
        return result

    def release_task(self, team, task_id, actor, expected_version):
        """Force-clear an active claim. Authorization is the caller's responsibility."""
        with self._connection(write=True) as conn:
            _, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            if task["state"] != "claimed":
                raise TheoremGateError(409, "task_not_claimed")
            task.update(
                state="open",
                claimed_by=None,
                claimed_by_kind=None,
                lease_expires_at=None,
                evidence=[],
            )
            result = self._save(conn, task, actor, "released", lease_hash=None)
            self._finish_attempt(conn, team, task_id, "released")
            return result

    def archive_task(self, team, task_id, actor, expected_version, archived=True):
        with self._connection(write=True) as conn:
            row, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            task["archived"] = bool(archived)
            return self._save(
                conn,
                task,
                actor,
                "archived" if archived else "unarchived",
                row["lease_hash"],
            )

    def update_details(
        self,
        team,
        task_id,
        actor,
        expected_version,
        owner=None,
        priority=None,
        add_links=None,
        remove_link_urls=None,
        acceptance=None,
    ):
        with self._connection(write=True) as conn:
            row, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            if owner is not None:
                task["owner"] = owner
            if priority is not None:
                task["priority"] = normalize_priority(priority)
            if add_links or remove_link_urls:
                remove = set(remove_link_urls or [])
                kept = [link for link in task.get("links", []) if link["url"] not in remove]
                task["links"] = normalize_links(kept + list(add_links or []))
            if acceptance is not None:
                task["acceptance"] = normalize_acceptance(acceptance)
            return self._save(conn, task, actor, "updated", row["lease_hash"])

    def record_evidence(self, team, task_id, actor, expected_version, revision, checks):
        memory_snapshots = self._prefetch_memory(team, task_id, "verify")
        with self._connection(write=True) as conn:
            _, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            if task["state"] != "awaiting_verification" or task["revision"] != revision:
                raise TheoremGateError(409, "stale_evidence_or_state")
            ids = [c["id"] for c in checks]
            if len(ids) != len(set(ids)) or not set(ids).issubset(task["required_checks"]):
                raise TheoremGateError(422, "invalid_check_set")
            decision, refusal = self._input_transition(
                conn, task, "verify", actor, revision, memory_snapshots=memory_snapshots
            )
            if refusal is None:
                return self._with_decision(
                    self._evidence_write(conn, team, task_id, task, actor, checks), decision
                )
            # Keep the authentic verifier result as an observation on the attempt;
            # a held or blocked input set never turns it into positive progress.
            attempt = self._attempt(conn, team, task_id)
            if attempt is not None and decision is not None:
                held = attempt.setdefault("held_evidence", [])
                held.append(
                    {
                        "verifier": actor,
                        "at": self.clock(),
                        "decision_id": decision["decision_id"],
                        "evidence": self._evaluate_checks(task, checks),
                    }
                )
                if len(held) > 20:
                    del held[:-20]
                save_attempt(conn, team, task_id, attempt)
        raise refusal

    @staticmethod
    def _evaluate_checks(task, checks):
        indexed = {c["id"]: c for c in checks}
        evidence = []
        for check_id in task["required_checks"]:
            check = indexed.get(
                check_id,
                {
                    "id": check_id,
                    "status": "not_run",
                    "exit_code": None,
                    "tests": None,
                    "details": "Missing required check",
                },
            )
            ok = check["status"] == "passed" and check.get("exit_code") == 0
            if check_id in task["test_checks"]:
                ok = ok and isinstance(check.get("tests"), int) and check["tests"] > 0
                ok = ok and all(check.get(key) == 0 for key in ("failures", "errors", "skipped"))
            evidence.append({**check, "accepted": bool(ok)})
        return evidence

    def _evidence_write(self, conn, team, task_id, task, actor, checks):
        evidence = self._evaluate_checks(task, checks)
        task.update(
            evidence=evidence,
            state="ready_for_review" if all(c["accepted"] for c in evidence) else "blocked",
        )
        result = self._save(conn, task, actor, "verified")
        attempt = self._attempt(conn, team, task_id)
        if attempt is not None:
            attempt.update(
                evidence=evidence,
                verifier=actor,
                verified_at=result["updated_at"],
                outcome=(
                    "ready_for_review"
                    if result["state"] == "ready_for_review"
                    else "verification_failed"
                ),
                completed_at=(
                    None if result["state"] == "ready_for_review" else result["updated_at"]
                ),
            )
            save_attempt(conn, team, task_id, attempt)
        return result

    def add_note(self, team, task_id, actor, kind, text):
        if kind not in NOTE_KINDS:
            raise TheoremGateError(422, "invalid_note_kind")
        if not isinstance(text, str) or not text.strip() or len(text) > 4000:
            raise TheoremGateError(422, "invalid_note")
        with self._connection(write=True) as conn:
            self._fetch(conn, team, task_id)
            self._note(conn, team, task_id, actor, kind, text.strip())
            return {"task_id": task_id, "notes": self._notes(conn, team, task_id)}

    def update_tags(self, team, task_id, actor, expected_version, add=None, remove=None):
        add, remove = normalize_tags(add), normalize_tags(remove)
        with self._connection(write=True) as conn:
            row, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            tags = [t for t in task["tags"] if t not in remove]
            task["tags"] = normalize_tags(tags + add)
            return self._save(conn, task, actor, "tagged", row["lease_hash"])

    def review_task(self, team, task_id, actor, expected_version, decision, comment):
        if decision not in REVIEW_DECISIONS:
            raise TheoremGateError(422, "invalid_review_decision")
        if not isinstance(comment, str) or len(comment) > 4000:
            raise TheoremGateError(422, "invalid_review")
        memory_snapshots = (
            self._prefetch_memory(team, task_id, "approve") if decision == "approved" else None
        )
        with self._connection(write=True) as conn:
            _, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            if task["state"] != "ready_for_review":
                raise TheoremGateError(409, "task_not_reviewable")
            # changes_requested is a negative path and is never input-gated.
            input_decision, refusal = None, None
            if decision == "approved":
                input_decision, refusal = self._input_transition(
                    conn, task, "approve", actor, memory_snapshots=memory_snapshots
                )
            if refusal is None:
                return self._with_decision(
                    self._review_write(conn, team, task_id, task, actor, decision, comment),
                    input_decision,
                )
        raise refusal

    def _review_write(self, conn, team, task_id, task, actor, decision, comment):
        task["review"] = {
            "decision": decision,
            "actor": actor,
            "comment": comment,
            "revision": task["revision"],
            "at": self.clock(),
        }
        task["state"] = "approved" if decision == "approved" else "blocked"
        task["release_authorized"] = False
        self._note(
            conn,
            team,
            task_id,
            actor,
            "review",
            f"{decision}: {comment}".strip(": "),
        )
        result = self._save(conn, task, actor, "reviewed")
        attempt = self._attempt(conn, team, task_id)
        if attempt is not None:
            attempt.update(
                review=task["review"],
                reviewed_at=result["updated_at"],
                outcome=decision,
                completed_at=result["updated_at"],
            )
            save_attempt(conn, team, task_id, attempt)
        return result

    def request_rework(self, team, task_id, actor, expected_version, reason):
        """Return held or stranded submitted work to the reclaimable ``blocked`` state.

        Closes the current attempt with an audited reason, keeps its evidence as
        history and opens no lease. Authorization is the caller's responsibility.
        """
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 2000:
            raise TheoremGateError(422, "invalid_rework_reason")
        with self._connection(write=True) as conn:
            _, task = self._fetch(conn, team, task_id)
            self._version(task, expected_version)
            if task["state"] not in {"awaiting_verification", "ready_for_review"}:
                raise TheoremGateError(409, "task_not_reworkable")
            task.update(state="blocked", lease_expires_at=None, release_authorized=False)
            result = self._save(conn, task, actor, "rework_requested")
            attempt = self._attempt(conn, team, task_id)
            if attempt is not None:
                attempt.update(
                    outcome="rework_requested",
                    completed_at=result["updated_at"],
                    rework={"actor": actor, "reason": reason.strip(), "at": result["updated_at"]},
                )
                save_attempt(conn, team, task_id, attempt)
            self._note(conn, team, task_id, actor, "system", "rework requested: " + reason.strip())
            return result

    def metrics(self, team):
        """Delivery metrics derived from tasks and the append-only event log."""
        tasks = self._all_tasks(team, include_archived=True)
        with self._connection() as conn:
            events = [
                dict(r)
                for r in conn.execute(
                    "SELECT task_id,kind,actor,at FROM events WHERE team=? ORDER BY seq",
                    (team,),
                )
            ]
        by_task: dict[str, list[dict[str, Any]]] = {}
        for event in events:
            by_task.setdefault(event["task_id"], []).append(event)
        claim_to_submit: list[float] = []
        submit_to_verified: list[float] = []
        first_pass: dict[str, int] = {"runs": 0, "ready": 0}
        for task in tasks:
            history = by_task.get(task["id"], [])
            claimed = next((e["at"] for e in history if e["kind"] == "claimed"), None)
            submitted = next((e["at"] for e in history if e["kind"] == "submitted"), None)
            verified = next((e["at"] for e in history if e["kind"] == "verified"), None)
            if claimed and submitted and submitted >= claimed:
                claim_to_submit.append(submitted - claimed)
            if submitted and verified and verified >= submitted:
                submit_to_verified.append(verified - submitted)
            if verified:
                first_pass["runs"] += 1
                if task["evidence"] and all(c["accepted"] for c in task["evidence"]):
                    first_pass["ready"] += 1
        states: dict[str, int] = {}
        for task in tasks:
            states[task["state"]] = states.get(task["state"], 0) + 1
        by_priority = {p: 0 for p in PRIORITIES}
        for task in tasks:
            by_priority[task.get("priority", DEFAULT_PRIORITY)] = (
                by_priority.get(task.get("priority", DEFAULT_PRIORITY), 0) + 1
            )
        return {
            "team": team,
            "tasks": len(tasks),
            "by_state": states,
            "by_priority": by_priority,
            "claude": {
                key.split(":", 1)[1].replace("-", "_"): sum(key in t["tags"] for t in tasks)
                for key in CLAUDE_TAGS
            }
            | {"agent_claimed": sum(t.get("claimed_by_kind") == "agent" for t in tasks)},
            "verification": {
                "runs": first_pass["runs"],
                "first_pass_ready": first_pass["ready"],
                "first_pass_rate": (first_pass["ready"] / first_pass["runs"])
                if first_pass["runs"]
                else None,
            },
            "cycle_seconds": {
                "claim_to_submit_median": statistics.median(claim_to_submit)
                if claim_to_submit
                else None,
                "submit_to_verified_median": statistics.median(submit_to_verified)
                if submit_to_verified
                else None,
            },
            "note": "Metrics describe coordination flow, not code quality or release readiness.",
        }

    # -------------------------------------------------------------------- catalog

    def _index_catalog(self, conn, entry):
        conn.execute("DELETE FROM catalog_fts WHERE id=?", (entry["id"],))
        conn.execute(
            "INSERT INTO catalog_fts(id,name,description,tags) VALUES(?,?,?,?)",
            (
                entry["id"],
                entry["name"],
                entry.get("description", ""),
                " ".join(entry.get("tags", [])),
            ),
        )

    def _effective_status(self, entry):
        if (
            entry["status"] == "active"
            and entry.get("next_review_at")
            and entry["next_review_at"] < self.clock()
        ):
            return "needs_review"
        return entry["status"]

    def list_catalog(self, query="", status=None, track=None, cursor=None, limit=50):
        """Global directory: every entry, regardless of the caller's team."""
        match = _fts_match(query)
        with self._connection() as conn:
            if match:
                rows = conn.execute(
                    "SELECT c.body FROM catalog c "
                    "JOIN catalog_fts f ON f.id = c.id "
                    "WHERE catalog_fts MATCH ? ORDER BY rank LIMIT ?",
                    (match, SCAN_CAP),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT body FROM catalog "
                    "ORDER BY json_extract(body,'$.updated_at') DESC LIMIT ?",
                    (SCAN_CAP,),
                ).fetchall()
            entries = [json.loads(row["body"]) for row in rows]
        for entry in entries:
            entry["effective_status"] = self._effective_status(entry)
        if track:
            entries = [e for e in entries if e.get("track") == track]
        if status:
            entries = [e for e in entries if e["effective_status"] == status]
        return self._paginate(entries, cursor, limit)

    def get_catalog_entry(self, entry_id):
        with self._connection() as conn:
            conn.execute("BEGIN")
            row = conn.execute("SELECT body FROM catalog WHERE id=?", (entry_id,)).fetchone()
            if row is None:
                raise TheoremGateError(404, "catalog_not_found")
            entry = json.loads(row["body"])
            entry["effective_status"] = self._effective_status(entry)
            entry["history"] = [
                json.loads(row["body"])
                for row in conn.execute(
                    "SELECT body FROM catalog_history WHERE id=? ORDER BY version DESC LIMIT 100",
                    (entry_id,),
                )
            ]
            return entry

    def save_catalog_entry(
        self,
        actor,
        role,
        owner_team,
        content,
        entry_id=None,
        expected_version=None,
        repositories=None,
    ):
        if not isinstance(content, dict) or set(content) - {
            "name",
            "kind",
            "generation",
            "track",
            "description",
            "status",
            "tags",
            "ado",
            "links",
            "source_note",
            "next_review_at",
            "relationships",
        }:
            raise TheoremGateError(422, "invalid_catalog")
        if role not in {"worker", "admin"} or (
            role != "admin" and content.get("status") != "draft"
        ):
            raise TheoremGateError(403, "catalog_editor_required")
        content = dict(content)
        content["owner_team"] = owner_team
        _validate_catalog(content)
        with self._connection(write=True) as conn:
            _validate_relationships(conn, content, entry_id, repositories or {})
            version = 1
            if entry_id:
                row = conn.execute("SELECT body FROM catalog WHERE id=?", (entry_id,)).fetchone()
                if row is None:
                    raise TheoremGateError(404, "catalog_not_found")
                previous = json.loads(row["body"])
                if role != "admin" and previous["status"] != "draft":
                    raise TheoremGateError(403, "catalog_publisher_required")
                self._version(previous, expected_version)
                version = previous["version"] + 1
            else:
                entry_id = "catalog-" + uuid.uuid4().hex
            entry = {
                **content,
                "id": entry_id,
                "version": version,
                "actor": actor,
                "updated_at": self.clock(),
            }
            encoded = json.dumps(entry)
            conn.execute(
                "INSERT INTO catalog(id,body,version) VALUES(?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET body=excluded.body, version=excluded.version",
                (entry_id, encoded, version),
            )
            conn.execute(
                "INSERT INTO catalog_history(id,version,body) VALUES(?,?,?)",
                (entry_id, version, encoded),
            )
            self._index_catalog(conn, entry)
            entry["effective_status"] = self._effective_status(entry)
            return entry


_AUDIT_TABLES = {"events", "event_chain", "tasks"}
_AUDIT_QUERY_WITH_BODY = (
    "SELECT e.seq, e.team, e.task_id, e.actor, e.kind, e.version, e.at, "
    "c.prev_hash, c.event_hash, c.body_sha256 "
    "FROM events e LEFT JOIN event_chain c ON c.seq = e.seq "
    "WHERE e.seq >= ? ORDER BY e.seq ASC"
)
_AUDIT_QUERY_WITHOUT_BODY = (
    "SELECT e.seq, e.team, e.task_id, e.actor, e.kind, e.version, e.at, "
    "c.prev_hash, c.event_hash, NULL AS body_sha256 "
    "FROM events e LEFT JOIN event_chain c ON c.seq = e.seq "
    "WHERE e.seq >= ? ORDER BY e.seq ASC"
)


def _verify_audit_chain(conn: sqlite3.Connection) -> dict[str, Any]:
    """Verify chain linkage, coverage, truncation and current task bodies.

    Detects modified, deleted, inserted or orphaned rows and tail truncation that left
    ``sqlite_sequence`` untouched. An operator who rewrites every table consistently
    (including ``sqlite_sequence``) is only caught by comparing ``head_hash`` with an
    externally anchored copy.
    """
    conn.row_factory = sqlite3.Row

    def fail(checked: int, seq: Any, error: str) -> dict[str, Any]:
        return {"ok": False, "events_checked": checked, "first_bad_seq": seq, "error": error}

    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not _AUDIT_TABLES <= tables:
        return {"ok": False, "events_checked": 0, "error": "schema_missing"}
    baseline_seq, legacy = 1, 0
    if "audit_baseline" in tables:
        row = conn.execute(
            "SELECT baseline_seq, legacy_events FROM audit_baseline WHERE id=1"
        ).fetchone()
        if row is not None:
            baseline_seq, legacy = int(row["baseline_seq"]), int(row["legacy_events"])
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(event_chain)")}

    orphan = conn.execute(
        "SELECT MIN(c.seq) FROM event_chain c LEFT JOIN events e ON e.seq = c.seq "
        "WHERE e.seq IS NULL"
    ).fetchone()[0]
    if orphan is not None:
        return fail(0, orphan, "orphan_chain_entry")
    actual_legacy = conn.execute(
        "SELECT COUNT(*) FROM events WHERE seq < ?", (baseline_seq,)
    ).fetchone()[0]
    if actual_legacy != legacy:
        return fail(0, None, "legacy_range_changed")

    query = _AUDIT_QUERY_WITH_BODY if "body_sha256" in columns else _AUDIT_QUERY_WITHOUT_BODY
    events = conn.execute(query, (baseline_seq,)).fetchall()
    expected_prev = "0" * 64
    expected_seq = baseline_seq
    checked = 0
    latest_body: dict[tuple[str, str], str | None] = {}
    for row in events:
        checked += 1
        if row["seq"] != expected_seq:
            return fail(checked, expected_seq, "missing_event")
        expected_seq += 1
        if row["prev_hash"] is None or row["event_hash"] is None:
            return fail(checked, row["seq"], "missing_chain_entry")
        if not hmac.compare_digest(row["prev_hash"], expected_prev):
            return fail(checked, row["seq"], "broken_prev_hash")
        expected_hash = Store._event_digest(
            row["seq"],
            row["team"],
            row["task_id"],
            row["actor"],
            row["kind"],
            row["version"],
            row["at"],
            expected_prev,
            row["body_sha256"],
        )
        if not hmac.compare_digest(row["event_hash"], expected_hash):
            return fail(checked, row["seq"], "hash_mismatch")
        latest_body[(row["team"], row["task_id"])] = row["body_sha256"]
        expected_prev = expected_hash

    sequence = None
    if "sqlite_sequence" in tables:
        found = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='events'").fetchone()
        sequence = int(found[0]) if found else None
    last_seen = expected_seq - 1
    if sequence is not None and sequence > max(last_seen, baseline_seq - 1):
        return fail(checked, last_seen + 1, "truncated_history")

    for (team, task_id), digest in latest_body.items():
        if digest is None:
            continue
        body_row = conn.execute(
            "SELECT body FROM tasks WHERE team=? AND id=?", (team, task_id)
        ).fetchone()
        actual = hashlib.sha256(body_row["body"].encode("utf-8")).hexdigest() if body_row else None
        if actual is None or not hmac.compare_digest(actual, digest):
            return fail(checked, None, "task_body_mismatch") | {"task_id": task_id}

    return {
        "ok": True,
        "events_checked": checked,
        "head_hash": expected_prev if checked else None,
        "baseline_seq": baseline_seq,
        "legacy_unchained_events": legacy,
    }


def verify_audit_database(path: str | Path) -> dict[str, Any]:
    """Verify an existing database read-only; never create or migrate it."""
    db = Path(path)
    if not db.is_file() or db.stat().st_size == 0:
        return {"ok": False, "events_checked": 0, "error": "database_missing"}
    try:
        conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return {"ok": False, "events_checked": 0, "error": "database_unreadable"}
    try:
        return _verify_audit_chain(conn)
    except sqlite3.DatabaseError:
        return {"ok": False, "events_checked": 0, "error": "database_unreadable"}
    finally:
        conn.close()
