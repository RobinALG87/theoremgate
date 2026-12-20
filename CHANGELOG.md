# Changelog

## 0.5.0b3 - Optional memory provider adapter (P3) beta (2026-12-21)

### Optional memory provider adapter (P3)

- Added stdlib-only `memory_adapter.py` with lazy, zero-startup-import `MnemoCoreObservationAdapter` mapping `mnemocore.memory-input-observation/1` strictly and fail-closed (`assurance="observed"`, regressing `journal_seq` rejection, tri-state `None` preservation, `review_current` gating, opaque cross-scope/unavailable handling, chunking up to 1,000 IDs, single-snapshot multi-chunk reads, parent symlink/reparse-point blocking, and zero content/path/exception leakage).
- Extended `input_policy.py` with version `2` (`memory_sources`), `ASSURANCE_INSUFFICIENT`, `max_observation_age_seconds`, `valid_until < observed_at` rejection, future-timestamp block preservation, `SOURCE_ID_PATTERN` alignment, and optional decision-level `assurance`/`valid_until` projections while keeping v1 configs and response shapes unchanged.
- Upgraded `input_store.py` (`SCHEMA_VERSION = 2`) with idempotent additive migration preserving `input-manifest/1` rows, `input-manifest/2` 5-tuple requirement identity, external snapshot prefetching outside `BEGIN IMMEDIATE`, `attempt_no`+`manifest_id` snapshot binding, wall-clock evaluation against `store.clock()`, `mode="off"` read skipping, and server-owned `integrations.memory_providers` hidden from `GET /v1/repositories`.
- Preserved `input_decision` on remote MCP refusals in `mcp_http.py` (`ServiceAdapter._call`) and `mcp_tools.py` (`dispatch`).
- Hardened against independent adversarial validation (two rounds): strict `current`/`revalidated` informational `reason_codes` allowlists verified against real MnemoCore `supersede()+revalidate()` and `quarantine()+restore()`, real `export_bundle()`/`import_bundle()` null-generation fail-closed handling, tampered v2 manifest field validation (including `journal_seq: null`), unresolved relative `db_path` preservation for junction checks, and dynamic macOS root firmlink handling.

## 0.5.0b2 - Input eligibility P0/P1 beta (2026-12-20)

### Input eligibility (opt-in)

- Repositories can set `input_policy: {"version": 1, "mode": "off" | "shadow" | "strict"}`. Absent or `off` keeps the previous advisory behaviour and response shapes.
- Strict and shadow claims bind each attempt to an immutable context receipt and a frozen input manifest in the claim's write transaction. Mandatory sources are enumerated before display budgeting.
- Submit, evidence and approval re-check the bound manifest on the same write connection. Strict mode refuses a transition that is not eligible with HTTP 409 (`input_eligibility_hold` / `input_eligibility_block`) and an `input_decision` projection; the denied decision is recorded and the task is not advanced.
- Policy changes append monotonic generations; A -> B -> A no longer looks unchanged once B was observed. Unchanged restarts add no generation.
- Strict mode enforces per-attempt separation of duties: the claimant cannot verify or approve, and the verifier cannot approve.
- New `rework` command, read-only `eligibility` and `input-decisions` endpoints, and the read-only `theoremgate_eligibility` MCP tool.
- Unsupported newer input schema, or a strict database opened without the gate, fails closed with 503 `input_gate_unavailable` for strict repositories only.
- Independent P0/P1 review hardening: optional-to-mandatory knowledge promotion triggers `MEMBERSHIP_CHANGED`, malformed manifests record `INPUT_CONTRACT_INVALID` instead of raising 500, `view()` checks the latest policy generation without false `eligible` on unobserved A->B->A reverts, `valid_until` expiry preserves conclusive `block` outcomes, `held_evidence` is capped at 20 entries per attempt, and `TheoremGateClientError` preserves `input_decision`.

## 0.5.0b1 - Public beta (2026-12-19)

### Independent review fixes (independent review of `c05aae6`)

