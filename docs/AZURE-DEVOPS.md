# Azure DevOps integration

Example Org delivers through Azure DevOps, not GitHub. Version 0.3 closes the loop between a theoremgate task and the pull request, work item and pipeline run that carry it, without the theoremgate ever holding write access to the repository itself.

This page describes what the theoremgate's own code does. It does not grant the theoremgate (or any AI worker) permission to run live commands against your Azure DevOps organisation — that remains a human, or a separately governed automation, using its own credentials. If an operator or agent in this repository ever needs to call the `azure-devops` MCP server or the `az devops`/`az repos`/`az pipelines`/`az boards` CLI directly against a real organisation, this project's `azure-devops-safety` skill governs that and must be followed; it is unrelated to the theoremgate code described here.

## What is implemented

### Outbound: PR status posting

When a task's evidence is recorded or a reviewer decides, the theoremgate posts a [pull request status](https://learn.microsoft.com/en-us/rest/api/azure/devops/git/pull-request-statuses/create) to every `pull_request` link on the task:

| Task state | PR status |
|---|---|
| `ready_for_review` | `succeeded` |
| `approved` | `succeeded` |
| `blocked` | `failed` |

The request is `POST {organization_url}/{project}/_apis/git/repositories/{repository}/pullRequests/{id}/statuses?api-version=7.1` with Basic auth (`:` + PAT, base64-encoded), from a background thread, best effort, exactly like the existing Slack notifier — a failed post never affects the stored task. The repository name and pull request ID are parsed directly from the link's URL (`.../\_git/{repo}/pullrequest/{id}`); Azure DevOps accepts a repository name in that position, so no separate lookup call is needed. A link is used only when its host and path prefix match the configured `organization_url` followed by exactly the configured project (case-insensitive); links to any other host, organization or project never receive a status.

Configure it once, for one organisation and project, under `integrations.azure_devops` (see [CONFIGURATION.md](CONFIGURATION.md#integrations)). Today's implementation supports a single organisation/project; teams spanning more than one should track that as a roadmap item.

### Inbound: the service hook receiver

`POST /connectors/azure-devops/hooks` accepts Azure DevOps [service hook](https://learn.microsoft.com/en-us/azure/devops/service-hooks/events) deliveries for `git.pullrequest.created` and `git.pullrequest.updated`. It is protected by a shared secret configured as a **custom HTTP header** on the webhook subscription (Project settings → Service Hooks → Web Hooks → HTTP headers), checked against `integrations.azure_devops.service_hook_secret`. Events whose `resource.repository.project.name` is missing or differs from the configured project are ignored. On a matching event it looks up any theoremgate task, in any team, whose `pull_request` link points at that repository and PR in the configured organization and project, and immediately posts an acknowledging `pending` status back — visible proof to the PR author that the theoremgate is watching it.

This receiver does not create, modify or verify tasks from the webhook payload. It only closes the loop of "the theoremgate knows this PR exists."

### Commit provenance: the `Assisted-by:` trailer

Following the trailer convention several open-source projects (Linux kernel, Apache, LLVM) have converged on, the verifier now enforces:

- A commit **claimed by an agent identity** must carry a line starting with `Assisted-by:` in its message.
- That same commit must **never** carry a line starting with `Signed-off-by:` — only a human accepts a change into the codebase; the tool discloses itself, it does not sign off on itself.
- A commit claimed by a **human** identity is never inspected for either trailer.

A violation fails every required check for that submission with a `commit policy:` detail, exactly like a dirty checkout does — the task becomes `blocked`, not silently accepted. Add the trailer in the agent's commit, for example:

```
Fix export race condition

Assisted-by: claude-code:claude-fable-5-1
```

### Pipeline verifier templates

`examples/azure-pipelines/` contains two minimal templates to consume with `extends:` after review:

| File | Fixed agent runtime |
|---|---|
| `verify-python.yml` | Python 3.12 on Ubuntu |
| `verify-dotnet9.yml` | .NET 9 and Python 3.12 on Windows |

Each checks out the exact submitted commit with `persistCredentials: false`, confirms that a reviewed TheoremGate verifier is already installed, and invokes `theoremgate-verify` with environment variables only. A protected `theoremgate-verifier` variable group supplies the URL, dedicated verifier token, and profile path. The profile must be operator-owned and outside the agent-editable checkout; its reviewed commands own build/test execution. The templates intentionally accept no caller-supplied profile or commands and do not download arbitrary packages.

Evidence is posted to TheoremGate, not to an artifact path that the runner does not create. Lock the template behind Azure DevOps's [Required template check](https://learn.microsoft.com/en-us/azure/devops/pipelines/security/templates) on the environment or service connection so it cannot be bypassed by editing the calling pipeline. Copy and review a new fixed-runtime template for other toolchains rather than exposing a callable command parameter.

## What is not implemented yet

These are real gaps, not oversights, and they are the next things to build:

- **PR status is not yet a required branch policy.** Registering `ai-verify-theoremgate` as a required [status check](https://learn.microsoft.com/en-us/azure/devops/repos/git/pr-status-policy) on `main`/release branches is an operator action in Azure DevOps, not something this repository does for you.
- **No two-way work item sync.** A task's `links` can point at a work item, but the theoremgate does not read or write Azure Boards state.
- **No signed attestation.** Evidence is posted to the theoremgate and to the PR as a status; signed in-toto attestation is not implemented.
- **Single organisation/project.** See above.

## Configuration

See [CONFIGURATION.md](CONFIGURATION.md#integrations) for the full `integrations.azure_devops` schema and [examples/config-full.json](../examples/config-full.json) for a complete example alongside the team registry and repository overrides.
