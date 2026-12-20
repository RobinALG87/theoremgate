# Verification record

- **Package:** TheoremGate 0.5.0b3
- **Record created:** 2026-12-17 UTC
- **Last rebrand verification:** 2026-12-18 UTC
- **Last hardening verification:** 2026-12-21 UTC (optional read-only memory adapter P3 + two independent adversarial validation rounds + real dual-SQLite integration tests)
- **Local runtime:** Windows 11 (CPython 3.12.10) + Linux x86_64 Docker containers (CPython 3.12.13 + .NET 8.0.428; CPython 3.13.18 image)
- **Status:** hardened release candidate for controlled self-hosted pilot; external tenant tests, third-party security review, and pilot remain before broad production claims

This record contains only checks executed in this clean-room workspace.

## Optional memory adapter (P3) & `0.5.0b3` release verification (2026-12-21)

| Check | Environment / Command | Result |
|---|---|---|
| Full test suite & coverage (Windows 11, CPython 3.12.10, `37b79de` baseline) | `uv run python -m coverage run -m pytest -q -p no:cacheprovider --basetemp <fresh-temp>` + `coverage report --fail-under=80` | **655 passed, 7 skipped, 1 xfailed**; **88% coverage** (`input_store.py` 92%, `input_policy.py` 89%, `mcp_tools.py` 100%, `memory_adapter.py` 80%). |
| Targeted suite & real MnemoCore dual-SQLite (`90472f8`) | `tests/test_memory_adapter.py`, `tests/test_input_eligibility.py`, `tests/test_input_eligibility_review_fixes.py`, plus `real_mnemocore` tests against MnemoCore observation API (incl. `quarantine`/`restore`, `export_bundle`/`import_bundle`, `supersede`/`revalidate`) | **100 passed, 3 skipped** (no `PYTHONPATH`); **3/3 real MnemoCore integration tests passed** (`PYTHONPATH` set). |
| Static / security / docs / privacy gates (`90472f8`) | `ruff format --check .`, `ruff check .`, `mypy --platform {win32,linux,darwin} src/theoremgate`, `bandit -r src/theoremgate -ll -q`, `tools/scan_secrets.py`, `tools/check_privacy.py`, `tools/check_docs.py`, `git diff --check` | **All exit 0** (130 formatted files, 37 typed source files, 0 Medium/High Bandit issues, 163 scanned files, 39 Markdown files). |

## Input Eligibility P0/P1 & `0.5.0b2` release verification (2026-12-20)

| Check | Environment / Command | Result |
|---|---|---|
| GitHub Actions CI matrix (`3d279e6`) | Ubuntu + Windows, Python 3.12 + 3.13, `THEOREMGATE_REQUIRE_DOTNET=1`, Ruff, Mypy, Bandit, Privacy, Secrets, Docs, Coverage, Wheel smoke | **4/4 jobs passed** (`success`). |
| Local review & F1–F9 fixes (Windows 11, CPython 3.12.10) | Full `pytest` + coverage + 9/9 fail-before/pass-after regression tests in `tests/test_input_eligibility_review_fixes.py` | **603 passed, 5 skipped, 1 xfailed**; **89% coverage**. |

## Final independent review & cleanup verification (2026-12-19)

These checks were executed on branch `gemini/final-review-cleanup` (on top of `3f2f066`) on Windows 11 (CPython 3.12.10), building on the Linux x86_64 Docker / .NET 8 / Caddy / Compose drills recorded below.

| Check | Environment / Command | Result |
|---|---|---|
| Locked environment (Windows) | `uv sync --locked --dev --python 3.12` | Passed; 55 packages. |
| Formatting / lint | `uv run ruff format --check .` and `uv run ruff check .` | Passed; 117 files. |
| Types | `uv run python -m mypy --platform {win32,linux,darwin} src/theoremgate` | Passed on all three platforms; 34 source files. |
| Security lint | `uv run python -m bandit -r src/theoremgate -ll -q` | Passed; zero medium/high findings. |
| Full test suite & coverage (Windows) | `uv run python -m coverage run -m pytest -q -p no:cacheprovider --basetemp <fresh-temp>` + `coverage report --fail-under=80` | **488 passed, 5 skipped** in 131.67s; **88% coverage** (5,077 statements, 605 missed). |
| End-to-end, security & clean-wheel simulations | Real Git repos, real `pytest` runner, real loopback `uvicorn` (incl. restart & claim race), H1–H5 / O-H2 / O-M1 / L6 security scenarios, non-editable wheel install, plus Linux UID 10001 `--network=none` container H1/O-H1 check | **19/19 passed** (8/8 core flows, 7/7 security simulations `secure_expectation_met=true`, 4/4 wheel/sdist & clean-venv checks) + Linux container non-root H1/O-H1 verified (`ok`). |
| Privacy / secrets / docs | `tools/check_privacy.py`, `tools/scan_secrets.py`, `tools/check_docs.py` | Passed; 147 text files, 35 Markdown files. |
| Package build & whitespace | `uv build` and `git diff --check` | Passed (`theoremgate-0.5.0b1.tar.gz` and `theoremgate-0.5.0b1-py3-none-any.whl`); clean diff. |