- `backup` refuses the live database and its WAL/SHM/journal files (including path aliases); replacing them split open connections across two inodes on Linux.
- `audit-verify` opens an existing database read-only, never creates one, and reports `database_missing`, `schema_missing` or `database_unreadable` as structured failures. Verification now detects orphaned chain rows, sequence gaps, tail truncation (`sqlite_sequence`), and task-body tampering (each event chains a SHA-256 of the saved task body). Integer clocks no longer cause false mismatches. Pre-chain databases get an explicit, reported `audit_baseline`.
- `user-revoke` revokes all matched hashes in one transaction and refuses a missing database; `user-rotate` without `--keep-previous` revokes the replaced hash immediately. Revoke/rotate refuse a symlinked config before resolving it.
- Azure DevOps PR links and service-hook events are bound to the configured host, organization and project; foreign links no longer select tasks or receive a `succeeded` status. `service_hook_secret` must be a non-empty string.
- Slack bindings act only while their actor holds an unexpired, unrevoked token matching the binding's team and role.
- `user-revoke` and `user-rotate` verify that the configured database contains the TheoremGate schema before opening it, and CLI commands catch `sqlite3.Error` as structured local-input errors instead of printing tracebacks.
- `backup` normalizes Windows extended-length (`\\?\`) paths before live-database/sidecar rejection and explicitly closes its source SQLite connection on exit.
- Embedded Pydantic MCP schemas (`theoremgate_handover`, `theoremgate_change_save`) use end-of-string anchors so trailing newlines are rejected consistently across all MCP tools.
- `BoundedDispatcher.available_permits()` tracks permits with a lock-protected counter instead of draining the semaphore, and the Azure Pipelines Python verification example uses `exec theoremgate-verify` so the parent shell does not retain `THEOREMGATE_TOKEN`.
- `theoremgate backup` refuses missing, empty, or wrong-schema databases instead of creating an empty database; `lifespan` isolates `notifier.close()` and `ado.close()` with `try/finally`; Azure DevOps webhook lookup uses a SQLite JSON1 pre-filter for `pull_request` links; task briefs and docs cleaned up for public beta release.
- Outbound Slack/Azure DevOps delivery uses one bounded dispatcher with exactly-once permits, terminal `close()` owned by the application lifespan, and post-commit notification failures are logged instead of turning a stored write into an error.
- Remote MCP validates JSON-RPC batches per element; the HTTP client rejects non-2xx success bodies and empty change IDs; request logs escape control characters; client disconnects log as 499 instead of 500; unhandled 500s keep `X-Request-Id` and security headers.
- The runner removes `THEOREMGATE_TOKEN` from its own environment and is non-dumpable on Linux; the POSIX group drain fails closed on unreadable `/proc` and re-signals survivors. Runner docs state the same-user credential boundary and Windows broker escapes.

### Identity and packaging

- Completed the TheoremGate rebrand across the package, CLI, environment variables, container configuration, skill packs, tests, and documentation.
- Added the previous product identity to privacy-scan markers with regression coverage.

### Pre-launch polish (bounded webhooks, audit chain, read-only compose, CI wheel smoke)

- Replaced unbounded per-event `threading.Thread` spawning in `notify.py` and `azure_devops.py` with bounded `ThreadPoolExecutor(max_workers=4)` + semaphore backpressure (`max_pending=64`) and sanitized drop warnings.
- Added tamper-evident SHA-256 hash chaining on audit events (`event_chain` table), `Store.verify_audit_chain()`, and `theoremgate audit-verify` CLI command.
- Set `PRAGMA journal_size_limit=67108864` (64 MiB) per SQLite connection in `store.py` to bound long-term WAL growth.
- Added rate limiting (HTTP 429) on authenticated `/connectors/azure-devops/hooks` and `/connectors/slack/commands` endpoints.
- Enabled `read_only: true` + `tmpfs: [/tmp:rw,noexec,nosuid,size=64m]` in `compose.yaml` and `deploy/compose.easy.yaml`.
- Added a non-editable wheel install smoke test to `.github/workflows/ci.yml` and added `.github/dependabot.yml` for `uv` and `github-actions`.

### Path-traversal, Linux zombie-reaper, CI matrix & Caddy/sandbox hardening

- Hardened `TASK_ID` schema in `mcp_tools.py` and added strict path-segment validation/encoding (`_segment` / `_safe_segment`) plus explicit `follow_redirects=False` in `client.py`, `runner.py`, and `quickstart.py`, closing HTTP path-traversal vectors from untrusted MCP tool arguments.
- Fixed POSIX `_wait_group_exit` in `process_tree.py` to inspect `/proc/<pid>/stat` on Linux so dead zombie grandchildren awaiting PID 1 reaping in non-`--init` containers do not trigger false `ContainmentError` failures (reproduced and verified on Linux CPython 3.13.14 + .NET 8.0.428).
- Fixed `.github/workflows/ci.yml` to set `UV_PYTHON: ${{ matrix.python }}` so the Python 3.13 matrix job executes CPython 3.13 instead of `.python-version` (3.12).
- Added browser-side HTTPS URL validation (`safeExternalUrl`), `rel="noopener noreferrer"`, and non-JSON error handling in `src/theoremgate/assets/app.js`.
- Verified `deploy/Caddyfile` with `caddy:2.10-alpine validate`, live HTTPS reverse-proxy forwarding (CSP, HSTS, `-Server`, `Authorization`, `/v1/me`, `/mcp`), real `runner._run_check` grandchild containment inside a `--init --network=none --read-only --pids-limit=64 --cap-drop=ALL` container, and full Linux CPython 3.13.14 + .NET 8.0.428 suite (`THEOREMGATE_REQUIRE_DOTNET=1`).

### Production operations, Linux/.NET & Docker verification

- Added optional token expiry (`expires_at`, `user-add --expires-in-days`), restart-free SQLite-persisted token revocation (`POST /v1/admin/tokens/revoke`, `GET /v1/admin/tokens/revoked`, `theoremgate user-revoke`), and token rotation (`theoremgate user-rotate` with optional `--keep-previous` dual-token rollover).
- Added correlation IDs (`X-Request-Id`), structured secret-free HTTP request logs, and admin-authenticated Prometheus operational metrics (`GET /v1/metrics`).
- Fixed `Dockerfile` to copy `README.md`, `LICENSE`, and `NOTICE` required by Hatchling metadata and install with `--no-editable`.
- Verified full test suite on Linux x86_64 (CPython 3.12.13 + .NET 8.0.428 with `THEOREMGATE_REQUIRE_DOTNET=1`, exercising POSIX `process_tree.py` and the live .NET adapter), plus live `deploy/compose.easy.yaml` build/health, measured online backup/restore drill, live restart-free container revocation, and isolated verifier sandbox container flags.

### Production-readiness review hardening

- Hardened Azure DevOps PR URL parsing and status URL construction: `parse_pull_request_url` now requires HTTPS, rejects path traversal and encoded separators, decodes repository names with spaces, and `_status_url` URL-encodes both project and repository segments. `find_tasks_by_pull_request` now scans all team tasks rather than only the first page.
- Enforced full parent-directory symlink checks in `onboarding.py` and `clients.py` (matching `skill_pack.py`), fixed lock cleanup when writing the lock metadata fails, added cross-team conflict detection for `AGENTS.md`, and normalized invalid UTF-8, non-object `project.json`, and non-table `mcp_servers` TOML errors to `OnboardingConflict` / `ClientConflict`.
- Hardened remote MCP (`mcp_http.py`): rejected `NaN`/`Infinity` JSON constants (preventing HTTP 500), validated `method` as a non-empty string, preserved `"id": null` requests instead of dropping them as notifications, accepted `"arguments": null` for zero-arg tools, rejected non-object `arguments` with `-32602`, bounded JSON-RPC batches to 32 items, and offloaded blocking dispatch to the threadpool.
- Enforced fail-closed validation of unknown fields and invalid types across `tokens`, `notifications`, `integrations`, `rate_limits`, `teams`, and `slack` in `config.py`, and hardened `add_identity` with symlink checks, fsync, and `BaseException` cleanup.
- Hardened `process_tree.py`: Windows now checks `TerminateJobObject` return status, cleans up suspended children on `BaseException` during setup, and bounds `process.wait` on containment failure; POSIX translates `PermissionError` in `killpg` to `ContainmentError`, bounds `process.wait`, and waits for the process group to drain.
- Added `follow_redirects=False`, HTTP status error checks (`raise_for_status()`), and bounded `.sent` history in `notify.py` and `azure_devops.py`; switched `RateLimiter` to `time.monotonic()`; added baseline HTTP security headers (`Cache-Control: no-store` on API/MCP/connector routes, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`) and fast `Content-Length` rejection in `middleware.py`.
- Added an integrity-checked, atomic online SQLite backup command (`Store.backup` and `theoremgate backup --output <path>`) and hardened `deploy/backup.sh` with `umask 077`, integrity checks, and cleanup traps.

