# shantytown — hierarchical roles

> Reports' stop hooks terminate at their **lead**. What the lead doesn't absorb rises to the
> **administrator**. That's the whole hierarchy.

Host-scoped crew cards may name an administrator on another host. Anchor and
stop routing resolve a missing declared lead from the configured Quipu registry
only when that member has explicit off-host placement. They do not create a
local lifecycle card or repair a missing local projection. The stop sender uses
the existing durable relay for an off-host administrator; remote live drain
state is unverified locally. Failed graph reads remain unknown rather than
silently selecting the local administrator. File-only deployments stay offline.

**Roles live in the agent card, and declaring one is generative** — it rewrites the card and emits
that role's stop hooks in the same write. See [`agent-card.md`](agent-card.md) for the card, the
`role set` contract, and what happens to a lead's reports when it's demoted or goes down.

On a fresh deployment, a card can exist before its role's settings have been emitted.
`st agent new <agent>` refuses a settings-less launch and prints the exact repair:
`st --root <store> fleet roles set <agent> <role>`. Run that command, even if the card
already declares the role, then retry the launch. It emits the settings for the card's
harness; existing operator settings are preserved by the normal role-setting merge.

On macOS, launch reports that the systemd/cgroup memory ceiling is unavailable. Live
hook inspection also relies on Linux `/proc`: an unreadable process remains **UNVERIFIED**
(exit 2), even when that limitation is expected. Neither notice proves hooks are missing
or a memory limit was applied. Separately, a store without a provisioning template launches
with no MCP kit on any platform; configure the template if the agents need those tools.

## Three roles

| role | takes work? | delegates? | receives stop hooks from |
|---|---|---|---|
| **worker** | yes | no | — |
| **lead** | **light work only** | yes | its own reports |
| **administrator** | **no** | yes | anything a lead didn't absorb |

A lead is not a smaller administrator. **A lead is a worker who also absorbs.** That distinction is the
design: it means escalation has a layer that can *just do the thing* instead of routing it.

## Crew charter for cross-host task requests

Only authorized crew on the target host may queue an ephemeral task there.
An administrator on another host can request work through the durable inbox.
The request carries no spawn authority.

1. The remote administrator sends the authorized local lead the exact work
   item ID, repository, job mode and scope, including any exclusions. For
   example, `st inbox -d LEAD "Item ITEM, repo OWNER/REPO, mode task, scope docs only"`.
2. The lead checks the item and the target host's queued and running jobs for
   duplicate work, then confirms that local policy allows them to queue that
   mode and scope. If either check is uncertain, the lead refuses the request.
3. For new, authorized work, the lead queues the task under their own local
   identity and replies by durable inbox with the item ID and queue ticket.
   For a duplicate, return the existing ticket. For a refusal, return the
   reason.

Never claim a local crew name through a relay. A `role UNKNOWN` refusal
means the role lookup failed. It says nothing about who sent the request.
With [protected identity](agent-identity-migration.md), a conflicting
`SHANTY_AGENT` is rejected (`tests/test_actor_identity.py`,
`test_spoofed_env_refused`). With `require_verified_identity = true`, spawn
also refuses anonymous or environment-only callers (`tests/test_ephemeral.py`,
`test_guarded_mutations_refuse_unverified_identity_without_side_effects`).
Compatibility mode can accept those callers, so never use a relayed shell
to queue on the administrator's behalf.

## What "stop hook" means here

When a worker finishes or stalls, its stop event goes to its **lead** — not to the administrator, and
not to a queue. The lead does one of three things:

```
ABSORB    — it's light. Do it. Nothing rises.
DELEGATE  — hand it to another worker. Nothing rises.
ESCALATE  — genuinely needs the administrator. Rises.
```

**The administrator only ever sees what a lead couldn't absorb or place.** That's the filter, and it's
the entire point of the tier.

An active work item is not necessarily runnable. The stop-hook haul respects
Seeds external blocker gates as well as seed dependencies: it does not prompt a
worker to resume gated work until the gate lapses or is removed. Unreadable or
unsupported blocker metadata does not prove readiness. The native readiness
projection reads this metadata within its existing candidate and response bounds;
ledgers over 64 KiB remain held for an explicit owner disposition.
An explicit `blocked:external` label also excludes work from automatic haul
selection even without a structured defer. The item retains its owner and status;
remove the label when the named event is satisfied to make it selectable again.

