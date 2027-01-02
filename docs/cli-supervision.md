# Supervision, holds and budgets

`st fleet watch`, `st fleet tend` and `st fleet hold`: what supervision reports, what holds launches and how accounts are paced. This page is part of [the CLI reference](cli.md).

## `st fleet watch` — each administrator watches the other (aegis-az0a40)

A two-host deployment has two administrators, and until this nothing noticed when
either could not be reached. `st fleet watch` runs ONE pass from this host's
administrator against the declared peer host's:

```
st fleet watch                         probe, alert, repair, escalate; exit 0 ok · 1 down · 2 unknown
st fleet watch -n                      probe (read-only), print what it would do, write nothing
st fleet watch --metrics <textfile>    also write the Prometheus textfile (atomic)
```

Probes run cheapest first: the peer host answers ssh; the peer's own
`st crew --json --local` answers; the administrator's pane exists; its foreground
process is not a shell (and it is not wedged or auth-dead). The age of its last stop
event is reported and exported but is never a verdict: an administrator idle at its
prompt overnight is contactable.

**Unknown is not down.** A host that is asleep or off the network, or a peer st that
does not answer, proves nothing about the administrator. It never alerts, repairs or
escalates, and it is exported as `admin_peer_unknown`, never as `admin_peer_up`.

On **down**: the local administrator is told through `st inbox -d` (again at most every
`--alert-every`, 60 min); ONE relaunch per `--repair-cooldown` (30 min) runs the peer
host's own `st agent new <peer>` over the same ssh transport, and counts only if a
second probe sees the peer up; every non-ok pass is appended to
`<root>/peer-watch/log.jsonl`, and the rate-limit state lives beside it. A human is
paged through `SHANTY_ESCALATE_COMMAND` only when the repair failed or the outage has
lasted `--escalate-after` (15 min) — once per outage. A pane whose runtime exited is
down but not repairable from here (`agent new` refuses an existing session), so it
waits the threshold.

Metrics: `admin_peer_up{watcher,peer}` (1/0, absent when unknown),
`admin_peer_unknown{watcher,peer}`, `admin_peer_down_seconds{watcher,peer}`,
`admin_peer_last_activity_age_seconds{watcher,peer}` and
`admin_peer_watch_last_run_timestamp_seconds{watcher}` — the last one is what makes a
watcher that itself died visible. Arming (a timer on each host) is the deployment's step.

## Scheduled supervision: state changes and mechanical deferrals

Within one `st fleet tend` pass, identical bounded candidate-readiness queries
share an in-memory observation (at most 64 entries and 1 MiB). The store proof,
full query, timeout and declared read identity must match. Readiness conditions
are still evaluated at the current time. Writes invalidate these observations;
errors and incomplete responses cannot become successful empty reads. The next
pass starts fresh. Claim, admission, CAS, recovery-generation and executor
observations remain outside this reuse. Revert the source change to roll back.

`st fleet watch` sends one local DOWN notification per outage and one recovery
notification. A steady outage does not generate hourly reminders. `--alert-every`
now controls retries of failed DOWN and recovery delivery. Recovery observation
ends the outage immediately; pending recovery delivery cannot hide a later outage.
Each new recovery is attempted immediately even while an older send is cooling
down. Notices name the observation time and current verdict. Pending recovery
history is capped at 16 notices; coalesced older notices are counted explicitly. UNKNOWN does not reset an outage or manufacture a recovery. Repair and
human-escalation cooldowns are unchanged.

`st fleet tend` compares the full `defer_until` timestamp on every scheduled
pass: a timestamp-only recheck two hours from now stays quiet until that instant, even on the
same calendar day. Lapse messages include the full UTC timestamp. A lapsed `defer_until`
or a met `resume_when: date:...` / `resume_when: closed:...` condition can clear
both the deferred status and timestamp after a fresh tracker read. It verifies
that the item is open and the timestamp cleared. Automatic release requires a
marker-only notes (or empty notes for a timestamp-only hold), no future date,
no open blocking dependency,
and no human/external/parked hold label. Prose, ambiguous markers and met
conditions with other holds still request judgement once per state. Read errors
and indeterminate writes retry on the next pass. Three consecutive failures
produce one UNTESTABLE finding for the administrator; continued failure stays
silent after successful notification. The budget survives process restarts and
resets on recovery. An already released item is not written again. Known unmet
mechanical conditions stay held; a lapsed backstop requests an owner recheck.
Unsupported conditions request judgement even with a future timestamp.

Lapsed and condition-met deferrals notify the live item owner first, then the
owner's live lead if the owner cannot be reached. Old or missing defer provenance
and a long-overdue deadline do not by themselves escalate this notification to
the administrator. Authority gates (`ruling:` and `activation:`), binding failures,
and items whose owner and lead cannot be reached retain the administrator route.
Urgent read/release failures and tracker-store errors retain their existing
administrator routing, retry budgets and deduplication. Unknown reachability or
failed delivery cannot count as successful owner notification.

