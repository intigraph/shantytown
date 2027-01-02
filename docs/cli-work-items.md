# Work items, gates and cost

The commands under `st work` that change an item, hold it behind a gate or account for what it cost. This page is part of [the CLI reference](cli.md).

## Reordering items in Now

On Seeds, use `st work item update ITEM --if-revision N --rank 3.5` to
change the rank of an item already in Now. The queue read must be complete
and within its caps. The update records the previous and new ranks in
`queue_reorder`. Moving an item into Now still requires an explicit rank,
`--quote`, `--urgent` and a `--requester` matching `SHANTY_QUEUE_REQUESTER`.
Those three flags apply only to entering Now: a reorder that passes any of them
is refused, not silently stripped.

## Editing labels and checking repository coverage

Read the item and confirm its repository before editing. For example, to
replace an exemption with a confirmed mapping in one guarded update, run
`st work item update ITEM --if-revision N --remove-label no-repo --add-label repo:owner/project`.
Repeat either flag for multiple labels. Use one label per flag. The command
preserves unrelated labels and checks the full label set on readback.
Use `--dry-run` to see the proposed labels.

Seeds and files guard the write with the revision read from the item when
you omit the token. A stale token or unsupported backend refuses the edit.
A label-only request already satisfied at the current revision writes nothing.
If the outcome is uncertain, inspect the item before trying again.

`st work triage --repo-labels FILE` reads a saved JSON array of at most 1,000
rows and 16 MiB, either directly or under the `issues` key. Supply a unique `id`, a `priority` from P0 to P4 and a
`labels` array per row. This mode makes no board or model calls. Counts cover
only the supplied sample. Missing repository labels include explicit
`no-repo` exemptions. The unclassified count excludes exemptions and conflicts,
and urgent means P0 or P1. Review the reported conflict IDs for malformed
or multiple repository labels or a repository alongside `no-repo`.

## Replacing work-item text

`st work item update ITEM --notes-file FILE` fills empty notes or verifies an
identical body. Seeds and br protect existing text from replacement. To replace
it deliberately, read back the item, preserve its evidence and use
`--notes-file FILE --replace-text`. The same option applies to
`--description-file`; it is refused without a text file. It affects only the
explicit update and does not weaken ordinary tracker or deferral writes.

For a blocked item on Seeds, `st work item show ITEM` also lists every gate
(`who`, `reason`, `recheck_at`, `state`) under `gates` and counts each ACTIVE
gate in `open_blockers` as `gate:<who>`. A lapsed gate is shown but does not
hold. When the gate ledger is not exact, `blockers_status` is `UNKNOWN`: an
empty `open_blockers` then means "none known", not "nothing holds it". The
tend blocked-item alarms apply the same rule. An item held by an active gate
is not paged as having no blocker. An unknown ledger is logged as UNKNOWN,
never paged as unblocked.

On Seeds, `st work item show ITEM` includes its `revision` (unknown backends
report null). The native exact-item display reads the typed version in its
existing bounded observation, without a second request. Malformed or contradictory
native tokens refuse; missing tokens remain unknown. Carry the token into the edit:
`st work item update ITEM --notes-file FILE --replace-text --if-revision N`.
The token is passed unchanged through any admission reread. A stale edit refuses
and retains Seeds' structured conflict metadata; it never refreshes the token or
retries the write. An indeterminate Seeds outcome also retains its operation
identity and readback metadata, rather than truncating it into a generic error.
Guarded Seeds failures emit JSON on stderr with exit 4 (conflict) or 8
(indeterminate); bearer strings remain redacted. The option refuses every
non-update verb before it can write.
Independent fields still share one item revision: explicitly
reread and rebase even when another writer changed a different field.
The files backend also checks revisions under the item lock. Other backends
refuse `--if-revision`.

The command writes once and verifies the exact new text. A timeout or failed
read-back can follow a committed write: inspect the item before deciding on any
retry. `--dry-run` performs no write, even with explicit replacement.

## Close failure diagnostics

