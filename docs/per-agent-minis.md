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

## Default-off controller adapter

Ephemeral dispatch has an opt-in `[ephemeral.mini]` adapter. Enrollment is off
when the table is absent or `enabled = false`. Controller state lives under
`<controller-state>/minis/<launch-id>/`, outside the disposable worktree.

```toml
[ephemeral.mini]
enabled = false
owner = "board-owner"
directory = "/private/controller/minis"
writable = ["urn:project:board"]
references = ["urn:project:reference"]
```

`owner` selects Quipu's protected local owner map. `directory` must match that
owner's private mini directory; it is used only for the explicit Seeds file
selector, never as a Quipu home override. The controller calls `quipu mini
register` once: the released command registers **and materializes**. It journals
the attempt before calling Quipu and retains uncertain registration outcomes.
The launch ledger and spawn plate carry the identity, base cut and descriptor.
The prompt supplies explicit `sd --mini ... --mini-descriptor ...` arguments for
proposal work. No owner map or credential is copied into the descriptor or prompt.
The controller's Seeds adapter removes inherited mini selectors for both store
proof and commands, keeping dispatch, anchor, inbox and report reads at home.

On report or terminal stop, the controller selects the final local head, journals
its incoming cursor and uses atomic merge. It reads the native receipt before
retirement and reads status afterward to verify both fencing and home closure.
Lost merge replies use receipt lookup by the frozen incoming cursor, without
resending the merge. Holds, pending remainders, mismatched receipts and unknown
retirement outcomes retain the journal and mini; they change the job verdict to
blocked and put the native evidence in the durable result delivered to the lead.
A repeated stop reuses settled evidence. Neither stop nor teardown deletes minis.
Recovery of an unknown or held journal requires controller reconciliation; it
never automatically retries an uncertain write or abandons a proposal.

For standalone proposal stores, set `merge = "held"` explicitly in
`[ephemeral.mini]` and leave `references` empty. The owner map must select a
catalog-free owner. Registration still materializes once; the journal, launch
ledger and spawn plate record `base = "UNBOUND"`, with no invented home identity
or cut. The default `merge = "atomic"` continues to require a bound descriptor;
held mode requires the native standalone descriptor.

For example, a standalone Seeds board needs writable membership for both
the proposal and its provenance. Use the same board IRI for the owner map's
`graph` and the Seeds `--graph` selector.

```toml
[ephemeral.mini]
enabled = true
owner = "scratch"
directory = "/private/controller/minis"
merge = "held"
writable = ["urn:project:board", "urn:project:board#seeds-provenance"]
references = []
```

With UNBOUND-capable `quipu` and `sd` on PATH, run
`RUN_NATIVE_MINI=1 python -m pytest -q tests/test_mini_native.py` to check
a scratch launch, proposal write, report and recovery pass. The test supplies
its own owner map and uses a simulated worker launch.

On report or terminal stop in held mode, the controller reads status and verifies
the local identity, head, registry and fence state. It records `held-unbound`,
retains the mini and includes “merge held: proposals retained in mini <name> at
head <h>” in the result. The hold leaves the job verdict unchanged. An unverified
status remains UNKNOWN and blocks the result. No merge, receipt lookup or
retirement runs in held mode; retirement requires an explicit lead decision.
Repeated endings reuse the recorded evidence. Tend skips `held-unbound` journals
and standalone UNBOUND listings without recovery leases, merge or retirement.

This first adapter does **not** enroll isolated UID jobs: it refuses before
registration until their protected descriptor/file projection is implemented.
Existing home launches are unchanged. This is source support, not authorization
to enable enrollment. Credential separation, writer fencing during handoff,
contention and conflict semantics against the released home-visible reservation
backend, isolated custody, and lifecycle traffic measurements remain rollout
acceptance gates. Keep enrollment disabled until those gates are demonstrated.

## Stranded-mini recovery in `st fleet tend`

When `[ephemeral.mini]` is enabled, every tend pass (after the ephemeral reap)
reads `quipu mini list --owner <owner>`. It acts only on a complete,
untruncated `quipu-mini-list/v1` listing whose total matches its rows. A
partial or foreign listing recovers nothing and the pass reports the fault.

For each open registration whose ephemeral job is no longer live:

1. If the controller journal is `active`, `merging` or `retiring`, tend resumes
   the same settle path as a clean stop: atomic merge, receipt lookup by the
   frozen incoming cursor, retirement and fence verification.