## Why this exists — the thing it fixes

Without a lead tier, every stop event reaches one coordinator. We ran that: **one agent received
every report from 14 crew**, and the failure wasn't overload — it was that **absorbing and delegating
compete for the same attention.** A coordinator who stops to do a two-minute fix isn't coordinating;
a coordinator who never does is a router that adds latency to trivia.

The lead tier resolves it by making "just do it" a *legitimate* outcome at the layer where the
information already is.

## The rule that keeps a lead a lead

**"Light" must be defined, or every lead becomes a worker and the tier collapses.** The failure mode
is real and it is not hypothetical: the lead absorbs, absorbs, absorbs, and stops absorbing stop
hooks because it's heads-down on the third thing it absorbed.

Proposed, and it needs to be enforced by the harness rather than by intent:

- **A lead may hold at most one absorbed task at a time.** Second one arrives → delegate or escalate.
- **A lead with an absorbed task still receives stop hooks.** If it can't, it isn't a lead right now —
  and the harness should say so rather than silently queue.
- **Absorbing is logged as a decision**, so "this lead never delegates" is a query, not a vibe.

If a lead's absorb rate approaches 100%, the tier isn't working and the harness should surface that.

## Escalation is a decision, not a fallback

An escalation must carry **why the lead didn't absorb it**. Without that, the administrator gets a
router with extra steps and no signal.

```
escalate(item, reason)   # reason ∈ {needs-authority, needs-decision, too-large, blocked-on-human}
```

**"I was busy" is not an escalation reason.** That's a capacity problem, and it should surface as
one.

## Working without a bead: warn, then escalate

Work that isn't on a bead is invisible to the tier. The lead can't see it, it doesn't survive the
session, nothing coordinates against it, and nobody can audit it afterwards. This is not
hypothetical — the night this was scoped, a coordinator dispatched via `st inbox` instead of
`st go`, and a whole shift of agents worked with empty hooks. Every one looked busy. Nothing in the
harness noticed, because nothing was looking.

So something looks. A `PreToolUse` hook runs before every **acting** tool call (`Edit`, `Write`,
`MultiEdit`, `NotebookEdit`, `Bash`) and walks one ladder:

| state | what happens |
|---|---|
| hook empty, agent acting | **warn the agent**, in its own context, at most once per 5 min |
| still empty after 12 acting calls **and** 10 minutes | **escalate once** to `reports_to` (`route_stop` picks it) |
| something lands on the hook | the record **resets** — a later stretch gets the full ladder again |

For ephemeral jobs, an item bound to an active spawn receipt also counts as work on the hook,
even when the item's assignee remains the lead. Finished or unbound jobs still use the ordinary
assignment check; unreadable spawn receipts leave the verdict unknown and silent.

Four rules make it a governance signal rather than noise:

- **It is a nudge, never a block.** Untracked work is sometimes legitimate — setup, orientation, a
  two-command fix. Only *sustained* untracked work is drift. The hook can emit words and nothing
  else: no `permissionDecision`, ever, in either direction.
- **The administrator is exempt.** Dispatching, triage and draining with an empty hook *is* the
  coordinator's job. The exemption is structural — an admin's settings never carry the hook.
- **Count alone is not drift.** Escalation needs the strike count **and** elapsed time. Thirty tool
  calls in thirty seconds is an agent orienting itself; escalating on that wakes a lead for setup.
- **"I could not look" is never a warning.** If the tracker is unreachable the hook is silent and
  the ladder is neither advanced nor reset. An agent scolded through a store outage learns to ignore
  the warning, and then it is worth nothing when it is right.

The alert reaches the lead through the **stop-event drain** — the only channel that reaches a
destination's model — but it is *not* a stop, and the drain says so: it renders in its own section
(`⚠ N agent(s) WORKING UNTRACKED — they have NOT stopped`) and is never held back by the mid-flight
defer gate, since "that agent is mid-flight" is the entire content of the alert.

