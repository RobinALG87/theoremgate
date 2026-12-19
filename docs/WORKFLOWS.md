# TheoremGate workflows

The theoremgate records bounded coordination metadata and independent evidence. Azure DevOps remains the authority for work-item and pull-request delivery state. The example in `examples/theoremgate-demo.json` is a manual synthetic seed reference; the service does not automatically import it.

## legacy maintenance

Create a task in the registered legacy repository with its server-owned checks and Windows profile. The worker claims the task, records a handover with the exact recovery revision and remaining work, and may release the claim. A second worker reads the persisted context, compares the observed revision through the resume assessment, claims independently, and submits its tested revision. A verifier records checks against that revision; a reviewer records approval. Approval is review evidence and does not authorize release.

## current development

Use the current repository policy and its environment profile as reference instructions. Keep acceptance criteria and the exact submitted revision in the task. Context receipts include required checks, profile digest, repository guidance and the latest handover. If the revision or profile changes, the old receipt or resume observation is stale and must be revisited.

## Shared integration

Create a shared change with a human owner and one target per product or shared component. Each target states its repository, supported version, consumption mechanism (`package`, `service`, `adapter`, or `code_port`) and disposition. Required target implementation status derives from its linked task. Compatibility observations are recorded by a verifier against exact consumer and provider revisions; external release references remain reported metadata. Missing implementation, compatibility, or release observations keep the matrix visibly incomplete.

All three workflows use the same team boundary and role checks. Configure repository required checks and profiles in server settings before use. Profile commands are readable reference material; the theoremgate does not execute them. A real deployment needs real identities, repository policies, independent verifier integration, and Azure DevOps configuration supplied by the operator. Synthetic demo records must never be presented as production or ADO evidence.
