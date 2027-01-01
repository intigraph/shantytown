# Work held by stopped owners

`SHANTY_STRANDED_WORK=off` is the default. `observe` admits the existing
fleet-tend owner's bounded stopped-work sweep; `release` separately admits its
revision-fenced releases. There is no new timer. Enabling either mode is an
operator rollout decision, not an effect of installing this source change.
Dry-run tend does not run these sweeps.
For owners inferred to be down, each pass starts at most four remote intents and
starts no further remote intent after five seconds, not counting read-backs.
Operator-stopped owners have the separate bounds given below. A pass does not
interrupt an in-flight write. Oldest observations are served first. Complete local coverage accounting continues after the intent
budget ends, so a capped mutation pass cannot masquerade as an empty census.

The sweep requires a complete crew census and the selected tracker's complete
bounded assignee projection, including owned blocked/deferred work. The ranking
projection is insufficient because it omits owned waiting work. Deploy-operation records are never released by this sweep, in any phase.
Their labels or native `deploy_admission` context identify them; malformed
context cannot prove ordinary work. The initial census, final fenced read and
Seeds release adapter all apply this exclusion. Only the deployment lane may
recover these reservations. Inbox pointers
are excluded from the query and never unassigned: with thousands of open
pointers, hydrating them overflowed the bounded field budget and every pass
refused (aegis-byt). The census records `inbox_pointers` as not read rather
than a zero it never measured. Each pass writes the complete per-owner work and
operator-stopped release-due counts to
`<crew-root>/stranded-work/census.json`. A partial read refuses before mutation;
there is no generic board-list fallback. A card's explicit host must match the configured local host.
Remote or unscoped owners and failed/malformed process reads are UNKNOWN.
A current durable cycle refusal is separately measured as cycle-blocked, even
with a live pane; it is never described as process death. Malformed cycle
metadata is UNKNOWN. Otherwise only a successful process census proving a missing session or a foreground
login shell establishes down. Heartbeat expiry, old scrollback, quiet agents
and busy foreground subprocesses do not establish down. A missing card uses the same measured duration; missing preservation metadata still prevents release.

The first confirmed down observation starts a measured clock. The deployed
sweep uses 30 minutes when the owner holds any eligible P0/P1 work, otherwise
four hours, for persistent attention and release eligibility.
These inferred down/missing/cycle-blocked classes remain observe-only, including
when release mode is selected. Unknown evidence or a new launch generation
restarts the duration proof. Deferred/parked work can raise owner attention
after the measured threshold, while ownership, status and parking gates remain
unchanged. ASK/desk decisions remain excluded. The deployed operator-only
policy never releases inferred-down work.

Release mode applies only to a recorded operator stop plus a successful local
process observation proving the owner down. A live or unreadable process cannot
be overridden by a stop file. This authoritative class gets immediate attention;
release becomes due after the same measured priority threshold for ordinary
and parked work in open, hooked,
in-progress, blocked and deferred states. ASK/desk-class items (an `ASK ` title,
an ASK label such as `desk`, `needs-stiwi`, `decision-needed` or
`blocked:human`, or a human blocker) are decisions held for a person, not
capacity: they stay with their owner and stay visible. A `DESK:` title prefix counts the
same as `ASK `. Release read-back compares only the governed fields (status,
priority, labels, deferral, title, notes and similar), never derived counters
such as `comments_total`, which the release's own comment changes. An earlier
release recorded as UNKNOWN fences its owner until an exact read-back proves it:
no assignee, and this release's own preservation comment present. Only then is
it settled as released. The release journal keeps one entry per item. Inbox recipient assignments
remain unchanged. Stop-record identity is part of the generation rechecked
under the lifecycle lock; relaunch or changed stop evidence prevents release.
Unassignment changes no title, notes, gate or deferral. In-progress work also
returns to open in the same revision-fenced write, because unassigned
in-progress work is on no plate and outside ready work. Open, blocked and
deferred work keep their status (aegis-byt). This class has its own pass bounds:
one keyed notice per stopped owner and stop generation (at most 10 per pass),
and up to 40 releases, with 60 seconds for notices and releases together.
Read-backs have separate time, so slow ones cannot use up those 60 seconds; see
[supervision](cli-supervision.md) for every limit. A whole stopped harness therefore
drains in one pass, not one item per two intents. Within this class work is served in
priority order (P0 first), so the cap never leaves ready P0/P1 work behind
parked lower-priority work. Notice bodies start with
their marker, which is what every receipt reader matches; a body that does not
would read back UNKNOWN and permanently refuse release. A dated stop
can be recorded with `st agent stop NAME --resume-at ISO8601`; this requires a
future timestamp with timezone, and cannot be combined with `--after-turn`.
Existing undated stop records remain readable.

Attention persists in `<crew-root>/stranded-work/attention.json` until the item
is parked, reassigned, closed or its owner is observed live. An acknowledged
error message does not clear attention. Each episode has one keyed durable
ERROR to the host's live administrator, even if the owner's lead is stopped.
Missing/ambiguous lead routing refuses and leaves attention retained. Previous
episodes are archived before replacement. Unknown delivery always prevents
release. For an inferred-down owner it is only read back, never resent. For an
operator-stopped owner it is read back first and then resent, at most three
sends in total for each stop generation. A later read-back that proves delivery
allows release without another send.

