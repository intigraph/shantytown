# Dispatch with per-agent mini-Quipus (design)

**Status: proposed integration.** Today dispatch and lifecycle readers use the
shared board. This page specifies the change; it enables no store or rollout.
It follows Quipu's M2 materialization contract and subsequent merge/retirement
contracts: a mini has a fresh file identity and epoch, an exact home cut,
explicit writable/reference members and pinned validation revisions. Reuse the
Quipu mini lifecycle adapter and Seeds mini backend; do not implement another
merge algorithm in Shantytown. Their versioned descriptor and receipt contracts
must be available before this design can be activated.

## Spawn and the home claim

The dispatch controller (`st go` or `st agent spawn --item`) claims/reserves the
item **at home**, using the existing concurrency guard and reading it back.
For an ephemeral job, preserve the permanent worker's ownership and the job's
existing item binding. Neither a local claim nor a local close changes dispatch,
administrator ranking, dependency readiness or idle-feed. Materialize after the
home reservation so the mini starts with that observation; home can still change
afterward, and the reservation remains subject to normal home policy.

The controller runs the proposed `quipu mini register` and `materialize` lifecycle
operations with the configured home owner's credential. These names describe the
required adapter surface, not commands this page claims are installed. Register
the complete declared board graph set from one physical owner at one strict cut,
plus the required read-only reference graphs. Preserve graph IRIs and pinned
shapes. Reject partial membership, nested minis and a second home writer.

Proposed storage is `<controller-state>/minis/<launch-id>/`, outside the Git
worktree and the disposable harness root. Keep `mini.db`, the producer's
`descriptor.json` and a controller-owned lifecycle journal there. Restrict access
to the controller and the intended local writer; the descriptor contains no owner
credential. The journal binds job/session, home reservation, mini identity/epoch,
descriptor version and path, graph set, home cut, selected head and receipts.
Persist registration before launching, then verify materialization and identity.
A failed launch retains recoverable registration state; compensate a home claim
only if it is still the controller's unchanged reservation.

Pass the descriptor through the proposed Seeds `sd --mini-descriptor <path>`
selector. Proposed `SD_MINI_DESCRIPTOR` is its environment equivalent; an explicit
flag wins, while contradictory identities refuse. Add a versioned `mini` binding
to `plate.json` with mode, descriptor path and mini identity/epoch, alongside the
existing home item/revision/transaction observation. Project a validated readable
binding into an isolated job root; do not substitute the controller's session.
Seeds opens its membership-checked mini backend, preserves pinned shapes and
labels output **local proposal** with identity and base cut. Missing, stale or
foreign descriptors fail explicitly; never silently write home instead.

## Read and write routing

Every reader selects its authority explicitly; inherited mini environment must
not redirect a controller read. An unavailable home read remains UNKNOWN.

| Surface | Authority and behavior |
|---|---|
| Anchor and plate | Home item, ownership, ranking, blockers and lifecycle state. Show the mini binding separately; local status cannot clear or reassign a home plate. |
| Dispatch, administrator ranking, idle-feed, `st fleet tend` | Home only, including dependency readiness and competing reservations. |
| Inbox and delivery/acknowledgement | Home message adapter, following [message ownership](message-graph.md#ownership-amendment-2026-11-27). Message windows and delivery effects are outside mini proposals. |
| Stop digest and report | Home state and verified merge receipt; optionally attach a clearly marked local proposal summary or held diff. A local close is never reported as home completion. |
| Agent item/context exploration and draft edits | Mini members may supply item bodies, comments and dependencies at the pinned cut. Display staleness; home authority checks still require home. |

Local item edits, comments and close requests are proposals. They cause no home
notification, scheduling, signed decision or external side effect until admitted.
Private credentials, live replay ledgers and derived facts stay outside the merge
set. Home authenticates the applier anew; carried writer declarations are evidence,
not authority. Preserve Quipu provenance and destination scrub rules.

## Stop, close and cycle

Treat every terminal stop/report, explicit close request and cycle as a controller
handoff boundary. An ordinary conversational pause can retain its active mini.
The controller freezes/selects the final local head, journals a stable merge ID,
and invokes Quipu merge-back against current home authority, catalog and policy.
Use atomic mode initially: a held conflict admits zero proposal changes. Concurrent
home assignee/status changes require an explicit resolution, not timestamp wins.

Read the home receipt back and verify mini identity/epoch, selected head, merge
ID, admitted outcome and absence of a pending remainder. Reconcile a lost reply
by that same ID before resending; an uncertain acknowledgement stays UNKNOWN.
Only then report admitted closes and invoke retirement: fence local writes, close
the home registration and verify the retirement receipt. File deletion is later
retention work, never retirement evidence. A cycle launches a fresh mini from
current home only after the preceding one is settled; no nested fork or copied DB.

A held merge leaves the mini and home reservation visible and recoverable. Write
a durable home-side hold record and send a durable inbox pointer to the lead,
including conflicting fields, home/base/local evidence, mini/head/merge binding,
and recommended resolution. The lead decides within delegated authority; decisions
requiring operator authority use the existing decision path. The controller applies
the decision through Quipu's normal gates and obtains a new verified receipt.
Neither the agent nor a timeout grants an override. A harness may stop while held,
but teardown must preserve custody; its report says held, not completed. Pending
partials, if enabled later, block retirement until explicitly settled.

## Rollout and stranded minis

Start with opt-in ephemeral jobs on one host, then add long-lived crew cycles.
Mixed mode is explicit per launch: `home` keeps today's behavior; `mini` requires
the validated descriptor. Both share home dispatch and messaging. Existing home
agents keep their mode until a lifecycle boundary. Disable enrollment to roll back;
settle or retain outstanding minis before returning their writers to home. Remote
delivery depends on the existing authenticated admission path and grants no new
credential or signing authority.

On launch failure, agent death or controller restart, reconcile the durable journal
with home registration/receipts and writer liveness. Never infer an empty proposal
from a missing process or file. Fence a confirmed dead writer and retain its mini,
descriptor and journal in controller custody. Surface stranded proposals and their
home item to the lead through the same durable hold path; a missing artifact or
unreadable receipt remains UNKNOWN. Do not expire/delete unmerged work or release
its reservation automatically. The lead chooses recovery into the normal merge
path or an explicitly authorized abandonment with a retained reason and retirement
evidence. Recovery of an ambiguous live writer requires fencing before another
writer starts. Home history must remain readable after eventual mini cleanup.

**Implementation acceptance:** two agents still contend on one home claim; local
close leaves home readiness unchanged; disjoint proposals merge; competing edits
hold with zero writes and reach the lead. Exercise reference/nonmember refusal,
foreign descriptors, changed pins/authority, multi-member resolutions, lost merge
replies, death before/after admission, pending remainders, retirement fencing and
mixed home/mini launches. Repeat with renamed graph IRIs. Demonstrate that anchor,
plate, inbox and stop digest cannot be redirected by the mini environment, and that
an isolated job teardown preserves a held mini. Measure lifecycle time and home
read/write traffic against home mode before enabling enrollment.