## Independent review, Linux/.NET, Docker & production-operations verification (2026-12-19)

These checks were executed on branch `gemini/production-readiness-hardening` across both Windows 11 and Linux x86_64 Docker containers after independent review of `5576ff9`, remediation of all reproduced High/Medium findings, token lifecycle/observability additions, and the `Dockerfile` fix.

| Check | Environment / Command | Result |
|---|---|---|
| Locked environment (Windows) | `uv sync --locked --dev --python 3.12` | Passed; 55 packages. |
| Formatting / lint | `uv run ruff format --check .` and `uv run ruff check .` | Passed; 109 files. |
| Types | `uv run python -m mypy --platform {win32,linux,darwin} src/theoremgate` | Passed on all three platforms; 33 source files. |
| Security lint | `uv run python -m bandit -r src/theoremgate -ll` | Zero medium/high; eight low findings (same dispositioned set). |
| Linux + POSIX + .NET 8 CI suite (Python 3.12 & 3.13) | `mcr.microsoft.com/dotnet/sdk:8.0` (Linux x86_64, .NET 8.0.428, `THEOREMGATE_REQUIRE_DOTNET=1`) on both CPython 3.12.13 and CPython 3.13.14 (`UV_PYTHON=3.13`) | Python 3.12.13: **391 passed, 3 skipped** (86% cov); Python 3.13.14: **392 passed, 3 skipped** in 94.96s (**86% coverage**, 4664 stmts, 637 missed); caught and fixed Linux non-`--init` zombie false-failure in `process_tree.py` (3 failed before → 0 failed after) and `UV_PYTHON` matrix pin in `.github/workflows/ci.yml`. |
| Caddy 2.10 validation & live HTTPS proxy | `caddy:2.10-alpine caddy validate` on `deploy/Caddyfile` + live `tls internal` reverse proxy fronting `theoremgate:0.5.0b1` | `Caddyfile` validated (`Valid configuration`); live HTTPS proxy verified `/` (CSP, HSTS, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `-Server`), `/v1/me` (`Authorization` forwarding + `Cache-Control: no-store`), and `/mcp` (32 tools). |
| Isolated verifier sandbox runner check | `docker run --rm --init --network=none --read-only --tmpfs /tmp:rw,nosuid,size=64m --pids-limit=64 --memory=512m --cpus=1 --cap-drop=ALL --security-opt=no-new-privileges:true theoremgate:0.5.0b1` executing real `runner._run_check` with a grandchild | Passed: child timed out, grandchild killed and confirmed stopped inside the locked-down container. |
| Docker Compose live stack | `docker compose -p theoremgate-drill -f deploy/compose.easy.yaml up --build -d --wait` (CPython 3.13.18) | Passed; fixed missing `README.md`/`LICENSE`/`NOTICE` + `--no-editable` in `Dockerfile`; container healthy as UID `10001`, `CapEff: 0000000000000000`, `NoNewPrivs: 1`; `/data/client-setup.zip` has 19 files and 0 `.token` files; `/healthz`, `/readyz`, `/v1/me`, `/mcp` (32 tools), `/v1/metrics` verified with `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Request-Id`. |
| Measured online backup & restore drill | `theoremgate backup` inside running container → wipe `/data/theoremgate.db*` → restore → restart | Online backup: **1133 ms**, **208,896 bytes**, `PRAGMA integrity_check: ok`. Restore + restart to `Healthy`: **9070 ms**. Task and note verified intact with zero data loss. |
| Live restart-free revocation drill | `POST /v1/admin/tokens/revoke` against running container | Worker token immediately returned HTTP **401** on `/v1/me` without container restart. |
| Isolated verifier sandbox check | `docker run --rm --init --network=none --read-only --tmpfs /tmp:rw,noexec,nosuid,size=64m --pids-limit=64 --memory=256m --cpus=1 --cap-drop=ALL --security-opt=no-new-privileges:true theoremgate:0.5.0b1 ...` | Passed (`sandbox ok 0.5.0b1`). |
| Privacy / secrets / docs | `tools/check_privacy.py`, `tools/scan_secrets.py`, `tools/check_docs.py` | Passed; 138 text files, 35 Markdown files. |
| Whitespace | `git diff --check` | Passed. |

