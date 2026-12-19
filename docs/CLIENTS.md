# Connecting AI clients

The theoremgate speaks MCP over two transports, so any MCP-capable tool can work theoremgate tasks with the developer's own identity. This page shows the configuration for each client the organisation uses and how `theoremgate onboard --client` writes it.

Two rules apply to every client:

1. **No token in the repository.** Configuration files reference the token through an environment variable, an interactive prompt, or a private token file outside the checkout. Never paste a token into a file that is committed.
2. **One identity per person.** Each developer uses their own token; each AI connector (Claude Tag, CI bot) has an `agent` identity.

## Summary

| Client | File written by onboarding | Transport | Where the token comes from |
|---|---|---|---|
| Claude Code | `.mcp.json` | stdio (default) or http | `THEOREMGATE_TOKEN` in the developer's environment (`${THEOREMGATE_TOKEN}` for http) |
| Claude Tag (Slack) | none; admin-configured connector | http | Connector header set by the admin |
| VS Code / GitHub Copilot | `.vscode/mcp.json` | stdio or http | Prompted once and stored by VS Code (`${input:theoremgate-token}`) |
| Codex CLI, IDE extension, desktop | `.codex/config.toml` | stdio or http | Private token file (stdio) or `THEOREMGATE_TOKEN` (http, `bearer_token_env_var`) |
| Junie | `.junie/mcp/mcp.json` | stdio | Private token file `~/.theoremgate/<team>.token` |
| JetBrains AI Assistant | `.theoremgate/jetbrains-ai-assistant.json` (paste into Settings) | stdio | Private token file `~/.theoremgate/<team>.token` |

```powershell
theoremgate onboard --directory C:/repo --url https://theoremgate.example --team alpha --repository theoremgate-architecture --client vscode --client codex --client junie --client jetbrains
```

Claude Code's `.mcp.json` is always written. Add `--transport http` to prefer the remote endpoint where the client supports headers.

## The private token file

Clients that only accept `command` and `args` cannot inject secrets. For them the stdio adapter reads the token from a file:

```powershell
New-Item -ItemType Directory -Force ~/.theoremgate | Out-Null
Copy-Item .state/alpha-developer-1.token ~/.theoremgate/alpha.token
```

The adapter refuses symlinked token files and trims whitespace. The path `~/.theoremgate/<team>.token` is a convention; any private path works as long as the configuration points at it.

The adapter accepts these arguments, all optional when the matching environment variable is set:

```text
theoremgate-mcp --url https://theoremgate.example --token-file ~/.theoremgate/alpha.token --team alpha
```

`--team` pins the default team. Without it, tool calls that omit `team` use the identity's only team; identities in several teams must pass `team` explicitly and get `TEAM_REQUIRED` otherwise.

## Claude Code

```json
{"mcpServers": {"theoremgate": {"type": "stdio", "command": "theoremgate-mcp", "args": [], "env": {"THEOREMGATE_URL": "https://theoremgate.example"}}}}
```

or, with `--transport http`:

```json
{"mcpServers": {"theoremgate": {"type": "http", "url": "https://theoremgate.example/mcp", "headers": {"Authorization": "Bearer ${THEOREMGATE_TOKEN}"}}}}
```

Onboarding also writes the delivery skill and a guidance block in `CLAUDE.md`. See [GETTING-STARTED.md](GETTING-STARTED.md).

## Claude Tag

Configured by an organisation admin, not per repository. See [CLAUDE-TAG.md](CLAUDE-TAG.md).

## VS Code and GitHub Copilot

`.vscode/mcp.json` uses a `servers` object and an `inputs` list. VS Code prompts for the token the first time and stores it securely.

```json
{
  "inputs": [
    {"id": "theoremgate-token", "type": "promptString", "description": "Your personal TheoremGate token", "password": true}
  ],
  "servers": {
    "theoremgate": {
      "type": "http",
      "url": "https://theoremgate.example/mcp",
      "headers": {"Authorization": "Bearer ${input:theoremgate-token}"}
    }
  }
}
```