Each recipient is nudged once per unchanged item and finding state. Successful
receipts survive owner/lead reachability changes and process restarts, including
a period when both are unreachable. Failed deliveries remain retryable; a genuine
item or finding-state change rearms reminders. Existing single-recipient receipts
are retained when upgrading the ledger. A met event
can notify its owner before a future backstop; it does not clear that backstop.
Human/access/dependency holds, ASK visibility, ambiguous provenance and prose
judgement gates still prevent automatic release. The notification grants no
authority to resume, approve or mutate work. New deferrals still archive older
setter envelopes as history.

Each tend pass also writes notify/deferred-reading-list.json from the same
admitted deferred snapshot. It retains items whose updated_at is at least30days
old, including items with future deadlines, as a reading list. Age does not
judge a claim wrong or authorize release. Missing, malformed or future touch
timestamps remain listed as age UNKNOWN; an unreadable snapshot replaces the
prior report with UNKNOWN. The report names its snapshot scope and observation
time. This path adds no tracker query or pane wake, and preserves the existing
priority and hold rules.

The Stop hook consumes ordinary stop notices when their sender is currently
busy, at any age, without waking the recipient. The on-disk event remains for
audit. A later real stop creates a new notice. Urgent governance and risen
notices, waiting senders and unknown liveness remain deliverable. Only events
in the measured snapshot are discarded; a new event arriving during that check
is left for the next observation.

## Directive compliance

Each `st fleet tend` pass checks whether the operator's directives are being
followed. Bind a directive to a check in the config:

```toml
[directives.full-speed-ahead]
excerpt = "full speed ahead"
check = "utilization:min_live_ratio=0.7"
action = "spawn ephemeral jobs toward the governor cap"
```

The built-in checks are listed below. Thresholds go after the colon as
`key=value` pairs separated by commas.

| check | FAIL when | thresholds (default) |
|---|---|---|
| `utilization` | a governor lane has fewer than `min_live_ratio` × cap agents live, every rated window is under pace, and ready work exists | `min_live_ratio` (0.7) |
| `backlog-ranked` | more ready items than allowed have no rank or no lane, or name no repository | `max_unranked` (25), `max_no_repo` (25) |
| `idle-with-ready` | a live crew member has been idle for `idle_minutes` or more while ready work exists | `idle_minutes` (15) |
| `hold-scope` | a launch or dispatch hold is active and gaming is the only detector holding it (gaming should hold builds only) | — |
| `query:<name>` | the stored Quipu query returns any row | — |

A directive with no `check` is reported UNCHECKED, and an input that cannot be
read is reported UNKNOWN. Neither counts as PASS. Every verdict other than PASS
is printed in the tend output. The administrator's Stop hook blocks with
`DIRECTIVE NOT FOLLOWED: <key> "<excerpt>" | evidence: … | do: …`, once for each
change in evidence (see the [Stop policy spec](stop-policy-spec.md), rank 2b).
`st fleet tend --directives` prints every directive with its verdict and
evidence, and exits 2 when any is FAIL or UNKNOWN.

## Scheduled reminders in `st fleet tend`

When enabled, the shared overdue/spec/unlock notifier gets the first best-effort
slot after supervision and fleet-owner admission. A slow inbox recovery or
requested cycle cannot consume that pass's budget before reminders are admitted.
The remaining sweeps keep their saved rotation cursor; reminder admission does
not reset their progress. The existing 120-second admission budget still applies,
and no sweep already in flight is interrupted. Disabled reminders and non-owner
hosts retain their existing behavior. This adds no second schedule or resend.

A completed pass is not a delivery receipt. Check the actual notifier outcome,
recipient and delivery ID, measured body bytes, and phase latency before claiming
scheduled-delivery acceptance.

## Settings drift (aegis-za4f.20)

Each `st fleet tend` pass re-emits any role settings file whose bytes differ from what the installed st renders, unless the re-render would drop a hook command (held and logged; `st fleet roles set` accepts the drop). For Codex, a verified launch snapshot lets the comparison ignore additions and removals of trusted ephemeral worktrees under `*-wt`. Changes to hooks, persistent project trust or other project settings still count. A live agent whose settings have drifted is SETTINGS STALE: tend files an automatic replace-cycle request that is served only at an idle stop. The administrator is never cycled automatically; its anchor shows a SETTINGS STALE notice instead. Inbox operator capture defaults to the deployment `[inbox] operators` when `SHANTY_OPERATOR` is unset.

## Alert causes and members

A **cause** is the currently firing root alarm class selected from Quipu's
existing `runs_on` / `depends_on` topology. A **member** is a dependent alert
firing at the same time. Host-down plus service-down on that host is one open
work item; unrelated alerts on the same host are separate causes. Ambiguous or
unreadable topology provides no grouping authority.

The producer preserves the root's `recurring-class:<hash>` identity. The current
bridge pointer identifies the root work item, and a `Cause member:` comment
records each dependent class, target, count and onset. In Quipu the classes are
`FailurePattern` nodes: `member_of` names the root class and `tracked_by` names
its `WorkItem`. This reuses existing governed types and relationship vocabulary.

`st work item show ITEM` exposes the native parent and lifecycle state. An
existing dependent item retains its history under the root as a parent-child
member, closed with **member of cause**, not **resolved**. If the dependent alert
fires later without that root, the producer reopens its original item. Historical
parent links alone do not prove a current correlation. A member refire invalidates
old fix evidence on the root; resolving an outage still needs fix evidence and
the recurring producer's continuous-quiet gate. Membership does not broaden
Alertmanager silences or acknowledge a firing alert.