### Production-MVP hardening

- Runner checks now contain their whole process tree: a Windows Job Object (child created suspended, then assigned and resumed) or a POSIX process group, terminated on timeout and after normal exit. Containment failure fails the check closed. Child stderr is discarded instead of buffered without a bound.
- Onboarding takes a per-directory exclusive lock (`.theoremgate/onboarding.lock`) that is never broken automatically, rolls back on `KeyboardInterrupt`/`SystemExit` as well as handled errors, removes directories a rolled-back run created, and names unrestored files when rollback is incomplete.
- Onboarding and Codex client writes no longer translate existing CRLF line endings when extending a file.
- Remote MCP validates request ids, `params` objects and tool names explicitly instead of crashing on non-object params; the `cast` was removed.
- Unexpected MCP tool failures are logged server-side with a sanitized client response; Slack and Azure DevOps delivery failures log only the error type instead of being silently discarded.
- The Azure DevOps service hook rejects wrongly typed resource fields and path-like repository or pull-request identifiers with `400 invalid_payload`.
- Azure DevOps work-item refresh treats only transport, response-format and recursion errors as expected failures; programming errors propagate and no longer overwrite the cache as a request failure.

## 0.5.0b1 - Clean-room beta candidate

### Identity and packaging

- Established the independent TheoremGate package, CLI names, MIT license, and neutral public documentation.
- Replaced internal identifiers and the real catalog seed with synthetic examples.
- Aligned package, module, and Docker image versions at 0.5.0b1 with a consistency test.
- Excluded local handover files, runtime state, credentials, and internal proposals from public artifacts.

