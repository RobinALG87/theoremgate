"""Optional, read-only memory provider adapter boundary (P3).

TheoremGate core has zero mandatory dependency on MnemoCore or any external
memory engine. Providers are addressed strictly by server-configured aliases
and server-mapped scopes; workers can never supply database paths, URLs, or
scopes.

External observations are always marked ``assurance="observed"`` (never
``"local_atomic"``) and carry TheoremGate's own trusted check timestamp plus
bounded expiry. Every unknown schema version, status, reason code, quarantine
code, or regressing cursor fails closed.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import math
import os
import sqlite3
import stat
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

MNEMOCORE_OBSERVATION_SCHEMA = "mnemocore.memory-input-observation/1"
DEFAULT_MAX_LINEAGE_DEPTH = 16
MAX_LINEAGE_DEPTH = 256
MAX_OBSERVATION_IDS = 1000
DEFAULT_MEMORY_MAX_AGE_SECONDS = 60.0

# Closed vocabularies mirrored from mnemocore.memory-input-observation/1.
# Any value outside these sets fails closed — never assumed eligible.
MNEMOCORE_STATUSES = frozenset(
    {
        "quarantined",
        "inactive",
        "revoked",
        "conflict",
        "unknown",
        "revalidated",
        "stale",
        "current",
    }
)
MNEMOCORE_REASON_CODES = frozenset(
    {
        "RECORD_UNAVAILABLE",
        "RECORD_QUARANTINED",
        "RECORD_INACTIVE",
        "RECORD_ELIGIBILITY_CHANGED",
        "SOURCE_REVISED",
        "SOURCE_QUARANTINED",
        "SOURCE_REVOKED",
        "SOURCE_CONFLICTED",
        "SOURCE_MISSING",
        "SOURCE_REVISION_AMBIGUOUS",
        "SOURCE_ELIGIBILITY_CHANGED",
        "ELIGIBILITY_HISTORY_UNKNOWN",
        "LINEAGE_DEPTH_EXCEEDED",
        "LINEAGE_CYCLE",
        "REVIEW_NOT_CURRENT",
        "REVIEW_PREDATES_ELIGIBILITY_CHANGE",
    }
)
MNEMOCORE_QUARANTINE_REASONS = frozenset(
    {
        "withdrawn",
        "disputed",
        "incorrect",
        "expired",
        "unsafe",
        "security",
        "privacy",
        "unspecified",
    }
)
MNEMOCORE_RECORD_STATUSES = frozenset(
    {"active", "superseded", "contradicted", "quarantined", "forgotten"}
)
MNEMOCORE_BLOCK_STATUS_MAP = {
    "quarantined": ("quarantined", "SOURCE_QUARANTINED"),
    "revoked": ("revoked", "SOURCE_WITHDRAWN"),
    "conflict": ("conflict", "SOURCE_CONFLICT"),
    "inactive": ("inactive", "SOURCE_INACTIVE"),
}
ALLOWED_ADAPTERS = frozenset({"mnemocore_readonly"})
MNEMOCORE_CURRENT_ALLOWED_REASONS = frozenset({"RECORD_ELIGIBILITY_CHANGED"})
MNEMOCORE_REVALIDATED_ALLOWED_REASONS = frozenset(
    {
        "RECORD_ELIGIBILITY_CHANGED",
        "SOURCE_REVISED",
        "SOURCE_ELIGIBILITY_CHANGED",
    }
)
_DARWIN_SYSTEM_NAMES = frozenset({"var", "tmp", "etc"})


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_nonneg(value: Any) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def _normalize_id_list(values: Sequence[str]) -> tuple[str, ...]:
    if isinstance(values, str | bytes) or not isinstance(values, Sequence):
        raise ValueError("memory_ids must be a sequence of non-empty strings")
    cleaned: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise ValueError("memory_ids entries must be non-empty strings")
        cleaned.append(item.strip())
    return tuple(dict.fromkeys(cleaned))


@dataclass(frozen=True)
class MemoryScopeConfig:
    """Server-owned scope mapping for one ``(team, repository, purpose)`` tuple."""

    scope_id: str
    user_id: str | None = None
    agent_id: str | None = None
    tenant_id: str = "local"
    project_id: str | None = None
    session_id: str | None = None
    memory_ids: tuple[str, ...] = ()
    enumeration_declared: bool = False


@dataclass(frozen=True)
class MemoryScopeRequest:
    """One scoped observation request issued by TheoremGate."""

    team: str
    repository: str
    purpose: str
    scope: str
    scope_config: MemoryScopeConfig | None
    task_id: str
    attempt_no: int | None
    action: str
    now: float
    timeout_seconds: float
    max_age_seconds: float
    max_depth: int = DEFAULT_MAX_LINEAGE_DEPTH
    previous_journal_seq: int | None = None


@dataclass(frozen=True)
class MemoryObservation:
    """Sanitized, closed-vocabulary observation of one external memory item.

    Never carries free-text memory bodies, titles, database paths, DSNs, or
    raw provider exception strings.
    """

    source_kind: str
    source_id: str
    revision: str
    status: str
    observed_at: float
    valid_until: float | None
    assurance: str
    reason: str | None = None
    quarantine_reason: str | None = None
    eligibility_generation: int | None = None
    origin_ref: str | None = None
    dependency_revision: str | None = None
    review_ref: str | None = None
    journal_seq: int | None = None
    origin_matches_current: bool | None = None
    lineage_complete: bool | None = None
    review_current: bool | None = None


@dataclass(frozen=True)
class MemoryBatchResult:
    """Result of one scoped batch observation call."""

    enumeration_complete: bool
    observations: tuple[MemoryObservation, ...]
    assurance: str = "observed"
    journal_seq: int | None = None
    provider_error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


class MemoryAdapter(Protocol):
    """Minimal read-only provider boundary implemented by optional adapters."""

    provider_id: str

    def enumerate_and_observe(self, request: MemoryScopeRequest) -> MemoryBatchResult: ...

    def observe_pinned(
        self,
        request: MemoryScopeRequest,
        pinned: tuple[dict[str, Any], ...],
    ) -> MemoryBatchResult: ...

    def close(self) -> None: ...


def _unavailable_batch(error: str = "PROVIDER_UNAVAILABLE") -> MemoryBatchResult:
    return MemoryBatchResult(
        enumeration_complete=False,
        observations=(),
        assurance="observed",
        provider_error=error,
    )


def _unavailable_observation(
    source_id: str,
    now: float,
    valid_until: float | None,
    *,
    reason: str = "SOURCE_UNAVAILABLE",
    journal_seq: int | None = None,
    source_kind: str = "memory",
) -> MemoryObservation:
    return MemoryObservation(
        source_kind=source_kind,
        source_id=source_id,
        revision="unknown",
        status="unknown",
        observed_at=now,
        valid_until=valid_until,
        assurance="observed",
        reason=reason,
        journal_seq=journal_seq,
        lineage_complete=False,
    )


def _make_revision_token(obs: Mapping[str, Any]) -> str:
    rev = obs.get("current_revision_id")
    elig = obs.get("eligibility_generation")
    dep = obs.get("dependency_revision")
    if isinstance(rev, str) and rev:
        elig_part = f"e{elig}" if _is_int(elig) else "eu"
        dep_part = dep[:16] if isinstance(dep, str) and dep else "du"
        return f"{rev}:{elig_part}:{dep_part}"
    return "unknown"


def _validate_tri_state(value: Any, name: str) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise ValueError(f"{name} must be bool or None")


def _extract_payload_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    to_dict = getattr(raw, "to_dict", None)
    if callable(to_dict):
        data = to_dict()
        if isinstance(data, Mapping):
            return dict(data)
    raise ValueError("Unsupported observation payload")


def map_mnemocore_observation(
    obs: Mapping[str, Any],
    *,
    now: float,
    valid_until: float | None,
    journal_seq: int | None,
    pinned: Mapping[str, Any] | None = None,
) -> MemoryObservation:
    """Strictly map one ``mnemocore.memory-input-observation/1`` entry.

    Preserves tri-state ``None`` values, rejects unknown statuses/reason codes,
    never trusts bare ``revalidated=True`` when ``review_current`` is not True,
    and treats absent/cross-scope/erased items opaquely.
    """
    if not isinstance(obs, Mapping):
        raise ValueError("observation entry must be a mapping")
    memory_id = obs.get("memory_id")
    if not isinstance(memory_id, str) or not memory_id.strip():
        raise ValueError("observation memory_id must be a non-empty string")
    available = obs.get("available")
    if not isinstance(available, bool):
        raise ValueError("observation available must be a boolean")
    status = obs.get("status")
    if not isinstance(status, str) or status not in MNEMOCORE_STATUSES:
        return _unavailable_observation(
            memory_id, now, valid_until, reason="INPUT_CONTRACT_INVALID", journal_seq=journal_seq
        )
    record_status = obs.get("record_status")
    if record_status is not None and (
        not isinstance(record_status, str) or record_status not in MNEMOCORE_RECORD_STATUSES
    ):
        return _unavailable_observation(
            memory_id, now, valid_until, reason="INPUT_CONTRACT_INVALID", journal_seq=journal_seq
        )
    raw_reasons = obs.get("reason_codes", ())
    if not isinstance(raw_reasons, list | tuple) or any(
        not isinstance(code, str) or code not in MNEMOCORE_REASON_CODES for code in raw_reasons
    ):
        return _unavailable_observation(
            memory_id, now, valid_until, reason="INPUT_CONTRACT_INVALID", journal_seq=journal_seq
        )
    quarantine_reason = obs.get("quarantine_reason")
    if quarantine_reason is not None and (
        not isinstance(quarantine_reason, str)
        or quarantine_reason not in MNEMOCORE_QUARANTINE_REASONS
    ):
        return _unavailable_observation(
            memory_id, now, valid_until, reason="INPUT_CONTRACT_INVALID", journal_seq=journal_seq
        )
    try:
        origin_matches = _validate_tri_state(
            obs.get("origin_matches_current"), "origin_matches_current"
        )
        elig_changed_der = _validate_tri_state(
            obs.get("eligibility_changed_since_derivation"),
            "eligibility_changed_since_derivation",
        )
        elig_changed_rev = _validate_tri_state(
            obs.get("eligibility_changed_since_review"),
            "eligibility_changed_since_review",
        )
    except ValueError:
        return _unavailable_observation(
            memory_id, now, valid_until, reason="INPUT_CONTRACT_INVALID", journal_seq=journal_seq
        )
    lineage_complete = obs.get("lineage_complete")
    cycle_detected = obs.get("cycle_detected")
    review_current = obs.get("review_current")
    if not isinstance(lineage_complete, bool) or not isinstance(cycle_detected, bool):
        return _unavailable_observation(
            memory_id, now, valid_until, reason="INPUT_CONTRACT_INVALID", journal_seq=journal_seq
        )
    if review_current is not None and not isinstance(review_current, bool):
        return _unavailable_observation(
            memory_id, now, valid_until, reason="INPUT_CONTRACT_INVALID", journal_seq=journal_seq
        )
    elig_gen = obs.get("eligibility_generation")
    if elig_gen is not None and (not _is_int(elig_gen) or elig_gen < 0):
        return _unavailable_observation(
            memory_id, now, valid_until, reason="INPUT_CONTRACT_INVALID", journal_seq=journal_seq
        )
    revalidated_flag = obs.get("revalidated")
    if revalidated_flag is not None and not isinstance(revalidated_flag, bool):
        return _unavailable_observation(
            memory_id, now, valid_until, reason="INPUT_CONTRACT_INVALID", journal_seq=journal_seq
        )
    source_revised_der: bool | None = False
    if "source_revised_since_derivation" in obs:
        try:
            source_revised_der = _validate_tri_state(
                obs.get("source_revised_since_derivation"), "source_revised_since_derivation"
            )
        except ValueError:
            return _unavailable_observation(
                memory_id,
                now,
                valid_until,
                reason="INPUT_CONTRACT_INVALID",
                journal_seq=journal_seq,
            )
    for ref_key in ("origin_ref", "dependency_revision", "review_ref", "current_revision_id"):
        ref_val = obs.get(ref_key)
        if ref_val is not None and not isinstance(ref_val, str):
            return _unavailable_observation(
                memory_id,
                now,
                valid_until,
                reason="INPUT_CONTRACT_INVALID",
                journal_seq=journal_seq,
            )
    origin_ref: str | None = obs.get("origin_ref")
    dependency_revision: str | None = obs.get("dependency_revision")
    review_ref: str | None = obs.get("review_ref")
    current_revision_id: str | None = obs.get("current_revision_id")
    revision_token = _make_revision_token(obs)

    # Absent, erased, or cross-scope records must stay strictly opaque.
    if not available:
        return _unavailable_observation(
            memory_id, now, valid_until, reason="SOURCE_UNAVAILABLE", journal_seq=journal_seq
        )

    # Blocking states always take precedence over gaps, expiry, or drift.
    if status in MNEMOCORE_BLOCK_STATUS_MAP:
        tg_status, tg_reason = MNEMOCORE_BLOCK_STATUS_MAP[status]
        return MemoryObservation(
            source_kind="memory",
            source_id=memory_id,
            revision=revision_token,
            status=tg_status,
            observed_at=now,
            valid_until=valid_until,
            assurance="observed",
            reason=tg_reason,
            quarantine_reason=quarantine_reason,
            eligibility_generation=elig_gen,
            origin_ref=origin_ref,
            dependency_revision=dependency_revision,
            review_ref=review_ref,
            journal_seq=journal_seq,
            origin_matches_current=origin_matches,
            lineage_complete=lineage_complete,
            review_current=review_current,
        )

    # Subject must be active and lineage must be complete with no cycles.
    if record_status != "active":
        return MemoryObservation(
            source_kind="memory",
            source_id=memory_id,
            revision=revision_token,
            status="inactive",
            observed_at=now,
            valid_until=valid_until,
            assurance="observed",
            reason="SOURCE_INACTIVE",
            eligibility_generation=elig_gen,
            origin_ref=origin_ref,
            dependency_revision=dependency_revision,
            review_ref=review_ref,
            journal_seq=journal_seq,
            origin_matches_current=origin_matches,
            lineage_complete=lineage_complete,
            review_current=review_current,
        )

    if status == "unknown" or not lineage_complete or cycle_detected:
        return MemoryObservation(
            source_kind="memory",
            source_id=memory_id,
            revision=revision_token,
            status="unknown",
            observed_at=now,
            valid_until=valid_until,
            assurance="observed",
            reason="SOURCE_UNAVAILABLE",
            eligibility_generation=elig_gen,
            origin_ref=origin_ref,
            dependency_revision=dependency_revision,
            review_ref=review_ref,
            journal_seq=journal_seq,
            origin_matches_current=origin_matches,
            lineage_complete=lineage_complete,
            review_current=review_current,
        )

    # Without a journaled eligibility generation (e.g., imported legacy record),
    # a post-import quarantine + restore cannot be distinguished from clean state.
    if elig_gen is None:
        return MemoryObservation(
            source_kind="memory",
            source_id=memory_id,
            revision=revision_token,
            status="unknown",
            observed_at=now,
            valid_until=valid_until,
            assurance="observed",
            reason="SOURCE_UNAVAILABLE",
            eligibility_generation=None,
            origin_ref=origin_ref,
            dependency_revision=dependency_revision,
            review_ref=review_ref,
            journal_seq=journal_seq,
            origin_matches_current=origin_matches,
            lineage_complete=lineage_complete,
            review_current=review_current,
        )

    # Never accept contradictory reason codes or missing revision on clean statuses.
    # MnemoCore legitimately emits historical informational reason_codes on valid
    # restored ``current`` and ``revalidated`` observations.
    if status == "current":
        if not current_revision_id or any(
            code not in MNEMOCORE_CURRENT_ALLOWED_REASONS for code in raw_reasons
        ):
            return _unavailable_observation(
                memory_id,
                now,
                valid_until,
                reason="INPUT_CONTRACT_INVALID",
                journal_seq=journal_seq,
            )
    elif status == "revalidated":
        if not current_revision_id or any(
            code not in MNEMOCORE_REVALIDATED_ALLOWED_REASONS for code in raw_reasons
        ):
            return _unavailable_observation(
                memory_id,
                now,
                valid_until,
                reason="INPUT_CONTRACT_INVALID",
                journal_seq=journal_seq,
            )

    # Never accept bare revalidated=True when review_current is False or eligibility changed.
    if status == "revalidated":
        if revalidated_flag is not True:
            return _unavailable_observation(
                memory_id,
                now,
                valid_until,
                reason="INPUT_CONTRACT_INVALID",
                journal_seq=journal_seq,
            )
        if review_current is not True or elig_changed_rev is not False:
            return MemoryObservation(
                source_kind="memory",
                source_id=memory_id,
                revision=revision_token,
                status="stale",
                observed_at=now,
                valid_until=valid_until,
                assurance="observed",
                reason="SOURCE_REVISED",
                eligibility_generation=elig_gen,
                origin_ref=origin_ref,
                dependency_revision=dependency_revision,
                review_ref=review_ref,
                journal_seq=journal_seq,
                origin_matches_current=origin_matches,
                lineage_complete=lineage_complete,
                review_current=review_current,
            )
    elif status == "stale":
        return MemoryObservation(
            source_kind="memory",
            source_id=memory_id,
            revision=revision_token,
            status="stale",
            observed_at=now,
            valid_until=valid_until,
            assurance="observed",
            reason="SOURCE_REVISED",
            eligibility_generation=elig_gen,
            origin_ref=origin_ref,
            dependency_revision=dependency_revision,
            review_ref=review_ref,
            journal_seq=journal_seq,
            origin_matches_current=origin_matches,
            lineage_complete=lineage_complete,
            review_current=review_current,
        )
    elif status == "current":
        if (
            origin_matches is False
            or elig_changed_der is True
            or source_revised_der is True
            or (
                revalidated_flag is True
                and (review_current is not True or elig_changed_rev is True)
            )
        ):
            return MemoryObservation(
                source_kind="memory",
                source_id=memory_id,
                revision=revision_token,
                status="stale",
                observed_at=now,
                valid_until=valid_until,
                assurance="observed",
                reason="SOURCE_REVISED",
                eligibility_generation=elig_gen,
                origin_ref=origin_ref,
                dependency_revision=dependency_revision,
                review_ref=review_ref,
                journal_seq=journal_seq,
                origin_matches_current=origin_matches,
                lineage_complete=lineage_complete,
                review_current=review_current,
            )
        if origin_matches is None or elig_changed_der is None or source_revised_der is None:
            return MemoryObservation(
                source_kind="memory",
                source_id=memory_id,
                revision=revision_token,
                status="unknown",
                observed_at=now,
                valid_until=valid_until,
                assurance="observed",
                reason="SOURCE_UNAVAILABLE",
                eligibility_generation=elig_gen,
                origin_ref=origin_ref,
                dependency_revision=dependency_revision,
                review_ref=review_ref,
                journal_seq=journal_seq,
                origin_matches_current=origin_matches,
                lineage_complete=lineage_complete,
                review_current=review_current,
            )

    # Compare against pinned manifest values when re-observing an existing attempt.
    # Never rely on dependency_revision alone (handles imported-source caveat where
    # eligibility_generation stays None across post-import quarantine+restore).
    if pinned is not None:
        if revision_token != pinned.get("revision"):
            drifted = True
        elif "eligibility_generation" in pinned and elig_gen != pinned.get(
            "eligibility_generation"
        ):
            drifted = True
        elif "dependency_revision" in pinned and dependency_revision != pinned.get(
            "dependency_revision"
        ):
            drifted = True
        elif "origin_ref" in pinned and origin_ref != pinned.get("origin_ref"):
            drifted = True
        elif "review_ref" in pinned and review_ref != pinned.get("review_ref"):
            drifted = True
        else:
            drifted = False
        if drifted:
            return MemoryObservation(
                source_kind="memory",
                source_id=memory_id,
                revision=revision_token,
                status="stale",
                observed_at=now,
                valid_until=valid_until,
                assurance="observed",
                reason="SOURCE_REVISED",
                eligibility_generation=elig_gen,
                origin_ref=origin_ref,
                dependency_revision=dependency_revision,
                review_ref=review_ref,
                journal_seq=journal_seq,
                origin_matches_current=origin_matches,
                lineage_complete=lineage_complete,
                review_current=review_current,
            )

    return MemoryObservation(
        source_kind="memory",
        source_id=memory_id,
        revision=revision_token,
        status=status,
        observed_at=now,
        valid_until=valid_until,
        assurance="observed",
        eligibility_generation=elig_gen,
        origin_ref=origin_ref,
        dependency_revision=dependency_revision,
        review_ref=review_ref,
        journal_seq=journal_seq,
        origin_matches_current=origin_matches,
        lineage_complete=lineage_complete,
        review_current=review_current,
    )


def map_mnemocore_batch(
    raw: Any,
    requested_ids: Sequence[str],
    *,
    now: float,
    max_age_seconds: float,
    previous_journal_seq: int | None = None,
    pinned_by_id: Mapping[str, Mapping[str, Any]] | None = None,
) -> MemoryBatchResult:
    """Strictly validate and map a full ``mnemocore.memory-input-observation/1`` batch."""
    if not _is_finite_nonneg(now) or not _is_finite_nonneg(max_age_seconds):
        return _unavailable_batch("INPUT_CONTRACT_INVALID")
    try:
        payload = _extract_payload_dict(raw)
    except ValueError:
        return _unavailable_batch("INPUT_CONTRACT_INVALID")
    if payload.get("schema") != MNEMOCORE_OBSERVATION_SCHEMA:
        return _unavailable_batch("INPUT_CONTRACT_INVALID")
    journal_seq_raw = payload.get("journal_seq")
    if not isinstance(journal_seq_raw, int) or isinstance(journal_seq_raw, bool):
        return _unavailable_batch("INPUT_CONTRACT_INVALID")
    journal_seq: int = journal_seq_raw
    if journal_seq < 0:
        return _unavailable_batch("INPUT_CONTRACT_INVALID")
    # Reject a regressing snapshot cursor (R01).
    if previous_journal_seq is not None and journal_seq < previous_journal_seq:
        return _unavailable_batch("PROVIDER_UNAVAILABLE")
    raw_observations = payload.get("observations")
    if not isinstance(raw_observations, list | tuple):
        return _unavailable_batch("INPUT_CONTRACT_INVALID")
    valid_until = float(now) + float(max_age_seconds)
    by_id: dict[str, Mapping[str, Any]] = {}
    for entry in raw_observations:
        if not isinstance(entry, Mapping):
            return _unavailable_batch("INPUT_CONTRACT_INVALID")
        mid = entry.get("memory_id")
        if not isinstance(mid, str) or not mid.strip() or mid in by_id:
            return _unavailable_batch("INPUT_CONTRACT_INVALID")
        by_id[mid] = entry

    mapped: list[MemoryObservation] = []
    complete = True
    for memory_id in requested_ids:
        entry = by_id.get(memory_id)
        if entry is None:
            complete = False
            mapped.append(
                _unavailable_observation(
                    memory_id,
                    float(now),
                    valid_until,
                    reason="SOURCE_UNAVAILABLE",
                    journal_seq=journal_seq,
                )
            )
            continue
        pinned = pinned_by_id.get(memory_id) if pinned_by_id else None
        try:
            obs = map_mnemocore_observation(
                entry,
                now=float(now),
                valid_until=valid_until,
                journal_seq=journal_seq,
                pinned=pinned,
            )
        except ValueError:
            complete = False
            obs = _unavailable_observation(
                memory_id,
                float(now),
                valid_until,
                reason="INPUT_CONTRACT_INVALID",
                journal_seq=journal_seq,
            )
        mapped.append(obs)
    return MemoryBatchResult(
        enumeration_complete=complete,
        observations=tuple(mapped),
        assurance="observed",
        journal_seq=journal_seq,
    )


class MnemoCoreObservationAdapter:
    """Lazy, strictly read-only adapter for MnemoCore P2 ``observe_memory_inputs``.

    Supports either:
    - an injected client object exposing ``observe_memory_inputs(ids, max_depth=...)``, or
    - a configured ``db_path`` opened strictly with ``?mode=ro`` + ``PRAGMA query_only=ON``
      using MnemoCore's own read-only snapshot function (loaded lazily on first call).
    """

    def __init__(
        self,
        provider_id: str,
        *,
        db_path: Path | None = None,
        client: Any | None = None,
        max_depth: int = DEFAULT_MAX_LINEAGE_DEPTH,
        timeout_seconds: float = 5.0,
        enabled: bool = True,
    ):
        if not _is_int(max_depth) or not 1 <= max_depth <= MAX_LINEAGE_DEPTH:
            raise ValueError("max_depth must be an integer between 1 and 256")
        if enabled and db_path is None and client is None:
            raise ValueError("Provide db_path or client for MnemoCoreObservationAdapter")
        self.provider_id = provider_id
        self._db_path = Path(db_path) if db_path is not None else None
        self._client = client
        self._max_depth = max_depth
        self._timeout_seconds = float(timeout_seconds)
        self._enabled = bool(enabled)

    def _open_readonly_sqlite(
        self,
        scope_config: MemoryScopeConfig,
        timeout_seconds: float,
    ) -> tuple[sqlite3.Connection, Any, str]:
        assert self._db_path is not None
        path = self._db_path
        # Reject symlinks and Windows reparse points (junctions) on the file and all ancestors.
        reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
        for component in (path, *path.parents):
            if (
                sys.platform == "darwin"
                and component.parent == Path("/")
                and component.name in _DARWIN_SYSTEM_NAMES
                and os.path.realpath(component) == f"/private/{component.name}"
            ):
                continue
            if component.is_symlink():
                raise FileNotFoundError("memory database unavailable")
            if reparse_flag and component.exists():
                attrs = getattr(os.lstat(component), "st_file_attributes", 0)
                if attrs & reparse_flag:
                    raise FileNotFoundError("memory database unavailable")
        if not path.is_file() or path.stat().st_size == 0:
            raise FileNotFoundError("memory database unavailable")
        models = importlib.import_module("mnemocore.agent_memory.models")
        sqlite_obs = importlib.import_module("mnemocore.agent_memory.sqlite_observation")
        scope = models.MemoryScope(
            user_id=scope_config.user_id,
            agent_id=scope_config.agent_id,
            tenant_id=scope_config.tenant_id,
            project_id=scope_config.project_id,
            session_id=scope_config.session_id,
        )
        uri = path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=timeout_seconds, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn, sqlite_obs, scope.scope_key

    def _call_client(self, chunk: Sequence[str], max_depth: int) -> Any:
        fn = getattr(self._client, "observe_memory_inputs", None)
        if not callable(fn):
            raise RuntimeError("observe_memory_inputs unavailable")
        result = fn(chunk, max_depth=max_depth)
        if inspect.iscoroutine(result):
            # Only execute when no event loop is running on this thread.
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                return asyncio.run(result)
            result.close()
            raise RuntimeError("async client cannot run inside active event loop")
        return result

    def _observe_ids(
        self,
        request: MemoryScopeRequest,
        ids: Sequence[str],
        pinned_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> MemoryBatchResult:
        if not self._enabled:
            return _unavailable_batch("PROVIDER_UNAVAILABLE")
        try:
            normalized = _normalize_id_list(ids)
        except ValueError:
            return _unavailable_batch("INPUT_CONTRACT_INVALID")
        max_depth = self._max_depth if request.max_depth is None else request.max_depth
        if not _is_int(max_depth) or not 1 <= max_depth <= MAX_LINEAGE_DEPTH:
            return _unavailable_batch("INPUT_CONTRACT_INVALID")
        if not normalized:
            return MemoryBatchResult(
                enumeration_complete=True,
                observations=(),
                assurance="observed",
                journal_seq=request.previous_journal_seq,
            )
        timeout = min(self._timeout_seconds, max(0.1, float(request.timeout_seconds)))
        all_obs: list[MemoryObservation] = []
        complete = True
        latest_seq: int | None = None
        chunks = [
            normalized[start : start + MAX_OBSERVATION_IDS]
            for start in range(0, len(normalized), MAX_OBSERVATION_IDS)
        ]
        conn: sqlite3.Connection | None = None
        sqlite_obs: Any = None
        scope_key = ""
        try:
            if self._client is None:
                if (
                    request.scope_config is None
                    or not request.scope_config.user_id
                    or not request.scope_config.agent_id
                ):
                    return _unavailable_batch("PROVIDER_UNAVAILABLE")
                # Hold one read-only SQLite snapshot across every chunk (> 1000 IDs).
                conn, sqlite_obs, scope_key = self._open_readonly_sqlite(
                    request.scope_config, timeout
                )
                conn.execute("BEGIN")
            for chunk in chunks:
                if self._client is not None:
                    raw = self._call_client(chunk, max_depth)
                else:
                    assert conn is not None
                    raw = sqlite_obs._compute_memory_input_observations(
                        conn, scope_key, chunk, max_depth
                    )
                prev_cursor = latest_seq if latest_seq is not None else request.previous_journal_seq
                mapped = map_mnemocore_batch(
                    raw,
                    chunk,
                    now=request.now,
                    max_age_seconds=request.max_age_seconds,
                    previous_journal_seq=prev_cursor,
                    pinned_by_id=pinned_by_id,
                )
                if mapped.provider_error is not None:
                    return _unavailable_batch(mapped.provider_error)
                if latest_seq is not None and mapped.journal_seq != latest_seq:
                    # Intra-batch snapshot mismatch: fail closed instead of mixing cursors.
                    return _unavailable_batch("PROVIDER_UNAVAILABLE")
                if not mapped.enumeration_complete:
                    complete = False
                if mapped.journal_seq is not None:
                    latest_seq = mapped.journal_seq
                all_obs.extend(mapped.observations)
        except Exception:
            # Never leak database paths, DSNs, or provider exception text.
            return _unavailable_batch("PROVIDER_UNAVAILABLE")
        finally:
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                finally:
                    conn.close()
        return MemoryBatchResult(
            enumeration_complete=complete,
            observations=tuple(all_obs),
            assurance="observed",
            journal_seq=latest_seq,
        )

    def enumerate_and_observe(self, request: MemoryScopeRequest) -> MemoryBatchResult:
        if request.scope_config is None or not request.scope_config.enumeration_declared:
            # MnemoCore observes explicit ID lists; without a server-declared
            # selector we must fail closed as incomplete enumeration.
            return _unavailable_batch("COVERAGE_INCOMPLETE")
        return self._observe_ids(request, request.scope_config.memory_ids)

    def observe_pinned(
        self,
        request: MemoryScopeRequest,
        pinned: tuple[dict[str, Any], ...],
    ) -> MemoryBatchResult:
        pinned_by_id = {
            str(item["source_id"]): item
            for item in pinned
            if isinstance(item.get("source_id"), str)
        }
        return self._observe_ids(request, list(pinned_by_id), pinned_by_id=pinned_by_id)

    def close(self) -> None:
        close_fn = getattr(self._client, "close", None)
        if callable(close_fn):
            result = close_fn()
            if inspect.iscoroutine(result):
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    asyncio.run(result)
                    return
                result.close()


AdapterFactory = Callable[[str, Mapping[str, Any]], MemoryAdapter]


def _default_mnemocore_factory(provider_id: str, config: Mapping[str, Any]) -> MemoryAdapter:
    db_path = config.get("db_path")
    return MnemoCoreObservationAdapter(
        provider_id,
        db_path=Path(db_path) if isinstance(db_path, str) else db_path,
        max_depth=int(config.get("max_depth", DEFAULT_MAX_LINEAGE_DEPTH)),
        timeout_seconds=float(config.get("timeout_seconds", 5.0)),
        enabled=bool(config.get("enabled", True)),
    )


_ADAPTER_FACTORIES: dict[str, AdapterFactory] = {
    "mnemocore_readonly": _default_mnemocore_factory,
}


def build_memory_adapters(settings: Any) -> dict[str, MemoryAdapter]:
    """Instantiate configured enabled memory adapters lazily (zero startup imports)."""
    providers = settings.integrations.get("memory_providers")
    if not providers:
        return {}
    adapters: dict[str, MemoryAdapter] = {}
    for alias, cfg in providers.items():
        if not cfg.get("enabled", False):
            continue
        factory = _ADAPTER_FACTORIES.get(cfg.get("adapter", ""))
        if factory is None:
            continue
        adapters[alias] = factory(alias, cfg)
    return adapters
