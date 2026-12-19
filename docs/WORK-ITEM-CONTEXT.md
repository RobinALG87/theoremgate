# Azure DevOps work-item context

The work-item context projection is a bounded, read-only cache keyed by `(team, task_id)`. A task must contain exactly one `work_item` link. Refresh is available to workers and administrators; team members may read the cached projection.

Refresh validates the configured Azure DevOps cloud organization and project, parses the task link, and constructs the API URL itself. It accepts only the two supported Azure DevOps cloud URL forms and the exact `/<project>/_workitems/edit/<positive-id>` path. Userinfo, ports, queries, fragments, encoded separators, alternate projects, redirects, and on-premises hosts are rejected before transport use. The supplied task link is never used as a network destination.

The API request uses the fixed work-items endpoint with `api-version=7.1`, the three required fields, a bounded timeout, and a bounded response stream. Only the positive ID, revision, title, state, configured project, canonical URL, timestamps, freshness, and safe error classification are persisted. Response descriptions, identities, attachments, unexpected fields, credentials, and raw bodies are discarded.

After I/O, the task is reread in a write transaction. A changed link discards the result. Revisions are monotonic per canonical source: an older response cannot replace newer data, while a conflicting same-revision response is reported as inconsistent. A failed request retains the last good projection as stale, and request sequencing prevents a late failure from replacing a newer success. The SQLite row is initialized by `AdoContextService` and survives service restart.

The service has no live Azure DevOps dependency in tests; all HTTP calls use injected `httpx` transports with synthetic credentials.
