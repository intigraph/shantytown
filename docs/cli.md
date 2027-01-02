# shantytown — the CLI

> Stiwi, 2026-07-16: *"there needs to be a cli and a primer"*.
>
> Gas Town ships ~110 commands and we measurably use a dozen. This is not a smaller version of that
> list. It is **the short set**, and the discipline is that each command earns its slot — the count is
> now pinned by a test (`tests/test_command_count.py`), so a new command either updates the docstring
> and this doc, or fails CI.

## Where each command is described

This page lists every command, the output flags and the exit codes. Each
group of commands has its own page:

| page | covers |
|---|---|
| [Starting a session](cli-session.md) | `st prime`, `st anchor` and `st attach`: what an agent reads when a session starts, and what a launch must prove. |
| [Dispatch and intake](cli-dispatch.md) | `st go`, `st sling` and `st task`: how work reaches an agent, how intake is ranked and what stops a dispatch. |
| [Work items, gates and cost](cli-work-items.md) | The commands under `st work` that change an item, hold it behind a gate or account for what it cost. |
| [Creating and running a crew](cli-crew.md) | `st fleet init`, `st fleet start` and the commands that choose each agent's program, account and host. |
| [Pane states and stops](cli-stops.md) | How `st` reads a pane, what each state means and how a stop is decided and recorded. |
| [Messages, memory and history](cli-messages.md) | `st inbox`, `st work directive` and `st agent memory`: what is delivered, what is kept and what is archived. |
| [Supervision, holds and budgets](cli-supervision.md) | `st fleet watch`, `st fleet tend` and `st fleet hold`: what supervision reports, what holds launches and how accounts are paced. |
| [Health and tooling](cli-ops.md) | `st ops doctor` and `st ops provision`: what is installed, what is stale and which credentials a session needs. |
| [Pushes and pull requests](cli-repo.md) | `st repo push` and `st repo pr`: where a push may go, what a pull request is checked against and how merged work is recognized. |

## The whole surface

```
st prime [agent] [--brief|--section NAME] [--static] [--json]
                              tool primer plus bounded, read-only crew and anchor summary
st anchor [--short|--events|--harness]
                              who am I, what's on my plate         <- the anchor
st go <item> <agent>          dispatch. this is the one that matters. the agent is required.
st sling <bead>                  hand a beaded design to the executive for scheduling.
st inbox <agent> <message>    put a message in an agent's inbox (send-keys; -d persists)
st inbox [--count|--read|--read-id ID]
                              read or acknowledge your own inbox
st haul handoff --reason context|oversize|blocked|failing [--note ID DONE LEFT ...]
                              end a bound haul with a checkpoint (docs/ephemeral-agents.md)
st task <title>               create a work item
st crew [--count] [--wide]    who exists, state, role, assigned title, WHO IS FREE
st attach [agent]             attach to a crew member — STARTING them if down (pane+socket resolved)
st attach --no-start          attach only if already running; never create a session
st work                       the item and the board
  item <show|update|comment|close> <id>
                              exact-ID operations on the configured work tracker
  recheck <item> unblocked    remove lapsed gates and verify the item reopened
  recheck <item> still-blocked --who <party> --reason <condition> --recheck-at <future RFC3339>
  repool <item>               hand an item back to the pool: status -> open AND
                              assignee cleared, one verified write. Clearing the
                              assignee alone leaves it in_progress — off `bd ready`,
                              every haul, and every plate at once.
  defer <item> <kind> --reason-file <path|->
                              park work with exactly one structured blocker kind
                              (`bead|human|access|external|parked`) and a durable
                              reason naming its referent/re-test condition
  hold-feed <agent> --until <UTC|closed:id> --reason-file <path>
                              hold automatic feeds only; --status/--clear inspect/release
  cost [bead] [--sync]        parser-owned cost reads and closed-bead/metric publication
  triage [item ...]             preview Jev board suggestions; --publish comments only
  dream [--run]               inspect or run one bounded spare-capacity reflection cycle
  jobs [new|declare|list|check|run|history]
                              jobs declared in Quipu ([jobs] graph); `new` writes one
                              (--weekly DAY HH:MM | --every), Chaski fires it; `declare`
                              writes one Chaski ScheduledJob node (enabled false) and
                              prints the job_digest to pin. Cron and
                              interval job files are refused; other <root>/jobs/*.toml
                              files are deprecated; see docs/jobs.md
  directive [list|mark|dismiss|track|flush|reclassify]
                              operator messages st captured verbatim; mark/track confirm a Directive
  grant [show|assign|clear|stats|replay]
                              unsigned observe-only job grants; see grants.md
st agent                      one agent
  new <agent>                 create an agent from a card
  spawn --pool <status|size N|config|priority-slots N|config|pause|drain|resume>
                              see and manage the ephemeral pool: runtime size, the slots only P0 may
                              use, pause (spawns queue),
                              drain (spawns refused, live jobs finish), resume. docs/ephemeral-agents.md
  spawn --ephemeral --job apply --item <id> --repo OWNER/NAME --ref SHA --limit GROUP --tags TAGS
  spawn --run-apply  # inside an apply job only: its one recorded request, once
  spawn --clear-apply NAME --reason TEXT  # allow applies again on the group NAME left with an unknown outcome
  spawn --ephemeral --job <review|merge|triage|task> --item <id> [--harness] [--repo R --pr N | --no-pr]
        [--summary BRIEF | --summary-file FILE] [--read-only | --no-read-only] [--hold [--hold-kind KIND --hold-reason SENTENCE --hold-until END]] [--allow-root REASON]
                              an EPHEMERAL agent for one job, managed by the administrator or a lead
                              (other roles may queue one if [ephemeral.spawn_roles] names them):
                              own worktree, deadline + turn/context budget, counted in the cap
                              and the governor, reports its verdict to the administrator and the
                              item, then is torn down. Over cap it QUEUES a ticket
                              that the job end paths drain, routed by harness cap and --track
                              share. When the last job exits with no tickets or saved capacity
                              offers, an eligible non-recruiting pool asks its local administrator
                              to check ready work. The durable inbox request stays unread after
                              the live nudge. A pending or unconfirmed request suppresses repeats
                              for that administrator in the same inbox. Files and Forgejo share
                              one file inbox. Seeds and message windows use distinct stores.
                              Routes without keyed delivery (beads and br) skip the
                              request. Before delivery and again before the live nudge, the
                              pool checks the original local administrator card, governor
                              and holds. A failed check cancels an unsent reservation or
                              leaves an already delivered request in the inbox without a nudge.
                              Tasks can request --max-context-k N in thousands of tokens
                              up to the harness ceiling in [ephemeral.max_context_k_override].
                              A queued job follows its item's priority. --priority N puts it above
                              the item, needs --priority-reason TEXT, and is refused below it.
                              Jobs are denied sudo, su, doas and admin osascript in their harness
                              settings; --allow-root REASON (administrator only) lifts that.
                              --reclaim REASON marks the job sent to free disk: one such job at a
                              time may launch below [ephemeral] disk_floor_gb (docs/ephemeral-agents.md).
                              --list and --pool status say when this host gives jobs root, or that
                              it is UNKNOWN (`sudo -n true`, run by st at a launch, kept for a day).
                              A job whose harness settings differ at --report from what st wrote
                              ends failed, its item unfinished, the changed files named on it.
                              A task job REFUSES without --repo OWNER/NAME (also when
                              only --checkout is given): it would get no source worktree, and
                              nothing is queued or launched. --list (lost starts first) · --list --stranded [--json] · --stop NAME|TICKET · --retry NAME
                              · --startup-failures (unverified Codex launches, once each)
                              · --report (by the agent) · --reap (tend) · --drain
                              · --requeue TICKET (a dropped or cancelled ticket, with its text and overrides)
                              · --recruit [--event FILE] (fill free slots from ranked ready work; [ephemeral] recruit)
                              · --drain-events FILE (chaski pr-lifecycle events and old/conflicted/red PR triage, idempotent).
                              · --draft-jobs FILE --draft-jobs-forge github|forgejo --draft-jobs-outbox JSONL
                              (atomic draft_jobs snapshot for chaski stale-draft finishers).
                              · --live-jobs FILE (atomic chaski.live-jobs/v1 snapshot of
                              every live and queued job, for chaski's PR state backstop).
                              Add --investigate-alerts to admit non-PR triage from a protected
                              investigate-alert.json in the controller root. The poller must
                              atomically replace this root- or controller-owned file without
                              group or other write access. Require a complete observation within
                              600 seconds, the configured board graph and a unique active
                              alert matching the request's fingerprint, onset and item.
                              The item must be open and assigned to the observed keeper.
                              Require a private controller-owned alert-intents directory (0700).
                              Omit the flag to hold queued alerts. Replay the event to retry.
                              Events must be normalized investigate-unacked job requests; the
                              producer's own wire shape and event-ID scheme stay with it.
                              Admission pins the proven board graph. Dequeue, the evidence
                              child and the summary must reach that same board.
                              Recheck the alert and its owner after governor admission before
                              reserving the episode, before launch setup, and after pane setup
                              immediately before runtime start. After the final owner read,
                              verify the saved job against the original binding and episode
                              reservation again. Changed or unknown eligibility stops launch
                              and any new pane is torn down. From the reservation on, every
                              read and write of the job record is checked under the ledger
                              lock against the reserved binding, ticket claim and state. A
                              missing, unreadable or rebound record is refused for good:
                              nothing more is written, stopped, killed or sent, and the
                              record and any new pane are left for a person. A refusal after
                              runtime start returns "could not tell". Later cleanup passes
                              also leave a launching or ending alert job alone when its record does
                              not match its reservation, and keep its evidence and slot until
                              its pane is gone. This does not detect a pane replaced under the
                              same name while the record is unchanged. The episode
                              stays reserved even if launch fails or the controller crashes.
                              A queued alert is dropped, releasing its intent, when its item
                              closes or goes missing or no replay passes a recheck for 24h.
                              A replay after launch, also after the job is archived, must
                              match the original item, request and stored job reservation.
                              A mismatch holds the event. An intent left by a crash before
                              enqueue, with no ticket or job, is released on the next replay
                              once it is an hour old.
                              · --close-superseded REPLACEMENT_PR --head SHA --summary REASON (guarded PR-triage closure).
                              docs/ephemeral-agents.md
  stop <agent> [--reason]     stop it, and RECORD that it was deliberate
  harness <agent> [claude|codex]
                              convert one agent to another harness: writes the card (with a
                              .bak), refuses a role the deployment pins, and relaunches with
                              `--now`. Omit the target to report what the card runs
  account <agent> [name]          select account, harness and default model; --now queues a safe cycle
  cycle <agent> [--self]      clear an agent's context WITHOUT destroying its runtime:
                              checkpoint -> stop -> relaunch -> re-dispatch. `/clear`
                              drops bypass into MANUAL; this keeps it. --self REQUESTS
                              your own cycle (an agent cannot stop itself), honoured
                              by `st fleet tend`. --allow-loss to cycle over unsaved work.
  advise <agent>              keep or cycle at a handoff: depth, measured cache TTL and
                              idle time, and any posted relatedness signal. --related P
                              / --decision keep|cycle --by WHO posts one. --json.
  input <agent>               what's in their input box: EMPTY | TYPED | GHOST, with the
                              capture evidence. --clear (typed only) --dismiss. NEVER submits.
                              UNKNOWN distinguishes ambiguous Codex prompts from missing
                              prompt styling. NO-BOX means no composer frame was detected.
                              Codex multiline clear verifies the empty placeholder;
                              BUSY refuses editing, and no repaint stays UNKNOWN.
  ask <agent>                 the QUESTION they're blocked on: prompt, the command being
                              approved, and the numbered options VERBATIM. read-only.
  answer <agent> <N>          select option N. refuses on a pane that isn't on a picker,
                              echoes what it selected, and records who answered.
  log [agent]                 what happened
  memory <agent> <capabilities|inspect|read|query|export|commit|deliver|stage|sync>
                              explicit versioned memory transport; no native root replacement
  history <agent>             captured transcripts, and whether the source survives
  failure <agent>             a StopFailure hold and its record. --clear --reason TEXT
                              retires it with a receipt (administrator or operator,
                              never the held agent); delivery resumes next tend pass.
  remote {list|pair <agent>}  discover existing Codex servers or request a manual pairing code
  stats [agent] [--files]     files/skills plus provider tokens and cache dimensions
  stats --graph               graph-context adoption: what share of dispatches carried a
                              quipu node, what share stated a reason for having none, and
                              which agents have never cited one. A read over a ledger, so
                              it is a flag here rather than a verb of its own.
st fleet                      the whole crew
  start [--mode lite|heavy]   BOOT the town by mode: the admin alone, or every card. idempotent
  start <agent>...            bring up exactly these agents (already-up is a SUCCESS, not a refusal)
  tend                        supervise the crew: respawn what DIED, never what was RETIRED
  tend --reauth               relaunch every AUTH-DEAD agent (run AFTER the operator re-logs in)
  tend --target N             respawn only toward N LIVE agents (scale UP on loss; never stops a surplus)
  tend --directives           every operator directive: PASS / FAIL / UNKNOWN / UNCHECKED, with evidence
  roles [--check|set|band|sync]
                              the hierarchy: show it, verify it, write it, import it.
                              `band <agent> <first|normal|support|last>` writes the
                              SURVIVAL band — which agents a usage throttle spares.
  init                        scaffold a NEW deployment (wizard): store, cards, hooks, config
  hold gaming [--clear|--status]
                              defer heavy builds during gaming by default;
                              --launch-status / --builds-status split the exit code
  halt [--set --reason R [--until T] [--resume-below P]|--clear|--status]
                              fleet halt: no feeds, stop-hook wakes or ephemeral launches
                              until T, until usage < P, or --clear; [halt] at = auto-enter
  window plan|drain|clear|release|abort <id>
                              transactional fleet-maintenance ledger + relaunch lease
  dashboard [admin]           live, tier-scoped view: roster/state/work, self-refreshing
  reclaim-builds --item ID --reason TEXT [--apply]   emergency cleanup of ended jobs
  watch [--peer|--metrics]    one liveness pass on the PEER host's administrator
st repo                       a shared project repo
  worktree <repo> [agent]     provision an agent's isolated worktree off a SHARED project repo
  push <repo> [agent] --branch <destination>  push wt/<agent> to EVERY remote; requires explicit destination
  context <query>             what code should I be looking at? (bobbin)
  pr <owner/repo> --bead <id>  advisory overlap inventory; --create opens ready unless --draft
  pr <owner/repo> --renew-hold N [--forge github|forgejo] [--dry-run]  explain a held PR
st ops                        the installation
  hygiene [paths ...] [--roots] [--json]  inspect repository coverage and unpushed work
  doctor [--install]          what's installed, stale, missing (out-of-box)
  provision [agent]           register Quipu tooling for local crew without launching
    --instruction-report     compare composed graph instructions and tooling bytes without provisioning
  subscribe                   watch quipu entity events; route governed workflows to the admin
  hooks <register|list|check> keep tools' registered hook bundles rendered, and check they are
  help <topic>                rationale pages: handoff/cycle, haul, inbox
st <launch cmd> --despite-hold  launch THROUGH a full gaming hold, for that one command
```

