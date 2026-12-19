---
name: theoremgate-test-preparation
description: Prepare a reproducible tester handoff for an TheoremGate change, identify automation candidates, and distinguish worker checks from independent evidence.
---

# Make the change ready to test

For team `{{TEAM}}`, repository `{{REPOSITORY}}`, start from the current task acceptance criteria, environment profile and exact submitted revision. Read applicable handovers and shared-change targets. Do not infer deployed builds or test coverage from a green task label.

Prepare a concise test packet:

1. Outcome and affected user journeys, with evidence for the impact assessment and uncertainties.
2. Separate legacy, current and shared targets, exact build/revision references and any required version pair.
3. Environment prerequisites, approved synthetic fixtures, reset procedure and dependencies. No production databases or sensitive information.
4. Automated checks: command/profile reference, revision, result and evidence link. Mark missing execution as **not run**, not passed. Keep test failure separate from environment failure.
5. Manual scenarios: preconditions, steps, observable expected result, and applicable error/empty/permission/keyboard states. A tester reviews the proposed scope.
6. Known limitations, remaining exploratory work and a reproducible defect-report template.

Use the repository's actual test stack. Start automation with repeatable high-value checks, favoring unit/API/contract coverage where suitable. Add UI automation for stable critical journeys after confirming desktop versus browser technology. Do not choose browser tools for an unverified native desktop target. Test shared contracts and each consuming product independently.

Workers may run checks and attach notes; only the independent verifier records verification evidence. The existing runner rejects missing reports, zero tests and skipped required tests. Do not hide flakes with retries or claim exploratory review is automated. Record a flaky-test limitation for human policy review.

Store a bounded packet in the handover or an approved artifact with a task link. Suggest automation backlog items with expected saved preparation time and maintenance cost. Human review determines UX acceptance and risk decisions; no packet or skill grants release authority.