## Recovery source maintenance

A normal tend pass gives optional clone and project-worktree refreshes one shared
30-second start budget. It lets an in-flight operation finish under its existing
timeout, then defers remaining refreshes rather than interrupting Git mutations.
Tend does not run merged-topic retirement, remote landing-proof scans or branch
pruning; those remain on explicit worktree refresh commands. A stale intact
checkout must not prevent crew recovery. The account admission lock still covers
the census, governor decisions and session creation; capacity, holds and duplicate
launch checks remain in force. This budget bounds maintenance starts, not total
pass duration or the duration of runtime startup and notification sweeps.

## Gaming hold

`st fleet hold gaming --set` sets a persistent manual hold. By default, manual
and detected gaming holds defer heavy local builds while launches, dispatch
and respawns continue. Set `effect = "full"` on the Steam detector to pause
those operations too. `st fleet hold gaming --clear` removes the manual hold
without overriding a detected game.

Automatic detection is opt-in: `st fleet hold gaming --enable-detection`, then schedule
`st fleet hold gaming --probe` every minute using the deployment's normal scheduler.
The probe only reads process argv: the executable must be `reaper`, followed by
`SteamLaunch` and a numeric `AppId`. A Steam helper without an AppId is excluded.
The exact `fossilize_replay` executable also holds during shader compilation,
even without an AppId. Shader processes participate in activity accounting. The
hold clears only after both signals have been absent for more than two minutes
and the five-minute grace from the first launch observation has elapsed. The
first AppId after shader compilation starts a fresh five-minute launch grace. Shell
commands merely mentioning either executable do not match.

Shader evidence with no AppId is bounded at twenty minutes (`SHADER_GRACE`).
Steam runs `fossilize_replay` both as a launch precursor AND as background
library maintenance after downloads, game updates and driver changes, and the
second kind is unbounded — a measured run held a whole crew for 76 minutes with
no game running at any point. Twenty minutes covers a genuine pre-launch
precompile; past that, shader-only evidence stops holding. An AppId removes the
ceiling entirely, so a game that launches after a long precompile is held for as
long as it runs, and one appearing after the ceiling expires re-arms the hold. A probe older
than three minutes is UNKNOWN and does not enforce an automatic hold; a manual
hold remains effective. `--disable-detection` does not clear a manual override.

For full holds, every launch surface — `st agent new`, `st fleet start`, `st attach`, `st agent cycle` and the
`st agent harness --now` relaunch — takes `--despite-hold`, which overrides the hold
for that one command and says so on stderr. The hold stays in force for
everything else. Refusals print the flag with the operator's own command line
appended, so the remedy can be pasted rather than reconstructed; against an
automatic hold they say plainly that `--clear` will not help, because it removes
a manual marker only and the next probe re-asserts an automatic hold within the
minute. Dispatch (`st go`) and the feed check deliberately do NOT offer the
override: those are how an agent asks for work, and the governor exists so that
an agent cannot decide the game is over.

`st fleet hold gaming --status` is a read-only gate for local build/reindex wrappers:
exit 1 means defer, 0 means clear/off, and 2 means unknown. Never interpret 2 as
proof of absence. Two narrower reads share those exit codes.
`--builds-status` is the builds-held gate (heavy local builds, CI build pools).
It answers exactly what `--status` answers. `--launch-status` is the
launch/deploy-hold gate. It exits 1 only while a full-effect hold holds
launches, so a deploy is not deferred by a builds-only hold such as media
playback. `--status` keeps its aggregate exit code until consumers migrate.
Deploys should read `--launch-status` and build pools `--builds-status`. `--probe --metrics <path.prom>` writes an atomic textfile for
Prometheus, including hold state, probe freshness and session start. The probe
and tend both retry coordinator advisory delivery until accepted, then dedupe
repeats. Initial clear does not send a spurious session-ended notification.

GPU utilization and game-tree CPU are weak corroboration. After ten continuous
minutes at GPU <=5% and game-tree CPU <=2% of one core, the coordinator receives
`game_present_idle — game present but idle N min — your call`. This never lifts
the hold: a numeric-AppId reaper remains authoritative. Missing telemetry,
changing process identities or renewed activity reset the idle interval. A manual
hold outranks the idle advisory. Metrics retain the GPU and CPU evidence. `--probe --slowdown` applies a 25% CPU quota and CPU weight 10 to each verified
exclusive crew tmux scope, preserving stricter limits. It records original values
before applying, verifies read-back, and restores on lift without overwriting
external changes. Heavy-work wrappers are deployment integrations; this command never
modifies Steam or kills processes.

Scope ownership follows the pane's process tree and reparented runtimes whose
launch environment matches both the agent and deployment. A descendant's
protected environment does not prevent ownership proof through that ancestry.
A protected process with no matching ancestor remains unproven; the governor
refuses to change that scope's limits. The check re-walks the scope until two
walks agree, so a hook worker reparented while the check runs is attributed by
its own environment rather than refused. A refusal names one unproven process
(pid, command name, parent pid).

## Configurable quiet-time detectors