PR event draining discovers CI triage from `filter=latest` check runs for the
current head. Only completed `failure`, `timed_out` or `action_required` checks
recruit CI repair; cancelled and pending reruns do not. Commit status failures
also remain eligible. A CI triage launch is attempted once per repository, PR,
head and failing check set, including a launch that made a job which failed. A
spawn refused before any job existed (the review cap, the governor, a full
pool) ran nothing, so it is offered again on every drain until it expires, and
the lead of the item's assignee gets one inbox notice per PR, head and refusal
class (the refusal text with its numbers collapsed, so a count or a time in it
does not notify on every drain); an expired refusal is not offered again. A failure whose only failed
steps are PR-metadata steps (`Conventional squash title`) that the PR's
current title now passes is settled `title-fixed-awaiting-event`: no job is
rerun (a rerun replays the old title) and none is recruited. The next edit or synchronization reruns the separate
`pr-title` check. A title that still fails gets the usual repair. Every drain
reads the latest runs for that head. The suite runs independently, so a
failure outside the metadata steps (or a title that fails again) reopens
the event and recruits the usual repair once. A recheck the reads cannot prove leaves the settlement
standing and the drain reports UNKNOWN. A new head or changed failing set is eligible again. Old `ci-red` triage events in the stream
cannot override the current check state. Age and conflict triage keep their
separate discovery rules.

Cycling leaves the existing clone and worktrees on disk. Clean unpublished
commits are reported without blocking when the push authority guard refuses
publication, just as during a measured remote outage. The authority check is
shared with `st repo push`; cycling never grants push permission. Preserve the
branch and arrange publication to an authorized peer. Uncommitted work still
blocks, and the durable checkpoint requirement still applies.

For tracked files deliberately modified by each installation, commit a
`.st-per-install` file at the repository root containing one exact relative path
per line (blank lines and `#` comments are allowed). For example:

```text
# Generated host wiring; do not publish the local modification.
scripts/hooks/pre-commit
```

Only unstaged modifications to existing regular files named by the committed
manifest are exempt from the cycle loss gate. The verdict names them as
`per-install, not loss`. Staged changes, deletions, renames, symlinks, and edits
to undeclared paths still block. Invalid entries (absolute paths, traversal,
globs, or the manifest itself) disable the exemption. Local edits to the manifest
do not change the policy. No file or index flag is changed; refresh/staleness
checks continue to see these modifications.

Context occupancy hints are opt-in in `shantytown.toml`:

```toml
[session_budget]
context_window = 1000000
context_threshold_pct = 50
context_hard_pct = 70
context_nudge_pct = 35
context_nudge_repeat_seconds = 120

# Administrator incident policy: first reminder at 250k of the declared 1M,
# then at 350k, 450k, etc. Workers retain the global cadence.
[session_budget.context_by_role.administrator]
context_nudge_pct = 25
context_nudge_step_pct = 10

[session_budget.context_by_role.lead]
context_threshold_pct = 60

[session_budget.context_by_agent.alice]
context_window = 200000

# Capacity of the model a harness runs, for every card on that harness,
# including ephemeral agents. Agent and role declarations still win.
[session_budget.context_by_harness.codex]
context_window = 258400
```

Declare the actual deployment window; transcript model names can omit window
variants. Role and agent overrides inherit global settings; an agent override takes
precedence over its role, and an agent override without a `context_window` keeps
the window its role declares. Use harness windows for mixed-harness crews and agent
declarations for exceptions. An explicit fleet window would otherwise also apply
to harnesses whose transcripts report their own capacity. Without an explicit window, Codex uses the server-provided `model_context_window`
from the same usage record. Claude needs a declaration; missing capacity reports
UNKNOWN. Enabling any context setting enables coverage for the whole crew:
otherwise undeclared agents use a 50% threshold with no assumed capacity. A
role/agent-specific capacity is never borrowed by another agent. Omitting all
context settings leaves hints disabled.

The existing PostToolUse capture hook reads the latest turn's input occupancy,
including Claude cache tokens, and adds nonblocking preparation reminders during
long turns for every role, including administrators. `context_nudge_pct` defaults
to 15 percentage points below the hint (or half the hint for thresholds below 30%).
Reminders repeat every `context_nudge_repeat_seconds` (default 120, range 1–3600),
or after another five percentage points. Explicit nudge percentages must be below
the hint. Optional `context_nudge_step_pct` (finite, greater than zero and below
100) replaces timed preparation repeats with milestones anchored at the nudge:
25 with step 10 means 25%, 35%, 45%, and onward. A late first observation at 26%
still repeats at 35%. Elapsed time alone does not repeat this preparation advice.
Stop's soft/hard decisions and bounded exceptions retain their existing cadence.
Omit the step to retain the existing worker behavior. This setting inherits
through role and agent overrides like the other context settings.
Session changes, compaction below the nudge and threshold crossings re-arm
feedback; busy observations do not postpone the next reminder. Unknown or invalid
capacity never becomes a percentage.