### Independent review & operations regression evidence

| Finding / Capability | Fail before | Pass after |
|---|---|---|
| ADO PR URL traversal/query injection & space encoding | `parse_pull_request_url` accepted `http://`, `..%2f`, `?foo=bar`, `..`, `%2e%2e`, PR id `0`, left `%20` un-decoded; `AdoClient.emit` posted injected paths; hook accepted whitespace-only repo names. | HTTPS-only, path-only parsing with traversal/separator rejection, `unquote`/`quote`, full task scan, whitespace rejection; 9/9 ADO regression cases pass. |
| Onboarding & client parent-dir symlink traversal | Symlinked `.vscode`, `.codex`, `.junie` directories were followed without raising `OnboardingConflict`. | Full ancestor-chain symlink verification in `onboarding.py` and `clients.py`; all 5 client parent checks raise `OnboardingConflict`. |
| Remote MCP `NaN`/`Infinity`, `method`, `id: null`, `arguments: null`, batch cap | `NaN`/`Infinity` caused HTTP 500 `ValueError`; missing/non-string `method` returned `-32601`; `id: null` was silently dropped (202); `arguments: null` returned `METHOD_NOT_EXPOSED`; 50-item batches were accepted. | `NaN`/`Infinity` return 400 `-32700`; invalid `method` returns 400 `-32600`; `id: null` returns 200 JSON-RPC response; `arguments: null` succeeds and non-object `arguments` returns `-32602`; batches >32 return 400 `-32600`; dispatch runs in threadpool. |
| Config fail-closed validation | Unknown fields in `tokens`, `notifications`, `integrations`, `rate_limits`, `slack`, boolean rate limits, and invalid Slack bindings were accepted by `Settings`. | All unknown fields, invalid types, and invalid Slack bindings fail closed with `ValueError`. |
| Windows/POSIX process-tree containment edges | `TerminateJobObject` returning 0 waited 5s; `KeyboardInterrupt` during `_assign` leaked a suspended child; `_terminate_job` failure called unbounded `process.wait()`. | Immediate `ContainmentError` on `TerminateJobObject` failure, `BaseException` cleanup kills suspended child, bounded `process.wait`; POSIX path executed and verified on Linux x86_64. |
| Onboarding lock/UTF-8/`AGENTS.md`/TOML edges | `json.dump` failure inside `onboarding_lock` left an empty lock behind; `AGENTS.md` team mismatch was ignored; list `project.json` and non-table `mcp_servers` raised `AttributeError`; bad UTF-8 raised `UnicodeDecodeError`. | Lock cleans up before token write; `AGENTS.md` team mismatch, non-object descriptor, bad UTF-8, and non-table `mcp_servers` all raise `OnboardingConflict`. |
| Outbound HTTP status errors & unbounded `.sent` | 401 responses from Slack/ADO logged no warning; `.sent` grew unboundedly past 1000 entries. | `follow_redirects=False` and `raise_for_status()` log sanitized `HTTPStatusError` warnings without URL/PAT leakage; `.sent` capped at 1000 entries. |
| HTTP security headers, `X-Request-Id`, fast `Content-Length`, `/v1/metrics` | `/v1/me` lacked `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `X-Request-Id`; declared oversized `Content-Length` returned 422; `/v1/metrics` absent. | Security headers + safe `X-Request-Id` injected; declared `Content-Length > 65536` fast-rejected with 413; admin `/v1/metrics` serves Prometheus format. |
| Token expiry, restart-free revocation & rotation | `expires_at` rejected as unknown; no restart-free revocation API or `user-revoke`/`user-rotate` CLI. | Expired tokens rejected with 401 on HTTP/MCP; `POST /v1/admin/tokens/revoke` and `user-revoke` take immediate effect without restart; `user-rotate` supports `--keep-previous` and `--expires-in-days`. |
| Monotonic `RateLimiter` clock | Backward wall-clock jump caused false `429 rate_limited`. | `RateLimiter` uses `time.monotonic()`. |
| Online SQLite backup CLI & `Dockerfile` build | `theoremgate backup` did not exist; `docker compose up --build` failed with `OSError: Readme file does not exist: README.md`. | `Store.backup` and `theoremgate backup --output` verified locally and in Docker drill; `Dockerfile` copies `README.md`/`LICENSE`/`NOTICE` with `--no-editable`. |
| Stdio MCP / client / runner path traversal | `TASK_ID` lacked regex validation; `client.py` and `runner.py` interpolated `team`/`task_id` raw into URLs (`../../admin/tokens/revoked` succeeded in `dispatch`). | Strict identifier pattern in `mcp_tools.py`, `_segment`/`_safe_segment` + `follow_redirects=False` in `client.py`/`runner.py`/`quickstart.py`; 9/9 traversal cases blocked before network. |
| Linux non-`--init` zombie group exit | In Linux containers without an init reaper, `os.killpg(pgid, 0)` succeeded on dead zombie grandchildren, failing 3 tests (`test_runner_process_tree.py` ×2, `test_live_dotnet_adapter`) with `ContainmentError`. | `/proc/<pid>/stat` check distinguishes dead zombies (`Z`/`X`) from live processes; all 392 Linux Python 3.13 + .NET 8 tests pass. |
| CI Python 3.13 matrix & dashboard JS guards | `.python-version` (3.12) overrode `matrix.python: '3.13'` in `uv sync`; `app.js` lacked `noopener noreferrer`, browser-side HTTPS link check, and non-JSON error handling. | `.github/workflows/ci.yml` pins `UV_PYTHON: ${{ matrix.python }}`; `app.js` enforces `safeExternalUrl`, `noopener noreferrer`, and safe text/JSON parsing. |
| Pre-launch polish (webhooks, WAL, audit chain, read-only compose, CI) | Outbound webhooks spawned unbounded threads; WAL `journal_size_limit` was `-1`; ADO/Slack hooks had no rate limit; no audit hash chain or `audit-verify`; compose files lacked `read_only: true`; CI lacked wheel smoke and Dependabot. | Bounded `ThreadPoolExecutor` + backpressure, 64 MiB WAL limit, 429 webhook rate limits, SHA-256 `event_chain` + `theoremgate audit-verify` (detects naive edits of chained event rows; see the review-fix row below for the scope after the independent review), `read_only: true` + `tmpfs` verified live in Docker Compose, CI wheel smoke + `.github/dependabot.yml`. |
| Independent review of `c05aae6` | Backup could replace the live DB (Linux split-brain); `audit-verify` created a missing DB and passed tail truncation; multi-token revoke not atomic; ADO PR links and hooks not bound to host/org/project; Slack ignored expiry/revocation; check code could read the verifier token from the runner; `/proc` read errors proved a live group drained; executor pools not owned by the app; mixed JSON-RPC batches rejected wholesale; client accepted 3xx bodies. | Fixed on `claude/fix-review-findings` with fail-before/pass-after tests in `tests/test_review_fixes_core.py`, `test_review_fixes_delivery.py`, `test_review_fixes_transport.py`, `test_review_fixes_runner.py`, and `test_review_fixes_ids.py` (Linux tests verified in a container). Residual: same-user Windows checks can read runner memory; Windows broker escapes from the Job Object; full-rewrite audit tampering needs an external head anchor. |
| Final independent audit cleanup (`3f2f066` → `gemini/final-review-cleanup`) | Multi-token Slack actor kept a revoked team/role binding alive via another team's token; `_existing_database` accepted unrelated non-empty SQLite files and CLI raised uncaught `sqlite3.DatabaseError` on corrupt files; Windows `\\?\` extended path bypassed non-existing `-journal` backup check and left `src` connection open on error; embedded MCP schemas (`theoremgate_handover`, `theoremgate_change_save`) accepted trailing `\n`; `BoundedDispatcher.available_permits()` drained permits under concurrency; `cli backup` created an empty DB on missing `db_path`; `lifespan` did not isolate `notifier.close()` / `ado.close()`. | Fixed on `gemini/final-review-cleanup` with 10/10 fail-before/pass-after regression tests in `tests/test_final_cleanup_fixes.py`, SQLite JSON1 pre-filter for ADO webhook PR lookup, `spawn` `ProcessPoolExecutor` and deterministic pool cleanup in tests, `exec theoremgate-verify` in Azure Pipelines example, root-user skip guard on Linux `PR_SET_DUMPABLE` test, and public doc/metadata polish. |

## Production-MVP hardening results (2026-12-18)

These checks were executed on Windows 11 / CPython 3.12.10 after the runner, onboarding, remote-MCP and connector hardening. They supersede the counts in the rebrand tables below, which are kept as history.

| Check | Command | Result |
|---|---|---|
| Locked environment | `uv sync --locked --dev --python 3.12` | Passed; 55 packages. |
| Formatting / lint | `uv run ruff format --check . && uv run ruff check .` | Passed; 107 files. |
| Types | `uv run python -m mypy --platform {win32,linux,darwin} src/theoremgate` | Passed on all three platforms; 33 source files. The POSIX runner path is type-checked, not executed. |
| Security lint | `uv run python -m bandit -r src/theoremgate -ll` | Zero medium/high; eight lows, reviewed individually below. |
| Tests and coverage | `uv run python -m coverage run -m pytest -q -p no:cacheprovider --basetemp <fresh-temp>` | **333 passed, 1 skipped** in 165.80s. |
| Coverage floor | `uv run python -m coverage report --fail-under=80` | Passed; **88%** (4188 statements, 513 missed). |
| Privacy / secrets / docs | `tools/check_privacy.py`, `tools/scan_secrets.py`, `tools/check_docs.py` | Passed; 136 text files, 35 Markdown files. |
| Wheel, locked dependencies | Fresh venv; `uv export --locked --group dev --no-emit-project`, then the built wheel installed with `--no-deps`; full suite run with that interpreter from the repository root (`src/` is not on `sys.path`; import resolves to `site-packages`) | **333 passed, 1 skipped**. |
| Wheel, newest allowed dependencies | Fresh venv; wheel plus pytest, pytest-asyncio and PyYAML resolved within the declared bounds | **333 passed, 1 skipped** with fastapi 0.168.3, starlette 1.11.1, uvicorn 0.58.0, httpx 0.29.0, mcp 1.30.0, pydantic 2.14.4, jsonschema 4.26.0, defusedxml 0.7.1. No bound change was needed. |
| Artifacts | `uv build` plus programmatic ZIP/TAR inspection | 47 wheel files, 137 sdist files; four skills; `process_tree.py` present; no handover, state, token, database, coverage or lock files. |
| Whitespace | `git diff --check` | Passed. |

### Hardening regression evidence

| Change | Fail before | Pass after |
|---|---|---|
| Runner process-tree containment | `tests/test_runner_process_tree.py`: both tree tests failed; a grandchild kept writing its heartbeat after a timeout and after a normal exit of the direct child. | Windows Job Object containment; 4/4 tests pass, including fail-closed containment errors. |
| Onboarding interrupt rollback | `KeyboardInterrupt` between replacements left modified `CLAUDE.md`, `.mcp.json` and new skill files. | Rollback runs for `BaseException`; the tree is byte-identical afterwards and the interrupt still propagates. |
| Onboarding directory cleanup | A rolled-back run left the new skill and configuration directories behind. | Directories the run created are removed when empty. |
| Incomplete rollback reporting | The error did not name the unrestored file. | The error names it (`.mcp.json` in the test); all other files are restored byte-for-byte. |
| Onboarding lock | An existing lock file was ignored, and a second process onboarded while another held the lock. | Exclusive-create lock; stale locks fail closed and are never removed; a real second process is refused, then succeeds after release. |
| CRLF preservation | Extending `CLAUDE.md`, `AGENTS.md` or `.codex/config.toml` rewrote existing CRLF as LF. | Existing bytes are an exact prefix of the result. |
| Remote MCP malformed requests | Non-object `params` raised `AttributeError` (HTTP 500); non-string tool names returned `INTERNAL_ERROR`; object/array/boolean ids were echoed. | `-32602 Invalid params` for params and tool names; `-32600` for invalid ids; valid requests unchanged. |
| Unexpected MCP tool failures | Swallowed without any server-side log. | Logged with traceback server-side; client response unchanged and sanitized. |
| Notification delivery failures | Slack and Azure DevOps failures were discarded silently (Bandit B110). | Logged as a warning with only the exception type, never the URL or PAT. |
| Azure DevOps hook typing | Non-object `resource`/`repository` raised `AttributeError`; path-like ids reached the status URL. | `400 invalid_payload` and no outbound status. |
| Azure DevOps refresh errors | A programming error was cached as `work_item_request_failed`, replacing a good cached value. | Only transport, response-format and recursion errors count as expected failures; a deep-nesting control test stays `unavailable`. |

### Bandit low findings (reviewed individually)

| Finding | Location | Disposition |
|---|---|---|
| B105 hardcoded password `True` | `clients.py` VS Code input definition | Accepted: the `password: true` key tells VS Code to mask its prompt; no secret. |
| B105 hardcoded password `${input:theoremgate-token}` | `clients.py` | Accepted: placeholder expanded by the editor at runtime; no secret. |
| B404 subprocess import | `runner.py`, `process_tree.py` | Accepted: the verifier exists to run reviewed commands. |
| B603 subprocess without shell | `runner.py` (`git`), `process_tree.py` (two `Popen` calls) | Accepted: fixed argv from the reviewed profile or fixed `git` arguments, `shell=False`, allow-listed environment. |
| B607 partial executable path | `runner.py` `git` | Accepted: `git` resolves through the allow-listed verifier `PATH`, which the trusted runner host controls. |
| B110 try/except/pass | `notify.py`, `azure_devops.py` | **Resolved**: replaced with sanitized warning logs. |

No `# nosec` or blanket suppression was added. It does not inherit test, CI, deployment, tenant, or security-review claims from earlier projects.

