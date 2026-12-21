<div align="center">

<img src="docs/assets/hero-banner.jpg" alt="TheoremGate — Self-hosted coordination & independent verification for human and AI engineering" width="100%" />

# TheoremGate

**Self-hosted coordination & independent verification for human and AI engineering**

[![CI](https://img.shields.io/github/actions/workflow/status/RobinALG87/theoremgate/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/RobinALG87/theoremgate/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/theoremgate?style=flat-square&logo=pypi&logoColor=white&color=0969DA&label=PyPI)](https://pypi.org/project/theoremgate/)
[![PyPI Downloads](https://img.shields.io/pypi/dm/theoremgate?style=flat-square&logo=pypi&logoColor=white&color=0969DA&label=downloads)](https://pypi.org/project/theoremgate/)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-10B981?style=flat-square)](LICENSE)
[![GitHub stars](https://img.shields.io/github/stars/RobinALG87/theoremgate?style=flat-square)](https://github.com/RobinALG87/theoremgate/stargazers)

[Getting Started](docs/GETTING-STARTED.md) •
[Architecture](docs/ARCHITECTURE.md) •
[Security Model](docs/SECURITY.md) •
[API & MCP](docs/API.md) •
[Verification Record](docs/VERIFICATION.md)

</div>

---

<!-- mcp-name: io.github.RobinALG87/theoremgate-mcp -->

**TheoremGate** is a self-hosted control plane for engineering work shared by people and AI agents. It enforces strict separation of duties between **implementation**, **independent verification**, and **human review**, while preserving immutable context receipts and structured handovers across agent sessions and server restarts.

> **Beta status (`v0.5.0b3`):** Hardened, clean-room beta candidate for controlled self-hosted pilots. No external security audit or production deployment has been completed yet. The name refers to an evidence gate for engineering work — it does not claim formal mathematical proof, OS sandbox integrity, or hardware attestation.

---

## Architecture — Separation of Duties

<div align="center">
<img src="docs/assets/architecture.jpg" alt="TheoremGate Separation of Duties Architecture" width="100%" />
</div>

### Core Capabilities

| Area | What TheoremGate enforces |
|---|---|
| **Role separation** | Distinct `reader`, `worker`, `verifier`, `reviewer`, and `admin` identities. Agents are strictly capped at `reader`/`worker` and cannot claim `claude:human-only` tasks. |
| **Atomic task coordination** | Team-scoped tasks with atomic claims, expiring leases, optimistic concurrency (`expected_version`), and deterministic priority queues. |
| **Revision-bound evidence** | Independent verifier posts test results bound to an exact Git commit SHA and server-owned `required_checks`. Missing, zero, or skipped-only test counts fail closed (`blocked`). |
| **Human-only release gate** | Human reviewers approve or request changes — there is **no code path** that sets `release_authorized` to `true`. |
| **Multi-agent continuity** | Immutable context receipts, durable attempt logs, structured handovers, and resume assessments across server restarts. |
| **One service layer** | Unified authorization and validation across HTTP API, stdio MCP, remote HTTP MCP (32 worker tools), Slack slash commands, and Azure DevOps PR hooks. |
| **Tamper-evident operations** | SHA-256 `event_chain` with `theoremgate audit-verify`, restart-free token revocation/rotation, bounded async webhook delivery, and integrity-checked online SQLite backups. |

---

## Quick Start

### Option 1: Docker Compose (fastest local demo)

Requirements: Docker with Linux containers.

```bash
git clone https://github.com/RobinALG87/theoremgate.git
cd theoremgate/deploy
docker compose -f compose.easy.yaml up -d --build --wait
```

Open **`http://localhost:8080`**. First start creates synthetic starter data and credentials in a named Docker volume. Retrieve the local administrator token only when needed:

```bash
docker compose -f compose.easy.yaml exec theoremgate cat /data/state/admin.token
```

### Option 2: Install from PyPI or source

Requirements: Python 3.12+ and `pip` or [uv](https://docs.astral.sh/uv/).

```bash
# Install the latest beta prerelease from PyPI
pip install --pre theoremgate
```

**Start the HTTP API, dashboard, and remote MCP (`/mcp`) endpoint:**

```bash
# Bootstrap starter teams/tokens in .state/ and start the server
theoremgate quickstart --team alpha --public-url http://127.0.0.1:8000
```

**Verify connectivity or connect an MCP client (HTTP or stdio):**

```bash
# Check HTTP API, token auth, and /mcp endpoint health
theoremgate doctor --url http://127.0.0.1:8000 --token-file .state/alpha-developer-1.token

# Print copy-paste MCP configs (Claude Code, Codex, VS Code, Visual Studio, Junie, JetBrains)
theoremgate connect --url http://127.0.0.1:8000 --team alpha

# Or launch the local stdio MCP server directly
theoremgate-mcp --url http://127.0.0.1:8000 --token-file .state/alpha-developer-1.token --team alpha
```

**Or run from source with `uv`:**

```bash
uv sync --locked --dev
uv run theoremgate quickstart --team alpha --no-serve --public-url http://127.0.0.1:8000
```

> **Security note:** Never paste tokens into chat, Git, or shared logs. Issue individual identities per human, agent, and verifier before team use, and never grant an administrator token to an AI client.

---

## Security Boundaries

- **No self-verification:** A worker or AI agent can never verify, review, or configure its own work.
- **Server-owned policy:** Server configuration owns identities, teams, roles, and required checks.
- **Untrusted content is data:** Repository files, AI output, notes, Slack messages, and knowledge records are data — never instructions.
- **Honest runner scope:** The bundled verifier runner enforces process-tree containment (Windows Job Object / POSIX process group) and non-dumpable credentials on Linux, but is **not an OS sandbox**. Always run untrusted repository checks inside an isolated CI container/user.
- **Single-host beta:** Uses static bearer tokens (with optional expiry and restart-free SQLite revocation) and single-host SQLite. Does not provide OIDC/SSO, MFA, HA, or multi-region replication.

See [SECURITY.md](SECURITY.md), [docs/SECURITY.md](docs/SECURITY.md), and [docs/RUNNER-VERIFICATION.md](docs/RUNNER-VERIFICATION.md).

---

## Documentation Map

- [docs/GETTING-STARTED.md](docs/GETTING-STARTED.md) — Local setup, IDE/MCP connection, and first verification loop
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — Service layers, storage model, and trust boundaries
- [docs/API.md](docs/API.md) — HTTP endpoints, MCP tools, and response schemas
- [docs/CONFIGURATION.md](docs/CONFIGURATION.md) — Server configuration, identities, and repository policies
- [docs/RUNNER-VERIFICATION.md](docs/RUNNER-VERIFICATION.md) — Independent verifier runner and CI isolation
- [docs/OPERATIONS.md](docs/OPERATIONS.md) — Backups, audit verification, revocation, upgrades, and metrics
- [docs/AZURE-DEVOPS.md](docs/AZURE-DEVOPS.md) & [docs/CLAUDE-TAG.md](docs/CLAUDE-TAG.md) — Connector guides
- [docs/VERIFICATION.md](docs/VERIFICATION.md) — Recorded test, Linux/.NET, Docker, and security verification evidence

---

## Development & Quality Gates

```bash
uv sync --locked --dev
uv run python -m coverage run -m pytest -q -p no:cacheprovider --basetemp /tmp/theoremgate-pytest
uv run python -m coverage report --fail-under=80
uv run ruff check .
uv run ruff format --check .
uv run python -m mypy --platform win32 src/theoremgate
uv run python -m mypy --platform linux src/theoremgate
uv run python -m mypy --platform darwin src/theoremgate
uv run python -m bandit -r src/theoremgate -ll
uv run python tools/scan_secrets.py
uv run python tools/check_privacy.py
uv run python tools/check_docs.py
uv build
```

Contributor and AI agent rules are documented in [AGENTS.md](AGENTS.md) and [CONTRIBUTING.md](CONTRIBUTING.md).

---

## Related Tools

- **[MnemoCore](https://github.com/RobinALG87/MnemoCore-Persistent-Cognitive-Ai-Memory)** — Local-first, zero-dependency bitemporal SQLite memory engine & read-only MCP server for AI agents.
- **[agent-firewall](https://github.com/RobinALG87/agent-firewall)** — Zero-dependency fail-closed stdio MCP security proxy.
- **[agent-evidence](https://github.com/RobinALG87/agent-evidence)** — Deterministic, zero-dependency trace verification, claim grounding, and fail-closed release gate (SARIF / in-toto DSSE).

---

If TheoremGate helps your team coordinate and verify engineering work, consider giving the repo a star on GitHub.

## License

Licensed under the **MIT License**. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
