# Lifecycle cleanup

For a read-only listing of an owner's declared trees and configured targets:

```bash
python3 -m shantytown.event_cleanup --root /path/to/st-state --owner worker \
  --tree /path/to/worker-worktree --primary /path/to/primary-checkout
```

Repeat `--tree` for additional own worktrees. The listing is a preview: it does
not fetch or push, remove files, create state, update receipts or increment
counters. `planned_bytes` estimates allocated bytes from current local remote
refs; application refreshes those refs and repeats preservation and process
checks. Overlapping output and worktree estimates are counted once. Refusals
are listed with zero planned bytes. Preview does not authorize later removal.

The `cleanup()` API also previews by default. Lifecycle hooks explicitly pass
`dry_run=False` to apply their existing event-bound cleanup. The command only
previews. Paths containing the st state root’s `cleanup`, `logs` or `log` directories,
and paths inside those directories, are retained during application as well as preview.

A successful crew cycle and an ephemeral completion invoke cleanup for that
agent's declared worktrees. There is no cleanup timer. Primary crew checkouts
are retained. A linked worktree is removed through Git only after a successful
fetch, remote reachability of HEAD, an empty stash and status containing only
ignored paths. Locked, dirty, unpushed, untracked or in-use work is retained.
Git state is checked again immediately before removal. Branch refs are retained.

Wholly ignored `target`, `node_modules`, `.venv`, `__pycache__`, `dist` and `build`
directories are reclaimable only after the containing repository passes the
preservation guard. Dirty workspaces retain their build output as well.
Tracked files, symlink escapes and nested filesystems are refused. An allocation
measurement refusal retains that path and logs the error with zero reclaimed
bytes; cleanup continues with the other independently admitted paths. Open file
descriptors and process working directories are checked twice for processes
owned by the cleanup executor's uid, which also owns the crew/job processes.
Foreign-owned PID entries are skipped before reading cwd or file descriptors.
Unreadable ownership retains storage. Zombies (State Z) have no open files and
are skipped. The executor's systemd user manager is exempt only when its PID
matches `user@$UID.service` MainPID, its comm is `systemd`, its parent PID is 1,
and its UID equals the executor's. Its `sd-pam` child is also exempt, with the
parent identity verified. Executable-based exemptions are exactly
`/usr/bin/ssh-agent` and executables under `~/.local/share/Steam`; names alone
do not establish either identity.

For another unreadable owned process, executable identity determines whether it
blocks cleanup: `git`, `codex`, `claude`, `node`, `python` (including versioned
interpreters), `cargo`, `rustc`, `sd` and `st` retain UNKNOWN/KEEP. A readable
executable outside those crew tools does not block. An owned PID whose executable
cannot be identified also does not block: lack of identity is not evidence of crew
activity. Unreadable ownership still retains storage. A known live cwd or open descriptor always establishes
use before this fallback, and keeps the target.


Optional `cleanup.json` in the st state root declares exact external Cargo
paths and explicit keep paths per agent. No shared build directory is scanned
to infer ownership. For example (all paths must be absolute):

```json
{"version":1,"owners":{"worker":{"targets":[
  {"path":"/tmp/example-cache/old","repo":"/tmp/example-repo"},
  {"path":"/tmp/example-cache/new","repo":"/tmp/example-repo"}
],"keep":["/tmp/example-repo-wt/worker"]}}}
```

External targets require a real repository and a non-symlink `CACHEDIR.TAG`.
The newest known target per common Git repository is kept warm by default;
keeping a target also retains its containing worktree. Keep paths protect both
ancestors and descendants. Do not register paths owned by another agent.

Per-path dispositions (including allocated bytes removed) are appended to
`cleanup/events.jsonl` under the state root. Counter totals persist in
`cleanup/bytes.json`; the governor publisher exports
`st_cleanup_bytes_freed_total{trigger="cycle|ephemeral"}`. Corrupt counters remain
UNKNOWN rather than publishing an invented zero. Failed proof or cleanup does
not prevent the lifecycle transition. No cleanup branch deletes source refs.


Every repository cleanup first records `git status --porcelain`,
`git rev-list HEAD --not --remotes`, and `git stash list`. Any local changes,
unpushed commits, stash (including kit-only stashes), or unreadable observation
retains the workspace. The orphan reaper repeats this guard before removal;
job teardown also retains its private temporary directory when its workspace
is retained. There is no kit-only exception to this preservation boundary.

Unpushed commits trigger one ordinary, non-forced push to `wt/rescue/<job>` on
origin, subject to the existing publication guards. The remote SHA is read back.
No rescue attempt commits dirty files, drops stashes, retries an uncertain push,
or authorizes deletion in that cleanup pass. Dirty files and stashes remain
local and require operator recovery. A missing remote or refused rescue retains
both the work and the refusal.

Observations and rescue/refusal counters persist atomically under
`cleanup/preservation.json`; refusal events also append to
`cleanup/preservation-alerts.jsonl`. The governor exports
`st_eph_workspace_unpushed_work{job,repo,item,path,keeper}` (1 for retained work
or unknown Git state), `st_eph_workspace_state_unknown`,
`st_eph_workspace_checked_timestamp_seconds`, `st_eph_workspace_rescues_total`
and `st_eph_workspace_refusals_total`. Set `ST_EPH_WORKSPACE_KEEPER` in the
producer environment to the deployment's responsible keeper. Job records supply
the item and repository labels; callers without a job record use an empty item.
These labels and receipts contain operational data: keep them on the private
monitoring plane.

`examples/alerts/ephemeral-workspaces.yml` provides Alertmanager-bound Prometheus
rules: retained work fires after 10 minutes of fresh evidence, zero stays quiet,
and observations older than 15 minutes report UNKNOWN. Successful worktree
removal retires its observation; deleted workspaces have no active metric series.
The exporter emits `st_eph_workspace_preservation_timestamp_seconds` even when
there are no workspaces; a missing or stale producer heartbeat reports UNKNOWN.
Install the rules and configure Alertmanager routing in the deployment; source
publication does not install monitoring. Run their executable fixtures with
`promtool test rules examples/alerts/ephemeral-workspaces.test.yml`.

The repository owns lifecycle cleanup (`event_cleanup`), spawn/job teardown
(`ephemeral`), and orphan reclaim (`ephemeral_worktrees`). Cargo cleanup is part
of lifecycle cleanup; no separate cargo reaper or cron is shipped here. External
reclaimers must call the same preservation guard before deleting workspaces;
their installation and alert routing require deployment-side verification.