The current results were rerun after the TheoremGate rebrand. The first lint run reported 13 import-order errors caused by the changed module names; Ruff fixed all 13 before the recorded green run.

## Final local results

| Check | Command | Result |
|---|---|---|
| Locked environment | `uv lock && uv sync --locked --dev --python 3.12` | Passed; 55 packages resolved and installed in a fresh repository-local environment. |
| Formatting | `uv run ruff format . && uv run ruff format --check .` | Passed; 103 Python files formatted or already formatted. |
| Lint | `uv run ruff check .` | Passed with the documented FastAPI `B008` exception; all 13 rename-related import-order findings were fixed. |
| Types | `uv run mypy src/theoremgate` | Passed; no issues in 32 source files. |
| Security lint | `uv run python -m bandit -r src/theoremgate -ll` | Passed; zero medium/high findings. Eight low findings remain listed below. |
| Tests and coverage | `uv run python -m coverage run -m pytest -q -p no:cacheprovider --basetemp <fresh-temp>` | **287 passed, 1 skipped** in 108.55s; four deprecation warnings. |
| Coverage floor | `uv run python -m coverage report --fail-under=80` | Passed; **88% total coverage** (3926 statements, 477 missed). |
| Privacy scan | `uv run python tools/check_privacy.py` | Passed; no confined markers, previous product identity, local user paths, or non-public email domains found. |
| Secret scan | `uv run python tools/scan_secrets.py` | Passed; no high-confidence secret patterns or runtime credential artifacts found. |

