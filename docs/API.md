# HTTP API reference

Saved context can be downloaded as plain Markdown with authenticated `GET /v1/teams/{team}/tasks/{task_id}/contexts/{context_id}/markdown`. It uses the same visibility and stale-input checks as JSON retrieval; the response is an attachment, not rendered HTML.

Base path: the service root. All routes except `/healthz`, `/readyz` and `/` require `Authorization: Bearer <token>`. Request bodies are JSON, limited to 64 KiB, with unknown fields rejected. Team routes check membership before anything else; role checks follow.

## Conventions

- Identifiers (`team`, `repository`, check IDs, actors): `^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$`.
- Tags: identifiers with one optional namespace separator, for example `gen:current`. Maximum 16 per task, 80 characters each.
- Revisions: 40 or 64 lowercase hex characters (Git SHA-1 or SHA-256).
- Versions: every mutating call takes `expected_version`; a mismatch returns `409 stale_version`.
- Pagination: `list_tasks`, `list_knowledge` and the catalog list take `cursor` and `limit` (default 50, max 200) and return `next_cursor`; pass it back to continue. Priority is `P0`, `P1` or `P2`.
- Errors: `{"detail": "<code>"}` with the codes listed at the end of this page. Authentication failures return 401; team or role failures return 403.

## Service

| Method | Path | Auth | Returns |
|---|---|---|---|
| GET | `/healthz` | none | `{"status": "ok", "version": "0.5.0b1"}` |
| GET | `/readyz` | none | `{"status": "ready"}` or 503 when the database is unavailable |
| GET | `/v1/me` | any | `{"actor", "role", "teams", "kind"}` |
| GET | `/v1/repositories` | any | `{"repositories": {...policies...}}` |
| GET | `/v1/teams` | any | `{"teams": [{"id","display_name","track","description"}]}`. The organisation's team directory. |
| GET | `/` | none | The dashboard (static HTML with a strict CSP) |

## Tasks

| Method | Path | Role | Body | Notes |
|---|---|---|---|---|
| GET | `/v1/teams/{team}/tasks` | member | query `tag`, `state`, `priority`, `include_archived`, `cursor`, `limit` | Cursor-paginated; excludes archived tasks unless `include_archived=true`. |
| GET | `/v1/teams/{team}/tasks/next` | member | query `repository` | `{"task": ... or null, "hint": "..."}`. Agents see only `claude:ready`. |
| POST | `/v1/teams/{team}/tasks` | worker | `title`, `repository`, `base_revision`, `tags`, `priority`, `owner`, `links`, `acceptance` | 201. Header `Idempotency-Key` deduplicates retries per team and actor; a different body under the same key returns `409 idempotency_conflict`. Repository default tags are prepended. `owner` defaults to the creator for a human identity; an agent identity must supply a human owner explicitly (`422 owner_required_for_agent_created_tasks`) or an unknown/agent owner (`422 invalid_owner`). |
| GET | `/v1/teams/{team}/tasks/{id}` | member | | Task with `events` and `notes`. Never includes the lease token. |
| GET | `/v1/teams/{team}/tasks/{id}/brief` | member | | See "Brief" below. |
| POST | `/v1/teams/{team}/tasks/{id}/claim` | worker | `expected_version`, `lease_seconds` (30–3600, default 900) | Returns the task plus `lease_token`. The only time the token is ever sent. Agents are refused on `claude:human-only`. |
| POST | `/v1/teams/{team}/tasks/{id}/heartbeat` | worker | `expected_version`, `lease_token`, `lease_seconds` | Extends the lease and bumps the version. |
| POST | `/v1/teams/{team}/tasks/{id}/submit` | worker | `expected_version`, `lease_token`, `revision`, `summary` | Moves to `awaiting_verification`, clears the lease and evidence. |
| POST | `/v1/teams/{team}/tasks/{id}/notes` | worker, verifier, reviewer, admin | `kind`, `text` (≤4000) | Kinds: `progress`, `question`, `blocker`, `handoff`, `review`. Does not change the version. Returns the note list. |
| POST | `/v1/teams/{team}/tasks/{id}/tags` | worker | `expected_version`, `add`, `remove` | Bumps the version. `claude:` routing tags are mutually exclusive. |
| POST | `/v1/teams/{team}/tasks/{id}/release` | worker | `expected_version` | Only from `claimed`. Only the task's `owner` or an admin may call it; forces the task back to `open` and clears the claim (`409 task_not_claimed` otherwise, `403 release_owner_or_admin_required` otherwise). |
| POST | `/v1/teams/{team}/tasks/{id}/archive` | worker | `expected_version`, `archived` (default true) | Toggles the `archived` flag. Archived tasks are hidden from default listings, never deleted. |
| POST | `/v1/teams/{team}/tasks/{id}/details` | worker | `expected_version`, `owner?`, `priority?`, `add_links?`, `remove_link_urls?`, `acceptance?` | Owner must be a known human identity. Links merge (add by URL, remove by URL); acceptance replaces wholesale when supplied. |
| POST | `/v1/teams/{team}/tasks/{id}/review` | reviewer | `expected_version`, `decision`, `comment` | `decision` is `approved` or `changes_requested`. Only from `ready_for_review`. Adds a `review` note and event. |
| POST | `/v1/teams/{team}/tasks/{id}/evidence` | verifier | `expected_version`, `revision`, `checks[]` | Only from `awaiting_verification` and only for the submitted revision. See "Evidence". |
| GET | `/v1/teams/{team}/metrics` | member | | See "Metrics". |

