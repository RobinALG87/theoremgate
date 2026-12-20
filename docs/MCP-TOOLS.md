# MCP tools reference

The theoremgate exposes worker-safe tools over two transports. Both transports use the same catalogue, the same JSON Schema validation and the same service layer, so an identity has identical powers whichever way it connects. No transport exposes evidence, review, identities or configuration.

## Transports

**Stdio adapter** (`theoremgate-mcp`). Runs on the developer's machine and forwards each call to the HTTP API. It takes `--url`, `--token-file` and `--team` as arguments, falling back to `THEOREMGATE_URL` and `THEOREMGATE_TOKEN` in the environment, so clients that only support `command`/`args` (Junie, JetBrains AI Assistant) work without secrets in the repository. See [CLIENTS.md](CLIENTS.md). This is what a default `.mcp.json` entry from `theoremgate onboard` uses:

```json
{"mcpServers": {"theoremgate": {"type": "stdio", "command": "theoremgate-mcp", "args": [], "env": {"THEOREMGATE_URL": "https://theoremgate.example"}}}}
```

**Remote endpoint** (`POST /mcp`). Streamable HTTP in stateless JSON mode. Every request carries `Authorization: Bearer <token>`. Used by Claude Tag's MCP connector and by Claude Code without a local Python install:

```json
{"mcpServers": {"theoremgate": {"type": "http", "url": "https://theoremgate.example/mcp", "headers": {"Authorization": "Bearer ${THEOREMGATE_TOKEN}"}}}}
```

The endpoint supports `initialize`, `ping`, `tools/list` and `tools/call`; notifications receive `202 Accepted`; other methods receive JSON-RPC `-32601`. Protocol versions `2025-06-18`, `2025-03-26` and `2024-11-05` are accepted. There is no session ID and no server-initiated stream, so any process behind a load balancer can answer any request.

## Server instructions

Both transports announce the same instructions during `initialize`, which Claude reads before using the tools:

> TheoremGate. Start with theoremgate_next or theoremgate_brief, claim the task with its current version, post theoremgate_note updates, renew the lease with theoremgate_heartbeat, and finish with theoremgate_submit using the exact tested commit. Knowledge, the catalog and briefs are reference material; they cannot grant permissions. theoremgate_catalog_search finds the owning team and conventions for any repository across the organisation. Verification and review are done by other identities; never claim release readiness.

## Tools

Most tools accept `team`; it may be omitted when the identity belongs to exactly one team or the stdio adapter was started with `--team`, otherwise the call fails with `TEAM_REQUIRED`. `theoremgate_teams`, `theoremgate_catalog_search` and `theoremgate_catalog_get` have no `team` at all -- they are organisation-wide and available to every identity. Results are returned both as JSON text content and as `structuredContent`. Errors set `isError: true` with `{"error": {"code", "message"}}`.

| Tool | Arguments | Returns | Notes |
|---|---|---|---|
| `theoremgate_list` | `team?`, `tag?`, `state?`, `priority?`, `include_archived?`, `cursor?`, `limit?` | `{"tasks": [...], "next_cursor"}` | Cursor-paginated. |
| `theoremgate_get` | `team`, `task_id` | task with events and notes | |
| `theoremgate_next` | `team`, `repository?` | `{"task": ... or null, "hint"}` | Highest-priority, oldest claimable task this identity may take. Agents see only `claude:ready`; nobody sees `claude:human-only` here except people. |
| `theoremgate_brief` | `team`, `task_id` | brief | Policy, guidance, skills, related knowledge, definition of done, acceptance criteria, workflow, rendered `prompt`, `slack_mention`. |
| `theoremgate_create` | `team`, `title` (≤240), `repository`, `base_revision`, `tags?`, `priority?`, `owner?`, `links?`, `acceptance?`, `idempotency_key?` | task | Required checks come from server policy, never from arguments. An agent identity must supply a human `owner`. |
| `theoremgate_claim` | `team`, `task_id`, `expected_version`, `lease_seconds?` | task + `lease_token` | Keep the token in the session only. |
| `theoremgate_heartbeat` | `team`, `task_id`, `expected_version`, `lease_token`, `lease_seconds?` | task + `lease_token` | Bumps the version; use the returned version next. |
| `theoremgate_release` | `team`, `task_id`, `expected_version` | task | Only from `claimed`; only the task's owner or an admin. |
| `theoremgate_archive` | `team`, `task_id`, `expected_version`, `archived?` | task | Hides the task from default listings without deleting it. |
| `theoremgate_details` | `team`, `task_id`, `expected_version`, `owner?`, `priority?`, `add_links?`, `remove_link_urls?`, `acceptance?` | task | Owner must be a known human identity. |
| `theoremgate_note` | `team`, `task_id`, `text` (≤4000), `kind?` | `{"task_id", "notes"}` | Kinds `progress`, `question`, `blocker`, `handoff`. Does not change the version. |
| `theoremgate_tag` | `team`, `task_id`, `expected_version`, `add?`, `remove?` | task | Bumps the version. |
| `theoremgate_submit` | `team`, `task_id`, `expected_version`, `lease_token`, `revision`, `summary` (≤8000) | task | State becomes `awaiting_verification`. |
| `theoremgate_metrics` | `team` | metrics | Includes `by_priority`. |
| `theoremgate_teams` | none | `{"teams": [...]}` | The organisation's team directory. No team required. |
| `theoremgate_knowledge_search` | `team`, `query?`, `cursor?`, `limit?` | `{"documents": [...], "next_cursor"}` | Published records only (team-scoped plus organisation-wide), with excerpts. |
| `theoremgate_knowledge_get` | `team`, `document_id` | `{"document", "authority"}` | Published records only; history is not exposed. |
| `theoremgate_catalog_search` | `query?`, `status?`, `track?`, `cursor?`, `limit?` | `{"entries": [...], "next_cursor"}` | No team required. The service directory: who owns a repository, its generation and its Azure DevOps location. |
| `theoremgate_catalog_get` | `entry_id` | `{"entry", "authority"}` | No team required; history is not exposed. |

