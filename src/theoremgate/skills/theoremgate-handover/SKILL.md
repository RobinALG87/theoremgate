---
name: theoremgate-handover
description: Preserve or recover an TheoremGate task when a developer pauses, changes AI clients, or takes over someone else's work.
---

# Preserve continuity

Use team `{{TEAM}}`, repository `{{REPOSITORY}}`, subject to the actual task mapping.

On resume, read `theoremgate_handovers` and relevant `theoremgate_attempts`. Inspect local Git state without discarding work, recover the handover revision when available, then call `theoremgate_resume` with the full observed SHA. Resolve warnings affecting the next action. Resume does not verify a checkout or acquire a lease; claim separately using current state.

During work, log meaningful decisions, blockers and outcomes through `theoremgate_note`. Avoid a transcript of every tool call. Renew leases according to their expiry. Never place tokens in notes or artifacts.

Before pausing with a valid claim, call `theoremgate_handover` with the current version, lease, saved context ID, exact recoverable revision/reference, completed work, remaining work, blockers and next action. Release the claim when transferring work. If there is no recoverable commit or reference, report the incomplete state instead of inventing one. Do not push or publish material beyond the user's authorization merely to produce a link.

Separate results by legacy/current target. Include relevant source IDs and versions, changed assumptions and test limitations. Use theoremgate-test-preparation when the next person is a tester. An expired claim is interrupted work, not completed work; use the authorized recovery path.
