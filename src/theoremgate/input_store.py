"""Connection-bound input eligibility: policy generations, manifests and decisions.

Every function here runs on the caller's SQLite connection, inside the Store's
existing ``BEGIN IMMEDIATE`` write transaction for protected transitions. Nothing
opens a second connection while a protected transition is being decided. The
pure decision logic lives in :mod:`theoremgate.input_policy`.

Records are additive and append-only: manifests and attempt bindings are frozen
when created; assessments are appended and never rewritten. Older attempts that
predate this schema stay readable and are reported as unbound.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from .input_policy import InputContractError, assess_inputs, status_markdown
from .store import TheoremGateError
from .theoremgate_models import digest

SCHEMA_VERSION = 1
# Compiler warnings that mean the mandatory set could not be fully enumerated.
INCOMPLETE_WARNINGS = (
    "repository_policy_missing",
    "catalog_enumeration_cap_reached",
    "catalog_knowledge_enumeration_cap_reached",
    "knowledge_enumeration_cap_reached",
    "catalog_dependency_missing",
    "catalog_dependency_inactive",
    "catalog_knowledge_unavailable",
)
MANDATORY_KNOWLEDGE_REASONS = {"catalog_knowledge_link", "repository_applicability"}
PROTECTED_ACTIONS = {"claim", "submit", "verify", "approve"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS input_eligibility_meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS policy_generations (
    team TEXT NOT NULL, repository TEXT NOT NULL, generation_no INTEGER NOT NULL,
    mode TEXT NOT NULL, material_digest TEXT NOT NULL, activated_at REAL NOT NULL,
    PRIMARY KEY(team, repository, generation_no)
);
CREATE TABLE IF NOT EXISTS input_manifests (
    id TEXT PRIMARY KEY, team TEXT NOT NULL, task_id TEXT NOT NULL,
    attempt_no INTEGER NOT NULL, body TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS input_manifest_task ON input_manifests(team, task_id, attempt_no);
CREATE TABLE IF NOT EXISTS manifest_requirements (
    manifest_id TEXT NOT NULL, requirement_id TEXT NOT NULL, kind TEXT NOT NULL,
    logical_id TEXT NOT NULL, revision TEXT NOT NULL, mandatory INTEGER NOT NULL,
    PRIMARY KEY(manifest_id, requirement_id)
);
CREATE INDEX IF NOT EXISTS manifest_requirement_source
    ON manifest_requirements(kind, logical_id, manifest_id);
CREATE TABLE IF NOT EXISTS attempt_bindings (
    team TEXT NOT NULL, task_id TEXT NOT NULL, attempt_no INTEGER NOT NULL,
    manifest_id TEXT NOT NULL UNIQUE, body TEXT NOT NULL, created_at REAL NOT NULL,
    PRIMARY KEY(team, task_id, attempt_no)
);
CREATE TABLE IF NOT EXISTS input_assessments (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, decision_id TEXT NOT NULL UNIQUE,
    team TEXT NOT NULL, task_id TEXT NOT NULL, attempt_no INTEGER,
    action TEXT NOT NULL, outcome TEXT NOT NULL, enforced INTEGER NOT NULL,
    body TEXT NOT NULL, checked_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS input_assessment_scope
    ON input_assessments(team, task_id, attempt_no, action);
"""


class InputEligibilityError(TheoremGateError):
    """A strict refusal. The denied decision is committed before this is raised."""

    def __init__(self, decision: dict[str, Any]):
        super().__init__(409, "input_eligibility_" + decision["outcome"])
        self.decision = decision


def _table_exists(conn, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def ensure_schema(conn) -> bool:
    """Create additive tables; return False when a newer schema is present.

    Plain statements, not ``executescript``: that would commit the caller's
    ``BEGIN IMMEDIATE`` transaction behind its back.
    """
    for statement in _SCHEMA.split(";"):
        if statement.strip():
            conn.execute(statement)
    row = conn.execute(
        "SELECT value FROM input_eligibility_meta WHERE key='schema_version'"
    ).fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO input_eligibility_meta(key,value) VALUES('schema_version',?)",
            (str(SCHEMA_VERSION),),
        )
        conn.execute(
            "INSERT OR IGNORE INTO input_eligibility_meta(key,value) VALUES('authority_epoch',?)",
            (uuid.uuid4().hex[:16],),
        )
        return True
    try:
        version = int(row["value"])
    except (TypeError, ValueError):
        return False
    return version == SCHEMA_VERSION


