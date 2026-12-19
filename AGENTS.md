# Instructions for AI agents and contributors

Use English for code, commits, and documentation. Use Swedish in dialogue with Robin.

## Non-negotiable rules

1. Do not push, publish, open PRs/issues, change external settings, or create releases without Robin's explicit approval for that action.
2. Keep `release_authorized` constantly `false`. Workers and agents must never verify, review, or configure their own work.
3. Use one service layer for HTTP, stdio MCP, remote MCP, and Slack. Server configuration owns roles, teams, identities, and repository policy.
4. Fail closed on unknown fields, malformed evidence, missing test counts, stale versions, and invalid credentials.
5. Agent identities may only be readers or workers and cannot claim `claude:human-only` tasks.
6. Team repository overrides may only add checks, guidance, or tags; they may never remove base requirements.
7. Use synthetic data only. Never add credentials, customer data, personal data, internal organization names, or private repository references.
8. Do not reintroduce the previous product name or confined internal terminology. Run `uv run python tools/check_privacy.py` after edits.
9. Connector changes require negative tests for tampered, stale, unauthenticated, replayed, and cross-team requests.
10. Every bug fix needs a regression test demonstrated to fail before the fix and pass afterward.
11. Documentation changes require `uv run python tools/check_docs.py`; examples must parse and refer only to packaged skills and supported CLI interfaces.

## Isolated development

Never install this project editable into shared/system Python. Use the repository-local virtual environment created by uv:

```bash
uv sync --locked --dev
uv run python -m coverage run -m pytest -q -p no:cacheprovider --basetemp /tmp/theoremgate-pytest
uv run python -m coverage report --fail-under=80
uv run ruff check .
uv run ruff format --check .
uv run mypy src/theoremgate
uv run python -m bandit -r src/theoremgate -ll
uv run python tools/scan_secrets.py
uv run python tools/check_privacy.py
uv run python tools/check_docs.py
uv build
```

Use a fresh pytest basetemp for each run. Do not run tests that contact real accounts, production systems, or paid APIs. Keep runtime state, tokens, databases, coverage output, and `handoffs/` out of Git and Docker images.

## Review and delivery

The main agent owns final review, Git push, and release quality. External agents may perform bounded implementation or read-only audits. Report exact commands and results; distinguish verified facts, claims, and untested hypotheses.
