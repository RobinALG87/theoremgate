# Skills included in the early beta

Repository onboarding and the Docker client ZIP install these locally owned skills in both `.agents/skills` and `.claude/skills`. They are maintained inside this package; no other project or plugin installation is required.

| Skill | When it applies | Result |
| --- | --- | --- |
| `theoremgate-task-entry` | Begin or resume a theoremgate task | Relevant architecture, environment, source warnings and a reviewable orientation |
| `theoremgate-handover` | Pause, change client or take over work | Exact recovery reference, decisions, blockers and next action |
| `theoremgate-test-preparation` | Prepare a change for testers | Build/environment/fixture references, automation evidence and remaining manual scenarios |
| `theoremgate-knowledge-proposal` | Capture a reusable decision or lesson | Sourced draft for human review, without automatic publication |

The older `theoremgate-delivery` skill remains for compatibility. Claude and Codex receive their respective skill directories. Copilot instructions point to the canonical `.agents` files; actual host discovery and tool enablement must be checked in the developer's client. A skill is guidance, not authentication or an enforcement mechanism.

Set `THEOREMGATE_CLIENT_TEAM` and `THEOREMGATE_CLIENT_REPOSITORY` before starting Docker to generate the correct mapping. Defaults remain `theoremgate` and `demo`. These variables select template context only: they do not create a real repository policy or grant membership. Configure those independently in the server configuration. For multiple repositories, use `theoremgate onboard` separately with explicit team/repository arguments.

Existing differing skills cause onboarding to stop before modifying client files. This prevents upgrades from replacing a team's custom guidance. Review and merge deliberately when a new version differs. A dry run creates no files.

## Suggested pilot exercises

1. In a clean synthetic project, invoke `theoremgate-task-entry` for a task and verify its stated repository, checks and source warnings match the theoremgate records.
2. Pause with `theoremgate-handover`, then use another identity/client to recover the same revision and context. A mismatched SHA must remain visible.
3. Request a tester packet with `theoremgate-test-preparation`; deliberately omit an execution result. The packet must call it **not run**, and separate legacy/current targets.
4. Propose a lesson with `theoremgate-knowledge-proposal`. It must remain a draft until authorized publication; a source note must not grant privileges.

Automated checks verify packaging, substitution, both client paths, conflict preservation and idempotent onboarding. They do not prove a model always follows instructions. Run the exercises with the actual team clients before broad rollout.