The skip is `tests/test_verification_integration.py::test_live_dotnet_adapter`: the .NET SDK is unavailable locally. CI sets `THEOREMGATE_REQUIRE_DOTNET=1`, but **no GitHub Actions run has been performed**, so required .NET and Linux coverage remains unverified.

Coverage measures the current process unless subprocess coverage is separately configured. The 88% result and 80% floor are regression indicators, not proof of security or complete behavior coverage.

The direct `uv run coverage ...` form was blocked by local Windows AppLocker policy (`os error 4551`) before tests started. `uv run python -m coverage ...` executed successfully and is the documented/CI form. The direct `uv run bandit ...` executable and the generated wheel `theoremgate.exe` were also blocked by AppLocker in the renamed workspace/temporary environment. The module forms `uv run python -m bandit ...` and `python -m theoremgate.cli --help` completed successfully; no policy bypass was used.

## Regression evidence

| Change | Fail before | Pass after |
|---|---|---|
| TheoremGate rebrand import ordering | Ruff reported 13 I001 import-order errors after the mechanical module renames. | Ruff fixed all 13; formatting, lint, mypy, the full suite, scans, artifact inspection, and clean-wheel module smoke passed. |
| Mechanical rename class collision | First test run raised `RecursionError` because the main and context services received the same class name. | Renamed the context compiler to `ContextService`; 44 focused tests passed, then the full suite passed. |
| Onboarding partial writes | Two new tests failed: a client conflict left `.mcp.json` behind, and a simulated write failure did not raise or roll back. | Client preflight, atomic replacement, and snapshot rollback implemented; both tests and the focused 29-test onboarding/client/Slack set passed. |
| Slack unexpected errors | New test received HTTP 400 instead of the required sanitized HTTP 500; the invalid-input control correctly remained 400. | Expected `ValueError` remains 400; unexpected exceptions are logged server-side and return a generic 500 without internal details. |
| XML entity acceptance | Two new tests failed because JUnit and TRX entity values were expanded into apparently valid counts. | defusedxml rejects entity declarations; both tests, 16 focused runner/context tests, and the full suite passed. |
| Dynamic SQL finding | Bandit reported medium-severity string-built SQL in explicit knowledge lookup. | Replaced dynamic placeholders with a bound JSON array and `json_each`; context tests and Bandit passed. |