Declare additional holds in `<root>/shantytown.toml`; the same registry drives
launch/dispatch/tend gates, coordinator advice and exclusive crew scope quotas.
`st fleet hold all --probe --slowdown --metrics <path.prom>` samples every detector.
Schedule it every minute. The legacy `hold gaming --probe` and `--status` also
use the aggregate, so existing heavy-work wrappers honour new detectors.
One active reason keeps the hold in force even when another reason clears or
becomes UNKNOWN. With no active hold, a healthy clear detector keeps the aggregate
clear even if a peer is UNKNOWN (including before its first probe). That peer
remains UNKNOWN in diagnostics and per-reason metrics. The aggregate is UNKNOWN
only when no detector supplies a healthy observation and at least one is unknown.
Every series starts with the deployment's `SHANTY_METRICS_PREFIX` (default
`shantytown`, shown below), so existing alert rules keep their names when a
deployment declares the prefix they already use.
`shantytown_quiet_time_detector_active{reason="media"}` identifies
the cause; `shantytown_quiet_time_hold_active` is the combined launch-hold decision
(full-effect detectors only). Per-reason
`shantytown_quiet_time_probe_enabled{reason}` shows whether each automatic detector is
enabled. Disabled detectors remain visible as zero and omit their probe-health
and timestamp series; OFF is not a failed observation. For enabled detectors,
`shantytown_quiet_time_probe_ok` and `shantytown_quiet_time_probe_timestamp_seconds` expose
unavailable or stale evidence, including UNKNOWN before the first read. Alert on
failed, stale or missing observations only for enabled reasons. A manual hold
remains visible independently of automatic enablement. Existing gaming metrics
still describe gaming only.

Scheduled probes deliver operational hold/lift transitions to live crew panes,
separately from routine budget advice. Crew receive an aggregate UNKNOWN notice
on the third consecutive UNKNOWN probe. A shorter outage and its recovery
send no crew notices. Status, metrics, administrator warnings and admission
checks still reflect the first sample. Each sweep stops starting deliveries
after 30 seconds. The current push finishes and remaining recipients stay
pending for the next probe. Definite refusals move behind other recipients
for retry. If a send may have typed the notice, later probes check for proof
of that exact submission in the original session without typing it again.
Unproven sends remain visible as `submission-unverified` until settled or
superseded by a new transition. An ephemeral job's notice can also settle with a receipt in the
delivery ledger. If the job has ended, the notice is dropped (`recipient-ended`).
If the job is live but has no card, it gets one try at its `st-<name>` pane
(`delivered-pane`); when that fails, the notice is skipped (`skipped-no-card`).
Teardown removes a job's card, so these notices could otherwise never deliver.
An unknown detector or failed slowdown verification warns the administrator;
a continuous hold lasting 30 minutes warns once and never clears automatically.
Before honouring a hold copied from notes, run `st fleet hold all --status`.
Each detector declares its hold `effect`. Steam defaults to `no-heavy-builds`.
Other detectors default to `full`, which holds launches, dispatch and respawns. `no-heavy-builds` holds none of
them: agents keep launching and working, and only heavy local builds (cargo
build/test/clippy and the other heavy-work wrappers) are refused. A media session
needs only the CPU kept free; under a full hold, 20 minutes of playback refused ~15
drain jobs and stalled every PR lane. `st fleet hold all --status` exits 1 (defer
heavy work) while any hold, throttle or builds-only hold is active. An unreadable
builds-only detector degrades to not watching. If its last good observation was
active or ending, builds remain held until `lift_delay` has elapsed since that
observation. UNKNOWN alone does not hold builds; full-effect gaming is unchanged. The separate
gauge `shantytown_quiet_time_build_hold_active` carries that same decision for an external
build policy (Yupana). It is its own metric, not an `effect` label on
`shantytown_quiet_time_hold_active`, so existing rules on the launch-hold series do not
start matching film playback. A builds-only hold leaves crew CPU limits unchanged.
Steam shader compilation without a game still throttles crew CPU and defers
heavy builds under either effect. A builds-only hold
and its lift are announced to crew panes like any other hold. Failed observations
still render `UNKNOWN detectors: media` and export `probe_ok=0`. Each detector
keeps its last good state and observation time in `state.json`, plus the last 16
failures with timestamps and redacted error classes (no URLs, bodies or tokens).
Changing `effect` does not discard a detector's current observation.

With the default 120-second lift delay and minute probes, a continuously negative
media signal clears within 180 seconds. A message saying one reason ended does
not override another active reason or the budget governor.

