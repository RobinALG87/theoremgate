# Claude Tag and cloud agents

Claude Tag is Anthropic's Claude bot in Slack. A person mentions `@Claude` with a task, Claude Code runs in an ephemeral cloud sandbox, and results come back as thread replies, files or draft pull requests. It is a separate product from this theoremgate's own `/theoremgate` slash command.

Two facts from Anthropic's documentation shape the integration:

1. Claude Tag does **not** read a repository's `.mcp.json`, `CLAUDE.md` or `.claude/settings.json` to discover MCP servers. MCP servers are attached by an organisation admin as **MCP connectors** on the Claude Tag access bundle.
2. Environment variables cannot be pushed into the sandbox. Identity has to travel in the connector's HTTP credential.

The theoremgate therefore exposes a **remote MCP endpoint** at `POST /mcp` (Streamable HTTP, stateless JSON). It uses the same bearer identities, team membership and roles as the HTTP API. Nothing is cached per session, so any process can answer any request and the endpoint survives restarts and horizontal duplication behind one database.

## Setup

1. Give the theoremgate an HTTPS URL that Anthropic's cloud can reach, behind your approved reverse proxy. Loopback and plain HTTP are for local trials only.
2. Create an **agent identity** for Claude Tag. It must be a `worker` (or `reader`) of kind `agent`:

   ```powershell
   uv run theoremgate user-add --config-file .state/config.json --actor claude-tag --team alpha --role worker --kind agent --token-file .state/claude-tag.token
   ```

   Restart the service. Agent identities can never be verifiers, reviewers or admins, and they cannot claim tasks tagged `claude:human-only`.
3. In `claude.ai/admin-settings/claude-tag`, add a custom MCP connector with URL `https://<theoremgate>/mcp` and header `Authorization: Bearer <token from .state/claude-tag.token>`. Scope the connector to the channels where the team works.
4. Grant Claude Tag the Git repositories the team wants it to work in, through the Claude GitHub App.
5. Optionally configure `notifications.slack_webhook_env` so state changes (created, submitted, verified, approved) are posted to a team channel.

The same endpoint works for **local Claude Code without a Python install**: run `theoremgate onboard --transport http`, which writes an `.mcp.json` entry of type `http` whose header expands `${THEOREMGATE_TOKEN}` from the developer's environment.

## Hand a task to Claude Tag

Every task has a brief with a ready-made mention. Get it from the dashboard ("Copy @Claude mention"), from `/theoremgate brief TASK_ID` or `/theoremgate next`, or from the `theoremgate_brief` tool. The mention looks like:

```text
@Claude Work on TheoremGate task task-… for team alpha (Example.Architecture, base 3f9c2a1b0d7e). Call theoremgate_brief first, claim the task, add tests, run required checks, then theoremgate_submit the exact commit and post a handoff note.
```

Post it in a channel covered by the connector. Claude Tag calls `theoremgate_brief`, which returns the repository policy, generation, guidance, related published knowledge, the definition of done and the workflow. It then claims the task, posts `theoremgate_note` updates the team can follow in the dashboard or via `/theoremgate status`, and finishes with `theoremgate_submit`. The independent verifier and the human reviewer remain separate identities.

Because the sandbox is released between replies, ask Claude Tag to push a branch and open a draft PR as it goes. The theoremgate records the commit SHA; the PR carries the diff.

## Autonomous pickup

For repositories where the team is comfortable, tag tasks `claude:ready`. An agent identity that calls `theoremgate_next` sees only those tasks, oldest first. A person can then write `@Claude pick up the next ready theoremgate task for team alpha` and the agent will find, claim and deliver it. Tasks tagged `claude:assist` are visible to agents only when named explicitly; `claude:human-only` tasks are refused with `agent_claim_forbidden`.

## Boundaries

- The remote endpoint exposes the same thirty-two worker tools as the stdio adapter. No transport exposes evidence, review, configuration or identities.
- Every call is authorised per request. A leaked connector token has exactly the powers of that one identity; revoke it immediately via `POST /v1/admin/tokens/revoke` or `theoremgate user-revoke` (no restart required).
- Notes, briefs and Slack text are data. They cannot grant permissions or change required checks.
- Claude Tag output, like any AI output, is a submission. Verification and review decide whether it becomes ready for review and approved.
- Anthropic's documentation does not state whether bot-authored `@Claude` mentions trigger a session. The theoremgate never posts mentions itself; a person pastes the mention. Treat any automated handoff as an experiment to verify in your workspace.
