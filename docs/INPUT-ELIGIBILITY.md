# Input eligibility

Input eligibility decides whether one protected workflow transition may proceed
on the inputs its attempt was started with. It is **opt-in per repository** and
**off by default**. With no `input_policy`, TheoremGate behaves exactly as
before: context receipts and `resume` are advisory and never gate work.

An assessment covers one action at one time. It is never a reusable permission.
Every protected transition takes a fresh assessment, and `release_authorized`
stays `false` on every path.

## Scope of the guarantee

The check covers declared inputs only:

- the task's material requirements (repository, base revision, acceptance
  criteria, required and test checks);
- the effective repository policy generation (guidance, checks, skills,
  environment profile, definition of done and the input policy itself);
- active catalog components linked to the repository and their dependencies;
- published knowledge that is explicitly linked from the catalog or declares
  the repository in its provenance.

Legacy published knowledge without provenance is tracked as **optional**. A
change to it is reported as a warning and does not hold the transition.

The check cannot infer facts a model used without declaring them. It cannot
prove that a remote service is unchanged, that a client read a warning, or that
work outside TheoremGate's own transitions was controlled. Built-in sources
(`task`, `policy`, `catalog`, `knowledge`) are local to the TheoremGate SQLite
database (`local_atomic`) and rechecked under the same write lock as the
transition. External memory providers (P3, opt-in via `input_policy` version
`2`) are observed read-only before the write lock (`observed`).

## Configuration

```json
"repositories": {
  "example-service": {
    "required_checks": ["pytest"],
    "input_policy": {"version": 1, "mode": "strict"}
  }
}
```

| Mode | Behaviour |
|---|---|
| `off` | Legacy behaviour. Responses keep their previous shape. |
| `shadow` | Every protected transition is assessed and recorded with `enforced: false`. Nothing is refused. Shadow results are not protection. |
| `strict` | A transition whose assessment is not `eligible` is refused with HTTP 409. The denied decision is recorded; the task does not change. |

The block is closed: unknown fields, other versions or other modes refuse to
load. It is read from the base repository policy only; team overrides cannot
change it.

## Protected transitions

| Transition | Strict requirement | On refusal |
|---|---|---|
| Claim | Complete mandatory enumeration and no blocking source | No attempt, receipt or lease is created. |
| Submit | Bound attempt; all mandatory inputs unchanged | Task stays `claimed`. The worker can save a handover or release. |
| Record evidence | Bound attempt; inputs unchanged; verifier did not claim the attempt | Input eligibility runs first. On a strict refusal, the verifier's result is kept on the attempt as `held_evidence` (capped at 20 entries) and the task stays `awaiting_verification`. Eligible submissions with failed checks follow the normal negative path. |
| Approve | Bound attempt; inputs unchanged; reviewer neither claimed nor verified the attempt | Task stays `ready_for_review`. `changes_requested` is never input-gated. |

Heartbeat, handover, release, notes and `changes_requested` are never
input-gated, so a held worker can always exit safely.

Separation of duties compares stable server identities per attempt. An
administrator who claimed an attempt cannot verify or approve it, and a verifier
cannot approve the attempt it verified. This applies in strict mode only;
legacy and unconfigured repositories keep their previous role semantics.

## Claim binding

A strict or shadow claim compiles the task context on the claim's write
connection and, in the same commit, stores:

- an immutable context receipt;
- a frozen **input manifest** with server-assigned requirement IDs, the receipt
  digest, the policy generation and the base revision;
- one **attempt binding** linking the attempt number to that manifest.

Mandatory sources are enumerated **before** display budgeting, so a source
omitted from the 48,000-character receipt is still checked. A compiler cap,
missing catalog dependency or unavailable catalog knowledge link makes the
enumeration incomplete; an incomplete mandatory set always holds. A losing
concurrent claim rolls back and leaves no manifest or binding.

The binding cannot be chosen or replaced by a worker. A handover may reference
any receipt for the task, but later checks always use the attempt binding.

## Policy generations

Each team and repository pair has a monotonic sequence of policy generations.
A new generation is appended whenever the effective policy material differs
from the latest activation:

- at service startup;
- through an explicit activation (`InputGate.activate()`);
- when a protected transition observes changed material.

