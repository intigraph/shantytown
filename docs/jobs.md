# Scheduled & event jobs

**Job config lives in Quipu, and st does not run cron jobs.** Directive
crew/scheduled-jobs (2026-11-13): *"No more cron jobs and st shouldnt support
that but facilitate easier creation."* A scheduled job is a declaration in the
deployment's jobs graph, and Chaski fires it. `st work jobs new` writes that
declaration in one command. Job files under `<root>/jobs/` are **deprecated**:

- A job file with a `cron` or `every` trigger is **refused**. The refusal names
  `st work jobs new`. A refused file is reported on every tend pass, and
  `st work jobs list` exits 1 while the file exists.
- Event (`on`), `when` and `manual` file jobs still load during a migration
  window, and every `st work jobs` read prints a deprecation warning. Move them
  to Quipu and delete the file.
- Once `[jobs] graph` is set, `st work jobs list` and `check` read only the
  graph. They never fall back to TOML. The tend pass also stops running file
  jobs, so nothing runs that the read surface cannot show. It names the
  ignored files on every pass, and `list` names them too.

**Operator note: do not set `[jobs] graph` on a host whose event (`on`) file
jobs are still live.** Graph mode stops tend from running *every* file job,
event jobs included, and nothing replaces them until the Chaski consumer
(aegis-6vf.11) fires Quipu-declared jobs. On such a host the event jobs stop
with only a warning line on each tend pass. Measure first:
`grep -lE '^on *=' <root>/jobs/*.toml`. Leave `graph` unset there until
aegis-6vf.11 has shipped and the jobs have moved.

**Migration gate.** A host that still has live cron/every job files sets
`[jobs] timed_files = "migrate"` before it deploys this change. Its timed files
then keep firing, and every tend pass and every `st work jobs` read warns that
they are still firing. The default is `"refuse"`. Measure each host first:
`ls <root>/jobs/*.toml` and look for `cron` or `every`. Move each job with
`st work jobs new`, delete the file, then remove the setting. The cron/interval
evaluator stays in the source only for this window. It will be deleted once
every host has been measured free of timed job files.

A refused timed file binds no duty, so it does not make the host's duty
inventory incomplete. Any other broken job file still does.

## Declare a Chaski scheduled job that runs a Shuttle workflow

Chaski's Quipu-declared scheduled jobs (Chaski `docs/quipu-scheduled-jobs.md`)
read one `quipu:ScheduledJob` node per job and start a pinned Shuttle workflow
when it falls due. `st work jobs declare` writes that node in one command:

```sh
st work jobs declare weekly-digest --graph urn:aegis:scheduled:chaski \
    --owner operator --every P7D --start 2026-12-01T09:00:00 --tz Europe/Berlin \
    --workflow weekly-digest-v1@3 --digest <workflow sha256> --host host-a \
    [--focus IRI] [--param name=IRI] [--grace SECONDS] [--shadow] [-n]
```

- The schedule is either `--every` with an ISO 8601 duration (weeks, days,
  hours, minutes or seconds, no months, at least 60s) anchored at `--start`, or
  one `--deadline` timestamp. `--tz` is required, and a time without an offset
  is read in that zone.
- The node is always written with `enabled false`. `--shadow` adds
  `shadow true`, so Chaski records would-start firings only. Enabling a job is a
  separate, reviewed change. This command never enables anything.
- It prints the node and the canonical `job_digest`. The digest is Chaski's
  `job_digest` over the same fields, and the operator pins it in Chaski's
  scheduled-jobs config (`pins: {<name>: <digest>}`). `-n` prints the same output
  and writes nothing.
- It refuses to replace an existing node or label. It writes through Quipu's
  authenticated write path and reads the node back with Chaski's own loader
  query. It succeeds only if the served fields hash to the printed digest and
  `enabled` reads back `false`.

