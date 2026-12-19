# Getting started

This walkthrough runs the theoremgate locally, connects Claude Code, and completes one task end to end with synthetic data.

## Prerequisites

- Python 3.12 or newer.
- [uv](https://docs.astral.sh/uv/) for the locked install. Without it, create an isolated virtual environment and install the locked dependencies from `pyproject.toml` and `uv.lock`; never install into shared/system Python.
- Git on PATH (the verifier runner calls it).
- Claude Code, or any MCP client, for the worker side.

## 1. Install and bootstrap

The fastest path is one command: it bootstraps identities, prints where every token is and how developers connect, then serves.

```powershell
uv sync --locked --dev
uv run theoremgate quickstart --team alpha --team beta
```

Repeat `--team` once per real team to get a developer, verifier, reviewer, and Claude Tag agent identity per team plus one admin. Without `--team` you get the starter teams `alpha` and `beta` used in the rest of this walkthrough. The equivalent two-step form is:

```powershell
uv run theoremgate init --directory .state
uv run theoremgate serve
```

`init` writes `.state/config.json` and one `.token` file per identity. The config holds only SHA-256 hashes; the token files are the secrets. `init` refuses to overwrite an existing directory.

Starter identities:

| File | Role | Kind | Use it for |
|---|---|---|---|
| `admin.token` | admin | human | Publishing knowledge, emergencies. Teams alpha and beta. |
| `alpha-developer-1.token`, `alpha-developer-2.token` | worker | human | Two developers on team alpha. |
| `beta-developer-1.token` | worker | human | A developer on team beta. |
| `alpha-verifier.token`, `beta-verifier.token` | verifier | human | The independent runner. |
| `alpha-reviewer.token` | reviewer | human | Approving verified work. |
| `alpha-reader.token` | reader | human | Read-only dashboards. |
| `alpha-claude.token` | worker | **agent** | Claude Tag or an unattended Claude Code run. |

Open http://127.0.0.1:8000 and connect with `alpha-developer-1.token`.

## 2. Create a task in the dashboard

Expand **Create an engineering task**. Use repository `demo`, any 40-character lowercase hex string as the base commit, tags such as `regression, gen:other`, and pick an AI routing option. The task appears in the queue with tag pills. Open it: the **Working brief and Claude Tag handoff** section shows the rendered brief and the `@Claude` mention.

## 3. Connect Claude Code

The no-install path first. Put your token in the environment and register the remote endpoint once, user-wide:

```powershell
$env:THEOREMGATE_TOKEN = (Get-Content -Raw .state/alpha-developer-1.token).Trim()
claude mcp add --transport http --scope user theoremgate http://127.0.0.1:8000/mcp --header 'Authorization: Bearer ${THEOREMGATE_TOKEN}'
theoremgate doctor --url http://127.0.0.1:8000 --token-file .state/alpha-developer-1.token
```

*(Keep single quotes around `--header` in PowerShell so `${THEOREMGATE_TOKEN}` is stored literally for Claude Code to expand from your environment at runtime, rather than embedding the raw token in your config.)*

`theoremgate connect --url http://127.0.0.1:8000 --team alpha` prints the same for Codex, VS Code, Junie and JetBrains AI Assistant. That is enough to use every theoremgate tool from Claude Code. To also check the delivery skill and `CLAUDE.md` guidance into a repository, onboard it:

Onboard a repository (use any Git repository you can commit to; a scratch one is fine):

```powershell
$env:PATH = "$PWD\.venv\Scripts;$env:PATH"
$env:THEOREMGATE_URL = 'http://127.0.0.1:8000'
$env:THEOREMGATE_TOKEN = (Get-Content -Raw .state/alpha-developer-1.token).Trim()
theoremgate onboard --directory C:/path/to/repo --url $env:THEOREMGATE_URL --team alpha --repository demo --dry-run
theoremgate onboard --directory C:/path/to/repo --url $env:THEOREMGATE_URL --team alpha --repository demo
```

This writes these core reviewable files plus the packaged skill files into the repository:

- `.mcp.json` with a `theoremgate` server entry (stdio by default; add `--transport http` for a remote entry that needs no local Python).
- A marked block in `CLAUDE.md`, and in `AGENTS.md` if the repository has one.
- `.claude/skills/theoremgate-delivery/SKILL.md`, a project skill that teaches the delivery loop.
- `.theoremgate/project.json`, a portable descriptor.

Start Claude Code in that repository and approve the project MCP server when prompted. Then ask:

> Use the TheoremGate: call theoremgate_next for team alpha, read the brief, claim the task, add a regression test that fails for the intended defect, make the smallest fix, run the required checks, commit, post a handoff note and submit that exact revision.

Watch the dashboard: the task moves to `claimed`, notes appear as Claude posts them, and it ends in `awaiting_verification` with the commit SHA.

## 4. Verify independently

The verifier needs a clean checkout of the submitted commit and a reviewed profile. For the demo repository:

```json
{
  "repository": "demo",
  "root": "C:/path/to/clean/checkout",
  "checks": [
    {"id": "pytest", "kind": "pytest", "argv": ["python", "-m", "pytest"], "timeout_seconds": 120}
  ]
}
```

```powershell
$env:THEOREMGATE_TOKEN = (Get-Content -Raw .state/alpha-verifier.token).Trim()
uv run theoremgate-verify --profile C:/path/to/profile.json --team alpha --task TASK_ID
```

The runner checks that HEAD equals the submitted commit and the tree is clean, runs the checks, checks cleanliness again, and posts evidence. With real passing tests the task becomes `ready_for_review`; with failures, zero tests, skips or a dirty tree it becomes `blocked`.

## 5. Review

Connect to the dashboard with `alpha-reviewer.token`, open the task and use **Approve** or **Request changes**. Approval records your decision and the reviewed revision. The task's `release_authorized` field stays `false`; release follows the repository's normal branch policy.

## 6. Try the agent path

Connect with `alpha-claude.token` (kind `agent`) through the remote endpoint:

```powershell
$token = (Get-Content -Raw .state/alpha-claude.token).Trim()
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/mcp -Headers @{Authorization="Bearer $token"} -ContentType application/json -Body '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"theoremgate_next","arguments":{"team":"alpha"}}}'
```

Only tasks tagged `claude:ready` are returned. Tag a task `claude:human-only` and try to claim it with the agent token: the theoremgate answers `agent_claim_forbidden`.

## Where next

- [Configuration](CONFIGURATION.md) to register real repositories and identities.
- [Operations](OPERATIONS.md) to run it for a team behind HTTPS.
- [Claude Tag](CLAUDE-TAG.md) to let `@Claude` in Slack pick up tasks.