A failed `st work item close` emits a structured `CLOSE_FAILED` error with the
actual tracker backend, child exit code, stdout and stderr. An observe warning
does not replace a later blocker refusal or a JSON reason on stdout. Each output
channel is bearer-redacted first. Outputs longer than 2,048 characters retain
the first 768 and last 1,280 characters, with an omission marker. A nonzero child
outcome remains unproven: read back the
item before deciding whether to retry. The command never retries or changes the
principal, blocker checks or close reason to get past a failure.

`st work item close` refuses, before any write, an item whose
`agent_context.deploy_admission` phase is not terminal (`drained` or
`cancelled`), and an item whose agent context cannot be parsed. Closing the
item does not release the admission, so CD would keep refusing on a
"competing INFLIGHT operation". `deploy_admission.py cancel` will not cancel a
closed item either. Cancel a never-begun `planned` operation, or resolve it,
before closing.

## Tracker result envelopes

`st work item show ITEM --result-json` and the corresponding update, comment,
close, rescope and ack operations opt into `tracker-result/v1`. Legacy output
is unchanged. Check the process status and `ok`; failed reads have null `data`,
never a successful empty board.

The envelope includes a per-invocation operation ID, task, known graph, phase,
mutation outcome, exit code, safe error category and reconciliation advice.
INPUT and precondition READ failures prove this invocation did not submit.
SUBMIT timeouts and READBACK failures preserve UNKNOWN. Verified operations
report COMMITTED, including already satisfied state; this does not promise a
new transaction. Dry runs have NOT_APPLICABLE mutation outcome. The operation
ID correlates diagnostics and does not replace native idempotence or CAS.

For `update --assignee ''`, an exact readback of either an empty string or null
verifies the cleared owner. An omitted native assignee field leaves the outcome
UNKNOWN. Other fields retain exact comparison. A nonempty
owner, failed submission or unreadable readback remains unproven; the command
never resubmits automatically.

Known SDK exit codes and categories survive wrapping. HTTP auth, policy and
timeout responses, missing input, malformed JSON, conflicts and indeterminate
commits remain distinct; unknown classifications remain UNKNOWN. Errors omit
raw server bodies, private arguments and credentials. Normal command admission
still applies; this option grants no authority or retry.

For ambiguous comments, the existing bounded exact readback can establish that
the original attempt landed; it never resubmits automatically. Missing or
unreadable evidence keeps UNKNOWN.

A non-null `recovery` preserves a recognized native write-operation witness,
provenance graph and exact item IDs. It excludes private field differences and
bodies. Use this persisted identity, when available, to reconcile the SDK write;
the new per-invocation operation ID is only a diagnostic correlation key.


Ready-work utilization counts and board triage exclude both `inbox:` and legacy
`mail:` title markers, including leading whitespace, using the plate message
predicate. An `inbox` label on a real work item does not exclude that work.
Native ready counts apply the title exclusion before fetching metadata, and
legacy ready-list utilization applies the same rule. Unreadable readiness
remains unknown rather than zero. Listing an inbox remains a pure read;
explicit ACK closes tracker pointers and the scheduled retention sweep retires
old pointers while preserving their records and verified related links.

## Request command attribution

Tracker reads declare a finite command source (`st-anchor`, `st-plate`,
`st-inbox`, `st-stop_policy`, `st-stop_event`, `st-haul`, `st-tend`,
`st-work`, or `st-other`) separately from the underlying SDK operation.
Nested stop hooks retain the outer command. These values contain no command
arguments or message text and are diagnostic declarations, not identities or
authorization. Server logging and reader coverage are required to use them in
a traffic census; sending the headers alone does not establish attribution.

## Technical gates and operator asks

`st work defer ITEM bead --reason 'resume_when: closed:TARGET' --dependency-reason 'Required API/schema/artifact from TARGET'` requires a one-line technical dependency. Queue order belongs on the plate. The target inherits the waiting item's priority before the item is deferred; an unconfirmed priority write stops without replaying it. An operator ask behind a lower-priority target requires the administrator's `--admin-reason`, recorded with the deferral. Dry runs write nothing.

