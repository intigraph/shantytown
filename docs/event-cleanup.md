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
Preview never pushes a rescue branch or archives untracked files, so an ended
job's tree holding unpushed commits or untracked files is listed as retained even
where a job-end application would release it after a verified rescue. Preview
neither waits for nor holds the cleanup lock.

The `cleanup()` API also previews by default. Lifecycle hooks explicitly pass
`dry_run=False` to apply their existing event-bound cleanup. The command only
previews. Paths containing the st state root’s `cleanup`, `logs` or `log` directories,
and paths inside those directories, are retained during application as well as preview.

A successful crew cycle and an ephemeral completion invoke cleanup for that
agent's declared worktrees. There is no cleanup timer. Primary crew checkouts
are retained. A linked worktree is removed through Git only after a successful
fetch, remote reachability of HEAD, an empty stash and status containing only
ignored paths. The fetch is `git fetch --prune --all`. Inside a `st fleet tend`
or `st agent spawn --reap` pass it runs once per repository (the worktrees'
common Git directory) and every tree of that repository reuses the result, a
failure included; outside a pass every cleanup fetches for itself. Locked, dirty, unpushed, untracked or in-use work is retained.
Git state is checked again immediately before removal. Branch refs are retained.

Wholly ignored `target`, `node_modules`, `.venv`, `__pycache__`, `dist` and `build`
directories are reclaimable only after the containing repository passes the
preservation guard. Dirty workspaces retain their build output as well.
When a whole ended job worktree is judged, an ignored `<name>.egg-info` directory
also counts as generated, if a `pyproject.toml`, `setup.py` or `setup.cfg` is
beside it and it holds only the files that setuptools writes. It is never
removed from a tree that stays, because an editable install still reads it.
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
keeping a target also retains its containing worktree. A job end (`ephemeral`),
a disk-pressure reap (`pressure`) and the ended-job sweep (`sweep`) do not keep
an ended tree's own in-tree target warm. They remove the tree's ignored,
untracked build output even when the tree itself is retained, whether for
unsynced work or for a failed job's diagnosis window. Beside held work only
provable caches go: `node_modules/`, `.venv/`, `__pycache__/` and a `target/`
carrying cargo's `CACHEDIR.TAG` or sitting next to `Cargo.toml`; `build/` and
`dist/` stay with the work. Locked trees, keep paths and output a process still
uses are kept. Keep paths protect both
ancestors and descendants. Do not register paths owned by another agent.

`cleanup/lock` covers only local file work: reading the policy, each delete
with its re-check that the path is still a real, idle directory, and the
receipts. Git and gh work (inventory, fetch, rescue push, status) runs outside
it. An ended job's worktree is renamed away under the lock, as the next section
describes; in a crew cycle its files are removed under the lock. `git worktree prune`
follows outside it. While it holds the lock, the holder writes its pid into the
lock file. A cleanup that finds the lock held prints the holder's pid on
stderr. If the lock is still held after `LOCK_WAIT_S` (30 s), the cleanup
refuses with a `cleanup refused:` row and deletes nothing.

## Files of ended jobs go later

One job can leave hundreds of thousands of small files, and deleting them can take
minutes on a busy disk. A job end (`ephemeral`, `pressure`, `sweep`) therefore deletes
in two steps. After all the checks above, st writes a receipt to
`cleanup/discards/<token>.json` and renames the folder to `.st-discard-<token>` beside
it (build output inside a worktree goes beside the worktree). The old place is free at
once. The job's private TMPDIR goes the same way, and so does a tree that the walk over
ended trees finds at the start of a pass. The files are deleted afterwards, with no lock
held:

- A teardown on its own deletes them to the end, after it freed the job's slot.
- `st fleet tend` and `st agent spawn --reap` delete for at most 60 seconds per pass,
  oldest folder first. The next pass goes on with the rest.

