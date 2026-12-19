# Shared changes

A shared change is team-scoped delivery metadata for work that reaches one or more
legacy, current, or shared targets. It stores no product source and never authorises a
release.

`DeliveryService` composes a `TheoremGateService` and exposes `changes`, `change_get`,
`change_history`, `change_save`, and verifier/admin-only `record_compatibility`.
Every write uses an optimistic version. Targets are limited to registered
repositories, use a deterministic `product:repository:supported_version` key, and
may state `required`, `not_applicable`, or `deferred`. A non-required target needs
a reason; a required target may be unlinked, in which case it remains incomplete.

The matrix derives implementation readiness from a linked task's approved state
and nonempty acceptance criteria; clients cannot supply evidence, verification,
deployment, or release flags. An approved task without recorded acceptance stays
outstanding and reports the explicit `acceptance_missing` target issue. The theoremgate
does not evaluate acceptance text itself: human review remains responsible for
that judgement.
Compatibility readiness means the latest recorded, applicable consumer/provider
revision pair passed. It is not a claim of universal compatibility. A proof binds
the target configuration plus the linked task's revision, current attempt number,
checks, and acceptance criteria. Later failed observations override earlier passed
observations; obsolete proofs remain visible as stale history.

`release_reference` is an HTTPS metadata reference only. The matrix labels it
`reported` or `unknown`; it never infers deployment. `release_authorized` is always
`false`.