```toml
[[quiet_time.detector]]
name = "gaming"
kind = "steam"
effect = "no-heavy-builds"
enabled = true
# Steam defaults; presence stays authoritative regardless of weak activity.
game_executable = "reaper"
game_arguments = ['SteamLaunch', 'AppId=(?P<appid>[0-9]+)']
shader_executable = "fossilize_replay"
shader_grace = 1200
# Steam launches tools and applications through the same reaper as games. An
# AppId lifts only when its type in Steam's appinfo cache is in lift_app_types or
# the AppId is in lift_appids. Every other type holds, including "application"
# and "beta" (multiplayer clients and playtests use them), as does an unreadable
# one. Defaults shown; setting a key replaces its default list.
steam_appinfo = "~/.steam/steam/appcache/appinfo.vdf"
lift_app_types = ["tool", "config", "music", "video"]
lift_appids = ["431730"]   # Aseprite, a pixel editor typed "Application"
grace = 300
lift_delay = 120
lift_rule = "absent"

[[quiet_time.detector]]
name = "media"
kind = "http_json"
url = "http://localhost:32400/status/sessions"
items_path = "MediaContainer.Metadata"
count_path = "MediaContainer.size"
match = { "Player.machineIdentifier" = "replace-with-this-desktops-client-id" }
state_path = "Player.state"
active_values = ["playing", "buffering"]
auth_header = "X-Plex-Token"
token_file = "~/.config/player/plex.ini"
token_ini_section = "web"
token_ini_key = "myplexaccesstoken"
timeout = 5
enter_delay = 0
grace = 0
lift_delay = 120
lift_rule = "inactive"
effect = "no-heavy-builds"   # playback needs CPU, not an idle fleet
```

The HTTP reader issues a bounded read-only GET, refuses redirects, and matches
only the configured client. Match values are exact strings; dotted paths traverse
JSON objects. A matching paused session is inactive. A valid zero session count
is clear; a missing schema, count/list disagreement, authentication failure or
unavailable server is UNKNOWN. State files and diagnostics never retain tokens,
URLs, response bodies or media titles. `token_file` can instead hold a plain token
when both INI options are omitted. Keep credentials outside TOML.

For another application, use a process detector without changing Python:

```toml
[[quiet_time.detector]]
name = "presentation"
kind = "process"
executable = "PresentationApp"
arguments = ['--present=.*']
min_cpu_percent = 2
enter_delay = 60
grace = 120
lift_delay = 60
lift_rule = "inactive"
```

Executable regexes full-match the basename of argv[0]; argument regexes full-match
successive argv tokens. Shell commands mentioning a signature do not qualify.
With no activity thresholds, presence is sufficient. Optional `min_cpu_percent`
uses the matched process trees and `min_gpu_percent` uses host GPU utilization;
GPU activity alone cannot attribute work to a particular process. `activity_rule`
can be `any` (default) or `all`. Missing required telemetry is UNKNOWN, including
the first CPU sample. `enter_delay` requires continuous positive observations;
`grace` is the minimum hold duration after activation. `lift_delay` requires
continuous negative observations after grace. `lift_rule = "absent"` keeps an
already active hold while the matched process/session remains present, even if
inactive. Steam requires `absent` and zero entry delay; its bounded shader phase
and AppId launch grace retain their existing semantics.

`st fleet hold <name> --set` creates a persistent manual hold for that configured
detector; `--clear` removes only that manual marker. A bare `st fleet hold <name>`
(or `all`, or `status`) only reads status, like `--status`: before aegis-e5r1 a bare
name SET a hold, and a status check run that way held the fleet for 9.5 hours. `--disable-detection` suppresses its
automatic observations without clearing manual holds; `--enable-detection`
removes that runtime suppression. An explicit `enabled = false` in TOML still
wins. Without a gaming config entry, the legacy opt-in marker remains in use.
`all` is reserved for status/probe and cannot create or clear manual holds.
Config changes invalidate cached generic observations until the next probe.
Evidence older than 180 seconds becomes UNKNOWN and fails open; manual holds do
not expire. Test real playing, paused and other-client cases before relying on a
new detector, and verify at least one run from the installed timer path.

## Account governors across hosts

With `[host.peers.*]` configured, `crew --governor`, `go`, `new`, and `tend`
use account observations from every host. `crew --governor --json --local`
exports only this host's portable policy, producer timestamps, hysteresis and
live agents; it never follows peers or exports reader credentials. The default
JSON reply has `scope: "fleet"`, merged counts, policy hosts and per-window
observation provenance. Human output names each live agent's host.

The freshest producer timestamp wins **per window**, with a deterministic host
name tie-break. Receipt over SSH does not refresh usage. A transport failure or HTTP 200 body stall
may use its last complete cached measurement for at most 15 minutes (or a
stricter configured `max_age_seconds`), labelled `stale-but-usable` in
`crew --governor` and controller output. Both the original successful timestamp
and the reported cache age constrain this grace. The existing HTTP 401 rotation
grace remains bounded by cache age at 600 seconds and the configured age limit.
HTTP 429, other HTTP errors, unknown or mixed failure status, missing age evidence,
and older caches remain signal-lost;
`on_signal_lost = "freeze"` stops new dispatch. The probe still reports failure and never parses partial bodies. Hosts without a local policy inherit the peer
policy. Multiple declarations for the same provider must agree; disagreement
holds new launches and dispatch until the policies are reconciled. The strictest
remembered window hold survives until the ordinary relaxation rules release it.

