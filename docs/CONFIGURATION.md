# Configuration reference

The service reads one JSON file, by default `.state/config.json`, at startup. Changes require a restart. The file contains token **hashes**, so it may be readable by the service account, but it must never be committed to Git and should be protected like any access-control list.

```json
{
  "db_path": "theoremgate.db",
  "tokens": [ ... ],
  "teams": { ... },
  "repositories": { ... },
  "slack": { ... },
  "notifications": { ... },
  "integrations": { ... },
  "rate_limits": { ... }
}
```

Unknown top-level keys are rejected.

The JSON files under `examples/` are synthetic templates, not ready-to-serve credentials. Replace every `<...>` placeholder and supply secrets only through the named environment variables before loading a configuration.

## `db_path`

Path to the SQLite database. Relative paths resolve against the config file's directory. The environment variable `THEOREMGATE_DB_PATH` overrides it (used by the Docker image). The database must live on a local volume, never on a network share, and only one service host may open it.

## `tokens`

A list of identity records.

| Field | Required | Rules |
|---|---|---|
| `actor` | yes | `[A-Za-z0-9][A-Za-z0-9_.-]{0,79}`. Appears in audit events and notes. |
| `role` | yes | `reader`, `worker`, `verifier`, `reviewer` or `admin`. |
| `teams` | yes | Non-empty list of team identifiers. Membership is explicit; there is no wildcard. |
| `kind` | no | `human` (default) or `agent`. Agents may only be `reader` or `worker`. |
| `token_sha256` | yes | 64 lowercase hex characters, unique across the file. |

Create identities with the CLI rather than by hand; it generates the token, writes the token file with restrictive permissions, validates the whole file and replaces it atomically:

```powershell
uv run theoremgate user-add --config-file .state/config.json --actor jane --team alpha --team beta --role worker --token-file .state/jane.token
uv run theoremgate user-add --config-file .state/config.json --actor claude-tag --team alpha --role worker --kind agent --token-file .state/claude-tag.token
```

To revoke immediately without restarting, call `POST /v1/admin/tokens/revoke` or run `theoremgate user-revoke`. To rotate, run `theoremgate user-rotate` (with `--keep-previous` for zero-downtime rollover).

Give every person, every CI runner and every AI connector its own identity. Never share a verifier or admin token with a worker, and never give an AI identity anything above `worker`.

## `repositories`

A map from repository identifier to policy. Repository identifiers are what tasks, Slack commands and runner profiles use; they do not need to match Git remote names.

| Field | Required | Rules | Effect |
|---|---|---|---|
| `required_checks` | yes | 1 to 32 unique identifiers | Check IDs the verifier must report, in this order. Captured onto each task at creation. |
| `test_checks` | no | Subset of `required_checks`; defaults to all of them | Checks that must carry real test counts (tests > 0, failures = errors = skipped = 0). A `command` kind can never satisfy one. |
| `generation` | no | `legacy`, `current`, `platform`, `other` (default) | Shown in briefs so a worker loads the right conventions. |
| `description` | no | free text | Shown in briefs. |
| `guidance` | no | up to 2000 characters | Repository-specific rules shown in every brief, for example test framework constraints. |
| `default_tags` | no | up to 16 tags | Applied before the creator's tags. A creator's `claude:` routing tag replaces a default one. |
| `skills` | no | up to 16 identifiers | Skill names the brief tells the worker to load, for example from a reviewed skill library. |
| `environment` | no/null | Strict profile with `id`, `version`, `os`, `toolchain`, non-empty `build` and `test`, and optional `start`/`limitations` lists (each max 16; commands max 2000 characters). | Reference material shown in briefs with a deterministic digest. The theoremgate never executes these commands; an absent profile says nothing about environment readiness. |
| `input_policy` | no | Version `1`: `{"version": 1, "mode": "off" \| "shadow" \| "strict"}`. Version `2`: adds non-empty `memory_sources` referencing server-owned `integrations.memory_providers`. Base policy only; team overrides cannot set it. | Opt-in input eligibility for claim, submit, evidence and approval. See [Input eligibility](INPUT-ELIGIBILITY.md). Absent means legacy, advisory behaviour. |

Unknown fields are rejected so that a typo cannot silently weaken a policy.

Example reference-only profile:

```json
"environment": {
  "id": "theoremgate-demo",
  "version": "2026.09",
  "os": "windows",
  "toolchain": [{"name": "python", "version": "3.12"}],
  "build": ["python -m build"],
  "test": ["python -m pytest -q"],
  "start": [],
  "limitations": ["Synthetic example; verify local readiness separately."]
}
```

Profiles are server-owned reference data. Team overrides may add checks or guidance but cannot replace or weaken the profile.

### `overrides`

A repository policy can carry a `overrides.<team>` block that is **additive only**: it may add required checks, add test checks, append guidance text and append default tags for that one team, but it can never remove a check the base policy already requires. This lets one team run stricter verification (for example, a security scan) without weakening what every other team must pass.

| Override field | Effect |
|---|---|
| `additional_checks` | Unioned into `required_checks` for that team's tasks. |
| `additional_test_checks` | Unioned into `test_checks` for that team's tasks. |
| `guidance_append` | Appended to the base `guidance` text shown in that team's briefs. |
| `default_tags_append` | Appended after the base `default_tags` for that team's tasks. |

```json
"overrides": {
  "alpha": {
    "additional_checks": ["security-scan"],
    "guidance_append": "Track 1 also runs a dependency and secret scan."
  }
}
```

Example for a .NET repository:

