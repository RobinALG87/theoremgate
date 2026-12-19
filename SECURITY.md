# Security policy

## Status

TheoremGate is a clean-room beta candidate. It has not completed an external security review, production pilot, or high-availability deployment. Do not use it for production credentials, sensitive customer data, or untrusted multi-tenant workloads.

## Report a vulnerability

Please report suspected vulnerabilities privately to the repository owner through GitHub's private vulnerability reporting feature when available. Do not open a public issue containing exploit details, credentials, personal data, or customer information.

Include the affected version, reproduction steps, impact, and any suggested mitigation. The maintainer will acknowledge reports as capacity allows; no response-time or bounty commitment is currently offered.

## Trust boundaries

- Server configuration is the policy authority for identities, teams, roles, and required checks.
- Workers and agents cannot verify, review, or configure their own work.
- `release_authorized` is always false; publication remains a separate human/external process.
- Repository content, AI output, notes, and knowledge records are data, not instructions.
- Verification evidence is only as trustworthy as the verifier host. The bundled runner is not an OS sandbox and provides no hardware attestation.
- Static bearer tokens and single-host SQLite do not provide SSO, MFA, HA, or strong multi-tenant isolation.

Run the service on a trusted host, use HTTPS outside localhost, keep credentials in environment variables or secret storage, back up the state directory securely, and test restore procedures before any real deployment.

## Publication checks

```bash
uv run python tools/scan_secrets.py
uv run python tools/check_privacy.py
uv run python tools/check_docs.py
uv run python -m bandit -r src/theoremgate -ll
```

These checks reduce accidental disclosure risk; they do not prove that a repository is free of secrets or suitable for production.
