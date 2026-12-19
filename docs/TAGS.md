# Task priority and tags

Tags are short identifiers with an optional namespace separator, such as `regression`, `gen:current`, or `claude:ready`. They are trimmed and deduplicated on write, kept in first-seen order, and limited to sixteen per task. Repository policies can supply `default_tags` before the creator's tags.

## Priority

`priority` is `P0`, `P1`, or `P2` (default `P2`). It is a real field on every task, not a convention tag, because it changes queue order: `theoremgate_next` and the dashboard sort P0 before P1 before P2, oldest first within each band. Set it at creation or later with `POST /tasks/{id}/details`. There is deliberately no numeric scale or additional built-in priority band.

## Reserved namespace: `claude:`

These tags route work between people and AI workers. Unknown `claude:` values are rejected with `invalid_claude_tag`.

| Tag | Meaning | Enforcement |
|---|---|---|
| `claude:ready` | An AI worker may claim and deliver this task autonomously. | `theoremgate_next` shows it to agent identities. |
| `claude:assist` | A person drives the task; an AI worker may claim it to help when asked. | Agents may claim it when named, but `theoremgate_next` does not offer it. |
| `claude:human-only` | AI workers must not claim this task. | Agent identities receive `agent_claim_forbidden`; people are unaffected. |
| `claude:review` | An AI review of the submitted revision is requested. | Informational; the brief and dashboard surface it. |

Enforcement depends on identity **kind** from server configuration (`kind: agent`). A person using an AI client locally keeps their human identity and powers; the tag protects the unattended agent path, not a developer's own tooling.

## Optional conventions

These namespaces are conventions, not additional permission checks. Operators can omit them or define their own non-reserved namespaces.

| Namespace | Example values | Purpose |
|---|---|---|
| `gen:` | `legacy`, `current`, `platform`, `other` | Mirror `repository.generation` and help workers select relevant conventions. |
| `risk:` | `sql`, `sensitive`, `auth`, `integration` | Mark changes that may need additional human review. This tag alone does not enforce review. |
| `size:` | `s`, `m`, `l` | Record an optional effort band. Keep autonomous work small while confidence is built. |
| `src:` | `ado-<id>`, `case-<id>`, `slack` | Record an origin identifier that is not yet a structured URL. Prefer the task's `links` field for real URLs. |

## Filtering

- Dashboard: filter by tag, state, priority, or archived status.
- HTTP: `GET /v1/teams/{team}/tasks?tag=claude:ready&state=open&priority=P0`.
- MCP: `theoremgate_list` with `tag`, `state`, `priority`, `include_archived`, `cursor`, and `limit`.
- Slack: `/theoremgate list claude:ready`.
- Metrics: `GET /v1/teams/{team}/metrics` counts each `claude:` tag, priority band, and agent-claimed tasks.