### Task record

```json
{
  "id": "task-…", "team": "alpha", "title": "…", "repository": "demo",
  "base_revision": "…", "tags": ["claude:ready", "gen:current"],
  "priority": "P1", "owner": "alice", "links": [ {"kind": "pull_request", "url": "…", "label": ""} ],
  "acceptance": ["…"], "archived": false,
  "required_checks": ["pytest"], "test_checks": ["pytest"],
  "version": 4, "state": "awaiting_verification",
  "created_by": "alice", "created_at": 1.7e9, "updated_at": 1.7e9,
  "claimed_by": "claude-tag", "claimed_by_kind": "agent", "lease_expires_at": null,
  "revision": "…", "summary": "…",
  "evidence": [ {"id": "pytest", "status": "passed", "exit_code": 0, "tests": 12, "failures": 0, "errors": 0, "skipped": 0, "details": "…", "accepted": true} ],
  "review": {"decision": "approved", "actor": "…", "comment": "…", "revision": "…", "at": 1.7e9} ,
  "release_authorized": false,
  "events": [ {"actor": "alice", "kind": "created", "version": 1, "at": 1.7e9}, … ],
  "notes": [ {"seq": 1, "actor": "…", "kind": "progress", "text": "…", "at": 1.7e9}, … ]
}
```

Event kinds: `created`, `claimed`, `heartbeat`, `submitted`, `verified`, `tagged`, `reviewed`, `released`, `archived`, `unarchived`, `updated`.

### Evidence

