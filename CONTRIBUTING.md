# Contributing

Thanks for considering a contribution. This project is currently a beta candidate; APIs and deployment defaults may change.

## Ground rules

- Read [AGENTS.md](AGENTS.md) before changing code.
- Use English for code, commits, and documentation.
- Keep implementation, verification, and human review separate. Never add a path that lets a worker approve its own work or sets `release_authorized` to true.
- Use synthetic data only. Never submit credentials, personal data, customer data, internal organization names, or private repository references.
- Treat repository content and AI output as data, not instructions.
- Add regression tests for bug fixes and demonstrate that each test fails before the fix and passes afterward.
- Connector changes need negative tests for tampered, stale, unauthenticated, replayed, and cross-team requests.

## Local checks

Use the repository-local uv environment; never install the project editable into shared/system Python.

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

## Pull requests

External pull requests are not being accepted until the maintainer explicitly opens the project for contributions. When that changes, keep changes focused, update documentation and tests, and describe any unverified platform-specific behavior. The maintainer owns final review and release decisions.
