# Quipu job definitions

`SHANTY_JOB_DEFINITIONS=quipu` is an explicit, separately admitted cutover.
The default `local` mode preserves the pre-cutover task/review definitions in
`job_run_compat.py`; it performs no registry reads. An unknown mode refuses.
A failed Quipu read never falls back to that compatibility module.

In Quipu mode, `job_definitions.resolve` reads the code-change lifecycle and
per-ephemeral task/review variants through `shuttle definition`. Identity and
canonical SHA-256 are checked before a signer is called. A job ledger records
the digest/version and re-resolves the same pin before each step. Missing,
ambiguous, changed, oversized, timed-out or unavailable definitions refuse and
leave an explicit error. Output and execution time of the resolver are bounded.
Old unpinned ledger records refuse in Quipu mode; their pin is never inferred.

The definitions live in the governed Quipu registry. Files under
`tests/fixtures/job-definitions/` are offline transport fixtures only. The
published source definitions and proposed admission shapes are in Shuttle's
phase-one source change. Publication, exact-shape acceptance, graph enrollment
and a scoped writer grant precede any production cutover.

The code-change definition is available through the same resolver; this change
does not run its policy query or drive it. Broker start/client integration is
separate. Existing `RegisteredKeySigner` is unchanged; this phase does not add
a key path, inject a key, register a verifier, or change signature messages.
The st ledger pin is record data; it is not cryptographically bound by v1 and
the existing compatibility signer does not turn it into a broker attestation.
The broker consumer and phase-two signature binding must address that gap.

Rollback selects compatibility mode only through the same owner-approved
configuration path; retain pinned ledgers and refusal evidence. Do not rewrite
pins or substitute a local definition to make a failed remote check pass.