`--graph` is required and names the graph Chaski's config reads. It is not the
`[jobs] graph`. Exit codes match `new`: 0 written and verified, 1 refused with
nothing written, 2 outcome unknown (read back before you retry).

## Declare a scheduled job

```toml
# shantytown.toml
[jobs]
graph = "urn:aegis:scheduled:jobs"     # the Quipu graph Chaski reads
```

```sh
st work jobs new weekly-podcast --weekly tue 09:17 --tz America/New_York \
    --host mac --inbox lex --message "make this week's overview podcast" -n
```

`-n` prints the exact declaration (Turtle) and writes nothing. That output is
the review. Run the same command without `-n` to write it. The command:

1. builds the declaration and passes it through the same reader `list` uses, so
   it cannot write anything the catalogue would refuse;
2. refuses if that job name is already declared on that host (changing a job
   is a separate change, not an overwrite);
3. writes it to the graph through Quipu's authenticated write path, treating a
   SHACL `conforms: false` answer as a refusal;
4. reads the job back and succeeds only if the same revision is there.

Exit 0 means the job was written and read back. Exit 1 means it was refused and
nothing was written: an input refusal, an existing job, missing write
credentials, or a SHACL `conforms: false`. Exit 2 means the outcome is unknown,
because the write may have been committed. That covers a transport failure, an
error answer from Quipu, and any failure to read the job back, including a graph
that no longer decodes. Run `st work jobs list` before you retry.

`--weekly DAY HH:MM` is local time in `--tz` (default UTC). `--every 6h` is a
fixed interval of at least sixty seconds. There is no cron syntax. `--host`
takes a host name (`urn:shantytown:host:<name>`) or an IRI. `--owner` defaults
to `$SHANTY_AGENT`. `--disabled` declares a job that is listed but never fired.

The declaration uses the schema.org/Quechua profile described below. The job is
a `schema:Action` named `urn:shantytown:job:<host>:<name>`. Its `schema:target`
is `urn:shantytown:inbox:<agent>` and its `schema:description` holds the message.
The declaration is a pure function of the command's arguments, and it never
reads the clock. The activation anchor is fixed: for `--every`, intervals
count from 2026-01-05T00:00:00Z. For `--weekly`, the anchor is the first such
slot in the zone after that instant. A slot that falls in a DST gap or fold
that week is moved to the next week where it exists exactly once. The revision is
a content hash, so the `-n` output you review is byte-for-byte what is written. Chaski's generic inbox action reads these fields (aegis-6vf.11 is the
Chaski/Quipu side). No emitter entry, shuttle config, deliver-script branch or
manifest hash is edited by hand.

## Legacy file jobs

The rest of this page describes the deprecated file format, which is kept for
the migration window. Before this change, a job was recurring work declared in
a file: *at 08:43 every day, tell hammond to run the repo patrol*; *when someone
outside the project opens a PR, create a triage item and hand it to an agent*.
One TOML file per job lived in `<root>/jobs/`, and `st fleet tend` evaluated
every job on each pass. Today tend runs only the file jobs that still load
(see the top of this page), and none once `[jobs] graph` is set.

## Delegate a host's scheduler to Chaski

After installing a version of st that recognizes this setting and admitting
the host's jobs to Chaski and signed execution, configure that host's
`shantytown.toml`:

```toml
[jobs]
scheduler = "chaski"
```

This skips tend's entire local job evaluator, before reading TOML or creating
a local runner. Manual local `st work jobs run` and `check` also refuse, preventing a
second execution path. Other hosts keep the default `scheduler = "local"`.
The setting does not install, start or validate Chaski. Verify its declarations,
signed firings and delivery, missed-deadline handling and rollback before the
cutover. Fence and drain the old local firer, retain pending/unknown claims,
then set this mode before enabling the replacement as sole firer. Stop the
replacement before restoring local firing; never reset claims for a rollback.
Reconcile completed slots across both retained ledgers before enabling local
firing again, so a stale local cursor cannot replay a Chaski-completed slot.
An invalid or unreadable configuration refuses local execution rather than
using default configuration to start the old scheduler.