Account usage is account-scoped; an unreachable peer makes its **occupancy**
unknown, and an unreachable peer is never by itself a refusal: `st` works on any
host without another host running `st`. A peer is unreachable when SSH fails,
times out, or its `st` exits non-zero. A peer that answers with an invalid census
(unparseable, version skew, or stamped more than 60 seconds old) is treated the
same way. Any host counts such a peer as occupying exactly what its last good
census reported while that census is younger than `[host] peer_census_max_age`
(seconds, default 21600 = 6 hours). An older census, one stamped more than
60 seconds in the future, a corrupt cache, or no census at all is **advisory only**:
reported, counted as 0, never a source of policy, so it can never hold this host's launches; local capacity and
the local governor still apply. Each command prints at most one short `peers:`
line on stderr; `st crew --governor` lists every detail, and JSON includes
`warnings`, marks estimated agent rows, and the degraded admission line
marks advisory peers. Estimates count toward admission caps, but do not prove a live
session exists to refresh session-derived usage. A lane that only an unreachable
peer declared keeps that peer's last policy while its census is within the bound,
so its `max_agents` still binds; its readings keep their original age and fall to
`on_signal_lost` like any stale reading.

Cached usage readings and holds are never reused as fresh evidence. A REACHABLE
peer whose valid census disagrees on policy, membership or owner still holds launches and dispatch. A disagreement remembered only in an
unreachable peer's cache is reported as a warning. Caches live under
`governor/peers/` and are tied to the declared peer endpoint. Existing agents
keep running. Each peer call has a 20-second deadline and peers are queried
concurrently. A received census older than 60 seconds or more than 60 seconds in
the future is rejected: the clock-skew allowance is symmetric (inclusive ±60s).
Usage observations and the cache's future-stamp guard share that same
60-second future allowance.
The six-hour bound is not a minimum grace: a never-seen peer's first invalid
census is advisory immediately, and a local clock rollback greater than 60 seconds
can make a saved census future-stamped and advisory immediately. Neither path
invents zero occupancy as known fact; the warning says UNKNOWN/counting 0.
Keep host clocks synchronized.