def recorded_mode(conn, team: str, repository: str) -> str | None:
    """Latest activated mode, used by a Store that has no gate attached."""
    if not _table_exists(conn, "policy_generations"):
        return None
    row = conn.execute(
        "SELECT mode FROM policy_generations WHERE team=? AND repository=? "
        "ORDER BY generation_no DESC LIMIT 1",
        (team, repository),
    ).fetchone()
    return row["mode"] if row else None


def _knowledge_revision(document: dict[str, Any]) -> str:
    return f"{document['version']}:{digest(document.get('content', ''))}"


def _catalog_revision(entry: dict[str, Any]) -> str:
    return f"{entry['version']}:{digest(entry)}"


class InputGate:
    """Server-side input eligibility for protected Store transitions."""

    def __init__(self, settings, store, context_service, definition_of_done):
        self.settings = settings
        self.store = store
        self.context = context_service
        self.definition_of_done = list(definition_of_done)
        with store._connection(write=True) as conn:
            self.available = ensure_schema(conn)
            if self.available:
                self._activate_all(conn)
        store.input_gate = self

    # ------------------------------------------------------------ policy state

    def mode(self, repository: str, team: str) -> str:
        if repository not in self.settings.repositories:
            return "off"
        policy = self.settings.repository_policy(repository, team)
        return str((policy.get("input_policy") or {}).get("mode", "off"))

    def _material(self, repository: str, team: str) -> dict[str, Any]:
        policy = self.settings.repository_policy(repository, team)
        return {
            "required_checks": policy["required_checks"],
            "test_checks": policy["test_checks"],
            "guidance": policy["guidance"],
            "skills": policy["skills"],
            "generation": policy["generation"],
            "environment": policy["environment"],
            "input_policy": policy.get("input_policy"),
            "definition_of_done": self.definition_of_done,
        }

    def _epoch(self, conn) -> str:
        row = conn.execute(
            "SELECT value FROM input_eligibility_meta WHERE key='authority_epoch'"
        ).fetchone()
        return row["value"] if row else "unknown"

    def _generation(self, conn, team: str, repository: str) -> str | None:
        """Ensure the active generation reflects current material; return its reference.

        A changed material digest always appends a new monotonic generation, so a
        policy that returns to earlier bytes (A -> B -> A) never reuses an old one.
        """
        mode = self.mode(repository, team)
        material = digest(self._material(repository, team))
        latest = conn.execute(
            "SELECT generation_no, mode, material_digest FROM policy_generations "
            "WHERE team=? AND repository=? ORDER BY generation_no DESC LIMIT 1",
            (team, repository),
        ).fetchone()
        if latest is None and mode == "off":
            return None
        if latest is None or latest["material_digest"] != material or latest["mode"] != mode:
            number = (latest["generation_no"] if latest else 0) + 1
            conn.execute(
                "INSERT INTO policy_generations(team,repository,generation_no,mode,"
                "material_digest,activated_at) VALUES(?,?,?,?,?,?)",
                (team, repository, number, mode, material, float(self.store.clock())),
            )
        else:
            number = latest["generation_no"]
        return f"{self._epoch(conn)}.g{number}"

    def _activate_all(self, conn) -> None:
        for team in sorted(self.settings.all_team_ids()):
            for repository in sorted(self.settings.repositories):
                self._generation(conn, team, repository)

    def activate(self) -> None:
        """Explicitly record the current effective policy as an activation."""
        if not self.available:
            raise TheoremGateError(503, "input_gate_unavailable")
        with self.store._connection(write=True) as conn:
            self._activate_all(conn)

    def generations(self, team: str, repository: str) -> list[dict[str, Any]]:
        with self.store._connection() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT generation_no, mode, material_digest, activated_at "
                    "FROM policy_generations WHERE team=? AND repository=? "
                    "ORDER BY generation_no",
                    (team, repository),
                )
            ]

    # -------------------------------------------------------------- manifests

    def _collect(self, conn, team: str, task_id: str):
        collected: dict[str, Any] = {}
        packet = self.context._packet(conn, team, task_id, collect=collected)
        incomplete = sorted(
            {
                warning.split(":", 1)[0]
                for warning in collected["warnings"]
                if warning.split(":", 1)[0] in INCOMPLETE_WARNINGS
            }
        )
        return packet, collected, incomplete

    @staticmethod
    def _task_revision(task: dict[str, Any]) -> str:
        return str(
            digest(
                {
                    key: task.get(key)
                    for key in (
                        "repository",
                        "base_revision",
                        "acceptance",
                        "required_checks",
                        "test_checks",
                    )
                }
            )
        )

    def _requirements(self, task, collected, generation) -> list[dict[str, Any]]:
        identities: list[tuple[str, str, str, bool]] = [
            ("task", task["id"], self._task_revision(task), True),
            ("policy", task["repository"], generation or "unknown", True),
        ]
        identities.extend(
            ("catalog", item["id"], f"{item['version']}:{item['digest']}", True)
            for item in collected["components"]
        )
        identities.extend(
            (
                "knowledge",
                item["id"],
                f"{item['version']}:{item['digest']}",
                item["reason"] in MANDATORY_KNOWLEDGE_REASONS,
            )
            for item in collected["knowledge"]
        )
        ordered = identities[:2] + sorted(identities[2:])
        return [
            {
                "id": f"r{index}",
                "kind": kind,
                "logical_id": logical_id,
                "revision": revision,
                "mandatory": mandatory,
            }
            for index, (kind, logical_id, revision, mandatory) in enumerate(ordered, start=1)
        ]

    # ------------------------------------------------------------ observation

    def _observe(self, conn, team, task, requirement, generation, now) -> dict[str, Any]:
        """Read one requirement's current state on the same connection."""
        kind, logical_id = requirement["kind"], requirement["logical_id"]
        observation: dict[str, Any] = {"id": requirement["id"], "observed_at": now}
        if kind == "task":
            same = self._task_revision(task) == requirement["revision"]
            return observation | (
                {"status": "current"}
                if same
                else {"status": "stale", "reason": "REQUIREMENTS_CHANGED"}
            )
        if kind == "policy":
            if generation is None or requirement["revision"] == "unknown":
                return observation | {"status": "unknown", "reason": "POLICY_GENERATION_UNKNOWN"}
            same = generation == requirement["revision"]
            return observation | (
                {"status": "current"}
                if same
                else {"status": "stale", "reason": "POLICY_GENERATION_CHANGED"}
            )
        if kind == "catalog":
            row = conn.execute("SELECT body FROM catalog WHERE id=?", (logical_id,)).fetchone()
            if row is None:
                return observation | {"status": "unknown"}
            entry = json.loads(row["body"])
            if entry.get("status") != "active":
                return observation | {"status": "inactive"}
            same = _catalog_revision(entry) == requirement["revision"]
            return observation | {"status": "current" if same else "stale"}
        if kind != "knowledge":
            raise InputContractError(f"Unsupported requirement kind: {kind!r}")
        row = conn.execute("SELECT body FROM knowledge WHERE id=?", (logical_id,)).fetchone()
        document = json.loads(row["body"]) if row else None
        if document is None or not self.context._visible(document, team):
            # Never disclose whether an inaccessible record exists.
            return observation | {"status": "unknown"}
        if document.get("status") != "published":
            return observation | {"status": "revoked"}
        provenance = document.get("provenance") or {}
        if provenance.get("conflicts_with"):
            return observation | {"status": "conflict"}
        if _knowledge_revision(document) != requirement["revision"]:
            return observation | {"status": "stale"}
        if provenance.get("next_review_at") and provenance["next_review_at"] <= now:
            return observation | {"status": "expired"}
        return observation | {"status": "current"}

    # --------------------------------------------------------------- decisions

    def _record(self, conn, decision, actor, mode, task, attempt_no, candidate=None):
        decision = {
            **decision,
            "decision_id": "decision-" + uuid.uuid4().hex,
            "mode": mode,
            "enforced": mode == "strict",
        }
        stored = {**decision, "actor": actor, "candidate_revision": candidate}
        conn.execute(
            "INSERT INTO input_assessments(decision_id,team,task_id,attempt_no,action,outcome,"
            "enforced,body,checked_at) VALUES(?,?,?,?,?,?,?,?,?)",
            (
                decision["decision_id"],
                task["team"],
                task["id"],
                attempt_no,
                decision["action"],
                decision["outcome"],
                int(decision["enforced"]),
                json.dumps(stored, sort_keys=True),
                decision["checked_at"],
            ),
        )
        return decision

    def _assess(self, binding, requirements, observations, action, now, complete, findings):
        try:
            return assess_inputs(
                binding,
                requirements,
                observations,
                action,
                now,
                enumeration_complete=complete,
                findings=sorted(set(findings)),
            )
        except InputContractError:
            # Fail closed: a malformed manifest or observation never qualifies.
            safe_binding = {
                "team": str(binding.get("team", "unknown")),
                "repository": str(binding.get("repository", "unknown")),
                "task": str(binding.get("task", "unknown")),
                "task_version": int(binding.get("task_version", 1))
                if isinstance(binding.get("task_version"), int)
                and not isinstance(binding.get("task_version"), bool)
                and binding["task_version"] >= 1
                else 1,
            }
            return assess_inputs(
                safe_binding,
                [],
                [],
                action,
                now,
                enumeration_complete=False,
                findings=["INPUT_CONTRACT_INVALID"],
            )

    def _enter(self, conn, task) -> tuple[str, str | None] | None:
        """Return (mode, generation) for a gated repository, None for legacy mode."""
        repo = task["repository"]
        team = task["team"]
        mode = self.mode(repo, team)
        if not self.available:
            if mode == "strict" or recorded_mode(conn, team, repo) == "strict":
                raise TheoremGateError(503, "input_gate_unavailable")
            return None
        if repo not in self.settings.repositories:
            if recorded_mode(conn, team, repo) == "strict":
                raise TheoremGateError(503, "input_gate_unavailable")
            return None
        generation = self._generation(conn, team, repo)
        if mode == "off":
            return None
        return mode, generation

    # ----------------------------------------------------------------- claim

    def prepare_claim(self, conn, task, actor):
        """Assess a fresh manifest for a claim. Returns ``(decision, prepared)``.

        ``decision`` is a denied decision when strict refusal applies; ``prepared``
        is ``None`` for legacy mode. Nothing is persisted for a denied claim except
        the decision itself.
        """
        entered = self._enter(conn, task)
        if entered is None:
            return None, None
        mode, generation = entered
        now = float(self.store.clock())
        packet, collected, incomplete = self._collect(conn, task["team"], task["id"])
        requirements = self._requirements(task, collected, generation)
        observations = [
            self._observe(conn, task["team"], task, item, generation, now) for item in requirements
        ]
        latest = conn.execute(
            "SELECT MAX(attempt_no) FROM attempts WHERE team=? AND task_id=?",
            (task["team"], task["id"]),
        ).fetchone()[0]
        attempt_no = (latest or 0) + 1
        manifest_id = "manifest-" + uuid.uuid4().hex
        context_id = "context-" + uuid.uuid4().hex
        binding = {
            "team": task["team"],
            "repository": task["repository"],
            "task": task["id"],
            "attempt": attempt_no,
            "context_id": context_id,
            "manifest_id": manifest_id,
            "policy_generation": generation,
            "task_version": task["version"],
        }
        decision = self._assess(
            binding, requirements, observations, "claim", now, not incomplete, []
        )
        prepared = {
            "mode": mode,
            "packet": packet,
            "requirements": requirements,
            "incomplete": incomplete,
            "binding": binding,
            "decision": decision,
            "actor": actor,
            "now": now,
        }
        if mode == "strict" and decision["outcome"] != "eligible":
            denied = {**binding, "context_id": None, "manifest_id": None}
            recorded = self._record(conn, {**decision, "binding": denied}, actor, mode, task, None)
            return recorded, None
        return None, prepared

    def bind_claim(self, conn, task, attempt, prepared):
        """Persist the receipt, frozen manifest and attempt binding in the claim write."""
        binding = prepared["binding"]
        if attempt["attempt_no"] != binding["attempt"]:
            raise TheoremGateError(409, "attempt_binding_conflict")
        receipt = self.context.receipts.save(
            conn,
            task["team"],
            task["id"],
            {**prepared["packet"], "created_at": prepared["now"]},
            receipt_id=binding["context_id"],
        )
        manifest = {
            "schema": "input-manifest/1",
            "id": binding["manifest_id"],
            "team": task["team"],
            "task_id": task["id"],
            "repository": task["repository"],
            "attempt_no": attempt["attempt_no"],
            "context_id": receipt["id"],
            "receipt_digest": receipt["digest"],
            "policy_generation": binding["policy_generation"],
            "base_revision": task["base_revision"],
            "enumeration_complete": not prepared["incomplete"],
            "incomplete_reasons": prepared["incomplete"],
            "requirements": prepared["requirements"],
            "created_at": prepared["now"],
        }
        conn.execute(
            "INSERT INTO input_manifests(id,team,task_id,attempt_no,body,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                manifest["id"],
                task["team"],
                task["id"],
                attempt["attempt_no"],
                json.dumps(manifest, sort_keys=True),
                prepared["now"],
            ),
        )
        conn.executemany(
            "INSERT INTO manifest_requirements(manifest_id,requirement_id,kind,logical_id,"
            "revision,mandatory) VALUES(?,?,?,?,?,?)",
            [
                (
                    manifest["id"],
                    item["id"],
                    item["kind"],
                    item["logical_id"],
                    item["revision"],
                    int(item["mandatory"]),
                )
                for item in prepared["requirements"]
            ],
        )
        stored_binding = {
            "manifest_id": manifest["id"],
            "context_id": receipt["id"],
            "receipt_digest": receipt["digest"],
            "policy_generation": binding["policy_generation"],
            "base_revision": task["base_revision"],
        }
        conn.execute(
            "INSERT INTO attempt_bindings(team,task_id,attempt_no,manifest_id,body,created_at) "
            "VALUES(?,?,?,?,?,?)",
            (
                task["team"],
                task["id"],
                attempt["attempt_no"],
                manifest["id"],
                json.dumps(stored_binding, sort_keys=True),
                prepared["now"],
            ),
        )
        attempt["input_binding"] = stored_binding
        return self._record(
            conn,
            prepared["decision"],
            prepared["actor"],
            prepared["mode"],
            task,
            attempt["attempt_no"],
        )

    # ---------------------------------------------------------- transitions

    def _bound(self, conn, team, task_id, attempt_no):
        row = conn.execute(
            "SELECT b.body AS binding, m.body AS manifest FROM attempt_bindings b "
            "JOIN input_manifests m ON m.id=b.manifest_id "
            "WHERE b.team=? AND b.task_id=? AND b.attempt_no=?",
            (team, task_id, attempt_no),
        ).fetchone()
        if row is None:
            return None, None
        try:
            bound = json.loads(row["binding"])
            manifest = json.loads(row["manifest"])
        except (ValueError, TypeError) as exc:
            raise InputContractError("Malformed manifest or binding JSON") from exc
        if not isinstance(bound, dict) or not isinstance(manifest, dict):
            raise InputContractError("Manifest and binding must be JSON objects")
        return bound, manifest

    @staticmethod
    def _validate_stored_manifest(bound: dict[str, Any], manifest: dict[str, Any]) -> None:
        for key in ("context_id", "manifest_id", "policy_generation"):
            if key not in bound:
                raise InputContractError(f"Missing binding key: {key}")
        for key in ("team", "task_id", "attempt_no", "requirements", "enumeration_complete"):
            if key not in manifest:
                raise InputContractError(f"Missing manifest key: {key}")
        if not isinstance(manifest["requirements"], list) or not isinstance(
            manifest["enumeration_complete"], bool
        ):
            raise InputContractError("Invalid manifest requirements or enumeration_complete")
        for item in manifest["requirements"]:
            if not isinstance(item, dict):
                raise InputContractError("Manifest requirement must be an object")
            for key in ("id", "kind", "logical_id", "revision", "mandatory"):
                if key not in item:
                    raise InputContractError(f"Missing requirement key: {key}")
            if (
                not isinstance(item["id"], str)
                or not isinstance(item["kind"], str)
                or not isinstance(item["logical_id"], str)
                or not isinstance(item["revision"], str)
                or not isinstance(item["mandatory"], bool)
            ):
                raise InputContractError("Invalid requirement field type")

    def evaluate(self, conn, task, attempt, action, actor=None, generation=None):
        """Assess the current attempt's frozen manifest against current state."""
        now = float(self.store.clock())
        attempt_no = attempt["attempt_no"] if attempt else None
        findings: list[str] = []
        binding = {
            "team": task["team"],
            "repository": task["repository"],
            "task": task["id"],
            "attempt": attempt_no,
            "task_version": task["version"],
        }
        requirements: list[dict[str, Any]] = []
        observations: list[dict[str, Any]] = []
        complete = True
        try:
            bound, manifest = (
                self._bound(conn, task["team"], task["id"], attempt_no)
                if attempt_no
                else (None, None)
            )
            if manifest is None:
                findings.append("ATTEMPT_UNBOUND")
            else:
                assert bound is not None  # bindings and manifests are written together
                self._validate_stored_manifest(bound, manifest)
                if (
                    manifest["team"] != task["team"]
                    or manifest["task_id"] != task["id"]
                    or manifest["attempt_no"] != attempt_no
                ):
                    findings.append("BINDING_MISMATCH")
                binding.update(
                    context_id=bound["context_id"],
                    manifest_id=bound["manifest_id"],
                    policy_generation=bound["policy_generation"],
                )
                requirements = manifest["requirements"]
                complete = manifest["enumeration_complete"]
                observations = [
                    self._observe(conn, task["team"], task, item, generation, now)
                    for item in requirements
                ]
                _, collected, incomplete = self._collect(conn, task["team"], task["id"])
                if incomplete:
                    complete = False
                current = self._requirements(task, collected, generation)
                known_mandatory = {
                    (item["kind"], item["logical_id"]) for item in requirements if item["mandatory"]
                }
                if any(
                    item["mandatory"] and (item["kind"], item["logical_id"]) not in known_mandatory
                    for item in current
                ):
                    findings.append("MEMBERSHIP_CHANGED")
        except InputContractError:
            return self._assess(binding, [], [], action, now, False, ["INPUT_CONTRACT_INVALID"])
        if attempt and actor is not None:
            duties = {
                "verify": {attempt.get("claimed_by")},
                "approve": {attempt.get("claimed_by"), attempt.get("verifier")},
            }.get(action, set())
            if actor in duties:
                findings.append("SEPARATION_OF_DUTIES")
        return self._assess(binding, requirements, observations, action, now, complete, findings)

    def check_transition(self, conn, task, attempt, action, actor, candidate=None):
        """Assess and record one protected transition. Returns ``(decision, refused)``."""
        entered = self._enter(conn, task)
        if entered is None:
            return None, False
        mode, generation = entered
        decision = self.evaluate(conn, task, attempt, action, actor, generation)
        recorded = self._record(
            conn,
            decision,
            actor,
            mode,
            task,
            attempt["attempt_no"] if attempt else None,
            candidate,
        )
        return recorded, mode == "strict" and recorded["outcome"] != "eligible"

    # ------------------------------------------------------------------ reads

    def view(self, team, task_id):
        """Read-only current eligibility for the task's next action. Never persisted."""
        from .attempts import latest_attempt

        with self.store._connection() as conn:
            conn.execute("BEGIN")
            task = self.store._fetch(conn, team, task_id)[1]
            repo = task["repository"]
            mode = self.mode(repo, team)
            recorded_strict = recorded_mode(conn, team, repo) == "strict"
            if not self.available:
                if mode == "strict" or recorded_strict:
                    raise TheoremGateError(503, "input_gate_unavailable")
                now = float(self.store.clock())
                action = {
                    "claimed": "submit",
                    "awaiting_verification": "verify",
                    "ready_for_review": "approve",
                    "approved": "act_on_approval",
                }.get(task["state"], "claim")
                decision = self._assess(
                    {
                        "team": team,
                        "repository": repo,
                        "task": task_id,
                        "task_version": task["version"],
                    },
                    [],
                    [],
                    action,
                    now,
                    True,
                    [],
                )
                decision = {**decision, "mode": mode, "enforced": False}
                return {
                    "mode": mode,
                    "enforced": False,
                    "persisted": False,
                    "decision": decision,
                    "markdown": status_markdown(decision),
                }
            if repo not in self.settings.repositories:
                if recorded_strict:
                    raise TheoremGateError(503, "input_gate_unavailable")
                now = float(self.store.clock())
                decision = self._assess(
                    {
                        "team": team,
                        "repository": repo,
                        "task": task_id,
                        "task_version": task["version"],
                    },
                    [],
                    [],
                    "claim",
                    now,
                    False,
                    [],
                )
                decision = {**decision, "mode": mode, "enforced": False}
                return {
                    "mode": mode,
                    "enforced": False,
                    "persisted": False,
                    "decision": decision,
                    "markdown": status_markdown(decision),
                }
            current_digest = digest(self._material(repo, team))
            row = conn.execute(
                "SELECT generation_no, material_digest, mode FROM policy_generations "
                "WHERE team=? AND repository=? ORDER BY generation_no DESC LIMIT 1",
                (team, repo),
            ).fetchone()
            matches = (
                row is not None and row["material_digest"] == current_digest and row["mode"] == mode
            )
            generation = f"{self._epoch(conn)}.g{row['generation_no']}" if matches else None
            if mode == "off" and generation is None:
                generation = "off"
            action = {
                "claimed": "submit",
                "awaiting_verification": "verify",
                "ready_for_review": "approve",
                "approved": "act_on_approval",
            }.get(task["state"], "claim")
            if action == "claim":
                _, collected, incomplete = self._collect(conn, team, task_id)
                requirements = self._requirements(task, collected, generation)
                now = float(self.store.clock())
                observations = [
                    self._observe(conn, team, task, item, generation, now) for item in requirements
                ]
                binding = {
                    "team": team,
                    "repository": repo,
                    "task": task_id,
                    "task_version": task["version"],
                    "policy_generation": generation,
                }
                decision = self._assess(
                    binding, requirements, observations, "claim", now, not incomplete, []
                )
            else:
                decision = self.evaluate(
                    conn, task, latest_attempt(conn, team, task_id), action, None, generation
                )
        decision = {**decision, "mode": mode, "enforced": mode == "strict"}
        return {
            "mode": mode,
            "enforced": mode == "strict",
            "persisted": False,
            "decision": decision,
            "markdown": status_markdown(decision),
        }

    def decisions(self, team, task_id):
        with self.store._connection() as conn:
            conn.execute("BEGIN")
            self.store._fetch(conn, team, task_id)
            items = []
            for row in conn.execute(
                "SELECT body FROM input_assessments WHERE team=? AND task_id=? ORDER BY seq",
                (team, task_id),
            ):
                body = json.loads(row["body"])
                body.pop("candidate_revision", None)
                items.append(body)
            return {"items": items}