Confirmed down observations also use the existing opt-in owned-work graph
publisher and its held-work brief reader. The existing reader joins lifecycle
facts to owned work and retains expired evidence visibly as UNKNOWN. This is
the persistent brief attention surface; it requires that deployment's normal
publisher and reader binding. Installing this source does not enable the graph
publisher or prove live brief delivery. Private checkpoint bodies are not
published. Operator stop intent is not cleared by a process observation.

Release takes the same per-owner lifecycle lock as launch, stop and cycle,
then reads the exact item revision and rechecks process/intent evidence after
checkpoint metadata acquisition. A sanctioned concurrent launch is serialized;
an item change is fenced by the server revision. The Seeds adapter sends one
`update --assignee= --if-revision=REV
--transition-comment=COMMENT` transaction. The comment names the original owner,
first confirmed down time, retained workspace, branch or detached commit,
and original item notes/comments as the checkpoint pointer. Trees, branches,
notes and comments are never removed. Missing workspace/ref metadata refuses
release. Unsupported trackers have no generic-update fallback.

An exit-4 conflict means nothing was written. Other failed/indeterminate
releases retain their intent on disk and cannot be automatically retried.
Success requires exact item and atomic-comment read-back and preservation of
every other original field except the revision and modification timestamp. Operator recovery
must reconcile the retained marker against the selected board before admitting
another write. No deletion, process launch, unassignment inventory or live
sweep is performed by the offline tests.
An uncertain release also refuses a new launch for that owner: otherwise a
timed-out request could commit after the new process starts. Reconciliation of
the retained revision/marker is required before that lifecycle hold is cleared.

Rollback is to disable this opt-in sweep through the normal managed rollout
and revert its source through the reviewed lane. Existing attention/audit files
and preservation comments remain evidence. Reassigning any already released
item is a separate explicit, revision-aware decision; rollback never guesses
an old owner or deletes a worktree.

## Local stopped-owner delivery receipts

For local inbox sends, a saved ceiling, expiry or process stop triggers a
check against current crew and pane state. A working or cycling recipient
keeps the message without an ownership warning. Uncertain liveness warns
without escalating. A deliberate stop, confirmed absence or current idle
ceiling still triggers escalation. When the lead is down or at a ceiling,
the notice goes to the sole confirmed live administrator. If that choice
is ambiguous or unavailable, the notice stays pending.

Crew and inbox delivery both recognize the Codex queue footer as busy even
when the working indicator has scrolled away. If a turn starts after the
initial check, either a busy deferral or a verified Codex submission for
that pane and message cancels the inferred warning and lead wake. A deferral
keeps the unread pointer. An explicit operator stop still takes precedence.
The graph publication diagnostic follows the local decision. An UNKNOWN
publication supplies no evidence of a stop.

To check a rollout, verify the serving revision on each sender and count
distinct durable receipts over a full working day. For each local send,
record only whether stderr contained the recipient ownership warning
(`stopped-owner:` followed by the recipient), and whether delivery was
live, deferred or unconfirmed. Match it at send time against independent
process and active-turn evidence or a current operator stop. Discard pane
text and message bodies. Count missing or conflicting evidence as unknown.
Report total receipts, coverage, confirmed working recipients, live
deliveries, deferrals, warnings on working recipients and unknowns separately.
Require zero warnings on working recipients and an observed warning on an
operator-stopped control. A graph publication error alone is no such warning.

The local owned-work outbox saves a returned receipt ID in its existing
`attempting` record before reading metadata. A later process recovers that ID
with an exact receipt read, including a receipt already closed by its recipient.
Failure of that point read stays UNKNOWN; it never falls back to history or
permits a second send.

If a delivery reply was lost before its ID could be saved, the native Seeds
reader selects only identities matching that event's opaque marker. The query
has a three-row ceiling; multiple matches, reaching the ceiling, malformed
metadata, or incomplete transport refuse reconciliation. A unique result then
uses the same exact metadata reader. Closed receipts remain eligible. Other
receipts' descriptions and comments are never hydrated for this lookup.
A positively selected legacy store uses its SDK recipient-and-marker filter
with the same three-row ceiling and explicit completeness checks. An unavailable
reader remains UNKNOWN rather than enumerating all recipient history. Adapters without the optional point-reader capability
retain their declared adapter behavior; no cross-adapter cost claim is implied.
This source change does not enable a lifecycle publisher or admit a runtime
measurement cohort.

## Stats-hook publication pacing

With lifecycle publication enabled, an unchanged stats hook can skip publication
when a verified local head receipt covers the same graph projection and this
agent's observation is acknowledged. An unchanged partial head can remain quiet
for an acknowledged agent while a pending agent's own hook retries delivery.
Local lease renewals do not change those observations until the
existing five-minute graph heartbeat is due. A skipped hook does not reread,
validate or renew remote evidence.

Missing, legacy, changed or unacknowledged receipts use the normal flush and
readback. Stops, launches and due heartbeats still publish, and explicit lifecycle
and tend flushes retain their remote rollback and revision checks. No failed
delivery is acknowledged locally merely to reduce traffic.