Legacy list/history remain explicit local inspection surfaces for retained
rollback data; they do not report Chaski runtime acceptance. Use `--graph` for
Quipu declarations as below. The original TOML, ledgers, claims and outboxes
are retained. This change does not change the tend supervision cadence.

## Read Quipu declarations

The explicit graph read surface is available while signed execution is being
integrated. It does not select an execution backend or change the tend sweep:

```sh
st work jobs --graph urn:example:scheduled-jobs --expect-job urn:example:job:review list
st work jobs --graph urn:example:scheduled-jobs --expect-job urn:example:job:review --json list
st work jobs --graph urn:example:scheduled-jobs --expect-job urn:example:job:review check review
```

The graph must contain the opt-in Quechua scheduled-jobs profile: an Event links
an Action through `schema:potentialAction` and a Schedule through
`schema:eventSchedule`. The reader requires explicit RDF types, revision,
owner, host, target, enabled state, timezone and anchor. It admits either a
fixed interval of at least sixty seconds, or `P7D` with exactly one Schema.org
weekday and `startTime HH:MM:00` in the IANA zone. Weekly anchors must match
that local weekday/time. Gaps and overlaps refuse; other calendar syntax stays
unsupported. The weekly JSON form has `interval_s: null`, integer `weekday`
(Monday=0) and `local_time: HH:MM`, so no consumer can mistake it for elapsed
604800 seconds. Fixed JSON keeps its existing fields. Each weekly occurrence
needs a fresh UTC deadline from a compatible calendar scheduler.

### Calendar admission demonstration

`python3 docs/demos/calendar-catalogue.py` applies the same synthetic typed RDF
rows to base `82c0f0394b06acbb2e3738a6bb7ec5bb7f1160cf` and the candidate.
The base refuses the weekly form; the candidate reports a disabled weekly job
with `interval_s: null`, while the fixed control's decoded fields are identical.
The exact source head is supplied in the PR. This is a read-only source fixture,
not a server query, installed reader or execution admission.

Download the [recording](demos/calendar-catalogue.log) and
[timing](demos/calendar-catalogue.timing), then use
`scriptreplay --log-out calendar-catalogue.log --log-timing calendar-catalogue.timing`.
Terminal playback was checked; no inline video is claimed.
Disabled declarations stay visible. Multiple schedules per job require a future
explicit overlap admission and are currently refused.

`list` reports declarations, without asserting executable admission or signed
run health. `check` validates declarations and exits 2 because firing eligibility
is not yet available. `run` and `history` refuse in graph mode rather than using
local commands or local run records. An unavailable, empty, truncated or invalid
catalogue also exits 2; there is no TOML fallback. A nonempty graph alone cannot
prove every expected job exists. Repeat `--expect-job` for known identities to
make deletion of one job fail even when other declarations remain valid; without
these controls the command explicitly reports membership coverage as UNKNOWN.

For adapters in another process, put `--json` before `list` or `check`. The
versioned object contains `schema_version: 1`, the selected graph, typed `jobs`,
and explicit `UNKNOWN` runtime verdicts. `membership.required` lists only the
identity controls actually checked; `required_identities_verified` does not
claim the complete host inventory was supplied. Without controls membership
stays `UNKNOWN`. Errors emit no catalogue object and retain their nonzero exit
status; JSON without `--graph` refuses before reading local TOML.

This source capability does not load the profile into a server, register a
signing key, fire a schedule or retire an existing cron job. Calls without
`--graph` retain the existing TOML behavior below.

The opt-in [fixed inbox child](scheduled-inbox.md) supplies the result descriptor
expected by Chaski's signed scheduled receiver. It reuses normal durable inbox
delivery; it does not change this catalogue reader, enable a schedule or remove
the tend sweep. Calendar recurrence and production pilot acceptance remain
separate gates.