Returning to earlier bytes (A → B → A) creates a third generation, so an
attempt bound to the first generation is held. An unchanged restart adds no
generation. A mode change, including a rollback to `off`, is recorded as a
generation.

**Limit.** Edits that are never activated or observed cannot be detected from
the final configuration. If the policy changes from A to B and back to A between
two observations, TheoremGate sees only A.

## Reason codes and outcomes

Each decision has one outcome: `eligible`, `hold` or `block`. Block outranks
hold. Every applicable reason is kept.

| Outcome | Codes |
|---|---|
| `block` | `SOURCE_WITHDRAWN`, `SOURCE_QUARANTINED`, `SOURCE_CONFLICT`, `SOURCE_INACTIVE`, `SEPARATION_OF_DUTIES`, `BINDING_MISMATCH`, `POLICY_PROHIBITS` |
| `hold` | `SOURCE_REVISED`, `REQUIREMENTS_CHANGED`, `POLICY_GENERATION_CHANGED`, `POLICY_GENERATION_UNKNOWN`, `MEMBERSHIP_CHANGED`, `COVERAGE_INCOMPLETE`, `SOURCE_UNAVAILABLE`, `EVIDENCE_EXPIRED`, `ATTEMPT_UNBOUND`, `PROVIDER_UNAVAILABLE`, `ASSURANCE_INSUFFICIENT`, `INPUT_CONTRACT_INVALID`, `OBSERVATION_FUTURE` |

Coverage counts mandatory requirement references only. `required_count` is
`null` when the required set could not be fully enumerated. A requirement with
no observation is unchecked (`COVERAGE_INCOMPLETE`); an explicit provider
`unknown` additionally reports `SOURCE_UNAVAILABLE`. Inaccessible knowledge is
reported as unknown without disclosing whether it exists.

## Decision projection

Refusals, strict and shadow responses carry `input_decision`:

```json
{
  "schema": "work-input-decision/1",
  "decision_id": "decision-...",
  "mode": "strict",
  "enforced": true,
  "binding": {"team": "alpha", "repository": "example-service", "task": "task-...",
              "attempt": 2, "context_id": "context-...", "manifest_id": "manifest-...",
              "policy_generation": "....g3", "task_version": 14},
  "action": "submit",
  "checked_at": 1767225600.0,
  "coverage": {"unit": "required_reference", "required_count": 5, "checked_count": 5,
               "coverage_complete": true, "unchecked_ids": [],
               "optional_count": 0, "optional_checked_count": 0},
  "observations": [{"id": "r3", "kind": "knowledge", "status": "stale",
                    "reason": "SOURCE_REVISED"}],
  "reason_codes": ["SOURCE_REVISED"],
  "warnings": [],
  "outcome": "hold",
  "release_authorized": false
}
```

This is a display projection, not a credential. A client cannot supply a
verdict, and a stored decision never authorizes a later action. For
`input_policy` version `2` / memory decisions, the projection may also include
optional `assurance` and `valid_until` fields, and individual observations may
include optional `quarantine_reason`.

## Reading current eligibility

`GET /v1/teams/{team}/tasks/{task_id}/eligibility` and the read-only MCP tool
`theoremgate_eligibility` assess the task's next action without writing:
`claim` for open or blocked tasks, `submit`, `verify`, `approve`, or
`act_on_approval` for approved tasks. The response includes a Markdown status
header built only from codes and counts. A late withdrawal after approval shows
`block` here while the task history keeps the approval unchanged.

`GET /v1/teams/{team}/tasks/{task_id}/input-decisions` returns the append-only
history of recorded assessments.

## Recovery

- **Held before submission.** Save a handover (optionally releasing the claim),
  then claim a new attempt. The new attempt binds current inputs; the old one
  stays as history.
- **Held after submission or verification.** A verifier, reviewer, administrator
  or the task's human owner calls `POST .../rework` with `expected_version` and
  a `reason`. The task moves to `blocked`, the attempt closes as
  `rework_requested` with its evidence intact, and no lease is opened. Reclaim
  to start a new attempt.
- **Blocked source.** Only the source's owner or an administrator can repair,
  restore or replace it. A worker cannot waive it.
- **After approval.** The approval stays as history. Use a follow-up task; the
  historical record is never mutated.

## Upgrade, unsupported schema and rollback

