# Context receipts

The context compiler creates a deterministic reference package for one task. It
does not read product source, create a checkout, grant a lease, verify a
revision, review work, or authorise a release.

The package records the task's base revision, acceptance criteria and required
checks; server-owned guidance and definition of done; the effective environment
profile and its digest; active catalog components and dependencies; applicable
published knowledge; and the most recent handover reference. Mandatory material
is always retained. Knowledge is selected in this order: an explicit active
catalog knowledge link, exact repository applicability, then legacy published
records. A title match alone never makes a record applicable.

`context(..., persist=true)` stores an immutable receipt in SQLite. Compilation
and the optional insert use one transaction. Receipt persistence does not change
the task. History returns metadata only. A receipt has a SHA-256 digest of its
recorded content; receipt IDs, timestamps and current stale warnings are outside
that digest. The separate semantic signature used by resume ignores task version,
leases, priority, review state and handover-only changes, while still detecting a
changed base revision, acceptance criteria, checks, profile, component or
knowledge source.

The compiler has a 48,000-character canonical-JSON budget. It reports the unit,
the limit, and the full count of omitted optional records, with the first 32 IDs
and an overflow count. If mandatory material alone cannot fit, it returns
`context_budget_exceeded`; it never drops mandatory instructions. Source scans
are capped and report a cap warning.

Explicit catalog links are deduplicated and capped at 200 before the compiler
queries knowledge through a bound JSON array, so a large component graph cannot
exceed source-enumeration or response-size limits. `source_omissions` reports the omitted count, up to 32
omitted IDs and an overflow count. A `provenance: null` record is treated as a
legacy record and carries the same legacy warning as a missing provenance field.
An explicit catalog link to a draft, archived or inaccessible record is not
selected and is reported as unavailable.

Receipt reads recheck current source status, visibility, version and digest in a
single read snapshot. Withdrawn or changed knowledge is returned as a redacted
reference without its stored content. Changed or withdrawn catalog components are
also marked redacted. The response keeps `recorded_digest` and declares
`redacted: true`, so callers can distinguish the safe current response from the
original hashed receipt.

`resume` is an assessment only. It uses the current handover's `context_id`,
compares the caller-supplied full revision to that handover, checks the receipt's
semantic signature and sources, and requires an environment digest. It returns a
next action and recovery URL but never claims work or treats the supplied revision
as checkout evidence.

A saved receipt also exposes the current handover metadata when it is read. If a
later handover supersedes the receipt's recorded recovery reference, the read
adds `recovery_reference_changed`. Creating the first handover from a receipt
does not produce that warning.

When the Azure DevOps work-item cache is configured, the compiler reads its
already-recorded projection on the same SQLite snapshot as the task. It never
refreshes or calls Azure DevOps while compiling. The projection is accepted only
when its canonical work-item URL still matches exactly one current task link;
its revision and state are semantic inputs, while observation timestamps are
not.

`context_markdown(packet)` exports a packet as plain Markdown for a human
handover. Curated knowledge text is block-quoted and HTML-significant characters
are escaped. The export contains reference material only and does not create a
claim, verification record, review or release authorisation.
