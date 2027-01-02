# SLEEP/DREAM

Dream work is admitted by an explicit request or an actionable event that
creates an ordinary haul item. `st fleet tend` never creates or wakes a dream
cycle merely because an interval elapsed. Existing dream haul items continue
through the normal work feeder.

`st work dream` shows the last cycle, domain rotation and capacity policy.
`st work dream --run -n` previews an explicitly requested cycle; `--run` creates
one. The live worker, provider signal, headroom, delegation reserve and queued
cycle checks remain. A busy provider can receive a queued P4 artifact without
interrupting its pane; a free selected provider receives one requested-cycle
message. A discrepancy detector may create actionable work through the ordinary
tracker/event path; no new periodic detector or discrepancy producer is added.

Legacy `[dream] enabled` and `interval_minutes` settings remain readable for
configuration compatibility. They never authorize automatic work. Configure
`min_headroom_pct` and `domains` for explicit requests.

Cycles alternate between `consolidate` (measured domain reconciliation) and
`dream` (reviewable improvement proposals), rotating domains. They are bounded,
read-mostly work: no infrastructure, code or deployed configuration changes.
Normal triage turns reviewed artifacts into ordinary work.

State lives at `<root>/dream-state.json` and advances only after observed tracker
creation. A failed explicit request can be retried explicitly; tend does not
blindly retry it by creating another LLM turn.

The optional dream work class has a separate usage rule. Both the class rule
and dreaming default off. For example:

```toml
[dream]
class_label = "work-class:dream"

[governor.dream]
enabled = false
allow_below_floor = true
ceiling_pct = 85
max_concurrent = 1
max_open_per_lane = 1
turn_bound = 12
lifetime_minutes = 20
```

When enabled, explicit production adds `class_label` and records the item,
cycle identifier, producing event and lane in the controller's dream state.
A hand-applied label grants no admission. Existing legacy cycles receive no
new privileges. Closed cycles do not hold the open-item bound; unreadable
membership or status refuses admission. The admission reader bounds its cycle
ledger scan to 128 records; a larger ledger requires controller maintenance.

A dream task launch requires a scratch workspace without a repository, checkout
or PR. It receives no source publication authority, and its lifetime and turns
are capped by this table. Ordinary crew panes cannot acquire dream authority.
The verdict says `admitted as dream class by governor.dream`; it never changes
item priority. Ordinary tasks still clear the usual priority floor.

Drain, freeze, blind usage, the usage ceiling and existing fleet caps remain
hard refusals. Fleet-wide concurrency uses fresh peer dream-job censuses under
the existing launch admission lock; old or estimated peer censuses cannot prove
a free slot. The local `dream-admission-counts.json` counts admitted and refused
class evaluations at launch after the existing fleet gates. These counters count
verdicts, not completed cycles. Read-mostly outputs are measurements, proposal
items and at most one scratch artifact; implementation needs separate work.

Lead stops can optionally produce next-sprint proposal work:

```toml
[dream]
lead_stop = false
priority = 1

[dream.lanes.designer]
domains = ["retro", "non-functional", "functional"]
```

Set `lead_stop = true` and enable `[governor.dream]` to admit this producer.
At a lead's existing stop-event boundary, a complete ready-plate read must show
no actionable P0 work assigned to that lead. Blocked, deferred and held work does not
count. Neither do items with a live local ephemeral job, an explicit
`waiting-unit:NAME` label or a structured plate wait. Remove the unit label
when the wait ends. Workers and administrators do not produce these cycles. No timer is
added. The producer creates at most one open dream cycle per lead, assigned to
that lead at `priority`; it is visible as ordinary haul work in tend. It does
not send a pane message or execute the cycle itself.

Each lead rotates independently through `retro`, `non-functional`, `functional`
unless its lane specifies a different nonempty rotation. Retro examines sprint
stalls, CI waits, failed jobs and refusals. Non-functional work examines knowledge
load, CI throughput and cost per item; functional work examines capabilities and
tool gaps. The brief requests ranked, reviewable proposal items for the next
sprint at credit refresh, with evidence, benefit, cost and acceptance checks.
Implementation requires separate ordinary work.

Cycle provenance records `lead-stop` and the durable stop-event identifier.
Repeated processing of the same event cannot create another cycle. A complete
cycle-status read must prove previous cycles closed before another is produced;
a lapsed timestamp alone is insufficient. Unreadable state or a failed queue
read creates nothing. A pending receipt in `dream-lead-stops.json` blocks the
lane after an uncertain create until controller reconciliation establishes its
outcome; automatic stops never retry that write blindly. Rotation advances only
after an observed creation and assignment receipt.

Before queueing, the lead's account must have a measured governor. Drain,
freeze, blind usage and readings at or above the dream ceiling refuse the
cycle. The priority floor applies only when `allow_below_floor` is false.
An unchanged refusal retains its first receipt. A later Stop can observe
recovery. Launch rechecks usage on the execution harness and enforces the
scratch workspace, turn, lifetime, concurrency and fleet limits.

