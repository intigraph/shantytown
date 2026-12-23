# Automatic work refill

The fleet-owner `st fleet tend` sweep sends unassigned ready work through normal
`st go` dispatch when an observed feedable worker or lead has no workable owned
queue. A plate containing only externally blocked work can receive another
eligible item. Existing owned ready or active work stays with the haul path.

Selection uses declared priority and rank. Exact tracker reads, current hold,
governor, capacity, runtime, ownership and delivery checks still decide each
dispatch. Claude may author ordinary work; design and important Quipu-code labels
express preferences. Reviews remain Codex-only. The ranker appends preference
labels to declared design and Quipu-code work without replacing other labels.

Only the existing fleet-owner sweep performs refill. Known local capacity can
continue when a peer census fails, but coverage is reported as unknown. No new
daemon, schedule or peer feeder is started.

When no members are free and no dispatch intents are pending, refill returns
before reading the candidate board. The tick explicitly records
`skipped: no-free-members` and logs that board/lane metrics were skipped.
It clears old queue/lane observations and omits the owned-queue idle metric;
`st_refill_observation_known` remains zero because no board was observed.
Pending intents still take the existing observation path even with no free
members. Ranking proposals and dispatch reconciliation run as before.

## Uncertain outcomes

`refill/state.json` reserves a worker and item before a dispatch. An indeterminate
result retains that reservation across ticks; another worker cannot receive the
same item. The ordinary tracker, delivery custody and turn receipts must be
reconciled before an operator resolves that reservation.
`refill/observations.jsonl` retains natural observations.

Two kinds of reservation cannot resolve, so the next tick drops them:

- The worker is stopped by an operator or retired
  (`abandoned: operator-stopped` or `abandoned: retired`).
- The reservation is 24 hours old (`abandoned: expired`).

Each drop appends one journal line with the original reservation. It does not
claim that the message was delivered or lost. The item becomes a candidate again
only if the board still lists it as unassigned ready work, and normal dispatch
re-reads it before any send. Reconcile a delivery you can prove within the 24 hours.

Stopped and retired workers are never refill candidates or named in the alert.

### Reconcile a recorded Codex delivery

When an operator has proved that an uncertain dispatch reached the recipient,
the installed module can qualify that existing receipt without another send:

```sh
python -m shantytown.refill_reconcile --root /path/to/deployment --receipt receipt.json
# Only after the read-only result is qualified:
python -m shantytown.refill_reconcile --root /path/to/deployment --receipt receipt.json --apply
```

Use the deployment's normally installed interpreter and source. This is an
explicit reconciliation operation, not a new scheduler or a forced tend tick.
Native metadata and the target receipt remain limited to 2 MiB each. Unrelated
preceding events are skipped in bounded chunks, preserving physical line numbers;
the archive and traversal remain limited to 256 MiB.

Copy the reservation's `item` and use its `at` value for `pending_at`.
Include the served `lane` (`now`, `next` or `later`) exactly as recorded.
Omit `lane` only for a legacy reservation without one. Reconcile refuses a
missing, extra or different lane and leaves the reservation in place.

```json
{
  "version": 1,
  "worker": "worker",
  "item": "work-1",
  "pending_at": 1000,
  "lane": "next",
  "custody": "send-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "history": "rollout-session-id.jsonl",
  "line": 2,
  "event_sha256": "SHA256_OF_THE_COMPLETE_ORIGINAL_JSONL_LINE_INCLUDING_NEWLINE"
}
```

The operator reads these values from the existing reservation, delivery custody
and normal archived harness history. The example hash is a placeholder, not an
admissible receipt. The module reads only `history/<worker>/<history>` beneath
that deployment. It binds the card's Codex harness, pane and workspace, native
session ID, exact dispatch item and serve footer, reservation/send/receive times,
and the complete accepted **user** message. A quotation, compaction summary,
assistant message, wrong hash, conflicting audit or changed reservation refuses.
Other harnesses have no implicit compatibility fallback.