2. If that path does not end in a verified retirement, or the journal is held,
   UNKNOWN or missing, tend takes `quipu mini recover` (an exclusive recovery
   lease that refuses a stale owner's merge) and records `quipu mini hold` with
   the lease token. The hold receipt is kept in `minis/<job>/recovery.json`.
   The lease token itself is never stored.
3. The held rows go to the job's lead as a keyed `mini-stranded` event, once.
   An undelivered report stays unmarked and is retried on the next pass.

A lease that another recoverer already holds (exit 44) is left alone. A
registration whose name is not an ephemeral job's is listed as foreign and
left untouched, because no local journal proves its writer is dead. Recovery
never retires a mini as abandoned. Only the lead's explicit decision does that.

Worktree cleanup keeps a workspace when the job's mini file or descriptor is
inside it and its journal does not prove retirement. An unreadable journal
counts as unmerged.

## Lead minis on a shared relay

This opt-in adapter uses the same native registration, descriptor checks and
journal as ephemeral minis, in a separate controller directory. It never starts
a daemon. A supervisor must hold a shared flock on
`<root>/lead-minis/<name>/writer.lock` from **before** loading `endpoint.json`
until the last writer exits. Deployments without that interlock must stay off.
Keep the controller directory private. Provisioning creates a principal and
its grants in the endpoint manifest. Authentication, supervisor configuration,
relay bootstrap, archive grants and signing belong to the deployment.

An example `<root>/provision/lead-minis.json` follows.

```json
{
  "main": "https://main.example",
  "server": "knowledge",
  "relay": {
    "path": "/srv/data/relay.db", "store_id": "relay", "log_epoch": "r1",
    "upstream_store_id": "home", "upstream_log_epoch": "h1",
    "policy": "read", "members": ["urn:example:board"]
  },
  "leads": {
    "one": {
      "principal": "one", "port": 8001, "graph": "urn:example:one:archive",
      "actions": {"urn:example:Draft": "local"}
    }
  }
}
```

Each lead needs a unique port, principal and writable graph. Use one private
archive for drafts and work because one signed proposal covers one member.
In the protected Quipu owner file selected by `QUIPU_MINI_OWNERS`, bind
`lead-one` to the native owner and `lead-one-remote` to the remote promotion
owner with the same graph and private mini directory. Pin main as the remote
home. Set `"promotion": {"owner": "lead-one-remote", "signer": "one"}`
on the local owner, using the lead's principal as signer. Promotion requires
a remote-enabled Quipu build with authenticated archive lookup and promoted
retirement support. Only allow draft classes locally. Governed writes continue to use home.

1. Run `st ops provision one --lead-mini provision --json` with the writer
   stopped. Repetition checks the same registration. The local crew card
   extension `lead-minis/one/card.json` pins identity, principal, graph,
   endpoint and read route. Normal kit rendering preserves the route.
2. The selected MCP server receives JSON in `X-Quipu-Read-Route` (HTTP) or
   `QUIPU_READ_ROUTE` (stdio). The proxy must authenticate independently,
   allowlist destinations and show the actual source. Keyword, query and ask
   prefer the endpoint. Hybrid, semantic, unknown coverage or lag, out-of-slice
   requests, 503 and minimum-transaction misses go visibly to main. This is
   a configuration contract. Proxy support is required before activation.
   Use `--lead-mini main` to switch reads back without touching the fork.
   Existing sessions must reconnect.
3. Stop the writer externally. Run `st ops provision one --lead-mini fence --json`.
   This removes the write grant and selects the head. For promotion the signer
   must supply Quipu's immutable `lead-one.db.promotion.json` for that head.
   Run again with `--lead-mini promote --mini-head TX` or explicitly choose
   `--lead-mini discard --mini-head TX` using the returned transaction.
   The journal preserves the checked remote receipt or the explicit discard
   decision before closing the registration.
   Keep the original signed proposal in the mini directory. The controller
   records its checksum before promotion and checks it on retry. Older
   promotion journals without a checksum require reconciliation. It saves the
   full accepted reply beside it as `lead-one.db.receipt.json` (0600) before
   requesting native retirement with reason `promoted`. Quipu verifies the
   archive evidence. Only explicit discard uses `abandoned`. On completion
   and retry the controller checks native status for retirement, the write
   fence, exact head and reason. Promotion also requires an accepted ledger outcome
   with the exact saved receipt and both changeset lists. A lost retirement
   reply permits status checks only.
   An uncertain promotion requires reconciliation before further action.

Keep the database, descriptor and journal under the configured retention
policy. Repeating the same completed decision returns its evidence. A retired
identity cannot be reopened. A failed kit render can be retried from the
persisted binding without another registration.