`st fleet tend` displays the latest cycle per participating lead, including
refusals, pending writes, open work and completed proposal counts.

The lead reviews the single ranked JSON array and runs
`st work dream --file-proposals CYCLE FILE` with the cycle item ID and the
approved array of one to five proposals. For example,

```json
[{"change":"Cache repeated reads","repo":"owner/project",
  "evidence":"CI logs showed 10 duplicate reads last week",
  "benefit":"Lower CI time","cost":"One day","done":"At most one read per run"}]
```

Each entry creates an ordinary P2 item in rank order with labels
`sprint:next` and `work-class:dream-proposal` and a reference to the cycle.
Review the owner repository against the governed stack map. Filing never
updates existing priorities. Reconcile a pending batch in
`dream-proposals.json` against tracker receipts before any manual recovery.

## Sprint boundary

Sprint reports are off by default. Choose one of the following modes.

### Weekly retrospective

Enable this on the fleet admission owner with a recurring `st fleet tend`
pass and a tracker with stable inbox delivery (Seeds or files). The report owner
must have an active card. An empty lane list selects every lead without a
deliberate stop record. Explicit lists retain their order and skip stopped
leads. A missing owner or no eligible leads raises an alert and preserves
the trigger for retry before creating any items.

```toml
[dream.sprint]
enabled = true
weekly = true
codex_pct = 85
claude_pct = 85
administrator = "editor"
podcast_to = "audio"
lanes = []             # every active lead
```

To drain standing agents before the retro, add these optional keys to the
same table on the admission owner.

```toml
drain_pct = { codex = 80, claude = 80 }
keep = ["editor", "coordinator"]
retro = ["writer"]
priority_max = 0
drain_notice_hours = 3
retro_wait_minutes = 60
```

Each harness drains independently on a fresh weekly reading. Live agents
outside `keep` receive one durable notice. Finish started work, record the
state and next step on unfinished items, reopen them and end the turn.
At Stop, any in-progress item or open assignment at or above the allowed
priority keeps the agent running. Otherwise the after-turn stop returns
remaining eligible open assignments to the pool. After `drain_notice_hours`
(default 3) from notification, tend sends the administrator one reminder per
live agent with its in-progress items. This never forces a stop.

Automatic hauls and refills for draining agents
admit only priorities numbered at most `priority_max` (default 0). While
any harness drains, only an administrator can promote an item into that range
with `st work item update`. The update records the actor in a tracker comment.
This guard trusts `SHANTY_AGENT` and prevents accidental promotions, since
agents sharing a system user can deliberately claim another identity.
On the weekly retro host, ephemeral jobs retain their own admission rules.

A second host can drain its local crew and job pool without owning the retro.
For example, use this table on a host that should start only P0 and P1 items
when Codex reaches 80% weekly usage.

```toml
[dream.sprint]
enabled = true
drain_pct = { codex = 80 }
keep = ["coordinator"]
priority_max = 1
drain_notice_hours = 3
```

With `weekly` omitted or false and a nonempty `drain_pct`, local tend checks
usage even on a host with no standing agents. Jobs on a draining harness
finish their current work. New launches need a known item priority at or
below `priority_max`. Raising queue priority alone cannot qualify an item.
A refused retry leaves the running job in place. A retry admitted before the
drain starts still replaces its job if the drain starts meanwhile. When a
drain ends, tend starts the spawn queue once, and every other hold and limit
still applies. An offline
administrator card can receive results even when no standing agents are running.
This mode starts no sprint, retro or podcast. Both `retro` and
`retro_wait_minutes` require `weekly = true`.

Each contributor named in `retro` writes a nonempty Markdown file at the
path in their notice under the state root's `dream-parts/` directory before
stopping. Keep the compiler in `keep`. When the usual trigger is due, tend
waits up to `retro_wait_minutes` (default 60) for parts. The compile item
lists paths and marks each absent contribution `part missing: NAME`.
The compiler can proceed even if all leads stopped.

`st crew --governor` and `st_dream_drained` show each configured harness,
the start time in Unix seconds and names still finishing. Unreadable usage
cannot change the drain. A fresh window clears it and sends the administrator
restart commands. Restart is manual. Remove the drain settings to disable
the gate. Existing deliberate stops still require explicit restart.

Each live pass checks fresh `seven_day` usage on configured Codex and Claude
governors, including named accounts. Either threshold starts a report, even
on the first reading. Starts are at least 168 hours apart across all accounts.
The first fallback is due 168 hours after observation begins. After a start
or an idle week the next fallback is due in 168 hours. A positive first
balance, increase or positive balance after a window reset counts as spend.
This survives a subsequent reset. An unchanged balance alone cannot prove
new spend. Older samples cannot roll back the saved balance or reset.
Usage below probe resolution can go unseen.