Apply takes the existing refill lock followed by the normal composer-custody
lock. Only custody still in its uncertain `unknown` or `queued` state qualifies.
Apply durably appends a prepared audit with that original custody and
reservation before recording the proven delivery and removing only its matching
reservation. `refill/reconciliations.jsonl` remains append-only. The original
observation journal and other workers' reservations remain unchanged. Repeating
the same receipt is idempotent; an interrupted operation resumes only against
its matching prepared audit and original evidence. It never clears a new
reservation for the same worker. A truncated audit refuses rather than resetting.

Reconciliation does not change observation timestamps, coverage, errors or
waiting records, and cannot certify scheduled health. Retain the source revision,
receipt, audit and rollback. After normal source qualification and installation,
read back the exact reconciliation, then observe the original scheduled publisher
and tend cadence for pending count and known coverage. A surviving read error
keeps coverage unknown. Do not manufacture a new acceptance epoch or invoke a
tick to clear it. Rollback reverts source through the normal lane and preserves
the audit and proven delivered state; it does not re-add a delivered reservation
or replay its message.

The existing changed-digest administrator alert reports unknown coverage,
refused or uncertain dispatches, exhausted observation budgets and owned queues
that remain idle for 15 minutes. It does not repeatedly type the same alert.
Each idle owner has its own digest, so a change in one member does not repeat the
alert for another. That digest clears when a complete observation no longer shows
the owner idle with its own work; an unreachable peer does not clear it.

Composer recovery runs locally before optional board observations. It clears
only an exact retained failed/superseded machine body in its original known
Codex session, while idle. Every editing key rechecks ownership and framing.
Foreign drafts, busy panes, mismatched sessions and ambiguous custody stay
untouched. Clearing text does not acknowledge an alert or submit a message.

Explicit `st fleet tend --unretire NAME` can find an already-retired identity.
It retracts only the exact `crewStatus` literal and verifies the restored role,
host and reporting relationship. It does not create, reparent or launch an
identity as part of restoration. Ordinary registry reads still exclude retired
members.

## Scheduled acceptance

The existing governor publisher exports `st_refill_observation_known`, the last
observation timestamp, pending count and age, and
`st_refill_owned_queue_idle_seconds`. The last metric measures observed idleness
with an owned queue; it does **not** assert that a governor admits that work.
Missing, stale or incomplete observations are unknown, never a zero-idle proof.
Active occupancy reads only scheduling metadata; retained notes do not affect
collection. Quiet-wait consumers retain their separate bounded note checks.

After installation, retain the executing revision, rollback revision, original
tend cadence and first successful scheduled observation. Verify one ordinary
dispatch and one unchanged alert-dedup tick, then keep acceptance open for a
continuous 24 hours. Inspect the observation journal and normal dispatch audit:
each observed idle member with an eligible candidate must receive normal dispatch
within 15 minutes; investigate any eligible interval over 30 minutes. Join
owned-queue waits to haul/governor evidence before calling them eligible.
Unknown intervals or absent peers cannot satisfy the all-crew acceptance claim.
Do not backfill, reset an epoch or invoke a synthetic tick to certify the window.

Rollback is an ordinary source revert followed by normal projection. Preserve
pending dispatch custody and the journal across rollback.

## Stored-query order in the tend log

When the deployment enables `SHANTY_BACKLOG_PICKUP=1`, the fleet-owner ranking
sweep also observes `seeds_work_rank_v2`. The default remains OFF. Publish the
reviewed query and qualify its registry readback before enabling the consumer.
This observer does not claim, dispatch, reassign, close, defer or reprioritize
work, and does not change the administrator's P0 notification text or key.

It reuses the existing complete READY snapshot and that same Seeds adapter's
cached store proof. The named-query endpoint must match the proven tracker
endpoint. At most once per five minutes, it reads up to 64 ordinary unowned READY
IDs with a two-second deadline. Declared priority and existing plate metadata
select the deterministic window; the stored query chooses the displayed order.
The log labels the selected/eligible counts and says when other IDs were omitted.
It does not present a bounded window as the global board order.

### Refill consumes that order (aegis-nwh)