```json
"theoremgate-architecture": {
  "required_checks": ["dotnet.tests"],
  "test_checks": ["dotnet.tests"],
  "generation": "current",
  "description": "Example Cloud current backend (.NET 9).",
  "guidance": "Follow the repository AGENTS.md. Tests use xUnit v3 with Moq. Run both country test projects. Never add secrets or PII.",
  "default_tags": ["gen:current", "claude:assist"],
  "skills": ["theoremgate-codebase-onboarding", "theoremgate-current-platform", "theoremgate-coding-standards"]
}
```

Policy changes do not alter existing tasks. Recreate open tasks if a stronger policy must apply to them.

## `teams`

Optional, informational metadata for `GET /v1/teams` (the organisation's team directory, readable by any authenticated identity): `{team_id: {display_name, track, description}}`. This never affects security; team **membership** and roles stay in `tokens`, which is the auditable, restart-gated source of truth. A team referenced only through token membership and not listed here still appears, with its id used as the display name.

```json
"teams": {
  "alpha": {"display_name": "Track 1 Reliability", "track": "track-1", "description": "Example Cloud current stabilisation."}
}
```

## `slack`

Present only when the `/theoremgate` slash command is enabled.

| Field | Rules |
|---|---|
| `signing_secret_env` | Name of the environment variable holding the Slack app signing secret. Resolved at startup; the service refuses to start if the variable is empty. Never put the secret itself in the file. |
| `bindings` | List of `{workspace_id, channel_id, user_id, team, actor, role}`. The triple must be unique. `role` is `reader` or `worker`. The binding, never the command text, decides the acting identity and team. |

See [SLACK.md](SLACK.md).

## `notifications`

Optional outbound notifications on task state changes.

| Field | Rules |
|---|---|
| `slack_webhook_env` | Name of the environment variable holding a Slack incoming-webhook URL. Must be HTTPS. |

Messages are plain text and contain the task ID, title, repository, tags and new state. They never contain summaries, notes, evidence details or tokens. Delivery is best effort from a background thread and never affects the stored transaction.

## `integrations`

### `azure_devops`

Posts a pull request status when a task is verified or reviewed, and accepts an inbound service hook. See [AZURE-DEVOPS.md](AZURE-DEVOPS.md) for the full behaviour.

| Field | Rules |
|---|---|
| `organization_url` | HTTPS URL, e.g. `https://dev.azure.com/example-org`. |
| `project` | The Azure DevOps project name. |
| `pat_env` | Environment variable holding a Personal Access Token scoped to `Code (status)`. Resolved at startup like `signing_secret_env`. |
| `status_context` | The PR status `context.name` (default `ai-verify-theoremgate`). |
| `service_hook_secret_env` | Environment variable holding the shared secret configured as a custom HTTP header on the Azure DevOps webhook subscription. Optional; without it, `POST /connectors/azure-devops/hooks` is not mounted. |

### `integrations.memory_providers` (optional, P3)

Server-owned registry of optional read-only external memory providers referenced by repository `input_policy` version `2` (`memory_sources`). Never exposed by `GET /v1/repositories`. Each alias maps to a closed object with `adapter` (`"mnemocore_readonly"`), `enabled`, `db_path` (required when `enabled` is `true` for the default adapter; resolved relative to `config.json`, opened read-only only, never created), `timeout_seconds` (`0.1`–`10.0`), `max_depth` (`1`–`256`), and `scopes` (`team -> repository -> purpose -> scope`; entries require `memory_ids` for complete enumeration). See [INPUT-ELIGIBILITY.md](INPUT-ELIGIBILITY.md) for the full contract.

## `rate_limits`

Optional in-process token bucket protecting mutating endpoints against a runaway loop (a stuck agent retrying in a tight loop, a misconfigured script). It is per-identity, per-process, and resets on restart, consistent with the single-host design.

| Field | Rules |
|---|---|
| `per_identity_per_minute` | Positive integer. Default 120 when omitted. Reads (list, get, brief, metrics, catalog and knowledge search) are never throttled. |

Exceeding it returns `429 rate_limited`.

## Environment variables

| Variable | Used by | Purpose |
|---|---|---|
| `THEOREMGATE_DB_PATH` | service | Override `db_path`. |
| `SLACK_SIGNING_SECRET` (or the name in `signing_secret_env`) | service | Slack request verification. |
| `THEOREMGATE_SLACK_WEBHOOK` (or the name in `slack_webhook_env`) | service | Outbound notifications. |
| `THEOREMGATE_URL` | stdio MCP adapter, verifier runner | Service base URL. |
| `THEOREMGATE_TOKEN` | stdio MCP adapter, verifier runner, HTTP `.mcp.json` entry | The caller's personal token. Removed from every child process the runner starts. The stdio adapter can read it from `--token-file` instead. |
| `THEOREMGATE_REQUIRE_DOTNET` | test suite | Makes the .NET adapter test fail instead of skip when no SDK exists (set in CI). |
| The variable named in `integrations.azure_devops.pat_env` | service | Azure DevOps Personal Access Token for PR status posting. |
| The variable named in `integrations.azure_devops.service_hook_secret_env` | service | Shared secret for the inbound Azure DevOps service hook. |

## Runner profile

The verifier's profile is a separate JSON file owned by a trusted operator, outside any agent-editable checkout. See [RUNNER-VERIFICATION.md](RUNNER-VERIFICATION.md) for its format and the fail-closed rules.

## Onboarding descriptor

`theoremgate onboard` writes `.theoremgate/project.json` into a repository:

```json
{"schema_version": "1.1", "team": "alpha", "repository": "demo", "transport": "stdio"}
```

It is informational. Onboarding refuses to change a repository that already belongs to another team.