Declare `repo: NAME` and/or `epic: ID` on separate notes lines. Different or unknown scopes flag the administrator through the existing natural tend pass. The pass follows at most eight gate links and performs at most 25 additional exact metadata reads; unreadable/truncated/cyclic chains retain UNKNOWN or a cycle finding and never release work based on those findings. Stall events are delivered once per chain until resolution, with a persistent delivery ledger. No additional timer is installed.

For an original operator ask, retain these notes using the normal exact item notes update:

```text
operator_quote: Exact requested work
operator_source: Original request reference
operator_ask_at: 2026-10-05T12:00:00Z
```

The field prefix is `[operator] notes_prefix` in `shantytown.toml`, which
defaults to the configured operator `name` (`operator`). A deployment whose items
already carry another prefix sets `notes_prefix` to it; notes under any other
prefix are not read as asks.

Use the original full UTC timestamp, never the item's creation/modification date. Optional `work_started_at: ...Z` records actual work start; an `in_progress` item also counts as started. After 72 hours without work the existing tend pass delivers one event to the administrator, then the human proxy on the next still-unstarted pass. Failed deliveries stay pending. A quote without complete time/source gets one provenance-UNKNOWN notice to the administrator, without an age claim. Historical unannotated prose is not a registered ask; preserve and annotate its original provenance to track it.

## Gate backstop digests and verdict cooldown

The existing natural `st fleet tend` pass sends at most one gate-backstop digest
per recipient per pass. The administrator receives the selected stalled chains and pending
operator asks together; a verified ask escalation to the human proxy remains a later pass.
The 12-event and metadata-read budgets remain in force. Pending events and ask
stages advance only after confirmed digest delivery; failed or indeterminate
sends retain pending state without retrying within that pass.

To record a verdict on the waiting item, retain its existing notes and add:

```text
gate_verdict: Keep this gate: required API is still pending
gate_verdict_by: admin
gate_verdict_at: 2026-10-13T22:00:00Z
```

These are declared item metadata, not authenticated actor identity. A nonempty
verdict attributed to the administrator (by card name) with a valid timestamp suppresses new gate-backstop
notifications for that item for 24 hours. Future, absent, invalid, or differently
attributed timestamps do not arm the cooldown. Pending delivery and prior ask
stages remain recorded; normal eligibility resumes when the cooldown expires.
The verdict does not release an item, rewrite priorities, or clear its gate.

## Quiet CI and installation waits

