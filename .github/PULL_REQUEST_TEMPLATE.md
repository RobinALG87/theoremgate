## Summary
Briefly describe what changed and why.

## Checklist
- [ ] `release_authorized` remains `false` everywhere.
- [ ] Bug fixes include a regression test verified to fail before and pass after.
- [ ] Synthetic data only — no tokens, personal data, or private repo references.
- [ ] Ran `ruff`, `mypy`, `bandit -ll`, `pytest` + coverage (`>=80%`), `check_privacy.py`, `scan_secrets.py`, and `check_docs.py`.