A process that ends at any point leaves either the folder in its place or a receipt
that names where it is. Before anything is deleted, the folder must have the device and
inode of its receipt and no mount inside; links are removed and never followed. A
folder that fails this check, or a file that cannot be deleted, stays with its receipt,
and every pass names it (`discarded folder kept`). Do not delete a receipt by hand while
its folder exists: nothing else knows about the folder.

A tend pass ends jobs first, before any hold can stop it. The deletion, the ended-tree
sweep and the storage passes come after the crew restarts, also in a pass that returns
early. Each teardown in a pass prints `tend teardown=<job> wall_s=…` with its parts
`processes_s`, `checkout_s`, `scratch_s` and `receipts_s`; the job's record keeps them
as `teardown_seconds`.

The bytes of a row are counted when the folder leaves its place. Sizing a folder stops
after 10 seconds, and the number is then a lower bound. The search for links and mounts
always covers the whole folder. One pass gives the endings of its jobs 60 seconds
together for it; a tree that gets no time is kept and the ended-tree sweep takes it.

Per-path dispositions (including allocated bytes removed) are appended to
`cleanup/events.jsonl` under the state root. Counter totals persist in
`cleanup/bytes.json`; the governor publisher exports
`st_cleanup_bytes_freed_total{trigger="cycle|ephemeral|pressure|sweep"}`. Corrupt counters remain
UNKNOWN rather than publishing an invented zero. Failed proof or cleanup does
not prevent the lifecycle transition. No cleanup branch deletes source refs.


Every repository cleanup first records `git status --porcelain`,
`git rev-list HEAD --not --remotes`, and `git stash list`. Any local changes,
unpushed commits, stash (including kit-only stashes), or unreadable observation
retains the workspace. The orphan reaper repeats this guard before removal;
job teardown also retains its private temporary directory when its workspace
is retained. The kit-only exceptions are narrow and proven file by file. An untracked
`AGENTS.md` or `CLAUDE.md` counts as kit only when its complete tooling
block matches the bytes recorded in `.work/kit-projection.json`. The receipt
itself can accompany those files. Missing proof or edits inside the block
retain the tree. A fetched branch containing HEAD must still have the same
tip on the remote, even when a narrow fetch leaves stale refs behind.
A skill link under `.claude/skills/` or `.agents/skills/` qualifies when its
target matches the tree's tooling receipt (`.shantytown-tooling.json`). Such links
are counted as links and removed without being followed. Every other directory link,
retargeted kit link, link without a receipt, and mount point still refuses with
`allocation refused: ValueError: nested link or filesystem`. Kit-only stashes still
retain the tree.

Unpushed commits trigger one ordinary, non-forced push to `wt/rescue/<job>` on
origin, subject to the existing publication guards. The remote SHA is read back.
No rescue attempt commits dirty files, drops stashes or retries an uncertain
push. Only a job-end trigger (`ephemeral`, `pressure`, `sweep`) lets a verified
rescue release the tree, and only after a fresh observation finds nothing
dirty, stashed or unpushed. An ended job's tree is never resumed in place, so
once its commits are on the remote nothing unsynced is left to keep. Agent
cycles and the orphan reaper still treat a rescue as evidence only. Dirty files
and stashes remain local and require operator recovery. A missing remote or
refused rescue retains both the work and the refusal.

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

The governor publishes persisted observations without probing workspace paths.
A later local tend sweep runs in a separate process with a 30 s deadline.
It rechecks retained rows oldest first, skips rows checked in the last 5 minutes
and skips the refresh if the preservation lock is busy. Each Git call uses the
remaining budget. The sweep also saves lifecycle counts for the next publish.
Missing counts or counts older than 15 minutes are unknown. A row whose path is
gone, or which is now clean, is tombstoned and its series stops; a gone or clean
tombstone is checked again and comes back if its path returns or holds work, and
tombstones are dropped 24 hours after they were made. A
row whose Git state cannot be read stays as UNKNOWN. When several owners
guarded the same path, only the latest is exported, so there is one series per
retained workspace. A row the budget does not reach keeps its old timestamp
and goes UNKNOWN. Retiring a series never deletes a tree, because every removal
path runs the guard again.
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