Stop also emits early preparation advice and repeats ordinary handoff hints at
the configured interval. Tool reminders never call Jev, suppress Stop decisions,
extend a bounded exception or schedule a cycle. Jev exceptions still expire after
ten minutes or five percentage points; the hard limit still has no override.
Tool feedback scans at most the latest 2 MiB of transcript, never a partial first
record. Usage outside that bound stays UNKNOWN until a fresh record arrives.
Live acceptance requires both the installed capture hook and a fresh usage event;
source tests alone do not prove delivery to a running administrator.
The [compact checkpoint template](guides/context-cycle.md) gives one request command;
`--checkpoint-file` saves the handoff, so a separate comment is unnecessary.
With [capture levels](configuration.md), restricted handoffs stay local and
the item receives at most a pointer.
Explicit checkpoint and graph pointers avoid repeated discovery/refusals.
The resume hook emits the saved brief in the `SessionStart` JSON
`hookSpecificOutput.additionalContext` field, like the anchor hook, and consumes
it once. With no pending brief it emits nothing.
They name `st agent cycle --self --checkpoint-file <notes-file>`; they never schedule
that cycle or latch a work ceiling. Finish critical work before checkpointing.

Before ending the turn for a cycle, stop or await only your own running background
tasks. Claude agents use `TaskStop` for their running tasks; Codex agents inspect
with `/ps`, then stop or await their running processes. A remaining background
shell is reported rather than stopped. For automatic in-place cycles, known
shells wait one quiet observation; unknown Codex shell ownership waits two.
The next quiet pass may perform a soft clear, preserving the process and its
tasks. This grace cannot authorize a process replacement, runtime update,
busy pane, typed input or stopped agent. The resume brief records the shell
observation, including UNKNOWN when no shell list is available. Optional bundle
custody failures are warnings in that brief; dirty and reachable unpushed work
still refuse under the normal Git guard. While a fresh, unrefused request is pending,
Stop advice and self-feed stay silent so the pane can reach idle. A timeout,
transport failure or indeterminate preflight is recorded as `unknown`; the
original request stays pending for the next natural tend tick. The detached
waiter returns rather than retrying an unknown preflight in a loop. No new
retry map is created. A deliberate stop before or during preflight refuses
only the cycle request being served. The agent stays stopped and any replacement
request remains pending. Tend records terminal refusals (including policy and
governor refusals) as `refused`, archives the request in
`notify/cycle-refusals.jsonl`, then withdraws it within one tick. The separate
`notify/cycle-refusal-outbox.json` retains worker notification evidence until
the pane accepts the refusal reason, blocking paths, and instructions to fix
the cause and submit a new request. Failed delivery retries next tick without
keeping the agent cycle-blocked. A new cycle requires a new request. Stale
requests resume normal advice; automatic requests do not silence it.
Refusal notices include exact inspection and push commands. The outbox path
that tend calls throttles repeated same-reason deliveries to thirty minutes.
A throttled event stays in that outbox until delivered; failed delivery still
retries on the next tick. Delivery never re-schedules a terminal cycle.

