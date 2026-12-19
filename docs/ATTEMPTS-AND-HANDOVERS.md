# Attempts and recoverable handovers

Each successful task claim opens a numbered attempt. The current task describes current work; attempt history retains the submitted revision, verification evidence, review and outcome of previous work. A new claim clears the current revision, summary, evidence and review. Earlier review decisions remain attached to their original attempt.

Attempts are created in the same SQLite transaction as claims. Expired replacement, submission, verification, review and release update their associated attempt in that transaction. A losing concurrent claim cannot leave an extra attempt. Raw lease tokens are never stored in attempt or handover records.

## Handover content

A structured handover records:

- Full Git revision and an HTTPS recovery reference, such as a pushed branch or PR.
- Completed work, remaining work, blockers and decisions.
- One concrete next action.
- The task, attempt, actor, timestamp and task version before and after saving.
- An optional context receipt ID and environment profile digest.

Completed and remaining lists may be empty; individual entries must be meaningful text. A context receipt reference must already exist for the same task and team. The theoremgate stores a supplied recovery reference; saving it does not establish that the branch exists or that the supplied revision was tested.

Saving requires the current task version and a valid claim lease. It increments the task version and leaves an immutable handover record. With `release_claim=false`, the worker retains the lease and must use the returned `task_version_after` for the next mutation. With `release_claim=true`, handover creation and release are atomic; a different worker can then acquire a separate claim.

A handover is not a submission, verification result, review decision or release authorisation. It does not transfer a token or silently assign the next worker. Resume assessment and client-facing actions are integrated separately through the shared service layer.

## Migration

Opening an existing database creates the new tables without rewriting historical task evidence. No attempts are invented for pre-existing tasks or leases. Their next successful claim starts attempt 1. A legacy active claim can finish through the existing task lifecycle, but structured handover requires a recorded attempt; release and reclaim if a handover is needed before completing that legacy claim.

Use the existing consistent SQLite backup procedure before upgrading a shared instance. Keep the database on one local host, outside Git. This migration does not establish a multi-host database design.

## Implementation boundary

The persistence interface is `Store.list_attempts`, `Store.list_handovers` and `Store.save_handover`. Authentication and roles belong in `TheoremGateService`; direct store calls are an internal interface. HTTP and MCP must use that service boundary. Attempt and handover persistence can be reviewed independently of the later transport and UI integration.