The source-only [seed-before-assignment library](scheduled-seeds.md) supplies
keyed creation/readback and a durable no-repeat boundary for an admitted agent
firing. It does not select an execution backend, enable a schedule, change the
catalogue reader or remove the existing tend sweep. Runtime integration and
calendar semantics remain separate.

## Why it is shaped like this

Before this, every recurring job was one of two things. Some were sweeps
hard-coded into tend. The rest were host crons, launchd agents or harness
session crons outside st, and those failed silently in every way a cron can:

- a unit that ran a bare `st` could not exec it, and failed 687 times in two
  days while the timer reported itself healthy;
- cron sends with no `SHANTY_ROOT` were never written to the send journal;
- a failure was never retried, and nobody was told;
- patrols on a harness session cron died when the session was relaunched and
  expired after seven days.

The tend pass already runs every five minutes. It has the store, the journal,
per-sweep crash isolation and a pass budget. A job evaluated there gets all of
that without extra setup. That is why `docs/features.md` still says there is
**no resident scheduler**. Nothing waits, sleeps or listens. A pass asks each job
"are you due?", runs the ones that are, records the result and exits. Every
trigger is a pull with a cursor, so a missed pass makes a job late but never
drops it.

The cost of that choice is precision. A cron job fires within one tend
interval of its slot (up to five minutes late), not on the second.

## The file

`<root>/jobs/<name>.toml`. The file name is the job's name (lowercase letters,
digits, `-`, `_`). An optional `name =` must match the file name.

```toml
description = "what this is for"   # optional
enabled = true                      # default true
host = "laptop"                     # or ["laptop", "server-1"]; default: every host with the file
timeout = "10m"                     # exec only; default 10m
catch_up = true                     # cron only; default true

[trigger]                           # exactly one of: cron, every, on, manual
cron = "43 8 * * *"                 #   ...and `when` may sit beside any of them

[action]                            # exactly one of: inbox, dispatch, exec
inbox = "hammond"
message = "run the repo-patrol skill"

[retry]                             # optional
max = 2                             # retries after the first attempt; default 2
backoff = "5m"                      # doubles each retry; default 5m
```

Validation is strict, and errors name the file and the field, for example
`bad.toml: trigger.cron: '61' is outside 0-59 in the minute field`. An unknown
key is an error, not a key that gets ignored. For example, a misspelled
`authr_not` would otherwise match every PR. A broken file never stops the other
jobs or the rest of the tend pass. It is reported on every pass, and
`st work jobs list` exits 1 while it is broken.

## Triggers

| trigger | fires | notes |
|---|---|---|
| `cron = "m h dom mon dow"` | on each matching minute, host-local time | `*`, `*/n`, `a-b`, `a-b/n`, lists, `mon`/`jan` names, `7` = Sunday. When both day-of-month and day-of-week are set, a day matches if **either** does (Vixie cron) |
| `every = "6h"` | when that long has passed since the last firing that finished | a job that has never run fires on the next pass |
| `on = "<source>"` | once per new event past the job's cursor | see below. The first pass **seeds** the cursor and fires nothing, so a new job does not dispatch the whole backlog |
| `when = "<shell>"` | alone: each time the check goes from failing to exit 0 | beside another trigger: a **guard**. A failing guard delays the firing but never cancels it |
| `manual = true` | never on its own | only `st work jobs run` fires it |

**catch_up** (cron). If the host was asleep and the pass sees a slot more than
ten minutes late, `catch_up = true` runs it once, however many slots were missed.
`catch_up = false` skips a late slot and waits for the next one.

**Event sources** (`on =`):

| source | needs | `match` keys | `{{event.*}}` fields |
|---|---|---|---|
| `gh.pr.opened`, `gh.issue.opened` | `repo = "owner/name"` | `author`, `author_not`, `title` (glob) | `number`, `title`, `author`, `url`, `repo` |
| `bead.created`, `bead.closed` | the deployment's tracker | `title` (glob), `label`, `assignee` | `id`, `title`, `status`, `assignee`, `labels` |
| `quipu.tx` | quipu configured | `source`, `actor` (glob) | `id`, `source`, `actor`, `timestamp` |