A successful observation writes its validated ID order to
`notify/backlog_rank_order.json`; every other attempt outcome (timeout,
coverage or witness mismatch, wrong store, empty scope) removes that file. On
each tick, auto-refill reads the order. It skips the order if the file is
absent, malformed, from the future or older than three attempt intervals
(15 minutes). Otherwise it reorders its candidates: IDs in the ranked window
come first in query order, and every other candidate keeps today's
priority/rank order after them, so the bounded window never starves the tail.
The lane split keeps Stiwi's ruling. Inside Next, laned items still come
before unlaned ones and each group follows the query order. Now and Later stay
oldest-first, and the query order only breaks ties there. If no order can be
consumed, refill uses today's order exactly; this path never produces an empty
candidate list. The order is order only. Preview and normal dispatch still
re-read and gate every item.

The tick logs `auto-refill order: <source>; consumed head ...` (or `today's
priority order`). `refill/state.json` records the same source as `split.rank`.

Every returned ID must be covered exactly once, match the observed scheduling
metadata and sampled clock, and carry a positive native revision. The lean
snapshot has no revision witness: this is an observation, never CAS or admission
evidence. Native operations, active/owned/held work, ASK records and inbox
pointers are excluded by the existing custody filters. Changed, missing,
malformed or failed answers remain UNKNOWN without a fallback order or retry.
The local `notify/backlog_rank_attempt.json` records attempts, not successful
acceptance; a failed attempt waits for the next five-minute interval too.

[The isolated before/after recording](https://github.com/intigraph/shantytown/blob/main/docs/demos/backlog-tend-rank/README.md) shows
the existing ranking sweep consuming a fixture graph order while sending no
notifications or tracker writes. Live query delivery and installed acceptance
remain separate from that source demonstration.

### Release terminal composer custody when native work is unheld

An `orphaned` composer belongs to an ended session or a positively changed
runtime within the same tmux session. Unknown runtime identities leave custody
pending, and orphaning preserves the durable notice without resending its body
across generations. A `dequeued` composer may
have submitted **or discarded** its queued text. Neither state proves delivery.
A separate explicit operator operation can release its refill reservation when
a fresh exact read of the deployment's native tracker proves the item is
unassigned (`open`, `deferred`, or `blocked`) or `closed`:

```sh
python -m shantytown.refill_terminal_reconcile --root /path/to/deployment --receipt terminal.json
# Separate runtime authorization is required before --apply in a governed deployment.
python -m shantytown.refill_terminal_reconcile --root /path/to/deployment --receipt terminal.json --apply
```

The receipt has exactly these fields. Copy the entire existing reservation;
include `lane` only when the original reservation includes it. Compute the hash
from the complete existing custody file bytes, without rewriting that file.

```json
{
  "version": 1,
  "worker": "worker",
  "item": "work-1",
  "pending": {"item": "work-1", "at": 1000, "lane": "next"},
  "custody": "send-bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "custody_sha256": "SHA256_OF_EXISTING_CUSTODY_FILE_BYTES"
}
```

The default is read-only. The custody must retain a recorded durable pointer,
exact original item/recipient serve footer and valid reservation/send time
ordering. The command uses the configured native tracker adapter, not a supplied
JSON ownership assertion or a fallback store. Missing, incomplete or failed
native reads refuse. A stopped or absent recipient needs no replacement identity
or launch: only the native work ownership decides release. A stop stamp cannot
override an assigned open item. A live recipient still holding the item refuses;
a live recipient whose item is unassigned can qualify.

Apply uses the same refill-then-composer lock order, rechecks native ownership
and revision before release, and appends prepared/completed records to
`refill/terminal-reconciliations.jsonl`. It preserves the complete original
reservation, custody and native ownership evidence in that private audit. A
changed lane, reservation, custody hash, native revision, or conflicting audit
refuses. Reads of a remote tracker and the local file replacement are not one
cross-store transaction; the operation performs no tracker ownership write.
An interrupted release can resume only with the same receipt and unchanged
native evidence. A new reservation is never cleared by an old receipt.

The custody file and its pointer remain unchanged, including its terminal state;
output explicitly retains `delivery: UNKNOWN`. No receipt is relabelled as
delivered, acknowledged, or executed. The operation never sends, claims, ticks,
changes observations, resets an acceptance epoch, or certifies known coverage.
Runtime authorization, scheduled acceptance and ordinary source rollback remain
separate. Preserve the audit on rollback; never recreate the old reservation
or replay its message.