The tables are additive and created at startup. Existing tasks, attempts,
receipts and audit events are unchanged. Attempts claimed before strict mode
have no binding and are held with `ATTEMPT_UNBOUND`; release and reclaim to bind
them. Earlier approvals are never promoted or rewritten.

If the database carries a newer input-eligibility schema than this release
supports, strict repositories refuse protected transitions with HTTP 503
`input_gate_unavailable`. Unconfigured repositories keep working. A Store opened
without the gate on a database whose latest generation for a repository is
`strict` also refuses that repository's protected transitions.

To enable safely: run `shadow` first, review recorded decisions, then switch to
`strict` and restart. To disable: set the mode to `off` (or `shadow`) and
restart. The mode change is recorded as a new generation. Held decisions stay in
history and nothing is promoted.

## Optional memory provider integration (P3)

TheoremGate core has **zero mandatory dependency** on MnemoCore or any external
memory engine. To bind external memory inputs, configure:

1. Server-level connection and scope mappings under
   `integrations.memory_providers` (never returned by `GET /v1/repositories`):
   - `adapter`: allowlisted `"mnemocore_readonly"` (no arbitrary import paths).
   - `enabled`: boolean (`false` acts as a maintenance kill-switch without
     crashing startup; strict transitions fail closed with `PROVIDER_UNAVAILABLE`).
   - `db_path`: optional local SQLite path opened strictly read-only (`?mode=ro` +
     `PRAGMA query_only=ON`). Never created if missing. Note: SQLite WAL-mode
     databases may still create `-shm`/`-wal` sidecar files on read-only open,
     so avoid mounting the provider DB directory strictly read-only if WAL is
     active.
   - `timeout_seconds` (`0.1`–`10.0`), `max_depth` (`1`–`256`, default `16`).
   - `scopes`: server-owned map `team -> repository -> purpose -> scope` (opaque
     `scope_id` plus MnemoCore scope identifiers and explicit `memory_ids`). Missing
     bindings for an unmapped team/repository/purpose fail closed at runtime with
     `PROVIDER_UNAVAILABLE`, supporting intentional multi-team isolation.
2. Repository base-only policy `input_policy` version `2` (team overrides cannot
   alter it):
   ```json
   {
     "version": 2,
     "mode": "strict",
     "memory_sources": [
       {
         "provider": "mem",
         "purpose": "task_context",
         "mandatory": true,
         "required_assurance": "observed",
         "max_observation_age_seconds": 60
       }
     ]
   }
   ```

Workers never supply database paths, provider aliases, or scopes. External
observations are collected **before** TheoremGate acquires its `BEGIN IMMEDIATE`
write lock and are always stamped `assurance: "observed"` (an external provider
cannot spoof `"local_atomic"`). Repositories using `memory_sources` emit
`input-manifest/2` with 5-tuple requirement identity
`(provider, scope, kind, source_kind, source_id)`; `input-manifest/1` rows stay
readable and enforceable after the additive `SCHEMA_VERSION = 2` migration.

Fail-closed guarantees for `mnemocore.memory-input-observation/1`:
- Unknown schemas, statuses, reason codes, quarantine codes, duplicate IDs, or
  invalid tri-state values fail closed as `INPUT_CONTRACT_INVALID` (hold).
- Regressing `journal_seq` cursors fail closed as `PROVIDER_UNAVAILABLE` (hold).
- Bare `revalidated=True` with `review_current!=True` or changed eligibility
  fails closed as `SOURCE_REVISED` (hold).
- Absent, erased, and cross-scope records map identically to opaque `unknown` /
  `SOURCE_UNAVAILABLE` without leaking memory content, paths, or exception text.
- If `required_assurance` is `"local_atomic"` and a provider is `"observed"`,
  the transition is held with `ASSURANCE_INSUFFICIENT`.
- **Cross-database race boundary:** Between the provider's read snapshot and
  TheoremGate's SQLite commit, the external provider may mutate. This is an
  inherent limit of `observed` cross-DB assurance; use short
  `max_observation_age_seconds`, keep `release_authorized=false`, and never
  treat an `observed` snapshot as a distributed ACID lock.

## Not in this release

There is no verifier-side evidence attestation binding (P4), no mediated-tool
proxy gate (P5), no idempotency key on transitions (retries fail safely with
`stale_version`), no notification-driven invalidation and no browser UI panel.
These are separate, later slices.
