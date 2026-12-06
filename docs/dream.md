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
