# Operations

This page is for whoever runs the theoremgate for a team: deployment, exposure, identities, backups, upgrades and incident handling.

## Deployment shapes

**Local trial.** `uv run theoremgate serve` on loopback. Fine for one machine; token files live in `.state/`.

**Team service with Docker Compose.** The included `compose.yaml` builds the image, keeps the port on loopback (`127.0.0.1:8000`), stores the database in a named volume and mounts only the hashed `config.json` read-only. The container runs as UID 10001 with all capabilities dropped and `no-new-privileges`. On Linux the mounted config must be readable by that UID (`chmod 644 .state/config.json` is enough for the hash-only file; keep `.token` files private).

```powershell
docker compose up --build -d
docker compose logs -f theoremgate
```

**Remote developers and Claude Tag.** Put the service behind your approved HTTPS reverse proxy or VPN and point clients at that URL. Claude Tag's MCP connector must be able to reach `https://<theoremgate>/mcp` from Anthropic's cloud. Never expose the plain HTTP port to the internet. The reverse proxy should:

- terminate TLS and forward `Authorization` unchanged;
- allow request bodies of at least 64 KiB;
- not cache anything (the service already sends `Cache-Control: no-store` on sensitive responses);
- optionally restrict `/connectors/slack/commands` to Slack's egress ranges and `/mcp` to the sources you expect.

**Scale.** One service host with local SQLite in WAL mode serves many concurrent clients and processes. It is not horizontally scaled or highly available. Never place the database on a network share or open one file from two hosts. The remote MCP endpoint and the HTTP API are stateless, but no PostgreSQL or multi-host adapter is implemented.

## Identity lifecycle

- **Provision** with `theoremgate user-add` (optionally `--expires-in-days N` to set an automatic `expires_at` epoch deadline). One identity per person, per CI runner and per AI connector. Give AI connectors kind `agent`.
- **Distribute** the token file to exactly the intended person or system through an approved channel. The config file never contains tokens.
- **Revoke without restart** via `POST /v1/admin/tokens/revoke` (admin bearer token) or `theoremgate --config <path> user-revoke --actor <actor> --reason "<why>"`. The SHA-256 hash is persisted in SQLite `revoked_tokens`, taking immediate effect across HTTP and remote MCP without restarting the service; `user-revoke` revokes every matched hash in one SQLite transaction (all or nothing, safe to retry) and only then removes the records from `config.json`. It refuses to run when the configured database file does not exist, so it never reports success against a fresh database the service does not read: run it where `db_path` (or `THEOREMGATE_DB_PATH`) points at the live database — for example inside the `compose.easy.yaml` container, whose config lives on the writable `/data` volume. With `compose.yaml`/`compose.prod.yaml` the config is mounted read-only, so use the admin API there. Revocation also disables Slack bindings for that actor: a binding acts only while its actor holds at least one unexpired, unrevoked token. Audit revocations with `GET /v1/admin/tokens/revoked`.
- **Rotate** with `theoremgate --config <path> user-rotate --actor <actor> --token-file <new.token>` (pass `--keep-previous` for zero-downtime dual-token rollover before revoking the old hash, and optional `--expires-in-days N`). Without `--keep-previous` the replaced hashes are revoked in the database immediately, before `config.json` changes; if no database is found the result carries a `warning` and the old token stays valid on a running service until restart or admin-API revocation. Restart to load the new hash into memory.
- **Audit**: every task event records the actor and is linked into a SHA-256 hash chain (`event_chain`). `GET /v1/teams/{team}/tasks/{id}` shows the full history; notes show who said what; run `theoremgate --config <path> audit-verify` to verify event-chain integrity. Verification opens an existing database read-only (it never creates one), checks hash linkage, missing or orphaned chain rows, sequence gaps, tail truncation against `sqlite_sequence`, and that each task's current body matches the digest chained by its latest event. Notes, attempts, handovers, knowledge, catalog and revocation tables are not chained. An operator who rewrites every table consistently is only detected by comparing the reported `head_hash` with a copy anchored outside the host. Databases created before the chain existed get a one-time `audit_baseline`; events before `baseline_seq` are reported as `legacy_unchained_events` and are not proven intact.

