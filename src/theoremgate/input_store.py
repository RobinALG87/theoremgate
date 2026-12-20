"""Connection-bound input eligibility: policy generations, manifests and decisions.

Every local check here runs on the caller's SQLite connection, inside the Store's
existing ``BEGIN IMMEDIATE`` write transaction for protected transitions. Nothing
opens a second local connection while a protected transition is being decided.
External memory observations (P3) are collected *before* acquiring the write lock
and are always marked ``assurance="observed"``. The pure decision logic lives in
:mod:`theoremgate.input_policy`.

Records are additive and append-only: manifests and attempt bindings are frozen
when created; assessments are appended and never rewritten. Older ``input-manifest/1``
attempts remain readable and enforceable.
"""

from __future__ import annotations

import json
import math
import uuid
from typing import Any

from .input_policy import InputContractError, assess_inputs, status_markdown
from .memory_adapter import (
    DEFAULT_MAX_LINEAGE_DEPTH,
    MemoryAdapter,
    MemoryBatchResult,
    MemoryObservation,
    MemoryScopeConfig,
    MemoryScopeRequest,
)
from .store import TheoremGateError
from .theoremgate_models import digest

SCHEMA_VERSION = 2
MANIFEST_V1 = "input-manifest/1"
MANIFEST_V2 = "input-manifest/2"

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
_V2_OPTIONAL_COLUMNS = (
    ("provider", "TEXT"),
    ("scope", "TEXT"),
    ("source_kind", "TEXT"),
    ("source_id", "TEXT"),
)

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
    provider TEXT, scope TEXT, source_kind TEXT, source_id TEXT,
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


def _migrate_manifest_requirements_v2(conn) -> None:
    """Add nullable v2 identity columns idempotently without losing v1 rows."""
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(manifest_requirements)").fetchall()
    }
    for name, col_type in _V2_OPTIONAL_COLUMNS:
        if name not in columns:
            conn.execute(f"ALTER TABLE manifest_requirements ADD COLUMN {name} {col_type}")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS manifest_requirement_provider_source "
        "ON manifest_requirements(provider, scope, source_kind, source_id, manifest_id)"
    )


