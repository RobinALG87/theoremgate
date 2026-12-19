# Testing workflow

TheoremGate coordinates test preparation and independent evidence; it does not provision target environments or replace a project's test suite. For each submitted change, prepare a small packet tied to the exact revision so a tester does not need to reconstruct the work from chat. The `theoremgate-test-preparation` skill provides a portable starting point.

## Evidence rules

- Keep passing, failing, blocked, and not-run results distinct.
- Bind automated results to the submitted revision and actual build.
- Record environment prerequisites, fixture versions, setup/reset steps, and remaining manual scenarios.
- Worker checks are not independent verification. Use a separate verifier identity and an isolated runner.
- Missing reports, zero executed tests, and skipped required tests fail closed in the bundled runner.
- Do not hide flakes with retries or weaken required checks to make a report green.
- Human review decides acceptance; release remains an external process.

## Suggested evaluation

1. Choose one deterministic smoke scenario in a synthetic project with explicit pass/fail behavior.
2. Automate its prerequisites in the target project, not in TheoremGate.
3. Attach the exact build, report, and remaining manual scope to the task.
4. Exercise both a failure and a retest, not only a happy path.
5. For changes spanning components, record the result for each affected component separately.
6. Expand based on measured maintenance cost and time to reproduce defects, not raw test count.

## Reusable tester packet

```text
Task and target:
Submitted revision / actual build:
Change and affected journey:
Impact evidence / uncertainty:
Environment profile and fixture version:
Setup and reset steps:
Automated checks: result, tested revision, evidence reference
Manual scenarios: preconditions, steps, observable expected result
Component-specific outcomes:
Known limitations and not-run checks:
Defect reproduction: expected, observed, steps, approved evidence
Responsible tester / next action:
```

## Data and execution boundaries

Test data, logs, screenshots, and traces may contain sensitive information. Use synthetic fixtures and bounded evidence references. Never place production dumps, credentials, or sensitive data in TheoremGate notes, knowledge records, or AI context. Native desktop tests may need an interactive runner; the Linux application container does not supply one.