Roles to keep separate at all times: whoever holds a `verifier` token must not also work tasks with it; whoever holds `admin` is a privileged operator.

## Verifier operations

The verifier is the trust anchor. Run it where untrusted repository code cannot reach production credentials:

1. A disposable CI agent or container checks out the submitted commit and installs the toolchain.
2. The reviewed profile lives outside the checkout and is changed only through normal code review.
3. The runner removes `THEOREMGATE_TOKEN` from its own environment and from child processes, marks itself non-dumpable on Linux, suppresses raw command output, applies timeouts and posts only structured counts. Run checks as a different OS user or container from the token holder for untrusted code (see [RUNNER-VERIFICATION.md](RUNNER-VERIFICATION.md)).
4. The runner confirms HEAD equals the submitted revision and the tree is clean before and after execution.

The runner applies best-effort process-tree containment (Windows Job Object or POSIX process group), but it is not an OS sandbox; isolation of untrusted repository code remains the CI system's job. See [RUNNER-VERIFICATION.md](RUNNER-VERIFICATION.md).

## Backups and recovery

- The database holds tasks, notes, events and the knowledge library with its history. Back it up with `theoremgate --config <path> backup --output <file>` (which uses SQLite's online backup API, runs `PRAGMA integrity_check`, replaces the target atomically, and refuses the live database or its `-wal`/`-shm`/`-journal` files as a target) or `deploy/backup.sh` for Docker Compose, or stop the service before copying. Copying the main file while WAL writes are active is not a consistent backup.
- Protect backups as you protect the live database: they contain task titles, notes and knowledge.
- Keep `config.json` and the token files in your secrets store separately. After a loss or compromise, restore the database, regenerate identities and distribute replacement tokens.

## Monitoring

- `GET /healthz` returns version; `GET /readyz` returns 503 if the database cannot be read. Compose uses `/readyz` as its health check.
- `GET /v1/metrics` (admin bearer token required; `Cache-Control: no-store`) exposes Prometheus-format operational gauges and counters (`theoremgate_ready`, `theoremgate_http_requests_total`, `theoremgate_http_errors_total`, `theoremgate_revoked_tokens_total`).
- Every HTTP response carries `X-Request-Id` (echoing safe caller IDs or generating a fresh hex correlation ID), `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`; API, MCP, and connector responses also carry `Cache-Control: no-store`.
- Structured request logs include method, path, status, duration and `request_id`, never tokens, query strings, or request bodies.
- Watch `GET /v1/teams/{team}/metrics` for a falling first-pass verification rate: it usually means briefs or repository guidance need work, not that the theoremgate is misbehaving.

## Upgrades

1. Read [CHANGELOG.md](../CHANGELOG.md).
2. Back up the database.
3. Deploy the new image or package. Schema changes are additive (`CREATE TABLE IF NOT EXISTS`); upgrades add `notes`, `revoked_tokens`, `event_chain`, `audit_baseline`, and new task fields with defaults automatically.
4. Restart. Check `/healthz` shows the new version and run one read call per transport.

Downgrading after a schema addition is not supported; restore from backup instead.

## Incident handling

| Situation | Action |
|---|---|
| A token may have leaked | Revoke immediately without restart via `POST /v1/admin/tokens/revoke` or `theoremgate user-revoke`, or rotate with `theoremgate user-rotate`. Review that identity's events and notes for the exposure window. |
| An AI worker misbehaves | Its identity is a worker: it cannot verify, review or release. Retag affected tasks `claude:human-only`, revoke the agent token if needed, and let a person review the submitted commits like any other. |
| A task is stuck `claimed` | Wait for the lease to expire (at most one hour) or have the holder submit. Another worker can then claim it. |
| Evidence looks wrong | Evidence is bound to a revision and a verifier identity. Check the runner host and profile; a compromised verifier host is a security incident, not a data fix. |
| Database corruption | Stop the service, restore the last consistent backup, restart, ask teams to re-check tasks changed since the backup. |

## What operations cannot do

- Grant release authority. There is no such setting.
- Change required checks for existing tasks. Recreate them.
- Let a worker or agent post evidence or approve. The role model has no override.