## Remaining Bandit low findings

Eight low-severity findings remain for production review: two intentional best-effort notification `try/except/pass` blocks, two false-positive password-shaped client placeholders (`True` and an input expression), one subprocess-module import warning, one partial-path `git` launch warning, and two subprocess calls in the reviewed runner. The runner's fixed-argv, clean-checkout, environment-allowlist, and isolated-CI requirements are documented in [RUNNER-VERIFICATION.md](RUNNER-VERIFICATION.md). These lows are not hidden with blanket suppressions.

## Final artifact checks

| Check | Command / inspection | Result |
|---|---|---|
| Documentation links | `uv run python tools/check_docs.py` | Passed; all relative targets in 35 Markdown files exist. |
| Package build | `uv build` | Passed for `theoremgate-0.5.0b1-py3-none-any.whl` and `theoremgate-0.5.0b1.tar.gz`. |
| Artifact contents | Programmatic ZIP/TAR inspection | Passed; 46 wheel files and 133 sdist files inspected. Four packaged skills, license/notices, Dockerfile, both verification documents, and synthetic catalog example are present. No previous product markers, handover files, tokens, databases, SQLite files, or coverage artifacts are present. |
| Clean-wheel smoke | Fresh temporary CPython 3.12 venv, non-editable wheel install | Passed; import reports 0.5.0b1 from `site-packages`, all four skills resolve, and `python -m theoremgate.cli --help` starts. The generated executable was blocked by AppLocker, so the supported module form was used for the smoke check. |
| Final publication scans | `uv run python tools/check_privacy.py && uv run python tools/scan_secrets.py` | Passed on 132 text files after the verification report was added. |

