# MVP architecture

```mermaid
flowchart LR
  C[Claude Code or MCP client] --> M[Local stdio adapter]
  M --> A[Authenticated HTTP service]
  G[Claude Tag / cloud agent] -->|Bearer connector| P[Remote MCP /mcp]
  P --> V[Service layer: roles and teams]
  A --> V
  W[Web dashboard] --> A
  S[Signed Slack /theoremgate] --> V
  V --> D[Local transactional SQLite]
  V -.optional.-> N[Slack webhook notifications]
  R[Independent CI runner] --> A
  H[Human reviewer] --> A
  R --> T[Disposable checkout and real tests]
```

All transports call one service layer that enforces team membership and roles, so no transport can widen what an identity may do. The remote MCP endpoint is stateless JSON-RPC over HTTP: every request is authenticated, nothing is cached per session, and it needs no lifespan hooks.

The service stores team-scoped tasks, captured verification requirements, versions, leases, notes and audit events. It does not execute code, ingest repositories or forward source material to a model. The coding client works in its own checkout. The trusted runner executes configured commands in a separate environment and submits structured evidence with a verifier identity.

## Task lifecycle

`open → claimed → awaiting_verification → ready_for_review | blocked → approved | blocked`

`blocked` tasks may be claimed again, including after a reviewer requests changes. `approved` is terminal and records the reviewer, comment and reviewed revision. An expired claim may be acquired by another worker. Every mutation checks an optimistic integer version inside a transaction. A claim uses a random lease token, stores only its hash, and binds it to the actor and expiry. A new claim fences stale holders even if they know an earlier token.

`ready_for_review` is a verification state and `approved` is a review record. No endpoint merges code, authorises a release or grants deployment authority; `release_authorized` is always false. Normal branch policies remain necessary.

Notes live in their own table and never change a task's version, so an AI worker can report progress without invalidating the `expected_version` it holds. Tag changes do bump the version.

## Identity and ownership

Server configuration maps token hashes to actors, roles, explicit teams and a kind (`human` or `agent`). Every operation checks membership before accessing a task. Worker credentials cannot post evidence or review. Verifier credentials cannot claim, create or review. Reviewers can only read, note and review. Administrators can perform every function in their configured teams and must be treated as privileged operators. Agent identities are restricted to reader or worker, see only `claude:ready` tasks through `theoremgate_next`, and are refused on `claude:human-only` tasks; the tag protects the unattended agent path, not a developer's own tools.

Slack uses the app signing secret and an exact workspace/channel/user binding. The binding determines the actor and team; command text cannot choose either. Signed command retries use a persistent idempotency key derived from timestamp and raw body. Events are durable within this service, not tamper-proof against an operator who controls the database file.

The MVP uses static configuration and requires restart for identity/policy changes. It has no SSO, automated key distribution or horizontally distributed database. Configuration and runner-profile changes require ordinary ownership and review outside agent-controlled task input.

## Evidence boundary

Repository policy is captured when the task is created. A policy update does not retroactively strengthen existing tasks: recreate affected open work under the new policy. Tests are tied to the submitted revision and the runner checks that the checkout remains clean. A trusted verifier can still lie; token authentication identifies the reporter and does not prove hardware attestation or sandbox integrity.

Test records require status, exit code, test count and failure/error/skip counts. Missing checks or counts cannot make a task ready. `details` is diagnostic text, not a field used to decide correctness. Assertions and acceptance expectations remain review responsibilities.

## Knowledge authority

Knowledge records use the same team boundary and local transactional database as tasks, with their own immutable revision rows and optimistic edits. Workers may edit drafts; admins publish, archive or revise other states. Published content is available through read-only MCP tools. It is reference material and cannot change server-owned check requirements, roles or release authority. The dashboard renders content as plain text. No file ingestion, URL fetching, embedding or automatic publication is performed. Source notes identify provenance supplied by editors; the service does not independently verify those sources.

Runtime knowledge stays outside Git. Back up the service database to preserve knowledge and its history.

## Scale and recovery

One HTTP service host supports concurrent team clients. SQLite WAL, short transactions and `BEGIN IMMEDIATE` serialize conflicting writes; each operation opens a separate connection with a bounded busy timeout. Do not use a shared network filesystem or claim multi-region/HA support.

Back up the database using SQLite's backup facility or stop the service before copying it; copying the main file alone while WAL writes are active is insufficient. Protect backups as task metadata. Preserve server configuration separately and distribute replacement credentials after loss or compromise.

Onboarding writes only a small local integration diff. It does not overwrite conflicting configuration, automatically upgrade every repository, create GitHub/ADO PRs, or provision build infrastructure. Those integration points are not implemented. A writing run holds `.theoremgate/onboarding.lock` (exclusive create) so a second onboarding of the same directory fails closed; a lock left by a killed process is reported, never broken automatically. Each file is replaced atomically, existing bytes are kept as-is, and handled errors, `KeyboardInterrupt` and `SystemExit` trigger rollback, including removal of directories the run created. A hard kill, crash or power loss between file replacements, or during rollback, can still leave mixed versions and a stale lock.

## Briefs and routing tags

A brief is computed on read from the task, its repository policy and published knowledge whose title or excerpt overlaps the task title. It is reference material: the prompt text states that it cannot grant permissions, and the endpoint is available to every member including readers and agents. The Claude Tag mention embeds only the task ID, team, repository and a short base revision prefix.

Tags in the `claude:` namespace are validated against a fixed list. Enforcement happens in the store at claim time using the caller's identity kind, so the rule holds for HTTP, both MCP transports and Slack alike.

## Notifications

When configured, the service posts short plain-text messages to a Slack incoming webhook after the transaction commits, from a daemon thread with a five-second timeout. Delivery failure never affects the stored state, and messages carry no summaries, notes or evidence details.

## Reuse and provenance

When adapting external code, preserve its license and attribution, adapt it to these contracts, and validate the behavior with local tests. External projects are not implicit runtime dependencies. Use explicit adapters for deliberately configured integrations so upstream changes cannot silently alter this system.

## Authority and recovery

The theoremgate adds coordination records without replacing the systems that own their
facts. Azure DevOps owns external work-item metadata and delivery tracking; Git
repositories own source and commits; a human review process owns review decisions;
reviewed published knowledge owns its curated guidance; and server configuration
owns repository policy, required checks, and environment profiles. The theoremgate
stores references, bounded snapshots, and observations. None of those records
can grant a role, change a repository policy, prove a checkout, or authorise a
release.

A context receipt is immutable coordination metadata. It records a canonical
digest and source IDs, versions, and selection reasons at the time it was saved.
On retrieval, current status and visibility are checked again. If a referenced
knowledge record or handover is no longer available, its prior prose is redacted
instead of being silently substituted with current text. Changed versions are
reported as stale. A structured handover supplies the intentional recovery
details; `resume` compares the caller's observed revision and current inputs, but
is an assessment only. Claiming, verification, and review retain their existing
separate authorities.

Shared changes provide lean work tracking when one concern needs delivery across
one or more components. A target points to the applicable repository and,
when available, its theoremgate task. It does not duplicate the external Azure DevOps
work item or create a second source of truth for code. Compatibility observations
are revision-bound and written only by a human verifier or administrator. Their
presence is not release approval, and compatibility recording is deliberately not
exposed through MCP worker tools.