GitHub is polled with `gh pr|issue list --state all` (the newest 100), and the
cursor is the highest number seen. Beads are read once per pass for all jobs,
including closed beads. Quipu reuses the `st ops subscribe` transaction client.
If a source cannot be read, the cursor stays where it is and the job says so.
The events are delivered on a later pass, not skipped.

## Actions

Each action goes through the command it names. It is not a second
implementation of that command.

- **`inbox = "<agent>"`**, `message`, optional `durable = true`: the same code
  path as `st inbox <agent> <message>` (`-d` when durable). The text is
  prefixed `[job <name>]` so the receiving pane can tell a scheduled nudge from
  a person.
- **`dispatch = "<agent>"`** or **`dispatch = "role:<role>"`**, `title`,
  optional `body`, `labels`, `priority`: creates a work item (as `st task`
  does), then hands it over with `st go`. The job goes through the same triage
  gate, governor and pane read-back as `st go`. Like `st go`, it **must** carry
  `quipu_node = [...]` or `no_graph_context = "<why>"`, checked when the file
  loads. A role goes to the first card with that role that accepts the
  dispatch, in name order. The created item is remembered across retries, so a
  refused delivery does not create a second item.
- **`exec = "<shell>"`** or **`exec = ["argv", ...]`**: runs under `timeout`,
  with `SHANTY_ROOT`, `ST_JOB` and `ST_JOB_EVENT` (JSON) in its environment. In a
  tend pass it starts **detached** and is collected on a later pass, so a
  twenty-minute job cannot hold supervision for twenty minutes. Output goes to
  `<root>/jobs/.state/<name>.log`.

Templates use `{{date}}` (YYYY-MM-DD), `{{time}}`, `{{job}}` and `{{event.<field>}}`
(only with an `on` trigger). A field the event does not carry fails that run and
names the fields the event does have.

## Runs, retries, and who gets told

Each attempt appends one row to `<root>/logs/jobs.jsonl` with start, end, ok and
error. Per-job state (cursor, last slot, the pending queue, the last 20 runs)
lives in `<root>/jobs/.state/<name>.json`.

A failed attempt is retried after `backoff`, then `2×backoff`, `4×backoff`, and
so on, up to `retry.max` retries. After the last one the job **gives up** and
records one job-failed event for the administrator, naming the job, the error
and `st work jobs history <name>`. A job that retries forever hides a broken
job. A job that gives up without telling anyone is the silent cron this feature
replaces.

Hosts: a job with no `host` runs on every host whose root has the file. A job
that names hosts runs only where `[host] name` matches. On a deployment that
declares no host name, a host-scoped job does not run, because "probably this
host" is how one job ends up firing on two machines.

## The CLI

```
st work jobs new <name>      declare a scheduled job in Quipu; -n prints it and writes nothing
st work jobs declare <name>  write one Chaski ScheduledJob node (enabled false); prints the job_digest to pin
st work jobs [list]          every job: trigger, next due, last result, action
st work jobs check [name]    would it fire NOW, and why — reads sources, writes nothing
st work jobs run <name>      fire once now, in the foreground; recorded, never retried
st work jobs run <name> -n   print the rendered action
st work jobs history [name]  recent attempts from logs/jobs.jsonl
```

## Running tend on a Mac