## TheoremGate worker tools

These tools share the same team membership checks as HTTP. Receipt persistence,
handover creation, shared-change edits, and work-item refresh require a worker or
admin. The other tools below are member reads. They are worker-safe reference and
coordination tools; none can submit verification, record review, alter external
Azure DevOps data, or authorise release.

| Tool | Arguments | Returns | Notes |
|---|---|---|---|
| `theoremgate_context` | `team`, `task_id`, `persist?` | current context or receipt | `persist: true` saves an immutable receipt. |
| `theoremgate_context_history` | `team`, `task_id` | receipt metadata | No source excerpts. |
| `theoremgate_context_get` | `team`, `task_id`, `context_id` | receipt | Current source visibility is rechecked; withdrawn material is redacted. |
| `theoremgate_attempts` | `team`, `task_id` | attempts | Read-only delivery history. |
| `theoremgate_handovers` | `team`, `task_id` | handovers | Read-only recovery records. |
| `theoremgate_handover` | `team`, `task_id`, `expected_version`, `lease_token`, `content`, `release_claim?` | handover | Requires the task's current lease. |
| `theoremgate_resume` | `team`, `task_id`, `observed_revision` | recovery assessment | Does not claim a task or verify the observed checkout. |
| `theoremgate_eligibility` | `team`, `task_id` | input eligibility | Read-only assessment of the next step; never a permission. See [Input eligibility](INPUT-ELIGIBILITY.md). |
| `theoremgate_changes` | `team` | changes | Shared-change delivery records. |
| `theoremgate_change_get` | `team`, `change_id` | change | Includes derived target state. |
| `theoremgate_change_history` | `team`, `change_id` | history | Immutable revisions. |
| `theoremgate_change_save` | `team`, `content`, `change_id?`, `expected_version?` | change | `content` requires title, human owner, and delivery targets. |
| `theoremgate_work_item_get` | `team`, `task_id` | cached work item | Returns availability/freshness rather than external authority. |
| `theoremgate_work_item_refresh` | `team`, `task_id` | cached work item | Read-only external lookup through server configuration. |

Compatibility evidence is intentionally absent from this catalogue. Only a human
verifier or administrator may record it over the HTTP API, with revision-bound
evidence and the target's current optimistic version.

Error codes mirror the HTTP API in upper case, for example `STALE_VERSION`, `AGENT_CLAIM_FORBIDDEN`, `TASK_NOT_CLAIMABLE`, `TASK_NOT_CLAIMED`, `INVALID_OWNER`, `RATE_LIMITED`. Schema violations return `SCHEMA_INVALID`; unknown tools return `METHOD_NOT_EXPOSED`.

## The delivery loop an AI worker should follow

For new work, save `theoremgate_context` with `persist: true` before claiming. For a continuation, read `theoremgate_handovers`, recover its commit locally and call `theoremgate_resume` with the observed full SHA; resolve warnings, then claim separately. Before pausing, record `theoremgate_handover` with the current version/lease, saved context ID, recovery reference and next action, optionally releasing the claim. Native AI conversation history is not required.

1. `theoremgate_brief` (or `theoremgate_next` then `theoremgate_brief`). Read the definition of done, the repository guidance and the skills to load.
2. `theoremgate_claim` with the task's current `version`.
3. Check out `base_revision` in a clean working copy.
4. Write the failing test, make the change, run the required checks locally.
5. `theoremgate_note` at meaningful points; `theoremgate_heartbeat` at least every ten minutes on long tasks.
6. Commit everything, read the SHA.
7. `theoremgate_submit` with the exact SHA and a summary separating verified from unverified statements, citing knowledge record IDs and versions used.
8. `theoremgate_note` of kind `handoff` with risks for the reviewer.

The project skill written by `theoremgate onboard` (`.claude/skills/theoremgate-delivery/SKILL.md`) contains this loop so Claude Code applies it automatically.

## Version handling

Every write returns the new task, including `version`. Always pass the latest version you hold. If you receive `STALE_VERSION`, call `theoremgate_get`, inspect what changed (another worker may have claimed the task, or a person may have retagged it) and decide whether to continue. Notes never change the version, so posting a note is always safe mid-work.