Spend from any usable account can trigger a due fallback even if another
account is unavailable. To skip an idle week, every configured Codex and
Claude account must supply a usable balance sampled at or after the deadline.
A missing reading or a still-fresh cache from before the deadline keeps the
fallback overdue across restarts until spend or full coverage is observed.

Tend starts the owner under normal card, model, stop and admission rules.
The owner receives a durable pointer to the compile item. The item requests
process and epic coverage, archived Grafana graphs and data, and assigned
gap items ranked by worklane for ordinary dispatch. Close the lane reports
and add a separate line such as `Report URL: https://reports.example/week`
to the compile item's notes before closing it. Use an HTTP or HTTPS URL
with a valid hostname or IP address and an optional port from 1 to 65535.
A dashboard link alone, a placeholder or an invalid address keeps the
receipt and alert active until corrected. Tend sends the podcast recipient the report URL
and compile item ID. With a shared inbox, tend can resolve an off-host
podcast recipient through the durable inbox registry lookup even when the
local files projection omits that card. A files inbox alone cannot deliver
off-host. A missing route or failed send raises an alert without blocking
report creation. Tend keeps the receipt and retries with the same delivery
key until the inbox acknowledges the handoff.
The crew verifies report content and ranked work.

The administrator gets daily deduplicated inbox alerts for missing readings,
a down owner, uncertain writes, unfinished reports after 24 hours, missing
completion evidence and a gap of more than a week between checks. Check
the tend log if delivery fails. Monitor the timer separately for outages.
The receipt is local to the owner. Keep a single writer and preserve
`dream-sprint.json` across host moves. The stop hook and failover sweeps
do not start weekly retros.

#### PR feedback review

Every weekly report includes a review of the sprint's PR reviews. It covers all
managed repositories in every lane and on every forge. The compile item carries
the rules and this template. It also names the previous compile item if the
local receipt has one.

```markdown
## PR feedback review
Sprint: START to END. Previous report: LINK or none found.
Evidence: SOURCE, HOST, read / partial / unknown (one entry per source).

### Coverage
| Repository | Forge | Lane | Coverage | PRs reviewed | PRs challenged | Heads challenged | Duplicate receipts |
|---|---|---|---|---|---|---|---|

### Comments
| Repository | Forge | Required hold notes | Review chatter |
|---|---|---|---|

### Recurring findings
| Rank | Finding class | Distinct PRs | Repositories | Example links | Earliest prevention step | Regression evidence | Owner | Work item (existing or new) |
|---|---|---|---|---|---|---|---|---|

### Previous sprint actions
| Work item | Owner | State | Finding class: PRs before, PRs now | Merges | Escaped regressions |
|---|---|---|---|---|---|
```

Coverage is `read`, `partial`, `unknown` or `no PRs`. Use `no PRs` only when a
complete read found none, and `unknown` for any count that could not be read.
Count each PR and each challenged head once. Repeated verdicts or comments for
the same head are duplicate receipts. Hold notes required by policy are counted
apart from review chatter.

A finding class recurs when it appears on two or more distinct PRs. Each one
needs example links, the earliest step that could have prevented it, regression
evidence or `unknown`, one owner and a ranked work item. The next report checks
those actions against its own findings, merges and escaped regressions.

[Offline review outcomes](review-outcomes.md) can supply totals from a local
copy of the state root. Its rows are anonymous and are not limited to the
sprint, so repository coverage and sprint counts need the job and review
records. The review uses records that already exist. It adds no polling, PR
comments, gates or automatic writes. The report must not copy raw private text.

### Single-provider stop boundary

Use this configuration for the original stop-driven event:

```toml
[dream.sprint]
enabled = false
provider = "codex"     # the governor whose usage reading defines the sprint
window = "seven_day"
pct = 60               # the sprint tier; raise it to lengthen the sprint
length_hours = 168     # the window length, for the digest's date range
lanes = []             # default: every lead card
administrator = ""     # default: the administrator card
```

The event is observed at the existing stop boundary; there is no timer. A
sprint is keyed by `(window, reset epoch)` and emits at most once: when the
window's usage crosses `pct` upward, or, for a sprint that never crossed, when
the window resets. Staying above the line, a reset timestamp that drifts by
less than an hour, a first observation and an unreadable or reset-less reading
emit nothing.

On the event st creates one lane-report dream item per lead (labels
`dream`, `dream-cycle`, `sprint-report` and the class label, recorded as a
cycle with event `sprint-boundary`). Each carries a bounded factual digest:
the lead's closed items in the sprint and current in-progress items (at most 50
read each, truncation stated) and the ephemeral jobs the lead requested in the
sprint, by outcome. A failed read is written as UNKNOWN, never as zero. It
also creates one compile item for the administrator, listing the lane reports.
The administrator writes the report to Quipu through governed graph-extract;
st writes no shapes and no Quipu facts.

State lives in `<root>/dream-sprint.json`. A pending receipt is written before
the first create and lists each item created; an uncertain write leaves it in
place and blocks every later event. Establish what was created, then remove
`pending` and add its key to `emitted` by hand.