def ensure_schema(conn) -> bool:
    """Create/upgrade additive tables; return False when an unsupported schema is present.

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
        _migrate_manifest_requirements_v2(conn)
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
    if version == 1:
        _migrate_manifest_requirements_v2(conn)
        conn.execute(
            "UPDATE input_eligibility_meta SET value=? WHERE key='schema_version'",
            (str(SCHEMA_VERSION),),
        )
        return True
    if version == SCHEMA_VERSION:
        _migrate_manifest_requirements_v2(conn)
        return True
    return False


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


def _requirement_identity(item: dict[str, Any]) -> tuple[str, ...]:
    if "provider" in item:
        return (
            str(item["provider"]),
            str(item["scope"]),
            str(item["kind"]),
            str(item["source_kind"]),
            str(item["source_id"]),
        )
    return (str(item["kind"]), str(item["logical_id"]))


def _safe_memory_logical_id(provider: str, scope: str, source_id: str) -> str:
    candidate = f"{provider}:{scope}:{source_id}"
    if len(candidate) <= 160:
        return candidate
    return f"{provider}:{digest(candidate)[:24]}"


def _parse_scope_config(raw: Any) -> MemoryScopeConfig | None:
    if isinstance(raw, str):
        return MemoryScopeConfig(scope_id=raw, enumeration_declared=False)
    if isinstance(raw, dict):
        memory_ids = tuple(
            dict.fromkeys(m.strip() for m in raw.get("memory_ids", ()) if isinstance(m, str))
        )
        return MemoryScopeConfig(
            scope_id=str(raw["scope_id"]),
            user_id=raw.get("user_id"),
            agent_id=raw.get("agent_id"),
            tenant_id=str(raw.get("tenant_id", "local")),
            project_id=raw.get("project_id"),
            session_id=raw.get("session_id"),
            memory_ids=memory_ids,
            enumeration_declared="memory_ids" in raw,
        )
    return None


def _memory_obs_to_dict(
    requirement_id: str,
    obs: MemoryObservation,
    *,
    force_observed: bool = True,
) -> dict[str, Any]:
    # External providers can never claim local_atomic across a separate DB boundary.
    assurance = "observed" if force_observed else obs.assurance
    out: dict[str, Any] = {
        "id": requirement_id,
        "status": obs.status,
        "observed_at": float(obs.observed_at),
        "assurance": assurance,
    }
    if obs.reason is not None:
        out["reason"] = obs.reason
    if obs.valid_until is not None:
        out["valid_until"] = float(obs.valid_until)
    if obs.quarantine_reason is not None:
        out["quarantine_reason"] = obs.quarantine_reason
    return out


class InputGate:
    """Server-side input eligibility for protected Store transitions."""

    def __init__(
        self,
        settings,
        store,
        context_service,
        definition_of_done,
        *,
        memory_adapters: dict[str, MemoryAdapter] | None = None,
    ):
        self.settings = settings
        self.store = store
        self.context = context_service
        self.definition_of_done = list(definition_of_done)
        self.memory_adapters: dict[str, MemoryAdapter] = dict(memory_adapters or {})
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

    def memory_sources(self, repository: str, team: str) -> list[dict[str, Any]]:
        if repository not in self.settings.repositories:
            return []
        policy = self.settings.repository_policy(repository, team)
        ip = policy.get("input_policy") or {}
        if ip.get("version") != 2:
            return []
        return list(ip.get("memory_sources", []))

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

    # ------------------------------------------------------- memory collection

    def _resolve_scope(self, provider: str, team: str, repository: str, purpose: str):
        providers = self.settings.integrations.get("memory_providers") or {}
        provider_cfg = providers.get(provider)
        if not isinstance(provider_cfg, dict):
            return None, None
        raw = provider_cfg.get("scopes", {}).get(team, {}).get(repository, {}).get(purpose)
        if raw is None:
            return provider_cfg, None
        return provider_cfg, _parse_scope_config(raw)

    def _call_memory_source(
        self,
        source: dict[str, Any],
        *,
        team: str,
        repository: str,
        task_id: str,
        attempt_no: int | None,
        action: str,
        now: float,
        pinned: tuple[dict[str, Any], ...] = (),
        previous_journal_seq: int | None = None,
    ) -> tuple[MemoryBatchResult, MemoryBatchResult | None, MemoryScopeConfig | None]:
        """Collect external memory observations (never holds TheoremGate's write lock)."""
        provider = source["provider"]
        purpose = source["purpose"]
        provider_cfg, scope_cfg = self._resolve_scope(provider, team, repository, purpose)
        adapter = self.memory_adapters.get(provider)
        if (
            provider_cfg is None
            or not provider_cfg.get("enabled", False)
            or scope_cfg is None
            or adapter is None
        ):
            missing = MemoryBatchResult(
                enumeration_complete=False,
                observations=(),
                assurance="observed",
                provider_error="PROVIDER_UNAVAILABLE",
            )
            return missing, (missing if pinned else None), scope_cfg
        req = MemoryScopeRequest(
            team=team,
            repository=repository,
            purpose=purpose,
            scope=scope_cfg.scope_id,
            scope_config=scope_cfg,
            task_id=task_id,
            attempt_no=attempt_no,
            action=action,
            now=now,
            timeout_seconds=float(provider_cfg.get("timeout_seconds", 5.0)),
            max_age_seconds=float(source["max_observation_age_seconds"]),
            max_depth=int(provider_cfg.get("max_depth", DEFAULT_MAX_LINEAGE_DEPTH)),
            previous_journal_seq=previous_journal_seq,
        )
        try:
            enumerated = adapter.enumerate_and_observe(req)
        except Exception:
            enumerated = MemoryBatchResult(
                enumeration_complete=False,
                observations=(),
                assurance="observed",
                provider_error="PROVIDER_UNAVAILABLE",
            )
        pinned_res: MemoryBatchResult | None = None
        if pinned:
            try:
                pinned_res = adapter.observe_pinned(req, pinned)
            except Exception:
                pinned_res = MemoryBatchResult(
                    enumeration_complete=False,
                    observations=(),
                    assurance="observed",
                    provider_error="PROVIDER_UNAVAILABLE",
                )
        return enumerated, pinned_res, scope_cfg

    def prefetch_memory(self, team: str, task_id: str, action: str) -> dict[str, Any] | None:
        """Read external memory snapshots *before* acquiring BEGIN IMMEDIATE."""
        if not self.available:
            return None
        from .attempts import latest_attempt

        with self.store._connection() as conn:
            conn.execute("BEGIN")
            row = conn.execute(
                "SELECT body FROM tasks WHERE team=? AND id=?", (team, task_id)
            ).fetchone()
            if row is None:
                return None
            task = json.loads(row["body"])
            repo = task["repository"]
            mode = self.mode(repo, team)
            sources = self.memory_sources(repo, team)
            if mode == "off" or not sources:
                return None
            effective_action = (
                {
                    "claimed": "submit",
                    "awaiting_verification": "verify",
                    "ready_for_review": "approve",
                    "approved": "act_on_approval",
                }.get(task["state"], "claim")
                if action == "view"
                else action
            )
            attempt = None if effective_action == "claim" else latest_attempt(conn, team, task_id)
            attempt_no = attempt["attempt_no"] if attempt else None
            manifest_id: str | None = None
            pinned_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
            prev_seq_by_key: dict[tuple[str, str], int] = {}
            if attempt_no is not None:
                try:
                    bound, manifest = self._bound(conn, team, task_id, attempt_no)
                except InputContractError:
                    bound, manifest = None, None
                if bound is not None and isinstance(bound.get("manifest_id"), str):
                    manifest_id = bound["manifest_id"]
                if manifest is not None and isinstance(manifest.get("requirements"), list):
                    for item in manifest["requirements"]:
                        if (
                            isinstance(item, dict)
                            and item.get("kind") == "memory"
                            and isinstance(item.get("provider"), str)
                            and isinstance(item.get("scope"), str)
                        ):
                            source_match = next(
                                (
                                    s
                                    for s in sources
                                    if s["provider"] == item["provider"]
                                    and (
                                        (
                                            self._resolve_scope(
                                                s["provider"], team, repo, s["purpose"]
                                            )[1]
                                            or MemoryScopeConfig(scope_id="")
                                        ).scope_id
                                        == item["scope"]
                                    )
                                ),
                                None,
                            )
                            if source_match is not None:
                                key = (source_match["provider"], source_match["purpose"])
                                pinned_by_key.setdefault(key, []).append(item)
                                jseq = item.get("journal_seq")
                                if isinstance(jseq, int) and not isinstance(jseq, bool):
                                    prev = prev_seq_by_key.get(key)
                                    prev_seq_by_key[key] = jseq if prev is None else max(prev, jseq)
        now = float(self.store.clock())
        snapshots: dict[tuple[str, str], dict[str, Any]] = {}
        for source in sources:
            key = (source["provider"], source["purpose"])
            pinned = tuple(pinned_by_key.get(key, ()))
            enumerated, pinned_res, scope_cfg = self._call_memory_source(
                source,
                team=team,
                repository=repo,
                task_id=task_id,
                attempt_no=attempt_no,
                action=action,
                now=now,
                pinned=pinned,
                previous_journal_seq=prev_seq_by_key.get(key),
            )
            snapshots[key] = {
                "source": source,
                "scope_cfg": scope_cfg,
                "enumerated": enumerated,
                "pinned": pinned_res,
                "pinned_ids": tuple(
                    sorted(
                        str(i["source_id"]) for i in pinned if isinstance(i.get("source_id"), str)
                    )
                ),
                "now": now,
            }
        return {
            "snapshots": snapshots,
            "now": now,
            "attempt_no": attempt_no,
            "manifest_id": manifest_id,
        }

    def _memory_snapshot_map(
        self,
        team: str,
        task: dict[str, Any],
        action: str,
        now: float,
        memory_snapshots: dict[str, Any] | None,
        pinned_reqs: list[dict[str, Any]] | None = None,
    ) -> dict[tuple[str, str], dict[str, Any]]:
        sources = self.memory_sources(task["repository"], team)
        if not sources:
            return {}
        if memory_snapshots is not None:
            return dict(memory_snapshots["snapshots"])
        # Fallback for direct InputGate/Store unit calls that did not prefetch.
        snaps: dict[tuple[str, str], dict[str, Any]] = {}
        for source in sources:
            key = (source["provider"], source["purpose"])
            _, scope_cfg = self._resolve_scope(
                source["provider"], team, task["repository"], source["purpose"]
            )
            scope_id = scope_cfg.scope_id if scope_cfg else ""
            pinned = tuple(
                item
                for item in (pinned_reqs or ())
                if item.get("kind") == "memory"
                and item.get("provider") == source["provider"]
                and item.get("scope") == scope_id
            )
            prev_seqs = [
                item["journal_seq"]
                for item in pinned
                if isinstance(item.get("journal_seq"), int)
                and not isinstance(item.get("journal_seq"), bool)
            ]
            enumerated, pinned_res, scope_cfg = self._call_memory_source(
                source,
                team=team,
                repository=task["repository"],
                task_id=task["id"],
                attempt_no=None,
                action=action,
                now=now,
                pinned=pinned,
                previous_journal_seq=max(prev_seqs) if prev_seqs else None,
            )
            snaps[key] = {
                "source": source,
                "scope_cfg": scope_cfg,
                "enumerated": enumerated,
                "pinned": pinned_res,
                "pinned_ids": tuple(
                    sorted(
                        str(i["source_id"]) for i in pinned if isinstance(i.get("source_id"), str)
                    )
                ),
                "now": now,
            }
        return snaps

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

    def _requirements(
        self,
        task,
        collected,
        generation,
        *,
        memory_snaps: dict[tuple[str, str], dict[str, Any]] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[str], list[str]]:
        """Build ordered manifest requirements plus claim-time memory observations.

        Emits ``input-manifest/1`` shape when no memory sources are configured,
        preserving byte-identical v1 behavior for existing repositories.
        """
        use_v2 = bool(memory_snaps)
        entries: list[dict[str, Any]] = []
        mem_obs_by_id: dict[str, dict[str, Any]] = {}
        incomplete_extra: list[str] = []
        findings_extra: list[str] = []

        def _base(kind: str, logical_id: str, revision: str, mandatory: bool) -> dict[str, Any]:
            item: dict[str, Any] = {
                "kind": kind,
                "logical_id": logical_id,
                "revision": revision,
                "mandatory": mandatory,
            }
            if use_v2:
                scope = task["team"] if kind in {"task", "policy"} else "org"
                item.update(
                    provider="theoremgate",
                    scope=scope,
                    source_kind=kind,
                    source_id=logical_id,
                )
            return item

        fixed = [
            _base("task", task["id"], self._task_revision(task), True),
            _base("policy", task["repository"], generation or "unknown", True),
        ]
        dynamic: list[dict[str, Any]] = []
        for item in collected["components"]:
            dynamic.append(
                _base("catalog", item["id"], f"{item['version']}:{item['digest']}", True)
            )
        for item in collected["knowledge"]:
            dynamic.append(
                _base(
                    "knowledge",
                    item["id"],
                    f"{item['version']}:{item['digest']}",
                    item["reason"] in MANDATORY_KNOWLEDGE_REASONS,
                )
            )

        mem_obs_pending: list[tuple[tuple[str, ...], dict[str, Any], dict[str, Any] | None]] = []
        if memory_snaps:
            for (provider, purpose), snap in sorted(memory_snaps.items()):
                source = snap["source"]
                scope_cfg: MemoryScopeConfig | None = snap["scope_cfg"]
                scope_id = scope_cfg.scope_id if scope_cfg else f"unresolved-{purpose}"
                enumerated: MemoryBatchResult = snap["enumerated"]
                if enumerated.provider_error is not None:
                    if source["mandatory"]:
                        incomplete_extra.append(f"memory_provider_error:{provider}:{purpose}")
                        findings_extra.append(
                            enumerated.provider_error
                            if enumerated.provider_error
                            in {
                                "PROVIDER_UNAVAILABLE",
                                "INPUT_CONTRACT_INVALID",
                                "COVERAGE_INCOMPLETE",
                            }
                            else "PROVIDER_UNAVAILABLE"
                        )
                    continue
                if not enumerated.enumeration_complete and source["mandatory"]:
                    incomplete_extra.append(f"memory_incomplete:{provider}:{purpose}")
                for obs in enumerated.observations:
                    req_item: dict[str, Any] = {
                        "kind": "memory",
                        "logical_id": _safe_memory_logical_id(provider, scope_id, obs.source_id),
                        "revision": obs.revision,
                        "mandatory": bool(source["mandatory"]),
                        "provider": provider,
                        "scope": scope_id,
                        "source_kind": obs.source_kind,
                        "source_id": obs.source_id,
                        "required_assurance": source["required_assurance"],
                        "max_observation_age_seconds": float(source["max_observation_age_seconds"]),
                    }
                    req_item["eligibility_generation"] = obs.eligibility_generation
                    req_item["review_ref"] = obs.review_ref
                    if obs.origin_ref is not None:
                        req_item["origin_ref"] = obs.origin_ref
                    if obs.dependency_revision is not None:
                        req_item["dependency_revision"] = obs.dependency_revision
                    if obs.journal_seq is not None:
                        req_item["journal_seq"] = obs.journal_seq
                    mem_obs_pending.append(
                        (
                            (provider, scope_id, "memory", obs.source_kind, obs.source_id),
                            req_item,
                            _memory_obs_to_dict("", obs, force_observed=True),
                        )
                    )

        dynamic.sort(key=_requirement_identity)
        mem_obs_pending.sort(key=lambda t: t[0])
        entries.extend(fixed)
        entries.extend(dynamic)
        ordered_requirements: list[dict[str, Any]] = []
        for idx, item in enumerate(entries, start=1):
            ordered_requirements.append({"id": f"r{idx}", **item})
        start_mem = len(ordered_requirements) + 1
        for offset, (_, req_item, obs_dict) in enumerate(mem_obs_pending):
            rid = f"r{start_mem + offset}"
            ordered_requirements.append({"id": rid, **req_item})
            if obs_dict is not None:
                obs_dict["id"] = rid
                mem_obs_by_id[rid] = obs_dict
        return (
            ordered_requirements,
            mem_obs_by_id,
            sorted(set(incomplete_extra)),
            sorted(set(findings_extra)),
        )

    # ------------------------------------------------------------ observation

    def _observe(self, conn, team, task, requirement, generation, now) -> dict[str, Any]:
        """Read one local requirement's current state on the same connection."""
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

    def _observe_memory_requirement(
        self,
        requirement: dict[str, Any],
        memory_snaps: dict[tuple[str, str], dict[str, Any]],
        now: float,
    ) -> tuple[dict[str, Any], list[str]]:
        provider = requirement["provider"]
        scope_id = requirement["scope"]
        source_id = requirement["source_id"]
        extra_findings: list[str] = []
        matching_snap = None
        for snap in memory_snaps.values():
            sc: MemoryScopeConfig | None = snap["scope_cfg"]
            if (
                snap["source"]["provider"] == provider
                and sc is not None
                and sc.scope_id == scope_id
            ):
                matching_snap = snap
                break
        if matching_snap is None:
            if requirement["mandatory"]:
                extra_findings.append("PROVIDER_UNAVAILABLE")
            return {
                "id": requirement["id"],
                "status": "unknown",
                "reason": "PROVIDER_UNAVAILABLE",
                "observed_at": now,
                "assurance": "observed",
            }, extra_findings
        pinned_res: MemoryBatchResult | None = matching_snap["pinned"]
        if pinned_res is None:
            if requirement["mandatory"]:
                extra_findings.append("PROVIDER_UNAVAILABLE")
            return {
                "id": requirement["id"],
                "status": "unknown",
                "reason": "PROVIDER_UNAVAILABLE",
                "observed_at": now,
                "assurance": "observed",
            }, extra_findings
        if pinned_res.provider_error is not None:
            code = (
                pinned_res.provider_error
                if pinned_res.provider_error
                in {"PROVIDER_UNAVAILABLE", "INPUT_CONTRACT_INVALID", "COVERAGE_INCOMPLETE"}
                else "PROVIDER_UNAVAILABLE"
            )
            if requirement["mandatory"]:
                extra_findings.append(code)
            return {
                "id": requirement["id"],
                "status": "unknown",
                "reason": code,
                "observed_at": now,
                "assurance": "observed",
            }, extra_findings
        matched = next(
            (obs for obs in pinned_res.observations if obs.source_id == source_id),
            None,
        )
        if matched is None:
            return {
                "id": requirement["id"],
                "status": "unknown",
                "reason": "SOURCE_UNAVAILABLE",
                "observed_at": now,
                "assurance": "observed",
            }, extra_findings
        # Enforce immutable pinned revision/generation/refs even if adapter didn't re-check.
        obs_dict = _memory_obs_to_dict(requirement["id"], matched, force_observed=True)
        if matched.status in {"current", "revalidated"}:
            if (
                matched.revision != requirement["revision"]
                or (
                    "eligibility_generation" in requirement
                    and matched.eligibility_generation != requirement["eligibility_generation"]
                )
                or (
                    "dependency_revision" in requirement
                    and matched.dependency_revision != requirement["dependency_revision"]
                )
                or ("origin_ref" in requirement and matched.origin_ref != requirement["origin_ref"])
                or ("review_ref" in requirement and matched.review_ref != requirement["review_ref"])
            ):
                obs_dict["status"] = "stale"
                obs_dict["reason"] = "SOURCE_REVISED"
        req_seq = requirement.get("journal_seq")
        if (
            req_seq is not None
            and matched.journal_seq is not None
            and matched.journal_seq < req_seq
        ):
            if requirement["mandatory"]:
                extra_findings.append("PROVIDER_UNAVAILABLE")
            if obs_dict["status"] not in {"quarantined", "revoked", "conflict", "inactive"}:
                obs_dict["status"] = "unknown"
                obs_dict["reason"] = "PROVIDER_UNAVAILABLE"
        return obs_dict, extra_findings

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

    def prepare_claim(self, conn, task, actor, *, memory_snapshots=None):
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
        memory_snaps = self._memory_snapshot_map(task["team"], task, "claim", now, memory_snapshots)
        requirements, mem_obs, mem_incomplete, mem_findings = self._requirements(
            task, collected, generation, memory_snaps=memory_snaps
        )
        all_incomplete = sorted(set(incomplete) | set(mem_incomplete))
        observations = [
            mem_obs[item["id"]]
            if item["kind"] == "memory"
            else self._observe(conn, task["team"], task, item, generation, now)
            for item in requirements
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
            binding, requirements, observations, "claim", now, not all_incomplete, mem_findings
        )
        manifest_schema = MANIFEST_V2 if memory_snaps else MANIFEST_V1
        prepared = {
            "mode": mode,
            "manifest_schema": manifest_schema,
            "packet": packet,
            "requirements": requirements,
            "incomplete": all_incomplete,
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
            "schema": prepared.get("manifest_schema", MANIFEST_V1),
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
            "revision,mandatory,provider,scope,source_kind,source_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    manifest["id"],
                    item["id"],
                    item["kind"],
                    item["logical_id"],
                    item["revision"],
                    int(item["mandatory"]),
                    item.get("provider"),
                    item.get("scope"),
                    item.get("source_kind"),
                    item.get("source_id"),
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
        schema = manifest.get("schema")
        if schema not in (MANIFEST_V1, MANIFEST_V2):
            raise InputContractError(f"Unsupported manifest schema: {schema!r}")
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
            if schema == MANIFEST_V2:
                for key in ("provider", "scope", "source_kind", "source_id"):
                    if key not in item or not isinstance(item[key], str):
                        raise InputContractError(f"Missing or invalid v2 requirement key: {key}")
                for int_key in ("journal_seq", "eligibility_generation"):
                    val = item.get(int_key)
                    if val is not None and (
                        not isinstance(val, int) or isinstance(val, bool) or val < 0
                    ):
                        raise InputContractError(f"Invalid v2 requirement key: {int_key}")
                for str_key in ("origin_ref", "dependency_revision", "review_ref"):
                    val = item.get(str_key)
                    if val is not None and (
                        not isinstance(val, str) or "\x00" in val or len(val) > 256
                    ):
                        raise InputContractError(f"Invalid v2 requirement key: {str_key}")
                max_age = item.get("max_observation_age_seconds")
                if max_age is not None and (
                    isinstance(max_age, bool)
                    or not isinstance(max_age, int | float)
                    or not math.isfinite(max_age)
                    or max_age <= 0
                    or max_age > 86400.0
                ):
                    raise InputContractError(
                        "Invalid v2 requirement key: max_observation_age_seconds"
                    )
                req_assur = item.get("required_assurance")
                if req_assur is not None and req_assur not in {"local_atomic", "observed"}:
                    raise InputContractError("Invalid v2 requirement key: required_assurance")
            elif item["kind"] == "memory":
                raise InputContractError("memory requirement not permitted in input-manifest/1")

    def evaluate(
        self,
        conn,
        task,
        attempt,
        action,
        actor=None,
        generation=None,
        *,
        memory_snapshots=None,
        skip_memory: bool = False,
    ):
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
                snapshot_mismatch = memory_snapshots is not None and (
                    memory_snapshots.get("attempt_no") != attempt_no
                    or memory_snapshots.get("manifest_id") != bound["manifest_id"]
                )
                if skip_memory:
                    memory_snaps: dict[tuple[str, str], dict[str, Any]] = {}
                elif snapshot_mismatch:
                    findings.append("PROVIDER_UNAVAILABLE")
                    complete = False
                    memory_snaps = {}
                else:
                    memory_snaps = self._memory_snapshot_map(
                        task["team"],
                        task,
                        action,
                        now,
                        memory_snapshots,
                        pinned_reqs=requirements,
                    )
                for item in requirements:
                    if item["kind"] == "memory":
                        obs_dict, mem_findings = self._observe_memory_requirement(
                            item, memory_snaps, now
                        )
                        observations.append(obs_dict)
                        findings.extend(mem_findings)
                    else:
                        observations.append(
                            self._observe(conn, task["team"], task, item, generation, now)
                        )
                _, collected, incomplete = self._collect(conn, task["team"], task["id"])
                if incomplete:
                    complete = False
                current, _, mem_incomplete, mem_findings = self._requirements(
                    task, collected, generation, memory_snaps=memory_snaps
                )
                if mem_incomplete:
                    complete = False
                findings.extend(mem_findings)
                known_mandatory = {
                    _requirement_identity(item) for item in requirements if item["mandatory"]
                }
                manifest_is_v2 = manifest["schema"] == MANIFEST_V2
                for item in current:
                    if not item["mandatory"]:
                        continue
                    if (skip_memory or snapshot_mismatch) and manifest_is_v2:
                        # Avoid spurious MEMBERSHIP_CHANGED when comparing v1 local tuples
                        # against a v2 manifest whose memory snapshots were skipped/rejected.
                        if (
                            item["kind"] != "memory"
                            and (item["kind"], item["logical_id"]) in known_mandatory
                        ):
                            continue
                        if item["kind"] == "memory":
                            continue
                        if any(
                            req["kind"] == item["kind"]
                            and req["logical_id"] == item["logical_id"]
                            and req["mandatory"]
                            for req in requirements
                        ):
                            continue
                    cur_id = _requirement_identity(item)
                    if cur_id not in known_mandatory:
                        # Handle v1 manifest compared against v2 current local requirement.
                        if (
                            not manifest_is_v2
                            and item["kind"] != "memory"
                            and (item["kind"], item["logical_id"]) in known_mandatory
                        ):
                            continue
                        findings.append("MEMBERSHIP_CHANGED")
                        break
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

    def check_transition(
        self, conn, task, attempt, action, actor, candidate=None, *, memory_snapshots=None
    ):
        """Assess and record one protected transition. Returns ``(decision, refused)``."""
        entered = self._enter(conn, task)
        if entered is None:
            return None, False
        mode, generation = entered
        decision = self.evaluate(
            conn,
            task,
            attempt,
            action,
            actor,
            generation,
            memory_snapshots=memory_snapshots,
        )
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

        memory_snapshots = self.prefetch_memory(team, task_id, "view")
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
                now = float(self.store.clock())
                _, collected, incomplete = self._collect(conn, team, task_id)
                memory_snaps = (
                    {}
                    if mode == "off"
                    else self._memory_snapshot_map(team, task, "view", now, memory_snapshots)
                )
                requirements, mem_obs, mem_incomplete, mem_findings = self._requirements(
                    task, collected, generation, memory_snaps=memory_snaps
                )
                all_incomplete = sorted(set(incomplete) | set(mem_incomplete))
                observations = [
                    mem_obs[item["id"]]
                    if item["kind"] == "memory"
                    else self._observe(conn, team, task, item, generation, now)
                    for item in requirements
                ]
                binding = {
                    "team": team,
                    "repository": repo,
                    "task": task_id,
                    "task_version": task["version"],
                    "policy_generation": generation,
                }
                decision = self._assess(
                    binding,
                    requirements,
                    observations,
                    "claim",
                    now,
                    not all_incomplete,
                    mem_findings,
                )
            else:
                decision = self.evaluate(
                    conn,
                    task,
                    latest_attempt(conn, team, task_id),
                    action,
                    None,
                    generation,
                    memory_snapshots=memory_snapshots,
                    skip_memory=(mode == "off"),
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
            rows = conn.execute(
                "SELECT body FROM input_assessments WHERE team=? AND task_id=? ORDER BY seq",
                (team, task_id),
            ).fetchall()
        items = []
        for row in rows:
            body = json.loads(row["body"])
            body.pop("candidate_revision", None)
            items.append(body)
        return {"items": items}