### Security and reliability

- Replaced stdlib XML parsing with defusedxml and added entity-rejection regression tests.
- Removed dynamic SQL placeholder construction from explicit knowledge lookups.
- Narrowed Slack client-error handling; unexpected failures now log server-side and return a sanitized 500 response.
- Added client preflight, atomic file replacement, and best-effort rollback to repository onboarding.
- Preserved separate worker, verifier, reviewer, and administrator authorities; `release_authorized` remains false.

### Quality gates

- Added mypy, Bandit, coverage, privacy-scan, secret-scan, and package-build checks to CI.
- Enabled additional Ruff rules while documenting the intentional FastAPI `Depends` exception.
- Split configuration validation into focused identity, repository, team, notification, integration, and rate-limit validators.
- Added scanner self-tests and fail-before/pass-after regression evidence for onboarding, Slack, and XML fixes.

### Known limits

- Beta candidate only: no external security review, production pilot, SSO, MFA, HA, or multi-host database.
- Multi-file onboarding is not crash-atomic as a single transaction; review after interrupted writes.
- The verification runner is not an OS sandbox; process-tree containment belongs to the CI isolation boundary.
- Docker deployment, backup/restore, live IDE discovery, and real Slack/Azure DevOps tenants remain unverified unless explicitly recorded in `docs/VERIFICATION.md`.