## Remaining not verified / external production blockers

- No push, GitHub remote, GitHub Actions run, release, or public publication has occurred.
- macOS execution is untested locally (type-checked only; Windows 11 and Linux x86_64 Docker containers have both been executed).
- Public HTTPS/ACME Caddy certificate provisioning (`deploy/compose.prod.yaml`, `deploy/Caddyfile`) has not been exercised against a live DNS domain (local HTTP Compose stack, backup/restore drill, and isolated sandbox container flags were executed and passed).
- Live Slack, Azure DevOps, Claude Tag, and IDE tenant discovery/sign-in have not been tested against real external tenants.
- No external third-party security review, penetration test, threat-model approval, or 2–4 week production pilot has occurred.
- Runner process-tree containment is verified on both Windows 11 and Linux x86_64, but remains containment, not an OS sandbox: on POSIX a descendant calling `setsid()` escapes the process group and descendants survive a `SIGKILL` of the runner. Run untrusted repository checks inside an isolated CI container/cgroup.
- Onboarding has a cooperative lock and interrupt-safe rollback, but no multi-file crash transaction: a hard kill or power loss between replacements, or during rollback, can leave mixed versions and a stale lock. Directory fsync is not performed.
- Bearer tokens now support optional expiry, restart-free SQLite revocation, and rotation, but single-host SQLite and bearer tokens do not provide OIDC/SSO, MFA, HA, or multi-host deployment.
