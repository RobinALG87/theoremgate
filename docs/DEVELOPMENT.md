# Development

## Repository layout

```text
src/theoremgate/
  __init__.py       package version
  api.py            FastAPI routes, input models, bearer authentication
  service.py        authorised operations shared by every transport
  store.py          SQLite authority: tasks, leases, evidence, notes, review, knowledge, catalog, metrics
  config.py         Settings, focused policy validators, bootstrap, identity management
  theoremgate_service.py  deterministic context compilation
  theoremgate_store.py    immutable context receipts
  theoremgate_api.py      context, handover, attempt, and shared-change routes
  azure_devops.py   outbound PR status posting and inbound service hooks
  mcp_tools.py      tool catalog, schemas, and dispatcher shared by MCP transports
  mcp_server.py     stdio MCP adapter (HTTP client)
  mcp_http.py       remote MCP endpoint (direct service adapter)
  client.py         HTTP client used by the stdio adapter
  slack.py          signed /theoremgate slash command
  notify.py         optional Slack webhook notifications
  onboarding.py     preflight, atomic writes, and rollback for repository onboarding
  file_ops.py       same-filesystem atomic file replacement
  clients.py        additive MCP configuration for supported clients
  runner.py         independent verifier CLI (pytest, dotnet, command adapters)
  middleware.py     request body limit
  quickstart.py     connect instructions and doctor health check
  cli.py            init, quickstart, user-add, serve, onboard, connect, doctor
  assets/           dashboard
  skills/           packaged onboarding skill templates
tests/              pytest suite
docs/               handbook and current verification evidence
examples/           synthetic runner, Slack, catalog, and configuration examples
tools/              privacy and high-confidence secret scanners
```

## Design rules

These invariants are also stated in `AGENTS.md`:

1. **One service layer.** Role and team checks live in `service.py`; never add a check in only one transport.
2. **Workers never verify, review, or configure.** No worker or agent tool may reach evidence, review, identities, or policy.
3. **`release_authorized` is constant false.** Do not add a setter.
4. **Fail closed.** Missing counts, unknown fields, unknown reserved tags, unknown policy fields, and malformed reports are errors.
5. **Server owns policy.** Required checks, roles, teams, and identity kinds come from configuration, never request bodies.
6. **Versions on writes, none on notes.** Mutations bump the task version; notes are append-only and version-neutral.
7. **Synthetic data only.** No credentials, customer data, sensitive data, personal data, internal organization names, or private repository references.
8. **Atomic local writes.** Onboarding takes a per-directory lock, preflights conflicts, replaces each file atomically, and rolls back handled errors and interrupts. Multi-file crash atomicity is not claimed.
9. **Regression evidence.** Every bug fix needs a test demonstrated to fail before the fix and pass afterward.

## Running the checks

Use the repository-local uv environment; never install the project editable into shared/system Python.

```powershell
uv sync --locked --dev
uv run ruff check .
uv run ruff format --check .
uv run mypy src/theoremgate
uv run python -m bandit -r src/theoremgate -ll
uv run python tools/check_privacy.py
uv run python tools/scan_secrets.py
uv run python tools/check_docs.py
uv run python -m coverage run -m pytest -q -p no:cacheprovider --basetemp /tmp/theoremgate-pytest
uv run python -m coverage report --fail-under=80
uv build
```

Use a fresh pytest basetemp for each run. The suite starts real uvicorn servers, MCP subprocesses, pytest subprocesses in temporary Git repositories, and a real .NET test project when the .NET 8 SDK is present. Locally the .NET test skips when the SDK is missing; in CI `THEOREMGATE_REQUIRE_DOTNET=1` turns that skip into a failure.

Coverage is measured only for the current process unless subprocess coverage is separately configured. The 80% floor is a regression indicator, not a security proof.

## Test map

| File | Covers |
|---|---|
| `test_service.py` | Authentication, team boundaries, idempotency, claim races, lease fencing, evidence rules, bootstrap, identities. |
| `test_delivery_loop.py` | Tags, reserved namespace, notes, review gate, briefs, metrics, notifications, settings validation. |
| `test_remote_mcp.py`, `test_mcp.py` | Remote/stdio MCP authentication, worker loop, schemas, agent restrictions. |
| `test_integration.py`, `test_slack.py` | Live HTTP, signed Slack requests, cross-process races, sanitized connector errors. |
| `test_context.py`, `test_attempts.py`, `test_handovers.py` | Context receipts, provenance, durable attempts, structured recovery. |
| `test_knowledge.py`, `test_source_of_truth.py` | Knowledge roles, catalog, visibility, pagination, team directory. |
| `test_onboarding.py`, `test_clients.py`, `test_beta_skills.py` | Atomic writes, rollback, conflicts, dry run, client files, packaged skills. |
| `test_task_model_v3.py`, `test_azure_devops.py` | Task model, policy overrides, ADO client, hooks, PR-status flow. |
| `test_runner.py`, `test_verification_integration.py` | Real test execution, JUnit/TRX parsing, entity rejection, dirty-checkout and credential controls. |
| `test_publication_scans.py`, `test_version.py` | Scanner detection logic and package/Docker version consistency. |

Add a negative test for every permission boundary and replay/signature tests for every connector change.

## Adding a tool

1. Add the definition to `DEFINITIONS` and mapping to `METHODS` in `mcp_tools.py`.
2. Implement matching methods on `TheoremGateClient` and `ServiceAdapter`.
3. Implement the operation in `service.py` with its role check, and in `store.py` if it touches data.
4. Add the HTTP route in `api.py` when required.
5. Extend tool-set, service, and remote MCP tests.
6. Document it in `docs/MCP-TOOLS.md` and `docs/API.md`.

## Adding a repository policy field

Validate it in the focused validators in `config.py` (reject unknown fields), surface it in `service.brief`, render it in `_render_prompt`, and document it in `docs/CONFIGURATION.md`.

## Release steps

1. Update `src/theoremgate/__init__.py`, `pyproject.toml`, and `deploy/compose.easy.yaml`; run the version consistency test.
2. Add a `CHANGELOG.md` section and record actual evidence in `docs/VERIFICATION.md`.
3. Run the full check list on Windows and Linux, including required .NET coverage in CI.
4. Review package contents, license files, privacy/secret scans, and all remaining production blockers.
5. Tag, push, publish, or create a release only after the maintainer's explicit authorization for that action.

## Continuous integration

`.github/workflows/ci.yml` runs Ruff, formatting, mypy, Bandit, privacy and secret scans, the full suite under coverage with .NET 8 required, an 80% coverage floor, and package builds on Windows and Linux for Python 3.12 and 3.13. Actions are pinned by commit SHA.
