# Overdue and unlock reminders

Enable the reminder sweep in the deployment's reviewed configuration:

```toml
[overdue]
enabled = true
external_unlocks = false # opt in separately after the Seeds producer is installed
```

It runs within the existing `fleet tend` schedule, host-owner admission and
sweep budget. Dry-run tend does not send reminders. Other deployments remain
unchanged until enabled. The reader selects active due-bearing item fields,
not descriptions or retained import blobs, and refuses incomplete results.

Each recipient receives one digest for newly overdue work, followed by at most
one daily reminder for unchanged overdue episodes. Assigned items go to their
assignee; unassigned items go to the declared administrator. Unknown owners are
reported as unknown. Inbox pointers are excluded. Closing or re-dating an item
ends its overdue episode. The visible preview is bounded; the intent packet
retains complete membership in `notify/overdue.json`.

Delivery intent is persisted before sending. Stable inbox receipt markers
reconcile an indeterminate write without a second message. An absent receipt
never permits a resend after the persisted attempt fence; unknown attempts remain
pending for operator reconciliation. Unreadable board
results, corrupt ledgers and unknown receipts cannot authorize duplicate sends.
Overlapping passes hold one lock. A reminder asks the owner to close, re-rank,
or re-date with a reason; it does not change an item's state or bypass a gate.

## Shared unlock event input

`OverdueAlerter(..., events=reader, receipt=lookup, deliver=sender)` also consumes
an exact `Answer` of persistent readiness events:

```json
{"kind":"unlock","id":"example-1","episode":"generation-2","recipient":null}
```

The blocker producer owns condition evaluation and stable readiness generations.
The shared notifier owns routing, digesting, delivery, receipt reconciliation and
schedule. A null recipient uses the administrator. Unlock episodes send once,
not daily. Their receipts survive temporary event absence, so replay of an old
generation cannot notify again. A changed generation constitutes a new event.
The producer must retain events across polling boundaries; an unknown condition
must never be promoted to readiness. The current external producer wiring is a
separate integration, not a second notifier or a delivery acceptance claim.

Tests exercise a 112-item digest, daily cooldown, explicit inbox exclusion,
re-dating, committed-but-unknown writes, restart reconciliation, event replay and
unassigned unlock routing. These are isolated fixtures. Closure requires an
observed run and actual receipt from the original schedule after normal source
projection, using an approved overdue control item.

With `external_unlocks=true`, the same admitted sweep reconciles the selected
Seeds producer before reading persistent pending events. An uncertain reconcile
write leaves a retained fence and does not repeat the write automatically.
The sweep records the command exit code or exception class in `notify/unlock-reconcile.json` without
command arguments or credentials. A legacy unknown fence has no recorded
cause. Review the producer outcome and scheduler logs before operator recovery.
Pending events remain readable while fenced. A remote store proof failure
before reconciliation leaves the fence untouched.
Known overdue work can still notify when unlock evaluation is unknown.
If the due read fails or is incomplete, the sweep processes only pending unlock
events. It preserves overdue receipts and leaves mixed delivery attempts for
reconciliation after recovery. A confirmed lapse appears in the owner's anchor
or in administrator ranking when the owner is down. No
legacy/foreign backend is substituted.

On native remote boards a bounded read checks the main and ephemeral Seeds
event ledgers first. The sweep can skip both producer commands only when
every gate has a matching event for its lapse generation, every event has a
receipt and no external conditions remain. After store verification, a failed
schema check logs UNKNOWN and falls back to Seeds under the same write fence. An unobserved lapse, pending receipt or unsupported ledger
keeps the normal Seeds path. The projection cannot create a duty or ACK.

An open item may retain lapsed gates after it has been reopened. When all
gates lapsed by the event time, the sweep delivers a ready notice and uses
its verified receipt to acknowledge that generation. A blocked item with the
same gates still creates a re-check duty. Older holds for the open case are
read again once.

A pending unlock that matches neither case stays UNKNOWN with its ACK held.
The sweep retains that verdict in `notify/unlock-held.json` with the generation
and item revision. Later sweeps read revisions in one query per 50 items.
Changed revisions and new generations get exact reads in the same sweep.
An unchanged revision skips the exact read. A board-wide event list can
retire obsolete holds while a targeted reaction preserves unrelated holds.
Only a failed revision query rotates five exact reads, oldest first.
Failed reads and items with an active gate are not held.
Set `ST_UNLOCK_READ_HOLD=0` to read every pending item exactly on every sweep.
The held file can be deleted at any time; the next sweep reads the items again.

The sender extracts the actual inbox receipt ID and verifies that exact item,
recipient, inbox label and marker. If the known-ID read is unknown, the intent
retains that ID for exact reconciliation instead of scanning all inbox history.
After verification, the consumer acknowledges the producer event with that
receipt. An uncertain ACK reads the exact retained event; a matching receipt
confirms it, a conflict refuses, and a readable null permits only the identical
ACK. It never permits another notification. Source flags, projection and joint
scheduled acceptance remain separate from these fixture controls.

## Due dates at the decision boundary

`st anchor` and its session-start briefing replace the single plate caption with
**Top of your plate** (up to three active items in priority order) and
**Coming due** (overdue first, then due within three days, up to three).
The combined display has a hard 400-byte UTF-8 cap. A long identifier is never
cut into a different actionable item; display omissions are explicit.
The separate current-work line retains the existing custody/readiness selection.
The lists are advice and do not bypass blocked work or deadline gates.

Administrator cards see the fleet-wide lists and the eligible active-item count
without a due date. Inbox titles and inbox labels are excluded. Failed or capped
reads show UNKNOWN instead of an empty queue. Workers reuse their fresh plate
projection, so the view adds no network requests. Cold administrator reads use
the same finite, indexed SDK projection (candidate IDs, then bound scalar fields);
a complete packet is cached for 30 seconds. Descriptions and retained import
blobs are never hydrated for this view. Actual installed timing and a naturally
started session containing a due-soon item remain deployment acceptance checks.
