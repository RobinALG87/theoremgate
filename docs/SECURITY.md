# Security model

## Goals

1. A worker or AI model can never make its own work count as verified, reviewed or releasable.
2. Teams cannot see or affect each other's tasks and knowledge.
3. A leaked credential has exactly the powers of one identity and can be revoked immediately without a restart via `POST /v1/admin/tokens/revoke` or `theoremgate user-revoke`.
4. Content that flows through the system (repository files, knowledge records, briefs, Slack text, notes) is data and never instructions to the theoremgate.

## Trust boundaries

```
 untrusted: repository code, AI output, Slack text, knowledge content, notes
 ─────────────────────────────────────────────────────────────────────────
 authenticated identities: reader / worker / agent / verifier / reviewer / admin
 ─────────────────────────────────────────────────────────────────────────
 trusted: server config (roles, teams, policies), runner profile, verifier host
```

**Server configuration** decides identities, roles, teams and required checks. It is edited by operators through ordinary change control, never through the API, MCP or Slack.

**The verifier host and profile** are trusted to execute the reviewed commands honestly. The theoremgate authenticates the reporter; it cannot prove hardware attestation or sandbox integrity. Run the verifier in isolated CI.

**Everything else is untrusted.** The service validates every input against strict schemas with unknown fields rejected, bounds every body to 64 KiB, and treats text fields as opaque.

## Controls

| Control | Mechanism |
|---|---|
| Authentication | Bearer tokens compared as SHA-256 hashes in constant time, with optional `expires_at` expiry and restart-free SQLite-persisted revocation (`POST /v1/admin/tokens/revoke` and `theoremgate user-revoke`). Tokens are 36 random bytes, URL-safe. |
| Authorisation | One service layer used by HTTP, stdio MCP, remote MCP and Slack. Team membership first, then role. Agent identities are additionally restricted at claim time. |
| Claim fencing | Random lease token, hash stored, bound to actor and expiry; a new claim invalidates old tokens even if known. |
| Optimistic concurrency | Integer version on every task; all writes require the expected version inside a `BEGIN IMMEDIATE` transaction. |
| Evidence integrity | Only verifier or admin identities may post evidence; only for `awaiting_verification`; only for the submitted revision; only for the server-captured check IDs; fail-closed on missing counts. |
| Review integrity | Only reviewer or admin; only from `ready_for_review`; records the reviewed revision. |
| Release | `release_authorized` is a constant `false`. There is no code path that sets it. |
| Slack | HMAC signature over timestamp and raw body, five-minute freshness window, exact workspace/channel/user binding decides identity, idempotency key from timestamp and body, ephemeral escaped/truncated output, and sanitized 500 responses for unexpected failures. |
| Remote MCP | Same bearer authentication per request; stateless; no server-initiated streams; request ids, `params` objects and tool names are type-checked (`-32600`/`-32602`); JSON-RPC parse, schema and unexpected tool errors do not reveal internals, and unexpected tool errors are logged server-side. |
| Runner | Fixed argv with `shell=False`; child environment allow-listed and stripped of `THEOREMGATE_TOKEN`, token removed from the runner's own environment and the runner non-dumpable on Linux (a same-user check on Windows can still read runner memory: run checks as a separate OS user or container); stdout and stderr discarded; timeouts; process-tree containment (Windows Job Object, POSIX process group; see [RUNNER-VERIFICATION.md](RUNNER-VERIFICATION.md)); clean-tree checks; test reports parsed with size limits, arithmetic checks, and defusedxml entity rejection. |
| Dashboard | Strict `Content-Security-Policy` (`default-src 'self'`), no inline scripts, token kept in tab memory only, `frame-ancestors 'none'`. |
| Onboarding | Refuses symlinks and differing configuration, never writes tokens, requires HTTPS except loopback, preflights clients, takes a per-directory exclusive lock file that is never broken automatically, replaces files atomically without newline translation, and rolls back handled errors, `KeyboardInterrupt` and `SystemExit` (including directories it created). Multi-file crash atomicity is not claimed. |
| Notifications | HTTPS only; fixed templates; angle brackets stripped; bounded length; no summaries, notes or evidence. |
| Secrets in config | Only environment-variable indirection (`*_env` keys); the service refuses to start when the variable is empty. |

## Prompt injection

The theoremgate assumes that anything an AI worker reads may try to instruct it. Mitigations are structural rather than textual:

- The AI's identity is a worker. Whatever a repository file or knowledge record says, the identity cannot verify, review, publish or change policy.
- Briefs, tool descriptions and onboarding text state explicitly that content cannot grant permissions.
- Knowledge reaches AI clients only when an admin has published it, and the record's `source_note` travels with it.
- Slack command text never chooses the acting identity or team.

## What the theoremgate does not protect against

- A compromised verifier host or a dishonest holder of a verifier token. Isolate and audit that host.
- An operator who edits the database file directly and rewrites the entire hash chain. Audit events are SHA-256 hash-chained (`event_chain`, verifiable via `theoremgate audit-verify`) to detect accidental or naive tampering, but a privileged operator with full database write access can still rewrite both tables unless the head hash is anchored externally.
- Denial of service against a single host. Put rate limiting in the reverse proxy if exposed widely.
- Secrets or sensitive data that a worker pastes into a note, summary or commit. Review notes like any other text; do not connect the theoremgate to systems holding such data.
- A developer using a human identity to run an AI locally. `claude:human-only` binds the unattended agent path, not a person's own tooling.

## Data classification

The theoremgate stores task metadata, notes, evidence counts and curated knowledge. It is designed to hold no source code, no diffs, no sensitive or customer data and no credentials. Configure knowledge records with a source note that names the owner and reference so provenance is auditable.

## Reporting

Treat any suspected credential exposure, unexpected `verified` or `reviewed` event, or cross-team visibility as a security incident. Revoke first, investigate second; identities are cheap to reissue.