Each check: `id` (must be one of the task's required checks, no duplicates), `status` (`passed`, `failed`, `not_run`), `exit_code`, and for test controls `tests`, `failures`, `errors`, `skipped`; `details` is diagnostic text up to 2000 characters and never influences acceptance. Missing required checks are recorded as `not_run`. The task becomes `ready_for_review` only if every check is accepted: `status == passed`, `exit_code == 0`, and for test controls `tests > 0` with zero failures, errors and skipped. Otherwise `blocked`.

### Brief

```json
{
  "task": { core fields },
  "repository_policy": {"generation", "description", "guidance", "skills", "required_checks"},
  "claude_tags": {"claude:ready": "An AI worker may claim and deliver this task autonomously."},
  "knowledge": [ {"id", "title", "kind", "version", "excerpt"} ],
  "definition_of_done": [ "…" ],
  "workflow": [ {"tool": "theoremgate_brief", "purpose": "…"} ],
  "notes": [ last ten ],
  "prompt": "# TheoremGate task …  (Markdown)",
  "slack_mention": "@Claude Work on TheoremGate task … ",
  "authority": "This brief is reference material. …"
}
```

Knowledge is chosen from published records whose title or excerpt overlaps the task title, plus standards and runbooks, up to eight.

### Metrics

```json
{
  "team": "alpha", "tasks": 12,
  "by_state": {"open": 3, "claimed": 2, "ready_for_review": 1, "approved": 6},
  "claude": {"ready": 4, "assist": 5, "human_only": 1, "review": 0, "agent_claimed": 3},
  "by_priority": {"P0": 1, "P1": 3, "P2": 8},
  "verification": {"runs": 8, "first_pass_ready": 6, "first_pass_rate": 0.75},
  "cycle_seconds": {"claim_to_submit_median": 5400.0, "submit_to_verified_median": 300.0},
  "note": "Metrics describe coordination flow, not code quality or release readiness."
}
```

## Knowledge

| Method | Path | Role | Body |
|---|---|---|---|
| GET | `/v1/teams/{team}/knowledge` | member | query `q` (full-text, ≤200), `status`, `cursor`, `limit` |
| GET | `/v1/teams/{team}/knowledge/{id}` | member | Returns the record with `history` (latest 100 versions). Readable across teams when `visibility` is `org`. |
| POST | `/v1/teams/{team}/knowledge` | worker | `title`, `kind` (`standard`, `decision`, `runbook`, `lesson`), `content` (≤20000), `source_note` (≤1000), `status`, `visibility` (`team` default, `org`) |
| POST | `/v1/teams/{team}/knowledge/{id}` | worker | Same plus `expected_version`. |

Workers may only create and edit drafts. Only admins may set `published` or `archived`, edit a record that is not a draft, or set `visibility: org` (`403 org_visibility_admin_required` otherwise). Search is full-text (SQLite FTS5), not substring. An `org`-visibility record is readable and searchable from every team's own knowledge endpoints regardless of which team authored it.

## Service catalog

The organisation-wide directory: every repository and service, its owning team, generation and Azure DevOps location. Not team-scoped for reading. See [CONFIGURATION.md](CONFIGURATION.md) for ownership and policy boundaries.

| Method | Path | Role | Body |
|---|---|---|---|
| GET | `/v1/catalog` | any | query `q`, `status` (`draft`, `active`, `needs_review`, `archived`), `track`, `cursor`, `limit` |
| GET | `/v1/catalog/{id}` | any | Returns the entry with `history` and a computed `effective_status`. |
| POST | `/v1/catalog` | worker/admin | `name`, `kind` (`repository`, `service`, `integration`), `generation`, `track?`, `owner_team`, `description`, `status`, `tags`, `ado?` (`organization`, `project`, `repository_url`), `links`, `source_note`, `next_review_at?` |
| POST | `/v1/catalog/{id}` | worker/admin | Same plus `expected_version`. Requires membership in the entry's current owner_team, and in the new one if it changes (or admin). |

`effective_status` is `needs_review` when `status` is `active` and `next_review_at` has passed; this is computed on every read, never stored.

## Remote MCP

`POST /mcp` accepts JSON-RPC 2.0 over Streamable HTTP in stateless JSON mode. `GET` and `DELETE` return 405. See [MCP-TOOLS.md](MCP-TOOLS.md).

## TheoremGate context, recovery, and delivery

The following team routes are portable JSON interfaces. Unknown fields are
rejected. They use the existing bearer authentication, team membership, rate
limit, and optimistic-version rules.

| Method | Path | Role | Body | Notes |
|---|---|---|---|---|
| GET | `/v1/teams/{team}/tasks/{task_id}/attempts` | member | | Prior delivery attempts, read-only. |
| GET | `/v1/teams/{team}/tasks/{task_id}/handovers` | member | | Structured handovers, read-only. |
| POST | `/v1/teams/{team}/tasks/{task_id}/handovers` | worker/admin | `expected_version`, `lease_token`, `content`, `release_claim?` | Creates a handover while holding the current lease. |
| GET | `/v1/teams/{team}/tasks/{task_id}/context` | member | | Computes current context without saving it. |
| POST | `/v1/teams/{team}/tasks/{task_id}/contexts` | worker/admin | `{}` | Saves an immutable context receipt; this does not mutate task state. |
| GET | `/v1/teams/{team}/tasks/{task_id}/contexts` | member | | Receipt metadata only. |
| GET | `/v1/teams/{team}/tasks/{task_id}/contexts/{context_id}` | member | | Rechecks current visibility and returns redaction/staleness information. |
| POST | `/v1/teams/{team}/tasks/{task_id}/resume` | member | `observed_revision` | Recovery assessment only. It neither claims work nor verifies a checkout. |
| GET | `/v1/teams/{team}/tasks/{task_id}/eligibility` | member | | Current input eligibility for the next action. Read only, never persisted. See [Input eligibility](INPUT-ELIGIBILITY.md). |
| GET | `/v1/teams/{team}/tasks/{task_id}/input-decisions` | member | | Append-only history of recorded input assessments. |
| POST | `/v1/teams/{team}/tasks/{task_id}/rework` | verifier/reviewer/admin or human owner | `expected_version`, `reason` | Moves `awaiting_verification` or `ready_for_review` work to reclaimable `blocked`, closes the attempt as `rework_requested` and keeps its evidence. Opens no lease. |
| GET | `/v1/teams/{team}/tasks/{task_id}/work-item` | member | | Cached Azure DevOps work-item metadata and freshness. |
| POST | `/v1/teams/{team}/tasks/{task_id}/work-item/refresh` | worker/admin | `{}` | Refreshes configured Azure DevOps metadata; it never edits the external work item. |
| GET | `/v1/teams/{team}/changes` | member | | Shared-change records and delivery matrix. |
| POST | `/v1/teams/{team}/changes` | worker/admin | `content` | Creates a shared change. |
| GET | `/v1/teams/{team}/changes/{change_id}` | member | | A shared change and current derived matrix. |
| POST | `/v1/teams/{team}/changes/{change_id}` | worker/admin | `content`, `expected_version` | Replaces a shared change at its current version. |
| GET | `/v1/teams/{team}/changes/{change_id}/history` | member | | Immutable revision history. |
| POST | `/v1/teams/{team}/changes/{change_id}/compatibility` | human verifier/admin | `expected_version`, `target_key_value`, `consumer_revision`, `provider_revision`, `evidence_url`, `result` | Records `passed` or `failed` compatibility evidence. There is deliberately no MCP equivalent. |

`HandoverInput` is `expected_version` (integer ≥1), `lease_token`, optional
`release_claim` (default `false`), and `content`. Handover content has a full
Git `revision`, a recovery URL, `completed` and `remaining` text lists, optional
`blockers` and `decisions` lists, `next_action`, and optional `context_id` and
`environment_digest`. Text is bounded portable JSON; lease tokens are never
returned in a saved context or handover record.

`ChangeContent` has a short `title`, a human `owner`, and one to 32 targets.
Each target declares `product` (`legacy`, `current`, or `shared`), a registered
`repository`, `disposition` (`required`, `not_applicable`, or `deferred`), and
optional rationale, linked task, consumption mode, supported version, and release
reference. Compatibility evidence requires a human verifier or admin and a
linked task at the stated consumer revision. It is an observation, never release
authorisation.

Context receipts store the observed source references and digest, not a permanent
right to reveal withdrawn source material. A later read redacts unavailable
knowledge or handover excerpts and marks changed sources stale. `resume` reports
readiness conditions, warnings, and a recovery action separately from verification
and review readiness.

## Slack

`POST /connectors/slack/commands` accepts signed Slack slash-command payloads. See [SLACK.md](SLACK.md).

## Error codes

| Status | Code | Meaning |
|---|---|---|
| 401 | | Missing or unknown bearer token. |
| 403 | `team_access_denied`, `worker_role_required`, `verifier_role_required`, `reviewer_role_required`, `note_role_required`, `knowledge_editor_required`, `knowledge_publisher_required` | Identity lacks membership or role. |
| 403 | `agent_claim_forbidden` | An agent identity tried to claim a `claude:human-only` task. |
| 403 | `release_owner_or_admin_required` | Only the task's `owner` or an admin may release a stuck claim. |
| 403 | `org_visibility_admin_required` | Only admin may set knowledge `visibility: org`. |
| 403 | `catalog_editor_required`, `catalog_publisher_required`, `catalog_owner_team_required` | Catalog writes need worker/admin and membership in the relevant `owner_team` (both old and new on a transfer). |
| 404 | `task_not_found`, `knowledge_not_found`, `catalog_not_found` | Not in this team, or no such catalog entry. Cross-team task/knowledge IDs are indistinguishable from missing ones. |
| 409 | `stale_version` | `expected_version` does not match. Refresh and retry. |
| 409 | `task_not_claimable` | State is not `open`, `blocked` or expired `claimed`. |
| 409 | `task_not_claimed` | `/release` called on a task that is not currently `claimed`. |
| 409 | `invalid_or_expired_lease` | Wrong token, wrong actor, or expired lease. |
| 409 | `stale_evidence_or_state` | Evidence for the wrong revision or state. |
| 409 | `task_not_reviewable` | Review attempted outside `ready_for_review`. |
| 409 | `idempotency_conflict` | Same idempotency key, different body. |
| 413 | `request_too_large` | Body over 64 KiB. |
| 422 | `invalid_task`, `invalid_tags`, `invalid_claude_tag`, `conflicting_claude_tags`, `invalid_lease_duration`, `invalid_check_set`, `invalid_note`, `invalid_note_kind`, `invalid_review`, `invalid_review_decision`, `blank_knowledge`, `repository_not_registered`, `invalid_priority`, `invalid_links`, `invalid_acceptance`, `invalid_owner`, `owner_required_for_agent_created_tasks`, `invalid_visibility`, `invalid_catalog` | Validation failure. |
| 429 | `rate_limited` | Per-identity write rate exceeded (`rate_limits.per_identity_per_minute`). |