The stdio variant sets `env.THEOREMGATE_URL` and `env.THEOREMGATE_TOKEN` to the same input reference.

## Codex

Codex reads `~/.codex/config.toml` globally and `.codex/config.toml` in trusted projects. Onboarding appends a table; existing settings are untouched.

```toml
# theoremgate-onboarding
[mcp_servers.theoremgate]
url = "https://theoremgate.example/mcp"
bearer_token_env_var = "THEOREMGATE_TOKEN"
```

Stdio variant:

```toml
[mcp_servers.theoremgate]
command = "theoremgate-mcp"
args = ["--url", "https://theoremgate.example", "--token-file", "~/.theoremgate/alpha.token"]
```

## Junie

Junie reads `.junie/mcp/mcp.json` in the project and `~/.junie/mcp/mcp.json` for the user. Both use `mcpServers`.

```json
{"mcpServers": {"theoremgate": {"command": "theoremgate-mcp", "args": ["--url", "https://theoremgate.example", "--token-file", "~/.theoremgate/alpha.token"]}}}
```

## JetBrains AI Assistant

AI Assistant has no documented project-level file; servers are added under **Settings | Tools | AI Assistant | Model Context Protocol (MCP)** as JSON. Its documentation lists only `command` and `args` for stdio servers and a bare `url` for HTTP servers, with no header support, so use the stdio adapter with a token file. Onboarding writes a paste-ready snippet to `.theoremgate/jetbrains-ai-assistant.json`:

```json
{"mcpServers": {"theoremgate": {"command": "theoremgate-mcp", "args": ["--url", "https://theoremgate.example", "--token-file", "~/.theoremgate/alpha.token"]}}}
```

AI Assistant can also import a Claude Desktop-style configuration, and the IDE's own MCP server can auto-configure Claude Code, Codex, Junie and Copilot CLI. Those features concern the IDE's tools, not the theoremgate, but they mean a developer who already uses the IDE server has the same clients wired for both.

## Any other MCP client

Stdio: run `theoremgate-mcp` with `THEOREMGATE_URL` and `THEOREMGATE_TOKEN` in the environment or the arguments above. HTTP: `POST https://theoremgate.example/mcp` with `Authorization: Bearer <token>`. The tool catalogue is identical; see [MCP-TOOLS.md](MCP-TOOLS.md).

## Design notes borrowed from JetBrains

JetBrains' MCP documentation and their (now archived, Apache-2.0) `mcp-jetbrains` proxy and `mcp-server-plugin` repositories shaped three decisions here. No code was copied; the projects are Kotlin and TypeScript and their functionality is IDE-specific.

- **Argument-only configuration.** Their client accepts only `command` and `args`, and their proxy resolved everything else (port, host, logging) from arguments or environment with a sensible default. The adapter now does the same with `--url`, `--token-file` and `--team`.
- **Fewer ambiguous calls.** Their best practice "provide `projectPath` when known" is the same problem as our `team`. Making `team` optional for single-team identities removes a parameter from every call without losing safety, because the server still checks membership.
- **Client auto-configuration.** Their IDE writes MCP configuration into Claude Code, Codex, Junie and Copilot at global or project level. `onboard --client` does the same for the theoremgate, additively and without secrets.

Router-only tool exposure and per-identity-kind tool filtering are not implemented.
# Automatic Docker client setup

The easy Docker deployment generates `/data/client-setup.zip` for Claude Code, Codex, Visual Studio Copilot and VS Code Copilot. See [Docker startup](../deploy/START-HERE.md) for extraction, personal credentials and the public URL setting. This archive contains starter guidance, not installed IDE configuration or proof that an IDE connected.

`--client visualstudio` writes `.vs/mcp.json` beside the solution using a Docker stdio bridge. The developer needs the loaded theoremgate image and `THEOREMGATE_TOKEN` in Visual Studio's process environment. It deliberately differs from VS Code's prompted HTTP configuration. The generated bridge has been tested through the MCP SDK; live Visual Studio UI discovery and tool enablement still need a developer pilot.