Routing is `route_stop`'s, reused rather than re-derived: `reports_to` first, the administrator for
a worker with no lead, and a loud rise to the administrator when the lead itself is down (Q3). An
agent whose tier has no escalation path is told so directly — it is the only party still reachable.

## The survival band — who a throttle spares

The tree says who a stop event reaches. It says nothing about **who is still running after a usage
throttle**, and that is a separate axis: `survival`, one of `first | normal | support | last`, where
`first` is shed first and `last` is shed last. **They are names, never numbers** — an integer rank
requires everyone to remember which direction survives, and that is precisely what went wrong twice
while this was designed.

A band is **declared on a ROLE**, and an agent opts in by carrying that role in its stack:

```toml
[roles.support]
survival = "support"
```

```
st fleet roles band <agent> <first|normal|support|last>     # --via ROLE, -n/--dry-run
```

**It writes a role, not a card field.** `traits` composes survival from the role stack, so a
`survival` key on the card would be a second source for one axis — the two would disagree the first
time anybody ran `roles set`, and the governor reads only the composed one.

Four things it will not do quietly:

- **guess the carrier.** The role that carries a band is found by asking the catalog, never by
  name-matching: `[roles.drains-last] survival = "last"` is the shape a deployment actually writes.
  If several roles declare the band it refuses and `--via` names one.
- **leave a second band-carrier on the stack.** `survival` is single-valued, so asking for `normal`
  on a card already carrying `drains-last` would compose back to `last` by precedence — silently,
  with the command reporting success having done the opposite.
- **invent a role.** A band no role declares is a refusal that prints the TOML to add. Minting one
  would put a role in the catalog the deployment's own config does not mention.
- **trust its own arithmetic.** It recomposes the resulting stack through the same function
  `roles --check` prints from and refuses if that is not the band requested. An unranked conflict
  composes to `?`, and `?` means the governor **fails open** — the agent runs through every tier.

### `normal (UNSET)` is not a band

An unbanded card and a card decided-`normal` **resolve identically** at the governor. That makes
"nobody wrote this one down" indistinguishable from "we chose this", which is why `roles --check`
prints the two differently and why banding an unset card says out loud that *nothing about a throttle
changes* — what changes is that the band is now a decision on the record.

That distinction is not academic. Twenty cards on this deployment were banded by hand-editing their
`roles` arrays and **three were missed**, and nothing detected it, because the resolved behaviour was
identical. `roles set` could not have helped: it writes the TREE POSITION, so `st fleet roles set billy
normal` is refused as a depth violation — correctly, since `normal` is not a place in the tree. The
band simply had no verb.

## `roles sync` will not manufacture an orphan

`sync` projects the cards from a source (the graph, or a hierarchy file). Being the declared
authority is not the same as being right, so it already prints a diff, writes nothing on `--dry-run`,
and refuses to restructure agents that are **running** unless `--force`.

None of that catches the worst outcome. Measured on this deployment, a sync from a stale graph
printed this among seven rows:

```
LIVE ~ grant      worker -> worker, reports_to sattler -> —
```

It is the smallest row in the diff and the only catastrophic one: an em-dash in that column is an
agent with **no lead**, which `roles --check` calls BROKEN precisely because its stop events have
nowhere to go. So `sync` now asks `roles --check`'s own question — never a second definition — about
the crew that *would exist*, and reports any card that is **not broken now and broken after**:

```
  and 1 card(s) would be NEWLY BROKEN — not broken now, broken after:
  LIVE ! grant      ORPHAN
```

Printed on `--dry-run` too, because the dry-run is the run you make in order to decide.

**`--force` does not clear it.** The two flags consent to different things: `--force` says *yes,
restructure agents that are running*, which is a statement about timing; `--allow-breakage` says
*yes, leave a card with nowhere to send its stop events*, which is a statement about the result and
is true whether or not anything is running. Folding them together would mean the operator who
cleared the first refusal was never asked the second — which is the exact near-miss this came from.

**NEWLY broken, not broken.** A sync that refused whenever the result held any fault could never be
used to *fix* one, and the operator's only recovery would be hand-editing cards — the projection
model defeated.

