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


## Recruitment profiles

The same opt-in selects AgentType recruitment defaults through `job_profiles.py`.
With `SHANTY_JOB_DEFINITIONS=quipu`, set `SHANTY_JOB_DEFINITIONS_FILE` to the
Camayoc jobs pack's `jobs.ttl`, or leave it unset to query Quipu using the
configured Quipu client. All four `st:task`, `st:review`, `st:merge` and
`st:triage` records must supply singleton identifier, harness, turnBudget,
lifetimeSeconds, capabilityProfile and verdictShape fields. Verdicts come from
the shape's `sh:in` list. Missing, ambiguous, oversized or malformed profiles
refuse; unknown kinds never default to task. File input is bounded to 256 KiB;
Quipu queries request at most 257 rows and refuse above 256.

Pack defaults apply below explicit operator settings: request harness,
`ephemeral.harness_by_job`, global lifetime/turn bounds, per-kind limits and
repository limits retain their authority. A global bound explicitly set to its
class default still overrides the pack. The resolved AgentType is copied into
the launch ledger; report validation uses that binding, not a fresh pack read.
The capability profile is a descriptive reference and grants no permissions.
Operator JobSpec verdicts can narrow the bound verdict set. The shared pack
shape predates triage's `diagnosed` result, so triage explicitly adds that word,
including when the operator narrows its verdicts. Protected UID mailboxes carry
bounded verdict words; the controller validates them against the launch ledger.

Default `local` mode reads neither a file nor Quipu for recruitment and retains
the existing harnesses, bounds and verdict behavior. Reason-to-kind bindings
remain in `pr_events.JOB_REASONS`; moving them requires the separate Chaski
config release and recruitment vocabulary. This reader neither publishes a
second AgentType projection nor parses lifecycle states or transitions.

`rdflib` is a runtime dependency for parsing the producer's Turtle pack and RDF
lists. Lifecycle definitions continue through the existing Shuttle reader,
including when recruitment defaults come from a file. No production flag or
pack installation is changed by adding the reader.
