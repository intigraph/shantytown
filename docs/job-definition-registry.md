# Quipu job definitions

`SHANTY_JOB_DEFINITIONS=quipu` is an explicit, separately admitted cutover.
The default `local` mode preserves the pre-cutover task/review definitions in
`job_run_compat.py`; it performs no registry reads. An unknown mode refuses.
A failed Quipu read never falls back to that compatibility module.

In Quipu mode, `job_definitions.resolve` reads the code-change lifecycle and
per-ephemeral task/review variants through `shuttle definition`. Identity and
canonical SHA-256 are checked before a signer is called. The registered signer passes both
`--version` and `--digest` to `shuttle start`. Shuttle checks the published
content again and stores the pin in its start event. A refusal ends the start
attempt even if a local workflow has the same name. A job ledger records
the digest/version and re-resolves the same pin before each step. Missing,
ambiguous, changed, oversized, timed-out or unavailable definitions refuse and
leave an explicit error. Output and execution time of the resolver are bounded.
Old unpinned ledger records refuse in Quipu mode; their pin is never inferred.

The definitions live in the governed Quipu registry. Files under
`tests/fixtures/job-definitions/` are offline transport fixtures only. The
published source definitions and proposed admission shapes are in Shuttle's
phase-one source change. Publication, exact-shape acceptance, graph enrollment
and a scoped writer grant precede any production cutover.

The code-change definition is available through the same resolver. In the
default `local` mode `job_run_compat.CODE_CHANGE` holds the same content.

## One code-change run per PR

`shantytown/code_change.py` keeps one Shuttle run of `st-code-change-v1` per
(repository, PR). The run name comes from the PR, so a second job on the same PR
joins the existing run instead of starting another one. Each job signs only the
steps it observed:

| Step | Who signs it | When |
| --- | --- | --- |
| `open-pr` | the task job | the supervisor verifies its publication receipt against the forge |
| `ci-passed` | the first job that sees complete green CI at its exact head | the review report or the merge gate |
| `classify-risk`, `require-review` or `no-review` | the review job | from Quipu's `repo_review_mode`: no fact means non-author, an unreadable query refuses |
| `review` then `approve`, `modify` or `reject` | the review job | `approve` only when its enqueue action actually queued or armed the PR |
| `enqueue`, `merge` | the merge job (or a review job that read the PR back as merged) | after the merge outcome is read back |

`deploy` and `verify` are left for the deployment driver, so the run stays open
at `merged`. A step the definition does not allow from the current state is
refused before any signer is asked. The refusal is recorded on the per-PR ledger
(`ephemeral/code-change/<run>.json`) and on the job's `code_change` entry. The
job's own run records the code-change run under `wasInformedBy`. Recording never
blocks a job. With `SHANTY_JOB_RUNS=none` nothing is recorded.

Broker start/client integration is separate. Existing `RegisteredKeySigner` is unchanged; this phase does not add
a key path, inject a key, register a verifier, or change signature messages.
The st ledger pin is record data; it is not cryptographically bound by v1 and
the existing compatibility signer does not turn it into a broker attestation.
The broker consumer and phase-two signature binding must address that gap.

Rollback selects compatibility mode only through the same owner-approved
configuration path; retain pinned ledgers and refusal evidence. Do not rewrite
pins or substitute a local definition to make a failed remote check pass.


## Recruitment profiles

The same opt-in selects AgentType recruitment defaults through `job_profiles.py`.
The generalized `agent_types.read` query is shared by recruitment and projection
read-back. Each of the four supported kinds must provide singleton harness,
turnBudget, lifetimeSeconds, capabilityProfile and verdictShape fields. The
recruitment query selects its exact `st:<kind>` identity inside the pack's
`urn:camayoc:jobs-source` named graph; verdicts come from `sh:in` in that same
graph. Records in the default graph or other named graphs cannot substitute
for a missing pack. Projection read-back retains its existing scope.
Missing, ambiguous, oversized or malformed replies refuse. Unknown kinds never
default to task. Queries request at most 257 rows and refuse above 256.
There is no offline pack reader or runtime RDF parsing dependency.

Registry defaults apply below explicit request harness, operator harness settings,
global bounds, per-kind limits and repository limits. An explicit global value
equal to the class default still overrides registry defaults. The resolved profile
is copied into the launch ledger; reports use that binding rather than a fresh
registry read. Capability references grant no permissions. JobSpec verdicts
narrow the bound verdict set without exceptions for triage.

`diagnosed` is accepted only if the triage shape declares it. The ledger writer
is `ephemeral.record_result` (`rec["result"] = {"verdict": verdict, ...}`), and
`ephemeral.report_head` renders that stored word. Neither function infers a
triage result from the job kind. Tests record a shape-declared `diagnosed`
through that writer and verify the reported ledger word.

Default local mode preserves existing harnesses, bounds, verdicts and routing.
Reason bindings remain in `pr_events.JOB_REASONS` pending the separately owned
Chaski vocabulary/configuration release. Lifecycle resolution still uses Shuttle.
This change does not install a pack, publish AgentTypes or change production flags.