## Open questions

1. **Can a lead have leads?** Arbitrary depth is tempting and probably wrong. Two tiers solve the
   observed problem; N tiers is an org chart. **Lean: depth 2, until something proves otherwise.**
2. **Who assigns leads?** Config, presumably. Not dynamic — a hierarchy that reorganises itself is a
   scheduler, and we said we're not building one.
3. **What happens when a lead is down?** Reports' stop hooks must not vanish. Either they rise to the
   administrator, or the harness refuses to start reports whose lead is absent. **Lean: rise, and say
   loudly that they rose.** A silent fallback is how you discover in six weeks that a tier stopped
   existing.
4. **Does the administrator ever see a worker directly?** Only if that worker has no lead. Otherwise
   the filter has a hole and the tier is decorative.

## What this is not

- **Not a mayor.** A lead delegates what it was already handed; it doesn't go looking for work to
  distribute. The one automatic assignment is the tend pass's [refill](automatic-refill.md), which
  sends ready work to an agent whose queue is empty, through the same checks as `st go`.
- **Not an approval chain.** Escalation moves *information*, not permission.
- **Not an org chart.** Two tiers, config-defined, because a specific failure demanded it.

### Deployment publication guard

`SHANTY_ADMIN_ARTIFACT_GUARD` configures a Claude Code `PreToolUse` hook matching
`Artifact` for the administrator role. Use the normal deployment configuration
sources. The command receives the hook JSON on stdin; exit 2 refuses publication.
The emitted timeout is 120 seconds. No hook is emitted when unset, for other
roles, or for other harnesses. Re-emit settings and relaunch existing sessions
after changing the deployment setting. The deployment owns the validator and
must keep it installed at a stable execution path.

## Work owned by stopped agents

`st agent stop` records the stop, then reads only that owner's queue and unread
inbox. One durable escalation goes to the named lead (the sole administrator
for an orphan). It includes seed identifiers, priorities and due dates, or a
pointer to the complete local report when the inbox limit would be exceeded.
Unread message bodies remain with their original recipient. This notification
never reassigns, repools, acknowledges mail, launches or resumes an agent.
The lead uses normal `st go --reassign`, `st work repool`, or a hold with a reason
and supported resume condition.

P0 and already-overdue work is reported at the stop boundary. Other work waits
five minutes. A future due date can shorten that grace period. A sanctioned
relaunch before the deadline cancels the pending notice. Replayed stops reuse
one event identity. The existing fleet-owner tend timer serves local deadlines;
it does not wake an agent to inspect work. Once an empty queue is proved, it is
quiet until a new input event. Stop records predating this feature enter through
the same timer. Dry runs emit no event. Each supervisor pass starts at most four
pending owner checks and stops starting checks after five seconds; an in-flight
read or write finishes normally. Persisted attempt order rotates unserved owners
first on the next pass. These are start bounds, not a remote-call timeout.

The portable floor stores evidence below the deployment root's `owned-work/`.
Launch and existing session/tool capture hooks maintain a 30-minute local lease.
A missing heartbeat means **process state UNKNOWN**, not proof of a crash. A late
hook cannot clear an explicit stop or session ceiling; a sanctioned launch can.
Ceiling hooks record unavailable work custody without killing the pane. Incoming
mail to a deliberately stopped agent is flagged; its durable recipient and the
normal live-delivery safety checks remain intact.

Delivery records `attempting` before the remote inbox write. On an indeterminate
result, later passes look for that exact receipt, including closed messages, and
never blindly resend. Missing metadata, partial reads and corrupt local state
are reported UNKNOWN. One unavailable owner does not prevent other deadlines.
The full report is local, so it is not a cross-host Quipu projection.

Native Quipu liveness/expiry and the query-derived Brief panel are explicitly
**Unsupported** until their governed fact, producer and event contracts are
admitted. This local floor installs no timer, server, model polling loop or graph
schema, and does not claim those integrations or installed acceptance. Runtime
acceptance must use an authorized synthetic agent, never an operator-held crew
member. Rollback is the named source inverse plus the previous released binary;
retain `owned-work/` evidence rather than deleting notification history.