All hosts should declare the same set of uniquely named peers; differing
membership reported by a reachable peer holds admission. `[host] admission_owner`
is optional. When it names a reachable host, launch admission is serialized on
that host using an SSH-held file lock under its governor state directory, the
census is read after acquiring the lock, and the lock remains held through
launch. For an ephemeral job it is released once the job's pane runs, because
every census counts the pane from then on. `tend` recounts local agents between
respawns, so one pass cannot reuse a slot. A BUSY owner (another launch holds its
lock) still refuses a crew launch; retry. A job launch waits for it, in
[queue order](ephemeral-agents.md#the-spawn-queue). A busy refusal names the
holder its lock file records, for example `account admission authority rig-a busy
(held by rig-b launch eph-review-1a2b3c (pid 4242) for 12s)`; a holder from an
older binary reads `holder UNKNOWN`.
The owner's helper may print login noise before its ready line, and a helper
still waiting on the owner's lock gets up to 12 more seconds to report BUSY, so
a slow SSH connection to a busy owner is never mistaken for an unreachable one.

When the owner is unreachable, or none is configured, the launching host takes
its own lock and admits against fresh censuses of reachable peers plus the last
census of each unreachable one. Real policy still refuses: FULL STOP, a frozen
account, the account cap, and a full gaming hold (unless `--despite-hold`). Every
launch admitted without a fresh census of every host prints one line, for example
`admission: rig-a unreachable; admitted locally against rig-a's last census (age
14h, 3 live)`. While the owner is unreachable, `st fleet tend` on the launching
host also runs the fleet-wide sweeps the owner normally runs.

Degraded admission trades the single lock for availability. Two hosts admitting
at the same moment without a common lock can each miss the other's newest launch,
so the cap can be exceeded by at most one launch per concurrently admitting host,
and only while the owner is unreachable or unconfigured. Every count is otherwise
conservative: an unreachable peer is charged its last observed occupancy, never
less. The remote lock needs `python3` and POSIX file locking on the SSH host.

The local governor JSON includes `admission_owner`. A reachable peer whose value
is missing or disagrees holds growth, including when it runs an older binary. To
change the owner, configure the same value (or none) on every host.

This coordinates the configured `st` launch paths in a connected fleet. It is not
a distributed consensus or fencing service: out-of-band launches or loss of the SSH lock connection during a launch can defeat
serialization. Do not claim a hard quota boundary under those conditions.

## Configured pace in the Creel advisory

The headless Creel controller receives each lane's `[[governor.pace]]` rows
alongside its usage evidence. A ratio of `1.5` sets the trajectory to 1.5 times
linear usage, capped at 100%; an optional window length is carried unchanged.
Unconfigured windows retain Creel's declared trajectory. Admission caps and drain
thresholds are unchanged. Both `st crew --governor` and `st fleet tend` use this
same target. If the configured Creel probe predates this contract, the adapter
reports the advisory unavailable rather than displaying an outdated target.

## Spending envelope (`curve`)

A `[[governor.pace]]` row may declare a `curve` instead of a `ratio`: points of
`[elapsed_pct, max_used_pct]`, linearly interpolated, starting at elapsed 0 and
ending at 100, with used never decreasing.

```toml
[[governor.pace]]
window = "seven_day"
curve  = [[0, 20], [14, 40], [43, 65], [71, 80], [86, 90], [100, 100]]
```

The window is on pace while its used percentage is at or under the envelope at
the current elapsed. This expresses a front-loaded burst (20% allowed
immediately, 40% by the end of day one) with a reserve kept for the final
days (80% by day five, 90% by day six), which no single ratio can. The gate,
the utilization line and `st_governor_pace_bound` read the envelope's ratio form
`curve(e)/e`; the line names the envelope itself, e.g.
`seven_day 86%used/66%elapsed =1.31x vs 77% envelope`. Creel receives the bound
at the current elapsed, and its advisory is unavailable when that cannot be
stated. A row declaring both `ratio` and `curve` is refused. Drains are
unchanged.

The armed stranded-owner duty and item census runs on every fleet-owner pass,
before best-effort sweeps and outside their rotation. Its existing inventory,
repair-action and backend-read bounds apply independently; its time does not
consume the following 120-second best-effort admission budget. A slow cycle
cannot skip this observation. Census failures remain incomplete/unknown, and
no in-flight mutation is interrupted to enforce a wall-clock deadline.

An operator-stop notice whose delivery is uncertain (send raised, or a pass
died mid-send) is first read back from the keyed inbox. If that does not prove
delivery, the notice is resent once per pass, after the pass's first-time
notices have used the budget. Each stop generation gets at most three sends in
total, the first one included, and the least recently attempted notice goes
first. The attempts persist in `stranded-work/notice-intents.json` across
restarts. Once the bound is reached, the notice is only read back. Work is
never released while its notice is UNKNOWN.

Read-backs do not use the time for sends and releases. Each kind of work stops
starting new calls at its own limit, and a call in flight may finish:

| Work in one pass | Starts no new call after | Count limit |
|---|---|---|
| Read-backs of earlier releases with an unknown outcome | 30 s | 20 |
| Read-backs of uncertain notices | 60 s | 20 |
| Operator-stop notices (first sends and resends) and releases | 60 s | 10 notices, 40 releases |

The last remote call of these three kinds therefore starts within 150 seconds
of the start of this step, plus the overrun of one read of each kind. The board
census before this step is not part of that time. The least recently read entry
goes first, so calls that keep failing cannot hide the others. A notice that got
no read-back in a pass is not resent in that pass.

After each pass the sweep logs `stranded-owner delivery_s=… readback_s=…
reconcile_s=… release_s=… sends=… readbacks=… readbacks_deferred=…
retries_deferred=…`. `delivery_s` covers sends only; notice read-backs are in
`readback_s` and release read-backs in `reconcile_s`. These figures separate
delivery and release latency from census cost in the sweep's `wall_s`.

Idle crew wakes run on every fleet-owner tend pass, even when optional sweeps
rotate. A claimed wake item remains the retry target while the pane stays idle,
including after failed delivery and across tend restarts; retrying does not claim
another plate item. Existing unrelated active anchors do not become retry targets.
Non-owner hosts retain local supervision but do not run this shared-board sweep.

### Ranking action lists

The owner tend sweep sends both new-seed batches and unranked reminders
to the role selected by `[triage] recipient_role` (default `administrator`).
It repeats open, unlaned work every pass: a total count
and the oldest ten items, even if those items were previously announced.
When a batch is due, the reminder follows it in the same message so the
reminder cannot occupy the pane first. A failed send leaves the batch pending.
New-seed notices show current priority, board lane, team lane, directive
link evidence and a suggested `st work item update` command. Directive P0
work is suggested for Next (Now when already in progress); other directive
work goes to the top of Later. Ordinary work is suggested for Later or a
reasoned closure. Unknown directive evidence is shown explicitly.

The administrator ranking digest reports unlaned work, directive-linked
work outside Now/Next, and ordinary work occupying Now/Next while directives
wait. These notices advise; they do not rewrite lanes or ranks.

Directive evidence uses a bounded flat read of operator links, labels and
parent relations and epic types. An explicit `directiveKind` must be
`operator`. Older directives without a kind retain the legacy name check.
A direct link applies to its target. Inheritance requires a recorded parent
path to a typed epic, so a dotted ID alone cannot promote work. Resolving
paths locally keeps the read count independent of the number of candidates.
The read omits parent edges from closed leaves so completed evidence
items do not exhaust the budget. It keeps closed intermediates with children
in either the shared or ephemeral graph to preserve paths for active work.
The query requests one overflow row beyond 4,096 and has a two-second,
512 KiB budget. Incomplete reads discard graph evidence, while explicit
local labels remain usable. Administrator READY witnesses use the same
snapshot evidence after priority and exact rank, before date and ID ties.

Plate ordering preserves
lifecycle, readiness, lane and explicit rank before applying the signal;
Now/Next continue to suppress priority ordering. A tracker invocation reads
its directive index at most once for plate/queue selection. Capacity-only
reads do not request it. An unavailable or incomplete index is UNKNOWN.

## Action handoffs and stalled holders

Successful `st inbox` sends and `st work item comment` calls record action
requests for apply, merge, review or build on an item owned by the requester.
Inbox requests use the envelope recipient; comments require an explicit
`@recipient`, `recipient:` or `ask recipient` addressee. Requests are keyed by
item, requester and target, so a repeated request retains its original age.
A target's comment or applied/merged/reviewed/built announcement resolves the
request; closing the item resolves it too. Observation failures are reported as
UNKNOWN without changing the outcome of an already successful send or comment.

Either participant can withdraw a request by sending the other participant
`st inbox -d OTHER "withdrawn ITEM"`. Use that exact message with the item ID.
The send clears only that pair's handoff on the host observing the send.

A new handoff has a 15-minute grace period even if its requester was already
idle. When a stall notice is due and the recipient can receive it, tend batches
the item status checks and reads each distinct pull request once. Closed
items and merged or closed pulls silently clear their handoffs, including
older saved requests. A request missing from the active list gets the same
checks after the idle threshold, without generating a notice from absence.
For a bare pull number, supply `--repo OWNER/REPO` or a unique `repo:OWNER/REPO`
item label. An ambiguous or unavailable status keeps the request and marks
its notice UNKNOWN. Tend checks again before each eligible digest, including
escalation to administrators within an hour of the lead's notice. If the
oldest request clears, the next request keeps its own 15-minute grace period.

The normal tend pass separately observes prompt-idle pane state. After 15
minutes of observed idle time, a holder of in-progress work is reported in a
STALL notice to their lead, including the oldest unresolved handoff and its
time, or the absence of a handoff and live ephemeral job. Administrators get
the stall only when the holder has no lead in the roster, or once the stall is
four hours old and the lead has not acted on it.
A live ephemeral job on the item or spawned by the holder suppresses the notice.
Busy or unreadable panes reset the idle observation; process liveness alone
cannot establish idleness. The first observation starts the clock, so a restart
without an observation ledger cannot claim earlier idle time.

Each recipient gets at most one notice an hour: a digest of every stall routed
to them, capped to fit one inbox message. A new digest supersedes the previous
one only after the recipient has read it. A recipient whose pane is not live
(absent, wedged, auth-dead, usage-limited or unreadable), whose previous digest
is still unread, or whose receipt cannot be read is recorded under
`undeliverable` in the tend state and sent nothing; nothing is queued for it.
Notices use durable inbox receipts independent of generic stop notifications.
While the digest is unread, `st inbox` shows the latest stalls, duration,
reason, UTC observation time and tick count on the same receipt. Tend marks
that receipt read when all its stalls clear. An unreadable pane alone cannot
prove recovery. The transport keeps the original payload for retries.
Partial delivery retries the same payload and receipt identity. Build requests include a task spawn
command when the repository is known. Review and merge requests include a spawn command when the request
supplies the repository (`--repo` or a GitHub pull URL), PR number and, for
merge, the full `--head` SHA. Missing bindings are never guessed. For an apply handoff, name one
item and end the request with `--repo OWNER/NAME --ref SHA --limit GROUP --tags TAGS`. Tend
includes the scoped apply command only if the explicit scope passes local
validation and the whole command fits. A repeated apply request replaces the
scope without resetting the wait. Spawn still checks the merged main commit
and protected slot. State lives in
`notify/action_handoffs.json` under the configured root.

### Owner plate read evidence

Each call to `seeds_plate.owner_rows` counts once, including a display cache
hit. A roster counts as one call regardless of size. Normal tend passes with
governor lanes and a configured gateway publish the counters in job
`st_governor`. The exporter reads local state without querying the tracker.
Readers and tend must share the same state directory and one physical host
instance. The locked `plate-admission-outcomes.reads.json` snapshot lives
beside the admission log under the user's XDG state directory. It survives
process restarts. The first natural completion initializes all counters at
zero and increments the appropriate ones.

| Metric | Meaning |
| --- | --- |
| `st_owner_plate_reads_total{result="ok|consistency|other_error"}` | Three counters for complete answers, terminal consistency failures and all remaining incomplete or raised calls |
| `st_owner_plate_consistency_affected_total` | Calls encountering at least one consistency change, including entity repairs, recovered restarts and terminal failures. HTTP 408 narrowing alone does not count |
| `st_owner_plate_last_completed_timestamp_seconds` | Latest completion of any outcome |
| `st_owner_plate_last_consistency_timestamp_seconds`, `st_owner_plate_last_other_error_timestamp_seconds` | Latest affected completion and latest other failure, zero until observed |
| `st_owner_plate_started_timestamp_seconds` | Start of continuous counter history |
| `st_owner_plate_export_ok`, `st_owner_plate_export_timestamp_seconds` | Snapshot health and export time. Missing, interrupted or invalid state emits health zero and omits the read series |

For automatic evaluation, provision `st_owner_plate_expected{instance="…"} 1`
from the active caller inventory independently of the gateway. Preserve the
pushed job and instance labels. Use the short physical hostname, one exporter
per instance, and a scrape interval below one minute.
With tend running every 12 minutes, exports remain fresh for 36 minutes
(three intervals). Scraping the same export does not refresh its timestamp.
Load `examples/alerts/owner-plate.yml` through managed
configuration. Check the contract with
`promtool test rules examples/alerts/owner-plate.test.yml`.

`OwnerPlateConsistencyFailure` includes recovered errors. The latest failure
timestamp covers errors before the first scrape. `OwnerPlateEvidenceMissing`
includes idle hosts, stale exports, counter resets and incomplete minute
coverage. Expect it during the first hour. Only accept a clean hour when
every expected active instance has `instance:owner_plate:healthy_1h == 1`
on deployed natural traffic. Other errors suppress that signal even with
complete evidence. An empty inventory cannot establish health.
