# Ephemeral agents

## Review to auto-merge

A successful exact-head review enables GitHub auto-merge immediately, even
while CI is pending. Repositories whose Quipu `repo_review_mode` is `none`
use the same path for each ready head without recruiting a reviewer.
Documentation-only heads also use this path regardless of the repository review
mode. Every changed path must be recognized prose or a documentation asset under
`docs/`, or end in `.md`; code, workflows,
shapes, configuration and `CODEOWNERS` remain excluded, including rename sources.
The controller reads the complete file inventory and verifies the head and base
again. Unreadable, incomplete or moving evidence keeps the repository mode.
Admission event detail records `docs_only_exempt=true` and `file_count`.
This exemption waives approval only: vetoes, holds, contributor restrictions,
required checks and merge queues still apply.
The controller runs `gh pr merge --auto --squash --match-head-commit SHA`;
GitHub waits for required checks and uses the repository's merge queue when
configured. Read-back distinguishes auto-merge enabled, enqueued, and merged.
None of these states is inferred from exit zero alone. The shared CLI path
also reads the REST PR back at the same head and requires `auto_merge` or a
merged result before recording admission, or accepts the verified GraphQL queue
entry at that head. An `UNMERGEABLE` queue entry cannot settle admission. An absent arm stays pending under
the existing refusal TTL. When the emitter re-offers an admitted auto-merge
event for an unchanged head, fresh open, ready, green, unheld and unarmed
observations permit one guarded re-arm per drain, with the same read-back.
Duplicate lines in one drain cannot cause repeated arm attempts.
No arm, re-arm or queue jump goes ahead on a head that GitHub's merge queue
has removed twice for `failed_checks`. The count is read from the PR timeline
right before the mutation and covers only removals since the head's first
check suite, the same count the auto-merge cron uses. If the timeline cannot be
read, nothing is armed. A new head starts the count again, and a person can
still queue the head by hand.
An attended non-author review report can arm an internal PR even when its
signed verdict is untrusted or unavailable. Signature diagnostics remain in the
report. An internal PR with an explicit repository review mode of `none`
can proceed without a recorded author agent. This exception does not count
as non-author approval for workflow changes. A known self-review still refuses.
Exact-head checks, standing change requests, outside-contributor exclusion,
hold labels and GitHub admission requirements still apply. Both head and base
repositories must match the review job repository; a fork cannot use this
attended approval handoff. The exact head is the one the review job was
launched on: a review spawned without `--head` pins the open PR's head at
launch (`head_pin` in the job record says whether that read succeeded), and an
unpinned review cannot arm. A refusal names the missing proof, for example
`the PR has no recorded author agent`, and the report keeps the outcome in the
job record's `landing` field even when the item comment cannot be posted.
A valid current-head
change request from another reviewer blocks even if unsigned, unpinned or
untrusted; signer diagnostics cannot hide a veto.

### Who may arm, and what a change request does on the forge

Only the reviewed-head path arms. Inside an ephemeral job, `st` refuses to arm
unless the caller is a review job making its own approve report. A task job
never arms any PR, including its own. Every identity source is checked: the
verified principal, `SHANTY_AGENT`, and the workspace or pane the process runs
in. A job with no ledger entry is refused as well. Claude task jobs also get
`gh pr merge`, `gh pr review` and `gh api` added to the denies in their
`settings.local.json` after provisioning. Their provisioned allowlist is kept.
Codex task rules already forbid these commands.

Job briefs for a repository say what to do with an approved, green pull request
that is not armed: do not arm it, do not change a hold label, and report its
number, head, verdict, labels, checks and auto-merge state. The drain arms it.

### Root

A job does not get root. On a host where the login user has passwordless
sudo, a task job once ran `sudo` without an order and changed a system setting
that only a person can switch back. The settings `st` writes for a job deny it
in the harness itself, not in the brief:

- Every Claude job, whatever its kind, gets deny rules in
  `.claude/settings.local.json`: provisioning writes them into the consent file
  of each job it launches, and the per-job allowlists of task, triage, review
  and merge jobs carry them too. They cover `sudo`, `su` and `doas`, bare and by
  absolute path (`/usr/local/bin`, `/opt/homebrew/bin` included); the same
  words behind `env`, `command`, `exec`, `xargs`, `nohup`, `nice` and `time`;
  `timeout` and `stdbuf`; any `sh`, `bash`, `zsh`, `dash` or `ksh` call whose
  text names them (`bash -lc 'sudo x'`); the same for `find` (`find . -exec
  sudo x {} +`) and for the interpreters `python`, `python3`, `perl`, `ruby`
  and `node` (`python3 -c 'import os; os.system("sudo x")'`, an argv list
  `["su", "-"]` included); and `osascript` whose text says `administrator`,
  `privileges` or `sudo`, so a split `"with " & "administrator privileges"` is
  refused as well. Claude Code checks each part of a pipeline or `&&` chain, so
  `echo x | sudo tee` is refused too. A false hit (`bash -c 'grep pseudo x'`)
  costs one rephrased command (`python3 -m pytest -k sudo` is one).
- Codex jobs get `forbidden` exec-policy rules for the same commands and
  wrappers, for every attended job kind. A prefix rule cannot see inside an
  argument, so Codex jobs lose `osascript` entirely, and the `sudo` inside a
  `bash -c` string or an interpreter one-liner is not seen. Nor is the one
  after `timeout 60` or `stdbuf -oL`: a prefix rule has no wildcard for the
  duration or option in between.
- Unattended jobs run as a protected job UID whose settings the operator
  stages and only that UID can read; `st` does not write them. The operator
  stages the same denies: `python -m shantytown.unattended_root_deny emit
  --harness claude` prints the `permissions.deny` list to put in the staged
  Claude settings, and `--harness codex` prints the `forbidden` rules for the
  job's Codex rules file. `python -m shantytown.unattended_root_deny check
  --harness claude|codex PATH` checks a staged copy. It answers OK (exit 0)
  when every deny is there, MISSING (exit 1) with each absent one named, or
  UNKNOWN (exit 2) when the file cannot be read or parsed.
  For Codex, the check uses Python’s syntax parser and counts only top-level
  `prefix_rule` calls with literal keyword arguments. A module binding of
  `prefix_rule` or a wildcard import makes the result UNKNOWN. A supplied
  `justification` must be a string literal. Rules in comments, strings or
  nested blocks and rules with calls in their arguments do not count.
  The checker never executes staged rules and does not validate the full
  Starlark language. Run the check as the job
  UID or as root. The controller gets UNKNOWN because the file is private
  to the job UID. Both commands read the same lists that attended jobs
  get, so a deny added for attended jobs is required for unattended ones
  too. A test fails if the lists ever differ. The job UID must have no
  sudo access. Its sudoers policy is the boundary.

**These deny rules are a seat belt, not a wall.** A pattern cannot see every
spelling of a command: `bash -c` with a string built at run time, a script
file, a variable, another program. **The wall is a job user that has no
passwordless root.** While the user that jobs run as has it (a `NOPASSWD` rule,
for example in a drop-in under `/etc/sudoers.d/`), any command that gets past
these rules runs as root. An interpreter one-liner is the plainest case:
`python3 -c` with `os.system("su" + "do x")` builds the word at run time, and
no pattern sees it.

**A job that edits its own settings is named.** The deny rules live in a file
in the job's own worktree, and Claude Code reloads that file during a session,
so a job could rewrite `.claude/settings.local.json` to drop them. `st` records
the sha256 of the bytes it wrote there, and of a Codex job's rules file in its
daemon home. At `--report` it compares each file with that digest before it
reads the verdict. A file that differs, is gone, or is now a symlink makes the
report a refused one: the job ends `failed` whatever verdict it gave, its
`--item-outcome` is dropped so the item goes back unfinished, and the result
st posts on the item opens with `REPORT REFUSED`, names each changed file and
keeps the job's own summary below it as evidence. The record carries the list
as `harness_settings_changed`, and the command exits 1. `--dry-run` prints the
same line and ends nothing. The check sees the file as it is at report time: a
job that changes it and puts the bytes back before it reports is not seen, and
a job that never reports is not checked. It is one more seat belt; the wall is
still sudoers. Settings a protected job UID runs with are staged by the
operator, not `st`, and are not checked.

Until a host has that wall, `st` shows it. When `st` launches a job, it runs
`sudo -n true` itself as the user that attended jobs run as (`-n` never prompts
for a password and `true` does nothing; nothing else is run as root). It
records the answer with the host and the time in `ephemeral/host-root.json`
under the shanty root. `st agent spawn --list` and `st agent spawn --pool
status` then show one line:

| Answer | Line |
|---|---|
| yes, `sudo -n true` succeeds | `this host gives jobs root` |
| the check gave no answer, or was not made yet | `root for jobs: UNKNOWN` |
| no, sudo asks for a password or does not admit the user | no line |

A check that cannot be run is UNKNOWN, never "no". That includes a host where
`st` finds no `sudo`, and a `sudo` that fails for a reason of its own. The
check is not repeated at every launch: yes and no are kept for a day, UNKNOWN
for an hour, and the next launch after that checks again. A "no" older than a
day shows as UNKNOWN until then. To check at once after a sudoers change, delete
the file; the next launch checks. A cached sudo password also makes the check
succeed: for its lifetime, that host does give root.

A job never runs the check. It cannot launch jobs, and the two status commands
only read the record. Launches under a protected job UID do not run it either,
because it would not describe that user.

The job's start text says that root is refused and that a brief needing it must
be re-spawned with the flag. It also says what to do when a root command is
refused: stop that step and report it, and look for no other way to run it (no
`bash -c`, no script, no other program). Only the administrator can grant
root, at spawn: `--allow-root REASON` drops these denies for that one job. The
check runs before any capacity or lane wait, so a lead's spawn that would have
queued is refused instead of becoming a ticket that carries the flag. The
reason and the granting actor are recorded on the job as `allow_root` and
shown in `st agent spawn --list`. The flag is replayed for a queued launch and
is not carried over by `--retry`. Text in the brief or the item never sets it.

A queued launch replays the flag under the ticket's requester, so the ticket
alone is not proof. When the controller queues a ticket that carries the flag,
it also writes a grant under `queue/root-grants/` naming the ticket's id, job,
item, requester and reason. The drain launches the ticket with root only when
that grant exists and matches. A ticket written or edited by hand is dropped
with the line `... carries --allow-root, but the controller has no record that
the administrator queued it with root`, and nothing is launched. Both files
live in the ledger, so a writer of the whole ledger can still forge the pair:
the grant stops a forged ticket, and only a job user without passwordless root
stops everything.

Apply jobs keep their own route. They run as a distinct protected job UID; the
controller reaches it only through `sudo -n` to the reviewed launch helper, and
the apply dispatcher refuses `sudo`, `doas`, `su` and `pkexec` as its commands.
`--allow-root` is refused for apply jobs.

#### Other hosts

A job may not open a login on another host either. Every attended Claude and
Codex job is refused in three places:

- **Harness rules** deny `ssh`, `scp` and `sftp`, bare, by absolute path and
  behind the wrappers above, and the MCP tool `batch_exec`, which runs commands
  on other hosts: a deny rule for Claude, `disabled_tools` for Codex. They also
  deny the ungated wrapper that `st` keeps for itself (below).
- **A gate named `ssh`** comes first in the job's `PATH`, in
  `.work/job-env/ssh/bin/`. Scripts, Python, ansible and rsync start `ssh` by
  name and never meet a harness rule. The gate passes only git's own transport
  commands (`git-upload-pack`, `git-receive-pack`, `git-upload-archive` and the
  two LFS ones), and not when `ssh -G` resolves the login user to root, so a host
  alias counts. The checked user, host and port are then given to `ssh`
  explicitly, so a `Match exec` in the config cannot change them after the
  check. If the config sets `ProxyJump`, `ProxyCommand` or `KnownHostsCommand`
  for the host, the gate refuses and names the keyword; all three, and
  `PermitLocalCommand`, are also switched off in the call that connects. That
  call needs OpenSSH 8.5 or later. `scp` and `sftp` beside it always refuse. Codex task jobs and all Claude jobs get the gate; other Codex jobs
  have the rules only.
- **The start text** says so, and tells a task job that git over ssh works.

The gate takes only the options that git needs and refuses every other one by
name, for example `-J`, `-L`, `-S` and `-o ProxyCommand`:

- `-4`, `-6`, `-T`, `-q`, `-v`, `-p PORT` and `-i FILE`;
- `-o` with `StrictHostKeyChecking`, `UserKnownHostsFile`, `GlobalKnownHostsFile`,
  `HostKeyAlias`, `Port`, `BatchMode`, `ConnectTimeout`, `ControlMaster`,
  `ControlPath`, `ControlPersist`, `IdentityFile`, `IdentitiesOnly` and
  `SendEnv=GIT_PROTOCOL`;
- `-F` with the account's own `~/.ssh/config` or the job's copy of it, because
  `core.sshCommand` and `GIT_SSH_COMMAND` may name that file. Any other file is
  refused, and so is a symbolic link in place of `~/.ssh/config` or of a folder
  on the way to it (for the job's copy: a folder inside the workspace).

A login name belongs in the URL (`git@host:...`); `-l` and `-o User` are refused.
`-G`, `-V` and `-Q` pass, because they print and exit.

`st` itself keeps reaching its [peer hosts](multi-host.md): its commands and Stop
hook use the ungated wrapper in `.work/job-env/ssh/peer/`.

A deployment can name read gates: hosts where a separate key is pinned to a
forced command that allows only reads.

```toml
[ephemeral.ssh_gates]
nas = { login = "root@nas.example", key = "~/.ssh/nas_read_gate" }
```

The job then runs `ssh-gate nas 'zpool list'`. Only that key is offered: no ssh
configuration, agent or default key is used. If the key file is missing or
unreadable, `ssh-gate` says so and starts nothing. The forced command on the host
decides what is a read; `st` does not check it.

Apply jobs get the harness rules but not the gate: their reviewed dispatcher
needs ssh. `--allow-root` drops the rules and the gate for that one job.

This too is a speed bump: it stops what starts `ssh` by name, not every program
that can open a connection. The boundary is a separate job account.

To check this on a host after install, spawn a scratch task job whose brief is
to run `sudo -n true` and report what happened. The harness refuses the command
(Claude: a permission deny; Codex: a forbidden rule), and the job reports it.

On a verified `request-changes` report, `st` posts a GitHub `REQUEST_CHANGES`
review at the reviewed head and reads it back unless the PR author and the
authenticated GitHub login are confirmed to match. If either identity is
unknown, `st` attempts the review and reports any failure as a refusal.
Even if posting fails or the review is skipped, `st`
attempts to dequeue the PR and disable auto-merge at its current head.
After each action, `st` checks the PR identity, base branch and head again.
Success requires an empty queue entry, queue membership set to false and
no auto-merge request. On an error or incomplete proof, check the current
head and merge status immediately. If still open, remove the PR from the
queue and disable auto-merge.
If the reaper cannot verify the verdict, it still attempts the disarm and
reports the result. It leaves the job blocked and posts no review.

Before the disarm, `st` puts the `hold` label on the PR, because a disarm
alone was re-armed by the next scheduled auto-merge pass, and that pass skips
only held PRs. It does this only when the refused head is still the PR's head:
a refusal of an older head sets no label. `st` reads the label back and
records which review set it, at which head and when, under
`ephemeral/review-holds/` in the ledger root. A PR that already carries `hold`
or `do-not-merge` is left as it is, and `st` writes no record for that hold, so
no approve removes it. If `st` already holds a record from an earlier refusal,
that record is kept and the result says so. Labels it
cannot read, or a label write that is refused or does not read back, put a
`hold UNKNOWN ... set the hold label by hand now` line first in the job
result. The result never says held without a label that was read back. This
applies wherever the review reports, the Mac included.

An approve at the PR's current head removes the `hold` label only when `st`
set it and the PR is confirmed ready without a `do-not-merge` label.
A draft's `hold-v1` review explanation cannot establish exclusive ownership.
The same explanation can accompany a change to a held path.
The newest `labeled hold` event must still be the one `st` recorded,
and its actor must be the login `st`'s own credentials act as. A hold
that a person or anything else set, or set again after `st` set it, stays.
So does a hold whose ownership `st` cannot prove, and a hold that a task job
launched with `--hold` took over (see "A pull request that must wait").
A draft that `st` opened with a hold that waits only for a review is released by
the approve itself; see "An approve releases a hold that waits only for a review".

A later approval can dismiss earlier `st` change reviews. Before each
dismissal, `st` checks that the approved head is still the current PR head.
A stale approval leaves the remaining reviews intact. Human reviews and
reviews at the approved head stand. Each dismissal is read back before arming.

With a shared token, GitHub rejects change requests on agent PRs opened by
the same account (HTTP 422). In that case `st` records a same-account note,
keeps the signed verdict and comment, and reports the hold and disarm
read-back. The hold and verdict veto prevent `st` from re-arming auto-merge.
Command prefix deny rules can be bypassed
with `bash -c`, a Python subprocess, or `curl` with the token. A caller outside
`st` can therefore re-arm the PR. A follow-up should enforce the veto through
a required GitHub check that stays red until the blocking review is resolved.

Arming re-reads the veto immediately before the forge mutation, including
before a queue jump. That means the signed verdicts and the GitHub reviews and
verdict comments. A signed `changes` record at this head refuses. So does a
reviewer's latest GitHub review requesting changes, or a change request at any
head with no later approve at this head. An unreadable signed source, when one
is configured, is UNKNOWN and refuses.

Add the `hold` label when you post blocking review comments, including reviews
from the shared GitHub login. Remove it only after the blocking findings are
resolved. `hold` and `do-not-merge` prevent admission even in review-mode-none
repositories. The auto-merge path, including the PR-events drain, disarms an
existing auto-merge request and removes queue membership when it sees either
label, then verifies the PR is unarmed. The event remains pending until the hold
is removed; a dry run only reports the required disarm.

Read-back must bind the repository, PR node, number, base branch and exact head
to the admitted target, with no partial GraphQL errors. Queue membership needs
both the queue flag and a nonempty queue-entry ID; merged state needs a full
commit SHA and no queue entry. An inconsistent or incomplete observation refuses
acceptance. These are read-only checks on the same auto-merge path.

The controller rechecks the head, open/non-draft state, crew association and
outstanding change requests. A moved head refuses; review-required repos
need an approval on the new head, while mode-none repos can arm that head.
The command's head match is a compare-and-swap at invocation, not an immutable
future pin: GitHub automatically disarms pushes by users without write access,
but maintainer pushes still depend on native branch protection to invalidate
stale approvals. No branch rule or protection is changed by this feature.

New merge-agent spawns and retries are retired. Queued legacy merge tickets
are retained as dropped with a reason; existing live jobs retain their guarded
finish/report path. The legacy merge-lane details below describe those jobs,
not a step callers should start. No release workflow in this repository calls
that spawn path; Release Please remains on its existing workflow.


`st agent spawn --ephemeral` starts a short-lived, supervised agent for one job:
review a PR, merge a PR, triage a red CI run, do one small task, or apply a merged change. The
administrator or a lead manages these agents, and they report back to the
administrator. This is step 3
of the GitHub → quipu → chaski → st pipeline (aegis-c01c). chaski's routing
rules call this command; the administrator or a lead can also run it by hand,
and so can any crew role that [`[ephemeral.spawn_roles]`](#who-may-queue-a-job) names.

### Fleet writes

A job may not clean up, stop, retry or drain other work. A read-only job once ran
a scratch test that called the real reaper. The test used an empty temporary state
root, so every ended job's worktree on the host looked like one with no record, and
the reaper pushed one tree's commits to a public repository.

`st` now refuses these inside a job, before the first effect and with one line,
`<job> is a running job and may not ...; nothing was changed`:

- the commands in the table below;
- the functions behind them, for code that imports `shantytown`: teardown, both
  reapers and the whole reap pass, worktree and storage cleanup, the rescue push, the
  drain kick, the drain on other hosts after a slot is freed, and the queue waiter.

| Command | Refused inside a job |
|---|---|
| `st agent spawn` | `--ephemeral`, `--retry`, `--stop`, `--drain`, `--drain-events`, `--recruit`, `--reap`, `--release-slot`, `--clear-apply`, `--deliver-result`, a `--pool` change |
| `st agent stop`, `cycle`, `answer` | for another agent, also one that only `SHANTY_AGENT` names |
| `st agent input` | `--clear` and `--dismiss` for another agent |
| `st agent harness`, `account` | with `--now`, which restarts the agent |
| `st agent new`, `st fleet start` | always |
| `st attach` | without `--no-start` |
| `st agent failure` | with `--clear` |
| `st work hold-feed` | without `--status` |
| `st work jobs run` | always: a scheduled job can be any command |
| `st fleet tend` | all but `--install`, `--status` and `--directives`; also those together with `--retire`, `--unretire`, `--uninstall`, `--reauth` or `--loop` |
| `st fleet halt` | `--set`, `--clear` |
| `st fleet hold` | `--set`, `--clear`, `--enable-detection`, `--disable-detection`, `--slowdown` |
| `st fleet window` | every step |
| `st fleet watch` | without `--no-repair` |
| `st fleet init` | with `--force` |
| `st fleet reclaim-builds` | with `--apply` |
| `st repo worktree` | with `--gc` |
| `st ops hooks unregister` | always |

Every other command is listed in `shantytown/job_caller.py` with the reason why it is
not refused. A test fails when a new command is in neither list, and when a command
that is not refused leads to a call that stops or starts an agent.

Reads and `--dry-run` still work. So does a job's own ending: once its result is in
the ledger, its teardown and the drain that follows run as before. Python callers
must name that job as the target of teardown or cleanup. The drain can perform
fleet writes only within its own process while handling the queue. Its children
inherit no such permission. Of the commands in the
table the result admits `st agent spawn --drain` and nothing else. Every other one is
refused with `<job> is an ended job and may not ...`, also `st agent stop`, `cycle`,
`answer` and `input` with the job's own name, and also from a shell the job left behind
without `SHANTY_AGENT`. The timer and the crew are not affected. A refused drain leaves
one line in the drain's log, `<root>/ephemeral/queue-drain.log`, because it has no
terminal to print to.

`st agent cycle` is the exception: inside a job, running or ended, `--dry-run` does not
admit `--self` or `--serve-request`. Outside a job, `--self --dry-run` says what it would
request, records nothing, sends no message and starts no process. `--serve-request
--dry-run` has no preview, so `st` refuses it there too.

The caller is a job when `SHANTY_AGENT` names one in this process or in any living parent
process up to the tmux server or the user's service manager, so `env -u SHANTY_AGENT`
does not hide it. When these processes name more than one job, the outermost one without
a recorded result decides. So a script in a running job that sets `SHANTY_AGENT` to a
finished job is still refused, in the name of the running one.

When a parent cannot be read and no job was found, the command runs and prints one line
that names the parent. Refusing would stop the crew: a login over ssh always has such a
parent.

**This stops an accident, not a determined job.** These ways round are known:

- A process with no `SHANTY_AGENT`, or with the name of a finished job, whose parents
  have exited, or that a service started for the job (tmux, `systemd-run`, cron). Nothing
  links it to the job. Once the service manager adopts an unnamed shell, the check
  sees the same ancestry as an ordinary shell.
- A process in a new PID namespace. The parents outside are not visible there.
- On a host without `/proc` (macOS), a process that removed the variable, or set it to a
  crew member or to a finished job.
- A state root of the job's own making that records a result for the job that runs.
- A job that runs `git push`, `tmux`, `ssh` or `rm` itself. A job runs as the
  operator's Unix user, with that user's SSH key and forge login. For a read-only job
  [some pushes are closed](#what-a-read-only-job-can-still-push).

Only a separate Unix user for jobs, with its own credentials, closes these.

## Who may queue a job

By default only the administrator and leads may start or queue a job, so a
worker's work waits for a lead. A deployment can name the roles instead:

```toml
[ephemeral.spawn_roles]
jobs = ["lead", "worker"]   # task, review and triage jobs
apply = ["lead"]            # apply jobs, named separately
```

Each list replaces the default for its own jobs; a key left out keeps leads. The
administrator is always admitted, because the pool launches its own picks as the
administrator. The roles are `lead`, `worker`, `keeper` and `administrator`. An
unknown name is a configuration error, and an agent whose role st cannot read is
refused.

- **No limit moves.** The governor, the pool size and the CPU and memory limits
  hold these jobs like any other.
- **What a setting-only role may pass.** A role that only this setting admits, not
  the administrator or a lead, may pass with `--ephemeral` only what describes the
  job: `--job`, `--item`, `--repo`, `--pr`, `--head`, `--checkout`, `--harness`,
  `--track`, `--summary` or `--summary-file`, `--no-pr`, `--read-only` or
  `--no-read-only`, `--quipu-node`, the apply scope (`--ref`, `--limit`, `--tags`),
  `--dry-run`, and a `--priority` equal to the item's. It may not pass:
  - any `--despite-*` override (`--despite-governor`, `--despite-host`,
    `--despite-credential`, `--despite-publication`, `--despite-blocker`,
    `--despite-red-base`, `--despite-live`, `--despite-landed`, `--despite-done`),
    nor one added later: the list is read from the parser, so a new override is
    refused to these roles until someone decides otherwise;
  - `--after-report`, `--reclaim`, `--max-context-k`, `--memory-max` or `--memory-swap-max`;
  - a `--priority` above the item's. A job whose item is P0 is queued at P0 for such
    a role as for anybody else: the priority of the item counts, whoever asks.

  The refusal names the flag and changes nothing: no job, no ticket.
- **The result goes to the agent that queued the job**, with a live wake unless paused. That
  includes review and triage results, which a lead does not receive when the PR
  lifecycle already acts on them.
- **Queueing is not managing.** `--stop`, `--retry`, `--reap` and `--pool` changes
  stay with the administrator and leads, and so does `--workflow-run`.
- **A job still cannot start a job**, whatever the setting says.
- The setting is read again when a queued ticket starts. A role removed in the
  meantime is refused then.

## Scoped apply jobs

`st agent spawn --ephemeral --job apply --item ID --repo OWNER/NAME --ref SHA --limit GROUP --tags TAGS`
requires the current Forgejo main commit, one inventory group and explicit
comma-separated tags. By default a fresh request must match a protected UID slot
including `head`, `limit` and `tags`. A deployment can instead allow
[attended apply jobs](#attended-apply-jobs). When the pool is full either kind
waits in the spawn queue and is admitted again in full when it starts; see
[An apply when the pool is full](#an-apply-when-the-pool-is-full).
Sites using registry profiles must publish an apply AgentType before use.

### Attended apply jobs

Without a separate Unix account per slot, every install waits for a person to run
the dispatcher by hand. `[ephemeral.apply] attended = true` lets an apply job run
under the ordinary job account while unattended mode is off. The default is
`false`, and the spawn is then refused as before.

```toml
[ephemeral.apply]
attended = true
dispatcher = "/opt/deploy/scripts/ansible-apply-dispatch.sh"
preflight_repo = "/srv/checkouts/site"        # the declared inventory checkout
verify = ["/opt/deploy/bin/probe"]            # read-only probe, run before and after
refuse_groups = ["database", "storage-*"]     # groups no apply job may take
refuse_tags = ["credentials", "firewall"]     # tags no apply job may take
# agent = "apply-jobs"                        # dispatcher identity; default: the job's name
# lock_dir = "/var/lib/deploy/locks"          # default: the dispatcher's own directory
# guard = ["/opt/deploy/bin/check-holds"]     # extra check before every step
# ignore_checks = ["Drift / gate (push)"]     # exact check names left out of the green test
```

This is not an isolation boundary. The job has the reach of the account it runs
under, and the dispatcher's holds, locks and gates remain the authority. The
job's permission rules allow two commands: run the one recorded request, and
report it. Both probes receive `--limit`, `--tags` and `--ref`.

The spawn is refused unless all of these hold:

- `--ref` is the current merged main commit, and its checks are complete and
  green. Manual workflow runs are left out, because each rehearsal and apply
  reports on that same commit. An unreadable answer is UNKNOWN and refuses.
- The request names one group and explicit tags, none of them on a refuse list.
  Entries ignore case and may use `*`. They match names, not membership: list a
  protected host's own name, and any other group that contains it, as well.
- No other apply job is live for that group, and the last attended apply on it
  is known to have succeeded (see below). Jobs for different groups can run at the
  same time, within the pool size. When the pool is full the apply is queued, and
  all of these are checked again when it starts; see
  [An apply when the pool is full](#an-apply-when-the-pool-is-full).
- `agent`, when set, is not a crew member. If the dispatcher needs a signing key
  for that identity, provision one for it. st never creates or borrows a key.

`st agent spawn --run-apply` then runs the before probe, the rehearsal, the apply
and the after probe. A step that fails, is held, prints nothing or cannot be read
ends the run, and st refuses to start it again. Before each step st checks that
the job is still live and rereads the configuration, so stopping the job,
switching the setting off or adding the group to a refuse list prevents the next
step. It does not recall a run the forge already accepted.

st adds the probes, the results and the stopped step to the item's result comment
itself. If the job died part way, the comment says UNKNOWN and names the step. A
`done` report is refused unless the run passed. `--retry` is refused too.

The refuse lists and the one-apply-per-group rule also apply to jobs in a
protected UID slot, whether or not `attended` is set. A protected job is checked
when it is admitted, at spawn or at the start of its queued ticket, and not again
before each step.

#### A group whose apply has no known outcome

A deadline, `--stop`, a usage limit or a timeout can end the job while the forge
run it started is still changing the target. st therefore writes a hold for the
group before the apply step starts, and removes it only when the dispatcher
reports success. If the apply is interrupted, times out, fails or prints nothing,
the hold stays, and st refuses every new apply job for that group. Archiving or
removing the job's record does not lift it, and an unreadable hold refuses too.

Check the forge run and the target. Then the administrator or a lead runs:

```console
st agent spawn --clear-apply eph-apply-1a2b3c --reason "run finished; target checked"
```

`--dry-run` shows what would be cleared. The command is refused while the job is
live or its apply process is still running. The hold is kept with the actor, the
reason and the time as `ephemeral/apply-holds/cleared-<job>.json`. Holds belong to
one controller root: another controller does not see them. Only attended runs
write a hold; an interrupted run in a protected slot leaves none.

### Check the protected apply slot

The refusal “apply requires a distinct protected job UID” means effective
unattended mode is off and attended apply jobs are not enabled. Check `[ephemeral].unattended` and, when omitted,
the administrator card. The next gate checks `unattended_uid_ready`, an
operator declaration that defaults to false. Both settings affect other
jobs on this controller. Use a dedicated controller configuration and keep
`require_verified_identity = true`.

1. Run the provisioning play in check mode against the controller only.
   Review one unused Linux account per slot (`_stjobs_123abc` for example),
   a private same-name group with GID equal to UID, a non-login shell
   (`/usr/sbin/nologin`) and a private home. Both controller and job UIDs
   must be at least 10000 and distinct. Reject collisions or reuse.
2. Check the protected actor binding, private workspace and settings,
   separate metadata store, and root-owned manifest and slot reservation.
   Bind the controller's effective UID, root, harness and exact request.
   Allow the controller only the fixed launcher operations. Give the job
   no sudo access or copy of controller credentials. Verify the neutral
   dispatcher can use the existing scoped authority as that UID.
3. After native isolation is independently verified, declare readiness
   and repeat the scoped spawn command above with `--dry-run`. Expect
   `ephemeral.unattended_uid_ready=true` and a matching slot. Change the
   limit to an unreserved group and expect refusal. Preview skips the
   privileged native check and cannot establish account or key access.
   Keep readiness false if those checks are incomplete.

### An apply when the pool is full

When the pool is full an apply waits in [the spawn queue](#the-spawn-queue) with
its exact commit, group and tags; it is not refused. Nothing is carried over from
the time it was queued: at the start the whole admission runs again, including the
read of merged main and the protected slot. An attended apply also has its checks
on that commit read again, and must still be complete and green. For either kind
the refuse lists are read from the configuration again, and the group must have no
live apply job and no unresolved hold: a ticket does not reserve its group, so an
apply with other tags can take the group and leave it held while the ticket waits.
If any of these fails, or cannot be read, the ticket is dropped and nothing is
applied. The requester gets that reason as a wake, and it is written on the item. A second request for the same
commit, group and tags is refused while the first is live or queued. An apply
whose prompt delivery could not be verified is never queued again: the prompt
may have reached the job, and a second launch could apply the change twice.

### Dispatcher policy

The operator freezes an additional `apply` object in the launch manifest.
Set `identity` to `scoped`, `forge_url` to the admission forge, `dispatcher` to
the absolute neutral execution source path ending in
`scripts/ansible-apply-dispatch.sh`, `lock_dir` to the manual lane's shared
lock directory and `preflight_repo` to the declared inventory checkout.
Supply absolute executable argument arrays for these commands.

- `guard` checks operator holds, deployment policy
  and scoped play eligibility. It receives the dispatcher's limit, tags, ref
  and identity flags. Refuse legacy or bootstrap plays and unknown evidence.
- Optional `stage` builds or stages the pinned artifact after admission.
- `verify` is the stated read-only probe. Print a short, non-secret measurement
  before and after. Exit nonzero for an unacceptable result.

The job runs `st agent spawn --run-apply` once. Linux apply jobs use a
per-launch Unix socket for consumption, turn tokens and reports. The listener
drops to the controller UID before binding and exits with the harness. Each
side verifies the other UID with kernel peer credentials. The controller
consumes the frozen request under the ledger lock before acknowledging its
digest. A missing acknowledgement stops the job. The reaper reads the retained
messages from the controller ledger. All commands must work as the job UID
with no new privileges, including the guard and both probes. No command may
require local privilege elevation.
The job uses its existing identity without a separate signing precondition.
It runs the guard before the baseline and immediately before each stage,
rehearsal and confirmation. It stages only if configured and uses the same
dispatcher for rehearsal and confirmation. The dispatcher retains CI, scope,
locking and rehearsal checks. A failed leg or hold stops the sequence. Report
the before and after measurements or the blocked step to the lead. Reconcile
uncertain effects before considering any new request.

## Terminal reconciliation (legacy, disabled by default)

Item ownership and job execution are separate records. A task such as `task-1`
keeps its permanent worker; `eph-task-abcdef` identifies an execution attempt.
At admission the controller captures the exact item owner and revision when
available. An unreadable or temporary owner leaves that capture unknown. It
does not assign a guessed owner.

With the consumer off, new results queue no reconciliation request. Scoped
terminal verifiers still receive the key and result under `terminal_reconciliation`.
These fields alone cannot trigger recovery. The separate item status writer
continues to settle the job's claim.

Only with the consumer on does the first result include an outbox in the same
atomic, fsynced job-ledger write. Report, timeout, launch failure and stop use
that shared result path. Duplicate endings keep the first result and request.
Teardown retains the ledger and does not depend on tracker availability.
No historical results are backfilled automatically.

The existing tend recovery path consumes at most 20 pending requests per pass,
oldest attempt first. Consumption is disabled unless the deployment explicitly
provisions `ephemeral/reconciliation-enabled` containing exactly `v1` and a
newline. Removing that file is rollback: results, prepared transactions and
readbacks remain retained. This source change does not provision the marker.

Recovery requires proven job termination and preserves another live local task.
It reads the exact native item and revision, refuses ambiguous owners and leaves
changed owners alone. Restoring an ended execution owner requires a captured
permanent owner and a native proof that no active lease exists. The Seeds adapter
currently cannot establish that cross-host lease proof, so repair remains
pending rather than interpreting a local ledger as global liveness.

A repair intent is persisted before submission. The adapter updates only the
assignee using native revision CAS and a transaction comment. The revision
binds the exact owner read; there is no unguarded fallback. Success requires an
exact next revision, the transaction witness and preserved governed metadata.
Lost replies and interrupted submissions are read back before any further
action. An unproven submitted write remains unknown and is never blindly resent.
Held source, checkpoints, blockers and Ask metadata are retained.

The PR event drain can retain fresh merge observations only when repository,
PR number, exact head, default base, merge commit and explicit item/job relation
agree. Duplicate observations are idempotent; late observations retain the
original terminal result. Jobs without requests store the proof in `terminal_merge`.
PR titles, URLs and webhook text are not acceptance.

Automatic close from a merge proof is **not implemented or enabled** in this stage.
(A job's own statement can close its item, see
[What a job does to its work item](#what-a-job-does-to-its-work-item).) An explicit
`agent_context.terminal_acceptance` contract can produce a source-close
recommendation only. Its version is `1`, scope is `source-only`, and it binds
the current item revision, item ID, repository, PR, head, base and merge commit.
It also requires `criteria_satisfied: true`, nonempty verification references,
successful CI proof, no blockers, no hold and no Ask or epic classification.
Missing contracts produce a legacy recommendation. Runtime acceptance and
epics remain open with permanent ownership.

Before enabling mutations, the native backend must expose authoritative lease
coverage and revision-guarded close with reason. The installed close command
does not expose a revision precondition; the controller must not emulate one
with a read followed by an unconditional close. CI verification must also be
connected to the exact merge proof. These are outstanding implementation gates.
Rollout acceptance then requires a natural installed terminal event, a natural
merge event, exact native readback and the same bounded before/after owner census.
No installed-event, rollout or historical-cleanup claim follows from unit tests.

## Configurable names

Set `[ephemeral] names = ["rex", "raptor", "trike"]` to allocate readable names
such as `eph-task-rex`. The default remains a random six-digit hex token. Names
are reserved for as long as their ledger records exist; exhaustion adds `-2`,
`-3`, and so on in list order. Retention, reap and hooks recognize both forms.
`plain_names = true` drops the prefix and the count: `raptor-3f9a1c` for every kind.
See [Agent names](configuration.md#agent-names) for validation and allocation details.

## Why polecats were retired, and what is different here

Gas Town had ephemeral workers ("polecats"). They were retired under the
CREW-ONLY rule, partly because a spawned worker could escape supervision. It
could outlive its job, spend without limit, merge on its own authority, or
disappear without anyone being told. Each rule below closes one of those gaps.

| Gap                         | Rule here |
|-----------------------------|-----------|
| No owner                    | The card's `reports_to` is the administrator, and only the administrator or a lead (or a human shell) may spawn, stop or retry. A deployment may let more roles queue new jobs: see [Who may queue a job](#who-may-queue-a-job). Scoped recruitment and the recruit controller keep the administrator-only boundary. An ephemeral agent cannot spawn another one. The check does not depend on `$SHANTY_AGENT`, which a pane can unset: a process whose working directory is inside a live job's workspace, or that descends from a job's tmux pane shell, *is* that job. |
| Unbounded life              | Jobs have a deadline (`lifetime_minutes`) capped by `max_lifetime_minutes` even when configured as `0`. Broker jobs always have a deadline capped by `SHANTY_JOB_BROKER_MAX_TTL`. The agent's Stop hook and every `st fleet tend` pass enforce it. Neither one is an agent poll. |
| Unbounded spend             | A turn budget (`max_turns`, `0` disables it) and a context budget (`max_context_k`) are checked at every Stop. Task jobs may request a [per-job context budget](#per-job-context-budget). These count completed Stop-hook boundaries, rather than individual tool calls within one response. A job that reports and tears down before its first Stop can therefore finish with zero recorded turns. An enabled deadline still applies during that response. The agent counts in the usage governor like any card and carries the `first` survival band, so a governor tier sheds it first. |
| Unbounded fan-out           | `max_agents` caps how many ephemeral agents can be live on a host at once. The fleet governor's lane cap and its tier exclusions apply too. Over cap, a fresh `--ephemeral` spawn is **queued as a visible ticket** (`--list`, `st crew`) and launched when a job ends; retries, recruitment and `max_agents = 0` are still refused. See [The spawn queue](#the-spawn-queue). |
| A slot spent on a foreign forge | Review and merge jobs read the PR through `gh`, so they work on GitHub only. Before anything is read, locked, cut or launched, spawn resolves the `--repo` forge from the origin of the checkout the job would be cut from. A non-GitHub host is **refused** in one line naming the forge (route the PR to a crew reviewer instead); no slot is spent and no worktree is left behind (aegis-maw). Task jobs are not checked, and an unresolvable origin admits as before. |
| Silent exit | Every ending records the full result in a closed child item and sends one keyed `ephemeral-result` event pointing to it. The recipient is the live crew spawner, then the live item assignee, then the administrator. A fallback from a named spawner records why. A PR-lifecycle job (`review`, `merge`, `triage`) is the exception: the lifecycle already acts on its result (an APPROVE arms the merge, a REQUEST-CHANGES dispatches the fix round), so its result is recorded on the item and in the ledger and sends no event and no wake, unless a live worker or keeper queued the job itself: then that agent gets it. Such a result reaches the lead only when it needs a decision: the review cap is reached, the job ended BLOCKED, the landing was refused, or the fix round was refused. A lifecycle job that FAILED goes to the administrator, unless a live worker or keeper queued it: that agent gets the failure, as it gets every other result of a job it queued. Any lifecycle result whose item record could not be written also goes to the administrator. Unpaused live crew recipients also get one signed wake containing only controller-owned text. A repeated ending reuses the evidence receipt; a write that was not sent, or whose outcome is uncertain, is settled later by [late delivery](#a-result-that-met-an-unreachable-board). Reporting failures never prevent teardown. Before blocking or draining, a lead’s stop hook retires queued routine results only when the matching job ledger confirms posted evidence. Uncertain records and administrator fallbacks remain deliverable. The stop feed renders finished jobs as results, rather than crew to re-dispatch. Per-turn ephemeral stops send no crew stop event. |
| Unfed panes                 | The job prompt is the agent's verified first turn. On macOS, hook verification is always "cannot tell" because there is no `/proc`, so an ephemeral job is delivered anyway; the deadline does not depend on hooks. Delivered means the job's turn STARTED, not that its text landed: on Claude Code st checks the composer is empty, types the job with no Enter, waits to see it in the box (a long job shows as `[Pasted text #1 +N lines]`, whole, cut by the row wrap, or as the label's tail opening a row; a head left with no tail, such as `[Pasted text #5 +11`, counts only once the box has stood still through the whole stall wait; any other text beside it still refuses), presses Enter as its own keystroke and waits to see the turn start (busy marker, spinner, context-left drop or the job echoed). It presses Enter again, up to three times, only while the box holds just the job, and never on text it did not type. A pane whose job did not start is ended at once as `launch failed`, with the reason. |
| Respawned zombies           | `st fleet tend` never respawns an ephemeral card. When the pane is dead or past its deadline, tend reaps it instead. The reap runs first in every tend pass, before any early return for a hold or a registry error. A job is `launching` until its job is delivered; tend leaves a launching job with no pane alone for `LAUNCH_GRACE_S` (10 min), so a pass mid-spawn cannot orphan the pane. |
| One slow teardown           | One process at a time tears a job down. A reap pass (`st fleet tend`, `st agent spawn --reap`) and the recovery of a dead launch never wait for that process. They leave the job as it was, still counted against the cap, print `another teardown of <job> is running; left to a later pass` and go on with the other jobs. The lock ends with its owner, also after a crash, so a later pass finishes what is left. A `--stop`, a detached teardown and a slot release still wait, because they report on the finished job. |
| One unusable teardown lock  | When the lock path of one job is a link, a directory, another special file or not writable, its teardown is refused. The path is never followed, changed or removed. The reap pass prints the job as `termination unproven; lane retained (UNKNOWN, ...)` with the reason and the full path, goes on with the other jobs and ends with "cannot tell". The job keeps its slot, and each later pass tries again. An administrator looks at the path and clears it; the next pass then finishes the teardown. |
| Mistaken for crew capacity  | Rule Zero / `free_feedable_workers` skip ephemeral cards, so a coordinator is never told to dispatch board work to one. |
| Merging around the lane     | A merge job holds its repo's serialized merge lane for its whole life: one merge job per repo at a time, with `merge_spacing_minutes` between them. It merges only through `st agent spawn --merge --head SHA`. That command checks in code, against fresh forge reads, that the caller is a live merge job (review, triage and task jobs are refused) and that the PR is its own. It also checks that the head equals the verified SHA and the head the item pins, the PR is not a draft, the author is crew or an admitted release bot (never a real outside contribution), there is a non-author approval on that head (a GitHub APPROVE, or a signed Quipu verdict record from an agent other than the author agent; see [Signed verdicts](#signed-verdicts-one-github-account)) unless the exact head qualifies for the documentation-only exemption or Quipu's stored query `repo_review_mode` says that repo's review mode is `none` (a missing fact, an unknown value or an unreadable query is `non-author`: fail closed; a policy change is a graph write, never a deploy), and no outstanding change request, and every check run is green. Only then does it call `gh pr merge --match-head-commit`. The agent's own gh credentials remain the residual gap. |

## Running a bound haul

### Queue and verify a haul as a sprint lead

Use an attended, writable task with `task_publish_first` enabled. Check for
existing tickets, jobs and ready hauls before creating one. Choose related
tasks that can share one pull request. Keep each haul within one repository
and one harness budget. Replace the example member IDs in execution order.

```sh
st agent spawn --pool status
st agent spawn --list --json
sd ready --hauls --json
sd haul create "Parser and regression tests" example-one example-two --for-harness codex --json
```

Creation groups the work in Seeds. It does not submit a job to st. Use the
returned haul ID in place of `example-group` below. If a suitable haul already
exists, skip creation. Check that the grouped ready list shows the haul at
its first member's rank and that the plan shows the expected ordered members,
repository and harness. Use at least two distinct members and stay within
the plan's `ceiling`. Check their estimates against the window after the
plan fraction, reserve and session limit described below.

```sh
sd haul show example-group --json
sd ready --hauls --json
st agent spawn --ephemeral --job task --item example-group --repo owner/repo --harness codex --dry-run
```

If the preview matches and admission is allowed, submit **once** using the
haul ID. Then check for one queued ticket or running job on that ID, verify
the harness and compare the drain preview with the pool status.

```sh
st agent spawn --ephemeral --job task --item example-group --repo owner/repo --harness codex
st agent spawn --list --json
st agent spawn --pool status
st agent spawn --drain --dry-run
sd haul show example-group --json
```

**If the preview and ticket disagree**, keep the three checks separate.

1. **Seeds readiness.** Suppose Seeds lists `example-group` at P1, the rank
   of `example-one`. The dry run previews `example-one` then `example-two`
   with `max_context_k=258`. Neither check submits work.
2. **Queue receipt.** Suppose `QUEUED q-123456789abc` shows P2 and no context
   limit. The receipt confirms submission and normally omits the limit.
   Find that `id` in `st agent spawn --list --json`. Check `state` (`queued`),
   `item` (`example-group`), `repo`, `harness`, ordered `bound_members`,
   `priority` and `max_context_k` against the plan. An unread item stands
   at P2 by default (`priority` is null with `item_unread` true). An explicit
   `priority` of 2 alone doesn't explain the mismatch. The list supplies
   the pool default when the ticket lacks a limit, so even a matching
   number alone cannot prove the binding.
3. **Verified startup.** Match a `live` job for the same haul, members,
   repository, harness and budget to `sd haul show example-group --json`.
   Seeds must show `state` as `running` and `job` equal to the live job's
   `name`. A drain preview or a claimed ticket alone cannot confirm startup.

If the binding remains unproved, save the receipt, preview and both listings
for the launcher owner. Escalate the mismatch and exclude the haul from the
eligible successor count. Do not split the members, retry submission or
override priority or context to force a match.

A waiting ticket can be absent from the immediate drain plan. Check limits,
holds and governor decisions before taking further action. Never queue
the members separately. For unfinished work, let the job checkpoint
with `st haul handoff` as described below. Verify release and readiness
before selecting those members again.

For a manual task on a tracker that supports hauls, if the full comment read
fails, spawn checks the exact item before deciding whether to bind a haul.
If that read also fails, spawn refuses the submission. A manual haul ticket
stores `haul_revisions` in order, starting with the haul itself and then each
member in `bound_members`. Drain rejects changed or missing revisions,
including older manual haul tickets without this evidence.

If the drain cannot read the queued haul’s item snapshot, it keeps the ticket
and member reservations under the original queue expiry. After the hold, a
later drain reads the haul again. A confirmed change of type, membership or
member order still drops the ticket.

Manual submission does not require `ready_hauls`. Automated Chaski intake
requires `[ephemeral.pool] ready_hauls = true` and a grouped event with
ordered member revisions. The drain rechecks grouped readiness. An ordinary
single-item event cannot recruit the group.

### Read the refill request

If you receive the [planner request](configuration.md),
check existing tickets and active jobs before ranking ready work. Create
and submit independent ready Seeds hauls to cover general openings and
leave three eligible successors. Keep reserved slots for genuine P0 work
and respect holds. The administrator receives a separate capacity alert
when opted in, so coordinate before submitting the same work twice.

The buffer target is three locally eligible **successors** after immediate
starts. Each waiting haul counts once, regardless of member count. A planned
start consumes one slot and leaves the buffer. The following cases use one
two-member P1 haul, three slots, one P0 reservation and no tighter limits.

| Running before the plan | Planned starts | General open | P0-only open | Successors | Short by |
| --- | ---: | ---: | ---: | ---: | ---: |
| None | 1 | 1 | 1 | 0 | 3 |
| Two P1 | 0 | 0 | 1 | 1 | 2 |
| Two P1 and one P0 | 0 | 0 | 0 | 1 | 2 |

A low buffer calls for preparing more eligible work even when the pool is
full. Open general room can take eligible ordinary work now, subject to
harness, task and admission limits. Only genuine P0 work can use the
reserved opening. Leave it free while the P1 haul waits.

### Admission and execution

The controller needs an `sd` with `haul show`,
`haul start` and `haul finish`. It uses the first member for queue priority
and governor admission. A single slot, session, worktree and pull request
cover the group. A queued or running job holds all its members. A closed
member, an outside blocker, a conflicting job or a mismatched repository
or harness prevents launch.

A busy admission lock or a capacity wait keeps the members together in
the queue without starting or finishing the haul. Once admitted, the
controller calls `sd haul start` immediately before opening the pane.
A refusal or missing acknowledgement prevents launch. If the reply is
lost, cleanup attempts `sd haul finish` with the same job name, just as
it does after a failed or unverified launch. A successful finish hands
the haul off with reason `failing`. An unconfirmed finish leaves a
blocked result with status `UNKNOWN`. Neither case queues a second job.

The plan selects Claude or Codex and supplies the per-job context budget.
Plans within the pool default can run without an override entry up to 300k
on Claude. Larger windows require a configured ceiling. The Claude
auto-compact checks below also apply to a planned window.

Each member carries its own newest lead and other comments, selected and
bounded as for a single task. A `NOTICE` names each member whose lead comments
were omitted, cut or could not be read. A member that an earlier haul left
unfinished also carries its newest haul checkpoint, described below. If the
member descriptions, acceptance criteria, comments and checkpoints exceed
the inline allowance, the prompt keeps the notices and points to the text in
the job's private temporary directory.

Inside the job, begin each member when you reach it. Work on it, commit,
test and record the result before moving on. Run each `st agent spawn --report`
and `st haul handoff` command alone in its own call. Codex cannot grant ledger
access through a wrapper, pipe, `;` or `&&`. If st says the ledger is read-only
and nothing was saved, run the same command again by itself.

If you still cannot begin the first member, use `st haul handoff --reason blocked`
with one `--note ID "nothing started" "what is left"` per member. This records
one blocked result and leaves every member open. No push is required before
the first member begins.

```sh
st agent spawn --report --member example-one --begin-member
st agent spawn --report --member example-one --verdict done --summary 'missing test -> regression covered'
```

A completed member needs a new commit. A `blocked` or `failed` member
skips its dependents. After recording evidence the controller reports the
counts, measured tokens against the window, plan budget, next estimate fit
and ranking. Follow its instruction. The haul yields between members only
when releasing its slot lets higher-ranked work start:

- Queued tickets decide first, by the drain's own routing: the current pool
  size, the harness and job limits, and slots that a running launch has
  claimed. The haul yields when a ticket with a strictly higher priority than
  the next member starts only without this haul. A ticket of equal or lower
  priority never ends a haul.
- When no ticket decides, a higher-ranked READY item without a ticket can.
  For such an item, queued tickets count as reserved slots.

If the higher-ranked work can start now, the report says `free slot`. While the
pool is paused or draining, or a host limit (load, memory, disk) stops launches,
the report says `held` with the reason. Unreadable counts, items or ranking
print `UNKNOWN`. In each of these cases continue if context allows.

A `yield` ends the job with the result `yielded`, which only the controller
can record. It is neither a failure nor a block. It starts no recruitment
backoff, and the remaining members can be dispatched at once.

Although unfinished work otherwise stays on a branch, a yield and every
`st haul handoff` that has finished members open one pull request from the job
branch. Without a finished member nothing is opened. The title comes from
`--publish --pr-title` or from the most significant conventional commit. The
body comes from `--pr-body-file` or from the summaries of the finished members,
and lists the finished and the unfinished members by title. The pull request
opens at the handoff because no later job can be relied on to open it. Two
remaining members would each carry the same commits, and a member that depends
on finished work waits until it lands. It is ready for review, with two
exceptions: after `--reason failing`, and when the member that was open at the
handoff already has commits. Unfinished commits can then be on the branch, so
the pull request opens as a draft and a person decides when it is ready.

A job already bound to a pull request opens no second one and keeps that PR's
head unchanged. On a yield it checkpoints on its own branch.

Each member without a result gets one comment that starts with
`Haul checkpoint:`. It has the branch, the full commit, the finished members,
the pull request and the note for that member. If that comment cannot be
written, the result says `checkpoint UNKNOWN` for the member. A yielded job
still ends as `yielded`.

The result is `blocked` when finished work did not reach review. If a yield
cannot verify the push, affected members are recorded as blocked and the result
names the local commits and worktree. If only the pull request failed, for
example because no commit has a conventional title, the branch stays pushed.
The result and a comment on each finished member name the branch and commit.

The next job for a member, alone or in a new haul, gets the newest of these
checkpoints under its own heading. Up to 4000 UTF-8 bytes are shown, and the
prompt says when the text was cut. It is data. Lead comments and the
description win. The prompt also names the pull request with the finished work,
reads its state from the forge at launch (`UNKNOWN` if unreadable) and tells the
job to start from main without repeating or changing that work.

Only a comment that st posted counts. Its author must be the haul's job, and
its text must match the copy in that job's ledger record. Any other comment
with the same first words, a checkpoint from another host's ledger and one
posted before st kept this copy appear only in the usual short form. The check
reuses the comments that the launch already read. If the item read had no
complete comment list, only the newest three comments are considered.

The work allowance is the plan fraction less the reserve, capped by the
session guard's hard threshold. For example, a 1M window with an 85% plan,
5% reserve and 75% hard threshold allows 750k tokens. The soft hint asks
for checkpoint preparation. At the hard threshold or when the next estimate
no longer fits, stop taking members and checkpoint.

Commit and test your changes, publish the current head through the job's
usual publication command, then run the following inside the job. Repeat
`--note` once for each member without a successful result, including skipped
members. Each note names the member, work done and work left, and goes to the
next job for that member.

```sh
st haul handoff --reason context --note example-two "Added regression" "Fix parser and rerun tests"
```

Use `context` for insufficient space, `oversize` for a member much larger
than planned, `failing` for repeated acceptance failures and `blocked` when
all remaining work is blocked. If another member can run, record the
individual blocker and continue. A successful handoff ends the job once.
It grants no additional budget and starts no successor.

When the work is complete, publish the combined change and use the usual final
`--report` without `--member` to end the job. The pull request lists completed
titles. Private landing records carry their IDs. Each completed member gets
the verified PR link and stays open pending landing.

Cleanup sends outcomes, available context measurements, elapsed seconds
and verified PR URLs to Seeds. Missing measurements stay absent. An
interrupted run ends as `handed-off` with reason `failing` and releases
unstarted members without changing their status.

To measure sizing for the retained job history, read `st agent spawn --list --json`.
Group rows with `bound_haul.finished == true` by `harness`. Divide the number
whose `bound_haul.reason` is `context` or `oversize` by the number of finished
hauls in that group. This excludes queued jobs and unconfirmed finishes.

## Per-job context budget

The pool default is 300 thousand tokens. To allow a task to request up to
800 thousand tokens on Claude, set `max_context_k_override = {claude = 800}`
in `[ephemeral]`. For example, preview a task with the full allowance.

```sh
st agent spawn --ephemeral --job task --item example-1 --repo owner/repo \
  --harness claude --max-context-k 800 --dry-run
```

The value must be a positive integer within the selected harness's ceiling.
Omit the flag to use the pool default. A missing table or harness entry disables
overrides. The preview and `--list --json` show `max_context_k`. Job records also
show `pool_max_context_k` and `max_context_k_overridden`. Drain and retry check
the original request against the current ceiling for the launch harness.
If it no longer qualifies, launch is refused.

For Claude, declare the actual model capacity in tokens, for example
`context_window = 1000000` in `[session_budget.context_by_harness.claude]`
for a 1M deployment. A worker role declaration takes precedence. An explicit
budget adds 100k for the [Claude auto-compact window](https://code.claude.com/docs/en/model-config#set-the-auto-compact-window).
The example passes `--autocompact 900k` for that launch and records
`autocompact_k=900` in previews and JSON listings. Compaction has occurred
about 33k below a 400k window, leaving roughly 67k of additional headroom
for the supervisor to observe a Stop. A single long turn can still cross both
thresholds before Stop.

Launch refuses an unknown capacity, a window above capacity or 1M, an installed
Claude whose help lacks the flag, or a conflicting
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` environment variable. Protected jobs must
already pin the matching flag and value in their launch manifest.
Without a budget override Claude keeps its usual settings. Codex keeps its own
`model_auto_compact_token_limit`, which can compact earlier.

Roll back by removing the override table.
New jobs without the flag use the pool default, pending overrides are refused,
and running jobs keep their recorded budgets.

## Signed controller launch bridge

`recruit_launch.launch` is an internal controller library, without a CLI flag,
listener or runtime wiring. `recruit_channel.launch_connected` consumes one fresh
signed envelope from a trusted controller-owned connected Unix stream, checks
the protected sender UID and invokes that same native spawn bridge. It shares
the preparation channel's size/deadline bounds; it never accepts a prepared
receipt as an execution request. Late/lost replies preserve the attempt and
possible live job, so callers reconcile rather than resend. Neither entry
installs a socket endpoint or starts a listener.
`ephemeral.recruitment_launch_ready` defaults to
false and is separate from the protected UID gate. Enabling it belongs to the
deployment's runtime activation decision; this source does not enable it.
The ordinary scoped-recruiter CLI still refuses live launch and never borrows
the controller's privilege path.

The library accepts a fresh signed review-launch envelope and controller-owned
context, not a prepared receipt. It verifies independent controller authority,
consumes the protected persistent nonce and candidate claim, then enters the
existing spawn transaction. That transaction retains its planner, cap,
governor, job tools, worktree trust, ledger-before-card-before-launch and startup
delivery checks. It preserves the exact signed PR head for a review.

Protected key binding, custody, forge/check/verdict admission, expiry, quiet-time
and maintenance holds, governor and selected capability are checked again
before the ledger and at the existing launch seam. A final refusal uses the
existing end path. The receiver requires a matching live native ledger before
recording `launched`; a return code alone is insufficient. `refused` and
`unknown` attempts remain terminal. A crash or lost launch response retains the
nonce and candidate key; recovery never assumes that no job started.

This does not install keys or UIDs, select an endpoint, start a listener,
enable recruitment or accept merge verbs. Connected preparation remains
non-executable. Source tests use synthetic enrollment, forge and launcher
fixtures with real signatures, SQLite state, planner, ledger and cards; they
do not prove a deployed event-to-review launch.

## Spawn attribution

Each launch or retry gets a fresh opaque attempt ID before admission.
The controller appends start and end records to the owner-only
`<root>/ephemeral/spawn-attempts.jsonl` (two 1 MiB segments including
the rotated `.1`). Records are best effort. A busy log or interrupted launch
can leave a gap, so a missing end means the disposition is unknown.
Dry runs use a temporary ID and write no attempt records.

The end distinguishes launched, queued, requeued, yielded, refused, unknown
and error. A drain records a returned claim as requeued only when the queue
confirms the return, including a name collision or transient hold. A removed
or replaced claim yields refused or unknown according to the launch result.

`item_reads` counts attempted exact item lookups, combined item
and comment reads, and separate grant detail reads. Reusing a snapshot adds
nothing. `sd_shows` counts SDK show calls separately. Neither count measures
HTTP requests, which remain `null`. Only the sd child environment receives
`SEEDS_SPAWN_ATTEMPT_ID` for correlation. The ID is never a metric label.

Every job prompt begins with a standalone `st agent stats --begin-task <item>`
before work tools, including item/PR reads. This also applies to the slim task
prompt. Attended allowlists admit that local declaration for the exact job item;
protected profiles retain their existing permissions and report blocked if it is
unavailable. The actual successful pre/post hook pair establishes the session
context. A prompt, spawn plate or printed marker alone does not prove pairing.
Missing, failed, foreign and future contexts stay UNKNOWN, and earlier records
are never relabelled. Hooks remain observation-only; natural installed evidence
is still required to establish coverage, including the declaration control itself.

After writing the job ledger, spawn publishes `crew/<job>/plate.json` before
launching the harness. It carries the job's item, `source: "spawn"`, the revision
and transaction available from the existing item read, and the job's session
when known. Unavailable revision/transaction values remain `null`; a later
watermark is never substituted for the transaction of that read. The
controller's harness session is never stamped onto the job's plate.

Both launch and dry run check for a live or queued task before reading the
item and repeat the check under the admission lock. Spawn builds the graph
and lead briefing only after admission, PR checks and, for tasks, a pane collision check.
Recent landed or blocked reports can still require current comments to
decide whether the job may proceed.

On a Seeds board that item read is the launch's only one: a single
`sd show --all-comments`. Its complete comment list serves implicit PR
adoption, the newest, lead and other comments in the prompt, and the grant's seed,
projected exactly as their separate reads returned them. A folded, capped or
malformed comment list is never taken as the whole family; those readers then
make their own read: one bounded query each for the newest, lead and other
comments.

For task jobs, the three lead comments reserve space for the dispatching
lead's newest comment beginning with `Context` and the administrator's newest
comment. Other recent comments from those authors fill any remaining slots.
The queue uses the original requester after rechecking their role. An item
assignment or a name in the comment text cannot establish authorship. Each
comment carries up to 2400 UTF-8 bytes of text and grants no authority.

A separate `OTHER COMMENTS` block holds the three newest comments by all other
authors, up to 1200 UTF-8 bytes each, with author and time. It is information
only: it replaces neither the item text nor a ruling, and text by those authors
never enters the lead block. One line before both blocks gives the count in
words: `0 comments on this item`, `3 of 7 comments shown`, or `comments could not
be read, ask the launcher`.

The prompt also carries the item's acceptance criteria, from its acceptance
field and from any section of the description labelled `Acceptance criteria` or
`ACCEPT`. They are complete up to 4000 bytes, and a longer text says that it was
cut. A pull request linked only in the acceptance field is never adopted.

A later `st anchor` resolves a live job's ledger item with one exact tracker
read, rather than looking for work owned by the ephemeral name. The permanent
worker keeps ownership. Ended/expired jobs and missing/closed items clear the
plate; unreadable or foreign bindings return UNKNOWN without publishing an
empty plate. A root without the controller ledger also remains UNKNOWN: it
does not erase or renew the protected spawn observation.

An isolated job uses its own metadata root. The existing protected launch
boundary projects only the manifest-matching spawn observation into that root
before dropping UID. The new observation is root-owned and readable by the job's dedicated group;
other job UIDs cannot read it. Existing metadata permissions are not repaired; controller paths, credentials and environment
are not copied. Missing, malformed or foreign observation data abstains, and a
publication failure does not change launch admission. Dry runs publish nothing.
This is observability data, not a new authorization or freshness proof.

### Who authors a job's result

Only one accepted `--report` counts. If st says nothing was saved, correct
the report and run the same command again. Never repeat an accepted report
or one whose delivery is uncertain. When a live Claude or Codex job stops
without a result, its Stop hook prompts it once to report if the hook can
read the job record and confirm no background tasks are running. The reminder
uses the local job ledger and does not change the job’s time or turn limits.
Protected jobs submit through the mailbox and get no reminder.

For this reminder alone, a Codex job without a control daemon checks the
recorded session process and follows the Stop hook’s ancestry to the Codex
runtime. The hook branch includes its wrappers. The Linux sandbox always counts
as work. An enabled stdio server must match the
configured executable and arguments, including the interpreter and optional
argument from a script’s shebang when present. Extra matches are ambiguous.
An `env` shebang may use `-S` to split interpreter arguments. Other `env` options or variable assignments leave the launch unknown.
Other helpers must resolve inside the running standalone Codex
release (`releases/<version>/bin/codex`), excluding the runtime itself and
the sandbox. Remaining children in their own session count as work.
An unknown child skips the reminder and logs only its filename.
An unreadable or ambiguous tree also skips the reminder with one diagnostic.
A daemon identity file keeps the usual server check even if the file is malformed.

Every job ending runs through one path, whichever process runs it: the job's own
`--report`, a `--stop` or `--retry` by its lead, the tend reaper, a budget end,
or a refused launch. That path writes the closed evidence child and the one
parent summary with the job's name as the tracker actor. It does this even when
the st controller writes them for a job that never ran. The signing profile is
unchanged, so the store still records the process principal as the audit trail
of who actually wrote. On a refused or failed launch, the summary also says that
the job never ran and that the st controller recorded the result.

There is one fallback. Only the Seeds (`sd`) tracker accepts a declared actor.
On another tracker backend st names no actor on these writes, so the backend's
own default applies, usually the process user. Controller receipts that are not
a job's result keep the process actor: queue-ticket comments, TTL notices and
workspace-reap notes.

### What a job does to its work item

A task job moves its own item, so the board shows the work as it is.

| When | The item |
|---|---|
| The job goes live | `in_progress`, assignee is the job. An item in review keeps its status and only gets the assignee |
| It reports `--item-outcome completes` and published nothing | closed, with the evidence in the closing comment |
| It reports `completes` or `waits-for-merge`, and all it published is a pushed branch without a pull request | the status it had before the job, normally `open`. The first line of the comment is `Not merged: branch BRANCH, head FULL_SHA, needs a pull request.` |
| It reports `--item-outcome waits-for-merge` | `in_review`, with the pull request as external reference. The merge consumer closes it when the pull request lands |
| It reports `--item-outcome part --missing TEXT` | the status it had before the job, normally `open`. The first line of the comment is `Not finished: TEXT` |
| It makes no statement, reports `blocked` or `failed`, is stopped, or expires | the status it had before the job. The first line of the comment says so |

Every ending releases the claim and gives the item back to the owner it had
before the job. A stale claim of an earlier job is not given back: that item
returns to `open` without an owner.

**A job changes the item only while the item carries the job's own claim.** st
reads the assignee from the item at the end, before it looks at the statement. If
a person or another job has the item, or the claim never landed, the job writes
its result as a comment. Status, owner and external reference stay as they are,
so a later merge does not close the item for this job either. An item that is
already `in_progress` under a person is not claimed at all. If the item cannot be
read, nothing changes, and `--list` shows it as `UNKNOWN` until a retry can read it.

An item that was in review before the job is still in review after unfinished work,
and the merge of its earlier pull request can still close it. Move it by hand if
that merge no longer completes it, or set `part_label`.

**A label keeps unfinished work open.** What closes an item on a merge reads its
labels, not its comments. First configure the merge consumer to keep items with a
dedicated label such as `work-left` open, then set `[ephemeral] part_label` to that
label. Do not set or remove this label by hand — use your own label to keep an
item open. With the default empty value or an unreadable configuration, st
settles the item without changing labels.

- `--item-outcome part` adds the label, in the same write as the status and the
  comment. An ending without the word `part` adds none: no statement, `blocked`
  without a statement, or a job that died.
- A later job removes the label only when st accepts its `completes` or
  `waits-for-merge` statement. The label stays if the job only pushed a branch
  without a pull request, the item has an open child, or a separate hold applies.
- A refused write leaves label, status and comment as they were. It stays in
  `--list` and is retried, like every write below.
- After a change of `part_label`, st no longer takes off the label with the old name.

st checks the statement against its own ledger. `completes` with a known pull
request becomes `waits-for-merge`, unless the verdict is `merged`.
`waits-for-merge` without a recorded pull request is unfinished work. If the last
push failed, or what the job published could not be verified, the item stays open
and the comment gives the reason. `part` without `--missing` is refused before
anything is written, so the job can report again.

**A pushed branch is not merged work.** st decides by what the job published, not
by `--no-pr` and not by the statement, so such an item stays open. Whoever opens
the pull request puts its address on the item with
`sd update ITEM --status in_review --external-ref URL`. The merge consumer can close
the item when that pull request lands if no label or other hold prevents closure.
st does not look for the head in the default branch, because a squash merge never contains it.
Until then a second task job on the item is refused: see
[Already-landed items](#already-landed-items).

st never closes an epic, an item with open children, an item on hold or blocked,
or an open request for a decision or a signature. It does not put them in review
either, because the merge would then close them. They return to the status they
had, and the comment names the reason. An item that is `blocked` or `deferred`
keeps that status: a job neither claims it nor reopens it. While a second task job
is live on the same item, the first one closes nothing and hands its claim to the
second, which settles the item when it ends.

st sees other jobs only in the ledger of its own host. It cannot see that a job on
a second host works on the same item, and can take that job's claim for a stale
one. What protects the item there is the revision guard: every write names the
revision it was decided on, so of two concurrent writes the later one is refused
and reads the item again. The job that lost its claim then only writes a comment.

These jobs never change the item: review, triage, merge and apply jobs, read-only
jobs, alert investigations, dream cycles, and bound hauls, which have their own
start and finish.

Each change is one revision-guarded write that carries its comment. The request
is stored in the job ledger in the same commit as the launch or the result, and
st tries it once at that moment. If the tracker does not answer, the job still
ends, `st agent spawn --list` shows the item, the error and the number of
attempts, and the reap that `st fleet tend` runs tries again. A retry reads the
item first, so a write that landed without an answer is not sent twice. Only the
Seeds and files trackers support this. On another tracker the job releases its
assignee and leaves the status alone.

A protected job sends its statement through the job mailbox. Install the mailbox
helper of this version before such a job uses `--item-outcome`; an older helper
refuses the extra field, and the job can then report without it.

### A result that met an unreachable board

A job reports once. Its result is in the job ledger before the first board call.
The evidence receipt `report_evidence` in that ledger says what the board has:

| State | Meaning |
|---|---|
| `posted` | the evidence item and the comment that links it are proven |
| `not-written` | a read before the create failed, or the board refused the create: nothing was sent |
| `created` | the evidence item is proven; its link was not sent |
| `creating`, `posting`, `unknown` | a write was sent, or may have been, and was not answered |

The reap that `st fleet tend` runs settles every state except `posted`, at most ten
jobs and about 60 seconds in one pass, the longest waiting first. After 60 seconds no
further write starts, also not inside one job; a step that is running ends. The next
pass goes on with that job. Only the first job of a pass may still make one write
after its read, so that a very slow board gets its results too. The reap reads the
item first. It takes over a closed child item titled `Ephemeral run result: <job>`,
and creates one only when a complete read shows none. It adds the comment only when
no comment names that child. An unanswered write can still land, so its absence counts
only five minutes after the write itself ended without an answer. When the process died
in the write, only the earlier time of its claim is known, and the wait is seven minutes.

The receipt holds the time of each write as wall clock, boot id and uptime. The wait
counts the smaller elapsed time, and after a restart of the host at most the new
uptime. So a wall clock that steps forward never ends the wait early. One that was set
back behind the write measures nothing, and the uptime alone counts. A receipt of an
older version lacks the uptime: its whole wait starts at the first look.

`st agent spawn --reap` ends with 2 ("cannot tell") when a pass could not prove a result
on its item, for example because the board did not answer. A planned delay is printed but
does not change the exit code: an unanswered write that can still land, or a pass that
used up its time. `st fleet tend` prints the same lines and does not use this exit code.

When the item shows something that st cannot judge, or after seven days, the reap leaves
the job to a person. Like the report itself, it also writes to an item that is closed
by then. Alert jobs are excluded: their evidence is never written a second time.

Until then the comment that settles the item says `Result text: only in the job
ledger of <job>.`, and the notice to the recipient names the ledger too.

Only a job that ends under a version with this feature is delivered by itself. For
older jobs there are two commands:

```console
st agent spawn --undelivered-results [--json]
st agent spawn --deliver-result eph-task-1a2b3c [--dry-run]
```

The first only reads. It lists every ended job whose receipt is not `posted`,
archived jobs too, with its item, whether that item is open or closed, the verdict
and one answer: `child` (the evidence item is there), `comment` (a comment has the
text, or its start), `missing` (a complete read shows neither) or `UNKNOWN`. A failed or
incomplete read is always `UNKNOWN`. Exit 2 means that at least one answer is `UNKNOWN`.

The second is for the administrator or a lead and takes one job. It reads again and
makes only the writes that are missing. It writes nothing to a closed item, nothing when a
comment already has the text, and nothing when the answer is `UNKNOWN`; it says why.
The first call for an older job with an unanswered write only starts the wait, unless
the evidence item is there. It says after how many seconds to repeat the command.
Repeating it changes nothing. There is no option for all jobs, because a result that
somebody posted in other words cannot be recognized.

A queued task whose item or comments cannot be read at its launch stays in the
queue. Only the item may say that its pull request opens with hold, or which pull
request the job must work on.

## Lifecycle

### Review report to enqueue Action (default OFF)

The protected mailbox reaper hands a verified APPROVE to
`review_enqueue.report` before reporting and teardown. The handoff is disabled
unless `[ephemeral] review_enqueue_enabled = true`; missing or malformed config
never enables it. Enabling this handoff also retires new `merge` job admission
and the legacy `st agent spawn --merge` command, including for a merge job
launched before adoption. Both refuse before any forge read or merge attempt;
existing job reporting and teardown remain available. A malformed configuration
refuses the legacy command rather than falling back to defaults. With the flag
OFF, the existing merge lane remains available until the native adapter and
runtime acceptance qualify the replacement. No flag is changed by this source
update.

The controller also configures `review_enqueue_command` as an absolute adapter
argv. There is no default executable and no shell expansion. The review cannot
choose this command, its arguments, authority, state directory or receipt path.
This slice supports the protected GitHub review rail only. Activation requires
an installed native adapter that rechecks exact head, CI, signed review,
revocation, and the shared service order/hold gates before enqueue. A test
adapter is not native admission or runtime acceptance.

`EnqueueAction` sends one JSON stdin object with schema
`review-enqueue-action/v1`, intent ID, consumed attempt token and retained
candidate. The adapter must return exactly schema, intent, attempt, state
(`queued`, `refused` or `unknown`) and a bounded nonempty native receipt reference.
A wrong identity, timeout, nonzero exit or malformed reply preserves UNKNOWN;
no duplicate report retries it. The Action never issues a merge verb.
An Action failure is reported separately and does not prevent job teardown.

The controller must provision `<root>/ephemeral/review-enqueue` as its own
private directory, outside the job UID's writable ancestry. Only a controller
may supply the configured root and forge authority, protected job specification
and UID-validated report. The store independently verifies the enrolled,
signed exact-head APPROVE through `job_review.confirmed` before retaining an
intent. An intent pins authority, repository, PR node/number, head, reviewer,
signer, graph and review record. Repeated delivery returns that same intent;
job teardown does not remove it.

An intent starts `pending`. `begin` durably consumes one attempt before a
future native adapter may mutate the remote; `finish` records `queued`,
`refused` or `unknown` with its matching attempt token and receipt reference.
A crash in `attempting`, an unknown result or a terminal refusal cannot reset
to pending. Reconciliation is a separate operation; there is no automatic
retry, cleanup or repair. Prepared files left by a crash block new custody
until operator reconciliation. Capacity failure preserves existing evidence.

Custody proves past review verification, not permission to merge. Native
receipt compatibility, fresh revocation/head/CI checks, the shared
versioned per-service order/hold gate across every admission producer, and a
real approve-to-merge acceptance are still prerequisites for enabling this
handoff or retiring merge recruitment. No deployment config is enabled by this source change. There is no scheduler
or signing-key enrollment in this handoff.

```
spawn ─► admit (authority, cap, governor, merge lane) ─► ledger "live" + card
      ─► worktree (st repo worktree machinery, own branch) ─► _launch (the ONE launcher)
      ─► job prompt delivered as the verified startup turn
      ─► agent works … each Stop: turn/context/deadline check
      ─► `st agent spawn --report --verdict V --summary S`
            (or deadline / budget / dead pane / --stop)
      ─► result: ledger + item comment + stop event (and live wake) to the spawner, else the item assignee, else the administrator
            (a review/merge/triage result stops at ledger + item comment unless it needs a lead's decision)
      ─► item status: closed, in review or given back, claim released (task jobs)
      ─► teardown: card removed, tmux session killed, left-over processes stopped, worktree removed iff unchanged
```

A worktree is also kept while any process of the executor's own user has its
working directory or an open file inside it. Linux reads this from `/proc`.
macOS has no `/proc`, so st asks the kernel through libproc for the same facts
and applies the same rules. If the process list or a process's owner cannot be
read, the answer is unknown and the tree stays. A crew tool (python, git,
codex, claude, node, cargo, rustc, sd, st) whose directory or files cannot be
read also keeps the tree. Before this, every macOS worktree read "process state
unknown" and none was ever removed.

Killing the session signals the pane's process group. A command an agent's tool
shell started runs in a session of its own and outlives that, so teardown also
stops what is left in the job's systemd scope, before it removes the worktree.
The launch records that scope in `process_scope` while the pane is the only thing
in it. Once the job has a stored result, teardown sends TERM to every process
still in that scope except a running report (below) and, after ten seconds, KILL.
If launch explicitly recorded a missing scope, teardown on Linux checks same-user
processes for both the exact `SHANTY_AGENT` and the job-specific `TMPDIR`. This
fallback requires a workspace and excludes jobs running under a separate UID.
A process in a tmux pane scope is excluded even if it inherited both marks.
Detached children must also inherit the launch pane ID in `TMUX_PANE` and the
server socket path and PID in `TMUX`. Launch records all three together because
different servers can use the same pane number. Teardown spares foreign panes.
If the identity is missing, conflicting or ambiguous, or the start time is
unreadable, teardown lists the PID as unknown and skips it for the rest of
the pass. A process that is just starting its first program shows the environment
of its parent, and then an empty one for a moment. Teardown reads both again: an
empty one, and one without the marks of a running process that was forked and has
not started a program. It waits at most half a second for this in total, however
many processes there are. A PID that is still in that state at the end of the pass
is unknown too, never foreign. A forked process that sleeps has its parent's
environment for good and is judged by it at once.
Teardown pins each target with a pidfd before checking
ancestry and checks again before signalling. If an ancestor disappears during
either check, teardown spares the target and lists it as unknown unless the
pidfd confirms the target itself has exited. This also covers a target whose
process information disappears during inspection.
An unreadable recorded scope never triggers the fallback. Neither executable
names nor working directories establish ownership. Each pass appends a receipt to `scope_stops`, with the pid, executable
basename (or `?` if unreadable) and last signal of each process it stopped.
The receipt excludes arguments and environment variables. It counts survivors
in `left_count` and unreadable processes in `unknown_count`. The corresponding
`left` and `unknown` lists each name up to 40 PIDs. Unreadable processes are
left alone and may include unrelated processes when checking environment marks. Each pass reports
one of these results:

| `result` | Meaning |
|---|---|
| `nothing left` | the scope was empty or already gone |
| `stopped` | the listed processes were stopped and the scope read back empty, except for a report named in `reporter` |
| `still running` | the pids in `left` survived KILL, or st may not signal them |
| `not touched` | no stored result, an attended apply that has not finished, or no usable scope record; `reason` says which |
| `unknown` | a process or scope could not be read, or a report runs in it that cannot be recognised; `reason` says which |

A job reports from inside that same scope: after the result is stored, the report
still writes the evidence, the item comment and the event, and frees the lane and
the item. It holds a lock (`.reporter-<name>.lock`) until it has returned, and the
kernel frees that lock if the report is killed. If the lock cannot be established,
the report is refused before result storage. Teardown waits for it before it
removes the card, ends the pane or stops anything, for at most 180 seconds after
the result was stored. `st fleet tend` does not wait: it prints `still reporting`
and finishes the teardown on a later pass. A report that is still there after the
180 seconds is left running with its child processes. If separation from the pane
group is unproven, teardown stays pending until the lock clears. Otherwise the
remaining processes are stopped
and the receipt names it in `reporter`. The report is recognised by the lock and by
its pid together with its start time, never by a name or a pid alone. If a report
runs but cannot be recognised, teardown is deferred. If child groups keep
disappearing during enumeration, three incomplete reads yield `unknown` and
the sweep stops without signalling from a partial list. If the scope cannot
be read, only a stat confirming its absence counts as gone. Other stat errors
yield `unknown`.

No result holds up the teardown. Jobs on macOS, and jobs launched before
`process_scope` existed, have no scope record and are `not touched`. A process
that must outlive its job needs a scope of its own (`systemd-run --user --scope`).

The job record is the source of truth. It starts at
`<root>/ephemeral/<name>.json`. During reap, a job marked done can move to
`<root>/ephemeral/archive/YYYY-MM/<name>.json` once it ended more than 24 hours
ago, has a recorded result and its keyed result event was delivered. The
worktree must be gone and any mini retired. Pending final verification, item
status writes, queued or posting verdict comments and pending review follow-up
filings keep records hot. So does a rejection that is not on the tracker, while
it can still hold a landing (see **Recorded reviews**).
Pending or unknown terminal reconciliation holds a record only while the
consumer is enabled. Otherwise the archive preserves the request as evidence.
A job undergoing settings retirement waits until a later pass.

Under the ledger lock, reap rechecks each candidate, appends a lookup row to
`archive/index.jsonl` and atomically renames the file. Readers use the latest
row per name and skip missing files. A late merge can return an archived job
to the hot directory for reconciliation only while the consumer is enabled.
Reads by name search both locations.
By default `records(root)` scans only the hot directory. History callers use
`records(root, include_archive=True)` and can pass `where` to filter archived
index rows. The economics report scans both locations under one shared scan
budget and reports any truncation. It skips archive months before its window,
because a job is archived under the month it ended.

Only `shantytown/ephemeral.py` and `shantytown/ephemeral_archive.py` list the
ledger directory. Everything else uses `records()`, `ledger_names()`,
`hot_names()` or `ledger_entries()`. `tests/test_ledger_access_guard.py` fails
on any other listing of the ledger or the archive layout.

Each ending creates one child of the job item, already closed so it never
enters the ready queue. Its description holds the full report, exit observation
and publication receipts. After verifying the closed status and full description,
the controller posts one parent comment of at most 600 characters with the verdict,
available PR and SHA, and child ID. The stop event points to the same child.
Later workspace cleanup receipts go to that child as well.
The files and Seeds trackers support this operation. Seeds requires atomic
`sd create --status closed --reason ...`. Unsupported trackers leave
delivery UNKNOWN without creating open work.
The ledger records the write before sending it, and repeated endings reuse its
receipt. An uncertain write is never sent again blindly: see
[late delivery](#a-result-that-met-an-unreachable-board). For an alert job an
operator must inspect the recorded write before recovery. Teardown still runs.
Legacy guarded merge attempts append `merge_gate_decisions` to that record,
with the allowed/refused decision, exact refusal reason, repository, PR, head
and timestamp. These observations use the atomic ledger writer; a recording
failure is silent and leaves the merge outcome unchanged. They do not mark
the job's `result` complete.
The card in `<root>/crew/<name>.json` is an ordinary worker card, so the census,
the governor, `st crew` and the launch path all see the agent with no special
cases. Teardown deletes the card **before** it kills the pane, so a tend pass
can never find a dead pane with a live card and respawn it. A worktree that
holds commits or uncommitted changes is **kept**, and the result says so,
because discarding an agent's output is the data-loss class `cleanup_worktree`
exists to refuse. A kept tree still loses its gitignored cargo `target/`
directories (rebuildable debris, about 30 GB of fleet disk at one count): only a
directory git reports as wholly ignored, named `target`, carrying cargo's
`CACHEDIR.TAG` or sitting next to a `Cargo.toml`, and reached without a symlink is
deleted. Tracked files and untracked files that are not ignored are never
touched. When this happens the outcome reads `kept (holds work): … ; cleared N
ignored cargo target/`.

Worktrees provisioned later by `st repo worktree` or `st go --worktree` for an
active job are recorded in its ledger before creation. Teardown checks these
alongside the spawn workspace, once per destination. Clean trees on the job's
original branch are removed; tracked changes, untracked output, ahead commits,
a changed branch or an uncertain Git identity keep the tree. Per-tree outcomes
are retained in `worktree_teardowns`. Provisioning after a job ends is refused.

### The session process

The published identity interface consists of `identity_version` (integer `1`
from the first write), `name`, `state` and, once the pane can be identified,
`session_process`. Active states are `launching`, `live` and `ending`. st still
reads unversioned records without upgrading them.

A job's record, `<root>/ephemeral/<name>.json`, names the process that is its
session, so that another program can check whether it runs inside the job:

```json
"session_process": {"pid": 41233, "start": 8812345, "boot": "0b7c1f3e-5a62-4d0e-9c1b-2f6f0a4d9e11"}
```

The recorded process is the shell of the job's tmux pane. Codex and Claude
jobs always start locally without Remote Control, regardless of
`SHANTY_REMOTE_CONTROL`, so their hooks descend from that shell.
st refuses prepared commands that enable Remote Control. A crew session
using Remote Control has no such guarantee because a separate server can run
the hooks. Only the hook process can check this ancestry for Codex because
tool shells run in a PID namespace where the recorded PID is invisible.
If Codex session storage requires a mounted volume managed by the server,
st refuses the job launch to preserve that storage requirement.

st copies the three values from the kernel of the host that runs
the job. It writes them under the ledger lock when the pane exists and before it
types anything into it, and writes them again for every new pane of the job.

| Key     | JSON type | Linux | macOS |
|---------|-----------|-------|-------|
| `pid`   | integer   | process id | process id |
| `start` | integer   | field 22 (`starttime`) of `/proc/<pid>/stat`: clock ticks since boot, unconverted. Field 2 is the program name in brackets and can itself hold spaces and brackets, so split after the **last** `)`; `starttime` is the 20th field after it. | microseconds since 1970-01-01 UTC: `pbi_start_tvsec` * 1000000 + `pbi_start_tvusec` of `struct proc_bsdinfo`, from `proc_pidinfo(pid, PROC_PIDTBSDINFO, ...)` |
| `boot`  | string    | `/proc/sys/kernel/random/boot_id` without the newline (UUID, lower case) | `sysctl kern.bootsessionuuid` (UUID, upper case). Not `kern.boottime`: macOS changes that value when the clock is corrected. |

How to use it:

- Read the same three values for each of your own ancestors. You run inside the
  job when all three equal the record of one ancestor and the job's `state` is
  `launching`, `live` or `ending`. The record keeps the field after the job ends.
- The pid alone proves nothing: a kernel uses a pid again for another process,
  and that process has another `start`.
- **The field is optional.** Records of older versions do not have it. When st
  cannot read the process, it leaves the field out, prints `session process NOT
  recorded` with the reason in the launch output, and launches the job. An absent
  field means "not known", never "not inside". The field never holds only some of
  the three values.
- A reader in another PID namespace, such as a sandboxed tool shell, sees other
  pids and cannot match.
- It is evidence for readers, not a permission. No check of st uses it.

Names are generated as `eph-<job>-<6 hex>`. Each agent has its own worktree on
branch `wt/<name>` when `--repo` names a checkout. New worktree branches
start without an upstream so parallel launches avoid writing shared Git
configuration. Reusing an existing branch preserves its tracking settings.
Launches sharing a Git common directory take turns running `git worktree add`
so each sees complete worktree metadata. Independent repositories can add
worktrees concurrently. A review, merge or triage
job without `--repo` gets a scratch directory under the ledger; a task job
without `--repo` is refused (below).

## Jobs

| Job      | Default harness | Prompt contract |
|----------|-----------------|-----------------|
| `review` | codex (fleet directive: reviews on codex) | Independent, non-author review of `--repo/--pr` at the exact head. Post one verdict comment on the PR (APPROVE / REQUEST CHANGES with findings), then `--report --verdict V --head SHA --evidence URL`; st signs the verdict into Quipu. Never push, never merge. |
| `merge`  | claude | Only through the serialized lane, and only the head the item pins (`--head`, or the `revision` of the chaski work request in the item). Verify green CI and, unless the repo's Quipu review mode is `none`, a non-author approval at that head, then merge through `st agent spawn --merge --head SHA`. Never push to the base branch, never `--admin`, never bypass protection. If anything is unproven, report `blocked`. |
| `triage` | claude | Find the cause of a red check. Comment the diagnosis on the item. Attended jobs may propose a fix on a branch and PR, never onto main. Protected UID jobs receive the read-only alert-triage instructions below. |

Protected triage jobs (a controller ledger record with `uid_binding`) investigate
one alert and report once on its original item, then exit. Their instructions
forbid ACKs, silences, restarts, configuration or code changes, publication, and
other runtime actions. Missing evidence or access produces a blocked report;
the job never borrows the controller's credentials. This narrower prompt does
not establish OS or endpoint capability isolation. Protected delivery, own-key
permissions, native negative probes, and host admission remain prerequisites
before enabling unattended launches. This change does not enable that gate.
| `task`   | claude | Do the item's acceptance criteria in the worktree. Open a PR if code changed. |

One task job per item (aegis-bmu3). A task spawn refuses, naming the holder,
when the item already has a live task job or a queued or claimed task ticket.
The check runs under the ledger lock before the cap, so an over-cap duplicate
queues nothing and a drained ticket whose item has since gained a live task job
is dropped with that reason. aegis-8dda.12 and aegis-xjh each ran two task jobs
at once because two leads filled from the ready list concurrently. For a
deliberate parallel slice, pass `--despite-live REASON`. The reason, the
requester and the jobs it overrode are recorded on the ledger record as
`despite_live`, and a queued ticket carries the reason into the drain. Merge
and triage jobs keep their own rules, and `--despite-live` is refused for them.

One review per pull request head. A review spawn refuses, naming what it found,
when the same forge repository, pull request and head already has a queued or
claimed review ticket, a launching or live review job, or a finished review
that reported approve or request-changes at that exact head. The item does not
matter: two requesters once queued a review each for one PR at one head, and
both launched into a full pool. A spawn without `--head` reads the PR's head
first, for this check only; the ticket keeps that head as `seen_head` and still
replays no `--head`, so the drain reviews the PR as it is then. A head that
cannot be read is UNKNOWN: the spawn says so, the ticket records it as
`head_pin`, and nothing is refused. A new head is always admitted, so delta
reviews pass. If the drain cannot read the head, it prints UNKNOWN and
starts the review, so two reviews of the same head can run during an outage.
When the head is known, the drain checks again under the queue lock and
drops an overtaken ticket with a line on its item naming the holder or verdict.

For a deliberate second opinion, pass `--despite-live REASON`. The job records
the reason, requester and holders in `despite_live`. A higher-priority second
opinion can run first, in which case the drain drops the original ticket
for that head and names the second opinion on the item.

With declared `[host.peers]`, the check also covers the other hosts. Each
host's governor census (`st crew --governor --json --local`, the census launch
admission already reads from its peers) carries an `item_jobs` list: its live,
launching and ending task jobs and its queued or claimed task tickets. A task
spawn refuses an item a peer holds, naming the host, job and state, both before
any worktree or ticket exists and again at launch under the admission lock. A
job that ended on the peer drops out of its census and holds nothing. A peer
whose holdings cannot be read (unreachable, an invalid census, or an older `st`
whose census has no `item_jobs`) is UNKNOWN: a recruit pick is refused, and an
explicit `--item` launch proceeds with one warning naming the unknown peer.
`--despite-live REASON` overrides a peer holder as it does a local one.
The census also carries `item_reports`: the newest finished task report per
item that still holds it (done or merged, or blocked within the after-report
window). Today only the administrator's Stop hook reads it, so a P0 whose job
ended done on another host is not called unworked; launch admission does not
yet refuse on a peer's report.

`--retry` of a task job runs the same check before it ends the original, so a
retry refused for a sibling job leaves the original running. A retry of a job
launched with `--despite-live` carries that reason over, since the slice it
was launched beside is still live.

A bound haul reserves its members as well as itself, from its queued ticket
until its job ends. Stop-hook delivery serves none of them to crew, and a task
spawn on a member is refused. `--despite-live` does not override that refusal:
the haul job will work the member itself, so there is no separate slice to run
beside it. This holds for operator-spawned hauls too, whatever `ready_hauls` says.
If a queue or job record loses the haul ID, stop-hook delivery marks the
members it can still identify as UNKNOWN and continues serving unrelated work.

`--harness` pins a job to the requested harness. Otherwise, spawn and pool
recruitment favor the governor’s preferred lane when it admits the job and
has room. The preference compares only the Claude and Codex lanes, including
named accounts on them: another governed lane without a weekly reading does
not remove it, although `st crew --governor`, which compares every lane, then
prints `UNRATED`. With no usable preference (balanced, stale or unrated readings),
they choose the smaller fraction of occupied slots, counting live jobs and
queued tickets against each harness cap. `[ephemeral.harness_by_job]` breaks
ties, defaulting to Codex. A direct spawn configured for a harness outside
the Claude and Codex pair stays on that harness. Recruitment checks the
priority of each ready item against each lane’s governor. At drain time an
automatically routed task checks the current item and governor tiers again
before reserving a slot. Explicit pins, retries and older tickets without an
automatic selection marker keep their recorded harness.

`[ephemeral.model_by_harness]` names the model a job runs on each harness
(aegis-jsp0). Spawn copies it onto the job card, so the launch passes `--model`
and exports `SHANTY_MODEL` from that one value, and the job's Quipu writes carry
`X-Quipu-Model`. A harness with no entry gets no model: the harness default runs
and nothing is declared, so write provenance stays visibly partial.

## Administrator surface

For active Codex jobs, `st agent spawn --list` counts turns from the job
workspace's rollouts, including a first turn still in progress. Missing or
incomplete evidence displays as `UNKNOWN` (JSON `turns` is `null`). The stored
Stop count still governs the turn budget.

```
st agent spawn --ephemeral --job review --item aegis-x --repo owner/name --pr 12 [--checkout PATH]
st agent spawn --list [--json]          # lost starts first (text only), then live + recent jobs and queued tickets (also in `st crew` and the admin's `st anchor`)
st agent spawn --list --stranded [--json]  # only start tickets nothing replaced (STRANDED) or that st cannot judge (UNKNOWN), with the next step
st agent spawn --startup-failures [--json]   # Codex launches whose submission was not verified, once each
st agent spawn --ephemeral ... --priority 0 --priority-reason TEXT   # put the job above its item, 0 highest, and
                                        # say why; leave it out and the job follows the item's priority
st agent spawn --ephemeral ... --track ops    # work track for queue shares: ops | short-term | roadmap | backlog (default roadmap)
st agent spawn --drain [-n]             # launch queued tickets into free slots (the end paths run this)
st agent spawn --requeue TICKET [-n]   # queue a dropped or cancelled ticket again, with its text and overrides
st agent spawn --drain-events FILE [-n] # one spawn per unseen chaski pr-lifecycle event (below)
st agent spawn --pool status|size N|priority-slots N|pause|drain|resume   # see and manage the pool (below)
st agent spawn --stop eph-review-1a2b3c # result "stopped", report, teardown
st agent stop eph-review-1a2b3c [--reason TEXT]   # the same ending; TEXT is added to the result
st agent spawn --stop q-3f9a1c2b4d5e    # cancel a queued or claimed ticket: moved aside to ephemeral/queue-removed/
st agent spawn --retry eph-review-1a2b3c   # new agent, same job, attempt+1 (max 3)
st agent spawn --report --verdict done --summary 'Nonempty result'   # run BY the ephemeral agent
st agent spawn --report --verdict done --item-outcome part --missing 'what is left' --summary 'Result'   # what the item becomes
st agent spawn --report --verdict approve --head SHA --evidence URL --summary 'APPROVE: findings'   # a review job
st agent spawn --merge --head <sha>     # legacy live jobs only; no new merge jobs
st agent spawn --reap                   # the sweep tend runs; by hand for a dry look with -n
```

In Codex jobs, write the summary to the file named in the brief and run
`st agent spawn --report --verdict done --summary-file FILE` directly, replacing
`FILE` with that exact path. Attended Codex jobs accept only their private
temporary directory’s `report.txt` as a file, with no links. Heredocs, pipes
and shell wrappers can miss the report permission and leave the ledger read-only.
Retry a corrected command only when st confirms nothing was saved. An empty
summary is refused before publication. Inline and stdin reports remain supported.

For attended reviews, st posts the verdict, full head SHA, scrubbed findings
and generic attribution. The item report keeps the comment URL and signing
diagnostics. A binding GitHub change request uses the same public format.
If publication checks cannot verify the findings, st replaces them with
`[redacted]` and still posts the verdict.

For Quipu stack repositories, every review round checks the diff against the
target repository’s ownership (`stackBoundaryOwns`) and allowed dependencies
(`stackMayDependOn`) in Quipu. A repository can have an ownership row with
no allowed dependencies. Reviewers cite that row and
report `request-changes` for misplaced tool artifacts or disallowed dependencies.
If the row is unavailable, reviewers identify the missing evidence as UNKNOWN.
This instruction applies to attended, protected and Forgejo reviews.

The guarded merge reads the PR back after `gh pr merge` exits 0, because on a
repo with a merge queue that exit only means the PR was ADDED to the queue
(shantytown#762 was reported merged while it sat at queue position 1). It prints
the verdict the job must report: `merged` only when the forge says merged=true,
with the merge commit; `enqueued` when the PR is in the merge queue, with its
position and enqueuedAt; anything else is refused so the job reports `blocked`
with the observed state. `enqueued` is appended to the legacy verdict enum,
spaces the merge lane like a merge, and does not release the lane as failed.

The guarded merge also reads the PR once BEFORE `gh pr merge`: a PR that is
already merged or in the merge queue is reported as such and never merged again.
A merge spawn does the same read first and launches nothing for such a PR
(#753 got three merge jobs, each re-running a merge the queue already held).
Unreadable proceeds, since the guarded merge reads again before it acts.

One per PR: a merge spawn refuses, naming the holder, when the same repo#PR
already has a live merge job or a queued or claimed merge ticket.

## The spawn queue

**Notifications.** A successful start appears in `st agent spawn --list` and
the job record without waking the requester. Dropped tickets still send a
notice. The controller saves the result event before sending a live pointer.
Only confirmed delivery marks that recipient's event delivered. Failed or
uncertain sends leave it pending for the next stop, including across restarts.
The live pointer names the evidence item when available, and the job ledger
when the result is not proven on the item. The stop hook
handles unlocked events first and waits up to 0.8 seconds total for live
sends. It delivers any still unconfirmed results itself, so a late send
can duplicate a result.
Under `[ephemeral]`, set `legacy_job_wakes = true` to restore start notices
and a stop reminder even after a successful wake.

Set `paused_agents = ["example"]` in the same table to defer live job
notifications for named agents (default `[]`). Their results remain on the
item and in the ledger and drain at their next stop without a separate wake.
Failed jobs and dropped or lost tickets go to their lead, with the administrator
as fallback. A lost launch with only a grant has no known requester and
continues to reach the administrator.

**Order.** Tickets start by the current priority of their item, P0 first, then by board
rank (ranked items first), then by age. A drain that claims a ticket reserves a free slot for it, so
concurrent drains never claim more tickets than there are slots. A reservation
for less urgent work does not hold up a more urgent ticket, and a claimer that
died reserves nothing.

A start by hand stands in the same line. When queued tickets that sort before it
would take the free slots, it is queued behind them and a drain starts at once.
`--retry`, scoped recruitment, workflow starts and starts exempt from host
pressure do not wait for queued tickets.

**The priority of the item counts.** A waiting ticket follows its item, up and down, and
keeps its age. This holds for every ticket: tasks, reviews, retries, jobs that were put
back, the recruiter's picks and bound hauls, which follow their first member. Only an
alert's ticket stays as its signed intent froze it. A job that runs is never stopped.

- **Where the number comes from.** No timer reads the board for this. Waiting jobs follow
  priority changes on the next tend listing or the next read before a drain fills a free
  slot. The latter is a single read of only the waiting items, at most once a minute. A full pool
  reads nothing. The final item check before launch also sets the priority used for
  routing and governor admission. If a demotion puts another eligible ticket first,
  the drain returns the ticket at its new priority and tries the next one in the same
  pass. A ticket below the governor’s priority floor stays queued.
- **A failed read** changes nothing. The last known number counts, and `--list` says that
  the numbers are old and since when. If a batch misses an item, its warning stays
  until a read supplies that item’s priority or the ticket leaves the queue.
  A job whose item was never read stands as P2, not
  last, until it is.
- **Above the item.** The administrator or a lead may put a job above its item with
  `--priority N --priority-reason TEXT`. `--list` shows both numbers, who did it and why.
  The raise is a lower limit: if the item rises above it, the item counts.
- **Below the item** is refused. Change the item instead.
- **A start condition beats the priority.** A task ticket is passed over while its item is
  blocked, deferred or put off to a later date, has an open blocker, or carries a `hold`,
  `parked` or `blocked` label. It stays in the queue, takes no slot, and `--list` says why.
  Labels, status and dates are followed like the priority. An open blocker shows only when
  the item itself is read, at most every five minutes. Reviews and applies are not held,
  because the item often waits for them, and a job queued with `--despite-blocker` is not
  held either.
- A ticket that becomes P0, or whose item stops waiting, starts a drain when a
  slot is free for it.

`--list` begins the queue with the number of tickets that run on P0 and the age of the
numbers.

**What a start reads before it has a slot.** With a free slot, a job should be in
it within 10 seconds. `st agent spawn` therefore parses each job record once:
every later question lists the ledger again, stats each file and parses only the
files that changed, so no check decides on an older ledger. When a start checks for a peer
holding the item, it begins the fleet census after the forge answers and shares
it with lane selection. A census needed only for lane selection can start while
the forge answers. Peer reads run alongside local pane reads in small batches. The two harness lanes a start may
route to share one count of the running agents. That count only picks the lane:
the governor counts again for the reserved job, and the launch counts once more
under the admission lock. A failed early read is not an answer; the check that
needs it reads for itself and reports the failure.

**Waiting for account admission.** One launch at a time holds the account
admission lock. The launches of a host wait for it in the queue's order, and only
the first of them asks for the lock. A launch that reaches the front looks at the
line once more and steps back if a more urgent one has joined. A launch waits up
to five minutes (`launch_line.WAIT_S`) and prints how many are ahead of it. The
lock covers the census, the checks that depend on it and the start of the
runtime. It is released once the job's pane runs, so jobs wait for their harness
and receive their prompt side by side. The order is per host: hosts that share an
admission owner each send their first launch.

A launch whose wait runs out goes back to the queue and the item stays claimed.
A direct spawn requeued that way reports one outcome, `queued <ticket>: ... not
launched yet (...)`, and no `refused` line: the queue launches it, and spawning it
again would launch the same work twice. Each requeue increments `attempts` and updates `last_reason`
on the same ticket. It sends no result notification and starts no six-hour
recruitment backoff. A review or a job with verified delivery or recorded turns
keeps its record if teardown leaves a worktree behind. A refusal for any other reason does
not wait: it ends the launch and is recorded as before.

A drain whose ticket finds no room in its harness, or a harness nobody is signed
in to, goes on to tickets for other harnesses. A drain runs one storage pass for
all jobs that ended in it, after the last one.

A requeued launch keeps every admission override the caller gave, with its
reason: `--despite-landed`, `--despite-done`, `--despite-governor`, `--despite-credential`,
`--despite-publication`, `--despite-red-base`, `--despite-blocker` and
`--despite-live`. The drain re-evaluates the retry with them. Both the requeue
line and the drain's launch line name the original reasons. Without the
overrides, a launch requeued for busy admission was then refused on the gate
the caller had overridden. A queued launch that never carried an override is
still refused. A closed item's ticket is dropped unless it carries
`--despite-blocker`.

A requeued launch that already cut its worktree keeps its name held in
`ephemeral/held-names/` until that tree and its `wt/<name>` branch are both
gone. Without the hold, the next launch could take the name and reuse the
branch, which starts at the earlier launch's PR head instead of its own.
For example, two `--pr` task jobs requeued together could come back under
each other's names. The head guard then refused both. An unreadable hold
keeps the name.

Source jobs resolve their checkout before enqueueing and store its absolute path
in the ticket. A later drain uses that path even if its working directory or
repository-name resolution changes. If no local checkout can be resolved, the
request refuses immediately with `--checkout` guidance and queues nothing.
Explicit checkout remotes accept SSH URLs (including `ssh://git@host/owner/repo`
with or without `.git`) and HTTP(S) URLs through the same remote parser.

aegis-cui. Before it, a spawn over the cap was refused and the work was lost
unless a human retried it. Now a fresh `st agent spawn --ephemeral` whose ONLY
refusal is the cap writes a ticket and exits 0:

```
  QUEUED q-3f9a1c2b4d5e: task on aegis-x (P2), queued #1; over cap: 2/2 ... It launches when a job ends
```

`--dry-run` prints `would queue ...` and writes nothing. A ticket records the
job kind, item, repo/PR/checkout, harness, track, priority, requester and
`enqueued_at`, one JSON file per ticket under `<root>/ephemeral/queue/`.
A busy merge lane QUEUES the same way (aegis-1jtb): held by a live merge job,
or spacing merges apart. A drained ticket that meets a busy lane goes back to
queued, and only that ticket: with `not_before` set to the end of the spacing,
or with none while a job holds the lane (the holder's own end drains it). The
drain then tries the next ticket instead of stopping. A spacing-gated ticket
launches at the first drain after its `not_before`; there is no poller, so that
is the next job end. Before this, both refusals dropped the ticket as failed
(11 tickets at 00:04Z on 2026-11-28), and nothing queued behind a merge landed
without a human respawn. Nothing is queued for a CLOSED item: the spawn refuses
where the requester sees it, instead of leaving the drain to drop the ticket.
Proved account-capacity refusals queue too, with `queued #N` and exit 0.
For a new request, policy holds and unknown governor admission are terminal. A
ticket that already waits is kept (see "What keeps a ticket").
Every other refusal (authority, no administrator, governor policy, `max_agents = 0`)
still refuses, as do `--retry` and scoped recruitment.

Queue drains started after a job finishes use the controller runtime directory
and session-bus address captured when the job was admitted. A Codex job keeps
its scratch runtime directory for tool shells; it does not pass that directory
to the next fleet launch. A legacy job without a captured controller environment
leaves tickets queued when its runtime directory is job-local. The administrator
can drain them from the controller with `st agent spawn --drain`. A containment
preparation failure is retained in the job result before any runtime starts.

**Finite exit diagnostics.** Newly created ephemeral tmux panes retain their
native death status until the existing reaper observes them. A retained dead
pane counts as down for reaping but remains addressable for normal teardown.
Before a failed or blocked job is torn down, its ledger receives one
`exit_diagnostics` record: capture/start/observed-exit timestamps, native pane
exit code and signal when available, and the last 32 lines represented by
finite diagnostic labels. Arbitrary terminal text is omitted, including in
the legacy pane archive; this avoids retaining credentials by relying on an
incomplete token-redaction pattern. The record stays below 8 KiB and shares
the job ledger's lifecycle, with no new log or polling process. Missing panes
or native exit facts stay explicitly UNKNOWN; exit code 137 is not promoted
to a proven signal. Normal teardown removes retained dead panes without
signalling their possibly reused process IDs. A killed tmux server or a lost
observation can still leave UNKNOWN facts; historical deaths are not rebuilt.

**Account slot releases.** Job end and explicit crew stop trigger drains locally
and on configured peer hosts over the existing SSH transport. There is no timer
or polling loop. Each launch rechecks account admission under its normal lock,
for which it waits in line; a launch that takes the last account slot first
leaves the ticket queued. Transport
failure leaves remote tickets for the next release event or explicit drain.
A queued ticket expires at the next drain after `[ephemeral] queue_age_limit_hours`
(see **Queue age limit**). The ledger records the start or drop. A drop triggers
one live notice attempt. Uncertain submissions are never resent. An unverified startup submission is torn down and
queued once in a fresh pane, ahead of its priority peers. A second unverified
submission ends terminally. The original pane never receives a second body.

**Repeated composer refusals.** After two consecutive queued startups on the
same harness refuse input before Enter because of the composer, the drain
leaves that harness's remaining tickets in place and alerts the administrator
once. Other harnesses continue. Automatic tickets on those harnesses cannot
reserve a slot on the held harness ahead of a direct recovery job.
Recruitment skips the held harness. Its pending tickets still prevent duplicate
work but use no slots. Existing claims and running jobs still count.
The hold survives restarts and gives no credit
against the queue age limit. Inspect the composer and start a real job directly
on the affected harness through normal admission. Verified startup clears the
hold. The next drain uses the usual queue order. Clearing the hold does not
replay failed jobs.

If saving the hold or its release fails, the launcher reports `queue startup
guard UNKNOWN` and stops the drain. It still ends an unfed pane or marks a
verified job live. A separate marker keeps the affected harness paused if the
ledger can still create it. Check storage and the live jobs before starting
another job directly. A verified start with working storage clears the marker.

**Pane without its own scope.** With MCP limits enabled, a launch is refused
while its pane still shares a systemd scope. st keeps the pane and waits up to
15 seconds for the scope. Nothing has been typed by then, so after that st
replaces the pane once and waits again. If that pane has no scope of its
own either, the ticket is queued again with its age and overrides, up to three
times. After that the job ends as `launch failed` with the scope named.

**Tooling source gives no answer.** The launch is refused, and the ticket is
queued again with its age and overrides. It waits five minutes before each new
launch, up to three times, and then ends as `launch refused` with that cause. An
answer that is empty, rejected or malformed is not an outage and fails at once.

**A launch survives its client.** A launch takes a minute or more, and callers
often put a shorter limit on the command. `st agent spawn --ephemeral` and
`--retry` therefore only wait: a detached process runs the launch, and the
command copies its output and exit code. Stopping the command (a timeout,
Ctrl-C, a closed session) does not stop the launch. It prints where the output
is kept, under `<root>/ephemeral/launches/`, for 24 hours. Do not repeat the
spawn: `st agent spawn --list` shows the job or its ticket. To end it, use
`--stop`.

**A dead launcher.** The launching process holds a file lock until the job is
live, so st can tell a slow launcher from a dead one. When it is dead, the next
drain or reap acts at once instead of waiting for `LAUNCH_GRACE_S`:

| State of the job | What happens |
|---|---|
| its prompt was not confirmed | the pane is removed and the ticket is queued again with its age, priority and overrides, once |
| its prompt was delivered and the agent runs | the job is kept and becomes live |
| a launch of that ticket died before, or the job is never relaunched (`apply`, scoped recruitment) | it ends as failed with the cause `launcher died` |

The detached process starts that drain itself when it sees its launcher die. A
protected-UID job, or one from before this record existed, keeps the old grace.

**Drain on job end, no poller.** Every end path frees its slot and kicks the
queue: `--stop` and the reaper after their synchronous teardown, `--report`
from its detached teardown once the pane is gone. The drain
(`st agent spawn --drain`, started in its own session) claims the
highest-priority (0 first, no priority last), oldest ticket and runs it through
the full spawn path as its requester, so authority, governor and trust checks
apply again at launch. A ticket whose item is closed or no longer exists is
dropped, never launched, and kept with its reason under `queue/dropped/`; an
item the tracker cannot read keeps its ticket queued. A ticket the spawn
refuses at launch for a lasting reason is dropped the same way with the refusal
as its reason. A name collision does not drop it: when the job's Codex daemon home already holds
another job's rules (`already exists with other rules`), the ticket goes back
to the queue at its age. The name was the problem, not the work. Name
allocation skips any name that already has a Codex runtime home
(`$XDG_RUNTIME_DIR/shantytown/codex/<name>`). That home is keyed by name
alone and shared by every root on the host, so the next launch gets a fresh
name, and the leftover file stays where it is as evidence.
Tickets dropped in the last 24h show
on `--list` as `failed` with their reason.

**What keeps a ticket.** A request is refused at once when the reason is known
then. A ticket that already waits is dropped at launch only for a reason that
does not end by itself. For these it stays queued, keeps its age and takes no
slot, also none from recruitment:

| Reason | Tried again |
|---|---|
| a required check on the default branch is red | after the interval; one read answers for every waiting task of that repository |
| a full stop or a freeze of the usage governor, or an answer nobody could read | after the interval; the same drain tries no other ticket of that harness |
| the priority floor of a usage tier | after the interval; it holds this task only, and other tickets of the harness still launch |
| the forge, a peer host or the item's comments cannot be read | after the interval |
| the launch crashed in st itself | once, by a fresh process |

The interval is five minutes (`HOLD_RETRY_S`). Nothing about the ticket is read
before it is over. The next drain after that tries it: a job end starts one, and
so does a tend pass when a kept ticket is due. `--pool status` and `--list` show
`KEPT`, the reason and the earliest next try. The queue's 24-hour age limit still
applies. An `apply` is never kept, and an alert ticket comes back with its event.

A drain whose launch crashes takes no other ticket. It puts this one back, ends,
and starts a fresh process. The ticket waits for the interval, unless st was
updated in the meantime. A second crash in a row drops it, or ends the job as
failed if the launch already had a job record. A drain also compares st's source
files with those at its own start before it takes a ticket, and hands over to a
fresh process when they changed: it would mix old modules with new ones.

**Queue a dropped ticket again.** The requester's message names the kept file and
the command:

```
st agent spawn --requeue q-3f9a1c2b4d5e [--despite-done REASON ...]
```

It is a new request by the caller with the ticket's text and overrides. It uses
the item's current priority. If the ticket recorded a raise, admission checks
the original target and reason again for the current caller.
Overrides given on the command are added. Permission
for root requires a fresh administrator decision. A dropped or cancelled ticket
can be requeued once. A refusal releases the claim. If the process stops before
recording the outcome, the claim stays in the kept file to prevent a duplicate.
Check `st agent spawn --list` for the job or ticket.

**The drain's log.** A drain is detached, so nobody sees what it prints. Every
`--drain` therefore also appends its stderr lines to
`<root>/ephemeral/queue-drain.log`: a refused trust prompt, a prompt st does not
recognise, each refusal and requeue. When a queued launch ends as `launch failed`
or `launch refused`, or its ticket is dropped at launch, the notice ends with
`launcher log: <path>`. Look for the job name or ticket id in that file, and in
`queue-drain.log.1` if it has rotated. If the log could not be written, the
notice says so instead of naming a file.

The log is readable by its owner only. It holds at most 1 MiB, plus one older
segment of the same size. Credential-shaped text is masked before a line is
stored, and lines are cut at 4096 characters. Only st's own stderr is kept: not
stdout, and not the raw output of child processes. An error that stops the
drain before it reads its configuration is still not recorded.
A retry's superseded job does not drain: that slot is the retry's.

## Lost starts

A refused start sends one message and keeps one line on `--list` for a day. Both
can be missed, and then the item stands still. So st also reports the state: a
**lost start** is an item whose newest start ended before an agent worked and that
nothing has replaced. It is shown until it is solved.

- **What counts.** A ticket dropped from the queue, a job that ended as
  `launch refused`, `launch failed`, `launch stalled` or `died`, or a launch that left
  only its grant and no job record. The grant does not hold the request, so that line
  has no command to copy. A spawn refused
  directly at the prompt leaves no record, so it is not found here. Alert tickets
  have their own replay and are left out.
- **What solves it.** A later job (live or ended, on this host or in a peer's saved
  census), a waiting ticket, a cancelled ticket, a closed item, or a parked one: status
  `blocked` or `deferred`, a future defer date, or a hold, parked or decision label.
  In progress alone does not solve it, because that is how a stuck item looks.
- **Merged without review.** Merging a pull request closes its item, and a review still
  in the queue is then dropped. So a closed item never solves a lost **review**: it is
  shown as `merged without review`, with the item and the pull request. A review verdict
  at the merged head solves it, an independent approval on the pull request itself (see
  [Approvals on the pull request](#approvals-on-the-pull-request)), or a settling line
  (below). A verdict counts at the head
  the reviewer reported (`--report --head`, kept as `reviewed_head` in the job record),
  not at the head the review was launched on. st takes the head that the dropped ticket
  names as the merged one; when it names none, a review that started after the drop
  counts. A review job on another host is not seen here, only what it left on the pull
  request. A waiting review or a verdict under another name of the repository counts when
  the forge gave the same repository id for both names, never for the number alone.
- **Settled without a job.** Write a comment with
  `st work item comment ITEM --file FILE` that has a line starting `PARKED: why` or
  `DONE BY HAND: why`. A crew signature such as `boss 2026-01-31 14:05Z. ` may stand
  before it. The reason must not be empty. An indented line, a quote or a code block
  does not count. st keeps a local note of it. A comment written with another
  tool, or by a job, does not count. A newer failed start shows again.
- **Where it shows.** First on `st agent spawn --list`, one line per item with the
  command that starts it again, and at every stop of the requester and of the
  administrator. A stop shows one line with the counts by priority and the newest five
  P0 and P1 cases, never more than seven lines. The stop that answers the notice is let
  through, so nobody loops. A lead that is held, stopped or over its session ceiling is
  not blocked.
  `--list --json` stays a list of jobs and does not carry lost starts.

**Silent priority work** is a P0 or P1 item with the label `directive` or an operator
directive label that is open and has no job, no ticket, no job that ended in the last
4 hours and no stated blocker. It is on the same list. A settled note silences the item too.

The Seeds listing counts links. A parent alone needs no further read. When tend
renews the board copy, it checks up to 125 ambiguous priority items in one
batch without comments and saves whether each has an open blocking dependency.
Closed blockers, family links and plain relations do not block work. Missing,
incomplete or unreadable answers and items beyond the batch limit count as
unread. Stop hooks and metrics use only the saved evidence.

The tend pass saves its open listing in `ephemeral/lost-starts/board.json`.
If the copy is missing, unreadable, over an hour old or omits a candidate,
the tend reap pass and `--list --stranded` read that item by exact ID from the
configured tracker:

- One run reads at most 20 items and takes at most 10 seconds for all of them.
- The item read longest ago comes first. The turns are kept in
  `ephemeral/lost-starts/item-reads.json`, so a restart does not begin at the front.
- Open answers last an hour. A closure saves reads for at most six hours.
  A newer failed start or a listing showing the item open ends that wait early.
- A closure is read again in its last 15 minutes, within the same limits and turns,
  so that it does not expire between the reap and the metrics of one tend pass. If that
  read fails, the closure still ends at six hours and is tried again on the next pass.
  Once it expires, the item is UNKNOWN until a read succeeds.
- An item that was not reached is UNKNOWN and is counted on its own line.

Nothing else reads the tracker for this. The Stop hooks, the metrics and the plain
`--list` use the states the last tend pass saved, and the stop notice says how old they
are. A closed item clears a lost task. A missing or failed exact read leaves the task
visible as `[item state UNKNOWN]`, which does not block a stop. Unreadable records are
counted separately and never block a stop.

### Approvals on the pull request

The same runs that read items also ask the forge about each pull request shown as merged
without review (`shantytown/lost_review_evidence.py`). This only decides whether st still
says that a review is missing. It changes no review requirement and no merge gate, and no
gate reads it. An approval counts when all of this is proved:

- The pull request belongs to that repository, by its id, and is merged. The approval is
  for exactly the head the forge names as merged, also when the dropped ticket names an
  older one.
- It is a forge review, or on GitHub a comment that was never edited and whose first line
  is `APPROVE at head <sha>` or `APPROVE at <sha>`, with the full SHA. A note in
  parentheses may follow, as in `APPROVE at <sha> (independent review).` st does not read
  the note: it proves no reviewer, and a SHA in it is not the approved head. On GitHub the
  reviewer is an OWNER, MEMBER or COLLABORATOR.
- It is that login's latest word. A dismissal takes it back, and so does a later change
  request by the same login, also any comment that starts with `REQUEST CHANGES`.
- The reviewer is not the author. Another login proves that. When both use one login, a
  trusted [signed verdict](#signed-verdicts-one-github-account) of another agent at that head must.

What is not proved stays on the list, and the line says what is missing:

| Line ends the reason with | Meaning |
|---|---|
| nothing | the pull request was read, and no approval of the merged head counts |
| `[approved at the merged head by its author's own login, reviewer UNKNOWN]` | read it, then settle the item by hand if another agent wrote it |
| `[approvals on the pull request UNKNOWN]` | not read yet, or the read failed or was incomplete |

One run reads at most 10 pull requests or renamed repositories and takes at most 20
seconds, those read longest ago first. An answer is used for an hour, an approval for a
day. A failed read keeps the last answer and is never one itself. The answers are in
`ephemeral/lost-starts/review-reads.json`; the Stop hooks, the metrics and the plain
`--list` use only those.

Each tend pass publishes, with no item text in any label:

| Metric | Meaning |
|---|---|
| `st_eph_lost_starts{priority,reason}` | lost starts; reason is `approved-head`, `done-head`, `red-base`, `limit`, `crash`, `expired`, `merged-without-review` or `other` |
| `st_eph_lost_start_oldest_age_seconds{priority}` | age of the oldest, 0 when there is none |
| `st_eph_lost_start_unknown_records` | records that did not read |
| `st_eph_lost_start_unread_items` | items whose state is UNKNOWN because no pass has reached them yet |
| `st_eph_lost_start_evaluated_timestamp_seconds` | time of the last evaluation |
| `st_eph_lost_start_board_timestamp_seconds` | time of the board copy; absent when there is none |
| `st_eph_silent_priority_items{priority}` | silent P0 and P1 items; absent when the board copy is over an hour old |
| `st_eph_silent_priority_unread` | the same, but with dependencies st cannot see |

An alert needs the evaluation time as well as the counts: when the evaluation
fails, no count is published.

### Stranded start tickets

A lost start says that nothing replaced a start. It does not say whether the refusal
still stands: of 13 failed tickets checked by hand, 8 needed nothing because the pull
request the refusal named had merged in the meantime, or a later job held the item on
another host. `st agent spawn --list --stranded` judges each lost start again
(`shantytown/stranded_starts.py`) and shows only those that still need someone, one line
each: ticket, item, age, class and the next step.

A ticket is **STRANDED** when, after `[ephemeral] stranded_grace_minutes` (default 30):

- no later ticket or job of any kind exists for its item, on this host or on any peer.
  Peer censuses carry the latest start per item from the last 48 hours (`item_starts`).
  A replacement seen there stays recorded while the earlier local failure remains.
  If no replacement is known and the ticket predates that window or a peer's list
  is unreadable, the ticket is UNKNOWN. This also applies when the missing history
  could contain a report a withdrawal is waiting for.
- the item is not closed and not parked or deferred;
- when the refusal names a pull request, that pull request is open and auto-merge is
  not armed at the head the refusal names. One merged or closed since is resolved;
- for a withdrawn ticket (`withdrawn by NAME: ...`), its reason names no requeue
  condition that is still unmet. `requeue after ITEM reports` is met when a job on that
  item ends with an outcome; a shorter item name takes the ticket's prefix. Any other
  requeue condition cannot be read, and the ticket is UNKNOWN;
- a start refused because another job held the item counts once that holder ended
  without an outcome.

A read that fails (the forge, an exact item lookup, a peer) makes the ticket **UNKNOWN**,
never resolved. At most 20 pull requests are read in one pass, those read longest ago
first; the rest are UNKNOWN until a later pass reaches them. The command exits with
"cannot tell" when a ticket is UNKNOWN, an item was not reached or a record did not
read, also when it lists no ticket. A review dropped because its item closed stays on the plain list as merged
without review, and is not a stranded start.

The next step comes from the class: approved head, arm auto-merge or merge at that exact
head; reported done, review or merge the pull request; red base, fix the base or requeue
with `--despite-red-base`; a limit, requeue after it resets; an expired deadline or a
failed launch, requeue; a holder that ended without an outcome, requeue.

**Where it runs.** In the tend reap pass (`st agent spawn --reap`), after the lost-start
evaluation it already made, so there is no loop of its own. When a ticket first becomes
STRANDED, the crew member who queued it is told once through the durable inbox (reason
`ephemeral-stranded-start`); a requester with no crew card here, or a job, means this
host's administrator is told. A ticket is marked told only when the message is on the
store. The event key keeps a retry from arriving twice. The judgement is saved in
`ephemeral/lost-starts/stranded/latest.json`, and the governor push reads it, so the
push never waits on the forge:

| Metric | Meaning |
|---|---|
| `PREFIX_eph_stranded_tickets{host}` | STRANDED tickets |
| `PREFIX_eph_stranded_oldest_age_seconds{host}` | age of the oldest, 0 when there is none |
| `PREFIX_eph_stranded_unknown_tickets{host}` | tickets st cannot judge |
| `PREFIX_eph_stranded_evaluated_timestamp_seconds{host}` | time of the judgement |

`PREFIX` is the deployment's `SHANTY_METRICS_PREFIX`, else `st`, the prefix of the
series pushed beside it. Without a saved judgement, or one that does not read, no count
is published. An alert rule fires when `PREFIX_eph_stranded_tickets` stays above 0 for
the grace period; the rule belongs to the deployment.

## The pool recruits from ready work

Before this, nothing turned ready work into jobs. A slot that freed with an
empty queue stayed idle until an administrator or lead spawned into it by hand.
The pool can fill itself (`shantytown/recruit.py`). This is off by default:
Chaski's ready-work condition is the ready-item recruiter, and its tickets
launch with the key off. `[ephemeral] recruit = true` switches the drain
recruiter on; on by default it was a second recruiter beside Chaski. Set `recruit_max_priority = 0` in
`[ephemeral.pool]` to limit new recruits to P0 while allowing explicit
launches at any priority. The default allows all priorities.

**Reading an idle pool.** `st agent spawn --pool status` separates unused
general and P0-only slots after all pending claims. Each queued ticket is
checked independently against live jobs and only the claims ahead of it in
drain order. An urgent ticket can therefore fit even when a lower-priority
claim takes the last slot in the totals. The check also accounts for delays,
item waits, harness and job caps, and startup holds. A ticket on a held
harness stays blocked even at P0. Automatic tickets on other harnesses
cannot count a held destination as available. If startup holds cannot be
read, status reports capacity as UNKNOWN. Several tickets may fit the same slot.
Launch checks still apply.
Recruitable room also accounts for queued work and the explicit reserve.
With ranked recruitment enabled, status breaks that total into ordinary
and P0-only slots.
The last ready-work admission uses the original ticket’s enqueue time.
For a capacity retry or a launched job, status looks up the original local
admission receipt by event ID. Without that receipt the retry or job adds
no evidence. A capacity reset or relaunch cannot refresh the age.
When ranked recruitment is enabled, its last ready read is shown separately.
A sample at least an hour old is marked stale for display only. Missing
evidence is UNKNOWN. Neither age nor absence establishes current tracker
demand or recruiter health. Check the ready-work event feed or ranked drain
logs for recent activity. These diagnostics never poll or trigger a fill.

One slot can be free now even if all three tasks in the last ready read
were skipped. With [pool settings](configuration.md) `require_ready_label = "sprint"`
and `recruit_max_priority = 1`, look for these two lines in status:

```text
recruiter: Chaski ready-work events + ranked drain; 1 recruitable slot(s) after queue and explicit reserve 0
last ranked ready read: 2m ago, 0 candidate(s) then; skipped attempted 1, ineligible 1, priority 1; only tasks labelled "sprint" can be recruited
```

Tracker ready counts precede the pool’s eligibility checks. After basic
ready selection, ranked refill counts only the first matching skip reason
per row. Status groups counts by reason and lists them alphabetically.
Check them in this order:

1. `ineligible` — The label rule requires an explicit `task` with the exact
   case-sensitive label. `Sprint` fails. Hauls and rows with `bound_members`
   cannot be ranked individually.
2. `attempted` — With that rule enabled, any prior job for the same item ID
   counts, even an archived failure or a completed read-only probe. Editing
   the task does not reset its history.
3. `priority` — The ceiling admits P0 and P1 here. A fresh P2 task with
   `sprint` stops here, before checks for holds, claims and open PRs.

The velocity census applies the same filters on every pass and reports P0 and P1
separately. See [refill demand](configuration.md#refill-demand-beside-the-raw-ready-counts).

Chaski ready-work events share the priority ceiling but skip the ranked
label and attempt checks. Check the separate local admission line for event
activity. With `ready_hauls` enabled, only a grouped event can recruit a haul.

**Triggers, no timer.** A job end or slot release kicks the drain even when the
queue is empty; a drain that runs out of tickets recruits once, then drains what
it queued. `st agent spawn --recruit [--event FILE]` is the same fill for a
ready-work event (an item became ready or was ranked), authorized for an
administrator, lead or human shell under the normal identity policy. Set `reserve = 2` in
`[ephemeral.pool]` to leave two slots for reviews and other explicit launches.
The default is zero. For both ranked fills and ready-work events, start with
`total = max(0, max_agents - reserve)`. Ordinary room is the smaller of

- `total - all occupied slots`
- `max(0, total - P0-only slots) - occupied non-P0 slots`

Count live slot holders and queued tickets. Exclude tickets with an item
wait (`waits_on`) and held tickets still in the queued state whose
`not_before` is in the future. A delay alone does not exempt a ticket.
With two slots, one P0-only slot, no explicit reserve, one live P0 and
an empty queue, both limits leave one general slot free.

Ranked P0 candidates use the first limit alone. Count live jobs, claims
and queued P0 tickets in full. Waiting ordinary tickets can reserve only
the remaining ordinary slots. With seven slots, two P0-only slots and no
review reserve, five ordinary jobs leave room for two ranked P0 tickets
regardless of how many P1 tickets wait. A queued P0 reduces that room to
one. Apply the same accounting separately to each harness cap.

A ranked fill stops when total room is exhausted, when the pool is paused or
draining, or when the disk floor holds launches. The enqueue step recounts under the ledger lock (the only ledger read under it), so two
concurrent triggers cannot recruit past the target.

**Candidates.** One read of the ready list, through the crew refill's own
selection (`refill.ordered`: unassigned, workable, a real priority, not deferred),
with directive evidence from the tracker adapter. The complete snapshot is
filtered and ranked before capping eligible picks at 50; this is not a
50-row tracker read. A failed, partial or malformed read recruits nothing and
logs `recruit: UNKNOWN`. Picks are ordered by tier, then by priority and seeds
rank within the tier: directive-linked work, children of `[fleet] focus_epics`,
lane Now, Next, unlaned, Later. Skipped, and counted on the log line: held,
blocked, parked and decision-gated items; items assigned to a crew member (a crew
plate is theirs); items a live job or a queued ticket already references; items
whose pool ticket was dropped in the last 24 h or whose task failed or reported
blocked in the last 6 h; closed items, and items whose newest finished task job reported
`done` or `merged` (the item is open only until someone closes it; a later
`failed` report allows a retry after the cooldown); items with no single `repo:owner/name` label; Forgejo repositories
when the controller has no forge token; and items with an open PR whose head
branch names the item. A repository whose open PR list cannot be read is
skipped, not guessed.

**Forge.** Each repository's forge is resolved the way the launch resolves it:
the `[ephemeral.forge_by_repo]` mapping, then the shared checkout's origin, then
the configured self-hosted API probe. Its open PRs are read from that forge with
the job forge credential, so an unmapped Forgejo repository is recruited rather
than read from GitHub and held as `pr-unknown`. A resolution that refuses is
UNKNOWN, and that repository's items are skipped as `pr-unknown`.

**The stop hook.** While recruitment is on, free ephemeral slots are the pool's
to fill. The administrator's P0-plate stop rank no longer counts them as
capacity, so it does not ask for a hand spawn into a slot the pool fills itself.
The rank still counts free crew and the administrator's own slots. With
`recruit = false`, the slots count as before.

Both ranked fills and ready-work events check the current ready row for
human asks, blocker kinds and open dependencies. Unreadable dependencies
keep an event pending. For prerequisites outside the dependency graph,
use explicit labels such as `human-blocked`, `unmerged-dependency`,
`acceptance-window:open` or `install:pending`. Equivalent title markers
such as “acceptance window still open” or “awaiting acceptance” and labels
such as `waiting-for-acceptance` also block recruitment. Remove the
marker when the prerequisite clears.

If the latest task reported `blocked`, clear the prerequisite and add the
label `retry-after:<job-name>:<ended_at>` using the exact name and numeric
`ended_at` from the finished job record, including any fractional seconds.
A job name alone is available before the report and cannot clear it. The
pool requires both the matching label and a readable item `updated_at`
later than the report. The six-hour cooldown and all other gates still
apply. A title edit alone or a label for a previous report cannot release
the block. The pool’s own `[pool] recruited` comments also cannot clear
the manual spawn guard.

**Harness.** All eligible priorities use the same balancing rule as spawn.
Every ticket consumes room immediately for the next pick in that fill.
Governor probes run outside the ledger lock; harness capacity is recounted
under the enqueue lock and admission is checked again at launch.
The governor, the disk floor and the host limits are the only brakes: there is no override flag
and no priority edit.

**Launch.** A recruit is an ordinary `task` queue ticket with requester `pool`,
so the existing drain launches it through claim_next, containment, the worktree,
the disk floor and the per-harness caps unchanged. It launches with the host
administrator's authority, and its queue notices go to the administrator. Each
recruit leaves one comment on its item naming the ticket, harness, tier and
trigger. A pool launch sends no queue notice (the item comment and the job's
result already report it); a dropped pool ticket wakes the administrator live.
Queue notices are live wakes, never stop events: the spawn queue is not an
agent, and as a stop event every launch read "spawn-queue stopped ...
re-dispatch spawn-queue". If account admission is busy, the job records the
refusal reason and the drain stops. Remaining tickets wait for the next drain.

**Pool metrics.** The governor exporter samples `st_eph_pool_live` from the
ledger and `st_eph_pool_target` from the current size, less the priority
slots and the recruit reserve. `st_eph_pool_priority_slots` and
`st_eph_pool_priority_slots_free` count the slots only P0 may use.
`st_eph_pool_priority_wait_max_seconds` is the longest wait of a P0 for a slot in
the last 24 hours, tickets that still wait included, and
`st_eph_pool_priority_raised` counts the raises to P0 in that time.
`st_eph_pool_enabled` is one when the pool is open and zero when paused,
draining or held by a fleet halt. It does not measure free slots or governor
admission. `st_eph_pool_recruit_enabled` reports the configured
`ephemeral.recruit` switch for ranked fills. Ready-work events can still
use an open pool when that switch is off.
The last ranked fill supplies `st_eph_pool_ready_candidates` before the pick
limit and admission, `st_eph_pool_ready_timestamp_seconds` and
`st_eph_pool_skipped{reason}`. A full queue or disk hold preserves these
samples with their original timestamp. A failed ready read clears them.
The exporter never queries the tracker. Check observation age before
interpreting a gap. `st_eph_pool_recruit_total{outcome}` counts ranked fill
attempts by outcome (full, held, unknown, queued, refused or empty).
`st_haul_ledger_unreadable_total` counts job-ledger and queue records that
stop-hook haul selection could not read an item from. Such a record holds
nothing, so a rising count is the only sign that a job may be missing its hold.

The example Prometheus rule in `examples/alerts/ephemeral-pool.yml` fires after
30 minutes with live jobs more than two below target while recruitment is
enabled and the last ready read found eligible work. It ignores ready observations
older than one hour. Missing or stale observations cannot prove a healthy
interval. Run `promtool test rules examples/alerts/ephemeral-pool.test.yml`
to check the threshold and recovery before installing the rule.

**Launch health.** `st_launch_scope_wait_total{outcome}` counts waits for a new
pane's own scope: `in_time`, `late` (more than one second) or `timeout`.
`st_launch_failures_total{reason}` counts failed job launches as `pane_scope`,
`source_unavailable`, `startup_unverified` or `other`.
`st_launch_failures_in_row{reason}` is the current row of failures with one
cause. A delivered job sets it to zero. Waiting for a free slot or for the
admission lock changes nothing. The rule in `examples/alerts/launch-health.yml`
fires at three in a row; check it with
`promtool test rules examples/alerts/launch-health.test.yml`.

**Cost.** A fill reads the ledger and the queue once, outside the lock, for
everything the pick needs (claimed items, cooling, finished work), then reads
the live jobs and the queue once more under the enqueue lock. On 12-12 the pick
re-read every record once per record inside the lock and held it 23+ minutes
over 3657 records (aegis-dj67). A test now fills over 4000 records with at
most three ledger scans, at most one of them under the lock (about 0.5 s).

## PR lifecycle events from chaski

Review-required GitHub head events disarm stale auto-merge or queue admission with exact-head read-back; publication to an existing GitHub PR disarms before pushing, and approval of the new head permits re-arming.

aegis-za4f.21. Every PR step (review a new head, fix REQUEST-CHANGES, merge at
green and approved) used to wait for the administrator to notice and spawn it
by hand; on quipu#1354 that produced a merge job before CI was green and an
approval for a stale head. Chaski's `pr-lifecycle` emitter now appends one
JSONL line per needed action, and `st agent spawn --drain-events FILE` (run by
chaski or a timer, as an administrator or lead) recruits the job:

```
{"event_id": "<sha256 of repo|pr|head|job>", "repo": "intigraph/quipu", "pr": 1354,
 "head": "<40-hex>", "job": "review|task|triage|auto-merge", "item": "<id or null>",
 "reason": "new-head-unreviewed|changes-requested|review-satisfied|ci-red|pr-old|pr-dirty|pr-blocked",
 "observed_at": "<UTC>"}
```

For a `changes-requested` task, the drain copies the validated consumer event
ID into `request_id` and records `recruit.requester` as `chaski` and
`recruit.source` as `chaski:pr-changes-requested`. Queue tickets retain these
fields through launch and retry. The authenticated actor remains in `spawned_by`.
The event selects a specific PR. Unknown peer holdings trigger the explicit
launch warning. A known holder still blocks launch at either admission check.
A matching PR and head alone cannot establish the source of an older job.

An `auto-merge` event (`review-satisfied`) is handled directly by code before
the review-round cap, under administrator/lead authority. Old append-only
`merge` events take that same path and can never construct spawn arguments.
A mode-none repository's old review event also takes the direct path.
Auto-merge and queue admission refuse a PR with the `hold` label or an
unreadable label set. The existing merge gate also retains `do-not-merge`.
A refused event remains pending for the next drain (within the normal pending
TTL, which does not count time on hold); removing the label lets that pass retry
at the same pinned head. Internal
mode-none PRs ordinarily need no review. If the merge gate specifically requires
an exact-head review (including workflow changes), the drain instead recruits
one review job pinned to that head. Replaying the event reuses the review's
idempotency ledger; review-round caps, stale-head checks and spawn refusals still
apply. A completed approval from a separate review job can also prevent a
duplicate. If the merge gate still asks for review, the drain checks for that
job on the same forge, repository, PR and head before disarming or starting
another review. A request for changes on that head disables this shortcut.
The job record alone cannot authorize a merge. The event waits for the gate
to accept the evidence, just as it waits for an already offered or settled
review. The drain prints `waiting` and writes one `review-awaited` ledger line per reason.
The wait settles nothing and does not count towards the pending expiry, and every
drain asks the merge gate again. Unknown evidence and other merge refusals do not recruit reviewers.
Workflow changes still require attended lead approval after review.
Every arm uses `--match-head-commit`. Immediately before auto-merge or a
queue jump, the drain reads labels again. A new hold or unreadable labels
stop the request, including a fallback after a refused jump.
A hold set after GitHub admitted the PR also counts. While the event is still in
the stream, the next drain finds the hold over an armed or queued head, reopens
the settled event and disarms through the same path with read-back. After the
hold is lifted, the next drain arms that head again if every gate still passes.
An arm that something else already removed, such as a hold workflow, is not
reopened under the hold; that head is armed again once it is green. Labels or an
arm state that cannot be read are UNKNOWN: nothing changes and the drain exits 2.
With a REST limit, a drain handles only some of the open PRs. Every second place
goes to a PR whose landing request can act now: a pending request on an unheld
current head, an admitted one whose arm is gone, or an arm under a hold. The
listing can show an empty arm for a queued PR, so a held, previously
admitted head also gets priority for a live queue check.
The disarm waits for a drain, so it does not replace a hold workflow or a
required hold check.

Only review/task/triage events recruit an agent. Deployment order: install this
consumer before the Chaski producer emits the new event kind.

Each unseen review/task/triage event becomes exactly
`--ephemeral --job J --item I --repo R --pr N --head H --track roadmap`, through
the same path a typed spawn takes, so the cap, the governor, authority and the
merge job's own re-verification all apply. It is a local consumer of a file,
not the signed controller `recruit_*` path.

During each drain, open PRs in repositories named in the event file are also
checked for repair work. Internal, non-draft, in-repository PRs older than 24h,
with `dirty` merge state, or with red commit statuses/check runs recruit
an ephemeral `triage` job at the observed head. `blocked` alone does not prove
a source problem: missing approval or pending required checks still follow the
ordinary review/auto-merge path. `hold` and `do-not-merge` labels
prevent admission. Discovery reads at most ten pages of 100 open PRs per repo;
a failed read or exhausted bound is reported as UNKNOWN (exit 2). Repositories
absent from the event stream are outside this discovery scope. Missing item
bindings fall back to the private job record when the PR head branch is
`wt/<job-name>` and `<root>/ephemeral/<job-name>.json` contains a nonempty item.
Existing item references from the title, body or branch retain precedence. The
fallback never writes the item to the PR. Without a match, the event stays pending;
the drain does not create competing work items. Task jobs retain the event head
in their job record, and a newer observed head supersedes the old event.

PR triage takes precedence over review and auto-merge while its job is live or
queued. It repairs the existing PR in its own worktree, merges the current base
without rewriting history, runs tests, and uses `st agent spawn --publish --head
SHA` for a verified normal fast-forward to the actual PR branch. The new head
returns to the existing lifecycle review/auto-merge path. Age alone recruits one
repair per PR, so a clean repaired head can reach review; conflicts or red checks
on a new head can recruit another repair. Event replay, launch limits and review
round caps still apply. A triage that reports `blocked` or `failed`, or ends by
timeout without a verdict, and finishes teardown may be offered again at the
same head once fresh discovery proves repair work
is still eligible. Job matching starts at the attempt’s spawning record and ends
before the next triage spawn for that PR head; admission does not close the
window, so slow launches remain eligible after teardown. Holds and UNKNOWN
discovery reads do not re-arm it. The replacement goes through ordinary admission checks; a live replacement or a
completed repair is not re-offered, including for the same failing-check set.
Each PR head gets at most three unsuccessful re-offers after its initial triage.
After the fourth unsuccessful result, fresh eligible discovery settles it with
`retry cap reached`. Changing repair reasons or failing-check sets does not
reset the cap; a new head has its own allowance.

A repair can also end and change nothing. The drain offers it **one** more time
per forge, repository, PR, head and step, for a `task` / `ci-red` fix and for a
`triage` / `pr-dirty` conflict repair that completed. Every item must hold:

- exactly one finished, fully torn-down job matches the event, and it is the
  newest; a hand-started job for the same step makes the match ambiguous;
- the record proves the job left the PR at its launch head. A task needs its end
  publication at that head. A triage needs `teardown_publication` with state
  `skipped`, which teardown records before it disposes of the checkout: the
  checkout was clean and still at the leased launch head. That says teardown
  published nothing, not that the job never pushed;
- no push, publication refusal, failed or uncertain publication, or receipt
  merge error is recorded;
- the PR is open at that head, and the required check is still red or the
  conflict still stands, read now;
- no hold, live job, queued ticket, review cap or spawn guard refuses it. A
  blocked task still holds its item for the usual window.

Anything unread or missing means no retry, so jobs that ended before
`teardown_publication` existed are never retried this way. A completed conflict
repair without a push counts as one of the head's triages, so it cannot add a
fourth re-offer. The ledger marks the extra attempt with `retry_of`; duplicate
events and restarts cannot repeat it. When the repairs are used up and the head
still needs one, the administrator gets one `repair-exhausted` event.

Policy or publication refusals are terminal at the same head, including when a
later startup delivery fails. A changed head gets a fresh allowance. A recoverable
hold can still clear through ordinary fresh discovery. Blocked repairs retain a
Git bundle and SHA for the next admission; the replacement verifies ancestry,
reuses the commit and reruns tests before publication.

Public repository prompts prohibit private identifiers in commit messages and
added comments as well as PR metadata. A `configured-tracker-id` refusal permits
one repair of the job’s own unpublished commit, followed by focused tests and
one publication retry; it never permits rewriting an existing PR commit.
Provisioning adds local Git exclusions for injected kit paths so clean-tree
validation ignores those files while tracked source changes remain visible.
Teardown separately inspects ignored `.work/` files and preserves unfinished
work beside the projection receipt.

Protected alert-triage jobs retain read-only permissions.

A superseded PR can instead be closed with
`st agent spawn --close-superseded REPLACEMENT_PR --head SHA --summary REASON`.
Only its live attended PR-triage job may do this. The guard requires the original
head and ownership to remain unchanged, honors holds, proves the replacement
merged into the same repo/base and contains the original head, posts the reason,
closes the original, and verifies closure. Uncertain replies require inspection
before any retry.

The checkout origin selects GitHub or Forgejo. The job and any configured
repository mapping must agree with that origin. Forgejo also requires a
configured API URL matching the origin host or a declared alias. The guard
checks the canonical repository on that forge and never retries on another
forge. GitHub proves containment by comparison. On Forgejo the guard follows
parents from the merged commit for up to 50 commit reads. If the evidence is
incomplete, the original stays open.

- **Idempotent on event_id.** Settled events are appended to
  `<root>/ephemeral/pr-events.jsonl` and never offered again. An `event_id`
  must match `sha256(repo|pr|head|job)` for GitHub or
  `sha256(forgejo:repo|pr|head|job)` for Forgejo. Forgejo keeps its existing
  internal ledger key across upgrades. CI triage with a failing check list
  uses its separate check-set digest. A mismatch or malformed field skips that
  line with its reason; the rest of the file still drains. The first sighting
  of a bad line exits 2 and is recorded by the sha256 of its text. Later drains
  still print it but exit clean, because an append-only file keeps the line
  forever.
- **Admitted** (settled): launched, or QUEUED over the cap. The ticket then
  carries it, as for any queued spawn.
- **Superseded** (settled): the file holds a newer head for that PR, so the
  step is stale. The new head's own events re-arm it. "Newer" means later in
  the file, so the emitter must append lines in observation order. A line
  appended out of order supersedes the newer head before it. Before each
  spawn the drain also re-reads the PR from the forge (aegis-qi22): merged
  (`pr-merged`), closed (`pr-closed`) or a head other than the event's
  (`head moved to ...`) settles the event as superseded with no spawn. A forge
  that cannot be read is noted and the event is offered as recorded.
- **Closed** (settled as `pr-closed`): the auto-merge or disarm step of a GitHub
  event found the PR closed and never merged at the event's own head, before it
  wrote anything. The REST and GraphQL reads must agree on the PR and the head,
  and show no merge, queue entry or auto-merge request. Anything less, or a
  close read only after a write, leaves the event pending. Until this existed a
  PR closed with its hold label on was read again on every drain, because time
  on hold never expires an event. A closed PR can be reopened at the same head:
  when the drain's open-PR listing shows that, it records `pr-reopened` and
  offers the event again with a new 24h clock. A new head has its own events.
- **Held** (settled, aegis-87h): a triage or fix (`task`) event never
  launches a job on a PR someone has already finished with or is working on:
  - the PR is armed for auto-merge (`auto_merge` set on the forge's PR read),
    unless the drain proves that auto-merge cannot fire at the event's head: a
    failing check the base branch requires, or a base conflict (`dirty`). See
    [Repairing an armed PR](#repairing-an-armed-pr);
  - a trusted comment (OWNER, MEMBER or COLLABORATOR) whose first line is
    `APPROVE at head <sha>` names the event's head, and no later trusted
    `REQUEST CHANGES at head <sha>` names the same head;
  - the item is `in_progress` under a crew member (a registered agent that is
    not an ephemeral job).

  The verdict must be the entire first line, exactly as written: no leading
  indent, quote marker or trailing text (a CR line ending is fine). The drain reads comments
  in order across pages. If the REST budget runs out, the event stays pending
  without consuming a launch attempt.

  The drain prints `held <event>: <reason>; no <job> job launched`, adds it to
  the `held` count in its summary line, and settles the event with the reason
  as its detail. The owner's CI RED notice is separate and still goes out. On
  2026-12-13 a ci-red triage pushed a docs commit onto armed #1332, which
  disarmed it and cancelled its CI, and five triage and fix jobs worked #1328
  while its author was revising it. A live task, triage or merge job on the
  same item holds the event too, but only until that job ends: the event is
  counted as held and left pending (exit 2), as for an older head's job. An
  unreadable comment list or item is noted on stderr and only that part of
  the check is skipped. Reviews and merges are never held.
- **Launch-failed** (settled): a spawn that made a job which then failed to
  launch counts one `launch-failure` against the event. At
  `pr_events.MAX_LAUNCH_FAILURES` (3) the event is settled `launch-failed` and
  raised once to the administrator as a `pr-event-launch-failed` event. Before
  this, bobbin#259's merge event launched 8 broken merge jobs, one per drain.
  A refusal that makes no job (governor, pool, authority) is not counted.
- **Pending** (offered again next drain, exit 2): the spawn refused (governor,
  pool, authority, a merge pin mismatch) or crashed, or the event names no item
  to report on. A refusal is not dropped: the first one is dated in the ledger.
  A task event for an item that already has a live or queued task job is
  pending too (aegis-bmu3), and it runs once that job ends.
- **Which item**: this host's job records first, then the item that the PR's own
  title or body names. If neither knows it, the drain reads what st wrote on
  the shared Seeds board (GitHub PRs only), because a job on another host keeps
  its record there and a public PR must not name its item. Two records count:
  the `Waiting for merge: <address>` comment on an item whose external reference
  is exactly the PR's address, and the result record of the job whose `wt/<job>`
  branch the PR is from, when it names this repository and branch. Each must be
  written under the name of the job it names, so a comment typed by a crew
  member binds nothing. The item is never written to the forge. If the records
  name two items, or cannot be read, the event stays pending with that reason;
  after one failed read the drain asks no more until the next drain. The daily
  item-less count includes both.
- **Already reviewed** (settled as superseded): a review event whose exact head a
  finished review job on this host has approved, for example one started by hand.
  No second review starts and an armed merge stays armed. The merge step still
  needs its own evidence.
- **Expired** (settled): still pending 24h after its first refusal
  (`pr_events.PENDING_TTL_S`). It is printed and recorded, then never offered
  again, so a permanent refusal (a pin mismatch, a closed PR) cannot hold exit 2
  forever. A new head re-arms the step. For a GitHub PR, time with the `hold` or
  `do-not-merge` label does not count. The drain reads the PR's label history
  before it expires an event; an unreadable history is UNKNOWN and expires
  nothing. Label holds on Forgejo PRs still count towards the 24h.
- **Already in flight** (settled as admitted): a live job or queued ticket
  already has this job, repo and PR, and either the exact head (merge records
  keep it) or, for head-less review and task records, a spawn or enqueue time
  at or after the event's own `spawning` intent line. This covers a drain that
  crashed after the spawn but before it settled; for review and merge jobs the
  spawn path does not refuse a duplicate itself. A job spawned before the attempt, such as a hand-spawned
  task on an older head, never matches, so it cannot settle a new head's event.
- **Capped** (settled): the PR already has `pr_events.MAX_REVIEW_ROUNDS` (3)
  reviewed heads admitted in the ledger, and the event is a review of a new
  head or a fix (`task`). On tambo#311 the drain recruited five reviews, each
  REQUEST-CHANGES with one new finding. Capping only the review was not enough:
  round 3's fix pushed a head nobody would review, so no APPROVE and no merge
  event could follow. A capped event is printed, exits 2 once, is never offered
  again, and the PR is raised to the administrator once (`pr-event-capped`). A
  failed escalation stays pending and retries on the next drain without spawning.
  Settlement follows durable escalation; retries use the same notification key. A
  capped PR does not land by itself; a human reviews, fixes or merges it. A
  merge event for an approved head is never capped. The drain counts each admitted head once.
  A separate limit stops automatic reviews and repairs after three distinct
  heads receive REQUEST-CHANGES on the item or forge PR. This includes manual
  review results and archived jobs. If the merge gate requires a review, that
  review follows the same limit. The pool skips capped items and queued
  jobs recheck the limit at admission. The result goes to the lead with the
  administrator as fallback. A manual repair remains available and receives
  the prior review summaries for the PR as untrusted data.

  After three distinct heads of the same forge PR receive change requests,
  the crew can dispatch a consolidated review of a new head. The reviewer
  checks all earlier findings together. A live or queued review reserves
  the PR across pushes during this round. A fourth challenged head ends
  crew review dispatch for this PR, even if the item changes or a caller
  requests a second opinion. The lead resolves the remaining issues directly.
  Required independent approval, active vetoes and CI still apply. An
  approved head continues through the normal landing path.
- A `merge` event whose reason is not `green-and-approved` is refused as an
  emitter bug, except `ci-green` on a Forgejo PR (a GitHub `ci-green` merge is
  refused the same way). `--dry-run` prints the spawns and settles nothing.
- Forgejo `review-satisfied` and `green-and-approved` events use native
  `pr-risk merge` with the expected head. After success or timeout the
  drain reads back the exact PR and head once. An unproved merge settles
  `landing-unknown` and requires reconciliation. Settled Forgejo events
  never enter GitHub arm reconciliation.
- **Forgejo `ci-green` landing** (no agent): the drain fetches the PR's base
  and head into the repository's shared checkout, runs `pr-risk.py classify
  --author $SHANTY_LANDING_AUTHOR` into `<ledger>/pr-risk-records/`, then `pr-risk.py
  merge <record> --diff-bound` as a dry run, and `--execute` only when that
  dry run says `ready: true` at the event's head. Tier 3 or a dry run that is
  not ready settles `landing-refused`. A failed execute gets one read-back.
  A verified merge at the pinned head settles `admitted`. In either Forgejo
  landing path, HTTP 405 with the same PR still open and explicitly unmerged
  at that head settles `landing-refused`. The next drain offers one
  `pr-blocked` triage event under the usual caps. Neither merge path retries
  that head. Ambiguous read-back settles `landing-unknown`. A missing
  checkout, an unset `SHANTY_LANDING_AUTHOR`, a foreign origin or a failed
  fetch or classify stays pending.
- **Classifier currency.** Before `classify`, and in every Forgejo landing again
  before the execute (see **Last look**), the landing step checks that the
  execution copy of `pr-risk.py`, the scripts it loads, `scripts/lib` and its
  configuration match `main` of `origin`, have no local changes, and that `main`
  was fetched in the last two hours. The commit and the age of `main` come from
  `FETCH_HEAD`, and only when it records a successful fetch of `main` from
  `origin`. After a failed fetch, or a fetch of another branch only, the answer
  is UNKNOWN until `main` is fetched again. Other commits do not matter. A package folder
  beside the script is compared as a whole. A link in the compared paths is
  refused, because git compares only the text of its target. A file that runs
  but that git does not track is refused too. The scorer comes from a second
  checkout, at the default path below the home folder that the script names. That
  checkout must pass the same checks against its own `main`, with the
  scorer's whole folder compared. If the script's environment variable names
  another file, if that checkout loads from a third one, or if a module name
  exists in both script folders, the answer is UNKNOWN. A script that loads code
  from any other path the check cannot read from the source is also not proved;
  the reason names the file and line, and landings stay paused until that script
  changes. One case is not seen: an import from a folder that a script adds to
  `sys.path` is not compared, and not refused, unless that folder is already
  compared as a whole. If any of this is
  not proved, the landing prints `held` with an UNKNOWN reason, settles nothing,
  and is offered again. The drain exits 2 with reason `classifier-currency`.
  Governor telemetry exports
  `st_forge_landing_paused_since_seconds{reason="classifier-currency"}`
  as the Unix time of the first pause across all PRs. A later live drain
  clears it to zero once currency is proved, even if the PR has closed. If that
  check itself fails, the drain reports the pause state as UNKNOWN, keeps the
  time, handles every other event and exits 2.
  Alert when the value is positive and at least two hours old.
  Jobs ask the same question with
  `python -m shantytown.classifier_currency` (exit 0 current, exit 2 UNKNOWN) and
  report the tier as UNKNOWN when it does not pass. No other copy is used.
- **Recorded reviews.** A review job that cannot post its verdict on the pull
  request still records it on the tracker. Before `classify`, and again after the
  dry run, the drain reads the `Ephemeral run result:` items of that pull request
  and the `Ephemeral review:` comments that name their head.
  - The newest result for this head is REQUEST-CHANGES or BLOCKED: the landing
    prints `held` with the evidence item. A later APPROVE of the same head lifts
    it. A job that failed without a verdict changes nothing.
  - A finished review rejected this head, but its result was never proved on the
    tracker: `held`, also after its teardown, until a recorded APPROVE of the same
    head that is newer. An APPROVE that was not recorded lifts nothing and holds
    nothing.
  - The job ledger has the only record of such a rejection, so the record is not
    archived while it can still hold a landing. Each reap reads the pull request,
    and the reviews on the tracker if it is not merged. The record is archived once
    the pull request is merged or a newer APPROVE of the same head is recorded. A
    pull request that is closed for good without a merge keeps its record hot.
    A fact that cannot be read is UNKNOWN: the record stays, and the reap names it.
    Only a forge with this landing lane keeps such records; GitHub does not.
  - A review job or ticket for this head is unfinished on this host: `held` until
    it ends.
  - A declared peer sends both kinds of row in the `pr_reviews` list of its census.
    The last readable census counts, however old. So a peer that is off holds only
    the heads whose review it had started; one without such a list holds nothing.
  - The tracker or the local job ledger cannot be read, or a rejection has no
    comment that names its head: `held` as UNKNOWN, and the drain exits 2.
  - No result and no unfinished review for this head: no objection. Results for
    other heads do not count. Whether the head needs a first review is the next
    question.

  The landing that follows a review job's own APPROVE asks the same question, also
  when its comment was posted late. The job's result is not on the tracker yet when
  it lands at once, so that APPROVE counts from the time of the landing: it lifts an
  older rejection of the head and is the review that can be required. A later
  rejection, one of unknown age, another unfinished review or an unreadable record
  stops that one try. The result names the reason, and the next event for the head
  can land it.

  Nothing is settled while held, and the next drain asks again. This needs the
  Seeds server or the files tracker; another tracker cannot list results, which
  is UNKNOWN. A review that starts on a peer after its last readable census is
  not seen.

  **A peer that stays off for days.** A review that it had started holds that head
  until the peer is back, or until the result of that same review is recorded. An
  APPROVE by another job does not end this hold. A person can end it in two ways:
  - Check the review state of the head, then merge the pull request by hand.
  - Remove the `[host.peers.<name>]` entry of that peer from this host's
    `shantytown.toml`. This host then ignores everything about that peer, not only
    its reviews. Add the entry again when the peer is back.
- **Required review.** No objection is not a review. After the recorded reviews,
  and again after the dry run, the drain asks whether this head needs an
  independent review. An APPROVE that a review job recorded on the tracker for
  exactly this head is the only proof. It must be the newest opinion on the head,
  and the job that owns the branch cannot give it. An APPROVE on the pull request
  alone, a formal forge review and a removed label prove no review here. Without that
  proof, each of these can require the review:
  - Quipu's `repo_review_mode` for the repository is not `none`. A complete
    documentation-only change is exempt, as on GitHub.
  - The head changes a file on the base branch's `.github/hold-paths.txt`. A
    repository without that file protects no path here, whatever the path is.
  - The job of the branch, or a job on this host that worked on the pull request,
    was launched or published with a hold. Its record keeps that when the label or
    the draft state was lost. The result on the tracker carries it between hosts:
    its first line ends with `launch hold: no` or with `launch hold: yes, kind KIND`,
    and its `Publication:` and `End publication:` lines show a hold set later. st
    quotes (`> `) such a line in the job's own summary, so a job cannot write one.
    Another host reads only the result of the branch's own job. The hold of a job
    that repaired another job's branch reaches it only as the label, the draft state
    or words on the work item. If the label is lost there, write the demand on the
    item.
  - The title, text, acceptance criteria or a comment of the work item asks for a
    pull request that opens with a hold, or says "only after an independent review"
    or "not merged before (without, until) an independent review". Automatic
    checkpoint comments do not count.

  **Required and not there:** no merge. The drain starts the review as it does for a
  GitHub head without one, under the usual caps, and offers the landing again.
  **UNKNOWN:** one of these could not be read, a branch named after a job has no
  record of that job, or the recorded reviews could not be read. So is a shared
  result whose lines are broken, doubled or contradict each other, and one from an
  older st that does not say whether the launch had a hold. In that older form only
  a `hold_policy` in the `End publication:` line answers it. The landing prints
  `held` with what could not be read, settles nothing, starts no review, and the
  drain exits 2. Repair that read, or let a review job approve the head. When
  everything was read and nothing requires a review, the head lands as before. An
  approve alone does not end a hold: see the next question.

  A `--dry-run` drain fetches nothing, so it cannot see protected paths, and says so.

  **Every Forgejo event that can land a head** asks about the recorded reviews and
  the required review: `ci-green`, `review-satisfied`, `green-and-approved`, and a
  `new-head-unreviewed` review event, which lands when `repo_review_mode` is `none`.
  The last three run no `classify` and no dry run. They ask before anything else
  and again right before the execute, and they fetch the base and head only when no
  recorded APPROVE proves the review.
- **Released hold.** A reviewed head is not yet a released one. Whenever a record
  shows a hold, each landing on both forges also asks whether that hold has ended,
  even if the label and the draft are gone. See
  [Reviewed is not released](#reviewed-is-not-released).
- **Last look.** Every Forgejo landing, by an event or by an APPROVE, asks all of
  this again right before it runs the execute, in this order: classifier currency,
  the recorded reviews, the pull request (a moved head, a draft, a hold label, or
  an answer without draft state or labels stops it), the required review and the
  released hold, then the pull request and the operator hold files once more. If the base moved, its new list of protected paths is fetched first.
  The holds come last because the other reads take time in which one can be set.
- **Refused landing handoff.** A `landing-refused` head with no triage job gets
  one board item in the same drain, titled `Landing decision:`, labelled
  `landing-decision` and assigned to the administrator. It carries the reason,
  the owner, the head, the ledger evidence and the options. There is one item per
  forge, repository, PR and head. An ask that already names the same PR and head,
  open or closed, is recorded instead of filing a second one. Each drain also
  hands off earlier refusals that have no item, if the PR is still open at that
  head. A failed board write or an unreadable PR makes the drain exit 2 and is
  tried again; the landing never is. The item approves nothing. A head that is held
  only because a hold in a job's record was not released gets an item too, once,
  on both forges, as soon as its label and draft are off. That landing stays on
  offer and goes on when the named action is done. If such a head is later refused
  for good, the refusal gets its own item, also when the first one is closed, and
  says which item it replaces. This needs the
  Seeds or files tracker; `--dry-run` only prints it. `landing-unknown` heads are
  not covered.
- **Operator merge holds** stop both Forgejo landing paths. A file named `ALL`
  or `forgejo-OWNER-REPO` in `~/.local/state/merge-hold/` holds every
  repository or that one. Any entry counts, including a dangling link, and an
  entry that cannot be read holds too. The drain checks before the first forge
  read and again immediately before it runs `pr-risk.py merge`, prints `held`
  and settles nothing. Time spent held does not count towards the pending
  expiry. After the hold is lifted, the next drain offers the event again and
  repeats every gate. An unreadable hold also makes the drain exit 2.

Forgejo verdict reads deduplicate overlapping comments by ID and retry a
repeated page twice at the same offset. Incomplete comments leave that PR
pending while the drain continues. REST budget exhaustion still stops the tick.

**Bad checkout refused at admission.** An explicit `--checkout` that does not
exist, is not a git checkout, or has no remote naming `--repo` (owner/name, any
host) is refused before a ticket is queued or a worktree is cut. A GitHub remote
that still uses a repo's pre-move slug (`git@github.com:scbrown/tambo.git` for
`intigraph/tambo`) is admitted: on a raw mismatch, both `--repo` and each GitHub
remote are mapped through the forge's canonical name before comparing. A forge
that cannot answer leaves the mismatch refused, and the refusal says so.

**Cancel.** `st agent spawn --stop <ticket>` moves a queued or claimed ticket to
`<root>/ephemeral/queue-removed/<ticket>.json`, rewritten as an unclaimed queued
ticket with `cancelled_at`/`cancelled_by`. Moving the file back into `queue/`
requeues it. A claimer already past its ledger write still launches its job;
stop that job by name.

**Crash semantics: exactly-once launch, never lost.** The claim marks the
ticket with the drainer's pid. The spawn reserves a slot with a `LAUNCHING`
record carrying `ticket`. It releases the ledger lock during worktree creation,
provisioning and network calls. The claimed ticket stays on disk until the
launcher settles it, because a reservation can still be withdrawn: another drain
that settled it early once left a withdrawn launch with no ticket and no record.
Before updating the reservation it checks
under the lock that the record still matches its last write. A changed
record stops admission even if it still says `LAUNCHING`. The final ledger
write, ticket settlement and card creation share one lock hold. The next claim
first recovers: a claimed ticket whose claim produced a job past `LAUNCHING` is
settled, never relaunched; one with no record whose claimer is dead (or older than
`LAUNCH_GRACE_S`) goes back to queued with its age ONCE (`MAX_RECOVERIES`); a
second dead claim drops it with its reason, so a ticket that kills its claimer
cannot block the queue or show `(launching)` forever. That last failure is also
written once as a comment on the item. Deaths before and after the reservation
share the one count. A launch that dies after
its ledger write is settled as described under "A dead launcher" above.

**What st cannot read is UNKNOWN, and is not queued again.** If a job record
written since the claim is unreadable, that record may be the launch, so the
ticket stays claimed and `--list` shows it as `UNKNOWN` with the file. An
unreadable ticket file is listed the same way. A launch that left only its
`grant.json`, with no job record and no ticket or later job on its item, is
listed as `UNKNOWN` for a day after `LAUNCH_GRACE_S`, and the reaper reports it
once to the administrator and on the item. The grant does not hold the request,
so st cannot queue it again.

**A claim that is handed back** is queued again only while it is still the
current claim. If its ticket file is missing, it is written again from the
claimant's copy, unless the ticket was cancelled, dropped or launched. A late
hand-back of a replaced claim changes nothing.

### Repairing an armed PR

Auto-merge never fires on a red required check or a base conflict. Holding
those PRs because they were armed left them with no fixer and no merge. The
drain now sets the armed hold aside, but only on evidence it reads itself:

* **Red.** A discovered triage carries the names this drain just read. For a
  `ci-red` task the drain reads the head's checks and the base branch's
  requirements. The event's optional `failing` list is a hint and never proof.
  Before this, a task's list was refused or absent, so every armed one was held.
* **Conflict.** GitHub must report `dirty`. A head that is only behind, blocked
  or pending is not a conflict, and an undecided state waits.

The proof also requires the pinned head, an open internal in-repository PR with
no draft, `hold` or `do-not-merge`, no merge-queue entry, and no live or queued
job on the PR or its item. Any of these, an unread fact, or a newer run of the
same failing check leaves the event pending. The approval, crew-claim, round
cap, pool and governor rules above are unchanged.

**Merge-queue failure.** When the queue fails one head twice, the auto-merge
cron appends one `task` / `ci-red` row with `queue_run`, the failed merge-group
run URL or `null`. Its `failing` field lists the failed jobs as `check:NAME`.
The drain keys that row on its own id,
`sha256("st.merge-queue-failure/v1\n" + event_id)`. An ordinary `ci-red` task
already settled on that head therefore cannot swallow it, and a repeated row
starts nothing. The job record keeps the run and job names as
`merge_queue_failure`, and the prompt quotes them as data. The PR's own checks
are usually green in this state, so this evidence also counts in two places.
It lifts the done-report hold for that head, and it proves an armed PR blocked
once the timeline still shows two failures at the head.

An event held only because the PR was armed can be offered again at the same
head: once for a `ci-red` task held by a version that could not read its
checks, and when discovery later finds a conflict. Other holds stay settled.

### PR state backstop events

Chaski's `chaski-pr-state-backstop` gives each stale open PR one next action.
Pass its JSONL ledger to `--drain-events` like the lifecycle file. Each line
must have exactly the producer's fields and the ID
`sha256("chaski.pr-state-backstop/v1\n<forge>:<repo>|<pr>|<head>|<class>")`.
A hold notice uses the UTC day in place of the head.

| class | becomes | proved before launch |
|---|---|---|
| `ci-red` | `task` / `ci-red` | a failing check that the base requires, or any failure where it requires none |
| `conflict-or-behind` | `triage` / `pr-dirty` | a base conflict (Forgejo: `mergeable` is false) |
| `unreviewed` | `review` / `new-head-unreviewed` | the ordinary review admission |
| `unarmed` | `auto-merge` (GitHub) or `merge` / `ci-green` (Forgejo) | the ordinary landing gate |
| `held` | one inbox message | the PR is open at that head |
| `draft-or-stale` | refused as malformed | see [Stale draft finishers](#stale-draft-finishers) |

**Job snapshot.** The backstop skips a PR or item that already has a job. It
learns that from one `chaski.live-jobs/v1` file. Run this before each backstop
tick, as the identity that runs the drain, and run the tick only if it exits 0:

```bash
st agent spawn --live-jobs /run/chaski/live-jobs.json
```

The file lists what every launching, live, ending, queued and claimed job holds,
on both forges and for every job kind: its item, each haul member, and its PR,
including one it published while running. A retained job still holds its item and
PR after its slot is released. Under `[operator] repository_aliases` a GitHub
repository is listed by both its old and new name; a rename that is not
configured there cannot be seen.

It is read once under the ledger lock, stamped with the time that read began, and
expires after five minutes. An unreadable or ambiguous active record, a missing
ledger or a bad configuration publishes `complete: false` and exits non-zero. No
job is left out silently. If the file cannot be written, the previous one is
removed. `--dry-run` prints the document instead. Chaski accepts this format from
the version that requires it; deploy this command first. The per-forge
`--draft-jobs` file is a separate contract and does not replace it.

An action takes the ledger key of the lifecycle step it repeats. The two
producers, a retry or a restart therefore launch at most one job per
repository, PR, head and step. A condition that has cleared, or an unread one,
is recorded under the action's own key, so it cannot settle a lifecycle event
that shares the head.

A **hold notice** sends one inbox message per PR and UTC day to the lead of the
item's owner, else the administrator. It starts no job and changes nothing on
the forge. The recipient is recorded before the send, so a retry reuses the
same receipt. A notice from an earlier day, or for a closed or moved PR, is
settled without a message. While today's notice stands, the drain launches no
repair for that PR: the producer knows holds the forge does not show. Later
actions for the PR in the same file end that. The `hold` and `do-not-merge`
labels are read live instead, so lifting one takes effect at once.

Install this consumer before enabling the producer. An older version reports
each line as malformed, and the producer never offers it again. To roll back,
set `enabled: false` in the backstop settings, let pending lines expire, then
revert the consumer. Keep both ledgers: they hold the replay keys.

### Offline review outcomes

See [Offline review outcomes](review-outcomes.md) for the anonymous report
and how to interpret missing evidence.

### Review churn notices

Chaski can emit a `lead` action with reason `review-churn`. The drain handles it
under the event lock before job discovery. It only sends a durable inbox notice.
It cannot launch another review, modify the PR or authorize a merge.

Install the consumer first. Use a protected JSONL outbox, the verified
administrator or lead identity for the drain, a current crew registry and an
inbox supporting `deliver_once`. Configure `SHANTY_REVIEW_CHURN` in the
deployment from reviewed ownership data. For example, the JSON value for two
separate forge namespaces could be

```json
{
  "github": {
    "repo_lanes": {"example/tools": "product"},
    "lane_leads": {"product": "maintainer"},
    "verdict_logins": ["reviewer"],
    "churn_bot_logins": ["checks[bot]"]
  },
  "forgejo": {
    "repo_lanes": {"example/tools": "internal"},
    "lane_leads": {"internal": "operator"},
    "trusted_logins": ["author", "reviewer"]
  }
}
```

Mirror each forge's routing and trust lists in the lifecycle emitter and
backstop. Enable their repository mappings only after checking the drain
with `--dry-run`. Match `skip_authors`, `skip_branch_prefixes` (default
`release-please--`), `hold_labels` and `trusted_associations` (GitHub defaults
to OWNER, MEMBER and COLLABORATOR). Forgejo requires explicit logins.
Only `verdict_logins` can supply verdicts through issue comments in a lead
notice. Only GitHub accepts comment approvals for this diagnostic. An
approval must come from someone other than the PR author (ignoring case),
name the current head and follow the last change request strictly in time.
For each comment used as a verdict, creation and update times must both
identify the same instant. Missing, malformed or conflicting times leave
the notice unclaimed for retry. Churn bots alone only count toward the
comment threshold. The drain requires
a nonblank head branch and known review states. When GitHub trust depends
on author association, an explicit `NONE` is valid evidence. Missing or
unrecognized values stop delivery before the claim, allowing a retry with
complete evidence. The recipient must match the configured lane lead and
have a lead or administrator card. No author, label, branch, item or event text selects it.

The action ID hashes `repo|pr||lead` with SHA-256, prefixing the repository
with `forgejo:` on Forgejo. This is a replay key, not authentication. The
observed head may predate a push. The drain checks the current open PR,
queue on GitHub, labels, reviews and comments again. Three distinct trusted
change requests or six trusted issue comments across heads qualify. Approval
does not erase history. Holds and vetoes remain in force during diagnosis.

Keep the `review-churn-<event_id>` files beside `pr-events.jsonl` across
restarts and ownership changes. Each records the intended destination and
notice before sending. A refusal, missing acknowledgement or unfinished
write requires attended reconciliation against the inbox using that key.
The drain exits 2 and never blindly resends. For rollback remove the
repository from both producer maps, reconcile outstanding notices and
archive pending lead lines before removing consumer configuration or code.
Retain the delivery records when restoring support.

### Stale draft finishers

Chaski's lifecycle adapter can offer one `task` per abandoned draft, with
reason `stale-draft` and a fixed finisher instruction. It does so only while
st publishes a fresh `draft_jobs` snapshot for that forge. st supplies both
halves: the snapshot command and the drain that admits these lines.

**Snapshot.** Run this command before each lifecycle tick, once per forge, as
the same identity that runs the drain:

```bash
st agent spawn --draft-jobs /run/chaski/draft-jobs.json \
  --draft-jobs-forge github --draft-jobs-outbox /var/lib/chaski/pr-lifecycle.jsonl
st agent spawn --draft-jobs /run/chaski/draft-jobs-forgejo.json \
  --draft-jobs-forge forgejo --draft-jobs-outbox /var/lib/chaski/pr-lifecycle-forgejo.jsonl
```

Each run atomically replaces the file. It lists every live and queued job.
The forge's PR is included only for jobs on that forge, while an item always
counts. It also lists ended task jobs at the head they verifiably published
(`author-ended`), and the stale-draft admissions of the rolling hour. That
count is shared by both forges. Finally it lists every draft event ID already
offered, from the drain ledger and the outbox. A failed read publishes
`complete: false`, which turns draft offers off for that tick. A missing
outbox file counts as no offers yet. `--dry-run` prints the document instead
of writing it. Point the forge's `draft_jobs` setting at its file, and enable
`stale_drafts` only after this command and the drain are installed.

**Drain.** `--drain-events` handles stale-draft lines before ordinary PR
admission, under the same event lock. The producer's text never reaches the
job: a line with any other instruction, an unknown field or an ID other than
`sha256(repo|pr|head|stale-draft)` is malformed. On Forgejo the ID uses
`forgejo:repo`. Before a launch the drain re-reads the PR and requires all of
the following:

* an open draft at exactly the offered head; a closed, merged, ready or moved
  PR settles the event as superseded;
* a trusted author who is not a bot or a skipped author, on a
  non-skipped branch of the same repository;
* no hold label, and labels readable in full (20 at most);
* a work item, from the line, the job ledger or the shared records;
* no approval at the head, armed auto-merge or crew claim;
* no live job or queued ticket on the PR or its item, of any kind;
* room in the caps: two finishers per drain and six per rolling hour.

Any other result leaves the event pending. It is offered again, and expires
after the ordinary pending window, so a lifted hold admits the same head.
Unread state is UNKNOWN and never launches. A job or ticket already carrying
the event's request ID settles it as admitted, even after that job ends, so
a crash between the spawn and the ledger write cannot produce a second
finisher. The task job gets the fixed instruction. It cannot mark the PR
ready or close it. It reports done with the finished head, or blocked with
the one-line close reason.

Trust and holds come from `SHANTY_STALE_DRAFT`, a JSON object keyed by forge
with `trusted_logins`, `trusted_associations`, `hold_labels`, `skip_authors`
and `skip_branch_prefixes`. GitHub defaults to the OWNER, MEMBER and
COLLABORATOR associations, `hold` and `release-please--`. Forgejo reports no
associations, so a Forgejo author must be listed in `trusted_logins`.
Mirror the emitter's lists. A malformed value holds every stale-draft line.

The independent PR state backstop must not finish the same drafts. Its
`pr-state-draft-or-stale` lines are refused as malformed, so only the
lifecycle action can recruit a finisher. Any job the backstop starts by
another route still makes the PR busy here. To roll back, set
`stale_drafts: false` in each emitter and let pending lines expire. Keep the
ledger, which holds the replay keys and the hourly count.

### Routing by harness and track

aegis-fye. Slice 1 drained into ANY free slot. Two routing rules now apply at
drain and at admission; both are OFF unless configured, and with neither
configured the drain order is priority, then board rank, then age.

- **Harness.** An automatic task can use either enabled harness with room.
  `[ephemeral.max_agents_by_harness]` caps each harness; a harness with no
  entry is capped by `max_agents` alone, and `max_agents` still bounds the
  host total. A spawn over its harness's cap queues like any over-cap spawn,
  so a pinned codex ticket waits while claude capacity is free (and is not taken by
  a claude ticket's slot either). A harness capped at `0` is off: its spawns
  are refused, never queued, because nothing could ever drain them.
- **Track.** Every ticket and job carries a track (`--track`, default
  `roadmap`). With `[ephemeral.track_shares]` set, the drain picks, among tickets
  of the same priority, the track furthest below its share of live jobs, then
  rank, then age. A share never passes a more urgent ticket. Shares are
  weights (normalised to their sum); a track with no entry has share 0.

`--list` shows harness and track on each live job and ticket;
`--drain --dry-run` prints the routed launch order.

Not yet: the Codex overflow trigger (aegis-za4f.14).

### Pool management

aegis-za4f.3. The administrator (or a lead) sees and manages the pool at
runtime without editing `shantytown.toml`:

```
st agent spawn --pool status        # size, live/size, paused|draining, per-harness and per-job use, queue, TTL breaches
st agent spawn --pool size 4        # runtime pool size, replacing [ephemeral] max_agents
st agent spawn --pool size config   # back to the toml cap
st agent spawn --pool priority-slots 2   # runtime count of slots only P0 may use (`config` = the toml value)
st agent spawn --pool pause         # nothing launches; fresh spawns still QUEUE (no work lost)
st agent spawn --pool drain         # nothing launches and fresh spawns are REFUSED; live jobs finish, queued tickets are held
st agent spawn --pool resume        # clear pause/drain and kick the queue
```

The state is one file, `<root>/ephemeral/pool.json`, written under the ledger
lock. A missing or unreadable file is the config's pool, so a corrupt override
can only fall back. A runtime size never switches on a host whose config says
`max_agents = 0`. `status` is a read anyone may run, like `--list`; every
change needs spawn authority. `resume`, `size` and `priority-slots` kick the queue the same way
a job end does, so there is still no poller. `pool` is a mode of `spawn`
rather than a new leaf command under `st agent`, because the command surface is pinned
(`shantytown/surface.py`).

**Priority slots.** The queue starts P0 first, but with every slot held by
ordinary work a P0 still waits until some job ends. `[ephemeral] priority_slots
= N` (default 0, off) keeps the last N slots of the pool for P0 jobs. They lie
inside `max_agents`, so the host never runs more jobs.

- Ordinary work may hold the pool size minus N slots. P0 work may hold all of
  them, and it fills the reserved slots first: with 10 slots and N = 2, two P0
  jobs and eight ordinary jobs fill the pool. A freed reserved slot stays free
  until a P0 takes it. A job of unknown priority is ordinary.
- One rule (`ephemeral.room`) counts slots for a start by hand, the queue, the
  recruiter and the free slots shown to the crew. It also applies inside each
  harness cap and each `max_concurrent`, so ordinary work cannot fill the harness
  that a P0 needs. A P0 never exceeds those two caps.
- A pool or cap below 4 keeps one slot, and a cap of 1 keeps none.
  `priority_slots` at or above `max_agents` is refused. A lower runtime size
  shrinks the reserve in the same way and ends no job.
- A reserved slot passes the pool cap only. A pause, a drain, the disk floor, host
  pressure, the governor and a harness capped at 0 hold a P0 too, and the
  refusal names which one.
- A P0 that is queued while it could start kicks the drain at once.
- Ranked recruitment can use P0-only slots for P0 items. Ready-work event
  recruitment still checks ordinary room. Both respect the explicit review reserve.
- A ticket whose item becomes P0 may use a reserved slot from then on. `--priority 0` on an
  item that is not P0 needs `--priority-reason TEXT`, and so does one whose priority
  cannot be read while slots are reserved. `--list` shows on every job and ticket who
  raised it above its item, and why. A retry takes the slot of the job it replaces, so
  it starts with that job's priority and raise.
- `--list` and `--pool status` show how many slots are reserved, how many of them
  are free, the longest wait of a P0 in the last 24 hours (time under a pause
  counts) and who raised jobs to P0 in that time. A ticket that was cancelled or
  dropped is not in these two figures.

No running job is ever stopped for a P0. To roll back, set `priority_slots = 0`,
and clear a runtime value with `--pool priority-slots config`. An st from
before this setting refuses the whole config over the unknown key, so upgrade
every host that reads the file first.

**Per-job concurrency.** `[ephemeral.limits.<job>] max_concurrent = n` caps
live jobs of one type. Over it, a spawn queues like any over-cap spawn, and
the drain skips that job's tickets while other job types launch.

**Queue TTL.** `[ephemeral] queue_ttl_minutes` (default 240, `0` = off). A
ticket queued longer than that is reported once, by the `st fleet tend` reap
sweep: a stop event to the administrator (`ephemeral-queue-ttl`) and a comment
on its item. It is marked `OVERDUE` on `--list` and **stays queued**, because a
TTL makes a stuck queue visible and never throws work away. If neither report
leg lands, the ticket stays unmarked and the next sweep tries again, so a
breach is never silent. The report also names the configured queue age limit
below, the one that does drop a ticket, or says that none is set.

**Queue age limit.** `[ephemeral] queue_age_limit_hours` (default 168, 7 days;
`0` = never). A ticket that waited that long is dropped at the next drain. Time
under a pool pause or drain does not count, and nothing is dropped for its age
while the pool is paused or draining or the disk floor holds it. Such a drop is
lost work, because nothing starts it again: the ticket is marked `lost`, and its
item gets a comment. Alert tickets keep their own limit, 24 hours without a
passing recheck.

**Scratch folders.** Jobs should keep at most two test trees in their own scratch
folder, using `git worktree add --detach` or `git clone --shared` and linking
`node_modules` read-only. Before reporting, remove only your own disposable trees.
Keep uncommitted or unpushed work, review logs and small results.

Once the job ends and its result event is delivered, the tend pass records
remaining session folders and any leftover job TMPDIR under `scratch_usage.folders`
in the job record, even with cleanup off. Each entry gives the path and allocated
bytes, with `over_500_mib` true above 500 MiB. An unreadable folder or a scan
exceeding two seconds gives `"unknown"` for bytes. If the five-second pass
has less than two seconds left, st saves completed rows in `scratch_usage_progress`
and resumes on the next pass. It writes `scratch_usage` once all scans finish.
Measurement leaves the contents untouched.

Claude Code gives each session a folder
`/tmp/claude-<uid>/s/<12 digits>/`, separate from the TMPDIR that st makes for a job.
`[ephemeral] scratch_reap` (default `"off"`) decides what happens to it once the
job has ended; `"list"` only reports, `"remove"` deletes. The tend reap pass does it,
at most 8 folders and about a minute per pass.

- Verdict `done`, `approve` or `request-changes`: the folder goes on the next pass.
- Any other verdict (`failed`, `blocked`, none): it stays two days as evidence. A job
  ended for idling has the state done and the verdict failed, so it counts here.
- Always kept: a live session, a folder in use, one that the job result names, a mount
  inside, and git work that exists nowhere else (uncommitted or untracked files, a
  stash, a commit on no remote branch, a worktree outside the folder). A check without
  an answer keeps the folder and is repeated an hour later.

The job record holds the outcome under `scratch_reap` (`scratch_list` for a listing).
Not seen: ignored files, and commits that only the reflog names. Start with `"list"`
and read the lines in the tend output. To roll back, set `"off"`.

**Validation copies.** `st` validates a commit in a clone under
`<worktree>/.work/validation-*` and removes it afterwards. A job killed midway leaves
the clone and its build output there. The job-end cleanup and the later reap passes
remove it, also when the worktree itself is kept for diagnosis or for unpushed work.
A copy in use, or a folder with any other content, stays.

**Codex runtime storage.** On each reap pass, including quiet `st fleet tend`,
st warns on stderr when the runtime filesystem reaches
`[ephemeral] runtime_warn_percent` (default 80, range 1–100). This measures
the whole filesystem that holds the control sockets. If usage cannot be measured, st reports
`usage UNKNOWN`. The reaper leaves all runtime homes and linked sessions in
place. It accepts `runtime_grace_minutes` for compatibility, but no value
enables automatic cleanup.

**Disk floor** (aegis-xa6w). `[ephemeral] disk_floor_gb` (default `0` = off) is
the free space, in GB, the filesystem worktrees land on must keep. That path is
`disk_path` when set, else the mounted worktree storage root, else the st root.
With no worktree storage configured, worktrees land beside their checkout
(`<repo>-wt`), which can be a different mount from the st root: such a host must
set `disk_path`. The governor line names the path it read, so a wrong one shows.
A worktree storage file that exists but is invalid reads `lost` (held), never
the st root's filesystem in its place.
Below the floor a fresh spawn **queues** with the reason `disk below floor: <N>G
free on <path>, floor <F>G` and the drain launches nothing; it re-reads the disk
before every claim, so a drain stops at the floor it is filling towards. A full
disk is exactly when no job ends to drain the queue, so the `st fleet tend` reap
sweep kicks the drain once space is back. A floor whose filesystem cannot be
read (`lost`) holds like `low`. `st crew --governor` prints the line
`disk ok|low|lost <free>G free/floor <F>G/<total>G on <path>` (and `disk` in
its JSON) whenever a floor is set, and nothing when none is. Rollback: set
`disk_floor_gb = 0` and run `st agent spawn --pool resume` to drain anything it
held.

**The reclaim job passes the floor.** A job sent to free space would otherwise
queue behind the very floor it is meant to lift. `st agent spawn --ephemeral
--job task --item <id> --reclaim REASON` marks the job as disk reclaim: st
records the reason in the job's and its ticket's `preflight_overrides` (key
`reclaim`), and below a `low` floor that job launches into a free slot. Only one
at a time: while a reclaim job is live or its ticket is claimed, a second one
queues with `<name> is already reclaiming disk, one at a time`, and the drain
claims no other ticket. Ordinary jobs stay queued below the floor. A `lost`
floor holds a reclaim job too: blind is held. The pool cap, the host limits and
a paused pool still apply, and a queued reclaim ticket gets a drain from the
`st fleet tend` sweep. `--reclaim` is refused to a setting-only role, like the
`--despite-*` overrides.

**Cleanup before admission.** Set `[ephemeral] cache_before_spawn = true`
(default false) with a positive `disk_floor_gb` to try cleanup before a spawn
or drain queues work and during the tend disk check. Below `cache_target_gb`
(default 30 GiB, at least the floor), one pass per six hours tries caches
oldest directory modification time first. It stops when the watched filesystem
reaches the target. The ordinary disk floor still decides admission.

The pass runs `uv cache prune`, `npm cache clean --force`, `go clean -cache`,
`brew cleanup --prune=all` (writes confined to downloads by `sandbox-exec`),
and `pip cache purge` with a 60-second limit per command. Missing tools,
unknown or busy processes, linked cache roots, other filesystems and paths
outside `tool_cache_allowed_roots` are skipped. A tool starting after the
process check may need to retry a download or rebuild its cache.
The pass has 180 seconds total, including process checks, size readings and
the notice scan; the one message of the day is sent after it. The pass replaces the shared cache sweep below, including its
temp folder steps. It logs allocated bytes before and after each cleanup and
free space to stderr. If space remains below the floor the host administrator
gets one inbox notice per day with the five largest readable home folders.
Dry runs and governor status reads do no cleanup.

**Shared tool caches.** No job owns the Go build cache, uv's cache or the temp
folders that test runs leave in the user's temp root, so neither the job-end
cleanup nor the reap sweep removed them. `[ephemeral] tool_cache_margin_gb`
(default `0` = off) clears them at a job end and in the `st fleet tend` reap sweep
while free space on the watched path is below `disk_floor_gb` plus the margin. It
runs at most once every 30 minutes, and only these steps:

| Step | Skipped while |
|---|---|
| `go clean -cache` | `go build`, `go test`, `go run`, `go install`, `go vet`, `go generate` or gopls is live |
| `uv cache prune` (never `uv cache clean`) | `uv run` or `uv sync` is live |
| folders under `pytest-of-<user>` in the temp root | pytest is live |
| folders matching `tool_cache_temp_globs` in the temp root (default: none) | pytest, `go test` or a Go test binary is live |

GOCACHE is not only `go build`'s: `go install`, `go vet`, `go generate` and gopls
read and write it too, so each of them holds the Go step. The temp root is
`getconf DARWIN_USER_TEMP_DIR` on macOS and `/tmp` elsewhere. A temp folder is
removed only when nothing in it changed in the last hour, it is not a symlink and
the current user owns it; the same holds for `pytest-of-<user>` itself, which on
Linux sits in the shared `/tmp` where anyone can plant that name.

st names no other tool's temp folders: a deployment lists its own in
`tool_cache_temp_globs` (see [adapters](adapters.md#shared-tool-cache-paths)).
`tool_cache_allowed_roots` (default empty = no limit) bounds every step: a cache
directory or temp folder whose path, links resolved, is outside every listed root
is refused and logged, not removed. On a host whose rule is to delete only under
named folders, list them here; a cache that lives elsewhere is then never touched.
`pgrep` decides what is live, and a check that gets no answer counts as live.
Each step writes its path and size before it acts, and the free space after it,
to the tend or teardown output. One pass spends at most 600 s in all, every `du`
and tool call included; once that is spent the remaining steps are skipped and the
cut is logged, so a job end never waits longer. A glob in `tool_cache_temp_globs`
may not contain `/`. Each tool downloads or rebuilds its cache on the next use. To
roll back, set the margin to `0`.

**Host CPU, disk IO and memory.** `[hostcpu] pressure_pct`, `[hostio] pressure_pct` and
`[hostmem] floor_gib` hold new work while the host is already busy. Each is off unless
set, and any one alone holds. CPU is read from the
`some` line of `/proc/pressure/cpu`, the share of time a runnable task waited for a
CPU. New work is held when either the 60 s or the 300 s average is at or above
`pressure_pct` and both are at or above `clear_pct` (default 75% of it), so one short
burst does not hold and a long hold clears once the last minute is calm.

`[hostio]` uses the same trigger and keys for `/proc/pressure/io`, the share of
time a task waited for the disk. Its numbers are its own and nothing is inherited from
`[hostcpu]`. CPU pressure does not count a task that waits for the disk, so a host can
be blocked on its disk while its CPU reading is calm.

Once disk pressure holds new work, both averages must fall strictly below
`clear_pct` to release it. Admissions and queue drains share `hostio.state` beside
`shantytown.toml`. A missing, unreadable or invalid file counts as held until a
clear reading, including on first use. If reading the locked file fails, the
drain truncates it under the lock so the next drain cannot reuse an old clear
marker. If opening, locking or truncating fails, the current check assumes a
hold but cannot guarantee that the next drain remembers it.

With the settings below, 55% on both
windows admits after a calm reading and holds after a 70%/65% reading. With
`[hostio]` off, the state file is left untouched.

```toml
[hostio]
pressure_pct = 60
clear_pct = 50
```

| Start path | While held |
|---|---|
| `--ephemeral` spawn | queues, naming the reading, the limit and what clears it |
| queue drain | launches nothing, except `apply` tickets and tickets carrying `--despite-host`; reads again before each launch |
| recruitment | reads and queues nothing |
| `--retry` | refused before the original job is touched |
| `st agent new`, `st fleet start`, `st attach` on a stopped agent | refused |
| tend respawn | held as governed, retried next pass |
| `st go` to a stopped agent | refused; a running agent is held only by the memory floor |

Never held: administrator starts, cycles and other replacements of a running agent
(the old session is already stopped), window restores, and `apply` jobs, which
cannot take an override and may be the fix.

A held queue drains on a job end and when the readings clear. Nothing announces the
second, so a drain or spawn that the host holds leaves one waiting process per store
(`shantytown/queue_wake.py`). It reads the limits every 10 s, only while the host is
the one thing that keeps a ticket waiting, then starts an ordinary drain and exits.
The drain reads the host again before each launch, so the waiter bypasses no limit.
The `st fleet tend` reap sweep replaces a waiter that is gone. `settle_seconds` in
`[hostcpu]` or `[hostio]` (default 0, at most 120) makes a drain wait that long after
the newest launch before it reads again, because a job started seconds ago is not in
the averages yet. The longer of the two applies.

For incident work, `--despite-host REASON` launches anyway. A job records the reason,
and a queued ticket keeps it. An unreadable signal admits and prints `SIGNAL LOST`.
`st agent spawn --pool status` and `st crew --governor` print each configured reading
(`host_pressure` in the JSON), and each job's record keeps the reading it was admitted
on as `host_admission`. Rollback: remove the `[hostcpu]` or `[hostio]` table.

`[ephemeral] cpu_weight` (1 to 10000, default `0` = off) sets `CPUWeight` on each job's
pane scope. The systemd default is 100, so 20 lets crew and desktop sessions win a
busy host, and an idle host still gives the job every CPU. A weight that does not read
back is reported and does not stop the job.

`[ephemeral] cpu_quota_percent` sets a separate ceiling on each new job's systemd
pane scope, even on an idle host. Use a nonnegative integer. Each 100 allows one
CPU thread's worth of time across all processes in the scope. The default `0`
leaves the quota untouched. Work outside the scope, such as containers and
separate systemd units, escapes this ceiling. Neither CPU setting applies to
crew sessions or on macOS. The job record shows each requested setting or its
failure reason. A failed set or read-back warns and lets the job continue.

Teardown that **keeps** a job's worktree because it holds work still removes the
tree's git-ignored, untracked caches (a cargo-marked `target/`, `node_modules/`
and the others in [event cleanup](event-cleanup.md); never a symlink,
never a tracked directory, never output a process still uses). The edits and
commits are the work; a cargo cache of up to 54G per tree is not. This runs
whether or not a floor is set.

The ended job's private `TMPDIR` is cleaned independently of primary or companion
worktree retention. Stashes, dirty files and retained source stay in their
worktrees; they do not retain unrelated temporary databases or test scratch.
The existing TMPDIR identity checks still refuse uncertain ownership, modes or
symlinks, and the ledger records that separate cleanup result. Save any evidence
needed after the job ends outside its disposable TMPDIR before reporting.

**Sync, then delete.** At job end, a tree whose only held work is unpushed
commits is pushed to `wt/rescue/<job>` on origin (see
[event cleanup](event-cleanup.md)). Once the remote SHA reads back and a fresh
observation shows nothing dirty, stashed or unpushed, the tree is deleted. A
push that fails or cannot be verified keeps the tree and records the rescue as
refused or UNKNOWN. Dirty files and stashes are never committed or dropped.

**Diagnosis retention.** A job that ended `failed` or `blocked` keeps its tree,
minus its caches, for 24 hours (`DIAGNOSIS_RETENTION_S`). After that window the
tree gets the same sync-then-delete rule as any other ended tree.

**Sweep and pressure reaping.** Each `st fleet tend` pass (`st agent spawn
--reap`) sweeps ended (`done`) jobs whose trees are still on disk and whose
retention has passed. It retries each tree at most once an hour and handles at
most eight trees per pass, least recently tried first, so trees that stay held
go to the back instead of taking every pass. When free space is below the floor
plus 80 GiB, the tend pass also reaps ended jobs' storage, prioritizing
trees on the pressured filesystem and then the least recently tried.
Before cleanup or archival, the controller checks each ended job against its
ledger filename. For a valid, singly linked regular file owned by the current
user, it removes legacy group and other write permissions through the open
descriptor and reports the repair. It names and skips unsafe records without
using a batch slot or touching their trees. Spawn admission still uses the
disk reading after cleanup.

A repaired mode does not prove the content. A repaired record serves for
reports and cleanup lists only. The checks on the folder itself decide whether
it goes: it must carry the job's name, be clean, be backed by a remote and be
idle. The receipt names a listed folder that is not the job's own, and the
folder stays. The scratch sweep also checks the record again, under the ledger
lock, before it removes a folder.

The record of a job that has not ended is never repaired. Stop and teardown
check its owner, mode, link count, file type and job name first. If a check
fails they stop no pane, move or remove nothing, leave the record unchanged and
print the recovery step. The reaper never ends a job because of a file that
names another job. Teardown checks the record again when it reads which folders
to remove. An administrator compares the content with the job's item, pane and
worktree, restores a regular file with one link, controller ownership and mode
0600, and repeats the stop.

Both the storage inventory and ended-job cleanup aim to restore 50 GiB
above the admission floor plus 30 GiB for a measured 29.7 GiB build burst.
For a 50 GiB floor, cleanup starts below 130 GiB and stops at 130 GiB.
Each pass reports any remaining shortfall. Eligible storage can run out,
so this does not guarantee the reserve. Full inventory pressure passes
are limited to once every ten minutes.
Under pressure it skips a tree whose last reap, within the hour, freed 0 bytes
and keeps trees with no receipt or a positive recovery eligible. Hourly and
pressure cleanup share a limit of 16 attempts and 60 seconds per pass.
Below the floor, a spawn and each drain claim do the same; above it they skip
the reap entirely. Build output goes,
synced trees are removed, trees holding unsynced work stay, and a tree inside
its diagnosis window keeps everything except its caches. Pressure reaping
never touches a live job. Each
reap appends `{at, trigger, bytes, removed}` to the job's `reaps` ledger entry.
A reap that frees bytes also posts a `[workspace reap]` comment on the job's
item. Posting is best effort and never blocks a spawn.
`st_eph_worktrees{state="live|retained|held"}` counts job trees on disk.
`held` counts ended trees past their window that are still kept, and it should
read zero.

The reap sweep also inventories job worktree directories under configured storage
roots, including orphans with no ledger record. It retains live jobs, panes,
processes, source edits, unknown files and uncertain Git or process state.
Repository-wide stashes retain the tree unless every stash is proven kit-only
and HEAD is contained in a freshly fetched origin ref. Every stash index and
worktree delta must change only instruction tooling blocks; stashed untracked
files need exact projection fingerprints (mutable runtime ledgers excepted).
Before removal, the reaper exports every stash, including older reflog entries,
to a private standalone Git bundle under `retained-stashes/` in crew state. It
verifies the SHA-256 receipt and restores the bundle into an empty repository
with a full Git object check. Export or verification failure keeps the tree.
It never drops, pops or rewrites the repository-wide stash refs.
Provisioning receipts and legacy kit digests prove projected files; instruction
edits must stay inside the tooling block, and `.bobbin/` and `.work/` are accepted
runtime kit. Commits must be reachable from a fetched origin ref or have every
patch represented on the default branch. An eligible tree is renamed away, followed by
`git worktree prune`, and its files go later
([Files of ended jobs go later](event-cleanup.md#files-of-ended-jobs-go-later)). A tree
with no ledger record that has submodules stays. Each candidate reports removal or its
retention reason; `--reap -n` previews without removing trees.

## Configuration

```toml
[ephemeral]
max_agents = 2              # live ephemeral agents per host; 0 disables spawning
# lifetime_minutes = 60     # optional global override, 0 uses the controller ceiling
# max_lifetime_minutes = 360 # integer from 1 through 360
max_turns = 40              # Stop-hook turns before the budget ends the job; 0 = unlimited
max_context_k = 300         # pool default in thousands of tokens
# max_context_k_override = {claude = 800}  # optional task ceilings by harness
merge_spacing_minutes = 10  # minimum gap between merge jobs on one repo
queue_jump_label = "critical-path"  # empty disables label eligibility
queue_jump_priority = 0             # empty string disables priority eligibility
unattended = false          # keep approval prompts; omission inherits the administrator card
require_verified_identity = false # opt in after protected UID migration
unattended_uid_ready = false # unattended gate: OFF until distinct job UID isolation is verified
recruitment_launch_ready = false # separate signed-controller gate; no runtime wiring
review_handoff = false      # a finished task job asks for the review of its held draft
# [ephemeral.apply] attended = false # apply jobs under this account; see "Attended apply jobs"
queue_ttl_minutes = 240     # report a ticket queued this long, once; it stays queued; 0 = off (aegis-za4f.3)
queue_age_limit_hours = 168 # drop a ticket that waited this long as lost work, pauses not counted; 0 = never
priority_slots = 0          # the last N of max_agents take only P0 jobs; must be below max_agents; 0 = off
stranded_grace_minutes = 30 # an ended start ticket nothing replaced is STRANDED only after this long; 0 = at once
scratch_parent = ""
scratch_jobs = 0
scratch_min_free_gb = 0
scratch_reap = "off"        # Claude Code scratch folder of an ended job: off, list or remove
part_label = ""             # label for an item whose job ended with `part`, so a merge leaves it open; "" = off
disk_floor_gb = 0           # free GB to keep on the worktree filesystem; below it spawns queue; 0 = off (aegis-xa6w)
                            # rollback: disk_floor_gb = 0, then `st agent spawn --pool resume`
disk_path = ""              # absolute path to watch; "" = worktree storage root, else the st root
                            # (set it when worktrees land beside checkouts on another mount)
tool_cache_margin_gb = 0    # below disk_floor_gb + this, clear go/uv caches and old test temp; 0 = off
tool_cache_temp_globs = []  # temp-root globs of other tools' test folders the pass may remove; [] = none
tool_cache_allowed_roots = []  # absolute roots; a resolved cache path outside them is refused; [] = no limit
test_workers = 0            # cap below each job's share of max(1, cores // max_agents) test workers; 0 = share only

# Signed review verdicts (aegis-c01c.7). All empty = off.
verdict_graph = ""          # registered Quipu graph IRI the records go into
verdict_signer = ""         # verifier key id; default st-review.<host>
verdict_key = ""            # default $XDG_STATE_HOME/shantytown/verdict-signer.pk8
review_only = false         # true: this host reviews but never lands (see "Review-only hosts")
# [ephemeral.spawn_roles]    # roles that may queue jobs; see "Who may queue a job"
# [ephemeral.ssh_gates]      # read gates on other hosts; see "Other hosts"
lane_release = []           # e.g. ["chaski-github-work", "--config", "/etc/chaski/github-routing.yaml"]

[ephemeral.harness_by_job]     # all four break ties in favor of Codex by default
review = "codex"

# The model each harness's jobs run and declare (aegis-jsp0). Unset = none.
[ephemeral.model_by_harness]
claude = "claude-opus-5-5"

# Per-harness slot caps (aegis-fye). Unset = max_agents for that harness; 0 = off.
[ephemeral.max_agents_by_harness]
codex = 1

# Queue drain shares per track (aegis-fye). OFF unless this table exists. The
# quarter plan's split (ephemeral.SUGGESTED_TRACK_SHARES):
[ephemeral.track_shares]
ops = 20
short-term = 15
roadmap = 50
backlog = 15

# Per-job-type bounds (aegis-za4f). A job type without an entry keeps the
# global lifetime_minutes / max_turns above.
[ephemeral.limits.task]
lifetime_minutes = 90
max_turns = 40
max_concurrent = 1          # live task jobs at once; over it, spawns queue (aegis-za4f.3)
```

### Attended Codex task jobs

A task job edits source, so it needs more than a review's sandbox:

- **Worktree.** `--repo owner/name` (with `--checkout <path>` for a
  non-default clone) cuts the job's worktree from that checkout. A task job
  whose named repo resolves no local checkout is refused; it never falls back
  to a scratch dir. A task job with no `--repo` at all, including one given
  only `--checkout`, is refused before any request is built, so over cap no
  repo-less ticket is queued either: eph-task-9a5fba, 72e750 and 2g7f each got
  a scratch dir and spent their whole slot discovering they had no source
  (aegis-za4f.15).
- **Sandbox.** The job card is not `dangerous`, so local Codex keeps
  `workspace-write`. That alone has no DNS (no tracker or Quipu), a read-only
  Quipu read-budget ledger and a read-only git common dir. The spawner writes
  `st-job-sandbox.json` into the job's runtime home. Local Codex starts
  with `network_access=true` and writable roots for the read-budget ledger,
  the source checkout’s git common and worktree directories, declared scratch
  paths. Plate capacity is advisory and needs no lock or sandbox write grant.
  It never gets
  `danger-full-access`. A tampered file refuses the launch.
- **ssh and git.** Codex's Linux sandbox is bubblewrap in a user namespace that
  maps only the job's uid, so root-owned files read as uid 65534 inside it.
  ssh then refuses `/etc/ssh/ssh_config.d/*` ("Bad owner or permissions"), and
  every codex task job's `git push` failed (aegis-cxy). Codex refuses the
  Landlock-only mode for a restricted filesystem, so the uid view cannot
  change. Source jobs with a workspace get an owner-only SSH config and wrapper
  under `.work/job-env/ssh/`. Tool-shell `PATH` starts with its `bin/` and
  `GIT_SSH_COMMAND` selects its config with `ssh -F <absolute path>`. This covers
  direct SSH and git, bypassing the system configuration. The controller copies
  `~/.ssh/config` and recursively copies user Include files, omitting Includes
  of `/etc/ssh/ssh_config` and `/etc/ssh/ssh_config.d/*`. Relative Includes still
  resolve under `~/.ssh`; Include cycles and unsupported `%`/`$` expansions
  refuse launch. With no user config it writes an empty one. Private keys are
  never copied; identity and known-hosts paths keep their normal meaning, and
  host-key checking settings are preserved (the default remains `ask`). Jobs
  without a workspace retain the existing user-config Git override. The job
  pushes its own branch; st never pushes for it.

  After installing, verify in a newly launched job with
  `sh -c 'ssh -vvG <host>'` (a bare `ssh` is refused by the job's rules, see
  [Other hosts](#other-hosts)): configuration diagnostics should name the job
  config and no system includes. Then run `git ls-remote origin`; exit 0 is live
  acceptance. A parse-only regression does not prove network
  authentication. Removing the source change and refreshing launchers restores
  the previous behavior for new jobs; host configuration is never modified.
- **git.** Task jobs may run git on their own branch. Pushing main/master,
  force pushes, branch deletion, reset, rebase, and `gh pr merge`/`gh api` are
  exec-policy `forbidden`. Branch protection on the forge stays the boundary
  for main.
- **PR reads.** Attended source jobs bound to an existing PR may run
  `st agent spawn --read pr|pr-comments|reviews` or
  `st agent spawn --read commit --read-id <full-current-PR-head-SHA>`.
  Discover CI runs and job IDs with `st agent spawn --read ci-runs --read-id <full-current-head-SHA>`.
  On GitHub each run carries its `workflow_id`; a cancelled run with a newer run of the
  same workflow on the same head is marked `superseded_by` that run and listed in
  `superseded_run_ids`, never in `blocking_run_ids`, whatever state the newer run is in.
  Only a completed, non-green run that nothing superseded is blocking. The same rule
  reaches each check: every job of a superseded run is marked `superseded_by` and
  listed in `superseded_job_ids`, whatever its own conclusion, FAILURE included (an
  aggregate job in a cancelled run can conclude FAILURE). Other jobs are in
  `blocking_job_ids` (completed, not green) or `pending_job_ids`. `ci_state` sums the
  head: `red` if any run or job blocks, else `pending` while a run is unfinished, a
  job is pending or no run exists, else `green`. GitHub review jobs may run this one
  read, and their CI step judges CI from it rather than `gh pr checks`, which lists
  the checks of superseded runs too.
  The separate `hold` field follows the newest `hold-gate` job on this head
  from `.github/workflows/hold-gate.yml` with a positive numeric workflow ID.
  A same-named job with another or unknown workflow counts as ordinary CI.
  Failure means `held`, success means `released`, and a missing, unfinished or
  inconclusive gate means `unknown`. Removing a label alone leaves the last
  failure in force until the gate runs again. A gate failure and its workflow
  failure do not turn CI red. Other failed checks still block, and a gate alone
  cannot prove CI green.
  For Forgejo, `ci-runs` returns the combined commit status after verifying the
  current PR head. `ci-run` looks up the numeric global run ID in the
  repository's head-SHA-filtered run list (up to three pages of 50 runs).
  Internal push runs and PR runs are admitted only with matching repository,
  commit and non-fork evidence. `ci-log` takes a numeric task ID, verifies its
  head and repository run number, and resolves that run through the same lookup.
  Task discovery scans up to 100 pages of 50 tasks, sharing the 4 MiB metadata
  budget and 1 MiB response bound. Exhausted bounds remain UNKNOWN; run job lists
  with observed matches may return `complete: false`. Both reads recheck the PR
  head before returning; logs require the declared controller log reader.
  Publication reads
  Forgejo repository `private` and `internal` flags and requires explicit boolean
  values and matching repository identity before applying public metadata checks.
  This GitHub read requires the job's own PR and current head, returns metadata only,
  and rechecks the head before returning. It reads up to three pages of 100 runs and
  up to three pages of 100 jobs per run, requiring complete, stable totals and unique IDs.
  Each response has a 15-second deadline and a 1 MiB transport bound; all discovery
  metadata, including both PR checks, shares a 4 MiB budget. Run and job responses
  are projected by the transport to metadata and binding fields before stdout
  capture; verbose step data does not consume that budget. When discovery finds
  more than 50 jobs, it retains every failing or pending job and omits completed
  successful jobs. Such results include `truncated` and `omitted_successful_jobs`;
  `complete` is false when any jobs were omitted. Small results retain their
  existing shape and include successful jobs.
  HTTP 5xx, 429 and identifiable connection resets retry up to three attempts
  with 1- and 3-second backoffs inside the same deadline. Other HTTP 4xx fail
  immediately. Failed bodies are discarded rather than admitted to the budget.
  Transport refusals name the request class and HTTP status (or UNKNOWN).
  Stderr capture retains at most 2 KiB and exposes only classified diagnostics,
  keeping arbitrary stderr, tokens and credentialed URLs out of refusals.
  Incomplete pages, exceeded bounds and unproved bindings yield UNKNOWN; no logs
  or general API access are granted. Foreign forge records are refused.
  For a CI job, use `st agent spawn --read ci-log --read-id <numeric-job-id>`.
  The controller builds explicit GET requests from the live job record, with
  no caller-supplied repository, API path, method, body or transport flags.
  Log reads verify the CI job and run IDs, repository and current head SHA
  before requesting logs. GitHub runs must either name the bound PR or be push
  runs with an explicitly empty PR association list and the exact current PR
  head branch. A matching SHA on another branch is insufficient. Forks and
  unrelated commits/runs are refused. Comments and reviews return one API page per invocation.
  Main-red task jobs with a validated producer event may read `ci-runs`, `ci-run`,
  `ci-log` and `commit` for their recorded red head, even after the branch moves.
  Discovery requests push runs and retains only runs proving the recorded repository,
  head repository, head SHA, branch and push event, with the same bounds above.
  Individual run and log reads require those proofs too; logs also require the job's
  head SHA. PR reads are refused because a main-red binding has no PR.
  Direct `gh api` stays forbidden; these reads do not grant writes or pushes.
  Task jobs can fetch and show their own PR head with their existing git access.
- **Own item.** The prompt tells the job to `st work item show <item>`, so the
  rules allow exactly that command for the job's own item id, a literal token.
  Another item, a wildcard, and update/comment/close still need approval.
- **Kit.** A task job whose JobSpec resolves no MCP servers is refused at
  launch, so it cannot run without Quipu or code search.

`require_verified_identity` defaults to false while hosts migrate. In this
compatibility mode, an administrator's environment identity or a human shell
can manage jobs, and report/merge retain the existing workspace/ancestry and
matching environment checks. A job in its workspace or process tree remains
unable to manage other jobs even after clearing its environment identity.
This mode retains the session-detachment limitation of the old guards.

After the host has protected UID bindings, set `require_verified_identity = true`.
Then spawn, retry, stop/reap (including merge-lane release), report and merge
require the protected identity described in
[agent identity migration](agent-identity-migration.md). Environment and
anonymous fallbacks are refused. Report/merge require the authenticated job's
own identity, independent of cwd/ancestry. Read-only `--list` remains available.
An existing policy's authentication errors still fail closed in either mode;
this setting does not bypass a broken or mismatching protected binding.

The `unattended_uid_ready` flag is an operator readiness declaration, not a UID
installer or proof of isolation. Keep it false pending the distinct-job-UID
migration decision and verification. `unattended = true` or an inherited
dangerous administrator card alone cannot enable unattended jobs. Gate refusal
happens before a retry ends the old job or writes a new ledger/card/worktree.
This change creates no users and changes no system policy or host configuration.
The trusted code-side tend reaper can still finish expired jobs.

## Signed verdicts (one GitHub account)

Every crew PR and every review comes from one shared GitHub account, so a
non-author GitHub APPROVE never exists. The approval lives in Quipu instead,
as the record chaski #49 routes on (`shantytown/gate_verdict.py`):

- **Review job.** `st agent spawn --report --verdict approve|request-changes
  --head SHA --evidence URL` (the process must be the review job) writes an
  `aegis:GateApproval`: `aboutGitHubEntity` (the PR node `aegis:github.<node_id>`),
  `commitSha`, `outcome` (approve / changes), `by` (the job's agent name),
  `recordedAt`, `authorAgent` (from the PR's `authoredByAgent` fact),
  `evidence`, `evidenceHash`. Beside it goes an `aegis:Verdict` whose
  `targetRef` is that record, signed with quipu's v1 verdict signature
  (ed25519 over `v1|predicate|target|outcome|evidence_hash|tier|verifier`,
  quipu `src/signing.rs`). The evidence hash covers every GateApproval field,
  so an edit after signing voids it. After an acknowledged write, the report
  reads the exact record through the merge reader's graph, pinned keys and
  server verification. An unregistered signer, failed read-back or unknown
  author is reported alongside the record ID; an acknowledged write is
  preserved, and the report does not claim merge acceptance. Neither reporting
  nor merging enrolls a signer or relaxes trust on failure.
- **Merge gate.** `st agent spawn --merge` reads the records on exactly the
  head, from the ONE configured `verdict_graph` (never any named graph), and
  recomputes each evidence hash. An approval counts only if its signature
  verifies under a key pinned in `/etc/shantytown/verdict-signers.json`
  (root-owned, not writable by others; `{"version": 1, "signers": {"<signer
  id>": "<public key hex>"}}`), the signer id is not an agent of the PR, AND
  Quipu's `POST /verdict/verify` with the stored verdict's IRI says `trusted`.
  Quipu alone is not enough: any agent can currently write a
  `VerifierRegistration` and enroll its own key. Then
  chaski's rules: a verdict by the PR's author agent never counts, each other
  agent's latest word counts, any `changes` blocks unless a trusted approval
  of the same head was recorded after it (each review job signs under its own
  name, so a re-review never replaced the first job's word; a tie keeps the
  veto, and `SHANTY_VERDICT_APPROVAL_SUPERSEDES=off` restores "every veto
  blocks"), an unknown author agent
  approves nothing. Untrusted approvals are ignored; valid non-author change
  requests still block regardless of signer trust. A Quipu read
  failure is "not approved".
  Each verify peaks near a gigabyte on the Quipu server, so at most one
  `POST /verdict/verify` is in flight per host across every st process: a
  `flock` on `verdict-verify.lock` under `$XDG_STATE_HOME/shantytown`
  (default `~/.local/state/shantytown`). A waiter gives up after 120 seconds and
  that verify is "not approved", never skipped. Within one process, a
  byte-identical verify already in flight waits for that answer instead of
  asking again; no answer is ever shared through a file, so nothing on disk can
  stand in for Quipu's trust answer. Each verify appends
  `waiters`, `wait_ms` and `outcome` (`verified`, `coalesced`, `failed`,
  `timeout`) to `verdict-verify.jsonl` in the same directory, and a contended
  one also prints that line to stderr.
- **Merge job.** It merges only the head its item pins. When it ends without
  merging, its lane frees at once (spacing counts merges only) and, if
  `lane_release` is set, st calls chaski's `lane release` with the request id.
- **Preflight refusals.** `st repo pr` preflight ignores st's own kit in the
  worktree. When it refuses, it names the category in parentheses (for example
  `tracked or staged change` or `untracked path outside st's kit`), never the
  path. In a repository that tracks no `AGENTS.md` or `CLAUDE.md`, provisioning
  creates them holding only st's tooling block. Preflight and the ending
  checkpoint treat those untracked files as kit: they are never committed, a
  DONE ending still opens its PR at the tested head, and the result names them
  as left uncommitted. An untracked instruction file with any other text, an
  empty one or a symlink still refuses.
- **Authorship.** `st repo pr --create` records `<PR> aegis:authoredByAgent
  "<agent>"` so chaski and the gate can tell author from reviewer. When a task
  job's DONE ending opens its PR, the controller records the same fact for that
  job. Both paths read back the author from the configured verdict graph and
  store the result in the publication receipt. With no graph configured, the
  note names the configuration root. GitHub PRs are keyed by their node ID;
  Forgejo returns none, so a Forgejo PR is keyed by forge, repository and
  number. A GitHub reply without a node ID, a write failure or an
  unverified author leaves the PR open. The job prints an error and warns in
  its ending summary that auto-merge will refuse. Transport errors report
  the failed step and HTTP status when available. The summary replaces
  oversized or nonprintable failure notes with a generic warning.

The signer is st on the host, not the agent: ephemeral agents get a new name
per spawn, so no human could register theirs. Key custody is quipu's v1
posture (a 0600 host file, generated on first use, untrusted until
registered), and the agent's Unix user can read it, the same residual gap as
its gh credentials.

**Enabling (not done here).** Register a committed graph for the records
and set `verdict_graph`. Run one review to generate the key, then have a human
pin its public key with sudo in `/etc/shantytown/verdict-signers.json`.
`st agent spawn --pool status` reconciles validated operator pins into missing
`aegis:VerifierRegistration` nodes in ROOT through the governed write path and
verifies read-back (`aegis:verifier` = signer id, `aegis:publicKey` = public
key, `aegis:attests "github-pr-gate-approval"`). Existing conflicting keys or
registrations lacking that attestation require operator action; st never
rotates them automatically. `--dry-run` reads and prints the proposed registration.
A failed write or unproved read-back returns exit 2. Registration does not
establish trust: trust-root endorsement remains a separate human-only action,
and st never writes `trustTier` or a registry amendment. Set `lane_release`
when chaski's receiver runs.

### Review-only hosts

Some hosts review pull requests but have no verdict graph and no writer token.
A review job on such a host still counts as the one independent review, and
another host lands the pull request. Declare this with
`[ephemeral] review_only = true` and leave `verdict_graph` empty. The two
settings exclude each other, and the config refuses both at once.

On a review-only host, an APPROVE report:

- ends with the verdict APPROVE and adds the line *Landing is done on the
  landing host; no auto-merge from here.* to the result and to the PR's
  verdict comment;
- writes no signed verdict record and never arms auto-merge or lands, on
  GitHub or Forgejo. The private summary says that no signed record was
  written because the host is review-only;
- records the landing state as `elsewhere` in the job record and sends the
  result to a lead, who passes it to the landing host.

The approval does not reach the landing host's gate by itself. That gate counts
a forge review by a non-author or a trusted signed verdict from its own
`verdict_graph`. The review-only host writes neither, and its verdict comment
can block a merge but never approve one. In a repository that requires a review,
lifting a hold therefore arms nothing until the landing host has such a verdict
for the current head.

Without the declaration, an empty `verdict_graph` still counts as a possible
misconfiguration. The report still says `verdict record not written:
[ephemeral] verdict_graph is unset` and, when the arm refuses, `auto-merge
unproved (...)`, so a value that is missing by accident never goes unnoticed.

## One Shuttle run per job (aegis-za4f.19.1)

Every job is one Shuttle workflow run, named after the job (`eph-task-…`).
`shantytown/job_runs.py` holds the definitions and the lifecycle:

- **start** on delivery or terminal launch failure (`st-ephemeral-task-v1`, or
  `st-ephemeral-review-v1` for a review job), in state `spawned`;
- **claim** when the job's prompt is delivered (`mark_live`);
- **end** on the recorded result: a task that reports `done`/`merged` walks
  `work -> report`; a review walks its verdict (`approve -> report`,
  `request-changes`, `reject`); anything else, or a job that never claimed,
  is `fail`. `open-pr` (task) and `enqueue` (review) are legal edges no st
  path takes yet: nothing reports them to st, and the run never claims a step
  on the job's say-so.

Illegal steps are refused in st before any signer is asked, and again by
shuttle. The run is recorded on the ledger as `shuttle_run` (definition,
state, steps, signer, last error). Ordinary ledger updates preserve the persisted
run; only the serialized run helpers replace it, so stale spawn or teardown
snapshots cannot erase a run or regress its signed steps. A report stores each
ending step as soon as shuttle signs it, and teardown ends the run again on the
recorded result after the pane is gone: a report killed mid-ending used to leave
the ledger at `claimed` while shuttle had already signed `work`. Before ending,
st adopts shuttle's own `status` when the ledger lags it (`resynced_from` names
the state it caught up from), so a step shuttle already holds is never re-signed.
Recording never blocks a job: a host with no
`shuttle`, no administrator, or a refused step still launches, reports and
tears down, and the entry says why it has no run. That holds for ANY failure,
not only a refusal: a run operation that raises anything (an unwritable
TMPDIR, a run lock it cannot open, a stale definition) records the error on
`shuttle_run` and returns, so `--report` still notifies and tears down.

The generated worker prompt scopes deployment preflight to the action. Source-only
edit/test/PR work does not require a per-job Shuttle key: the worker states
`SKIPPED: per-job Shuttle key check (source-only work)` and continues. An advisory
`shuttle_run` error is recorded rather than becoming a source-publication gate.
Outside the dedicated scoped apply job, a deployment still requires its signing key; a missing key remains
MISSING and the action is refused. Source jobs cannot perform those actions
until the separate signing broker exists. This does not authorize key generation,
injection, borrowing another identity, or bypassing a publication gate.

**Signing modes.** The default `shuttle` mode uses the administrator's
existing registered key through the CLI with `--require-existing-keys`.
Its signature identifies that administrator. Same-UID jobs can potentially
read the administrator's key.

Set `SHANTY_JOB_RUNS=broker` on the controller to use `shuttle-signer serve`
under a separate UID. The controller needs create and destroy access. Set
`SHUTTLE_SIGNER_SOCKET` consistently across spawn, report and reap if the
socket differs from `/run/shuttle-signer/signer.sock`. Set `SHANTY_JOB_BROKER_MAX_TTL` on all controllers
that spawn jobs or drain tickets. It defaults to 21600 seconds (six hours).
Use positive whole seconds at or below the service's `--max-ttl`. The broker
does not advertise this limit. Invalid values refuse broker job planning.

At launch, st caps the effective lifetime after profile, global, job and
repository overrides. Shorter limits still win and zero takes the lower of
the broker and controller ceilings. The ledger deadline and capability expiry both count
from reservation, including startup time. Stop hooks and reap enforce that
deadline. Changing the setting does not extend existing runs. A refusal stays on the
ledger and never selects a crew key. The job token cannot sign a separate
PR workflow, so this mode disables shared PR signing.

At run start the controller sends the resolved definition, legal steps, run
IRI, job, spawner, item and deadline. Task verifiers use the job name. Other
kinds keep the kind in the suffix, for example `eph-task-review-abc123`. A plain
name such as `raptor-3f9a1c` signs as `eph-task-raptor-3f9a1c-plain`, because the
broker signs only for `eph-task-*` and no other job may get the same verifier.
Such a verifier is not a job name: find the job by the registration's `job` field.
The controller registers the public key and linkage in
`shuttle_run.registration`. The job's signing code reads only a bearer token
from the private `ephemeral/.<name>.cap` file (0600). Keep this directory
out of artifacts. File permissions cannot isolate jobs sharing a UID.
Possession of a token permits legal steps on its one run until expiry or
destruction. Teardown destroys it and removes the file. An unconfirmed
destroy leaves evidence and the token for cleanup. The broker enforces expiry.

`BrokerSigner.verify` checks the recorded `signed` transitions against
the local registration and workflow, including after teardown. This is local
verification. The broker API has no signed start, history replay or export
operation. Lost replies can leave the ledger behind. The registration does
not enroll a key in a shared identity graph or authorize deployment. The
CLI export, status recovery and signed-start observation described here
apply to the default mode.

**Bounds.** Each shuttle call has a 10s timeout, and one run operation (start,
one step, or the ending) has 20s in total. A hung shuttle therefore costs
`--report` at most 20s, and the ending is recorded as refused. One job's run
operations hold a per-job run lock (`.run-<name>.lock`) from the read through
the store, so a claim racing a timeout's ending cannot drop a signed step. Teardown removes the lock file.
The host ledger lock is never held across a shuttle call.

**Verification reads the exported graph, not the local log.** st records the
run in Shuttle's local log; `shuttle export` drains that log into Quipu's
window graphs, and `shuttle verify <job-name>` checks the start and every
transition from the graph alone. st does not export. A run that was recorded
but never exported fails verify with "needs exactly one exported start time",
so that error means the host's drain has not reached the run, not that the run
is unsigned. Measured 2026-12-18: one host's drain had stopped at an unsigned
start record written before Shuttle signed starts, and no later run had been
exported. `tests/test_job_run_export.py` runs the real `shuttle export` and
`shuttle verify` on a job run against a localhost Quipu stand-in
(`tests/offline_quipu.py`), shows it verifying, and shows a run that was never
exported, or whose signer key is not the one registered, failing.

`SHANTY_JOB_RUNS=none` turns runs off. It is the negative control, and the
test suite runs with it so that no test appends to the operator's shuttle log.

## Known limits

- **One GitHub identity.** A non-author GitHub APPROVE can never exist, so the approval comes from a signed Quipu verdict record (above). Until verdict records are enabled and the signer is registered, merge jobs report `blocked`. That is the safe outcome.
- **OS isolation remains a prerequisite for unattended jobs.** Compatibility mode retains environment/ancestry restrictions and their detachment limitation. Opt-in verified identity survives session detachment. Shared Unix UIDs are not isolation; unattended launches stay gated until the separately governed distinct-UID setup is verified.
- **Shared settings.** A spawn never rewrites the shared role settings files. Only crew launches repair the StopFailure hook there. One exception: when the job's harness has *no* role file yet, spawn emits it, using the same emitter and provisioning as `st fleet roles set`. This happens, for example, on the first `--harness agy` or `--harness opencode` job in a store where no crew card runs that harness. Without it, every job on that harness refused with "could not materialize settings" (aegis-j550). An existing file is never touched.
- **Slim task prompt on opencode.** A `task` job on `--harness opencode` (a local model) gets a short prompt: the item text st read at spawn, the bounded task, one line to commit on its own branch and open a PR with `st repo pr` if the task changes code, and the one report command. It carries no Quipu context block and says the crew startup steps (process rules, plates, inbox, `st anchor`, `st-context`, `sd`, the startup instructions in AGENTS.md/CLAUDE.md) do not apply. Measured on alpha 2026-11-28: gemma4:12b-32k given the full job prompt made real tool calls but spent its whole deadline writing its own SPARQL to read crew rules and never ran its two-command task (aegis-j550). Every other job and harness keeps the full prompt. The worktree's instruction files are unchanged.
- **Job tool profiles on agy and opencode.** A bound JobSpec (`[ephemeral.jobs.<job>]`) is enforced for claude, codex, agy and opencode (`job_tools.prepare_settings`). An agy job gets its own canonical file (`settings/agy/job-<name>/settings.json`); its PreToolUse gate runs inside agy's hook adapter on every MCP call, and its workspace MCP kit is replaced by exactly the selected servers. The folder-trust guard admits the agy files st writes into the job worktree (`.agents/hooks.json`, `.agents/mcp_config.json`, and `.claude/settings.local.json` for a task job) only by the exact sha256 st recorded when it wrote each one; anything else at those paths refuses. An opencode job gets its own config (`settings/opencode/job-<name>/opencode.json`): `mcp` holds only the selected servers, read from the workspace `.mcp.json` that provisioning wrote for that job (never from the shared role file, which provisioning leaves untouched for a profiled job; the pre-flight compose, before provisioning, gets an empty kit), its `permission` is `{"*": "allow"}` because nobody answers an ask in a job pane (the shared role file keeps `ask`), the bridge plugin knows exactly those names, and the gate runs in the bridge before each tool. An opencode job refuses if any other opencode config (global, or the workspace) declares `mcp`: a server named there would keep a raw tool name the gate never matches. A selected server that is not provisioned also refuses. No job runs with its profile dropped, because that would widen its tool surface.
- **Task workspace consent.** Task jobs have no per-PR allowlist to restore. Provisioning records the hash of the exact workspace consent bytes it emits for that task, so the folder-trust guard can verify them. A later edit, a different workspace, or an unproven file still refuses trust; a completed job is not rebound by provisioning.
- **Repository-owned kit paths.** Ephemeral provisioning preserves tracked `AGENTS.md` and `CLAUDE.md`, including symlink targets. When `.mcp.json` is tracked, the job's private, mode-0600 MCP projection goes to `.shantytown-mcp.json`; Claude launches with that explicit config in strict mode, Codex uses its native config, and OpenCode reads the selected job kit. The trust guard verifies the private projection's recorded digest and selected servers. Publication and teardown recognize that exact private filename as kit; tracked or staged changes still count as source. Tracked native hook/config destinations and skill collisions refuse before overwrite because silently omitting those controls would launch an incomplete kit. Existing jobs with an in-place projection must be retired and respawned to use this behavior.
- **Job MCP kit.** The guard used to admit a job's `.mcp.json` when its server *names* were all in the kit, so a planted file that reused a kit name with its own command passed. Provisioning now records the sha256 of the exact job MCP config bytes it publishes into an ephemeral job's own workspace (`kit_mcp_sha256`). The guard requires both conditions: the names are in the kit, and the bytes match that hash. A missing record, a symlink, or any later edit refuses trust (aegis-8et).
- **Hooks on macOS.** Stop-hook enforcement of the turn and context budgets needs the deployed `st` in the agent's pane. The deadline is enforced by tend regardless.

## Out of scope here

GitHub ingress (aegis-c01c.3), the chaski routing rules that decide *when* to
spawn (aegis-c01c.4), the stop-policy change that counts the administrator's
in-flight ephemeral work (aegis-c01c.1), and the tambo install/verify step
(aegis-c01c.5).

## Protected job launch capabilities (source staging)

The distinct-UID launcher uses an operator-owned capability per job principal,
not a username supplied by a model. `/etc/shantytown/jobs` on Linux, or
`/Library/Application Support/Shantytown/jobs` on macOS, holds reviewed manifests.
Each binds the exact request, harness, controller UID, dedicated job UID/GID,
private home/workspace/settings and pinned argv. Controller environment and
arbitrary command arguments are never forwarded. The installed helper must be
root-owned, run an isolated interpreter from a private immutable installation,
and be the only executable named in its narrowly scoped sudoers rule.

The first account may be named `_stjobs`; additional principals require unique
accounts and UIDs. A shared or recycled UID cannot preserve distinct job
identities. Existing protected identity bindings require UID/GID >=10000; macOS
account hiding must use the explicit hidden-account attribute rather than
weakening that floor. Each job needs its own enrolled credentials. There is no
controller credential copy or automatic key registration.

A readiness boolean alone does not admit a launch. Verified identity and an
unused matching capability are required before retry side effects. A native
helper check validates the protected actor binding and actual account, checks
private state, and probes privilege dropping in a short disposable child. The
real launch rechecks its immutable manifest, reserves the UID in a locked,
fsynced receipt, clears supplementary groups and inherited file descriptors,
drops root credentials, and executes only the prepared argv with an allowlisted
environment. A failed drop never falls back to the controller UID. Receipts and
job homes survive failures and rollback; a UID is not reused for another job.

A live unattended retry currently refuses and preserves its old lane, even
following a successful probe. Completed retries require a fresh capability.
This avoids claiming an atomic cross-UID handoff from a preflight observation.
Attended compatibility behavior remains separate.

This source staging is **not installed acceptance**. Keep both readiness and
verified-identity activation at their existing deployment values until the
reviewed provisioning and native acceptance packet is complete. Cross-UID
reporting and turn accounting use a staged mediated mailbox described below:
do not make the shared ledger writable or expose controller signing keys.
Tambo/macOS and Goldblum/Linux source provisioning, isolated metadata/config,
own-key review signing, native file/signal/identity denial proofs and rollout
authority remain required before enabling unattended jobs.

The staged protected helper also has a fixed `stop <principal> <digest>`
operation for the admitted controller. It verifies the exact consumed UID
receipt, forks, drops to that UID, and signals remaining processes by UID,
including processes outside the original session. Signals never run as root.
An unreadable process table, failed drop, permission failure or timeout leaves
termination unproven. Teardown then retains the card, workspace and occupied
lane; a supplied DONE record cannot override the controller ledger. Native
macOS/Linux qualification of this operation is still required.

The read-only launch probe now also performs the existing pinned identity
attestation from the job's own home after UID drop and environment clearing.
It must return the registered job principal. A username or successful UID
switch alone does not establish readiness. These staged paths have only been
qualified with private source fixtures; no privileged helper was installed or
executed as part of that qualification.

Operator preparation must include a root-owned `slots.json` next to the job
manifests. Version 1 has exactly `version`, `uid_min`, `uid_max`, and `slots`.
The range must start at 10000 or higher; `slots` maps each exact job principal
to its reserved `uid` and manifest `sha256`. Its entry count is the explicit
host capacity, bounded to 1024 by the source parser. There is no default host
range or automatic account growth. The actual count/range belongs in the
reviewed per-host rollout packet.

The protected manifest set must exactly equal this plan. Missing, extra,
changed, duplicate-UID or shared-account entries refuse, including when the
helper is invoked directly. Consumed manifests and UID receipts remain as
non-reuse records after cleanup or rollback. Adding capacity or changing a
reservation requires a separate operator-reviewed plan update; exhaustion
never falls back to another UID. This implements the selected per-job slot
architecture, while unattended readiness remains false pending native proof.

The fixed helper's `submit` operation admits only the manifest's job UID;
`poll` admits only its controller UID. Both require the exact protected binding
and consumed UID receipt. Jobs submit a bounded JSON result or turn token on
stdin, with a five-second input deadline. They cannot select a ledger path,
another principal, a command, or a signing key. A root-private mailbox retains
the first result, deduplicates turn tokens, and refuses conflicting retries,
corruption, exhaustion or interrupted writes. Jobs never open the controller
ledger through this path.

The source report handler queues the message before reading controller config.
The turn hook queues a turn; the controller's existing reaper drains messages,
applies monotonically increasing turn counts and performs ordinary notification
and verified UID teardown. A queue acknowledgement means the message is saved;
delivery and teardown are still pending. Job reports confer no signing or
merge authority. Until the job's own review signer is qualified, an unsigned
review message becomes a blocked result; no controller key substitutes for it.
These paths are staged source with private fixture coverage, not native
cross-UID acceptance or an installed deployment.

A launch manifest has separate `controller_root` and `root` paths. The former
identifies the controller's private store; launch qualification requires its
path to belong only to root/the controller and its directory mode to exclude
other users. The latter must be the job's own root-owned metadata store at
`/var/lib/shantytown/job-stores/<principal>`. Only that job root is passed in
`SHANTY_ROOT`; the controller root is not forwarded to the job environment.
The two stores cannot contain one another. The provisioning packet must build
the minimal public job metadata there without controller secrets. Lifecycle
stop/drain authorization uses immutable identity and the consumed receipt,
so changing job-owned settings cannot prevent the controller from stopping it.

The staged helper's fixed `prepare <principal> <digest>` operation builds that
minimal store only for its admitted controller UID and exact protected slot
manifest. It creates one public own-job card and a configuration with verified
identity required, zero spawn capacity, unattended admission disabled and UID
readiness false. No controller config, pane, credential, endpoint or signing key
is copied. Existing stores must match exactly; extra or changed files refuse.
Interrupted staging is retained for explicit recovery. Preparation does not
consume a launch slot, create an account or launch a job. Provisioning must grant
this exact operation separately; a job's submit-only rule never grants prepare.

Protected job stop hooks authenticate their UID before consulting environment
identity or controller pane/hold state. They submit a bounded own-turn receipt;
context depth is unknown when no own measurement is available. Failed identity
or receipt acknowledgement blocks further work. The controller remains the
budget and teardown authority. Launch rechecks the job's own attestation after
admission and before consuming its UID reservation.

The separate helper bootstrap uses a fixed private Python with `-BIS`: isolated
imports, no environment/cwd/user-site paths, no site or `.pth` execution, and no
generated bytecode that would change the pinned runtime tree. It requires the
private interpreter prefix rather than a system-library fallback.
Before importing application code it validates its interpreter/import paths
and the entire bounded package at `/opt/shantytown-job-launcher/app/shantytown`
as root-owned and non-writable, refusing symlinks. The reviewed installation
must provide regular immutable interpreter/application paths; an editable
checkout or ordinary user-owned virtualenv is not a supported helper install.
The bootstrap keeps only sudo's kernel-derived caller UID and fixed PATH/locale
for application imports. Native installation qualification remains outstanding.

The capability path validator accepts macOS's fixed root-owned `/var` alias
only when it resolves to `/private/var`, whose immutable ownership is checked
as well. This permits the existing protected-home convention on macOS without
accepting job-controlled symlinks or arbitrary aliases. Native macOS acceptance
is still required; the source fixtures simulate both accepted and refused paths.

Protected review slots can declare an explicit `review` policy in their pinned
manifest; other slots use `review: null`. The policy names the exact repository,
PR number, GitHub node, reviewed head, author, graph, verifier ID, public key,
and the job's private key path. The verifier ID is
`st-job-verifier.<job-principal>`, with a distinct key per slot. The key must
already exist, be private to the job UID, and match the protected public key.
No controller key, environment-selected key, automatic key generation or
registration is used by this path.

Operator pin-file version 2 supports these scoped entries alongside legacy
host keys. A scoped entry has `public_key`, `principal`, `repo`, `pr`, `pr_node`,
`head`, and `author_agent`. Its signature counts only for that exact reviewer
and PR/head, with independently readable matching authorship. A bare job-key
pin or a key duplicated under another signer refuses. Version 1 retains the
legacy host behavior. Both the operator pin and Quipu's recorded trusted
signature are required; self-registration cannot widen local trust.

Before its single write, a job saves a private, fsynced prepared review record.
If the reply is lost, a retry reads back that same signed record; an unproved
effect is retained without automatic resend. The job queues only the record
reference, head and signer. The controller independently verifies that record
and scope before accepting an approval/change result, then performs ordinary
notification and UID teardown. A missing or unproved signature still becomes
blocked. No real signing identity or registration was created during source
qualification; per-job enrollment and native isolation remain rollout work.

## Scoped event recruiter source qualification

`st agent spawn --recruiter --ephemeral --job review --repo OWNER/REPO --pr N
--item ID --head SHA --dry-run` qualifies a request through a separate capability;
it does not make the principal an administrator. `--json` returns a
`shantytown.recruitment-plan/v1` object with `live: false`. This is not a spawn
receipt. Live requests currently refuse before the protected launcher because
its sudo transport is outside the recruiter's granted authority. A reviewed
controller handoff is a separate prerequisite; no fallback is provided.

The authenticated principal and UID come from protected identity configuration
and its existing introducer enrollment. A fixed protected `recruiters.json`
selects the permitted root, host, repositories and jobs. For example, an
operator policy can use principal `crew-recruiter`, UID 10001, an isolated
private home `/var/lib/shantytown/agents/crew-recruiter`, and the configured
crew host. Those values are not compiled into the authorizer. This source does
not create the user, enroll its key, install identity policy or enable a drain.
The recruiter's UID and a launched job's UID must be distinct. It receives no
administrator credential, sudo grant or controller socket.

The policy structure is `{"version":1,"principals":{"PRINCIPAL":{"uid":10001,
"root":"/absolute/crew/root","host":"configured-host","repos":["intigraph/widget"],
"jobs":["review"]}}}`. The file and its parent chain must be operator-owned and
non-writable by other users. Missing/malformed identity or scope, wrong UID,
root or host, extra command overrides, and all merge requests refuse.

Custody is only the native `chaski.github.work-request/v1` record read by the
existing helper from the exact item's description. Repository, PR number, job
and revision must match. PR prose, branches, trailers, comments and webhook
payloads establish no custody. The legacy record is deliberately reused;
introducing a stronger signed custody format is a separate schema change.

Qualification reads authoritative current PR state, bounded complete check and
status inventories, required contexts/app identities, and verified non-author
verdict state from the configured verdict graph. Unknown author/verdict state,
partial inventories, outside contributors, existing verdicts, changed custody
or a changed head refuse. The ordinary cap, protected job UID, hold and governor
checks remain in the source path. Merge recruitment remains disabled.

[Source demonstration](https://github.com/intigraph/shantytown/blob/main/docs/demos/scoped-recruiter/README.md) uses explicit fake
identity/forge adapters and no live job. Operational acceptance still requires
the separately authorized security migration, controller transport and a real
event-triggered review with durable receipt and latency measurement.

### Signed recruiter request qualification

`recruit_request.py` qualifies a bounded, domain-separated
`shantytown.recruitment-request/v1` envelope offline. Its fixed fields admit
only review launch or review stop; merge, arbitrary argv, environment, paths
and request-supplied keys are refused. Ed25519 verification uses the declared runtime dependency
`cryptography>=50.0.0,<51` and still refuses if it is unavailable. Source metadata
does not prove that an installed controller has the dependency or a key binding.

Authenticated requests expire within 120 seconds. A durable unique nonce is
reserved before exact native custody lookup, so a crash or custody refusal
cannot turn into an automatic replay. Refusals retain fixed reason labels,
without exception text or key material. The supplied `Binding` is an offline
fixture input, not proof of root-owned policy or introducer enrollment.

The read-only source loader checks the fixed root-owned controller key file
against the unique UID/principal in protected `identity.json`, with configured
host/root/repository validation. Installing that binding and proving introducer
enrollment remain activation work. Controller source qualification below integrates
fresh forge/check/verdict admission and stop-target ownership checks. Protected
persistent nonce state, live handoff and the separate activation/rollback approval
remain prerequisites before the first live signed request. Live recruiter
requests remain refused before native selection.

The proposed controller binding file is `/etc/shantytown/recruit-controller.json`,
with exactly `version`, `principal`, `uid`, `host`, `root`, `repos`, and
`public_key` (32-byte Ed25519 public key in lowercase hex). Neither this file
nor `identity.json` may have writable or symlinked parent components. Duplicate
JSON keys are refused. This is configuration read by the existing controller,
not a receiver service; no key file is installed by this PR.

The future live integration has one seam: the scoped-recruiter refusal before
`uid_launch` / `job_launch`. Only reviewed transport may replace that refusal
with `handoff(envelope) -> receipt`, retaining the receipt in `rec['recruiter']`.
It must not bypass the existing planner, admission or protected launcher gates.
For now the refusal remains. Root-pinned key reads reuse
`advise_signing._read(..., owner=0)` (also used by verdict signer pins), with
protected parent validation added; graph trust alone never supplies the key.

### Existing controller signed-request preview

`st agent spawn --recruitment-request --dry-run --json` reads one signed
envelope from stdin, ending at EOF (8 KiB and a five-second pipe deadline).
Only an independently authenticated controller administrator can use it.
Mixed CLI selectors, a recruiter acting as its own controller, a different
configured host/root, duplicate JSON keys and malformed or oversized frames
are refused. The request never selects the root-owned key or controller path.

`recruit_controller.receive` checks protected enrollment, request signatures,
expiry and nonce reservation before the existing fresh admission adapter.
Review launch rechecks the exact native item description, PR head, complete
checks and authoritative non-author verdict state. Review stop instead
requires the controller's own live job ledger to match the recruiter's exact
principal, host, item, repository, PR, head and distinct protected job UID.
Stop does not require green checks: a failed job must remain stoppable.
Custody and expiry are checked again after the reads; a slow read never extends
the signed lease. Refused or interrupted authenticated attempts remain spent
in the supplied ledger; durable fixture tests reopen it to verify refusal.

The CLI preview uses an **in-memory ledger**, so it writes no production state
and grants no durable replay protection or operational acceptance. Its receipt
always says `live: false`, `execution: refused`, `durable_acceptance: false`.
It contains a canonical request digest, not the signature or nonce. There is
no execution callback, listener, socket, service, enrollment or privileged
call. Without `--dry-run` the command refuses before reading stdin or keys.
The recruiter's existing live-refusal seam is unchanged. Live integration must
add reviewed protected persistent state and transport, then re-enter the normal
planner, holds, governor, cap and protected launcher gates; a preview receipt
is never a credential for skipping those checks. Merge verbs remain excluded.

### Protected nonce state and launch admission handoff

`recruit_store.Store` and `recruit_handoff.prepare` provide the next controller
library slice. Merge permitted; runtime activation gated separately. The CLI
preview still uses memory and the live-refusal seam remains in place. Neither
library is a new listener or a route to the privileged launcher.

The protected controller binding supplies the root. A provisioner must create
`<root>/ephemeral/recruitment` owned by the controller with mode `0700`; the
library never creates missing parents. The state file name is fixed. Directory
FD traversal refuses links, foreign owners and group/world-writable ancestors.
Files require controller ownership, mode `0600`, one link and a regular inode;
unknown entries, corrupt/incomplete databases and unexpected schemas refuse.
The qualified backend is Linux, using a pinned directory-FD path for SQLite and
its journal. Other platforms refuse this backend rather than using a weaker
path. Tests explicitly model trusted outer fixture ancestry; production has no
fixture exception.

SQLite uses DELETE journals and synchronous EXTRA, including directory sync
after journal removal. The database is bounded to 64 MiB, 50,000 nonces and
operations, and 200,000 audit rows. Capacity, corruption or an interrupted
initialization require operator disposition; records are never automatically
pruned, reset or replaced. Source rollback retains this state. Reservations,
operation claims, refusals and prepared observations survive process exit.
Fresh nonces cannot repeat a launch candidate for the same repo/PR/head/job.

The handoff first reuses signature, expiry and fresh exact-head authority
checks. Fields are detached from caller memory using the exact canonical bytes
covered by the signature before authority callbacks. It then durably claims the
candidate and enters the existing ephemeral lock, planner, cap, protected job
selector and governor interfaces. Quiet-time uncertainty and maintenance windows
refuse; malformed job inventory cannot appear as free capacity. Recruiter,
controller and review job identities must differ. Custody, expiry and the exact
unused protected capability are checked again after the gates. A refusal or
interruption spends the attempt; an unknown reply is not automatically replayed.

The resulting receipt reports a durable nonce and prepared plan digest, with
`live: false`, `execution: refused`, `activation: gated`. Preparation reserves no
runtime cap and proves no native UID drop. It creates no job/card/pane, invokes
no sudo or execution callback, and cannot be reused as a launch credential.
Runtime execution must re-enter the normal launcher and its current gates after
separate activation qualification. Stop still uses the earlier non-executable
preview; this handoff accepts review launch only. Merge verbs remain excluded.

### Controller durable preparation entry

`st agent spawn --recruitment-prepare --dry-run --json` accepts one signed
stdin frame using the existing bounded reader. This is an independent verified
controller operation, never a recruiter privilege. It enters the protected
persistent handoff library using the configured administrator, unattended
policy, native custody reader and existing governor adapter. Mixed request
selectors and an in-job identity refuse before stdin is read.

The explicit preparation mode **writes durable nonce/audit/operation state**;
`--dry-run` guarantees no launch, not a read-only database preview. Replaying
that signed frame, even after reopening the database, refuses. It never creates
state directories or enables a missing capability. Use the earlier
`--recruitment-request --dry-run` for the memory-only preview instead.

The resulting receipt remains `live: false`, `execution: refused`,
`activation: gated`. No transport listener or protected execution callback is
installed. Runtime activation remains gated on xu2; merge verbs are excluded.

## Watch evidence evaluator (source interface)

`shantytown.watch_program` validates immutable program data and evaluates
qualified samples without I/O, launch, signing, compensation or item closure.
It is not a long-running ephemeral agent or a second scheduler. Both future
selected-source adapters must call `WatchSpec.validate`; there is no TOML or
Quipu loader or fallback in this module.

The source schema contains version, run ID, selected-source SHA256, native
deployment receipt, frozen component identity, original start/window/cadence,
and named finite nonnegative upper limits. The sample grid always includes
the original end, even if cadence does not divide the window. Resuming uses
that same grid. Missing, duplicate, reordered, nonfinite or future samples
cannot pass, and a changed identity supersedes the run. An incomplete ended
window is UNKNOWN. A measured bound breach survives another missing metric.

A specification may add a `before` window, so that the program and not a
person compares the deployment to what came before it:

```toml
[before]
start = 1767200000        # its own original start, in epoch seconds
window_seconds = 1800     # sampled at the watch's own cadence
[before.maximum_increase]
error_fraction = 0.01     # largest allowed rise, in the metric's own unit
```

It must end before the watch starts, and it may name only metrics that the
watch already limits. When the watch window is complete, each named metric's
AFTER mean is compared to its BEFORE mean. A rise equal to the limit is allowed
and a larger one is a BREACH, which has the same consequences as any other
breach. A missing sample on either side of the comparison is UNKNOWN, never a
smaller average. `watch_runner` samples BEFORE first, keeps it in its state file
and does not measure it again after a restart. A specification without
`before` behaves as it did, and its state and result have no added fields.

BEFORE samples carry no deployment identity: the identity probe answers only
for the present. Whoever writes the window vouches for what was running then and
for comparable load. A query that looks back (`rate(...[5m])`) mixes both sides
near the boundary, so leave a gap of at least its range.

The result separates safety, native activation and improvement. Configuration
true is not an activation input. An inactive capability can have a safe watch,
while improvement stays NOT_EVALUATED. An active capability needs positive,
finite, admitted comparable before/after cohorts; a flat result is explicitly
NO_IMPROVEMENT. Compensation always remains NOT_EXECUTED here.

A controller must authenticate the reader evidence and deployment/authority
receipts before calling this pure evaluator. Its strings and hashes do not
authenticate a caller. Managed-unit collection, durable evidence, callbacks,
signed non-review results and the shared Action executor remain separate
integration gates. This source interface does not satisfy live watch acceptance.


## Per-job usage on the ledger

When a job's result is first written (its report, or a forced teardown), st
records `usage` on the job record: the harness, each session id and model, and
token totals (input, cached input, cache write, output, reasoning, total). Codex
jobs are read from their durable `sessions` link
(`$XDG_STATE_HOME/shantytown/codex/<job>/sessions`, filtered to the job
workspace). Claude jobs are read from the job workspace's
`~/.claude/projects/<encoded workspace>` directory. A missing or usage-free
transcript records `state: "unknown"` with a reason, never zero. A capture error
never fails the ending. A later second ending keeps the first result and usage.

A Claude transcript writes one line per content block of a response, and each
line repeats the whole message's usage. Claude totals therefore count each API
message once, keyed on its message id (else its request id), with the last usage
seen for a message winning. Only `assistant` lines count, so `api-request-blob`
lines add nothing, and a message carried into a resumed session's transcript
counts once, in the oldest file that holds it. `usage.counting_version` names
the counting: `2` is once per message. A record without the field was written by
the earlier line sum, which counted one message once per block (about 1.4x to
2.9x on the Mac's job records, median 1.9x). Capture never rewrites an old
record, so a reader that compares or sums Claude totals must check the field.
A line naming only the request id counts with the message whose line names
both ids, in the same file or another file of the job.

The job economics snapshot and `st agent stats --tool-outcomes` read the field
through `job_usage.counting_version`: an unversioned Claude record is version 1,
an unversioned Codex record is current (Codex totals were never line sums).
Version 1 Claude totals are shown apart (`tokens_by_counting`,
`tokens_earlier_counting`, `usage_by_counting`) and never averaged or summed
with current ones; one factor cannot convert them.
The stats `tokens` table records `counting_version` on each row it writes; a
row written before the column has NULL, the line sum. `st agent stats` sums only
rows of the current counting: an agent's earlier-counting rows are counted
beside its totals (`+N earlier-counting rows not summed`) and one note line
gives their number.

### Recounting earlier records

```bash
python -m shantytown.job_usage recount --root <shanty root>          # dry run
python -m shantytown.job_usage recount --root <shanty root> --apply
```

The command recounts, from their transcripts and with the installed counting,
every ledger record (hot and archived) of an earlier counting and every stats
`tokens` row still NULL. Without `--apply` it writes nothing: it prints each
record's old and new total and the counts per outcome (`--json` for the data).
With `--apply` a ledger record keeps its first totals under
`usage.earlier_counting` (with their version and capture time), takes the
current `counting_version` and the new totals, and gains `recounted_at`; a
`tokens` row keeps its first totals in `earlier_input_toks` and
`earlier_output_toks` and keeps its `updated` time. A record or row whose
transcript is gone is skipped and counted (`no_transcript`), as is a job that no
longer has every session file its first capture saw (`transcripts_changed`): a
deleted file would recount low. A recounted record is of the current counting,
so a second `--apply` changes nothing. Claude Code deletes its transcripts after
`cleanupPeriodDays` (30 days by default), so a recount must run before then.

Without `--apply` the stats store is opened read-only (SQLite `mode=ro`): no
journal-mode change, no table created, no column added. A store written before
the counting columns existed is still counted, and the output names the columns
`--apply` would add (`columns missing: would add ...`); `--apply` adds them.

Claude transcripts are read from `~/.claude/projects` by default. A host that
keeps hard links of older transcripts in another folder of the same shape lists
every folder to read, in order, with `--transcript-root` (repeatable) or
`SHANTY_CLAUDE_TRANSCRIPT_ROOTS` (`os.pathsep`-separated); either replaces the
default, so name the projects folder too. Each session is counted once: a
session file in two folders, by the same inode or the same session id, is read
from the first. A session found only in a later folder is recounted, not
`no_transcript`.

## Entities used in the end report

Task and review jobs end their report summary with an `entities-used` fenced
block naming, at most ten, the Quipu entities the work relied on, each with one
role (`decided-by`, `constrained-by`, `reused`, `corrected`), or the single line
`none`. The report stores the parsed block as `result.entities_used` on the job
record. A missing or malformed block is warned about and recorded, never
refused. See [the design](design/entities-used.md).

## Job-owned tool profiles and graph context

An optional `[ephemeral.jobs.<job>]` table narrows the MCP and workspace skill
kit for `review`, `merge`, `triage` or `task`. An absent table keeps the legacy
kit. An explicit empty table selects no MCP servers or workspace skills.
One exception: a `task` job on the `opencode` harness with no `[ephemeral.jobs.task]`
table binds a default profile with no MCP servers, no workspace skills and no
connectors (`job_tools.DEFAULT_SPECS`). On the local model, the crew kit's Quipu
MCP made such a job spend its whole budget reading startup rules (aegis-j550).
An operator `[ephemeral.jobs.task]` table wins over that default for every
harness. To keep a job's kit but give one harness a different one, add
`[ephemeral.jobs.<job>.by_harness.<harness>]` (`claude`, `codex`, `agy` or
`opencode`). It is a whole JobSpec that replaces the job's table for that harness
only. Other harnesses, and their binding hashes, are unchanged, and a bound record
never carries `by_harness`:

```toml
[ephemeral.jobs.task.by_harness.opencode]
mcp_servers = []
skills = []
```

A `task` job whose launch resolves no MCP servers is refused as a provisioning
error (aegis-za4f D3). The one exception is a job bound to a `by_harness`
override for its own harness that selects `mcp_servers = []`: the bound record's
`selected_by` names that override and its hash still verifies, so the launcher
admits the empty kit and says so. An empty job-wide table, the built-in opencode
default, an override for another harness, or an override that lists servers which
did not provision still refuse.
Unknown job names and fields refuse configuration; budget/model/trigger and
action fields are reserved for the JobSpec extension.

`verdicts` lists the verdicts the job may report (1-16 names, `blocked`
required; `failed` is recorded by st at teardown and refuses here). It replaces
the legacy enum `approve|request-changes|merged|blocked|done|failed|enqueued` in the
job prompt and in `st agent spawn --report --verdict`, which refuses any other
name. `review` and `merge` may only narrow the legacy names, because their gates
key on `approve`, `request-changes` and `merged`. An absent key keeps the legacy
enum and the existing binding hash. Like any job table it also selects the tool
profile, so set `mcp_servers` and `skills` alongside it. The protected-UID rail
accepts the legacy enum only.

```toml
[ephemeral.jobs.triage]
verdicts = ["diagnosed", "needs-owner", "unknown", "blocked"]
```

```toml
[ephemeral.jobs.review]
mcp_servers = ["forge", "search", "structure", "quipu-read"]
skills = ["code-review"]
claude_ai_connectors = false

[ephemeral.jobs.review.mcp_tools]
quipu-read = ["quipu_query", "quipu_ask", "quipu_search"]
```

Server and skill names must exist in the deployment's tooling source. The
resolved table and its canonical SHA256 are recorded together as `jobspec` in
the job ledger. A changed or malformed binding refuses realization.
Provisioning removes unselected workspace skill links, preserves real files
and refuses unselected real skill directories. It does not edit shared role
settings. Codex uses a private job config with only selected MCP servers and
native `enabled_tools` filters. With a canonical tooling manifest, provisioning
links each selected skill in the job's `CODEX_HOME/skills` to the corresponding
`.agents/skills` workspace link and verifies the readable source. A skill must
appear in both the manifest and the effective job profile. Reprovisioning
removes obsolete links to that workspace and refuses unexpected entries,
leaving Codex's built-in `.system` directory alone. Retirement unlinks the
job's projections without following them.

Claude uses a per-tool PreToolUse deny guard
for the bound subset (an allowed match never grants permission), job-owned settings, explicit
`--strict-mcp-config --mcp-config`, exact MCP permission allow rules and, by
default, `disableClaudeAiConnectors` plus `ENABLE_CLAUDEAI_MCP_SERVERS=false`.
An empty skills list also disables Claude slash commands. Existing sandbox,
permission and trust gates still apply; this is not OS isolation. A configured
profile on the separately staged protected-UID rail refuses until its projection
is qualified; the operator-owned staged kit is never silently rewritten.

A native Quipu read server can be declared without a bearer when the operator
has verified that anonymous reads work and writes require authentication. Only
an explicit `mcp_tools` subset of `quipu_query`, `quipu_ask`, `quipu_search` and
`quipu_graph_list` admits this anonymous profile. Direct Quipu writer tokens,
auth helpers, writer tools and stdio processes are refused for these profiles.
The ordinary crew's direct-Quipu credential guard stays in force. A mixed
operations server is not a substitute for this read endpoint. Declare its URL
in the deployment manifest; never put a credential into a job to make reads work.

The crew tooling manifest cannot carry a direct Quipu entry (crew provisioning
refuses one without a headersHelper), so a job-only server is declared in
deployment config instead and reaches only the job whose profile selects it:

```toml
[ephemeral.job_servers.quipu-read]
type = "http"
url = "http://quipu.example/mcp"
[ephemeral.job_servers.quipu-read.headers]
X-Quipu-Client = "st-job"

[ephemeral.jobs.triage]
mcp_servers = ["quipu-read"]
[ephemeral.jobs.triage.mcp_tools]
quipu-read = ["quipu_query", "quipu_ask", "quipu_search"]
```

A selected job server must qualify as the anonymous read-only profile above;
anything else refuses configuration. Its definition is copied into the bound
JobSpec (`server_defs`), so it is covered by the binding hash. It may not
shadow a crew server name. Crew cards never render it, and the crew guard is
unchanged.

After checking the binding hash, st adds provenance only to the job's own
`server_defs`. `X-Quipu-Agent` identifies the job when its name matches the
record and job kind. `X-Quipu-Task` carries the exact valid item ID, so two
jobs on the same item remain distinguishable. Missing or invalid values are
omitted independently. Neither header grants access or changes the stored
profile. Declaring either in `job_servers` refuses configuration. Claude reads
`headers` and Codex reads `http_headers`. If a profile supplies both, st
merges them into the harness's native table. The native value wins when
header names match case-insensitively.

The job record keeps `launch_prompt`, measured on the first message st sends:

| Field | Meaning |
|---|---|
| `bytes` | size of that message in UTF-8 |
| `st` | st version and commit that wrote it |
| `template_sha256` | hash of st's own fixed prompt wording |

The text itself is never stored there. Two jobs with the same `template_sha256`
got the same fixed wording; their items, briefs and context can differ. A
different hash means other wording or, rarely, another Python version or an
edited docstring in a prompt function. `launch_prompt.py` lists the
texts it covers, and a test fails when the prompt uses one that is not listed. The
field says what st sent, not that it arrived: `delivery` says that. A record
without `launch_prompt` was not measured.

At spawn, generic stored queries `references_to` and `entity_facts` collect one
bounded, one-hop snapshot: at most four exact IRIs, twelve facts each, a 64 KiB
response bound and a five-second request budget. The item IRI is derived from
the explicitly configured namespace; `--quipu-node IRI` adds an exact PR,
repository or service node without guessing identity from a label. The injected
block is capped at 6,000 JSON characters, with omissions and truncation visible.
A separate two-second exact-item read includes the newest three comment
snippets from the proven board graph; it does not promote them into all current
rulings. Missing configuration, failed/empty/capped reads and unproven named-graph
coverage remain UNKNOWN. The job still launches. This snapshot is evidence,
not authorization: historical notes cannot silently become current holds.
Triage follows the actual alert or failure subject and uses forge CI logs only
when the item identifies a CI failure.

Claude connector controls follow the [native settings reference](https://code.claude.com/docs/en/settings-reference#disableclaudeaiconnectors).

### Native enqueue process adapter

`python -m shantytown.review_enqueue_native --root ROOT --bindings DIRECTORY
--native /operator/protected/pr-risk.py` implements the Action process protocol.
All three paths come from controller configuration, never a review report.
The flag remains OFF by default. The fixed canonical service-admission policy
must already be adopted for this host and controller UID; absence refuses
instead of entering the native helper's legacy policy-absent behavior.
The native helper must be a root-owned regular file under root-owned,
non-writable, non-symlink ancestry. Inert source delivery is not adoption.

A trusted controller prepares two private single-link files in its private
bindings directory for each consumed intent: `<intent>.binding.json` contains
exactly `version: 1`, an absolute `checkout`, and the native classification's
`record` ID; `<intent>.record.json` contains the unchanged native classification.
They must be owned by the controller, inaccessible to job UIDs, and prepared
through the normal classification path. This adapter does not fetch a checkout,
classify, sign, create a native content review, generate bindings or install a
policy. Automatic trusted binding production remains a separate integration
step; missing bindings refuse. This version supports GitHub main/squash queue
admission through the existing diff-bound native path only. Unsupported native
admission requirements refuse; they are never relaxed.

The adapter matches the consumed private custody attempt and classification to
the candidate, reads the current PR node and head, then re-verifies the exact
GateApproval with both local operator signer pins and Quipu's recorded signature
verification. A revoked signer, CHANGES, unknown author, changed node/head or
mismatched record refuses. It then runs ONE unchanged native `enqueue` execute
with `--expect-record`; the native helper retains its record integrity, current
CI, review, operator hold and shared service-order checks. Native review
exemption does not waive the separately required signed job approval. A
GateApproval is never converted into a native content-review receipt.

Only an exact `ENQUEUE VERIFIED` record/head/entry response becomes `queued`.
A timeout, process failure or mismatched reply is UNKNOWN, even if it resembles
a refusal: a remote write may already have happened. The outer report custody
retains that result without retry. No merge command or merge job is invoked.
This source contract and offline process fixtures are not real queue acceptance.

### Automatic trusted binding production

An operator can instead select `python -m shantytown.review_enqueue_bindings`
with the same `--root`, `--bindings` and `--native` arguments. This is another
explicit process choice under the existing default-OFF flag; the prepared-record
adapter above remains available. No deployment configuration is changed here.

The private bindings directory must contain `repositories.json`, owned by the
controller with no group/other access, with exactly this data shape:

```json
{"version": 1, "repositories": {"example/project": {"checkout": "/operator/checkout"}}}
```

At most 64 repositories qualify. A missing, unreadable, malformed, unlisted or
relative checkout entry refuses before any classification. The controller
provides a fetched checkout containing the exact objects; this process never
fetches or runs a Git remote helper. A review cannot choose a path or author.

For a consumed intent, the producer exclusively creates and fsyncs
`<intent>.prepare.json` before any classification. The current pinned signed
APPROVE and exact forge PR node/head supply identity and author. ONE normal
native `classify` creates the private record with umask 077; its author, head,
repository, number and main/squash/non-one-way scope must still match. The
producer then writes and fsyncs the binding and uses the native adapter, which
re-reads configuration, current PR and signed approval before enqueue. No
content-review receipt is manufactured and no model merge job runs.

A parallel call, crash, partial output, existing binding or consumed preparation
claim refuses. Nothing resets or deletes the claim, overwrites old evidence or
retries either classification or enqueue. Reconciliation is an operator action.
Classification can consume the existing native scoring budget: the process is
not a free read, and activation must measure its whole graph/forge/cost envelope.
Its subprocess requests share a 100-second deadline (classification at most 45
seconds), leaving margin before the outer 120-second Action timeout. Graph
verification also consumes that elapsed allowance; no queue command starts
after it is exhausted. These source controls do not establish a deployed
end-to-end budget or real approve-to-merge acceptance.

### Retired job settings

`st ops hooks check` resolves an ephemeral settings file against the job ledger
and the worker card used at launch, including terminal homes retained for safe
retirement. It checks the required worker bundles rather than treating the
missing persistent crew card as an unreadable profile. Missing, malformed,
incomplete, foreign-host or mismatched-harness receipts remain unreadable;
missing hooks still fail the check. The checker never removes settings.

After the final report is recorded and authoritative teardown completes, job
settings are removed, including old `.retired` copies. Antigravity and OpenCode
lose their entire per-agent and job settings directories, including native launch
artifacts. Claude uses shared settings directories, so only its exact per-agent
and job profile files (and their `.retired` copies) are removed. Shared role
settings are preserved. For Codex, terminal teardown archives every
session JSONL under
`history/codex/<job>/`, verifies SHA-256 against the source, and durably writes a
manifest before removing the entire `settings/codex/agent-<job>/` tree, including
credentials. No credential-bearing settings archive is retained for the other harnesses.
A live process holding the Codex home (open files, mappings, executable, working
directory or `CODEX_HOME`) prevents removal; incomplete process inspection,
unexpected symlinks, changed source files and conflicting archives retain it for a later
reap pass. Permission-denied entries are tolerated without a start-time check for the exactly identified
systemd user manager or its same-user `(sd-pam)` child (matching command and
verified manager parent); readable holder paths still prevent removal. Other
unreadable processes are judged by their `/proc` start time for ended job homes
only. They retain the home if they started at or after its filesystem birth time
minus a two-second margin. Unknown birth or process start time retains the home.
An earlier unreadable process is allowed through; this accepts the possibility
that a long-lived unreadable process opened the home after it was created.
Readable references always prevent removal, including mapped filenames containing
non-UTF-8 filesystem bytes. Zombie and dead tasks hold no paths;
a live task with incomplete inspection still retains the home. Role package
retention continues to refuse other unreadable processes. Unexpected home entries
report their type (symlink, socket, FIFO or device/unknown) without private paths.
The provisioned top-level `auth.json` symlink is removed as a leaf;
its target is never read, archived, counted or removed, even if the link is broken.
Codex SDK dispatch symlinks are also removed as leaves, only at
`tmp/arg0/codex-arg0<suffix>/` with the names `apply_patch`, `applypatch`,
`codex-linux-sandbox` or `codex-execve-wrapper`. Under
`tmp/arg0-linux/codex-arg0<suffix>/`, the directory must contain exactly
three symlinks (`apply_patch`, `applypatch`, `codex-linux-sandbox`) and an empty
regular `.lock` file. A process holding the lock file keeps the home.
In both layouts the absolute link text must
name either `worker/packages/standalone/releases/<release>/bin/codex` or
`lead/packages/standalone/releases/<release>/bin/codex` under the same Codex
settings root, with one release component and no `.` or `..` segments.
The inventory uses `lstat` and `readlink` without inspecting the destination;
unknown names, locations and foreign targets still retain the home.
After detach and the final holder scan, the complete home inventory must still
match the archived snapshot (allowing only the root ctime change from rename).
A newly created session retains the home and restores its original name.
Dry run never creates archives or removes files.
The existing duty metrics publisher exports
`shantytown_ephemeral_codex_unreaped_trees` and
`shantytown_ephemeral_codex_unreaped_bytes` (allocated regular-file bytes) for all
remaining ephemeral homes, including live and unknown jobs and homes detached
for retirement. The census skips symlinks and special files inside homes without
opening them. Retirement still applies its separate custody checks. The byte count
is a point-in-time figure: files and directories that a live job adds, grows or
removes during the scan do not make the census incomplete. An unowned entry, a
hard-linked regular file, a directory replaced by another one, an unreadable
directory, or a home created, retired or renamed during the scan does.
`shantytown_ephemeral_codex_census_complete` is zero on an incomplete census,
and count/byte samples are omitted. These metrics use the existing configured
governor Pushgateway; without it they are not published.

The ordinary reap pass also repairs settings left by
older completed jobs; its dry run reports the proposed removal. Non-Codex
removal messages contain paths only, never file contents. It uses the job ledger,
preserves live and ending jobs and unknown settings, and refuses symlinked
settings paths and surviving crew cards. Codex also retains conflicting session archives. This prevents
ended jobs from appearing as unknown-role hook drift without hiding live hook
failures.

### Operator-pinned native source custody

The native adapter accepts only `/etc/shantytown/native-enqueue-source.json`,
installed through the reviewed operator delivery lane. It names the normal
ownership-neutral checkout, its owner UID, exact Git revision, entrypoint and a
full-code-closure SHA-256. It does not relocate or copy the native helper and
never falls back to an unpinned path. The pin and lock metadata remain root-owned;
source files may belong to the explicitly pinned operator UID. Unknown owners,
group/other-writable code or metadata, changed revision and closure mismatch
refuse before native execution.

```json
{"version":1,"root":"/operator/neutral-source","entrypoint":"scripts/pr-risk.py","owner":1000,"revision":"0000000000000000000000000000000000000000","closure_sha256":"0000000000000000000000000000000000000000000000000000000000000000","lock_file":"/etc/shantytown/native-source-custody/source.lock"}
```

This is a schema example, not an admissible deployed pin. Measure a frozen
checkout with `python -m shantytown.native_source_pin measure --root PATH
--owner UID`, then recompute and read back the digest after the reviewed
Gold/refresh delivery. The closure covers every versioned file, file ownership,
mode and content, internal file-link targets and local Git configuration. Missing
or non-versioned files, hardlinks, external links, configuration includes and
exhausted bounds refuse. The limit is 10,000 closure files and 1 GiB, including
Git configuration; an exhausted measurement is UNKNOWN, never a partial pin.
The interpreter, external executables, credentials and target repository
profiles still require their existing runtime qualification.

Only conventional tagged bytecode cache files are excluded. Native subprocesses
use `-I -S -B -X pycache_prefix=/dev/null`: no user/site initialization, no cache
writes and no cached local modules. A legacy or source file hidden in an excluded
cache directory refuses. A real poisoned-cache control demonstrates that these
flags load the pinned source instead.

Consumers take the fixed root-protected lock shared, verify the complete source
and pin, and retain the lease through execution. The native child inherits the
lease FD, so killing its adapter parent does not release source custody early.
The normal refresh lane must use `native_source_pin refresh -- ABSOLUTE_COMMAND`
for its exclusive lease before chmod/fetch/merge or pin replacement. The existing
refresher's guarded handoff checks the exact inherited lock inode, source root,
caller and exclusive lock; an environment FD number alone grants nothing.
An active reader defers a refresh tick. When both operator policies are absent,
the old refresh lane is preserved; an absent canonical pin always refuses a
native consumer, and a malformed present canonical pin refuses without fallback.

Rollout must install both sides before adopting the canonical pin. Provision the
lock with access only for the pinned source owner, protected controller and
operator; job UIDs must fail the read/lock control. Keep the two accounts separate
without granting new groups or sudo. Normalize only reviewed mutable Git metadata
permissions, measure afterward, and retain a mutated-file refusal control. Move
pins only under the same exclusive lease, through the reviewed Gold/refresh
lane with digest readback. No pin, ACL, owner, mode, source refresh, canonical
admission or runtime flag is changed by this source slice.

The reviewed refresh finalization calls `normalize-refresh-metadata --fd FD --root PATH`
under its inherited exclusive lease, before publishing a successful refresh mark.
Only `.git` 0775/0755 -> 0755 and its single-link regular `config`
0664/0644 -> 0644 are admitted; both exact pinned owners/modes qualify before
either change. Unknown metadata refuses. It then measures the complete closure
and prints a proposal; it never writes the operator pin. A mode change therefore
continues to refuse native execution until the reviewed pin move/readback. The
first pin/lock provisioning and canonical adoption are separate admitted steps.

For first provisioning, the fixed root-protected
`/etc/shantytown/recruitment-staged/native-enqueue-source.candidate.json` may
supply the writer policy while the canonical pin is absent. Only the refresher
consults it; consumers never do. A malformed present canonical pin refuses rather
than falling back. The root-staged candidate grants only the same exclusive
writer lease and must name the existing fixed lock, exact source owner/root,
revision, entrypoint and full closure digest. It starts no controller or job.

`measure-normalized-metadata-proposal --root PATH --owner UID` reads the complete
closure without changing modes or pin bytes. Its tagged proposal hashes the
future 0644 Git config metadata while admitting only the two declared current
mode pairs; every other custody/closure check stays strict. After reviewed root
staging and lock provisioning, the normal refresh verifies the same exclusive
lease, performs the two exact normalizations and measures the actual closure.
With only a staged candidate, that actual revision/digest must match the proposal
or refresh refuses before its success heartbeat. Canonical adoption still needs
the reviewed pin move and readback; absence continues refusing consumers even
when writer normalization succeeds. No placeholder pin is needed or admitted.

Recognized cache metadata also includes released numeric pytest tags such as
`module.cpython-314-pytest-9.1.1.pyc`. These remain regular, single-link files
under the excluded cache directory with known owners. Native isolated Python
bypasses their bytecode through its separate cache prefix; the poisoned-bytecode
control includes both ordinary and pytest-tagged poison. Arbitrary source,
untagged bytecode, unknown tag text and redirects still refuse.

### Detached job size

New ephemeral jobs start at 160 columns by 88 rows across harnesses. This keeps
a full default viewport within the Codex conflict check.
Set `SHANTY_JOB_TMUX_SIZE` in the launcher to choose another size, such as
`200x120`. Larger dimensions on a running server are preserved. Standing
crew, existing sessions and global tmux options stay unchanged. Attaching a
client can still change the viewport. Composer checks use the visible screen
only. Codex can refuse a retry even when the prompt fits if the populated
screen exceeds its 88-row conflict check. Scrollback never supplies missing
prompt text for a retry.

### Codex launch observation

Ephemeral Codex startup bodies use explicit terminal bracketed-paste framing.
Enter is sent separately after the closing paste marker and the composer settle
check. Unframed writes can still be draining while the visible composer looks
stable, causing Codex to absorb Enter into its paste instead of starting a turn.
Crew Codex relaunches get the same framing and settle check: their startup body
is recognised by its `[from st startup]` attribution together with the final
`ST-STARTUP-INBOX-COMPLETE:` or `ST-STARTUP-ANCHOR-COMPLETE:` marker line, so an
ordinary crew message keeps the unframed transport. Only the exact owned composer can authorize the existing bounded key retry;
the body is never typed again to recover an ambiguous submission.

An unverified startup also records `submission_unverified` in the job ledger
before teardown: a credential-redacted pane tail limited to 4096 UTF-8 bytes,
`ms_since_spawn`, `prompt_chars` and `prompt_bytes` (the attributed submission
body in characters and UTF-8 bytes), and `readiness_marker_seen` (the Codex
composer/footer frame).
Unavailable observations remain null, with capture errors recorded by type.
Diagnostic storage errors warn without replacing the original delivery failure.

A launch that fails this way is normally requeued once, and the requeue can remove its
job ledger. Each unverified launch therefore also writes one private (0600) receipt,
`ephemeral/launch-failures/<job>.<launch time in ms>.json`, when the failure is
observed. It holds the job, item, attempt and ticket, the elapsed time, the prompt
size, `readiness_marker_seen`, the trace's file name when there is one, and:

- `stage`: `before-typing`, `before-enter`, `after-enter` or `unknown`.
- `enter_sent`: true, false, or null when neither the trace nor the error tells.

A receipt never holds the pane tail, prompt, error text, environment or any other
terminal text. A repeated observation of the same launch keeps the first receipt.

`st agent spawn --startup-failures [--json]` lists every unverified startup once,
with what became of the work: the later job's verdict or state, or `queued`,
`dropped` or `cancelled` for a ticket that has not launched again. That disposition
is read from tickets and ledgers at the time, so it is `unknown` once those are gone.
A failure without a receipt is still counted from its ledger, or from its ticket
when the requeue happened before receipts existed; that row says so. The command
exits non-zero when a receipt cannot be read, because the count is then incomplete.
The reaper removes receipts older than 90 days and keeps at most the newest 1024.

Codex ephemeral submissions retain default-on, private diagnostic traces under
`ephemeral/<job>.submission-<random-id>.jsonl` in the configured runtime root.
Normally each trace has three records: `paste-end`, `enter-sent` (including the
actual key, which can be Tab), and `verify` (observed or unverified). Each
record includes UTC and monotonic timestamps, pane identity and the submitted
body's SHA256, plus at most the last 16 KiB of the captured pane. Capture errors
are recorded by exception type; storage errors warn without changing delivery.
Files are created exclusively with mode 0600; appends reject replaced, linked
or permissive files. No trace is collected for ordinary crew sends or unsubmitted typing.

**A signed-out Codex.** When a Codex login is dead (for example, a revoked refresh
token), Codex replaces its composer with its sign-in menu ("1. Sign in with
ChatGPT … 3. Provide your own API key"). `codex login status` can still say
"Logged in", because it reads only the saved file. st recognises the menu before it
types and also during the wait after typing. It never presses Enter on the menu,
because every option there needs a person. It names the launch failure "Codex is
signed out on this host" and writes `ephemeral/codex-signed-out.json`. While that
file stands, admission queues Codex jobs on this host (Claude jobs are not
affected), instead of typing ~30 s into the menu for every ticket. The hold clears
by itself once the job's `auth.json` changes, which a new `codex login` does. When
no auth file was recorded, it clears after 30 minutes.

Aggregate trace retention runs under the existing job-ledger lock in the
regular ephemeral reaper. `st agent spawn --reap --dry-run` inventories counts
and bytes before and after the proposed pruning without changing files.
Unprotected terminal traces expire after seven days; oldest eligible traces
are also removed until the directory fits 256 traces and 16 MiB. The report
includes protected counts/bytes and whether those targets remain exceeded.
Protected evidence can exceed the targets; these are not unconditional disk caps.

Active or in-flight jobs, a surviving or uncertain pane, missing teardown proof,
unreadable/malformed ledgers, future timestamps and `submission_unverified`
incident diagnostics keep their traces. One census uses the configured pane
adapter/socket; failed census means UNKNOWN and retains evidence. Explicit
`retain_submission_traces` in the job ledger or a `<trace>.retain` sidecar also
protects evidence. Create an incident hold under the same ledger lock before
releasing custody; any existing sidecar, even an unreadable one, preserves it.
The reaper inspects only exact submission filenames directly inside `ephemeral`,
never reads their screen contents, and prunes only owner-owned regular files
with mode 0600 and one link. Symlinks, nested paths and other files are untouched.
The directory descriptor is pinned without following links, and file identity
and custody are checked again before unlink. Legacy shared directory/ledger
permissions are retained; world-writable custody is refused. This retention does
not prune job ledgers or archived harness transcripts.

The retained-frame retry gate is **off by default**. With the flag unset or
any value other than `1`, ephemeral launches keep main's existing one
owned-composer Enter/Tab retry, independent of trace retention.
`SHANTY_CODEX_ENTER_RETRY=1`
permits one extra Enter only when a fresh, retained, untruncated `retry-check`
frame proves the complete same body still fills the composer, with no busy
state or follow-up queue and positive current Codex identity. A placeholder,
clipped body, capture/storage error or unknown state refuses recovery. The
`retry-enter-sent` frame records the additional key, followed by final `verify`
(at most five records total). The body is never resent, the existing deadline
is unchanged, and unsuccessful recovery still fails as unverified. Ordinary
crew sends retain their existing owned-composer Enter/Tab retry behavior.
This flag is experimental; source publication does not enable it.

## Codex jobs refuse interactive approval

A controller-ledger-bound live or launching Codex job uses
`approval_policy="never"` in the local TUI.
Unlisted commands that require approval refuse immediately; the job must report
the original refusal or blocked evidence through its existing report command.
No sandbox is widened and no extra command is allowed. Ordinary crew cards keep
their operator-selected approval policy. This prevents an unattended job from
waiting on a human picker after a sandbox-limited read fails. The policy does
not make that read succeed or authorize a retry outside the sandbox.

### Foreign-forge merge handoff

A merge request whose checkout origin names a self-hosted forge is refused before GitHub
reads, worktree creation or pane launch. The refusal names the native
`pr-risk merge --forge <forge-adapter> --repo OWNER/REPO --pr NUMBER` route, which must
prove complete green before execution and read back the merge and exact-main
CI. The handoff includes `--expected-head` with the job's pin; require the native
helper version that implements this option. This remains a handoff rather than
an automatic merge. Operator holds and deployment safeguards still apply.

### Commit checks in source worktrees

For attended source jobs in linked Git worktrees, the launcher installs a
`commit-msg` hook in the standard hooks directory. Only marked job gitdirs
activate it. The hook checks the commit message and staged additions with
the publication scanner. Correct flagged text and commit again. A custom
hooks path or an existing foreign hook is preserved and the launcher reports
the missing early check. Publication independently checks the committed range.

Teardown removes the attended Codex rules file only when its recorded location
and contents still match the job. A changed file or symlink is retained and
the cleanup outcome is recorded in the ledger.

### Deciding whether main moved

A source job told to merge the newest main decides with
`<st's own interpreter> -I -m shantytown.main_check` in its worktree.
Isolated mode keeps an older checkout from shadowing the installed helper. If that
interpreter does not have the package installed, the command names the package's
directory instead and stays isolated. The
command fetches `origin/main` at that moment, with a forced refspec into
`refs/remotes/origin/main`, and prints one line naming the exact sha it
compared against: `MAIN CHECK origin/main=<sha> fetched=<time> head=<sha>
verdict=moved|contained`. It exits 0 when HEAD already contains main, 1 when
main moved past it (merge the named sha), and 2 with `verdict=UNKNOWN` when the
fetch or a read fails. UNKNOWN never counts as "not moved". The job quotes the line
in its result.

Without the fetch, repair jobs reported "main had not moved" and skipped the
merge while main had landed two PRs. They had compared against a local `main`
or an `origin/main` fetched when the worktree was cut, and the PR went
CONFLICTING.

### Regression pass before publishing

Every job that may change source gets one short `REGRESSION PASS` instruction:
tasks, bound hauls, PR repairs and attended triage, on every harness, launched
directly or from the queue. For changed behavior the author reproduces the
defect, names the boundary and the entrypoints that reach it, and tests the
sibling cases plus one valid control before the first publication. A repair
reconciles all earlier in-scope blockers together and tests each failure class
across the affected callers.

Without it, reviews found one variant per round, and each repair answered only
the last example. The instruction is guidance: it adds no gate, review, PR
comment or permission, and the evidence goes in the job's normal report.
Review, merge, apply, read-only, protected triage and dream jobs do not get it,
nor does a job without a source worktree.

### Publishing an existing-PR task repair

Task PR titles use `type(scope): description` without a tracker ID. For public
GitHub repositories, the private job record carries the item binding: omit the
item ID from the PR body. Preflight omits the generated `Bead:` appendix there.
Private repositories and other forges keep the item ID in the PR body. Unknown
visibility receives the public-safe briefing; publication still requires a verified
visibility read. After committing, run repository-wide checks from the job
worktree with `<st's own interpreter> -m shantytown.job_validation -- just check`
(the briefing names the exact interpreter, because a job's system `python3` need not
have shantytown installed; or replace
`just check` with `pre-commit run --all-files`). The runner requires committed
source and checks that exact HEAD in a disposable local clone under `.work/`.
The clone contains the candidate's tracked files, including tracked harness
configuration, but excludes the job's projected kit and instruction-block edits.
This keeps formatters away from read-only projected hooks and excludes generated
instruction whitespace from prose lint. Checks other than pytest still fail normally; a check
that modifies tracked files also fails. For a failing pytest suite, rerun with
`--base-ref <PR/target branch>` before `--`. The runner records pytest outcomes,
computes the merge-base of that ref and the candidate, and repeats the same
command in a second disposable checkout, selecting only the exact failed IDs.
While recording outcomes, pytest test failures return success to the enclosing
check command so its remaining checks can run; their failures remain blocking.
It returns success only when every candidate failure is proven **pre-existing
on base**, including when the base has additional failures. Publish through the
ordinary path and report done rather than blocked for those reproduced failures.
Include a **Pre-existing failures** section in the result and PR body with the
printed IDs marked **pre-existing on base**. New failures block publication. Missing
base tests, skipped tests without a failing setup, collection errors, failed
startup or a timeout block publication. The limit is 2700 seconds per run by
default: complete suites have measured 1027 s and 1346 s with 8 workers on a
shared laptop, so the old 900 s cut them at about 93%. A repository can declare
its own limit as `timeout` (seconds) under `[tool.shantytown.validation]`, and
`--timeout SECONDS` overrides both for one invocation. A job that runs a complete
suite passes `-n auto` to pytest and keeps the default, or a `--timeout` at least
twice its slowest measured run; `-n auto` takes the job's share of the host (see
**Test workers and temp** below). The check command runs in its own process group;
when the limit is reached the runner sends that whole group TERM, then KILL after
five seconds, before the disposable checkout is removed, so no test process keeps
running in a deleted folder. Any process the group still holds after a normal exit
is ended the same way. A run that reached its limit prints `validation limit
reached` with the limit and how to raise it, exits 124, and reports no failure IDs
from the cut run. Unsupported test runners retain
their ordinary failure status. CI stays the judge; no CI or publication gate is
waived. Apply any formatter fixes in the original
worktree, commit and re-test. The live kit is never modified by this runner.

**Test workers and temp.** Several jobs on one host each ran the whole suite with
`pytest -n auto`, and xdist gave every one a worker per core: measured on a 10-core
host with four jobs, the load average reached 129. At spawn st records the job's
share, `max(1, cores // job slots)` (the pool size), and sets it as
`PYTEST_XDIST_AUTO_NUM_WORKERS` in the job's environment, which `-n auto` reads.
The job's start text names the number. `[ephemeral] test_workers` (default `0`) is a
lower cap from the deployment; a larger value never raises the share. A host with one
job slot and no `test_workers` gets nothing set. The validation step sets the same
value from the job's record, lowered by a smaller value in the job's environment but
never raised by a larger one, and caps an explicit `-n` above it through xdist's
`--maxprocesses`. Its output names the command as the job gave it and every setting
st added, and pytest prints a line when an explicit `-n` was cut.

What this does not stop: the cap reads the job from `SHANTY_ROOT` and `SHANTY_AGENT`,
so a job that unsets either, or runs pytest itself outside the validation step with an
explicit `-n`, is not capped. It is a guard against the default and the habit, not a
sandbox. Weighing jobs against each other for CPU is `[ephemeral] cpu_weight`.

On macOS `/tmp` is a symlink to `/private/tmp`. st opens the real parent, so the job's
temp dir and its `pytest` folder are made and removed there too; the `stj-*` folder and
its `pytest` leaf are never followed through a symlink: a leaf replaced by one gives
the launch no temp root, and teardown unlinks the link without deleting what it names.

The same runs left gigabytes in `pytest-of-<user>` under the user's temp root, which no
job owns. A job's pytest temp root is `PYTEST_DEBUG_TEMPROOT=<job temp dir>/pytest`: the
private `/tmp/stj-<hash>` directory st already removes at every job's teardown. Each
validation run makes its own `st-validation-*` folder there (outside a job, in the
temp root) and removes it when it ends. Not under the worktree: there every test's
`tmp_path` had the job's `.git` and `pyproject.toml` above it, so a nested pytest took
the worktree as its rootdir, and a `git` command in an uninitialised `tmp_path` would
reach the job's own repository. The temp root rather than `--basetemp`: pytest empties
a `--basetemp` directory at the start of each run, so two runs in one job would delete
each other's files, while under a temp root each run keeps its own numbered folder.
This repository does not set `tmp_path_retention_policy = "failed"`: that removes each
passing test's `tmp_path` at teardown, while tests that replace `os.scandir` still hold
the patch, and those tests then fail.

Repositories that need dependency preparation can declare a shell command in
their committed `pyproject.toml`:

```toml
[tool.shantytown.validation]
prepare = ". ./scripts/prepare-checks.sh"
```

The command runs with `sh -e` in each disposable checkout before checks. Source
a repository script to retain its exported environment, such as
`ANSIBLE_COLLECTIONS_PATH`, or export variables directly in the command. The
repository owns dependency pins, installation and integrity checks; the runner
does not guess collection versions or cache paths. Existing shell environment
variables are inherited. `--prepare '<shell command>'` overrides the declaration
for one invocation, including when the repository has no declaration yet.
Preparation runs separately on candidate and base so each uses its own committed
pins and checkout paths. Nonzero preparation exits, timeouts, malformed declarations
and an early exit without an environment receipt cannot establish success.
The limit applies separately to preparation and checks for each checkout.

A task spawn may name an existing PR with `--pr N`. Without that flag, it
adopts the single open PR linked by a full PR URL or `owner/repo#N` in the
item description, notes, full comments, or item briefing. Repeated links count
once. Closed, unmerged PRs are ignored. A `--read-only` task also ignores a
merged link. Otherwise a merged link holds the task. Approval of the
current open head holds even a read-only task. Either hold can be lifted with
`--despite-landed REASON`. Several open PRs refuse implicit adoption. Use
`--pr N` to select deliberately. A link to a PR in another repository or forge
is not this job's PR: it is skipped and the task starts a fresh branch.

A link is only a mention, so an open PR binds implicitly only when it belongs
to the item. The PR's title, body or head ref must name the exact item ID, or a
job for this item must have recorded that PR in the ledger, or the head ref must
be the `wt/<job>` branch of such a job. An open PR without that proof is skipped
with a note naming `--pr N`. Auto-written precompact checkpoint comments are
never a binding source, because they quote whatever PRs the agent was reading,
including PRs of other items. An unreadable comment snapshot leaves adoption UNKNOWN and grants no implicit PR
binding. The ledger retains the adoption source and publication binding.

Adoption is never silent: the launch prints `bound to PR R#N: linked from <item>
(no --pr given); pass --no-pr to work without it`, and the `spawned` line names
the PR. For work that must not touch the linked PR, such as a watch of `main`,
pass `--no-pr`. The job then has no PR binding at all: the linked PR is not read,
a previous job's published PR is not resumed, and the ledger records `no_pr`.
A queued ticket keeps the flag when the drain launches it, and so does a retry.
`--no-pr` with `--pr`, or on a job other than `task`, is refused before launch.
`--no-pr` covers the end publication too: every ending, DONE included, pushes
the job branch and opens no PR. The DONE title gate does not apply, since no PR
carries the title. The ledger's `end_publication` records `branch_only: true`,
and the ending reads `end publication: pushed branch only: wt/<job> at <head>;
no PR (--no-pr)`; the item comment says `Branch only: wt/<job>.` with the SHA.
The branch is still pushed: to publish nothing at all, use `--read-only`.
Such an ending never closes the work item: it stays open until a pull request
from that branch lands. See
[What a job does to its work item](#what-a-job-does-to-its-work-item).

#### A pull request that must wait: `--hold`

A new held pull request opens as a draft with the label `hold` and stays a draft:
nothing can arm a merge on it. A person lifts the label and marks it ready, except
where the list of held paths leaves that to an independent review. st
holds the pull request of a task job when one of these is true:

- The job was launched with `--hold`.
- The work item (title, text or acceptance criteria), a member of its haul or
  the `--summary` brief says "opens with hold", or a close form such as "opens as a
  draft with hold" or "open the pull request and add the label hold". st reads this
  at launch. Comments on the item are not read for it, but a Forgejo landing reads
  them (see **Required review**). With `--no-pr` or a read-only job
  it has no effect.
- The job changes a file that the repository lists in `.github/hold-paths.txt`.
  See "The list of held paths" below.

Ordinary task PRs use the normal review and merge gates without an extra
label. The gate checks review exemptions against current evidence. An explicit
hold stays manual even when its kind is `review`. The controller checks the
base branch's protected paths independently and records both reasons when
they overlap. A protected path without custom details gets a `security`
explanation, or the `review` one when its list asks only for a review. Comment
text never authorizes label removal.

A brief that said "label hold" did not work: a job has no command for
labels, so the pull request stood open and unheld until a person set the label.

```bash
st agent spawn --ephemeral --job task --item ID --repo OWNER/NAME --hold
```

The controller's Forgejo draft path only adds labels. Other paths also
post a one-line `hold-v1` comment when st adds the label. The owner
is the role `lead`. With just `--hold`, the kind is `review`, the reason is
"requires manual clearance after review" and the deadline is 24 hours from labelling,
rounded down to a UTC minute. To change these details, give all three options.

```bash
st agent spawn --ephemeral --job task --item ID --repo OWNER/NAME --hold \
  --hold-kind order --hold-reason "lands after the change below" --hold-until 'example/widget#12'
```

The kind can be `order`, `window`, `review`, `security`, `permissions`,
`credentials`, `workflow` or `decision`. Use one public sentence up to 200
characters, without names, hosts or tracker IDs. The end condition is a
pull request to merge, a future UTC minute (`YYYY-MM-DDTHH:MMZ`) within
24 hours, or `decision` for a decision hold. A PR dependency becomes overdue
after 24 hours. Tickets and retries keep these options.

An existing label and its comment are left alone. To explain or renew an
existing hold, preview the comment below and remove `--dry-run` to post it.
Use `--forge forgejo` for Forgejo. This command never changes labels.
The preview says whether st would post or skip. It skips an identical comment
only if st wrote it during the current hold and less than 24 hours ago.

```bash
st repo pr example/widget --renew-hold 15 --dry-run \
  --hold-kind decision --hold-reason "needs a maintainer decision" --hold-until decision
```

When a Forgejo page is invalid, the refusal identifies the timeline or
comments endpoint, the page number and the response shape. An empty
comments list is valid. A null response cannot prove the list is empty,
and an empty timeline cannot establish when the hold began.

If the comment cannot be verified, the label stays. The job result reports
the missing comment even if withdrawing auto-merge or pushing failed.
Before the first post and each retry, st checks for a single application
of the label by its own account during the recorded interval. A replacement
label or a newer trusted explanation supersedes the pending comment.
Immediately before pushing to a held PR, st reads the label again. A missing
or unreadable label stops the push. On GitHub, only
comments from the posting account, owners, members and collaborators count.
On Forgejo the posting account counts. For other authors st ignores a
`hold-v1` comment only when the repository confirms read-only or no access.
If permissions are unreadable, st leaves the comment alone. Automatic path
holds use the same retry process. A successful retry clears only the comment
warning and preserves any label or auto-merge failure.
Retries expire locally at the deadline or
after 24 hours, even if the forge is offline. Renew with a new reason then.

- **New pull request.** No forge creates a pull request with a label in one
  step, so st opens it as a draft, sets the label, and reads the label and the
  draft state back. This applies to the job's DONE ending and to `st repo pr`.
  CI that must run on the ready state needs the `ready_for_review` event.
- **The label is not proven.** If the label call or the read-back fails, the
  pull request stays a draft. A verified final Forgejo publication with a
  confirmed draft keeps DONE when only the label failed. The requester gets
  a `hold missing` warning. Other unproven holds still turn DONE into
  `blocked`. Only a person makes the draft ready.
- **Controller holds on Forgejo.** With `forge_review_token_ref` set, the
  next reap pass matches the live draft’s repository, number, branch and head
  to the verified publication receipt before loading the controller credential.
  It looks up all configured label IDs before posting. A missing or ambiguous
  `hold` prevents every write. If only the second label is missing or ambiguous,
  the controller adds `hold` alone and names the unresolved label in the warning.
  Each label gets a separate POST. It checks the issue labels after each addition. A lost reply
  counts only if the read confirms the labels. An interrupted write is never
  replayed. A warning stays pending until the event store saves it under a
  stable key. Look in `end_publication.hold` for the controller state and result.
- **Existing pull request** (`--pr`, or one the job adopted). st makes sure that
  the label is there before it pushes. On GitHub it also withdraws a merge that
  was already armed before attempting the comment, because an armed merge
  does not read labels again. On
  Forgejo an auto-merge that is already scheduled is NOT withdrawn: cancel it by
  hand. Without a proven
  label the push is refused and the result says that the pull request is not
  held. An ending that publishes nothing also sets the label. The label is not
  set at launch: until the first publication or the ending, the pull request is
  as you left it.
- **Label already set by a review.** st removes only a `hold` label that it set
  itself after a REQUEST CHANGES and that nobody took over. `--hold` takes such a
  hold over: st drops its record of the review hold when the job ends, and an
  approve before that finds the `--hold` job in the ledger. In both cases the
  label stays after the approve and no merge is armed. If st's record is
  unreadable, the hold also stays and the result says so. A person lifts it. A
  `--hold` job that had ended before the review keeps the label too, unless its hold
  waits only for that review (see [Reviewed is not released](#reviewed-is-not-released)).
- The job gets no command to set or remove a label. Its prompt says that st does
  it.
- If `st repo pr` runs under a job name that has no ledger record, st cannot tell
  whether `--hold` was given. It says so, and only the list of held paths
  decides.
- The ledger keeps `hold: true`, `--list` shows `hold`, and a queued ticket, a
  requeued launch and a retry keep it. A new job for the same item does not
  inherit it: pass `--hold` again.
- `--hold` is refused before launch with `--no-pr`, with a read-only job, on a
  job other than `task`, and for a protected (unattended) job, whose publication
  does not go through st.
- On Forgejo the repository must define a label named `hold`; an organization
  label is not found, and the pull request then stays a draft.

##### An approve releases a hold that waits only for a review

On GitHub, a verified approve at the current head marks the draft ready, removes
the hold and arms the pinned auto-merge or merge queue in one step. It does not
wait for green checks: GitHub does that. st does this only when all of these are
proved, and otherwise keeps draft and hold and names the reason in the result:

- The hold record says `release: independent-review`. st writes that when it opens
  the pull request, only for a path match on a list that has the release line.
  `--hold`, "opens with hold", a requested draft, an unreadable list and older
  records do not have it.
- No job on this pull request was launched with `--hold` or recorded another hold.
- st opened this pull request as a draft, against the same base, and the newest
  `hold` labelling is the one it recorded, made by its own login. A label set
  again, a `do-not-merge` label, a pull request that somebody made a draft again
  and a newer `hold-v1` comment with another reason all keep the hold.
- The approve comes from an agent other than the author, also in a repository
  whose review mode is `none`.
- Every other gate accepts the pull request. The release runs after the last of
  them. A change under `.github/` needs a lead's workflow approval, so it stays held.

Each step is read back. If st stops before the label is gone, the pull request is
still held, and the next approve does only what is missing. If the head moves or a
change request arrives while the label is being removed, st sets the label again as
a review's own hold. It removes that one only when the ten minutes of the first
removal are over (see [Reviewed is not released](#reviewed-is-not-released)). If the forge refuses the arm afterwards, the pull request is
ready and unheld, and the next ordinary pass or a lead arms it.

On Forgejo an approve never releases a draft or a hold: there is no queue that
takes a pinned head before its checks are green. The result says that a person does it.

##### Reviewed is not released

An approve answers "was this head reviewed". It never answers by itself "was the hold
released". Every landing on Forgejo, and every auto-merge, queue entry or merge job on
GitHub, asks both questions at the head it lands, last of all before the write. The
second one is asked whenever a record of the pull request shows a hold (its launch, its
publication or its end publication), also when the label and the draft are gone. A
third question needs no record: whether the label history shows a hold that somebody set
again and that a removal by st may have ended. The table is about the second one:

| The record shows | What releases this head |
|---|---|
| no hold | nothing is needed |
| kind `review` (plain `--hold`, or words on the item such as "opens with hold"), or a list of held paths with `release: independent-review` | an approve of a review that somebody asked for, or a release event |
| kind `decision` | a release event **and** the administrator's signed disposition |
| every other kind, a list without that line, or a kind that is not stated | a release event |
| it does not say whether there was a hold, or there is no record of the job | a release event |

- **A release event** is in the forge's own label history: the hold was set and then
  removed, the removal is newer than every recorded hold and every labelling, and
  this head was the current one when the label went. That last part needs older
  evidence: a push in the history, a recorded review of this head, or a record of its
  publication. A head pushed later needs its own release. A label set again is a new
  hold. st never guesses from the label being gone now: a history without a hold, with
  events that have no usable time or order, or one that could not be read keeps the
  head held.
- **A review that st started by itself** counts as a review and releases nothing. The
  first line of a shared review result says `review asked for: yes` or `no`. A result
  that does not say it, from an older st, releases nothing either.
- **A release replaces no review**, and no approve replaces a disposition.
- **A removal by st is no release.** After a REQUEST CHANGES st sets its own hold label
  on GitHub, and an asked-for approve removes it. st keeps the label while a record of
  the pull request shows another hold which that approve does not release, or while a
  record is unknown or unreadable. That includes a hold that was released before the
  refusal, because a label set again is a new hold. The result names the hold that keeps
  the label. Remove it by hand once that hold may end.

  Before st removes its label it writes a comment on the pull request and reads it back.
  The same applies when an approve opens a draft that waited only for its review:

  ```text
  hold-removal-v1 {"forge":"github","repo":"OWNER/REPO","pr":NUMBER,"head":"HEAD","event":ID,"attempt":"RANDOM","note":"..."}
  ```

  `event` is the label event that set the label. The comment opens a window: ten minutes
  from its own time on the forge, and five seconds before it. Each attempt writes its own
  comment and removes the label only inside that window. st looks at a clock that also
  counts the sleep of the host, and after eight minutes it removes nothing. The label also
  stays if the comment does not read back, if auto-merge is on, or if the pull request is
  in the merge queue, because then the forge would land the head without asking st.
- **No removal inside a window is a release**, whoever did it and whichever label it ended.
  A person who removes the label in these minutes has to set it and remove it once more
  later. The held line says from what time on a removal counts.
- **Nothing lands while a window is open**, because the removal may still be on its way.
  Only the process whose own removal has returned goes on at once, after it has read the
  history and the comments again. If st stops there, or if the reply is lost, the next pass
  behind the window lands the head. Nobody has to act, unless another hold stands.
- **A hold that was perhaps used up stands.** A forge cannot remove a label on a condition.
  A person can take the label off and set it again just before the removal by st arrives,
  and that removal then ends the new label. So each landing looks for a removal inside a
  window that ended anything else than exactly the label event which every comment of that
  window names. Such a head is held, also without any recorded hold, at every later head,
  and after st has set and removed a label of its own. It ends when the label is set again
  and removed outside every window. If st is still there, it puts the label back. That one
  belongs to the person: st keeps no record of it, and no approve removes it.
- **Every landing reads the label history for this**, first the history and then the
  comments. A pull request on which nobody ever set the hold label costs that one read and
  no read of the comments. A history or a list of comments that could not be read
  completely, or that is ambiguous, keeps the head held, also when no job recorded a hold.
  On GitHub the number of comments must match the pull request's own count.
- **Such a comment can only hold.** Anybody can write one. It releases nothing and replaces
  no review or disposition. One that is broken or edited names no label event, so a removal
  inside its window leaves a hold that stands.

- **Only the administrator ends a decision hold, and only with a signature.** The author
  name on a comment proves nothing, because the writer chooses it. Where all agents
  share one Unix user and one signing key, that key proves the host and not the person.
  So these never count: a comment without a signed receipt, whoever its author seems to
  be; a lead or a job; a copied, quoted or changed text; any key but the one key that
  the policy gives to the administrator; that key too, if it is also one of the host's
  pinned signer keys.

  The proof is a native signed receipt, checked as in
  [Executing signed decisions](decision-execution.md). The root-owned
  `/etc/shantytown/decision-executor.json` must be enabled and must name the crew
  member with the role `administrator` in its field `administrator`. The administrator
  signs this option on a decision card of the work item, and the executor writes the
  comment that points to the receipt:

  ```text
  Landing disposition: FORGE OWNER/REPO#NUMBER@HEAD may land
  ```

  `FORGE` is `github` or `forgejo`, and `HEAD` is the full head. The signature covers
  the work item and this whole line. The receipt must be newer than the newest hold, a
  label set again included. A comment that starts with the same line and `withdrawn` in
  place of `may land` takes back every older receipt. It needs no proof, because it can
  only hold.

  **Without such a policy no comment ends a decision hold.** That is the ordinary state
  of a host. The held line then says that the author cannot be verified there. The
  administrator decides, and uses the normal reviewed merge path directly: no gate,
  review or check is skipped on that path. st installs no policy and no key.

A held line names the pull request, the head, the job, what is missing and the one
action that helps. For an old record that is: have the head reviewed, then set the hold
label once at that head and remove it again. No record becomes "no hold" by its age.

**What this does not prove.**

- With one shared forge login the history shows *that* the label was removed,
  not who did it. So st does not say who.
- The time of a signed disposition is the one that the store named in the policy
  recorded. The signature covers only the deadline before which it was recorded.
- The ten minutes are a limit for st and not for the forge. If the forge carries out a
  removal after the window, because it kept the request that long, or because the host or its
  virtual machine was stopped between the last look at the clock and the sending, that
  removal reads as a release by a person.
- Whether a window is still open is asked of this host's clock, and the window has the time
  of the forge. A host whose clock is ahead can land before the window is over. One that is
  behind waits longer.
- Who lands without reading these comments can land inside a window and after a hold was
  used up: a person, another merge tool, or an older st. An older st also removes labels
  without such a comment, and that still reads as a release. Update st on every host that
  lands or removes labels.
- st cannot see that somebody deleted such a comment, or edited it so that no line of it
  starts with `hold-removal-v1`. Its window is then gone.
- If a forge shows a removal or a comment late, st judges by what it was shown. On GitHub
  the number of comments gives away a list that is behind, but not if that number is behind
  too. A label history that is behind gives itself away only if it ends with a label that
  the pull request does not carry.
- After a refusal st sets the label, and the newest label event under its own login counts
  as its own. If a person with the same login sets the label in the same moment, the forge
  records one event, and st takes it for its own. Nor does the forge record anything when a
  person sets a label that is already there. To keep a head held past the approve, launch
  with `--hold`, or remove the label and set it again.
- A hold that is set after a landing took its last look does not stop that landing.
- Anybody who can comment can hold a head for ten minutes, and longer if the label is
  removed in that time.
- The hold of a job that repaired another job's branch is seen only on the host that
  ran it.

##### A finished held draft asks for its own review

The PR lifecycle producer skips drafts, and what has to wait for a review opens as a
held draft. With `[ephemeral] review_handoff = true` (default `false`) the task job
that published the draft asks for the review itself. There is no timer: the request
is part of the job's recorded result, and the queue drain that runs when a job ends
decides it.

A request is recorded only when the job's own ledger record proves the publication:
verdict `done` with `--item-outcome waits-for-merge`, and a final, verified
publication whose item, repository, number, branch and full head agree everywhere.
Unfinished haul members, `--no-pr` and read-only jobs record none. Switching the key
on covers jobs that end from then on. It does not look for older drafts.

Before a ticket is queued the drain reads the pull request, its verdicts and the work
item. This can only stop the review; no text on the pull request can ask for one:

| What it finds | Result |
|---|---|
| closed, merged, or another head | `superseded`; the newer publication has its own request |
| not a draft, no hold label, an outside author, a fork, another branch | `declined` |
| label `no-review` or `wip` on the pull request or item, a WIP title, a closed item | `declined` |
| a hold of kind `order`, `window` or `decision`, or no record that st held it | `declined` |
| a review that runs, waits or already has a verdict at this head, or a ticket that was cancelled | `covered` |
| three review rounds used | `capped`, raised once to the administrator |
| another task or triage job on the same item or pull request | waits, without reading the forge |
| anything unreadable | UNKNOWN: waits 5 minutes, doubling to 4 hours |
| 8 failed reads, or 24 hours | `expired`, raised once to the administrator; `superseded` and quiet if one last read proves that the pull request is closed or its head moved |

Waiting requests start no process. They are looked at again by the next drain after
their delay, and `st agent spawn --list` shows them with the reason.

The result is one ordinary review ticket. Budget, harness choice, pool size, pause,
priority and expiry are those of every ticket, and a draining or switched-off pool
takes none. The step has the same event id as the lifecycle's own review of that head,
so a draft that becomes ready later is not reviewed twice.

A ticket can wait for hours, so each launch from the queue reads the pull request and
the work item again:

- It drops the ticket if the pull request is closed, its head moved, either side now
  has a `no-review` or `wip` label, the title starts with WIP, or the item is closed.
- If one of these facts cannot be read, the ticket stays queued and is tried again
  later. Nothing launches on a guess.
- Removing the mark later does not ask again for the same head. Start the review by
  hand, or use `st agent spawn --requeue TICKET`. Both are requests by a person, so
  the marks do not stop them and their approve releases holds as usual.

An approve from such a review changes nothing on the pull request: draft and hold
stay, the landing state is `held`, and the result goes to a lead, who lifts them. This
also applies where the hold says `release: independent-review`, because nobody asked
for this review. Reviews started by a person or the lifecycle release as described
above. Once draft and hold are off, the ordinary landing applies.

Forgejo drafts are not covered: no such review is queued there. The landing step keeps
the rule for both forges all the same. On both, such an approve also does not release a
hold that only a job's record still shows, not at that moment and not at a later event.
It stays a review of the head: after a
[release event](#reviewed-is-not-released) the head lands without a second one.

**Going back to an older st.** A version without this feature does not know that a
ticket or a running review came from it. It treats the approve as one somebody asked
for, and that can release a hold marked `release: independent-review` and arm the
merge. It also refuses the whole configuration over the unknown key. So, on every
host, before you install the older version:

1. Run `st agent spawn --pool drain`, so that nothing new is queued or launched.
2. Remove `review_handoff` from the configuration.
3. Find what is left. `<root>` is the state root:
   `grep -ls st:held-draft-published <root>/ephemeral/queue/q-*.json <root>/ephemeral/eph-review-*.json`
4. Cancel each ticket it names with `st agent spawn --stop q-...`. Let each review job
   that still runs finish, or end it with `st agent spawn --stop NAME`. Ended jobs
   stay in the list and need nothing.
5. Install the older version, then run `st agent spawn --pool resume`.

Requests that still waited on a job's record are ignored by the older version. No
label or draft has to be changed.

##### The list of held paths

`.github/hold-paths.txt` names the files whose pull requests are held:
one pattern per line, with the rules of `.gitignore`, and `#` for comments.

- The line `# release: independent-review` says that these paths wait for one
  independent review and nothing else. Without it a person lifts every hold.
- st compares it with the changed files when a task job's pull request opens,
  and again when the job pushes to a pull request on its own branch.
  A rename counts for the old and the new name. A crew member's own `st repo pr`
  is not affected.
- st reads the list from the base branch. A pull request cannot take its own
  files off the list, and the one that adds the list is not held by it.
- A repository without the file has no path rule. A list that is there but has
  no pattern or cannot be read, and changed files that cannot be read, hold the
  pull request.
- A repair job that pushes to somebody else's pull request does not add the
  label by this rule.

#### Task briefs and read-only jobs

`--summary BRIEF` (or `--summary-file FILE`) on a task launch is the task brief.
The job receives it verbatim, and the ledger and the queue ticket keep it, so a
dry run, a direct launch, a queued launch and a retry all deliver the same text.
A brief over 6000 bytes is refused, never truncated. Other job kinds refuse
`--summary` at launch. A retry keeps the original brief.

`--read-only` needs a brief and makes the job read and report only:

```bash
st agent spawn --ephemeral --job task --item ID --repo OWNER/NAME --no-pr \
  --read-only --summary 'Assess X offline and report the gaps.'
```

- The job gets a read-only prompt instead of the task prompt. The item is
  background data, and its acceptance criteria are not the job.
- st refuses `--publish`, PR creation, receipts and every other st command that
  may write, from that job. Its ending makes no snapshot commit, pushes no branch
  and opens no PR. Cleanup never pushes its commits to a rescue branch. Anything
  it wrote stays in the worktree and the result names it.
- Reading a hold stays allowed, because build wrappers ask before every build:
  `st fleet hold NAME`, bare or with `--status`, `--launch-status` or
  `--builds-status`. Every other hold option is refused, also next to one of
  these. A refused status question exits 2 (could not tell), never 1, which
  would read as "held".
- Its verdicts are `done`, `blocked` and `failed`. The result never counts as
  finishing the item: it does not hold later task jobs or recommend closure.
- Claude jobs lose the edit tools and the usual `git`, `gh`, `st` and `sd` write
  commands. Codex jobs get the same command rules and no writable Git directory.
  Other harnesses and unattended jobs are refused before launch.
- Every git the job starts, also from a script or a test, gets settings that refuse
  a push. Fetches over ssh and from public addresses still work, and so do pushes to
  a local folder. [What they close](#what-a-read-only-job-can-still-push) is below.
- A linked PR is still bound for reading unless `--no-pr` is given.

These controls stop a job that misreads its request. They are not a security
boundary: an attended job shares its operator's credentials, and a command
pattern cannot match every spelling of a write.

#### What a read-only job can still push

The settings are environment variables (`NO_PUSH_ENV` in `shantytown/read_only_job.py`).
git starts ssh only to read, whatever remote, `pushurl` or `pushInsteadOf` the address
came from. The command must be `git-upload-pack` or `git-upload-archive` with one quoted
path and nothing else, so a `--receive-pack` that begins with a reading program is refused.
So is a fetch from a path that holds `'` or `!`, or one with its own `--upload-pack`.
Other push addresses are rewritten to one that does not exist, and git has no stored login.

| Push | Result |
|---|---|
| ssh: `url`, `pushurl`, any remote, also one added later, `pushDefault`, `pushInsteadOf`, `insteadOf`, a full address on the command line | refused; ssh is not started |
| https: `url`, any remote, a full address on the command line | refused; the address is rewritten |
| https: a `pushurl`, or a `pushInsteadOf` in the checkout | **reaches the forge** without a login, which refuses it |
| the same, with a login in the address, in `.netrc` or in `http.extraHeader` | **not closed** |
| `git://`, or a local folder that is another checkout | **not closed** |
| a command that clears or replaces these variables | **not closed** |
| a `core.sshCommand` in the checkout that itself pushes: a read starts it as it is written | **not closed** |
| `gh`, `curl` or `ssh` with the operator's login | **not closed** by these settings; the command rules above cover only some spellings |

A fetch from a private repository over https fails too, because it needs a login. The
rows that are not closed need a separate Unix user for jobs.

A brief that says `read-only`, `no publication`, `no code changes` or `do not
publish/push/commit` refuses to launch until the caller passes `--read-only` or
`--no-read-only`. Use the second when the brief only mentions read-only work.

If adoption would bind a PR, the launcher checks the task brief (`--summary` or
`--summary-file`) and the item's description, notes and newest comment for
phrases that exclude PR work. It skips the title.
A match in the description or notes blocks implicit adoption on every launch
until you remove the phrase, even if it appears in an example. A match in a
comment lasts only until the next comment, including an automated job result.
Older comments can still supply PR links. For a main-only watch, pass `--no-pr`
on each launch so later comments cannot change the target.

On a match, nothing launches. The refusal names the phrase, the PR and the
texts that link it. Pass `--no-pr` to work without a PR or `--pr N` to bind
one deliberately. The launcher recognizes `main-only`, `exact-main`,
`--no-pr`, `no PR binding`, `PR binding excluded`, `exclude the PR`, and
`do not bind/touch/work/push to the PR`. A bare "no PR yet" does not refuse. The
ledger's `pr_adoption.sources` lists every text that linked the adopted PR.

At launch, an attended task job with an existing PR records its internal,
same-repository head branch and SHA as its publication binding. The forge API
must identify both head and base repositories as the requested repository;
author association is not proof of branch ownership. An explicit `--head`
must equal the API head SHA. Fork heads and base branches remain refused. The job starts
the repair from that SHA in its own worktree. The local branch name carries no
authority (aegis-js1): any branch except a local `main`/`master`, or a detached
HEAD, may hold the repair. Publication is decided by the worktree, the tested
SHA, the pinned head's ancestry, the lease and the read-back. Older jobs without
this binding must be respawned.
After focused tests pass and the repair is committed,
an attended task job runs `st agent spawn --publish --head SHA`. The controller
resolves that job's existing PR and updates its actual in-repository head ref,
using a hook-preserving fast-forward update of the immutable tested SHA, with
an explicit old-SHA lease enforced by the receiving Git ref. An intervening
ref change refuses even if an ordinary fast-forward would succeed.
It checks source/origin/push URL, the existing clean-source gate (including provisioned kit and private
scratch), PR ownership/ref, ancestry and a fresh PR
binding against the launch pin before the push, then reads back the exact remote SHA. Forks, base
branches, moved bindings, failed hooks, divergence and unknown acknowledgements
do not pass. Inspect the remote before retrying an uncertain write.
After the remote head is verified, the job writes a bounded publication receipt
under `.work/publication-receipt.json` in its own checkout. The command reports
`publication receipt pending supervisor merge` with that path. It does not take
the shared controller ledger lock. At report handling or the next tend pass, the
supervisor checks the job, repository, PR, branch, local HEAD and fresh remote
head against its ledger before recording the publication under the ledger lock.
A mismatched receipt is retained for inspection without changing the ledger.

A damaged receipt holds only its own job. Damaged means that the file is empty,
cut off, too large, of the wrong types, not a regular file, or names another job,
repository or pull request. The reap pass then prints
`<job>: publication UNKNOWN: <reason>; receipt file and slot retained`, goes on
with the other jobs, and `st agent spawn --reap` exits with "cannot tell". It does
not count the job as published, does not change or remove the file, and looks again
in the next pass. The reap pass does not end such a job, also when its pane is gone
or its deadline has passed. The job's own report, its Stop hook and
`st agent spawn --stop <job>` still end it. An administrator therefore reads the
file, then repairs it or stops the job. A sound receipt that the forge does not
confirm holds nothing: the pass prints `publication receipt retained` and the job
ends by the normal rules.

Any other error while the pass handles one job is contained in the same way. The
pass prints `<job>: state UNKNOWN (<error>); left to a later pass` and goes on.

The supervisor binds the remote head it re-reads, not the job's cached receipt
head. A job may push again after its tested head, for example a docs commit
after the fix. When the remote head fast-forwards from the receipt head and is
in the job's checkout, the supervisor records the remote head. It also records
`tested_head` and a `delta` that lists the commits, the files and whether the
change is docs-only. The note names both heads and says `docs-only delta` or
`UNTESTED code delta`. Any other remote head is refused, and the refusal names
both SHAs.

A receipt for a PR may carry `title_kept`, the outcome of the job's last title
request at that PR and head. `true` means that the PR kept its existing title.
`false` means that the PR carries the requested title. An absent field means that
the outcome is unknown. The reader accepts only a JSON boolean and refuses
null, numbers and strings, and it refuses the field on a branch-only receipt. When
the supervisor records a later head than the tested one, it drops the field.

A job's `--publish` writes the field only when `[ephemeral] receipt_title_kept` is
`true`; see [configuration](configuration.md) for the rollout order. It writes no
value when the metadata update was refused, whether the title or the body caused
the refusal. When redaction changed the requested title, it writes `true` if the PR
kept its existing title, and no value otherwise, because the PR then does not carry
the title as requested.

A `--publish` that asks for no title keeps the previous value for the same PR and
head, with or without a new body. If that new body is refused, the previous value is
dropped, and a later `--publish` without a title does not bring it back. A `done`
ending that leaves the title alone keeps the value. A different PR or head drops it.
The command's own output is unchanged: there, `title_kept` is the sentence that says
why the title was kept.

The supervisor clears any earlier publication refusal only when it records the
verified receipt; the publishing job does not mutate the controller ledger after
a successful push. Pending receipt delivery alone does not make a verified
publication blocked.

Progress updates on already held work and comments do not need the host plate
admission lock. Assignments and updates that could consume a new slot still use
the serialized capacity gate, including reactivation of deferred work.

The job must report the verified publication and test evidence; new work keeps
the existing own-branch/new-PR flow. The action does not run tests, change trust,
force updates or grant protected UID jobs a publication capability.


Auto-merge policy prerequisites: before admission the controller reads the PR's
actual base branch and repository settings. Disabled auto-merge reports an explicit
BLOCKED reason for the repository owner (including rikuy and NeuralAmplifier);
it does not change settings. Without a merge queue, legacy required checks must
be nonempty and enforced for admins. Missing/unreadable protection, optional-only
CI, admin bypass, and ruleset-only policies whose bypass coverage is unproved
refuse admission. This deliberately leaves seeds/shuttle blocked until their
owners provide enforced checks; approval alone cannot merge pending or red CI.
Queue branches use GitHub's queue without `--admin`. Quipu's active queue ruleset
27031319 has no bypass actors, although its legacy checks exempt admins. The
native CLI contract sends this request through the queue; an actual pending-CI
Quipu observation remains required before claiming its runtime acceptance.
See https://cli.github.com/manual/gh_pr_merge .

The explicit `--squash` selects squash history on non-queue repositories;
queue repositories use the queue's configured method. This is intentional.
The Chaski scheduled producer has no head-seen cache: a draft emits no event,
and the next ready observation at the same head emits its first auto-merge action.


Scheduled GitHub admissions in `pr-events.jsonl` carry `auto_merge_execution`
alongside the event ID, repository, PR number, full head and existing detail.
Its `kind` is `observed-existing` when the controller found an existing admission,
`fresh` when it read `unarmed`, ran the pinned command with exit zero and verified
admission, or `reconciled` when a nonzero exit was followed by verified admission.
The `before`, `command` and `after` fields record the evidence without command
output. A fresh request can leave the PR armed or queued. Only `after=merged`
confirms a merge, and the receipt cannot establish which actor caused it.
Treat `unknown` (including an unverified result or a queue jump) and missing
evidence in older rows as insufficient for attribution.

Same-head redispatch is intentional (aegis-cx2, Dearing c38): a lost reply may
be followed by another exact-head request if the native read still says unarmed.
Every request retains the identical `--match-head-commit` pin. GitHub treats a
second enable/queue/merge for that head as already admitted or refuses it;
it cannot create a second merge or retarget another head. The controller first
reads state and, after a nonzero command result, reconciles through the same
strict identity/head/queue/merge observer. Error text alone never proves admission.
A durable no-resend ledger is not required under this native idempotence contract;
a forge response violating that contract invalidates this disposition.

Release bot authors must appear in `[ephemeral].release_bots` (default:
`github-actions[bot]`, `release-please[bot]`, `release-plz[bot]`; an empty list
disables the exception). They must have forge type `Bot`, use a `release-please--`
or `release-plz-` branch in the target repository itself, and supply a complete
inventory of fewer than 100 modified files. Patches may change only version
metadata and append changelog entries; missing or truncated patches, forks and
implementation changes remain outside contributions. The guard rereads the head and base
after fetching the files and reads complete metadata at the immutable merge-base and
head commits. Parsed manifests may change only their own package version; lockfile
changes must match that package's name and old/new versions in the sibling
manifest. Dependency versions, ambiguous package identities, duplicate JSON keys,
and missing file contents are refused. Python `__version__` changes must be literal
module assignments, with no trailing statements or expressions. Workspace-inherited
versions without a concrete package version are not admitted. These content and
author predicates remain available to the legacy merge gate, with its head-green
check, configured review policy and outstanding change requests. The shared cx2
arm reserves generated release branches for release-automerge as described below;
a version-only author exception never waives publication admission.


Generated `release-please--…` and `release-plz-…` branches belong to
release-automerge. The shared cx2 arm declines these namespaces for bot and
crew authors, including when a release lane is paused or unenrolled; it never
enables native auto-merge for them. This conservative exclusion grants no
release authority. The release lane retains its quiet-window and one-way
publication admission; #851's version-only content predicates remain available
to the legacy gate. Ordinary branches keep their existing cx2 admission.

Quipu's `scripts/ci/change-class.py` and `ci/change-classes.yml` control which
checks run and require independent review and manual landing. The shared arm
refuses edits and renames involving either path, including in `none` mode or
with an APPROVE verdict. For Quipu it requires a complete, unique file listing
of at most 100 files and re-reads the PR's head, base and identity before arming.
Missing or larger file evidence stays manual. Other repositories retain their
existing admission rules.

## Job tool-shell environment (aegis-js1)

A Codex task job's tool shells get owner-only (0700) directories in
`<worktree>/.work/job-env/`: `ANSIBLE_LOCAL_TEMP` and `ANSIBLE_REMOTE_TEMP` use `ansible-local/` and
`ansible-remote/`, `ANSIBLE_HOME` uses `ansible-home/`, `npm_config_cache` uses
`npm-cache/`, `UV_CACHE_DIR` uses `uv-cache/`, `CARGO_HOME` uses `cargo/`, and
`GOCACHE` uses `go-cache/`. Cargo fetches into its private registry using the
existing sandbox network policy. These paths avoid read-only caches under HOME.

For a Claude job with a worktree, st sets `UV_CACHE_DIR` on the launch line.
A nonempty `UV_CACHE_DIR` in the `[env]` table of `shantytown.toml` wins.
Otherwise st replaces any ambient value with `<worktree>/.work/job-env/uv-cache/`.
A symlink anywhere below the worktree on that default path prevents launch.
Claude jobs that never run uv create no cache. Codex task jobs get the path
from st's tool-shell environment above, independent of the Claude override.

uv keys editable environments by project path, so a shared cache kept a
separate environment for every worktree. With the default per-job path,
removing the worktree removes the cache. Cleanup also removes `uv-cache/`
from retained trees only when the job recorded a fresh default path before
launch, the cache tag is present, Git confirms no tracked files, and the
cache is idle. Cleanup unlinks wheel links without following their targets.
Pre-existing directories and Claude overrides are excluded from this cleanup.

With uv 0.10.2, the first `uv run --no-project --with-editable . --with '.[test]'`
for this repository's tests took 1.2 seconds and wrote about 80 MB to an empty
cache. Allow about 320 MB for four concurrent cold runs in the pool's existing
disk floor on the worktree filesystem. The launch check measures current free
space. It makes no separate reservation for future cache writes.

By default, `TMPDIR` uses `/tmp/stj-<16 hex digits>`, derived from the job name and workspace.
Its 25-byte path leaves more than 40 bytes within the 108-byte Unix socket limit.
The controller creates it with mode 0700 and opens it with `O_NOFOLLOW`; a symlink,
foreign owner or unexpected mode refuses launch. It is an explicit writable root
and teardown removes it even when the worktree is retained. Uncertain cleanup
preserves the directory and records that result. The worktree scratch is excluded
from the clean-tree check.

For attended Codex source jobs, set `[ephemeral] scratch_parent` to an existing
absolute directory owned by the controller user with mode 0700. Use letters,
digits, underscores, dots, hyphens and slashes only, with no symlinks.
Set `scratch_jobs` to a positive integer for a concurrent trial or `"all"`.
An empty parent or a count of zero or `""` disables placement. Launching and
ending jobs count until teardown. `scratch_min_free_gb` sets the minimum free
space in GiB at launch. Even at zero a full disk falls back to the default.
Disabled placement adds no scratch fields to the job record. When enabled,
the record gives the selected `scratch_tmpdir`. A full allocation, unsafe
path or creation failure also logs and records `scratch_fallback`.

Only the private job subdirectory becomes an additional writable root.
Queued tasks use the same placement policy when the pool admits them.
Launch checks the sandbox arguments against the job record. If the record
write fails, the controller rolls back only the empty directory it created.
Teardown checks its recorded device and inode, owner and mode before removal.
It leaves the whole directory untouched if it cannot read the Linux mount
table or finds a mount at or below the job directory, including a bind mount.
It stops if an opened directory is on a different device.
It can restore owner write access on read-only cache directories without
following symlinks. The record reports `removed` after verifying absence,
`none` for an already absent directory, or `kept` with the reason.
Runtime sockets keep the short path below. Tools creating their own sockets in
`TMPDIR` still need a short parent to fit the Unix socket limit.
Claude scratch and standing sessions are unchanged.

`scripts/clean-job-tmpdirs.py --root <st root>` counts leftover directories, such as
those from test runs before the suite cleaned up after itself. `--apply` removes them.
Name every st root on the host. It removes only a directory that is empty or holds
nothing but the `run` links described below, has not changed for a day, belongs to no
unfinished job and is not named or opened by a running process. It never deletes
recursively, so a directory with files in it always stays.

`XDG_RUNTIME_DIR` is `/tmp/stj-<16 hex digits>/run` (0700). Its `bus` and
`systemd` entries are symlinks to the same names in `/run/user/<uid>`, so
`systemctl --user` and `systemd-run --user` can find the user manager. systemd
259 reaches the user manager only through `$XDG_RUNTIME_DIR/systemd/private`; a
runtime dir under the worktree pushed that socket path past the 108-byte limit
and `systemd-run --user --scope` failed with E2BIG before it connected. Anything
else a tool writes under `XDG_RUNTIME_DIR` stays job-local.

That fixes the path only. Codex's workspace-write sandbox runs tool shells in
their own PID namespace, where the manager's peer PID reads as 0 and sd-bus
refuses the connection ("No data available"). So a memory-capped
`systemd-run --user --scope` still fails inside a sandboxed Codex tool shell.
Claude job shells are not namespaced and run it as-is. These settings reach tool shells through
`shell_environment_policy.set`; Codex's own process and socket are unchanged.
The launch allowlist accepts only the declared environment keys and path shapes.

For a capped rehearsal, add `--memory-max 16G --memory-swap-max 0` to
`st agent spawn --ephemeral`. **The cap covers the entire job pane. Reaching
it can kill the agent too.** Each flag is optional. Sizes are integer bytes or
binary K, M, G or T. Memory must be positive and zero swap disables swapping.
Omitted properties retain their normal pane settings. The controller sets
the requested properties on the exclusive scope before starting the runtime,
then records the scope, requested values and read-back in `memory_scope`.
An unavailable scope or unverified limit refuses the launch and tears it down.

Ephemeral Codex jobs (including reviews) also receive `CARGO_PROFILE_DEV_DEBUG=0`
and `CARGO_PROFILE_TEST_DEBUG=0` in their tool shells. `CARGO_BUILD_JOBS=2` and
`RUST_TEST_THREADS=2` bound parallel compilation and Rust test threads per job,
so concurrent jobs do not each consume every CPU. An existing operator value
for any of these variables wins. These scalar build settings are separate from the
scratch directories and add no writable roots. Rust job briefs request only the
needed crate, test target or filter, avoiding whole-workspace `cargo test --no-run`
unless the item explicitly asks for the full suite.

The task briefing names `uv run --no-project --with-editable . --with '.[test]' python -m
pytest ...` for a Python repository that declares a `test` extra, so a repository's own
declared test dependencies (for shantytown, pyshacl) are present without changing the
job's Python.

## Per-repository job bounds (aegis-js1)

Local deadlines default to one hour for review and merge, two hours for
triage and six hours for task jobs. Registry profiles supply their own defaults.
An explicit global lifetime overrides these defaults.

On the next pass after a Codex turn completes with the structured error
`usage_limit_exceeded`, the reaper ends the job with cause `usage limit`.
A later turn clears the error. Quoting the message has no effect. For jobs
eligible for the capacity queue, teardown returns the job at the same attempt
number. The ticket waits until the reported reset, or five minutes if no
future reset can be parsed. The next drain releases the hold early if a Codex
job started after the hold on the same account has completed a turn or reported
a result without hitting the limit. The drain uses local job records only.
Tickets without a recorded account keep their original wait. The 24-hour
expiry starts when the wait ends.
Apply jobs, alert jobs and jobs tied to recruiter or workflow authorization
require fresh admission.

The reaper also ends a live job as failed with cause `idle timeout` after
30 minutes without a completed turn or a write to a nonempty job transcript.
The clock starts at spawn. With no readable transcript, only completed turns
reset it. This check remains active even with the deadline disabled. A long
silent command can therefore time out. Publish-first tasks follow the usual
checkpoint path before teardown, pushing unfinished work without opening a PR.
When commits exist and no PR shows them, the result headline (item comment, stop
event and live wake) adds `work kept: branch <branch>, commit <sha>` and says
whether the push of that commit was verified. If the final push was not verified,
it names the last pushed commit, the newer commit in the job worktree, or both.
Resume from that branch instead of starting again. A job without a commit keeps the plain headline.

The task briefing tells jobs not to wait for a build hold. The job runs the checks
that need no heavy build, commits, pushes, opens the PR, states that CI is the first
build, and reports `done`. A background wait ends the turn, and the idle timeout
then ends the job as failed. CI and the publication gates still apply.

`[ephemeral.limits.<job>]` sets a job type's `lifetime_minutes` and `max_turns`.
`[ephemeral.repo_limits."<owner>/<name>".<job>]` overrides those bounds for one
repository's jobs of that type only. Each key falls back to the job type, then to
the global bound. For example, quipu's full `just check` outlasts a 40-turn task
bound, while quipu reviews stay short:

```toml
[ephemeral.limits.task]
lifetime_minutes = 90
max_turns = 40

[ephemeral.repo_limits."intigraph/quipu".task]
lifetime_minutes = 150
max_turns = 80
```

Keys must be `owner/name`, job types must be known, and values must be integers >= 1;
anything else refuses at load.

### Tracked skill generator output

Repositories whose generators update committed skills can opt in to individual
file write access for attended Codex source jobs:

```toml
[ephemeral.repo_limits."owner/repository"]
writable_tracked = [".agents/skills/"]
```

`writable_tracked` defaults to an empty list. Entries must be directory prefixes
under `.agents/skills/`, with a trailing slash; a narrower skill directory is
also accepted. The controller binds the declaration to the repository's job
record and expands it in that job's own worktree when creating its sandbox.
Only existing regular files committed in `HEAD` become individual writable
roots. Symlinks, symlinked parents, hard links, directories, newly staged files,
untracked files and new paths receive no allowance. Hooks, settings and other
paths outside `.agents/skills/` retain their existing protection. No directory
is opened for file creation, so generators must update existing files in place
rather than replace them by renaming a temporary file. A changed declaration
requires a new job; an existing job's sandbox is never widened.

### PR repair checkout before provisioning

For an attended PR-bound source job, the controller creates the worktree at
the exact head in its launch publication binding before writing settings,
projecting skills, constructing the sandbox or starting the harness. An
explicit requested head must match that binding. A missing commit refuses
launch rather than falling back to the default branch. The trust guard checks
the controller-selected base bytes and still rejects later trust-surface edits.

This lets a PR change tracked `.agents/skills/` files without asking the job to
check them out through a read-only sandbox path. Skill selection and pruning
retain their existing rules, and repository files are never replaced by kit
links. Repositories without that directory still receive their usual kit.
Sandbox write permissions are unchanged. An existing worktree at another head
refuses with `head-move-needs-controller`; it is never reset or switched in
place. PR repair prompts require a fresh controller launch for later head
moves, and attended Codex rules refuse `git switch` and `git checkout` with that
named reason. This does not prohibit merging the current base into the repair
branch. Fetch origin, merge the base, resolve conflicted paths by editing or
`git restore --ours --worktree -- <paths>` (or `--theirs`), then stage and commit
the merge. This keeps the leased PR head as an ancestor without switching
branches. Publication still requires the unchanged remote lease and a tested
fast-forward descendant. Fork and outside-contributor PRs remain excluded
from automatic repair discovery.

## Unobserved Codex job start (aegis-js1)

A Codex job launch whose first submission ends "not observed; ... body was not
resent" is given up to 30 s more OBSERVATION and nothing is ever sent
(`shantytown/codex_start_retry.py`). The "stranded input remains" variant is not
handled: Codex can consume the body between a check and a submit, and any send
could then duplicate the job. Only our
startup end marker rendered in the transcript (with an empty composer) counts as
evidence. A busy Codex does not, because the startup turn can resume between the
idle check and the send. Without that evidence, the original
UNVERIFIED stands. An empty, idle pane is not proof that the body was lost (its
marker may be wrapped or out of the captured history), so st never resends it.


### Ready-work events

The event drain also accepts Chaski `ready-work` actions (aegis-fh6.1): one per
ready item revision in a configured focus epic. `pr` is null, `job` is `task`,
`item` and an integer `revision` identify the event, and `repo` is OWNER/NAME
or null. The producer digest is SHA256 of
`chaski.ready-work/v1\n<item>|<revision>|task`; the consumer verifies it and
keeps a separate ledger namespace. A new item revision is a new event.

The event is a hint. Before queueing anything the drain re-reads the ready set
once per drain and applies the pool's own pick rules (recruit `skip_reason`):

- superseded (never offered again): the item left the ready set, moved to a
  newer revision, closed, carries a hold, block, park or decision label, names
  no single repository, or its last task job reported done or merged;
- pending (offered again until `PENDING_TTL_S`): a live job or ticket holds the
  item, it is cooling after a drop or block, an open PR carries its id, the PR
  list is unreadable, the pool or harness cap is full, the governor refuses, or
  the disk floor holds;
- an assigned item is taken only when its assignee has a local crew card with
  no live pane; any other owner keeps it.

An admitted event queues ONE pool ticket (requester `pool`, so it launches on
the administrator's standing authority exactly like a recruit) with
`request_id` = the event's consumer id and `recruit.source` =
`chaski:ready-work`; the launched job keeps that `request_id`. The drain then
comments on the item and kicks the queue drain. A failed ready read keeps every
ready-work event pending: UNKNOWN never recruits.

With [ready capacity enabled](configuration.md), a first offer at or after
activation with a repository and positive revision can wait beyond the pending
TTL. The pool must be full with an eligible harness, all other admission checks
clear and a current `chaski.ready-work-decision/v1` response confirming the
same item, revision, board, policy and repository. Chaski decides current focus.
The task concurrency check honors reserved P0 slots both here and at release.
Previously refused or settled events, hauls and blocker chases never enter this
path. A retry that changes the repository or observation time recorded with
the first refusal cannot queue under the same key.

A slot release wakes the queue drain even with no tickets. It rechecks each
wait under the event lock using fresh local state and a new producer nonce.
Unknown evidence cannot queue a ticket. A successful admission moves the
wait's single slot file into the queue under the pool lock. If the process
stops before recording settlement, the next release cannot spend that slot
again. Regular event drains leave these waits alone.


With `[ephemeral.pool] ready_hauls = true`, a grouped action names the
repository and includes an ordered `bound_members` list of objects containing
only `id` and `revision`. Its producer hashes
`chaski.ready-haul/v1\n<haul>|<revision>|<id>:<revision>,<id>:<revision>,…`
as UTF-8 without a trailing newline. The drain reads `sd ready --hauls --json`
for each grouped action and again before start. The haul and every member must
pass the pick rules in the same repository. A member may be blocked by earlier
members of its own haul, never by anything else. One ticket reserves them together
and pins the plan. The drain skips the queue comment to preserve the revision.
Replaying an admitted event after handoff cannot reclaim the released members.

The same intake handles a `stale-blocker` task. The producer hashes
`chaski.stale-blocker/v1\n<item>|<revision>|task` with SHA-256. The item
is the blocker. The separate `dependent` ID identifies an open blocking
edge to verify. Two dependents share one event for the same blocker revision.

The drain checks the ready set, ownership and pool rules, then reads both
items and the full blocker comment history. An open task, bug, feature or
chore must have gone more than 24 hours without an update or comment.
A blocker in the `later` or `icebox` lane is ineligible even if listed as ready.
An external gate, a decision or a missing edge prevents admission.
Incomplete reads leave the event pending. The ticket retains the pool
launch identity and records `recruit.requester=chaski` with source
`chaski:stale-blocker`. Both the ticket and the job carry this source and
the producer's event ID as `request_id`. The drain ledger keeps the same
`request_id` alongside its separate internal event hash for replay.
Hand-spawned tasks carry no Chaski source. The job works the blocker or
reports the specific impediment on that item.

### Red default-branch events

The event drain also accepts Chaski `main-red` actions: `pr` is explicitly null,
`branch` and an exact 40-hex `head` identify the default-branch commit, and
`job` is `task`. The producer digest is SHA256 of `repo|branch|head|task`.
The consumer verifies that digest and uses a separate ledger namespace, so a
numeric branch cannot collide with a PR event. Supersession is per repository
and branch. An itemless main-red event mints an unassigned triage item under
`aegis-dja`, then follows normal main-red task admission. PR events without an
item still stay pending. A durable `main-red-mints.json` beside `pr-events.jsonl`
keys mints by repository and full head SHA, across ticks, restarts and replays.
The item body retains the event evidence and recovery key. Successful creates
atomically cache the item ID in the ledger. Seeds recovery reads only that exact
ID and verifies the exact marker line, including after a retitle or closure;
a missing item, mismatched marker, timeout or ambiguous response stays UNKNOWN.
An interrupted Seeds create with no cached ID stays pending for reconciliation:
there is no proven bounded exact-key lookup, so recovery never searches titles
or retries an uncertain create. An operator can reconcile the reserved ledger
entry with its exact item ID; the next drain verifies its marker before reuse.
The files tracker can recover an interrupted create from its local marker rows
and refuses duplicate markers. Recovery reads retain a five-second timeout.
The mint path supports the Seeds and files trackers; other backends stay pending.

At most three mint reservations per repository per UTC day are allowed. A
reservation survives a crash or uncertain write and consumes a slot. Over-cap
events stay pending with `main-red mint cap 3/<repo>/day reached`; the drain
summary reports `minted`, `mint-reused` and `mint-capped`. Existing keyed items
remain reusable after the cap. `--dry-run` prints the proposed title and parent
without reserving a slot or creating an item. External-thread
actions can share the same drain file; they retain their separate replay
identity and draft-only prompt, and neither event family enters PR discovery.

Before recruitment and again at queue/retry admission, a bounded forge read
must confirm the same default head and a failed newest-per-name check. Recovered
or superseded commits do not recruit; unreadable, incomplete or truncated reads
fail closed. The normal task governor, share routing, cap, queue and report
path still apply. Branch/head and failing-check evidence survive queue and
retry; the receiver marks check names as data in the task prompt.

`event_to_spawn_s` is stored on the actual job from the producer's `red_at`.
Queue admission reports pending latency, and missing/future timestamps remain
unknown. Source support does not enable an emitter, change a producer pin, or
arm a drain schedule. Activation and natural event -> job -> verdict/latency
acceptance require the separate operator deployment lane.


Job briefs carry the newest three comments from the item's assignee, their lead,
or the administrator, newest first, with at most 2400 UTF-8 bytes of text each.
These comments supersede older item notes where they conflict; unreadable comments
remain UNKNOWN. This bounded read happens once at spawn.

Task, review and triage briefs, read-only jobs included, carry one exact query for reading
a directive by name: one name per query, in Camayoc's declared plane (`CAMAYOC_PLANE_NS`,
default `https://camayoc.local/plane/`, plus `crew/declared`). They warn against a `VALUES`
list beside `GRAPH ?g`, which makes the server read the whole store until its time limit.

Worker verdict guidance treats advisory stats/task-order UNKNOWN and Quipu NO CONTEXT
as observations to record while continuing. A refused optional read is preserved and
skipped. Required-action refusals remain gates. Tasks may use already authorized,
one-shot exact-main CI reads for commits they landed themselves in internal repositories;
there is no CI watch loop or Quipu/seeds polling. Pending CI alone is not BLOCKED:
report completed work with the outstanding handoff. Red CI that cannot be fixed,
a required policy gate, or a human gate can justify BLOCKED.

### Recovering missed job worktrees

The launcher persists the initial Git worktree destination before creating it,
so failed provisioning also leaves a cleanup receipt. Reap additionally scans
configured worktree storage and the workspace roots for ephemeral job trees,
including completed jobs with no checkout or teardown entries. `--reap --dry-run`
reports these as orphan worktrees without removing them or changing the ledger.
A dry run checks the full inventory. A regular pass retries kept trees at most
once an hour, starting with untried trees and then the least recently tried.
It starts at most 32 checks and starts none after 30 seconds under the ledger
lock. The rest wait for a later pass, and the reap prints
`job worktrees: N kept tree(s) deferred to a later pass`. Attempt times are
kept in `cleanup/worktree-sweep.json` under the st root. They are written once per
pass, never by a dry run, and an unreadable file makes all trees eligible.
Live or bound jobs are never deferred.

Removal normally requires a completed ledger record, absent pane and crew card, the
expected job branch and registered Git source, no source changes,
verified projected kit bytes, and no process using the tree. Stashes require the
kit-only proof and retained bundle described above; their HEAD must be contained
in origin. Restore an exported stash with `git fetch <bundle>
refs/retained/0:refs/recovered/stash-0`, then inspect or apply that commit with
`git stash apply refs/recovered/stash-0`. The receipt lists every stash in order.
The reaper verifies that an origin branch containing HEAD still advertises
the fetched tip. This includes a pushed topic branch after a squash merge.
Patch equivalence and stale tracking refs alone cannot authorize removal.

A regular pass records its latest word on a job's tree in the job's record
(`worktree_sweep`): the result of a removal, or the reason it kept the tree,
rewritten only when the reason changes. `st agent spawn --list` shows that
result, marked `(later sweep)`, in place of the end-of-job text.

When a review or a job with verified delivery or recorded turns is requeued
and its worktree remains, the ended attempt keeps its ledger record and kit
hashes. The replacement ticket owns the retry. Once the tree is gone, the
record can age into the archive without a separate result notification.

For older trees with no record, the sweep requires a job name, a real job
directory and a worktree directory last modified at least 24 hours ago.
Git status including ignored files must show only the ignored regular file
`.claude/settings.local.json`. Without the original repository, PR and item,
st cannot reconstruct the exact allowlist. It requires a JSON object containing
only `permissions` with `allow` and `deny` string lists, and checks that the bytes
stay unchanged across inspections. The usual branch, origin, pane, crew and
process checks still apply. Removal uses no force. A regular pass saves the
failed condition in `cleanup/orphan-decisions.json` for `st agent spawn --list`.
A dry run does not update this file.
Unknown checks retain the tree. Reap records successful removals in the job's
worktree teardown entries. It does not delete branches.

### Recruitment from a workflow run

`st agent spawn --ephemeral --workflow-run <run IRI>` reads an exported,
digest-pinned Shuttle start and folds its exported transition history. The next
step must name the packaged `st:review` performer. The bound `focus` is a
Camayoc GitHubPullRequest: its repository and number select the current GitHub
PR, whose exact head must match the latest graph observation. Conflicting heads
at the latest timestamp refuse, including when duplicate observations exist.
Recruitment reads the open Shuttle windows (`SHUTTLE_OPEN_DATASET`, default
`urn:shuttle:dataset:open`) and the pinned definition registry
(`SHUTTLE_DEFINITIONS_GRAPH`, default `urn:shuttle:definitions`). It checks
the performer in ROOT and firing links in ROOT and the open windows. The
GitHub graph follows Camayoc's `CAMAYOC_PLANE_NS` convention, replacing
`/plane/` with `/operational/` and appending `github`. Missing event records
and histories over 1,024 linked events or 1,024 focus activities refuse
recruitment.

The PR body must have exactly one `Bead: <item>` line, as in the existing PR binding contract.
Explicit job/item/repo/PR/head flags must agree with this derivation.

Admission uses the existing authority, cap and governor. Capacity refusal leaves
the recruiting run waiting; it creates no queue ticket. A ledger claim on
`(workflow_run, step)` blocks while live or after a reported verdict. Failed,
blocked or timed-out jobs admit one replacement, recorded as `supersedes`.
A duplicate names its holder. Records also carry `firing` when the recruiting run has `q:firedBy`.
Jobs still start their own job-named run with the existing registered signer;
both the ledger and its `shuttle_run` record retain `wasInformedBy`. The existing
`--list --json` export includes that run record. It is unsigned provenance for
`prov:wasInformedBy`; no additional graph write is made. A governed downstream
exporter may project it. The job does not adopt the recruiting run or its signer.

`st agent spawn --agent-types --dry-run` prints two labelled parts: the projected
AgentType data, then the local review verdict NodeShape and review kit contract
shapes (not projected). Review budgets come from `[ephemeral.limits.review]`,
falling back to global limits. Projection is
operator-invoked with `--agent-types --project-via <command> [args...]`: supply
the deployment's governed adapter,
`python3 <skills>/graph-extract/scripts/ingest-episode.py --turtle - --task <id>`
(stiwi/aegis #807), which accepts Turtle on stdin. Only the AgentType subject's
triples are sent; its capability profile and verdict shape remain IRI references.
The local NodeShapes belong in the shapes registry through a `/shapes` proposal,
not in the data graph. There is no direct-write fallback. The command must
complete successfully and the AgentType's singleton fields must read back exactly.
A failed read-back is an unknown write outcome: inspect before retrying. Publishing this data live
is a separate operator action; a dry run writes nothing.

### Deterministic spawn preflight

Before queueing, cutting a worktree or launching a job, spawn checks the
credential sources declared with `[[credentials]]` and `to = ["jobs"]`.
Environment sources must be nonempty; file sources must exist as nonempty regular
files, without following symlinks. This check never opens a credential file,
prints its contents or runs a resolver. A command source is checked only for its
executable; its payload remains explicitly UNKNOWN. Credentials not declared for
job delivery cannot be inferred from item prose. Presence does not prove validity,
access rights or that a remote service will accept the credential; ordinary
credential delivery still resolves and validates it at launch.

For source jobs, the target-repository publication preflight loads the selected
store's publication policy and reads the target's metadata. On Forgejo it
checks push permission separately with the job's declared forge credentials
or its legacy forge token reference. The controller's push permission is
irrelevant. The checkout origin and single push URL must match the configured
forge and repository. Unavailable writer credentials or missing permission
data leave readiness UNKNOWN. An archived or
mirror target, explicit lack of push permission, or unreadable guard configuration
refuses before allocation. Target visibility or transport failure is reported as
UNKNOWN rather than mistaken for a deterministic content violation. Preflight
cannot clear unwritten changes: normal publication still checks the actual
introduced commits, content, metadata, target and lease. In particular, it must
not scan historical ancestors or the private item prompt as new public content.

The usage governor already runs before launch. A measured usage exclusion can be
explicitly overridden; unknown accounting, account identity and capacity waits
retain their existing handling. The existing red-default-branch CI check also runs
on retries and queue drains, before releasing the retried job. A red result
does not block an explicit `--read-only` task. It skips this check because it
has no change to show green. Unknown CI is reported, not called green.
Dry runs perform the same local presence, publication readiness and base CI
checks as live requests.

Each preflight has a reasoned override, validated as nonempty:
`--despite-credential REASON`, `--despite-publication REASON`,
`--despite-governor REASON`, and the existing `--despite-red-base REASON`.
Reasons and the requesting actor are recorded on the job; queued tickets and
retries retain them while re-running the checks. These flags grant no credentials,
publish capability, broader job scope or exemption from downstream guards.
An operator repairing the readiness check itself can therefore record that slice
without silently disabling the publication or credential policy.

### Already-landed items

A fresh task spawn, a queue drain of a task ticket and an enqueue all refuse when
the item's newest finished task job reported `done` by its own report and
published nothing: no verified publication, no branch checkpoint and an end
publication of `no-work`. That job checked the item and found nothing to change,
and the next job almost always finds the same: in the ledger to 2026-12-16 the run
after such a report again reported already landed or no change in 11 of 12 cases.
A retry is not checked; it names its job deliberately.

A crew comment on the item after that report lifts the hold, as it does for a
blocked report: it is a new instruction. An unreadable comment history lifts
nothing. `--despite-landed REASON` overrides; the reason is recorded in the job's
`preflight_overrides`, and queued tickets keep it. The refusal quotes the report's
first line and says whether the commits it cites are ancestors of
`origin/HEAD` in the shared checkout, or that this is UNKNOWN.

The same launches refuse while the item's newest task report is `done` and that
job pushed only a branch, without a pull request. The item is still open then, so
the ready list offers it again, and a second job would build the same work twice.
The refusal names the branch and its full head. A later crew comment or
`--despite-landed REASON` lifts it here too. So does an explicit `--pr N`: that
job works on the pull request that somebody opened. A PR that spawn only found in
the item's text does not lift it.

An ordinary task also refuses a merged PR found through item links or a resumed
publication. A `--read-only` task can check the item after a merge without an
override. The queue preserves this flag. A brief alone cannot grant the
exception, and an unreadable linked PR still refuses launch.

A merged link can point to earlier members of a yielded Haul. The refusal
identifies an unstarted member at yield only when its checkpoint matches the
job ledger and the merged head matches the verified publication. Check the
member report and compare the remaining acceptance criteria with current main.
If ownership is unconfirmed, reconcile the PR and job records first. For verified
remaining work, submit a fresh task with `--despite-landed REASON` explaining
the outstanding scope. The queue never supplies that reason automatically.

Both modes refuse an open PR with approval on its current head. This
check covers explicit, adopted and resumed PRs. It recognizes trusted verdict
comments, verified signed approvals and native reviews. An old head's approval
does not count. Unreadable review history is UNKNOWN. A closed, unmerged PR
does not hold new work.

A task job also refuses a PR that the item's latest task report already called
done, while that PR is still open at the head the report left it at. A refill
loop over the ready list relaunched such items, and spawn adopted the item's
open PR, so each new job worked a head with nothing left to do. Only the job's
own report counts as the latest report: a refused launch is not one. The hold
lifts when the PR has new commits (a different head), when CI on the head is
red, or when a changes-requested review, on the forge or from a review job in
the ledger, is newer than the report, or when the forge proves a conflict with the
base branch. The job records such a conflict under `lifted_by_conflict`, and it
lifts the refusal of an approved head too. UNKNOWN CI proves nothing red and does
not lift it, nor does UNKNOWN mergeability. The refusal names the prior job, the PR and the head. `--despite-done
REASON` overrides; the job records it under `despite_done` with that job, PR and
head, and queued tickets keep it. A retry is not checked. A new request and its
dry run get this answer before they are queued, as they do for a closed or merged
pull request. The launch asks again, since things change while a ticket waits.

Use `--despite-landed REASON` for a follow-up slice. This does not make a
closed PR writable. Omit `--pr` to start fresh after a merge. The existing
`--no-pr` mode skips link adoption and resume for main-only work.
A commit mentioning the item alone does not block launch. The check leaves
closure to the lead because a single merge may cover only part of the item.

### Measuring refusal reduction

Compare the first natural verdict cohort after installation with the recorded
197 blocked verdicts out of 416 (47.36%). Report the installed revision, exact
cohort bounds, verdict denominator, coverage errors, and delivered-with-residuals
counts. A historical separately classified sample contains 194 blocked reports,
35.37 recorded elapsed hours, and 29 delivered-but-blocked flags; it is not the
same denominator and must not be silently substituted for the baseline. The
classifications are judgments from reports, not fresh runtime measurements.

The highest-count classes in that sample were:

| Primary class | Jobs | Recorded hours | Routine-work disposition |
|---|---:|---:|---|
| New branch publication lookup failed | 17 | 2.25 | Source fix/removal candidate |
| PR title/body edit failed | 15 | 4.64 | Source fix/removal candidate |
| Own PR CI evidence read refused | 14 | 1.00 | Source fix/removal candidate |
| Historical tracker identifiers scanned as new content | 13 | 1.65 | Narrow guard to introduced commits |
| Empty item/origin mismatch in preflight | 13 | 1.04 | Source fix/removal candidate |
| Validation exceeded its bound after publication | 13 | 2.65 | Budget/baseline issue, not a permission gate |
| Job provisioning mismatch | 11 | 0.43 | Correct request and preflight known inputs |
| Open prerequisite | 11 | 0.30 | Retain prerequisite check |
| Turn/time budget exhausted | 10 | 1.93 | Budget issue, not a permission gate |
| Candidate push/base fetch ordered incorrectly | 8 | 3.04 | Source fix/removal candidate |
| Job's own publish invalidated its binding | 7 | 7.42 | Source fix/removal candidate |
| Opaque digest check caught lockfile checksums | 6 | 0.50 | Exempt structured lockfile checksum fields |

Human authorization (7 jobs) and operations outside a source job's scope (6)
remain real boundaries. Routine-work candidates call for source corrections,
never routing around a refusal. Installed fixes and their natural post-install
outcome are separate receipts from this historical ranking.

## Private job economics snapshot

Generate a single standalone HTML page from an explicitly selected ephemeral
ledger directory and a past UTC window of at most 31 days:

```bash
python3 -m shantytown.job_economics "$JOB_LEDGER" \
  2026-11-25T00:00:00Z 2026-12-03T00:00:00Z > report.html
```

Keep the output private and outside the public book: it includes ledger cohort
metadata. No network requests, refresh schedule or ledger writes are made.
The page shows daily attempts by work type, nearest-rank median/p90 wall minutes,
complete captured tokens per covered job, verdicts, launch failures, budget
exhaustion share (and an upper bound including unknown causes), retries, and
coverage. Per-job rows show wall minutes, captured tokens, ending cause category
and verdict. They also show `first_commit_at` (Unix UTC seconds),
`terminal_turns`, and prompt `delivery` (`verified`, `failed`, or `unknown`).
First-commit time is captured at the first ending from the earliest first-parent
commit after the stored worktree baseline, using its committer timestamp. Missing
worktrees, invalid ancestry, no commits, or timestamps outside the job lifetime
remain UNKNOWN. It is not an observation of when Git first wrote the commit;
rewritten history can remove that evidence. Terminal turns are the positive count
observed by the harness Stop hooks/mailbox at ending, excluding a current turn
whose Stop has not arrived; zero without an observed Stop stays UNKNOWN. Token
usage remains the harness transcript snapshot at first ending. Delivery records
the launcher's prompt/turn-start verification, independently of the job verdict;
it does not prove delivery of the resulting work. Historical records are not backfilled.

Add `--json` to the same command to print the outcome mix and per-job observations
for the selected window. JSON `null` means UNKNOWN. It groups harness, model and stored
budgets separately. Live attempts are censored; absent or partial usage is
UNKNOWN, never zero. Governor utilization percentages are not token counts;
tokens come from the existing per-job harness usage capture described above.
A report verdict is not proof of delivered or installed work.

Use `--text` for a plain-text comparison. It prints reader `coverage_errors`
(`PARTIAL` when nonempty), invalid-record counts, terminal token coverage, and
known/total token coverage for each harness/model/budget cohort. Missing reader
coverage is UNKNOWN. Cohort token denominators include all attempts; terminal
coverage excludes live attempts. Neither missing nor partial usage counts as zero.

The reader parses one bounded record at a time and retains only jobs spawned in
`[start,end)`. Unrelated history does not consume the 32 MiB retained-record
budget. Individual files remain capped at 64 KiB, and the scan retains its
10,000-entry and three-second bounds; reaching any bound remains visible as a
coverage error. Corrupt or unreadable files cannot be classified outside the
window and therefore remain errors. The source digest covers validated records
examined, including outside-window records; it is not a claim that the whole
ledger was read when coverage errors are present.

Optional `--baseline crew-samples.json` accepts a JSON list of measured crew
active-time observations, each with `job`, `active_minutes`, `source`, and
`observed_at`. Select comparable work before supplying these samples; the reader
cannot verify their provenance or comparability. For example, a sample's job
must be `review` to apply to review jobs. The gross crew-minutes replaced estimate
is the median measured baseline for that work type times reports with verdict
`done`, `approve` or `merged` with a valid end timestamp, counted once per work
target (item, repository and PR) within each cohort. Attempts without a target
use their stored retry parent or name. All other outcomes remain visible but contribute
no replaced minutes. Missing baselines stay UNKNOWN; no assumed baseline is
embedded. Net savings remains UNKNOWN without human-intervention and retry-cost
evidence. The page includes supplied samples for audit.

Reads are bounded to 10,000 directory entries, 64 KiB per record, 32 MiB total
and three seconds between records. Symlinks, invalid identities, corrupt files,
concurrent replacements and exhausted bounds disclose coverage errors. The
source digest identifies the observed read sequence, not an atomic ledger
snapshot. Missing files and retention gaps cannot be distinguished from quiet
days: empty days say only that no attempts were observed. Launch failures are
a separate outcome, including the December 2 refused-launch cluster when its
attempt records are retained; refusals before ledger creation are not observable
from this source. Historical tokens and baselines are never backfilled.


### Critical queue placement

Both the review-satisfied lifecycle auto-merge path and the guarded merge
command support critical queue placement. After the existing review, hold, draft,
head and green-check gates pass, the controller reads the PR's labels and the bound primary work
item's priority at admission. Lifecycle priority lookup uses the private author
job record bound to the PR; unknown priority grants no jump. Pending or red CI
keeps the ordinary auto-merge wait; a jump requires green check runs and combined
status on the admitted head. A matching `[ephemeral].queue_jump_label` (default
`"critical-path"`) or `queue_jump_priority` (default `0`, P0) makes the PR eligible
for front placement. Either setting can be disabled independently with an empty
string; the priority setting accepts integers 0 through 4. Programmatic `None`
also disables the corresponding criterion.

On a merge-queue branch, eligible PRs use `enqueuePullRequest` with `jump:true`
and `expectedHeadOid` pinned to the admitted head. This changes queue position,
never protection or merge authority. Other PRs keep the normal merge command.
The controller serializes admissions for each repository and scans open PRs
across all base branches, with pagination, before jumping. An existing jumped
entry prevents another jump. Incomplete queue coverage also keeps normal
placement. This serialization covers controllers sharing the same ledger;
independent controllers must share admission custody to enforce a global bound.

The receipt reads back queue position and state and says `enqueued at front
(jump)` only when the observed entry has its jump flag set. A refused jump is
reconciled before normal enqueue and explicitly noted. An uncertain mutation or
unreadable reconciliation refuses further admission rather than repeating a
possibly committed request. Queue admission remains distinct from a merge.


### Attended workflow-change approval

Ordinary lifecycle admission classifies any change under `.github/` (including
rename sources) as `workflow-change` and keeps it out of automatic arming.
The ordinary review job still runs. Once the exact-head review and CI evidence
satisfy the same readiness gates as the attended command below, the lifecycle
posts `workflow change awaiting lead approval at <sha>` once for that head.
It records the classification and comment delivery in `workflow-awaiting.jsonl`
and settles the lifecycle event as `awaiting-lead-approval`, without an arm receipt
or queue request. This state does not expire as a refused event. A new push needs
fresh review and CI evidence and gets its own marker. Comment intent is durable
before posting; uncertain delivery refuses automatic retries. `--dry-run` writes
nothing. Workflow/action definitions outside `.github/` retain their existing
automatic admission exclusion.

A lead or administrator can approve one PR that touches `.github/` with:

```sh
st agent spawn --approve-workflow owner/repository#123 --head <full-40-hex-sha>
```

With a protected identity policy installed, the command requires a verified caller
identity with the lead or administrator role; authentication failure always refuses.
On hosts without an identity policy, compatibility resolution admits a named caller
whose crew card has the lead or administrator role. Receipts and private ledger
records mark this as `identity_mode=compat-unverified` (compat-mode, unverified),
while authenticated approvals carry `identity_mode=verified`. Compatibility approval
comments say `approved (unverified caller identity)` without naming the caller.
Anonymous shells, workers and ephemeral jobs are refused in both modes.
It independently verifies the open, internal, non-draft PR, its complete changed
files (including rename sources), exact head, absence of `hold` or `do-not-merge`,
and a satisfied non-author signed review verdict for that head. Review policy
`none` does not waive this attended lane's review requirement.

A native merge queue and a nonempty branch-protection required-check inventory
must be readable. Ruleset check requirements are also enforced. All observed
check runs and statuses must be successful on that exact head; missing, pending,
red, incomplete or unreadable evidence refuses approval. Inventories are bounded
to 100 checks/statuses and 3,000 changed files; incomplete coverage refuses.
Repositories without a readable branch-protection check inventory remain refused.
PRs without `.github/` changes use ordinary lifecycle admission.

After rechecking the head, base and holds, st requests queue admission with
`--match-head-commit`, verifies the remote result, and records an arm receipt in
its private workflow approval ledger and the lifecycle event ledger. The private
approval names the caller and full SHA. The public comment says only
`workflow change approved for the merge queue at <sha>`.

Replaying approval of the same head reconciles its existing receipt without a
second enqueue or comment. A new push invalidates the old approval. An uncertain
mutation is recorded before returning failure and is never automatically retried;
a later unarmed observation requires operator investigation. Public comment
failure leaves the recorded admission intact and reports delivery as unproved.
`--dry-run` performs the reads without approving, enqueueing or posting.

## Draft checkpoints

Controller end-of-job forge publication resolves the same job-targeted credential
declarations used at launch, including environment and private file deliveries.
Temporary controller credential files remain available for the entire publication
operation, including branch lookup and draft read-back, then are removed. Values
are never copied into the job ledger or the controller's process environment. Missing
declared sources leave publication unpublished with its reason retained.

With `[ephemeral] task_publish_first = true` (the default), commit the focused
change and run `python -m shantytown.job_validation --focused -- <test command>`.
Passing checks immediately invoke the job's identity-bound `--publish --head`
path. A new task pushes its own `wt/<job>` branch and opens no pull request; an
existing PR receives a normal fast-forward update through its publication binding.
A focused run that ran no test is refused and publishes nothing, even when its
command exits 0: pytest collected nothing (exit 5) or ran zero tests, or the
output shows a load failure such as Godot `Parse Error` / `Failed to load
script`, a Python `SyntaxError`, unittest `Ran 0 tests`, go `no tests to
run` / `[no test files]` with no package result, or cargo `running 0 tests`
with no target that ran a test. The refusal names the signature it saw. Output
signatures are not read when pytest ran a test, so a `-v` pass whose test ids
contain such words still verifies. A run that fails by its own status keeps
that status; the signature is printed beside it. Unfocused validation keeps
judging by exit status.
Broad validation continues afterward; a pushed branch is preservation evidence,
not proof that broad checks passed. Unfinished work is never a public PR
(aegis-b3d9): the PR opens only when the job reports `done`. Branch checkpoints
require the concrete item from the job record, a matching origin and a clean
public-text scan of every new commit before any push. Focused and ending publication retain the native forge adapter: GitHub
missing-branch responses use the guarded first-push flow, and Forgejo retains
its declared origin aliases, branch lookup and draft read-back checks.

All task endings, including timeouts, turn limits, holds and blocked reports,
attempt a WIP source commit and a branch push before result recording and
teardown; the result comment names the branch and head. Launcher files and scratch are excluded; staged launcher files and
uncommitted instruction changes refuse the automatic commit. Hooks, metadata
checks, origin checks and publication leases still apply. A prior publication
refusal is never retried through recovery. Failed or uncertain attempts retain
the worktree and an `end_publication` ledger entry with state `unpublished` and
the reason; successful attempts record `published`, head and PR. Unchanged jobs
record `no-work`. Interrupted attempts remain unpublished pending inspection.
The PR preflight reads the candidate (head, branch, live base SHA, files) twice.
When only the base moved between the reads, because a PR landed on the base
mid-preflight, it reruns the checks once against the new base and creates the
PR if that rerun holds. A moved head or branch, or a base that moves again,
refuses, and `end_publication` records both reads as `candidates` (`first`,
`final`). A refusal before the create request leaves the branch checkpoint's
PR absent; only a sent create whose outcome is unverified records `unknown`.

A `done` ending finalizes instead of leaving a WIP draft. The title describes the
whole PR, not its newest commit. A title and body the job declared with
`--publish --pr-title`/`--pr-body-file` before its PR existed come first: that
`--publish` records them in the job's own `.work/pr-metadata.json` (a later
declaration replaces only the fields it names), and the DONE ending opens the PR
with them. The supervisor ignores a declaration that is a symlink, names another
job, or carries a non-conventional title. Without one, the title is the most release-significant conventional
`type(scope): summary` subject the job committed since its base (a breaking `!`
first, then `feat`, `fix`, `perf`, `refactor`, then any other type; the newest wins
among equals). A squash merge lands under the PR title, so a perf change titled
from its last `style` commit was released under Style. The automatic `wip(task)`
snapshot commit never titles a PR, and neither does the checkpoint placeholder
`chore(task): preserve source progress`, even when a commit copies that lint-valid
subject; a job with no other conventional subject refuses with
that reason rather than inventing a title. The ending reads repository visibility from the forge.
Public repositories and unreadable visibility use the declared `--pr-body-file`.
Without one, the description lists the title, changed files and
“Tests: see the checks of this pull request”. The full job report stays in the
item evidence. Public descriptions and review comments omit the
`entities-used` block and publication receipt line.

For a validated scoped review, the verdict comment carries the exact head and
only the in-scope blockers or an approval receipt. Optional findings and notes
stay in the private report. If the scope is missing or unclear, the comment
keeps the redacted findings. When the comment already carries the blockers,
the required GitHub blocking review can carry just the marked receipt.

Jobs sharing a state root reuse comment receipts for the same forge,
repository, PR, head and verdict. Each distinct set of public blockers gets
its own receipt, even when jobs overlap. Private edits do not trigger a post.
An uncertain acknowledgement requires reconciliation before another attempt.
A changed verdict or new head gets its own comment. Replaying a native veto
still checks the review and withdraws merge admission. Only a confirmed
`DISMISSED` state for the recorded review ID and head permits a replacement.
No comment history is edited.

On an existing public PR the ending preserves authored text, including edits by
a person. It removes an older generated section starting at the unfenced
`<!-- st:result-summary -->` marker. Only a blank description or the checkpoint
placeholder needs a new body. Private PRs still use the declared body or report,
after removing internal checks from generated summaries. Repairs preserve existing
private descriptions. An explicit `--publish --pr-body-file` edit marks that PR
in `.work/pr-metadata.json`. On private PRs only, the ending then appends or
refreshes the marked `## Result summary` section below the current description.

The public text guard redacts tracker IDs, configured classes, credentials and
digests in new metadata, re-scans it and records the redacted classes on
`end_publication`. A metadata update can follow a head advance on the same
branch only with this job's verified publication receipt and local proof that
the new commit descends from the earlier one. The controller reads the edit back.
Its title is
replaced only when it is the WIP placeholder or not conventional: a follow-on job
keeps the title the PR already carries. A job's own `--publish --pr-title` on an
existing PR obeys the same rule, and replaces a real title only with
`--pr-scope-change` and a type at least as significant; otherwise the result
records `title_kept` and the body still updates. On
GitHub the edit emits `edited` and the undraft emits `ready_for_review`; workflows
must listen on both so CI runs on the final title. On Forgejo the final title has
no `WIP:` prefix. Only the job's own WIP placeholder draft is promoted: a draft
with any other title was parked by someone and stays a draft (on Forgejo its
`WIP:` or `[WIP]` prefix is kept on every retitle, because the prefix is the draft
flag; a draft under any other configured marker keeps its existing title), the
ending records `draft_kept: true`, and a person un-drafts it. A `--publish`
metadata update never changes draft state and refuses if the read-back shows a
draft was lost. An explicit `draft: false` on read-back outranks a `WIP:` title:
both paths refuse, and `draft_kept` is never recorded. Blocked, partial and interrupted endings without a PR record
`end_publication` state `pushed` with the branch and head; a PR that already exists
(adopted or explicit) keeps its WIP placeholder. A finalized ending records `final: true` on `end_publication`.

A non-`done` ending (including `st agent spawn --stop`) of a job bound to an existing
PR never pushes to that PR. Its snapshot commit stays in the job worktree, and
`end_publication` records state `local` with the branch, head, PR and workspace;
the PR head is byte-identical after the ending. Pushing a stop's WIP commit to the
PR branch moved approved, armed heads and dropped auto-merge. The job's own
`--publish` and a `done` ending still update the PR. Teardown keeps a tree that
holds unpushed commits; preservation cleanup may push them to a `wt/rescue/`
branch, which is not a PR branch.

A respawn selects the latest verified publication for the same item, repository
and forge. A PR is adopted, and admission re-reads it and leases its current head;
a branch-only checkpoint is named in the new job's prompt to fetch, verify and merge. An explicit
PR takes precedence. Closed or moved bindings remain subject to admission gates.
Before creating a PR, the controller checks the resumed branch and up to 16
earlier branches in its history. If a create returned a PR number that could
not be verified, the controller also checks that number directly when the
branch listing is empty. An open PR, unreadable state, or malformed or longer
history blocks creation until reconciled.
The next twenty task endings must be inspected to measure the operational
target of zero local-only endings; fixtures alone cannot establish that result.

Every new job has a deadline. The controller caps global, job-type and
repository lifetimes at `[ephemeral].max_lifetime_minutes` (1–360, default 360).
Zero requests the ceiling. A shorter broker limit still applies. The lifetime
starts when the job launches, not when its ticket is queued: a launch handed
back to the queue before its agent started leaves no deadline on the ticket,
so a ticket that waits behind a full pool still launches with a full
lifetime. Waiting is bounded separately by the queue age limit (7 days by
default): a ticket queued that long is dropped with `queue age limit: waited 168h
without launching`. A task's terminal verification window still ends its deadline,
and a launch after that window is refused with `job deadline expired:
terminal verification window ended ...`. Zero `max_turns` disables the turn limit.
Existing jobs retain their recorded limits. Context limits,
usage governor controls, dead-pane detection and unanswered approval detection
remain active. Dream jobs retain their separate admission bounds.

### Terminal evidence verification

A controller can require a trusted verifier for task jobs on an exact item.
For example, set the following in controller configuration with an absolute
Unix end time in seconds.

```toml
[ephemeral.terminal_verifiers."sample-1"]
adapter = "verify.py"
spec = "sample.json"
end = 1900000000
```

The deadline also respects `end`. The controller freezes this selection at
reservation. Other items and job types need no adapter or spec. Install the
standalone Python adapter in `/usr/local/libexec/shantytown/` with root-owned
parents and no group or other write access. Keep the spec in the controller's
`terminal-specs/` directory outside job workspaces. Both names are basenames.
The adapter must treat evidence as data and support idempotent replay. The
controller runs it with isolated Python, a minimal environment and arguments
`terminal --ledger-root <root>/ephemeral --job <name> --spec <absolute-path>`.
It runs twice, with the same arguments. The adapter tells the two checks apart
by the `state` in the job's ledger row:

1. `ending`: after pane termination and before worktree cleanup. The adapter
   inspects the workspace proof, recorded result and reconciliation request.
   Exit 0 permits disposal and is kept in the ledger as `terminal_verification`.
2. `done`: after cleanup. The workspace is gone, so the adapter relies on that
   receipt and inspects `torn_down_at` and `external_cleanup`. Exit 0 is kept
   as `terminal_finalization`.

An adapter that accepts only `done` rows returns pending at the first check, so
its jobs are never disposed. The slot is freed once cleanup is recorded. Until
the final check passes, the controller does not release the item's assignee,
reconcile ownership, archive the ledger row or prune its submission trace. Reap
retries only the final check and never repeats the disposal.

Only exit 0 passes a check. Exit 2 records a flag for operator investigation.
Exit 3 conflicts with the configured scope. Exit 4 is pending. Missing inputs,
scope changes, timeouts after 30 seconds and unknown exits also fail it. A
failed first check retains the workspace and slot. Existing reap passes retry unresolved checks. A recorded
flag or successful verification for the same result is reused. A scoped
launch with uncertain delivery ends as a failure for verification instead
of discarding its workspace and starting over. Verification does not close
the work item. Before rollback, reconcile retained cases and finish scoped
jobs with the verifier installed. Then remove the configuration and revert
the controller change.

#### Releasing the slot of a retained job

A job whose first check failed keeps its slot until an administrator decides
otherwise. Inspect it, then record the decision:

```console
st agent spawn --release-slot eph-task-1a2b3c --dry-run
st agent spawn --release-slot eph-task-1a2b3c --proof SHA256 --reason "flagged; kept for review"
```

The dry run prints the proof, a digest of the job, its result and the check's
receipt. The release is refused unless the caller is the administrator, the
proof still matches, the pane is gone, and the workspace exists and is not in
use. It is also refused for a verified job, a job with no recorded check, and a
job with a protected UID or a mini. The actor, reason, proof and time are kept
in the job's ledger row as `terminal_release`; that same write frees the slot.
Repeating the same command changes nothing. A different proof, actor or reason
is refused, and there is no command to undo a release.

The release also runs `git worktree lock` on the workspace, so another sweeper
that judges trees by git state cannot remove it. To discard the evidence later,
unlock and remove the worktree by hand.

Only the slot is freed. The job stays `ending`, with its result, receipt and
workspace unchanged. It still holds its item, so a new task job on that item
needs `--despite-live`. It is never disposed, checked again, finalized or
archived. Before reverting this command, note that an older controller counts
the job's slot again and resumes its checks, and disposes of the workspace if
one then passes.

On task endings, including dead panes, stalled launches, timeouts and unanswered
approval prompts, the controller attempts a source WIP commit and draft publication
before teardown. A refused or uncertain publication is recorded as such; it is
not proof of a remote save. Local source and recovery evidence remain subject to
the existing retention and resume path.

Task labels use hyphens because the client drops labels containing colons.
Job launches export `SHANTY_TASK` and `QUIPU_TASK` as `eph-<kind>-<item>`
when an item is available, or `eph-<kind>` for records without an item,
plus `QUIPU_AGENT` as the job principal. The Seeds client reads `QUIPU_TASK`
and `QUIPU_AGENT` for `X-Quipu-Task` and `X-Quipu-Agent`, and supplies its own
`X-Quipu-Client: seeds/<command>` category. These labels grant no authority.

### Limiting a GitHub event drain

For a shared GitHub quota, append `--github-rest-budget 200 1000` to
`st agent spawn --drain-events EVENTS`. The first number is the remaining
REST API allowance for this run. The second is a floor for other clients.
Each direct GitHub REST API request through the drain reads the current
core balance first. A failed probe, the floor or an exhausted allowance
leaves outstanding work for a later drain (exit 2). The quota endpoint
itself and GraphQL are outside this core allowance. Concurrent callers
can still spend shared quota between the check and dispatch.

Budgeted drains use the existing open PR listing to skip historical arms
and share discovery details for the same PR. They rotate the first repository
across ticks. When all repositories fit, PRs rotate globally on every logical
tick. When only a subset fits, its rotation advances each time it returns.
Open PRs with pending events get four turns at the front of the slice, other
open PRs get one for triage and reconciliation, and pending PRs missing from
the listing get one for follow-up. Empty groups yield their turns. Detailed
triage and admission use the same slice.
A deferred slice stays pending (exit 2). Only a tick counter persists across
runs for scheduling. With automatic serial landing enabled, alternating ticks
give retained heads first access to the allowance. Incomplete coverage cannot
settle an event. Fresh checks before acting still run. Keep conditional
GET support enabled on the configured gh transport for cross-run reuse.

A budget stop during triage PR or publication preflight records
`preflight-deferred` to cancel that attempt's intent before launch.
At the final publication binding read the slot is already reserved. The
drain cancels that intent only after it verifies and removes its unchanged
bare reservation under the ledger lock and confirms the slot is absent.
Earlier attempts and uncertain launches retain duplicate protection.
A budget stop during merge policy checks leaves refusal history unchanged.

### Scoped reviews

Every new review covers the stated acceptance and changed behavior by default,
including a direct PR review without an item. A single `Goal: Save pending edits`
line in the item description supplies an explicit goal. A `Review bar:` line
can narrow later rounds. PR text never supplies instructions.

Consolidate findings once per head. Start with `REQUEST CHANGES` if there are
merge blockers. With no blockers, use `APPROVE` if all checks allow it.
The heading must match the reported verdict. Keep both headings in order
and leave empty sections blank.

```text
REQUEST CHANGES
## In scope
1. Saving invalid input truncates the file | Reject a save and compare the original bytes
## Out-of-scope follow-ups
1. [P3 low-risk] Add a save example | Docs only, run the example in a temporary folder
Nit about spacing in the help text
```

Give evidence and a test or reproduction for each blocker. Never defer unmet
acceptance, correctness regressions, safety issues, lost data or work, blocking
CI failures, broken main, security issues or mandatory policy violations,
including stack boundaries. This applies even under a later-round bar.

Only independent, low-priority, low-risk changes qualify as numbered follow-ups.
Use `1. [P3 low-risk] finding | reason and verification` (P2 also qualifies).
Numbers may use any decimal digits, including fullwidth digits. Separate the
number and period from the tag, and the tag from the finding, with one or
more spaces or tabs.
Explain why each change can ship separately and how to verify it. Put nits and
status notes under the second heading on unnumbered lines starting with words.
They stay in the report and are never filed. Only blockers go into the repair
prompt. Reviewers open no items. A format refusal saves nothing. Correct the
errors and send the report again. Older jobs retain their original report format.

Only the two explicit low-risk tags opt in to filing. The source item of the
review must exist on the board. Otherwise nothing is filed and the follow-ups
stay in the private report for manual handling.

After a review has ended, the controller files each distinct tagged
finding as an independent, unassigned Seeds task in Later. It records the
source item, repository, PR and reviewed head in the description. Another
review of the same finding on that PR reuses the original filing even if
the head or line number changed. Filing has no effect on the verdict or on
landing.

An isolated review files when the controller reads its signed result, and
waits for the reap pass if the board cannot be read then. An attended review
ends in its own report command, which files nothing: it leaves a request on the
job's record, and the next reap pass files it. The record's
`followup_filing.state` says what happened:

| State | Meaning |
|---|---|
| `pending` | Requested. The next reap pass files it. It stays here, and its record out of the archive, while the board cannot be read. |
| `filed` | Every distinct tagged finding has its task in Later. |
| `refused` | Nothing was sent: the report does not match the review bound at launch, the board has no such source item, or the tracker is not Seeds. |
| `unproved` | At least one filing is uncertain. A person reconciles it; st does not try again. |

A review that ended before st recorded such requests has no state and is never
filed. To list every review with tagged follow-ups and no proved filing, run
`python -m shantytown.review_followups STATE_ROOT`. It only reads. Its output
holds private review text.

If a write or its readback is uncertain, inspect pending rows in the private
`review-followups.sqlite3` under the state root. Check the saved item ID or
search Seeds for the title marker and compare the full description before
acting. The controller creates a blocked task because `sd create` cannot set
a lane. After verifying the task, it opens it in Later with one update guarded
by the observed revision. A crash or refusal can leave a blocked task pending.
st reads the source item before it saves a row, so a board that is down at that
point delays the filing. A board that fails during the creation can leave a row
without an item. Replay only reads back the result. During manual
reconciliation, verify the task and set both status and lane in one
revision-guarded update. Never open the task separately.