`st fleet tend --install` writes a launchd agent on macOS
(`~/Library/LaunchAgents/shantytown.st-tend.plist`, `StartInterval` 300,
`RunAtLoad`) and loads it with `launchctl bootstrap`. The plist uses the
**absolute** path of the `st` you ran, sets `SHANTY_ROOT`, and carries your
shell's `PATH`, because launchd starts jobs with `/usr/bin:/bin` and tend calls
tmux, git, gh and br. It also carries `SHANTY_BACKEND`: the deployment's `[env]`
value takes precedence over the installing shell, with `files` as the standalone
default. Invalid routing configuration refuses installation before any write.
Peer governor SSH failures retain recognized causes from the final diagnostic
line, such as “No route to host”; arbitrary remote stderr is not echoed.
`--uninstall` removes it and refuses to touch a plist that
st did not write. Linux keeps the systemd user timer, unchanged.

## Examples

A daily patrol that wakes an agent. This replaces a session cron that died with
the session:

```toml
# <root>/jobs/repo-patrol.toml
description = "repo and web-mention patrol"
host = "mac"

[trigger]
cron = "43 8 * * *"

[action]
inbox = "hammond"
message = "run the repo-patrol skill"
durable = true
```

Twice a day on weekdays, retried harder because a missed patrol is a missed
reply:

```toml
# <root>/jobs/job-patrol.toml
description = "recruiter mail and LinkedIn triage"
host = "mac"

[trigger]
cron = "57 9,13 * * 1-5"

[action]
inbox = "hammond"
message = "run the job-patrol skill ({{date}})"
durable = true

[retry]
max = 3
backoff = "10m"
```

An event job that dispatches triage when someone other than the owner opens a
PR:

```toml
# <root>/jobs/pixelsrc-outside-pr.toml
description = "triage PRs from outside contributors on pixelsrc"

[trigger]
on = "gh.pr.opened"
repo = "example-org/pixelsrc"
match = { author_not = "repo-owner" }

[action]
dispatch = "hammond"
title = "triage outside PR example-org/pixelsrc#{{event.number}}: {{event.title}}"
body = "Opened by {{event.author}}: {{event.url}}. Read it, label it, reply or route it."
no_graph_context = "outside contributions are not modelled in the graph yet"
```

## Not yet

This is a first slice. It does not yet include: `gh.release` and
`file.changed` sources, or recording runs as quipu facts. Each of those is a
separate change. Loose host crons no longer move into job files: timed job
files are refused, and a schedule is declared in Quipu instead.


## Store admission and terminal failure notices

Scheduled commands resolve plumbing from the deployment's
shantytown.toml [env] table before ambient environment variables.
For a Seeds board, declare SHANTY_BACKEND="seeds", exactly one of
SHANTY_SD_STORE or SHANTY_SD_QUIPU, and SHANTY_SD_PREFIX there.
QUIPU_SERVER alone identifies an ontology service, not a work board.
Shell startup files and a tmux server's global environment are insufficient
configuration for launchd or cron jobs.

The command st work jobs check [name] performs the Seeds adapter's read-only
store identity admission for enabled local durable inbox and dispatch jobs,
even when they are not due. A missing, unreachable or mismatched store exits 2.
This does not send a message, prove recipient delivery or establish complete
schedule coverage. Disabled, other-host and exec-only jobs do not trigger it.

After scheduled retries are exhausted, the CLI records one job-failed event
for the administrator through the existing local event/drain channel. This
channel does not depend on the failed work store. The event names the job,
history command and routing checks; raw action output stays in local history.
Its stable firing key prevents replay from recreating a consumed notice.
The normal administrator drain renders it as a job alert, not an agent stop or
untracked-work report. Persistence is not proof that the administrator has
received it: verify the administrator's normal local drain separately.
If no administrator or event write is available, the run reports that it could
not notify the administrator.

Before installing a delivery change, coordinate an observed installed smoke,
a test silence and a separate reader receipt. Preserve the job state, event
files (including consumed records), scheduler ledgers and canonical config
backup across rollback. Use an isolated tmux socket for source verification.

Manual Antigravity advisory reviews use `[action.agy_review]`; see
[the agy harness reference](harnesses.md#attended-advisory-review-jobs) for the
schema, private credential lifetime, exact-head result contract and limitations.
They have no automatic retry or unattended scheduling lane.