Automatic tend/haul selection, resumes, reassignment and deferral release skip
frozen items, even after their defer time passes, and report `held: <label>`
with a held-item count in the census. In `shantytown.toml`, `[haul]`
`frozen_labels` defaults to `["hold", "ceremony", "revision-pinned"]` and
`frozen_label_prefixes` defaults to `["hold:", "ceremony:", "revision-pinned:"]`.
Either list can be replaced to declare deployment-specific labels or prefixes;
matching is case-sensitive. `[haul] receipt_labels` names automatic receipts that are [not ready work](cli-stops.md#ask-records-do-not-enter-worker-hooks). `[haul] frozen_items = ["project-123"]` (default `[]`) also freezes exact item IDs without item writes; IDs start with an ASCII letter or digit and contain only ASCII letters, digits, `_`, `.`, or `-`, and unknown IDs are allowed. Frozen items retain their status, owner and revision.

Each tend tick retries wakes for idle, live crew with admitted ready plate work,
excluding ephemeral jobs and respecting feed holds and budget/input gates.
The known feedback-draft panel is dismissed using its `0` action after a fresh
footer check. Three consecutive idle observations with the same ready item page
the administrator; a failed page retries next tick. `notify/idle-work.json`
retains the episode and count idle for more than 15 minutes. The duty metrics
exporter publishes `shantytown_crew_idle_ready_over_15m` and its observation
timestamp; continuously idle ready work also pages after 45 minutes (the 15
minute threshold plus 30 minutes). Busy observations reset the episode.
The normal fleet tick publishes after idle observation. When launch admission is busy,
the fleet owner observes idle work before publishing the duty census, without
claiming work, waking agents, dismissing panels or paging. Unreadable inputs
leave the last complete count and its original timestamp unchanged. Both remain
visible after a failed read. Always check the timestamp before using the count.
A missing observation or one older than the freshness window means current idle
work is unknown, even when the last count was zero. The window is two 12 minute
tend intervals plus a 10 second run allowance, 1450 seconds, so one late or
incomplete run is not a gap; the exporter publishes it as
`shantytown_crew_idle_ready_freshness_seconds`. The two rolling gauges expire
after that window. A longer gap also restarts consecutive observations.

A failed read publishes
`shantytown_crew_idle_ready_census_failure_timestamp_seconds{stage,reason}`
with the failure time, until the next complete observation removes it. The
stage is one of `setup`, `workers`, `anchors`, `continuations`, `leads`, `ready`,
`admission` or `publish`. The reason is one of `timeout`, `partial`,
`pane_unknown`, `unreadable`, `malformed`, `invalid` or `error`. The tend log
line names the same pair, never exception text. The note lives in
`notify/idle-work-failure.json`, apart from the retained census.

A pane whose state is unclear is read once more after 3 seconds in the same run,
only that pane. All second looks of one run share a limit of 10 seconds. If the
pane is still unclear, the limit is reached, or an idle worker's wiring is
unreadable, the count stays unknown (`pane_unknown`) in the normal tick and in the
admission-busy one alike. It is never zero and never a count without that worker.
A normal tick still wakes the workers it could read. The note's `workers` and the
log line then name each such worker with `pane_unclear`, `pane_unreadable`,
`wiring_unreadable` or `second_look_timeout`; neither holds pane contents, and the
metric labels do not change. Each second look appends one row (`at`, `worker`, and
`result`: `clear` or `still unclear`) to `notify/idle-work-second-looks.jsonl`, also
when the count succeeds. A worker that is often still unclear points at how its pane
is read, not at the count. Failure to write a row does not affect the count.

Two gauges cover the 24 hours ending at the idle observation timestamp.
`shantytown_crew_idle_ready_crew_seconds_24h` sums the earlier idle-ready
headcount times elapsed seconds between adjacent observations at most 1450
seconds apart, clipping at the window boundary. This includes rotating agents
and short episodes. Divide by 60 for observed crew-minutes.
`shantytown_crew_idle_ready_coverage_seconds_24h` sums those same elapsed
seconds once per fleet, including intervals with zero idle crew. Divide by
86400 for coverage. Missing time is unknown. Zero coverage gives no estimate.

Tend checks Codex rollouts for the launched card before recovery and once after
delivery, without waiting. Only a matching worker and serve marker in a user
message on the same started turn confirms a start.
A Codex serve without a matching receipt observed within 30 seconds becomes
`START_UNACKNOWLEDGED`. On the next tend tick, if that crew pane remains idle
with the same admitted work, tend re-serves that item through the normal input
and budget gates. Each failed serve gets at most one linked retry; a failed
retry starts its own recovery. The audit's `retry_of` links re-served input,
still-unacknowledged receipts, and turn-start receipts to the original serve.
Two consecutive unacknowledged serves (the alerter's default threshold) page
the administrator once with worker, failure count, first failure time, and the
latest item and serve ID; failed pages retry. Pages never list all serve IDs.
Stopped workers are excluded from reconciliation, recovery, and the failure
metric. Relaunching a worker resets its recovery window using the launch stamp.
Items confirmed closed or assigned elsewhere are excluded from recovery and
paging. Unavailable item reads retain failures and the page labels an affected
item `UNREADABLE`; tracker outages must not silently suppress the alert. Item
state is read once per distinct item per tend tick for workers with failures.
A matching turn start, including a late start, clears the recovery episode and
re-arms paging. Recovery and receipt reconciliation apply only to Codex crew;
other harnesses have no matching turn receipt source. Ephemeral jobs are excluded.
Retries of ready items still pass through the normal claim gate; only confirmed
owned active work skips a new claim. The duty exporter
publishes `st_feed_start_unacknowledged_total{worker}` alongside the existing
`shantytown_crew_idle_ready_over_15m` gauge.
This does not relax the waiter's busy-pane or background-task checks.
The detached waiter uses an interpreter verified by the installed-hook resolver
and starts from `/`, so a repository directory named `shantytown` in the caller's
working directory cannot shadow the installed package. If no usable interpreter
is available, the request remains pending for tend and the spawn reports why.

**How a cycle is performed, and what it costs you.** `st agent cycle` chooses the
least destructive mechanism the agent's state allows, and only the last resort
takes the tmux session down:

| mechanism | what happens | who notices |
|---|---|---|
| in-place clear | the harness's own clear command is typed into the live pane. The process, the session, the MCP kit, the skills and the permission mode are never torn down. | nobody — an attached operator stays attached and keeps watching |
| respawn | the process is replaced; the session, and every client attached to it, survive. | the pane restarts in front of you |
| relaunch | the session is destroyed and a new one started. | **every attached client is detached** |

The in-place clear is the default and needs four things: a harness that declares
a clear command (Claude Code does; codex does not), an agent that is idle, an
empty input box, and — for a card that runs on bypass — a harness that can prove
from the pane that bypass survived. A clear is typed at the same prompt a human
uses, so into a busy pane it queues behind the turn and into a pane with
unsubmitted text it appends to it; neither is a clear, and both are worse than
the slower path. Anything missing drops to respawn, which is still seamless for
an attached operator. `--no-in-place` forces a respawn when you want the process
restarted as well as emptied — a wedged runtime, a settings file it must re-read,
a new model on its card.

While a harness change is pending, the waiter checks input and background
shells using the process still running in the pane. The replacement launches
with the harness on the card. A running shell or an unreadable process or
shell count leaves the replacement request pending.

Before a restart, cycle checks admission under the same account lock used by
launches. A replacement reuses its own live local slot; at the cap that permits
a replacement, but an already over-cap fleet still refuses it. A refused launch
leaves the existing session running and does not record a deliberate stop.
The full stop/start fallback checks launch gates before stopping, while holding
the lock through the replacement.

Cycle's publication check counts only commits reachable from that worktree's
HEAD, so another agent's unpublished branch in the shared repository does not
block it. It prune-fetches the current branch's tracked remote and any peers
explicitly marked `remote.<name>.st-push-allowed=true`, never a declared mirror
(`st-push-role=mirror`). Main's upstream is a
fallback only when neither is configured. Only successfully refreshed peers can
prove publication; deleted branches and stale refs on skipped or failed remotes
cannot. Tracking a fork does not require publishing to the original repository.

**What the emptied session is handed.** A cycle writes a resume brief before it
touches anything, and a SessionStart hook injects it into the fresh context. It
carries the checkpoint, the checkpoint bead, the graph nodes named on the request
and the work item that was re-dispatched — as POINTERS, not contents, so the new
session opens small and knows where to look rather than opening large. It is
delivered exactly once: a brief that survived its own delivery would be re-read
at every later session start, telling an agent to resume work it finished two
sessions ago.

**What a cycle does not resume.** An in-hand item whose Seeds gate has a recheck
date in the future is not put back on the hook. The cycle dispatches the next
eligible item instead, and the brief and the prompt both name the held item, who
holds it and until when. The item, its gate and its checkpoint are not changed.
The brief names a provisional choice. Dispatch checks the plate again, so a
checkpoint that becomes due between reads can resume instead. If the gate state of the
item that would resume cannot be read, the cycle reports it as UNKNOWN and submits
a status prompt, not a dispatch. The gates come from the plate read the cycle
already makes; a board read through the `sd` command line does not carry them, and
keeps the earlier behaviour.

Before accepting a self-cycle, optional Jev advice checks the checkpoint's exact
next step, landed versus local work, and decisions made. Configure
`SHANTY_CHECKPOINT_JEV_COMMAND` as the installed Jev MCP server command in `[env]`;
it falls back to `SHANTY_CREATE_JEV_COMMAND`. The judge sees only checkpoint text,
at most 8192 characters, with a five-second total transport deadline. Its yes
probability must reach 0.75; a lower result triggers bounded missing-piece checks.
These are inferred judgments, not proof that a handoff is correct.

A thin handoff gets one rewrite opportunity per launch when the pane reports
context below the cycle line. Re-running the cycle then proceeds even if the
handoff is still thin. At or past the cycle line, with unknown depth or launch
identity, or when Jev or its telemetry is unavailable, advice never refuses the
cycle. `--allow-loss` also skips the rewrite delay. Existing durable-checkpoint
and work-preservation gates still apply. Automatic servicing does not rejudge
an accepted request; dry runs make no judge calls or quality-ledger writes.

Verdicts are recorded privately in `<root>/checkpoint-quality.jsonl`, including
question/input provenance, probabilities, model, usage, latency, and whether a
rewrite was offered. This ledger is available to decision evaluation tooling;
it does not promote inferred judgments into the knowledge graph.

`st anchor` shows context measurement at startup, and `st crew` shows occupancy
from that session's most recent hook transcript plus a named summary of live
agents with unmeasured context. An agent without a current Stop observation is
unmeasured, even if its window is configured.
Missing, stale or unreadable observations say UNKNOWN. Consumption exceeding
the declared window reports a configuration fault, never a clamped percentage.
A too-large window cannot be detected from usage alone; verify the configured
window against the launcher when enabling this policy.

Assigned titles are shown with `…` when the default `st crew` output clips them
at the terminal width. `st crew --wide` (also `--no-truncate`) prints the complete
title, suitable for piping or terminal scrollback. Control characters in titles
are rendered as spaces so tracker text cannot move the terminal cursor. The
bead-backed roster shares one store/readiness snapshot across its assigned rows;
a new invocation reads fresh work. Seeds roster membership and status validation
share one candidate observation, and capacity reuses the same render. Missing,
unknown-only or nonplain-only statuses keep assignments and capacity UNKNOWN;
a failed read never means an empty roster.

The ten-item plate cap counts actionable assignments. Seeds items in
`in_review` or `awaiting_acceptance` retain their owner and appear as waiting.
They cannot be dispatched or repooled while in either state. Explicit `parked:*`,
`blocked:external` and `waiting-on:human` waits, and items with a known open
blocking dependency held elsewhere, do not consume a slot. `st crew` still
lists their IDs as `waiting` (`plate_waiting` in JSON). An unreadable dependency
never proves spare capacity; work blocked on another item held by the same
owner still counts. Seeds batches external-blocker evidence for the roster,
while assignment admission reads it fresh rather than reusing a display.
Native `sd blockers gate` waits also free a slot when their bounded version-1
ledger proves a future gate. Dates lapse at midnight UTC. Lapsed gates count
again even if Seeds retains `blocked` status. Malformed or unsupported ledgers
keep their slots. Mixed external declarations conservatively count until
their additional edge evidence can be validated.
Wait labels and dependency ownership are board-writer assertions; capacity
admission relies on their accuracy.

Seeds owner projections can retain a bounded successful candidate observation
across unrelated transactions. The scoped change feed must certify its original
watermark before a result is returned. Selected field changes reload those fields;
membership changes restart selection. Missing, partial or changed-store evidence
remains UNKNOWN. No stale answer is returned when the proof fails. Ordinary
query caching and the `ST_SEEDS_READ_CACHE=0` rollback remain unchanged.
Each projection scope makes one fresh initial `/watermark` observation, shared
only within that scope. Its final change-feed proof uses a fresh post-query
head; it never certifies results using only the initial mark. Even a quiet store
requires this change proof. Failed observations and writes that invalidate the
cache refuse the active scope; a new scope must observe again. A write restarts
owner and deferred projections through their existing bounded retry wrappers.
Repeated writes return an incomplete answer when that budget is exhausted.
Bounded timeout recovery still consumes the existing shared retry and time budgets.

In an interactive `st fleet dashboard`, **Left/Right** scroll assigned work eight
characters at a time; **Home/End** show its beginning/end. `‹` marks hidden text
to the left and `…` hidden text to the right. Shorter rows clamp independently,
so End reveals each row's suffix. Agent/state metadata stays fixed; narrower
panes reserve space for the work instead of retaining every metadata column.
**q** or **Ctrl-C** exits and restores the terminal. The current snapshot is
reused while scrolling; only the refresh interval queries the tracker again.
`--once` and redirected output remain plain text without keyboard handling.

The `st crew` tree column uses cached remote refs by default. Landing checks batch exact commit deltas
into bounded Git reads so large unpublished histories do not start one process
per commit. `+N` counts
commits absent from those locally known refs; it does not prove nobody else
has them. Old or unknown-age refs, a failed fetch, or an unreachable remote
produce `?` and qualify cached ahead counts as possibly already pushed.
When one tree has measured differences and another cannot be verified, the
combined cell keeps the uncertainty, for example `-2/+1?`. `st crew --trees`
opts into fetching and pruning discovered worktrees; an unreachable remote
is reported without waiting for a doomed fetch. Refresh your own refs before
acting on an apparent unpushed count. These display qualifications do not
change the raw counts used by the cycle work-protection checks.

`st go` and `st agent cycle` take `--quipu-node NAME` (repeatable) or
`--no-graph-context REASON`, and every dispatch writes one row to
`<root>/logs/graph-adoption.jsonl`. `SHANTY_GRAPH_CONTEXT=require` turns the
default warning into a refusal; a node the graph positively does not hold is
refused under either setting, while a graph that cannot be reached never
refuses — absence and silence are different answers, and only one of them is
the dispatcher's problem.

`st agent stats` keeps its row extensible through `key=value` fields. When at least
one local transcript has a usage snapshot, the row includes
`usage_known=1 usage_in=N usage_out=N cache_read=N`. `usage_in` is normalized
prompt traffic: Claude's base, cache-read and cache-creation fields are summed;
Codex input already includes its cached subset. This makes
`cache_read / usage_in` a provider-independent prompt-cache hit rate. The fields
are omitted—not zeroed—when every matching transcript is unknown.

`st agent stats --task-order [agent]` reports recorded task ordering. Ephemeral
jobs read a controller-owned JSON projection instead of opening SQLite's live
WAL. Trusted capture hooks publish only after commit; the projection contains
one current job task/session and launch generation, at most 1,024 event rows and
64 KiB. Source queries have a 250 ms progress deadline. Publication is atomic;
duplicate cuts never renew their timestamp. Each job retains one generation
file, removed on teardown. Missing, stale (over five seconds), future-dated
(over one second), malformed or mismatched evidence returns `UNKNOWN`.

The projection exposes the recorded verdicts **as of its source cut**. Its digest
identifies those rows, not live-store equality or authenticity. Without an
independently confirmed latest-hook cut, top-level status and freshness remain
`UNKNOWN`, even when a recorded context passed. Environment session identity
selects a report; it does not authenticate a caller. Job projections are always
informational (`use_for_gates=false`); authoritative closure requires controller
evidence. No sandbox write permission or privileged refresh operation is added.
A capture/publication failure invalidates the old projection where possible;
otherwise its five-second expiry applies. Rollback removes projection selection
and publication, retaining the ordinary unreadable-store `UNKNOWN` fallback.

`st agent stats --queue-order --since 24` reports queue refusal and override
counts from complete records in the newest 8 MiB of the retained local feed
audit, filtered by the requested hours and optional agent. Its `coverage` names
the byte interval, file size at open, read limit, excluded prefix, unfinished
tail bytes and observed timestamp range. A suffix report is `PARTIAL`; it is
never a total for the full requested interval or the fleet. A window with no
queue admission records reports partial zero with `queue_admission_observed=false`,
which does not prove enforcement is active. Missing, malformed or unparseable
records remain `UNKNOWN` with null counts. Reading this report changes neither
the audit file nor queue enforcement mode.

`st agent stats --tool-outcomes [--week 2026-W51]` prints one ISO week (Monday
00:00 UTC, default the current week) of stack tool calls as JSON. The tool hook
records one row per harness call ID with the stack families it touched (Quipu,
Bobbin, Yupana, Camayoc and Seeds, including `st work` and `st-context`), its
end state and latency; it never stores arguments. Shell calls are attributed in
every segment, so `$( )`, backticks, `bash -c`, `env`/`timeout`/`uv run`
wrappers and `a && sd ...` lists count. A call with no end hook is `open`, an
end hook without a readable response is `unknown`, and a call with no start
hook has no latency; each is a counted denominator, never a success. Calls are
grouped per ephemeral job, joined to the job ledger's role, harness, item,
verdict and usage receipt, and per crew agent. The start time selects the week
and job, falling back to the end time for a missing start. Both intervals
include their start and exclude their end. Jobs include all observed spawns
in the week plus jobs from the preceding two days with calls in the week.
Spawn-time Seeds and Quipu context is counted separately for those jobs.

Sum the `calls` fields in `jobs` and `crew`, then add `unattributed.calls`
to get `calls.total`. Crew includes the `UNKNOWN` agent. The separate
`UNATTRIBUTED` row counts calls and distinct job agents without a unique
matching name and time interval, including `ambiguous_job_calls`. Family
counts can overlap when one call touches several families.

Each job's `usage` carries `counting_version` beside `total_tokens`, and
`usage_by_counting` sums known job totals within each version only. A Claude
record without the field is version 1, the line sum that counted a message
once per content block, so its totals are not added to version 2 totals.

`reconciliation.balanced` checks arithmetic against an independent count in
the same SQLite snapshot. Check `fully_reconciled` for attribution as well.
It requires balance, a complete ledger read and no unmatched or unknown
agents. The weekly reader streams bounded records through the end of the
ledger. An interrupted scan or invalid record makes `ledger_coverage` partial.
Job counts then describe only the observed records. An unavailable store
has a null `store_rows` and cannot establish a zero-call week. The command
refuses weeks over 250,000 calls to bound memory for latency samples.

Fifty-six. Nine verbs at the top level and forty-seven grouped commands under five groups
(`work`, `agent`, `fleet`, `repo`, `ops`). A group is a namespace and runs nothing, so it earns no
slot; the count is the leaves. The flat spellings from before the grouping (st cycle for
st agent cycle, and so on) still parse into the same handler, print one line on stderr saying
where the command went, and go away in two releases; `ST_QUIET_ALIASES=1` silences the line.
`--dry-run` is on every command that writes, from commit one. The surface grew past the
original eight, each slot on a specific ask — not drift: **inbox**/**task** (the dispatch/tracker
pair, owner-directed), **context** (the bobbin Context protocol), **doctor**
(out-of-box detect/install, Stiwi's direct ask), **subscribe** (the quipu events adapter,
routing governed workflows to the admin), **repool** (the whole hand-back in one verified
write — clearing an assignee alone leaves an item in_progress, which parks it outside `bd ready`,
every haul, and every plate; a hand-back that drops work off the board was the measured defect),
**hooks** (registered hook bundles: a tool declares its hooks once and st renders them into every role's claude and codex settings on every emit, so a regeneration can no longer silently drop them, and `check` reports drift — Stiwi's 2026-09-29 ask, aegis-68j0ys), **defer** (the whole structured park: status, exactly one blocker-kind label, and a durable
reason in one verified action), and **history** (the durable transcript archive: codex writes its
rollouts under a CODEX_HOME on tmpfs, so an agent's sessions — reasoning included — were RAM-resident
and died with the machine; `history` lists what was captured and, per session, whether its source
still exists, because a row whose source is gone is recoverable only from the archive). Each is
named on purpose: this doc once
said "eight" while the code had twelve, and a count nobody enforces is a comment — in the one repo
whose whole pitch is the exact count, that was the bug.

For a bundle's Codex `notify`, each emitted file records an ownership fingerprint
in a comment. Unregistering the bundle removes its unchanged notify value on
regeneration. An operator's replacement and older unmarked values survive:
matching a command alone is not proof that st owns it. Workspace and project
trust rewrites preserve the fingerprint while the notify remains unchanged.

The twenty-sixth is **dream**: the inspect/preview/manual-run surface for bounded
background reflection. Cycles require explicit admission; `tend` never creates
them because an interval elapsed. Status shows the last cycle, rotation and
capacity policy without running supervision. With lead Stop cycles enabled,
`st fleet tend` shows each participating lead's latest result. The owning lead
can file a reviewed batch with `st work dream --file-proposals CYCLE FILE`.
See [Dream](dream.md) for the JSON format and admission rules.

The twenty-seventh is **defer**: the tracker already knew how to hide work, but bare
deferral did not require the deferrer to state whether the blocker was a bead, human,
access capability, external event, or no blocker at all. `st work defer` records that kind
and requires a testable resume condition: `--until YYYY-MM-DD` (day) or
`--until YYYY-MM-DDTHH:MM:SSZ` (exact UTC time), an existing
`defer_until`, or a `resume_when: closed:<id>` / `date:<ISO date>` / `release:` / `installed:` marker. Re-deferring records exactly one active marker; a new condition replaces older markers, retaining their values and prose as inert history. A new `--until` replaces a copied date marker, and a new date marker updates an existing deadline. Without a new condition, the existing gate remains; ambiguous old markers require an explicit condition. It
writes and verifies the reason and condition before changing status, then verifies
status, blocker kind, reason and condition together. An interrupted write returns
non-success with read-back evidence and no automatic retry. An already-deferred
item is only a no-op when all requested fields are present.

On Seeds, `bead` requires `resume_when: closed:<blocker-id>` plus a
`--dependency-reason`. It reuses an existing blocking edge or creates and
verifies one with `sd dep add --done-when closed`. It returns the item to
`open`, clears its date deferral, removes old blocker-kind labels and verifies
the merged notes. The dependency controls readiness, so an explicit `--until`
is refused before any write.
A date-only bead request refuses before writing; no unchecked `blocked:bead`
label is added. Dry runs validate the gate without writing either item or edge.

On Seeds 0.39, `st work defer ITEM external` writes a native `sd blockers gate`.
The caller owns the recheck, falling back to the assignee when the caller is
unavailable. Supply a future `--until` or a date marker to set the recheck.
For an event without a deadline, Seeds supplies its seven-day gate lifetime.
Seeds projects a gate onto `blocked` only from `open`. For active work,
one update keeps the assignee and sets `open`, the reason and the hold
together. This keeps the item out of `ready` even if verification fails.
For an undated event, reopening or replacing a gate uses a temporary
seven-day hold. The command clears it after verifying the native gate.
If interrupted, check the stored date and gate before retrying.
A matching gate that never blocked the item is replaced. While the gate is
active on a blocked item, `st work item show` reports
`blocker_kind: blocked:external` without adding a persistent label.
The command verifies the active gate and `blocked` status. A recheck is a
reminder to assess the condition again, not evidence that the event happened.

Re-deferring the same request leaves its gate intact. To change a gate, the
command checks for a single gate created by this path, stages the new notes,
checks the gate again, then clears and replaces it. These are separate writes.
If interrupted, inspect the item's notes and `sd show ITEM --json` gate list
before retrying. Multiple or unrelated active gates require separate resolution.

CI, review and merge waits stay `in_progress`, including P0 and milestone work.
Record the exact head/run/review wake on the item. `st work defer` refuses both
`ci-terminal:`/`pr-merged:` conditions and explicit CI/review/merge waits before
any write, even with a 24-hour backstop, `--window` or `--dry-run`. Historical
CI/PR deferrals remain readable; this does not manufacture green CI or release
any existing gate. Record real technical prerequisites as dependency edges;
external non-CI gates name their event with `st work defer ITEM external`.

Other admitted asynchronous waits still require a testable condition and the
existing backstop. A real scheduled appointment may use `--window --until <UTC time>`; this never bypasses CI, human decisions, dependency checks or resume gates.
For a natural host receipt, use a dated reassessment window: `--window --until
<UTC time>` with reason `Review checkpoint for next natural Mac reconcile receipt`.
This wakes owner reassessment; it does not assert that the receipt arrived.
CI or merge references, pending/waiting/blocked prose, and CI/review/merge
dependency reasons still refuse the checkpoint.
Capacity holds do not authorize a date defer or repooling; retain the hold and
ask the lead for ready work.

A `closed:` deferral with a marker-only reason can resume automatically when
the named item closes. The required one-line `--dependency-reason` and the
command's exact scope flag are informational metadata; they do not turn that
reason into a prose gate. Any additional prose, historical notes, unknown
fields or extra resume markers still require judgement. Human, access
and parked labels, future deadlines and other open dependencies
continue to hold the item. The scheduled sweep reads the complete item and its
condition again before reopening it.

A legacy `blocked:external` hold can be satisfied by an unambiguous `closed:`,
`release:` or `installed:` condition only when its evaluator returns a definite
MET. An unmet condition, an UNKNOWN read, additional prose or a human/access
hold keeps the item deferred. A `date:` review never grants that permission.

The sweep keeps a complete observation of all selected deferrals. If Quipu
rejects a field batch with its explicit structural-cost HTTP 400 and asks for
smaller requests, the reader halves that batch and retries each half within the
original batch's time budget. It keeps both graphs and every evaluation field.
A single candidate that still exceeds the limit is UNKNOWN; no candidate is
skipped and no partial observation permits a release. Other HTTP failures are
not retried by this split path. The server's structural limit stays unchanged.

Ordinary pacing goes to a live owner, with a live lead as fallback when the
owner is unexpectedly down. A valid deliberate-stop record changes that route:
the administrator receives one digest per stopped owner, never per-item wakes
in the lead's pane. Each digest counts all priorities and lists P0 items; an
explicit display cap points to the complete local inventory at
`notify/deferral-stopped-owners.json`. Read-error and authority findings remain
visible in that owner's digest. Unchanged findings stay suppressed, failed
delivery or inventory publication remains retryable, and clearing the stop
restores the owner route. A malformed stop record is UNKNOWN intent, not proof
of a deliberate scale-down. Notification routing never releases a gate,
reassigns an item or resumes a stopped runtime.

Historical forge deferrals retain two registered generic readers. New CI/merge
waits stay in progress; `st work defer` refuses these kinds:

- `resume_when: pr-merged:<forge-adapter>/<owner>/<repo>#<number>` wakes on an
  observed merge of that exact PR. Closing an unmerged PR does not satisfy it.
- `resume_when: ci-terminal:<forge-adapter>/<owner>/<repo>@<full-sha>` wakes when
  the observed workflows, checks and statuses for that exact commit are terminal,
  including failure or cancellation. This is a prompt to inspect CI, never a
  green result, review receipt or permission to merge.

Existing records retain their explicit backstops and event evaluation. The
readers access only configured forge hosts;
item text cannot choose a URL or command. Failed, missing, malformed or capped
inventories remain UNKNOWN and hold the wait. Reads are deduplicated within a
candidate phase and share a twelve-request budget. All fresh pre-release reads
share a second twelve-request budget; even many rows waiting on the same fact
cannot amplify reads past those phase bounds. Exhaustion is UNKNOWN until the
next scheduled pass, with no immediate retries. Distinct forge facts rotate
through the observation budget every five-minute slot; duplicate waiters share
one read. A capacity-skipped observation keeps any prior failure count unchanged
and never counts toward the three-pass error report. Attempted reads that fail
still count. A complete workflow inventory with an active run proves the wait
is unmet without fetching statuses or checks; terminal CI still requires all
those inventories. Commit statuses paginate within the same request budget,
and repeated or capped pages remain UNKNOWN. GitHub uses the existing
`gh` credential lookup. The self-hosted forge adapter uses the deployment's configured
`SHANTY_FORGE_URL` and existing token configuration. The legacy
per-item `event:` producer registry and ASK visibility rules remain unchanged.

Controller waits use `resume_when: ruling:<item>` or
`resume_when: activation:<item>`, also with a mandatory backstop at least 24 hours
away. They require a typed comment on that exact target item, for example:

```text
resume-event-v1: activation:example-123 outcome=granted authority=administrator at=2026-11-06T03:01:00Z
```

The authority must match the comment author and be the configured administrator
or the target owner's lead from the crew card. Both the declared UTC timestamp
and the stored comment creation timestamp must follow the current canonical
deferral boundary. The comment must be recorded within five minutes of its
declared timestamp and cannot be future-dated. Free prose and quoted old rulings
do not satisfy a gate. Only `granted` meets it; a newer `denied` or `revoked`
keeps it held. Missing authority, malformed/capped metadata and read failures
remain UNKNOWN. A fresh read before release catches a later revocation. Existing
ASK visibility, human/access labels, dependency and prose gates still apply;
this event prompts lifecycle work and never runs a deployment or live writer.

Typed ruling/activation observations have their own unchanged limits of twelve
candidate reads and twelve fresh release checks per pass. Waiting-item identities
rotate every five-minute slot so a fixed prefix cannot starve later gates.
Different waiters for one target keep separate evidence because their deferral
boundaries may differ. A skipped observation stays UNKNOWN and preserves its
previous failure count without incrementing or clearing it. An admitted read
that fails still counts toward the three-pass report. Logs expose only a finite
failure stage (`binding`, `target`, `registry`, `comments`, or `markers`), never
private comment contents or transport exception text.

Natural-event conditions use `resume_when: event:<binding-id>`. Bindings live in
the reviewed `shantytown.resume_events.REGISTRY`; the marker cannot supply a
command, path, URL or query. Each binding names one item, producer, host, unit,
boot/generation, protected window and starting instant. Its producer contract
must be accepted before the binding can be used. The initial protected-recycle
binding is **disabled**: this release does not change an existing review date or
start an evidence collector.

Producer-owned waits also support `recurring-quiet:<class-hash>` and
`evidence-count:<registered-producer>>=N`, with a backstop at least 24 hours
away. A met event can wake before that reminder; an expired reminder cannot
substitute for the event. Neither condition closes work or changes policy.

`recurring-quiet:` reads the existing recurring-alarm processor's private
state, matching its 24-character class hash and linked item. A fresh
authoritative census must prove 14 continuous quiet days, or a firing newer
than the writer's recorded deferral boundary. A stale/missing census, an
unreadable state file or an ambiguous deferral boundary is UNKNOWN. The
processor still owns quiet-interval resets and recurring closure. This reader
does not poll alerts, start a collector or rewrite the processor's state.
All recurring waiters share one bounded file snapshot per sweep; the next
scheduled sweep reads again, including after a failed read.

`evidence-count:` accepts only a source-reviewed entry in
`shantytown.resume_producers.COUNTERS`. The reader must deliver a complete,
fresh observation for the registered item and corpus identity, with distinct
candidate IDs and explicit required-case coverage. Duplicate IDs, mixed
identity, missing data and read failures are UNKNOWN; insufficient count or
required coverage is not met. No production counter is registered initially:
the policy49/50 producer is a separate reviewed change. Item text cannot select
a query, command, path or URL, and retained stderr is not a counter source.
The bounded contract permits at most 10,000 candidate IDs per observation;
larger thresholds are refused before deferral writes.

Version conditions need no binding, because they test a public fact rather than
one item's producer:

- `resume_when: release:<owner>/<repo>@<tag>` is met once that GitHub release is
  published. A draft or a missing release is not met yet.
- `resume_when: installed:<tool><op><version>` is met once the tool's own
  `--version` satisfies the operator: `@` or `>=` (at least), `>`, or `==`. The
  tool must be one of `sd st quipu bobbin yupana camayoc tambo dp`, and it is run
  with a fixed argv.
- `resume_when: installed:quipu@<full40lowerhexSHA>` (also `==`) instead
  checks the configured Quipu origin's `/version` serving identity. It requires
  an exact full `git_sha` and explicit `git_dirty: false`; the local CLI,
  checkout and release version cannot satisfy this condition. Only Quipu has
  this served-SHA reader. No default origin, item-provided URL, redirect, short
  prefix or SHA ordering operator is accepted. Missing/dirty/malformed identity,
  incomplete responses and read failures stay UNKNOWN. A clean different SHA
  is not met. Long bare digit targets (seven or more digits) are ambiguous
  commit prefixes, not semver major numbers; use dotted versions for those.

`st work defer` refuses a malformed argument before writing anything. A read
that cannot answer cleanly (a network error, a tool not on PATH, a version that
does not parse) is UNKNOWN and keeps the hold. It is never reported as met.

The protected-recycle evaluator requires a complete ordered interval containing
a natural soft defer inside the nominated window, then a successful unforced
recycle after the window. An intervening manual restart or hard override
disqualifies that pair. Complete fresh evidence without a pair is NOT_MET;
missing, stale, gapped, invalid or identity-mismatched evidence is UNKNOWN.
Neither verdict releases work, even after a review date lapses. MET preserves
the existing judgment, dependency and date gates and is checked again immediately
before release; it never closes the item or waives its acceptance criteria.

The fixed evidence location is
`~/.local/state/shantytown/resume-events/<binding-id>.json`. Directory and file
must be owned by the user or root and not writable by group/others; symlinks
are refused. One read is bounded to 64 KiB and 1,000 events. Evidence must be
observed within 30 minutes, with a 14-day binding horizon. Schema 1 includes
binding identity, UTC capture/window/observation bounds, explicit complete/gaps
fields, contiguous sequence bounds, and uniquely identified typed events from
the bound generation. No evidence is cached across scheduled evaluations.
Producer owners must review the complete schema before enabling a binding.

The twenty-eighth is **help**: the rationale pages for the instructions st pushes into
panes on a timer. It exists because those messages had grown into essays — every reason
anyone might need, re-pushed every few minutes, which is exactly how the one
safety-critical sentence in them gets skipped. Cutting them to pointers only works if the
pointer resolves, so the WHY moved to a page that is read ON DEMAND rather than broadcast.
A command whose only job is to be pointed at is a real cost against the count; an
instruction nobody finishes reading is a bigger one.

The twenty-ninth is **window**: one transaction for fleet maintenance. `plan`
snapshots the live roster, input evidence, active anchors, deployed SHA and tend-timer
state; `drain` acquires the relaunch lease and pauses supervision; `clear` refuses
while any recorded pane or writer remains; `release` and `abort` restore only the
recorded roster and timer state and verify the result. A second window ID cannot
overwrite the first. Human GO/FIRE, rollback, scope-widening and destructive decisions
remain outside the command.

The thirtieth is **advise**: keep-or-cycle at a handoff ([cycle advice](cycle-advice.md)).
Normal dispatches preview repository/file/scope overlap and record a signal only
after verified delivery and custody. Claude cache-write TTLs are observed; Codex
usage timing and counters use labelled per-model retention assumptions. Missing
facts stay UNKNOWN, explicit caller judgements take precedence, and the hard
context ceilings remain authoritative. Notices include the score and cache basis.

The thirty-first is **jobs**: declared scheduled and event-driven work
(docs/jobs.md). Every recurring job used to be a sweep hard-coded into tend or
a host cron outside st, and the crons failed silently — a bare `st` a unit could
not exec, sends with no `SHANTY_ROOT` that nothing journaled, no retry, and
patrols on harness session crons that died with the session. A job file is
evaluated by the tend pass, so it inherits the root, the journal and the crash
isolation. It is a command and not a tend flag for dream's reason: "what runs,
when, and did it work" has to be readable without running supervision.

The fifty-fourth is **failure**: the reviewed end of a StopFailure hold. A
safeguard-blocked record suppresses every wake, escalation and tend delivery to
the held agent until someone reviews it, and the reviewer is the administrator.
When the administrator itself was held, nothing could clear the record but a
hand `mv`, and its stop events and alerts went silent for 33 hours. `st agent
failure <agent>` shows the record; `--clear --reason TEXT` moves it to
`stop-failures.retired/` with a receipt inside it and a line in
`receipts.jsonl`. The administrator or the operator may clear a hold; the held
agent and ephemeral jobs may not. Three more rules close the same silence:

- `st fleet tend` pages the operator (a durable inbox message to
  `SHANTY_OPERATOR`, else the first `[inbox] operators` name) on the first pass
  that sees the administrator held, and about any other agent held for 30
  minutes. It re-pages every 30 minutes until the hold ends. With no operator
  declared, the pass says the page is UNKNOWN on stderr.
- A fresh conversation in the held launch (a new `session_id` on a clean Stop,
  as after `/clear`) or three clean Stops downgrade the hold to the alert
  `safeguard-recovered`. An alert holds no delivery, and the next stop event
  carries the note. The record stays until someone clears it.
- The safeguard sweep is mandatory in every tend pass, so the sweep budget
  cannot defer a page.

The binary is **`st`**, not `shanty`: `shanty` is Stiwi's own tmux command and ours would shadow it
on PATH. This doc said `shanty` in all 29 of its examples long after the entry point was `st`, so
every command a reader copied out of here was uninvokable — the same defect as a wrong count, in the
worse place (GitHub #8).

Two of the seventeen were RENAMED on 2026-07-19, and the count did not move — a rename is not a
new command, and the test that pins the number is what proves it:

- **`prime` -> `anchor`.** An agent's anchor is what holds it to its work; the word is the noun and
  the verb. `prime` named the *harness's* act of loading a session, and we had inherited it from the
  tool we left.
- **`mail` -> `inbox`**, because it is now a real inbox rather than a verb — see below.

If it grows a `st convoy`, a `st rig`, or a `st formula`, we've rebuilt the thing we left —
but the guard against that is now the test, not this sentence.

The fifty-fifth command, **reclaim-builds**, gives administrators and leads a
manual recovery path when cleanup stalls below the launch disk floor.
Run `st fleet reclaim-builds --item ID --reason TEXT` to see paths, owners,
allocated bytes (each inode counted once per target) and seconds past the idle
period. Use an existing nonterminal item, including one in progress. Add
`--apply` only after reviewing the plan. Each invocation computes a fresh plan.

In `[ephemeral]`, set `build_root` to the absolute dedicated directory of routed
job Cargo targets on the disk watched by `disk_floor_gb`. An unset root disables
recovery. The positive integer settings `build_idle_minutes` (30) and
`build_stuck_minutes` (30) are additive for the first target. The idle period
starts at the later of job completion and the newest write. Recovery stops at
the floor plus `build_headroom_gb` (1 GiB). Linux mount information and process
ownership must be readable. Visible process use blocks removal. Unreadable
processes owned by the caller block removal if event cleanup identifies their
executable as a potential job tool. The plan counts other unreadable processes
once per PID, separately for the caller and other users.
Skipped ledger records are summarized by reason. Shared caches and worktrees are outside this command's scope.

Apply appends the plan and results to `reclaim-builds.jsonl` under the st root
(mode 0600). Freed bytes measure the disk free-space change and can reflect
concurrent writes. If posting fails, check the item before posting the recorded
comment manually with `st work item comment ID --file FILE`. Rebuild to
regenerate removed output. The scheduled cleaner is unchanged.

## Machine-readable output — five flags, not five commands

An external status bar needs a handful of values out of shantytown. It gets them as **flags on the
commands that already answer those questions**, never as new subcommands: the count is the thesis,
and "something wants to poll this" does not earn a slot.

For callers declaring `QUIPU_AGENT=shanty-status`, plain `crew` and
`crew --count` read a shared, display-only observation published by `tend`.
After supervision finishes and admission locks are released, tend reuses its
resolved registry census, panes and runtime and obtains the canonical crew
work/cycle verdicts, including peer coverage, at most once per 300 seconds.
The bounded read has a 15-second deadline; a failed attempt also consumes that
publication interval. Roster rows and busy/total counts come from the same
complete observation. The snapshot is scoped to deployment, registry, tracker,
endpoint/graph/namespace/audience and source generation, never the bar session.

The output includes its original sample time and age. At 300 seconds it is
explicitly `STALE`; a missing, partial or 30-minute-old observation is `UNKNOWN`
and exits nonzero. Readers never refresh it or fall back to a live tracker read.
A failed producer retains the previous complete observation without renewing its
age. These observations are in the private local cache, not decision evidence:
interactive crew, governor, admission and the existing display-snapshot peer
protocol retain their current read paths and freshness contracts. Inbox/anchor
refresh policy is unchanged.

```
$ st anchor --short
aegis-1o3g

$ st anchor --short            # empty plate
                              # (nothing on stdout, exit 0)

$ st anchor --events
2

$ st crew --count
3/9

$ st crew --governor
ok 45/50/5400 24/45/248400
# each budget is current/next-threshold/seconds-until-reset.
#   `-` in the second slot = no higher tier; `-` in the third = no reset published.
#   Neither is ever rendered as a number: a bar reading 0 would say "resets now" forever.
# both windows, because they exhaust independently and are asymmetric — and they
# refresh on completely different clocks (95 minutes vs 70 hours, measured).
# The reset is here because "throttled" and "throttled for another 1h35m" are
# different sentences to the operator: the first invites intervention, the second
# invites waiting. Seconds, not a wall-clock time — the consumer is a program, and
# it formats "resets in 1h35m" itself.
# A tier in force is NAMED after the numbers:
#   ok 70/80/5400 24/45/248400 dispatch only P0 and above [five_hour >= 70%]
# Blind cases carry NO digits, so a bar cannot scrape a stale reading:
#   lost   the signal could not be read
#   off    no governor configured

$ st anchor --harness
claude

$ st inbox --count
2
```

Full `st anchor` publishes the resolved item to `crew/<agent>/plate.json` with
`source="anchor"`; successful `st go` publishes `source="dispatch"`, and job
spawn publishes `source="spawn"`. Each includes the seed `revision` and `tx`
from its existing snapshot, or null when unknown, without another tracker read.
Plate writes are fail-silent and do not affect command output or exit status.
Legacy plates without provenance remain readable.

The contract, because a program depends on it:

- **One value on stdout, and nothing else** — no banner, no label, no colour, no trailing prose.
  Empty output means *nothing to show*; every human affordance is suppressed when the flag is passed.
- **Exit 0 even when the answer is nothing.** Errors keep the usual codes and go to **stderr**, so
  stdout stays parseable: an empty stdout with exit 0 is "nothing", with exit 2 it is "I could not
  look". Same distinction as everywhere else here.
- **`--short`, `--events` and `--harness` read exactly what `st anchor` reads** — same `$SHANTY_AGENT` resolution,
  same `--backend`/`--repo`. A status bar showing a different plate than the primer would be worse
  than no status bar.
- **`--events` never drains.** The count comes from `events.pending()`, a read that marks nothing.
  `drain()` answers the same question by *consuming* — it marks each event delivered (the BLOCK-ONCE
  rail) — so a bar polling `drain()` every few seconds would deliver the tier's stop events to a
  status bar and the administrator would never be told it had them. A read that destroys the
  delivery guarantee is the worst kind of read, and it would have looked fine.
- **`--harness` names the agent program the card runs** (harness.py). A card with no `harness`
  field prints `claude`, because that *is* the answer — an empty segment would read as "no harness".
- **`inbox --count` never marks anything read.** Same rule as `--events`, one type over: listing and
  counting are reads, and `st inbox --read` is the separate, explicit ack.
- **`--count` is `busy/total`, and total is not the roster size.** It is the number of agents whose
  busy/idle state we can actually answer; an agent that is down, has no pane, or shows a pane with no
  runtime UI is in **neither** number. Counting the unknowns into the denominator would print a
  capacity figure that was never measured, in the same font as one that was.
- **Status-bar modes read Quipu at background priority** (aegis-69x). `anchor --short/--events/--harness`,
  `crew --count/--governor/--display-snapshot`, `inbox --count`, `dashboard`, `tend` and `watch` send
  `X-Quipu-Priority: background` on every Quipu read, so a busy Quipu sheds them first with
  429 + Retry-After instead of making interactive reads wait behind them. The one list lives in
  `query_identity.BACKGROUND_INVOCATIONS`, and the one place the header is attached is
  `quipu_read_budget.open_read`, which carries reads only; writes and interactive commands
  (`st anchor`, `st work item show`, `st go`) never carry it. A shed read is UNKNOWN with its retry
  time, never an empty or green value, and further background reads skip the network until
  Retry-After expires (`quipu_busy`). A deferral sweep stops immediately on a 429 or local busy
  refusal. It releases nothing until a later sweep completes its read. The header has no effect until the server enables
  `read_admission_wait_ms`.

The same background context sets `SEEDS_PRIORITY=background` for `sd` read
children, including store proofs and message/comment listings. Mutation children
have this variable removed even when inherited. Protected ephemeral jobs declare
it in their launch environment; Seeds applies it only to reads, with bounded
backoff and UNKNOWN on exhaustion. Interactive crew sessions keep their default
priority; no setting is added to crew panes or shell profiles.

## What's deliberately absent

- With the native message store, listing and internal unread checks share a local
  snapshot keyed by server, graph, recipient, legacy-read setting and the store's
  watermark. Each list first reads a fresh watermark; an unchanged snapshot costs
  exactly one remote request when legacy reads are disabled, independent of message
  count. The native page covers up to 50 messages. Both the listing and
  `--count` use the full reported unread total. Use `--read-id` to acknowledge
  a known receipt outside that page. With legacy reads enabled, page listings retain a separate counted, bounded
  legacy read so large legacy queues do not exceed the metadata budget. Counts
  likewise use the bounded legacy counter plus the cached native message count. Snapshots
  expire after 60 seconds so time-based message expiry is revisited even without a write.
  A miss retains the existing SDK reads and adds a before/after watermark fence;
  it is not yet a bounded two-request view. An unreadable watermark disables
  reuse and performs the original full read without publishing a snapshot.
  HTTP/quota refusals and moving reads retain UNKNOWN; a failed full read
  remains UNKNOWN and never becomes a cached empty inbox.
  Stop and haul commands share one observation per recipient across their inbox
  consumers, including failures. Local writes invalidate that command observation.
  The counting test models two consumers at 60 stops/hour: previously 120 inbox
  observations/hour, now 60 watermark requests/hour on unchanged snapshots.
  This is a synthetic rate, not a production measurement. Durable sends retain
  their single SDK send. Acknowledging a message that the same command listed from
  the native page is one `sd msg ack`, which checks recipient and unread state in
  that update. Any other named ID, or an `sd` without that verb, retains the exact
  ownership read plus the SDK mark-read call.
  The status-bar `--count` TTL cache remains separate.
- Codex haul continuation backoff is keyed by anchor and item revision. During
  backoff, a lightweight revision probe replaces full active-item hydration.
  A revision change resets the delay; missing or unreadable revision evidence
  falls through to the normal read. Session ceilings still take precedence.
- **`st inbox` is thin, not a bus.** The default send is still one line — a tmux send-keys to an
  agent's pane. `-d/--durable` adds a *store*, and only a store: the inbox is three methods
  (deliver / unread / mark_read), with no queue, no threads, no routing, no retry, and no delivery
  daemon. A harness that grows a message *bus* is on its way to being a town. What it is NOT is
  optional plumbing: the old `mail -d` used to persist a message that nothing ever read back, onto the
  recipient's **plate**, where it evicted their actual work. The inbox is the read side and the type
  that keeps a message off the plate (`shantytown/inbox.py`), and it is pluggable — files by default,
  a real bead with `--backend beads`, and any other ticket system behind the same protocol.
- **No orchestration tier.** No mayor, deacon, witness, refinery, polecat. That tier is switched off
  on our host by directive and nothing broke — the strongest evidence we have that it isn't needed.
- **No convoys.** `gt sling` auto-creates one per dispatch. It's a write on the hot path for
  dashboard visibility. `st agent log` reads the tracker.
- **No `st handoff`.** Gas Town's drops the settings flag and silently produces a hookless
  session. If cycling a session is needed, it's `stop` then `new`, and the card carries the identity.

## Exit codes, because scripts read them

```
0   did the thing
1   refused — a precondition failed (orphan card, missing capability, unknown agent)
2   could not tell — a backend was unreachable. NOT success, NOT failure.
```

Code 2 exists because of a specific bug we shipped: a check that couldn't reach its target reported
CLEAR. **"I could not look" must never render as "fine."**

Forgejo PR lifecycle events may set `forge: "forgejo"` (omitting it retains
GitHub behavior). Their ledger identities, current heads and review rounds are
separate from GitHub. When a spawn has no checkout, it probes the repository
on the configured `SHANTY_FORGE_URL` (legacy `SHANTY_FORGEJO_URL` is also accepted)
using the declared forge credentials. A verified repository selects Forgejo;
HTTP 404 falls back to GitHub. Authentication, transport and identity failures
refuse the launch instead of silently switching forges. An available checkout's
origin takes precedence.
Review and task jobs use controller-bound
`st agent spawn --read` PR, diff, commits, combined-status, comment, review and commit reads against the configured
`SHANTY_FORGEJO_URL`. Forgejo `ci-run` and `ci-log` reads bind run/task
identities through repository-scoped head-SHA lookup, bounded task pagination and
fresh internal PR evidence; see [ephemeral agents](ephemeral-agents.md).
On GitHub and Forgejo, attended reviewers can run
`st agent spawn --read pr-delta --read-id OLD_SHA..NEW_SHA` with two full
commit IDs. The file list and OLD-to-NEW patch omit paths whose content and
mode in NEW match every merge base of main and NEW. The controller counts
these omissions and names paths OLD changed against its own main merge bases
that now match main. If a repair undoes an incoming change so OLD and NEW
match, Files and Patch show the merge-base-to-NEW difference under
`incoming change taken back`. The controller reports the incoming commit count and newest 20
commits, and shows merge resolutions independently of the path filter.
If the terminal cuts the output, append `:1` to the read ID and read through
the last numbered part, restarting if the displayed main SHA changes.
Each part contains up to 16,000 characters plus a header. The controller
checks the heads on every request and can reuse the completed comparison
from a bounded cache while the job, commits and head evidence still match.
The complete comparison still has a 4 MiB limit. NEW must
be the current pinned head or a head verified by an earlier review of this PR.
OLD must be its ancestor or an earlier verified head, even after a force push.
If main already contains NEW, the comparison returns UNKNOWN because the
current history cannot distinguish incoming commits from repairs. The controller
escapes control characters except tabs and newlines and limits missing-object
fetches to 64 MiB per file within the 60-second comparison deadline.
Run `st agent spawn --read pr-status` on each review to record the pinned head
for later comparisons. A red `hold-gate` while the PR carries `hold` and
checks still running do not by themselves block a review verdict. Merge
requirements still apply.

Forgejo landing is synchronous through the installed native `pr-risk.py merge
--forge forgejo --expected-head` helper after a successful, nonempty combined
status. Shantytown runs the helper with its Python interpreter, so a
read-only script needs no executable bit. A nonzero exit leaves the outcome
unconfirmed and requires inspection before retrying. The helper retains
review, holds and serialization policy. This never
arms Forgejo merge-when-checks. A merge is acknowledged only after PR read-back;
exact-main CI verification remains a handoff.

Publication preflight fetches the remote base before scanning unpublished commits,
so stale local base branches do not make already published history part of the scan.
Launch refresh uses the remote default branch explicitly when a workspace branch
has no upstream; updates still require a fast-forward and preserve local work.

Active haul fields also share a watermark-certified snapshot across stops, scoped
by server, board, owner and `ST_*` read settings, with a 60-second expiry. An
unchanged stop reads one fresh watermark and reuses the fields; a changed store,
watermark, owner or settings refreshes the complete owner projection. Dependency
and external-gate readiness still run on every pass. Unreadable observations
never serve cached rows. `ST_SEEDS_READ_CACHE=0` disables this acceleration.
Codex continuation backoff is keyed by the anchor and its native item revision.
A revision change resets the delay; a missing or unreadable revision permits the
prompt. The existing field projection supplies the revision without an SDK item
`show`. The fake-store regression models three identical stops: three active-field
projection calls without acceleration become one initial call plus two cache hits;
all three readiness checks remain. These counts do not establish production rates.
The isolated native-store control keeps the underlying query caches enabled in
both cases: three warm stops cost six observed wire requests (three watermark,
three change-feed) before this field cache, and three watermark requests after it.
This local measurement excludes initialization and does not establish fleet-wide
request rates or the one-hour acceptance target.


A task launched with `--read-only` can inspect a red default branch or an item
with a merged PR link without an override, including after a queue wait. A
brief alone cannot select this mode. Omit `--pr` for a post-merge check.

Ephemeral spawn readiness overrides accept a nonempty reason:
`--despite-credential`, `--despite-publication`, `--despite-governor`,
`--despite-red-base`, `--despite-landed` and `--despite-done`. `--despite-landed`
allows a follow-up task after a no-change report, a report that left only a pushed
branch, a merged PR or approval of the current PR head. `--despite-done` allows a task job on a still-open PR whose head
is the one the item's latest task report called done. See [Deterministic spawn preflight](ephemeral-agents.md#deterministic-spawn-preflight)
for the checked declarations, UNKNOWN results, retained boundaries and ledger
attribution. An override changes readiness admission, not the job's authority.

### Re-checking lapsed Seeds gates

With external unlock reminders enabled, the reminder reader inspects the exact
item for each pending Seeds unlock. A blocked item with all gates lapsed appears
on its owner's anchor and at Stop. A missing or down owner sends the reminder
to the administrator. Ranking shows the oldest lapses, identifies missing live
owners and raises P0 and P1 lapses. Acknowledging delivery keeps the duty open.

Use `st work recheck <item> still-blocked --who human --reason "waiting for approval" --recheck-at <future-RFC3339>`
to replace the expired condition. Use `st work recheck <item> unblocked` once
the condition has been met. Both commands check current gates and verify the
result. Seeds gate commands have no revision precondition. Coordinate concurrent
edits and inspect the item before retrying an uncertain result.