Keep a CI wait `in_progress` and record one exact event in the item's notes:
`resume_when: ci-terminal:github/example/project@<full commit SHA>` (see the [adapter selectors](migration/provider-neutral-config.md#adapter-identifiers)
for other forges), or `resume_when: installed:bobbin>=0.1.0`. This is an active
wait with no defer date. Haul selection also honors an exact CI marker on
ready work. If a CI marker has a `defer_until` backstop, the wait expires
at that time. A live ephemeral job of any kind independently holds the item
through teardown, as does a queued or claimed task ticket for it (the spawn
guard's source). The stop hook and the idle-haul sweep of `st fleet tend` use
the same filter: each reads the job ledger once per pass and logs each hold. An
owner whose only items are held this way counts as free: it is not woken or
paged for them, and it can get other work. A job record with an unknown state
holds only the item it names, logged as UNKNOWN: the item is not served, and its
owner does not count as free. A record with no readable item is logged and counted in
`st_haul_ledger_unreadable_total`, and other items proceed. An unlistable
ledger or queue, or an unreadable event observation, skips delivery. While the
ledger or the queue cannot be listed, the idle-haul sweep, automatic refill, the
stalled-lead notice and the coordinator's ready-work check hand out nothing and
call no owner free; the idle count is UNKNOWN with stage `jobs`. A Chaski CI event for the same
item, forge, repository and commit can release the wait directly if it was
observed strictly after the item's last update. If the timestamps tie,
the update time is missing or invalid, or no matching event is recorded,
haul selection checks the exact commit on the forge. Both the stop hook and the idle-haul sweep suppress
repeat delivery while the event is pending or its observation is UNKNOWN.
Terminal CI wakes the owner even when it failed or was cancelled; it does not
approve a merge. An unreadable observation keeps the wait quiet and logs UNKNOWN.
A lead can explicitly resume source work by removing/replacing the active marker;
retained history must not contain another active `resume_when:` marker.

The item remains visible as in-progress work to the board and governor. This
shape applies without guessing milestone labels or changing parent membership.
Ordinary `st work defer` still requires its existing event and backstop checks.
Open technical `blocks` edges also suppress native haul continuation; the next
fresh blocker observation restores eligibility after closure.

A started item also stays out of the haul while its Seeds gate waits for a
recheck time that has not come. The stop hook, `st fleet tend`, automatic refill
and the free list all apply this rule, the same one a context cycle uses, and
each writes one log line with the gate's holder, reason and recheck time. The
item returns to the haul when the recheck time passes. A gate that cannot be
read leaves its item out as well, logged as `gate state UNKNOWN`, like an
unreadable job record that names the item. A worker whose only started items are
gated counts as free. The gates come from the board read each caller already
makes; a transport whose rows carry no gate ledger is not judged here.

Overseer decisions use Seeds' `ask` item type. They carry `unblocks` (the linked
item or epic id), `default` (the fallback text), and `expires_at` (the decision
deadline). Create them with `sd create --type ask --unblocks ID --default TEXT
--expires-at RFC3339 TITLE`; list them explicitly with `sd list --type ask`.
They stay out of worker plates, hauls, capacity, reminders and ready counts even
without a legacy ASK title or decision label. Expiry records a deadline; it does
not execute the fallback. `st work item update ID --type ask --unblocks ID
--default TEXT --expires-at RFC3339` and exact item reads retain these fields.

## Per-bead costs

`st work cost <bead>` reads Camayoc's `session_usage/work_cost` retrieval method.
This command earns a separate slot because `--sync` publishes closure receipts
and metrics; `stats` remains an agent report. Counts are calculated only by
Camayoc, including response deduplication and compaction, and allocated using
paired session-local task declarations. Scope and UNKNOWN are shown explicitly.

Configure `<root>/cost.json` with `rig`, `tracker_repo`, `retrieve_script`,
`sources` (each has `agent`, `harness`, `path`) and a writable `metric_path`.
Optional `metrics_script` and `publish_script` point at Camayoc's installed
publication commands. Missing configuration returns UNKNOWN with exit 2.
No credentials belong in this JSON; the scheduled environment supplies them.

`st work cost --sync` serializes publication, writes absolute per-kind gauges, and
appends a content-addressed cost comment to closed items through the public
tracker CLI. A late flush creates a marked provisional revision. An indeterminate
comment write retains its exact body; two absent read-backs separated in time
are required before retry. A reopened item receives no closure comment.

The quantities are uncached input, cache-read input, cache-write input and output.
Reasoning is a subset of output. Unknown fields are omitted from metrics rather
than zeroed. Reconstructed allocations can decrease, so `st_bead_tokens_total`
is a gauge despite its requested name; do not apply `rate()` to it. The freshness
and coverage gauges must accompany any dashboard interpretation.

## Bounded active-session cost sampling

For a reviewed sampling population, set `sample_active_sources: true` in
`cost.json`. Only `st work cost --sync` rotates: one source per invocation, round-robin
by agent/session, requiring a live pane, a recent stats session and transcript
metadata matching that session and workspace. Display commands keep their
configured sources and never advance sampling. No capacity or token count is
inferred by source selection.

This population uses `cost-active-graph-state.*` and
`cost-active-rotation.json`, preserving the original pilot files. Both populations'
pending writes and request cooldowns block a new attempt. Camayoc's existing
snapshot/item/record/byte/request caps remain unchanged. A refused source advances
the rotation but is not manufactured into a sample.

After 20 distinct observed shapes, sync pauses publication and writes
`cost-active-review.json` with min/median/max dimensions. The normal producer
receipt publishes `review_due` on the twentieth observation. The report describes
the supplied session population, not proof of the fleet's tail distribution.
Completed-review ticks refresh native Camayoc status metrics without source or
graph access, so an intentional pause does not masquerade as a dead producer.
Completed sync ticks also refresh `st_bead_cost_sync_last_run_timestamp_seconds`
and `st_bead_cost_paused_for_review` (1 during review, 0 otherwise) through the
configured cost metrics publisher, including cooldown ticks. Review and cooldown
preserve cached cost gauges and their last-success timestamp; without a cached
sample, only heartbeat gauges are emitted. A failed push returns UNKNOWN.
Review must precede any new population or cap change.

`st work cost --review-window --json` describes the exact paused window without
running the parser or publisher. It shares the existing producer lock and binds
the samples, recorded source identities, snapshot ledger, cooldown and reviewed
budget envelope. Heartbeat timestamps do not change this identity. Missing,
ambiguous or changed evidence refuses acceptance.

After the actual resource reviewers accept that exact window, prepare a decision
JSON containing `schema_version: 1`, `window_sha256`, `decision: "accept"`,
`mode: "bounded-pilot"` (or explicitly reviewed `"bounded-continuous"`), `reviewer` and an `evidence_ref` to the ruling. The file
records the decision; it is not an authentication or authority grant.
`st work cost --accept-window SHA256 --decision-file FILE` validates and describes
the successor without changing state. Add `--execute` only through the normal
reviewed runtime path. A stale hash, busy lock, pending write, malformed decision,
symlink or existing preparation refuses; never delete a preparation to retry.

Execution archives the predecessor under `cost-review-generations/SHA256/`,
preserves the original files, lifetime counters, refusals, snapshot ledger and
cooldown, then atomically commits `cost-active-generation.json`. The successor
starts a new bounded audit window; no history is reset and no tokens are counted
or published by this operation. Caps and the default twenty-shape pause remain.
Pilot mode does **not** enable continuous publication. An explicit
`bounded-continuous` ruling instead authorizes subsequent in-envelope windows
under that same policy: the scheduler archives each completed 20-shape window
and advances a new generation under its existing lock. The inherited reviewer
and evidence reference identify the original policy, not a fresh human review.
Only the pointer-hashed manifest grants this mode; editing mutable budget history
cannot enable it. Every predecessor remains on disk, and the live rotation keeps
only the current window. Lifetime runs/maxima/refusals, cooldown, snapshot ledger
and uncertain-write guards remain intact. Camayoc still enforces one snapshot,
eight items, 1000 records and 4 MiB before networking. A completed window with an
out-of-envelope observation stays paused for explicit review. Source installation
alone never selects this policy or accepts a real pending window.

Read the review status after a
lost reply rather than replaying acceptance. A visible successor is evidence of
the transition, not evidence of a subsequent successful cost publication.
Before the first transition, source rollback can restore the previous release.
After a generation is selected, retain a generation-aware reader: older releases
ignore the pointer. Pause and reconcile publication through the normal operator
path before a rollback to such a release; never discard generation evidence.

Cost displays also report `cost_coverage`: completed and UNKNOWN-cost seed
counts, their share, the whole-session limit, and the cohort's scope. This
reuses the seed records already read for the command; it is not a board-wide
completed-seed census and adds no tracker queries. A missing or malformed
cohort remains UNKNOWN. A verified empty cohort has no percentage. Human
single-seed output prints the same limit and count/share.

Current policy accounts only for eligible whole sessions of at most eight
items. Oversized sources are refused, never estimated. Observed token groups
can still be useful partial evidence, but without an independent census across
every session and cycle they do not establish complete cost for a closed seed.
Partitioning is not enabled by this display change. Closure receipts and token
arithmetic retain their existing parser-owned contracts.

Active-source cost exposition carries the parser's agent, harness and session
identity in a comment, atomically with its counts. A compatible Camayoc metrics
publisher partitions token and coverage samples by rig/agent/harness/session,
while scheduler status remains at the rig level. Rotation then preserves other
sampled sessions, and a corrected session replaces only its own allocations.
Sum token gauges across session groups for a bead, for example
`sum by (rig, bead, model, harness, kind) (st_bead_tokens_total)`.
These are observed supplied-source totals, not guaranteed lifetime costs.
Each source retains its own last-success timestamp; heartbeat refresh does not
make its cached costs fresh. Install the source-aware publisher before enabling
the source marker. Graph publication and its existing caps are unaffected.
